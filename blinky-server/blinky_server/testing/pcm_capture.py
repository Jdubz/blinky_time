"""What the box's chips hear: their mics' raw samples while the corpus's tracks play.

blinky-firmware's host harness decodes the tracks' clean audio, so a change screened on it can
gain there and nothing on the chips (its COUPLED_RHYTHM_PLAN, item 7d). Replaying these captures
through the harness gives it the speaker, the room and the mic.

One durable job (``POST /api/test/capture-pcm``) plays each complete review once, the windows,
turn-taking and firmware as the pattern lock measurement's (pattern_lock.py), with every chip on
``stream pcm`` (blinky-firmware's inputs/PcmStream.h). Per track and chip it writes a 16 kHz mono
WAV and a JSON beside it into the server's data dir (``pcm/<job id>/``).

**Never published.** A room microphone records whoever is in the room: the files stay on the box.

**Loss.** Every line carries its first sample's index, so a gap is measured, not guessed. A
capture with one is kept, filled with silence so the rest stays in time, and says so (``lost``
samples, ``gaps``): the reader decides.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import logging
import re
import wave
from pathlib import Path
from typing import Any

from dbos import DBOS

from ..paths import data_dir, write_durable
from ..work import durable, jobs
from . import pattern_lock
from .audio_player import SpeakerError, play_audio
from .workflows import _connected, reserve

log = logging.getLogger(__name__)

RATE = 16000
TAIL_S = 0.5  # kept after the playback ends: the rig's lag, and the lines on their way
MAX_GAP = 60 * RATE  # a jump longer than this is a restart of the chip, not a loss


class Samples:
    """One chip's PCM lines, joined by their sample index."""

    def __init__(self) -> None:
        self.data = bytearray()
        self.first: int | None = None
        self.gaps: list[list[int]] = []  # [offset into the capture, samples missing]
        self.error: str | None = None

    def add(self, line: dict[str, Any]) -> None:
        if self.error is not None:
            return
        try:
            idx, block = int(line["i"]), base64.b64decode(line["s"], validate=True)
        except (KeyError, TypeError, ValueError) as e:
            self.error = f"an unreadable PCM line: {e!r}"
            return
        if len(block) % 2:
            self.error = f"a PCM line of {len(block)} bytes"
            return
        if self.first is None:
            self.first = idx
        at = len(self.data) // 2
        gap = (idx - self.first - at) % 2**32  # the index wraps after 74 hours
        if gap > MAX_GAP:
            self.error = f"the sample index jumped at {at}: did the chip restart?"
            return
        if gap:
            self.gaps.append([at, gap])
            self.data.extend(bytes(2 * gap))
        self.data.extend(block)

    def summary(self) -> dict[str, Any]:
        return {
            "samples": len(self.data) // 2,
            "lost": sum(g for _, g in self.gaps),
            "gaps": self.gaps[:50],
            "error": self.error or (None if self.data else "no PCM line arrived"),
        }


async def _collect(queue: asyncio.Queue[dict[str, Any] | None], into: Samples) -> None:
    while (msg := await queue.get()) is not None:
        line = msg.get("data")
        if isinstance(line, dict) and line.get("type") == "PCM":
            into.add(line)
    # The end marker: the chip disconnected, or this reader fell behind and was dropped
    # (Device._route_stream_line). What follows is missing, and no index would show it.
    into.error = into.error or "the stream ended before the recording did"


def write_wav(path: Path, samples: Samples) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(bytes(samples.data))
    write_durable(path, out.getvalue())


async def record(devices: list[Any], track: dict[str, Any]) -> dict[str, Any]:
    """Play one track with every device on ``stream pcm``: {samples by device id, playback}."""
    got = {d.id: Samples() for d in devices}
    queues = {d.id: d.subscribe_stream() for d in devices}
    tasks = [asyncio.create_task(_collect(queues[d.id], got[d.id])) for d in devices]
    try:
        for d in devices:
            reply = await d.protocol.send_command("stream pcm")
            if "OK pcm" not in reply:
                raise RuntimeError(f"{d.id[:12]} has no `stream pcm`: {reply.strip()[:80]!r}")
        playback = await play_audio(track["audio_file"], track["duration_ms"], track["seek"])
        await asyncio.sleep(TAIL_S)
    finally:
        for d in devices:
            try:
                await d.protocol.send_command("stream off")
            except (TimeoutError, ConnectionError) as e:
                log.warning("pcm capture: stream off on %s failed: %s", d.id[:12], e)
            d.unsubscribe_stream(queues[d.id])
        for t in tasks:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t
    return {"samples": got, "playback": playback}


