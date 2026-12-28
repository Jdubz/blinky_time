"""The hardware checks (docs/TEST_BOX.md, "Hardware checks"; owner, 2026-11-25): one durable
job, ``test.hardware-checks``, of simple yes/no checks that block a merge. They are not quality
checks: the staging quality suite (testing/staging.py) scores the algorithm, and never blocks.

The phases run in order and the job stops at the first one that fails, because a later phase
depends on the earlier ones (no lights, and the camera can't judge anything later):

1. upload: does the firmware run? Flashed and verified through the deploy pipeline, the
   expected version, configured (not safe mode), up past the stability window (the firmware's
   markStable at 60 s; 75 s here, as deploy_local.py) with no reboot, ``json info`` sane.
2. lights: do the LEDs work? The firmware's ``testpattern`` walks the pixels while the camera
   watches the grid through the saved region map (scripts/testbox/camera/camera_lights.py):
   every region must light when its pixel is walked and stay dark otherwise.
3. audio: does the mic work? Its raw level rises clearly when the box speaker plays noise,
   against the silence just before, and no audio samples are lost meanwhile.
4. response: does each analysis feature respond to audio? A synthetic stimulus with isolated
   sections (testing/stimulus.py) and one yes/no per streamed feature (FEATURES below).
5. interfaces: serial round trip, the stream starting and stopping, a runtime settings
   round trip (never saved), the chip's BLE stack, a host BLE scan when the box has an adapter,
   and no reboot or firmware alert across the run.

Which checks a chip gets is its board's list (BOARDS, by device type).

**Every chip of a run at once** (owner, 2026-11-28): one set of speakers, so each stimulus plays
once while every chip's stream is captured; the per-chip work (clock syncs, stream starts, the
stability wait, the interface checks but the host BLE scan) runs concurrently, each chip within
its own timeouts. Flashing stays one chip at a time. Every chip counts toward the verdict, the
box's ESP32-S3 as much as its nRF52840 (owner, 2026-11-28).

**The strict rules** (testing/strict_rules.py): every ``json info`` read the phases make is kept
as a loop window (upload's stability wait, audio's before and after the noise, interfaces' first
read after the response stream and its last), and the rules are judged over them at the end:
non-blocking warnings in the report until the owner makes a rule block, when a failing one is a
failing check here. A run that passes on a PR or staging head goes in the readiness record.

**The serial link counters** (blinky-firmware#317: false "no host" readings absorbed, host
disconnects, bytes and lines dropped) are recorded per chip at the audio phase's start and at the
run's end (``serial``), and the strict rule ``serial_dropped`` (warn) judges drops between the
run's own reads: while the host read, never the boot log dropped while the port was closed for
the flash.

**A rig error is not a firmware failure.** The camera or its region map unusable, the speaker
or ffplay failing, the build service or a package download failing: the job ends with
``rig_error`` set and no verdict on the firmware, and the runner tries again later. A preflight
checks the camera and the speaker before anything is flashed. A chip that stops answering is
judged a firmware failure (a crash is the likely cause; ``--retest`` covers a USB flake).

The job holds the audio lock throughout. The chips are lit (testing/leds.py) from the deploy's
end to the job's end, however it ends, and dark afterwards.

Each phase is one durable step: safe to repeat, its result small (a check list), bulk data (the
response capture) in a file.
"""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import itertools
import json
import logging
import math
import os
import re
import shutil
import statistics
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from ..device.device import alerts_since
from ..firmware import deploy_pipeline
from ..paths import data_dir, firmware_dir
from ..work import durable, jobs
from . import box_config, leds, stimulus, strict_rules
from .audio_player import SpeakerError, kill_orphan_audio, play_audio, stop_audio
from .test_runner import _configure_device, _start_streaming, _stop_streaming, _sync_clock
from .workflows import _connected, _fleet, lit, reserve

log = logging.getLogger(__name__)
T = TypeVar("T")

YES, NO, NA = "yes", "no", "not applicable"
PHASES = ("upload", "lights", "audio", "response", "interfaces")
STABLE_UPTIME_S = 75.0  # past the firmware's markStable (60 s), as deploy_local.py waits
REBOOT_SLACK_MS = 15_000  # uptime may trail wall time this much (polling, clock rates)
MIN_FPS = 30.0  # "json info sane": the loop runs. Frame-time quality is the quality suite's
SILENCE_S = 3.0  # the audio check's silence, read before the noise plays
CAMERA_READY_S = 30.0
CAMERA_REPLY_S = 20.0
# The lights check: a whole-frame brightness rise this big when every LED is on, with the
# regions not lighting, is light the map doesn't cover (the camera or the grid moved): a rig
# error. Measured 2026-11-25: +0.54 with all 64 lit at the test brightness, 0.0 with leds 0.
MAP_MISFIT_FRAME_RISE = 0.25
PATTERN_OFF_SETTLE_S = 0.3  # the generator's first frames after `testpattern off` (60 fps)
LIGHTS_LEVEL = 80  # testpattern colour (white), camera_calibrate.py's default
CAMERA_PYTHON = os.environ.get("BLINKY_CAMERA_PYTHON", "/usr/bin/python3")
SETTINGS_PROBE = "hueshift"  # an effect setting: harmless, restored, never saved


class RigError(Exception):
    """The rig failed (camera, speaker, build service): no verdict on the firmware."""


@dataclass(frozen=True)
class Board:
    """What a device type's chip is checked for. ``regions``: the camera's region map for its
    LEDs (None: no camera view of them, the lights check is not applicable)."""

    platform: str
    leds: int
    regions: str | None
    # The chip's `ble` report must show each of these (empty: no BLE stack check). Per
    # platform, from blinky-firmware's SerialConsole::handleBleCommand: the nRF52840 prints
    # its NUS advertising and its fleet scanner; the ESP32-S3 prints only its NUS state
    # (Esp32BleNus::printDiagnostics, "[BLE] NUS connected=..."; "[BLE] NUS not initialized"
    # without it). It has no fleet advertiser since blinky-firmware#110.
    ble_report: tuple[tuple[str, str], ...] = ()

    @property
    def ble_stack(self) -> bool:
        return bool(self.ble_report)


# Per board, keyed by the box's device config entry (box_config).
BOARDS: dict[str, Board] = {
    "testbox_grid": Board(
        platform="nrf52840",
        leds=64,
        regions="~/.local/share/blinky-camera/regions-grid-1000us.npz",
        ble_report=(("advertising", r"advertising=yes"), ("scanner", r"role=scanner state=active")),
    ),
    # The XIAO ESP32-S3 Sense (PDM mic board and antenna fitted, owner 2026-11-27) with its own
    # 8x8 grid on D0 (fw#50, P3). Its checks count like the nRF52840's (docs/TEST_BOX.md,
    # "ESP32-S3 flash and recovery"). The camera sees its grid too (its own region map, surveyed
    # 2026-11-29), so it gets the lights walk like the nRF52840; every check applies, audio
    # included: no mic or no audio on it is a fault, not "no mic fitted".
    "testbox_esp32": Board(
        platform="esp32s3",
        leds=64,
        regions="~/.local/share/blinky-camera/regions-esp32-1000us.npz",
        ble_report=(("nus", r"\[BLE\] NUS connected=(?:yes|no) "),),
    ),
}


def check(
    phase: str, name: str, device: str, result: str, rule: str, evidence: str, **data: Any
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "phase": phase,
        "name": name,
        "device": device,
        "result": result,
        "rule": rule,
        "evidence": evidence,
    }
    if data:
        out["data"] = data
    return out


def phase_result(checks: list[dict[str, Any]]) -> str:
    return NO if any(c["result"] == NO for c in checks) else YES


# -- the camera worker (lights) ----------------------------------------------------------------


def _camera_script() -> Path:
    return (
        Path(__file__).resolve().parents[3] / "scripts" / "testbox" / "camera" / "camera_lights.py"
    )


class Camera:
    """scripts/testbox/camera/camera_lights.py on the system Python, one JSON line each way."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc

    @classmethod
    async def open(cls, regions: str) -> tuple[Camera, dict[str, Any]]:
        script = _camera_script()
        if not script.is_file():
            raise RigError(f"camera: {script} missing")
        try:
            proc = await asyncio.create_subprocess_exec(
                CAMERA_PYTHON,
                str(script),
                "--regions",
                str(Path(regions).expanduser()),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as e:
            raise RigError(f"camera: can't start {CAMERA_PYTHON}: {e}") from e
        cam = cls(proc)
        try:
            ready = await cam._read(CAMERA_READY_S)
        except RigError:
            await cam.close()
            raise
        if "rig_error" in ready or not ready.get("ready"):
            await cam.close()
            raise RigError(str(ready.get("rig_error") or f"camera: not ready: {ready}"))
        return cam, ready

    async def _read(self, timeout: float) -> dict[str, Any]:
        assert self.proc.stdout is not None
        try:
            line = await asyncio.wait_for(self.proc.stdout.readline(), timeout)
        except TimeoutError as e:
            raise RigError(f"camera: no reply in {timeout:.0f} s") from e
        if not line:
            raise RigError(f"camera: the worker exited ({self.proc.returncode})")
        try:
            got: dict[str, Any] = json.loads(line)
        except ValueError as e:
            raise RigError(f"camera: garbled reply {line[:120]!r}") from e
        return got

    async def ask(self, req: dict[str, Any]) -> dict[str, Any]:
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write((json.dumps(req) + "\n").encode())
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as e:
            raise RigError(f"camera: the worker went away: {e}") from e
        got = await self._read(CAMERA_REPLY_S)
        if "error" in got:
            raise RigError(f"camera: {got['error']}")
        return got

    async def close(self) -> None:
        if self.proc.returncode is None:
            with contextlib.suppress(Exception):
                assert self.proc.stdin is not None
                self.proc.stdin.write(b'{"op": "quit"}\n')
                await self.proc.stdin.drain()
            try:
                await asyncio.wait_for(self.proc.wait(), 10)
            except TimeoutError:
                self.proc.kill()
                await self.proc.wait()


# -- json info ---------------------------------------------------------------------------------


async def _info(device: Any) -> dict[str, Any]:
    return await deploy_pipeline._json_info(device)


async def _reply(device: Any, command: str) -> str:
    return str(await device.protocol.send_command(command))


# -- preflight ---------------------------------------------------------------------------------


async def _each(devices: list[Any], fn: Callable[[Any], Awaitable[T]]) -> list[T]:
    """``fn`` on every chip at once (each on its own USB port), results in the chips' order.
    All of them finish (each within its own timeouts) before the first exception, if any, is
    raised: no chip's work is left running behind the phase. That exception names every chip
    whose ``fn`` raised a device error, each with its own (``_blame``)."""
    got = await asyncio.gather(*(fn(d) for d in devices), return_exceptions=True)
    failed = {d.id: g for d, g in zip(devices, got, strict=True) if isinstance(g, DEVICE_ERRORS)}
    for g in got:
        if isinstance(g, BaseException):
            if failed:
                _blame(g, {i: _evidence(e) for i, e in failed.items()})
            raise g
    return [g for g in got if not isinstance(g, BaseException)]


# The chips a device error came from, on the exception (``_blame``): {device id: evidence}.
CHIPS_ATTR = "blinky_chips"


def _evidence(e: BaseException) -> str:
    return f"{type(e).__name__}: {str(e)[:120]}"


def _blame(e: BaseException, chips: dict[str, str]) -> BaseException:
    """Name the chips ``e`` came from, each with its evidence, for ``_guard``'s "chip answers".
    The innermost naming wins: a phase that runs on one chip at a time names that chip, and
    an ``_each`` above it doesn't rename it."""
    if not getattr(e, CHIPS_ATTR, None):
        setattr(e, CHIPS_ATTR, dict(chips))
    return e


@contextlib.contextmanager
def _chip(d: Any) -> Iterator[None]:
    """Commands to ``d`` alone inside: a device error raised there names ``d`` (``_blame``)."""
    try:
        yield
    except DEVICE_ERRORS as e:
        _blame(e, {d.id: _evidence(e)})
        raise


def ffplay() -> str | None:
    return shutil.which("ffplay")


@durable.step
async def preflight(regions: list[str], need_audio: bool) -> dict[str, Any]:
    """The rig, before anything is flashed: each region map opens on the camera, ffplay is
    there, the stimuli are written. {"error": None | "..."}."""
    t0 = time.monotonic()
    try:
        if need_audio:
            if ffplay() is None:
                raise RigError("speaker: ffplay not found (install ffmpeg)")
            for kind in ("noise", "response"):
                await asyncio.to_thread(stimulus.ensure, kind, data_dir() / "stimuli")
        for path in regions:
            cam, _ = await Camera.open(path)
            await cam.close()
    except RigError as e:
        return {"error": str(e), "seconds": round(time.monotonic() - t0, 1)}
    return {"error": None, "seconds": round(time.monotonic() - t0, 1)}


@durable.step
async def boards(device_ids: list[str]) -> dict[str, str | None]:
    """Each chip's board: the device config entry the box keeps it on (box_config), else the
    device type it reports. The entry first: when an entry's id changes, the chip reports the old
    id until a reboot applies the new config, and that reboot may be this job's flash."""
    return {d.id: box_config.entry_name(d) or d.device_type for d in await _connected(device_ids)}


