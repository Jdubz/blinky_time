"""REST endpoints for test orchestration.

All test endpoints return a job_id immediately. Each test runs as a durable workflow
(``testing/workflows.py``, #325) that survives a server restart: poll GET /api/test/jobs/{id}
for progress and results. While the server is restarting, submissions answer 503.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StrictBool, StrictFloat, StrictInt, model_validator

from ..testing.audio_lock import is_audio_locked, release_audio_lock
from ..testing.tracks import discover_tracks
from ..work import durable, jobs
from .deps import assert_test_box_rules, get_fleet, require_api_key

router = APIRouter(prefix="/test", tags=["testing"])


async def _submit(fn: Any, *args: Any) -> dict[str, Any]:
    """Start a durable test job; 503 (with Retry-After) while the server drains for a restart."""
    try:
        job_id = await durable.submit(fn, *args)
    except durable.Draining as e:
        raise HTTPException(503, str(e), headers={"Retry-After": "30"}) from e
    except durable.NotRunning as e:
        raise HTTPException(503, str(e)) from e
    return {"job_id": job_id, "status": "submitted"}


def _check_commands(
    commands: list[str] | None, per_device: dict[str, list[str]] | None = None
) -> None:
    """A test job's command lists follow the command routes' test-box rules: one line each, and
    no box-only command (``leds``) off the box (deps.assert_test_box_rules)."""
    test_box = get_fleet().staging_enabled
    for cmd in [*(commands or []), *(c for cmds in (per_device or {}).values() for c in cmds)]:
        assert_test_box_rules(cmd, test_box=test_box)


# ── Request Models ──


class ValidateRequest(BaseModel):
    device_ids: list[str] = Field(..., min_length=1)
    track_dir: str = Field(..., description="Directory with audio + .beats.json files")
    track_names: list[str] | None = None
    duration_ms: float = 35000
    seek_sec: float | None = None
    settle_ms: float = 0
    num_runs: int = Field(1, ge=1, le=10)
    commands: list[str] | None = None
    per_device_commands: dict[str, list[str]] | None = None
    # When true, the per-device score JSON also carries the raw capture
    # (signal_frames + transients) needed for gate (b) TP-vs-FP analysis.
    # Adds ~20-50 KB per device per track to the result payload -- don't
    # enable for routine validation runs. See ml-training/analysis/run_gate_b.py.
    persist_raw: bool = False
    # On the test box, the chips are lit for every run (testing/leds.py). True: the run needs
    # the light (a camera review), so it fails if a chip can't be lit (firmware without
    # `leds`) instead of going on dark.
    needs_light: bool = False


class StagingSuiteRequest(BaseModel):
    sha: str = Field(..., pattern=r"^[0-9a-f]{40}$", description="The staging commit (full sha).")
    device_ids: list[str] = Field(..., min_length=1, description="Explicit TEST device IDs.")
    track_dir: str = Field(..., description="The validation corpus (corpus/edm)")
    track_names: list[str] | None = None
    limits: dict[str, float] | None = None
    build_of: str | None = Field(
        None,
        pattern=r"^[0-9a-f]{40}$",
        description="The PR head whose tree this commit has (the same firmware build): the "
        "strict rules' readiness counts the two as one build",
    )
    release: str | None = Field(
        None,
        pattern=r"^b\d+$",
        description="A stable release (b217): the suite on it instead of the staging build, "
        "``sha`` its commit; the stable proposals' baseline (docs/DEV_LOOP.md)",
    )


class HardwareChecksRequest(BaseModel):
    sha: str = Field(..., pattern=r"^[0-9a-f]{40}$", description="The commit (full sha).")
    device_ids: list[str] = Field(..., min_length=1, description="Explicit TEST device IDs.")
    source: Literal["dev_build", "staging", "gh_dev_build"] = Field(
        ...,
        description="dev_build: a build-service build (a PR head); staging: its artifact; "
        "gh_dev_build: the commit's dev-build.yml artifact, built on GitHub when the build "
        "service can't be reached",
    )
    build_id: str | None = Field(None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    pr: int | None = Field(None, ge=1, description="The PR's number (display only)")
    runner: Literal["pr", "staging"] | None = Field(
        None, description="who submits it (box queue): default pr for a dev build, else staging"
    )

    @model_validator(mode="after")
    def _build(self) -> HardwareChecksRequest:
        if self.source == "dev_build" and not self.build_id:
            raise ValueError("a dev_build source names its build_id")
        return self


class PatternLockConfig(BaseModel):
    name: str = Field(..., description="The row's name: in file and asset names")
    settings: dict[str, StrictBool | StrictInt | StrictFloat] = Field(
        ..., description="set <name> <value>, after restore_runtime_settings ({} : the defaults)"
    )


class PatternLockRequest(BaseModel):
    sha: str = Field(
        ..., pattern=r"^[0-9a-f]{40}$", description="The commit whose build is measured."
    )
    source: Literal["staging", "gh_dev_build"] = Field(
        "staging",
        description="staging: the staging commit's artifact; gh_dev_build: a branch commit's "
        "dev-build.yml artifact, to measure a change before it merges",
    )
    device_ids: list[str] = Field(..., min_length=1, description="Explicit TEST device IDs.")
    track_dir: str = Field(..., description="The validation corpus (corpus/edm)")
    track_names: list[str] | None = Field(
        None, description="Default: every complete human drum review (drums_human)"
    )
    variants: list[int] = Field([0, 1, 2, 3], min_length=1, description="set plvariant N")
    mem_biases: list[int] | None = Field(
        None,
        description="K_mem's certainty biases (set plmembias), one row each; only with variant 6 "
        "(K_mem). Default: the firmware's 7",
    )
    configs: list[PatternLockConfig] | None = Field(
        None,
        description="Instead of variants/mem_biases: one row per config, its runtime settings "
        "set after the reset (testing/pattern_lock.py, Configs)",
    )
    runs: int = Field(2, ge=1, le=10)
    min_s: float = Field(90.0, ge=10.0, description="A run's least length (s)")
    publish: bool = Field(True, description="Captures to blinky_time's release; CI scores them")
    shadow: bool = Field(
        False,
        description="set plshadow 1 for every run: each capture carries the pattern lock's shadow "
        "record (pls: every expert's prediction and the lock's events per cycle; blinky-firmware "
        "plan 5.3h), for its C++ replay (chip_pl --shadow)",
    )

    @model_validator(mode="after")
    def _variants(self) -> PatternLockRequest:
        from ..testing.pattern_lock import MEM_BIAS_MAX, MEM_VARIANT, VARIANTS

        if self.configs is not None:
            self._check_configs()
            return self

        bad = sorted(set(self.variants) - set(VARIANTS))
        if bad or len(set(self.variants)) != len(self.variants):
            raise ValueError(f"variants must be distinct, of {sorted(VARIANTS)}: {self.variants}")
        if self.mem_biases is not None:
            b = self.mem_biases
            if MEM_VARIANT not in self.variants:
                raise ValueError(f"mem_biases need variant {MEM_VARIANT} (K_mem) in variants")
            if not b or len(set(b)) != len(b) or any(not 0 <= x <= MEM_BIAS_MAX for x in b):
                raise ValueError(f"mem_biases must be distinct, 0-{MEM_BIAS_MAX}: {b}")
        return self

    def _check_configs(self) -> None:
        """The configs' checks before any chip is asked (pattern_lock.refused_setting); each
        unit checks them against the chips' registry too (pattern_lock.check_settings)."""
        from ..testing import pattern_lock as pl

        both = {"variants", "mem_biases"} & self.model_fields_set
        if both:
            raise ValueError(f"configs replace variants and mem_biases: drop {sorted(both)}")
        cs = self.configs or []
        if not cs:
            raise ValueError("configs is empty")
        if len(cs) > pl.MAX_CONFIGS:
            raise ValueError(f"at most {pl.MAX_CONFIGS} configs: {len(cs)}")
        seen: set[str] = set()
        for c in cs:
            if not pl.CONFIG_NAME.match(c.name):
                raise ValueError(f"config name {c.name!r} must match {pl.CONFIG_NAME.pattern}")
            if c.name.lower() in seen:
                raise ValueError(f"config name {c.name!r} is used twice")
            seen.add(c.name.lower())
            if len(c.settings) > pl.MAX_CONFIG_SETTINGS:
                raise ValueError(f"{c.name}: at most {pl.MAX_CONFIG_SETTINGS} settings")
            for k, v in c.settings.items():
                why = pl.refused_setting(k) or pl.check_value(v)
                if why:
                    raise ValueError(f"{c.name}: {k}: {why}")


