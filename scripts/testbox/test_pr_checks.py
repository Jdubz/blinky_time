"""The PRs' heavy test job on the build host (pr_checks.py, docs/DEV_LOOP.md "Phase 3")."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
_spec = importlib.util.spec_from_file_location("pr_checks", HERE / "pr_checks.py")
assert _spec and _spec.loader
prc = importlib.util.module_from_spec(_spec)
sys.modules["pr_checks"] = prc
_spec.loader.exec_module(prc)
dev = sys.modules["dev"]

REPO = "Jdubz/blinky-firmware"
A, B = "a" * 40, "b" * 40
ASK = ("pending", "requested: waiting for the build service")


class GitHub:
    """gh as a fake: the open PRs, each commit's statuses (newest first) and the comments."""

    def __init__(self, *prs: dict[str, Any]) -> None:
        self.prs = list(prs)
        self.statuses: dict[str, list[dict[str, str]]] = {}
        self.comments: list[str] = []

    def ask(self, sha: str) -> None:
        self.put(sha, *ASK)

    def put(self, sha: str, state: str, desc: str, context: str = prc.CONTEXT) -> None:
        new = {"state": state, "description": desc, "context": context}
        self.statuses.setdefault(sha, []).insert(0, new)

    def last(self, sha: str) -> tuple[str, str]:
        s = self.statuses[sha][0]
        assert s["context"] == prc.CONTEXT
        return s["state"], s["description"]

    def __call__(self, *args: str, stdin: str | None = None) -> str:
        a = " ".join(args)
        if "pulls?base=staging&state=open" in a:
            return "\n".join(json.dumps(p) for p in self.prs)
        if "/commits/" in a and "/statuses" in a:
            return json.dumps(self.statuses.get(a.split("/commits/")[1].split("/")[0], []))
        if "/statuses/" in a:
            f = dict(x.split("=", 1) for x in args if "=" in x and not x.startswith("repos/"))
            self.put(a.split("/statuses/")[1].split()[0], f["state"], f["description"])
            return ""
        raise AssertionError(a)


