"""The box's pattern lock measurement (testing/pattern_lock.py): its plan, its turn-taking with
the hardware runners, what it publishes, and its route. The workflow's restart is in
test_durable_work.py (``pattern-lock``)."""

from __future__ import annotations

import gzip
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
    monkeypatch.setattr(routes_firmware, "_deploy_active", deploy_active)
    return state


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
    assert req["source"] == "staging"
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