class PcmCaptureRequest(BaseModel):
    sha: str = Field(
        ..., pattern=r"^[0-9a-f]{40}$", description="The commit whose build records (`stream pcm`)."
    )
    source: Literal["staging", "gh_dev_build"] = "staging"
    device_ids: list[str] = Field(..., min_length=1, description="Explicit TEST device IDs.")
    track_dir: str = Field(..., description="The validation corpus (corpus/edm)")
    track_names: list[str] | None = Field(
        None, description="Default: every complete human drum review (drums_human)"
    )
    min_s: float = Field(90.0, ge=10.0, description="A capture's least length (s)")


class ParamSweepRequest(BaseModel):
    device_ids: list[str] = Field(..., min_length=1)
    param_name: str = Field(..., min_length=1)
    values: list[float] = Field(..., min_length=1)
    track_dir: str
    track_names: list[str] | None = None
    duration_ms: float = 35000
    settle_ms: float = 12000
    num_runs: int = Field(1, ge=1, le=10)
    commands: list[str] | None = None


class TuneThresholdRequest(BaseModel):
    device_id: str = Field(..., min_length=1)
    param_name: str = Field("odfgate", min_length=1)
    low: float = 0.05
    high: float = 0.80
    track_dir: str = Field(..., description="Directory with audio + .beats.json files")
    track_names: list[str] | None = None
    duration_ms: float = 35000
    settle_ms: float = 12000
    max_steps: int = Field(
        8,
        ge=4,
        le=20,
        description="Step budget: ~60% coarse sweep, ~40% refinement. Actual evals may be slightly higher.",
    )
    # The drum metrics are the primary score (#294, CLAUDE.md); onsetF1 counts hats and other
    # non-targets, so tuning on it can trade kicks for hats.
    target_metric: str = "drumF"
    commands: list[str] | None = None

    @model_validator(mode="after")
    def _check_low_lt_high(self) -> TuneThresholdRequest:
        if self.low >= self.high:
            msg = f"low ({self.low}) must be less than high ({self.high})"
            raise ValueError(msg)
        return self


