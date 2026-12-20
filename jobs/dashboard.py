"""Read-only pipeline dashboard.

    python -m jobs.dashboard                  # http://127.0.0.1:8765
    python -m jobs.dashboard --port 9000 --host 0.0.0.0   # expose on a server (put auth in front!)

Pages/API (GET only):
    /                         list of categories (goes straight to the only one)
    /mobiles                  one category's dashboard (dashboard/index.html); the path is
                              `dashboard_path` in categories/<name>/config.yaml, else its cms_category
    /api/categories           [{name, path, title}]
    /api/summary?category=mobile   one category (all of them without ?category)
    /api/products?category=mobile&status=clean&q=vivo&limit=500
    /api/product/<id>         one product with raw and clean data
"""
from __future__ import annotations

import argparse
from typing import Optional
import json
import os
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import or_, select  # noqa: E402

from core import db  # noqa: E402
from core.config import settings  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "dashboard" / "index.html"
STALE_RUN_HOURS = 6

# Pipeline order, for the funnel.
STATUS_ORDER = [db.DISCOVERED, db.NEW, db.EXISTS, db.NEEDS_UPDATE, db.RAW, db.CLEAN,
                db.PUBLISHED, db.NEEDS_REVIEW, db.FAILED]


def iso(dt):
    if dt is None:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:            # SQLite stores UTC without tz
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    return str(dt)


def categories() -> list:
    base = ROOT / "categories"
    return sorted(p.name for p in base.iterdir() if (p / "config.yaml").exists())


def category_pages() -> list:
    """[{name: "mobile", path: "mobiles", title: "Mobiles"}] - one dashboard page each."""
    import yaml
    out = []
    for cat in categories():
        cfg = yaml.safe_load((ROOT / "categories" / cat / "config.yaml").read_text()) or {}
        path = str(cfg.get("dashboard_path") or cfg.get("cms_category") or cat + "s").strip("/")
        out.append({"name": cat, "path": path,
                    "title": cfg.get("dashboard_title") or path.replace("-", " ").title()})
    return out


