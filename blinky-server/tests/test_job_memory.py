"""A running job's memory: what polling its status costs must not grow with the units it has run.

The test box hung on 2026-12-10, 140 units into the pattern lock measurement (job 0411d2d3e88d):
every ``GET /api/test/jobs/{id}`` (an agent polled it about every 80 s) read back and parsed the
raw captures of every finished unit (``workflows.inline_raw`` on the partial results), two ~3 MB
captures per unit, ~15 MB of objects a unit. Each poll took longer (10-12 s by unit 40, the
event loop stalled, the chips' streams overflowed) and needed more memory than the last, the
server's resident memory ratcheted from 129 MB to 1.9 GB, and the box ran out of memory and swap.

This runs the real workflow (testing/pattern_lock.py: plan, turn, session, applied, the real
validation_run writing real raw captures, restore, publish) on fake chips, polls the job's status
after each unit through the API as the agent did, and measures with tracemalloc what each poll
allocates at its peak and what stays allocated as the job goes on.
"""

from __future__ import annotations

import asyncio
import gc
import gzip
import json
import random
import tracemalloc
from collections.abc import AsyncGenerator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from blinky_server.api.app import create_app
from blinky_server.api.deps import set_fleet
from blinky_server.device.device import DeviceState
from blinky_server.firmware import deploy_pipeline
from blinky_server.testing import pattern_lock, test_runner, workflows
from blinky_server.testing.audio_player import PlaybackResult
from blinky_server.testing.test_session import TestSession
from blinky_server.work import durable

TRACKS = ["alpha", "bravo", "charlie"]
CHIPS = ["87DE9B58C90AFE2D", "90:70:69:11:F8:10"]
# Music-stream frames per chip per unit. A real 90 s unit has ~5,600 per chip (62 Hz) and up to
# ~16,000 on the longest tracks; 1,500 keeps CI quick and still makes each capture ~0.6 MB.
FRAMES = 1500
# The "m" object's keys (a b301-era stream): every one lands in the capture's music columns.
KEYS = ["ts", "a", "bpm", "ph", "pp", "str", "q", "e", "p", "od", "nn", "per", "flat", "rflat"]
KEYS += ["rflux", "cent", "crest", "roll", "hfc", "conf", "plpc", "aph", "src", "nna", "rel", "lp"]
KEYS += ["lsup", "agr", "agl", "rp", "rn", "fpk", "tq", "kcf", "kpd", "snp", "plk", "pln", "plm"]
MB = 1e6


CONFIGS = [
    {"name": "vote", "settings": {"verifiervote": 2}},
    {"name": "defaults", "settings": {}},
]


class Chip:
    """A chip's protocol: one setting, listed, set and read back; everything else is
    acknowledged."""

    def __init__(self) -> None:
        self.vote = 0

    async def send_command(self, cmd: str) -> str:
        words = cmd.split()
        if words[:2] == ["set", "verifiervote"]:
            self.vote = int(words[2])
        if cmd == "restore_runtime_settings":
            self.vote = 0
        if cmd == "get verifiervote":
            return f"verifiervote = {self.vote}  [tracker]"
        if cmd == "json settings":
            entry = {"name": "verifiervote", "value": self.vote, "type": "uint8"}
            return json.dumps({"settings": [{**entry, "cat": "tracker", "min": 0, "max": 2}]})
        if cmd == "json info":
            return json.dumps({"version": "b300"})
        return "{}"

    async def start_stream(self, mode: str) -> None:
        return None

    async def stop_stream(self) -> None:
        return None


def recording(rng: random.Random) -> Any:
    """One chip's unit, through the real TestSession: what validation_run serializes."""
    s = TestSession()
    s.set_clock_offset(0.0)
    s.start_recording()
    for i in range(FRAMES):
        m = {k: round(rng.random() * 100, 4) for k in KEYS}
        m["ts"] = 1_000_000 + i * 16
        s.ingest("audio", {"a": {"l": 0.3}, "m": m})
        if i % 12 == 0:
            s.ingest("transient", {"timestampMs": m["ts"], "strength": 0.5, "gateMask": 0})
    return s.stop_recording()


