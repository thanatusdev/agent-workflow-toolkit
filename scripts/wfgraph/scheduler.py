"""Deterministic scheduler and mock executor. Pure: no subprocess, network or file writes."""
from __future__ import annotations

from .graph import task_attempts

DEAD = ("failed", "blocked")


class Scheduler:
    """Tracks task status. Ready tasks come back in sorted ID order, never more than `cap`
    running at once. A task with a failed or blocked dependency becomes blocked, never started."""

    def __init__(self, data: dict, cap: int):
        if cap < 1:
            raise ValueError("concurrency cap must be at least 1")
        self.cap = cap
        self.tasks = {t["id"]: t for t in data["tasks"]}
        self.deps = {i: list(t.get("depends_on", [])) for i, t in self.tasks.items()}
        self.status = {i: t.get("status", "pending") for i, t in self.tasks.items()}
        self.attempts = {i: 0 for i in self.tasks}
        self.held: set = set()  # unknown launches: dead for the graph, still occupying a slot

    def running(self) -> list[str]:
        return sorted(i for i, s in self.status.items() if s == "running")

    def propagate_blocked(self) -> list[str]:
        """Mark pending tasks whose dependency failed or is blocked; repeat to a fixed point."""
        newly: list[str] = []
        changed = True
        while changed:
            changed = False
            for i in sorted(self.tasks):
                if self.status[i] == "pending" and any(self.status[d] in DEAD
                                                       for d in self.deps[i]):
                    self.status[i] = "blocked"
                    newly.append(i)
                    changed = True
        return newly

    def ready(self, skip: frozenset | set = frozenset()) -> list[str]:
        """Pending tasks whose dependencies are all done, sorted, within the free capacity
        (held slots count as busy). Tasks in `skip` are passed over."""
        self.propagate_blocked()
        free = self.cap - len(self.running()) - len(self.held - set(self.running()))
        out = [i for i in sorted(self.tasks) if self.status[i] == "pending" and i not in skip
               and all(self.status[d] == "done" for d in self.deps[i])]
        return out[:max(free, 0)]

    def start(self, tid: str) -> None:
        if tid not in self.ready():
            raise ValueError(f"task {tid} is not ready")
        self.status[tid] = "running"
        self.attempts[tid] += 1

    def defer(self, tid: str) -> None:
        """Take back a start that never launched (the cap dropped meanwhile): pending again."""
        if self.status[tid] != "running":
            raise ValueError(f"task {tid} is not running")
        self.status[tid] = "pending"
        self.attempts[tid] -= 1

    def finish(self, tid: str, ok: bool, retry: bool = True) -> str:
        """Record an outcome; a failed task with attempts left goes back to pending (retry),
        unless `retry` is False (a launch whose result is unknown must not start a second agent)."""
        if self.status[tid] != "running":
            raise ValueError(f"task {tid} is not running")
        if ok:
            self.status[tid] = "done"
        elif retry and self.attempts[tid] < task_attempts(self.tasks[tid]):
            self.status[tid] = "pending"
        else:
            self.status[tid] = "failed"
        return self.status[tid]

    def finished(self) -> bool:
        self.propagate_blocked()
        return not self.running() and not self.ready()


def run_mock(data: dict, cap: int, fail: frozenset | set = frozenset()) -> dict:
    """Run the workflow with a mock provider: every launch succeeds unless its task ID is in
    `fail`. Each round starts the ready set and then completes it, so rounds show parallelism.
    Returns {"rounds": [{"start": [...], "results": {id: status}, "blocked": [...]}],
    "status": {id: status}, "attempts": {id: n}}."""
    sched = Scheduler(data, cap)
    rounds = []
    while True:
        batch = sched.ready()
        if not batch:
            break
        for tid in batch:
            sched.start(tid)
        results = {tid: sched.finish(tid, tid not in fail) for tid in sorted(batch)}
        rounds.append({"start": batch, "results": results,
                       "blocked": sched.propagate_blocked()})
    sched.propagate_blocked()
    return {"rounds": rounds, "status": dict(sched.status), "attempts": dict(sched.attempts)}
