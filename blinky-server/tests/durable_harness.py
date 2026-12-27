"""Runs the real ``test.validate`` workflow against a fake fleet in its own process, so
test_durable_work.py can kill it for real and start it again (#325). WORKFLOW names another
test job instead; ``staging`` runs the staging suite (#349) with the deploy, json info, the
stream and json rhythm faked, its validation playbacks counted like validate's; ``dev-run`` runs
the dev loop's targeted checks the same way, and ``hardware-checks`` the blocking hardware checks
on a PR head's build.

    python -m tests.durable_harness start  OUT KILL   # KILL: none | crash:N | drain:N
    python -m tests.durable_harness resume OUT [late]  # late: devices reconnect 1.5 s in

Every device command and playback is appended to OUT/effects.log. ``crash:N`` exits the
process in the middle of the Nth playback; ``drain:N`` starts the shutdown drain in the middle
of it, as SIGTERM does, then exits once drained. ``resume`` starts again and prints the job's
result. The data dir (the work store) comes from XDG_DATA_HOME.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from blinky_server.api.deps import set_fleet
from blinky_server.device.device import DeviceState
from blinky_server.firmware import deploy_pipeline
from blinky_server.paths import data_dir
from blinky_server.testing import (
    dev_run,
    hardware_checks,
    pattern_lock,
    pcm_capture,
    staging,
    workflows,
)
from blinky_server.testing.audio_player import PlaybackResult, SpeakerError
from blinky_server.work import durable

TRACKS = ["alpha", "bravo", "charlie"]
RUNS = 2
DEVICES = ["dev-a", "dev-b"]
WORKFLOW = os.environ.get("WORKFLOW", "validate")
REQ = {
    "device_ids": DEVICES,
    "track_dir": "/fake",
    "track_names": None,
    "duration_ms": 1000,
    "seek_sec": None,
    "settle_ms": 0,
    "num_runs": RUNS,
    "commands": ["set x 1"],
    "per_device_commands": None,
    "persist_raw": False,
}

mode, out = sys.argv[1], Path(sys.argv[2])
kill = sys.argv[3] if len(sys.argv) > 3 else "none"
effects = out / "effects.log"


def effect(line: str) -> None:
    with open(effects, "a") as f:
        f.write(line + "\n")


class Protocol:
    def __init__(self, dev: str) -> None:
        self.dev = dev

    async def send_command(self, cmd: str) -> str:
        global setup_drain
        if cmd == "json rhythm":  # the staging suite's beat pace: 120 bpm, counted exactly
            return json.dumps({"bpm": 120.0, "beatCount": int(2 * time.time()) % 65536})
        effect(f"{self.dev} cmd {cmd}")
        if WORKFLOW.startswith("hardware-checks"):
            return hw_reply(self.dev, cmd)
        if WORKFLOW.startswith("pattern-lock"):
            return pl_reply(self.dev, cmd)
        if cmd == "stream pcm":
            return "OK pcm"
        if kill == "drain-setup" and cmd == "restore_runtime_settings" and not setup_drain:
            setup_drain = True  # SIGTERM in the middle of the session's device setup
            asyncio.get_running_loop().create_task(sigterm())
        return "{}"

    async def send_command_timed(self, cmd: str) -> tuple[str, float, list[float]]:
        t = time.time()
        return await self.send_command(cmd), t, [t + 0.003]

    async def start_stream(self, mode: str) -> None:
        effect(f"{self.dev} stream {mode}")
        for q in live_queues:  # the hardware checks' stream check reads what follows
            for _ in range(5):
                q.put_nowait({"type": "audio", "data": {"a": {"l": 0.3}, "m": {"p": 0.0}}})

    async def stop_stream(self) -> None:
        effect(f"{self.dev} stream off")


live_queues: list[asyncio.Queue[dict[str, Any] | None]] = []


def subscribe_stream() -> asyncio.Queue[dict[str, Any] | None]:
    """The staging suite's music check: a loud stream with a pulse every other line."""
    q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
    live_queues.append(q)
    for n in range(200):
        q.put_nowait({"type": "audio", "data": {"a": {"l": 0.3}, "m": {"p": float(n % 2)}}})
    return q


