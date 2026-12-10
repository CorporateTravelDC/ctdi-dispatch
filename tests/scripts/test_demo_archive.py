"""tests/scripts/test_demo_archive.py -- demo snapshots archive (2026-12-08): which days go off the box, which
are shed, and that a day is never shed before it is verified remotely or before the demo has promoted it."""
from __future__ import annotations

import datetime as dt
import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
spec = importlib.util.spec_from_file_location("demo_archive", REPO / "scripts/backup/demo_archive.py")
da = importlib.util.module_from_spec(spec)
spec.loader.exec_module(da)


def ts(s: str) -> float:
    return dt.datetime.fromisoformat(s).replace(tzinfo=dt.timezone.utc).timestamp()


def test_only_complete_unarchived_days_are_exported_oldest_first():
    local = {"2026-12-05", "2026-12-06", "2026-12-07", "2026-12-08"}
    assert da.days_to_export(local, {"2026-12-06"}, today="2026-12-08") == ["2026-12-05", "2026-12-07"]
    assert da.days_to_export({"junk", "2026-12-08"}, set(), today="2026-12-08") == []


def test_cutoff_never_passes_what_the_demo_has_promoted():
    now = ts("2026-12-09T12:00:00")
    assert da.shed_cutoff(now, 48, window_end=ts("2026-12-09T03:00:00")) == now - 48 * 3600
    assert da.shed_cutoff(now, 48, window_end=ts("2026-12-06T03:00:00")) == ts("2026-12-06T03:00:00")
    assert da.shed_cutoff(now, 48, window_end=None) == now - 7 * 86400          # unknown: keep a week


def test_only_whole_verified_days_before_the_cutoff_are_shed():
    cutoff = ts("2026-12-07T12:00:00")
    assert da.days_to_shed({"2026-12-05", "2026-12-06", "2026-12-07"}, cutoff) == ["2026-12-05", "2026-12-06"]
    assert da.days_to_shed(set(), cutoff) == []


def test_default_target_is_its_own_folder_on_the_direct_remote():
    assert da.default_target("proton:ctdi-backup-direct") == "proton:ctdi-demo-archive"


# ── 2026-12-10: the live box syncs with Proton's official Drive CLI, not an rclone remote ──────────────────────
def test_without_an_rclone_remote_the_target_is_a_proton_folder_beside_the_backup():
    assert da.default_target("", "/my-files/ctdi-backup") == "/my-files/ctdi-demo-archive"
    assert da.default_target("/srv/somewhere", "") == "/my-files/ctdi-demo-archive"
    assert da.backend("/my-files/ctdi-demo-archive") == "proton-cli"
    assert da.backend("proton:ctdi-demo-archive") == "rclone"


def test_metered_uplink_stops_the_proton_export():
    assert da.is_metered("enu1", ["enu1"]) and not da.is_metered("end0", ["enu1"]) and not da.is_metered("", ["enu1"])


def test_every_database_call_runs_without_the_statement_timeout(monkeypatch):
    seen = []
    monkeypatch.setattr(da.subprocess, "Popen", lambda argv, **kw: seen.append(argv) or None)
    da.psql("c", "SELECT 1")
    assert "PGOPTIONS=-c statement_timeout=0" in seen[0]


class FakeCli:
    """Records uploads; lists what was 'stored' with a size and sha1 (optionally wrong)."""

    def __init__(self, bad=None):
        self.stored, self.folders, self.bad = {}, [], bad

    def create_folder(self, parent, name):
        self.folders.append(f"{parent}/{name}")

    def upload(self, local, parent, size):
        data = Path(local).read_bytes()
        import hashlib
        sha1 = hashlib.sha1(data).hexdigest()
        if self.bad == "sha1":
            sha1 = "0" * 40
        self.stored[f"{parent}/{Path(local).name}"] = (len(data) - (1 if self.bad == "size" else 0), sha1)
        return True

    def list(self, parent):
        return [{"name": k.rsplit("/", 1)[1], "type": "file", "size": v[0], "sha1": v[1]}
                for k, v in self.stored.items() if k.rsplit("/", 1)[0] == parent]


def _fake_stage(monkeypatch, tmp_path, payload=b"x" * 1000):
    import hashlib
    monkeypatch.setattr(da, "STATE", tmp_path)

    def stage(day, gpg, out):
        out.write_bytes(payload)
        return 42, {"bytes": len(payload), "sha1": hashlib.sha1(payload).hexdigest(),
                    "sha256": hashlib.sha256(payload).hexdigest()}
    monkeypatch.setattr(da, "stage_day", stage)
    monkeypatch.setattr(da.ps, "node_name", lambda n: n.get("name"))
    monkeypatch.setattr(da.ps, "node_size", lambda n: n.get("size"))
    monkeypatch.setattr(da.ps, "node_sha1", lambda n: n.get("sha1"))


def test_a_day_is_verified_only_when_proton_reports_the_same_size_and_sha1(monkeypatch, tmp_path):
    _fake_stage(monkeypatch, tmp_path)
    cli = FakeCli()
    r = da.export_day_cli("2026-12-05", "/my-files/ctdi-demo-archive", None, 0, cli, set())
    assert r["hash_checked"] and r["row_count"] == 42
    assert r["remote"] == "/my-files/ctdi-demo-archive/2026-12-05/demo_snapshots-2026-12-05.copy.zst.gpg"
    assert cli.folders == ["/my-files/ctdi-demo-archive/2026-12-05"]
    assert not list((tmp_path / "stage").iterdir())                  # the staged file is gone


def test_a_wrong_size_or_sha1_fails_the_day_and_still_removes_the_staged_file(monkeypatch, tmp_path):
    import pytest
    for bad in ("size", "sha1"):
        _fake_stage(monkeypatch, tmp_path)
        with pytest.raises(RuntimeError):
            da.export_day_cli("2026-12-05", "/my-files/ctdi-demo-archive", None, 0, FakeCli(bad), set())
        assert not list((tmp_path / "stage").iterdir())


def test_preflight_refuses_a_swapped_cli_or_no_session(monkeypatch, tmp_path):
    import pytest
    cli = tmp_path / "proton-drive"
    cli.write_bytes(b"not the pinned binary")
    monkeypatch.setenv("BACKUP_PROTON_CLI", str(cli))
    monkeypatch.setenv("BACKUP_PROTON_SESSION", str(tmp_path / "none.cred"))
    with pytest.raises(SystemExit, match="SHA-512"):
        da.proton_preflight()
    monkeypatch.setenv("BACKUP_PROTON_CLI_SHA512", da.ps.sha512(cli))
    with pytest.raises(SystemExit, match="no saved Proton session"):
        da.proton_preflight()


def test_readiness_counts_verified_archive_days():
    from demo import db as demo_db

    class C:
        def execute(self, sql, *a):
            class R:
                def fetchall(self_inner):
                    return [{"day": "2026-11-01"}, {"day": "2026-11-02"}]
            return R()
    assert demo_db.archived_days(C()) == {"2026-11-01", "2026-11-02"}

    class Missing:
        def execute(self, sql, *a):
            raise RuntimeError("no such table")
    assert demo_db.archived_days(Missing()) == set()
