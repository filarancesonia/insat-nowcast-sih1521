"""End-to-end tests for the orchestrator, the local provider and retry.

These run the real pipeline - provider, staging, validation, checksum, atomic commit,
catalog - against synthetic frames, so the whole of M1 is exercised without MOSDAC access.
"""

from __future__ import annotations

import random
from datetime import timedelta
from pathlib import Path

import pytest

from insat_nowcast.ingest.catalog import FrameStatus
from insat_nowcast.ingest.config import RetryConfig
from insat_nowcast.ingest.ingest import Ingestor
from insat_nowcast.ingest.providers import LocalProvider
from insat_nowcast.ingest.providers.base import (
    Fetched,
    PermanentProviderError,
    ProductNotAvailable,
    Provider,
    ProviderError,
)
from insat_nowcast.ingest.retry import RetryExhausted, call_with_retry, delays_for

pytest.importorskip("h5py")


# ------------------------------------------------------------------ local provider

def test_local_provider_indexes_recognisable_files(incoming_dir, make_product, write_frame):
    for i in range(3):
        product = make_product(i)
        write_frame(incoming_dir / product.filename, product)
    (incoming_dir / "readme.txt").write_text("not a product")
    (incoming_dir / "stray.h5").write_bytes(b"junk")

    provider = LocalProvider(incoming_dir)
    assert len(provider.index) == 3
    assert provider.available(make_product(0))
    assert not provider.available(make_product(9))


def test_local_provider_searches_subdirectories(incoming_dir, make_product, write_frame):
    product = make_product(0)
    write_frame(incoming_dir / "2023" / "july" / product.filename, product)

    assert LocalProvider(incoming_dir).available(product)


def test_local_provider_prefers_the_larger_duplicate(incoming_dir, make_product, write_frame):
    product = make_product(0)
    good = write_frame(incoming_dir / "full" / product.filename, product)
    truncated = incoming_dir / "partial" / product.filename
    truncated.parent.mkdir(parents=True)
    truncated.write_bytes(good.read_bytes()[:500])

    provider = LocalProvider(incoming_dir)
    assert provider.index[product] == good


def test_local_provider_raises_for_a_missing_product(incoming_dir, make_product, tmp_path):
    provider = LocalProvider(incoming_dir)
    with pytest.raises(ProductNotAvailable):
        provider.fetch(make_product(0), tmp_path / "staged.h5")


def test_local_provider_consume_deletes_the_source(
    incoming_dir, make_product, write_frame, tmp_path
):
    product = make_product(0)
    source = write_frame(incoming_dir / product.filename, product)

    provider = LocalProvider(incoming_dir, consume=True)
    provider.fetch(product, tmp_path / "staged.h5")

    assert not source.exists()


# ------------------------------------------------------------------ ingestion

def test_discover_ingests_everything_in_the_folder(config, make_product, write_frame):
    for i in range(4):
        product = make_product(i)
        write_frame(config.local_source_dir / product.filename, product)

    with Ingestor(config) as ingestor:
        report = ingestor.discover()
        assert report.acquired == 4
        assert report.ok
        assert all(ingestor.catalog.has(make_product(i)) for i in range(4))
        assert all(ingestor.store.contains(make_product(i)) for i in range(4))


def test_backfill_requests_the_expected_slots(config, make_product, write_frame):
    for i in range(3):
        product = make_product(i)
        write_frame(config.local_source_dir / product.filename, product)

    start = make_product(0).timestamp
    end = make_product(4).timestamp

    with Ingestor(config) as ingestor:
        report = ingestor.backfill(start, end)

    # Five slots expected over the range, three available.
    assert report.requested == 5
    assert report.acquired == 3
    assert report.unavailable == 2
    assert report.ok  # unavailable is not a failure


def test_rerunning_a_backfill_is_idempotent(config, make_product, write_frame):
    for i in range(3):
        product = make_product(i)
        write_frame(config.local_source_dir / product.filename, product)

    start, end = make_product(0).timestamp, make_product(2).timestamp

    with Ingestor(config) as ingestor:
        first = ingestor.backfill(start, end)
        second = ingestor.backfill(start, end)

    assert first.acquired == 3
    assert second.acquired == 0
    assert second.already_present == 3


