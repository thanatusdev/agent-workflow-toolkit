"""Local metrics events (issue #62): the schema and the privacy filter. Pure: no file, clock,
environment or subprocess access (`now` is passed in). Standard library only.

An event is a flat JSON object. `check_event` is the only gate to the store: it accepts an
allowlist of keys whose values match fixed patterns, and refuses the whole event otherwise. Its
messages name the field and never echo the value.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re

import wfbudget
import wfgraph.graph
import wfroles

VERSION = 1
NOT_MEASURED = "not measured"
COUNTS = ("input_tokens", "cached_input_tokens", "cache_creation_tokens", "output_tokens",
          "reasoning_tokens", "raw_tokens", "peak_context", "requests", "rework")
AMOUNTS = ("duration_s", "usage_delta", "billable")
UNIT_OF = {"usage_delta": "usage_unit", "billable": "billable_unit"}
VALIDATION = ("pass", "fail")
DIMS = ("project", "project_name", "task", "provider", "model", "role", "profile")
GROUP_KEYS = ("project", "task", "provider", "model", "role", "profile", "day", "week")
MAX_COUNT = 10 ** 15
MAX_AMOUNT = 10 ** 12
MAX_LINE = 1024
FIRST_AT = 946684800  # 2000-01-01 UTC
# Local copy keeps the providers importable alone; a test pins it to wfgraph.providers.PROVIDERS.
PROVIDERS = ("claude", "codex", "antigravity", "gemini")
# Roles are derived, never repeated: a role added to any of the three sources is accepted here
# without editing this module (workflow-graph roles are what `workflow run` events carry).
ROLES = tuple(dict.fromkeys((*wfroles.ROLES, *wfbudget.ROLES, *wfgraph.graph.ROLES)))
PROFILES = ("eco", "balanced", "deep", "custom")

PATTERNS = {
    "task": re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"),
    "model": re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,99}"),
    "project": re.compile(r"[0-9a-f]{8}|norepo"),
    "project_name": re.compile(r"[A-Za-z0-9._-]{1,64}"),
    "usage_unit": re.compile(r"[a-z0-9%._-]{1,16}"),
    "billable_unit": re.compile(r"[a-z0-9%._-]{1,16}"),
    "source": re.compile(r"claude:[0-9a-f]{16}"),
}
SECRET_MARKERS = ("sk-", "ghp_", "gho_", "ghs_", "github_pat_", "xox", "AKIA", "AIza",
                  "-----BEGIN")
_LONG_RUN = re.compile(r"[A-Za-z0-9+/=_]{32,}")
ALLOWED = frozenset(("v", "at", "source", "validation", *DIMS, *COUNTS, *AMOUNTS,
                     *UNIT_OF.values()))


class MetricsError(ValueError):
    """An event or a store line is refused. The message never contains the refused value."""


def _num(x) -> bool:
    if isinstance(x, bool):
        return False
    if isinstance(x, int):  # math.isfinite raises OverflowError on a huge int
        return True
    return isinstance(x, float) and math.isfinite(x)


def safe_name(name) -> str | None:
    """A display name for the project: characters outside the pattern become `_`, cut to 64.
    None when nothing is left or the result looks like a secret (it is then not stored)."""
    out = re.sub(r"[^A-Za-z0-9._-]", "_", name if isinstance(name, str) else "")[:64]
    return None if not out or _secret(out) else out


def _secret(s: str) -> bool:
    return any(m in s for m in SECRET_MARKERS) or bool(_LONG_RUN.search(s))


def check_event(ev, now: float) -> dict:
    """The privacy filter. Returns the event unchanged, or raises MetricsError."""
    if not isinstance(ev, dict):
        raise MetricsError("event is not an object")
    for k in ev:
        if not isinstance(k, str) or k not in ALLOWED:
            raise MetricsError("an unknown field is not allowed (the event is not stored)")
    for k, val in ev.items():
        if isinstance(val, str) and _secret(val):
            raise MetricsError(f"field {k} looks like a secret")
    if ev.get("v") != VERSION or isinstance(ev.get("v"), bool):
        raise MetricsError("field v must be 1")
    at = ev.get("at")
    if not _num(at) or not FIRST_AT <= at <= now + 86400:
        raise MetricsError("field at must be a time from 2000 to one day from now")
    for k in ("task", "provider"):
        if k not in ev:
            raise MetricsError(f"field {k} is required")
    if ev["provider"] not in PROVIDERS:
        raise MetricsError("field provider is not a known provider")
    if "role" in ev and ev["role"] not in ROLES:
        raise MetricsError("field role is not a known role")
    if "profile" in ev and ev["profile"] not in PROFILES:
        raise MetricsError("field profile is not a known profile")
    if "validation" in ev and ev["validation"] not in VALIDATION:
        raise MetricsError("field validation must be pass or fail")
    for k, pat in PATTERNS.items():
        if k in ev and not (isinstance(ev[k], str) and pat.fullmatch(ev[k])):
            raise MetricsError(f"field {k} does not match its pattern")
    for k in COUNTS:
        if k in ev:
            x = ev[k]
            if type(x) is not int or not 0 <= x <= MAX_COUNT:
                raise MetricsError(f"field {k} must be an integer from 0 to 10**15")
    for k in AMOUNTS:
        if k in ev:
            x = ev[k]
            if not _num(x) or not 0 <= x <= MAX_AMOUNT:
                raise MetricsError(f"field {k} must be a finite number from 0 to 10**12")
    for amount, unit in UNIT_OF.items():
        if (amount in ev) != (unit in ev):
            raise MetricsError(f"fields {amount} and {unit} go together")
    if not any(k in ev for k in (*COUNTS, *AMOUNTS, "validation")):
        raise MetricsError("an event needs at least one metric")
    if len(encode(ev)) > MAX_LINE:
        raise MetricsError("the event is too long")
    return ev


def encode(ev: dict) -> bytes:
    return (json.dumps(ev, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            + "\n").encode("ascii")


def parse_lines(data: bytes, now: float) -> list:
    """Every line of a store file, checked. A torn last line (no newline) is refused."""
    if not data:
        return []
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise MetricsError("the store is not UTF-8")
    if not text.endswith("\n"):
        raise MetricsError(f"line {text.count(chr(10)) + 1}: torn write (no final newline)")
    out = []
    for n, line in enumerate(text[:-1].split("\n"), 1):
        if len(line.encode("utf-8")) + 1 > MAX_LINE:
            raise MetricsError(f"line {n}: too long")
        try:
            ev = json.loads(line)
        except (ValueError, RecursionError):
            raise MetricsError(f"line {n}: not valid JSON")
        if not isinstance(ev, dict):
            raise MetricsError(f"line {n}: not an object")
        v = ev.get("v")
        if type(v) is int and v > VERSION:
            raise MetricsError(f"line {n}: written by a newer aw")
        try:
            check_event(ev, now)
        except MetricsError as exc:
            raise MetricsError(f"line {n}: {exc}") from None
        # Only the exact bytes `encode` writes are accepted: this also refuses padding and
        # duplicate keys, where json.loads would keep only the last value and hide the first.
        if encode(ev) != (line + "\n").encode("utf-8"):
            raise MetricsError(f"line {n}: not in the form aw writes")
        out.append(ev)
    return out


def _sum(group: list, key: str, absent_name: str):
    """The sum of one count over a bucket, or None when any call did not report it (a partial
    sum would pass for a measurement)."""
    vals = []
    for c in group:
        if absent_name in (c.get("absent") or ()) or c.get(key) is None:
            return None
        vals.append(c[key])
    return sum(vals)


def from_transcript(parsed: dict, base: dict, session_key: str) -> list:
    """One event per (model, UTC day) of a parsed Claude transcript (`wfpcache.parse`), main
    thread and subagents together. `base` holds the fields every event shares (v, task, provider,
    project...); `session_key` is the session id or the resolved path, hashed into `source` and
    never stored. A call without a time goes into a bucket of its own model on the day of the
    transcript's first time (`start`, else the first dated call), which appended calls never
    change, so a re-ingest replaces the same bucket instead of leaving the old one behind. A count some call did not
    report stays out of the event (not measured), and `raw_tokens` needs all four. Raises
    MetricsError when no time exists at all. Nothing here reads message text."""
    source = "claude:" + hashlib.sha256(session_key.encode("utf-8", "replace")).hexdigest()[:16]
    calls = parsed.get("calls") or []
    # `start` (the first timestamp in the file) is fixed once set, whatever is appended; the
    # first dated call is only the fallback, for a parse result without one.
    first_ts = parsed.get("start")
    if first_ts is None:
        first_ts = next((c["ts"] for c in calls if c.get("ts") is not None), None)
    if first_ts is None:
        raise MetricsError("the transcript has no timestamps, so its calls cannot be placed in "
                           "a day")

    def day_of(ts):
        return dt.datetime.fromtimestamp(ts, dt.timezone.utc).date().isoformat()

    buckets: dict = {}
    undated = []
    for c in calls:
        if c.get("ts") is None:
            undated.append(c)
        else:
            buckets.setdefault((c["model"], day_of(c["ts"])), []).append(c)
    for c in undated:  # always the anchor day: a later dated call must not move it
        buckets.setdefault((c["model"], day_of(first_ts)), []).append(c)
    out = []
    for (model, day), group in sorted(buckets.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        timed = [c["ts"] for c in group if c.get("ts") is not None]
        ev = dict(base)
        ev.update({"model": model, "source": source, "requests": len(group),
                   "at": min(timed) if timed else first_ts})
        for key, field, absent in (("input_tokens", "input", "input"),
                                   ("cached_input_tokens", "cache_read", "cache_read"),
                                   ("cache_creation_tokens", "cache_creation", "cache_creation"),
                                   ("output_tokens", "output", "output")):
            total = _sum(group, field, absent)
            if total is not None:
                ev[key] = total
        parts = [ev.get(k) for k in ("input_tokens", "cached_input_tokens",
                                     "cache_creation_tokens", "output_tokens")]
        if None not in parts:
            ev["raw_tokens"] = sum(parts)
        main = [c["input"] + c["cache_read"] + c["cache_creation"]
                for c in group if not c.get("sidechain")
                and not (set(c.get("absent") or ()) & {"input", "cache_read", "cache_creation"})]
        if main:
            ev["peak_context"] = max(main)
        if len(timed) > 1:
            ev["duration_s"] = max(timed) - min(timed)
        out.append(ev)
    return out
