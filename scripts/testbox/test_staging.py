"""The test box's staging runner (staging.py, #349): one pass from staging head to report."""

from __future__ import annotations

import base64
import importlib.util
import json
import subprocess
import sys
import urllib.error
from pathlib import Path
from typing import Any

import pytest

_spec = importlib.util.spec_from_file_location("staging", Path(__file__).with_name("staging.py"))
assert _spec and _spec.loader
staging = importlib.util.module_from_spec(_spec)
sys.modules["staging"] = staging
_spec.loader.exec_module(staging)

SHA = "s" * 40
TESTED = "t" * 40  # the staging commit master was last merged from (master's second parent)
FP_A, FP_B = "sha256:" + "a" * 64, "sha256:" + "b" * 64
PR_HEAD = "h" * 40  # the last commit of PR #12, the one that merged SHA into staging


def verdict(head: str, headline: str) -> dict[str, Any]:
    """The review workflow's sha-stamped verdict comment (scripts/post-review-verdict.sh)."""
    body = f"## Claude review — {head}\n\n{headline}\n\ndetails"
    return {"user": {"login": "github-actions[bot]"}, "body": body}


def fp_status(description: str, state: str = "success") -> dict[str, Any]:
    return {"context": staging.FINGERPRINT_CONTEXT, "state": state, "description": description}


HAT = {"id": "C04C56F9", "state": "connected", "platform": "nrf52840", "device_type": "porkpie_hat"}
LAMP = {"id": "AAAA", "state": "connected", "platform": "nrf52840", "device_type": "lamp"}


class GitHub:
    """gh as a fake: answers for one staging commit, records what was posted."""

    def __init__(
        self,
        artifact: bool = True,
        runs: list[dict[str, Any]] | None = None,
        changed: list[str] | None = None,
        paths: list[str] | None = None,
        no_path_list: bool = False,
        unfingerprinted: list[str] | None = None,
        fingerprints: dict[str, list[dict[str, Any]]] | None = None,
        master_parents: list[str] | None = None,
    ) -> None:
        self.artifact, self.runs = artifact, runs or []
        # Push validations on staging, newest first: what each build run was triggered by.
        self.validations: list[dict[str, Any]] = []
        # What staging changed since master, and the firmware's path list at the head
        # (no_path_list: the file isn't there). By default a firmware change, so the suite runs.
        self.changed = ["blinky-things/audio/AudioTracker.cpp"] if changed is None else changed
        self.paths = ["blinky-things/", "scripts/build.sh"] if paths is None else paths
        self.no_path_list = no_path_list
        self.unfingerprinted = ["bootloader/"] if unfingerprinted is None else unfingerprinted
        # Each commit's statuses, newest first. By default the head's image differs from
        # master's, so the suite runs.
        self.fingerprints = (
            {SHA: [fp_status(FP_A)], TESTED: [fp_status(FP_B)]}
            if fingerprints is None
            else fingerprints
        )
        self.master_parents = ["p" * 40, TESTED] if master_parents is None else master_parents
        self.fail_fingerprints = False
        self.fail_merge = False
        self.statuses: list[tuple[str, str]] = []
        self.quality: list[tuple[str, str]] = []  # QUALITY_CONTEXT statuses
        self.comments: list[list[str]] = []  # [pr, body], updated in place by a PATCH
        # Each commit's tree: by default the head's isn't its PR head's (no confirmation).
        self.trees: dict[str, str] = {SHA: "tree-s", PR_HEAD: "tree-h"}
        self.calls: list[tuple[str, ...]] = []
        self.open_promotion: list[dict[str, Any]] = []
        # Whether master already has SHA (a promotion merged after staging moved on).
        self.on_master = False
        # Comments on PR #12: by default a clean review of its last commit.
        self.pr_comments: list[dict[str, Any]] = [verdict(PR_HEAD, "No issues found. Checked.")]
        self.fail_reviews = False
        # blinky_time issues: (title, url); fail_search makes the title search fail.
        self.issues: list[tuple[str, str]] = []
        self.fail_search = False

    def __call__(self, *args: str, stdin: str | None = None) -> str:
        self.calls.append(args)
        a = " ".join(args)
        if "search/issues" in a:
            if self.fail_search:
                raise RuntimeError("gh api search/issues -> 1: HTTP 503")
            return "".join(json.dumps({"title": t, "url": u}) + "\n" for t, u in self.issues)
        if f"repos/{staging.TOOLING_REPO}/issues" in a and "-X POST" in a:
            url = f"https://github.com/{staging.TOOLING_REPO}/issues/{500 + len(self.issues)}"
            self.issues.append((json.loads(stdin or "{}")["title"], url))
            return json.dumps({"html_url": url})
        if a.startswith(f"api repos/{staging.GH_REPO}/branches/staging"):
            return json.dumps({"commit": {"sha": SHA}})
        if "actions/artifacts?name=staging-firmware-" + SHA in a:
            arts = [{"expired": False}] if self.artifact else []
            return json.dumps({"artifacts": arts})
        if f"contents/{staging.FIRMWARE_PATHS}?ref={SHA}" in a:
            if self.no_path_list:
                raise RuntimeError("gh api repos/... -> 1: HTTP 404: Not Found")
            spec = {"paths": self.paths, "unfingerprinted": self.unfingerprinted}
            raw = json.dumps(spec).encode()
            return json.dumps({"content": base64.b64encode(raw).decode()})
        if args[:2] == ("api", "--paginate") and f"compare/master...{SHA}" in a:
            return SHA + "\n"
        if args[:2] == ("api", "--paginate") and "issues/12/comments" in a and "first:" in a:
            return "".join(
                json.dumps({"id": i, "url": f"u{i}", "first": body.split("\n")[0]}) + "\n"
                for i, (_, body) in enumerate(self.comments)
            )
        if "--input" in args and stdin is not None:
            body = json.loads(stdin)["body"]
            if "-X PATCH" in a:
                i = int(a.split("/issues/comments/", 1)[1].split()[0])
                self.comments[i][1] = body
                return json.dumps({"html_url": f"u{i}"})
            n = a.split("/issues/", 1)[1].split("/", 1)[0]
            self.comments.append([n, body])
            return json.dumps({"html_url": f"u{len(self.comments) - 1}"})
        if "/git/commits/" in a:
            sha = a.rsplit("/", 1)[1]
            return json.dumps({"tree": {"sha": self.trees.get(sha, "tree-" + sha[:4])}})
        if args[:2] == ("api", "--paginate") and "issues/12/comments" in a:
            if self.fail_reviews:
                raise subprocess.TimeoutExpired(["gh", *args], 120)
            return "".join(json.dumps(c) + "\n" for c in self.pr_comments)
        if f"compare/master...{SHA}" in a:
            return json.dumps(
                {
                    "merge_base_commit": {"sha": "m" * 40},
                    "files": [{"filename": f} for f in self.changed],
                    "ahead_by": 0 if self.on_master else 1,
                }
            )
        if "/statuses?per_page=" in a:
            if self.fail_fingerprints:
                raise RuntimeError("gh api repos/... -> 1: HTTP 502: Bad Gateway")
            sha = a.split("/commits/", 1)[1].split("/", 1)[0]
            return json.dumps(self.fingerprints.get(sha, []))
        if a.endswith(f"repos/{staging.GH_REPO}/commits/master"):
            return json.dumps({"parents": [{"sha": p} for p in self.master_parents]})
        if f"actions/runs?head_sha={SHA}" in a:
            return json.dumps({"workflow_runs": self.runs})
        if "actions/workflows/pr-validation.yml/runs?branch=staging&event=push" in a:
            return json.dumps({"workflow_runs": self.validations})
        if f"statuses/{SHA}" in a:
            st = dict(x.split("=", 1) for x in args if "=" in x and not x.startswith("repos"))
            if st["context"] == staging.QUALITY_CONTEXT:
                self.quality.append((st["state"], st["description"]))
                return "{}"
            assert st["context"] == staging.HARDWARE_CONTEXT
            self.statuses.append((st["state"], st["description"]))
            return "{}"
        if f"commits/{SHA}/pulls" in a:
            return json.dumps(
                [
                    {
                        "number": 12,
                        "merged_at": "x",
                        "base": {"ref": "staging"},
                        "head": {"sha": PR_HEAD},
                        "title": "Fix the tracker",
                    }
                ]
            )
        if args[:2] == ("pr", "comment"):
            self.comments.append((args[2], args[-1]))
            return f"https://github.com/{staging.GH_REPO}/pull/{args[2]}#issuecomment-1\n"
        if args[:2] == ("pr", "list"):
            return json.dumps(self.open_promotion)
        if args[:2] == ("pr", "create"):
            return f"https://github.com/{staging.GH_REPO}/pull/77\n"
        if args[:2] == ("pr", "merge"):
            if self.fail_merge:
                raise RuntimeError("gh pr merge -> 1: GraphQL: something went wrong")
            return ""
        raise AssertionError(args)


