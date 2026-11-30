"""Nothing opens a port a flash owns (2026-11-30, the test box): after a server restart the
resumed flash workflow started esptool on the ESP32-S3 while discovery, to which every chip was
new, was half-way through connecting it. SerialTransport.connect() awaits between opening the
port for DTR and opening it for good, so the flash's disconnect() found nothing open and the
connect then opened the port (toggling DTR) under esptool: the write died mid-app."""

from __future__ import annotations

import asyncio
import termios
from typing import Any, ClassVar

import pytest

from blinky_server.device.device import DeviceState
from blinky_server.device.manager import FleetManager
from blinky_server.transport import serial_transport
from blinky_server.transport.discovery import DiscoveredDevice
from blinky_server.transport.serial_transport import ConnectCancelledError, SerialTransport


class _Port:
    """A serial.Serial stand-in that records every open."""

    opens: ClassVar[list[str]] = []

    def __init__(self, port: str, baud: int, timeout: float) -> None:
        _Port.opens.append(port)
        self.fd = -1
        self.is_open = True
        self.dtr = False

    def close(self) -> None:
        self.is_open = False


@pytest.fixture
def ports(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    _Port.opens = []
    monkeypatch.setattr(serial_transport.serial, "Serial", _Port)

    def no_attrs(fd: int) -> Any:
        raise termios.error("not a tty")

    monkeypatch.setattr(serial_transport.termios, "tcgetattr", no_attrs)
    monkeypatch.setattr(serial_transport, "INIT_DELAY_S", 0.2)
    return _Port.opens


async def test_a_disconnect_cancels_a_connect_in_flight(ports: list[str]) -> None:
    t = SerialTransport("/dev/ttyFAKE0")
    connecting = asyncio.create_task(t.connect())
    await asyncio.sleep(0.05)  # inside the init delay: only the DTR open has happened
    assert ports == ["/dev/ttyFAKE0"]
    await t.disconnect()  # the flash releasing the device
    with pytest.raises(ConnectCancelledError):
        await connecting
    assert ports == ["/dev/ttyFAKE0"]  # never opened again under the flash
    assert not t.is_connected


async def test_discovery_leaves_a_new_device_a_flash_owns_unconnected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fleet = FleetManager(enable_ble=False, enable_serial=True)
    disc = DiscoveredDevice("S3CHIP000001", "esp32s3", "serial", "/dev/ttyFAKE1")

    async def discover_all(**_: Any) -> list[DiscoveredDevice]:
        return [disc]

    connects: list[str] = []

    async def never_connect(self: Any) -> None:
        connects.append(self.id)

    monkeypatch.setattr("blinky_server.device.manager.discover_all", discover_all)
    monkeypatch.setattr("blinky_server.device.device.Device.connect", never_connect)

    fleet._device_in_flight.add(fleet.resolve_canonical("S3CHIP000001"))  # a resumed flash
    await fleet._discover_and_connect()
    device = fleet.get_device("S3CHIP000001")
    assert device is not None and device.state != DeviceState.CONNECTED
    assert connects == []

    fleet._device_in_flight.clear()
    fleet.hold_reconnect("S3CHIP000001", 60)  # a held device is owned the same way
    fleet._devices.clear()
    await fleet._discover_and_connect()
    assert connects == []

    fleet.resume_reconnect("S3CHIP000001")
    fleet._devices.clear()
    await fleet._discover_and_connect()
    assert connects == ["S3CHIP000001"]  # free again: connected as before
