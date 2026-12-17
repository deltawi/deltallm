"""Validate Helm allocations at bootstrap, before opening owned dependencies."""

from __future__ import annotations

from dataclasses import dataclass
import resource

from src.config import AppConfig, Settings
from src.capacity_runtime_policy import CapacityRuntimePolicy
from src.deployment_capacity_report import CapacityReport, PoolAllocation
from src.deployment_capacity_settings import DeploymentCapacitySettings, resolve_capacity_settings
from src.ingress import IngressLimits
from src.realtime.config import RealtimeSettings
from src.redis_runtime import redis_connection_options, startup_setting
from src.bootstrap.accounting_config import read_accounting_settings


@dataclass(frozen=True)
class DeploymentCapacityContract:
    settings: DeploymentCapacitySettings
    report: CapacityReport
    policy: CapacityRuntimePolicy

    @classmethod
    def load(cls, config: AppConfig, settings: Settings) -> DeploymentCapacityContract | None:
        allocation = resolve_capacity_settings(config.general_settings, settings)
        if allocation.deployment_capacity_path is None:
            return None
        report = CapacityReport.read(allocation.deployment_capacity_path)
        if not report.extended or allocation.deployment_capacity_role not in report.roles:
            raise RuntimeError("Deployment capacity report does not govern this process role")
        policy = CapacityRuntimePolicy.from_general(config.general_settings)
        if report.production:
            policy.validate_production(
                role=allocation.deployment_capacity_role,
                accounting_worker_present="accountingWorker" in report.roles,
                accounting_request_present="accountingRequest" in report.roles,
            )
        return cls(allocation, report, policy)

    def validate(
        self, config: AppConfig, settings: Settings, *, database: int, critical: int, cache: int
    ) -> None:
        from src.upstream_http import (
            CONTROL_HTTP_MAX_CONNECTIONS,
            build_upstream_http_limits,
            environment_proxy_pool_count,
            upstream_proxy_pool_count,
        )

        if resolve_capacity_settings(config.general_settings, settings) != self.settings:
            raise RuntimeError("Deployment capacity settings require a restart")
        if CapacityRuntimePolicy.from_general(config.general_settings) != self.policy:
            raise RuntimeError("Deployment capacity policy requires a restart")
        self._validate_pooler(settings)
        proxies = environment_proxy_pool_count()
        if proxies != self.report.proxy_pools_per_client:
            raise RuntimeError("Proxy transport count differs from deployment capacity allocation")
        limits = build_upstream_http_limits(config.general_settings)
        accounting = read_accounting_settings(config.general_settings, settings)
        actual = PoolAllocation(
            postgresql=database,
            redis_critical=critical,
            redis_cache=cache,
            upstream_http=(limits.max_connections or 0)
            * (1 + proxies + upstream_proxy_pool_count(config.general_settings)),
            control_http=CONTROL_HTTP_MAX_CONNECTIONS * (1 + proxies),
            # Optional SDK/callback transports are an explicit operator reserve,
            # not a counted application-owned pool. Do not claim runtime parity.
            auxiliary_http=0,
            accounting_http=(
                2 * accounting.accounting_rpc_max_connections
                if accounting.accounting_execution_mode == "local_journal"
                else 0
            ),
        )
        self._validate_pools(actual)
        self._validate_realtime_capacity(config, settings)
        self._validate_descriptors()
        self._validate_redis_domain(config, settings)

    def validate_minimal(self, config: AppConfig, settings: Settings, *, database: int) -> None:
        if resolve_capacity_settings(config.general_settings, settings) != self.settings:
            raise RuntimeError("Deployment capacity settings require a restart")
        if CapacityRuntimePolicy.from_general(config.general_settings) != self.policy:
            raise RuntimeError("Deployment capacity policy requires a restart")
        accounting = read_accounting_settings(config.general_settings, settings)
        if (
            accounting.accounting_execution_mode != "local_journal"
            or self.settings.deployment_capacity_role
            not in {"accountingRequest", "accountingWorker"}
        ):
            raise RuntimeError("Minimal allocation requires a native accounting role")
        self._validate_pooler(settings)
        self._validate_pools(
            PoolAllocation(
                postgresql=database,
                redis_critical=0,
                redis_cache=0,
                upstream_http=0,
                control_http=0,
                auxiliary_http=0,
                accounting_http=0,
            )
        )
        role = self.report.roles[self.settings.deployment_capacity_role]
        if role.file_descriptors.engine_processes != 0:
            raise RuntimeError("Native accounting role must not allocate a Prisma engine")
        self._validate_descriptors()

    def _validate_pooler(self, settings: Settings) -> None:
        # Helm counts pooled pod pools against the pooler, not PostgreSQL. A
        # process that connects directly would exceed the PostgreSQL budget.
        pooled = self.report.postgresql_pooler_client_connections > 0
        if pooled != (settings.database_pooler_url is not None):
            raise RuntimeError("Database pooler mode differs from deployment capacity allocation")

    def _validate_pools(self, actual: PoolAllocation) -> None:
        role = self.report.roles[self.settings.deployment_capacity_role]
        if actual != role.pools.model_copy(update={"auxiliary_http": 0}):
            raise RuntimeError("Runtime pools differ from deployment capacity allocation")

    def _validate_descriptors(self) -> None:
        role = self.report.roles[self.settings.deployment_capacity_role]
        soft_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        needed = max(role.file_descriptors.python, role.file_descriptors.engine)
        if soft_limit != resource.RLIM_INFINITY and soft_limit < needed:
            raise RuntimeError("Process file descriptor limit is below deployment allocation")

    def _validate_realtime_capacity(self, config: AppConfig, settings: Settings) -> None:
        realtime = startup_setting(
            config.general_settings, settings, "realtime", RealtimeSettings()
        )
        role = self.report.roles[self.settings.deployment_capacity_role]
        if realtime.enabled and role.pools.auxiliary_http < 20 + realtime.max_connections:
            raise RuntimeError("Realtime upstream sockets exceed the auxiliary HTTP reserve")
        ingress = IngressLimits.from_settings(config.general_settings, settings)
        if not realtime.enabled and not ingress.enabled:
            return
        if ingress.enabled and ingress.upload_max_active > role.file_descriptors.upload_slots:
            # Each upload permit can hold two spool file descriptors.
            raise RuntimeError("Upload permits exceed the file descriptor allocation")
        admitted = (
            ingress.max_active
            + ingress.max_waiters
            + ingress.control_max_active
            + ingress.health_max_active
            # Upload permits exist only when ingress admission runs, as in Helm.
            + (ingress.upload_max_active if ingress.enabled else 0)
            + (realtime.max_connections if realtime.enabled else 0)
        )
        if self.report.file_descriptors.inbound_connections_per_process < admitted:
            raise RuntimeError(
                "Realtime and HTTP admission exceed the inbound connection allocation"
                if realtime.enabled
                else "HTTP admission exceeds the inbound connection allocation"
            )

    def _validate_redis_domain(self, config: AppConfig, settings: Settings) -> None:
        primary = redis_connection_options(settings, config.general_settings, "critical")
        bulk = redis_connection_options(settings, config.general_settings, "bulk")

        def domain(options: dict[str, object]) -> tuple[object, ...]:
            if options.get("path") is not None:
                return ("unix", options["path"])
            # Match redis-py's defaults; different logical DBs share maxclients.
            return (str(options.get("host", "localhost")).lower(), options.get("port", 6379))

        separate = domain(primary) != domain(bulk)
        if separate != self.report.cache_redis.separate:
            raise RuntimeError("Redis endpoint mapping differs from deployment capacity domains")
