"""swd_image.read_hex refuses malformed Intel HEX instead of building an image from it: a record
whose length doesn't match its byte count, and an address written twice in one file (the merge
only checks clashes between files)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import swd_image  # noqa: E402


def _record(rtype: int, addr: int, payload: bytes) -> str:
    body = bytes([len(payload), (addr >> 8) & 0xFF, addr & 0xFF, rtype]) + payload
    return ":" + (body + bytes([(-sum(body)) & 0xFF])).hex().upper()


EOF_RECORD = _record(1, 0, b"")


def test_a_well_formed_hex_round_trips(tmp_path: Path) -> None:
    mem = {0x27000 + i: i & 0xFF for i in range(40)}
    swd_image.write_hex(mem, str(tmp_path / "a.hex"))
    assert swd_image.read_hex(str(tmp_path / "a.hex")) == mem


def test_a_short_record_is_refused(tmp_path: Path) -> None:
    # Byte count says 4 data bytes, but only 3 follow before the checksum byte. The checksum is
    # made to sum to zero, so only the length check can catch it.
    body = bytes([4, 0x00, 0x10, 0, 0xAA, 0xBB, 0xCC])
    short = ":" + (body + bytes([(-sum(body)) & 0xFF])).hex().upper()
    (tmp_path / "s.hex").write_text(short + "\n" + EOF_RECORD + "\n")
    with pytest.raises(SystemExit, match="record length"):
        swd_image.read_hex(str(tmp_path / "s.hex"))


def test_an_address_written_twice_is_refused(tmp_path: Path) -> None:
    lines = [_record(0, 0x0100, b"\x01\x02"), _record(0, 0x0101, b"\x03"), EOF_RECORD]
    (tmp_path / "d.hex").write_text("\n".join(lines) + "\n")
    with pytest.raises(SystemExit, match="written twice"):
        swd_image.read_hex(str(tmp_path / "d.hex"))