class NnCaptureRequest(BaseModel):
    duration_ms: float = Field(30000, ge=1000, le=300000)
    output_path: str | None = None


# ── Test Endpoints ──


@router.post("/validate")
async def validate(body: ValidateRequest) -> dict[str, Any]:
    """Run validation suite — play tracks, score onset + PLP metrics.

    Returns immediately with a job_id. Poll /test/jobs/{id} for results.
    """
    _check_commands(body.commands, body.per_device_commands)
    from ..testing.workflows import validate as wf

    return await _submit(wf, body.model_dump())


@router.post("/staging", dependencies=[Depends(require_api_key)])
async def staging(body: StagingSuiteRequest) -> dict[str, Any]:
    """The staging hardware suite (#349, testing/staging.py): deploy the staging build of
    ``sha`` to the test devices, then health, music, beat pace, validation and timing. With
    ``release``, the same suite on that stable release (the stable proposals' baseline).

    Refused unless the server runs with --staging (the test box). Returns a job_id; poll
    /test/jobs/{id}. The result is the report, ``passed`` its verdict.
    """
    from ..firmware import deploy_pipeline
    from ..testing.staging import DEFAULTS, staging_suite

    if not get_fleet().staging_enabled:
        raise HTTPException(
            403, "staging runs are off on this server (start it with --staging: the test box)"
        )
    unknown = sorted(set(body.limits or {}) - set(DEFAULTS))
    if unknown:
        raise HTTPException(422, f"unknown limits: {unknown}")
    if body.release and body.build_of:
        raise HTTPException(422, "a stable release run has no build_of")
    from ..testing import box_mode
    from . import routes_dev, routes_firmware

    # One deploy-bearing job at a time, the suite included (routes_firmware._deploy_active):
    # the same lock makes the check and the submit one step.
    async with routes_firmware._deploy_lock:
        if box_mode.holds_queue():
            # The runner holds back in dev mode (docs/DEV_LOOP.md); this closes the race of a
            # runner that read the mode just before a switch. Retried on its next pass.
            raise HTTPException(409, "the box is in dev mode: staging suites wait for queue mode")
        if await routes_firmware._deploy_active():
            raise HTTPException(409, "A deploy or staging suite is already running")
        try:
            devices = deploy_pipeline.resolve_targets(get_fleet(), body.device_ids)
            deploy_pipeline.require_test_devices(get_fleet(), devices)
        except deploy_pipeline.DeployError as e:
            raise HTTPException(400, str(e)) from e
        # The suite starts with a deploy: a flash, so a reset (a dev flash just before the box
        # went back to queue mode, or checks cancelled mid-flash, may be seconds old).
        routes_dev.require_reset_gap(devices)
        # The resolved devices' full ids, not the request's (a unique prefix resolves too): the
        # suite's alert ledger and per-device results match ids exactly.
        return await _submit(
            staging_suite, {**body.model_dump(), "device_ids": [d.id for d in devices]}
        )


