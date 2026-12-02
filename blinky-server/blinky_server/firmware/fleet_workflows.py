"""Fleet flash and fleet deploy as durable workflows (#325).

Each device's flash is one step: through ``FleetManager.flash_fleet`` for that device alone (the
single flash entry point, with its BLE-broadcaster pause and sibling reconnect holds), then the
USB settle before the next device. A restart lets the flash in flight finish (the drain waits
for it), and the job carries on with the next device when the server is back. A step that a
crash cut off runs again: it waits for discovery to find the device, and if the device already
reports the target version, it isn't flashed a second time.

``fleet.deploy`` is ``deploy_pipeline.run_deploy`` (every deploy.sh step) with these per-device
steps as its flash stage, so a deploy resumes after its last finished stage or device.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from pathlib import Path
from typing import Any

from ..device.device import DeviceState
from ..work import durable, jobs
from . import deploy_pipeline, images
from .flash_job import FlashJobState

log = logging.getLogger(__name__)

FLEET_JOBS = jobs.Family(
    prefix="fleet.",
    kinds=("flash", "deploy", "deploy-staging", "deploy-dev"),
    result_steps=("flash_one",),
)
PER_DEVICE_TIMEOUT_S = 600.0
# After a restart, discovery needs a moment to find the device again.
DEVICE_WAIT_S = 120.0
# Before reading versions back: discovery refreshes device.version a cycle after the flash.
VERSION_SETTLE_S = 10.0
VERSION_POLL_S = 5.0


def _fleet() -> Any:
    from ..api.deps import get_fleet

    return get_fleet()


async def _wait_for(fleet: Any, device_id: str, ready: Any) -> Any:
    """The device once ``ready(device)`` holds, polling for up to DEVICE_WAIT_S; else the
    device as it is (None if discovery never found it)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + DEVICE_WAIT_S
    while True:
        d = fleet.get_device(device_id)
        if (d is not None and ready(d)) or loop.time() >= deadline:
            return d
        await asyncio.sleep(2)


def _reports_version(d: Any) -> bool:
    return bool(d.state == DeviceState.CONNECTED and d.version)


def _settled(d: Any) -> bool:
    """Back far enough to decide: running its app with a version, or in its bootloader."""
    return _reports_version(d) or d.state == DeviceState.DFU_RECOVERY


@durable.step
async def flash_one(
    device_id: str, firmware: str, settle_after: bool, ota: bool = False
) -> dict[str, Any]:
    """One device: flash and verify, then the USB settle if another device follows.
    ``ota``: an ESP32-S3 takes the image's signed OTA pair over its app link."""
    fleet = _fleet()
    image = images.load(firmware)
    expected_version = image.version if image is not None else None
    short = device_id[:12]
    # The rerun marker is set on the first run, so ask first, always.
    if durable.rerun(f"flash-{device_id}"):
        # A restart cut this step off, and the write may have landed: check before acting
        # (rule 2). Discovery registers a device before it is connected (serial) or with no
        # version at all (BLE, PRESENT), so wait until it reports one, or turns up in its
        # bootloader. Neither, or no target version to compare: the step doesn't flash blind,
        # the device fails, loudly, for the operator to check (#325 review).
        device = await _wait_for(fleet, device_id, _settled)
        if device is not None and device.state == DeviceState.DFU_RECOVERY:
            # Stranded in its bootloader: the cut-off flash clearly didn't finish, and this is
            # the device that most needs it. Flash it (the interrupted-flash record keeps
            # auto-recovery off it, so nothing else will).
            log.warning(
                "fleet flash: %s is in its bootloader after the restart; flashing it", short
            )
        elif expected_version is None or device is None or not _reports_version(device):
            why = (
                f"{firmware} isn't an image in the server's store, so its version is unknown"
                if expected_version is None
                else f"it didn't come back connected with a version within {DEVICE_WAIT_S:.0f} s"
            )
            log.error(
                "fleet flash: %s was cut off by a restart and %s; not flashing it blind",
                short,
                why,
            )
            return {
                "device": short,
                "status": "error",
                "message": f"interrupted by a restart, and {why}: check the device, then "
                f"flash it again if it needs it",
            }
        elif device.version == expected_version:
            log.info(
                "fleet flash: %s already runs %s after the restart; not flashing it again",
                short,
                expected_version,
            )
            return {"device": short, "status": "ok", "note": "already at version (resumed)"}
    device = await _wait_for(fleet, device_id, lambda d: True)
    serial = device is not None and device.transport.transport_type == "serial"
    # Each chip takes its own platform's image of the build (images.for_platform): the hex for
    # an nRF52840, the stored ESP32-S3 companion for an ESP32-S3. A file outside the store goes
    # as named; the orchestrator refuses it if its platform isn't the chip's.
    target = Path(firmware)
    if device is not None and image is not None:
        chosen = images.for_platform(firmware, device.platform)
        if chosen is None:
            msg = f"the build {image.version} has no {device.platform} image"
            log.error("Fleet flash: %s: %s", short, msg)
            return {"device": short, "status": "error", "message": msg}
        target = chosen.path
    result: dict[str, Any] = {"device": short, "status": "error", "message": "not scheduled"}
    async for _did, fjob, err in fleet.flash_fleet(
        device_ids=[device_id],
        firmware_path=target,
        per_device_timeout=PER_DEVICE_TIMEOUT_S,
        ota=ota,
    ):
        if fjob is None:
            result = {"device": short, "status": "error", "message": err or "device not scheduled"}
        elif err == "timeout":
            result = {
                "device": short,
                "status": "error",
                "message": f"flash exceeded per-device {PER_DEVICE_TIMEOUT_S:.0f}s timeout",
            }
        elif fjob.state is FlashJobState.COMPLETED:
            result = {
                "device": short,
                "status": "ok",
                "elapsed_s": round(fjob.duration_s, 1),
                "transport": fjob.transport.value if fjob.transport else None,
            }
        else:
            result = {
                "device": short,
                "status": "error",
                "message": fjob.error or f"flash {fjob.state.value} without specific error",
            }
    if result["status"] != "ok":
        log.error("Fleet flash: %s — %s; continuing to the next device", short, result["message"])
    if serial and settle_after:
        await fleet.usb_settle()
    return result


