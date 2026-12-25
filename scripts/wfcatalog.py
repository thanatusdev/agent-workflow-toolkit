"""Custom role and workflow-template catalog (#68): discovery, strict reading, precedence.

A custom role is a specialist role file (`roles/<name>.md`, see wfspecialist); a template is a
workflow file (`workflows/<name>.json`, see wfgraph). Layers, lowest precedence first: the
toolkit's own `roles/` (builtin), the global `<config>/agent-workflow/<kind>/` and the project's
`<repo>/.agent-workflow/<kind>/`. The first definition found wins whole (project, global,
builtin); fields are never merged. Nothing here is executable: validation commands stay
limited to wfgraph's code constants, which no layer can change.

A project file is untrusted: it may only narrow what it overrides (see `_narrowing`). A global
file is the user's own and is only schema-checked. Pure apart from reading files; the callers
pass `layers`, a list of (source, directory) with the lowest precedence first.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
from pathlib import Path

import wfbudget
import wfgraph
import wfroles
import wfspecialist

ROLE_MAX_BYTES = 16 * 1024
TEMPLATE_MAX_BYTES = 64 * 1024
MAX_ENTRIES = 64
NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,47}")
MARKER = ".agent-workflow.json"  # the ownership sidecar of a scaffold directory
SUFFIX = {"roles": ".md", "workflows": ".json"}
CAP = {"roles": ROLE_MAX_BYTES, "workflows": TEMPLATE_MAX_BYTES}
# names a custom role may not take: every other task role and every model role
RESERVED = (set(wfgraph.ROLES) | set(wfroles.ROLES)) - set(wfspecialist.BUILTIN)
_EFFORT = {v: i for i, v in enumerate(wfspecialist.EFFORTS)}
_SCOPE = {v: i for i, v in enumerate(wfspecialist.WRITE_SCOPES)}


class CatalogError(Exception):
    """A definition is unusable; the caller turns it into a refusal (exit 2)."""


def _show(s) -> str:
    s = str(s)
    return s if s.isprintable() else repr(s)


def check_name(name: str, what: str = "name") -> str:
    """The one check applied to a name before it is joined to any path."""
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise CatalogError(f"invalid {what} {_show(name)!r}: use a lowercase letter, then "
                           "lowercase letters, digits or '-' (at most 48 characters)")
    return name


def sha256(data: bytes | None) -> str | None:
    return hashlib.sha256(data).hexdigest() if data is not None else None


# --------------------------------------------------------------------------- strict reading

def _check_dir(source: str, d: Path) -> bool:
    """True when `d` is a directory to scan. A project layer may not be reached through a symlink
    (the repository could point it outside itself); a global one may (dotfile managers)."""
    parts = [d.parent, d] if source == "project" else [d]
    for p in parts:
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise CatalogError(f"{_show(p)}: cannot read: {exc.__class__.__name__}") from None
        if source == "project" and stat.S_ISLNK(st.st_mode):
            raise CatalogError(f"{_show(p)}: a project directory may not be a symlink")
    if not d.is_dir():
        raise CatalogError(f"{_show(d)}: not a directory")
    return True


def read_definition(path: Path, cap: int) -> str | None:
    """The file's text, or None when it does not exist. Refuses a symlink, anything but a regular
    file, a file over `cap` bytes and bad UTF-8. Never blocks on a named pipe."""
    try:
        mode = os.lstat(path).st_mode
        if stat.S_ISLNK(mode):
            raise CatalogError(f"{_show(path)}: a symlink; replace it with a regular file")
        if not stat.S_ISREG(mode):
            raise CatalogError(f"{_show(path)}: not a regular file")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        why = "a symlink" if exc.errno == errno.ELOOP else f"cannot read: {exc.__class__.__name__}"
        raise CatalogError(f"{_show(path)}: {why}") from None
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise CatalogError(f"{_show(path)}: not a regular file")
        raw = fh.read(cap + 1)
    if len(raw) > cap:
        raise CatalogError(f"{_show(path)}: larger than {cap} bytes")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise CatalogError(f"{_show(path)}: not valid UTF-8") from None


def scan(kind: str, layers: list) -> list[str]:
    """Sorted names of every definition file in the layers (at most 64 entries per directory).
    Dotfiles (the ownership marker) are skipped; a right-suffix file with a bad name is refused."""
    names: set[str] = set()
    for source, d in layers:
        if not _check_dir(source, d):
            continue
        with os.scandir(d) as it:
            entries = sorted(e.name for e in it if not e.name.startswith("."))
        if len(entries) > MAX_ENTRIES:
            raise CatalogError(f"{_show(d)}: {len(entries)} entries, over the {MAX_ENTRIES} limit")
        for n in entries:
            if n.endswith(SUFFIX[kind]):
                names.add(check_name(n[:-len(SUFFIX[kind])], f"file name {_show(n)!r} in {_show(d)}:"))
    return sorted(names)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _printable(contract: dict, body: str, where: str) -> None:
    """No control character may reach a terminal from a role (the body keeps newline and tab)."""
    if not all(s.isprintable() for s in _strings(contract)) \
            or not body.replace("\n", "").replace("\t", "").isprintable():
        raise CatalogError(f"{where}: contains a control character")


# --------------------------------------------------------------------------- roles

def _narrowing(base: dict, new: dict, where: str, custom: bool) -> list[str]:
    """Problems with a project definition that overrides `base['contract']`: it may only lower
    effort, write scope and budgets, tighten permissions (custom names only), and re-word."""
    b, n = base["contract"], new
    errs = []
    for key in ("name", "version", "model_role", "budget_role", "output"):
        if n[key] != b[key]:
            errs.append(f"{where}: {key}: must equal the {base['source']} definition")
    if n["scope"]["read"] != b["scope"]["read"]:
        errs.append(f"{where}: scope.read: must equal the {base['source']} definition")
    if _EFFORT[n["effort"]] > _EFFORT[b["effort"]]:
        errs.append(f"{where}: effort: {n['effort']} is above {b['effort']} "
                    f"({base['source']}); a project may only lower it")
    if _SCOPE[n["scope"]["write"]] > _SCOPE[b["scope"]["write"]]:
        errs.append(f"{where}: scope.write: {n['scope']['write']} is above "
                    f"{b['scope']['write']} ({base['source']}); a project may only lower it")
    for key in ("context_tokens", "launches"):
        if n["budget"][key] > b["budget"][key]:
            errs.append(f"{where}: budget.{key}: {n['budget'][key]} is above "
                        f"{b['budget'][key]} ({base['source']}); a project may only lower it")
    if n["permissions"] != b["permissions"] and not (
            custom and b["permissions"] == "write" and n["permissions"] == "read-only"):
        errs.append(f"{where}: permissions: may only change from write to read-only, and only "
                    f"for a custom role (the {base['source']} definition is {b['permissions']})")
    return errs


def _role_chain(name: str, layers: list, override: tuple | None = None) -> list[dict]:
    """Every definition of `name`, lowest precedence first, each validated. `override` is
    (source, text) to use in place of that layer's file (checking a file before it is written)."""
    check_name(name, "role name")
    builtin = name in wfspecialist.BUILTIN
    if not builtin and name in RESERVED:
        raise CatalogError(f"role name {name!r} is reserved (a task or model role)")
    chain: list[dict] = []
    try:
        if builtin:
            c, b = wfspecialist.load(name)
            chain.append({"source": "builtin", "path": wfspecialist.ROLES_DIR / f"{name}.md",
                          "contract": c, "body": b})
        for source, d in layers:
            path = d / f"{name}.md"
            if override and override[0] == source:
                text = override[1]
            elif not _check_dir(source, d):
                continue
            else:
                text = read_definition(path, ROLE_MAX_BYTES)
            if text is None:
                continue
            where = _show(path)
            if len(text.encode("utf-8")) > ROLE_MAX_BYTES:
                raise CatalogError(f"{where}: larger than {ROLE_MAX_BYTES} bytes")
            contract, body = wfspecialist.parse(text, where)
            wfspecialist.validate(contract, body, where, custom=not builtin)
            _printable(contract, body, where)
            if source == "project":
                if chain:
                    errs = _narrowing(chain[-1], contract, where, not builtin)
                    if errs:
                        raise CatalogError("; ".join(errs))
                elif contract["permissions"] == "write" \
                        and contract["budget_role"] in wfbudget.CHECKERS:
                    raise CatalogError(f"{where}: budget_role: a new project write role may "
                                       f"not use {contract['budget_role']!r}")
            chain.append({"source": source, "path": path, "contract": contract, "body": body})
    except wfspecialist.SpecialistError as exc:
        raise CatalogError(str(exc)) from None
    return chain


