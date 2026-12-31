"""The staging suite's beat pace: beats counted vs the tempo, only where the tempo holds."""

from __future__ import annotations

import pytest

from blinky_server.testing.staging import beat_pace

Samples = list[tuple[float, float, int]]


def play(*stretches: tuple[float, int], lag: float = 0.0, place: int = 0) -> Samples:
    """One sample a second over (bpm, seconds) stretches; ``lag``: the share of beats the phase
    falls behind; ``place``: beats counted extra at each jump (the phase placed anew)."""
    out: Samples = []
    t, beats = 0, 0.0
    for k, (bpm, seconds) in enumerate(stretches):
        beats += place if k else 0
        for _ in range(seconds):
            out.append((float(t), bpm, int(beats) % 65536))
            t += 1
            beats += bpm / 60 * (1 - lag)
    return out


def test_a_steady_tempo_is_judged_whole() -> None:
    p = beat_pace(play((120.0, 61)))
    assert p == {
        "seconds": 60.0,
        "steady_s": 60.0,
        "jumps": 0,
        "bpm_range": [120.0, 120.0],
        "counted": 120,
        "expected": 120.0,
        "error": 0.0,
    }


def test_a_jump_is_reported_and_not_judged() -> None:
    p = beat_pace(play((116.0, 25), (38.0, 25), (116.0, 11), place=3))
    assert p is not None
    assert p["jumps"] == 2 and p["bpm_range"] == [38.0, 116.0] and p["steady_s"] == 58.0
    assert abs(p["counted"] - p["expected"]) <= 2  # not the 6 beats the two jumps added


def test_lost_beats_still_show_beside_jumps() -> None:
    p = beat_pace(play((116.0, 25), (58.0, 25), (116.0, 11), lag=0.1))
    assert p is not None and p["error"] == pytest.approx(0.1, abs=0.03)


def test_short_stretches_and_a_tempo_that_never_holds_are_no_measurement() -> None:
    p = beat_pace(play(*[(b, 6) for b in (116.0, 38.0) * 5]))
    assert p is not None and p["jumps"] == 9 and p["steady_s"] == 0.0
    assert "error" not in p
    assert "error" not in (beat_pace(play((116.0, 25))) or {})  # 24 s says too little


def test_a_tempo_that_drifts_is_followed() -> None:
    drift: Samples = []
    beats = 0.0
    for t in range(61):  # 100 to 160 BPM, 1 a second: no jump
        drift.append((float(t), 100.0 + t, int(beats)))
        beats += (100.5 + t) / 60
    p = beat_pace(drift)
    assert p is not None and p["jumps"] == 0 and p["error"] < 0.01


def test_a_lost_tempo_ends_the_stretch() -> None:
    p = beat_pace(play((120.0, 31), (0.0, 20), (120.0, 10)))
    assert p is not None and p["steady_s"] == 30.0 and p["counted"] == 60
    assert p["bpm_range"] == [120.0, 120.0]


def test_the_count_wraps() -> None:
    s = [(t, b, (c + 65530) % 65536) for t, b, c in play((120.0, 61))]
    p = beat_pace(s)
    assert p is not None and p["counted"] == 120


def test_no_tempo_or_one_sample_is_nothing() -> None:
    assert beat_pace([(0.0, 120.0, 0)]) is None
    assert beat_pace(play((0.0, 30))) is None