@durable.step
async def versions(short_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Each flashed device's version and name, once discovery has refreshed them."""
    fleet = _fleet()
    await asyncio.sleep(VERSION_SETTLE_S)
    seen: dict[str, dict[str, Any]] = {}
    for _ in range(6):
        for d in fleet.get_all_devices():
            if d.id[:12] in short_ids and d.state == DeviceState.CONNECTED and d.version:
                seen[d.id[:12]] = {"version": d.version, "device_name": d.device_name}
        if len(seen) == len(short_ids):
            break
        await asyncio.sleep(VERSION_POLL_S)
    return seen


async def flash_devices(
    fleet: Any, device_ids: list[str], firmware: Path, job: Any, *, ota: bool = False
) -> dict[str, Any]:
    """The workflow body's flash stage: one step per device, strictly in order (one device at
    a time, finished before the next), then the version sweep. ``fleet`` and ``job`` are
    deploy_pipeline's flash-callback signature; progress goes through ``jobs.report``."""
    total = len(device_ids)
    results: dict[str, dict[str, Any]] = {}
    for i, device_id in enumerate(device_ids):
        jobs.report(int(i / total * 90), f"Flashing device {i + 1}/{total}")
        r = await flash_one(device_id, str(firmware), i < total - 1, ota)
        results[r.pop("device")] = r
    jobs.report(90, "Verifying firmware versions")
    seen = await versions(list(results))
    per_device: dict[str, dict[str, Any]] = {}
    for short, r in results.items():
        v = seen.get(short, {})
        entry: dict[str, Any] = {
            "flash": r.get("status", "error"),
            "version": v.get("version"),
            "device_name": v.get("device_name"),
        }
        if r.get("status") != "ok" and r.get("message"):
            entry["message"] = r["message"]
        per_device[short] = entry
    ok = sum(1 for r in results.values() if r.get("status") == "ok")
    jobs.report(100, f"{ok}/{total} devices flashed")
    return {
        "status": "ok" if ok == total else "error",
        "message": f"{ok}/{total} devices flashed",
        "per_device": per_device,
    }


@durable.workflow("fleet.flash")
async def fleet_flash(device_ids: list[str], firmware: str) -> dict[str, Any]:
    return await flash_devices(_fleet(), device_ids, Path(firmware), None)


@durable.workflow("fleet.deploy-staging")
async def fleet_deploy_staging(
    sha: str, device_ids: list[str], download_dir: str
) -> dict[str, Any]:
    """The staging build of ``sha`` to test devices, through the same pipeline (#349)."""
    from ..api.routes_firmware import _store_staging_hex

    return await deploy_pipeline.run_deploy(
        _fleet(),
        jobs.Progress(),
        release_tag=None,
        device_ids=device_ids,
        download_dir=Path(download_dir),
        store_firmware=_store_staging_hex,
        flash=flash_devices,
        staging_sha=sha,
    )


@durable.workflow("fleet.deploy-dev")
async def fleet_deploy_dev(
    build_id: str | None,
    device_ids: list[str],
    download_dir: str,
    ota_manifest: str | None = None,
    gh_sha: str | None = None,
) -> dict[str, Any]:
    """A build-service dev build to test devices, through the same pipeline as staging
    (docs/DEV_LOOP.md): only the package's source differs. It holds the audio lock for the
    whole deploy, as the staging suite does, so no test job measures the chips while they are
    flashed, and a suite that dev mode preempted has let go of them first.

    ``ota_manifest`` (hex): the signed manifest of the build's ESP32-S3 app (a bench-key build
    signed with the bench key: blinky-firmware docs/ESP32S3_OTA.md, "Bench test"). Each
    ESP32-S3 target then takes the app by signed OTA over its app link, not esptool.

    ``gh_sha`` (``build_id`` None): that commit's dev package built on GitHub by
    blinky-firmware's dev-build.yml instead, the build service's fallback (docs/DEV_LOOP.md)."""
    from ..api.routes_firmware import _store_dev_hex
    from ..testing.workflows import reserve

    if (build_id is None) == (gh_sha is None):
        raise ValueError("a dev deploy names one build: a build id or a GitHub dev build's sha")
    async with reserve(device_ids):
        return await deploy_pipeline.run_deploy(
            _fleet(),
            jobs.Progress(),
            release_tag=None,
            device_ids=device_ids,
            download_dir=Path(download_dir),
            store_firmware=_store_dev_hex,
            flash=functools.partial(flash_devices, ota=True) if ota_manifest else flash_devices,
            dev_build=build_id,
            gh_dev_sha=gh_sha,
            ota_manifest=ota_manifest,
        )


@durable.workflow("fleet.deploy")
async def fleet_deploy(
    release: str | None, device_ids: list[str] | str, download_dir: str
) -> dict[str, Any]:
    from ..api.routes_firmware import _store_release_hex

    return await deploy_pipeline.run_deploy(
        _fleet(),
        jobs.Progress(),
        release_tag=release,
        device_ids=device_ids,
        download_dir=Path(download_dir),
        store_firmware=_store_release_hex,
        flash=flash_devices,
    )
