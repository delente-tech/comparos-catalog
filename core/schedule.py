"""Per-category schedules, set ONLY in .env (owner rule, 2026-12-17):

    SCHEDULE_MOBILE="0 3 */3 * *"          # cron expression, server-local time
    SCHEDULE_MOBILE_ARGS="--push-limit 20" # optional extra args for `jobs.run run`
    SCHEDULE_TV=...                        # each category its own interval

Missing or empty = that category is not run automatically. One crontab line runs
`python -m jobs.scheduler tick` every few minutes; the tick reads .env each time, so
changing an interval needs no crontab change."""
from __future__ import annotations

import os
import shutil
import subprocess
from datetime import datetime
from typing import Optional

from croniter import croniter

from core import config  # noqa: F401  (loads .env)

CRON_MARK = "# compares-ingest scheduler"


def env_name(category: str) -> str:
    return "SCHEDULE_" + category.upper().replace("-", "_")


def expression(category: str) -> Optional[str]:
    v = (os.getenv(env_name(category)) or "").strip().strip('"').strip("'")
    return v or None


def extra_args(category: str) -> list:
    return (os.getenv(env_name(category) + "_ARGS") or "").split()


def installed_crontab_line(category: str = "") -> Optional[str]:
    """The scheduler's crontab line, if installed on this machine (read-only `crontab -l`)."""
    if not shutil.which("crontab"):
        return None
    try:
        out = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        s = line.strip()
        if s and not s.startswith("#") and "jobs.scheduler tick" in s:
            return s
    return None


def last_fire(expr: str, now: datetime) -> datetime:
    return croniter(expr, now).get_prev(datetime)


def schedule_info(category: str, now: Optional[datetime] = None) -> dict:
    """Times are server-local (cron uses local time)."""
    now = now or datetime.now().astimezone()
    expr = expression(category)
    line = installed_crontab_line(category)
    info = {"expression": expr, "env": env_name(category), "installed": bool(line and expr),
            "scheduler_installed": bool(line), "crontab_line": line,
            "next_run": None, "following": [], "valid": False}
    if expr and croniter.is_valid(expr):
        it = croniter(expr, now)
        runs = [it.get_next(datetime) for _ in range(3)]
        info.update(valid=True, next_run=runs[0].isoformat(),
                    following=[r.isoformat() for r in runs[1:]])
    return info