def _winner(chain: list[dict]) -> dict:
    top = dict(chain[-1])
    top["shadows"] = [(e["source"], e["path"]) for e in reversed(chain[:-1])]
    return top


def find_role(name: str, layers: list, override: tuple | None = None) -> dict | None:
    chain = _role_chain(name, layers, override)
    return _winner(chain) if chain else None


def lookup_role(name: str, layers: list) -> dict:
    """The winning definition: {source, path, contract, body, shadows}. Only this name's files
    are read, so a broken unrelated file never blocks it."""
    role = find_role(name, layers)
    if role is None:
        raise CatalogError(f"unknown role {name!r}")
    return role


def list_roles(layers: list) -> list[dict]:
    """Every role (builtin order, then custom by name); any invalid file raises."""
    extra = [n for n in scan("roles", layers) if n not in wfspecialist.BUILTIN]
    return [lookup_role(n, layers) for n in (*wfspecialist.BUILTIN, *extra)]


def render_role(contract: dict, body: str) -> bytes:
    return ("```json\n" + json.dumps(contract, indent=2) + "\n```\n\n" + body + "\n").encode()


# --------------------------------------------------------------------------- templates

def custom_roles(data, role_layers: list) -> dict:
    """{name: role} for every task role outside the task roles wfgraph knows, found in the
    catalog. An unknown name is left out, so validation reports it."""
    found: dict = {}
    tasks = data.get("tasks") if isinstance(data, dict) else None
    for t in tasks if isinstance(tasks, list) else []:
        name = t.get("role") if isinstance(t, dict) else None
        if isinstance(name, str) and name not in wfgraph.ROLES and name not in found \
                and NAME_RE.fullmatch(name) and name not in RESERVED:
            role = find_role(name, role_layers)
            if role:
                found[name] = role
    return found


