#!/usr/bin/python3
"""Camera review of the beat gate (blinky-firmware plan 4a, the `beatgatetrust` setting).

Water's beat waves and Fire's locked-beat bursts fire on a beat only while `AudioControl::
beatGate` is open (Water above 0.3, Fire above 0.5). With `beatgatetrust 0` the gate is the
rhythm strength; with 1 it is the trust Q mapped onto the same scale (`AudioTracker::
trustToGate`). The gate changes only what the generators draw: the tracker runs the same either
way.

For each track and each setting this records one validation run on the box's chips with
Water, the camera on both grids, and the chips' stream (``stream_tap.py``: phase, rhythm
strength, Q per frame). The analysis (``--analyze``) then answers, per chip:

1. **Which beats each rule shows, and whether they land on a drum hit.** Beats are the phase
   wraps; a beat is on a hit when a human-reviewed kick or snare (blinky-corpus
   ``edm/drums_human/``, complete reviews only) lies within the tolerance, after the run's
   measured audio lag. Both rules are evaluated on every run, since the tracker doesn't depend
   on the setting.
2. **Whether the LEDs follow the rule that is on.** The camera's rise in each grid's regions
   after each beat, split by whether the rule in force opened the gate. The regions that answer
   beats are chosen on the *other* setting's run, so the choice isn't fitted to the data it
   judges. The rise's lag is reported as a distribution with its budget.

A secondary review, never a gate (docs/TEST_BOX_CAMERA_HARNESS_PLAN.md).
"""

from __future__ import annotations

import argparse
import json
import signal
import subprocess
import sys
import time
import warnings
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
import camera_analysis as ca
import camera_review

HERE = Path(__file__).parent
CAMERA_DIR = Path.home() / ".local" / "share" / "blinky-camera"
MAPS = {"nrf52840": "regions-grid-1000us.npz", "esp32s3": "regions-esp32-1000us.npz"}
SERVER_PY = Path.home() / "blinky-deploy" / "blinky-server" / "venv" / "bin" / "python"
MODES = {"off": "set beatgatetrust 0", "on": "set beatgatetrust 1"}

# AudioTracker::trustToGate (blinky-firmware): Q onto the rhythm-strength scale.
_QX = (0.0, 0.051, 0.462, 1.0)
_GY = (0.0, 0.3, 0.5, 1.0)
THRESHOLDS = {"water": 0.3, "fire": 0.5}


def trust_to_gate(q: np.ndarray) -> np.ndarray:
    """The firmware's piecewise-linear map, vectorised (0 below 0, 1 above 1)."""
    return np.interp(np.asarray(q, np.float64), _QX, _GY, left=0.0, right=1.0)


def combined_map(devices: list[dict[str, Any]], out: Path) -> tuple[Path, dict[str, range]]:
    """One region map for both grids (the capture takes one): each chip's saved map, its
    labels offset so they don't collide. Returns the map and each chip's region ids."""
    labels = None
    settings = None
    owned: dict[str, range] = {}
    base = 0
    for dev in devices:
        z = np.load(CAMERA_DIR / MAPS[dev["platform"]], allow_pickle=True)
        lab = z["labels"].astype(np.int32)
        if settings is None:
            settings = z["settings"]
            labels = np.zeros_like(lab)
        elif str(z["settings"]) != str(settings):
            raise SystemExit(f"region maps were made with different camera settings: {MAPS}")
        n = int(lab.max())
        if np.any((labels > 0) & (lab > 0)):
            raise SystemExit("the two grids' region maps overlap")
        labels = np.where(lab > 0, lab + base, labels)
        owned[dev["id"]] = range(base + 1, base + n + 1)
        base += n
    path = out / "regions-both.npz"
    np.savez_compressed(
        path,
        labels=labels,
        settings=settings,
        regions=np.array(json.dumps({k: [v.start, v.stop] for k, v in owned.items()})),
    )
    return path, owned