@router.post("/hardware-checks", dependencies=[Depends(require_api_key)])
async def hardware_checks(body: HardwareChecksRequest) -> dict[str, Any]:
    """The hardware checks (testing/hardware_checks.py; docs/TEST_BOX.md): deploy the commit's
    build (a build-service build of a PR head, its GitHub dev build when the build service can't
    be reached, or staging's artifact) to the test chips, then
    the blocking yes/no checks in order: upload, lights, audio, response, interfaces. Queue mode
    only, on a server started with --staging; the deploy lock and the 60 s rule between resets
    as /dev/deploy. Returns a job_id; poll /test/jobs/{id}. The result's ``passed`` is the
    verdict; ``rig_error`` set means no verdict (a rig fault: try again)."""
    import asyncio

    from ..firmware import build_service, deploy_pipeline
    from ..testing import box_mode
    from ..testing.hardware_checks import hardware_checks as wf
    from . import routes_dev, routes_firmware

    if not get_fleet().staging_enabled:
        raise HTTPException(
            403, "hardware checks are off on this server (start it with --staging: the test box)"
        )
    dev_mode = "the box is in dev mode: hardware checks wait for queue mode"
    if box_mode.holds_queue():
        raise HTTPException(409, dev_mode)
    source: dict[str, Any] = {"kind": body.source, "sha": body.sha}
    if body.source == "dev_build":
        if build_service.config() is None:
            raise HTTPException(503, build_service.disabled_reason())
        try:
            rec = await asyncio.to_thread(build_service.build, str(body.build_id))
        except build_service.BuildServiceError as e:
            if e.code == 404:
                # Pruned or lost by the service: the runner builds the head again (410, not a
                # 5xx it would retry with the same id forever).
                raise HTTPException(410, f"the build service has no build {body.build_id}") from e
            raise HTTPException(502, str(e)) from e
        if rec.get("sha") != body.sha:
            raise HTTPException(400, f"build {body.build_id} is not of {body.sha[:12]}")
        if rec.get("state") != "done":
            raise HTTPException(409, f"build {body.build_id} is {rec.get('state')!r}, not done")
        source["build_id"] = body.build_id
    async with routes_firmware._deploy_lock:
        if box_mode.holds_queue():
            # Again under the lock, as the staging route: a switch to dev may have won it.
            raise HTTPException(409, dev_mode)
        if await routes_firmware._deploy_active():
            raise HTTPException(409, "A deploy or hardware test is already running")
        try:
            devices = deploy_pipeline.resolve_targets(get_fleet(), body.device_ids)
            deploy_pipeline.require_test_devices(get_fleet(), devices)
        except deploy_pipeline.DeployError as e:
            raise HTTPException(400, str(e)) from e
        routes_dev.require_reset_gap(devices)
        req: dict[str, Any] = {
            "sha": body.sha,
            "device_ids": [d.id for d in devices],  # full ids, as the staging suite
            "source": source,
            "pr": body.pr,
            "runner": body.runner or ("pr" if body.source != "staging" else "staging"),
        }
        return await _submit(wf, req)


