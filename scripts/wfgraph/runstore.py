"""Durable run state: one versioned JSON file per run, written atomically, behind a run lock.

Standard library only. The caller passes the atomic writer (workflow.atomic_write), so this
module stays free of imports from scripts/workflow.py. Layout: <root>/<run id>/state.json and
<root>/<run id>/run.lock. The lock is an flock held for the life of the process, so a crash
frees it; without fcntl a lock file created exclusively is used (remove it by hand after a
crash).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path

STATE_VERSION = 1
# The vocabulary of a run. The scheduler uses pending, running, done, failed and blocked; the
# rest are recorded by pause, resume, cancel and approval handling (later tickets).
RUN_STATUSES = ("pending", "ready", "running", "awaiting approval", "completed", "failed",
                "blocked", "cancelled")
TERMINAL = ("completed", "failed", "blocked", "cancelled")
_SCHEDULER_TO_RUN = {"done": "completed"}  # the scheduler says done, a run says completed


class RunStoreError(Exception):
    """The run state cannot be read, is of another version, or the run is locked."""


def run_id(workflow_path: Path) -> str:
    """A stable id for a workflow file: its stem plus a hash of its resolved path."""
    resolved = str(Path(workflow_path).expanduser().resolve())
    stem = "".join(c if c.isalnum() or c in "-_" else "_" for c in Path(resolved).stem)[:30]
    return f"{stem}-{hashlib.sha256(resolved.encode()).hexdigest()[:8]}"


def workflow_digest(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


class RunStore:
    def __init__(self, root: Path, rid: str, write):
        self.dir = Path(root) / rid
        self.path = self.dir / "state.json"
        self.lock_path = self.dir / "run.lock"
        self._write = write

    @contextlib.contextmanager
    def lock(self):
        """Hold the run lock for the block; a second runner is refused, never queued."""
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            import fcntl
        except ImportError:
            fcntl = None
        if fcntl:
            with open(self.lock_path, "a") as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    raise RunStoreError(f"run is locked by another runner ({self.lock_path})")
                try:
                    yield
                finally:
                    fcntl.flock(fh, fcntl.LOCK_UN)
            return
        try:
            os.close(os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            raise RunStoreError(f"run is locked by another runner ({self.lock_path}); remove "
                                "it if no run is active")
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                os.unlink(self.lock_path)

    def load(self) -> dict | None:
        """The stored state, or None when the run has none yet."""
        if not self.path.exists():
            return None
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RunStoreError(f"run state {self.path} is unreadable ({exc}); fix or remove it")
        if not isinstance(doc, dict) or not isinstance(doc.get("tasks"), dict):
            raise RunStoreError(f"run state {self.path} is not a run state object")
        if doc.get("version") != STATE_VERSION:
            raise RunStoreError(f"run state {self.path} is version {doc.get('version')!r}; "
                                f"this toolkit reads version {STATE_VERSION}")
        bad = sorted(str(t.get("status")) for t in doc["tasks"].values()
                     if not isinstance(t, dict) or t.get("status") not in RUN_STATUSES)
        if bad:
            raise RunStoreError(f"run state {self.path} has unknown status {bad[0]!r}")
        return doc

    def save(self, doc: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self._write(self.path, (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8"),
                    0o600)

    def new(self, data: dict) -> dict:
        return {"version": STATE_VERSION, "digest": workflow_digest(data),
                "tasks": {t["id"]: {"status": "pending", "attempts": 0} for t in data["tasks"]}}

    def record(self, doc: dict, status: dict, attempts: dict) -> None:
        """Copy the scheduler's statuses and attempts into the state and write it."""
        for tid, st in status.items():
            doc["tasks"][tid] = {"status": _SCHEDULER_TO_RUN.get(st, st),
                                 "attempts": attempts.get(tid, 0)}
        self.save(doc)


def refuse_unfinished(doc: dict | None, path: Path) -> None:
    """A task still `running` in a stored run may have an agent behind it; starting over could
    launch it twice. Resume and reconcile arrive in a later ticket, so refuse for now."""
    if doc and any(t["status"] == "running" for t in doc["tasks"].values()):
        raise RunStoreError(f"{path} has tasks still running (an agent may be behind them); "
                            "check `orca agent list`, then remove the file to start over")


def summary(doc: dict) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in doc["tasks"].values():
        out[t["status"]] = out.get(t["status"], 0) + 1
    return out
