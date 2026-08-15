"""Tests for the raw store and the catalog.

The properties under test are the ones that protect a training set: atomic writes,
checksum verification, refusing to silently replace a differing file, and a catalog that
accumulates history rather than overwriting it.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from insat_nowcast.ingest.catalog import Catalog, FrameStatus
from insat_nowcast.ingest.storage import RawStore, StorageError, sha256_of


# ------------------------------------------------------------------ storage

def test_stores_a_file_at_its_partitioned_path(tmp_path, make_product):
    store = RawStore(tmp_path / "raw")
    product = make_product(0)
    source = tmp_path / product.filename
    source.write_bytes(b"synthetic payload")

    stored = store.put_file(product, source)

    assert stored.path.is_file()
    assert stored.path.relative_to(store.root).as_posix() == product.relative_path()
    assert stored.sha256 == sha256_of(source)
    assert not stored.already_present


def test_copy_leaves_the_source_in_place(tmp_path, make_product):
    store = RawStore(tmp_path / "raw")
    product = make_product(0)
    source = tmp_path / product.filename
    source.write_bytes(b"payload")

    store.put_file(product, source, move=False)
    assert source.is_file()


def test_move_removes_the_source(tmp_path, make_product):
    store = RawStore(tmp_path / "raw")
    product = make_product(0)
    source = tmp_path / product.filename
    source.write_bytes(b"payload")

    store.put_file(product, source, move=True)
    assert not source.exists()


def test_reingesting_identical_bytes_is_a_no_op(tmp_path, make_product):
    store = RawStore(tmp_path / "raw")
    product = make_product(0)
    source = tmp_path / product.filename
    source.write_bytes(b"payload")

    store.put_file(product, source)
    again = store.put_file(product, source)

    assert again.already_present
    # A backfill can be re-run safely.


def test_differing_bytes_are_refused_by_default(tmp_path, make_product):
    store = RawStore(tmp_path / "raw")
    product = make_product(0)
    source = tmp_path / product.filename

    source.write_bytes(b"original")
    store.put_file(product, source)

    source.write_bytes(b"different content entirely")
    with pytest.raises(StorageError, match="different checksum"):
        store.put_file(product, source)

    # The original must survive a refused overwrite.
    assert store.path_for(product).read_bytes() == b"original"


def test_differing_bytes_can_be_replaced_explicitly(tmp_path, make_product):
    store = RawStore(tmp_path / "raw")
    product = make_product(0)
    source = tmp_path / product.filename

    source.write_bytes(b"original")
    store.put_file(product, source)
    source.write_bytes(b"reprocessed product")

    stored = store.put_file(product, source, overwrite_mismatch=True)
    assert stored.replaced_mismatch
    assert store.path_for(product).read_bytes() == b"reprocessed product"


def test_no_partial_file_is_left_when_the_copy_fails(tmp_path, make_product):
    store = RawStore(tmp_path / "raw")
    product = make_product(0)

    with pytest.raises(StorageError):
        store.put_file(product, tmp_path / "does_not_exist.h5")

    assert not store.contains(product)
    assert list(store.root.rglob("*.part")) == []


def test_iter_products_skips_unrecognised_files(tmp_path, make_product):
    store = RawStore(tmp_path / "raw")
    product = make_product(0)
    source = tmp_path / product.filename
    source.write_bytes(b"payload")
    store.put_file(product, source)

    (store.root / "stray_notes.h5").write_bytes(b"junk")

    found = [p for p, _ in store.iter_products()]
    assert found == [product]


def test_clean_staging_removes_leftover_part_files(tmp_path, make_product):
    store = RawStore(tmp_path / "raw")
    product = make_product(0)
    final, temp = store.open_staging(product)
    temp.write_bytes(b"interrupted download")

    assert store.clean_staging() == 1
    assert not temp.exists()


# ------------------------------------------------------------------ catalog

def test_marks_and_reads_back_a_present_frame(tmp_path, make_product):
    product = make_product(0)
    with Catalog(tmp_path / "cat.sqlite") as catalog:
        catalog.mark_present(
            product,
            relative_path=product.relative_path(),
            size_bytes=1234,
            sha256="a" * 64,
            source="local",
        )
        record = catalog.get(product)

    assert record is not None
    assert record.status is FrameStatus.PRESENT
    assert record.is_usable
    assert record.size_bytes == 1234
    assert record.product == product


def test_has_is_false_for_a_failed_frame(tmp_path, make_product):
    product = make_product(0)
    with Catalog(tmp_path / "cat.sqlite") as catalog:
        catalog.mark_failed(product, "connection reset")
        assert not catalog.has(product)
        record = catalog.get(product)
        assert record.status is FrameStatus.FAILED
        assert record.attempts == 1


def test_attempts_accumulate_across_retries(tmp_path, make_product):
    product = make_product(0)
    with Catalog(tmp_path / "cat.sqlite") as catalog:
        catalog.mark_failed(product, "timeout")
        catalog.mark_failed(product, "timeout")
        catalog.mark_failed(product, "reset by peer")
        record = catalog.get(product)

    assert record.attempts == 3
    assert record.last_error == "reset by peer"


def test_mark_missing_does_not_clobber_a_present_frame(tmp_path, make_product):
    product = make_product(0)
    with Catalog(tmp_path / "cat.sqlite") as catalog:
        catalog.mark_present(
            product, relative_path="x", size_bytes=10, sha256="b" * 64
        )
        catalog.mark_missing(product)
        assert catalog.has(product)


def test_query_filters_by_status_and_time(tmp_path, make_product):
    with Catalog(tmp_path / "cat.sqlite") as catalog:
        for i in range(5):
            product = make_product(i)
            if i % 2:
                catalog.mark_failed(product, "nope")
            else:
                catalog.mark_present(
                    product,
                    relative_path=product.relative_path(),
                    size_bytes=100,
                    sha256=f"{i:064d}",
                )

        present = catalog.query(status=FrameStatus.PRESENT)
        assert len(present) == 3

        window = catalog.query(
            status=FrameStatus.PRESENT,
            start=make_product(2).timestamp,
            end=make_product(4).timestamp,
        )
        assert len(window) == 2


def test_coverage_reports_completeness(tmp_path, make_product):
    with Catalog(tmp_path / "cat.sqlite") as catalog:
        for i in range(4):
            product = make_product(i)
            if i < 3:
                catalog.mark_present(
                    product,
                    relative_path=product.relative_path(),
                    size_bytes=1000,
                    sha256=f"{i:064d}",
                )
            else:
                catalog.mark_missing(product)

        coverage = catalog.coverage("3DIMG_L1B_STD")

    assert coverage["expected"] == 4
    assert coverage["present"] == 3
    assert coverage["missing"] == 1
    assert coverage["completeness"] == pytest.approx(0.75)
    assert coverage["bytes"] == 3000


def test_duplicate_checksum_is_detectable(tmp_path, make_product):
    # Two different slots with identical bytes means the archive served the wrong
    # frame. The catalog must make that findable.
    with Catalog(tmp_path / "cat.sqlite") as catalog:
        first = make_product(0)
        catalog.mark_present(
            first, relative_path=first.relative_path(), size_bytes=10, sha256="c" * 64
        )
        found = catalog.find_by_sha256("c" * 64)

    assert found is not None
    assert found.product == first


def test_runs_are_recorded(tmp_path):
    with Catalog(tmp_path / "cat.sqlite") as catalog:
        run_id = catalog.start_run("backfill", "local")
        catalog.finish_run(run_id, requested=10, acquired=8, skipped=1, failed=1)
        runs = catalog.recent_runs()

    assert len(runs) == 1
    assert runs[0]["acquired"] == 8
    assert runs[0]["ended_at"] is not None


def test_catalog_survives_reopening(tmp_path, make_product):
    path = tmp_path / "cat.sqlite"
    product = make_product(0)

    with Catalog(path) as catalog:
        catalog.mark_present(
            product, relative_path="x", size_bytes=5, sha256="d" * 64
        )

    with Catalog(path) as reopened:
        assert reopened.has(product)
