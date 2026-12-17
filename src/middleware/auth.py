from __future__ import annotations

import hmac
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from fastapi import Depends, Header, HTTPException, Request, status
from starlette.requests import HTTPConnection
from starlette._utils import get_route_path

from src.config import Settings
from src.models.errors import AuthenticationError
from src.metrics.request_phases import measure_request_phase, request_route
from src.models.responses import UserAPIKeyAuth
from src.services.identity.keys.key_service import KeyService
from src.services.access.runtime_scopes import annotate_auth_metadata, resolve_runtime_scope_context
from src.services.organizations.organization_lifecycle import (
    OrganizationInactive,
    OrganizationLifecycleAuthorizer,
    OrganizationLifecycleUnavailable,
)
from src.telemetry.event_identity import get_or_create_billing_event_id

if TYPE_CHECKING:
    from src.config_runtime.dynamic import DynamicConfigManager

# Anthropic SDKs and Claude Code send the key as `x-api-key`, as do LiteLLM's
# model info examples. Accept it only on those routes, and only when
# `Authorization` is absent.
_X_API_KEY_PATHS = frozenset(
    {
        "/v1/messages",
        "/v1/messages/count_tokens",
        "/v1/models",
        "/model/info",
        "/v1/model/info",
        "/model_group/info",
    }
)


def request_authorization(request: HTTPConnection) -> str | None:
    """Return the request credential in `Authorization` form; the one resolver for auth."""

    authorization = request.headers.get("authorization")
    if authorization:
        return authorization
    if get_route_path(request.scope).rstrip("/") not in _X_API_KEY_PATHS:
        return None
    api_key = (request.headers.get("x-api-key") or "").strip()
    return f"Bearer {api_key}" if api_key else None


async def authenticate_request(
    request: HTTPConnection,
    authorization: str | None = None,
) -> UserAPIKeyAuth:
    phase = (
        "authentication_recheck"
        if isinstance(getattr(request.state, "user_api_key", None), UserAPIKeyAuth)
        else "authentication"
    )
    with measure_request_phase(route=request_route(request.url.path), phase=phase):
        return await _authenticate_request(request, authorization)


async def _authenticate_request(
    request: Request,
    authorization: str | None,
) -> UserAPIKeyAuth:
    existing = getattr(request.state, "user_api_key", None)
    if isinstance(existing, UserAPIKeyAuth):
        await _require_active_organization(request, existing)
        return existing

    if authorization is None:
        authorization = request_authorization(request)
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token")

    raw_key = authorization.split(" ", 1)[1].strip()
    if not raw_key:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing API key")
    if len(raw_key) > 8192:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")

    if _is_master_key(request, raw_key):
        auth = annotate_auth_metadata(
            UserAPIKeyAuth(
                api_key="master_key",
                user_id="admin",
                metadata={},
            ),
            auth_source="master_key",
            is_master_key=True,
        )
        _attach_request_auth_context(request, auth)
        request.state.auth_validator = "master_key"
        return auth

    key_service: KeyService | None = getattr(request.app.state, "key_service", None)
    if key_service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Key service not configured"
        )

    validator = "key_service"
    try:
        auth = await key_service.validate_key(raw_key)
    except OrganizationLifecycleUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Organization lifecycle state unavailable",
        ) from exc
    except AuthenticationError as exc:
        if exc.code == "organization_inactive":
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        auth = await _try_fallback_auth(request, raw_key)
        if auth is None:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        validator = "fallback"

    await _require_active_organization(request, auth)
    _attach_request_auth_context(request, auth)
    request.state.auth_validator = validator
    return auth


async def require_api_key(
    request: Request,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> None:
    await authenticate_request(request, authorization=authorization)


async def recheck_request_api_key(request: Request) -> UserAPIKeyAuth:
    """Check the request credential again during a long request.

    A key that the key service accepted is validated by the key service again.
    A master key is compared with the current master key. A JWT is validated
    again by the built-in JWT validator. A custom hook is not called a second
    time, because a hook can consume a one-use credential; the `expires` value
    that it returned is checked against the current time. The organization
    state is checked again for every principal.
    """
    auth = request.state.user_api_key
    validator = getattr(request.state, "auth_validator", None)
    authorization = request_authorization(request) or ""
    raw_key = authorization.split(" ", 1)[1].strip() if " " in authorization else ""
    if validator == "master_key":
        if not _is_master_key(request, raw_key):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
        return auth
    key_service: KeyService | None = getattr(request.app.state, "key_service", None)
    if validator != "key_service" or key_service is None:
        if getattr(request.state, "auth_jwt_builtin", False):
            # A custom hook can accept a JWT with its own rules, such as clock
            # skew; its `expires` value is checked instead.
            _require_unexpired_jwt(auth)
        _require_unexpired_principal(auth)
        await _revalidate_jwt(request, raw_key)
        await _require_active_organization(request, auth)
        return auth
    try:
        fresh = await key_service.validate_key(raw_key)
    except OrganizationLifecycleUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Organization lifecycle state unavailable",
        ) from exc
    except AuthenticationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    await _require_active_organization(request, fresh)
    _attach_request_auth_context(request, fresh)
    request.state.auth_validator = "key_service"
    return fresh


