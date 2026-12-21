"""Download resolver data over HTTP."""

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime

import requests

BASE_URL = "https://public-dns.info/"
USER_AGENT = "eidolon/0.1 (+https://github.com/cmeister2/eidolon)"

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class FetchResult:
    """The text of a fetched resource plus lightweight provenance."""

    text: str
    etag: str | None
    fetched_at: str


def fetch(url: str, timeout: int = 30, retries: int = 3) -> FetchResult:
    """Download a URL and return its text with etag and fetch timestamp.

    Retries on connection errors with exponential backoff.
    """
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            response = requests.get(
                url, headers={"User-Agent": USER_AGENT}, timeout=timeout
            )
            response.raise_for_status()
            return FetchResult(
                text=response.content.decode("utf-8"),
                etag=response.headers.get("ETag"),
                fetched_at=datetime.now(UTC).isoformat(),
            )
        except requests.ConnectionError as exc:
            last_exc = exc
            if attempt < retries - 1:
                delay = 2 ** (attempt + 1)
                log.warning(
                    "Attempt %d failed (%s), retrying in %ds",
                    attempt + 1,
                    type(exc).__name__,
                    delay,
                )
                time.sleep(delay)
    raise last_exc  # type: ignore[misc]


def fetch_csv(url: str, timeout: int = 30, retries: int = 3) -> str:
    """Download CSV content from a URL and return decoded UTF-8 text."""
    return fetch(url, timeout=timeout, retries=retries).text


def build_url(csv_path: str) -> str:
    """Construct a full public-dns.info URL from a CSV path fragment."""
    return BASE_URL + csv_path
