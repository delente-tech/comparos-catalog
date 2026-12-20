"""Live progress + ETA for pipeline stages, shown in the terminal and on the dashboard.

Each stage wraps its loop:

    for row in progress.track("push", rows, name=lambda r: r["model_name"]):
        ...

and every step prints a line like

    [push] 3/50 OnePlus 16 | elapsed 9m 12s | ETA 2h 24m (about 14:32)

The same numbers are written to the running ingest_runs row (column `progress`), which the
dashboard reads. ETA = items left x seconds per item: measured in this run once an item is
done, before that the speed of the same stage in the last finished run (if any).
"""
from __future__ import annotations

import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, Iterator, Optional, TypeVar

T = TypeVar("T")

_run_id: Optional[int] = None
_engine = None
_state: Dict = {"stage": None, "stages": {}}
_echo = True


def set_run(run_id: Optional[int], *, engine=None, echo: bool = True) -> None:
    """Attach progress to a run row (None = only print)."""
    global _run_id, _engine, _state, _echo
    _run_id, _engine, _echo = run_id, engine, echo
    _state = {"stage": None, "stages": {}}


def state() -> Dict:
    return _state


def fmt_duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return "?"
    s = int(round(max(0, seconds)))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def _prior_rate(stage: str) -> Optional[float]:
    """Seconds per item for `stage` in the last finished run that did any."""
    if _run_id is None:            # not attached to a run (tests, library use)
        return None
    try:
        from core import db
        for run in db.list_runs(limit=30, engine=_engine):
            if run["id"] == _run_id or run["status"] == db.RUN_RUNNING:
                continue
            st = ((run.get("progress") or {}).get("stages") or {}).get(stage) or {}
            if st.get("done") and st.get("seconds") is not None:
                return float(st["seconds"]) / int(st["done"])
    except Exception:
        return None
    return None


def _save() -> None:
    if _run_id is None:
        return
    try:
        from core import db
        db.update_run_progress(_run_id, dict(_state), engine=_engine)
    except Exception:          # progress must never break a run
        pass


def _emit(line: str) -> None:
    if _echo:
        print(line, file=sys.stdout, flush=True)


class _Stage:
    def __init__(self, stage: str, total: int) -> None:
        self.stage, self.total = stage, total
        self.started = time.monotonic()
        self.prior = _prior_rate(stage)
        self.done = 0

    def eta(self) -> Optional[float]:
        left = self.total - self.done
        if left <= 0:
            return 0.0
        elapsed = time.monotonic() - self.started
        rate = elapsed / self.done if self.done else self.prior
        return None if rate is None else left * rate

    def publish(self, item: Optional[str]) -> None:
        eta = self.eta()
        now = datetime.now(timezone.utc)
        elapsed = time.monotonic() - self.started
        _state.update(stage=self.stage, done=self.done, total=self.total, item=item,
                      elapsed_seconds=round(elapsed, 1),
                      eta_seconds=None if eta is None else round(eta, 1),
                      eta_at=None if eta is None else (now + timedelta(seconds=eta)).isoformat(),
                      eta_source="this run" if self.done else ("last run" if self.prior else None),
                      updated_at=now.isoformat())
        _save()
        if item is not None:
            local = (datetime.now() + timedelta(seconds=eta)).strftime("%H:%M") if eta else None
            eta_txt = "ETA ?" if eta is None else f"ETA {fmt_duration(eta)}" + (f" (about {local})" if local else "")
            _emit(f"[{self.stage}] {self.done + 1}/{self.total} {item} | elapsed "
                  f"{fmt_duration(elapsed)} | {eta_txt}")

    def finish(self) -> None:
        secs = time.monotonic() - self.started
        _state.setdefault("stages", {})[self.stage] = {"done": self.done, "total": self.total,
                                        "seconds": round(secs, 1)}
        _state.update(stage=None, item=None, done=None, total=None, eta_seconds=None, eta_at=None)
        _save()
        if self.done:
            _emit(f"[{self.stage}] done: {self.done} in {fmt_duration(secs)} "
                  f"({fmt_duration(secs / self.done)} each)")


def track(stage: str, items: Iterable[T], *, name: Callable[[T], str] = str) -> Iterator[T]:
    """Yield items while recording progress. Works with `continue` / early `break`."""
    items = list(items)
    st = _Stage(stage, len(items))
    if items:
        est = st.eta()
        _emit(f"[{stage}] {len(items)} to do" +
              (f", estimated {fmt_duration(est)} (speed of last run)" if est else ""))
    try:
        for it in items:
            try:
                label = name(it)
            except Exception:
                label = "?"
            st.publish(label)
            yield it
            st.done += 1
    finally:
        st.finish()
