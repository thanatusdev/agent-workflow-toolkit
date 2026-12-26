"""Pure aggregation for `report`: launch counts per budget profile from the local ledgers.

Only what the ledgers hold is counted. Tokens, cost and elapsed time are not recorded
anywhere the toolkit can read, so they are always "not measured"; nothing here estimates
a saving. No task id, repo path or prompt text is returned, only counts."""
from __future__ import annotations

import datetime
import decimal
import re

import wfmetrics

NOT_MEASURED = "not measured"
PROFILES = ("eco", "balanced", "deep")
ROLES = ("planner", "implementer", "reviewer", "reconciler", "retry")
AGENTS = ("claude", "codex", "antigravity", "gemini")


def _label(value, known: tuple) -> str:
    """Only a known name is shown; anything else (a migrated or edited ledger) is "other"."""
    return value if value in known else "other"


def summarize(ledgers: list[dict]) -> dict:
    """Per profile: tasks, launches, launches by role and by agent. `skipped` counts ledgers
    that were not objects or had no launch list."""
    out = {"profiles": {}, "skipped": 0}
    for led in ledgers:
        launches = led.get("launches") if isinstance(led, dict) else None
        if not isinstance(launches, list):
            out["skipped"] += 1
            continue
        seen = set()  # profiles this ledger launched under, so a task counts once per profile
        for e in launches:
            if not isinstance(e, dict):
                continue
            # each launch records the profile it ran under; older entries take the ledger's
            raw = e.get("profile", led.get("profile"))
            prof = raw if raw in PROFILES else "unknown"
            row = out["profiles"].setdefault(prof, {"tasks": 0, "launches": 0, "roles": {},
                                                    "agents": {}})
            if prof not in seen:
                seen.add(prof)
                row["tasks"] += 1
            row["launches"] += 1
            for key, field, known in (("roles", "role", ROLES), ("agents", "agent", AGENTS)):
                name = _label(e.get(field), known)
                row[key][name] = row[key].get(name, 0) + 1
    return out


def render(summary: dict) -> list[str]:
    lines = ["Launches per budget profile (from the local ledgers; counts only):"]
    profs = summary["profiles"]
    if not profs:
        lines.append("  no launches recorded")
    for name in [p for p in PROFILES if p in profs] + [p for p in profs if p not in PROFILES]:
        r = profs[name]
        mix = ", ".join(f"{k} {v}" for k, v in sorted(r["roles"].items()))
        lines.append(f"  {name}: {r['tasks']} task(s), {r['launches']} launch(es)"
                     + (f"; {mix}" if mix else ""))
    if summary["skipped"]:
        lines.append(f"  {summary['skipped']} ledger(s) unreadable or without launches, skipped")
    lines += ["", "Comparison: single-agent vs eco / balanced / deep",
              f"  tokens: {NOT_MEASURED}", f"  cost: {NOT_MEASURED}",
              f"  elapsed time: {NOT_MEASURED}",
              f"  single-agent baseline: {NOT_MEASURED} (no run recorded without the workflow)",
              "  Providers do not expose these to the toolkit, so no saving is claimed. "
              "See README, Measuring."]
    return lines


# ---- metrics view (issue #62, Part 2): events from the local store plus ledger launches ----
SUM_COUNTS = tuple(k for k in wfmetrics.COUNTS if k != "peak_context")


def _pat(key: str, value) -> bool:
    """Matches its pattern and does not look like a secret: ledger text is as untrusted as an
    event, and the store's own filter would have refused it."""
    return (isinstance(value, str) and bool(wfmetrics.PATTERNS[key].fullmatch(value))
            and not wfmetrics._secret(value))


_sanitize_name = wfmetrics.safe_name


