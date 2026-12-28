"""The hardware checks (testing/hardware_checks.py): the stimulus, each phase's rules, the rig
errors that must never read as firmware failures, and the camera worker's protocol. The whole
job, killed mid-phase and resumed, is in test_durable_work.py."""

from __future__ import annotations

import itertools
import json
import math
import sys
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from blinky_server.testing import hardware_checks as hc
from blinky_server.testing import stimulus

from . import hw_synth

# -- the stimulus ------------------------------------------------------------------------------


def test_the_stimulus_is_deterministic_and_written_once(tmp_path: Path) -> None:
    a = stimulus.ensure("response", tmp_path)
    b = stimulus.ensure("response", tmp_path / "again")
    assert a.name == b.name and a.read_bytes() == b.read_bytes()
    mtime = a.stat().st_mtime_ns
    assert stimulus.ensure("response", tmp_path) == a and a.stat().st_mtime_ns == mtime
    with wave.open(str(a)) as w:
        assert w.getframerate() == stimulus.SAMPLE_RATE and w.getnchannels() == 1
        assert abs(w.getnframes() / w.getframerate() - stimulus.RESPONSE_S) < 0.01
    noise = stimulus.ensure("noise", tmp_path)
    with wave.open(str(noise)) as w:
        assert abs(w.getnframes() / w.getframerate() - stimulus.NOISE_S) < 0.01


def test_the_sections_are_isolated_with_silence_between() -> None:
    secs = stimulus.RESPONSE_SECTIONS
    assert [s.kind for s in secs if s.kind != "silence"] == ["kick", "snare", "hat", "groove"]
    for prev, s in itertools.pairwise(secs):
        assert s.start == prev.end
        if s.kind != "silence":
            assert prev.kind == "silence"  # every section starts from silence
    kick, groove = secs[1], secs[7]
    assert len(stimulus.hit_times(kick)) == 16
    assert len(stimulus.hit_times(groove, "snare")) == len(stimulus.hit_times(groove)) // 2
    assert groove.seconds >= 20  # long enough for the tempo and the phase to lock


# -- 3. audio ----------------------------------------------------------------------------------


def _audio(**over: Any) -> list[dict[str, Any]]:
    silence = hw_synth.level(1_000.0, hc.SILENCE_S, over.pop("quiet", 0.002))
    noise = hw_synth.level(10_000.0, stimulus.NOISE_S, over.pop("loud", 0.08), over.pop("alive", 1))
    before = {"audioOverruns": 2, "audioSamplesLost": 100}
    after = {**before, **over}
    return hc.judge_audio("grid", silence, noise, before, after)


def test_the_mic_check_needs_a_clear_rise_and_no_lost_samples() -> None:
    mic, samples = _audio()
    assert mic["result"] == hc.YES and samples["result"] == hc.YES, (mic, samples)
    assert _audio(loud=0.005)[0]["result"] == hc.NO  # 2.5x: not a clear rise
    assert _audio(alive=0)[0]["result"] == hc.NO  # the PDM stopped
    assert _audio(audioSamplesLost=356)[1]["result"] == hc.NO
    assert _audio(audioOverruns=3)[1]["result"] == hc.NO


# -- 4. response -------------------------------------------------------------------------------


def _verdicts(cap: dict[str, Any]) -> dict[str, str]:
    checks, _meta = hc.judge_response("grid", cap)
    assert [c["name"] for c in checks] == [f.name for f in hc.FEATURES]
    return {c["name"]: c["result"] for c in checks}


def test_every_feature_responds_on_a_chip_that_hears_the_stimulus() -> None:
    got = _verdicts(hw_synth.response())
    assert set(got.values()) == {hc.YES}, got
    _checks, meta = hc.judge_response("grid", hw_synth.response(lag_ms=450))
    assert meta["lag_ms"] == 450 and meta["lag_source"] == "detections"


def test_a_deaf_chip_fails_every_feature_that_follows_the_hits() -> None:
    got = _verdicts(hw_synth.response(deaf=True))
    for name in ("onsets", "activation", "level", "energy", "flux", "centroid", "phase", "render"):
        assert got[name] == hc.NO, name


@pytest.mark.parametrize(
    ("flat", "feature"),
    [
        (("cent",), "centroid"),
        (("roll",), "rolloff"),
        (("act",), "render"),
        (("nn",), "activation"),
        (("e",), "energy"),
        (("pp",), "plp pulse"),
        (("hfc",), "hfc"),
    ],
)
def test_each_feature_is_judged_on_its_own(flat: tuple[str, ...], feature: str) -> None:
    got = _verdicts(hw_synth.response(flat=flat))
    assert got[feature] == hc.NO
    assert [n for n, r in got.items() if r == hc.NO] == [feature]


def test_the_render_reference_sits_after_the_burst_and_before_the_next_hit() -> None:
    """At the stimulus's 120 BPM: 400-480 ms after a hit, past this hit's window (120 ms) and
    Fire's burst tail (~400 ms), ending where the next hit's window starts (-20 ms)."""
    assert hc.render_quiet_window(500.0) == (400.0, 480.0)
    for kind in ("kick", "snare"):
        period = hc._sec(kind).period * 1000
        a, b = hc.render_quiet_window(period)
        assert a > hc.ON_WINDOW_MS[1] and b == period + hc.ON_WINDOW_MS[0]
    with pytest.raises(ValueError, match="no quiet window"):
        hc.render_quiet_window(200.0)  # hits too close: it would overlap this hit's window


def _pulse_ctx(held_ms: float, says: float | None) -> dict[str, Any]:
    """Every kick and snare heard on time, its pulse (0.6, decaying 150 ms) risen ``held_ms`` later as
    if it had risen when heard, and the chip saying it held it ``says`` ms (None: old firmware)."""
    t0, lag = 1000.0, 200.0
    hits = sorted(h for k in ("kick", "snare") for h in hc._hits_ms(t0, hc._sec(k)))
    rows, t = [], hits[0]
    while t < hits[-1] + 1000:
        since = [t - lag - h for h in hits if t - lag - h >= held_ms]
        rows.append({"t": t, "p": 0.6 * math.exp(-min(since) / 150) if since else 0.0})
        t += 16
    ons = [h + lag for h in hits]
    held = [] if says is None else [says] * len(ons)
    return {"rows": rows, "onsets": ons, "held": held, "t0": t0, "lag": lag}


def test_the_pulse_is_judged_from_when_the_chip_sent_the_hit() -> None:
    judge = next(f.judge for f in hc.FEATURES if f.name == "pulse")
    on = {
        k: judge(_pulse_ctx(*k))[2]["kick"][0] for k in [(0, None), (32, 32), (32, None), (96, 96)]
    }
    # a held hit's window starts when it was sent: only its decay so far is missing, not empty frames
    assert on[(32, 32)] == pytest.approx(on[(0, None)] * math.exp(-32 / 150), abs=0.03)
    assert on[(32, None)] < on[(32, 32)] - 0.05
    # a delay past the vote's own is only excused HELD_MAX_MS of it
    assert on[(96, 96)] < on[(32, 32)] - 0.05
    # and a pulse that never rises still fails
    flat = _pulse_ctx(32, 32)
    for r in flat["rows"]:
        r["p"] = 0.1
    assert not judge(flat)[0]


def test_the_between_window_ends_the_lags_tolerance_before_the_next_hit() -> None:
    """A lag wrong by its whole tolerance still reads no hit as "between", for every kind of hit; the
    kicks' and snares' window keeps its full length."""
    for kind in ("kick", "snare", "hat"):
        period = hc._sec(kind).period * 1000
        a, b = hc.between_window(period / 2)
        assert a > 0 and b - a >= 100 and b + hc.LAG_TOL_MS <= period
    assert hc.between_window(250.0) == (230.0, 370.0)
    # hats 250 ms apart, each lit for its first 20 ms, read with the lag 40 ms late
    rows = [{"t": float(t), "hfc": 1.0 if t % 250 < 20 else 0.0} for t in range(0, 6000, 5)]
    _on, between = hc._on_off(rows, [250.0 * i for i in range(20)], "hfc", 40.0, 125.0)
    assert between == 0.0