@durable.step
async def versions_before(device_ids: list[str]) -> dict[str, str | None]:
    """What each chip runs before the flash: a chip still on it afterwards never took the
    write (a rig fault), unlike one that took it and doesn't come back (the firmware's)."""
    out: dict[str, str | None] = {}
    for d in await _connected(device_ids):
        try:
            out[d.id] = (await _info(d)).get("version")
        except Exception as e:  # unreadable before: no evidence either way
            log.warning("hardware checks: %s version before the flash unreadable: %s", d.id, e)
            out[d.id] = None
    return out


# -- 1. upload ---------------------------------------------------------------------------------


def judge_deploy(deploy: dict[str, Any], before: dict[str, str | None]) -> tuple[str, str]:
    """(result, evidence) for the flash: YES, NO (the firmware), or "rig" (no verdict)."""
    if deploy.get("status") == "ok":
        return YES, f"{deploy.get('version')} flashed and verified"
    step, msg = deploy.get("failed_step"), str(deploy.get("message") or "")
    if step in ("targets", "release", "store"):
        # Nothing was written: the build service, a download or a package check, the chips.
        return "rig", f"deploy failed before the flash ({step}): {msg}"
    if step == "flash":
        # run_deploy's failed step keeps the flash result under "detail".
        flash = (deploy.get("steps") or {}).get("flash") or {}
        per = (flash.get("detail") or flash).get("per_device") or {}
        unchanged = [
            d
            for d, r in per.items()
            if r.get("flash") != "ok" and r.get("version") and r.get("version") in before.values()
        ]
        if unchanged and len(unchanged) == len([r for r in per.values() if r.get("flash") != "ok"]):
            return "rig", f"the flash didn't take (still on {per[unchanged[0]]['version']}): {msg}"
    return NO, f"deploy failed at {step}: {msg}"


async def _upload_checks(
    device_ids: list[str], expected: str | None, board_of: dict[str, str | None]
) -> dict[str, Any]:
    """Version, configured, stable past the window, json info sane. Waits until every chip has
    run STABLE_UPTIME_S, polling for a reboot meanwhile (a crash loop after the flash shows as
    an uptime that falls back). Every chip at once: each waits out its own window."""
    t0 = time.monotonic()
    devices = await _chips(device_ids)
    got = await _each(devices, lambda d: _upload_one(d, expected, board_of))
    out = [c for checks, _ in got for c in checks]
    loop = {d.id: ws for d, (_, ws) in zip(devices, got, strict=True)}
    return {"checks": out, "seconds": round(time.monotonic() - t0, 1), "loop": loop}