devices = {
    d: SimpleNamespace(
        id=d,
        state=DeviceState.CONNECTED,
        protocol=Protocol(d),
        alert_count=0,
        alerts=[],
        subscribe_stream=subscribe_stream,
        unsubscribe_stream=lambda q: None,
        device_type="testbox_grid",
        platform="nrf52840",  # each drum score uses its device's calibrated path
        hardware_sn=None,
        ble_address="",
    )
    for d in DEVICES
}
if WORKFLOW in (
    "pattern-lock",
    "pattern-lock-configs",
    "capture-pcm",
):  # the chips report their firmware (pattern_lock.firmware)
    for d in devices.values():
        d.version = "b300-dev-abababab"
# Not the test box: no LED lifecycle here (tests/test_testbox_leds.py covers it).
set_fleet(
    SimpleNamespace(
        get_device=devices.get,
        get_all_devices=lambda: list(devices.values()),
        staging_enabled=False,
    )
)

plays = 0
setup_drain = False


# NO_SPEAKER=N: the speaker is missing until the job has looked for it N times.
missing_looks = int(os.environ.get("NO_SPEAKER", "0"))


def fake_speaker_missing() -> str | None:
    global missing_looks
    if missing_looks <= 0:
        return None
    missing_looks -= 1
    effect("no speaker")
    return "Pebbles"


pattern_lock.audio_player.speaker_missing = fake_speaker_missing
if missing_looks:
    pattern_lock.YIELD_POLL_S = 0.05


async def fake_play(device_ids: list[str], track: dict[str, Any], duration_ms: float) -> Any:
    global plays
    if missing_looks > 0:  # the resumed unit finds no speaker, as on 2026-12-26
        raise SpeakerError("the speaker (plughw) can't be opened: [Errno 19] No such device")
    plays += 1
    effect(f"play {track['name']} start")
    if kill == f"crash:{plays}":
        os._exit(9)
    if kill in (f"drain:{plays}", f"two-drain:{plays}"):
        asyncio.get_running_loop().create_task(sigterm())
    await asyncio.sleep(0.3)
    effect(f"play {track['name']} end")
    devs = [devices[d] for d in device_ids]
    return (
        devs,
        PlaybackResult(
            success=True,
            audio_start_time_ms=0.0,
            duration_ms=300.0,
            start_measure={"method": "alsa", "error": "fake player: not measured"},
        ),
        {d: "data" for d in device_ids},
    )


async def sigterm() -> None:
    """What the app's lifespan does on SIGTERM, then the process ends."""
    await durable.drain(lambda s: effect(f"status {s}"), lambda s: None)
    effect("drained")
    await durable.shutdown()
    effect("exited")
    os._exit(0)


async def noop(*a: Any, **k: Any) -> None:
    return None


workflows.discover_tracks = lambda d: [
    {"name": t, "audio_file": f"/fake/{t}.mp3", "ground_truth": None} for t in TRACKS
]
workflows.load_track_manifest = lambda d: {}
staging.track_seconds = lambda t: 100.0  # every fake track has room for music and pace
workflows._play = fake_play
workflows.scorer.score_run = lambda *a, **k: {"ok": True, "drums": {"drumF": 0.5}}


async def fake_capture(device: Any, duration_ms: float, output: str) -> Any:
    global plays
    plays += 1
    effect("play capture start")
    if kill == f"crash:{plays}":
        os._exit(9)
    await asyncio.sleep(0.3)
    effect("play capture end")
    return SimpleNamespace(
        frames=10,
        duration_sec=1.0,
        frame_rate=62.5,
        output_path=output,
        nn_active=True,
        onset_stats={},
        level_stats={},
    )