def wait_connected(ids: list[str], seconds: float = 300) -> None:
    """Every chip connected before a run (a chip the server is reconnecting fails the job)."""
    deadline = time.monotonic() + seconds
    for _ in range(int(seconds / 5) + 2):
        state = {d["id"]: d.get("state") for d in camera_review.api("GET", "/devices")}
        if all(state.get(i) == "connected" for i in ids):
            return
        if time.monotonic() > deadline:
            break
        time.sleep(5)
    raise SystemExit(f"chips not connected after {seconds:.0f} s: {state}")


def target_devices(requested: list[str] | None) -> list[dict[str, Any]]:
    """The chips to record: every requested one (an unknown id fails; one the server is
    reconnecting is waited for, not dropped), or with none requested, every connected chip."""
    devices = camera_review.api("GET", "/devices")
    if requested:
        unknown = sorted(set(requested) - {d["id"] for d in devices})
        if unknown:
            raise SystemExit(f"no such chips on the server: {unknown}")
        wait_connected(list(requested))
        devices = [d for d in camera_review.api("GET", "/devices") if d["id"] in requested]
    else:
        devices = [d for d in devices if d.get("state") == "connected"]
    if not devices:
        raise SystemExit("no connected chips")
    return devices


def recorded(d: Path, seek: float) -> bool:
    """Whether the run in ``d`` was completed by an earlier, interrupted session, at this
    seek. A completed run recorded at another seek, or without one, is refused: its labels
    would be read from the wrong section of the track."""
    if not ((d / "tap.json").exists() and (d / "summary.json").exists()):
        return False
    run = d / "run.json"
    got = json.loads(run.read_text()).get("seek_s") if run.exists() else None
    if got is None or float(got) != seek:
        raise SystemExit(
            f"{d} was recorded at seek {got} s, the manifest now says {seek} s: "
            "record into a new --out"
        )
    return True


def record(args: argparse.Namespace) -> Path:
    devices = target_devices(args.device)
    out = args.out or (
        Path.home() / ".local/share/blinky-camera/beat-gate" / time.strftime("%Y%m%d-%H%M%S")
    )
    out.mkdir(parents=True, exist_ok=True)
    seeks = {t: seek_of(t, Path(args.track_dir)) for t in args.track}
    # Before meta.json is rewritten: a resumed session reuses only runs at today's seeks.
    done = {(t, m) for t in args.track for m in MODES if recorded(out / t / m, seeks[t])}
    regions, owned = combined_map(devices, out)
    (out / "meta.json").write_text(
        json.dumps(
            {
                "devices": [{k: d.get(k) for k in ("id", "platform", "version")} for d in devices],
                "regions": {k: [v.start, v.stop] for k, v in owned.items()},
                "tracks": args.track,
                "seek_s": seeks,
                "duration_ms": args.duration_ms,
            },
            indent=1,
        )
    )
    before = {d["id"]: camera_review.generator(d["id"]) for d in devices}
    ns = argparse.Namespace(
        exposure_us=args.exposure_us,
        cpu=args.cpu,
        regions=regions,
        max_seconds=args.max_seconds,
        device=[d["id"] for d in devices],
        track_dir=args.track_dir,
        runs=1,
        duration_ms=args.duration_ms,
        generator="water",
    )
    try:
        for i, track in enumerate(args.track):
            # Alternate the order so a slow drift over the session doesn't favour one setting.
            for mode in ("off", "on") if i % 2 == 0 else ("on", "off"):
                d = out / track / mode
                if (track, mode) in done:
                    continue  # recorded by an earlier, interrupted session
                d.mkdir(parents=True, exist_ok=True)
                ns.track = [track]
                for attempt in (1, 2):
                    try:
                        record_one(ns, d, mode, track, seeks[track])
                        break
                    except SystemExit as e:
                        if attempt == 2:
                            raise
                        print(f"{track} {mode}: {e}; retrying once", flush=True)
    finally:
        camera_review.restore_generators(before)
    return out


