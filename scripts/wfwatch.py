"""Deterministic risk detectors and the failure history for `aw watchdog` / `aw advisor` (#66).
No subprocess and no network: git output and check results come in as data. The only write is
`save_history` (atomic, 0600, no backup). Standard library only."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shlex
import stat
import tempfile
from pathlib import Path

import wfreview
import wfspill

VERSION = 1
SECURITY_WORDS = frozenset(
    "auth oauth login logout session token secret credential password passwd crypto permission "
    "acl rbac security sso saml jwt".split())
MIGRATION_WORDS = frozenset("migration migrations migrate alembic flyway liquibase".split())
SENSITIVE_SUFFIXES = (".sql", ".pem", ".key")
SCHEMA_GLOBS = ("*.proto", "*.graphql", "*.gql", "*.avsc", "*.xsd", "*.schema.json",
                "openapi.*", "swagger.*")
REPEAT_THRESHOLD = 2     # the same failure, counting this run
HISTORY_RUNS = 50
HISTORY_BYTES = 64 * 1024
DIFF_CAP = 2 * 1024 * 1024
PATH_LIST_CAP = 20
LINE_CAP = 120


class WatchError(Exception):
    """The history file is refused; the message ends with how to recover."""


def _clean(text: str) -> str:
    one = str(text).replace("\r\n", "\n").replace("\n", " | ")
    return wfspill.sanitize(one.encode("utf-8", "replace")).rstrip("\n")


def _trigger(kind: str, evidence: list) -> dict:
    return {"kind": kind, "evidence": [_clean(e) for e in evidence]}


# ---- changed files -------------------------------------------------------------------------

def split_z(raw: bytes) -> list:
    parts = raw.split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()
    return parts


def _text(b: bytes) -> str:
    return b.decode("utf-8", errors="replace")


def changed(name_status_z: bytes, untracked_z: bytes) -> dict:
    """{path: status letter} from `git diff --name-status -z --no-renames` plus untracked
    paths (status "?")."""
    out: dict = {}
    parts = split_z(name_status_z)
    for i in range(0, len(parts) - 1, 2):
        out[_text(parts[i + 1])] = _text(parts[i])[:1] or "M"
    for p in split_z(untracked_z):
        out.setdefault(_text(p), "?")
    return out


def _is_glob(pattern: str) -> bool:
    return any(c in pattern for c in "*?[")


def covered(path: str, owns) -> bool:
    """True when an --owns entry covers path: an exact file, `dir/` (everything below), or an
    fnmatch glob when the entry contains * ? or [."""
    for o in owns:
        if _is_glob(o):
            if fnmatch.fnmatchcase(path, o):
                return True
        elif o.endswith("/"):
            if path.startswith(o):
                return True
        elif path == o:
            return True
    return False


def _paths_evidence(paths: list, note=None) -> list:
    ev = [note] if note else []
    shown = paths[:PATH_LIST_CAP]
    ev += shown
    if len(paths) > len(shown):
        ev.append(f"... and {len(paths) - len(shown)} more ({len(paths)} in total)")
    return ev


def out_of_scope(changed_files: dict, owns) -> dict | None:
    if not owns:
        return None
    paths = sorted(p for p in changed_files if not covered(p, owns))
    if not paths:
        return None
    return _trigger("out-of-scope", _paths_evidence(paths))


_CAMEL_1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_SPLIT = re.compile(r"[^A-Za-z0-9]+")


def path_tokens(path: str) -> list:
    """Lowercase word tokens of a path: split on / . _ - and camelCase."""
    spaced = _CAMEL_2.sub(r"\1 \2", _CAMEL_1.sub(r"\1 \2", path))
    return [t.lower() for t in _SPLIT.split(spaced) if t]


def _sensitive_reason(path: str, extra_globs) -> str | None:
    base = path.rsplit("/", 1)[-1]
    for t in path_tokens(path):
        if t in SECURITY_WORDS:
            return f"word {t!r}"
        if t in MIGRATION_WORDS:
            return f"migration word {t!r}"
    low = base.lower()
    for s in SENSITIVE_SUFFIXES:
        if low.endswith(s):
            return f"suffix {s}"
    if low.startswith(".env"):
        return "environment file"
    for g in extra_globs or ():
        if fnmatch.fnmatchcase(path, g) or fnmatch.fnmatchcase(base, g):
            return f"--sensitive {g}"
    return None


def sensitive(changed_files: dict, extra_globs=()) -> dict | None:
    ev = []
    for p in sorted(changed_files):
        why = _sensitive_reason(p, extra_globs)
        if why:
            ev.append(f"{p}: {why}")
    if not ev:
        return None
    return _trigger("sensitive-path", _paths_evidence(ev))


_PY = re.compile(r"^( {0,4})(?:async\s+def|def|class)\s+([A-Za-z]\w*)")
_JS = re.compile(r"^export\b")
_GO = re.compile(r"^(?:func\s+(?:\([^)]*\)\s*)?[A-Z]|type\s+[A-Z])")
_RS = re.compile(r"^\s*pub(?:\([^)]*\))?\s+(?:fn|struct|enum|trait|type|const|static|mod)\b")
_JVM = re.compile(r"^\s*public\b")
_EXT = {".py": "py", ".js": "js", ".jsx": "js", ".ts": "js", ".tsx": "js", ".mjs": "js",
        ".cjs": "js", ".go": "go", ".rs": "rs", ".java": "jvm", ".kt": "jvm", ".cs": "jvm"}


def _removed_public(lang: str, line: str) -> bool:
    if lang == "py":
        return bool(_PY.match(line.expandtabs(4)))
    return bool({"js": _JS, "go": _GO, "rs": _RS, "jvm": _JVM}[lang].match(line))


def _is_schema(path: str) -> bool:
    base = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatchcase(base, g) for g in SCHEMA_GLOBS)


_ESC = re.compile(r'\\([0-7]{3}|.)', re.S)
_ESC_MAP = {"n": b"\n", "t": b"\t", '"': b'"', "\\": b"\\", "a": b"\a", "b": b"\b",
            "f": b"\f", "r": b"\r", "v": b"\v"}


def _diff_name(raw: str) -> str:
    """The path in a `--- a/<path>` header: git appends a tab after a name with a space and
    C-quotes one with special or non-ASCII characters."""
    name = raw.rstrip("\t")
    if len(name) >= 2 and name[0] == '"' and name[-1] == '"':
        def one(m):
            t = m.group(1)
            return (bytes([int(t, 8) & 255]) if len(t) == 3 and t.isdigit()
                    else _ESC_MAP.get(t, t.encode()))
        name = _ESC.sub(lambda m: one(m).decode("latin-1"), name[1:-1]).encode(
            "latin-1", "replace").decode("utf-8", "replace")
    return name


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? ")


def interface(diff_text: str, truncated: bool, changed_files: dict) -> dict | None:
    """A schema file changed, or a removed line was a public signature. Additions alone do not
    fire. A diff over the cap fires (fails closed)."""
    ev = []
    if truncated:
        ev.append(f"diff larger than {DIFF_CAP >> 20} MiB, not scanned")
    for p in sorted(changed_files):
        if _is_schema(p):
            ev.append(f"{p}: schema file changed")
    lang, cur, old = None, None, 0
    for line in diff_text.split("\n"):
        if line.startswith("diff --git "):
            lang, cur = None, None
        elif line.startswith("--- "):
            name = _diff_name(line[4:])  # the caller passes --src-prefix=a/
            cur = name[2:] if name.startswith("a/") else None
            lang = _EXT.get(os.path.splitext(cur)[1]) if cur else None
        elif line.startswith("+++ "):
            continue
        elif line.startswith("@@"):
            m = _HUNK.match(line)
            old = int(m.group(1)) if m else 0
        elif line.startswith("-"):
            if lang and _removed_public(lang, line[1:]):
                ev.append(f"{cur}:{old}: {line[1:].strip()[:LINE_CAP]}")
            old += 1
    if not ev:
        return None
    return _trigger("interface-change", _paths_evidence(ev))


# ---- checks and history --------------------------------------------------------------------

def cmd_key(cmd: str) -> str:
    return hashlib.sha256(cmd.encode("utf-8", "replace")).hexdigest()


_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_HEX = re.compile(r"0x[0-9a-fA-F]+")
_DUR = re.compile(r"\b\d+(?:\.\d+)?\s?(?:ms|s|sec|secs|seconds|m)\b")
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_TMP = re.compile(r"(?:/private)?/(?:tmp|var/folders)/\S*")
_WS = re.compile(r"\s+")


def failure_fp(tail: str) -> str:
    s = _ANSI.sub("", tail)
    s = _ISO.sub("<time>", s)
    s = _TMP.sub("<tmp>", s)
    s = _HEX.sub("<hex>", s)
    s = _DUR.sub("<dur>", s)
    s = _WS.sub(" ", s).strip()
    return hashlib.sha256(s.encode("utf-8", "replace")).hexdigest()


def cmd_label(cmd: str) -> str:
    """What may be shown of a check command: the program's base name and a short id of the whole
    command. Arguments and output can hold secrets, so they are never echoed."""
    try:
        argv = shlex.split(cmd)
    except ValueError:
        argv = []
    prog = os.path.basename(argv[0]) if argv else "check"
    return f"{prog} (arguments not shown, id {cmd_key(cmd)[:8]})"


def make_run(results, head: str, boundary: str, at: str) -> dict:
    """One history run from check results [(command, ok, tail)]. Hashes only."""
    return {"head": head, "boundary": boundary, "at": at,
            "checks": [{"cmd": cmd_key(c), "ok": bool(ok), "fp": None if ok else failure_fp(t)}
                       for c, ok, t in results]}


def _seen(history: dict, key: str):
    for run in history.get("runs", []):
        for c in run["checks"]:
            if c["cmd"] == key:
                yield run, c


def _stamp(run: dict) -> str:
    return f"{run['head'][:9]} {run['at']}"


def check_triggers(results, history: dict) -> list:
    """failing-check (with regression note) and repeated-failure for this run's results."""
    out = []
    for cmd, ok, tail in results:
        if ok:
            continue
        key, fp = cmd_key(cmd), failure_fp(tail)
        past = list(_seen(history, key))
        label = cmd_label(cmd)
        ev = [f"command: {label}"]
        if past and past[-1][1]["ok"]:
            ev.append(f"regression: passed at {_stamp(past[-1][0])}")
        ev.append("output not shown (it may hold secrets); rerun the check to read it")
        out.append(_trigger("failing-check", ev))
        same = [r for r, c in past if not c["ok"] and c["fp"] == fp]
        if len(same) + 1 >= REPEAT_THRESHOLD:
            out.append(_trigger("repeated-failure", [
                f"command: {label}", f"same failure {len(same) + 1} times (this run included)",
                f"first: {_stamp(same[0])}", f"last earlier: {_stamp(same[-1])}"]))
    return out


def _fresh(key: str) -> dict:
    return {"version": VERSION, "task": key, "runs": []}


def _refuse(why: str, path) -> None:
    raise WatchError(f"{why}; fix or move {path} aside")


_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEAD = re.compile(r"[0-9a-f]{7,64}")
_AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
BOUNDARIES = ("post-check", "pre-handoff", "pre-merge", "manual")


def _valid_check(c) -> bool:
    if not isinstance(c, dict) or set(c) != {"cmd", "ok", "fp"} or type(c["ok"]) is not bool:
        return False
    if not isinstance(c["cmd"], str) or not _HEX64.fullmatch(c["cmd"]):
        return False
    if c["ok"]:
        return c["fp"] is None
    return isinstance(c["fp"], str) and bool(_HEX64.fullmatch(c["fp"]))


def _valid_run(r) -> bool:
    """Exactly the fields `make_run` writes, every value in its expected shape: anything else is
    damage, and a stored non-hash value would otherwise be kept and printed."""
    return (isinstance(r, dict) and set(r) == {"head", "boundary", "at", "checks"}
            and isinstance(r["head"], str) and bool(_HEAD.fullmatch(r["head"]))
            and r["boundary"] in BOUNDARIES
            and isinstance(r["at"], str) and bool(_AT.fullmatch(r["at"]))
            and isinstance(r["checks"], list) and all(_valid_check(c) for c in r["checks"]))


def load_history(path, key: str) -> dict:
    """The task's failure history; a fresh one when the file is absent. A symlinked, damaged,
    oversized, foreign or newer-version file is refused, never reset."""
    path = Path(path)
    try:
        if not stat.S_ISDIR(os.lstat(path.parent).st_mode):
            _refuse("the history directory is a symlink or not a directory", path)
    except FileNotFoundError:
        return _fresh(key)
    except OSError as exc:
        _refuse(f"cannot open the failure history ({exc.strerror})", path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return _fresh(key)
    except OSError as exc:
        _refuse(f"cannot open the failure history ({exc.strerror})", path)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            _refuse("the failure history is not a plain single-link file", path)
        if st.st_size > HISTORY_BYTES:
            _refuse("the failure history is over 64 KiB", path)
        data = os.read(fd, HISTORY_BYTES + 1)
    finally:
        os.close(fd)
    try:
        doc = json.loads(data)
    except (ValueError, RecursionError):
        _refuse("the failure history is not valid JSON", path)
    if isinstance(doc, dict) and doc.get("version") == VERSION and set(doc) != {"version", "task", "runs"}:
        _refuse("the failure history has unknown fields", path)
    if not isinstance(doc, dict) or doc.get("version") != VERSION:
        _refuse("the failure history has an unknown or newer version", path)
    if doc.get("task") != key or not isinstance(doc.get("runs"), list) \
            or not all(_valid_run(r) for r in doc["runs"]):
        _refuse("the failure history is damaged or belongs to another task", path)
    return doc


def append_run(doc: dict, run: dict) -> dict:
    """A new doc with run appended, trimmed to the last HISTORY_RUNS runs and HISTORY_BYTES."""
    runs = (doc["runs"] + [run])[-HISTORY_RUNS:]
    new = {"version": VERSION, "task": doc["task"], "runs": runs}
    while len(runs) > 1 and len(json.dumps(new, separators=(",", ":"))) > HISTORY_BYTES:
        runs.pop(0)
    return new


def save_history(path, doc: dict) -> None:
    """Atomic write, mode 0600, never through a symlink, no backup."""
    path = Path(path)
    parent = path.parent
    try:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not stat.S_ISDIR(os.lstat(parent).st_mode):
            _refuse("the history directory is a symlink or not a directory", path)
        try:
            if not stat.S_ISREG(os.lstat(path).st_mode):
                _refuse("the failure history is a symlink or not a regular file", path)
        except FileNotFoundError:
            pass
        data = json.dumps(doc, separators=(",", ":")).encode()
        if len(data) > HISTORY_BYTES:
            _refuse("the failure history would pass 64 KiB", path)
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".history-")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as exc:
        _refuse(f"cannot write the failure history ({exc.strerror})", path)


# ---- report --------------------------------------------------------------------------------

def report(task: str, head: str, base: str, boundary: str, triggers: list, skipped: list,
           checks: list) -> dict:
    """The versioned result. checks: [(command, ok, tail)]; the tail stays out (it is in the
    failing-check evidence)."""
    return {"version": VERSION, "task": task, "head": head, "base": base, "boundary": boundary,
            "triggers": triggers, "skipped": [_clean(s) for s in skipped],
            "checks": [{"command": _clean(cmd_label(c)), "ok": bool(ok)} for c, ok, _ in checks]}


def render(rep: dict) -> str:
    lines = [f"watchdog {rep['task']} at {rep['head'][:9]} (base {rep['base'][:9]}, "
             f"boundary {rep['boundary']})"]
    for c in rep["checks"]:
        lines.append(f"check {'ok' if c['ok'] else 'FAILED'}: {c['command']}")
    if not rep["triggers"]:
        lines.append("no risk signals")
    for t in rep["triggers"]:
        lines.append(f"TRIGGER {t['kind']}")
        lines += [f"  {_clean(e)}" for e in t["evidence"]]
    for s in rep["skipped"]:
        lines.append(f"skipped: {s}")
    return "\n".join(lines) + "\n"


# ---- finding screen ------------------------------------------------------------------------

ACTIONABLE = ("P0", "P1", "P2")
MAX_NOTES_PER_BOUNDARY = 5     # non-blocking findings kept per boundary; blockers are never capped
MIN_WORDS = 4
NOISE = ("lgtm", "looks good", "no issues", "nit", "consider adding tests", "could be improved",
         "consider refactoring", "minor style")
_KEEP = ("severity", "confidence", "file", "line", "category", "description", "evidence",
         "violates_gate", "regression_of")


def _noise(sev: str, desc: str) -> bool:
    norm = wfreview.core._norm(desc)
    if len(norm.split()) < MIN_WORDS:
        return True
    padded = f" {norm} "
    return sev == "P3" and any(f" {wfreview.core._norm(n)} " in padded for n in NOISE)


def _reject_reason(f, known) -> str | None:
    if not isinstance(f, dict):
        return "not an object"
    sev = f.get("severity")
    if sev not in wfreview.SEVERITIES:
        return f"severity must be one of {wfreview.SEVERITIES}"
    for key in ("file", "description"):
        if not isinstance(f.get(key), str) or not f[key].strip():
            return f"missing {key}"
    if type(f.get("violates_gate", False)) is not bool:
        return "violates_gate must be true or false"
    line = f.get("line")
    if sev in ACTIONABLE:
        if type(line) is not int or line < 1:
            return "missing line (an integer >= 1)"
        for key in ("failure_scenario", "evidence"):
            if not isinstance(f.get(key), str) or not f[key].strip():
                return f"missing {key}"
    elif line is not None and (type(line) is not int or line < 1):
        return "line must be a positive integer"
    path = re.sub(r"^(?:\./)+", "", f["file"].strip().replace("\\", "/"))
    if path not in known:
        return f"file {_clean(path)} is not tracked at HEAD or changed"
    return None


def _shape(f: dict) -> dict:
    out = {k: f[k] for k in _KEEP if k in f}
    out["file"] = re.sub(r"^(?:\./)+", "", f["file"].strip().replace("\\", "/"))
    ev = str(f.get("evidence") or "").strip()
    fs = str(f.get("failure_scenario") or "").strip()
    out["evidence"] = f"{ev}\nFailure scenario: {fs}" if ev and fs else ev or fs
    return out


def _rank(f: dict):
    return (f["severity"], f["file"], f.get("line") or 0)


def screen(findings, known, other_fps=(), cap: int = MAX_NOTES_PER_BOUNDARY):
    """Filter one advisor report. Returns (accepted, rejected, dropped); the last two are lists
    of (finding, reason). Rejected: no usable evidence or an unknown file. Dropped: noise,
    duplicates of this batch or of `other_fps` (never of the advisor's own earlier findings:
    Review re-opens those), and non-blocking findings beyond `cap`. Blockers are never capped.
    Accepted findings are in `Review.report` shape (failure_scenario folded into evidence)."""
    known, other = set(known), set(other_fps)
    rejected, dropped, kept = [], [], []
    for raw in findings:
        why = _reject_reason(raw, known)
        if why:
            rejected.append((raw, why))
            continue
        f = _shape(raw)
        if (not wfreview.is_blocking(f["severity"], f.get("violates_gate", False))
                and _noise(f["severity"], f["description"])):
            dropped.append((raw, "noise"))
            continue
        kept.append((raw, f))
    # Blocking first, so a batch duplicate never hides a blocker behind a note.
    kept.sort(key=lambda p: (not wfreview.is_blocking(p[1]["severity"], p[1].get("violates_gate", False)),
                             _rank(p[1])))
    seen, accepted = set(), []
    for raw, f in kept:
        fp = wfreview.fingerprint(f["file"], f.get("category") or "", f["description"])
        if fp in other:
            dropped.append((raw, "duplicate of a reviewer finding"))
        elif fp in seen:
            dropped.append((raw, "duplicate in this report"))
        else:
            seen.add(fp)
            accepted.append((raw, f))
    notes = 0
    out = []
    for raw, f in accepted:
        if wfreview.is_blocking(f["severity"], f.get("violates_gate", False)):
            out.append(f)
        elif notes < cap:
            notes += 1
            out.append(f)
        else:
            dropped.append((raw, f"over the cap of {cap} notes per boundary"))
    out.sort(key=_rank)
    return out, rejected, dropped
