"""Durable work survives a restart at any moment (#325).

The real ``test.validate`` workflow runs in its own process (tests/durable_harness.py), is
killed mid-step or drained mid-step as SIGTERM does it, and is started again. Its result must
equal an uninterrupted run's, with every run played exactly once, except the one a crash cut
off, which plays again from its start (a step runs at least once). Device setup must run again
after the restart, and a drain must let the run in flight finish rather than repeat it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from blinky_server.work import durable

SERVER = Path(__file__).resolve().parents[1]
RUNS = [(t, r) for t in ("alpha", "bravo", "charlie") for r in (1, 2)]  # the harness's job


def harness(out: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "XDG_DATA_HOME": str(out / "data")}
    return subprocess.run(
        [sys.executable, "-m", "tests.durable_harness", *args[:1], str(out), *args[1:]],
        cwd=SERVER,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def effects(out: Path) -> list[str]:
    return (out / "effects.log").read_text().splitlines()


def plays(out: Path) -> list[str]:
    return [line for line in effects(out) if line.startswith("play ")]


def result(r: subprocess.CompletedProcess[str]) -> list[tuple[str, int]]:
    assert r.returncode == 0, r.stderr[-3000:]
    res = json.loads(r.stdout.strip().splitlines()[-1])
    assert res["status"] == "ok" and res["tracks"] == 3 and res["runs"] == 2
    return [(x["track"], x["run"]) for x in res["results"]]


def started_and_ended(out: Path) -> list[str]:
    """Each run's playback as `track start` / `track end`, in order."""
    return [line.removeprefix("play ") for line in plays(out)]


def once_each() -> list[str]:
    return [f"{t} {e}" for t, _ in RUNS for e in ("start", "end")]


def test_uninterrupted(tmp_path: Path) -> None:
    assert result(harness(tmp_path, "start", "none")) == RUNS
    assert started_and_ended(tmp_path) == once_each()


def test_crash_mid_step_reruns_only_that_step(tmp_path: Path) -> None:
    r = harness(tmp_path, "start", "crash:3")
    assert r.returncode == 9  # died inside the third run (bravo run 1)
    assert result(harness(tmp_path, "resume")) == RUNS
    # Runs 1-2 once; run 3 started, was cut off, and played again in full; the rest once.
    want = once_each()
    want.insert(4, "bravo start")
    assert started_and_ended(tmp_path) == want
    # The session ran again after the restart: runtime defaults restored, streaming restarted.
    assert sum(line == "dev-a cmd restore_runtime_settings" for line in effects(tmp_path)) == 2
    assert sum(line == "dev-a stream fast" for line in effects(tmp_path)) == 2


def test_drain_mid_step_finishes_it_then_resumes_after(tmp_path: Path) -> None:
    r = harness(tmp_path, "start", "drain:3")
    assert r.returncode == 0, r.stderr[-3000:]
    log = effects(tmp_path)
    # The run in flight finished before the drain completed; nothing after it started.
    assert log.index("play bravo end") < log.index("drained")
    assert [p for p in plays(tmp_path)] == [f"play {x}" for x in once_each()[:6]]
    assert any(line.startswith("status draining: waiting for") for line in log)
    # The held workflow's cleanup ran before exit, with the devices still there.
    assert log.index("dev-a stream off") < log.index("exited")
    assert result(harness(tmp_path, "resume")) == RUNS
    assert started_and_ended(tmp_path) == once_each()  # nothing played twice


@pytest.mark.asyncio
async def test_submit_is_refused_while_draining_or_not_running(monkeypatch) -> None:
    async def wf() -> None:
        return None

    monkeypatch.setattr(durable, "_launched", False)
    with pytest.raises(durable.NotRunning):
        await durable.submit(wf)
    monkeypatch.setattr(durable, "_launched", True)
    monkeypatch.setattr(durable, "_draining", True)
    with pytest.raises(durable.Draining):
        await durable.submit(wf)


@pytest.mark.asyncio
async def test_drain_waits_for_steps_in_flight_and_reports_them(monkeypatch) -> None:
    monkeypatch.setattr(durable, "_draining", False)
    monkeypatch.setattr(durable, "DRAIN_TICK_S", 0.01)
    monkeypatch.setattr(
        durable, "_in_flight", {1: {"workflow_id": "w1", "step": "m.run", "since": 0.0}}
    )
    status: list[str] = []
    extends: list[float] = []

    async def finish() -> None:
        import asyncio

        await asyncio.sleep(0.05)
        durable._in_flight.clear()

    import asyncio

    t = asyncio.create_task(finish())
    assert await durable.drain(status.append, extends.append)
    await t
    assert status[0].startswith("draining: waiting for w1 run") and status[-1].startswith("drained")
    assert extends and all(e == durable.DRAIN_EXTEND_S for e in extends)


