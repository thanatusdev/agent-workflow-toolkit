"""Pure aggregation for `report`: launch counts per budget profile from the local ledgers.

Only what the ledgers hold is counted. Tokens, cost and elapsed time are not recorded
anywhere the toolkit can read, so they are always "not measured"; nothing here estimates
a saving. No task id, repo path or prompt text is returned, only counts."""
from __future__ import annotations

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