class Server:
    """blinky-server as a fake: job-1 is the hardware checks, job-2 the quality suite."""

    def __init__(
        self,
        devices: list[dict[str, Any]],
        job: dict[str, Any] | Exception,
        quality: dict[str, Any] | None = None,
    ) -> None:
        self.devices, self.job = devices, job
        self.quality_job = quality or {"status": "running", "progressMessage": "validation"}
        self.submitted: list[Any] = []  # hardware checks
        self.quality: list[Any] = []  # quality suites
        # The box's mode (GET /api/box/mode) and what the runner reports as waiting.
        self.mode: dict[str, Any] = {"mode": "queue", "since": 0.0, "waiting": [], "preempted": []}
        self.queue: list[list[dict[str, Any]]] = []
        # GET /api/test/strict-rules: each rule's readiness (an Exception: unreadable).
        self.strict: dict[str, Any] | Exception = {"ready_after": 5, "readiness": {}}

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        if path == "/api/devices":
            return self.devices
        if method == "GET" and path == "/api/test/strict-rules":
            if isinstance(self.strict, Exception):
                raise self.strict
            return self.strict
        if method == "GET" and path == "/api/box/mode":
            if isinstance(self.mode, Exception):
                raise self.mode
            return self.mode
        if method == "PUT" and path == "/api/box/queue/staging":
            self.queue.append(body["waiting"])
            return {}
        if method == "POST" and path == "/api/test/hardware-checks":
            self.submitted.append(body)
            return {"job_id": "job-1"}
        if method == "POST" and path == "/api/test/staging":
            self.quality.append(body)
            return {"job_id": "job-2"}
        if path == "/api/test/jobs/job-1":
            if isinstance(self.job, Exception):
                raise self.job
            return self.job
        if path == "/api/test/jobs/job-2":
            return self.quality_job
        raise AssertionError(path)


@pytest.fixture(autouse=True)
def state_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(staging, "STATE", tmp_path / "staging.json")
    return tmp_path / "staging.json"


@pytest.fixture(autouse=True)
def chips_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The box's box_chips.json: one chip by default (the box's real one never reaches a test)."""
    monkeypatch.setattr(staging, "CHIPS_FILE", tmp_path / "box_chips.json")
    (tmp_path / "box_chips.json").write_text(json.dumps({HAT["id"]: "testbox_grid"}))
    return tmp_path / "box_chips.json"


@pytest.fixture(autouse=True)
def no_proposals(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The stable proposals (proposals.py, test_proposals.py) run when the runner is idle; these
    tests are about the staging head, so an idle pass only records that it would propose."""
    calls: list[str] = []
    monkeypatch.setattr(staging, "propose", lambda gh_, server, state: calls.append("propose"))
    return calls


GOOD_REPORT = {
    "sha": SHA,
    "passed": True,
    "version": "b216-dev-ssssssss",
    "devices": ["C04C56F9"],
    "deploy": {"pass": True},
    "health": {"C04C56F9": {"fps": {"pass": True, "min": 120.0}, "alerts": []}},
    "music": {"C04C56F9": {"music": {"pass": True}, "beatpace": {"pass": True}, "alerts": []}},
    "validation": {
        "pass": True,
        "tracks": 1,
        "played": 1,
        "results": [{"track": "t", "scores": {"C04C56F9": {"drums": {"kickR50": 0.8}}}}],
    },
    "final": {
        "C04C56F9": {
            "version": {"pass": True},
            "alerts": {"pass": True, "lines": []},
            "timing": {"onsetUs": 700},
        }
    },
}


CHIP = "C04C56F9"
HW_GOOD: dict[str, Any] = {
    "kind": "hardware-checks",
    "sha": SHA,
    "passed": True,
    "rig_error": None,
    "version": "b216-dev-ssssssss",
    "devices": [CHIP],
    "plan": ["upload", "lights", "audio", "response", "interfaces"],
    "phases": [
        {"name": p, "result": "yes", "seconds": 10.0}
        for p in ("upload", "lights", "audio", "response", "interfaces")
    ],
    "checks": [
        {"phase": "upload", "name": "version", "device": CHIP, "result": "yes", "evidence": "b216"},
        {"phase": "lights", "name": "walk", "device": CHIP, "result": "yes", "evidence": "64/64"},
        {"phase": "interfaces", "name": "ble scan", "device": CHIP, "result": "not applicable",
         "evidence": "no adapter"},
    ],
}  # fmt: skip
HW_BAD = {
    **HW_GOOD,
    "passed": False,
    "phases": [
        {"name": "upload", "result": "yes", "seconds": 80.0},
        {"name": "lights", "result": "no", "seconds": 14.0},
    ],
    "checks": [
        {"phase": "lights", "name": "walk", "device": CHIP, "result": "no", "evidence": "64 dead"}
    ],
}
HW_RIG = {**HW_GOOD, "passed": False, "rig_error": "lights: camera: no region map", "phases": []}


def test_a_built_head_is_submitted_for_the_enrolled_chips_only(chips_file: Path) -> None:
    """A device plugged into the box that isn't in box_chips.json is never tested, configured or
    not, and one that isn't connected is never waited for (the hat, 2026-12-30)."""
    chips_file.write_text(json.dumps({HAT["id"]: "grid", LAMP["id"]: "lamp"}))
    guest = {**HAT, "id": "GUEST", "device_type": "fleet_hat"}
    bare = {**HAT, "id": "Y", "device_type": None}
    gone = {**guest, "id": "GONE", "state": "disconnected"}
    g, srv = GitHub(), Server([HAT, guest, LAMP, bare, gone], {})
    state = staging.run_once(g, srv)
    assert srv.submitted == [
        {
            "sha": SHA,
            "device_ids": ["C04C56F9", "AAAA"],
            "source": "staging",
            "runner": "staging",
        }
    ]
    assert state["running"]["job"] == "job-1" and state["running"]["kind"] == "hw"
    assert g.statuses[-1] == ("pending", "hardware checks on 2 test device(s)")


def test_a_running_suite_is_left_alone() -> None:
    g, srv = GitHub(), Server([HAT], {"status": "running", "progressMessage": "health"})
    staging.run_once(g, srv)
    staging.run_once(g, srv)
    assert len(srv.submitted) == 1 and [s[0] for s in g.statuses] == ["pending"]


def test_a_pass_reports_promotes_then_runs_the_quality_suite() -> None:
    g, srv = GitHub(), Server([HAT], {"status": "complete", "result": HW_GOOD})
    staging.run_once(g, srv)
    state = staging.run_once(g, srv)
    assert state["reported"] == SHA and state["hw_passed"] == SHA and "running" not in state
    assert g.statuses[-1] == (
        "success",
        "hardware checks passed: upload, lights, audio, response, interfaces",
    )
    (pr, text) = g.comments[0]
    assert pr == "12" and text.startswith(staging.REPORT_HEADER + SHA)
    assert text.index("### Hardware checks (blocking)") < text.index("### Quality suite")
    assert "| lights | walk | ✅ yes | 64/64 |" in text and "| n/a |" in text
    assert "lights ✅ 10 s" in text and staging.QUALITY_PENDING in text
    merge = (
        "pr",
        "merge",
        "77",
        "--repo",
        staging.GH_REPO,
        "--merge",
        "--auto",
        "--match-head-commit",
        SHA,
    )
    assert merge in g.calls
    assert srv.quality == []  # the checks' pass only promotes; the suite is the next pass
    # Waiting for the box: reported, but never "ready" (PR heads don't wait for it).
    assert srv.queue[-1] == [
        {
            "sha": SHA,
            "since": state["quality_since"],
            "what": "staging quality suite (non-blocking)",
        }
    ]
    state = staging.run_once(g, srv)
    assert srv.quality == [
        {"sha": SHA, "device_ids": ["C04C56F9"], "track_dir": str(staging.LINK / staging.CORPUS)}
    ]
    assert state["running"]["kind"] == "quality"
    srv.quality_job = {"status": "complete", "result": {**GOOD_REPORT, "corpus": "c" * 40}}
    state = staging.run_once(g, srv)
    assert state["quality_done"] == SHA and "running" not in state
    assert len(g.comments) == 1  # the same comment, updated
    text = g.comments[0][1]
    assert "| lights | walk | ✅ yes |" in text and "corpus `cccccccccccc`" in text
    assert "onsetUs" in text and "0.8" in text
    assert g.quality == [
        (
            "success",
            "non-blocking: drumF None, kickR50 0.8, snareR50 None over 1/1 tracks; health ok",
        )
    ]
    # Settled: the next pass does nothing.
    staging.run_once(g, srv)
    assert len(srv.submitted) == 1 and len(srv.quality) == 1 and len(g.comments) == 1


