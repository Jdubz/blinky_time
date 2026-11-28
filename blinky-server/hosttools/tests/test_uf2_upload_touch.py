"""The UF2 tool's 1200-baud touch goes only to the device it was asked to flash: with two chips
on USB (the box's nRF52840 and ESP32-S3) a bare /dev/ttyACMn can name the other chip after a
re-enumeration (blinky-firmware#120), and the touch resets whatever it opens."""

from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

# [blinky_time: hosttools/, the vendored copies]
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import uf2_upload  # noqa: E402

NRF_SN = "0123456789ABCDEF"  # placeholder serials, not a real chip's
S3_SN = "00:00:5E:00:53:01"


@pytest.fixture
def up() -> ModuleType:
    return uf2_upload


def _ports(up: ModuleType, monkeypatch: pytest.MonkeyPatch, *ports: SimpleNamespace) -> None:
    monkeypatch.setattr(up.serial.tools.list_ports, "comports", lambda: list(ports))
    # No /dev/serial/by-id in the test: the verified port is returned as is.
    monkeypatch.setattr(up, "_resolve_by_id_path", lambda dev: f"by-id:{dev}")


def nrf(dev: str) -> SimpleNamespace:
    return SimpleNamespace(device=dev, vid=0x2886, pid=0x8045, serial_number=NRF_SN)


def s3(dev: str) -> SimpleNamespace:
    return SimpleNamespace(device=dev, vid=0x303A, pid=0x1001, serial_number=S3_SN)


def test_the_touch_goes_to_the_devices_own_stable_path(
    up: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ports(up, monkeypatch, s3("/dev/ttyACM0"), nrf("/dev/ttyACM1"))
    assert up.touch_target("/dev/ttyACM1", NRF_SN) == "by-id:/dev/ttyACM1"


def test_a_swapped_port_now_on_the_s3_is_refused(
    up: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The nRF52840 was on ttyACM0; after re-enumeration ttyACM0 is the ESP32-S3.
    _ports(up, monkeypatch, s3("/dev/ttyACM0"), nrf("/dev/ttyACM1"))
    assert up.touch_target("/dev/ttyACM0", NRF_SN) is None


def test_another_nrf_with_a_different_serial_is_refused(
    up: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = SimpleNamespace(device="/dev/ttyACM0", vid=0x2886, pid=0x8045, serial_number="F" * 16)
    _ports(up, monkeypatch, other)
    assert up.touch_target("/dev/ttyACM0", NRF_SN) is None


def test_a_gone_port_or_an_unknown_serial_is_refused(
    up: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ports(up, monkeypatch, s3("/dev/ttyACM0"))
    assert up.touch_target("/dev/ttyACM1", NRF_SN) is None
    _ports(up, monkeypatch, nrf("/dev/ttyACM1"))
    assert up.touch_target("/dev/ttyACM1", None) is None


def test_a_by_id_path_is_matched_through_its_target(
    up: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    link = tmp_path / "usb-Seeed_XIAO_nRF52840_Sense_0123456789ABCDEF-if00"
    link.symlink_to("/dev/ttyACM1")
    _ports(up, monkeypatch, s3("/dev/ttyACM0"), nrf("/dev/ttyACM1"))
    assert up.touch_target(str(link), NRF_SN) == "by-id:/dev/ttyACM1"
