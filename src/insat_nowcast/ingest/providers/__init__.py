"""Acquisition providers."""

from __future__ import annotations

from ..config import Config
from .base import (
    Fetched,
    PermanentProviderError,
    ProductNotAvailable,
    Provider,
    ProviderError,
)
from .http import HttpProvider
from .local import LocalProvider

__all__ = [
    "Fetched",
    "HttpProvider",
    "LocalProvider",
    "PermanentProviderError",
    "ProductNotAvailable",
    "Provider",
    "ProviderError",
    "build_provider",
]


def build_provider(config: Config) -> Provider:
    """Construct the provider named in the configuration."""
    if config.provider == "local":
        if config.local_source_dir is None:  # pragma: no cover - Config.check covers it
            raise ValueError("provider 'local' requires local_source_dir")
        return LocalProvider(config.local_source_dir, consume=config.local_consume)
    if config.provider == "http":
        return HttpProvider(config.http)
    raise ValueError(f"unknown provider {config.provider!r}")
