"""Dependency-free HTTP admission with bounded upload buffering."""

from __future__ import annotations

import asyncio
from time import perf_counter

from starlette._utils import get_route_path
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.concurrency import CapacityGateFull, CapacityGateTimedOut
from src.ingress import (
    DRAINING_CODE,
    IngressBodyLimit,
    IngressBodyTimeout,
    IngressBufferFull,
    IngressClass,
    IngressInvalidContentLength,
    IngressRuntime,
    ingress_class,
    is_file_upload_request,
)
from src.metrics.admission import (
    ingress_active,
    ingress_waiters,
    ingress_queue_seconds,
    ingress_rejections,
)
from src.middleware.error_responses import anthropic_error_response
from src.process_lifecycle import ProcessLifecycle


# A draining rejection closes the connection. Closing with unread upload bytes
# makes the kernel reset the socket, and the client can lose the 503. Read a
# small declared body first; larger, unframed or slow uploads close as before.
# Slots bound the concurrent reads, so retained bytes stay below
# DRAINING_DISCARD_SLOTS * DRAINING_DISCARD_MAX_BYTES per process.
DRAINING_DISCARD_MAX_BYTES = 64 * 1024
DRAINING_DISCARD_SECONDS = 1.0
DRAINING_DISCARD_SLOTS = 16


class DrainingDiscardSlots:
    """Non-blocking process-local allocation for draining body discards."""

    def __init__(self, limit: int = DRAINING_DISCARD_SLOTS) -> None:
        self.limit = limit
        self.active = 0

    def try_acquire(self) -> bool:
        if self.active >= self.limit:
            return False
        self.active += 1
        return True

    def release(self) -> None:
        self.active -= 1


class _BufferedBody:
    def __init__(self, runtime: IngressRuntime, allocation: IngressClass) -> None:
        self.runtime = runtime
        self.allocation = allocation
        self.size = 0
        self.body: bytes | None = None

    async def read(self, receive: Receive) -> bool:
        buffer = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return False
            chunk = message.get("body", b"")
            if self.size + len(chunk) > self.runtime.limits.max_body_bytes:
                raise IngressBodyLimit
            self.runtime.reserve_bytes(len(chunk), self.allocation)
            self.size += len(chunk)
            buffer.extend(chunk)
            if not message.get("more_body", False):
                self.body = bytes(buffer)
                return True

    def replay(self, receive: Receive) -> Receive:
        async def wrapped() -> Message:
            if self.body is not None:
                body, self.body = self.body, None
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        return wrapped

    def close(self) -> None:
        self.body = None
        self.runtime.release_bytes(self.size, self.allocation)
        self.size = 0


class _StreamingUploadBody:
    """Stream file upload chunks without buffering the whole body in memory."""

    def __init__(self, runtime: IngressRuntime) -> None:
        self.runtime = runtime
        self.expected_length: int | None = None
        self.size = 0
        self.rejection: tuple[int, str] | None = None
        self.disconnected = False
        self._body_complete = False
        self._deadline: float | None = None

    def wrap(self, receive: Receive) -> Receive:
        async def wrapped() -> Message:
            if self._body_complete:
                return await receive()
            if self._deadline is None:
                self._deadline = (
                    asyncio.get_running_loop().time() + self.runtime.limits.body_timeout_seconds
                )
            try:
                async with asyncio.timeout_at(self._deadline):
                    message = await receive()
            except TimeoutError as exc:
                self.rejection = (408, "gateway_request_body_timeout")
                raise IngressBodyTimeout from exc
            if message["type"] == "http.disconnect":
                self._body_complete = True
                self.disconnected = True
                return message
            if message["type"] != "http.request":
                return message
            chunk = message.get("body", b"")
            chunk_len = len(chunk)
            if self.size + chunk_len > self.runtime.file_upload_max_body_bytes:
                self.rejection = (413, "gateway_request_body_too_large")
                raise IngressBodyLimit
            if chunk_len:
                try:
                    self.runtime.reserve_upload_bytes(chunk_len)
                except IngressBufferFull:
                    self.rejection = (503, "gateway_ingress_buffer_full")
                    raise
                self.size += chunk_len
            more_body = bool(message.get("more_body", False))
            if self.expected_length is not None and (
                self.size > self.expected_length
                or (not more_body and self.size != self.expected_length)
            ):
                self.rejection = (400, "invalid_content_length")
                raise IngressInvalidContentLength
            if not more_body:
                self._body_complete = True
            return message

        return wrapped

    def close(self) -> None:
        if self.size:
            self.runtime.release_upload_bytes(self.size)
            self.size = 0


class IngressMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.draining_discard = DrainingDiscardSlots()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        application = scope.get("app")
        runtime: IngressRuntime | None = getattr(
            getattr(application, "state", None), "ingress_runtime", None
        )
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        route_path = get_route_path(scope)
        method = scope.get("method", "")
        allocation = ingress_class(route_path, method)
        lifecycle: ProcessLifecycle | None = getattr(
            getattr(application, "state", None), "process_lifecycle", None
        )
        if lifecycle is not None and lifecycle.draining and allocation != IngressClass.HEALTH:
            await _reject(scope, receive, send, 503, DRAINING_CODE, discard=self.draining_discard)
            return
        if runtime is None or not runtime.limits.enabled:
            await self.app(scope, receive, send)
            return
        gate = runtime.gate(allocation)
        started, outcome = perf_counter(), "admitted"
        ingress_waiters.labels(allocation.value).inc()
        try:
            await gate.acquire(timeout_seconds=runtime.limits.queue_timeout_ms / 1000)
        except (CapacityGateFull, CapacityGateTimedOut):
            outcome = "rejected"
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            ingress_waiters.labels(allocation.value).dec()
            ingress_queue_seconds.labels(allocation.value, outcome).observe(
                perf_counter() - started
            )
        if outcome == "rejected":
            await _reject(scope, receive, send, 503, "gateway_ingress_full")
            return
        file_upload = is_file_upload_request(route_path, method)
        body: _BufferedBody | _StreamingUploadBody = (
            _StreamingUploadBody(runtime) if file_upload else _BufferedBody(runtime, allocation)
        )
        ingress_active.labels(allocation.value).inc()
        try:
            # A request queued before the signal has not yet been admitted.
            if lifecycle is not None and lifecycle.draining and allocation != IngressClass.HEALTH:
                await _reject(
                    scope, receive, send, 503, DRAINING_CODE, discard=self.draining_discard
                )
                return
            if isinstance(body, _StreamingUploadBody):
                await self._admitted_upload(scope, receive, send, runtime, body)
            else:
                await self._admitted(
                    scope, receive, send, runtime, body, health=allocation == IngressClass.HEALTH
                )
        finally:
            body.close()
            # BoundedCapacityGate never suspends while holding its condition
            # lock. This release cannot strand an untracked shield task.
            await gate.release()
            ingress_active.labels(allocation.value).dec()

    async def _admitted_upload(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        runtime: IngressRuntime,
        body: _StreamingUploadBody,
    ) -> None:
        try:
            length = _content_length(scope)
        except ValueError:
            await _reject(scope, receive, send, 400, "invalid_content_length")
            return
        if length is not None:
            if length > runtime.file_upload_max_body_bytes:
                await _reject(scope, receive, send, 413, "gateway_request_body_too_large")
                return
            if (
                not _has_transfer_encoding(scope)
                and runtime.upload_bytes + length > runtime.limits.upload_max_bytes
            ):
                await _reject(scope, receive, send, 503, "gateway_ingress_buffer_full")
                return
        body.expected_length = length
        response_started = False

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if not response_started and (body.rejection is not None or body.disconnected):
                # Discard downstream fallback error responses (such as FastAPI's
                # generic 400 body-parse error) so ingress emits its rejection once.
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            # Stream chunks directly to the multipart parser so large uploads
            # spool to disk instead of sitting whole in process memory.
            await self.app(scope, body.wrap(receive), tracked_send)
        except (
            IngressBodyLimit,
            IngressBufferFull,
            IngressBodyTimeout,
            IngressInvalidContentLength,
            ClientDisconnect,
        ):
            if response_started:
                raise
        if body.rejection is not None:
            if response_started:
                raise RuntimeError("upload rejection occurred after response started")
            status_code, code = body.rejection
            await _reject(scope, receive, send, status_code, code)

    async def _admitted(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        runtime: IngressRuntime,
        body: _BufferedBody,
        *,
        health: bool,
    ) -> None:
        try:
            length = _content_length(scope)
        except ValueError:
            await _reject(scope, receive, send, 400, "invalid_content_length")
            return
        if length is not None and length > runtime.limits.max_body_bytes:
            await _reject(scope, receive, send, 413, "gateway_request_body_too_large")
            return
        if health:
            # Health/metrics do not consume request bodies; retain server read
            # backpressure and keep their allocation independent of uploads.
            await self.app(scope, receive, send)
            return
        try:
            async with asyncio.timeout(runtime.limits.body_timeout_seconds):
                connected = await body.read(receive)
        except IngressBodyLimit:
            await _reject(scope, receive, send, 413, "gateway_request_body_too_large")
            return
        except IngressBufferFull:
            await _reject(scope, receive, send, 503, "gateway_ingress_buffer_full")
            return
        except TimeoutError:
            await _reject(scope, receive, send, 408, "gateway_request_body_timeout")
            return
        if connected:
            if length is not None and body.size != length:
                await _reject(scope, receive, send, 400, "invalid_content_length")
                return
            # Keep capacity through the final response and application cleanup.
            # Disconnect must not free capacity while retained work is still live.
            await self.app(scope, body.replay(receive), send)