def test_the_quality_suite_never_posts_a_failure() -> None:
    g, srv = GitHub(), Server([HAT], {"status": "complete", "result": HW_GOOD})
    for _ in range(3):
        staging.run_once(g, srv)
    srv.quality_job = {"status": "complete", "result": {**GOOD_REPORT, "passed": False}}
    staging.run_once(g, srv)
    assert g.quality[-1][0] == "success" and "health/asserts: see report" in g.quality[-1][1]
    assert "some don't" in g.comments[0][1] and g.statuses[-1][0] == "success"
    # A suite that crashed: still a success saying so, never red.
    state = json.loads(staging.STATE.read_text())
    state.pop("quality_done")
    staging.save_state(state)
    srv.quality_job = {"status": "error", "error": "boom"}
    staging.run_once(g, srv)
    staging.run_once(g, srv)
    assert g.quality[-1] == ("success", "non-blocking: the suite didn't complete (see the report)")
    assert "Didn't complete (error: boom)" in g.comments[0][1]


def test_the_quality_suite_yields_to_a_ready_pr_head() -> None:
    import time

    g, srv = GitHub(), Server([HAT], {"status": "complete", "result": HW_GOOD})
    staging.run_once(g, srv)
    staging.run_once(g, srv)
    now = time.time()
    pr = {"runner": "pr", "sha": "p" * 40, "since": now + 999, "ready": True, "reported_at": now}
    srv.mode["waiting"] = [pr]  # newer than the staging head, and still it goes first
    staging.run_once(g, srv)
    assert srv.quality == []
    srv.mode["waiting"] = []
    staging.run_once(g, srv)
    assert len(srv.quality) == 1


def test_a_pass_on_a_head_master_already_has_promotes_nothing_and_does_not_crash() -> None:
    """2026-12-09: promotion #427 merged after staging moved on, so master already had the new
    head. Asking GitHub for a PR then failed ("No commits between master and staging") on every
    pass, the unit crash-looped for 9 h and BlinkyBoxNotTesting fired. Nothing to promote is a
    pass, and the quality suite still runs."""
    g, srv = GitHub(), Server([HAT], {"status": "complete", "result": HW_GOOD})
    g.on_master = True
    staging.run_once(g, srv)
    state = staging.run_once(g, srv)
    assert state["reported"] == SHA and state["hw_passed"] == SHA
    assert g.statuses[-1][0] == "success"
    assert not [c for c in g.calls if c[:2] in (("pr", "create"), ("pr", "merge"))]


def test_a_skipped_head_master_already_has_promotes_nothing() -> None:
    g, srv = GitHub(changed=["docs/RELEASE_PROCESS.md"]), Server([HAT], {})
    g.on_master = True
    state = staging.run_once(g, srv)
    assert state["reported"] == SHA and not srv.submitted
    assert not [c for c in g.calls if c[:2] in (("pr", "create"), ("pr", "merge"))]


def test_a_pass_on_a_superseded_head_is_reported_but_not_promoted() -> None:
    """Staging moved on while the suite ran: the tested commit gets its status, the new head
    its own run; nothing untested reaches the PR to master (#351 review)."""
    g, srv = GitHub(), Server([HAT], {"status": "complete", "result": HW_GOOD})
    staging.run_once(g, srv)
    newer = "n" * 40
    real = g.__call__

    def moved(*args: str, stdin: str | None = None) -> str:
        if " ".join(args).startswith(f"api repos/{staging.GH_REPO}/branches/staging"):
            return json.dumps({"commit": {"sha": newer}})
        return real(*args, stdin=stdin)

    state = staging.run_once(moved, srv)
    assert g.statuses[-1][0] == "success" and state["reported"] == SHA
    assert not any(c[:2] in (("pr", "create"), ("pr", "merge")) for c in g.calls)


def test_a_failed_check_fails_the_status_and_promotes_nothing() -> None:
    g, srv = GitHub(), Server([HAT], {"status": "complete", "result": HW_BAD})
    staging.run_once(g, srv)
    state = staging.run_once(g, srv)
    assert g.statuses[-1] == ("failure", "hardware checks FAILED at lights: walk (64 dead)")
    assert "**FAILED** at lights: walk" in g.comments[0][1]
    assert staging.QUALITY_NOT_RUN in g.comments[0][1]
    assert not any(c[:2] in (("pr", "create"), ("pr", "merge")) for c in g.calls)
    staging.run_once(g, srv)
    assert state["reported"] == SHA and srv.quality == []  # no quality suite on a failure


@pytest.mark.parametrize(
    "job",
    [
        {"status": "complete", "result": HW_RIG},
        {"status": "error", "error": "Traceback: boom"},
        {"status": "cancelled", "error": None},  # cancelled by hand, not by dev mode
        urllib.error.HTTPError("u", 404, "not found", None, None),  # type: ignore[arg-type]
    ],
)
def test_a_rig_error_or_a_lost_job_stays_pending_and_is_retried(job: Any) -> None:
    g, srv = GitHub(), Server([HAT], job)
    staging.run_once(g, srv)
    state = staging.run_once(g, srv)
    assert g.statuses[-1][0] == "pending" and g.statuses[-1][1].startswith("rig error: ")
    assert g.statuses[-1][1].endswith(", retrying")
    assert "reported" not in state and state["rig"]["n"] == 1
    assert not any(st == "failure" for st, _ in g.statuses)
    assert "RIG ERROR, no verdict" in g.comments[0][1]
    # Backing off: the next pass first (passes are 2 minutes apart), then longer.
    staging.run_once(g, srv)
    assert len(srv.submitted) == 1
    state["rig"]["retry_at"] = 0.0
    staging.save_state(state)
    srv.job = {"status": "running", "progressMessage": "lights"}
    assert staging.run_once(g, srv)["running"]["sha"] == SHA and len(srv.submitted) == 2


def test_rig_backoff_doubles_to_its_cap() -> None:
    assert staging.rig_backoff(1) == 120 and staging.rig_backoff(2) == 240
    assert staging.rig_backoff(20) == staging.RIG_BACKOFF_MAX_S


# -- the merged commit confirmed from its PR head (no red commit in the history) ---------------


def pr_status(state: str, description: str) -> dict[str, Any]:
    return {"context": staging.PR_CONTEXT, "state": state, "description": description,
            "target_url": "https://x/pull/12#c1"}  # fmt: skip


def test_a_head_with_its_pr_heads_tree_is_confirmed_without_a_run() -> None:
    g, srv = GitHub(), Server([HAT], {})
    g.trees[PR_HEAD] = g.trees[SHA]
    g.fingerprints[PR_HEAD] = [pr_status("success", "hardware checks passed: upload, lights")]
    state = staging.run_once(g, srv)
    assert srv.submitted == []
    assert g.statuses == [
        ("success", f"hardware checks passed before merge as PR #12 head {PR_HEAD[:8]} (same tree)")
    ]
    assert state["reported"] == state["hw_passed"] == SHA
    assert "**PASSED before merge** as PR #12" in g.comments[0][1]
    assert any(c[:2] == ("pr", "merge") for c in g.calls)
    staging.run_once(g, srv)  # then the quality suite
    assert len(srv.quality) == 1


@pytest.mark.parametrize(
    ("same_tree", "statuses"),
    [
        (False, [pr_status("success", "hardware checks passed: upload")]),  # another tree
        (True, []),  # never checked
        (True, [pr_status("success", "superseded by abcdef12 before its hardware test")]),
        (True, [pr_status("success", "no firmware change: hardware test skipped")]),
        (True, [pr_status("success", "fork PR: not hardware-tested before merge")]),
        (True, [pr_status("failure", "hardware checks FAILED at lights")]),
        # Only the newest counts: a pass behind a newer pending is no pass.
        (True, [pr_status("pending", "rig error: x, retrying"), pr_status("success", "hardware checks passed")]),
    ],
)  # fmt: skip
def test_anything_short_of_a_passing_pr_head_with_the_same_tree_is_checked_here(
    same_tree: bool, statuses: list[dict[str, Any]]
) -> None:
    g, srv = GitHub(), Server([HAT], {})
    if same_tree:
        g.trees[PR_HEAD] = g.trees[SHA]
    g.fingerprints[PR_HEAD] = statuses
    staging.run_once(g, srv)
    assert len(srv.submitted) == 1


