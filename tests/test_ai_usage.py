"""Every AI request is recorded (ok and failed) and summarised for the dashboard."""
from datetime import datetime

from core import ai_usage, db
from imagevision import report_usage, usage_purpose


def test_calls_recorded_and_summarised(tmp_path, monkeypatch):
    e = db.get_engine(f"sqlite:///{tmp_path / 'a.db'}")
    db.init_db(e)
    run = db.start_run("mobile", "run", "manual", engine=e)
    ai_usage.start_recording(run, engine=e)
    try:
        with usage_purpose("image check"):
            report_usage(kind="vision", provider="g", model="gemini-3.5-flash", images=8, ok=True,
                         input_tokens=9000, output_tokens=300)
            report_usage(kind="vision", provider="g", model="gemini-3.5-flash", images=8, ok=False,
                         status=429, error="quota per day")
        report_usage(kind="text", provider="o", model="gpt-4.1-mini", purpose="spec cleaning",
                     ok=True, input_tokens=1_000_000, output_tokens=0)
    finally:
        ai_usage.stop_recording()
    report_usage(kind="text", model="x", ok=True)          # not recording: ignored

    monkeypatch.setattr(ai_usage, "_prices", lambda: {"currency": "USD", "models": {
        "gemini-3.5-flash": {"free_requests_per_day": 20},
        "gpt-4.1-mini": {"input_per_million": 0.4, "output_per_million": 1.6}}})
    s = ai_usage.summary(engine=e)
    t = s["today"]
    assert (t["calls"], t["ok"], t["failed"], t["limit_hits"]) == (3, 2, 1, 1)
    assert t["by_purpose"]["image check"] == {"calls": 2, "failed": 1}
    assert t["by_purpose"]["spec cleaning"]["calls"] == 1
    assert t["cost"] == 0.4                                  # 1M input tokens of gpt-4.1-mini
    assert {"model": "gemini-3.5-flash", "limit": 20, "used": 2} in s["daily_limits"]
    assert s["by_run"] == {run: 3} and db.ai_calls_by_run([run], engine=e) == {run: 3}
    assert s["days"][-1]["date"] == datetime.now().date().isoformat() and s["days"][-1]["calls"] == 3


def test_vision_client_reports_failures(monkeypatch):
    import httpx
    from imagevision import Provider, VisionClient, VisionUnavailable, add_usage_listener, remove_usage_listener
    seen = []
    fn = add_usage_listener(seen.append)
    try:
        def handler(req):
            return httpx.Response(429, json={"error": {"message": "quota per day"}})
        v = VisionClient([Provider("https://x.test/v1", "m", "k")], retries=0, delay=0,
                         http_client=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
        with usage_purpose("image check"):
            try:
                v.ask_json("s", "t", [])
            except VisionUnavailable:
                pass
    finally:
        remove_usage_listener(fn)
    assert seen and seen[0]["ok"] is False and seen[0]["status"] == 429 and seen[0]["purpose"] == "image check"
