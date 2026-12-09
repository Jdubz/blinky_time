"""SWD escalation (docs/TEST_BOX.md, "Recovery chain"): the box's nRF52840 in its SWD probe is
restored over SWD only when asked for, only on the test box, when USB recovery has given up on it
or it has been off USB for SWD_ABSENT_S, at most once per SWD_RETRY_WINDOW_S (across restarts),
and through the single flash entry point."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from blinky_server.device import manager as mgr
from blinky_server.device.manager import (
    MAX_AUTO_RECOVERY_ATTEMPTS,
    SWD_ABSENT_S,
    SWD_RETRY_WINDOW_S,
    FleetManager,
    _RecoveryRetryEntry,
)
from blinky_server.firmware.flash_job import (
    FlashTransport,
    NoReachableTransport,
    TransportProbe,
    select_transport,
)
from blinky_server.testing import box_config

CHIP = "87DE9B58C90AFE2D"


def probe(**kw: object) -> TransportProbe:
    base = dict(has_usb_app=False, has_ble_dfu_advert=False)
    base.update(kw)
    return TransportProbe(**base)  # type: ignore[arg-type]


# --- the transport selector -------------------------------------------------


def test_swd_is_chosen_only_when_asked_for() -> None:
    # A chip in the probe with its USB app up takes UF2 as always: SWD is never picked on its own.
    assert select_transport(probe(has_usb_app=True, has_swd_probe=True)) is FlashTransport.UF2
    assert select_transport(probe(swd_requested=True, has_swd_probe=True)) is FlashTransport.SWD


def test_swd_asked_for_never_falls_back() -> None:
    with pytest.raises(NoReachableTransport, match="SWD probe"):
        select_transport(probe(swd_requested=True, has_usb_app=True, has_swd_probe=False))
    with pytest.raises(NoReachableTransport, match="nRF52840 only"):
        select_transport(probe(swd_requested=True, has_swd_probe=True, platform="esp32s3"))


# --- swd_chips.json ---------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "want"),
    [
        (None, set()),
        (json.dumps({"chips": [CHIP.lower()]}), {CHIP}),
        (json.dumps({"chips": [CHIP, "0011223344556677"]}), set()),  # one probe only
        (json.dumps([CHIP]), set()),
        ("{not json", set()),
    ],
)
def test_swd_chips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None, want: set[str]
) -> None:
    monkeypatch.setattr(box_config, "CONFIG_DIR", tmp_path)
    if content is not None:
        (tmp_path / box_config.SWD_FILE).write_text(content)
    assert box_config.swd_chips() == want


def test_a_fleet_server_has_no_swd_chip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(box_config, "swd_chips", lambda: {CHIP})
    assert FleetManager(enable_ble=False, enable_serial=False, staging=False)._swd_chips() == set()
    assert FleetManager(enable_ble=False, enable_serial=False, staging=True)._swd_chips() == {CHIP}


# --- when it escalates --------------------------------------------------------


@pytest.fixture
def box(monkeypatch: pytest.MonkeyPatch) -> FleetManager:
    from blinky_server.testing import box_mode

    monkeypatch.setattr(box_config, "swd_chips", lambda: {CHIP})
    monkeypatch.setattr(box_mode, "holds_queue", lambda: False)  # queue mode
    return FleetManager(enable_ble=False, enable_serial=False, staging=True)


def _device(box: FleetManager, state: object) -> object:
    from blinky_server.device.device import Device

    from .mock_transport import MockTransport

    d = Device(
        device_id=CHIP,
        port="/dev/ttyACM0",
        platform="nrf52840",
        transport=MockTransport(transport_type="serial"),
    )  # type: ignore[arg-type]
    d.state = state  # type: ignore[assignment]
    box._devices[CHIP] = d
    return d


def test_a_chip_on_usb_is_never_a_candidate(
    box: FleetManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(FleetManager, "_usb_serial_enumerated", staticmethod(lambda s: True))
    assert box._swd_candidates() == []


def test_a_chip_off_usb_becomes_a_candidate_after_the_grace(
    box: FleetManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(FleetManager, "_usb_serial_enumerated", staticmethod(lambda s: False))
    now = [1000.0]
    monkeypatch.setattr(mgr._time, "monotonic", lambda: now[0])
    assert box._swd_candidates() == []  # starts the clock
    now[0] += SWD_ABSENT_S - 1
    assert box._swd_candidates() == []
    now[0] += 2
    assert [c for c, _ in box._swd_candidates()] == [CHIP]
    # Back on USB: the clock starts over.
    monkeypatch.setattr(FleetManager, "_usb_serial_enumerated", staticmethod(lambda s: True))
    assert box._swd_candidates() == [] and CHIP not in box._swd_absent_since


def test_usb_recovery_giving_up_makes_it_a_candidate_in_its_bootloader_or_off_usb(
    box: FleetManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blinky_server.device.device import DeviceState

    box._recovery_retry_state[CHIP] = _RecoveryRetryEntry(fails=MAX_AUTO_RECOVERY_ATTEMPTS)
    monkeypatch.setattr(FleetManager, "_usb_serial_enumerated", staticmethod(lambda s: True))
    _device(box, DeviceState.DFU_RECOVERY)  # parked in its USB bootloader
    got = box._swd_candidates()
    assert [c for c, _ in got] == [CHIP] and "gave up" in got[0][1]
    monkeypatch.setattr(FleetManager, "_usb_serial_enumerated", staticmethod(lambda s: False))
    box._devices[CHIP].state = DeviceState.DISCONNECTED  # off USB altogether
    assert [c for c, _ in box._swd_candidates()] == [CHIP]


def test_a_chip_that_answers_is_never_erased_whatever_the_count(
    box: FleetManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gave-up count outlives a recovery by hand: an answering chip is never a candidate."""
    from blinky_server.device.device import DeviceState

    box._recovery_retry_state[CHIP] = _RecoveryRetryEntry(fails=MAX_AUTO_RECOVERY_ATTEMPTS)
    monkeypatch.setattr(FleetManager, "_usb_serial_enumerated", staticmethod(lambda s: True))
    _device(box, DeviceState.CONNECTED)
    assert box._swd_candidates() == []