@pytest.mark.asyncio
async def test_drain_gives_up_on_a_hung_step_loudly(monkeypatch, caplog) -> None:
    monkeypatch.setattr(durable, "_draining", False)
    monkeypatch.setattr(durable, "DRAIN_MAX_S", 0)
    monkeypatch.setattr(
        durable, "_in_flight", {1: {"workflow_id": "w1", "step": "m.run", "since": 0.0}}
    )
    assert not await durable.drain(lambda s: None, lambda s: None)
    assert "drain gave up" in caplog.text


@pytest.mark.asyncio
async def test_routes_answer_503_without_the_work_store(api_client) -> None:
    r = await api_client.post("/api/test/validate", json={"device_ids": ["x"], "track_dir": "/tmp"})
    assert r.status_code == 503
    assert (await api_client.get("/api/test/jobs")).status_code == 503


def test_recovered_job_waits_for_its_devices_to_reconnect(tmp_path: Path) -> None:
    """Recovery runs as soon as the store launches, before discovery has connected anything.
    The job must wait for its devices, not play to none and record empty scores for good."""
    assert harness(tmp_path, "start", "crash:3").returncode == 9
    r = harness(tmp_path, "resume", "late")
    assert result(r) == RUNS
    res = json.loads(r.stdout.strip().splitlines()[-1])
    assert all(set(x["scores"]) == {"dev-a", "dev-b"} for x in res["results"]), res["results"]
    log = effects(tmp_path)
    # Nothing was configured or played after the restart until the devices were back.
    after = log[log.index("play bravo start") + 1 :]
    first_connect = after.index("dev-a connected")
    assert not any(x.startswith(("play ", "dev-a cmd")) for x in after[:first_connect])


def test_drain_holds_a_job_waiting_for_the_audio_lock(tmp_path: Path) -> None:
    """Review: a second job waiting on the audio lock is past every boundary. When the drain
    stops the first, the second must not set up its devices while the server shuts down."""
    r = harness(tmp_path, "start", "two-drain:2")
    assert r.returncode == 0, r.stderr[-3000:]
    log = effects(tmp_path)
    before_exit = log[: log.index("exited")]
    # B touched no device: only A's session restored the defaults before the exit.
    assert before_exit.count("dev-a cmd restore_runtime_settings") == 1
    assert "dev-a cmd set x 2" not in before_exit
    r = harness(tmp_path, "resume")
    assert r.returncode == 0, r.stderr[-3000:]
    a, b = (json.loads(x) for x in r.stdout.strip().splitlines()[-2:])
    for res in (a, b):
        assert res["status"] == "ok"
        assert [(x["track"], x["run"]) for x in res["results"]] == RUNS
    assert "dev-a cmd set x 2" in effects(tmp_path)  # B ran after the restart


@pytest.mark.asyncio
async def test_work_status_route(api_client, monkeypatch) -> None:
    monkeypatch.setattr(
        durable, "_in_flight", {1: {"workflow_id": "w1", "step": "m.run", "since": 0.0}}
    )
    r = await api_client.get("/api/work")
    assert r.status_code == 200
    body = r.json()
    assert body["draining"] is False and body["in_flight"][0]["workflow_id"] == "w1"


def test_drain_during_session_setup_waits_for_it(tmp_path: Path) -> None:
    """Review: the session's device setup runs outside any step. A drain starting in the middle
    of it must wait for it (else the fleet stops under it and the job fails for good), then
    hold the job before its first run, which happens after the restart."""
    r = harness(tmp_path, "start", "drain-setup")
    assert r.returncode == 0, r.stderr[-3000:]
    log = effects(tmp_path)
    assert log.index("dev-b stream fast") < log.index("drained")  # setup finished first
    assert not any(x.startswith("play ") for x in log)  # nothing played before the restart
    assert result(harness(tmp_path, "resume")) == RUNS


def test_progress_table_keeps_only_the_newest(monkeypatch) -> None:
    from types import SimpleNamespace

    from blinky_server.work import jobs

    monkeypatch.setattr(jobs, "_progress", {})
    monkeypatch.setattr(jobs, "PROGRESS_KEEP", 3)
    for i in range(5):
        monkeypatch.setattr(jobs, "DBOS", SimpleNamespace(workflow_id=f"w{i}"))
        jobs.report(i, "x")
    assert list(jobs._progress) == ["w2", "w3", "w4"]


