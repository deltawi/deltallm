from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from src.config import GeneralSettings, Settings
from src.config_runtime.dynamic import DynamicConfigManager, DynamicConfigRestartRequiredError
from src.ingress import (
    FILE_UPLOAD_MULTIPART_OVERHEAD_BYTES,
    IngressLimits,
    initialize_ingress,
    IngressClass,
    ingress_class,
)
from src.services.identity.keys.auth_fallback import AuthFallbackLimits
from src.config_startup import startup_field_values

pytestmark = pytest.mark.hermetic


@pytest.mark.parametrize(
    ("name", "invalid"),
    [
        ("max_active", 0),
        ("max_waiters", -1),
        ("queue_timeout_ms", 0),
        ("max_body_bytes", 0),
        ("max_buffered_bytes", 0),
        ("body_timeout_seconds", 0),
        ("health_max_active", 0),
        ("control_max_active", 0),
        ("control_max_buffered_bytes", 0),
        ("upload_max_bytes", 0),
        ("upload_timeout_seconds", 0),
        ("upload_timeout_seconds", 3601),
        ("upload_max_active", 0),
        ("upload_max_active", 33),
    ],
)
def test_ingress_settings_reject_invalid_bounds(name, invalid) -> None:
    value = {f"gateway_ingress_{name}": invalid}
    for model in (Settings, GeneralSettings):
        with pytest.raises(ValueError):
            model.model_validate(value)


@pytest.mark.asyncio
async def test_batch_file_limit_change_requires_restart() -> None:
    manager = DynamicConfigManager(db_client=None, redis_client=None, file_config={})
    await manager.initialize()
    with pytest.raises(DynamicConfigRestartRequiredError, match="embeddings_batch_max_file_bytes"):
        await manager.update_config(
            {"general_settings": {"embeddings_batch_max_file_bytes": 104_857_600}},
            updated_by="test",
        )
    await manager.close()


def test_batch_file_limit_fits_the_32_bit_file_size_column() -> None:
    # deltallm_batch_file.bytes is a PostgreSQL integer.
    assert GeneralSettings(embeddings_batch_max_file_bytes=2_147_483_647)
    with pytest.raises(ValueError):
        GeneralSettings(embeddings_batch_max_file_bytes=2_147_483_648)


def test_defaults_environment_explicit_settings_and_chart_agree(monkeypatch) -> None:
    defaults = IngressLimits()
    general, environment = GeneralSettings(), Settings()
    assert IngressLimits.from_settings(general, environment) == defaults
    chart = yaml.safe_load(Path("deploy/kubernetes/helm/values.yaml").read_text())
    example = yaml.safe_load(Path("config.example.yaml").read_text())
    for name in IngressLimits.__dataclass_fields__:
        field = f"gateway_ingress_{name}"
        assert getattr(general, field) == getattr(environment, field) == getattr(defaults, name)
        # Example files may omit a default; a value they do show must match it.
        default = getattr(defaults, name)
        assert chart["config"]["general_settings"].get(field, default) == default
        assert example["general_settings"].get(field, default) == default
    monkeypatch.setenv("DELTALLM_GATEWAY_INGRESS_ENABLED", "true")
    monkeypatch.setenv("DELTALLM_GATEWAY_INGRESS_MAX_ACTIVE", "17")
    environment = Settings()
    assert IngressLimits.from_settings(general, environment).max_active == 17
    explicit = GeneralSettings(gateway_ingress_enabled=False, gateway_ingress_max_active=19)
    effective = IngressLimits.from_settings(explicit, environment)
    assert effective.max_active == 19
    assert effective.enabled is False


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(IngressLimits.__dataclass_fields__))
async def test_ingress_changes_require_restart(name: str) -> None:
    manager = DynamicConfigManager(db_client=None, redis_client=None, file_config={})
    await manager.initialize()
    field = f"gateway_ingress_{name}"
    original = getattr(manager.get_app_config().general_settings, field)
    changed = not original if isinstance(original, bool) else original + 1
    with pytest.raises(DynamicConfigRestartRequiredError, match=field):
        await manager.update_config({"general_settings": {field: changed}}, updated_by="test")
    assert getattr(manager.get_app_config().general_settings, field) == original
    await manager.close()


