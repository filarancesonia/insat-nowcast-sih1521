"""The orchestrator: turns a time range into files on disk and rows in the catalog.

One acquisition of one frame goes through these steps, in this order:

    already in catalog?  -> skip
    stage a temp file    -> provider.fetch (with retry)
    validate the bytes   -> quarantine on failure, never store a bad file
    commit atomically    -> rename into the raw store
    record in catalog    -> present / missing / failed / quarantined

The ordering is the point. Validation happens *before* the file enters the store, so the
raw store only ever contains files that passed. Downstream modules can therefore treat the
presence of a file as a guarantee, instead of re-checking it themselves.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .catalog import Catalog, FrameStatus
from .config import Config, ProductSpec, utc_now
from .naming import ProductId
from .providers import (
    PermanentProviderError,
    ProductNotAvailable,
    Provider,
    ProviderError,
    build_provider,
)
from .retry import RetryExhausted, call_with_retry
from .schedule import Gap, expected_products, find_gaps
from .storage import RawStore, StorageError
from .validate import validate_file

logger = logging.getLogger(__name__)


@dataclass
class IngestReport:
    """What one ingestion run did. Printed by the CLI and stored in the runs table."""

    mode: str
    provider: str
    requested: int = 0
    acquired: int = 0
    already_present: int = 0
    unavailable: int = 0
    failed: int = 0
    quarantined: int = 0
    bytes_acquired: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    started_at: datetime = field(default_factory=utc_now)
    ended_at: datetime | None = None

    @property
    def duration_seconds(self) -> float:
        end = self.ended_at or utc_now()
        return (end - self.started_at).total_seconds()

    @property
    def ok(self) -> bool:
        """A run is ok when nothing failed hard and nothing was quarantined.

        Unavailable slots are not failures - archives have real gaps.
        """
        return self.failed == 0 and self.quarantined == 0

    def summary(self) -> str:
        parts = [
            f"mode={self.mode}",
            f"provider={self.provider}",
            f"requested={self.requested}",
            f"acquired={self.acquired}",
            f"already_present={self.already_present}",
            f"unavailable={self.unavailable}",
            f"failed={self.failed}",
            f"quarantined={self.quarantined}",
            f"MB={self.bytes_acquired / 1e6:.1f}",
            f"seconds={self.duration_seconds:.1f}",
        ]
        return "  ".join(parts)


class Ingestor:
    """Coordinates provider, raw store, validator and catalog."""

    def __init__(
        self,
        config: Config,
        *,
        provider: Provider | None = None,
        catalog: Catalog | None = None,
        store: RawStore | None = None,
    ) -> None:
        self.config = config
        config.ensure_directories()
        self.store = store or RawStore(config.raw_store)
        self.catalog = catalog or Catalog(config.catalog_path)
        self._provider = provider
        self._owns_provider = provider is None

    @property
    def provider(self) -> Provider:
        if self._provider is None:
            self._provider = build_provider(self.config)
        return self._provider

    def close(self) -> None:
        if self._provider is not None and self._owns_provider:
            self._provider.close()
        self.catalog.close()

    def __enter__(self) -> "Ingestor":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- single frame ------------------------------------------------------------------

    def acquire_one(
        self, product: ProductId, report: IngestReport, *, overwrite_mismatch: bool = False
    ) -> bool:
        """Acquire one frame. Returns True when a new file was stored.

        Never raises for an expected condition - every outcome is recorded in the catalog
        and counted in the report, so a long backfill is not derailed by one bad frame.
        """
        report.requested += 1

        if self.catalog.has(product) and self.store.contains(product):
            report.already_present += 1
            logger.debug("%s already present", product.filename)
            return False

        final_path, temp_path = self.store.open_staging(product)

        try:
            fetched = call_with_retry(
                lambda: self.provider.fetch(product, temp_path),
                self.config.retry,
                description=f"fetch {product.filename}",
                retry_on=(ProviderError, OSError),
                give_up_on=(PermanentProviderError,),
            )
        except ProductNotAvailable as exc:
            temp_path.unlink(missing_ok=True)
            report.unavailable += 1
            self.catalog.mark_missing(product)
            logger.debug("%s unavailable: %s", product.filename, exc)
            return False
        except PermanentProviderError as exc:
            temp_path.unlink(missing_ok=True)
            report.failed += 1
            report.errors.append(f"{product.filename}: {exc}")
            self.catalog.mark_failed(product, str(exc), source=self.provider.name)
            logger.error("%s permanently failed: %s", product.filename, exc)
            return False
        except RetryExhausted as exc:
            temp_path.unlink(missing_ok=True)
            report.failed += 1
            report.errors.append(f"{product.filename}: {exc}")
            self.catalog.mark_failed(product, str(exc), source=self.provider.name)
            return False
        except Exception as exc:  # noqa: BLE001 - one bad frame must not kill the run
            temp_path.unlink(missing_ok=True)
            report.failed += 1
            report.errors.append(f"{product.filename}: unexpected error: {exc}")
            self.catalog.mark_failed(product, f"unexpected error: {exc}")
            logger.exception("unexpected error fetching %s", product.filename)
            return False

        result = validate_file(
            temp_path,
            product,
            min_bytes=self.config.min_file_bytes,
            check_contents=self.config.validate_contents,
        )
        if not result.ok:
            temp_path.unlink(missing_ok=True)
            report.quarantined += 1
            report.errors.append(f"{product.filename}: invalid - {result.reason}")
            self.catalog.mark_quarantined(product, result.reason)
            logger.error("%s failed validation: %s", product.filename, result.reason)
            return False

        for warning in result.warnings:
            message = f"{product.filename}: {warning}"
            report.warnings.append(message)
            logger.warning(message)

        try:
            stored = self.store.commit(
                product,
                temp_path,
                size_bytes=fetched.size_bytes,
                sha256=fetched.sha256,
                overwrite_mismatch=overwrite_mismatch,
            )
        except StorageError as exc:
            temp_path.unlink(missing_ok=True)
            report.failed += 1
            report.errors.append(f"{product.filename}: {exc}")
            self.catalog.mark_failed(product, str(exc))
            return False

        duplicate = self.catalog.find_by_sha256(stored.sha256)
        if duplicate is not None and duplicate.product != product:
            message = (
                f"{product.filename} has the same checksum as "
                f"{duplicate.product.filename} - the archive may have served the wrong "
                "slot; check before training on it"
            )
            report.warnings.append(message)
            logger.warning(message)

        self.catalog.mark_present(
            product,
            relative_path=product.relative_path(),
            size_bytes=stored.size_bytes,
            sha256=stored.sha256,
            validation="ok" if not result.warnings else "; ".join(result.warnings)[:500],
            source=fetched.source,
        )

        if stored.already_present:
            report.already_present += 1
            return False

        report.acquired += 1
        report.bytes_acquired += stored.size_bytes
        logger.info(
            "stored %s (%.1f MB)", product.filename, stored.size_bytes / 1e6
        )
        return True

    # -- batches -----------------------------------------------------------------------

    def acquire_many(
        self,
        products: Iterable[ProductId],
        *,
        mode: str = "batch",
        overwrite_mismatch: bool = False,
        stop_after_failures: int | None = None,
    ) -> IngestReport:
        """Acquire a sequence of frames, recording the run in the catalog.

        ``stop_after_failures`` aborts early when the archive is clearly not answering,
        rather than grinding through a thousand doomed requests.
        """
        report = IngestReport(mode=mode, provider=self.config.provider)
        run_id = self.catalog.start_run(mode, self.config.provider)

        try:
            for product in products:
                self.acquire_one(
                    product, report, overwrite_mismatch=overwrite_mismatch
                )
                if (
                    stop_after_failures is not None
                    and report.failed >= stop_after_failures
                ):
                    message = (
                        f"stopping early after {report.failed} failures - "
                        "check credentials, connectivity and the URL template"
                    )
                    report.errors.append(message)
                    logger.error(message)
                    break
        finally:
            report.ended_at = utc_now()
            self.catalog.finish_run(
                run_id,
                requested=report.requested,
                acquired=report.acquired,
                skipped=report.already_present + report.unavailable,
                failed=report.failed + report.quarantined,
                notes="; ".join(report.errors[:20]),
            )
        return report

    def backfill(
        self,
        start: datetime,
        end: datetime,
        *,
        products: Sequence[ProductSpec] | None = None,
        overwrite_mismatch: bool = False,
        stop_after_failures: int | None = None,
    ) -> IngestReport:
        """Acquire every expected frame in a time range, for the configured streams."""
        start, end = _normalise_range(start, end, self.config.max_backfill_days)
        streams = tuple(products) if products is not None else self.config.enabled_products
        if not streams:
            raise ValueError("no enabled product streams to back-fill")

        logger.info(
            "backfill %s to %s over %d stream(s)",
            start.strftime("%Y-%m-%d %H:%M"),
            end.strftime("%Y-%m-%d %H:%M"),
            len(streams),
        )

        def planned() -> Iterable[ProductId]:
            for stream in streams:
                yield from expected_products(stream, start, end)

        return self.acquire_many(
            planned(),
            mode="backfill",
            overwrite_mismatch=overwrite_mismatch,
            stop_after_failures=stop_after_failures,
        )

    def latest(
        self,
        *,
        lookback_hours: float = 6.0,
        products: Sequence[ProductSpec] | None = None,
        now: datetime | None = None,
    ) -> IngestReport:
        """Acquire recent frames - the operational mode M13 will call on a schedule."""
        moment = (now or utc_now()).astimezone(timezone.utc)
        start = moment - timedelta(hours=lookback_hours)
        streams = tuple(products) if products is not None else self.config.enabled_products

        def planned() -> Iterable[ProductId]:
            for stream in streams:
                yield from expected_products(stream, start, moment)

        return self.acquire_many(planned(), mode="latest")

    def discover(self, *, overwrite_mismatch: bool = False) -> IngestReport:
        """Ingest whatever the provider already has, without a planned time range.

        Only meaningful for the local provider: point it at a manual download folder and
        take everything recognisable in it.
        """
        provider = self.provider
        discovered = getattr(provider, "discover", None)
        if discovered is None:
            raise ValueError(
                f"provider {provider.name!r} cannot discover products; "
                "use backfill with an explicit time range"
            )
        return self.acquire_many(
            discovered(), mode="discover", overwrite_mismatch=overwrite_mismatch
        )

    # -- reporting ---------------------------------------------------------------------

    def gaps(
        self,
        start: datetime,
        end: datetime,
        *,
        products: Sequence[ProductSpec] | None = None,
    ) -> dict[str, list[Gap]]:
        """Missing slots per stream, grouped into contiguous gaps."""
        start, end = _normalise_range(start, end, self.config.max_backfill_days)
        streams = tuple(products) if products is not None else self.config.enabled_products
        result: dict[str, list[Gap]] = {}
        for stream in streams:
            present = [
                record.product.timestamp
                for record in self.catalog.query(
                    product_key=stream.key,
                    status=FrameStatus.PRESENT,
                    start=start,
                    end=end,
                )
            ]
            result[stream.key] = find_gaps(stream, present, start, end)
        return result

    def verify(self, *, deep: bool = False) -> tuple[int, list[str]]:
        """Cross-check the catalog against the raw store.

        Returns ``(checked, problems)``. With ``deep`` it re-hashes every file, which
        detects bit rot and accidental edits but takes time proportional to the archive.
        """
        problems: list[str] = []
        checked = 0

        for record in self.catalog.query(status=FrameStatus.PRESENT):
            checked += 1
            path = self.store.path_for(record.product)
            if not path.is_file():
                problems.append(f"{record.product.filename}: in catalog but not on disk")
                continue
            size = path.stat().st_size
            if record.size_bytes is not None and size != record.size_bytes:
                problems.append(
                    f"{record.product.filename}: size {size} != catalog "
                    f"{record.size_bytes}"
                )
                continue
            if deep and record.sha256:
                from .storage import sha256_of

                actual = sha256_of(path)
                if actual != record.sha256:
                    problems.append(
                        f"{record.product.filename}: checksum mismatch - file changed "
                        "since ingestion"
                    )

        catalogued = {
            record.product for record in self.catalog.query(status=FrameStatus.PRESENT)
        }
        for product, path in self.store.iter_products():
            if product not in catalogued:
                problems.append(
                    f"{path.name}: on disk but not in the catalog (run 'reindex')"
                )

        return checked, problems

    def reindex(self) -> int:
        """Rebuild catalog rows from the raw store. Returns the number indexed.

        The recovery path for a deleted or corrupted catalog: the files are the truth,
        the catalog is a derived index.
        """
        indexed = 0
        for product, path in self.store.iter_products():
            result = validate_file(
                path,
                product,
                min_bytes=self.config.min_file_bytes,
                check_contents=self.config.validate_contents,
            )
            if not result.ok:
                self.catalog.mark_quarantined(product, result.reason)
                logger.warning("%s: %s", path.name, result.reason)
                continue
            from .storage import sha256_of

            self.catalog.mark_present(
                product,
                relative_path=product.relative_path(),
                size_bytes=path.stat().st_size,
                sha256=sha256_of(path),
                source="reindex",
            )
            indexed += 1
        return indexed


def _normalise_range(
    start: datetime, end: datetime, max_days: int
) -> tuple[datetime, datetime]:
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("start and end must be timezone-aware")
    start = start.astimezone(timezone.utc)
    end = end.astimezone(timezone.utc)
    if end < start:
        raise ValueError("end must not be before start")
    span_days = (end - start).total_seconds() / 86400
    if span_days > max_days:
        raise ValueError(
            f"requested range spans {span_days:.0f} days, above the "
            f"max_backfill_days guard of {max_days}. Raise it in the config if this is "
            "genuinely intended."
        )
    return start, end
