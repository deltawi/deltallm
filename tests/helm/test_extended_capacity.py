import json
import shutil
import subprocess

import pytest
import yaml
from pydantic import SecretStr

from src.bootstrap.capacity_contract import DeploymentCapacityContract
from src.bootstrap.dependency_capacity import DependencyAllocationSnapshot
from src.capacity_runtime_policy import CapacityRuntimePolicy
from src.config import AppConfig, Settings
from src.deployment_capacity_report import CapacityReport
from src.deployment_capacity_settings import DeploymentCapacitySettings
from tests.helm.test_batch_worker_split import HELM_CHART_DIR, _render, _render_error
from tests.helm.test_dependency_capacity import capacity

pytestmark = pytest.mark.helm


def report(*args):
    return CapacityReport.model_validate_json(capacity(_render(*args))["report.json"])


@pytest.mark.parametrize("overlay", ["values.yaml", "values-eval.yaml", "values-production.yaml"])
def test_report_is_typed_and_preserves_role_and_pool_inventory(overlay):
    result = report("-f", str(HELM_CHART_DIR / overlay))
    assert result.schema_version == 1
    api = result.roles["api"]
    assert api.pools.upstream_http == 500
    assert api.pools.control_http == 100
    assert api.pools.redis_critical == 64
    assert api.pools.redis_cache == 32
    assert api.file_descriptors.python > 500 + 100 + 96
    assert result.provider_domains["local-mock"].enforcement == "workload-envelope"


@pytest.mark.parametrize(
    "setting,message",
    [
        ("fileDescriptors.processLimit=1", "Python file descriptor"),
        ("fileDescriptors.engineLimit=1", "Prisma file descriptor"),
        ("fileDescriptors.nodeLimit=1", "Node file descriptor"),
        ("fileDescriptors.maxPodsPerNode=2", "Node placement allowance"),
        ("auxiliaryHttpConnectionsPerProcess=19", "auxiliary HTTP"),
        ("providerDomains.local-mock.rpm=9099", "RPM allocation"),
        ("providerDomains.local-mock.tpm=1", "TPM allocation"),
        ("providerDomains.local-mock.concurrency=1", "concurrent transport"),
        ("providerDomains.local-mock=null", "providerDomains"),
        ("proxyPoolsPerClient=-1", "proxyPoolsPerClient"),
        ("unexpectedAllocation=10", "unexpectedAllocation"),
    ],
)
def test_each_extended_budget_rejects_unsafe_or_unknown_inputs(setting, message):
    error = _render_error(
        "--set",
        "dependencyCapacity.extended.enabled=true",
        "--set",
        "dependencyCapacity.extended." + setting,
    )
    assert message in error


def test_provider_exact_boundary_and_proxy_multiplicity():
    result = report(
        "--set",
        "dependencyCapacity.extended.enabled=true",
        "--set",
        "dependencyCapacity.extended.providerDomains.local-mock.rpm=9100",
        "--set",
        "dependencyCapacity.extended.proxyPoolsPerClient=2",
    )
    assert result.provider_domains["local-mock"].rpm == 9100
    assert result.provider_domains["local-mock"].concurrency == 5 * 1500 + 10
    assert result.roles["api"].pools.upstream_http == 1500
    assert result.roles["api"].pools.control_http == 300


def test_split_redis_validates_each_physical_domain():
    args = (
        "--set",
        "dependencyCapacity.extended.cacheRedis.separate=true",
        "--set",
        "dependencyCapacity.redisMaxClients=384",
        "--set",
        "dependencyCapacity.extended.cacheRedis.maxClients=224",
    )
    assert report(*args).redis_critical_connections == 320
    assert "cache Redis" in _render_error(
        *args, "--set", "dependencyCapacity.extended.cacheRedis.maxClients=223"
    )
    assert "Peak Redis" in _render_error(*args, "--set", "dependencyCapacity.redisMaxClients=383")


