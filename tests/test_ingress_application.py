from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from src.batch.service import BatchService
from src.config import GeneralSettings, Settings
from src.ingress import (
    FILE_UPLOAD_MULTIPART_OVERHEAD_BYTES,
    IngressClass,
    initialize_ingress,
)
from src.models.errors import AuthenticationUnavailableError

pytestmark = [pytest.mark.app, pytest.mark.asyncio]


async def test_ingress_wraps_platform_auth_cache_and_error_accounting(
    test_app, client, monkeypatch
) -> None:
    initialize_ingress(
        test_app,
        GeneralSettings(gateway_ingress_enabled=True, gateway_ingress_max_active=1),
        Settings(),
    )
    rt = test_app.state.ingress_runtime
    await rt.requests.acquire(timeout_seconds=1)
    platform_auth = AsyncMock()
    monkeypatch.setattr("src.main.attach_platform_auth_context", platform_auth)
    key_validation = AsyncMock()
    monkeypatch.setattr(test_app.state.key_service, "validate_key", key_validation)
    redis = AsyncMock()
    monkeypatch.setattr(test_app.state, "redis", redis)
    failures = AsyncMock()
    monkeypatch.setattr(test_app.state.spend_tracking_service, "log_request_failure", failures)
    try:
        response = await client.post("/v1/chat/completions", content=b"invalid json")
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "gateway_ingress_full"
        assert response.headers["retry-after"] == "1"
        platform_auth.assert_not_called()
        key_validation.assert_not_called()
        assert not redis.mock_calls
        failures.assert_not_called()
        assert test_app.state._test_repo.calls == 0
        assert test_app.state.http_client.post_calls == 0
    finally:
        await rt.requests.release()


@pytest.mark.parametrize("stream", [False, True])
async def test_admitted_chat_preserves_auth_provider_and_body_flow(
    test_app, client, stream
) -> None:
    initialize_ingress(test_app, GeneralSettings(gateway_ingress_enabled=True), Settings())
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {test_app.state._test_key}"},
        json={
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": stream,
        },
    )
    assert response.status_code == 200
    if stream:
        assert "[DONE]" in response.text
        assert test_app.state.http_client.stream_calls == 1
    else:
        assert response.json()["choices"][0]["message"]["content"] == "ok"
        assert test_app.state.http_client.post_calls == 1
    assert test_app.state._test_repo.calls == 1
    rt = test_app.state.ingress_runtime
    assert rt.requests.active == rt.requests.waiters == rt.buffered_bytes == 0


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/messages"])
async def test_auth_capacity_failure_never_falls_through_to_other_auth_or_provider(
    test_app, client, monkeypatch, path
) -> None:
    monkeypatch.setattr(
        test_app.state.key_service,
        "validate_key",
        AsyncMock(side_effect=AuthenticationUnavailableError()),
    )
    test_app.state.jwt_auth_handler = AsyncMock()
    test_app.state.custom_auth_manager = AsyncMock()
    failure_log = AsyncMock()
    monkeypatch.setattr(test_app.state.spend_tracking_service, "log_request_failure", failure_log)
    response = await client.post(
        path,
        headers={"Authorization": "Bearer sk-overloaded"},
        json={
            "model": "gpt-4o-mini",
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 1,
        },
    )
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    if path == "/v1/messages":
        assert response.json()["type"] == "error"
        assert response.json()["error"]["type"] == "overloaded_error"
    else:
        assert response.json()["error"]["code"] == "auth_fallback_unavailable"
    test_app.state.jwt_auth_handler.validate_token.assert_not_called()
    test_app.state.custom_auth_manager.authenticate.assert_not_called()
    failure_log.assert_not_called()
    assert test_app.state.http_client.post_calls == test_app.state.http_client.stream_calls == 0


async def test_every_registered_inference_route_uses_reserved_ingress(test_app) -> None:
    from src.ingress import IngressClass, ingress_class

    expected = {
        "chat",
        "completions",
        "responses",
        "messages",
        "embeddings",
        "images",
        "audio",
        "rerank",
    }
    paths = {
        route.path
        for route in test_app.routes
        if "POST" in getattr(route, "methods", ())
        and expected.intersection(getattr(route, "tags", ()))
    }
    assert len(paths) == 10
    assert all(ingress_class(path, "POST") == IngressClass.INFERENCE for path in paths)


