"""Role presets, routing config validation and the task classifier. Pure: no subprocess, network
or file access (the caller reads the config files and passes the parsed documents in).

A role (smol, planner, implementer, ...) maps to (provider, model, effort) under a preset (eco,
balanced, deep, custom). Layers of user config override the built-in table per field, and the
command-line flags override those. Nothing here calls a model: the classifier is arithmetic over
signals the user states.
"""
from __future__ import annotations

ROLES = ("default", "smol", "planner", "scout", "implementer", "reviewer", "verifier",
         "reconciler", "documentation", "deep")
PRESETS = ("eco", "balanced", "deep", "custom")
LADDER = ("eco", "balanced", "deep")
DEFAULT_PRESET = "balanced"
FIELDS = ("provider", "model", "effort")
PROVIDER_NAMES = ("claude", "codex", "antigravity", "gemini")  # checked against the table in tests

_C, _X, _A = "claude", "codex", "antigravity"
_SOL, _SON, _OPUS = "gpt-6.2-sol", "claude-sonnet-5-5", "claude-opus-5-5"
_HYD, _NEO = "gemini-4-hydrogen", "gemini-4-neon"
_TABLE = {  # role: (eco, balanced, deep)
    "default": ((_X, _SOL, "low"), (_X, _SOL, "medium"), (_C, _OPUS, "high")),
    "smol": ((_A, _HYD, "low"), (_X, _SOL, "low"), (_X, _SOL, "medium")),
    "planner": ((_C, _SON, "low"), (_C, _SON, "medium"), (_C, _OPUS, "high")),
    "scout": ((_A, _HYD, "low"), (_A, _NEO, "medium"), (_A, _NEO, "high")),
    "implementer": ((_X, _SOL, "low"), (_X, _SOL, "medium"), (_X, _SOL, "high")),
    "reviewer": ((_X, _SOL, "medium"), (_X, _SOL, "high"), (_C, _OPUS, "high")),
    "verifier": ((_X, _SOL, "low"), (_X, _SOL, "medium"), (_X, _SOL, "high")),
    "reconciler": ((_X, _SOL, "medium"), (_C, _SON, "medium"), (_C, _OPUS, "high")),
    "documentation": ((_A, _HYD, "low"), (_A, _HYD, "low"), (_A, _NEO, "medium")),
    "deep": ((_C, _OPUS, "medium"), (_C, _OPUS, "high"), (_C, _OPUS, "high")),
}
BUILTIN = {name: {role: _TABLE[role][i] for role in ROLES}
           for i, name in enumerate(LADDER)}
BUILTIN["custom"] = dict(BUILTIN["balanced"])  # users edit it in config

AMBIGUITY = {"low": 0, "medium": 1, "high": 5}
DEPENDENCIES = {"low": 0, "medium": 1, "high": 2}
RISK = {"low": 0, "medium": 2, "high": 5}
LEVELS = ("low", "medium", "high")


class RolesError(Exception):
    """A config or input problem; the message says what and where."""


def _token_ok(value) -> bool:
    return isinstance(value, str) and bool(value) and not any(
        c.isspace() or not c.isprintable() for c in value)


def _k(key) -> str:
    """A config key as printable text: a lone surrogate or control character is escaped."""
    return ascii(key)[1:-1]


def validate(doc, where: str) -> dict:
    """Strict schema check of one routing.json document; returns it, or raises RolesError."""
    if not isinstance(doc, dict):
        raise RolesError(f"{where}: must be a JSON object")
    unknown = sorted(set(doc) - {"version", "preset", "presets", "roles"})
    if unknown:
        raise RolesError(f"{where}: unknown key(s) {unknown}; allowed: "
                         "['preset', 'presets', 'roles', 'version']")
    if "version" in doc and (type(doc["version"]) is not int or doc["version"] != 1):
        raise RolesError(f"{where}: version must be the integer 1")
    if "preset" in doc and doc["preset"] not in PRESETS:
        raise RolesError(f"{where}: preset must be one of {list(PRESETS)}")
    presets = doc.get("presets", {})
    if not isinstance(presets, dict):
        raise RolesError(f"{where}: presets must be an object")
    groups = [(f"presets.{_k(pname)}", pname, roles) for pname, roles in presets.items()]
    if "roles" in doc:
        groups.append(("roles", None, doc["roles"]))
    for base, pname, roles in groups:
        if pname is not None and pname not in PRESETS:
            raise RolesError(f"{where}: {base}: unknown preset; use {list(PRESETS)}")
        if not isinstance(roles, dict):
            raise RolesError(f"{where}: {base} must be an object")
        for role, entry in roles.items():
            path = f"{base}.{_k(role)}"
            if role not in ROLES:
                raise RolesError(f"{where}: {path}: unknown role; use {list(ROLES)}")
            if not isinstance(entry, dict) or not entry:
                raise RolesError(f"{where}: {path} must be a non-empty object with keys from "
                                 f"{list(FIELDS)}")
            bad = sorted(set(entry) - set(FIELDS))
            if bad:
                raise RolesError(f"{where}: {path}: unknown key(s) {bad}; allowed: "
                                 f"{list(FIELDS)}")
            for key, value in entry.items():
                if key == "provider":
                    if value not in PROVIDER_NAMES:
                        raise RolesError(f"{where}: {path}.provider must be one of "
                                         f"{list(PROVIDER_NAMES)}")
                elif value is not None and not _token_ok(value):
                    raise RolesError(f"{where}: {path}.{key} must be a non-empty string without "
                                     "whitespace or control characters, or null")
    return doc