def _with_burst_tail(cap: dict[str, Any], act: float, start_s: float, end_s: float) -> None:
    """Fire's burst as the box streams it: frame activity held at ``act`` from ``start_s`` to
    ``end_s`` after every kick and snare hit of their own sections."""
    rows = cap["devices"]["grid"]["rows"]
    for kind in ("kick", "snare"):
        sec = hc._sec(kind)
        for h in stimulus.hit_times(sec):
            a = cap["start_ms"] + hw_synth.LAG_MS + (h + start_s) * 1000
            b = cap["start_ms"] + hw_synth.LAG_MS + (h + end_s) * 1000
            for r in rows:
                if a <= r["t"] < b:
                    r["act"] = act


def test_a_burst_that_outlasts_half_a_beat_still_passes_the_render_check() -> None:
    """The flaw this window fixes: a hit's burst still moving half a beat later (Fire's beat-locked
    second burst, later since blinky-firmware#225) isn't "no response"."""
    cap = hw_synth.response()
    _with_burst_tail(cap, 0.065, 0.12, 0.38)
    ok, ev, data = hc._render({"rows": cap["devices"]["grid"]["rows"], "t0": cap["start_ms"],
                               "lag": hw_synth.LAG_MS, "onsets": []})  # fmt: skip
    assert ok, ev
    assert data["off"] == pytest.approx(hw_synth.BASE["act"])


def test_a_render_that_doesnt_respond_to_hits_still_fails() -> None:
    """Must fail: activity flat through every hit, or busy everywhere (no hit stands out), or a
    response that comes only in the reference window."""
    flat = hw_synth.response(flat=("act",))
    busy = hw_synth.response()
    for r in busy["devices"]["grid"]["rows"]:
        r["act"] = 0.07
    late = hw_synth.response(flat=("act",))
    _with_burst_tail(late, 0.07, 0.40, 0.48)
    for cap in (flat, busy, late):
        ok, ev, _ = hc._render({"rows": cap["devices"]["grid"]["rows"], "t0": cap["start_ms"],
                                "lag": hw_synth.LAG_MS, "onsets": []})  # fmt: skip
        assert not ok, ev


@pytest.mark.parametrize(
    ("rs", "why"),
    [
        ({"tq": ...}, "a field missing from every line"),
        ({"agr": 1.5}, "a share above 1"),
        ({"rn": 250.0}, "a count above S3's ceiling"),
        ({"fpk": -0.1}, "peakiness below 0"),
        ({"rp": float("inf")}, "repPred not finite"),
        ({"rp": None}, "repPred never measured in the groove"),
        ({"lp": 41.0}, "the lock at 1.3 beats, not a family multiple"),
    ],
)
def test_rhythm_signals_fail_when_missing_out_of_range_or_unmeasured(
    rs: dict[str, Any], why: str
) -> None:
    """RhythmSignals' L6 (blinky-firmware's coupled-rhythm plan): present, in range, measured."""
    got = _verdicts(hw_synth.response(rs=rs))
    assert got["rhythm signals"] == hc.NO, why
    assert [n for n, r in got.items() if r == hc.NO] == ["rhythm signals"], why


def test_rhythm_signals_allow_null_until_measured_and_a_lock_at_two_beats() -> None:
    """Null before the lock (the synthetic chip measures from 5 s into the groove) is fine; so is
    a lock at a family multiple of the beat (two beats here)."""
    assert _verdicts(hw_synth.response())["rhythm signals"] == hc.YES
    assert _verdicts(hw_synth.response(rs={"lp": 62.5}))["rhythm signals"] == hc.YES


def test_the_removed_table_and_choice_fields_are_not_checked() -> None:
    """blinky-firmware removed the pattern-sequence table and the cycle choice (2026-12-08, #402): their fields
    (rps, rpc, psk, ccm, ccf, cc1) no longer join the check, so firmware that still streams them, out of range,
    is judged on the other fields alone, and a row doesn't carry them."""
    old = {"rps": 1.5, "rpc": 3, "psk": 5, "ccm": 17.0, "ccf": 1.2, "cc1": None}
    assert _verdicts(hw_synth.response(rs=old))["rhythm signals"] == hc.YES
    row = hc._row({"m": {"ts": 1000, "rps": None, "ccm": 1.0}}, 0.0)
    assert row is not None and "rps" not in row and "ccm" not in row


KE_OK = {"kcf": 0.9, "kpd": 14.5}


@pytest.mark.parametrize(
    ("rs", "why"),
    [
        ({**KE_OK, "kcf": 1.2}, "a share above 1"),
        ({**KE_OK, "kpd": 300.0}, "a percussiveness past +-254 dB"),
        ({**KE_OK, "kcf": None}, "kcf never measured in the groove"),
        ({"kcf": 0.9}, "one of the kick evidence's fields missing while the other streams"),
    ],
)
def test_kick_evidence_fields_fail_when_streamed_and_wrong(rs: dict[str, Any], why: str) -> None:
    """The kick evidence's fields (blinky-firmware plan 4.25): checked when streamed."""
    assert _verdicts(hw_synth.response(rs=rs))["rhythm signals"] == hc.NO, why


def test_kick_evidence_fields_pass_when_streamed_and_in_range_or_absent() -> None:
    assert _verdicts(hw_synth.response(rs=KE_OK))["rhythm signals"] == hc.YES
    every = {**KE_OK, "kpd": -3.0}
    assert _verdicts(hw_synth.response(rs=every))["rhythm signals"] == hc.YES
    row = hc._row({"m": {"ts": 1000, "kcf": None, "kpd": None}}, 0.0)
    assert row is not None and "kcf" in row and row["kcf"] is None and "kpd" in row


PL_OK = {"plk": 1, "plc": [14, 16], "pln": 12.5, "plm": 2}


@pytest.mark.parametrize(
    ("rs", "why"),
    [
        ({**PL_OK, "plk": 2}, "a lock state other than 0 or 1"),
        ({**PL_OK, "plc": [17, 16]}, "more hits than outcomes"),
        ({**PL_OK, "plc": [3, 17]}, "a history longer than 16"),
        ({**PL_OK, "plc": 14}, "the history not a pair"),
        ({**PL_OK, "pln": -1.0}, "a next hit in the past"),
        ({**PL_OK, "plm": 17}, "more predicted hits than the peaks kept"),
        ({**PL_OK, "pln": None}, "nothing ever predicted in the groove"),
        (
            {"plk": 1, "plc": [1, 1], "pln": 3.0},
            "one of the signal's fields missing while the others stream",
        ),
    ],
)
def test_pattern_lock_fields_fail_when_streamed_and_wrong(rs: dict[str, Any], why: str) -> None:
    """The pattern lock signal's fields (blinky-firmware plan 4.27): checked when streamed."""
    assert _verdicts(hw_synth.response(rs=rs))["rhythm signals"] == hc.NO, why


def test_pattern_lock_fields_pass_when_streamed_and_in_range_or_absent() -> None:
    assert _verdicts(hw_synth.response(rs=PL_OK))["rhythm signals"] == hc.YES
    assert (
        _verdicts(hw_synth.response(rs={**PL_OK, "plk": 0, "plc": [0, 0]}))["rhythm signals"]
        == hc.YES
    )
    row = hc._row({"m": {"ts": 1000, "plk": 0, "plc": [0, 0], "pln": None, "plm": 0}}, 0.0)
    assert row is not None and row["plc"] == [0, 0] and "pln" in row and row["pln"] is None


NEW_OK = {"sy": 0.8, "dph": -3.5, "vp": 0.62, "tt": 15.4, "tok": 1, "agt": 0.75}


