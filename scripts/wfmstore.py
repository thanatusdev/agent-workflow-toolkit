"""The local metrics store (issue #62): `<state dir>/metrics/events.jsonl`, one event per line.
File I/O only; the schema and privacy filter are in wfmetrics. Standard library only.

Never rewritten or truncated: events are appended under an exclusive lock, and a malformed,
torn, symlinked, hard-linked or oversized file is refused. It has no backup (runtime state).
"""
from __future__ import annotations

import contextlib
import os
import stat
from pathlib import Path

import wfmetrics

PATH_PARTS = ("metrics", "events.jsonl")
MAX_BYTES = 32 * 1024 * 1024


class StoreError(Exception):
    """The store is refused; the message ends with how to recover."""


def _path(state: Path) -> Path:
    return Path(state).joinpath(*PATH_PARTS)


def _refuse(why: str, path: Path):
    raise StoreError(f"{why}; fix or move {path} aside")


_NOCTTY = getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)  # a FIFO must not block


def _check_dir(d: Path, path: Path, create: bool) -> bool:
    try:
        st = os.lstat(d)
    except FileNotFoundError:
        if not create:
            return False
        try:
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
            st = os.lstat(d)
        except OSError as exc:
            _refuse(f"cannot create the metrics directory ({exc.strerror})", path)
    except OSError as exc:
        _refuse(f"cannot read the metrics directory ({exc.strerror})", path)
    if not stat.S_ISDIR(st.st_mode):
        _refuse("the metrics directory is a symlink or not a directory", path)
    if create and stat.S_IMODE(st.st_mode) != 0o700:
        try:  # an older or hand-made directory is narrowed, through a descriptor (no symlink)
            dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _NOCTTY)
            try:
                os.fchmod(dfd, 0o700)
            finally:
                os.close(dfd)
        except OSError as exc:
            _refuse(f"cannot set the metrics directory to 0700 ({exc.strerror})", path)
    return True


def _check_fd(fd: int, path: Path) -> os.stat_result:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        _refuse("the store is not a regular file", path)
    if st.st_nlink != 1:
        _refuse("the store has more than one hard link", path)
    return st


def _slurp(fd: int, path: Path, size: int) -> bytes:
    if size > MAX_BYTES:
        _refuse("the store is over 32 MiB", path)
    chunks, got = [], 0
    while True:
        try:
            b = os.read(fd, 1 << 20)
        except OSError as exc:
            _refuse(f"cannot read the store ({exc.strerror})", path)
        if not b:
            break
        chunks.append(b)
        got += len(b)
        if got > MAX_BYTES:
            _refuse("the store is over 32 MiB", path)
    return b"".join(chunks)


def _parse(data: bytes, now: float, path: Path) -> list:
    try:
        return wfmetrics.parse_lines(data, now)
    except wfmetrics.MetricsError as exc:
        _refuse(f"the store is refused ({exc})", path)


def read(state: Path, now: float) -> list:
    path = _path(state)
    if not _check_dir(path.parent, path, create=False):
        return []
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | _NOCTTY)  # fstat comes before any read
    except FileNotFoundError:
        return []
    except OSError as exc:
        _refuse(f"cannot open the store ({exc.strerror})", path)
    try:
        st = _check_fd(fd, path)
        return _parse(_slurp(fd, path, st.st_size), now, path)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _exclusive(lock_path: Path):
    try:
        import fcntl
    except ImportError:
        fcntl = None
    if fcntl:
        try:  # never through a symlink, and 0600: the lock is a file the store opens too
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | _NOCTTY, 0o600)
        except OSError as exc:
            raise StoreError(f"cannot open the metrics lock ({exc.strerror}); fix or move "
                             f"{lock_path} aside")
        try:
            try:
                _check_fd(fd, lock_path)
                os.fchmod(fd, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StoreError(f"the metrics store is locked by another aw ({lock_path})")
            except OSError as exc:
                raise StoreError(f"cannot use the metrics lock ({exc.strerror}); fix or move "
                                 f"{lock_path} aside")
            yield
        finally:
            os.close(fd)  # closing releases the flock
        return
    try:
        os.close(os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        raise StoreError(f"the metrics store is locked ({lock_path}); remove it if no aw runs")
    except OSError as exc:
        raise StoreError(f"cannot create the metrics lock ({exc.strerror})")
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            os.unlink(lock_path)


def append(state: Path, events: list, now: float) -> Path:
    path = _path(state)
    _check_dir(path.parent, path, create=True)
    lines = []
    for ev in events:
        try:
            lines.append(wfmetrics.encode(wfmetrics.check_event(ev, now)))
        except wfmetrics.MetricsError as exc:
            raise StoreError(f"event refused ({exc}); nothing was written")
    new = b"".join(lines)
    with _exclusive(path.parent / "events.lock"):
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
                         | _NOCTTY, 0o600)
        except OSError as exc:
            _refuse(f"cannot open the store ({exc.strerror})", path)
        try:
            st = _check_fd(fd, path)
            os.lseek(fd, 0, os.SEEK_SET)  # O_APPEND only moves writes to the end
            _parse(_slurp(fd, path, st.st_size), now, path)
            if st.st_size + len(new) > MAX_BYTES:
                _refuse("the store would pass 32 MiB", path)
            os.fchmod(fd, 0o600)
            view = memoryview(new)
            try:
                while view:
                    view = view[os.write(fd, view):]
            except OSError as exc:
                _refuse(f"the write failed ({exc.strerror}) and a partial line may remain, "
                        "which later runs refuse", path)
            try:
                os.fsync(fd)
            except OSError as exc:
                # The lines are already in the file and visible: a retry could duplicate them.
                raise StoreError(f"the event was written to {path} but flushing it failed "
                                 f"({exc.strerror}); it may already be recorded, so check "
                                 "`aw metrics` before retrying (a retry could duplicate it)")
        except OSError as exc:  # fstat, lseek or fchmod
            _refuse(f"cannot use the store ({exc.strerror})", path)
        finally:
            os.close(fd)
    return path
