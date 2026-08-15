"""M1 - Data Ingestion.

Acquires INSAT-3D / 3DR / 3DS products into a local raw store, validates them, and keeps
a catalog of what we hold and what is missing.

Typical use from another module::

    from insat_nowcast.ingest import Catalog, Config, FrameStatus

    config = Config.load("config/settings.yaml")
    with Catalog(config.catalog_path) as catalog:
        frames = catalog.query(product_key="3DIMG_L1B_STD", status=FrameStatus.PRESENT)

Command line::

    python -m insat_nowcast.ingest.cli status
    python -m insat_nowcast.ingest.cli discover
    python -m insat_nowcast.ingest.cli backfill --start 2023-07-01 --end 2023-07-03
    python -m insat_nowcast.ingest.cli gaps --start 2023-07-01 --end 2023-07-03
"""

from __future__ import annotations

from .catalog import Catalog, FrameRecord, FrameStatus
from .config import Config, ConfigError, ProductSpec, RetryConfig
from .ingest import IngestReport, Ingestor
from .naming import FilenameError, ProductId, build_filename
from .schedule import Gap, completeness, expected_products, expected_slots, find_gaps
from .storage import RawStore, StoredFile, sha256_of
from .validate import ValidationResult, validate_file

__all__ = [
    "Catalog",
    "Config",
    "ConfigError",
    "FilenameError",
    "FrameRecord",
    "FrameStatus",
    "Gap",
    "IngestReport",
    "Ingestor",
    "ProductId",
    "ProductSpec",
    "RawStore",
    "RetryConfig",
    "StoredFile",
    "ValidationResult",
    "build_filename",
    "completeness",
    "expected_products",
    "expected_slots",
    "find_gaps",
    "sha256_of",
    "validate_file",
]
