"""Process-level configuration (config.json + env overrides)."""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

logger = logging.getLogger(__name__)

DEFAULT_MAX_UPLOAD_MB = 100
MIN_MAX_UPLOAD_MB = 1
MAX_MAX_UPLOAD_MB = 1024
DEFAULT_BROWSER_IDLE_TIMEOUT_MINUTES = 30

_VALID_DRIVERS = frozenset({"sqlite", "postgresql"})

_DATABASE_ENV_KEYS = (
    "MOSSWORK_DATABASE_URL",
    "MOSSWORK_DATABASE_URL_FILE",
    "MOSSWORK_DATABASE_DRIVER",
    "MOSSWORK_DATABASE_SQLITE_PATH",
    "MOSSWORK_DATABASE_HOST",
    "MOSSWORK_DATABASE_PORT",
    "MOSSWORK_DATABASE_NAME",
    "MOSSWORK_DATABASE_USER",
    "MOSSWORK_DATABASE_PASSWORD",
)


def desktop_company_url() -> str:
    """Employee-facing HTTP(S) origin provisioned with this deployment's installers."""
    raw = os.environ.get("MOSSWORK_COMPANY_URL", "").strip()
    if not raw:
        return ""
    return _http_origin(raw, "MOSSWORK_COMPANY_URL")


def _http_origin(raw: str, name: str) -> str:
    if re.fullmatch(r"https?://(?:[A-Za-z0-9._-]+|\[[A-Fa-f0-9:.]+\])(?::[0-9]+)?/?", raw):
        try:
            origin = urlparse(raw)
            if origin.hostname and origin.port != 0:
                return raw.removesuffix("/")
        except ValueError:
            pass
    raise ValueError(f"{name} requires an HTTP(S) origin without credentials or path")


def enterprise_origin(origin: str, login_url: str, port: str, lan_host: str) -> str:
    """Resolve the console origin from deployment settings shared by both OAuth endpoints."""
    if origin:
        return _http_origin(origin, "MOSSWORK_ENTERPRISE_ORIGIN")
    if lan_host:
        base = f"http://{lan_host}"
    else:
        login = urlparse(_http_origin(login_url, "MOSSWORK_COMPANY_URL"))
        host = login.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        base = f"{login.scheme}://{host}"
    if not port.isascii() or not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError("Invalid Enterprise public port")
    default = 443 if base.startswith("https://") else 80
    return _http_origin(
        base if int(port) == default else f"{base}:{int(port)}", "MOSSWORK_ENTERPRISE_ORIGIN"
    )


def database_env_configured() -> bool:
    """True when any ``MOSSWORK_DATABASE_*`` env var is set."""
    return any(os.environ.get(k) for k in _DATABASE_ENV_KEYS)


@dataclass(frozen=True)
class DatabaseConfig:
    """Database connection settings (SQLite or PostgreSQL)."""

    driver: str = "sqlite"
    sqlite_path: str = "mosswork.db"
    host: str = "127.0.0.1"
    port: int = 5432
    database: str = "mosswork"
    user: str = "mosswork"
    password: str | None = None
    url: str | None = None  # verbatim MOSSWORK_DATABASE_URL when set
    pool_min: int = 1
    pool_max: int = 8

    @property
    def is_sqlite(self) -> bool:
        return self.driver == "sqlite"

    @property
    def is_postgresql(self) -> bool:
        return self.driver == "postgresql"

    def resolve_sqlite_path(self, mosswork_root: Path) -> Path:
        """Absolute path to the SQLite file (relative paths are under ``mosswork_root``)."""
        p = Path(self.sqlite_path)
        return p if p.is_absolute() else mosswork_root / p

    def postgresql_conninfo(self) -> str:
        """Return a libpq/psycopg conninfo URL for PostgreSQL."""
        if self.driver != "postgresql":
            raise ValueError("postgresql_conninfo() requires driver=postgresql")
        if self.url:
            return self.url
        user = quote_plus(self.user)
        auth = user if not self.password else f"{user}:{quote_plus(self.password)}"
        return f"postgresql://{auth}@{self.host}:{self.port}/{self.database}"


@dataclass(frozen=True)
class TlsConfig:
    """TLS / Let's Encrypt settings persisted in config.json."""

    enabled: bool = False
    mode: str = ""
    domains: list[str] = field(default_factory=list)
    cert_file: str = ""
    key_file: str = ""
    issued_at: str = ""
    expires_at: str = ""
    acme_staging: bool = False
    http_port: int = 80


@dataclass(frozen=True)
class BackupConfig:
    """Automatic system backup settings persisted in config.json."""

    auto_enabled: bool = False
    schedule: str = "cron:0 4 * * *"
    retention_count: int = 7
    include_config: bool = True
    include_workspaces: bool = True
    include_skill_packages: bool = True
    include_plugins: bool = True
    include_knowledge: bool = True
    include_chats: bool = False


