"""2026-12-17: flight_events retention -- offload is verified before any delete; the run has a budget; the skill has a
real timeout and runs in the maintenance window. Synthetic rows only (no real flight identifiers)."""
from __future__ import annotations

import gzip
import io
import json
import os
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("NEXTCLOUD_ADMIN_USER", "corporatetraveldc")

from poller.skills import flight_events_cleanup as fc  # noqa: E402


class FakeDB:
    def __init__(self, n):
        self.rows = [{"flight_id": f"gufi-{i}", "callsign": "QQQ123", "raw_json": "{}"} for i in range(n)]
        self.deleted: list[str] = []

    def export_old_flight_events(self, cutoff_days, limit):
        assert cutoff_days == 30
        return [r for r in self.rows if r["flight_id"] not in self.deleted][:limit]

    def delete_flight_events_by_id(self, ids):
        self.deleted += ids
        return len(ids)


class FakeDav:
    def __init__(self, corrupt=False, fail_put=False):
        self.store: dict[str, bytes] = {}
        self.corrupt, self.fail_put = corrupt, fail_put

    def put_create_only(self, path, data, content_type=""):
        if self.fail_put:
            raise OSError("synthetic upload failure")
        assert path not in self.store, "never overwrite an archive"
        self.store[path] = data[:-1] if self.corrupt else data
        return 201

    def get(self, path):
        return self.store.get(path)


def _setup(monkeypatch, n, **dav):
    db, w = FakeDB(n), FakeDav(**dav)
    monkeypatch.setattr(fc, "db", db)
    monkeypatch.setattr(fc, "webdav_client", w)
    monkeypatch.setattr(fc, "BATCH_SIZE", 10)
    return db, w


def _rows_in(blob: bytes) -> list[dict]:
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        member = tar.getmembers()[0]
        data = gzip.decompress(tar.extractfile(member).read())
    return [json.loads(l) for l in data.decode().splitlines()]


def test_every_deleted_row_is_in_a_verified_archive(monkeypatch):
    db, w = _setup(monkeypatch, 25)
    res = fc.run(budget_s=60)
    assert res == {"archived": 25, "bytes": res["bytes"], "batches": 3, "budget_stop": False}
    archived = [r["flight_id"] for blob in w.store.values() for r in _rows_in(blob)]
    assert sorted(archived) == sorted(db.deleted) and len(db.deleted) == 25


def test_a_bad_read_back_deletes_nothing(monkeypatch):
    db, _ = _setup(monkeypatch, 25, corrupt=True)
    assert fc.run(budget_s=60)["archived"] == 0
    assert db.deleted == []


def test_a_failed_upload_deletes_nothing(monkeypatch):
    db, _ = _setup(monkeypatch, 25, fail_put=True)
    assert fc.run(budget_s=60)["archived"] == 0
    assert db.deleted == []


def test_budget_stops_between_batches(monkeypatch):
    db, w = _setup(monkeypatch, 25)
    res = fc.run(budget_s=0)
    assert res["budget_stop"] and res["archived"] == 0 and db.deleted == [] and w.store == {}


def test_schedule_gives_the_skill_a_real_timeout_and_the_window():
    src = (ROOT / "src/poller/main.py").read_text()
    line = src.split('"name": "flight-cleanup"', 1)[1].split("}", 1)[0]
    assert '"timeout": 3600' in line and '"maintenance_only": True' in line
    assert fc.RUN_BUDGET_S < 3600 and fc.RETENTION_DAYS == 30