@router.post("/pattern-lock", dependencies=[Depends(require_api_key)])
async def pattern_lock(body: PatternLockRequest) -> dict[str, Any]:
    """The pattern lock signal measured on the box's chips (testing/pattern_lock.py): every
    complete review under each variant (or each of ``configs``: runtime settings per row),
    ``runs`` times, each run's raw capture published for blinky-firmware's C++ scorer. It yields to the hardware runners before every run and puts
    the build of ``sha`` (``source``) back on a chip that runs anything else. The box only (--staging).
    Returns a job_id; poll /test/jobs/{id}."""
    from ..firmware import deploy_pipeline
    from ..testing.pattern_lock import pattern_lock as wf

    if not get_fleet().staging_enabled:
        raise HTTPException(
            403, "the pattern lock measurement runs on the test box only (--staging)"
        )
    try:
        devices = deploy_pipeline.resolve_targets(get_fleet(), body.device_ids)
        deploy_pipeline.require_test_devices(get_fleet(), devices)
    except deploy_pipeline.DeployError as e:
        raise HTTPException(400, str(e)) from e
    req = {**body.model_dump(), "device_ids": [d.id for d in devices]}
    if not body.shadow:
        del req["shadow"]  # the request of before the shadow record, unchanged
    if body.configs is None:
        del req["configs"]  # the request of before configs, unchanged
    else:
        del req["variants"], req["mem_biases"]
    return await _submit(wf, req)


@router.post("/capture-pcm", dependencies=[Depends(require_api_key)])
async def capture_pcm(body: PcmCaptureRequest) -> dict[str, Any]:
    """What the box's chips hear (testing/pcm_capture.py): each track once, each chip's raw mic
    samples to a WAV in the server's data dir, never published. It shares the box as the pattern
    lock measurement does. The box only (--staging). Returns a job_id; poll /test/jobs/{id}."""
    from ..firmware import deploy_pipeline
    from ..testing.pcm_capture import capture_pcm as wf

    if not get_fleet().staging_enabled:
        raise HTTPException(403, "mic captures run on the test box only (--staging)")
    try:
        devices = deploy_pipeline.resolve_targets(get_fleet(), body.device_ids)
        deploy_pipeline.require_test_devices(get_fleet(), devices)
    except deploy_pipeline.DeployError as e:
        raise HTTPException(400, str(e)) from e
    return await _submit(wf, {**body.model_dump(), "device_ids": [d.id for d in devices]})


@router.delete("/hardware-checks/{job_id}", dependencies=[Depends(require_api_key)])
async def cancel_hardware_checks(job_id: str) -> dict[str, Any]:
    """Cancel hardware checks (their PR was closed, merged or superseded). They stop at the next
    step boundary (a flash in flight finishes); the LEDs go dark and the lock is released as
    on any other end. Only hardware-checks jobs: nothing else is cancelled here."""
    from dbos import DBOS

    from ..testing.workflows import TEST_JOBS

    _require_store()
    job = await jobs.get(TEST_JOBS, job_id)
    if not job or job["kind"] != "hardware-checks":
        raise HTTPException(404, f"no hardware-checks job {job_id}")
    if job["status"] in ("complete", "error", "cancelled"):
        return {"job_id": job_id, "status": job["status"]}
    await DBOS.cancel_workflow_async(job_id)
    return {"job_id": job_id, "status": "cancelled"}


@router.post("/param-sweep")
async def param_sweep(body: ParamSweepRequest) -> dict[str, Any]:
    """Run multi-device parameter sweep.

    Returns immediately with a job_id. Poll /test/jobs/{id} for results.
    """
    _check_commands(body.commands)
    from ..testing.workflows import param_sweep as wf

    return await _submit(wf, body.model_dump())


@router.post("/tune-threshold")
async def tune_threshold(body: TuneThresholdRequest) -> dict[str, Any]:
    """Binary search for optimal onset threshold using real music.

    Returns immediately with a job_id. Poll /test/jobs/{id} for results.
    """
    _check_commands(body.commands)
    from ..testing.workflows import tune_threshold as wf

    return await _submit(wf, body.model_dump())


# ── NN Capture ──


