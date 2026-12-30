"""The mic captures (testing/pcm_capture.py): the samples joined by their index, losses counted,
the recording's start and end, and the route. The restart is in test_durable_work.py."""

from __future__ import annotations

import asyncio
import base64
import struct
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from blinky_server.testing import pcm_capture
from blinky_server.testing.pcm_capture import Samples

from .test_pattern_lock import SHA, box  # noqa: F401  (the fixture)


@pytest.fixture(autouse=True)
def _enrolled(enrol: Any) -> None:
    enrol("grid", "s3")


def line(i: int, values: list[int]) -> dict[str, Any]:
    b = base64.b64encode(struct.pack(f"<{len(values)}h", *values)).decode()
    return {"type": "PCM", "i": i % 2**32, "s": b}


def values(s: Samples) -> list[int]:
    return list(struct.unpack(f"<{len(s.data) // 2}h", bytes(s.data)))


def test_blocks_join_in_order_across_the_index_wrap(tmp_path: Path) -> None:
    s = Samples()
    for k in range(4):
        s.add(line(2**32 - 4 + 2 * k, [k, -k]))
    assert values(s) == [0, 0, 1, -1, 2, -2, 3, -3]
    assert s.summary() == {"samples": 8, "lost": 0, "gaps": [], "error": None}
    pcm_capture.write_wav(tmp_path / "d" / "x.wav", s)
    with wave.open(str(tmp_path / "d" / "x.wav")) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16000)
        assert w.readframes(99) == bytes(s.data)


def test_a_loss_is_counted_and_keeps_the_rest_in_time() -> None:
    s = Samples()
    s.add(line(100, [1, 2]))
    s.add(line(105, [3, 4]))
    assert values(s) == [1, 2, 0, 0, 0, 3, 4]
    assert s.summary()["lost"] == 3 and s.summary()["gaps"] == [[2, 3]]


@pytest.mark.parametrize(
    "bad",
    [
        line(0, [5]),  # the index went back: a restarted chip
        line(100 + 61 * 16000, [5]),
        {"type": "PCM", "i": 102, "s": "not base64!"},
        {"type": "PCM", "i": 102, "s": "AQID"},  # three bytes: half a sample
        {"type": "PCM", "i": 102},
    ],
)
def test_a_line_that_cant_be_placed_is_an_error_not_a_guess(bad: dict[str, Any]) -> None:
    s = Samples()
    s.add(line(100, [1, 2]))
    s.add(bad)
    s.add(line(102, [3, 4]))  # nothing after the error is trusted
    assert values(s) == [1, 2] and s.summary()["error"]


def test_silence_on_the_wire_is_an_error() -> None:
    assert Samples().summary()["error"] == "no PCM line arrived"


class Chip:
    def __init__(self, name: str, reply: str = "OK pcm") -> None:
        self.id, self.reply, self.sent = name, reply, []  # type: ignore[var-annotated]
        self.queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.subscribed = False
        self.protocol = SimpleNamespace(send_command=self._send)

    async def _send(self, cmd: str) -> str:
        self.sent.append(cmd)
        return self.reply if cmd == "stream pcm" else "OK"

    def subscribe_stream(self) -> asyncio.Queue[dict[str, Any] | None]:
        self.subscribed = True
        return self.queue

    def unsubscribe_stream(self, q: Any) -> None:
        assert q is self.queue
        self.subscribed = False


TRACK = {"audio_file": "/x.mp3", "duration_ms": 1000, "seek": 4.0}


async def test_every_chip_records_the_one_playback(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = Chip("a"), Chip("b")

    async def play(*args: Any) -> Any:
        assert args == ("/x.mp3", 1000, 4.0)
        assert a.sent == b.sent == ["stream pcm"]  # both record before the first sound
        a.queue.put_nowait({"type": "data", "data": line(0, [1])})
        a.queue.put_nowait({"type": "status", "data": {"type": "STATUS"}})
        b.queue.put_nowait({"type": "data", "data": line(9, [2])})
        return SimpleNamespace(success=True)

    monkeypatch.setattr(pcm_capture, "play_audio", play)
    monkeypatch.setattr(pcm_capture, "TAIL_S", 0.01)
    r = await pcm_capture.record([a, b], TRACK)
    assert values(r["samples"]["a"]) == [1] and values(r["samples"]["b"]) == [2]
    assert a.sent[-1] == b.sent[-1] == "stream off" and not a.subscribed and not b.subscribed


async def test_a_stream_that_ends_early_is_an_error_not_a_short_recording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chip = Chip("a")

    async def play(*args: Any) -> Any:
        chip.queue.put_nowait({"type": "data", "data": line(0, [1])})
        chip.queue.put_nowait(None)  # the server dropped a reader that fell behind
        return SimpleNamespace(success=True)

    monkeypatch.setattr(pcm_capture, "play_audio", play)
    monkeypatch.setattr(pcm_capture, "TAIL_S", 0.01)
    r = await pcm_capture.record([chip], TRACK)
    assert "ended before" in r["samples"]["a"].summary()["error"]


async def test_firmware_without_the_stream_fails_and_is_left_quiet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def play(*args: Any) -> Any:
        raise AssertionError("nothing may play")

    monkeypatch.setattr(pcm_capture, "play_audio", play)
    chip = Chip("a", "Unknown command")
    with pytest.raises(RuntimeError, match="no `stream pcm`"):
        await pcm_capture.record([chip], TRACK)
    assert chip.sent[-1] == "stream off" and not chip.subscribed


async def test_the_route(box: Any) -> None:  # noqa: F811
    c, fleet, got = box
    body = {"sha": SHA, "device_ids": ["grid", "s3"], "track_dir": "/tmp"}
    assert (await c.post("/api/test/capture-pcm", json=body)).status_code == 200
    name, req = got[0]
    assert name == "capture_pcm" and req["source"] == "staging" and req["min_s"] == 90.0
    assert (await c.post("/api/test/capture-pcm", json={**body, "sha": "x"})).status_code == 422
    fleet.staging_enabled = False
    assert (await c.post("/api/test/capture-pcm", json=body)).status_code == 403
    assert len(got) == 1
