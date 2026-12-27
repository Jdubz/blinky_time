"""Audio lock — mutual exclusion for audio playback.

All devices share the same room, so only one process may play audio at a time.
File-based lock using atomic O_CREAT|O_EXCL, compatible with the TypeScript
and CJS implementations at /tmp/blinky-audio.lock.
"""

from __future__ import annotations

import atexit
import contextlib
import errno
import json
import logging
import os
import re
import signal
import time
from types import FrameType
from typing import Any

log = logging.getLogger(__name__)

LOCK_PATH = "/tmp/blinky-audio.lock"
_lock_held = False
# The players audio_player runs (kill_orphan_audio names them the same way).
_PLAYER = re.compile(r"ffplay|alsa_play\.py")
# An unreadable lock this young may be one being written (O_EXCL create, then write): held.
UNREADABLE_GRACE_S = 5.0


def _boot_id() -> str:
    with open("/proc/sys/kernel/random/boot_id") as f:
        return f.read().strip()


def _holder_gone(info: dict[str, Any]) -> bool:
    """The holder is dead: no such process, or the lock is from another boot. /tmp survives a
    reboot, and after a power cut the server can come back with the very pid its old lock names:
    it would take itself for the holder and wait for ever. A lock without a boot (another
    implementation's) is judged by its pid alone."""
    boot = info.get("boot")
    if boot is not None and boot != _boot_id():
        return True
    try:
        os.kill(info["pid"], 0)  # Check existence
    except OSError as e:
        return e.errno == errno.ESRCH  # EPERM: it exists, owned by another user
    return False


def _read_holder() -> dict[str, Any]:
    """The lock's holder info. FileNotFoundError: no lock. ValueError: a lock file that names
    no holder (empty, partly written, not JSON, no integer pid)."""
    with open(LOCK_PATH) as f:
        text = f.read()
    try:
        info = json.loads(text)
        pid = info["pid"]
    except (ValueError, KeyError, TypeError) as e:
        raise ValueError(f"{len(text)} bytes, {type(e).__name__}") from e
    if not isinstance(pid, int):
        raise ValueError(f"pid {pid!r} is not an integer")
    return dict(info)


def _player_running() -> bool:
    """Any audio player process running (any user's: a lock may be someone else's)."""
    me = str(os.getpid())
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit() and p != me]
    except OSError:
        return True  # can't tell: treat the lock as held
    for pid in pids:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue  # exited meanwhile, or not ours to read
        if _PLAYER.search(cmd):
            return True
    return False


def _clear_unreadable(why: ValueError) -> bool:
    """An unreadable lock names no holder to check (a job that died mid-write, e.g. on a full
    disk, leaves it empty). Like a lock whose holder is dead, it is stale when nothing is
    playing: no player process runs and it isn't being written right now. Removes it then and
    returns True; returns False (held) otherwise."""
    try:
        age = time.time() - os.stat(LOCK_PATH).st_mtime
    except FileNotFoundError:
        return True
    if age < UNREADABLE_GRACE_S:
        log.warning("Audio lock at %s is unreadable (%s) but %.1f s old: held", LOCK_PATH, why, age)
        return False
    if _player_running():
        log.warning(
            "Audio lock at %s is unreadable (%s) and a player is running: held", LOCK_PATH, why
        )
        return False
    log.warning(
        "Audio lock at %s is unreadable (%s) and no player is running: stale, removing",
        LOCK_PATH,
        why,
    )
    with contextlib.suppress(OSError):
        os.unlink(LOCK_PATH)
    return True


def acquire_audio_lock(device_ids: list[str] | None = None) -> bool:
    """Acquire the audio lock. Returns True on success, False if held by another live process."""
    global _lock_held
    try:
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        info = {
            "pid": os.getpid(),
            "boot": _boot_id(),
            "ports": device_ids or [],
            "started": __import__("datetime").datetime.now().isoformat(),
        }
        os.write(fd, json.dumps(info).encode())
        os.close(fd)
        _lock_held = True
        return True
    except FileExistsError:
        # Lock file exists — check if holder is alive
        try:
            try:
                info = _read_holder()
            except FileNotFoundError:
                return acquire_audio_lock(device_ids)  # released meanwhile
            except ValueError as e:
                if _clear_unreadable(e):
                    return acquire_audio_lock(device_ids)
                return False
            if _holder_gone(info):  # stale: remove and retry
                with contextlib.suppress(OSError):
                    os.unlink(LOCK_PATH)
                return acquire_audio_lock(device_ids)
            # Process alive — lock legitimately held
            log.warning(
                "Audio lock held by PID %d on %s (started %s)",
                info["pid"],
                info.get("ports", []),
                info.get("started", "?"),
            )
            return False
        except Exception:
            log.warning("Audio lock exists at %s but could not read it", LOCK_PATH)
            return False


def release_audio_lock() -> None:
    """Release the audio lock. Safe to call even if not held."""
    global _lock_held
    if not _lock_held:
        return
    with contextlib.suppress(OSError):
        os.unlink(LOCK_PATH)
    _lock_held = False


def is_audio_locked() -> tuple[bool, dict[str, Any] | None]:
    """Check if the audio lock is held. Cleans up stale locks: a dead holder, or an unreadable
    lock file with no player running (_clear_unreadable)."""
    try:
        try:
            info = _read_holder()
        except ValueError as e:
            if _clear_unreadable(e):
                return False, None
            return True, {"unreadable": str(e)}
        if _holder_gone(info):
            with contextlib.suppress(OSError):
                os.unlink(LOCK_PATH)
            return False, None
        return True, info
    except FileNotFoundError:
        return False, None


def _cleanup() -> None:
    release_audio_lock()


atexit.register(_cleanup)

# Signal handlers — release lock on SIGINT/SIGTERM
_orig_sigint = signal.getsignal(signal.SIGINT)
_orig_sigterm = signal.getsignal(signal.SIGTERM)


def _sigint_handler(signum: int, frame: FrameType | None) -> None:
    _cleanup()
    if callable(_orig_sigint):
        _orig_sigint(signum, frame)
    else:
        raise KeyboardInterrupt


def _sigterm_handler(signum: int, frame: FrameType | None) -> None:
    _cleanup()
    raise SystemExit(128 + 15)


signal.signal(signal.SIGINT, _sigint_handler)
signal.signal(signal.SIGTERM, _sigterm_handler)
