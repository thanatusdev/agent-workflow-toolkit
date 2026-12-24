"""Output spilling for `exec` and `inspect`: presets, sanitizing, the capture decisions, bounded
excerpts, artifact names and line selection. Pure: no subprocess and no file access (the caller
runs the command, writes the artifact and opens it for inspect).

Sanitizing strips ANSI/OSC sequences and control characters and repairs UTF-8. It does not
redact secrets: artifacts are private files (0600 in a 0700 directory), nothing more.
"""
from __future__ import annotations

import collections
import datetime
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
READ_CHUNK = 65536  # exec reads the child's output in pieces of this size

# One terminal control sequence per match, on decoded text (a C1 control is the character
# U+0080-U+009F). The final byte or terminator is optional, so an unterminated or interrupted
# sequence is removed as far as it goes; a match is open when it reaches the end of the text
# with no terminator (m.lastgroup is None). OSC ends at BEL or ST; DCS, SOS, PM and APC end
# at ST only, a BEL inside them is payload; every string also ends before an ESC.
_OPENER = re.compile(r"[\x1b\x90\x98\x9b-\x9f]")  # checked first: the scan below is slower
_SEQ = re.compile(
    r"(?=[\x1b\x90\x98\x9b-\x9f])(?:(?:\x1b\[|\x9b)[\x20-\x3f]*(?P<csi>[\x40-\x7e])?"
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?P<osc>[\x07\x9c])?"
    r"|(?:\x1b[PX^_]|[\x90\x98\x9e\x9f])[^\x1b\x9c]*(?P<st>\x9c)?"
    r"|\x1b[\x20-\x2f]*(?P<esc>[\x30-\x7e])?)")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_BARE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

PRESETS = {
    "test": r"FAIL|ERROR|Traceback|AssertionError|panicked|failed|Warning\b|warning:"
            r"|^[^\s:]+:\d+:\d+: ",
    "build": r"error[:\[]|warning:|fatal|undefined reference|^[^\s:]+:\d+:\d+: ",
    "diff": r"(?!)",  # diff lists the changed files instead
    "lint": r"^[^\s:]+:\d+(?::\d+)?:",
    "log": r"ERROR|WARN|FATAL|Exception|Warning\b",
    "search": r"^(?:rg|grep|ag|egrep): ",  # tool errors; matches are counted per file
}
PRESETS["generic"] = "|".join(f"(?:{v})" for k, v in PRESETS.items()
                              if k not in ("search", "diff"))
_DIFF_FILE = re.compile(r"^diff --git a/(.*?) b/")
MAX_FILES_SHOWN = 400
MAX_FILES_COUNTED = 1000  # search: files with their own count; the rest are summed
MAX_PHYSICAL_LINE = 65536  # inspect reads a line in pieces of this size
LINE_KEEP = 65536  # bytes of one output line the excerpt examines
LINE_HOLD, HOLD_BACK = 65536, 256  # the sanitizer holds this much of a line; see Sanitizer
ROW_MAX = EXCERPT_LINE + 80  # an excerpt row never exceeds this many characters
MAX_ROWS = HEAD + TAIL + max(DIAG_DIFF, 2 * DIAG) + 8  # nor an excerpt this many rows
MAX_PATH, PROBE_CACHE = 1024, 4096  # search: longest path probed, probe results remembered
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
    """One output line as clean text ending in a newline: UTF-8 repaired, terminal control
    sequences (7-bit and C1) and control characters (except tab) removed, CRLF normalized, a carriage-return
    overwrite (progress bar) reduced to its last segment."""
    text = raw.decode("utf-8", errors="replace").rstrip("\n")
    if _OPENER.search(text):
        text = _SEQ.sub("", text)  # first: a CR inside an OSC must not hide its opener
    if text.endswith("\r"):
        text = text[:-1]
    if "\r" in text:
        text = text.rsplit("\r", 1)[1]
    return _CTRL.sub("", text) + "\n"