def _content_length(scope: Scope) -> int | None:
    values = [value for key, value in scope.get("headers", ()) if key.lower() == b"content-length"]
    if not values:
        return None
    if len(values) != 1 or not values[0].isdigit() or len(values[0]) > 20:
        raise ValueError("invalid content length")
    return int(values[0])


def _has_transfer_encoding(scope: Scope) -> bool:
    return any(key.lower() == b"transfer-encoding" for key, _ in scope.get("headers", ()))


def _small_declared_body(scope: Scope) -> bool:
    # A parser can keep Content-Length beside Transfer-Encoding and use chunked
    # framing; only a body framed by Content-Length alone has a known size.
    if _has_transfer_encoding(scope):
        return False
    try:
        length = _content_length(scope)
    except ValueError:
        return False
    return length is not None and 0 < length <= DRAINING_DISCARD_MAX_BYTES


async def _discard_small_body(receive: Receive) -> None:
    received = 0
    try:
        async with asyncio.timeout(DRAINING_DISCARD_SECONDS):
            while received <= DRAINING_DISCARD_MAX_BYTES:
                message = await receive()
                if message["type"] != "http.request":
                    return
                received += len(message.get("body", b""))
                more_body = message.get("more_body", False)
                del message
                if not more_body:
                    return
    except TimeoutError:
        return


async def _reject(
    scope: Scope,
    receive: Receive,
    send: Send,
    status: int,
    code: str,
    *,
    discard: DrainingDiscardSlots | None = None,
) -> None:
    allocation = ingress_class(get_route_path(scope), scope.get("method", ""))
    # When every slot is in use, reject at once with the previous close behavior.
    if discard is not None and _small_declared_body(scope) and discard.try_acquire():
        try:
            await _discard_small_body(receive)
        finally:
            discard.release()
    ingress_rejections.labels(allocation.value, code).inc()
    headers = {"Retry-After": "1"} if status == 503 else {}
    # An immediate close can erase an early response if upload bytes still arrive.
    # For a valid retryable HTTP/1.1 request, the server parser discards that body
    # under its existing idle deadline. Invalid framing and HTTP/1.0 still close.
    if scope.get("http_version", "1.1").startswith("1.") and (
        status != 503 or scope.get("http_version", "1.1") != "1.1" or code == DRAINING_CODE
    ):
        # A draining pod closes the connection so a keep-alive client, such as
        # an API pod calling the accounting request role, reconnects to a pod
        # that is still serving instead of being refused for the whole drain.
        headers["Connection"] = "close"
    response = JSONResponse(
        {
            "error": {
                "message": "Gateway request admission failed",
                "type": "gateway_error",
                "code": code,
            }
        },
        status_code=status,
        headers=headers,
    )
    if get_route_path(scope).rstrip("/") in {
        "/v1/messages",
        "/v1/messages/count_tokens",
        "/messages",
    }:
        response = anthropic_error_response(
            status_code=status, message="Gateway request admission failed", headers=headers
        )
    await response(scope, receive, send)