def test_an_unbuilt_head_waits_and_a_failed_build_fails() -> None:
    g, srv = GitHub(artifact=False), Server([HAT], {})
    staging.run_once(g, srv)
    staging.run_once(g, srv)
    assert g.statuses == [("pending", "waiting for the staging build")] and not srv.submitted
    # A failed build run listed under the head: the build of an earlier commit, whose
    # validation passed after the head was pushed (a workflow_run's head_sha is the tip).
    g.runs = [
        {
            "path": ".github/workflows/staging-build.yml",
            "status": "completed",
            "conclusion": "failure",
            "event": "workflow_run",
            "created_at": "2026-12-08T10:05:01Z",
        }
    ]
    g.validations = [
        {"head_sha": "a" * 40, "conclusion": "success", "updated_at": "2026-12-08T10:05:00Z"},
        {"head_sha": SHA, "conclusion": "success", "updated_at": "2026-12-08T10:04:00Z"},
        {"head_sha": "b" * 40, "conclusion": "failure", "updated_at": "2026-12-08T10:05:00Z"},
    ]
    state = staging.run_once(g, srv)
    assert g.statuses == [("pending", "waiting for the staging build")] and not srv.submitted
    assert "reported" not in state
    # The head's own build failed: the run started on the head's validation.
    g.runs[0]["created_at"] = "2026-12-08T10:04:02Z"
    state = staging.run_once(g, srv)
    assert g.statuses[-1][0] == "failure" and state["reported"] == SHA and not srv.submitted


def test_no_test_device_waits_without_reporting(chips_file: Path) -> None:
    # Nothing is enrolled: a configured, connected device is still not a test chip.
    chips_file.unlink()
    g, srv = GitHub(), Server([HAT], {})
    state = staging.run_once(g, srv)
    staging.run_once(g, srv)
    assert "running" not in state and "reported" not in state and not srv.submitted
    assert g.statuses == [("pending", "no test device connected to the box")]  # posted once


class Refusing(Server):
    def __init__(self, code: int) -> None:
        super().__init__([HAT], {})
        self.code = code

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        if method == "POST":
            import io

            raise urllib.error.HTTPError(
                path,
                self.code,
                "x",
                {},
                io.BytesIO(b'{"detail": "not test devices"}'),  # type: ignore[arg-type]
            )
        return super().__call__(method, path, body)


@pytest.mark.parametrize("code", [400, 403, 422])
def test_refused_hardware_checks_are_a_failure_not_a_retry(code: int) -> None:
    g = GitHub()
    state = staging.run_once(g, Refusing(code))
    assert state["reported"] == SHA and g.statuses[-1][0] == "failure"
    assert "not test devices" in g.statuses[-1][1]


@pytest.mark.parametrize("code", [409, 429, 500, 502, 503])
def test_a_busy_or_failing_server_is_retried(code: int) -> None:
    g = GitHub()
    state = staging.run_once(g, Refusing(code))
    assert "reported" not in state and not g.statuses


def test_alert_lines_are_in_the_report() -> None:
    bad = {**GOOD_REPORT, "passed": False}
    bad["final"] = {
        "C04C56F9": {"alerts": {"pass": False, "lines": ["[FALLBACK] x"]}, "timing": None}
    }
    text = "\n".join(staging.quality_lines(bad))
    assert "| alerts | ❌ |" in text and "C04C56F9 [FALLBACK] x" in text


def test_a_deploy_failure_renders_its_step() -> None:
    text = "\n".join(
        staging.quality_lines(
            {
                "sha": SHA,
                "passed": False,
                "devices": ["C04C56F9"],
                "deploy": {"pass": False, "failed_step": "targets", "message": "not test devices"},
            }
        )
    )
    assert "`targets`" in text and "not test devices" in text


# -- no firmware change, no hardware test (the owner, 2026-11-05) -----------------------------


def test_a_head_with_no_firmware_change_is_promoted_without_a_run() -> None:
    g = GitHub(changed=[".github/workflows/pr-validation.yml", "docs/RELEASE_PROCESS.md"])
    srv = Server([HAT], {})
    state = staging.run_once(g, srv)
    assert srv.submitted == []
    assert g.statuses == [
        ("success", "no firmware change since master mmmmmmmmmmmm: hardware test skipped")
    ]
    assert state["reported"] == SHA
    assert ("pr", "create") in [c[:2] for c in g.calls]
    merge = next(c for c in g.calls if c[:2] == ("pr", "merge"))
    assert merge[-2:] == ("--match-head-commit", SHA)
    # Reported: the next pass does nothing.
    g.calls.clear()
    staging.run_once(g, srv)
    assert [c for c in g.calls if c[0] == "pr"] == []


# -- same firmware image, no hardware test (Firmware fingerprint) ------------------------------


def test_a_head_with_masters_image_is_promoted_without_a_run() -> None:
    """A firmware path changed (a comment in blinky-things/), but the image didn't."""
    g = GitHub(fingerprints={SHA: [fp_status(FP_A)], TESTED: [fp_status(FP_A)]})
    srv = Server([HAT], {})
    state = staging.run_once(g, srv)
    assert srv.submitted == []
    assert g.statuses == [
        ("success", "same firmware image as master's (sha256:aaaaaaaaaaaa): hardware test skipped")
    ]
    assert state["reported"] == SHA
    assert ("pr", "merge") in [c[:2] for c in g.calls]


def test_the_image_is_only_compared_once_the_head_is_built() -> None:
    g = GitHub(artifact=False, fingerprints={SHA: [fp_status(FP_A)], TESTED: [fp_status(FP_A)]})
    staging.run_once(g, Server([HAT], {}))
    assert g.statuses == [("pending", "waiting for the staging build")]
    assert not any("/statuses?per_page=" in " ".join(c) for c in g.calls)


@pytest.mark.parametrize(
    "fingerprints, master_parents",
    [
        ({SHA: [fp_status(FP_A)], TESTED: [fp_status(FP_B)]}, None),  # a different image
        ({TESTED: [fp_status(FP_A)]}, None),  # the head has none (built before fingerprints)
        ({SHA: [fp_status(FP_A)]}, None),  # master's tested commit has none
        ({SHA: [fp_status(FP_A)], TESTED: [fp_status(FP_A)]}, [TESTED]),  # master not a merge
        # Only the newest status counts, and only a successful one: an older match behind a
        # newer different, failed or pending fingerprint is not a match.
        ({SHA: [fp_status(FP_B), fp_status(FP_A)], TESTED: [fp_status(FP_A)]}, None),
        ({SHA: [fp_status(FP_A, "error"), fp_status(FP_A)], TESTED: [fp_status(FP_A)]}, None),
        ({SHA: [fp_status(FP_A, "pending"), fp_status(FP_A)], TESTED: [fp_status(FP_A)]}, None),
        # A malformed fingerprint matches nothing, not even itself.
        ({SHA: [fp_status("sha256:")], TESTED: [fp_status("sha256:")]}, None),
        ({SHA: [fp_status("sha256:garbage")], TESTED: [fp_status("sha256:garbage")]}, None),
        ({SHA: [fp_status("sha256:" + "A" * 64)], TESTED: [fp_status("sha256:" + "A" * 64)]}, None),
    ],
)
def test_anything_short_of_the_same_image_gets_the_suite(
    fingerprints: dict[str, list[dict[str, Any]]], master_parents: list[str] | None
) -> None:
    g = GitHub(fingerprints=fingerprints, master_parents=master_parents)
    srv = Server([HAT], {})
    staging.run_once(g, srv)
    assert len(srv.submitted) == 1
    assert not any(c[:2] == ("pr", "create") for c in g.calls)


def test_a_change_the_fingerprint_cant_see_gets_the_suite() -> None:
    """A bootloader change leaves the app image alone; equal fingerprints don't vouch for it."""
    g = GitHub(
        changed=["bootloader/README.md", "blinky-things/x.h"],
        paths=["blinky-things/", "bootloader/"],
        fingerprints={SHA: [fp_status(FP_A)], TESTED: [fp_status(FP_A)]},
    )
    srv = Server([HAT], {})
    staging.run_once(g, srv)
    assert len(srv.submitted) == 1
    assert not any("/statuses?per_page=" in " ".join(c) for c in g.calls)


def test_unreadable_fingerprints_get_the_suite() -> None:
    g = GitHub(fingerprints={SHA: [fp_status(FP_A)], TESTED: [fp_status(FP_A)]})
    g.fail_fingerprints = True
    srv = Server([HAT], {})
    staging.run_once(g, srv)
    assert len(srv.submitted) == 1


@pytest.mark.parametrize(
    "changed",
    [
        ["docs/x.md", "blinky-things/generators/Fire.cpp"],  # a directory prefix
        ["scripts/build.sh"],  # an exact path
    ],
)
def test_a_firmware_change_gets_the_suite(changed: list[str]) -> None:
    g, srv = GitHub(changed=changed), Server([HAT], {})
    staging.run_once(g, srv)
    assert len(srv.submitted) == 1
    assert not any(s == "success" for s, _ in g.statuses)


