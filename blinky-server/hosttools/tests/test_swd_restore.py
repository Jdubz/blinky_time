"""swd_restore.py restores only the chip it was asked for: it reads the chip's FICR id first and
erases nothing when that isn't the expected USB serial (or can't be read), checks the bootloader
kit's sha256 before building an image, refuses overlapping inputs, and runs the steps in
swd_recover.sh's order. OpenOCD is faked; nothing touches hardware."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import swd_image  # noqa: E402
import swd_restore as sr  # noqa: E402

SERIAL = "87DE9B58C90AFE2D"
FICR_OK = "APPROTECTSTATUS=0x00000001\nDEVICEID0=0xc90afe2d\nDEVICEID1=0x87de9b58\n"


def _hex(path: Path, mem: dict[int, int]) -> Path:
    swd_image.write_hex(mem, str(path))
    return path


def _kit(d: Path, tamper: bool = False) -> Path:
    d.mkdir()
    sd = _hex(d / "s140.hex", {a: 0x11 for a in range(0x0, 0x40)} | {a: 0x22 for a in range(0x1000, 0x1040)})
    bl = _hex(d / "bootloader-0.8.0-10-gabcdef1.hex", {a: 0x33 for a in range(0xF4000, 0xF4040)})
    files = {}
    for part, p in (("softdevice", sd), ("bootloader", bl)):
        files[part] = {"name": p.name, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
    if tamper:
        files["bootloader"]["sha256"] = "0" * 64
    (d / "bootloader-kit.json").write_text(json.dumps({"kit": 1, "version": "0.8.0-10-gabcdef1", "files": files}))
    return d


class FakeOcd:
    """Records each OpenOCD session's commands and answers like the real one."""

    def __init__(self, ficr: str = FICR_OK, erase_out: str = "nrf52.cpu device has been successfully erased and unlocked.") -> None:
        self.ficr = ficr
        self.erase_out = erase_out
        self.sessions: list[list[str]] = []

    def __call__(self, *cmds: str, examine: bool = True) -> str:
        self.sessions.append(list(cmds))
        joined = " ".join(cmds)
        if "nrf52_recover" in joined:  # the identity re-check and the erase, one session
            return self.erase_out
        if "DEVICEID0" in joined:
            return self.ficr
        if "APPROTECTSTATUS" in joined:
            return "APPROTECTSTATUS=0x00000001"
        if "program" in joined:
            return "** Verified OK **"
        if "dump_image" in joined:
            for c in cmds:
                if c.startswith("dump_image") and "flash.bin" in c:
                    Path(c.split()[1]).write_bytes(b"\xff" * 0x100000)
            return ""
        return ""

    def steps(self) -> list[str]:
        names = []
        for s in self.sessions:
            j = " ".join(s)
            names.append(
                "erase" if "nrf52_recover" in j else "identity" if "DEVICEID0" in j else "backup"
                if "dump_image" in j else "program" if "program" in j else "reset" if "reset run" in j
                else "approtect" if "APPROTECTSTATUS" in j else j
            )
        return names


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeOcd:
    f = FakeOcd()
    monkeypatch.setattr(sr, "ocd", f)
    monkeypatch.setattr(sr, "LOCK_PATH", tmp_path / "probe.lock")
    monkeypatch.setattr(sr.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(sr.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 1})())
    return f


def test_chip_serial_is_deviceid1_then_deviceid0() -> None:
    assert sr.chip_serial(FICR_OK) == SERIAL


def test_an_unreadable_ficr_is_refused() -> None:
    with pytest.raises(sr.RestoreError, match="locked chip"):
        sr.chip_serial("APPROTECTSTATUS=0x00000000\nread 0x10000060 failed")


def test_a_full_restore_runs_swd_recovers_steps_in_order(fake: FakeOcd, tmp_path: Path) -> None:
    kit = _kit(tmp_path / "kit")
    app = _hex(tmp_path / "app.hex", {a: 0x44 for a in range(0x27000, 0x27100)})
    sr.restore(SERIAL, kit, app, tmp_path / "work", do_backup=True)
    assert fake.steps() == ["identity", "backup", "erase", "program", "reset", "approtect"]
    # The erase session re-checks the chip's id itself, against the expected serial.
    erase_session = " ".join(next(c for c in fake.sessions if "nrf52_recover" in " ".join(c)))
    assert "DEVICEID0" in erase_session and SERIAL in erase_session
    golden = swd_image.read_hex(str(tmp_path / "work" / "golden.hex"))
    assert golden[0x0] == 0x11 and golden[0xF4000] == 0x33 and golden[0x27000] == 0x44
    # The settings page marks bank 0 valid (0x0001) with the app's size, so the bootloader runs it.
    assert golden[0xFF000] == 0x01 and int.from_bytes(bytes(golden[0xFF008 + i] for i in range(4)), "little") == 0x100


