"""The server's tuning metric reads drum metrics (test_runner._extract_metric, #294). The drum
scoring itself is tested where it lives, in blinky-corpus (its C++ scorer, cpp/)."""

from __future__ import annotations

from blinky_server.testing.test_runner import _extract_metric


def test_tuning_targets_drum_metrics_and_skips_missing_values() -> None:
    assert _extract_metric({"drums": {"kickR50": 0.8}}, "kickR50") == 0.8
    assert _extract_metric({"drums": None}, "kickR50") is None  # track without drum labels
    assert _extract_metric({"drums": {"kickR50": None}}, "kickR50") is None  # no lag estimate
    assert _extract_metric({"onsetTracking": {"f1": 0.6}}, "onsetF1") == 0.6
    # A silent run's drum score (the scorer gives 0, not null): counted, not skipped.
    assert _extract_metric({"drums": {"drumF": 0.0}}, "drumF") == 0.0