@pytest_asyncio.fixture
async def box(
    work_store: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[dict[str, Any], None]:
    """Fake chips and a fake player whose every playback waits for the test (``gates``), so the
    test polls the job between units."""
    from blinky_server.api import routes_firmware

    chips = {
        c: SimpleNamespace(
            id=c,
            state=DeviceState.CONNECTED,
            protocol=Chip(),
            platform=p,
            version="b300",
            configured=True,
            alerts=[],
            alert_count=0,
        )
        for c, p in zip(CHIPS, ["nrf52840", "esp32s3"], strict=True)
    }
    fleet: Any = SimpleNamespace(
        get_device=chips.get, get_all_devices=lambda: list(chips.values()), staging_enabled=False
    )
    set_fleet(fleet)
    state: dict[str, Any] = {"started": asyncio.Queue(), "gates": {}, "plays": 0}
    rng = random.Random(7)

    async def play(device_ids: list[str], track: dict[str, Any], duration_ms: float) -> Any:
        state["plays"] += 1
        gate = state["gates"].setdefault(state["plays"], asyncio.Event())
        await state["started"].put(state["plays"])
        await gate.wait()
        devs = [chips[d] for d in device_ids]
        playback = PlaybackResult(
            success=True,
            audio_start_time_ms=1_000_000.0,
            duration_ms=duration_ms,
            start_measure={"method": "alsa", "error": "fake player: not measured"},
        )
        return devs, playback, {d: recording(rng) for d in device_ids}

    async def none(*a: Any, **k: Any) -> None:
        return None

    async def free() -> None:
        return None

    async def deploy(*a: Any, **k: Any) -> dict[str, Any]:
        return {"status": "ok", "version": "b300"}

    tracks = [{"name": t, "audio_file": f"/fake/{t}.mp3", "ground_truth": None} for t in TRACKS]
    monkeypatch.setattr(workflows, "_play", play)
    monkeypatch.setattr(
        workflows.scorer, "score_run", lambda *a, **k: {"drums": {"drumF": 0.5, "lagMs": 230}}
    )
    monkeypatch.setattr(workflows, "kill_orphan_audio", none)
    monkeypatch.setattr(workflows, "stop_audio", none)
    monkeypatch.setattr(workflows, "acquire_audio_lock", lambda ids: True)
    monkeypatch.setattr(workflows, "release_audio_lock", lambda: None)
    monkeypatch.setattr(workflows, "INTER_RUN_GAP_S", 0)
    monkeypatch.setattr(workflows, "_configure_device", none)
    monkeypatch.setattr(pattern_lock, "discover_tracks", lambda d: tracks)
    monkeypatch.setattr(pattern_lock, "load_track_manifest", lambda d: {})
    monkeypatch.setattr(pattern_lock, "track_seconds", lambda t: 120.0)
    monkeypatch.setattr(pattern_lock, "_busy", free)
    # _configure_device sends nothing here, so each set takes when ``applied`` sends it again
    monkeypatch.setattr(pattern_lock, "SETTING_POLL_S", 0)
    monkeypatch.setattr(
        pattern_lock, "_gh", lambda *a: SimpleNamespace(returncode=0, stdout="", stderr="")
    )
    monkeypatch.setattr(deploy_pipeline, "run_deploy", deploy)

    async def no_deploy() -> bool:
        return False

    monkeypatch.setattr(routes_firmware, "_deploy_active", no_deploy)
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        state["client"] = c
        yield state
    set_fleet(None)


async def test_polling_a_running_job_costs_the_same_at_every_unit(box: dict[str, Any]) -> None:
    """Each poll's peak allocation and the memory left allocated after it stay flat from the
    first finished unit to the last: before the fix, the poll at unit 12 parsed 22 captures."""
    req = {
        "sha": "ab" * 20,
        "device_ids": CHIPS,
        "track_dir": "/fake",
        "track_names": TRACKS,
        "configs": CONFIGS,
        "runs": 2,
        "min_s": 90.0,
        "publish": True,
    }
    units = len(TRACKS) * len(CONFIGS) * 2
    job = await durable.submit(pattern_lock.pattern_lock, req)  # type: ignore[arg-type]
    client: AsyncClient = box["client"]
    peaks: list[float] = []
    held: list[float] = []
    tracemalloc.start()
    try:
        for n in range(1, units + 1):
            assert await asyncio.wait_for(box["started"].get(), 60) == n
            gc.collect()
            before = tracemalloc.get_traced_memory()[0]
            tracemalloc.reset_peak()
            r = await client.get(f"/api/test/jobs/{job}")
            peak = tracemalloc.get_traced_memory()[1]
            assert r.status_code == 200, r.text
            body = r.json()
            del r
            gc.collect()
            peaks.append((peak - before) / MB)
            held.append(tracemalloc.get_traced_memory()[0] / MB)
            done = (body.get("result") or {}).get("partial_results") or []
            assert len(done) == n - 1, (n, len(done))
            # The finished units name their captures' files; none is read back into the status.
            assert all("raw_capture" not in e and len(e["raw_capture_path"]) == 2 for e in done)
            del body, done
            box["gates"].setdefault(n, asyncio.Event()).set()
    finally:
        tracemalloc.stop()
        for g in box["gates"].values():
            g.set()
    from dbos import DBOS

    res: dict[str, Any] = await (await DBOS.retrieve_workflow_async(job)).get_result()
    assert res["status"] == "ok" and len(res["units"]) == units, res
    numbers = f"poll peaks MB {[round(p, 2) for p in peaks]}; held MB {[round(h, 2) for h in held]}"
    print(numbers)
    # The first poll comes before any unit has finished; from the second on, each has one
    # more unit's captures on disk (two ~0.6 MB files). Before the fix the poll's peak grew by
    # 7.3 MB a unit (7.4 MB at the second poll, 80.5 MB at the twelfth) and what stayed
    # allocated after it by 6 MB a unit (7.1 to 66.6 MB); now each peak is 0.1-0.2 MB.
    assert max(peaks[1:]) < 2 * peaks[1] + 1.0, numbers
    assert max(peaks) < 5.0, numbers
    # What stays allocated: the job's own records only (1.1 to 1.2 MB), not a poll's parse.
    assert held[-1] - held[1] < 3.0, numbers


async def test_a_unit_publishes_without_parsing_its_captures(
    box: dict[str, Any], tmp_path: Path
) -> None:
    """publish's record is bundle()'s JSON, written with the captures' file text in it: its
    peak is about one capture's text, not both parsed, scrubbed into a copy and dumped."""
    rng = random.Random(3)
    paths = {}
    for chip in CHIPS:
        capture = test_runner._serialize_raw_capture(recording(rng), 1_000_000.0, None)
        paths[chip[:12]] = tmp_path / f"{chip[:12].replace(':', '_')}.json"
        paths[chip[:12]].write_text(json.dumps(capture))
    result = {
        "raw_capture_path": {k: str(v) for k, v in paths.items()},
        "scores": {c[:12]: {"drums": {"lagMs": 230}, "who": c[:12]} for c in CHIPS},
        "audio_start": {"lag_ms": 230, "note": f"heard by {CHIPS[0][:12]}"},
    }
    meta = {"job": "j1", "unit": {"track": "t", "config": "vote", "run": 2}, "device_ids": CHIPS}
    names = pattern_lock._platforms(CHIPS)
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]
        pattern_lock.write_bundle(tmp_path / "unit.json.gz", meta, result, names)
        streamed = (tracemalloc.get_traced_memory()[1] - before) / MB
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]
        reference = pattern_lock.bundle(meta, result, names)
        parsed = (tracemalloc.get_traced_memory()[1] - before) / MB
    finally:
        tracemalloc.stop()
    written = json.loads(gzip.decompress((tmp_path / "unit.json.gz").read_bytes()))
    assert written == reference and list(written) == list(reference)
    assert list(written["chips"]) == ["nrf52840", "esp32s3"]
    text = json.dumps(written)
    assert all(c not in text and c[:12] not in text for c in CHIPS), text[:500]
    size = sum(p.stat().st_size for p in paths.values()) / MB
    assert streamed < size + 1.0 < parsed, (streamed, size, parsed)


