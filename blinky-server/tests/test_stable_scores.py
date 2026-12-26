"""What the stable proposals read from a staging quality suite (docs/DEV_LOOP.md, "Stable
candidates from scores"): the health record and one score line per run. The tempo and repetition
scores themselves are the C++ scorer's (blinky-corpus cpp/blinky_scoring/run_scoring.h, its tests)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from blinky_server.testing import staging


def report(**extra: Any) -> dict[str, Any]:
    scores = {
        "CHIP": {
            "drums": {"drumF": 0.6, "kickR50": 0.9, "lagSource": "measured"},
            "tempo": {"bpm": 121.0, "err": 0.008},
            "repetition": {"repS": 0.71, "rep": 0.8, "coverage": 0.6, "n": 90, "lagS": 1.875},
        }
    }
    return {
        "sha": "s" * 40,
        "build": "h" * 40,
        "run": "job1",
        "version": "b300-dev-ssssssss",
        "corpus": "c" * 40,
        "devices": ["CHIP"],
        "limits": {"stable_minutes": 5.0},
        "deploy": {"pass": True},
        "validation": {"results": [{"track": "a", "run": 1, "scores": scores}]},
        "health": {"CHIP": {"stability": {"pass": True, "rebooted": False}}},
        "final": {"CHIP": {"no_reboot": {"pass": True}}},
        "strict": {
            "rules": [
                {"rule": "frame_time", "mode": "block", "status": "pass", "worst": 18.0},
                {"rule": "beat_pace", "mode": "warn", "status": "warn", "worst": 0.05},
            ]
        },
        "passed": True,
        **extra,
    }


def test_the_score_line_has_each_scored_platforms_audio_path() -> None:
    """Each scored chip's path by its platform (its score's audioStart): the ESP32-S3 has its
    own calibration, so its scores mustn't be recorded at the nRF52840's (review of #531)."""
    r = report()
    scores = r["validation"]["results"][0]["scores"]
    scores["CHIP"]["audioStart"] = {"pathMs": 55.0, "platform": "nrf52840"}
    scores["S3CHIP"] = {"drums": {}, "audioStart": {"pathMs": 35.0, "platform": "esp32s3"}}
    rec = staging.score_record(r)
    assert rec["audioPathMsByPlatform"] == {"nrf52840": 55.0, "esp32s3": 35.0}


def test_the_score_line_has_the_run_build_tempo_and_health() -> None:
    rec = staging.score_record(report())
    assert rec["run"] == "job1" and rec["build"] == "h" * 40 and "release" not in rec
    row = rec["tracks"][0]
    assert row["drumF"] == 0.6 and row["tempoErr"] == 0.008 and row["tempoBpm"] == 121.0
    assert row["repS"] == 0.71 and row["repN"] == 90 and row["repCoverage"] == 0.6
    assert rec["health"] == {
        "passed": True,
        "rebooted": False,
        "strict": {
            "frame_time": {"status": "pass", "worst": 18.0, "mode": "block"},
            "beat_pace": {"status": "warn", "worst": 0.05, "mode": "warn"},
        },
    }


def test_a_reboot_in_health_or_at_the_end_is_recorded() -> None:
    r = report(health={"CHIP": {"stability": {"rebooted": True}}})
    assert staging.score_record(r)["health"]["rebooted"] is True
    r = report(final={"CHIP": {"no_reboot": {"pass": False}}})
    assert staging.score_record(r)["health"]["rebooted"] is True


@pytest.fixture
def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(staging, "data_dir", lambda: tmp_path)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(staging.strict_rules, "record_run", lambda *a, **k: calls.append(k))
    monkeypatch.setattr(staging.telemetry, "record_staging", lambda r: calls.append({"tel": 1}))
    monkeypatch.setattr(staging, "_calls", calls, raising=False)
    return tmp_path


def lines(d: Path) -> list[dict[str, Any]]:
    return [json.loads(ln) for ln in (d / "staging-scores.jsonl").read_text().splitlines()]


@pytest.mark.asyncio
async def test_a_second_run_of_a_commit_is_a_second_line_a_repeated_step_is_not(
    data: Path,
) -> None:
    fn = getattr(staging.write_report, "__wrapped__", staging.write_report)
    (data / "staging-scores.jsonl").write_text(json.dumps({"sha": "s" * 40, "tracks": []}) + "\n")
    await fn("s" * 40, report(run="job1"))
    assert [x.get("run") for x in lines(data)] == ["job1"]  # the old run-less line replaced
    await fn("s" * 40, report(run="job1"))  # the step again (a restart): rewritten
    await fn("s" * 40, report(run="job2"))  # another run: kept beside it
    assert [x.get("run") for x in lines(data)] == ["job1", "job2"]


@pytest.mark.asyncio
async def test_a_stable_release_run_never_counts_for_readiness_or_the_staging_gauges(
    data: Path,
) -> None:
    fn = getattr(staging.write_report, "__wrapped__", staging.write_report)
    await fn("r" * 40, report(sha="r" * 40, release="b217", build="b217"))
    assert staging._calls == []  # type: ignore[attr-defined]
    assert lines(data)[0]["release"] == "b217"
    await fn("s" * 40, report())
    assert len(staging._calls) == 2  # type: ignore[attr-defined]


def test_a_suite_scored_at_two_audio_paths_says_so() -> None:
    """A suite resumed across a recalibration: its earlier tracks' scores (from before
    ``platform`` was recorded) at one path, its later ones at another. Both are kept, so the
    proposals never compare it with a suite scored at one path (#540 review)."""
    r = report()
    first = {"drums": {}, "audioStart": {"pathMs": 55.0}}  # before the field: no platform
    later = {"drums": {}, "audioStart": {"pathMs": 34.0, "platform": "esp32s3"}}
    r["validation"]["results"] = [
        {"track": "a", "scores": {"S3CHIP": first}},
        {"track": "b", "scores": {"S3CHIP": later}},
    ]
    rec = staging.score_record(r)
    assert rec["audioPathMsByPlatform"] == {"esp32s3": [55.0, 34.0]}
    clean = staging.score_record({**r, "validation": {"results": [r["validation"]["results"][1]]}})
    assert clean["audioPathMsByPlatform"] == {"esp32s3": 34.0}
