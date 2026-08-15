"""Provider interface: the one place that knows *where bytes come from*.

Everything else in M1 - naming, scheduling, validation, cataloguing - works the same
whether a file arrives from a manual MOSDAC download folder or over HTTP. Keeping
acquisition behind this interface is what lets us build and test the whole module now,
before MOSDAC access is finalised, and swap in the real transport later without touching
the rest of the pipeline.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from ..naming import ProductId


class ProviderError(RuntimeError):
    """Acquisition failed. Retryable unless it is a :class:`PermanentProviderError`."""


class PermanentProviderError(ProviderError):
    """Failure that will not be fixed by retrying: not found, forbidden, bad credentials."""


class ProductNotAvailable(PermanentProviderError):
    """The provider has no file for this product at this time.

    Common and not an error in itself - archives legitimately have gaps for eclipse
    periods and station outages. The orchestrator records it as a missing slot rather
    than a failure.
    """


@dataclass(frozen=True, slots=True)
class Fetched:
    """A product successfully placed at ``path`` (a staging path, not the final store)."""

    product: ProductId
    path: Path
    size_bytes: int
    sha256: str
    source: str


class Provider(ABC):
    """Base class for anything that can supply product files."""

    #: Short name recorded in the catalog against each acquired frame.
    name: str = "provider"

    @abstractmethod
    def fetch(self, product: ProductId, destination: Path) -> Fetched:
        """Place the bytes for ``product`` at ``destination``.

        ``destination`` is a staging path created by the raw store; the caller renames it
        into place after validation. Implementations must write the complete file or
        raise - never leave a partial file and return normally.

        Raises
        ------
        ProductNotAvailable
            The provider has nothing for this slot.
        PermanentProviderError
            Auth or configuration problem; do not retry.
        ProviderError
            Anything transient.
        """

    def available(self, product: ProductId) -> bool:
        """Cheap existence check, when the provider can do one without downloading.

        The default says "maybe" and lets :meth:`fetch` decide, which is correct for any
        transport where a HEAD request costs as much as a GET.
        """
        return True

    def close(self) -> None:
        """Release any held resources. Safe to call more than once."""

    def __enter__(self) -> "Provider":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return f"<{type(self).__name__} name={self.name!r}>"
