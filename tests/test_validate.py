"""Tests for structural validation of downloaded products.

Every one of these corresponds to a real way an ingestion can go wrong. The HTML-page
case in particular is the classic symptom of an expired login against a portal.
"""

from __future__ import annotations

import pytest

from insat_nowcast.ingest import spec
from insat_nowcast.ingest.validate import (
    required_datasets_for,
    validate_file,
)

pytest.importorskip("h5py")


def test_accepts_a_well_formed_frame(tmp_path, make_product, write_frame):
    product = make_product(0)
    path = write_frame(tmp_path / product.filename, product)

    result = validate_file(path, product)

    assert result.ok
    assert result.reason == "ok"
    assert not result.warnings
    assert "IMG_TIR1" in result.datasets


def test_rejects_a_file_that_is_too_small(tmp_path, make_product):
    product = make_product(0)
    path = tmp_path / product.filename
    path.write_bytes(b"tiny")

    result = validate_file(path, product, min_bytes=4096)

    assert not result.ok
    assert "below the" in result.reason


def test_rejects_an_html_error_page_saved_as_h5(tmp_path, make_product):
    # An expired session commonly returns a login page with HTTP 200.
    product = make_product(0)
    path = tmp_path / product.filename
    path.write_bytes(b"<!DOCTYPE html><html><body>Session expired</body></html>" * 200)

    result = validate_file(path, product)

    assert not result.ok
    assert "not an HDF5 file" in result.reason
    assert "expired login" in result.reason


def test_rejects_a_truncated_hdf5_file(tmp_path, make_product, write_frame):
    product = make_product(0)
    path = write_frame(tmp_path / product.filename, product)
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 2])

    result = validate_file(path, product)
    assert not result.ok


def test_rejects_a_frame_missing_a_required_channel(tmp_path, make_product, write_frame):
    product = make_product(0)
    path = write_frame(
        tmp_path / product.filename, product, omit_dataset="IMG_TIR1"
    )

    result = validate_file(path, product)

    assert not result.ok
    assert "IMG_TIR1" in result.reason


def test_rejects_a_time_mismatch_between_filename_and_contents(
    tmp_path, make_product, write_frame
):
    # This is fatal, not a warning: it mislabels every sequence M2 builds.
    product = make_product(0)
    path = write_frame(tmp_path / product.filename, product, corrupt_time=True)

    result = validate_file(path, product)

    assert not result.ok
    assert "acquisition time inside the file" in result.reason


def test_missing_file_is_reported_not_raised(tmp_path, make_product):
    product = make_product(0)
    result = validate_file(tmp_path / "nope.h5", product)
    assert not result.ok
    assert "does not exist" in result.reason


def test_signature_only_mode_skips_content_checks(tmp_path, make_product, write_frame):
    product = make_product(0)
    path = write_frame(tmp_path / product.filename, product, omit_dataset="IMG_TIR1")

    # With content checking off, a structurally incomplete file passes. This is why
    # validate_contents defaults to true in the config.
    assert validate_file(path, product, check_contents=False).ok
    assert not validate_file(path, product, check_contents=True).ok


def test_result_is_truthy_and_falsy_as_expected(tmp_path, make_product, write_frame):
    product = make_product(0)
    good = write_frame(tmp_path / product.filename, product)
    assert validate_file(good, product)

    bad = tmp_path / "bad.h5"
    bad.write_bytes(b"x" * 10000)
    assert not validate_file(bad, product)


# ------------------------------------------------------------------ requirements

def test_l1b_imager_requires_all_six_channels(make_product):
    required = required_datasets_for(make_product(0))
    assert set(required) == set(spec.IMAGER_CHANNEL_DATASETS)
    assert len(required) == 6


def test_l1b_sounder_requires_the_nineteen_channels(make_product):
    product = make_product(0, sensor="SND")
    required = required_datasets_for(product)
    assert len(required) == 19
    assert "SND_LWIR7" in required
    assert "SND_VIS" in required


def test_derived_product_requires_its_own_dataset(make_product):
    rain = make_product(0, level="L2B", qualifier="HEM")
    assert required_datasets_for(rain) == ("HEM",)


def test_unknown_qualifier_requires_nothing_specific(make_product):
    # Permissive on purpose: a new mnemonic is likelier than a corrupt archive.
    unknown = make_product(0, level="L2B", qualifier="ZZZ")
    assert required_datasets_for(unknown) == ()


def test_rainfall_product_validates(tmp_path, make_product, write_frame):
    product = make_product(0, level="L2B", qualifier="HEM")
    path = write_frame(tmp_path / product.filename, product)
    result = validate_file(path, product)
    assert result.ok
    assert "HEM" in result.datasets