workflows.capture_nn_stream = fake_capture
workflows.INTER_RUN_GAP_S = 0
workflows.kill_orphan_audio = noop
workflows.stop_audio = noop
workflows.acquire_audio_lock = lambda ids: True
workflows.release_audio_lock = lambda: None


STAGING_VERSION = "b300-dev-abababab"


async def fake_deploy(*a: Any, **k: Any) -> dict[str, Any]:
    out = {"status": "ok", "version": STAGING_VERSION, "steps": {"store": {"flash_t": 0.0}}}
    if k.get("dev_build"):  # the hardware checks' build-service package, of its commit
        effect(f"deploy build {k['dev_build']}")
        return {**out, "build_id": k["dev_build"], "sha": HW_REQ["sha"]}
    if k.get("release_tag"):  # the stable release (the stable proposals' baseline)
        effect(f"deploy release {k['release_tag']}")
        return {**out, "steps": {"store": {}}}  # the stable path records no flash time
    if WORKFLOW.startswith("pattern-lock"):  # the runners see the box busy while it reflashes
        assert pattern_lock.deploying(), "the pattern lock deploy isn't marked active"
    effect(f"deploy {k['staging_sha'][:8]}")
    return out


async def fake_info(device_id: str) -> dict[str, Any]:
    # Wall-clock millis: uptime keeps rising across this process's restart, as on a chip
    # that the server's restart doesn't reset.
    return {
        "version": STAGING_VERSION,
        "millis": int(time.time() * 1000),
        "fps": 120.0,
        "maxFrameMs": 20,
        "audioOverruns": 0,
        "streamDropped": 0,
        "frameClockHz": 60,
        "framesLate": 0,
        "serialDropped": 0,  # blocking since 2026-12-07: the chip must report it
        "serialDroppedLines": 0,
        "serialFlaps": 0,
        "serialDisconnects": 0,
        "clipSamples": 0,  # strict rule mic_clipping (warn): passes, as on the box
        "loopStackFree": 1756,  # strict rule loop_stack_free (warn): passes, as on the box
    }


async def fake_play_audio(*a: Any, **k: Any) -> Any:
    await asyncio.sleep(0.01)
    return SimpleNamespace(success=True)


deploy_pipeline.run_deploy = fake_deploy  # type: ignore[assignment]
staging._info = fake_info
staging.play_audio = fake_play_audio
staging.stop_audio = noop
dev_run.kill_orphan_audio = noop
dev_run.stop_audio = noop
staging.HEALTH_POLL_S = 0.05
staging.HEALTH_SETTLE_S = 0.0
STAGING_REQ = {
    "sha": "ab" * 20,
    "device_ids": DEVICES,
    "track_dir": "/fake",
    "limits": {
        "stable_minutes": 0.005,
        "music_seconds": 0.3,
        "pace_seconds": 2.5,
        "validation_ms": 1000,
    },
}


# The dev loop's targeted checks (docs/DEV_LOOP.md): every kind, in order.
DEV_RUN_REQ = {
    "device_ids": DEVICES,
    "checks": [
        {"kind": "info"},
        {"kind": "commands", "commands": ["set x 3"]},
        {"kind": "health", "minutes": 0.005},
        {"kind": "validate", "tracks": TRACKS},
        {"kind": "pace"},
    ],
    "track_dir": "/fake",
    "limits": STAGING_REQ["limits"],
}


# The hardware checks (testing/hardware_checks.py): a PR head's build, every phase.
HW_REQ = {
    "sha": "cd" * 20,
    "device_ids": DEVICES,
    "source": {"kind": "dev_build", "build_id": "b-1", "sha": "cd" * 20},
    "pr": 7,
    "runner": "pr",
}
# The same on staging, with dev-b an ESP32-S3 (the box's), judged like the nRF52840: no
# camera map of its grid (lights not applicable), every other check.
HW_S3_REQ = {
    **HW_REQ,
    "source": {"kind": "staging", "sha": "cd" * 20},
    "pr": None,
    "runner": "staging",
}
if WORKFLOW == "hardware-checks-s3":
    devices["dev-b"].device_type = "testbox_esp32"
