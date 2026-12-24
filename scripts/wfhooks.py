"""Policy hooks (#69): user-configured programs run at launch and handoff boundaries.

Standalone and standard-library only. `validate` and `load` read the global hooks.json (data,
never code); `run` executes one hook argv-only (never a shell) with a timeout and fixed exit
semantics: 0 allow, 1 warn, 2 block, anything else (timeout, signal, other code, exec failure)
block. The caller decides what a verdict means for its event and never calls `run` in a dry run
or while it holds the ledger, launch or owner lock.
"""
from __future__ import annotations

import errno
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
from typing import NamedTuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wfgraph import providers  # noqa: E402
import wfmetrics  # noqa: E402

EVENTS = ("pre-launch", "post-check", "pre-handoff", "on-budget")
SHELLS = frozenset({"sh", "bash", "zsh", "fish", "dash", "ksh", "mksh", "csh", "tcsh", "pwsh",
                    "powershell", "env", "busybox"})
MAX_HOOKS = 16
MAX_ARGV = 32
MAX_ARG_CHARS = 4096
MAX_FILE_BYTES = 65536
TAIL_BYTES = 4096
LINE_CHARS = 200
DEFAULT_TIMEOUT = 10
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_KEYS = {"name", "event", "argv", "timeout_seconds"}


class HookError(ValueError):
    """hooks.json is invalid, unreadable or unsafe."""


class Outcome(NamedTuple):
    verdict: str  # "allow", "warn" or "block"
    code: int | None  # exit code; None for a timeout, signal or exec failure
    line: str  # first line of output (or the block reason), already safe to print


def validate(doc, path: str) -> list:
    """The normalized hook list of a parsed hooks.json; raises HookError naming path and field."""
    def bad(field, why):
        raise HookError(f"{path}: {field}: {why}")

    if not isinstance(doc, dict):
        bad("document", "must be an object")
    extra = sorted(set(doc) - {"version", "hooks"})
    if extra:
        bad(extra[0], "unknown key")
    if doc.get("version") != 1 or isinstance(doc.get("version"), bool):
        bad("version", "must be 1")
    hooks = doc.get("hooks")
    if not isinstance(hooks, list):
        bad("hooks", "must be a list")
    if len(hooks) > MAX_HOOKS:
        bad("hooks", f"at most {MAX_HOOKS} hooks")
    out, seen = [], set()
    for i, h in enumerate(hooks):
        where = f"hooks[{i}]"
        if not isinstance(h, dict):
            bad(where, "must be an object")
        extra = sorted(set(h) - _KEYS)
        if extra:
            bad(f"{where}.{extra[0]}", "unknown key")
        name = h.get("name")
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            bad(f"{where}.name", "must match ^[a-z][a-z0-9-]{0,31}$")
        if name in seen:
            bad(f"{where}.name", f"duplicate name {name}")
        seen.add(name)
        if h.get("event") not in EVENTS:
            bad(f"{where}.event", "must be one of " + ", ".join(EVENTS))
        argv = h.get("argv")
        if not isinstance(argv, list) or not 1 <= len(argv) <= MAX_ARGV:
            bad(f"{where}.argv", f"must be a list of 1 to {MAX_ARGV} strings")
        for j, a in enumerate(argv):
            if not isinstance(a, str) or not a or "\0" in a or len(a) > MAX_ARG_CHARS:
                bad(f"{where}.argv[{j}]", f"must be a non-empty string of at most "
                    f"{MAX_ARG_CHARS} characters without NUL")
        if not os.path.isabs(argv[0]):
            bad(f"{where}.argv[0]", "must be an absolute path")
        if os.path.basename(argv[0]).lower() in SHELLS:
            bad(f"{where}.argv[0]", "a shell or env is not allowed")
        timeout = h.get("timeout_seconds", DEFAULT_TIMEOUT)
        if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 120:
            bad(f"{where}.timeout_seconds", "must be an integer from 1 to 120")
        out.append({"name": name, "event": h["event"], "argv": list(argv),
                    "timeout_seconds": timeout})
    return out