def test_migration_and_other_clients_count_in_addition_to_operating_reserve():
    result = report(
        "--set",
        "dependencyCapacity.extended.postgresqlMigrationConnections=3",
        "--set",
        "dependencyCapacity.extended.postgresqlOtherConnections=7",
        "--set",
        "dependencyCapacity.extended.redisOtherClients=9",
    )
    assert result.postgresql_connections == 160 + 3 + 7
    assert result.redis_connections == 544 + 9


@pytest.mark.parametrize("replicas", [2, 3, 4])
def test_experiment_uses_one_profile_and_varies_only_fixed_replicas(replicas):
    docs = _render(
        "-f",
        str(HELM_CHART_DIR / "values-production.yaml"),
        "-f",
        str(HELM_CHART_DIR / "values-capacity-experiment.yaml"),
        "--set",
        f"replicaCount={replicas}",
    )
    deployment = next(doc for doc in docs if doc["kind"] == "Deployment")
    assert deployment["spec"]["replicas"] == replicas
    assert deployment["spec"]["template"]["spec"]["containers"][0]["resources"] == {
        "requests": {"cpu": "1", "memory": "2Gi"},
        "limits": {"cpu": "2", "memory": "4Gi"},
    }
    result = CapacityReport.model_validate_json(capacity(docs)["report.json"])
    assert result.roles["api"].peak_processes == replicas * 3 + 1


def test_experiment_hpa_window_is_short_but_covers_termination_grace():
    def window(*overlays: str) -> tuple[int, int]:
        args = []
        for overlay in overlays:
            args += ["-f", str(HELM_CHART_DIR / overlay)]
        docs = _render(*args, "--set", "autoscaling.enabled=true")
        hpa = next(doc for doc in docs if doc["kind"] == "HorizontalPodAutoscaler")
        deployment = next(doc for doc in docs if doc["kind"] == "Deployment")
        return (
            hpa["spec"]["behavior"]["scaleDown"]["stabilizationWindowSeconds"],
            deployment["spec"]["template"]["spec"]["terminationGracePeriodSeconds"],
        )

    # The acceptance run waits out this window, so the experiment keeps it short;
    # production keeps its own value.
    assert window("values-production.yaml") == (300, 90)
    assert window("values-production.yaml", "values-capacity-experiment.yaml") == (90, 90)


def test_runtime_bootstrap_checks_the_actual_rendered_contract(tmp_path, monkeypatch):
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    docs = _render(
        "-f",
        str(HELM_CHART_DIR / "values-production.yaml"),
        "-f",
        str(HELM_CHART_DIR / "values-production-strict.yaml"),
    )
    contract = tmp_path / "report.json"
    contract.write_text(capacity(docs)["report.json"])
    raw = next(doc["data"]["config.yaml"] for doc in docs if "config.yaml" in doc.get("data", {}))
    config = yaml.safe_load(raw)
    config["general_settings"]["deployment_capacity_path"] = str(contract)
    config["general_settings"]["batch_webhook_encryption_key"] = None
    config["general_settings"]["mcp_oauth_encryption_key"] = None
    app_config = AppConfig.model_validate(config)
    settings = Settings(database_url="postgresql://fixture:fixture@fixture/db")
    snapshot = DependencyAllocationSnapshot.build(app_config, settings)
    snapshot.validate_deployment(app_config, settings)
    app_config.general_settings.upstream_http_max_connections = 501
    with pytest.raises(RuntimeError, match="policy requires a restart"):
        snapshot.validate_deployment(app_config, settings)
    app_config.general_settings.upstream_http_max_connections = 500
    monkeypatch.setenv("HTTP_PROXY", "http://fixture.invalid:8080")
    with pytest.raises(RuntimeError, match="Proxy transport count"):
        snapshot.validate_deployment(app_config, settings)
    assert json.loads(contract.read_text())["extended"] is True