def read_line(fh, limit: int = MAX_PHYSICAL_LINE) -> bytes:
    """One physical line from a binary stream (inspect), at most `limit` bytes kept; the rest
    of a longer line is read and replaced by a marker counting the dropped bytes. A line
    without a final newline stays so."""
    limit = max(limit, 1)
    first = fh.readline(limit)
    if not first or first.endswith(b"\n") or len(first) < limit:
        return first
    dropped, last = 0, b""
    while not last.endswith(b"\n"):
        last = fh.readline(MAX_PHYSICAL_LINE)
        if not last:
            break
        dropped += len(last) - last.endswith(b"\n")
    nl = b"\n" if last.endswith(b"\n") else b""
    return first + (f"…[+{dropped} bytes]".encode() if dropped else b"") + nl


def sanitize_block(data: bytes) -> str:
    """Whole output as clean text, exactly as exec saves and prints it (Sanitizer)."""
    clean = Sanitizer()
    return (clean.feed(data) + clean.finish()).decode("utf-8")


def whole_chars(b: bytes) -> bytes:
    """b without a trailing incomplete UTF-8 character."""
    i = len(b)
    while i > 0 and len(b) - i < 3 and b[i - 1] & 0xC0 == 0x80:
        i -= 1
    if i == 0:
        return b
    lead = b[i - 1]
    need = 1 if lead < 0xC0 else 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4
    return b if len(b) - (i - 1) >= need else b[:i - 1]


class Sanitizer:
    """Raw output bytes in, clean UTF-8 bytes out, each line as sanitize does. A line is held
    until its newline, up to LINE_HOLD bytes; a longer one is passed on in pieces (never
    inside a character or a short escape sequence), so a carriage return there drops only
    the part still held. Where the pieces fall depends on the bytes alone, not on how they
    were read, so the result is the same for any chunking."""

    def __init__(self):
        self._buf = bytearray()

    @staticmethod
    def _split(text: str) -> tuple[int, int]:
        """(cut, keep): emit text[:cut], then hold text[:keep] (the opener of a sequence
        that fills the whole hold) in place of the rest. The cut never falls inside a
        sequence; one that fills the whole hold is reduced to its opener, which is all
        the grammar remembers of it, and is removed whole when it ends."""
        k = len(text) - HOLD_BACK
        if _OPENER.search(text) is None:
            return k, 0
        for m in _SEQ.finditer(text):
            if m.start() >= k:
                break
            if m.end() <= k:
                continue
            if m.lastgroup is not None or m.end() < len(text):  # closed
                return (m.end() if m.start() == 0 else m.start()), 0
            if m.start() > 0:
                return m.start(), 0
            return 0, 1 if text[0] != "\x1b" else 2
        return k, 0

    def feed(self, chunk: bytes) -> bytes:
        out, start = [], 0
        while start < len(chunk):
            end = min(len(chunk), start + LINE_HOLD - len(self._buf))
            i = chunk.find(b"\n", start, end)
            if i >= 0:
                self._buf += chunk[start:i]
                out.append(sanitize(bytes(self._buf)))
                self._buf.clear()
                start = i + 1
                continue
            self._buf += chunk[start:end]
            start = end
            if len(self._buf) >= LINE_HOLD:
                text = self._buf.decode("utf-8", "surrogateescape")  # one byte, one character
                cut_at, keep = self._split(text)
                if keep:
                    # keep the incomplete character at the end too: it may be the C2 of an
                    # ST (C2 9C) split here, which must still end the string
                    raw = bytes(self._buf)
                    self._buf[:] = (text[:keep].encode("utf-8", "surrogateescape")
                                    + raw[len(whole_chars(raw)):])
                    continue
                head = text[:cut_at].encode("utf-8", "surrogateescape")
                out.append(sanitize(head)[:-1])
                del self._buf[:len(head)]
        return "".join(out).encode("utf-8")

    def finish(self) -> bytes:
        """The unterminated last line, if any, without a newline."""
        rest = sanitize(bytes(self._buf))[:-1] if self._buf else ""
        self._buf.clear()
        return rest.encode("utf-8")


