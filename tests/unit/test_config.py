"""tests/unit/test_config.py"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from octop.config import (
    FuiouConfig,
    MonitoringConfig,
    PaymentUnavailable,
    load_config,
    parse_database_config,
)


def test_defaults_when_missing(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg = load_config(cfg_path)
    assert cfg.bind_host == "127.0.0.1"
    assert cfg.port == 8088
    assert cfg.access_token_ttl_seconds == 86400
    assert cfg.enable_dashboard is True
    assert cfg.enable_api_docs is False
    assert cfg.enterprise_release_source == "desktop-clients"
    assert cfg.device_channel_enabled is False
    assert cfg.require_setup_password is True
    assert cfg.database.driver == "sqlite"
    assert cfg.database.sqlite_path == "mosswork.db"
    assert cfg.database.is_sqlite
    assert cfg.database_in_file is False
    assert cfg.backup.auto_enabled is False
    assert cfg.backup.schedule == "cron:0 4 * * *"
    assert cfg.backup.retention_count == 7
    assert cfg.backup.include_config is True
    assert cfg.backup.include_workspaces is True
    assert cfg.backup.include_skill_packages is True
    assert cfg.backup.include_plugins is True
    assert cfg.backup.include_knowledge is True
    assert cfg.backup.include_chats is False
    assert cfg.max_upload_mb == 100
    assert cfg.max_upload_bytes == 100 * 1024 * 1024
    assert cfg_path.exists()  # file written with defaults
    written = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "password" not in written.get("database", {})
    assert written.get("backup", {}).get("auto_enabled") is False
    assert written["max_upload_mb"] == 100
    assert written["fuiou"]["environment"] == "sandbox"
    assert written["fuiou"]["merchant_code"] == ""
    assert written["fuiou"]["public_base"] == ""
    assert written["fuiou"]["timeout_ms"] == 10_000
    assert written["fuiou"]["private_key"] == ""
    assert written["fuiou"]["fuiou_public_key"] == ""
    assert "private_key_file" not in written["fuiou"]
    assert "fuiou_public_key_file" not in written["fuiou"]
    assert load_config(cfg_path).fuiou is None
    assert cfg.recharge.min_amount_cny is None
    assert cfg.recharge.order_expire_minutes == 15


def test_fuiou_deployment_template_matches_first_start(tmp_path: Path) -> None:
    from octop.infra.payments.fuiou import _HOSTS

    template = Path(__file__).resolve().parents[2] / "docker/enterprise/config.json.example"
    example = json.loads(template.read_text(encoding="utf-8"))
    path = tmp_path / "config.json"
    load_config(path)
    written = json.loads(path.read_text(encoding="utf-8"))
    assert example == {"fuiou": written["fuiou"]}
    for prefix, env in (("test", "sandbox"), ("prod", "production")):
        assert example["fuiou"][f"{prefix}_api_url"] == _HOSTS[env][0]
        assert example["fuiou"][f"{prefix}_refund_url"] == _HOSTS[env][1]


@pytest.mark.parametrize(
    "section, values",
    [
        ("fuiou", {"private_key": "sensitive-text", "private_key_file": "secret.pem"}),
        ("fuiou", {"private_key_file": "missing.pem"}),
        ("fuiou", {"environment": "prod"}),
        ("fuiou", {"timeout_ms": 0}),
        ("fuiou", {"merchant_code": "0001"}),
        ("recharge", {"min_amount_cny": 0}),
        ("recharge", {"min_amount_cny": "0.009"}),
        ("recharge", {"min_amount_cny": "NaN"}),
        ("recharge", {"order_expire_minutes": True}),
        ("recharge", {"order_expire_minutes": -1}),
    ],
)
def test_invalid_payment_settings(
    tmp_path: Path, section: str, values: dict[str, object], caplog: pytest.LogCaptureFixture
):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({section: values}), encoding="utf-8")
    cfg = load_config(path)
    assert cfg.port == 8088
    assert cfg.fuiou is PaymentUnavailable.INVALID
    assert section in caplog.text
    assert "sensitive-text" not in caplog.text


@pytest.mark.parametrize(
    "field,url",
    [
        ("public_base", "ftp://example.org"),
        ("public_base", "http://secret-user@example.org"),
        ("public_base", "https://example.org:65536"),
        ("public_base", "https://example.org/?token=secret-user"),
        ("public_base", "http://example.org/#secret-user"),
        ("prod_api_url", "http://example.org"),
        ("prod_refund_url", "http://example.org"),
    ],
)
def test_invalid_payment_url_is_isolated(tmp_path, caplog, field, url):
    path = tmp_path / "config.json"
    merchant = {
        "environment": "production",
        "public_base": "http://example.org:8088",
        "merchant_code": "QA",
        "private_key": "private-material",
        "fuiou_public_key": "public-material",
        field: url,
    }
    path.write_text(json.dumps({"fuiou": merchant}), encoding="utf-8")
    assert load_config(path).fuiou is PaymentUnavailable.INVALID
    assert field in caplog.text
    assert "secret-user" not in caplog.text and "private-material" not in caplog.text


def test_fuiou_inline_credentials_are_private(tmp_path: Path):
    path = tmp_path / "config.json"
    settings = {
        "merchant_code": "000123",
        "private_key": "sensitive-text",
        "fuiou_public_key": "gateway-key",
        "public_base": "https://wallet.example.org",
        "test_api_url": "https://test.example.org/",
    }
    path.write_text(json.dumps({"fuiou": settings}), encoding="utf-8")
    config = load_config(path)
    assert isinstance(config.fuiou, FuiouConfig)
    assert config.fuiou.merchant_code == "000123"
    assert config.fuiou.api_url == "https://test.example.org"
    assert config.fuiou.private_key == "sensitive-text"
    assert config.fuiou.fuiou_public_key == "gateway-key"
    assert "gateway-key" not in repr(config.fuiou)
    assert "sensitive-text" not in repr(config)
    assert "sensitive-text" not in repr(config.fuiou)


def test_company_runtime_snapshot_profiles(tmp_path: Path):
    path = tmp_path / "config.json"
    profiles = {"*": "1.4.2", "older-device": "1.2.0rc1+corp.2", "current-device": "server"}
    path.write_text(json.dumps({"company_runtime_snapshot_profiles": profiles}))
    assert load_config(path).company_runtime_snapshot_profiles == profiles
    path.write_text(json.dumps({"company_runtime_snapshot_profiles": {"device": "unknown"}}))
    with pytest.raises(ValueError, match="company_runtime_snapshot_profiles"):
        load_config(path)


def test_monitoring_settings_support_old_config_and_optional_env(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    previous_config = '{"port": 8088}'
    path.write_text(previous_config)
    env = {
        "MOSSWORK_RESOURCE_PROMETHEUS_URL": "http://prometheus:9090",
        "MOSSWORK_MONITORING_MOUNTPOINT": "/old-mount",
        "MOSSWORK_MONITORING_TOKEN_FILE": "deployment-token-file",
    }
    for key in env:
        monkeypatch.delenv(key, raising=False)
    assert load_config(path).monitoring == MonitoringConfig()
    assert path.read_text() == previous_config

    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert load_config(path).monitoring == MonitoringConfig(*env.values())

    path.write_text(json.dumps({"monitoring": {"mountpoint": "/data", "prometheus_url": ""}}))
    assert load_config(path).monitoring == MonitoringConfig(
        mountpoint="/data", scrape_token_file="deployment-token-file"
    )


@pytest.mark.parametrize("protocol", [1, 2, True])
def test_legacy_manifest_uses_installed_harness(tmp_path: Path, protocol):
    path = tmp_path / "config.json"
    manifest = tmp_path / "issued.json"
    path.write_text(
        json.dumps({"company_runtime_snapshot_profiles": {"*": {"manifest": manifest.name}}})
    )
    manifest.write_text(
        json.dumps(
            {"protocol_version": protocol, "harness_version": "3.4.5", "shell_version": "7.8.9"}
        )
    )
    if type(protocol) is int and protocol == 1:
        assert load_config(path).company_runtime_snapshot_profiles == {"*": "3.4.5"}
    else:
        with pytest.raises(ValueError, match="Incompatible"):
            load_config(path)


def test_loads_backup_section(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "backup": {
                    "auto_enabled": True,
                    "schedule": "interval:7200",
                    "retention_count": 3,
                    "include_config": False,
                    "include_workspaces": False,
                    "include_skill_packages": False,
                    "include_plugins": False,
                    "include_knowledge": False,
                    "include_chats": True,
                }
            }
        )
    )
    cfg = load_config(cfg_path)
    assert cfg.backup.auto_enabled is True
    assert cfg.backup.schedule == "interval:7200"
    assert cfg.backup.retention_count == 3
    assert cfg.backup.include_config is False
    assert cfg.backup.include_workspaces is False
    assert cfg.backup.include_skill_packages is False
    assert cfg.backup.include_plugins is False
    assert cfg.backup.include_knowledge is False
    assert cfg.backup.include_chats is True


def test_backup_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MOSSWORK_BACKUP_AUTO_ENABLED", "true")
    monkeypatch.setenv("MOSSWORK_BACKUP_SCHEDULE", "cron:30 5 * * *")
    monkeypatch.setenv("MOSSWORK_BACKUP_RETENTION_COUNT", "5")
    monkeypatch.setenv("MOSSWORK_BACKUP_INCLUDE_CHATS", "true")
    monkeypatch.setenv("MOSSWORK_BACKUP_INCLUDE_CONFIG", "false")
    monkeypatch.setenv("MOSSWORK_BACKUP_INCLUDE_WORKSPACES", "false")
    monkeypatch.setenv("MOSSWORK_BACKUP_INCLUDE_SKILL_PACKAGES", "false")
    monkeypatch.setenv("MOSSWORK_BACKUP_INCLUDE_PLUGINS", "false")
    monkeypatch.setenv("MOSSWORK_BACKUP_INCLUDE_KNOWLEDGE", "false")
    cfg = load_config(tmp_path / "config.json")
    assert cfg.backup.auto_enabled is True
    assert cfg.backup.schedule == "cron:30 5 * * *"
    assert cfg.backup.retention_count == 5
    assert cfg.backup.include_chats is True
    assert cfg.backup.include_config is False
    assert cfg.backup.include_workspaces is False
    assert cfg.backup.include_skill_packages is False
    assert cfg.backup.include_plugins is False
    assert cfg.backup.include_knowledge is False


def test_loads_existing(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"port": 9000, "log_level": "debug"}))
    cfg = load_config(cfg_path)
    assert cfg.port == 9000
    assert cfg.log_level == "debug"
    assert cfg.bind_host == "127.0.0.1"  # default fills
    assert cfg.max_upload_mb == 100  # missing key uses default


def test_loads_max_upload_mb(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"max_upload_mb": 50}))
    cfg = load_config(cfg_path)
    assert cfg.max_upload_mb == 50
    assert cfg.max_upload_bytes == 50 * 1024 * 1024


def test_max_upload_mb_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MOSSWORK_MAX_UPLOAD_MB", "25")
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"max_upload_mb": 50}))
    cfg = load_config(cfg_path)
    assert cfg.max_upload_mb == 25
    assert cfg.max_upload_bytes == 25 * 1024 * 1024


def test_max_upload_mb_rejects_non_positive(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"max_upload_mb": 0}))
    cfg = load_config(cfg_path)
    assert cfg.max_upload_mb == 100


def test_loads_database_section(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "database": {
                    "driver": "sqlite",
                    "sqlite_path": "data/custom.db",
                }
            }
        )
    )
    cfg = load_config(cfg_path)
    assert cfg.database.sqlite_path == "data/custom.db"
    assert cfg.database_in_file is True
    assert cfg.database.resolve_sqlite_path(tmp_path) == tmp_path / "data" / "custom.db"


def test_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MOSSWORK_PORT", "7000")
    monkeypatch.setenv("MOSSWORK_LOG_LEVEL", "warning")
    monkeypatch.setenv("MOSSWORK_BROWSER_IDLE_TIMEOUT_MINUTES", "12")
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"port": 8088}))
    cfg = load_config(cfg_path)
    assert cfg.port == 7000
    assert cfg.log_level == "warning"
    assert cfg.browser_idle_timeout_minutes == 12


def test_enterprise_release_source_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MOSSWORK_ENTERPRISE_RELEASE_SOURCE", "/srv/mosswork/clients")
    cfg = load_config(tmp_path / "config.json")
    assert cfg.enterprise_release_source == "/srv/mosswork/clients"

    cfg_path = tmp_path / "configured.json"
    cfg_path.write_text(json.dumps({"enterprise_release_source": "private-releases"}))
    monkeypatch.delenv("MOSSWORK_ENTERPRISE_RELEASE_SOURCE")
    assert load_config(cfg_path).enterprise_release_source == "private-releases"


def test_browser_idle_timeout_defaults_and_can_be_disabled(tmp_path: Path):
    cfg = load_config(tmp_path / "config.json")
    assert cfg.browser_idle_timeout_minutes == 30

    cfg_path = tmp_path / "disabled.json"
    cfg_path.write_text(json.dumps({"browser_idle_timeout_minutes": 0}))
    assert load_config(cfg_path).browser_idle_timeout_minutes == 0


def test_database_env_sqlite_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MOSSWORK_DATABASE_SQLITE_PATH", "/tmp/mosswork-test.db")
    cfg = load_config(tmp_path / "config.json")
    assert cfg.database.sqlite_path == "/tmp/mosswork-test.db"
    resolved = cfg.database.resolve_sqlite_path(tmp_path)
    assert resolved.is_absolute()
    assert resolved.as_posix().endswith("/tmp/mosswork-test.db")


def test_database_env_url_postgresql(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(
        "MOSSWORK_DATABASE_URL", "postgresql://alice:secret@db.example.com:5433/mydb"
    )
    cfg = load_config(tmp_path / "config.json")
    assert cfg.database.is_postgresql
    assert cfg.database.host == "db.example.com"
    assert cfg.database.port == 5433
    assert cfg.database.database == "mydb"
    assert cfg.database.user == "alice"
    assert cfg.database.password == "secret"


def test_database_url_preserves_query_for_conninfo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(
        "MOSSWORK_DATABASE_URL",
        "postgresql://alice:secret@db.example.com:5433/mydb?sslmode=require",
    )
    cfg = load_config(tmp_path / "config.json")
    assert cfg.database.is_postgresql
    assert cfg.database.url == "postgresql://alice:secret@db.example.com:5433/mydb?sslmode=require"
    assert "sslmode=require" in cfg.database.postgresql_conninfo()


def test_postgresql_conninfo_from_discrete_fields(tmp_path: Path):
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "database": {
                    "driver": "postgresql",
                    "host": "127.0.0.1",
                    "port": 5432,
                    "database": "mosswork",
                    "user": "mosswork",
                    "password": "s3cret",
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(tmp_path / "config.json")
    info = cfg.database.postgresql_conninfo()
    assert info.startswith("postgresql://")
    assert "mosswork" in info
    assert "s3cret" in info


def test_database_env_password_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "database": {
                    "driver": "postgresql",
                    "host": "localhost",
                    "database": "mosswork",
                    "user": "mosswork",
                }
            }
        )
    )
    monkeypatch.setenv("MOSSWORK_DATABASE_PASSWORD", "from-env")
    cfg = load_config(cfg_path)
    assert cfg.database.password == "from-env"


def test_invalid_port_falls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MOSSWORK_PORT", "not-a-number")
    cfg_path = tmp_path / "config.json"
    cfg = load_config(cfg_path)
    assert cfg.port == 8088


def test_invalid_database_driver_raises(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"database": {"driver": "mysql"}}))
    with pytest.raises(ValueError, match="database.driver"):
        load_config(cfg_path)


def test_postgresql_missing_user_raises(tmp_path: Path):
    with pytest.raises(ValueError, match="database.user"):
        parse_database_config(
            {
                "driver": "postgresql",
                "host": "localhost",
                "database": "mosswork",
                "user": "",
            }
        )


def test_feature_flags_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MOSSWORK_ENABLE_DASHBOARD", "false")
    monkeypatch.setenv("MOSSWORK_ENABLE_API_DOCS", "true")
    monkeypatch.setenv("MOSSWORK_REQUIRE_SETUP_PASSWORD", "0")
    cfg = load_config(tmp_path / "config.json")
    assert cfg.enable_dashboard is False
    assert cfg.enable_api_docs is True
    assert cfg.require_setup_password is False


def test_dashboard_cdn_hosts_are_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "config.json"
    assert load_config(path).dashboard_cdn_hosts == []
    monkeypatch.setenv("MOSSWORK_DASHBOARD_CDN_HOSTS", " MOSSWORK.EXAMPLE.COM., other.example.com ")
    assert load_config(path).dashboard_cdn_hosts == ["mosswork.example.com", "other.example.com"]


def test_feature_flags_from_file(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "enable_dashboard": False,
                "enable_api_docs": True,
                "require_setup_password": False,
            }
        )
    )
    cfg = load_config(cfg_path)
    assert cfg.enable_dashboard is False
    assert cfg.enable_api_docs is True
    assert cfg.require_setup_password is False


def test_database_section_must_be_object(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"database": "sqlite"}))
    with pytest.raises(ValueError, match="config.database must be an object"):
        load_config(cfg_path)


def test_tls_defaults(tmp_path: Path):
    cfg = load_config(tmp_path / "config.json")
    assert cfg.tls.enabled is False
    assert cfg.tls.domains == []
    assert cfg.tls.http_port == 80


def test_tls_from_file(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "tls": {
                    "enabled": True,
                    "mode": "letsencrypt",
                    "domains": ["a.example.com"],
                    "cert_file": "ssl/fullchain.pem",
                    "key_file": "ssl/privkey.pem",
                    "expires_at": "2030-01-01T00:00:00+00:00",
                }
            }
        )
    )
    cfg = load_config(cfg_path)
    assert cfg.tls.enabled is True
    assert cfg.tls.mode == "letsencrypt"
    assert cfg.tls.domains == ["a.example.com"]


def test_default_timezone_written_on_fresh_config(tmp_path: Path):
    cfg = load_config(tmp_path / "config.json")
    assert cfg.default_timezone == "Asia/Shanghai"
    written = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert written["default_timezone"] == "Asia/Shanghai"
    assert "cron_timezone" not in written


def test_default_timezone_from_file(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"default_timezone": "America/New_York"}))
    cfg = load_config(cfg_path)
    assert cfg.default_timezone == "America/New_York"


def test_legacy_cron_timezone_key_still_loads(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"cron_timezone": "Europe/Berlin"}))
    cfg = load_config(cfg_path)
    assert cfg.default_timezone == "Europe/Berlin"


def test_default_timezone_prefers_new_key_over_legacy(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "default_timezone": "UTC",
                "cron_timezone": "Europe/Berlin",
            }
        )
    )
    cfg = load_config(cfg_path)
    assert cfg.default_timezone == "UTC"


def test_default_timezone_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MOSSWORK_DEFAULT_TIMEZONE", "Pacific/Auckland")
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"default_timezone": "UTC"}))
    cfg = load_config(cfg_path)
    assert cfg.default_timezone == "Pacific/Auckland"


def test_legacy_cron_timezone_env_still_works(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MOSSWORK_DEFAULT_TIMEZONE", raising=False)
    monkeypatch.setenv("MOSSWORK_CRON_TIMEZONE", "Asia/Tokyo")
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"default_timezone": "UTC"}))
    cfg = load_config(cfg_path)
    assert cfg.default_timezone == "Asia/Tokyo"


def test_new_timezone_env_wins_over_legacy_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MOSSWORK_DEFAULT_TIMEZONE", "UTC")
    monkeypatch.setenv("MOSSWORK_CRON_TIMEZONE", "Asia/Tokyo")
    cfg = load_config(tmp_path / "config.json")
    assert cfg.default_timezone == "UTC"


def test_loads_mobile_capabilities(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "capabilities": {
                    "mobile": {
                        "enabled": True,
                        "backend": "physical",
                        "probed_at": "2026-01-01T00:00:00Z",
                        "reason": "",
                    }
                }
            }
        )
    )
    cfg = load_config(cfg_path)
    assert cfg.capabilities.mobile.enabled is True
    assert cfg.capabilities.mobile.backend == "physical"


def test_corrupt_config_names_file_and_position_without_leaking_contents(tmp_path: Path):
    """issue #730: a bare JSONDecodeError never says *which* config file failed."""
    cfg_path = tmp_path / "config.json"
    original = '{"database": {"password": "s3cret"},}'  # trailing comma
    cfg_path.write_text(original, encoding="utf-8")
    with pytest.raises(ValueError, match=r"line \d+, column \d+") as excinfo:
        load_config(cfg_path)
    msg = str(excinfo.value)
    assert str(cfg_path) in msg
    assert "s3cret" not in msg
    # the file is left exactly as the user wrote it
    assert cfg_path.read_text(encoding="utf-8") == original