hw_settings: dict[str, str] = {}


def hw_reply(dev: str, cmd: str) -> str:
    """What the box's chip answers to the hardware checks' commands."""
    words = cmd.split()
    if words[0] == "leds" and words[1].isdigit():
        return json.dumps({"brightness": int(words[1]), "config": 0, "override": True})
    if words[0] == "testpattern":
        return f"OK testpattern {words[1]}"
    if words[0] == "set":
        hw_settings[f"{dev}:{words[1]}"] = words[2]
        return f"{words[1]} = {words[2]}  [effect]"
    if words[0] == "get":
        return f"{words[1]} = {hw_settings.get(f'{dev}:{words[1]}', '0.000')}  [effect]"
    if cmd == "ble" and devices[dev].device_type == "testbox_esp32":
        return "[BLE] NUS connected=no mtu=0"  # Esp32BleNus::printDiagnostics
    if cmd == "ble":
        return "[BLE] NUS: disconnected\n[BLE] advertising=yes\n[BLE] role=scanner state=active"
    return "{}"


pl_variant: dict[str, int] = {}
# The configs' registry (``json settings``): name -> (type, category, min, max, default).
PL_REGISTRY = {
    "plvariant": ("uint8", "tracker", 0, 7, 0),
    "verifiervote": ("uint8", "tracker", 0, 2, 0),
    "onsetpatternbias": ("float", "tracker", 0.0, 2.0, 0.3),
}
pl_settings: dict[str, dict[str, float]] = {}


def pl_reply(dev: str, cmd: str) -> str:
    """The pattern lock measurement's commands: the variant is set, and json info reports it;
    with configs, the registry's settings are set, read and listed."""
    words = cmd.split()
    mine = pl_settings.setdefault(dev, {k: float(v[4]) for k, v in PL_REGISTRY.items()})
    if words[:2] == ["set", "plvariant"]:
        pl_variant[dev] = int(words[2])
    if words[0] == "set" and words[1] in PL_REGISTRY:
        mine[words[1]] = float(words[2])
        return f"{words[1]} = {words[2]}  [tracker]"
    if words[0] == "get" and words[1] in PL_REGISTRY:
        return f"{words[1]} = {mine[words[1]]:.3f}  [tracker]"
    if cmd == "restore_runtime_settings":
        pl_variant[dev] = 0
        mine.update({k: float(v[4]) for k, v in PL_REGISTRY.items()})
    if cmd == "json settings":
        return json.dumps(
            {
                "settings": [
                    {"name": k, "value": mine[k], "type": t, "cat": c, "min": lo, "max": hi}
                    for k, (t, c, lo, hi, _) in PL_REGISTRY.items()
                ]
            }
        )
    if cmd == "json info":
        return json.dumps({"version": STAGING_VERSION, "plVariant": pl_variant.get(dev, 0)})
    return "{}"


def fake_gh(*args: str) -> Any:
    """pattern_lock's gh: the release exists after its first create; every call succeeds."""
    effect("gh " + " ".join(a for a in args[:3]))
    return SimpleNamespace(returncode=0, stdout="", stderr="")


pattern_lock._gh = fake_gh
pattern_lock.discover_tracks = workflows.discover_tracks
pattern_lock.load_track_manifest = lambda d: {t: {"seekOffset": 5} for t in TRACKS}
pattern_lock.track_seconds = lambda t: 100.0
workflows._serialize_raw_capture = lambda *a, **k: {"music": {"t": [], "fields": {}}}
PL_REQ = {
    "sha": "ab" * 20,
    "device_ids": DEVICES,
    "track_dir": "/fake",
    "track_names": TRACKS,
    "variants": [0, 3],
    "runs": 1,
    "min_s": 90.0,
    "publish": True,
}
# Part C's shape: the full system and a leave-one-out, raw captures kept (persist_raw).
PL_CONFIGS_REQ = {
    **{k: v for k, v in PL_REQ.items() if k != "variants"},
    "configs": [
        {"name": "full", "settings": {"plvariant": 5, "verifiervote": 2}},
        {"name": "no-vv", "settings": {"plvariant": 5, "onsetpatternbias": 0.25}},
    ],
}