def active_preset(flag: str | None, layers: list) -> tuple[str, str]:
    """(preset, source): the flag, else the last layer that sets one, else the default."""
    if flag is not None:
        return flag, "flag"
    found = (DEFAULT_PRESET, "default")
    for source, doc in layers:
        if doc and "preset" in doc:
            found = (doc["preset"], source)
    return found


def _apply(cur: dict, src: dict, entry: dict, source: str) -> None:
    prov = entry.get("provider")
    if prov is not None:
        if prov != cur["agent"]:  # model and effort fit the old provider only
            cur["agent"], cur["model"], cur["effort"] = prov, None, None
            src["model"] = src["effort"] = source
        src["agent"] = source
    for field in ("model", "effort"):
        if field in entry:
            cur[field] = entry[field]
            src[field] = source


def _entries(doc, role: str, preset: str) -> list:
    """One layer's entries for a role, lowest precedence first: roles.<r>, presets.<p>.<r>."""
    doc = doc or {}
    found = [(doc.get("roles") or {}).get(role), ((doc.get("presets") or {}).get(preset) or {})
             .get(role)]
    return [e for e in found if e]


def configured(role: str, preset: str, layers: list) -> bool:
    """True when a config layer (not the built-in table) sets the role for this preset."""
    return any(_entries(doc, role, preset) for _, doc in layers)


def resolve(role: str, preset: str, layers: list, agent: str | None = None,
            model: str | None = None, effort: str | None = None) -> dict:
    """Built-in row, then each layer (lowest first), then the flags; per field."""
    if role not in ROLES:
        raise RolesError(f"unknown role '{role}'; valid roles: {', '.join(ROLES)}")
    if preset not in PRESETS:
        raise RolesError(f"unknown preset '{preset}'; valid presets: {', '.join(PRESETS)}")
    provider, mdl, eff = BUILTIN[preset][role]
    cur = {"agent": provider, "model": mdl, "effort": eff}
    src = {"agent": "preset", "model": "preset", "effort": "preset"}
    for source, doc in layers:
        for entry in _entries(doc, role, preset):
            _apply(cur, src, entry, source)
    over = [n for n, v in (("agent", agent), ("model", model), ("effort", effort))
            if v is not None]
    flags = {k: v for k, v in (("model", model), ("effort", effort)) if v is not None}
    if agent is not None:
        flags["provider"] = agent
    if flags:
        _apply(cur, src, flags, "flag")
    return {"role": role, "preset": preset, **cur, "sources": src, "overridden": over}


def next_preset(preset: str) -> str:
    if preset == "custom":
        raise RolesError("custom has no next preset; pass --preset")
    if preset not in LADDER:
        raise RolesError(f"unknown preset '{preset}'")
    i = LADDER.index(preset)
    if i + 1 >= len(LADDER):
        raise RolesError("already deep; escalate by hand: split the task or ask the user")
    return LADDER[i + 1]


def classify(signals: dict) -> dict:
    """Score the stated signals. Keys (all optional, lowest value when absent): ambiguity,
    dependencies, risk (low|medium|high), components (int >= 1), public_interface (bool),
    failures (int >= 0)."""
    def level(name, table):
        v = signals.get(name, "low")
        if v not in table:
            raise RolesError(f"{name} must be one of {list(LEVELS)}")
        return v, table[v]

    components = signals.get("components", 1)
    failures = signals.get("failures", 0)
    if type(components) is not int or components < 1:
        raise RolesError("components must be an integer >= 1")
    if type(failures) is not int or failures < 0:
        raise RolesError("failures must be an integer >= 0")
    amb, dep, risk = (level("ambiguity", AMBIGUITY), level("dependencies", DEPENDENCIES),
                      level("risk", RISK))
    public = bool(signals.get("public_interface", False))
    points = [("ambiguity", amb[0], amb[1]),
              ("components", str(components), 0 if components == 1 else 1 if components < 4 else 2),
              ("dependencies", dep[0], dep[1]),
              ("risk", risk[0], risk[1]),
              ("public_interface", "yes" if public else "no", 5 if public else 0),
              ("failures", str(failures), 0 if failures == 0 else 2 if failures == 1 else 5)]
    score = sum(p for _, _, p in points)
    if score == 0:
        tier, role, mode = "small", "smol", "one agent"
    elif score < 5:
        tier, role, mode = "normal", "default", "one agent; reviewer if the risk is medium"
    else:
        tier, role, mode = "risky", "deep", "planner, then implementer, plus an independent reviewer"
    return {"tier": tier, "score": score, "role": role, "mode": mode, "points": points}
