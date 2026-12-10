#!/usr/bin/env python3
"""scripts/backup/demo_archive.py -- demo snapshots off the box by UTC day, then 48 h kept locally (2026-12-08).

Why: demo_snapshots holds ~27 GB of the dispatch database and is left out of the nightly direct backup
(BACKUP_EXCLUDE_TABLE_DATA, 2026-11-26), so it existed only on the NVMe at 94 % full. This exports each complete
UTC day, compressed and encrypted to the operator's backup key, to its own Proton folder, verifies the remote
copy, records it in demo_archive_days (pg_schema/0099), and only then deletes that day's rows locally.

  demo_archive.py run [--dry-run] [--compact] [--max-days N]
      export every complete UTC day not yet verified, oldest first (one at a time, behind the load gate); then
      shed verified days older than the cutoff; then VACUUM (--compact: VACUUM FULL, run by the relay with the
      recorder stopped, to hand the space back to the disk).
  demo_archive.py restore FROM_DAY TO_DAY
      download, decrypt (needs the operator's private key: run it yourself), and load those days back into
      demo_snapshots, so `scripts/scrub-demo-source.py --backfill` can rebuild a window. The next run sheds them
      again; their archive rows stay verified.

The shed cutoff is the earlier of now - DEMO_ARCHIVE_KEEP_HOURS (48) and the demo instance's own window_end
(what scrub-demo-source has already promoted), so rows the demo has not taken yet are never deleted.

Two ways off the box (2026-12-10: the first live run found no rclone remote -- the nightly backup moved to Proton's
official Drive CLI on 11-25, scripts/backup/proton_sync.py):
  * a target "remote:path" goes through rclone (the original path: streamed, size + sha1 checked);
  * otherwise (the default) the target is a Proton Drive folder, /my-files/ctdi-demo-archive beside the backup's
    own folder: each day is staged to a local file (compressed, encrypted), uploaded with the same pinned CLI,
    session and lock as the nightly backup (never at the same time as it), its size and sha1 checked against what
    Proton recorded, and only then recorded as verified; the staged file is deleted either way. Proton is
    append-only: uploads add a revision, never replace or trash. A metered uplink (NET_METERED_IFACES) stops it.
Database calls run with statement_timeout off (the 12-10 compaction was cancelled by the role's default timeout).
Settings (dispatch.env, parsed, never sourced): DEMO_ARCHIVE_TARGET, DEMO_ARCHIVE_KEEP_HOURS,
BACKUP_DIRECT_GPG_RECIPIENT, BACKUP_DIRECT_GPG_PUBKEY, BACKUP_BWLIMIT_SOFT_MB; rclone: BACKUP_TARGET_DIRECT,
BACKUP_RCLONE_CONFIG; Proton: BACKUP_PROTON_REMOTE, BACKUP_PROTON_CLI, BACKUP_PROTON_CLI_SHA512,
BACKUP_PROTON_SESSION, NET_METERED_IFACES. Counts, sizes and hashes only in the output; never row content.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
TAP = HERE / "stream_tap.py"
LEDGER = HERE / "backup_ledger.py"
ENV_FILE = Path(os.environ.get("CTDC_ENV_FILE", "/etc/corporatetraveldc/dispatch.env"))
STATE = Path.home() / ".local/state/ctdc-backup/demo-archive"
PG, PG_DEMO = "corporatetraveldc-pgsql", "corporatetraveldc-pgsql-demo"
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
BACKUP_STATE = Path.home() / ".local/state/ctdc-backup"
CLI_SHA512_DEFAULT = "c8d5a6b174e57f06d05cb5483400b9963faf58e743b6b33706bb73ecff718047ffce6b439994255b94b5b226b90d2e91bef7418ec96c1c3f5d8bf39b6cd01321"


# -- pure logic (tested) -------------------------------------------------------------------------------------
def days_to_export(local_days: set[str], verified: set[str], today: str) -> list[str]:
    """Complete UTC days (before today) present locally and not yet verified off the box, oldest first."""
    return sorted(d for d in local_days if DAY_RE.match(d) and d < today and d not in verified)


def shed_cutoff(now: float, keep_hours: float, window_end: float | None) -> float:
    """Rows at or after this instant stay. Never later than what the demo has promoted (window_end)."""
    cut = now - keep_hours * 3600
    return min(cut, window_end) if window_end is not None else min(cut, now - 7 * 86400)


def days_to_shed(verified_unshed: set[str], cutoff: float) -> list[str]:
    """Verified days that end at or before the cutoff (a day is shed whole, never in part)."""
    out = []
    for d in sorted(verified_unshed):
        end = dt.datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc) + dt.timedelta(days=1)
        if end.timestamp() <= cutoff:
            out.append(d)
    return out


def default_target(direct_target: str, proton_remote: str = "") -> str:
    """An rclone remote when BACKUP_TARGET_DIRECT names one; else the Proton Drive folder beside the backup's own."""
    if ":" in direct_target and not direct_target.startswith("/"):
        return f"{direct_target.split(':', 1)[0]}:ctdi-demo-archive"
    base = (proton_remote or "/my-files/ctdi-backup").rstrip("/")
    return posixpath.join(posixpath.dirname(base) or "/", "ctdi-demo-archive")


