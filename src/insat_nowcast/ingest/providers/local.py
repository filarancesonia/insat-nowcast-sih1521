"""Local provider: ingest from a folder of files downloaded by hand from MOSDAC.

This is the provider that works **today**. MOSDAC's ordering system is interactive and
login-protected, so the realistic student workflow is: order the data through the portal,
let it download to a folder, then point this provider at that folder. Everything
downstream - validation, checksums, the catalog, gap analysis - behaves identically to the
automated path, so nothing has to be rewritten when the HTTP provider is wired up.

It also handles the messy reality of a downloads folder: nested subdirectories, files that
arrived with different capitalisation, unrelated files, and duplicates of the same product
in two places.
"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Iterator
from pathlib import Path

from ..naming import ProductId
from ..storage import sha256_of
from .base import Fetched, PermanentProviderError, ProductNotAvailable, Provider

logger = logging.getLogger(__name__)


class LocalProvider(Provider):
    """Serves products from a directory tree on disk.

    Parameters
    ----------
    source_dir
        Directory to scan. Searched recursively.
    consume
        When True the source file is deleted after a successful copy into the raw store.
        Off by default: deleting a student's manual download because a config flag was
        set is not a mistake we want to make.
    """

    name = "local"

    def __init__(self, source_dir: Path, *, consume: bool = False) -> None:
        self.source_dir = Path(source_dir).expanduser().resolve()
        self.consume = consume
        self._index: dict[ProductId, Path] | None = None

    # -- indexing ----------------------------------------------------------------------

    def _scan(self) -> dict[ProductId, Path]:
        """Build a map of product -> path, scanning the source tree once."""
        if not self.source_dir.is_dir():
            raise PermanentProviderError(
                f"local source directory does not exist: {self.source_dir}"
            )

        index: dict[ProductId, Path] = {}
        duplicates = 0
        unrecognised = 0

        for path in sorted(self.source_dir.rglob("*")):
            if not path.is_file():
                continue
            if path.suffix.lower() != ".h5":
                continue
            product = ProductId.try_parse(path.name)
            if product is None:
                unrecognised += 1
                continue
            existing = index.get(product)
            if existing is None:
                index[product] = path
                continue
            duplicates += 1
            # Two copies of the same product. Prefer the larger file; if they are the
            # same size, prefer the one already chosen. A truncated duplicate is the
            # likelier failure than a genuinely different reprocessed product.
            if path.stat().st_size > existing.stat().st_size:
                logger.warning(
                    "duplicate %s: preferring larger file %s over %s",
                    product.filename, path, existing,
                )
                index[product] = path

        if unrecognised:
            logger.info(
                "%d .h5 file(s) in %s did not match the INSAT naming convention and were "
                "ignored", unrecognised, self.source_dir,
            )
        if duplicates:
            logger.info("%d duplicate product file(s) resolved by size", duplicates)

        logger.info("indexed %d product file(s) in %s", len(index), self.source_dir)
        return index

    @property
    def index(self) -> dict[ProductId, Path]:
        if self._index is None:
            self._index = self._scan()
        return self._index

    def refresh(self) -> None:
        """Force a re-scan. Call this in watch mode, where new files keep arriving."""
        self._index = None

    # -- provider interface ------------------------------------------------------------

    def available(self, product: ProductId) -> bool:
        return product in self.index

    def fetch(self, product: ProductId, destination: Path) -> Fetched:
        source = self.index.get(product)
        if source is None:
            raise ProductNotAvailable(
                f"{product.filename} is not present in {self.source_dir}"
            )
        if not source.is_file():
            # Indexed earlier in this run, deleted since.
            self.refresh()
            raise ProductNotAvailable(f"{source} disappeared during the run")

        shutil.copy2(source, destination)
        size = destination.stat().st_size
        checksum = sha256_of(destination)

        if self.consume:
            source.unlink(missing_ok=True)
            self._index = {k: v for k, v in self.index.items() if k != product}

        return Fetched(
            product=product,
            path=destination,
            size_bytes=size,
            sha256=checksum,
            source=self.name,
        )

    # -- discovery ---------------------------------------------------------------------

    def discover(self) -> Iterator[ProductId]:
        """Every product found in the source directory.

        Lets ``ingest discover`` pull in whatever a manual download produced, without the
        caller having to know the time range in advance.
        """
        yield from sorted(self.index)
