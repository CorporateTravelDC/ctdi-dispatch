"""
common.llm — Shared LLM inference with Ollama-first / Anthropic fallback.

Priority:
  1. llama.cpp (LLAMA_BASE_URL set; the one server, common/llama_pool.py)
  2. Anthropic API  (ANTHROPIC_API_KEY set, AND both gates below open)
  3. None  (caller uses its own deterministic fallback)

Two independent gates control step 2, both must be open:
  - Per-call: generate()'s allow_anthropic param (default True). A caller
    that has no real fallback of its own passes the default; ops_brief.py
    passes False as of 2026-08-06 (it has a deterministic template).
    ep_advance_brief.py never goes through this function at all -- it
    calls ollama_post_with_retry() directly, so it never had Anthropic
    access to gate.
  - Global: ANTHROPIC_FALLBACK_ENABLED env var (default "false" as of
    2026-08-26 -- see this flag's own comment below for why the default
    was flipped fail-closed; a deployment that wants cloud fallback
    opts in explicitly). 2026-08-06: THIS box's dispatch.env also
    explicitly sets it to "false" -- operator directive is no
    Anthropic/cloud calls at all from this deployment, across every
    caller (route_impact, tfr_enrichment, osint_monitor, weekly_summary,
    aam_weekly_watch, dispatch_desk_memo, second_brain_daily/weekly,
    transport_pattern_digest -- everything, not just the two briefs).
    Deliberately a separate flag from allow_anthropic rather than
    flipping that parameter's own default to False -- changing the
    per-call default would silently change behavior for every other
    deployment of this codebase; this env var only changes it for boxes
    that explicitly set it.

Usage:
    from common.llm import generate

    text = generate(
        system="You are a concise aviation dispatcher.",
        prompt="Summarise this TFR: ...",
        ollama_model="corporatetraveldc-pi5-osint:latest",
        max_tokens=200,
        temperature=0.2,
    )
    if text is None:
        text = deterministic_fallback(...)
"""

import inspect
import json
import logging
import os
import pathlib
import re
import subprocess
import time
from datetime import datetime, timezone

import httpx

from common.ollama_lock import OllamaBusyError

# Signed-manifest integrity gate (docs/COMPLIANCE_SECURITY.md "Signed
# Manifest Integrity") -- see _verify_before_inference() below, called at
# the top of ollama_post_with_retry() (the one function every LLM call path
# converges on, including ep_advance_brief.py's direct call that bypasses
# generate() entirely -- see that function's own docstring).
class IntegrityCheckFailed(RuntimeError):
    """Raised when a calling skill's source file or a model's Modelfile
    doesn't match its signed hash. Deliberately NOT swallowed into
    generate()'s normal None-return/deterministic-fallback contract --
    a failed integrity check is a security event, not an ordinary
    Ollama-unavailable condition, and should be as loud as a crash, not as
    quiet as a timeout."""


_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_VERIFY_SCRIPT = _REPO_ROOT / "scripts" / "verify-manifest.sh"
_verified_this_process: set[str] = set()


def _verify_integrity(relpath: str) -> None:
    """Verify one file against the signed manifest, once per process
    (cached in _verified_this_process -- each skill run is a fresh
    short-lived process anyway, so this is effectively once per run, not a
    per-call cost). Raises IntegrityCheckFailed on any failure: missing
    verify script, bad signature, hash mismatch, or the path simply not
    being in the manifest at all."""
    if relpath in _verified_this_process:
        return
    if not _VERIFY_SCRIPT.exists():
        raise IntegrityCheckFailed(
            f"llm: {_VERIFY_SCRIPT} not found -- cannot verify {relpath}, refusing to proceed"
        )
    result = subprocess.run(
        [str(_VERIFY_SCRIPT), relpath],
        capture_output=True, text=True, cwd=str(_REPO_ROOT),
    )
    if result.returncode != 0:
        raise IntegrityCheckFailed(
            f"llm: integrity check failed for {relpath}: {result.stderr.strip() or result.stdout.strip()}"
        )
    _verified_this_process.add(relpath)


def _modelfile_relpath_for(ollama_model: str | None) -> str | None:
    """Derive corporatetraveldc.<suffix> from a corporatetraveldc-pi5-<suffix>
    model name, matching build-models.sh's own naming convention. Returns
    None for anything that doesn't match (a bare upstream model like
    "gemma3:4b" pulled directly -- not one of ours, nothing to check)."""
    if not ollama_model:
        return None
    name = ollama_model.split(":", 1)[0]
    prefix = "corporatetraveldc-pi5-"
    if not name.startswith(prefix):
        return None
    suffix = name[len(prefix):]
    return f"corporatetraveldc.{suffix}"


def _verify_before_inference(ollama_model: str | None) -> None:
    """Called at the top of ollama_post_with_retry(). Verifies (1) the
    skill file that ultimately triggered this call -- the first stack
    frame outside this module, so it correctly identifies the real caller
    whether it came via generate()/_ollama() (all inside this file) or a
    skill calling ollama_post_with_retry() directly -- and (2) the
    Modelfile for a dedicated corporatetraveldc-pi5-* model, if the name
    matches that convention."""
    this_file = str(pathlib.Path(__file__).resolve())
    caller_file = None
    for frame_info in inspect.stack():
        candidate = str(pathlib.Path(frame_info.filename).resolve())
        if candidate != this_file:
            caller_file = candidate
            break
    if caller_file:
        try:
            caller_relpath = str(pathlib.Path(caller_file).relative_to(_REPO_ROOT))
            _verify_integrity(caller_relpath)
        except ValueError:
            # Caller isn't under the repo root at all (e.g. an interactive
            # REPL/test outside the checked-out tree) -- nothing to verify
            # against, and nothing to block either.
            pass

    modelfile_relpath = _modelfile_relpath_for(ollama_model)
    if modelfile_relpath:
        _verify_integrity(modelfile_relpath)

log = logging.getLogger(__name__)

# 2026-08-15: persona lives per-Modelfile again (each skill's own SYSTEM
# block, see build-models.sh and the per-skill corporatetraveldc.<skill>
# Modelfiles) -- no centrally-loaded/injected persona file here anymore.

# A cheap chars-per-token heuristic (not a real tokenizer) used by
# trim_to_token_budget() below to keep a prompt inside a model's num_ctx
# budget. ~4 chars/token is a conservative average for headline/prose
# English text (real content tends to run closer to 4.5-5.5);
# undercounting the budget (truncating a bit more than strictly necessary)
# is the safe direction to be wrong in here.
_CHARS_PER_TOKEN_ESTIMATE = 4.0


def trim_to_token_budget(text: str, max_tokens: int) -> str:
    """Truncate text to roughly max_tokens, cutting on a line boundary
    where possible so we drop whole headlines/entries rather than mid-word.
    A cheap chars-per-token heuristic, not a real tokenizer -- exact enough
    for keeping a prompt inside a fixed num_ctx budget, not for precision
    token accounting."""
    max_chars = int(max_tokens * _CHARS_PER_TOKEN_ESTIMATE)
    if len(text) <= max_chars:
        return text
    truncated = text[:max_chars]
    last_break = truncated.rfind("\n")
    if last_break > max_chars * 0.5:  # don't chop a huge tail for a stray early newline
        truncated = truncated[:last_break]
    return truncated.rstrip() + "\n[... truncated to fit the model's context budget ...]"