def test_an_invalid_frame_is_quarantined_and_never_stored(
    config, make_product, write_frame
):
    good = make_product(0)
    bad = make_product(1)
    write_frame(config.local_source_dir / good.filename, good)
    write_frame(config.local_source_dir / bad.filename, bad, omit_dataset="IMG_TIR1")

    with Ingestor(config) as ingestor:
        report = ingestor.discover()

        assert report.acquired == 1
        assert report.quarantined == 1
        assert not report.ok

        # The crucial property: the bad file never entered the raw store.
        assert ingestor.store.contains(good)
        assert not ingestor.store.contains(bad)
        assert ingestor.catalog.get(bad).status is FrameStatus.QUARANTINED
        assert list(ingestor.store.root.rglob("*.part")) == []


def test_a_time_mismatched_frame_is_quarantined(config, make_product, write_frame):
    product = make_product(0)
    write_frame(config.local_source_dir / product.filename, product, corrupt_time=True)

    with Ingestor(config) as ingestor:
        report = ingestor.discover()
        assert report.quarantined == 1
        assert not ingestor.store.contains(product)


def test_gaps_are_reported_after_ingestion(config, make_product, write_frame):
    for i in (0, 1, 4, 5):
        product = make_product(i)
        write_frame(config.local_source_dir / product.filename, product)

    start, end = make_product(0).timestamp, make_product(5).timestamp

    with Ingestor(config) as ingestor:
        ingestor.backfill(start, end)
        gaps = ingestor.gaps(start, end)

    stream_gaps = gaps["3DIMG_L1B_STD"]
    assert len(stream_gaps) == 1
    assert stream_gaps[0].slot_count == 2


def test_verify_detects_a_file_deleted_behind_our_back(
    config, make_product, write_frame
):
    product = make_product(0)
    write_frame(config.local_source_dir / product.filename, product)

    with Ingestor(config) as ingestor:
        ingestor.discover()
        ingestor.store.path_for(product).unlink()
        checked, problems = ingestor.verify()

    assert checked == 1
    assert any("not on disk" in p for p in problems)


def test_verify_deep_detects_a_modified_file(config, make_product, write_frame):
    product = make_product(0)
    write_frame(config.local_source_dir / product.filename, product)

    with Ingestor(config) as ingestor:
        ingestor.discover()
        path = ingestor.store.path_for(product)
        data = bytearray(path.read_bytes())
        data[-1] ^= 0xFF          # flip a bit, keeping the size identical
        path.write_bytes(bytes(data))

        _, shallow = ingestor.verify(deep=False)
        _, deep = ingestor.verify(deep=True)

    assert not shallow            # same size, so a shallow check cannot see it
    assert any("checksum mismatch" in p for p in deep)


def test_reindex_rebuilds_the_catalog_from_disk(config, make_product, write_frame):
    for i in range(3):
        product = make_product(i)
        write_frame(config.local_source_dir / product.filename, product)

    with Ingestor(config) as ingestor:
        ingestor.discover()
        ingestor.catalog.clear()
        assert not ingestor.catalog.has(make_product(0))

        indexed = ingestor.reindex()

    assert indexed == 3


def test_backfill_range_guard(config, make_product):
    start = make_product(0).timestamp
    with Ingestor(config) as ingestor:
        with pytest.raises(ValueError, match="max_backfill_days"):
            ingestor.backfill(start, start + timedelta(days=500))


def test_run_history_is_recorded(config, make_product, write_frame):
    product = make_product(0)
    write_frame(config.local_source_dir / product.filename, product)

    with Ingestor(config) as ingestor:
        ingestor.discover()
        runs = ingestor.catalog.recent_runs()

    assert runs[0]["mode"] == "discover"
    assert runs[0]["acquired"] == 1


# ------------------------------------------------------------------ failure handling

class _FlakyProvider(Provider):
    """Fails a set number of times, then succeeds by copying a prepared file."""

    name = "flaky"

    def __init__(self, source: Path, failures: int) -> None:
        self.source = source
        self.remaining = failures
        self.calls = 0

    def fetch(self, product, destination):
        self.calls += 1
        if self.remaining > 0:
            self.remaining -= 1
            raise ProviderError("transient network wobble")
        import shutil

        from insat_nowcast.ingest.storage import sha256_of

        shutil.copy2(self.source, destination)
        return Fetched(
            product=product,
            path=destination,
            size_bytes=destination.stat().st_size,
            sha256=sha256_of(destination),
            source=self.name,
        )


