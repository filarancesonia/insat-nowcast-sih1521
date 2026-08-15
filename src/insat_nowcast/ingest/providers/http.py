"""HTTP provider: authenticated download from a configured endpoint.

IMPORTANT - read before using
-----------------------------
MOSDAC serves INSAT data through a login-protected ordering system, and the download URL
depends on the account tier (NRT versus general user, the latter getting Level-1 with a
few days' latency). **We have not hard-coded a MOSDAC endpoint here, on purpose.** Writing
a plausible-looking URL we have not verified would give us code that appears finished and
fails on demo day, and would be exactly the kind of unverified claim the hackathon rules
warn against.

So this provider is a complete, working, generic authenticated downloader with a
*configurable* URL template. Once a team member confirms the real download URL from their
registered MOSDAC account, put it in ``config/settings.yaml`` and this provider works with
no code change. Until then it fails loudly with an explanatory message rather than
silently doing nothing.

Credentials are read from environment variables named in the config. They are never
written to the config file, never logged, and never committed.
"""

from __future__ import annotations

import logging
from datetime import timezone
from pathlib import Path
from typing import Any

from .. import spec
from ..config import HttpProviderConfig
from ..naming import ProductId
from ..storage import sha256_of_stream
from .base import Fetched, PermanentProviderError, ProductNotAvailable, Provider, ProviderError

logger = logging.getLogger(__name__)

#: HTTP statuses that will never succeed on a retry.
_PERMANENT_STATUSES = frozenset({400, 401, 403, 405, 410, 451})


class HttpProvider(Provider):
    """Downloads products over HTTP(S) from a templated URL."""

    name = "http"

    def __init__(self, config: HttpProviderConfig) -> None:
        if not config.is_configured:
            raise PermanentProviderError(
                "http.url_template is empty. This is deliberate: the real MOSDAC "
                "download URL must be confirmed from a registered account before it is "
                "put in the config. See README, 'Wiring up the HTTP provider'."
            )
        self.config = config
        self._session: Any | None = None

    # -- session -----------------------------------------------------------------------

    def _build_session(self) -> Any:
        try:
            import requests
        except ImportError as exc:  # pragma: no cover - requests is in requirements
            raise PermanentProviderError(
                "the http provider needs 'requests' (pip install -r requirements.txt)"
            ) from exc

        session = requests.Session()
        session.headers.update(
            {"User-Agent": "insat-nowcast-ingest/0.1 (SIH1521 academic project)"}
        )
        session.headers.update(self.config.headers)

        token = self.config.token()
        if token:
            session.headers["Authorization"] = f"Bearer {token}"
            logger.info("http provider authenticating with a bearer token")
        else:
            credentials = self.config.credentials()
            if credentials:
                session.auth = credentials
                logger.info(
                    "http provider authenticating as user from $%s",
                    self.config.username_env,
                )
            else:
                logger.warning(
                    "no credentials found in $%s/$%s or $%s - proceeding unauthenticated, "
                    "which will fail against a login-protected archive",
                    self.config.username_env,
                    self.config.password_env,
                    self.config.token_env,
                )
        return session

    @property
    def session(self) -> Any:
        if self._session is None:
            self._session = self._build_session()
        return self._session

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
            self._session = None

    # -- url ---------------------------------------------------------------------------

    def url_for(self, product: ProductId) -> str:
        """Render the configured template for one product.

        Available placeholders::

            {filename}   3DIMG_26SEP2012_0730_L1B_STD.h5
            {satellite}  3D          {sensor}     IMG
            {level}      L1B         {qualifier}  STD
            {date}       26SEP2012   {time}       0730
            {year}       2012        {month}      09      {day}  26
            {hour}       07          {minute}     30
            {doy}        270
        """
        ts = product.timestamp.astimezone(timezone.utc)
        fields = {
            "filename": product.filename,
            "satellite": product.satellite,
            "sensor": product.sensor,
            "level": product.level,
            "qualifier": product.qualifier,
            "date": f"{ts.day:02d}{spec.MONTH_TOKENS[ts.month - 1]}{ts.year:04d}",
            "time": f"{ts.hour:02d}{ts.minute:02d}",
            "year": f"{ts.year:04d}",
            "month": f"{ts.month:02d}",
            "day": f"{ts.day:02d}",
            "hour": f"{ts.hour:02d}",
            "minute": f"{ts.minute:02d}",
            "doy": f"{ts.timetuple().tm_yday:03d}",
        }
        try:
            return self.config.url_template.format(**fields)
        except KeyError as exc:
            raise PermanentProviderError(
                f"url_template refers to unknown placeholder {exc.args[0]!r}. "
                f"Available: {', '.join(sorted(fields))}"
            ) from exc

    # -- provider interface ------------------------------------------------------------

    def fetch(self, product: ProductId, destination: Path) -> Fetched:
        import requests

        url = self.url_for(product)
        logger.debug("GET %s", url)

        try:
            response = self.session.get(
                url,
                stream=True,
                timeout=self.config.timeout_seconds,
                verify=self.config.verify_tls,
                allow_redirects=True,
            )
        except requests.Timeout as exc:
            raise ProviderError(f"timed out fetching {product.filename}: {exc}") from exc
        except requests.RequestException as exc:
            raise ProviderError(f"network error fetching {product.filename}: {exc}") from exc

        with response:
            status = response.status_code
            if status == 404:
                raise ProductNotAvailable(f"{product.filename} not found at the archive")
            if status in _PERMANENT_STATUSES:
                hint = ""
                if status in (401, 403):
                    hint = (
                        f" - check the credentials in ${self.config.username_env} / "
                        f"${self.config.password_env}, or that the account has access "
                        "to this product tier"
                    )
                raise PermanentProviderError(
                    f"HTTP {status} fetching {product.filename}{hint}"
                )
            if status >= 400:
                raise ProviderError(f"HTTP {status} fetching {product.filename}")

            content_type = response.headers.get("Content-Type", "").lower()
            if content_type.startswith(("text/html", "application/json")):
                # A login page returned with 200 is the classic expired-session symptom.
                raise PermanentProviderError(
                    f"archive returned {content_type!r} rather than a file for "
                    f"{product.filename} - the session has probably expired or the URL "
                    "template points at a portal page instead of a download"
                )

            try:
                size, checksum = sha256_of_stream(response.raw, destination)
            except requests.RequestException as exc:
                destination.unlink(missing_ok=True)
                raise ProviderError(
                    f"transfer interrupted for {product.filename}: {exc}"
                ) from exc

        declared = response.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) != size:
            destination.unlink(missing_ok=True)
            raise ProviderError(
                f"truncated download for {product.filename}: "
                f"got {size} bytes, Content-Length said {declared}"
            )

        return Fetched(
            product=product,
            path=destination,
            size_bytes=size,
            sha256=checksum,
            source=self.name,
        )
