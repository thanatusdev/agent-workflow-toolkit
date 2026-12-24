"""Prompt-cache measurement from Claude Code transcripts (issue #61). Pure: no I/O, process,
network or clock; it takes lines and values. `aw prompt-cache` does the reading and printing."""
from __future__ import annotations

import datetime as dt
import json
from typing import Iterable

METRICS = {"claude": "supported", "codex": "unavailable", "antigravity": "unavailable",
           "gemini": "unavailable"}
# Native retention flags a provider documents: (settings key, allowed values).
RETENTION = {"claude": ("promptCacheTtl", ("5m", "1h"))}

MISS_MIN = 1024      # fewer cached tokens than this cannot be told from noise
IDLE_GAP = 300       # seconds: the default cache lifetime
MAX_LINE = 8 * 1024 * 1024
COUNT_MAX = 10**12

REMEDIATION = {
    "model_switch": "pick the model at session start; to escalate, hand off (`aw release`, then "
                    "`aw switch <ID> <agent> --model M`) instead of `/model`.",
    "prefix_change": "tools, MCP servers, a deny rule, effort, fast mode or a skill `model` "
                     "changed. Keep them fixed mid-session; `/usage` names the likely cause.",
    "idle_gap": "the TTL expired. Hand off before long breaks, or opt in to "
                "`--prompt-cache-ttl 1h`, which has higher write cost.",
    "compaction": "a compaction rewrites the prefix; expected.",
    "opusplan": "`opusplan` switches the model on every plan-mode toggle, so the cache restarts "
                "each time. Use one model (for example `sonnet`) for the session.",
    "caching_disabled": "prompt caching is turned off by an environment setting; remove it "
                        "unless that is intended.",
    "duplicate_load": "the same instructions load twice at start; keep one copy or import it once.",
    "drift_settings": "can invalidate the cache mid-session; change it between sessions.",
    "drift_instructions": "applies to new sessions; sessions started before and after no longer "
                          "share a prefix.",
}


def check_retention(provider: str, value: str) -> str:
    """The settings key for a documented retention value; ValueError for anything else."""
    entry = RETENTION.get(provider)
    if entry is None:
        raise ValueError(f"{provider} has no documented prompt-cache retention setting")
    key, allowed = entry
    if value not in allowed:
        raise ValueError(f"{key} takes {' or '.join(allowed)}, not {value!r}")
    return key


def _count(value) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= COUNT_MAX:
        raise ValueError("malformed token count")
    return value


def _epoch(text) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        d = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.timestamp()


def parse(lines: Iterable[bytes]) -> dict:
    """{"calls", "compactions", "start", "skipped", "session"}; see the issue's interface."""
    calls: list[dict] = []
    compactions: list[int] = []
    seen: dict = {}  # message id -> index into calls
    session = None
    start = None
    skipped = 0
    for raw in lines:
        want_ts = start is None and b'"timestamp"' in raw
        has_usage = b'"usage"' in raw
        boundary = b"compact_boundary" in raw
        want_sid = session is None and b'"sessionId"' in raw
        if not (want_ts or has_usage or boundary or want_sid):
            continue
        counted = want_ts or has_usage or boundary  # a line read only for sessionId is not
        if len(raw) > MAX_LINE:
            skipped += counted
            continue
        try:
            rec = json.loads(raw)
        except (ValueError, RecursionError):
            skipped += counted
            continue
        if not isinstance(rec, dict):
            skipped += counted
            continue
        if want_ts:
            start = _epoch(rec.get("timestamp"))
        if session is None and isinstance(rec.get("sessionId"), str) and rec["sessionId"]:
            session = rec["sessionId"]
        if rec.get("type") == "system" and rec.get("subtype") == "compact_boundary":
            compactions.append(len(calls))
            continue
        if rec.get("type") != "assistant" or rec.get("isApiErrorMessage"):
            continue
        msg = rec.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
            continue
        model = msg.get("model")
        if model == "<synthetic>" or not isinstance(model, str):
            continue
        usage = msg["usage"]
        try:
            inp, read, creation = (_count(usage.get(k)) for k in (
                "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        except ValueError:
            skipped += 1
            continue
        try:
            out = None if usage.get("output_tokens") is None else _count(usage["output_tokens"])
        except ValueError:
            out = None  # absent or invalid: not measured, never 0
        absent = [name for name, k in (("input", "input_tokens"), ("cache_read",
                  "cache_read_input_tokens"), ("cache_creation", "cache_creation_input_tokens"))
                  if usage.get(k) is None]
        if inp + read + creation == 0:
            continue
        ident = msg.get("id") or rec.get("requestId")
        if isinstance(ident, str) and ident:
            if ident in seen:  # one line per content block repeats the same usage
                call = calls[seen[ident]]
                if out is not None:  # output grows: keep the max, never sum
                    call["output"] = out if call["output"] is None else max(call["output"], out)
                continue
            seen[ident] = len(calls)
        calls.append({"model": model, "input": inp, "cache_read": read,
                      "cache_creation": creation, "output": out,
                      "absent": absent, "ts": _epoch(rec.get("timestamp")),
                      "sidechain": rec.get("isSidechain") is True})
    return {"calls": calls, "compactions": compactions, "start": start, "skipped": skipped,
            "session": session}


def _totals(calls: list[dict]) -> dict:
    inp = sum(c["input"] for c in calls)
    read = sum(c["cache_read"] for c in calls)
    creation = sum(c["cache_creation"] for c in calls)
    whole = inp + read + creation
    return {"calls": len(calls), "input": inp, "cache_read": read, "cache_creation": creation,
            "hit_ratio": (read / whole) if whole else None}


def summarize(parsed: dict) -> dict:
    calls = parsed["calls"]
    main = [(i, c) for i, c in enumerate(calls) if not c["sidechain"]]
    subs = [c for c in calls if c["sidechain"]]
    models: list[str] = []
    for c in calls:
        if c["model"] not in models:
            models.append(c["model"])
    switches = sum(1 for (_, a), (_, b) in zip(main, main[1:]) if a["model"] != b["model"])
    misses = []
    for n, ((pi, prev), (ci, cur)) in enumerate(zip(main, main[1:]), start=2):
        expected = prev["cache_read"] + prev["cache_creation"]
        if expected < MISS_MIN or cur["cache_read"] >= expected // 2:
            continue
        if any(pi < b <= ci for b in parsed["compactions"]):
            cause = "compaction"
        elif prev["model"] != cur["model"]:
            cause = "model_switch"
        elif prev["ts"] is not None and cur["ts"] is not None \
                and cur["ts"] - prev["ts"] >= IDLE_GAP:
            cause = "idle_gap"
        else:
            cause = "prefix_change"
        misses.append({"call": n, "cause": cause, "reprocessed": expected - cur["cache_read"]})
    last = main[-1][1] if main else None
    cost = (last["input"] + last["cache_read"] + last["cache_creation"]) if last else None
    return {"last_model": last["model"] if last else None,
            "main": _totals([c for _, c in main]), "subagents": _totals(subs), "models": models,
            "model_switches": switches, "misses": misses, "switch_cost": cost,
            "skipped": parsed["skipped"]}
