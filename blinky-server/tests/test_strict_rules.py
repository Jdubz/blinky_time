"""The strict rules (testing/strict_rules.py): non-blocking warnings until the owner makes each
one block, and the readiness tracker."""

from __future__ import annotations

import dataclasses
import time
from typing import Any

import pytest

from blinky_server import telemetry
from blinky_server.device.device import Device
from blinky_server.device.protocol import DeviceProtocol
from blinky_server.testing import dev_run, hardware_checks, strict_rules

from .mock_transport import MockTransport

T0 = 1_800_000_000.0


def win(t: float, frame: int = 20, fps: float = 120.0, over: int = 0, ms: int | None = None,
        where: str = "health") -> dict[str, Any]:  # fmt: skip
    return {
        "t": t,
        "ms": int(ms if ms is not None else (t - T0) * 1000 + 60_000),
        "fps": fps,
        "max_frame_ms": frame,
        "overruns": over,
        "where": where,
    }


# The real table, read before the fixture below replaces it.
REAL_RULES = strict_rules.RULES


@pytest.fixture(autouse=True)
def every_rule_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    """The mechanics tests run with every rule in warn mode, whatever the real table blocks
    today; a test that needs a blocking rule switches it with block(). The real table is checked
    by test_the_table_is_the_release_gates_limits."""
    rules = tuple(dataclasses.replace(r, mode=strict_rules.WARN) for r in REAL_RULES)
    monkeypatch.setattr(strict_rules, "RULES", rules)
    monkeypatch.setattr(strict_rules, "BY_NAME", {r.name: r for r in rules})


def rows(windows: list[dict[str, Any]], **kw: Any):
    return {r["rule"]: r for r in strict_rules.evaluate(windows, **kw)}


