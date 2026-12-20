from datetime import datetime, timedelta, timezone

import pytest

from core import db
from core.lock import AlreadyRunning, CategoryLock, is_locked
from jobs import scheduler


@pytest.fixture
def eng(tmp_path, monkeypatch):
    e = db.get_engine(f"sqlite:///{tmp_path / 's.db'}")
    db.init_db(e)
    monkeypatch.setattr("core.lock.LOCK_DIR", tmp_path / "locks")
    return e


NOW = datetime(2026, 12, 19, 3, 5, tzinfo=timezone.utc)


def test_due_rules(eng, monkeypatch):
    monkeypatch.setenv("SCHEDULE_MOBILE", "0 3 */3 * *")      # fires 2026-12-19 03:00
    assert scheduler.is_due("mobile", NOW, eng)               # first run, fire 5 min ago
    assert not scheduler.is_due("mobile", NOW + timedelta(hours=5), eng)   # too old for a first run
    rid = db.start_run("mobile", "run", "cron", engine=eng)
    db.finish_run(rid, db.RUN_OK, engine=eng)
    with eng.begin() as c:                                    # pretend it started at NOW
        c.execute(db.ingest_runs.update().where(db.ingest_runs.c.id == rid).values(started_at=NOW))
    assert not scheduler.is_due("mobile", NOW + timedelta(minutes=10), eng)  # already ran
    assert scheduler.is_due("mobile", NOW + timedelta(days=3), eng)          # next fire
    monkeypatch.delenv("SCHEDULE_MOBILE")
    assert not scheduler.is_due("mobile", NOW + timedelta(days=3), eng)      # not scheduled


def test_manual_runs_do_not_count_and_each_category_has_its_own_env(eng, monkeypatch):
    monkeypatch.setenv("SCHEDULE_MOBILE", "0 3 * * *")
    db.finish_run(db.start_run("mobile", "run", "manual", engine=eng), db.RUN_OK, engine=eng)
    assert scheduler.is_due("mobile", NOW, eng)                # a hand-started run is not the schedule
    monkeypatch.delenv("SCHEDULE_TV", raising=False)
    assert scheduler.expression("tv") is None                 # TV has its own (unset) variable


def test_tick_launches_due_and_skips_locked(eng, monkeypatch):
    monkeypatch.setenv("SCHEDULE_MOBILE", "0 3 */3 * *")
    started = []
    assert scheduler.tick(NOW, engine=eng, launcher=lambda c: started.append(c) or 1) == ["mobile"]
    with CategoryLock("mobile"):
        assert is_locked("mobile")
        assert scheduler.tick(NOW, engine=eng, launcher=lambda c: started.append(c) or 1) == []
    assert started == ["mobile"]


def test_lock_blocks_second_run_and_stale_runs_are_closed(eng):
    with CategoryLock("mobile"):
        with pytest.raises(AlreadyRunning):
            CategoryLock("mobile").acquire()
    rid = db.start_run("mobile", "run", "cron", engine=eng)      # process died mid-run
    assert scheduler.mark_stale_runs("mobile", eng) == 1
    r = db.list_runs("mobile", engine=eng)[0]
    assert r["id"] == rid and r["status"] == db.RUN_FAILED and "unexpectedly" in r["error"]


def test_run_command_refuses_while_locked(eng, monkeypatch):
    from jobs import run
    monkeypatch.setattr(db, "get_engine", lambda url=None: eng)
    with CategoryLock("mobile"):
        assert run.main(["validate", "--category", "mobile"]) == 3