def test_a_capture_naming_a_chip_is_scrubbed_when_streamed(tmp_path: Path) -> None:
    """The release is public: a capture whose text carries a chip id goes in scrubbed."""
    fleet: Any = SimpleNamespace(
        get_device=lambda i: SimpleNamespace(platform="nrf52840" if "DE" in i else "esp32s3")
    )
    set_fleet(fleet)
    try:
        names = pattern_lock._platforms(CHIPS)
        p = tmp_path / "c.json"
        p.write_text(json.dumps({"note": f"from {CHIPS[1]}", f"{CHIPS[0][:12]}": [1, 2]}))
        result = {"raw_capture_path": {CHIPS[0][:12]: str(p)}, "audio_start": None}
        meta = {"job": "j", "unit": {"track": "t", "config": "vote", "run": 1}, "device_ids": CHIPS}
        pattern_lock.write_bundle(tmp_path / "u.gz", meta, result, names)
        written = json.loads(gzip.decompress((tmp_path / "u.gz").read_bytes()))
        assert written == pattern_lock.bundle(meta, result, names)
        assert written["chips"]["nrf52840"]["capture"] == {
            "note": "from esp32s3",
            "nrf52840": [1, 2],
        }
        failed = pattern_lock.bundle(meta, None, names)
        pattern_lock.write_bundle(tmp_path / "f.gz", meta, None, names)
        assert json.loads(gzip.decompress((tmp_path / "f.gz").read_bytes())) == failed
    finally:
        set_fleet(None)


def test_a_finished_validation_job_still_inlines_its_captures(tmp_path: Path) -> None:
    """The camera review and gate-(b) tooling read a finished validation job's raw captures from
    its status: those stay inlined. Nothing else is: not a running job's partial results, not a
    pattern lock job's."""
    p = tmp_path / "r.json"
    p.write_text(json.dumps({"transients": [{"t": 1.0}]}))

    def job(kind: str, status: str, key: str) -> dict[str, Any]:
        return {
            "kind": kind,
            "status": status,
            "result": {key: [{"raw_capture_path": {"c": str(p)}}]},
        }

    done = workflows.inline_raw(job("validate", "complete", "results"))
    assert done["result"]["results"][0]["raw_capture"] == {"c": {"transients": [{"t": 1.0}]}}
    for kind, status, key in (
        ("validate", "running", "partial_results"),
        ("validate", "error", "partial_results"),
        ("pattern-lock", "running", "partial_results"),
        ("pattern-lock", "complete", "results"),
    ):
        out = workflows.inline_raw(job(kind, status, key))
        assert out["result"][key][0] == {"raw_capture_path": {"c": str(p)}}, (kind, status)
