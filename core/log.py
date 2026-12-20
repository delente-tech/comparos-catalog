"""Terminal logging for every command.

Each log line shows the time, the level, where it came from and what happened, e.g.

    2026-12-20 10:15:02 INFO    core.pipeline     check: vivo X500 -> exists (CMS 6612...)
    2026-12-20 10:15:09 WARNING core.fetcher      HTTP 503 from www.91mobiles.com, retry 1 in 4s

Settings (.env):
    LOG_LEVEL=INFO      DEBUG shows every request (CMS searches, robots.txt, image HEAD checks)
    LOG_FILE=           optional: also write to this file (rotates at 5 MB, keeps 5)

Logs go to stderr; the stage summaries and progress/ETA lines stay on stdout. Cron runs
write both into logs/<category>.log.
"""
from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from typing import Optional

FORMAT = "%(asctime)s %(levelname)-7s %(name)-17s %(message)s"
DATEFMT = "%Y-%m-%d %H:%M:%S"
# libraries that would print every HTTP request at INFO
QUIET = ("httpx", "httpcore", "openai", "urllib3", "PIL", "sqlalchemy.engine")

_configured = False


def setup(level: Optional[str] = None, file: Optional[str] = None) -> None:
    """Configure logging once per process. Safe to call more than once."""
    global _configured
    if _configured:
        return
    _configured = True
    level = (level or os.getenv("LOG_LEVEL") or "INFO").upper()
    fmt = logging.Formatter(FORMAT, DATEFMT)
    root = logging.getLogger()
    root.setLevel(level)
    h = logging.StreamHandler(sys.stderr)
    h.setFormatter(fmt)
    root.addHandler(h)
    file = file if file is not None else os.getenv("LOG_FILE", "")
    if file:
        os.makedirs(os.path.dirname(os.path.abspath(file)), exist_ok=True)
        fh = RotatingFileHandler(file, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    for name in QUIET:
        logging.getLogger(name).setLevel(logging.WARNING)


def safe_url(url: str) -> str:
    """A database URL with the password hidden, for log lines."""
    try:
        from sqlalchemy.engine import make_url
        return make_url(url).render_as_string(hide_password=True)
    except Exception:
        return url.split("@")[-1]
