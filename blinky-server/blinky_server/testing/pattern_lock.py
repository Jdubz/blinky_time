"""The pattern lock signal measured on the box's chips (blinky-firmware#443, its plan 4.27).

The owner, 2026-12-09: "the local test doesn't measure the true success of the algorithm. only
the real chip does that." The host harness screens; this job makes the deciding measurement.

One durable job (``POST /api/test/pattern-lock``) plays each of the corpus's complete drum
reviews (``drums_human/*.drums.json`` with ``complete: true``) under each variant of the signal
(the firmware's runtime ``set plvariant N``: 0 K, 1 K_freeze, 2 K_hold, 3 K_snare, 4 K_soft, 5 K_gate) ``runs``
times on every chip at once (one speaker: both chips hear each playback), and keeps each run's
raw capture, which carries every music-stream "m" object (test_session.SessionData). Nothing is
scored here: the box stays light. Each run's capture is published for blinky-firmware's C++
scorer (its studies are C++ only since 2026-12-25; the Python scorer workflow was deleted).

**A run** plays one track from its manifest seek offset to the end of the track, at least
MIN_SECONDS of it: where less than that is left after the seek, the start moves back to
``duration - MIN_SECONDS`` (or 0), and the run's capture records the seek it used. The fold
needs about 13 s to fill and the lock 3 hits, so 35 s windows (the quality suite's) are too
short. Each run is a unit: its own test session (the audio lock, ``restore_runtime_settings``
then ``set plvariant N``, streaming, the chips lit), then ``restore_runtime_settings`` again,
so the variant never outlives its run.

**Order.** Pass-major: every (track, variant) once, then again for each further run, the
variants' order rotated per track. A partial job is then a whole pass, or most of one.

**The firmware.** Before each unit, every chip must run the build of ``sha`` (a staging commit
whose staging build exists; or, with ``source: gh_dev_build``, a branch commit whose dev-build.yml
artifact exists, so a change can be measured before it merges). A chip on anything else (the PR queue's hardware checks flash PR
heads between units) gets that build again through the staging deploy pipeline
(``deploy_pipeline.run_deploy`` with ``staging_sha`` or ``gh_dev_sha``: test chips only, the single
flash path),
after the firmware's 60 s between resets.

**Sharing the box.** The job must never hold up the hardware runners (scripts/testbox/
staging.py, pr_queue.py). Before each unit it yields (``turn``): while the box is in dev mode or
switching to it, while a hardware test, a staging suite, a dev run or a deploy is unfinished, or
while a runner reports a waiting item that is ready (a built PR or staging head), or any item of
the staging runner (its quality suite and stable-proposal runs are submittable whenever
reported), as long as that runner still reports (REPORT_STALE_S). It also waits while the
speaker is missing (audio_player.speaker_missing), and while GitHub can't be reached for a build the
chips need again (``download_failed``), then goes on where it was. It checks again every
YIELD_POLL_S, in a durable sleep. The longest a runner's item can wait for this job is the unit
in flight: one run, at most one track (91-263 s on the 18 reviews of 2026-12-09) plus its setup.

**Publishing.** Each unit's captures go, as one gzipped JSON, to the GitHub release
``chip-pl-<job id>`` of blinky_time (a prerelease made on the first upload; RELEASE_REPO),
with every chip id replaced by its platform (the repository is public and chip ids stay off it,
docs/TEST_BOX.md). A failed
upload is logged and tried once more after the last unit; one that fails again is recorded in the
result (``publish``), never a failed job: the captures stay in the server's data dir
(``test-raw/<job id>/``, kept a month).

**The variant is checked.** After each session's setup the job reads ``plVariant`` from every
chip's ``json info``; a chip that doesn't report the requested variant (firmware without the
signal, or a refused command) ends the job with an error rather than measuring K four times.

**Configs** (coupled rhythm plan part C: the full system and its leave-one-outs). Instead of
``variants``, a job may give ``configs``: [{name, settings: {setting: value}}], one row each, the
settings sent as ``set <name> <value>`` after the session's ``restore_runtime_settings``, as the
variant is. Only the firmware's runtime settings of the audio pipeline are allowed: the request
refuses a name that isn't a registry name, or that names the device, networking, the bootloader or
flash (``refused_setting``), and each config unit first reads every chip's registry (``json
settings``, just after ``restore_runtime_settings``: its values are the defaults) and refuses a
name the build doesn't know, one outside SETTING_CATEGORIES, a value of the wrong type or outside
the setting's range (the firmware would clamp it silently). The job never sends ``save``: a
``set`` changes RAM only. After the setup every chip's ``get <name>`` must read back the value
(sent again, then the unit fails), and after the run's ``restore_runtime_settings`` the default
(sent again, then the job fails: a setting left over would change the next row). Each config
row's entry carries its drum score (``drumF``) and detection latency per chip, and the result's
``rows`` the same per config over its runs. The config's name is in the unit, the raw captures'
file names (``<track>-<n>-<config>-<chip>.json``), the asset's (``NNN-<track>-<config>-rR``)
and the bundle's meta (``config``, ``settings``).

**The shadow record** (``shadow``: blinky-firmware's plan 5.3i, Part C's infrastructure). Each
session also sends ``set plshadow 1`` (runtime only: the restore after the run clears it), and the
check reads ``plShadow`` 1 beside the variant. The chips then stream, beside each cycle record
(plr), its shadow (pls: every expert's prediction and the lock's target events), and the raw
captures carry it as they carry every "m" field; blinky-firmware's ``chip_pl --shadow`` replays it.
A firmware without the setting reports no plShadow and fails the unit. On config rows
``plshadow: true`` joins each config's settings (``shadowed``), checked, read back and restored as
they are.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import math
import re
import statistics
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from dbos import DBOS

from ..paths import data_dir, firmware_dir
from ..work import durable, jobs
from . import audio_player, box_mode, detection_latency
from .tracks import discover_tracks, load_track_manifest
from .workflows import _connected, _fleet, reserve, session, track_seconds, validation_run

log = logging.getLogger(__name__)

# PatternLockSignal::Variant
VARIANTS = {
    0: "K",
    1: "K_freeze",
    2: "K_hold",
    3: "K_snare",
    4: "K_soft",
    5: "K_gate",
    6: "K_mem",
    7: "K_q",
}
# K_mem's certainty bias b (`set plmembias`, 0-16; the firmware's default 7): the variant that
# reads it, and the biases a job may ask for.
MEM_VARIANT = 6
MEM_BIAS_DEFAULT = 7
MEM_BIAS_MAX = 16
MIN_SECONDS = 90.0  # a run's least length (the fold's ~13 s fill, then the lock's 3 hits)
YIELD_POLL_S = 60.0  # how often a yielding job looks again
DOWNLOAD_TRIES = 3  # goes at a build GitHub is up for but doesn't give, YIELD_POLL_S apart
SPEAKER_TRIES = 3  # a unit's goes at a speaker that is there but won't open, YIELD_POLL_S apart
REPORT_STALE_S = 10 * 60  # a runner silent this long has stopped (scripts/testbox/staging.py)
# Unfinished jobs that use the chips: the job waits for each before its next unit.
BUSY_TEST_KINDS = ("hardware-checks", "staging", "dev-run")
RELEASE_REPO = "Jdubz/blinky_time"
SCHEMA = "chip-pattern-lock/1"
GH_TIMEOUT_S = 300

# -- configs -------------------------------------------------------------------------------------
# A config's name: in file and asset names, so a safe set of characters.
CONFIG_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
MAX_CONFIGS = 32
MAX_CONFIG_SETTINGS = 16
# A registry setting's name (SettingsRegistry::handleCommand copies at most 31 characters).
SETTING_NAME = re.compile(r"^[a-z][a-z0-9_]{0,30}$")
# The registry categories a config may set: the audio pipeline's (blinky-firmware
# SerialConsole::registerSettings). The generators' visuals change nothing measured here; a new
# category is refused until it is added.
SETTING_CATEGORIES = frozenset({"audio", "tracker", "slots"})
# Never set, whatever a build's registry says: the device and its identity, networking, the
# bootloader, flash and the LEDs. Prefixes, and words anywhere in the name. No registry setting
# of 2026-12-26 matches (the slot cache's ``slotsaveconf`` is a confidence, not a save).
REFUSED_PREFIXES = (
    "device", "id", "name", "ble", "bt", "wifi", "net", "mac", "ip", "ota", "boot", "dfu",
    "save", "flash", "persist", "led", "bright", "serial", "usb", "config", "wipe", "reset",
)  # fmt: skip
REFUSED_WORDS = (
    "wifi", "ssid", "bluetooth", "bootloader", "password", "passwd", "secret", "token",
    "identity", "deviceid", "firmware",
)  # fmt: skip
INT_TYPES = frozenset({"uint8", "int8", "uint16", "uint32"})
SETTING_APPLY_TRIES = 3  # reads of ``get``, the set sent again before each one after the first
SETTING_POLL_S = 0.5
# The registry prints a float to 3 decimals (SettingsRegistry::printSettingValue).
FLOAT_READ_TOL = 0.0005 + 1e-6


def refused_setting(name: str) -> str | None:
    """Why a config may never set ``name`` (the request's check, before any chip is asked), or
    None."""
    if not SETTING_NAME.match(name):
        return f"{name!r} is not a registry setting's name ({SETTING_NAME.pattern})"
    if name.startswith(REFUSED_PREFIXES) or any(w in name for w in REFUSED_WORDS):
        return f"{name!r} may name the device, networking, the bootloader, flash or the LEDs"
    return None


def setting_value(v: Any) -> str:
    """A value as ``set`` takes it: a bool 1/0 (SettingsRegistry::parseBool), an int as is, a
    float with up to 6 decimals."""
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    return f"{float(v):.6f}".rstrip("0").rstrip(".") or "0"


def check_value(v: Any) -> str | None:
    """Why a value can't be sent (the request's check), or None."""
    if isinstance(v, int):  # a bool too
        return None
    if not isinstance(v, float) or not math.isfinite(v):
        return f"{v!r} is not a finite number or a bool"
    if abs(float(setting_value(v)) - v) > 1e-12 * max(1.0, abs(v)):
        return f"{v!r} has more than 6 decimals"
    return None


def fits(entry: dict[str, Any], v: Any) -> str | None:
    """Why ``v`` doesn't fit a registry entry (``json settings``: type, min, max), or None. The
    firmware clamps an out-of-range value silently, so it is refused here."""
    t = entry.get("type")
    if t == "bool":
        if isinstance(v, bool) or v in (0, 1):
            return None
        return f"{v!r} is not a bool"
    if t in INT_TYPES:
        if isinstance(v, bool) or not isinstance(v, int):
            return f"{v!r} is not an integer ({t})"
    elif t == "float":
        if isinstance(v, bool):
            return f"{v!r} is not a number (float)"
    else:
        return f"unknown type {t!r}"
    lo, hi = entry.get("min"), entry.get("max")
    if not isinstance(lo, int | float) or not isinstance(hi, int | float):
        return f"no range ({lo!r}, {hi!r})"
    if not lo <= v <= hi:
        return f"{v!r} is outside {lo:g}..{hi:g}"
    return None


def read_value(reply: str, name: str) -> float | None:
    """``get <name>``'s value (``name = v  [cat]``), a bool as 1/0; None when unreadable."""
    m = re.search(rf"^{re.escape(name)}\s*=\s*(\S+)", reply, re.M)
    if not m:
        return None
    word = m.group(1).lower()
    if word in ("on", "true"):
        return 1.0
    if word in ("off", "false"):
        return 0.0
    try:
        return float(word)
    except ValueError:
        return None


