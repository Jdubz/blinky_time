"""SWD restores of the test box's nRF52840 (docs/TEST_BOX.md, "Recovery chain"): the tier after USB
recovery gives up.

Two halves:

* ``bootloader_kit_dir()``: the bootloader kit (blinky-firmware's release ``bootloader-<version>``,
  its tools/bootloader_kit.py), downloaded once and checked with ``hosttools/firmware_release.py
  download-bootloader-kit``, cached under the server's data dir.
* ``_swd_restore_impl_for_job``: runs ``hosttools/swd_restore.py``, which checks that the chip on
  the probe is this device (its FICR DEVICEID against the device's USB serial) before it erases
  anything, then writes the SoftDevice, bootloader, the app (the job's image) and a settings page
  and resets the chip into the app.

GUARDED like the other writes: callable only from inside ``_run_flash_job``
(``FleetManager.flash_device`` is the single flash entry point).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from ._guard import assert_inside_orchestrator

if TYPE_CHECKING:
    from .flash_job import FlashJob

log = logging.getLogger(__name__)

_PROBE_RE = re.compile(r"\[PASS\] the probe reaches")
_PROGRAMMED_RE = re.compile(r"\[PASS\] programmed and verified")
_RESET_RE = re.compile(r"\[PASS\] reset into the app")
# The tool's whole run: identity, backup (1 MB over SWD at 1 MHz), erase, program + verify (~1 MB),
# reset. 3 min 44 s on the box (2026-12-01). The tool starts no OpenOCD session that could run past
# SWD_TOOL_DEADLINE_S; the server kills its process group (OpenOCD with it) at
# SWD_RESTORE_TIMEOUT_S. With the kit download and verify's 5 min, the job's worst case stays under
# the drain's 20 min.
SWD_TOOL_DEADLINE_S = 540
SWD_RESTORE_TIMEOUT_S = 600.0
KIT_DOWNLOAD_TIMEOUT_S = 120.0
# The job's anomaly when it failed before the tool reached the probe: the chip was never touched,
# so it doesn't spend the 6 h SWD budget (device/manager.py).
SWD_PROBE_UNTOUCHED = "swd_probe_untouched"


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """The subprocess and everything it started (OpenOCD, gh): it runs in a session of its own."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def _tool(name: str) -> Path | None:
    from ..paths import hosttools_dir

    candidate = hosttools_dir() / name
    return candidate if candidate.exists() else None


def _kit_cache() -> Path:
    from ..paths import data_dir

    return data_dir() / "bootloader-kit"


async def bootloader_kit_dir() -> Path:
    """The newest published bootloader kit, verified, in the server's data dir. Raises with the
    reason when it can't be had (no release, gh missing, a sha256 mismatch)."""
    tool = _tool("firmware_release.py")
    if tool is None:
        raise RuntimeError("hosttools/firmware_release.py not found")
    out = _kit_cache()
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(tool),
        "download-bootloader-kit",
        "--out",
        str(out),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=KIT_DOWNLOAD_TIMEOUT_S)
    except TimeoutError:
        _kill_group(proc)
        raise RuntimeError(
            f"bootloader kit download timed out after {KIT_DOWNLOAD_TIMEOUT_S} s"
        ) from None
    if proc.returncode != 0:
        raise RuntimeError(
            f"bootloader kit download failed: {stderr.decode(errors='replace').strip()[-400:]}"
        )
    info = json.loads(stdout.decode())
    log.info("bootloader kit %s in %s", info["version"], info["dir"])
    return Path(info["dir"])


async def _swd_restore_impl_for_job(
    job: FlashJob,
    *,
    expect_serial: str,
    app_hex: str,
    kit_dir: Path,
    work_dir: Path,
) -> bool:
    """Restore one chip over SWD, bound to a ``FlashJob``.

    Returns True iff the tool reported the image programmed and verified and the chip reset into
    it. On False, ``job.error`` says why (the tool refuses before erasing when the chip on the
    probe isn't this device).
    """
    assert_inside_orchestrator("_swd_restore_impl_for_job")
    from .flash_job import FlashJobState  # avoid a top-level cycle

    assert job.state is FlashJobState.WRITING, (
        f"_swd_restore_impl_for_job expected WRITING, got {job.state.value}"
    )
    # A failure before the tool runs never reaches the probe: SWD_PROBE_UNTOUCHED, so it
    # doesn't spend the chip's SWD budget (device/manager.py).
    tool = _tool("swd_restore.py")
    if tool is None:
        job.set_error("hosttools/swd_restore.py not found")
        job.add_anomaly(SWD_PROBE_UNTOUCHED)
        return False
    if not os.path.isfile(app_hex):
        job.set_error(f"app hex not found: {app_hex}")
        job.add_anomaly(SWD_PROBE_UNTOUCHED)
        return False
    cmd = [
        sys.executable,
        "-u",
        str(tool),
        "--serial",
        expect_serial,
        "--kit",
        str(kit_dir),
        "--app",
        app_hex,
        "--work",
        str(work_dir),
        "--deadline-s",
        str(SWD_TOOL_DEADLINE_S),
    ]
    log.info("_swd_restore_impl_for_job %s: launching %s", job.job_id, " ".join(cmd))
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=str(tool.parent),
            start_new_session=True,  # a kill takes OpenOCD with it, freeing the probe
        )
    except OSError as e:
        job.set_error(f"could not start hosttools/swd_restore.py: {e}")
        job.add_anomaly(SWD_PROBE_UNTOUCHED)
        return False
    reached = programmed = reset = False
    captured: list[str] = []

    async def _stream() -> None:
        nonlocal reached, programmed, reset
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                return
            line = raw.decode("utf-8", errors="replace").rstrip()
            if not line:
                continue
            captured.append(line)
            log.info("[swd_restore] %s", line)
            if _PROBE_RE.search(line):
                reached = True
            if _PROGRAMMED_RE.search(line):
                programmed = True
            if _RESET_RE.search(line):
                reset = True

    try:
        await asyncio.wait_for(_stream(), timeout=SWD_RESTORE_TIMEOUT_S)
    except TimeoutError:
        log.warning(
            "_swd_restore_impl_for_job %s: %ss timeout (programmed=%s); killing the tool",
            job.job_id,
            SWD_RESTORE_TIMEOUT_S,
            programmed,
        )
        _kill_group(proc)
    except asyncio.CancelledError:
        # The job cancelled (its cap, a shutdown): the tool must not go on erasing or
        # programming after the orchestrator lets go of the chip's port and the probe.
        log.warning("_swd_restore_impl_for_job %s: cancelled; killing the tool", job.job_id)
        _kill_group(proc)
        with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(proc.wait(), timeout=10)
        raise
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=10)
    if programmed and reset:
        return True
    errors = [li for li in captured if li.startswith("ERROR")]
    msg = errors[-1] if errors else (captured[-1] if captured else "no output")
    if programmed:
        # On flash and verified, but the reset wasn't confirmed: verify decides; say so.
        log.warning(
            "_swd_restore_impl_for_job %s: programmed, reset unconfirmed: %s", job.job_id, msg
        )
        return True
    job.set_error(f"SWD restore did not complete: {msg}")
    if not reached:
        job.add_anomaly(SWD_PROBE_UNTOUCHED)
    return False