def test_a_rename_out_of_the_firmware_counts_as_a_change() -> None:
    g = GitHub(changed=["docs/old.cpp"])
    real = g.__call__

    def call(*args: str, stdin: str | None = None) -> str:
        out = real(*args, stdin=stdin)
        if "compare/master..." in " ".join(args):
            d = json.loads(out)
            d["files"] = [
                {"filename": "docs/old.cpp", "previous_filename": "blinky-things/old.cpp"}
            ]
            return json.dumps(d)
        return out

    srv = Server([HAT], {})
    staging.run_once(call, srv)
    assert len(srv.submitted) == 1


@pytest.mark.parametrize(
    "gh_kwargs",
    [
        {"changed": ["docs/x.md"], "no_path_list": True},  # no list at that commit
        {"changed": ["docs/x.md"], "paths": []},  # an empty list
        {"changed": [f"docs/{i}.md" for i in range(300)]},  # GitHub truncated the compare
    ],
)
def test_anything_that_cant_be_judged_gets_the_suite(gh_kwargs: dict[str, Any]) -> None:
    g, srv = GitHub(**gh_kwargs), Server([HAT], {})
    staging.run_once(g, srv)
    assert len(srv.submitted) == 1


def test_a_skipped_head_whose_promotion_fails_is_retried() -> None:
    g, srv = GitHub(changed=["docs/x.md"]), Server([HAT], {})
    g.fail_merge = True
    with pytest.raises(RuntimeError):
        staging.run_once(g, srv)
    assert staging.load_state().get("reported") != SHA
    g.fail_merge = False
    state = staging.run_once(g, srv)
    assert state["reported"] == SHA
    assert srv.submitted == []


# -- review verdicts (informational) ----------------------------------------------------------


def test_the_report_and_the_promotion_list_each_prs_review_verdict() -> None:
    g, srv = GitHub(), Server([HAT], {"status": "complete", "result": HW_GOOD})
    staging.run_once(g, srv)
    staging.run_once(g, srv)
    report = g.comments[0][1]
    assert staging.REVIEWS_HEADER in report
    assert "- ✅ #12: review clean (Fix the tracker)" in report
    create = next(c for c in g.calls if c[:2] == ("pr", "create"))
    assert "- ✅ #12: review clean" in create[create.index("--body") + 1]


def test_a_flagged_review_is_shown_but_does_not_block_the_promotion() -> None:
    g, srv = GitHub(), Server([HAT], {"status": "complete", "result": HW_GOOD})
    g.pr_comments = [
        verdict("o" * 40, "No issues found."),  # an older commit's clean review doesn't count
        verdict(PR_HEAD, "Found 1 issue: off-by-one in the picker."),
    ]
    staging.run_once(g, srv)
    state = staging.run_once(g, srv)
    assert "- ⚠️ #12: review of hhhhhhhhhhhh: Found 1 issue" in g.comments[0][1]
    assert g.statuses[-1][0] == "success" and state["reported"] == SHA
    assert any(c[:2] == ("pr", "merge") for c in g.calls)  # promoted anyway


def test_a_missing_verdict_is_shown_as_such() -> None:
    g, srv = GitHub(), Server([HAT], {"status": "complete", "result": HW_GOOD})
    g.pr_comments = []
    staging.run_once(g, srv)
    staging.run_once(g, srv)
    assert "- ⚠️ #12: no review verdict for hhhhhhhhhhhh" in g.comments[0][1]


def test_a_stalled_review_lookup_is_a_note_not_a_failure() -> None:
    # gh's 120 s timeout raises TimeoutExpired, not RuntimeError: still only a note.
    g, srv = GitHub(), Server([HAT], {"status": "complete", "result": HW_GOOD})
    g.fail_reviews = True
    staging.run_once(g, srv)
    state = staging.run_once(g, srv)
    assert f"{staging.REVIEWS_HEADER} couldn't read them" in g.comments[0][1]
    assert g.statuses[-1][0] == "success" and state["reported"] == SHA


def test_the_report_links_its_archived_copy_through_the_box() -> None:
    text = staging._archive_line({**GOOD_REPORT, "artifact": "inputs/abc/s.json"})
    assert "`inputs/abc/s.json`" in text
    assert "`/api/spark/artifacts/inputs/abc/s.json`" in text
    # The comment goes on a public repo: never the box's address (no URL at all).
    assert "://" not in text
    assert staging._archive_line(GOOD_REPORT) == ""


def test_the_scorers_lag_evidence_is_counted_in_the_report() -> None:
    rep = json.loads(json.dumps(GOOD_REPORT))
    rep["validation"]["results"] = [
        {"track": "a", "scores": {CHIP: {"drums": {"lagSource": "ESTIMATED", "lagAmbiguous": True}}}},
        {"track": "b", "scores": {CHIP: {"drums": {"lagSource": "FALLBACK", "lagAmbiguous": False}}}},
    ]  # fmt: skip
    assert "Scorer lag: 1 ESTIMATED, 1 FALLBACK; 1 ambiguous" in "\n".join(
        staging.quality_lines(rep)
    )


# -- the box's dev mode (docs/DEV_LOOP.md) -----------------------------------------------------


def dev_mode(srv: Server, since: float = 1_700_000_000.0, others: int = 0) -> None:
    waiting = [{"runner": "pr", "sha": "x" * 40, "since": since} for _ in range(others)]
    srv.mode = {"mode": "dev", "since": since, "waiting": waiting, "preempted": []}


def test_dev_mode_holds_a_head_with_a_pending_status_once() -> None:
    import time

    g, srv = GitHub(), Server([HAT], {})
    dev_mode(srv, others=2)
    state = staging.run_once(g, srv)
    staging.run_once(g, srv)
    when = time.strftime("%H:%M", time.localtime(1_700_000_000.0))
    assert not srv.submitted and "running" not in state and "reported" not in state
    assert g.statuses == [("pending", f"queued: box in dev mode since {when} (3 waiting)")]
    # Reported to the server as waiting, with the time it started waiting, every pass.
    assert [w[0]["sha"] for w in srv.queue] == [SHA, SHA]
    assert srv.queue[0][0]["since"] == srv.queue[1][0]["since"] == state["queued"]["since"]


def test_a_switch_still_waiting_for_its_suite_holds_too() -> None:
    g, srv = GitHub(), Server([HAT], {})
    srv.mode = {"mode": "queue", "switching": {"to": "dev"}, "waiting": [], "preempted": []}
    staging.run_once(g, srv)
    assert not srv.submitted
    assert g.statuses == [("pending", "queued: box switching to dev mode (1 waiting)")]


def test_back_in_queue_mode_the_held_head_is_submitted_and_the_queue_cleared() -> None:
    g, srv = GitHub(), Server([HAT], {})
    dev_mode(srv)
    staging.run_once(g, srv)
    srv.mode = {"mode": "queue", "since": 0.0, "waiting": [], "preempted": []}
    state = staging.run_once(g, srv)
    assert len(srv.submitted) == 1 and state["running"]["sha"] == SHA and "queued" not in state
    assert srv.queue[-1] == []
    assert g.statuses[-1] == ("pending", "hardware checks on 1 test device(s)")


def test_it_takes_turns_with_the_pr_queue_oldest_ready_item_first() -> None:
    """Queue mode: a ready head is reported as waiting; a PR head that is ready and has waited
    longer goes first (while the PR runner still reports), then this one."""
    import time

    g, srv = GitHub(), Server([HAT], {})
    now = time.time()
    pr = {"runner": "pr", "sha": "p" * 40, "since": now - 600, "ready": True, "reported_at": now}
    srv.mode["waiting"] = [pr]
    state = staging.run_once(g, srv)
    assert not srv.submitted and state["queued"]["ready"] and "reported" not in state
    assert srv.queue[-1] == [
        {"sha": SHA, "since": state["queued"]["since"], "what": "staging head", "ready": True}
    ]
    assert g.statuses == []  # waiting for a turn says nothing on GitHub
    srv.mode["waiting"] = [{**pr, "since": now + 600}]  # a newer one: this head goes first
    state = staging.run_once(g, srv)
    assert len(srv.submitted) == 1 and state["running"]["sha"] == SHA and srv.queue[-1] == []


def test_a_stopped_pr_runner_never_blocks_staging() -> None:
    import time

    g, srv = GitHub(), Server([HAT], {})
    old = {"runner": "pr", "sha": "p" * 40, "since": 1.0, "ready": True}
    srv.mode["waiting"] = [{**old, "reported_at": time.time() - 3600}]
    assert staging.run_once(g, srv)["running"]["sha"] == SHA


def test_a_busy_box_keeps_the_head_waiting_with_its_first_time() -> None:
    g, srv = GitHub(), Refusing(409)
    first = staging.run_once(g, srv)["queued"]["since"]
    assert staging.run_once(g, srv)["queued"]["since"] == first
    assert srv.queue[-1][0]["since"] == first