def same_value(got: float | None, want: Any) -> bool:
    if got is None:
        return False
    w = float(want)
    tol = FLOAT_READ_TOL if not isinstance(want, bool | int) else 1e-9
    return abs(got - w) <= tol


def config_sets(settings: dict[str, Any]) -> list[str]:
    return [f"set {k} {setting_value(v)}" for k, v in settings.items()]


def complete_reviews(track_dir: str) -> list[str]:
    """The tracks whose human drum review is complete (``drums_human/<track>.drums.json`` with
    ``complete: true``)."""
    out = []
    for f in sorted((Path(track_dir) / "drums_human").glob("*.drums.json")):
        try:
            if json.loads(f.read_text()).get("complete") is True:
                out.append(f.name.removesuffix(".drums.json"))
        except (OSError, ValueError) as e:
            log.warning("pattern lock: %s unreadable (%s); left out", f, e)
    return out


def run_window(duration_s: float, seek_s: float, min_s: float = MIN_SECONDS) -> tuple[float, float]:
    """(start s, length s) of a run: from the seek offset to the end of the track, at least
    ``min_s`` (the start moves back where less is left; the whole track if it is shorter)."""
    start = max(0.0, min(float(seek_s), float(duration_s) - min_s))
    return start, float(duration_s) - start


