"""DATA_DIR/.lock: guards a data directory shared between machines (e.g. a synced folder).

The file holds a machine ID, the hostname and the PID of the process using the data. Another
machine holding the lock means this process must open the DB read-only. On the same machine
SQLite's own locking is enough, so a live process there does not block us; a dead one's lock is
taken over.

Which machine holds a lock is decided by its machine ID: a random token created once per machine
and kept outside the data directory (machine_id_path), since socket.gethostname() is not stable
(macOS changes it with the network). The hostname is kept only to name the machine in messages.
A lock written before machine IDs existed, or by a machine whose ID file can't be written or
read, has no ID; it is compared by hostname as before. Copying a home directory to another
machine (a restore, Migration Assistant, synced dotfiles) copies the ID too: delete
machine_id_path() on the copy, or both machines will treat each other's locks as local.

How a lock is taken:
- No lock file: create it exclusively, so concurrent creators get exactly one winner. A complete
  temp file is hard-linked into place; where hard links aren't supported (some cloud-synced
  folders) an O_EXCL create is used instead, which is briefly visible empty.
- An empty lock file is someone's create in progress: wait for its contents. One that stays
  empty past EMPTY_WAIT_SECONDS is a crashed writer and is taken over.
- A stale lock (dead PID on this host, our own, or unparseable) is taken over by atomically
  replacing it with a complete file, then reading it back to confirm.

Known limits (each can leave two processes believing they hold the lock):
- Takeover is not exclusive. Machines starting at the same instant against the same stale
  lock (unparseable, or left empty by a crash) can all win; the read-back check does not
  prevent this.
- Without hard links, a writer that stalls for more than EMPTY_WAIT_SECONDS between creating
  the file and writing it (e.g. a slow sync client) can have its lock taken over and still
  report success.
Also: a second process on the same machine runs without owning the lock file. If a stale lock
forces read-only mode, delete DATA_DIR/.lock.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import socket
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

EMPTY_WAIT_SECONDS = 1.0
_POLL_SECONDS = 0.02
_MAX_CREATE_COLLISIONS = 20
_MACHINE_ID = re.compile(r"[0-9a-f]{32}")

log = logging.getLogger(__name__)


class LockError(RuntimeError):
    pass


@dataclass(frozen=True)
class LockInfo:
    hostname: str
    pid: int
    machine: str | None = None  # None: a lock from before machine IDs, compared by hostname

    def same_machine(self, other: LockInfo) -> bool:
        if self.machine is not None and other.machine is not None:
            return self.machine == other.machine
        return self.hostname == other.hostname

    def same_process(self, other: LockInfo) -> bool:
        return self.same_machine(other) and self.pid == other.pid


@dataclass(frozen=True)
class LockResult:
    read_only: bool
    holder: LockInfo | None  # the other machine's lock when read_only
    acquired: bool  # True if this process wrote the lock file


class _FileState(Enum):
    MISSING = "missing"
    EMPTY = "empty"
    CORRUPT = "corrupt"


def machine_id_path() -> Path:
    """Where this machine's ID lives: TIK_MACHINE_ID_FILE, else the user's config dir.

    It must not be shared between machines (not in the synced data directory)."""
    override = os.environ.get("TIK_MACHINE_ID_FILE")
    if override:
        return Path(override)
    config = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(config) / "tik" / "machine-id"


def _read_machine_id(path: Path) -> str | None:
    try:
        raw = path.read_text().strip()
    except (FileNotFoundError, UnicodeDecodeError):
        return None
    return raw if _MACHINE_ID.fullmatch(raw) else None


def _create_machine_id(path: Path) -> str | None:
    """Create the ID file exclusively. None if another process created it first."""
    new = uuid.uuid4().hex
    tmp = path.with_name(f"{path.name}.{new}.tmp")
    try:
        tmp.write_text(new + "\n")
        try:
            os.link(tmp, path)
            return new
        except FileExistsError:
            return None
        except OSError:
            pass  # no hard links: fall back to O_EXCL below
    finally:
        tmp.unlink(missing_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return None
    with os.fdopen(fd, "w") as f:
        f.write(new + "\n")
    return new


def machine_id(*, empty_wait: float = EMPTY_WAIT_SECONDS) -> str | None:
    """This machine's ID, created on first use. None if it can't be stored (hostname is used)."""
    path = machine_id_path()
    if path in _unusable:
        return None  # already waited out in this process; a fresh process looks again
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + empty_wait
        while True:
            found = _read_machine_id(path)
            if found is not None:
                return found
            if not path.exists():
                created = _create_machine_id(path)
                if created is not None:
                    return created
                continue  # another process created it: read theirs
            if time.monotonic() < deadline:
                time.sleep(_POLL_SECONDS)  # being written by another process
                continue
            # Unreadable for good. Not replaced: processes racing to replace it could each
            # keep their own ID, and a lock written with the old one would look foreign.
            _unusable.add(path)
            _warn_once(path, "it is unreadable; delete it to make a new one")
            return None
    except OSError as e:
        _warn_once(path, str(e))
        return None


_warned: set[Path] = set()
_unusable: set[Path] = set()  # files found unreadable after the full wait (per process)


def _warn_once(path: Path, why: str) -> None:
    if path not in _warned:
        _warned.add(path)
        log.warning("can't use this machine's ID in %s (%s); using the hostname", path, why)


def current() -> LockInfo:
    return LockInfo(hostname=socket.gethostname(), pid=os.getpid(), machine=machine_id())


def held_elsewhere(path: Path) -> LockInfo | None:
    """The lock at path if another machine holds it, else None. Doesn't take the lock."""
    held = read_lock(path)
    return held if held is not None and not held.same_machine(current()) else None


