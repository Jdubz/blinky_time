"""Signed OTA to an ESP32-S3 over its running app (blinky-firmware docs/ESP32S3_OTA.md).

The ESP32-S3 has no Nordic DFU bootloader, so blinky-server's BLE update of an S3 speaks the
firmware's own signed-OTA line protocol over the device's NUS link, the same protocol the
console's updater speaks (blinky-console src/services/firmware/otaClient.ts):

  ota status                        one JSON line {"ota": {...}}
  ota manifest <hex>                the release's signed manifest -> "OK ota ready ..."
  ota chunk <off> <crc16> <b64>     512-byte in-order chunks      -> "OK ota next=N" / "complete"
  ota commit                        verify + switch slot + restart -> "OK ota applying build=N"

The device verifies the Ed25519 signature with the key built into it; this side checks the
unsigned facts first (layout, board 2, load address, build, size, SHA-512 of the app), so a
wrong pair fails here, before the device is asked anything. The running firmware is untouched
until ``commit``: anything that fails before it leaves the device as it was.

GUARDED like the other writes: callable only from inside ``_run_flash_job``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import struct
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ._guard import assert_inside_orchestrator

log = logging.getLogger(__name__)

MANIFEST_LEN = 152
MANIFEST_MAGIC = 0x544F4C42  # "BLOT"
MANIFEST_FORMAT = 1
BOARD_XIAO_ESP32S3_SENSE = 2
ESP32S3_APP_LOAD_ADDR = 0x10000
ESP32S3_MAX_APP_SIZE = 0x330000
# The firmware's MAX_CHUNK (EspOtaUpdater.h): a 512-byte chunk is a ~710-character line,
# inside NusLink's 767-character line buffer.
CHUNK = 512
MANIFEST_TIMEOUT_S = 60.0  # verify + esp_ota_begin
CHUNK_TIMEOUT_S = 15.0  # a write that erases a sector, plus BLE round trips
COMMIT_TIMEOUT_S = 60.0  # esp_ota_end + re-reading the slot (~1.5 MB)
MAX_CRC_RETRIES = 6
MAX_SILENT_CHUNKS = 3

_NEXT_RE = re.compile(r"^OK ota next=(\d+)")
_EXPECTED_RE = re.compile(r"^ERR ota offset expected=(\d+)")
_TOO_SOON_RE = re.compile(r"^ERR ota too-soon wait_ms=(\d+)")


class OtaError(Exception):
    """The update stopped; the message says where and why."""


@dataclass(frozen=True)
class OtaManifest:
    flags: int
    board: int
    build: int
    size: int
    load_addr: int
    sha512: bytes


def parse_manifest(raw: bytes) -> OtaManifest:
    if len(raw) != MANIFEST_LEN:
        raise OtaError(f"OTA manifest is {len(raw)} bytes, expected {MANIFEST_LEN}")
    magic, fmt, flags, board, build, size, load = struct.unpack_from("<IHHIIII", raw)
    if magic != MANIFEST_MAGIC:
        raise OtaError("OTA manifest has the wrong magic")
    if fmt != MANIFEST_FORMAT:
        raise OtaError(f"OTA manifest is format {fmt}, this server reads {MANIFEST_FORMAT}")
    return OtaManifest(flags, board, build, size, load, raw[24:88])


def check_pair(app: bytes, otam: bytes, expected_build: int | None) -> OtaManifest:
    """The unsigned facts of an ESP32-S3 OTA pair; raises OtaError on the first that fails."""
    m = parse_manifest(otam)
    if m.board != BOARD_XIAO_ESP32S3_SENSE:
        raise OtaError(f"OTA manifest is for board {m.board}, not the ESP32-S3 (2)")
    if m.load_addr != ESP32S3_APP_LOAD_ADDR:
        raise OtaError(f"OTA manifest load address 0x{m.load_addr:X}, not 0x10000")
    if expected_build is not None and m.build != expected_build:
        raise OtaError(f"OTA manifest is build {m.build}, the deploy is b{expected_build}")
    if not 0 < m.size <= ESP32S3_MAX_APP_SIZE or m.size != len(app):
        raise OtaError(f"OTA app is {len(app)} bytes, the manifest says {m.size}")
    if hashlib.sha512(app).digest() != m.sha512:
        raise OtaError("OTA app does not match its signed manifest (SHA-512)")
    return m


def crc16(data: bytes) -> int:
    """CRC-16/CCITT as the firmware checks each chunk (blinky-firmware ota/OtaWire.h)."""
    crc = 0xFFFF
    for byte in data:
        crc = ((crc >> 8) & 0xFF) | ((crc << 8) & 0xFFFF)
        crc ^= byte
        crc ^= (crc & 0xFF) >> 4
        crc ^= (crc << 12) & 0xFFFF
        crc ^= ((crc & 0xFF) << 5) & 0xFFFF
    return crc & 0xFFFF


def _is_ota_reply(line: str) -> bool:
    return line.startswith(("OK ota", "ERR ota"))


def _is_status_reply(line: str) -> bool:
    return line.startswith(('{"ota"', "ERR ota"))


async def _reply(protocol: Any, command: str, timeout: float) -> str:
    response: str = await protocol.send_until(command, _is_ota_reply, timeout)
    return response.splitlines()[-1].strip() if response else ""


async def ota_status(protocol: Any) -> dict[str, Any]:
    response: str = await protocol.send_until("ota status", _is_status_reply, 15.0)
    last = response.splitlines()[-1].strip() if response else ""
    if not last.startswith('{"ota"'):
        raise OtaError(f"the device refused `ota status`: {last or 'no reply'}")
    status = json.loads(last)["ota"]
    if status.get("proto") != 1:
        raise OtaError(
            f"the device speaks OTA protocol {status.get('proto')}; this server speaks 1"
        )
    return dict(status)


async def run_ota(
    protocol: Any,
    app: bytes,
    otam: bytes,
    *,
    expected_build: int | None,
    progress: Callable[[int, int], None] | None = None,
) -> int:
    """Install a signed ESP32-S3 OTA pair through ``protocol`` (the device's DeviceProtocol on
    its NUS link). Returns the build the device accepted; it then restarts into it. Resumes an
    interrupted transfer of the same build from the device's own count."""
    assert_inside_orchestrator("run_ota")
    m = check_pair(app, otam, expected_build)
    status = await ota_status(protocol)
    if status.get("maxChunk", 0) < CHUNK:
        raise OtaError(
            f"the device accepts {status.get('maxChunk')}-byte chunks; this sends {CHUNK}"
        )
    if (
        status.get("state") == "receiving"
        and status.get("build") == m.build
        and status.get("size") == m.size
    ):
        off = int(status["next"])
        log.info("ble_ota: resuming build %d at %d of %d bytes", m.build, off, m.size)
    else:
        reply = await _reply(protocol, f"ota manifest {otam.hex()}", MANIFEST_TIMEOUT_S)
        if not reply.startswith("OK ota ready"):
            raise OtaError(f"the device refused the update: {reply or 'no reply'}")
        off = 0
    crc_failures = silent = 0
    while off < m.size:
        piece = app[off : off + CHUNK]
        line = f"ota chunk {off} {crc16(piece):X} {base64.b64encode(piece).decode('ascii')}"
        try:
            reply = await _reply(protocol, line, CHUNK_TIMEOUT_S)
        except TimeoutError:
            # The line may never have ended on the device: ask where it is and go on from there.
            silent += 1
            if silent > MAX_SILENT_CHUNKS:
                raise OtaError(f"no reply to {silent} chunks at byte {off}") from None
            st = await ota_status(protocol)
            if st.get("build") != m.build or st.get("state") not in ("receiving", "complete"):
                raise OtaError("the device lost the transfer (nothing was installed)") from None
            off = m.size if st["state"] == "complete" else int(st["next"])
            continue
        if (found := _NEXT_RE.match(reply)) is not None:
            off, crc_failures, silent = int(found.group(1)), 0, 0
        elif reply.startswith("OK ota complete"):
            off = m.size
        elif (found := _EXPECTED_RE.match(reply)) is not None:
            log.warning("ble_ota: resynchronising at byte %s", found.group(1))
            off = int(found.group(1))
        elif reply.startswith(("ERR ota chunk-crc", "ERR ota bad-chunk")):
            crc_failures += 1  # damaged on the way: resend the same chunk
            if crc_failures > MAX_CRC_RETRIES:
                raise OtaError("chunks keep arriving damaged; the link is too unreliable")
        else:
            raise OtaError(f"the device stopped the transfer at byte {off}: {reply or 'no reply'}")
        if progress is not None:
            progress(off, m.size)
    reply = await _reply(protocol, "ota commit", COMMIT_TIMEOUT_S)
    if (found := _TOO_SOON_RE.match(reply)) is not None:
        # The device refuses a restart before 75 s of uptime (its boot-fail window).
        wait_s = int(found.group(1)) / 1000 + 1
        log.info("ble_ota: device uptime too short to restart; waiting %.0f s", wait_s)
        await asyncio.sleep(wait_s)
        reply = await _reply(protocol, "ota commit", COMMIT_TIMEOUT_S)
    if not reply.startswith("OK ota applying"):
        raise OtaError(f"the device did not install the update: {reply or 'no reply'}")
    return m.build
