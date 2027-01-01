"""The box's dev loop client (dev.py, docs/DEV_LOOP.md): the git side (dirty trees, --wip,
bundles and their bases), the build service's contract, and one `try` from end to end."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import tarfile
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

_spec = importlib.util.spec_from_file_location("dev", Path(__file__).with_name("dev.py"))
assert _spec and _spec.loader
dev = importlib.util.module_from_spec(_spec)
sys.modules["dev"] = dev
_spec.loader.exec_module(dev)


@pytest.fixture(autouse=True)
def enrol(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Writes the box's box_chips.json: DEV by default (the box's real one never reaches a test)."""
    path = tmp_path / "box_chips.json"
    monkeypatch.setattr(dev.staging, "CHIPS_FILE", path)

    def write(*ids: str) -> None:
        path.write_text(json.dumps({i: f"entry_{i.lower()}" for i in ids}))

    write(DEV)
    return write


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """A clone of a bare 'origin' with master and staging (staging one commit ahead), and a
    local branch one commit past staging that was never pushed."""
    for k, v in {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }.items():
        monkeypatch.setenv(k, v)
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    git(tmp_path, "init", "-q", "--bare", "-b", "master", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(work))
    (work / ".gitignore").write_text("build/\n")
    (work / "a.cpp").write_text("int a;\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "master")
    git(work, "push", "-q", "origin", "HEAD:master")
    (work / "b.cpp").write_text("int b;\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "staging")
    git(work, "push", "-q", "origin", "HEAD:staging")
    git(work, "checkout", "-qb", "feature")
    (work / "c.cpp").write_text("int c;\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "feature")
    yield dev.Repo(work)


class FakeService:
    """The build service: records submissions; 409 for bundles on the bases in ``lacks``."""

    def __init__(self, lacks: tuple[str, ...] = ()) -> None:
        self.lacks = lacks
        self.bundles: list[tuple[str, bytes]] = []
        self.shas: list[str] = []
        self.bench: list[bool] = []
        self.states = ["queued", "building", "done"]
        self.gate: dict[str, Any] | None = {"status": "pass", "seconds": 61.0, "failed": []}

    def submit_sha(self, sha: str, bench: bool = False) -> dict[str, Any]:
        self.shas.append(sha)
        self.bench.append(bench)
        return {"id": "b-sha", "state": "queued", "sha": sha}

    def submit_bundle(self, path: Path, sha: str, bench: bool = False) -> dict[str, Any]:
        self.bench.append(bench)
        heads = subprocess.run(
            ["git", "bundle", "list-heads", str(path)], capture_output=True, text=True, check=True
        ).stdout
        assert heads.startswith(sha)
        prereq = path.read_bytes().split(b"\n")[1].decode()  # "-<base sha> ..."
        if any(prereq.startswith(f"-{b}") for b in self.lacks):
            raise dev.BaseMissing("the build service lacks the bundle's base: prerequisites")
        self.bundles.append((prereq[1:41], path.read_bytes()))
        return {"id": "b1", "state": "queued", "sha": sha}

    def get(self, build_id: str) -> dict[str, Any]:
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return {
            "id": build_id,
            "state": state,
            "sha": "x",
            "version": "b220-dev-abcdef01",
            "error": "compile error" if state == "failed" else None,
            "log_tail": "foo.cpp:1: error" if state == "failed" else "",
            "gate": self.gate if state == "done" else None,
        }


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []
    monkeypatch.setattr(dev.time, "sleep", slept.append)
    return slept


# -- config ------------------------------------------------------------------------------------


def test_the_build_service_has_no_default_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLINKY_BUILD_URL", raising=False)
    monkeypatch.delenv("BLINKY_BUILD_TOKEN", raising=False)
    with pytest.raises(dev.DevError, match="no build service configured"):
        dev.build_config(tmp_path / "none.env")
    env = tmp_path / "build.env"
    env.write_text(
        '# private\nexport BLINKY_BUILD_URL="http://build.example.invalid/"\nBLINKY_BUILD_TOKEN=tok\n'
    )
    assert dev.build_config(env) == ("http://build.example.invalid", "tok")


def test_checks_parse() -> None:
    assert dev.parse_checks(
        ["info", "health=2", "validate=a,b", "pace", "cmd=set x 1;json info"]
    ) == [
        {"kind": "info"},
        {"kind": "health", "minutes": 2.0},
        {"kind": "validate", "tracks": ["a", "b"]},
        {"kind": "pace"},
        {"kind": "commands", "commands": ["set x 1", "json info"]},
    ]
    assert dev.parse_checks(["health"]) == [{"kind": "health", "minutes": 5.0}]
    for bad in ("validate", "camera", "cmd="):
        with pytest.raises(dev.DevError, match="unknown check"):
            dev.parse_checks([bad])
    # A typo is one line from dev.py, not a traceback.
    with pytest.raises(dev.DevError, match="the minutes are a number"):
        dev.parse_checks(["health=2m"])


# -- git: dirty trees and --wip ----------------------------------------------------------------


def test_a_clean_head_builds_as_is_and_a_dirty_one_is_refused(repo: Any) -> None:
    head = git(repo.root, "rev-parse", "HEAD")
    assert dev.resolve(repo, None, False) == head
    (repo.root / "c.cpp").write_text("int c2;\n")
    with pytest.raises(dev.DevError, match=r"dirty \(c.cpp\).*--wip"):
        dev.resolve(repo, None, False)
    # An explicit ref is that commit, whatever the tree holds; --wip with it makes no sense.
    assert dev.resolve(repo, "origin/staging", False) == git(
        repo.root, "rev-parse", "origin/staging"
    )
    with pytest.raises(dev.DevError, match="no REF"):
        dev.resolve(repo, "HEAD", True)


def test_wip_commits_the_working_tree_without_touching_branch_index_or_stash(repo: Any) -> None:
    root = repo.root
    head = git(root, "rev-parse", "HEAD")
    (root / "c.cpp").write_text("int c2;\n")  # modified, unstaged
    (root / "a.cpp").write_text("int a2;\n")
    git(root, "add", "a.cpp")  # modified, staged
    (root / "new.h").write_text("#pragma once\n")  # untracked, not ignored
    (root / "build").mkdir()
    (root / "build" / "out.o").write_text("junk")  # ignored
    (root / "b.cpp").unlink()  # deleted
    index_before = (root / ".git" / "index").read_bytes()
    status_before = git(root, "status", "--porcelain")

    sha = dev.resolve(repo, None, True)

    assert (
        git(root, "rev-parse", "HEAD") == head
        and git(root, "branch", "--show-current") == "feature"
    )
    assert (root / ".git" / "index").read_bytes() == index_before
    assert git(root, "status", "--porcelain") == status_before
    assert git(root, "stash", "list") == ""
    assert git(root, "rev-parse", dev.WIP_REF) == sha and git(root, "rev-parse", f"{sha}^") == head
    files = set(git(root, "ls-tree", "-r", "--name-only", sha).splitlines())
    assert files == {".gitignore", "a.cpp", "c.cpp", "new.h"}  # b.cpp deleted, build/ ignored
    assert (
        git(root, "show", f"{sha}:c.cpp") == "int c2;"
        and git(root, "show", f"{sha}:a.cpp") == "int a2;"
    )


# -- bundles and their bases -------------------------------------------------------------------


def test_an_unpushed_commit_goes_as_a_bundle_on_the_staging_merge_base(repo: Any) -> None:
    svc = FakeService()
    head = git(repo.root, "rev-parse", "HEAD")
    rec = dev.submit(repo, svc, head)
    assert rec["id"] == "b1" and not svc.shas
    base, data = svc.bundles[0]
    assert base == git(repo.root, "rev-parse", "origin/staging")
    # The bundle holds base..head and applies to a clone that has the base.
    clone = repo.root.parent / "svc-clone"
    git(repo.root.parent, "clone", "-q", "--bare", str(repo.root.parent / "origin.git"), str(clone))
    (clone / "x.bundle").write_bytes(data)
    git(clone, "bundle", "verify", "x.bundle")
    git(clone, "fetch", "-q", "x.bundle", f"{dev.BUNDLE_REF}:refs/heads/built")
    assert git(clone, "rev-parse", "built") == head


def test_a_409_falls_back_to_the_master_merge_base(repo: Any) -> None:
    staging = git(repo.root, "rev-parse", "origin/staging")
    svc = FakeService(lacks=(staging,))
    dev.submit(repo, svc, git(repo.root, "rev-parse", "HEAD"))
    assert svc.bundles[0][0] == git(repo.root, "rev-parse", "origin/master")


def test_when_every_base_is_missing_it_says_what_to_push(repo: Any) -> None:
    lacks = (
        git(repo.root, "rev-parse", "origin/staging"),
        git(repo.root, "rev-parse", "origin/master"),
    )
    with pytest.raises(dev.DevError, match="git push origin feature"):
        dev.submit(repo, FakeService(lacks=lacks), git(repo.root, "rev-parse", "HEAD"))


def test_a_commit_on_a_branch_goes_by_sha(repo: Any) -> None:
    svc = FakeService()
    staging = git(repo.root, "rev-parse", "origin/staging")
    dev.submit(repo, svc, staging)
    assert svc.shas == [staging] and not svc.bundles


def test_ota_bench_key_reaches_the_service(repo: Any) -> None:
    svc = FakeService()
    dev.submit(repo, svc, git(repo.root, "rev-parse", "origin/staging"), bench=True)
    dev.submit(repo, svc, git(repo.root, "rev-parse", "HEAD"), bench=True)
    dev.submit(repo, svc, git(repo.root, "rev-parse", "HEAD"))
    assert svc.bench == [True, True, False]


def test_a_failed_build_shows_its_log_tail() -> None:
    svc = FakeService()
    svc.states = ["queued", "failed"]
    with pytest.raises(dev.DevError, match=r"compile error\nfoo\.cpp:1: error"):
        dev.wait_build(svc, "b1")
    assert dev.wait_build(FakeService(), "b2")["version"] == "b220-dev-abcdef01"


# -- the build service's HTTP contract ---------------------------------------------------------


def test_the_build_service_contract_over_http(tmp_path: Path) -> None:
    seen: list[tuple[str, str, str | None, bytes]] = []
    answers = iter(
        [
            (202, {"id": "j", "state": "queued", "sha": "s"}),
            (202, {"id": "b"}),
            (409, {"detail": "prerequisites missing"}),
            (403, {"detail": "untrusted"}),
            (202, {"id": "k"}),
            (202, {"id": "m"}),
        ]
    )
    pkg = io.BytesIO()
    with tarfile.open(fileobj=pkg, mode="w:gz") as tar:
        for name, data in (("manifest.json", b"{}"), ("blinky-things-b9-esp32s3.app.bin", b"AP")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            pass

        def do_GET(self) -> None:
            data = pkg.getvalue()
            seen.append((self.path, "", self.headers["Authorization"], b""))
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(
                (self.path, self.headers["Content-Type"], self.headers["Authorization"], body)
            )
            code, out = next(answers)
            data = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        svc = dev.BuildService(f"http://127.0.0.1:{srv.server_address[1]}", "tok")
        assert svc.submit_sha("a" * 40)["id"] == "j"
        bundle = tmp_path / "x.bundle"
        bundle.write_bytes(b"# v2 git bundle\nBYTES")
        assert svc.submit_bundle(bundle, "a" * 40)["id"] == "b"
        with pytest.raises(dev.BaseMissing):
            svc.submit_bundle(bundle, "a" * 40)
        with pytest.raises(dev.DevError, match="refused the commit"):
            svc.submit_sha("a" * 40)
        svc.submit_sha("a" * 40, bench=True)
        svc.submit_bundle(bundle, "a" * 40, bench=True)
        files = svc.package("j", tmp_path / "pkg")
        assert [f.name for f in files] == ["blinky-things-b9-esp32s3.app.bin", "manifest.json"]
        assert (tmp_path / "pkg" / "blinky-things-b9-esp32s3.app.bin").read_bytes() == b"AP"
    finally:
        srv.shutdown()
    path, ctype, auth, body = seen[0]
    assert path == "/v1/builds" and ctype == "application/json" and auth == "Bearer tok"
    assert json.loads(body) == {"repo": "Jdubz/blinky-firmware", "sha": "a" * 40}
    path, ctype, auth, body = seen[1]
    assert ctype.startswith("multipart/form-data; boundary=")
    assert b'name="sha"\r\n\r\n' + b"a" * 40 in body and b"# v2 git bundle\nBYTES" in body
    assert b"ota_bench_key" not in body
    assert json.loads(seen[4][3]) == {
        "repo": "Jdubz/blinky-firmware",
        "sha": "a" * 40,
        "ota_bench_key": True,
    }
    assert b'name="ota_bench_key"\r\n\r\n1\r\n' in seen[5][3]
    assert seen[6][0] == "/v1/builds/j/package" and seen[6][2] == "Bearer tok"


# -- the box -----------------------------------------------------------------------------------


class Box:
    """The box's server: mode, devices, dev deploy and run jobs."""

    def __init__(self, mode: str = "queue") -> None:
        self.mode: dict[str, Any] = {
            "mode": mode,
            "since": 0.0,
            "note": None,
            "switching": None,
            "waiting": [],
            "preempted": [],
        }
        self.calls: list[tuple[str, str, Any]] = []
        self.reset_refusals = 0
        self.hw: dict[str, Any] = HW_REPORT

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        if path == "/api/box/mode":
            if method == "PUT":
                self.mode.update(mode=body["mode"], note=body["note"], since=1_700_000_000.0)
            return dict(self.mode)
        if path == "/api/devices":
            return [
                {
                    "id": "0123456789ABCDEF",
                    "state": "connected",
                    "platform": "nrf52840",
                    "device_type": "testbox_grid",
                    "version": "b211",
                },
                {"id": "ESP", "state": "connected", "platform": "esp32s3", "device_type": None},
            ]
        if path == "/api/dev/deploy":
            if self.reset_refusals:
                self.reset_refusals -= 1
                raise dev.ServerError(409, "a chip reset 20 s ago", "41")
            return {"job_id": "d1"}
        if path == "/api/fleet/jobs/d1":
            return {
                "status": "complete",
                "progressMessage": "Deploy complete",
                "result": {
                    "status": "ok",
                    "version": "b220-dev-abcdef01",
                    "message": "deployed",
                    "steps": {
                        "flash": {
                            "per_device": {
                                "0123456789AB": {"flash": "ok", "version": "b220-dev-abcdef01"}
                            }
                        }
                    },
                },
            }
        if path == "/api/dev/run":
            return {"job_id": "r1"}
        if path == "/api/dev/hardware-checks":
            return {"job_id": "h1"}
        if path == "/api/test/jobs/h1":
            return {"status": "complete", "result": self.hw}
        if path == "/api/test/jobs/r1":
            return {"status": "complete", "result": RUN_REPORT}
        if path == "/api/work":
            return {"in_flight": []}
        if path == "/api/test/strict-rules":
            return STRICT_STATUS
        raise AssertionError(path)


DEV = "0123456789ABCDEF"
HW_REPORT: dict[str, Any] = {
    "passed": True,
    "rig_error": None,
    "phases": [{"name": "upload", "result": "yes", "seconds": 61.0},
               {"name": "lights", "result": "yes", "seconds": 14.0}],
    "checks": [{"phase": "lights", "name": "walk", "device": DEV, "result": "yes",
                "evidence": "64/64 pixels each lit one region"}],
    "path": "/data/hardware-checks/dev-pass.json",
}  # fmt: skip
RUN_REPORT = {
    "passed": True,
    "checks": [
        {
            "kind": "info",
            "devices": {
                DEV: {
                    "version": "b220-dev-abcdef01",
                    "timers": {"heapPeak": 9, "acfUs": 7185, "onsetUs": 589},
                }
            },
        },
        {
            "kind": "health",
            "minutes": 1.0,
            "devices": {
                DEV: {
                    "stability": {"pass": True, "rebooted": False, "overrun_growth": 0},
                    "windows": [{"t": 1.0, "fps": 150.0, "max_frame_ms": 15}],
                }
            },
        },
        {
            "kind": "validate",
            "tracks": 1,
            "played": 1,
            "results": [
                {
                    "track": "techno",
                    "scores": {DEV[:12]: {"drums": {"drumF": 0.71, "kickR50": 0.9}}},
                }
            ],
        },
    ],
    "final": {DEV: {"no_reboot": {"pass": True}, "alerts": {"pass": True, "lines": []}}},
    "detection_latency": {
        DEV: {  # the full id (the scores carry its first 12 characters)
            "median_ms": 1.2,
            "counted": 1,
            "runs": [{"track": "techno", "offset_ms": 1.2, "counted": True, "why": None}],
        }
    },
    "strict": {
        "rules": [
            {"rule": "frame_time", "mode": "warn", "status": "pass", "worst": 15.0,
             "threshold": 100.0, "unit": "ms", "worst_is": "max", "issues": [49, 23],
             "where": "health", "at": "14:05:31.204", "samples": 15},
            {"rule": "fps", "mode": "warn", "status": "warn", "worst": 52.0, "threshold": 60.0,
             "unit": "fps", "worst_is": "min", "issues": [23], "where": "after techno",
             "at": "14:06:00.000", "samples": 16},
            {"rule": "beat_pace", "mode": "warn", "status": "no data", "worst": None,
             "threshold": 0.03, "unit": "", "worst_is": "max", "issues": []},
        ]
    },
}  # fmt: skip
STRICT_STATUS = {
    "ready_after": 5,
    "readiness": {
        "frame_time": {"mode": "warn", "streak": 5, "ready": True, "broken_by": None},
        "fps": {"mode": "warn", "streak": 0, "ready": False,
                "broken_by": {"version": "b220-dev-abcdef01"}},
    },
}  # fmt: skip


def test_flash_waits_out_the_60_s_rule_once() -> None:
    box = Box("dev")
    box.reset_refusals = 1
    res = dev.flash(box, "b1", [DEV])
    assert res["status"] == "ok"
    assert [c[1] for c in box.calls].count("/api/dev/deploy") == 2


def test_a_switch_waits_for_the_suite_then_dev(no_sleep: list[float]) -> None:
    box = Box()
    states = iter([{"mode": "queue", "switching": {"waiting_for": ["s1"]}}, {"mode": "dev"}])
    box.mode = {"mode": "queue", "switching": {"waiting_for": ["s1"]}}
    original = box.__call__

    def server(method: str, path: str, body: Any = None) -> Any:
        if method == "GET" and path == "/api/box/mode":
            return next(states)
        return original(method, path, body)

    st = dev.wait_dev(server, {"mode": "queue", "switching": {"waiting_for": ["s1"]}})
    assert st["mode"] == "dev" and no_sleep


def test_try_enters_dev_mode_builds_flashes_tests_and_reports(
    repo: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    box, svc = Box("queue"), FakeService()
    args = dev.main.__globals__["argparse"].Namespace(
        ref=None,
        wip=False,
        ota_bench_key=False,
        note=None,
        preempt=False,
        device=None,
        health=1.0,
        tracks="techno",
        pace=False,
        camera=False,
        info=False,
        hw=False,
    )
    assert dev.cmd_try(args, box, svc, repo) == 0
    out = capsys.readouterr().out
    assert "switching it to dev mode" in out and "dev.py mode queue" in out
    put = next(c for c in box.calls if c[0] == "PUT")
    assert put[2]["mode"] == "dev" and put[2]["note"].startswith("dev.py try ")
    deploy = next(c for c in box.calls if c[1] == "/api/dev/deploy")
    assert deploy[2] == {"build_id": "b1", "device_ids": [DEV]}  # configured nRF52840s only
    run = next(c for c in box.calls if c[1] == "/api/dev/run")
    assert [ch["kind"] for ch in run[2]["checks"]] == ["info", "health", "validate"]
    report = out.split("== dev.py try ", 1)[1]
    assert "b220-dev-abcdef01" in report and "flash: ok" in report
    assert "off-chip gate: pass in 61 s" in report
    assert "acfUs=7185, onsetUs=589, heapPeak=9" in report  # the named timers first
    assert "drumF=0.71" in report and "verdict (health + asserts): PASSED" in report
    # Each validated track's detection latency, and the run's median (detection_latency).
    assert "techno 0123456789AB: drumF=0.71, kickR50=0.9, latency +1.2 ms" in report
    assert "detection latency 0123456789AB: median +1.2 ms over 1 of 1 tracks" in report
    assert "box: DEV mode since" in report
    # The strict rules: a warning is shown, never a failure (the verdict above passed).
    assert "⚠ strict rules (non-blocking):" in report
    assert "  fps: WARN (52 fps, after techno, 14:06:00.000, 16 reads), limit ≥ 60 fps" in report
    assert "frame_time: pass (15 ms" in report and "beat_pace: no data, limit ≤ 0.03" in report
    assert "excluded" not in report  # no loop window is ever excluded (blinky-firmware#49)


def test_try_hw_runs_the_hardware_checks_against_the_flashed_version(
    repo: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    box, svc = Box("dev"), FakeService()
    args = dev.main.__globals__["argparse"].Namespace(
        ref=None, wip=False, ota_bench_key=False, note=None, preempt=False, device=None,
        health=None, tracks=None,
        pace=False, camera=False, info=False, hw=True,
    )  # fmt: skip
    assert dev.cmd_try(args, box, svc, repo) == 0
    hw = next(c for c in box.calls if c[1] == "/api/dev/hardware-checks")
    assert hw[2] == {"device_ids": [DEV], "expected_version": "b220-dev-abcdef01"}
    assert not any(c[1] == "/api/dev/run" for c in box.calls)  # nothing else was asked for
    out = capsys.readouterr().out
    assert "phase lights: yes 14 s" in out and "lights/walk 01234567: yes: 64/64" in out
    assert "hardware checks: PASSED" in out
    box.hw = {**HW_REPORT, "passed": False, "rig_error": "preflight: camera: busy"}
    assert dev.cmd_try(args, box, svc, repo) == 1
    assert (
        "RIG ERROR (no verdict on the firmware): preflight: camera: busy" in capsys.readouterr().out
    )


def test_test_hw_passes_its_options(capsys: pytest.CaptureFixture[str]) -> None:
    box = Box("dev")
    rc = dev.main(
        ["test", "--hw", "--phases", "upload,lights", "--lights-brightness", "0", "--regions",
         "/tmp/x.npz"],
        server=box,
    )  # fmt: skip
    assert rc == 0
    hw = next(c for c in box.calls if c[1] == "/api/dev/hardware-checks")
    assert hw[2] == {
        "device_ids": [DEV],
        "phases": ["upload", "lights"],
        "regions": "/tmp/x.npz",
        "lights_brightness": 0,
    }
    assert dev.main(["test"], server=box) == 1  # neither checks nor --hw
    assert "--hw" in capsys.readouterr().out


def test_try_refuses_a_dirty_tree_before_touching_the_box(repo: Any) -> None:
    (repo.root / "c.cpp").write_text("dirty")
    box = Box("queue")
    args = dev.main.__globals__["argparse"].Namespace(
        ref=None,
        wip=False,
        ota_bench_key=False,
        note=None,
        preempt=False,
        device=None,
        health=None,
        tracks=None,
        pace=False,
        camera=False,
        info=False,
        hw=False,
    )
    with pytest.raises(dev.DevError, match="dirty"):
        dev.cmd_try(args, box, FakeService(), repo)
    assert box.calls == []


def test_status_shows_what_waits_behind_dev_mode(capsys: pytest.CaptureFixture[str]) -> None:
    box = Box("dev")
    box.mode["waiting"] = [{"runner": "staging", "sha": "s" * 40, "since": 0.0, "preempted": True}]
    assert dev.main(["status"], server=box) == 0
    out = capsys.readouterr().out
    assert "box: DEV mode since" in out and "waiting behind dev mode: 1" in out
    assert "staging: ssssssssssss" in out and "preempted" in out and "dev.py mode queue" in out
    assert "chip 0123456789ABCDEF testbox_grid (nrf52840): connected, b211" in out
    assert "chip ESP unconfigured (esp32s3): connected" in out
    assert "  frame_time: warn, streak 5/5: READY to block" in out
    assert "  fps: warn, streak 0/5, last warning b220-dev-abcdef01" in out


def test_a_cache_hit_is_done_at_once(
    no_sleep: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    """The live service answers 202 with state done for a commit it has built already."""
    svc = FakeService()
    svc.states = ["done"]
    build_id = dev.started({"id": "b9", "state": "done", "sha": "a" * 40}, "a" * 40)
    rec = dev.wait_build(svc, build_id)
    assert rec["state"] == "done" and not no_sleep
    assert "already built (cache hit)" in capsys.readouterr().out
    with pytest.raises(dev.DevError, match="answered for"):
        dev.started({"id": "b9", "state": "done", "sha": "b" * 40}, "a" * 40)


def test_every_configured_test_chip_is_a_target_the_esp32s3_included(enrol: Any) -> None:
    """dev.py's default chips are the box's test chips of both platforms (each takes its own
    image of the build); an unconfigured, unknown or unenrolled chip is left out."""
    enrol("N", "S", "U", "X")
    listed = [
        {"id": "N", "state": "connected", "platform": "nrf52840", "device_type": "testbox_grid"},
        {"id": "S", "state": "connected", "platform": "esp32s3", "device_type": "testbox_esp32"},
        {"id": "U", "state": "connected", "platform": "esp32s3", "device_type": None},
        {"id": "X", "state": "connected", "platform": "other", "device_type": "t"},
        {"id": "G", "state": "connected", "platform": "esp32s3", "device_type": "fleet_hat"},
    ]
    assert dev.chips(lambda method, path, body=None: listed, None) == ["N", "S"]


def test_flash_otam_sends_the_signed_manifest(tmp_path: Path) -> None:
    box = Box("dev")
    otam = tmp_path / "b9-esp32s3.otam"
    otam.write_bytes(b"\x01" * 152)
    assert dev.flash(box, "b1", [DEV], otam)["status"] == "ok"
    deploy = next(c for c in box.calls if c[1] == "/api/dev/deploy")
    assert deploy[2] == {"build_id": "b1", "device_ids": [DEV], "ota_manifest": "01" * 152}
    otam.write_bytes(b"short")
    with pytest.raises(dev.DevError, match="not a 152-byte OTA manifest"):
        dev.flash(box, "b1", [DEV], otam)


def test_the_camera_review_uses_each_boards_own_region_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every grid on the box has its own region map: the S3's review against the nRF52840's map
    found no LEDs following anything (2026-11-30). One review per map; an unknown board fails."""
    grid, s3 = tmp_path / "grid.npz", tmp_path / "s3.npz"
    grid.write_bytes(b"x")
    s3.write_bytes(b"x")
    monkeypatch.setattr(dev, "CAMERA_REGIONS", {"testbox_grid": grid, "testbox_esp32": s3})
    runs: list[list[str]] = []

    def run(args: list[str], check: bool) -> Any:
        runs.append(args)
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(dev.subprocess, "run", run)

    def server(method: str, path: str, *a: Any, **k: Any) -> Any:
        return [
            {"id": "NRF", "device_type": "testbox_grid"},
            {"id": "S3", "device_type": "testbox_esp32"},
            {"id": "ODD", "device_type": "bench_chip"},
        ]

    assert dev.camera(server, ["NRF", "S3"], ["trance-party"]) == 0
    maps = {a[a.index("--regions") + 1]: a[a.index("--device") + 1] for a in runs}
    assert maps == {str(grid): "NRF", str(s3): "S3"}
    with pytest.raises(dev.DevError, match="no camera region map for ODD"):
        dev.camera(server, ["ODD"], ["trance-party"])


def test_a_named_chip_resolves_by_prefix_as_the_server_does() -> None:
    """The server takes a unique prefix of an id (FleetManager.get_device); dev.py resolves it
    the same way up front, so everything keyed by the full id (scores, region maps) finds it."""
    listed = [{"id": "0123456789ABCDEF"}, {"id": "0123FFFF"}, {"id": "90:70:69:11:F8:10"}]
    assert dev.resolve_ids(listed, ["0123456", "90:70"]) == [
        "0123456789ABCDEF",
        "90:70:69:11:F8:10",
    ]
    assert dev.resolve_ids(listed, ["0123FFFF"]) == ["0123FFFF"]  # exact wins over prefix
    with pytest.raises(dev.DevError, match="matches 2 chips"):
        dev.resolve_ids(listed, ["0123"])
    with pytest.raises(dev.DevError, match="matches no chip"):
        dev.resolve_ids(listed, ["ZZ"])
    box = Box("dev")
    assert dev.chips(box, ["0123"]) == [DEV]


def _try_args(**over: Any) -> Any:
    args = dict(
        ref=None, wip=False, ota_bench_key=False, note=None, preempt=False, device=None,
        health=None, tracks="techno", pace=False, camera=False, info=False, hw=False,
    )  # fmt: skip
    args.update(over)
    return dev.main.__globals__["argparse"].Namespace(**args)


def test_try_camera_with_a_short_id_reviews_the_full_id(
    repo: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    grid = tmp_path / "grid.npz"
    grid.write_bytes(b"x")
    monkeypatch.setattr(dev, "CAMERA_REGIONS", {"testbox_grid": grid})
    runs: list[list[str]] = []
    real = dev.subprocess.run

    def run(args: list[str], **kw: Any) -> Any:
        if str(dev.CAMERA_REVIEW) not in args:
            return real(args, **kw)  # git, for the build
        runs.append(args)
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(dev.subprocess, "run", run)
    box = Box("dev")
    assert dev.cmd_try(_try_args(device=["0123"], camera=True), box, FakeService(), repo) == 0
    deploy = next(c for c in box.calls if c[1] == "/api/dev/deploy")
    assert deploy[2]["device_ids"] == [DEV]
    assert runs and runs[0][runs[0].index("--device") + 1] == DEV
    assert "camera review: done (not a gate)" in capsys.readouterr().out


def test_a_camera_failure_is_a_report_line_never_the_verdict(
    repo: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The camera is a secondary review: a missing region map (or no map for the board) is said
    in the report, and the run's report, box-mode lines and verdict are kept (review of #536)."""
    monkeypatch.setattr(dev, "CAMERA_REGIONS", {"testbox_grid": tmp_path / "missing.npz"})
    box = Box("dev")
    assert dev.cmd_try(_try_args(device=["0123"], camera=True), box, FakeService(), repo) == 0
    out = capsys.readouterr().out
    assert "camera review: not run: no camera region map at" in out
    assert "verdict (health + asserts): PASSED" in out and "box: DEV mode since" in out
    monkeypatch.setattr(dev, "CAMERA_REGIONS", {})
    assert dev.cmd_try(_try_args(camera=True), box, FakeService(), repo) == 0
    assert "camera review: not run: no camera region map for" in capsys.readouterr().out


# -- the GitHub fallback (docs/DEV_LOOP.md, "GitHub fallback") ---------------------------------

SHA = "a" * 40


def gh_run(
    run_id: int, sha: str = SHA, status: str = "completed", conclusion: str | None = None
) -> dict[str, Any]:
    return {
        "id": run_id,
        "display_title": f"Dev build {sha}",
        "status": status,
        "conclusion": conclusion,
        "created_at": f"2026-12-02T00:00:{run_id % 60:02d}Z",
        "html_url": f"https://github.invalid/runs/{run_id}",
    }


class FakeGh:
    """gh for blinky-firmware's dev-build.yml: its runs, their artifacts, dispatches, logs."""

    def __init__(self) -> None:
        self.runs: list[dict[str, Any]] = []
        self.artifacts: dict[int, list[dict[str, Any]]] = {}
        self.dispatched: list[str] = []
        self.dispatch_shows_up = True
        self.log = "Build\tcompile\tfoo.cpp:1: error: 'x' was not declared\n"
        self.down = False

    def __call__(self, *args: str) -> str:
        if self.down:
            raise dev.DevError("gh api -> 1: HTTP 502")
        a = " ".join(args)
        if f"actions/workflows/{dev.GH_WORKFLOW}/runs?event=workflow_dispatch" in a:
            return json.dumps({"workflow_runs": self.runs})
        if args[0] == "api" and a.endswith("/artifacts"):
            run_id = int(a.split("/runs/", 1)[1].split("/", 1)[0])
            return json.dumps({"artifacts": self.artifacts.get(run_id, [])})
        if args[:2] == ("workflow", "run"):
            assert args[2:] == (dev.GH_WORKFLOW, "-R", "Jdubz/blinky-firmware", "-f", args[-1])
            sha = args[-1].removeprefix("sha=")
            self.dispatched.append(sha)
            if self.dispatch_shows_up:
                self.runs.append(gh_run(100 + len(self.runs), sha, status="queued"))
            return ""
        if args[:2] == ("run", "view") and "--log-failed" in args:
            return self.log
        raise AssertionError(args)

    def finish(self, conclusion: str = "success", expired: bool = False) -> None:
        run = self.runs[-1]
        run.update(status="completed", conclusion=conclusion)
        if conclusion == "success":
            name = f"dev-firmware-{run['display_title'].split()[-1]}"
            self.artifacts[run["id"]] = [{"name": name, "expired": expired}]


def test_a_github_build_is_dispatched_tracked_and_done() -> None:
    fake, slept = FakeGh(), []
    gb = dev.GitHubBuilds(fake, slept.append)
    rec = gb.submit_sha(SHA)
    assert fake.dispatched == [SHA] and slept == [5.0]  # waited for the run to show up
    assert rec["id"] == f"gh-{SHA}" and rec["state"] == "queued" and rec["backend"] == "github"
    assert dev.gh_sha(rec["id"]) == SHA and dev.gh_sha("b1") is None
    fake.runs[-1]["status"] = "in_progress"
    assert gb.get(rec["id"])["state"] == "building"
    fake.finish()
    assert gb.get(rec["id"])["state"] == "done"
    # Submitted again (a retest, another pass): the run that has it, no second dispatch.
    assert gb.submit_sha(SHA)["state"] == "done" and fake.dispatched == [SHA]


def test_a_failed_github_build_carries_the_failed_steps_log() -> None:
    fake = FakeGh()
    gb = dev.GitHubBuilds(fake, lambda s: None)
    gb.submit_sha(SHA)
    fake.finish("failure")
    rec = gb.get(f"gh-{SHA}")
    assert rec["state"] == "failed" and "'x' was not declared" in rec["log_tail"]
    assert rec["error"] == "dev-build.yml run failure" and rec["url"].endswith("/runs/100")
    gb.submit_sha(SHA)  # a failed run is dispatched again (a retest)
    assert fake.dispatched == [SHA, SHA]


@pytest.mark.parametrize(
    "setup,why",
    [
        (lambda f: None, "no dev-build.yml run"),
        (lambda f: (f.runs.append(gh_run(7)), f.finish("cancelled")), "cancelled"),
        (lambda f: (f.runs.append(gh_run(7)), f.finish(expired=True)), "expired"),
        (lambda f: (f.runs.append(gh_run(7)), f.finish(), f.artifacts.clear()), "expired"),
    ],
)
def test_a_github_build_that_is_gone_reads_as_404_so_it_is_built_again(
    setup: Any, why: str
) -> None:
    fake = FakeGh()
    setup(fake)
    with pytest.raises(dev.ServiceError, match=why) as e:
        dev.GitHubBuilds(fake, lambda s: None).get(f"gh-{SHA}")
    assert e.value.code == 404


def test_a_github_dispatch_whose_run_never_shows_up_is_an_error_not_a_build() -> None:
    fake, slept = FakeGh(), []
    fake.dispatch_shows_up = False
    with pytest.raises(dev.DevError, match="no run showed up"):
        dev.GitHubBuilds(fake, slept.append).submit_sha(SHA)
    assert len(slept) == dev.GH_DISPATCH_TRIES


def test_github_builds_refuse_bench_builds_and_short_shas() -> None:
    fake = FakeGh()
    gb = dev.GitHubBuilds(fake, lambda s: None)
    with pytest.raises(dev.DevError, match="only on the build service"):
        gb.submit_sha(SHA, bench=True)
    with pytest.raises(dev.DevError, match="full commit sha"):
        gb.submit_sha(SHA[:12])
    assert fake.dispatched == []


class FakeBuildService:
    """BuildService as BoxBuilds sees it: healthy, unreachable, or answering with an error."""

    def __init__(self, health: Exception | None = None, submit: Exception | None = None) -> None:
        self.health, self.submit, self.calls = health, submit, 0
        self.state = "queued"

    def healthz(self) -> None:
        if self.health:
            raise self.health

    def submit_sha(self, sha: str, bench: bool = False) -> dict[str, Any]:
        self.calls += 1
        if self.submit:
            raise self.submit
        return {"id": "b1", "state": self.state, "sha": sha}

    def submit_bundle(self, path: Path, sha: str, bench: bool = False) -> dict[str, Any]:
        return self.submit_sha(sha, bench)

    def get(self, build_id: str) -> dict[str, Any]:
        if self.submit:
            raise self.submit
        return {"id": build_id, "state": self.state, "sha": SHA}


def test_box_builds_use_the_service_while_it_answers() -> None:
    svc, fake = FakeBuildService(), FakeGh()
    bb = dev.BoxBuilds(svc, dev.GitHubBuilds(fake, lambda s: None))  # type: ignore[arg-type]
    assert bb.submit_sha(SHA)["id"] == "b1" and bb.get("b1")["state"] == "queued"
    svc.state = "failed"  # a failed build is the service's verdict: never a GitHub build
    assert bb.get("b1")["state"] == "failed" and fake.dispatched == [] and bb.why is None


@pytest.mark.parametrize(
    "svc,why",
    [
        (None, "build service not configured"),
        (FakeBuildService(health=dev.Unreachable("refused")), "build service unreachable"),
        (FakeBuildService(submit=dev.Unreachable("timed out")), "build service unreachable"),
    ],
)
def test_box_builds_go_to_github_when_the_service_is_unconfigured_or_unreachable(
    svc: Any, why: str
) -> None:
    fake = FakeGh()
    bb = dev.BoxBuilds(svc, dev.GitHubBuilds(fake, lambda s: None))
    rec = bb.submit_sha(SHA)
    assert rec["id"] == f"gh-{SHA}" and rec["why"] == why and fake.dispatched == [SHA]
    fake.finish()
    assert bb.get(rec["id"])["state"] == "done"  # read on GitHub, whatever the service does
    # A build the service had: unreadable now, so the caller builds again (on GitHub).
    with pytest.raises(dev.ServiceError, match=why) as e:
        bb.get("b1")
    assert e.value.code == 404
    with pytest.raises(dev.NeedsPush, match="only pushed commits"):
        bb.submit_bundle(Path("x.bundle"), SHA)
    if svc is not None:
        assert svc.calls <= 1  # down once, down for the pass: never asked again


@pytest.mark.parametrize(
    "error",
    [
        dev.Untrusted("the build service refused the commit (403: not on a branch)"),
        dev.ServiceError("the build service answered 500: boom", 500),
        dev.BaseMissing("the build service lacks the bundle's base"),
    ],
)
def test_an_answer_from_the_service_is_never_a_reason_to_use_github(error: Exception) -> None:
    fake = FakeGh()
    bb = dev.BoxBuilds(FakeBuildService(submit=error), dev.GitHubBuilds(fake, lambda s: None))  # type: ignore[arg-type]
    with pytest.raises(type(error)):
        bb.submit_sha(SHA)
    assert fake.dispatched == [] and bb.why is None


def test_the_service_unreachable_over_http_is_unreachable_and_its_health_is_asked(
    tmp_path: Path,
) -> None:
    import socket

    with socket.socket() as s:  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    svc = dev.BuildService(f"http://127.0.0.1:{port}", "tok")
    with pytest.raises(dev.Unreachable):
        svc.healthz()
    with pytest.raises(dev.Unreachable):
        svc.submit_sha(SHA)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            pass

        def do_GET(self) -> None:
            self.send_response(200 if self.path == "/v1/healthz" else 404)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        dev.BuildService(f"http://127.0.0.1:{srv.server_address[1]}", "tok").healthz()
        with pytest.raises(dev.ServiceError) as e:  # an HTTP answer: not Unreachable
            dev.BuildService(f"http://127.0.0.1:{srv.server_address[1]}", "tok").get("nope")
        assert not isinstance(e.value, dev.Unreachable) and e.value.code == 404
    finally:
        srv.shutdown()


def test_an_unpushed_commit_with_the_service_down_says_to_push(repo: Any) -> None:
    bb = dev.BoxBuilds(None, dev.GitHubBuilds(FakeGh(), lambda s: None))
    with pytest.raises(
        dev.DevError, match=r"only pushed commits: push the commit \(git push origin feature\)"
    ):
        dev.submit(repo, bb, repo.rev("HEAD"))


def test_a_pushed_commit_with_the_service_down_builds_on_github(
    repo: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeGh()
    bb = dev.BoxBuilds(None, dev.GitHubBuilds(fake, lambda s: None))
    sha = repo.rev("origin/staging")
    rec = dev.submit(repo, bb, sha)
    assert fake.dispatched == [sha] and dev.started(rec, sha) == f"gh-{sha}"
    assert "built on GitHub: build service not configured" in capsys.readouterr().out
    fake.finish()
    assert dev.wait_build(bb, f"gh-{sha}")["state"] == "done"


def test_the_service_dropping_mid_build_rebuilds_a_pushed_commit_on_github(repo: Any) -> None:
    svc, fake = FakeBuildService(), FakeGh()
    bb = dev.BoxBuilds(svc, dev.GitHubBuilds(fake, lambda s: None))  # type: ignore[arg-type]
    sha = repo.rev("origin/staging")
    rec = dev.submit(repo, bb, sha)
    assert rec["id"] == "b1"  # accepted by the service ...
    svc.submit = dev.Unreachable("timed out")  # ... which then stops answering
    fake.runs.append(gh_run(100, sha, status="queued"))
    fake.finish()
    rec, done = dev.submitted_build(repo, bb, rec, sha)
    assert done["id"] == f"gh-{sha}" and done["state"] == "done"
    assert rec["why"] == "build service unreachable"


@pytest.mark.parametrize(
    "bench,pushed,why", [(True, True, "ota-bench-key"), (False, False, "push")]
)
def test_the_service_dropping_mid_build_keeps_githubs_limits(
    repo: Any, bench: bool, pushed: bool, why: str
) -> None:
    svc, fake = FakeBuildService(), FakeGh()
    bb = dev.BoxBuilds(svc, dev.GitHubBuilds(fake, lambda s: None))  # type: ignore[arg-type]
    sha = repo.rev("origin/staging" if pushed else "HEAD")
    rec = dev.submit(repo, bb, sha, bench)
    svc.submit = dev.Unreachable("timed out")
    with pytest.raises(dev.DevError, match=why):
        dev.submitted_build(repo, bb, rec, sha, bench)
    assert fake.dispatched == []


def test_the_push_hint_pushes_the_commit_unless_it_is_the_branch_tip(repo: Any) -> None:
    head = repo.rev("HEAD")
    assert dev.push_hint(repo, head) == "git push origin feature"
    older = repo.rev("HEAD~1")
    assert dev.push_hint(repo, older) == f"git push origin {older}:refs/heads/dev/{older[:8]}"


def test_flash_sends_a_github_build_by_its_sha() -> None:
    box = Box("dev")
    assert dev.flash(box, f"gh-{SHA}", [DEV])["status"] == "ok"
    deploy = next(c for c in box.calls if c[1] == "/api/dev/deploy")
    assert deploy[2] == {"sha": SHA, "device_ids": [DEV]}


TRY_ARGS = dict(
    ref=None, wip=False, ota_bench_key=False, note=None, preempt=False, device=None,
    health=None, tracks=None, pace=False, camera=False, info=False, hw=False,
)  # fmt: skip


def test_try_refuses_a_build_that_failed_the_offchip_gate(
    repo: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    box, svc = Box("dev"), FakeService()
    svc.gate = {
        "status": "fail",
        "seconds": 58.0,
        "failed": [
            {"name": "qemu esp32s3", "detail": "[QEMU] FAIL: boot 1: panic: Guru Meditation"}
        ],
    }
    args = dev.main.__globals__["argparse"].Namespace(**TRY_ARGS)
    with pytest.raises(dev.DevError) as e:
        dev.cmd_try(args, box, svc, repo)
    assert "failed the off-chip gate in 58 s: not flashing" in str(e.value)
    assert "  qemu esp32s3:\n    [QEMU] FAIL: boot 1: panic: Guru Meditation" in str(e.value)
    assert not any(c[1] == "/api/dev/deploy" for c in box.calls)  # nothing reached a chip


@pytest.mark.parametrize(
    ("gate", "said"),
    [
        (None, "off-chip gate: NOT RUN (no verdict on this build: built before the gate)"),
        ({"status": "absent"}, "off-chip gate: NOT RUN (this commit has no tests/offchip/gate.py)"),
        ({"status": "error", "seconds": 3}, "off-chip gate: NOT RUN (it could not run"),
        (
            {"status": "unavailable"},
            "NOT RUN (the build service's worker image has no off-chip tools)",
        ),
    ],
)
def test_try_flashes_when_the_gate_did_not_run_and_says_so(
    repo: Any, capsys: pytest.CaptureFixture[str], gate: Any, said: str
) -> None:
    box, svc = Box("dev"), FakeService()
    svc.gate = gate
    args = dev.main.__globals__["argparse"].Namespace(**TRY_ARGS)
    assert dev.cmd_try(args, box, svc, repo) == 0
    assert any(c[1] == "/api/dev/deploy" for c in box.calls)
    assert said in capsys.readouterr().out.split("== dev.py try ", 1)[1]


def test_github_builds_carry_the_gate_in_their_run() -> None:
    assert dev.gate_line({"id": "gh-" + "a" * 40}).startswith("off-chip gate: passed")


def test_flash_refuses_a_build_that_failed_the_offchip_gate(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    svc = FakeService()
    svc.states = ["done"]
    svc.gate = {"status": "fail", "seconds": 1.0, "failed": [{"name": "vchip", "detail": "x"}]}
    monkeypatch.setattr(dev, "box_builds", lambda: svc)
    box = Box("dev")
    assert dev.main(["flash", "b9"], server=box) == 1
    assert "failed the off-chip gate" in capsys.readouterr().out
    assert not any(c[1] == "/api/dev/deploy" for c in box.calls)
    svc.gate = {"status": "pass", "seconds": 1.0, "failed": []}
    assert dev.main(["flash", "b9"], server=box) == 0
