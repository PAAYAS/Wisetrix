"""Centralized logging configuration for the upgrade API.

Call setup_logging() once at startup (in main.py).
All loggers across upgrade_api and upgrade_lib then write to the same
rotating file at logs/wisetrix.log so both backend errors and individual
agent/provider traces end up in one place.
"""

from __future__ import annotations

import logging
import logging.handlers
import time
from pathlib import Path


LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
LOG_FILE = LOG_DIR / "wisetrix.log"

_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
_MAX_BYTES = 10 * 1024 * 1024  # 10 MB per file
_BACKUP_COUNT = 5               # keep last 5 rotated files
_ROLLOVER_COOLDOWN = 60.0       # seconds to wait after a failed rotation


class _SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that tolerates Windows cross-process file locks.

    When uvicorn runs with ``--reload`` (or multiple workers) more than one
    process holds ``logs/wisetrix.log`` open. Whichever process rotates first
    wins; the others hit ``PermissionError: [WinError 32] ... being used by
    another process`` inside ``os.rename`` and, by default, dump a traceback to
    the console on *every* record once the file is over ``maxBytes``.

    This subclass swallows that failure, keeps writing to the current file, and
    backs off for a minute so it doesn't re-close/re-open the stream on every
    single record. Rotation still happens — just by whichever process can get
    exclusive access, or after the next reload.
    """

    _retry_after = 0.0  # monotonic timestamp; suppress rollover attempts until then

    def shouldRollover(self, record):  # noqa: N802 (stdlib casing)
        if time.monotonic() < self._retry_after:
            return False
        return super().shouldRollover(record)

    def doRollover(self):  # noqa: N802 (stdlib casing)
        try:
            super().doRollover()
        except OSError:
            # Log file locked by another process — keep the current stream alive
            # and don't retry for a cooldown window.
            if self.stream is None:
                self.stream = self._open()
            self._retry_after = time.monotonic() + _ROLLOVER_COOLDOWN


def setup_logging(level: int = logging.DEBUG) -> None:
    """Configure the root logger with a rotating file handler + console handler.

    Safe to call multiple times — subsequent calls are no-ops if handlers are
    already attached.
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    if root.handlers:
        return  # already configured (e.g. uvicorn --reload reuses the process)

    root.setLevel(level)
    fmt = logging.Formatter(_FORMAT, datefmt=_DATE_FORMAT)

    # Rotating file — every error, warning, debug goes here.
    # delay=True: don't open the file until the first record, so processes that
    # import the app but never log (e.g. the uvicorn reloader) don't hold a lock.
    file_handler = _SafeRotatingFileHandler(
        LOG_FILE,
        maxBytes=_MAX_BYTES,
        backupCount=_BACKUP_COUNT,
        encoding="utf-8",
        delay=True,
    )
    file_handler.setFormatter(fmt)
    file_handler.setLevel(logging.DEBUG)
    root.addHandler(file_handler)

    # Console — INFO and above (keeps the terminal readable)
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(fmt)
    console_handler.setLevel(logging.INFO)
    root.addHandler(console_handler)

    # Quiet down chatty third-party libraries.
    # sse_starlette logs every SSE chunk at DEBUG ("chunk: %s") — one record per
    # progress event per scan, which floods the file and hammers log rotation.
    for noisy in (
        "httpx", "httpcore", "git", "urllib3", "botocore", "boto3",
        "sse_starlette", "sse_starlette.sse",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)