def block(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """The owner's one-line switch, in a test: the rule's mode to BLOCK."""
    rules = tuple(
        dataclasses.replace(r, mode=strict_rules.BLOCK) if r.name == name else r
        for r in strict_rules.RULES
    )
    monkeypatch.setattr(strict_rules, "RULES", rules)
    monkeypatch.setattr(strict_rules, "BY_NAME", {r.name: r for r in rules})


def test_the_table_is_the_release_gates_limits() -> None:
    got = {r.name: (r.threshold, r.mode) for r in REAL_RULES}
    # Blocking since 2026-11-26 (owner): passed 5 builds in a row after blinky-firmware#49/#23.
    assert got["frame_time"] == (50.0, "block")  # release_gate --max-frame-ms
    assert got["fps"] == (60.0, "block")  # release_gate --min-fps
    assert got["overrun_growth"] == (0.0, "block")
    # Blocking since 2026-11-29 (owner): readiness issues #464, #466, #467, #468.
    assert got["stream_dropped"] == (0.0, "block")
    assert got["beat_pace"] == (0.03, "block")
    assert got["music_level"] == (0.05, "block")
    assert got["music_onsets"] == (1.0, "block")
    # Blocking since 2026-12-02 (owner): readiness issue #541; both chips on the frame clock.
    assert got["frames_late"] == (0.0, "block")
    assert {r.name for r in REAL_RULES if r.mode == "block"} == {
        "frame_time",
        "fps",
        "overrun_growth",
        "stream_dropped",
        "frames_late",
        "beat_pace",
        "music_level",
        "music_onsets",
        "detection_latency",
        "serial_dropped",
    }
    # New 2026-12-10, warn only: the spectral frame's mean time, 75% of its 16 ms period (blinky-firmware's plan R6,
    # re-based by the owner; it replaced rhythm_signals_cost, the rhythm code's 200 us).
    assert got["spectral_frame_time"] == (12.0, "warn")
    assert "rhythm_signals_cost" not in got
    # Serial output dropped while the host read (blinky-firmware#317): warn from 2026-12-05,
    # blocking since 2026-12-07 (owner, after #587).
    assert got["serial_dropped"] == (0.0, "block")
    # New 2026-12-13, warn only: the speaker too loud for the mics.
    assert got["mic_clipping"] == (0.0, "warn")
    # New 2026-12-07, warn only: the loop task's least free stack (blinky-firmware#375's crash loop).
    assert got["loop_stack_free"] == (1024.0, "warn")
    # Graded since 2026-11-30 (owner): warns past +-10 ms, blocks only past +-30 ms.
    assert got["detection_latency"] == (10.0, "block")
    assert {r.name: r.block_at for r in REAL_RULES if r.block_at is not None} == {
        "detection_latency": 30.0
    }
    # No rule waits on an open firmware issue.
    assert all(r.issues == () for r in REAL_RULES)


# -- frame time: every window counts --------------------------------------------------------


def test_spectral_frame_time_is_the_worst_windows_mean_and_warns_past_12_ms() -> None:
    """The spectral frame's mean time end to end (json info frameUs, us) in each window: the worst window is the value
    in ms, with its share of the 16 ms period and its longest frame beside it; past 75% of the period (the firmware
    load governor's raise line) it warns; firmware without frameUs has no data."""
    ok = rows(
        [
            {**win(T0), "frame_us": 8046, "frame_max_us": 12000},
            {**win(T0 + 5), "frame_us": 9222, "frame_max_us": 26368, "where": "music"},
        ]
    )["spectral_frame_time"]
    assert ok["status"] == strict_rules.PASS and ok["worst"] == 9.222 and ok["where"] == "music"
    assert ok["period_pct"] == 57.6 and ok["max_ms"] == 26.368 and ok["samples"] == 2
    # A single long frame isn't judged: the mic ring holds 8 frames; only the mean says the listener keeps up.
    assert ok["status"] == strict_rules.PASS
    slow = rows([{**win(T0), "frame_us": 8000}, {**win(T0 + 5), "frame_us": 12100}])
    assert slow["spectral_frame_time"]["status"] == strict_rules.WARNED
    at_line = rows([{**win(T0), "frame_us": 12000}])["spectral_frame_time"]
    assert at_line["status"] == strict_rules.PASS and at_line["max_ms"] is None
    none = rows([win(T0)])["spectral_frame_time"]
    assert none["status"] == strict_rules.NO_DATA and none["rhythm"] is None


def test_the_rhythm_code_rides_along_unjudged() -> None:
    """The rhythm code's time (json info rsUs) is context on the frame row, never judged since 2026-12-10 (R6's CPU
    budget is the frame's time): over the old 200 us it still passes on the frame; with no frameUs it is still shown."""
    r = rows([{**win(T0), "frame_us": 8000, "rs_us": 450, "rs_bytes": 1384}])["spectral_frame_time"]
    assert r["status"] == strict_rules.PASS and r["rhythm"]["own_us"] == 450.0
    assert r["rhythm"]["bytes"] == 1384 and r["rhythm"]["max_us"] is None
    older = rows([{**win(T0), "rs_us": 60}, {**win(T0 + 5), "rs_us": 40}])["spectral_frame_time"]
    assert older["status"] == strict_rules.NO_DATA and older["rhythm"]["own_us"] == 60.0
    peak = rows([{**win(T0), "rs_us": 40, "rs_max_us": 650, "where": "audio"}])
    assert peak["spectral_frame_time"]["rhythm"]["max_us"] == 650.0
    assert peak["spectral_frame_time"]["rhythm"]["max_where"] == "audio"
    assert "rhythm_signals_cost" not in rows([win(T0)])


def test_every_window_counts_a_save_is_not_excused() -> None:
    """Since blinky-firmware#49 a settings save only writes flash: no window is left out, and
    the slowest one is the rule's value."""
    ws = [win(T0 + 5.0, frame=19), win(T0 + 12.9, frame=113), win(T0 + 60.0, frame=31)]
    frame = rows(ws)["frame_time"]
    assert frame["status"] == strict_rules.WARNED and frame["worst"] == 113
    assert frame["samples"] == 3 and "excluded" not in frame
    assert rows([])["frame_time"]["status"] == strict_rules.NO_DATA


def info(t: float, end_before_s: float, length_s: float, frame: int = 20) -> dict[str, Any]:
    """A ``json info`` from firmware that says when its window closed (blinky-firmware#80):
    read at host time ``t``, the window closed ``end_before_s`` earlier and ran ``length_s``."""
    now = 600_000
    return {
        "millis": now,
        "maxFrameMs": frame,
        "fps": 120.0,
        "frameWindowEndMs": now - round(end_before_s * 1000),
        "frameWindowMs": round(length_s * 1000),
    }


def test_the_reported_close_time_places_the_window_in_host_time() -> None:
    w = strict_rules.window(info(T0, 2.0, 5.2), T0, "health")
    assert (w["w_start"], w["w_end"]) == (round(T0 - 7.2, 3), round(T0 - 2.0, 3))
    # Older firmware, or no window closed yet: no span.
    assert "w_start" not in strict_rules.window({"millis": 600_000, "maxFrameMs": 20}, T0, "x")
    none_yet = {"millis": 900, "frameWindowEndMs": 0, "frameWindowMs": 0}
    assert strict_rules.window_span(none_yet, T0) is None


async def test_a_reconnected_protocol_still_records_alerts() -> None:
    """The fleet manager gives a reconnected device a new protocol: wire_protocol routes all of
    its callbacks, the alert record included."""
    d = Device("CHIP", "/dev/x", "nrf52840", MockTransport())
    t2 = MockTransport()
    d.protocol = DeviceProtocol(t2)
    d.wire_protocol()
    await t2.connect()
    d.protocol._handle_line("[ASSERT] after the reconnect")
    assert d.alerts[-1] == "[ASSERT] after the reconnect"


# -- the other rules ---------------------------------------------------------------------------


def test_loop_stack_free_is_the_least_over_the_reads_and_warns_below_1_kb() -> None:
    """The loop task's least free stack (json info loopStackFree): the lowest read is the value,
    read where and when; below 1024 B warns, never fails (warn mode); firmware without the field
    (or a null: setup() didn't capture the loop task) has no data."""

    def stack(t: float, free: int | None, where: str = "health") -> dict[str, Any]:
        info = {"millis": int((t - T0) * 1000 + 60_000), "fps": 60.0, "loopStackFree": free}
        return strict_rules.window(info, t, where)

    # The box's reads of blinky-firmware#362's head: 1756 B on the nRF52840.
    ok = rows([stack(T0, 1812, "upload"), stack(T0 + 5, 1756, "audio"), stack(T0 + 9, 1780)])
    r = ok["loop_stack_free"]
    assert (r["status"], r["worst"], r["unit"], r["worst_is"]) == ("pass", 1756.0, "B", "min")
    assert (r["where"], r["at"], r["samples"]) == ("audio", strict_rules.clock(T0 + 5), 3)
    # The minimum across the reads, wherever it falls (a reboot between reads starts the mark
    # again; both boots' reads count).
    low = rows([stack(T0, 1700, "upload"), stack(T0 + 5, 828, "audio"), stack(T0 + 9, 1600)])
    r = low["loop_stack_free"]
    assert (r["status"], r["worst"], r["where"]) == ("warn", 828.0, "audio")
    # At the floor passes; a byte under warns.
    assert rows([stack(T0, 1024)])["loop_stack_free"]["status"] == "pass"
    assert rows([stack(T0, 1023)])["loop_stack_free"]["status"] == "warn"
    # Firmware before the field, or a null: no data, and reads without it don't count.
    assert rows([win(T0), win(T0 + 4)])["loop_stack_free"]["status"] == strict_rules.NO_DATA
    assert rows([stack(T0, None)])["loop_stack_free"]["status"] == strict_rules.NO_DATA
    mixed = rows([win(T0), stack(T0 + 4, 1900)])["loop_stack_free"]
    assert (mixed["worst"], mixed["samples"]) == (1900.0, 1)
    # Per chip: the summary names the chip with the least.
    rep = strict_rules.report({"nrf": [stack(T0, 1756)], "s3": [stack(T0, 5220)]})
    summary = next(x for x in rep["rules"] if x["rule"] == "loop_stack_free")
    assert (summary["device"], summary["worst"]) == ("nrf", 1756.0)


def test_stream_dropped_counts_skipped_lines_and_needs_the_field() -> None:
    def dropped(t: float, n: int | None, ms: int | None = None) -> dict[str, Any]:
        return {**win(t, ms=ms), "stream_dropped": n}

    clean = [dropped(T0, 0), dropped(T0 + 4, 0), dropped(T0 + 8, 0)]
    assert rows(clean)["stream_dropped"]["status"] == "pass"
    skipped = [dropped(T0, 0), dropped(T0 + 4, 3), dropped(T0 + 8, 5)]
    got = rows(skipped)["stream_dropped"]
    assert got["status"] == "warn" and got["worst"] == 5.0
    # Firmware before blinky-firmware#85 doesn't report it: no data, never a pass.
    old = [win(T0), win(T0 + 4)]
    assert rows(old)["stream_dropped"]["status"] == strict_rules.NO_DATA
    # Across a reboot the counter restarts, like audioOverruns.
    rebooted = [dropped(T0, 7), dropped(T0 + 4, 0, ms=1000), dropped(T0 + 8, 0, ms=5000)]
    assert rows(rebooted)["stream_dropped"]["worst"] == 0.0


def test_fps_overruns_and_music_rules() -> None:
    ws = [win(T0, fps=118.0, over=4), win(T0 + 4, fps=58.5, over=4), win(T0 + 8, fps=120, over=6)]
    got = rows(ws)
    assert got["fps"]["status"] == strict_rules.WARNED and got["fps"]["worst"] == 58.5
    assert got["overrun_growth"]["worst"] == 2.0 and got["overrun_growth"]["status"] == "warn"
    # Across a reboot the counter restarts: that pair is skipped (the reboot is judged
    # elsewhere), not read as a negative or huge growth.
    rebooted = [win(T0, over=9), win(T0 + 4, over=0, ms=1000), win(T0 + 8, over=0, ms=5000)]
    assert rows(rebooted)["overrun_growth"]["worst"] == 0.0
    music = {"level_mean": 0.3, "onsets_per_s": 0.8}
    tempo = {"seconds": 60.0, "steady_s": 58.0, "jumps": 1, "bpm_range": [38.0, 116.0]}
    pace = {"counted": 113, "expected": 115.0, "error": 0.017, **tempo}
    got = rows(ws, music=music, pace=pace)
    assert got["music_level"]["status"] == "pass" and got["music_onsets"]["status"] == "warn"
    assert got["beat_pace"]["status"] == "pass"
    said = "steady 58.0 of 60.0 s, 1 tempo jumps, 38 to 116 BPM"
    assert got["beat_pace"]["where"] == f"113 counted, 115.0 expected; {said}"
    # Two beats either way is sampling at the window's ends, even past 3 %.
    short = {"counted": 48, "expected": 50.0, "error": 0.04, **tempo}
    assert rows(ws, pace=short)["beat_pace"]["status"] == "pass"
    slow = {"counted": 40, "expected": 50.0, "error": 0.2, **tempo}
    assert rows(ws, pace=slow)["beat_pace"]["status"] == "warn"
    # A tempo that never held: nothing to compare, and the row says what it did.
    wild = rows(ws, pace={**tempo, "steady_s": 0.0, "jumps": 30})["beat_pace"]
    assert wild["status"] == strict_rules.NO_DATA and "30 tempo jumps" in wild["where"]
    assert rows(ws)["beat_pace"]["status"] == strict_rules.NO_DATA


def test_the_summary_names_the_worst_device() -> None:
    out = strict_rules.report(
        {"A": [win(T0, frame=30), win(T0 + 4, frame=40)], "B": [win(T0, frame=150)]}
    )
    frame = next(r for r in out["rules"] if r["rule"] == "frame_time")
    assert frame["device"] == "B" and frame["worst"] == 150 and frame["status"] == "warn"
    assert set(out["devices"]) == {"A", "B"}


def test_a_warning_never_fails_a_run_and_a_blocking_rule_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = {"C": [win(T0, frame=150), win(T0 + 4)]}
    warned = strict_rules.report(ws)
    assert strict_rules.failures(warned) == [] and len(strict_rules.warnings(warned)) == 1
    hw = {"rig_error": None, "plan": ["upload"], "phases": [{"name": "upload", "result": "yes"}]}
    assert hardware_checks.verdict({**hw, "strict": warned})
    assert hardware_checks.strict_checks(warned) == []
    assert dev_run.verdict({"checks": [], "final": {}, "strict": warned})

    block(monkeypatch, "frame_time")
    blocked = strict_rules.report(ws)
    (failed,) = strict_rules.failures(blocked)
    assert failed["rule"] == "frame_time" and failed["status"] == strict_rules.FAILED
    assert not hardware_checks.verdict({**hw, "strict": blocked})
    (c,) = hardware_checks.strict_checks(blocked)
    assert (c["phase"], c["name"], c["result"], c["device"]) == ("strict", "frame_time", "no", "C")
    assert not dev_run.verdict({"checks": [], "final": {}, "strict": blocked})


def test_a_blocking_window_rule_the_firmware_does_not_report_fails_the_hardware_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No silent pass: json info answered but without maxFrameMs, so a blocking frame_time has
    nothing to judge. That's the firmware's (the reads came back), a failing check, not a pass."""
    block(monkeypatch, "frame_time")
    block(monkeypatch, "beat_pace")  # measured only by the quality suite: no data is expected
    ws = [win(T0), win(T0 + 5)]
    for w in ws:
        w["max_frame_ms"] = None
    got = strict_rules.report({"C": ws})
    assert strict_rules.failures(got) == []
    (u,) = strict_rules.unmeasured(got)
    assert (u["rule"], u["device"], u["status"]) == ("frame_time", "C", strict_rules.NO_DATA)
    hw = {"rig_error": None, "plan": ["upload"], "phases": [{"name": "upload", "result": "yes"}]}
    assert not hardware_checks.verdict({**hw, "strict": got})
    (c,) = hardware_checks.strict_checks(got)
    assert (c["phase"], c["name"], c["result"], c["device"]) == ("strict", "frame_time", "no", "C")
    assert "maxFrameMs" in c["evidence"]
    # Measured: nothing unmeasured, and the run passes.
    fine = strict_rules.report({"C": [win(T0), win(T0 + 5)]})
    assert strict_rules.unmeasured(fine) == []
    assert hardware_checks.verdict({**hw, "strict": fine})
    assert hardware_checks.strict_checks(fine) == []


def test_the_real_blocking_rules_are_all_measured_somewhere() -> None:
    """Every rule the real table blocks is one the hardware checks' reads measure (an
    unmeasured one is the firmware's, never a rule the checks can't see), or one of the music
    rules the quality suite and dev.py test pace measure, or detection_latency, which every
    scored track measures (the quality suite, dev.py test validate)."""
    blocking = {r.name for r in REAL_RULES if r.mode == strict_rules.BLOCK}
    scored = {"detection_latency"}
    assert blocking <= set(strict_rules.WINDOW_FIELDS) | strict_rules.MUSIC_RULES | scored
    assert not set(strict_rules.WINDOW_FIELDS) & strict_rules.MUSIC_RULES
    assert set(strict_rules.BY_NAME) >= strict_rules.MUSIC_RULES


def test_the_metrics_carry_each_rule() -> None:
    strict_rules.judge({"C": [win(T0, frame=150), win(T0 + 4, fps=55)]}, "dev")

    def v(name: str, **labels: str) -> float | None:
        return telemetry.REGISTRY.get_sample_value(name, labels)

    assert v("blinky_strict_rule_pass", rule="frame_time", source="dev") == 0
    assert v("blinky_strict_rule_worst", rule="frame_time", source="dev") == 150
    assert v("blinky_strict_rule_worst", rule="fps", source="dev") == 55
    assert v("blinky_strict_rule_pass", rule="beat_pace", source="dev") is None  # no data
    assert v("blinky_strict_rule_blocking", rule="frame_time") == 0


# -- readiness ---------------------------------------------------------------------------------


def run(status: str, sha: str, at: float, rule: str = "frame_time", **kw: Any) -> None:
    strict = {"rules": [{"rule": rule, "status": status, "worst": 20.0}]}
    strict_rules.record_run(
        strict, source=kw.pop("source", "quality"), sha=sha, version=f"v-{sha}", at=at, **kw
    )


def test_ready_after_n_distinct_builds_in_a_row_with_no_warning_between() -> None:
    for n in range(4):
        run("pass", f"s{n}", T0 + n)
    r = strict_rules.readiness()["frame_time"]
    assert (r["streak"], r["ready"], r["needed"]) == (4, False, 5)
    run("pass", "s4", T0 + 4)
    r = strict_rules.readiness()["frame_time"]
    assert r["ready"] and [b["build"] for b in r["builds"]] == ["s4", "s3", "s2", "s1", "s0"]
    run("warn", "s5", T0 + 5)
    r = strict_rules.readiness()["frame_time"]
    assert r["streak"] == 0 and not r["ready"] and r["broken_by"]["sha"] == "s5"
    run("pass", "s6", T0 + 6)
    assert strict_rules.readiness()["frame_time"]["streak"] == 1
    assert (
        telemetry.REGISTRY.get_sample_value("blinky_strict_rule_streak", {"rule": "frame_time"})
        == 1
    )


def test_a_build_counts_once_and_any_warning_of_it_counts() -> None:
    """A PR head's hardware checks and the staging commit with its tree (build_of) are one
    build; a retest replaces its own line; a run without data counts neither way."""
    run("pass", "h1", T0, source="hardware-checks")
    run("pass", "m1", T0 + 1, build="h1")
    assert strict_rules.readiness()["frame_time"]["streak"] == 1
    run("warn", "h2", T0 + 2, source="hardware-checks")
    run("pass", "m2", T0 + 3, build="h2")
    assert strict_rules.readiness()["frame_time"]["streak"] == 0  # h2 warned once
    run("pass", "h2", T0 + 4, source="hardware-checks")  # its retest
    assert strict_rules.readiness()["frame_time"]["streak"] == 2
    assert len([r for r in strict_rules.records() if r["sha"] == "h2"]) == 1
    run("no data", "h3", T0 + 5)
    assert strict_rules.readiness()["frame_time"]["streak"] == 2


def test_n_is_configurable() -> None:
    for n in range(3):
        run("pass", f"s{n}", T0 + n)
    assert strict_rules.readiness(n=3)["frame_time"]["ready"]
    assert not strict_rules.readiness()["frame_time"]["ready"]


async def test_the_status_route(api_client: Any) -> None:
    run("pass", "s0", T0)
    resp = await api_client.get("/api/test/strict-rules")
    assert resp.status_code == 200
    got = resp.json()
    assert got["ready_after"] == 5
    assert [r["name"] for r in got["rules"]] == [r.name for r in strict_rules.RULES]
    assert got["readiness"]["frame_time"]["streak"] == 1
    assert got["readiness"]["fps"]["streak"] == 0


def test_the_clock_carries_rounded_milliseconds_into_the_second() -> None:
    t = float(int(T0)) + 59.9996
    assert strict_rules.clock(t) == time.strftime("%H:%M:%S", time.localtime(int(T0) + 60)) + ".000"
    assert strict_rules.clock(float(int(T0)) + 0.25).endswith(".250")


# -- a chip on a hardware frame clock (the ESP32-S3's 60 fps PresentClock) ---------------------


def clocked(t: float, fps: float, late: int, ms: int | None = None) -> dict[str, Any]:
    return {**win(t, fps=fps, ms=ms), "frame_clock_hz": 60.0, "frames_late": late}


def test_a_frame_clocked_chip_passes_fps_at_its_clock_not_at_least_60() -> None:
    """At exactly 60 Hz a 5 s window reads 59.98-60.02: judged against the clock (within
    FPS_CLOCK_SLACK), not ">= 60", which would flap. Free-running chips keep ">= 60"."""
    got = rows([clocked(T0, 59.98, 0), clocked(T0 + 5, 60.02, 0)])["fps"]
    assert got["status"] == strict_rules.PASS and got["worst"] == 59.98
    assert got["frame_clock_hz"] == 60.0
    assert rows([clocked(T0, 59.0, 0)])["fps"]["status"] == strict_rules.WARNED  # too slow
    # One missed frame slot in a 5 s window (300 frames over 5017 ms) reads 59.80: it fails.
    # Rounding alone (59.98, a millisecond over 5 s) passes (review of #535).
    assert rows([clocked(T0, 59.8, 0)])["fps"]["status"] == strict_rules.WARNED
    assert rows([clocked(T0, 59.6, 0)])["fps"]["status"] == strict_rules.WARNED
    assert rows([clocked(T0, 59.98, 0)])["fps"]["status"] == strict_rules.PASS
    # A slower clock that keeps up still fails: the floor is the rule's threshold, never the
    # rate the firmware reports (review of #533).
    slow = {**win(T0, fps=30.0), "frame_clock_hz": 30.0, "frames_late": 0}
    assert rows([slow])["fps"]["status"] == strict_rules.WARNED
    assert rows([win(T0, fps=59.98)])["fps"]["status"] == strict_rules.WARNED  # free-running


def test_frames_late_is_the_growth_of_the_clocks_late_slots() -> None:
    ok = rows([clocked(T0, 60.0, 3), clocked(T0 + 5, 60.0, 3)])["frames_late"]
    assert ok["status"] == strict_rules.PASS and ok["worst"] == 0
    late = rows([clocked(T0, 60.0, 3), clocked(T0 + 5, 60.0, 5)])["frames_late"]
    assert late["status"] == strict_rules.WARNED and late["worst"] == 2
    assert rows([win(T0), win(T0 + 5)])["frames_late"]["status"] == strict_rules.NO_DATA


def test_a_late_slot_is_placed_between_two_reads_with_why_and_the_serial_waits() -> None:
    """blinky-firmware#271's fields at every read: the row says which two reads framesLate rose
    between, by kind, the render timing at the last late slot, and SerialOut's blocked writes
    over the same span (the reply-backpressure hypothesis)."""
    info = {
        "millis": 70_000, "framesLate": 0, "framesLateBy": [0, 0, 0, 0, 0, 0],
        "lastLateWhy": -1, "lastLateRenderUs": 0, "lastLateRenderPeakUs": 0, "lastLateLeadUs": 0,
        "serialWaits": 4, "serialWaitMaxMs": 3, "serialHighWater": 2100, "serialStalls": 0,
    }  # fmt: skip
    late = {
        **info, "millis": 100_000, "framesLate": 1, "framesLateBy": [0, 0, 0, 1, 0, 0],
        "lastLateWhy": 3, "lastLateRenderUs": 3120, "lastLateRenderPeakUs": 4100,
        "lastLateLeadUs": 5200, "serialWaits": 6, "serialWaitMaxMs": 12, "serialHighWater": 8192,
    }  # fmt: skip
    ws = [
        strict_rules.window(info, T0, "upload"),
        strict_rules.window({**info, "millis": 75_000}, T0 + 5, "lights"),
        strict_rules.window(late, T0 + 35, "lights, after the walk"),
        strict_rules.window({**late, "millis": 110_000}, T0 + 45, "audio"),
    ]
    assert ws[2]["frames_late_by"] == [0, 0, 0, 1, 0, 0] and ws[2]["serial_stalls"] == 0
    row = rows(ws)["frames_late"]
    assert row["worst"] == 1
    (rise,) = row["rises"]
    assert rise["late"] == 1
    assert (rise["after"], rise["before"]) == ("lights", "lights, after the walk")
    assert rise["at"] == f"{strict_rules.clock(T0 + 5)}-{strict_rules.clock(T0 + 35)}"
    assert rise["by"] == {"not staged": 1}
    assert rise["last"] == {
        "why": "not staged", "render_us": 3120, "render_peak_us": 4100, "lead_us": 5200,
    }  # fmt: skip
    assert rise["serial"] == {"waits": 2, "stalls": 0, "wait_max_ms": 12, "high_water": 8192}


def test_late_slots_from_firmware_without_the_why_are_still_placed() -> None:
    """Firmware before blinky-firmware#271: where, not why. A pair across a reboot isn't a rise
    (the counter restarted), and no rise means no ``rises`` key."""
    got = rows([
        {**clocked(T0, 60.0, 0), "where": "upload"},
        {**clocked(T0 + 5, 60.0, 2), "where": "lights"},
        {**clocked(T0 + 10, 60.0, 0, ms=1_000), "where": "audio"},  # rebooted
        {**clocked(T0 + 15, 60.0, 0, ms=6_000), "where": "response"},
    ])["frames_late"]  # fmt: skip
    assert got["rises"] == [
        {"late": 2, "after": "upload", "before": "lights",
         "at": f"{strict_rules.clock(T0)}-{strict_rules.clock(T0 + 5)}"},
    ]  # fmt: skip
    ok = rows([clocked(T0, 60.0, 3), clocked(T0 + 5, 60.0, 3)])["frames_late"]
    assert "rises" not in ok


def test_a_late_slot_says_whether_the_render_started_late_or_ran_long() -> None:
    """pastSlotWakes rising with the slot: the loop overran (the render started late);
    renderMaxEverUs rising past the lead: the render ran long. Both from json info."""
    a = {
        "millis": 70_000,
        "framesLate": 0,
        "pastSlotWakes": 2,
        "clockWaitTimeouts": 0,
        "renderMaxEverUs": 5444,
        "renderLeadUs": 9166,
        "updateMaxUs": 3900,
        "frameMaxUs": 2900,
    }
    b = {**a, "millis": 90_000, "framesLate": 1, "pastSlotWakes": 3, "updateMaxUs": 21_000}
    (rise,) = rows([strict_rules.window(a, T0, "lights, after the walk"),
                    strict_rules.window(b, T0 + 16, "audio")])["frames_late"]["rises"]  # fmt: skip
    assert rise["clock"] == {
        "past_slot_wakes": 1, "wait_timeouts": 0, "render_max_ever_us": 5444,
        "render_max_ever_rose": 0, "lead_us": 9166, "update_max_us": 21_000, "frame_max_us": 2900,
    }  # fmt: skip
    # Firmware without the clock fields: no "clock" entry.
    old = rows([clocked(T0, 60.0, 0), clocked(T0 + 5, 60.0, 1)])["frames_late"]["rises"][0]
    assert "clock" not in old


def test_every_run_keeps_its_longest_render_and_worst_audio_update() -> None:
    """Late or not, the frames_late row keeps renderMaxEverUs (the highest read) and the worst
    updateMaxUs over the reads, so clean runs compare with late ones."""
    a = {"millis": 70_000, "framesLate": 0, "renderMaxEverUs": 5444, "updateMaxUs": 3900}
    b = {**a, "millis": 90_000, "renderMaxEverUs": 6836, "updateMaxUs": 2900}
    row = rows([strict_rules.window(a, T0, "upload"), strict_rules.window(b, T0 + 5, "audio")])[
        "frames_late"
    ]
    assert (row["render_max_ever_us"], row["update_max_us"]) == (6836, 3900)
    assert "rises" not in row


def test_rhythm_context_carries_the_worst_windows_split() -> None:
    """The worst window's per-site split and the snare score's share ride along (not judged); absent: None."""
    r = rows(
        [
            {**win(T0), "rs_us": 40, "rs_stage_us": [5, 20, 5, 5, 5, 0, 0, 0], "sn_us": None},
            {**win(T0 + 5), "rs_us": 90, "rs_stage_us": [5, 30, 5, 10, 15, 5, 0, 20], "sn_us": 20},
        ]
    )["spectral_frame_time"]["rhythm"]
    assert r["own_us"] == 90.0 and r["stages"] == [5, 30, 5, 10, 15, 5, 0, 20] and r["sn_us"] == 20
    old = rows([{**win(T0), "rs_us": 40}])["spectral_frame_time"]["rhythm"]
    assert old["stages"] is None and old["sn_us"] is None


def test_rhythm_context_carries_the_clean_time_and_the_preempted_share() -> None:
    """The worst window's own time (frames no interrupt landed in) is taken, its wall time and preempted share ride
    along."""
    r = rows(
        [
            {
                **win(T0),
                "rs_us": 250,
                "rs_clean_us": 120,
                "rs_stage_clean_us": [5, 40, 5, 10, 30, 10, 10, 10],
                "rs_int_pct": 35,
            }
        ]
    )["spectral_frame_time"]["rhythm"]
    assert r["own_us"] == 120.0 and r["wall_us"] == 250.0
    assert r["clean_us"] == 120 and r["interrupted_pct"] == 35
    assert r["stages_clean"] == [5, 40, 5, 10, 30, 10, 10, 10]
    old = rows([{**win(T0), "rs_us": 40}])["spectral_frame_time"]["rhythm"]
    assert old["clean_us"] is None and old["interrupted_pct"] is None


def test_rhythm_context_counts_own_time_with_the_wall_as_context() -> None:
    """Where the chip counts preemption the own time (rsCleanUs) is taken; the wall time and the preempted share are
    reported beside it. A chip without the counter (rsIntPct null) and older firmware are taken at the wall."""
    r = rows(
        [
            {**win(T0), "rs_us": 274, "rs_clean_us": 118, "rs_int_pct": 21},
            {**win(T0 + 5), "rs_us": 180, "rs_clean_us": 130, "rs_int_pct": 5},
        ]
    )["spectral_frame_time"]["rhythm"]
    assert r["own_us"] == 130.0
    assert r["wall_us"] == 180.0 and r["wall_max_us"] == 274.0 and r["interrupted_pct"] == 5
    over_win = {**win(T0), "rs_us": 300, "rs_clean_us": 210, "rs_int_pct": 30}
    over = rows([over_win])["spectral_frame_time"]["rhythm"]
    assert over["own_us"] == 210.0
    s3_win = {**win(T0), "rs_us": 201, "rs_clean_us": 201, "rs_int_pct": None}
    s3 = rows([s3_win])["spectral_frame_time"]["rhythm"]
    assert s3["own_us"] == 201.0
    all_preempted = rows([{**win(T0), "rs_us": 250, "rs_clean_us": 90, "rs_int_pct": 100}])
    assert all_preempted["spectral_frame_time"]["rhythm"]["own_us"] == 250.0


def test_rhythm_context_counts_own_time_only_on_mostly_clean_windows() -> None:
    """Own time is taken only where at least half the window's frames were clean (rsCleanPct, or 100 - rsIntPct from
    older firmware); a mostly preempted window, or one whose own time the firmware couldn't estimate (rsCleanUs null),
    is taken at its wall time."""
    half = rows(
        [{**win(T0), "rs_us": 250, "rs_clean_us": 120, "rs_int_pct": 50, "rs_clean_pct": 50}]
    )
    r = half["spectral_frame_time"]["rhythm"]
    assert r["own_us"] == 120.0 and r["own_counted"] is True and r["clean_pct"] == 50.0
    mostly = rows(
        [{**win(T0), "rs_us": 250, "rs_clean_us": 120, "rs_int_pct": 51, "rs_clean_pct": 49}]
    )
    r = mostly["spectral_frame_time"]["rhythm"]
    assert r["own_us"] == 250.0 and r["own_counted"] is False
    older = rows([{**win(T0), "rs_us": 250, "rs_clean_us": 120, "rs_int_pct": 60}])[
        "spectral_frame_time"
    ]["rhythm"]
    assert older["own_us"] == 250.0 and older["clean_pct"] == 40.0
    unknown = rows(
        [{**win(T0), "rs_us": 190, "rs_clean_us": None, "rs_int_pct": 10, "rs_clean_pct": 90}]
    )
    assert unknown["spectral_frame_time"]["rhythm"]["own_us"] == 190.0
    # The worst window is chosen on the taken values: a mostly preempted window's wall can be the worst.
    mixed = rows(
        [
            {**win(T0), "rs_us": 260, "rs_clean_us": 150, "rs_int_pct": 20, "rs_clean_pct": 80},
            {**win(T0 + 5), "rs_us": 180, "rs_clean_us": 60, "rs_int_pct": 70, "rs_clean_pct": 30},
        ]
    )["spectral_frame_time"]["rhythm"]
    assert mixed["own_us"] == 180.0 and mixed["own_counted"] is False


def test_rhythm_context_carries_the_profile_bytes() -> None:
    """rsProfBytes (the cost profile's own state, apart from rsBytes) rides along; older firmware: None."""
    r = rows([{**win(T0), "rs_us": 100, "rs_bytes": 4060, "rs_prof_bytes": 509}])[
        "spectral_frame_time"
    ]["rhythm"]
    assert r["bytes"] == 4060 and r["prof_bytes"] == 509
    assert rows([{**win(T0), "rs_us": 100}])["spectral_frame_time"]["rhythm"]["prof_bytes"] is None


def test_rhythm_context_bounds_an_unknown_stage_with_its_wall_time() -> None:
    """A stage never in a clean span (S3, the pattern lock's cycle work: one long span a cycle) leaves the firmware's
    own total null. The rule counts that stage at its wall time and the rest at their own time, instead of judging the
    whole window's wall (the nRF52840 on blinky-firmware#454: 401 us wall, a 180 us bound)."""

    nrf = {
        **win(T0),
        "rs_us": 401,
        "rs_clean_us": None,
        "rs_int_pct": 27,
        "rs_clean_pct": 73,
        "rs_stage_us": [30, 90, 16, 44, 6, 135, 34, 42],
        "rs_stage_clean_us": [22, 20, 14, 24, None, 33, 19, None],
    }
    r = rows([nrf])["spectral_frame_time"]["rhythm"]
    assert r["own_us"] == 22 + 20 + 14 + 24 + 6 + 33 + 19 + 42  # 180
    assert r["own_counted"] is True and r["wall_stages"] == [4, 7]
    assert r["wall_us"] == 401.0
    # The firmware's own total, where it has one, is taken as before (no stage at wall).
    known = {**nrf, "rs_clean_us": 150, "rs_stage_clean_us": [22, 20, 14, 24, 5, 33, 19, 13]}
    r = rows([known])["spectral_frame_time"]["rhythm"]
    assert r["own_us"] == 150.0 and r["wall_stages"] == []
    # Mostly preempted: the wall, as before (no bound).
    preempted = {**nrf, "rs_int_pct": 60, "rs_clean_pct": 40}
    r = rows([preempted])["spectral_frame_time"]["rhythm"]
    assert r["own_us"] == 401.0 and r["own_counted"] is False and r["wall_stages"] is None
    # No split to bound it with, a split of the wrong length, or a stage unknown in both: the wall.
    for broken in (
        {**nrf, "rs_stage_us": None},
        {**nrf, "rs_stage_us": [30, 90, 16]},
        {**nrf, "rs_stage_us": [30, 90, 16, 44, None, 135, 34, 42]},
    ):
        assert rows([broken])["spectral_frame_time"]["rhythm"]["own_us"] == 401.0
    # The worst window is chosen on the bound, not the wall.
    quieter_wall = {
        **win(T0 + 5),
        "rs_us": 250,
        "rs_clean_us": 200,
        "rs_int_pct": 10,
        "rs_clean_pct": 90,
    }
    r = rows([nrf, quieter_wall])["spectral_frame_time"]["rhythm"]
    assert r["own_us"] == 200.0


def test_mic_clipping_is_the_growth_in_clipped_samples() -> None:
    quiet = rows([{**win(T0), "clipped": 81422}, {**win(T0 + 5), "clipped": 81422}])
    assert quiet["mic_clipping"]["status"] == strict_rules.PASS
    loud = rows([{**win(T0), "clipped": 81422}, {**win(T0 + 5), "clipped": 88335}])
    assert loud["mic_clipping"]["worst"] == 6913.0
    assert loud["mic_clipping"]["status"] == strict_rules.WARNED
    assert strict_rules.window({"clipSamples": 7}, T0, "x")["clipped"] == 7
