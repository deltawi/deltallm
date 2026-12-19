from __future__ import annotations

from time import perf_counter
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.batch.access import can_access_owned_resource
from src.middleware.auth import recheck_request_api_key, require_api_key
from src.audit.actions import AuditAction
from src.routers.audit_helpers import emit_audit_event

router = APIRouter(prefix="/v1", tags=["files"])


def _batch_service_or_404(request: Request):
    service = getattr(request.app.state, "batch_service", None)
    if service is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Batch files API is disabled"
        )
    return service


# The handler parses the multipart body itself, after require_api_key and the
# batch availability check. A File() parameter would make FastAPI read and spool
# the whole upload before it checks the API key.
_UPLOAD_MAX_FORM_FIELDS = 16
# Text fields stay in memory; the file part spools to disk.
_UPLOAD_MAX_FIELD_BYTES = 64 * 1024
_UPLOAD_OPENAPI: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {
                        "file": {
                            "type": "string",
                            "contentMediaType": "application/octet-stream",
                        },
                    },
                }
            }
        },
    }
}


async def _read_upload_form(request: Request) -> FormData:
    # Ingress enforces the upload deadlines on each body read. Do not cancel the
    # parse here: a cancelled parse closes its spool on the event loop while a
    # worker thread can still hold the file for a write.
    try:
        return await request.form(
            max_files=1,
            max_fields=_UPLOAD_MAX_FORM_FIELDS,
            max_part_size=_UPLOAD_MAX_FIELD_BYTES,
        )
    except StarletteHTTPException:
        raise
    except Exception as exc:
        # Same contract as a FastAPI File() parameter. Ingress replaces this
        # response when it stopped the body read itself.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="There was an error parsing the body",
        ) from exc


def _form_upload(form: FormData) -> UploadFile:
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        raise RequestValidationError(
            [{"type": "missing", "loc": ("body", "file"), "msg": "Field required", "input": None}]
        )
    return upload


async def _emit_file_create_audit(
    request: Request,
    request_start: float,
    *,
    purpose: str,
    upload: UploadFile | None,
    created: object = None,
    error: Exception | None = None,
) -> None:
    auth = request.state.user_api_key
    await emit_audit_event(
        request=request,
        request_start=request_start,
        action=AuditAction.FILE_CREATE_REQUEST,
        status="error" if error is not None else "success",
        actor_type="api_key",
        actor_id=auth.user_id or auth.api_key,
        organization_id=getattr(auth, "organization_id", None),
        api_key=auth.api_key,
        resource_type="file",
        resource_id=created.get("id") if isinstance(created, dict) else None,
        request_payload={
            "purpose": purpose,
            "filename": upload.filename if upload is not None else None,
            "content_type": upload.content_type if upload is not None else None,
        },
        response_payload=created if isinstance(created, dict) else None,
        error=error,
        metadata={"route": request.url.path},
    )


@router.post("/files", dependencies=[Depends(require_api_key)], openapi_extra=_UPLOAD_OPENAPI)
async def create_file(
    request: Request,
    purpose: str = "batch",
):
    request_start = perf_counter()
    try:
        service = _batch_service_or_404(request)
    except HTTPException as exc:
        await _emit_file_create_audit(
            request, request_start, purpose=purpose, upload=None, error=exc
        )
        raise
    # As with the earlier File() parameter, body parse and form validation
    # errors are not audited. An ingress rejection must not wait for audit I/O
    # while it holds its upload slot and byte charge.
    form = await _read_upload_form(request)
    try:
        upload = _form_upload(form)
        # The upload can take up to gateway_ingress_upload_timeout_seconds.
        # Check the key again before the route writes the file, so a key that
        # expired or was revoked during the upload cannot create one.
        auth = await recheck_request_api_key(request)
        try:
            created = await service.create_file(auth=auth, upload=upload, purpose=purpose)
            await _emit_file_create_audit(
                request, request_start, purpose=purpose, upload=upload, created=created
            )
        except Exception as exc:
            await _emit_file_create_audit(
                request, request_start, purpose=purpose, upload=upload, error=exc
            )
            raise
        return created
    finally:
        await form.close()


@router.get("/files/{file_id}", dependencies=[Depends(require_api_key)])
async def get_file(request: Request, file_id: str):
    request_start = perf_counter()
    auth = request.state.user_api_key
    try:
        _batch_service_or_404(request)
        record = await request.app.state.batch_repository.get_file(file_id)
        if record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
        if not can_access_owned_resource(
            owner_api_key=record.created_by_api_key,
            owner_team_id=record.created_by_team_id,
            owner_organization_id=getattr(record, "created_by_organization_id", None),
            auth=auth,
        ):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="File access denied")
        response = request.app.state.batch_service.file_to_response(record)
        await emit_audit_event(
            request=request,
            request_start=request_start,
            action=AuditAction.FILE_READ_REQUEST,
            status="success",
            actor_type="api_key",
            actor_id=auth.user_id or auth.api_key,
            organization_id=getattr(auth, "organization_id", None),
            api_key=auth.api_key,
            resource_type="file",
            resource_id=file_id,
            request_payload={"file_id": file_id},
            response_payload=response if isinstance(response, dict) else None,
            metadata={"route": request.url.path},
        )
        return response
    except Exception as exc:
        await emit_audit_event(
            request=request,
            request_start=request_start,
            action=AuditAction.FILE_READ_REQUEST,
            status="error",
            actor_type="api_key",
            actor_id=auth.user_id or auth.api_key,
            organization_id=getattr(auth, "organization_id", None),
            api_key=auth.api_key,
            resource_type="file",
            resource_id=file_id,
            request_payload={"file_id": file_id},
            error=exc,
            metadata={"route": request.url.path},
        )
        raise


@router.get("/files/{file_id}/content", dependencies=[Depends(require_api_key)])
async def get_file_content(request: Request, file_id: str):
    request_start = perf_counter()
    auth = request.state.user_api_key
    try:
        service = _batch_service_or_404(request)
        content = await service.open_file_content(file_id=file_id, auth=auth)
        try:
            await emit_audit_event(
                request=request,
                request_start=request_start,
                action=AuditAction.FILE_CONTENT_READ_REQUEST,
                status="success",
                actor_type="api_key",
                actor_id=auth.user_id or auth.api_key,
                organization_id=getattr(auth, "organization_id", None),
                api_key=auth.api_key,
                resource_type="file",
                resource_id=file_id,
                request_payload={"file_id": file_id},
                response_payload={"size_bytes": content.size_bytes},
                metadata={"route": request.url.path},
            )
        except BaseException:
            await content.aclose()
            raise
        # Stream the file so a large output never sits whole in API pod memory.
        return StreamingResponse(content.chunks, media_type="application/jsonl")
    except Exception as exc:
        await emit_audit_event(
            request=request,
            request_start=request_start,
            action=AuditAction.FILE_CONTENT_READ_REQUEST,
            status="error",
            actor_type="api_key",
            actor_id=auth.user_id or auth.api_key,
            organization_id=getattr(auth, "organization_id", None),
            api_key=auth.api_key,
            resource_type="file",
            resource_id=file_id,
            request_payload={"file_id": file_id},
            error=exc,
            metadata={"route": request.url.path},
        )
        raise
