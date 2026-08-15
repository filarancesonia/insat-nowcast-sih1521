"""Structural validation of a downloaded INSAT product.

A file that downloads without an HTTP error can still be useless: a truncated transfer, an
HTML error page saved with a ``.h5`` extension (a classic when a session has expired), or
a genuine product missing the channel we need. Catching that here - at ingestion - is much
cheaper than discovering it three modules later inside a training loop.

Checks performed, cheapest first:

1. size is above a plausible floor
2. the file begins with the HDF5 signature
3. HDF5 opens and the required root attributes are present
4. the datasets this project needs actually exist
5. the acquisition time inside the file agrees with the filename

Check 5 matters more than it looks. If the filename and the internal timestamp disagree,
every sequence M2 builds from that file is mislabelled in time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import spec
from .naming import ProductId

#: First 8 bytes of every HDF5 file.
HDF5_SIGNATURE = b"\x89HDF\r\n\x1a\n"


@dataclass(frozen=True, slots=True)
class ValidationResult:
    """Outcome of validating one file."""

    ok: bool
    reason: str = "ok"
    #: Non-fatal observations. The file is still accepted.
    warnings: tuple[str, ...] = field(default_factory=tuple)
    #: Datasets found at the root of the file, when we got far enough to look.
    datasets: tuple[str, ...] = field(default_factory=tuple)

    def __bool__(self) -> bool:
        return self.ok

    @classmethod
    def failure(cls, reason: str) -> "ValidationResult":
        return cls(ok=False, reason=reason)

    @classmethod
    def success(
        cls,
        *,
        warnings: tuple[str, ...] = (),
        datasets: tuple[str, ...] = (),
    ) -> "ValidationResult":
        return cls(ok=True, reason="ok", warnings=warnings, datasets=datasets)


def required_datasets_for(product: ProductId) -> tuple[str, ...]:
    """Which datasets must be present for this product to be usable by this project.

    For L1B/L1C we require the channel datasets. For derived products we require the
    dataset named by the qualifier (HEM, IMR, ...). For anything else we require nothing
    specific and rely on the structural checks alone - being wrong in the permissive
    direction is better than rejecting a valid file we simply have not catalogued.
    """
    if product.level in ("L1B", "L1C"):
        if product.is_imager:
            return spec.REQUIRED_IMAGER_CHANNELS
        if product.is_sounder:
            return spec.SOUNDER_CHANNEL_DATASETS
    if product.qualifier in spec.PARAMETER_MNEMONICS:
        return (product.qualifier,)
    return ()


def _decode(value: object) -> str:
    """HDF5 attributes come back as bytes, numpy bytes, or arrays of them."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()
    if isinstance(value, str):
        return value.strip()
    if hasattr(value, "tolist"):
        collapsed = value.tolist()  # type: ignore[attr-defined]
        if isinstance(collapsed, list):
            return _decode(collapsed[0]) if collapsed else ""
        return _decode(collapsed)
    return str(value).strip()


def _parse_internal_timestamp(date_text: str, time_text: str) -> datetime | None:
    """Parse ``Acquisition_Date`` (DDMMMYYYY) and ``Acquisition_Time_in_GMT`` (hhmm)."""
    date_text = date_text.strip().upper()
    time_text = time_text.strip().zfill(4)
    if len(date_text) != 9 or len(time_text) != 4:
        return None
    month_token = date_text[2:5]
    if month_token not in spec.MONTH_TOKENS:
        return None
    try:
        return datetime(
            year=int(date_text[5:9]),
            month=spec.MONTH_TOKENS.index(month_token) + 1,
            day=int(date_text[0:2]),
            hour=int(time_text[0:2]),
            minute=int(time_text[2:4]),
            tzinfo=timezone.utc,
        )
    except ValueError:
        return None


def validate_file(
    path: Path,
    product: ProductId,
    *,
    min_bytes: int = 4096,
    check_contents: bool = True,
) -> ValidationResult:
    """Validate one product file. Never raises for a bad file - returns a result."""
    path = Path(path)

    if not path.is_file():
        return ValidationResult.failure("file does not exist")

    size = path.stat().st_size
    if size < min_bytes:
        return ValidationResult.failure(
            f"file is {size} bytes, below the {min_bytes} byte floor "
            "(truncated download, or an error page saved as .h5)"
        )

    try:
        with path.open("rb") as handle:
            head = handle.read(8)
    except OSError as exc:
        return ValidationResult.failure(f"cannot read file: {exc}")

    if head != HDF5_SIGNATURE:
        hint = ""
        if head[:1] in (b"<", b"{"):
            hint = " (looks like HTML or JSON - an expired login or an error response)"
        return ValidationResult.failure(f"not an HDF5 file{hint}")

    if not check_contents:
        return ValidationResult.success()

    try:
        import h5py
    except ImportError:
        return ValidationResult.success(
            warnings=("h5py is not installed; only the file signature was checked",)
        )

    warnings: list[str] = []
    try:
        with h5py.File(path, "r") as handle:
            datasets = tuple(sorted(handle.keys()))

            missing_attrs = [
                attr for attr in spec.REQUIRED_ROOT_ATTRS if attr not in handle.attrs
            ]
            if missing_attrs:
                return ValidationResult.failure(
                    f"missing root attributes: {', '.join(missing_attrs)}"
                )

            required = required_datasets_for(product)
            missing_datasets = [name for name in required if name not in handle]
            if missing_datasets:
                return ValidationResult.failure(
                    f"missing required datasets: {', '.join(missing_datasets)}"
                )

            level_in_file = _decode(handle.attrs.get("Processing_Level", ""))
            if level_in_file and level_in_file.upper() != product.level:
                warnings.append(
                    f"Processing_Level in file is {level_in_file!r}, "
                    f"filename says {product.level}"
                )

            sensor_in_file = _decode(handle.attrs.get("Sensor_Id", ""))
            if sensor_in_file and sensor_in_file.upper() != product.sensor:
                warnings.append(
                    f"Sensor_Id in file is {sensor_in_file!r}, "
                    f"filename says {product.sensor}"
                )

            internal = _parse_internal_timestamp(
                _decode(handle.attrs.get("Acquisition_Date", "")),
                _decode(handle.attrs.get("Acquisition_Time_in_GMT", "")),
            )
            if internal is None:
                warnings.append("could not parse the acquisition time inside the file")
            elif internal != product.timestamp:
                # Fatal, not a warning. A time mismatch mislabels every downstream
                # sequence built from this frame.
                return ValidationResult.failure(
                    f"acquisition time inside the file is {internal:%Y-%m-%d %H:%M}Z "
                    f"but the filename says {product.timestamp:%Y-%m-%d %H:%M}Z"
                )

            for name in required:
                dataset = handle[name]
                shape = getattr(dataset, "shape", None)
                if not shape or any(dim == 0 for dim in shape):
                    return ValidationResult.failure(
                        f"dataset {name} is empty (shape {shape})"
                    )

    except OSError as exc:
        return ValidationResult.failure(f"HDF5 could not open the file: {exc}")
    except Exception as exc:  # noqa: BLE001 - a bad file may fail in many ways
        return ValidationResult.failure(f"unexpected error reading HDF5: {exc}")

    return ValidationResult.success(warnings=tuple(warnings), datasets=datasets)