class Service:
    """The build service: one check per request, ended by the test."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.rec: dict[str, dict[str, Any]] = {}
        self.submit_error: Exception | None = None
        self.get_error: Exception | None = None
        self.cancel_error: Exception | None = None
        self.cancelled: list[str] = []

    def submit_check(self, sha: str, check: str) -> dict[str, Any]:
        assert check == "tracker-harness"
        if self.submit_error:
            raise self.submit_error
        self.asked.append(sha)
        cid = f"c{len(self.asked)}"
        self.rec[cid] = {"id": cid, "state": "building"}
        return {"id": cid, "state": "queued"}

    def get_check(self, check_id: str) -> dict[str, Any]:
        if self.get_error:
            raise self.get_error
        return self.rec[check_id]

    def cancel_check(self, check_id: str) -> None:
        if self.cancel_error:
            raise self.cancel_error
        self.cancelled.append(check_id)


def pr(sha: str, number: int = 7, draft: bool = False, repo: str | None = REPO) -> dict[str, Any]:
    return {"number": number, "draft": draft, "title": "t", "sha": sha, "ref": "x", "repo": repo}


@pytest.fixture(autouse=True)
def comments(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    out: list[str] = []

    def upsert(gh_: Any, number: str, header: str, body: str) -> str:
        assert body.startswith(header)
        out.append(body)
        return "https://example.invalid/c"

    monkeypatch.setattr(prc, "upsert_comment", upsert)
    return out


def passes(gh: GitHub, svc: Service, state: dict[str, Any], n: int = 1) -> None:
    for _ in range(n):
        prc.run_pass(gh, lambda: svc, state)


@pytest.mark.parametrize(
    "conclusion,status",
    [
        ("success", ("success", "passed on the build service in 5 min")),
        ("failure", ("failure", "failed on the build service: Corpus gate")),
    ],
)
def test_a_request_is_run_once_and_its_verdict_posted(
    conclusion: str, status: tuple[str, str], comments: list[str]
) -> None:
    gh, svc, state = GitHub(pr(A)), Service(), {}
    gh.ask(A)
    passes(gh, svc, state, 3)
    assert svc.asked == [A] and gh.last(A) == ("pending", "running on the build service")
    steps = [{"name": "Corpus gate", "outcome": conclusion, "seconds": 1.0}]
    svc.rec["c1"] = {"state": "done", "conclusion": conclusion, "duration_s": 300}
    svc.rec["c1"] |= {"steps": steps, "log_tail": "drum F below ```the``` floor"}
    passes(gh, svc, state, 2)
    assert gh.last(A) == status and svc.asked == [A] and state["running"] == {}
    assert len(comments) == (conclusion == "failure")
    if comments:
        assert "Corpus gate" in comments[0] and comments[0].count("```") == 2


def test_nothing_is_run_unasked_for_a_fork_or_for_a_draft() -> None:
    """A fork PR can't ask (its token writes no status); one that somehow had the status on its
    head is still never sent to the build host."""
    fork, deleted = pr(A, 1, repo="someone/blinky-firmware"), pr(A, 2, repo=None)
    gh, svc = GitHub(fork, deleted, pr(A, 3, draft=True), pr(B, 4)), Service()
    gh.ask(A)
    gh.put(B, "pending", "requested", context="Hardware test (PR)")  # another context
    passes(gh, svc, {}, 2)
    assert svc.asked == []


def test_an_answered_request_is_not_taken_again() -> None:
    gh, svc = GitHub(pr(A)), Service()
    gh.ask(A)
    gh.put(A, "pending", "not answered in time: runs on GitHub")
    passes(gh, svc, {})
    assert svc.asked == []


@pytest.mark.parametrize(
    "err", [dev.Unreachable("no answer"), dev.Untrusted("403"), dev.ServiceError("500", 500)]
)
def test_a_request_the_service_cant_take_goes_back_to_github(err: Exception) -> None:
    gh, svc, state = GitHub(pr(A)), Service(), {}
    gh.ask(A)
    svc.submit_error = err
    passes(gh, svc, state, 2)
    assert gh.last(A)[0] == "error" and state["running"] == {}
    assert len(gh.statuses[A]) == 2  # said once


def test_a_job_the_service_couldnt_run_is_an_error_never_a_failure() -> None:
    gh, svc, state = GitHub(pr(A)), Service(), {}
    gh.ask(A)
    passes(gh, svc, state)
    svc.rec["c1"] = {"state": "failed", "conclusion": None, "error": "can't run as written"}
    passes(gh, svc, state)
    assert gh.last(A) == ("error", "couldn't run: can't run as written")


def test_a_check_gone_unread_is_given_back_after_a_few_passes() -> None:
    gh, svc, state = GitHub(pr(A)), Service(), {}
    gh.ask(A)
    passes(gh, svc, state)
    svc.get_error = dev.Unreachable("no answer")
    passes(gh, svc, state, prc.UNREACHABLE_MAX - 1)
    assert gh.last(A)[0] == "pending"
    svc.get_error = None
    passes(gh, svc, state)  # back: counted from nothing again
    assert "missed" not in state["running"]["7"]
    svc.get_error = dev.Unreachable("no answer")
    passes(gh, svc, state, prc.UNREACHABLE_MAX)
    assert gh.last(A)[0] == "error" and state["running"] == {}


def test_a_new_head_or_a_rerun_replaces_the_check() -> None:
    gh, svc, state = GitHub(pr(A)), Service(), {}
    gh.ask(A)
    passes(gh, svc, state)
    gh.prs = [pr(B)]
    gh.ask(B)
    passes(gh, svc, state)
    assert svc.asked == [A, B] and state["running"]["7"]["sha"] == B
    svc.rec["c1"] = {"state": "done", "conclusion": "failure", "steps": []}
    passes(gh, svc, state)
    assert gh.last(A)[0] == "pending"  # the old head's verdict is nobody's
    svc.rec["c2"] = {"state": "done", "conclusion": "failure", "steps": []}
    passes(gh, svc, state)
    gh.ask(B)  # "Re-run all jobs" on GitHub
    passes(gh, svc, state)
    assert svc.asked == [A, B, B] and gh.last(B)[0] == "pending"


def test_no_service_configured_gives_the_request_back() -> None:
    gh = GitHub(pr(A))
    gh.ask(A)

    def none() -> Any:
        raise dev.DevError("no build service configured")

    prc.run_pass(gh, none, {})
    assert gh.last(A)[0] == "error"


def test_a_pushed_over_or_closed_heads_check_is_cancelled() -> None:
    gh, svc = GitHub(pr(A)), Service()
    state: dict[str, Any] = {}
    gh.ask(A)
    passes(gh, svc, state)
    gh.prs = [pr(B)]
    gh.ask(B)
    passes(gh, svc, state, 2)
    assert svc.cancelled == ["c1"] and svc.asked == [A, B] and state["running"]["7"]["sha"] == B
    gh.prs = []
    passes(gh, svc, state, 2)
    assert svc.cancelled == ["c1", "c2"] and state["running"] == {}


def test_a_check_another_pr_waits_for_is_kept_and_a_failed_cancel_stops_nothing() -> None:
    gh, svc = GitHub(pr(B, 8)), Service()
    state: dict[str, Any] = {"running": {n: {"sha": B, "id": "c9"} for n in ("7", "8")}}
    svc.rec["c9"] = {"id": "c9", "state": "building"}
    passes(gh, svc, state)
    assert svc.cancelled == [] and list(state["running"]) == ["8"]
    gh.prs, svc.cancel_error = [pr(A)], dev.ServiceError("no such route", 404)
    gh.ask(A)
    passes(gh, svc, state)
    assert list(state["running"]) == ["7"] and svc.asked == [A]
