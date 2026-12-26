"""The corpus's tracks as the test jobs play them: each audio file with onset labels, and the
manifest's seek offsets. File listing only: the scorer finds each track's labels itself, by name
(blinky-corpus cpp/blinky_scoring/run_scoring.h)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

AUDIO_EXTENSIONS = {".mp3", ".wav", ".flac"}


def discover_tracks(directory: str | Path) -> list[dict[str, str]]:
    """Every audio file with onset labels (``<stem>.onsets_consensus.json``) next to it, sorted
    by name: ``{name, audio_file, ground_truth}``. A track without labels isn't one the scorer
    can score, so it isn't listed."""
    d = Path(directory)
    if not d.is_dir():
        raise FileNotFoundError(f"Track directory does not exist: {d}")
    files = {f.name for f in d.iterdir() if f.is_file()}
    tracks = []
    for fname in sorted(files):
        if Path(fname).suffix.lower() not in AUDIO_EXTENSIONS:
            continue
        base = Path(fname).stem
        onsets = f"{base}.onsets_consensus.json"
        if onsets not in files:
            continue
        tracks.append({"name": base, "audio_file": str(d / fname), "ground_truth": str(d / onsets)})
    return tracks


def load_track_manifest(directory: str | Path) -> dict[str, Any]:
    """``track_manifest.json`` ({track: {seekOffset, ...}}), or {} without one. A manifest that
    doesn't parse raises: a wrong seek would score every track against the wrong labels."""
    path = Path(directory) / "track_manifest.json"
    if not path.exists():
        return {}
    result: dict[str, Any] = json.loads(path.read_text())
    return result
