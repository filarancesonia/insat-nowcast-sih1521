"""Shared test fixtures."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from insat_nowcast.ingest.config import Config, ProductSpec  # noqa: E402
from insat_nowcast.ingest.naming import ProductId  # noqa: E402

START = datetime(2023, 7, 1, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def imager_stream() -> ProductSpec:
    """INSAT-3D Imager L1B standard frames at the nominal 30-minute cadence."""
    return ProductSpec(
        satellite="3D", sensor="IMG", level="L1B", qualifier="STD",
        cadence_minutes=30, slot_offsets=(0, 30),
    )


@pytest.fixture
def sounder_stream() -> ProductSpec:
    """INSAT-3D Sounder L2B at the nominal 3-hourly cadence."""
    return ProductSpec(
        satellite="3D", sensor="SND", level="L2B", qualifier="SA1",
        cadence_minutes=180,
    )


@pytest.fixture
def make_product():
    """Build a ProductId at ``START + index * cadence``."""

    def _make(index: int = 0, *, cadence: int = 30, **overrides) -> ProductId:
        fields = {
            "satellite": "3D",
            "sensor": "IMG",
            "level": "L1B",
            "qualifier": "STD",
            "timestamp": START + timedelta(minutes=index * cadence),
        }
        fields.update(overrides)
        return ProductId(**fields)

    return _make


@pytest.fixture
def write_frame():
    """Write a synthetic INSAT-like HDF5 file. Skips if h5py is unavailable."""
    pytest.importorskip("h5py")
    from make_synthetic_frames import write_frame as _write

    return _write


@pytest.fixture
def incoming_dir(tmp_path: Path) -> Path:
    path = tmp_path / "incoming"
    path.mkdir()
    return path


@pytest.fixture
def config(tmp_path: Path, incoming_dir: Path, imager_stream: ProductSpec) -> Config:
    return Config(
        raw_store=tmp_path / "raw",
        catalog_path=tmp_path / "catalog.sqlite",
        provider="local",
        local_source_dir=incoming_dir,
        products=(imager_stream,),
    )
