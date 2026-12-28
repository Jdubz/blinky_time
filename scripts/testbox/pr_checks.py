#!/usr/bin/env python3
"""The firmware PRs' heavy test job on the build host (docs/DEV_LOOP.md, "Phase 3"; owner,
2026-12-12: the build host decides that required check on the repo's own branches).

blinky-pr-checks.timer runs this every 30 seconds from the deploy worktree. The exchange is one
commit status on the PR's head, context ``Tracker Harness (build service)``:

1. GitHub's PR job, when the PR needs the tests, posts ``pending`` "requested ..." and waits. Only
   a PR from a branch of the repo can: a fork PR's token can't write a status, and its job runs
   the tests on GitHub.
2. A pass here sees the request on the head of an open PR from the repo's own branches, and asks
   the build service for the check (POST /v1/checks, which refuses any commit not on one of those
   branches), then posts ``pending`` "running on the build service".
3. The check ended: ``success``, or ``failure`` naming the step, with the log's tail in a comment.
   GitHub's job follows that verdict.
4. A head that is no longer an open PR's (pushed over, merged, closed): its check is cancelled, so
   the next head doesn't wait behind it.

Anything that isn't a verdict (the service down, refusing, or unable to run the job) is the status
``error``: GitHub's job then runs the tests itself, as it does when nothing answers its request.
So a problem here can slow a PR down, never pass or fail it.

State: ~/.local/share/blinky-server/pr-checks.json; log: ``journalctl -u blinky-pr-checks``.
Stdlib only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from dev import BuildService, DevError, Unreachable, build_config
from pr_queue import is_fork, open_prs
from staging import GH_REPO, Gh, gh, gh_json, log, post_status, public, upsert_comment

CHECK = "tracker-harness"  # the job's id in the firmware's pr-validation.yml
CONTEXT = "Tracker Harness (build service)"
REQUESTED = "requested"  # how the description of a request starts (GitHub's job writes it)
REPORT_HEADER = "## Tracker Harness (build service) — "
UNREACHABLE_MAX = 4  # passes in a row a running check may go unread before GitHub takes over
LOG_TAIL_CHARS = 6000
STATE = (
    Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    / "blinky-server"
    / "pr-checks.json"
)


class Checks(Protocol):
    def submit_check(self, sha: str, check: str) -> dict[str, Any]: ...
    def get_check(self, check_id: str) -> dict[str, Any]: ...
    def cancel_check(self, check_id: str) -> None: ...


def requested(gh_: Gh, sha: str) -> bool:
    """Whether the newest status of CONTEXT on ``sha`` is GitHub's request."""
    got = gh_json(gh_, "api", f"repos/{GH_REPO}/commits/{sha}/statuses?per_page=100")
    mine = next((s for s in got or [] if s.get("context") == CONTEXT), None)  # newest first
    return bool(
        mine
        and mine.get("state") == "pending"
        and str(mine.get("description") or "").startswith(REQUESTED)
    )


def failed_step(rec: dict[str, Any]) -> str:
    bad = [s for s in rec.get("steps") or [] if s.get("outcome") == "failure"]
    return str(bad[0].get("name")) if bad else "no step named"


def render_failure(sha: str, rec: dict[str, Any]) -> str:
    tail = str(rec.get("log_tail") or "")[-LOG_TAIL_CHARS:].replace("```", "'''")
    return public(
        f"{REPORT_HEADER}{sha}\n\n**FAILED** at: {failed_step(rec)}\n\n"
        f"The end of its log:\n\n```\n{tail}\n```\n"
    )


def finish(gh_: Gh, number: str, sha: str, rec: dict[str, Any]) -> None:
    """The check ``rec`` ended: its verdict, or ``error`` when it has none."""
    mins = float(rec.get("duration_s") or 0) / 60
    if rec.get("state") == "done" and rec.get("conclusion") == "success":
        state, desc, url = "success", f"passed on the build service in {mins:.0f} min", None
    elif rec.get("state") == "done" and rec.get("conclusion") == "failure":
        state, desc = "failure", f"failed on the build service: {failed_step(rec)}"
        url = upsert_comment(gh_, number, f"{REPORT_HEADER}{sha}", render_failure(sha, rec))
    else:
        state, desc, url = "error", f"couldn't run: {rec.get('error') or 'no verdict'}", None
    post_status(gh_, sha, state, desc, url, context=CONTEXT)
    log(f"{sha[:12]} (#{number}): {state}: {desc}")


def take_back(gh_: Gh, number: str, sha: str, why: object) -> None:
    """No verdict will come from here: GitHub's job runs the tests itself."""
    post_status(gh_, sha, "error", f"couldn't run: {why}", context=CONTEXT)
    log(f"{sha[:12]} (#{number}): given back to GitHub: {why}")


def run_pass(gh_: Gh, checks: Callable[[], Checks], state: dict[str, Any]) -> None:
    """One pass over the open PRs. ``state["running"]``: {PR number: {sha, id, missed}}."""
    prs = {n: p for n, p in open_prs(gh_).items() if not is_fork(p) and not p.get("draft")}
    running: dict[str, Any] = state.setdefault("running", {})
    for number in [n for n in running if prs.get(n, {}).get("sha") != running[n]["sha"]]:
        gone = running.pop(number)
        what = f"{gone['sha'][:12]} (#{number}): no longer an open head"
        if any(r["id"] == gone["id"] for r in running.values()):  # another PR has this head too
            log(f"{what}: forgotten")
            continue
        # The build host runs one check at a time, half an hour each: a PR pushed three times had
        # its last head start 35 min late, past GitHub's wait (2026-12-28, firmware#627).
        try:
            checks().cancel_check(gone["id"])
            log(f"{what}: check {gone['id']} cancelled")
        except DevError as e:
            log(f"{what}: forgotten, its check runs on ({e})")
    for number in sorted(prs, key=int):  # oldest PR first
        sha = prs[number]["sha"]
        if requested(gh_, sha):  # a re-run's request replaces the check it had
            running.pop(number, None)
            try:
                rec = checks().submit_check(sha, CHECK)
            except DevError as e:
                take_back(gh_, number, sha, e)
                continue
            running[number] = {"sha": sha, "id": rec["id"]}
            post_status(gh_, sha, "pending", "running on the build service", context=CONTEXT)
            log(f"{sha[:12]} (#{number}): check {rec['id']}")
        item = running.get(number)
        if not item:
            continue
        try:
            rec = checks().get_check(item["id"])
        except Unreachable as e:
            item["missed"] = int(item.get("missed") or 0) + 1
            log(f"{sha[:12]} (#{number}): {e} ({item['missed']}/{UNREACHABLE_MAX})")
            if item["missed"] >= UNREACHABLE_MAX:
                take_back(gh_, number, sha, e)
                del running[number]
            continue
        except DevError as e:
            take_back(gh_, number, sha, e)
            del running[number]
            continue
        item.pop("missed", None)
        if rec.get("state") in ("done", "failed"):
            finish(gh_, number, sha, rec)
            del running[number]


def load_state() -> dict[str, Any]:
    return dict(json.loads(STATE.read_text())) if STATE.exists() else {}


def save_state(state: dict[str, Any]) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(STATE)


def service() -> Checks:
    return BuildService(*build_config())


def main() -> int:
    state = load_state()
    try:
        run_pass(gh, service, state)
    except (RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
        log(f"GitHub: {str(e)[:300]}; next pass")
        return 1
    finally:
        save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
