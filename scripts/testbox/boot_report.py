#!/usr/bin/env python3
"""One journal line per boot: how the box's previous boot ended (docs/TEST_BOX.md, "Memory and logs").

Run once at boot by blinky-boot-report.service (installed and enabled by deploy.py). The line
lands in Loki ({unit="blinky-boot-report.service"}; `| logfmt` splits it), so every reboot is
classified without anyone at the box:

    boot report: kind=watchdog previous_boot=unclean prev_last_entry=... prev_shutdown_began=no
        rsts=0x1020 power_reset=0x0 throttled=0x0

``kind``, from the previous boot's journal (persistent since 2026-12-10: setup.sh's
journald drop-in) and the SoC's reset status:

- ``clean``: the previous boot shut down (its journal ends with journald's "journal stopped").
- ``watchdog``: it didn't, and the SoC reset through its watchdog (a hang that systemd's
  RuntimeWatchdogSec or the firmware's watchdog caught).
- ``power-loss``: it didn't, and the reset was a power-on (the supply dropped or was pulled).
- ``unknown``: no journal of the previous boot (the first boot with a persistent journal),
  so only the reset status is reported.

A clean ``reboot`` also resets the Pi through the watchdog, which is why the journal, not
``rsts``, decides whether a boot ended cleanly. A value that can't be read is reported as
``unavailable(<why>)``, never guessed.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

# systemd's catalog (MESSAGE_ID): journald closed its files (the last thing a clean shutdown
# writes) and a shutdown was initiated (logind).
JOURNAL_STOPPED = "d93fb3c9c24d451a97cea615ce59c00b"
SHUTDOWN_BEGAN = "98268866d1d54a499c4e98921d93bc40"
# How close to the previous boot's last entry its "journal stopped" must be to count as the end
# of that boot, not a journald restart part-way through it.
STOP_NEAR_END_S = 5.0
# PM_RSTS (vcgencmd get_rsts): the watchdog reset bits (HADWRQ, HADWRF, HADWRH) and power-on.
RSTS_WATCHDOG = 0x70
RSTS_POWER_ON = 0x1000
POWER_DIR = Path("/proc/device-tree/chosen/power")
POWER_FIELDS = ("power_reset",)

Run = Callable[[list[str]], str]


def run(cmd: list[str]) -> str:
    """stdout of ``cmd``; raises on a non-zero exit, with its stderr."""
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"{cmd[0]} exited {r.returncode}: {(r.stderr or r.stdout).strip()}")
    return r.stdout


def vcgencmd(arg: str, key: str, run: Run = run) -> int:
    """``vcgencmd <arg>``'s ``key=0x...`` value."""
    out = run(["vcgencmd", arg]).strip()
    name, _, value = out.partition("=")
    if name != key or not value:
        raise RuntimeError(f"vcgencmd {arg} said {out!r}")
    return int(value, 16)


def device_tree_u32(path: Path) -> int:
    """A device-tree cell: a big-endian u32."""
    raw = path.read_bytes()
    if len(raw) != 4:
        raise RuntimeError(f"{path} has {len(raw)} bytes, not 4")
    return int.from_bytes(raw, "big")


def previous_boot(run: Run = run) -> dict[str, object]:
    """How the previous boot's journal ends: {known} False when there is none, else {known,
    clean, shutdown_began, last} (last: its final entry's time, ISO 8601)."""
    boots = json.loads(run(["journalctl", "--list-boots", "-o", "json"]) or "[]")
    if len(boots) < 2:
        return {"known": False}

    def entries(*match: str) -> list[dict[str, str]]:
        out = run(["journalctl", "-b", "-1", "-o", "json", "--no-pager", *match])
        return [json.loads(line) for line in out.splitlines() if line.strip()]

    last = entries("-n", "1")
    if not last:
        return {"known": False}
    end_us = int(last[-1]["__REALTIME_TIMESTAMP"])
    stops = [int(e["__REALTIME_TIMESTAMP"]) for e in entries(f"MESSAGE_ID={JOURNAL_STOPPED}")]
    began = bool(entries(f"MESSAGE_ID={SHUTDOWN_BEGAN}"))
    clean = any(end_us - t <= STOP_NEAR_END_S * 1e6 for t in stops)
    when = run(["date", "-Is", "-d", f"@{end_us // 1_000_000}"]).strip()
    return {"known": True, "clean": clean, "shutdown_began": began, "last": when}


def classify(prev: dict[str, object], rsts: int | None) -> str:
    if not prev.get("known"):
        return "unknown"
    if prev.get("clean"):
        return "clean"
    if rsts is None:
        return "unclean"  # the journal says it didn't shut down; the reset status is unreadable
    return "watchdog" if rsts & RSTS_WATCHDOG else "power-loss"


def report(run: Run = run, power_dir: Path = POWER_DIR) -> str:
    fields: dict[str, str] = {}
    rsts: int | None = None
    try:
        rsts = vcgencmd("get_rsts", "get_rsts", run)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
        fields["rsts"] = f"unavailable({e})"
    prev: dict[str, object]
    try:
        prev = previous_boot(run)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as e:
        prev = {"known": False, "error": str(e)}
    line = {
        "kind": classify(prev, rsts),
        "previous_boot": (
            ("clean" if prev["clean"] else "unclean")
            if prev.get("known")
            else f"unavailable({prev.get('error', 'no journal of the previous boot')})"
        ),
    }
    if prev.get("known"):
        line["prev_last_entry"] = str(prev["last"])
        line["prev_shutdown_began"] = "yes" if prev["shutdown_began"] else "no"
    line["rsts"] = fields.get("rsts") or f"{rsts:#x}"
    for name in POWER_FIELDS:
        try:
            line[name] = f"{device_tree_u32(power_dir / name):#x}"
        except (OSError, RuntimeError) as e:
            line[name] = f"unavailable({e})"
    try:
        line["throttled"] = f"{vcgencmd('get_throttled', 'throttled', run):#x}"
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
        line["throttled"] = f"unavailable({e})"
    return "boot report: " + " ".join(f"{k}={_quote(v)}" for k, v in line.items())


def _quote(v: str) -> str:
    """logfmt: a value with a space or quote is quoted."""
    return json.dumps(v) if any(c in v for c in ' "=') else v


if __name__ == "__main__":
    print(report(), flush=True)
    sys.exit(0)