class _ForbiddenProvider(Provider):
    name = "forbidden"

    def __init__(self) -> None:
        self.calls = 0

    def fetch(self, product, destination):
        self.calls += 1
        raise PermanentProviderError("HTTP 403 - check credentials")


def test_transient_failures_are_retried(config, make_product, write_frame, tmp_path):
    product = make_product(0)
    source = write_frame(tmp_path / product.filename, product)

    from dataclasses import replace

    config = replace(
        config, retry=RetryConfig(max_attempts=4, initial_delay_seconds=0, jitter=0)
    )

    provider = _FlakyProvider(source, failures=2)
    with Ingestor(config, provider=provider) as ingestor:
        report = ingestor.acquire_many([product])

    assert provider.calls == 3
    assert report.acquired == 1


def test_permanent_failures_are_not_retried(config, make_product):
    from dataclasses import replace

    config = replace(
        config, retry=RetryConfig(max_attempts=5, initial_delay_seconds=0, jitter=0)
    )
    provider = _ForbiddenProvider()

    with Ingestor(config, provider=provider) as ingestor:
        report = ingestor.acquire_many([make_product(0)])

    assert provider.calls == 1          # not 5 - retrying an auth failure is harmful
    assert report.failed == 1
    assert not report.ok


def test_one_bad_frame_does_not_abort_the_run(config, make_product, write_frame, tmp_path):
    from dataclasses import replace

    config = replace(
        config, retry=RetryConfig(max_attempts=1, initial_delay_seconds=0, jitter=0)
    )

    good = make_product(0)
    source = write_frame(tmp_path / good.filename, good)

    class _SometimesBroken(Provider):
        name = "mixed"

        def fetch(self, product, destination):
            if product.timestamp.minute == 30:
                raise ProviderError("boom")
            import shutil

            from insat_nowcast.ingest.storage import sha256_of

            shutil.copy2(source, destination)
            return Fetched(
                product=product,
                path=destination,
                size_bytes=destination.stat().st_size,
                sha256=sha256_of(destination),
                source=self.name,
            )

    with Ingestor(config, provider=_SometimesBroken()) as ingestor:
        report = ingestor.acquire_many([make_product(0), make_product(1)])

    assert report.requested == 2
    assert report.failed == 1


def test_stop_after_failures_aborts_early(config, make_product):
    from dataclasses import replace

    config = replace(
        config, retry=RetryConfig(max_attempts=1, initial_delay_seconds=0, jitter=0)
    )
    provider = _ForbiddenProvider()

    with Ingestor(config, provider=provider) as ingestor:
        report = ingestor.acquire_many(
            [make_product(i) for i in range(10)], stop_after_failures=3
        )

    assert report.failed == 3
    assert report.requested == 3


# ------------------------------------------------------------------ retry unit

def test_backoff_grows_and_is_capped():
    config = RetryConfig(
        max_attempts=5, initial_delay_seconds=1, backoff_factor=3,
        max_delay_seconds=10, jitter=0,
    )
    assert delays_for(config) == [1, 3, 9, 10]


def test_jitter_varies_the_delays():
    config = RetryConfig(
        max_attempts=4, initial_delay_seconds=10, backoff_factor=1,
        max_delay_seconds=100, jitter=0.5,
    )
    delays = delays_for(config, rng=random.Random(0))
    assert all(5 <= d <= 15 for d in delays)
    assert len(set(delays)) > 1


def test_call_with_retry_returns_on_eventual_success():
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ProviderError("nope")
        return "done"

    result = call_with_retry(
        flaky,
        RetryConfig(max_attempts=5, initial_delay_seconds=0, jitter=0),
        sleep=lambda _: None,
    )
    assert result == "done"
    assert calls["n"] == 3


def test_call_with_retry_raises_retry_exhausted():
    with pytest.raises(RetryExhausted) as info:
        call_with_retry(
            lambda: (_ for _ in ()).throw(ProviderError("always")),
            RetryConfig(max_attempts=3, initial_delay_seconds=0, jitter=0),
            sleep=lambda _: None,
        )
    assert info.value.attempts == 3
