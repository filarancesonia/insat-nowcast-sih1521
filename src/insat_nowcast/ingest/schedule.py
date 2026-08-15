"""What frames *should* exist, and which ones are missing.

This is the part of M1 that later modules depend on most. A nowcasting model is trained on
a *sequence* of frames; if one frame in the middle of a sequence is missing and nobody
notices, M2 will silently build a training sample that jumps 60 minutes where it thinks it
jumped 30. That is a data bug that produces a plausible-looking model and a wrong one.

So M1 does not just download what it can find. It computes the expected slot grid from the
declared cadence, compares it to what the catalog holds, and reports the holes.

Cadence reference (see the research brief, section 4.3):

* INSAT-3D Imager frame time is about 25 minutes in normal mode, with observations over
  the Indian region provided at a 30-minute interval (HH:00 and HH:30).
* INSAT-3D and INSAT-3DR imagers are operated in a staggered mode giving a new dataset
  roughly every 15 minutes when both are combined.
* INSAT-3D Sounder gives a full-frame sounding roughly every 3 hours; the INSAT-3DR
  sounder is roughly hourly.

Those are *nominal* cadences. Real archives have gaps for eclipse periods, maintenance and
station outages, so a missing slot is normal and expected - the point is to know about it.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .config import ProductSpec
from .naming import ProductId


def _floor_to_hour(moment: datetime) -> datetime:
    return moment.replace(minute=0, second=0, microsecond=0)


def expected_slots(
    product: ProductSpec, start: datetime, end: datetime
) -> Iterator[datetime]:
    """Yield every nominal acquisition time for ``product`` in ``[start, end]``.

    Both bounds are inclusive and must be timezone-aware. Slots are generated from the
    declared ``slot_offsets`` within each hour, which handles cadences that do not divide
    an hour evenly as well as the plain 15/30/60 minute cases.
    """
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("start and end must be timezone-aware")
    if end < start:
        raise ValueError("end must not be before start")

    start = start.astimezone(timezone.utc)
    end = end.astimezone(timezone.utc)

    if product.cadence_minutes >= 60:
        # Multi-hour cadence: step from the first aligned slot at or after `start`.
        step = timedelta(minutes=product.cadence_minutes)
        anchor = _floor_to_hour(start).replace(minute=product.slot_offsets[0])
        day_start = anchor.replace(hour=0)
        # Align the anchor onto the global grid so runs starting mid-day agree with
        # runs starting at midnight.
        elapsed = (start - day_start) // step
        current = day_start + elapsed * step
        while current < start:
            current += step
        while current <= end:
            yield current
            current += step
        return

    hour = _floor_to_hour(start)
    while hour <= end:
        for offset in product.slot_offsets:
            slot = hour + timedelta(minutes=offset)
            if start <= slot <= end:
                yield slot
        hour += timedelta(hours=1)


def expected_products(
    product: ProductSpec, start: datetime, end: datetime
) -> Iterator[ProductId]:
    """Yield a :class:`ProductId` for every expected slot."""
    for slot in expected_slots(product, start, end):
        yield ProductId(
            satellite=product.satellite,
            sensor=product.sensor,
            level=product.level,
            qualifier=product.qualifier,
            timestamp=slot,
        )


@dataclass(frozen=True, slots=True)
class Gap:
    """A run of consecutive missing slots in one stream."""

    product_key: str
    start: datetime
    end: datetime
    slot_count: int
    cadence_minutes: int

    @property
    def duration(self) -> timedelta:
        return self.end - self.start + timedelta(minutes=self.cadence_minutes)

    def __str__(self) -> str:
        if self.slot_count == 1:
            return f"{self.product_key}: 1 slot missing at {self.start:%Y-%m-%d %H:%M}Z"
        return (
            f"{self.product_key}: {self.slot_count} slots missing, "
            f"{self.start:%Y-%m-%d %H:%M}Z to {self.end:%Y-%m-%d %H:%M}Z "
            f"({self.duration.total_seconds() / 3600:.1f} h)"
        )


def find_gaps(
    product: ProductSpec,
    present_timestamps: Sequence[datetime],
    start: datetime,
    end: datetime,
) -> list[Gap]:
    """Group missing slots into contiguous gaps.

    Reporting 400 individual missing slots is noise; reporting "3 gaps, the longest 5.5
    hours on 12 July" is information.
    """
    present = {ts.astimezone(timezone.utc) for ts in present_timestamps}
    gaps: list[Gap] = []
    run_start: datetime | None = None
    run_end: datetime | None = None
    run_length = 0

    for slot in expected_slots(product, start, end):
        if slot in present:
            if run_start is not None and run_end is not None:
                gaps.append(
                    Gap(product.key, run_start, run_end, run_length, product.cadence_minutes)
                )
                run_start = run_end = None
                run_length = 0
        else:
            if run_start is None:
                run_start = slot
            run_end = slot
            run_length += 1

    if run_start is not None and run_end is not None:
        gaps.append(Gap(product.key, run_start, run_end, run_length, product.cadence_minutes))
    return gaps


def longest_run_available(
    product: ProductSpec,
    present_timestamps: Sequence[datetime],
    start: datetime,
    end: datetime,
) -> tuple[datetime, datetime, int] | None:
    """Longest unbroken stretch of present slots, as ``(start, end, count)``.

    M3 uses this to pick training periods: an unbroken run is where valid input sequences
    can be cut without straddling a gap.
    """
    present = {ts.astimezone(timezone.utc) for ts in present_timestamps}
    best: tuple[datetime, datetime, int] | None = None
    run_start: datetime | None = None
    previous: datetime | None = None
    count = 0

    for slot in expected_slots(product, start, end):
        if slot in present:
            if run_start is None:
                run_start = slot
                count = 0
            previous = slot
            count += 1
        else:
            if run_start is not None and previous is not None:
                if best is None or count > best[2]:
                    best = (run_start, previous, count)
            run_start = None
            count = 0

    if run_start is not None and previous is not None:
        if best is None or count > best[2]:
            best = (run_start, previous, count)
    return best


def completeness(
    product: ProductSpec,
    present_timestamps: Sequence[datetime],
    start: datetime,
    end: datetime,
) -> float:
    """Fraction of expected slots we actually hold, in ``[0, 1]``."""
    expected = list(expected_slots(product, start, end))
    if not expected:
        return 0.0
    present = {ts.astimezone(timezone.utc) for ts in present_timestamps}
    return sum(1 for slot in expected if slot in present) / len(expected)