def test_a_schema_bump_retires_unfinished_workflows_loudly(tmp_path: Path) -> None:
    """Review: DBOS never recovers a workflow of another SCHEMA_VERSION, so it would stay
    "running" for good (blocking a new fleet deploy, catching a retried Spark request).
    The next start cancels it and says why."""
    assert harness(tmp_path, "start", "crash:3").returncode == 9
    r = harness(tmp_path, "resume", "newschema")
    assert r.returncode == 0, r.stderr[-3000:]
    st = json.loads(r.stdout.strip().splitlines()[-1])
    assert st["status"] == "CANCELLED" and st["app_version"] == durable.SCHEMA_VERSION
    assert "can't resume on this code" in r.stderr
    assert sum(x == "play bravo start" for x in effects(tmp_path)) == 1  # not run again


@pytest.mark.parametrize(
    "workflow",
    [
        "param-sweep",
        "tune-threshold",
        "capture-nn",
        "staging",
        "staging-release",  # the suite on a stable release (the stable proposals' baseline)
        "dev-run",
        "hardware-checks",
        # The box's ESP32-S3 in the same run, judged like the nRF52840.
        "hardware-checks-s3",
        # The box's pattern lock measurement: a run per unit, each published.
        "pattern-lock",
        # Its configs (coupled rhythm plan part C): a row per config, each set and read back.
        "pattern-lock-configs",
        "capture-pcm",  # the chips' mics, a WAV per track and chip
    ],
)
def test_every_test_job_resumes_after_a_crash_mid_unit(tmp_path: Path, workflow: str) -> None:
    """The other test jobs, as validate above: crashed in the middle of a unit, then started
    again, they finish with the same units as an uninterrupted run, only the cut-off unit
    repeated."""

    def run(out: Path, *args: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "XDG_DATA_HOME": str(out / "data"), "WORKFLOW": workflow}
        return subprocess.run(
            [sys.executable, "-m", "tests.durable_harness", args[0], str(out), *args[1:]],
            cwd=SERVER,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )

    clean, cut = tmp_path / "clean", tmp_path / "cut"
    clean.mkdir()
    cut.mkdir()
    r = run(clean, "start", "none")
    assert r.returncode == 0, r.stderr[-3000:]

    def outcome(r: subprocess.CompletedProcess[str]) -> dict:
        res = json.loads(r.stdout.strip().splitlines()[-1])
        res.pop("output_path", None)  # each run writes its capture in its own dir
        res.pop("path", None)  # the staging report, likewise
        if workflow in ("staging", "staging-release"):
            # Measured, so not equal run to run; the verdict must be.
            assert res["passed"] is True, res
            assert res["run"], res  # the job's id: a second run of a build is a second line
            res = {k: res.get(k) for k in ("sha", "version", "passed", "release")} | {
                "played": res["validation"]["played"]
            }
        if workflow == "hardware-checks-s3":
            assert res["passed"] is True, res
            assert res["devices"] == ["dev-a", "dev-b"] and "informational" not in res, res
            s3 = [
                (c["phase"], c["name"], c["result"])
                for c in res["checks"]
                if c["device"] == "dev-b"
            ]
            assert ("upload", "flash", "yes") in s3 and ("audio", "mic", "yes") in s3, s3
            assert ("lights", "walk", "yes") in s3, s3  # its own region map since 2026-11-29
            assert ("interfaces", "ble stack", "yes") in s3, s3
            assert set(res["response"]["meta"]) == {"dev-a", "dev-b"}
        if workflow in (
            "hardware-checks",
            "hardware-checks-s3",
        ):  # likewise: the verdict, each phase and each check
            assert res["passed"] is True, res
            res = {
                "passed": res["passed"],
                "version": res["version"],
                "phases": [(p["name"], p["result"]) for p in res["phases"]],
                "checks": [
                    (c["phase"], c["name"], c["device"], c["result"]) for c in res["checks"]
                ],
            }
        if workflow == "pattern-lock":  # each unit once, published; the job id differs
            assert res["status"] == "ok" and "scoring" not in res, res
            # every unit's raw captures are its own files (the variants of one run don't share)
            raw = [r for u in res["units"] for r in u["raw"]]
            assert raw and len(set(raw)) == len(raw), raw
            res = {
                "version": res["version"],
                "units": [
                    (u["track"], u["variant"], u["run"], u["played"], u["publish"].get("asset"))
                    for u in res["units"]
                ],
            }
        if workflow == "pattern-lock-configs":  # each config row once, named everywhere
            assert res["status"] == "ok", res
            units = res["units"]
            assert {u["config"] for u in units} == {"full", "no-vv"}, units
            for u in units:
                assert "variant" not in u and u["publish"]["asset"].count(u["config"]) == 1, u
                assert all(f"-{u['config']}-" in Path(r).name for r in u["raw"]), u["raw"]
                assert set(u["scores"]) == {"dev-a", "dev-b"}, u
                assert all(sc["drumF"] == 0.5 for sc in u["scores"].values()), u
            rows = res["rows"]
            assert set(rows) == {"full", "no-vv"} and rows["full"]["runs"] == 3, rows
            chip = rows["full"]["chips"]["dev-a"]
            assert chip["drumF_mean"] == 0.5 and chip["detection_latency"]["counted"] == 0, chip
            res = {
                "version": res["version"],
                "rows": rows,
                "units": [
                    (u["track"], u["config"], u["run"], u["played"], u["publish"].get("asset"))
                    for u in units
                ],
            }
        if workflow == "capture-pcm":  # each track once, its files written; the job id differs
            assert res["status"] == "ok", res
            chips = [c for t in res["tracks"] for c in t["chips"].values()]
            assert len({c["wav"] for c in chips}) == 6 and all(
                Path(c["wav"]).exists() for c in chips
            )
            res["tracks"] = [
                (
                    t["track"],
                    [(k, c["samples"], c["gaps"], c["error"]) for k, c in t["chips"].items()],
                )
                for t in res["tracks"]
            ]
        if workflow == "dev-run":  # likewise: the verdict, the checks and what each played
            assert res["passed"] is True, res
            res = {
                "passed": res["passed"],
                "checks": [(c["kind"], c.get("played"), c.get("track")) for c in res["checks"]],
                "commands": res["checks"][1]["devices"],
            }
        return res

    want_result = outcome(r)
    want = plays(clean)
    crash_at = 1 if workflow == "capture-nn" else 2
    assert run(cut, "start", f"crash:{crash_at}").returncode == 9
    r = run(cut, "resume")
    assert r.returncode == 0, r.stderr[-3000:]
    assert outcome(r) == want_result
    starts = [i for i, x in enumerate(want) if x.endswith(" start")]
    expected = want[: starts[crash_at - 1] + 1] + want[starts[crash_at - 1] :]
    assert plays(cut) == expected