def test_report_reader_rejects_unbounded_unknown_or_missing_data_without_leaking_it(tmp_path):
    valid = json.loads(
        capacity(_render("-f", str(HELM_CHART_DIR / "values-production.yaml")))["report.json"]
    )
    path = tmp_path / "operator-secret-name.json"
    for broken in (
        {**valid, "unexpectedOperatorInput": "sensitive-value"},
        {**valid, "roles": {}},
        {**valid, "peakProcesses": -1},
    ):
        path.write_text(json.dumps(broken))
        with pytest.raises(RuntimeError, match="missing or invalid") as error:
            CapacityReport.read(path)
        assert "sensitive-value" not in str(error.value)
        assert "operator-secret-name" not in str(error.value)
    path.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    with pytest.raises(RuntimeError, match="missing or invalid"):
        CapacityReport.read(path)


def test_role_override_uses_the_same_pool_schema_and_budget():
    schema = json.loads((HELM_CHART_DIR / "values.schema.json").read_text())
    general = schema["properties"]["config"]["properties"]["general_settings"]
    role_general = schema["properties"]["api"]["properties"]["config"]["properties"][
        "general_settings"
    ]
    assert role_general["$ref"] == "#/properties/config/properties/general_settings"
    assert general["properties"]["db_pool_size"]["maximum"] == 10000
    error = _render_error("--set", "api.config.general_settings.db_pool_size=10001")
    # Helm versions use different field paths and number separators.
    error = error.replace("/", ".").replace(",", "")
    assert "schema" in error
    assert "api.config.general_settings.db_pool_size" in error
    assert "10000" in error
    assert "PostgreSQL" in _render_error("--set", "api.config.general_settings.db_pool_size=1000")


def test_redis_db_number_and_omitted_default_port_do_not_claim_a_split_server():
    allocation = report("--set", "dependencyCapacity.extended.cacheRedis.separate=true")
    config = AppConfig()
    config.general_settings.redis_bulk_url = SecretStr("redis://redis:6379/1")
    settings = Settings(redis_url="redis://redis/0")
    contract = DeploymentCapacityContract(
        DeploymentCapacitySettings(),
        allocation,
        CapacityRuntimePolicy.from_general(config.general_settings),
    )
    with pytest.raises(RuntimeError, match="endpoint mapping"):
        contract._validate_redis_domain(config, settings)


def realtime_capacity(*args):
    return report(
        "--set",
        "dependencyCapacity.extended.enabled=true",
        "--set",
        "config.general_settings.realtime.enabled=true",
        "--set",
        "config.general_settings.spend_ingestion_mode=outbox",
        *args,
    )


def test_realtime_sockets_count_toward_provider_transport_and_local_reserves():
    allocation = realtime_capacity()
    assert allocation.provider_domains["local-mock"].concurrency == (
        allocation.roles["api"].peak_processes * (500 + 64) + 10
    )
    config = AppConfig(general_settings={"realtime": {"enabled": True}})
    settings = Settings()
    contract = DeploymentCapacityContract(
        DeploymentCapacitySettings(),
        allocation,
        CapacityRuntimePolicy.from_general(config.general_settings),
    )
    contract._validate_realtime_capacity(config, settings)
    for changed, message in (
        (
            allocation.model_copy(
                update={
                    "file_descriptors": allocation.file_descriptors.model_copy(
                        update={"inbound_connections_per_process": 183}
                    )
                }
            ),
            "inbound connection",
        ),
        (
            allocation.model_copy(
                update={
                    "roles": {
                        "api": allocation.roles["api"].model_copy(
                            update={
                                "pools": allocation.roles["api"].pools.model_copy(
                                    update={"auxiliary_http": 83}
                                )
                            }
                        )
                    }
                }
            ),
            "auxiliary HTTP",
        ),
    ):
        invalid = DeploymentCapacityContract(contract.settings, changed, contract.policy)
        with pytest.raises(RuntimeError, match=message):
            invalid._validate_realtime_capacity(config, settings)


