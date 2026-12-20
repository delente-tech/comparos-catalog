"""Automatic runs, one schedule per category, intervals set only in .env.

    python -m jobs.scheduler status      # what is scheduled, next run, last automatic run
    python -m jobs.scheduler tick        # run every category that is due (cron calls this)
    python -m jobs.scheduler show        # print the crontab line
    python -m jobs.scheduler install     # add that line to this user's crontab
    python -m jobs.scheduler uninstall   # remove it

.env:  SCHEDULE_MOBILE="0 3 */3 * *"   (+ optional SCHEDULE_MOBILE_ARGS="--push-limit 20")
The tick is cheap (no network) and reads .env every time, so changing an interval in .env
takes effect without touching cron. A category is due when its last cron fire time is
newer than its last automatic run. Each due category runs as its own process, logs to
logs/<category>.log, and holds a lock so two runs of one category never overlap.
"""
from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from croniter import croniter  # noqa: E402

from core import db  # noqa: E402
from core.lock import is_locked  # noqa: E402
from core.schedule import CRON_MARK, env_name, expression, extra_args, last_fire  # noqa: E402

CATEGORIES_DIR = ROOT / "categories"
LOG_DIR = ROOT / "logs"
log = logging.getLogger("jobs.scheduler")
TICK_MINUTES = int(os.getenv("SCHEDULER_TICK_MINUTES", "10"))
FIRST_RUN_GRACE = timedelta(hours=2)   # never run before: only catch a fire time this recent


def categories() -> List[str]:
    return sorted(p.name for p in CATEGORIES_DIR.iterdir()
                  if p.is_dir() and (p / "config.yaml").exists())


def _utc(d: Optional[datetime]) -> Optional[datetime]:
    if d is None:
        return None
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d


def last_auto_run(category: str, engine=None):
    for r in db.list_runs(category, limit=50, engine=engine):
        if r["trigger"] == "cron" and r["kind"] == "run":
            return r
    return None


def is_due(category: str, now: datetime, engine=None) -> Optional[str]:
    """Reason string when due, else None."""
    expr = expression(category)
    if not expr or not croniter.is_valid(expr):
        return None
    fire = last_fire(expr, now)
    last = last_auto_run(category, engine)
    if last is None:
        return f"first automatic run (fire time {fire:%Y-%m-%d %H:%M})" if now - fire <= FIRST_RUN_GRACE else None
    if _utc(last["started_at"]) < fire.astimezone(timezone.utc):
        return f"fire time {fire:%Y-%m-%d %H:%M} is newer than the last automatic run"
    return None


def mark_stale_runs(category: str, engine=None) -> int:
    """A run still marked 'running' while its category lock is free was killed (reboot,
    crash): record it as failed so the dashboard doesn't show it running forever."""
    if is_locked(category):
        return 0
    n = 0
    for r in db.list_runs(category, limit=20, engine=engine):
        if r["status"] == db.RUN_RUNNING:
            db.finish_run(r["id"], db.RUN_FAILED, summary=r["summary"], alerts=r["alerts"],
                          error="stopped unexpectedly (process ended without finishing)", engine=engine)
            n += 1
    return n


def launch(category: str) -> int:
    """Start `jobs.run run` for one category in the background; output -> logs/<cat>.log."""
    LOG_DIR.mkdir(exist_ok=True)
    out = open(LOG_DIR / f"{category}.log", "a")
    out.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} automatic run =====\n"); out.flush()
    cmd = [sys.executable, "-m", "jobs.run", "run", "--category", category,
           "--trigger", "cron", *extra_args(category)]
    p = subprocess.Popen(cmd, cwd=str(ROOT), stdout=out, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    return p.pid


def tick(now: Optional[datetime] = None, *, engine=None, launcher=launch) -> List[str]:
    now = now or datetime.now().astimezone()
    started = []
    db.init_db(engine) if engine is not None else db.init_db()
    for cat in categories():
        mark_stale_runs(cat, engine)
        why = is_due(cat, now, engine)
        if not why:
            log.debug("%s: not due (schedule %s)", cat, expression(cat) or "not set")
            continue
        if is_locked(cat):
            log.warning("%s: due but a run is still going; skipped", cat)
            continue
        pid = launcher(cat)
        started.append(cat)
        log.info("%s: started automatic run (pid %d): %s", cat, pid, why)
    return started


def cron_line() -> str:
    return (f"*/{TICK_MINUTES} * * * * cd {ROOT} && {sys.executable} -m jobs.scheduler tick "
            f">> {LOG_DIR}/scheduler.log 2>&1 {CRON_MARK}")


def _crontab() -> str:
    r = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def _write_crontab(text: str) -> None:
    subprocess.run(["crontab", "-"], input=text, text=True, check=True)


def install() -> None:
    LOG_DIR.mkdir(exist_ok=True)
    lines = [l for l in _crontab().splitlines() if CRON_MARK not in l]
    lines.append(cron_line())
    _write_crontab("\n".join(lines) + "\n")
    print("installed:\n  " + cron_line())


def uninstall() -> None:
    lines = [l for l in _crontab().splitlines() if CRON_MARK not in l]
    _write_crontab("\n".join(lines) + ("\n" if lines else ""))
    print("removed the scheduler line from crontab")


def status() -> None:
    from core.schedule import schedule_info
    now = datetime.now().astimezone()
    for cat in categories():
        info = schedule_info(cat, now)
        last = last_auto_run(cat)
        if not info["expression"]:
            print(f"{cat:12} not scheduled ({env_name(cat)} is not set in .env)")
            continue
        if not info["valid"]:
            print(f"{cat:12} INVALID {env_name(cat)}={info['expression']!r}")
            continue
        print(f"{cat:12} {info['expression']:16} next {info['next_run'][:16].replace('T', ' ')}"
              f"  last automatic run: {_utc(last['started_at']).astimezone():%Y-%m-%d %H:%M}" if last else
              f"{cat:12} {info['expression']:16} next {info['next_run'][:16].replace('T', ' ')}  never run automatically")
        if extra_args(cat):
            print(f"{'':12} extra args: {' '.join(extra_args(cat))}")
    line = next((l for l in _crontab().splitlines() if CRON_MARK in l), None)
    print("\ncron: " + ("installed" if line else "NOT installed (python -m jobs.scheduler install)"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="compares-ingest-scheduler")
    ap.add_argument("cmd", choices=["tick", "status", "show", "install", "uninstall"])
    a = ap.parse_args(argv)
    from core import log as logsetup
    logsetup.setup()
    if a.cmd == "tick":
        tick()
    elif a.cmd == "show":
        print(cron_line())
    elif a.cmd == "install":
        install()
    elif a.cmd == "uninstall":
        uninstall()
    else:
        status()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