@pytest.mark.asyncio
async def test_explicit_default_cannot_replace_environment_without_restart() -> None:
    manager = DynamicConfigManager(db_client=None, redis_client=None, file_config={})
    await manager.initialize()
    with pytest.raises(DynamicConfigRestartRequiredError, match="gateway_ingress_enabled"):
        await manager.update_config(
            {"general_settings": {"gateway_ingress_enabled": False}}, updated_by="test"
        )
    await manager.close()


@pytest.mark.parametrize("name", list(AuthFallbackLimits.__dataclass_fields__))
def test_auth_fallback_limits_are_typed_and_match_examples(name, monkeypatch) -> None:
    field = "auth_fallback_" + name
    default = getattr(AuthFallbackLimits(), name)
    assert getattr(GeneralSettings(), field) == getattr(Settings(), field) == default
    for path, prefix in [
        ("config.example.yaml", ("general_settings",)),
        ("deploy/kubernetes/helm/values.yaml", ("config", "general_settings")),
    ]:
        config = yaml.safe_load(Path(path).read_text())
        for part in prefix:
            config = config[part]
        assert config.get(field, default) == default
    for model in (Settings, GeneralSettings):
        with pytest.raises(ValueError):
            model.model_validate({field: -1})
    monkeypatch.setenv(
        "DELTALLM_" + field.upper(), str(default + 1 if "seconds" not in name else default / 2)
    )
    values = startup_field_values(
        AuthFallbackLimits(), GeneralSettings(), Settings(), prefix="auth_fallback_"
    )
    assert values[name] != default
    explicit = GeneralSettings.model_validate({field: default})
    assert (
        startup_field_values(AuthFallbackLimits(), explicit, Settings(), prefix="auth_fallback_")[
            name
        ]
        == default
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(AuthFallbackLimits.__dataclass_fields__))
async def test_auth_fallback_limits_require_restart(name) -> None:
    manager = DynamicConfigManager(db_client=None, redis_client=None, file_config={})
    await manager.initialize()
    field = "auth_fallback_" + name
    # Presence changes are relevant even when the typed default is unchanged.
    with pytest.raises(DynamicConfigRestartRequiredError, match=field):
        await manager.update_config(
            {"general_settings": {field: getattr(AuthFallbackLimits(), name)}}, updated_by="test"
        )
    await manager.close()


def test_only_post_v1_files_uses_the_upload_allocation() -> None:
    assert ingress_class("/v1/files", "POST") is IngressClass.UPLOAD
    # The router redirects /v1/files/ before it reads the body.
    assert ingress_class("/v1/files/", "POST") is IngressClass.CONTROL
    assert ingress_class("/v1/files", "GET") is IngressClass.CONTROL
    assert ingress_class("/v1/files/file-1", "POST") is IngressClass.CONTROL
    assert ingress_class("/v1/batches", "POST") is IngressClass.CONTROL


def test_initialize_ingress_warns_only_when_enabled_upload_budget_blocks_file_limit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = SimpleNamespace(state=SimpleNamespace())
    caplog.set_level("WARNING", logger="src.ingress")

    # Disabled ingress does not block uploads, so it logs no warning.
    initialize_ingress(
        app,
        GeneralSettings(
            gateway_ingress_enabled=False,
            gateway_ingress_upload_max_bytes=1024,
            embeddings_batch_max_file_bytes=52_428_800,
        ),
        Settings(),
    )
    assert not caplog.records

    # Default upload budget (224 MiB) covers both default 50 MiB and prod 200 MiB file limits.
    initialize_ingress(
        app,
        GeneralSettings(
            gateway_ingress_enabled=True,
            embeddings_batch_max_file_bytes=209_715_200,
        ),
        Settings(),
    )
    assert not caplog.records
    assert (
        app.state.ingress_runtime.file_upload_max_body_bytes
        == 209_715_200 + FILE_UPLOAD_MULTIPART_OVERHEAD_BYTES
    )

    # Enabled ingress with upload budget smaller than file limit + overhead logs a warning.
    initialize_ingress(
        app,
        GeneralSettings(
            gateway_ingress_enabled=True,
            gateway_ingress_upload_max_bytes=52_428_800,
            embeddings_batch_max_file_bytes=52_428_800,
        ),
        Settings(),
    )
    assert len(caplog.records) == 1
    assert "embeddings_batch_max_file_bytes" in caplog.records[0].message
    assert "gateway_ingress_upload_max_bytes" in caplog.records[0].message