async def _upload_one(
    d: Any, expected: str | None, board_of: dict[str, str | None]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """One chip's upload checks and its loop windows."""
    out: list[dict[str, Any]] = []
    ws: list[dict[str, Any]] = []
    board = BOARDS.get(board_of.get(d.id) or "")
    try:
        info = await _info(d)
    except Exception as e:
        for name in ("version", "configured", "stable", "info"):
            out.append(check("upload", name, d.id, NO, "json info answers", f"no reply: {e}"))
        return out, ws
    ws.append(strict_rules.window(info, time.time(), "upload"))
    version = info.get("version")
    if expected:
        out.append(
            check(
                "upload",
                "version",
                d.id,
                YES if version == expected else NO,
                "json info version is the build's",
                f"{version}" + ("" if version == expected else f", expected {expected}"),
            )
        )
    else:
        out.append(
            check("upload", "version", d.id, YES, "json info reports a version", f"{version}")
        )
    dev = info.get("device") or {}
    configured = bool(dev.get("configured")) and not dev.get("safeMode")
    want_type = board_of.get(d.id)
    out.append(
        check(
            "upload",
            "configured",
            d.id,
            YES if configured and (not want_type or dev.get("id") == want_type) else NO,
            "configured as its board, not safe mode",
            f"device {dev.get('id')!r}" if configured else f"unconfigured: {dev}",
        )
    )
    # Up past the stability window, no reboot meanwhile.
    rebooted, last = False, int(info.get("millis", 0))
    start_ms, start_t = last, time.time()
    while last < STABLE_UPTIME_S * 1000:
        await asyncio.sleep(min(5.0, max(0.5, STABLE_UPTIME_S - last / 1000)))
        try:
            got = await _info(d)
        except Exception as e:
            rebooted, last = True, 0
            log.warning("hardware checks: %s stopped answering while stabilising: %s", d.id, e)
            break
        ws.append(strict_rules.window(got, time.time(), "upload"))
        ms = int(got.get("millis", 0))
        if ms < last:
            rebooted = True
        last = ms
    info2 = await _info(d) if not rebooted else info
    if not rebooted:
        ws.append(strict_rules.window(info2, time.time(), "upload"))
    reason = info2.get("resetReason")
    out.append(
        check(
            "upload",
            "stable",
            d.id,
            NO if rebooted else YES,
            f"up {STABLE_UPTIME_S:.0f} s (past markStable) with no reboot",
            f"rebooted (uptime {last // 1000} s)"
            if rebooted
            else f"uptime {int(info2.get('millis', 0)) // 1000} s, no reboot "
            f"(watched from {start_ms // 1000} s for {time.time() - start_t:.0f} s)"
            + (f", resetReason {reason}" if reason is not None else "")
            + fault_note(info2),
        )
    )
    problems = sane(info2, d.id, board)
    out.append(
        check(
            "upload",
            "info",
            d.id,
            NO if problems else YES,
            f"json info complete, fps >= {MIN_FPS:.0f}, no ISR allocations",
            "; ".join(problems)
            if problems
            else f"fps {info2.get('fps')}, maxFrameMs {info2.get('maxFrameMs')}, "
            f"heap {info2.get('heapUsed')}/{info2.get('heapTotal')}",
        )
    )
    return out, ws


INFO_KEYS = ("version", "millis", "audioOverruns", "audioSamplesLost", "fps", "maxFrameMs")


def fault_note(info: dict[str, Any]) -> str:
    """The HardFault the chip took before this boot (json info lastFault, blinky-firmware #378), as evidence:
    its PC and task, to map with the build's ELF. Empty when there was none or the firmware doesn't say."""
    f = info.get("lastFault")
    if not isinstance(f, dict):
        return ""
    return (
        f", lastFault before this boot: pc {f.get('pc')} lr {f.get('lr')} cfsr {f.get('cfsr')} "
        f"task {f.get('task') or '?'} at {f.get('uptimeMs')} ms"
    )


def sane(info: dict[str, Any], device_id: str, board: Board | None) -> list[str]:
    """What's wrong with a json info reply, for "json info sane" (empty: nothing)."""
    bad = [f"no {k}" for k in INFO_KEYS if info.get(k) is None]
    fps = info.get("fps")
    if fps is not None and float(fps) < MIN_FPS:
        bad.append(f"fps {fps} < {MIN_FPS:.0f}")
    if info.get("mallocIsr"):
        bad.append(f"mallocIsr {info['mallocIsr']}")
    if board is not None:
        if info.get("platform") != board.platform:
            bad.append(f"platform {info.get('platform')!r}, not {board.platform}")
        leds_ = (info.get("device") or {}).get("leds")
        if leds_ != board.leds:
            bad.append(f"{leds_} LEDs, not {board.leds}")
    sn = info.get("sn")
    if sn and re.fullmatch(r"[0-9A-F]{16}", device_id) and sn != device_id:
        bad.append(f"sn {sn} isn't the device's {device_id}")
    return bad


# -- 2. lights ---------------------------------------------------------------------------------


async def _lights(
    device_ids: list[str], board_of: dict[str, str | None], regions: str | None, brightness: int
) -> dict[str, Any]:
    """Per chip with a camera view: ``leds`` lights it, then the walk. A rig fault raises
    nothing: it returns {"rig_error": ...}."""
    t0 = time.monotonic()
    out: list[dict[str, Any]] = []
    loop: dict[str, list[dict[str, Any]]] = {}
    for d in await _chips(device_ids):
        with _chip(d):  # one chip at a time: what it raises is its own
            board = BOARDS.get(board_of.get(d.id) or "")
            path = regions or (board.regions if board else None)
            if path is None:
                try:
                    out.append(await _leds_applies(d, brightness))
                finally:
                    if brightness != leds.TEST_BRIGHTNESS:
                        with contextlib.suppress(Exception):  # the run's level for what follows
                            await leds.send(d, str(leds.TEST_BRIGHTNESS))
                out.append(
                    check(
                        "lights", "walk", d.id, NA, "every LED lights", "no camera view of its LEDs"
                    )
                )
                continue
            try:
                out += await _lights_one(d, path, brightness, loop.setdefault(d.id, []))
            except RigError as e:
                return {
                    "checks": out,
                    "rig_error": str(e),
                    "seconds": round(time.monotonic() - t0, 1),
                }
            finally:
                with contextlib.suppress(Exception):
                    await _reply(d, "testpattern off")
                if brightness != leds.TEST_BRIGHTNESS:
                    with contextlib.suppress(Exception):  # the run's level for what follows
                        await leds.send(d, str(leds.TEST_BRIGHTNESS))
            # The generator's first frames after the pattern (it wasn't drawn during the walk, so
            # its first frame catches up the pause): a read here places a late slot on that resume
            # or after it (blinky-firmware#294's late slots, 2026-12-04/05).
            await asyncio.sleep(PATTERN_OFF_SETTLE_S)
            loop.setdefault(d.id, []).append(
                strict_rules.window(await _info(d), time.time(), "lights, after testpattern off")
            )
    return {
        "checks": out,
        "rig_error": None,
        "seconds": round(time.monotonic() - t0, 1),
        "loop": loop,
    }


async def _leds_applies(d: Any, brightness: int) -> dict[str, Any]:
    """The runtime ``leds`` override applies (never saved): the lights check's first half, run
    on every chip, with or without a camera view of its LEDs."""
    rule_leds = f"`leds {brightness}` applies (runtime override)"
    try:
        status = await leds.send(d, str(brightness))
    except (ValueError, OSError, TimeoutError) as e:
        return check("lights", "leds", d.id, NO, rule_leds, f"`leds` failed: {e}")
    if status is None or status.get("brightness") != brightness or not status.get("override"):
        return check("lights", "leds", d.id, NO, rule_leds, f"`leds {brightness}` left {status}")
    return check("lights", "leds", d.id, YES, rule_leds, f"{status}")


async def _lights_one(
    d: Any, regions: str, brightness: int, loop: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """The walk; its ``json info`` reads before and after it go to ``loop`` (the strict rules'
    windows), so a late frame slot is placed before, in or after the walk."""
    ws = loop if loop is not None else []
    applied = await _leds_applies(d, brightness)
    if applied["result"] == NO:
        return [applied]
    out = [applied]
    info = await _info(d)
    ws.append(strict_rules.window(info, time.time(), "lights"))
    dev = info.get("device") or {}
    width, height = int(dev.get("width") or 0), int(dev.get("height") or 0)
    rule = "every pixel lights its own region when walked, none lights otherwise"
    cam, ready = await Camera.open(regions)
    t0 = time.monotonic()
    try:
        reply = await _reply(d, "testpattern solid 0 0 0")
        if "OK" not in reply:
            out.append(
                check("lights", "walk", d.id, NO, rule, f"testpattern refused: {reply[:80]}")
            )
            return out
        await asyncio.sleep(0.2)
        dark = await cam.ask({"op": "dark", "n": 30})
        lvl = LIGHTS_LEVEL
        await _reply(d, f"testpattern solid {lvl} {lvl} {lvl}")
        allon = await cam.ask({"op": "lit", "skip": 4, "n": 3})
        n = int(ready.get("regions") or 0)
        if len(allon["lit"]) < 0.9 * n and float(allon["frame_rise"]) >= MAP_MISFIT_FRAME_RISE:
            raise RigError(
                f"camera: the region map doesn't fit ({len(allon['lit'])}/{n} regions lit with "
                f"every LED on, but the frame brightened by {allon['frame_rise']}): the camera "
                "or the grid moved; re-run the survey"
            )
        for y in range(height):
            for x in range(width):
                await _reply(d, f"testpattern pixel {x} {y} {lvl} {lvl} {lvl}")
                await cam.ask({"op": "lit", "skip": 4, "n": 3, "key": f"{x},{y}"})
        ws.append(strict_rules.window(await _info(d), time.time(), "lights, after the walk"))
        rep = await cam.ask({"op": "report", "width": width, "height": height})
    finally:
        await cam.close()
    # The camera is a secondary review; the walk's job is "does every LED light". A dead pixel
    # (it lit no region) or an unseen region (no pixel lit it) fails it. Ambiguous pixels (one
    # pixel lit more than one region) and shared regions are light bleeding between regions as
    # the camera sees them: reported in the evidence, never a failure (owner, 2026-11-29, after
    # two merges blocked by them on an unchanged nRF52840 image with all 64 regions lit).
    ok = not rep.get("dead") and not rep.get("unseen")
    if rep.get("ok"):
        ev = (
            f"{width * height}/{n} pixels each lit one region, all {n} regions seen"
            f" (all-on: {len(allon['lit'])}/{n}; facing {'reading order' if rep.get('reading_order') else 'another way'})"
        )
    elif ok:
        bleed = [f"{len(rep['ambiguous'])} ambiguous"] if rep.get("ambiguous") else []
        if rep.get("shared"):
            bleed.append(f"{len(rep['shared'])} shared regions")
        ev = (
            f"every pixel lit a region and all {n} regions were seen; camera bleed, not counted:"
            f" {', '.join(bleed)} (all-on: {len(allon['lit'])}/{n} regions lit)"
        )
    else:
        parts = []
        for key in ("dead", "ambiguous", "unseen"):
            if rep.get(key):
                parts.append(f"{len(rep[key])} {key}")
        if rep.get("shared"):
            parts.append(f"{len(rep['shared'])} shared regions")
        ev = ", ".join(parts) + f" (all-on: {len(allon['lit'])}/{n} regions lit)"
    out.append(
        check(
            "lights",
            "walk",
            d.id,
            YES if ok else NO,
            rule,
            ev,
            dead=rep.get("dead", [])[:64],
            unseen=rep.get("unseen", [])[:64],
            ambiguous=rep.get("ambiguous", [])[:16],
            shared=dict(list((rep.get("shared") or {}).items())[:16]),
            camera_s=round(time.monotonic() - t0, 1),
            dark_frame_mean=dark.get("frame_mean"),
            allon_frame_rise=allon.get("frame_rise"),
        )
    )
    return out


# -- capture (audio, response) -----------------------------------------------------------------

# The stream fields kept per line (debug + fast mode), by the name a row keeps them under: the
# level object "a", the music object "m" (whose "a", rhythm active, becomes "active") and the
# frame metrics "v".
FIELDS: dict[str, tuple[str, str]] = {
    "raw": ("a", "raw"),
    "l": ("a", "l"),
    "alive": ("a", "alive"),
    "act": ("v", "act"),
    "active": ("m", "a"),
    **{
        k: ("m", k)
        for k in (
            "e",
            "p",
            "nn",
            "pp",
            "bpm",
            "ph",
            "q",
            "str",
            "per",
            "od",
            "conf",
            "cent",
            "roll",
            "hfc",
            "rflux",
        )
    },
}
# The coupled-rhythm signals (blinky-firmware RhythmSignals, reported only; its plan's L6): S1's lock
# period and support, S2's agreement (the period in force / the lock), S3's predictability and
# evidence, fold peakiness and the trust Q, in "m", each null until measured. A row keeps them
# even when null, so a line without the key (firmware that stopped streaming it) is told apart.
RS_KEYS = ("lp", "lsup", "agr", "agl", "rp", "rn", "fpk", "tq")
FIELDS.update({k: ("m", k) for k in RS_KEYS})
# The pattern-sequence table's (rps, rpc, psk; plan 4.18) and the cycle choice's (ccm, ccf, cc1; plan 4.24)
# fields were checked here until blinky-firmware removed both structures (2026-12-08, #402); nothing reads
# them now, on firmware that still streams them or not.
# The kick evidence (blinky-firmware's plan 4.25, reported only): the share of decided kick events
# confirmed as percussive, an 8 s average (kcf), and the last decided event's percussiveness in dB
# (kpd), both null until the first decision. Checked like RS_KEYS, on firmware that streams them;
# firmware from before them streams neither, and the rest of the check is unchanged for it.
KE_KEYS = ("kcf", "kpd")
FIELDS.update({k: ("m", k) for k in KE_KEYS})
# The pattern lock signal (blinky-firmware's plan 4.27, reported only): the lock (plk, 0 or 1), the hits
# among its last outcomes and their count (plc, [hits, n], n <= 16), the frames to the next predicted hit
# (pln, null with nothing predicted) and the cycle's predicted bins (plm). Checked like KE_KEYS, on
# firmware that streams them.
PL_KEYS = ("plk", "plc", "pln", "plm")
FIELDS.update({k: ("m", k) for k in PL_KEYS})
# The pattern lock's cycle record (blinky-firmware's plan 4.27, reported only): the frame pln counts from
# on every line (sf, the chip's frame clock), checked like KE_KEYS; and on the first line after each
# cycle report the record itself (plr: [cycle, variant, frame, backQ, pQ, lock, len, "mask", foldLen,
# "fold", foldLock], PatternLockSignal::writeRecord), checked by _pl_records on firmware that streams it.
SF_KEYS = ("sf",)
FIELDS.update({k: ("m", k) for k in SF_KEYS})
FIELDS["plr"] = ("m", "plr")
# The cycle record's shadow (blinky-firmware's plan 5.3i, Part C's infrastructure; reported only),
# on the line of its record while the runtime setting plshadow is on (the response phase turns it on
# on firmware that reports plShadow): [cycle, frame, backQ, pQ, memBias, gate, 6 x (len, "mask"),
# from, to, dropped, [back, kind, vp, ...]] (PatternLockSignal::writeShadow), checked by _pl_shadows.
FIELDS["pls"] = ("m", "pls")
# blinky-firmware's part A ports (2026-12-24, reported only), each checked like KE_KEYS on firmware that
# streams it: S5 phase synchrony (plan 4.8: sy, the synchrony, and dph, its running signed offset in ms);
# the onset verifier (vp, the last scored pick's hit score); the hi-hat grid (plan 4.16: tt, the tatum in
# frames, tok, the last decision's period a tatum multiple, 0 or 1, and agt, S2's agreement with the
# tatum's vote added); the pumping score (plan 4.19, 2026-12-25: dk, the latest scored kick event's
# pad-band dip in dB, and pmp, pumping in force, 0 or 1, null until 32 events are scored).
S5_KEYS = ("sy", "dph")
VER_KEYS = ("vp",)
TATUM_KEYS = ("tt", "tok", "agt")
PUMP_KEYS = ("dk", "pmp")
for _group in (S5_KEYS, VER_KEYS, TATUM_KEYS, PUMP_KEYS):
    FIELDS.update({k: ("m", k) for k in _group})
# Range-checked but never required to be measured: a groove without a regular hat grid at the mic reads
# no tatum, and the firmware's design is "absent, not wrong" (plan 4.16). Their measured shares are
# reported.
RS_MAY_BE_ABSENT = frozenset({"tt", "tok"})
OPTIONAL_RS_GROUPS = (KE_KEYS, PL_KEYS, SF_KEYS, S5_KEYS, VER_KEYS, TATUM_KEYS, PUMP_KEYS)


def _row(data: dict[str, Any], offset: float) -> dict[str, Any] | None:
    """One stream line as a row on the host clock (``t``, epoch ms), or None without a
    firmware timestamp."""
    m = data.get("m") or {}
    if "ts" not in m:
        return None
    row: dict[str, Any] = {"t": float(m["ts"]) + offset}
    for name, (sub, key) in FIELDS.items():
        obj = data.get(sub) or {}
        v = obj.get(key)
        if v is not None or (
            (name in RS_KEYS or any(name in g for g in OPTIONAL_RS_GROUPS)) and key in obj
        ):
            row[name] = v
    return row


async def capture(devices: list[Any], wav: str | None, seconds: float) -> dict[str, Any]:
    """Each chip's stream while ``wav`` plays (or ``seconds`` of silence with None): rows on the
    host clock (epoch ms, through the firmware clock: _sync_clock), detections likewise, and
    when the playback started. Streaming (debug, fast, detections) only for the capture."""
    syncs = await _each(devices, _sync_clock)
    offsets = {
        d.id: float(sync["offset_ms"]) if sync else math.nan
        for d, sync in zip(devices, syncs, strict=True)
    }
    queues = {d.id: d.subscribe_stream() for d in devices}
    got: dict[str, dict[str, list[Any]]] = {
        d.id: {"rows": [], "onsets": [], "held": []} for d in devices
    }

    async def drain(dev: str, q: asyncio.Queue[dict[str, Any] | None]) -> None:
        while True:
            msg = await q.get()
            if msg is None:
                return
            off = offsets[dev]
            if math.isnan(off):  # no sync: the arrival time, less transport
                off = time.time() * 1000 - float(
                    ((msg.get("data") or {}).get("m") or {}).get("ts", 0)
                )
            data = msg.get("data") or {}
            if msg.get("type") == "audio":
                row = _row(data, off)
                if row:
                    got[dev]["rows"].append(row)
            elif msg.get("type") == "transient" and data.get("timestampMs") is not None:
                got[dev]["onsets"].append(float(data["timestampMs"]) + off)
                # how much later than that the chip confirmed and sent it (blinky-firmware#615)
                got[dev]["held"].append(float(data.get("heldMs") or 0))

    tasks = [asyncio.create_task(drain(i, q)) for i, q in queues.items()]
    result: dict[str, Any] = {"offsets": offsets}
    try:
        await kill_orphan_audio()
        await _each(devices, lambda d: _start_streaming([d]))
        await asyncio.sleep(1.0)
        if wav is None:
            result["start_ms"] = time.time() * 1000
            await asyncio.sleep(seconds)
            result["played"] = True
        else:
            try:
                pb = await play_audio(wav)
            except SpeakerError as e:  # a rig error (the callers'), not the firmware's
                result["played"] = False
                result["play_error"] = str(e)
            else:
                result["start_ms"] = pb.audio_start_time_ms
                result["played"] = pb.success
                result["play_error"] = pb.error
            await asyncio.sleep(1.0)  # the stimulus' tail through the lag
    finally:
        await _stop_streaming(devices)
        await stop_audio()
        for t in tasks:
            t.cancel()
        for d in devices:
            d.unsubscribe_stream(queues[d.id])
    result["devices"] = got
    return result


def _vals(rows: list[dict[str, Any]], key: str, a_ms: float, b_ms: float) -> list[float]:
    """``key`` in the rows from ``a_ms`` to ``b_ms`` (rows in time order: bisected)."""
    lo = bisect.bisect_left(rows, a_ms, key=lambda r: r["t"])
    hi = bisect.bisect_left(rows, b_ms, lo=lo, key=lambda r: r["t"])
    return [float(r[key]) for r in rows[lo:hi] if r.get(key) is not None]


def _median(xs: list[float]) -> float | None:
    return statistics.median(xs) if xs else None


def _rnd(x: float | None, n: int = 4) -> float | None:
    return None if x is None else round(x, n)


# -- 3. audio ----------------------------------------------------------------------------------

MIC_RISE = 4.0  # noise median raw level at least this many times silence's median


def judge_audio(
    device_id: str,
    silence: dict[str, Any],
    noise: dict[str, Any],
    before: dict[str, Any],
    after: dict[str, Any],
) -> list[dict[str, Any]]:
    s_rows = silence["devices"][device_id]["rows"]
    n_rows = sorted(noise["devices"][device_id]["rows"], key=lambda r: float(r["t"]))
    t0 = float(noise["start_ms"])
    # The noise's middle (past the speaker's start lag, before its end).
    quiet = [float(r["raw"]) for r in s_rows if r.get("raw") is not None]
    loud = _vals(n_rows, "raw", t0 + 1000, t0 + (stimulus.NOISE_S - 0.2) * 1000)
    q, lo = _median(quiet), _median(loud)
    alive = [r.get("alive") for r in s_rows + n_rows if r.get("alive") is not None]
    rule = f"raw level with noise >= {MIC_RISE:g}x silence's (medians), PDM alive throughout"
    if not quiet or not loud:
        mic = check(
            "audio",
            "mic",
            device_id,
            NO,
            rule,
            f"no level lines (silence {len(quiet)}, noise {len(loud)})",
        )
    else:
        ok = (
            q is not None
            and lo is not None
            and lo >= MIC_RISE * max(q, 1e-5)
            and all(a == 1 for a in alive)
        )
        dead = sum(1 for a in alive if a != 1)
        mic = check(
            "audio",
            "mic",
            device_id,
            YES if ok else NO,
            rule,
            f"raw {_rnd(q)} silent -> {_rnd(lo)} with noise ({(lo or 0) / max(q or 0, 1e-5):.0f}x)"
            + (f"; PDM dead in {dead} lines" if dead else ""),
            silence=_rnd(q),
            noise=_rnd(lo),
        )
    grew = {
        k: int(after.get(k) or 0) - int(before.get(k) or 0)
        for k in ("audioOverruns", "audioSamplesLost")
    }
    counters = check(
        "audio",
        "samples",
        device_id,
        YES if not any(grew.values()) else NO,
        "no audio overruns or samples lost while listening",
        ", ".join(f"{k} +{v}" for k, v in grew.items()),
    )
    return [mic, counters]


async def _audio(device_ids: list[str]) -> dict[str, Any]:
    t0 = time.monotonic()
    devices = await _chips(device_ids)
    # Runtime defaults, as a test session (never saved).
    await _each(devices, lambda d: _configure_device(d, None))
    before = dict(zip([d.id for d in devices], await _each(devices, _info), strict=True))
    loop = {i: [strict_rules.window(v, time.time(), "audio")] for i, v in before.items()}
    silence = await capture(devices, None, SILENCE_S)
    wav = await asyncio.to_thread(stimulus.ensure, "noise", data_dir() / "stimuli")
    noise = await capture(devices, str(wav), stimulus.NOISE_S)
    if not noise.get("played"):
        return {
            "checks": [],
            "rig_error": f"speaker: {noise.get('play_error') or 'playback failed'}",
            "seconds": round(time.monotonic() - t0, 1),
        }
    after = dict(zip([d.id for d in devices], await _each(devices, _info), strict=True))
    for i, v in after.items():
        loop[i].append(strict_rules.window(v, time.time(), "audio, streaming"))
    out: list[dict[str, Any]] = []
    for d in devices:
        out += judge_audio(d.id, silence, noise, before[d.id], after[d.id])
    return {
        "checks": out,
        "rig_error": None,
        "seconds": round(time.monotonic() - t0, 1),
        "loop": loop,
    }


# -- 4. response -------------------------------------------------------------------------------

LAG_RANGE_MS = (100, 900)  # the playback's start to the detections (~220 ms with the ALSA player)
HELD_MAX_MS = 48.0  # the vote holds a hit 2 frames of 16 ms; one more for a late update
LAG_TOL_MS = 40  # a detection within this of a hit (shifted by the lag) matches it
ON_WINDOW_MS = (-20, 120)  # a feature's samples "at a hit": from just before to 120 ms after
DEFAULT_LAG_MS = 300.0
LATE_S = 12.0  # the groove's last seconds: tempo and phase judged once locked


def _sec(kind: str) -> stimulus.Section:
    return next(s for s in stimulus.RESPONSE_SECTIONS if s.kind == kind)


def _hits_ms(t0: float, section: stimulus.Section, kind: str | None = None) -> list[float]:
    return [t0 + h * 1000 for h in stimulus.hit_times(section, kind)]


def find_lag(
    onsets: list[float], rows: list[dict[str, Any]], t0: float
) -> tuple[float, str, int, int]:
    """The rig's lag this run (ms): where the most kick/snare hits have a detection within
    LAG_TOL_MS (as the scorer searches it); if under half match, where the mic's raw level
    peaks after the hits; else DEFAULT_LAG_MS. (lag, source, matched, hits)."""
    hits = [h for k in ("kick", "snare") for h in _hits_ms(t0, _sec(k))] + _hits_ms(
        t0, _sec("groove"), "kick"
    )
    ons = sorted(onsets)
    counts = {
        lag: sum(1 for h in hits if _near(ons, h + lag, LAG_TOL_MS))
        for lag in range(LAG_RANGE_MS[0], LAG_RANGE_MS[1] + 1, 10)
    }
    top = max(counts.values())
    best = (top, statistics.median_low([lag for lag, n in counts.items() if n == top]))
    if best[0] >= len(hits) / 2:
        # The middle of the lags that match the most: the tolerance makes a plateau.
        return float(best[1]), "detections", best[0], len(hits)
    level = (-1.0, DEFAULT_LAG_MS)
    for lag in range(LAG_RANGE_MS[0], LAG_RANGE_MS[1] + 1, 10):
        v = [x for h in hits for x in _vals(rows, "raw", h + lag, h + lag + 40)]
        if v and statistics.fmean(v) > level[0]:
            level = (statistics.fmean(v), float(lag))
    if level[0] > 0:
        return level[1], "mic level", best[0], len(hits)
    return DEFAULT_LAG_MS, "default", best[0], len(hits)


def _near(sorted_xs: list[float], x: float, tol: float) -> bool:
    i = bisect.bisect_left(sorted_xs, x - tol)
    return i < len(sorted_xs) and sorted_xs[i] <= x + tol


def _on_off(
    rows: list[dict[str, Any]],
    hits: list[float],
    key: str,
    lag: float,
    half: float,
    held: Callable[[float], float] | None = None,
) -> tuple[float | None, float | None]:
    """Mean of ``key`` in the windows at the hits and half a period later (between hits). ``held``:
    how much later than it heard a hit the chip sent it; the window at that hit starts so much later
    (the one between hits doesn't move)."""

    def mean_in(a: float, b: float, late: Callable[[float], float] | None) -> float | None:
        v = []
        for h in hits:
            at = h + lag + (late(h) if late else 0.0)
            v += _vals(rows, key, at + a, at + b)
        return statistics.fmean(v) if v else None

    return mean_in(*ON_WINDOW_MS, held), mean_in(*between_window(half), None)


def between_window(half: float) -> tuple[float, float]:
    """The window between hits ``2 * half`` ms apart, from each hit: as long as the one at a hit, but
    ended LAG_TOL_MS before the next hit. The lag is only known to that tolerance, so a window that ran
    closer read the next hit as "between". Among the hats (250 ms apart) it ended 5 ms before the next
    one, which failed the nRF52840's hfc check on unchanged firmware (blinky-firmware#556, #615)."""
    return half + ON_WINDOW_MS[0], min(half + ON_WINDOW_MS[1], 2 * half - LAG_TOL_MS)


@dataclass(frozen=True)
class Feature:
    name: str
    field: str  # the stream field (TRANSIENT: the detection events)
    rule: str
    judge: Callable[[dict[str, Any]], tuple[bool, str, dict[str, Any]]]


def _held_at(ctx: dict[str, Any], hit: float) -> float:
    """How long the chip held the detection nearest ``hit`` before sending it (ms): 0 with none within
    the lag's tolerance or from firmware that doesn't say, and at most HELD_MAX_MS, so a delay past the
    vote's own still counts against the check."""
    near = [
        (abs(t - hit - ctx["lag"]), h)
        for t, h in zip(ctx["onsets"], ctx.get("held") or [], strict=False)
        if abs(t - hit - ctx["lag"]) <= LAG_TOL_MS
    ]
    return min(min(near)[1], HELD_MAX_MS) if near else 0.0


def _ctx_onoff(
    ctx: dict[str, Any], key: str, kind: str, when_sent: bool = False
) -> tuple[float | None, float | None]:
    sec = _sec(kind)
    half = (sec.period or stimulus.BEAT_S) * 500
    held = (lambda h: _held_at(ctx, h)) if when_sent else None
    return _on_off(ctx["rows"], _hits_ms(ctx["t0"], sec), key, ctx["lag"], half, held)


def _diff_rule(
    key: str,
    kinds: tuple[str, ...],
    min_diff: float = 0.0,
    min_ratio: float = 0.0,
    when_sent: bool = False,
) -> Callable[[dict[str, Any]], tuple[bool, str, dict[str, Any]]]:
    def judge(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
        ok, parts, data = True, [], {}
        for kind in kinds:
            on, off = _ctx_onoff(ctx, key, kind, when_sent)
            data[kind] = [_rnd(on), _rnd(off)]
            if on is None or off is None:
                ok = False
                parts.append(f"{kind}: no samples")
                continue
            good = on - off >= min_diff and on >= min_ratio * off and on > off
            ok = ok and good
            parts.append(f"{kind} {_rnd(on, 3)} vs {_rnd(off, 3)}")
        return ok, "; ".join(parts) + " (at hits vs between)", data

    return judge


def _onsets(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    """Detections at the kick and at the snare hits (each), more than between hits (pooled:
    a kick's tail still sounds half a beat on, and the chip detects in it too)."""
    ons, ok, parts, data = sorted(ctx["onsets"]), True, [], {}
    n_on = n_off = n = 0
    for kind in ("kick", "snare"):
        sec = _sec(kind)
        half = (sec.period or stimulus.BEAT_S) * 500
        hits = [h + ctx["lag"] for h in _hits_ms(ctx["t0"], sec)]
        on = sum(1 for h in hits if _near(ons, h + 20, 60))  # -40..+80 ms
        off = sum(1 for h in hits if _near(ons, h + half + 20, 60))
        n_on, n_off, n = n_on + on, n_off + off, n + len(hits)
        data[kind] = [round(on / len(hits), 2), round(off / len(hits), 2)]
        ok = ok and on / len(hits) >= ONSET_MIN_HIT
        parts.append(f"{kind} {on / len(hits):.0%} of hits (between hits {off / len(hits):.0%})")
    ok = ok and (n_on - n_off) / n >= ONSET_MARGIN
    parts.append(f"pooled {n_on / n:.0%} vs {n_off / n:.0%}")
    return ok, "; ".join(parts), data


def _groove_late(ctx: dict[str, Any], key: str) -> list[float]:
    g = _sec("groove")
    a = ctx["t0"] + (g.end - LATE_S) * 1000 + ctx["lag"]
    return _vals(ctx["rows"], key, a, a + LATE_S * 1000)


def _tempo_ok(bpm: float | None, tol: float) -> bool:
    return bpm is not None and any(
        abs(bpm - t) <= tol * t for t in (stimulus.BPM, stimulus.BPM / 2, stimulus.BPM * 2)
    )


def _tempo(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    bpm = _median(_groove_late(ctx, "bpm"))
    return (
        _tempo_ok(bpm, TEMPO_TOL),
        f"median {bpm} BPM over the groove's last {LATE_S:g} s",
        {"bpm": bpm},
    )


def _period(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    per = _median(_groove_late(ctx, "per"))
    bpm = 60 * FRAME_HZ / per if per else None
    return (
        _tempo_ok(bpm, PERIOD_TOL),
        f"median period {per} frames = {_rnd(bpm, 1)} BPM",
        {"per": per},
    )


def _strength(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    st = _median(_groove_late(ctx, "str"))
    act = _groove_late(ctx, "active")
    frac = sum(1 for a in act if a == 1) / len(act) if act else 0.0
    ok = st is not None and st >= MIN_RHYTHM and frac >= 0.5
    return (
        ok,
        f"median strength {st}, active {frac:.0%} of the groove's last {LATE_S:g} s",
        {"str": st, "active": round(frac, 2)},
    )


def _periodicity(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    c = _median(_groove_late(ctx, "conf"))
    return (
        c is not None and c >= MIN_RHYTHM,
        f"median {c} over the groove's last {LATE_S:g} s",
        {"conf": c},
    )


def _plp_phase(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    """The PLP phase locks: at the groove's late kicks it sits at one value (circular
    concentration), and it wraps once per beat of the reported tempo."""
    g = _sec("groove")
    rows = ctx["rows"]
    kicks = [
        h + ctx["lag"] for h in _hits_ms(ctx["t0"], g) if h >= ctx["t0"] + (g.end - LATE_S) * 1000
    ]
    ph = []
    for k in kicks:
        near = [r for r in rows if abs(r["t"] - k) <= 15 and r.get("ph") is not None]
        if near:
            ph.append(float(near[0]["ph"]))
    if not ph:
        return False, "no phase samples at the kicks", {}
    c = statistics.fmean(math.cos(2 * math.pi * p) for p in ph)
    s = statistics.fmean(math.sin(2 * math.pi * p) for p in ph)
    conc = math.hypot(c, s)
    late = [r for r in rows if r.get("ph") is not None and kicks[0] <= r["t"] < kicks[-1] + 500]
    wraps = sum(
        1 for a, b in itertools.pairwise(late) if float(a["ph"]) > 0.7 and float(b["ph"]) < 0.3
    )
    secs = max((late[-1]["t"] - late[0]["t"]) / 1000, 1e-3) if late else 1e-3
    bpm = _median(_groove_late(ctx, "bpm")) or 0.0
    rate, want = wraps / secs, bpm / 60
    ok = conc >= MIN_PHASE_CONC and want > 0 and abs(rate - want) <= WRAP_TOL * want
    return (
        ok,
        f"concentration {conc:.2f} at {len(ph)} kicks; {rate:.2f} wraps/s for {want:.2f} beats/s",
        {"conc": round(conc, 2), "wraps_per_s": round(rate, 2)},
    )


def _beats(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    q = _groove_late(ctx, "q")
    bpm = _median(_groove_late(ctx, "bpm")) or 0.0
    n = sum(1 for x in q if x == 1)
    want = bpm / 60 * LATE_S
    ok = want > 0 and abs(n - want) <= WRAP_TOL * want + 1
    return ok, f"{n} beat events in {LATE_S:g} s for {want:.1f} beats at {bpm} BPM", {"beats": n}


def _density(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    g = _sec("groove")
    a, b = ctx["t0"] + g.start * 1000 + ctx["lag"], ctx["t0"] + g.end * 1000 + ctx["lag"]
    rate = sum(1 for t in ctx["onsets"] if a <= t < b) / g.seconds
    od = _median(_groove_late(ctx, "od"))
    ok = od is not None and od >= 0.5 and rate > 0 and 0.5 * rate <= od <= 2 * rate
    return (
        ok,
        f"median {od}/s, detections {rate:.1f}/s in the groove",
        {"od": od, "rate": round(rate, 2)},
    )


def _bands(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    """Spectral centroid at the hits: low for kicks, higher for snares and hats."""
    at = {k: _ctx_onoff(ctx, "cent", k)[0] for k in ("kick", "snare", "hat")}
    k, s, h = at["kick"], at["snare"], at["hat"]
    ok = None not in (k, s, h) and min(s or 0, h or 0) >= BAND_RATIO * (k or 0) and (k or 0) >= 0
    return (
        ok,
        f"centroid at kicks {_rnd(k, 1)}, snares {_rnd(s, 1)}, hats {_rnd(h, 1)}",
        {k_: _rnd(v, 2) for k_, v in at.items()},
    )


def _rolloff(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    k = _ctx_onoff(ctx, "roll", "kick")[0]
    h = _ctx_onoff(ctx, "roll", "hat")[0]
    ok = k is not None and h is not None and h >= BAND_RATIO * k + 1
    return (
        ok,
        f"rolloff at kicks {_rnd(k, 1)}, hats {_rnd(h, 1)}",
        {"kick": _rnd(k, 2), "hat": _rnd(h, 2)},
    )


def _plp_pulse(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    g = _sec("groove")
    hits = [h for h in _hits_ms(ctx["t0"], g) if h >= ctx["t0"] + (g.end - LATE_S) * 1000]
    on, off = _on_off(ctx["rows"], hits, "pp", ctx["lag"], stimulus.BEAT_S * 500)
    ok = on is not None and off is not None and on - off >= 0.05
    return (
        ok,
        f"{_rnd(on, 3)} at the groove's late kicks vs {_rnd(off, 3)} between",
        {"on": _rnd(on), "off": _rnd(off)},
    )


# RhythmSignals' fields (RS_KEYS): each one's range by construction whenever it is measured.
# lp is a period in spectral frames (the ACF's 20-160 and its multiples up to 4 beats); lsup, agr,
# agl and tq are shares or probabilities; rp = 1 - IC/IC0 is at most 1 and unbounded below (a
# surprise), so only finite; rn is a mean count per bin, capped at 200 (S3's count ceiling); fpk =
# (max - mean)/max of the fold, in [0, 1).
RS_RANGES: dict[str, tuple[float, float]] = {
    "lp": (1.0, 700.0),
    "lsup": (0.0, 1.0),
    "agr": (0.0, 1.0),
    "agl": (0.0, 1.0),
    "rp": (-math.inf, 1.0),
    "rn": (0.0, 200.0),
    "fpk": (0.0, 1.0),
    "tq": (0.0, 1.0),
    # KE_KEYS: kcf is a share; kpd is a difference of two levels clamped to +-127 dB, so within +-254 dB
    "kcf": (0.0, 1.0),
    "kpd": (-254.0, 254.0),
    # PL_KEYS: plk is 0 or 1; pln is at most 3 cycles of the longest lock period (lp's 700) plus a frame;
    # plm counts a cycle's predicted hits, at most 16 (plc, a pair, is checked by _pl_history_ok)
    "plk": (0.0, 1.0),
    "pln": (0.0, 2101.0),
    "plm": (0.0, 16.0),
    # SF_KEYS: a uint32 frame count
    "sf": (0.0, 4294967295.0),
    # S5_KEYS: sy is an average of cosines capped at 0.95; dph averages offsets clamped to +-100 ms
    "sy": (-1.0, 0.95),
    "dph": (-100.0, 100.0),
    # VER_KEYS: a probability
    "vp": (0.0, 1.0),
    # TATUM_KEYS: tt is a peak lag in 4-20 frames, refined by a parabola (+-0.5) and possibly divided by a
    # multiple m >= 2 of a peak within one lag of m tau, so within 2.5-20.5; tok is 0 or 1; agt is a share
    "tt": (2.5, 20.5),
    "tok": (0.0, 1.0),
    "agt": (0.0, 1.0),
    # PUMP_KEYS: dk is max(0, a level minus the window's trough), so >= 0 and finite; pmp is 0 or 1
    "dk": (0.0, math.inf),
    "pmp": (0.0, 1.0),
}


def _pl_history_ok(v: Any) -> bool:
    """plc: [hits, n], integers with 0 <= hits <= n <= 16 (the lock's 16-outcome history)."""
    return (
        isinstance(v, list)
        and len(v) == 2
        and all(isinstance(x, int) and not isinstance(x, bool) for x in v)
        and 0 <= v[0] <= v[1] <= 16
    )


PL_MAX_BINS = 264  # PatternLockSignal::MAX_BINS: the longest mask, the signal's or the fold's
PLR_LATE_MIN = (
    4  # cycle records in the groove's last LATE_S seconds (a beat is 0.5 s at its 120 BPM)
)
# A record rides one stream line, so a line the firmware drops loses it: the gap is counted, and
# fails only beyond this share of the records' span (dropped lines alone are serial_dropped's warn).
PLR_LOST_MAX = 0.05


def _hex_mask(h: Any, n: Any) -> list[int] | None:
    """A record's mask: ceil(n / 8) bytes of hex (byte i's bit k is bin 8 i + k), as bins; None if
    malformed (the wrong length, a bin past n, not hex)."""
    if not isinstance(h, str) or not isinstance(n, int) or isinstance(n, bool):
        return None
    if not 0 <= n <= PL_MAX_BINS or len(h) != 2 * ((n + 7) // 8):
        return None
    try:
        raw = bytes.fromhex(h)
    except ValueError:
        return None
    bins = [j for j in range(8 * len(raw)) if (raw[j >> 3] >> (j & 7)) & 1]
    return bins if all(j < n for j in bins) else None


# PatternLockSignal::Variant (pattern_lock.VARIANTS; a test keeps the two equal without an import cycle)
_PL_VARIANTS = frozenset(range(8))


def _plr_ok(v: Any) -> bool:
    """One cycle record: 11 fields, integers where integers go, a variant of the firmware's
    (_PL_VARIANTS: 0-7), locks 0/1, a period
    above 0, the signal's 1-264 bins and the fold's 0-264, each mask well formed (_hex_mask)."""
    if not isinstance(v, list) or len(v) != 11:
        return False
    cyc, var, frame, bq, pq, lock, n, mask, fn, fold, flock = v
    ints = (cyc, var, frame, bq, pq, lock, n, fn, flock)
    if not all(isinstance(x, int) and not isinstance(x, bool) for x in ints):
        return False
    return (
        cyc >= 1
        and var in _PL_VARIANTS
        and 0 <= frame <= 4294967295
        and pq > 0
        and lock in (0, 1)
        and flock in (0, 1)
        and n >= 1
        and _hex_mask(mask, n) is not None
        and _hex_mask(fold, fn) is not None
    )


def _pl_records(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    """The cycle records (plr) on firmware that streams them: every one well formed; in order (each
    record's cycle and frame past the previous one's); lost records (cycle gaps: their lines dropped)
    at most PLR_LOST_MAX of the span; none from after its line's frame (sf, + 2 for the other core's
    report between the two reads on the ESP32-S3); in the groove's last LATE_S seconds at least
    PLR_LATE_MIN records, the fold predicting on at least half of them."""
    recs = [(r.get("sf"), r["plr"]) for r in ctx["rows"] if r.get("plr") is not None]
    bad = [v for _, v in recs if not _plr_ok(v)]
    good = [(sf, v) for sf, v in recs if _plr_ok(v)]
    pairs = [(a, b) for (_, a), (_, b) in itertools.pairwise(good)]
    disorder = sum(1 for a, b in pairs if b[0] <= a[0] or b[2] <= a[2])
    lost = sum(b[0] - a[0] - 1 for a, b in pairs if b[0] > a[0] + 1 and b[2] > a[2])
    span = good[-1][1][0] - good[0][1][0] + 1 if good else 0
    ahead = sum(1 for sf, v in good if isinstance(sf, int) and v[2] > sf + 2)
    late = [v for v in _groove_late_all(ctx, "plr") if v is not None and _plr_ok(v)]
    fold_on = sum(1 for v in late if _hex_mask(v[9], v[8]))
    ok = (
        not bad
        and not disorder
        and lost <= PLR_LOST_MAX * span
        and not ahead
        and len(late) >= PLR_LATE_MIN
        and 2 * fold_on >= len(late)
    )
    ev = (
        f"{len(recs)} cycle records, {len(bad)} malformed, {disorder} out of order, {lost} lost of "
        f"{span}, {ahead} "
        f"ahead of their line; {len(late)} in the groove's last {LATE_S:g} s, the fold predicting "
        f"on {fold_on}"
    )
    return ok, ev, {"records": len(recs), "malformed": bad[:4], "disorder": disorder, "lost": lost,
                    "ahead": ahead,
                    "late": len(late), "fold_on": fold_on}  # fmt: skip


# PatternLockSignal::Shadow: its six experts (K_snare's, K_soft's and K_mem's predictions, then the
# memories F, S3 and C alone), the report's LATE frames, the events kept, and the variants whose
# prediction is an expert (the record's own must be it; K_gate and K_q by their gate bits).
PLS_EXPERTS = 6
PLS_FIELDS = 6 + 2 * PLS_EXPERTS + 4
PLS_LATE = 5
PLS_EVENTS = 32
_PLS_OWN = {3: 0, 4: 1, 6: 2}  # K_snare, K_soft, K_mem
_PLS_GATED = {5: 1, 7: 2}  # K_gate, K_q: their gate bit (set: K_soft's)


def _pls_ok(v: Any, rec: Any) -> bool:
    """One shadow beside its record (a well-formed plr): PLS_FIELDS fields, integers where integers
    go, the record's cycle, frame, backQ and pQ, the predictions' 1-264 bins and the memories'
    0-264 (_hex_mask), the events' window ending PLS_LATE frames before the report, its events as
    triples (kind 1-3, vp -1-255), and the record's own bins its variant's expert's."""
    if not isinstance(v, list) or len(v) != PLS_FIELDS:
        return False

    def is_int(x: Any) -> bool:
        return isinstance(x, int) and not isinstance(x, bool)

    ints = [*v[:6], *v[6 : 6 + 2 * PLS_EXPERTS : 2], *v[-4:-1]]
    if not all(is_int(x) for x in ints):
        return False
    cyc, frame, bq, pq, bias, gate = v[:6]
    lens = v[6 : 6 + 2 * PLS_EXPERTS : 2]
    masks = v[7 : 7 + 2 * PLS_EXPERTS : 2]
    _, to, dropped, events = v[-4:]
    if [cyc, frame, bq, pq] != [rec[0], rec[2], rec[3], rec[4]]:
        return False
    if not (0 <= bias <= 16 and 0 <= gate <= 3 and to == frame - PLS_LATE and dropped >= 0):
        return False
    if any(
        n < (1 if e < 3 else 0) or _hex_mask(m, n) is None
        for e, (n, m) in enumerate(zip(lens, masks, strict=True))
    ):
        return False
    if not isinstance(events, list) or len(events) % 3 or len(events) > 3 * PLS_EVENTS:
        return False
    if not all(is_int(x) for x in events):
        return False
    if any(
        not 1 <= k <= 3 or not -1 <= p <= 255
        for k, p in zip(events[1::3], events[2::3], strict=True)
    ):
        return False
    var = rec[1]
    own = _PLS_OWN.get(var)
    if var in _PLS_GATED:
        own = 1 if gate & _PLS_GATED[var] else 0
    return own is None or (
        lens[own] == rec[6] and _hex_mask(masks[own], lens[own]) == _hex_mask(rec[7], rec[6])
    )


def _pl_shadows(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    """The shadow records (pls) on a capture that carries them: each on a line with a well-formed
    record and well formed beside it (_pls_ok); once the first has come, one beside every record
    after it (the shadow follows its record from the report after plshadow was set)."""
    rows = ctx["rows"]
    alone = sum(1 for r in rows if r.get("pls") is not None and r.get("plr") is None)
    pairs = [
        (r["plr"], r.get("pls")) for r in rows if r.get("plr") is not None and _plr_ok(r["plr"])
    ]
    first = next((i for i, (_, s) in enumerate(pairs) if s is not None), len(pairs))
    shadowed = [(rec, sh) for rec, sh in pairs[first:] if sh is not None]
    missing = len(pairs) - first - len(shadowed)
    bad = [sh for rec, sh in shadowed if not _pls_ok(sh, rec)]
    events = sum(len(sh[-1]) // 3 for rec, sh in shadowed if _pls_ok(sh, rec))
    ok = bool(shadowed) and not alone and not missing and not bad
    ev = (
        f"{len(shadowed)} shadow records from cycle record {first + 1} on, {len(bad)} malformed, "
        f"{missing} records without one, {alone} without their record; {events} events"
    )
    return ok, ev, {"shadows": len(shadowed), "first": first, "malformed": bad[:2], "missing": missing,
                    "alone": alone, "events": events}  # fmt: skip


RS_PRESENT = 0.95  # share of the capture's lines carrying every key (null or a value)
RS_MEASURED = 0.5  # share of the groove's late lines with a value, per key


def _rhythm_signals(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    """RhythmSignals on the chip (its plan's L6): every streamed line carries the eight fields (plus the
    kick evidence's, KE_KEYS, and the pattern lock signal's, PL_KEYS, on firmware that streams them);
    every value is in its range; in the groove's last seconds each is measured (not null) on most
    lines, and the lock period is within PERIOD_TOL of x1/2, 1, 2 or 4 beats of the groove's tempo."""
    rows = ctx["rows"]
    if not rows:
        return False, "no stream lines", {}
    # an optional group (the kick evidence's KE_KEYS) joins the check when the firmware streams any of its
    # fields
    keys: tuple[str, ...] = RS_KEYS
    for group in OPTIONAL_RS_GROUPS:
        if any(k in r for r in rows for k in group):
            keys = keys + group
    full = sum(1 for r in rows if all(k in r for k in keys))
    present = full / len(rows)
    bad = []
    for r in rows:
        for k in keys:
            v = r.get(k)
            if v is None:
                continue
            if k == "plc":
                if not _pl_history_ok(v):
                    bad.append((k, v))
                continue
            lo, hi = RS_RANGES[k]
            if not (isinstance(v, int | float) and math.isfinite(v) and lo <= v <= hi):
                bad.append((k, v))
    late = {k: _groove_late_all(ctx, k) for k in keys}
    shares = {
        k: sum(1 for v in vs if v is not None) / len(vs) if vs else 0.0 for k, vs in late.items()
    }
    # Judged unrounded (499 of 1000 lines is under the half, though it shows as 0.50).
    unmeasured = [k for k, m in shares.items() if m < RS_MEASURED and k not in RS_MAY_BE_ABSENT]
    measured = {k: round(m, 2) for k, m in shares.items()}
    lp = _median([float(v) for v in late["lp"] if v is not None])
    beat_f = 60 * FRAME_HZ / stimulus.BPM
    lp_ok = lp is not None and any(
        abs(lp / (beat_f * m) - 1.0) <= PERIOD_TOL for m in (0.5, 1.0, 2.0, 4.0)
    )
    ok = present >= RS_PRESENT and not bad and not unmeasured and lp_ok
    ev = (
        f"all {len(keys)} fields on {present:.0%} of lines; {len(bad)} out of range"
        + (f" (first {bad[0][0]}={bad[0][1]})" if bad else "")
        + f"; measured in the groove: {', '.join(f'{k} {measured[k]:.0%}' for k in keys)}"
        + f"; lock {_rnd(lp, 2)} frames (beat {beat_f:.2f})"
    )
    details: dict[str, Any] = {
        "present": round(present, 3),
        "out_of_range": bad[:8],
        "measured": measured,
        "lp": lp,
    }
    # the cycle record joins the check on firmware that streams it, its shadow while it is on
    if any(r.get("plr") is not None for r in rows):
        rok, rev, rdet = _pl_records(ctx)
        ok = ok and rok
        ev += f"; {rev}"
        details["records"] = rdet
    if any(r.get("pls") is not None for r in rows):
        sok, sev, sdet = _pl_shadows(ctx)
        ok = ok and sok
        ev += f"; {sev}"
        details["shadows"] = sdet
    return ok, ev, details


def _groove_late_all(ctx: dict[str, Any], key: str) -> list[Any]:
    """``key`` on every line of the groove's last LATE_S seconds, None where null or absent."""
    g = _sec("groove")
    a = ctx["t0"] + (g.end - LATE_S) * 1000 + ctx["lag"]
    rows = ctx["rows"]
    lo = bisect.bisect_left(rows, a, key=lambda r: r["t"])
    hi = bisect.bisect_left(rows, a + LATE_S * 1000, lo=lo, key=lambda r: r["t"])
    return [r.get(key) for r in rows[lo:hi]]


# The render check's reference ("between hits"): the frames just before the next hit, the
# RENDER_QUIET_MS before it (ms, from the next hit's time plus the rig's lag). It was half a period
# after each hit, which at the stimulus's 120 BPM (250 ms) falls inside Fire's own burst: each hit
# bursts twice, at the onset and at the locked beat tick (Fire.cpp, b208: median 37 ms after the
# detection on the box's nRF52840 since blinky-firmware#225, p99 104 ms), and the sparks of the
# second burst rise and fade over ~300 ms (burst life 0.6 x 0.8 s, vigor-scaled; grid cooling
# 0.88 a frame). The frame activity the box streamed (every stored run, 2026-12-02..05) rises
# from 100 ms after the hit to a plateau through 260 ms and falls to its floor only by ~400 ms.
# So the half-beat window measured the burst's own tail, and when 4g moved the beat tick ~14 ms
# later the nRF52840's ratio fell from 1.35 to 1.15 against the 1.1 bar (failing ~1 run in 4).
# The window here starts at period - 100 ms (400 ms at 120 BPM, after the tail) and ends where the
# next hit's own window starts (ON_WINDOW_MS[0]), so it holds no onset burst; a beat tick fell
# in it in 1% of hit gaps (an early tick while the tracker locks).
RENDER_QUIET_MS = (-100.0, -20.0)


def render_quiet_window(period_ms: float) -> tuple[float, float]:
    """The render reference window, in ms after a hit (plus lag), for hits ``period_ms`` apart:
    after this hit's own window and its burst, ending where the next hit's window starts."""
    a, b = period_ms + RENDER_QUIET_MS[0], period_ms + RENDER_QUIET_MS[1]
    if a < ON_WINDOW_MS[1] or b > period_ms + ON_WINDOW_MS[0]:
        raise ValueError(f"hits {period_ms:g} ms apart leave no quiet window before the next")
    return a, b


def _render(ctx: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    """The rendered frame changes more at a hit than just before the next one (kick and snare
    pooled): the generator draws the audio."""
    ons, offs = [], []
    rows = ctx["rows"]
    for kind in ("kick", "snare"):
        sec = _sec(kind)
        a, b = render_quiet_window((sec.period or stimulus.BEAT_S) * 1000)
        hits = [h + ctx["lag"] for h in _hits_ms(ctx["t0"], sec)]
        at = [x for c in hits for x in _vals(rows, "act", c + ON_WINDOW_MS[0], c + ON_WINDOW_MS[1])]
        quiet = [x for c in hits for x in _vals(rows, "act", c + a, c + b)]
        if at and quiet:
            ons.append(statistics.fmean(at))
            offs.append(statistics.fmean(quiet))
    if not ons:
        return False, "no frame metrics in the stream", {}
    on, off = statistics.fmean(ons), statistics.fmean(offs)
    return (
        on >= RENDER_RATIO * off and on > off,
        f"frame activity {on:.3f} at hits vs {off:.3f} just before the next",
        {"on": round(on, 4), "off": round(off, 4)},
    )


# The response thresholds: loose, "is it alive and wired", not accuracy. Measured on the box
# 2026-11-25 (b211-dev, the stimulus at the box speaker's level), at hits vs between hits:
# detections kick 94% vs 56%, snare 100% vs 12% (a second run: kick 100% vs 94%, the kick's
# tail, so the contrast is pooled over kick and snare); level 0.68 vs 0.02 and 0.43 vs 0.01; energy
# 0.58 vs 0.30, 0.49 vs 0.30; pulse 0.47 vs 0.31, 0.54 vs 0.15; activation 0.15 vs 0.09, 0.16
# vs 0.05; flux 0.71 vs 0.02, 0.17 vs 0.002; HFC (snare, hat) 125 vs 0.09, 2.6 vs 0.04;
# centroid at kicks 5, snares 31, hats 45; rolloff kicks 1.3, hats 37; tempo 119.9; period 31
# frames; strength 0.89, periodicity 0.89; phase concentration 1.0; frame activity 0.072 vs
# 0.056 (kick), 0.061 vs 0.038 (snare). The firmware detects ~3.5/s in the room's silence, so
# no rule counts detections in silence: every rule compares hits with between-hits instead.
ONSET_MIN_HIT = 0.6
ONSET_MARGIN = 0.2
TEMPO_TOL = 0.06
PERIOD_TOL = 0.08
FRAME_HZ = 62.5  # the spectral frame rate the ACF period counts (16 kHz / 256)
MIN_RHYTHM = 0.5
MIN_PHASE_CONC = 0.6
WRAP_TOL = 0.25
BAND_RATIO = 2.0
RENDER_RATIO = 1.1

# One yes/no per feature the firmware streams (blinky-firmware SerialConsole::streamTick, the
# debug + fast stream, and the TRANSIENT detection events). It has no per-drum detector: the
# kick, snare and hat bands show in the spectral shape (centroid, rolloff, HFC, flux).
FEATURES: tuple[Feature, ...] = (
    Feature(
        "onsets",
        "TRANSIENT",
        f"a detection at >= {ONSET_MIN_HIT:.0%} of kick and of snare hits, {ONSET_MARGIN:.0%} more than between hits (pooled)",
        _onsets,
    ),
    Feature(
        "activation",
        "m.nn",
        "onset activation higher at kick and snare hits than between (x1.3)",
        _diff_rule("nn", ("kick", "snare"), min_ratio=1.3),
    ),
    Feature(
        "pulse",
        "m.p",
        # from when the chip sent each hit: the pulse can't rise before the vote has confirmed it
        "pulse 0.1 higher at kick and snare hits (from when each was sent) than between",
        _diff_rule("p", ("kick", "snare"), min_diff=0.1, when_sent=True),
    ),
    Feature(
        "level",
        "a.l",
        "level 0.1 higher at kick and snare hits than between",
        _diff_rule("l", ("kick", "snare"), min_diff=0.1),
    ),
    Feature(
        "energy",
        "m.e",
        "energy 0.05 higher at kick and snare hits than between",
        _diff_rule("e", ("kick", "snare"), min_diff=0.05),
    ),
    Feature(
        "flux",
        "m.rflux",
        "spectral flux x3 at kick and snare hits",
        _diff_rule("rflux", ("kick", "snare"), min_ratio=3.0),
    ),
    Feature(
        "hfc",
        "m.hfc",
        "high-frequency content x3 at snare and hat hits",
        _diff_rule("hfc", ("snare", "hat"), min_ratio=3.0),
    ),
    Feature(
        "centroid", "m.cent", f"centroid at snares and hats >= {BAND_RATIO:g}x at kicks", _bands
    ),
    Feature("rolloff", "m.roll", f"rolloff at hats >= {BAND_RATIO:g}x at kicks (+1)", _rolloff),
    Feature(
        "tempo", "m.bpm", f"groove tempo within {TEMPO_TOL:.0%} of 120 BPM (or 60, 240)", _tempo
    ),
    Feature(
        "period", "m.per", f"ACF period within {PERIOD_TOL:.0%} of 120 BPM (or 60, 240)", _period
    ),
    Feature(
        "rhythm",
        "m.str, m.a",
        f"rhythm strength >= {MIN_RHYTHM} and active in the groove",
        _strength,
    ),
    Feature("periodicity", "m.conf", f"periodicity >= {MIN_RHYTHM} in the groove", _periodicity),
    Feature(
        "phase",
        "m.ph",
        f"PLP phase concentrated at the kicks (>= {MIN_PHASE_CONC}), one wrap per beat",
        _plp_phase,
    ),
    Feature("beats", "m.q", "beat events at the reported tempo's rate", _beats),
    Feature(
        "plp pulse", "m.pp", "PLP pulse 0.05 higher at the groove's kicks than between", _plp_pulse
    ),
    Feature("density", "m.od", "onset density within 0.5-2x the groove's detection rate", _density),
    Feature(
        "render",
        "v.act",
        f"frame activity x{RENDER_RATIO} at kick and snare hits vs just before the next "
        "(the LEDs follow)",
        _render,
    ),
    Feature(
        "rhythm signals",
        "m.lp, lsup, agr, agl, rp, rn, fpk, tq (and kcf, kpd; plk, plc, pln, plm; sf and the plr "
        "cycle records, when streamed)",
        f"every line carries them (>= {RS_PRESENT:.0%}), each value in range, each measured on "
        f">= {RS_MEASURED:.0%} of the groove's late lines, the lock a multiple of its beat",
        _rhythm_signals,
    ),
)


def judge_response(
    device_id: str, cap: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    got = cap["devices"][device_id]
    t0 = float(cap["start_ms"])
    rows = sorted(got["rows"], key=lambda r: float(r["t"]))
    lag, source, matched, hits = find_lag(got["onsets"], rows, t0)
    ctx = {
        "rows": rows,
        "onsets": got["onsets"],
        "held": got.get("held") or [],
        "t0": t0,
        "lag": lag,
    }
    out = []
    for f in FEATURES:
        try:
            ok, ev, data = f.judge(ctx)
        except (ValueError, ZeroDivisionError, TypeError, KeyError) as e:
            ok, ev, data = False, f"couldn't judge: {e}", {}
        out.append(
            check(
                "response", f.name, device_id, YES if ok else NO, f"{f.field}: {f.rule}", ev, **data
            )
        )
    meta = {
        "lag_ms": lag,
        "lag_source": source,
        "lag_matched": f"{matched}/{hits}",
        "rows": len(got["rows"]),
        "detections": len(got["onsets"]),
    }
    return out, meta


def _capture_path() -> Path:
    from dbos import DBOS

    d = (
        data_dir()
        / "hardware-checks"
        / re.sub(r"[^A-Za-z0-9_.-]", "_", str(DBOS.workflow_id or "run"))
    )
    d.mkdir(parents=True, exist_ok=True)
    return d / "response.json"


# json info rsStageUs's index of the pattern lock's cycle work (AudioTracker::RS_STAGE_PATTERN_LOCK)
RS_STAGE_PATTERN_LOCK = 7


async def _shadow(device: Any, on: bool) -> bool:
    """``set plshadow`` on firmware that has the pattern lock's shadow record (json info plShadow):
    whether the chip has it. The response phase runs with it on, so its stream carries every
    expert of the lock (pls, checked by _pl_shadows) and the strict rules' window after it covers
    the extra work."""
    info = await _info(device)
    if "plShadow" not in info:
        return False
    await _reply(device, f"set plshadow {1 if on else 0}")
    return True


def _pl_stage(info: dict[str, Any]) -> dict[str, Any]:
    """The pattern lock stage's cost from json info (us: the mean per frame, the longest frame, the
    code's own; the last closed 5 s window), and the shadow's state."""

    def at(key: str) -> Any:
        v = info.get(key)
        return (
            v[RS_STAGE_PATTERN_LOCK]
            if isinstance(v, list) and len(v) > RS_STAGE_PATTERN_LOCK
            else None
        )

    return {
        "plShadow": info.get("plShadow"),
        "plsBytes": info.get("plsBytes"),
        "us": at("rsStageUs"),
        "max_us": at("rsStageMaxUs"),
        "clean_us": at("rsStageCleanUs"),
    }


async def _response(device_ids: list[str]) -> dict[str, Any]:
    t0 = time.monotonic()
    devices = await _chips(device_ids)
    wav = await asyncio.to_thread(stimulus.ensure, "response", data_dir() / "stimuli")
    shadow = dict(
        zip([d.id for d in devices], await _each(devices, lambda d: _shadow(d, True)), strict=True)
    )
    try:
        cap = await capture(devices, str(wav), stimulus.RESPONSE_S)
        # with the shadow still on: the pattern lock stage's cost and a strict-rules window
        after = dict(zip([d.id for d in devices], await _each(devices, _info), strict=True))
        t_after = time.time()
    finally:
        await _each([d for d in devices if shadow.get(d.id)], lambda d: _shadow(d, False))
    loop = {
        i: [strict_rules.window(v, t_after, "response, plshadow on")]
        for i, v in after.items()
        if shadow[i]
    }
    if not cap.get("played"):
        return {
            "checks": [],
            "rig_error": f"speaker: {cap.get('play_error') or 'playback failed'}",
            "seconds": round(time.monotonic() - t0, 1),
        }
    path = _capture_path()
    path.write_text(json.dumps(cap))
    out: list[dict[str, Any]] = []
    meta: dict[str, Any] = {}
    for d in devices:
        checks, meta[d.id] = judge_response(d.id, cap)
        meta[d.id]["pattern_lock_stage"] = _pl_stage(after[d.id])
        out += checks
    return {
        "checks": out,
        "rig_error": None,
        "meta": meta,
        "capture": str(path),
        "seconds": round(time.monotonic() - t0, 1),
        "loop": loop,
    }


# -- 5. interfaces -----------------------------------------------------------------------------


def _settings_value(reply: str, name: str) -> float | None:
    m = re.search(rf"^{re.escape(name)}\s*=\s*(-?[0-9.]+)", reply, re.M)
    return float(m.group(1)) if m else None


async def _interfaces(
    device_ids: list[str], board_of: dict[str, str | None], start: dict[str, Any]
) -> dict[str, Any]:
    """Every chip's serial, stream, settings and BLE stack at once; the host BLE scans one at a
    time (one adapter); then each chip's no-reboot and alerts."""
    t0 = time.monotonic()
    adapter = host_bluetooth()
    devices = await _chips(device_ids)
    # Each chip's alerts since the run's flash (or its start, a dev run).
    alerts = {d.id: alerts_since([d.id], float(start["alert_t"])).get(d.id, []) for d in devices}

    async def first(d: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        board = BOARDS.get(board_of.get(d.id) or "")
        # The window the response phase's stream just loaded (blinky-firmware#23).
        info = await _info(d)
        ws = [strict_rules.window(info, time.time(), "after the response stream")]
        out = [await _serial(d), await _stream(d), await _settings(d)]
        if board is not None and board.ble_stack:
            out.append(await _ble_stack(d, board))
        return out, ws

    async def last(d: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        info = await _info(d)
        ms = int(info.get("millis", 0))
        want = start["ms"].get(d.id, 0) + (time.time() - start["t"]) * 1000 - REBOOT_SLACK_MS
        lines = alerts[d.id]
        out = [
            check(
                "interfaces",
                "no reboot",
                d.id,
                YES if ms >= want else NO,
                "no reset across the checks",
                f"uptime {ms // 1000} s",
            ),
            check(
                "interfaces",
                "alerts",
                d.id,
                NO if lines else YES,
                "no firmware [ASSERT]/[FALLBACK] line since the flash",
                f"{len(lines)}: {lines[0][:100]}" if lines else "none",
                lines=lines[:20],
            ),
        ]
        return out, strict_rules.window(info, time.time(), "interfaces")

    firsts = await _each(devices, first)
    scans = [await _ble_scan(d, adapter) for d in devices]
    lasts = await _each(devices, last)
    out: list[dict[str, Any]] = []
    loop: dict[str, list[dict[str, Any]]] = {}
    for d, (a, ws), scan, (b, w) in zip(devices, firsts, scans, lasts, strict=True):
        out += [*a, scan, *b]
        loop[d.id] = [*ws, w]
    return {"checks": out, "seconds": round(time.monotonic() - t0, 1), "loop": loop}


async def _serial(d: Any) -> dict[str, Any]:
    rtts, version = [], None
    try:
        for _ in range(5):
            _, sent, times = await d.protocol.send_command_timed("json info")
            if times:
                rtts.append((times[-1] - sent) * 1000)
            version = version or True
    except Exception as e:
        return check(
            "interfaces",
            "serial",
            d.id,
            NO,
            "json info round trips over USB serial",
            f"failed: {e}",
        )
    med = _median(rtts)
    ok = bool(rtts) and med is not None and med < 2000
    return check(
        "interfaces",
        "serial",
        d.id,
        YES if ok else NO,
        "5 json info round trips, each answered",
        f"median {med:.0f} ms over {len(rtts)}" if med else "no reply lines",
        rtt_ms=_rnd(med, 1),
    )


async def _stream(d: Any) -> dict[str, Any]:
    rule = "`stream on` sends lines within 2 s; `stream off` stops them within 1 s"
    q = d.subscribe_stream()
    try:
        while not q.empty():
            q.get_nowait()
        await d.protocol.start_stream("on")
        n_on = 0
        end = time.monotonic() + 2.0
        while time.monotonic() < end:
            try:
                msg = await asyncio.wait_for(q.get(), max(0.01, end - time.monotonic()))
            except TimeoutError:
                break
            if msg and msg.get("type") == "audio":
                n_on += 1
        await d.protocol.stop_stream()
        await asyncio.sleep(1.0)
        while not q.empty():
            q.get_nowait()
        await asyncio.sleep(1.0)
        n_after = sum(
            1 for _ in range(q.qsize()) if (m := q.get_nowait()) and m.get("type") == "audio"
        )
    except Exception as e:
        with contextlib.suppress(Exception):
            await d.protocol.stop_stream()
        return check("interfaces", "stream", d.id, NO, rule, f"failed: {e}")
    finally:
        d.unsubscribe_stream(q)
    ok = n_on > 0 and n_after == 0
    return check(
        "interfaces",
        "stream",
        d.id,
        YES if ok else NO,
        rule,
        f"{n_on} lines in 2 s on; {n_after} in the second after off",
    )


async def _settings(d: Any) -> dict[str, Any]:
    """get -> set -> get -> set back -> get, of one runtime setting; never saved."""
    rule = f"`set {SETTINGS_PROBE}` reads back, and back again (runtime only, no `save`)"
    try:
        v0 = _settings_value(await _reply(d, f"get {SETTINGS_PROBE}"), SETTINGS_PROBE)
        if v0 is None:
            return check(
                "interfaces", "settings", d.id, NO, rule, f"`get {SETTINGS_PROBE}` unreadable"
            )
        v1 = round((v0 + 0.25) % 1.0, 3)
        await _reply(d, f"set {SETTINGS_PROBE} {v1}")
        got1 = _settings_value(await _reply(d, f"get {SETTINGS_PROBE}"), SETTINGS_PROBE)
        await _reply(d, f"set {SETTINGS_PROBE} {v0}")
        got0 = _settings_value(await _reply(d, f"get {SETTINGS_PROBE}"), SETTINGS_PROBE)
    except Exception as e:
        return check("interfaces", "settings", d.id, NO, rule, f"failed: {e}")
    ok = got1 is not None and got0 is not None and abs(got1 - v1) < 1e-3 and abs(got0 - v0) < 1e-3
    return check(
        "interfaces",
        "settings",
        d.id,
        YES if ok else NO,
        rule,
        f"{v0} -> {got1} (set {v1}) -> {got0}",
    )


async def _ble_stack(d: Any, board: Board) -> dict[str, Any]:
    rule = "the chip's `ble` report: " + ", ".join(name for name, _ in board.ble_report)
    try:
        r = await _reply(d, "ble")
    except Exception as e:
        return check("interfaces", "ble stack", d.id, NO, rule, f"failed: {e}")
    seen = {name: re.search(pattern, r) is not None for name, pattern in board.ble_report}
    return check(
        "interfaces",
        "ble stack",
        d.id,
        YES if all(seen.values()) else NO,
        rule,
        ", ".join(f"{name} {'yes' if ok else 'no'}" for name, ok in seen.items()),
    )


def host_bluetooth() -> str | None:
    """The box's Bluetooth adapter (hci0, ...), or None. setup.sh turns Bluetooth off on the box
    (dtoverlay=disable-bt), so normally None."""
    base = Path("/sys/class/bluetooth")
    try:
        names = sorted(p.name for p in base.iterdir() if re.fullmatch(r"hci\d+", p.name))
    except OSError:
        return None
    return names[0] if names else None


async def _ble_scan(d: Any, adapter: str | None) -> dict[str, Any]:
    """A scan only: the server runs --no-ble, so nothing connects or pairs."""
    rule = "a host BLE scan sees the chip advertise (scan only, never a connection)"
    if adapter is None:
        return check(
            "interfaces",
            "ble scan",
            d.id,
            NA,
            rule,
            "the box has no Bluetooth adapter (setup.sh: dtoverlay=disable-bt)",
        )
    addr = str(getattr(d, "ble_address", "") or "").upper()
    if not addr:
        return check("interfaces", "ble scan", d.id, NO, rule, "the chip reports no BLE address")
    try:
        proc = await asyncio.create_subprocess_exec(
            "bluetoothctl",
            "--timeout",
            "10",
            "scan",
            "on",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), 20)
    except (OSError, TimeoutError) as e:
        return check(
            "interfaces", "ble scan", d.id, NA, rule, f"no usable adapter ({adapter}): {e}"
        )
    seen = addr in out.decode(errors="replace").upper()
    # The evidence goes in public PR comments: the chip's BLE address is private, never named.
    return check(
        "interfaces",
        "ble scan",
        d.id,
        YES if seen else NO,
        rule,
        f"its BLE address {'seen' if seen else 'not seen'} in 10 s on {adapter}",
    )


class ChipGone(RuntimeError):
    """A chip the checks run on isn't connected any more (a crash, a reset): the firmware's."""


async def _chips(device_ids: list[str]) -> list[Any]:
    """Every chip of the run, connected; any missing raises ChipGone (never dropped
    silently: a chip that crashed would get no checks and the phase pass on the others)."""
    devices = await _connected(device_ids)  # RuntimeError when none is
    missing = sorted(set(device_ids) - {d.id for d in devices})
    if missing:
        gone = ChipGone(f"not connected: {', '.join(m[:12] for m in missing)}")
        raise _blame(gone, dict.fromkeys(missing, _evidence(gone)))
    return devices


# What a chip that stops answering raises mid-phase: a timeout, a dropped port, an empty or
# garbled reply, or gone from the fleet. Judged the firmware's (a crash is the likely cause),
# never a rig error: the runners would retry a crashing build for good, never red.
DEVICE_ERRORS = (OSError, TimeoutError, ConnectionError, RuntimeError, ValueError)


async def _guard(phase: str, device_ids: list[str], body: Any) -> dict[str, Any]:
    """Run a phase's body: a rig fault becomes ``rig_error``; a chip that stops answering
    becomes a "chip answers" no for that chip, with what it raised (``_blame``), and n/a for
    the others (the phase stopped before judging them). An error that names no chip (raised
    outside any one chip's commands) is a no for every chip of the run, saying so."""
    t0 = time.monotonic()
    try:
        res: dict[str, Any] = await body
    except RigError as e:
        return {"checks": [], "rig_error": str(e), "seconds": round(time.monotonic() - t0, 1)}
    except DEVICE_ERRORS as e:
        rule = "every chip answers throughout the phase"
        named: dict[str, str] = getattr(e, CHIPS_ATTR, None) or {}
        blamed = {i: ev for i, ev in named.items() if i in device_ids}
        if blamed:
            log.warning(
                "hardware checks: %s: %s stopped answering: %r",
                phase,
                ", ".join(i[:12] for i in blamed),
                e,
            )
            who = ", ".join(blamed)
            checks = [
                check(phase, "chip answers", i, NO, rule, blamed[i])
                if i in blamed
                else check(
                    phase, "chip answers", i, NA, rule, f"not judged: the phase stopped at {who}"
                )
                for i in device_ids
            ]
        else:
            log.warning(
                "hardware checks: %s: a chip stopped answering (which: unknown): %r", phase, e
            )
            ev = f"{_evidence(e)} (raised outside one chip's commands: not attributed)"
            checks = [check(phase, "chip answers", i, NO, rule, ev) for i in device_ids]
        return {"checks": checks, "rig_error": None, "seconds": round(time.monotonic() - t0, 1)}
    res["seconds"] = round(time.monotonic() - t0, 1)
    return res


@durable.step
async def upload_checks(
    device_ids: list[str], expected: str | None, board_of: dict[str, str | None]
) -> dict[str, Any]:
    return await _guard("upload", device_ids, _upload_checks(device_ids, expected, board_of))


@durable.step
async def lights(
    device_ids: list[str], board_of: dict[str, str | None], regions: str | None, brightness: int
) -> dict[str, Any]:
    return await _guard("lights", device_ids, _lights(device_ids, board_of, regions, brightness))


@durable.step
async def audio(device_ids: list[str]) -> dict[str, Any]:
    return await _guard("audio", device_ids, _audio(device_ids))


@durable.step
async def response(device_ids: list[str]) -> dict[str, Any]:
    return await _guard("response", device_ids, _response(device_ids))


@durable.step
async def interfaces(
    device_ids: list[str], board_of: dict[str, str | None], start: dict[str, Any]
) -> dict[str, Any]:
    return await _guard("interfaces", device_ids, _interfaces(device_ids, board_of, start))


# -- the report --------------------------------------------------------------------------------


@durable.step
async def run_start() -> float:
    """The wall time now (a step: the workflow body never reads the clock)."""
    return time.time()


@durable.step
async def baseline(device_ids: list[str], alert_t: float) -> dict[str, Any]:
    """Each chip's uptime now (the run's no-reboot baseline) and when alerts start counting."""
    return {
        "t": time.time(),
        "ms": await _uptimes(await _connected(device_ids)),
        "alert_t": alert_t,
    }


async def _uptimes(devices: list[Any]) -> dict[str, int]:
    """Each chip's uptime (ms) for the no-reboot baseline. A chip that doesn't answer is left
    out (logged), never raised: the upload phase reads it next and judges it ("json info
    answers"), so a crashing chip is a failed check there, not a rig error here (retried for
    good)."""
    ms: dict[str, int] = {}
    for d in devices:
        try:
            ms[d.id] = int((await _info(d)).get("millis", 0))
        except Exception as e:
            log.warning("hardware checks: %s: no uptime for the baseline: %s", d.id[:12], e)
    return ms


@durable.step
async def strict(device_ids: list[str], windows: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """The strict rules over every loop window the phases read (strict_rules.judge)."""
    return strict_rules.judge(windows, "hardware-checks")


# -- the serial link counters (blinky-firmware#317) --------------------------------------------


def serial_counters(w: dict[str, Any] | None) -> dict[str, Any] | None:
    """One loop window's serial link counters (strict_rules.window; since boot) with its uptime,
    or None: firmware before blinky-firmware#317 reports none of them (n/a, never a failure)."""
    if w is None:
        return None
    got = {k.removeprefix("serial_"): w.get(k) for k in strict_rules.SERIAL_FIELDS}
    if all(v is None for v in got.values()):
        return None
    return {**got, "ms": w.get("ms")}


@durable.step
async def serial_end(device_ids: list[str]) -> dict[str, Any]:
    """Each chip's serial link counters at the run's end, however the phases ended. A chip that
    doesn't answer gets {"error": ...}, never raised: a chip that stopped is the phases' to judge,
    and this is a record, not a check."""
    try:
        connected = {d.id: d for d in await _connected(device_ids)}
    except Exception as e:  # none connected
        return {i: {"error": _evidence(e)} for i in device_ids}
    out: dict[str, Any] = {}
    for i in device_ids:
        d = connected.get(i)
        if d is None:
            out[i] = {"error": "not connected"}
            continue
        try:
            out[i] = serial_counters(strict_rules.window(await _info(d), time.time(), "end"))
        except Exception as e:
            out[i] = {"error": _evidence(e)}
    return out


def serial_record(
    device_ids: list[str], loops: dict[str, list[dict[str, Any]]], end: dict[str, Any]
) -> dict[str, Any]:
    """Per chip, the serial link counters at the audio phase's start (its first json info read,
    None if the run stopped before it) and at the run's end (``serial_end``). None for either:
    the firmware doesn't report them, or nothing was read. Judged by the strict rule
    ``serial_dropped`` over the loop windows: drops while the host read, never the boot log."""
    return {
        i: {
            "audio_start": serial_counters(
                next((w for w in loops.get(i) or [] if w.get("where") == "audio"), None)
            ),
            "end": end.get(i),
        }
        for i in device_ids
    }


LIMIT_OP = {"max": "max", "min": "min", "abs": "within ±"}  # a strict rule's kind of limit


def strict_checks(strict_: dict[str, Any]) -> list[dict[str, Any]]:
    """A block-mode rule that failed, or that measured nothing (the firmware didn't report its
    field), as a failing check (a warn-mode one never is)."""
    unmeasured = [
        check(
            "strict",
            r["rule"],
            r.get("device") or "",
            NO,
            f"strict rule (block): {LIMIT_OP.get(r['worst_is'], r['worst_is'])} "
            f"{r['threshold']:g} {r['unit']}".rstrip(),
            f"not measured: json info reported no {strict_rules.WINDOW_FIELDS[r['rule']]} "
            f"({r.get('samples', 0)} reads)",
        )
        for r in strict_rules.unmeasured(strict_)
    ]
    return unmeasured + [
        check(
            "strict",
            r["rule"],
            r.get("device") or "",
            NO,
            f"strict rule (block): {LIMIT_OP.get(r['worst_is'], r['worst_is'])} "
            f"{r['threshold']:g} {r['unit']}".rstrip(),
            f"worst {r['worst']:g} {r['unit']}".rstrip() + f" ({r.get('where')}, {r.get('at')})",
        )
        for r in strict_rules.failures(strict_)
    ]


@durable.step
async def record_strict(report: dict[str, Any]) -> None:
    """A run that passed on a PR or staging head (a runner's): a line in the strict rules'
    readiness record."""
    strict_rules.record_run(
        report["strict"],
        source="hardware-checks",
        sha=str(report["sha"]),
        version=report.get("version"),
        pr=report.get("pr"),
    )


@durable.step
async def write_report(key: str, report: dict[str, Any]) -> str:
    d = data_dir() / "hardware-checks"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', key)}.json"
    path.write_text(json.dumps(report, indent=2) + "\n")
    return str(path)


def _record_phase(report: dict[str, Any], name: str, res: dict[str, Any]) -> bool:
    """Record a phase; True to go on to the next one."""
    checks = list(res.get("checks") or [])
    report["checks"] += checks
    entry: dict[str, Any] = {"name": name, "seconds": res.get("seconds")}
    if res.get("rig_error"):
        entry["result"] = "rig error"
        report["rig_error"] = f"{name}: {res['rig_error']}"
        report["phases"].append(entry)
        return False
    entry["result"] = phase_result(checks)
    report["phases"].append(entry)
    return bool(entry["result"] == YES)


def verdict(report: dict[str, Any]) -> bool:
    return bool(
        not report.get("rig_error")
        and [p["name"] for p in report["phases"]] == list(report["plan"])
        and all(p["result"] == YES for p in report["phases"])
        and not strict_rules.failures(report.get("strict"))
        and not strict_rules.unmeasured(report.get("strict"))
    )


@durable.workflow("test.hardware-checks")
async def hardware_checks(req: dict[str, Any]) -> dict[str, Any]:
    """req: device_ids, source ({"kind": "dev_build", "build_id", "sha"} | {"kind": "staging",
    "sha"} | {"kind": "gh_dev_build", "sha"}: the commit's dev package built on GitHub, the
    build service's fallback | {"kind": "none"}: the chip as it is, dev mode), optional sha,
    pr, expected_version (kind none), phases (a prefix-ordered subset of PHASES; default all),
    regions (a region map path for every chip, overriding its board's), lights_brightness
    (default the test brightness; 0 proves the lights check fails).

    Every chip is judged, whatever its platform (the box's nRF52840 and ESP32-S3 alike): one
    deploy flashes them one at a time, each with its own platform's image, then every phase
    runs on all of them at once (one stimulus, every chip's stream captured)."""
    device_ids = list(req["device_ids"])
    source = dict(req.get("source") or {"kind": "none"})
    plan = [p for p in PHASES if p in (req.get("phases") or PHASES)]
    brightness = int(req.get("lights_brightness", leds.TEST_BRIGHTNESS))
    report: dict[str, Any] = {
        "kind": "hardware-checks",
        "sha": req.get("sha") or source.get("sha"),
        "pr": req.get("pr"),
        "source": source,
        "devices": device_ids,
        "plan": plan,
        "phases": [],
        "checks": [],
        "rig_error": None,
        "runner": req.get("runner"),
    }
    flash_rule = "flashed and verified through the deploy pipeline"
    loops: dict[str, list[dict[str, Any]]] = {}
    async with reserve(device_ids):
        t_start = await run_start()
        board_of = await boards(device_ids)
        report["boards"] = board_of
        regions = (
            sorted(
                {
                    req.get("regions") or b.regions
                    for i in device_ids
                    if (b := BOARDS.get(board_of.get(i) or "")) and b.regions
                }
            )
            if "lights" in plan
            else []
        )
        jobs.report(0, "preflight: camera, speaker")
        pre = await preflight(regions, bool({"audio", "response"} & set(plan)))
        report["preflight"] = pre
        if pre["error"]:
            report["rig_error"] = f"preflight: {pre['error']}"
            return await _done(report)
        expected = req.get("expected_version")
        flash_t: float | None = None
        if source["kind"] in ("dev_build", "staging", "gh_dev_build"):
            jobs.report(2, "upload: deploying")
            before = await versions_before(device_ids)
            t_dep = await run_start()
            dep = await _deploy(source, device_ids)
            report["deploy_s"] = round(await run_start() - t_dep, 1)
            result, ev = judge_deploy(dep, before)
            report["deploy"] = {
                k: dep.get(k) for k in ("status", "failed_step", "message", "version")
            }
            if result == "rig":
                report["rig_error"] = f"upload: {ev}"
                report["phases"].append(
                    {"name": "upload", "result": "rig error", "seconds": report["deploy_s"]}
                )
                return await _done(report)
            report["checks"] += flash_checks(device_ids, dep, result, ev, flash_rule)
            if result == NO:
                report["phases"].append(
                    {"name": "upload", "result": NO, "seconds": report["deploy_s"]}
                )
                return await _done(report)
            expected = dep["version"]
            flash_t = float(dep["steps"]["store"]["flash_t"])
        else:
            for i in device_ids:
                report["checks"].append(
                    check(
                        "upload",
                        "flash",
                        i,
                        NA,
                        flash_rule,
                        "dev run: the chip as flashed (dev.py flash)",
                    )
                )
        report["version"] = expected
        start = await baseline(device_ids, flash_t if flash_t is not None else t_start)

        async def phase(name: str) -> dict[str, Any]:
            if name == "upload":
                res = await upload_checks(device_ids, expected, board_of)
                # The phase's time includes the flash.
                res["seconds"] = round(res["seconds"] + report.get("deploy_s", 0.0), 1)
                return res
            if name == "lights":
                return await lights(device_ids, board_of, req.get("regions"), brightness)
            if name == "audio":
                return await audio(device_ids)
            if name == "response":
                return await response(device_ids)
            return await interfaces(device_ids, board_of, start)

        async with lit(device_ids, needs_light=False, purpose="the hardware checks"):
            for n, name in enumerate(plan):
                jobs.report(5 + 90 * n // len(plan), f"{name}")
                res = await phase(name)
                for i, ws in (res.get("loop") or {}).items():
                    loops.setdefault(i, []).extend(ws)
                if name == "response":
                    report["response"] = {
                        "meta": res.get("meta") or {},
                        "capture": res.get("capture"),
                    }
                if not _record_phase(report, name, res):
                    break
        report["serial"] = serial_record(device_ids, loops, await serial_end(device_ids))
        if not report["rig_error"] and loops:
            report["strict"] = await strict(device_ids, loops)
            report["checks"] += strict_checks(report["strict"])
    return await _done(report)


def flash_checks(
    device_ids: list[str], dep: dict[str, Any], result: str, ev: str, rule: str
) -> list[dict[str, Any]]:
    """Each chip's flash check. A deploy that failed at its flash step fails the chips whose own
    flash failed, and a chip flashed and verified in it passes (one deploy flashes every chip,
    one at a time). Failed at any other step (the settings, the post-deploy verify), it fails
    every chip, its message saying which: the flash step's results say "ok" for all of them."""
    per: dict[str, Any] = {}
    if dep.get("failed_step") == "flash":
        flash = (dep.get("steps") or {}).get("flash") or {}
        per = (flash.get("detail") or flash).get("per_device") or {}
    out = []
    for i in device_ids:
        mine = per.get(i[:12]) or {}  # flash_devices keys its results by the id's first 12
        if result == NO and mine.get("flash") == "ok":
            out.append(
                check(
                    "upload",
                    "flash",
                    i,
                    YES,
                    rule,
                    f"{mine.get('version')} flashed "
                    f"and verified (the deploy failed on another chip: {ev})",
                )
            )
        elif result == NO and mine.get("message"):
            out.append(check("upload", "flash", i, NO, rule, f"{ev}: {mine['message']}"))
        else:
            out.append(check("upload", "flash", i, result, rule, ev))
    return out


async def _deploy(source: dict[str, Any], device_ids: list[str]) -> dict[str, Any]:
    from ..api.routes_firmware import _store_dev_hex, _store_staging_hex
    from ..firmware.fleet_workflows import flash_devices

    if source["kind"] == "dev_build":
        dep = await deploy_pipeline.run_deploy(
            _fleet(),
            jobs.Progress(),
            release_tag=None,
            device_ids=device_ids,
            download_dir=Path(firmware_dir() / "dev-download"),
            store_firmware=_store_dev_hex,
            flash=flash_devices,
            dev_build=source["build_id"],
        )
        if dep.get("status") == "ok" and dep.get("sha") != source.get("sha"):
            return {
                **dep,
                "status": "error",
                "failed_step": "release",
                "message": f"build {source['build_id']} is of {str(dep.get('sha'))[:12]}, not {str(source.get('sha'))[:12]}",
            }
        return dep
    if source["kind"] == "gh_dev_build":
        # blinky-firmware's dev-build.yml artifact of exactly this sha (the build service's
        # fallback): verified as a build-service package is, test chips only.
        return await deploy_pipeline.run_deploy(
            _fleet(),
            jobs.Progress(),
            release_tag=None,
            device_ids=device_ids,
            download_dir=Path(firmware_dir() / "dev-download"),
            store_firmware=_store_dev_hex,
            flash=flash_devices,
            gh_dev_sha=source["sha"],
        )
    return await deploy_pipeline.run_deploy(
        _fleet(),
        jobs.Progress(),
        release_tag=None,
        device_ids=device_ids,
        download_dir=data_dir() / "staging-download",
        store_firmware=_store_staging_hex,
        flash=flash_devices,
        staging_sha=source["sha"],
    )


async def _done(report: dict[str, Any]) -> dict[str, Any]:
    report["passed"] = verdict(report)
    if report["passed"] and report.get("runner") and report.get("sha") and report.get("strict"):
        await record_strict(report)
    key = f"{report.get('sha') or 'dev'}-{'pass' if report['passed'] else 'rig' if report['rig_error'] else 'fail'}"
    report["path"] = await write_report(key, report)
    jobs.report(
        100, "passed" if report["passed"] else ("rig error" if report["rig_error"] else "FAILED")
    )
    return report
