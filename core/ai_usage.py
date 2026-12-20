"""Records every AI call of a pipeline run in the ai_calls table (shown on the dashboard).

The AI clients (core.ai, imagevision) report each request through imagevision's usage hook;
this module turns those reports into database rows linked to the current run.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

import yaml

from core import db
from core.config import ROOT
from imagevision import add_usage_listener, remove_usage_listener

_listener = None


def start_recording(run_id: Optional[int], *, engine=None) -> None:
    """Record AI calls from now on (one listener per process)."""
    global _listener
    stop_recording()

    def _record(event: dict) -> None:
        db.record_ai_call(event, run_id=run_id, engine=engine)

    _listener = add_usage_listener(_record)


def stop_recording() -> None:
    global _listener
    if _listener is not None:
        remove_usage_listener(_listener)
        _listener = None


# --- dashboard summary -------------------------------------------------------------
def _prices() -> dict:
    p = ROOT / "ai_prices.yaml"
    return (yaml.safe_load(p.read_text()) or {}) if p.exists() else {}


def _model_cfg(cfg: dict, model: str) -> dict:
    models = cfg.get("models") or {}
    if model in models:
        return models[model] or {}
    for name, v in models.items():          # "gemini-3.5-flash" also covers "...-preview" names
        if name and model and model.startswith(name):
            return v or {}
    return {}


def _cost(cfg: dict, model: str, tin: int, tout: int) -> Optional[float]:
    m = _model_cfg(cfg, model)
    if "input_per_million" not in m and "output_per_million" not in m:
        return None
    return (tin * float(m.get("input_per_million") or 0) + tout * float(m.get("output_per_million") or 0)) / 1e6


def summary(*, now: Optional[datetime] = None, engine=None) -> dict:
    """AI use for the dashboard: today (local day), the last 7 days, and the last 30 days."""
    cfg = _prices()
    now = (now or datetime.now()).astimezone()
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    calls = db.list_ai_calls((day0 - timedelta(days=29)).astimezone(timezone.utc), engine=engine)

    def local(c):
        t = c["created_at"]
        t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
        return t.astimezone(now.tzinfo)

    def block(rows) -> dict:
        out = {"calls": len(rows), "ok": sum(1 for c in rows if c["ok"]),
               "failed": sum(1 for c in rows if not c["ok"]),
               "limit_hits": sum(1 for c in rows if c["status"] == 429),
               "images": sum(c["images"] or 0 for c in rows),
               "input_tokens": sum(c["input_tokens"] or 0 for c in rows),
               "output_tokens": sum(c["output_tokens"] or 0 for c in rows),
               "by_purpose": {}, "by_model": {}, "cost": None}
        cost, priced = 0.0, False
        for c in rows:
            p = out["by_purpose"].setdefault(c["purpose"] or "other", {"calls": 0, "failed": 0})
            p["calls"] += 1
            p["failed"] += 0 if c["ok"] else 1
            m = out["by_model"].setdefault(c["model"] or "?", {"calls": 0, "failed": 0,
                                                              "input_tokens": 0, "output_tokens": 0})
            m["calls"] += 1
            m["failed"] += 0 if c["ok"] else 1
            m["input_tokens"] += c["input_tokens"] or 0
            m["output_tokens"] += c["output_tokens"] or 0
        for model, m in out["by_model"].items():
            cst = _cost(cfg, model, m["input_tokens"], m["output_tokens"])
            m["cost"] = cst
            if cst is not None:
                cost += cst
                priced = True
        out["cost"] = round(cost, 4) if priced else None
        return out

    today = [c for c in calls if local(c) >= day0]
    limits = []
    for model, m in (block(today)["by_model"]).items():
        lim = _model_cfg(cfg, model).get("free_requests_per_day")
        if lim:
            limits.append({"model": model, "limit": int(lim), "used": m["calls"]})
    for model, v in (cfg.get("models") or {}).items():       # show configured limits even at 0
        if (v or {}).get("free_requests_per_day") and not any(model == l["model"] or l["model"].startswith(model) for l in limits):
            limits.append({"model": model, "limit": int(v["free_requests_per_day"]), "used": 0})
    days = []
    for i in range(6, -1, -1):
        d = day0 - timedelta(days=i)
        rows = [c for c in calls if d <= local(c) < d + timedelta(days=1)]
        days.append({"date": d.date().isoformat(), "calls": len(rows),
                     "failed": sum(1 for c in rows if not c["ok"])})
    by_run: Dict[int, int] = {}
    for c in calls:
        if c["run_id"] is not None:
            by_run[c["run_id"]] = by_run.get(c["run_id"], 0) + 1
    return {"today": block(today), "last_30_days": block(calls), "days": days,
            "daily_limits": limits, "by_run": by_run, "currency": cfg.get("currency", "USD"),
            "prices_note": cfg.get("note", "")}
