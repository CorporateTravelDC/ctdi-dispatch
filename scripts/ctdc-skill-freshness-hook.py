#!/usr/bin/env python3
"""SessionStart hook (operator 2026-11-29): only the INSTALLED copy of a skill is ever
executable, and a long session must not act on an older copy it already holds.

Why: a compacted or resumed Claude Code session re-injects the text of every skill it
invoked earlier, as it was at that first invocation. On 2026-11-29 a session that first
loaded flight-hifi-track on 11-01 followed that copy for a DAL watch, while the installed
copy (updated 11-19) had the pending-identity "QUEUED, awaiting tail" rule.

On compact/resume this lists every granted skill under ~/.claude/skills whose installed
files changed after this session began (the transcript's first timestamp) and tells the
session to Read those SKILL.md files from disk before using them. Older versions stay
history (git, the signed vault snapshots); they are never instructions.

Installed root-owned under /usr/local/libexec/ctdc and wired from
/etc/claude-code/managed-settings.json. Fail open: it only ever adds context and never
blocks a session (any error -> exit 0, no output)."""
import json
import os
import sys
from datetime import datetime, timezone

SKILLS = os.path.expanduser("~/.claude/skills")
MAX_LINES = 50          # the first timestamped line is near the top of a transcript


def session_start(transcript: str) -> float | None:
    try:
        with open(transcript, encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i >= MAX_LINES:
                    break
                try:
                    ts = json.loads(line).get("timestamp")
                except (ValueError, AttributeError):
                    continue
                if ts:
                    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except OSError:
        return None
    return None


def installed_mtime(skill_dir: str) -> float:
    newest = 0.0
    for root, dirs, files in os.walk(skill_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in files:
            try:
                newest = max(newest, os.lstat(os.path.join(root, name)).st_mtime)
            except OSError:
                pass
    return newest


def changed_since(start: float, base: str = SKILLS) -> list[tuple[str, float]]:
    out = []
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return out
    for name in names:
        d = os.path.join(base, name)
        if not os.path.isfile(os.path.join(d, ".ctdc-grant")) or not os.path.isfile(os.path.join(d, "SKILL.md")):
            continue            # only reconciled, granted copies are executable editions
        m = installed_mtime(d)
        if m > start:
            out.append((name, m))
    return out


def message(changed: list[tuple[str, float]], base: str = SKILLS) -> str:
    lines = ["Installed skills changed after this session began. Any copy of them already in this "
             "conversation is an OLDER version and must not be followed. Before using one, Read its "
             "SKILL.md from disk; only the installed copy is executable:"]
    for name, m in changed:
        when = datetime.fromtimestamp(m, tz=timezone.utc).strftime("%Y-%m-%d %H:%MZ")
        lines.append(f"- {name}: {base}/{name}/SKILL.md (installed {when})")
    return "\n".join(lines)


def main() -> int:
    try:
        data = json.load(sys.stdin)
        if data.get("source") not in ("compact", "resume"):
            return 0
        start = session_start(data.get("transcript_path") or "")
        if start is None:
            return 0
        changed = changed_since(start)
        if changed:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                     "additionalContext": message(changed)}}))
    except Exception:  # noqa: BLE001 -- fail open, never block a session
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