def shadowed(configs: list[dict[str, Any]] | None, shadow: bool) -> list[dict[str, Any]] | None:
    """The configs with ``plshadow: 1`` in each one's settings when the job asks for the shadow
    record (a config's own plshadow kept): set, read back and restored like the rest."""
    if not configs or not shadow:
        return configs
    return [
        {**c, "settings": {**c["settings"], "plshadow": c["settings"].get("plshadow", True)}}
        for c in configs
    ]


def rows(
    variants: list[int],
    mem_biases: list[int] | None = None,
    configs: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """What one unit runs: {variant}, and for K_mem one row per bias ({variant, mem_bias}), in
    the variants' order (K_mem's rows where K_mem is listed). No biases: K_mem at the default.
    With ``configs`` (the variants then unused): one row per config, {config, settings}."""
    if configs:
        return [{"config": c["name"], "settings": dict(c["settings"])} for c in configs]
    out: list[dict[str, Any]] = []
    for v in variants:
        if v == MEM_VARIANT:
            out += [{"variant": v, "mem_bias": b} for b in (mem_biases or [MEM_BIAS_DEFAULT])]
        else:
            out.append({"variant": v})
    return out


def row_name(row: dict[str, Any]) -> str:
    """A row's label: the variant's name, K_mem's with its bias (K_mem b7); a config's name."""
    if "config" in row:
        return str(row["config"])
    name = VARIANTS.get(row["variant"], str(row["variant"]))
    return f"{name} b{row['mem_bias']}" if "mem_bias" in row else name


def unit_order(
    tracks: list[str],
    variants: list[int],
    runs: int,
    mem_biases: list[int] | None = None,
    configs: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Pass-major: every (track, row) once per run, the rows rotated per track (``rows``)."""
    rs = rows(variants, mem_biases, configs)
    out = []
    for run in range(1, runs + 1):
        for i, t in enumerate(tracks):
            k = i % len(rs)
            for r in rs[k:] + rs[:k]:
                out.append({"track": t, **r, "run": run})
    return out


@durable.step
async def plan(req: dict[str, Any]) -> dict[str, Any]:
    """The chips connected now and every unit, fixed for the whole job."""
    try:
        devices = [d.id for d in await _connected(req["device_ids"])]
    except RuntimeError as e:
        return {"error": str(e)}
    names = req.get("track_names") or complete_reviews(req["track_dir"])
    by_name = {t["name"]: t for t in discover_tracks(req["track_dir"])}
    missing = sorted(set(names) - set(by_name))
    if missing:
        return {"error": f"tracks not in {req['track_dir']}: {missing}"}
    if not names:
        return {"error": f"no complete reviews under {req['track_dir']}/drums_human"}
    manifest = load_track_manifest(req["track_dir"])
    tracks: dict[str, dict[str, Any]] = {}
    for name in names:
        t = dict(by_name[name])
        dur = track_seconds(t)
        start, length = run_window(dur, manifest.get(name, {}).get("seekOffset", 0), req["min_s"])
        tracks[name] = {
            **t,
            "seek": start,
            "duration_ms": round(length * 1000),
            "manifest_seek": manifest.get(name, {}).get("seekOffset", 0),
            "track_s": dur,
        }
    units = unit_order(
        names,
        list(req.get("variants") or []),
        int(req["runs"]),
        req.get("mem_biases"),
        shadowed(req.get("configs"), bool(req.get("shadow"))),
    )
    return {"devices": devices, "tracks": tracks, "units": units}


async def _busy() -> str | None:
    """Why the job waits before its next unit, or None (the module's "Sharing the box")."""
    from ..api.routes_firmware import _deploy_active
    from .workflows import TEST_JOBS

    if box_mode.holds_queue():
        return "the box is in dev mode (or switching to it)"
    now = time.time()
    for w in box_mode.waiting():
        at = w.get("reported_at")
        if at is None or now - float(at) > REPORT_STALE_S:
            continue
        if w.get("ready") or w.get("runner") == "staging":
            return f"{w.get('runner')} waits: {w.get('what') or str(w.get('sha'))[:12]}"
    for kind in BUSY_TEST_KINDS:
        if await jobs.active(TEST_JOBS, kind):
            return f"a {kind} job runs"
    if await _deploy_active():
        return "a deploy runs"
    if card := audio_player.speaker_missing():
        log.warning("waiting: the speaker (%s) is missing; replug it", card)
        return f"the speaker ({card}) is missing: replug it"
    return None


@durable.step
async def busy() -> str | None:
    return await _busy()


async def turn(label: str) -> None:
    """Wait until the box is free for this job's next unit (a step per look, a durable sleep
    between them, so a restart resumes the wait)."""
    while (why := await busy()) is not None:
        jobs.report(None, f"yielding before {label}: {why}")
        await DBOS.sleep_async(YIELD_POLL_S)


async def speaker_failed(e: audio_player.SpeakerError, tries: int) -> dict[str, Any]:
    """A unit whose playback found no speaker (a power cut resumes the job inside the unit, past
    ``turn``): {held}, so the job goes back to its turn, which waits while the card is missing,
    and does the unit again; {error} once SPEAKER_TRIES goes have failed."""
    if tries >= SPEAKER_TRIES:
        return {"error": f"{e} ({tries} tries)"}
    jobs.report(None, f"{e}; trying again")
    await DBOS.sleep_async(YIELD_POLL_S)
    return {"held": True}


class BuildDownloadError(RuntimeError):
    """The build of the job's commit couldn't be downloaded; nothing was flashed."""


@durable.step
async def github_reachable() -> bool:
    r = await asyncio.to_thread(_gh, "api", "rate_limit", "--silent")
    return r.returncode == 0


async def download_failed(e: BuildDownloadError, tries: int) -> tuple[dict[str, Any], int]:
    """A unit whose build didn't download (job 8af1603cab0b lost its third run to an internet
    outage of 50 minutes): ({held}, tries), so the job goes back to its turn and does the unit
    again. A go while GitHub can't be reached isn't counted: the job waits the outage out. {error}
    once DOWNLOAD_TRIES goes have failed with GitHub up."""
    up = await github_reachable()
    tries += up
    if tries >= DOWNLOAD_TRIES:
        return {"error": f"{e} ({tries} tries)"}, tries
    why = str(e) if up else "GitHub can't be reached"
    log.warning("waiting for the build: %s", why)
    jobs.report(None, f"waiting for the build: {why}")
    await DBOS.sleep_async(YIELD_POLL_S)
    return {"held": True}, tries


def _versions(device_ids: list[str]) -> dict[str, str | None]:
    fleet = _fleet()
    return {i: getattr(fleet.get_device(i), "version", None) for i in device_ids}


# The chips this job is reflashing (its deploy is running): routes_firmware._deploy_active counts
# them, so GET /api/box/mode says busy and the runners skip a pass instead of counting a chip
# missing while it reboots. Held only through the deploy: the job's own yield check (busy) reads
# _deploy_active too, and never runs during it.
_deploying: set[str] = set()


def deploying() -> bool:
    return bool(_deploying)


@durable.step
async def need_firmware(sha: str, device_ids: list[str], want: str | None) -> dict[str, Any]:
    """Whether the chips need the build of ``sha``: ``want`` is its version once known (None
    before the first deploy). {version} when every chip runs it, else {deploy, have, wait}: the
    seconds until the firmware's 60 s between resets (CLAUDE.md) allows the flash."""
    from ..api.routes_dev import reset_wait

    have = _versions(device_ids)
    if want is not None and all(v == want for v in have.values()):
        return {"version": want}
    devices = await _connected(device_ids)
    wait = max((reset_wait(d) for d in devices), default=0.0)
    return {"deploy": True, "have": sorted(set(map(str, have.values()))), "wait": wait}


async def firmware(
    sha: str, device_ids: list[str], want: str | None, source: str = "staging"
) -> dict[str, Any]:
    """Every chip on the build of ``sha``, the staging artifact or the GitHub dev build (``source``) (the workflow body's: run_deploy's flash stage runs
    one step per chip, never inside another step, as staging.py runs it). Returns {version,
    deployed} or {error}; BuildDownloadError when the build didn't download. Check-then-act, so a repeat after a crash deploys only if still
    needed."""
    from ..api.routes_firmware import _store_dev_hex, _store_staging_hex
    from ..firmware import deploy_pipeline
    from ..firmware.fleet_workflows import flash_devices

    need = await need_firmware(sha, device_ids, want)
    if "deploy" not in need:
        return {"version": need["version"], "deployed": False}
    if need["wait"] > 0:
        jobs.report(None, f"waiting {need['wait']:.0f} s: a chip reset less than 60 s ago")
        await DBOS.sleep_async(need["wait"])
    dev = source == "gh_dev_build"
    kind = "GitHub dev" if dev else "staging"
    jobs.report(None, f"deploying the {kind} build of {sha[:12]} (chips on {need['have']})")
    _deploying.update(device_ids)
    try:
        res = await deploy_pipeline.run_deploy(
            _fleet(),
            jobs.Progress(),
            release_tag=None,
            device_ids=device_ids,
            download_dir=(
                Path(firmware_dir() / "dev-download") if dev else data_dir() / "staging-download"
            ),
            store_firmware=_store_dev_hex if dev else _store_staging_hex,
            flash=flash_devices,
            staging_sha=None if dev else sha,
            gh_dev_sha=sha if dev else None,
        )
    finally:
        _deploying.difference_update(device_ids)
    if res.get("status") != "ok":
        why = f"deploy failed at {res.get('failed_step')}: {res.get('error') or res}"
        if res.get("failed_step") == "release":
            raise BuildDownloadError(why)
        return {"error": why}
    return {"version": res["version"], "deployed": True}


# The firmware applies ``plvariant`` at its next cycle report (AudioTracker::signalsCycle), and
# ``json info``'s plVariant is the variant applied: so a read right after the set can still show
# the old one for up to a cycle (2 s at 4 beats of 120 BPM, longer on slower tracks). Job
# ae3ab7068e88 stopped on its 26th unit when three reads within half a second all came before the
# S3's next report. A chip off the variant is read for up to VARIANT_APPLY_S, every
# VARIANT_POLL_S, and sent the set again at the start and halfway (a set the console lost).
VARIANT_APPLY_S = 8.0
VARIANT_POLL_S = 0.5
VARIANT_RESENDS = 2


@durable.step
async def variant(
    device_ids: list[str], want: int, bias: int | None = None, shadow: bool = False
) -> dict[str, Any]:
    """Every chip's ``plVariant`` from ``json info``: {chip: variant or None}, ``ok``, and
    ``retries``: for each chip not on ``want`` at the first read, what it reported at each set
    sent again (VARIANT_RESENDS, the first at once, the next halfway through VARIANT_APPLY_S). A
    chip still off after VARIANT_APPLY_S of reads fails the unit. ``clip``: each chip's clipped
    mic samples since boot, before the track (``clipped`` takes the growth). With ``bias`` (K_mem)
    a chip's state is [plVariant, plMemBias], both wanted and both sent again (a firmware without
    plmembias reports no plMemBias, and fails the unit). With ``shadow`` plShadow 1 joins the
    state ([plVariant, plMemBias if bias, plShadow]), and ``set plshadow 1`` the sets sent again (a
    firmware without the shadow record reports no plShadow, and fails the unit)."""
    from ..device.protocol import json_object_from

    clip: dict[str, int | None] = {}

    async def read(d: Any) -> Any:
        try:
            info, _ = json_object_from(await d.protocol.send_command("json info"), "version")
            clip[d.id[:12]] = info.get("clipSamples")
            if bias is None and not shadow:
                return info.get("plVariant")
            state = [info.get("plVariant")]
            if bias is not None:
                state.append(info.get("plMemBias"))
            if shadow:
                state.append(info.get("plShadow"))
            return state
        except (ValueError, TimeoutError, ConnectionError) as e:
            log.warning("pattern lock: json info on %s failed: %s", d.id[:12], e)
            return None

    goal: Any = (
        want
        if bias is None and not shadow
        else [want, *([bias] if bias is not None else []), *([1] if shadow else [])]
    )
    sets = [
        f"set plvariant {want}",
        *([f"set plmembias {bias}"] if bias is not None else []),
        *(["set plshadow 1"] if shadow else []),
    ]

    devices = await _connected(device_ids)
    got: dict[str, Any] = {d.id[:12]: await read(d) for d in devices}
    retries: dict[str, list[Any]] = {}
    polls = int(VARIANT_APPLY_S / VARIANT_POLL_S)
    resend_at = {round(k * polls / VARIANT_RESENDS) for k in range(VARIANT_RESENDS)}
    for d in devices:
        short = d.id[:12]
        for i in range(polls):
            if got[short] == goal:
                break
            if i in resend_at:
                retries.setdefault(short, []).append(got[short])
                log.warning(
                    "pattern lock: %s reports %s, not %s: set again",
                    short,
                    got[short],
                    goal,
                )
                try:
                    for c in sets:
                        await d.protocol.send_command(c)
                except (TimeoutError, ConnectionError) as e:
                    log.warning("pattern lock: %s on %s failed: %s", sets, short, e)
            await asyncio.sleep(VARIANT_POLL_S)
            got[short] = await read(d)
    return {
        "got": got,
        "ok": bool(got) and all(v == goal for v in got.values()),
        "retries": retries,
        "clip": clip,
    }


def clipped(before: dict[str, int | None], after: dict[str, int | None]) -> dict[str, int | None]:
    """Each chip's mic samples clipped during the run (None: not known, a read failed or the chip
    rebooted). Any at all means the speaker was too loud for the mics (docs/TEST_BOX.md,
    "Playback level"), and the run measured distortion: said loudly, and published with it."""
    out: dict[str, int | None] = {}
    for dev in sorted({*before, *after}):
        a, b = before.get(dev), after.get(dev)
        out[dev] = b - a if a is not None and b is not None and b >= a else None
        if out[dev] != 0:
            log.warning("pattern lock: %s clipped %s mic samples in this run", dev, out[dev])
    return out


@durable.step
async def restore(device_ids: list[str]) -> dict[str, int | None]:
    """Runtime settings back to defaults after a run: the variant (runtime only) included.
    Returns each chip's clipped mic samples since boot, read first."""
    from ..device.protocol import json_object_from

    clip: dict[str, int | None] = {}
    for d in await _connected(device_ids):
        try:
            info, _ = json_object_from(await d.protocol.send_command("json info"), "version")
            clip[d.id[:12]] = info.get("clipSamples")
        except (ValueError, TimeoutError, ConnectionError) as e:
            log.warning("pattern lock: json info on %s failed: %s", d.id[:12], e)
            clip[d.id[:12]] = None
        try:
            await d.protocol.send_command("restore_runtime_settings")
        except Exception as e:  # the next unit's session restores again before its run
            log.warning("pattern lock: restore on %s failed: %s", d.id[:12], e)
    return clip


@durable.step
async def check_settings(device_ids: list[str], configs: list[dict[str, Any]]) -> dict[str, Any]:
    """Every config against every chip's registry, on the build the unit measures: each chip is
    reset (``restore_runtime_settings``) and its ``json settings`` read, so the values read are
    the defaults. {defaults: {chip: {setting: value}}} for every setting a config names, or
    {error}: a name the build doesn't know, one outside SETTING_CATEGORIES, or a value of the
    wrong type or outside the setting's range, on any chip."""
    from ..device.protocol import json_object_from

    names = sorted({k for c in configs for k in c["settings"]})
    defaults: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for d in await _connected(device_ids):
        short = d.id[:12]
        try:
            await d.protocol.send_command("restore_runtime_settings")
            got, _ = json_object_from(await d.protocol.send_command("json settings"), "settings")
            reg = {e.get("name"): e for e in got["settings"] if isinstance(e, dict)}
        except (TimeoutError, ConnectionError, ValueError, TypeError) as e:
            return {"error": f"{short}: json settings failed: {e}"}
        if not reg:
            return {"error": f"{short}: json settings unreadable (no registry)"}
        defaults[short] = {}
        for c in configs:
            for k, v in c["settings"].items():
                ent = reg.get(k)
                if ent is None:
                    errors.append(f"{c['name']}: {short}'s build has no setting {k!r}")
                    continue
                if ent.get("cat") not in SETTING_CATEGORIES:
                    errors.append(
                        f"{c['name']}: {k!r} is in category {ent.get('cat')!r}, not one of "
                        f"{sorted(SETTING_CATEGORIES)}"
                    )
                    continue
                why = fits(ent, v)
                if why:
                    errors.append(f"{c['name']}: {k} {why} on {short}")
        for k in names:
            if k in reg:
                defaults[short][k] = reg[k].get("value")
    if errors:
        return {"error": "configs refused: " + "; ".join(dict.fromkeys(errors))}
    return {"defaults": defaults}


async def _read_back(d: Any, want: dict[str, Any], resend: list[str]) -> dict[str, Any]:
    """Each setting's ``get`` on one chip until all read ``want`` (SETTING_APPLY_TRIES reads,
    ``resend`` sent before each read after the first). {setting: value read} of those still
    off ({} when all read back), and the sends made again."""
    off: dict[str, Any] = {}
    for i in range(SETTING_APPLY_TRIES):
        if i:
            for c in resend:
                try:
                    await d.protocol.send_command(c)
                except (TimeoutError, ConnectionError) as e:
                    log.warning("pattern lock: %s on %s failed: %s", c, d.id[:12], e)
            await asyncio.sleep(SETTING_POLL_S)
        off = {}
        for k, v in want.items():
            try:
                got = read_value(str(await d.protocol.send_command(f"get {k}")), k)
            except (TimeoutError, ConnectionError) as e:
                log.warning("pattern lock: get %s on %s failed: %s", k, d.id[:12], e)
                got = None
            if not same_value(got, v):
                off[k] = got
        if not off:
            return {"off": {}, "resent": i}
        log.warning("pattern lock: %s reads %s, not %s", d.id[:12], off, want)
    return {"off": off, "resent": SETTING_APPLY_TRIES - 1}


@durable.step
async def applied(device_ids: list[str], settings: dict[str, Any]) -> dict[str, Any]:
    """After the session's sets: every chip's ``get`` reads each setting back (the sets sent
    again, SETTING_APPLY_TRIES reads), and its clipped mic samples since boot (``clip``). {ok,
    off: {chip: {setting: read}}, retries: {chip: sends made again}, clip}."""
    from ..device.protocol import json_object_from

    clip: dict[str, int | None] = {}
    off: dict[str, dict[str, Any]] = {}
    retries: dict[str, int] = {}
    for d in await _connected(device_ids):
        short = d.id[:12]
        r = await _read_back(d, settings, config_sets(settings))
        if r["off"]:
            off[short] = r["off"]
        if r["resent"]:
            retries[short] = r["resent"]
        try:
            info, _ = json_object_from(await d.protocol.send_command("json info"), "version")
            clip[short] = info.get("clipSamples")
        except (ValueError, TimeoutError, ConnectionError) as e:
            log.warning("pattern lock: json info on %s failed: %s", short, e)
            clip[short] = None
    return {"ok": not off, "off": off, "retries": retries, "clip": clip}


@durable.step
async def restored(device_ids: list[str], defaults: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """After the run's ``restore_runtime_settings``: every chip's ``get`` reads each setting the
    config set at its default (``check_settings``), ``restore_runtime_settings`` sent again
    otherwise. {ok, off: {chip: {setting: read}}}."""
    off: dict[str, dict[str, Any]] = {}
    for d in await _connected(device_ids):
        short = d.id[:12]
        want = {k: v for k, v in (defaults.get(short) or {}).items() if v is not None}
        r = await _read_back(d, want, ["restore_runtime_settings"])
        if r["off"]:
            off[short] = r["off"]
    return {"ok": not off, "off": off}


def row_scores(result: dict[str, Any] | None) -> dict[str, Any]:
    """Per chip, a run's drum F and detection latency (the C++ scorer's drum score:
    ``detection_latency.run_offset``)."""
    out: dict[str, Any] = {}
    for short, s in sorted(((result or {}).get("scores") or {}).items()):
        drums = (s or {}).get("drums")
        out[short] = {
            "drumF": (drums or {}).get("drumF"),
            "detection_latency": detection_latency.run_offset(drums),
        }
    return out


def config_summary(units: list[dict[str, Any]]) -> dict[str, Any]:
    """Per config and chip, over its runs: the mean drum F and every run's, and the detection
    latency (the median offset of the runs that count, detection_latency.summarize's rule)."""
    out: dict[str, Any] = {}
    for u in units:
        if "config" not in u:
            continue
        row = out.setdefault(u["config"], {"settings": u["settings"], "runs": 0, "chips": {}})
        row["runs"] += 1
        for short, sc in (u.get("scores") or {}).items():
            chip = row["chips"].setdefault(short, {"drumF": [], "latency": []})
            chip["drumF"].append(sc.get("drumF"))
            chip["latency"].append(
                {"track": u["track"], "run": u["run"], **sc["detection_latency"]}
            )
    for row in out.values():
        for chip in row["chips"].values():
            fs = [f for f in chip["drumF"] if isinstance(f, int | float)]
            chip["drumF_mean"] = round(statistics.fmean(fs), 4) if fs else None
            counted = [x["offset_ms"] for x in chip["latency"] if x["counted"]]
            chip["detection_latency"] = {
                "median_ms": round(statistics.median(counted), 1) if counted else None,
                "counted": len(counted),
                "runs": chip.pop("latency"),
            }
    return out


def _platforms(device_ids: list[str]) -> dict[str, str]:
    """Chip id -> its public name: its platform, numbered when two share one."""
    fleet = _fleet()
    plats = [str(getattr(fleet.get_device(i), "platform", None) or "chip") for i in device_ids]
    out: dict[str, str] = {}
    for i, p in zip(device_ids, plats, strict=True):
        out[i] = (
            p
            if plats.count(p) == 1
            else f"{p}-{len([x for x in out.values() if x.startswith(p)]) + 1}"
        )
    return out


def scrub(obj: Any, names: dict[str, str]) -> Any:
    """``obj`` with every chip id (and its 12-character prefix, the scores' key) replaced by its
    public name, in keys and in strings."""
    subs = sorted(
        ((k, v) for i, v in names.items() for k in (i, i[:12])), key=lambda kv: -len(kv[0])
    )

    def s(x: str) -> str:
        for k, v in subs:
            x = x.replace(k, v)
        return x

    if isinstance(obj, dict):
        return {s(k) if isinstance(k, str) else k: scrub(v, names) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub(v, names) for v in obj]
    if isinstance(obj, str):
        return s(obj)
    return obj


def release_tag(job_id: str) -> str:
    return f"chip-pl-{job_id}"


def asset_name(n: int, unit: dict[str, Any]) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", unit["track"])
    if "config" in unit:
        return f"{n:03d}-{safe}-{unit['config']}-r{unit['run']}.json.gz"
    b = f"b{unit['mem_bias']}" if "mem_bias" in unit else ""
    return f"{n:03d}-{safe}-v{unit['variant']}{b}-r{unit['run']}.json.gz"


def _gh(*args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["gh", *args], capture_output=True, text=True, timeout=GH_TIMEOUT_S, check=False
        )
    except subprocess.TimeoutExpired:  # an outage that drops packets: a failed call, not a crash
        return subprocess.CompletedProcess(args, 124, "", f"gh timed out after {GH_TIMEOUT_S} s")


def _ensure_release(tag: str, notes: str) -> str | None:
    """The job's prerelease (made if missing); an error string, or None."""
    if _gh("release", "view", tag, "-R", RELEASE_REPO, "--json", "tagName").returncode == 0:
        return None
    r = _gh(
        "release", "create", tag, "-R", RELEASE_REPO, "--prerelease", "--latest=false",
        "--title", f"Chip pattern lock captures {tag.removeprefix('chip-pl-')}", "--notes", notes,
    )  # fmt: skip
    return (
        None if r.returncode == 0 else f"gh release create: {(r.stderr or r.stdout).strip()[-500:]}"
    )


def bundle(
    meta: dict[str, Any], result: dict[str, Any] | None, names: dict[str, str]
) -> dict[str, Any]:
    """One unit's published record: what ran, and per chip (by public name) its raw capture and
    its drum score summary (the lag it was scored at)."""
    out: dict[str, Any] = {
        "schema": SCHEMA,
        **{k: v for k, v in meta.items() if k != "device_ids"},
        "chips": {},
    }
    if result is None:
        out["failed"] = "playback failed"
        return out
    raws = {}
    for short, path in (result.get("raw_capture_path") or {}).items():
        raws[short] = json.loads(Path(path).read_text())
    for dev, name in names.items():
        short = dev[:12]
        if short not in raws:
            continue
        out["chips"][name] = {
            "capture": raws[short],
            "score": (result.get("scores") or {}).get(short),
        }
    out["audio_start"] = result.get("audio_start")
    scrubbed: dict[str, Any] = scrub(out, names)
    return scrubbed


def write_bundle(
    path: Path, meta: dict[str, Any], result: dict[str, Any] | None, names: dict[str, str]
) -> None:
    """``bundle``'s record, gzipped to ``path`` without holding the captures as objects: each
    chip's raw capture goes in as its file's bytes (the JSON validation_run wrote), so a unit
    needs about one capture's text in memory, not every capture parsed, scrubbed into a copy
    and dumped again (~40 MB for a 150 s unit's two ~3 MB captures). The record is the same
    JSON: a capture that names a chip id (none does: they hold the firmware's values and the
    player's) is scrubbed through ``scrub`` as ``bundle`` does."""

    def js(obj: Any) -> bytes:
        return json.dumps(obj).encode()

    with gzip.open(path, "wb", compresslevel=6) as gz:
        if result is None:
            gz.write(js(bundle(meta, None, names)))
            return
        paths = result.get("raw_capture_path") or {}
        head = bundle(meta, {**result, "raw_capture_path": {}}, names)
        head.pop("chips")
        audio_start = head.pop("audio_start")
        ids = [k.encode() for i in names for k in (i, i[:12])]
        gz.write(js(head)[:-1] + b', "chips": {')
        sep = b""
        for dev, name in names.items():
            short = dev[:12]
            if short not in paths:
                continue
            raw = Path(paths[short]).read_bytes()
            if not (raw.startswith(b"{") and raw.endswith(b"}")):
                raise ValueError(f"{paths[short]} is not a whole raw capture")
            if any(k in raw for k in ids):
                raw = js(scrub(json.loads(raw), names))
            score = scrub((result.get("scores") or {}).get(short), names)
            gz.write(sep + js(name) + b': {"capture": ')
            gz.write(raw)
            del raw  # before the next chip's is read: one capture in memory at a time
            gz.write(b', "score": ' + js(score) + b"}")
            sep = b", "
        gz.write(b'}, "audio_start": ' + js(audio_start) + b"}")


@durable.step
async def publish(
    job_id: str, n: int, meta: dict[str, Any], result: dict[str, Any] | None
) -> dict[str, Any]:
    """One unit's captures to the job's release (gzipped JSON). {asset} or {error}."""
    names = _platforms(meta["device_ids"])
    tag = release_tag(job_id)
    name = asset_name(n, meta["unit"])
    err = await asyncio.to_thread(
        _ensure_release,
        tag,
        "Raw captures of the box's pattern lock measurement (blinky-server "
        "testing/pattern_lock.py).",
    )
    if err:
        log.warning("pattern lock: %s not published: %s", name, err)
        return {"error": err}
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / name
        await asyncio.to_thread(write_bundle, path, meta, result, names)
        size = path.stat().st_size
        r = await asyncio.to_thread(
            _gh, "release", "upload", tag, str(path), "-R", RELEASE_REPO, "--clobber"
        )
    if r.returncode != 0:
        err = f"gh release upload: {(r.stderr or r.stdout).strip()[-500:]}"
        log.warning("pattern lock: %s not published: %s", name, err)
        return {"error": err}
    return {"asset": name, "bytes": size}


def _meta(
    req: dict[str, Any], p: dict[str, Any], unit: dict[str, Any], version: str | None
) -> dict[str, Any]:
    t = p["tracks"][unit["track"]]
    if "config" in unit:
        row: dict[str, Any] = {"config": unit["config"], "settings": unit["settings"]}
    else:
        row = {
            "variant_name": VARIANTS.get(unit["variant"]),
            **({"mem_bias": unit["mem_bias"]} if "mem_bias" in unit else {}),
        }
    return {
        "job": str(DBOS.workflow_id),
        "sha": req["sha"],
        "version": version,
        "unit": unit,
        **row,
        **({"shadow": True} if req.get("shadow") else {}),
        "seek_s": t["seek"],
        "manifest_seek_s": t["manifest_seek"],
        "duration_ms": t["duration_ms"],
        "track_s": t["track_s"],
        "device_ids": list(p["devices"]),
    }


# The jobs with a unit recording now (box_mode: a switch to dev waits for the unit to end, so a
# dev deploy can't reflash a chip mid-run; it never cancels the job, which yields between units).
_recording: set[str] = set()


def recording() -> list[str]:
    return sorted(_recording)


@durable.step
async def held() -> bool:
    """The box went to dev (or is switching) since the unit's turn: give the unit back."""
    return box_mode.holds_queue()


async def _unit(
    req: dict[str, Any], p: dict[str, Any], n: int, unit: dict[str, Any], version: str | None
) -> dict[str, Any]:
    """One run of one track, variant and repeat: {version, result} (result None: the playback
    failed), {held} (the box went to dev after the turn: nothing ran), or {error}."""
    job_id = str(DBOS.workflow_id)
    devices = p["devices"]
    result: dict[str, Any] | None = None
    async with reserve(devices):
        # Marked first, then checked: a switch to dev before the mark is seen here, one after it
        # waits in ``switching`` for this unit (box_mode._holding).
        _recording.add(job_id)
        try:
            if await held():
                return {"held": True}
            fw = await firmware(req["sha"], devices, version, req.get("source", "staging"))
            if "error" in fw:
                return {"error": fw["error"]}
            version = fw["version"]
            track = p["tracks"][unit["track"]]
            if "config" in unit:
                return await _config_unit(req, devices, n, unit, track, version)
            bias = unit.get("mem_bias")
            shadow = bool(req.get("shadow"))
            sets = [f"set plvariant {unit['variant']}"]
            if bias is not None:
                sets.append(f"set plmembias {bias}")
            if shadow:
                sets.append("set plshadow 1")
            async with session(
                devices, sets, reserved=True, purpose="the pattern lock measurement"
            ):
                v = await variant(devices, unit["variant"], bias, shadow)
                if v["ok"]:
                    # Run number n, the unit's (its asset's NNN): the raw capture's file name
                    # (test-raw/<job>/<track>-<n>-<chip>.json) is then the unit's own, where
                    # unit["run"] repeats across the variants and each would replace the last.
                    result = await validation_run(
                        devices, track, n, track["duration_ms"], 0.0, True
                    )
            # ``or``: steps recorded by a server from before the clip counts (a resumed job)
            clip = clipped(v.get("clip") or {}, await restore(devices) or {})
        finally:
            _recording.discard(job_id)
    if not v["ok"]:
        if shadow:
            return {
                "error": f"{v['got']} after {sets}: does {version} carry the pattern lock's "
                "shadow record (plshadow)?"
            }
        if bias is not None:
            return {
                "error": f"[plVariant, plMemBias] {v['got']} after {sets}: does {version} "
                "carry K_mem's plmembias setting?"
            }
        return {
            "error": f"plVariant {v['got']} after set plvariant {unit['variant']}: "
            f"does {version} carry the pattern lock signal (blinky-firmware#443)?"
        }
    return {
        "version": version,
        "result": result,
        "variant_retries": v.get("retries", {}),
        "clipped": clip,
    }


async def _config_unit(
    req: dict[str, Any],
    devices: list[str],
    n: int,
    unit: dict[str, Any],
    track: dict[str, Any],
    version: str | None,
) -> dict[str, Any]:
    """``_unit``'s body for a config row (inside its reserve, on the build of ``sha``): every
    config checked against the chips' registry, the session with the row's sets, each read back
    (and a ``plvariant`` in ``json info``, ``variant``), the run, then the defaults read back
    after the restore. {version, result, ...} or {error}."""
    chk = await check_settings(devices, shadowed(req["configs"], bool(req.get("shadow"))) or [])
    if "error" in chk:
        return {"error": f"{chk['error']} (build {version})"}
    settings = unit["settings"]
    sets = config_sets(settings)
    result: dict[str, Any] | None = None
    async with session(devices, sets, reserved=True, purpose="the pattern lock measurement"):
        a = await applied(devices, settings)
        if a["ok"] and "plvariant" in settings:
            # The registry holds the set at once; the signal applies it at its next cycle
            # report: waited for in ``json info``, as for a variant row.
            v = await variant(devices, int(settings["plvariant"]), settings.get("plmembias"))
            if not v["ok"]:
                a = {**a, "ok": False, "off": {"json info": v["got"]}}
        if a["ok"]:
            # The config's name in the raw capture's file name (test-raw/<job>/
            # <track>-<n>-<config>-<chip>.json): n is the unit's, as for a variant row.
            result = await validation_run(
                devices, track, n, track["duration_ms"], 0.0, True, unit["config"]
            )
    clip = clipped(a.get("clip") or {}, await restore(devices) or {})
    defaults = {
        k: {s: v for s, v in d.items() if s in settings} for k, d in chk["defaults"].items()
    }
    back = await restored(devices, defaults)
    if not a["ok"]:
        return {"error": f"{unit['config']}: settings read back {a['off']} after {sets}"}
    if not back["ok"]:
        return {
            "error": f"{unit['config']}: not back at the defaults after restore_runtime_settings: "
            f"{back['off']} (want {defaults})"
        }
    return {
        "version": version,
        "result": result,
        **({"setting_retries": a["retries"]} if a["retries"] else {}),
        "clipped": clip,
    }


@durable.workflow("test.pattern-lock")
async def pattern_lock(req: dict[str, Any]) -> dict[str, Any]:
    """req: sha, source (staging, the default, or gh_dev_build), device_ids, track_dir, track_names (None: every complete review), variants,
    mem_biases (K_mem's biases, one row each; None: the default), or configs ([{name,
    settings}], one row each, instead of the variants), runs, min_s, publish (True; False keeps
    the captures on the box only), shadow (False; True: set plshadow 1, every capture carries the
    shadow record)."""
    p = await plan(req)
    if "error" in p:
        return {"status": "error", "message": p["error"]}
    job_id = str(DBOS.workflow_id)
    units = p["units"]
    version: str | None = None
    done: list[dict[str, Any]] = []
    unpublished: list[tuple[dict[str, Any], int, dict[str, Any], dict[str, Any] | None]] = []
    for n, unit in enumerate(units, 1):
        label = f"{unit['track']} {row_name(unit)} run {unit['run']}"
        tries = downloads = 0
        while True:
            await turn(f"{n}/{len(units)} ({label})")
            jobs.report(100 * (n - 1) // len(units), f"{n}/{len(units)}: {label}")
            try:
                r = await _unit(req, p, n, unit, version)
            except audio_player.SpeakerError as e:
                tries += 1
                r = await speaker_failed(e, tries)
            except BuildDownloadError as e:
                r, downloads = await download_failed(e, downloads)
            if "held" not in r:
                break
        if "error" in r:
            return {"status": "error", "message": r["error"], "units": done}
        version, result = r["version"], r["result"]
        retried = r.get("variant_retries") or {}
        entry: dict[str, Any] = {
            **unit,
            "played": result is not None,
            **({"variant_retries": retried} if retried else {}),
            "clipped": r.get("clipped") or {},
            "raw": sorted(((result or {}).get("raw_capture_path") or {}).values()),
        }
        if "config" in unit:
            if r.get("setting_retries"):
                entry["setting_retries"] = r["setting_retries"]
            entry["scores"] = row_scores(result)
        if req.get("publish", True):
            meta = {**_meta(req, p, unit, version), "clipped": entry["clipped"]}
            entry["publish"] = await publish(job_id, n, meta, result)
            if "error" in entry["publish"]:
                unpublished.append((entry, n, meta, result))
        done.append(entry)
    for entry, n, meta, result in unpublished:
        entry["publish"] = await publish(job_id, n, meta, result)
    out: dict[str, Any] = {
        "status": "ok",
        "sha": req["sha"],
        "version": version,
        "units": done,
        "release": f"{RELEASE_REPO} {release_tag(job_id)}" if req.get("publish", True) else None,
    }
    if req.get("configs"):
        out["rows"] = config_summary(done)
    jobs.report(100, "done")
    return out