@router.post("/capture-nn/{device_id}")
async def capture_nn(device_id: str, body: NnCaptureRequest) -> dict[str, Any]:
    """Capture NN diagnostic stream (mel bands + onset activation).

    Enables firmware `stream nn` mode, captures frames for the specified
    duration, saves JSONL output. Used for offline mel feature parity
    validation and NN inference verification.

    Returns immediately with a job_id. Poll /test/jobs/{id} for results.
    """
    from pathlib import Path

    fleet = get_fleet()
    device = fleet.get_device(device_id)
    if not device:
        raise HTTPException(404, f"Device not found: {device_id}")

    from ..device.device import DeviceState

    if device.state != DeviceState.CONNECTED:
        raise HTTPException(409, f"Device not connected (state={device.state.value})")

    import re
    import uuid

    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", device_id[:12])
    output = body.output_path or f"/tmp/nn-capture-{safe_id}-{uuid.uuid4().hex[:8]}.jsonl"

    # Validate output path is under /tmp or home directory
    resolved = Path(output).resolve()
    allowed = [Path.home(), Path("/tmp")]
    if not any(resolved.is_relative_to(d) for d in allowed):
        raise HTTPException(
            400, f"Output path must be under /tmp or home directory, got: {resolved}"
        )

    from ..testing.workflows import capture_nn as wf

    return await _submit(wf, device_id, body.duration_ms, output)


# ── Job Management ──


def _require_store() -> None:
    if not durable.launched():
        raise HTTPException(503, "the durable work store isn't running")


@router.get("/strict-rules")
async def strict_rules_status() -> dict[str, Any]:
    """The strict rules (testing/strict_rules.py): the table (each rule's threshold, mode and
    the blinky-firmware issues it waits on), and each rule's readiness: how many distinct
    firmware builds in a row it has passed on, and whether that makes it ready to block."""
    import asyncio

    from ..testing import strict_rules

    return {
        "rules": strict_rules.table(),
        "ready_after": strict_rules.READY_AFTER,
        "readiness": await asyncio.to_thread(strict_rules.readiness),
    }


@router.get("/jobs")
async def list_jobs() -> list[dict[str, Any]]:
    """List recent test jobs."""
    _require_store()
    from ..testing.workflows import TEST_JOBS

    return await jobs.list_recent(TEST_JOBS)


@router.get("/jobs/{job_id}")
async def get_job(job_id: str) -> dict[str, Any]:
    """Get status/progress/result for a test job. A finished validation job's raw captures are
    inlined (``workflows.inline_raw``), read off the event loop; every other job names its
    captures' files (``raw_capture_path``)."""
    _require_store()
    from ..testing.workflows import TEST_JOBS, inline_raw

    job = await jobs.get(TEST_JOBS, job_id)
    if not job:
        raise HTTPException(404, f"Job not found: {job_id}")
    return await asyncio.to_thread(inline_raw, job)


# ── Track Discovery ──


@router.get("/tracks")
async def list_tracks(directory: str) -> list[dict[str, str]]:
    """Discover available test tracks in a directory.

    Directory must be under the user's home or /tmp to prevent traversal.
    """
    from pathlib import Path

    resolved = Path(directory).resolve()
    allowed = [Path.home(), Path("/tmp")]
    if not any(resolved.is_relative_to(d) for d in allowed):
        raise HTTPException(400, f"Directory not in allowed path: {resolved}")
    try:
        return discover_tracks(directory)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e)) from e


# ── Audio Lock ──


@router.get("/audio-lock")
async def check_audio_lock() -> dict[str, Any]:
    """Check audio lock status."""
    locked, info = is_audio_locked()
    return {"locked": locked, "holder": info}


@router.delete("/audio-lock")
async def force_release_audio_lock() -> dict[str, Any]:
    """Release a stuck audio lock.

    Removes it when it is stale, judged as ``is_audio_locked`` judges it: its holder process
    is dead, or the file is empty or unparsable (a job that died mid-write) and no player is
    running. A live holder, or an unreadable lock while a player runs, gets a warning instead,
    to avoid corrupting an in-progress audio playback.
    """
    release_audio_lock()  # Release if this process holds it
    locked, info = is_audio_locked()  # removes a stale lock
    if not locked:
        return {"status": "released"}
    if info and "unreadable" in info:
        message = f"Lock file unreadable ({info['unreadable']}) and a player is running"
    else:
        message = f"Lock held by live process PID {info.get('pid') if info else '?'}"
    return {"status": "warning", "message": message, "holder": info}
