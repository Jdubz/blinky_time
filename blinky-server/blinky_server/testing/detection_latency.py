"""The chip's detection latency against the rig's calibration, from every scored box run.

A box run is scored at its measured lag: the DAC start plus the rig's fixed path,
``audio_player.AUDIO_PATH_MS`` (docs/TEST_BOX.md, "Audio start"). That fixed path includes the
chip's own detection latency on purpose: a firmware that detects later loses score instead of
having the lag searched away. The scorer still searches the music within +-100 ms of the
measured lag (blinky-corpus ``lag.py``, ``lagCheckMs``), so

    offset = lagCheckMs - lagMs

is how much later (positive) or sooner the chip detected than the calibrated firmware did. At
calibration (2026-11-25, 28 runs, firmware b211-dev-c5f4d51a) it was -6.1 to +6.6 ms with sd 2.9
on the 26 well-detected runs, median +0.55.

**Which runs count.** The music's check needs detections on the drums. On a track where the
chip catches few kicks it locks onto whatever few matches it finds, so its offset says nothing
about latency: at calibration dubstep-edm-halftime (kickR50 0.25, +57 ms) and edm-trap-electro
(kickR50 0.31, -16 ms) were the only runs outside +-7 ms, and every other run had kickR50 >= 0.58.
So a run counts when its lag was measured, the music gave a check, and its kickR50 is at least
``MIN_KICK_R50``.

**The check must pin the lag.** Kicks detected are not enough: on techno-minimal-emotion (128.9
BPM, the nRF firing mostly on lone hats) kickR50 is 0.7-0.8 at every lag from -100 to +40 ms
around the measured one, so the check's argmax is an arbitrary point of a ~140 ms plateau (or,
on the S3, one of two refinement modes 40-90 ms apart): across weeks of staging builds that one
track read -1, -36, -46, -80..-94 and +95 ms while the 18-track median held -2..-4, and a dev
run on it alone failed the rule for nothing. The C++ scorer (blinky-corpus ``cpp/blinky_scoring/
lag.h``) reports how tightly the music pins its check: ``lagCheckWidthMs``, the width of the
check's 95% bootstrap interval (null: unbounded), and ``lagCheckAmbiguous``, another lag in the
check window that McNemar's test can't tell from the check's. A run counts only when its check
is not ambiguous and its width is at most ``MAX_CHECK_WIDTH_MS``. A drum score from before the
box ran the C++ scorer (2026-12-25) has neither key and is judged on kickR50 alone.

Every other run is listed with the reason, never dropped silently.

The blind spot this leaves: kickR50 is scored at the measured lag, so a drift past the +-50 ms
match tolerance would lower it and could leave the run out. Drifts that large also show as the
scorer's own ``lagNote`` ("disagrees with the measured one") and as falling drum scores; the
strict rule (``strict_rules`` ``detection_latency``, +-10 ms) warns long before that.
"""

from __future__ import annotations

import statistics
from typing import Any

# The fewest kicks the chip must catch (recall at +-50 ms) for the music's check to say anything
# about its latency (module docstring: the calibration runs split at 0.31 vs 0.58).
MIN_KICK_R50 = 0.5

# The widest 95% interval of the music's check (ms, ``lagCheckWidthMs``) at which it still pins the
# lag. On the box's captures of 2026-12-25 (staging jobs a61a7dd32dc8 and e6a4825429d3: all 18
# tracks on both chips, 360 runs, scored with the C++ scorer at their measured lag) every run of
# the ten tracks whose check repeats run to run (within +-11 ms) was 1-21 ms wide, and every run of
# techno-minimal-emotion 47-121 ms (nRF) and 88-90 ms (S3). 40 sits in that gap; a counted run's
# check is then known to +-20 ms, inside the rule's +-30 ms block level. The two jobs' medians
# (a61a / e6a4) barely move with the cut: nRF -0.6 / -1.9 ms (-0.6 / -2.1 without it), S3 -1.8 /
# -2.6 ms (-2.7 / -3.6), with 92 / 20 and 82 / 20 runs still counted (120 / 26 and 112 / 28).
MAX_CHECK_WIDTH_MS = 40.0


def run_offset(drums: dict[str, Any] | None) -> dict[str, Any]:
    """One run's offset (ms, ``lagCheckMs - lagMs``), whether it counts, and why not."""
    if not drums:
        return {"offset_ms": None, "counted": False, "why": "no drum score"}
    if drums.get("lagSource") != "measured":
        return {"offset_ms": None, "counted": False, "why": "lag not measured"}
    check, lag = drums.get("lagCheckMs"), drums.get("lagMs")
    if check is None or lag is None:
        return {"offset_ms": None, "counted": False, "why": "the music gave no check"}
    offset = round(float(check) - float(lag), 1)
    k = drums.get("kickR50")
    if k is None or float(k) < MIN_KICK_R50:
        why = f"kickR50 {k} < {MIN_KICK_R50:g}: too few kicks detected for the music's check"
        return {"offset_ms": offset, "counted": False, "why": why}
    unpinned = _unpinned(drums)
    if unpinned:
        return {"offset_ms": offset, "counted": False, "why": unpinned}
    return {"offset_ms": offset, "counted": True, "why": None}


def _unpinned(drums: dict[str, Any]) -> str | None:
    """Why the music's check doesn't pin the lag (the module docstring), or None when it does or
    the score doesn't say (one from before the box ran the C++ scorer has neither key)."""
    if drums.get("lagCheckAmbiguous") is True:
        ru = drums.get("lagCheckRunnerUpMs")
        other = f" ({ru:g} ms)" if isinstance(ru, int | float) else ""
        return f"the music's check is ambiguous: another lag{other} ties with it (McNemar)"
    if "lagCheckWidthMs" not in drums:
        return None
    w = drums["lagCheckWidthMs"]
    if w is None:
        return "the music's check doesn't pin the lag: its 95% interval is unbounded"
    if float(w) > MAX_CHECK_WIDTH_MS:
        return (
            f"the music's check doesn't pin the lag: its 95% interval is {float(w):g} ms wide"
            f" (> {MAX_CHECK_WIDTH_MS:g})"
        )
    return None


def summarize(
    results: list[dict[str, Any]], device_ids: list[str] | None = None
) -> dict[str, dict[str, Any]]:
    """Per device, over a job's validation results ([{track, run?, scores: {device: summary}}]):
    the median offset of the runs that count (None when none does), how many counted, and every
    run's offset with its reason when it didn't count.

    Scores are keyed by the first 12 characters of the chip id (workflows.validation_run); with
    ``device_ids`` (the run's full ids) each key is given back its full id, so the summary lines
    up with the strict rules' windows and the other per-device gauges."""
    full = {d[:12]: d for d in device_ids or []}
    out: dict[str, dict[str, Any]] = {}
    for r in results:
        for key, s in (r.get("scores") or {}).items():
            dev = full.get(key, key)
            row = {"track": r.get("track"), **run_offset((s or {}).get("drums"))}
            if r.get("run") is not None:
                row["run"] = r["run"]
            out.setdefault(dev, {"runs": []})["runs"].append(row)
    for d in out.values():
        counted = [x["offset_ms"] for x in d["runs"] if x["counted"]]
        d["median_ms"] = round(statistics.median(counted), 1) if counted else None
        d["counted"] = len(counted)
    return out
