"""The box's pattern lock measurement (testing/pattern_lock.py): its plan, its turn-taking with
the hardware runners, what it publishes, and its route. The workflow's restart is in
test_durable_work.py (``pattern-lock``)."""

from __future__ import annotations

import gzip
import inspect
import json
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from blinky_server.api import routes_testing
from blinky_server.api.app import create_app
from blinky_server.api.deps import require_api_key, set_fleet
from blinky_server.testing import box_mode, pattern_lock

from .test_deploy_pipeline import FakeDevice, FakeFleet


@pytest.fixture(autouse=True)
def _enrolled(enrol: Any) -> None:
    enrol("grid", "s3")


SHA = "ab" * 20


def test_the_tracks_are_the_complete_reviews(tmp_path: Path) -> None:
    d = tmp_path / "drums_human"
    d.mkdir()
    (d / "a.drums.json").write_text(json.dumps({"complete": True}))
    (d / "b.drums.json").write_text(json.dumps({"complete": False}))
    (d / "c.drums.json").write_text(json.dumps({}))
    (d / "d.drums.json").write_text("{broken")  # left out, loudly, not a failed job
    (d / "e.drums.json").write_text(json.dumps({"complete": True}))
    assert pattern_lock.complete_reviews(str(tmp_path)) == ["a", "e"]


@pytest.mark.parametrize(
    ("duration", "seek", "want"),
    [
        (154.4, 0, (0.0, 154.4)),  # from the seek to the end
        (142.7, 44, (44.0, 98.7)),
        (263.4, 214, (173.4, 90.0)),  # 49 s left after the seek: the start moves back
        (91.2, 0, (0.0, 91.2)),
        (60.0, 30, (0.0, 60.0)),  # shorter than 90 s: the whole track
    ],
)
def test_a_run_is_the_rest_of_the_track_and_at_least_90_s(
    duration: float, seek: float, want: tuple[float, float]
) -> None:
    start, length = pattern_lock.run_window(duration, seek)
    assert (round(start, 3), round(length, 3)) == want


def test_units_are_pass_major_with_the_variants_rotated() -> None:
    units = pattern_lock.unit_order(["a", "b", "c"], [0, 1, 2, 3], 2)
    assert len(units) == 3 * 4 * 2
    first = [(u["track"], u["variant"]) for u in units[:12]]
    assert first[:4] == [("a", 0), ("a", 1), ("a", 2), ("a", 3)]
    assert first[4:8] == [("b", 1), ("b", 2), ("b", 3), ("b", 0)]
    assert first[8:] == [("c", 2), ("c", 3), ("c", 0), ("c", 1)]
    assert {u["run"] for u in units[:12]} == {1} and {u["run"] for u in units[12:]} == {2}
    # every (track, variant, run) exactly once
    assert len({(u["track"], u["variant"], u["run"]) for u in units}) == len(units)


def test_k_mem_has_one_row_per_bias_rotated_with_the_variants() -> None:
    units = pattern_lock.unit_order(["a", "b"], [5, 6], 1, [7, 0])
    assert [(u["track"], u["variant"], u.get("mem_bias")) for u in units] == [
        ("a", 5, None),
        ("a", 6, 7),
        ("a", 6, 0),
        ("b", 6, 7),
        ("b", 6, 0),
        ("b", 5, None),
    ]
    # no biases: K_mem at the firmware's default; other variants carry no bias
    assert pattern_lock.rows([6, 3]) == [{"variant": 6, "mem_bias": 7}, {"variant": 3}]
    assert [pattern_lock.row_name(r) for r in pattern_lock.rows([6, 3], [0])] == [
        "K_mem b0",
        "K_snare",
    ]
    # the bias is in the asset's name, so two rows of one track and run don't replace each other
    names = {pattern_lock.asset_name(1, u) for u in units[1:3]}
    assert names == {"001-a-v6b7-r1.json.gz", "001-a-v6b0-r1.json.gz"}
    assert pattern_lock.asset_name(1, units[0]) == "001-a-v5-r1.json.gz"


@pytest.mark.parametrize(
    ("variants", "biases", "ok"),
    [
        ([5, 6], [7, 0], True),
        ([5, 6], None, True),
        ([5], [7], False),  # a bias without K_mem
        ([6], [], False),
        ([6], [7, 7], False),
        ([6], [17], False),
        ([6], [-1], False),
    ],
)
def test_the_request_checks_k_mems_biases(variants: list[int], biases: Any, ok: bool) -> None:
    from pydantic import ValidationError

    from blinky_server.api.routes_testing import PatternLockRequest

    body = {"sha": "a" * 40, "device_ids": ["x"], "track_dir": "t", "variants": variants}
    if biases is not None:
        body["mem_biases"] = biases
    if ok:
        assert PatternLockRequest(**body).mem_biases == biases
    else:
        with pytest.raises(ValidationError):
            PatternLockRequest(**body)


# -- turn-taking ---------------------------------------------------------------------------------


@pytest.fixture
def quiet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """No job running, no deploy: what _busy reads besides the box mode."""
    state: dict[str, Any] = {"active": set(), "deploy": False}

    async def active(family: Any, kind: str) -> list[str]:
        return ["job"] if kind in state["active"] else []

    async def deploy_active() -> bool:
        return bool(state["deploy"])

    from blinky_server.api import routes_firmware

    monkeypatch.setattr(pattern_lock.jobs, "active", active)
    monkeypatch.setattr(pattern_lock.audio_player, "speaker_missing", lambda: None)
    monkeypatch.setattr(routes_firmware, "_deploy_active", deploy_active)
    return state


async def test_it_waits_for_a_missing_speaker(
    quiet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pattern_lock.audio_player, "speaker_missing", lambda: "Pebbles")
    assert "Pebbles" in str(await pattern_lock._busy())


async def test_it_runs_when_the_box_is_free(quiet: dict[str, Any]) -> None:
    assert await pattern_lock._busy() is None


