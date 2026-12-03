"""beat_gate_review.py's analysis on synthetic data: the firmware's trust-to-gate map, beat
times from phase wraps, hit matching, the rule scores, and the camera's rise and lag."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parent))
import beat_gate_review as bg


def test_trust_to_gate_matches_the_firmware_points() -> None:
    q = np.array([-0.2, 0.0, 0.051, 0.462, 1.0, 1.5])
    assert np.allclose(bg.trust_to_gate(q), [0.0, 0.0, 0.3, 0.5, 1.0, 1.0])
    # linear between the knots, as AudioTracker::trustToGate
    assert bg.trust_to_gate(np.array([0.2565]))[0] == pytest.approx(0.4)
    # Water's threshold opens at Q 0.051, Fire's at Q 0.462
    assert bg.trust_to_gate(np.array([0.06]))[0] > bg.THRESHOLDS["water"]
    assert bg.trust_to_gate(np.array([0.45]))[0] < bg.THRESHOLDS["fire"]


def test_beat_times_interpolate_the_wrap() -> None:
    t = np.array([0.0, 0.1, 0.2, 0.3, 0.4])
    ph = np.array([0.7, 0.9, 0.1, 0.3, 0.5])  # wraps between 0.1 and 0.2, halfway
    bt, i = bg.beat_times(t, ph)
    assert list(i) == [1]
    assert bt[0] == pytest.approx(0.15)
    # a backward step is not a wrap
    bt, i = bg.beat_times(np.array([0.0, 0.1]), np.array([0.5, 0.4]))
    assert len(bt) == 0


def test_on_hit_uses_the_nearest_hit_on_either_side() -> None:
    hits = np.array([1.0, 2.0, 3.0])
    beats = np.array([0.95, 1.5, 2.06, 3.2, 0.5])
    assert list(bg.on_hit(beats, hits, 0.07)) == [True, False, True, False, False]
    assert list(bg.on_hit(beats, np.array([]), 0.07)) == [False] * 5


def test_rule_scores() -> None:
    shown = np.array([True, True, False, False, True])
    good = np.array([True, False, True, False, False])
    s = bg.rule_scores(shown, good)
    assert s["shown"] == 3 and s["on_hit"] == 2
    assert s["wrong_when_shown"] == pytest.approx(round(1 - 1 / 3, 3))
    assert s["missed_good"] == 0.5
    assert bg.rule_scores(np.zeros(3, bool), np.zeros(3, bool))["wrong_when_shown"] is None


def test_gates_scale_q_by_presence() -> None:
    fr = {
        "str": np.array([0.6, 0.3, 0.0]),
        "conf": np.array([0.6, 0.6, 0.0]),
        "tq": np.array([0.462, 0.462, np.nan]),
    }
    g = bg.gates(fr)
    assert np.allclose(g["off"], fr["str"])
    # presence 1 -> Q 0.462 -> 0.5; presence 0.5 -> Q 0.231 -> between 0.3 and 0.5; no Q -> 0
    assert g["on"][0] == pytest.approx(0.5)
    assert 0.3 < g["on"][1] < 0.5
    assert g["on"][2] == 0.0


def _steps(lag: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    ft = np.arange(0.0, 10.0, 1 / 67.5)
    events = np.array([2.0, 4.0, 6.0])
    lum = np.zeros((len(ft), 2))
    for e in events:
        on = (ft >= e + lag) & (ft < e + lag + 0.1)
        lum[on, 0] += 100.0  # region 0 answers the events; region 1 never does
    return lum, ft, events


def test_responses_and_lag() -> None:
    lum, ft, events = _steps(0.05)
    r = bg.responses(lum, ft, events)
    assert np.allclose(r[:, 0], 100.0) and np.allclose(r[:, 1], 0.0)
    grid, c = bg.curve(lum[:, 0], ft, events, 1 / 270)
    lag = bg.half_rise_lag(grid, c)
    assert lag == pytest.approx(0.05, abs=1 / 67.5)
    # no response, no lag
    grid, c = bg.curve(lum[:, 1], ft, events, 1 / 270)
    assert bg.half_rise_lag(grid, c) is None
    # an event too near the capture's ends is skipped, not scored
    assert np.isnan(bg.responses(lum, ft, np.array([0.05]))).all()


def test_combined_map_offsets_and_refuses_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = np.array(json.dumps({"exposure_us": 1000}))
    a = np.zeros((4, 8), np.int32)
    a[0:2, 0:2] = [[1, 2], [3, 4]]
    b = np.zeros((4, 8), np.int32)
    b[0:2, 4:6] = [[1, 2], [3, 4]]
    np.savez(tmp_path / "a.npz", labels=a, settings=settings, regions=np.array("{}"))
    np.savez(tmp_path / "b.npz", labels=b, settings=settings, regions=np.array("{}"))
    monkeypatch.setattr(bg, "CAMERA_DIR", tmp_path)
    monkeypatch.setattr(bg, "MAPS", {"nrf52840": "a.npz", "esp32s3": "b.npz"})
    devs = [{"id": "n", "platform": "nrf52840"}, {"id": "e", "platform": "esp32s3"}]
    path, owned = bg.combined_map(devs, tmp_path)
    lab = np.load(path)["labels"]
    assert owned == {"n": range(1, 5), "e": range(5, 9)}
    assert lab[0, 4] == 5 and lab[1, 5] == 8 and lab[0, 0] == 1
    np.savez(tmp_path / "b.npz", labels=a, settings=settings, regions=np.array("{}"))
    with pytest.raises(SystemExit, match="overlap"):
        bg.combined_map(devs, tmp_path)


def test_phase_offset_finds_a_steady_offset() -> None:
    hits = np.arange(0.0, 30.0, 0.5)
    rng = np.random.default_rng(1)
    beats = hits[4:-4] - 0.11 + rng.normal(0, 0.005, len(hits) - 8)
    assert bg.phase_offset(beats, hits) == pytest.approx(-0.11, abs=0.01)
    # judged against the shifted hits, every beat is on one
    assert bg.on_hit(beats - bg.phase_offset(beats, hits), hits).all()
    # too few beats near hits: no estimate
    assert bg.phase_offset(beats[:3], hits) is None


def test_seek_comes_from_the_track_manifest(tmp_path: Path) -> None:
    (tmp_path / "track_manifest.json").write_text(json.dumps({"a": {"seekOffset": 3}, "b": {}}))
    assert bg.seek_of("a", tmp_path) == 3.0
    assert bg.seek_of("b", tmp_path) == 0.0  # listed without a seek: from the start
    assert bg.seek_of("c", tmp_path) == 0.0  # unlisted
    assert bg.seek_of("a", tmp_path / "missing") == 0.0  # no manifest