def tap_result(returncode: int | None, tail: list[str], what: str) -> str:
    """The stream tap's final line, or SystemExit (so the run is retried) when the tap failed:
    a socket the server dropped mid-run ends it early, leaving the stream short."""
    last = json.loads(tail[-1]) if tail else {}
    if returncode != 0 or not tail or last.get("error"):
        raise SystemExit(
            f"stream tap failed ({what}, exit {returncode}): {last.get('error') or 'no result'}"
        )
    return tail[-1]


def record_one(ns: argparse.Namespace, d: Path, mode: str, track: str, seek: float) -> None:
    wait_connected(ns.device)
    tap = subprocess.Popen(
        [str(SERVER_PY), str(HERE / "stream_tap.py"), str(d / "stream.jsonl"), *ns.device],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert tap.stdout is not None
    if not json.loads(tap.stdout.readline() or "{}").get("ready"):
        raise SystemExit(f"stream tap didn't start ({track} {mode})")
    try:
        summary, _status = camera_review.run_capture(ns, d, [MODES[mode]])
    finally:
        tap.send_signal(signal.SIGTERM)
        tail = (tap.communicate(timeout=30)[0] or "").strip().splitlines()
    result = tap_result(tap.returncode, tail, f"{track} {mode}")
    (d / "run.json").write_text(json.dumps({"seek_s": seek}))
    (d / "tap.json").write_text(result)
    (d / "summary.json").write_text(json.dumps(summary))
    print(f"{track} {mode}: {summary.get('timing')} tap {result}", flush=True)


# ---------------------------------------------------------------------------------- analysis

WARMUP_S = 10.0  # the tracker's first seconds of a run aren't judged (it is still locking)
HIT_TOL_S = 0.07  # a beat is on a drum hit within this of a human kick or snare
SECTION_S = 1.0  # beats are judged only inside drum sections: a human hit within this
PRE_S, POST_S = 0.10, 0.25  # camera window around a beat: baseline before, rise after
TOP_REGIONS = 4


def beat_times(t: np.ndarray, ph: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Phase wraps (above 0.8 then below 0.2, as the stream's own beat flag) and the index of
    the frame before each. The wrap instant is interpolated along the phase."""
    i = np.nonzero((ph[:-1] > 0.8) & (ph[1:] < 0.2))[0]
    a = 1.0 - ph[i]
    frac = a / np.maximum(a + ph[i + 1], 1e-9)
    return t[i] + frac * (t[i + 1] - t[i]), i


def on_hit(beats_label_s: np.ndarray, hits: np.ndarray, tol: float = HIT_TOL_S) -> np.ndarray:
    """Whether each beat (label clock) has a human hit within ``tol``."""
    if len(hits) == 0:
        return np.zeros(len(beats_label_s), bool)
    j = np.clip(np.searchsorted(hits, beats_label_s), 1, len(hits) - 1)
    near = np.minimum(np.abs(hits[j] - beats_label_s), np.abs(hits[j - 1] - beats_label_s))
    return near <= tol


def phase_offset(beats_label_s: np.ndarray, hits: np.ndarray, reach: float = 0.3) -> float | None:
    """The tracker's constant offset from the human hits (s; positive = beats late): the mode of
    each beat's signed distance to its nearest hit (20 ms bins within ``reach``), refined by the
    median of the distances within 40 ms of it. Judging beats against hits shifted by it scores
    whether the tracker holds its phase relation, as the offline T3's offset search does; the
    offset itself is how early or late the beat effects land."""
    if len(hits) < 2 or len(beats_label_s) == 0:
        return None
    j = np.clip(np.searchsorted(hits, beats_label_s), 1, len(hits) - 1)
    a, b = beats_label_s - hits[j], beats_label_s - hits[j - 1]
    res = np.where(np.abs(a) < np.abs(b), a, b)
    res = res[np.abs(res) < reach]
    if len(res) < 8:
        return None
    h, e = np.histogram(res, bins=np.arange(-reach, reach + 0.01, 0.02))
    mode = e[np.argmax(h)] + 0.01
    near = res[np.abs(res - mode) <= 0.04]
    return float(np.median(near))


def rule_scores(shown: np.ndarray, good: np.ndarray) -> dict[str, Any]:
    """Of the beats a rule shows, the share on a hit; of the beats on a hit, the share shown."""
    n_shown, n_good = int(shown.sum()), int(good.sum())
    return {
        "beats": len(shown),
        "shown": n_shown,
        "on_hit": n_good,
        "wrong_when_shown": round(1 - (shown & good).sum() / n_shown, 3) if n_shown else None,
        "missed_good": round(1 - (shown & good).sum() / n_good, 3) if n_good else None,
    }


def stream_frames(path: Path, dev: str, offset_ms: float, start_ms: float) -> dict[str, np.ndarray]:
    """The chip's music frames, ``t`` in seconds from the run's audio start (the raw capture's
    clock: firmware millis + the sync offset)."""
    rows = []
    for line in path.open():
        m = json.loads(line)
        if m["dev"] != dev or m["type"] != "audio" or "m" not in m["data"]:
            continue
        x = m["data"]["m"]
        if "tq" not in x:
            raise SystemExit(f"{path}: the stream has no debug fields (tq): stream debug was off")
        rows.append((x["ts"], x["ph"], x["str"], x["conf"], np.nan if x["tq"] is None else x["tq"]))
    a = np.array(rows, np.float64)
    order = np.argsort(a[:, 0], kind="stable")
    a = a[order]
    return {
        "t": (a[:, 0] + offset_ms - start_ms) / 1000.0,
        "ph": a[:, 1],
        "str": a[:, 2],
        "conf": a[:, 3],
        "tq": a[:, 4],
    }


def transient_check(
    path: Path, dev: str, offset_ms: float, start_ms: float, raw_t: np.ndarray
) -> float:
    """The clock check: the tap's detections, put on the run clock, against the raw capture's.
    Returns the median distance (s) to the nearest raw detection."""
    fw = np.array(
        [
            json.loads(line)["data"]["timestampMs"]
            for line in path.open()
            if f'"dev": "{dev}"' in line and '"type": "transient"' in line
        ],
        np.float64,
    )
    t = (fw + offset_ms - start_ms) / 1000.0
    t = t[(t >= raw_t.min()) & (t <= raw_t.max())] if len(raw_t) else t
    if not len(t) or not len(raw_t):
        return float("nan")
    j = np.clip(np.searchsorted(raw_t, t), 1, len(raw_t) - 1)
    return float(np.median(np.minimum(np.abs(raw_t[j] - t), np.abs(raw_t[j - 1] - t))))


def gates(fr: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    """Both rules' gate per frame. The firmware's beatTrust is Q times rhythm presence; presence is
    rhythm strength over periodicity strength (``str`` = ``conf`` times presence)."""
    presence = np.clip(
        np.where(fr["conf"] > 0, fr["str"] / np.maximum(fr["conf"], 1e-9), 0.0), 0, 1
    )
    q = np.nan_to_num(fr["tq"], nan=0.0) * presence
    return {"off": fr["str"], "on": trust_to_gate(q)}


def responses(lum: np.ndarray, frame_t: np.ndarray, events: np.ndarray) -> np.ndarray:
    """Each region's rise after each event: the max over (0, POST] minus the mean over [-PRE, 0).
    NaN where the window falls outside the capture."""
    out = np.full((len(events), lum.shape[1]), np.nan)
    for k, e in enumerate(events):
        a, b, c = np.searchsorted(frame_t, [e - PRE_S, e, e + POST_S])
        if a == 0 or c >= len(frame_t) or b - a < 2 or c - b < 2:
            continue
        out[k] = lum[b:c].max(axis=0) - lum[a:b].mean(axis=0)
    return out


def curve(
    lum: np.ndarray, frame_t: np.ndarray, events: np.ndarray, step: float
) -> tuple[np.ndarray, np.ndarray]:
    """The mean luminance around the events (baseline subtracted), on a grid of ``step``."""
    grid = np.arange(-PRE_S, POST_S + step / 2, step)
    rows = []
    for e in events:
        if e - PRE_S < frame_t[0] or e + POST_S > frame_t[-1]:
            continue
        v = np.interp(e + grid, frame_t, lum)
        rows.append(v - v[grid < 0].mean())
    return grid, (np.mean(rows, axis=0) if rows else np.full(len(grid), np.nan))


def played_until(raw: dict[str, Any], duration_s: float) -> float:
    """The end of the music on the run clock (s): the run's duration, or earlier where the
    recording stopped, which is when the player returned (a track shorter than the run). The
    stream goes on through the clock sync after the music, so later beats are not judged."""
    ends = [x[-1]["t"] for x in (raw["signal_frames"], raw["transients"]) if x]
    if not ends:
        raise SystemExit("the raw capture recorded nothing")
    return min(duration_s, max(ends))


def capture_invalid(
    ts_ns: np.ndarray, ft: np.ndarray, summary: dict[str, Any], lo: float, hi: float
) -> str | None:
    """Why the capture can't be scored between ``lo`` and ``hi`` (host epoch s), or None:
    frames off the locked exposure or gain (the luminance scale moved), or dropped frames or an
    off frame period there (``camera_analysis.frame_timing``; interpolation would bridge a
    gap)."""
    if summary.get("control_errors"):
        return f"{summary['control_errors']} frames off the locked camera controls"
    w = (ft >= lo) & (ft <= hi)
    try:
        ca.frame_timing(ts_ns[w], summary["settings"]["frame_us"] * 1e3)
    except ca.Invalid as e:
        return str(e)
    return None


def pick_regions(rs: np.ndarray, live: np.ndarray) -> np.ndarray | None:
    """The ``TOP_REGIONS`` regions whose rise most separates open-gate beats from closed ones,
    or None when the run has no such contrast (no open or no closed beats, or no rise
    measured): any choice then would be arbitrary."""
    if not live.any() or live.all():
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # a region with no rise: NaN, below
        score = np.nanmean(rs[live], axis=0) - np.nanmean(rs[~live], axis=0)
    if not np.isfinite(score).any():
        return None
    return np.argsort(-np.nan_to_num(score, nan=-np.inf))[:TOP_REGIONS]


def half_rise_lag(grid: np.ndarray, c: np.ndarray) -> float | None:
    """When the mean rise first reaches half its peak after the beat (s)."""
    post = grid >= 0
    if not np.isfinite(c).all() or c[post].max() <= 0:
        return None
    k = np.nonzero(post & (c >= c[post].max() / 2))[0]
    return float(grid[k[0]]) if len(k) else None


def load_run(d: Path, dev: str) -> dict[str, Any]:
    job = json.loads((d / "job.json").read_text())["result"]["results"][0]
    key = dev[:12]
    raw = job["raw_capture"][key]
    drums = job["scores"][key]["drums"]
    fr = stream_frames(
        d / "stream.jsonl", dev, raw["clock"]["offset_ms"], raw["audio_start_epoch_ms"]
    )
    raw_t = np.array([e["t"] for e in raw["transients"]], np.float64)
    return {
        "track": job["track"],
        "raw": raw,
        "lag_s": drums["lagMs"] / 1000.0,
        "frames": fr,
        "clock_check_s": transient_check(
            d / "stream.jsonl", dev, raw["clock"]["offset_ms"], raw["audio_start_epoch_ms"], raw_t
        ),
    }


def seek_of(track: str, track_dir: Path) -> float:
    """Where in the file the run started (s): the validation job plays each track from its
    ``seekOffset`` in the corpus's ``track_manifest.json`` (0 when unlisted), the same lookup
    as blinky-server's ``testing.workflows.plan``. Every run time is from the audio start, so a
    label time is run time - lag + seek."""
    path = track_dir / "track_manifest.json"
    manifest = json.loads(path.read_text()) if path.exists() else {}
    return float(manifest.get(track, {}).get("seekOffset", 0))


def labels(track: str, track_dir: Path) -> tuple[np.ndarray, list[list[float]]]:
    d = json.loads((track_dir / "drums_human" / f"{track}.drums.json").read_text())
    if not d.get("complete"):
        raise SystemExit(
            f"{track}: its human review isn't complete; only complete reviews are truth"
        )
    hits = np.sort([o["time"] for o in d["onsets"] if o["type"] in ("kick", "snare")])
    return np.asarray(hits, np.float64), d["reviewed_ranges"]


def analyze(out: Path, track_dir: Path) -> dict[str, Any]:
    meta = json.loads((out / "meta.json").read_text())
    report: dict[str, Any] = {"meta": meta, "devices": {}}
    for dev in meta["devices"]:
        did = dev["id"]
        lo, hi = meta["regions"][did]
        pooled: dict[str, list[np.ndarray]] = {}
        per_track = []
        cam: dict[str, Any] = {"follow": [], "lags": {}}
        for track in meta["tracks"]:
            hits, ranges = labels(track, track_dir)
            recorded_seek = meta.get("seek_s") or {}
            seek = float(
                recorded_seek[track] if track in recorded_seek else seek_of(track, track_dir)
            )
            runs = {}
            for mode in MODES:
                r = load_run(out / track / mode, did)
                fr = r["frames"]
                bt, bi = beat_times(fr["t"], fr["ph"])
                g = gates(fr)
                lab = bt - r["lag_s"] + seek
                end = played_until(r["raw"], meta["duration_ms"] / 1000.0)
                keep = (
                    (bt >= WARMUP_S)
                    & (bt <= end)
                    & np.array([any(a <= x <= b for a, b in ranges) for x in lab], bool)
                )
                keep &= on_hit(lab, hits, SECTION_S)
                off_s = phase_offset(lab[keep], hits)
                good = on_hit(lab - (off_s or 0.0), hits)
                runs[mode] = {
                    "r": r,
                    "bt": bt,
                    "bi": bi,
                    "g": g,
                    "keep": keep,
                    "good": good,
                    "offset_s": off_s,
                }
                for rule in MODES:
                    for gen, thr in THRESHOLDS.items():
                        shown = g[rule][bi] > thr
                        pooled.setdefault(f"{gen}_{rule}_shown", []).append(shown[keep])
                        pooled.setdefault(f"{gen}_{rule}_good", []).append(good[keep])
            row = {"track": track, "seek_s": seek}
            for mode, x in runs.items():
                row[f"clock_check_ms_{mode}"] = round(1000 * x["r"]["clock_check_s"], 1)
                row[f"lag_ms_{mode}"] = round(1000 * x["r"]["lag_s"], 1)
                row[f"beat_offset_ms_{mode}"] = (
                    None if x["offset_s"] is None else round(1000 * x["offset_s"], 1)
                )
                for rule in MODES:
                    s = rule_scores(
                        (x["g"][rule][x["bi"]] > THRESHOLDS["water"])[x["keep"]],
                        x["good"][x["keep"]],
                    )
                    row[f"water_{rule}@run_{mode}"] = s
            per_track.append(row)

            # Camera: does the grid follow the rule that is on? Regions picked on the other run.
            caps = {m: np.load(out / track / m / "capture.npz") for m in MODES}
            lum_by, invalid = {}, {}
            for m in MODES:
                c = caps[m]
                ids = c["region_ids"]
                sel = (ids >= lo) & (ids < hi)
                summ = json.loads((out / track / m / "summary.json").read_text())
                ft = camera_review.frame_epoch_s(c["ts_ns"], summ)
                lum_by[m] = (
                    c["rgb"][:, sel].sum(axis=2).astype(np.float64),
                    ft,
                    ids[sel],
                    c["saturated"][:, sel],
                )
                ev = runs[m]["r"]["raw"]["audio_start_epoch_ms"] / 1000.0 + runs[m]["bt"]
                ev = ev[runs[m]["keep"]]
                invalid[m] = (
                    capture_invalid(c["ts_ns"], ft, summ, ev.min() - PRE_S, ev.max() + POST_S)
                    if len(ev)
                    else "no judged beats"
                )
            for mode, other in (("off", "on"), ("on", "off")):
                why = invalid[other] or invalid[mode]
                top = None
                if why is None:
                    # pick on the other run, with the rule live there
                    x = runs[other]
                    lum, ft, ids, _ = lum_by[other]
                    ev = x["r"]["raw"]["audio_start_epoch_ms"] / 1000.0 + x["bt"][x["keep"]]
                    live = x["g"][other][x["bi"]][x["keep"]] > THRESHOLDS["water"]
                    top = pick_regions(responses(lum, ft, ev), live)
                    if top is None:
                        why = f"the {other} run has no open/closed contrast to pick regions on"
                if top is None:
                    cam["follow"].append({"track": track, "run": mode, "unavailable": why})
                    cam["lags"].setdefault(mode, []).append(None)
                    continue
                # judge on this run
                x = runs[mode]
                lum, ft, _, sat = lum_by[mode]
                ev = x["r"]["raw"]["audio_start_epoch_ms"] / 1000.0 + x["bt"][x["keep"]]
                w = (ft >= ev.min() - PRE_S) & (ft <= ev.max() + POST_S)
                g_live = x["g"][mode][x["bi"]][x["keep"]] > THRESHOLDS["water"]
                g_other = x["g"][other][x["bi"]][x["keep"]] > THRESHOLDS["water"]
                rise = np.nanmean(responses(lum[:, top], ft, ev), axis=1)
                cases = {
                    "both_open": g_live & g_other,
                    "live_open_only": g_live & ~g_other,
                    "other_open_only": ~g_live & g_other,
                    "both_closed": ~g_live & ~g_other,
                }
                cam["follow"].append(
                    {
                        "track": track,
                        "run": mode,
                        "regions": [int(i) for i in ids[top]],
                        # judged frames with clipped pixels in the chosen regions (a flatter rise)
                        "frames_saturated": int((sat[w][:, top] > 0).any(axis=1).sum()),
                        **{
                            k: {
                                "n": int(v.sum()),
                                "rise": round(float(np.nanmean(rise[v])), 1) if v.any() else None,
                            }
                            for k, v in cases.items()
                        },
                    }
                )
                step = float(np.median(np.diff(ft)))
                grid, cv = curve(lum[:, top].mean(axis=1), ft, ev[g_live], step / 4)
                cam["lags"].setdefault(mode, []).append(half_rise_lag(grid, cv))
        rules = {}
        for gen in THRESHOLDS:
            for rule in MODES:
                rules[f"{gen}_{rule}"] = rule_scores(
                    np.concatenate(pooled[f"{gen}_{rule}_shown"]),
                    np.concatenate(pooled[f"{gen}_{rule}_good"]),
                )
        report["devices"][did] = {
            "platform": dev["platform"],
            "version": dev["version"],
            "pooled": rules,
            "tracks": per_track,
            "camera": cam,
        }
    (out / "report.json").write_text(json.dumps(report, indent=1, default=float))
    return report


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--track", action="append", help="edm/ track (repeatable)")
    p.add_argument("--analyze", type=Path, help="analyze an earlier recording, no capture")
    p.add_argument("--device", action="append")
    p.add_argument("--track-dir", default=str(camera_review.CORPUS))
    p.add_argument("--duration-ms", type=float, default=90000)
    p.add_argument("--exposure-us", type=int, default=1000)
    p.add_argument("--cpu", type=int, default=3)
    p.add_argument("--max-seconds", type=float, default=240)
    p.add_argument("--out", type=Path)
    args = p.parse_args()
    out = args.analyze
    if out is None:
        if not args.track:
            p.error("--track is required to record")
        out = record(args)
    report = analyze(out, Path(args.track_dir))
    print(json.dumps({d: v["pooled"] for d, v in report["devices"].items()}, indent=1))
    print(out / "report.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