def test_a_head_settled_while_held_leaves_the_queue() -> None:
    """Held in dev mode, then superseded by a head with no firmware change: skipped and
    promoted (no hardware), and nothing of this runner waits any more."""
    g, srv = GitHub(), Server([HAT], {})
    dev_mode(srv)
    staging.run_once(g, srv)
    g.changed = ["docs/x.md"]
    state = staging.run_once(g, srv)
    assert state["reported"] == SHA and srv.queue[-1] == [] and not srv.submitted


def test_a_suite_preempted_by_dev_mode_is_queued_again_not_failed() -> None:
    g, srv = GitHub(), Server([HAT], {"status": "cancelled", "error": None})
    staging.run_once(g, srv)  # submitted
    dev_mode(srv)
    srv.mode["preempted"] = [{"job": "job-1", "sha": SHA, "at": 1_700_000_100.0}]
    state = staging.run_once(g, srv)
    assert "running" not in state and "reported" not in state
    assert state["queued"]["since"] == 1_700_000_100.0
    assert srv.queue[-1][0]["preempted"] is True
    assert all(st != "failure" for st, _ in g.statuses) and not g.comments
    assert g.statuses[-1][1].startswith("queued: box in dev mode since")
    # Back in queue mode, the same head is tested again.
    srv.mode = {"mode": "queue", "since": 0.0, "waiting": [], "preempted": []}
    srv.job = {"status": "running", "progressMessage": "health"}
    state = staging.run_once(g, srv)
    assert len(srv.submitted) == 2 and state["running"]["sha"] == SHA


def test_a_server_without_modes_is_queue_mode() -> None:
    g, srv = GitHub(), Server([HAT], {})
    srv.mode = urllib.error.HTTPError("u", 404, "not found", None, None)  # type: ignore[assignment,arg-type]
    staging.run_once(g, srv)
    assert len(srv.submitted) == 1


def test_an_unreadable_mode_is_a_retry_never_a_verdict() -> None:
    g, srv = GitHub(), Server([HAT], {})
    srv.mode = urllib.error.HTTPError("u", 500, "boom", None, None)  # type: ignore[assignment,arg-type]
    state = staging.run_once(g, srv)
    assert not srv.submitted and "reported" not in state and not g.statuses


def test_a_cancelled_suite_with_an_unreadable_mode_is_a_retry_not_a_failure() -> None:
    """Review: preempted or cancelled by hand can't be told apart without the mode."""
    g, srv = GitHub(), Server([HAT], {"status": "cancelled", "error": None})
    staging.run_once(g, srv)  # submitted
    srv.mode = urllib.error.HTTPError("u", 503, "draining", None, None)  # type: ignore[assignment,arg-type]
    state = staging.run_once(g, srv)
    assert state["running"]["job"] == "job-1" and "reported" not in state
    assert all(st != "failure" for st, _ in g.statuses) and not g.comments


# -- retest and dry run ------------------------------------------------------------------------


def test_retest_forgets_the_heads_verdict() -> None:
    g, srv = GitHub(), Server([HAT], {"status": "complete", "result": HW_BAD})
    staging.run_once(g, srv)
    staging.run_once(g, srv)
    assert staging.load_state()["reported"] == SHA
    assert "forgotten" in staging.retest(g)
    assert "reported" not in staging.load_state()
    srv.job = {"status": "running", "progressMessage": "upload"}
    assert staging.run_once(g, srv)["running"]["sha"] == SHA and len(srv.submitted) == 2
    assert "running now" in staging.retest(g)


def test_a_dry_run_posts_and_submits_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    g, srv = GitHub(), Server([HAT], {})
    g.trees[PR_HEAD] = g.trees[SHA]
    g.fingerprints[PR_HEAD] = [pr_status("success", "hardware checks passed: upload")]
    state = staging._pass(staging.dry_gh(g), staging.dry_server(srv))
    assert g.statuses == [] and g.comments == [] and srv.submitted == []
    assert not any(c[:2] in (("pr", "create"), ("pr", "merge")) for c in g.calls)
    out = capsys.readouterr().out
    assert "DRY RUN would: gh api -X POST" in out and "same tree" in out
    assert state["reported"] == SHA  # what the pass would have recorded


# -- the strict rules (non-blocking warnings; readiness) ------------------------------------------

STRICT_ROWS = [
    {"rule": "frame_time", "mode": "warn", "status": "pass", "worst": 18.0, "threshold": 100.0,
     "unit": "ms", "worst_is": "max", "issues": [49, 23], "where": "upload",
     "at": "14:05:31.204", "samples": 14},
    {"rule": "fps", "mode": "warn", "status": "warn", "worst": 52.0, "threshold": 60.0,
     "unit": "fps", "worst_is": "min", "issues": [23], "where": "after the response stream",
     "at": "14:07:00.000", "samples": 18},
    {"rule": "overrun_growth", "mode": "warn", "status": "warn", "worst": 3.0, "threshold": 0.0,
     "unit": "", "worst_is": "max", "issues": [49, 23], "samples": 18},
]  # fmt: skip


def test_strict_warnings_never_change_the_status_only_its_description() -> None:
    report = {**HW_GOOD, "strict": {"rules": STRICT_ROWS}}
    st, desc = staging.hw_status(report)
    assert st == "success" and desc.startswith(staging.HW_PASSED)  # staging still matches on it
    assert desc.endswith(" · 2 strict warnings")
    assert staging.hw_status({**HW_BAD, "strict": {"rules": STRICT_ROWS}})[0] == "failure"
    text = "\n".join(staging.hw_lines(report))
    assert "**⚠ strict rules (non-blocking)**" in text
    assert (
        "| fps | ⚠️ warn | 52 fps | after the response stream, 14:07:00.000, 18 reads | ≥ 60 fps |"
        in text
    )
    assert "| frame_time | ✅ pass | 18 ms |" in text and "blinky-firmware#49" in text
    assert "excluded" not in text  # no loop window is ever excluded (blinky-firmware#49)


def test_the_hardware_report_shows_each_chips_serial_counters() -> None:
    """blinky-firmware#317's counters, recorded at the audio phase's start and the run's end; a
    chip on older firmware (or a run that stopped before the read) is n/a, never a failure."""
    at = {"flaps": 2, "disconnects": 1, "dropped": 1520, "dropped_lines": 12, "ms": 80000}
    report = {
        **HW_GOOD,
        "serial": {
            "87DE9B58AAAA": {"audio_start": at, "end": {**at, "flaps": 5}},
            "S3S3S3S3BBBB": {"audio_start": None, "end": None},
            "C0C0C0C0CCCC": {"audio_start": at, "end": {"error": "TimeoutError: no reply"}},
        },
    }
    text = "\n".join(staging.hw_lines(report))
    assert "Serial link counters since boot (blinky-firmware#317" in text
    assert (
        "- 87DE9B58: audio start flaps 2, disconnects 1, dropped 1520 B / 12 lines; "
        "end flaps 5, disconnects 1, dropped 1520 B / 12 lines" in text
    )
    assert "- S3S3S3S3: n/a (not reported)" in text
    assert "end not read (TimeoutError: no reply)" in text
    assert "Serial link" not in "\n".join(staging.hw_lines(HW_GOOD))  # no record, no section


def test_the_quality_status_says_how_many_strict_rules_warned() -> None:
    report = {**GOOD_REPORT, "strict": {"rules": STRICT_ROWS[1:2]}}
    assert staging.quality_summary(report).endswith("health ok · 1 strict warning")
    assert "**⚠ strict rules (non-blocking)**" in "\n".join(staging.quality_lines(report))


def test_a_blocking_rule_that_fails_in_the_quality_suite_is_said_in_its_status() -> None:
    """The quality status stays success, but a block-mode rule the suite measured failing is
    named in its description, not left to read as "health/asserts: see report"."""
    failed = {**STRICT_ROWS[1], "mode": "block", "status": "fail"}
    report = {**GOOD_REPORT, "passed": False, "strict": {"rules": [failed, STRICT_ROWS[2]]}}
    desc = staging.quality_summary(report)
    assert desc.startswith("non-blocking:")
    assert desc.endswith(" · fps fails (blocking) · 1 strict warning")


def ready(streak: int, mode: str = "warn") -> dict[str, Any]:
    runs = [{"source": "quality", "version": f"b{n}", "status": "pass", "worst": 18.0}
            for n in range(streak)]  # fmt: skip
    return {
        "mode": mode,
        "streak": streak,
        "ready": streak >= 5,
        "builds": [{"build": f"{n:040d}", "runs": [r]} for n, r in enumerate(runs)],
        "broken_by": None,
    }


def finished_quality(g: GitHub, srv: Server) -> None:
    """Run the head to a finished quality suite."""
    srv.quality_job = {"status": "complete", "result": GOOD_REPORT}
    for _ in range(4):
        staging.run_once(g, srv)