def test_another_chip_on_the_probe_is_never_erased(fake: FakeOcd, tmp_path: Path) -> None:
    fake.ficr = "DEVICEID0=0x00000001\nDEVICEID1=0x00000002\n"
    kit = _kit(tmp_path / "kit")
    app = _hex(tmp_path / "app.hex", {0x27000: 1})
    with pytest.raises(sr.RestoreError, match="refusing to erase"):
        sr.restore(SERIAL, kit, app, tmp_path / "work", do_backup=True)
    assert fake.steps() == ["identity"]


def test_a_tampered_kit_stops_before_the_probe(fake: FakeOcd, tmp_path: Path) -> None:
    kit = _kit(tmp_path / "kit", tamper=True)
    app = _hex(tmp_path / "app.hex", {0x27000: 1})
    with pytest.raises(sr.RestoreError, match="sha256"):
        sr.restore(SERIAL, kit, app, tmp_path / "work", do_backup=True)
    assert fake.sessions == []


def test_an_app_that_overlaps_the_bootloader_is_refused(fake: FakeOcd, tmp_path: Path) -> None:
    kit = _kit(tmp_path / "kit")
    app = _hex(tmp_path / "app.hex", {0x27000: 1, 0xF4000: 9})
    with pytest.raises(SystemExit):
        sr.restore(SERIAL, kit, app, tmp_path / "work", do_backup=True)
    assert fake.sessions == []


def test_an_erase_that_doesnt_report_success_stops_the_restore(
    fake: FakeOcd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.erase_out = "recovery failed"
    kit = _kit(tmp_path / "kit")
    app = _hex(tmp_path / "app.hex", {0x27000: 1})
    with pytest.raises(sr.RestoreError, match="erase"):
        sr.restore(SERIAL, kit, app, tmp_path / "work", do_backup=False)
    assert fake.steps() == ["identity", "erase"]


def test_main_refuses_a_serial_that_isnt_an_nrf52840s(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    rc = sr.main(["--serial", "90:70:69:11:F8:10", "--kit", str(tmp_path), "--app", "x", "--work", str(tmp_path)])
    assert rc == 1 and "16 hex digits" in capsys.readouterr().out


def test_a_chip_swapped_between_the_check_and_the_erase_is_refused(fake: FakeOcd, tmp_path: Path) -> None:
    fake.erase_out = "IDENTITY_MISMATCH"  # the erase session's own re-check (Tcl) found another chip
    kit = _kit(tmp_path / "kit")
    app = _hex(tmp_path / "app.hex", {0x27000: 1})
    with pytest.raises(sr.RestoreError, match="no longer"):
        sr.restore(SERIAL, kit, app, tmp_path / "work", do_backup=False)
    assert fake.steps() == ["identity", "erase"]  # nothing programmed


def test_the_deadline_stops_between_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sr, "_deadline", 0.0)  # already passed
    ran: list[object] = []
    monkeypatch.setattr(sr.subprocess, "run", lambda *a, **k: ran.append(a))
    with pytest.raises(sr.RestoreError, match="deadline"):
        sr.ocd("init")
    assert ran == []  # no OpenOCD session started


def test_no_session_starts_that_could_outrun_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """A session may take STEP_TIMEOUT_S: one started closer than that to the deadline would be
    killed by the server mid-write, so it isn't started (#553 review)."""
    monkeypatch.setattr(sr, "_deadline", sr.time.monotonic() + sr.STEP_TIMEOUT_S - 1)
    ran: list[object] = []
    monkeypatch.setattr(sr.subprocess, "run", lambda *a, **k: ran.append(a))
    with pytest.raises(sr.RestoreError, match="deadline"):
        sr.ocd("init")
    assert ran == []
