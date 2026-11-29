"""Signed OTA to an ESP32-S3 over its NUS link (firmware/ble_ota.py, blinky-firmware
docs/ESP32S3_OTA.md): the line protocol against a model of the firmware's receiver, the
transport choice, the image store's signed pair, and the flash job end to end."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import struct
from pathlib import Path
from typing import Any

import pytest

from blinky_server.device import manager as manager_mod
from blinky_server.device.device import Device, DeviceState
from blinky_server.device.manager import FleetManager
from blinky_server.device.protocol import DeviceProtocol
from blinky_server.firmware import ble_ota, images
from blinky_server.firmware._guard import (
    OutsideFlashJobContextError,
    enter_orchestrator_context,
    reset_orchestrator_context,
)
from blinky_server.firmware.flash_job import (
    FlashJobState,
    FlashTransport,
    NoReachableTransport,
    TransportProbe,
    select_transport,
)

from .mock_transport import MockTransport

BUILD = 250
OLD = "b249-00000000"
NEW = f"b{BUILD}-11111111"
MAC = "02:00:5E:10:00:02"


def app_image(n: int = 3000) -> bytes:
    return bytes([0xE9]) + bytes((i * 7 + 1) & 0xFF for i in range(n - 1))


def manifest(app: bytes, *, board: int = 2, build: int = BUILD, load: int = 0x10000) -> bytes:
    body = struct.pack("<IHHIIII", 0x544F4C42, 1, 0, board, build, len(app), load)
    body += hashlib.sha512(app).digest()
    return body + b"\x5a" * 64  # the device checks the signature, not this side


def merged_with(app: bytes) -> bytes:
    img = bytearray(b"\xff" * (0x10000 + len(app)))
    img[0] = 0xE9
    img[12:14] = b"\x09\x00"  # ESP32-S3
    img[0x10000 : 0x10000 + len(app)] = app
    return bytes(img)


class FakeS3(MockTransport):
    """The firmware's EspOtaUpdater as seen over NUS: its replies, then a restart into the new
    image, which confirms itself after ``confirm_after`` status polls (or rolls back)."""

    def __init__(self, *, damage: set[int] | None = None, too_soon: bool = False,
                 rollback: bool = False, confirm_after: int = 1,
                 link: str = "ble") -> None:  # fmt: skip
        super().__init__(transport_type=link)
        self._device_info = {"version": OLD, "platform": "esp32s3", "device": {"configured": True}}
        self.state = "idle"
        self.next = 0
        self.size = 0
        self.build = 0
        self.sha512: bytes = b""
        self.buf = bytearray()
        self.damage = set(damage or ())  # offsets whose first copy arrives damaged
        self.too_soon = too_soon
        self.rollback = rollback
        self.confirm_after = confirm_after
        self.image = "undefined"
        self.status_polls = 0
        self.commits = 0

    def _generate_response(self, command: str) -> str | None:
        cmd = command.strip()
        if cmd == "ota status":
            if self.image == "pending-verify":
                self.status_polls += 1
                if self.status_polls >= self.confirm_after:
                    self.image = "valid"
            return json.dumps({"ota": {"proto": 1, "state": self.state, "next": self.next,
                                       "size": self.size, "build": self.build, "current": 249,
                                       "key": "release", "maxChunk": 512, "mtu": 247,
                                       "running": "app0", "target": "app1",
                                       "image": self.image}})  # fmt: skip
        if cmd.startswith("ota manifest "):
            raw = bytes.fromhex(cmd.split()[2])
            _, _, _, board, build, size, _ = struct.unpack_from("<IHHIIII", raw)
            if board != 2:
                return "ERR ota wrong-board current=249"
            self.state, self.next, self.size, self.build = "receiving", 0, size, build
            self.sha512, self.buf = raw[24:88], bytearray()
            return f"OK ota ready build={build} size={size} chunk=512"
        if cmd.startswith("ota chunk "):
            _, _, off_s, crc_s, b64 = cmd.split(" ", 4)
            off, data = int(off_s), base64.b64decode(b64)
            if off in self.damage:
                self.damage.discard(off)
                return "ERR ota chunk-crc"
            if ble_ota.crc16(data) != int(crc_s, 16):
                return "ERR ota chunk-crc"
            if off != self.next:
                return f"ERR ota offset expected={self.next}"
            self.buf += data
            self.next += len(data)
            if self.next < self.size:
                return f"OK ota next={self.next}"
            if hashlib.sha512(bytes(self.buf)).digest() != self.sha512:
                self.state = "idle"
                return "ERR ota hash-mismatch"
            self.state = "complete"
            return f"OK ota complete size={self.next}"
        if cmd == "ota commit":
            self.commits += 1
            if self.too_soon and self.commits == 1:
                return "ERR ota too-soon wait_ms=10"
            if self.state != "complete":
                return "ERR ota not-complete"
            # Restart into the new slot (or, rolled back, the old one).
            asyncio.get_running_loop().call_soon(self._restart)
            return f"OK ota applying build={self.build}"
        return super()._generate_response(command)

    def _restart(self) -> None:
        self._connected = False
        self.state, self.next, self.size, self.build = "idle", 0, 0, 0
        if self.rollback:
            self.image = "valid"  # the bootloader went back to the old, confirmed slot
        else:
            self._device_info = {**self._device_info, "version": NEW}
            self.image = "pending-verify"


@pytest.fixture
def orchestrator() -> Any:
    token = enter_orchestrator_context()
    yield
    reset_orchestrator_context(token)


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(manager_mod, "BLE_OTA_VERIFY_POLL_S", 0.0)
    monkeypatch.setattr(manager_mod, "BLE_OTA_VERIFY_POLLS", 10)
    monkeypatch.setattr("blinky_server.device.protocol.BLE_RESPONSE_LINE_TIMEOUT_S", 0.05)


async def connected(dev: FakeS3) -> DeviceProtocol:
    proto = DeviceProtocol(dev)
    await dev.connect()
    return proto


# -- the line protocol -----------------------------------------------------------------------


async def test_installs_the_pair_chunk_by_chunk(orchestrator: Any) -> None:
    app, dev = app_image(), FakeS3()
    seen: list[tuple[int, int]] = []
    build = await ble_ota.run_ota(await connected(dev), app, manifest(app), expected_build=BUILD,
                                  progress=lambda o, t: seen.append((o, t)))  # fmt: skip
    assert build == BUILD and dev.commits == 1
    assert seen[-1] == (len(app), len(app)) and len(seen) == -(-len(app) // ble_ota.CHUNK)


async def test_a_damaged_chunk_is_resent(orchestrator: Any) -> None:
    app, dev = app_image(), FakeS3(damage={512, 1024})
    await ble_ota.run_ota(await connected(dev), app, manifest(app), expected_build=BUILD)
    assert dev.commits == 1


async def test_a_commit_too_soon_waits_and_retries(orchestrator: Any) -> None:
    app, dev = app_image(), FakeS3(too_soon=True)
    await ble_ota.run_ota(await connected(dev), app, manifest(app), expected_build=BUILD)
    assert dev.commits == 2


async def test_resumes_an_interrupted_transfer_of_the_same_build(orchestrator: Any) -> None:
    app, dev = app_image(), FakeS3()
    proto = await connected(dev)
    await proto.send_until(f"ota manifest {manifest(app).hex()}", ble_ota._is_ota_reply, 5)
    first = app[:512]
    line = f"ota chunk 0 {ble_ota.crc16(first):X} {base64.b64encode(first).decode()}"
    await proto.send_until(line, ble_ota._is_ota_reply, 5)
    await ble_ota.run_ota(proto, app, manifest(app), expected_build=BUILD)
    assert sum(c.startswith("ota manifest") for c in dev.sent_commands) == 1  # not restarted
    assert not any(c.startswith("ota chunk 0 ") for c in dev.sent_commands[2:])


async def test_a_device_refusal_stops_it(orchestrator: Any) -> None:
    app, dev = app_image(), FakeS3()
    dev._generate_response = lambda cmd: (  # type: ignore[method-assign]
        "ERR ota not-newer current=250" if cmd.startswith("ota manifest") else FakeS3._generate_response(dev, cmd)
    )  # fmt: skip
    with pytest.raises(ble_ota.OtaError, match="not-newer"):
        await ble_ota.run_ota(await connected(dev), app, manifest(app), expected_build=BUILD)
    assert dev.commits == 0


@pytest.mark.parametrize(
    ("otam", "why"),
    [
        (lambda a: manifest(a, board=1, load=0x27000), "board 1"),
        (lambda a: manifest(a, load=0x27000), "load address"),
        (lambda a: manifest(a, build=BUILD + 1), "build 251"),
        (lambda a: manifest(a[:-1] + b"\x00"), "SHA-512"),
        (lambda a: manifest(a)[:-1], "151 bytes"),
    ],
)
async def test_a_wrong_pair_fails_before_the_device_is_asked(orchestrator: Any, otam: Any,
                                                             why: str) -> None:  # fmt: skip
    app, dev = app_image(), FakeS3()
    with pytest.raises(ble_ota.OtaError, match=why):
        await ble_ota.run_ota(await connected(dev), app, otam(app), expected_build=BUILD)
    assert dev.sent_commands == []


async def test_run_ota_is_guarded() -> None:
    app, dev = app_image(), FakeS3()
    with pytest.raises(OutsideFlashJobContextError):
        await ble_ota.run_ota(await connected(dev), app, manifest(app), expected_build=BUILD)


def test_crc16_matches_the_firmware() -> None:
    # CRC-16/CCITT-FALSE check value ("123456789" -> 0x29B1): the firmware's byte-swap form.
    assert ble_ota.crc16(b"123456789") == 0x29B1


# -- transport choice ------------------------------------------------------------------------


def probe(**kw: Any) -> TransportProbe:
    return TransportProbe(has_usb_app=False, has_ble_dfu_advert=False, platform="esp32s3", **kw)


def test_an_s3_on_ble_alone_takes_signed_ota() -> None:
    assert select_transport(probe(has_ble_app=True, has_signed_ota=True)) is FlashTransport.BLE_OTA


def test_usb_still_wins_for_an_s3() -> None:
    p = probe(has_ble_app=True, has_signed_ota=True, has_usb_esp32=True)
    assert select_transport(p) is FlashTransport.ESPTOOL


def test_an_s3_on_ble_with_an_unsigned_image_is_refused() -> None:
    with pytest.raises(NoReachableTransport, match="signed stable release"):
        select_transport(probe(has_ble_app=True))


def test_asked_for_signed_ota_an_s3_takes_it_over_its_app_link() -> None:
    p = probe(has_usb_esp32=True, has_signed_ota=True, ota_requested=True)
    with pytest.raises(NoReachableTransport, match="neither its USB serial link nor NUS"):
        select_transport(p)
    p = TransportProbe(has_usb_app=True, has_ble_dfu_advert=False, platform="esp32s3",
                       has_usb_esp32=True, has_signed_ota=True, ota_requested=True)  # fmt: skip
    assert select_transport(p) is FlashTransport.SERIAL_OTA
    p = probe(has_ble_app=True, has_signed_ota=True, ota_requested=True)
    assert select_transport(p) is FlashTransport.BLE_OTA
    with pytest.raises(NoReachableTransport, match="no signed OTA pair"):
        select_transport(probe(has_usb_esp32=True, ota_requested=True))


def test_an_nrf52840_never_takes_signed_ota() -> None:
    p = TransportProbe(has_usb_app=False, has_ble_dfu_advert=False, has_ble_app=True,
                       has_signed_ota=True)  # fmt: skip
    assert select_transport(p) is FlashTransport.BLE_DFU


# -- the image store's signed pair -----------------------------------------------------------


def stored_s3(app: bytes) -> Path:
    return images.store(merged_with(app), version=NEW, stable=True, source="deploy").path


def test_the_pair_is_stored_with_its_image_and_rechecked() -> None:
    app = app_image()
    s3 = stored_s3(app)
    assert images.ota_pair(s3) is None
    images.attach_ota(s3, app, manifest(app))
    assert images.ota_pair(s3) == (app, manifest(app))
    side = s3.with_suffix(images.OTA_APP_SUFFIX)
    side.chmod(0o644)
    side.write_bytes(app[:-1] + b"\x00")
    assert images.ota_pair(s3) is None  # damaged on disk: refused, and logged


def test_a_pair_of_another_build_is_refused() -> None:
    app = app_image()
    with pytest.raises(ValueError, match=r"not .*app at 0x10000"):
        images.attach_ota(stored_s3(app), app_image(2000), manifest(app_image(2000)))


# -- the flash job ---------------------------------------------------------------------------


def ble_s3(fleet: FleetManager, dev: FakeS3) -> Device:
    d = Device(MAC, MAC, "esp32s3", dev)
    d.state = DeviceState.PRESENT
    d.ble_address = MAC
    fleet._devices[MAC] = d
    return d


@pytest.fixture
def fleet() -> FleetManager:
    return FleetManager(enable_ble=False, enable_serial=False, staging=True)


async def test_flash_job_sends_the_pair_and_waits_for_confirmation(fleet: FleetManager) -> None:
    app, dev = app_image(), FakeS3(confirm_after=3)
    ble_s3(fleet, dev)
    s3 = stored_s3(app)
    images.attach_ota(s3, app, manifest(app))
    job = await fleet.flash_device(MAC, s3, expected_version=NEW)
    await job.wait_until_terminal(timeout=10.0)
    assert job.state is FlashJobState.COMPLETED, job.error
    assert job.transport is FlashTransport.BLE_OTA
    assert dev.image == "valid" and not dev.is_connected  # no GATT link left behind
    assert MAC not in fleet._reconnect_blackout


async def test_flash_job_reports_a_rollback(fleet: FleetManager) -> None:
    app, dev = app_image(), FakeS3(rollback=True)
    ble_s3(fleet, dev)
    s3 = stored_s3(app)
    images.attach_ota(s3, app, manifest(app))
    job = await fleet.flash_device(MAC, s3, expected_version=NEW)
    await job.wait_until_terminal(timeout=10.0)
    assert job.state is FlashJobState.FAILED
    assert f"reports {OLD}, expected {NEW}" in (job.error or "")


async def test_an_unsigned_s3_image_is_not_sent_over_ble(fleet: FleetManager) -> None:
    app, dev = app_image(), FakeS3()
    ble_s3(fleet, dev)
    job = await fleet.flash_device(MAC, stored_s3(app), expected_version=NEW)
    await job.wait_until_terminal(timeout=10.0)
    assert job.state is FlashJobState.FAILED and "signed stable release" in (job.error or "")
    assert dev.sent_commands == []


def serial_s3(fleet: FleetManager, dev: FakeS3) -> Device:
    d = Device(MAC, MAC, "esp32s3", dev)
    d.state = DeviceState.CONNECTED
    fleet._devices[MAC] = d
    return d


async def test_asked_for_ota_a_usb_s3_takes_the_pair_over_serial(fleet: FleetManager) -> None:
    """The bench test's path: an S3 on USB, whose image has a signed pair, takes it over its
    serial app link when the flash asks for OTA, and keeps the link (no reopen of the port,
    which could reset it before it confirms the image)."""
    app, dev = app_image(), FakeS3(confirm_after=3, link="serial")
    serial_s3(fleet, dev)
    await dev.connect()
    s3 = stored_s3(app)
    images.attach_ota(s3, app, manifest(app))
    job = await fleet.flash_device(MAC, s3, expected_version=NEW, ota=True)
    await job.wait_until_terminal(timeout=10.0)
    assert job.state is FlashJobState.COMPLETED, job.error
    assert job.transport is FlashTransport.SERIAL_OTA
    assert dev.image == "valid" and dev.is_connected
    # No reconnect on the kept link: the record takes the new image's json info itself.
    assert fleet._devices[MAC].version == NEW
    assert MAC not in fleet._reconnect_blackout


async def test_asked_for_ota_an_unsigned_image_is_refused(fleet: FleetManager) -> None:
    app, dev = app_image(), FakeS3(link="serial")
    serial_s3(fleet, dev)
    await dev.connect()
    job = await fleet.flash_device(MAC, stored_s3(app), expected_version=NEW, ota=True)
    await job.wait_until_terminal(timeout=10.0)
    assert job.state is FlashJobState.FAILED and "no signed OTA pair" in (job.error or "")
    assert dev.sent_commands == []