def test_a_ready_rule_is_reported_and_gets_one_issue_ever() -> None:
    g, srv = GitHub(), Server([HAT], {"status": "complete", "result": HW_GOOD})
    srv.strict = {"ready_after": 5, "readiness": {"frame_time": ready(5), "fps": ready(2)}}
    finished_quality(g, srv)
    text = g.comments[0][1]
    assert (
        "Strict rule readiness (builds passed in a row, 5 to be ready): `frame_time` 5, `fps` 2"
        in text
    )
    assert (
        "**Strict rule `frame_time` has passed on 5 consecutive builds: ready to block** "
        f"(https://github.com/{staging.TOOLING_REPO}/issues/500)" in text
    )
    assert "`fps` has passed" not in text
    ((title, _),) = g.issues
    assert title == "Ready to enable strict rule: frame_time"
    # Never a second one: not from the state, nor after the state is lost (the title search).
    state = json.loads(staging.STATE.read_text())
    assert state["strict_issues"] == {"frame_time": g.issues[0][1]}
    state.pop("quality_done")
    staging.save_state(state)
    staging.run_once(g, srv)
    staging.run_once(g, srv)
    state = json.loads(staging.STATE.read_text())
    state.pop("quality_done")
    state.pop("strict_issues")
    staging.save_state(state)
    staging.run_once(g, srv)
    staging.run_once(g, srv)
    assert len(g.issues) == 1
    assert json.loads(staging.STATE.read_text())["strict_issues"]["frame_time"] == g.issues[0][1]


def test_the_issue_carries_the_evidence_and_leaves_the_switch_to_the_owner() -> None:
    body = staging.ready_issue_body("frame_time", ready(5), 5)
    assert "passed on the last 5 distinct firmware builds" in body
    assert body.count("| quality | 18.0 |") == 5
    assert "never automatic" in body and "`testing/strict_rules.py`" in body


def test_no_issue_without_knowing_none_exists_and_none_for_a_blocking_rule() -> None:
    g, srv = GitHub(), Server([HAT], {"status": "complete", "result": HW_GOOD})
    g.fail_search = True
    srv.strict = {"ready_after": 5, "readiness": {"frame_time": ready(5), "fps": ready(6, "block")}}
    finished_quality(g, srv)
    assert g.issues == []
    assert not json.loads(staging.STATE.read_text()).get("strict_issues")  # asked again next time
    text = g.comments[0][1]
    assert "`frame_time` has passed on 5 consecutive builds: ready to block**." in text
    assert "`fps` has passed" not in text  # already blocking: nothing to propose


def test_unreadable_readiness_is_left_out_not_guessed() -> None:
    g, srv = GitHub(), Server([HAT], {"status": "complete", "result": HW_GOOD})
    srv.strict = urllib.error.URLError("refused")
    finished_quality(g, srv)
    assert "readiness" not in g.comments[0][1] and g.issues == []
    assert g.quality[-1][0] == "success"


def test_a_head_confirmed_by_tree_is_its_pr_heads_build_for_readiness() -> None:
    g, srv = GitHub(), Server([HAT], {})
    g.trees[PR_HEAD] = g.trees[SHA]
    g.fingerprints[PR_HEAD] = [pr_status("success", "hardware checks passed: upload, lights")]
    staging.run_once(g, srv)
    staging.run_once(g, srv)
    assert srv.quality[0]["build_of"] == PR_HEAD


LATENCY = {
    CHIP: {
        "median_ms": 0.6,
        "counted": 2,
        "runs": [
            {"track": "techno", "offset_ms": 2.0, "counted": True, "why": None},
            {"track": "trance", "offset_ms": -0.8, "counted": True, "why": None},
            {"track": "dubstep", "offset_ms": 57.2, "counted": False,
             "why": "kickR50 0.25 < 0.5: too few kicks detected for the music's check"},
        ],
    }
}  # fmt: skip
LATENCY_ROW = {
    "rule": "detection_latency", "mode": "warn", "status": "pass", "worst": 0.6,
    "threshold": 10.0, "unit": "ms", "worst_is": "abs", "issues": [],
    "where": "median of 2 of 3 tracks", "samples": 2, "device": CHIP,
    "left_out": [{"track": "dubstep", "offset_ms": 57.2,
                  "why": "kickR50 0.25 < 0.5: too few kicks detected for the music's check"}],
}  # fmt: skip


def test_the_quality_report_shows_the_detection_latency_per_device_and_track() -> None:
    report = {**GOOD_REPORT, "detection_latency": LATENCY, "strict": {"rules": [LATENCY_ROW]}}
    text = "\n".join(staging.quality_lines(report))
    assert f"- {CHIP}: median **+0.6 ms** over 2 of 3 tracks" in text
    assert f"| {CHIP} | techno | +2.0 ms | ✅ |" in text
    assert f"| {CHIP} | dubstep | +57.2 ms | no: kickR50 0.25 < 0.5:" in text
    # The strict rule: a band around the calibration, the signed median, the track left out.
    assert "| detection_latency | ✅ pass | +0.6 ms | median of 2 of 3 tracks" in text
    assert "| ±10 ms |" in text
    assert "- detection_latency: dubstep (+57.2 ms) left out: kickR50 0.25 < 0.5" in text
    # No latency (an old report, or a run that scored nothing): no section.
    assert "Detection latency" not in "\n".join(staging.quality_lines(GOOD_REPORT))


def test_the_report_says_where_a_late_frame_slot_happened_and_why() -> None:
    row = {
        "rule": "frames_late", "mode": "block", "status": "fail", "worst": 1.0, "threshold": 0.0,
        "unit": "", "worst_is": "max", "issues": [], "where": "upload to interfaces",
        "samples": 10, "device": CHIP,
        "rises": [{
            "late": 1, "after": "lights", "before": "lights, after the walk",
            "at": "15:24:01.200-15:24:28.900", "by": {"not staged": 1},
            "last": {"why": "not staged", "render_us": 3120, "render_peak_us": 4100,
                     "lead_us": 5200},
            "serial": {"waits": 2, "stalls": 0, "wait_max_ms": 12, "high_water": 8192},
            "clock": {"past_slot_wakes": 1, "wait_timeouts": 0, "render_max_ever_us": 5444,
                      "render_max_ever_rose": 0, "lead_us": 9166, "update_max_us": 21000,
                      "frame_max_us": 2900},
        }],
    }  # fmt: skip
    strict = {"rules": [row], "devices": {CHIP: [row]}}
    text = "\n".join(staging.strict.md_lines(strict))
    assert (
        f"- frames_late +1 ({CHIP[:8]}) between lights and lights, after the walk "
        "(15:24:01.200-15:24:28.900): not staged 1; at the last late slot: not staged, render "
        "3120 us (peak 4100 us), lead 5200 us; serial waits +2, stalls +0 (wait max 12 ms, "
        "high water 8192 B since boot); clock: past-slot wakes +1, wait timeouts +0, longest "
        "render 5444 us since boot (+0), lead 9166 us; audio update max 21000 us, frame max "
        "2900 us"
    ) in text
    # No rise: no line.
    quiet = {**row, "status": "pass", "worst": 0.0, "rises": []}
    assert "between" not in "\n".join(
        staging.strict.md_lines({"rules": [quiet], "devices": {CHIP: [quiet]}})
    )


def test_an_idle_pass_runs_the_stable_proposals_and_a_busy_one_doesnt(
    no_proposals: list[str],
) -> None:
    g, srv = GitHub(), Server([HAT], {"status": "running"})
    staging.save_state({"reported": SHA, "hw_passed": SHA})  # its quality suite is due
    staging._pass(g, srv)
    assert no_proposals == []
    staging.save_state({"reported": SHA, "hw_passed": SHA, "quality_done": SHA})
    staging._pass(g, srv)
    assert no_proposals == ["propose"]  # nothing of its own to run


# -- the ESP32-S3 counts like the nRF52840 (docs/TEST_BOX.md, "ESP32-S3 flash and recovery") --

S3 = {
    "id": "02:00:5E:10:00:01",
    "state": "connected",
    "platform": "esp32s3",
    "device_type": "testbox_esp32",
}
S3_FAIL = {
    **HW_GOOD,
    "passed": False,
    "devices": [CHIP, S3["id"]],
    "phases": [{"name": "upload", "result": "no", "seconds": 40.0}],
    "checks": [
        {"phase": "upload", "name": "flash", "device": CHIP, "result": "yes", "evidence": "ok"},
        {"phase": "upload", "name": "flash", "device": S3["id"], "result": "no",
         "evidence": "deploy failed at flash: esptool: timeout"},
    ],
}  # fmt: skip


@pytest.fixture
def both_chips(chips_file: Path) -> None:
    chips_file.write_text(json.dumps({CHIP: "testbox_grid", S3["id"]: "testbox_esp32"}))


