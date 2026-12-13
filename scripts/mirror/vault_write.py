"""scripts/mirror/vault_write.py -- host side of the EA mirror's vault copy (scripts/mirror/ea-mirror.sh).

stdin: JSON lines from vault_fetch.py. Writes <dest>/<folder>/<name>.txt (the leak scanner reads .txt) and
<dest>/INDEX.txt (per folder: status and count). Names and folders are sanitised; nothing escapes <dest>.
"""
import json
import re
import sys
from pathlib import Path

SAFE = re.compile(r"[^A-Za-z0-9._-]")


def safe_part(p: str) -> str:
    return SAFE.sub("_", p)[:120] or "_"


def main(dest: str) -> int:
    root = Path(dest)
    root.mkdir(parents=True, exist_ok=True)
    index = []
    for line in sys.stdin:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        folder = "/".join(safe_part(x) for x in str(rec.get("folder", "")).split("/") if x and x not in (".", ".."))
        if "status" in rec:
            index.append(f"{folder or '(none)'} | {rec['status']} | {rec.get('count', 0)} files")
            continue
        name = safe_part(str(rec.get("name", "")))
        if not folder or not name:
            continue
        d = root / folder
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{name}.txt").write_text(str(rec.get("content", "")), encoding="utf-8")
    (root / "INDEX.txt").write_text("# folder | status | files copied\n" + "\n".join(index) + "\n", encoding="utf-8")
    return 0 if index else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