def read_only_flags(roles: dict) -> dict:
    return {n: r["contract"]["permissions"] == "read-only" for n, r in roles.items()}


def parse_template(text: str, where: str, role_layers: list) -> dict:
    """The validated workflow data; raises CatalogError listing every problem."""
    try:
        data = wfgraph.graph.loads(text, where)
    except wfgraph.WorkflowError as exc:
        raise CatalogError("; ".join(exc.errors)) from None
    errors = wfgraph.validate(data, custom=read_only_flags(custom_roles(data, role_layers)))
    if errors:
        raise CatalogError(f"{where} is not a valid workflow:\n"
                           + "\n".join(f"  - {e}" for e in errors))
    return data


def _template_chain(name: str, layers: list, role_layers: list,
                    override: tuple | None = None) -> list[dict]:
    check_name(name, "template name")
    chain = []
    for source, d in layers:
        path = d / f"{name}.json"
        if override and override[0] == source:
            text = override[1]
        elif not _check_dir(source, d):
            continue
        else:
            text = read_definition(path, TEMPLATE_MAX_BYTES)
        if text is None:
            continue
        if len(text.encode("utf-8")) > TEMPLATE_MAX_BYTES:
            raise CatalogError(f"{_show(path)}: larger than {TEMPLATE_MAX_BYTES} bytes")
        data = parse_template(text, _show(path), role_layers)
        chain.append({"source": source, "path": path, "data": data, "text": text})
    return chain


def find_template(name: str, layers: list, role_layers: list,
                  override: tuple | None = None) -> dict | None:
    chain = _template_chain(name, layers, role_layers, override)
    if not chain:
        return None
    top = dict(chain[-1])
    top["shadows"] = [(e["source"], e["path"]) for e in reversed(chain[:-1])]
    return top


def lookup_template(name: str, layers: list, role_layers: list) -> dict:
    t = find_template(name, layers, role_layers)
    if t is None:
        raise CatalogError(f"unknown template {name!r}")
    return t


def list_templates(layers: list, role_layers: list) -> list[dict]:
    """Every template by name; any invalid file raises."""
    return [dict(lookup_template(n, layers, role_layers), name=n)
            for n in scan("workflows", layers)]


# --------------------------------------------------------------------------- ownership marker

def read_marker(d: Path) -> dict:
    """{file name: sha256} the toolkit wrote into scaffold directory `d` (empty when none)."""
    text = read_definition(d / MARKER, 16 * 1024)
    if text is None:
        return {}
    try:
        files = json.loads(text)["files"]
        if not isinstance(files, dict) or not all(isinstance(v, str) for v in files.values()):
            raise ValueError("'files' must map names to hashes")
    except (ValueError, KeyError, TypeError) as exc:
        raise CatalogError(f"{_show(d / MARKER)} is unreadable ({exc}); fix or remove it by hand") \
            from None
    return files


def render_marker(version: str, files: dict) -> bytes:
    return (json.dumps({"toolkit_version": version, "files": dict(sorted(files.items()))},
                       indent=2) + "\n").encode()