# ── Prompt content sanitization (2026-08-13) ────────────────────────────────
# Operator directive: guard against a prompt padded with injected shell/code
# content -- e.g. via a compromised or malformed RSS feed item, or a
# corrupted vault note -- that either inflates compute cost well beyond what
# real operational data would ("extra load... extra defeat on the box"), or
# gets echoed verbatim into a brief's output and from there into an ntfy
# push notification or a rendered view. This is a lightweight defense-in-
# depth heuristic targeting the actual injection surface here (headline/
# title/note text assembled into a prompt) -- not a general-purpose WAF.
_SUSPICIOUS_PROMPT_RES = [
    re.compile(r"#!\s*/(bin|usr)/"),               # shebang
    re.compile(r"`[^`\n]{0,200}`"),                 # backtick command substitution
    re.compile(r"\$\([^)\n]{0,200}\)"),             # $(...) command substitution
    re.compile(r"<script[\s>]", re.IGNORECASE),     # embedded script tag
    re.compile(r"\b(eval|exec)\s*\("),              # eval(/exec( call patterns
    re.compile(r"\brm\s+-rf\b"),
]
# A real headline/title/note never has an unbroken "word" this long --
# injected/obfuscated payloads (base64 blobs, minified code, stuffed URLs)
# typically do.
_MAX_SINGLE_TOKEN_CHARS = 300


def sanitize_prompt_text(text: str, source: str = "prompt") -> str:
    """Best-effort content hygiene pass on prompt text assembled from
    external sources before it reaches Ollama: strips non-printable control
    characters, redacts segments matching known code/shell-injection
    markers, and collapses any single unbroken run of 300+ non-whitespace
    characters. Logs a warning (with before/after length, not the raw
    content) only when it actually changes something -- silent on clean
    input, which is the overwhelming common case."""
    if not text:
        return text
    original_len = len(text)
    cleaned = "".join(ch for ch in text if ch in "\n\t" or ch.isprintable())
    for pattern in _SUSPICIOUS_PROMPT_RES:
        cleaned = pattern.sub("[redacted -- suspicious pattern]", cleaned)
    cleaned = re.sub(
        rf"\S{{{_MAX_SINGLE_TOKEN_CHARS},}}",
        lambda m: m.group(0)[:_MAX_SINGLE_TOKEN_CHARS] + "[...truncated long token...]",
        cleaned,
    )
    if cleaned != text:
        log.warning(
            "llm: %s sanitized (%d -> %d chars) -- suspicious content redacted/"
            "truncated. Worth checking the source feed/note if this recurs.",
            source, original_len, len(cleaned),
        )
    return cleaned


# ── Response content sanitization (2026-08-17) ──────────────────────────────
# Sibling of sanitize_prompt_text() above, pointed at the OTHER direction:
# what the model hands back. Two live-confirmed phi3:mini failure shapes from
# the 2026-08-17 artifact sweep (fable-timing-artifact-sweep), both of which
# shipped to real sinks because the only output check anywhere was "non-empty":
#   1. PERSONA ECHO -- after (or instead of) real content, the model
#      regurgitates its own baked-in Modelfile SYSTEM block. Real specimen:
#      gig-economy vault note 04-Syntheses/daily/gig-economy-watch-daily-
#      2026-08-17.md ends with '### Instruction (More Diff0.5, with added
#      constraints):' followed by the entire shared dispatcher persona,
#      truncated mid-rule at the num_predict cap -- persisted permanently
#      to the second-brain vault. The persona text is identical across all
#      21 models, so its distinctive phrases are reliable cut markers.
#   2. REPETITION LOOP -- the model locks into emitting the same fabricated
#      block over and over. Real specimens: brief_archive id 1597 ('Branson,
#      MO | Branson, MO (~50mi W via I-44)' x6) and id 1598 ('The Grove at
#      Monticello | Monticello, VA' x9), both pushed as real EP-advance
#      briefs on 2026-08-17. A >=3x exact repeat of a >40-char line never
#      occurs in legitimate output (verified against all 290 archived
#      briefs 2026-08-10..17: only 1597/1598 trip it, both garbage).
# Applied in _ollama() below (covers every generate() caller) and wired
# into ep_advance_brief.py's two direct ollama_post_with_retry() call
# sites. Persona echo keeps the content BEFORE the echo when substantial
# (the echo is usually trailing garbage after a valid brief); a repetition
# loop discards the whole response (returns None -> caller's deterministic
# fallback), since the loop poisons the entire generation.
_PERSONA_ECHO_MARKERS = (
    "You are the dispatcher at [operator LLC]",
    "Rules for every brief",
    "Stay inside the word count the skill's own instructions",
    "### Instruction",
)
_REPEAT_LINE_MIN_CHARS = 40
_REPEAT_LINE_MAX_COUNT = 3
# Short-line degenerate runs (third live shape, brief_archive id 1600,
# 2026-08-17 18:43Z: the brief tail devolves into '- [ ]' repeated over and
# over -- too short for the >40-char rule above). >=5 identical CONSECUTIVE
# non-empty lines is never legitimate; trim the run and everything after it.
_REPEAT_SHORT_RUN_COUNT = 5


def sanitize_llm_response(text: str | None, source: str = "llm",
                          truncated: bool = False) -> str | None:
    """Post-generation content guard. Returns the (possibly trimmed) text,
    or None when the response is garbage the caller should treat exactly
    like a failed generation (fall through to its deterministic fallback).

    truncated=True means the caller KNOWS the generation hit its num_predict
    cap (Ollama done_reason == 'length'). In that case the trailing
    incomplete sentence is dropped so briefs stop shipping mid-word tails
    like 'Closure SAN at' (brief_archive 1599) / '- Train' (1589) /
    'scale B' (aam-watch-2026-W33.md) -- all real 2026-08-16/17 output.
    Only applied on a known cap-hit, so a legitimately unpunctuated final
    line (e.g. a terse BOTTOM LINE) on a normal stop is never touched."""
    if not text:
        return None
    cleaned = text
    if truncated:
        m = None
        for m in re.finditer(r"[.!?](?=\s|$)", cleaned):
            pass
        if m and m.end() < len(cleaned.rstrip()):
            kept = cleaned[:m.end()].rstrip()
            if len(kept) >= 200:
                log.info(
                    "llm: %s hit its token cap mid-sentence -- trimming the "
                    "trailing %d-char fragment to the last sentence boundary",
                    source, len(cleaned.rstrip()) - m.end(),
                )
                cleaned = kept
    # Persona echo: cut at the earliest marker occurrence.
    cut_at = min(
        (idx for idx in (cleaned.find(m) for m in _PERSONA_ECHO_MARKERS) if idx != -1),
        default=-1,
    )
    if cut_at != -1:
        kept = cleaned[:cut_at].rstrip()
        log.warning(
            "llm: %s response echoed its own system persona at char %d -- "
            "%s (specimen class: gig-economy vault note 2026-08-17)",
            source, cut_at,
            f"keeping the {len(kept)} chars of real content before it" if len(kept) >= 200
            else "discarding (no substantial content before the echo)",
        )
        if len(kept) < 200:
            return None
        cleaned = kept
    # Repetition loop: >=3 identical long lines anywhere in the response.
    counts: dict[str, int] = {}
    for line in cleaned.splitlines():
        s = line.strip()
        if len(s) > _REPEAT_LINE_MIN_CHARS:
            counts[s] = counts.get(s, 0) + 1
            if counts[s] >= _REPEAT_LINE_MAX_COUNT:
                log.warning(
                    "llm: %s response is a repetition loop ('%.60s...' x%d) -- "
                    "discarding, caller falls back (specimen class: brief_archive "
                    "1597/1598, 2026-08-17)",
                    source, s, counts[s],
                )
                return None
    # Short-line degenerate run: >=5 identical consecutive non-empty lines
    # (specimen: brief_archive 1600's trailing '- [ ]' run -- blank lines
    # BETWEEN the repeats in the real specimen, so blanks are transparent
    # here, not run-breakers). Trim from the start of the run; discard
    # entirely if nothing substantial precedes it.
    lines = cleaned.splitlines()
    nonempty = [(i, l.strip()) for i, l in enumerate(lines) if l.strip()]
    run_start_idx, run_len, prev = 0, 0, None
    for pos, (i, s) in enumerate(nonempty):
        if s == prev:
            run_len += 1
        else:
            run_len, run_start_idx, prev = 1, i, s
        if run_len >= _REPEAT_SHORT_RUN_COUNT:
            kept = "\n".join(lines[:run_start_idx]).rstrip()
            log.warning(
                "llm: %s response degenerated into a repeated-line run "
                "('%.40s' x%d+) -- %s (specimen class: brief_archive 1600)",
                source, s, run_len,
                f"trimming to the {len(kept)} chars before it" if len(kept) >= 200
                else "discarding (no substantial content before the run)",
            )
            return kept if len(kept) >= 200 else None
    # 2026-08-18: light word-spacing repair -- phi3:mini occasionally drops
    # the space after a possessive/contraction 's before the next word
    # (real specimen: "the dispatcher'senvironment", brief_archive 1611,
    # 2026-08-18). Narrowly scoped to exactly that shape (an apostrophe-s
    # immediately followed by a letter, no space) so it can't touch a
    # genuine "'s" mid-word elsewhere.
    cleaned = re.sub(r"'s(?=[A-Za-z])", "'s ", cleaned)
    return cleaned or None