def backend(target: str) -> str:
    return "rclone" if (":" in target and not target.startswith("/")) else "proton-cli"


def is_metered(iface: str, metered: list[str]) -> bool:
    return bool(iface) and iface in metered


# -- settings and I/O -------------------------------------------------------------------------------------------
def setting(name: str, default: str = "") -> str:
    if os.environ.get(name):
        return os.environ[name]
    try:
        for line in ENV_FILE.read_text().splitlines():
            if line.startswith(name + "="):
                return line.split("=", 1)[1]
    except OSError:
        pass
    return default


def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] [demo-archive] {msg}", flush=True)


def psql(container: str, sql: str, *, stdin=None, stdout=subprocess.PIPE) -> subprocess.Popen:
    # statement_timeout off for this batch tool: a day's COPY and VACUUM FULL legitimately run for minutes
    return subprocess.Popen(
        ["podman", "exec", "-i", "-e", "PGOPTIONS=-c statement_timeout=0", container, "sh", "-c",
         'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -X -q -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" '
         '-d "$POSTGRES_DB" -c "$0"', sql],
        stdin=stdin if stdin is not None else subprocess.DEVNULL, stdout=stdout, stderr=subprocess.PIPE)


def query(container: str, sql: str, timeout: float | None = 600) -> str:
    p = psql(container, sql)
    out, err = p.communicate(timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"psql on {container} failed: {err.decode()[:200]}")
    return out.decode().strip()


def wait_load() -> None:
    subprocess.run(["bash", str(REPO / "scripts/relay-wait-load.sh")], stdin=subprocess.DEVNULL, check=False)


def ledger(data: dict) -> None:
    subprocess.run([sys.executable, str(LEDGER), "append", "note", "--json", json.dumps({"mode": "demo-archive", **data})],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=False)


