"""Output spilling for `exec` and `inspect`: presets, sanitizing, bounded excerpts, artifact
names and line selection. Pure: no subprocess and no file access (the caller runs the command,
writes the artifact and opens it for inspect).

Sanitizing strips ANSI/OSC sequences and control characters and repairs UTF-8. It does not
redact secrets: artifacts are private files (0600 in a 0700 directory), nothing more.
"""
from __future__ import annotations

import collections
import os
import re

MODES = ("auto", "build", "test", "diff", "log", "lint", "search", "generic")
DEFAULT_MAX_LINES = 200
DEFAULT_MAX_BYTES = 16 * 1024
DEFAULT_ARTIFACT_CAP = 50 * 1024 * 1024
HEAD, TAIL, DIAG, DIAG_DIFF = 20, 30, 40, 400  # excerpt budgets, in lines
EXCERPT_LINE = 160  # an excerpt line is cut here
INSPECT_DEFAULT = (1, 100)
INSPECT_MAX_LINES = 500
INSPECT_DEFAULT_MATCHES, INSPECT_MAX_MATCHES = 50, 500
INSPECT_MAX_BYTES = 64 * 1024
INSPECT_LINE = 2000
READ_CHUNK = 65536

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]?")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_BARE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

PRESETS = {
    "test": r"FAIL|ERROR|Traceback|AssertionError|panicked|failed",
    "build": r"error[:\[]|warning:|fatal|undefined reference",
    "diff": r"(?!)",  # diff lists the changed files instead
    "lint": r"^[^\s:]+:\d+(?::\d+)?:",
    "log": r"ERROR|WARN|FATAL|Exception",
    "search": r"^(?:rg|grep|ag|egrep): ",  # tool errors; matches are counted per file
}
PRESETS["generic"] = "|".join(f"(?:{v})" for k, v in PRESETS.items()
                              if k not in ("search", "diff"))
_SEARCH_LINENO = re.compile(r"^([^:\n]+?):\d+:")  # path:line:text; the path may hold spaces
_SEARCH_FILE = re.compile(r"^([^\s:][^\s:]*):")  # path:text, no whitespace in the path
_DIFF_FILE = re.compile(r"^diff --git a/(.*?) b/")
MAX_FILES_SHOWN = 400
MAX_PHYSICAL_LINE = 65536
_BASE_MODES = {"rg": "search", "grep": "search", "egrep": "search", "ag": "search",
               "pytest": "test", "jest": "test", "vitest": "test", "make": "build",
               "tsc": "build", "gcc": "build", "g++": "build", "clang": "build",
               "ruff": "lint", "eslint": "lint", "mypy": "lint", "flake8": "lint",
               "pylint": "lint"}
_SUB_MODES = {"git": {"diff": "diff", "show": "diff", "grep": "search"},
              "cargo": {"build": "build", "check": "build", "test": "test", "clippy": "lint"},
              "npm": {"test": "test", "build": "build", "lint": "lint"},
              "go": {"build": "build", "test": "test", "vet": "lint"}}


def detect_mode(argv: list[str]) -> str:
    """The preset for a command, from a fixed table keyed on argv[0] (and argv[1])."""
    if not argv:
        return "generic"
    base = os.path.basename(argv[0])
    if base.startswith("python") and argv[1:3] == ["-m", "unittest"]:
        return "test"
    if base.startswith("python") and argv[1:3] == ["-m", "pytest"]:
        return "test"
    if base == "git" and argv[1:3] == ["log", "-p"]:
        return "diff"
    if base in _SUB_MODES:
        sub = next((a for a in argv[1:] if not a.startswith("-")), "")
        return _SUB_MODES[base].get(sub, "generic")
    return _BASE_MODES.get(base, "generic")


def sanitize(raw: bytes) -> str:
    """One output line as clean text ending in a newline: UTF-8 repaired, ANSI/OSC sequences
    and control characters (except tab) removed, CRLF normalized, a carriage-return
    overwrite (progress bar) reduced to its last segment."""
    text = raw.decode("utf-8", errors="replace").rstrip("\n")
    if text.endswith("\r"):
        text = text[:-1]
    if "\r" in text:
        text = text.rsplit("\r", 1)[1]
    return _CTRL.sub("", _ANSI.sub("", text)) + "\n"


