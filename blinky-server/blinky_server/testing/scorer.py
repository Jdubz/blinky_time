"""A run's scores, from blinky-corpus's C++ scorer: the one scorer (owner, 2026-12-25: C++ only).

Every metric the box keeps for a run (the drum score, onset F1, the PLP and rhythm metrics, the
diagnostics, the signal gaps, the tempo against the track's, repetition consistency) comes from
``blinky_score`` in its ``run`` mode (corpus ``cpp/tools/blinky_score.cpp``, ``cpp/blinky_scoring/
run_scoring.h``). This module only builds the request from the run's capture and reads the answer:
no scoring here. The deployer builds the binary into the slot (scripts/testbox/deploy.py,
``build_scorer``); ``BLINKY_SCORE`` names another one (CI builds it the same way).

A missing binary, a refused request or labels the scorer won't load raise: a run is never scored
silently as nothing.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[3]
# Where deploy.py builds it (the repo's /build/ is ignored): from the corpus pin's sources.
DEFAULT_BINARY = REPO / "build" / "blinky_score"
SOURCE = REPO / "corpus" / "cpp" / "tools" / "blinky_score.cpp"
BINARY_ENV = "BLINKY_SCORE"
TIMEOUT_S = 120.0  # ~0.3 s for a 35 s run on the box; a whole track a few seconds


def binary() -> Path:
    # resolve(): a bare relative name would be looked up on PATH by subprocess.
    p = Path(os.environ.get(BINARY_ENV) or DEFAULT_BINARY).resolve()
    if not p.is_file():
        raise FileNotFoundError(
            f"no C++ scorer at {p}: the deployer builds it (g++ -std=c++17 -O2 {SOURCE} -o {p})"
        )
    return p


def request(
    data: Any,
    audio_start_ms: float,
    track: dict[str, Any],
    segment_ms: float,
    lag_ms: float | None,
    player: str | None,
) -> dict[str, Any]:
    """The scorer's ``run`` request for one device's capture (a TestData: epoch-ms buffers, every
    one whole: the scorer picks what is from the audio start on). ``segment_ms``: the length the
    run was planned to play from ``track["seek"]`` (the labels' window); ``lag_ms``: the measured
    lag (None: the scorer searches for it, within ``player``'s window)."""
    if not isinstance(player, str):
        # A playback that doesn't name its player is a bug (workflows._score).
        raise ValueError(f"the playback names no audio player ({player!r})")
    frames = list(getattr(data, "signal_frames", None) or [])
    names = list(frames[0].values) if frames else []
    rows = []
    for f in frames:
        if list(f.values) != names:
            raise ValueError(f"signal frames carry different signals: {list(f.values)} vs {names}")
        rows.append([f.timestamp_ms, f.activation, *f.values.values()])
    return {
        "mode": "run",
        "corpus": str(Path(track["audio_file"]).parent),
        "stem": track["name"],
        "seek_s": float(track["seek"]),
        "segment_ms": float(segment_ms),
        "duration_ms": float(data.duration),
        "audio_start_ms": float(audio_start_ms),
        "lag_ms": lag_ms,
        # The player's lag window and prior (lag.h acoustic_search): the search without a
        # measured lag. An unknown player is refused there.
        "lag_search": player,
        "transients": [[t.timestamp_ms, t.strength] for t in data.transients],
        "music_states": [
            [
                s.timestamp_ms,
                bool(s.active),
                s.confidence,
                s.plp_pulse,
                s.plp_period,
                s.reliability,
                s.nn_agreement,
            ]
            for s in data.music_states
        ],
        "signal_names": names,
        "signal_frames": rows,
    }


def score(req: dict[str, Any]) -> dict[str, Any]:
    """Run the scorer on a request; its JSON answer, or a RuntimeError with its message."""
    # allow_nan=False: a NaN from the stream is a bug to see, not a number to score.
    out = subprocess.run(
        [str(binary())],
        input=json.dumps(req, allow_nan=False),
        capture_output=True,
        text=True,
        timeout=TIMEOUT_S,
        check=False,
    )
    if out.returncode != 0:
        raise RuntimeError(f"C++ scorer failed ({out.returncode}): {out.stderr.strip()}")
    result: dict[str, Any] = json.loads(out.stdout)
    return result


def score_run(
    data: Any,
    audio_start_ms: float,
    track: dict[str, Any],
    segment_ms: float,
    lag_ms: float | None,
    player: str | None,
) -> dict[str, Any]:
    """The run's summary: {drums, onsetTracking, plp, rhythm, diagnostics, timing, signals,
    tempo, repetition} (blinky-corpus run_scoring.h has each metric's definition)."""
    return score(request(data, audio_start_ms, track, segment_ms, lag_ms, player))
