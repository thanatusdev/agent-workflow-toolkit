"""Specialist role catalog: contracts, result validation, read-only flags and the brief.

Pure apart from `load`, which reads exactly one `roles/<name>.md` file when a role is invoked.
Nothing here reads `roles/` at import time. A role file is one fenced `json` block (the
contract) followed by the markdown body (the instructions).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import wfbudget
import wfroles

BUILTIN = ("scout", "planner", "implementer", "reviewer", "verifier", "security-reviewer",
           "integration")
READ_ONLY = ("scout", "planner", "reviewer", "verifier", "security-reviewer")
ROLES_DIR = Path(__file__).resolve().parent.parent / "roles"
MAX_RESULT_BYTES = 1 << 20
MAX_BODY_WORDS = 150
MAX_BRIEF_WORDS = 250
PLACEHOLDERS = ("<ID>", "<TASK>", "<REPORT>")
KEYS = ("name", "version", "purpose", "model_role", "budget_role", "effort", "permissions",
        "scope", "budget", "output", "done_when")
EFFORTS = ("low", "medium", "high")
PERMISSIONS = ("read-only", "write")
WRITE_SCOPES = ("none", "report", "owned", "worktree")
READ_ONLY_FLAGS = {
    "claude": ["--permission-mode", "plan"],
    "codex": ["--sandbox", "read-only"],
    "antigravity": ["--mode", "plan"],
    "gemini": None,  # CLI not installed where this was checked: no flag is guessed
}
_SCALARS = ("string", "int", "bool", "strings")
_BLOCK = re.compile(r"\A\s*```json[ \t]*\n(.*?)\n```[ \t]*\n?(.*)\Z", re.S)


class SpecialistError(Exception):
    """A role file, contract or result payload is unusable."""


def _no_dups(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        out[key] = value
    return out


def _bad_const(name):
    raise ValueError(f"{name} is not allowed")


def _loads(text: str, where: str):
    try:
        return json.loads(text, object_pairs_hook=_no_dups, parse_constant=_bad_const)
    except ValueError as exc:
        raise SpecialistError(f"{where}: invalid JSON: {exc}") from None


def parse(text: str, where: str) -> tuple[dict, str]:
    """Split a role file into (contract dict, body text). Raises SpecialistError."""
    m = _BLOCK.match(text)
    if not m:
        raise SpecialistError(f"{where}: must start with one fenced json block")
    doc = _loads(m.group(1), where)
    if not isinstance(doc, dict):
        raise SpecialistError(f"{where}: contract must be a JSON object")
    return doc, m.group(2).strip()


def _spec_errors(spec, path: str, nested: bool) -> list[str]:
    if isinstance(spec, str):
        return [] if spec in _SCALARS else [f"{path}: unknown spec {spec!r}"]
    if isinstance(spec, list):
        ok = spec and all(isinstance(v, str) and v for v in spec)
        return [] if ok else [f"{path}: enum must be a non-empty list of strings"]
    if isinstance(spec, dict):
        if nested:
            return [f"{path}: items cannot nest"]
        if set(spec) != {"items"} or not isinstance(spec["items"], dict) or not spec["items"]:
            return [f"{path}: object spec must be {{\"items\": {{field: spec}}}}"]
        errs = []
        for field, sub in spec["items"].items():
            errs += _spec_errors(sub, f"{path}.items.{field}", True)
        return errs
    return [f"{path}: spec must be a string, list or object"]


def _problems(c: dict, body: str, where: str) -> list[str]:
    errs: list[str] = []
    unknown = sorted(set(c) - set(KEYS))
    missing = [k for k in KEYS if k not in c]
    errs += [f"{where}: {k}: unknown key" for k in unknown]
    errs += [f"{where}: {k}: missing" for k in missing]
    if missing:
        return errs
    name = c["name"]
    if not isinstance(name, str) or name != Path(where).stem:
        errs.append(f"{where}: name: must equal the file name {Path(where).stem!r}")
    if type(c["version"]) is not int or c["version"] != 1:
        errs.append(f"{where}: version: must be 1")
    purpose = c["purpose"]
    if not isinstance(purpose, str) or not purpose.strip() or len(purpose) > 200:
        errs.append(f"{where}: purpose: non-empty string of at most 200 characters")
    if c["model_role"] not in wfroles.ROLES:
        errs.append(f"{where}: model_role: must be one of {', '.join(wfroles.ROLES)}")
    budget_roles = tuple(r for r in wfbudget.ROLES if r != "retry")
    if c["budget_role"] not in budget_roles:
        errs.append(f"{where}: budget_role: must be one of {', '.join(budget_roles)}")
    if c["effort"] not in EFFORTS:
        errs.append(f"{where}: effort: must be one of {', '.join(EFFORTS)}")
    if c["permissions"] not in PERMISSIONS:
        errs.append(f"{where}: permissions: must be one of {', '.join(PERMISSIONS)}")
    scope = c["scope"]
    if (not isinstance(scope, dict) or set(scope) != {"read", "write"}
            or scope["read"] != "repo" or scope["write"] not in WRITE_SCOPES):
        errs.append(f"{where}: scope: must be {{\"read\": \"repo\", \"write\": "
                    f"{'|'.join(WRITE_SCOPES)}}}")
        scope = None
    b = c["budget"]
    if (not isinstance(b, dict) or set(b) != {"context_tokens", "launches"}
            or any(type(b[k]) is not int for k in b)
            or b["context_tokens"] <= 0 or b["launches"] < 0):
        errs.append(f"{where}: budget: must be {{\"context_tokens\": int > 0, "
                    f"\"launches\": int >= 0}}")
    out = c["output"]
    if not isinstance(out, dict) or not out:
        errs.append(f"{where}: output: must be a non-empty object")
    else:
        for field, spec in out.items():
            errs += _spec_errors(spec, f"{where}: output.{field}", False)
    done = c["done_when"]
    if (not isinstance(done, list) or not done
            or not all(isinstance(s, str) and s.strip() for s in done)):
        errs.append(f"{where}: done_when: must be a non-empty list of non-empty strings")
    if isinstance(name, str) and c["permissions"] in PERMISSIONS:
        if (c["permissions"] == "read-only") != (name in READ_ONLY):
            errs.append(f"{where}: permissions: {name!r} must be "
                        f"{'read-only' if name in READ_ONLY else 'write'}")
    if c["permissions"] == "read-only" and scope and scope["write"] not in ("none", "report"):
        errs.append(f"{where}: scope.write: read-only role cannot use {scope['write']!r}")
    words = len(body.split())
    if not words:
        errs.append(f"{where}: body: empty")
    elif words > MAX_BODY_WORDS:
        errs.append(f"{where}: body: {words} words, over {MAX_BODY_WORDS}")
    for ph in PLACEHOLDERS:
        if ph in body:
            errs.append(f"{where}: body: must not contain {ph}")
    return errs


def validate(contract: dict, body: str, where: str) -> None:
    """Raise SpecialistError naming the file and key path of the first problem."""
    errs = _problems(contract, body, where)
    if errs:
        raise SpecialistError("; ".join(errs[:5]))


def load(name: str, root: Path = ROLES_DIR) -> tuple[dict, str]:
    """Read and validate one role file. Returns (contract, body)."""
    if name not in BUILTIN:
        raise SpecialistError(f"unknown role {name!r}; valid: {', '.join(BUILTIN)}")
    path = Path(root) / f"{name}.md"
    where = f"roles/{name}.md"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SpecialistError(f"{where}: unreadable: {exc.__class__.__name__}") from None
    contract, body = parse(text, where)
    validate(contract, body, where)
    return contract, body


def load_result(text: str | bytes) -> dict:
    """Parse a result payload: refuses duplicate keys, NaN/Infinity, > 1 MiB, non-objects."""
    if isinstance(text, bytes):
        if len(text) > MAX_RESULT_BYTES:
            raise SpecialistError("result: payload over 1 MiB")
        try:
            text = text.decode("utf-8")
        except UnicodeDecodeError:
            raise SpecialistError("result: not valid UTF-8") from None
    if len(text.encode("utf-8", "replace")) > MAX_RESULT_BYTES:
        raise SpecialistError("result: payload over 1 MiB")
    doc = _loads(text, "result")
    if not isinstance(doc, dict):
        raise SpecialistError("result: must be a JSON object")
    return doc


def _value_errors(spec, value, path: str) -> list[str]:
    if spec == "string":
        ok = isinstance(value, str) and value.strip()
        return [] if ok else [f"{path}: must be a non-empty string"]
    if spec == "int":
        ok = type(value) is int and value >= 0
        return [] if ok else [f"{path}: must be an integer >= 0"]
    if spec == "bool":
        return [] if isinstance(value, bool) else [f"{path}: must be a boolean"]
    if spec == "strings":
        ok = isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)
        return [] if ok else [f"{path}: must be a list of non-empty strings"]
    if isinstance(spec, list):
        return [] if value in spec and isinstance(value, str) else \
            [f"{path}: must be one of {', '.join(spec)}"]
    if not isinstance(value, list):
        return [f"{path}: must be a list of objects"]
    errs: list[str] = []
    fields = spec["items"]
    for i, item in enumerate(value):
        here = f"{path}[{i}]"
        if not isinstance(item, dict):
            errs.append(f"{here}: must be an object")
            continue
        errs += [f"{here}.{k}: unknown field" for k in sorted(set(item) - set(fields))]
        for k, sub in fields.items():
            if k not in item:
                errs.append(f"{here}.{k}: missing")
            else:
                errs += _value_errors(sub, item[k], f"{here}.{k}")
    return errs


def check_result(contract: dict, doc) -> list[str]:
    """Every problem with a result payload against the contract's output schema."""
    if not isinstance(doc, dict):
        return ["result: must be a JSON object"]
    spec = contract["output"]
    errs = [f"{k}: unknown field" for k in sorted(set(doc) - set(spec))]
    for field, sub in spec.items():
        if field not in doc:
            errs.append(f"{field}: missing")
        else:
            errs += _value_errors(sub, doc[field], field)
    return errs