@dataclass(frozen=True)
class FuiouConfig:
    """Merchant settings resolved from the server's config.json at startup."""

    merchant_code: str
    public_base: str
    private_key: str = field(repr=False)
    fuiou_public_key: str = field(repr=False)
    environment: str = "sandbox"
    timeout_ms: int = 10_000
    api_url: str = ""
    refund_url: str = ""
    refund_window_days: int = 90


@dataclass(frozen=True)
class RechargeConfig:
    min_amount_cny: str | None = None
    order_expire_minutes: int = 15


class PaymentUnavailable(Enum):
    INVALID = "invalid"
    LOADING = "loading"


class _PaymentConfigError(ValueError):
    """Only field names and validation rules, never merchant values."""


# Only an absent merchant (None) may fall back to the secret repository.
type FuiouSettings = FuiouConfig | PaymentUnavailable | None


@dataclass(frozen=True)
class PaymentSettings:
    fuiou: FuiouSettings = field(default=None, repr=False)
    recharge: RechargeConfig = field(default_factory=RechargeConfig)


@dataclass
class PaymentSource:
    directory: Path = Path(".")
    merchant: object = field(default=None, repr=False)
    recharge: object = field(default=None, repr=False)
    _settings: PaymentSettings | None = field(default=None, init=False, compare=False, repr=False)

    def load(self) -> PaymentSettings:
        try:
            return PaymentSettings(
                _parse_fuiou(self.merchant, self.directory), _parse_recharge(self.recharge)
            )
        except _PaymentConfigError as exc:
            logger.error("Fuiou configuration unavailable: %s", exc)
        except Exception as exc:
            logger.error("Fuiou configuration could not be read (%s)", type(exc).__name__)
        return PaymentSettings(PaymentUnavailable.INVALID)

    def publish(self, settings: PaymentSettings) -> None:
        self._settings = settings

    @property
    def current(self) -> PaymentSettings:
        if self._settings is None:
            self._settings = self.load()
        return self._settings


_VALID_MOBILE_BACKENDS = frozenset({"physical", "redroid", "emulator", "none"})


@dataclass(frozen=True)
class MobileCapabilities:
    """Install-time host capability for Remote Android (``capabilities.mobile``)."""

    enabled: bool = False
    backend: str = "none"
    probed_at: str = ""
    reason: str = ""


@dataclass(frozen=True)
class CapabilitiesConfig:
    mobile: MobileCapabilities = field(default_factory=MobileCapabilities)


@dataclass(frozen=True)
class MonitoringConfig:
    prometheus_url: str = ""
    mountpoint: str = "/"
    scrape_token_file: str = ""


@dataclass(frozen=True)
class MossworkConfig:
    bind_host: str = "127.0.0.1"
    port: int = 8088
    log_level: str = "info"
    access_token_ttl_seconds: int = 86400
    login_max_attempts: int = 5
    login_lockout_seconds: int = 900
    cors_origins: list[str] = field(default_factory=list)
    default_timezone: str = "Asia/Shanghai"
    # Local directory containing version-matched desktop release files.
    # Relative paths are resolved below the configured MOSSWORK_HOME.
    enterprise_release_source: str = "desktop-clients"
    download_concurrency: int = 8
    desktop_update_source: str = "cos"
    company_url: str = ""
    enable_dashboard: bool = True
    dashboard_cdn_hosts: list[str] = field(default_factory=list)
    enable_api_docs: bool = False
    history_v2_enabled: bool = False
    company_runtime_enabled: bool = False
    company_runtime_snapshot_profiles: dict[str, str] = field(default_factory=dict)
    device_channel_enabled: bool = False
    require_setup_password: bool = True
    database: DatabaseConfig = field(default_factory=DatabaseConfig)
    # False when config.json omits ``database`` (use PathLayout.db unless env overrides).
    database_in_file: bool = False
    tls: TlsConfig = field(default_factory=TlsConfig)
    backup: BackupConfig = field(default_factory=BackupConfig)
    payment_source: PaymentSource = field(default_factory=PaymentSource, repr=False)
    capabilities: CapabilitiesConfig = field(default_factory=CapabilitiesConfig)
    monitoring: MonitoringConfig = field(default_factory=MonitoringConfig)
    max_upload_mb: int = DEFAULT_MAX_UPLOAD_MB
    browser_idle_timeout_minutes: int = DEFAULT_BROWSER_IDLE_TIMEOUT_MINUTES

    @property
    def fuiou(self) -> FuiouSettings:
        return self.payment_source.current.fuiou

    @property
    def recharge(self) -> RechargeConfig:
        return self.payment_source.current.recharge

    @property
    def max_upload_bytes(self) -> int:
        return upload_mb_to_bytes(self.max_upload_mb)


def fuiou_defaults() -> dict[str, str | int]:
    """Leave merchant credentials unset until the operator supplies them."""
    return {
        "environment": FuiouConfig.environment,
        "merchant_code": "",
        "public_base": "",
        "private_key": "",
        "fuiou_public_key": "",
        "timeout_ms": FuiouConfig.timeout_ms,
        "refund_window_days": FuiouConfig.refund_window_days,
        "test_api_url": "https://hlwnets-test.fuioupay.com",
        "prod_api_url": "https://hlwnets.fuioupay.com",
        "test_refund_url": "https://refund-transfer-test.fuioupay.com",
        "prod_refund_url": "https://refund-transfer.fuioupay.com",
    }