def read_line(fh, limit: int = MAX_PHYSICAL_LINE) -> bytes:
    """One physical line from a binary stream, at most `limit` bytes kept (memory is bounded by
    it); the rest of a longer line is read and replaced by a marker. A line without a final
    newline stays so."""
    limit = max(limit, 1)
    first = fh.readline(limit)
    if not first or first.endswith(b"\n") or len(first) < limit:
        return first
    dropped, last = 0, first
    while not last.endswith(b"\n"):
        last = fh.readline(MAX_PHYSICAL_LINE)
        if not last:
            break
        dropped += len(last)
    nl = b"\n" if last.endswith(b"\n") else b""
    return first + f"…[+{dropped} bytes]".encode() + nl


def cut(line: str, width: int, marker: str = "…[+{} chars]") -> str:
    """A line (no newline) cut to width with a marker for what was dropped."""
    line = line.rstrip("\n")
    if len(line) <= width:
        return line
    return line[:width] + marker.format(len(line) - width)


def cut_around(line: str, rx, width: int = EXCERPT_LINE) -> str:
    """Like cut, but a match past the cut stays visible."""
    line = line.rstrip("\n")
    m = rx.search(line)
    if len(line) <= width or m is None or m.start() < width - 20:
        return cut(line, width)
    lo = max(0, m.start() - 20)
    return "…" + cut(line[lo:], width - 1)


def artifact_name(stamp: str, argv0: str, rand: str) -> str:
    base = re.sub(r"[^A-Za-z0-9_.-]", "_", os.path.basename(argv0))
    base = re.sub(r"\.{2,}", ".", base)[:32].lstrip(".-_") or "cmd"  # no ".." in an id
    return f"{stamp}-{base}-{rand}"


def bare_artifact_name(arg: str) -> str | None:
    """arg when it is a plain artifact name (no directories, no dot-leading), else None."""
    return arg if _BARE_NAME.match(arg) and ".." not in arg else None


class Excerpt:
    """Bounded-memory digest of a stream: first lines, last lines, diagnostic lines with their
    numbers (and a count of those not kept). Line numbers are those of the artifact file, whose
    first line is a header, so output line k is shown as k + 1."""

    def __init__(self, mode: str, roots: tuple = ()):
        self.mode = mode
        self.roots = tuple(r for r in roots if r)  # existing paths named on the command line
        self.unattributed = 0
        self.rx = re.compile(PRESETS[mode])
        self.diag_cap = DIAG_DIFF if mode == "diff" else DIAG
        self.head: list[tuple[int, str]] = []
        self.tail: collections.deque = collections.deque(maxlen=TAIL)
        self.diag: list[tuple[int, str]] = []
        self.diag_total = 0
        self.total = 0
        self.hunks = 0
        self.changed = 0
        self.changed_files: list[str] = []
        self.files: dict[str, int] = {}
        self.more_files = 0

    def add(self, line: str) -> None:
        self.total += 1
        n = self.total + 1
        text = cut_around(line, self.rx)  # a diagnostic past the cut stays visible
        if len(self.head) < HEAD:
            self.head.append((n, text))
        else:
            self.tail.append((n, text))
            if self.rx.search(line):
                self.diag_total += 1
                if len(self.diag) < self.diag_cap:
                    self.diag.append((n, cut_around(line, self.rx)))
        if self.mode == "diff" and line.startswith("@@"):
            self.hunks += 1
        elif self.mode == "diff" and line.startswith("diff --git"):
            self.changed += 1
            if len(self.changed_files) < MAX_FILES_SHOWN:
                m = _DIFF_FILE.match(line)
                self.changed_files.append(cut(m.group(1) if m else line, EXCERPT_LINE))
        elif self.mode == "search":
            name = self._search_file(line)
            if name is None:
                self.unattributed += 1
            elif name in self.files or len(self.files) < 1000:
                self.files[name] = self.files.get(name, 0) + 1
            else:
                self.more_files += 1

    def _search_file(self, line: str) -> str | None:
        for r in self.roots:
            base = r.rstrip("/") or "/"
            if line.startswith(r + ":"):
                return r
            if line.startswith(base.rstrip("/") + "/"):
                end = line.find(":", len(base))
                if end > 0:
                    return line[:end]
        m = _SEARCH_LINENO.match(line) or _SEARCH_FILE.match(line)
        return m.group(1) if m else None

    def render(self, artifact_id: str | None) -> list[str]:
        out = [f"{n}: {t}" for n, t in self.head]
        tail = [(n, t) for n, t in self.tail]
        shown_tail = {n for n, _ in tail}
        omitted = self.total - len(self.head) - len(tail)
        if omitted > 0:
            out.append(f"… {omitted} lines omitted …")
        diag = [(n, t) for n, t in self.diag if n not in shown_tail]
        if self.mode == "diff":
            out.append(f"--- diff summary: {self.changed} files changed, {self.hunks} hunks ---")
            out += [f"  {f}" for f in self.changed_files]
            if self.changed > len(self.changed_files):
                hint = f"aw inspect {artifact_id} --grep '^diff --git'" if artifact_id \
                    else "rerun with --max-lines larger"
                out.append(f"{self.changed - len(self.changed_files)} more changed files not "
                           f"shown; {hint}")
        elif diag or self.files or self.unattributed:
            out.append(f"--- {self.mode} summary ---")
        if self.mode == "search":
            for name, c in sorted(self.files.items(), key=lambda kv: (-kv[1], kv[0]))[:DIAG]:
                out.append(f"{c:6d} {name}")
            if len(self.files) > DIAG or self.more_files:
                out.append(f"… {len(self.files) - DIAG if len(self.files) > DIAG else 0}"
                           f"{' + ' + str(self.more_files) if self.more_files else ''}"
                           " more files not shown")
            if self.unattributed:
                out.append(f"{self.unattributed:6d} lines not attributed to a file")
        out += [f"{n}: {t}" for n, t in diag]
        hidden = self.diag_total - len(self.diag)
        if hidden > 0:
            hint = f"aw inspect {artifact_id} --grep ..." if artifact_id else "rerun with more room"
            out.append(f"{hidden} more error/warning lines not shown; {hint}")
        if tail and (diag or omitted > 0):
            out.append("--- tail ---")
        out += [f"{n}: {t}" for n, t in tail]
        return out


