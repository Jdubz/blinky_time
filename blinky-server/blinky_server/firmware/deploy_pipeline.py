"""Server-side fleet deploy: the same hardened pipeline as scripts/deploy.sh.

The rule this enforces isn't "only deploy.sh may deploy". It's "every
deploy runs deploy.sh's safety mechanisms" (CLAUDE.md, Upload Safety). Each
step below reuses the module deploy.sh relies on, and none can be skipped:

1. Firmware: ``hosttools/firmware_release.py download`` (blinky-server's release client; the
   exact command and JSON contract deploy.sh uses): a STABLE release only, every asset checked
   against the release manifest's sha256. The release's hex/UF2 passed the
   strict safety validators when it was packaged. Never a local build (#269).
2. Store it as the server's current firmware (the same storage
   /api/fleet/upload writes, so auto-recovery and /api/fleet/firmware see it).
3. Targets: an explicit list, or "all" = every nRF52840 that is connected or
   present (deploy.sh's rule). Unknown or unflashable IDs fail loudly.
   /api/fleet/flash uses the same resolver. An explicit list may name an ESP32-S3 (the
   test box's): it takes the build's ESP32-S3 image (``esp32s3`` in the release client's
   answer), stored beside the hex as its companion (images.link), and every chip gets its
   own platform's image (fleet_workflows.flash_one, images.for_platform).
4. Flash through ``FleetManager.flash_fleet`` (the single flash entry point),
   with auto-recovery armed for exactly these targets.
5. ``restore_runtime_settings`` then ``save`` over the fleet channels, judged
   by deploy.sh's rule.
6. Post-deploy assertion (port of deploy.sh step 7): each target in a good
   state; connected ones report exactly the release version and expose the
   audio overrun counters.

Any failed step stops the deploy and is reported with its details.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from ..device.device import DeviceState
from ..device.protocol import json_object_from
from ..paths import hosttools_dir
from ..work import durable
from . import images

log = logging.getLogger(__name__)

# deploy.sh's "all": flashable nRF52840s in range (BLE devices sit at PRESENT).
ALL_STATES = (DeviceState.CONNECTED, DeviceState.PRESENT)
# An explicit list may also name a device stuck in its bootloader.
FLASHABLE_STATES = (DeviceState.CONNECTED, DeviceState.DFU_RECOVERY, DeviceState.PRESENT)
# An explicit list may name these. An ESP32-S3 is reachable through its USB port whatever its
# firmware does, so one in ERROR (not answering) is flashable too.
FLASHABLE_PLATFORMS = ("nrf52840", "esp32s3")
ESP32_FLASHABLE_STATES = (*FLASHABLE_STATES, DeviceState.ERROR, DeviceState.DISCONNECTED)
# deploy.sh LOOP_METRICS_SETTLE_S: let the 5 s fps window close before reading it.
LOOP_METRICS_SETTLE_S = 6.0
RELEASE_DOWNLOAD_TIMEOUT_S = 300.0
# deploy.sh: one json-info retry after a short pause (GATT teardown, connect race).
JSON_INFO_RETRY_S = 2.0
# A deploy resumed by a restart can reach a step before discovery has found its devices again:
# within this long of the server's start, a step waits for them (as fleet_workflows.flash_one).
RESTART_DEVICE_WAIT_S = 120.0


class DeployError(Exception):
    """A deploy step failed. ``step`` names it; the message says why."""

    def __init__(self, step: str, message: str, detail: Any = None) -> None:
        super().__init__(f"{step}: {message}")
        self.step = step
        self.message = message
        self.detail = detail

    def __reduce__(self) -> tuple[Any, ...]:
        # DBOS records a step's exception and raises it again on replay, which needs pickle,
        # and the default reduction would call __init__ with the formatted message only.
        return (DeployError, (self.step, self.message, self.detail))


# ── 1. Firmware: a stable release, downloaded and verified ─────────────


def fetch_stable_release(tag: str | None, out_dir: Path) -> dict[str, Any]:
    """Run ``hosttools/firmware_release.py download`` exactly as deploy.sh does.

    Returns its JSON (tag, stable, hex, uf2, version). Refuses anything that
    isn't a promoted stable release.
    """
    tools = hosttools_dir()
    args = [
        sys.executable,
        str(tools / "firmware_release.py"),
        "download",
        "--out",
        str(out_dir),
    ]
    if tag:
        args += ["--tag", tag]
    try:
        r = subprocess.run(
            args, cwd=tools, capture_output=True, text=True, timeout=RELEASE_DOWNLOAD_TIMEOUT_S
        )
    except subprocess.TimeoutExpired as e:
        raise DeployError(
            "release", f"download timed out after {RELEASE_DOWNLOAD_TIMEOUT_S:.0f}s"
        ) from e
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip().splitlines()
        raise DeployError(
            "release", msg[-1] if msg else f"firmware_release.py exited {r.returncode}"
        )
    try:
        rel: dict[str, Any] = json.loads(r.stdout)
    except json.JSONDecodeError as e:
        raise DeployError(
            "release", f"firmware_release.py printed no JSON: {r.stdout[:200]!r}"
        ) from e
    if rel.get("stable") is not True:
        raise DeployError(
            "release",
            f"{rel.get('tag')} is not a stable release. Fleet deploys install stable releases only; "
            "gate a candidate with blinky-firmware's tools/release_gate.py on a test device (docs/RELEASE_PROCESS.md)",
        )
    for key in ("tag", "hex", "version"):
        if key not in rel:
            raise DeployError("release", f"firmware_release.py output has no {key!r}")
    if not Path(rel["hex"]).is_file():
        raise DeployError("release", f"verified hex missing: {rel['hex']}")
    return rel


def fetch_staging_build(
    sha: str, out_dir: Path, command: str = "download-staging"
) -> dict[str, Any]:
    """Run ``hosttools/firmware_release.py download-staging``: the staging build of commit ``sha``
    (docs/RELEASE_PROCESS.md, "Staging"), verified against its manifest and refused unless it
    is the dev-channel build of exactly that commit, from a successful staging-build.yml run,
    with the commit on staging. Not a release: only test devices take it.

    ``command="download-dev"``: the GitHub dev build of ``sha`` instead (fetch_gh_dev_build)."""
    tools = hosttools_dir()
    what = "staging" if command == "download-staging" else "GitHub dev build"
    args = [
        sys.executable,
        str(tools / "firmware_release.py"),
        command,
        "--sha",
        sha,
        "--out",
        str(out_dir),
    ]
    try:
        r = subprocess.run(
            args, cwd=tools, capture_output=True, text=True, timeout=RELEASE_DOWNLOAD_TIMEOUT_S
        )
    except subprocess.TimeoutExpired as e:
        raise DeployError(
            "release", f"{what} download timed out after {RELEASE_DOWNLOAD_TIMEOUT_S:.0f}s"
        ) from e
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip().splitlines()
        raise DeployError(
            "release", msg[-1] if msg else f"firmware_release.py exited {r.returncode}"
        )
    try:
        rel: dict[str, Any] = json.loads(r.stdout)
    except json.JSONDecodeError as e:
        raise DeployError(
            "release", f"firmware_release.py printed no JSON: {r.stdout[:200]!r}"
        ) from e
    if rel.get("channel") != "dev" or rel.get("stable") is not False or rel.get("sha") != sha:
        raise DeployError("release", f"not the {what} of {sha[:12]}: {rel!r}")
    for key in ("tag", "hex", "version"):
        if key not in rel:
            raise DeployError("release", f"firmware_release.py output has no {key!r}")
    if not Path(rel["hex"]).is_file():
        raise DeployError("release", f"verified hex missing: {rel['hex']}")
    return rel


def fetch_gh_dev_build(sha: str, out_dir: Path) -> dict[str, Any]:
    """``hosttools/firmware_release.py download-dev``: the dev package of commit ``sha`` that
    blinky-firmware's dev-build.yml built on GitHub, the box's fallback when the build service
    can't be reached (docs/DEV_LOOP.md, "GitHub fallback"). The artifact ``dev-firmware-<sha>``,
    refused unless a successful workflow_dispatch run of dev-build.yml in the repo uploaded it,
    then verified as a build-service package is (verify-dev-package). Test devices only."""
    return fetch_staging_build(sha, out_dir, command="download-dev")


def fetch_dev_build(build_id: str, out_dir: Path) -> dict[str, Any]:
    """A build-service dev package (docs/DEV_LOOP.md), fetched and verified as
    fetch_staging_build verifies a staging artifact (firmware/build_service.py: the
    dev-channel manifest of exactly the build's commit, its version, every file's sha256).
    Not a release: only test devices take it."""
    from . import build_service

    try:
        rel = build_service.fetch(build_id, out_dir)
    except build_service.BuildServiceError as e:
        raise DeployError("release", str(e)) from e
    for key in ("tag", "hex", "version", "sha"):
        if key not in rel:
            raise DeployError("release", f"the dev package record has no {key!r}")
    if not Path(rel["hex"]).is_file():
        raise DeployError("release", f"verified hex missing: {rel['hex']}")
    return rel


# ── 3. Targets ──────────────────────────────────────────────────────────


def require_test_devices(fleet: Any, devices: Sequence[Any]) -> None:
    """Staging firmware goes only to the test box's chips.

    The box is the server started with --staging (``fleet.staging_enabled``). Every chip it
    serves is a test chip (a fleet device is never plugged into the box), so it takes staging
    builds on any of them, with no list to keep in sync with the firmware repo's master (that
    list gated its own first test chip: the box could not test the change that listed it).
    Each target must be configured (the suite runs on its layout), or enrolled: a chip with
    its line in the box's ``box_chips.json`` is configured from its entry when it next connects
    (testing/box_config.py), so a new chip whose old firmware can't take its entry is flashed
    first and configured after (the ESP32-S3's first flash, fw#50). Anywhere else, refused.
    """
    from ..testing import box_config

    if not fleet.staging_enabled:
        raise DeployError(
            "targets",
            "staging firmware goes only to the test box's chips (a server started with --staging)",
        )
    unconfigured = [d.id for d in devices if not d.device_type and not _enrolled(box_config, d)]
    if unconfigured:
        raise DeployError(
            "targets",
            f"unconfigured chips: {unconfigured}; enrol them (box_chips.json) or upload a "
            "device config first",
        )


def _enrolled(box_config: Any, device: Any) -> bool:
    chips = box_config.box_chips()
    return bool(chips.get(device.id) or chips.get(getattr(device, "hardware_sn", None) or ""))


def resolve_targets(fleet: Any, device_ids: Sequence[str] | str) -> list[Any]:
    """Resolve an explicit target list, or "all", to devices. Fails loudly.

    "all" = every nRF52840 that is connected or present (deploy.sh). A list
    must name only known, flashable nRF52840s or ESP32-S3s: a typo or a stale ID
    is an error, never silently dropped (the operator would think they deployed
    to N devices and actually deployed to N-1).
    """
    if isinstance(device_ids, str):
        if device_ids != "all":
            raise DeployError(
                "targets", f'device_ids must be a list of IDs or "all", got {device_ids!r}'
            )
        devices = [
            d for d in fleet.get_all_devices() if d.platform == "nrf52840" and d.state in ALL_STATES
        ]
        if not devices:
            raise DeployError("targets", 'no connected or present nRF52840 devices for "all"')
        return devices

    if not device_ids:
        raise DeployError("targets", 'empty device_ids: name the devices, or pass "all"')
    devices, missing, wrong_state = [], [], []
    for device_id in dict.fromkeys(device_ids):  # de-duplicate, keep order
        d = fleet.get_device(device_id)
        if d is None:
            missing.append(device_id)
        elif d.platform not in FLASHABLE_PLATFORMS or d.state not in (
            ESP32_FLASHABLE_STATES if d.platform == "esp32s3" else FLASHABLE_STATES
        ):
            wrong_state.append(f"{device_id}({d.platform},{d.state.value})")
        else:
            devices.append(d)
    if missing or wrong_state:
        raise DeployError(
            "targets",
            "device_ids whitelist had bad entries — "
            f"unknown: {missing or '[]'}, not flashable: {wrong_state or '[]'}",
        )
    return devices


# ── 5. Restore runtime settings + save ─────────────────────────────────


def broadcast_failures(results: dict[str, str]) -> list[str]:
    """deploy.sh's rule for a fleet command's per-source results.

    "OK..." = executed. "skipped: ..." = not directly connected (BLE at
    PRESENT); the broadcaster still delivered it, so informational. Anything
    else is a failure, including a broadcaster that didn't send.
    """
    fails = []
    for source, resp in results.items():
        text = str(resp).strip()
        if text.startswith("OK") or text.startswith("skipped:"):
            continue
        fails.append(f"{source[:12]}: {text.splitlines()[0][:80] if text else '(empty)'}")
    return fails


async def restore_and_save(fleet: Any) -> dict[str, Any]:
    """restore_runtime_settings, then save: deploy.sh step 6."""
    out: dict[str, Any] = {}
    for command in ("restore_runtime_settings", "save"):
        results = await fleet.broadcast(command)
        out[command] = results
        fails = broadcast_failures(results)
        if fails:
            raise DeployError(
                "settings",
                f"{command} did not land on every device: {'; '.join(fails)}",
                detail=out,
            )
    return out


async def _after_restart(ready: Callable[[], bool]) -> None:
    """Within RESTART_DEVICE_WAIT_S of the server's start (durable.since_launch), wait until
    ``ready()``: a resumed deploy's step can run before discovery has reconnected its devices.
    Any other time, return at once: the step judges the devices as they are."""
    while durable.since_launch() < RESTART_DEVICE_WAIT_S and not ready():
        await asyncio.sleep(1)


async def restore_and_save_on(fleet: Any, device_ids: list[str]) -> dict[str, Any]:
    """restore_runtime_settings, then save, on exactly ``device_ids``: a staging deploy
    (#349) touches no device but its targets. Judged per device by deploy.sh's rule."""
    await _after_restart(
        lambda: all(
            (d := fleet.get_device(i)) is not None and d.state == DeviceState.CONNECTED
            for i in device_ids
        )
    )
    out: dict[str, Any] = {}
    for command in ("restore_runtime_settings", "save"):
        results: dict[str, str] = {}
        for device_id in device_ids:
            d = fleet.get_device(device_id)
            try:
                if d is None:
                    raise RuntimeError("gone")
                results[device_id] = await d.protocol.send_command(command, timeout=20.0)
            except Exception as e:
                results[device_id] = f"error: {e}"
        out[command] = results
        fails = broadcast_failures(results)
        if fails:
            raise DeployError(
                "settings",
                f"{command} did not land on every target: {'; '.join(fails)}",
                detail=out,
            )
    return out


# ── 6. Post-deploy assertion ────────────────────────────────────────────


async def _json_info(device: Any) -> dict[str, Any]:
    """``json info`` with one retry after 2 s (deploy.sh)."""
    last: Exception | None = None
    for attempt in range(2):
        try:
            reply = await device.protocol.send_command("json info", timeout=20.0)
            info, others = json_object_from(reply, "version")
            if others:
                log.info("json info %s: firmware lines inside the reply: %r", device.id, others)
            return info
        except Exception as e:
            last = e
            if attempt == 0:
                await asyncio.sleep(JSON_INFO_RETRY_S)
    raise RuntimeError(f"json info unreachable after retry: {last}")


async def assert_post_deploy(
    fleet: Any, target_ids: Sequence[str], expected_version: str
) -> dict[str, Any]:
    """deploy.sh step 7, for the targeted devices only.

    - Gone, or in ERROR / DFU_RECOVERY: fail.
    - Not connected (BLE at PRESENT): OK. The app is advertising, and the
      flash job already verified its version.
    - Connected: ``json info`` must report exactly ``expected_version`` and
      expose the audio overrun counters. Low fps or many overruns are
      warnings, not failures (boot-time stalls are expected).
    """
    rows: dict[str, dict[str, Any]] = {}
    fails: list[str] = []
    for device_id in target_ids:
        short = device_id[:12]
        d = fleet.get_device(device_id)
        if d is None:
            rows[short] = {"ok": False, "reason": "missing (disappeared post-flash)"}
            fails.append(short)
            continue
        if d.state in (DeviceState.ERROR, DeviceState.DFU_RECOVERY):
            rows[short] = {"ok": False, "reason": f"state={d.state.value}"}
            fails.append(short)
            continue
        if d.state != DeviceState.CONNECTED:
            rows[short] = {
                "ok": True,
                "state": d.state.value,
                "note": "version verified by the flash job",
            }
            continue
        try:
            info = await _json_info(d)
        except Exception as e:
            rows[short] = {"ok": False, "reason": str(e)}
            fails.append(short)
            continue
        version = info.get("version")
        overruns = info.get("audioOverruns", -1)
        lost = info.get("audioSamplesLost", -1)
        fps = float(info.get("fps") or 0.0)
        if version != expected_version:
            rows[short] = {"ok": False, "reason": f"version={version} expected={expected_version}"}
            fails.append(short)
            continue
        if overruns is None or lost is None or overruns < 0 or lost < 0:
            rows[short] = {"ok": False, "reason": "missing audio overrun counters in json info"}
            fails.append(short)
            continue
        warn = []
        if fps == 0.0:
            warn.append("fps=0.0 (window unclosed)")
        elif fps < 30:
            warn.append(f"fps={fps:.1f}<30")
        if overruns > 5:
            warn.append(f"overruns={overruns}")
        rows[short] = {
            "ok": True,
            "version": version,
            "fps": fps,
            "overruns": overruns,
            "warn": warn,
        }
    if fails:
        raise DeployError(
            "verify", f"{len(fails)}/{len(target_ids)} device(s) in an unexpected state", rows
        )
    return rows


# ── The pipeline ────────────────────────────────────────────────────────
#
# Each stage that touches the world is a durable step (work/durable.py, #325): run as the
# fleet.deploy workflow (firmware/fleet_workflows.py), a restart resumes the deploy after the
# last finished stage. Outside a workflow (the unit tests) the steps simply run. Each is safe
# to run again: resolving, downloading and storing are idempotent, and restore + save and the
# assertion are what deploy.sh repeats on a re-run.


@durable.step
async def _targets(fleet: Any, device_ids: Sequence[str] | str) -> list[str]:
    return [d.id for d in resolve_targets(fleet, device_ids)]


@durable.step
async def _release(tag: str | None, download_dir: Path) -> dict[str, Any]:
    return await asyncio.to_thread(fetch_stable_release, tag, download_dir)


@durable.step
async def _staging_targets(fleet: Any, device_ids: list[str]) -> list[str]:
    def found() -> bool:
        # Every target known and flashable, and none just registered and not yet read (an
        # ESP32-S3 is flashable before its json info, but require_test_devices needs its config).
        try:
            devices = resolve_targets(fleet, device_ids)
        except DeployError:
            return False
        waiting = (DeviceState.DISCONNECTED, DeviceState.CONNECTING)
        return all(d.state not in waiting or d.device_type for d in devices)

    await _after_restart(found)
    devices = resolve_targets(fleet, device_ids)
    require_test_devices(fleet, devices)
    return [d.id for d in devices]


@durable.step
async def _staging_build(sha: str, download_dir: Path) -> dict[str, Any]:
    return await asyncio.to_thread(fetch_staging_build, sha, download_dir)


@durable.step
async def _dev_build(
    build_id: str, download_dir: Path, ota_manifest: str | None = None
) -> dict[str, Any]:
    """The verified dev package's record; with ``ota_manifest``, its ESP32-S3 OTA pair too.
    Built here, in the step, so a replay after a restart reuses the recorded files (#325)."""
    rel = await asyncio.to_thread(fetch_dev_build, build_id, download_dir)
    return _dev_record(rel, ota_manifest)


@durable.step
async def _gh_dev_build(
    sha: str, download_dir: Path, ota_manifest: str | None = None
) -> dict[str, Any]:
    """_dev_build with the GitHub dev build of ``sha`` (the build service's fallback)."""
    rel = await asyncio.to_thread(fetch_gh_dev_build, sha, download_dir)
    return _dev_record(rel, ota_manifest)


def _dev_record(rel: dict[str, Any], ota_manifest: str | None) -> dict[str, Any]:
    esp32 = rel.get("esp32s3")
    rel = {
        **rel,
        "hex": str(rel["hex"]),
        "uf2": str(rel.get("uf2", "")),
        "esp32s3": str(esp32) if esp32 else None,
    }
    if ota_manifest is not None:
        rel = _with_ota_pair(rel, bytes.fromhex(ota_manifest))
    return rel


def _with_ota_pair(rel: dict[str, Any], otam: bytes) -> dict[str, Any]:
    """A dev package's record with its ESP32-S3 app (``-esp32s3.app.bin``, verified with the
    package) and ``otam`` as its OTA pair, for ``_store_build`` to attach."""
    if not rel.get("esp32s3"):
        raise DeployError("release", f"{rel.get('tag')} has no ESP32-S3 image to send by OTA")
    s3 = Path(rel["esp32s3"])
    app = s3.with_name(s3.name.removesuffix(".bin") + ".app.bin")
    if not app.is_file():
        raise DeployError("release", f"{rel.get('tag')} has no ESP32-S3 app ({app.name})")
    path = app.with_name(app.name.removesuffix(".app.bin") + ".otam")
    path.write_bytes(otam)
    return {**rel, "esp32s3_app": str(app), "esp32s3_otam": str(path)}


def _platforms(fleet: Any, target_ids: Sequence[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for device_id in target_ids:
        d = fleet.get_device(device_id) if fleet is not None else None
        out.setdefault(getattr(d, "platform", None) or "nrf52840", []).append(device_id)
    return out


def _store_build(
    store_firmware: Callable[[Path, str], Path],
    rel: dict[str, Any],
    version: str,
    esp32_targets: Sequence[str],
) -> tuple[Path, Path | None]:
    """The build's hex, and its ESP32-S3 image when it has one, stored and linked (the hex is
    what the deploy names; each chip takes its platform's image). ESP32-S3 targets and no
    ESP32-S3 image: refused before anything is flashed. A signed stable release's ESP32-S3
    OTA pair is stored with its image (``images.attach_ota``): an S3 that only BLE reaches
    takes it (``FlashTransport.BLE_OTA``)."""
    if esp32_targets and not rel.get("esp32s3"):
        raise DeployError(
            "release",
            f"{rel.get('tag')} has no ESP32-S3 image, and {list(esp32_targets)} are ESP32-S3s",
        )
    if not rel.get("esp32s3"):
        return store_firmware(Path(rel["hex"]), version), None
    # The S3 image first: the store's last write is the server's "current firmware" record
    # (GET /api/fleet/firmware), which stays the hex the deploy names.
    s3 = store_firmware(Path(rel["esp32s3"]), version)
    firmware = store_firmware(Path(rel["hex"]), version)
    if images.platform_of_file(s3) != "esp32s3":
        raise DeployError("store", f"{rel['esp32s3']} is not an ESP32-S3 image")
    try:
        images.link(firmware, s3)
    except ValueError as e:
        raise DeployError("store", str(e)) from e
    if rel.get("esp32s3_app") and rel.get("esp32s3_otam"):
        try:
            images.attach_ota(
                s3, Path(rel["esp32s3_app"]).read_bytes(), Path(rel["esp32s3_otam"]).read_bytes()
            )
        except (ValueError, OSError) as e:
            raise DeployError("store", f"ESP32-S3 OTA pair: {e}") from e
    return firmware, s3


@durable.step
async def _store_only(
    store_firmware: Callable[[Path, str], Path],
    rel: dict[str, Any],
    fleet: Any = None,
    target_ids: Sequence[str] = (),
) -> str:
    # Not stable, so never armed for auto-recovery (#251): a test chip that a bad staging
    # build leaves in its bootloader is recovered with the stable image armed before.
    esp32 = _platforms(fleet, target_ids).get("esp32s3", [])
    return str(_store_build(store_firmware, rel, rel["version"], esp32)[0])


@durable.step
async def _flash_time() -> float:
    """Wall time just before a staging flash: the staging suite counts firmware alerts from
    here on, so the old firmware's never count against the build under test (#351 review)."""
    return time.time()


@durable.step
async def _store_and_arm(
    fleet: Any,
    store_firmware: Callable[[Path, str], Path],
    rel: dict[str, Any],
    target_ids: list[str],
) -> str:
    by_platform = _platforms(fleet, target_ids)
    esp32 = by_platform.pop("esp32s3", [])
    firmware, s3 = _store_build(store_firmware, rel, rel["tag"], esp32)
    others = [i for ids in by_platform.values() for i in ids]
    if others:
        fleet.set_recovery_firmware(str(firmware), others)
    if esp32 and s3 is not None:
        fleet.set_recovery_firmware(str(s3), esp32)
    return str(firmware)


@durable.step
async def _settings(fleet: Any) -> dict[str, Any]:
    return await restore_and_save(fleet)


@durable.step
async def _settings_on(fleet: Any, target_ids: list[str]) -> dict[str, Any]:
    return await restore_and_save_on(fleet, target_ids)


@durable.step
async def _verify(
    fleet: Any, target_ids: list[str], version: str, settle_s: float
) -> dict[str, Any]:
    await asyncio.sleep(settle_s)
    return await assert_post_deploy(fleet, target_ids, version)


async def run_deploy(
    fleet: Any,
    job: Any,
    *,
    release_tag: str | None,
    device_ids: Sequence[str] | str,
    download_dir: Path,
    store_firmware: Callable[[Path, str], Path],
    flash: Callable[[Any, list[str], Path, Any], Awaitable[dict[str, Any]]],
    settle_s: float = LOOP_METRICS_SETTLE_S,
    staging_sha: str | None = None,
    dev_build: str | None = None,
    gh_dev_sha: str | None = None,
    settings_on_targets: bool = False,
    ota_manifest: str | None = None,
) -> dict[str, Any]:
    """All six steps. Returns a result dict; any failed step returns
    ``status: error`` with ``failed_step`` and that step's details.

    ``staging_sha``: deploy that commit's staging build instead of a release (#349). The
    targets must be an explicit list of test devices, the image is stored as non-stable and
    auto-recovery stays armed with the stable image it had, and the settings restore + save
    go to the targets only, not the whole fleet; every other step is the same.

    ``dev_build``: the same as ``staging_sha``, with a build-service dev package (a build id,
    docs/DEV_LOOP.md) in place of the staging artifact. Nothing else differs.

    ``gh_dev_sha``: the same again, with the dev package of that commit built on GitHub
    (blinky-firmware's dev-build.yml): the box's fallback when the build service can't be
    reached (docs/DEV_LOOP.md, "GitHub fallback").

    ``ota_manifest`` (hex, dev builds only): the signed manifest of the package's ESP32-S3 app.
    The pair is stored with the S3 image (``images.attach_ota``), for a ``flash`` that sends it
    by signed OTA.

    ``settings_on_targets``: a stable release's settings restore + save go to the targets only,
    as a staging or dev build's do (the box's staging suite on the stable release, for the
    stable proposals: docs/DEV_LOOP.md). A fleet deploy leaves it off: the whole fleet.

    ``store_firmware`` and ``flash`` are the routes' own storage and
    flash-job helpers, passed in so the deploy writes and flashes exactly
    the way /api/fleet/upload and /api/fleet/flash do.
    """
    steps: dict[str, Any] = {}
    given = [x for x in (staging_sha, dev_build, gh_dev_sha) if x is not None]
    if len(given) > 1:
        raise ValueError("a deploy is a staging build, a dev build or a GitHub dev build, not two")
    # A staging or dev build: test devices only, stored non-stable, settings on the targets.
    test_build = bool(given)
    dev = dev_build is not None or gh_dev_sha is not None

    def failed(e: DeployError) -> dict[str, Any]:
        log.error("Fleet deploy failed at %s", e)
        steps[e.step] = {"status": "error", "message": str(e), "detail": e.detail}
        return {"status": "error", "failed_step": e.step, "message": str(e), "steps": steps}

    try:
        job.progress, job.progress_message = 0, "Resolving targets"
        if not test_build:
            target_ids = await _targets(fleet, device_ids)
        else:
            if isinstance(device_ids, str) or release_tag is not None:
                raise DeployError(
                    "targets",
                    f"a {'dev' if dev else 'staging'} deploy takes an explicit list of "
                    "test devices only",
                )
            target_ids = await _staging_targets(fleet, list(device_ids))
        steps["targets"] = {"status": "ok", "devices": target_ids}

        if dev_build is not None:
            job.progress_message = "Fetching and verifying the dev build"
            rel = await _dev_build(dev_build, download_dir, ota_manifest)
        elif gh_dev_sha is not None:
            job.progress_message = "Downloading and verifying the GitHub dev build"
            rel = await _gh_dev_build(gh_dev_sha, download_dir, ota_manifest)
        elif staging_sha is not None:
            job.progress_message = "Downloading and verifying the staging build"
            rel = await _staging_build(staging_sha, download_dir)
        else:
            job.progress_message = "Downloading and verifying the stable release"
            rel = await _release(release_tag, download_dir)
        version = rel["version"]
        steps["release"] = {"status": "ok", "tag": rel["tag"], "version": version}

        if not test_build:
            firmware = Path(await _store_and_arm(fleet, store_firmware, rel, target_ids))
            steps["store"] = {"status": "ok", "firmware_path": str(firmware)}
        else:
            firmware = Path(await _store_only(store_firmware, rel, fleet, target_ids))
            steps["store"] = {
                "status": "ok",
                "firmware_path": str(firmware),
                "flash_t": await _flash_time(),
            }
    except DeployError as e:
        return failed(e)

    flash_result = await flash(fleet, target_ids, firmware, job)
    steps["flash"] = flash_result
    if flash_result.get("status") != "ok":
        return failed(
            DeployError("flash", flash_result.get("message", "flash failed"), flash_result)
        )

    try:
        job.progress_message = "Restoring runtime settings and saving"
        if not test_build and not settings_on_targets:
            settings = await _settings(fleet)
        else:
            settings = await _settings_on(fleet, target_ids)
        steps["settings"] = {"status": "ok", "results": settings}

        job.progress_message = "Verifying post-deploy state"
        steps["verify"] = {
            "status": "ok",
            "devices": await _verify(fleet, target_ids, version, settle_s),
        }
    except DeployError as e:
        return failed(e)

    job.progress, job.progress_message = 100, "Deploy complete"
    out = {
        "status": "ok",
        "message": f"{version} deployed and verified on {len(target_ids)} device(s)",
        "release": rel["tag"],
        "version": version,
        "steps": steps,
    }
    if dev_build is not None:
        out["build_id"], out["sha"] = dev_build, rel["sha"]
    if gh_dev_sha is not None:
        out["sha"] = rel["sha"]
    return out