def home_page(pages: list) -> bytes:
    from html import escape
    items = "".join(f'<li><a href="/{escape(p["path"])}">{escape(p["title"])}</a></li>' for p in pages)
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>Product tracker</title><style>body{{font:15px/1.5 -apple-system,Segoe UI,Roboto,'
            f'sans-serif;max-width:640px;margin:40px auto;padding:0 20px}}a{{color:#2f5bd3}}</style></head>'
            f'<body><h1>Product tracker</h1><p>Pick a category:</p><ul>{items}</ul></body></html>').encode()


def run_json(r) -> dict:
    d = dict(r)
    started, finished = d["started_at"], d["finished_at"]
    if started is not None and started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    if finished is not None and finished.tzinfo is None:
        finished = finished.replace(tzinfo=timezone.utc)
    d["duration_s"] = round((finished - started).total_seconds(), 1) if finished else None
    d["stale"] = (d["status"] == db.RUN_RUNNING and started is not None and
                  (datetime.now(timezone.utc) - started).total_seconds() > STALE_RUN_HOURS * 3600)
    d["started_at"], d["finished_at"] = iso(d["started_at"]), iso(d["finished_at"])
    return d


def summary(only: str = None) -> dict:
    from core.schedule import schedule_info
    out = []
    for cat in categories():
        if only and cat != only:
            continue
        runs = [run_json(r) for r in db.list_runs(cat, limit=15)]
        ai_by_run = db.ai_calls_by_run([r["id"] for r in runs])
        for r in runs:
            r["ai_calls"] = ai_by_run.get(r["id"], 0)
        current = next((r for r in runs if r["status"] == db.RUN_RUNNING and not r["stale"]), None)
        finished = [r for r in runs if r["status"] != db.RUN_RUNNING]
        last_full = next((r for r in finished if r["kind"] == "run"), None)
        pushed = [r["id"] for r in db.list_by_status(cat, [db.PUBLISHED])]
        imgs = db.image_summary(pushed) if pushed else {}
        out.append({
            "name": cat,
            "images": {
                "pushed": len(pushed),
                "images_left": sum(1 for pid in pushed
                                   if imgs.get(pid, {}).get("ok", 0) > imgs.get(pid, {}).get("uploaded", 0)),
                "command": f"python -m jobs.run images --category {cat}",
            },
            "counts": db.status_counts(cat),
            "schedule": schedule_info(cat),
            "current_run": current,
            "last_run": finished[0] if finished else None,
            "last_full_run": last_full,
            "runs": runs,
        })
    return {
        "generated_at": datetime.now().astimezone().isoformat(),
        "status_order": STATUS_ORDER,
        "setup": {
            "database": settings.database_url.split("://")[0],
            "cms_configured": bool(settings.api_base_url),
            "ai_configured": bool(os.getenv("AI_API_KEY", "").strip()),
            "ai_model": settings.ai_model or None,
        },
        "categories": out,
        "pages": category_pages(),
        "ai_use": _ai_use(),
    }


def _ai_use() -> dict:
    """AI calls per day / step / model, from ai_calls (recorded by every pipeline run)."""
    try:
        from core import ai_usage
        return ai_usage.summary()
    except Exception as e:                 # never break the dashboard over the AI panel
        return {"error": str(e)[:200]}


def _row_json(r, full=False) -> dict:
    clean = r["clean_data"] or {}
    raw = r["raw_data"] or {}
    specs = clean.get("specs") or {}
    d = {
        "id": r["id"], "category": r["category"], "brand": r["brand"], "model_name": r["model_name"],
        "status": r["status"], "launch_status": r["launch_status"],
        "launch_date": iso(r["launch_date"]), "source": r["source"], "source_url": r["source_url"],
        "cms_product_id": r["cms_product_id"], "ai_provider": r["ai_provider"],
        "error_message": r["error_message"], "created_at": iso(r["created_at"]),
        "updated_at": iso(r["updated_at"]),
        "keys_filled": sum(len(v) for v in specs.values()) if specs else None,
        "raw_rows": raw.get("row_count"),
        "spec_source": clean.get("source") or raw.get("source"),
        "images": len(clean.get("images") or raw.get("images") or []),
        "price": clean.get("launch_price") or raw.get("launch_price"),
    }
    if full:
        d["clean_data"], d["raw_data"] = clean or None, raw or None
        d["image_rows"] = [{
            k: im[k] for k in ("id", "position", "source_url", "check_status", "check_reason",
                               "kind", "colour", "colour_suggested", "view", "hexacode", "role",
                               "upload_status", "gallery_id", "gallery_url", "error")}
            for im in db.list_images(r["id"])]
    return d


def products(category: str, status=None, q=None, limit=500) -> list:
    t = db.product_ingest
    qry = select(t).where(t.c.category == category).order_by(t.c.updated_at.desc(), t.c.id.desc())
    if status:
        qry = qry.where(t.c.status.in_(status.split(",")))
    if q:
        like = f"%{q.lower()}%"
        qry = qry.where(or_(t.c.model_name.ilike(like), t.c.brand.ilike(like),
                            t.c.error_message.ilike(like)))
    qry = qry.limit(max(1, min(int(limit), 2000)))
    with db.get_engine().connect() as conn:
        return [_row_json(r) for r in conn.execute(qry).mappings()]


def product(pid: int):
    r = db.get(pid)
    return _row_json(r, full=True) if r else None


class Handler(BaseHTTPRequestHandler):
    server_version = "IngestDashboard/1"

    def log_message(self, fmt, *args):  # quieter console
        if os.getenv("DASHBOARD_LOG"):
            super().log_message(fmt, *args)

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, code=200) -> None:
        self._send(code, json.dumps(data, default=iso).encode(), "application/json")

    def do_GET(self):  # noqa: N802
        url = urlsplit(self.path)
        qs = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            pages = category_pages()
            path = url.path.strip("/")
            if path in ("", "index.html"):
                if len(pages) == 1:                  # only one category: go straight there
                    self.send_response(302)
                    self.send_header("Location", "/" + pages[0]["path"])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                return self._send(200, home_page(pages), "text/html; charset=utf-8")
            if any(path == p["path"] for p in pages):
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if url.path == "/api/categories":
                return self._json(pages)
            if url.path == "/api/summary":
                return self._json(summary(qs.get("category")))
            if url.path == "/api/products":
                cat = qs.get("category") or (categories() or [""])[0]
                return self._json(products(cat, qs.get("status"), qs.get("q"), qs.get("limit", 500)))
            if url.path.startswith("/api/product/"):
                tail = url.path.rsplit("/", 1)[-1]
                if not tail.isdigit():
                    return self._json({"error": "bad id"}, 400)
                p = product(int(tail))
                return self._json(p) if p else self._json({"error": "not found"}, 404)
            return self._json({"error": "not found"}, 404)
        except Exception as e:  # keep the server up; show the error in the page
            return self._json({"error": f"{type(e).__name__}: {e}"}, 500)


def start_in_background(host: str = "127.0.0.1", port: Optional[int] = None):
    """Serve the dashboard on a background thread (used by `jobs.run ... --dashboard`).
    Returns (url, started): started is False when the port is already taken, which
    normally means a dashboard is already running there."""
    import threading
    port = port or int(os.getenv("DASHBOARD_PORT", "8765"))
    pages = category_pages()
    url = f"http://{host}:{port}/{pages[0]['path'] if pages else ''}"
    db.init_db()
    try:
        srv = ThreadingHTTPServer((host, port), Handler)
    except OSError:
        return url, False
    threading.Thread(target=srv.serve_forever, daemon=True, name="dashboard").start()
    return url, True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="compares-ingest-dashboard")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.getenv("DASHBOARD_PORT", "8765")))
    a = ap.parse_args(argv)
    db.init_db()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    for p in category_pages():
        print(f"{p['title']} dashboard: http://{a.host}:{a.port}/{p['path']}")
    print("(read-only, Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