# 2026-10-05: LLAMA_BASE_URL is the name (the one llama.cpp server,
# common/llama_pool.py); OLLAMA_BASE_URL is read as a deprecated alias and
# OLLAMA_BASE_URL below stays importable for callers not yet renamed.
LLAMA_BASE_URL    = (os.getenv("LLAMA_BASE_URL") or os.getenv("OLLAMA_BASE_URL", "")).rstrip("/")
OLLAMA_BASE_URL   = LLAMA_BASE_URL
OLLAMA_TIMEOUT    = int(os.getenv("OLLAMA_TIMEOUT", "900"))
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")

# 2026-08-23: load-attributed-fallback event log, read by
# scripts/thermal-ingest-guard.py to fold "how many briefs just fell back
# to deterministic because Ollama was genuinely contended" into its own
# shed decision, alongside raw load1. Deliberately narrow attribution --
# see _record_load_fallback()'s docstring for exactly which failures
# count and which don't (a deliberately-stopped Ollama, e.g. tonight's
# 2026-08-22/23 incident, must NOT count here, or ingest would shed
# itself every time an operator takes Ollama down on purpose).
LOAD_FALLBACK_LOG = "/var/lib/corporatetraveldc/llm_load_fallback_events.jsonl"

# Haiku is the Anthropic fallback — fast and cheap for short skill outputs.
ANTHROPIC_FALLBACK_MODEL = "claude-haiku-4-5-20251001"

# Global master gate (2026-08-06) -- see module docstring above for the
# full two-gate design. Same boolean-parsing style already used for
# OLLAMA_PREFLIGHT_COOL_ENABLED below.
#
# 2026-08-26 fix (Opus blind review C-8): this defaulted to "true" (open)
# on the theory that a deployment which never sets the var should keep
# working exactly as before -- but that made cloud egress the default for
# ANY deployment that forgets to set it, with only the absence of
# ANTHROPIC_API_KEY actually preventing egress today on this box (verified:
# dispatch.env DOES set this to "false", but that's one config line away
# from a live egress path with zero code change, e.g. a future deploy that
# drops dispatch.env, or someone adding an API key for a quick test without
# also re-checking this flag). Default flipped to fail-closed ("false") --
# a deployment that actually wants cloud fallback now opts in explicitly by
# setting this var, rather than opting out. This box's own dispatch.env
# already sets it to "false" either way, so this changes nothing here; it
# only removes the footgun for template reuse elsewhere.
ANTHROPIC_FALLBACK_ENABLED = os.getenv("ANTHROPIC_FALLBACK_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")

# ── Pause-aware readiness wait / mid-flight pause retry -- REMOVED 2026-08-30 ─
# Both mechanisms (pre-flight _ollama_ready()/wait_for_ollama_ready()/
# reserve_ready_wait_budget()/wait_then_budget(), and mid-flight retry via
# OLLAMA_MAX_RETRIES/OLLAMA_RETRY_WAIT_CAP_S/max_retries/retry_wait_cap)
# existed to detect and ride out ollama_governor.py's thermal SIGSTOP/SIGCONT
# pauses on the native `ollama serve` process. Confirmed dead in two
# different ways: the pre-flight half had zero callers left anywhere in this
# file (generate() stopped calling wait_then_budget() during the 2026-08-27
# llama.cpp cutover), and the mid-flight half's parameters were still
# threaded through generate()/_ollama()/ollama_post_with_retry()'s
# signatures and 12 external callers, but ollama_post_with_retry()'s current
# llama-server-routing body never reads either one -- every caller passing
# e.g. max_retries=0 believing it controlled real behavior was being
# silently ignored. Gutted entirely rather than left inert: llama-server has
# no SIGSTOP/SIGCONT governor pause to detect or retry through in the first
# place, so neither mechanism could ever do anything useful even if some
# future change accidentally wired it back in -- at best a no-op, at worst
# something that quietly eats a caller's timeout budget polling a port
# nothing meaningful listens on. max_retries/retry_wait_cap removed from
# generate()/_ollama()/ollama_post_with_retry()'s signatures; all 12 external
# call sites updated to drop the now-nonexistent kwargs.


