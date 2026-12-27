#!/usr/bin/env python3
"""At boot, make sure the USB speaker is there: power-cycle the Pi's USB ports if it isn't.

After the power cut of 2026-12-26 the speaker (JBL Pebbles, powered from its USB port) never
attached: the kernel saw nothing on its port, no connect and no error, for two hours, until it was
unplugged and plugged back in. Everything else on USB came back. A driver reload or a port reset
can't reach a device that isn't attached; only cutting its power does what the replug did.

The Pi 5's four ports share one VBUS switch (uhubctl's README, "Raspberry Pi 5"): the power drops
only when every port of every root hub is off, so the hub with the test chips goes too. That is
why this runs once, at boot, before blinky-server opens a chip (blinky-speaker.service), and never
while the server runs: there a job waits for the speaker instead (testing/pattern_lock.py).

The card is the one ~/.asoundrc names. Exit 0: it is there (or none is named). Exit 1: it is still
missing after every cycle; the unit fails, the server starts anyway. ``--cycle`` runs one power
cycle even though the card is there (a bench test: stop blinky-server first). Stdlib only, system
python.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

WAIT_S = 20.0  # for the card to appear: at boot, and after each cycle
OFF_S = (10.0, 30.0)  # each cycle's time without power; the second longer, to drain it further
ROOT_HUBS = Path("/sys/bus/usb/devices")
VBUS_GPIO = "42"  # RP1's USB_VBUS_EN on the Pi 5 (pinctrl)

Run = Callable[[list[str]], str]


def run(cmd: list[str]) -> str:
    """stdout of ``cmd``; raises on a non-zero exit, with its stderr."""
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    if r.returncode != 0:
        why = (r.stderr or r.stdout).strip()
        raise RuntimeError(f"{' '.join(cmd)} exited {r.returncode}: {why}")
    return r.stdout


def say(line: str) -> None:
    print(f"speaker: {line}", flush=True)


def card_name(asoundrc: Path) -> str | None:
    try:
        text = asoundrc.read_text()
    except FileNotFoundError:
        return None
    m = re.search(r"^\s*defaults\.pcm\.!?card\s+(\S+)", text, re.M)
    return m.group(1) if m else None


def wait_for(present: Callable[[], bool], seconds: float, sleep: Callable[[float], None]) -> bool:
    for _ in range(int(seconds)):
        if present():
            return True
        sleep(1.0)
    return present()


def vbus(run: Run = run) -> str:
    """The VBUS switch's own level (hi: powered), so a cycle that didn't cut the power says so."""
    out = run(["sudo", "-n", "pinctrl", "get", VBUS_GPIO])
    m = re.search(r"\|\s*(hi|lo)\b.*USB_VBUS_EN", out)
    return m.group(1) if m else f"unknown ({out.strip()})"


def root_hubs(base: Path = ROOT_HUBS) -> list[str]:
    return sorted(p.name.removeprefix("usb") for p in base.glob("usb[0-9]*"))


def cycle(off_s: float, hubs: list[str], run: Run, sleep: Callable[[float], None]) -> str:
    """Every root hub's ports off, then on. Returns VBUS's level while off."""
    failed: list[str] = []
    try:
        for h in hubs:
            run(["sudo", "-n", "uhubctl", "-e", "-l", h, "-a", "off"])
        sleep(1.0)
        level = vbus(run)
        sleep(off_s - 1.0)
    finally:
        for h in hubs:  # every hub, whatever the others said: a port left off is a dead chip
            try:
                run(["sudo", "-n", "uhubctl", "-e", "-l", h, "-a", "on"])
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
                failed.append(str(e))
    if failed:
        raise RuntimeError("ports not powered back on: " + "; ".join(failed))
    return level


def ensure(
    card: str,
    hubs: list[str],
    present: Callable[[], bool],
    run: Run = run,
    sleep: Callable[[float], None] = time.sleep,
    force: bool = False,
) -> bool:
    if not force and wait_for(present, WAIT_S, sleep):
        say(f"{card} is there")
        return True
    offs = OFF_S[:1] if force else OFF_S
    for i, off_s in enumerate(offs, 1):
        say(
            f"{card} {'forced' if force else 'missing'}: USB power off {off_s:g} s ({i}/{len(offs)})"
        )
        try:
            level = cycle(off_s, hubs, run, sleep)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            say(f"the power cycle failed: {e}")
            continue
        say(f"VBUS read {level} while off" + ("" if level == "lo" else ": the power did not drop"))
        if wait_for(present, WAIT_S, sleep):
            say(f"{card} is back after power cycle {i}")
            return True
    say(f"{card} is still missing: unplug it and plug it back in")
    return False


def main() -> int:
    card = card_name(Path.home() / ".asoundrc")
    if card is None:
        say("~/.asoundrc names no card: nothing to check")
        return 0
    there = (Path("/proc/asound") / card).exists
    return 0 if ensure(card, root_hubs(), there, force="--cycle" in sys.argv[1:]) else 1


if __name__ == "__main__":
    sys.exit(main())
