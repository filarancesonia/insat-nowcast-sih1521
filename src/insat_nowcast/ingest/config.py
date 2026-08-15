"""Configuration for the ingestion module.

Design rule: **no credential ever appears in this repository.** MOSDAC requires a
registered login. The config file holds a *reference* to an environment variable name;
the value is read from the process environment at run time. If we ever commit a password
to this repo we have both failed the security basics and handed a judge an easy question.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import yaml

from . import spec

ProviderName = Literal["local", "http"]


class ConfigError(ValueError):
    """Raised when the configuration is missing or internally inconsistent."""


@dataclass(frozen=True, slots=True)
class ProductSpec:
    """One product stream we want to ingest.

    A stream is the combination of satellite, sensor, level and qualifier, plus how often
    a new file is expected. Example: INSAT-3D Imager L1B standard frames every 30 minutes.
    """

    satellite: str
    sensor: str
    level: str
    qualifier: str = spec.STANDARD_PRODUCT_MARKER
    #: Nominal minutes between consecutive frames of this stream.
    cadence_minutes: int = 30
    #: Minute-of-hour offsets at which frames are expected, e.g. [0, 30].
    #: Derived from the cadence when not given.
    slot_offsets: tuple[int, ...] = ()
    #: If False the stream is defined but skipped by the orchestrator.
    enabled: bool = True

    def __post_init__(self) -> None:
        if self.cadence_minutes <= 0 or 1440 % self.cadence_minutes:
            raise ConfigError(
                f"cadence_minutes must divide 1440 evenly, got {self.cadence_minutes}"
            )
        if not self.slot_offsets:
            offsets = tuple(range(0, 60, self.cadence_minutes)) or (0,)
            object.__setattr__(self, "slot_offsets", offsets)
        for offset in self.slot_offsets:
            if not 0 <= offset < 60:
                raise ConfigError(f"slot offset {offset} outside 0..59")

    @property
    def key(self) -> str:
        """Stable identifier used in the catalog and in log lines."""
        return f"{self.satellite}{self.sensor}_{self.level}_{self.qualifier}"

    @property
    def is_sub_hourly(self) -> bool:
        return self.cadence_minutes < 60


@dataclass(frozen=True, slots=True)
class HttpProviderConfig:
    """Settings for the authenticated HTTP provider.

    ``url_template`` is deliberately configurable rather than hard-coded. MOSDAC serves
    data through a login-protected order system; the exact download URL depends on the
    account tier (NRT versus general user) and must be confirmed from a registered
    account. Guessing an endpoint here would produce code that looks finished and fails
    on demo day, so the template is left for the team to fill in and the provider fails
    loudly until it is set. See README, "Wiring up the HTTP provider".
    """

    #: e.g. "https://<host>/<path>/{satellite}{sensor}_{date}_{time}_{level}_{qualifier}.h5"
    url_template: str = ""
    #: Name of the env var holding the username. The value is never stored in config.
    username_env: str = "MOSDAC_USERNAME"
    #: Name of the env var holding the password or token.
    password_env: str = "MOSDAC_PASSWORD"
    #: Optional bearer/API token env var; used instead of basic auth when present.
    token_env: str = "MOSDAC_TOKEN"
    timeout_seconds: float = 120.0
    #: Extra headers, e.g. a Referer some portals require.
    headers: dict[str, str] = field(default_factory=dict)
    verify_tls: bool = True

    def credentials(self) -> tuple[str, str] | None:
        """Read username/password from the environment. ``None`` when unset."""
        user = os.environ.get(self.username_env)
        password = os.environ.get(self.password_env)
        if user and password:
            return user, password
        return None

    def token(self) -> str | None:
        return os.environ.get(self.token_env) or None

    @property
    def is_configured(self) -> bool:
        return bool(self.url_template)


@dataclass(frozen=True, slots=True)
class RetryConfig:
    max_attempts: int = 4
    initial_delay_seconds: float = 2.0
    backoff_factor: float = 3.0
    max_delay_seconds: float = 120.0
    #: Random jitter fraction applied to each delay, to avoid hammering in lockstep.
    jitter: float = 0.25

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ConfigError("max_attempts must be >= 1")
        if self.backoff_factor < 1:
            raise ConfigError("backoff_factor must be >= 1")
        if not 0 <= self.jitter < 1:
            raise ConfigError("jitter must be in [0, 1)")


@dataclass(frozen=True, slots=True)
class Config:
    """Top-level ingestion configuration."""

    #: Where validated products are stored. This directory is append-only in normal use.
    raw_store: Path
    #: SQLite catalog file.
    catalog_path: Path
    #: Which provider to acquire from.
    provider: ProviderName = "local"
    #: Directory the local provider scans (a manual MOSDAC download folder).
    local_source_dir: Path | None = None
    #: Whether the local provider moves files out of the source dir after ingest.
    local_consume: bool = False
    http: HttpProviderConfig = field(default_factory=HttpProviderConfig)
    retry: RetryConfig = field(default_factory=RetryConfig)
    products: tuple[ProductSpec, ...] = ()
    #: Reject satellite ids not confirmed by the 2014 format document (3R, 3S).
    strict_satellite_ids: bool = False
    #: Verify HDF5 structure after download. Off only for speed on a known-good archive.
    validate_contents: bool = True
    #: Smallest plausible product size. Anything below is treated as a truncated download.
    min_file_bytes: int = 4096
    #: How far back a backfill run may reach, as a guard against a runaway request.
    max_backfill_days: int = 400

    # -- loading -----------------------------------------------------------------------

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, base_dir: Path | None = None) -> "Config":
        base = base_dir or Path.cwd()

        def resolve(value: str | None) -> Path | None:
            if value is None:
                return None
            path = Path(os.path.expandvars(str(value))).expanduser()
            return path if path.is_absolute() else (base / path).resolve()

        try:
            raw_store = resolve(data["raw_store"])
            catalog_path = resolve(data["catalog_path"])
        except KeyError as exc:
            raise ConfigError(f"missing required config key: {exc.args[0]}") from exc
        assert raw_store is not None and catalog_path is not None

        products = tuple(
            ProductSpec(
                satellite=str(item["satellite"]).upper(),
                sensor=str(item["sensor"]).upper(),
                level=str(item["level"]).upper(),
                qualifier=str(item.get("qualifier", spec.STANDARD_PRODUCT_MARKER)).upper(),
                cadence_minutes=int(item.get("cadence_minutes", 30)),
                slot_offsets=tuple(item.get("slot_offsets", ()) or ()),
                enabled=bool(item.get("enabled", True)),
            )
            for item in data.get("products", [])
        )
        if not products:
            raise ConfigError("config defines no products to ingest")

        http_raw = data.get("http", {}) or {}
        retry_raw = data.get("retry", {}) or {}

        provider = str(data.get("provider", "local")).lower()
        if provider not in ("local", "http"):
            raise ConfigError(f"unknown provider {provider!r}; use 'local' or 'http'")

        config = cls(
            raw_store=raw_store,
            catalog_path=catalog_path,
            provider=provider,  # type: ignore[arg-type]
            local_source_dir=resolve(data.get("local_source_dir")),
            local_consume=bool(data.get("local_consume", False)),
            http=HttpProviderConfig(
                url_template=str(http_raw.get("url_template", "")),
                username_env=str(http_raw.get("username_env", "MOSDAC_USERNAME")),
                password_env=str(http_raw.get("password_env", "MOSDAC_PASSWORD")),
                token_env=str(http_raw.get("token_env", "MOSDAC_TOKEN")),
                timeout_seconds=float(http_raw.get("timeout_seconds", 120.0)),
                headers=dict(http_raw.get("headers", {}) or {}),
                verify_tls=bool(http_raw.get("verify_tls", True)),
            ),
            retry=RetryConfig(
                max_attempts=int(retry_raw.get("max_attempts", 4)),
                initial_delay_seconds=float(retry_raw.get("initial_delay_seconds", 2.0)),
                backoff_factor=float(retry_raw.get("backoff_factor", 3.0)),
                max_delay_seconds=float(retry_raw.get("max_delay_seconds", 120.0)),
                jitter=float(retry_raw.get("jitter", 0.25)),
            ),
            products=products,
            strict_satellite_ids=bool(data.get("strict_satellite_ids", False)),
            validate_contents=bool(data.get("validate_contents", True)),
            min_file_bytes=int(data.get("min_file_bytes", 4096)),
            max_backfill_days=int(data.get("max_backfill_days", 400)),
        )
        config.check()
        return config

    @classmethod
    def load(cls, path: str | Path) -> "Config":
        """Load configuration from a YAML file."""
        config_path = Path(path).expanduser().resolve()
        if not config_path.is_file():
            raise ConfigError(
                f"config file not found: {config_path}\n"
                "Copy config/settings.example.yaml to config/settings.yaml and edit it."
            )
        with config_path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        if not isinstance(data, dict):
            raise ConfigError(f"{config_path} must contain a YAML mapping at the top level")
        return cls.from_dict(data, base_dir=config_path.parent.parent)

    # -- validation --------------------------------------------------------------------

    def check(self) -> None:
        """Fail early on a configuration that cannot possibly work."""
        if self.provider == "local" and self.local_source_dir is None:
            raise ConfigError("provider 'local' requires local_source_dir")
        if self.provider == "http" and not self.http.is_configured:
            raise ConfigError(
                "provider 'http' requires http.url_template. It is intentionally blank "
                "in the example config - see README, 'Wiring up the HTTP provider'."
            )
        if self.strict_satellite_ids:
            unconfirmed = sorted(
                {
                    p.satellite
                    for p in self.products
                    if p.satellite not in spec.SPEC_CONFIRMED_SATELLITE_IDS
                }
            )
            if unconfirmed:
                raise ConfigError(
                    f"strict_satellite_ids is on but products use {unconfirmed}, whose "
                    "ids are observed rather than stated in the 2014 format document"
                )
        seen: set[str] = set()
        for product in self.products:
            if product.key in seen:
                raise ConfigError(f"duplicate product stream {product.key}")
            seen.add(product.key)

    @property
    def enabled_products(self) -> tuple[ProductSpec, ...]:
        return tuple(p for p in self.products if p.enabled)

    def ensure_directories(self) -> None:
        self.raw_store.mkdir(parents=True, exist_ok=True)
        self.catalog_path.parent.mkdir(parents=True, exist_ok=True)


def utc_now() -> datetime:
    """Current time, timezone-aware UTC. Wrapped so tests can monkeypatch it."""
    return datetime.now(timezone.utc)
