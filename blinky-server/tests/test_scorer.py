"""The box's scores come from blinky-corpus's C++ scorer (testing/scorer.py): the request it
builds from a capture, the binary's answer on a real corpus track, and its refusals. The metrics
themselves are tested in blinky-corpus (cpp/tests/: known answers and must-fail mutants)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from blinky_server.testing import scorer
from blinky_server.testing.capture import MusicState, SignalFrame, TestData, TransientEvent
from blinky_server.testing.tracks import discover_tracks

EDM = scorer.REPO / "corpus" / "edm"
A0 = 1.8e12  # the audio start, epoch ms


@pytest.fixture(scope="module")
def binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The scorer built as the deployer builds it (scripts/testbox/deploy.py, build_scorer)."""
    out = tmp_path_factory.mktemp("scorer") / "blinky_score"
    subprocess.run(["g++", "-std=c++17", "-O2", str(scorer.SOURCE), "-o", str(out)], check=True)
    return out


def capture() -> TestData:
    """30 s of a detector firing every 0.5 s from 0.25 s, and music states and signal frames
    from 1 s before the audio start (the scorer keeps those for the tempo and the activation)."""
    tr = [TransientEvent(A0 + 250 + 500 * k, "onset", 0.8) for k in range(60)]
    ms = [
        MusicState(A0 - 1000 + 50 * i, i > 40, 0.6, (i % 10) / 10, 31, None, None)
        for i in range(620)
    ]
    sf = [
        SignalFrame(A0 - 1000 + 20 * i, 0.3, {"flatness": 0.2, "hfc": 3.0 + i % 4})
        for i in range(1550)
    ]
    return TestData(
        duration=30500.0, start_time=A0 - 1500, transients=tr, music_states=ms, signal_frames=sf
    )


def track() -> dict:
    t = next(t for t in discover_tracks(EDM) if t["name"] == "afrobeat-feelgood-groove")
    return {**t, "seek": 4.0}


def test_the_request_carries_every_buffer_whole() -> None:
    req = scorer.request(capture(), A0, track(), 30000.0, 220.0, "alsa")
    assert req["mode"] == "run" and req["stem"] == "afrobeat-feelgood-groove"
    assert req["corpus"] == str(EDM) and req["seek_s"] == 4.0 and req["segment_ms"] == 30000.0
    assert req["duration_ms"] == 30500.0 and req["lag_ms"] == 220.0 and req["lag_search"] == "alsa"
    assert len(req["transients"]) == 60 and req["transients"][0] == [A0 + 250, 0.8]
    assert len(req["music_states"]) == 620 and req["music_states"][0][:5] == [
        A0 - 1000,
        False,
        0.6,
        0.0,
        31,
    ]
    assert req["signal_names"] == ["flatness", "hfc"] and req["signal_frames"][1] == [
        A0 - 980,
        0.3,
        0.2,
        4.0,
    ]


def test_a_run_is_scored_by_the_cpp_scorer(binary: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(scorer.BINARY_ENV, str(binary))
    got = scorer.score_run(capture(), A0, track(), 30000.0, 220.0, "alsa")
    assert list(got) == [
        "drums",
        "onsetTracking",
        "plp",
        "rhythm",
        "diagnostics",
        "timing",
        "signals",
        "tempo",
        "repetition",
    ]
    assert got["drums"]["lagSource"] == "measured" and got["drums"]["lagMs"] == 220.0
    assert "lagCheckWidthMs" in got["drums"]  # the C++ scorer's pin of the music's check
    assert got["onsetTracking"]["count"] == 60
    assert (
        got["signals"]["frames"] == 1550 and got["diagnostics"]["activationStats"]["frames"] == 1550
    )
    assert got["tempo"]["gtBpm"] > 0 and got["tempo"]["frames"] > 20
    assert "repS" in got["repetition"]


def test_refusals_are_loud(binary: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(scorer.BINARY_ENV, str(binary))
    with pytest.raises(RuntimeError, match="unknown audio player 'vlc'"):
        scorer.score_run(capture(), A0, track(), 30000.0, None, "vlc")
    with pytest.raises(ValueError, match="names no audio player"):
        scorer.request(capture(), A0, track(), 30000.0, None, None)
    with pytest.raises(RuntimeError, match="no onset labels for track 'nope'"):
        scorer.score_run(capture(), A0, {**track(), "name": "nope"}, 30000.0, 220.0, "alsa")
    mixed = capture()
    mixed.signal_frames[3] = SignalFrame(A0, 0.3, {"flatness": 0.2})
    with pytest.raises(ValueError, match="different signals"):
        scorer.request(mixed, A0, track(), 30000.0, 220.0, "alsa")
    monkeypatch.setenv(scorer.BINARY_ENV, str(binary.with_name("missing")))
    with pytest.raises(FileNotFoundError, match="no C\\+\\+ scorer"):
        scorer.score_run(capture(), A0, track(), 30000.0, 220.0, "alsa")
