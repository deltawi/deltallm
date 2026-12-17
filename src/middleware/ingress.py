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
    """Stream file upload chunks without buffering the whole body in memory.

    The upload holds a byte charge until the request ends because the multipart
    parser and storage keep spooled copies on local disk until then. A declared
    Content-Length is charged when the route first reads the body, before any
    body byte arrives, so concurrent uploads cannot each fill part of the budget
    and all fail. Authentication runs before that read, so a slow auth check
    does not hold byte budget. Each receive has an idle deadline
    (body_timeout_seconds) and the whole body has a wall-clock deadline
    (upload_timeout_seconds), so slow links can finish a large file, but a slow
    or stalled client cannot keep an upload slot without limit.
    """

    def __init__(self, runtime: IngressRuntime) -> None:
        self.runtime = runtime
        self.expected_length: int | None = None
        self.size = 0
        self.reserved = 0
        self.declared = 0
        self.rejection: tuple[int, str] | None = None
        self.disconnected = False
        self.complete = False
        self._deadline: float | None = None

    def start(self) -> float:
        """Start the total upload deadline and return it as an event-loop time."""
        if self._deadline is None:
            self._deadline = (
                asyncio.get_running_loop().time() + self.runtime.limits.upload_timeout_seconds
            )
        return self._deadline

    def reserve(self, size: int) -> None:
        self.runtime.reserve_upload_bytes(size)
        self.reserved += size

    def wrap(self, receive: Receive) -> Receive:
        async def wrapped() -> Message:
            if self.complete:
                return await receive()
            if self.declared > self.reserved:
                try:
                    self.reserve(self.declared - self.reserved)
                except IngressBufferFull:
                    self.rejection = (503, "gateway_ingress_buffer_full")
                    raise
            loop = asyncio.get_running_loop()
            deadline = self.start()
            idle_deadline = loop.time() + self.runtime.limits.body_timeout_seconds
            try:
                async with asyncio.timeout_at(min(idle_deadline, deadline)):
                    message = await receive()
            except TimeoutError as exc:
                self.rejection = (408, "gateway_request_body_timeout")
                raise IngressBodyTimeout from exc
            if message["type"] == "http.disconnect":
                self.complete = True
                self.disconnected = True
                return message
            if message["type"] != "http.request":
                return message
            chunk_len = len(message.get("body", b""))
            if self.size + chunk_len > self.runtime.file_upload_max_body_bytes:
                self.rejection = (413, "gateway_request_body_too_large")
                raise IngressBodyLimit
            if self.size + chunk_len > self.reserved:
                try:
                    self.reserve(self.size + chunk_len - self.reserved)
                except IngressBufferFull:
                    self.rejection = (503, "gateway_ingress_buffer_full")
                    # The server has no body bytes left to read after the last
                    # chunk, so the 503 can keep the connection.
                    self.complete = not message.get("more_body", False)
                    raise
            self.size += chunk_len
            more_body = bool(message.get("more_body", False))
            if self.expected_length is not None and (
                self.size > self.expected_length
                or (not more_body and self.size != self.expected_length)
            ):
                self.rejection = (400, "invalid_content_length")
                raise IngressInvalidContentLength
            if loop.time() >= deadline:
                # Time spent between receives, such as spooling a part to disk,
                # also counts against the total upload deadline.
                self.rejection = (408, "gateway_request_body_timeout")
                raise IngressBodyTimeout
            if not more_body:
                self.complete = True
            return message

        return wrapped

    def close(self) -> None:
        if self.reserved:
            self.runtime.release_upload_bytes(self.reserved)
        self.reserved = 0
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
        allocation = ingress_class(get_route_path(scope), scope.get("method", ""))
        lifecycle: ProcessLifecycle | None = getattr(
            getattr(application, "state", None), "process_lifecycle", None
        )
        if lifecycle is not None and lifecycle.draining and allocation != IngressClass.HEALTH:
            await _reject(scope, receive, send, 503, DRAINING_CODE, discard=self.draining_discard)
            return
        if runtime is None or not runtime.limits.enabled:
            if allocation == IngressClass.UPLOAD:
                await _close_unread_upload(
                    self.app,
                    scope,
                    receive,
                    send,
                    None if runtime is None else runtime.limits.upload_timeout_seconds,
                )
                return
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
            await _reject(
                scope,
                receive,
                send,
                503,
                "gateway_ingress_full",
                close=allocation == IngressClass.UPLOAD,
            )
            return
        body: _BufferedBody | _StreamingUploadBody = (
            _StreamingUploadBody(runtime)
            if allocation == IngressClass.UPLOAD
            else _BufferedBody(runtime, allocation)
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
                await _reject(
                    scope, receive, send, 413, "gateway_request_body_too_large", close=True
                )
                return
            if not _has_transfer_encoding(scope):
                # Charge the declared size at the first read, before any body
                # byte arrives. Two uploads that fit alone must not both start,
                # fill the budget, and both fail.
                if length > runtime.limits.upload_max_bytes:
                    # The declared size can never fit the upload budget.
                    await _reject(
                        scope, receive, send, 503, "gateway_ingress_buffer_full", close=True
                    )
                    return
                body.declared = length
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
                if not body.complete and _unread_http1_body(scope):
                    # The route answered (for example 401 or 404) before it read
                    # the upload. Close the connection so unread body bytes cannot
                    # keep the socket open after ingress releases its slot.
                    message = _with_connection_close(message)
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
            # Close the connection when unread body bytes remain. Otherwise a
            # client that trickles the rest of the body can keep the socket open
            # after ingress releases its slot.
            await _reject(scope, receive, send, status_code, code, close=not body.complete)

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


async def _close_unread_upload(
    app: ASGIApp,
    scope: Scope,
    receive: Receive,
    send: Send,
    timeout_seconds: float | None,
) -> None:
    """Bound an upload without admission and close it if the body stays unread.

    The upload route checks the API key before it reads the body. Without
    admission, unread body bytes that arrive after a 401 would otherwise keep
    an HTTP/1.1 connection open. The total upload deadline also applies, so a
    credential accepted before a slow upload is not used without a time limit.
    """
    complete = False
    timed_out = False
    response_started = False
    deadline: float | None = None

    async def tracked_receive() -> Message:
        nonlocal complete, timed_out, deadline
        if complete or timeout_seconds is None:
            message = await receive()
        else:
            loop = asyncio.get_running_loop()
            if deadline is None:
                deadline = loop.time() + timeout_seconds
            try:
                async with asyncio.timeout_at(deadline):
                    message = await receive()
            except TimeoutError as exc:
                timed_out = True
                raise IngressBodyTimeout from exc
            if message["type"] == "http.request" and loop.time() >= deadline:
                timed_out = True
                raise IngressBodyTimeout
        if message["type"] == "http.disconnect" or (
            message["type"] == "http.request" and not message.get("more_body", False)
        ):
            complete = True
        return message

    async def tracked_send(message: Message) -> None:
        nonlocal response_started
        if timed_out and not response_started:
            # Ingress sends the timeout response once, as with admission on.
            return
        if message["type"] == "http.response.start":
            response_started = True
            if not complete and _unread_http1_body(scope):
                message = _with_connection_close(message)
        await send(message)

    try:
        await app(scope, tracked_receive, tracked_send)
    except IngressBodyTimeout:
        if response_started:
            raise
    if timed_out:
        if response_started:
            raise RuntimeError("upload timeout occurred after response started")
        await _reject(scope, receive, send, 408, "gateway_request_body_timeout", close=not complete)


def _unread_http1_body(scope: Scope) -> bool:
    return _declares_body(scope) and scope.get("http_version", "1.1").startswith("1.")


def _with_connection_close(message: Message) -> Message:
    return {
        **message,
        "headers": [
            *[
                (key, value)
                for key, value in message.get("headers", [])
                if key.lower() != b"connection"
            ],
            (b"connection", b"close"),
        ],
    }


def _declares_body(scope: Scope) -> bool:
    if _has_transfer_encoding(scope):
        return True
    try:
        length = _content_length(scope)
    except ValueError:
        return True
    return bool(length)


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
    close: bool = False,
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
        close or status != 503 or scope.get("http_version", "1.1") != "1.1" or code == DRAINING_CODE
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