@pytest.mark.parametrize(
    ("rs", "why"),
    [
        ({**NEW_OK, "sy": 0.97}, "synchrony above its 0.95 cap"),
        ({**NEW_OK, "dph": -120.0}, "an offset past the 100 ms clamp"),
        ({**NEW_OK, "vp": 1.2}, "a hit score above 1"),
        ({**NEW_OK, "tt": 21.0}, "a tatum past the search's range"),
        ({**NEW_OK, "tok": 2}, "a tatum mark other than 0 or 1"),
        ({**NEW_OK, "agt": -0.1}, "a share below 0"),
        ({**NEW_OK, "sy": None}, "synchrony never measured in the groove"),
        ({**NEW_OK, "vp": None}, "no pick ever scored in the groove"),
        ({**NEW_OK, "agt": None}, "agree_t never measured in the groove"),
        ({"sy": 0.8}, "one of S5's fields missing while the other streams"),
        ({"tt": 15.4, "tok": 1}, "one of the hi-hat grid's fields missing while the others stream"),
    ],
)
def test_part_a_fields_fail_when_streamed_and_wrong(rs: dict[str, Any], why: str) -> None:
    """S5, the onset verifier and the hi-hat grid (blinky-firmware, 2026-12-24): checked when streamed."""
    assert _verdicts(hw_synth.response(rs=rs))["rhythm signals"] == hc.NO, why


def test_part_a_fields_pass_when_streamed_and_in_range_and_the_tatum_may_be_absent() -> None:
    assert _verdicts(hw_synth.response(rs=NEW_OK))["rhythm signals"] == hc.YES
    # the tatum absent on the whole groove (no regular hat grid at the mic): absent, not wrong
    absent = {**NEW_OK, "tt": None, "tok": None}
    assert _verdicts(hw_synth.response(rs=absent))["rhythm signals"] == hc.YES
    row = hc._row({"m": {"ts": 1000, "tt": None, "tok": None, "agt": 0.5}}, 0.0)
    assert row is not None and "tt" in row and row["tt"] is None and row["agt"] == 0.5


PUMP_OK = {**NEW_OK, "dk": 2.5, "pmp": 0}


@pytest.mark.parametrize(
    ("rs", "why"),
    [
        ({**PUMP_OK, "dk": -0.5}, "a negative dip"),
        ({**PUMP_OK, "pmp": 2}, "a pumping mark other than 0 or 1"),
        ({**PUMP_OK, "dk": None}, "no kick event ever scored in the groove"),
        ({**PUMP_OK, "pmp": None}, "the rule never measured in the groove"),
        (
            {**NEW_OK, "dk": 2.5},
            "one of the pumping score's fields missing while the other streams",
        ),
    ],
)
def test_pumping_fields_fail_when_streamed_and_wrong(rs: dict[str, Any], why: str) -> None:
    """The pumping score (blinky-firmware, 2026-12-25): checked when streamed."""
    assert _verdicts(hw_synth.response(rs=rs))["rhythm signals"] == hc.NO, why


def test_pumping_fields_pass_when_streamed_and_in_range() -> None:
    assert _verdicts(hw_synth.response(rs=PUMP_OK))["rhythm signals"] == hc.YES
    assert (
        _verdicts(hw_synth.response(rs={**PUMP_OK, "dk": 0.0, "pmp": 1}))["rhythm signals"]
        == hc.YES
    )


def test_a_null_field_is_kept_on_its_row_and_an_absent_one_is_not() -> None:
    data = {"m": {"ts": 1000, "lp": None, "rp": 0.5}, "a": {"l": 0.1}}
    row = hc._row(data, 0.0)
    assert "lp" in row and row["lp"] is None and row["rp"] == 0.5 and "tq" not in row
    assert "conf" not in row  # other fields still drop their nulls


def test_tempo_allows_half_and_double_but_not_another_tempo() -> None:
    assert _verdicts(hw_synth.response(bpm=60.0))["tempo"] == hc.YES
    got = _verdicts(hw_synth.response(bpm=100.0))
    assert got["tempo"] == hc.NO and got["period"] == hc.NO


def test_detections_in_silence_alone_never_pass_the_onsets_rule() -> None:
    """The box's chip detects ~3.5/s in the room's silence: detections everywhere (as many
    between hits as at them) is no response."""
    cap = hw_synth.response(deaf=True)
    t0 = cap["start_ms"]
    cap["devices"]["grid"]["onsets"] = [t0 + i * 120.0 for i in range(500)]
    assert _verdicts(cap)["onsets"] == hc.NO


# -- 1. upload ---------------------------------------------------------------------------------


def test_a_deploy_failure_before_the_flash_is_a_rig_error() -> None:
    before = {"grid": "b220"}
    ok = {"status": "ok", "version": "b221-dev-x"}
    assert hc.judge_deploy(ok, before)[0] == hc.YES
    for step in ("targets", "release", "store"):
        dep = {"status": "error", "failed_step": step, "message": "build service down"}
        assert hc.judge_deploy(dep, before)[0] == "rig", step
    # The write never took: still the old version. The shape is run_deploy's own failed step
    # (the flash result under "detail"), not a hand-made one.
    from blinky_server.firmware import deploy_pipeline

    def flash_failed(version: str | None) -> dict[str, Any]:
        result = {
            "status": "error",
            "message": "0/1 devices flashed",
            "per_device": {"grid": {"flash": "error", "version": version}},
        }

        class Job:
            progress, progress_message = 0, ""

        async def flash(*a: Any) -> dict[str, Any]:
            return result

        async def targets(fleet: Any, ids: list[str]) -> list[str]:
            return ids

        async def release(build_id: str, d: Any, ota: str | None = None) -> dict[str, Any]:
            return {"tag": "dev", "hex": "x.hex", "version": "b221-dev-x", "sha": "a"}

        async def store(fn: Any, rel: dict[str, Any], *targets: Any) -> str:
            return "x.hex"

        async def flash_t() -> float:
            return 0.0

        import asyncio

        mp = pytest.MonkeyPatch()
        mp.setattr(deploy_pipeline, "_staging_targets", targets)
        mp.setattr(deploy_pipeline, "_dev_build", release)
        mp.setattr(deploy_pipeline, "_store_only", store)
        mp.setattr(deploy_pipeline, "_flash_time", flash_t)
        try:
            dep = asyncio.run(
                deploy_pipeline.run_deploy(
                    None, Job(), release_tag=None, device_ids=["grid"], download_dir=Path("."),
                    store_firmware=lambda p, v: p, flash=flash, dev_build="b1",
                )
            )  # fmt: skip
        finally:
            mp.undo()
        assert dep["failed_step"] == "flash" and "detail" in dep["steps"]["flash"]
        return dep

    assert hc.judge_deploy(flash_failed("b220"), before)[0] == "rig"
    # It took and doesn't come back, or comes back wrong: the firmware's.
    assert hc.judge_deploy(flash_failed(None), before)[0] == hc.NO
    assert hc.judge_deploy(flash_failed("b221-dev-x"), before)[0] == hc.NO
    bad = {"status": "error", "failed_step": "verify", "message": "version=b220"}
    assert hc.judge_deploy(bad, before)[0] == hc.NO
    assert hc.judge_deploy({**bad, "failed_step": "settings"}, before)[0] == hc.NO


def test_each_source_deploys_its_own_package(monkeypatch: pytest.MonkeyPatch) -> None:
    """A build-service build by id, a GitHub dev build (the build service's fallback) and
    staging's artifact by sha: each through run_deploy with its own package, nothing else."""
    import asyncio

    from blinky_server.firmware import deploy_pipeline

    calls: list[dict[str, Any]] = []

    async def run_deploy(*_a: Any, **kw: Any) -> dict[str, Any]:
        calls.append(kw)
        return {"status": "ok", "sha": "a" * 40}

    monkeypatch.setattr(deploy_pipeline, "run_deploy", run_deploy)
    monkeypatch.setattr(hc, "_fleet", lambda: None)
    sha = "a" * 40
    for source in (
        {"kind": "dev_build", "build_id": "b1", "sha": sha},
        {"kind": "gh_dev_build", "sha": sha},
        {"kind": "staging", "sha": sha},
    ):
        assert asyncio.run(hc._deploy(source, ["grid"]))["status"] == "ok"
    picked = [
        {k: kw.get(k) for k in ("dev_build", "gh_dev_sha", "staging_sha") if kw.get(k)}
        for kw in calls
    ]
    assert picked == [{"dev_build": "b1"}, {"gh_dev_sha": sha}, {"staging_sha": sha}]
    assert calls[1]["download_dir"].name == "dev-download"