@pytest.mark.parametrize("workflow", ["pattern-lock", "pattern-lock-configs", "capture-pcm"])
def test_a_job_resumed_without_the_speaker_waits_for_it(tmp_path: Path, workflow: str) -> None:
    """2026-12-26: a power cut mid-track, and the speaker didn't come back with the box. The job
    resumes inside that unit, waits while the speaker is missing, then plays the same unit and
    every one after it: nothing skipped, nothing recorded without sound."""

    def run(*args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "tests.durable_harness", args[0], str(tmp_path), *args[1:]],
            cwd=SERVER,
            env={
                **os.environ,
                "XDG_DATA_HOME": str(tmp_path / "data"),
                "WORKFLOW": workflow,
                **env,
            },
            capture_output=True,
            text=True,
            timeout=300,
        )

    assert run("start", "crash:2").returncode == 9
    before = plays(tmp_path)
    r = run("resume", NO_SPEAKER="3")
    assert r.returncode == 0, r.stderr[-3000:]
    res = json.loads(r.stdout.strip().splitlines()[-1])
    assert res["status"] == "ok", res
    done = res.get("units") or res["tracks"]
    assert len(done) == (3 if workflow == "capture-pcm" else 6), res
    assert all(u.get("played", True) for u in done), res
    assert (tmp_path / "effects.log").read_text().count("no speaker") == 3
    # the unit the cut interrupted is the first one played again
    assert plays(tmp_path)[len(before)] == before[-1]


