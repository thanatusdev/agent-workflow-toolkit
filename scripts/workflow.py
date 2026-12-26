#!/usr/bin/env python3
"""agent-workflow: shared agent rules for Claude Code, Codex CLI, Antigravity and Gemini CLI.

Installs one managed block of global rules into each CLI's user-level instruction
file, and bootstraps small per-project agent docs. Python 3.9+ standard library only.

Every command that writes is a dry run unless --apply is given. See README.md.
Exit codes: 0 = clean / done, 1 = findings or pending changes, 2 = refused / unsafe.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import threading
import copy
import datetime as dt
import difflib
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the wfgraph package sits next to this file
_dwb = sys.dont_write_bytecode
sys.dont_write_bytecode = True  # importing the package must not write __pycache__ beside it
try:
    import wfbench  # noqa: E402
    import wfbudget  # noqa: E402
    import wfcatalog  # noqa: E402
    import wfcontext  # noqa: E402
    import wfdiscover  # noqa: E402
    import wfhooks  # noqa: E402
    import wfowner  # noqa: E402
    import wfpcache  # noqa: E402
    import wfmetrics  # noqa: E402
    import wfmstore  # noqa: E402
    import wfreport  # noqa: E402
    import wfspecialist  # noqa: E402
    import wfwatch  # noqa: E402
    import wfspill  # noqa: E402
    import wfgraph  # noqa: E402
    import wfreview  # noqa: E402
    import wfroles  # noqa: E402
finally:
    sys.dont_write_bytecode = _dwb

TOOLKIT_VERSION = "1.0.0"
TOOLKIT_ROOT = Path(__file__).resolve().parent.parent
RULES_FILE = TOOLKIT_ROOT / "global" / "AGENT_RULES.md"
TEMPLATES = TOOLKIT_ROOT / "templates"
SKILLS_DIR = TOOLKIT_ROOT / "skills"
SKILL_MARKER = ".agent-workflow.json"  # ownership record inside each installed skill directory

OK, CHANGES, REFUSED = 0, 1, 2
# target -> executable. Antigravity and Gemini CLI share ~/.gemini/GEMINI.md (managed once).
CLIS = {name: exe for name, (exe, _) in wfgraph.providers.PROVIDERS.items()}
CODEX_MAX_BYTES = 32 * 1024  # Codex default project_doc_max_bytes
ANTIGRAVITY_MAX_BYTES = 24_000  # Antigravity per-rule-file limit
MAX_IMPORT_HOPS = 4  # Claude Code import depth limit


class Refused(Exception):
    """The operation would be unsafe, or the target is ambiguous."""


# --------------------------------------------------------------------------- managed blocks

MARKER_LINE = re.compile(r"^\ufeff?\s*<!-- (BEGIN|END) agent-workflow:([a-z-]+)")
BEGIN_RE = re.compile(
    r"^\ufeff?\s*<!-- BEGIN agent-workflow:(?P<id>[a-z-]+) v=(?P<ver>[0-9A-Za-z.+-]+) "
    r"sha256=(?P<sha>[0-9a-f]{12})\b.*-->\s*$"
)
END_FMT = "<!-- END agent-workflow:{} -->"
BLOCK_NOTES = {
    "global": "managed by agent-workflow; edit global/AGENT_RULES.md in the toolkit and reinstall",
    "project": "managed by agent-workflow; links to the project's agent docs",
    "claude-adapter": "managed by agent-workflow; Claude Code entry point",
    "gemini-adapter": "managed by agent-workflow; Gemini CLI entry point",
}


def normalize(body: str) -> str:
    return body.replace("\r\n", "\n").strip("\n")


def body_hash(body: str) -> str:
    return hashlib.sha256(normalize(body).encode("utf-8")).hexdigest()[:12]


def render_block(block_id: str, body: str, nl: str = "\n") -> str:
    body = normalize(body)
    head = (f"<!-- BEGIN agent-workflow:{block_id} v={TOOLKIT_VERSION} "
            f"sha256={body_hash(body)} ({BLOCK_NOTES[block_id]}) -->")
    return nl.join([head, *body.split("\n"), END_FMT.format(block_id)]) + nl


def find_blocks(lines: list[str]) -> dict:
    """Return {block_id: (start, end, version, recorded_sha)}; raise Refused on bad markers."""
    blocks, open_ = {}, None
    for i, line in enumerate(lines):
        m = MARKER_LINE.match(line)
        if not m:
            continue
        kind, bid = m.groups()
        if kind == "BEGIN":
            if open_:
                raise Refused(f"nested BEGIN marker '{bid}' at line {i + 1} inside "
                              f"'{open_[0]}' opened at line {open_[1] + 1}")
            if bid in blocks:
                raise Refused(f"duplicate managed block '{bid}' at line {i + 1}")
            b = BEGIN_RE.match(line.rstrip("\r\n"))
            if not b:
                raise Refused(f"malformed BEGIN marker '{bid}' at line {i + 1}")
            open_ = (bid, i, b.group("ver"), b.group("sha"))
        else:
            if not open_ or open_[0] != bid:
                raise Refused(f"END marker '{bid}' at line {i + 1} has no matching BEGIN")
            if line.strip().lstrip("\ufeff") != END_FMT.format(bid):
                raise Refused(f"malformed END marker '{bid}' at line {i + 1}")
            blocks[bid] = (open_[1], i, open_[2], open_[3])
            open_ = None
    if open_:
        raise Refused(f"BEGIN marker '{open_[0]}' at line {open_[1] + 1} has no END marker")
    return blocks


def block_status(text: str, block_id: str, body: str | None = None) -> str:
    """absent | current | stale | modified (hand-edited inside the markers)."""
    lines = text.splitlines(keepends=True)
    blocks = find_blocks(lines)
    if block_id not in blocks:
        return "absent"
    start, end, _ver, sha = blocks[block_id]
    if body_hash("".join(lines[start + 1:end])) != sha:
        return "modified"
    if body is not None and sha != body_hash(body):
        return "stale"
    return "current"


def upsert_block(text: str, block_id: str, body: str, force: bool = False) -> tuple[str, str]:
    """Add or update one managed block; text outside the markers is kept byte for byte."""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    blocks = find_blocks(lines)
    block = render_block(block_id, body, nl)
    if block_id not in blocks:
        if text == "":
            return block, "add"
        sep = nl if text.endswith("\n") else nl + nl  # one blank line; removed again on uninstall
        return text + sep + block, "append"
    status = block_status(text, block_id, body)
    if status == "modified" and not force:
        raise Refused(f"managed block '{block_id}' was edited by hand; move your edits outside "
                      "the markers, or rerun with --force-modified to replace them")
    start, end, _ver, _sha = blocks[block_id]
    if status == "current":
        return text, "noop"
    return "".join(lines[:start]) + block + "".join(lines[end + 1:]), "update"


def remove_block(text: str, block_id: str, force: bool = False) -> tuple[str, bool]:
    lines = text.splitlines(keepends=True)
    blocks = find_blocks(lines)
    if block_id not in blocks:
        return text, False
    if block_status(text, block_id) == "modified" and not force:
        raise Refused(f"managed block '{block_id}' was edited by hand; rerun with "
                      "--force-modified to remove it anyway (a backup is kept)")
    start, end, _ver, _sha = blocks[block_id]
    if start > 0 and lines[start - 1].strip() == "":
        start -= 1  # the blank separator line added on append
    return "".join(lines[:start] + lines[end + 1:]), True


# --------------------------------------------------------------------------- safe file I/O

def sha256_bytes(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


def current_umask() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return mask


def atomic_write(path: Path, data: bytes, mode: int | None = None) -> None:
    """Write via a temp file in the same directory and os.replace; keep or default the mode."""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode if mode is not None else 0o666 & ~current_umask())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    try:  # make the rename itself durable; not every platform can open a directory
        dfd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def read_target(path: Path, follow_symlinks: bool = False) -> tuple[Path, str | None, int | None]:
    """Return (real path, text or None if missing, mode). Refuse anything unusual."""
    real = path
    if path.is_symlink():
        resolved = Path(os.path.realpath(path))
        if not follow_symlinks:
            raise Refused(f"{path} is a symlink to {resolved}; rerun with --follow-symlinks "
                          "to edit the file it points to (the link itself is kept)")
        if not resolved.exists():
            raise Refused(f"{path} is a dangling symlink to {resolved}")
        real = resolved
    if not real.exists():
        if not real.parent.is_dir():
            raise Refused(f"directory {real.parent} does not exist; is the CLI installed and "
                          "configured on this host? Create the directory yourself or skip this target")
        return real, None, None
    st = real.stat()
    if not stat.S_ISREG(st.st_mode):
        raise Refused(f"{real} is not a regular file")
    if st.st_nlink > 1:
        raise Refused(f"{real} has {st.st_nlink} hard links; an atomic replace would break them")
    try:
        text = real.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise Refused(f"{real} is not valid UTF-8") from None
    return real, text, stat.S_IMODE(st.st_mode)


# --------------------------------------------------------------------------- global targets

def strip_json_comments(text: str) -> str:
    """Remove // and /* */ comments outside strings (Gemini settings may contain them)."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
            out.append(ch)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def gemini_context_names(settings: Path) -> list[str] | None:
    """Configured Gemini context file names, or None when unset. Reads only that key."""
    if not settings.is_file():
        return None
    try:
        data = json.loads(strip_json_comments(settings.read_text(encoding="utf-8")))
    except (ValueError, UnicodeDecodeError):
        raise Refused(f"cannot parse {settings} to check the context file name") from None
    value = None
    if isinstance(data, dict):
        ctx = data.get("context")
        value = ctx.get("fileName") if isinstance(ctx, dict) else None
        if value is None:
            value = data.get("contextFileName")  # legacy top-level key
    if value is None:
        return None
    return [value] if isinstance(value, str) else [str(v) for v in value]


def resolve_target(name: str, home: Path, env: dict, gemini_file: str | None = None) -> dict:
    t = {"name": name, "path": None, "error": None, "warnings": [], "notes": []}
    if not shutil.which(CLIS[name], path=env.get("PATH", "")):
        t["warnings"].append(f"'{CLIS[name]}' not found on PATH; loading behavior is not "
                             "verified on this host")
    if name == "claude":
        cfg = env.get("CLAUDE_CONFIG_DIR")
        base = Path(cfg).expanduser() if cfg else home / ".claude"
        t["path"] = base / "CLAUDE.md"
        default = home / ".claude" / "CLAUDE.md"
        if cfg and default.exists() and default.resolve() != t["path"].resolve():
            t["warnings"].append(f"CLAUDE_CONFIG_DIR is set and {default} also exists; recent "
                                 "Claude Code versions may stop loading it (add "
                                 "'@~/.claude/CLAUDE.md' to the configured file if you rely on it)")
        imported = claude_imports(t["path"], home)
        if default.resolve() in imported:
            t["warnings"] = [w for w in t["warnings"] if not w.startswith("CLAUDE_CONFIG_DIR")]
        holder = global_block_holder(t["path"], imported)
        if holder is not None:
            t["notes"].append(f"the managed block is in {holder}, which {t['path'].name} "
                                 "imports; it is managed there")
            t["path"] = holder
        for policy in (Path("/Library/Application Support/ClaudeCode/CLAUDE.md"),
                       Path("/etc/claude-code/CLAUDE.md")):
            if policy.exists():
                t["warnings"].append(f"managed policy file {policy} exists and is loaded too")
    elif name == "codex":
        ch = env.get("CODEX_HOME")
        base = Path(ch).expanduser() if ch else home / ".codex"
        t["path"] = base / "AGENTS.md"
        override = base / "AGENTS.override.md"
        if override.is_file() and override.read_bytes().strip():
            t["error"] = (f"{override} is non-empty, so Codex uses it instead of AGENTS.md; a block "
                          "in AGENTS.md would be ignored. Merge or remove the override yourself, "
                          "or exclude codex with --targets")
    elif name == "antigravity":
        t["path"] = Path(gemini_file).expanduser() if gemini_file else home / ".gemini" / "GEMINI.md"
        if (home / ".gemini" / "AGENTS.md").exists():
            t["warnings"].append(f"{home / '.gemini' / 'AGENTS.md'} also exists; Antigravity "
                                 "loads both files as always-on global rules")
    elif name == "gemini":
        if gemini_file:
            t["path"] = Path(gemini_file).expanduser()
            t["warnings"].append("using the explicit --gemini-file path")
            return t
        if env.get("GEMINI_CLI_HOME"):
            t["error"] = ("GEMINI_CLI_HOME is set; its effect on the global context path is not "
                          "verified. Pass --gemini-file with the file Gemini CLI actually loads")
            return t
        base = home / ".gemini"
        t["path"] = base / "GEMINI.md"
        try:
            names = gemini_context_names(base / "settings.json")
        except Refused as exc:
            t["error"] = f"{exc}; pass --gemini-file to choose the file explicitly"
            return t
        if names is not None and "GEMINI.md" not in names:
            t["error"] = (f"Gemini context.fileName is {names}, which excludes GEMINI.md; pass "
                          "--gemini-file with the global file you want managed")
        elif names and len(names) > 1:
            t["warnings"].append(f"Gemini also loads {[n for n in names if n != 'GEMINI.md']}")
    return t


def claude_imports(path: Path, home: Path) -> list[Path]:
    """Files that `path` pulls in through Claude Code @-imports, transitively, in load order."""
    seen, out, frontier = {Path(os.path.realpath(path))}, [], [path]
    for _ in range(MAX_IMPORT_HOPS):
        nxt = []
        for f in frontier:
            try:
                text = f.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for imp in imports_of(text):
                p = _resolve_import(imp, f.parent, home)
                if p not in seen and p.is_file():
                    seen.add(p)
                    out.append(p)
                    nxt.append(p)
        frontier = nxt
    return out


GLOBAL_BEGIN_RE = re.compile(r"^\ufeff?\s*<!-- BEGIN agent-workflow:global\b", re.M)


def global_block_holder(path: Path, imported: list[Path]) -> Path | None:
    """The imported file holding the global block, when `path` itself has none.

    Installing into `path` too would load the rules twice in every session.
    """
    def has_block(f: Path) -> bool:
        try:
            return bool(GLOBAL_BEGIN_RE.search(f.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            return False
    if has_block(path):
        return None
    return next((f for f in imported if has_block(f)), None)


def select_targets(spec: str | None, env: dict) -> tuple[list[str], list[str]]:
    if spec:
        names = [n.strip() for n in spec.split(",") if n.strip()]
        bad = [n for n in names if n not in CLIS]
        if bad:
            raise Refused(f"unknown target(s) {bad}; choose from {sorted(CLIS)}")
        return names, []
    found = [n for n in CLIS if shutil.which(CLIS[n], path=env.get("PATH", ""))]
    notes = [f"{n}: skipped ('{CLIS[n]}' not on PATH; add it with --targets)"
             for n in CLIS if n not in found]
    if not found:
        raise Refused("no supported CLI found on PATH; name targets with --targets")
    return found, notes


def state_dir(home: Path, env: dict) -> Path:
    if env.get("AGENT_WORKFLOW_STATE_DIR"):
        return Path(env["AGENT_WORKFLOW_STATE_DIR"]).expanduser()
    base = Path(env["XDG_STATE_HOME"]).expanduser() if env.get("XDG_STATE_HOME") \
        else home / ".local" / "state"
    return base / "agent-workflow"


def new_backup_dir(home: Path, env: dict) -> Path:
    root = state_dir(home, env) / "backups"
    root.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for n in range(1000):
        candidate = root / (stamp if n == 0 else f"{stamp}-{n}")
        try:
            candidate.mkdir(mode=0o700)
            return candidate
        except FileExistsError:
            continue
    raise Refused("could not create a unique backup directory")


def _existing_ancestor(path: Path) -> Path:
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def _physical(path: Path, what: str = "target") -> Path:
    """The one identity of a path: its parent resolved through symlinks, then its own name. A
    `..` that follows a component not yet created cannot be resolved, so it is refused."""
    path = Path(path)
    if path.name in ("", ".", ".."):
        raise Refused(f"cannot determine the {what} {path}; nothing was changed")
    anc = _existing_ancestor(path.parent)
    rest = path.parent.parts[len(anc.parts):] if path.parent.parts[:len(anc.parts)] == anc.parts \
        else None
    if rest is None or ".." in rest:
        raise Refused(f"cannot determine the {what} {path}; nothing was changed")
    return Path(os.path.realpath(anc), *rest, path.name)


def write_with_backup(changes: list[dict], home: Path, env: dict, command: str) -> Path:
    """changes: {name, path, old (bytes|None), new (bytes|None = delete), mode, prune?}.

    Missing parent directories of new files are created (and removed again on rollback).
    `prune` names a directory to remove after a delete if that left it empty.
    """
    changes = [{**c, "path": _physical(c["path"]),
                **({"prune": _physical(c["prune"], "prune path")} if c.get("prune") else {})}
               for c in changes]  # one physical identity for the write, manifest and prune
    for c in changes:
        if not os.access(_existing_ancestor(c["path"].parent), os.W_OK) or (
                c["path"].exists() and not os.access(c["path"], os.W_OK)):
            raise Refused(f"{c['path']} is not writable; nothing was changed")
    bdir = new_backup_dir(home, env)
    entries = []
    for c in changes:
        backup = None
        if c["old"] is not None:
            backup = f"{c['name']}-{c['path'].name}"
            (bdir / backup).write_bytes(c["old"])
        entry = {"target": c["name"], "path": str(c["path"]), "existed": c["old"] is not None,
                 "backup": backup, "mode": c["mode"], "sha256_before": sha256_bytes(c["old"]),
                 "sha256_after": sha256_bytes(c["new"])}
        if c.get("prune"):
            entry["prune"] = str(c["prune"])
        entries.append(entry)
    manifest = {"toolkit_version": TOOLKIT_VERSION, "command": command,
                "created_at": dt.datetime.now(dt.timezone.utc).isoformat(), "entries": entries}
    try:  # restorable before anything changes; a failure here leaves every target untouched
        (bdir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", "utf-8")
    except OSError as exc:
        shutil.rmtree(bdir, ignore_errors=True)
        raise Refused(f"cannot write the backup manifest ({exc}); nothing was changed") from None
    done, made = [], []
    try:
        for c in changes:
            if c["new"] is None:
                c["path"].unlink()
            else:
                missing = []
                d = c["path"].parent
                while not d.exists():
                    missing.append(d)
                    d = d.parent
                for d in reversed(missing):
                    d.mkdir()
                    made.append(d)
                atomic_write(c["path"], c["new"], c["mode"])
            done.append(c)
    except OSError as exc:
        try:  # roll back the files already written, then drop the unused backup
            for c in done:
                if c["old"] is None:
                    c["path"].unlink()
                else:
                    atomic_write(c["path"], c["old"], c["mode"])
            for d in reversed(made):
                d.rmdir()
        except OSError:
            manifest["incomplete"] = f"write failed ({exc}) and rollback failed"
            (bdir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", "utf-8")
            raise Refused(f"write to {c['path']} failed ({exc}) and rollback failed; the "
                          f"original files are in {bdir}") from None
        shutil.rmtree(bdir, ignore_errors=True)
        raise Refused(f"write to {c['path']} failed ({exc}); rolled back, nothing changed") \
            from None
    for c in changes:
        if c["new"] is None and c.get("prune"):
            d, top = c["path"].parent, c["prune"]
            if top not in (d, *d.parents):  # not above the file: just that one directory
                d = top
            while True:  # from the file's directory up to `prune`, stopping at one still in use
                try:
                    d.rmdir()
                except OSError:
                    break
                if d == top:
                    break
                d = d.parent
    return bdir


# --------------------------------------------------------------------------- global skills

def toolkit_skills() -> dict[str, dict[str, bytes]]:
    """Skill name -> {relative path: bytes} for every file under skills/<name>/."""
    out = {}
    if not SKILLS_DIR.is_dir():
        return out
    for d in sorted(p for p in SKILLS_DIR.iterdir() if p.is_dir() and not p.name.startswith(".")):
        files = {}
        for f in sorted(d.rglob("*")):
            rel = f.relative_to(d)
            if f.is_file() and not any(part.startswith(".") for part in rel.parts):
                files[rel.as_posix()] = f.read_bytes()
        if "SKILL.md" in files:
            out[d.name] = files
    return out


def skill_roots(names: list[str], home: Path, env: dict, follow_symlinks: bool) -> list[dict]:
    """The user-level skill directories the selected CLIs read, each listed once.

    Claude Code reads <claude home>/skills. Codex, Antigravity and Gemini CLI share the
    cross-tool ~/.agents/skills.
    """
    roots: dict[str, dict] = {}
    for name in names:
        if name == "claude":
            cfg = env.get("CLAUDE_CONFIG_DIR")
            base = Path(cfg).expanduser() if cfg else home / ".claude"
            key, path = "claude", base / "skills"
        else:
            base, key, path = home, "agents", home / ".agents" / "skills"
        r = roots.setdefault(key, {"path": path, "base": base, "targets": [], "error": None,
                                   "warnings": []})
        r["targets"].append(name)
        if name == "gemini" and not any("Gemini CLI" in w for w in r["warnings"]):
            r["warnings"].append("Gemini CLI loading skills from ~/.agents/skills is not "
                                 "verified on this host")
    for r in roots.values():
        path = r["path"]
        if not r["base"].is_dir():
            r["error"] = (f"directory {r['base']} does not exist; is the CLI installed and "
                          "configured on this host? Create it yourself, exclude the target with "
                          "--targets, or pass --skip-skills")
        elif path.is_symlink():
            real = Path(os.path.realpath(path))
            if not follow_symlinks:
                r["error"] = (f"{path} is a symlink to {real}; rerun with --follow-symlinks to "
                              "install into the directory it points to")
            elif not real.is_dir():
                r["error"] = f"{path} is a symlink to {real}, which is not a directory"
            else:
                r["real"] = real
        elif path.exists() and not path.is_dir():
            r["error"] = f"{path} exists and is not a directory"
        r.setdefault("real", path)
    return list(roots.values())


def _read_marker(d: Path) -> dict:
    try:
        marker = json.loads((d / SKILL_MARKER).read_text(encoding="utf-8"))
        if not isinstance(marker.get("files"), dict):
            raise ValueError("no 'files' map")
        return marker
    except (OSError, ValueError) as exc:
        raise Refused(f"{d / SKILL_MARKER} is unreadable ({exc}); fix or remove it by hand") \
            from None


def _installed_file(path: Path) -> tuple[bytes | None, int | None]:
    if path.is_symlink():
        raise Refused(f"{path} is a symlink; remove it by hand or exclude the target")
    if not path.exists():
        return None, None
    st = path.stat()
    if not stat.S_ISREG(st.st_mode):
        raise Refused(f"{path} is not a regular file")
    if st.st_nlink > 1:
        raise Refused(f"{path} has {st.st_nlink} hard links; an atomic replace would break them")
    return path.read_bytes(), stat.S_IMODE(st.st_mode)


def plan_skill(root: Path, skill: str, files: dict[str, bytes] | None, mode: str,
               force: bool, linked_ok: set[Path]) -> dict:
    """Plan one skill in one root. files is None when the toolkit no longer ships it."""
    d = root / skill
    plan = {"skill": skill, "dir": d, "action": "noop", "status": "missing", "changes": [],
            "note": None}
    if d.is_symlink():
        real = Path(os.path.realpath(d))
        if real in linked_ok:
            plan.update(status="linked", note=f"symlink to {real}, which is managed there")
            return plan
        if mode == "uninstall":
            plan.update(status="foreign", note=f"symlink to {real}; left alone")
            return plan
        raise Refused(f"{d} is a symlink to {real}, not installed by agent-workflow; remove "
                      "it or exclude the target with --targets")
    exists = d.is_dir() and any(d.iterdir())
    if d.exists() and not d.is_dir():
        raise Refused(f"{d} exists and is not a directory")
    if exists and not (d / SKILL_MARKER).is_file():
        if mode == "uninstall":
            plan.update(status="foreign", note="not installed by agent-workflow; left alone")
            return plan
        raise Refused(f"{d} already exists and was not installed by agent-workflow (no "
                      f"{SKILL_MARKER}); rename it, or exclude the target with --targets or "
                      "--skip-skills")
    recorded: dict[str, str] = {}
    current: dict[str, tuple[bytes | None, int | None]] = {}
    marker_old = None
    if exists:
        marker = _read_marker(d)
        recorded = {str(k): str(v) for k, v in marker["files"].items()}
        marker_old, _ = _installed_file(d / SKILL_MARKER)
        for rel in set(recorded) | set(files or {}):
            current[rel] = _installed_file(d / rel)
        edited = sorted(rel for rel, sha in recorded.items()
                        if sha256_bytes(current[rel][0]) != sha)
        if edited:
            plan["status"] = "modified"
            if not force:
                raise Refused(f"{d}: {', '.join(edited)} changed since install; rerun with "
                              "--force-modified to replace or remove it")
        elif files is not None and recorded == {r: sha256_bytes(b) for r, b in files.items()}:
            plan["status"] = "current"
        else:
            plan["status"] = "stale"

    def change(rel: str, new: bytes | None) -> None:
        old, fmode = current.get(rel, (None, None)) if rel != SKILL_MARKER else \
            (marker_old, None)
        if old != new:
            plan["changes"].append({"name": f"skill:{skill}", "path": d / rel, "old": old,
                                    "new": new, "mode": fmode, "prune": d})

    if mode == "install":
        if files is None or plan["status"] == "current":
            return plan
        for rel, data in files.items():
            change(rel, data)
        for rel in recorded:
            if rel not in files:
                change(rel, None)
        marker = {"toolkit_version": TOOLKIT_VERSION, "skill": skill,
                  "files": {r: sha256_bytes(b) for r, b in files.items()}}
        change(SKILL_MARKER, (json.dumps(marker, indent=2) + "\n").encode("utf-8"))
        plan["action"] = "create" if not exists else "update"
    elif exists:
        for rel in recorded:
            change(rel, None)
        change(SKILL_MARKER, None)
        plan["action"] = "remove"
        leftovers = sorted(p.name for p in d.iterdir()
                           if p.name != SKILL_MARKER and p.name not in recorded)
        if leftovers:
            plan["note"] = f"keeps files it did not install: {', '.join(leftovers)}"
    return plan


def plan_skills(args, env: dict, home: Path, mode: str, check: bool = False) -> list[dict]:
    """One entry per skill root, with a plan per skill or an error.

    With check=True a refused skill gets status "modified" or "error: ..." instead of
    failing its whole root.
    """
    names, _ = select_targets(args.targets, env)
    ships = toolkit_skills()
    roots = skill_roots(names, home, env, check or args.follow_symlinks)
    # Where this run installs real files: a symlink to one of these is managed there.
    managed = {Path(os.path.realpath(r["real"])) / s for r in roots if not r["error"]
               for s in ships}
    for r in roots:
        r["skills"] = []
        if r["error"]:
            continue
        others = {m for m in managed if m.parent != Path(os.path.realpath(r["real"]))}
        names_here = set(ships)
        if mode == "uninstall" and r["real"].is_dir():
            names_here |= {p.name for p in r["real"].iterdir()
                           if (p / SKILL_MARKER).is_file() and not p.is_symlink()}
        for skill in sorted(names_here):
            files = ships.get(skill)
            if mode == "install" and files is None:
                continue
            try:
                r["skills"].append(plan_skill(r["real"], skill, files, mode,
                                              not check and args.force_modified, others))
            except Refused as exc:
                if not check:
                    r["error"], r["skills"] = str(exc), []
                    break
                status = "modified" if "changed since install" in str(exc) else f"error: {exc}"
                r["skills"].append({"skill": skill, "status": status})
    return roots


def print_skill_plan(roots: list[dict]) -> None:
    for r in roots:
        print(f"[skills: {', '.join(r['targets'])}] {r['path']}")
        if r["real"] != r["path"]:
            print(f"  resolves to: {r['real']}")
        for w in r["warnings"]:
            print(f"  warning: {w}")
        if r["error"]:
            print(f"  REFUSED: {r['error']}")
            continue
        for p in r["skills"]:
            n = sum(1 for c in p["changes"] if c["path"].name != SKILL_MARKER)
            files = f"{n} file{'s' if n != 1 else ''}"
            desc = {"create": f"install ({files})",
                    "update": f"update in place ({files} changed)",
                    "remove": "remove the files agent-workflow installed",
                    "noop": "no change" + (" (already current)"
                                           if p["status"] == "current" else "")}[p["action"]]
            print(f"  {p['skill']}: {desc}" + (f"; {p['note']}" if p["note"] else ""))


def plan_global(args, env: dict, home: Path, mode: str) -> tuple[list[dict], list[str]]:
    names, notes = select_targets(args.targets, env)
    rules = RULES_FILE.read_text(encoding="utf-8")
    plans, seen = [], {}
    for name in names:
        t = resolve_target(name, home, env, getattr(args, "gemini_file", None))
        if t["path"] is not None and t["path"] in seen:
            notes.append(f"{name}: same file as {seen[t['path']]}, handled once")
            continue
        if t["path"] is not None:
            seen[t["path"]] = name
        p = {**t, "real": None, "old": None, "new": None, "mode": None, "action": None}
        if not t["error"]:
            try:
                real, old, fmode = read_target(t["path"], args.follow_symlinks)
                p.update(real=real, old=old, mode=fmode)
                if mode == "install":
                    new, action = upsert_block(old or "", "global", rules, args.force_modified)
                    p.update(new=new, action="create" if old is None else action)
                elif old is None:
                    p["action"] = "noop"
                else:
                    new, removed = remove_block(old, "global", args.force_modified)
                    if not removed:
                        p["action"] = "noop"
                    elif new.strip() or t["path"].is_symlink():
                        p.update(new=new, action="remove-block")
                    else:
                        p.update(new=None, action="delete-file")
            except Refused as exc:
                p["error"] = str(exc)
        plans.append(p)
    return plans, notes


def print_plan(plans: list[dict], notes: list[str]) -> None:
    for p in plans:
        print(f"[{p['name']}] {p['path']}")
        if p["real"] and p["real"] != p["path"]:
            print(f"  resolves to: {p['real']}")
        for w in p["warnings"]:
            print(f"  warning: {w}")
        for n in p["notes"]:
            print(f"  note: {n}")
        if p["error"]:
            print(f"  REFUSED: {p['error']}")
            continue
        old, new, action = p["old"], p["new"], p["action"]
        n_block = len(render_block("global", RULES_FILE.read_text(encoding="utf-8")).splitlines())
        desc = {
            "noop": "no change (already current)" if old is not None else "no change",
            "create": f"create file containing the managed block ({n_block} lines)",
            "add": f"add managed block ({n_block} lines) to the empty file",
            "append": f"append managed block ({n_block} lines); existing text is left untouched",
            "update": "update managed block in place; text outside the markers is left untouched",
            "remove-block": "remove managed block; other text is left untouched",
            "delete-file": "delete file (it contains only the managed block)",
        }[action]
        print(f"  action: {desc}")
        if action == "update":
            diff = difflib.unified_diff(old.splitlines(), new.splitlines(), "current", "new",
                                        n=0, lineterm="")
            for line in list(diff)[2:]:
                print(f"    {line}")
    for n in notes:
        print(f"note: {n}")


def cmd_global_change(args, env: dict, home: Path, mode: str) -> int:
    plans, notes = plan_global(args, env, home, mode)
    roots = [] if args.skip_skills else plan_skills(args, env, home, mode)
    print_plan(plans, notes)
    print_skill_plan(roots)
    if any(p["error"] for p in plans) or any(r["error"] for r in roots):
        print("\nRefused: fix or exclude (--targets, --skip-skills) the targets above; "
              "nothing was written.")
        return REFUSED
    pending = [p for p in plans if p["action"] != "noop"]
    skill_changes = [c for r in roots for p in r["skills"] for c in p["changes"]]
    if not pending and not skill_changes:
        print("\nNothing to do.")
        return OK
    n_skills = sum(1 for r in roots for p in r["skills"] if p["changes"])
    what = " and ".join(part for n, part in ((len(pending), f"{len(pending)} file(s)"),
                                             (n_skills, f"{n_skills} skill(s)")) if n)
    if not args.apply:
        print(f"\nDry run: nothing written. Rerun with --apply to {mode} ({what}).")
        return CHANGES
    changes = [{"name": p["name"], "path": p["real"], "mode": p["mode"],
                "old": None if p["old"] is None else p["old"].encode("utf-8"),
                "new": None if p["new"] is None else p["new"].encode("utf-8")} for p in pending]
    changes += skill_changes
    bdir = write_with_backup(changes, home, env, f"{mode}-global")
    print(f"\nApplied to {what}. Backup id: {bdir.name}")
    print(f"Undo with: python3 {Path(__file__)} restore {bdir.name} --apply")
    return OK


def cmd_check_global(args, env: dict, home: Path) -> int:
    names, notes = select_targets(args.targets, env)
    rules = RULES_FILE.read_text(encoding="utf-8")
    problems, seen = 0, {}
    for name in names:
        t = resolve_target(name, home, env, args.gemini_file)
        if t["path"] is not None and t["path"] in seen:
            notes.append(f"{name}: same file as {seen[t['path']]}, checked once")
            continue
        if t["path"] is not None:
            seen[t["path"]] = name
        status = "error"
        try:
            if t["error"]:
                raise Refused(t["error"])
            path = t["path"]
            if path.is_symlink():
                path = Path(os.path.realpath(path))
            if not path.exists():
                status = "missing (file does not exist)"
            else:
                status = block_status(path.read_text(encoding="utf-8"), "global", rules)
                status = {"absent": "missing (no managed block)",
                          "stale": "stale (older rules; run install-global)",
                          "modified": "modified (edited inside the markers)"}.get(status, status)
        except (Refused, UnicodeDecodeError, OSError) as exc:
            status = f"error: {exc}"
        print(f"[{name}] {t['path']}: {status}")
        for w in t["warnings"]:
            print(f"  warning: {w}")
        for n in t["notes"]:
            print(f"  note: {n}")
        problems += status != "current"
    if "claude" in names:
        status = claude_settings_status(home, env)
        print(f"[claude settings] {claude_config_dir(home, env) / 'settings.json'}: {status}")
        problems += not (status == "current" or status.startswith("not installed"))
    if not args.skip_skills:
        args.follow_symlinks = args.force_modified = False
        for r in plan_skills(args, env, home, "install", check=True):
            line = f"[skills: {', '.join(r['targets'])}] {r['path']}:"
            if r["error"]:
                print(f"{line} error: {r['error']}")
                problems += 1
                continue
            parts = [f"{p['skill']} {p['status']}" for p in r["skills"]]
            problems += sum(p["status"] not in ("current", "linked") for p in r["skills"])
            print(f"{line} {', '.join(parts) or 'no skills shipped'}")
            for w in r["warnings"]:
                print(f"  warning: {w}")
    for n in notes:
        print(f"note: {n}")
    return OK if problems == 0 else CHANGES


def cmd_backups(args, env: dict, home: Path) -> int:
    root = state_dir(home, env) / "backups"
    ids = sorted(p.name for p in root.iterdir() if (p / "manifest.json").is_file()) \
        if root.is_dir() else []
    if not ids:
        print(f"No backups under {root}")
    for bid in ids:
        m = json.loads((root / bid / "manifest.json").read_text(encoding="utf-8"))
        print(f"{bid}  {m['command']}  " + ", ".join(e["path"] for e in m["entries"]))
    return OK


def cmd_restore(args, env: dict, home: Path) -> int:
    """Restore a backup. Budget files it touches are locked first, so a launch cannot reserve a
    slot between the restore's check and its write."""
    mpath = state_dir(home, env) / "backups" / args.backup_id / "manifest.json"
    budget = (state_dir(home, env) / "budget").resolve()
    with contextlib.ExitStack() as stack:
        if mpath.is_file():
            try:
                entries = json.loads(mpath.read_text(encoding="utf-8"))["entries"]
            except (OSError, ValueError, KeyError):
                entries = []
            for e in sorted({e.get("path", "") for e in entries}):
                if args.apply and budget in Path(e).resolve().parents:  # a dry run writes nothing
                    stack.enter_context(_locked(Path(e)))
        return _restore(args, env, home)


def _restore(args, env: dict, home: Path) -> int:
    bdir = state_dir(home, env) / "backups" / args.backup_id
    mpath = bdir / "manifest.json"
    if not mpath.is_file():
        print(f"Refused: no backup manifest at {mpath}")
        return REFUSED
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    changes, conflicts = [], []
    for e in manifest["entries"]:
        path = Path(e["path"])
        if path.is_symlink():
            conflicts.append(f"{path} is now a symlink; restore it by hand from {bdir}")
            continue
        if path.is_file() and path.stat().st_nlink > 1:
            conflicts.append(f"{path} now has hard links; restore it by hand from {bdir}")
            continue
        cur = path.read_bytes() if path.is_file() else None
        if sha256_bytes(cur) != e["sha256_after"] and not args.force:
            conflicts.append(f"{path} changed after backup {args.backup_id} was taken")
            continue
        target = (bdir / e["backup"]).read_bytes() if e["existed"] else None
        if target == cur:
            continue
        action = "restore previous content" if e["existed"] else "delete (created by the toolkit)"
        print(f"{path}: {action}")
        changes.append({"name": e["target"], "path": path, "old": cur, "new": target,
                        "mode": e["mode"] if cur is None else stat.S_IMODE(path.stat().st_mode),
                        "prune": Path(e["prune"]) if e.get("prune") and target is None
                        else None})
    for c in conflicts:
        print(f"REFUSED: {c} (inspect it, then use --force to restore anyway)")
    if conflicts:
        return REFUSED
    if not changes:
        print("Nothing to restore.")
        return OK
    if not args.apply:
        print("\nDry run: nothing written. Rerun with --apply.")
        return CHANGES
    new_bdir = write_with_backup(changes, home, env, f"restore {args.backup_id}")
    print(f"\nRestored. The state before this restore is saved as backup {new_bdir.name}.")
    return OK


# --------------------------------------------------------------------------- project docs

INSTRUCTION_FILES = ["AGENTS.md", "AGENTS.override.md", "CLAUDE.md", ".claude/CLAUDE.md",
                     "CLAUDE.local.md", "GEMINI.md"]
OTHER_AGENT_FILES = [".github/copilot-instructions.md", ".cursorrules", ".cursor/rules",
                     ".windsurfrules"]
ARCH_CANDIDATES = ["ARCHITECTURE.md", "docs/ARCHITECTURE.md", "docs/architecture.md",
                   "docs/architecture/README.md", "docs/architecture/index.md",
                   "docs/agent/ARCHITECTURE.md"]
ADR_DIRS = ["docs/adr", "docs/adrs", "docs/decisions", "adr", "doc/adr"]
CI_FILES = [".gitlab-ci.yml", "Jenkinsfile", ".circleci/config.yml", "azure-pipelines.yml",
            "bitbucket-pipelines.yml"]
BUILD_FILES = ["pubspec.yaml", "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle",
               "settings.gradle.kts", "pyproject.toml", "requirements.txt", "setup.py", "go.mod",
               "package.json", "pnpm-workspace.yaml", "turbo.json", "nx.json", "Cargo.toml",
               "Makefile", "justfile", "Taskfile.yml", "docker-compose.yml", "compose.yaml"]
LOCKFILES = {"pnpm-lock.yaml": "pnpm", "yarn.lock": "yarn", "bun.lockb": "bun",
             "bun.lock": "bun", "package-lock.json": "npm"}
CLAUDE_IMPORT = {"CLAUDE.md": "@AGENTS.md", ".claude/CLAUDE.md": "@../AGENTS.md"}


def _no_git_env() -> dict:
    """The shell's environment without any GIT_* variable: aw ignores them all, so a redirected
    GIT_DIR or an injected GIT_CONFIG_* never changes what a git call of aw reads or runs."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git(cwd: Path, *argv: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(cwd), *argv], capture_output=True, text=True,
                           timeout=30, env=_local_git_env())
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def git_toplevel(cwd: Path) -> str | None:
    """The repository root, keeping spaces a directory name may end with."""
    try:
        r = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
                           capture_output=True, timeout=30, env=_local_git_env())
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = os.fsdecode(r.stdout[:-1] if r.stdout.endswith(b"\n") else r.stdout)  # no \r translation
    return out if r.returncode == 0 and out else None


def project_root(path: str, allow_non_git: bool) -> Path:
    p = Path(path).expanduser().resolve()
    if not p.is_dir():
        raise Refused(f"{p} is not a directory")
    top = git_toplevel(p)
    if top:
        return Path(top).resolve()
    if allow_non_git:
        return p
    raise Refused(f"{p} is not inside a git repository; run 'git init' first, or pass "
                  "--allow-non-git")


def adapter_body(kind: str, import_line: str) -> str:
    cli = "Claude Code" if kind == "claude" else "Gemini CLI"
    return (f"{cli} entry point. Shared project instructions live in AGENTS.md; keep "
            f"{cli}-only notes outside this block.\n{import_line}")


# Where tasks live. "github": issues, sub-issues and handoff comments, configured by the two
# docs below (the paths and "Agent skills" block that mattpocock/skills' to-spec, to-tickets
# and triage read). "local": docs/agent/tasks/<ID>/TASK.md and HANDOFF.md.
TRACKERS = ("auto", "github", "local")
ISSUE_TRACKER_DOC = "docs/agents/issue-tracker.md"
TRIAGE_LABELS_DOC = "docs/agents/triage-labels.md"
GITHUB_REMOTE_RE = re.compile(r"github\.com[:/]", re.I)
ISSUE_RE = re.compile(r"#?([1-9][0-9]{0,9})")


def github_remote(root: Path) -> str | None:
    """The first remote URL on github.com (SSH host aliases like legacy.github.com included)."""
    for line in (git(root, "remote", "-v") or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and GITHUB_REMOTE_RE.search(parts[1]):
            return parts[1]
    return None


def repo_tracker(root: Path) -> str:
    """The tracker a bootstrapped repo uses: github once its issue-tracker doc exists."""
    return "github" if (root / ISSUE_TRACKER_DOC).is_file() else "local"


def issue_number(task_id: str) -> str | None:
    m = ISSUE_RE.fullmatch(task_id)
    return m.group(1) if m else None


def tasks_line(tracker: str) -> str:
    if tracker == "github":
        return ("- Tasks: GitHub issues on this repo, one branch `issue/<n>` per issue. Work too "
                "big for one session is a spec issue whose tickets are sub-issues, ordered by "
                "blocked-by links. Handoffs are `## Handoff` comments on the issue.")
    return ("- Task specs and handoffs: `docs/agent/tasks/<TASK-ID>/TASK.md` and `HANDOFF.md`, "
            "committed on the task branch. Blank forms are in `docs/agent/templates/`.")


def agent_skills_section(link) -> str:
    """The block mattpocock/skills' setup writes; its to-spec, to-tickets and triage read it."""
    return ("\n\n## Agent skills\n\n### Issue tracker\n\nGitHub issues, through the `gh` CLI. "
            f"See {link(ISSUE_TRACKER_DOC)}.\n\n### Triage labels\n\nThe five default roles, "
            f"each label named after its role. See {link(TRIAGE_LABELS_DOC)}.")


def project_block_body(arch: str, holder: str = "AGENTS.md", multi_agent: bool = False,
                       tracker: str = "local") -> str:
    """Links are written relative to the file that holds the block (e.g. .claude/CLAUDE.md)."""
    up = "../" * holder.count("/")
    link = lambda rel: f"[{rel}]({up}{rel})"  # noqa: E731
    body = ("## Agent workflow\n"
            f"{tasks_line(tracker)}\n"
            f"- Project state (milestones only): {link('docs/agent/PROJECT_STATE.md')}\n"
            f"- Architecture overview: {link(arch)}\n"
            f"- Reviews: {link('docs/agent/REVIEW_CHECKLIST.md')}")
    if multi_agent:
        body += ("\n- Choosing an agent, launch prompts, handoff between agents: "
                 f"{link('docs/agent/MULTI_AGENT.md')}")
    if tracker == "github":
        body += agent_skills_section(link)
    return body


def makefile_targets(path: Path) -> list[str]:
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)\s*:(?!=)", line)
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def inspect_project(root: Path) -> dict:
    exists = lambda rel: (root / rel).exists() or (root / rel).is_symlink()  # noqa: E731
    info = {
        "instructions": [f for f in INSTRUCTION_FILES if exists(f)],
        "other_agent_files": [f for f in OTHER_AGENT_FILES if exists(f)],
        "arch": next((f for f in ARCH_CANDIDATES if (root / f).is_file()), None),
        "adr": next((d for d in ADR_DIRS if (root / d).is_dir()), None),
        "ci": [f for f in CI_FILES if exists(f)],
        "build": [f for f in BUILD_FILES if exists(f)],
        "make_targets": [], "scripts": [], "pm": None,
    }
    wf = root / ".github" / "workflows"
    if wf.is_dir():
        info["ci"] += sorted(f".github/workflows/{p.name}" for p in wf.iterdir()
                             if p.suffix in (".yml", ".yaml"))
    if (root / "Makefile").is_file():
        info["make_targets"] = makefile_targets(root / "Makefile")
    if (root / "package.json").is_file():
        try:
            info["scripts"] = list(json.loads((root / "package.json").read_text("utf-8"))
                                   .get("scripts", {}))
        except (ValueError, AttributeError):
            pass
        info["pm"] = next((pm for lock, pm in LOCKFILES.items() if (root / lock).exists()), None)
    return info


def detected_section(info: dict) -> str:
    lines = []
    if info["make_targets"]:
        lines.append("  - Makefile targets: " + ", ".join(f"`make {t}`" for t in info["make_targets"][:15]))
    if info["scripts"]:
        runner = f"{info['pm']} run" if info["pm"] else "<package manager> run"
        lines.append(f"  - package.json scripts (`{runner} <name>`): "
                     + ", ".join(f"`{s}`" for s in info["scripts"][:15]))
    if info["build"]:
        lines.append("  - Build files at the repo root: " + ", ".join(info["build"]))
    if info["ci"]:
        lines.append("  - CI config (its commands are the best source): " + ", ".join(info["ci"]))
    if not lines:
        return ""
    return ("- TODO(agent-workflow): detected by bootstrap, nothing run or verified. Confirm the "
            "real commands above, then delete this list:\n" + "\n".join(lines) + "\n")


def render(template: str, values: dict) -> str:
    text = (TEMPLATES / template).read_text(encoding="utf-8")
    for key, val in values.items():
        text = text.replace("{{" + key + "}}", val)
    return text


def link_target(path: Path) -> Path | None:
    """For a symlinked instruction file, its resolved path; else None."""
    return Path(os.path.realpath(path)) if path.is_symlink() else None


def plan_bootstrap(root: Path, adapters: list[str], with_multi_agent: bool,
                   home: Path, tracker: str = "local") -> tuple[list[dict], list[str], dict]:
    info = inspect_project(root)
    have = set(info["instructions"])
    actions, notes = [], []
    today = dt.date.today().isoformat()
    arch = info["arch"] or "docs/agent/ARCHITECTURE.md"
    agents = root / "AGENTS.md"
    multi = with_multi_agent or (root / "docs/agent/MULTI_AGENT.md").exists()
    claude_files = [f for f in ("CLAUDE.md", ".claude/CLAUDE.md") if f in have]

    def create(rel: str, text: str, why: str) -> None:
        if (root / rel).exists() or (root / rel).is_symlink():
            notes.append(f"{rel}: exists, left unchanged")
        else:
            actions.append({"rel": rel, "kind": "create", "text": text, "why": why})

    def append_block(rel: str, block_id: str, body: str, why: str) -> None:
        path = root / rel
        if path.is_symlink():
            notes.append(f"{rel}: is a symlink to {link_target(path)}; left unchanged")
            return
        _real, old, _mode = read_target(path)
        new, action = upsert_block(old or "", block_id, body)  # refuses on bad or edited markers
        if action != "noop":
            actions.append({"rel": rel, "kind": f"{action} block", "text": new, "why": why})

    # 1. Canonical instructions.
    canonical = None
    if "AGENTS.md" in have:
        canonical = "AGENTS.md"
        text = "" if agents.is_symlink() or not agents.is_file() else read_target(agents)[1] or ""
        points = ISSUE_TRACKER_DOC if tracker == "github" else "docs/agent/tasks"
        if points in text and "agent-workflow:project" not in text:
            notes.append(f"AGENTS.md: already points to {points}, left unchanged")
        else:
            append_block("AGENTS.md", "project",
                         project_block_body(arch, multi_agent=multi, tracker=tracker),
                         "link the agent docs from the canonical instructions")
            outside = remove_block(text, "project", force=True)[0] if text else ""
            if tracker == "github" and "docs/agent/tasks/<TASK-ID>" in outside:
                notes.append("AGENTS.md: a line outside the managed block still says tasks "
                             "live in docs/agent/tasks/; delete it, the block now says issues")
    elif claude_files:
        canonical = claude_files[0]
        notes.append(
            f"{canonical} holds the project instructions and there is no AGENTS.md, so Codex "
            "will not see them. No second canonical file was created. To share the rules with "
            f"every CLI: move the shared content of {canonical} into AGENTS.md, then leave "
            f"'{CLAUDE_IMPORT[canonical]}' plus any Claude-only notes in {canonical}.")
        append_block(canonical, "project", project_block_body(arch, canonical, multi, tracker),
                     "link the agent docs from the canonical instructions")
    else:
        canonical = "AGENTS.md"
        detected = detected_section(info)
        text = render("AGENTS.md", {
            "PROJECT_NAME": root.name, "DETECTED": detected,
            "ARCHITECTURE_DOC": f"[{arch}]({arch})", "TASKS": tasks_line(tracker),
            "AGENT_SKILLS": agent_skills_section(lambda r: f"[{r}]({r})")
            if tracker == "github" else ""})
        if multi:
            reviews = "- Reviews: [docs/agent/REVIEW_CHECKLIST.md](docs/agent/REVIEW_CHECKLIST.md)"
            text = text.replace(reviews, reviews + "\n- Choosing an agent, launch prompts, "
                                "handoff between agents: "
                                "[docs/agent/MULTI_AGENT.md](docs/agent/MULTI_AGENT.md)", 1)
        actions.append({"rel": "AGENTS.md", "kind": "create", "why": "canonical instructions",
                        "text": text})
    if "AGENTS.override.md" in have:
        notes.append("AGENTS.override.md exists at the repo root: Codex reads it instead of "
                     "AGENTS.md. Make sure that is intended.")
    for f in info["other_agent_files"]:
        notes.append(f"{f}: another tool's instruction file; not touched or imported")

    # 2. Thin adapters, only when AGENTS.md is (or will be) canonical.
    if canonical == "AGENTS.md":
        if "claude" in adapters:
            targets = claude_files or ["CLAUDE.md"]
            if any(_imports_agents(root, f) for f in targets):
                notes.append("Claude Code: already imports AGENTS.md")
            elif not claude_files:
                actions.append({"rel": "CLAUDE.md", "kind": "create",
                                "why": "Claude Code adapter that imports AGENTS.md",
                                "text": render_block("claude-adapter",
                                                     adapter_body("claude", "@AGENTS.md"))})
            else:
                rel = targets[0]
                append_block(rel, "claude-adapter", adapter_body("claude", CLAUDE_IMPORT[rel]),
                             "import AGENTS.md; review the file for rules now duplicated")
        if "gemini" in adapters:
            if _imports_agents(root, "GEMINI.md"):
                notes.append("Gemini CLI: GEMINI.md already imports AGENTS.md")
            elif "AGENTS.md" in _gemini_names(root, home, notes):
                notes.append("Gemini CLI: context.fileName already includes AGENTS.md; no "
                             "GEMINI.md adapter needed")
            elif "GEMINI.md" in have:
                append_block("GEMINI.md", "gemini-adapter", adapter_body("gemini", "@./AGENTS.md"),
                             "import AGENTS.md; review the file for rules now duplicated")
            else:
                actions.append({"rel": "GEMINI.md", "kind": "create",
                                "why": "Gemini CLI adapter that imports AGENTS.md",
                                "text": render_block("gemini-adapter",
                                                     adapter_body("gemini", "@./AGENTS.md"))})
    elif adapters:
        notes.append("Adapters skipped: they import AGENTS.md, which does not exist yet")

    # 3. Agent docs (never overwritten).
    progress = ("on the task's GitHub issue" if tracker == "github"
                else "in `docs/agent/tasks/<TASK-ID>/`")
    create("docs/agent/PROJECT_STATE.md",
           render("PROJECT_STATE.md", {"DATE": today, "TASK_PROGRESS": progress}),
           "milestone-level state")
    if info["arch"]:
        notes.append(f"Architecture: reusing {info['arch']}")
    else:
        create("docs/agent/ARCHITECTURE.md", render("ARCHITECTURE.md", {}), "architecture overview")
    if info["adr"]:
        notes.append(f"Decisions: {info['adr']}/ exists; link ADRs from the architecture doc")
    create("docs/agent/REVIEW_CHECKLIST.md", render("REVIEW_CHECKLIST.md", {}), "review checklist")
    if tracker == "github":
        create(ISSUE_TRACKER_DOC, render("issue-tracker-github.md", {}),
               "how agents create, split, block and hand off GitHub issues")
        create(TRIAGE_LABELS_DOC, render("triage-labels.md", {}), "triage label vocabulary")
        notes.append("GitHub labels: bootstrap makes no network calls. Create the labels in "
                     f"{TRIAGE_LABELS_DOC} once, e.g. gh label create ready-for-agent --force")
        if (root / "docs/agent/tasks").is_dir():
            notes.append("docs/agent/tasks/ exists: those tasks stay as files; new tasks are "
                         "issues. Finish them, or move each into an issue")
    else:
        for name in ("TASK.md", "HANDOFF.md"):
            create(f"docs/agent/templates/{name}",
                   (TEMPLATES / name).read_text(encoding="utf-8"),
                   "blank task form, usable without the toolkit")
    if with_multi_agent:
        create("docs/agent/MULTI_AGENT.md", render("MULTI_AGENT.md", {}),
               "routing policy and launch prompts")
    return actions, notes, info


def _imports_agents(root: Path, rel: str) -> bool:
    path = root / rel
    if not path.is_file():
        return False
    target = (root / "AGENTS.md").resolve()
    if path.resolve() == target:
        return True  # CLAUDE.md -> AGENTS.md or AGENTS.md -> CLAUDE.md: one file, loaded once
    return any(_resolve_import(imp, path.parent, Path.home()) == target
               for imp in imports_of(path.read_text(encoding="utf-8", errors="replace")))


def _gemini_names(root: Path, home: Path, problems: list | None = None) -> list[str]:
    names = []
    for settings in (home / ".gemini" / "settings.json", root / ".gemini" / "settings.json"):
        try:
            names += gemini_context_names(settings) or []
        except Refused as exc:
            if problems is not None:
                problems.append(f"{exc}; duplicate-load checks for Gemini are incomplete")
    return names


def cmd_bootstrap(args, env: dict, home: Path) -> int:
    try:
        root = project_root(args.path, args.allow_non_git)
        adapters = [] if args.adapters == "none" else [a.strip() for a in args.adapters.split(",")]
        if set(adapters) - {"claude", "gemini"}:
            raise Refused("--adapters accepts claude, gemini or none")
        remote = github_remote(root)
        tracker = args.tracker
        if tracker == "auto":
            tracker = "github" if repo_tracker(root) == "github" or remote else "local"
        actions, notes, info = plan_bootstrap(root, adapters, args.with_multi_agent, home,
                                              tracker)
    except Refused as exc:
        print(f"Refused: {exc}")
        return REFUSED
    print(f"Project root: {root}")
    why = {"auto": f"GitHub remote {remote}" if remote else "no GitHub remote"}
    print(f"  tasks: {'GitHub issues' if tracker == 'github' else 'docs/agent/tasks/ files'} "
          f"({why.get(args.tracker, 'from --tracker')}; change with --tracker)")
    print(f"  instruction files: {', '.join(info['instructions']) or 'none'}")
    print(f"  architecture doc: {info['arch'] or 'none'}; ADR dir: {info['adr'] or 'none'}")
    print(f"  build files: {', '.join(info['build']) or 'none'}")
    print(f"  CI: {', '.join(info['ci']) or 'none'}")
    print("\nPlanned changes:" if actions else "\nPlanned changes: none")
    for a in actions:
        print(f"  {a['kind']:<14} {a['rel']}  ({a['why']})")
    for n in notes:
        print(f"note: {n}")
    if not actions:
        return OK
    if not args.apply:
        print("\nDry run: nothing written. Rerun with --apply to write these files.")
        return CHANGES
    for a in actions:
        path = root / a["rel"]
        mode = None
        if path.exists():
            mode = stat.S_IMODE(path.stat().st_mode)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, a["text"].encode("utf-8"), mode)
    print(f"\nWrote {len(actions)} file(s). Review with 'git status' and 'git diff', fill in "
          "the TODO(agent-workflow) items, then run check-project.")
    return OK


def cmd_new_task(args, env: dict, home: Path) -> int:
    try:
        root = project_root(args.path, args.allow_non_git)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", args.task_id):
            raise Refused("task id must be 1-64 characters: letters, digits, '.', '_' or '-'")
        if repo_tracker(root) == "github":
            raise Refused(f"this repo tracks tasks as GitHub issues ({ISSUE_TRACKER_DOC}); "
                          "create one with 'gh issue create', then 'aw start <number> <agent>'")
        tdir = root / "docs" / "agent" / "tasks" / args.task_id
        if tdir.exists():
            raise Refused(f"{tdir} already exists")
    except Refused as exc:
        print(f"Refused: {exc}")
        return REFUSED
    values = {"TASK_ID": args.task_id, "DATE": dt.date.today().isoformat(),
              "BASE": git(root, "rev-parse", "--short", "HEAD")
              or "TODO(agent-workflow): base commit (no commits yet)",
              "BRANCH": git(root, "branch", "--show-current")
              or "TODO(agent-workflow): branch"}
    files = {}
    for name in ("TASK.md", "HANDOFF.md"):
        local = root / "docs" / "agent" / "templates" / name
        text = local.read_text(encoding="utf-8") if local.is_file() else \
            (TEMPLATES / name).read_text(encoding="utf-8")
        for k, v in values.items():
            text = text.replace("{{" + k + "}}", v)
        files[tdir / name] = text
    for path in files:
        print(f"  create {path.relative_to(root)}")
    print(f"  base {values['BASE']}, branch {values['BRANCH']}")
    if not args.apply:
        print("\nDry run: nothing written. Rerun with --apply.")
        return CHANGES
    tdir.mkdir(parents=True)
    for path, text in files.items():
        atomic_write(path, text.encode("utf-8"))
    print("\nCreated. Commit these files on the task's branch.")
    return OK


# --------------------------------------------------------------------------- check-project

FENCE_RE = re.compile(r"^\s*(```|~~~)")
IMPORT_RE = re.compile(r"(?:^|\s)@((?:~|\.{1,2})?/?\.?[A-Za-z0-9_][\w./-]*)")
LINK_RE = re.compile(r"\]\(([^)\s]+)\)")
DOC_EXT = re.compile(r"\.(md|markdown|txt)$", re.I)
PLACEHOLDER_RE = re.compile(r"\{\{[A-Z_]+\}\}")


def _outside_fences(text: str):
    fenced = False
    for line in text.splitlines():
        if FENCE_RE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            yield re.sub(r"`[^`]*`", "", line)


def imports_of(text: str) -> list[str]:
    out = []
    for line in _outside_fences(text):
        for m in IMPORT_RE.finditer(line):
            p = m.group(1).rstrip(".,;:)")
            if p.startswith(("./", "../", "~/", "/")) or re.search(r"\.[A-Za-z0-9]+$", p):
                out.append(p)
    return out


def _resolve_import(imp: str, base: Path, home: Path) -> Path:
    if imp.startswith("~/"):
        p = home / imp[2:]
    elif imp.startswith("/"):
        p = Path(imp)
    else:
        p = base / imp
    return Path(os.path.realpath(p))


def check_project(root: Path, home: Path) -> list[tuple[str, str]]:
    findings: list[tuple[str, str]] = []
    add = lambda level, msg: findings.append((level, msg))  # noqa: E731
    rel = lambda p: os.path.relpath(p, root)  # noqa: E731
    info = inspect_project(root)
    have = set()
    for f in info["instructions"]:
        if (root / f).exists():
            have.add(f)
        else:
            add("error", f"{f} is a dangling symlink to {os.path.realpath(root / f)}")
    gemini_problems: list[str] = []

    # Import graph for every CLI entry point.
    def walk(start: Path) -> list[Path]:
        loaded: list[Path] = []

        def visit(f: Path, chain: list[Path]) -> None:
            for imp in imports_of(f.read_text(encoding="utf-8", errors="replace")):
                tgt = _resolve_import(imp, f.parent, home)
                where = f"{rel(f)}: @{imp}"
                if not tgt.is_file():
                    add("error" if DOC_EXT.search(imp) else "warning",
                        f"{where} does not resolve to a file")
                    continue
                if tgt in chain:
                    add("error", f"{where} creates an import cycle")
                    continue
                if len(chain) > MAX_IMPORT_HOPS:
                    add("warning", f"{where} is more than {MAX_IMPORT_HOPS} import hops deep; "
                                   "Claude Code stops there")
                    continue
                if root not in tgt.parents:
                    add("warning", f"{where} points outside the repository and won't travel "
                                   "with git worktrees")
                loaded.append(tgt)
                visit(tgt, chain + [tgt])

        real = Path(os.path.realpath(start))
        visit(real, [real])
        return loaded

    claude_entry = [f for f in ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md") if f in have]
    seen: dict[Path, list[str]] = {}
    for f in claude_entry + (["GEMINI.md"] if "GEMINI.md" in have else []):
        loaded = walk(root / f)
        dupes = {p for p in loaded if loaded.count(p) > 1}
        for p in dupes:
            add("warning", f"{f} loads {rel(p)} more than once")
        if f != "GEMINI.md":
            for p in set(loaded):
                seen.setdefault(p, []).append(f)
    for p, files in seen.items():
        if len(files) > 1:
            add("warning", f"Claude Code loads {rel(p)} via both {' and '.join(files)}")

    agents = (root / "AGENTS.md").resolve()
    canonical = "AGENTS.md" if "AGENTS.md" in have else next(
        (f for f in ("CLAUDE.md", ".claude/CLAUDE.md") if f in have), None)
    if canonical is None:
        add("error", "no AGENTS.md or CLAUDE.md: the project has no agent instructions")
    if "AGENTS.md" in have:
        if imports_of(agents.read_text(encoding="utf-8", errors="replace")):
            add("warning", "AGENTS.md contains @imports; Codex reads them as plain text")
        claude_main = [f for f in ("CLAUDE.md", ".claude/CLAUDE.md") if f in have]
        if not claude_main:
            add("info", "no CLAUDE.md: Claude Code reads AGENTS.md only as a fallback (recent "
                        "versions); bootstrap-project can add a CLAUDE.md adapter")
        elif not any(_imports_agents(root, f) for f in claude_main):
            add("warning", f"{claude_main[0]} exists but does not import AGENTS.md, so Claude "
                           "Code will not load AGENTS.md")
        gnames = _gemini_names(root, home, gemini_problems)
        if "GEMINI.md" in have and _imports_agents(root, "GEMINI.md") and "AGENTS.md" in gnames:
            add("warning", "GEMINI.md imports AGENTS.md and Gemini context.fileName also lists "
                           "AGENTS.md: it is loaded twice")
        if "GEMINI.md" in have and _imports_agents(root, "GEMINI.md"):
            add("info", "Antigravity reads AGENTS.md itself and GEMINI.md too; the GEMINI.md "
                        "adapter is only needed for Gemini CLI")
        if gnames and "GEMINI.md" not in gnames:
            add("info", f"Gemini context.fileName is {gnames}; GEMINI.md is not loaded")
        size = agents.stat().st_size
        if size > ANTIGRAVITY_MAX_BYTES:
            add("warning", f"AGENTS.md is {size} bytes; Antigravity truncates rule files at "
                           f"{ANTIGRAVITY_MAX_BYTES} bytes and Codex stops at {CODEX_MAX_BYTES}")
        nlines = agents.read_text(encoding="utf-8", errors="replace").count("\n")
        if nlines > 200:
            add("warning", f"AGENTS.md has {nlines} lines; move detail into linked docs")
    overrides = git(root, "ls-files", "--cached", "--others", "--exclude-standard",
                    "--", "AGENTS.override.md", "*/AGENTS.override.md")
    for o in (overrides or "").splitlines() or (["AGENTS.override.md"]
                                                if "AGENTS.override.md" in have else []):
        add("warning", f"{o}: Codex reads it instead of the AGENTS.md beside it")

    # Expected docs.
    for doc in ("docs/agent/PROJECT_STATE.md", "docs/agent/REVIEW_CHECKLIST.md"):
        if not (root / doc).is_file():
            add("warning", f"missing {doc} (bootstrap-project creates it)")
    if not info["arch"]:
        add("warning", "no architecture overview found (bootstrap-project creates "
                       "docs/agent/ARCHITECTURE.md)")

    # Managed blocks, links and placeholders in the instruction files and agent docs.
    docs = [root / f for f in ("AGENTS.md", "CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md",
                               "GEMINI.md") if (root / f).is_file()]
    agent_dir = root / "docs" / "agent"
    if agent_dir.is_dir():
        docs += sorted(p for p in agent_dir.rglob("*.md")
                       if agent_dir / "templates" not in p.parents)
    arch = info["arch"] or "docs/agent/ARCHITECTURE.md"
    multi = (root / "docs/agent/MULTI_AGENT.md").exists()
    tracker = repo_tracker(root)
    if tracker == "github" and not (root / TRIAGE_LABELS_DOC).is_file():
        add("warning", f"missing {TRIAGE_LABELS_DOC} (bootstrap-project creates it)")
    for path in docs:
        text = path.read_text(encoding="utf-8", errors="replace")
        try:
            blocks = find_blocks(text.splitlines(keepends=True))
        except Refused as exc:
            add("error", f"{rel(path)}: {exc}")
            blocks = {}
        for bid in blocks:
            if bid == "global":
                add("warning", f"{rel(path)}: contains the global rules block; it belongs in "
                               "user-level files only")
            expected = (project_block_body(arch, rel(path), multi, tracker)
                        if bid == "project" else None)
            status = block_status(text, bid, expected)
            if status != "current":
                add("warning", f"{rel(path)}: managed block '{bid}' is {status}")
        prose = list(_outside_fences(text))
        for line in prose:
            for target in LINK_RE.findall(line):
                if re.match(r"^[a-z][a-z0-9+.-]*:|^#", target, re.I) or "<" in target:
                    continue
                local = unquote(target.split("#")[0].split("?")[0])
                base = root if local.startswith("/") else path.parent
                if not (base / local.lstrip("/")).exists():
                    add("error", f"{rel(path)}: link to {target} does not resolve")
        todos = text.count("TODO(agent-workflow)")
        if todos:
            add("warning", f"{rel(path)}: {todos} TODO(agent-workflow) placeholder(s) to fill in")
        for ph in sorted(set(PLACEHOLDER_RE.findall("\n".join(prose)))):
            add("error", f"{rel(path)}: unrendered template placeholder {ph}")
    for msg in gemini_problems:
        add("warning", msg)
    return list(dict.fromkeys(findings))  # drop duplicates, keep order


def _post_check_findings(root: Path, findings: list, home: Path, env: dict) -> list:
    """The post-check hooks' verdicts as findings: a warn is a warning, a block (or a timeout,
    signal or other exit) an error. The command is read-only, so there is no dry run."""
    hooks = [h for h in _policy_hooks(home, env) or [] if h["event"] == "post-check"]
    counts = {lvl: sum(1 for f in findings if f[0] == lvl) for lvl in ("error", "warning", "info")}
    payload = {"version": 1, "event": "post-check", "task": None, "agent": None, "model": None,
               "effort": None, "role": None, "worktree": None, "repo": str(root),
               "root": str(root), "counts": counts}
    extra = []
    for hook in hooks:
        out = wfhooks.run(hook, payload, env, str(root))
        if out.verdict == "allow":
            continue
        text = (f"policy hook post-check {_visible(hook['name'])}: {out.verdict}"
                + (f" (exit {out.code})" if out.code is not None else "")
                + (f": {out.line}" if out.line else ""))
        extra.append(("warning" if out.verdict == "warn" else "error", text))
    return extra


def cmd_check_project(args, env: dict, home: Path) -> int:
    try:
        root = project_root(args.path, True)
    except Refused as exc:
        print(f"Refused: {exc}")
        return REFUSED
    findings = check_project(root, home)
    try:
        findings += _post_check_findings(root, findings, home, env)
    except Refused as exc:  # an invalid hooks.json refuses, as for every command that runs a hook
        print(f"Refused: {exc}")
        return REFUSED
    print(f"Project root: {root}")
    order = {"error": 0, "warning": 1, "info": 2}
    for level, msg in sorted(findings, key=lambda f: order[f[0]]):
        print(f"  {level:<7} {msg}")
    counts = {lvl: sum(1 for f in findings if f[0] == lvl) for lvl in order}
    print(f"{counts['error']} error(s), {counts['warning']} warning(s), {counts['info']} info")
    return OK if counts["error"] == counts["warning"] == 0 else CHANGES


# --------------------------------------------------------------------------- launch prompts

TASK_ID_RE = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"


def _parse_prompts(text: str) -> dict[str, str]:
    found = re.findall(r"^\*\*(\w+)\*\*\n```\n(.*?)\n```", text, re.M | re.S)
    return {role.lower(): body for role, body in found}


def launch_prompts(root: Path | None = None) -> dict[str, str]:
    """Role -> prompt. The repo's docs/agent/MULTI_AGENT.md wins for the roles it defines;
    templates/MULTI_AGENT.md supplies the rest."""
    prompts = _parse_prompts((TEMPLATES / "MULTI_AGENT.md").read_text(encoding="utf-8"))
    repo_doc = root / "docs/agent/MULTI_AGENT.md" if root else None
    if repo_doc and repo_doc.is_file() and not repo_doc.is_symlink():
        prompts.update(_parse_prompts(repo_doc.read_text(encoding="utf-8", errors="replace")))
    return prompts


def check_task_id(task_id: str) -> None:
    if not re.fullmatch(TASK_ID_RE, task_id):
        raise Refused("task id must be 1-64 characters: letters, digits, '.', '_' or '-', "
                      "starting with a letter or digit, or a GitHub issue number like 42 or #42")


def fill_prompt(text: str, task_id: str) -> str:
    """Fill <ID>, <TASK> (where the task record is) and <REPORT> (where the handoff goes).
    A number (42 or #42) is a GitHub issue; anything else is a docs/agent/tasks/ directory."""
    n = issue_number(task_id)
    if n:
        values = {"<ID>": f"#{n}", "<TASK>": f"GitHub issue #{n} (`gh issue view {n} --comments`)",
                  "<REPORT>": f"a `## Handoff` comment on issue #{n}"}
    else:
        check_task_id(task_id)
        values = {"<ID>": task_id, "<TASK>": f"docs/agent/tasks/{task_id}/TASK.md",
                  "<REPORT>": f"docs/agent/tasks/{task_id}/HANDOFF.md"}
    for key, val in values.items():
        text = text.replace(key, val)
    return text


def worktree_name(task_id: str) -> str:
    n = issue_number(task_id)
    return f"issue-{n}" if n else task_id


def cmd_prompt(args, env: dict, home: Path) -> int:
    root = Path(git_toplevel(Path.cwd()) or ".")
    prompts = launch_prompts(root)
    names = list(prompts) + [n for n in wfspecialist.BUILTIN if n not in prompts]
    if args.role not in names:
        print(f"Refused: unknown role '{args.role}'; choose from {', '.join(names)}")
        return REFUSED
    if args.role not in wfspecialist.BUILTIN:  # takeover: unchanged
        print(fill_prompt(prompts[args.role], args.task_id))
        return OK
    contract, text = _specialist(args.role)  # loaded before anything prints: a broken file refuses
    head = prompts.get(args.role, ROLE_PROMPT_HEAD)
    if args.role not in prompts and contract["scope"]["write"] == "none":
        head = ROLE_PROMPT_HEAD.replace("Report with <REPORT>.",
                                        "Report in your final message; write no file.")
    print(fill_prompt(head, args.task_id) + "\n\n" + text)
    return OK


ROLE_PROMPT_HEAD = "Task <ID>. Read AGENTS.md and the task record, <TASK>. Report with <REPORT>."


_CATALOG = {"home": None, "env": None}  # set by main: where the custom roles/templates live


def _catalog_layers(kind: str, top: Path | None = None) -> list:
    """[(source, directory)] lowest precedence first for `roles` or `workflows`: the global
    directory (absolute config home only), then the project's. The project is the git checkout
    of the working directory unless `top` says otherwise."""
    home, env = _CATALOG["home"] or Path.home(), _CATALOG["env"] or os.environ
    if top is None:  # no subprocess here: a mock run may start none. The nearest .git marks the root
        here = Path.cwd()
        top = next((d for d in (here, *here.parents) if (d / ".git").exists()), None)
    paths = routing_config_paths(top, home, env, name=kind)
    return [(src, p) for src, p in zip(("global", "project"), paths) if p is not None]


def _load_role(name: str, top: Path | None = None) -> tuple[dict, str]:
    """One role, looked up (project, global, builtin) only when it is invoked; a problem in it
    is a refusal. A broken file of another name is never read."""
    r = _find_role(name, top)
    return r["contract"], r["body"]


def _find_role(name: str, top: Path | None = None) -> dict:
    try:
        return wfcatalog.lookup_role(name, _catalog_layers("roles", top))
    except wfcatalog.CatalogError as exc:
        raise Refused(str(exc)) from None


def _specialist_role(role) -> bool:
    """A task role with a contract: a built-in specialist or a custom role."""
    return isinstance(role, str) and (role in wfspecialist.BUILTIN or role not in wfgraph.ROLES)


def _specialist(name: str, schema: bool = True, top: Path | None = None) -> tuple[dict, str]:
    """(contract, the brief to append to a launch prompt) for one invoked specialist role.
    Loaded before the budget gate, so a broken role file launches and charges nothing."""
    contract, body = _load_role(name, top)
    return contract, wfspecialist.brief(contract, body, schema)


def _specialist_note(contract: dict, agent: str) -> str:
    """The read-only caveat for this agent: advisory through Orca, never claimed enforced."""
    try:
        return wfspecialist.permission(agent, contract, via_orca=True)["note"]
    except wfspecialist.SpecialistError:
        return ""  # an agent outside the table has no flag to name


def _scaffold_dir(kind: str, args, home: Path, env: dict) -> tuple[str, Path]:
    """(layer, directory) a scaffold is written to: the global one with --global, else the
    project's under --repo (default: the working directory)."""
    if args.global_:
        paths = routing_config_paths(None, home, env, name=kind)
        if paths[0] is None:
            raise Refused("no global directory: XDG_CONFIG_HOME must be absolute, or HOME/.config")
        return "global", paths[0]
    top = git_toplevel(Path(args.repo or ".").expanduser())
    if not top:
        raise Refused(f"{_visible(args.repo or '.')} is not inside a git repository; "
                      "use --global or --repo")
    return "project", Path(top) / ".agent-workflow" / kind


def _highest_missing(path: Path) -> Path | None:
    """The topmost directory of `path` that does not exist yet (what a restore must remove)."""
    top = None
    while not path.exists() and path != path.parent:
        top, path = path, path.parent
    return top


def _scaffold(kind: str, name: str, new: bytes, args, env: dict, home: Path,
              command: str) -> int:
    """Write definition `name` (bytes already validated as discovery would load them) into the
    layer's directory with its ownership marker, as one backed-up change. A dry run without
    --apply. Replaces only a file this command wrote and nobody edited since."""
    source, d = _scaffold_dir(kind, args, home, env)
    if source == "project":  # the repository must not redirect the write through a symlink
        for p in (d.parent, d):
            if p.is_symlink():
                raise Refused(f"{_visible(str(p))} is a symlink; a project directory may not be")
    fname = f"{name}{wfcatalog.SUFFIX[kind]}"
    path, mpath = d / fname, d / wfcatalog.MARKER
    old, mode = _installed_file(path)
    owned = wfcatalog.read_marker(d)
    if old == new:
        print(f"{_visible(str(path))} is already up to date")
        return OK
    if old is not None and owned.get(fname) != wfcatalog.sha256(old):
        raise Refused(f"{_visible(str(path))} exists and was not created by aw, or was edited "
                      "since; move it away or edit it by hand")
    if old is None and d.is_dir():
        count = sum(1 for e in os.scandir(d) if not e.name.startswith("."))
        if count >= wfcatalog.MAX_ENTRIES:
            raise Refused(f"{_visible(str(d))} already holds {count} entries; discovery refuses "
                          f"more than {wfcatalog.MAX_ENTRIES}, so remove one first")
    old_marker, marker_mode = _installed_file(mpath)
    files = {**owned, fname: wfcatalog.sha256(new)}
    mark = wfcatalog.render_marker(TOOLKIT_VERSION, files)
    print(f"would {'replace' if old is not None else 'create'}: {_visible(str(path))}")
    if not args.apply:
        print("Dry run: nothing written. Add --apply.")
        return CHANGES
    prune = _highest_missing(d)
    umode = 0o666 & ~current_umask()
    changes = [{"name": kind, "path": path, "old": old, "new": new,
                "mode": mode if mode is not None else umode, "prune": prune},
               {"name": f"{kind}-marker", "path": mpath, "old": old_marker, "new": mark,
                "mode": marker_mode if marker_mode is not None else umode, "prune": prune}]
    bdir = write_with_backup(changes, home, env, command)
    print(f"backup: {bdir.name} (undo with: restore {bdir.name} --apply)")
    return OK


def _cmd_roles_new(args, env: dict, home: Path) -> int:
    if len(args.rest) != 1:
        raise Refused("usage: aw roles new NAME [--from ROLE] [--global] [--repo PATH] [--apply]")
    name = wfcatalog.check_name(args.rest[0], "role name")
    layers = _catalog_layers("roles", _scaffold_top(args))
    base = wfcatalog.find_role(args.from_role or name, layers)
    if base is None:
        raise Refused(f"{name} is not an existing role: give --from ROLE to start from one")
    source, _ = _scaffold_dir("roles", args, home, env)
    new = wfcatalog.render_role({**base["contract"], "name": name}, base["body"])
    # validated exactly as discovery would load it (schema, reserved names, narrowing)
    wfcatalog.find_role(name, layers, override=(source, new.decode("utf-8")))
    return _scaffold("roles", name, new, args, env, home, f"roles new {name}")


def _scaffold_top(args) -> Path | None:
    top = git_toplevel(Path(args.repo or ".").expanduser())
    return Path(top) if top else None


def cmd_roles(args, env: dict, home: Path) -> int:
    """Specialist roles (#64) and custom roles (#68): list, show, check a result payload, or
    scaffold a custom role (`new`, a dry run without --apply)."""
    act = args.action or "list"
    if act == "list":
        if args.rest:
            raise Refused("usage: aw roles [list | show ROLE [--agent P] | check ROLE FILE|- "
                          "[--strict] | new NAME [--from ROLE] [--global] [--apply]]")
        for r in wfcatalog.list_roles(_catalog_layers("roles")):
            c = r["contract"]
            print(f"{c['name']}: {c['purpose']} (permissions: {c['permissions']}; "
                  f"model role: {c['model_role']}; from: {r['source']})")
            for src, path in r["shadows"]:
                print(f"  shadows {src}: {_visible(str(path))}")
        return OK
    if act == "new":
        return _cmd_roles_new(args, env, home)
    if act not in ("show", "check"):
        raise Refused(f"unknown roles action '{act}'; choose list, show, check or new")
    want = 1 if act == "show" else 2
    if len(args.rest) != want:
        raise Refused("usage: aw roles show ROLE [--agent P]" if act == "show" else
                      "usage: aw roles check ROLE FILE|- [--strict]")
    name = args.rest[0]
    role = _find_role(name)
    contract, body = role["contract"], role["body"]
    if act == "show":
        print(json.dumps(contract, indent=2))
        print("source: builtin" if role["source"] == "builtin"
              else f"source: {role['source']}, {_visible(str(role['path']))}")
        layers, _ = _routing_layers(_cwd_top(), home, env)
        r = _role_route(contract["model_role"], None, layers, args.agent, None, None)
        print(f"route: role {r['role']}, preset {r['preset']}, agent {r['agent']}, "
              f"model {r['model'] or 'provider default'}, effort {r['effort'] or 'provider default'}")
        for prov in ([args.agent] if args.agent else list(wfgraph.providers.READ_ONLY_FLAGS)):
            try:
                pm = wfspecialist.permission(prov, contract, via_orca=True)
                direct = wfspecialist.permission(prov, contract, via_orca=False)
            except wfspecialist.SpecialistError as exc:
                raise Refused(str(exc)) from None
            flags = " ".join(direct["flags"]) or "none"
            print(f"permission {prov}: through orca {pm['level']}; direct launch "
                  f"{direct['level']} (flags: {flags})")
        print("---")
        print(wfspecialist.brief(contract, body))
        return OK
    try:
        if args.rest[1] == "-":
            src = getattr(sys.stdin, "buffer", sys.stdin)
            data = src.read(wfspecialist.MAX_RESULT_BYTES + 1)
        else:
            with open(args.rest[1], "rb") as fh:  # bounded: a huge file is never read whole
                data = fh.read(wfspecialist.MAX_RESULT_BYTES + 1)
        doc = wfspecialist.load_result(data)
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused(f"cannot read result: {exc.__class__.__name__}") from None
    except wfspecialist.SpecialistError as exc:
        raise Refused(str(exc)) from None
    errs = wfspecialist.check_result(contract, doc)
    if not errs:
        print(f"valid: {name} result")
        return OK
    for e in errs:
        print(f"invalid: {e}")
    if args.strict:
        raise Refused(f"{name} result has {len(errs)} problem(s)")
    return CHANGES


# --------------------------------------------------------------------------- orca shortcuts
# Thin wrappers: each builds one documented `orca` command, prints it and runs it (or only
# prints it with --dry-run). The task-sizing and task-handoff skills do the workflow itself.

START_PROMPT = """Task {id}: {request}
Use the task-sizing skill to choose the lane before changing code; a Normal or Risky task uses the task ID {id}. Without that skill, follow docs/agent/MULTI_AGENT.md if the repo has it.
Follow AGENTS.md. You are on branch {branch}. Don't push or merge. Use this session for this task only: start a fresh one for unrelated work, and pass state between workers through the task record or handoff, not shared chat."""

ISSUE_START_PROMPT = """Task: GitHub issue #{n}. Before anything else, read it with `gh issue view {n} --comments`: the body, its sub-issues and blockers, and the latest `## Handoff` comment.{request}
Use the task-sizing skill to choose the lane before changing code; the issue is the task record. Without that skill, follow docs/agents/issue-tracker.md.
Follow AGENTS.md. You are on branch {branch}. Don't push or merge, and show me any issue edit or comment before you post it unless I asked for it. Use this session for this task only: start a fresh one for unrelated work, and pass state between workers through the task record or handoff, not shared chat."""

GRILL_NOTE = """
Before sizing or changing code, grill me until we agree on what to build: use the grilling skill if you have it; otherwise interview me in rounds, numbering each question and giving your recommended answer, and wait for my answers before the next round. Then record the decisions in the task record (objective, scope, acceptance criteria; anything still open under Notes): TASK.md, or the issue body for a GitHub task, or chat if the task turns out small."""

SWITCH_NOTE = ("\nUse the task-handoff skill (Taking over) if you have it."
               " Use this session for this task only: start a fresh one for unrelated work, and pass state between workers through the task record or handoff, not shared chat.")


def confirm_note(task_id: str, handoff: dict | None = None, top: str | None = None) -> str:
    """The takeover rule every switch prompt carries, even over a repo-overridden Takeover
    prompt: read the specific handoff, read HEAD and status fresh (status like the release stamp,
    without a local handoff file), then confirm where the waiting old session looks."""
    n = issue_number(task_id)
    ref = handoff["ref"] if handoff else (f"the latest `## Handoff` comment on issue #{n}" if n
                                          else _handoff_default(task_id))
    local = handoff["kind"] == "local" if handoff else not n
    status = "`git status --short`"
    if local:  # the release stamp leaves the handoff file out, so the comparison does too
        rel = os.path.relpath(ref, os.path.realpath(top)) if handoff and top else ref
        status = (f"`git status --short -- . {shlex.quote(':(exclude,literal)' + rel)}` (run at "
                  "the worktree root; it leaves out the handoff file, as the release did)")
    dest = (f"a `## Takeover` comment on issue #{n}" if n else
            f"a `## Takeover` section appended to {ref} (keep it when you rewrite that file)")
    return (f"\nBefore you edit anything or confirm, read the handoff {ref}. Then read the actual "
            f"`git rev-parse --short HEAD` and {status} now, even when aw verified the release, "
            "and compare both with the released state (a later commit touching only the handoff "
            f"file is fine). Only if they match, record {dest} with the line `Took over at <the "
            "HEAD you read>; status: <clean, or the files>` (no `HEAD:` line); the old session "
            "waits for a receipt newer than those before its launch. If they differ, edit nothing and say so there.")


REVIEW_NOTE = ("\n<base> is the Base recorded in TASK.md or the latest handoff; otherwise use "
               "`git merge-base HEAD <the branch it started from>`.")


# The launch lock must stay held while the orca child lives, even when aw is killed, and must not
# stay held by what orca leaves behind. A flock lives as long as any process holds the open file,
# so a small holder sits between aw and orca: it inherits the lock, starts orca with every other
# descriptor closed (orca, and a daemon it leaves, hold nothing), waits, and exits with orca's
# status (a signal death is re-raised as the same signal). It reports on a pipe whether orca
# could be started; if nobody reads the pipe any more (aw died first) it still waits for orca. Ctrl-C reaches orca through the terminal; SIGTERM and SIGHUP are forwarded.
_HOLDER = r"""
import os, signal, subprocess, sys
st, cmd, got, proc = int(sys.argv[1]), sys.argv[2:], [], None
def forward(n, _frame=None):
    if proc is None:
        got.append(n)
    else:
        try:
            proc.send_signal(n)
        except OSError:
            pass
for n in (signal.SIGTERM, signal.SIGHUP):
    signal.signal(n, forward)
if signal.getsignal(signal.SIGINT) != signal.SIG_IGN:  # ignored at start (a background job): stays so
    signal.signal(signal.SIGINT, lambda *_: None)
def say(text):  # best effort: aw may be gone, and what orca does is no business of the pipe
    try:
        os.write(st, text)
        os.close(st)
    except OSError:
        pass
try:
    proc = subprocess.Popen(cmd)
except BaseException as exc:
    say(b"E" + str(exc).encode("utf-8", "replace"))
    sys.exit(255)
say(b"O")
for n in got:
    forward(n)
rc = proc.wait()
if rc < 0:
    try:
        signal.signal(-rc, signal.SIG_DFL)
    except (OSError, ValueError):
        pass
    os.kill(os.getpid(), -rc)
    rc = 128 - rc
sys.exit(rc)
"""


def _run_held(exe: str, args: list[str], env: dict, lock_fd: int, out=None) -> int:
    """Run `exe args` under a holder that keeps `lock_fd` (see _HOLDER); orca's exit status, or
    OSError when orca could not be started."""
    if not sys.executable:
        raise OSError("no Python interpreter to hold the launch lock")
    rfd, wfd = os.pipe()
    try:
        holder = subprocess.Popen([sys.executable, "-I", "-c", _HOLDER, str(wfd), exe, *args],
                                  env=env, pass_fds=(lock_fd, wfd), stdout=out)
    except BaseException:
        os.close(rfd)
        raise
    finally:
        os.close(wfd)
    with os.fdopen(rfd, "rb") as pipe:
        said = pipe.read()  # EOF when the holder reports or dies
    if said.startswith(b"E"):
        holder.wait()
        raise OSError(said[1:].decode("utf-8", "replace"))
    try:
        return holder.wait()
    except KeyboardInterrupt:  # the terminal sent Ctrl-C to orca too: give it a moment, then ask
        try:
            holder.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            holder.terminate()  # forwarded to orca
        holder.wait()  # a second Ctrl-C leaves aw; the holder keeps the lock until orca ends
        raise


def _launch_identity(text: str) -> str | None:
    """The session id or terminal handle an `orca ... --json` launch reply names, or None. Tolerant
    of the reply's shape: the first sessionId / orca_session_id / handle string it holds."""
    try:
        doc = wfgraph.providers.load_json(text)
    except ValueError:
        return None
    P = wfgraph.providers
    result = doc.get("result") if isinstance(doc, dict) else None
    outcome = result.get("outcome") if isinstance(result, dict) else None
    if not isinstance(outcome, dict) and isinstance(result, dict):
        # `worktree create` reports its launch under result.launch: the same outcome and receipt
        launch = result.get("launch")
        if isinstance(launch, dict) and isinstance(launch.get("outcome"), dict):
            result, outcome = launch, launch["outcome"]
    if isinstance(outcome, dict) and outcome.get("kind") in P.LAUNCH_KINDS:
        # the same choice as parse_launch: a terminal is its own handle, never an unrelated chat id
        if outcome["kind"] == "terminal":
            keys = [outcome.get("handle")]
        else:
            keys = [outcome.get("sessionId"), P._find(result, "orca_session_id"), outcome.get("handle")]
        for found in keys:
            if wfbudget.valid_identity(found):
                return found
        return None
    for key in ("sessionId", "orca_session_id", "handle"):
        found = P._find(doc, key)
        if wfbudget.valid_identity(found):
            return found
    return None


def _policy_hooks(home: Path, env: dict) -> list | None:
    """The global hooks.json hooks, or None when there is no file. An invalid or unsafe file
    refuses (fail closed). Global only: a project file is never read."""
    path = routing_config_paths(None, home, env, name="hooks.json")[0]
    if path is None:  # no absolute global config dir: no hooks, and never a checkout's file
        return None
    try:
        return wfhooks.load(str(path))
    except wfhooks.HookError as exc:
        raise Refused(f"policy hooks: {_visible(exc)}") from None


def _run_policy(event: str, payload: dict, home: Path, env: dict, dry_run: bool,
                cwd: str | None, hooks: list | None = None, out=None) -> None:
    """Run each hook for `event` in file order. A warn is printed (stderr) and goes on; a block
    raises Refused. A dry run prints what would run and runs nothing. No hooks.json: no output.
    Callers hold no ledger, launch or owner lock."""
    if hooks is None:
        hooks = _policy_hooks(home, env)
    for hook in hooks or []:
        if hook["event"] != event:
            continue
        if dry_run:
            print(wfhooks.describe_dry(hook), file=out or sys.stdout)
            continue
        full = dict(payload, version=1, event=event)
        res = wfhooks.run(hook, full, env, cwd or str(home))
        shown = f"policy hook {event} {_visible(hook['name'])}"
        if res.verdict == "block":
            raise Refused(f"{shown}: block"
                          + (f" (exit {res.code})" if res.code is not None else "")
                          + (f": {res.line}" if res.line else "") + "; nothing was launched")
        if res.verdict == "warn":
            print(f"{shown}: warn (exit {res.code}): {res.line}", file=sys.stderr)


def _cmd_opt(cmd: list, flag: str) -> str | None:
    """The value after `flag` in a launch command, before its --prompt."""
    end = cmd.index("--prompt") if "--prompt" in cmd else len(cmd)
    at = cmd.index(flag) if flag in cmd[:end] else -1
    return cmd[at + 1] if 0 <= at < end - 1 else None


def _launch_hook(home: Path, args, agent: str, role: str, worktree: str, repo, cwd) -> tuple:
    """The `hook=` argument of _run_orca: (event, payload, cwd, home). The prompt is never sent."""
    payload = {"task": args.task_id, "agent": agent, "model": args.model, "effort": args.effort,
               "role": role, "worktree": worktree, "repo": str(repo) if repo else None}
    return ("pre-launch", payload, str(cwd) if cwd else None, home)


def _budget_signals(ctx: dict, agent: str) -> list[str]:
    """What makes the launching provider's budget worth a policy hook: a metered limit the entered
    measurement has crossed (policy warn; under gate _metered_check refused already), or its
    advisory quota near or exhausted. Read-only. Fixed strings only."""
    signals = []
    for key, limit, label, _value, crossed in _metered(ctx, [agent])["providers"][agent]:
        if crossed:
            signals.append(f"metered {key} {limit} crossed ({label})")
    q = ctx["usage"].get("providers", {}).get(agent)
    if q:
        now = time.time()
        if wfbudget.quota_exhausted(q, now):
            signals.append("quota exhausted")
        elif wfbudget.quota_state(q, now, ctx["usage"].get("reserve_pct", wfbudget.RESERVE_PCT)) \
                == "near":
            signals.append("quota near")
    return signals


def _on_budget(ctx: dict, home: Path, env: dict, dry_run: bool, payload: dict,
               cwd: str | None, hooks: list | None = None) -> None:
    """Run the on-budget hooks, only when the provider has a budget signal. Before anything is
    reserved and under no lock. A block raises Refused."""
    signals = _budget_signals(ctx, payload["agent"])
    if signals:
        _run_policy("on-budget", dict(payload, signals=signals), home, env, dry_run, cwd,
                    hooks=hooks)


def _run_orca(cmd: list[str], env: dict, dry_run: bool, exe_name: str = "orca",
              supervised: bool = False, reserve=None, after=None, hold=None,
              child_depth=None, hook=None) -> int:
    """`hook` is (event, payload, cwd, home): the policy hooks run after the orca check and
    before anything is reserved. `child_depth` is (home, depth) for a launch whose child's depth is to be recorded: orca is
    run with --json (not shown above), its reply is passed on as printed, and the identity it
    names goes into the session index. A reply without one is said so, never guessed."""
    # shell quoting is not terminal escaping: show control characters escaped (the prompt's own
    # line breaks stay), and send the real argument
    line = "\n".join(_visible(part) for part in
                     ("$ " + " ".join(shlex.quote(c) for c in cmd)).split("\n"))
    if supervised:  # a temp path the terminal cannot encode must not stop the launch
        enc = getattr(sys.stdout, "encoding", None) or "utf-8"
        line = line.encode(enc, "backslashreplace").decode(enc)
    print(line)
    if dry_run:
        if hook:
            _run_policy(hook[0], hook[1], hook[3], env, True, hook[2])
        print("Dry run: nothing launched.")
        return OK
    exe = shutil.which(exe_name, path=env.get("PATH", ""))
    if not exe:
        raise Refused(f"'{exe_name}' is not on PATH; run the command above from a shell where it "
                      "is, or use --dry-run")
    if hook:  # before reserve(): a block leaves no ledger entry, lease or launch
        _run_policy(hook[0], hook[1], hook[3], env, False, hook[2])
    out = None
    if child_depth:  # before reserve(): a failure here must not leave a charged launch
        try:
            out = tempfile.TemporaryFile()
        except OSError as exc:
            raise Refused(f"could not run {exe_name}: {exc}; nothing was launched")
    release = reserve() if reserve else None  # count the launch now: the launcher is about to run
    sys.stdout.flush()
    argv = cmd[1:]
    if child_depth and "--json" not in cmd:  # before --prompt, which stays the last argument
        at = argv.index("--prompt") if "--prompt" in argv else len(argv)
        argv = argv[:at] + ["--json"] + argv[at:]
    try:
        try:
            lock_fd = hold() if hold else None  # the launch lock of a fenced launch, once reserved
            if lock_fd is None:
                rc = subprocess.run([exe, *argv], env=env, stdout=out).returncode
            else:
                rc = _run_held(exe, argv, env, lock_fd, out)
        except (OSError, ValueError) as exc:  # it never started: the slot is given back
            if out is not None:
                out.close()
            if release:
                release()
            if not supervised:  # the shortcut launches keep their earlier behaviour
                raise
            raise Refused(f"could not run {exe_name}: {exc}; nothing was launched")
        if out is not None:
            with out:
                out.seek(0)
                said = out.read().decode("utf-8", "replace")
            sys.stdout.write(said if said.endswith("\n") or not said else said + "\n")
            if rc == 0:
                ident = _launch_identity(said)
                if ident:
                    _record_session_depth(child_depth[0], env, ident, child_depth[1])
                else:
                    print("note: orca named no session identity for this launch, so aw cannot record "
                          "its depth; a launch from it counts as estimated depth 1 and max_depth is "
                          "not enforced down this chain")
        if after:
            after(rc)
    finally:
        if out is not None:
            out.close()
    if rc != 0:
        print(f"orca exited with status {rc}")
        return REFUSED
    return OK


# Routing table: the single source for `route` and `start --kind`. Each kind lists its tiers,
# lowest first; `route --escalate` returns the next one. It follows templates/MULTI_AGENT.md:
# Antigravity for discovery and content, Claude for complex work, Codex for focused work and
# review. Model ids are those `orca agent models` lists. Advisory, never automatic.
ROUTES = {
    "docs": [("antigravity", "gemini-4-hydrogen", "low", "one agent"),
             ("antigravity", "gemini-4-neon", "medium", "one agent")],
    "content": [("antigravity", "gemini-4-neon", "medium", "one agent"),
                ("antigravity", "gemini-4-neon", "high", "one agent")],
    "plan": [("claude", "claude-sonnet-5-5", "medium", "planner"),
             ("claude", "claude-opus-5-5", "high", "planner")],
    "plan-complex": [("claude", "claude-opus-5-5", "high", "planner, then implementer")],
    "fix": [("codex", "gpt-6.2-sol", "low", "one agent"),
            ("codex", "gpt-6.2-sol", "high", "one agent")],
    "feature": [("codex", "gpt-6.2-sol", "medium", "one agent; reviewer if the risk is medium"),
                ("claude", "claude-opus-5-5", "high", "one agent; independent reviewer")],
    "architecture": [("claude", "claude-opus-5-5", "high",
                      "planner, then implementer, plus an independent reviewer")],
    "review": [("codex", "gpt-6.2-sol", "high", "independent reviewer"),
               ("claude", "claude-opus-5-5", "high", "independent reviewer")],
}
# Agents whose effort is passed to `orca ... --effort`. Orca's --help documents it for agents
# launched with a model; each CLI was checked 2026-12: claude --effort, agy --effort, codex
# via its -c model_reasoning_effort config (orca applies it). Gemini CLI is unchecked: advisory.
EFFORT_FLAG_AGENTS = wfgraph.providers.EFFORT_PROVIDERS  # one table for doctor and launch routing


def _check_token(name: str, value: str | None) -> None:
    """--agent, --model and --effort are printed as `key: value` lines: one token each."""
    if value is not None and (not value or any(c.isspace() or not c.isprintable()
                                               for c in value)):
        raise Refused(f"--{name} must be non-empty and free of whitespace and "
                      "control characters")


def resolve_route(kind: str, agent: str | None = None, model: str | None = None,
                  effort: str | None = None, escalate: bool = False) -> dict:
    if kind not in ROUTES:
        raise Refused(f"unknown kind '{kind}'; valid kinds: {', '.join(ROUTES)}")
    for name, value in (("agent", agent), ("model", model), ("effort", effort)):
        _check_token(name, value)
    tiers = ROUTES[kind]
    if escalate and len(tiers) < 2:
        raise Refused(f"'{kind}' is already at its top tier; escalate by hand "
                      "(split the task or ask the user)")
    r_agent, r_model, r_effort, mode = tiers[1 if escalate else 0]
    over = []
    if agent is not None and agent != r_agent:
        r_agent, r_model, r_effort = agent, None, None  # table model and effort fit the table's agent
        over.append("agent")
    elif agent is not None:
        over.append("agent")
    if model is not None:
        r_model = model
        over.append("model")
    if effort is not None:
        r_effort = effort
        over.append("effort")
    return {"kind": kind, "agent": r_agent, "model": r_model, "effort": r_effort, "mode": mode,
            "escalated": escalate, "overridden": over}


_visible = wfgraph.providers.visible  # one escaper for every printed external text


def effort_status(r: dict) -> str:
    """Why the effort does or doesn't reach orca: 'passed', or 'not passed, <reason>'."""
    if not r["effort"]:
        return "not passed, no effort set"
    if r["agent"] not in EFFORT_FLAG_AGENTS:
        return f"not passed, advisory ({r['agent']} has no checked effort path)"
    if not r["model"]:
        return "not passed, advisory (orca needs a model with --effort)"
    return "passed"


ROUTING_MAX_BYTES = 64 * 1024


def routing_config_paths(top: Path | None, home: Path, env: dict,
                         name: str = "routing.json") -> list[Path | None]:
    """routing.json (or another config `name`) files, lowest precedence first: global, then the
    project's (if any). For hooks.json, adapters.json, roles and workflows the global entry is None unless it is
    absolute (see below), so a relative HOME never makes a checkout supply it."""
    if name in ("hooks.json", "adapters.json", "roles", "workflows"):
        # as hooks/context_guard.py global_policy_path: an absolute XDG_CONFIG_HOME, else an
        # absolute HOME/.config, else no global file; a relative one (or ~) would resolve
        # inside whatever checkout is current, and a repository must never supply hooks
        xdg = env.get("XDG_CONFIG_HOME")
        base = Path(xdg) if xdg and os.path.isabs(xdg) else home / ".config"
        paths = [base / "agent-workflow" / name if base.is_absolute() else None]
        if top is not None:
            paths.append(top / ".agent-workflow" / name)
        return paths
    else:
        base = Path(env["XDG_CONFIG_HOME"]).expanduser() if env.get("XDG_CONFIG_HOME") \
            else home / ".config"
    paths = [base / "agent-workflow" / name]
    if top is not None:
        paths.append(top / ".agent-workflow" / name)
    return paths


def _read_routing_config(path: Path, validate=None) -> dict | None:
    """The validated file, or None when it does not exist; any other failure is a refusal.
    `validate(doc, path)` (default wfroles.validate) may raise ValueError."""
    try:
        # O_NONBLOCK so a named pipe cannot hang the open; regular files only, bounded read
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise Refused(f"{path}: not a regular file")
            raw = fh.read(ROUTING_MAX_BYTES + 1)
        if len(raw) > ROUTING_MAX_BYTES:
            raise Refused(f"{path}: larger than {ROUTING_MAX_BYTES} bytes")
        doc = wfgraph.providers.load_json(raw.decode("utf-8"))
    except FileNotFoundError:
        if os.path.islink(path):  # a link to nothing is a broken setting, not an absent file
            raise Refused(f"{path}: a symlink to a missing file") from None
        return None
    except (OSError, ValueError) as exc:  # bad UTF-8, bad JSON, duplicate keys, too deep
        raise Refused(f"{path}: cannot read as JSON: {exc}") from None
    try:
        return (validate or wfroles.validate)(doc, str(path))
    except (wfroles.RolesError, ValueError) as exc:
        raise Refused(str(exc)) from None


def _custom_adapters(top: Path | None, home: Path, env: dict) -> tuple[dict, list[str]]:
    """({name: Adapter}, errors) from the global then the project adapters.json. A broken or
    colliding layer adds an error and contributes nothing; the other layer still loads."""
    P = wfgraph.providers
    found: dict = {}
    errors: list[str] = []
    paths = routing_config_paths(top, home, env, name="adapters.json")
    for source, path in zip(("global", "project"), paths):
        if path is None:
            continue
        try:
            specs = _read_routing_config(
                path, lambda doc, p: P.validate_adapters(doc, p, reserved=tuple(found)))
        except Refused as exc:
            errors.append(str(exc))
            continue
        for name, spec in (specs or {}).items():
            found[name] = P.custom_adapter(name, spec, source, path)
    return found, errors


def _routing_layers(top: Path | None, home: Path, env: dict) -> tuple[list, list[Path]]:
    """([(source, doc)] lowest first, the files that exist)."""
    layers, found = [], []
    for source, path in zip(("global", "project"), routing_config_paths(top, home, env)):
        doc = _read_routing_config(path)
        if doc is not None:
            layers.append((source, doc))
            found.append(path)
    return layers, found


def _cwd_top() -> Path | None:
    top = git_toplevel(Path.cwd())
    return Path(top) if top else None


def _role_route(role: str, flag_preset: str | None, layers: list, agent: str | None,
                model: str | None, effort: str | None, escalate: bool = False) -> dict:
    """wfroles.resolve with the CLI's overrides; a RolesError becomes a refusal."""
    for name, value in (("agent", agent), ("model", model), ("effort", effort)):
        _check_token(name, value)
    try:
        preset, psrc = wfroles.active_preset(flag_preset, layers)
        if escalate:
            preset = wfroles.next_preset(preset)
        r = wfroles.resolve(role, preset, layers, agent, model, effort)
    except wfroles.RolesError as exc:
        raise Refused(str(exc)) from None
    r.update(preset_source=psrc, escalated=escalate)
    return r


def _role_defaults(args, role: str, top: Path | None, home: Path, env: dict) -> str | None:
    """Fill args.agent/model/effort from the configured role (routing.json), CLI flags winning.
    None, with args untouched, when the role is not configured or the named agent is not the
    configured provider (a different agent keeps today's provider defaults). An invalid file is
    refused either way. Returns the route line to print."""
    layers, _ = _routing_layers(top, home, env)
    base = _role_route(role, None, layers, None, None, None)
    if not wfroles.configured(role, base["preset"], layers):
        return None
    if args.agent is not None and args.agent != base["agent"]:
        return None
    r = _role_route(role, None, layers, args.agent, args.model, args.effort)
    status = effort_status(r)
    args.agent = r["agent"]
    args.model = args.model or r["model"]
    args.effort = r["effort"] if status == "passed" else None  # advisory effort is dropped
    return (f"Role {role} (preset {r['preset']}, {r['preset_source']}): {r['agent']}, "
            f"model {r['model'] or 'default'}, effort {r['effort'] or 'default'} ({status}); "
            f"overridden: {', '.join(r['overridden']) or 'none'}")


def _need_agent(args, cmd: str) -> None:
    if args.agent is None:
        raise Refused(f"name the agent (aw {cmd} <ID> <agent>), or set the "
                      f"{'reviewer' if cmd == 'review' else 'implementer'} role in routing.json "
                      "(see aw profiles)")


SIGNAL_FLAGS = ("ambiguity", "components", "dependencies", "risk", "public_interface", "failures")


def cmd_route(args, env: dict, home: Path) -> int:
    signals = {k: getattr(args, k) for k in SIGNAL_FLAGS
               if getattr(args, k, None) is not None and getattr(args, k) is not False}
    if args.kind is not None:
        if args.role or args.preset or signals:
            raise Refused("a kind uses the fixed ROUTES table; use --role or the signal flags "
                          "for presets")
        r = resolve_route(args.kind, args.agent, args.model, args.effort, args.escalate)
        print(f"kind: {r['kind']}")
        print(f"agent: {r['agent']}")
        print(f"model: {r['model'] or 'provider default'}")
        print(f"effort: {r['effort'] or 'provider default'}")
        status = effort_status(r)
        print("effort_passed: " + ("yes" if status == "passed" else "no, " + status.split(", ", 1)[1]))
        print(f"mode: {r['mode']}")
        print(f"escalated: {'yes' if r['escalated'] else 'no'}")
        print(f"overridden: {', '.join(r['overridden']) or 'none'}")
        return OK
    layers, found = _routing_layers(_cwd_top(), home, env)
    role, cls = args.role or "default", None
    if signals:
        if args.role:
            raise Refused("signals pick the role (smol, default or deep); drop --role or the "
                          "signals")
        if args.escalate:
            raise Refused("prior failures are a signal: use --failures N")
        try:
            cls = wfroles.classify(signals)
        except wfroles.RolesError as exc:
            raise Refused(str(exc)) from None
        role = cls["role"]
    r = _role_route(role, args.preset, layers, args.agent, args.model, args.effort,
                    args.escalate)
    if cls:
        shown = ", ".join(f"{n}={v}(+{p})" for n, v, p in cls["points"])
        lo = "1..4" if cls["tier"] == "normal" else "0" if cls["tier"] == "small" else ">= 5"
        print(f"tier: {cls['tier']}")
        print(f"score: {cls['score']}")
        print(f"signals: {shown}")
        print(f"why: score {cls['score']} is {lo}, so {cls['tier']}: role {cls['role']}; "
              f"{cls['mode']}")
    print(f"role: {r['role']}")
    print(f"preset: {r['preset']}")
    print(f"preset_source: {r['preset_source']}")
    print(f"agent: {r['agent']}")
    print(f"model: {r['model'] or 'provider default'}")
    print(f"effort: {r['effort'] or 'provider default'}")
    status = effort_status(r)
    print("effort_passed: " + ("yes" if status == "passed" else "no, " + status.split(", ", 1)[1]))
    src = r["sources"]
    print(f"sources: agent={src['agent']}, model={src['model']}, effort={src['effort']}")
    print("configured: " + ("yes" if wfroles.configured(r["role"], r["preset"], layers)
                            else "no"))
    print("config: " + (_visible(", ".join(str(f) for f in found)) if found else "none"))
    print(f"escalated: {'yes' if r['escalated'] else 'no'}")
    print(f"overridden: {', '.join(r['overridden']) or 'none'}")
    return OK


def cmd_profiles(args, env: dict, home: Path) -> int:
    top = git_toplevel(Path(args.repo).expanduser().resolve())
    top = Path(top) if top else None
    if args.use is None:
        if args.project:
            raise Refused("--project goes with --use")
        layers, found = _routing_layers(top, home, env)
        active, source = wfroles.active_preset(None, layers)
        print("presets: " + ", ".join(wfroles.PRESETS))
        print(f"active preset: {active} ({source})")
        print("config: " + (_visible(", ".join(str(f) for f in found)) if found else "none"))
        shown = args.preset or active
        print(f"showing: {shown}")
        print(f"{'role':<14} {'agent':<12} {'model':<19} {'effort':<7} {'from':<8} configured")
        for role in wfroles.ROLES:
            r = wfroles.resolve(role, shown, layers)
            origin = sorted(set(r["sources"].values()), key=("preset", "global", "project").index)[-1]
            print(f"{role:<14} {r['agent']:<12} {r['model'] or 'default':<19} "
                  f"{r['effort'] or 'default':<7} {origin:<8} "
                  f"{'yes' if wfroles.configured(role, shown, layers) else 'no'}")
        return OK
    if args.preset:
        raise Refused("--preset shows a preset; --use selects one")
    if args.project and top is None:
        raise Refused(f"{args.repo} is not inside a git repository; --project needs one")
    paths = routing_config_paths(top if args.project else None, home, env)
    path = paths[-1]
    if path.is_symlink():
        raise Refused(f"{path} is a symlink; replace it with a regular file first")
    doc = _read_routing_config(path)  # bounded and validated; refuses anything unusual
    text = mode = None
    if doc is not None:
        _, text, mode = read_target(path)  # refuses a hard link
    new = dict(doc) if doc else {}
    if doc is not None and new.get("preset") == args.use:
        print(f"preset already {args.use} in {_visible(str(path))}")
        return OK
    new["preset"] = args.use
    if doc is None:
        new = {"version": 1, **new}
    data = (json.dumps(new, indent=2) + "\n").encode("utf-8")
    if len(data) > ROUTING_MAX_BYTES:
        raise Refused(f"{path}: the result would be {len(data)} bytes, over the "
                      f"{ROUTING_MAX_BYTES} byte limit routing.json is read with; nothing written")
    print(f"would set: preset -> {args.use} in {_visible(str(path))}")
    if not args.apply:
        print("Dry run: nothing written. Add --apply.")
        return CHANGES
    change = {"name": "routing", "path": path, "old": text.encode("utf-8") if text is not None
              else None, "new": data,
              "mode": mode if mode is not None else 0o666 & ~current_umask()}
    if not path.parent.exists():
        change["prune"] = path.parent  # restore removes a directory this command created
    bdir = write_with_backup([change], home, env, f"profiles --use {args.use}")
    print(f"backup: {bdir.name} (undo with: restore {bdir.name} --apply)")
    return OK


# --------------------------------------------------------------------------- context policy
# Thresholds and the strategy selector. The resolver is the hook's own (hooks/context_guard.py,
# loaded from its file, so the two cannot drift); the selector is scripts/wfcontext.py (pure).
CONTEXT_SESSION = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
GIT_SIGNAL_TIMEOUT = 10


@contextlib.contextmanager
def _no_bytecode():
    old = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        yield
    finally:
        sys.dont_write_bytecode = old


def _guard():
    """hooks/context_guard.py as a module (the installed hook is a copy of that one file)."""
    import importlib.util
    path = HOOKS_DIR / GUARD
    spec = importlib.util.spec_from_file_location("aw_context_guard", path)
    mod = importlib.util.module_from_spec(spec)
    with _no_bytecode():
        spec.loader.exec_module(mod)
    return mod


def _context_layers(guard, top: Path | None, home: Path, env: dict) -> tuple[dict | None, dict | None]:
    """(global, project) policy documents; a bad file is a refusal naming it, never its content."""
    docs = []
    paths = (guard.global_policy_path(env.get("XDG_CONFIG_HOME"), str(home)),
             top / ".agent-workflow" / "context.json" if top is not None else None)
    for untrusted, path in enumerate(paths):
        if path is None:
            docs.append(None)
            continue
        try:
            docs.append(guard.read_policy(path, untrusted=bool(untrusted)))
        except (ValueError, OSError) as exc:
            raise Refused(f"{_visible(str(path))}: {_visible(str(exc))}") from None
    return docs[0], docs[1]


# Git for the signals must stay local: no lazy fetch of a missing object from a promisor
# remote, no transport at all, no prompt.
GIT_LOCAL_ENV = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0",
                 "GIT_OPTIONAL_LOCKS": "0"}


def _git_signal(cwd: Path, *argv: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["git", "-C", str(cwd), *argv], capture_output=True,
                              timeout=GIT_SIGNAL_TIMEOUT, env=_local_git_env())
    except (OSError, subprocess.SubprocessError):
        return None


def _git_text(cwd: Path, *argv: str) -> str | None:
    """Trimmed stdout, or None on failure or when it is not valid UTF-8."""
    r = _git_signal(cwd, *argv)
    if r is None or r.returncode != 0:
        return None
    try:
        return r.stdout.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None


CONTEXT_STATE_MAX = 64 * 1024
CONTEXT_STATE_KEYS = ("version", "provider", "model", "branch", "head", "tokens", "strategy",
                      "compactions", "compact_pending", "observed_at")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
# The descriptor-relative path needs exactly these (os.rename with dir_fd replaces atomically on
# POSIX; os.replace is not listed in supports_dir_fd on macOS even though it takes the arguments).
_DIRFD = bool(_NOFOLLOW) and all(f in os.supports_dir_fd for f in (os.open, os.unlink, os.rename))


def _state_refusal(what: str) -> Refused:
    return Refused(f"context state {what}; remove it")


def _context_state_dir(root: Path, create: bool) -> int | None:
    """An fd for <state dir>/context, which must be a real directory (never a symlink); None when
    it does not exist and `create` is false."""
    d = root / "context"
    try:
        if create:
            root.mkdir(parents=True, exist_ok=True)
            try:
                os.mkdir(d, 0o700)
            except FileExistsError:
                pass
        return os.open(d, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW)
    except FileNotFoundError:
        if create:
            raise _state_refusal("directory disappeared") from None
        return None
    except OSError:
        raise _state_refusal("directory is not a plain directory") from None


def _bounded(value: str | None, pattern: str | None = None) -> str | None:
    """A git-derived value that fits the stored schema, else None (unavailable)."""
    if isinstance(value, str) and 0 < len(value) <= 255 and value.isprintable() \
            and (pattern is None or re.fullmatch(pattern, value) is not None):
        return value
    return None


HEAD_PATTERN = r"[0-9a-f]{40}|[0-9a-f]{64}"


def _check_context_state(doc) -> dict:
    def whole(v, hi=10**12):
        return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= hi

    required = set(CONTEXT_STATE_KEYS) - {"tokens"}  # what `advance` always writes
    ok = (isinstance(doc, dict) and required <= set(doc) <= set(CONTEXT_STATE_KEYS)
          and type(doc["version"]) is int and doc["version"] == 1
          and whole(doc["compactions"], 1000) and whole(doc.get("tokens", 0))
          and whole(doc["observed_at"]) and isinstance(doc["compact_pending"], bool)
          and (doc["branch"] is None or _bounded(doc["branch"]))
          and (doc["head"] is None or _bounded(doc["head"], HEAD_PATTERN))
          and (doc["model"] is None or _guard().valid_model(doc["model"]))
          and doc["provider"] in (None, *wfgraph.providers.PROVIDERS)
          and doc["strategy"] in (None, *wfcontext.STRATEGIES))
    if not ok:
        raise _state_refusal("file is malformed")
    return doc


def _read_context_state(root: Path, session: str) -> dict | None:
    name = f"{session}.json"
    if _DIRFD:
        dfd = _context_state_dir(root, False)
        if dfd is None:
            return None
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | _NOFOLLOW, dir_fd=dfd)
        except FileNotFoundError:
            return None
        except OSError:
            raise _state_refusal("file is not a plain file") from None
        finally:
            os.close(dfd)
    else:
        path = root / "context" / name
        if os.path.islink(path) or os.path.islink(path.parent):
            raise _state_refusal("path is a symlink")
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        except FileNotFoundError:
            return None
        except OSError:
            raise _state_refusal("file is unreadable") from None
    try:
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise _state_refusal("file is not a plain file")
            raw = fh.read(CONTEXT_STATE_MAX + 1)
    except OSError:
        raise _state_refusal("file is unreadable") from None
    if len(raw) > CONTEXT_STATE_MAX:
        raise _state_refusal("file is too large")
    try:
        doc = wfgraph.providers.load_json(raw.decode("utf-8"))  # no duplicate keys, NaN or depth
    except ValueError:
        raise _state_refusal("file is malformed") from None
    return _check_context_state(doc)


def _write_context_state(root: Path, session: str, doc: dict) -> Path:
    """Replace <state>/context/<session>.json (mode 0600) inside the validated directory."""
    data = (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode()
    name = f"{session}.json"
    try:
        if not _DIRFD:
            d = root / "context"
            root.mkdir(parents=True, exist_ok=True)
            d.mkdir(mode=0o700, exist_ok=True)
            if os.path.islink(d) or os.path.islink(d / name):
                raise _state_refusal("path is a symlink")
            atomic_write(d / name, data, 0o600)
            return d / name
        dfd = _context_state_dir(root, True)
        tmp = f".{session}.{os.urandom(6).hex()}.tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=dfd)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
            except BaseException:
                try:
                    os.unlink(tmp, dir_fd=dfd)
                except OSError:
                    pass
                raise
            try:
                os.fsync(dfd)
            except OSError:
                pass
        finally:
            os.close(dfd)
    except OSError as exc:
        raise Refused(f"cannot record the context state: {exc.strerror or 'error'}") from None
    return root / "context" / name


def _transcript_signals(guard, path: Path) -> tuple[int | None, str | None, float | None]:
    """(tokens, model, epoch of the last timestamp in the tail); no transcript text leaves."""
    if not path.is_file():
        raise Refused(f"--transcript {_visible(str(path))} is not a file")
    try:
        found = guard.last_usage(path)
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - guard.TAIL_BYTES))
            lines = fh.read().splitlines()
    except OSError as exc:
        raise Refused(f"cannot read the transcript: {exc.strerror or 'error'}") from None
    stamp = None
    for raw in reversed(lines):
        if b'"timestamp"' not in raw:
            continue
        try:
            entry = json.loads(raw)
            ts = entry.get("timestamp") if isinstance(entry, dict) else None
            t = wfbudget._parse_time(ts) if isinstance(ts, str) else None
        except (ValueError, RecursionError, OverflowError, OSError):
            continue  # malformed or out-of-range: never an error that could quote the line
        if t is not None:
            stamp = t
            break
    return (found[0] if found else None), (found[1] if found else None), stamp


def _context_quota(provider: str, env: dict, home: Path, now: float) -> tuple[dict, str]:
    usage = _read_budget_json(_budget_dir(home, env) / "usage.json", "usage file")
    try:
        wfbudget.check_usage(usage)
    except wfbudget.BudgetError as exc:
        raise Refused(str(exc)) from None
    entries = usage.get("providers", {})

    def state(p):
        q = entries.get(p)
        if not q:
            return "none"
        return "exhausted" if wfbudget.quota_exhausted(q, now) else wfbudget.quota_state(
            q, now, usage.get("reserve_pct", wfbudget.RESERVE_PCT))

    mine = state(provider)
    alt = None
    if mine == "exhausted":
        alt = next((p for p in wfgraph.providers.PROVIDERS if p != provider
                    and p in usage.get("authorized", []) and state(p) not in ("near", "exhausted")),
                   None)
    return {"exhausted": mine == "exhausted", "alternative": alt}, mine


def _decimal(text: str) -> int:
    if not re.fullmatch(r"[0-9]{1,12}", text):
        raise argparse.ArgumentTypeError("must be a decimal whole number of at least 0")
    return int(text)


def cmd_context(args, env: dict, home: Path) -> int:
    provider = args.provider or ("claude" if args.transcript else None)
    if provider is None:
        raise Refused("--provider is required (or --transcript, which implies claude)")
    if provider not in wfgraph.providers.PROVIDERS:
        raise Refused(f"unknown provider {_visible(provider)!r}")
    if args.model is not None and not _guard().valid_model(args.model):
        raise Refused("--model must be 1 to 200 characters, free of whitespace and control "
                      "characters")
    if args.tokens is not None and args.transcript:
        raise Refused("--tokens and --transcript are mutually exclusive")
    if args.tokens is not None and args.tokens < 0:
        raise Refused("--tokens must be a whole number of at least 0")
    if args.transcript and provider != "claude":
        raise Refused("--transcript reads a Claude Code transcript: use --provider claude")
    session = args.session
    if session is None and args.transcript:
        stem = Path(args.transcript).stem
        session = stem if CONTEXT_SESSION.match(stem) else None
    if session is not None and not CONTEXT_SESSION.match(session):
        raise Refused("--session must be 1 to 64 letters, digits, `_` or `-`")
    if args.apply and session is None:
        raise Refused("--apply needs --session KEY (the observation is recorded per session)")
    base_ref = args.base
    if base_ref is not None and (not base_ref or base_ref.startswith("-")
                                 or any(c.isspace() or not c.isprintable() for c in base_ref)):
        raise Refused("--base must be a ref name")
    now = time.time()
    guard = _guard()
    repo = Path(args.repo).expanduser().resolve()
    top = git_toplevel(repo)
    top_path = Path(top) if top else None
    gdoc, pdoc = _context_layers(guard, top_path, home, env)
    values, sources, ignored = guard.resolve(provider, args.model, gdoc, pdoc, env)

    tokens, model, stamp, tokens_why = args.tokens, args.model, None, None
    if args.transcript:
        tokens, tmodel, stamp = _transcript_signals(guard, Path(args.transcript).expanduser())
        model = tmodel or args.model
        if tokens is None:
            tokens_why = "no usage record in the transcript"
        if tmodel:  # the model the session really ran changes the policy
            values, sources, ignored = guard.resolve(provider, model, gdoc, pdoc, env)
    elif tokens is None:
        tokens_why = ("pass --tokens, read from /status or /context" if provider != "claude"
                      else "pass --tokens or --transcript")

    state_root = state_dir(home, env)
    state = _read_context_state(state_root, session) if session else None
    no_obs = "no recorded observation; use --session K --apply"

    signals: dict = {}
    why: dict = {}
    branch = head = None
    if top_path is None:
        for k in ("task_switch", "head_drift", "base_drift"):
            signals[k], why[k] = None, "not a git repository"
    else:
        branch = _bounded(_git_text(top_path, "branch", "--show-current"))  # detached: None
        head = _bounded(_git_text(top_path, "rev-parse", "HEAD"), HEAD_PATTERN)
        if state is None:
            signals["task_switch"] = signals["head_drift"] = None
            why["task_switch"] = why["head_drift"] = no_obs
        else:
            if branch and state.get("branch"):
                signals["task_switch"] = branch != state["branch"]
            else:
                signals["task_switch"], why["task_switch"] = None, "branch unknown"
            if head and state.get("head"):
                r = _git_signal(top_path, "merge-base", "--is-ancestor", state["head"], "HEAD")
                code = None if r is None else r.returncode
                signals["head_drift"] = {0: False, 1: True}.get(code)
                if code not in (0, 1):
                    why["head_drift"] = "the recorded commit is not in this repository"
            else:
                signals["head_drift"], why["head_drift"] = None, "HEAD unknown"
        ref = base_ref
        if ref is None and _git_text(top_path, "rev-parse", "--verify", "-q", "origin/HEAD"):
            ref = "origin/HEAD"
        count = _git_text(top_path, "rev-list", "--count", f"HEAD..{ref}") if ref else None
        if count is not None and count.isdigit():
            behind = int(count)
            signals["base_drift"] = behind >= values["base_drift"]
            why["base_drift"] = f"{behind} commits behind {_visible(ref)}"
        else:
            signals["base_drift"] = None
            why["base_drift"] = "no base: pass --base REF" if ref is None else \
                f"cannot compare with {_visible(ref)}"
    if stamp is not None:
        idle = int((now - stamp) // 60)
        signals["idle"] = idle >= values["idle_minutes"]
        why["idle"] = f"{max(idle, 0)} minutes"
    else:
        signals["idle"] = None
        why["idle"] = "claude transcript only (--transcript)" if not args.transcript \
            else "no timestamp in the transcript"

    quota, qstate = _context_quota(provider, env, home, now)
    level = wfgraph.providers.TABLE[provider]["compaction"][0]
    settled = wfcontext.settle(state, tokens, values) if state else None
    strategy, reasons = wfcontext.select(tokens, values, signals, settled, level, quota,
                                         provider)

    def show(sig: str) -> str:
        v = signals.get(sig)
        if v is None:
            return f"unavailable ({why.get(sig, 'no source')})"
        return ("yes" if v else "no") + (f" ({why[sig]})" if sig in why else "")

    print(f"provider: {provider}")
    print(f"model: {_visible(model) if model else 'default'}")
    print("thresholds: " + ", ".join(f"{k}={values[k]} ({sources[k]})" for k in values))
    print("ignored: " + ("none" if not ignored else "; ".join(_visible(i) for i in ignored)))
    print("tokens: " + (str(tokens) if tokens is not None else f"unavailable ({tokens_why})"))
    for sig in ("idle", "head_drift", "base_drift", "task_switch"):
        print(f"{sig}: {show(sig)}")
    alt = f", alternative {quota['alternative']}" if quota["alternative"] else ""
    print(f"quota: {qstate}{alt}")
    print(f"compactions: {(settled or {}).get('compactions', 0)} of {values['max_compactions']}")
    print(f"strategy: {strategy}")
    for r in reasons:
        print(f"why: {r}")
    if args.apply:
        # Branch and head are one baseline (see wfcontext.baseline).
        rec_branch, rec_head = wfcontext.baseline(state, branch, head, signals.get("task_switch"),
                                                  signals.get("head_drift"))
        new = wfcontext.advance(state, tokens, values, strategy, now, rec_head, rec_branch,
                                provider, model)
        try:
            _check_context_state(new)
        except Refused:
            raise Refused("cannot record this observation: it does not fit the state schema") \
                from None
        print(f"Recorded: {_visible(str(_write_context_state(state_root, session, new)))}")
    else:
        print("Dry run: observation not recorded (--session K --apply)")
    return OK if strategy == "continue" else CHANGES


# --------------------------------------------------------------------------- prompt cache
# `aw prompt-cache` (issue #61): read-only. The parsing and the miss rules are scripts/wfpcache.py.
PC_FILE_CAP = 1024 * 1024
PC_TTL_ENV = ("FORCE_PROMPT_CACHING_5M", "CLAUDE_CODE_PROMPT_CACHE_TTL", "ENABLE_PROMPT_CACHING_1H")
PC_KEEPALIVE = "keep-alive: none (aw never sends a request to keep a cache warm)"


def _pc_settings(path: Path, notes: list) -> dict | None:
    """The settings file as an object, or None (absent, too big, unreadable or not an object:
    a note, never a refusal). Callers read only the whitelisted keys."""
    try:
        if not path.is_file():
            return None
        if path.stat().st_size > PC_FILE_CAP:
            notes.append(f"{_visible(str(path))}: skipped, larger than 1 MiB")
            return None
        doc = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError, RecursionError):
        notes.append(f"{_visible(str(path))}: skipped, unreadable")
        return None
    return doc if isinstance(doc, dict) else None


def _pc_file_bytes(path: Path) -> bytes | None:
    try:
        if path.stat().st_size > PC_FILE_CAP:
            return None
        return path.read_bytes()
    except OSError:
        return None


def _pc_findings(top: Path | None, home: Path, env: dict, start: float | None,
                 notes: list) -> tuple[list[dict], str]:
    base = claude_config_dir(home, env)
    settings_files = [base / "settings.json"]
    if top is not None:
        settings_files += [top / ".claude" / "settings.json", top / ".claude" / "settings.local.json"]
    docs = {p: _pc_settings(p, notes) for p in settings_files}
    findings: list[dict] = []

    def add(check: str, message: str, remediation: str) -> None:
        findings.append({"check": check, "message": message, "remediation": remediation})

    for p, doc in docs.items():
        if doc is not None and doc.get("model") == "opusplan":
            add("opusplan", f"{_visible(str(p))}: model is opusplan",
                wfpcache.REMEDIATION["opusplan"])
    if any(isinstance(doc.get("env"), dict) and any(
            isinstance(k, str) and k.startswith("DISABLE_PROMPT_CACHING") for k in doc["env"])
           for doc in docs.values() if doc is not None):
        add("caching_disabled", "DISABLE_PROMPT_CACHING* is set in the settings env",
            wfpcache.REMEDIATION["caching_disabled"])
    if any(k.startswith("DISABLE_PROMPT_CACHING") for k in env):
        add("caching_disabled", "DISABLE_PROMPT_CACHING* is set in the environment",
            wfpcache.REMEDIATION["caching_disabled"])
    startup = [base / "CLAUDE.md"]
    if top is not None:
        startup += [top / "CLAUDE.md", top / ".claude" / "CLAUDE.md", top / "CLAUDE.local.md"]
    loaded: dict[str, Path] = {}
    for f in startup:
        if f.is_file():
            for g in [f, *claude_imports(f, home)]:
                loaded.setdefault(os.path.realpath(g), g)
    by_bytes: dict[bytes, list[Path]] = {}
    block_ids: dict[str, list[Path]] = {}
    for g in loaded.values():
        data = _pc_file_bytes(g)
        if data is None:
            continue
        if data.strip():
            by_bytes.setdefault(data, []).append(g)
        try:
            ids = find_blocks(data.decode("utf-8").splitlines(True))
        except (Refused, UnicodeDecodeError):
            ids = {}
        for bid in ids:
            block_ids.setdefault(bid, []).append(g)
    for paths in by_bytes.values():
        if len(paths) > 1:
            add("duplicate_load", "identical files load at start: "
                + ", ".join(_visible(str(p)) for p in paths), wfpcache.REMEDIATION["duplicate_load"])
    for bid, paths in sorted(block_ids.items()):
        if len(paths) > 1 and not any(paths == p for p in by_bytes.values()):
            add("duplicate_load", f"managed block {_visible(bid)!s} is in "
                + ", ".join(_visible(str(p)) for p in paths), wfpcache.REMEDIATION["duplicate_load"])
    if start is None:
        drift_line = "drift: unavailable (needs --transcript)"
    else:
        drift_line = "drift: none"
        candidates = [(g, "drift_instructions") for g in loaded.values()]
        candidates += [(p, "drift_settings") for p in settings_files]
        if top is not None:
            candidates.append((top / ".mcp.json", "drift_settings"))
        for p, kind in candidates:
            try:
                changed = p.is_file() and p.stat().st_mtime > start
            except OSError:
                changed = False
            if changed:
                add("drift", f"{_visible(str(p))} changed after the session started",
                    wfpcache.REMEDIATION[kind])
        n = sum(1 for f in findings if f["check"] == "drift")
        if n:
            drift_line = f"drift: {n} file(s) changed after the session started"
    return findings, drift_line


def cmd_prompt_cache(args, env: dict, home: Path) -> int:
    provider = args.provider or "claude"
    if provider not in wfgraph.providers.PROVIDERS:
        raise Refused(f"unknown provider {_visible(provider)!r}")
    if args.transcript and provider != "claude":
        raise Refused("--transcript reads a Claude Code transcript: use --provider claude")
    guard = _guard()
    if args.model is not None and not guard.valid_model(args.model):
        raise Refused("--model must be 1 to 200 characters, free of whitespace and control "
                      "characters")
    if wfpcache.METRICS[provider] != "supported":
        why = f"{provider} does not expose cache counts to aw"
        if args.json:
            print(json.dumps({"version": 1, "provider": provider, "metrics": "unavailable",
                              "reason": why, "main": None, "subagents": None, "models": [],
                              "model_switches": 0, "misses": [], "switch_cost": None,
                              "ttl": {"promptCacheTtl": None, "env": []}, "findings": [],
                              "notes": [], "keep_alive": "none"}, ensure_ascii=True,
                             sort_keys=True))
        else:
            print(f"cache metrics: unavailable ({provider} does not expose cache counts to aw)")
            print(PC_KEEPALIVE)
        return OK
    repo = Path(args.repo).expanduser().resolve()
    top = git_toplevel(repo)
    top_path = Path(top) if top else None
    gdoc, pdoc = _context_layers(guard, top_path, home, env)
    parsed = None
    if args.transcript:
        path = Path(args.transcript).expanduser()
        try:
            with open(path, "rb") as fh:
                parsed = wfpcache.parse(fh)
        except OSError as exc:
            raise Refused(f"cannot read the transcript {_visible(str(path))}: "
                          f"{_visible(exc.strerror or 'error')}") from None
    summary = wfpcache.summarize(parsed) if parsed else None
    model = args.model or (summary["last_model"] if summary else None)
    warn = guard.resolve(provider, model, gdoc, pdoc, env)[0]["warn"]
    notes: list[str] = []
    findings, drift_line = _pc_findings(top_path, home, env, parsed["start"] if parsed else None,
                                         notes)
    user = _pc_settings(claude_config_dir(home, env) / "settings.json", [])
    ttl_value = user.get("promptCacheTtl") if user else None
    ttl_value = ttl_value if ttl_value in wfpcache.RETENTION["claude"][1] else None
    ttl_env = [n for n in PC_TTL_ENV if n in env]
    if START_MODELS.get(provider) == "opusplan":
        notes.append("aw start passes --model opusplan to claude (START_MODELS) unless given --model")
    real_misses = [m for m in summary["misses"] if m["cause"] != "compaction"] if summary else []
    out = {"version": 1, "provider": provider, "metrics": "supported",
           "main": summary["main"] if summary else None,
           "subagents": summary["subagents"] if summary else None,
           "models": summary["models"] if summary else [],
           "model_switches": summary["model_switches"] if summary else 0,
           "misses": [{**m, "remediation": wfpcache.REMEDIATION[m["cause"]]}
                      for m in summary["misses"]] if summary else [],
           "switch_cost": summary["switch_cost"] if summary else None,
           "ttl": {"promptCacheTtl": ttl_value, "env": ttl_env},
           "findings": findings,
           "notes": notes, "keep_alive": "none"}
    if args.json:
        print(json.dumps(out, ensure_ascii=True, sort_keys=True))
    else:
        if summary is None:
            print("transcript: none given (pass --transcript PATH for measured misses)")
        else:
            m, s = summary["main"], summary["subagents"]
            ratio = "unavailable" if m["hit_ratio"] is None else f"{m['hit_ratio']:.1%}"
            print(f"calls: {m['calls']}; input {m['input']}, cache read {m['cache_read']}, "
                  f"cache write {m['cache_creation']}")
            print(f"hit ratio: {ratio}")
            sratio = "unavailable" if s["hit_ratio"] is None else f"{s['hit_ratio']:.1%}"
            print(f"subagent calls: {s['calls']}; input {s['input']}, cache read "
                  f"{s['cache_read']}, cache write {s['cache_creation']}; hit ratio: {sratio}")
            print("models: " + (", ".join(_visible(x) for x in summary["models"]) or "none")
                  + f"; main-thread switches: {summary['model_switches']}")
            if summary["skipped"]:
                print(f"skipped lines: {summary['skipped']}")
            for x in summary["misses"]:
                print(f"miss: call {x['call']}, {x['cause']}, ~{x['reprocessed']} tokens "
                      f"re-read; fix: {wfpcache.REMEDIATION[x['cause']]}")
            if summary["switch_cost"] is not None:
                line = (f"switch cost: ~{summary['switch_cost']} tokens re-read uncached on a "
                        "model change (and an effort change on older models)")
                if summary["switch_cost"] >= warn:
                    line += f"; high (>= warn {warn}): hand off to a fresh session instead"
                print(line)
        print("ttl: " + (f"promptCacheTtl {ttl_value}" if ttl_value else "default")
              + (f"; env set: {', '.join(ttl_env)}" if ttl_env else ""))
        for f in findings:
            if f["check"] != "drift":
                print(f"finding: {f['check']}: {f['message']}; fix: {f['remediation']}")
        print(drift_line)
        for f in findings:
            if f["check"] == "drift":
                print(f"finding: drift: {f['message']}; {f['remediation']}")
        for n in notes:
            print(f"note: {n}")
        print(PC_KEEPALIVE)
    return CHANGES if (real_misses or findings) else OK


# --------------------------------------------------------------------------- budgets
# Profiles, modes and the per-task launch ledger live in scripts/wfbudget.py (pure). The ledger
# and the user-entered provider quotas are JSON files under <state dir>/budget/.
BUDGET_CONFIG = Path("docs") / "agent" / "budget.json"  # optional repo overrides of the limits
KIND_ROLES = {"plan": "planner", "plan-complex": "planner", "review": "reviewer"}
TASK_BUDGET_ROLES = {"planner": "planner", "implementer": "implementer", "docs": "implementer",
                     "reviewer": "reviewer", "reconciler": "reconciler",
                     "auditor": "reviewer", "scout": "planner", "verifier": "reviewer",
                     "security-reviewer": "reviewer", "integration": "reconciler"}


def _budget_dir(home: Path, env: dict) -> Path:
    return state_dir(home, env) / "budget"


def _read_budget_json(path: Path, what: str) -> dict:
    if not path.exists():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"{what} {path} is unreadable ({exc}); fix or remove it")
    if not isinstance(doc, dict):
        raise Refused(f"{what} {path} is not a JSON object; fix or remove it")
    return doc


def _write_budget_json(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.is_file() else None  # keep a private file private
    atomic_write(path, (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8"), mode)


def _budget_write(home: Path, env: dict, path: Path, new: dict | None, command: str) -> None:
    """Write (or, with new=None, delete) a budget state file through the toolkit's backup, so
    `aw backups` lists it and `restore` can undo it."""
    old = path.read_bytes() if path.is_file() else None
    data = None if new is None else (json.dumps(new, indent=2, sort_keys=True) + "\n").encode()
    if old == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if old is not None else 0o666 & ~current_umask()
    bdir = write_with_backup([{"name": "budget", "path": path, "old": old, "new": data,
                               "mode": mode}], home, env, command)
    print(f"backup: {bdir.name} (undo with: restore {bdir.name} --apply)")


@contextlib.contextmanager
def _locked(path: Path):
    """An exclusive lock around a ledger's read-check-write, so two launches cannot both take
    the last slot. flock where there is one, else a lock file created exclusively."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    try:
        import fcntl
    except ImportError:
        fcntl = None
    if fcntl:
        with open(lock, "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
        return
    deadline = time.time() + 30
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            if time.time() > deadline:
                raise Refused(f"budget ledger is locked ({lock}); remove it if no launch is running")
            time.sleep(0.05)
    try:
        yield
    finally:
        os.unlink(lock)


def _git_common_dir(here: Path) -> str | None:
    """git's absolute common directory, minus only the final newline (a name may end in a space)."""
    try:
        r = subprocess.run(["git", "-C", str(here), "rev-parse", "--path-format=absolute",
                            "--git-common-dir"], capture_output=True, timeout=30, env=_local_git_env())
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = os.fsdecode(r.stdout[:-1] if r.stdout.endswith(b"\n") else r.stdout)
    return out if r.returncode == 0 and out else None


def _repo_root(repo: Path | None = None) -> Path | None:
    """The repository's identity for budgets, the same for every worktree of it: the parent of
    `<checkout>/.git` (the main checkout), else the git directory itself (a submodule's, a
    separate git directory, a bare repository). For `<checkout>/.git` the name is the one older
    versions hashed, line breaks inside it normalized as `git()` did, so ledgers keep counting.
    A non-.git directory D hashes like a repository whose git dir is D/.git; that needs a git
    directory holding a repository, and is accepted. A separate git directory that is itself
    named `.git` is treated like `<checkout>/.git`: a known limit."""
    common = _git_common_dir((repo or Path.cwd()).resolve())
    if not common:
        return None
    c = Path(common)
    if c.name != ".git":
        return c
    return Path(common.replace("\r\n", "\n").replace("\r", "\n").strip()).parent


def _repo_checkout(repo: Path | None = None) -> Path | None:
    """A checkout path for the repository of `repo` (ctx["repo"], the budget config's home):
    the main checkout for <checkout>/.git, else the target's own toplevel; the git directory
    only when git reports a bare repository. A toplevel that cannot be read is a refusal."""
    here = (repo or Path.cwd()).resolve()
    common = _git_common_dir(here)
    if not common:
        return None
    c = Path(common)
    if c.name == ".git":
        return c.parent
    def run(*argv):
        try:
            return subprocess.run(["git", "-C", str(here), "rev-parse", *argv],
                                  capture_output=True, timeout=30, env=_local_git_env())
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Refused(f"cannot find the checkout of {_visible(str(here))} "
                          f"({type(exc).__name__}), so its budget is unknown; try again")
    r = run("--show-toplevel")
    out = os.fsdecode(r.stdout[:-1] if r.stdout.endswith(b"\n") else r.stdout)
    if r.returncode == 0 and out:
        return Path(out)
    bare = run("--is-bare-repository")
    if bare.returncode == 0 and bare.stdout.strip() == b"true":
        return c
    raise Refused(f"cannot find the checkout of {_visible(str(here))}, so its budget is unknown")


def _repo_tag(root: Path | None) -> str:
    return hashlib.sha256(str(root).encode("utf-8", "surrogateescape")).hexdigest()[:8] \
        if root else "norepo"


def _task_scope(task_id: str, repo: Path | None = None) -> str:
    """Ledger key: the task in this repository, so another repo's task 22 is a separate budget."""
    return f"{worktree_name(task_id)}@{_repo_tag(_repo_root(repo))}"


def _scope_file(home: Path, env: dict, scope: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.@-]", "_", scope).lstrip(".") or "task"
    return _budget_dir(home, env) / "ledgers" / f"{safe}.json"


def _budget_ctx(args, env: dict, home: Path, repo: Path | None = None) -> dict:
    """Profile, effective limits, mode and quotas for this command (nothing is written). The
    repo's budget config is the one of `repo` (default: the current directory's)."""
    root = _repo_checkout(repo)  # never a git directory (it is relaunched from); the ledger is
    top = str(root) if root else git_toplevel(repo or Path.cwd())  # shared by linked worktrees
    cfg_path = Path(env["AW_BUDGET_CONFIG"]) if env.get("AW_BUDGET_CONFIG") else (
        Path(top) / BUDGET_CONFIG if top else None)
    cfg = _read_budget_json(cfg_path, "budget config") if cfg_path else {}
    try:
        limits = wfbudget.merge_limits(cfg.get("profiles"))
        policy = wfbudget.check_policy(cfg)
        profile = getattr(args, "profile", None) or env.get("AW_PROFILE") or wfbudget.DEFAULT_PROFILE
        if profile not in limits:
            raise wfbudget.BudgetError(f"unknown profile {profile!r}; one of: "
                                       f"{', '.join(limits)}")
        usage = _read_budget_json(_budget_dir(home, env) / "usage.json", "usage file")
        wfbudget.check_usage(usage)
        mode = usage.get("mode", "normal")
        eff = wfbudget.effective(limits[profile], mode)
    except wfbudget.BudgetError as exc:
        raise Refused(str(exc))
    task = getattr(args, "task_id", None)
    return {"profile": profile, "mode": mode, "eff": eff, "usage": usage, "limits": limits,
            "policy": policy, "scope": _task_scope(task, repo) if isinstance(task, str) else None,
            "repo": str(root) if root else None, "target": str(repo) if repo else None,
            "approve": bool(getattr(args, "approve_escalation", False)), "home": home, "env": env}


def _sessions_file(home: Path, env: dict) -> Path:
    return _budget_dir(home, env) / "sessions.json"


def _read_sessions(home: Path, env: dict) -> dict:
    path = _sessions_file(home, env)
    doc = _read_budget_json(path, "session index")
    try:
        wfbudget.check_sessions(doc)
    except wfbudget.BudgetError as exc:
        raise Refused(f"{exc} ({path})")
    return doc


def _budget_depth(ctx: dict) -> tuple:
    """(depth of this launch, label), once per command. A person's shell is depth 1; inside an
    Orca session the launcher's recorded depth plus one, or 2 `estimated` for an agent aw did not
    launch (see wfbudget.launcher_depth). The index is read only inside a session."""
    if "depth" not in ctx:
        env = ctx["env"]
        in_session = any(env.get(v) for v in ORCA_SESSION_ENVS)
        doc = _read_sessions(ctx["home"], env) if in_session else {}
        d, label = wfbudget.launcher_depth(
            [env.get("ORCA_AGENT_SESSION_ID"), env.get("ORCA_TERMINAL_HANDLE")], in_session,
            doc, time.time())
        ctx["depth"] = (d + 1, label)
    return ctx["depth"]


def _record_session_depth(home: Path, env: dict, ident, depth: int) -> None:
    """Record a launched child's depth in the session index. Runtime state: no backup, taken
    under its own lock after the launch (never inside the ledger lock). Never fails a launch."""
    path = _sessions_file(home, env)
    try:
        with _locked(path):
            new = wfbudget.add_session(_read_sessions(home, env), ident, depth, time.time())
            _write_budget_json(path, new)
    except (Refused, OSError) as exc:
        print(f"note: the launched agent's depth was not recorded ({_visible(exc)})")


def _quota_line(ctx: dict, agent: str) -> str:
    q = ctx["usage"].get("providers", {}).get(agent)
    if not q:
        return f"provider {agent}: no quota entered"
    now = time.time()
    default = ctx["usage"].get("reserve_pct", wfbudget.RESERVE_PCT)
    state = wfbudget.quota_state(q, now, default)
    reset = wfbudget._parse_time(q.get("resets_at"))
    if state == "reset":
        return (f"provider {agent}: quota entry expired (reset time passed), ignored "
                f"(reset {wfbudget.until(reset, now)})")
    return (f"provider {agent}: quota {q.get('used')}/{q.get('limit')} used "
            f"(soft, reserve {wfbudget.reserve_pct(q, default)}%)"
            f"{', resets ' + str(q['resets_at']) if q.get('resets_at') else ''}"
            f"{' (' + wfbudget.until(reset, now) + ')' if reset is not None else ''}"
            f"{' (near)' if state == 'near' else ''}")


def _metered(ctx: dict, agents: list[str]) -> dict:
    """The metered view of this command's scope for each launching provider (each on its own:
    no sums, no conversion)."""
    measured = ctx["usage"].get("measured", {}).get(ctx.get("scope"), {})
    return {"policy": ctx.get("policy", "warn"),
            "providers": {a: wfbudget.metered_status(ctx["eff"], measured.get(a))
                          for a in agents}}


def _metered_check(ctx: dict, agent: str, warned: set | None = None) -> bool:
    """Warn about, or under policy `gate` refuse, each metered limit the measurement entered for
    this launch's own provider has crossed. An unsupported limit is never checked. Read-only
    and before anything is counted. True when a limit is crossed. `warned` holds the (provider,
    limit) pairs already warned about: each is warned once, a new limit still warns.
    Raises wfbudget.BudgetError."""
    rows = _metered(ctx, [agent])["providers"][agent]
    hit = False
    for key, limit, label, value, crossed in rows:
        if not crossed:
            continue
        hit = True
        what = f"{key} {limit} crossed for {agent} ({label}: {wfbudget._num(value)} entered"
        if ctx.get("policy") == "gate":
            raise wfbudget.BudgetError(f"{what}; policy gate)")
        if warned is None or (agent, key) not in warned:
            print(f"budget warning: {what}; policy warn)")
        if warned is not None:
            warned.add((agent, key))
    return hit


_PENDING_NOTES: list[str] = []  # routing notes held back so the budget summary prints first


def _budget_header(ctx: dict, agents: list[str], concurrency: bool = False,
                   depth: bool = True) -> None:
    for line in wfbudget.describe(ctx["profile"], ctx["eff"], ctx["mode"], concurrency,
                                  _metered(ctx, agents), _budget_depth(ctx) if depth else None):
        print(line)
    for a in agents:
        print(_visible(_quota_line(ctx, a)))
    while _PENDING_NOTES:
        print(_PENDING_NOTES.pop(0))
    sys.stdout.flush()  # before any launch output, also when stdout is a pipe


def _budget_check(ctx: dict, scope: str, role: str, agent: str, task: str,
                  record: bool, ledger: dict | None = None, retry: bool = False) -> dict:
    """Check one launch against the scope's ledger; return the ledger with it counted. With
    `record` the ledger is re-read and written under a lock (the check and the count are one
    step); without it the given ledger is used and nothing is written. Raises BudgetError."""
    path = _scope_file(ctx["home"], ctx["env"], scope)
    depth, depth_label = _budget_depth(ctx)  # before the ledger lock: the index has its own

    def step(cur: dict) -> dict:
        now = time.time()
        wfbudget.check_ledger(cur)  # before anything reads its fields
        wfbudget.check_escalation(cur.get("profile"), ctx["profile"], ctx["approve"])
        wfbudget.check_launch(ctx["eff"], ctx["mode"], cur, role, now, retry, depth,
                              depth_label == "estimated")
        return wfbudget.record(cur, ctx["profile"], role, agent, now, task, retry,
                               limits=ctx["eff"], repo=ctx.get("repo"), mode=ctx["mode"],
                               depth=depth)

    if not record:
        return step(ledger if ledger is not None else _read_budget_json(path, "budget ledger"))
    with _locked(path):
        new = step(_read_budget_json(path, "budget ledger"))
        _write_budget_json(path, new)
    return new


def _budget_release(ctx: dict, scope: str, entry: dict) -> None:
    """Give back a slot taken by _budget_check when the launch never started."""
    path = _scope_file(ctx["home"], ctx["env"], scope)
    with _locked(path):
        led = _read_budget_json(path, "budget ledger")
        launches = list(led.get("launches", []))
        if entry in launches:
            launches.remove(entry)
            if launches:
                led["launches"] = launches
                last = launches[-1]  # the ledger's profile, limits and mode are the last launch's
                for k in ("profile", "limits", "mode"):
                    if k in last:
                        led[k] = last[k]
                _write_budget_json(path, led)
            else:  # nothing launched: no profile or start time is left behind either
                path.unlink()


def _budget_gate(args, env: dict, home: Path, scope: str, role: str, agent: str, task: str,
                 repo: Path | None = None, ctx: dict | None = None):
    """The gate of a single-launch command: print profile, provider and limits and refuse past
    any enforced limit. Returns `reserve`, which _run_orca calls just before it starts orca:
    the launch is counted then, never for a launch that fails before orca runs."""
    # where this launch's measurements are kept: where `usage --task` puts them, which for a
    # task named like a workflow scope is the bare name
    mscope = _measure_scope(task, repo) if scope == _task_scope(task, repo) else scope
    if ctx is None:
        ctx = _budget_ctx(args, env, home, repo)
        ctx["scope"] = mscope  # before the header, which lists the limits against it
        _budget_header(ctx, [agent])
    try:
        ctx["scope"] = mscope
        args.child_depth = _budget_depth(ctx)[0]  # what the launched agent's depth is recorded as
        _budget_check(ctx, scope, role, agent, task, record=False)
        _metered_check(ctx, agent)
    except wfbudget.BudgetError as exc:
        raise Refused(f"budget: {exc}")
    try:  # no lock is held; a block leaves nothing counted
        _on_budget(ctx, home, env, bool(getattr(args, "dry_run", False)),
                   {"task": task, "agent": agent, "model": getattr(args, "model", None),
                    "effort": getattr(args, "effort", None), "role": role,
                    "worktree": getattr(args, "worktree", None),
                    "repo": str(repo) if repo else None}, str(repo) if repo else None)
    except Refused as exc:
        raise Refused(f"budget: {exc}") from None

    def reserve():
        try:
            new = _budget_check(ctx, scope, role, agent, task, record=True)
        except wfbudget.BudgetError as exc:
            raise Refused(f"budget: {exc}")
        entry = new["launches"][-1]
        return lambda: _budget_release(ctx, scope, entry)
    return reserve


def _fallback_gate(home: Path, env: dict, task: str, common,
                   continuation: bool = False, seen: dict | None = None) -> tuple[bool, str]:
    """May a task already routed to one provider move to another? Only a fresh task, or one whose
    last writer released the lease with a handoff. Reads the owner record without its lock (the
    launch fence re-checks under the lock). A record of another task is refused. `seen` receives
    the record's signature, so the fence can refuse a launch whose record changed after it."""
    if continuation:
        return False, (f"task {task} is a continuation with no handoff (a retry or resumed "
                       "attempt)")
    if common is None:
        return True, ""
    doc = _read_task_owner(_owner_file(home, env, _owner_scope(task, common)),
                           issue_number(task) or task, common)  # the form the fence reads it by
    if seen is not None:
        seen["sig"] = _owner_sig(doc)
    cur = doc["current"] if doc else None
    if cur is None:
        return True, ""
    if cur["status"] == "active":
        return False, f"task {task} has an active writer"
    if cur.get("handoff") is None or cur.get("forced"):
        return False, f"task {task} has no verified handoff"
    return True, ""


def _prefer_agent(ctx: dict, agent: str, pinned: bool = False, selector: str | None = None,
                  quiet: bool = False, gate=None) -> str:
    """A routed task's agent, or another authorized provider when its advisory quota is near, its
    quota is exhausted or it is not installed. Only for a launch not yet made. A task that pins a
    model or effort stays where it is: the other provider could not take that model. `gate()`
    returns (ok, reason); a task with an active writer or no verified handoff stays too."""
    installed = _orca_installed(ctx["env"], selector)  # None: unreadable, nothing is excluded
    now = time.time()
    candidates = [p for p in wfgraph.providers.PROVIDERS if installed is None or p in installed]
    entries = ctx["usage"].get("providers", {})
    unavailable = {p for p in wfgraph.providers.PROVIDERS
                   if (installed is not None and p not in installed)
                   or (p in entries and wfbudget.quota_exhausted(entries[p], now))}
    alt = wfbudget.prefer_provider(agent, ctx["usage"], now, candidates, unavailable)
    if alt == agent:
        return agent
    why = "is not installed" if agent in unavailable and (
        installed is not None and agent not in installed) else (
        "is exhausted" if agent in unavailable else "is near")
    if pinned:
        if not quiet:
            _PENDING_NOTES.append(f"note: quota for {agent} {why}, but the task pins "
                                  "a model or effort another provider cannot take; it stays")
        return agent
    if gate is not None:
        ok, reason = gate()
        if not ok:
            if not quiet:
                _PENDING_NOTES.append(
                    f"note: quota for {agent} {why}, but {reason}; it stays on {agent}. A "
                    "fallback needs a released lease with a handoff: aw release <task> "
                    "--handoff <ref> --apply")
            return agent
    if not quiet:
        _PENDING_NOTES.append(f"note: advisory quota for {agent} {why}; this task prefers {alt}")
    return alt


def _ledger_file(home: Path, env: dict, name: str, repo: Path | None = None) -> Path:
    """The ledger file for `name`: a workflow ledger as `usage` lists it (wf-...), else the
    task's ledger in this repository."""
    direct = _scope_file(home, env, name)
    return direct if name.startswith("wf-") and direct.exists() else \
        _scope_file(home, env, _task_scope(name, repo))


def _reserve_arg(pct: int) -> int:
    if not 1 <= pct <= 100:
        raise Refused("--reserve-at must be a whole number from 1 to 100")
    return pct


def _measure_scope(task: str, repo: Path | None = None) -> str:
    """Where a task's measurements live: a workflow's own scope name, else the task in this
    repository (the ledger's key)."""
    return task if re.fullmatch(r"wf-\w{0,30}-[0-9a-f]{8}", task) else _task_scope(task, repo)


def cmd_usage(args, env: dict, home: Path) -> int:
    ctx = _budget_ctx(args, env, home)
    path = _budget_dir(home, env) / "usage.json"

    def edit(base: dict) -> tuple[dict, list[str]]:
        doc, changes = copy.deepcopy(base), []
        if args.set_mode:
            doc["mode"] = args.set_mode
            changes.append(f"mode -> {args.set_mode}")
        if args.quota:
            if args.quota not in wfgraph.providers.PROVIDERS:
                raise Refused(f"unknown provider {args.quota!r}")
            if args.limit is None or args.used is None or args.limit < 1 or args.used < 0:
                raise Refused("--quota needs --limit (>= 1) and --used (>= 0)")
            if args.resets_at and wfbudget._parse_time(args.resets_at) is None:
                raise Refused("--resets-at must be an ISO 8601 time like 2026-12-22T09:00:00Z")
            entry = {"limit": args.limit, "used": args.used}
            if args.resets_at:
                entry["resets_at"] = args.resets_at
            old_pct = (doc.get("providers", {}).get(args.quota) or {}).get("reserve_pct")
            if args.reserve_at is None and old_pct is not None:
                entry["reserve_pct"] = old_pct  # replacing the numbers keeps its threshold
            elif args.reserve_at is not None:
                entry["reserve_pct"] = _reserve_arg(args.reserve_at)
            doc.setdefault("providers", {})[args.quota] = entry
            changes.append(f"quota {args.quota} -> {args.used}/{args.limit} (soft)")
        if args.reserve_at is not None and not args.quota:
            doc["reserve_pct"] = _reserve_arg(args.reserve_at)
            changes.append(f"reserve threshold -> {args.reserve_at}% (all providers without "
                           "their own)")
        elif args.reserve_at is not None:
            changes.append(f"reserve threshold for {args.quota} -> {args.reserve_at}%")
        if args.measure or args.clear_measure:
            if not args.task:
                raise Refused("--measure and --clear-measure need --task")
            for prov in (args.measure, args.clear_measure):
                if prov and prov not in wfgraph.providers.PROVIDERS:
                    raise Refused(f"unknown provider {prov!r}")
            mscope = _measure_scope(args.task)
            by_prov = doc.setdefault("measured", {}).setdefault(mscope, {})
            if args.clear_measure:
                by_prov.pop(args.clear_measure, None)
                changes.append(f"measurement {args.clear_measure} for task {args.task} cleared")
            if args.measure:
                given = {k: v for k, v in (("requests", args.requests), ("tokens", args.tokens),
                                           ("cost", args.cost)) if v is not None}
                if not given:
                    raise Refused("--measure needs --requests, --tokens or --cost")
                if "cost" in given and not (wfbudget._finite(given["cost"]) and given["cost"] >= 0):
                    raise Refused("--cost must be a finite number >= 0")
                if any(v < 0 for v in given.values()):
                    raise Refused("measurements must be >= 0")
                source = "estimated" if args.estimated else "reported"
                old = by_prov.get(args.measure) or {}
                entry = dict(old, **given)
                # provenance is kept per metric: a partial update never relabels or drops
                # another metric's value
                per = {k: (old.get("sources") or {}).get(k, old.get("source")) for k in old
                       if k in ("requests", "tokens", "cost")}
                per.update({k: source for k in given})
                entry["sources"] = per
                entry["source"] = source
                entry["at"] = dt.datetime.now(dt.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")
                by_prov[args.measure] = entry
                changes.append(f"measurement {args.measure} for task {args.task} -> "
                               + ", ".join(f"{k} {v}" for k, v in given.items())
                               + f" ({'estimated' if args.estimated else 'soft'}, entered)")
            if not by_prov:
                doc["measured"].pop(mscope)
            if not doc["measured"]:
                doc.pop("measured")
        if args.clear_quota:
            doc.setdefault("providers", {}).pop(args.clear_quota, None)
            changes.append(f"quota {args.clear_quota} cleared")
        for prov in args.authorize:
            if prov not in wfgraph.providers.PROVIDERS:
                raise Refused(f"unknown provider {prov!r}")
            if prov not in doc.setdefault("authorized", []):
                doc["authorized"].append(prov)
                changes.append(f"authorized {prov}")
        return doc, changes

    doc, changes = edit(ctx["usage"])
    ledger_gone = _ledger_file(home, env, args.reset) if args.reset else None
    if ledger_gone:
        changes.append(f"forget ledger {args.reset}")
    if changes:
        for c in changes:
            print(("set: " if args.apply else "would set: ") + c)
        if not args.apply:
            print("Dry run: nothing written. Add --apply.")
            return CHANGES
        with _locked(path):  # re-read under the lock so a concurrent edit is not lost
            fresh = _read_budget_json(path, "usage file")
            try:
                wfbudget.check_usage(fresh)
            except wfbudget.BudgetError as exc:
                raise Refused(str(exc))
            new, _ = edit(fresh)
            _budget_write(home, env, path, new, "usage")
        if ledger_gone and ledger_gone.exists():
            with _locked(ledger_gone):  # not between a launch's check and its write
                _budget_write(home, env, ledger_gone, None, f"usage --reset {args.reset}")
        return OK
    doc = ctx["usage"]
    shown = set(doc.get("providers", {}))
    if args.task:  # the limits are read against this task's own measurements
        ctx["scope"] = _measure_scope(args.task)
        shown |= set(doc.get("measured", {}).get(ctx["scope"], {}))
    _budget_header(ctx, sorted(shown), concurrency=True, depth=False)
    print("authorized providers: " + (", ".join(doc.get("authorized", [])) or "none")
          + " (a near quota moves only the next routed task to one of these)")
    print(f"reserve threshold: {doc.get('reserve_pct', wfbudget.RESERVE_PCT)}% (soft; a quota "
          "entry may set its own)")
    for mscope, by_prov in sorted(doc.get("measured", {}).items()):
        if args.task and mscope != _measure_scope(args.task):
            continue
        for prov, m in sorted(by_prov.items()):  # one provider at a time: no totals
            def lab(k):
                return "soft" if (m.get("sources") or {}).get(k, m["source"]) == "reported" \
                    else "estimated"
            ks = [k for k in ("requests", "tokens", "cost") if k in m]
            if len({lab(k) for k in ks}) > 1:  # mixed provenance: label each value
                vals = ", ".join(f"{k} {wfbudget._num(m[k])} ({lab(k)})" for k in ks)
                tail = f"(entered {m['at']})"
            else:
                vals = ", ".join(f"{k} {wfbudget._num(m[k])}" for k in ks)
                tail = f"({lab(ks[0]) if ks else 'soft'}, entered {m['at']})"
            print(_visible(f"measured {mscope.rsplit('@', 1)[0]} {prov}: {vals} {tail}"))
    ledgers = _budget_dir(home, env) / "ledgers"
    names = [_ledger_file(home, env, args.task).name] if args.task else (
        sorted(f.name for f in ledgers.glob("*.json")) if ledgers.is_dir() else [])
    if not names:
        print("launches: none recorded")
    for name in names:
        led = _read_budget_json(ledgers / name, "budget ledger")
        try:
            wfbudget.check_ledger(led)
            prof = led.get("profile") if led.get("profile") in ctx["limits"] else ctx["profile"]
            now_cap = wfbudget.effective(ctx["limits"][prof], ctx["mode"])["max_launches"]
            cap = (led.get("limits") or {}).get("max_launches")  # the limit it was checked against
            if not isinstance(cap, int) or isinstance(cap, bool):
                cap = now_cap
        except wfbudget.BudgetError as exc:
            raise Refused(f"{name}: {exc}")
        other = led.get("repo") if led.get("repo") and led.get("repo") != ctx["repo"] else None
        moved = led.get("mode") not in (None, ctx["mode"])  # recorded under another mode
        roles = {}
        for e in led.get("launches", []):
            roles[e.get("role")] = roles.get(e.get("role"), 0) + 1
        print(f"{name[:-5].rsplit('@', 1)[0]}: {len(led.get('launches', []))}/{cap} launches "
              + (f"(cap recorded at the last launch, under mode {led.get('mode', '?')}; the "
                 "mode is now " + ctx["mode"] + "), " if moved else
                 f"(cap recorded at the last launch; {now_cap} under the current "
                 "configuration), " if (cap != now_cap and not other) or moved else "(enforced), ")
              + f"profile {led.get('profile', '?')}; "
              + (", ".join(f"{k} {v}" for k, v in sorted(roles.items(), key=str)) or "none")
              + (f" (repo {_visible(str(other))})" if other else ""))
    return OK


EXEC_REFUSED = 125  # exec's own refusals: 2 would look like the child's exit code


def _artifacts_dir(home: Path, env: dict) -> Path:
    return state_dir(home, env) / "artifacts"


def _open_spool(adir: Path, name: str):
    """(fd, tmp path) of a new private spool file; OSError if the directory is unusable."""
    sd = adir.parent
    sd.mkdir(parents=True, exist_ok=True)
    if adir.is_symlink() or sd.is_symlink():
        raise OSError("the artifacts directory is a symlink")
    adir.mkdir(mode=0o700, exist_ok=True)
    if not adir.is_dir() or adir.is_symlink():
        raise OSError("the artifacts path is not a directory")
    tmp = adir / f".{name}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    return os.open(tmp, flags, 0o600), tmp


def _printable(text: str) -> str:
    """Text that always prints: undecodable argv or path bytes (surrogates) are escaped."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError(errno.EIO, "short write")
        view = view[n:]


def cmd_exec(args, env: dict, home: Path) -> int:
    """Run a command with its argv untouched; print small output verbatim, else an excerpt and
    the path of the full output. Returns the child's exit code (125: exec's own refusal).

    The child's raw output bytes go through wfspill.Capture, which cleans them and decides
    inline vs spilled and what the artifact gets; this function only does the I/O. Anything that can fail on odd
    input (argv, cwd, paths) is prepared before the launch: after it, nothing may replace the
    child's exit code."""
    argv = list(args.command)
    try:
        if not argv:
            raise Refused("no command; usage: aw exec [options] -- CMD [ARGS...]")
        for flag in ("max_lines", "max_bytes", "artifact_cap"):
            if getattr(args, flag) < 1:
                raise Refused(f"--{flag.replace('_', '-')} must be at least 1")
    except Refused as exc:
        print(f"Refused: {exc}")
        return EXEC_REFUSED
    mode = wfspill.detect_mode(argv) if args.mode == "auto" else args.mode
    started = dt.datetime.now(dt.timezone.utc)
    name = wfspill.artifact_name(started.strftime("%Y%m%dT%H%M%SZ"), argv[0],
                                 os.urandom(3).hex())
    adir = Path(os.path.abspath(_artifacts_dir(home, env)))
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = "?"
    header = wfspill.sanitize(_printable(
        f"[aw exec] {shlex.join(argv)}; cwd {cwd}; started "
        f"{started.strftime('%Y-%m-%dT%H:%M:%SZ')}").replace("\n", "\\n").encode("utf-8"))
    shown = _printable(repr(argv[0]))
    try:
        proc = subprocess.Popen(argv, shell=False, stdin=subprocess.DEVNULL, bufsize=0,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except FileNotFoundError:
        hint = "; split the words: aw exec -- " + _printable(argv[0]) if " " in argv[0] else ""
        print(f"[aw exec] command not found: {shown}{hint}")
        return 127
    except PermissionError:
        print(f"[aw exec] permission denied: {shown}")
        return 126
    except (OSError, ValueError) as exc:
        print(f"[aw exec] cannot run {shown}: {_printable(str(exc))}")
        return 126
    cap = wfspill.Capture(args.max_lines, args.max_bytes, args.artifact_cap,
                          wfspill.Excerpt(mode, is_file=os.path.isfile))
    fd, tmp, failure, last, interrupts = None, None, None, b"", 0

    def fail(reason):
        nonlocal fd, tmp, failure
        failure = failure or str(reason)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
            fd = None
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink()
            tmp = None

    def save(data):
        nonlocal fd, tmp, last
        if cap.spilled and fd is None and failure is None:
            try:
                fd, tmp = _open_spool(adir, name)
                _write_all(fd, header.encode("utf-8"))
            except OSError as exc:
                fail(exc)
        if data and fd is not None:
            try:
                _write_all(fd, data)
                last = data[-1:]
            except OSError as exc:
                fail(exc)

    def on_sigint(signum, frame):  # never raises, so a read in progress keeps its bytes
        nonlocal interrupts
        interrupts += 1
        if interrupts > 1:  # a second interrupt asks the child to stop
            with contextlib.suppress(OSError):
                proc.terminate()

    try:
        old_sigint = signal.signal(signal.SIGINT, on_sigint)
        hooked = True
    except ValueError:  # not the main thread, which alone receives signals
        hooked = False
    try:
        out = proc.stdout.fileno()
        try:
            while True:
                chunk = os.read(out, wfspill.READ_CHUNK)
                if not chunk:
                    break
                save(cap.feed(chunk))
            save(cap.finish())
        except Exception as exc:  # a wrapper bug: report it, keep draining, keep the code
            fail(f"internal error: {exc!r}")
            with contextlib.suppress(OSError):
                while os.read(out, wfspill.READ_CHUNK):
                    pass
        code = proc.wait()
    finally:
        if hooked:
            signal.signal(signal.SIGINT, signal.SIG_DFL if old_sigint is None else old_sigint)
        proc.stdout.close()
    note = ""
    if code < 0:
        note = f" (killed by signal {-code})"
        code = 128 + (-code)
    elif interrupts:
        note = " (interrupted)"
    try:
        if not cap.spilled and failure is None:  # small: nothing was spooled, nothing is saved
            text = bytes(cap.inline).decode("utf-8")  # already clean
            sys.stdout.write(text)
            if note:
                print(("" if text.endswith("\n") or not text else "\n")
                      + f"[aw exec] exit {code}{note}")
            sys.stdout.flush()  # here, not at exit, where a closed stdout would set the code
            return code
        total = cap.excerpt.nbytes
        cap_note = f"; ARTIFACT CAPPED at {cap.saved} of {total} bytes" if cap.capped else ""
        trailer = f"[aw exec] exit {code}; {cap.excerpt.nlines} lines, {total} bytes{cap_note}\n"
        path = None
        if fd is not None:
            try:  # an unterminated payload gets a newline so the trailer is its own line
                _write_all(fd, (b"\n" if last != b"\n" else b"") + trailer.encode("utf-8"))
                os.fsync(fd)
                os.close(fd)
                fd = None
                path = adir / f"{name}.log"
                os.replace(tmp, path)
                tmp = None
            except OSError as exc:
                fail(exc)
                path = None
        print("\n".join(cap.excerpt.render(name if path else None)))
        if path is None:
            print(f"[aw exec] WARNING: full output was NOT saved ({_printable(failure)}); "
                  "excerpt only")
            print(f"[aw exec] exit {code}{note}")
        else:
            print(f"[aw exec] exit {code}{note}; full output: {_printable(str(path))}{cap_note}")
        sys.stdout.flush()
    except Exception as exc:  # the same rule: the report may fail, the exit code may not
        fail(exc)
        try:
            print(f"[aw exec] internal error while reporting: {_printable(repr(exc))}")
            print(f"[aw exec] exit {code}{note}")
            sys.stdout.flush()
        except Exception:  # stdout itself is gone (a closed pipe)
            _drop_stdout()
    return code


def _drop_stdout() -> None:
    """Point stdout at the null device, so the interpreter's final flush of what is still
    buffered cannot fail and replace the exit code."""
    with contextlib.suppress(Exception):
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, sys.stdout.fileno())
        os.close(null)


def _resolve_artifact(arg: str, adir: Path) -> Path:
    """The artifact file a name or path refers to; Refused unless it is a regular file, not a
    symlink, directly inside the artifacts directory."""
    if not adir.is_dir() or adir.is_symlink():
        raise Refused(f"no artifacts directory at {adir}; nothing has been saved yet")
    if "/" in arg or os.sep in arg:
        cand = Path(arg).expanduser()
        parent = os.path.abspath(cand.parent)
        if ".." in cand.parts or parent not in (os.path.abspath(adir), os.path.realpath(adir)):
            raise Refused(f"{arg} is not directly inside {adir}")
    else:
        if wfspill.bare_artifact_name(arg) is None:
            raise Refused(f"{arg!r} is not an artifact name")
        cand = adir / arg
        if not os.path.lexists(cand) and os.path.lexists(adir / (arg + ".log")):
            cand = adir / (arg + ".log")
    try:
        st = cand.lstat()
    except OSError:
        raise Refused(f"no artifact {arg!r} in {adir}") from None
    if not stat.S_ISREG(st.st_mode):
        raise Refused(f"{cand} is not a regular file (symlinks are refused)")
    return cand


def cmd_inspect(args, env: dict, home: Path) -> int:
    """Read-only: bounded, numbered lines or grep matches from a saved exec artifact."""
    path = _resolve_artifact(args.artifact, _artifacts_dir(home, env))
    if not 1 <= args.max_matches <= wfspill.INSPECT_MAX_MATCHES:
        raise Refused(f"--max-matches must be 1..{wfspill.INSPECT_MAX_MATCHES}")
    try:
        span = wfspill.parse_span(args.lines) if args.lines else None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except ValueError as exc:
        raise Refused(str(exc)) from None
    except OSError as exc:
        raise Refused(f"cannot open {path}: {exc}") from None
    try:
        with os.fdopen(fd, "rb") as fh:
            size = max(os.fstat(fh.fileno()).st_size, 1)  # one physical line, never split
            lines = (wfspill.sanitize(r) for r in iter(lambda: wfspill.read_line(fh, size), b""))
            try:
                out, status = wfspill.inspect_lines(lines, span, args.grep, args.max_matches,
                                                    args.ignore_case)
            except re.error as exc:
                raise Refused(f"bad --grep pattern: {exc}") from None
    except OSError as exc:
        raise Refused(f"cannot read {path}: {exc}") from None
    print("\n".join(out))
    return OK if status == "ok" else CHANGES


_PRUNE_FD = _DIRFD and os.stat in os.supports_dir_fd and os.listdir in os.supports_fd


def _prune_open(adir: Path):
    """An fd for <state dir>/artifacts, opened relative to a pinned state-dir fd (neither final
    component may be a symlink), or None when either does not exist. Without descriptor support
    it only checks the path and returns None for a missing directory."""
    sd = adir.parent
    if not _PRUNE_FD:
        if sd.is_symlink() or adir.is_symlink() or (adir.exists() and not adir.is_dir()):
            raise Refused(f"{adir} or its parent is not a plain directory")
        return None
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW
    try:
        sfd = os.open(sd, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise Refused(f"{sd} is not a plain directory: {exc}") from None
    try:
        return os.open("artifacts", flags, dir_fd=sfd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise Refused(f"{adir} is not a plain directory: {exc}") from None
    finally:
        os.close(sfd)


def _prune_stat(name: str, dfd, adir: Path):
    if dfd is not None:
        return os.stat(name, dir_fd=dfd, follow_symlinks=False)
    return os.lstat(adir / name)


def cmd_prune_artifacts(args, env: dict, home: Path) -> int:
    """Remove exec artifacts (and crashed spools) older than --older-than days, by mtime. No backup:
    a copy would keep the unredacted output this command exists to remove. Every stat and unlink
    goes through a descriptor pinned on the state directory, so no path swap can redirect a delete;
    without descriptor support only the dry run works."""
    if args.older_than < 1:
        raise Refused("--older-than must be a whole number of days, at least 1")
    adir = Path(os.path.abspath(_artifacts_dir(home, env)))  # the lexical path exec writes to
    dfd = _prune_open(adir)
    if dfd is None and (_PRUNE_FD or not adir.is_dir()):
        print("nothing to remove")
        return OK
    if dfd is None and args.apply:
        raise Refused("this platform lacks the descriptor-relative calls that make deleting safe; "
                      "the dry run works, remove files by hand")
    try:
        try:
            names = sorted(os.listdir(dfd if dfd is not None else adir))
        except OSError as exc:
            raise Refused(f"cannot list {adir}: {exc}") from None
        now = time.time()
        limit = args.older_than * 86400
        rc, left, unreadable, old = OK, 0, 0, []
        for name in names:
            kind = wfspill.artifact_file_kind(name)
            try:
                st = _prune_stat(name, dfd, adir)
            except FileNotFoundError:
                continue
            except OSError as exc:
                rc = CHANGES
                if kind is None:
                    unreadable += 1
                else:
                    print(f"could not stat {name}: {exc}")
                continue
            if kind is None or not stat.S_ISREG(st.st_mode):
                left += 1
            elif now - st.st_mtime > limit:
                old.append((name, kind, st))
        if not args.apply:
            for n, k, st in old:
                print(f"would remove {n} ({k}, {int((now - st.st_mtime) // 86400)} days, "
                      f"{st.st_size} bytes)")
            if old:
                print(f"would remove {len(old)} files, {sum(o[2].st_size for o in old)} bytes; "
                      "run with --apply")
                rc = CHANGES
            else:
                print("nothing to remove")
        else:
            done = freed = changed = 0
            for n, k, st in old:
                try:  # recheck just before the unlink; a window of a few microseconds remains
                    cur = os.stat(n, dir_fd=dfd, follow_symlinks=False)
                    same = (stat.S_ISREG(cur.st_mode) and (cur.st_dev, cur.st_ino) ==
                            (st.st_dev, st.st_ino) and cur.st_mtime_ns == st.st_mtime_ns
                            and now - cur.st_mtime > limit)
                    if not same:
                        changed += 1
                        continue
                    os.unlink(n, dir_fd=dfd)
                    done += 1
                    freed += cur.st_size
                except FileNotFoundError:
                    pass  # already gone: not an error, not counted
                except OSError as exc:
                    print(f"could not remove {n}: {exc}")
                    rc = CHANGES
            print(f"removed {done} files, {freed} bytes" if old else "nothing to remove")
            if changed:
                print(f"kept {changed} files that changed since they were listed")
        print(f"left alone: {left} entries aw did not write")
        if unreadable:
            print(f"could not stat {unreadable} entries aw did not write")
        return rc
    finally:
        if dfd is not None:
            os.close(dfd)


class _Capped(bytes):
    """stdout read up to a cap; `truncated` says git had more."""
    truncated = False


DISCOVER_CALL_CAP = 64 * 1024 * 1024  # any git call of discover that has no cap of its own
DISCOVER_ERR_CAP = 64 * 1024


def _discover_run(argv: list, env: dict, input: bytes | None, cap: int, step: str,
                  ok: tuple) -> _Capped:
    """Run git, reading at most `cap` bytes of stdout (and 64 KiB of stderr) as it arrives: past
    the cap git is killed and the result is marked truncated, so a huge output is never held."""
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE if input is not None
                                else subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env)
    except OSError as exc:
        raise Refused(f"cannot run git {step}: {_visible(str(exc))}") from None
    box = {"out": bytearray(), "err": bytearray(), "over": False}

    def pump(stream, key, limit):
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    return
                room = limit - len(box[key])
                box[key] += chunk[:max(room, 0)]
                if len(chunk) > room and key == "out":
                    box["over"] = True
                    proc.kill()
                    return
        except (OSError, ValueError):
            pass

    def feed():
        try:
            proc.stdin.write(input)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                proc.stdin.close()
    threads = [threading.Thread(target=pump, args=(proc.stdout, "out", cap), daemon=True),
               threading.Thread(target=pump, args=(proc.stderr, "err", DISCOVER_ERR_CAP),
                                daemon=True)]
    if input is not None:
        threads.append(threading.Thread(target=feed, daemon=True))
    for t in threads:
        t.start()
    deadline = time.monotonic() + GIT_STAMP_TIMEOUT
    for t in threads:
        t.join(max(deadline - time.monotonic(), 0))
    if any(t.is_alive() for t in threads):
        proc.kill()
        proc.wait()
        raise Refused(f"git {step} timed out after {GIT_STAMP_TIMEOUT}s; no manifest was built")
    try:
        proc.wait(max(deadline - time.monotonic(), 0.01))
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise Refused(f"git {step} timed out after {GIT_STAMP_TIMEOUT}s; no manifest was built") from None
    for stream in (proc.stdout, proc.stderr):
        with contextlib.suppress(OSError):
            stream.close()
    out = _Capped(bytes(box["out"]))
    out.truncated = box["over"]
    if box["over"]:
        return out
    if proc.returncode not in ok:
        err = bytes(box["err"]).decode("utf-8", "replace").strip().splitlines()[:1]
        raise Refused(f"git {step} failed (exit {proc.returncode}"
                      + (f": {_visible(err[0][:200])}" if err else "") + "); no manifest was built")
    return out


def _discover_git(top, *argv: str, input: bytes | None = None, ok: tuple = (0,),
                  cap: int | None = None, env: dict | None = None) -> bytes:
    """stdout of one local-only git call for `discover` (NUL-separated output where git has -z);
    Refused naming the step on a timeout or an exit code outside `ok`: a manifest is never
    printed from a failed step. `cap` bounds what is read: past it the bytes returned have
    `.truncated` set; a call with no cap of its own is refused instead of cut."""
    step = argv[0]
    out = _discover_run(["git", "-C", str(top), "--no-optional-locks", *argv],
                        env=_local_git_env() if env is None else env, input=input,
                        cap=cap or DISCOVER_CALL_CAP, step=step, ok=ok)
    if out.truncated and cap is None:
        raise Refused(f"git {step} printed more than {DISCOVER_CALL_CAP >> 20} MiB; no manifest "
                      "was built")
    return out


def _save_artifact(home: Path, env: dict, name: str, data: bytes) -> Path:
    """Write `data` as the private artifact `name` (state dir, 0600); OSError when it cannot."""
    adir = Path(os.path.abspath(_artifacts_dir(home, env)))
    fd, tmp = _open_spool(adir, name)
    try:
        _write_all(fd, data)
        os.fsync(fd)
    except OSError:
        os.close(fd)
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    os.close(fd)
    path = adir / f"{name}.log"
    try:
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return path


def cmd_discover(args, env: dict, home: Path) -> int:
    """Read-mostly: a bounded manifest of the files to read first for a task, from paths, a diff
    base and fixed-string queries. Git runs under the local-only environment and nothing else is
    executed; the only write is the overflow artifact under the state directory."""
    for flag in ("max_files", "max_lines", "max_bytes"):
        if getattr(args, flag) < 1:
            raise Refused(f"--{flag.replace('_', '-')} must be at least 1")
    if not (args.path or args.base is not None or args.query):
        raise Refused("no seeds; pass at least one of --path, --base or --query")
    if args.base is not None and (not args.base or args.base.startswith("-")
                                  or any(c.isspace() or not c.isprintable() for c in args.base)):
        raise Refused("--base must be a ref name")
    for q in args.query:
        if not q or not q.isprintable():
            raise Refused("--query must be non-empty text on one line")
    repo = Path(args.repo).expanduser().resolve()
    top = git_toplevel(repo)
    if not top:
        raise Refused(f"{_visible(str(repo))} is not inside a git work tree")
    top = os.path.realpath(top)

    cpath = (None if args.no_cache else
             wfdiscover.cache_file(state_dir(home, env), top))  # --no-cache: neither read nor write

    def diff_git(*argv):
        # compares with the working tree: a filter in this checkout's config is refused, and so
        # is a populated submodule (git would open it and run what its own config names)
        env2 = _own_git_env(top)
        def index_listing(t):
            raw = _discover_git(t, "ls-files", "--stage", "-z", env=env2,
                                cap=wfdiscover.LISTING_BYTES)
            if raw.truncated:  # an unread rest could hold a populated submodule: refuse
                raise Refused("the index listing passed "
                              f"{wfdiscover.LISTING_BYTES >> 20} MiB; the submodules could not "
                              "be checked, so no manifest was built")
            return raw
        _refuse_populated_submodules(top, env2, index_listing)
        return _discover_git(top, argv[0], "--ignore-submodules=dirty", *argv[1:], env=env2)
    try:
        m = wfdiscover.build(top, str(repo), lambda *a, **k: _discover_git(top, *a, **k), diff_git,
                             args.path, args.base, args.query, env.get("PATH"),
                             dependents=args.dependents, cache_path=cpath)
    except wfdiscover.DiscoverError as exc:
        raise Refused(str(exc)) from None
    name = wfspill.artifact_name(dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
                                 "discover", os.urandom(3).hex())
    total = len(m["files"])
    apath = str(Path(os.path.abspath(_artifacts_dir(home, env))) / f"{name}.log")

    def save(full: bytes):
        """(artifact path or None, warning or None)."""
        try:
            _save_artifact(home, env, name, full)
            return apath, None
        except OSError as exc:
            return None, f"full manifest was NOT saved ({_printable(str(exc))[:60]})"
    if args.json:
        pub = {k: v for k, v in m.items() if k not in ("unprintable", "seed")}
        pub["files"] = [{k: v for k, v in f.items() if k != "seed"} for f in m["files"]]

        def dump(obj):
            return json.dumps(obj, separators=(",", ":"))

        def size(obj):
            return len(dump(obj).encode("utf-8"))
        lists = ("files", "docs", "not_found", "notes")

        def build(cuts: dict, artifact, warning):
            """The whole documented object: every key of v1, the lists cut as `cuts` says."""
            o = {**pub, **{k: pub[k][:n] for k, n in cuts.items()}}
            o["truncated"] = total - len(o["files"])
            o["artifact"] = artifact
            if warning:
                o["warning"] = warning
            return o
        full_cuts = {k: len(pub[k]) for k in lists}
        full_cuts["files"] = min(total, args.max_files)
        cuts = dict(full_cuts)
        smallest = {k: 0 for k in lists}
        if total <= args.max_files and size(build(cuts, None, None)) <= args.max_bytes:
            print(dump(build(cuts, None, None)))
            return OK
        # something is cut: the artifact (the whole object) holds all of it, and its path or a
        # warning is part of what must fit
        floor = size(build(smallest, apath, None))
        if floor > args.max_bytes:
            raise Refused(f"--json needs at least {floor} bytes for this repository (every list "
                          f"emptied, the full manifest in an artifact); --max-bytes is "
                          f"{args.max_bytes}")
        path, warning = save(dump({**pub, "artifact": apath, "truncated": 0}).encode("utf-8")
                             + b"\n")
        # drop, in this order, whatever does not fit; halve the files, then one item at a time
        for key in lists:
            while size(build(cuts, path, warning)) > args.max_bytes and cuts[key]:
                cuts[key] = cuts[key] // 2 if key == "files" else cuts[key] - 1
        out = build(cuts, path, warning)
        if size(out) > args.max_bytes:  # only a long warning can still make it too big
            out = build(smallest, path, warning[:20] if warning else None)
        if size(out) > args.max_bytes:
            raise Refused(f"--json needs at least {size(out)} bytes for this repository; "
                          f"--max-bytes is {args.max_bytes}")
        print(dump(out))
        return OK
    text, spilled, shown, clipped = wfdiscover.render(m, args.max_files, args.max_lines,
                                                      args.max_bytes)
    sys.stdout.write(text)
    if spilled:
        path, warning = save(wfdiscover.render(m, None, None, None, full=True)[0].encode("utf-8"))
        note = f"{shown} of {total} files shown" + ("; some lines shortened" if clipped else "")
        if path:
            print(f"[aw discover] {note}; full manifest: {_printable(path)} (aw inspect {name})")
        else:
            print(f"[aw discover] WARNING: {warning}; {note}")
    sys.stdout.flush()
    return OK


REPORT_FILTERS = ("project", "task", "provider", "model", "role", "profile")
REPORT_METRICS_FLAGS = (*REPORT_FILTERS, "by", "since", "until")


def _report_date(flag: str, text: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise Refused(f"{flag} must be a date as YYYY-MM-DD")
    try:
        return dt.date.fromisoformat(text).isoformat()
    except ValueError:
        raise Refused(f"{flag} must be a date as YYYY-MM-DD")


def _report_metrics(args, env: dict, home: Path, ledgers: list) -> int:
    """The metrics view: events from the local store plus launches from the ledgers. Read-only."""
    keys = [k for part in (args.by or "").split(",") for k in [part.strip()] if part]
    if args.by is not None and not keys:
        raise Refused("--by needs at least one key")
    for k in keys:
        if k not in wfmetrics.GROUP_KEYS:
            raise Refused(f"--by key must be one of {', '.join(wfmetrics.GROUP_KEYS)}")
    lead = "day" if args.daily else "week" if args.weekly or args.trend else None
    if args.trend and args.daily:
        raise Refused("--trend cannot be combined with --daily")
    if lead and lead not in keys:
        keys.insert(0, lead)
    if len(set(keys)) != len(keys):
        raise Refused("--by repeats a key")
    filters = {}
    for k in REPORT_FILTERS:
        v = getattr(args, k)
        if v is None:
            continue
        if k == "task":
            v = worktree_name(v)
        if k == "provider":
            ok = v in wfmetrics.PROVIDERS
        elif k == "role":
            ok = v in wfmetrics.ROLES
        elif k == "profile":
            ok = v in wfmetrics.PROFILES
        elif k == "project":
            ok = any(wfmetrics.PATTERNS[n].fullmatch(v) for n in ("project", "project_name"))
        else:
            ok = bool(wfmetrics.PATTERNS[k].fullmatch(v))
        if not ok or wfmetrics._secret(v):
            raise Refused(f"--{k} does not match its pattern or known values")
        filters[k] = v
    fmt = args.format or ("json" if args.json else "text")
    if args.json and fmt != "json":
        raise Refused("--json cannot be combined with another --format")
    since = _report_date("--since", args.since) if args.since else None
    until = _report_date("--until", args.until) if args.until else None
    today = dt.datetime.now(dt.timezone.utc).date()
    if since is None and lead == "day":
        since = (today - dt.timedelta(days=13)).isoformat()  # 14 UTC days, today included
    elif since is None and lead == "week":
        since = (today - dt.timedelta(days=today.weekday() + 49)).isoformat()  # this ISO week and the 7 before it: 8 weeks
    if since and until and since > until:
        raise Refused("--since is after --until")
    try:
        events = wfmstore.read(state_dir(home, env), time.time())
    except (wfmetrics.MetricsError, wfmstore.StoreError) as exc:
        raise Refused(str(exc)) from None
    launches = wfreport.ledger_launches(ledgers, worktree_name)
    rows = wfreport.aggregate(events, launches, keys, filters, since, until)
    period = {"since": since, "until": until}
    rollup = None
    if "project" in keys:  # all projects together, still per provider
        rkeys = [k for k in keys if k != "project"]
        rollup = wfreport.aggregate(events, launches, rkeys, filters, since, until)
    tr = rtr = None
    if args.trend:
        tr = wfreport.trend(rows, keys + (["provider"] if "provider" not in keys else []))
        if rollup is not None:
            rtr = wfreport.trend(rollup, rkeys + (["provider"] if "provider" not in rkeys else []))
    if fmt == "json":
        print(json.dumps(wfreport.metrics_json(rows, keys, period, rollup, tr, rtr),
                         indent=2, sort_keys=True))
    elif fmt == "csv":
        csv.writer(sys.stdout, lineterminator="\n").writerows(
            wfreport.metrics_csv(rows, keys, rollup, tr, rtr))
    else:
        print("\n".join(_visible(x) for x in wfreport.render_metrics(rows, keys, period, rollup,
                                                                      tr, rtr)))
    return OK


BENCH_MAX_BYTES = 4 * 1024 * 1024


class _BenchDup(ValueError):
    pass


def _bench_pairs(pairs: list) -> dict:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise _BenchDup("has a duplicate key")
    return dict(pairs)


def _read_bench_json(path):
    """JSON for `aw bench`: a regular file (never a symlink or pipe) of at most BENCH_MAX_BYTES,
    no duplicate keys, bounded depth. Raises ValueError with a fixed message: neither the path nor
    anything parsed or raised by the JSON module is echoed."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        raise ValueError("cannot be opened (missing, unreadable or a symlink)") from None
    try:
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > BENCH_MAX_BYTES:
                raise ValueError("is not a regular file of at most 4 MiB")
            raw = fh.read(BENCH_MAX_BYTES + 1)
    except OSError:
        raise ValueError("cannot be read") from None
    if len(raw) > BENCH_MAX_BYTES:
        raise ValueError("is not a regular file of at most 4 MiB")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_bench_pairs)
    except _BenchDup:
        raise ValueError("has a duplicate key") from None
    except (ValueError, RecursionError):  # includes bad UTF-8 and bad JSON
        raise ValueError("is not valid JSON") from None
    if wfgraph.graph._depth(data) > wfgraph.graph.MAX_DEPTH:
        raise ValueError("is nested too deeply")
    return data


def _load_json(path: str, what: str = "file"):
    try:
        return _read_bench_json(path)
    except ValueError as exc:
        raise Refused(f"the {what} {exc}") from None


def _report_compare(args) -> int:
    """`report --compare BASE ENH`: two benchmark artifacts side by side. Reads two files only."""
    if args.daily or args.weekly or args.trend or args.format or any(
            getattr(args, k) is not None for k in REPORT_METRICS_FLAGS):
        raise Refused("--compare cannot be combined with --daily, --weekly, --trend, --format, "
                      "--by, a filter, --since or --until")
    try:
        cmp = wfbench.compare(_load_json(args.compare[0], "baseline artifact"),
                              _load_json(args.compare[1], "enhanced artifact"))
    except wfbench.BenchError as exc:
        raise Refused(str(exc)) from None
    if args.json:
        print(json.dumps(wfbench.compare_json(cmp), indent=2, sort_keys=True))
    else:
        print("\n".join(_visible(x) for x in wfbench.render_compare(cmp)))
    return OK


def cmd_bench(args, env: dict, home: Path) -> int:
    """Benchmark suite: print the mock artifact, one arm's workflow, or the artifact collected from
    the local store. Read-only; a live run is always refused (it would launch billed sessions)."""
    suite = _load_json(args.suite, "suite")
    bad = wfbench.check_suite(suite)
    if bad:
        raise Refused("; ".join(_plain(e) for e in bad))
    arm = args.arm
    if args.live:
        raise Refused(wfbench.gate_text(suite, arm))
    try:
        if args.mock:
            out = wfbench.mock_artifact(suite, arm)
        elif args.graph:
            out = wfbench.arm_graph(suite, args.graph, arm)
        else:
            ledgers_dir = _budget_dir(home, env) / "ledgers"
            named = []
            for f in sorted(ledgers_dir.glob("*.json")) if ledgers_dir.is_dir() else []:
                try:
                    named.append((f.name, _read_bench_json(f)))
                except ValueError:
                    pass  # a symlink, oversized or unreadable ledger is skipped
            try:
                events = wfmstore.read(state_dir(home, env), time.time())
            except (wfmetrics.MetricsError, wfmstore.StoreError) as exc:
                raise Refused(str(exc)) from None
            out = wfbench.recorded_artifact(suite, arm, events,
                                            wfreport.ledger_launches(named, worktree_name))
    except wfbench.BenchError as exc:
        raise Refused(str(exc)) from None
    print(json.dumps(out, indent=2, sort_keys=True))
    return OK


def cmd_report(args, env: dict, home: Path) -> int:
    """Read-only: launch counts per profile from the ledgers (the legacy view, byte-identical
    without flags), or with any metrics flag the local metrics store plus the ledgers."""
    if args.compare:
        return _report_compare(args)
    ledgers_dir = _budget_dir(home, env) / "ledgers"
    docs, named = [], []
    for f in sorted(ledgers_dir.glob("*.json")) if ledgers_dir.is_dir() else []:
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = None
        docs.append(doc)
        named.append((f.name, doc))
    if args.daily or args.weekly or args.json or args.trend or args.format or any(
            getattr(args, k) is not None for k in REPORT_METRICS_FLAGS):
        return _report_metrics(args, env, home, named)
    print("\n".join(wfreport.render(wfreport.summarize(docs))))
    return OK


def _metrics_number(flag: str, text: str, integer: bool):
    """A numeric flag value; a bad one is refused by flag name, never echoed."""
    try:
        return int(text) if integer else float(text)
    except ValueError:
        raise Refused(f"{flag} must be {'an integer' if integer else 'a number'}")


def cmd_metrics(args, env: dict, home: Path) -> int:
    """Record one local metrics event entered by a person (nothing is estimated or read from a
    provider). A dry run without --apply; the event is refused whole by wfmetrics.check_event."""
    state = state_dir(home, env)
    now = time.time()
    try:
        flags = {k: getattr(args, k) for k in (*wfmetrics.COUNTS, "duration_min", "usage_delta",
                 "billable", "usage_unit", "billable_unit", "validation", "model", "role",
                 "profile", "at") if getattr(args, k, None) is not None}
        if not args.task:
            if flags or args.provider or args.repo or args.apply or args.transcript:
                raise Refused("--task is required to record an event")
            events = wfmstore.read(state, now)
            print(f"metrics store: {_visible(str(state.joinpath(*wfmstore.PATH_PARTS)))}")
            print(f"events: {len(events)}")
            print(f"schema v{wfmetrics.VERSION}")
            return OK
        if args.transcript:
            return _metrics_transcript(args, flags, state, now)
        if not args.provider:
            raise Refused("--provider is required to record an event")
        ev = {"v": wfmetrics.VERSION, "task": worktree_name(args.task), "provider": args.provider}
        if args.at is not None:
            at = wfbudget._parse_time(args.at)
            if at is None:
                raise Refused("--at is not an ISO 8601 time")
            ev["at"] = at
        else:
            ev["at"] = now
        root = _repo_root(Path(args.repo) if args.repo else None)
        ev["project"] = _repo_tag(root)
        name = wfmetrics.safe_name(root.name) if root is not None else None
        if name:
            ev["project_name"] = name
        for k in ("model", "role", "profile", "validation", "usage_unit", "billable_unit"):
            if flags.get(k) is not None:
                ev[k] = flags[k]
        for k in wfmetrics.COUNTS:
            if k in flags:
                ev[k] = _metrics_number("--" + k.replace("_", "-"), flags[k], True)
        for k in ("usage_delta", "billable"):
            if k in flags:
                ev[k] = _metrics_number("--" + k.replace("_", "-"), flags[k], False)
        if "duration_min" in flags:
            mins = _metrics_number("--duration-min", flags["duration_min"], False)
            ev["duration_s"] = mins * 60
        wfmetrics.check_event(ev, now)
        if not args.apply:
            print("event: " + _visible(" ".join(f"{k}={ev[k]}" for k in sorted(ev))))
            print("dry run: nothing written (rerun with --apply)")
            return CHANGES
        path = wfmstore.append(state, [ev], now)
        print(f"recorded 1 event in {_visible(str(path))}")
        return OK
    except (wfmetrics.MetricsError, wfmstore.StoreError) as exc:
        raise Refused(str(exc)) from None


def _metrics_transcript(args, flags: dict, state: Path, now: float) -> int:
    """`aw metrics --transcript PATH`: one event per (model, UTC day) from a Claude transcript.
    Only counts, model names and times are read; message text never is."""
    if args.provider not in (None, "claude"):
        raise Refused("--transcript reads a Claude Code transcript: use --provider claude")
    banned = [k for k in flags if k in wfmetrics.COUNTS and k != "rework"] + [
        k for k in ("duration_min", "usage_delta", "billable", "usage_unit", "billable_unit",
                    "model", "at") if k in flags]
    if banned:
        raise Refused("--transcript measures tokens, requests, peak context, duration, model and "
                      "time itself: drop " + ", ".join("--" + k.replace("_", "-")
                                                        for k in banned))
    path = Path(args.transcript).expanduser()
    try:
        with open(path, "rb") as fh:
            parsed = wfpcache.parse(fh)
    except OSError as exc:
        raise Refused(f"cannot read the transcript: {_visible(exc.strerror or 'error')}") \
            from None
    if not parsed["calls"]:
        raise Refused("the transcript has no usage records to ingest")
    base = {"v": wfmetrics.VERSION, "task": worktree_name(args.task), "provider": "claude",
            "at": now}
    root = _repo_root(Path(args.repo) if args.repo else None)
    base["project"] = _repo_tag(root)
    name = wfmetrics.safe_name(root.name) if root is not None else None
    if name:
        base["project_name"] = name
    try:
        key = parsed["session"] or str(path.resolve())
    except OSError:
        key = str(path)
    events = wfmetrics.from_transcript(parsed, base, key)
    extra = {k: flags[k] for k in ("role", "profile", "validation") if k in flags}
    if "rework" in flags:
        extra["rework"] = _metrics_number("--rework", flags["rework"], True)
    events[0].update(extra)  # on the first event only, so they are not counted per model or day
    for ev in events:
        wfmetrics.check_event(ev, now)
    totals: dict = {}
    for ev in events:
        t = totals.setdefault(ev["model"], [0, 0, 0])
        if "raw_tokens" in ev:
            t[0] += ev["raw_tokens"]
        else:
            t[2] += 1
        t[1] += ev["requests"]
    print(f"transcript: {len(events)} event(s) from {sum(t[1] for t in totals.values())} call(s)")
    for model in sorted(totals):
        raw, calls, gaps = totals[model]
        print(_visible(f"  {model}: " + (f"{raw} raw tokens" if not gaps else
                       f"raw tokens {wfmetrics.NOT_MEASURED} in {gaps} event(s)")
                       + f" in {calls} calls"))
    if not args.apply:
        print("dry run: nothing written (rerun with --apply)")
        return CHANGES
    dest = wfmstore.append(state, events, now)
    print(f"recorded {len(events)} event(s) in {_visible(str(dest))}; ingesting the same "
          "transcript again replaces these buckets in reports")
    return OK


def _metrics_task_event(home: Path, env: dict, checkout: str | None, tid: str, agent: str,
                        role: str | None, model: str | None, status: str, attempts: int,
                        launched_at: float | None) -> None:
    """Record one automatic event when a `workflow run --apply` task ends: `validation` pass or
    fail, `rework` (attempts beyond the first) and wall-clock `duration_s` from its launch
    (waiting for the answer included). Counts and a verdict only; a failed write never fails the
    run, it prints a note."""
    try:
        now = time.time()
        ev = {"v": wfmetrics.VERSION, "at": now, "task": worktree_name(tid), "provider": agent,
              "validation": "pass" if status == "done" else "fail",
              "rework": max(attempts - 1, 0)}
        if model:
            ev["model"] = model
        if role:
            ev["role"] = role
        root = _repo_root(Path(checkout)) if checkout else None
        ev["project"] = _repo_tag(root)
        name = wfmetrics.safe_name(root.name) if root is not None else None
        if name:
            ev["project_name"] = name
        if launched_at is not None:
            ev["duration_s"] = max(now - launched_at, 0.0)
        wfmetrics.check_event(ev, now)
        wfmstore.append(state_dir(home, env), [ev], now)
    except (wfmetrics.MetricsError, wfmstore.StoreError, OSError, Refused) as exc:
        print(f"note: metrics not recorded ({_visible(exc)})")


START_MODELS = {"claude": "opusplan"}  # start's default when no --model: plan on Opus, build on Sonnet


def _model_opts(model: str | None, effort: str | None) -> list[str]:
    opts = []
    if model:
        opts += ["--model", model]
    if effort:
        if not model:
            raise Refused("--effort needs --model (orca requires both)")
        opts += ["--effort", effort]
    return opts


def _launch_opts(args) -> list[str]:
    return _model_opts(args.model, args.effort)


def _degrade(args, top: Path | None = None, home: Path | None = None,
             env: dict | None = None) -> list[str]:
    """Drop the --model or --effort the agent cannot take (the capability table), and return the
    notes to print after the budget summary. adapters.json is read only for an agent that is not
    built-in; a broken file then refuses the launch."""
    P = wfgraph.providers
    adapter = None
    if args.agent and args.agent not in P.BUILTINS and home is not None:
        custom, errors = _custom_adapters(top, home, env or {})
        if errors:
            raise Refused("; ".join(errors))
        adapter = custom.get(args.agent)
    if adapter is not None:
        args.model, args.effort, notes = adapter.launch_options(args.model, args.effort)
    else:
        args.model, args.effort, notes = P.launch_options(args.agent, args.model, args.effort)
    return [_visible(f"note: {n}") for n in notes]


def _launch_cmd(selector: str, agent: str, model: str | None, effort: str | None,
                prompt: str, json_out: bool = False) -> list[str]:
    """The one `orca agent launch` builder (switch, review and workflow run share it)."""
    return ["orca", "agent", "launch", "--worktree", selector, "--agent", agent,
            *_model_opts(model, effort), "--prompt", prompt] + (["--json"] if json_out else [])


ROLE_BUDGET = {"planner": "planner", "reviewer": "reviewer", "reconciler": "reconciler"}


def cmd_start(args, env: dict, home: Path) -> int:
    if args.role is not None and args.kind is not None:
        raise Refused("--role and --kind are two ways to route; give one")
    if args.preset is not None and args.role is None:
        raise Refused("--preset needs --role")
    contract = brief_text = None  # set only by --role with a specialist
    implicit_role = False  # a role chosen from routing.json is not an invoked specialist
    here = Path(args.repo).expanduser().resolve()
    stop = git_toplevel(here)
    top = Path(stop) if stop else None
    if args.kind is None and args.role is None and not args.agent and not args.request \
            and args.agent_opt is None:
        layers, _ = _routing_layers(top, home, env)  # an invalid file is refused here
        pre = _role_route("implementer", None, layers, None, None, None)["preset"]
        if wfroles.configured("implementer", pre, layers):
            args.role = "implementer"  # no words at all: unambiguous
            implicit_role = True
    if args.kind is not None or args.role is not None:  # the agent comes from the route unless --agent is given
        args.request = ([args.agent] if args.agent else []) + args.request
        args.agent = args.agent_opt
    else:
        if args.agent_opt is not None:
            raise Refused("--agent needs --kind or --role; without it the agent is the second argument")
        if not args.agent:  # the same argparse error the command gave before --kind existed
            args.start_parser.error("the following arguments are required: agent")
    n = issue_number(args.task_id)
    if not n:
        check_task_id(args.task_id)
    ck_here = _checkout(here)
    if Path(ck_here.common).name != ".git":
        raise Refused(f"aw start needs a repository whose git directory is <main checkout>/.git; "
                      f"{_visible(here)} is in a submodule, a separate-git-dir checkout or a "
                      "bare repository. Use aw switch with --worktree path:<dir> instead.")
    repo = Path(ck_here.common).parent  # the main checkout, also when run from a linked worktree
    branch = args.branch or (f"issue/{n}" if n else f"task/{args.task_id}")
    request = " ".join(args.request).strip()
    if not request and not n:
        raise Refused("say what the task is, e.g. aw start fix-login codex \"login fails on ...\", "
                      "or give a GitHub issue number: aw start 42 codex")
    name = worktree_name(args.task_id)
    seen: dict = {}  # the owner record the fallback gate read
    fallback_sig = _NOSIG  # set when the agent moved: the fence must find that same record
    if args.kind is not None:
        r = resolve_route(args.kind, args.agent, args.model, args.effort)
        if args.agent is None:  # routed, not chosen: a near advisory quota prefers another provider
            gate = lambda: _fallback_gate(home, env, args.task_id, ck_here.common, seen=seen)
            alt = _prefer_agent(_budget_ctx(args, env, home, repo), r["agent"],
                                pinned=bool(args.model or args.effort), gate=gate)
            if alt != r["agent"]:
                fallback_sig = seen["sig"]
                r = resolve_route(args.kind, alt, args.model, args.effort)
        args.agent, args.model = r["agent"], r["model"]
        status = effort_status(r)
        args.effort = r["effort"] if status == "passed" else None
        route_line = (f"Route {r['kind']}: {r['agent']}, model {r['model'] or 'default'}, "
                      f"effort {r['effort'] or 'default'} ({status}); {r['mode']}; "
                      f"overridden: {', '.join(r['overridden']) or 'none'}")
    elif args.role is not None:
        if args.role in wfspecialist.BUILTIN and not implicit_role:
            contract, brief_text = _specialist(args.role, top=top)
            route_role, budget_role = contract["model_role"], contract["budget_role"]
        else:
            route_role, budget_role = args.role, ROLE_BUDGET.get(args.role, "implementer")
        layers, _ = _routing_layers(top, home, env)
        r = _role_route(route_role, args.preset, layers, args.agent, args.model, args.effort)
        if args.agent is None:
            gate = lambda: _fallback_gate(home, env, args.task_id, ck_here.common, seen=seen)
            alt = _prefer_agent(_budget_ctx(args, env, home, repo), r["agent"],
                                pinned=bool(args.model or args.effort), gate=gate)
            if alt != r["agent"]:
                fallback_sig = seen["sig"]
                r = _role_route(route_role, args.preset, layers, alt, args.model, args.effort)
        args.agent, args.model = r["agent"], r["model"]
        status = effort_status(r)
        args.effort = r["effort"] if status == "passed" else None
        route_line = (f"Route role {r['role']} (preset {r['preset']}, {r['preset_source']}): "
                      f"{r['agent']}, model {r['model'] or 'default'}, "
                      f"effort {r['effort'] or 'default'} ({status}); "
                      f"overridden: {', '.join(r['overridden']) or 'none'}")
    else:
        route_line = _role_defaults(args, "implementer", top, home, env)
        if route_line is None:  # the legacy default only when no configured role applies
            args.model = args.model or START_MODELS.get(args.agent)
    dropped = _degrade(args, top, home, env)
    cmd = ["orca", "worktree", "create", "--repo", f"path:{repo}", "--name", name,
           "--branch", branch]
    if args.base:
        cmd += ["--base-branch", args.base]
    if n:
        prompt = ISSUE_START_PROMPT.format(
            n=n, branch=branch, request=f"\nAlso from me: {request}" if request else "")
    else:
        prompt = START_PROMPT.format(id=args.task_id, request=request, branch=branch)
    if args.grill:
        prompt += GRILL_NOTE
        _note_missing_grilling(args.agent, home, env)
    if brief_text:
        prompt += "\n\n" + brief_text
    cmd += ["--agent", args.agent, *_launch_opts(args), "--prompt", prompt]
    # one role for the budget gate, the fence ledger and the pre-launch hook
    launch_role = budget_role if args.role else KIND_ROLES.get(args.kind, "implementer")
    reserve = _budget_gate(args, env, home, _task_scope(args.task_id, Path(ck_here.top)),
                           launch_role, args.agent, args.task_id, repo)
    task = n or args.task_id
    fence = _Fence(env, home, task, _owner_scope(args.task_id, ck_here.common), ck_here.common,
                   "start", launch_role, args.agent, args.model, args.effort, f"name:{name}", branch,
                   force=_confirm_force if args.force else None, fallback_sig=fallback_sig)
    fence.check(args.dry_run)
    reserve = fence.wrap(reserve)
    if route_line:
        print(route_line)  # after the budget summary, which comes first
    if contract and _specialist_note(contract, args.agent):
        print("note: " + _specialist_note(contract, args.agent))
    for note in dropped:
        print(note)
    rc = _run_orca(cmd, env, args.dry_run, reserve=reserve, after=fence.after,
                   hold=lambda: fence.launch_fd, child_depth=(home, args.child_depth),
                   hook=_launch_hook(home, args, args.agent, launch_role,
                                     f"name:{name}", repo, repo))
    if rc == OK:
        tid = n or args.task_id
        print(f"Next: when it stops, it runs aw release {tid} --handoff <comment URL or "
              f"HANDOFF.md path> --apply; then aw switch {tid} <agent>, or aw review {tid} "
              "<agent>.")
    return rc


def _note_missing_grilling(agent: str, home: Path, env: dict) -> None:
    """--grill works without the skill (the prompt has a fallback); say how to add it."""
    target = "claude" if agent == "claude" else "codex"  # every other CLI: ~/.agents/skills
    root = skill_roots([target], home, env, follow_symlinks=True)[0]
    if not (root["real"] / "grilling" / "SKILL.md").is_file():
        _PENDING_NOTES.append(  # held back so the budget summary prints first
            f"Note: no grilling skill in {root['path']} on this host; the agent will "
            "interview you without it. To add it: aw install-extras --apply")


def _selector_repo(selector: str | None, env: dict | None = None,
                   strict: bool = False, roots: dict | None = None) -> Path | None:
    """The repository a worktree selector points into: the directory of `path:<dir>`, or the
    path `orca worktree show` gives for a name:/id: selector. None (the current directory's
    repository) when there is no selector or Orca cannot resolve it. A launch (`strict`) refuses
    a name:/id: selector Orca cannot resolve, rather than charge the wrong repository. `roots`
    caches _repo_root per directory across many lookups."""
    if not selector:
        return None
    if selector.startswith("path:"):
        target = Path(selector[5:]).expanduser()
    else:
        exe = shutil.which("orca", path=(env or os.environ).get("PATH", ""))
        if not exe:
            return None
        try:
            done = subprocess.run([exe, "worktree", "show", "--worktree", selector, "--json"],
                                  env=env, capture_output=True, timeout=LAUNCH_TIMEOUT_SECONDS)
            doc = json.loads(done.stdout.decode("utf-8")) if done.returncode == 0 else None
            target = Path(doc["result"]["worktree"]["path"])
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            if strict:
                raise Refused(f"orca cannot find the worktree {selector}, so its repository's "
                              "budget is unknown; check the selector or use path:<dir>")
            return None
    if not target.is_dir():
        return None
    if roots is None:
        roots = {}
    if target not in roots:
        roots[target] = _repo_root(target)
    if not roots[target] and strict and not selector.startswith("path:"):
        raise Refused(f"orca placed {selector} at {target}, but its repository cannot be "
                      "found, so its budget is unknown")
    return target if roots[target] else None


def _relaunch(args, env: dict, role: str, note: str, home: Path, preamble: str = "",
              ctx: dict | None = None, role_line: str | None = None,
              cfg_role: str | None = None, spec_role: str | None = None,
              base_prompt: str | None = None) -> int:
    selector = args.worktree or f"name:{worktree_name(args.task_id)}"
    spec = (_specialist(spec_role or role, schema=base_prompt is None)  # advisor: one schema
            if role == "reviewer" else None)  # before any budget or orca call
    if role == "takeover":
        _check_selector(selector)
    # the budget and ledger are the target repo's; with a context already printed, that context's
    # repo is the target, so one launch never mixes two lookups
    target = (Path(ctx["repo"]) if ctx["repo"] else None) if ctx else _selector_repo(
        selector, env, strict=not args.dry_run)
    ck = None
    if role == "takeover" and target is not None:
        # the one resolution of the target: the budget, the prompt, the role defaults, the fence
        # and the launch path all come from this checkout, never from the selector again
        ck = _checkout(target)
        target = Path(ck.top)
    shown = Path(ctx["target"]) if ctx and ctx.get("target") else target  # the prompt's checkout
    root = Path(ck.top) if ck else Path(git_toplevel(shown or Path.cwd()) or ".")
    if cfg_role:  # the project layer is the launch target's repository, else the cwd's
        tl = ck.top if ck else (git_toplevel(target) if target else None)
        role_line = _role_defaults(args, cfg_role, Path(tl) if tl else _cwd_top(), home, env)
        _need_agent(args, "switch")
    prompt = (base_prompt if base_prompt is not None
              else fill_prompt(launch_prompts(root)[role], args.task_id)) + note
    if spec:
        prompt += "\n\n" + spec[1]
    supervised = role == "reviewer" and any(env.get(v) for v in ORCA_SESSION_ENVS)
    dropped = _degrade(args, root, home, env)
    launch_role = "reviewer" if role == "reviewer" else "implementer"  # budget and hook agree
    reserve = _budget_gate(args, env, home, _task_scope(args.task_id, target),
                           launch_role, args.agent, args.task_id, target, ctx)
    fence = None
    if role == "takeover":  # a writer: fenced like `start`
        common = ck.common if ck else None
        fence = _Fence(env, home, issue_number(args.task_id) or args.task_id,
                       _owner_scope(args.task_id, common), common, "switch", "takeover", args.agent,
                       args.model, args.effort, selector,
                       force=_confirm_force if getattr(args, "force", False) else None, ck=ck,
                       check_github=getattr(args, "check_github", False))
        fence.check(args.dry_run)
        reserve = fence.wrap(reserve)
        prompt += fence.note + confirm_note(args.task_id, fence.inherited, fence.top)
        if ck:  # launch where the checks ran: a name, alias or `active` may move
            selector = "path:" + ck.top
    # An agent's own workspace is "current"; a derived name:<worktree> may not exist.
    cmd = None if supervised else _launch_cmd(selector, args.agent, args.model, args.effort, prompt)
    if role_line:
        print(role_line)
    if preamble:
        print(preamble)  # after the budget summary, which comes first
    if spec and _specialist_note(spec[0], args.agent):
        print("note: " + _specialist_note(spec[0], args.agent))
    for line in dropped:
        print(line)
    hook = _launch_hook(home, args, args.agent, launch_role,
                        (args.worktree or "current") if supervised else selector, root, root)
    if supervised:
        return _run_worker(args.worktree or "current", args.agent, args.model, args.effort, prompt,
                           env, args.dry_run, reserve, (home, args.child_depth), hook=hook)
    return _run_orca(cmd, env, args.dry_run, reserve=reserve,
                     after=fence.after if fence else None,
                     hold=(lambda: fence.launch_fd) if fence else None,
                     child_depth=(home, args.child_depth), hook=hook)


# Orca documents no single "inside an agent session" marker. ORCA_TERMINAL_HANDLE is documented
# (a terminal agent's own handle, "when set"); ORCA_AGENT_SESSION_ID is only observed in agent
# chats (Orca's guides say "Orca session ID" but never name this variable).
ORCA_SESSION_ENVS = ("ORCA_TERMINAL_HANDLE", "ORCA_AGENT_SESSION_ID")


def _run_worker(selector: str, agent: str, model: str | None, effort: str | None, prompt: str,
                env: dict, dry_run: bool, reserve=None, child_depth=None, hook=None) -> int:
    """Inside an Orca agent session the reviewer is a supervised worker, so the caller can wait
    for its result. The prompt goes in a spec file; a dry run prints a placeholder, writes none."""
    cmd = ["orca", "orchestration", "worker-start", "--environment", "local", "--spec-file",
           "<spec file>", "--worktree", selector, "--agent", agent, *_model_opts(model, effort)]
    if dry_run:
        return _run_orca(cmd, env, True, supervised=True, hook=hook)
    path = None
    try:
        fd, path = tempfile.mkstemp(prefix="aw-review-spec-", suffix=".md")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(prompt)
    except OSError as exc:
        if path:
            _unlink_quietly(path)
        raise Refused(f"cannot write the reviewer spec file: {exc}; nothing was launched")
    cmd[cmd.index("<spec file>")] = path
    try:
        # Orca exports ORCA_CLI_COMMAND in sessions it starts; its guides say to use that
        # executable and never fall back to another. Only the supervised launch does so.
        return _run_orca(cmd, env, False, env.get("ORCA_CLI_COMMAND") or "orca",
                         supervised=True, reserve=reserve, child_depth=child_depth, hook=hook)
    finally:
        _unlink_quietly(path)


def _unlink_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def cmd_switch(args, env: dict, home: Path) -> int:
    return _relaunch(args, env, "takeover", SWITCH_NOTE, home, cfg_role="implementer")


CI_POLL_SECONDS = 30
CI_NO_CHECKS_GRACE = 300  # seconds to wait for the first check to be registered
GH_TIMEOUT_SECONDS = 120
MAX_CHECKS = 100  # gh pages beyond this, possibly across commits, so refuse instead


def _gh_pr(ref: str) -> list[str]:
    """gh arguments naming a pull request: owner/repo#N, a URL or a number."""
    if ref.startswith("-"):
        raise Refused(f"--pr {ref!r} is not a pull request reference")
    m = re.fullmatch(r"([\w.-]+/[\w.-]+)#(\d+)", ref)
    return [m.group(2), "-R", m.group(1)] if m else [ref]


def _gh(env: dict, *args: str, timeout: float = GH_TIMEOUT_SECONDS,
        need: str = "--after-ci needs it to read the pull request") -> subprocess.CompletedProcess:
    exe = shutil.which("gh", path=env.get("PATH", ""))
    if not exe:
        raise Refused(f"'gh' is not on PATH; {need}")
    try:
        return subprocess.run([exe, *args], env=env, text=True, capture_output=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Refused(f"'gh' did not answer within {int(timeout)}s") from None


def _pr_info(env: dict, ref: str, timeout: float = GH_TIMEOUT_SECONDS) -> dict:
    r = _gh(env, "pr", "view", *_gh_pr(ref), "--json", "headRefOid,state,statusCheckRollup",
            timeout=timeout)
    try:
        info = json.loads(r.stdout)
    except ValueError:
        info = {}
    if r.returncode != 0 or not info.get("headRefOid"):
        raise Refused(f"cannot read pull request {ref}: {(r.stderr or '').strip()[:200]}")
    return info


def ci_state(rollup: list | None) -> str:
    """pass, fail, pending or none, from the check results GitHub reports for the PR head."""
    if not rollup:
        return "none"
    pending = False
    for c in rollup:
        if c.get("__typename") == "StatusContext":
            st = c.get("state")
            if st == "SUCCESS":
                continue
            if st in ("FAILURE", "ERROR"):
                return "fail"
            pending = True
        elif c.get("status") != "COMPLETED":
            pending = True
        elif c.get("conclusion") not in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            return "fail"  # failed, cancelled, timed out, action required, ...
    return "pending" if pending else "pass"


def _check_names(rollup: list) -> tuple:
    """The check inventory, as a sorted list so two same-named jobs from different workflows
    are two entries."""
    return tuple(sorted((str(c.get("__typename")), str(c.get("workflowName") or ""),
                         str(c.get("name") or c.get("context"))) for c in rollup))


def _missing(rollup: list, required: list[str]) -> list[str]:
    """The required checks not (yet) reported on the PR head. A requirement is an exact check
    name (a job name or a status context); each one needs its own check, so repeating a name
    requires that many jobs, which is how two same-named jobs in different workflows are
    required."""
    have: dict[str, int] = {}
    for c in rollup:
        name = str(c.get("name") or c.get("context"))
        have[name] = have.get(name, 0) + 1
    missing = []
    for n in required:
        if have.get(n, 0):
            have[n] -= 1
        else:
            missing.append(n)
    return missing


def wait_for_ci(env: dict, ref: str, timeout: float, required: list[str] | None = None) -> str:
    """Poll one query that returns the head commit with its checks, so a result always belongs
    to the commit it names. Returns that commit once the same set of checks has been seen
    passing on two polls in a row (a fast first check must not hide jobs not yet registered),
    with every `required` check name among them (a late job cannot be seen otherwise)."""
    sha, started, passed = "", time.monotonic(), None
    while True:
        # A request may not run past the deadline (plus a short grace for the last poll).
        elapsed = time.monotonic() - started
        info = _pr_info(env, ref, min(GH_TIMEOUT_SECONDS, max(timeout - elapsed, 0) + 10))
        rollup = info.get("statusCheckRollup") or []
        if info.get("state") != "OPEN":
            raise Refused(f"pull request {ref} is {info.get('state')}, not OPEN")
        if sha and info["headRefOid"] != sha:
            raise Refused("a new commit was pushed while waiting; rerun aw review --after-ci")
        if len(rollup) >= MAX_CHECKS:
            raise Refused(f"{len(rollup)} checks are too many to verify reliably; no reviewer "
                          "launched")
        if not sha:
            sha = info["headRefOid"]
            print(f"Waiting for CI on {ref} at {sha[:9]} (no agent is running; Ctrl-C to stop)")
        state = ci_state(rollup)
        if state == "fail":
            raise Refused("CI did not pass on that commit; no reviewer launched")
        if state == "pass" and _missing(rollup, required or []):
            state = "pending"  # a required job has not registered yet
        if state == "pass":
            names = _check_names(rollup)
            if passed == names and elapsed <= timeout:
                return sha
            passed = names
        else:
            passed = None
            if state == "none" and not required and elapsed > CI_NO_CHECKS_GRACE:
                raise Refused("no CI checks were reported for the pull request; no reviewer "
                              "launched")
        if elapsed > timeout:
            raise Refused(f"CI had not finished after {int(timeout // 60)} minutes; "
                          "rerun aw review --after-ci")
        time.sleep(max(0, min(CI_POLL_SECONDS, timeout - elapsed)))


# --------------------------------------------------------------------------- ownership
# One record per task under <state dir>/owners/ (scripts/wfowner.py). Runtime state like the
# budget ledger: no backup and no restore, since restoring could revive a stale lease. Every
# read-modify-write holds the registry lock; it is never held across the orca call.
OWNER_MAX = 64 * 1024
HANDOFF_MAX = 64 * 1024
EXISTING_MAX = wfowner.EXISTING_MAX
FINGERPRINT_CAP = 256 * 1024 * 1024
GIT_STAMP_TIMEOUT = 30


def _owners_dir(home: Path, env: dict) -> Path:
    return state_dir(home, env) / "owners"


def _owner_file(home: Path, env: dict, scope: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.@-]", "_", scope).lstrip(".") or "task"
    return _owners_dir(home, env) / f"{safe}.json"


def _owner_unreadable(path, reason) -> Refused:
    exc = Refused(f"ownership record {_visible(path)} is unreadable ({_visible(reason)}), so aw "
                  "cannot tell who is writing. Inspect it; remove it only if no agent is "
                  "writing in that task's worktree.")
    exc.reason = str(reason)
    return exc


def _read_owner(path: Path) -> dict | None:
    """The validated record, None when there is none; anything else is refused (R8)."""
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0))  # a FIFO must not block
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _owner_unreadable(path, exc.strerror or "cannot open") from None
    try:
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > OWNER_MAX:
                raise _owner_unreadable(path, "not a regular file of at most 64 KiB")
            data = fh.read(OWNER_MAX + 1)
    except OSError as exc:
        raise _owner_unreadable(path, exc.strerror or "cannot read") from None
    try:
        return wfowner.check(wfgraph.providers.load_json(data.decode("utf-8")))
    except (ValueError, UnicodeDecodeError) as exc:  # Invalid is a ValueError
        raise _owner_unreadable(path, str(exc)[:200]) from None


def _read_task_owner(path: Path, task: str, repo: Path | None) -> dict | None:
    """The record of this task, None when there is none. A record of another task or
    repository under the same file name (42 and issue-42 map to one name) is refused: it is
    not this task's lease and must not be read, replaced or released as if it were."""
    doc = _read_owner(path)
    if doc and (doc["task"] != task or (repo and doc["repo"] and doc["repo"] != str(repo))):
        raise Refused(f"ownership record {_visible(path)} belongs to task "
                      f"{_visible(doc['task'])}, not task {_visible(task)} (task IDs 42 and "
                      "issue-42 share one record name). Use one form of the ID. Nothing was "
                      "recorded or launched.")
    return doc


def _write_owner(path: Path, doc: dict) -> None:
    """Validate, then write: the tool never writes what its own reader rejects."""
    try:
        wfowner.check(doc)
        while True:
            data = (json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode()
            if len(data) <= OWNER_MAX or not doc["history"]:
                break
            doc = dict(doc, history=doc["history"][1:])  # history is informational: drop the oldest
    except ValueError as exc:
        raise Refused(f"internal: refusing to write an invalid ownership record ({exc})")
    if len(data) > OWNER_MAX:
        raise Refused("internal: ownership record is too large to write")
    _ensure_owners_dir(path.parent)
    atomic_write(path, data, 0o600)


def _ensure_owners_dir(d: Path) -> None:
    if d.is_symlink():
        raise Refused(f"{_visible(d)} is a symlink; remove it")
    d.parent.mkdir(parents=True, exist_ok=True)
    d.mkdir(mode=0o700, exist_ok=True)
    if not d.is_dir():
        raise Refused(f"{_visible(d)} is not a directory")


@contextlib.contextmanager
def _owner_lock(home: Path, env: dict):
    d = _owners_dir(home, env)
    _ensure_owners_dir(d)
    with _locked(d / "registry"):
        yield


def _unlink_owner(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


# Git run on a checkout the ownership code does not trust: never a program its repo-local config
# names, never a repository or config the caller's environment redirects it to. Every GIT_*
# variable of the shell is dropped (aw sets its own: GIT_LOCAL_ENV and the config pairs below), so
# nothing can redirect the repository or the config, or inject one. fsmonitor, hooks and submodule
# recursion are off through the highest-precedence config scope. A filter driver is a program git
# runs on status and diff, and one defined in the checkout's own config (local or worktree scope,
# includes followed) is refused before any git call that could run it: see _refuse_local_filters.
# Filters from the user's global and system config are theirs and stay.
_GIT_BASE_CONFIG = (("core.fsmonitor", "false"), ("core.hooksPath", os.devnull),
                    ("submodule.recurse", "false"))


class ConfigRefused(Refused):
    """The checkout's git config is one aw will not run git under (not the same as an unreadable
    checkout: `_own_git` reports that as no result, and passes this one on)."""


def _git_env(pairs: tuple) -> dict:
    """The environment without any GIT_* variable of the caller, plus aw's own local-only
    settings and `pairs` of config as GIT_CONFIG_* (the highest-precedence scope)."""
    env = _no_git_env()
    env.update(GIT_LOCAL_ENV)
    env["GIT_CONFIG_COUNT"] = str(len(pairs))
    for i, (k, v) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    return env


def _local_git_env() -> dict:
    """The environment of every git call of aw: _git_env with the base config, so no program a
    repo's config names runs and no missing object is fetched. Called at run time only."""
    return _git_env(_GIT_BASE_CONFIG)


def _run_git(cwd, argv: tuple, env: dict) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["git", "-C", str(cwd), "--no-optional-locks", *argv],
                              capture_output=True, timeout=GIT_STAMP_TIMEOUT, env=env)
    except (OSError, subprocess.SubprocessError):
        return None


def _refuse_local_filters(top) -> None:
    """Refuse (ConfigRefused) a checkout whose own git config defines any `filter.*` key, of any
    driver name (the empty one too) and any variable: .git/config, config.worktree and the files
    they include (include and includeIf, as git evaluates them). The listing is NUL-separated
    `scope origin key` triples under the sanitized environment, so a redirected or injected
    config cannot hide a key. Also refuses when the config cannot be listed."""
    def fail():
        return Refused(f"cannot read the git config of {_visible(top)}; nothing was recorded or "
                       "launched.")
    r = _run_git(top, ("config", "--list", "-z", "--show-scope", "--show-origin", "--name-only"),
                 _git_env(_GIT_BASE_CONFIG))
    if r is None or r.returncode != 0:
        raise fail()
    parts = r.stdout.split(b"\0")
    if parts.pop() != b"" or len(parts) % 3:
        raise fail()
    for scope, origin, key in zip(parts[0::3], parts[1::3], parts[2::3]):
        key = os.fsdecode(key)
        if scope in (b"local", b"worktree") and key.lower().startswith("filter."):
            where = _visible(os.fsdecode(origin).removeprefix("file:"))
            raise ConfigRefused(
                f"the git config of {_visible(top)} defines `{_visible(key)}` "
                f"({os.fsdecode(scope)} scope, in {where}). A filter is a program git runs when "
                "aw reads the checkout's state, and aw never runs one a checkout's own config "
                f"names. Remove that section from {where}, or define the filter in your global "
                "git config instead (a Git LFS set up with `git lfs install --local` is the "
                "common case: `git lfs install` globally and `git lfs uninstall --local` here). "
                "Nothing was recorded or launched.")


def _own_git_env(top) -> dict:
    _refuse_local_filters(top)
    return _git_env(_GIT_BASE_CONFIG)


def _refuse_populated_submodules(cwd, env: dict, ls_files=None) -> None:
    """Refuse (Refused) a checkout with a populated submodule: an index entry of mode 160000
    whose directory holds a checkout of its own (a `.git` inside). git status descends into one,
    reads its config and runs a filter that config names, which _refuse_local_filters (it reads
    this checkout's config only) cannot see; accepting its dirty or moved state unread would
    vouch for what nobody looked at. A submodule that is not initialized (an empty directory)
    is never opened and verifies. ls-files reads the index and does not descend; a listing that
    cannot be read refuses. `ls_files(top)` replaces the plain ls-files call (discover passes its
    capped runner; it raises Refused itself, an over-cap listing included)."""
    def fail(why):
        return Refused(f"cannot read the submodules of {_visible(cwd)} ({why}); nothing was "
                       "verified.")
    r = _own_git(cwd, "rev-parse", "--show-toplevel", env=env)
    if r is None or r.returncode != 0:
        raise fail("not a git checkout")
    top = os.fsdecode(r.stdout[:-1] if r.stdout.endswith(b"\n") else r.stdout)
    if ls_files is not None:
        listing = ls_files(top)
    else:
        r = _own_git(top, "ls-files", "--stage", "-z", env=env)
        if r is None or r.returncode != 0:
            raise fail("git ls-files failed")
        listing = r.stdout
    found = []
    for entry in listing.split(b"\0"):
        meta, _, rel = entry.partition(b"\t")
        if meta.startswith(b"160000 ") and os.path.lexists(
                os.path.join(os.fsencode(top), rel, b".git")):
            found.append(_visible(os.fsdecode(rel)))
    if found:
        raise Refused(f"the checkout has populated submodule(s) ({', '.join(sorted(set(found)))}): "
                      "git would open each to read its state and run what its own git config "
                      "names, and a dirty or moved submodule would pass unseen, so aw does not "
                      "verify through them. Verify this task's checkout by hand, or deinitialize "
                      "the submodules (git submodule deinit --all).")


def _own_git(cwd, *argv: str, env: dict | None = None) -> subprocess.CompletedProcess | None:
    """Run git in `cwd` under the sanitized environment (`env`, from _own_git_env, when the
    caller makes several calls on one checkout). None when git cannot run or `cwd` is no
    readable repository; a config aw refuses (a filter) raises ConfigRefused."""
    if env is None:
        try:
            env = _own_git_env(cwd)
        except ConfigRefused:
            raise
        except Refused:
            return None
    return _run_git(cwd, argv, env)


def _own_git_text(cwd, *argv: str) -> str | None:
    r = _own_git(cwd, *argv)
    if r is None or r.returncode != 0:
        return None
    try:
        return r.stdout.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None


class Checkout(NamedTuple):
    """One checkout, resolved once per command: git's toplevel, its device:inode, and the real
    path of the git directory it shares with its linked worktrees (the repository)."""
    top: str
    key: str
    common: str


def _checkout(path) -> Checkout:
    """The checkout containing `path`, from one git call: top is git's toplevel, key the device
    and inode of top (so symlinks, subdirectories and case variants of one checkout meet), common
    the real path of the common git directory, which is the repository's identity: the same from
    every linked worktree, and distinct for a submodule, a separate git directory or a bare
    repository (whose directory is not <checkout>/.git). Refuses a path of another shape: both
    must be absolute and printable. Device numbers can change when a volume is remounted."""
    def fail(why):
        return Refused(f"cannot read the worktree state of {_visible(path)} ({why}); nothing was "
                       "recorded or launched.")
    r = _own_git(Path(path), "rev-parse", "--show-toplevel", "--path-format=absolute",
                 "--git-common-dir")
    if r is None or r.returncode != 0:
        raise fail("not a git checkout")
    raw = os.fsdecode(r.stdout[:-1] if r.stdout.endswith(b"\n") else r.stdout)  # a name may end in spaces
    lines = raw.split("\n")
    if len(lines) != 2 or not all(ln and os.path.isabs(ln) and ln.isprintable() for ln in lines):
        raise fail("its path is not a single printable absolute path")
    top, common = lines
    try:
        st = os.stat(top)
    except OSError as exc:
        raise fail(exc.strerror) from None
    return Checkout(top, f"{st.st_dev}:{st.st_ino}", os.path.realpath(common))


def _owner_scope(task: str, common: str | Path | None) -> str:
    """The ownership record's name: the task in this repository (its common git directory)."""
    return f"{worktree_name(task)}@{_repo_tag(common)}"


def _main_checkout(common: str | Path | None) -> str:
    """The checkout to name in a printed command for repository `common`: the main checkout when
    the git directory is <checkout>/.git, else the directory itself."""
    c = Path(common) if common else Path(".")
    return str(c.parent if c.name == ".git" else c)


def _stamp_git(top: str, env: dict, *argv: str) -> bytes:
    def fail(why):
        return Refused(f"cannot read the worktree state of {_visible(top)} ({why}); nothing was "
                       "recorded or launched.")
    r = _own_git(top, *argv, env=env)
    if r is None:
        raise fail("git could not run")
    if r.returncode != 0:
        raise fail(f"git {argv[0]} exited {r.returncode}")
    if len(r.stdout) > FINGERPRINT_CAP:
        raise fail("too much uncommitted content to fingerprint")
    return r.stdout


def _hash_path(h, top: str, label: bytes, rel: bytes, seen: int) -> int:
    """Add a file's (or symlink's) path and bytes to a fingerprint; returns the running total
    of bytes read, refusing past FINGERPRINT_CAP."""
    h.update(b"\0" + label + b"\0" + rel + b"\0")
    p = os.path.join(os.fsencode(top), rel)
    try:
        st = os.lstat(p)
        # a type tag first: a symlink to `target` and a file holding `target` are not one state
        h.update(b"L" if stat.S_ISLNK(st.st_mode) else b"F" if stat.S_ISREG(st.st_mode) else b"O")
        if stat.S_ISLNK(st.st_mode):
            h.update(os.readlink(p))
        elif stat.S_ISREG(st.st_mode):
            seen += st.st_size
            if seen > FINGERPRINT_CAP:
                raise Refused(f"cannot read the worktree state of {_visible(top)} (too much "
                              "uncommitted content to fingerprint); nothing was recorded or "
                              "launched.")
            with open(p, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
    except OSError as exc:
        raise Refused(f"cannot read the worktree state of {_visible(top)} "
                      f"({exc.strerror}); nothing was recorded or launched.") from None
    return seen


def _worktree_stamp(top: str, exclude: str | None = None) -> dict:
    """Branch, HEAD and an uncommitted-changes fingerprint, from read-only git calls (no index
    lock). `exclude` is a path (relative to top) left out, so writing the handoff file does not
    change the state it describes. Any failure refuses (fail closed)."""
    spec = ["--", ".", *([f":(exclude,literal){exclude}"] if exclude else [])]
    env = _own_git_env(top)
    raw = _stamp_git(top, env, "branch", "--show-current").decode("utf-8", "replace").strip()
    branch = _bounded(raw)
    if raw and branch is None:  # else a long branch would read as a detached HEAD
        raise Refused(f"branch name of {_visible(top)} cannot be recorded (over 255 characters or "
                      "not printable); rename the branch. Nothing was recorded or launched.")
    head = _stamp_git(top, env, "rev-parse", "--verify", "-q", "HEAD") \
        .decode("ascii", "replace").strip()
    if not re.fullmatch(HEAD_PATTERN, head):
        raise Refused(f"cannot read the worktree state of {_visible(top)} (no commit yet); "
                      "nothing was recorded or launched.")
    status = _stamp_git(top, env, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                        "--ignore-submodules=dirty", *spec)
    # tracked files status does not show: assume-unchanged (lower-case tag) and skip-worktree
    # (S); only those on disk count, so a sparse checkout's absent files are no state
    hidden = [e[2:] for e in _stamp_git(top, env, "ls-files", "-v", "-z").split(b"\0")
              if len(e) > 2 and (e[:1] == b"S" or e[:1].islower())
              and (not exclude or e[2:] != os.fsencode(exclude))]
    root_b = os.fsencode(top)
    hidden = [rel for rel in hidden if os.path.lexists(os.path.join(root_b, rel))]
    if not status and not hidden:
        return {"branch": branch, "head": head, "dirty": False, "fingerprint": None}
    h = hashlib.sha256(status)
    h.update(b"\0diff\0")
    h.update(_stamp_git(top, env, "diff", "--binary", "--no-ext-diff", "--no-textconv",
                        "--no-color", "--ignore-submodules=dirty", "HEAD", *spec))
    h.update(b"\0index\0")  # the index on its own: staged bytes can change under a same worktree
    h.update(_stamp_git(top, env, "diff", "--cached", "--binary", "--no-ext-diff",
                        "--no-textconv", "--no-color", "--ignore-submodules=dirty", "HEAD",
                        *spec))
    seen, entries = 0, status.split(b"\0")
    i = 0
    while i < len(entries):
        e = entries[i]
        i += 1
        if len(e) < 4:
            continue
        if e[0:1] in b"RC" or e[1:2] in b"RC":
            i += 1  # the rename's original path
        if e[:2] != b"??":
            continue
        seen = _hash_path(h, top, b"untracked", e[3:], seen)
    for rel in hidden:
        seen = _hash_path(h, top, b"hidden", rel, seen)
    return {"branch": branch, "head": head, "dirty": True, "fingerprint": h.hexdigest()[:16]}


# ----- handoff matching, leases and `aw release`
GITHUB_COMMENT_RE = wfowner.GITHUB_COMMENT_RE
_SCP_ORIGIN_RE = re.compile(r"(?:[^/@:?#]+@)?(?P<host>[^/@:?#]+):(?P<path>[^:?#@]+)")


def _github_origin(top: str) -> tuple[str, str] | None:
    """(owner, repository) of `origin` when its host is github.com (or a subdomain, an SSH alias
    such as legacy.github.com) and its path is exactly owner/repo; else None. Local: reads the
    configured URL, no network."""
    url = _own_git_text(Path(top), "remote", "get-url", "origin")
    url = url or ""
    if re.match(r"[a-z][a-z0-9+.-]*://", url, re.I):
        try:
            u = urlsplit(url)
            host, path = u.hostname, u.path
            u.port  # noqa: B018 -- raises ValueError on a bad port
        except ValueError:
            return None
        if not host or u.query or u.fragment or "?" in url or "#" in url or "@" in path:
            return None
    else:
        m = _SCP_ORIGIN_RE.fullmatch(url)
        if not m:
            return None
        host, path = m.group("host"), m.group("path")
    host = host.lower()
    if host != "github.com" and not host.endswith(".github.com"):
        return None
    path = path.strip("/")
    path = path[:-4] if path.endswith(".git") else path
    parts = path.split("/")
    if len(parts) != 2 or not all(parts) or any(c.isspace() for c in path):
        return None
    return parts[0], parts[1]


def _github_handoff_refusal(task: str) -> Refused:
    return Refused("--handoff must be a HANDOFF.md path inside the worktree, or "
                   f"https://github.com/<owner>/<repo>/issues/{issue_number(task) or '<n>'}"
                   "#issuecomment-<n> for this repository's GitHub remote.")


def _check_github_handoff(ref: str, top: str, task: str) -> None:
    """The comment URL names this task's issue in the repository `origin` points at."""
    m = GITHUB_COMMENT_RE.fullmatch(ref)
    origin = _github_origin(top) if m else None
    if not m or not origin or issue_number(task) != m.group(3) or \
            [origin[0].lower(), origin[1].lower()] != [m.group(1).lower(), m.group(2).lower()]:
        raise _github_handoff_refusal(task)


GITHUB_HANDOFF_TIMEOUT = 30
GITHUB_REPLY_MAX = 1024 * 1024
GITHUB_WRITERS = ("OWNER", "MEMBER", "COLLABORATOR")
GITHUB_HANDOFF_HEADING = re.compile(r"##[ \t]+Handoff\b")


def _read_github_handoff(env: dict, ref: str, released_at: int) -> str:
    """The body of the `## Handoff` comment `ref`, read through gh from github.com. Refused
    unless it is this issue's comment, by a writer, not edited after `released_at`, and at most
    64 KiB. The only network call of the ownership code; callers make it only for --check-github."""
    m = GITHUB_COMMENT_RE.fullmatch(ref)
    if not m:
        raise Refused(f"cannot verify the handoff comment {_visible(ref)}: not a comment URL")
    owner, repo, issue, cid = m.group(1), m.group(2), m.group(3), int(m.group(4))

    def no(why: str) -> Refused:
        return Refused(f"cannot verify the handoff comment {_visible(ref)}: {why}")
    try:
        r = _gh(env, "api", "--hostname", "github.com", "-H", "Accept: application/vnd.github+json",
                f"repos/{owner}/{repo}/issues/comments/{cid}", timeout=GITHUB_HANDOFF_TIMEOUT,
                need="--check-github needs it to read the handoff comment")
    except OSError as exc:  # gh cannot be run (a shebang naming a missing interpreter, say)
        raise no(f"'gh' could not be run ({_visible(exc.strerror or 'error')})") from None
    except ValueError:  # its output is not UTF-8
        raise no("the reply from GitHub is not UTF-8 text") from None
    if r.returncode != 0:
        raise no(_visible((r.stderr or "").strip()[:200]) or "gh failed")
    if len(r.stdout) > GITHUB_REPLY_MAX:
        raise no("the reply from GitHub is too large")
    def constant(name):  # NaN and Infinity are not JSON
        raise ValueError(name)
    try:
        info = json.loads(r.stdout, parse_constant=constant)
    except (ValueError, RecursionError):  # a malformed or absurdly nested reply
        info = None
    if not isinstance(info, dict):
        raise no("the reply from GitHub is not a JSON object")
    got = info.get("id")
    for key in ("issue_url", "html_url", "body", "author_association", "updated_at"):
        if not isinstance(info.get(key), str):
            raise no(f"the reply from GitHub has no valid {key}")
    if not isinstance(got, int) or isinstance(got, bool):
        raise no("the reply from GitHub has no valid id")
    if got != cid:
        raise no("GitHub returned another comment")
    if info["issue_url"].lower() != f"https://api.github.com/repos/{owner}/{repo}/issues/{issue}".lower():
        raise no(f"it is not a comment on issue #{issue} of {owner}/{repo}")
    # a pull request's comments share the issue endpoint; only its html_url tells them apart
    if info["html_url"].lower() != \
            f"https://github.com/{owner}/{repo}/issues/{issue}#issuecomment-{cid}".lower():
        raise no(f"it is not a comment on issue #{issue} of {owner}/{repo} (a pull request "
                 "comment does not count)")
    if info["author_association"] not in GITHUB_WRITERS:
        user = info.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        login = login[:40] if isinstance(login, str) else "unknown"  # never render a non-string
        raise no(f"its author ({_visible(login)}, {_visible(info['author_association'][:40])}) "
                 "has no write access to the repository")
    try:
        edited = dt.datetime.strptime(info["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        raise no("its update time is not readable") from None
    if edited > released_at:
        raise no(f"it was edited at {_visible(info['updated_at'])}, after the release at "
                 f"{_ts(released_at)}; post a new ## Handoff comment and release again")
    body = info["body"]
    try:
        size = len(body.encode("utf-8"))
    except UnicodeEncodeError:  # a lone surrogate: not text a file could hold
        raise no("its text is not valid Unicode") from None
    if size > HANDOFF_MAX:
        raise no(f"it is over {HANDOFF_MAX // 1024} KiB")
    if not GITHUB_HANDOFF_HEADING.match(body.lstrip("\ufeff \t\r\n")):
        raise no("it does not start with a ## Handoff heading")
    return body


def _ts(t) -> str:
    try:
        return dt.datetime.fromtimestamp(int(t), dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    except (ValueError, OverflowError, OSError, TypeError):  # a stored time outside the calendar
        return "invalid time"


def _launch_path(owner_path: Path) -> Path:
    """The lock a launching process holds from writing `launch: pending` until it records the
    outcome. It is never deleted, and a dead process leaves it free."""
    return owner_path.with_suffix(".launch")


def _launch_busy(owner_path: Path) -> bool:
    """Whether a process is launching under this record right now: its launch lock is held.
    Creates nothing (a missing file is free). Where flock is missing nothing can be told, so
    nothing is held; any other failure counts as busy, which only refuses a takeover."""
    try:
        import fcntl
    except ImportError:
        return False
    try:
        fd = os.open(_launch_path(owner_path), os.O_RDONLY | _NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _doc_busy(home: Path, env: dict, doc: dict | None) -> bool:
    """Whether the record's current lease is a launch some process is still making."""
    cur = doc["current"] if doc else None
    return bool(cur and cur["status"] == "active" and cur["launch"] == "pending"
                and cur["via"] != "release" and _launch_busy(_owner_file(home, env, doc["scope"])))


def _launch_text(cur: dict, busy: bool = False) -> str:
    """What a lease says about its launch. A lease made by `release` never launched anything, so
    it has no launch to have been interrupted; a start or switch still pending was, unless the
    process that holds its launch lock is still at it."""
    if cur["via"] == "release":
        return "launch none"
    if cur["launch"] != "pending":
        return f"launch {cur['launch']}"
    return "launch pending (" + ("aw is launching it now" if busy else
                                 "launch outcome not recorded: aw stopped during the launch") + ")"


def _lease_line(cur: dict, busy: bool = False) -> str:
    """The one summary of a lease that every message, `sessions` and `status` print."""
    return _visible(
        f"{cur['status']} {cur['agent'] or 'unknown agent'} {cur['model'] or 'default'} effort "
        f"{cur['effort'] or 'default'}, lease {cur['lease'][:8]} since {_ts(cur['acquired_at'])} "
        f"(aw {cur['via']}), {_launch_text(cur, busy)}"
        f", worktree {cur['worktree'] or 'unresolved'}, session reference: not recorded")


def _busy_refusal(task: str, cur: dict) -> Refused:
    t = _visible(task)
    return Refused(f"task {t} is being launched by another aw process right now (lease "
                   f"{cur['lease'][:8]}, launch pending). Wait for it to finish, then check "
                   f"{_sh('aw', 'status', task)}. Do not release or force it while it runs. "
                   "Nothing was recorded or launched.")


def _handoff_default(task: str) -> str | None:
    return None if issue_number(task) else f"docs/agent/tasks/{task}/HANDOFF.md"


def _local_handoff(path_arg: str, top: str, task: str) -> tuple[str, str, bytes]:
    """(path relative to the real top, absolute path, bytes) of a local handoff, which must be a
    regular non-symlink file inside the worktree of at most 64 KiB."""
    bad = _github_handoff_refusal(task)
    realtop = os.path.realpath(top)
    cand = os.path.abspath(path_arg)
    real = os.path.realpath(cand)
    if not cand.isprintable() or not real.isprintable() or \
            not (real + os.sep).startswith(realtop + os.sep) or real == realtop:
        raise bad
    # The path as written must reach the worktree without a symlink below it: walk up to the
    # first ancestor that is the worktree, then lstat every component down to the file.
    chain, anc = [], cand
    while os.path.realpath(anc) != realtop:
        chain.append(anc)
        parent = os.path.dirname(anc)
        if parent == anc:
            raise bad
        anc = parent
    try:
        if any(stat.S_ISLNK(os.lstat(c).st_mode) for c in chain):
            raise bad
        # An alias of the worktree itself is fine when it lives outside it; a link inside it that
        # points back at the root (p -> .) is a symlink component too.
        if os.path.islink(anc) and (os.path.realpath(os.path.dirname(anc)) + os.sep).startswith(
                realtop + os.sep):
            raise bad
    except OSError:
        raise bad from None
    try:
        st = os.lstat(real)
        if not stat.S_ISREG(st.st_mode) or st.st_size > HANDOFF_MAX:
            raise bad
        with open(real, "rb") as fh:
            data = fh.read(HANDOFF_MAX + 1)
        data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise Refused(f"cannot read the handoff {_visible(path_arg)} (it must be a UTF-8 file of "
                      "at most 64 KiB inside the worktree)") from None
    return os.path.relpath(real, realtop), real, data


def _read_handoff_file(real: str, top: str) -> bytes | None:
    """The bytes of the recorded local handoff `real`, only if it is still, now, a regular file of
    at most 64 KiB inside the real worktree that no symlink leads to (not as the last component,
    not through a directory); else None. The open does not follow a link."""
    realtop = os.path.realpath(top)
    if os.path.realpath(real) != real or not (real + os.sep).startswith(realtop + os.sep) \
            or real == realtop:
        return None
    try:
        fd = os.open(real, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > HANDOFF_MAX:
                return None
            return fh.read(HANDOFF_MAX + 1)
    except OSError:
        return None


def _accepted_heads(top: str, sha: str | None, head: str, rel: str | None) -> list[str]:
    """HEAD, plus the commit `sha` (the one the handoff's HEAD field names) when it is an
    ancestor of HEAD and the only path changed since is the handoff file itself (a handoff
    cannot name the commit holding it). Rename detection is off: a rename into the handoff also
    deletes its source, which must show. A changed submodule commit shows too, whatever the
    config says."""
    heads = [head]
    if not rel or not sha or head.startswith(sha):
        return heads
    full = _own_git_text(Path(top), "rev-parse", "--verify", "-q", f"{sha}^{{commit}}")
    if not full or not re.fullmatch(HEAD_PATTERN, full):
        return heads
    anc = _own_git(Path(top), "merge-base", "--is-ancestor", full, head)
    diff = _own_git(Path(top), "diff", "--no-renames", "--name-only", "-z",
                    "--ignore-submodules=none", "--no-ext-diff", "--no-textconv", full, head)
    if anc is not None and anc.returncode == 0 and diff is not None and diff.returncode == 0 \
            and diff.stdout.decode("utf-8", "replace").split("\0")[:-1] == [rel]:
        heads.append(full)
    return heads


def _handoff_ref(arg: str | None, top: str, task: str, stamp_fn) -> tuple[dict | None, dict]:
    """(handoff record or None, stamp). `stamp_fn(exclude)` stamps the worktree leaving out a
    local handoff. A local handoff must name the state; a GitHub one is attested only."""
    arg = arg or None
    if arg and GITHUB_COMMENT_RE.fullmatch(arg):
        _check_github_handoff(arg, top, task)
        return ({"kind": "github", "ref": arg, "sha256": None, "checked": False,
                 "at": int(time.time())}, stamp_fn(None))
    if arg is None:
        d = _handoff_default(task)
        if d and os.path.isfile(os.path.join(top, d)):
            arg = os.path.join(top, d)
        else:
            return None, stamp_fn(None)
    elif re.match(r"[a-z][a-z0-9+.-]*://", arg):
        raise _github_handoff_refusal(task)
    rel, real, data = _local_handoff(arg, top, task)
    stamp = stamp_fn(rel)
    text = data.decode("utf-8")
    problems = wfowner.names_state(
        text, stamp["branch"], _accepted_heads(top, wfowner.head_sha(text), stamp["head"], rel),
        stamp["dirty"])
    if problems:
        raise Refused(f"{_visible(arg)} does not follow the handoff format: "
                      f"{_visible('; '.join(problems))}. "
                      'Each field is one whole line, once: "HEAD: <sha of HEAD>" or "HEAD: <sha> '
                      'dirty: <files not committed>", and "Worktree / branch: <path> / <branch>". '
                      'Update the handoff, then rerun.')
    return ({"kind": "local", "ref": real, "sha256": hashlib.sha256(data).hexdigest(),
             "checked": True, "at": int(time.time())}, stamp)


def _handoff_label(h: dict | None, read: bool = False, tried: bool = False) -> str:
    """`read`: aw read and verified the comment; `tried`: it was asked to, and could not."""
    if not h:
        return "none"
    if h["kind"] == "github" and read:
        return f"github {_visible(h['ref'])} (read on GitHub)"
    if h["kind"] == "github" and tried:
        return f"github {_visible(h['ref'])} (attested by the releasing agent)"
    if h["kind"] == "github":
        return f"github {_visible(h['ref'])} (attested by the releasing agent, comment not read)"
    return f"local {_visible(h['ref'])} (sha256 {h['sha256'][:12]})"


def _resolve_target(args, env: dict) -> Path:
    """The directory a release or status is about: --worktree's, else the current directory.
    A name:/id: selector Orca cannot resolve is refused."""
    if getattr(args, "worktree", None):
        _check_selector(args.worktree)
        target = _selector_repo(args.worktree, env, strict=True)
        if target is None:
            raise Refused(f"cannot resolve the worktree {_visible(args.worktree)} to a git "
                          "checkout; use path:<dir>")
        return target
    return Path.cwd()


def _check_selector(sel: str) -> None:
    if not sel.isprintable() or len(sel) > 1024:
        raise Refused("--worktree must be printable text of at most 1024 characters")


def _lease_id() -> str:
    return os.urandom(8).hex()


def cmd_release(args, env: dict, home: Path) -> int:
    task = issue_number(args.task_id) or args.task_id
    if not issue_number(args.task_id):
        check_task_id(args.task_id)
    ck = _checkout(_resolve_target(args, env))
    top, key, repo = ck.top, ck.key, ck.common
    scope = _owner_scope(task, repo)
    path = _owner_file(home, env, scope)
    if args.unbound:
        if args.handoff:
            raise Refused("--unbound releases a start that made no worktree: there is no "
                          "handoff to record")
        return _release_unbound(args, env, home, task, ck, path)
    if args.force:
        raise Refused("--force is only for --unbound")

    def build(doc):
        """(new record, handoff, stamp, note) for the record as read, or Refused."""
        cur = doc["current"] if doc else None
        if cur and cur["key"] and cur["key"] != key:
            raise Refused(f"task {_visible(task)}'s lease is for worktree "
                          f"{_visible(cur['worktree'])}, not {_visible(top)}; pass "
                          f"{_sh('--worktree', 'path:' + cur['worktree'])}.")
        if cur and cur["status"] == "active" and cur["launch"] == "pending" \
                and _launch_busy(path):
            raise _busy_refusal(task, cur)
        sel = getattr(args, "worktree", None)
        if cur and not cur["key"] and sel is not None and not (
                sel.startswith("path:") and sel[5:]):
            why = (f"Orca resolves {_visible(sel)} by a lookup that may give a worktree created "
                   "after the start. " if sel and not sel.startswith("path:") else
                   f"{_visible(sel) or 'An empty --worktree'} names no directory (leave "
                   "--worktree out to use the current directory). ")
            raise Refused(
                f"task {_visible(task)}'s lease names no worktree yet, so aw binds it only to a "
                f"worktree identified exactly: the current directory or path:<dir>. {why}"
                "Run "
                + _sh('aw', 'release', task, '--worktree', 'path:<the worktree the start made>',
                      '--handoff', args.handoff or '<URL or path>', '--apply')
                + ", or the same command without --worktree inside that worktree. If the start "
                "made no worktree, run "
                + _sh('aw', 'release', task, '--unbound', '--worktree',
                      'path:' + _main_checkout(repo), '--apply') + ". Nothing was recorded.")
        took = cur["took_over"] if cur else None  # fixed at acquire; survives every release
        want = args.handoff
        reuse = bool(not want and cur and cur["status"] == "active" and cur["handoff"]
                     and cur["launch"] != "started")
        if reuse:  # the takeover never started: the handoff it took over from still stands
            want = cur["handoff"]["ref"]
        handoff, stamp = _handoff_ref(want, top, task, lambda ex: _worktree_stamp(top, ex))
        if handoff and took and cur["launch"] == "started" \
                and wfowner.handoff_identity(handoff) == took:
            raise Refused(f"{_visible(handoff['ref'])} is the handoff this lease took over from; "
                          "write a new one.")
        _cross_task(home, env, key, path, repo, top, unbound=False)  # as switch would
        now = int(time.time())
        if doc is None:  # no record at all: a legacy task enters the flow released
            new = wfowner.lease(_lease_id(), "release", "legacy", None, None, None,
                        f"path:{top}", top, key, stamp["branch"], stamp["head"], now)
            doc = wfowner.acquire(None, new, task, scope, repo)
            cur = doc["current"]
        elif not cur["key"]:
            if cur["via"] == "start" and cur["existing"] is not None and key in cur["existing"]:
                found = _repo_worktrees(repo)  # an old checkout cannot be the one the start made
                made = [p for p, k in found or () if k not in cur["existing"]]
                if made or found is None:
                    raise Refused(
                        f"worktree {_visible(top)} existed before task {_visible(task)}'s start "
                        "began, so it is not the one that start made"
                        + (f"; worktrees created since: {', '.join(_visible(p) for p in made[:3])}. "
                           "Release from the one it made." if made else
                           " (and git cannot list every worktree now). ")
                        + "If it made none, run "
                        + _sh('aw', 'release', task, '--unbound', '--worktree',
                              'path:' + _main_checkout(repo), '--apply') + ".")
            doc = wfowner.bind(doc, cur["lease"], top, key, stamp["branch"])
        return wfowner.release(doc, doc["current"]["lease"], stamp, handoff, now), handoff, stamp

    doc = _read_task_owner(path, task, repo)
    new, handoff, stamp = build(doc)
    changed = doc is None or _release_changed(doc, new)
    if changed and handoff:  # before the owner lock; the lock's re-check catches any change
        _lease = doc["current"] if doc else None
        _run_policy("pre-handoff",
                    {"task": task, "agent": _lease["agent"] if _lease else None,
                     "model": _lease["model"] if _lease else None,
                     "effort": _lease["effort"] if _lease else None,
                     "role": _lease["role"] if _lease else "release",
                     "worktree": f"path:{top}", "repo": str(_main_checkout(repo)),
                     "handoff": {"kind": handoff["kind"], "ref": handoff["ref"]},
                     "head": stamp["head"]},
                    home, env, not args.apply, top,
                    out=sys.stderr if args.json else None)  # stdout stays pure JSON
    if args.apply and changed:
        with _owner_lock(home, env):
            again = _read_task_owner(path, task, repo)
            if _owner_sig(again) != _owner_sig(doc):
                raise Refused(f"task {_visible(task)}'s ownership changed while this command "
                              f"ran (now: {_lease_line(again['current']) if again else 'none'}); "
                              "nothing was recorded. Rerun it.")
            if _doc_busy(home, env, again):  # the launcher may still spawn: leave its lease be
                raise _busy_refusal(task, again["current"])
            _cross_task(home, env, key, path, repo, top, unbound=False)
            _write_owner(path, new)
    cur = new["current"]
    out = {"version": 1, "task": task, "lease": cur["lease"], "worktree": top,
           "applied": bool(args.apply and changed), "changed": changed,
           "stamp": stamp, "handoff": ({k: handoff[k] for k in ("kind", "ref", "checked")}
                                       if handoff else None)}
    if args.json:
        print(json.dumps(out, ensure_ascii=True, sort_keys=True))
    else:
        verb = ("released" if args.apply else "would release") if changed else "already released"
        print(f"{verb}: task {_visible(task)}, lease {cur['lease'][:8]}")
        print(f"worktree: {_visible(top)} (branch {_visible(stamp['branch'] or 'detached')}, HEAD "
              f"{stamp['head'][:9]}, "
              + (f"uncommitted changes, fingerprint {stamp['fingerprint']}"
                 if stamp["dirty"] else "clean") + ")")
        print(f"handoff: {_handoff_label(handoff)}")
        if not handoff:
            print("warning: no handoff recorded; aw switch will refuse until the task is "
                  "released again with --handoff <comment URL or HANDOFF.md path>.")
        if changed and not args.apply:
            print("Dry run: nothing written; add --apply to release.")
    return CHANGES if (changed and not args.apply) else OK


def _release_unbound(args, env: dict, home: Path, task: str, ck, path: Path) -> int:
    """Release a `start` lease that never learned its worktree, when the start made none (a
    failed start). It must not release a writer that may be running in a worktree the start made,
    so it refuses while the launch lock is held, and when worktrees exist that were not there
    when the start began (those are named: release from the one the task made). Where aw cannot
    tell (the worktrees that existed were not recorded, or git cannot list every one of them: a
    prunable or unreadable entry), or a person
    knows better, `--force` asks them to type the task ID, as aw switch --force does."""
    repo, t = ck.common, _visible(task)
    main = _main_checkout(repo)

    def plan(doc):
        """("none" | "already" | "release", why a person must confirm or None)"""
        cur = doc["current"] if doc else None
        if cur is None:
            raise Refused(f"task {t} has no lease in this repository, so there is nothing to "
                          "release.")
        if cur["status"] == "released" and cur["worktree"] is None:
            return "already", None
        if cur["via"] != "start" or cur["key"] is not None or cur["status"] != "active":
            where = (f" It is for worktree {_visible(cur['worktree'])}: release it from there "
                     f"({_sh('aw', 'release', task, '--worktree', 'path:' + cur['worktree'], '--handoff', '<URL or path>', '--apply')})."
                     if cur["worktree"] else "")
            raise Refused(f"task {t}'s lease is not a start lease without a worktree "
                          f"({_lease_line(cur)}).{where}")
        if _doc_busy(home, env, doc):
            raise _busy_refusal(task, cur)
        found = _repo_worktrees(repo)
        if cur["existing"] is None or found is None:
            return "release", ("aw cannot tell whether this start made a worktree (the "
                               "worktrees that existed when it began were not recorded, or git "
                               "cannot list every one of them now)")
        known = set(cur["existing"])
        new = [p for p, k in found if k not in known]
        if new:
            cmds = "; ".join(
                _sh('aw', 'release', task, '--worktree', 'path:' + p, '--handoff', '<URL or path>',
                    '--apply') for p in new[:3]) + ("; ..." if len(new) > 3 else "")
            return "release", (f"worktrees were created since task {t}'s start began, so it may "
                               f"have made one and an agent may be writing in it: "
                               f"{', '.join(_visible(p) for p in new[:3])}"
                               f"{', ...' if len(new) > 3 else ''}. Release from the one it made "
                               f"({cmds})")
        return "release", None

    def must_confirm(why):
        if why and not args.force:
            raise Refused(f"{why}. If you know task {t} made none, a person can run "
                          f"{_sh('aw', 'release', task, '--unbound', '--force', '--worktree', 'path:' + main, '--apply')} "
                          "at a terminal and confirm. Nothing was recorded.")

    doc = _read_task_owner(path, task, repo)
    action, why = plan(doc)
    changed = action == "release"
    if changed:
        must_confirm(why)
        if args.apply and why:
            _confirm_force(types.SimpleNamespace(task=task), doc["current"],
                           "Releasing it without a worktree lets another task use any worktree "
                           "it may have made. Only do this if you know it made none.")
    if args.apply and changed:
        with _owner_lock(home, env):
            again = _read_task_owner(path, task, repo)
            if _owner_sig(again) != _owner_sig(doc):
                raise Refused(f"task {t}'s ownership changed while this command ran (now: "
                              f"{_lease_line(again['current']) if again else 'none'}); nothing "
                              "was recorded. Rerun it.")
            again_action, again_why = plan(again)
            if again_why and not why:  # the worktrees changed since the person was asked
                raise Refused(f"{again_why}; nothing was recorded. Rerun it.")
            _write_owner(path, wfowner.release_unbound(again, again["current"]["lease"],
                                                       int(time.time())))
            doc = _read_task_owner(path, task, repo)
    cur = doc["current"]
    out = {"version": 1, "task": task, "lease": cur["lease"], "worktree": None,
           "applied": bool(args.apply and changed), "changed": changed, "stamp": None,
           "handoff": None}
    if args.json:
        print(json.dumps(out, ensure_ascii=True, sort_keys=True))
    else:
        verb = ("released" if args.apply else "would release") if changed else "already released"
        print(f"{verb}: task {t}, lease {cur['lease'][:8]}")
        print("worktree: none (the start made no worktree)")
        if changed and not args.apply:
            print("Dry run: nothing written; add --apply to release.")
    return CHANGES if (changed and not args.apply) else OK


def _owner_sig(doc: dict | None):
    """The whole record, so any change between a read and a locked write (a re-release, a new
    handoff, a rebound checkout) is seen, not only a new lease or status."""
    return json.dumps(doc, sort_keys=True) if doc else None


def _release_changed(old: dict, new: dict) -> bool:
    """Whether releasing again records anything new: the handoff's `at` is only the clock."""
    a, b = old["current"], new["current"]
    if any(a[k] != b[k] for k in ("status", "stamp", "worktree", "key", "branch")):
        return True
    ha, hb = a["handoff"], b["handoff"]
    return (ha and {k: v for k, v in ha.items() if k != "at"}) != (
        hb and {k: v for k, v in hb.items() if k != "at"})


# ----- fencing the launchers: one active writer per task and per worktree
def _sh(*parts: str) -> str:
    """A command line to paste: every argument quoted for a shell, then made printable."""
    return _visible(" ".join(shlex.quote(p) for p in parts))


def _target_arg(path: str | None, selector: str | None = None) -> str:
    """The --worktree value for a printed command: the checkout's path, else the selector exactly
    as it was given (never `path:` in front of a name: or id: selector)."""
    return f"path:{path}" if path else (selector or "path:<its path>")


def _owner_refusal_active(task: str, cur: dict, sel: str, busy: bool = False,
                          repo=None) -> Refused:
    if busy:  # its launcher is still running: nothing to recover yet
        return _busy_refusal(task, cur)
    wt = cur["worktree"]
    if wt is None and cur["via"] == "start":  # a start whose worktree no release has named yet
        unbound = _sh("aw", "release", task, "--unbound", "--worktree",
                      "path:" + _main_checkout(repo), "--apply")
        return Refused(
            f"task {_visible(task)} already has an active writer: {_lease_line(cur)}. It started "
            "a worktree that no release has named: if it is still working, let it finish; it "
            f"releases from that worktree ({_sh('aw', 'release', task, '--handoff', '<URL or path>', '--apply')}"
            ", run there). If it stopped without releasing, run that in the worktree it made; if "
            f"the start made none, run {unbound} (it refuses while the launch runs). A person who "
            "knows its process is gone can "
            "rerun with --force at a terminal. Agents: do not release or force another agent's "
            "lease; report this message.")
    check = _sh("git", "-C", wt, "status") if wt else "git status in its worktree"
    own = _sh("aw", "release", task, "--handoff", "<URL or path>", "--apply")
    rel = _sh("aw", "release", task, "--worktree", _target_arg(wt, sel), "--handoff",
              "<URL or path>", "--apply")
    return Refused(
        f"task {_visible(task)} already has an active writer: {_lease_line(cur)}. If it is "
        f"still working, let it finish: it writes its handoff and runs {own}. If it stopped "
        f"without releasing: check {check}, write or check the handoff, then run {rel} "
        "yourself. "
        "A person who knows its process is gone can rerun with --force at a terminal. Agents: "
        "do not release or force another agent's lease; report this message.")


def _cross_task(home: Path, env: dict, key: str | None, own: Path | None,
                repo: Path | None = None, top: str | None = None,
                unbound: bool = True, unresolved: bool = False) -> None:
    """R2: another task's active lease on the same checkout, and an unbound `start` lease of
    this repository that may be creating it (the checkout did not exist when that start began).
    An unreadable record, or a listing that fails, refuses when the record is this repository's
    (the file name carries the repository tag), because ownership cannot be verified."""
    if not key and not unresolved:
        return
    d = _owners_dir(home, env)
    try:
        names = sorted(os.listdir(d))
    except FileNotFoundError:
        return
    except OSError as exc:
        raise Refused(f"cannot list the ownership records in {_visible(d)} "
                      f"({exc.strerror or 'error'}), so aw cannot tell who is writing; "
                      "nothing was launched.") from None
    tag = _repo_tag(repo)
    repo_s = str(repo) if repo else None
    main = _main_checkout(repo)
    for name in names:
        p = d / name
        if p == own or not name.endswith(".json"):
            continue
        try:
            doc = _read_owner(p)
        except Refused as exc:
            if unresolved or name[:-5].rsplit("@", 1)[-1] == tag:
                raise Refused(f"{exc} It {'may be' if unresolved else 'is'} this repository's, so aw cannot rule out a writer "
                              "in this worktree; nothing was launched.") from None
            continue
        cur = doc["current"] if doc else None
        if not cur or cur["status"] != "active":
            continue
        line = _lease_line(cur, _doc_busy(home, env, doc))
        if unresolved:
            raise Refused(f"the worktree cannot be resolved to a git checkout, and task "
                          f"{_visible(doc['task'])} has an active writer ({line}), "
                          "so aw cannot rule out a second writer in it. Use path:<dir> of an "
                          "existing checkout, or release that task first.")
        if cur["key"] == key:
            raise Refused(f"worktree {_visible(cur['worktree'])} is held by task "
                          f"{_visible(doc['task'])} ({line}); one writer per "
                          f"worktree. Use this task's own worktree, or release task "
                          f"{_visible(doc['task'])} first.")
        if unbound and cur["key"] is None and doc["repo"] == repo_s and (
                cur["existing"] is None or key not in cur["existing"]):
            t = _visible(doc["task"])
            if cur["existing"] is None:  # the listing at the start was incomplete: not "new"
                why = ("has no worktree yet, and aw could not list the worktrees when the start "
                       "began, so it cannot tell whether this one existed then (a stale entry "
                       "git lists as prunable does this: run `git worktree prune` before a "
                       "future start)")
            else:
                why = "has no worktree yet and this one did not exist when it began"
            raise Refused(
                f"this worktree may be the one task {t} is creating: its aw start lease "
                f"({line}) {why}. Wait for that launch to finish and rerun. Once it has, task "
                f"{t}'s agent releases the lease from the worktree it made "
                f"(run {_sh('aw', 'release', doc['task'], '--apply')} there). "
                f"If this is not task {t}'s worktree, and it made one, release from that one; "
                f"if task {t} made none, a start that failed, run "
                f"{_sh('aw', 'release', doc['task'], '--unbound', '--worktree', 'path:' + main, '--apply')}"
                " (it refuses while the launch runs and names any worktree it may have made).")


FORCE_HELP = ("replace another writer's active lease; a person must confirm at a terminal "
              "(refused for agents)")


def _open_tty() -> int:
    """The controlling terminal of this process, opened for reading and writing. Agent shells
    have none, so this raises OSError for them. Tests patch it."""
    return os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)


def _confirm_force(fence, cur: dict, warning: str | None = None) -> None:
    """--force is a person's decision: it needs stdin on a terminal AND a controlling terminal
    to ask on, then the task ID typed back. Anything else is a refusal."""
    no_person = Refused("--force needs a person at a terminal (no /dev/tty here). Agents must "
                        "not force a takeover: report the refusal instead.")
    try:
        interactive = sys.stdin.isatty()
    except (AttributeError, ValueError):
        interactive = False
    if not interactive:
        raise no_person
    try:
        fd = _open_tty()
    except OSError:
        raise no_person from None
    task = _visible(fence.task)
    # separate read and write streams: a terminal is not seekable, so "r+" would be refused
    with os.fdopen(os.dup(fd), "w") as out, os.fdopen(fd, "r") as inp:
        out.write(f"\nTask {task} has an active writer: {_lease_line(cur)}\n"
                  + (warning or "Forcing replaces its lease without a handoff. Only do this if "
                               "you know that process is gone.")
                  + f"\nType the task ID ({task}) to continue: ")
        out.flush()
        answer = inp.readline(256).strip()
    if answer != fence.task:
        raise Refused("confirmation did not match; nothing was launched.")


def _no_handoff(task: str) -> Refused:
    t = _visible(task)
    d = _handoff_default(task)
    ref = f"<comment URL or {d}>" if d else "<comment URL>"
    return Refused(f"no verified handoff for task {t}. Write the handoff (task-handoff "
                   f"skill), then run {_sh('aw', 'release', task, '--handoff', ref, '--apply')} "
                   "in its worktree, and rerun this command.")


def _takeover_verdict(home: Path, env: dict, task: str, ck, doc: dict | None, own: Path,
                      repo: str | None, read_github: bool = False) -> tuple:
    """(verdict, reason, handoff, stamp, label): would a switch into `ck` for `task` take over
    `doc`'s lease? `aw switch` decides by this call and `aw status` shows it, with the same
    arguments, so they cannot disagree. `read_github` (--check-github) reads a GitHub handoff
    through gh and checks it like a HANDOFF.md, against the exact HEAD; any failure is "no". The verdict is "yes", "no" (a refusal: `reason` is its
    message) or "active" (the lease has no release: a writer, `--force` or a refusal follows).
    A Refused from reading the identity or the git state propagates: the answer is unknown."""
    top = ck.top
    try:
        _cross_task(home, env, ck.key, own, repo, top)
    except Refused as exc:
        return "no", str(exc), None, None, ""
    cur = doc["current"] if doc else None
    if cur and cur["status"] == "active":
        return "active", "the lease is still active, nothing was released", None, None, ""
    if cur is None:
        if issue_number(task):
            return "no", str(_no_handoff(task)), None, None, ""
        try:
            handoff, stamp = _handoff_ref(None, top, task, lambda ex: _worktree_stamp(top, ex))
        except Refused as exc:
            return "no", str(exc), None, None, ""
        if not handoff:
            return "no", str(_no_handoff(task)), None, None, ""
        return "yes", None, handoff, stamp, "verified by content, no release record"
    if cur["key"] and cur["key"] != ck.key:
        return "no", (f"task {_visible(task)}'s lease is for worktree {_visible(cur['worktree'])}, "
                      f"not {_visible(top)}; pass "
                      f"{_sh('--worktree', 'path:' + cur['worktree'])}."), None, None, ""
    handoff = cur["handoff"]
    if not handoff:
        return "no", str(_no_handoff(task)), None, None, ""
    ex = None
    if handoff["kind"] == "local":
        rp = os.path.realpath(top)
        ex = os.path.relpath(handoff["ref"], rp) if handoff["ref"].startswith(rp + os.sep) else None
    stamp = _worktree_stamp(top, ex)
    why = wfowner.stamp_diff(cur["stamp"], stamp)
    if why:
        return "no", (f"the worktree changed since task {_visible(task)} was released at "
                      f"{_ts(cur['released_at'])}: {why}. Someone may still be writing. If the "
                      "change is intended, release again so the handoff describes it."), \
            None, None, ""
    if handoff["kind"] == "local":
        data = _read_handoff_file(handoff["ref"], top)
        if data is None or hashlib.sha256(data).hexdigest() != handoff["sha256"]:
            return "no", (f"the handoff {_visible(handoff['ref'])} changed, is missing or is no "
                          "longer a regular file inside the worktree (no symlink) since task "
                          f"{_visible(task)} was released; release again."), None, None, ""
        return "yes", None, handoff, stamp, "verified"
    try:
        _check_github_handoff(handoff["ref"], top, task)
        if not read_github:
            return "yes", None, handoff, stamp, "attested, content not checked"
        body = _read_github_handoff(env, handoff["ref"], cur["released_at"])
    except Refused as exc:
        return "no", str(exc), None, None, ""
    problems = wfowner.names_state(body, stamp["branch"], [stamp["head"]], stamp["dirty"])
    if problems:
        return "no", (f"the handoff comment {_visible(handoff['ref'])} does not follow the handoff "
                      f"format for this worktree: {_visible('; '.join(problems))}. Post a new ## Handoff "
                      "comment with one HEAD line and one Worktree / branch line, then run "
                      f"{_sh('aw', 'release', task, '--handoff', '<its URL>', '--apply')}."), \
            None, None, ""
    return "yes", None, handoff, stamp, "verified by reading the comment on GitHub"


def _repo_worktrees(repo) -> list | None:
    """[(path, device:inode)] of the worktrees of `repo`, or None when the listing is not
    complete: git cannot list them, or an entry is prunable (its directory is gone, or moved
    without git being told, so the checkout may live elsewhere under no name git knows), or its
    directory cannot be examined. An incomplete listing cannot show that no checkout was made,
    so every caller treats None as unknown."""
    r = _own_git(Path(repo), "worktree", "list", "--porcelain", "-z") if repo else None
    if r is None or r.returncode != 0:
        return None
    found = []
    for field in r.stdout.split(b"\0"):
        if field.startswith(b"prunable"):
            return None
        if not field.startswith(b"worktree "):
            continue
        try:
            st = os.stat(field[9:])
        except OSError:
            return None
        found.append((os.fsdecode(field[9:]), f"{st.st_dev}:{st.st_ino}"))
    return found


_NOSIG = object()  # no fallback was decided


class _Fence:
    """Ownership of one launch: check (read-only), reserve (locked compare-and-swap, right
    before orca runs), after (record the outcome). A dry run only checks."""

    def __init__(self, env, home, task, scope, repo, via, role, agent, model, effort,
                 selector, branch=None, force=None, ck=None, check_github=False,
                 fallback_sig=_NOSIG):
        self.fallback_sig = fallback_sig  # the record a provider fallback was decided on
        self.env, self.home, self.task, self.scope = env, home, task, scope
        self.check_github = check_github  # read a GitHub handoff comment (switch --check-github)
        self.repo, self.via, self.role = repo, via, role
        self.agent, self.model, self.effort = agent, model, effort
        self.selector, self.branch, self.force = selector, branch, force
        self.path = _owner_file(home, env, scope)
        self.top = self.key = self.snap = self.prev = self.inherited = self.base = None
        self.stamp = None
        self.ck = ck  # the checkout the command pinned (None: `start`, whose worktree is not made)
        self.existing = None
        self.verified = False
        self.note = ""
        self.lease_id = _lease_id()
        self.forcing = False
        self.launch_fd = None  # the launch lock, held from the pending lease to the outcome

    # -- read-only check
    def check(self, dry_run: bool) -> None:
        if not self.selector.isprintable() or len(self.selector) > 1024:
            raise Refused("the worktree selector must be printable text of at most 1024 "
                          "characters")
        doc = _read_task_owner(self.path, self.task, self.repo)
        self.snap = _owner_sig(doc)
        if self.fallback_sig is not _NOSIG and self.snap != self.fallback_sig:
            raise Refused(f"the ownership record of task {_visible(self.task)} changed after the "
                          "provider fallback was decided (a release or a new lease); nothing was "
                          "recorded or launched. Run the command again.")
        if self.ck is not None:  # pinned by the caller: never resolved again here
            self.top, self.key = self.ck.top, self.ck.key
        elif self.via == "switch" and (not dry_run or self.check_github):
            # a dry run with --check-github must not report success for a handoff it did not check
            raise Refused(f"cannot resolve the worktree {_visible(self.selector)} to a git "
                          "checkout, so ownership cannot be fenced; nothing was recorded or "
                          "launched. Check the selector or use path:<dir>.")
        cur = doc["current"] if doc else None
        verdict, label, handoff, stamp = "start", "", None, None
        if self.via == "switch" and self.top is not None:
            verdict, why, handoff, stamp, label = self._verdict(doc)
            if verdict == "no":
                raise Refused(why)
        else:
            _cross_task(self.home, self.env, self.key, self.path, self.repo, self.top)
            if cur and cur["status"] == "active":
                verdict = "active"
        if verdict == "active":
            busy = cur["launch"] == "pending" and _launch_busy(self.path)
            if busy or not self.force:
                raise _owner_refusal_active(self.task, cur, self.selector, busy, self.repo)
            self.forcing = True
            if not dry_run:  # a dry run asks nobody and writes nothing
                self.force(self, cur)  # a person's confirmation, or Refused
        if self.forcing:
            print("ownership: --force " + ("would replace" if dry_run else "confirmed; replaces")
                  + " the active lease (a person confirms at a terminal)")
            print("handoff: none checked (forced)")
            return
        if self.via == "start":
            print("ownership: new lease for task " + _visible(self.task) + " (the writer runs "
                  "aw release before the next aw switch)")
            return
        if self.top is None:
            print("ownership: not checked (worktree not resolved in a dry run)")
            return
        self.inherited, self.stamp = handoff, stamp
        self.branch, self.base = stamp["branch"], stamp["head"]
        self._state = ("clean" if not stamp["dirty"]
                       else f"uncommitted changes, fingerprint {stamp['fingerprint']}")
        self.verified = True
        print(f"ownership: {_lease_line(cur) if cur else 'no record'} -> new lease")
        github = handoff["kind"] == "github"
        read = self.check_github and github
        print(f"handoff: {_handoff_label(handoff, read)} ({label})")
        where = (f"branch {self.branch or 'detached'} at HEAD {self.base[:9]} ({self._state}"
                 + ("" if github else ", leaving out the handoff file") + ")")
        if github and not read:
            self.note = (f"\naw did not read the handoff {handoff['ref']}: the releasing agent "
                         "attested it. aw checked only that the worktree is as it was released "
                         f"({where}). Read the handoff, compare it with the worktree in Taking "
                         "over step 2, then continue from its Pending actions.")
        else:
            self.note = (f"\naw {'read' if github else 'checked'} the handoff " + handoff["ref"]
                         + (" on GitHub" if github else "") + f": it matches {where}. "
                         "Taking over step 2 is covered, but still read the handoff, HEAD and status "
                         "as below before confirming; then continue from its "
                         "Pending actions, and don't redo work or checks it reports as done."
                         + (f" Take over from exactly that comment ({handoff['ref']}), not from a "
                            "later ## Handoff comment: aw checked only that one, whatever 'latest "
                            "handoff' says above." if github else ""))

    def _verdict(self, doc, read=True):
        # `read` False: the check under the owner lock, which makes no network call
        return _takeover_verdict(self.home, self.env, self.task, self.ck, doc, self.path,
                                 self.repo, self.check_github and read)

    # -- the locked step, right before orca runs
    def wrap(self, budget_reserve):
        """The reserve order: the budget first (it may block for a long time and has written
        nothing of ours), then the launch lock, then the owner lock for the last checks and the
        pending lease. The launch lock stays held until `after` records the outcome, so no
        command takes over a lease whose launcher can still spawn."""
        def reserve():
            undo_budget = budget_reserve() if budget_reserve else None
            try:
                self._take_launch_lock()
                try:
                    self._reserve_owner()
                except BaseException:
                    self._close_launch()
                    raise
            except BaseException:
                if undo_budget:
                    undo_budget()  # outside both locks
                raise

            def undo():
                try:
                    self._rollback()
                finally:
                    self._close_launch()
                    if undo_budget:
                        undo_budget()
            return undo
        return reserve

    def _take_launch_lock(self) -> None:
        try:
            import fcntl
        except ImportError:  # no flock here: a pending lease cannot be told from a live launch
            return
        _ensure_owners_dir(self.path.parent)
        try:
            fd = os.open(_launch_path(self.path),
                         os.O_RDWR | os.O_CREAT | _NOFOLLOW | os.O_NONBLOCK, 0o600)
        except OSError as exc:
            raise Refused(f"cannot open the launch lock {_visible(_launch_path(self.path))} "
                          f"({exc.strerror or 'error'}); nothing was recorded or launched.") \
                from None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Refused(f"{_visible(_launch_path(self.path))} is not a regular file; "
                              "nothing was recorded or launched.")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                doc = _read_task_owner(self.path, self.task, self.repo)
                cur = doc["current"] if doc else None
                if cur and cur["status"] == "active":
                    raise _busy_refusal(self.task, cur) from None
                raise Refused(f"task {_visible(self.task)} is being launched by another aw "
                              "process right now. Wait for it to finish, then check "
                              f"{_sh('aw', 'status', self.task)}. Nothing was recorded or "
                              "launched.") from None
            except OSError as exc:
                raise Refused(f"cannot lock {_visible(_launch_path(self.path))} "
                              f"({exc.strerror or 'error'}); nothing was recorded or launched.") \
                    from None
        except BaseException:
            os.close(fd)
            raise
        self.launch_fd = fd

    def _close_launch(self) -> None:
        fd, self.launch_fd = self.launch_fd, None
        if fd is not None:
            os.close(fd)

    def _reserve_owner(self) -> None:
        with _owner_lock(self.home, self.env):
            doc = _read_task_owner(self.path, self.task, self.repo)
            if _owner_sig(doc) != self.snap:
                raise Refused(f"task {_visible(self.task)}'s ownership changed while this "
                              f"command ran (now: "
                              f"{_lease_line(doc['current']) if doc else 'none'}); nothing "
                              "was launched. Rerun it.")
            if self.ck is not None and _checkout(self.top) != self.ck:
                raise Refused(f"the worktree {_visible(self.top)} changed while this command "
                              "ran (it no longer names the checkout that was checked); "
                              "nothing was launched. Rerun it.")
            if self.verified:  # the checkout and the handoff may have changed since check
                verdict, why, again, stamp, _label = self._verdict(doc, read=False)
                if verdict != "yes":
                    raise Refused(why)
                if {k: v for k, v in again.items() if k != "at"} != {
                        k: v for k, v in self.inherited.items() if k != "at"} \
                        or stamp != self.stamp:
                    raise Refused(f"the handoff or the worktree of task "
                                  f"{_visible(self.task)} changed while this command ran; "
                                  "nothing was launched. Rerun it.")
            else:
                _cross_task(self.home, self.env, self.key, self.path, self.repo, self.top)
            if self.via == "start":
                self.existing = self._existing_worktrees()
            new = wfowner.lease(self.lease_id, self.via, self.role, self.agent, self.model,
                                self.effort, self.selector, self.top, self.key, self.branch,
                                self.base, int(time.time()), self.inherited, self.existing,
                                wfowner.handoff_identity(self.inherited)
                                if self.inherited and self.via == "switch" else None)
            self.prev = doc
            if self.forcing:
                _write_owner(self.path, wfowner.force(doc, new))
            else:
                _write_owner(self.path, wfowner.acquire(doc, new, self.task, self.scope,
                                                        self.repo))

    def _existing_worktrees(self) -> list | None:
        """The worktrees of the repository that exist now (device:inode), or None when they
        cannot be listed or there are more than EXISTING_MAX: then no new worktree is
        recognised as old, which fails closed."""
        found = _repo_worktrees(self.repo)
        if found is None:
            return None
        keys = sorted({key for _path, key in found})
        return keys if len(keys) <= EXISTING_MAX else None

    def _rollback(self) -> None:
        with _owner_lock(self.home, self.env):
            doc = _read_owner(self.path)
            if doc and doc["current"]["lease"] == self.lease_id:
                prev = wfowner.rollback(doc, self.lease_id, self.prev)
                if prev is None:
                    _unlink_owner(self.path)
                else:
                    _write_owner(self.path, prev)

    # -- after orca returned
    def after(self, rc: int) -> None:
        try:
            self._after(rc)
        except (Refused, wfowner.Conflict, OSError) as exc:
            print(f"ownership: could not record the launch outcome ({_visible(exc)})")
        finally:
            self._close_launch()

    def _after(self, rc: int) -> None:
        with _owner_lock(self.home, self.env):
            doc = _read_owner(self.path)
            if not doc or doc["current"]["lease"] != self.lease_id:
                print("ownership: the lease changed during the launch; not updated")
                return
            _write_owner(self.path, wfowner.mark(doc, self.lease_id,
                                                 "started" if rc == 0 else "unknown"))
        # A `start` makes its worktree through Orca, which names it by a lookup aw cannot
        # confirm: aw never guesses which one it is. The lease stays provisional (no worktree)
        # until a release names it, from that worktree or with --unbound when none was made.
        start = self.top is None
        main = _main_checkout(self.repo)
        unbound = _sh("aw", "release", self.task, "--unbound", "--worktree", "path:" + main,
                      "--apply")
        if rc != 0:
            listing = _sh("orca", "agent", "list", "--worktree", self.selector)
            head = (f"ownership kept: orca exited with status {rc} after the launch began, so an "
                    f"agent may be running. If none started ({listing}), ")
            if self.forcing:  # a forced lease has no handoff: releasing it leaves nothing to switch from
                print(head + f"rerun the same aw {self.via} command with --force (a person confirms "
                      "again). Do not release it first: a forced lease has no handoff, and aw "
                      "switch would refuse until one is written.")
            elif start:
                print(head + f"run {unbound} (it refuses and names the worktree if the start "
                      "made one: release from that worktree instead) and then rerun the "
                      "command that failed.")
            else:
                again = _sh("aw", "release", self.task, "--worktree", "path:" + self.top,
                            *(("--handoff", self.inherited["ref"]) if self.inherited else ()),
                            "--apply")
                print(head + f"run {again} and then rerun the command that failed.")
        elif start:
            print(f"ownership: task {_visible(self.task)}'s lease stays provisional: aw does not "
                  "guess which worktree the start made. The agent releases it from that worktree "
                  "(aw release); until then no other task can be switched into a worktree "
                  "created since this start began. See "
                  f"{_sh('aw', 'status', self.task, '--worktree', 'path:' + main)}.")


# ----- `aw sessions` and `aw status`: read-only views of the ownership records
FENCING_LEVELS = ("fencing: aw start and aw switch against a lease aw took: supported; "
                  "aw review: advisory (never a writer); agents started outside aw: unavailable "
                  "(see orca agent list --worktree <sel>); handing over: advisory (release is "
                  "unauthenticated); whether the old process stopped: manual")


def _owner_docs(home: Path, env: dict) -> list:
    """[(file name, doc or None, reason or None)] for every record. Creates nothing."""
    d = _owners_dir(home, env)
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith(".json"))
    except FileNotFoundError:
        return []
    except OSError as exc:  # an unreadable directory is not an empty one
        return [("owners", None, f"cannot list {d.name}: {exc.strerror or 'error'}")]
    out = []
    for n in names:
        try:
            out.append((n, _read_owner(d / n), None))
        except Refused as exc:
            out.append((n, None, getattr(exc, "reason", None) or "unreadable"))
    return out


def _lease_view(c: dict, now: float, busy: bool = False) -> dict:
    wt = c["worktree"]
    return {"status": c["status"], "launch": c["launch"], "launching": busy, "via": c["via"],
            "role": c["role"],
            "agent": c["agent"], "model": c["model"], "effort": c["effort"], "lease": c["lease"],
            "acquired_at": c["acquired_at"], "released_at": c["released_at"], "worktree": wt,
            "branch": c["branch"], "stamp": c["stamp"], "forced": c["forced"],
            "handoff": ({k: c["handoff"][k] for k in ("kind", "ref", "checked")}
                        if c["handoff"] else None),
            "stale": wfowner.stale(c, now, wt is None or os.path.isdir(wt))}


def _session_text(task: str, scope: str, v: dict) -> str:
    return _visible(
        f"{task} {scope.rsplit('@', 1)[-1]}: {v['status']} {v['agent'] or 'unknown agent'} "
        f"{v['model'] or 'default'} effort {v['effort'] or 'default'}, lease {v['lease'][:8]} "
        f"since {_ts(v['acquired_at'])} (aw {v['via']}), {_launch_text(v, v['launching'])}, worktree "
        f"{v['worktree'] or 'unresolved'}, handoff "
        f"{v['handoff']['kind'] if v['handoff'] else 'none'}; stale: "
        f"{', '.join(v['stale']) or 'no'}")


def cmd_sessions(args, env: dict, home: Path) -> int:
    repo = None
    if not args.all:
        try:
            repo = _checkout(Path.cwd()).common
        except ConfigRefused:
            raise
        except Refused:
            raise Refused("not in a git checkout; run it inside one or pass --all") from None
    now = time.time()
    sessions, bad = [], []
    for name, doc, reason in _owner_docs(home, env):
        if doc is None:
            bad.append({"file": name, "reason": reason})
            continue
        if repo is not None and doc["repo"] != repo:
            continue
        entry = {"task": doc["task"], "scope": doc["scope"], "repo": doc["repo"],
                 "retries": doc["retries"],
                 **_lease_view(doc["current"], now, _doc_busy(home, env, doc))}
        if args.history:
            entry["history"] = [{**_lease_view(h, now), "ended": h["ended"]}
                                for h in doc["history"]]
        sessions.append(entry)
    if args.json:
        print(json.dumps({"version": 1, "sessions": sessions, "unreadable": bad},
                         ensure_ascii=True, sort_keys=True))
    else:
        for s in sessions:
            print(_session_text(s["task"], s["scope"], s))
            for h in s.get("history", []):
                print(_visible(f"  earlier: {h['agent'] or 'unknown agent'} lease "
                               f"{h['lease'][:8]} since {_ts(h['acquired_at'])}, ended "
                               f"{h['ended']}"))
        for b in bad:
            print(_visible(f"{b['file']}: unreadable ({b['reason']})"))
        if not sessions and not bad:
            print("no sessions recorded" + ("" if args.all else " for this repository"))
    return CHANGES if bad else OK


def _task_from_branch(branch: str | None) -> str | None:
    """The hook's rules: issue/<n> (n a plain positive number) or task/<id>; else none."""
    for pat in (r"issue/([1-9][0-9]{0,9})", r"task/([A-Za-z0-9][A-Za-z0-9._-]{0,63})"):
        m = re.fullmatch(pat, branch or "")
        if m:
            return issue_number(m.group(1)) or m.group(1)
    return None


def cmd_task_status(args, env: dict, home: Path) -> int:
    session = args.session
    if session is not None and not CONTEXT_SESSION.match(session):
        raise Refused("--session must be 1 to 64 letters, digits, `_` or `-`")
    ck = _checkout(_resolve_target(args, env))
    top, key, repo = ck.top, ck.key, ck.common
    task = args.task_id
    if task is None:
        task = _task_from_branch(_bounded(_own_git_text(Path(top), "branch", "--show-current")))
        if task is None:
            raise Refused("no task: give an ID or run it on an issue/<n> or task/<id> branch")
    task = issue_number(task) or task
    if not issue_number(args.task_id or ""):
        check_task_id(task)
    scope = _owner_scope(task, repo)
    code = OK
    out: dict = {"version": 1, "task": task, "worktree": top}
    try:
        st = _worktree_stamp(top)
        out["state"] = {"head": st["head"], "branch": st["branch"], "dirty": st["dirty"]}
    except Refused as exc:
        out["state"] = {"error": str(exc).split(" (", 1)[-1].split(");")[0]}
    reason = None
    found = None  # the handoff verified by content when the task has no ownership record
    try:
        doc = _read_task_owner(_owner_file(home, env, scope), task, repo)
    except Refused as exc:
        doc, reason = None, getattr(exc, "reason", None) or "does not belong to this task"
        code = CHANGES
    cur = doc["current"] if doc else None
    out["owner"] = ({"state": "unreadable", "reason": reason} if reason else
                    {"state": "none"} if cur is None else
                    {"state": cur["status"],
                                            **_lease_view(cur, time.time(),
                                                          _doc_busy(home, env, doc))})
    if reason:
        match, why = "unknown", "the ownership record is unreadable"
    else:
        try:
            match, why, found, *_rest = _takeover_verdict(home, env, task, ck, doc,
                                                   _owner_file(home, env, scope), repo,
                                                   args.check_github)
        except Refused as exc:
            match, why = "unknown", str(exc).split(" (", 1)[-1].split(");")[0]
        if match == "active":
            match = "unknown"
        elif match == "no" and (cur is None or not cur["handoff"]):
            match = "unknown"  # nothing was released: not a changed state
            why = "no ownership record" if cur is None else "released without a handoff"
        elif match == "yes":
            why = None
    if match == "no":
        code = CHANGES
    h = cur["handoff"] if cur else None
    by_content = bool(cur is None and match == "yes" and found)
    if by_content:
        h = found
    verified = bool(h and h["kind"] == "github" and args.check_github and match == "yes")
    out["handoff"] = ({"kind": h["kind"], "ref": h["ref"], "checked": h["checked"],
                       "matches": match, "reason": why, "github_verified": verified,
                       **({"release_record": False} if by_content else {})} if h else
                      {"kind": None, "matches": match, "reason": why, "github_verified": False})
    ctx = "not recorded (pass --session K)"
    out["context"] = None
    if session:
        try:
            cs = _read_context_state(state_dir(home, env), session)
        except Refused as exc:
            cs, ctx = None, f"unreadable ({exc})"
        if cs:
            out["context"] = {k: cs.get(k) for k in ("tokens", "strategy", "compactions",
                                                     "observed_at")}
            ctx = (f"tokens {cs.get('tokens', 'unknown')}, strategy {cs['strategy'] or 'none'}, "
                   f"compactions {cs['compactions']}, observed {_ts(cs['observed_at'])}")
        elif cs is None and not ctx.startswith("unreadable"):
            ctx = f"no observation recorded for session {session}"
    out["context_text"] = ctx
    try:
        bctx = _budget_ctx(args, env, home, Path(top))
        led = _read_budget_json(_scope_file(home, env, _task_scope(task, Path(top))),
                                "budget ledger")
        n = len(led.get("launches", [])) if isinstance(led.get("launches"), list) else 0
        out["budget"] = {"profile": bctx["profile"], "mode": bctx["mode"], "launches": n}
        btext = (f"profile {bctx['profile']}, mode {bctx['mode']}; this task: {n} launches "
                 "(aw usage for limits)")
    except Refused as exc:
        out["budget"] = {"error": str(exc)}
        btext = f"unreadable ({exc})"
    out["cache"] = "unavailable here; aw prompt-cache --transcript PATH"
    out["other_agents"] = "not visible to aw; orca agent list --worktree <sel>"
    if args.json:
        out.pop("context_text")
        print(json.dumps(out, ensure_ascii=True, sort_keys=True))
        return code
    stt = out["state"]
    print(f"task: {_visible(task)}")
    print(f"worktree: {_visible(top)} " + (
        f"(HEAD {stt['head'][:9]}, {'dirty' if stt['dirty'] else 'clean'})" if "head" in stt
        else f"(state unreadable: {_visible(stt['error'])})"))
    print("owner: " + (f"unreadable ({_visible(reason)})" if reason else
                       "none" if cur is None else _lease_line(cur, _doc_busy(home, env, doc))))
    if h:
        label = _handoff_label(h, verified, args.check_github)
        note = ("" if h["kind"] == "local" else
                "; GitHub comment not read" if not args.check_github else
                "; GitHub comment read and matches" if verified else
                "; GitHub comment not verified")
        print(f"handoff: {label}"
              + ("; verified by content, no release record" if by_content else "")
              + f"; matches the worktree: {match}"
              + (f" ({_visible(why)})" if why else "") + note)
    else:
        print(f"handoff: none; matches the worktree: {match}"
              + (f" ({_visible(why)})" if why else ""))
    print(f"context: {_visible(ctx)}")
    print("cache: " + out["cache"])
    print("budget: " + _visible(btext))
    print("other agents: " + out["other_agents"].replace("<sel>", _visible(
        f"path:{top}")))
    print(FENCING_LEVELS.replace("<sel>", _visible(f"path:{top}")))
    return code


# --------------------------------------------------------------------------- bounded review
# review-gate and review-record drive scripts/wfreview: checks first, then the state machine
# decides whether, and with what scope, a reviewer is called. State lives under the state dir.
CHECK_TIMEOUT_SECONDS = 600
GATE_EXIT = {"review": OK, "approved": OK, "fix": CHANGES, "blocked": CHANGES,
             "gates_failed": REFUSED}


def review_config_paths(top: Path, home: Path, env: dict) -> list[Path]:
    """Review settings files, lowest precedence first: global, then the project's."""
    base = Path(env["XDG_CONFIG_HOME"]).expanduser() if env.get("XDG_CONFIG_HOME") \
        else home / ".config"
    return [base / "agent-workflow" / "review.json", top / ".agent-workflow" / "review.json"]


# The advisor's review is a separate Review instance with a fixed policy: 1 initial round and 2
# follow-ups, and it never reads review.json.
ADVISOR_COMPLEXITY = "complex"
ADVISOR_STAGNATION = 2


def _review_store(args, home: Path, env: dict, advisor: bool | None = None):
    """The task's review store; the advisor's (`<state dir>/advisor/`) when `advisor` is true,
    or when it is None and `--advisor` was given."""
    if advisor is None:
        advisor = bool(getattr(args, "advisor", False))
    try:
        return wfreview.Store(state_dir(home, env), args.task_id,
                              dirname="advisor" if advisor else "reviews")
    except wfreview.ReviewError as exc:
        raise Refused(str(exc))


def _run_checks(commands: list[str], top: Path, env: dict, head: str) -> list[tuple]:
    """Run each deterministic check (no shell) in the repo; (command, ok, output tail)."""
    out = []
    for n, cmd in enumerate(commands, 1):
        try:
            argv = shlex.split(cmd)
        except ValueError:  # never echo the text or the parser's message: it can hold a secret
            raise Refused(f"check {n} cannot be parsed (an unmatched quote?); text not shown")
        if not argv:
            raise Refused(f"check {n} is empty")
        try:
            r = subprocess.run(argv, cwd=str(top), env=env, capture_output=True, text=True,
                               timeout=CHECK_TIMEOUT_SECONDS)
            ok, tail = r.returncode == 0, (r.stdout + r.stderr).strip()[-400:]
        except (OSError, subprocess.TimeoutExpired) as exc:
            ok, tail = False, f"{type(exc).__name__}: {exc}"
        out.append((cmd, ok, tail))
        _head_unchanged(top, head)  # each check must vouch for the same commit
    return out


def _review_state(args, home: Path, env: dict, top: Path):
    """Load (without saving) the task's review state in the context given on the command line;
    base and scope default to the stored ones. Returns (store, state, notes, head)."""
    store = _review_store(args, home, env)
    try:
        existing = store.peek()
        base = args.base or (existing.base if existing else None)
        if not base:
            raise Refused("give --base REF, the commit the task started from")
        sha = git(top, "rev-parse", "--verify", f"{base}^{{commit}}")
        head = git(top, "rev-parse", "HEAD")
        if not sha or not head:
            raise Refused(f"cannot resolve {base!r} or HEAD in {top} (aw never fetches a missing commit: "
                          "run `git fetch` first)")
        scope = args.scope if args.scope is not None else (existing.scope if existing else "")
        cfg = {"overrides": {}, "stagnation": None, "sources": []}
        advisor = bool(getattr(args, "advisor", False))
        if not existing and not advisor:  # a stored review keeps the limits it started with
            cfg = wfreview.load_config(review_config_paths(top, home, env))

        def new():
            if advisor:  # fixed policy: no review.json, no --complexity
                return wfreview.Review(ADVISOR_COMPLEXITY, stagnation=ADVISOR_STAGNATION)
            kw = {} if cfg["stagnation"] is None else {"stagnation": cfg["stagnation"]}
            return wfreview.Review(args.complexity, cfg["overrides"], **kw)

        state, notes = store.load(new, sha, scope)
        if advisor:  # the limits are code, not data: a stored state cannot raise them
            fixed = wfreview.Review(ADVISOR_COMPLEXITY, stagnation=ADVISOR_STAGNATION)
            r = state.review
            if (r.complexity, r.policy, r.stagnation) != (
                    fixed.complexity, fixed.policy, fixed.stagnation):
                raise Refused(f"the advisor state {store.path} has limits other than the fixed "
                              f"ones (complexity {ADVISOR_COMPLEXITY}, {fixed.policy['max_rounds']} "
                              f"rounds, stagnation {ADVISOR_STAGNATION}); it was edited or damaged: "
                              "fix or move it aside")
        if cfg["sources"]:
            notes.append("review limits from " + ", ".join(cfg["sources"]))
    except wfreview.ReviewError as exc:
        raise Refused(str(exc))
    return store, state, notes, head


def _decide(rev, head: str, gates_passed: bool = True):
    """`Review.decide`, except that an approval covers only the commit that was reviewed."""
    d = rev.decide(gates_passed=gates_passed)
    if d.action == "approved" and rev.round > 0 and rev.last_sha != head:
        if rev.round >= rev.policy["max_rounds"]:
            return wfreview.Decision("blocked", "commits after the last reviewed one and no "
                                     "review rounds left: human decision")
        return wfreview.Decision("review", "commits after the last reviewed one: review the "
                                 "delta")
    return d


def _head_unchanged(top: Path, head: str) -> None:
    if git(top, "rev-parse", "HEAD") != head:
        raise Refused("HEAD moved while the review was being gated; nothing launched, rerun")


def _gate(args, home: Path, env: dict) -> tuple:
    """Run the checks and ask the state machine, in the current checkout. Returns (decision,
    exit code, note or None, head); the note is set only when a reviewer should be launched."""
    top = Path(git_toplevel(Path.cwd()) or "")
    if not top.is_dir():
        raise Refused("not inside a git repository")
    _, state, notes, head = _review_state(args, home, env, top)
    for n in notes:
        print(f"Note: {n}")
    if getattr(args, "dry_run", False):  # a dry run never executes anything
        results = [(c, True, "") for c in args.check]
        for c in args.check:
            print(f"dry run: would run check {c}")
    else:
        results = _run_checks(args.check, top, env, head)
        for cmd, ok, tail in results:
            print(f"check {'passed' if ok else 'FAILED'}: {cmd}")
            if not ok and tail:
                print("  " + tail.replace("\n", "\n  "))
    _head_unchanged(top, head)  # a check must not move the commit it vouches for
    d = _decide(state.review, head, all(ok for _, ok, _ in results))
    print(f"Review decision: {d.action}: {d.reason}")
    if d.action == "review" and state.lookup(wfreview.request_key(state, head)):
        print(f"A reviewer already ran on this exact request (commit {head[:9]}); "
              "nothing to launch.")
        return d, CHANGES, None, head
    note = wfreview.launch_note(state, head, [c for c, ok, _ in results if ok]) \
        if d.action == "review" else None
    return d, GATE_EXIT[d.action], note, head


def cmd_review_gate(args, env: dict, home: Path) -> int:
    """Read-only: run the checks, report whether a reviewer should be called and with what."""
    d, rc, note, _ = _gate(args, home, env)
    if note:
        print("Launch note:\n" + note)
    return rc


def _read_findings(path: str) -> dict:
    try:
        p = Path(path)
        if p.stat().st_size > 1_000_000:
            raise Refused(f"{path} is larger than 1 MB")
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refused(f"cannot read {path}: {exc}")
    if isinstance(data, list):
        data = {"findings": data}
    if (not isinstance(data, dict) or not isinstance(data.get("findings"), list)
            or set(data) - {"findings", "verdicts"}
            or not isinstance(data.get("verdicts", []), list)):
        raise Refused(f"{path} must be a JSON list of findings or an object with a findings "
                      "list and optionally verdicts, and no other keys")
    return data


def _pairs(items: list[str], what: str) -> list[tuple]:
    out = []
    for item in items:
        key, sep, val = item.partition("=")
        if not sep or not key.strip():
            raise Refused(f"{what} takes ID=TEXT, got {item!r}")
        out.append((key.strip(), val.strip()))
    return out


def _screen_advisor(args, home: Path, env: dict, top: Path, state, findings: list,
                    other_answers: bool) -> list:
    """Run the advisor finding screen; print what it rejected or dropped. Refuses when every
    finding was rejected and nothing else is being recorded (a round must not be spent on it)."""
    try:
        run, _ = _watch_git(top)
        mb = run("merge-base", "HEAD", state.base).decode("utf-8", "replace").strip()
        names = run("diff", "--name-status", "-z", "--no-renames", "--no-ext-diff",
                    "--no-textconv", mb, "--", ".")
        untracked = run("ls-files", "--others", "--exclude-standard", "-z")
        tracked = run("ls-tree", "-r", "-z", "--name-only", "HEAD", cap=wfdiscover.LISTING_BYTES)
        if getattr(tracked, "truncated", False):
            raise Refused("the tracked-file listing passed "
                          f"{wfdiscover.LISTING_BYTES >> 20} MiB; the findings could not be "
                          "checked, so nothing was recorded")
        known = {p.decode("utf-8", "replace") for p in wfwatch.split_z(bytes(tracked))} | set(
            wfwatch.changed(bytes(names), bytes(untracked)))
        theirs = _review_store(args, home, env, advisor=False).peek()
        other = [f["fingerprint"] for f in theirs.review.findings] if theirs else []
        accepted, rejected, dropped = wfwatch.screen(findings, known, other)
    except wfwatch.WatchError as exc:
        raise Refused(str(exc)) from None
    except wfreview.ReviewError as exc:
        raise Refused(str(exc))
    for label, items in (("rejected", rejected), ("dropped", dropped)):
        for raw, why in items:
            desc = raw.get("description") if isinstance(raw, dict) else raw
            print(f"advisor finding {label} ({why}): {_visible(str(desc))[:120]}")
    if rejected and not accepted and not other_answers:
        raise Refused("every advisor finding was rejected; nothing recorded and no round spent")
    return accepted


def cmd_review_record(args, env: dict, home: Path) -> int:
    """Record a reviewer round and the implementer's answers. Dry run unless --apply."""
    top = Path(git_toplevel(Path.cwd()) or "")
    if not top.is_dir():
        raise Refused("not inside a git repository")
    store, state, notes, head = _review_state(args, home, env, top)
    sha = head
    if args.sha:
        sha = git(top, "rev-parse", "--verify", f"{args.sha}^{{commit}}")
        if not sha:
            raise Refused(f"cannot resolve --sha {args.sha!r} (aw never fetches a missing commit: "
                          "run `git fetch` first)")
    for n in notes:
        print(f"Note: {n}")
    data = _read_findings(args.findings) if args.findings else None
    resolves, rejects = _pairs(args.resolve, "--resolve"), _pairs(args.reject, "--reject")
    settles = _pairs(args.settle, "--settle")
    if not (data or resolves or rejects or settles):
        raise Refused("nothing to record: give --findings FILE, --resolve, --reject or --settle")
    rev = state.review
    try:
        if data is not None:
            if state.lookup(wfreview.request_key(state, sha)):
                raise Refused(f"a round for commit {sha[:9]} is already recorded; "
                              "recording it again would spend another round")
            if getattr(args, "advisor", False):
                if rev.round >= rev.policy["max_rounds"]:  # the fixed limit holds for recording too
                    raise Refused(f"the advisor has used its {rev.policy['max_rounds']} rounds; "
                                  "nothing recorded: human decision")
                data = dict(data, findings=_screen_advisor(
                    args, home, env, top, state, data.get("findings", []),
                    bool(resolves or rejects or settles)))
            out = rev.report(data.get("findings", []), sha=sha, verdicts=data.get("verdicts"))
            print(f"Round {rev.round}: " + ", ".join(f"{len(v)} {k}" for k, v in out.items() if v)
                  if any(out.values()) else f"Round {rev.round}: no findings")
            state.remember(wfreview.request_key(state, sha), {"round": rev.round, "outcome": out})
        for fid, commit in resolves:
            rev.resolve(fid, commit)
            print(f"{fid} resolved by {commit}")
        for fid, why in rejects:
            rev.reject(fid, why)
            print(f"{fid} rejected")
        for fid, outcome in settles:
            rev.settle(fid, outcome)
            print(f"{fid} dispute settled: {outcome}")
    except wfreview.ReviewError as exc:
        raise Refused(str(exc))
    d = _decide(rev, head)
    print(f"Review decision: {d.action}: {d.reason}")
    if not args.apply:
        print("\nDry run: nothing written. Rerun with --apply to record this.")
        return GATE_EXIT[d.action]
    try:
        new = store.prepare(state)
    except wfreview.ReviewError as exc:
        raise Refused(str(exc))
    old = store.path.read_bytes() if store.path.exists() else None
    try:
        bdir = write_with_backup([{"name": "review", "path": store.path, "old": old, "new": new,
                                   "mode": 0o600}], home, env, "review-record")
    except OSError as exc:
        raise Refused(f"cannot write the review state or its backup: {exc}")
    print(f"Saved {store.path}\nBackup id: {bdir.name}")
    return GATE_EXIT[d.action]


def _task_has_review_state(args, home: Path, env: dict) -> bool:
    try:
        store = wfreview.Store(state_dir(home, env), args.task_id)
    except wfreview.ReviewError:
        return False  # not a usable id: aw review keeps behaving as it always did
    try:
        return store.peek() is not None
    except wfreview.ReviewError as exc:  # a damaged state must never be skipped over
        raise Refused(str(exc))


def cmd_review(args, env: dict, home: Path) -> int:
    gate_note, gate_head = "", None
    gated = bool(_task_has_review_state(args, home, env) or args.base or args.check)
    # a supervised review runs in the current checkout, so its project layer and its budget are
    # that one's, not the repository a name:issue-N selector would point to
    supervised = not args.worktree and any(env.get(v) for v in ORCA_SESSION_ENVS)
    ctx = _budget_ctx(args, env, home, None if gated or supervised else _selector_repo(
        args.worktree or f"name:{worktree_name(args.task_id)}", env, strict=not args.dry_run))
    tl = git_toplevel(Path(ctx["target"])) if ctx.get("target") and not supervised else None
    args.role_line = _role_defaults(args, "reviewer", Path(tl) if tl else _cwd_top(), home, env)
    _need_agent(args, "review")
    _budget_header(ctx, [args.agent])  # before any gate, CI or launch output
    args.budget_ctx = ctx
    # A task with review state, or one asked to start under the gate (--base or --check), is
    # gated. Checks and the diff come from this checkout, so the reviewer must launch in it.
    if gated:
        if args.worktree:
            raise Refused("a gated review runs in the current worktree; omit --worktree")
        d, rc, note, gate_head = _gate(args, home, env)
        if note is None:
            print("No reviewer launched." + (f" The decision is for the local commit "
                  f"{gate_head[:9]}; the pull request was not consulted." if args.after_ci
                  else ""))
            return rc
        gate_note = "\n" + note
        args.worktree = f"path:{git_toplevel(Path.cwd())}"
        ctx["target"] = git_toplevel(Path.cwd())  # the prompt comes from this checkout
    return _cmd_review(args, env, gate_note, gate_head, home)


def _fresh_ctx(args, env: dict, home: Path, old: dict) -> dict:
    """The budget context again (mode, limits, quotas), for a launch that follows a wait. The
    profile and repo are those already chosen and printed."""
    again = old.get("target") or old.get("repo")
    ctx = _budget_ctx(args, env, home, Path(again) if again else None)
    if (ctx["profile"], ctx["mode"], ctx["eff"]) != (old["profile"], old["mode"], old["eff"]):
        print("budget limits changed while waiting:")
        _budget_header(ctx, [args.agent])  # the cap the launch is checked against
    return ctx


def _cmd_review(args, env: dict, gate_note: str, gate_head: str | None, home: Path) -> int:
    if not args.after_ci:
        if args.pr or args.require:
            raise Refused("--pr and --require only apply with --after-ci")
        if gate_head:
            _head_unchanged(Path(git_toplevel(Path.cwd()) or "."), gate_head)
        args.budget_ctx = _fresh_ctx(args, env, home, args.budget_ctx)
        return _relaunch(args, env, "reviewer", REVIEW_NOTE + gate_note, home,
                         ctx=args.budget_ctx, role_line=args.role_line)
    if not args.pr:
        raise Refused("--after-ci needs --pr REF (owner/repo#N, the pull request URL or its number)")
    # refuse bad launch options before a long CI wait
    _model_opts(*wfgraph.providers.launch_options(args.agent, args.model, args.effort)[:2])
    if args.dry_run:
        print(f"$ gh pr view {shlex.join(_gh_pr(args.pr))} --json headRefOid,state,"
              f"statusCheckRollup   # polled every {CI_POLL_SECONDS}s, no agent running; the "
              "reviewer launches only if every check passed")
        sha = "<PR head commit>"
    else:
        sha = wait_for_ci(env, args.pr, args.wait * 60, args.require)
        if gate_head and sha != gate_head:
            raise Refused(f"the pull request head {sha[:9]} is not the commit the review gate "
                          f"checked ({gate_head[:9]}); check out the PR head and rerun")
    if gate_head:
        _head_unchanged(Path(git_toplevel(Path.cwd()) or "."), gate_head)
    args.budget_ctx = _fresh_ctx(args, env, home, args.budget_ctx)  # the wait may have been long
    note = (REVIEW_NOTE + f"\nCI passed on commit {sha}. Review that commit: check it out and "
            "confirm `git rev-parse HEAD` equals it before reading the diff." + gate_note)
    return _relaunch(args, env, "reviewer", note, home, ctx=args.budget_ctx,
                     role_line=args.role_line)


# --------------------------------------------------------------------------- watchdog and advisor
# Deterministic risk detectors (wfwatch). `watchdog` makes no AI call and writes only the failure
# history, and only with --apply.

def _watch_git(top):
    """(run, env): a local-only git runner on this checkout. A repo-local filter and a populated
    submodule are refused first, the same as `discover`."""
    env = _own_git_env(top)

    def index_listing(t):
        raw = _discover_git(t, "ls-files", "--stage", "-z", env=env, cap=wfdiscover.LISTING_BYTES)
        if raw.truncated:
            raise Refused("the index listing passed "
                          f"{wfdiscover.LISTING_BYTES >> 20} MiB; the submodules could not be "
                          "checked, so nothing was verified")
        return raw
    _refuse_populated_submodules(top, env, index_listing)

    def run(*argv, **kw):
        return _discover_git(top, *argv, env=env, **kw)
    return run, env


def _watch_base(args, home: Path, env: dict, top: Path) -> str:
    """The base commit: --base, else the base stored in the advisor state, else the one stored
    in the task's review state."""
    base = args.base
    if not base:
        try:
            for advisor in (True, False):
                existing = _review_store(args, home, env, advisor=advisor).peek()
                base = existing.base if existing else None
                if base:
                    break
        except wfreview.ReviewError as exc:
            raise Refused(str(exc))
    if not base:
        raise Refused("give --base REF, the commit the task started from")
    if base.startswith("-") or any(c.isspace() or not c.isprintable() for c in base):
        raise Refused("--base must be a ref name")
    sha = git(top, "rev-parse", "--verify", f"{base}^{{commit}}")
    if not sha:
        raise Refused(f"cannot resolve {_visible(base)!r} in {_visible(str(top))} (aw never "
                      "fetches a missing commit: run `git fetch` first)")
    return sha


def _watchdog(args, home: Path, env: dict, record: bool) -> dict:
    """Run the detectors; the report dict. Writes the failure history when `record`."""
    try:
        return _watchdog_run(args, home, env, record)
    except wfwatch.WatchError as exc:
        raise Refused(str(exc)) from None


def _watchdog_run(args, home: Path, env: dict, record: bool) -> dict:
    for flag in ("owns", "sensitive"):
        for v in getattr(args, flag):
            if not v or not v.isprintable():
                raise Refused(f"--{flag} must be non-empty text on one line")
    top = Path(git_toplevel(Path.cwd()) or "")
    if not top.is_dir():
        raise Refused("not inside a git repository")
    try:
        key = wfreview.task_key(args.task_id)
    except wfreview.ReviewError as exc:
        raise Refused(str(exc))
    run, _ = _watch_git(top)
    base = _watch_base(args, home, env, top)
    head = git(top, "rev-parse", "HEAD")
    if not head:
        raise Refused("cannot resolve HEAD")
    mb = run("merge-base", "HEAD", base).decode("utf-8", "replace").strip()
    names = run("diff", "--name-status", "-z", "--no-renames", "--no-ext-diff", "--no-textconv",
                mb, "--", ".")
    untracked = run("ls-files", "--others", "--exclude-standard", "-z")
    files = wfwatch.changed(bytes(names), bytes(untracked))
    # explicit prefixes and no color: diff.noprefix, diff.srcPrefix and color.diff must not
    # change the header the scanner reads
    diff = run("diff", "--unified=0", "--no-renames", "--no-ext-diff", "--no-textconv",
               "--src-prefix=a/", "--dst-prefix=b/", "--no-color", mb, "--", ".",
               cap=wfwatch.DIFF_CAP)
    hpath = state_dir(home, env) / "watchdog" / f"{key}.json"
    history = wfwatch.load_history(hpath, key)
    results = _run_checks(args.check, top, env, head) if args.check else []
    _head_unchanged(top, head)
    triggers, skipped = wfwatch.check_triggers(results, history), []
    if args.owns:
        t = wfwatch.out_of_scope(files, args.owns)
        triggers += [t] if t else []
    else:
        skipped.append("out-of-scope: no --owns given")
    for t in (wfwatch.sensitive(files, args.sensitive),
              wfwatch.interface(diff.decode("utf-8", "replace"),
                                bool(getattr(diff, "truncated", False)), files)):
        if t:
            triggers.append(t)
    rep = wfwatch.report(key, head, base, args.boundary, triggers, skipped, results)
    if record and results:
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        wfwatch.save_history(hpath, wfwatch.append_run(
            history, wfwatch.make_run(results, head, args.boundary, now)))
    return rep


def cmd_watchdog(args, env: dict, home: Path) -> int:
    rep = _watchdog(args, home, env, record=args.apply)
    if args.json:
        print(json.dumps(rep, separators=(",", ":")))
    else:
        sys.stdout.write(wfwatch.render(rep))
        if args.check and not args.apply:
            print("dry run: this run's check outcomes were not recorded (pass --apply)")
    return CHANGES if rep["triggers"] else OK


ADVISOR_PROMPT = (
    "Advise on task {id}. Read the task record ({task}) and the diff named below, and apply "
    "docs/agent/REVIEW_CHECKLIST.md. You are an advisor, not the implementer: edit nothing, run "
    "only read-only commands, and post nothing anywhere (no issue comment, no pull request "
    "comment, no push). Your answer is the only output.")
ADVISOR_NOTE = (
    "\nReport only real problems you can show. End your answer with one JSON object "
    '{"findings": [...]}. Each finding needs `file`, `line` (an integer >= 1), `severity` '
    "(P0, P1 or P2 for a problem, P3 for a note), `description`, `evidence` and "
    "`failure_scenario` (concrete input or state, then the wrong result). A finding without "
    "them is rejected. Prefer no finding to a vague one.")


def _advisor_stop(msg: str) -> int:
    print("escalate to a human: " + msg)
    return CHANGES


def cmd_advisor(args, env: dict, home: Path) -> int:
    args.advisor, args.scope, args.worktree = True, None, None
    rep = _watchdog(args, home, env, record=not args.dry_run)
    sys.stdout.write(wfwatch.render(rep))
    triggers = rep["triggers"]
    if not triggers and not args.opt_in:
        if args.boundary == "pre-merge":  # read-only: open advisor blockers stop a merge
            try:
                existing = _review_store(args, home, env, advisor=True).peek()
            except wfreview.ReviewError as exc:
                raise Refused(str(exc))
            if existing:  # open blockers and rejected-but-unsettled (disputed) ones both stop
                rev = existing.review
                ids = sorted({f["id"] for f in rev.blockers() + rev.disputed()})
                if ids:
                    return _advisor_stop(f"open or disputed advisor findings {', '.join(ids)}: "
                                         "resolve them or settle the dispute first")
        print("no risk signals; no advisor launched")
        return OK
    top = Path(git_toplevel(Path.cwd()) or "")
    try:
        if _review_store(args, home, env, advisor=True).peek() is None:
            args.base = rep["base"]  # a new advisor state starts from the watchdog's base
    except wfreview.ReviewError as exc:
        raise Refused(str(exc))
    _, state, notes, head = _review_state(args, home, env, top)
    for n in notes:
        print(f"Note: {n}")
    d = _decide(state.review, head, gates_passed=True)  # a failing check is why we are here
    if d.action == "blocked":
        return _advisor_stop(d.reason)
    if d.action == "fix":
        ids = ", ".join(f["id"] for f in state.review.blockers())
        return _advisor_stop(f"resolve or reject {ids} first")
    if d.action == "approved" or state.lookup(wfreview.request_key(state, head)):
        return _advisor_stop(f"an advisor already ran on commit {head[:9]}")
    sensitive = any(t["kind"] == "sensitive-path" for t in triggers)
    ctx = _budget_ctx(args, env, home, None)  # this checkout, like a gated review
    args.role_line = _role_defaults(args, "reviewer", top, home, env)
    _need_agent(args, "review")
    _budget_header(ctx, [args.agent])
    args.budget_ctx = ctx
    args.worktree = f"path:{top}"
    ctx["target"] = str(top)
    ev = [f"Boundary: {args.boundary}."]
    for t in triggers:
        ev.append(f"Risk signal {t['kind']}:")
        ev += [f"  {e}" for e in t["evidence"]]
    if not triggers:
        ev.append("Opted in: no risk signal fired.")
    tid, n = shlex.quote(args.task_id), issue_number(args.task_id)
    record = (f"aw review-record {tid} --advisor --base {state.base} --sha {head} "
              "--findings FILE --apply")
    note = (ADVISOR_NOTE + "\n" + "\n".join(ev) + "\n"
            + wfreview.launch_note(state, head, [c["command"] for c in rep["checks"] if c["ok"]])
            + f"\nThe caller saves your JSON to FILE and records it with: {record}")
    base_prompt = ADVISOR_PROMPT.format(
        id=f"#{n}" if n else args.task_id,
        task=f"GitHub issue #{n}, read with `gh issue view {n} --comments`" if n
        else f"docs/agent/tasks/{args.task_id}/TASK.md")
    _head_unchanged(top, head)
    return _relaunch(args, env, "reviewer", note, home, ctx=ctx, role_line=args.role_line,
                     spec_role="security-reviewer" if sensitive else None,
                     base_prompt=base_prompt)


# --------------------------------------------------------------------------- extra skills
# Third-party skills the workflow can use but doesn't ship (grilling for `start --grill`).
# The only command that touches the network, and only with --apply: it runs the open-source
# `skills` CLI from npm, which downloads the skills from GitHub.

EXTRAS_SOURCE = "mattpocock/skills"
# grill-me is the /grill-me shortcut to grilling. The rest work GitHub issues: to-spec writes a
# spec issue, to-tickets splits it into blocked-by sub-issues, triage labels issues, implement
# does one ticket, setup-matt-pocock-skills rewrites docs/agents/ if you switch trackers.
EXTRAS_DEFAULT = ["grilling", "grill-me", "to-spec", "to-tickets", "triage", "implement",
                  "setup-matt-pocock-skills"]
SKILLS_CLI = "skills@1.7.6"  # pinned: the release whose flags this command was checked against
# skills CLI agent id per skill root: claude-code writes $CLAUDE_CONFIG_DIR/skills or
# ~/.claude/skills; codex writes ~/.agents/skills, which Codex, Antigravity and Gemini CLI share.
SKILLS_CLI_AGENT = {"claude": "claude-code", "agents": "codex"}
SKILL_NAME_RE = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"


def _missing_extras(roots: list[dict], skills: list[str]) -> list[tuple[dict, list[str]]]:
    return [(r, [s for s in skills if not (r["real"] / s / "SKILL.md").is_file()])
            for r in roots if not r["error"]]


def cmd_install_extras(args, env: dict, home: Path) -> int:
    names, notes = select_targets(args.targets, env)
    skills = list(dict.fromkeys(args.skill or EXTRAS_DEFAULT))
    bad = [s for s in skills if not re.fullmatch(SKILL_NAME_RE, s)]
    if bad:
        raise Refused(f"invalid skill name(s) {bad}")
    roots = skill_roots(names, home, env, follow_symlinks=True)
    for note in notes:
        print(f"  {note}")
    for r in roots:
        if r["error"]:
            print(f"  skip {r['path']}: {r['error']}")
    plan = _missing_extras(roots, skills)
    cmds = []
    for r, missing in plan:
        key = "claude" if "claude" in r["targets"] else "agents"
        have = [s for s in skills if s not in missing]
        print(f"  {r['path']} [{', '.join(r['targets'])}]: "
              f"missing {', '.join(missing) or 'none'}"
              + (f"; present {', '.join(have)}" if have else ""))
        if missing:
            cmd = ["npx", "--yes", SKILLS_CLI, "add", EXTRAS_SOURCE, "--global", "--yes",
                   "--agent", SKILLS_CLI_AGENT[key]]
            for s in missing:
                cmd += ["--skill", s]
            cmds.append(cmd)
    if not cmds:
        print("\nNothing to do: every requested skill is present.")
        return OK
    for cmd in cmds:
        print("$ " + " ".join(shlex.quote(c) for c in cmd))
    if not args.apply:
        print(f"\nDry run: nothing downloaded. --apply runs the command(s) above: npx fetches "
              f"{SKILLS_CLI} from npm, which downloads the skills from github.com/"
              f"{EXTRAS_SOURCE}.")
        return CHANGES
    exe = shutil.which("npx", path=env.get("PATH", ""))
    if not exe:
        raise Refused("'npx' (Node.js) is not on PATH; install Node.js or run the command "
                      "above from a shell that has it")
    for cmd in cmds:
        rc = subprocess.run([exe, *cmd[1:]], env=env).returncode
        if rc != 0:
            print(f"npx exited with status {rc}")
            return REFUSED
    still = [(r["path"], m) for r, m in _missing_extras(roots, skills) if m]
    for path, missing in still:
        print(f"Still missing in {path}: {', '.join(missing)}")
    if still:
        return REFUSED
    print("\nInstalled. Check with /skills in each CLI.")
    return OK


# --------------------------------------------------------------------------- claude settings

HOOKS_DIR = TOOLKIT_ROOT / "hooks"
GUARD = "context_guard.py"
GUARD_EVENTS = {"PostToolUse": "*", "UserPromptSubmit": None, "Stop": None}  # event -> matcher
OWNED_FILE = "settings-owned.json"  # settings values this toolkit set, so uninstall removes only those
COMPACT_ENV = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
EVENTS_KEY = "_hook_events"
COMMANDS_KEY = "_hook_commands"  # in the owned file, next to the owned settings keys
WORKFLOW_ENV = "AW_WORKFLOW_SCRIPT"  # where the guard finds `switch` for the automatic handoff
LEGACY_GUARD_EVENTS = ("PreCompact",)  # hooks an earlier version installed; removed on every run


def claude_config_dir(home: Path, env: dict) -> Path:
    cfg = env.get("CLAUDE_CONFIG_DIR")
    return Path(cfg).expanduser().absolute() if cfg else home / ".claude"  # hooks need absolute paths


def _is_guard_command(h, known: frozenset) -> bool:
    """A command this toolkit recorded in the owned file, character for character. Any other
    spelling, even `python3 <our script>` typed by hand, is the user's: nothing is inferred."""
    return isinstance(h, dict) and str(h.get("command", "")) in known


def _hooks_of(entry) -> list:
    """The callbacks of a hook group; anything malformed counts as none."""
    hooks = entry.get("hooks") if isinstance(entry, dict) else None
    return hooks if isinstance(hooks, list) else []


def _is_guard_entry(entry, known: frozenset) -> bool:
    return any(_is_guard_command(h, known) for h in _hooks_of(entry))


def _pristine(h) -> bool:
    """A callback exactly as this toolkit writes it; a changed timeout or flag means the user
    edited it, so it is theirs."""
    return (isinstance(h, dict) and set(h) == {"type", "command", "timeout"}
            and h["type"] == "command" and h["timeout"] == 5)


def _guard_entry(command: str, matcher: str | None) -> dict:
    entry = {"hooks": [{"type": "command", "command": command, "timeout": 5}]}
    return {"matcher": matcher, **entry} if matcher else entry


def _get(d: dict, key: str):
    for part in key.split("."):
        if not isinstance(d, dict) or part not in d:
            return None
        d = d[part]
    return d


def _set(d: dict, key: str, value) -> None:
    *parents, last = key.split(".")
    for part in parents:
        d = d.setdefault(part, {})
    if value is None:
        d.pop(last, None)
    else:
        d[last] = value


def _shown(key: str, value) -> str:
    """A value for the report; the workflow-script path may be someone else's, so keep it out."""
    return "<hidden>" if key == f"env.{WORKFLOW_ENV}" else repr(value)


def plan_claude_settings(args, env: dict, home: Path, mode: str) -> tuple[list[dict], list[str]]:
    """File changes and one line per setting for install or uninstall."""
    base = claude_config_dir(home, env)
    if not base.is_dir():
        raise Refused(f"{base} does not exist; start Claude Code once first")
    tool_dir = base / "agent-workflow"
    script, owned_path, settings_path = tool_dir / GUARD, tool_dir / OWNED_FILE, base / "settings.json"
    real, old_text, fmode = read_target(settings_path)
    try:
        settings = json.loads(old_text) if old_text and old_text.strip() else {}
    except ValueError as exc:
        raise Refused(f"{settings_path} is not valid JSON ({exc}); fix it first") from None
    if not isinstance(settings, dict):
        raise Refused(f"{settings_path} is not a JSON object")
    for top in ("hooks", "env"):
        if mode == "install" and top in settings and not isinstance(settings[top], dict):
            raise Refused(f"{settings_path}: '{top}' is not an object; fix it first")
    try:
        owned = json.loads(owned_path.read_text("utf-8")) if owned_path.is_file() else {}
    except ValueError:
        owned = None
    if not isinstance(owned, dict):
        raise Refused(f"{owned_path} is not a JSON object; fix or delete it")
    has_events = EVENTS_KEY in owned
    events_rec = owned.pop(EVENTS_KEY, None)  # the events the toolkit installed its command in
    if has_events and not (isinstance(events_rec, list) and all(isinstance(e, str) for e in events_rec)):
        raise Refused(f"{owned_path}: '{EVENTS_KEY}' is not a list of events; fix or delete the file")
    has_cmds = COMMANDS_KEY in owned
    cmds = owned.pop(COMMANDS_KEY, None)
    if has_cmds and not (isinstance(cmds, list) and all(isinstance(c, str) for c in cmds)):
        raise Refused(f"{owned_path}: '{COMMANDS_KEY}' is not a list of commands; fix or delete the file")
    known = frozenset(cmds or [])  # hook commands earlier installs wrote
    new = json.loads(json.dumps(settings))
    lines, new_owned = [], {}

    command = f"python3 {shlex.quote(str(script))}"
    # The first installer recorded no commands: for the events it managed (not Stop), the exact
    # command in a profile that has its ownership file is ours.
    legacy_cmds = frozenset({command}) if owned_path.is_file() and cmds is None else frozenset()
    adopted = frozenset({command}) if getattr(args, "adopt", False) else frozenset()

    def known_in(event: str) -> frozenset:
        """The commands that are the toolkit's own in this event, by the record it left."""
        if isinstance(events_rec, list) and event not in events_rec:
            return adopted if event in GUARD_EVENTS else frozenset()
        if isinstance(events_rec, list) and event not in GUARD_EVENTS:
            return known  # an event list that names a legacy event says the toolkit put it there
        extra = adopted | (frozenset() if event == "Stop" else legacy_cmds)
        # A record with no event list does not say where the command went, so it is only ours
        # in the events the toolkit manages; a copy elsewhere (PreCompact) is yours.
        return (known | extra) if event in GUARD_EVENTS else frozenset()

    if mode == "install":
        hooks_now = new.get("hooks") if isinstance(new.get("hooks"), dict) else {}
        for event in GUARD_EVENTS:
            if event in hooks_now and not isinstance(hooks_now[event], list):
                raise Refused(f"{settings_path}: hooks.{event} is not a list; fix it first")
            for e in hooks_now.get(event) or []:
                for h in _hooks_of(e):
                    c = str(h.get("command", "")) if isinstance(h, dict) else ""
                    if GUARD not in c or c in known_in(event):
                        continue  # not the guard, or ours
                    # Another callback that runs the guard can take the once-per-step block
                    # (an async one is ignored by Claude Code), so none may sit beside ours.
                    if c == command and _pristine(h):
                        hint = "the toolkit has no record of installing it; rerun with --adopt to claim it"
                    else:
                        hint = "remove it by hand, then rerun"
                    raise Refused(f"hook {event} already has a callback that runs {GUARD}: {hint}")
    for event, matcher in {**GUARD_EVENTS, **dict.fromkeys(LEGACY_GUARD_EVENTS)}.items():
        groups = _get(new, f"hooks.{event}")
        if groups is not None and not isinstance(groups, list):
            continue  # not a list: not ours to touch
        groups = groups or []
        known_ev = known_in(event)
        if not any(_is_guard_entry(e, known_ev) for e in groups) and (
                mode != "install" or event not in GUARD_EVENTS):
            continue  # nothing of ours here: leave it, even if empty
        entries, had, edited = [], False, False
        for e in groups:
            if not _is_guard_entry(e, known_ev):
                entries.append(e)
                continue
            had = True
            # Ours and unedited: replaced or removed. Edited by the user: kept as it is, and a
            # fresh guard is added beside it (a second guard is harmless: one block per step).
            as_written = e.get("matcher") == matcher  # an edited matcher is the user's too
            mine = [h for h in _hooks_of(e)
                    if as_written and _is_guard_command(h, known_ev) and _pristine(h)]
            edited = edited or any(_is_guard_command(h, known_ev) and not any(h is m for m in mine)
                                   for h in _hooks_of(e))
            rest = [h for h in _hooks_of(e) if not any(h is m for m in mine)]
            if rest:  # keep edited and other callbacks the user grouped with ours
                entries.append({**e, "hooks": rest})
        if edited and mode == "install":  # an edited copy beside a fresh one could swallow the block
            raise Refused(f"hook {event}: a guard callback was edited (option, timeout or matcher); "
                          "restore or remove it by hand, then rerun")
        if mode == "install" and event in GUARD_EVENTS:
            entries.append(_guard_entry(command, matcher))
        if edited:
            lines.append(f"hook {event}: a guard callback you edited is kept as it is")
        if entries:
            new.setdefault("hooks", {})[event] = entries
        elif isinstance(new.get("hooks"), dict):
            new["hooks"].pop(event, None)
        before = _get(settings, f"hooks.{event}")
        legacy = event not in GUARD_EVENTS
        if legacy and before == _get(new, f"hooks.{event}"):
            continue
        state = "unchanged" if before == _get(new, f"hooks.{event}") else (
            "remove" if legacy or mode != "install" else "add" if not had else "update")
        lines.append(f"hook {event}: context guard, {state}")
    for event, groups in sorted((new.get("hooks") or {}).items() if isinstance(new.get("hooks"), dict) else []):
        for e in (g for g in groups if isinstance(g, dict)) if isinstance(groups, list) else []:
            for h in _hooks_of(e):
                c = str(h.get("command", "")) if isinstance(h, dict) else ""
                if (re.search(rf"agent-workflow[/\\]{re.escape(GUARD)}", c)
                        and not (event in GUARD_EVENTS and c == command)
                        and not _is_guard_command(h, known_in(event))):
                    # Never print the command: it may hold private values.
                    lines.append(f"hook {event}: left alone, a callback runs a {GUARD} that this "
                                 "install did not put here; remove it by hand if it is stale")
    if isinstance(new.get("hooks"), dict) and not new["hooks"]:
        new.pop("hooks")

    wanted = {}
    if mode == "install":
        if args.compact_window:
            wanted[f"env.{COMPACT_ENV}"] = str(args.compact_window)
        wanted[f"env.{WORKFLOW_ENV}"] = str(Path(__file__).resolve())
        if args.model and args.model != "none":
            wanted["model"] = args.model
        ttl = getattr(args, "prompt_cache_ttl", None)
        kept = owned.get("promptCacheTtl")
        if "promptCacheTtl" in owned and kept not in wfpcache.RETENTION["claude"][1]:
            owned.pop("promptCacheTtl")  # an invalid record claims nothing: the value is the user's
        if ttl is None and isinstance(kept, str) and kept in wfpcache.RETENTION["claude"][1]:
            wanted["promptCacheTtl"] = kept  # a rerun keeps what it set (a bad record is dropped)
        elif ttl not in (None, "none"):
            try:
                wanted[wfpcache.check_retention("claude", ttl)] = ttl
            except ValueError as exc:
                raise Refused(str(exc)) from None
    for key in sorted(set(wanted) | set(owned)):
        cur, want, mine = _get(new, key), wanted.get(key), owned.get(key)
        if cur is not None and mine is None and cur != want:
            lines.append(f"{key}: kept your value {_shown(key, cur)}" + (f" (wanted {want!r})" if want else ""))
        elif cur is not None and mine is not None and cur != mine:
            lines.append(f"{key}: kept {_shown(key, cur)}, changed by hand since the toolkit set it")
        elif want is None:
            if cur is not None:
                _set(new, key, None)
                lines.append(f"{key}: remove {cur!r}")
        else:
            if cur != want:
                _set(new, key, want)
                lines.append(f"{key}: set {want!r}")
            else:
                lines.append(f"{key}: {want!r}, unchanged")
            if cur is None or mine is not None:
                new_owned[key] = want
    if isinstance(new.get("env"), dict) and not new["env"] and settings.get("env") != {}:
        new.pop("env")

    changes = []
    if new != settings:
        changes.append({"name": "claude-settings", "path": real, "mode": fmode,
                        "old": None if old_text is None else old_text.encode("utf-8"),
                        "new": (json.dumps(new, indent=2, ensure_ascii=False) + "\n").encode("utf-8")})
    src = (HOOKS_DIR / GUARD).read_bytes() if mode == "install" else None
    old_script = script.read_bytes() if script.is_file() else None
    if mode != "install" and not (known or legacy_cmds) and old_script is not None:
        src = old_script  # no ownership record: this file is not ours to delete
        lines.append(f"script {script}: kept, no ownership record here")
    elif mode != "install" and any(
            GUARD in str(h.get("command", ""))  # any mention keeps it
            for g in (new["hooks"] if isinstance(new.get("hooks"), dict) else {}).values()
            if isinstance(g, list) for e in g for h in _hooks_of(e) if isinstance(h, dict)):
        src = old_script  # a callback you edited still runs it: keep the script
        lines.append(f"script {script}: kept, a callback you edited still runs it")
    if src != old_script:
        changes.append({"name": "claude-hook", "path": script, "mode": 0o755 if src else None,
                        "old": old_script, "new": src, "prune": tool_dir})
    if not (mode != "install" and src is not None and src == old_script and old_script is not None):
        lines.append(f"script {script}: " + ("current" if src == old_script else
                                             "create" if old_script is None else
                                             "update" if src else "delete"))
    if mode == "install":
        new_owned[COMMANDS_KEY] = [command]
        new_owned[EVENTS_KEY] = list(GUARD_EVENTS)
    owned_bytes = (json.dumps(new_owned, indent=2) + "\n").encode("utf-8") if new_owned else None
    old_owned = owned_path.read_bytes() if owned_path.is_file() else None
    if owned_bytes != old_owned:
        changes.append({"name": "claude-hook", "path": owned_path, "mode": None,
                        "old": old_owned, "new": owned_bytes, "prune": tool_dir})
    return changes, [f"[claude settings] {settings_path}"] + [f"  {ln}" for ln in lines]


def cmd_claude_settings(args, env: dict, home: Path, mode: str) -> int:
    changes, lines = plan_claude_settings(args, env, home, mode)
    print("\n".join(lines))
    if not changes:
        print("\nNothing to do.")
        return OK
    if not args.apply:
        print(f"\nDry run: nothing written. Rerun with --apply to {mode} ({len(changes)} file(s)).")
        return CHANGES
    bdir = write_with_backup(changes, home, env, f"{mode}-claude-settings")
    print(f"\nApplied to {len(changes)} file(s). Backup id: {bdir.name}")
    print(f"Undo with: python3 {Path(__file__)} restore {bdir.name} --apply")
    if mode == "install":
        print("Start a new Claude Code session for the settings to take effect.")
    return OK


def claude_settings_status(home: Path, env: dict) -> str:
    tool_dir = claude_config_dir(home, env) / "agent-workflow"
    if not (tool_dir / GUARD).is_file():
        return "not installed (optional: install-claude-settings)"
    if (tool_dir / GUARD).read_bytes() != (HOOKS_DIR / GUARD).read_bytes():
        return "stale (run install-claude-settings)"
    try:
        settings = json.loads((claude_config_dir(home, env) / "settings.json").read_text("utf-8"))
    except (OSError, ValueError):
        return "error: settings.json is missing or not valid JSON"
    script = tool_dir / GUARD
    expected = f"python3 {shlex.quote(str(script))}"
    def listed(ev):
        g = _get(settings, f"hooks.{ev}")
        return g if isinstance(g, list) else []
    def working(e, matcher):
        return isinstance(e, dict) and e.get("matcher") == matcher and any(
            isinstance(h, dict) and h.get("command") == expected and _pristine(h)
            for h in _hooks_of(e))
    stray = any(isinstance(h, dict) and GUARD in str(h.get("command", "")) and
                not (h.get("command") == expected and _pristine(h) and e.get("matcher") == m)
                for ev, m in GUARD_EVENTS.items() for e in listed(ev) if isinstance(e, dict)
                for h in _hooks_of(e))
    if stray or not all(any(working(e, m) for e in listed(ev)) for ev, m in GUARD_EVENTS.items()):
        return "modified (a context guard hook entry is missing or edited; run install-claude-settings)"
    wf = _get(settings, f"env.{WORKFLOW_ENV}")
    if not (isinstance(wf, str) and wf and os.path.isabs(wf) and Path(wf).is_file()):
        return (f"modified ({WORKFLOW_ENV} is unset, relative or points to a missing file, so the block "
                "cannot start the fresh session itself; run install-claude-settings)")
    return "current"


# --------------------------------------------------------------------------- CLI

# --------------------------------------------------------------------------- workflow graphs

DEFAULT_CONCURRENCY = 2


def _plain(s) -> str:
    """A name for a message: as is when printable, else its repr (no forged output lines)."""
    s = str(s)
    return s if s.isprintable() else repr(s)


def _load_workflow(args) -> dict:
    """Read and validate the workflow file; Refused (exit 2) lists every problem."""
    try:
        path = Path(args.file).expanduser()
    except RuntimeError as exc:  # unknown ~user
        raise Refused(f"cannot expand {_plain(args.file)}: {exc}")
    try:
        data = wfgraph.load(path)
        errors = wfgraph.validate(data, args.max_launches, custom=wfcatalog.read_only_flags(
            wfcatalog.custom_roles(data, _catalog_layers("roles"))))
    except wfgraph.WorkflowError as exc:
        errors = exc.errors
    if errors:
        raise Refused(f"{_plain(path)} is not a valid workflow:\n" + "\n".join(f"  - {e}" for e in errors))
    return wfgraph.expand.expand(data)  # version 2 becomes plain tasks; version 1 is unchanged


def cmd_validate(args, env: dict, home: Path) -> int:
    data = _load_workflow(args)
    print(f"{_plain(args.file)}: valid ({len(data['tasks'])} tasks, "
          f"{wfgraph.planned_launches(data)} planned launches)")
    return OK


ROLE_KINDS = {"planner": "plan", "implementer": "feature", "reviewer": "review", "docs": "docs",
              "reconciler": "feature", "scout": "docs", "verifier": "review",
              "security-reviewer": "review", "integration": "feature"}
LAUNCH_TIMEOUT_SECONDS = 120


def _role_kind(role) -> str:
    """The route kind for a task role; a custom role follows its contract's budget role."""
    if role in ROLE_KINDS or not _specialist_role(role):
        return ROLE_KINDS.get(role, "feature")
    return {"planner": "plan", "reviewer": "review"}.get(
        _load_role(role)[0]["budget_role"], "feature")


def _task_budget_role(role) -> str:
    """The ledger role of a task role; a custom role's comes from its contract."""
    if not _specialist_role(role):
        return TASK_BUDGET_ROLES.get(role, "implementer")
    return _load_role(role)[0]["budget_role"]
DOCTOR_SCHEMA_VERSION = 1  # bump when a key of `doctor --json` changes meaning or goes away


WORKER_HEAD = "Follow AGENTS.md. Don't push or merge. Say clearly when you are done."  # constant: first, so the shared prefix is cacheable


def _task_prompt(t: dict, by_id: dict | None = None, worktree: str | None = None,
                 where: dict | None = None) -> str:
    """A worker sees only its own task, the AGENTS.md pointer and the output paths of its direct
    dependencies, each with the checkout that holds them (its own worktree unless one shared
    `worktree` is given; `where` maps a task to the checkout a resumed run already journaled
    for it, which wins over today's mapping). Never other tasks, run state or other outputs (a test pins this)."""
    lines = [WORKER_HEAD, f"Workflow task {t['id']}: {t['objective']}"]
    for label, key in (("Files you own", "files"), ("Read first", "docs"),
                       ("Write", "outputs"), ("Acceptance", "acceptance")):
        if t.get(key):
            lines.append(f"{label}: " + "; ".join(t[key]))
    if t.get("validation"):
        lines.append("Validation: " + "; ".join(" ".join(shlex.quote(x) for x in a)
                                                    for a in t["validation"]))
    def place(d: str) -> str:
        if where and where.get(d):
            return f"; in {where[d]}"
        return "" if worktree else f"; in worktree name:{worktree_name(d)}"
    given = [f"{d} ({', '.join(by_id[d]['outputs'])}" + place(d) + ")"
             for d in t.get("depends_on", [])
             if by_id and d in by_id and by_id[d].get("outputs")]
    if given:
        lines.append("Outputs of your dependencies: " + "; ".join(given))
    if _specialist_role(t.get("role")):
        lines.append("\n" + _specialist(t["role"])[1])  # the role brief goes last (#64)
    return "\n".join(lines)


def _task_launch(t: dict, worktree: str | None, ctx: dict | None = None,
                 quiet: bool = False, by_id: dict | None = None,
                 where: dict | None = None, continuation: bool = False,
                 prior_agent: str | None = None) -> dict:
    """What to launch for one task: the route for its role, with the task's own choices over it.
    Effort reaches orca only where the route says it does; otherwise it is dropped and noted."""
    kind = _role_kind(t.get("role"))
    r = resolve_route(kind, t.get("provider"), t.get("model"), t.get("effort"))
    selector = worktree or f"name:{worktree_name(t['id'])}"
    if continuation and prior_agent in wfgraph.providers.PROVIDERS and not t.get("provider"):
        # a continuation stays on the provider its last launch used: no handoff moves it
        r = resolve_route(kind, prior_agent, t.get("model"), t.get("effort"))
    elif ctx and not t.get("provider"):  # routed, not chosen: a near quota prefers another provider
        alt = _prefer_agent(ctx, r["agent"], pinned=bool(t.get("model") or t.get("effort")),
                            selector=selector, quiet=quiet,
                            gate=lambda: _fallback_gate(None, None, t["id"], None, continuation))  # only one installed on that host
        if alt != r["agent"]:
            r = resolve_route(kind, alt, t.get("model"), t.get("effort"))
    r["model"], _, notes = wfgraph.providers.launch_options(r["agent"], r["model"], None)
    effort = r["effort"]
    status = effort_status(r)
    if status != "passed":
        effort = None
        if r["effort"]:
            notes.append("effort " + status.replace("not passed, ", "not passed: "))
    prompt = _task_prompt(t, by_id, worktree, where)
    if _specialist_role(t.get("role")):
        note = _specialist_note(_specialist(t["role"])[0], r["agent"])
        if note:
            notes.append(note)
    cmd = _launch_cmd(selector, r["agent"], r["model"], effort, prompt, json_out=True)
    return {"id": t["id"], "agent": r["agent"], "cmd": cmd, "notes": notes,
            "role": _task_budget_role(t.get("role")),
            # the model orca was told to use for a task that pins one; none when it was dropped
            "pinned_model": r["model"] if t.get("model") else None}


def _host_state(env: dict) -> dict:
    path = env.get("PATH", "")
    found = {p: shutil.which(exe, path=path) for p, (exe, _) in wfgraph.providers.PROVIDERS.items()}
    return {"cli": found, "orca": shutil.which("orca", path=path)}


def _doctor_report(env: dict, home: Path) -> dict:
    """What `doctor` prints, as the versioned document `--json` writes. Reads PATH and
    `orca agent installed` only; a missing CLI or Orca is part of the report, never an error."""
    P = wfgraph.providers
    host = _host_state(env)
    listed = _orca_installed(env)  # knows custom commands, disabled agents and remote hosts
    usable = bool(host["orca"]) and listed is not None
    providers = {}
    for prov, (exe, orca_id) in P.PROVIDERS.items():
        path = host["cli"][prov]
        in_orca = orca_id in listed if usable else None
        providers[prov] = {"installed": bool(path), "orca_listed": in_orca, "executable": exe,
                           "path": path, "orca_agent": orca_id,
                           "capabilities": P.describe(prov, bool(path), in_orca)}
    top = _cwd_top()
    custom, errors = _custom_adapters(top, home, env)
    cfg_paths = dict(zip(("global", "project"),
                         routing_config_paths(top, home, env, name="adapters.json")))
    custom_providers = {}
    for name, ad in custom.items():
        path = shutil.which(ad.executable, path=env.get("PATH", ""))
        in_orca = ad.orca_id in listed if usable else None
        custom_providers[name] = {"installed": bool(path), "orca_listed": in_orca,
                                  "executable": ad.executable, "path": path,
                                  "orca_agent": ad.orca_id, "source": ad.source,
                                  "config": _visible(str(cfg_paths[ad.source] or "")),
                                  "capabilities": P.describe(ad, bool(path), in_orca)}
    return {"schema": "agent-workflow/doctor", "version": DOCTOR_SCHEMA_VERSION,
            "orca": {"path": host["orca"], "agent_list_readable": listed is not None,
                     "capabilities": P.describe_orca(bool(host["orca"]), usable)},
            "providers": providers, "custom_providers": custom_providers,
            "adapter_errors": errors}


def cmd_doctor(args, env: dict, home: Path) -> int:
    report = _doctor_report(env, home)
    code = REFUSED if report["adapter_errors"] else OK
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return code

    def table(caps: dict) -> None:
        for c in wfgraph.providers.CAPABILITIES:
            print(f"  {c} {caps[c]['level']}: {caps[c]['note']}")

    orca = report["orca"]
    print(_visible(f"orca: {orca['path'] or 'not found on PATH (launches become manual)'}"))
    if orca["path"] and not orca["agent_list_readable"]:
        print("orca: `orca agent installed` failed, so launching is reported as manual")
    table(orca["capabilities"])
    for prov, info in report["providers"].items():
        local = info["path"] or f"{info['executable']} not on PATH"
        listed = {True: "orca lists it", False: "orca does not list it",
                  None: "no orca agent list"}[info["orca_listed"]]
        print(_visible(f"{prov}: {local}; {listed}"))
        table(info["capabilities"])
    for prov, info in report["custom_providers"].items():
        local = info["path"] or f"{info['executable']} not on PATH"
        listed = {True: "orca lists it", False: "orca does not list it",
                  None: "no orca agent list"}[info["orca_listed"]]
        print(_visible(f"{prov} (custom, {info['source']}): {local}; {listed}"))
        table(info["capabilities"])
    for err in report["adapter_errors"]:
        print(_visible(f"adapters: {err}"), file=sys.stderr)
    top = _cwd_top()
    if top:  # hooks are global-only: a repository's own file is never run, only noticed
        proj = routing_config_paths(top, home, env, name="hooks.json")[1]
        if os.path.lexists(proj):
            print(_visible(f"project hooks.json found at {proj}: not run (hooks are global-only)"))
    return code  # a missing CLI is a report, not a failure; an invalid adapters.json is


def _host_key(env: dict) -> str:
    """Which Orca host a launch went to, as a digest (a pairing code is a secret): a lost launch
    can only be retried on the host that took it."""
    raw = "\0".join(env.get(k, "") for k in ("ORCA_ENVIRONMENT", "ORCA_PAIRING_CODE"))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _launch_task(launch: dict, env: dict, retry_op: str | None = None) -> dict:
    """Run one launch and parse it; raise LaunchError on any failure. Orca's own error text
    and operation id are kept so a lost reply can be recovered with --retry-launch."""
    P = wfgraph.providers
    exe = shutil.which("orca", path=env.get("PATH", ""))
    if not exe:
        err = P.LaunchError("orca is not on PATH")
        err.not_started = True  # nothing ran, so the slot is given back
        raise err
    try:
        argv = [exe, *launch["cmd"][1:]] + (["--retry-launch", retry_op] if retry_op else [])
        done = subprocess.run(argv, env=env, capture_output=True,
                              timeout=LAUNCH_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise P.LaunchError(f"orca did not answer within {LAUNCH_TIMEOUT_SECONDS}s", ambiguous=True)
    except (OSError, ValueError) as exc:  # ValueError: NUL in an argument; nothing started
        err = P.LaunchError(f"could not run orca: {exc}")
        err.not_started = True
        raise err
    try:
        out = done.stdout.decode("utf-8")
    except UnicodeDecodeError:
        raise P.LaunchError("orca output is not valid UTF-8", ambiguous=True)
    if done.returncode != 0:
        unreadable = True  # a signal, a crash or an odd reply may follow a dispatch: unknown
        op = None
        try:
            doc = P.load_json(out)
            op = P.operation_id(doc)
            detail = P.error_detail(doc)
            unreadable = not P.clear_refusal(doc)  # only an explicit refusal is definite
            if done.returncode < 0:
                unreadable = True  # killed by a signal: no reply can be trusted
        except ValueError:
            detail = ''
        if not detail:
            tail = "".join(ch for ch in " ".join(done.stderr.decode("utf-8", errors="replace")
                                                 .split()) if ch.isprintable())[:200]
            detail = f": {tail}" if tail else ""
        raise P.LaunchError(f"orca exited with status {done.returncode}{detail}",
                            ambiguous=unreadable, operation_id=op)
    return P.parse_launch(out)


def _orca_installed(env: dict, selector: str | None = None) -> set | None:
    """Agent ids `orca agent installed --json` lists (it knows custom commands, disabled agents
    and, with a worktree selector, that workspace's SSH or WSL host), or None when that cannot
    be read, in which case nothing is refused on its account."""
    exe = shutil.which("orca", path=env.get("PATH", ""))
    if not exe:
        return None
    cmd = [exe, "agent", "installed"] + (["--worktree", selector] if selector else []) + ["--json"]
    try:
        done = subprocess.run(cmd, env=env, capture_output=True, timeout=LAUNCH_TIMEOUT_SECONDS)
        if done.returncode != 0:
            return None
        doc = wfgraph.providers.load_json(done.stdout.decode("utf-8"))
        if not isinstance(doc, dict) or doc.get("ok") is not True:
            return None
        agents = doc["result"]["agents"]
        if not isinstance(agents, list) or not all(
                isinstance(a, dict) and isinstance(a.get("id"), str) and a["id"] for a in agents):
            return None
        return {a["id"] for a in agents}
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return None


def _concurrent_pairs(data: dict, launchable: set, selector: dict) -> list[tuple[str, str]]:
    """Launchable task pairs on the same worktree where neither depends (transitively) on the
    other: they may run together. Only tasks sharing a selector are compared, and the ancestor
    walk is iterative, so neither many tasks nor a deep chain blows up."""
    groups: dict[str, list[str]] = {}
    for i in sorted(launchable):
        groups.setdefault(selector[i], []).append(i)
    groups = {k: v for k, v in groups.items() if len(v) > 1}
    if not groups:
        return []
    deps = {t["id"]: list(t.get("depends_on", [])) for t in data["tasks"]}
    order: dict[str, int] = {}  # a topological order (Kahn), iterative
    waiting = {i: len(set(d)) for i, d in deps.items()}
    users: dict[str, list[str]] = {i: [] for i in deps}
    for i, ds in deps.items():
        for d in set(ds):
            users[d].append(i)
    queue = sorted(i for i, n in waiting.items() if n == 0)
    while queue:
        node = queue.pop()
        order[node] = len(order)
        for u in users[node]:
            waiting[u] -= 1
            if waiting[u] == 0:
                queue.append(u)

    def depends_on(b: str, a: str) -> bool:
        seen, stack = set(), list(deps[b])
        while stack:
            node = stack.pop()
            if node == a:
                return True
            if node not in seen and order[node] > order[a]:  # a's descendants only
                seen.add(node)
                stack.extend(deps[node])
        return False

    # In topological order the tasks sharing a worktree are all serial (a chain) exactly
    # when each depends on the one before it, so only neighbours need checking: O(k) searches
    # of O(tasks) memory, never a stored ancestor set per task.
    out = []
    for ids in groups.values():
        ranked = sorted(ids, key=order.__getitem__)
        out += [(a, b) for a, b in zip(ranked, ranked[1:]) if not depends_on(b, a)]
    return out


class BadAnswers(Exception):
    """Repeated replies that were neither 'done' nor 'failed'."""


class AnswerTimeout(Exception):
    """No completion signal arrived within the task's `budget.max_minutes`."""


class _Lines:
    """Lines of one input stream read by a daemon thread, so a wait can time out without losing
    a line the thread already took. Started only for a task with a time limit; from then on
    every read of that stream goes through it."""

    def __init__(self, stream):
        import queue
        import threading
        self.stream, self.q = stream, queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        try:
            for line in iter(self.stream.readline, ""):
                self.q.put(line)
        except (OSError, ValueError):
            pass
        self.q.put("")

    def get(self, timeout: float | None) -> str:
        import queue
        try:
            line = self.q.get(timeout=timeout)
        except queue.Empty:
            raise AnswerTimeout()
        if not line:
            self.q.put("")  # end of input stays end of input
        return line


_READER: _Lines | None = None


def _read_line(timeout: float | None = None) -> str:
    """One line of stdin ('' at end of input); AnswerTimeout after `timeout` seconds."""
    global _READER
    if _READER is not None and _READER.stream is not sys.stdin:
        _READER = None  # another stream (a test, a new process image)
    if _READER is None and timeout is None:
        return sys.stdin.readline()
    if _READER is None:
        _READER = _Lines(sys.stdin)
    return _READER.get(timeout)


MAX_BAD_ANSWERS = 5  # unrecognised answers at one prompt before the task counts as failed


def _ask_completion(tid: str, ref: str | None, unsure: bool = False,
                    session: bool = True, limit: float | None = None) -> bool | None:
    """The manual completion signal: a line 'done' or 'failed' on stdin. None at end of input.
    After an unknown launch only 'failed' is accepted: nothing proves an agent exists, so it
    can never count as success. If it did run and finish, mark the task done in the graph
    file and rerun. `limit` (seconds) bounds the wait: AnswerTimeout. Five answers that are
    neither word end the prompt as 'failed' (invalid agent output is a failure, not a loop)."""
    ref = _visible(ref) if ref else ref
    if not ref:
        where = ""
    elif session:
        where = f" (reference {ref}; chats: `orca agent show {shlex.quote(ref)}`)"
    else:  # a terminal handle is not an Orca session id, so `agent show` cannot find it
        where = f" (terminal handle {ref})"
    what = "may have started" if unsure else "launched"
    words = ("failed",) if unsure else ("done", "failed")
    for _ in range(MAX_BAD_ANSWERS):
        print(f"{tid} {what}{where}. " + (
            "Check `orca agent list`, then type 'failed' to stop it blocking others (if the "
            "agent finished, mark the task done in the graph file and rerun):" if unsure else
            "Type 'done' (or 'done <commit>' for a task that commits) or 'failed' when it finishes:"), flush=True)
        line = _read_line(limit)
        if not line:
            return None
        word, _, rest = line.strip().lower().partition(" ")
        if word in words:  # 'done <sha>' also reports the commit the worker made
            return (rest.strip() or True) if word == "done" else False
    raise BadAnswers()


def _journal_selector(j: dict) -> str | None:
    """The checkout a journaled launch started in; a relative `path:` is read against the
    directory the launch started from."""
    sel = j.get("selector")
    if sel and sel.startswith("path:") and j.get("cwd"):
        p = Path(sel[5:]).expanduser()
        if not p.is_absolute():
            return "path:" + str(Path(j["cwd"]) / p)
    return sel


def _checkout_ident(selector: str, env: dict, cache: dict | None = None):
    """The Checkout (top, key, common git directory) a selector names, by the same strict
    identity an ownership lease records (git's toplevel, so a subdirectory selector meets its
    checkout); None when the selector cannot be resolved to a git checkout."""
    if cache is not None and selector in cache:
        return cache[selector]
    ident = None
    repo = _selector_repo(selector, env)
    if repo:
        try:
            ident = _checkout(repo)
        except ConfigRefused:
            raise
        except Refused:
            ident = None
    if cache is not None:
        cache[selector] = ident
    return ident


UNIDENTIFIED = "unidentified"  # the hold key of a checkout that could not be pinned


def _checkout_key(selector: str, env: dict, cache: dict | None = None) -> str:
    """Identity of the directory a selector names, for a dry run's comparison of tasks: device
    and inode, so symlink aliases and case variants meet; the selector itself when it cannot be
    resolved. Never used where a launch or a hold depends on identity: those use the pinned
    Checkout (_checkout_ident), the git toplevel a lease records."""
    if cache is not None and selector in cache:
        return cache[selector]
    repo = _selector_repo(selector, env)
    key = selector
    if repo:
        try:
            st = os.stat(repo)
            key = f"{st.st_dev}:{st.st_ino}"
        except OSError:
            key = str(Path(repo).resolve())
    if cache is not None:
        cache[selector] = key
    return key


def _head_of(selector: str, env: dict) -> str | None:
    cwd = _selector_repo(selector, env)
    return git(cwd, "rev-parse", "HEAD") if cwd else None


def _ask_review(tid: str, selector: str, agent: str, head: str | None,
                task: dict | None = None) -> dict | bool | None:
    """A high-risk task is complete only with recorded review evidence: a reviewer other than the
    task's own agent and the commit it reviewed (the toolkit cannot see the review itself, so a
    person relays it as `approved <reviewer> <sha>` or `rejected`). None at end of input.
    A graph task has no task record, so the suggested command carries its assignment as --scope."""
    scope = ""
    if task:
        text = "; ".join([task.get("objective", "")] + [f"acceptance: {a}" for a in task.get("acceptance", [])])
        scope = f" --base <base> --scope {shlex.quote(text)}"
    while True:
        where = f"from that worktree: aw review {tid} <agent>{_visible(scope)}" if scope else \
            f"aw review {tid} <agent> --worktree {_visible(shlex.quote(selector))}"  # a gated review refuses --worktree
        print(f"{tid} is high risk: run an independent review ({where}), then type 'approved <reviewer> <commit>' or "
              "'rejected':", flush=True)
        line = _read_line()
        if not line:
            return None
        word, *rest = line.strip().split()[:3] or [""]
        if word.lower() == "rejected":
            return False
        if word.lower() != "approved":
            continue
        reviewer, sha = (rest + ["", ""])[:2]
        if not reviewer or reviewer == agent:
            print(f"the reviewer must be an agent other than {_visible(agent)}")
        elif head and wfgraph.verify.check_commit(sha, head):
            print(f"the reviewed commit must be the branch head {head[:12]}")
        else:
            return {"reviewer": reviewer, "commit": sha or None}


def _log_evidence(path: Path, tid: str, entry: dict) -> None:
    """Append one entry to the evidence log, re-reading it first so an overlapping run's entries
    survive. Audit trail only: never used to skip or restore a task."""
    log = _read_budget_json(path, "evidence log")
    log = {k: v if isinstance(v, list) else [v] for k, v in log.items()}  # older logs held one entry
    log.setdefault(tid, []).append(entry)
    _write_budget_json(path, log)


def _findings_count(task: dict, cwd: Path) -> int | None:
    """The number of findings in an auditor's first output ({"findings": [...]}); None when the
    file is missing, unreadable or lacks the list (_audit_problems' rules)."""
    try:
        doc = json.loads((cwd / task["outputs"][0]).read_text(encoding="utf-8"))
    except (OSError, ValueError, IndexError, KeyError):
        return None
    found = doc.get("findings") if isinstance(doc, dict) else None
    return len(found) if isinstance(found, list) else None


def _audit_problems(task: dict, cwd: Path, peers: dict | None = None) -> list[str]:
    """An auditor's first output is its findings file ({"findings": [...]}), its optional second a
    verifier's verdicts ({finding id: {verifier: confirmed|refuted}}). Equivalent findings are
    merged; a P0/P1 finding that no independent verifier refuted fails the task. Only verdicts of
    tasks already done count, so a reporter's verifier must run before it (upstream of it)."""
    def load(rel):
        try:
            return json.loads((cwd / rel).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"{rel}: {exc}")
    try:
        doc = load(task["outputs"][0])
        found = doc.get("findings") if isinstance(doc, dict) else None
        if not isinstance(found, list):
            raise ValueError(f"{task['outputs'][0]}: needs a \"findings\" list (empty if none)")
        verdicts = load(task["outputs"][1]) if len(task["outputs"]) > 1 else {}
        reports = {task["id"]: found}
        clash: set = set()  # (finding, verifier) pairs two files gave different verdicts for
        for pid, (ptask, pcwd) in sorted((peers or {}).items()):
            try:
                pdoc = json.loads((pcwd / ptask["outputs"][0]).read_text(encoding="utf-8"))
                pv = (json.loads((pcwd / ptask["outputs"][1]).read_text(encoding="utf-8"))
                      if len(ptask["outputs"]) > 1 else {})
            except (OSError, ValueError, IndexError, KeyError):
                continue  # an unreadable peer report was that task's own failure
            if isinstance(pdoc, dict) and isinstance(pdoc.get("findings"), list):
                reports[pid] = pdoc["findings"]
            for fid, votes in (pv.items() if isinstance(pv, dict) else ()):  # a peer's verifiers count
                if isinstance(votes, dict) and isinstance(verdicts, dict):
                    mine = verdicts.get(fid) if isinstance(verdicts.get(fid), dict) else {}
                    clash |= {(fid, w) for w, v in votes.items() if w in mine and mine[w] != v}
                    verdicts[fid] = {**votes, **mine}
        merged = wfgraph.verify.merge_findings(reports)
    except ValueError as exc:
        return [f"audit report unusable: {exc}"]
    problems = []
    for f in merged:
        v = verdicts.get(f["id"], {}) if isinstance(verdicts, dict) else {}
        try:
            f = wfgraph.verify.reconcile(f, v if isinstance(v, dict) else {})
        except ValueError as exc:
            problems.append(f"finding {f['id']}: invalid verdict: {exc}")
            continue
        if any((f["id"], w) in clash for w in f["verdicts"]):  # a verifier contradicting itself is no evidence
            f = dict(f, status="unverified", conflict=True)
        print(f"  finding {f['id']} {f['severity']} {_visible(f['file'])}:{f['line']} "
              f"{f['status']}{' (conflict)' if f['conflict'] else ''}")
        if f["severity"] in ("P0", "P1") and f["status"] != "refuted":
            problems.append(f"{f['severity']} finding {f['id']} is {f['status']}")
    return problems


def _verify_done(task: dict, commit: str | None, selector: str, env: dict,
                 peers: dict | None = None) -> dict:
    """A worker's 'done' is a claim: check the worktree is clean, run the task's validation
    commands for real, compare the reported commit with HEAD (read before and after), and read an
    auditor's findings. Prints what was checked. Returns the evidence to record: {"ok", "commit",
    "checks" (real exit codes, also when they failed), "reasons"}."""
    tid = task["id"]

    def fail(why, head=None, checks=()):
        print(f"{tid}: not verified: {_visible(why)}")
        return {"ok": False, "commit": head, "checks": list(checks), "reasons": [why]}

    if not (commit or task.get("validation") or task.get("files") or task.get("outputs")):
        if _selector_repo(selector, env) is None:  # a vanished checkout vouches for nothing
            return fail(f"cannot verify: worktree {selector} not found")
        return {"ok": True, "commit": None, "checks": [], "reasons": []}

    cwd = _selector_repo(selector, env)
    head = git(cwd, "rev-parse", "HEAD") if cwd else None
    if cwd is None or not head:
        return fail(f"cannot verify: worktree {selector} not found")
    def status(genv):
        # the submodule check comes first: status of a populated submodule opens it, and git
        # would run a filter its own config names; dirty-only keeps git out of its files
        _refuse_populated_submodules(cwd, genv)
        r = _own_git(cwd, "status", "--porcelain", "--untracked-files=all",
                     "--ignore-submodules=dirty", env=genv)
        if r is None or r.returncode != 0:
            return None
        return os.fsdecode(r.stdout).strip()

    try:  # a checkout whose own config defines a filter is refused: status would run it
        genv = _own_git_env(cwd)
        dirty = status(genv)
    except Refused as exc:
        return fail(str(exc), head)
    if dirty is None:  # a failed status is not a clean tree
        return fail("cannot read the worktree's git status", head)
    if dirty:
        return fail("the worktree has uncommitted changes, so checks would not vouch for the "
                    "commit", head)
    res = wfgraph.verify.complete(task, {"success": True, "commit": commit}, head, cwd=cwd)
    checks = [{"argv": r["argv"], "exit_code": r["exit_code"]} for r in res["results"]]
    for r in res["results"]:
        print(f"  check {_visible(' '.join(r['argv']))}: exit {r['exit_code']}")
        if r["exit_code"] != 0 and r["output"]:
            print("    " + _visible(r["output"][-500:]).replace("\n", "\n    "))
    reasons = list(res["reasons"])
    if not reasons and task.get("role") == "auditor":
        reasons += _audit_problems(task, cwd, peers)
    if not reasons:
        try:  # the checks ran code in the checkout: its config may have gained a filter
            after = status(_own_git_env(cwd))
        except Refused as exc:
            reasons.append(str(exc))
        else:
            if git(cwd, "rev-parse", "HEAD") != head or after is None or after:
                reasons.append("the worktree changed while the checks ran")
    for why in reasons:
        print(f"{tid}: not verified: {_visible(why)}")
    return {"ok": not reasons, "commit": head, "checks": checks, "reasons": reasons}


def _verified_file(home: Path, env: dict, scope: str) -> Path:
    return state_dir(home, env) / "verified" / f"{scope}.json"


def _release_slot(ctx: dict, scope: str, ledger: dict) -> dict:
    """Drop the last launch from the ledger (written, and the in-memory copy) after a start that
    never reached orca."""
    launches = list(ledger.get("launches", []))
    if launches:
        _budget_release(ctx, scope, launches[-1])
        ledger = dict(ledger, launches=launches[:-1]) if launches[:-1] else {}
        for k in ("profile", "limits", "mode") if ledger else ():
            if k in ledger["launches"][-1]:
                ledger[k] = ledger["launches"][-1][k]
    return ledger


def _priority(data: dict, mode: str) -> dict | None:
    """Start order inside a batch under the budget modes that ration launches: checkers (0)
    before everything else (1). None in other modes, which keeps plain ID order."""
    if mode not in ("reserve", "protective"):
        return None
    return {t["id"]: 0 if _task_budget_role(t.get("role")) in wfbudget.CHECKERS
            else 1 for t in data["tasks"]}


def _reuse_route(t: dict, agent: str | None = None) -> tuple:
    """(agent, model, effort) a task would run with: what must match for a prompt cache to carry."""
    r = resolve_route(_role_kind(t.get("role")), t.get("provider"), t.get("model"),
                      t.get("effort"))
    return (agent or r["agent"], r["model"], r["effort"])


def _reuse_facts(task: dict, prior: dict | None, info: dict) -> dict:
    """The facts `wfgraph.pool.decide` needs, from what the run knows. `info`: launched (ids),
    status, sessions, skipped, held, timedout, unsure (ids), agent and spot ({id: agent or checkout
    key}) and log ([(id, checkout key)] in launch order). Context size is never known (Orca has no
    context inspection), and nothing here can resume a session: both come from the tables."""
    P = wfgraph.providers
    tid, pid = task["id"], prior["id"] if prior else None
    agent = info["agent"].get(tid)
    resume = (P.TABLE.get(info["agent"].get(pid) or "", {}).get("resume") or (None,))[0]
    key, pkey = info["spot"].get(tid), info["spot"].get(pid)
    between: list[str] = []
    if key and key == pkey and pid in info["launched"]:
        at = max(n for n, (i, _) in enumerate(info["log"]) if i == pid) if any(
            i == pid for i, _ in info["log"]) else -1
        between = [i for i, k in info["log"][at + 1:] if k == key and i not in (tid, pid)]
        between += [i for i in sorted(info["held"]) if info["spot"].get(i) == key
                    and i not in (tid, pid) and i not in between]
    return {"launched": pid in info["launched"], "status": info["status"].get(pid),
            "session": info["sessions"].get(pid), "skipped": pid in info["skipped"],
            "held": pid in info["held"], "timed_out": pid in info["timedout"],
            "unknown": pid in info["unsure"], "cli": info["agent"].get(pid),
            "resume_cli": resume, "resume_orca": P.ORCA_TABLE["resume"][0],
            "context_tokens": None,
            "route": {"prior": _reuse_route(prior, info["agent"].get(pid)) if prior else None,
                      "task": _reuse_route(task, agent)},
            "checkout": {"prior": pkey, "task": key, "between": between}}


def _reuse_line(tid: str, prior: str, decision: str, reasons: list[str]) -> str:
    if decision == "reuse":
        return f"{tid}: could reuse {prior}'s worker (decided only; a fresh worker is launched)"
    return f"{tid}: fresh worker: " + "; ".join(reasons)


def _launch_order(data: dict, concurrency: int, launches: dict,
                  priority: dict | None = None) -> list[str]:
    """The tasks in the order the scheduler starts them when every launch succeeds (the order a
    dry run prints), so the budget preflight spends slots exactly as the run will. `priority` is
    the run's (`_priority`)."""
    sched, order = wfgraph.Scheduler(data, concurrency, priority), []
    sched.propagate_blocked()
    while True:
        sched.bypass_false()  # a task whose static `when` is false never launches: no slot
        batch = sched.ready(set())
        if not batch:
            return order
        for tid in batch:
            sched.start(tid)
            order.append(tid)
        for tid in batch:
            sched.finish(tid, True)


def _static_skips(data: dict) -> set:
    """Ids of tasks whose `when` is statically false: they are skipped, never launched."""
    by_id = {t["id"]: t for t in data["tasks"]}
    return {i for i, t in by_id.items() if t.get("when") and wfgraph.conditions.static(t, by_id) is False}


def _workflow_target(data: dict, args, env: dict) -> Path | None:
    """The repository whose budget a workflow uses: the one --worktree points into, else the one
    its tasks' own worktrees (name:<task>) resolve to. Tasks in two repositories are refused."""
    if args.worktree:
        return _selector_repo(args.worktree, env, strict=args.apply)
    probe = wfgraph.Scheduler(data, 1)
    probe.propagate_blocked()
    roots, cache = {}, {}
    never = _static_skips(data)  # a task that never launches names no checkout
    for t in data["tasks"]:
        if probe.status[t["id"]] == "pending" and t["id"] not in never:
            found = _selector_repo(f"name:{worktree_name(t['id'])}", env, strict=args.apply,
                                   roots=cache)
            if found:
                roots[str(cache[found])] = found
    if len(roots) > 1:
        raise Refused("the tasks' worktrees are in different repositories ("
                      + ", ".join(sorted(roots)) + "), so one budget cannot apply; "
                      "run one workflow per repository")
    return next(iter(roots.values()), None)


def _may_retry(recover: dict | None, resumed: dict | None, data: dict, launches: dict,
               env: dict, changed: set | None = None) -> set:
    """Recovered tasks that may launch again: a known launch with attempts left. One whose launch
    is unknown, refused or out of attempts is only settled, never relaunched. A lost launch with an operation id may be replayed
    and then answered failed, so it counts."""
    tasks = {t["id"]: t for t in data["tasks"]}
    return {tid for tid, j in (recover or {}).items()
            if tid in launches and j.get("state") != "refused"
            and (j.get("state") == "launched"
                 or (j.get("operation_id") and j.get("cmd") and j.get("cwd") == str(Path.cwd())
                     and j.get("host") == _host_key(env)))  # replay only works from where it began
            and resumed["tasks"][tid]["attempts"] < wfgraph.graph.task_attempts(tasks[tid])
            or tid in (changed or ())}  # answered done, it reruns: its inputs moved since launch


def _task_bases(data: dict, args, env: dict, stored: dict | None = None) -> dict:
    """tid -> the checkout a task works in (its worktree selector, resolved by Orca), for hashing
    the files it declares. A task already launched keeps the selector it was launched with, even
    if --worktree changed since. A selector Orca cannot resolve is left out: the runner's
    directory."""
    out, seen = {}, {}
    for t in data["tasks"]:
        sel = args.worktree or f"name:{worktree_name(t['id'])}"
        if stored:
            sel = ((stored["tasks"].get(t["id"]) or {}).get("launch") or {}).get("selector") or sel
        if sel not in seen:
            seen[sel] = _selector_repo(sel, env)
        if seen[sel]:
            out[t["id"]] = seen[sel]
    return out


def _prior_launch(resumed: dict | None, tid: str) -> tuple[bool, str | None]:
    """(is this task a continuation, the provider of its last stored launch). Any earlier attempt
    or stored launch makes it one, also when a changed objective reset its attempt count."""
    e = ((resumed or {}).get("tasks") or {}).get(tid) or {}
    lj = e.get("launch") or {}
    cmd = lj.get("cmd")
    agent = None
    if isinstance(cmd, list) and "--agent" in cmd and cmd.index("--agent") + 1 < len(cmd):
        agent = cmd[cmd.index("--agent") + 1]
    if e.get("agent") in wfgraph.providers.PROVIDERS:  # kept apart from the journal, which
        agent = e["agent"]  # every new attempt clears
    return bool(e.get("attempts") or lj or agent), agent


def _run_real(data: dict, args, env: dict, home: Path, store=None, resumed: dict | None = None,
              recover: dict | None = None, bases: dict | None = None) -> int:
    scope = "wf-" + re.sub(r"\W", "_", Path(args.file).stem)[:30] + "-" + hashlib.sha256(
        str(Path(args.file).expanduser().resolve()).encode()).hexdigest()[:8]
    unknown = sorted(set(args.changed) - {t["id"] for t in data["tasks"]})
    if unknown:
        raise Refused("--changed names unknown task(s): " + ", ".join(map(repr, unknown)))
    if args.changed:  # the operator names the upstream tasks whose commits changed
        reset = set()
        for c in args.changed:  # one at a time: a changed task's dependents reset even if also named
            reset |= set(wfgraph.Scheduler(data, 1).invalidate([c]))
        for t in data["tasks"]:
            if t["id"] in reset:
                t["status"] = "pending"
        print("re-running dependents of " + ", ".join(sorted(args.changed)) + ": "
              + (", ".join(sorted(reset)) or "none"))
    policy_hooks = _policy_hooks(home, env)  # an invalid hooks.json refuses before any launch
    target = _workflow_target(data, args, env)  # a workflow aimed at another repo uses its budget
    ctx = _budget_ctx(args, env, home, target)
    ctx["scope"] = scope  # a workflow's measurements are kept under its own scope
    limit = ctx["eff"]["concurrency"]
    if args.concurrency is None:
        args.concurrency = limit
    elif args.concurrency > limit:
        raise Refused(f"budget: concurrency {limit} (enforced) is the {ctx['profile']} profile's "
                      f"limit; --concurrency {args.concurrency} needs a higher --profile")
    probe = wfgraph.Scheduler(data, args.concurrency)
    probe.propagate_blocked()  # tasks behind an already-failed dependency never launch
    by_id = {t["id"]: t for t in data["tasks"]}
    never = _static_skips(data)  # a static `when` that is false: never launched, no route or budget
    launchable = {i for i, st in probe.status.items() if st == "pending"} - never
    # only tasks that will launch are routed: a finished task's fields are never used
    # a resumed run's producers stay where they ran, whatever --worktree says now
    producers = {i: (e.get("launch") or {}).get("selector")
             for i, e in ((resumed or {}).get("tasks") or {}).items()}
    prior = {t["id"]: _prior_launch(resumed, t["id"]) for t in data["tasks"]}
    launches = {t["id"]: _task_launch(t, args.worktree, ctx, by_id=by_id, where=producers,
                                       continuation=prior[t["id"]][0], prior_agent=prior[t["id"]][1])
                for t in data["tasks"] if t["id"] in launchable}
    for t in data["tasks"]:  # a recovered task may be retried; if it cannot be routed any more
        if t["id"] in (recover or {}):  # (its provider was removed) it is still settled, not retried
            try:
                launches[t["id"]] = _task_launch(t, args.worktree, ctx, quiet=True, by_id=by_id,
                                                 where=producers, continuation=True,
                                                 prior_agent=prior[t["id"]][1])
            except Refused:
                pass
    selector = {i: launches[i]["cmd"][launches[i]["cmd"].index("--worktree") + 1] for i in launches}
    def sendable(c: str) -> bool:
        try:
            c.encode("utf-8")
        except UnicodeEncodeError:  # an unpaired surrogate cannot be printed or passed on
            return False
        return "\0" not in c

    bad = sorted(i for i, ln in launches.items() if not all(sendable(c) for c in ln["cmd"]))
    if bad:
        raise Refused("a launch argument contains a NUL byte or an unpaired surrogate, which "
                      "no process can receive: "
                      + ", ".join(bad) + "; nothing was launched")
    changed = set()
    if recover:
        now_fp = wfgraph.runstore.fingerprints(data, Path.cwd(), bases or {})
        changed = {i for i, j in recover.items()
                   if i in launches and j.get("state") == "launched" and j.get("inputs")
                   and j["inputs"] != now_fp[i]["inputs"]}
    key_cache: dict = {}
    ident_cache: dict = {}  # selector -> the Checkout it named when first resolved: one identity per run
    pinned: dict = {}  # tid -> the Checkout the preflight checked: the launch goes there
    candidates = launchable | _may_retry(recover, resumed, data, launches, env, changed)
    if args.apply:  # one identity per task, resolved once: the pair check, the holds and the launch use it
        for tid in sorted(candidates):
            ident = _checkout_ident(selector[tid], env, ident_cache)
            if ident:
                pinned[tid] = ident

    # a dry run only compares names; a run compares the pinned identities, and a task whose
    # checkout could not be pinned is not compared: it is failed, not launched, below
    spot_of = ({i: pinned[i].key for i in pinned} if args.apply else dict(selector))
    shared = [_visible(f"{a} and {b} ({selector[a]})")
              for a, b in (_concurrent_pairs(data, candidates & set(spot_of), spot_of)
                           if args.concurrency > 1 else [])]
    if shared:
        raise Refused("tasks that can run at the same time would share one worktree: "
                      + "; ".join(shared) + ". Give each its own worktree: use distinct task "
                      "IDs (21 and issue-21 both map to name:issue-21), drop --worktree, or "
                      "use --concurrency 1.")
    if args.apply:  # one writer per worktree: aw start/switch leases are honoured, one way only
        for tid in sorted(candidates):
            ident = pinned.get(tid)
            try:
                if ident:
                    _cross_task(home, env, ident.key, None, ident.common, ident.top)
                else:  # the checkout cannot be identified: any writer or unreadable record counts
                    _cross_task(home, env, None, None, unresolved=True)
            except Refused as exc:
                raise Refused(f"workflow task {_plain(tid)} would launch into a worktree that "
                              f"has an active writer: {exc}; nothing was launched") from None
    _budget_header(ctx, sorted({ln["agent"] for ln in launches.values()}), concurrency=True)
    ledger = _read_budget_json(_scope_file(home, env, scope), "budget ledger")
    sim = ledger
    warned: set = set()  # (provider, limit) pairs already warned about
    try:  # every first launch must fit before any starts, in the order they will run
        for a in sorted({ln["agent"] for ln in launches.values()}):
            _metered_check(ctx, a, warned)  # a gate refusal comes before anything launches
        resolved = dict(data, tasks=[dict(t, status="done") if t.get("status") == "running" else t
                                     for t in data["tasks"]])  # recovered before new launches
        for tid in _launch_order(resolved, args.concurrency, launches,
                                 _priority(resolved, ctx["mode"])):
            sim = _budget_check(ctx, scope, launches[tid]["role"], launches[tid]["agent"], tid,
                                record=False, ledger=sim)
    except wfbudget.BudgetError as exc:
        if not recover:
            raise Refused(f"budget: {exc}; nothing was launched")
        # a resumed run settles its running tasks first (they may fail and retry), so it cannot
        # know what will launch: each launch is still checked when it is reached
        print(f"note: budget: {exc}; launches that do not fit are refused when reached")
    if args.apply:
        if not shutil.which("orca", path=env.get("PATH", "")):
            raise Refused("'orca' is not on PATH; nothing was launched")
        missing = set()
        for sel in sorted({selector[i] for i in launchable}):  # each workspace's own host
            installed = _orca_installed(env, sel)
            if installed is not None:
                missing |= {launches[i]["agent"] for i in launchable
                            if selector[i] == sel and launches[i]["agent"] not in installed}
        if missing:
            raise Refused("orca does not list these agents as installed: "
                          + ", ".join(sorted(missing)) + "; nothing was launched")
    shown = (ctx["profile"], ctx["mode"], ctx["eff"])  # what the header printed last
    planned = 0
    unsure: set = set()
    held: dict = {}  # worktree selector -> task whose launch result is unknown
    stale: set = set()  # answered done though changed since launch: reruns on the next resume
    spots: dict = {}

    def spot(sel: str) -> str:  # the checkout a selector names: aliases (name:, id:) meet
        if sel not in spots:
            if args.apply:  # the identity pinned for this selector; none is UNIDENTIFIED
                try:
                    ident = _checkout_ident(sel, env, ident_cache)
                except ConfigRefused:  # refused for a launch already; here only a hold's key
                    ident = None
                spots[sel] = ident.key if ident else UNIDENTIFIED
            else:  # a dry run launches nothing: names and directories are enough
                spots[sel] = _checkout_key(sel, env, key_cache)
        return spots[sel]

    def holder(sel: str) -> str | None:
        """The task whose unknown launch holds the checkout `sel` names. A hold whose checkout
        could not be identified may be any checkout, so it holds them all."""
        return held.get(spot(sel)) or held.get(UNIDENTIFIED)
    sched = wfgraph.Scheduler(data, args.concurrency, _priority(data, ctx["mode"]))
    tasks = {t["id"]: t for t in data["tasks"]}
    stopped = False
    timedout: set = set()  # answered by the clock: never retried
    launched_in: dict = {}  # tid -> the resolved checkout this run launched it in
    refs: dict = {}  # tid -> the session reference its launch returned
    launch_log: list = []  # (tid, checkout key) in launch order, for the reuse decision
    worker_of: dict = {}  # tid -> {"decision", "reasons"} for a task that sets `reuse`
    tainted: list = []  # timed out: input is untagged, so a late reply could settle another task
    _read_budget_json(_verified_file(home, env, scope), "evidence log")  # refuse an unreadable log before launching
    state = (resumed or store.new(data)) if store else None
    if resumed:
        for tid, e in state["tasks"].items():
            if tid in sched.attempts:
                sched.attempts[tid] = e["attempts"]
    base = Path.cwd()
    if bases is None:
        bases = _task_bases(data, args, env) if store else {}
    if resumed:  # an unknown launch may still be editing its checkout, however it was settled
        for tid, e in state["tasks"].items():
            lj = e.get("launch") or {}
            if tid not in (recover or {}) and wfgraph.runstore.unstopped(e) \
                    and lj.get("selector"):
                held[spot(lj["selector"])] = tid
                sched.held.add(tid)

    def persist() -> None:  # the run state follows every scheduler change
        if store:
            store.record(state, sched.status, sched.attempts)

    ran: set = set()  # tasks an agent was launched for (this run or a recovered one)
    launched_at: dict = {}  # tid -> time of this run's launch, for the metrics event's duration
    why: dict = {}  # tid -> why the last failed attempt failed (verification, timeout, ...)
    commits: dict = {}  # tid -> the commit a verified claim covered

    def finish_task(tid: str, ok: bool, retry: bool = True, inputs: str | None = None) -> str:
        """Record an outcome; a completed task keeps the fingerprint a resume checks, and its
        checkpoint: the verified commit, recorded only now that the claim has passed. `inputs`
        is the digest the task was launched with, for one finished after a resume: its inputs
        may have been edited since, and the agent never saw those edits."""
        res = sched.finish(tid, ok, retry)
        if store and res == "done":
            fp = wfgraph.runstore.fingerprints(data, base, bases)[tid]
            launched = (state["tasks"][tid].get("launch") or {}).get("inputs")
            state["tasks"][tid].update(fp, inputs=inputs or launched or fp["inputs"])
            state["tasks"][tid]["checkpoint"] = {"commit": commits.get(tid)}
            state["tasks"][tid].pop("failure", None)
            state["tasks"][tid].pop("skipped", None)
        elif store and not ok:
            state["tasks"][tid]["failure"] = why.get(tid) or "the agent reported failed"
        persist()
        if args.apply and store and tid in ran and res in ("done", "failed"):
            _metrics_task_event(
                home, env, bases.get(tid), tid,
                (state["tasks"][tid].get("agent") or (launches.get(tid) or {}).get("agent") or ""),
                tasks[tid].get("role"), (launches.get(tid) or {}).get("pinned_model"), res,
                sched.attempts[tid],
                launched_at.get(tid))
        return res

    def findings_of(dep: str) -> int | None:
        """How many findings the auditor `dep` reported: 0 if it was skipped, None when unknown
        (a dry run, or a missing or unreadable file), which counts as holding."""
        if dep in sched.skipped:
            return 0
        if not args.apply or sched.status.get(dep) != "done" or not bases.get(dep):
            return None  # an unresolved checkout may not hold the report: never read another one
        return _findings_count(tasks[dep], Path(bases[dep]))

    def skip_task(tid: str, why_not: str) -> None:
        """Record a bypassed task: completed without an attempt, its inputs fingerprinted. The
        `skipped` key makes a later resume refuse the run. No launch, slot or metrics."""
        if store:
            fp = wfgraph.runstore.fingerprints(data, base, bases)[tid]
            entry = state["tasks"][tid]
            entry.pop("launch", None)
            entry.pop("failure", None)
            entry.update(fp, skipped=why_not, checkpoint={"commit": None})
        persist()
        print(f"{tid}: skipped ({why_not})")

    def control() -> str | None:
        """'paused' or 'cancelled' once a pause or cancel was asked for (also by another process,
        through the control file); None otherwise."""
        if not store:
            return None
        store.take_request(state)
        return wfgraph.runstore.control_of(state).get("state")

    def pause_run(reason: str) -> None:
        if store:
            with contextlib.suppress(wfgraph.runstore.RunStoreError):
                wfgraph.runstore.apply_control(state, "pause", reason)
            store.save(state)

    def unstop(tid: str, sel: str | None) -> None:
        """The task's agent may still be running: keep its checkout held, now and on resume, and
        stop asking, since untagged input could let a late reply settle another task."""
        timedout.add(tid)
        sel = sel or selector.get(tid)
        if sel:
            held[spot(sel)] = tid
            sched.held.add(tid)
        if store:
            state["tasks"][tid]["unstopped"] = True
        tainted.append(tid)

    def ask(tid: str, ref, unsure_t: bool, session: bool = True, sel: str | None = None):
        """_ask_completion with the task's own time limit. A task that outlives it fails without
        a retry: this toolkit cannot stop an agent, so it may still be editing the checkout
        (`sel` is the one it was launched in, when that is not today's routing)."""
        mins = (tasks[tid].get("budget") or {}).get("max_minutes")
        try:
            return _ask_completion(tid, ref, unsure_t, session, limit=mins * 60 if mins else None)
        except AnswerTimeout:
            print(f"{tid}: no answer within {mins} minute(s) (budget.max_minutes): counted as "
                  "failed and not retried; its agent may still be running, so its worktree "
                  "stays locked (check `orca agent list`)")
            why[tid] = f"timed out after {mins} minute(s)"
        except BadAnswers:
            print(f"{tid}: {MAX_BAD_ANSWERS} answers that were neither 'done' nor 'failed': "
                  "counted as failed and not retried; its agent may still be running, so its "
                  "worktree stays locked (check `orca agent list`)")
            why[tid] = "no valid answer"
        unstop(tid, sel)
        return False

    def unlaunched(tid: str, exc) -> None:
        """A budget refusal of a start that never launched: the task stays pending, exit 2."""
        sched.defer(tid)
        persist()
        left = sorted(t for t in sessions if t != tid)
        raise Refused(f"budget: {exc}; {_plain(tid)} was not launched"
                      + (f" (already launched, settle with {_resume_note(data, resumed)}: "
                         f"{', '.join(map(_plain, left))})" if left else ""))

    def journal(tid: str, **fields) -> None:
        if store:
            state["tasks"][tid].setdefault("launch", {}).update(fields)
            persist()

    def verify_claim(tid: str, ok, sel: str | None = None) -> bool | None:
        """A worker's `done` is a claim: check it (clean tree, validation, auditor findings,
        review of a high-risk task) and log the evidence. None when input ended at a review."""
        commit = ok if isinstance(ok, str) else None  # 'done <sha>' reports a commit
        ok, evidence = bool(ok), None
        if ok and not (sel or selector.get(tid)):
            print(f"{tid}: not verified: cannot tell which checkout it ran in")
            why[tid] = "verification failed: cannot tell which checkout it ran in"
            return False
        if ok:
            peers = {}
            if tasks[tid].get("role") == "auditor":  # reports of auditors that already passed
                for pid, pt in tasks.items():
                    if pid != tid and pt.get("role") == "auditor" and sched.status[pid] == "done" \
                            and pid not in sched.skipped:  # a skipped auditor has no report to count
                        pcwd = _selector_repo(args.worktree or f"name:{worktree_name(pid)}", env)
                        if pcwd:
                            peers[pid] = (pt, pcwd)
            evidence = _verify_done(tasks[tid], commit, sel or selector[tid], env, peers)
            ok = evidence["ok"]
            if not ok:
                why[tid] = "verification failed: " + "; ".join(evidence.get("reasons") or ["a check failed"])
        if ok:  # the evidence names the commit it covers
            evidence["commit"] = evidence.get("commit") or _head_of(sel or selector[tid], env)
            commits[tid] = evidence["commit"]
        if ok and wfgraph.verify.review_required(tasks[tid]):
            head0 = evidence.get("commit")  # read before the reviewer is asked
            if not head0:
                print(f"{tid}: not verified: cannot read the branch head, so a review "
                      "cannot name the commit it covers")
                evidence["ok"] = ok = False
                why[tid] = "cannot read the branch head to review"
                rev = False
            else:
                rev = _ask_review(tid, sel or selector[tid], (launches.get(tid) or {}).get("agent", "?"),
                                  head0, tasks[tid])
            if rev is None:
                if args.apply:  # the passed checks are real results: keep them
                    _log_evidence(_verified_file(home, env, scope), tid,
                                  dict(evidence, ok=False, review="no answer"))
                print("end of input: stopping; launched tasks are left running")
                return None
            ok = bool(rev)
            if not ok:
                why[tid] = "the review rejected it"
            if ok and head0 and _head_of(sel or selector[tid], env) != head0:
                print(f"{tid}: not verified: the branch moved during the review")
                why[tid] = "the branch moved during the review"
                ok = False
            if ok:
                evidence["review"] = rev
        if args.apply and evidence is not None:  # durable evidence, failed checks included
            _log_evidence(_verified_file(home, env, scope), tid, dict(evidence, ok=ok))
        return ok

    def _original_depth(j: dict, tid: str, ctx: dict) -> int:
        """The depth the lost launch was made at, not this shell's: from its journal, else its
        ledger entry; only a launch with neither takes the replaying shell's depth."""
        d = j.get("depth")
        if type(d) is int and d >= 1:
            return d
        try:
            led = _read_budget_json(_scope_file(home, env, scope), "budget ledger")
        except Refused:
            led = {}
        for e in reversed(led.get("launches") or []):
            if isinstance(e, dict) and e.get("task") == tid and type(e.get("depth")) is int:
                return e["depth"]
        return _budget_depth(ctx)[0]

    def recover_launches() -> bool:
        """Settle every task a resumed run found running. A launch whose reply was lost is
        re-issued with the operation id Orca named (same command, same directory); without an
        id nothing can be retried and a person says how it ended. True when input ended."""
        for tid in sorted(recover or {}):
            j = recover[tid]
            ref, session, unsure_t = j.get("reference"), j.get("session", True), j.get("state") != "launched"
            if j.get("state") != "refused":
                ran.add(tid)
            if j.get("state") == "refused":  # a definite refusal, saved before the crash: no agent
                print(f"{tid}: its launch was refused before the run stopped")
                print(f"{tid}: {finish_task(tid, False, retry=False)}")
                continue
            if unsure_t and j.get("operation_id") and j.get("cmd") and j.get("cwd") == str(base) \
                    and j.get("host") == _host_key(env):
                print(f"{tid}: re-issuing the lost launch with operation id {j['operation_id']}")
                try:
                    got = _launch_task({"cmd": j["cmd"]}, env, retry_op=j["operation_id"])
                    ref, session, unsure_t = got["reference"], bool(got["session_id"]), False
                    _record_session_depth(home, env, ref, _original_depth(j, tid, ctx))
                    journal(tid, state="launched", reference=ref, session=session)
                except wfgraph.providers.LaunchError as exc:
                    print(f"{tid}: retry failed: {exc}")
                    journal(tid, state="unknown", operation_id=j["operation_id"])  # keep the original
            elif unsure_t:
                print(f"{tid}: its launch result was never recorded"
                      + ("" if j.get("operation_id") else " and Orca named no operation id")
                      + ("" if j.get("cwd") in (None, str(base)) else
                         f" (it started in {_plain(j['cwd'])}, not here)")
                      + ("" if j.get("host") in (None, _host_key(env)) else
                         " (it started on another Orca host)")
                      + ": check `orca agent list`")
            if unsure_t:
                if j.get("selector"):
                    held[spot(j["selector"])] = tid  # an agent may still be editing this checkout
                sched.held.add(tid)
            ok = ask(tid, ref, unsure_t, session, _journal_selector(j))
            if ok is None:
                print("end of input: stopping; launched tasks are left running")
                return True
            if ok:  # even a task that can no longer be routed is verified, where it was launched
                ok = verify_claim(tid, ok, _journal_selector(j))
                if ok is None:
                    return True
            now_inputs = wfgraph.runstore.fingerprints(data, base, bases)[tid]["inputs"]
            if ok and tid not in launches and j.get("inputs") and j["inputs"] != now_inputs:
                print(f"{tid}: its definition changed after it was launched and it cannot be "
                      "routed any more; its work stands as launched, and the next resume refuses it")
                stale.add(tid)
            elif ok and j.get("inputs") and j["inputs"] != now_inputs and tid not in changed:
                # edited after the preflight: a rerun now was never checked against its siblings
                print(f"{tid}: its definition or inputs changed after it was launched; "
                      "it will run again on the next resume")
                stale.add(tid)
            elif ok and j.get("inputs") and j["inputs"] != now_inputs:
                # the agent worked from an older definition: its work stands as that, but this
                # task, as it is defined now, has not run
                print(f"{tid}: its definition or inputs changed after it was launched; "
                      "it will run again")
                sched.defer(tid)  # running -> pending through the scheduler's own bookkeeping
                sched.attempts[tid] = 0
                state["tasks"][tid].pop("launch", None)
                persist()
                continue
            print(f"{tid}: {finish_task(tid, ok, retry=not unsure_t and tid in launches and tid not in timedout, inputs=j.get('inputs'))}")
            if tainted:
                print("a task timed out, so a late reply could be taken for another task's: "
                      f"stopping; {_resume_note(data, resumed)} settles the rest")
                return True
            if control():
                print(f"run {control()}: the tasks not yet settled are left running")
                return True
        return False

    persist()
    if recover:
        stopped = recover_launches()
    while not stopped:
        if control():
            break
        if args.apply:  # a lowered concurrency limit applies to the next batch, not only the next task
            ctx = _budget_ctx(args, env, home, target)
            ctx["scope"] = scope
            sched.cap = min(args.concurrency, ctx["eff"]["concurrency"])
            sched.priority = _priority(data, ctx["mode"])  # the mode may have changed
        skip = {i for i in launches if held and holder(selector[i])}
        skip |= {i for i, t in tasks.items() if stale.intersection(t.get("depends_on", []))}  # never on stale work
        for tid, why_not in sched.bypass_false(findings_of, skip).items():
            skip_task(tid, why_not)  # a false `when`: settled, never launched
        batch = sched.ready(skip)
        if not batch:
            break
        sessions = {}
        isession = {}
        dry = []
        for tid in batch:
            if control():  # asked while this batch was starting: nothing more launches
                break
            sched.start(tid, skip)
            if store:
                state["tasks"][tid].pop("launch", None)  # a new attempt never inherits the last one's
            persist()
            ln = launches[tid]
            if args.apply:  # mode, limits and quotas may have changed since the preflight
                ctx = _budget_ctx(args, env, home, target)
                ctx["scope"] = scope
                if (ctx["profile"], ctx["mode"], ctx["eff"]) != shown:
                    print("budget limits changed during the run:")
                    _budget_header(ctx, sorted({l["agent"] for l in launches.values()}),
                                   concurrency=True)
                    shown = (ctx["profile"], ctx["mode"], ctx["eff"])
                busy = len(sched.running()) + len(sched.held - set(sched.running()))
                if busy > ctx["eff"]["concurrency"]:  # the limit dropped while this batch started
                    sched.defer(tid)
                    persist()
                    print(f"note: {tid} waits: concurrency is now {ctx['eff']['concurrency']}")
                    continue
                # a retry never changes provider: its workflow task has no handoff
                fresh = (ln if sched.attempts[tid] > 1 or prior[tid][0] else
                         _task_launch(tasks[tid], args.worktree, ctx, quiet=True, by_id=tasks,
                                      where=producers))
                if fresh["agent"] != ln["agent"]:
                    inst = _orca_installed(env, selector[tid])
                    if inst is not None and fresh["agent"] not in inst:
                        print(f"note: {tid} stays on {ln['agent']}: {fresh['agent']} is not "
                              "installed on that host")
                    else:
                        print(f"note: {tid} now goes to {fresh['agent']} (advisory quota "
                              f"changed since {ln['agent']} was chosen)")
                        ln = launches[tid] = fresh
            quota = ctx["usage"].get("providers", {}).get(ln["agent"])
            if store and args.apply and quota and wfbudget.quota_exhausted(quota, time.time()):
                reason = f"quota exhausted for {ln['agent']} ({quota.get('used')}/{quota.get('limit')} used)"
                print(f"{tid}: {reason}: pausing the run; raise the quota with `aw usage`, then "
                      f"{_resume_note(data, state)} (or cancel)")
                sched.defer(tid)
                persist()  # the deferred start is saved with the pause: no phantom launch
                pause_run(reason)
                break
            try:  # measurements may have been entered since the preflight: a gate stops the run
                _metered_check(ctx, ln["agent"], warned)
            except wfbudget.BudgetError as exc:  # nothing of this task started: it stays pending
                unlaunched(tid, exc)
            try:  # before the slot is reserved; no lock is held
                _pin = pinned.get(tid)
                _on_budget(ctx, home, env, not args.apply,
                           {"task": tid, "agent": ln["agent"],
                            "model": _cmd_opt(ln["cmd"], "--model"),
                            "effort": _cmd_opt(ln["cmd"], "--effort"), "role": ln["role"],
                            "worktree": f"path:{_pin.top}" if _pin else None,
                            "repo": _pin.top if _pin else str(base)},
                           _pin.top if _pin else str(base), policy_hooks)
            except Refused as exc:  # the task stays pending, as for a metered gate
                unlaunched(tid, exc)
            except BaseException:  # Ctrl-C in a hook: nothing launched, so pending, not running
                sched.defer(tid)
                persist()
                raise
            try:  # a retry (second attempt on) counts against the retry limit, keeps its role
                ledger = _budget_check(ctx, scope, ln["role"], ln["agent"], tid,
                                       record=args.apply, ledger=ledger,
                                       retry=sched.attempts[tid] > 1)
            except wfbudget.BudgetError as exc:
                if str(exc).startswith("max_depth"):  # a lowered cap is a refusal, not a task failure
                    unlaunched(tid, exc)
                print(f"{tid}: budget refused the launch: {exc}")
                why[tid] = f"budget refused the launch: {exc}"
                print(f"{tid}: {finish_task(tid, False, retry=False)}")
                persist()
                continue
            spot_key = (pinned[tid].key if tid in pinned else None) if args.apply else selector[tid]
            if "reuse" in tasks[tid]:  # decided, journaled and printed; the launch stays fresh
                prior_id = tasks[tid]["reuse"]
                keys = {i: (pinned[i].key if i in pinned else None) if args.apply else selector.get(i)
                        for i in set(selector) | set(pinned)}
                keys[tid] = spot_key
                decision, reasons = wfgraph.pool.decide(tasks[tid], tasks.get(prior_id), _reuse_facts(
                    tasks[tid], tasks.get(prior_id),
                    {"launched": set(ran), "status": dict(sched.status), "sessions": refs,
                     "skipped": set(sched.skipped), "held": set(sched.held),
                     "timedout": set(timedout), "unsure": set(unsure),
                     "agent": {i: launches[i]["agent"] for i in launches}, "spot": keys,
                     "log": launch_log}))
                worker_of[tid] = {"decision": decision, "reasons": reasons}
                print(_reuse_line(tid, prior_id, decision, reasons))
            launch_log.append((tid, spot_key))
            print("$ " + _visible(" ".join(shlex.quote(c) for c in ln["cmd"])))
            for note in ln["notes"]:
                print(f"  note: {note}")
            planned += 1
            if not args.apply:
                line = wfgraph.conditions.pending_findings(tasks[tid], tasks)
                if line:
                    print(f"{tid}: {line}")
                _run_policy("pre-launch", {}, home, env, True, None, hooks=policy_hooks)
                dry.append(tid)  # a dry run assumes success, after the whole batch has started
                continue
            # this attempt's checkout: the one the preflight pinned, launched into by path (the
            # selector may map elsewhere now). A task with none pinned has no identity to check
            # against the other tasks and writers, and a name is not one: it fails.
            pin = pinned.get(tid)
            changed_since = None
            if not pin:
                changed_since = ("its worktree could not be resolved to one git checkout, so it "
                                 "cannot be checked against other tasks and writers; not launched")
            else:  # the checkout the preflight checked, by path
                try:
                    if _checkout(pin.top) != pin:
                        changed_since = "worktree changed since the preflight; not launched"
                    else:
                        _cross_task(home, env, pin.key, None, pin.common, pin.top)
                except Refused as exc:
                    changed_since = (f"worktree changed since the preflight; not launched "
                                     f"({_visible(exc)})")
            if changed_since:
                print(f"{tid}: {changed_since}")
                ledger = _release_slot(ctx, scope, ledger)  # the slot was reserved above
                why[tid] = changed_since
                print(f"{tid}: {finish_task(tid, False, retry=False)}")
                continue
            try:  # before the journal entry and the launch; no lock is held here
                _run_policy("pre-launch",
                            {"task": tid, "agent": ln["agent"], "model": _cmd_opt(ln["cmd"], "--model"),
                             "effort": _cmd_opt(ln["cmd"], "--effort"), "role": ln["role"],
                             "worktree": f"path:{pin.top}", "repo": pin.top},
                            home, env, False, pin.top, hooks=policy_hooks)
            except Refused as exc:
                print(f"{tid}: {exc}")
                ledger = _release_slot(ctx, scope, ledger)  # the slot was reserved above
                why[tid] = str(exc)
                print(f"{tid}: {finish_task(tid, False, retry=False)}")
                continue
            except BaseException:  # Ctrl-C: the hook's group is killed; give the slot back, and
                ledger = _release_slot(ctx, scope, ledger)  # take the start back: nothing launched
                sched.defer(tid)
                persist()
                raise
            i = ln["cmd"].index("--worktree") + 1
            ln = launches[tid] = dict(ln, cmd=[*ln["cmd"][:i], f"path:{pin.top}",
                                               *ln["cmd"][i + 1:]])
            bases[tid] = pin.top
            launched_in[tid] = f"path:{Path(pin.top).resolve()}"
            if store:  # the provider outlives the journal: a retry, pause or resume stays on it
                state["tasks"][tid]["agent"] = ln["agent"]
            ran.add(tid)
            launched_at[tid] = time.time()
            journal(tid, state="launching", cmd=ln["cmd"], selector=launched_in[tid],
                    cwd=str(base), depth=_budget_depth(ctx)[0],
                    host=_host_key(env), attempt=sched.attempts[tid], operation_id=None,
                    reference=None, inputs=(wfgraph.runstore.fingerprints(data, base, bases)[tid]["inputs"]
                                            if store else None),
                    **({"worker": worker_of[tid]} if tid in worker_of else {}))
            try:
                got = _launch_task(ln, env)
                sessions[tid] = refs[tid] = got["reference"]
                isession[tid] = bool(got["session_id"])
                _record_session_depth(home, env, got["reference"], _budget_depth(ctx)[0])
                journal(tid, state="launched", reference=got["reference"], session=isession[tid])
                if got["prompt"] == "unconfirmed":
                    print(f"{tid}: warning: orca could not confirm the prompt was delivered; "
                          "check the agent")
            except wfgraph.providers.LaunchError as exc:
                journal(tid, state="unknown" if exc.ambiguous else "refused",
                        operation_id=exc.operation_id)
                if exc.ambiguous:
                    # an agent may be running: keep the task's slot and worktree until a person
                    # says how it ended (check `orca agent list`); never launch it again
                    print(f"{tid}: launch result unknown: {_visible(exc)}")
                    sessions[tid] = None
                    unsure.add(tid)
                    held[spot(selector[tid])] = tid  # an agent may still be editing this checkout
                    sched.held.add(tid)
                else:
                    print(f"{tid}: launch failed: {_visible(exc)}")
                    ran.discard(tid)  # a refused launch ran nothing
                    if getattr(exc, "not_started", False):  # orca never ran: give the slot back
                        ledger = _release_slot(ctx, scope, ledger)
                    why[tid] = f"launch refused: {_visible(exc)}"
                    print(f"{tid}: {finish_task(tid, False, retry=False)}")
        for tid in dry:
            sched.finish(tid, True)
        for tid in sorted(sessions):
            ok = ask(tid, sessions[tid], tid in unsure, isession.get(tid, True))
            if ok is None:
                print("end of input: stopping; launched tasks are left running")
                stopped = True
                break
            ok = verify_claim(tid, ok, launched_in.get(tid))  # where it ran, not today's mapping
            if ok is None:
                stopped = True
                break
            print(f"{tid}: {finish_task(tid, ok, retry=tid not in unsure and tid not in timedout)}")
            if tainted:  # a late reply to the timed-out task must not settle another one
                left = [t for t in sorted(sessions) if t > tid]
                print("a task timed out, so a late 'done' could be taken for another task's: "
                      "stopping" + (f"; left running, not asked about: {', '.join(left)}" if left else "")
                      + f". {_resume_note(data, state)} settles them")
                stopped = True
                break
            if control():  # the tasks not yet asked about stay `running`; a resume settles them
                left = [t for t in sorted(sessions) if t > tid]
                if left:
                    print(f"run {control()}: left running, not asked about: " + ", ".join(left))
                stopped = True
                break
            # `failed` stops the task blocking others, but an unknown launch may still be
            # running: its worktree stays locked and its slot counted for the rest of the run
    if store and args.apply:
        control()  # a request that arrived during the last wait is applied, not left queued
    sched.propagate_blocked()
    persist()
    stuck = sorted(i for i in launches if sched.status[i] == "pending" and held
                   and holder(selector[i]))
    if stuck:
        print("not launched (worktree held by an unknown launch: "
              + ", ".join(sorted({_visible(f"{selector[i]} by {holder(selector[i])}") for i in stuck}))
              + "): " + ", ".join(stuck))
    late = sorted(i for i in launches if sched.status[i] == "pending"
                  and stale.intersection(tasks[i].get("depends_on", [])))
    if late:
        print("not launched (a dependency changed since its launch and runs again on the next "
              "resume: " + ", ".join(sorted(stale)) + "): " + ", ".join(late))
    if not args.apply:
        print("Dry run: nothing launched. Add --apply to launch (worktrees must exist; "
              "see aw start).")
    status = dict(sched.status)
    blocked = sorted(i for i, st in status.items() if st == "blocked")
    if blocked:
        print("blocked (a dependency failed, never started): " + ", ".join(blocked))
    counts = {k: sum(1 for v in status.values() if v == k) for k in wfgraph.STATUSES}
    if not args.apply:
        print(f"plan: {planned} launches in dependency order, {len(blocked)} blocked")
        return OK
    print("run: " + ", ".join(f"{n} {k}" for k, n in counts.items() if n))
    ctl = wfgraph.runstore.control_of(state)
    if ctl.get("state") == "paused":
        print("run paused" + (f" ({_visible(ctl['reason'])})" if ctl.get("reason") else "")
              + (f": `aw workflow resume {_plain(args.file)} --apply` continues; tasks left "
                 "running are settled first" if not _conditional(data, state) else
                 ": resume is refused for a graph with `when` (see its refusal for how to start over)"))
        return CHANGES
    if ctl.get("state") == "cancelled":
        gone = sum(t["status"] == "cancelled" for t in state["tasks"].values())
        left = sorted(i for i, t in state["tasks"].items() if t["status"] == "running")
        print(f"run cancelled: {gone} task(s) cancelled"
              + (f"; still running (an agent may be behind them; check `orca agent list`): "
                 + ", ".join(map(_plain, left)) if left else ""))
        return CHANGES
    return OK if all(v == "done" for v in status.values()) else CHANGES


def cmd_plan(args, env: dict, home: Path) -> int:
    args.apply, args.mock = False, False
    return cmd_run(args, env, home)


def _conditional(data: dict, stored: dict | None = None) -> bool:
    """A graph with a `when` task, or a stored run with a `skipped` key (present, whatever its
    value, also after the `when` was removed): resume does not support it (#113)."""
    return any(t.get("when") for t in data["tasks"]) or any(
        "skipped" in (e or {}) for e in ((stored or {}).get("tasks") or {}).values())


def _resume_note(data: dict, stored: dict | None = None) -> str:
    """What to tell the user about resuming: it is refused for a conditional graph."""
    return ("`aw workflow resume` is refused for a graph with `when`; see its refusal for how to "
            "start over" if _conditional(data, stored) else "`aw workflow resume` continues")


def _refuse_resume_of_conditional(data: dict, stored: dict, file, state_path) -> None:
    """Resume does not support `when`: a skip is decided against the state of the run, which a
    resume cannot rebuild (#113). Covers a stored skip whose `when` was removed since."""
    if _conditional(data, stored):
        raise Refused(
            f"cannot resume {_plain(file)}: the graph has a task with `when`, or the stored run "
            "has a skipped task, and resume does not support conditional graphs. To start over: "
            f"cancel the run (`aw workflow cancel {_plain(file)} --apply`), wait for the runner "
            "to exit, confirm that every agent the old run launched has stopped (`orca agent "
            "list` alone does not stop a writer), and only then move the stale state file "
            f"{_plain(state_path)} aside (rename it, do not delete it) and run again without "
            "--resume; finished tasks run again. A run that finished needs no cancel or move. "
            "If you are unsure an agent has stopped, keep the file and do not restart")


def cmd_run(args, env: dict, home: Path) -> int:
    if args.mock and args.apply:
        raise Refused("--mock and --apply cannot be combined")
    data = _load_workflow(args)
    if args.concurrency is not None and args.concurrency < 1:
        raise Refused("--concurrency must be at least 1")
    if args.mock and getattr(args, "resume", False):
        raise Refused("--mock and --resume cannot be combined")
    if args.mock:
        args.concurrency = args.concurrency or DEFAULT_CONCURRENCY
    if not args.mock:
        if args.fail:
            raise Refused("--fail only applies to --mock")
        if not args.apply:
            if getattr(args, "resume", False):
                raise Refused("--resume needs --apply")
            return _run_real(data, args, env, home)
        identity = wfgraph.runstore.file_identity(Path(args.file))
        if identity is None:
            raise Refused(f"cannot identify {_plain(args.file)} for the run lock (moved or "
                          "removed since it was read?)")
        store = wfgraph.runstore.RunStore(state_dir(home, env) / "runs",
                                          wfgraph.runstore.run_id(Path(args.file)), atomic_write,
                                          identity)
        try:
            with store.lock():
                stored = store.load()
                R = wfgraph.runstore
                if stored is not None and args.resume:
                    # before take_request, which saves: a refusal leaves the state file untouched
                    _refuse_resume_of_conditional(data, stored, args.file, store.path)
                if stored is not None:
                    store.take_request(stored)  # a request a crashed live run never applied
                    if getattr(args, "clear_pause", False) and R.clear_pause(stored):
                        # not saved here: the run's first save carries it, so a resume refused
                        # before it starts (budget, routing) keeps the pause on disk
                        print("run: pause lifted")
                ctl = R.control_of(stored).get("state")
                if ctl == "paused":
                    if _conditional(data, stored):
                        _refuse_resume_of_conditional(data, stored, args.file, store.path)
                    raise Refused(f"the run is paused; `aw workflow resume {_plain(args.file)} "
                                  "--apply` lifts the pause and continues")
                if not args.resume:
                    R.refuse_unfinished(stored, store.path)  # a cancelled run may start over
                    return _run_real(data, args, env, home, store)
                if stored is None:
                    raise Refused(f"nothing to resume: no run state for {_plain(args.file)}")
                if ctl == "cancelled":
                    raise Refused("the run was cancelled and cannot be resumed; run without "
                                  "--resume to start a new one (check `orca agent list` for "
                                  "tasks it left running)")
                bases = _task_bases(data, args, env, stored)
                lost = {tid for tid, e in stored["tasks"].items()
                        if e.get("status") == "completed"
                        and isinstance(e.get("checkpoint"), dict)
                        and not (tid in bases
                                 and (not e["checkpoint"].get("commit")
                                      or _commit_in(e["checkpoint"]["commit"], bases[tid])))}
                for tid in sorted(lost):
                    commit = stored["tasks"][tid]["checkpoint"].get("commit")
                    print(f"{_plain(tid)}: " + (
                        f"its checkpoint commit {commit[:12]} is not in its checkout any more"
                        if commit else "its checkout is gone, so its checkpoint cannot be verified")
                          + ": it runs again")
                status, recover = R.reconcile(stored, data, Path.cwd(), bases, lost)
                seeded = dict(data, tasks=[dict(t, status=status[t["id"]]) for t in data["tasks"]])
                return _run_real(seeded, args, env, home, store, stored, recover, bases)
        except wfgraph.runstore.RunStoreError as exc:
            raise Refused(str(exc))
    if args.changed:
        raise Refused("--changed does not apply to --mock")
    ids = {t["id"] for t in data["tasks"]}
    unknown = sorted(set(args.fail) - ids)
    if unknown:
        raise Refused("--fail names unknown task(s): " + ", ".join(u if u.isprintable() else repr(u) for u in unknown))
    def mock_facts(task, prior, info):  # nothing launches in a mock: no session is known
        agents = {i: _reuse_route(t)[0] for i, t in ((t["id"], t) for t in data["tasks"])}
        sel = {t["id"]: args.worktree or f"name:{worktree_name(t['id'])}" for t in data["tasks"]}
        return _reuse_facts(task, prior, {
            "launched": info["launched"], "status": info["status"], "sessions": {},
            "skipped": info["skipped"], "held": set(), "timedout": set(), "unsure": set(),
            "agent": agents, "spot": sel,
            "log": [(i, sel[i]) for i in info["log"]]})
    result = wfgraph.run_mock(data, args.concurrency, frozenset(args.fail), mock_facts)
    by_id_mock = {t["id"]: t for t in data["tasks"]}
    shown = {"pending": "retry"}  # a failed attempt with attempts left goes back to pending
    for n, rnd in enumerate(result["rounds"], 1):
        print(f"round {n}: " + ", ".join(
            [f"{i} skipped" for i in rnd.get("skipped", ())]
            + [f"{i} {shown.get(rnd['results'][i], rnd['results'][i])}" for i in rnd["start"]]))
        for i, (decision, reasons) in sorted(rnd.get("workers", {}).items()):
            print(_reuse_line(i, by_id_mock[i]["reuse"], decision, reasons))
    by_id = {t["id"]: t for t in data["tasks"]}
    for i in sorted(result["status"]):
        if result["status"][i] == "done" and i not in result.get("skipped", ()):
            line = wfgraph.conditions.pending_findings(by_id[i], by_id)
            if line:
                print(f"{i}: {line}")
    status = result["status"]
    blocked = sorted(i for i, st in status.items() if st == "blocked")
    if blocked:
        print("blocked (a dependency failed, never started): " + ", ".join(blocked))
    counts = {k: sum(1 for v in status.values() if v == k) for k in wfgraph.STATUSES}
    print("mock run: " + ", ".join(f"{n} {k}" for k, n in counts.items() if n)
          + (f" ({len(result['skipped'])} skipped)" if result.get("skipped") else ""))
    return OK if all(v == "done" for v in status.values()) else CHANGES


def _commit_in(commit: str, cwd: Path) -> bool:
    """True when `commit` is an ancestor of (or equal to) HEAD in `cwd`; an unreadable answer
    counts as no, because a checkpoint nobody can verify proves nothing."""
    try:
        done = subprocess.run(["git", "-C", str(cwd), "merge-base", "--is-ancestor", commit,
                               "HEAD"], capture_output=True, timeout=30, env=_local_git_env())
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _control_store(args, home: Path, env: dict):
    R = wfgraph.runstore
    return R.RunStore(state_dir(home, env) / "runs", R.run_id(Path(args.file)), atomic_write)


def cmd_control(args, env: dict, home: Path, kind: str) -> int:
    """pause or cancel a workflow's stored run (dry run without --apply). With no live runner
    the state is edited under the run lock; with one, a control request is written for it to
    apply at its next check (between tasks and before each launch). Either way, repeating the
    command changes nothing."""
    R = wfgraph.runstore
    store = _control_store(args, home, env)
    done = {"pause": "paused", "cancel": "cancelled"}[kind]
    reason = args.reason or ""
    try:
        if not store.path.exists():  # nothing to lock: a refused command writes nothing
            raise Refused(f"no run state for {_plain(args.file)}")
        try:
            with store.lock():
                doc = store.load()
                if doc is None:
                    raise Refused(f"no run state for {_plain(args.file)}")
                if args.apply:
                    store.take_request(doc)  # a dry run must not consume a queued request
                try:
                    changed = R.apply_control(doc, kind, reason)
                except R.RunStoreError as exc:
                    raise Refused(str(exc))
                if not changed:
                    print(f"run already {done}")
                    return OK
                if not args.apply:
                    print(f"Dry run: would mark the run {done}"
                          + (f" and cancel {sum(t['status'] == 'cancelled' for t in doc['tasks'].values())} task(s)"
                             if kind == "cancel" else "") + ". Add --apply.")
                    return CHANGES
                store.save(doc)
        except R.RunLocked:
            doc = store.load()  # state is written atomically, so a read is safe
            if doc is None:
                raise Refused(f"no run state for {_plain(args.file)}")
            try:
                R.apply_control(doc, kind, reason)  # only to refuse what could not apply
            except R.RunStoreError as exc:
                raise Refused(str(exc))
            if not args.apply:
                print(f"Dry run: a runner is live; would ask it to {kind}. Add --apply.")
                return CHANGES
            store.request(kind, reason)
            print(f"a runner is live: {kind} requested; it applies at the runner's next check "
                  "(after the task it is waiting on is answered)")
            return OK
    except R.RunStoreError as exc:
        raise Refused(str(exc))
    if kind == "cancel":
        left = sorted(i for i, t in doc["tasks"].items() if t["status"] == "running")
        print("run cancelled" + (f"; still running (an agent may be behind them; check "
                                 f"`orca agent list`): {', '.join(map(_plain, left))}"
                                 if left else ""))
    else:
        print("run paused: `aw workflow resume FILE --apply` continues it (refused for a graph "
              "with `when`)")
    return OK


def cmd_resume(args, env: dict, home: Path) -> int:
    """Lift a pause and continue the stored run: `run --apply --resume` after clearing it."""
    args.mock, args.fail, args.resume, args.clear_pause = False, [], True, True
    if not args.apply:
        store = _control_store(args, home, env)
        try:
            doc = store.load()
        except wfgraph.runstore.RunStoreError as exc:
            raise Refused(str(exc))
        if doc is None:
            raise Refused(f"nothing to resume: no run state for {_plain(args.file)}")
        state = wfgraph.runstore.control_of(doc).get("state")
        if state == "cancelled":
            raise Refused("the run was cancelled and cannot be resumed")
        _refuse_resume_of_conditional(_load_workflow(args), doc, args.file, store.path)
        print("Dry run: would " + ("lift the pause and " if state == "paused" else "")
              + "continue the stored run. Add --apply.")
        return CHANGES
    return cmd_run(args, env, home)


def cmd_status(args, env: dict, home: Path) -> int:
    """Print the stored state of a workflow's last applied run; writes nothing."""
    R = wfgraph.runstore
    store = R.RunStore(state_dir(home, env) / "runs", R.run_id(Path(args.file)), atomic_write)
    try:
        doc = store.load()
    except R.RunStoreError as exc:
        raise Refused(str(exc))
    if doc is None:
        print(f"no run state for {_plain(args.file)}")
        return CHANGES
    for tid in sorted(doc["tasks"]):
        t = doc["tasks"][tid]
        print(f"{_plain(tid)}: {t['status']}{' (skipped)' if t.get('skipped') else ''}"
              f" (attempts {t['attempts']}"
              + (", removed from the workflow)" if t.get("removed") else ")")
              + (f"; last failure: {_visible(t['failure'])}"
                 if t.get("failure") and t["status"] != "completed" else "")
              + (f"; checkpoint {t['checkpoint']['commit'][:12]}"
                 if isinstance(t.get("checkpoint"), dict) and t["checkpoint"].get("commit")
                 else ""))
    print("run: " + ", ".join(f"{n} {k}" for k, n in R.summary(doc).items()))
    ctl = R.control_of(doc)
    if ctl:
        print(f"run is {ctl['state']}" + (f": {_visible(ctl['reason'])}" if ctl.get("reason")
                                          else ""))
    pending = store.peek_request()
    if pending:
        print(f"a {pending['request']} request is waiting for the runner")
    return OK if all(t["status"] == "completed" for t in doc["tasks"].values()
                     if not t.get("removed")) else CHANGES


STARTER_TEMPLATE = {"version": 1, "max_launches": 3, "tasks": [
    {"id": "build", "objective": "Describe the work here", "role": "implementer",
     "files": ["src/example.py"], "acceptance": ["Say how to tell it is done"]}]}


def cmd_templates(args, env: dict, home: Path) -> int:
    """Workflow templates (#68): list, show, new (scaffold), use (install as a workflow file)."""
    act = args.action or "list"
    usage = "usage: aw workflow templates [list | show NAME | new NAME [--from FILE] | use NAME OUT]"
    top = _scaffold_top(args) if act == "new" else None  # new validates against its target repo
    rl, tl = _catalog_layers("roles", top), _catalog_layers("workflows", top)
    want = {"list": 0, "show": 1, "new": 1, "use": 2}
    if act not in want or len(args.rest) != want[act]:
        raise Refused(usage)
    if act == "list":
        for t in wfcatalog.list_templates(tl, rl):
            exp = wfgraph.expand.expand(t["data"])
            print(f"{t['name']}: {len(exp['tasks'])} tasks, {wfgraph.planned_launches(exp)} "
                  f"planned launches (from: {t['source']})")
            for src, path in t["shadows"]:
                print(f"  shadows {src}: {_visible(str(path))}")
        return OK
    name = wfcatalog.check_name(args.rest[0], "template name")
    if act == "show":
        t = wfcatalog.lookup_template(name, tl, rl)
        print(f"source: {t['source']}, {_visible(str(t['path']))}")
        print(json.dumps(t["data"], indent=2))
        return OK
    if act == "use":
        text = wfcatalog.lookup_template(name, tl, rl)["text"].encode("utf-8")
        out = Path(args.rest[1]).expanduser()
        old, _ = _installed_file(out)  # no symlink, regular file, no extra hard links
        if old == text:
            print(f"{_visible(str(out))} is already up to date")
            return OK
        if old is not None:
            raise Refused(f"{_visible(str(out))} already exists; choose another path")
        print(f"would create: {_visible(str(out))} (template {name})")
        if not args.apply:
            print("Dry run: nothing written. Add --apply.")
            return CHANGES
        change = {"name": "workflow", "path": out, "old": None, "new": text,
                  "mode": 0o666 & ~current_umask(), "prune": _highest_missing(out.parent)}
        bdir = write_with_backup([change], home, env, f"workflow templates use {name}")
        print(f"backup: {bdir.name} (undo with: restore {bdir.name} --apply)")
        return OK
    if args.from_file:
        text = wfcatalog.read_definition(Path(args.from_file).expanduser(),
                                         wfcatalog.TEMPLATE_MAX_BYTES)
        if text is None:
            raise Refused(f"{_visible(args.from_file)}: no such file")
    else:
        text = json.dumps(STARTER_TEMPLATE, indent=2) + "\n"
    source, _ = _scaffold_dir("workflows", args, home, env)
    wfcatalog.find_template(name, tl, rl, override=(source, text))  # as discovery would load it
    return _scaffold("workflows", name, text.encode("utf-8"), args, env, home,
                     f"workflow templates new {name}")


def cmd_workflow(args, env: dict, home: Path) -> int:
    if hasattr(sys.stdout, "reconfigure") and getattr(sys.stdout, "errors", "") == "strict":
        # a name the terminal cannot encode must not crash; only this command, and only when
        # the caller set no policy of its own
        sys.stdout.reconfigure(errors="backslashreplace")
    return {"validate": cmd_validate, "run": cmd_run, "plan": cmd_plan, "templates": cmd_templates,
            "status": cmd_status, "resume": cmd_resume,
            "pause": lambda a, e, h: cmd_control(a, e, h, "pause"),
            "cancel": lambda a, e, h: cmd_control(a, e, h, "cancel")}[args.wf_cmd](args, env, home)


class _AwParser(argparse.ArgumentParser):
    """Options added after the first release are matched by their full name only, so an
    abbreviation that was unique before (`route --a`, `start --pr`) stays unique."""
    exact_only: frozenset = frozenset()
    quiet = False  # metrics and report: a parse error never repeats anything the user typed

    def error(self, message):
        if not self.quiet:
            super().error(message)
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: invalid arguments (values are not shown; see --help)\n")

    def _get_option_tuples(self, option_string):
        return [t for t in super()._get_option_tuples(option_string)
                if t[1] not in self.exact_only]


def build_parser() -> argparse.ArgumentParser:
    ap = _AwParser(prog="workflow.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--version", action="version", version=TOOLKIT_VERSION)
    sub = ap.add_subparsers(dest="cmd", required=True)
    ap.subparser_for = lambda name: sub.choices[name]

    def common(p, targets=True):
        p.add_argument("--home", help="home directory to use (default: $HOME)")
        if targets:
            p.add_argument("--targets", help="comma list of claude,codex,antigravity,gemini "
                                             "(default: CLIs found on PATH)")
            p.add_argument("--gemini-file", help="explicit global file for antigravity/gemini "
                                                 "(default ~/.gemini/GEMINI.md)")
        return p

    for name, hlp in (("plan-global", "preview install-global (never writes)"),
                      ("install-global", "add or update the global rules block and skills"),
                      ("uninstall-global", "remove only the global rules block and skills")):
        p = common(sub.add_parser(name, help=hlp))
        p.add_argument("--follow-symlinks", action="store_true",
                       help="edit the file a symlinked target points to")
        p.add_argument("--force-modified", action="store_true",
                       help="replace or remove a block that was edited by hand")
        p.add_argument("--skip-skills", action="store_true",
                       help="leave the user-level skill directories alone")
        if name != "plan-global":
            p.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    p = common(sub.add_parser("check-global", help="report status of the global block and "
                                                   "skills per target"))
    p.add_argument("--skip-skills", action="store_true", help="check the rules block only")
    common(sub.add_parser("backups", help="list backups"), targets=False)
    p = common(sub.add_parser("restore", help="restore files from a backup"), targets=False)
    p.add_argument("backup_id")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--force", action="store_true", help="restore even if files changed since")

    p = common(sub.add_parser("bootstrap-project", help="propose project agent docs"), False)
    p.add_argument("path")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--adapters", default="claude",
                   help="adapters importing AGENTS.md: claude (default), gemini (for Gemini CLI; "
                        "Codex and Antigravity read AGENTS.md directly), claude,gemini, none")
    p.add_argument("--with-multi-agent", action="store_true",
                   help="also add docs/agent/MULTI_AGENT.md")
    p.add_argument("--tracker", choices=TRACKERS, default="auto",
                   help="where tasks live: github (issues and sub-issues), local "
                        "(docs/agent/tasks/ files), auto (default: github when a remote is "
                        "on github.com)")
    p.add_argument("--allow-non-git", action="store_true")
    p = common(sub.add_parser("new-task", help="create docs/agent/tasks/<ID>/"), False)
    p.add_argument("path")
    p.add_argument("task_id")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--allow-non-git", action="store_true")
    p = common(sub.add_parser("check-project", help="validate project agent docs"), False)
    p.add_argument("path")
    p = sub.add_parser("prompt", help="print a launch prompt (planner, implementer, reviewer, "
                                      "takeover) for a task")
    p.add_argument("role")
    p.add_argument("task_id")
    p.add_argument("--home", help=argparse.SUPPRESS)

    def scaffold_args(p, from_help, dest):
        p.add_argument("--from", dest=dest, metavar="SRC", help=from_help)
        p.add_argument("--global", dest="global_", action="store_true",
                       help="new: write the user's global directory (default: the repository's "
                            ".agent-workflow/)")
        p.add_argument("--repo", metavar="PATH", help="new: the repository (default: this one)")
        p.add_argument("--apply", action="store_true", help="new: write it (default: dry run)")

    p = sub.add_parser("roles", help="list the specialist and custom roles, show one (contract, "
                                     "route, permissions, brief), check a result payload, or "
                                     "scaffold a custom role (new)")
    p.add_argument("action", nargs="?", help="list (default), show, check or new")
    p.add_argument("rest", nargs="*", help="show: ROLE; check: ROLE FILE|-; new: NAME")
    p.add_argument("--agent", help="show: only this provider's permission line")
    p.add_argument("--strict", action="store_true", help="check: refuse (exit 2) an invalid payload")
    scaffold_args(p, "new: start from this role's definition (default: NAME's own)", "from_role")
    p.add_argument("--home", help=argparse.SUPPRESS)

    p = sub.add_parser("route", help="print the recommended agent, model and effort for a task "
                                     "kind (no model calls)")
    p.add_argument("kind", nargs="?", help=f"one of: {', '.join(ROUTES)} (or use --role, or the "
                                           "signal flags, for role presets)")
    p.add_argument("--role", choices=wfroles.ROLES, help="route a role under a preset")
    p.add_argument("--preset", choices=wfroles.PRESETS,
                   help="preset for --role (default: from routing.json, else balanced)")
    p.add_argument("--agent", help="override the routed agent")
    p.add_argument("--model", help="override the routed model")
    p.add_argument("--effort", help="override the routed effort")
    p.add_argument("--escalate", action="store_true",
                   help="the next tier up, for after a failed approach (never automatic)")
    p.add_argument("--ambiguity", choices=wfroles.LEVELS, help="classifier signal")
    p.add_argument("--components", type=int, help="classifier signal: areas touched (>= 1)")
    p.add_argument("--dependencies", choices=wfroles.LEVELS, help="classifier signal")
    p.add_argument("--risk", choices=wfroles.LEVELS,
                   help="classifier signal: security, auth, data, migration risk")
    p.add_argument("--public-interface", action="store_true",
                   help="classifier signal: changes a public interface")
    p.add_argument("--failures", type=int, help="classifier signal: failed attempts so far")
    p.add_argument("--home", help=argparse.SUPPRESS)

    p = common(sub.add_parser("profiles", help="show the role presets and their effective "
                                               "models, or select one (routing.json)"), False)
    p.add_argument("--preset", choices=wfroles.PRESETS, help="show this preset")
    p.add_argument("--use", choices=wfroles.PRESETS, help="select this preset in routing.json")
    p.add_argument("--project", action="store_true",
                   help="with --use: the project's file, not the global one")
    p.add_argument("--repo", default=".", help="the repository (default: current directory)")
    p.add_argument("--apply", action="store_true", help="write the change (default: dry run)")

    p = common(sub.add_parser("context", help="recommend continue, compact, a fresh session or "
                                              "a provider transfer for a session (writes only "
                                              "with --apply, state dir only)"), False)
    p.add_argument("--provider", help=f"(required unless --transcript, which implies claude) one of: {', '.join(wfgraph.providers.PROVIDERS)}")
    p.add_argument("--model", help="the model id (exact match against context.json)")
    p.add_argument("--tokens", type=_decimal, help="context size in tokens (decimal, at least 0)")
    p.add_argument("--transcript", help="a Claude Code transcript to read the size, model and "
                                        "last activity from (provider claude)")
    p.add_argument("--base", help="ref to measure base drift against (default: origin/HEAD)")
    p.add_argument("--session", help="session key for the recorded observation")
    p.add_argument("--repo", default=".", help="the repository (default: current directory)")
    p.add_argument("--apply", action="store_true",
                   help="record the observation under --session (default: dry run)")

    p = common(sub.add_parser("prompt-cache", help="measure prompt-cache hits and misses in a "
                                                   "Claude transcript and check what breaks the "
                                                   "cache (read-only)"), False)
    p.add_argument("--provider", help=f"default claude; one of: {', '.join(wfgraph.providers.PROVIDERS)}")
    p.add_argument("--model", help="the model id (for the switch-cost threshold)")
    p.add_argument("--transcript", help="a Claude Code transcript to measure (provider claude)")
    p.add_argument("--repo", default=".", help="the repository (default: current directory)")
    p.add_argument("--json", action="store_true", help="one JSON object")

    sub.choices["route"].exact_only = frozenset(
        ("--role", "--preset", "--ambiguity", "--components", "--dependencies", "--risk",
         "--public-interface", "--failures"))

    def budget_args(p):
        p.add_argument("--profile", choices=list(wfbudget.PROFILES),
                       help="budget profile (default: $AW_PROFILE, else eco)")
        p.add_argument("--approve-escalation", action="store_true",
                       help="allow this task to move up to a higher profile than it ran under")

    def launch_args(p):
        p.add_argument("task_id")
        p.add_argument("agent", nargs="?", help="an id from 'orca agent installed', e.g. claude, "
                                                "codex, antigravity (omit when routing.json sets "
                                                "the role)")
        p.set_defaults(launch_parser=p)
        p.add_argument("--model", help="provider model id (see 'orca agent models')")
        p.add_argument("--effort", help="reasoning effort for --model")
        p.add_argument("--dry-run", action="store_true", help="print the orca command only")
        p.add_argument("--home", help=argparse.SUPPRESS)
        budget_args(p)
        return p
    p = sub.add_parser("start", help="new Orca worktree task/<ID> (issue/<n> for a GitHub issue "
                                     "number) with an agent on it")
    p.add_argument("task_id")
    p.add_argument("agent", nargs="?", help="an id from 'orca agent installed', e.g. claude, "
                                            "codex, antigravity (omit with --kind)")
    p.add_argument("request", nargs="*", help="what the task is, in plain words (optional "
                                              "for an issue number)")
    p.set_defaults(start_parser=p)
    p.add_argument("--kind", help="pick agent, model and effort from the routing table "
                                  f"({', '.join(ROUTES)}); see 'route'")
    p.add_argument("--role", choices=list(wfroles.ROLES) + [
                       n for n in wfspecialist.BUILTIN if n not in wfroles.ROLES],
                   help="pick agent, model and effort for a role under a preset; see 'route'; "
                        "a specialist role also appends its brief")
    p.add_argument("--preset", choices=wfroles.PRESETS, help="preset for --role")
    p.add_argument("--agent", dest="agent_opt", metavar="AGENT",
                   help="with --kind or --role, override the routed agent")
    p.add_argument("--model", help="provider model id (see 'orca agent models')")
    p.add_argument("--effort", help="reasoning effort for --model")
    p.add_argument("--dry-run", action="store_true", help="print the orca command only")
    p.add_argument("--home", help=argparse.SUPPRESS)
    p.add_argument("--repo", default=".", help="the repository (default: current directory)")
    p.add_argument("--base", help="base branch or ref (default: the repo's base ref in Orca)")
    p.add_argument("--branch", help="branch name (default: task/<ID>, or issue/<n>)")
    p.add_argument("--grill", action="store_true",
                   help="the agent interviews you (grilling skill) before sizing or coding")
    p.add_argument("--force", action="store_true", help=FORCE_HELP)
    budget_args(p)
    p.exact_only = frozenset(("--role", "--preset"))
    for name, hlp in (("install-claude-settings", "add the context-guard hook, an auto-compact "
                                                  "window and a default model to Claude Code"),
                      ("uninstall-claude-settings", "remove only what install-claude-settings "
                                                    "added")):
        p = common(sub.add_parser(name, help=hlp), targets=False)
        p.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
        if name.startswith("install"):
            p.add_argument("--model", default="opusplan",
                           help="default model (default: opusplan, Opus to plan and Sonnet to "
                                "execute; 'none' leaves it alone)")
            if name == "install-claude-settings":
                p.add_argument("--adopt", action="store_true",
                               help="claim identical guard callbacks already in settings.json "
                                    "(profiles from the first installer, which recorded nothing)")
            if name == "install-claude-settings":
                p.add_argument("--prompt-cache-ttl", choices=["5m", "1h", "none"],
                               help="opt in to Claude Code's promptCacheTtl (default: leave it "
                                    "alone; a rerun keeps the value set before; none removes it)")
            p.add_argument("--compact-window", type=int, default=200_000,
                           help=f"{COMPACT_ENV} in tokens (default: 200000; 0 leaves it alone)")
    p = common(sub.add_parser("install-extras", help="add third-party skills the workflow "
                                                     "uses (default: grilling and the GitHub issue skills)"))
    p.add_argument("--skill", action="append",
                   help=f"skill name from {EXTRAS_SOURCE}; repeatable "
                        f"(default: {', '.join(EXTRAS_DEFAULT)})")
    p.add_argument("--apply", action="store_true",
                   help="run the download (default: dry run, prints the command)")
    for name, hlp in (("switch", "hand the task's worktree to another agent (takeover)"),
                      ("review", "launch an independent reviewer in the task's worktree")):
        p = launch_args(sub.add_parser(name, help=hlp))
        p.add_argument("--worktree", help="orca worktree selector (default: name:<ID>, or "
                                          "name:issue-<n>)")
        if name == "switch":
            p.add_argument("--force", action="store_true", help=FORCE_HELP)
            p.add_argument("--check-github", action="store_true",
                           help="read the GitHub ## Handoff comment through gh and check it like "
                                "a HANDOFF.md (network; default: the URL is only attested)")
        if name == "review":
            p.add_argument("--after-ci", action="store_true",
                           help="wait for the pull request's CI (polls gh, no agent running) and "
                                "launch the reviewer only if every check passes; needs --pr")
            p.add_argument("--pr", help="pull request: owner/repo#N, its URL or number "
                                        "(with --after-ci)")
            p.add_argument("--require", action="append", default=[], metavar="NAME",
                           help="a check name that must also be reported and pass (repeatable; "
                                "with --after-ci), so a late-registering job cannot be missed")
            p.add_argument("--wait", type=int, default=120, metavar="MINUTES",
                           help="give up waiting for CI after this long (default: 120)")
            p.add_argument("--check", action="append", default=[], metavar="CMD",
                           help="a deterministic check to run first (repeatable); a failure "
                                "launches no reviewer. Only for a task with review state")
            p.add_argument("--base", metavar="REF", help="gate the review (needs --check or "
                           "review state): the commit the task started from")
            p.add_argument("--scope", help="gate: acceptance criteria and task scope")
            p.add_argument("--complexity", default="medium",
                           choices=sorted(wfreview.DEFAULT_POLICY),
                           help="gate: round limits for a new review (default: medium)")
    p = common(sub.add_parser("release", help="yield a task's worktree after writing its handoff: "
                                              "records the worktree state and the handoff "
                                              "(default: dry run)"), targets=False)
    p.add_argument("task_id")
    p.add_argument("--worktree", help="orca worktree selector (default: the current directory)")
    p.add_argument("--handoff", metavar="PATH|URL",
                   help="HANDOFF.md inside the worktree, or the https://github.com/<o>/<r>/"
                        "issues/<n>#issuecomment-<id> URL of the ## Handoff comment")
    p.add_argument("--unbound", action="store_true",
                   help="release a start that made no worktree (refused while it launches, "
                        "and when it may have made one)")
    p.add_argument("--force", action="store_true",
                   help="with --unbound: a person confirms at a terminal that the start made "
                        "no worktree, where aw cannot tell")
    p.add_argument("--apply", action="store_true", help="write (default: dry run)")
    p.add_argument("--json", action="store_true", help="print one JSON object")
    p = common(sub.add_parser("sessions", help="list the recorded writers (leases) of this "
                                               "repository: read-only"), targets=False)
    p.add_argument("--all", action="store_true", help="every repository, not just this one")
    p.add_argument("--history", action="store_true", help="also the earlier leases of each task")
    p.add_argument("--json", action="store_true", help="print one JSON object")
    p = common(sub.add_parser("status", help="who owns a task's worktree, whether its handoff "
                                             "still matches, context and budget: read-only"),
               targets=False)
    p.add_argument("task_id", nargs="?", help="default: from the issue/<n> or task/<id> branch")
    p.add_argument("--worktree", help="orca worktree selector (default: the current directory)")
    p.add_argument("--session", metavar="K", help="session key of a recorded context observation")
    p.add_argument("--profile", help="budget profile to show (default: the configured one)")
    p.add_argument("--check-github", action="store_true",
                   help="read a GitHub handoff comment through gh and check it like a HANDOFF.md "
                        "(network; default: not read)")
    p.add_argument("--json", action="store_true", help="print one JSON object")
    p = common(sub.add_parser("exec", help="run a command; print small output verbatim, else an "
                                           "excerpt and the path of the full output (put the "
                                           "command after --); exits with the command's code"),
               targets=False)
    p.add_argument("--mode", choices=list(wfspill.MODES), default="auto",
                   help="how to pick diagnostic lines (default: auto, from the command)")
    p.add_argument("--max-lines", type=int, default=wfspill.DEFAULT_MAX_LINES,
                   help="print up to this many lines inline (default: %(default)s)")
    p.add_argument("--max-bytes", type=int, default=wfspill.DEFAULT_MAX_BYTES,
                   help="print up to this many bytes inline (default: %(default)s)")
    p.add_argument("--artifact-cap", type=int, default=wfspill.DEFAULT_ARTIFACT_CAP,
                   metavar="BYTES", help="stop saving past this size (default: 50 MiB)")
    p = common(sub.add_parser("inspect", help="read bounded lines or grep matches from a saved "
                                              "exec artifact"), targets=False)
    p.add_argument("artifact", help="artifact name (as printed by exec) or its path")
    p.add_argument("--lines", metavar="START:END", help="1-based inclusive span (max 500 lines; "
                   "default 1:100)")
    p.add_argument("--grep", metavar="PATTERN", help="regular expression to match")
    p.add_argument("--max-matches", type=int, default=wfspill.INSPECT_DEFAULT_MATCHES)
    p.add_argument("--ignore-case", action="store_true")
    p = common(sub.add_parser("discover", help="list the files to read first for a task, from "
                                               "paths, a diff base and queries; bounded, "
                                               "read-only apart from an overflow artifact"),
               targets=False)
    p.add_argument("repo", nargs="?", default=".", help="a directory inside the git work tree "
                   "(default: .)")
    p.add_argument("--path", action="append", default=[], metavar="P",
                   help="a file or directory, relative to REPO (repeatable)")
    p.add_argument("--base", metavar="REF", help="files changed since the merge base with REF, "
                   "plus untracked files")
    p.add_argument("--query", action="append", default=[], metavar="TEXT",
                   help="a fixed string to search for (repeatable, OR; write --query=-x when it "
                        "starts with a dash)")
    p.add_argument("--max-files", type=int, default=40, help="rows to print (default: %(default)s)")
    p.add_argument("--max-lines", type=int, default=wfspill.DEFAULT_MAX_LINES,
                   help="print up to this many lines (default: %(default)s)")
    p.add_argument("--max-bytes", type=int, default=wfspill.DEFAULT_MAX_BYTES,
                   help="print up to this many bytes (default: %(default)s)")
    p.add_argument("--dependents", action="store_true",
                   help="also list the files that directly import a seed (reads every source "
                        "file once; memoized in a cache under the state directory)")
    p.add_argument("--no-cache", action="store_true",
                   help="with --dependents: neither read nor write the inventory cache")
    p.add_argument("--json", action="store_true", help="print one JSON object")
    p = common(sub.add_parser("prune-artifacts", allow_abbrev=False,
                              help="remove exec artifacts older than DAYS (only with --apply; "
                                   "no backup)"), targets=False)
    p.add_argument("--older-than", type=int, required=True, metavar="DAYS",
                   help="whole days, at least 1; compared with the file's mtime")
    p.add_argument("--apply", action="store_true", help="remove them (default: dry run)")
    p = common(sub.add_parser("report", allow_abbrev=False, help="launch counts per budget "
                              "profile from the local ledgers; tokens and cost print as not "
                              "measured. --daily, --weekly, --by or a filter: the metrics view"),
               targets=False)
    p.quiet = True
    g = p.add_mutually_exclusive_group()
    g.add_argument("--daily", action="store_true", help="metrics per UTC day (last 14 days)")
    g.add_argument("--weekly", action="store_true", help="metrics per ISO week (last 8 weeks)")
    p.add_argument("--by", help="comma list of: " + ", ".join(wfmetrics.GROUP_KEYS))
    for k in REPORT_FILTERS:
        p.add_argument("--" + k, help=f"only this {k}" + (" (8 hex digits or name)"
                                                          if k == "project" else ""))
    p.add_argument("--since", help="first UTC day, YYYY-MM-DD")
    p.add_argument("--until", help="last UTC day, YYYY-MM-DD (inclusive)")
    p.add_argument("--json", action="store_true", help="the metrics view as JSON")
    p.add_argument("--format", choices=("text", "json", "csv"), help="the metrics view as text "
                   "(default), JSON or CSV; --json is the same as --format json")
    p.add_argument("--trend", action="store_true", help="week-over-week deltas (implies --weekly)")
    p.add_argument("--compare", nargs=2, metavar=("BASE", "ENH"), help="compare two benchmark "
                   "artifacts (from aw bench) per provider; reads the two files only")
    p = common(sub.add_parser("bench", allow_abbrev=False, help="benchmark suite: print the mock "
                              "artifact, one arm's workflow or the recorded artifact; never "
                              "starts a live run"), targets=False)
    p.quiet = True
    p.add_argument("suite", help="suite file (benchmarks/suite.json)")
    p.add_argument("--arm", required=True, choices=wfbench.ARMS)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--mock", action="store_true", help="print the mock artifact (touches nothing)")
    g.add_argument("--graph", metavar="SCENARIO", help="print the arm's workflow for a scenario")
    g.add_argument("--collect", action="store_true", help="print the artifact recorded in the "
                   "local metrics store and ledgers")
    g.add_argument("--live", action="store_true", help="always refused: needs a person's approval")
    p = common(sub.add_parser("metrics", allow_abbrev=False, help="record one local metrics "
                              "event typed in by a person (dry run without --apply); no "
                              "--task shows the store"), targets=False)
    p.quiet = True
    p.add_argument("--task", help="task id, e.g. 62 or #62")
    p.add_argument("--provider", help="claude, codex, antigravity or gemini")
    p.add_argument("--model")
    p.add_argument("--role")
    p.add_argument("--profile")
    p.add_argument("--repo", help="repository whose id and name label the event (default: cwd)")
    p.add_argument("--at", metavar="ISO8601", help="event time (default: now; naive is UTC)")
    for key in wfmetrics.COUNTS:
        p.add_argument("--" + key.replace("_", "-"), dest=key, metavar="N", help=f"{key} (integer)")
    p.add_argument("--duration-min", dest="duration_min", metavar="X")
    p.add_argument("--usage-delta", dest="usage_delta", metavar="X",
                   help="advisory subscription usage change; needs --usage-unit")
    p.add_argument("--usage-unit", dest="usage_unit", metavar="U")
    p.add_argument("--billable", metavar="X", help="billed amount; needs --billable-unit")
    p.add_argument("--billable-unit", dest="billable_unit", metavar="U")
    p.add_argument("--validation", help="pass or fail")
    p.add_argument("--transcript", metavar="PATH", help="ingest a Claude Code transcript: one "
                   "event per model and UTC day (needs --task; implies --provider claude)")
    p.add_argument("--apply", action="store_true", help="record the event (default: dry run)")
    p = common(sub.add_parser("usage", help="show launch budgets, ledgers and advisory provider "
                                            "quotas; set mode and quotas with --apply"),
               targets=False)
    budget_args(p)
    p.add_argument("--task", help="show this task's ledger (default: all); the task of "
                   "--measure and --clear-measure")
    p.add_argument("--set-mode", choices=list(wfbudget.MODES), help="normal, economic, reserve "
                   "or protective")
    p.add_argument("--quota", metavar="PROVIDER", help="enter an advisory quota for a provider "
                   "(with --limit, --used, --resets-at); it is typed in, never read")
    p.add_argument("--limit", type=int)
    p.add_argument("--used", type=int)
    p.add_argument("--resets-at", metavar="ISO8601", help="e.g. 2026-12-22T09:00:00Z")
    p.add_argument("--clear-quota", metavar="PROVIDER")
    p.add_argument("--reserve-at", type=int, metavar="PCT", help="the percent of a quota at "
                   "which it is near (1-100, default 80); with --quota P, only for P")
    p.add_argument("--measure", metavar="PROVIDER", help="enter what a provider used for --task "
                   "(--requests, --tokens, --cost); checked against max_requests, max_tokens "
                   "and max_cost, never read from a provider")
    p.add_argument("--clear-measure", metavar="PROVIDER", help="forget that entry for --task")
    p.add_argument("--requests", type=int)
    p.add_argument("--tokens", type=int)
    p.add_argument("--cost", type=float, help="a bare number in the unit you use")
    p.add_argument("--estimated", action="store_true", help="mark the measurement as estimated")
    p.add_argument("--authorize", action="append", default=[], metavar="PROVIDER",
                   help="a provider a task may be moved to when another's quota is near")
    p.add_argument("--reset", metavar="TASK", help="forget a task's launch ledger")
    p.add_argument("--apply", action="store_true", help="write (default: dry run)")
    p = common(sub.add_parser("doctor", help="report each provider CLI and Orca, capability by "
                                             "capability"), targets=False)
    p.add_argument("--json", action="store_true", help="print the versioned JSON report")
    def review_args(p):
        p.add_argument("task_id")
        p.add_argument("--home", help=argparse.SUPPRESS)
        p.add_argument("--base", metavar="REF", help="the commit the task started from "
                       "(needed the first time; later the stored one)")
        p.add_argument("--scope", help="acceptance criteria and task scope; a change starts the "
                                       "review over (default: the stored one)")
        p.add_argument("--complexity", default="medium", choices=sorted(wfreview.DEFAULT_POLICY),
                       help="round limits for a new review (default: medium)")
        return p
    p = review_args(sub.add_parser("review-gate", help="run checks and say whether a reviewer "
                                   "should be called, and with what scope (writes nothing)"))
    p.add_argument("--check", action="append", default=[], metavar="CMD",
                   help="a deterministic check to run first (repeatable); a failure means no "
                        "reviewer")
    p = review_args(sub.add_parser("review-record", help="record a reviewer round and the "
                                   "implementer's answers (dry run without --apply)"))
    p.add_argument("--findings", metavar="FILE", help="JSON: a list of findings, or "
                   "{findings, verdicts}")
    p.add_argument("--sha", help="the commit the reviewer saw (default: HEAD)")
    p.add_argument("--resolve", action="append", default=[], metavar="ID=COMMIT")
    p.add_argument("--reject", action="append", default=[], metavar="ID=WHY")
    p.add_argument("--settle", action="append", default=[], metavar="ID=accept|reopen")
    p.add_argument("--advisor", action="store_true", help="record into the advisor's own state "
                   "(fixed 3-round policy), after screening the findings for evidence")
    p.add_argument("--apply", action="store_true", help="write the state (default: dry run)")
    p = sub.add_parser("watchdog", help="run the deterministic risk detectors; no AI call "
                       "(writes the failure history only with --apply)")
    p.add_argument("task_id")
    p.add_argument("--home", help=argparse.SUPPRESS)
    p.add_argument("--base", metavar="REF", help="the commit the task started from (default: "
                   "the stored review base)")
    p.add_argument("--owns", action="append", default=[], metavar="PATH",
                   help="a file, directory/ or glob the task owns (repeatable)")
    p.add_argument("--sensitive", action="append", default=[], metavar="GLOB",
                   help="an extra sensitive path pattern (repeatable; adds to the built-ins)")
    p.add_argument("--check", action="append", default=[], metavar="CMD",
                   help="a deterministic check to run (repeatable)")
    p.add_argument("--boundary", default="manual",
                   choices=("post-check", "pre-handoff", "pre-merge", "manual"))
    p.add_argument("--json", action="store_true", help="print the versioned JSON report")
    p.add_argument("--apply", action="store_true", help="record this run's check outcomes")
    p = launch_args(sub.add_parser("advisor", help="run the watchdog; launch a read-only advisor "
                                   "only when a risk fired (or --opt-in), at most 3 rounds a task"))
    p.add_argument("--base", metavar="REF", help="the commit the task started from (default: "
                   "the stored one)")
    p.add_argument("--owns", action="append", default=[], metavar="PATH",
                   help="a file, directory/ or glob the task owns (repeatable)")
    p.add_argument("--sensitive", action="append", default=[], metavar="GLOB",
                   help="an extra sensitive path pattern (repeatable)")
    p.add_argument("--check", action="append", default=[], metavar="CMD",
                   help="a deterministic check to run (repeatable); a failure is a trigger")
    p.add_argument("--boundary", required=True,
                   choices=("post-check", "pre-handoff", "pre-merge", "manual"))
    p.add_argument("--opt-in", action="store_true", help="launch the advisor even with no risk "
                   "signal (still bounded by the round limit and the budget)")
    wf = sub.add_parser("workflow", help="validate and run workflow task graphs (JSON)")
    wfsub = wf.add_subparsers(dest="wf_cmd", required=True)
    p = common(wfsub.add_parser("validate", help="check a workflow file; never runs anything"),
               targets=False)
    p.add_argument("file", help="workflow JSON file (see examples/workflow.example.json)")
    p.add_argument("--max-launches", type=int, metavar="N",
                   help=f"cap on planned launches (default: the file's, else "
                        f"{wfgraph.DEFAULT_MAX_LAUNCHES})")
    p = common(wfsub.add_parser("templates", help="list, show, scaffold (new) or install (use) "
                                "workflow templates; custom ones live in "
                                ".agent-workflow/workflows/"), targets=False)
    p.add_argument("action", nargs="?", help="list (default), show NAME, new NAME, use NAME OUT")
    p.add_argument("rest", nargs="*", help="show/new: NAME; use: NAME OUT")
    scaffold_args(p, "new: copy this validated workflow file (default: a one-task starter)",
                  "from_file")
    p = common(wfsub.add_parser("status", help="show the stored state of a workflow's last "
                                               "applied run; writes nothing"), targets=False)
    p.add_argument("file", help="workflow JSON file")
    p = common(wfsub.add_parser("plan", help="show the launches a run would make; launches "
                                             "nothing"), targets=False)
    p.add_argument("file", help="workflow JSON file")
    p.add_argument("--concurrency", type=int, metavar="N",
                   help="tasks running at once (default: the profile's limit)")
    p.add_argument("--max-launches", type=int, metavar="N", help="cap on planned launches")
    budget_args(p)
    p.add_argument("--worktree", help="orca worktree selector for every task (default: "
                                      "name:<worktree name of the task ID>)")
    p.add_argument("--fail", action="append", default=[], help=argparse.SUPPRESS)
    p.add_argument("--changed", action="append", default=[], metavar="ID", help=argparse.SUPPRESS)
    for name, hlp in (("pause", "stop launching after the tasks in flight: tasks left running "
                                "are settled by `resume`"),
                      ("cancel", "cancel the stored run: nothing that has not started will "
                                 "launch; a running agent is not stopped")):
        p = common(wfsub.add_parser(name, help=hlp + " (dry run without --apply)"), targets=False)
        p.add_argument("file", help="workflow JSON file")
        p.add_argument("--reason", help="why, kept in the run state")
        p.add_argument("--apply", action="store_true", help="write the change (default: dry run)")
    p = common(wfsub.add_parser("resume", help="lift a pause and continue the stored run, like "
                                "`run --apply --resume`"), targets=False)
    p.add_argument("file", help="workflow JSON file")
    p.add_argument("--apply", action="store_true", help="really continue (default: dry run)")
    p.add_argument("--worktree", help="orca worktree selector for every task")
    p.add_argument("--concurrency", type=int, metavar="N", help="tasks running at once")
    p.add_argument("--max-launches", type=int, metavar="N", help="cap on planned launches")
    budget_args(p)
    p.add_argument("--changed", action="append", default=[], metavar="ID",
                   help="this task's commit changed: re-run only its dependents (repeatable)")
    p = common(wfsub.add_parser("run", help="execute a workflow in dependency order through "
                                            "orca (dry run without --apply)"), targets=False)
    p.add_argument("file", help="workflow JSON file")
    p.add_argument("--mock", action="store_true",
                   help="use a mock provider: no subprocess, no network, no writes")
    p.add_argument("--apply", action="store_true",
                   help="really launch each task with orca (default: dry run)")
    p.add_argument("--resume", action="store_true",
                   help="continue the stored run (needs --apply): skip completed tasks whose "
                        "inputs and outputs are unchanged, settle tasks left running, never "
                        "launch one twice")
    p.add_argument("--worktree", help="orca worktree selector for every task (default: "
                                      "name:<worktree name of the task ID>)")
    p.add_argument("--concurrency", type=int, metavar="N",
                   help="tasks running at once (default: the profile's limit; --mock: "
                        f"{DEFAULT_CONCURRENCY})")
    p.add_argument("--max-launches", type=int, metavar="N", help="cap on planned launches")
    budget_args(p)
    p.add_argument("--fail", action="append", default=[], metavar="ID",
                   help="make this task fail in the mock run (repeatable)")
    p.add_argument("--changed", action="append", default=[], metavar="ID",
                   help="this task's commit changed: re-run only its dependents (repeatable)")
    return ap


def main(argv: list[str] | None = None, env: dict | None = None) -> int:
    ap = build_parser()
    exec_cmd: list[str] = []
    raw0 = list(sys.argv[1:] if argv is None else argv)
    if raw0[:1] == ["exec"] and "--" in raw0:  # the command's own words are never parsed
        i = raw0.index("--")
        argv, exec_cmd = raw0[:i], raw0[i + 1:]
    args, extra = ap.parse_known_args(argv)
    if args.cmd == "exec":
        args.command = exec_cmd
    if extra:
        # Python before 3.12 fills the optional positionals with nothing before an option, so
        # words after it are left over; re-read `start` with its own intermixed parser. Words
        # after a "--" are literal request words (intermixed parsing would drop that marker).
        raw = list(sys.argv[1:] if argv is None else argv)
        if args.cmd not in ("start", "review", "switch") or raw[0] != args.cmd:
            if args.cmd in ("metrics", "report", "bench"):  # nothing typed is repeated: it may be a secret
                ap.subparser_for(args.cmd).error("unrecognized arguments")
            ap.error("unrecognized arguments: " + " ".join(extra))
        if args.cmd != "start":  # review, switch: the optional agent word came after an option
            args = args.launch_parser.parse_intermixed_args(
                raw[1:], namespace=argparse.Namespace(cmd=args.cmd))
        else:
            rest = raw[1:]
            head, tail = (rest[:rest.index("--")], rest[rest.index("--") + 1:]) \
                if "--" in rest else (rest, [])
            ns = args.start_parser.parse_intermixed_args(
                head, namespace=argparse.Namespace(cmd="start"))
            words = ([] if ns.agent is None else [ns.agent]) + ns.request + tail
            ns.agent, ns.request = ((words[0], words[1:]) if ns.kind is None
                                    and ns.role is None and words else (None, words))
            args = ns
    env = dict(os.environ) if env is None else env
    home = Path(args.home).expanduser() if args.home else Path(env.get("HOME") or Path.home())
    if args.cmd == "plan-global":
        args.apply = False
    _CATALOG.update(home=home, env=env)
    try:
        if args.cmd in ("plan-global", "install-global"):
            return cmd_global_change(args, env, home, "install")
        if args.cmd == "uninstall-global":
            return cmd_global_change(args, env, home, "uninstall")
        if args.cmd in ("install-claude-settings", "uninstall-claude-settings"):
            if args.cmd.startswith("install") and 0 < args.compact_window < 100_000:
                raise Refused("--compact-window must be 0 or at least 100000")
            return cmd_claude_settings(args, env, home, args.cmd.split("-")[0])
        handler = {"check-global": cmd_check_global, "backups": cmd_backups,
                   "restore": cmd_restore, "bootstrap-project": cmd_bootstrap,
                   "discover": cmd_discover,
                   "new-task": cmd_new_task, "check-project": cmd_check_project,
                   "prompt": cmd_prompt, "roles": cmd_roles, "route": cmd_route, "profiles": cmd_profiles, "context": cmd_context, "usage": cmd_usage, "report": cmd_report, "bench": cmd_bench, "metrics": cmd_metrics, "exec": cmd_exec, "inspect": cmd_inspect, "prune-artifacts": cmd_prune_artifacts, "doctor": cmd_doctor, "start": cmd_start, "switch": cmd_switch, "release": cmd_release, "sessions": cmd_sessions, "status": cmd_task_status,
                   "watchdog": cmd_watchdog,
                   "advisor": cmd_advisor,
                   "review": cmd_review, "review-gate": cmd_review_gate,
                   "review-record": cmd_review_record, "install-extras": cmd_install_extras,
                   "prompt-cache": cmd_prompt_cache,
                   "workflow": cmd_workflow}[args.cmd]
        return handler(args, env, home)
    except (Refused, wfcatalog.CatalogError) as exc:
        print(f"Refused: {exc}")
        return REFUSED


if __name__ == "__main__":
    sys.exit(main())
