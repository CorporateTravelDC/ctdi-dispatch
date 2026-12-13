"""scripts/mirror/vault_fetch.py -- runs INSIDE the web container (stdin), for scripts/mirror/ea-mirror.sh.

argv: entries "<folder relative to the business root>|<newest N>". Prints one JSON line per file
({"folder", "name", "content"}) and one per folder ({"folder", "status", "count"}). Uses the container's own vault
client, so no credential crosses into the operator shell. Read-only: list and get only.
"""
import json
import sys

from second_brain import webdav_client as wd


def main(entries):
    for entry in entries:
        folder, _, n = entry.partition("|")
        folder = folder.strip().strip("/")
        try:
            keep = max(1, min(400, int(n or 30)))
        except ValueError:
            keep = 30
        if not folder or ".." in folder.split("/"):
            print(json.dumps({"folder": folder, "status": "refused: bad path", "count": 0}))
            continue
        rel = f"{wd.BUSINESS_ROOT}/{folder}"
        try:
            files = [f for f in wd.list_files(rel) if not f.get("is_dir")]
        except Exception as e:  # noqa: BLE001 -- reported, not raised: one folder never blocks the others
            print(json.dumps({"folder": folder, "status": f"list failed: {type(e).__name__}", "count": 0}))
            continue
        names = sorted((f.get("path") or f.get("name") or "").rsplit("/", 1)[-1] for f in files)
        names = [x for x in names if x.endswith((".md", ".txt"))][-keep:]
        got = 0
        for name in names:
            try:
                body = wd.get(f"{rel}/{name}")
            except Exception:  # noqa: BLE001
                body = None
            if body is None:
                continue
            print(json.dumps({"folder": folder, "name": name, "content": body.decode("utf-8", "replace")}))
            got += 1
        print(json.dumps({"folder": folder, "status": "ok", "count": got}))


if __name__ == "__main__":
    main(sys.argv[1:])