class _RecordingUploadBatchService:
    def __init__(self, *, max_file_bytes: int) -> None:
        self.max_file_bytes = max_file_bytes
        self.uploads: list[bytes] = []
        self.spooled_to_disk: list[bool] = []

    async def create_file(self, *, auth, upload, purpose):  # noqa: ANN001, ANN201
        del auth
        data = await upload.read()
        self.uploads.append(data)
        self.spooled_to_disk.append(bool(getattr(upload.file, "_rolled", False)))
        return {
            "id": "file-1",
            "object": "file",
            "bytes": len(data),
            "filename": upload.filename or "batch.jsonl",
            "purpose": purpose,
            "status": "processed",
        }


async def test_file_upload_above_ingress_max_body_bytes_succeeds_within_batch_limit(
    test_app, client
) -> None:
    service = _RecordingUploadBatchService(max_file_bytes=4096)
    test_app.state.batch_service = service
    initialize_ingress(
        test_app,
        GeneralSettings(
            gateway_ingress_enabled=True,
            gateway_ingress_max_body_bytes=1024,
            embeddings_batch_max_file_bytes=4096,
        ),
        Settings(),
    )
    payload = b'{"custom_id":"1"}\n' * 120  # 2,160 bytes (> 1,024, < 4,096)
    response = await client.post(
        "/v1/files",
        headers={"Authorization": f"Bearer {test_app.state._test_key}"},
        files={"file": ("batch.jsonl", payload, "application/jsonl")},
        data={"purpose": "batch"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["bytes"] == len(payload)
    assert service.uploads == [payload]
    rt = test_app.state.ingress_runtime
    assert rt.upload_bytes == 0
    assert rt._buffered_bytes[IngressClass.CONTROL] == 0
    assert rt.control.active == 0


async def test_large_file_upload_spools_to_disk_without_filling_control_buffer(
    test_app, client
) -> None:
    # Starlette's MultiPartParser rolls SpooledTemporaryFile to disk past 1 MiB.
    payload = b"a" * (1_200_000)
    service = _RecordingUploadBatchService(max_file_bytes=2_000_000)
    test_app.state.batch_service = service
    initialize_ingress(
        test_app,
        GeneralSettings(
            gateway_ingress_enabled=True,
            gateway_ingress_max_body_bytes=65_536,
            gateway_ingress_control_max_buffered_bytes=65_536,
            gateway_ingress_upload_max_bytes=4_000_000,
            embeddings_batch_max_file_bytes=2_000_000,
        ),
        Settings(),
    )
    response = await client.post(
        "/v1/files",
        headers={"Authorization": f"Bearer {test_app.state._test_key}"},
        files={"file": ("large.jsonl", payload, "application/jsonl")},
        data={"purpose": "batch"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["bytes"] == len(payload)
    assert service.spooled_to_disk == [True]
    rt = test_app.state.ingress_runtime
    assert rt.upload_bytes == 0
    assert rt._buffered_bytes[IngressClass.CONTROL] == 0
    assert rt.control.active == 0


async def test_file_upload_chunked_exceeding_limit_and_overhead_rejects_with_413(
    test_app, client
) -> None:
    service = _RecordingUploadBatchService(max_file_bytes=1024)
    test_app.state.batch_service = service
    initialize_ingress(
        test_app,
        GeneralSettings(
            gateway_ingress_enabled=True,
            gateway_ingress_max_body_bytes=512,
            gateway_ingress_upload_max_bytes=2 * 1024 * 1024,
            embeddings_batch_max_file_bytes=1024,
        ),
        Settings(),
    )
    boundary = b"----deltallm491boundary"
    oversized_body = (
        b"--"
        + boundary
        + b'\r\nContent-Disposition: form-data; name="purpose"\r\n\r\nbatch\r\n--'
        + boundary
        + b'\r\nContent-Disposition: form-data; name="file"; filename="big.jsonl"\r\n'
        + b"Content-Type: application/jsonl\r\n\r\n"
        + b"x" * (1024 + FILE_UPLOAD_MULTIPART_OVERHEAD_BYTES + 1024)
        + b"\r\n--"
        + boundary
        + b"--\r\n"
    )

    async def stream_chunks():
        for offset in range(0, len(oversized_body), 16_384):
            yield oversized_body[offset : offset + 16_384]

    response = await client.post(
        "/v1/files",
        headers={
            "Authorization": f"Bearer {test_app.state._test_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary.decode()}",
        },
        content=stream_chunks(),
    )
    assert response.status_code == 413, response.text
    assert response.json()["error"]["code"] == "gateway_request_body_too_large"
    assert service.uploads == []
    rt = test_app.state.ingress_runtime
    assert rt.upload_bytes == 0
    assert rt.control.active == 0


async def test_file_upload_slightly_over_batch_limit_is_rejected_by_batch_service(
    test_app, client
) -> None:
    class _NoopStorage:
        backend_name = "local"

        async def write_chunks(self, *, purpose, filename, chunks):  # noqa: ANN001, ANN201
            del purpose, filename
            async for _ in chunks:
                pass
            return "batch/never.jsonl", 0, "sha"

        async def delete(self, storage_key):  # noqa: ANN001
            del storage_key

    test_app.state.batch_service = BatchService(
        repository=AsyncMock(),
        storage=_NoopStorage(),
        max_file_bytes=1024,
    )
    initialize_ingress(
        test_app,
        GeneralSettings(
            gateway_ingress_enabled=True,
            gateway_ingress_max_body_bytes=512,
            embeddings_batch_max_file_bytes=1024,
        ),
        Settings(),
    )
    # 1,500 bytes exceeds embeddings_batch_max_file_bytes (1,024) but stays inside
    # ingress's multipart overhead envelope, so BatchService enforces the exact file limit.
    response = await client.post(
        "/v1/files",
        headers={"Authorization": f"Bearer {test_app.state._test_key}"},
        files={"file": ("too_big.jsonl", b"x" * 1500, "application/jsonl")},
        data={"purpose": "batch"},
    )
    assert response.status_code == 413, response.text
    assert "embeddings_batch_max_file_bytes" in response.text
    rt = test_app.state.ingress_runtime
    assert rt.upload_bytes == 0
    assert rt.control.active == 0


async def test_file_upload_chunked_exhausting_upload_budget_rejects_with_503(
    test_app, client
) -> None:
    service = _RecordingUploadBatchService(max_file_bytes=4096)
    test_app.state.batch_service = service
    initialize_ingress(
        test_app,
        GeneralSettings(
            gateway_ingress_enabled=True,
            gateway_ingress_max_body_bytes=512,
            gateway_ingress_upload_max_bytes=2048,
            embeddings_batch_max_file_bytes=4096,
        ),
        Settings(),
    )
    boundary = b"----deltallm491budget"
    body = (
        b"--"
        + boundary
        + b'\r\nContent-Disposition: form-data; name="purpose"\r\n\r\nbatch\r\n--'
        + boundary
        + b'\r\nContent-Disposition: form-data; name="file"; filename="big.jsonl"\r\n'
        + b"Content-Type: application/jsonl\r\n\r\n"
        + b"y" * 3000
        + b"\r\n--"
        + boundary
        + b"--\r\n"
    )

    async def stream_chunks():
        for offset in range(0, len(body), 1024):
            yield body[offset : offset + 1024]

    response = await client.post(
        "/v1/files",
        headers={
            "Authorization": f"Bearer {test_app.state._test_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary.decode()}",
        },
        content=stream_chunks(),
    )
    assert response.status_code == 503, response.text
    assert response.headers["retry-after"] == "1"
    assert response.json()["error"]["code"] == "gateway_ingress_buffer_full"
    assert service.uploads == []
    rt = test_app.state.ingress_runtime
    assert rt.upload_bytes == 0
    assert rt.control.active == 0


async def test_unauthenticated_file_upload_returns_401_and_releases_upload_bytes(
    test_app, client
) -> None:
    service = _RecordingUploadBatchService(max_file_bytes=4096)
    test_app.state.batch_service = service
    initialize_ingress(
        test_app,
        GeneralSettings(
            gateway_ingress_enabled=True,
            gateway_ingress_max_body_bytes=1024,
            embeddings_batch_max_file_bytes=4096,
        ),
        Settings(),
    )
    yielded = 0

    async def body():
        nonlocal yielded
        for _ in range(4):
            yielded += 1
            yield b"x" * 1024

    response = await client.post(
        "/v1/files",
        headers={"Content-Type": "multipart/form-data; boundary=unused"},
        content=body(),
    )
    assert response.status_code == 401
    # Authentication runs before the multipart parser reads or spools the body.
    assert yielded == 0
    assert service.uploads == []
    rt = test_app.state.ingress_runtime
    assert rt.upload_bytes == 0
    assert rt.control.active == 0


async def test_file_upload_with_batch_disabled_returns_404_before_reading_body(
    test_app, client
) -> None:
    test_app.state.batch_service = None
    initialize_ingress(test_app, GeneralSettings(gateway_ingress_enabled=True), Settings())
    yielded = 0

    async def body():
        nonlocal yielded
        yielded += 1
        yield b"x" * 1024

    response = await client.post(
        "/v1/files",
        headers={
            "Authorization": f"Bearer {test_app.state._test_key}",
            "Content-Type": "multipart/form-data; boundary=unused",
        },
        content=body(),
    )
    assert response.status_code == 404
    assert yielded == 0
    rt = test_app.state.ingress_runtime
    assert rt.upload_bytes == 0
    assert rt.control.active == 0


async def test_file_upload_without_file_field_returns_validation_error(test_app, client) -> None:
    service = _RecordingUploadBatchService(max_file_bytes=4096)
    test_app.state.batch_service = service
    initialize_ingress(test_app, GeneralSettings(gateway_ingress_enabled=True), Settings())
    response = await client.post(
        "/v1/files",
        headers={"Authorization": f"Bearer {test_app.state._test_key}"},
        files={"other": ("batch.jsonl", b"{}", "application/jsonl")},
    )
    # Same OpenAI error envelope as the earlier File() parameter.
    assert response.status_code == 400, response.text
    assert response.json()["error"]["param"] == "file"
    assert service.uploads == []
    assert test_app.state.ingress_runtime.upload_bytes == 0


async def test_file_upload_rejects_more_than_one_file(test_app, client) -> None:
    service = _RecordingUploadBatchService(max_file_bytes=4096)
    test_app.state.batch_service = service
    initialize_ingress(test_app, GeneralSettings(gateway_ingress_enabled=True), Settings())
    response = await client.post(
        "/v1/files",
        headers={"Authorization": f"Bearer {test_app.state._test_key}"},
        files=[
            ("file", ("a.jsonl", b"{}", "application/jsonl")),
            ("file", ("b.jsonl", b"{}", "application/jsonl")),
        ],
    )
    assert response.status_code == 400, response.text
    assert service.uploads == []


async def test_file_upload_rejects_large_text_field(test_app, client) -> None:
    # Text fields stay in memory, so each one is limited to 64 KiB.
    service = _RecordingUploadBatchService(max_file_bytes=4096)
    test_app.state.batch_service = service
    initialize_ingress(test_app, GeneralSettings(gateway_ingress_enabled=True), Settings())
    response = await client.post(
        "/v1/files",
        headers={"Authorization": f"Bearer {test_app.state._test_key}"},
        data={"note": "x" * (64 * 1024 + 1)},
        files={"file": ("a.jsonl", b"{}", "application/jsonl")},
    )
    assert response.status_code == 400, response.text
    assert service.uploads == []


async def test_key_revoked_during_upload_cannot_create_file(test_app, client) -> None:
    from src.models.errors import AuthenticationError

    service = _RecordingUploadBatchService(max_file_bytes=4096)
    test_app.state.batch_service = service
    initialize_ingress(test_app, GeneralSettings(gateway_ingress_enabled=True), Settings())
    key_service = test_app.state.key_service
    validate_key = key_service.validate_key
    revoked = False

    async def validate_unless_revoked(raw_key):  # noqa: ANN001, ANN202
        if revoked:
            raise AuthenticationError()
        return await validate_key(raw_key)

    key_service.validate_key = validate_unless_revoked
    boundary = b"----deltallmrevoked"
    head = (
        b"--"
        + boundary
        + b'\r\nContent-Disposition: form-data; name="file"; filename="b.jsonl"\r\n'
        + b"Content-Type: application/jsonl\r\n\r\n"
    )
    tail = b'{"custom_id":"1"}\r\n--' + boundary + b"--\r\n"

    async def body():
        nonlocal revoked
        yield head
        # The key is revoked after authentication and before the body ends.
        revoked = True
        yield tail

    try:
        response = await client.post(
            "/v1/files",
            headers={
                "Authorization": f"Bearer {test_app.state._test_key}",
                "Content-Type": f"multipart/form-data; boundary={boundary.decode()}",
            },
            content=body(),
        )
    finally:
        key_service.validate_key = validate_key
    assert response.status_code == 401, response.text
    assert service.uploads == []
    rt = test_app.state.ingress_runtime
    assert rt.upload_bytes == 0
    assert rt.upload.active == 0