def test_non_object_config_raises(tmp_path: Path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        load_config(cfg_path)
    assert cfg_path.read_text(encoding="utf-8") == "[1, 2]"


@pytest.mark.parametrize(
    "value", ["", "http://10.0.0.2:8088/", "https://company.example.test/", "http://[::1]:8088"]
)
def test_company_url_from_deployment_env(tmp_path, monkeypatch, value):
    monkeypatch.setenv("MOSSWORK_COMPANY_URL", value)
    assert load_config(tmp_path / "config.json").company_url == value.rstrip("/")


@pytest.mark.parametrize(
    "value", ["https://user@host", "https://host/login", "https://host?x=1", "https://host:70000"]
)
def test_invalid_company_url_rejected(tmp_path, monkeypatch, value):
    monkeypatch.setenv("MOSSWORK_COMPANY_URL", value)
    with pytest.raises(ValueError, match="MOSSWORK_COMPANY_URL"):
        load_config(tmp_path / "config.json")


def test_database_url_from_role_secret(tmp_path, monkeypatch):
    from octop.config import database_env_configured, load_config

    path = tmp_path / "database.url"
    url = "postgresql://tenant:p%40ss@db.example:5444/assistant?sslmode=verify-full"
    path.write_text(url + "\n")
    monkeypatch.delenv("MOSSWORK_DATABASE_URL", raising=False)
    monkeypatch.setenv("MOSSWORK_DATABASE_URL_FILE", str(path))
    assert database_env_configured()
    assert load_config(tmp_path / "config.json").database.postgresql_conninfo() == url
    monkeypatch.setenv("MOSSWORK_DATABASE_URL", url)
    with pytest.raises(ValueError, match="only one"):
        load_config(tmp_path / "config.json")
