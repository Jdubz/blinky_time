"""speaker_power.py: the USB power is cut only when the speaker is missing at boot, on every root
hub, and always restored."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import speaker_power as sp

HUBS = ["1", "2", "3", "4"]


class Box:
    """uhubctl and pinctrl on a Pi 5: VBUS is low only while every root hub is off. The card
    comes back once the power returns after ``needs`` cuts."""

    def __init__(self, needs: int, there: bool = False, broken: str | None = None) -> None:
        self.off: set[str] = set()
        self.cuts, self.needs, self.there, self.broken = 0, needs, there, broken
        self.calls: list[str] = []

    def run(self, cmd: list[str]) -> str:
        if "pinctrl" in cmd:
            level = "lo" if len(self.off) == len(HUBS) else "hi"
            return f"42: a2    pd | {level} // USB_VBUS_EN/GPIO42 = VBUS_EN1\n"
        hub, action = cmd[cmd.index("-l") + 1], cmd[-1]
        self.calls.append(f"{hub} {action}")
        if self.broken == f"{hub} {action}":
            raise RuntimeError("uhubctl exited 1")
        if action == "off":
            self.off.add(hub)
            if len(self.off) == len(HUBS):
                self.cuts += 1
                self.there = False
        else:
            self.off.discard(hub)
            self.there = self.there or (self.needs > 0 and self.cuts >= self.needs)
        return ""

    def ensure(self, **kw: bool) -> bool:
        return sp.ensure("Pebbles", HUBS, lambda: self.there, self.run, lambda s: None, **kw)


def test_a_speaker_that_is_there_is_left_alone() -> None:
    box = Box(needs=1, there=True)
    assert box.ensure() and box.calls == []


@pytest.mark.parametrize("needs", [1, 2])
def test_a_missing_speaker_is_power_cycled_on_every_hub(
    needs: int, capsys: pytest.CaptureFixture[str]
) -> None:
    box = Box(needs=needs)
    assert box.ensure()
    assert box.cuts == needs and not box.off
    out = capsys.readouterr().out
    assert "VBUS read lo while off" in out and f"is back after power cycle {needs}" in out


def test_a_speaker_that_never_returns_fails_with_the_power_on(
    capsys: pytest.CaptureFixture[str],
) -> None:
    box = Box(needs=0)
    assert not box.ensure()
    assert box.cuts == len(sp.OFF_S) and not box.off
    assert "unplug it" in capsys.readouterr().out


def test_every_hub_is_powered_back_on_when_one_fails(capsys: pytest.CaptureFixture[str]) -> None:
    box = Box(needs=1, broken="3 off")
    assert not box.ensure()
    assert not box.off and [c for c in box.calls[-4:]] == [f"{h} on" for h in HUBS]
    assert "the power cycle failed" in capsys.readouterr().out


def test_power_that_did_not_drop_is_said(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    box = Box(needs=1)
    monkeypatch.setattr(sp, "vbus", lambda run: "hi")
    assert box.ensure()
    assert "the power did not drop" in capsys.readouterr().out


def test_the_bench_cycle_runs_once_with_the_speaker_there() -> None:
    box = Box(needs=1, there=True)
    assert box.ensure(force=True) and box.cuts == 1


def test_the_card_is_the_one_asoundrc_names(tmp_path: Path) -> None:
    rc = tmp_path / ".asoundrc"
    assert sp.card_name(rc) is None
    rc.write_text("# x\ndefaults.pcm.!card Pebbles\ndefaults.ctl.!card Other\n")
    assert sp.card_name(rc) == "Pebbles"


def test_the_root_hubs_are_the_usb_buses(tmp_path: Path) -> None:
    for n in ("usb1", "usb2", "1-1", "3-2", "3-0:1.0"):
        (tmp_path / n).mkdir()
    assert sp.root_hubs(tmp_path) == ["1", "2"]


def test_the_unit_runs_before_the_server() -> None:
    unit = Path(__file__).with_name("blinky-speaker.service.in").read_text()
    assert "Before=blinky-server.service" in unit and "speaker_power.py" in unit
