from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

HELM = shutil.which("helm")
CHART = Path(__file__).resolve().parents[2] / "deploy/kubernetes/helm"
pytestmark = [pytest.mark.helm, pytest.mark.skipif(HELM is None, reason="helm not installed")]


def render(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            HELM,
            "template",
            "--set",
            "image.tag=pr8-test-release",
            "deltallm",
            str(CHART),
            "--set",
            "secret.values.masterKey=sk-testmasterkey1234567890A1",
            "--set",
            "secret.values.saltKey=test-salt-key-1234567890",
            "-f",
            str(CHART / "values-capacity-fixture.yaml"),
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


@pytest.mark.parametrize(
    ("name", "invalid"),
    [
        ("max_active", "0"),
        ("max_waiters", "-1"),
        ("queue_timeout_ms", "0"),
        ("max_body_bytes", "0"),
        ("max_buffered_bytes", "0"),
        ("body_timeout_seconds", "0"),
        ("health_max_active", "0"),
        ("control_max_active", "0"),
        ("control_max_buffered_bytes", "0"),
        ("upload_max_bytes", "0"),
        ("upload_timeout_seconds", "0"),
        ("upload_max_active", "0"),
    ],
)
def test_chart_rejects_invalid_ingress_budget(name: str, invalid: str) -> None:
    result = render("--set", f"config.general_settings.gateway_ingress_{name}={invalid}")
    assert result.returncode != 0
    assert f"gateway_ingress_{name}" in result.stderr


@pytest.mark.parametrize("overlay", [None, "values-eval.yaml", "values-production.yaml"])
def test_rendered_config_has_explicit_ingress_budgets(overlay: str | None) -> None:
    args = ["-f", str(CHART / overlay)] if overlay else []
    result = render(*args, "--set", "config.general_settings.gateway_ingress_enabled=true")
    assert result.returncode == 0, result.stderr
    configs = [
        item
        for item in yaml.safe_load_all(result.stdout)
        if item and item.get("kind") == "ConfigMap"
    ]
    config = next(
        yaml.safe_load(item["data"]["config.yaml"])
        for item in configs
        if "config.yaml" in item.get("data", {})
    )
    general = config["general_settings"]
    assert general["gateway_ingress_enabled"] is True
    assert general["gateway_ingress_max_active"] == 100
    assert general["gateway_ingress_max_waiters"] == 0
    assert general["gateway_ingress_max_buffered_bytes"] == 67108864
    assert general["gateway_ingress_control_max_active"] == 16
    assert general["gateway_ingress_upload_max_active"] == 4
    assert general["gateway_ingress_upload_max_bytes"] == 234881024
    assert general["gateway_ingress_upload_timeout_seconds"] == 300
    assert general["auth_fallback_max_active"] == 8


@pytest.mark.parametrize(
    "field",
    [
        "max_active",
        "max_waiters",
        "queue_timeout_ms",
        "timeout_seconds",
        "cache_timeout_seconds",
        "cache_max_bytes",
    ],
)
def test_chart_rejects_invalid_auth_fallback_limits(field) -> None:
    result = render("--set", f"config.general_settings.auth_fallback_{field}=-1")
    assert result.returncode != 0
    assert "auth_fallback_" + field in result.stderr


@pytest.mark.parametrize(
    ("upload_max_bytes", "processes", "accepted"),
    [
        ("234881024", "1", True),
        ("234881025", "1", False),
        ("234881024", "2", False),
    ],
)
def test_chart_keeps_file_upload_spool_inside_api_scratch_volume(
    upload_max_bytes: str, processes: str, accepted: bool
) -> None:
    result = render(
        "--set",
        "config.general_settings.gateway_ingress_enabled=true",
        "--set",
        "config.general_settings.embeddings_batch_enabled=true",
        "--set",
        "config.general_settings.embeddings_batch_max_file_bytes=1048576",
        "--set",
        f"config.general_settings.gateway_ingress_upload_max_bytes={upload_max_bytes}",
        "--set",
        f"dependencyCapacity.apiProcessesPerPod={processes}",
    )
    if accepted:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert "gateway_ingress_upload_max_bytes" in result.stderr


def test_chart_rejects_batch_file_limit_above_the_file_size_column() -> None:
    result = render("--set", "config.general_settings.embeddings_batch_max_file_bytes=2147483648")
    assert result.returncode != 0
    assert "embeddings_batch_max_file_bytes" in result.stderr


def test_chart_accepts_environment_reference_for_batch_file_limit() -> None:
    result = render(
        "--set", "config.general_settings.embeddings_batch_max_file_bytes=os.environ/BATCH_LIMIT"
    )
    assert result.returncode == 0, result.stderr


def test_chart_checks_http_admission_against_inbound_allocation_without_realtime() -> None:
    result = render(
        "--set",
        "config.general_settings.gateway_ingress_enabled=true",
        "--set",
        "config.general_settings.gateway_ingress_upload_max_active=32",
        "--set",
        "dependencyCapacity.extended.fileDescriptors.inboundConnectionsPerProcess=140",
        "--set",
        "dependencyCapacity.extended.enabled=true",
    )
    assert result.returncode != 0
    assert "inbound connection allocation" in result.stderr


def test_chart_checks_upload_scratch_space_on_batch_workers() -> None:
    result = render(
        "--set",
        "batchWorker.enabled=true",
        "--set",
        "batchWorker.allowUnsafeLocalStorage=true",
        "--set",
        "config.general_settings.embeddings_batch_enabled=true",
        "--set",
        "batchWorker.config.general_settings.gateway_ingress_enabled=true",
        "--set",
        "batchWorker.config.general_settings.gateway_ingress_upload_max_bytes=419430400",
    )
    assert result.returncode != 0
    assert "batchWorker" in result.stderr
    assert "gateway_ingress_upload_max_bytes" in result.stderr


def test_chart_accepts_numeric_string_batch_file_limit() -> None:
    result = render(
        "--set-string", "config.general_settings.embeddings_batch_max_file_bytes=52428800"
    )
    assert result.returncode == 0, result.stderr


def test_chart_accepts_string_forms_that_the_application_reads() -> None:
    # The application checks the range of a string value at startup.
    result = render(
        "--set-string", "config.general_settings.embeddings_batch_max_file_bytes=52_428_800"
    )
    assert result.returncode == 0, result.stderr


def test_chart_rejects_integer_batch_file_limit_above_the_column() -> None:
    result = render("--set", "config.general_settings.embeddings_batch_max_file_bytes=2147483648")
    assert result.returncode != 0
    assert "embeddings_batch_max_file_bytes" in result.stderr


def test_chart_does_not_count_upload_permits_when_ingress_is_disabled() -> None:
    # 100 + 0 + 16 + 4 inference/control/health permits and 64 Realtime sockets.
    result = render(
        "--set",
        "dependencyCapacity.extended.enabled=true",
        "--set",
        "dependencyCapacity.extended.fileDescriptors.inboundConnectionsPerProcess=184",
        "--set",
        "config.general_settings.gateway_ingress_enabled=false",
        "--set",
        "config.general_settings.realtime.enabled=true",
        "--set",
        "config.general_settings.spend_ingestion_mode=outbox",
    )
    assert result.returncode == 0, result.stderr


def test_chart_reads_a_string_false_batch_flag_as_off() -> None:
    # The application reads "false" as off, so no upload spool needs space.
    result = render(
        "--set-string",
        "config.general_settings.embeddings_batch_enabled=false",
        "--set",
        "config.general_settings.gateway_ingress_enabled=true",
        "--set",
        "config.general_settings.gateway_ingress_upload_max_bytes=419430400",
    )
    assert result.returncode == 0, result.stderr


def test_chart_checks_upload_scratch_space_when_the_ingress_flag_is_removed() -> None:
    # The environment can enable ingress at startup when the chart sets no flag.
    result = render(
        "--set",
        "config.general_settings.embeddings_batch_enabled=true",
        "--set",
        "config.general_settings.gateway_ingress_enabled=null",
        "--set",
        "config.general_settings.gateway_ingress_upload_max_bytes=419430400",
    )
    assert result.returncode != 0
    assert "gateway_ingress_upload_max_bytes" in result.stderr


def test_chart_uses_application_defaults_for_removed_permit_counts() -> None:
    # 100 + 0 + 16 + 4 (default health permits) + 4 upload permits = 124.
    result = render(
        "--set",
        "dependencyCapacity.extended.enabled=true",
        "--set",
        "config.general_settings.gateway_ingress_enabled=true",
        "--set",
        "config.general_settings.gateway_ingress_health_max_active=null",
        "--set",
        "dependencyCapacity.extended.fileDescriptors.inboundConnectionsPerProcess=120",
    )
    assert result.returncode != 0
    assert "inbound connection allocation" in result.stderr
