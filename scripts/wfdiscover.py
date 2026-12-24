"""Context discovery for `workflow.py discover`: which files to read first for a task.

No subprocess and no network: git comes in through the caller. This module reads repo files
(never through a symlink, only a bounded prefix) and builds, ranks and renders the manifest. The
exclusion test (`classify`), the import scanners and the renderer are pure.
"""
from __future__ import annotations

import errno
import hashlib
import json
import ntpath
import os
import posixpath
import re
import shutil
import time

import wfspill

SNIFF_BYTES = 4096
IMPORT_BYTES = 256 * 1024
MAX_SEEDS = 1000  # candidates examined; more is reported as truncated
MAX_DOCS = 10
LISTING_CAP = 200_000
GREP_CAP = 4 * 1024 * 1024
LISTING_BYTES = 32 * 1024 * 1024  # read cap of the listing: about 200 000 paths of 160 bytes
REASONS_SHOWN = 3
CACHE_VERSION = 1
CACHE_MAX_BYTES = 32 * 1024 * 1024
RACY_NS = 2_000_000_000  # an entry this close to the cache's write time may hide a later edit

EXCLUDED_DIRS = ("node_modules", "vendor", "third_party", "bower_components", ".venv", "venv",
                 "__pycache__", "dist", "build", "out", "target", ".next", ".nuxt", "coverage",
                 ".tox", ".mypy_cache", ".pytest_cache", ".gradle")
LOCKFILES = frozenset(("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Cargo.lock",
                       "poetry.lock", "Pipfile.lock", "composer.lock", "Gemfile.lock", "go.sum",
                       "uv.lock"))
GENERATED_SUFFIXES = (".min.js", ".min.css", ".map", ".pb.go", "_pb2.py")
# Built from pieces so this file does not carry the markers it looks for.
_HEADER = re.compile(r"@gener" r"ated|Code generated .*DO NOT EDIT|<auto-" r"generated")