# the executable to start by hand (antigravity's is `agy`); a test pins it to providers.PROVIDERS
EXECUTABLES = {"claude": "claude", "codex": "codex", "antigravity": "agy", "gemini": "gemini"}


def permission(provider: str, contract: dict, via_orca: bool = True) -> dict:
    """Level is `supported`, `advisory` or `unavailable`; never claims enforcement through Orca."""
    if provider not in READ_ONLY_FLAGS:
        raise SpecialistError(f"unknown provider {provider!r}")
    if contract["permissions"] != "read-only":
        return {"level": "supported", "flags": [], "note": ""}
    flags = READ_ONLY_FLAGS[provider]
    role = contract["name"]
    if flags is None:
        return {"level": "unavailable", "flags": [],
                "note": f"{role} is read-only: unavailable for {provider} (no known flag); "
                        "advisory prompt line only"}
    if not via_orca:
        return {"level": "supported", "flags": list(flags), "note": ""}
    return {"level": "advisory", "flags": list(flags),
            "note": f"{role} is read-only: advisory (orca passes no CLI permission flag); "
                    f"to enforce, start {EXECUTABLES[provider]} yourself with {' '.join(flags)}"}


def _shape(spec) -> str:
    if isinstance(spec, list):
        return "|".join(spec)
    if isinstance(spec, dict):
        return "[{" + ", ".join(f"{k}: {_shape(v)}" for k, v in spec["items"].items()) + "}]"
    return spec


def brief(contract: dict, body: str, schema: bool = True) -> str:
    """A short block appended after the existing prompt, so the cacheable prefix is unchanged.
    `schema` false drops the role's output shape and done-when lines: the caller states the one
    shape it accepts."""
    scope, bud = contract["scope"], contract["budget"]
    if contract["permissions"] == "read-only":
        perm = "read-only: change no repository file; write only your report"
    else:
        perm = "write"
    shape = "{" + ", ".join(f"{k}: {_shape(v)}" for k, v in contract["output"].items()) + "}"
    done = "; ".join(contract["done_when"])
    return "\n".join([
        f"Role: {contract['name']}. {contract['purpose']}",
        f"Permissions: {perm}.",
        f"Scope: read {scope['read']}, write {scope['write']}.",
        f"Budget (advisory): {bud['context_tokens']} context tokens, "
        f"{bud['launches']} launches.",
        *([f"Done when: {done}.",
           f"Output: end your report with one fenced json block shaped {shape}."]
          if schema else []),
        "",
        body,
    ])