def cut(line: str, width: int, marker: str = "…[+{} chars]") -> str:
    """A line (no newline) cut to width with a marker for what was dropped."""
    line = line.rstrip("\n")
    if len(line) <= width:
        return line
    return line[:width] + marker.format(len(line) - width)


def artifact_name(stamp: str, argv0: str, rand: str) -> str:
    base = re.sub(r"[^A-Za-z0-9_.-]", "_", os.path.basename(argv0))
    base = re.sub(r"\.{2,}", ".", base)[:32].lstrip(".-_") or "cmd"  # no ".." in an id
    return f"{stamp}-{base}-{rand}"


_ARTIFACT_ID = r"[0-9]{8}T[0-9]{6}Z-(?![.\-_])(?!.*\.\.)[A-Za-z0-9_.\-]{1,32}-[0-9a-f]{6}"
_ARTIFACT_FILE = re.compile(r"(?:(?P<log>" + _ARTIFACT_ID + r")\.log|\.(?P<spool>" + _ARTIFACT_ID
                            + r")\.tmp)\Z")


def artifact_file_kind(name: str) -> str | None:
    """"log" (a finished artifact), "spool" (an unfinished .<id>.tmp) or None: exactly the names
    artifact_name can produce, nothing else."""
    m = _ARTIFACT_FILE.match(name)
    if m is None:
        return None
    try:  # a stamp exec could have written: a real UTC date and time
        datetime.datetime.strptime(name.lstrip(".")[:16], "%Y%m%dT%H%M%SZ")
    except ValueError:
        return None
    return "log" if m.group("log") else "spool"


def bare_artifact_name(arg: str) -> str | None:
    """arg when it is a plain artifact name (no directories, no dot-leading), else None."""
    return arg if _BARE_NAME.match(arg) and ".." not in arg else None