def _defaults_for_file() -> dict[str, Any]:
    data = asdict(MossworkConfig())
    data.pop("payment_source")
    data["recharge"] = asdict(RechargeConfig())
    data["fuiou"] = fuiou_defaults()
    data.pop("company_url", None)  # Deployment environment, not a config.json setting.
    data.pop("database_in_file", None)
    data["monitoring"] = {}  # Omitted values can inherit deployment defaults.
    db = dict(data["database"])
    db.pop("password", None)
    db.pop("url", None)
    data["database"] = db
    return data


def _positive_int(value: object, name: str) -> int:
    if type(value) is not int or value < 1:
        raise _PaymentConfigError(f"config.{name} must be a positive integer")
    return value


def _parse_recharge(raw: object) -> RechargeConfig:
    if raw is None:
        return RechargeConfig()
    if not isinstance(raw, dict):
        raise _PaymentConfigError("config.recharge must be an object")
    minutes = _positive_int(
        raw.get("order_expire_minutes", RechargeConfig.order_expire_minutes),
        "recharge.order_expire_minutes",
    )
    minimum = raw.get("min_amount_cny")
    if minimum is None:
        return RechargeConfig(order_expire_minutes=minutes)
    try:
        amount = Decimal(str(minimum))
        if not amount.is_finite() or not 0 < amount <= Decimal("9223372036854.77"):
            raise InvalidOperation
        if amount != amount.quantize(Decimal("0.01")):
            raise InvalidOperation
    except InvalidOperation:
        raise _PaymentConfigError(
            "config.recharge.min_amount_cny must be positive whole cents"
        ) from None
    return RechargeConfig(min_amount_cny=format(amount, ".2f"), order_expire_minutes=minutes)


