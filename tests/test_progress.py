"""Live progress + ETA written to the run row and printed."""
import pytest
from sqlalchemy import text

from core import db, progress


@pytest.fixture
def engine(tmp_path):
    eng = db.get_engine(f"sqlite:///{tmp_path / 't.db'}")
    db.init_db(eng)
    yield eng
    progress.set_run(None)


def run_row(engine, run_id):
    return next(r for r in db.list_runs(engine=engine) if r["id"] == run_id)


def test_track_records_progress_and_eta(engine, capsys, monkeypatch):
    now = [0.0]                                   # each item takes 10 s
    monkeypatch.setattr(progress.time, "monotonic", lambda: now[0])
    rid = db.start_run("mobile", "push", engine=engine)
    progress.set_run(rid, engine=engine)
    seen = []
    for name in progress.track("push", ["A", "B", "C"]):
        if name == "B":
            pg = run_row(engine, rid)["progress"]
            seen.append((pg["stage"], pg["done"], pg["total"], pg["item"], pg["eta_seconds"]))
        now[0] += 10
    # while on B: 1 done in 10 s -> 2 left x 10 s
    assert seen == [("push", 1, 3, "B", 20.0)]
    pg = run_row(engine, rid)["progress"]
    assert pg["stage"] is None and pg["stages"]["push"] == {"done": 3, "total": 3, "seconds": 30.0}
    out = capsys.readouterr().out
    assert "[push] 3 to do" in out and "[push] 2/3 B" in out and "ETA 20s" in out
    assert "[push] done: 3 in 30s (10s each)" in out


def test_first_eta_uses_last_runs_speed(engine, capsys):
    old = db.start_run("mobile", "push", engine=engine)
    db.update_run_progress(old, {"stages": {"push": {"done": 4, "total": 4, "seconds": 120.0}}},
                           engine=engine)
    db.finish_run(old, db.RUN_OK, engine=engine)
    # finish_run keeps the progress column
    assert run_row(engine, old)["progress"]["stages"]["push"]["seconds"] == 120.0
    rid = db.start_run("mobile", "push", engine=engine)
    progress.set_run(rid, engine=engine)
    it = progress.track("push", ["A", "B"])
    next(it)
    pg = run_row(engine, rid)["progress"]
    assert pg["eta_seconds"] == pytest.approx(60.0, abs=1) and pg["eta_source"] == "last run"
    assert "estimated 1m 00s (speed of last run)" in capsys.readouterr().out
    it.close()


def test_break_and_no_run_attached(capsys):
    progress.set_run(None)
    for x in progress.track("clean", [1, 2, 3], name=lambda v: f"item{v}"):
        if x == 2:
            break
    assert progress.state()["stages"]["clean"]["done"] == 1


def test_init_db_adds_new_columns_to_old_tables(tmp_path):
    eng = db.get_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with eng.begin() as c:     # an ingest_runs table from before the progress column
        c.execute(text("CREATE TABLE ingest_runs (id INTEGER PRIMARY KEY, category VARCHAR(50) NOT NULL, "
                       "kind VARCHAR(30) NOT NULL, trigger VARCHAR(30) NOT NULL, status VARCHAR(20) NOT NULL, "
                       "started_at DATETIME NOT NULL, finished_at DATETIME, summary JSON, alerts JSON, error TEXT)"))
    db.init_db(eng)
    rid = db.start_run("mobile", "run", engine=eng)
    db.update_run_progress(rid, {"stage": "raw"}, engine=eng)
    assert run_row(eng, rid)["progress"] == {"stage": "raw"}


def test_fmt_duration():
    f = progress.fmt_duration
    assert (f(None), f(5), f(65), f(3725)) == ("?", "5s", "1m 05s", "1h 02m")
