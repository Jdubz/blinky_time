"""The staging suite's choice of the track the music and beat-pace checks continue (#370)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from blinky_server.testing import audio_player, staging, strict_rules, workflows
from blinky_server.testing.tracks import discover_tracks, load_track_manifest

EDM = Path(__file__).resolve().parents[2] / "corpus" / "edm"

LIMITS = {**staging.DEFAULTS}  # 15 s music + 60 s pace + 5 s = 80 s


def tracks(*specs: tuple[str, float, float]) -> tuple[list[dict[str, Any]], Any]:
    """[(name, seconds, seek)] -> the tracks and a seconds() lookup."""
    ts = [{"name": n, "seek": seek} for n, _, seek in specs]
    lengths = {n: s for n, s, _ in specs}
    return ts, lambda t: lengths[t["name"]]


def test_the_named_track_is_chosen() -> None:
    ts, secs = tracks(("a", 200.0, 0.0), ("b", 80.0, 0.0))
    assert staging.choose_pace_track(ts, "b", LIMITS, secs) == 1


def test_no_other_track_stands_in() -> None:
    # 90 s long, but played from 20 s: 70 s left, short of 80 s.
    ts, secs = tracks(("seeked", 90.0, 20.0), ("long", 200.0, 0.0))
    assert staging.choose_pace_track(ts, "seeked", LIMITS, secs) is None
    assert staging.choose_pace_track(ts, "absent", LIMITS, secs) is None


def test_without_its_track_music_and_pace_are_unmeasured_and_say_so() -> None:
    music = staging.no_pace_track(["dev-a"], "x")
    assert "x isn't among the tracks" in music["dev-a"]["beatpace"]["detail"]
    # Judged by the strict rules: nothing measured is "no data", never a pass.
    rows = strict_rules.report({}, music)["rules"]
    got = {r["rule"]: r["status"] for r in rows}
    assert got["music_level"] == got["music_onsets"] == got["beat_pace"] == strict_rules.NO_DATA


def test_the_real_corpus_has_the_pace_track() -> None:
    """The staging suite's own choice over edm/, with real lengths and seeks. The check #370
    shipped without: its labels have no durationMs, so every track read as 0 s and every suite
    failed music and beat-pace. CI installs ffmpeg so this runs there, as on the box."""
    ts = list(discover_tracks(str(EDM)))
    assert len(ts) == 18, "corpus/ submodule not checked out"
    manifest = load_track_manifest(str(EDM))
    for t in ts:
        t["seek"] = manifest.get(t["name"], {}).get("seekOffset", 0)
    i = staging.choose_pace_track(ts, staging.PACE_TRACK, LIMITS, workflows.track_seconds)
    assert i is not None and ts[i]["name"] == staging.PACE_TRACK


def test_track_seconds_is_the_audio_length() -> None:
    track = next(t for t in discover_tracks(str(EDM)) if t["name"] == "amapiano-vibez")
    assert 260 < workflows.track_seconds(track) < 266


@pytest.mark.parametrize(
    "result",
    [
        subprocess.CompletedProcess([], 1, "", "No such file"),
        subprocess.CompletedProcess([], 0, "N/A\n", ""),
        subprocess.CompletedProcess([], 0, "0.000000\n", ""),
    ],
)
def test_an_unreadable_length_fails_loudly(
    monkeypatch: pytest.MonkeyPatch, result: subprocess.CompletedProcess[str]
) -> None:
    monkeypatch.setattr(audio_player.subprocess, "run", lambda *a, **k: result)
    with pytest.raises(RuntimeError, match="ffprobe"):
        audio_player.audio_seconds("x.mp3")