def _inspect(path: Path) -> LockInfo | _FileState:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _FileState.MISSING  # also a dangling symlink; creating then fails, see acquire
    if not raw.strip():
        return _FileState.EMPTY
    try:
        data = json.loads(raw)
        machine = data.get("machine")
        return LockInfo(
            hostname=str(data["hostname"]),
            pid=int(data["pid"]),
            machine=None if machine is None else str(machine),
        )
    except (ValueError, KeyError, TypeError):
        return _FileState.CORRUPT


def read_lock(path: Path) -> LockInfo | None:
    state = _inspect(path)
    return state if isinstance(state, LockInfo) else None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _payload(me: LockInfo) -> bytes:
    data: dict[str, str | int] = {"hostname": me.hostname, "pid": me.pid}
    if me.machine is not None:
        data["machine"] = me.machine
    return json.dumps(data).encode()


def _temp_path(path: Path, me: LockInfo) -> Path:
    # Hash the identity: hostnames can be long enough to exceed the file name limit.
    tag = hashlib.sha256(f"{me.hostname}:{me.pid}".encode()).hexdigest()[:16]
    return path.with_name(f"{path.name}.{tag}.tmp")


def _create_exclusive(path: Path, me: LockInfo) -> bool:
    """Create the lock file if absent. False if another process got there first."""
    tmp = _temp_path(path, me)
    try:
        tmp.write_bytes(_payload(me))
        try:
            os.link(tmp, path)
            return True
        except FileExistsError:
            return False
        except OSError:
            pass  # no hard links on this filesystem: fall back below
    finally:
        tmp.unlink(missing_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "wb") as f:
        f.write(_payload(me))
    return True


def _take_over(path: Path, me: LockInfo) -> bool:
    """Atomically replace a stale lock with ours. False if someone else's lock ended up there."""
    tmp = _temp_path(path, me)
    try:
        tmp.write_bytes(_payload(me))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return read_lock(path) == me


def acquire(
    path: Path, me: LockInfo | None = None, *, empty_wait: float = EMPTY_WAIT_SECONDS
) -> LockResult:
    me = me or current()
    path.parent.mkdir(parents=True, exist_ok=True)
    acquired = LockResult(read_only=False, holder=None, acquired=True)
    collisions = 0
    empty_since: float | None = None
    while True:
        state = _inspect(path)

        if state is _FileState.MISSING:
            if _create_exclusive(path, me):
                return acquired
            collisions += 1
            if collisions > _MAX_CREATE_COLLISIONS:
                raise LockError(
                    f"can't create {path}: it keeps existing but can't be read "
                    "(a broken symlink?). Remove it and retry."
                )
            continue

        if state is _FileState.EMPTY:
            empty_since = empty_since if empty_since is not None else time.monotonic()
            if time.monotonic() - empty_since < empty_wait:
                time.sleep(_POLL_SECONDS)  # another process is writing it
                continue
            state = _FileState.CORRUPT  # stayed empty: its writer crashed
        empty_since = None

        if isinstance(state, LockInfo):
            if not state.same_machine(me):
                return LockResult(read_only=True, holder=state, acquired=False)
            if not state.same_process(me) and pid_alive(state.pid):
                return LockResult(read_only=False, holder=None, acquired=False)

        # Ours, a dead process's, or unreadable: take it over and confirm.
        if _take_over(path, me):
            return acquired


def release(path: Path, me: LockInfo | None = None) -> None:
    me = me or current()
    held = read_lock(path)
    if held is not None and held.same_process(me):  # by machine ID: the hostname may have changed
        path.unlink(missing_ok=True)