@pytest.mark.parametrize(
    "override,message",
    [
        ("auxiliaryHttpConnectionsPerProcess=83", "Realtime upstream sockets"),
        ("fileDescriptors.inboundConnectionsPerProcess=183", "Realtime and HTTP admission"),
        ("providerDomains.local-mock.concurrency=2510", "concurrent transport"),
    ],
)
def test_chart_rejects_realtime_capacity_that_only_covers_http(override, message):
    error = _render_error(
        "--set",
        "dependencyCapacity.extended.enabled=true",
        "--set",
        "config.general_settings.realtime.enabled=true",
        "--set",
        "config.general_settings.spend_ingestion_mode=outbox",
        "--set",
        "dependencyCapacity.extended." + override,
    )
    assert message in error


def test_named_upstream_proxies_add_upstream_pools_only():
    result = report(
        "--set",
        "dependencyCapacity.extended.enabled=true",
        "--set",
        "dependencyCapacity.extended.providerDomains.local-mock.rpm=9100",
        "--set",
        "config.general_settings.upstream_proxies.corp=http://egress.internal:3128",
    )
    assert result.roles["api"].pools.upstream_http == 1000
    assert result.roles["api"].pools.control_http == 100


def _render_without_quotas(*overlays: str):
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is not installed")
    command = [helm, "template", "deltallm", str(HELM_CHART_DIR), "--set", "image.tag=1.0.0"]
    command += ["--set", "secret.values.masterKey=sk-testmasterkey1234567890A1"]
    command += ["--set", "secret.values.saltKey=test-salt-key-1234567890"]
    for overlay in overlays:
        command += ["-f", str(HELM_CHART_DIR / overlay)]
    return subprocess.run(command, check=False, capture_output=True, text=True)


def test_production_profile_renders_without_provider_quotas_until_strict_checks_are_added():
    plain = _render_without_quotas("values-production.yaml")
    assert plain.returncode == 0, plain.stderr
    general = next(
        yaml.safe_load(doc["data"]["config.yaml"])["general_settings"]
        for doc in yaml.safe_load_all(plain.stdout)
        if doc and doc["kind"] == "ConfigMap" and "config.yaml" in doc.get("data", {})
    )
    assert general["deployment_capacity_path"] is None
    strict = _render_without_quotas("values-production.yaml", "values-production-strict.yaml")
    assert strict.returncode != 0
    assert "explicit providerDomains" in strict.stderr


def test_startup_checks_http_admission_against_inbound_allocation_without_realtime():
    allocation = report(
        "--set",
        "dependencyCapacity.extended.enabled=true",
        "--set",
        "config.general_settings.gateway_ingress_enabled=true",
        "--set",
        # 100 inference + 16 control + 4 health + 4 upload permits.
        "dependencyCapacity.extended.fileDescriptors.inboundConnectionsPerProcess=124",
    )
    general = {"gateway_ingress_enabled": True}
    contract = DeploymentCapacityContract(
        DeploymentCapacitySettings(),
        allocation,
        CapacityRuntimePolicy.from_general(AppConfig(general_settings=general).general_settings),
    )
    contract._validate_realtime_capacity(AppConfig(general_settings=general), Settings())
    # A startup override, such as a database setting, can raise permits above
    # the allocation that the chart sized.
    raised = {**general, "gateway_ingress_max_active": 101}
    with pytest.raises(RuntimeError, match="HTTP admission exceeds"):
        contract._validate_realtime_capacity(AppConfig(general_settings=raised), Settings())
    assert allocation.roles["api"].file_descriptors.upload_slots == 4
    raised = {**general, "gateway_ingress_upload_max_active": 5}
    with pytest.raises(RuntimeError, match="Upload permits exceed the file descriptor"):
        contract._validate_realtime_capacity(AppConfig(general_settings=raised), Settings())