class Gpg:
    """A throwaway keyring holding only the recipient's PUBLIC key (the box never holds the private key)."""

    def __init__(self, recipient: str, pubkey: Path):
        if not re.fullmatch(r"[0-9A-Fa-f]{40}", recipient or ""):
            raise SystemExit("BACKUP_DIRECT_GPG_RECIPIENT must be a 40-hex key fingerprint")
        self.home = tempfile.mkdtemp(prefix="gpg.", dir=STATE)
        os.chmod(self.home, 0o700)
        self.base = ["gpg", "--homedir", self.home, "--batch", "--no-tty", "--no-autostart", "--quiet"]
        subprocess.run(self.base + ["--import", str(pubkey)], check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.recipient = recipient

    def encrypt_cmd(self) -> list[str]:
        return self.base + ["--trust-model", "always", "--compress-algo", "none", "--encrypt",
                            "--recipient", self.recipient, "--output", "-"]

    def close(self) -> None:
        shutil.rmtree(self.home, ignore_errors=True)


def rclone(*args: str) -> list[str]:
    return ["podman", "unshare", "rclone", "--config", setting("BACKUP_RCLONE_CONFIG",
                                                                str(Path.home() / ".config/rclone/rclone.conf")), *args]


def export_day(day: str, target: str, gpg: Gpg, bw: str) -> dict:
    """COPY one day (binary) -> zstd -> gpg -> tap -> rclone rcat; then check the remote size (+ sha1)."""
    nxt = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat()
    rows = int(query(PG, f"SELECT count(*) FROM demo_snapshots WHERE captured_at >= '{day}' AND captured_at < '{nxt}'"))
    name = f"demo_snapshots-{day}.copy.zst.gpg"
    remote = f"{target}/{day}/{name}"
    meta = STATE / f"{day}.json"
    copy_sql = (r"\copy (SELECT id, endpoint, captured_at, payload, payload_hash, compressed FROM demo_snapshots "
                f"WHERE captured_at >= '{day}' AND captured_at < '{nxt}' ORDER BY id) TO STDOUT WITH (FORMAT binary)")
    src = psql(PG, copy_sql)
    zst = subprocess.Popen(["zstd", "-q", "-T1", "-6"], stdin=src.stdout, stdout=subprocess.PIPE)
    enc = subprocess.Popen(gpg.encrypt_cmd(), stdin=zst.stdout, stdout=subprocess.PIPE)
    tap = subprocess.Popen([sys.executable, str(TAP), str(meta)], stdin=enc.stdout, stdout=subprocess.PIPE)
    up = subprocess.Popen(rclone("rcat", "--bwlimit", f"{bw}M", "--protondrive-replace-existing-draft", remote),
                          stdin=tap.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    for p in (src, zst, enc, tap):
        p.stdout.close()
    _, uerr = up.communicate()
    rcs = [p.wait() for p in (src, zst, enc, tap)] + [up.returncode]
    if any(rcs):
        raise RuntimeError(f"export {day} failed (rc {rcs}); {uerr.decode()[-200:]}")
    m = json.loads(meta.read_text())
    ls = subprocess.run(rclone("lsjson", "--hash", remote), capture_output=True, stdin=subprocess.DEVNULL, timeout=300)
    items = json.loads(ls.stdout or b"[]") if ls.returncode == 0 else []
    if len(items) != 1 or int(items[0].get("Size", -1)) != m["bytes"]:
        raise RuntimeError(f"remote check {day}: size does not match")
    h = (items[0].get("Hashes") or {}).get("sha1")
    if h and h.lower() != m["sha1"]:
        raise RuntimeError(f"remote check {day}: sha1 does not match")
    return {"day": day, "row_count": rows, "bytes": m["bytes"], "sha256": m["sha256"], "sha1": m["sha1"],
            "remote": remote, "hash_checked": bool(h)}


sys.path.insert(0, str(HERE))
import proton_sync as ps  # noqa: E402  (the nightly backup's own Proton CLI wrapper: pinned binary, never replace)


class ProtonCli(ps.Cli):
    """proton_sync.Cli run the way the nightly backup runs it: inside `podman unshare`, session in a RAM folder."""

    def __init__(self, path: str, cache_dir: str):
        super().__init__(path)
        self.cache_dir = cache_dir

    def run(self, args, timeout: float = 300):
        return subprocess.run(["podman", "unshare", "env", "PROTON_DRIVE_CREDENTIALS_STORE=unsafe_file",
                               f"PROTON_DRIVE_CACHE_DIR={self.cache_dir}", self.path, *args],
                              capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)


def stage_day(day: str, gpg: Gpg, out: Path) -> tuple[int, dict]:
    """COPY one day (binary) -> zstd -> gpg -> tap -> a local file; returns (rows, tap meta)."""
    nxt = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat()
    rows = int(query(PG, f"SELECT count(*) FROM demo_snapshots WHERE captured_at >= '{day}' AND captured_at < '{nxt}'"))
    meta = STATE / f"{day}.json"
    copy_sql = (r"\copy (SELECT id, endpoint, captured_at, payload, payload_hash, compressed FROM demo_snapshots "
                f"WHERE captured_at >= '{day}' AND captured_at < '{nxt}' ORDER BY id) TO STDOUT WITH (FORMAT binary)")
    with open(out, "wb") as fh:
        src = psql(PG, copy_sql)
        zst = subprocess.Popen(["zstd", "-q", "-T1", "-6"], stdin=src.stdout, stdout=subprocess.PIPE)
        enc = subprocess.Popen(gpg.encrypt_cmd(), stdin=zst.stdout, stdout=subprocess.PIPE)
        tap = subprocess.Popen([sys.executable, str(TAP), str(meta)], stdin=enc.stdout, stdout=fh)
        for proc in (src, zst, enc):
            proc.stdout.close()
        rcs = [proc.wait() for proc in (src, zst, enc, tap)]
    if any(rcs):
        raise RuntimeError(f"staging {day} failed (rc {rcs})")
    m = json.loads(meta.read_text())
    if out.stat().st_size != m["bytes"]:
        raise RuntimeError(f"staging {day}: file size does not match the stream")
    return rows, m


def export_day_cli(day: str, root: str, gpg: Gpg, cap_mb: float, cli: ProtonCli, folders: set[str]) -> dict:
    """Stage one day, upload it (new revision, never replace), then check size + sha1 as Proton recorded them."""
    name = f"demo_snapshots-{day}.copy.zst.gpg"
    stage = STATE / "stage"
    stage.mkdir(exist_ok=True, mode=0o700)
    out = stage / name
    try:
        rows, m = stage_day(day, gpg, out)
        if day not in folders:
            cli.create_folder(root, day)
            folders.add(day)
        parent = f"{root}/{day}"
        started = time.monotonic()
        if not (cli.upload(out, parent, m["bytes"]) or cli.upload(out, parent, m["bytes"])):
            raise RuntimeError(f"upload {day} failed twice")
        took = time.monotonic() - started
        node = next((n for n in cli.list(parent) if ps.node_name(n) == name), None)
        if node is None:
            raise RuntimeError(f"remote check {day}: file not listed after upload")
        if ps.node_size(node) != m["bytes"]:
            raise RuntimeError(f"remote check {day}: size does not match")
        h = ps.node_sha1(node)
        if not h or h.lower() != m["sha1"]:
            raise RuntimeError(f"remote check {day}: sha1 {'missing' if not h else 'does not match'}")
        if cap_mb > 0:
            wait = m["bytes"] / (cap_mb * 1_000_000) - took
            if wait > 0:
                time.sleep(wait)
        return {"day": day, "row_count": rows, "bytes": m["bytes"], "sha256": m["sha256"], "sha1": m["sha1"],
                "remote": f"{parent}/{name}", "hash_checked": True}
    finally:
        out.unlink(missing_ok=True)


def proton_preflight() -> tuple[str, str, str]:
    """(cli path, pinned sha512, session blob) -- refuses before anything is staged."""
    cli_path = setting("BACKUP_PROTON_CLI", str(Path.home() / "proton-drive-cli/proton-drive"))
    sha = setting("BACKUP_PROTON_CLI_SHA512", CLI_SHA512_DEFAULT).lower()
    session = setting("BACKUP_PROTON_SESSION", str(BACKUP_STATE / "proton-session.cred"))
    if not Path(cli_path).is_file():
        raise SystemExit(f"Proton CLI not found at {cli_path}")
    if ps.sha512(Path(cli_path)) != sha:
        raise SystemExit(f"{cli_path} does not match its pinned SHA-512; not running it")
    if not Path(session).is_file():
        raise SystemExit(f"no saved Proton session at {session} (the nightly backup's sign-in)")
    return cli_path, sha, session


def record(r: dict, now: float) -> None:
    query(PG, "INSERT INTO demo_archive_days (day, row_count, bytes, sha256, sha1, remote, uploaded_at, verified_at) "
              f"VALUES ('{r['day']}', {int(r['row_count'])}, {int(r['bytes'])}, '{r['sha256']}', '{r['sha1']}', "
              f"'{r['remote']}', {now}, {now}) ON CONFLICT (day) DO UPDATE SET row_count = EXCLUDED.row_count, "
              "bytes = EXCLUDED.bytes, sha256 = EXCLUDED.sha256, sha1 = EXCLUDED.sha1, remote = EXCLUDED.remote, "
              "uploaded_at = EXCLUDED.uploaded_at, verified_at = EXCLUDED.verified_at, shed_at = NULL")


def demo_window_end() -> float | None:
    try:
        v = query(PG_DEMO, "SELECT value FROM meta WHERE key = 'window_end'")
        return dt.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() if v else None
    except Exception:  # noqa: BLE001 -- unknown: the cutoff falls back to a week, never shorter
        return None


def shed(day: str, expected_rows: int) -> int:
    """Delete one verified day in batches; refuses when the local row count no longer matches the archive."""
    nxt = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat()
    where = f"captured_at >= '{day}' AND captured_at < '{nxt}'"
    have = int(query(PG, f"SELECT count(*) FROM demo_snapshots WHERE {where}"))
    if have != expected_rows:
        raise RuntimeError(f"shed {day}: {have} local rows, {expected_rows} archived; re-export first")
    total = 0
    while True:
        n = int(query(PG, f"WITH d AS (DELETE FROM demo_snapshots WHERE id IN (SELECT id FROM demo_snapshots "
                          f"WHERE {where} LIMIT 5000) RETURNING 1) SELECT count(*) FROM d") or 0)
        total += n
        if n == 0:
            break
    query(PG, f"UPDATE demo_archive_days SET shed_at = {time.time()} WHERE day = '{day}'")
    return total


def run(args) -> int:
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = open(STATE / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another demo archive run is active; nothing done")
        return 0
    target = setting("DEMO_ARCHIVE_TARGET") or default_target(setting("BACKUP_TARGET_DIRECT"),
                                                               setting("BACKUP_PROTON_REMOTE"))
    how = backend(target)
    keep_h = float(setting("DEMO_ARCHIVE_KEEP_HOURS", "48"))
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    local_days = set(query(PG, "SELECT DISTINCT captured_at::date FROM demo_snapshots").split())
    arch = [l.split("|") for l in query(PG, "SELECT day, row_count, coalesce(verified_at,0), coalesce(shed_at,0) "
                                            "FROM demo_archive_days").splitlines() if l]
    verified = {d for d, _, v, _ in arch if float(v) > 0}
    todo = days_to_export(local_days, verified, today)[: args.max_days or None]
    log(f"target {target} ({how}); {len(local_days)} local day(s), {len(verified)} archived; {len(todo)} to export")
    if args.dry_run:
        if how == "proton-cli":
            proton_preflight()
            log("dry run: Proton CLI checksum and saved session OK")
        win = demo_window_end()
        log(f"dry run: would export {todo[:3]}{'...' if len(todo) > 3 else ''}; shed cutoff "
            f"{time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime(shed_cutoff(now, keep_h, win)))}")
        return 0
    gpg = Gpg(setting("BACKUP_DIRECT_GPG_RECIPIENT"),
              Path(setting("BACKUP_DIRECT_GPG_PUBKEY", "/etc/corporatetraveldc/backup/direct-recipient.asc")))
    bw = setting("BACKUP_BWLIMIT_SOFT_MB", "2.5")
    exported = failed = 0
    cli = pdir = session = blk = None
    metered = (os.environ.get("NET_METERED_IFACES") or setting("NET_METERED_IFACES") or "enu1").split()
    try:
        if how == "proton-cli" and todo:
            cli_path, _, session = proton_preflight()
            BACKUP_STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
            blk = open(BACKUP_STATE / ".lock", "w")      # the nightly backup's lock: never two Proton sessions at once
            try:
                fcntl.flock(blk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                log("the nightly backup holds the Proton lock; nothing exported (try again after it)")
                return 2
            pdir = f"/run/user/{os.getuid()}/ctdc-proton-demo.{os.getpid()}"
            subprocess.run(["bash", str(HERE / "proton_session.sh"), "open", session, pdir], check=True,
                           stdin=subprocess.DEVNULL)
            cli = ProtonCli(cli_path, pdir)
            rp, rn = posixpath.split(target.rstrip("/"))
            if not any(ps.node_name(n) == rn and n.get("type") == "folder" for n in cli.list(rp or "/")):
                log(f"creating the archive folder {target} (first run)")
                cli.create_folder(rp or "/", rn)
            folders = {ps.node_name(n) for n in cli.list(target) if n.get("type") == "folder"}
        for day in todo:
            wait_load()
            if how == "proton-cli" and is_metered(ps.default_iface(), metered):
                log(f"the uplink is metered ({ps.default_iface()}); stopping, the rest waits for the next run")
                break
            try:
                r = (export_day_cli(day, target, gpg, float(bw), cli, folders) if how == "proton-cli"
                     else export_day(day, target, gpg, bw))
                record(r, time.time())
                exported += 1
                log(f"{day}: {r['row_count']} rows, {r['bytes'] / 1e6:.1f} MB encrypted, remote verified "
                    f"({'size + sha1' if r['hash_checked'] else 'size'})")
                ledger({"day": day, "rows": r["row_count"], "bytes": r["bytes"], "sha256": r["sha256"]})
            except Exception as e:  # noqa: BLE001 -- one day failing never stops the others or sheds it
                failed += 1
                log(f"!! {day}: {e}")
    finally:
        gpg.close()
        if pdir:
            sv = subprocess.run(["bash", str(HERE / "proton_session.sh"), "save", session, pdir],
                                stdin=subprocess.DEVNULL)
            if sv.returncode:
                log("WARNING: could not save the refreshed Proton session; the next run may need a new sign-in")
                subprocess.run(["bash", str(HERE / "proton_session.sh"), "wipe", pdir], stdin=subprocess.DEVNULL)
        if blk:
            blk.close()
    arch = [l.split("|") for l in query(PG, "SELECT day, row_count FROM demo_archive_days "
                                            "WHERE verified_at IS NOT NULL AND shed_at IS NULL").splitlines() if l]
    cutoff = shed_cutoff(time.time(), keep_h, demo_window_end())
    rows_by_day = {d: int(n) for d, n in arch}
    shed_days = days_to_shed(set(rows_by_day), cutoff)
    deleted = 0
    for day in shed_days:
        try:
            deleted += shed(day, rows_by_day[day])
        except Exception as e:  # noqa: BLE001
            log(f"!! shed {day}: {e}")
    if deleted:
        query(PG, "VACUUM (FULL, ANALYZE) demo_snapshots" if args.compact else "VACUUM (ANALYZE) demo_snapshots",
              timeout=None)
    log(f"done: {exported} day(s) exported, {failed} failed, {len(shed_days)} day(s) shed ({deleted} rows), "
        f"cutoff {time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime(cutoff))}{', compacted' if args.compact and deleted else ''}")
    return 1 if failed else 0


def restore(args) -> int:
    """Operator-run: needs the private key in the operator's own GnuPG. Loads the days back into demo_snapshots."""
    days = [l.split("|") for l in query(PG, f"SELECT day, remote, sha256 FROM demo_archive_days WHERE day >= "
                                            f"'{args.from_day}' AND day <= '{args.to_day}' ORDER BY day").splitlines() if l]
    if not days:
        log("no archived days in that range")
        return 1
    loaded = 0
    for day, remote, sha in days:
        if backend(remote) != "rclone":
            log(f"!! {day} is in Proton Drive at {remote}: download it with the Proton CLI (filesystem download), "
                "then load it with: gpg --decrypt FILE | zstd -d | psql \\copy ... FROM STDIN (binary)")
            return 1
        dl = subprocess.Popen(rclone("cat", remote), stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
        dec = subprocess.Popen(["gpg", "--batch", "--quiet", "--decrypt"], stdin=dl.stdout, stdout=subprocess.PIPE)
        unz = subprocess.Popen(["zstd", "-q", "-d", "-c"], stdin=dec.stdout, stdout=subprocess.PIPE)
        load = psql(PG, r"\copy demo_snapshots (id, endpoint, captured_at, payload, payload_hash, compressed) "
                        "FROM STDIN WITH (FORMAT binary)", stdin=unz.stdout)
        for p in (dl, dec, unz):
            p.stdout.close()
        _, err = load.communicate()
        rcs = [p.wait() for p in (dl, dec, unz)] + [load.returncode]
        if any(rcs):
            log(f"!! {day}: restore failed (rc {rcs}) {err.decode()[:200]}")
            return 1
        query(PG, f"UPDATE demo_archive_days SET shed_at = NULL WHERE day = '{day}'")
        loaded += 1
        log(f"{day}: loaded back")
    log(f"{loaded} day(s) restored; rebuild the demo window with: python3 scripts/scrub-demo-source.py --backfill "
        f"--days {len(days)}; the next archive run sheds them again")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--compact", action="store_true")
    r.add_argument("--max-days", type=int, default=0)
    s = sub.add_parser("restore")
    s.add_argument("from_day")
    s.add_argument("to_day")
    a = ap.parse_args(argv)
    if a.cmd == "restore":
        for d in (a.from_day, a.to_day):
            if not DAY_RE.match(d):
                raise SystemExit("days are YYYY-MM-DD")
        return restore(a)
    return run(a)


if __name__ == "__main__":
    raise SystemExit(main())
