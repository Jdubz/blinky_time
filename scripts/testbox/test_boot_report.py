"""boot_report.py: every boot's line says how the previous one ended, from the journal and the
SoC's reset status, and says when a value couldn't be read."""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import boot_report

END_US = 1_796_957_000_000_000  # the previous boot's last entry


def fake_run(
    boots: int = 2,
    stopped_at: int | None = END_US,
    began: bool = True,
    rsts: str = "get_rsts=0x1000",
    throttled: str = "throttled=0x0",
) -> boot_report.Run:
    """vcgencmd, journalctl and date as the box answers them."""

    def run(cmd: list[str]) -> str:
        if cmd[:2] == ["vcgencmd", "get_rsts"]:
            if rsts == "fail":
                raise RuntimeError("vcgencmd exited 255: VCHI initialization failed")
            return rsts + "\n"
        if cmd[:2] == ["vcgencmd", "get_throttled"]:
            return throttled + "\n"
        if cmd[:2] == ["journalctl", "--list-boots"]:
            return json.dumps([{"index": -i, "boot_id": f"b{i}"} for i in range(boots)])
        if cmd[:3] == ["journalctl", "-b", "-1"]:
            match = cmd[-1]
            if match == "1":  # -n 1: the last entry
                return json.dumps({"__REALTIME_TIMESTAMP": str(END_US), "MESSAGE": "x"}) + "\n"
            if match == f"MESSAGE_ID={boot_report.JOURNAL_STOPPED}":
                if stopped_at is None:
                    return ""
                return json.dumps({"__REALTIME_TIMESTAMP": str(stopped_at)}) + "\n"
            if match == f"MESSAGE_ID={boot_report.SHUTDOWN_BEGAN}":
                return (
                    json.dumps({"__REALTIME_TIMESTAMP": str(END_US - 9_000_000)}) if began else ""
                )
        if cmd[0] == "date":
            assert cmd[-1] == f"@{END_US // 1_000_000}"
            return "2026-12-10T18:40:00-08:00\n"
        raise AssertionError(cmd)

    return run


@pytest.fixture
def power(tmp_path: Path) -> Path:
    (tmp_path / "power_reset").write_bytes((0).to_bytes(4, "big"))
    return tmp_path


def fields(line: str) -> dict[str, str]:
    assert line.startswith("boot report: ")
    return dict(p.split("=", 1) for p in shlex.split(line.removeprefix("boot report: ")))


def test_a_shutdown_that_closed_the_journal_is_clean(power: Path) -> None:
    """A reboot resets the Pi through its watchdog too: the journal decides it was clean."""
    line = boot_report.report(fake_run(rsts="get_rsts=0x1020"), power)
    f = fields(line)
    assert f["kind"] == "clean" and f["previous_boot"] == "clean", line
    assert f["prev_shutdown_began"] == "yes" and f["rsts"] == "0x1020", line
    assert f["prev_last_entry"] == "2026-12-10T18:40:00-08:00", line
    assert f["power_reset"] == "0x0" and f["throttled"] == "0x0", line


def test_a_hang_reset_by_the_watchdog_is_a_watchdog_reset(power: Path) -> None:
    """2026-12-10 18:44: the journal just stops, and the reset status has a watchdog bit."""
    f = fields(
        boot_report.report(fake_run(stopped_at=None, began=False, rsts="get_rsts=0x1020"), power)
    )
    assert f["kind"] == "watchdog" and f["previous_boot"] == "unclean", f
    assert f["prev_shutdown_began"] == "no", f


def test_an_unclean_end_without_a_watchdog_reset_is_power_loss(power: Path) -> None:
    f = fields(boot_report.report(fake_run(stopped_at=None, began=False), power))
    assert f["kind"] == "power-loss", f


def test_a_journal_restart_early_in_the_boot_is_not_its_end(power: Path) -> None:
    """journald restarted (setup.sh does, to go persistent) long before the boot ended."""
    run = fake_run(stopped_at=END_US - 3600 * 1_000_000, began=False, rsts="get_rsts=0x20")
    f = fields(boot_report.report(run, power))
    assert f["kind"] == "watchdog" and f["previous_boot"] == "unclean", f


def test_the_first_persistent_boot_reports_only_the_reset_status(power: Path) -> None:
    line = boot_report.report(fake_run(boots=1, rsts="get_rsts=0x1020"), power)
    f = fields(line)
    assert f["kind"] == "unknown" and f["rsts"] == "0x1020", line
    assert '"unavailable(no journal of the previous boot)"' in line, line
    assert "prev_last_entry" not in f


def test_an_unreadable_value_says_so_and_never_guesses(tmp_path: Path) -> None:
    """No vcgencmd and no device-tree cell: each field says why, and the journal still
    decides the kind it can (unclean, not a guessed watchdog or power loss)."""
    run = fake_run(stopped_at=None, began=False, rsts="fail", throttled="oops")
    line = boot_report.report(run, tmp_path)
    assert "kind=unclean " in line, line
    assert 'rsts="unavailable(vcgencmd exited 255: VCHI initialization failed)"' in line, line
    assert 'power_reset="unavailable([Errno 2]' in line, line
    assert "throttled=\"unavailable(vcgencmd get_throttled said 'oops')\"" in line, line