async def fake_pcm_play(audio_file: str, duration_ms: float, seek: float) -> Any:
    """A playback while both chips send 4 blocks, the third lost."""
    r = await fake_play([], {"name": Path(audio_file).stem}, duration_ms)
    for q in live_queues[-len(DEVICES) :]:
        for k in (0, 1, 3):
            q.put_nowait({"type": "data", "data": {"type": "PCM", "i": 256 * k, "s": "AQA=" * 256}})
    return r[1]


pcm_capture.play_audio = fake_pcm_play
pcm_capture.TAIL_S = 0.05
PCM_REQ = {k: v for k, v in PL_REQ.items() if k not in ("variants", "runs", "publish")}


class FakeCamera:
    """camera_lights.py's replies for a grid whose every LED works."""

    @classmethod
    async def open(cls, regions: str) -> tuple[Any, dict[str, Any]]:
        return cls(), {"ready": True, "regions": 64}

    async def ask(self, req: dict[str, Any]) -> dict[str, Any]:
        if req["op"] == "dark":
            return {"frame_mean": 27.8, "dark_mean": [5000.0] * 64}
        if req["op"] == "lit":
            if "key" not in req:
                return {"lit": list(range(64)), "frame_rise": 0.5}
            x, y = (int(v) for v in req["key"].split(","))
            return {"lit": [y * 8 + x], "frame_rise": 0.01}
        return {"ok": True, "dead": [], "unseen": [], "ambiguous": [], "shared": {}}

    async def close(self) -> None:
        pass


async def fake_capture(devs: list[Any], wav: str | None, seconds: float) -> dict[str, Any]:
    """The stream while a stimulus plays: the noise and the response stimulus are playbacks
    (counted, and a crash point), the silence isn't."""
    global plays
    from tests import hw_synth

    t0 = time.time() * 1000
    if wav is None:
        cap = hw_synth.level(t0, seconds, 0.002)
    else:
        kind = "noise" if "noise" in wav else "response"
        plays += 1
        effect(f"play {kind} start")
        if kill == f"crash:{plays}":
            os._exit(9)
        if kill in (f"drain:{plays}", f"two-drain:{plays}"):
            asyncio.get_running_loop().create_task(sigterm())
        await asyncio.sleep(0.3)
        effect(f"play {kind} end")
        cap = hw_synth.level(t0, seconds, 0.08) if kind == "noise" else hw_synth.response(t0)
    one = cap["devices"]["grid"]
    cap["devices"] = {d.id: one for d in devs}
    return cap


async def hw_info(device: Any) -> dict[str, Any]:
    s3 = device.device_type == "testbox_esp32"
    return {
        "version": STAGING_VERSION,
        "platform": "esp32s3" if s3 else "nrf52840",
        "millis": int(time.time() * 1000),
        "fps": 120.0,
        "maxFrameMs": 20,
        "audioOverruns": 0,
        "streamDropped": 0,
        "frameClockHz": 60,
        "framesLate": 0,
        "serialDropped": 0,
        "serialDroppedLines": 0,
        "serialFlaps": 0,
        "serialDisconnects": 0,
        "clipSamples": 0,
        "loopStackFree": 5220 if s3 else 1756,  # the box's chips (strict rule loop_stack_free)
        "audioSamplesLost": 0,
        "device": {
            "id": device.device_type,
            "width": 8,
            "height": 8,
            "leds": 64,
            "configured": True,
        },
    }


hardware_checks.Camera = FakeCamera  # type: ignore[misc,assignment]
hardware_checks.capture = fake_capture
hardware_checks._info = hw_info
hardware_checks.ffplay = lambda: "/usr/bin/ffplay"
hardware_checks.host_bluetooth = lambda: None