def parse_span(spec: str) -> tuple[int, int | None]:
    """'START:END' (either side optional) as 1-based inclusive numbers; ValueError if bad."""
    a, sep, b = spec.partition(":")
    if not sep:
        raise ValueError(f"--lines takes START:END, got {spec!r}")
    start = int(a) if a else 1
    end = int(b) if b else None
    if start < 1 or (end is not None and end < start):
        raise ValueError(f"--lines {spec!r}: need 1 <= START <= END")
    return start, end


def inspect_lines(lines, span: tuple[int, int | None] | None, grep: str | None,
                  max_matches: int, ignore_case: bool) -> tuple[list[str], str]:
    """Selected numbered lines from an iterable of lines, bounded in count and size.
    Returns (output lines, status): status is "ok", "empty" (nothing matched or the range is
    past the end). Notices about caps are part of the output."""
    rx = re.compile(grep, re.I if ignore_case else 0) if grep else None
    if span is None:
        span = (1, None) if rx else INSPECT_DEFAULT
    start, end = span
    notes, out, size, matches, total = [], [], 0, 0, 0
    if rx is None:
        if end is None or end - start + 1 > INSPECT_MAX_LINES:
            end = start + INSPECT_MAX_LINES - 1
            notes.append(f"[aw inspect] span capped to {INSPECT_MAX_LINES} lines "
                         f"({start}:{end})")
    truncated = False
    for n, line in enumerate(lines, 1):
        total = n
        if n < start:
            continue
        if end is not None and n > end:
            if rx is None:
                break
            continue
        if rx is not None and not rx.search(line):
            continue
        matches += 1
        if truncated or (rx is not None and matches > max_matches):
            continue
        row = f"{n}: {cut(line, INSPECT_LINE)}"
        rb = len(row.encode("utf-8")) + 1
        if size + rb > INSPECT_MAX_BYTES - 256:  # leaves room for the notices
            truncated = True
            continue
        size += rb
        out.append(row)
    if rx is not None and matches > len(out):
        notes.append(f"{matches - len(out)} more matches not shown "
                     f"({'size cap' if truncated else 'raise --max-matches or narrow the pattern'})")
    elif truncated:
        notes.append("[aw inspect] output cut at 64 KiB")
    if not out:
        why = "no matches" if rx else f"range starts past the end (file has {total} lines)"
        return [f"[aw inspect] {why}"], "empty"
    return out + notes, "ok"
