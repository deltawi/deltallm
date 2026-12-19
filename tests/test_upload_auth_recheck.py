from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from src.middleware.auth import recheck_request_api_key
from src.models.errors import AuthenticationError
from src.models.responses import UserAPIKeyAuth

pytestmark = [pytest.mark.hermetic, pytest.mark.asyncio]


def _request(*, validator: str, auth: UserAPIKeyAuth, token: str, **app_state) -> Request:
    app = SimpleNamespace(state=SimpleNamespace(**app_state))
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/files",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
            "app": app,
        }
    )
    request.state.user_api_key = auth
    request.state.auth_validator = validator
    return request


async def test_key_service_key_is_validated_again() -> None:
    key_service = SimpleNamespace(validate_key=AsyncMock(side_effect=AuthenticationError()))
    auth = UserAPIKeyAuth(api_key="hash", metadata={"auth_source": "api_key"})
    request = _request(validator="key_service", auth=auth, token="sk-1", key_service=key_service)
    with pytest.raises(HTTPException) as exc:
        await recheck_request_api_key(request)
    assert exc.value.status_code == 401
    key_service.validate_key.assert_awaited_once_with("sk-1")


async def test_custom_hook_is_not_called_again_and_key_service_is_not_used() -> None:
    key_service = SimpleNamespace(validate_key=AsyncMock())
    custom = SimpleNamespace(authenticate=AsyncMock())
    auth = UserAPIKeyAuth(
        api_key="custom", metadata={"auth_source": "api_key", "api_key_scope_id": "x"}
    )
    request = _request(
        validator="fallback",
        auth=auth,
        token="one-use",
        key_service=key_service,
        custom_auth_manager=custom,
    )
    assert await recheck_request_api_key(request) is auth
    key_service.validate_key.assert_not_awaited()
    custom.authenticate.assert_not_awaited()


@pytest.mark.parametrize("expired", [lambda: time.time() - 1, lambda: str(int(time.time()) - 1)])
async def test_expired_jwt_is_rejected(expired) -> None:
    auth = UserAPIKeyAuth(
        api_key="jwt:u",
        metadata={"auth_source": "jwt", "jwt_claims": {"exp": expired()}},
    )
    request = _request(validator="fallback", auth=auth, token="jwt")
    request.state.auth_jwt_builtin = True
    with pytest.raises(HTTPException) as exc:
        await recheck_request_api_key(request)
    assert exc.value.status_code == 401


async def test_rotated_master_key_is_rejected() -> None:
    auth = UserAPIKeyAuth(api_key="master_key", metadata={"auth_source": "master_key"})
    request = _request(
        validator="master_key",
        auth=auth,
        token="sk-old-master",
        settings=SimpleNamespace(master_key="sk-new-master"),
    )
    with pytest.raises(HTTPException) as exc:
        await recheck_request_api_key(request)
    assert exc.value.status_code == 401


@pytest.mark.parametrize(
    ("expires", "allowed"),
    [
        ("2000-01-01T00:00:00Z", False),
        ("2000-01-01T00:00:00", False),
        ("2999-01-01T00:00:00+00:00", True),
        ("946684800", False),
        ("32503680000", True),
        ("next week", False),
        ("", False),
        (None, True),
    ],
)
async def test_custom_hook_principal_expiry_is_checked_again(expires, allowed) -> None:
    custom = SimpleNamespace(authenticate=AsyncMock())
    auth = UserAPIKeyAuth(api_key="custom", expires=expires, metadata={"auth_source": "api_key"})
    request = _request(validator="fallback", auth=auth, token="one-use", custom_auth_manager=custom)
    if allowed:
        assert await recheck_request_api_key(request) is auth
    else:
        with pytest.raises(HTTPException) as exc:
            await recheck_request_api_key(request)
        assert exc.value.status_code == 401
    custom.authenticate.assert_not_awaited()


@pytest.mark.parametrize("valid", [True, False])
async def test_jwt_is_validated_again(valid) -> None:
    rejected = HTTPException(status_code=401, detail="Invalid token: unknown kid")
    jwt_handler = SimpleNamespace(
        validate_token=AsyncMock(return_value={}) if valid else AsyncMock(side_effect=rejected)
    )
    auth = UserAPIKeyAuth(
        api_key="jwt:u",
        metadata={"auth_source": "jwt", "jwt_claims": {"exp": time.time() + 60}},
    )
    request = _request(validator="fallback", auth=auth, token="jwt", jwt_auth_handler=jwt_handler)
    request.state.auth_jwt_builtin = True
    if valid:
        assert await recheck_request_api_key(request) is auth
    else:
        with pytest.raises(HTTPException) as exc:
            await recheck_request_api_key(request)
        assert exc.value.status_code == 401
    jwt_handler.validate_token.assert_awaited_once_with("jwt")


async def test_jwt_from_a_custom_hook_is_not_sent_to_the_builtin_validator() -> None:
    jwt_handler = SimpleNamespace(validate_token=AsyncMock(side_effect=AssertionError))
    auth = UserAPIKeyAuth(
        api_key="custom",
        metadata={"auth_source": "jwt", "jwt_claims": {"exp": time.time() + 60}},
    )
    request = _request(
        validator="fallback", auth=auth, token="other-issuer", jwt_auth_handler=jwt_handler
    )
    assert await recheck_request_api_key(request) is auth
    jwt_handler.validate_token.assert_not_awaited()


async def test_custom_hook_jwt_uses_the_hook_expiry_not_the_raw_exp_claim() -> None:
    # The hook accepted the token with clock skew and returned a later expiry.
    auth = UserAPIKeyAuth(
        api_key="custom",
        expires="2999-01-01T00:00:00Z",
        metadata={"auth_source": "jwt", "jwt_claims": {"exp": time.time() - 30}},
    )
    request = _request(validator="fallback", auth=auth, token="other-issuer")
    assert await recheck_request_api_key(request) is auth
