"""Per-process admission and retained request-body ownership, before dependencies."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import logging
from typing import Any

from src.concurrency import BoundedCapacityGate
from src.config_startup import startup_field_values
from src.metrics.admission import ingress_active, ingress_bytes

logger = logging.getLogger(__name__)

# Ingress admission refused the request before any handler ran it.
DRAINING_CODE = "gateway_draining"

# Multipart boundaries, part headers, and form fields around an uploaded file.
FILE_UPLOAD_MULTIPART_OVERHEAD_BYTES = 64 * 1024
DEFAULT_FILE_UPLOAD_MAX_BYTES = 52_428_800


class IngressClass(StrEnum):
    INFERENCE = "inference"
    CONTROL = "control"
    HEALTH = "health"
    # POST /v1/files: streamed to disk with its own slots and byte budget, so
    # long uploads cannot take the control slots that admin and batch use.
    UPLOAD = "upload"


UPLOAD_ALLOCATION = IngressClass.UPLOAD.value


INFERENCE_PATHS = frozenset(
    prefix + suffix
    for prefix in ("", "/v1")
    for suffix in (
        "/chat/completions",
        "/completions",
        "/responses",
        "/messages",
        "/messages/count_tokens",
        "/embeddings",
        "/images/generations",
        "/audio/speech",
        "/audio/transcriptions",
        "/rerank",
    )
)
HEALTH_PATHS = frozenset(
    {
        "/health",
        "/health/liveliness",
        "/health/readiness",
        "/metrics",
        "/health/deployments",
        "/health/fallback-events",
        "/internal/accounting/v1/health",
    }
)
FILE_UPLOAD_PATHS = frozenset({"/v1/files"})


def ingress_class(path: str, method: str) -> IngressClass:
    # The router answers /v1/files/ with a redirect before it reads the body,
    # so only the exact upload path streams. Other forms stay buffered.
    if method == "POST" and path in FILE_UPLOAD_PATHS:
        return IngressClass.UPLOAD
    path = path.rstrip("/")
    if method in {"GET", "HEAD"} and path in HEALTH_PATHS:
        return IngressClass.HEALTH
    if method == "POST" and path in INFERENCE_PATHS:
        return IngressClass.INFERENCE
    return IngressClass.CONTROL


@dataclass(frozen=True)
class IngressLimits:
    enabled: bool = False
    max_active: int = 100
    max_waiters: int = 0
    queue_timeout_ms: int = 10
    max_body_bytes: int = 32 * 1024 * 1024
    max_buffered_bytes: int = 64 * 1024 * 1024
    body_timeout_seconds: float = 10.0
    health_max_active: int = 4
    control_max_active: int = 16
    control_max_buffered_bytes: int = 64 * 1024 * 1024
    upload_max_active: int = 4
    upload_max_bytes: int = 224 * 1024 * 1024
    upload_timeout_seconds: float = 300.0

    @classmethod
    def from_settings(cls, general: Any, environment: Any) -> IngressLimits:
        return cls(**startup_field_values(cls(), general, environment, prefix="gateway_ingress_"))


class IngressBodyLimit(RuntimeError):
    pass


class IngressBufferFull(RuntimeError):
    pass


class IngressBodyTimeout(RuntimeError):
    pass


class IngressInvalidContentLength(RuntimeError):
    pass


class IngressRuntime:
    def __init__(
        self,
        limits: IngressLimits,
        *,
        file_upload_max_bytes: int = DEFAULT_FILE_UPLOAD_MAX_BYTES,
        file_upload_overhead_bytes: int = FILE_UPLOAD_MULTIPART_OVERHEAD_BYTES,
    ) -> None:
        self.limits = limits
        self.file_upload_max_bytes = file_upload_max_bytes
        self.file_upload_overhead_bytes = file_upload_overhead_bytes
        self.file_upload_max_body_bytes = file_upload_max_bytes + file_upload_overhead_bytes
        # A ready idle pod must expose zero to the HPA. Merely constructing the
        # labelled child preserves any existing lifetimes in an embedded runtime.
        for allocation in IngressClass:
            ingress_active.labels(allocation.value)
        self.requests = BoundedCapacityGate(
            concurrency=limits.max_active, max_waiters=limits.max_waiters
        )
        self.health = BoundedCapacityGate(concurrency=limits.health_max_active, max_waiters=0)
        self.control = BoundedCapacityGate(concurrency=limits.control_max_active, max_waiters=0)
        self.upload = BoundedCapacityGate(concurrency=limits.upload_max_active, max_waiters=0)
        self._buffered_bytes = {allocation: 0 for allocation in IngressClass}
        self._upload_bytes = 0

    @property
    def buffered_bytes(self) -> int:
        return self._buffered_bytes[IngressClass.INFERENCE]

    @property
    def upload_bytes(self) -> int:
        return self._upload_bytes

    def gate(self, allocation: IngressClass) -> BoundedCapacityGate:
        return {
            IngressClass.INFERENCE: self.requests,
            IngressClass.CONTROL: self.control,
            IngressClass.HEALTH: self.health,
            IngressClass.UPLOAD: self.upload,
        }[allocation]

    def reserve_bytes(self, size: int, allocation: IngressClass = IngressClass.INFERENCE) -> None:
        # This runtime is owned by one ASGI event loop. No await separates
        # checking, charging, and releasing its byte budget.
        limit = (
            self.limits.control_max_buffered_bytes
            if allocation == IngressClass.CONTROL
            else self.limits.max_buffered_bytes
        )
        if self._buffered_bytes[allocation] + size > limit:
            raise IngressBufferFull
        self._buffered_bytes[allocation] += size
        ingress_bytes.labels(allocation.value).inc(size)

    def release_bytes(self, size: int, allocation: IngressClass = IngressClass.INFERENCE) -> None:
        self._buffered_bytes[allocation] -= size
        ingress_bytes.labels(allocation.value).dec(size)

    def reserve_upload_bytes(self, size: int) -> None:
        if size <= 0:
            return
        if self._upload_bytes + size > self.limits.upload_max_bytes:
            raise IngressBufferFull
        self._upload_bytes += size
        ingress_bytes.labels(UPLOAD_ALLOCATION).inc(size)

    def release_upload_bytes(self, size: int) -> None:
        if not size:
            return
        self._upload_bytes -= size
        ingress_bytes.labels(UPLOAD_ALLOCATION).dec(size)


def initialize_ingress(app: Any, general: Any, environment: Any) -> None:
    limits = IngressLimits.from_settings(general, environment)
    max_file_bytes = int(
        getattr(general, "embeddings_batch_max_file_bytes", DEFAULT_FILE_UPLOAD_MAX_BYTES)
    )
    runtime = IngressRuntime(limits, file_upload_max_bytes=max_file_bytes)
    if limits.enabled and limits.upload_max_bytes < runtime.file_upload_max_body_bytes:
        logger.warning(
            "Batch file upload limit exceeds ingress upload budget: "
            "embeddings_batch_max_file_bytes (%d) plus multipart overhead (%d) "
            "is larger than gateway_ingress_upload_max_bytes (%d)",
            max_file_bytes,
            runtime.file_upload_overhead_bytes,
            limits.upload_max_bytes,
        )
    app.state.ingress_runtime = runtime
