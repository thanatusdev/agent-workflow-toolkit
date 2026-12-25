"""Review state on disk and a small result cache. The only wfreview module that writes files,
and only under the root it is given (the toolkit's state dir). Standard library only."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Callable

from .core import Review, ReviewError

STATE_VERSION = 1
CACHE_LIMIT = 16  # newest results kept; a cache miss only costs one reviewer call
TASK_RE = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"


def task_key(task_id: str) -> str:
    """File-safe key for a task: `42` and `#42` are GitHub issue 42 (`issue-42`), anything
    else must be a plain task id. Never contains a path separator."""
    tid = str(task_id).strip()
    if re.fullmatch(r"#?[1-9][0-9]{0,8}", tid):
        return f"issue-{tid.lstrip('#')}"
    if (not re.fullmatch(TASK_RE, tid) or ".." in tid or tid.isdigit()
            or re.fullmatch(r"(?i)issue-[1-9][0-9]{0,8}", tid)):
        raise ReviewError("task id must be 1-64 characters: letters, digits, '.', '_' or '-', "
                          "starting with a letter or digit (not issue-<n>), or an issue number like 42 or #42")
    return tid


def digest(value: object) -> str:
    """Short stable hash of any JSON-able value (key order does not matter)."""
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def cache_key(head: str, base: str, scope: str, policy: dict, config: dict | None = None) -> str:
    """Identity of one review request: the same code state (head), base, scope (criteria and
    task scope), policy and configuration give the same key. Any change gives a new one."""
    return digest({"head": head, "base": base, "scope": scope, "policy": policy,
                   "config": config or {}})


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


class ReviewState:
    """A task's review plus the context it was made in and its cached reviewer results."""

    def __init__(self, task: str, review: Review, base: str, scope: str):
        self.task, self.review, self.base, self.scope = task, review, base, scope
        self.cache: dict[str, dict] = {}

    def lookup(self, key: str) -> dict | None:
        """A reviewer result for this exact request, or None."""
        return self.cache.get(key)

    def remember(self, key: str, result: dict) -> None:
        self.cache.pop(key, None)
        self.cache[key] = result
        while len(self.cache) > CACHE_LIMIT:
            del self.cache[next(iter(self.cache))]

    def to_dict(self) -> dict:
        return {"version": STATE_VERSION, "task": self.task, "base": self.base,
                "scope": self.scope, "policy": digest(self.review.policy),
                "review": self.review.to_dict(), "cache": self.cache}


class Store:
    """`<root>/reviews/<task key>.json` (or `advisor/`). Writes are atomic; symlinks and damaged or
    newer-version files are refused, never replaced or reset. No lock: two writers at once
    can race between the check and the replace, and the last one wins."""

    def __init__(self, root: Path, task_id: str, dirname: str = "reviews"):
        if dirname not in ("reviews", "advisor"):
            raise ReviewError(f"unknown state directory {dirname!r}")
        self.key = task_key(task_id)
        self.dir = Path(root) / dirname
        self.path = self.dir / f"{self.key}.json"

    def load(self, new: Callable[[], Review], base: str, scope: str,
             policy: dict | None = None) -> tuple[ReviewState, list[str]]:
        """Load the state, or start one from `new()`. Returns the state and notes about what
        was invalidated because the context changed:
        - base or scope changed: cached results are dropped and the last reviewed SHA is
          cleared, so the next review covers the full diff again. Rounds already spent still
          count, so a rebase never buys a free round.
        - policy changed: cached results are dropped and the new limits apply."""
        self._check_paths("use")
        if not self.path.exists():
            review = new()
            if policy is not None and policy != review.policy:
                review.policy = dict(policy)
            return ReviewState(self.key, review, base, scope), []
        state = self._parse(self._read())
        review, cache = state.review, state.cache
        notes: list[str] = []
        changed = [n for n, old, cur in (("base", state.base, base), ("scope", state.scope, scope))
                   if old != cur]
        if changed:
            state.base, state.scope = base, scope
            state.cache = {}
            review.last_sha = None
            notes.append(f"{' and '.join(changed)} changed: cached results dropped, next review "
                         "covers the full diff")
        if policy is not None and policy != review.policy:
            review.policy = dict(policy)
            state.cache = {}
            notes.append("policy changed: cached results dropped, new round limits apply")
        return state, notes

    def peek(self) -> ReviewState | None:
        """The stored state exactly as saved (no invalidation), or None if there is none."""
        self._check_paths("use")
        return self._parse(self._read()) if self.path.exists() else None

    def _parse(self, data: dict) -> ReviewState:
        """Validate stored data completely; anything malformed is refused, never repaired."""
        try:
            review = Review.from_dict(data["review"])
            state = ReviewState(self.key, review, data["base"], data["scope"])
            cache = data["cache"]
            if (not isinstance(cache, dict) or not all(isinstance(v, dict) for v in cache.values())
                    or not isinstance(state.base, str) or not isinstance(state.scope, str)
                    or not isinstance(data["policy"], str)):
                raise TypeError("cache, base, scope or policy has the wrong type")
        except (KeyError, TypeError) as exc:
            raise ReviewError(f"{self.path} is damaged ({type(exc).__name__}: {exc})") from None
        state.cache = cache
        return state

    def _check_paths(self, verb: str) -> None:
        for p in (self.dir, self.path):
            if p.is_symlink():
                raise ReviewError(f"{p} is a symlink; refusing to {verb} it")

    def _read(self) -> dict:
        """The stored file, if it is a readable state of this version for this task."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ReviewError(f"{self.path} is unreadable ({exc}); fix or remove it") from None
        if not isinstance(data, dict) or type(data.get("version")) is not int \
                or data["version"] != STATE_VERSION:
            raise ReviewError(f"{self.path} has unsupported version "
                              f"{data.get('version') if isinstance(data, dict) else None!r}")
        if data.get("task") != self.key:
            raise ReviewError(f"{self.path} belongs to task {data.get('task')!r}")
        return data

    def prepare(self, state: ReviewState) -> bytes:
        """Every check `save` makes, returning the bytes to write (for a caller that writes
        with its own backup)."""
        if state.task != self.key:
            raise ReviewError(f"state is for task {state.task!r}, store is for {self.key!r}")
        self._check_paths("write through")
        if self.path.exists():
            self._parse(self._read())  # never overwrite a newer, damaged or foreign file
        # Insertion order is kept (no sort_keys): the cache is ordered oldest to newest.
        return (json.dumps(state.to_dict(), indent=2) + "\n").encode()

    def save(self, state: ReviewState) -> None:
        data = self.prepare(state)
        self.dir.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.path, data)