async def _revalidate_jwt(request: Request, raw_key: str) -> None:
    # The built-in JWT validator has no side effects, so it runs again. This
    # rejects a token whose signing key the issuer removed during the upload.
    jwt_handler = getattr(request.app.state, "jwt_auth_handler", None)
    if not getattr(request.state, "auth_jwt_builtin", False) or jwt_handler is None:
        return
    await jwt_handler.validate_token(raw_key)


def _require_unexpired_principal(auth: UserAPIKeyAuth) -> None:
    # A custom hook can return a short-lived principal with an expiry time.
    if auth.expires is None:
        return
    value = auth.expires.strip()
    try:
        # ISO 8601 time, or Unix seconds.
        expires = (
            datetime.fromtimestamp(float(value), tz=UTC)
            if value.replace(".", "", 1).isdigit()
            else datetime.fromisoformat(value.replace("Z", "+00:00"))
        )
    except (ValueError, OverflowError, OSError) as exc:
        # Fail closed: the principal states an expiry that cannot be read.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key expiry"
        ) from exc
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    if expires <= datetime.now(tz=UTC):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="API key expired")


def _require_unexpired_jwt(auth: UserAPIKeyAuth) -> None:
    metadata = auth.metadata if isinstance(auth.metadata, dict) else {}
    if metadata.get("auth_source") != "jwt":
        return
    claims = metadata.get("jwt_claims")
    expires_at = claims.get("exp") if isinstance(claims, dict) else None
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float, str)):
        return
    try:
        # PyJWT also accepts a numeric string for exp.
        expires = float(expires_at)
    except ValueError:
        return
    if expires <= time.time():
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token expired")


def auth_dependency() -> Depends:
    return Depends(require_api_key)


def _is_master_key(request: HTTPConnection, token: str) -> bool:
    dcm: DynamicConfigManager | None = getattr(request.app.state, "dynamic_config_manager", None)
    if dcm is not None:
        configured = dcm.get_master_key()
    else:
        settings: Settings | None = getattr(request.app.state, "settings", None)
        configured = settings.master_key if settings is not None else None
    if not configured or not token:
        return False
    return hmac.compare_digest(token, configured)


async def _try_fallback_auth(request: HTTPConnection, raw_token: str) -> UserAPIKeyAuth | None:
    jwt_handler = getattr(request.app.state, "jwt_auth_handler", None)
    if jwt_handler is not None:
        try:
            claims = await jwt_handler.validate_token(raw_token)
            # A custom hook can also return auth_source="jwt"; only this
            # validator's result is validated again after an upload.
            request.state.auth_jwt_builtin = True
            return annotate_auth_metadata(
                UserAPIKeyAuth(
                    api_key=f"jwt:{claims.get('user_id') or claims.get('email') or 'unknown'}",
                    user_id=claims.get("user_id"),
                    team_id=claims.get("team_id"),
                    organization_id=claims.get("organization_id"),
                    metadata={"jwt_claims": claims.get("claims", claims)},
                ),
                auth_source="jwt",
            )
        except HTTPException:
            pass

    custom_auth_manager = getattr(request.app.state, "custom_auth_manager", None)
    if custom_auth_manager is not None:
        if not isinstance(request, Request):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Custom authentication is not configured for WebSockets",
            )
        auth = await custom_auth_manager.authenticate(raw_token, request)
        metadata = auth.metadata if isinstance(auth.metadata, dict) else {}
        auth_source = str(metadata.get("auth_source") or "").strip().lower()
        if auth_source in {"api_key", "jwt", "custom", "master_key"}:
            return annotate_auth_metadata(auth, auth_source=auth_source)  # type: ignore[arg-type]
        return annotate_auth_metadata(auth, auth_source="custom")

    return None


def _attach_request_auth_context(request: HTTPConnection, auth: UserAPIKeyAuth) -> None:
    get_or_create_billing_event_id(request)
    request.state.user_api_key = auth
    request.state.auth_context = auth
    request.state.runtime_scope_context = resolve_runtime_scope_context(auth)


async def _require_active_organization(request: HTTPConnection, auth: UserAPIKeyAuth) -> None:
    organization_id = str(auth.organization_id or "").strip()
    team_id = str(auth.team_id or "").strip()
    if not organization_id and not team_id:
        return
    service: OrganizationLifecycleAuthorizer | None = getattr(
        request.app.state,
        "organization_lifecycle_authorizer",
        None,
    )
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Organization lifecycle service not configured",
        )
    try:
        metadata = auth.metadata if isinstance(auth.metadata, dict) else {}
        lifecycle_state = str(metadata.get("organization_lifecycle_state") or "").strip()
        lifecycle_generation = metadata.get("organization_lifecycle_generation")
        if (
            metadata.get("auth_source") == "api_key"
            and lifecycle_state
            and isinstance(lifecycle_generation, int)
            and not isinstance(lifecycle_generation, bool)
        ):
            await service.remember_scope(
                organization_id=organization_id,
                team_id=team_id,
                state=lifecycle_state,
                generation=lifecycle_generation,
            )
        resolved_organization_id = await service.require_active_scope(
            organization_id=organization_id,
            team_id=team_id,
        )
        if not organization_id and resolved_organization_id:
            auth.organization_id = resolved_organization_id
    except OrganizationInactive as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Organization is not active",
        ) from exc
    except OrganizationLifecycleUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Organization lifecycle state unavailable",
        ) from exc