async def reconnect_late() -> None:
    """As after a real restart: discovery connects the devices a while after the start."""
    for d in devices.values():
        d.state = DeviceState.PRESENT
    await asyncio.sleep(1.5)
    for d in devices.values():
        d.state = DeviceState.CONNECTED
        effect(f"{d.id} connected")


async def main() -> None:
    if kill == "newschema":  # this restart's code declares the recorded steps incompatible
        durable.SCHEMA_VERSION = "blinky-work-next"
    if kill == "late":
        asyncio.get_running_loop().create_task(reconnect_late())
        await asyncio.sleep(0)
    durable.configure(data_dir())
    await durable.launch()
    wid_file = out / "workflow_id"
    if mode == "start" and WORKFLOW != "validate":
        jobs = {
            "param-sweep": (
                workflows.param_sweep,
                {**REQ, "param_name": "odfgate", "values": [0.1, 0.2, 0.3, 0.4]},
            ),
            "tune-threshold": (
                workflows.tune_threshold,
                {
                    **REQ,
                    "device_id": "dev-a",
                    "param_name": "odfgate",
                    "low": 0.1,
                    "high": 0.5,
                    "max_steps": 4,
                    "target_metric": "drumF",
                },
            ),
        }
        if WORKFLOW == "staging":
            wid = await durable.submit(staging.staging_suite, STAGING_REQ)
        elif WORKFLOW == "staging-release":
            wid = await durable.submit(
                staging.staging_suite, {**STAGING_REQ, "sha": "ef" * 20, "release": "b217"}
            )
        elif WORKFLOW == "dev-run":
            wid = await durable.submit(dev_run.dev_run, DEV_RUN_REQ)
        elif WORKFLOW == "hardware-checks":
            wid = await durable.submit(hardware_checks.hardware_checks, HW_REQ)
        elif WORKFLOW == "hardware-checks-s3":
            wid = await durable.submit(hardware_checks.hardware_checks, HW_S3_REQ)
        elif WORKFLOW == "pattern-lock":
            wid = await durable.submit(pattern_lock.pattern_lock, PL_REQ)
        elif WORKFLOW == "pattern-lock-configs":
            wid = await durable.submit(pattern_lock.pattern_lock, PL_CONFIGS_REQ)
        elif WORKFLOW == "capture-pcm":
            wid = await durable.submit(pcm_capture.capture_pcm, PCM_REQ)
        elif WORKFLOW == "capture-nn":
            wid = await durable.submit(workflows.capture_nn, "dev-a", 1000.0, str(out / "c.jsonl"))
        else:
            fn, req = jobs[WORKFLOW]
            wid = await durable.submit(fn, req)
        wid_file.write_text(wid)
    elif mode == "start":
        wid = await durable.submit(workflows.validate, REQ)
        wid_file.write_text(wid)
        if kill.startswith("two-"):
            # A second job, queued behind the first on the audio lock. Submitted only once the first holds
            # it: DBOS starts workflows concurrently, so two submitted together take it in either order, and
            # when the second won, test_drain_holds_a_job_waiting_for_the_audio_lock failed (#569's CI).
            for _ in range(1000):  # 10 s
                if workflows._AUDIO.locked():
                    break
                await asyncio.sleep(0.01)
            else:
                raise SystemExit("the first job never took the audio lock")
            second = await durable.submit(workflows.validate, {**REQ, "commands": ["set x 2"]})
            (out / "second_id").write_text(second)
    else:
        wid = wid_file.read_text()
    from dbos import DBOS

    if kill == "newschema":
        st = await DBOS.get_workflow_status_async(wid)
        print(json.dumps({"status": st.status, "app_version": st.app_version}))
        await durable.shutdown()
        return
    handle = await DBOS.retrieve_workflow_async(wid)
    print(json.dumps(await handle.get_result()))
    if (out / "second_id").exists():
        second = await DBOS.retrieve_workflow_async((out / "second_id").read_text())
        print(json.dumps(await second.get_result()))
    await durable.shutdown()


asyncio.run(main())