def ledger_launches(ledgers: list, task_name) -> list:
    """Row inputs from the ledgers, `[(file name, doc)]`: one per launch entry. Nothing is
    read that the legacy view does not read; values outside their patterns become `other`.
    `task_name` is workflow.worktree_name, passed in to keep this module pure."""
    out = []
    for fname, doc in ledgers:
        if not isinstance(doc, dict) or not isinstance(doc.get("launches"), list):
            continue
        m = re.search(r"@([0-9a-f]{8})\.json$", fname if isinstance(fname, str) else "")
        project = m.group(1) if m else "norepo"
        repo = doc.get("repo")
        name = _sanitize_name(re.split(r"[\\/]", repo.rstrip("/\\"))[-1]) \
            if isinstance(repo, str) and repo else None
        for e in doc["launches"]:
            if not isinstance(e, dict):
                continue
            try:
                task = task_name(str(e.get("task")))
            except Exception:  # an unusable task name is not worth failing a read-only report
                task = None
            prof = e.get("profile", doc.get("profile"))
            row = {"task": task if _pat("task", task) else "other",
                   "provider": e.get("agent") if e.get("agent") in wfmetrics.PROVIDERS else "other",
                   "role": e.get("role") if e.get("role") in wfmetrics.ROLES else "other",
                   "profile": prof if prof in wfmetrics.PROFILES else "other",
                   "model": "unknown", "project": project, "launches": 1}
            if name:
                row["project_name"] = name
            at = e.get("at")
            if isinstance(at, (int, float)) and not isinstance(at, bool) and at == at \
                    and abs(at) < 4e9:
                row["at"] = at
            out.append(row)
    return out


def _day(at) -> str:
    if at is None:
        return "unknown"
    return datetime.datetime.fromtimestamp(at, datetime.timezone.utc).strftime("%Y-%m-%d")


def _week(at) -> str:
    if at is None:
        return "unknown"
    iso = datetime.datetime.fromtimestamp(at, datetime.timezone.utc).isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def dedupe(events: list) -> list:
    """Source-tagged events (Part 3) count only as the last line for their (source, model, day)."""
    last = {}
    for i, ev in enumerate(events):
        if "source" in ev:
            last[(ev["source"], ev.get("model"), _day(ev.get("at")))] = i
    return [ev for i, ev in enumerate(events)
            if "source" not in ev or last[(ev["source"], ev.get("model"), _day(ev.get("at")))] == i]


