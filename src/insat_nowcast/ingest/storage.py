"""The raw store: where downloaded products live on disk.

Two properties matter and both are about not corrupting a training set:

1. **Atomic writes.** A download is written to a temporary file and only renamed into
   place once it is complete and verified. A half-written file must never appear in the
   store, because a later training run would happily read it and produce silent garbage.
2. **Content addressing by checksum.** Every stored file's SHA-256 is recorded, so we can
   detect bit rot, detect that a re-download differs from what we already had, and prove
   later that the model was trained on exactly these bytes.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Iterator

from .naming import ProductId

_CHUNK = 1024 * 1024  # 1 MiB


class StorageError(RuntimeError):
    """Raised when a file cannot be stored safely."""


@dataclass(frozen=True, slots=True)
class StoredFile:
    """The result of putting a product into the raw store."""

    product: ProductId
    path: Path
    size_bytes: int
    sha256: str
    #: True when an identical file (same checksum) was already present.
    already_present: bool = False
    #: True when a *different* file was already present at this path.
    replaced_mismatch: bool = False


def sha256_of(path: Path) -> str:
    """SHA-256 of a file, streamed so a 100 MB product does not sit in memory."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_of_stream(stream: IO[bytes], destination: Path) -> tuple[int, str]:
    """Copy ``stream`` into ``destination`` while hashing it in one pass.

    Returns ``(size_bytes, sha256)``. Hashing during the copy avoids reading a large
    product twice.
    """
    digest = hashlib.sha256()
    size = 0
    with destination.open("wb") as handle:
        while True:
            chunk = stream.read(_CHUNK)
            if not chunk:
                break
            handle.write(chunk)
            digest.update(chunk)
            size += len(chunk)
        handle.flush()
        os.fsync(handle.fileno())
    return size, digest.hexdigest()


class RawStore:
    """A directory of INSAT products laid out by product identity and date."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).expanduser().resolve()

    # -- layout ------------------------------------------------------------------------

    def path_for(self, product: ProductId) -> Path:
        return self.root / product.relative_path()

    def contains(self, product: ProductId) -> bool:
        return self.path_for(product).is_file()

    def iter_products(self) -> Iterator[tuple[ProductId, Path]]:
        """Walk the store and yield every recognisable product.

        Used by ``verify`` and by ``reindex`` to rebuild the catalog from disk.
        """
        if not self.root.is_dir():
            return
        for path in sorted(self.root.rglob("*.h5")):
            product = ProductId.try_parse(path.name)
            if product is not None:
                yield product, path

    # -- writing -----------------------------------------------------------------------

    def open_staging(self, product: ProductId) -> tuple[Path, Path]:
        """Create the destination directory and return ``(final_path, temp_path)``.

        The temp file is created in the same directory as the final path so that the
        rename is atomic (a rename across filesystems is not).
        """
        final_path = self.path_for(product)
        final_path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(
            prefix=f".{product.filename}.", suffix=".part", dir=final_path.parent
        )
        os.close(handle)
        return final_path, Path(temp_name)

    def commit(
        self,
        product: ProductId,
        temp_path: Path,
        *,
        size_bytes: int,
        sha256: str,
        overwrite_mismatch: bool = False,
    ) -> StoredFile:
        """Move a staged file into its final location.

        If a file is already there:

        * identical checksum -> the staged copy is discarded and ``already_present`` is
          set. Re-ingesting the same frame is a no-op, so a backfill can be re-run
          safely.
        * different checksum -> refuse unless ``overwrite_mismatch``. A changed file is
          either a reprocessed product or a corrupted one, and silently replacing it
          would make an earlier training run unreproducible.
        """
        final_path = self.path_for(product)

        if final_path.is_file():
            existing = sha256_of(final_path)
            if existing == sha256:
                temp_path.unlink(missing_ok=True)
                return StoredFile(
                    product=product,
                    path=final_path,
                    size_bytes=final_path.stat().st_size,
                    sha256=existing,
                    already_present=True,
                )
            if not overwrite_mismatch:
                temp_path.unlink(missing_ok=True)
                raise StorageError(
                    f"{final_path.name} already exists with a different checksum "
                    f"(stored {existing[:12]}..., new {sha256[:12]}...). "
                    "Re-run with --overwrite-mismatch if the new file is authoritative."
                )
            os.replace(temp_path, final_path)
            return StoredFile(
                product=product,
                path=final_path,
                size_bytes=size_bytes,
                sha256=sha256,
                replaced_mismatch=True,
            )

        os.replace(temp_path, final_path)
        return StoredFile(
            product=product, path=final_path, size_bytes=size_bytes, sha256=sha256
        )

    def put_file(
        self,
        product: ProductId,
        source: Path,
        *,
        move: bool = False,
        overwrite_mismatch: bool = False,
    ) -> StoredFile:
        """Store an existing local file (used by the local provider)."""
        source = Path(source)
        if not source.is_file():
            raise StorageError(f"source file does not exist: {source}")

        final_path, temp_path = self.open_staging(product)
        try:
            if move:
                # Try a rename first; fall back to copy when crossing filesystems.
                try:
                    os.replace(source, temp_path)
                except OSError:
                    shutil.copy2(source, temp_path)
                    source.unlink(missing_ok=True)
            else:
                shutil.copy2(source, temp_path)
            size = temp_path.stat().st_size
            checksum = sha256_of(temp_path)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise

        return self.commit(
            product,
            temp_path,
            size_bytes=size,
            sha256=checksum,
            overwrite_mismatch=overwrite_mismatch,
        )

    # -- maintenance -------------------------------------------------------------------

    def clean_staging(self) -> int:
        """Delete leftover ``.part`` files from interrupted runs. Returns the count."""
        removed = 0
        if not self.root.is_dir():
            return 0
        for path in self.root.rglob("*.part"):
            path.unlink(missing_ok=True)
            removed += 1
        return removed

    def total_bytes(self) -> int:
        return sum(path.stat().st_size for _, path in self.iter_products())
