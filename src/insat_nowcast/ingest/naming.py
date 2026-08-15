"""Parse and build INSAT product filenames.

The convention (INSAT-3D Data Products Format Document, section 1.5) is::

    SSNNN_DDMMMYYYY_HHmm_LOP_XXX.h5

    SS         Satellite ID          3D = INSAT-3D
    NNN        Sensor ID             IMG = Imager, SND = Sounder
    DDMMMYYYY  Date of acquisition   e.g. 26SEP2012
    HHmm       Time of acquisition   GMT, e.g. 0730
    LOP        Level of processing   L1B, L1C, L2B, ...
    XXX        Parameter name, or STD, or sector name

    example: 3DIMG_26SEP2012_0730_L1B_STD.h5

Times in filenames are GMT (spec root attribute 15, "Acquisition_Time_in_GMT"), so every
datetime this module produces is timezone-aware UTC. Nothing downstream should ever see a
naive datetime - that is how off-by-5:30 bugs get into a monsoon dataset.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Final

from . import spec


class FilenameError(ValueError):
    """Raised when a filename does not follow the INSAT product convention."""


_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(?P<sat>[A-Z0-9]{2})"
    r"(?P<sensor>[A-Z]{3})"
    r"_(?P<day>\d{2})(?P<mon>[A-Z]{3})(?P<year>\d{4})"
    r"_(?P<hour>\d{2})(?P<minute>\d{2})"
    r"_(?P<level>L\d[A-Z])"
    r"_(?P<qualifier>[A-Z0-9_]+)"
    r"\.h5$",
    re.IGNORECASE,
)

_MONTH_INDEX: Final[dict[str, int]] = {
    token: i + 1 for i, token in enumerate(spec.MONTH_TOKENS)
}


@dataclass(frozen=True, slots=True)
class ProductId:
    """A parsed INSAT product filename.

    This is the identity of a frame throughout the whole pipeline. It is hashable and
    ordered by acquisition time, so it can be used as a dict key and sorted directly.
    """

    satellite: str      # "3D"
    sensor: str         # "IMG"
    timestamp: datetime  # timezone-aware, UTC
    level: str          # "L1B"
    qualifier: str      # "STD" / "HEM" / "ASI_MER" ...

    def __post_init__(self) -> None:
        """Validate on every construction path, not only on :meth:`parse`."""
        if self.satellite not in spec.SATELLITE_IDS:
            raise FilenameError(
                f"unknown satellite id {self.satellite!r}; "
                f"known: {sorted(spec.SATELLITE_IDS)}"
            )
        if self.sensor not in spec.SENSOR_IDS:
            raise FilenameError(
                f"unknown sensor id {self.sensor!r}; known: {sorted(spec.SENSOR_IDS)}"
            )
        if self.level not in spec.PROCESSING_LEVELS:
            raise FilenameError(
                f"unknown processing level {self.level!r}; "
                f"known: {sorted(spec.PROCESSING_LEVELS)}"
            )
        if self.timestamp.tzinfo is None:
            raise FilenameError(
                "timestamp must be timezone-aware; product times are GMT"
            )

    # -- construction ------------------------------------------------------------------

    @classmethod
    def parse(cls, filename: str) -> "ProductId":
        """Parse a product filename. Accepts a bare name or a full path.

        Raises
        ------
        FilenameError
            If the name does not match the convention, or contains a field value that is
            not in the specification (unknown sensor, impossible date, and so on).
        """
        name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
        match = _PATTERN.match(name)
        if match is None:
            raise FilenameError(
                f"{name!r} does not match SSNNN_DDMMMYYYY_HHmm_LOP_XXX.h5"
            )

        satellite = match["sat"].upper()
        sensor = match["sensor"].upper()
        level = match["level"].upper()
        qualifier = match["qualifier"].upper()
        month_token = match["mon"].upper()

        if satellite not in spec.SATELLITE_IDS:
            raise FilenameError(
                f"unknown satellite id {satellite!r} in {name!r}; "
                f"known: {sorted(spec.SATELLITE_IDS)}"
            )
        if sensor not in spec.SENSOR_IDS:
            raise FilenameError(
                f"unknown sensor id {sensor!r} in {name!r}; "
                f"known: {sorted(spec.SENSOR_IDS)}"
            )
        if level not in spec.PROCESSING_LEVELS:
            raise FilenameError(
                f"unknown processing level {level!r} in {name!r}; "
                f"known: {sorted(spec.PROCESSING_LEVELS)}"
            )
        if month_token not in _MONTH_INDEX:
            raise FilenameError(f"bad month token {month_token!r} in {name!r}")

        try:
            timestamp = datetime(
                year=int(match["year"]),
                month=_MONTH_INDEX[month_token],
                day=int(match["day"]),
                hour=int(match["hour"]),
                minute=int(match["minute"]),
                tzinfo=timezone.utc,
            )
        except ValueError as exc:  # 31FEB, hour 25, ...
            raise FilenameError(f"invalid date/time in {name!r}: {exc}") from exc

        return cls(
            satellite=satellite,
            sensor=sensor,
            timestamp=timestamp,
            level=level,
            qualifier=qualifier,
        )

    @classmethod
    def try_parse(cls, filename: str) -> "ProductId | None":
        """Like :meth:`parse` but returns ``None`` instead of raising.

        Use this when scanning a directory that may contain unrelated files.
        """
        try:
            return cls.parse(filename)
        except FilenameError:
            return None

    # -- rendering ---------------------------------------------------------------------

    @property
    def filename(self) -> str:
        """The canonical filename for this product."""
        ts = self.timestamp.astimezone(timezone.utc)
        month = spec.MONTH_TOKENS[ts.month - 1]
        return (
            f"{self.satellite}{self.sensor}"
            f"_{ts.day:02d}{month}{ts.year:04d}"
            f"_{ts.hour:02d}{ts.minute:02d}"
            f"_{self.level}_{self.qualifier}{spec.PRODUCT_EXTENSION}"
        )

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.filename

    def __lt__(self, other: "ProductId") -> bool:
        if not isinstance(other, ProductId):
            return NotImplemented
        return self._sort_key() < other._sort_key()

    def _sort_key(self) -> tuple[datetime, str, str, str, str]:
        return (self.timestamp, self.satellite, self.sensor, self.level, self.qualifier)

    # -- properties --------------------------------------------------------------------

    @property
    def satellite_name(self) -> str:
        return spec.SATELLITE_IDS[self.satellite]

    @property
    def sensor_name(self) -> str:
        return spec.SENSOR_IDS[self.sensor]

    @property
    def is_imager(self) -> bool:
        return self.sensor == "IMG"

    @property
    def is_sounder(self) -> bool:
        return self.sensor == "SND"

    @property
    def is_standard(self) -> bool:
        """True for a full-frame standard product (qualifier ``STD``)."""
        return self.qualifier == spec.STANDARD_PRODUCT_MARKER

    @property
    def is_rainfall_product(self) -> bool:
        """True for HEM / IMR / GPI - the operational rainfall estimates."""
        return self.qualifier in spec.RAINFALL_PRODUCTS

    @property
    def qualifier_description(self) -> str:
        if self.is_standard:
            return "Standard full-frame product"
        if self.qualifier in spec.PARAMETER_MNEMONICS:
            return spec.PARAMETER_MNEMONICS[self.qualifier]
        if self.qualifier in spec.SECTOR_MNEMONICS:
            return spec.SECTOR_MNEMONICS[self.qualifier]
        return "Unrecognised qualifier"

    @property
    def is_qualifier_known(self) -> bool:
        """False for a syntactically valid but undocumented trailing field.

        We still ingest these - a new product mnemonic is far more likely than a corrupt
        archive - but the catalog records the fact so it can be reviewed.
        """
        return self.qualifier in spec.VALID_QUALIFIERS

    @property
    def is_satellite_spec_confirmed(self) -> bool:
        """False for 3R / 3S, whose ids are observed rather than in the 2014 document."""
        return self.satellite in spec.SPEC_CONFIRMED_SATELLITE_IDS

    # -- storage helpers ---------------------------------------------------------------

    def relative_path(self) -> str:
        """Path of this product inside the raw store, relative to its root.

        Layout::

            <satellite>/<sensor>/<level>/<qualifier>/<YYYY>/<MM>/<DD>/<filename>

        Partitioning by date keeps directory sizes sane: a full monsoon season of
        15-minute Imager frames is on the order of 10^4 files.
        """
        ts = self.timestamp.astimezone(timezone.utc)
        return "/".join(
            (
                self.satellite,
                self.sensor,
                self.level,
                self.qualifier,
                f"{ts.year:04d}",
                f"{ts.month:02d}",
                f"{ts.day:02d}",
                self.filename,
            )
        )


def build_filename(
    satellite: str,
    sensor: str,
    timestamp: datetime,
    level: str,
    qualifier: str = spec.STANDARD_PRODUCT_MARKER,
) -> str:
    """Build a canonical product filename.

    Mainly used to work out *what to ask the provider for* at a given time slot, and by
    the test fixtures. Validates its inputs against the specification.
    """
    if timestamp.tzinfo is None:
        raise FilenameError("timestamp must be timezone-aware (products are in GMT)")
    return ProductId(
        satellite=satellite.upper(),
        sensor=sensor.upper(),
        timestamp=timestamp,
        level=level.upper(),
        qualifier=qualifier.upper(),
    ).filename