def load(path: str):
    """The validated hooks of `path`, or None when the file does not exist. Raises HookError for
    a symlink, a non-regular, oversize, foreign-owned or group/world-writable file, or bad
    content: a tampered policy file must refuse, never silently not apply."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise HookError(f"{path}: is a symlink; not followed")
        raise HookError(f"{path}: cannot be read: {exc.strerror or exc}")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise HookError(f"{path}: is not a regular file")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise HookError(f"{path}: is not owned by the current user")
        if st.st_mode & 0o022:
            raise HookError(f"{path}: is group- or world-writable")
        if st.st_size > MAX_FILE_BYTES:
            raise HookError(f"{path}: larger than {MAX_FILE_BYTES} bytes")
        raw = b""
        while len(raw) <= MAX_FILE_BYTES:
            more = os.read(fd, MAX_FILE_BYTES + 1 - len(raw))
            if not more:
                break
            raw += more
    except OSError as exc:
        raise HookError(f"{path}: cannot be read: {exc.strerror or exc}")
    finally:
        os.close(fd)
    if len(raw) > MAX_FILE_BYTES:
        raise HookError(f"{path}: larger than {MAX_FILE_BYTES} bytes")
    try:
        doc = providers.load_json(raw.decode("utf-8"))
    except ValueError as exc:  # includes UnicodeDecodeError
        raise HookError(f"{path}: not valid JSON: {exc}")
    return validate(doc, path)


_SECRET_KEY = re.compile(r"token|secret|passw|passwd|pwd|api[-_]?key|auth|credential|bearer|"
                         r"private[-_]?key|cookie", re.I)
REDACTED = "[redacted]"


def _looks_secret(s: str) -> bool:
    return any(m in s for m in wfmetrics.SECRET_MARKERS) or bool(wfmetrics._LONG_RUN.search(s))


def _safe_key(a: str) -> bool:
    """True when `a` is KEY=VALUE with a short, plain KEY (nothing secret-shaped in it) and a
    non-empty VALUE, so the key may be shown and only the value hidden."""
    key, eq, val = a.partition("=")
    return bool(eq and val) and len(key) <= 32 and not _looks_secret(key)


def redact_argv(argv: list) -> list:
    """argv with secret-shaped arguments replaced: a value that looks like a credential, the value
    of `--token=VALUE` or `KEY=VALUE` when the key names a secret (or the value looks like one),
    and the argument after a bare `--token` flag. argv is shown in a dry run, so a secret put there
    would otherwise reach the terminal and logs."""
    out, hide_next = list(argv[:1]), False  # argv[0] is a path, shown as is
    for a in argv[1:]:
        if hide_next:
            out.append(REDACTED)
            hide_next = False
        elif _looks_secret(a) and not _safe_key(a):  # the whole argument first: no part is shown
            out.append(REDACTED)
        elif "=" in a and not a.startswith("="):
            key, _, val = a.partition("=")
            hide = _SECRET_KEY.search(key) or _looks_secret(val) or _looks_secret(a)
            out.append(f"{key}={REDACTED}" if hide else a)
        else:
            out.append(a)
            hide_next = a.startswith("-") and bool(_SECRET_KEY.search(a))
    return out


def describe_dry(hook: dict) -> str:
    """The line a dry run prints instead of running the hook. Secret-shaped arguments are
    replaced; put no secret in argv."""
    argv = providers.visible(shlex.join(redact_argv(hook["argv"])))
    return (f"policy hook {hook['event']} {hook['name']}: would run {argv} "
            f"(timeout {hook['timeout_seconds']}s); not run in a dry run")


def _preflight(argv0: str):
    """A block reason for an argv[0] that is not a safe executable, else None."""
    try:
        st = os.stat(argv0)
    except OSError as exc:
        return f"{argv0} cannot be run: {exc.strerror or exc}"
    if not stat.S_ISREG(st.st_mode):
        return f"{argv0} is not a regular file"
    if not os.access(argv0, os.X_OK):
        return f"{argv0} is not executable"
    if st.st_mode & 0o022:
        return f"{argv0} is group- or world-writable"
    return None


def _kill_group(proc) -> None:
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(5)
    except Exception:  # noqa: BLE001 - nothing more to do for a process that will not die
        pass


def _first_line(out) -> str:
    """First non-empty line of the output tail, at most LINE_CHARS, safe to print."""
    for ln in out.decode("utf-8", "replace").splitlines():
        if ln.strip():
            return providers.visible(ln.strip()[:LINE_CHARS])
    return ""


def _tail(f) -> bytes:
    f.flush()
    size = os.fstat(f.fileno()).st_size
    f.seek(max(0, size - TAIL_BYTES))
    return f.read(TAIL_BYTES)


def run(hook: dict, payload: dict, env: dict, cwd: str) -> Outcome:
    """Run one hook. Never raises for a failing hook (that is a block); KeyboardInterrupt kills
    the hook's process group and propagates."""
    why = _preflight(hook["argv"][0])
    if why:
        return Outcome("block", None, providers.visible(why)[:LINE_CHARS])
    child_env = dict(env)
    child_env["AW_HOOK_EVENT"] = hook["event"]
    data = json.dumps(payload).encode("utf-8")
    # the payload is a file, not a pipe: a hook that never reads stdin cannot block aw on a write
    # before the timer starts, and the timeout below covers the whole run
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as stdin:
        stdin.write(data)
        stdin.seek(0)
        try:
            proc = subprocess.Popen(hook["argv"], shell=False, stdin=stdin, stdout=out,
                                    stderr=subprocess.STDOUT, start_new_session=True, cwd=cwd,
                                    env=child_env)
        except (OSError, ValueError) as exc:
            return Outcome("block", None,
                           providers.visible(f"cannot start: {exc.strerror or exc}")[:LINE_CHARS])
        try:
            try:
                code = proc.wait(timeout=hook["timeout_seconds"])
            except subprocess.TimeoutExpired:
                _kill_group(proc)
                return Outcome("block", None, f"timed out after {hook['timeout_seconds']}s")
        except BaseException:
            _kill_group(proc)
            raise
        line = _first_line(_tail(out))
    if code == 0:
        return Outcome("allow", 0, line)
    if code == 1:
        return Outcome("warn", 1, line)
    if code == 2:
        return Outcome("block", 2, line)
    reason = f"killed by signal {-code}" if code < 0 else f"unexpected exit code {code}"
    return Outcome("block", code, f"{reason}: {line}" if line else reason)