def test_json_info_sanity() -> None:
    board = hc.BOARDS["testbox_grid"]
    info = {
        "version": "b221",
        "platform": "nrf52840",
        "sn": "0123456789ABCDEF",
        "millis": 90_000,
        "audioOverruns": 0,
        "audioSamplesLost": 0,
        "fps": 112.0,
        "maxFrameMs": 15,
        "mallocIsr": 0,
        "device": {"leds": 64},
    }
    assert hc.sane(info, "0123456789ABCDEF", board) == []
    assert hc.sane({**info, "fps": 12.0}, "0123456789ABCDEF", board) == ["fps 12.0 < 30"]
    assert hc.sane({**info, "mallocIsr": 2}, "0123456789ABCDEF", board) == ["mallocIsr 2"]
    assert "no audioSamplesLost" in hc.sane({**info, "audioSamplesLost": None}, "x", board)
    assert hc.sane({**info, "device": {"leds": 89}}, "x", board) == ["89 LEDs, not 64"]
    assert hc.sane(info, "0000000000000001", board)[0].startswith("sn 0123")


# -- 2. lights ---------------------------------------------------------------------------------


class Chip:
    """A box chip answering the lights check's commands."""

    def __init__(self, brightness_reply: int | None = None) -> None:
        self.id = "grid"
        self.sent: list[str] = []
        self.brightness_reply = brightness_reply
        self.protocol = SimpleNamespace(send_command=self.send)

    async def send(self, cmd: str, timeout: float | None = None) -> str:
        self.sent.append(cmd)
        if cmd.startswith("leds "):
            b = cmd.split()[1]
            n = int(b) if b.isdigit() else 0
            if self.brightness_reply is not None:
                n = self.brightness_reply
            return json.dumps({"brightness": n, "config": 0, "override": b != "config"})
        if cmd.startswith("testpattern"):
            return f"OK {cmd}"
        return "{}"


class Cam:
    """camera_lights.py: every LED lights its own region, unless the brightness is 0 (dark),
    or ``misfit`` (light everywhere but in the regions)."""

    def __init__(self, chip: Chip, misfit: bool = False, bleed: bool = False) -> None:
        self.chip, self.misfit, self.bleed = chip, misfit, bleed
        self.lit: dict[str, list[int]] = {}

    def dark(self) -> bool:
        levels = [c.split()[1] for c in self.chip.sent if c.startswith("leds ")]
        return levels[-1] == "0"

    async def ask(self, req: dict[str, Any]) -> dict[str, Any]:
        if req["op"] == "dark":
            return {"frame_mean": 27.8}
        if req["op"] == "lit":
            rise = 0.0 if self.dark() else 0.5
            if self.misfit:
                return {"lit": [], "frame_rise": rise}
            if "key" not in req:
                return {"lit": [] if self.dark() else list(range(64)), "frame_rise": rise}
            x, y = (int(v) for v in req["key"].split(","))
            self.lit[req["key"]] = [] if self.dark() else [y * 8 + x]
            return {"lit": self.lit[req["key"]], "frame_rise": rise}
        dead = [k for k, v in self.lit.items() if not v]
        if self.bleed and not dead:  # pixel 0,0 also lit its neighbour's region
            amb = [{"pixel": "0,0", "regions": [0, 1]}]
            return {
                "ok": False,
                "dead": [],
                "unseen": [],
                "ambiguous": amb,
                "shared": {"1": ["0,0", "1,0"]},
            }
        return {"ok": not dead, "dead": dead, "unseen": [], "ambiguous": [], "shared": {}}

    async def close(self) -> None:
        pass


@pytest.fixture
def lights(monkeypatch: pytest.MonkeyPatch) -> Any:
    async def info(d: Any) -> dict[str, Any]:
        return {"device": {"width": 8, "height": 8}}

    monkeypatch.setattr(hc, "_info", info)

    def run(
        chip: Chip, brightness: int = 40, misfit: bool = False, bleed: bool = False
    ) -> list[dict[str, Any]]:
        import asyncio

        async def open_(regions: str) -> tuple[Cam, dict[str, Any]]:
            return Cam(chip, misfit, bleed), {"ready": True, "regions": 64}

        monkeypatch.setattr(hc.Camera, "open", open_)
        return asyncio.run(hc._lights_one(chip, "map.npz", brightness))

    return run


def test_the_lights_check_passes_when_every_led_lights(lights: Any) -> None:
    chip = Chip()
    got = lights(chip)
    assert [(c["name"], c["result"]) for c in got] == [("leds", hc.YES), ("walk", hc.YES)]
    assert sum(1 for c in chip.sent if c.startswith("testpattern pixel")) == 64


def test_the_lights_check_fails_with_the_leds_at_zero(lights: Any) -> None:
    got = lights(Chip(), brightness=0)
    walk = got[-1]
    assert walk["name"] == "walk" and walk["result"] == hc.NO
    assert "64 dead" in walk["evidence"]


def test_camera_bleed_alone_doesnt_fail_the_walk(lights: Any) -> None:
    walk = lights(Chip(), bleed=True)[-1]
    assert walk["result"] == hc.YES
    assert "camera bleed, not counted: 1 ambiguous, 1 shared regions" in walk["evidence"]


