#!/usr/bin/env python3
"""scripts/radio/uls-refresh.py -- refresh the operator's licence row(s) from the FCC ULS complete amateur file
(2026-11-27, operator). Run by the operator, weekly (the FCC regenerates the file on Sundays); a row older than
common.radio_license.MAX_AGE_DAYS (14) refuses every radio-tx approval.

  scripts/with-dispatch-env.sh env PYTHONPATH=src python3 scripts/radio/uls-refresh.py --callsign CALL
  ... uls-refresh.py --callsign CALL --zip /path/to/l_amat.zip     (a file you downloaded yourself)

The call sign comes from --callsign or RADIO_CALLSIGN (never a tracked file). The download is about 190 MB over
HTTPS from data.fcc.gov (certificate verified, no redirects to another host); it is refused on a metered uplink
(NET_METERED_IFACES) unless --allow-metered. The zip is streamed to a private temporary file, only HD.dat and
AM.dat rows for the call sign are read, and the file is deleted. Output: call sign, status, class and expiry only.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request


def _default_iface() -> str:
    try:
        out = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True, timeout=5).stdout
        parts = (out.splitlines() or [""])[0].split()
        return parts[parts.index("dev") + 1] if "dev" in parts else ""
    except Exception:  # noqa: BLE001
        return ""


def _metered() -> bool:
    dev = _default_iface()
    return bool(dev) and dev in (os.environ.get("NET_METERED_IFACES") or "enu1").split()


class _SameHost(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://data.fcc.gov/"):
            raise urllib.error.HTTPError(newurl, code, "redirect off data.fcc.gov refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url: str, dest: str) -> tuple[str | None, str]:
    """Stream `url` to `dest`. Returns (Last-Modified, sha256)."""
    opener = urllib.request.build_opener(_SameHost)
    h = hashlib.sha256()
    with opener.open(urllib.request.Request(url, headers={"User-Agent": "ctdi-dispatch uls-refresh"}), timeout=60) as r, \
            open(dest, "wb") as f:
        lm = r.headers.get("Last-Modified")
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            h.update(chunk); f.write(chunk)
    return lm, h.hexdigest()


def main(argv: list[str]) -> int:
    from common import radio_license as rl
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--callsign", default=os.environ.get("RADIO_CALLSIGN", ""))
    ap.add_argument("--zip", help="use a ULS zip already on disk instead of downloading")
    ap.add_argument("--allow-metered", action="store_true")
    a = ap.parse_args(argv)
    try:
        call = rl.normalize_call(a.callsign)
    except rl.LicenseError:
        print("uls-refresh: give --callsign (or RADIO_CALLSIGN)", file=sys.stderr)
        return 2
    tmp = None
    try:
        if a.zip:
            path, lm = a.zip, time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(os.path.getmtime(a.zip)))
            with open(path, "rb") as f:
                sha = hashlib.file_digest(f, "sha256").hexdigest()
            src = f"file:{os.path.basename(path)}"
        else:
            if _metered() and not a.allow_metered:
                print("uls-refresh: the default route is on a metered uplink; ~190 MB download refused "
                      "(--allow-metered to override)", file=sys.stderr)
                return 3
            fd, tmp = tempfile.mkstemp(prefix="uls-", suffix=".zip"); os.close(fd); os.chmod(tmp, 0o600)
            lm, sha = download(rl.ULS_URL, tmp)
            path, src = tmp, rl.ULS_URL
        recs = rl.parse_uls_zip(path, {call})
    except Exception as e:  # noqa: BLE001 -- nothing is written on any failure
        print(f"uls-refresh: failed, nothing changed ({type(e).__name__}: {e})", file=sys.stderr)
        return 1
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
    if call not in recs:
        rl.forget(call)
        print(f"{call}: not in the FCC ULS file (Last-Modified {lm}); stored row removed, radio-tx refused")
        return 1
    rl.store(recs, source_url=src, file_last_modified=lm, file_sha256=sha)
    ok, why = rl.validate(call)
    print(f"{why}  [FCC ULS file Last-Modified {lm}]")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