@pytest.mark.usefixtures("both_chips")
def test_both_chips_run_in_one_run_and_both_count() -> None:
    """One run for both chips (one stimulus, both streams captured), both judged: the S3 is in
    the status's count."""
    g, srv = GitHub(), Server([HAT, S3], {})
    staging.run_once(g, srv)
    assert srv.submitted == [
        {"sha": SHA, "device_ids": ["C04C56F9", S3["id"]], "source": "staging", "runner": "staging"}
    ]
    assert g.statuses[-1] == ("pending", "hardware checks on 2 test device(s)")


@pytest.mark.usefixtures("both_chips")
def test_a_test_chip_not_connected_holds_the_run_then_fails_it() -> None:
    """An enrolled chip that isn't connected never lets the run go ahead on the other alone:
    a pending status while it waits MISSING_WAIT_S, then a failure naming it."""
    gone = {**S3, "state": "disconnected"}
    g, srv = GitHub(), Server([HAT, gone], {})
    state = staging.run_once(g, srv)
    assert srv.submitted == [] and "reported" not in state
    assert g.statuses[-1] == (
        "pending",
        "waiting for testbox_esp32 (esp32s3, disconnected) to connect",
    )
    staging.run_once(g, srv)  # still within the wait: nothing new
    assert len(g.statuses) == 1 and srv.submitted == []
    state = staging.load_state()
    state["missing"]["missing_since"] -= staging.MISSING_WAIT_S + 60
    staging.save_state(state)
    state = staging.run_once(g, srv)
    assert srv.submitted == [] and state["reported"] == SHA and "missing" not in state
    st, desc = g.statuses[-1]
    assert st == "failure" and desc.startswith("test chip not connected after 3 min, not tested:")
    assert "testbox_esp32 (esp32s3, disconnected)" in desc and "--retest" in g.comments[-1][1]
    assert staging.retest(g).endswith("checks it again")
    assert "missing" not in staging.load_state()


@pytest.mark.usefixtures("both_chips")
def test_a_chip_missing_while_the_box_is_busy_is_not_counted() -> None:
    """Mid-flash (the other runner's job on the box) a chip isn't connected: no verdict from
    that, the submit just meets the busy box. And a wait last looked at long ago starts over."""
    m: dict = {}
    gone = ["testbox_esp32 (esp32s3, disconnected)"]
    assert staging.missing_check(m, gone, busy=True, now=1000.0)[0] == "busy" and m == {}
    assert staging.missing_check(m, gone, now=1000.0)[0] == "pending"
    assert staging.missing_check(m, gone, now=1100.0)[0] == "pending"
    assert staging.missing_check(m, gone, now=1250.0)[0] == "failure"
    # Not looked at for an hour (yielding, a dev-mode hold): the wait starts again.
    assert staging.missing_check(m, gone, now=5000.0)[0] == "pending"
    assert staging.missing_check(m, [], now=5100.0) is None and m == {}
    # A record with its last look but no start (a --retest dropped it): a new wait, no crash.
    assert staging.missing_check({"missing_at": 5100.0}, gone, now=5150.0)[0] == "pending"
    g, srv = GitHub(), Server([HAT, {**S3, "state": "disconnected"}], {})
    srv.mode["busy"] = True
    state = staging.run_once(g, srv)
    assert "missing" not in state and "reported" not in state and srv.submitted == []


@pytest.mark.usefixtures("both_chips")
def test_a_test_chip_back_within_the_wait_runs_with_the_others() -> None:
    """An enrolled chip the server doesn't list (unplugged, re-enumerating) is waited for; back
    within the wait, the run takes both."""
    g, srv = GitHub(), Server([HAT], {})
    staging.run_once(g, srv)
    assert g.statuses[-1] == (
        "pending",
        "waiting for testbox_esp32 (not seen by the server) to connect",
    )
    srv.devices = [HAT, S3]
    state = staging.run_once(g, srv)
    assert srv.submitted[0]["device_ids"] == ["C04C56F9", S3["id"]] and "missing" not in state


@pytest.mark.usefixtures("both_chips")
def test_the_quality_suite_stays_on_the_nrf52840() -> None:
    """Its scores compare with the stable release's, which has no S3 image: nRF52840 only."""
    g, srv = GitHub(), Server([HAT, S3], {"status": "complete", "result": HW_GOOD})
    staging.run_once(g, srv)  # hardware checks on both
    assert srv.submitted[0]["device_ids"] == ["C04C56F9", S3["id"]]
    staging.run_once(g, srv)  # passed: its quality suite next
    staging._pass(g, srv)
    assert srv.quality and srv.quality[0]["device_ids"] == ["C04C56F9"]


@pytest.mark.usefixtures("both_chips")
def test_an_esp32s3_failure_fails_the_status_and_holds_the_promotion() -> None:
    g, srv = GitHub(), Server([HAT, S3], {})
    staging.run_once(g, srv)
    srv.job = {"status": "complete", "result": S3_FAIL}
    state = staging.run_once(g, srv)
    assert g.statuses[-1][0] == "failure"
    assert g.statuses[-1][1].startswith("hardware checks FAILED at upload: flash (deploy failed")
    assert not any(c[:2] == ("pr", "merge") for c in g.calls)
    assert state["reported"] == SHA and "hw_passed" not in state
    assert "esptool: timeout" in g.comments[0][1]


def confirmed(g: GitHub) -> None:
    g.trees[PR_HEAD] = g.trees[SHA]
    g.fingerprints[PR_HEAD] = [pr_status("success", "hardware checks passed: upload, lights")]


@pytest.mark.usefixtures("both_chips")
def test_a_head_confirmed_from_its_pr_head_goes_straight_to_its_quality_suite() -> None:
    """The PR runner tests the S3 too, so a confirmed head needs no S3 run of its own."""
    g, srv = GitHub(), Server([HAT, S3], {"status": "running"})
    confirmed(g)
    staging.run_once(g, srv)  # confirmed and promoted
    assert srv.submitted == [] and g.statuses[-1][0] == "success"
    staging._pass(g, srv)
    assert srv.submitted == [] and len(srv.quality) == 1


def test_an_s3_only_run_from_older_code_posts_nothing() -> None:
    g, srv = GitHub(), Server([HAT, S3], {"status": "complete", "result": S3_FAIL})
    staging.save_state(
        {"reported": SHA, "running": {"sha": SHA, "job": "job-1", "devices": [S3["id"]],
                                      "kind": "hw", "gating": False}}
    )  # fmt: skip
    state = staging.run_once(g, srv)
    assert g.statuses == [] and g.comments == [] and "running" not in state


# -- public text: no chip serial or MAC (the repos are public) ----------------------------------

GRID_SN, S3_MAC = "0123456789ABCDEF", "12:34:56:78:9A:BC"


def test_public_text_names_the_boxs_chips_by_entry_and_hides_other_ids(chips_file: Path) -> None:
    chips_file.write_text(json.dumps({"_comment": "x", GRID_SN: "testbox_grid", S3_MAC: "s3"}))
    text = (
        f"on {GRID_SN[:12]}; walk ({GRID_SN[:8]}); Response ({GRID_SN[:12]}); "
        f"on {S3_MAC}, {S3_MAC[:12]} and ({S3_MAC[:8]}); sn {GRID_SN}; "
        "another chip FEDCBA9876543210 or AB:CD:EF:01:23:45; sha 0123456789abcdef0123, "
        "build 20261129022129-53755d3e-44f833, 1234567890123456"
    )
    got = staging.public(text)
    rest = got.replace("0123456789abcdef0123", "")  # a sha that starts like the serial
    assert GRID_SN[:8] not in rest and S3_MAC[:8] not in got
    assert "FEDCBA98" not in got and "AB:CD:EF" not in got
    assert got.count("testbox_grid") == 4 and got.count("s3") == 3
    assert "another chip a chip or a chip" in got
    # Nothing else is touched: shas, build ids, plain numbers.
    assert "0123456789abcdef0123" in got and "20261129022129-53755d3e-44f833" in got
    assert "1234567890123456" in got


def test_reports_and_statuses_go_out_without_chip_ids(chips_file: Path) -> None:
    chips_file.write_text(json.dumps({CHIP: "testbox_grid"}))
    g = GitHub()
    bad = {**HW_BAD, "checks": [{**HW_BAD["checks"][0], "evidence": f"not connected: {CHIP}"}]}
    s = Server([HAT], {"status": "complete", "result": bad})
    staging.run_once(g, s)  # submitted
    staging.run_once(g, s)  # reported
    assert g.comments and all(CHIP not in body for _, body in g.comments)
    assert "testbox_grid" in g.comments[-1][1]
    assert g.statuses[-1][0] == "failure" and CHIP not in g.statuses[-1][1]
