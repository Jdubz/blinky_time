"""The test jobs as durable workflows (#325): validation, parameter sweep, threshold tuning and
NN capture, each surviving a restart at any moment.

Each job's units are steps (``work/durable.py`` has the rules): one validation run of one track,
one sweep run of one batch of values on one track, one threshold value on one track, one NN
capture. A restart, a deploy's included, lets the step in flight finish and the job carries on
from the next one when the server is back. Per-run setup (the audio lock, each device's runtime
defaults and test commands, streaming, the test box's LEDs lit) is ``session``, in the workflow
body, so it runs again after a restart.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from blinky_scoring.lag import acoustic_search
from blinky_scoring.scoring import format_score_summary, score_device_run
from blinky_scoring.track_discovery import (
    discover_tracks,
    load_ground_truth,
    load_track_manifest,
    segment_ground_truth,
)
from dbos import DBOS

from ..paths import data_dir
from ..work import durable, jobs
from . import detection_latency, leds, repetition, tempo
from .audio_lock import acquire_audio_lock, release_audio_lock
from .audio_player import audio_seconds, kill_orphan_audio, stop_audio
from .nn_capture import capture_nn_stream
from .test_runner import (
    INTER_RUN_GAP_S,
    _aggregate_sweep_results,
    _apply_settle_filter,
    _configure_device,
    _extract_metric,
    _record_and_play,
    _serialize_raw_capture,
    _start_streaming,
    _stop_streaming,
)

log = logging.getLogger(__name__)

TEST_JOBS = jobs.Family(
    prefix="test.",
    # staging: staging.py; dev-run: dev_run.py; hardware-checks: hardware_checks.py;
    # pattern-lock: pattern_lock.py; capture-pcm: pcm_capture.py
    kinds=(
        "validate",
        "param-sweep",
        "tune-threshold",
        "capture-nn",
        "staging",
        "dev-run",
        "hardware-checks",
        "pattern-lock",
        "capture-pcm",
    ),
    result_steps=("validation_run", "sweep_run", "tune_run", "nn_capture"),
)

# One audio job at a time: every device hears the same room. The file lock (audio_lock.py)
# keeps other processes out; this keeps two of this server's jobs from interleaving, which a
# DBOS queue can't guarantee across a recovery. Taken in the workflow body, so a recovered job
# takes it again.
_AUDIO = asyncio.Lock()


def _fleet() -> Any:
    from ..api.deps import get_fleet

    return get_fleet()


# How long after the server starts a job waits for its devices to reconnect. Recovered jobs
# run as soon as the store launches, before discovery has connected anything; without the
# wait they would play to no device and record empty scores for good.
DEVICE_WAIT_S = 120.0


async def _connected(device_ids: list[str]) -> list[Any]:
    """The planned devices that are connected. Within DEVICE_WAIT_S of the server starting,
    waits for all of them first. With none connected after that, fails loudly; with some, goes
    on with those and logs the rest, as a run always has."""
    fleet = _fleet()
    from ..device.device import DeviceState

    while True:
        devices = [
            d
            for i in device_ids
            if (d := fleet.get_device(i)) is not None and d.state == DeviceState.CONNECTED
        ]
        if len(devices) == len(device_ids) or durable.since_launch() >= DEVICE_WAIT_S:
            break
        await asyncio.sleep(1)
    missing = sorted(set(device_ids) - {d.id for d in devices})
    if not devices:
        raise RuntimeError(f"none of the job's devices is connected: {missing}")
    if missing:
        log.warning("Devices not connected, skipped this run: %s", [m[:12] for m in missing])
    return devices


@contextlib.asynccontextmanager
async def reserve(device_ids: list[str]) -> AsyncIterator[None]:
    """The audio lock: this server's other audio jobs (``_AUDIO``), then other processes (the
    file lock). A job that flashes or measures the devices outside its test session holds it
    for the whole job (the staging suite, #349), and opens its session with reserved=True."""
    jobs.report(None, "waiting for the audio lock")
    async with _AUDIO:
        # A job that waited here for another to finish is past every boundary: if the server
        # started draining meanwhile, it stops now, before touching a device (#325 review).
        await durable.boundary()
        if not acquire_audio_lock([d[:12] for d in device_ids]):
            raise RuntimeError("Audio lock held by another process")
        try:
            yield
        finally:
            with durable.hold("audio lock release"):
                release_audio_lock()


@contextlib.asynccontextmanager
async def _devices(
    device_ids: list[str],
    commands: list[str] | None,
    per_device_commands: dict[str, list[str]] | None,
) -> AsyncIterator[None]:
    # Setup and teardown are device I/O outside any step: held, so a drain that starts
    # during either waits for it to finish instead of the fleet stopping under it, which
    # would fail the job for good (#325 review).
    devices: list[Any] = []
    try:
        with durable.hold("test session setup"):
            leds.refuse_off_box(
                [*(commands or []), *(c for cs in (per_device_commands or {}).values() for c in cs)]
            )
            await kill_orphan_audio()
            devices = await _connected(device_ids)
            for device in devices:
                # One reset, then the shared commands, then the device's own: configuring
                # twice would reset the shared ones away (#327).
                own = (per_device_commands or {}).get(device.id) or []
                await _configure_device(device, [*(commands or []), *own])
            await _start_streaming(devices)
        yield
    finally:
        with durable.hold("test session cleanup"):
            await _stop_streaming(devices)
            await stop_audio()


@contextlib.asynccontextmanager
async def lit(device_ids: list[str], *, needs_light: bool, purpose: str) -> AsyncIterator[None]:
    """The test box's chips lit for the block, back to their config brightness (dark) after it
    however it ends (testing/leds.py). Off the box, nothing. Runs on every execution of the
    workflow body, so a resumed job lights them again."""
    if not leds.on_box():
        yield
        return
    devices = await _connected(device_ids)
    missing = sorted(set(device_ids) - {d.id for d in devices})
    if needs_light and missing:
        # A chip that reconnects later would join the run dark (it has no holder here).
        raise leds.LedsError(f"{purpose} needs the LEDs lit; not connected: {missing}")
    async with leds.lit(devices, needs_light=needs_light, purpose=purpose):
        yield


@contextlib.asynccontextmanager
async def session(
    device_ids: list[str],
    commands: list[str] | None = None,
    per_device_commands: dict[str, list[str]] | None = None,
    *,
    reserved: bool = False,
    needs_light: bool = False,
    purpose: str = "a test run",
) -> AsyncIterator[None]:
    """The audio lock (unless the job already holds it: ``reserved``), then each device at
    runtime defaults plus the test commands, streaming, and on the test box its LEDs lit
    (``needs_light``: the run fails if they can't be, as a camera review does). Runs on every
    execution of the workflow, so a resumed job starts from known device state."""
    async with contextlib.AsyncExitStack() as stack:
        if not reserved:
            await stack.enter_async_context(reserve(device_ids))
        await stack.enter_async_context(_devices(device_ids, commands, per_device_commands))
        await stack.enter_async_context(lit(device_ids, needs_light=needs_light, purpose=purpose))
        yield


@durable.step
async def plan(
    device_ids: list[str],
    track_dir: str,
    track_names: list[str] | None,
    seek_sec: float | None,
) -> dict[str, Any]:
    """The devices connected now and the tracks to play, fixed for the whole job."""
    try:
        devices = [d.id for d in await _connected(device_ids)]
    except RuntimeError:
        return {"error": "No connected devices found"}
    tracks: list[dict[str, Any]] = list(discover_tracks(track_dir))
    if track_names:
        tracks = [t for t in tracks if t["name"] in track_names]
    if not tracks:
        return {"error": f"No tracks found in {track_dir}"}
    manifest = load_track_manifest(track_dir)
    for t in tracks:
        t["seek"] = (
            seek_sec if seek_sec is not None else manifest.get(t["name"], {}).get("seekOffset", 0)
        )
    return {"devices": devices, "tracks": tracks}


def track_seconds(track: dict[str, Any]) -> float:
    """How long a track's audio is. Not the labels' durationMs: edm/'s onset labels carry none,
    which read as 0 s and left the staging suite no track for its music check (#370)."""
    return audio_seconds(track["audio_file"])


def _ground_truth(track: dict[str, Any], duration_ms: float) -> Any:
    return segment_ground_truth(
        load_ground_truth(
            track["ground_truth"], track.get("human_edits"), track.get("drum_labels")
        ),
        track["seek"],
        duration_ms,
    )


def _raw_path(track: str, run: int, device: str) -> Path:
    """Where a run's raw capture goes (rule 4: bulk data is a file, not a step result)."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{track}-{run}-{device}")
    d = data_dir() / "test-raw" / str(DBOS.workflow_id)
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{safe}.json"


def _score(data: Any, playback: Any, gt: Any, platform: str | None) -> dict[str, Any]:
    """A run's score summary. The lag is the measured one (the DAC start plus the rig's fixed
    path: ``PlaybackResult.measured_lag_ms``), so the drum score says ``lagSource: measured``
    and the scorer's search over the music becomes its cross-check (``lagCheckMs``). Without a
    measurement the scorer searches for the lag, its tie-break prior the typical lag of the
    player that ran (blinky-corpus ``lag.acoustic_search``: the ALSA player's ~220 ms, ffplay's
    ~270), and the summary's ``audioStart`` says which player and why the start wasn't
    measured: never silently. A playback that doesn't name its player is a bug and raises.
    ``platform``: the device's, whose calibrated path the lag uses
    (``audio_player.AUDIO_PATH_MS_BY_PLATFORM``)."""
    lag = playback.measured_lag_ms(platform)
    player = playback.start_measure.get("method")
    summary: dict[str, Any] = format_score_summary(
        score_device_run(
            data,
            playback.audio_start_time_ms,
            gt,
            latency_ms=lag,
            lag_search=acoustic_search(player),
        )
    )
    start = playback.audio_start(platform)
    summary["audioStart"] = {
        "player": player,
        "measured": lag is not None,
        "lagMs": start["lag_ms"],
        "dacOffsetMs": start["dac_offset_ms"],
        "pathMs": start["path_ms"],
        # Whose calibrated path pathMs is: the score record keeps it per platform (staging.py).
        "platform": platform,
        "error": start.get("error") or start.get("note"),
    }
    return summary


async def _play(device_ids: list[str], track: dict[str, Any], duration_ms: float) -> Any:
    devices = await _connected(device_ids)
    playback, recordings = await _record_and_play(
        devices, track["audio_file"], duration_ms=duration_ms, seek_sec=track["seek"]
    )
    return devices, playback, recordings


# -- validation ------------------------------------------------------------------------------


@durable.step
async def validation_run(
    device_ids: list[str],
    track: dict[str, Any],
    run: int,
    duration_ms: float,
    settle_ms: float,
    persist_raw: bool,
) -> dict[str, Any] | None:
    """One run of one track on every device. None when playback failed (the run is skipped)."""
    if run > 1:
        await asyncio.sleep(INTER_RUN_GAP_S)
    gt = _ground_truth(track, duration_ms)
    devices, playback, recordings = await _play(device_ids, track, duration_ms)
    if not playback.success:
        log.warning("Playback failed for %s: %s", track["name"], playback.error)
        return None
    scores: dict[str, Any] = {}
    raw: dict[str, str] = {}
    for device in devices:
        data = recordings.get(device.id)
        if not data:
            continue
        if settle_ms > 0:
            data = _apply_settle_filter(data, settle_ms)
        scores[device.id[:12]] = _score(data, playback, gt, device.platform)
        # The run's tempo against the track's ground truth (testing/tempo.py): the stable
        # proposals' tempo metric. Absent with the reason when the track has no reference.
        scores[device.id[:12]]["tempo"] = tempo.tempo_score(
            list(getattr(data, "music_states", None) or []),
            tempo.ground_truth_bpm(track["audio_file"]),
        )
        # Repetition consistency (testing/repetition.py, label-free): the proposals' repS, on
        # the same detections and lag as the drum row.
        scores[device.id[:12]]["repetition"] = repetition.repetition_score(
            list(getattr(data, "transients", None) or []),
            playback.audio_start_time_ms,
            track,
            duration_ms,
            (scores[device.id[:12]].get("drums") or {}).get("lagMs"),
        )
        if persist_raw:
            path = _raw_path(track["name"], run, device.id[:12])
            capture = _serialize_raw_capture(
                data,
                playback.audio_start_time_ms,
                playback.clock.get(device.id),
                playback.audio_start(device.platform),
            )
            path.write_text(json.dumps(capture))
            raw[device.id[:12]] = str(path)
    result: dict[str, Any] = {
        "track": track["name"],
        "run": run,
        "scores": scores,
        "audio_start": playback.audio_start(),
    }
    if persist_raw:
        result["raw_capture_path"] = raw
    return result


@durable.workflow("test.validate")
async def validate(req: dict[str, Any]) -> dict[str, Any]:
    p = await plan(req["device_ids"], req["track_dir"], req.get("track_names"), req.get("seek_sec"))
    if "error" in p:
        return {"status": "error", "message": p["error"]}
    tracks, num_runs = p["tracks"], req["num_runs"]
    results = []
    async with session(
        p["devices"],
        req.get("commands"),
        req.get("per_device_commands"),
        needs_light=bool(req.get("needs_light")),
        purpose="validation",
    ):
        total, n = len(tracks) * num_runs, 0
        for track in tracks:
            for run in range(1, num_runs + 1):
                n += 1
                jobs.report(100 * n // total, f"{track['name']} run {run}/{num_runs}")
                r = await validation_run(
                    p["devices"],
                    track,
                    run,
                    req["duration_ms"],
                    req["settle_ms"],
                    req["persist_raw"],
                )
                if r is not None:
                    results.append(r)
    return {
        "status": "ok",
        "tracks": len(tracks),
        "runs": num_runs,
        "results": results,
        # The chip's detection latency vs the rig's calibration, per device (lagCheckMs - lagMs).
        "detection_latency": detection_latency.summarize(results, p["devices"]),
    }


# -- parameter sweep -------------------------------------------------------------------------


@durable.step
async def sweep_run(
    assignments: list[tuple[str, float]],
    param_name: str,
    track: dict[str, Any],
    run: int,
    duration_ms: float,
    settle_ms: float,
) -> list[dict[str, Any]]:
    """One run of one track with each device set to its value of this batch."""
    if run > 1:
        await asyncio.sleep(INTER_RUN_GAP_S)
    connected = {d.id: d for d in await _connected([d for d, _ in assignments])}
    for device_id, value in assignments:
        if device_id in connected:
            await connected[device_id].protocol.send_command(f"set {param_name} {value}")
            await asyncio.sleep(0.1)
    gt = _ground_truth(track, duration_ms)
    devices, playback, recordings = await _play([d for d, _ in assignments], track, duration_ms)
    if not playback.success:
        return []
    by_id = {d.id: d for d in devices}
    entries = []
    for device_id, value in assignments:
        data = recordings.get(device_id) if device_id in by_id else None
        if not data:
            continue
        data = _apply_settle_filter(data, settle_ms)
        entries.append(
            {
                "track": track["name"],
                "run": run,
                "device": device_id[:12],
                "value": value,
                "score": _score(data, playback, gt, by_id[device_id].platform),
            }
        )
    return entries


@durable.workflow("test.param-sweep")
async def param_sweep(req: dict[str, Any]) -> dict[str, Any]:
    p = await plan(req["device_ids"], req["track_dir"], req.get("track_names"), None)
    if "error" in p:
        return {"status": "error", "message": p["error"]}
    devices, tracks, values = p["devices"], p["tracks"], req["values"]
    num_runs, name = req["num_runs"], req["param_name"]
    # One value per device per pass: 3 devices and 9 values is 3 audio passes.
    batches = [values[i : i + len(devices)] for i in range(0, len(values), len(devices))]
    per_value: dict[float, list[dict[str, Any]]] = {v: [] for v in values}
    async with session(devices, req.get("commands"), purpose="a parameter sweep"):
        total, n = len(batches) * len(tracks) * num_runs, 0
        for batch in batches:
            assignments = list(zip(devices, batch, strict=False))
            shown = "/".join(str(v) for v in batch)
            for track in tracks:
                for run in range(1, num_runs + 1):
                    n += 1
                    jobs.report(
                        100 * n // total, f"{name}={shown}, {track['name']} run {run}/{num_runs}"
                    )
                    for e in await sweep_run(
                        assignments, name, track, run, req["duration_ms"], req["settle_ms"]
                    ):
                        per_value[e["value"]].append(e)
    return {
        "status": "ok",
        "param": name,
        "values": values,
        "tracks": len(tracks),
        "aggregated": _aggregate_sweep_results(per_value),
        "raw": per_value,
    }


# -- threshold tuning ------------------------------------------------------------------------


@durable.step
async def tune_run(
    device_id: str,
    param_name: str,
    value: float,
    track: dict[str, Any],
    duration_ms: float,
    settle_ms: float,
    target_metric: str,
    gap: bool,
) -> float | None:
    """One value on one track: the target metric, or None when there is none to average."""
    if gap:
        await asyncio.sleep(INTER_RUN_GAP_S)
    device = (await _connected([device_id]))[0]
    await device.protocol.send_command(f"set {param_name} {value}")
    await asyncio.sleep(0.2)
    gt = _ground_truth(track, duration_ms)
    _, playback, recordings = await _play([device_id], track, duration_ms)
    data = recordings.get(device_id) if playback.success else None
    if not data:
        return None
    data = _apply_settle_filter(data, settle_ms)
    summary = _score(data, playback, gt, device.platform)
    val = _extract_metric(summary, target_metric)
    if val is None:
        # A drum metric on a track with no drum labels, or a run with no lag estimate: leave
        # the track out rather than average it in as 0.
        log.warning(
            "%s: no %s for %s=%s, track left out", track["name"], target_metric, param_name, value
        )
    return val


@durable.workflow("test.tune-threshold")
async def tune_threshold(req: dict[str, Any]) -> dict[str, Any]:
    """Coarse sweep, then refine around the best coarse value."""
    _extract_metric({}, req["target_metric"])  # an unknown metric fails now, not after a sweep
    p = await plan([req["device_id"]], req["track_dir"], req.get("track_names"), None)
    if "error" in p:
        return {
            "status": "error",
            "message": "Device not connected"
            if p["error"].startswith("No connected")
            else p["error"],
        }
    device, tracks, name = p["devices"][0], p["tracks"], req["param_name"]
    low, high, max_steps, metric = req["low"], req["high"], req["max_steps"], req["target_metric"]
    coarse_n = max(min(6, max_steps - 2), 3)
    coarse = [round(low + i * (high - low) / (coarse_n - 1), 4) for i in range(coarse_n)]
    refine_n = max(max_steps - coarse_n, 3)
    total = coarse_n + refine_n
    history: list[dict[str, Any]] = []
    best_value, best_score = coarse[0], -1.0

    async def evaluate(value: float, phase: str) -> float:
        jobs.report(
            100 * (len(history) + 1) // total, f"{phase} {len(history) + 1}/{total}: {name}={value}"
        )
        scores = []
        for i, track in enumerate(tracks):
            s = await tune_run(
                device,
                name,
                value,
                track,
                req["duration_ms"],
                req["settle_ms"],
                metric,
                gap=bool(history) and i == 0,
            )
            if s is not None:
                scores.append(s)
        if not scores:
            log.warning("All tracks failed for %s=%s — returning NaN score", name, value)
        avg = sum(scores) / len(scores) if scores else float("nan")
        history.append(
            {
                "step": len(history) + 1,
                "phase": phase,
                "value": value,
                "metric": metric,
                "score": round(avg, 4),
            }
        )
        return avg

    async with session([device], req.get("commands"), purpose="threshold tuning"):
        coarse_scores = []
        for value in coarse:
            avg = await evaluate(value, "coarse")
            coarse_scores.append(avg)
            if avg > best_score:
                best_value, best_score = value, avg
        best_i = max(range(len(coarse)), key=lambda i: coarse_scores[i])
        lo, hi = coarse[max(best_i - 1, 0)], coarse[min(best_i + 1, len(coarse) - 1)]
        refine = [round(lo + i * (hi - lo) / (refine_n + 1), 4) for i in range(1, refine_n + 1)]
        for value in [v for v in refine if v not in set(coarse)][:refine_n]:
            avg = await evaluate(value, "refine")
            if avg > best_score:
                best_value, best_score = value, avg
    return {
        "status": "ok",
        "param": name,
        "optimal_value": best_value,
        "optimal_score": round(best_score, 4),
        "metric": metric,
        "steps": len(history),
        "history": history,
    }


# -- NN capture ------------------------------------------------------------------------------


@durable.step
async def nn_capture(device_id: str, duration_ms: float, output: str) -> dict[str, Any]:
    device = (await _connected([device_id]))[0]
    r = await capture_nn_stream(device, duration_ms, output)
    return {
        "status": "ok",
        "frames": r.frames,
        "duration_sec": r.duration_sec,
        "frame_rate": r.frame_rate,
        "output_path": r.output_path,
        "nn_active": r.nn_active,
        "onset_stats": r.onset_stats,
        "level_stats": r.level_stats,
    }


@durable.workflow("test.capture-nn")
async def capture_nn(device_id: str, duration_ms: float, output: str) -> dict[str, Any]:
    jobs.report(None, f"capturing {duration_ms / 1000:.0f} s")
    return await nn_capture(device_id, duration_ms, output)


# The one job kind whose status inlines its runs' raw captures: a validation run with
# ``persist_raw``, which the camera review (scripts/testbox/camera/) and gate-(b) tooling read from
# the finished job's result.
INLINE_RAW_KINDS = ("validate",)


def inline_raw(job: dict[str, Any]) -> dict[str, Any]:
    """A finished validation job with its runs' raw captures read back from their files, as the
    API returned them before they moved out of the step results (gate-(b) tooling reads them).

    Only a complete ``validate`` job's ``results``: never a running or failed job's partial
    results, and never another kind's. Those keep ``raw_capture_path`` (the files on the box).
    Reading every finished run's capture on each poll was the box's 2026-12-10 hang: the pattern
    lock measurement keeps two ~3 MB captures per unit, and each poll of its status parsed all of
    them (1.9 GB resident by unit 140, the event loop stalled for seconds, swap full)."""
    res = job.get("result")
    if job.get("kind") not in INLINE_RAW_KINDS or job.get("status") != "complete":
        return job
    if not isinstance(res, dict):
        return job
    for entry in res.get("results", []):
        paths = entry.pop("raw_capture_path", None) if isinstance(entry, dict) else None
        if paths:
            entry["raw_capture"] = {d: json.loads(Path(p).read_text()) for d, p in paths.items()}
    return job