def _real(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x == x


def _covered(ev: dict, run: dict) -> bool:
    """A transcript event (`at` is its first call) whose duration overlaps a run event's span."""
    at, d = ev.get("at"), ev.get("duration_s")
    if "source" not in ev or not _real(d) or not _real(at):
        return False
    return any(a <= at + d and at <= b
               for a, b in run.get((ev.get("task"), ev.get("provider"), ev.get("project")), ()))


def aggregate(events: list, launches: list, by: list, filters: dict, since: str | None,
              until: str | None) -> list:
    """Rows keyed by `by` (provider is always a key, so nothing is summed across providers).
    `since`/`until` are UTC `YYYY-MM-DD`, inclusive. A source-tagged event (Part 3) counts only
    as the last line for its (source, model, day), and adds no duration_s where a workflow run
    event of the same task, provider and project overlapping in time has one."""
    by = list(by) + (["provider"] if "provider" not in by else [])
    evs = dedupe(events)
    # a transcript event spans the same work as a run event of the same (task, provider, project)
    # whose time overlaps it: keep its duration unless one does not, so time is never counted twice
    run = {}
    for e in evs:
        d, at = e.get("duration_s"), e.get("at")
        if "source" not in e and _real(d) and _real(at):  # a run event's `at` is its end
            run.setdefault((e.get("task"), e.get("provider"), e.get("project")), []).append((at - d, at))
    items = [({k: v for k, v in ev.items() if k != "duration_s"}
              if _covered(ev, run) else ev, True) for ev in evs]
    items += [(la, False) for la in launches]
    names, groups = {}, {}
    for it, is_event in items:
        at = it.get("at")
        day = _day(at)
        if since and (day == "unknown" or day < since) or until and (day == "unknown" or day > until):
            continue
        vals = {k: it.get(k) or "unknown" for k in wfmetrics.DIMS}
        vals["day"], vals["week"] = day, _week(at)
        if any(vals.get(k) != v for k, v in filters.items() if k != "project") or (
                "project" in filters and filters["project"] not in
                (it.get("project"), it.get("project_name"))):
            continue
        if it.get("project_name"):
            names[it.get("project")] = it["project_name"]
        key = tuple(vals[k] for k in by)
        g = groups.setdefault(key, {"events": [], "launches": 0})
        if is_event:
            g["events"].append(it)
        else:
            g["launches"] += it.get("launches", 1)
    rows = []
    for key in sorted(groups):
        g = groups[key]
        evs = g["events"]
        row = {"key": dict(zip(by, key)), "events": len(evs),
               "launches": g["launches"] or None}
        if "project" in row["key"] and row["key"]["project"] in names:
            row["project_name"] = names[row["key"]["project"]]
        for k in (*SUM_COUNTS, "duration_s"):
            vs = [e[k] for e in evs if k in e]
            row[k] = {"value": sum(vs), "observed": len(vs)} if vs else None
        vs = [e["peak_context"] for e in evs if "peak_context" in e]
        row["peak_context"] = {"value": max(vs), "observed": len(vs)} if vs else None
        passed = sum(1 for e in evs if e.get("validation") == "pass")
        failed = sum(1 for e in evs if e.get("validation") == "fail")
        row["validation"] = {"pass": passed, "fail": failed} if passed + failed else None
        for amount, unit in wfmetrics.UNIT_OF.items():
            per = {}
            for e in evs:
                if amount in e:
                    d = per.setdefault(e[unit], {"unit": e[unit], "value": 0, "observed": 0})
                    d["value"] += e[amount]
                    d["observed"] += 1
            row["usage" if amount == "usage_delta" else "billable"] = \
                [per[u] for u in sorted(per)] or None
        rows.append(row)
    return rows


def _num(x):
    """A float to 10 significant digits, so the text and the JSON show the same value."""
    return x if isinstance(x, int) else float(format(x, ".10g"))


def _fmt(x) -> str:
    if isinstance(x, int):
        return str(x)
    text = format(x, ".10g")
    return format(decimal.Decimal(text), "f") if "e" in text else text  # never 4e-07


def _cov(d: dict, n: int) -> str:
    return f" ({d['observed']} of {n} events)" if d["observed"] < n else ""


def _line(label: str, d, n: int) -> str:
    return f"{label}: {wfmetrics.NOT_MEASURED}" if d is None else \
        f"{label}: {_fmt(d['value'])}{_cov(d, n)}"


def _period_text(period: dict) -> str:
    if not period or not (period.get("since") or period.get("until")):
        return ""
    return f"; {period.get('since') or 'start'} to {period.get('until') or 'now'}"


def _row_lines(r: dict) -> list:
    out = []
    title = ", ".join(f"{k} {v}" for k, v in r["key"].items())
    if r.get("project_name"):
        title += f" ({r['project_name']})"
    n = r["events"]
    out.append(f"  {title}")
    out.append(f"    events: {n}")
    out.append("    launches: " + (_fmt(r["launches"]) if r["launches"]
                                   else wfmetrics.NOT_MEASURED + " (aw sees only its own launches)"))
    out.append("    " + _line("raw processed tokens", r["raw_tokens"], n))
    parts = (("input", "input_tokens"), ("cached input", "cached_input_tokens"),
             ("cache creation", "cache_creation_tokens"), ("output", "output_tokens"),
             ("reasoning", "reasoning_tokens"))
    out.append("    input / cached input / cache creation / output / reasoning: " + " / ".join(
        wfmetrics.NOT_MEASURED if r[k] is None else _fmt(r[k]["value"]) + (
            f" ({r[k]['observed']} of {n})" if r[k]["observed"] < n else "")
        for _, k in parts))
    for label, k in (("peak context", "peak_context"), ("requests", "requests"),
                     ("duration (s)", "duration_s"), ("rework", "rework")):
        out.append("    " + _line(label, r[k], n))
    v = r["validation"]
    out.append("    validation: " + (wfmetrics.NOT_MEASURED if v is None
                                     else f"{v['pass']} pass, {v['fail']} fail"))
    for label, k in (("billable", "billable"), ("usage delta (advisory)", "usage")):
        if r[k] is None:
            out.append(f"    {label}: {wfmetrics.NOT_MEASURED}")
        for d in r[k] or []:
            out.append(f"    {label}: {_fmt(d['value'])} {d['unit']}{_cov(d, n)}")
    return out


def _signed(x) -> str:
    return wfmetrics.NOT_MEASURED if x is None else ("+" if x > 0 else "") + _fmt(x)


def _trend_line(t: dict) -> str:
    return "    vs previous week: " + ", ".join(f"{k} {_signed(v['delta'])}" for k, v in t.items())


def _block(rows: list, trend) -> list:
    out = []
    for i, r in enumerate(rows):
        out += _row_lines(r)
        if trend is not None:
            out.append(_trend_line(trend[i]))
    return out


def render_metrics(rows: list, by: list, period: dict, rollup=None, trend=None,
                   rollup_trend=None) -> list:
    keys = list(by) + (["provider"] if "provider" not in by else [])
    out = [f"Metrics by {', '.join(keys)} (UTC; local store and launch ledgers; per provider, "
           f"never summed across providers{_period_text(period)}):"]
    if not rows:
        return out + ["  no events recorded"]
    out += _block(rows, trend)
    if rollup is not None:
        out += ["All projects (per provider):"] + _block(rollup, rollup_trend)
    return out


def metrics_json(rows: list, by: list, period: dict, rollup=None, trend=None,
                 rollup_trend=None) -> dict:
    def clean(x):
        if isinstance(x, float):
            return _num(x)
        if isinstance(x, dict):
            return {k: clean(v) for k, v in x.items()}
        if isinstance(x, list):
            return [clean(v) for v in x]
        return x

    def with_trend(rs, ts):
        return rs if ts is None else [dict(r, trend=t) for r, t in zip(rs, ts)]
    keys = list(by) + (["provider"] if "provider" not in by else [])
    out = {"version": 1, "by": keys, "period": dict(period or {}),
           "rows": clean(with_trend(rows, trend))}
    if rollup is not None:
        out["rollup"] = clean(with_trend(rollup, rollup_trend))
    return out


def pair(prev, cur) -> dict:
    """`{baseline, enhanced, delta}`; the delta is null unless both sides are measured."""
    d = cur - prev if prev is not None and cur is not None else None
    if isinstance(d, float):
        d = 0 if _num(cur) == _num(prev) else d
    return {"baseline": prev, "enhanced": cur, "delta": None if d is None else _num(d)}


def _values(r: dict) -> dict:
    """The comparable numbers of a row, `None` where not measured."""
    out = {"events": r["events"], "launches": r["launches"]}
    for k in (*SUM_COUNTS, "duration_s", "peak_context"):
        out[k] = r[k]["value"] if r[k] else None
    v = r["validation"]
    out["validation_pass"], out["validation_fail"] = (v["pass"], v["fail"]) if v else (None, None)
    for k in ("billable", "usage"):
        for d in r[k] or []:
            out[f"{k}[{d['unit']}]"] = d["value"]
    return out


_FIXED_DELTAS = ("events", "launches", *SUM_COUNTS, "duration_s", "peak_context",
                 "validation_pass", "validation_fail")


def trend(rows: list, keys: list) -> list:
    """Per row, `pair(previous ISO week, this week)` for each metric: the row with the same other
    keys and the calendar week before (never just the previous row). A missing side is None."""
    index = {tuple(r["key"].get(k) for k in keys): r for r in rows}
    out = []
    for r in rows:
        week = r["key"].get("week", "")
        m = re.fullmatch(r"(\d{4})-W(\d{2})", week)
        prev = None
        if "day" in r["key"] and "week" not in r["key"]:  # the same weekday a week before
            try:
                dd = datetime.date.fromisoformat(r["key"]["day"]) - datetime.timedelta(days=7)
                prev = index.get(tuple(dd.isoformat() if k == "day" else r["key"].get(k)
                                       for k in keys))
            except ValueError:
                pass
        elif m:
            try:
                d = datetime.date.fromisocalendar(int(m[1]), int(m[2]), 1) - datetime.timedelta(days=7)
            except ValueError:
                d = None
            if d:
                iso = d.isocalendar()
                pk = tuple(f"{iso[0]}-W{iso[1]:02d}" if k == "week" else r["key"].get(k)
                           for k in keys)
                prev = index.get(pk)
        cur_v = _values(r)
        prev_v = _values(prev) if prev else {}
        out.append({k: pair(prev_v.get(k), cur_v.get(k))
                    for k in sorted({*cur_v, *prev_v})})
    return out


_NUM_COLS = (*SUM_COUNTS, "duration_s", "peak_context")


def _cell(x):
    """A CSV cell: numbers stay numbers; a string is printable ASCII and never starts like a
    formula (`= + - @`, tab, return), which spreadsheets would run."""
    if x is None:
        return wfmetrics.NOT_MEASURED
    if isinstance(x, str):
        x = "".join(c if " " <= c <= "~" else f"\\x{ord(c):02x}" for c in x)
        return "'" + x if x[:1] in ("=", "+", "-", "@") else x
    return _num(x) if isinstance(x, float) else x


def metrics_csv(rows: list, by: list, rollup=None, trend=None, rollup_trend=None) -> list:
    """Header plus one list per row (and per rollup row, with project `all`). One row per
    provider and unit group, never merged. A missing metric is `not measured`, its count 0."""
    keys = list(by) + (["provider"] if "provider" not in by else [])
    all_rows = [(r, t) for r, t in zip(rows, trend or [None] * len(rows))]
    if rollup is not None:
        all_rows += [(r, t) for r, t in zip(rollup, rollup_trend or [None] * len(rollup))]
    units = sorted({f"{k}[{d['unit']}]" for r, _ in all_rows for k in ("billable", "usage")
                    for d in r[k] or []})
    wow = sorted({*_FIXED_DELTAS, *(m for _, t in all_rows if t for m in t)})
    header = [*keys, "project_name", "events", "launches"]
    for c in _NUM_COLS:
        header += [c, c + "_observed"]
    header += ["validation_pass", "validation_fail"]
    for u in units:
        header += [u, u + "_observed"]
    if trend is not None:
        header += [m + "_wow_delta" for m in wow]
    out = [[_cell(h) for h in header]]
    for i, (r, t) in enumerate(all_rows):
        key = dict(r["key"])
        if rollup is not None and i >= len(rows):
            key["project"] = "all"
        line = [key.get(k) for k in keys] + [r.get("project_name") or "", r["events"], r["launches"]]
        for c in _NUM_COLS:
            line += [r[c]["value"], r[c]["observed"]] if r[c] else [None, 0]
        v = r["validation"]
        line += [v["pass"], v["fail"]] if v else [None, None]
        per = {f"{k}[{d['unit']}]": d for k in ("billable", "usage") for d in r[k] or []}
        for u in units:
            line += [per[u]["value"], per[u]["observed"]] if u in per else [None, 0]
        if trend is not None:
            line += [t[m]["delta"] if t and m in t else None for m in wow]
        out.append([_cell(x) for x in line])
    return out