# ── Pre-flight thermal cool-launch gate (added 2026-07-27) ────────────────────
# Operator observation: the CPU only ever spikes into governor-trip range
# (75C+, see ollama_governor.py) DURING an active inference -- confirmed via
# thermal-ingest-guard's own logged samples, which show the box idling
# anywhere from the low 60s to low 70s C between inferences, then spiking to
# 79-83C during a generate() call before settling back down.
#
# wait_then_budget()/ollama_post_with_retry() above handle a pause that's
# ALREADY happened (governor SIGSTOPped mid-flight or beforehand). This is a
# different, earlier intervention: if the box is already running warm right
# before we're about to ADD inference heat on top of it, wait (bounded) for
# it to settle into a cooler starting band first, so the inference's own
# heat is less likely to cross the governor's trip point at all. Starting an
# inference from ~60C instead of ~72C buys meaningfully more thermal
# headroom before hitting 75C, for the exact same generation workload.
#
# Deliberately PASSIVE -- this does not itself stop/restart ingest
# containers. thermal-ingest-guard.py already does that reactively at
# 74C/79C, running as its own host-level systemd --user timer; duplicating
# that control from here would mean two independent systems mutating the
# same ingest container state from different processes (this runs inside
# the poller CONTAINER, which has no access to the host's systemctl --user
# session or scripts/ tree -- confirmed: only /sys/class/thermal is exposed
# into the container, not the host's systemd bus). If the box is genuinely
# hot enough to need active shedding, the existing guard is already handling
# that on its own 2-minute cadence; this wait just lets a report skill
# benefit from that cooldown-in-progress before firing instead of firing
# the instant Ollama merely isn't paused.
#
# Bounded and best-effort like every other wait in this module: if the
# target temp is never reached within the max wait, proceed anyway with
# whatever temp we've got. A scheduled brief must still eventually run --
# this is about improving the odds of a clean run, not blocking one.
#
# NOT applied to priority="hot" calls -- same rule as the pause-aware
# waits above. Also skipped when OLLAMA_BASE_URL is unset, since there's
# nothing local to protect if the call is going straight to Anthropic.
THERMAL_ZONE                  = "/sys/class/thermal/thermal_zone0/temp"
OLLAMA_PREFLIGHT_COOL_ENABLED  = os.getenv("OLLAMA_PREFLIGHT_COOL_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
OLLAMA_PREFLIGHT_COOL_TARGET_C = float(os.getenv("OLLAMA_PREFLIGHT_COOL_TARGET_C", "62.0"))
OLLAMA_PREFLIGHT_COOL_MAX_WAIT_S = float(os.getenv("OLLAMA_PREFLIGHT_COOL_MAX_WAIT_S", "240.0"))
OLLAMA_PREFLIGHT_COOL_POLL_S  = float(os.getenv("OLLAMA_PREFLIGHT_COOL_POLL_S", "15.0"))


def _read_cpu_temp_c() -> float | None:
    """Read the Pi's CPU temperature the same way ollama_governor.py and
    scripts/thermal-ingest-guard.py do. Returns None (never raises) if the
    sysfs path isn't readable -- e.g. a non-Pi dev environment -- so callers
    can treat "unknown" as "skip the gate" rather than crash a report run
    over a missing thermal zone."""
    try:
        with open(THERMAL_ZONE) as f:
            return float(f.read().strip()) / 1000.0
    except (OSError, ValueError):
        return None


def wait_for_cool_launch(
    target_c: float = OLLAMA_PREFLIGHT_COOL_TARGET_C,
    max_wait_s: float = OLLAMA_PREFLIGHT_COOL_MAX_WAIT_S,
    poll_s: float = OLLAMA_PREFLIGHT_COOL_POLL_S,
) -> tuple[bool, float | None]:
    """Poll CPU temp until it's at/below target_c or max_wait_s elapses.
    Returns (reached_target, last_known_temp_c). last_known_temp_c is None
    only if the thermal zone was never readable at all (gate effectively a
    no-op in that environment).
    """
    temp = _read_cpu_temp_c()
    if temp is None:
        return True, None  # nothing to gate on -- proceed
    if temp <= target_c:
        return True, temp

    deadline = time.monotonic() + max_wait_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, temp
        time.sleep(min(poll_s, remaining))
        temp = _read_cpu_temp_c()
        if temp is None:
            return True, None
        if temp <= target_c:
            return True, temp


def preflight_cool_launch_if_needed(priority: str) -> None:
    """Called at the top of generate() for non-"hot" priority calls, before
    any Ollama readiness/generation work. Logs and blocks (bounded) if the
    box is running warm; no-ops immediately otherwise."""
    if priority == "hot" or not OLLAMA_PREFLIGHT_COOL_ENABLED or not LLAMA_BASE_URL:
        return
    temp = _read_cpu_temp_c()
    if temp is None or temp <= OLLAMA_PREFLIGHT_COOL_TARGET_C:
        return
    log.info(
        "llm: pre-flight cool-launch gate -- %.1fC is above target %.1fC, "
        "waiting up to %.0fs before firing inference",
        temp, OLLAMA_PREFLIGHT_COOL_TARGET_C, OLLAMA_PREFLIGHT_COOL_MAX_WAIT_S,
    )
    reached, final_temp = wait_for_cool_launch(
        OLLAMA_PREFLIGHT_COOL_TARGET_C,
        OLLAMA_PREFLIGHT_COOL_MAX_WAIT_S,
        OLLAMA_PREFLIGHT_COOL_POLL_S,
    )
    if final_temp is None:
        return
    if reached:
        log.info("llm: pre-flight cool-launch -- reached %.1fC, proceeding", final_temp)
    else:
        log.warning(
            "llm: pre-flight cool-launch -- still %.1fC after %.0fs wait, "
            "proceeding anyway (never blocks a run indefinitely)",
            final_temp, OLLAMA_PREFLIGHT_COOL_MAX_WAIT_S,
        )


# ── Load-aware pre-flight gate (2026-08-09) ─────────────────────────────────
# Sibling of the thermal cool-launch gate above -- same shape, same rules
# (skipped for priority="hot" and when OLLAMA_BASE_URL is unset). Rationale:
# baseline load is ~5-6 on 4 cores (already oversubscribed); firing a ~5k-token
# CPU inference into a transient spike (a concurrent skill, a model build, an
# ingest burst) stacks contention and makes even small models blow the
# OLLAMA_TIMEOUT budget -- observed empirically 2026-08-09: at load ~15 every
# model, including 1.5B, timed out regardless of size. Rather than eat the
# timeout, hold until load returns near baseline, then fire. Best-effort:
# never blocks a run indefinitely.
OLLAMA_PREFLIGHT_LOAD_ENABLED    = os.getenv("OLLAMA_PREFLIGHT_LOAD_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
OLLAMA_PREFLIGHT_LOAD_TARGET     = float(os.getenv("OLLAMA_PREFLIGHT_LOAD_TARGET", "7.0"))
OLLAMA_PREFLIGHT_LOAD_MAX_WAIT_S = float(os.getenv("OLLAMA_PREFLIGHT_LOAD_MAX_WAIT_S", "180.0"))
OLLAMA_PREFLIGHT_LOAD_POLL_S     = float(os.getenv("OLLAMA_PREFLIGHT_LOAD_POLL_S", "15.0"))


def _read_loadavg1() -> float | None:
    """1-minute load average, or None (never raises) if unreadable -- so a
    non-Linux dev env treats 'unknown' as 'skip the gate' rather than crash."""
    try:
        with open("/proc/loadavg") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def wait_for_low_load(
    target: float = OLLAMA_PREFLIGHT_LOAD_TARGET,
    max_wait_s: float = OLLAMA_PREFLIGHT_LOAD_MAX_WAIT_S,
    poll_s: float = OLLAMA_PREFLIGHT_LOAD_POLL_S,
) -> tuple[bool, float | None]:
    """Poll 1-min load until at/below target or max_wait_s elapses. Returns
    (reached_target, last_known_load). last_known_load is None only if
    /proc/loadavg was never readable (gate a no-op in that environment)."""
    load = _read_loadavg1()
    if load is None:
        return True, None
    if load <= target:
        return True, load
    deadline = time.monotonic() + max_wait_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, load
        time.sleep(min(poll_s, remaining))
        load = _read_loadavg1()
        if load is None:
            return True, None
        if load <= target:
            return True, load


# 2026-12-07 (operator: every load-aware stopgap follows the measured baseline): the box idles at load
# 25-29 with the model resident, so the fixed 7.00 target made every non-hot call wait its full 180 s and
# then proceed anyway. The target is now the relay rule over the measured 24 h baseline
# (common/load_baseline.py: max(OLLAMA_PREFLIGHT_LOAD_TARGET, median_24h + 6), never above 34), read at
# each call, so a new baseline takes effect at the next generate(). OLLAMA_PREFLIGHT_LOAD_TARGET is the
# floor and the fallback when the baseline is missing, stale, thin or unreadable (a container without the
# /var/lib/corporatetraveldc mount).
OLLAMA_PREFLIGHT_LOAD_HEADROOM = float(os.getenv("OLLAMA_PREFLIGHT_LOAD_HEADROOM", "6.0"))
OLLAMA_PREFLIGHT_LOAD_CAP      = float(os.getenv("OLLAMA_PREFLIGHT_LOAD_CAP", "34.0"))


def preflight_load_target() -> float:
    """The pre-flight load target for this call (never raises; falls back to OLLAMA_PREFLIGHT_LOAD_TARGET)."""
    try:
        from common.load_baseline import baseline_bar
        return baseline_bar(OLLAMA_PREFLIGHT_LOAD_TARGET, OLLAMA_PREFLIGHT_LOAD_HEADROOM, OLLAMA_PREFLIGHT_LOAD_CAP)
    except Exception:
        return OLLAMA_PREFLIGHT_LOAD_TARGET


def preflight_load_gate_if_needed(priority: str) -> None:
    """Called in generate() right after the cool-launch gate, for non-"hot"
    calls. Holds (bounded) if 1-min load is above target so inference doesn't
    fire into contention and eat the timeout; no-ops immediately otherwise.
    The target follows the measured baseline (preflight_load_target())."""
    if priority == "hot" or not OLLAMA_PREFLIGHT_LOAD_ENABLED or not LLAMA_BASE_URL:
        return
    load = _read_loadavg1()
    if load is None:
        return
    target = preflight_load_target()
    if load <= target:
        return
    log.info(
        "llm: pre-flight load gate -- load %.2f is above target %.2f, waiting "
        "up to %.0fs before firing inference",
        load, target, OLLAMA_PREFLIGHT_LOAD_MAX_WAIT_S,
    )
    reached, final_load = wait_for_low_load(
        target,
        OLLAMA_PREFLIGHT_LOAD_MAX_WAIT_S,
        OLLAMA_PREFLIGHT_LOAD_POLL_S,
    )
    if final_load is None:
        return
    if reached:
        log.info("llm: pre-flight load gate -- load %.2f, proceeding", final_load)
    else:
        log.warning(
            "llm: pre-flight load gate -- load still %.2f after %.0fs wait, "
            "proceeding anyway (never blocks a run indefinitely)",
            final_load, OLLAMA_PREFLIGHT_LOAD_MAX_WAIT_S,
        )


# ── Ollama-priority ingest backpressure -- REMOVED 2026-08-27 ───────────────
# Built 2026-08-11 to solve one specific problem: a cold Ollama model load
# losing the CPU race against unshed ingest on this 4-core Pi (the passive
# load gate above only waits for load to drop on its own, which never
# happens if ingest's steady-state draw IS the contention). That problem no
# longer exists post llama.cpp-cutover: "hot" and "chat" are permanent,
# always-resident llama-server processes (common/llama_pool.py) -- there is
# no per-call cold load left to protect against, and "report" now shares
# chat's single slot instead of spinning up its own resource-hungry
# instance. Both tiers already carry CPUWeight=9000 (continuous,
# cgroup-enforced OS-level priority over ingest, unlike a manually-toggled
# DB flag) and a hard -t 2 thread cap in their systemd units. Confirmed live
# 2026-08-27: with OLLAMA_BACKPRESSURE_ENABLED=true left on post-migration,
# this fired on effectively every non-hot generate() call and needlessly
# paused stdds/tbfm/itws/fns twice in one night for zero measurable
# benefit -- an active liability, not a stale no-op. Removed entirely
# rather than re-justified: _engage_ollama_backpressure()/
# _release_ollama_backpressure(), OLLAMA_BACKPRESSURE_ENABLED/
# OLLAMA_BACKPRESSURE_TTL_S, the bandwidth_priority="ollama" mode in
# common/db.py, and its handling in ingest/swim_client.py are all gone.
# "weather"/"nexrad" bandwidth-priority modes are untouched -- unrelated,
# still-legitimate triggers with their own real-event basis.


# ── Ollama governor-pause readiness/unload apparatus -- REMOVED 2026-08-30 ──
# _ollama_ready(), wait_for_ollama_ready(), reserve_ready_wait_budget(),
# wait_then_budget(), and _abandon_ollama_generation() (a real, live HTTP
# call to OLLAMA_BASE_URL's /api/generate with keep_alive=0 -- the one
# function in this cluster that WOULD have actually fired a request to the
# dead port 11434 if anything still called it) all existed to manage
# ollama_governor.py's thermal SIGSTOP/SIGCONT behavior and Ollama's
# per-model keep_alive unload signal. Confirmed zero callers for all five
# anywhere in this file or the rest of src/ -- deleted outright rather than
# left dead-but-installed, per the same reasoning as the readiness-wait
# constants removed just above.


# ── Load-phase cold-load apparatus -- REMOVED 2026-08-28 ───────────────────
# _preload_model() (adaptive load-time baseline, reload-storm guard,
# OLLAMA_LOAD_TIMEOUT/OLLAMA_LOAD_BASELINE_*/OLLAMA_RELOAD_GUARD_*) was
# already fully dead code before tonight -- confirmed zero callers anywhere
# in this file or the rest of src/. It existed to time-box and guard against
# a cold Ollama model load via a direct httpx call to OLLAMA_BASE_URL's
# real /api/generate endpoint, which nothing has listened on since the
# llama.cpp cutover (hot/chat are permanent always-resident processes now,
# see common/llama_pool.py -- there is no cold load left to guard). It also
# called the ingest-backpressure functions removed just above, so it would
# have thrown NameError the moment anything tried to call it. Deleted
# outright rather than patched, since patching it would leave a
# fully-unreachable function pretending to still do something.


def lane_override() -> str | None:
    """'hot' when common/brief_lane.py promoted this process (CTDC_LLM_LANE=hot,
    set only after it took the hot-lane unit lock); else None. Any other value
    is ignored, so a typo can never invent a lane."""
    return "hot" if (os.getenv("CTDC_LLM_LANE") or "").strip().lower() == "hot" else None


def ollama_post_with_retry(
    payload: dict,
    timeout: float,
    priority: str = "report",
) -> httpx.Response:
    """Despite the name and the Ollama-shaped payload/response contract
    (kept verbatim so every existing caller -- _ollama() via generate(),
    and ep_advance_brief.py's two direct calls -- needed ZERO changes),
    this now routes to a llama-server process instead of Ollama's HTTP API.
    See the 2026-08-27 Ollama -> llama.cpp cutover: common/personas.py
    (persona/system-prompt registry, replacing the 21 Modelfiles) and
    common/llama_pool.py (hot/chat permanent ports + elastic report pool).

    `payload` keeps its Ollama shape in: {"model", "prompt", "system"?,
    "options": {"num_predict", "temperature"}}. `model` is still a
    corporatetraveldc-pi5-<x> string -- persona_key_for() maps it to a
    persona + tier exactly as it used to map to a dedicated Ollama model
    built from that persona's Modelfile. The return value keeps Ollama's
    shape too: an httpx.Response whose .json() is {"response": ...,
    "done_reason": ...}.

    priority="hot"/"chat" hit their permanent, always-resident port
    directly -- no lock, no queueing, matching the "must never wait"
    guarantee hot previously got from common/ollama_lock.py's HOT_MARKER
    (there's nothing to wait behind: each tier has its own dedicated
    process now instead of arbitrating one shared Ollama slot).
    priority="report" (or any tier not hot/chat) claims a report-pool slot
    via llama_pool.claim_port() -- raises OllamaBusyError (same exception
    every existing caller already catches) if the pool is at its
    concurrency cap or the governor refuses a new instance, exactly
    matching the busy/backoff contract report callers already handle.

    Added 2026-08-09, still enforced: verifies the calling skill's source
    file (and, for a dedicated corporatetraveldc-pi5-* model, its
    Modelfile) against the signed manifest before ever generating -- see
    _verify_before_inference() and docs/COMPLIANCE_SECURITY.md's "Signed
    Manifest Integrity". Raises IntegrityCheckFailed (not returned as a
    normal failure) if either doesn't match. The Modelfiles remain in
    place (unmodified, personas.py was extracted from them verbatim) for
    this reason until they're formally retired alongside the rest of the
    Ollama stack.
    """
    from common import llama_pool
    from common.personas import PERSONAS, build_system_prompt, persona_key_for

    model = payload.get("model")
    _verify_before_inference(model)

    # 2026-08-13: sanitize the prompt content itself -- see
    # sanitize_prompt_text()'s own docstring. Applied here, not per-skill,
    # so every call path gets it with no per-skill changes needed. system=
    # is our own trusted persona text, not externally-influenced content,
    # so it's deliberately left alone.
    prompt = payload.get("prompt") or ""
    if prompt:
        prompt = sanitize_prompt_text(prompt, source=f"prompt to {model}")

    persona_key = persona_key_for(model)
    if persona_key is None:
        log.warning("llm: model %r has no persona mapping -- cannot route to llama.cpp", model)
        req = httpx.Request("POST", "http://llama-pool/no-persona")
        return httpx.Response(502, json={"error": f"no persona mapping for model {model!r}"}, request=req)

    tier = PERSONAS[persona_key]["tier"]
    system = payload.get("system") or build_system_prompt(persona_key)
    options = payload.get("options", {})
    body = {
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        "temperature": options.get("temperature", 0.2),
        "max_tokens": options.get("num_predict", 300),
        "top_p": PERSONAS[persona_key]["top_p"],
        "stream": False,
    }

    # 2026-12-27 thinking trial (operator): see common/thinking_trial.py. Qwen3.5 thinks only when a trial
    # persona's day says so; every other call asks for thinking off explicitly (the unit also defaults it off).
    from common import thinking_trial
    trial_mode = "off" if lane_override() == "hot" else thinking_trial.mode_for(persona_key)
    trial_rec = thinking_trial.in_trial(persona_key) and lane_override() != "hot"
    post_timeout = timeout
    if trial_mode == "think":
        body["chat_template_kwargs"] = {"enable_thinking": True}
        body["max_tokens"] = body["max_tokens"] + thinking_trial.THINK_EXTRA_TOKENS
        post_timeout = timeout + thinking_trial.THINK_EXTRA_TIMEOUT_S
    else:
        body["chat_template_kwargs"] = {"enable_thinking": False}
    trial = {"t_call": time.time(), "load_start": thinking_trial.loadavg1() if trial_rec else None}

    def _post_once(port: int, req_body: dict, req_timeout: float) -> httpx.Response:
        return httpx.post(
            f"http://{llama_pool.HOST}:{port}/v1/chat/completions",
            json=req_body,
            timeout=req_timeout,
        )

    def _post(port: int) -> httpx.Response:
        trial["t_post"] = time.time()
        r = _post_once(port, body, post_timeout)
        trial["first"] = r
        if trial_mode == "think" and r.status_code < 400:
            try:
                c = r.json()["choices"][0]
                empty = not (c.get("message", {}).get("content") or "").strip()
            except Exception:
                empty = True
            if empty:
                # The thinking used the whole budget and left no answer: run once more with thinking off, in the
                # same lane hold, so the job keeps its output.
                log.warning("thinking-trial: %s thinking call returned no answer; rerunning with thinking off",
                            persona_key)
                trial["think_fallback"] = True
                retry = dict(body, max_tokens=body["max_tokens"] - thinking_trial.THINK_EXTRA_TOKENS,
                             chat_template_kwargs={"enable_thinking": False})
                r = _post_once(port, retry, timeout)
        trial["t_done"] = time.time()
        return r

    # 2026-09-06 (operator directive): ONE llama-server, one model resident,
    # two slots, CPUQuota=200% -- see llama_pool.py's module docstring for
    # the full rule set. The earlier per-tier ports (2026-08-27) and the
    # on-demand report-1 routing by num_ctx (2026-08-30) are gone: the one
    # server is launched with a unified KV pool large enough for the
    # largest report persona (8192) plus a hot request beside it. Routing
    # is now slot DISCIPLINE, not port selection:
    #   hot / chat  -> post immediately (fast lane, second slot is theirs)
    #   everything  -> hold the box-wide long-runner lock for the request:
    #   else           one report in flight, ever; the next one WAITS and
    #                  is never refused, never preempted, never killed.
    if tier in ("hot", "chat") or lane_override() == "hot":
        # 2026-10-20: lane_override() = an operational brief promoted by
        # common/brief_lane.py on long-runner contention. It holds the
        # single-occupant hot-lane unit lock, so at most one promoted brief
        # posts here at a time; it takes llama's second slot beside the
        # running report and never stops it (standing rule: hot may take the
        # second slot, never a third core, never a kill).
        resp = _post(llama_pool.LLAMA_PORT)
    else:
        with llama_pool.long_runner_lock(persona_key) as port:
            resp = _post(port)

    # 2026-08-30: surface llama-server's own error body before raising --
    # httpx's HTTPStatusError message carries only the status + URL, so a
    # caller's log line reads "Client error '400 Bad Request'" with zero
    # indication of WHY. Root-caused tonight: ep-advance failed every main
    # brief for days with exactly that opaque line, while the body (and
    # llama-chat's journal) said "request (5908 tokens) exceeds the
    # available context size (4096 tokens)" the whole time. One log line
    # here covers every caller.
    if resp.status_code >= 400:
        log.warning("llm: llama-server HTTP %s for model %s: %s",
                    resp.status_code, model, resp.text[:300])
    if trial_rec:
        _thinking_trial_record(thinking_trial, persona_key, trial_mode, trial, body, resp)
    resp.raise_for_status()
    j = resp.json()
    choice = j["choices"][0]
    response_text = (choice.get("message", {}).get("content") or "").strip()
    finish_reason = choice.get("finish_reason")

    return httpx.Response(
        resp.status_code,
        json={
            "response": response_text,
            "done_reason": "length" if finish_reason == "length" else "stop",
        },
        request=resp.request,
    )


def _thinking_trial_record(tt, persona_key, mode, trial, body, resp) -> None:
    """One ledger line per trial call (common/thinking_trial.py). Best effort: never raises."""
    try:
        def _usage(r):
            try:
                j = r.json()
                c = j["choices"][0]
                t = j.get("timings") or {}
                m = c.get("message", {}) or {}
                return {"finish": c.get("finish_reason"), "prompt_n": t.get("prompt_n"),
                        "gen_n": t.get("predicted_n"), "gen_tps": t.get("predicted_per_second"),
                        "think_chars": len(m.get("reasoning_content") or ""),
                        "answer_chars": len((m.get("content") or "").strip()),
                        "answer": m.get("content"), "think": m.get("reasoning_content")}
            except Exception:
                return {"status": getattr(r, "status_code", None)}
        t0, tp, td = trial.get("t_call"), trial.get("t_post"), trial.get("t_done")
        first = trial.get("first")
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "persona": persona_key, "mode": mode,
            "lane_wait_s": round(tp - t0, 1) if (t0 and tp) else None,
            "wall_s": round(td - tp, 1) if (tp and td) else None,
            "load_start": trial.get("load_start"), "load_end": tt.loadavg1(),
            "think_fallback": bool(trial.get("think_fallback")),
            "status": resp.status_code,
            "first": _usage(first) if (first is not None and first is not resp) else None,
            "final": _usage(resp),
            "request": {"messages": body.get("messages"), "temperature": body.get("temperature"),
                        "top_p": body.get("top_p"),
                        "max_tokens": body.get("max_tokens") - (tt.THINK_EXTRA_TOKENS if mode == "think" else 0)},
        }
        tt.record(entry)
    except Exception as exc:
        log.warning("thinking-trial: record failed (%s)", exc)


# ── Per-run model circuit breaker (operator 2026-12-07) ─────────────────────
# A run whose model calls time out keeps paying the full timeout on every
# later call (a digest with several sections waited OLLAMA_TIMEOUT per
# section, holding the long lane for hours). After MODEL_CIRCUIT_TIMEOUTS
# (2) consecutive timeouts from the model server within one process, every
# further generate() in that process skips the model -- no pre-flight waits,
# no request -- and the caller gets its deterministic fallback (None), or the
# Anthropic step exactly as allow_anthropic/ANTHROPIC_FALLBACK_ENABLED already
# decide. Logged once per opening. A model response (success) resets the
# count. Only httpx timeouts count: a busy slot or a connect failure is not a
# timeout and leaves the count alone. MODEL_CIRCUIT_TIMEOUTS=0 disables.
MODEL_CIRCUIT_TIMEOUTS = int(os.getenv("MODEL_CIRCUIT_TIMEOUTS", "2"))
_model_circuit = {"timeouts": 0, "open": False}


def model_circuit_open() -> bool:
    return MODEL_CIRCUIT_TIMEOUTS > 0 and _model_circuit["open"]


def _model_circuit_timeout() -> None:
    _model_circuit["timeouts"] += 1
    if (MODEL_CIRCUIT_TIMEOUTS > 0 and not _model_circuit["open"]
            and _model_circuit["timeouts"] >= MODEL_CIRCUIT_TIMEOUTS):
        _model_circuit["open"] = True
        log.warning("model circuit open after %d timeouts; remaining calls in this run use the fallback",
                    _model_circuit["timeouts"])


def _model_circuit_success() -> None:
    _model_circuit["timeouts"] = 0
    _model_circuit["open"] = False


def reset_model_circuit() -> None:
    """Close the breaker (tests; a long-lived process that wants a fresh run)."""
    _model_circuit_success()


def generate(
    system: str | None,
    prompt: str,
    ollama_model: str,
    max_tokens: int = 300,
    temperature: float = 0.2,
    priority: str = "report",
    timeout: float | None = None,
    allow_anthropic: bool = True,
) -> str | None:
    """
    Try Ollama, then Anthropic. Returns generated text or None if both fail.
    Callers should handle None with their own deterministic fallback.

    allow_anthropic (2026-08-06): False skips the Anthropic step entirely --
    Ollama failure/timeout goes straight to returning None, regardless of
    whether ANTHROPIC_API_KEY is set. Added for ops_brief.py, which the
    operator wants staying local-Ollama-or-deterministic only, never a
    cloud API call. Defaults to True so every other caller of generate()
    (route_impact, tfr_enrichment, osint_monitor, weekly_summary,
    aam_weekly_watch, dispatch_desk_memo, second_brain_daily/weekly,
    transport_pattern_digest) keeps today's Ollama-then-Anthropic behavior
    unchanged -- this is an opt-in restriction per caller, not a global
    removal of the fallback.

    A caller passing allow_anthropic=True (the default) can still be
    blocked by the separate module-level ANTHROPIC_FALLBACK_ENABLED env
    gate (2026-08-06) -- see the module docstring. That's the actual
    global off-switch for a whole deployment; allow_anthropic is a
    per-call opt-out on top of it, not instead of it. This box's
    dispatch.env sets ANTHROPIC_FALLBACK_ENABLED=false, so as of that
    change EVERY caller of generate() on this box is Ollama-or-None --
    ops_brief.py's own allow_anthropic=False is now redundant with the
    global gate (harmless to leave -- belt and suspenders, and it keeps
    working correctly if this box's env var is ever reverted without
    the code being touched).

    max_retries/retry_wait_cap REMOVED 2026-08-30 -- see the "Ollama
    governor-pause readiness/unload apparatus" comment above generate()'s
    old readiness-wait constants for why: ollama_post_with_retry()'s
    current llama-server-routing body never read either one, so every
    caller passing e.g. max_retries=0 (added 2026-08-06 for ops_brief.py's
    fail-fast redesign) was being silently ignored.

    priority: "hot" for real-time VIP/TFR alert paths that must never wait
    behind a report job -- see common/ollama_lock.py. Defaults to "report"
    (the safe/conservative default: an unclassified caller defers to any
    pending hot work rather than risk starving a real-time alert). "hot"
    also disables the pre-flight cool-launch/load gates below -- a hot
    call fails straight to fallback on any delay or timeout, exactly like
    before 2026-07-27.

    timeout: overrides the shared OLLAMA_TIMEOUT (currently 3600s, see
    dispatch.env; the "60s" this note used to cite predates the 2026-08
    observation-window raises) for both the lock-wait AND the actual
    generate() HTTP call. 2026-08-15: per-skill overrides re-baselined
    against measured throughput (prompt eval ~14-18 tok/s at num_thread=2,
    shared ~2050-token persona ~150s of that on an uncached slot): the
    daily watches 240->900, second_brain_daily/disruption_weather 300->900,
    second_brain_weekly 500->1200, dispatch_desk_memo 800->1200 -- the
    240-300s class could not complete a single cold-slot call at all
    post-consolidation. See each skill's own comment and
    systemd/ollama.service.d/20-resource-limits.conf (2026-08-15) for the
    memory-throttle root cause that made even these budgets insufficient. Added 2026-07-26 after the 60s value -- correctly tuned from real
    p99/max data for route_impact/tfr_enrichment/osint_monitor/
    weekly_summary/ops_brief's llm_generate path (all sub-minute) -- turned
    out to ALSO be silently applied to aam_weekly_watch.py,
    dispatch_desk_memo.py, second_brain_daily.py, and second_brain_weekly.py,
    whose legitimate generation times run 5-11 minutes (larger prompts:
    dispatch_desk_memo spans 90 items/6 categories vs. aam's 21/1). Those
    four calls were failing nearly every real run, silently falling back to
    boilerplate/raw-headline output with no visible error beyond a log line
    -- same failure shape the original 900s-default "stopgap" problem had,
    just inverted (too short instead of unbounded) and hitting different
    callers. Those four skills now pass their own explicit timeout at the
    call site (same pattern ep_advance_brief.py/ops_brief.py's own
    hardcoded-timeout direct calls already used, just via this shared
    function instead of a separate one). Unspecified (None) keeps today's
    shared-default behavior for the five original fast skills -- no
    behavior change for them.

    Added 2026-07-27: two layers of governor-pause awareness. (1) Before
    attempting Ollama at all, a bounded pre-flight readiness wait (see
    wait_then_budget()) so a pause already in progress is detected in ~3s
    instead of silently eating the whole timeout. (2) If a pause starts
    mid-request instead, the actual httpx call (inside _ollama() ->
    ollama_post_with_retry()) detects the resulting transport failure and
    retries with a fresh timeout once the engine answers again, bounded by
    OLLAMA_MAX_RETRIES / OLLAMA_RETRY_WAIT_CAP_S, rather than immediately
    falling back. Root cause for both: a real ~40-minute window
    (2026-07-27, ~07:56-08:38 EDT) where the thermal-ingest-guard was
    independently rendered inert by an unrelated bug AND every ops-brief
    run in a governor-pause window fell back to deterministic output with
    no earlier signal than "Ollama call timed out." Neither layer touches
    ollama_governor.py itself, which stays fully operator-only — see
    docs/SUDO_JUSTIFICATION_PROPOSAL.md.

    Added 2026-07-27: a pre-flight cool-launch gate runs before any of the
    above -- see preflight_cool_launch_if_needed()/wait_for_cool_launch().
    Bounded wait for the box to be at/below a target CPU temp before firing
    at all, so this inference's own heat is less likely to cross the
    governor's trip point on top of whatever the box was already running.
    Passive (does not itself touch ingest containers); "hot" priority skips
    it entirely, same as the pause-aware waits.
    """
    if lane_override() == "hot" and priority != "hot":
        log.info("llm: lane override -- this run was promoted to the hot lane (CTDC_LLM_LANE=hot); "
                 "priority %s -> hot (no pre-flight waits, second slot)", priority)
        priority = "hot"
    circuit_open = bool(LLAMA_BASE_URL) and model_circuit_open()
    if not circuit_open:
        preflight_cool_launch_if_needed(priority)
    # Both gates must be open -- see module docstring. Computed once so
    # the two branches below log identically regardless of which path
    # got here, and say WHICH gate is closed (useful for debugging a
    # box like this one where the global gate is off but individual
    # callers still pass allow_anthropic=True by default).
    anthropic_gate_open = allow_anthropic and ANTHROPIC_FALLBACK_ENABLED
    if allow_anthropic and not ANTHROPIC_FALLBACK_ENABLED:
        anthropic_blocked_reason = "ANTHROPIC_FALLBACK_ENABLED=false for this deployment"
    elif not allow_anthropic:
        anthropic_blocked_reason = "disabled for this caller (allow_anthropic=False)"
    else:
        anthropic_blocked_reason = None

    effective_timeout = OLLAMA_TIMEOUT if timeout is None else timeout
    if LLAMA_BASE_URL:
        # Ollama-priority ingest backpressure removed 2026-08-27 -- see the
        # module-level comment above _ollama_ready() for why. No engage/
        # release wrapping here anymore.
        ollama_attempted = False
        if circuit_open:
            # Same exit as a failed model call: allow_anthropic semantics unchanged.
            if not anthropic_gate_open:
                log.info("llm: model circuit open -- Anthropic fallback %s, returning None", anthropic_blocked_reason)
                return None
            log.info("llm: model circuit open -- trying Anthropic fallback")
            if ANTHROPIC_API_KEY:
                return _anthropic(system, prompt, max_tokens, temperature)
            return None
        preflight_load_gate_if_needed(priority)
        # 2026-08-27 cutover: wait_then_budget() polls Ollama's own
        # /api/tags readiness endpoint -- a pause-detection mechanism
        # for Ollama's governor-SIGSTOP behavior that has no equivalent
        # (and no need) against always-resident llama-server processes.
        # Skipping it for every priority now (previously only "hot"
        # did) -- see common/llama_pool.py's module docstring for the
        # new backend. generate_timeout is just the caller's own
        # budget, unmodified.
        generate_timeout = effective_timeout
        if generate_timeout is None:
            log.info(
                "llm: Ollama not ready after bounded readiness wait "
                "(governor thermal pause?) — %s",
                f"Anthropic fallback {anthropic_blocked_reason}, returning None" if not anthropic_gate_open
                else "trying Anthropic fallback",
            )
        else:
            ollama_attempted = True
            result = _ollama(system, prompt, ollama_model, max_tokens, temperature,
                              priority=priority, timeout=generate_timeout)
            if result is not None:
                return result

        if ollama_attempted:
            if not anthropic_gate_open:
                log.info("llm: Ollama unavailable, busy, or failed — Anthropic fallback %s, returning None", anthropic_blocked_reason)
                return None
            log.info("llm: Ollama unavailable, busy, or failed — trying Anthropic fallback")

    if anthropic_gate_open and ANTHROPIC_API_KEY:
        return _anthropic(system, prompt, max_tokens, temperature)

    return None


def _record_load_fallback(reason: str) -> None:
    """Append one event to LOAD_FALLBACK_LOG. Best-effort, never raises --
    matches the sr1_log.log_usage() convention (a logging side-channel
    must never be able to break the actual call it's observing).

    Called only for failures that are genuinely attributable to Ollama
    being CONTENDED, not merely unavailable:
      - OllamaBusyError ("slot unavailable") -- the client-side slot lock
        couldn't be acquired because something else has it. Unambiguous
        contention signal by construction.
      - httpx.TimeoutException (and subclasses: ConnectTimeout/ReadTimeout/
        WriteTimeout/PoolTimeout) from the actual generate call -- the
        server was too slow to respond in time, consistent with real
        contention.
    Deliberately NOT called for httpx.ConnectError or any other
    transport failure -- those mean Ollama is genuinely not there
    (stopped, crashed, wrong port), which is an availability problem, not
    a load problem. Conflating the two would make thermal-ingest-guard.py
    shed ingest every time an operator deliberately stops Ollama (exactly
    what happened 2026-08-22/23 -- see CLAUDE.md's incident writeup) --
    the one scenario this attribution scheme exists to avoid.
    """
    try:
        with open(LOAD_FALLBACK_LOG, "a") as f:
            f.write(json.dumps({"ts": time.time(), "reason": reason}) + "\n")
    except Exception:
        pass


def _ollama(
    system: str | None,
    prompt: str,
    model: str,
    max_tokens: int,
    temperature: float,
    priority: str = "report",
    timeout: float = OLLAMA_TIMEOUT,
) -> str | None:
    payload = {
        "model":   model,
        "prompt":  prompt,
        "stream":  False,
        "options": {"num_predict": max_tokens, "temperature": temperature},
    }
    if system:
        # Non-empty system is an explicit per-call override. Omitting the
        # key (system None/"") is the normal case -- Ollama then uses the
        # target model's own baked-in Modelfile SYSTEM block.
        payload["system"] = system
    try:
        resp = ollama_post_with_retry(
            payload,
            timeout=timeout,
            priority=priority,
        )
        resp.raise_for_status()
        j = resp.json()
        _model_circuit_success()                 # the model server answered in time
        response_text = j.get("response", "").strip()
        # 2026-08-17: post-generation content guard -- see
        # sanitize_llm_response() above. Covers every generate() caller in
        # one place (same convergence-point pattern as the prompt-side
        # sanitizer in ollama_post_with_retry()). done_reason == 'length'
        # (generation hit the num_predict cap) additionally trims the
        # trailing incomplete sentence.
        sanitized = sanitize_llm_response(
            response_text,
            source=f"response from {model}",
            truncated=(j.get("done_reason") == "length"),
        )
        if sanitized is None and response_text:
            # 2026-09-02: split the two failure classes in the logs. The
            # model DID respond here -- sanitize_llm_response() rejected
            # the content (its own warning line directly above says which
            # guard fired and why). Without this line, the only summary an
            # operator sees is generate()'s generic "Ollama unavailable,
            # busy, or failed", which conflates a content-quality rejection
            # with a real availability failure -- root-caused 2026-09-02
            # auditing aam-daily-watch's ~83% fallback rate: 21 of 24
            # classified fallback events were the repetition-loop guard,
            # none of them availability. Log-only; the None return (and
            # every caller's fallback contract) is unchanged.
            log.info(
                "llm: %s DID respond (%d chars) -- returning None because the "
                "post-generation content guard rejected it, not because the "
                "backend was unavailable",
                model, len(response_text),
            )
        return sanitized
    except OllamaBusyError as exc:
        log.info("llm: Ollama slot unavailable (priority=%s): %s", priority, exc)
        _record_load_fallback("slot_busy")
        return None
    except httpx.TimeoutException as exc:
        # Server was too slow to respond in time -- consistent with real
        # contention, unlike a connect failure (server not there at all,
        # handled by the generic branch below). See _record_load_fallback()'s
        # docstring for why this attribution split matters.
        log.warning("llm: Ollama call timed out: %s", exc)
        _record_load_fallback("generation_timeout")
        _model_circuit_timeout()
        return None
    except Exception as exc:
        # 2026-08-07: was .debug -- every skill's main() sets
        # logging.basicConfig(level=logging.INFO), so this line was
        # silently invisible in every production log, and the caller's
        # own "Ollama unavailable, busy, or failed" line never says WHY.
        # Bumped to .warning to match the sibling "still unreachable"
        # line in ollama_post_with_retry() above -- this is a genuine
        # failure worth surfacing, not routine/expected behavior.
        # Deliberately NOT calling _record_load_fallback() here -- this
        # branch is dominated by httpx.ConnectError (Ollama genuinely not
        # there), which is an availability problem, not a load one.
        log.warning("llm: Ollama call failed: %s", exc)
        return None


def _anthropic(
    system: str,
    prompt: str,
    max_tokens: int,
    temperature: float,
) -> str | None:
    try:
        import anthropic as _anthropic_sdk
        client = _anthropic_sdk.Anthropic(api_key=ANTHROPIC_API_KEY)
        msg = client.messages.create(
            model=ANTHROPIC_FALLBACK_MODEL,
            max_tokens=max_tokens,
            temperature=temperature,
            system=system,
            messages=[{"role": "user", "content": prompt}],
        )
        text = msg.content[0].text.strip() if msg.content else ""
        return text or None
    except Exception as exc:
        log.warning("llm: Anthropic fallback failed: %s", exc)
        return None