@durable.step
async def capture(
    device_ids: list[str], name: str, track: dict[str, Any], meta: dict[str, Any]
) -> dict[str, Any]:
    """One track, written: {platform: {wav, samples, lost, gaps, error}}, or {error}."""
    devices = await _connected(device_ids)
    names = pattern_lock._platforms([d.id for d in devices])
    try:
        r = await record(devices, track)
    except SpeakerError:
        raise  # the job waits for it (pattern_lock.speaker_failed)
    except (RuntimeError, TimeoutError, ConnectionError) as e:
        return {"error": str(e) or type(e).__name__}
    pb = r["playback"]
    if not pb.success:
        return {"error": f"playback: {pb.error}"}
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    out: dict[str, Any] = {}
    for dev, samples in r["samples"].items():
        path = data_dir() / "pcm" / str(DBOS.workflow_id) / f"{safe}-{names[dev]}.wav"
        info = {"wav": str(path), **samples.summary()}
        await asyncio.to_thread(write_wav, path, samples)
        await asyncio.to_thread(
            write_durable,
            path.with_suffix(".json"),
            json.dumps({**meta, "track": name, "chip": names[dev], "rate": RATE, **info}),
        )
        if info["error"] or info["lost"]:
            log.warning(
                "pcm capture: %s on %s: lost %s, %s", name, names[dev], info["lost"], info["error"]
            )
        out[names[dev]] = info
    return out


async def _track(
    req: dict[str, Any], p: dict[str, Any], name: str, version: str | None
) -> dict[str, Any]:
    """One track under the audio lock: {version, chips}, {held} (the box went to dev mode after
    the turn: nothing ran), or {error}."""
    job_id = str(DBOS.workflow_id)
    track = p["tracks"][name]
    async with reserve(p["devices"]):
        # Marked, then checked, as pattern_lock._unit: a switch to dev mode either is seen here
        # or waits for this track to end.
        pattern_lock._recording.add(job_id)
        try:
            if await pattern_lock.held():
                return {"held": True}
            fw = await pattern_lock.firmware(
                req["sha"], p["devices"], version, req.get("source", "staging")
            )
            if "error" in fw:
                return {"error": fw["error"]}
            meta = {
                "sha": req["sha"],
                "version": fw["version"],
                "seek_s": track["seek"],
                "duration_ms": track["duration_ms"],
            }
            chips = await capture(p["devices"], name, track, meta)
        finally:
            pattern_lock._recording.discard(job_id)
    if "error" in chips:
        return {"error": f"{name}: {chips['error']}"}
    return {"version": fw["version"], "chips": chips}


@durable.workflow("test.capture-pcm")
async def capture_pcm(req: dict[str, Any]) -> dict[str, Any]:
    """req: sha, source, device_ids, track_dir, track_names (None: every complete review), min_s."""
    # one row at the firmware's defaults: each track once
    row = {"name": "pcm", "settings": {}}
    p = await pattern_lock.plan({**req, "configs": [row], "runs": 1})
    if "error" in p:
        return {"status": "error", "message": p["error"]}
    version: str | None = None
    done: list[dict[str, Any]] = []
    units = p["units"]
    for n, unit in enumerate(units, 1):
        name = unit["track"]
        tries = downloads = 0
        while True:
            await pattern_lock.turn(f"{n}/{len(units)} ({name})")
            jobs.report(100 * (n - 1) // len(units), f"{n}/{len(units)}: {name}")
            try:
                r = await _track(req, p, name, version)
            except SpeakerError as e:
                tries += 1
                r = await pattern_lock.speaker_failed(e, tries)
            except pattern_lock.BuildDownloadError as e:
                r, downloads = await pattern_lock.download_failed(e, downloads)
            if "held" not in r:
                break
        if "error" in r:
            return {"status": "error", "message": r["error"], "tracks": done}
        version = r["version"]
        done.append({"track": name, "chips": r["chips"]})
    jobs.report(100, "done")
    return {"status": "ok", "sha": req["sha"], "version": version, "tracks": done}