async def test_it_yields_to_dev_mode(
    quiet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(box_mode, "holds_queue", lambda: True)
    assert "dev mode" in str(await pattern_lock._busy())


async def test_it_yields_to_a_ready_pr_head_not_to_one_still_building(
    quiet: dict[str, Any],
) -> None:
    box_mode.set_waiting("pr", [{"sha": "c" * 40, "since": 1.0, "what": "PR #443"}])
    assert await pattern_lock._busy() is None  # building: the box is free meanwhile
    box_mode.set_waiting("pr", [{"sha": "c" * 40, "since": 1.0, "what": "PR #443", "ready": True}])
    assert "PR #443" in str(await pattern_lock._busy())
    box_mode.set_waiting("pr", [])


async def test_it_yields_to_any_staging_item(quiet: dict[str, Any]) -> None:
    """The quality suite and the stable proposals' runs are never "ready" (a PR head never waits
    for them) but they are submittable whenever reported: this job waits for them too."""
    what = "staging quality suite (non-blocking)"
    box_mode.set_waiting("staging", [{"sha": "d" * 40, "since": 1.0, "what": what}])
    assert what in str(await pattern_lock._busy())
    box_mode.set_waiting("staging", [])


async def test_a_stopped_runner_holds_nothing(quiet: dict[str, Any]) -> None:
    box_mode.set_waiting("pr", [{"sha": "c" * 40, "since": 1.0, "ready": True}])
    box_mode._reported_at["pr"] = time.time() - pattern_lock.REPORT_STALE_S - 1
    assert await pattern_lock._busy() is None
    box_mode.set_waiting("pr", [])


@pytest.mark.parametrize("kind", pattern_lock.BUSY_TEST_KINDS)
async def test_it_waits_for_a_job_using_the_chips(quiet: dict[str, Any], kind: str) -> None:
    quiet["active"].add(kind)
    assert kind in str(await pattern_lock._busy())


async def test_it_waits_for_a_deploy(quiet: dict[str, Any]) -> None:
    quiet["deploy"] = True
    assert "deploy" in str(await pattern_lock._busy())


async def test_its_deploy_tells_the_runners_the_box_is_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /api/box/mode's busy (routes_firmware._deploy_active) while the job reflashes the
    chips, and not while it measures (hours: the runners must keep their turns)."""
    from blinky_server.api import routes_firmware
    from blinky_server.work import durable

    async def none(family: Any, kind: str) -> list[str]:
        return []

    monkeypatch.setattr(durable, "launched", lambda: True)
    monkeypatch.setattr(routes_firmware.jobs, "active", none)
    assert await routes_firmware._deploy_active() is False
    monkeypatch.setattr(pattern_lock, "_deploying", {"chip"})
    assert await routes_firmware._deploy_active() is True


@pytest.mark.parametrize("source", ["staging", "gh_dev_build"])
async def test_the_build_measured_is_the_requested_one(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """A chip on another build gets ``sha``'s: the staging artifact by default, the branch commit's
    GitHub dev build for ``gh_dev_build``; never both, and each stored as its own kind."""
    from blinky_server.api import routes_firmware
    from blinky_server.firmware import deploy_pipeline

    calls: list[dict[str, Any]] = []

    async def need(sha: str, ids: list[str], want: str | None) -> dict[str, Any]:
        return {"deploy": True, "have": ["b1"], "wait": 0}

    async def run_deploy(fleet: Any, job: Any, **kw: Any) -> dict[str, Any]:
        calls.append(kw)
        return {"status": "ok", "version": "b2"}

    monkeypatch.setattr(pattern_lock, "need_firmware", need)
    monkeypatch.setattr(pattern_lock, "_fleet", lambda: None)
    monkeypatch.setattr(pattern_lock.jobs, "report", lambda *a: None)
    monkeypatch.setattr(pattern_lock.jobs, "Progress", lambda: None)
    monkeypatch.setattr(deploy_pipeline, "run_deploy", run_deploy)
    r = await pattern_lock.firmware(SHA, ["chip"], None, *([source] if source != "staging" else []))
    assert r == {"version": "b2", "deployed": True}
    kw = calls[0]
    dev = source == "gh_dev_build"
    assert (kw["staging_sha"], kw["gh_dev_sha"]) == ((None, SHA) if dev else (SHA, None))
    assert kw["store_firmware"] is (
        routes_firmware._store_dev_hex if dev else routes_firmware._store_staging_hex
    )
    assert kw["download_dir"].name == ("dev-download" if dev else "staging-download")


@pytest.fixture
def job(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The job's loop over two units with everything it calls faked: ``units`` and ``publish``
    hold what each call returns (or raises) in turn, then success; ``up`` is GitHub's state."""
    import types

    st: dict[str, Any] = {"units": [], "publish": [], "up": [], "slept": 0, "published": []}

    async def plan(req: dict[str, Any]) -> dict[str, Any]:
        t = {"seek": 0, "manifest_seek": 0, "duration_ms": 1, "track_s": 1.0}
        units = [{"track": "t", "variant": 5, "run": r} for r in (1, 2)]
        return {"devices": ["x"], "tracks": {"t": t}, "units": units}

    async def turn(label: str) -> None:
        pass

    async def unit(*a: Any) -> dict[str, Any]:
        if st["units"] and (e := st["units"].pop(0)):
            raise e
        return {"version": "b2", "result": {}}

    async def publish(job_id: str, n: int, *a: Any) -> dict[str, Any]:
        st["published"].append(n)
        return st["publish"].pop(0) if st["publish"] else {"asset": f"a{n}"}

    async def reachable() -> bool:
        return st["up"].pop(0) if st["up"] else True

    async def sleep(s: float) -> None:
        st["slept"] += 1

    monkeypatch.setattr(
        pattern_lock, "DBOS", types.SimpleNamespace(workflow_id="j1", sleep_async=sleep)
    )
    monkeypatch.setattr(pattern_lock.jobs, "report", lambda *a: None)
    for name, f in {
        "plan": plan, "turn": turn, "_unit": unit, "publish": publish, "github_reachable": reachable,
    }.items():  # fmt: skip
        monkeypatch.setattr(pattern_lock, name, f)
    return st


async def _run_job() -> dict[str, Any]:
    body: Any = inspect.unwrap(pattern_lock.pattern_lock)  # the workflow's body, without DBOS
    r: dict[str, Any] = await body({"sha": SHA})
    return r


async def test_an_internet_outage_is_waited_out(job: dict[str, Any]) -> None:
    """However long GitHub is away, the job waits and then plays every unit (job 8af1603cab0b
    ended on the first failed download and lost its third run)."""
    down = 5 * pattern_lock.DOWNLOAD_TRIES
    job["units"] = [None] + [pattern_lock.BuildDownloadError("no internet")] * down
    job["up"] = [False] * down
    r = await _run_job()
    assert r["status"] == "ok" and [u["run"] for u in r["units"]] == [1, 2]
    assert job["slept"] == down


async def test_a_build_github_does_not_give_ends_the_job(job: dict[str, Any]) -> None:
    job["units"] = [pattern_lock.BuildDownloadError("no such build")] * 99
    r = await _run_job()
    assert r["status"] == "error" and "no such build" in r["message"]
    assert job["slept"] == pattern_lock.DOWNLOAD_TRIES - 1


async def test_a_failed_upload_is_tried_again_after_the_last_unit(job: dict[str, Any]) -> None:
    job["publish"] = [{"error": "no internet"}]
    r = await _run_job()
    assert job["published"] == [1, 2, 1]
    assert [u["publish"] for u in r["units"]] == [{"asset": "a1"}, {"asset": "a2"}]


@pytest.mark.parametrize("step", ["release", "flash"])
async def test_only_a_failed_download_is_retried(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """A failed flash stays an error at once."""
    from blinky_server.firmware import deploy_pipeline

    async def need(*a: Any) -> dict[str, Any]:
        return {"deploy": True, "have": ["b1"], "wait": 0}

    async def run_deploy(*a: Any, **kw: Any) -> dict[str, Any]:
        return {"status": "error", "failed_step": step, "message": "m"}

    monkeypatch.setattr(pattern_lock, "need_firmware", need)
    monkeypatch.setattr(pattern_lock, "_fleet", lambda: None)
    monkeypatch.setattr(pattern_lock.jobs, "report", lambda *a: None)
    monkeypatch.setattr(pattern_lock.jobs, "Progress", lambda: None)
    monkeypatch.setattr(deploy_pipeline, "run_deploy", run_deploy)
    if step == "release":
        with pytest.raises(pattern_lock.BuildDownloadError):
            await pattern_lock.firmware(SHA, ["chip"], None)
    else:
        assert "flash" in (await pattern_lock.firmware(SHA, ["chip"], None))["error"]


def test_a_gh_call_that_hangs_is_a_failed_call(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(*a: Any, **kw: Any) -> Any:
        raise pattern_lock.subprocess.TimeoutExpired("gh", 1)

    monkeypatch.setattr(pattern_lock.subprocess, "run", run)
    assert pattern_lock._gh("api", "rate_limit").returncode != 0


class _VariantChip:
    """A chip whose ``set plvariant`` is lost ``lose`` times before one takes, and whose
    ``json info`` shows a set that took only ``late`` reads later (the firmware applies it at its
    next cycle report)."""

    def __init__(self, ident: str, variant: int, lose: int, late: int = 0) -> None:
        self.id, self.variant, self.lose, self.late, self.sent = ident, variant, lose, late, []
        self.pending: int | None = None
        self.protocol = self

    async def send_command(self, cmd: str) -> str:
        self.sent.append(cmd)
        if cmd.startswith("set plvariant"):
            if self.lose > 0:
                self.lose -= 1
            elif self.pending is None:  # a set again before the report changes nothing
                self.pending, self.wait = int(cmd.split()[2]), self.late
            return "OK"
        if self.pending is not None:
            if self.wait == 0:
                self.variant, self.pending = self.pending, None
            else:
                self.wait -= 1
        return json.dumps({"version": "b1", "plVariant": self.variant})


POLLS = int(pattern_lock.VARIANT_APPLY_S / pattern_lock.VARIANT_POLL_S)


@pytest.mark.parametrize(
    ("lose", "late", "ok", "resends"),
    [
        (0, 0, True, 1),
        (1, 0, True, 2),  # the first set again lost, the one halfway takes
        (2, 0, False, 2),  # both lost
        (0, 3, True, 1),  # took, shown 3 reads later (the next cycle report)
        (0, POLLS - 1, True, 2),  # shown at the last read (the halfway set sent meanwhile)
        (0, POLLS, False, 2),  # not shown in time
    ],
)
async def test_a_lost_or_late_variant_is_waited_for_and_reported(
    monkeypatch: pytest.MonkeyPatch, lose: int, late: int, ok: bool, resends: int
) -> None:
    """A chip not on the variant at the first read is sent it again and read for up to
    VARIANT_APPLY_S (job ae3ab7068e88: the S3 applies the set at its next cycle report, after
    the old half second of reads); the sets sent again are reported, and a chip still off after
    the wait fails the unit."""
    a = _VariantChip("AAAAAAAAAAAAAAAA", 3, 0)  # the session's set took
    b = _VariantChip("BBBBBBBBBBBBBBBB", 0, lose, late)  # it didn't
    slept: list[float] = []

    async def connected(ids: list[str]) -> list[Any]:
        return [a, b]

    async def sleep(s: float) -> None:
        slept.append(s)

    monkeypatch.setattr(pattern_lock, "_connected", connected)
    monkeypatch.setattr(pattern_lock.asyncio, "sleep", sleep)
    v = await pattern_lock.variant.__wrapped__(["x", "y"], 3)
    assert v["ok"] is ok and v["got"]["AAAAAAAAAAAA"] == 3
    assert "AAAAAAAAAAAA" not in v["retries"] and a.sent == ["json info"]
    assert v["retries"]["BBBBBBBBBBBB"] == [0] * resends
    assert sum(slept) <= pattern_lock.VARIANT_APPLY_S


class _BiasChip:
    """A chip on K_mem whose plmembias set takes only from the ``takes``-th one sent (0: the
    session's); ``bias`` None: a firmware without the setting (no plMemBias in json info)."""

    def __init__(self, ident: str, bias: int | None, takes: int = 0) -> None:
        self.id, self.bias, self.takes, self.sent = ident, bias, takes, []
        self.protocol = self

    async def send_command(self, cmd: str) -> str:
        self.sent.append(cmd)
        if cmd.startswith("set plmembias") and self.bias is not None:
            if self.takes == 0:
                self.bias = int(cmd.split()[2])
            self.takes -= 1
            return "OK"
        if cmd.startswith("set "):
            return "OK"
        info: dict[str, Any] = {"version": "b1", "plVariant": 6}
        if self.bias is not None:
            info["plMemBias"] = self.bias
        return json.dumps(info)


@pytest.mark.parametrize(
    ("start", "takes", "ok"), [(0, 0, True), (7, 0, True), (7, 9, False), (None, 0, False)]
)
async def test_k_mems_bias_is_checked_and_sent_again(
    monkeypatch: pytest.MonkeyPatch, start: int | None, takes: int, ok: bool
) -> None:
    """A chip on the variant but not the bias is sent both again; one that never reports the
    bias (an older firmware) fails the unit."""
    chip = _BiasChip("AAAAAAAAAAAAAAAA", start, takes)

    async def connected(ids: list[str]) -> list[Any]:
        return [chip]

    async def sleep(s: float) -> None:
        pass

    monkeypatch.setattr(pattern_lock, "_connected", connected)
    monkeypatch.setattr(pattern_lock.asyncio, "sleep", sleep)
    v = await pattern_lock.variant.__wrapped__(["x"], 6, 0)
    assert v["ok"] is ok
    if start == 0:
        assert chip.sent == ["json info"] and not v["retries"]
    else:
        assert "set plvariant 6" in chip.sent and "set plmembias 0" in chip.sent
    if not ok:
        assert v["got"]["AAAAAAAAAAAA"] != [6, 0]


class _ShadowStateChip:
    """A chip on K_gate whose plshadow set takes (``has``), or a firmware without the setting
    (no plShadow in json info)."""

    def __init__(self, has: bool) -> None:
        self.id, self.has, self.shadow, self.sent = "AAAAAAAAAAAAAAAA", has, 0, []
        self.protocol = self

    async def send_command(self, cmd: str) -> str:
        self.sent.append(cmd)
        if cmd == "set plshadow 1" and self.has:
            self.shadow = 1
        if cmd.startswith("set "):
            return "OK"
        info: dict[str, Any] = {"version": "b1", "plVariant": 5}
        if self.has:
            info["plShadow"] = self.shadow
        return json.dumps(info)


@pytest.mark.parametrize("has", [True, False])
async def test_the_shadow_record_is_checked_and_sent_again(
    monkeypatch: pytest.MonkeyPatch, has: bool
) -> None:
    """With ``shadow`` the state is [plVariant, plShadow]: a chip not on plShadow 1 is sent the
    sets again, and a firmware without the setting fails the unit."""
    chip = _ShadowStateChip(has)

    async def connected(ids: list[str]) -> list[Any]:
        return [chip]

    async def sleep(s: float) -> None:
        pass

    monkeypatch.setattr(pattern_lock, "_connected", connected)
    monkeypatch.setattr(pattern_lock.asyncio, "sleep", sleep)
    v = await pattern_lock.variant.__wrapped__(["x"], 5, None, True)
    assert v["ok"] is has
    assert "set plshadow 1" in chip.sent and "set plvariant 5" in chip.sent
    assert v["got"]["AAAAAAAAAAAA"] == ([5, 1] if has else [5, None])
    # without shadow the state stays the plain variant (a job from before the parameter)
    chip2 = _ShadowStateChip(has)
    monkeypatch.setattr(pattern_lock, "_connected", lambda ids: _one(chip2))
    v2 = await pattern_lock.variant.__wrapped__(["x"], 5)
    assert v2["ok"] and v2["got"]["AAAAAAAAAAAA"] == 5 and chip2.sent == ["json info"]


async def _one(chip: Any) -> list[Any]:
    return [chip]


def test_the_meta_says_the_shadow_was_on(monkeypatch: pytest.MonkeyPatch) -> None:
    import types

    monkeypatch.setattr(pattern_lock, "DBOS", types.SimpleNamespace(workflow_id="job-1"))
    p = {"tracks": {"t": {"seek": 1.0, "manifest_seek": 1.0, "duration_ms": 90000, "track_s": 120.0}},
         "devices": ["grid"]}  # fmt: skip
    unit = {"track": "t", "variant": 5, "run": 1}
    with_shadow = pattern_lock._meta({"sha": "s", "shadow": True}, p, unit, "b1")
    without = pattern_lock._meta({"sha": "s"}, p, unit, "b1")
    assert with_shadow["shadow"] is True and "shadow" not in without


def test_clipping_is_the_growth_over_the_run_and_unknown_is_not_zero() -> None:
    """A chip whose counter couldn't be read, or went back (a reboot), is None, never "none"."""
    before = {"nrf": 61912, "s3": 5, "gone": 3, "reboot": 900}
    after = {"nrf": 61912, "s3": 10497, "gone": None, "reboot": 2}
    got = pattern_lock.clipped(before, after)
    assert got == {"gone": None, "nrf": 0, "reboot": None, "s3": 10492}


async def test_the_unit_reads_the_clip_counter_before_and_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Chip:
        id = "AAAAAAAAAAAAAAAA"
        n = 100

        def __init__(self) -> None:
            self.protocol = self
            self.sent: list[str] = []

        async def send_command(self, cmd: str) -> str:
            self.sent.append(cmd)
            return json.dumps({"version": "b1", "plVariant": 3, "clipSamples": self.n})

    chip = Chip()

    async def connected(ids: list[str]) -> list[Any]:
        return [chip]

    monkeypatch.setattr(pattern_lock, "_connected", connected)
    v = await pattern_lock.variant.__wrapped__(["x"], 3)
    chip.n = 107
    after = await pattern_lock.restore.__wrapped__(["x"])
    assert pattern_lock.clipped(v["clip"], after) == {"AAAAAAAAAAAA": 7}
    assert chip.sent == ["json info", "json info", "restore_runtime_settings"]


# -- what it publishes ---------------------------------------------------------------------------


@pytest.fixture
def chips() -> Any:
    fleet = FakeFleet(
        [
            FakeDevice("87DE9B58C90AFE2D", platform="nrf52840"),
            FakeDevice("90:70:69:11:F8:10", platform="esp32s3"),
        ]
    )
    set_fleet(fleet)  # type: ignore[arg-type]
    yield fleet
    set_fleet(None)  # type: ignore[arg-type]


def test_chip_ids_become_platforms_everywhere(chips: Any, tmp_path: Path) -> None:
    """The release is public: no chip id in a key or a string, the 12-character prefix (the
    scores' key) included."""
    ids = ["87DE9B58C90AFE2D", "90:70:69:11:F8:10"]
    raws = {}
    for i in ids:
        p = tmp_path / f"{i[:12].replace(':', '_')}.json"
        p.write_text(json.dumps({"music": {"t": [0.0], "fields": {"plk": [1]}}, "note": f"on {i}"}))
        raws[i[:12]] = str(p)
    result = {
        "raw_capture_path": raws,
        "scores": {i[:12]: {"drums": {"lagMs": 230}, "who": i[:12]} for i in ids},
        "audio_start": {"lag_ms": 230},
    }
    meta = {"job": "j1", "unit": {"track": "t", "variant": 1, "run": 2}, "device_ids": ids}
    out = pattern_lock.bundle(meta, result, pattern_lock._platforms(ids))
    text = json.dumps(out)
    assert all(i not in text and i[:12] not in text for i in ids), text
    assert set(out["chips"]) == {"nrf52840", "esp32s3"}
    assert out["chips"]["esp32s3"]["capture"]["note"] == "on esp32s3"
    assert out["chips"]["nrf52840"]["score"]["drums"]["lagMs"] == 230
    assert out["schema"] == pattern_lock.SCHEMA and "device_ids" not in out
    assert out["unit"] == {"track": "t", "variant": 1, "run": 2}


def test_two_chips_of_one_platform_are_numbered(chips: Any) -> None:
    chips.devices["90:70:69:11:F8:10"].platform = "nrf52840"
    names = pattern_lock._platforms(["87DE9B58C90AFE2D", "90:70:69:11:F8:10"])
    assert sorted(names.values()) == ["nrf52840-1", "nrf52840-2"]


def test_a_failed_playback_is_published_as_failed(chips: Any) -> None:
    meta = {"job": "j1", "unit": {"track": "t", "variant": 0, "run": 1}, "device_ids": []}
    out = pattern_lock.bundle(meta, None, {})
    assert out["failed"] == "playback failed" and out["chips"] == {}


async def test_publish_uploads_one_gzipped_asset_to_the_jobs_release(
    chips: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, ...]] = []
    uploaded: dict[str, Any] = {}

    def gh(*args: str) -> Any:
        calls.append(args)
        if args[:2] == ("release", "upload"):
            uploaded[Path(args[3]).name] = json.loads(gzip.decompress(Path(args[3]).read_bytes()))
        rc = 1 if args[:2] == ("release", "view") else 0  # not made yet: created
        return type("R", (), {"returncode": rc, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(pattern_lock, "_gh", gh)
    meta = {
        "job": "j1",
        "unit": {"track": "trance-party", "variant": 2, "run": 1},
        "device_ids": ["87DE9B58C90AFE2D"],
    }
    res = await pattern_lock.publish.__wrapped__("j1", 7, meta, None)  # type: ignore[attr-defined]
    assert res["asset"] == "007-trance-party-v2-r1.json.gz"
    assert [c[:2] for c in calls] == [
        ("release", "view"),
        ("release", "create"),
        ("release", "upload"),
    ]
    assert calls[1][2] == "chip-pl-j1" and "--prerelease" in calls[1]
    assert uploaded[res["asset"]]["unit"]["variant"] == 2


# -- the route -----------------------------------------------------------------------------------


@pytest_asyncio.fixture
async def box() -> AsyncGenerator[tuple[AsyncClient, FakeFleet, list[Any]], None]:
    fleet = FakeFleet([FakeDevice("grid"), FakeDevice("s3", platform="esp32s3")])
    set_fleet(fleet)  # type: ignore[arg-type]
    app = create_app()
    app.dependency_overrides[require_api_key] = lambda: None
    got: list[Any] = []

    async def submit(fn: Any, *args: Any) -> dict[str, Any]:
        got.append((fn.__name__, *args))
        return {"job_id": "job-9", "status": "submitted"}

    old = routes_testing._submit
    routes_testing._submit = submit  # type: ignore[assignment]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:  # type: ignore[arg-type]
        yield c, fleet, got
    routes_testing._submit = old  # type: ignore[assignment]
    set_fleet(None)  # type: ignore[arg-type]


async def test_the_route_submits_with_the_defaults(box: Any) -> None:
    c, _, got = box
    body = {"sha": SHA, "device_ids": ["grid", "s3"], "track_dir": "/tmp"}
    r = await c.post("/api/test/pattern-lock", json=body)
    assert r.status_code == 200 and r.json()["job_id"] == "job-9"
    name, req = got[0]
    assert name == "pattern_lock"
    assert req["variants"] == [0, 1, 2, 3] and req["runs"] == 2 and req["min_s"] == 90.0
    assert req["publish"] is True and req["device_ids"] == ["grid", "s3"]
    assert req["source"] == "staging" and "shadow" not in req
    r = await c.post("/api/test/pattern-lock", json={**body, "variants": [5], "shadow": True})
    assert r.status_code == 200 and got[-1][1]["shadow"] is True
    got.pop()
    # K_soft (4) and K_gate (5): the variants are the firmware's, accepted like the rest
    r = await c.post("/api/test/pattern-lock", json={**body, "variants": [3, 4, 5]})
    assert r.status_code == 200 and got[1][1]["variants"] == [3, 4, 5]


async def test_the_route_is_the_box_only_and_checks_its_request(box: Any) -> None:
    c, fleet, got = box
    body = {"sha": SHA, "device_ids": ["grid"], "track_dir": "/tmp"}
    for bad in (
        {"variants": [0, len(pattern_lock.VARIANTS)]},  # one past the firmware's last
        {"variants": [1, 1]},
        {"runs": 0},
        {"sha": "abc"},
        {"source": "dev_build"},
    ):
        assert (await c.post("/api/test/pattern-lock", json={**body, **bad})).status_code == 422
    r = await c.post("/api/test/pattern-lock", json={**body, "device_ids": ["nope"]})
    assert r.status_code == 400
    fleet.staging_enabled = False
    assert (await c.post("/api/test/pattern-lock", json=body)).status_code == 403
    assert got == []


def test_hardware_checks_accept_every_variant() -> None:
    """The hardware checks' cycle-record validator takes exactly the job's variants."""
    from blinky_server.testing import hardware_checks, pattern_lock

    assert frozenset(pattern_lock.VARIANTS) == hardware_checks._PL_VARIANTS


# -- configs (coupled rhythm plan part C) ---------------------------------------------------------

CONFIGS = [
    {"name": "full", "settings": {"plvariant": 5, "verifiervote": 2}},
    {"name": "no-vv", "settings": {"plvariant": 5}},
    {"name": "defaults", "settings": {}},  # the firmware's defaults: a row too
]


def test_the_shadow_record_joins_every_configs_settings() -> None:
    """With ``shadow`` each config row also sets plshadow (a config's own value kept), so the
    config path checks it against the registry, reads it back and restores it like the rest."""
    got = pattern_lock.shadowed([*CONFIGS, {"name": "off", "settings": {"plshadow": False}}], True)
    assert got is not None
    assert [c["settings"].get("plshadow") for c in got] == [True, True, True, False]
    assert got[0]["settings"] == {"plvariant": 5, "verifiervote": 2, "plshadow": True}
    assert CONFIGS[0]["settings"] == {"plvariant": 5, "verifiervote": 2}  # not changed in place
    assert pattern_lock.shadowed(CONFIGS, False) is CONFIGS
    assert pattern_lock.shadowed(None, True) is None
    assert pattern_lock.config_sets(got[0]["settings"])[-1] == "set plshadow 1"


def test_configs_are_rows_rotated_and_named() -> None:
    units = pattern_lock.unit_order(["a", "b"], [], 1, None, CONFIGS)
    assert [(u["track"], u["config"]) for u in units] == [
        ("a", "full"),
        ("a", "no-vv"),
        ("a", "defaults"),
        ("b", "no-vv"),
        ("b", "defaults"),
        ("b", "full"),
    ]
    assert units[0]["settings"] == {"plvariant": 5, "verifiervote": 2} and "variant" not in units[0]
    assert pattern_lock.row_name(units[0]) == "full"
    assert pattern_lock.asset_name(7, units[0]) == "007-a-full-r1.json.gz"
    # the configs replace the variants: what a variant request would run is ignored
    assert pattern_lock.rows([0, 1], [7], CONFIGS)[0] == {
        "config": "full",
        "settings": {"plvariant": 5, "verifiervote": 2},
    }


def test_a_config_rows_raw_capture_carries_its_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """test-raw/<job>/<track>-<n>-<config>-<chip>.json; a variant row's name as before."""
    from blinky_server.testing import workflows

    monkeypatch.setattr(workflows, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(workflows, "DBOS", type("D", (), {"workflow_id": "job1"}))
    assert workflows._raw_path("t a", 3, "AAAAAAAAAAAA").name == "t_a-3-AAAAAAAAAAAA.json"
    got = workflows._raw_path("t a", 3, "AAAAAAAAAAAA", "no-vv")
    assert got.name == "t_a-3-no-vv-AAAAAAAAAAAA.json" and got.parent.name == "job1"


def _body(**kw: Any) -> dict[str, Any]:
    return {"sha": "a" * 40, "device_ids": ["x"], "track_dir": "t", **kw}


def test_the_request_takes_configs() -> None:
    from blinky_server.api.routes_testing import PatternLockRequest

    r = PatternLockRequest(**_body(configs=CONFIGS))
    assert [c.name for c in r.configs or []] == ["full", "no-vv", "defaults"]
    # floats and bools as given; a bool stays a bool, not 1
    r = PatternLockRequest(
        **_body(
            configs=[{"name": "x", "settings": {"onsetpatternbias": 0.25, "plpfoldfrac": True}}]
        )
    )
    assert (r.configs or [])[0].settings == {"onsetpatternbias": 0.25, "plpfoldfrac": True}
    assert isinstance((r.configs or [])[0].settings["plpfoldfrac"], bool)


@pytest.mark.parametrize(
    ("configs", "extra", "why"),
    [
        ([], {}, "empty"),
        ([{"name": "a", "settings": {}}, {"name": "A", "settings": {}}], {}, "twice"),
        ([{"name": "a/b", "settings": {}}], {}, "must match"),
        ([{"name": "", "settings": {}}], {}, "must match"),
        ([{"name": "a", "settings": {"Plvariant": 1}}], {}, "registry setting's name"),
        ([{"name": "a", "settings": {"set plvariant": 1}}], {}, "registry setting's name"),
        ([{"name": "a", "settings": {"plvariant 1\nsave": 1}}], {}, "registry setting's name"),
        ([{"name": "a", "settings": {"deviceid": 1}}], {}, "the device"),
        ([{"name": "a", "settings": {"wifi_ssid": 1}}], {}, "the device"),
        ([{"name": "a", "settings": {"blename": 1}}], {}, "the device"),
        ([{"name": "a", "settings": {"bootloadermode": 1}}], {}, "the device"),
        ([{"name": "a", "settings": {"saveall": 1}}], {}, "the device"),
        ([{"name": "a", "settings": {"ledbrightness": 1}}], {}, "the device"),
        ([{"name": "a", "settings": {"x": 1e-9}}], {}, "6 decimals"),
        ([{"name": "a", "settings": {"x": "2"}}], {}, None),  # a string is no value
        ([{"name": "a", "settings": {"x": None}}], {}, None),
        (CONFIGS, {"variants": [0, 3]}, "replace variants"),
        (CONFIGS, {"mem_biases": [7]}, "replace variants"),
        ([{"name": f"c{i}", "settings": {}} for i in range(33)], {}, "at most"),
    ],
)
def test_the_request_refuses_bad_configs(
    configs: Any, extra: dict[str, Any], why: str | None
) -> None:
    from pydantic import ValidationError

    from blinky_server.api.routes_testing import PatternLockRequest

    with pytest.raises(ValidationError, match=why):
        PatternLockRequest(**_body(configs=configs, **extra))


def test_no_registry_setting_of_today_is_refused_by_name() -> None:
    """The audio pipeline's settings (blinky-firmware SerialConsole::registerSettings,
    2026-12-26) pass the name check; slotsaveconf is a confidence, not a save."""
    for name in (
        "plvariant", "plmembias", "verifiervote", "onsetpatternbias", "plpfoldfrac",
        "beatgatetrust", "slotsaveconf", "slotseedblend", "onsetmaxframes", "audio_amp",
        "peaktau", "bassflux",
    ):  # fmt: skip
        assert pattern_lock.refused_setting(name) is None, name


@pytest.mark.parametrize(
    ("value", "sent"),
    [(True, "1"), (False, "0"), (2, "2"), (0.25, "0.25"), (1.0, "1"), (0.000001, "0.000001")],
)
def test_values_are_sent_as_set_takes_them(value: Any, sent: str) -> None:
    assert pattern_lock.setting_value(value) == sent
    assert pattern_lock.config_sets({"x": value}) == [f"set x {sent}"]


REGISTRY = [
    {"name": "plvariant", "value": 0, "type": "uint8", "cat": "tracker", "min": 0, "max": 7},
    {"name": "verifiervote", "value": 0, "type": "uint8", "cat": "tracker", "min": 0, "max": 2},
    {"name": "plpfoldfrac", "value": False, "type": "bool", "cat": "tracker", "min": 0, "max": 1},
    {"name": "onsetpatternbias", "value": 0.3, "type": "float", "cat": "tracker", "min": 0.0,
     "max": 2.0},
    {"name": "hueshift", "value": 0.0, "type": "float", "cat": "effect", "min": 0.0, "max": 1.0},
]  # fmt: skip


class _RegistryChip:
    """A chip with ``REGISTRY`` (``json settings``, a log line before it), ``get`` and ``set``;
    ``lose``: sets of a name that are lost before one takes; ``sticky``: names a restore leaves
    (a firmware bug the job must catch)."""

    def __init__(
        self, ident: str, lose: dict[str, int] | None = None, sticky: tuple[str, ...] = ()
    ) -> None:
        self.id, self.protocol, self.sent = ident, self, []
        self.lose, self.sticky = dict(lose or {}), sticky
        self.values = {e["name"]: e["value"] for e in REGISTRY}

    async def send_command(self, cmd: str) -> str:
        self.sent.append(cmd)
        w = cmd.split()
        if cmd == "json settings":
            return "[12] ready=1\n" + json.dumps({"settings": REGISTRY})
        if cmd == "restore_runtime_settings":
            for e in REGISTRY:
                if e["name"] not in self.sticky:
                    self.values[e["name"]] = e["value"]
            return "OK"
        if w[0] == "set":
            if self.lose.get(w[1], 0) > 0:
                self.lose[w[1]] -= 1
            else:
                self.values[w[1]] = float(w[2])
            return "OK"
        if w[0] == "get":
            v = self.values[w[1]]
            text = ("on" if v else "off") if isinstance(v, bool) else f"{float(v):.3f}"
            return f"{w[1]} = {text}  [tracker]"
        return json.dumps({"version": "b1", "clipSamples": 4})


@pytest.fixture
def registry_chips(monkeypatch: pytest.MonkeyPatch) -> list[_RegistryChip]:
    chips = [_RegistryChip("AAAAAAAAAAAAAAAA"), _RegistryChip("BBBBBBBBBBBBBBBB")]

    async def connected(ids: list[str]) -> list[Any]:
        return chips

    async def sleep(s: float) -> None:
        pass

    monkeypatch.setattr(pattern_lock, "_connected", connected)
    monkeypatch.setattr(pattern_lock.asyncio, "sleep", sleep)
    return chips


async def test_configs_are_checked_against_every_chips_registry(
    registry_chips: list[_RegistryChip],
) -> None:
    """At the unit's start, on the build measured: after a reset, so the values read are the
    defaults the run's restore must bring back."""
    configs = [
        {"name": "full", "settings": {"plvariant": 5, "verifiervote": 2, "plpfoldfrac": True}},
        {"name": "bias", "settings": {"onsetpatternbias": 0.5}},
    ]
    r = await pattern_lock.check_settings.__wrapped__(["x", "y"], configs)
    assert r == {
        "defaults": {
            c: {"onsetpatternbias": 0.3, "plpfoldfrac": False, "plvariant": 0, "verifiervote": 0}
            for c in ("AAAAAAAAAAAA", "BBBBBBBBBBBB")
        }
    }
    assert registry_chips[0].sent == ["restore_runtime_settings", "json settings"]


@pytest.mark.parametrize(
    ("settings", "why"),
    [
        ({"tatumperiod": 1}, "has no setting 'tatumperiod'"),  # a build without it
        ({"hueshift": 0.5}, "category 'effect'"),  # a visual, not the audio pipeline
        ({"verifiervote": 3}, "outside 0..2"),  # the firmware would clamp it to 2
        ({"verifiervote": -1}, "outside 0..2"),
        ({"verifiervote": 1.0}, "not an integer"),
        ({"verifiervote": True}, "not an integer"),
        ({"plpfoldfrac": 2}, "not a bool"),
        ({"onsetpatternbias": 2.5}, "outside 0..2"),
    ],
)
async def test_a_config_the_build_cant_take_is_refused(
    registry_chips: list[_RegistryChip], settings: dict[str, Any], why: str
) -> None:
    r = await pattern_lock.check_settings.__wrapped__(["x"], [{"name": "c", "settings": settings}])
    assert why in r["error"] and "c: " in r["error"], r


async def test_an_unreadable_registry_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    chip = _RegistryChip("AAAAAAAAAAAAAAAA")

    async def broken(cmd: str) -> str:
        return "Unknown command"

    chip.send_command = broken  # type: ignore[method-assign]

    async def connected(ids: list[str]) -> list[Any]:
        return [chip]

    monkeypatch.setattr(pattern_lock, "_connected", connected)
    r = await pattern_lock.check_settings.__wrapped__(["x"], CONFIGS[:1])
    assert "json settings failed" in r["error"]


@pytest.mark.parametrize(("lose", "ok"), [(0, True), (1, True), (2, True), (3, False)])
async def test_a_lost_set_is_sent_again_and_one_never_applied_fails(
    registry_chips: list[_RegistryChip], lose: int, ok: bool
) -> None:
    settings = {"plvariant": 5, "onsetpatternbias": 0.25, "plpfoldfrac": True}
    for c in registry_chips:
        for cmd in pattern_lock.config_sets(settings):  # the session's sets
            await c.send_command(cmd)
    b = registry_chips[1]
    b.lose = {"verifiervote": 0}
    b.values["plvariant"] = 0  # B's session set was lost; so are the next ``lose - 1``
    b.lose["plvariant"] = lose - 1 if lose else 0
    if lose == 0:
        b.values["plvariant"] = 5
    r = await pattern_lock.applied.__wrapped__(["x", "y"], settings)
    assert r["ok"] is ok and r["clip"] == {"AAAAAAAAAAAA": 4, "BBBBBBBBBBBB": 4}
    assert "AAAAAAAAAAAA" not in r["retries"] and "AAAAAAAAAAAA" not in r["off"]
    if lose:
        assert r["retries"]["BBBBBBBBBBBB"] == min(lose, pattern_lock.SETTING_APPLY_TRIES - 1)
    if not ok:
        assert r["off"] == {"BBBBBBBBBBBB": {"plvariant": 0.0}}


async def test_the_restore_is_read_back_and_a_setting_left_over_fails(
    registry_chips: list[_RegistryChip],
) -> None:
    defaults = {"AAAAAAAAAAAA": {"verifiervote": 0, "onsetpatternbias": 0.3}}
    defaults["BBBBBBBBBBBB"] = dict(defaults["AAAAAAAAAAAA"])
    for c in registry_chips:
        c.values.update(verifiervote=2, onsetpatternbias=1.0)
        await c.send_command("restore_runtime_settings")
    assert (await pattern_lock.restored.__wrapped__(["x", "y"], defaults))["ok"] is True
    registry_chips[1].sticky = ("verifiervote",)
    registry_chips[1].values["verifiervote"] = 2
    r = await pattern_lock.restored.__wrapped__(["x", "y"], defaults)
    assert r == {"ok": False, "off": {"BBBBBBBBBBBB": {"verifiervote": 2.0}}}
    # sent again before giving up
    assert (
        registry_chips[1].sent.count("restore_runtime_settings")
        == 1 + pattern_lock.SETTING_APPLY_TRIES - 1
    )


def test_each_config_row_reports_drum_f_and_detection_latency() -> None:
    """From the C++ scorer's drum score (validation_run's scores): per run and chip, then per
    config and chip over its runs."""

    def drums(f: float, check: float | None, k: float = 0.8) -> dict[str, Any]:
        return {
            "drums": {
                "drumF": f,
                "lagSource": "measured",
                "lagMs": 230.0,
                "lagCheckMs": check,
                "kickR50": k,
                "lagCheckWidthMs": 10.0,
            }
        }

    r1 = {"scores": {"AAAAAAAAAAAA": drums(0.6, 232.0), "BBBBBBBBBBBB": drums(0.5, 226.0)}}
    r2 = {"scores": {"AAAAAAAAAAAA": drums(0.7, 236.0), "BBBBBBBBBBBB": drums(0.3, 200.0, 0.2)}}
    s1, s2 = pattern_lock.row_scores(r1), pattern_lock.row_scores(r2)
    assert s1["AAAAAAAAAAAA"]["drumF"] == 0.6
    assert s1["AAAAAAAAAAAA"]["detection_latency"] == {
        "offset_ms": 2.0,
        "counted": True,
        "why": None,
    }
    assert s2["BBBBBBBBBBBB"]["detection_latency"]["counted"] is False  # too few kicks
    assert pattern_lock.row_scores(None) == {}
    st = {"plvariant": 5}
    units = [
        {"track": "a", "config": "full", "settings": st, "run": 1, "scores": s1},
        {"track": "b", "config": "full", "settings": st, "run": 1, "scores": s2},
        {"track": "a", "config": "none", "settings": {}, "run": 1, "scores": {}},
        {"track": "a", "variant": 3, "run": 1},  # never in a configs job; ignored
    ]
    rows = pattern_lock.config_summary(units)
    assert set(rows) == {"full", "none"} and rows["full"]["runs"] == 2
    a, b = rows["full"]["chips"]["AAAAAAAAAAAA"], rows["full"]["chips"]["BBBBBBBBBBBB"]
    assert a["drumF"] == [0.6, 0.7] and a["drumF_mean"] == 0.65
    assert a["detection_latency"]["median_ms"] == 4.0 and a["detection_latency"]["counted"] == 2
    assert b["detection_latency"]["median_ms"] == -4.0 and b["detection_latency"]["counted"] == 1
    assert [x["track"] for x in b["detection_latency"]["runs"]] == ["a", "b"]
    assert rows["none"]["chips"] == {}


def test_a_config_rows_bundle_names_it(chips: Any) -> None:
    meta = {
        "job": "j1",
        "unit": {"track": "t", "config": "full", "settings": {"plvariant": 5}, "run": 1},
        "config": "full",
        "settings": {"plvariant": 5},
        "device_ids": [],
    }
    out = pattern_lock.bundle(meta, None, {})
    assert out["config"] == "full" and out["settings"] == {"plvariant": 5}
    assert out["unit"]["config"] == "full"


async def test_the_route_submits_configs_without_the_variants(box: Any) -> None:
    c, _, got = box
    body = {"sha": SHA, "device_ids": ["grid", "s3"], "track_dir": "/tmp", "configs": CONFIGS}
    r = await c.post("/api/test/pattern-lock", json=body)
    assert r.status_code == 200, r.text
    req = got[0][1]
    assert req["configs"] == CONFIGS and "variants" not in req and "mem_biases" not in req
    for bad in (
        {"configs": []},
        {"configs": [CONFIGS[0], CONFIGS[0]]},
        {"configs": [{"name": "x", "settings": {"wifissid": 1}}]},
        {"configs": CONFIGS, "variants": [0]},
    ):
        r = await c.post("/api/test/pattern-lock", json={**body, **bad})
        assert r.status_code == 422, (bad, r.text)
    assert len(got) == 1


async def test_a_variant_request_is_submitted_as_before(box: Any) -> None:
    """The old path's request, key for key: no ``configs`` key added."""
    c, _, got = box
    body = {
        "sha": SHA,
        "device_ids": ["grid"],
        "track_dir": "/tmp",
        "variants": [6],
        "mem_biases": [7, 0],
    }
    assert (await c.post("/api/test/pattern-lock", json=body)).status_code == 200
    assert set(got[0][1]) == {
        "sha", "source", "device_ids", "track_dir", "track_names", "variants", "mem_biases",
        "runs", "min_s", "publish",
    }  # fmt: skip
    assert got[0][1]["variants"] == [6] and got[0][1]["mem_biases"] == [7, 0]


async def test_a_refused_config_ends_the_job_before_anything_is_set_or_played(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first unit's registry check fails the job: no session, no run (its error names the
    build)."""

    async def check(ids: list[str], configs: list[dict[str, Any]]) -> dict[str, Any]:
        return {"error": "configs refused: full: AAAAAAAAAAAA's build has no setting 'x'"}

    def session(*a: Any, **k: Any) -> Any:
        raise AssertionError("no session for a refused config")

    monkeypatch.setattr(pattern_lock, "check_settings", check)
    monkeypatch.setattr(pattern_lock, "session", session)
    unit = {"track": "t", "config": "full", "settings": {"x": 1}, "run": 1}
    r = await pattern_lock._config_unit(
        {"configs": [{"name": "full", "settings": {"x": 1}}]}, ["x"], 1, unit, {}, "b9"
    )
    assert r == {
        "error": "configs refused: full: AAAAAAAAAAAA's build has no setting 'x' (build b9)"
    }