def test_the_walk_reads_json_info_before_and_after_it_for_the_strict_rules(
    lights: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lights phase's reads are loop windows, so a late frame slot is placed before, in or
    after the walk (the nRF52840's rare late slot, 2026-12-03/04, came between the upload's
    last read and the audio's first)."""
    late = iter([0, 1])

    async def info(d: Any) -> dict[str, Any]:
        return {"device": {"width": 8, "height": 8}, "millis": 90_000, "framesLate": next(late)}

    monkeypatch.setattr(hc, "_info", info)
    chip, ws = Chip(), []
    import asyncio

    async def open_(regions: str) -> tuple[Cam, dict[str, Any]]:
        return Cam(chip), {"ready": True, "regions": 64}

    monkeypatch.setattr(hc.Camera, "open", open_)
    asyncio.run(hc._lights_one(chip, "map.npz", 40, ws))
    assert [(w["where"], w["frames_late"]) for w in ws] == [
        ("lights", 0),
        ("lights, after the walk", 1),
    ]


def test_the_lights_phase_reads_again_after_the_pattern_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The generator's resume after the walk (its first frame catches up the pause) gets its own
    read: before, walk, after the walk, after `testpattern off`, in that order."""
    late = iter([0, 0, 1])

    async def info(d: Any) -> dict[str, Any]:
        return {"device": {"width": 8, "height": 8}, "millis": 90_000, "framesLate": next(late)}

    chip = Chip()

    async def open_(regions: str) -> tuple[Cam, dict[str, Any]]:
        return Cam(chip), {"ready": True, "regions": 64}

    async def chips(ids: list[str]) -> list[Any]:
        return [chip]

    monkeypatch.setattr(hc, "_info", info)
    monkeypatch.setattr(hc.Camera, "open", open_)
    monkeypatch.setattr(hc, "_chips", chips)
    monkeypatch.setattr(hc, "PATTERN_OFF_SETTLE_S", 0.0)
    import asyncio

    got = asyncio.run(hc._lights(["grid"], {"grid": None}, "map.npz", 40))
    assert [(w["where"], w["frames_late"]) for w in got["loop"]["grid"]] == [
        ("lights", 0),
        ("lights, after the walk", 0),
        ("lights, after testpattern off", 1),
    ]
    assert chip.sent[-1] == "testpattern off"


def test_a_brightness_override_that_doesnt_apply_fails_the_leds_check(lights: Any) -> None:
    got = lights(Chip(brightness_reply=0))
    assert [(c["name"], c["result"]) for c in got] == [("leds", hc.NO)]


def test_a_region_map_that_doesnt_fit_is_a_rig_error(lights: Any) -> None:
    with pytest.raises(hc.RigError, match="doesn't fit"):
        lights(Chip(), misfit=True)


# -- the camera worker -------------------------------------------------------------------------


async def test_the_camera_worker_speaks_json_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "camera_lights.py"
    script.write_text(
        "import json, sys\n"
        "print(json.dumps({'ready': True, 'regions': 64}), flush=True)\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if req['op'] == 'quit': break\n"
        "    out = {'error': 'boom'} if req['op'] == 'bad' else {'echo': req['op']}\n"
        "    print(json.dumps(out), flush=True)\n"
    )
    monkeypatch.setattr(hc, "_camera_script", lambda: script)
    monkeypatch.setattr(hc, "CAMERA_PYTHON", sys.executable)
    cam, ready = await hc.Camera.open("map.npz")
    assert ready["regions"] == 64
    assert await cam.ask({"op": "dark"}) == {"echo": "dark"}
    with pytest.raises(hc.RigError, match="boom"):
        await cam.ask({"op": "bad"})
    await cam.close()
    assert cam.proc.returncode == 0


async def test_a_camera_that_cant_open_is_a_rig_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "camera_lights.py"
    script.write_text(
        "import json, sys\n"
        "print(json.dumps({'rig_error': 'camera: no region map at /x.npz'}), flush=True)\n"
        "sys.exit(3)\n"
    )
    monkeypatch.setattr(hc, "_camera_script", lambda: script)
    monkeypatch.setattr(hc, "CAMERA_PYTHON", sys.executable)
    with pytest.raises(hc.RigError, match="no region map"):
        await hc.Camera.open("/x.npz")
    monkeypatch.setattr(hc, "_camera_script", lambda: tmp_path / "missing.py")
    with pytest.raises(hc.RigError, match="missing"):
        await hc.Camera.open("/x.npz")


# -- 5. interfaces -----------------------------------------------------------------------------


def test_settings_replies_parse() -> None:
    assert hc._settings_value("hueshift = 0.250  [effect]", "hueshift") == 0.25
    assert hc._settings_value("Unknown command", "hueshift") is None


async def test_no_adapter_makes_the_ble_scan_not_applicable() -> None:
    got = await hc._ble_scan(SimpleNamespace(id="grid", ble_address="FB:3F"), None)
    assert got["result"] == hc.NA and "no Bluetooth adapter" in got["evidence"]


async def test_the_ble_scan_never_names_the_chips_address(monkeypatch: pytest.MonkeyPatch) -> None:
    # Its evidence goes in public PR comments: the address is private.
    class Proc:
        async def communicate(self) -> tuple[bytes, bytes]:
            return b"[NEW] Device FB:3F:00:11:22:33 blinky\n", b""

    async def scan(*_a: Any, **_k: Any) -> Proc:
        return Proc()

    monkeypatch.setattr(hc.asyncio, "create_subprocess_exec", scan)
    got = await hc._ble_scan(SimpleNamespace(id="g", ble_address="fb:3f:00:11:22:33"), "hci0")
    assert got["result"] == hc.YES and "FB:3F" not in got["evidence"].upper()


# -- the baseline and the per-chip flash checks ------------------------------------------------


async def test_a_chip_that_doesnt_answer_is_left_out_of_the_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Not raised: the upload phase judges it, so a chip that stops answering right after its
    # flash is a failed check there, not a rig error that ends the whole run.
    async def info(d: Any) -> dict[str, Any]:
        if d.id == "s3":
            raise RuntimeError("json info unreachable after retry")
        return {"millis": 4242}

    monkeypatch.setattr(hc, "_info", info)
    got = await hc._uptimes([SimpleNamespace(id="grid"), SimpleNamespace(id="s3")])
    assert got == {"grid": 4242}


def test_a_failed_flash_fails_its_own_chip_and_the_run() -> None:
    """One deploy flashes every chip (the nRF52840 and the ESP32-S3); the one whose flash
    failed (back with no version: not "still on the old one", which is a rig error) is a
    failed check with its reason, the other passes, and the deploy's NO ends the run."""
    s3 = "AA:BB:CC:DD:EE:FF"
    dep = {
        "status": "error",
        "failed_step": "flash",
        "message": "1/2 devices flashed",
        "steps": {
            "flash": {
                "detail": {
                    "per_device": {
                        "grid": {"flash": "ok", "version": "b241-dev-abcd1234"},
                        s3[:12]: {
                            "flash": "error",
                            "version": None,
                            "message": "esptool: timeout",
                        },
                    }
                }
            }
        },
    }
    result, ev = hc.judge_deploy(dep, {"grid": "b240", s3: "b239"})
    assert result == hc.NO
    got = {c["device"]: c for c in hc.flash_checks(["grid", s3], dep, result, ev, "rule")}
    assert got["grid"]["result"] == hc.YES and "another chip" in got["grid"]["evidence"]
    assert got[s3]["result"] == hc.NO and "esptool: timeout" in got[s3]["evidence"]
    # Failed after the flash (the post-deploy verify): every chip's flash said ok, so none is
    # told apart from the flash results; every chip fails with the verify's message.
    late = {
        "status": "error",
        "failed_step": "verify",
        "message": f"{s3[:12]}: version b240, want b241-dev-abcd1234",
        "steps": {
            "flash": {
                "status": "ok",
                "per_device": {"grid": {"flash": "ok"}, s3[:12]: {"flash": "ok"}},
            }
        },
    }
    result, ev = hc.judge_deploy(late, {"grid": "b240", s3: "b239"})
    got = hc.flash_checks(["grid", s3], late, result, ev, "rule")
    assert [c["result"] for c in got] == [hc.NO, hc.NO] and "want b241" in got[1]["evidence"]
    ok = {"status": "ok", "version": "b241-dev-abcd1234"}
    assert [c["result"] for c in hc.flash_checks(["grid", s3], ok, hc.YES, "fine", "r")] == [
        hc.YES,
        hc.YES,
    ]


# -- the verdict -------------------------------------------------------------------------------


def test_the_run_stops_at_the_first_failing_phase_and_a_rig_error_is_no_verdict() -> None:
    report: dict[str, Any] = {
        "plan": list(hc.PHASES),
        "phases": [],
        "checks": [],
        "rig_error": None,
    }
    ok = {"checks": [hc.check("upload", "version", "g", hc.YES, "r", "e")], "seconds": 1.0}
    assert hc._record_phase(report, "upload", ok) is True
    no = {"checks": [hc.check("lights", "walk", "g", hc.NO, "r", "64 dead")], "seconds": 2.0}
    assert hc._record_phase(report, "lights", no) is False
    assert hc.verdict(report) is False and report["rig_error"] is None
    rig: dict[str, Any] = {"plan": ["lights"], "phases": [], "checks": [], "rig_error": None}
    assert hc._record_phase(rig, "lights", {"checks": [], "rig_error": "camera: busy"}) is False
    assert rig["rig_error"] == "lights: camera: busy" and hc.verdict(rig) is False
    na = {"checks": [hc.check("interfaces", "ble scan", "g", hc.NA, "r", "e")]}
    full: dict[str, Any] = {"plan": ["interfaces"], "phases": [], "checks": [], "rig_error": None}
    assert hc._record_phase(full, "interfaces", na) is True and hc.verdict(full) is True


def test_every_board_names_a_known_platform() -> None:
    for name, board in hc.BOARDS.items():
        assert board.platform in ("nrf52840", "esp32s3"), name
        if board.regions:
            assert board.regions.endswith(".npz")


# -- a chip that stops answering is the firmware's, never a rig error --------------------------


async def test_a_chip_that_stops_answering_mid_phase_is_a_no_not_a_rig_error() -> None:
    async def times_out() -> dict[str, Any]:
        raise TimeoutError("json info: no reply in 20 s")

    got = await hc._guard("audio", ["grid", "other"], times_out())
    assert got["rig_error"] is None
    # Raised outside any one chip's commands: no chip to name, so a no for every chip, saying so.
    assert [(c["name"], c["device"], c["result"]) for c in got["checks"]] == [
        ("chip answers", "grid", hc.NO),
        ("chip answers", "other", hc.NO),
    ]
    assert "TimeoutError: json info: no reply" in got["checks"][0]["evidence"]
    assert "not attributed" in got["checks"][0]["evidence"]

    async def camera_gone() -> dict[str, Any]:
        raise hc.RigError("camera: the worker went away")

    got = await hc._guard("lights", ["grid"], camera_gone())
    assert got["rig_error"] == "camera: the worker went away" and got["checks"] == []


async def test_a_chip_that_disconnected_is_never_dropped_silently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def connected(ids: list[str]) -> list[Any]:
        return [SimpleNamespace(id="grid")]  # "other" crashed and is gone

    monkeypatch.setattr(hc, "_connected", connected)
    assert [d.id for d in await hc._chips(["grid"])] == ["grid"]
    with pytest.raises(hc.ChipGone, match="other"):
        await hc._chips(["grid", "other"])

    async def body() -> dict[str, Any]:
        await hc._chips(["grid", "other"])
        return {"checks": []}

    got = await hc._guard("response", ["grid", "other"], body())
    assert got["rig_error"] is None
    assert {c["device"]: c["result"] for c in got["checks"]} == {"grid": hc.NA, "other": hc.NO}
    assert "not connected: other" in got["checks"][1]["evidence"]


# -- "chip answers" names the chip that stopped, not every chip of the run ---------------------
# (2026-12-04/05: the S3's lost replies were recorded against the nRF52840 too, with its words)


async def test_each_names_the_chip_whose_command_raised() -> None:
    async def fn(d: Any) -> str:
        if d.id == "s3":
            raise TimeoutError("Device command timed out after 2.00s: 'stream fast'")
        return "ok"

    async def body() -> dict[str, Any]:
        await hc._each([SimpleNamespace(id="grid"), SimpleNamespace(id="s3")], fn)
        return {"checks": []}

    got = await hc._guard("audio", ["grid", "s3"], body())
    checks = {c["device"]: c for c in got["checks"]}
    assert checks["s3"]["result"] == hc.NO and "'stream fast'" in checks["s3"]["evidence"]
    assert checks["grid"]["result"] == hc.NA
    assert checks["grid"]["evidence"] == "not judged: the phase stopped at s3"


async def test_each_names_every_chip_that_raised_each_with_its_own_evidence() -> None:
    async def fn(d: Any) -> str:
        raise TimeoutError(f"no reply from {d.id}")

    async def body() -> dict[str, Any]:
        await hc._each([SimpleNamespace(id="grid"), SimpleNamespace(id="s3")], fn)
        return {"checks": []}

    got = await hc._guard("audio", ["grid", "s3"], body())
    assert {c["device"]: (c["result"], c["evidence"]) for c in got["checks"]} == {
        "grid": (hc.NO, "TimeoutError: no reply from grid"),
        "s3": (hc.NO, "TimeoutError: no reply from s3"),
    }


async def test_a_one_chip_at_a_time_phase_names_the_chip_it_was_on() -> None:
    async def body() -> dict[str, Any]:
        for d in [SimpleNamespace(id="grid"), SimpleNamespace(id="s3")]:
            with hc._chip(d):
                if d.id == "s3":
                    raise TimeoutError(
                        "'testpattern pixel 7 0 80 80 80' (partial response: 0 chars)"
                    )
        return {"checks": []}

    got = await hc._guard("lights", ["grid", "s3"], body())
    assert {c["device"]: c["result"] for c in got["checks"]} == {"grid": hc.NA, "s3": hc.NO}
    # An _each around it doesn't rename the chip.
    e = TimeoutError("x")
    hc._blame(e, {"s3": "inner"})
    hc._blame(e, {"grid": "outer", "s3": "outer"})
    assert getattr(e, hc.CHIPS_ATTR) == {"s3": "inner"}


async def test_an_enrolled_chip_is_checked_as_its_registry_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A renamed entry: the grid's chip still reports its old id until a reboot applies the new
    config (maybe this job's flash), so its board is the entry the box keeps it on."""
    (tmp_path / "box_chips.json").write_text(json.dumps({"0123456789ABCDEF": "testbox_grid"}))
    monkeypatch.setattr(hc.box_config, "CONFIG_DIR", tmp_path)

    async def connected(ids: list[str]) -> list[Any]:
        return [
            SimpleNamespace(id="0123456789ABCDEF", hardware_sn=None, device_type="testbox_grid_v1"),
            SimpleNamespace(id="other", hardware_sn="OTHER", device_type="bench_chip"),
        ]

    monkeypatch.setattr(hc, "_connected", connected)
    got = await hc.boards.__wrapped__(["0123456789ABCDEF", "other"])  # type: ignore[attr-defined]
    assert got == {"0123456789ABCDEF": "testbox_grid", "other": "bench_chip"}
    assert got["0123456789ABCDEF"] in hc.BOARDS


# -- the serial link counters (blinky-firmware#317) --------------------------------------------


def _serial_info(ms: int, flaps: int, disc: int, dropped: int, lines: int) -> dict[str, Any]:
    return {
        "millis": ms,
        # a healthy loop otherwise: the blocking window rules pass
        "fps": 60.0,
        "maxFrameMs": 12,
        "audioOverruns": 0,
        "streamDropped": 0,
        "framesLate": 0,
        "serialFlaps": flaps,
        "serialDisconnects": disc,
        "serialDropped": dropped,
        "serialDroppedLines": lines,
    }


def _serial_rule(windows: list[dict[str, Any]]) -> dict[str, Any]:
    return next(r for r in hc.strict_rules.evaluate(windows) if r["rule"] == "serial_dropped")


def test_serial_dropped_counts_only_drops_while_the_host_read() -> None:
    """The boot log dropped while the port was closed for the flash is in the first read's count,
    never in the growth: a run that drops nothing after its first read passes, the flaps it
    absorbed reported alongside."""
    w = hc.strict_rules.window
    ok = [
        w(_serial_info(20_000, 1, 1, 1520, 12), 100.0, "upload"),
        w(_serial_info(80_000, 2, 1, 1520, 12), 160.0, "audio"),
        w(_serial_info(140_000, 4, 1, 1520, 12), 220.0, "interfaces"),
    ]
    r = _serial_rule(ok)
    assert (r["status"], r["worst"], r["mode"]) == ("pass", 0.0, "block")
    assert (r["lines"], r["flaps"], r["disconnects"]) == (0, 3, 0)
    assert r["where"] == "upload to interfaces"
    # Dropped while the host read: blocking since 2026-12-07 (owner, #587), a failing check
    # and a red verdict.
    bad = [*ok, w(_serial_info(150_000, 4, 2, 1600, 13), 230.0, "interfaces")]
    r = _serial_rule(bad)
    assert (r["status"], r["worst"], r["lines"], r["disconnects"]) == ("fail", 80.0, 1, 1)
    strict_ = hc.strict_rules.report({"grid": bad})
    assert [c["name"] for c in hc.strict_checks(strict_)] == ["serial_dropped"]
    report = {"plan": ["upload"], "phases": [], "checks": [], "rig_error": None}
    assert hc._record_phase(report, "upload", {"checks": []}) is True
    assert hc.verdict({**report, "strict": strict_}) is False
    # A reboot between two reads restarts the counters: that pair isn't growth.
    rebooted = [*ok, w(_serial_info(3_000, 0, 0, 900, 7), 230.0, "interfaces")]
    assert _serial_rule(rebooted)["worst"] == 0.0


def test_firmware_without_the_serial_counters_is_unmeasured() -> None:
    """Blocking since 2026-12-07: a chip that doesn't report serialDropped (firmware before
    blinky-firmware#317, or one that stopped reporting it) fails as unmeasured, like every
    blocking window rule (No Silent Fallbacks); the record still shows n/a."""
    old = [
        hc.strict_rules.window({"millis": 20_000}, 100.0, "upload"),
        hc.strict_rules.window({"millis": 80_000}, 160.0, "audio"),
    ]
    r = _serial_rule(old)
    assert r["status"] == "no data" and r["worst"] is None
    strict_ = hc.strict_rules.report({"grid": old})
    assert "serial_dropped" in [x["rule"] for x in hc.strict_rules.unmeasured(strict_)]
    assert hc.serial_counters(old[1]) is None
    rec = hc.serial_record(["grid"], {"grid": old}, {"grid": None})
    assert rec == {"grid": {"audio_start": None, "end": None}}


# -- the loop task's stack margin (strict rule loop_stack_free, warn) ------------------------------


def _stack_rule(windows: list[dict[str, Any]]) -> dict[str, Any]:
    return next(r for r in hc.strict_rules.evaluate(windows) if r["rule"] == "loop_stack_free")


def _stack_run(*free: int | None) -> list[dict[str, Any]]:
    """The phases' reads of one chip, a healthy loop otherwise, each with its loopStackFree
    (None: firmware without the field)."""
    where = ("upload", "audio", "after the response stream", "interfaces")
    out = []
    for i, f in enumerate(free):
        info = _serial_info(20_000 + 60_000 * i, 0, 0, 1520, 12)
        if f is not None:
            info["loopStackFree"] = f
        out.append(hc.strict_rules.window(info, 100.0 + 60 * i, where[i]))
    return out


def test_loop_stack_free_warns_below_the_floor_and_never_fails_the_run() -> None:
    """The least loopStackFree over the phases' reads, per chip: the nRF52840's 1756 B and the
    ESP32-S3's 5220 B (blinky-firmware#362's head on the box) pass; below 1024 B warns, in the
    report, never as a failing check or a red verdict while the rule is warn."""
    report = {"plan": ["upload"], "phases": [], "checks": [], "rig_error": None}
    assert hc._record_phase(report, "upload", {"checks": []}) is True
    ok = hc.strict_rules.report(
        {"grid": _stack_run(1812, 1756, 1780, 1756), "s3": _stack_run(5292, 5220, 5220, 5252)}
    )
    r = next(x for x in ok["rules"] if x["rule"] == "loop_stack_free")
    assert (r["status"], r["worst"], r["device"], r["where"]) == ("pass", 1756.0, "grid", "audio")
    assert hc.strict_checks(ok) == [] and hc.verdict({**report, "strict": ok}) is True
    # The minimum across the reads: one low read anywhere in the run is the value.
    low = _stack_run(1812, 1756, 900, 1100)
    r = _stack_rule(low)
    assert (r["status"], r["worst"], r["mode"]) == ("warn", 900.0, "warn")
    assert r["where"] == "after the response stream" and r["samples"] == 4
    warned = hc.strict_rules.report({"grid": low})
    assert [x["rule"] for x in hc.strict_rules.warnings(warned)] == ["loop_stack_free"]
    assert hc.strict_checks(warned) == [] and hc.verdict({**report, "strict": warned}) is True


def test_firmware_without_loop_stack_free_has_no_data_and_passes() -> None:
    """Firmware that doesn't report loopStackFree gives no data: n/a while the rule warns, never
    unmeasured (a failing check is only for a blocking rule)."""
    old = _stack_run(None, None, None)
    r = _stack_rule(old)
    assert (r["status"], r["worst"], r["samples"]) == ("no data", None, 0)
    strict_ = hc.strict_rules.report({"grid": old})
    assert "loop_stack_free" not in [x["rule"] for x in hc.strict_rules.unmeasured(strict_)]
    assert hc.strict_checks(strict_) == []
    assert hc.strict_rules.WINDOW_FIELDS["loop_stack_free"] == "loopStackFree"


async def test_the_record_keeps_each_chips_counters_at_the_audio_start_and_the_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def connected(ids: list[str]) -> list[Any]:
        return [SimpleNamespace(id=i) for i in ("grid", "s3", "old")]  # "gone" crashed

    async def info(d: Any) -> dict[str, Any]:
        if d.id == "s3":
            raise TimeoutError("json info: no reply in 20 s")
        if d.id == "old":
            return {"millis": 300_000}
        return _serial_info(300_000, 5, 1, 1520, 12)

    monkeypatch.setattr(hc, "_connected", connected)
    monkeypatch.setattr(hc, "_info", info)
    ids = ["grid", "s3", "old", "gone"]
    end = await hc.serial_end.__wrapped__(ids)  # type: ignore[attr-defined]
    assert end["grid"] == {
        "flaps": 5,
        "disconnects": 1,
        "dropped": 1520,
        "dropped_lines": 12,
        "ms": 300_000,
    }
    assert end["s3"] == {"error": "TimeoutError: json info: no reply in 20 s"}
    assert end["old"] is None and end["gone"] == {"error": "not connected"}
    loops = {
        "grid": [
            hc.strict_rules.window(_serial_info(20_000, 1, 1, 1520, 12), 100.0, "upload"),
            hc.strict_rules.window(_serial_info(80_000, 2, 1, 1520, 12), 160.0, "audio"),
            hc.strict_rules.window(_serial_info(90_000, 3, 1, 1520, 12), 170.0, "audio"),
        ]
    }
    rec = hc.serial_record(ids, loops, end)
    assert rec["grid"]["audio_start"] == {
        "flaps": 2,
        "disconnects": 1,
        "dropped": 1520,
        "dropped_lines": 12,
        "ms": 80_000,
    }
    assert rec["grid"]["end"] == end["grid"]
    assert rec["gone"] == {"audio_start": None, "end": {"error": "not connected"}}

    async def none_connected(ids: list[str]) -> list[Any]:
        raise RuntimeError("no connected devices")

    monkeypatch.setattr(hc, "_connected", none_connected)
    got = await hc.serial_end.__wrapped__(["grid"])  # type: ignore[attr-defined]
    assert got == {"grid": {"error": "RuntimeError: no connected devices"}}


def test_rhythm_signals_judge_the_measured_share_unrounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """499 of 1000 late lines measured is under RS_MEASURED (50 %), though it rounds to 0.50
    (#564 review)."""
    real = hc._groove_late_all

    def late(ctx: dict[str, Any], key: str) -> list[Any]:
        vs = real(ctx, key)
        if key != "rp":
            return vs
        v = next(x for x in vs if x is not None)
        return [v] * 499 + [None] * 501

    monkeypatch.setattr(hc, "_groove_late_all", late)
    assert _verdicts(hw_synth.response())["rhythm signals"] == hc.NO


def _with_records(
    cap: dict[str, Any], every: int = 25, edit: Any = None, sf: bool = True
) -> dict[str, Any]:
    """The synthetic capture with the pattern lock signal streamed, the frame clock (sf, one frame
    per 16 ms) on every line and a cycle record (plr) every ``every`` lines from the groove on, as
    the firmware sends one on the first line after each report; ``edit(i, rec)`` changes record i."""
    rows = cap["devices"]["grid"]["rows"]
    t0 = rows[0]["t"]
    n = 0
    for k, r in enumerate(rows):
        r.update(PL_OK)
        f = int((r["t"] - t0) / 16.0) + 1000
        if sf:
            r["sf"] = f
        if k % every == 0 and k > 0:
            n += 1
            rec = [n, 0, f - 1, 32768, 2048000, 1, 31, "01010101", 33, "0100000000", 1]
            if edit is not None:
                rec = edit(n, rec)
            if rec is not None:  # None: the line carrying it dropped
                r["plr"] = rec
    return cap


def test_cycle_records_pass_when_well_formed() -> None:
    v = _verdicts(_with_records(hw_synth.response()))
    assert v["rhythm signals"] == hc.YES
    row = hc._row(
        {"m": {"ts": 1000, "sf": 12, "plr": [1, 0, 11, 0, 65536, 0, 1, "00", 0, "", 0]}}, 0.0
    )
    assert row is not None and row["sf"] == 12 and row["plr"][0] == 1


def _set(i: int, j: int, val: Any) -> Any:
    def edit(n: int, rec: list[Any]) -> list[Any]:
        if n == i:
            rec = list(rec)
            rec[j] = val
        return rec

    return edit


@pytest.mark.parametrize(
    ("edit", "why"),
    [
        (_set(5, 7, "010101"), "a mask shorter than its bins"),
        (_set(5, 7, "01010180"), "a bin past the signal's 31"),
        (_set(5, 9, "01zz000000"), "a fold mask that isn't hex"),
        (_set(5, 8, 265), "a fold longer than MAX_BINS"),
        (_set(5, 1, max(hc._PL_VARIANTS) + 1), "a variant past the firmware's last"),
        (_set(5, 4, 0), "a period of 0"),
        (_set(5, 10, 2), "a fold lock other than 0 or 1"),
        (_set(5, 0, 7), "records out of order (cycle 5 reads 7, then 6)"),
        (_set(5, 2, 10), "a frame before the previous record's"),
        (_set(5, 2, 10**6), "a record from after its line's frame"),
        (lambda n, rec: rec[:10], "a record of 10 fields"),
        (lambda n, rec: [*rec[:8], 33, "0000000000", 0], "the fold never predicting"),
    ],
)
def test_cycle_records_fail_when_wrong(edit: Any, why: str) -> None:
    assert _verdicts(_with_records(hw_synth.response(), edit=edit))["rhythm signals"] == hc.NO, why


def test_a_dropped_line_loses_a_record_within_the_allowance() -> None:
    cap = _with_records(hw_synth.response(), edit=lambda n, rec: None if n == 5 else rec)
    assert _verdicts(cap)["rhythm signals"] == hc.YES
    n = sum(1 for r in cap["devices"]["grid"]["rows"] if r.get("plr") is not None)
    many = int(hc.PLR_LOST_MAX * n) + 2
    cap = _with_records(hw_synth.response(), edit=lambda k, rec: None if 3 <= k < 3 + many else rec)
    assert _verdicts(cap)["rhythm signals"] == hc.NO


def _shadow_of(rec: list[Any]) -> list[Any]:
    """The shadow a K_snare (variant 0's records here: no expert) record would carry: K_snare,
    K_soft and K_mem the record's bins, F the fold's, S3 and C absent, one event."""
    n, mask = rec[6], rec[7]
    return [rec[0], rec[2], rec[3], rec[4], 7, 0, n, mask, n, mask, n, mask, n, mask, 0, "", 0, "",
            rec[2] - 100, rec[2] - hc.PLS_LATE, 0, [hc.PLS_LATE + 1, 1, 200]]  # fmt: skip


def _with_shadows(
    cap: dict[str, Any], variant: int = 0, edit: Any = None, start: int = 1
) -> dict[str, Any]:
    """_with_records' capture with each record's shadow on its line from record ``start`` on (on
    ``variant``); ``edit(n, rec, sh)`` changes record n's shadow (None: none sent)."""
    cap = _with_records(cap, edit=None if variant == 0 else (lambda n, r: [r[0], variant, *r[2:]]))
    for r in cap["devices"]["grid"]["rows"]:
        rec = r.get("plr")
        if rec is None or rec[0] < start:
            continue
        sh = _shadow_of(rec)
        if edit is not None:
            sh = edit(rec[0], rec, sh)
        if sh is not None:
            r["pls"] = sh
    return cap


def _sh_set(i: int, j: int, val: Any) -> Any:
    def edit(n: int, rec: list[Any], sh: list[Any]) -> list[Any]:
        if n == i:
            sh = list(sh)
            sh[j] = val
        return sh

    return edit


def test_shadow_records_pass_beside_their_records() -> None:
    v = _verdicts(_with_shadows(hw_synth.response()))
    assert v["rhythm signals"] == hc.YES
    # K_gate's records: its own bins K_snare's (gate 0) or K_soft's (gate bit 0 set)
    assert _verdicts(_with_shadows(hw_synth.response(), variant=5))["rhythm signals"] == hc.YES
    soft = _sh_set(4, 5, 1)  # record 4's K_gate read K_soft: the same bins here
    assert (
        _verdicts(_with_shadows(hw_synth.response(), variant=5, edit=soft))["rhythm signals"]
        == hc.YES
    )
    # the shadow starts a few records in (plshadow took effect at a later report)
    assert _verdicts(_with_shadows(hw_synth.response(), start=3))["rhythm signals"] == hc.YES
    row = hc._row({"m": {"ts": 1000, "plr": [1], "pls": [2]}}, 0.0)
    assert row is not None and row["pls"] == [2]


def _own_apart(n: int, rec: list[Any], sh: list[Any]) -> list[Any]:
    if n == 6:
        sh = list(sh)
        sh[7] = "00000000"  # K_snare's bins, the gate's choice under K_gate, off the record's
    return sh


@pytest.mark.parametrize(
    ("edit", "variant", "why"),
    [
        (_sh_set(5, 0, 99), 0, "a shadow of another cycle than its record"),
        (_sh_set(5, 1, 7), 0, "a shadow at another frame"),
        (_sh_set(5, 9, "0101"), 0, "a mask shorter than its bins"),
        (_sh_set(5, 6, 0), 0, "a prediction of no bins"),
        (_sh_set(5, 19, 1), 0, "a window not ending LATE before the report"),
        (_sh_set(5, 21, [6, 4, 200]), 0, "an event of no kind"),
        (_sh_set(5, 21, [6, 1, 256]), 0, "a vp past 255"),
        (lambda n, r, sh: sh[:20], 0, "a shadow of 20 fields"),
        (lambda n, r, sh: [] if n == 5 else sh, 0, "an empty shadow"),
        (lambda n, r, sh: None if n == 6 else sh, 0, "a record without its shadow after the first"),
        (_own_apart, 5, "K_gate's own bins not its expert's"),
        (_own_apart, 3, "K_snare's own bins not its expert's"),
    ],
)
def test_shadow_records_fail_when_wrong(edit: Any, variant: int, why: str) -> None:
    cap = _with_shadows(hw_synth.response(), variant=variant, edit=edit)
    assert _verdicts(cap)["rhythm signals"] == hc.NO, why


def test_a_shadow_without_its_record_fails() -> None:
    cap = _with_shadows(hw_synth.response())
    rows = cap["devices"]["grid"]["rows"]
    k = next(i for i, r in enumerate(rows) if r.get("pls") is not None)
    rows[k + 1]["pls"] = rows[k]["pls"]
    assert _verdicts(cap)["rhythm signals"] == hc.NO


def test_the_pattern_lock_stage_is_read_from_json_info() -> None:
    info = {"plShadow": 1, "plsBytes": 736, "rsStageUs": [1, 2, 3, 4, 5, 6, 7, 812, 9],
            "rsStageMaxUs": [0] * 7 + [4100, 0], "rsStageCleanUs": [0] * 7 + [790, 0]}  # fmt: skip
    assert hc._pl_stage(info) == {
        "plShadow": 1, "plsBytes": 736, "us": 812, "max_us": 4100, "clean_us": 790
    }  # fmt: skip
    assert hc._pl_stage({"version": "b1"})["us"] is None


class _ShadowChip:
    """A chip that has the shadow record (plShadow in json info) or not."""

    def __init__(self, has: bool) -> None:
        self.id, self.has, self.sent = "AAAAAAAAAAAAAAAA", has, []
        self.protocol = self

    async def send_command(self, cmd: str) -> str:
        self.sent.append(cmd)
        return "OK"


async def test_the_response_phase_sets_the_shadow_only_where_the_firmware_has_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def info(d: Any) -> dict[str, Any]:
        return {"version": "b1", **({"plShadow": 0} if d.has else {})}

    monkeypatch.setattr(hc, "_info", info)
    on, off = _ShadowChip(True), _ShadowChip(False)
    assert await hc._shadow(on, True) is True and on.sent == ["set plshadow 1"]
    assert await hc._shadow(on, False) is True and on.sent[-1] == "set plshadow 0"
    assert await hc._shadow(off, True) is False and off.sent == []


def test_cycle_records_fail_when_too_few_in_the_groove() -> None:
    # one record every 2000 lines: none in the groove's last seconds
    assert _verdicts(_with_records(hw_synth.response(), every=2000))["rhythm signals"] == hc.NO


def test_the_frame_clock_is_checked_like_the_other_fields() -> None:
    cap = _with_records(hw_synth.response())
    for r in cap["devices"]["grid"]["rows"][::3]:
        r.pop("sf")  # on two thirds of the lines only
    assert _verdicts(cap)["rhythm signals"] == hc.NO