def test_a_held_chip_and_dev_mode_are_left_alone(
    box: FleetManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blinky_server.device.device import DeviceState
    from blinky_server.testing import box_mode

    box._recovery_retry_state[CHIP] = _RecoveryRetryEntry(fails=MAX_AUTO_RECOVERY_ATTEMPTS)
    monkeypatch.setattr(FleetManager, "_usb_serial_enumerated", staticmethod(lambda s: False))
    _device(box, DeviceState.DISCONNECTED)
    box.hold_reconnect(CHIP, 600)  # an operator's release / a port switched off on purpose
    assert box._swd_candidates() == []
    box.resume_reconnect(CHIP)
    monkeypatch.setattr(box_mode, "holds_queue", lambda: True)  # dev mode: the owner is at the box
    assert box._swd_candidates() == []
    monkeypatch.setattr(box_mode, "holds_queue", lambda: False)
    assert [c for c, _ in box._swd_candidates()] == [CHIP]


@pytest.mark.asyncio
async def test_a_connect_clears_the_gave_up_count(
    box: FleetManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blinky_server.device.device import DeviceState
    from blinky_server.testing import box_config as bc
    from blinky_server.testing import leds

    async def noop(*a: object, **k: object) -> None:
        return None

    monkeypatch.setattr(bc, "reconcile", noop)
    monkeypatch.setattr(leds, "reconcile", noop)
    box._recovery_retry_state[CHIP] = _RecoveryRetryEntry(fails=MAX_AUTO_RECOVERY_ATTEMPTS)
    await box._post_connect(_device(box, DeviceState.CONNECTED))  # type: ignore[arg-type]
    assert CHIP not in box._recovery_retry_state


def test_a_chip_being_flashed_is_left_alone(
    box: FleetManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(FleetManager, "_usb_serial_enumerated", staticmethod(lambda s: False))
    box._recovery_retry_state[CHIP] = _RecoveryRetryEntry(fails=MAX_AUTO_RECOVERY_ATTEMPTS)
    box._device_in_flight.add(CHIP)
    assert box._swd_candidates() == []


# --- the SWD budget -----------------------------------------------------------


def test_one_swd_restore_per_window_and_usb_giving_up_doesnt_block_it(box: FleetManager) -> None:
    box._recovery_retry_state[CHIP] = _RecoveryRetryEntry(fails=MAX_AUTO_RECOVERY_ATTEMPTS)
    assert not box.should_attempt_auto_recovery(CHIP)  # USB recovery is done
    assert box.should_attempt_auto_recovery(CHIP, swd=True)  # SWD is its next tier
    box._recent_swd_attempts[CHIP] = time.time() - 60
    assert not box.should_attempt_auto_recovery(CHIP, swd=True)
    box._recent_swd_attempts[CHIP] = time.time() - SWD_RETRY_WINDOW_S - 1
    assert box.should_attempt_auto_recovery(CHIP, swd=True)


def test_the_swd_budget_survives_a_restart(
    box: FleetManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "flash_attempts.jsonl"
    finished = time.time() - 3600  # older than the dedup and cascade windows, inside the SWD one
    log.write_text(
        json.dumps(
            {
                "job_id": "j1",
                "device_id": CHIP,
                "canonical_id": CHIP,
                "transport": "swd",
                "finished_at": finished,
                "state": "failed",
            }
        )
        + "\n"
    )
    monkeypatch.setattr(box, "_flash_audit_log_path", lambda: log)
    box._load_recent_flash_attempts_from_audit_log()
    assert box._recent_swd_attempts.get(CHIP) == finished
    assert not box.should_attempt_auto_recovery(CHIP, swd=True)


@pytest.mark.asyncio
async def test_an_unarmed_chip_is_not_restored(
    box: FleetManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    box._recovery_retry_state[CHIP] = _RecoveryRetryEntry(fails=MAX_AUTO_RECOVERY_ATTEMPTS)
    monkeypatch.setattr(FleetManager, "_usb_serial_enumerated", staticmethod(lambda s: True))
    monkeypatch.setattr(box, "_maybe_reload_recovery_whitelist", lambda: None)
    called: list[object] = []

    async def no_flash(*a: object, **k: object) -> None:
        called.append((a, k))

    monkeypatch.setattr(box, "flash_device", no_flash)
    box._recovery_firmware_path = None
    await box._auto_recover_swd_devices()
    assert called == []


@pytest.mark.asyncio
async def test_an_armed_chip_is_restored_through_the_single_entry_point(
    box: FleetManager, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    box._recovery_retry_state[CHIP] = _RecoveryRetryEntry(fails=MAX_AUTO_RECOVERY_ATTEMPTS)
    monkeypatch.setattr(FleetManager, "_usb_serial_enumerated", staticmethod(lambda s: False))
    monkeypatch.setattr(box, "_maybe_reload_recovery_whitelist", lambda: None)
    hexfile = tmp_path / "b247.hex"
    hexfile.write_text(":00000001FF\n")
    box._recovery_firmware_path = str(hexfile)
    box._recovery_device_ids = {CHIP}
    image = type("Img", (), {"stable": True, "platform": "nrf52840", "version": "b247"})()
    monkeypatch.setattr(mgr.images, "load", lambda p: image)
    called: list[dict[str, object]] = []

    async def fake_flash(device_id: str, path: Path, **kw: object) -> None:
        called.append({"device_id": device_id, "path": path, **kw})

    monkeypatch.setattr(box, "flash_device", fake_flash)
    await box._auto_recover_swd_devices()
    assert called == [{"device_id": CHIP, "path": hexfile, "force": False, "swd": True}]
    assert box.get_device(CHIP) is not None  # a placeholder for a chip off USB since start


@pytest.mark.asyncio
async def test_no_placeholder_until_a_restore_may_start(
    box: FleetManager, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """While the cascade guard or the SWD budget holds the restore off, no placeholder is made: one
    made early has no port yet, so the reconnect loop drops it after 20 tries and the next cycle
    made another, every few minutes (2026-12-01 live test)."""
    box._recovery_retry_state[CHIP] = _RecoveryRetryEntry(fails=MAX_AUTO_RECOVERY_ATTEMPTS)
    monkeypatch.setattr(FleetManager, "_usb_serial_enumerated", staticmethod(lambda s: False))
    monkeypatch.setattr(box, "_maybe_reload_recovery_whitelist", lambda: None)
    hexfile = tmp_path / "b247.hex"
    hexfile.write_text(":00000001FF\n")
    box._recovery_firmware_path = str(hexfile)
    box._recovery_device_ids = {CHIP}
    image = type("Img", (), {"stable": True, "platform": "nrf52840", "version": "b247"})()
    monkeypatch.setattr(mgr.images, "load", lambda p: image)
    box._recent_swd_attempts[CHIP] = time.time()  # the budget is spent
    await box._auto_recover_swd_devices()
    assert box.get_device(CHIP) is None


def test_an_swd_job_that_never_touched_the_chip_doesnt_spend_the_budget(
    box: FleetManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blinky_server.firmware.swd_restore import SWD_PROBE_UNTOUCHED

    log = tmp_path / "flash_attempts.jsonl"
    finished = time.time() - 3600
    log.write_text(
        json.dumps(
            {
                "job_id": "j1",
                "device_id": CHIP,
                "canonical_id": CHIP,
                "transport": "swd",
                "finished_at": finished,
                "state": "failed",
                "anomalies": [SWD_PROBE_UNTOUCHED],
            }
        )
        + "\n"
    )
    monkeypatch.setattr(box, "_flash_audit_log_path", lambda: log)
    box._load_recent_flash_attempts_from_audit_log()
    assert CHIP not in box._recent_swd_attempts


@pytest.mark.asyncio
async def test_swd_gives_up_after_repeated_failures(
    box: FleetManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blinky_server.device.manager import MAX_SWD_FAILURES

    box._recovery_retry_state[CHIP] = _RecoveryRetryEntry(fails=MAX_AUTO_RECOVERY_ATTEMPTS)
    monkeypatch.setattr(FleetManager, "_usb_serial_enumerated", staticmethod(lambda s: False))
    box._swd_failures[CHIP] = MAX_SWD_FAILURES
    called: list[object] = []

    async def fake_flash(*a: object, **k: object) -> None:
        called.append(a)

    monkeypatch.setattr(box, "flash_device", fake_flash)
    await box._auto_recover_swd_devices()
    assert called == []


# --- the write impl: failures before the probe, and cancellation ---------------------------


async def _run_swd_impl(tmp_path: Path, app_hex: str, *, cancel_when: Path | None = None) -> Any:
    """The SWD write impl, as the orchestrator runs it; with ``cancel_when``, cancelled once
    that file exists (the tool has started what it starts)."""
    import asyncio

    from blinky_server.firmware import _guard
    from blinky_server.firmware import swd_restore as sr
    from blinky_server.firmware.flash_job import FlashJob, FlashJobState

    job = FlashJob(device_id=CHIP, firmware_path=Path(app_hex))
    job.transition(FlashJobState.SELECTING_TRANSPORT)
    job.transition(FlashJobState.WRITING)
    token = _guard.enter_orchestrator_context()
    try:
        task = asyncio.ensure_future(
            sr._swd_restore_impl_for_job(
                job, expect_serial=CHIP, app_hex=app_hex, kit_dir=tmp_path, work_dir=tmp_path
            )
        )
        if cancel_when is not None:
            for _ in range(100):
                if cancel_when.exists() or task.done():
                    break
                await asyncio.sleep(0.1)
            await asyncio.sleep(0.2)  # the tool's first line read
            task.cancel()
        try:
            ok = await task
        except asyncio.CancelledError:
            ok = None
    finally:
        _guard.reset_orchestrator_context(token)
    return ok, job


@pytest.mark.asyncio
async def test_an_swd_failure_before_the_tool_runs_leaves_the_budget_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No tool, no app hex, or a tool that can't be started: the probe was never touched, so the
    job carries SWD_PROBE_UNTOUCHED and doesn't spend the chip's 6 h SWD budget (#553 review)."""
    from blinky_server.firmware import swd_restore as sr

    app = tmp_path / "app.hex"
    app.write_text(":00000001FF\n")
    monkeypatch.setattr(sr, "_tool", lambda name: None)
    ok, job = await _run_swd_impl(tmp_path, str(app))
    assert ok is False and sr.SWD_PROBE_UNTOUCHED in job.anomalies

    monkeypatch.setattr(sr, "_tool", lambda name: tmp_path / "swd_restore.py")
    ok, job = await _run_swd_impl(tmp_path, str(tmp_path / "missing.hex"))
    assert ok is False and sr.SWD_PROBE_UNTOUCHED in job.anomalies

    async def cannot_start(*a: object, **k: object) -> None:
        raise OSError("exec format error")

    monkeypatch.setattr(sr.asyncio, "create_subprocess_exec", cannot_start)
    ok, job = await _run_swd_impl(tmp_path, str(app))
    assert ok is False and sr.SWD_PROBE_UNTOUCHED in job.anomalies
    assert "could not start" in (job.error or "")


@pytest.mark.asyncio
async def test_a_cancelled_swd_job_kills_the_tool_and_what_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelled mid-run, the job kills the tool's process group (OpenOCD with it) before it
    lets go of the chip (#547 review)."""
    import asyncio
    import os

    from blinky_server.firmware import swd_restore as sr

    pid_file = tmp_path / "child.pid"
    tool = tmp_path / "swd_restore.py"
    tool.write_text(
        "import subprocess, sys, time\n"
        "child = subprocess.Popen(['sleep', '60'])\n"  # OpenOCD's stand-in
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "print('[PASS] the probe reaches X', flush=True)\n"
        "time.sleep(60)\n"
    )
    monkeypatch.setattr(sr, "_tool", lambda name: tool)
    app = tmp_path / "app.hex"
    app.write_text(":00000001FF\n")
    ok, _job = await _run_swd_impl(tmp_path, str(app), cancel_when=pid_file)
    assert ok is None  # the cancellation went through
    child = int(pid_file.read_text())

    def gone(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        stat = Path(f"/proc/{pid}/stat")
        return stat.exists() and stat.read_text().split(")")[-1].split()[0] == "Z"

    for _ in range(20):
        if gone(child):
            break
        await asyncio.sleep(0.1)
    assert gone(child)
