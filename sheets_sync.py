"""Delivers queued log rows to the Google Sheet through its Apps Script web app.

Rows are deleted from the local outbox only after Google confirms receipt, so a
slow or unreachable Google never loses a log entry or slows the dashboard for long.
"""

import hmac
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple
from urllib.parse import urlparse

import audit
import db

logger = logging.getLogger(__name__)

SETTINGS_FILENAME = "sheets_log.json"
URL_ENV = "SHEETS_WEBHOOK_URL"
SECRET_ENV = "SHEETS_WEBHOOK_SECRET"
ALLOWED_HOST = "script.google.com"
MIN_SECRET_LENGTH = 16
BATCH_SIZE = 200
REQUEST_TIMEOUT_SECONDS = 20
MIN_SECONDS_BETWEEN_FLUSHES = 15
FIRST_BACKOFF_SECONDS = 30
MAX_BACKOFF_SECONDS = 900

Transport = Callable[[str, bytes, int], Tuple[int, str]]


@dataclass(frozen=True)
class SheetsSettings:
    url: str
    secret: str


@dataclass(frozen=True)
class FlushResult:
    status: str
    rows: int = 0
    error: str = ""


def settings_path(base_dir: str) -> str:
    return os.path.join(base_dir, SETTINGS_FILENAME)


def settings_to_json(settings: SheetsSettings) -> str:
    return json.dumps({"url": settings.url, "secret": settings.secret})


def validate_settings(url: object, secret: object) -> Optional[SheetsSettings]:
    if not isinstance(url, str) or not isinstance(secret, str):
        return None
    parsed = urlparse(url.strip())
    if parsed.scheme != "https" or parsed.hostname != ALLOWED_HOST or len(secret.strip()) < MIN_SECRET_LENGTH:
        logger.error("Google Sheet log settings are invalid: need an https://%s/... URL and a secret of %d+ characters",
                     ALLOWED_HOST, MIN_SECRET_LENGTH)
        return None
    return SheetsSettings(url=url.strip(), secret=secret.strip())


def load_settings(path: str) -> Optional[SheetsSettings]:
    if os.environ.get(URL_ENV) and os.environ.get(SECRET_ENV):
        return validate_settings(os.environ[URL_ENV], os.environ[SECRET_ENV])
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        logger.error("Google Sheet log settings file %s is unreadable: %s", path, error)
        return None
    return validate_settings(data.get("url"), data.get("secret")) if isinstance(data, dict) else None


def post_json(url: str, body: bytes, timeout: int) -> Tuple[int, str]:
    request = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, response.read(1_000_000).decode("utf-8", "replace")


def build_payload(settings: SheetsSettings, batch: List[Tuple[int, str, list]]) -> bytes:
    rows_by_tab = {}
    for _, tab, cells in batch:
        rows_by_tab.setdefault(tab, []).append(cells)
    tabs = [{"name": tab, "headers": audit.TAB_HEADERS.get(tab, []), "rows": rows}
            for tab, rows in rows_by_tab.items()]
    return json.dumps({"secret": settings.secret, "tabs": tabs}, ensure_ascii=False).encode("utf-8")


class SheetsSyncer:
    def __init__(self, load: Callable[[], Optional[SheetsSettings]], transport: Transport = post_json,
                 clock: Callable[[], float] = time.monotonic):
        self._load = load
        self._transport = transport
        self._clock = clock
        self._lock = threading.Lock()
        self._last_check = float("-inf")
        self._next_attempt = 0.0
        self._failures = 0

    def accepts_key(self, supplied: str) -> bool:
        settings = self._load()
        return settings is not None and hmac.compare_digest(supplied.encode("utf-8"), settings.secret.encode("utf-8"))

    def flush_if_due(self) -> Optional[FlushResult]:
        now = self._clock()
        if now - self._last_check < MIN_SECONDS_BETWEEN_FLUSHES:
            return None
        self._last_check = now
        try:
            return self.flush()
        except Exception:
            logger.exception("Unexpected error while sending queued rows to the Google Sheet")
            return FlushResult("error", error="unexpected error")

    def flush(self) -> FlushResult:
        settings = self._load()
        if settings is None:
            return FlushResult("not_configured")
        if not self._lock.acquire(blocking=False):
            return FlushResult("busy")
        try:
            if self._clock() < self._next_attempt:
                return FlushResult("backoff")
            batch = db.fetch_outbox_batch(BATCH_SIZE)
            if not batch:
                return FlushResult("empty")
            return self._deliver(settings, batch)
        finally:
            self._lock.release()

    def _deliver(self, settings: SheetsSettings, batch: List[Tuple[int, str, list]]) -> FlushResult:
        ids = [row_id for row_id, _, _ in batch]
        try:
            status, text = self._transport(settings.url, build_payload(settings, batch), REQUEST_TIMEOUT_SECONDS)
            reply = json.loads(text)
            if status != 200 or reply.get("ok") is not True:
                raise RuntimeError(str(reply.get("error", f"HTTP {status}")))
        except (OSError, ValueError, RuntimeError, urllib.error.URLError) as error:
            return self._record_failure(settings, ids, f"{type(error).__name__}: {error}")
        db.delete_outbox_rows(ids)
        self._failures = 0
        return FlushResult("sent", len(ids))

    def _record_failure(self, settings: SheetsSettings, ids: List[int], message: str) -> FlushResult:
        db.record_outbox_failure(ids, message)
        self._failures += 1
        delay = min(FIRST_BACKOFF_SECONDS * 2 ** (self._failures - 1), MAX_BACKOFF_SECONDS)
        self._next_attempt = self._clock() + delay
        logger.warning("Google Sheet log delivery to %s failed (%s); keeping %d row(s), retrying in %ds",
                       urlparse(settings.url).hostname, message, len(ids), delay)
        return FlushResult("failed", error=message)
