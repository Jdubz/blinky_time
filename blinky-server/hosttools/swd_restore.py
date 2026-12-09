#!/usr/bin/env python3
"""swd_restore.py - restore the test box's nRF52840 over SWD (blinky_time's own tool; docs/TEST_BOX.md,
"Recovery chain"). The last tier, after USB recovery has given up.

blinky-server runs it from its single flash path (``firmware/swd_restore.py``, reached only through
``FleetManager.flash_device`` with the SWD transport). Nothing else should run it against a chip the
server owns; by hand, blinky-firmware's ``scripts/swd_recover.sh`` is the same procedure.

The probe is the XIAO Debug Mate the chip sits in (CMSIS-DAP; OpenOCD, since pyOCD can't open it). It
has no reset line and an empty USB serial, so the box supports ONE probe, and the chip it reaches is
identified by reading the chip itself:

  1. identity  the chip's FICR DEVICEID (no halt, so a reset-looping chip reads too) must be the USB
               serial the server knows it by (DEVICEID1 then DEVICEID0, hex). Anything else, or an
               unreadable FICR (a locked chip), and nothing is written.
  2. kit       the bootloader kit (blinky-firmware's release ``bootloader-<version>``) and the app hex
               are checked: each kit file against bootloader-kit.json's sha256, the app has data in
               the app region.
  3. image     golden.hex = SoftDevice (with the MBR) + bootloader + app + a settings page marking the
               app valid (swd_image.py, vendored), overlaps refused. The same image swd_recover.sh
               restore programs.
  4. backup    flash, UICR and FICR dumped to WORK/backup (best effort: a fast reset loop can defeat
               the halt; a failure is a WARN, not a stop, as in swd_recover.sh).
  5. erase     CTRL-AP ERASEALL (nrf52_recover): needs no halt, unlocks, clears everything.
  6. program   golden.hex written and verified ("Verified OK").
  7. reset     into the app.

Every OpenOCD step retries (5 attempts) when examination races a reset-looping chip. A second
OpenOCD on the probe wedges it, so the tool refuses to start while one runs and holds a lock file for
its whole run. Output lines the server reads:
  [PASS] ...    a step done
  WARN: ...     a best-effort step that didn't work (the backup)
  ERROR: ...    the reason for a refusal or a failure (exit 1)
Standard library only.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import swd_image

OCD = [
    "openocd",
    "-f",
    "interface/cmsis-dap.cfg",
    "-c",
    "transport select swd",
    "-c",
    "adapter speed 1000",
    "-f",
    "target/nordic/nrf52.cfg",
]
TRIES = 5
STEP_TIMEOUT_S = 120  # one OpenOCD session; the longest, program + verify of ~1 MB, takes ~100 s
# One fixed path for everyone who drives the probe (this tool, blinky-firmware's swd_recover.sh):
# not XDG_RUNTIME_DIR, which the server's service has none of and a login shell does.
LOCK_PATH = Path("/tmp/blinky-swd-probe.lock")
# The whole restore's deadline (--deadline-s): the server kills the tool a little after it, so the
# tool stops between OpenOCD sessions on its own rather than mid-write: it starts no session that
# could run past it (STEP_TIMEOUT_S).
_deadline = float("inf")
KIT_SCHEMA = 1

# FICR reads through the MEM-AP with no halt (as swd_recover.sh probe): DEVICEID0 0x10000060, DEVICEID1
# 0x10000064. A failed read is retried; three failures fail the read.
IDENTITY_TCL = """
proc rd1 {a} { nrf52.dap apreg 0 0x00 0x23000002; nrf52.dap apreg 0 0x04 $a; return [nrf52.dap apreg 0 0x0c] }
proc rd {a} { for {set k 0} {$k < 3} {incr k} { if {![catch {set v [rd1 $a]}]} {return $v} }; error "read $a failed" }
echo "APPROTECTSTATUS=[nrf52.dap apreg 1 0xc]"
echo "DEVICEID0=[rd 0x10000060]"
echo "DEVICEID1=[rd 0x10000064]"
"""


class RestoreError(Exception):
    pass


def ocd(*cmds: str, examine: bool = True) -> str:
    """Run one OpenOCD session (the commands, then shutdown); retry when examination races the chip."""
    pre = [] if examine else ["-c", "nrf52.cpu configure -defer-examine"]
    args = [*OCD, *pre]
    for c in cmds:
        args += ["-c", c]
    args += ["-c", "shutdown"]
    out = ""
    for attempt in range(1, TRIES + 1):
        if time.monotonic() + STEP_TIMEOUT_S > _deadline:
            raise RestoreError(
                "the restore's deadline is too near for another OpenOCD session: stopping between "
                "sessions"
            )
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=STEP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            out = f"openocd timed out after {STEP_TIMEOUT_S} s"
            continue
        out = r.stdout + r.stderr
        if (
            r.returncode == 0
            and "Examination failed" not in out
            and "Target not examined" not in out
        ):
            return out
        print(f"  (openocd attempt {attempt}/{TRIES} failed, retrying)", flush=True)
    raise RestoreError(f"openocd failed {TRIES} times: {out.strip()[-400:]}")


def chip_serial(out: str) -> str:
    vals = dict(re.findall(r"(DEVICEID[01])=(0x[0-9a-fA-F]+)", out))
    if set(vals) != {"DEVICEID0", "DEVICEID1"}:
        raise RestoreError(
            "could not read the chip's FICR DEVICEID (locked chip, or no chip on the probe); "
            "nothing written: " + out.strip()[-300:]
        )
    return f"{int(vals['DEVICEID1'], 16):08X}{int(vals['DEVICEID0'], 16):08X}"


def check_identity(expect_serial: str) -> None:
    got = chip_serial(ocd("init", IDENTITY_TCL, examine=False))
    if got != expect_serial.upper():
        raise RestoreError(
            f"the chip on the probe is {got}, not {expect_serial.upper()}: refusing to erase it"
        )
    print(f"[PASS] the probe reaches {got}", flush=True)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def kit_files(kit_dir: Path) -> tuple[str, Path, Path]:
    """(version, softdevice hex, bootloader hex), each checked against bootloader-kit.json."""
    try:
        kit = json.loads((kit_dir / "bootloader-kit.json").read_text())
    except (OSError, ValueError) as e:
        raise RestoreError(f"no readable bootloader-kit.json in {kit_dir}: {e}") from e
    if kit.get("kit") != KIT_SCHEMA:
        raise RestoreError(f"bootloader kit schema {kit.get('kit')!r}, expected {KIT_SCHEMA}")
    paths = []
    for part in ("softdevice", "bootloader"):
        entry = kit.get("files", {}).get(part) or {}
        name, want = entry.get("name"), entry.get("sha256")
        if not name or not want or "/" in name:
            raise RestoreError(f"bootloader-kit.json: bad {part} entry {entry!r}")
        p = kit_dir / name
        if not p.is_file():
            raise RestoreError(f"bootloader kit file missing: {p}")
        if _sha256(p) != want:
            raise RestoreError(f"{p}: sha256 does not match bootloader-kit.json")
        paths.append(p)
    print(f"[PASS] bootloader kit {kit['version']} verified", flush=True)
    return kit["version"], paths[0], paths[1]


def app_size(app_hex: Path) -> int:
    mem = swd_image.read_hex(str(app_hex))
    app = [a for a in mem if swd_image.APP_START <= a < 0xF4000]
    if not app:
        raise RestoreError(f"{app_hex} has no data in the app region (0x27000..)")
    return max(app) + 1 - swd_image.APP_START


def build_golden(work: Path, sd: Path, bl: Path, app: Path) -> Path:
    settings = work / "settings.hex"
    sys.argv = ["swd_image.py", "settings", str(settings), "--app-size", str(app_size(app))]
    swd_image.main()
    golden = work / "golden.hex"
    sys.argv = ["swd_image.py", "merge", str(golden), str(sd), str(bl), str(app), str(settings)]
    swd_image.main()  # exits non-zero on an overlap
    print(f"[PASS] golden image {golden}", flush=True)
    return golden


def backup(work: Path) -> None:
    d = work / "backup"
    d.mkdir(parents=True, exist_ok=True)
    try:
        ocd(
            "init",
            "reset halt",
            f"dump_image {d}/flash.bin 0x0 0x100000",
            f"dump_image {d}/uicr.bin 0x10001000 0x400",
            f"dump_image {d}/ficr.bin 0x10000000 0x400",
        )
        if (d / "flash.bin").stat().st_size != 0x100000:
            raise RestoreError("the flash dump is short (the chip reset mid-read?)")
    except (RestoreError, OSError) as e:
        print(f"WARN: backup failed ({e}); continuing", flush=True)
        return
    print(f"[PASS] backup in {d}", flush=True)


def erase_program_reset(golden: Path, expect_serial: str) -> None:
    # The identity read again and the erase in ONE session: nothing (another probe, a swap) can
    # come between the check and the mass erase.
    want = expect_serial.upper()
    out = ocd(
        "init",
        IDENTITY_TCL
        + f"""