# Each durable workflow and the test that kills it mid-unit and checks it resumes (#325). A new
# workflow without an entry here fails CI: durable work is only durable once a restart is shown.
RESTART_TESTS = {
    "test.validate": "test_durable_work.py::test_crash_mid_step_reruns_only_that_step",
    "test.param-sweep": "test_durable_work.py::test_every_test_job_resumes_after_a_crash_mid_unit",
    "test.tune-threshold": "test_durable_work.py::test_every_test_job_resumes_after_a_crash_mid_unit",
    "test.capture-nn": "test_durable_work.py::test_every_test_job_resumes_after_a_crash_mid_unit",
    "test.staging": "test_durable_work.py::test_every_test_job_resumes_after_a_crash_mid_unit",
    "test.dev-run": "test_durable_work.py::test_every_test_job_resumes_after_a_crash_mid_unit",
    "test.hardware-checks": "test_durable_work.py::"
    "test_every_test_job_resumes_after_a_crash_mid_unit",
    "test.pattern-lock": "test_durable_work.py::test_every_test_job_resumes_after_a_crash_mid_unit",
    "test.capture-pcm": "test_durable_work.py::test_every_test_job_resumes_after_a_crash_mid_unit",
    "fleet.flash": "test_durable_flash.py::test_killed_before_the_bytes_land_reflashes_that_device_only",
    "fleet.deploy": "test_durable_flash.py::test_a_deploy_cut_off_mid_flash_resumes_with_that_device",
    "fleet.deploy-staging": "test_durable_flash.py::"
    "test_a_staging_deploy_cut_off_mid_flash_resumes_with_that_device",
    "fleet.deploy-dev": "test_durable_flash.py::"
    "test_a_dev_deploy_cut_off_mid_flash_resumes_with_that_device",
    "spark.separate": "test_durable_spark.py::"
    "test_a_separate_cut_off_by_a_restart_resumes_when_asked_again",
    "spark.train": "test_durable_spark.py::"
    "test_a_train_submission_cut_off_by_a_restart_resumes_when_asked_again",
}


def test_every_workflow_has_a_restart_test() -> None:
    import importlib

    # Every module that declares a workflow, found by its source, so none is missed.
    pkg = Path(durable.__file__).resolve().parents[1]
    for src in pkg.rglob("*.py"):
        if "@durable.workflow(" in src.read_text():
            rel = src.relative_to(pkg.parent).with_suffix("")
            importlib.import_module(".".join(rel.parts))
    assert set(durable.WORKFLOWS) == set(RESTART_TESTS), (
        f"workflows without a restart test: {sorted(set(durable.WORKFLOWS) - set(RESTART_TESTS))}"
        f"; entries for no workflow: {sorted(set(RESTART_TESTS) - set(durable.WORKFLOWS))}"
    )
    here = Path(__file__).parent
    for name, ref in RESTART_TESTS.items():
        file, fn = ref.split("::")
        assert f"def {fn}(" in (here / file).read_text(), f"{name}: {ref} doesn't exist"


def test_the_app_registers_every_workflow_before_launch() -> None:
    """DBOS recovers only workflows it knows at launch: a module that declares one but isn't
    imported by the app's startup leaves its pending jobs unrecovered after a restart until
    some request happens to import it (#351 review)."""
    pkg = Path(durable.__file__).resolve().parents[1]
    app_src = (pkg / "api" / "app.py").read_text()
    for src in pkg.rglob("*.py"):
        if not re.search(r"^@durable\.workflow\(", src.read_text(), re.M):
            continue
        rel = src.relative_to(pkg).with_suffix("")
        parent, name = ".".join(rel.parts[:-1]), rel.parts[-1]
        assert f"from ..{parent} import {name}" in app_src, f"app.py doesn't import {rel}"


@pytest.mark.asyncio
async def test_per_device_commands_add_to_the_shared_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    """#327: a device with its own commands gets one reset, then the shared commands, then its
    own; a second reset would undo the shared ones."""
    from types import SimpleNamespace

    from blinky_server.testing import workflows as wf

    sent: dict[str, list[str]] = {"a": [], "b": []}

    def device(dev: str) -> SimpleNamespace:
        async def send_command(cmd: str) -> str:
            sent[dev].append(cmd)
            return "{}"

        return SimpleNamespace(
            id=dev, platform="nrf52840", protocol=SimpleNamespace(send_command=send_command)
        )

    async def nothing(*a: Any) -> None:
        return None

    async def connected(ids: list[str]) -> list[Any]:
        return [device(d) for d in ids]

    monkeypatch.setattr(wf, "jobs", SimpleNamespace(report=lambda *a: None))
    monkeypatch.setattr(wf, "acquire_audio_lock", lambda ids: True)
    monkeypatch.setattr(wf, "release_audio_lock", lambda: None)
    monkeypatch.setattr(wf, "kill_orphan_audio", nothing)
    monkeypatch.setattr(wf, "stop_audio", nothing)
    monkeypatch.setattr(wf, "_start_streaming", nothing)
    monkeypatch.setattr(wf, "_stop_streaming", nothing)
    monkeypatch.setattr(wf, "_connected", connected)
    monkeypatch.setattr(wf.leds, "on_box", lambda: False)  # test_testbox_leds covers the box
    async with wf.session(["a", "b"], ["set x 1"], {"b": ["set y 2"]}):
        pass
    assert sent == {
        "a": ["restore_runtime_settings", "set x 1"],
        "b": ["restore_runtime_settings", "set x 1", "set y 2"],
    }
