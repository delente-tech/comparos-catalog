"""Run history + dashboard API (served from a real local HTTP server on a temp DB)."""
import json
import threading
import urllib.request
from datetime import datetime

import pytest

from core import db
from core.schedule import schedule_info


def test_run_history(tmp_path):
    e = db.get_engine(f"sqlite:///{tmp_path / 'r.db'}")
    db.init_db(e)
    rid = db.start_run("mobile", "run", "cron", engine=e)
    assert db.list_runs("mobile", engine=e)[0]["status"] == db.RUN_RUNNING
    db.finish_run(rid, db.RUN_ALERTS, summary={"clean": {"counts": {"clean": 3}}},
                  alerts=["discovery: x returned 0"], engine=e)
    r = db.list_runs("mobile", engine=e)[0]
    assert r["status"] == "alerts" and r["trigger"] == "cron" and r["finished_at"] is not None
    assert r["summary"]["clean"]["counts"]["clean"] == 3 and r["alerts"] == ["discovery: x returned 0"]


def test_schedule_next_run(monkeypatch):
    """Schedules come only from .env (SCHEDULE_<CATEGORY>)."""
    monkeypatch.setattr("core.schedule.installed_crontab_line", lambda c="": None)
    now = datetime(2026, 12, 14, 12, 0).astimezone()
    monkeypatch.setenv("SCHEDULE_MOBILE", "0 3 */3 * *")
    info = schedule_info("mobile", now=now)
    assert info["expression"] == "0 3 */3 * *" and info["valid"] and not info["installed"]
    assert info["next_run"].startswith("2026-12-16T03:00") and info["env"] == "SCHEDULE_MOBILE"
    monkeypatch.setattr("core.schedule.installed_crontab_line",
                        lambda c="": "*/10 * * * * cd /x && python -m jobs.scheduler tick")
    monkeypatch.setenv("SCHEDULE_MOBILE", "30 2 * * *")
    info = schedule_info("mobile", now=now)
    assert info["installed"] and info["expression"] == "30 2 * * *"
    assert info["next_run"].startswith("2026-12-15T02:30")
    monkeypatch.delenv("SCHEDULE_MOBILE")
    info = schedule_info("mobile", now=now)
    assert info["expression"] is None and not info["installed"] and info["next_run"] is None


@pytest.fixture
def server(tmp_path, monkeypatch):
    from http.server import ThreadingHTTPServer
    from jobs import dashboard
    e = db.get_engine(f"sqlite:///{tmp_path / 'd.db'}")
    db.init_db(e)
    monkeypatch.setattr(db, "get_engine", lambda url=None: e)
    monkeypatch.setattr("core.schedule.installed_crontab_line", lambda c="": None)
    monkeypatch.setenv("SCHEDULE_MOBILE", "0 3 */3 * *")
    rid, _ = db.upsert_discovered(category="mobile", source="91mobiles_latest", brand="vivo",
                                  model_name="vivo X500 <script>", engine=e)
    db.set_status(rid, db.CLEAN, clean_data={"specs": {"battery": {"batteryCapacity": {"value": "7500", "unit": "mAh"}}},
                                             "images": ["https://i/1.jpg"], "launch_price": 99999}, engine=e)
    db.upsert_discovered(category="mobile", source="91mobiles_upcoming", brand="OPPO", model_name="OPPO Find X11", engine=e)
    run = db.start_run("mobile", "run", engine=e)
    db.finish_run(run, db.RUN_OK, summary={}, engine=e)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def get(url):
    with urllib.request.urlopen(url) as r:
        return r.status, r.headers.get("Content-Type"), r.read()


def test_dashboard_api(server):
    code, ctype, body = get(server + "/")          # redirected to /mobiles (only category)
    assert code == 200 and ctype.startswith("text/html") and b"Product tracker" in body
    s = json.loads(get(server + "/api/summary")[2])
    mob = next(c for c in s["categories"] if c["name"] == "mobile")
    assert mob["counts"] == {"clean": 1, "discovered": 1}
    assert mob["last_run"]["status"] == "ok" and mob["schedule"]["next_run"]
    assert s["setup"]["database"] == "sqlite"
    rows = json.loads(get(server + "/api/products?category=mobile&status=clean")[2])
    assert len(rows) == 1 and rows[0]["keys_filled"] == 1 and rows[0]["price"] == 99999
    assert json.loads(get(server + "/api/products?category=mobile&q=OPPO")[2])[0]["model_name"] == "OPPO Find X11"
    p = json.loads(get(server + f"/api/product/{rows[0]['id']}")[2])
    assert p["clean_data"]["specs"]["battery"]["batteryCapacity"]["value"] == "7500"
    with pytest.raises(urllib.error.HTTPError) as e:
        get(server + "/api/product/999")
    assert e.value.code == 404


def test_dashboard_is_read_only(server):
    req = urllib.request.Request(server + "/api/summary", method="POST", data=b"{}")
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 501