class Excerpt:
    """Bounded-memory digest of an output byte stream: first lines, last lines, diagnostic
    lines with their numbers (and a count of those not kept), plus per-mode summaries.

    Bounds, independent of every exec option: at most LINE_KEEP bytes of a line are examined
    (a diagnostic past them is not seen; the render says which lines were cut), every rendered row is at most ROW_MAX characters and
    a render has at most MAX_ROWS rows. Line numbers are those of the artifact file, whose
    first line is a header, so output line k is shown as k + 1."""

    def __init__(self, mode: str, is_file=None):
        self.mode = mode
        self.is_file = is_file or (lambda path: False)  # search: only real files are counted
        self._probed: dict[str, bool] = {}
        self.unattributed = 0
        self.rx = re.compile(PRESETS[mode])
        self.diag_cap = DIAG_DIFF if mode == "diff" else DIAG
        self.head: list[tuple[int, str]] = []
        self.tail: collections.deque = collections.deque(maxlen=TAIL)
        self.diag: list[tuple[int, str]] = []
        self.diag_total = 0
        self.unscanned, self.first_unscanned = 0, 0  # lines longer than LINE_KEEP
        self.total = 0  # complete lines seen
        self.nbytes = 0  # raw bytes seen
        self._cur = bytearray()  # the open line, at most LINE_KEEP bytes of it
        self._cur_len = 0  # the open line's full length
        self.hunks = 0
        self.changed = 0
        self.changed_files: list[str] = []
        self.files: dict[str, int] = {}
        self.more_files = 0

    @property
    def nlines(self) -> int:
        """Lines so far, counting an open (unterminated) line."""
        return self.total + (1 if self._cur_len else 0)

    def over(self, max_lines: int, max_bytes: int) -> bool:
        """True once the output no longer fits inline. Monotonic: it never turns false."""
        return self.nbytes > max_bytes or self.nlines > max_lines

    def feed(self, chunk: bytes) -> None:
        self.nbytes += len(chunk)
        start = 0
        while start < len(chunk):
            i = chunk.find(b"\n", start)
            end = len(chunk) if i < 0 else i + 1
            self._cur_len += end - start
            room = LINE_KEEP - len(self._cur)
            if room > 0:
                self._cur += chunk[start:min(end, start + room)]
            if i < 0:
                break
            self._close(terminated=True)
            start = end

    def finish(self) -> None:
        """End of stream: an unterminated last line counts as a line."""
        if self._cur_len:
            self._close(terminated=False)

    def _close(self, terminated: bool) -> None:
        raw_len = self._cur_len - terminated
        truncated = len(self._cur) < self._cur_len
        text = sanitize(bytes(self._cur))[:-1]
        self._cur, self._cur_len = bytearray(), 0
        if truncated:
            self.unscanned += 1
            self.first_unscanned = self.first_unscanned or self.total + 2
        self.add(text, raw_len, truncated)

    def _show(self, text: str, raw_len: int, truncated: bool, m) -> str:
        """The row text: cut at EXCERPT_LINE, around a match that lies past the cut."""
        if len(text) <= EXCERPT_LINE and not truncated:
            return text
        lo = m.start() - 20 if m is not None and m.start() >= EXCERPT_LINE - 20 else 0
        return ("…" if lo else "") + text[lo:lo + EXCERPT_LINE] + f"…[line is {raw_len} bytes]"

    def add(self, text: str, raw_len: int | None = None, truncated: bool = False) -> None:
        """One complete output line, sanitized, without its newline."""
        self.total += 1
        n = self.total + 1
        m = self.rx.search(text)
        row = self._show(text, len(text.encode("utf-8")) if raw_len is None else raw_len,
                         truncated, m)
        if len(self.head) < HEAD:
            self.head.append((n, row))
        else:
            self.tail.append((n, row))
            if m is not None:
                self.diag_total += 1
                if len(self.diag) < self.diag_cap:
                    self.diag.append((n, row))
        if self.mode == "diff" and text.startswith("@@"):
            self.hunks += 1
        elif self.mode == "diff" and text.startswith("diff --git"):
            self.changed += 1
            if len(self.changed_files) < MAX_FILES_SHOWN:
                fm = _DIFF_FILE.match(text)
                self.changed_files.append(cut(fm.group(1) if fm else text, EXCERPT_LINE))
        elif self.mode == "search":
            name = self._search_file(text)
            if name is None:
                self.unattributed += 1
            elif name in self.files or len(self.files) < MAX_FILES_COUNTED:
                self.files[name] = self.files.get(name, 0) + 1
            else:
                self.more_files += 1

    def _search_file(self, text: str) -> str | None:
        """The file a match line names (`path:text` or `path:line:text`), or None. A search
        over one file prints bare lines, which can start with `word:` too, so the prefix
        counts only if it names an existing file."""
        i = text.find(":")
        return text[:i] if i > 0 and self._probe(text[:i]) else None

    def _probe(self, path: str) -> bool:
        if len(path) > MAX_PATH:
            return False
        hit = self._probed.get(path)
        if hit is None:
            hit = bool(self.is_file(path))
            if len(self._probed) < PROBE_CACHE:
                self._probed[path] = hit
        return hit

    def render(self, artifact_id: str | None) -> list[str]:
        out = [f"{n}: {t}" for n, t in self.head]
        tail = list(self.tail)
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
            ranked = sorted(self.files.items(), key=lambda kv: (-kv[1], kv[0]))
            out += [f"{c:6d} {name}" for name, c in ranked[:DIAG]]
            rest = sum(c for _, c in ranked[DIAG:]) + self.more_files
            if rest:
                out.append(f"{rest:6d} lines in {max(len(ranked) - DIAG, 0)}"
                           f"{'+' if self.more_files else ''} more files not shown")
            if self.unattributed:
                out.append(f"{self.unattributed:6d} lines not attributed to a file")
        out += [f"{n}: {t}" for n, t in diag]
        hidden = self.diag_total - len(self.diag)
        if hidden > 0:
            hint = f"aw inspect {artifact_id} --grep ..." if artifact_id else "rerun with more room"
            out.append(f"{hidden} more error/warning lines not shown; {hint}")
        if self.unscanned:
            n = self.first_unscanned
            hint = f"aw inspect {artifact_id} --lines {n}:{n}" if artifact_id else "rerun"
            out.append(f"{self.unscanned} lines over {LINE_KEEP // 1024} KiB not fully scanned "
                       f"for diagnostics (first: line {n}); {hint}")
        if tail and (diag or omitted > 0):
            out.append("--- tail ---")
        out += [f"{n}: {t}" for n, t in tail]
        return [r if len(r) <= ROW_MAX else r[:ROW_MAX - 1] + "…" for r in out]


