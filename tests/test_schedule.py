"""Tests for the expected-slot grid and gap detection.

This is the part of M1 that protects M2 and M3 from silently building a training
sequence across a hole in the record.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from insat_nowcast.ingest.config import ConfigError, ProductSpec
from insat_nowcast.ingest.schedule import (
    completeness,
    expected_products,
    expected_slots,
    find_gaps,
    longest_run_available,
)

START = datetime(2023, 7, 1, 0, 0, tzinfo=timezone.utc)


def test_thirty_minute_cadence_yields_hh00_and_hh30(imager_stream):
    slots = list(expected_slots(imager_stream, START, START + timedelta(hours=2)))
    assert [s.strftime("%H:%M") for s in slots] == [
        "00:00", "00:30", "01:00", "01:30", "02:00"
    ]


def test_bounds_are_inclusive(imager_stream):
    slots = list(expected_slots(imager_stream, START, START + timedelta(minutes=30)))
    assert slots == [START, START + timedelta(minutes=30)]


def test_range_starting_mid_slot_excludes_the_earlier_slot(imager_stream):
    slots = list(
        expected_slots(
            imager_stream, START + timedelta(minutes=10), START + timedelta(hours=1)
        )
    )
    assert [s.strftime("%H:%M") for s in slots] == ["00:30", "01:00"]


def test_fifteen_minute_staggered_stream():
    # INSAT-3DR offset from INSAT-3D gives the ~15 min combined stream.
    stream = ProductSpec(
        satellite="3R", sensor="IMG", level="L1B",
        cadence_minutes=30, slot_offsets=(15, 45),
    )
    slots = list(expected_slots(stream, START, START + timedelta(hours=1)))
    assert [s.strftime("%H:%M") for s in slots] == ["00:15", "00:45"]


def test_three_hourly_sounder_cadence(sounder_stream):
    slots = list(expected_slots(sounder_stream, START, START + timedelta(days=1)))
    assert [s.strftime("%H:%M") for s in slots] == [
        "00:00", "03:00", "06:00", "09:00", "12:00", "15:00", "18:00", "21:00", "00:00"
    ]


def test_multi_hour_cadence_is_aligned_regardless_of_start(sounder_stream):
    # A run that starts at 04:00 must land on the same global grid as one starting
    # at midnight, otherwise two runs disagree about what "expected" means.
    from_midnight = set(expected_slots(sounder_stream, START, START + timedelta(days=1)))
    from_four = list(
        expected_slots(
            sounder_stream, START + timedelta(hours=4), START + timedelta(days=1)
        )
    )
    assert from_four
    assert all(slot in from_midnight for slot in from_four)


def test_expected_products_carry_stream_identity(imager_stream):
    products = list(expected_products(imager_stream, START, START + timedelta(hours=1)))
    assert len(products) == 3
    assert products[0].filename == "3DIMG_01JUL2023_0000_L1B_STD.h5"
    assert all(p.satellite == "3D" and p.level == "L1B" for p in products)


def test_naive_datetimes_are_rejected(imager_stream):
    with pytest.raises(ValueError):
        list(expected_slots(imager_stream, datetime(2023, 7, 1), datetime(2023, 7, 2)))


def test_end_before_start_is_rejected(imager_stream):
    with pytest.raises(ValueError):
        list(expected_slots(imager_stream, START, START - timedelta(hours=1)))


def test_cadence_must_divide_the_day():
    with pytest.raises(ConfigError):
        ProductSpec(satellite="3D", sensor="IMG", level="L1B", cadence_minutes=7)


# ------------------------------------------------------------------ gaps

def test_no_gaps_when_everything_is_present(imager_stream):
    end = START + timedelta(hours=2)
    present = list(expected_slots(imager_stream, START, end))
    assert find_gaps(imager_stream, present, START, end) == []


def test_a_single_missing_slot_is_one_gap(imager_stream):
    end = START + timedelta(hours=2)
    slots = list(expected_slots(imager_stream, START, end))
    present = [s for s in slots if s != slots[2]]

    gaps = find_gaps(imager_stream, present, START, end)
    assert len(gaps) == 1
    assert gaps[0].slot_count == 1
    assert gaps[0].start == slots[2]
    assert "1 slot missing" in str(gaps[0])


def test_consecutive_missing_slots_group_into_one_gap(imager_stream):
    end = START + timedelta(hours=3)
    slots = list(expected_slots(imager_stream, START, end))
    missing = set(slots[2:5])
    present = [s for s in slots if s not in missing]

    gaps = find_gaps(imager_stream, present, START, end)
    assert len(gaps) == 1
    assert gaps[0].slot_count == 3
    assert gaps[0].duration == timedelta(minutes=90)


def test_separated_holes_produce_separate_gaps(imager_stream):
    end = START + timedelta(hours=4)
    slots = list(expected_slots(imager_stream, START, end))
    missing = {slots[1], slots[5], slots[6]}
    present = [s for s in slots if s not in missing]

    gaps = find_gaps(imager_stream, present, START, end)
    assert [g.slot_count for g in gaps] == [1, 2]


def test_gap_at_the_very_end_is_reported(imager_stream):
    end = START + timedelta(hours=2)
    slots = list(expected_slots(imager_stream, START, end))
    present = slots[:-2]

    gaps = find_gaps(imager_stream, present, START, end)
    assert len(gaps) == 1
    assert gaps[0].slot_count == 2
    assert gaps[0].end == slots[-1]


def test_everything_missing_is_a_single_gap(imager_stream):
    end = START + timedelta(hours=2)
    gaps = find_gaps(imager_stream, [], START, end)
    assert len(gaps) == 1
    assert gaps[0].slot_count == 5


# ------------------------------------------------------------------ runs

def test_longest_run_finds_the_biggest_unbroken_stretch(imager_stream):
    end = START + timedelta(hours=5)
    slots = list(expected_slots(imager_stream, START, end))
    missing = {slots[1], slots[7]}
    present = [s for s in slots if s not in missing]

    run = longest_run_available(imager_stream, present, START, end)
    assert run is not None
    run_start, run_end, count = run
    assert count == 5           # slots 2..6
    assert run_start == slots[2]
    assert run_end == slots[6]


def test_longest_run_is_none_when_nothing_is_present(imager_stream):
    end = START + timedelta(hours=2)
    assert longest_run_available(imager_stream, [], START, end) is None


def test_completeness_fraction(imager_stream):
    end = START + timedelta(hours=2)
    slots = list(expected_slots(imager_stream, START, end))
    assert completeness(imager_stream, slots, START, end) == 1.0
    assert completeness(imager_stream, [], START, end) == 0.0
    assert completeness(imager_stream, slots[:3], START, end) == pytest.approx(0.6)


def test_present_timestamps_in_another_timezone_still_match(imager_stream):
    # The catalog stores UTC, but a caller may pass something else. Comparing
    # instants rather than wall-clock values is what keeps this correct.
    from datetime import timezone as tz

    end = START + timedelta(hours=1)
    ist = tz(timedelta(hours=5, minutes=30))
    present = [s.astimezone(ist) for s in expected_slots(imager_stream, START, end)]
    assert find_gaps(imager_stream, present, START, end) == []
