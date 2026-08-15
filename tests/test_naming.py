"""Tests for INSAT product filename parsing.

The reference example comes from the official format document, section 1.5:
    3DIMG_26SEP2012_0730_L1B_STD.h5
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from insat_nowcast.ingest.naming import FilenameError, ProductId, build_filename

SPEC_EXAMPLE = "3DIMG_26SEP2012_0730_L1B_STD.h5"


def test_parses_the_example_from_the_specification():
    product = ProductId.parse(SPEC_EXAMPLE)
    assert product.satellite == "3D"
    assert product.sensor == "IMG"
    assert product.level == "L1B"
    assert product.qualifier == "STD"
    assert product.timestamp == datetime(2012, 9, 26, 7, 30, tzinfo=timezone.utc)


def test_round_trips_to_the_same_filename():
    assert ProductId.parse(SPEC_EXAMPLE).filename == SPEC_EXAMPLE


def test_timestamps_are_timezone_aware_utc():
    # Product times are GMT. A naive datetime here becomes a 5h30m error later.
    product = ProductId.parse(SPEC_EXAMPLE)
    assert product.timestamp.tzinfo is not None
    assert product.timestamp.utcoffset().total_seconds() == 0


def test_accepts_a_full_path():
    product = ProductId.parse(f"/downloads/mosdac/{SPEC_EXAMPLE}")
    assert product.filename == SPEC_EXAMPLE
    windows = ProductId.parse(rf"C:\Users\x\Downloads\{SPEC_EXAMPLE}")
    assert windows.filename == SPEC_EXAMPLE


@pytest.mark.parametrize(
    "name",
    [
        "3DSND_01JAN2024_0000_L1B_STD.h5",
        "3DIMG_15AUG2023_1230_L2B_HEM.h5",
        "3DIMG_15AUG2023_1230_L2G_IMR.h5",
        "3DIMG_15AUG2023_1230_L1C_ASI_MER.h5",
        "3RIMG_29FEB2024_0645_L1B_STD.h5",
    ],
)
def test_accepts_valid_variants(name):
    assert ProductId.parse(name).filename == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        "random.h5",
        "3DIMG_26SEP2012_0730_L1B_STD.hdf",     # wrong extension
        "3DIMG_26SEP2012_0730_STD.h5",          # no level
        "3DIMG_32SEP2012_0730_L1B_STD.h5",      # day 32
        "3DIMG_26XXX2012_0730_L1B_STD.h5",      # bad month token
        "3DIMG_26SEP2012_2530_L1B_STD.h5",      # hour 25
        "3DIMG_29FEB2023_0730_L1B_STD.h5",      # 2023 is not a leap year
        "9XIMG_26SEP2012_0730_L1B_STD.h5",      # unknown satellite
        "3DXXX_26SEP2012_0730_L1B_STD.h5",      # unknown sensor
        "3DIMG_26SEP2012_0730_L9Z_STD.h5",      # unknown level
    ],
)
def test_rejects_invalid_names(name):
    with pytest.raises(FilenameError):
        ProductId.parse(name)


def test_try_parse_returns_none_instead_of_raising():
    assert ProductId.try_parse("notes.txt") is None
    assert ProductId.try_parse(SPEC_EXAMPLE) is not None


def test_leap_day_is_accepted_in_a_leap_year():
    product = ProductId.parse("3DIMG_29FEB2024_0000_L1B_STD.h5")
    assert product.timestamp.day == 29


def test_relative_path_partitions_by_identity_and_date():
    product = ProductId.parse(SPEC_EXAMPLE)
    assert product.relative_path() == (
        f"3D/IMG/L1B/STD/2012/09/26/{SPEC_EXAMPLE}"
    )


def test_product_ids_sort_by_time():
    early = ProductId.parse("3DIMG_26SEP2012_0700_L1B_STD.h5")
    late = ProductId.parse("3DIMG_26SEP2012_0730_L1B_STD.h5")
    assert sorted([late, early]) == [early, late]


def test_product_ids_are_hashable_and_compare_by_value():
    a = ProductId.parse(SPEC_EXAMPLE)
    b = ProductId.parse(SPEC_EXAMPLE)
    assert a == b
    assert len({a, b}) == 1


def test_classification_helpers():
    imager = ProductId.parse(SPEC_EXAMPLE)
    assert imager.is_imager and not imager.is_sounder
    assert imager.is_standard
    assert not imager.is_rainfall_product
    assert imager.is_satellite_spec_confirmed

    rain = ProductId.parse("3DIMG_15AUG2023_1230_L2B_HEM.h5")
    assert rain.is_rainfall_product
    assert "Hydro Estimator" in rain.qualifier_description

    observed = ProductId.parse("3RIMG_15AUG2023_1230_L1B_STD.h5")
    assert not observed.is_satellite_spec_confirmed


def test_unknown_qualifier_parses_but_is_flagged():
    # A new product mnemonic is likelier than a corrupt archive, so we ingest it
    # and record that it was unrecognised rather than rejecting it.
    product = ProductId.parse("3DIMG_15AUG2023_1230_L2B_ZZZ.h5")
    assert product.qualifier == "ZZZ"
    assert not product.is_qualifier_known


def test_build_filename_matches_the_spec_example():
    built = build_filename(
        "3D", "IMG", datetime(2012, 9, 26, 7, 30, tzinfo=timezone.utc), "L1B", "STD"
    )
    assert built == SPEC_EXAMPLE


def test_build_filename_rejects_naive_datetime():
    with pytest.raises(FilenameError):
        build_filename("3D", "IMG", datetime(2012, 9, 26, 7, 30), "L1B", "STD")


def test_constructing_directly_still_validates():
    with pytest.raises(FilenameError):
        ProductId(
            satellite="XX",
            sensor="IMG",
            level="L1B",
            qualifier="STD",
            timestamp=datetime(2012, 9, 26, 7, 30, tzinfo=timezone.utc),
        )


def test_parsing_is_case_insensitive_but_output_is_canonical():
    product = ProductId.parse("3dimg_26sep2012_0730_l1b_std.h5")
    assert product.filename == SPEC_EXAMPLE
