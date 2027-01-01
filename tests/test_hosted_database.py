import sqlite3

import pytest

from app.transit.database import connect_timetable
from app.transit.planner import Planner


def test_hosted_snapshot_opens_without_writes_or_migrations(tmp_path, monkeypatch):
    path = tmp_path / "timetable snapshot.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE stops (stop_id TEXT PRIMARY KEY, name TEXT)")
        db.execute("INSERT INTO stops VALUES ('a', 'Alpha')")
    before = path.stat().st_mtime_ns
    monkeypatch.setenv("BMTC_IMMUTABLE_DATABASE", "1")
    Planner(str(path))
    with connect_timetable(str(path)) as db:
        assert db.execute("SELECT name FROM stops").fetchone() == ("Alpha",)
        with pytest.raises(sqlite3.OperationalError):
            db.execute("INSERT INTO stops VALUES ('b', 'Beta')")
    assert path.stat().st_mtime_ns == before
    assert not (tmp_path / "timetable snapshot.sqlite-wal").exists()
