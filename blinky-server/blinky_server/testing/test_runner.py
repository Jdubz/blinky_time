"""Test orchestration — play audio, record from devices, score results.

Two test types:
1. Validation: play tracks, score onset F1 + PLP metrics against ground truth
2. Parameter sweep: test multiple parameter values across devices in parallel
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from typing import TYPE_CHECKING, Any

from ..device.protocol import json_object_from
from .audio_player import PlaybackResult, play_audio
from .capture import TestData
from .test_session import SessionData, TestSession

if TYPE_CHECKING:
    from ..device.device import Device
    from ..device.manager import FleetManager

log = logging.getLogger(__name__)

INTER_RUN_GAP_S = 5
SETTLE_MS = 12000  # ACF convergence time — skip early readings


CLOCK_SYNC_SAMPLES = 8  # json info round trips per sync; the one with the shortest RTT is kept
# A random pause before each round trip, up to this long. The firmware answers a command when its
# loop next reads the console (every ~16.7 ms on a 60 fps frame clock, ~5 ms on the nRF52840), and
# stamps `millis` then. Back-to-back samples arrive at the same phase of that loop, so all wait
# about as long and the shortest RTT still carries the wait: the device's stamp sits late in the
# round trip and the midpoint offset is biased (the S3's detection latency read ~10 ms early on its
# frame clock, 2026-11-30). Random spacing over more than one loop period decorrelates them, so the
# shortest RTT is one that found the loop ready (Cristian's algorithm: keep the minimum RTT sample).
CLOCK_SYNC_JITTER_S = 0.020
# Loop timing the sync's json info carries (last closed 5 s window): kept with the clock so a run
# records how fast the chip was looping DURING it. Validation streams `debug`+`fast`, which halves
# the loop rate (~130 -> ~60 fps on the box chip), so a reading taken outside the run understates
# the chip-frame term of any timing budget (the box camera's detection-to-light review).
LOOP_FIELDS = (
    "fps",
    "minFrameMs",
    "maxFrameMs",
    "onsetUs",
    "onsetMaxUs",
    "acfUs",
    "acfMaxUs",
    "plpUs",
    "plpMaxUs",
)


async def _sync_clock(device: Device, samples: int = CLOCK_SYNC_SAMPLES) -> dict[str, Any] | None:
    """The firmware-to-host clock offset from the best of ``samples`` round trips: the one with
    the shortest RTT, whose midpoint estimate is tightest (its error is at most RTT/2).
    Returns {offset_ms, rtt_ms, samples, loop}, or None if no sample succeeded (each failure is
    logged by ``_sync_clock_sample``). ``loop`` is the FIRST sample's LOOP_FIELDS that the
    firmware reports (older builds lack the ACF/PLP ones): they describe the chip's last closed
    5 s window, and the first sample's window closed before this sync's own commands paused the
    stream, so it holds none of them. Read after a run of 10 s or more, that window lies wholly
    inside the run (it closed at most 5 s before the sync and spans 5 s)."""
    got = []
    for _ in range(samples):
        await asyncio.sleep(random.uniform(0.0, CLOCK_SYNC_JITTER_S))
        one = await _sync_clock_sample(device)
        if one is not None:
            got.append(one)
    if not got:
        return None
    offset, rtt, _ = min(got, key=lambda o: o[1])
    loop = {k: got[0][2][k] for k in LOOP_FIELDS if k in got[0][2]}
    log.debug(
        "Clock sync %s: offset=%.1fms rtt=%.1fms (best of %d)",
        device.id[:12],
        offset,
        rtt,
        len(got),
    )
    return {"offset_ms": offset, "rtt_ms": rtt, "samples": len(got), "loop": loop}


async def _sync_clock_sample(device: Device) -> tuple[float, float, dict[str, Any]] | None:
    """Measure clock offset between server and firmware: (offset_ms, rtt_ms, info), where
    info is the parsed json info reply.

    Sends `json info` (which includes `millis` field) and measures
    round-trip time. Returns (offset_ms = server_epoch_ms - firmware_millis,
    rtt_ms, info), or None if sync fails.

    The round trip runs from writing the command line to the arrival of the reply line
    that carries `millis` (``send_command_timed``), not to ``send_command``'s return: that
    comes a 100 ms silence gap after the reply, and while streaming also includes pausing the
    stream first, which put the midpoint off by tens of ms (the box camera's first absolute
    run, 2026-11-24: RTT ~115 ms).

    A None return means the test session will record without a clock
    offset, leaving firmware-timestamped events uncorrelated with server
    audio playback timing. Each failure path now logs at WARN with
    [FALLBACK] so the degradation is visible in normal validation logs;
    previous DEBUG-level logging hid systemic issues (e.g. firmware build
    that doesn't include the `millis` field at all) until per-track
    timing analysis surfaced the misalignment downstream.

    Caller stays responsible for deciding policy — typically one device
    failing clock-sync is tolerable, but all devices failing means the
    entire run's timing is unreliable and the caller should halt.
    """
    try:
        resp, sent_at, line_times = await device.protocol.send_command_timed("json info")
    # `TimeoutError` here covers `asyncio.TimeoutError` too: pyproject.toml
    # requires Python >= 3.11, where asyncio.TimeoutError is an alias for
    # builtins.TimeoutError. ruff UP041 enforces this modern idiom — listing
    # both would be redundant. If pyproject.toml ever drops to 3.10, this
    # catch becomes incorrect and asyncio.TimeoutError would slip through
    # to the `except Exception` arm below (still handled, but at ERROR
    # level instead of WARN).
    except (TimeoutError, ConnectionError) as e:
        log.warning("[FALLBACK] clock sync %s: send_command failed: %s", device.id[:12], e)
        return None
    except Exception as e:
        # Unexpected exception type from send_command (protocol-level
        # RuntimeError, AttributeError on a partially-init device, etc).
        # The narrow catch above intentionally only covers the two known-
        # recoverable failure modes; catching everything would conflate
        # "lost connection" (per-device, recoverable) with "server bug"
        # (systemic, should bubble). Log at ERROR with the type so
        # operators investigate, then return None so the caller's
        # all-devices-failed-aggregator can still escalate cleanly. If
        # every device hits this we'll see one ERROR per device + one
        # RuntimeError from _record_and_play — the right blast radius.
        log.error(
            "[FALLBACK] clock sync %s: UNEXPECTED %s from send_command: %s",
            device.id[:12],
            type(e).__name__,
            e,
        )
        return None

    try:
        info, others = json_object_from(resp, "version")
    except ValueError as e:
        log.warning("[FALLBACK] clock sync %s: malformed json info response: %s", device.id[:12], e)
        return None
    if others:
        log.info("clock sync %s: firmware lines inside the reply: %r", device.id[:12], others)

    fw_millis_raw = info.get("millis")
    if fw_millis_raw is None:
        log.warning(
            "[FALLBACK] clock sync %s: firmware response has no `millis` field "
            "(keys=%s) — firmware build may pre-date b117",
            device.id[:12],
            sorted(info.keys()),
        )
        return None
    try:
        fw_millis = float(fw_millis_raw)
    except (TypeError, ValueError) as e:
        # `millis` is supposed to be a number per the b117+ contract, but
        # if the firmware ever ships a string / nested dict / null-shaped
        # value here we'd crash uncaught past both prior try blocks. The
        # split-exception design of this function deserves a third guard.
        log.warning(
            "[FALLBACK] clock sync %s: `millis` field not numeric (raw=%r): %s",
            device.id[:12],
            fw_millis_raw,
            e,
        )
        return None

    # Estimate firmware time at the midpoint of the round trip to the line carrying millis.
    lines = resp.split("\n")
    at = [i for i, line in enumerate(lines) if '"millis"' in line]
    if not at or at[0] >= len(line_times):
        log.warning(
            "[FALLBACK] clock sync %s: no timed reply line with millis (%d lines, %d times)",
            device.id[:12],
            len(lines),
            len(line_times),
        )
        return None
    t_send = sent_at * 1000
    t_recv = line_times[at[0]] * 1000
    rtt = t_recv - t_send
    server_midpoint = t_send + rtt / 2
    offset = server_midpoint - fw_millis
    return offset, rtt, info


async def _configure_device(device: Device, commands: list[str] | None = None) -> None:
    """Reset runtime settings, then apply any test-specific commands.

    Always resets runtime tunables first — stale settings from prior
    experiments persist in flash and silently corrupt test results.
    Note: this does NOT wipe device identity (matrix size, deviceId).
    For full reprovisioning, use deploy.sh --reprovision (sends
    `wipe_device_identity`).
    """
    # Send the new self-documenting name; firmware accepts the old 'defaults'
    # alias too with a deprecation warning. See #141.
    await device.protocol.send_command("restore_runtime_settings")
    await asyncio.sleep(0.1)
    if commands:
        for cmd in commands:
            await device.protocol.send_command(cmd)
            await asyncio.sleep(0.1)


async def _start_streaming(devices: list[Device]) -> None:
    """Start debug+fast streaming and enable transient channel.

    Each send_command pauses streaming, sends the command, waits for
    acknowledgment, then resumes — no arbitrary sleeps needed.

    Order: debug first (sets streamDebug_), then fast (sets streamFast_
    without clearing streamDebug_), then enable TRANSIENT events.
    """
    for device in devices:
        await device.protocol.start_stream("debug")
        await device.protocol.start_stream("fast")
        await device.protocol.send_command("debug transient on")


async def _stop_streaming(devices: list[Device]) -> None:
    """Stop streaming and disable transient debug channel. Best-effort."""
    for device in devices:
        # Each on its own: a failed "debug transient off" must not skip the "stream off",
        # or the device keeps streaming and every later command to it times out (the first
        # staging run on the hat, #349).
        try:
            await device.protocol.send_command("debug transient off")
        except Exception as e:
            log.warning(
                "[FALLBACK] 'debug transient off' on %s failed in cleanup: %s", device.id, e
            )
        try:
            await device.protocol.stop_stream()
        except Exception as e:
            log.warning("[FALLBACK] 'stream off' on %s failed in cleanup: %s", device.id, e)


async def _record_and_play(
    devices: list[Device],
    audio_file: str,
    duration_ms: float | None = None,
    seek_sec: float | None = None,
) -> tuple[PlaybackResult, dict[str, TestData]]:
    """Start recording on all devices, play audio, stop recording.

    Returns (playback_result, {device_id: TestData}).
    """
    sessions: dict[str, TestSession] = {}
    sync_failures = 0
    # Sync all clocks BEFORE starting any recording. The previous order
    # ("start_recording in the same loop as sync") meant a final raise
    # in the all-failed guard left every session in the recording state
    # — buffers allocated, OS resources held, no path to clean shutdown.
    # Two-pass design: pass 1 checks the all-failed predicate cleanly;
    # pass 2 actually opens recordings only after we know the run is
    # viable.
    clock: dict[str, dict[str, Any]] = {}
    for device in devices:
        session = device.start_test_session()
        sync = await _sync_clock(device)
        if sync is not None:
            session.set_clock_offset(sync["offset_ms"])
            clock[device.id] = dict(sync)
        else:
            sync_failures += 1
        sessions[device.id] = session

    # If every device failed clock sync, downstream timing is unreliable for
    # the entire test (firmware events can't be aligned with audio playback).
    # Halt loudly rather than recording a run that looks superficially normal
    # but produces wrong F1 numbers. Clean up the test sessions we just
    # opened so we don't leak per-device state across the raise.
    if devices and sync_failures == len(devices):
        for device in devices:
            if device.id in sessions:
                with contextlib.suppress(Exception):
                    device.stop_test_session()
        raise RuntimeError(
            f"Clock sync failed on ALL {len(devices)} devices — every "
            f"firmware-timestamped event will be uncorrelated with audio "
            f"playback timing. See [FALLBACK] log lines above for the per-"
            f"device failure mode (commonly: firmware build missing the "
            f"`millis` field, or all devices lost connection)."
        )

    # Run is viable — start recording on every session.
    for device in devices:
        if device.id in sessions:
            sessions[device.id].start_recording()

    try:
        playback = await play_audio(audio_file, duration_ms=duration_ms, seek_sec=seek_sec)
    finally:
        # Always stop recording, even if playback fails
        results: dict[str, TestData] = {}
        for device in devices:
            if device.id in sessions:
                results[device.id] = sessions[device.id].stop_recording()
                device.stop_test_session()

    # A second sync after the music measures how far the firmware clock drifted during the run
    # (crystal tolerance): the run's events used the first offset throughout.
    for device in devices:
        if device.id not in clock:
            continue
        after = await _sync_clock(device)
        if after is None:
            log.warning(
                "[FALLBACK] clock sync %s after the run failed: drift unknown", device.id[:12]
            )
            continue
        clock[device.id].update(
            after_offset_ms=after["offset_ms"],
            after_rtt_ms=after["rtt_ms"],
            drift_ms=after["offset_ms"] - clock[device.id]["offset_ms"],
            # Read right after the music, streaming still on: the chip's last closed 5 s window,
            # inside the run when it lasted 10 s or more (see _sync_clock). One window: its
            # maxFrameMs is that window's longest loop, not the whole run's.
            after_loop=after["loop"],
        )
    playback.clock = clock
    return playback, results


def _apply_settle_filter(test_data: TestData, settle_ms: float) -> TestData:
    """Filter out data from the settle period (ACF convergence).

    Removes transients and music states from the first settle_ms of recording.
    The CJS param_sweep_multidev.cjs does this by filtering readings where
    time < startTime + settleMs.
    """
    if settle_ms <= 0:
        return test_data
    cutoff = test_data.start_time + settle_ms
    return SessionData(
        duration=test_data.duration,
        start_time=test_data.start_time,
        transients=[t for t in test_data.transients if t.timestamp_ms >= cutoff],
        music_states=[s for s in test_data.music_states if s.timestamp_ms >= cutoff],
        signal_frames=[f for f in test_data.signal_frames if f.timestamp_ms >= cutoff],
        music_stream=[(t, m) for t, m in getattr(test_data, "music_stream", []) if t >= cutoff],
    )


def _serialize_raw_capture(
    test_data: TestData,
    audio_start_time_ms: float,
    clock: dict[str, Any] | None,
    audio_start: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Serialize the raw signal_frames + transients for gate-(b) analysis.

    Timestamps are normalized to seconds from audio start so downstream
    tooling doesn't have to re-apply the audio_epoch_ms subtraction.
    `values` is a flat dict of signal_name → float for each frame.

    Only called when the caller opted into `persist_raw` — this can be
    ~0.5-2 MB per device per 35 s clip, so we don't serialize it by default.

    ``audio_start_epoch_ms`` (when the player was spawned, host wall clock: every ``t`` is
    from it) and ``clock`` (the device's syncs before and after the run: offset, RTT, drift;
    None if it failed) let other measurements line up with this one: the box camera puts
    detections on its own clock. ``audio_dac_start_epoch_ms`` is when the first sample reached
    the DAC (measured, audio_player.py; None when it wasn't), and ``audio_start`` the whole
    measurement (``PlaybackResult.audio_start``: the lag the run was scored at, or why not).

    ``music`` is every music-stream "m" object (SessionData.music_stream) from audio start on, in
    columns: ``t`` (s from audio start, as every other ``t`` here) and ``fields``, one list per
    key any object carried, aligned with ``t`` (None where an object lacked the key), values as
    the firmware sent them. The firmware's ``ts`` is one of them, so a scorer can work on the
    chip's own clock (``clock`` converts it). Columns, not objects: the key names once, about
    half the size.
    """
    frames_out = []
    for f in test_data.signal_frames:
        t_sec = (f.timestamp_ms - audio_start_time_ms) / 1000.0
        if t_sec < 0:
            continue
        frames_out.append(
            {
                "t": round(t_sec, 4),
                "nn": round(f.activation, 4),
                "v": {k: round(v, 4) for k, v in f.values.items()},
            }
        )
    transients_out: list[dict[str, Any]] = []
    for t in test_data.transients:
        t_sec = (t.timestamp_ms - audio_start_time_ms) / 1000.0
        if t_sec < 0:
            continue
        entry: dict[str, Any] = {"t": round(t_sec, 4), "strength": round(t.strength, 3)}
        if t.held_ms is not None:  # t + heldMs: when the chip sent it
            entry["heldMs"] = t.held_ms
        # T1.4/T1.5 — only emit when firmware provided them (b145+).
        if t.gate_mask is not None:
            entry["gateMask"] = t.gate_mask
        if t.features:
            entry["features"] = {k: round(v, 4) for k, v in t.features.items()}
        transients_out.append(entry)
    return {
        "audio_start_epoch_ms": audio_start_time_ms,
        "audio_dac_start_epoch_ms": (audio_start or {}).get("dac_start_epoch_ms"),
        "audio_start": audio_start,
        "clock": clock,
        "signal_frames": frames_out,
        "transients": transients_out,
        "music": music_columns(getattr(test_data, "music_stream", []), audio_start_time_ms),
    }


def music_columns(
    stream: list[tuple[float, dict[str, Any]]], audio_start_time_ms: float
) -> dict[str, Any]:
    """The music-stream objects from audio start on as columns (``_serialize_raw_capture``'s
    ``music``): ``t`` in s from audio start, ``fields`` one list per key, None where absent."""
    rows = [(t, m) for t, m in stream if t >= audio_start_time_ms]
    keys: dict[str, None] = {}
    for _, m in rows:
        keys.update(dict.fromkeys(m))
    return {
        "t": [round((t - audio_start_time_ms) / 1000.0, 4) for t, _ in rows],
        "fields": {k: [m.get(k) for _, m in rows] for k in keys},
    }


def _aggregate_sweep_results(
    per_value: dict[float, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Compute mean scores per parameter value."""

    def _drum(drums: list[dict[str, Any]], key: str) -> float | None:
        # None values (no lag estimate for that run) are skipped, not averaged in as 0.
        xs = [d[key] for d in drums if d.get(key) is not None]
        return round(sum(xs) / len(xs), 3) if xs else None

    results: list[dict[str, Any]] = []
    for value, runs in per_value.items():
        if not runs:
            results.append({"value": value, "n": 0})
            continue

        plp_at = [r["score"]["plp"]["atTransient"] for r in runs if "plp" in r.get("score", {})]
        plp_ac = [r["score"]["plp"]["autoCorr"] for r in runs if "plp" in r.get("score", {})]
        plp_pk = [r["score"]["plp"]["peakiness"] for r in runs if "plp" in r.get("score", {})]
        onset_f1 = [
            r["score"]["onsetTracking"]["f1"] for r in runs if "onsetTracking" in r.get("score", {})
        ]
        # Drum metrics, the primary score (#294).
        drums = [r["score"]["drums"] for r in runs if r.get("score", {}).get("drums")]

        def _mean(xs: list[float]) -> float:
            return sum(xs) / len(xs) if xs else 0.0

        results.append(
            {
                "value": value,
                "n": len(runs),
                "plpAtTransient": round(_mean(plp_at), 3),
                "plpAutoCorr": round(_mean(plp_ac), 3),
                "plpPeakiness": round(_mean(plp_pk), 2),
                "onsetF1": round(_mean(onset_f1), 3),
                "kickR50": _drum(drums, "kickR50"),
                "onDrum": _drum(drums, "onDrum"),
                "drumF": _drum(drums, "drumF"),
                "snareR50": _drum(drums, "snareR50"),
            }
        )
    return results


_METRIC_PATHS: dict[str, tuple[str, str]] = {
    "onsetF1": ("onsetTracking", "f1"),
    "onsetPrecision": ("onsetTracking", "precision"),
    "onsetRecall": ("onsetTracking", "recall"),
    "plpAtTransient": ("plp", "atTransient"),
    "plpAtTransientNorm": ("plp", "atTransientNorm"),
    "plpAutoCorr": ("plp", "autoCorr"),
    "plpPeakiness": ("plp", "peakiness"),
    # Drum metrics, the primary score (#294). snareR50 is provisional until #284.
    "kickR50": ("drums", "kickR50"),
    "kickR30": ("drums", "kickR30"),
    "onDrum": ("drums", "onDrum"),
    "drumF": ("drums", "drumF"),
    "snareR50": ("drums", "snareR50"),
}


def _extract_metric(summary: dict[str, Any], metric: str) -> float | None:
    """Extract a named metric from a score summary dict.

    Raises ValueError if the metric name is unknown. Returns None when the run has no value
    for it (a track without drum labels has `drums: null`; a run without a lag estimate has
    null drum metrics), so the caller leaves it out instead of scoring it as 0.
    """
    if metric not in _METRIC_PATHS:
        msg = f"Unknown metric '{metric}'. Valid metrics: {', '.join(sorted(_METRIC_PATHS))}"
        raise ValueError(msg)

    section, key = _METRIC_PATHS[metric]
    val = (summary.get(section) or {}).get(key)
    return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolve_devices(fleet: FleetManager, device_ids: list[str]) -> list[Device]:
    """Look up devices by ID, returning only connected ones."""
    from ..device.device import DeviceState

    devices = []
    for did in device_ids:
        device = fleet.get_device(did)
        if device and device.state == DeviceState.CONNECTED:
            devices.append(device)
        else:
            log.warning("Device %s not found or not connected, skipping", did[:12])
    return devices