class Capture:
    """The exec capture decisions, over raw output bytes and free of I/O.

    The output is cleaned first (Sanitizer); everything below is about the clean bytes, which
    are what exec prints inline and what the artifact holds. Three independent bounds: the
    inline threshold (max_lines, max_bytes) decides between printing the output and spilling
    it; the artifact cap bounds the payload saved, always the longest prefix of the clean
    output that is at most cap bytes and ends on a character boundary (mid-line if need be);
    the excerpt has its own fixed bounds (Excerpt)."""

    def __init__(self, max_lines: int, max_bytes: int, artifact_cap: int, excerpt: Excerpt):
        self.max_lines, self.max_bytes, self.cap = max_lines, max_bytes, artifact_cap
        self.excerpt = excerpt
        self.clean = Sanitizer()
        self.inline: bytearray | None = bytearray()  # clean bytes; None once spilled
        self.saved = 0
        self.capped = False

    @property
    def spilled(self) -> bool:
        return self.inline is None

    def feed(self, chunk: bytes) -> bytes:
        """The bytes to append to the artifact for this raw chunk: nothing while the output
        still fits inline, the whole buffered output once it crosses the threshold, then the
        rest as it comes, all cut at the artifact cap."""
        return self._take(self.clean.feed(chunk))

    def finish(self) -> bytes:
        """End of stream: the last bytes to append (an unterminated last line may still
        cross the threshold)."""
        data = self._take(self.clean.finish())
        self.excerpt.finish()
        return data

    def _take(self, clean: bytes) -> bytes:
        self.excerpt.feed(clean)
        if self.inline is not None:
            self.inline += clean
            if not self.excerpt.over(self.max_lines, self.max_bytes):
                return b""
            clean, self.inline = bytes(self.inline), None
        if self.capped:
            return b""
        room = max(self.cap - self.saved, 0)
        part = clean[:room]
        if len(clean) > room:
            self.capped = True
            part = whole_chars(part)
        self.saved += len(part)
        return part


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


def _inspect_row(line: str, m) -> str:
    """A line cut to INSPECT_LINE; for --grep, around the match `m` (found on the line as
    read, newline included) when it reaches past the cut."""
    line = line.rstrip("\n")
    if m is None or len(line) <= INSPECT_LINE or m.end() <= INSPECT_LINE:
        return cut(line, INSPECT_LINE)
    lo = max(m.start() - 20, 0)
    hi = lo + INSPECT_LINE
    return f"…{line[lo:hi]}" + (f"…[+{len(line) - hi} chars]" if hi < len(line) else "")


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
        m = rx.search(line) if rx is not None else None
        if rx is not None and m is None:
            continue
        matches += 1
        if truncated or (rx is not None and matches > max_matches):
            continue
        row = f"{n}: {_inspect_row(line, m)}"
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