if {{[format "%08X%08X" [rd 0x10000064] [rd 0x10000060]] ne "{want}"}} {{ echo "IDENTITY_MISMATCH"; shutdown error }}
nrf52_recover
""",
        examine=False,
    )
    if "IDENTITY_MISMATCH" in out:
        raise RestoreError(f"the chip on the probe is no longer {want}: refusing to erase it")
    if "successfully erased" not in out:
        raise RestoreError("CTRL-AP erase did not report success: " + out.strip()[-300:])
    print("[PASS] erased (CTRL-AP)", flush=True)
    out = ocd("init", "reset halt", f"program {golden} verify")
    if "Verified OK" not in out:
        raise RestoreError("program/verify failed: " + out.strip()[-300:])
    print("[PASS] programmed and verified", flush=True)
    ocd("init", "reset run")
    print("[PASS] reset into the app", flush=True)
    # A newer nRF52840 revision locks its access port again at reset unless the firmware opens it:
    # then the next FICR read (the identity check) refuses and no later restore can run. Say so now.
    try:
        st = ocd("init", 'echo "APPROTECTSTATUS=[nrf52.dap apreg 1 0xc]"', examine=False)
        if "APPROTECTSTATUS=0x00000000" in st:
            print("WARN: the chip's access port is locked after the restore: a later SWD restore can't verify it", flush=True)
    except RestoreError as e:
        print(f"WARN: couldn't read the access port's state after the restore ({e})", flush=True)


@contextlib.contextmanager
def probe_lock() -> Iterator[None]:
    if not shutil.which("openocd"):
        raise RestoreError("openocd is not installed")
    if subprocess.run(["pgrep", "-x", "openocd"], capture_output=True).returncode == 0:
        raise RestoreError("another openocd is running: two sessions on one probe wedge it")
    with open(LOCK_PATH, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            raise RestoreError(f"the SWD probe is in use ({LOCK_PATH} is locked)") from e
        yield


def restore(expect_serial: str, kit_dir: Path, app: Path, work: Path, do_backup: bool) -> None:
    work.mkdir(parents=True, exist_ok=True)
    _, sd, bl = kit_files(kit_dir)
    golden = build_golden(work, sd, bl, app)
    with probe_lock():
        check_identity(expect_serial)
        if do_backup:
            backup(work)
        erase_program_reset(golden, expect_serial)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--serial", required=True, help="the chip's USB serial (its id on the server)")
    ap.add_argument("--kit", required=True, type=Path, help="the bootloader kit directory")
    ap.add_argument("--app", required=True, type=Path, help="the app hex (a stable release's)")
    ap.add_argument("--work", required=True, type=Path, help="work directory (image, backup)")
    ap.add_argument("--no-backup", action="store_true")
    ap.add_argument("--deadline-s", type=float, default=0, help="start no OpenOCD session that could run past this long (0: no deadline)")
    args = ap.parse_args(argv)
    global _deadline
    _deadline = time.monotonic() + args.deadline_s if args.deadline_s > 0 else float("inf")
    if not re.fullmatch(r"[0-9A-Fa-f]{16}", args.serial):
        print(f"ERROR: {args.serial!r} is not an nRF52840 USB serial (16 hex digits)", flush=True)
        return 1
    try:
        restore(args.serial, args.kit, args.app, args.work, not args.no_backup)
    except RestoreError as e:
        print(f"ERROR: {e}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