LANGS = {".py": "python", ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js", ".ts": "ts",
         ".tsx": "ts", ".go": "go", ".rs": "rust", ".c": "c", ".h": "c", ".cc": "cpp",
         ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp", ".java": "java"}
LSP = (("python", ("pyright-langserver", "basedpyright-langserver", "pylsp",
                   "jedi-language-server")),
       ("js/ts", ("typescript-language-server", "vtsls")),
       ("go", ("gopls",)), ("rust", ("rust-analyzer",)), ("c/cpp", ("clangd", "ccls")),
       ("java", ("jdtls",)))
LSP_GROUP = {"python": "python", "js": "js/ts", "ts": "js/ts", "go": "go", "rust": "rust",
             "c": "c/cpp", "cpp": "c/cpp", "java": "java"}
JS_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
DOC_NAMES = ("AGENTS.md", "README.md", "ARCHITECTURE.md")


def lang_of(path: str) -> str:
    return LANGS.get(posixpath.splitext(path)[1].lower(), "other")


def classify(path: str, attrs, head: bytes | None) -> str | None:
    """Why a file is left out by default, or None. `attrs` is the set of linguist attributes
    that are on for the path; `head` the first bytes (None: judge by the path alone)."""
    parts = path.split("/")
    for d in parts[:-1]:
        if d in EXCLUDED_DIRS:
            return f"directory {d}"
    name = parts[-1]
    if name in LOCKFILES:
        return "lockfile"
    for suffix in GENERATED_SUFFIXES:
        if name.endswith(suffix):
            return "generated suffix"
    for a in ("linguist-generated", "linguist-vendored"):
        if a in attrs:
            return a
    if head is not None:
        if b"\0" in head[:SNIFF_BYTES]:
            return "binary"
        if _HEADER.search(head[:SNIFF_BYTES].decode("utf-8", "replace")):
            return "generated header"
    return None


def printable_path(path: str) -> bool:
    """A path a workflow task's `docs` accepts: the rules of wfgraph.validate for a path (printable,
    no backslash, within 1024 characters and 64 parts, no drive prefix such as `a:b.py`)."""
    if not path.isprintable() or "\\" in path or len(path) > 1024:
        return False
    if sum(1 for x in path.split("/") if x not in ("", ".")) > 64:
        return False
    if ntpath.splitdrive(path)[0] or ntpath.splitdrive(posixpath.normpath(path))[0]:
        return False
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


# ------------------------------------------------------------------------------ file reading

def read_prefix(top: str, rel: str, limit: int):
    """(size, bytes) of a regular file below `top`, read through descriptors with no symlink
    followed at any component; or the string "symlink", "missing" or "irregular"."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    dflags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    parts = rel.split("/")
    dfd = None
    try:
        dfd = os.open(top, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        for d in parts[:-1]:
            nfd = os.open(d, dflags, dir_fd=dfd)
            os.close(dfd)
            dfd = nfd
        fd = os.open(parts[-1], flags, dir_fd=dfd)
    except OSError as exc:
        if dfd is not None:
            os.close(dfd)
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            return "symlink"
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return "missing"
        return "irregular"
    try:
        st = os.fstat(fd)
        if (st.st_mode & 0o170000) != 0o100000:
            return "irregular"
        data = b""
        while len(data) < limit:
            chunk = os.read(fd, min(65536, limit - len(data)))
            if not chunk:
                break
            data += chunk
        return st.st_size, data
    finally:
        os.close(fd)
        os.close(dfd)


# ------------------------------------------------------------------------------ imports

_PY_IMPORT = re.compile(r"^[ \t]*import[ \t]+([^\n#;]+)", re.M)
_PY_FROM = re.compile(r"^[ \t]*from[ \t]+(\.*)([\w.]*)[ \t]+import[ \t]+([^\n#;]*)", re.M)
_JS_FROM = re.compile(r"""\bfrom\s*['"]([^'"\n]+)['"]""")
_JS_BARE = re.compile(r"""\bimport\s*['"]([^'"\n]+)['"]""")
_JS_CALL = re.compile(r"""\b(?:import|require)\s*\(\s*['"]([^'"\n]+)['"]\s*\)""")
_C_INCLUDE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*"([^"\n]+)"', re.M)


def _join(base: str, rel: str) -> str | None:
    """base/rel normalized, or None when it leaves the repository."""
    p = posixpath.normpath(posixpath.join(base, rel))
    return None if p.startswith("..") or p.startswith("/") else p


def _python(path: str, text: str, listing) -> set:
    here = posixpath.dirname(path)
    out = set()

    def module(bases, dotted):
        sub = dotted.replace(".", "/")
        for b in bases:
            for cand in ((f"{sub}.py", f"{sub}/__init__.py") if sub else ("__init__.py",)):
                p = _join(b, cand)
                if p in listing:
                    return p
        return None

    roots = (here, "", "src")
    for m in _PY_IMPORT.finditer(text):
        for item in m.group(1).split(","):
            name = item.strip().split(" as ")[0].strip()
            if re.fullmatch(r"[\w.]+", name):
                hit = module(roots, name)
                if hit:
                    out.add(hit)
    for m in _PY_FROM.finditer(text):
        dots, name, names = m.groups()
        bases = roots
        if dots:
            base = here
            for _ in range(len(dots) - 1):
                base = posixpath.dirname(base)
            bases = (base,)
        hit = module(bases, name) if name else None
        if hit:
            out.add(hit)
        for n in names.strip("() \t").split(","):  # `from pkg import module`
            n = n.strip().split(" as ")[0].strip()
            if re.fullmatch(r"\w+", n):
                sub = module(bases, f"{name}.{n}" if name else n)
                if sub:
                    out.add(sub)
    return out


def _js(path: str, text: str, listing) -> set:
    here = posixpath.dirname(path)
    out = set()
    specs = {m.group(1) for rx in (_JS_FROM, _JS_BARE, _JS_CALL) for m in rx.finditer(text)}
    for spec in specs:
        if not (spec.startswith("./") or spec.startswith("../")):
            continue
        base = _join(here, spec.split("?")[0])
        if base is None:
            continue
        stem = base
        for ext in (".js", ".jsx", ".mjs", ".cjs"):  # `./a.js` often means a.ts
            if base.endswith(ext):
                stem = base[:-len(ext)]
        cands = [base] + [stem + e for e in JS_EXT] + [f"{base}/index{e}" for e in JS_EXT]
        for c in cands:
            if c in listing:
                out.add(c)
                break
    return out


def _c(path: str, text: str, listing) -> set:
    here = posixpath.dirname(path)
    out = set()
    for m in _C_INCLUDE.finditer(text):
        for base in (here, ""):
            p = _join(base, m.group(1))
            if p in listing:
                out.add(p)
                break
    return out


_SCANNERS = {"python": _python, "js": _js, "ts": _js, "c": _c, "cpp": _c}


def scan_imports(path: str, lang: str, text: str, listing) -> list | None:
    """The listed files `text` (the start of `path`) imports directly, sorted; None for a
    language that is not parsed. Line-based regexes: no `ast`, so the answer does not depend on
    the Python version running it."""
    scan = _SCANNERS.get(lang)
    if scan is None:
        return None
    return sorted(scan(path, text, listing) - {path})


# ------------------------------------------------------------------------------ docs, LSP

def docs_for(seeds, listing) -> list:
    """The docs to read first: the root AGENTS.md (CLAUDE.md without one), the architecture
    doc, then the nearest README/AGENTS/ARCHITECTURE directory of each seed. At most 10."""
    out = []

    def add(p):
        if p in listing and p not in out:
            out.append(p)

    add("AGENTS.md" if "AGENTS.md" in listing else "CLAUDE.md")
    add("docs/agent/ARCHITECTURE.md")
    for seed in seeds:
        d = posixpath.dirname(seed)
        while True:
            found = [posixpath.join(d, n) for n in DOC_NAMES if posixpath.join(d, n) in listing]
            if found or not d:
                for p in found:
                    add(p)
                break
            d = posixpath.dirname(d)
    return out[:MAX_DOCS]


def detect_lsp(langs, path: str | None) -> dict:
    """{group: [servers found on PATH]} for the groups among `langs`. Nothing is executed."""
    present = {LSP_GROUP[l] for l in langs if l in LSP_GROUP}
    return {g: [n for n in names if shutil.which(n, path=path)]
            for g, names in LSP if g in present}


# ------------------------------------------------------------------------------ manifest

def merge(sources) -> list:
    """[(path, [reasons])] from (reason, [paths]) groups in rank order: the first appearance
    fixes the position, every group adds its reason."""
    order, reasons = [], {}
    for reason, paths in sources:
        for p in paths:
            if p not in reasons:
                reasons[p] = []
                order.append(p)
            if reason not in reasons[p]:
                reasons[p].append(reason)
    return [(p, reasons[p]) for p in order]


def _clean(text: str) -> str:
    return wfspill.sanitize(text.encode("utf-8", "backslashreplace")).rstrip("\n")


def _row(f: dict, full: bool = False) -> str:
    rs = f["reasons"]
    if full or len(rs) <= REASONS_SHOWN:
        reasons = ", ".join(rs)
    else:
        reasons = ", ".join(rs[:REASONS_SHOWN]) + f" (+{len(rs) - REASONS_SHOWN})"
    size = "-" if f["size"] is None else f["size"]
    row = f"{f['path']}  {reasons}; {size} B; {f['lang']}"
    if f["imports"] is None:
        row += "; imports: not parsed"
    elif f.get("seed") and f["imports"]:
        row += "; imports: " + ", ".join(f["imports"])
    return row


def seeds_line(seeds: dict) -> str:
    parts = []
    if seeds["paths"]:
        parts.append("path " + ", ".join(seeds["paths"]))
    if seeds["base"]:
        parts.append(f"base {seeds['base']}")
    if seeds["queries"]:
        parts.append("query " + ", ".join(repr(q) for q in seeds["queries"]))
    return "; ".join(parts)


def render(m: dict, max_files: int | None, max_lines: int | None,
           max_bytes: int | None, full: bool = False) -> tuple[str, bool, int, bool]:
    """(text, spilled, files shown, clipped). With limits the text has at most max_files rows,
    max_lines lines and max_bytes bytes (the trailer line comes on top, from the caller). `full`
    is the whole manifest for the artifact: no limit, no clipped line, every reason. A shortened
    line (clipped) or a reason list cut to three counts as spilled, so the caller saves the full
    manifest and says so. Everything after the file rows is kept in preference to file rows."""
    head = [f"[aw discover] repo {m['repo']}; HEAD {m['head']}; seeds: {seeds_line(m['seeds'])}",
            "Docs (read first):"] + [f"  {d}" for d in m["docs"]] + (
        [] if m["docs"] else ["  none"])
    tail = []
    if m["excluded"]:
        tail.append("Excluded:")
        tail += [f"  {k}: {v}" for k, v in sorted(m["excluded"].items())]
    else:
        tail.append("Excluded: none")
    if m["not_found"]:
        tail.append("Not found or ignored:")
        tail += [f"  {p}" for p in m["not_found"]]
    if m["unprintable"]:
        tail.append(f"unprintable paths: {m['unprintable']}")
    tail += [f"note: {n}" for n in m["notes"]]
    langs = ", ".join(f"{g}: {', '.join(n) if n else 'none found'}"
                      for g, n in sorted(m["lsp"].items())) or "none (no known language)"
    tail.append(f"Language servers (advisory, not run): {langs}")
    rows = ["Files:"] if m["files"] else ["Files: none"]
    rows_all = [f"  {_row(f, full)}" for f in m["files"]]
    head, tail, rows_all = ([_clean(x) for x in part] for part in (head, tail, rows_all))
    spilled = clipped = False
    if not full:
        clipped = any(len(f["reasons"]) > REASONS_SHOWN for f in m["files"])
        cut = [[wfspill.cut(x, wfspill.EXCERPT_LINE) for x in part]
               for part in (head, tail, rows_all)]
        clipped = clipped or cut != [head, tail, rows_all]
        head, tail, rows_all = cut
        spilled = clipped
    shown = len(rows_all)
    if full:
        max_files = max_lines = max_bytes = None
    if max_files is not None and shown > max_files:
        shown, spilled = max_files, True
    if max_lines is not None or max_bytes is not None:
        lines_left = (max_lines if max_lines is not None else 10**9) - len(head) - len(tail) - 1
        bytes_left = (max_bytes if max_bytes is not None else 10**12) - sum(
            len(x.encode("utf-8")) + 1 for x in head + tail + ["Files:"])
        n = 0
        while n < shown and lines_left > 0 and bytes_left >= len(rows_all[n].encode()) + 1:
            lines_left -= 1
            bytes_left -= len(rows_all[n].encode()) + 1
            n += 1
        if n < shown:
            shown, spilled = n, True
    lines = head + rows + rows_all[:shown] + tail
    if max_lines is not None and len(lines) > max_lines:
        lines, spilled = lines[:max_lines], True
    text = "\n".join(lines) + "\n"
    if max_bytes is not None and len(text.encode("utf-8")) > max_bytes:
        spilled = True
        text = text.encode("utf-8")[:max_bytes].decode("utf-8", "ignore")
        text = text[:text.rfind("\n") + 1] if "\n" in text else ""
    return text, spilled, shown, clipped


def load_attrs(git, attrs: dict, candidates) -> None:
    """Fill attrs[path] with the linguist attributes that are on, for the candidates that a
    path-only test does not already decide (one `git check-attr` call)."""
    todo = [p for p in candidates if p not in attrs and classify(p, (), None) in
            (None, "lockfile", "generated suffix")]
    if not todo:
        return
    out = _split_z(git("check-attr", "-z", "--stdin", "linguist-generated", "linguist-vendored",
                       input=b"".join(p.encode("utf-8") + b"\0" for p in todo)))
    for p in todo:
        attrs[p] = set()
    for path, attr, value in zip(out[0::3], out[1::3], out[2::3]):
        if value in (b"set", b"true"):
            attrs.setdefault(_decode(path), set()).add(attr.decode("ascii", "replace"))


# ------------------------------------------------------------------------------ inventory cache

def cache_file(state_dir, top: str) -> str:
    return os.path.join(str(state_dir), "discover",
                        hashlib.sha256(top.encode("utf-8", "surrogateescape")).hexdigest()[:16]
                        + ".json")


def _stamp(st) -> list:
    return [st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino]


def ignore_stamp(top: str, listing, git) -> list:
    """[[path, stamp or None]] of every file that decides what is ignored or generated: each
    .gitignore and .gitattributes in the work tree (an ignored one too: git still reads it, so
    the listing is not enough), git's info/exclude and info/attributes, and the files
    core.excludesFile and core.attributesFile name (a relative one is relative to the work tree,
    where git runs) with git's default global ones."""
    found = _split_z(git("ls-files", "-z", "--cached", "--others", "--ignored",
                         "--exclude-standard", "--", ":(glob)**/.gitignore",
                         ":(glob)**/.gitattributes",
                         *(f":(exclude,glob)**/{d}/**" for d in EXCLUDED_DIRS)))
    files = [os.path.join(top, _decode(p)) for p in found]
    files += [os.path.join(top, p) for p in listing
              if posixpath.basename(p) in (".gitignore", ".gitattributes")]
    for gp in ("info/exclude", "info/attributes"):
        out = git("rev-parse", "--git-path", gp).decode("utf-8", "surrogateescape").strip()
        files.append(os.path.join(top, out))
    for key in ("core.excludesFile", "core.attributesFile"):
        out = git("config", "--get", key, ok=(0, 1)).decode("utf-8", "surrogateescape").strip()
        if out:
            files.append(os.path.join(top, os.path.expanduser(out)))
    files += [os.path.expanduser("~/.config/git/ignore"),
              os.path.expanduser("~/.config/git/attributes")]
    stamps = []
    for f in sorted(set(files)):
        try:
            stamps.append([f, _stamp(os.lstat(f))])
        except OSError:
            stamps.append([f, None])
    return stamps


def _valid_entry(e) -> bool:
    return (isinstance(e, list) and len(e) == 7
            and all(isinstance(x, int) and not isinstance(x, bool) for x in e[:4])
            and (e[4] is None or isinstance(e[4], str)) and isinstance(e[5], str)
            and isinstance(e[6], list) and all(isinstance(i, str) for i in e[6]))


def load_cache(path: str) -> dict | None:
    """The cache document, or None for anything wrong with it (absent, a symlink, too large,
    not JSON, the wrong version or shape): a miss, never an error."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        parent = os.path.dirname(path)
        for d in (os.path.dirname(parent), parent):
            if not os.path.isdir(d) or os.path.islink(d):
                return None
        fd = os.open(path, flags)
        try:
            st = os.fstat(fd)
            if (st.st_mode & 0o170000) != 0o100000 or st.st_size > CACHE_MAX_BYTES:
                return None
            raw = os.read(fd, CACHE_MAX_BYTES + 1) if st.st_size else b""
            while len(raw) < st.st_size:
                more = os.read(fd, st.st_size - len(raw))
                if not more:
                    break
                raw += more
        finally:
            os.close(fd)
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not (isinstance(doc, dict) and doc.get("version") == CACHE_VERSION
            and isinstance(doc.get("top"), str) and isinstance(doc.get("head"), str)
            and isinstance(doc.get("listing"), str) and isinstance(doc.get("ignore"), list)
            and isinstance(doc.get("written_ns"), int) and isinstance(doc.get("entries"), dict)):
        return None
    if not all(isinstance(k, str) and _valid_entry(v) for k, v in doc["entries"].items()):
        return None
    return doc


def save_cache(path: str, doc: dict) -> None:
    """Write the cache (directory 0700, file 0600, temp file then replace); OSError if unusable."""
    d = os.path.dirname(path)
    sd = os.path.dirname(d)
    os.makedirs(sd, exist_ok=True)
    if os.path.islink(sd) or os.path.islink(d):
        raise OSError("the cache directory is a symlink")
    os.makedirs(d, mode=0o700, exist_ok=True)
    if not os.path.isdir(d) or os.path.islink(d):
        raise OSError("the cache path is not a directory")
    tmp = os.path.join(d, f".{os.path.basename(path)}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        data = json.dumps(doc, separators=(",", ":")).encode("utf-8")
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            view = view[n:]
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp, path)
    except OSError:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def inventory(top: str, listing, head: str, git, cache_path: str | None):
    """(entries, status, reparsed, notes): {path: (class, lang, imports, size)} for every listed
    file of a parsed language, from the cache where a file's stamp (size, mtime, ctime, inode) is
    unchanged. The cache is dropped whole when HEAD, the listing or an ignore/attributes file
    changed; it only memoizes per-file work, so the listing itself is always fresh. status is
    hit, partial, miss or (cache_path None) off."""
    cands = sorted(p for p in listing if lang_of(p) in _SCANNERS)
    notes = []
    digest = hashlib.sha256("\0".join(sorted(listing)).encode("utf-8", "surrogateescape")
                            ).hexdigest()
    ign = ignore_stamp(top, listing, git) if cache_path else []
    old = None
    if cache_path:
        doc = load_cache(cache_path)
        if (doc and doc["top"] == top and doc["head"] == head and doc["listing"] == digest
                and doc["ignore"] == ign):
            old = doc["entries"]
    stored, result, todo = {}, {}, []
    for p in cands:
        try:
            st = os.lstat(os.path.join(top, p))
        except OSError:
            continue
        stamp = _stamp(st)
        prev = old.get(p) if old else None
        if prev is not None and prev[:4] == stamp:
            stored[p] = prev
            result[p] = (prev[4], prev[5], prev[6], prev[0])
        else:
            todo.append((p, stamp, st))
    attrs: dict = {}
    load_attrs(git, attrs, [p for p, _, _ in todo])
    now = time.time_ns()
    for p, stamp, st in todo:
        lang = lang_of(p)
        why, imports = classify(p, (), None), []
        if why is None:
            r = read_prefix(top, p, IMPORT_BYTES)
            if r == "symlink":
                why = "symlink"
            elif isinstance(r, str):
                continue  # vanished or not a regular file since the listing
            else:
                why = classify(p, attrs.get(p, ()), r[1])
                if why is None:
                    imports = scan_imports(p, lang, r[1].decode("utf-8", "replace"),
                                           listing) or []
        racy = (abs(now - stamp[1]) < RACY_NS or abs(now - stamp[2]) < RACY_NS)
        keep = [stamp[0], -1, -1, 0] if racy else stamp  # never matches: re-read next run
        stored[p] = keep + [why, lang, imports]
        result[p] = (why, lang, imports, stamp[0])
    status = "off" if not cache_path else "miss" if old is None else (
        "partial" if todo else "hit")
    if cache_path and status != "hit":
        try:
            save_cache(cache_path, {"version": CACHE_VERSION, "top": top, "head": head,
                                    "ignore": ign, "listing": digest,
                                    "written_ns": now, "entries": stored})
        except OSError as exc:
            notes.append(f"cache not saved: {exc}")
    return result, status, len(todo), notes


# ------------------------------------------------------------------------------ building

class DiscoverError(Exception):
    """An argument or state discover refuses (the command turns it into `Refused`)."""


def _decode(raw: bytes):
    return os.fsdecode(raw)


def _split_z(raw: bytes) -> list:
    parts = raw.split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()
    return parts


def _rel(top: str, repo_dir: str, given: str) -> str:
    if not given or not given.isprintable():
        raise DiscoverError("--path must be a printable path")
    rel = os.path.relpath(os.path.normpath(os.path.join(repo_dir, given)), top)
    rel = rel.replace(os.sep, "/")
    if rel == ".." or rel.startswith("../"):
        raise DiscoverError(f"--path {given} is outside the repository {top}")
    return rel


def build(top: str, repo_dir: str, git, diff_git, paths, base, queries, path_env,
          dependents: bool = False, cache_path: str | None = None) -> dict:
    """The manifest for the seeds. `git(*argv, input=None, ok=(0,))` returns stdout bytes (the
    caller refuses on any other exit code); `diff_git` is the same for the one call that compares
    with the working tree."""
    notes, unprintable = [], 0
    head = git("rev-parse", "--short", "HEAD", ok=(0, 128)).decode("utf-8", "replace").strip()
    excl = [f":(exclude,glob)**/{d}/**" for d in EXCLUDED_DIRS]
    tracked: dict = {}
    raw = git("ls-files", "-t", "-z", "--cached", "--others", "--exclude-standard",
              "--", ".", *excl, cap=LISTING_BYTES)
    if getattr(raw, "truncated", False):
        raw = raw[:raw.rfind(b"\0") + 1]  # drop the entry the cap cut in two
        notes.append(f"listing truncated: the output of git ls-files passed {LISTING_BYTES >> 20} MiB")
    parts = _split_z(raw)

    def add_listing(entries, into):
        nonlocal unprintable
        for e in entries:
            tag, path = e[:1], _decode(e[2:])
            if not printable_path(path):
                unprintable += 1
            else:
                into[path] = tag == b"H"

    if len(parts) > LISTING_CAP:
        notes.append(f"listing truncated at {LISTING_CAP} paths")
        parts = parts[:LISTING_CAP]
    add_listing(parts, tracked)
    listing = set(tracked)
    base_listing = frozenset(listing)  # what the inventory resolves imports against

    explicit, not_found = [], []
    for given in paths:
        rel = _rel(top, repo_dir, given)
        if any(c in EXCLUDED_DIRS for c in rel.split("/")):  # the listing left these out
            extra: dict = {}
            add_listing(_split_z(git("ls-files", "-t", "-z", "--cached", "--others",
                                     "--exclude-standard", "--", f":(literal){rel}")), extra)
            tracked.update(extra)
            listing |= set(extra)
        hits = sorted(p for p in listing if rel == "." or p == rel or p.startswith(rel + "/"))
        if hits:
            explicit += hits
        else:
            not_found.append(rel)

    diff = []
    if base is not None:
        mb = git("merge-base", "HEAD", base).decode("utf-8", "replace").strip()
        toks = _split_z(diff_git("diff", "--name-status", "-z", "--no-renames", "--no-ext-diff",
                                 "--no-textconv", mb, "--", ".", *excl))
        changed = {_decode(p): s.decode("ascii", "replace")[:1]
                   for s, p in zip(toks[0::2], toks[1::2])}
        diff = [(p, f"diff:{changed[p]}") for p in sorted(changed) if p in listing]
        diff += [(p, "untracked") for p in sorted(listing) if not tracked[p]]

    hits = []
    if queries:
        argv = ["grep", "-c", "-I", "-z", "--no-color", "--untracked", "--exclude-standard", "-F"]
        for q in queries:
            argv += ["-e", q]
        raw = git(*argv, "--", ".", *excl, ok=(0, 1), cap=GREP_CAP)
        if getattr(raw, "truncated", False):
            raw = raw[:raw.rfind(b"\n") + 1]
            notes.append("search truncated: the output of git grep passed 4 MiB")
        counts = {}
        for m in re.finditer(rb"([^\0]*)\0(\d+)\n", raw):
            p = _decode(m.group(1))
            if p in listing:
                counts[p] = int(m.group(2))
        hits = sorted(counts, key=lambda p: (-counts[p], p))
        hits = [(p, f"query:{counts[p]}") for p in hits]

    ranked = merge([("path", explicit)] + [(r, [p]) for p, r in diff]
                   + [(r, [p]) for p, r in hits])
    if len(ranked) > MAX_SEEDS:
        notes.append(f"seeds truncated at {MAX_SEEDS} files")
        ranked = ranked[:MAX_SEEDS]
    explicit_set = set(explicit)

    attrs: dict = {}

    info: dict = {}
    excluded: dict = {}

    def examine(path, is_seed):
        """info[path] = {size, lang, reasons-marker, data} or the path is counted/dropped."""
        why = classify(path, (), None)
        lang = lang_of(path)
        if why and why.startswith("directory"):
            size, data = None, None
        elif why and path not in explicit_set:
            size, data = None, None
        else:
            r = read_prefix(top, path, IMPORT_BYTES if is_seed else SNIFF_BYTES)
            if r == "missing" or r == "irregular":
                if path in explicit_set:
                    not_found.append(path)
                return
            if r == "symlink":
                info[path] = {"size": None, "lang": "symlink", "mark": None, "data": None}
                return
            size, data = r
            why = classify(path, attrs.get(path, ()), data)
        if why and path in explicit_set:
            info[path] = {"size": size, "lang": lang, "mark": f"excluded by default ({why})",
                          "data": None}
        elif why:
            excluded[why] = excluded.get(why, 0) + 1
        else:
            info[path] = {"size": size, "lang": lang, "mark": None, "data": data}

    load_attrs(git, attrs, (p for p, _ in ranked))
    for path, _ in ranked:
        examine(path, True)
    seeds_in = [(p, rs) for p, rs in ranked if p in info]
    imports: dict = {}
    for path, _ in seeds_in:
        i = info[path]
        if i["lang"] in _SCANNERS and i["data"] is not None:
            imports[path] = scan_imports(path, i["lang"], i["data"].decode("utf-8", "replace"),
                                         listing)
        else:
            imports[path] = None
    targets = {}
    for src in sorted(imports):
        for t in imports[src] or ():
            targets.setdefault(t, []).append(f"imported by {src}")
    new = sorted(t for t in targets if t not in info and t not in {p for p, _ in ranked})
    load_attrs(git, attrs, new)
    for t in new:
        examine(t, False)
    for src in imports:  # an import of a file that was left out is not named (it is counted)
        if imports[src]:
            imports[src] = [t for t in imports[src] if t in info]
    targets = {t: rs for t, rs in targets.items() if t in info}

    files = []
    for path, rs in seeds_in:
        i = info[path]
        marks = rs + ([i["mark"]] if i["mark"] else []) + targets.get(path, [])
        files.append({"path": path, "reasons": marks, "size": i["size"], "lang": i["lang"],
                      "imports": imports[path], "seed": True})
    for t in sorted(targets):
        if t in info and t not in {p for p, _ in seeds_in}:
            files.append({"path": t, "reasons": targets[t], "size": info[t]["size"],
                          "lang": info[t]["lang"], "imports": [], "seed": False})
    status, reparsed = "off", 0
    if dependents:
        entries, status, reparsed, cnotes = inventory(top, base_listing, head, git, cache_path)
        notes += cnotes
        rev: dict = {}
        for path in sorted(entries):
            why, _lang, imps, _size = entries[path]
            if why is None:
                for t in imps:
                    rev.setdefault(t, []).append(path)
        dep: dict = {}
        for seed, _ in seeds_in:
            for d in rev.get(seed, ()):
                if d != seed:
                    dep.setdefault(d, []).append(f"imports {seed}")
        index = {f["path"]: f for f in files}
        for d in sorted(dep):
            if d in index:
                index[d]["reasons"] += [r for r in dep[d] if r not in index[d]["reasons"]]
            else:
                files.append({"path": d, "reasons": dep[d], "size": entries[d][3],
                              "lang": entries[d][1], "imports": [], "seed": False})
    docs = docs_for([p for p, _ in seeds_in], listing)
    langs = {f["lang"] for f in files}
    return {"version": 1, "repo": top, "head": head or "(none)",
            "seeds": {"paths": list(paths), "base": base, "queries": list(queries)},
            "docs": docs, "files": files, "excluded": dict(sorted(excluded.items())),
            "lsp": detect_lsp(langs, path_env), "truncated": 0, "artifact": None,
            "cache": status, "reparsed": reparsed, "not_found": sorted(set(not_found)), "unprintable": unprintable,
            "notes": notes}