def _parse_fuiou(raw: object, directory: Path) -> FuiouConfig | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _PaymentConfigError("config.fuiou must be an object")

    def text(key: str, default: str = "") -> str:
        value = raw.get(key, default)
        if not isinstance(value, str):
            raise _PaymentConfigError(f"config.fuiou.{key} must be a string")
        return value.strip()

    def key_data(name: str) -> str:
        inline, filename = text(name), text(name + "_file")
        if inline and filename:
            raise _PaymentConfigError(f"Set only one of config.fuiou.{name} and {name}_file")
        if filename:
            try:
                return (directory / filename).read_text(encoding="utf-8").strip()
            except (OSError, ValueError) as exc:
                raise _PaymentConfigError(
                    f"Cannot read config.fuiou.{name}_file ({type(exc).__name__})"
                ) from None
        return inline

    environment = text("environment", "sandbox")
    if environment not in {"sandbox", "production"}:
        raise _PaymentConfigError("config.fuiou.environment must be sandbox or production")
    timeout = _positive_int(raw.get("timeout_ms", FuiouConfig.timeout_ms), "fuiou.timeout_ms")
    refund_window_days = _positive_int(
        raw.get("refund_window_days", FuiouConfig.refund_window_days),
        "fuiou.refund_window_days",
    )
    merchant, base = text("merchant_code"), text("public_base")
    private, public = key_data("private_key"), key_data("fuiou_public_key")
    if not any(
        (merchant, base, private, public, text("private_key_file"), text("fuiou_public_key_file"))
    ):
        return None
    required = {
        "merchant_code": merchant,
        "public_base": base,
        "private_key": private,
        "fuiou_public_key": public,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise _PaymentConfigError(f"config.fuiou missing {', '.join(missing)}")
    prefix = "test" if environment == "sandbox" else "prod"
    api_url = text(f"{prefix}_api_url")
    refund_url = text(f"{prefix}_refund_url")
    for name, url in (
        ("public_base", base),
        (f"{prefix}_api_url", api_url),
        (f"{prefix}_refund_url", refund_url),
    ):
        if url:
            schemes = ("http", "https") if name == "public_base" else ("https",)
            if not valid_payment_url(url, schemes):
                raise _PaymentConfigError(
                    f"config.fuiou.{name} requires {' or '.join(schemes).upper()} "
                    "without credentials, query or fragment"
                )
    return FuiouConfig(
        merchant_code=merchant,
        public_base=base,
        private_key=private,
        fuiou_public_key=public,
        environment=environment,
        timeout_ms=timeout,
        api_url=api_url.rstrip("/"),
        refund_url=refund_url.rstrip("/"),
        refund_window_days=refund_window_days,
    )


def valid_payment_url(url: str, schemes: tuple[str, ...] = ("https",)) -> bool:
    try:
        parsed = urlparse(url)
        return bool(
            parsed.scheme in schemes
            and parsed.hostname
            and parsed.username is None
            and parsed.port != 0
            and not re.search(r"[\s\\?#]", url)
        )
    except ValueError:
        return False


def _parse_tls_section(raw: object) -> TlsConfig:
    if raw is None:
        return TlsConfig()
    if not isinstance(raw, dict):
        msg = f"config.tls must be an object, got {type(raw).__name__}"
        raise ValueError(msg)
    domains_raw = raw.get("domains") or []
    if not isinstance(domains_raw, list):
        msg = "config.tls.domains must be a list"
        raise ValueError(msg)
    return TlsConfig(
        enabled=bool(raw.get("enabled", False)),
        mode=str(raw.get("mode", "")),
        domains=[str(d).strip() for d in domains_raw if str(d).strip()],
        cert_file=str(raw.get("cert_file", "")),
        key_file=str(raw.get("key_file", "")),
        issued_at=str(raw.get("issued_at", "")),
        expires_at=str(raw.get("expires_at", "")),
        acme_staging=bool(raw.get("acme_staging", False)),
        http_port=int(raw.get("http_port", 80)),
    )


def _parse_mobile_capabilities(raw: object) -> MobileCapabilities:
    if raw is None:
        return MobileCapabilities()
    if not isinstance(raw, dict):
        raise ValueError("config.capabilities.mobile must be an object")
    backend = str(raw.get("backend", "none")).strip().lower() or "none"
    if backend not in _VALID_MOBILE_BACKENDS:
        allowed = ", ".join(sorted(_VALID_MOBILE_BACKENDS))
        msg = f"capabilities.mobile.backend must be one of {allowed}, got {backend!r}"
        raise ValueError(msg)
    return MobileCapabilities(
        enabled=bool(raw.get("enabled", False)),
        backend=backend,
        probed_at=str(raw.get("probed_at", "")),
        reason=str(raw.get("reason", "")),
    )


def _parse_capabilities_section(raw: object) -> CapabilitiesConfig:
    if raw is None:
        return CapabilitiesConfig()
    if not isinstance(raw, dict):
        raise ValueError("config.capabilities must be an object")
    mobile_raw = raw.get("mobile")
    return CapabilitiesConfig(mobile=_parse_mobile_capabilities(mobile_raw))


def _parse_monitoring_section(raw: object) -> MonitoringConfig:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("config.monitoring must be an object")

    def setting(key: str, env: str, default: str) -> str:
        value = raw.get(key)
        if value is None:
            return os.environ.get(env, "").strip() or default
        if not isinstance(value, str):
            raise ValueError(f"config.monitoring.{key} must be a string")
        return value.strip() or default

    return MonitoringConfig(
        prometheus_url=setting("prometheus_url", "MOSSWORK_RESOURCE_PROMETHEUS_URL", ""),
        mountpoint=setting("mountpoint", "MOSSWORK_MONITORING_MOUNTPOINT", "/"),
        scrape_token_file=setting("scrape_token_file", "MOSSWORK_MONITORING_TOKEN_FILE", ""),
    )


def _parse_backup_section(raw: object) -> BackupConfig:
    if raw is None:
        return BackupConfig()
    if not isinstance(raw, dict):
        raise ValueError("config.backup must be an object")
    defaults = BackupConfig()
    schedule = str(raw.get("schedule", defaults.schedule)).strip() or defaults.schedule
    try:
        retention = int(raw.get("retention_count", defaults.retention_count))
    except (TypeError, ValueError) as exc:
        raise ValueError("config.backup.retention_count must be an integer") from exc
    if retention < 1:
        raise ValueError("config.backup.retention_count must be >= 1")
    return BackupConfig(
        auto_enabled=bool(raw.get("auto_enabled", defaults.auto_enabled)),
        schedule=schedule,
        retention_count=retention,
        include_config=bool(raw.get("include_config", defaults.include_config)),
        include_workspaces=bool(raw.get("include_workspaces", defaults.include_workspaces)),
        include_skill_packages=bool(
            raw.get("include_skill_packages", defaults.include_skill_packages)
        ),
        include_plugins=bool(raw.get("include_plugins", defaults.include_plugins)),
        include_knowledge=bool(raw.get("include_knowledge", defaults.include_knowledge)),
        include_chats=bool(raw.get("include_chats", defaults.include_chats)),
    )


def upload_mb_to_bytes(mb: int) -> int:
    return int(mb) * 1024 * 1024


def parse_max_upload_mb(raw: object, *, default: int = DEFAULT_MAX_UPLOAD_MB) -> int:
    """Coerce a config/env value to a sane megabyte limit."""
    mb: int
    if isinstance(raw, bool) or raw is None:
        logger.warning("max_upload_mb is not int; using %s", default)
        return default
    if isinstance(raw, int):
        mb = raw
    elif isinstance(raw, str):
        try:
            mb = int(raw.strip())
        except ValueError:
            logger.warning("max_upload_mb is not int; using %s", default)
            return default
    else:
        logger.warning("max_upload_mb is not int; using %s", default)
        return default
    if mb < MIN_MAX_UPLOAD_MB:
        logger.warning("max_upload_mb %s is < %s; using %s", mb, MIN_MAX_UPLOAD_MB, default)
        return default
    if mb > MAX_MAX_UPLOAD_MB:
        logger.warning(
            "max_upload_mb %s exceeds %s; clamping",
            mb,
            MAX_MAX_UPLOAD_MB,
        )
        return MAX_MAX_UPLOAD_MB
    return mb


def _coerce_int(name: str, value: str, default: int) -> int:
    try:
        return int(value)
    except ValueError:
        # Do not log the raw env value — names like MOSSWORK_*_PASSWORD can flow here.
        logger.warning("env %s is not int; using %s", name, default)
        return default


def _coerce_bool(name: str, value: str, default: bool) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    # Do not log the raw env value — MOSSWORK_REQUIRE_SETUP_PASSWORD is classified as
    # sensitive by CodeQL (py/clear-text-logging-sensitive-data).
    logger.warning("env %s is not bool; using %s", name, default)
    return default


def database_url_from_env() -> str:
    """Read the business database URL, including the offline role's mounted secret."""
    url = os.environ.get("MOSSWORK_DATABASE_URL", "")
    path = os.environ.get("MOSSWORK_DATABASE_URL_FILE")
    if path:
        if url:
            raise ValueError("Set only one of MOSSWORK_DATABASE_URL and MOSSWORK_DATABASE_URL_FILE")
        url = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
        if not url:
            raise ValueError("Empty MOSSWORK_DATABASE_URL_FILE")
    return url


def _parse_database_url(url: str) -> dict[str, Any]:
    parsed = urlparse(url)
    if parsed.scheme not in ("postgresql", "postgres"):
        msg = f"MOSSWORK_DATABASE_URL scheme must be postgresql, got {parsed.scheme!r}"
        raise ValueError(msg)
    if not parsed.hostname:
        raise ValueError("MOSSWORK_DATABASE_URL missing host")
    if not parsed.path or parsed.path == "/":
        raise ValueError("MOSSWORK_DATABASE_URL missing database name in path")
    out: dict[str, Any] = {
        "driver": "postgresql",
        "host": parsed.hostname,
        "port": parsed.port or 5432,
        "database": parsed.path.lstrip("/"),
        "url": url,
    }
    if parsed.username:
        out["user"] = parsed.username
    if parsed.password:
        out["password"] = parsed.password
    return out


def _parse_database_section(raw: object) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        msg = f"config.database must be an object, got {type(raw).__name__}"
        raise ValueError(msg)
    return raw


def parse_database_config(merged: dict[str, Any]) -> DatabaseConfig:
    """Validate and build ``DatabaseConfig`` from a merged dict (file + env)."""
    driver = str(merged.get("driver", "sqlite")).strip().lower()
    if driver not in _VALID_DRIVERS:
        allowed = ", ".join(sorted(_VALID_DRIVERS))
        msg = f"database.driver must be one of {allowed}, got {driver!r}"
        raise ValueError(msg)

    if driver == "sqlite":
        sqlite_path = str(merged.get("sqlite_path", "mosswork.db")).strip()
        if not sqlite_path:
            raise ValueError("database.sqlite_path must not be empty")
        return DatabaseConfig(driver=driver, sqlite_path=sqlite_path)

    host = str(merged.get("host", "")).strip()
    database = str(merged.get("database", "")).strip()
    user = str(merged.get("user", "")).strip()
    port = int(merged.get("port", 5432))
    if not host:
        raise ValueError("database.host is required for postgresql")
    if not database:
        raise ValueError("database.database is required for postgresql")
    if not user:
        raise ValueError("database.user is required for postgresql")
    if not (1 <= port <= 65535):
        raise ValueError(f"database.port must be 1-65535, got {port}")
    pool_min, pool_max = int(merged.get("pool_min", 1)), int(merged.get("pool_max", 8))
    if not 1 <= pool_min <= pool_max <= 64:
        raise ValueError("database pool requires 1 <= pool_min <= pool_max <= 64")

    password = merged.get("password")
    if password is not None:
        password = str(password)
        if not password:
            password = None

    raw_url = merged.get("url")
    url = str(raw_url).strip() if raw_url is not None and str(raw_url).strip() else None

    return DatabaseConfig(
        driver=driver,
        host=host,
        port=port,
        database=database,
        user=user,
        password=password,
        url=url,
        pool_min=pool_min,
        pool_max=pool_max,
    )


def _apply_database_env(merged_db: dict[str, Any]) -> dict[str, Any]:
    out = dict(merged_db)
    if url := database_url_from_env():
        out.update(_parse_database_url(url))
    if v := os.environ.get("MOSSWORK_DATABASE_DRIVER"):
        out["driver"] = v.strip().lower()
    if v := os.environ.get("MOSSWORK_DATABASE_SQLITE_PATH"):
        out["sqlite_path"] = v
    if v := os.environ.get("MOSSWORK_DATABASE_HOST"):
        out["host"] = v
    if v := os.environ.get("MOSSWORK_DATABASE_PORT"):
        out["port"] = _coerce_int("MOSSWORK_DATABASE_PORT", v, int(out.get("port", 5432)))
    if v := os.environ.get("MOSSWORK_DATABASE_NAME"):
        out["database"] = v
    if v := os.environ.get("MOSSWORK_DATABASE_USER"):
        out["user"] = v
    if v := os.environ.get("MOSSWORK_DATABASE_PASSWORD"):
        out["password"] = v
    for name in ("pool_min", "pool_max"):
        if value := os.environ.get("MOSSWORK_DATABASE_" + name.upper()):
            out[name] = int(value)
    return out


def env_bind_overrides() -> tuple[str | None, int | None]:
    """``MOSSWORK_BIND_HOST`` / ``MOSSWORK_PORT`` overrides shared by config and CLI.

    An invalid ``MOSSWORK_PORT`` logs a warning and yields no override, so the
    file/default value wins — same fallback semantics as ``load_config``.
    """
    host = os.environ.get("MOSSWORK_BIND_HOST") or None
    port: int | None = None
    if v := os.environ.get("MOSSWORK_PORT"):
        try:
            port = int(v)
        except ValueError:
            # Do not log the raw env value.
            logger.warning("env %s is not int; ignoring override", "MOSSWORK_PORT")
        # ``resolve_bind`` reads port 0 as "let the OS pick a free port", so the
        # bindable range here is 0-65535. Anything outside it outranks a valid
        # config.json port and kills startup inside ``socket.bind`` with a bare
        # ``OverflowError``, which names neither the key nor the value.
        if port is not None and not 0 <= port <= 65535:
            logger.warning("env %s is out of range; ignoring override", "MOSSWORK_PORT")
            port = None
    return host, port


def _snapshot_profiles(value: Any, directory: Path) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("company_runtime_snapshot_profiles must be an object")
    profiles = {}
    for device, profile in value.items():
        if (
            isinstance(profile, dict)
            and set(profile) == {"manifest"}
            and isinstance(profile["manifest"], str)
        ):
            try:
                manifest = json.loads((directory / profile["manifest"]).read_bytes())
            except (OSError, ValueError) as exc:
                raise ValueError(
                    f"Unreadable company_runtime_snapshot_profiles manifest for {device}"
                ) from exc
            if (
                not isinstance(manifest, dict)
                or type(manifest.get("protocol_version")) is not int
                or manifest["protocol_version"] != 1
            ):
                raise ValueError(
                    f"Incompatible company_runtime_snapshot_profiles manifest for {device}"
                )
            profile = manifest.get("harness_version")
            if profile == "server":
                raise ValueError("Expected installed moss-harness version in manifest")
        if not isinstance(profile, str) or (
            profile != "server" and not re.fullmatch(r"[0-9][a-zA-Z0-9.!+_-]{0,127}", profile)
        ):
            raise ValueError(f"Invalid company_runtime_snapshot_profiles entry for {device}")
        profiles[device] = profile
    return profiles


def load_config(path: Path) -> MossworkConfig:
    """Load ``config.json``; write defaults if absent. Apply env overrides.

    A corrupt file raises with the path and parser position named, and is never
    treated as empty: this is the same policy as ``infra/utils/json_file.py``,
    duplicated here because ``octop.config`` must stay free of ``infra`` imports
    (AGENTS.md §5). The message never echoes file contents — they hold database
    credentials.
    """
    file_defaults = _defaults_for_file()
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"{path} is not valid JSON (line {exc.lineno}, column {exc.colno});"
                " fix it and retry — no settings were changed"
            ) from exc
        if not isinstance(raw, dict):
            raise ValueError(
                f"{path} must contain a JSON object, got {type(raw).__name__};"
                " fix it and retry — no settings were changed"
            )
        database_in_file = "database" in raw
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(file_defaults, indent=2), encoding="utf-8")
        raw = {}
        database_in_file = False

    merged = {**file_defaults, **raw}
    snapshot_profiles = _snapshot_profiles(merged["company_runtime_snapshot_profiles"], path.parent)
    # Legacy key: prefer default_timezone when both are present in the file.
    if "default_timezone" not in raw and "cron_timezone" in raw:
        merged["default_timezone"] = raw["cron_timezone"]
    merged.pop("cron_timezone", None)

    merged_db = {
        **file_defaults["database"],
        **_parse_database_section(raw.get("database")),
    }
    merged_db = _apply_database_env(merged_db)

    env_host, env_port = env_bind_overrides()
    if env_host is not None:
        merged["bind_host"] = env_host
    if env_port is not None:
        merged["port"] = env_port
    if v := os.environ.get("MOSSWORK_LOG_LEVEL"):
        merged["log_level"] = v
    if v := os.environ.get("MOSSWORK_ACCESS_TOKEN_TTL"):
        merged["access_token_ttl_seconds"] = _coerce_int(
            "MOSSWORK_ACCESS_TOKEN_TTL", v, merged["access_token_ttl_seconds"]
        )
    if v := os.environ.get("MOSSWORK_LOGIN_MAX_ATTEMPTS"):
        merged["login_max_attempts"] = _coerce_int(
            "MOSSWORK_LOGIN_MAX_ATTEMPTS", v, merged.get("login_max_attempts", 5)
        )
    if v := os.environ.get("MOSSWORK_LOGIN_LOCKOUT_SECONDS"):
        merged["login_lockout_seconds"] = _coerce_int(
            "MOSSWORK_LOGIN_LOCKOUT_SECONDS", v, merged.get("login_lockout_seconds", 900)
        )
    if (v := os.environ.get("MOSSWORK_DEFAULT_TIMEZONE")) or (
        v := os.environ.get("MOSSWORK_CRON_TIMEZONE")
    ):
        merged["default_timezone"] = v
    if v := os.environ.get("MOSSWORK_ENTERPRISE_RELEASE_SOURCE"):
        merged["enterprise_release_source"] = v
    desktop_update_source = os.environ.get("MOSSWORK_DESKTOP_UPDATE_SOURCE") or merged.get(
        "desktop_update_source", "cos"
    )
    if desktop_update_source not in ("local", "cos"):
        raise ValueError("MOSSWORK_DESKTOP_UPDATE_SOURCE must be local or cos")
    if v := os.environ.get("MOSSWORK_CORS_ORIGINS"):
        merged["cors_origins"] = [s.strip() for s in v.split(",") if s.strip()]
    if v := os.environ.get("MOSSWORK_DASHBOARD_CDN_HOSTS"):
        merged["dashboard_cdn_hosts"] = [
            s.strip().lower().rstrip(".") for s in v.split(",") if s.strip()
        ]
    if v := os.environ.get("MOSSWORK_ENABLE_DASHBOARD"):
        merged["enable_dashboard"] = _coerce_bool(
            "MOSSWORK_ENABLE_DASHBOARD", v, bool(merged["enable_dashboard"])
        )
    if v := os.environ.get("MOSSWORK_ENABLE_API_DOCS"):
        merged["enable_api_docs"] = _coerce_bool(
            "MOSSWORK_ENABLE_API_DOCS", v, bool(merged["enable_api_docs"])
        )
    if v := os.environ.get("MOSSWORK_REQUIRE_SETUP_PASSWORD"):
        merged["require_setup_password"] = _coerce_bool(
            "MOSSWORK_REQUIRE_SETUP_PASSWORD", v, bool(merged["require_setup_password"])
        )
    if v := os.environ.get("MOSSWORK_MAX_UPLOAD_MB"):
        merged["max_upload_mb"] = parse_max_upload_mb(
            v, default=int(merged.get("max_upload_mb", DEFAULT_MAX_UPLOAD_MB))
        )
    else:
        merged["max_upload_mb"] = parse_max_upload_mb(
            merged.get("max_upload_mb", DEFAULT_MAX_UPLOAD_MB)
        )
    if v := os.environ.get("MOSSWORK_BROWSER_IDLE_TIMEOUT_MINUTES"):
        merged["browser_idle_timeout_minutes"] = _coerce_int(
            "MOSSWORK_BROWSER_IDLE_TIMEOUT_MINUTES",
            v,
            int(
                merged.get(
                    "browser_idle_timeout_minutes",
                    DEFAULT_BROWSER_IDLE_TIMEOUT_MINUTES,
                )
            ),
        )

    capabilities = _parse_capabilities_section(raw.get("capabilities"))
    if v := os.environ.get("MOSSWORK_ENABLE_MOBILE"):
        forced = _coerce_bool("MOSSWORK_ENABLE_MOBILE", v, capabilities.mobile.enabled)
        capabilities = CapabilitiesConfig(
            mobile=MobileCapabilities(
                enabled=forced,
                backend=capabilities.mobile.backend,
                probed_at=capabilities.mobile.probed_at,
                reason=capabilities.mobile.reason,
            )
        )

    capabilities = _parse_capabilities_section(raw.get("capabilities"))
    if v := os.environ.get("MOSSWORK_ENABLE_MOBILE"):
        forced = _coerce_bool("MOSSWORK_ENABLE_MOBILE", v, capabilities.mobile.enabled)
        capabilities = CapabilitiesConfig(
            mobile=MobileCapabilities(
                enabled=forced,
                backend=capabilities.mobile.backend,
                probed_at=capabilities.mobile.probed_at,
                reason=capabilities.mobile.reason,
            )
        )

    backup = _parse_backup_section(raw.get("backup"))
    if v := os.environ.get("MOSSWORK_BACKUP_AUTO_ENABLED"):
        backup = replace(
            backup,
            auto_enabled=_coerce_bool("MOSSWORK_BACKUP_AUTO_ENABLED", v, backup.auto_enabled),
        )
    if v := os.environ.get("MOSSWORK_BACKUP_SCHEDULE"):
        schedule = v.strip() or backup.schedule
        backup = replace(backup, schedule=schedule)
    if v := os.environ.get("MOSSWORK_BACKUP_RETENTION_COUNT"):
        retention = _coerce_int("MOSSWORK_BACKUP_RETENTION_COUNT", v, backup.retention_count)
        if retention < 1:
            logger.warning(
                "env MOSSWORK_BACKUP_RETENTION_COUNT is < 1; using %s",
                backup.retention_count,
            )
            retention = backup.retention_count
        backup = replace(backup, retention_count=retention)
    if v := os.environ.get("MOSSWORK_BACKUP_INCLUDE_CONFIG"):
        backup = replace(
            backup,
            include_config=_coerce_bool("MOSSWORK_BACKUP_INCLUDE_CONFIG", v, backup.include_config),
        )
    if v := os.environ.get("MOSSWORK_BACKUP_INCLUDE_WORKSPACES"):
        backup = replace(
            backup,
            include_workspaces=_coerce_bool(
                "MOSSWORK_BACKUP_INCLUDE_WORKSPACES", v, backup.include_workspaces
            ),
        )
    if v := os.environ.get("MOSSWORK_BACKUP_INCLUDE_SKILL_PACKAGES"):
        backup = replace(
            backup,
            include_skill_packages=_coerce_bool(
                "MOSSWORK_BACKUP_INCLUDE_SKILL_PACKAGES",
                v,
                backup.include_skill_packages,
            ),
        )
    if v := os.environ.get("MOSSWORK_BACKUP_INCLUDE_PLUGINS"):
        backup = replace(
            backup,
            include_plugins=_coerce_bool(
                "MOSSWORK_BACKUP_INCLUDE_PLUGINS", v, backup.include_plugins
            ),
        )
    if v := os.environ.get("MOSSWORK_BACKUP_INCLUDE_KNOWLEDGE"):
        backup = replace(
            backup,
            include_knowledge=_coerce_bool(
                "MOSSWORK_BACKUP_INCLUDE_KNOWLEDGE", v, backup.include_knowledge
            ),
        )
    if v := os.environ.get("MOSSWORK_BACKUP_INCLUDE_CHATS"):
        backup = replace(
            backup,
            include_chats=_coerce_bool("MOSSWORK_BACKUP_INCLUDE_CHATS", v, backup.include_chats),
        )

    return MossworkConfig(
        bind_host=merged["bind_host"],
        port=int(merged["port"]),
        log_level=merged["log_level"],
        access_token_ttl_seconds=int(merged["access_token_ttl_seconds"]),
        login_max_attempts=int(merged.get("login_max_attempts", 5)),
        login_lockout_seconds=int(merged.get("login_lockout_seconds", 900)),
        cors_origins=list(merged.get("cors_origins") or []),
        default_timezone=str(merged.get("default_timezone") or "Asia/Shanghai"),
        company_url=desktop_company_url(),
        enterprise_release_source=str(merged.get("enterprise_release_source") or "desktop-clients"),
        download_concurrency=max(
            1,
            int(os.getenv("MOSSWORK_DOWNLOAD_CONCURRENCY", merged.get("download_concurrency", 8))),
        ),
        desktop_update_source=str(desktop_update_source),
        enable_dashboard=bool(merged["enable_dashboard"]),
        dashboard_cdn_hosts=list(merged.get("dashboard_cdn_hosts") or []),
        enable_api_docs=bool(merged["enable_api_docs"]),
        history_v2_enabled=_coerce_bool(
            "MOSSWORK_HISTORY_V2_ENABLED",
            os.environ.get(
                "MOSSWORK_HISTORY_V2_ENABLED", str(merged.get("history_v2_enabled", False))
            ),
            False,
        ),
        require_setup_password=bool(merged["require_setup_password"]),
        company_runtime_enabled=_coerce_bool(
            "company_runtime_enabled",
            os.environ.get(
                "MOSSWORK_COMPANY_RUNTIME_ENABLED",
                str(merged.get("company_runtime_enabled", False)),
            ),
            False,
        ),
        company_runtime_snapshot_profiles=snapshot_profiles,
        device_channel_enabled=_coerce_bool(
            "MOSSWORK_DEVICE_CHANNEL_ENABLED",
            os.environ.get(
                "MOSSWORK_DEVICE_CHANNEL_ENABLED", str(merged.get("device_channel_enabled", False))
            ),
            False,
        ),
        database=parse_database_config(merged_db),
        database_in_file=database_in_file,
        tls=_parse_tls_section(raw.get("tls")),
        backup=backup,
        payment_source=PaymentSource(path.parent, raw.get("fuiou"), raw.get("recharge")),
        capabilities=capabilities,
        monitoring=_parse_monitoring_section(raw.get("monitoring")),
        max_upload_mb=int(merged.get("max_upload_mb", DEFAULT_MAX_UPLOAD_MB)),
        browser_idle_timeout_minutes=max(
            0,
            int(
                merged.get(
                    "browser_idle_timeout_minutes",
                    DEFAULT_BROWSER_IDLE_TIMEOUT_MINUTES,
                )
            ),
        ),
    )
