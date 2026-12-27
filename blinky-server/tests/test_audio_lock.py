"""An empty or unparsable audio lock (a job that died mid-write, e.g. on a full disk) names no
holder: it is stale when no player is running, so it doesn't block every later check, and the
unlock endpoint clears it."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from blinky_server.api import routes_testing
from blinky_server.testing import audio_lock


@pytest.fixture
def lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "blinky-audio.lock"
    monkeypatch.setattr(audio_lock, "LOCK_PATH", str(path))
    monkeypatch.setattr(audio_lock, "_lock_held", False)
    return path


def _old(path: Path) -> None:
    t = time.time() - 60
    os.utime(path, (t, t))


@pytest.mark.parametrize("content", ["", "{", '{"ports": []}', "[1]", '{"pid": "x"}'])
def test_an_unreadable_lock_with_no_player_is_stale(
    lock: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    monkeypatch.setattr(audio_lock, "_player_running", lambda: False)
    lock.write_text(content)
    _old(lock)
    assert audio_lock.acquire_audio_lock(["dev"])
    assert json.loads(lock.read_text())["pid"] == os.getpid()
    audio_lock.release_audio_lock()
    assert not lock.exists()


def test_an_unreadable_lock_is_held_while_a_player_runs(
    lock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audio_lock, "_player_running", lambda: True)
    lock.write_text("")
    _old(lock)
    assert not audio_lock.acquire_audio_lock(["dev"])
    locked, info = audio_lock.is_audio_locked()
    assert locked and info is not None and "unreadable" in info
    assert lock.exists()


def test_a_lock_being_written_is_held(lock: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audio_lock, "_player_running", lambda: False)
    lock.write_text("")  # just created by another process's O_EXCL open, not yet written
    assert not audio_lock.acquire_audio_lock(["dev"])
    assert lock.exists()


def test_a_live_holder_still_holds_it(lock: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audio_lock, "_player_running", lambda: False)
    lock.write_text(json.dumps({"pid": os.getppid(), "ports": []}))
    _old(lock)
    assert not audio_lock.acquire_audio_lock(["dev"])
    assert audio_lock.is_audio_locked()[0]


async def test_the_unlock_endpoint_clears_an_empty_lock(
    lock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audio_lock, "_player_running", lambda: False)
    lock.write_text("")
    _old(lock)
    assert await routes_testing.force_release_audio_lock() == {"status": "released"}
    assert not lock.exists()


async def test_the_unlock_endpoint_keeps_it_while_a_player_runs(
    lock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audio_lock, "_player_running", lambda: True)
    lock.write_text("")
    _old(lock)
    got = await routes_testing.force_release_audio_lock()
    assert got["status"] == "warning", got
    assert lock.exists()


def test_a_lock_from_another_boot_is_stale_even_with_our_pid(lock: Path) -> None:
    """After a power cut the server can get the pid its old lock names (/tmp survives)."""
    old = {"pid": os.getpid(), "ports": [], "boot": "another-boot"}
    lock.write_text(json.dumps(old))
    assert audio_lock.is_audio_locked() == (False, None)
    lock.write_text(json.dumps(old))
    assert audio_lock.acquire_audio_lock(["dev"])
    assert json.loads(lock.read_text())["boot"] == audio_lock._boot_id()
    assert not audio_lock.acquire_audio_lock(["dev"])  # this boot's: held
    audio_lock.release_audio_lock()
