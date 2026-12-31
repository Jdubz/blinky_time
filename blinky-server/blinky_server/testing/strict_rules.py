"""The strict rules (owner, 2026-11-25; docs/DEV_LOOP.md, "Strict rules"): the bench release
gate's limits (blinky-firmware tools/release_gate.py) that don't block on the box yet.

> We want to get the firmware and tooling in a place where it elegantly passes the strictest
> rules. Until then leave them as non-blocking warnings. As soon as they pass we can enable the
> strict rules.

Each rule is one row of RULES: a name, a threshold, the blinky-firmware issues it waits on and a
mode. The lifecycle:

1. **warn**: measured and reported in every run (the hardware checks, the
   staging quality suite, dev runs), exported as metrics, and never a failure: a warning never
   changes a commit status.
2. **ready**: it has passed on the last READY_AFTER distinct firmware builds with real runs
   (staging heads and PR heads that passed the hardware checks), with no warning in between.
   The staging report says so, and the staging runner opens one blinky_time issue per rule.
3. **block**: the owner switches its row's mode to BLOCK (one line here). A failing block rule
   is then a failing check in the hardware checks (a red ``Hardware test`` status) and fails a
   dev run. Never automatic.

A **graded** rule (``block_at`` set; detection_latency) has both levels at once: it passes
within its threshold, warns between the threshold and ``block_at``, and fails beyond
``block_at``. Its mode is BLOCK from the start, so it has no readiness issue.

**No exclusions.** Settings saves used to stall the loop ~85-115 ms erasing a flash page, and
the windows that might hold one of the server's saves were left out of the frame-time rule.
Since blinky-firmware#49 (the settings journal) a save only writes flash, so every window
counts, and a slow frame is a slow frame.

The window a ``json info`` read reports: the firmware publishes its last *closed* 5 s window
(blinky-firmware audio/LoopMetrics.h). Firmware since blinky-firmware#80 also says when it
closed and how long it ran (``frameWindowEndMs``, ``frameWindowMs``, uptime ms); the reply's
own ``millis`` maps that into host time (``w_start``, ``w_end`` in the run record).
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import time
from dataclasses import asdict, dataclass
from typing import Any

from ..paths import data_dir

log = logging.getLogger(__name__)

WARN, BLOCK = "warn", "block"
# A rule's result in one run.
PASS, WARNED, FAILED, NO_DATA = "pass", "warn", "fail", "no data"


@dataclass(frozen=True)
class Rule:
    name: str
    what: str
    threshold: float
    unit: str
    # "max": the run's largest value must be <= threshold; "min": its smallest >=; "abs": its
    # value must be within +-threshold (a signed offset from a calibration).
    worst: str
    issues: tuple[int, ...]  # the blinky-firmware issues it waits on
    mode: str = WARN
    # Graded rules only: the block level. Within ``threshold`` passes, between it and
    # ``block_at`` warns, beyond ``block_at`` fails. Such a rule's mode is BLOCK (it can fail
    # a run), but its warn band never does: room for a deliberate trade, a hard stop for
    # outliers and bugs (owner, 2026-11-30).
    block_at: float | None = None


# The strict rules, defined once. Switching one to blocking is its mode, WARN -> BLOCK: the
# owner's decision, once the readiness tracker shows it passing (docs/DEV_LOOP.md).
RULES: tuple[Rule, ...] = (
    # Blocking since 2026-11-26 (owner): each passed 5 builds in a row (blinky_time #444, #445,
    # #448) once blinky-firmware#49 and #23 removed the save and stream stalls. frame_time went
    # from the release gate's old 100 ms disaster floor to 50 ms, about 2x the worst window seen
    # (15-27 ms before blinky-firmware#23, 13-18 ms since; saves and streaming included).
    # blinky-firmware's release_gate.py matches it.
    Rule(
        "frame_time",
        "longest frame in every 5 s loop window (maxFrameMs)",
        50.0,
        "ms",
        "max",
        (),
        BLOCK,
    ),
    Rule("fps", "loop fps in every 5 s window, sustained", 60.0, "fps", "min", (), BLOCK),
    Rule("overrun_growth", "audioOverruns growth across the run", 0.0, "", "max", (), BLOCK),
    # Stream lines the firmware skipped whole because the host wasn't draining its serial
    # buffer (blinky-firmware#85: ``streamDropped`` in ``json info``). Any skip means the
    # server missed analysis data the run judged on.
    Rule(
        "stream_dropped",
        "stream lines skipped by the firmware across the run (streamDropped growth)",
        0.0,
        "",
        "max",
        (),
        BLOCK,
    ),
    # Slots a hardware frame clock presented no new frame for (blinky-firmware's 60 fps
    # PresentClock, the ESP32-S3 first: framesLate in json info). The owner's goal is exactly
    # 60 fps (2026-11-30): a late slot is a repeated frame. Free-running firmware has no data.
    # Blocking since 2026-12-02 (owner): passed 5 builds in a row (readiness issue #541), and both
    # chips now run the hardware frame clock.
    Rule(
        "frames_late",
        "frame-clock slots with no new frame across the run (framesLate growth)",
        0.0,
        "",
        "max",
        (),
        BLOCK,
    ),
    # Blocking since 2026-11-29 (owner), with stream_dropped above: each passed 5 builds in a
    # row (readiness issues #464, #466, #467, #468). Measured only by the quality suite and
    # dev.py test pace, so they fail dev runs, not a commit status (docs/DEV_LOOP.md 5.1).
    # Only where the tempo holds steady since 2026-12-31 (owner): its jumps are reported beside.
    Rule(
        "beat_pace",
        "beats counted vs the tempo, where it holds steady in 60 s of music",
        0.03,
        "",
        "max",
        (),
        BLOCK,
    ),
    Rule("music_level", "mean mic level with music playing", 0.05, "", "min", (), BLOCK),
    Rule("music_onsets", "pulse onsets with music playing", 1.0, "/s", "min", (), BLOCK),
    # The spectral frame's time end to end (json info frameUs: the mic read through processFrame, wall time), the mean
    # of each 5 s window, the worst window. The audio CPU budget (blinky-firmware COUPLED_RHYTHM_PLAN R6, re-based by
    # the owner on 2026-12-10; it replaced rhythm_signals_cost, 200 us of the rhythm code's own time, which now rides
    # along as context): 75 % of the 16 ms frame period, the line where the firmware's load governor starts shedding
    # (core/audio/LoadGovernor.h kRaisePermille, calibrated in blinky-firmware#188). On the nRF52840 the listener is a
    # task below the LED loop, so the wall counts the renderer and the SoftDevice too: it says how much of the frame is
    # left for everything. The failures themselves block: frames_late and overrun_growth. Firmware before frameUs: no
    # data. Warn only, as every new rule starts.
    Rule(
        "spectral_frame_time",
        "the spectral frame's mean time end to end in every 5 s window (frameUs), against 75% of its 16 ms period",
        12.0,
        "ms",
        "max",
        (),
    ),
    # Serial output the firmware dropped while the host was reading (blinky-firmware#317:
    # serialDropped in json info, bytes since boot): the growth between the run's own reads, so
    # only while blinky-server had the port open and was reading. The boot log right after a
    # flash, dropped while the port is closed for the deploy (~13 s), is in the first read's
    # count and never in the growth. Firmware before #317: no data. Blocking since 2026-12-07
    # (owner, after blinky_time#587: 10 builds passed with no warning).
    Rule(
        "serial_dropped",
        "serial output the firmware dropped while the host read (serialDropped growth across "
        "the run's reads)",
        0.0,
        "B",
        "max",
        (),
        BLOCK,
    ),
    # Samples at int16 full scale while the run played (json info clipSamples' growth): the speaker
    # is too loud for the mics, so what the chips detect is partly distortion. From at least
    # 2026-11-25 to 2026-12-13 the box played 12 dB too loud with nothing saying so, and the
    # ESP32-S3's splatter at every loud kick read as better kick detection than the nRF52840's
    # (blinky-firmware COUPLED_RHYTHM_PLAN section 9). A rig fault, not the firmware's: warn.
    Rule(
        "mic_clipping",
        "clipped mic samples across the run (clipSamples growth)",
        0.0,
        "",
        "max",
        (),
    ),
    # The loop task's least free stack (json info loopStackFree: FreeRTOS's high-water mark x the
    # word size, so bytes on both chips; since boot), the smallest over the run's reads. A stack
    # overflow on the loop task is a crash loop (blinky-firmware#375's head dropped USB three times
    # in ~45 s and went to its bootloader). The loop stacks are 4 KB (nRF52840) and 8 KB (ESP32-S3).
    # The floor, 1 KB: every json info the box read from 2026-11-24 to 2026-12-07 (the
    # loop_stack_free_bytes metric) held 1348-2192 B on the nRF52840 and 3788-5516 B on the S3, so
    # no build seen would warn, except S3 reads of 382 and 828 B on 2026-11-27/28, while its
    # tracker still ran on the loop task: it catches both (512 B would pass the 828, 90% of the
    # stack used). A high-water mark only covers the paths the run took, so the floor leaves room
    # for what it didn't: an exception frame with FPU state (104 B on the nRF52840's Cortex-M4F)
    # and the context switch's save (~100 B) at a deeper point, FreeRTOS's overflow check (the
    # last 16 words, 64 B), and one more buffer the size of the largest the loop already keeps on
    # its stack (SerialConsole's 768 B line buffer).
    # Firmware without the field (or loopStackFree null: setup() didn't capture the loop task):
    # no data. Warn only, as every new rule starts (docs/DEV_LOOP.md).
    Rule(
        "loop_stack_free",
        "least free loop-task stack over the run's reads (loopStackFree, the high-water mark since "
        "boot)",
        1024.0,
        "B",
        "min",
        (),
    ),
    # The chip's detection latency against the rig's calibration (testing/detection_latency.py):
    # per track the music's check minus the measured lag, the median over the run's tracks that
    # caught kickR50 >= 0.5. Graded (owner, 2026-11-30: "a bit of variation is ok and we need
    # room for compromise if a more accurate algorithm is slower, but we do need to catch
    # outliers and bugs"):
    # - good within +-10 ms: 3.4 sd of one track at calibration (sd 2.9 ms), so the calibrated
    #   firmware's runs stay inside;
    # - warn to +-30 ms: a firmware that detects later on purpose (a longer window, one more
    #   16 ms hop) is reported in every run, never failed;
    # - block beyond +-30 ms: a whole tight scoring window (kickR30) off, about 10 sd. Later
    #   than that is a bug (a lost hop, a buffering or delivery regression); earlier than
    #   that is physically impossible for the chip, so a measuring or scoring bug.
    Rule(
        "detection_latency",
        "detection latency vs the rig's calibration: median lagCheckMs - lagMs over tracks "
        "with kickR50 >= 0.5",
        10.0,
        "ms",
        "abs",
        (),
        BLOCK,
        block_at=30.0,
    ),
)
BY_NAME = {r.name: r for r in RULES}

# Readiness: passed on this many distinct firmware builds in a row (docs/DEV_LOOP.md).
READY_AFTER = int(os.environ.get("BLINKY_STRICT_READY_AFTER") or 5)
WINDOW_S = 5.0  # blinky-firmware LoopMetrics::WINDOW_MS
PACE_SLACK_BEATS = 2.0  # a beat either way at each end of the window is sampling, not drift
RECORD_KEEP = 500  # lines of the run record kept

ORDER = {FAILED: 3, WARNED: 2, PASS: 1, NO_DATA: 0}

# A loop window's serial link counters and the json info field each is (blinky-firmware#317, both
# chips; since boot): false "no host" readings the firmware absorbed, host disconnects it saw,
# and the bytes and whole lines it dropped. Firmware before #317: None.
SERIAL_FIELDS = {
    "serial_flaps": "serialFlaps",
    "serial_disconnects": "serialDisconnects",
    "serial_dropped": "serialDropped",
    "serial_dropped_lines": "serialDroppedLines",
}


def threshold(name: str) -> float:
    return BY_NAME[name].threshold


def table() -> list[dict[str, Any]]:
    return [asdict(r) for r in RULES]


def clock(t: float) -> str:
    """hh:mm:ss.mmm, the box's local time."""
    ms = round(t * 1000)  # rounded once, so .9996 s carries into the next second
    return time.strftime("%H:%M:%S", time.localtime(ms // 1000)) + f".{ms % 1000:03d}"


# -- measuring ---------------------------------------------------------------------------------


def window(info: dict[str, Any], t: float, where: str) -> dict[str, Any]:
    """One ``json info`` read's loop metrics, with the host time it was read and where. With
    firmware that reports its window's close time, also the window's host-time span
    (``w_start``, ``w_end``)."""
    out = {
        "t": round(t, 3),
        "ms": info.get("millis"),
        "fps": info.get("fps"),
        "max_frame_ms": info.get("maxFrameMs"),
        "overruns": info.get("audioOverruns"),
        "clipped": info.get("clipSamples"),
        "stream_dropped": info.get("streamDropped"),  # firmware before blinky-firmware#85: None
        # A chip on a hardware frame clock (the ESP32-S3's 60 fps PresentClock) reports its
        # rate and the slots it presented no new frame for; free-running firmware: None.
        "frame_clock_hz": info.get("frameClockHz"),
        "frames_late": info.get("framesLate"),
        # RhythmSignals' time per frame (window mean) and state size: firmware before
        # blinky-firmware#258, None.
        "rs_us": info.get("rsUs"),
        "rs_max_us": info.get("rsMaxUs"),  # the window's worst frame (a cycle start, a decision)
        "rs_bytes": info.get("rsBytes"),
        # Where that time goes (window means, us, in AudioTracker::RsStage order: the kick evidence's bands, pickers,
        # kick evidence, decision, S3 + peakiness/trust, snare score, votes; blinky-firmware#320; the table and the cycle
        # choice until #402) and the
        # snare score's share (#315); earlier firmware: None.
        "rs_stage_us": info.get("rsStageUs"),
        # The code's own time (each stage's clean mean per call x its calls per frame since the fix of the
        # blinky-firmware#320 review; the clean-frame mean before), per stage (null where a stage that ran had no
        # clean span: then the total is null too), and the shares of frames an interrupt landed in / none did (null on
        # a chip without an exception counter; rsCleanPct only on firmware with the fix).
        "rs_clean_us": info.get("rsCleanUs"),
        "rs_stage_clean_us": info.get("rsStageCleanUs"),
        "rs_int_pct": info.get("rsIntPct"),
        "rs_clean_pct": info.get("rsCleanPct"),
        # The cost profile's own state, bytes, apart from rsBytes (the fix of the blinky-firmware#320 review).
        "rs_prof_bytes": info.get("rsProfBytes"),
        "sn_us": info.get("snUs"),
        # Why each late slot was late, per kind since boot (LATE_KINDS order), and the render
        # timing at the last one; SerialOut's blocked writes (command replies and logs, on the
        # loop task). Firmware before blinky-firmware#271: None.
        "frames_late_by": info.get("framesLateBy"),
        "last_late_why": info.get("lastLateWhy"),
        "last_late_render_us": info.get("lastLateRenderUs"),
        "last_late_render_peak_us": info.get("lastLateRenderPeakUs"),
        "last_late_lead_us": info.get("lastLateLeadUs"),
        "serial_waits": info.get("serialWaits"),
        "serial_wait_max_ms": info.get("serialWaitMaxMs"),
        "serial_high_water": info.get("serialHighWater"),
        "serial_stalls": info.get("serialStalls"),
        **{k: info.get(f) for k, f in SERIAL_FIELDS.items()},
        # Did a late slot's render start late or run long? The frame clock's renders moved past
        # a slot already gone (the loop overran: started late) and render waits that timed out;
        # the longest render + show() since boot (ran long if it passed the lead); the audio
        # frame's worst update and frame stages in the window (the listener, which the loop
        # waits on in a settings call).
        "past_slot_wakes": info.get("pastSlotWakes"),
        "clock_wait_timeouts": info.get("clockWaitTimeouts"),
        "render_max_ever_us": info.get("renderMaxEverUs"),
        "render_lead_us": info.get("renderLeadUs"),
        "update_max_us": info.get("updateMaxUs"),
        # The spectral frame end to end, the window's mean and longest, us (spectral_frame_time).
        "frame_us": info.get("frameUs"),
        "frame_max_us": info.get("frameMaxUs"),
        # The loop task's least free stack since boot, bytes (strict rule loop_stack_free).
        "loop_stack_free": info.get("loopStackFree"),
        "where": where,
    }
    span = window_span(info, t)
    if span is not None:
        out["w_start"], out["w_end"] = round(span[0], 3), round(span[1], 3)
    return out


def window_span(info: dict[str, Any], t: float) -> tuple[float, float] | None:
    """The host-time span of the window a read at ``t`` reports, or None if the firmware doesn't
    say when it closed (before blinky-firmware#80) or no window has closed yet."""
    end_ms, len_ms, now_ms = (
        info.get("frameWindowEndMs"),
        info.get("frameWindowMs"),
        info.get("millis"),
    )
    if not (
        isinstance(end_ms, int | float)
        and isinstance(len_ms, int | float)
        and isinstance(now_ms, int | float)
    ):
        return None
    if end_ms <= 0 or len_ms <= 0 or end_ms > now_ms:
        return None  # nothing closed yet, or a reading that can't be placed
    w_end = t - (now_ms - end_ms) / 1000.0  # the read's own host-minus-millis offset
    return w_end - len_ms / 1000.0, w_end


def _row(rule: Rule, value: float | None, ok: bool | None, **extra: Any) -> dict[str, Any]:
    status = NO_DATA if value is None or ok is None else PASS if ok else WARNED
    # A plain block rule fails past its threshold; a graded one only past its block level.
    graded_warn = rule.block_at is not None and _within(rule, float(value or 0), rule.block_at)
    if status == WARNED and rule.mode == BLOCK and not graded_warn:
        status = FAILED
    return {
        "rule": rule.name,
        "mode": rule.mode,
        "threshold": rule.threshold,
        "block_at": rule.block_at,
        "unit": rule.unit,
        "worst_is": rule.worst,
        "issues": list(rule.issues),
        "status": status,
        "worst": value,
        **extra,
    }


def _within(rule: Rule, value: float, limit: float | None = None) -> bool:
    """``value`` within the rule's threshold, or within ``limit`` (a graded rule's block_at)."""
    lim = rule.threshold if limit is None else limit
    if rule.worst == "abs":
        return abs(value) <= lim
    return value <= lim if rule.worst == "max" else value >= lim


def _badness(rule: Rule, value: float | None) -> float:
    """How far toward failing a value is, larger worse (the worst device first)."""
    v = float(value or 0)
    return abs(v) if rule.worst == "abs" else v if rule.worst == "max" else -v


def _frame_time(windows: list[dict[str, Any]]) -> dict[str, Any]:
    rule = BY_NAME["frame_time"]
    got = [w for w in windows if w.get("max_frame_ms") is not None]
    if not got:
        return _row(rule, None, None, samples=0)
    w = max(got, key=lambda x: float(x["max_frame_ms"]))
    v = float(w["max_frame_ms"])
    return _row(rule, v, _within(rule, v), at=clock(w["t"]), where=w.get("where"), samples=len(got))


# A frame-clocked chip's loop runs at exactly its clock's rate, so its fps reads that rate to
# a window's rounding (60.0 +- 0.02): "at least 60" would flap on 59.99. Such a chip passes at
# the rule's threshold less this slack: the slack absorbs rounding only. The firmware's window
# (LoopMetrics) opens and closes on a frame and counts whole frames over its millis, so the
# only error is that millisecond, +-0.012 fps over 5 s. One frame slot missed in a 5 s window
# reads 300 frames over 5017 ms, 59.80 fps: the slack is half of that, so a single missed slot
# fails the rule (owner: exactly 60 fps, no dropped frames). The floor stays the threshold,
# never the clock the firmware reports, so a build that clocks slower (30 Hz, keeping up, no
# late slots) still fails.
FPS_CLOCK_SLACK = 0.1


def _fps(windows: list[dict[str, Any]]) -> dict[str, Any]:
    rule = BY_NAME["fps"]
    got = [w for w in windows if w.get("fps") is not None]
    if not got:
        return _row(rule, None, None, samples=0)
    w = min(got, key=lambda x: float(x["fps"]))
    v = float(w["fps"])
    clock_hz = w.get("frame_clock_hz")
    if isinstance(clock_hz, int | float) and clock_hz > 0:
        return _row(
            rule,
            v,
            v >= rule.threshold - FPS_CLOCK_SLACK,
            at=clock(w["t"]),
            where=w.get("where"),
            samples=len(got),
            frame_clock_hz=float(clock_hz),
        )
    return _row(rule, v, _within(rule, v), at=clock(w["t"]), where=w.get("where"), samples=len(got))


def _reads(windows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    """The reads that report ``key``, in time order."""
    return sorted(
        (w for w in windows if w.get(key) is not None and w.get("ms") is not None),
        key=lambda x: float(x["t"]),
    )


def _summed(got: list[dict[str, Any]], key: str) -> int:
    """A counter's growth summed over consecutive reads, skipping a pair across a reboot (the
    counter restarts; the reboot itself is the blocking checks' to judge)."""
    return sum(
        max(0, int(b[key]) - int(a[key]))
        for a, b in itertools.pairwise(got)
        if int(b["ms"]) >= int(a["ms"])
    )


def _growth(rule: Rule, key: str, windows: list[dict[str, Any]]) -> dict[str, Any]:
    """A counter's growth across the run (``_summed``)."""
    got = _reads(windows, key)
    if len(got) < 2:
        return _row(rule, None, None, samples=len(got))
    growth = _summed(got, key)
    return _row(
        rule,
        float(growth),
        _within(rule, growth),
        at=f"{clock(got[0]['t'])}-{clock(got[-1]['t'])}",
        where=f"{got[0].get('where')} to {got[-1].get('where')}",
        samples=len(got),
    )


# The share of a window's frames no interrupt landed in below which its own time isn't counted (the wall is): too few
# clean spans for a stage's clean mean per call to stand for its calls.
RS_MIN_CLEAN_PCT = 50.0


def _rs_clean_pct(w: dict[str, Any]) -> float | None:
    """The window's share of frames no interrupt landed in: rsCleanPct, or 100 - rsIntPct from firmware before it;
    None where the chip doesn't count preemption."""
    if w.get("rs_clean_pct") is not None:
        return float(w["rs_clean_pct"])
    if w.get("rs_int_pct") is not None:
        return 100.0 - float(w["rs_int_pct"])
    return None


def _rs_stage_bound(w: dict[str, Any]) -> tuple[float, list[int]] | None:
    """Where the firmware's own total is null because some stage that ran was never in a clean span: the sum over the
    stages of each one's own time (rsStageCleanUs) where it is known and its wall time (rsStageUs) where it isn't, with
    the stages taken at wall. The firmware's total is that same sum over the known stages (audio/RsOwnTime.h), so this
    is its total with the unknown stages' wall time standing in: an upper bound, never below the stage's own time. Such
    stages are the ones that run once a cycle as one long span (S3, the pattern lock signal's cycle work), which an
    interrupt nearly always lands in on the nRF52840. None where the split can't give it: no split, lists of different
    lengths, or a stage unknown in both."""
    walls, owns = w.get("rs_stage_us"), w.get("rs_stage_clean_us")
    if (
        not isinstance(walls, list)
        or not isinstance(owns, list)
        or not owns
        or len(walls) != len(owns)
    ):
        return None
    total, at_wall = 0.0, []
    for k, (wall, own) in enumerate(zip(walls, owns, strict=True)):
        if own is not None:
            total += float(own)
        elif wall is not None:
            total += float(wall)
            at_wall.append(k)
        else:
            return None
    return total, at_wall


def _rs_own_us(w: dict[str, Any]) -> float | None:
    """A window's rhythm time: the code's own time (blinky-firmware COUPLED_RHYTHM_PLAN section 8) where the chip counts
    preemption and at least RS_MIN_CLEAN_PCT of the window's frames were clean: rsCleanUs, or where the firmware couldn't estimate it (rsCleanUs null: a stage that ran was never
    clean) the per-stage bound (_rs_stage_bound). Else the wall rsUs: a chip without the counter, firmware before #320,
    a window mostly preempted, or no per-stage split to bound it with."""
    if _rs_judges_own(w):
        if w.get("rs_clean_us") is not None:
            return float(w["rs_clean_us"])
        bound = _rs_stage_bound(w)
        assert bound is not None  # _rs_judges_own checked it
        return bound[0]
    wall = w.get("rs_us")
    return None if wall is None else float(wall)


def _rs_judges_own(w: dict[str, Any]) -> bool:
    pct = _rs_clean_pct(w)
    if pct is None or pct < RS_MIN_CLEAN_PCT:
        return False
    return w.get("rs_clean_us") is not None or _rs_stage_bound(w) is not None


def _rs_wall_stages(w: dict[str, Any]) -> list[int] | None:
    """The stages the own time took at wall (_rs_stage_bound); None where own time wasn't counted."""
    if not _rs_judges_own(w):
        return None
    if w.get("rs_clean_us") is not None:
        return []
    bound = _rs_stage_bound(w)
    return None if bound is None else bound[1]


def _rhythm(windows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The rhythm code's share of the frame (blinky-firmware RhythmSignals; json info rsUs and its split), context on
    spectral_frame_time's row, not judged (R6's CPU budget is the frame's time since 2026-12-10): its worst window by
    own time (_rs_own_us), with that window's wall time, preempted share and split. Firmware before rsUs: None."""
    got = [w for w in windows if _rs_own_us(w) is not None]
    if not got:
        return None
    w = max(got, key=lambda x: _rs_own_us(x) or 0.0)
    v = _rs_own_us(w)
    assert v is not None
    walls = [float(x["rs_us"]) for x in got if x.get("rs_us") is not None]
    return dict(
        own_us=v,
        at=clock(w["t"]),
        where=w.get("where"),
        samples=len(got),
        bytes=w.get("rs_bytes"),
        # that window's wall time and preempted share, the worst wall window, the split by stage (wall and own) and the
        # snare score's share
        wall_us=None if w.get("rs_us") is None else float(w["rs_us"]),
        wall_max_us=max(walls, default=None),
        interrupted_pct=w.get("rs_int_pct"),
        clean_pct=_rs_clean_pct(w),
        own_counted=_rs_judges_own(w),
        prof_bytes=w.get("rs_prof_bytes"),
        stages=w.get("rs_stage_us"),
        clean_us=w.get("rs_clean_us"),
        stages_clean=w.get("rs_stage_clean_us"),
        # the stages counted at their wall time (own time unknown: _rs_stage_bound), [] where none were
        wall_stages=_rs_wall_stages(w),
        sn_us=w.get("sn_us"),
        # the worst single frame over every window, and where
        max_us=max(
            (float(x["rs_max_us"]) for x in got if x.get("rs_max_us") is not None), default=None
        ),
        max_where=max(
            (x for x in got if x.get("rs_max_us") is not None),
            key=lambda x: float(x["rs_max_us"]),
            default={},
        ).get("where"),
    )


# The spectral frame's period (256 samples at 16 kHz), for the share of it a window's mean frame takes.
SPECTRAL_FRAME_PERIOD_US = 16_000.0


def _spectral_frame_time(windows: list[dict[str, Any]]) -> dict[str, Any]:
    rule = BY_NAME["spectral_frame_time"]
    rhythm = _rhythm(windows)
    got = [w for w in windows if w.get("frame_us") is not None]
    if not got:
        return _row(rule, None, None, samples=0, rhythm=rhythm)
    w = max(got, key=lambda x: float(x["frame_us"]))
    v = float(w["frame_us"]) / 1000.0
    return _row(
        rule,
        v,
        _within(rule, v),
        at=clock(w["t"]),
        where=w.get("where"),
        samples=len(got),
        # context, not judged: the share of the period, that window's longest frame (a single frame can run past the
        # period; the mic ring holds 8, so only the mean says whether the listener keeps up) and the rhythm code's part
        period_pct=round(100.0 * float(w["frame_us"]) / SPECTRAL_FRAME_PERIOD_US, 1),
        max_ms=None if w.get("frame_max_us") is None else float(w["frame_max_us"]) / 1000.0,
        rhythm=rhythm,
    )


def _overruns(windows: list[dict[str, Any]]) -> dict[str, Any]:
    return _growth(BY_NAME["overrun_growth"], "overruns", windows)


def _stream_dropped(windows: list[dict[str, Any]]) -> dict[str, Any]:
    return _growth(BY_NAME["stream_dropped"], "stream_dropped", windows)


def _serial_dropped(windows: list[dict[str, Any]]) -> dict[str, Any]:
    """serialDropped's growth (bytes), with the other serial counters' growth over the same reads
    (not judged): the whole lines dropped, the false "no host" readings absorbed (``flaps``: rising
    with nothing dropped is the link flapping while the host reads) and the disconnects seen."""
    row = _growth(BY_NAME["serial_dropped"], "serial_dropped", windows)
    if row["status"] == NO_DATA:
        return row
    for name, key in (
        ("lines", "serial_dropped_lines"),
        ("flaps", "serial_flaps"),
        ("disconnects", "serial_disconnects"),
    ):
        got = _reads(windows, key)
        row[name] = _summed(got, key) if len(got) >= 2 else None
    return row


# blinky-firmware PresentStats::Late, the order of json info's framesLateBy (#271).
LATE_KINDS = (
    "render held off",
    "prepare late",
    "skipped",
    "not staged",
    "wire busy",
    "armed too late",
)


def _late_kind(k: Any) -> str | None:
    if isinstance(k, int) and 0 <= k < len(LATE_KINDS):
        return LATE_KINDS[k]
    return None  # -1: none yet; firmware before #271: no field


def _counter_rise(a: dict[str, Any], b: dict[str, Any], key: str) -> int | None:
    if isinstance(a.get(key), int | float) and isinstance(b.get(key), int | float):
        return max(0, int(b[key]) - int(a[key]))
    return None


def late_rises(windows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each pair of consecutive reads that framesLate rose between (a pair across a reboot
    skipped, as in the growth): where the slot went late, by kind, the render timing at the last
    late slot, and SerialOut's blocked writes over the same span (blinky-firmware#271)."""
    got = sorted(
        (w for w in windows if w.get("frames_late") is not None and w.get("ms") is not None),
        key=lambda x: float(x["t"]),
    )
    out = []
    for a, b in itertools.pairwise(got):
        if int(b["ms"]) < int(a["ms"]) or int(b["frames_late"]) <= int(a["frames_late"]):
            continue
        rise: dict[str, Any] = {
            "late": int(b["frames_late"]) - int(a["frames_late"]),
            "after": a.get("where"),
            "before": b.get("where"),
            "at": f"{clock(a['t'])}-{clock(b['t'])}",
        }
        ka, kb = a.get("frames_late_by"), b.get("frames_late_by")
        if isinstance(ka, list) and isinstance(kb, list) and len(ka) == len(kb):
            rise["by"] = {
                (LATE_KINDS[i] if i < len(LATE_KINDS) else f"kind {i}"): int(y) - int(x)
                for i, (x, y) in enumerate(zip(ka, kb, strict=True))
                if int(y) > int(x)
            }
        if _late_kind(b.get("last_late_why")) is not None:
            rise["last"] = {
                "why": _late_kind(b.get("last_late_why")),
                "render_us": b.get("last_late_render_us"),
                "render_peak_us": b.get("last_late_render_peak_us"),
                "lead_us": b.get("last_late_lead_us"),
            }
        if b.get("serial_waits") is not None:
            rise["serial"] = {
                "waits": _counter_rise(a, b, "serial_waits"),
                "stalls": _counter_rise(a, b, "serial_stalls"),
                "wait_max_ms": b.get("serial_wait_max_ms"),  # since boot
                "high_water": b.get("serial_high_water"),  # since boot, bytes of 8192
            }
        if b.get("past_slot_wakes") is not None or b.get("render_max_ever_us") is not None:
            rise["clock"] = {
                "past_slot_wakes": _counter_rise(a, b, "past_slot_wakes"),
                "wait_timeouts": _counter_rise(a, b, "clock_wait_timeouts"),
                "render_max_ever_us": b.get("render_max_ever_us"),  # since boot
                "render_max_ever_rose": _counter_rise(a, b, "render_max_ever_us"),
                "lead_us": b.get("render_lead_us"),
                "update_max_us": b.get("update_max_us"),  # the window before the read
                "frame_max_us": b.get("frame_max_us"),
            }
        out.append(rise)
    return out


def _frames_late(windows: list[dict[str, Any]]) -> dict[str, Any]:
    row = _growth(BY_NAME["frames_late"], "frames_late", windows)
    rises = late_rises(windows)
    if rises:
        row["rises"] = rises
    # Every run, late or not: the longest render since boot at the last read, and the audio
    # frame's worst update stage over the reads, so clean runs compare with late ones.
    ever = [w["render_max_ever_us"] for w in windows if w.get("render_max_ever_us") is not None]
    upd = [w["update_max_us"] for w in windows if w.get("update_max_us") is not None]
    if ever:
        row["render_max_ever_us"] = max(ever)
    if upd:
        row["update_max_us"] = max(upd)
    return row


def _loop_stack_free(windows: list[dict[str, Any]]) -> dict[str, Any]:
    """The least free loop-task stack over the reads: each read is already a minimum since boot,
    so the lowest read is the run's (a reboot between reads starts the mark again, and both
    boots' reads count)."""
    rule = BY_NAME["loop_stack_free"]
    got = [w for w in windows if w.get("loop_stack_free") is not None]
    if not got:
        return _row(rule, None, None, samples=0)
    w = min(got, key=lambda x: float(x["loop_stack_free"]))
    v = float(w["loop_stack_free"])
    return _row(rule, v, _within(rule, v), at=clock(w["t"]), where=w.get("where"), samples=len(got))


def _music(music: dict[str, Any] | None, pace: dict[str, Any] | None) -> list[dict[str, Any]]:
    out = []
    level = (music or {}).get("level_mean")
    onsets = (music or {}).get("onsets_per_s")
    r = BY_NAME["music_level"]
    out.append(_row(r, level, None if level is None else _within(r, float(level))))
    r = BY_NAME["music_onsets"]
    out.append(_row(r, onsets, None if onsets is None else _within(r, float(onsets))))
    r = BY_NAME["beat_pace"]
    p = pace or {}
    tempo = (
        f"steady {p['steady_s']} of {p['seconds']} s, {p['jumps']} tempo jumps, "
        f"{p['bpm_range'][0]:g} to {p['bpm_range'][1]:g} BPM"
        if "steady_s" in p
        else p.get("detail")
    )
    if p.get("error") is None:
        out.append(_row(r, None, None, where=tempo))
    else:
        err = float(p["error"])
        slack = abs(float(p["counted"]) - float(p["expected"])) <= PACE_SLACK_BEATS
        out.append(
            _row(
                r,
                err,
                _within(r, err) or slack,
                where=f"{p['counted']} counted, {p['expected']} expected; {tempo}",
            )
        )
    return out


def _detection(latency: dict[str, Any] | None) -> dict[str, Any]:
    """detection_latency over one device's runs (detection_latency.summarize's entry): the
    median offset of the runs that count; the ones left out are named with the reason."""
    rule = BY_NAME["detection_latency"]
    if not latency:
        return _row(rule, None, None)
    runs = latency.get("runs") or []
    left_out = [
        {"track": x.get("track"), "offset_ms": x.get("offset_ms"), "why": x.get("why")}
        for x in runs
        if not x.get("counted")
    ]
    n = int(latency.get("counted") or 0)
    median = latency.get("median_ms")
    where = f"median of {n} of {len(runs)} tracks" if n else f"none of {len(runs)} tracks counted"
    if median is None:
        return _row(rule, None, None, where=where, samples=0, left_out=left_out)
    v = float(median)
    return _row(rule, v, _within(rule, v), where=where, samples=n, left_out=left_out)


def evaluate(
    windows: list[dict[str, Any]],
    music: dict[str, Any] | None = None,
    pace: dict[str, Any] | None = None,
    latency: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """One device's run: every rule's row (status, worst value, where, exclusions)."""
    rows = [
        _frame_time(windows),
        _fps(windows),
        _overruns(windows),
        _stream_dropped(windows),
        _frames_late(windows),
        _spectral_frame_time(windows),
        _serial_dropped(windows),
        _growth(BY_NAME["mic_clipping"], "clipped", windows),
        _loop_stack_free(windows),
        *_music(music, pace),
        _detection(latency),
    ]
    by = {r["rule"]: r for r in rows}
    return [by[r.name] for r in RULES]


def combine(per_device: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Per rule, the worst device's row (its status first, then its value), named."""
    out = []
    for rule in RULES:
        rows = [
            {**r, "device": dev}
            for dev, rs in per_device.items()
            for r in rs
            if r["rule"] == rule.name
        ]
        if not rows:
            continue
        rows.sort(key=lambda r: (ORDER[r["status"]], _badness(rule, r["worst"])), reverse=True)
        out.append(rows[0])
    return out


def report(
    windows: dict[str, list[dict[str, Any]]],
    music: dict[str, dict[str, Any]] | None = None,
    latency: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The run's strict section: {"rules": the summary rows, "devices": each device's rows}.
    ``music``: per device, the quality suite's {"music", "beatpace"} (None: not measured).
    ``latency``: per device, detection_latency.summarize over the run's scored tracks (None:
    the run scored none)."""
    devices = sorted(set(windows) | set(music or {}) | set(latency or {}))
    per = {
        d: evaluate(
            windows.get(d) or [],
            ((music or {}).get(d) or {}).get("music"),
            ((music or {}).get(d) or {}).get("beatpace"),
            (latency or {}).get(d),
        )
        for d in devices
    }
    return {"rules": combine(per), "devices": per}


def failures(strict: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The block-mode rules that failed: these fail the run."""
    return [r for r in (strict or {}).get("rules") or [] if r["status"] == FAILED]


# The rules measured from the loop windows, and the ``json info`` field each reads. The
# hardware checks always read windows, so a blocking one of these with no data means the
# firmware stopped reporting the field: unmeasured() below, a failing check, never a pass.
WINDOW_FIELDS = {
    "frame_time": "maxFrameMs",
    "fps": "fps",
    "overrun_growth": "audioOverruns",
    "stream_dropped": "streamDropped",
    "frames_late": "framesLate",  # both chips' frame clocks (blinky-firmware#187, #200)
    "spectral_frame_time": "frameUs",
    "serial_dropped": "serialDropped",  # blinky-firmware#317
    "mic_clipping": "clipSamples",
    "loop_stack_free": "loopStackFree",  # blinky-firmware#186, #187
}
# The rules only the quality suite and ``dev.py test pace`` measure (music playing). The
# hardware checks never read them, so no data there is expected, never a failure; a blocking
# one fails a dev run, not a commit status (docs/DEV_LOOP.md 5.1).
MUSIC_RULES = frozenset({"beat_pace", "music_level", "music_onsets"})


def unmeasured(strict: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Per device, the block-mode window rules with no data (each row with its ``device``):
    a blocking rule that judged nothing must not pass silently (CLAUDE.md, No Silent
    Fallbacks). The quality-suite rules (music, pace, latency) aren't measured by every run, so
    they aren't here."""
    out = []
    for dev, rows in sorted(((strict or {}).get("devices") or {}).items()):
        for r in rows:
            if r["mode"] == BLOCK and r["status"] == NO_DATA and r["rule"] in WINDOW_FIELDS:
                out.append({**r, "device": dev})
    return out


def warnings(strict: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [r for r in (strict or {}).get("rules") or [] if r["status"] == WARNED]


def judge(
    windows: dict[str, list[dict[str, Any]]],
    source: str,
    music: dict[str, dict[str, Any]] | None = None,
    latency: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The run's strict section, and the metrics set."""
    from .. import telemetry

    out = report(windows, music, latency)
    telemetry.record_strict(source, out)
    if latency is not None:
        telemetry.record_detection_latency(source, latency)
    return out


# -- readiness: the record of runs, and each rule's streak --------------------------------------


def record_path() -> Any:
    """One line per firmware run that counts for readiness: JSON {at, source, sha, build,
    version, pr, rules: {name: {status, worst}}}."""
    return data_dir() / "strict-record.jsonl"


def records() -> list[dict[str, Any]]:
    p = record_path()
    if not p.exists():
        return []
    out = []
    for raw in p.read_text().splitlines():
        try:
            out.append(json.loads(raw))
        except json.JSONDecodeError:
            log.warning("strict record: an unreadable line skipped: %r", raw[:80])
    return out


def record_run(
    strict: dict[str, Any],
    *,
    source: str,
    sha: str,
    version: str | None,
    build: str | None = None,
    pr: int | None = None,
    at: float | None = None,
) -> dict[str, Any]:
    """Add a run (a staging quality suite, or hardware checks that passed on a PR or staging
    head) to the record. ``build``: what identifies the firmware build (default the sha; a
    staging commit with a PR head's tree is that head's build). A repeat of the same source and
    sha replaces its line (a retest, a repeated step)."""
    line = {
        "at": round(time.time() if at is None else at, 1),
        "source": source,
        "sha": sha,
        "build": build or sha,
        "version": version,
        "pr": pr,
        "rules": {
            r["rule"]: {"status": r["status"], "worst": r.get("worst")}
            for r in strict.get("rules") or []
        },
    }
    keep = [r for r in records() if (r.get("source"), r.get("sha")) != (source, sha)]
    rows = [*keep, line][-RECORD_KEEP:]
    p = record_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r) + "\n" for r in rows))
    tmp.replace(p)
    from .. import telemetry

    telemetry.record_streaks(readiness(rows))
    return line


def readiness(rows: list[dict[str, Any]] | None = None, n: int | None = None) -> dict[str, Any]:
    """Per rule: its streak (distinct builds in a row, newest first, whose every run with data
    passed), ready (streak >= n), and the evidence (those builds, and the warning that ended
    the streak, if any). A run without data for a rule doesn't count either way."""
    rows = records() if rows is None else rows
    n = READY_AFTER if n is None else n
    out: dict[str, Any] = {}
    for rule in RULES:
        builds: dict[str, dict[str, Any]] = {}
        for r in sorted(rows, key=lambda x: float(x.get("at") or 0)):
            res = (r.get("rules") or {}).get(rule.name) or {}
            if res.get("status") not in (PASS, WARNED, FAILED):
                continue
            b = builds.setdefault(r["build"], {"build": r["build"], "runs": []})
            b["last"] = float(r.get("at") or 0)
            b["runs"].append(
                {
                    "source": r.get("source"),
                    "sha": r.get("sha"),
                    "version": r.get("version"),
                    "pr": r.get("pr"),
                    "status": res["status"],
                    "worst": res.get("worst"),
                    "at": r.get("at"),
                }
            )
        streak: list[dict[str, Any]] = []
        broke: dict[str, Any] | None = None
        for b in sorted(builds.values(), key=lambda x: x["last"], reverse=True):
            bad = next((x for x in b["runs"] if x["status"] != PASS), None)
            if bad is not None:
                broke = bad
                break
            streak.append(b)
        out[rule.name] = {
            "mode": rule.mode,
            "streak": len(streak),
            "ready": len(streak) >= n,
            "needed": n,
            "builds": streak[:n],
            "broken_by": broke,
        }
    return out
