#!/usr/bin/env python3
"""Deploy blinky-server on the test box from master, once CI and review have passed.

blinky-server.service runs from ~/blinky-deploy, a symlink to one of two worktrees of the dev
clone, blinky-deploy-a and blinky-deploy-b in ~/.local/share/blinky-deploy/, each detached at a
master commit (before 2026-12 the slots sat in ~ itself; `retire_legacy_slots` removes those). The dev clone
(~/blinky_time) is never what the server runs, so branch work there can't reach it.
blinky-deploy.timer runs this every 2 minutes, from the live slot. One pass:

1. Fetch master. Nothing new: done.
2. Gate the new commit (`gate()`):
   - it must be the merge of a PR into master;
   - every check run on the master commit has completed green, including `Blinky Server Tests`;
   - the PR's head has a clean Claude review: the workflow's sha-stamped verdict comment says
     "No issues found" (the check run alone is green even when the review found issues).
     A PR from staging (docs/RELEASE_PROCESS.md, "Staging") is not reviewed: its changes were
     reviewed on their way into staging. Its head needs the box's passing hardware report, the
     "Hardware test (staging)" commit status, instead.
   Still running: wait for the next pass. Red, or a review with findings: refuse the commit.
   `--accept SHA` deploys a refused commit anyway (an owner's call, recorded in the state).
   A commit that passes but touches none of SERVER_PATHS (since the commit the server runs)
   stops here: it moves DEPLOYABLE_REF, which the Spark training bundle is built from, and
   nothing restarts.
3. Prepare the OTHER slot: check out the commit, reinstall the venv if blinky-server's
   pyproject.toml differs from what that slot last installed, rebuild the console if
   blinky-console/ does. The running server's tree is never touched.
4. Switch (`switch_to`): install the new slot's units where they changed, stop the server, point
   ~/blinky-deploy at the new slot, start it. The deployer doesn't wait for the server to be
   idle: the stop is a drain (#325, blinky_server/work/durable.py). New work is refused, every
   step or flash in flight finishes, durable jobs stop at their next step boundary and resume
   on the new code. The stop holds until then (systemd EXTEND_TIMEOUT_USEC; KillMode=mixed, so
   only the server gets the SIGTERM, not the ffplay or UF2 copy it is waiting for), and the
   deployer logs what it waits for (the unit's StatusText). The link moves only once the old
   server has exited: it runs its venv through the link.
5. Not answering /api/devices within HEALTH_TIMEOUT_S: switch back, and refuse the commit.

State is in ~/.local/share/blinky-server/deploy.json; the log goes to the journal
(`journalctl -u blinky-deploy`). `deploy.py --status` prints the state; `--dry-run` gates the
latest master and changes nothing. Stdlib only: it runs on the system python.
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import pwd
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

GH_REPO = "Jdubz/blinky_time"
BRANCH = "master"
HOME = Path.home()
DATA = Path(os.environ.get("XDG_DATA_HOME") or HOME / ".local/share")
LINK = HOME / "blinky-deploy"
SLOTS = (DATA / "blinky-deploy" / "blinky-deploy-a", DATA / "blinky-deploy" / "blinky-deploy-b")
# Where the slots were until 2026-12. Each pass removes the ones the server no longer runs from.
LEGACY_SLOTS = (HOME / "blinky-deploy-a", HOME / "blinky-deploy-b")
DEV_CLONE = HOME / "blinky_time"
SERVICE = "blinky-server.service"
BASE_URL = "http://127.0.0.1:8420"
STATE = DATA / "blinky-server" / "deploy.json"
UNIT_DIR = Path("/etc/systemd/system")
# setup.sh's install_service set: rendered from scripts/testbox/<unit>.in.
UNITS = (
    "blinky-server.service",
    "blinky-deploy.service",
    "blinky-deploy.timer",
    "blinky-staging.service",  # the staging hardware test (staging.py, #349)
    "blinky-staging.timer",
    "blinky-pr-queue.service",  # the PR hardware queue (pr_queue.py, docs/DEV_LOOP.md)
    "blinky-pr-queue.timer",
    "blinky-pr-checks.service",  # the PRs' heavy test job on the build host (pr_checks.py)
    "blinky-pr-checks.timer",
    # One journal line per boot: how the previous boot ended (boot_report.py, "Memory and logs").
    "blinky-boot-report.service",
    # At boot, before the server: USB power cycled if the speaker is missing.
    "blinky-speaker.service",
)
# Units enabled when first installed, besides the timers (which are also started): the boot
# report and the speaker check run at every boot from the next one on. Not started at install: install_units runs
# before the link moves, so ~/blinky-deploy may still be a slot without its script.
ENABLE_ON_INSTALL = ("blinky-boot-report.service", "blinky-speaker.service")
# Alloy (the box's telemetry forwarder to the central LGTM stack): its config ships in the slot and
# is installed verbatim when it differs, then Alloy reloads (SIGHUP). setup.sh installs Alloy itself
# and /etc/default/alloy (the push endpoints, from the box's private
# ~/.config/blinky/observability.env; the config reads them with sys.env()).
ALLOY_CONFIG_SRC = Path("scripts/testbox/alloy/testbox.alloy")
ALLOY_CONFIG = Path("/etc/alloy/config.alloy")
MARKER = ".deploy-installed.json"  # in each slot: what its venv and console were built from

# What the running server reads or executes from its tree. Only a commit touching one of these
# restarts it; any other commit that passes the gate just moves DEPLOYABLE_REF. Directories,
# not files, so a new module in one is covered without editing this list.
SERVER_PATHS = (
    "blinky-server/",
    "blinky-console/",  # the web UI the server serves
    "scripts/testbox/",  # this deployer and the units
    # The corpus submodule (a gitlink, so no trailing slash; blinky_time#357): the Spark
    # client's default audio root, the labels, and the C++ scorer the deployer builds from it. The repo has no
    # firmware submodule since the 2026-11-24 decoupling; the server runs its own host tools
    # (blinky-server/hosttools/, #411).
    "corpus",
)
# The submodules a slot checks out, when the commit has them. Never recursive. Not firmware,
# which commits before the 2026-11-24 decoupling still list: nothing the box runs reads it. A
# slot that an older deploy.py checked it out in keeps that checkout, untouched and unread, as
# it keeps the toolchain links that deploy.py made (firmware/.arduino, .arduino); they are
# removed by hand (docs/TEST_BOX.md).
SUBMODULES = ("corpus",)
FETCH = ("--quiet", "--no-recurse-submodules", "origin", BRANCH)  # see deploy_once
# The latest master commit that passed the gate, server change or not. blinky-server builds the
# Spark training bundle from it (blinky_server/spark/bundle.py), so ml-training changes reach
# training without a server restart, and only once CI and review passed. Shared by every
# worktree of the clone.
DEPLOYABLE_REF = "refs/blinky/deployable"

# The checks that must have run, not just "everything that ran passed": a workflow that never
# started reports nothing, which must not read as green.
REQUIRED_ON_MASTER = ("Blinky Server Tests",)
REVIEW_CHECK = "claude-review"
# The verdict comment's stable first line (scripts/post-review-verdict.sh), posted by the
# workflow. Anyone can comment on a public repo's PR, so only the bot's comment counts.
REVIEW_HEADER = "## Claude review — "
REVIEW_AUTHOR = "github-actions[bot]"
REVIEW_CLEAN = "No issues found."
STAGING = "staging"
HARDWARE_CONTEXT = "Hardware test (staging)"  # posted by scripts/testbox/staging.py
GREEN = {"success", "skipped", "neutral"}

# A required check that hasn't appeared this long after the commit isn't coming.
MISSING_CHECK_GIVE_UP_S = 6 * 3600
HEALTH_TIMEOUT_S = 90
# One pass must finish inside blinky-deploy.service's TimeoutStartSec, or systemd kills it
# mid-restart and the health check, the rollback and the state write never happen. The unit
# file only changes through setup.sh (root), so the pass budgets itself (test_deploy pins this
# to the unit file).
PASS_BUDGET_S = 30 * 60
# Kept back from the restart for the health check plus a rollback restart.
ROLLBACK_RESERVE_S = 5 * 60
# A restart drains the server first, and the drain gives up on a hung step after 20 min
# (DRAIN_MAX_S in blinky_server/work/durable.py). A pass with less than this left for the
# restart doesn't start one; the next pass does, with a fresh budget (its prepare is a no-op).
MIN_RESTART_S = 21 * 60
STATUS_EVERY_S = 30.0

Fetch = Callable[[str], Any]


def log(msg: str) -> None:
    print(msg, flush=True)


def run(*cmd: str, cwd: Path = LINK, timeout: float = 900, stdin: str | None = None) -> str:
    r = subprocess.run(
        cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False, input=stdin
    )
    if r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} -> {r.returncode}: {(r.stderr or r.stdout)[-2000:]}")
    return r.stdout


def gh_api(path: str) -> Any:
    return json.loads(run("gh", "api", path, cwd=HOME, timeout=60))


# -- the gate ----------------------------------------------------------------------------------


def latest_runs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each check's newest run. A re-run (a retriggered review, a re-run job) supersedes the
    one before it: a stale failure mustn't refuse a commit, nor a stale success pass one."""
    newest: dict[str, dict[str, Any]] = {}
    for r in runs:
        if r["name"] not in newest or r["id"] > newest[r["name"]]["id"]:
            newest[r["name"]] = r
    return list(newest.values())


def checks_verdict(
    runs: list[dict[str, Any]], required: tuple[str, ...], age_s: float, where: str
) -> tuple[str, str]:
    runs = latest_runs(runs)
    bad = [
        f"{r['name']}={r['conclusion']}"
        for r in runs
        if r["status"] == "completed" and r["conclusion"] not in GREEN
    ]
    if bad:
        return "reject", f"{where}: {', '.join(bad)}"
    pending = [r["name"] for r in runs if r["status"] != "completed"]
    if pending:
        return "wait", f"{where}: running {', '.join(pending)}"
    names = {r["name"] for r in runs}
    missing = [n for n in required if n not in names]
    if missing:
        if age_s > MISSING_CHECK_GIVE_UP_S:
            return "reject", f"{where}: {', '.join(missing)} never ran"
        return "wait", f"{where}: {', '.join(missing)} hasn't started"
    return "deploy", f"{where}: {len(runs)} checks green"


def review_verdict(comments: list[dict[str, Any]], head: str, where: str) -> tuple[str, str]:
    """The review of the PR's last commit, from the workflow's verdict comment. The check run
    passing only proves the job ran: the review step is continue-on-error, and the workflow
    posts no verdict at all when the model produced none."""
    mine = [
        c
        for c in comments
        if (c.get("user") or {}).get("login") == REVIEW_AUTHOR
        and (c.get("body") or "").startswith(REVIEW_HEADER + head)
    ]
    if not mine:
        return "reject", f"{where}: no review verdict for {head[:12]} (the review produced none)"
    body = mine[-1]["body"].split("\n")
    headline = next((ln for ln in body[1:] if ln.strip()), "")
    if not headline.startswith(REVIEW_CLEAN):
        return "reject", f"{where}: review of {head[:12]}: {headline}"
    return "deploy", f"{where}: review clean"


def hardware_verdict(statuses: list[dict[str, Any]], head: str, where: str) -> tuple[str, str]:
    """The staging head's hardware report, from its commit status (newest first, as GitHub
    lists them). By the merge it has passed (the staging -> master gate requires it), so
    anything else is refused."""
    mine = [st for st in statuses if st.get("context") == HARDWARE_CONTEXT]
    if not mine:
        return "reject", f"{where}: no hardware report for {head[:12]}"
    if mine[0].get("state") != "success":
        return "reject", f"{where}: hardware report for {head[:12]}: {mine[0].get('state')}"
    return "deploy", f"{where}: hardware report passed"


def gate(sha: str, fetch: Fetch, now: float) -> tuple[str, str]:
    """("deploy" | "wait" | "reject", why) for a commit on master."""
    commit = fetch(f"repos/{GH_REPO}/commits/{sha}")
    date = commit["commit"]["committer"]["date"]
    age = now - calendar.timegm(time.strptime(date, "%Y-%m-%dT%H:%M:%SZ"))
    pulls = fetch(f"repos/{GH_REPO}/commits/{sha}/pulls")
    pr = next(
        (
            p
            for p in pulls
            if p.get("merged_at")
            and p["base"]["ref"] == BRANCH
            and p.get("merge_commit_sha") == sha
        ),
        None,
    )
    if pr is None:
        # GitHub links a merge commit to its PR a little after the merge: seen empty seconds
        # after merging #313. A refusal is final, so only refuse once that can't be the reason.
        if age > MISSING_CHECK_GIVE_UP_S:
            return "reject", "not the merge of a PR into master"
        return "wait", "not linked to a merged PR (yet)"
    where = f"PR #{pr['number']}"
    head = pr["head"]["sha"]
    runs = fetch(f"repos/{GH_REPO}/commits/{sha}/check-runs?per_page=100")["check_runs"]
    verdict = checks_verdict(runs, REQUIRED_ON_MASTER, age, "master")
    if verdict[0] != "deploy":
        return verdict
    # The hardware report is the staging head's: it vouches for master only if the merge
    # produced exactly that tree (no master-only change, no conflict resolved in the merge).
    # Otherwise the merge is gated like any PR, on its review.
    if (
        pr["head"].get("ref") == STAGING
        and (pr["head"].get("repo") or {}).get("full_name") == GH_REPO
        and fetch(f"repos/{GH_REPO}/commits/{head}")["commit"]["tree"]["sha"]
        == commit["commit"]["tree"]["sha"]
    ):
        statuses = fetch(f"repos/{GH_REPO}/commits/{head}/statuses?per_page=100")
        verdict = hardware_verdict(statuses, head, where)
        if verdict[0] != "deploy":
            return verdict
        return "deploy", f"{where}: CI green, hardware report passed"
    runs = fetch(f"repos/{GH_REPO}/commits/{head}/check-runs?per_page=100")["check_runs"]
    verdict = checks_verdict(runs, (REVIEW_CHECK,), age, where)
    if verdict[0] != "deploy":
        return verdict
    comments = fetch(f"repos/{GH_REPO}/issues/{pr['number']}/comments?per_page=100")
    verdict = review_verdict(comments, head, where)
    if verdict[0] != "deploy":
        return verdict
    return "deploy", f"{where}: CI green, review clean"


# -- the server --------------------------------------------------------------------------------


def api_key() -> str:
    """OSError when there is none."""
    key = os.environ.get("BLINKY_API_KEY")
    if not key:
        key = (HOME / ".blinky-api-key").read_text().strip()
    return key


def http_get(path: str, timeout: float = 5) -> Any:
    req = urllib.request.Request(BASE_URL + path, headers={"X-API-Key": api_key()})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def service_status() -> str:
    """The server's systemd StatusText: during a drain, what it is waiting for."""
    try:
        return run(
            "systemctl", "show", SERVICE, "-p", "StatusText", "--value", cwd=HOME, timeout=10
        ).strip()
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        return f"(status unavailable: {e})"


def install_units(slot: Path, only_missing: bool = False) -> list[str]:
    """Install ``slot``'s units, rendered exactly as setup.sh's install_service renders them,
    where they differ from what's installed; daemon-reload if any did. Run before the stop, so
    a unit change (KillMode=mixed, #325) applies to that stop and the start after it. The box
    user has passwordless sudo (sudoers.in)."""
    subs = {
        "@USER@": pwd.getpwuid(os.getuid()).pw_name,
        "@SERVER_DIR@": str(LINK / "blinky-server"),
        "@DEPLOY_DIR@": str(LINK),
        "@HOME_DIR@": str(HOME),
    }
    changed, new_enabled = [], []
    for unit in UNITS:
        text = (slot / "scripts" / "testbox" / f"{unit}.in").read_text()
        for k, v in subs.items():
            text = text.replace(k, v)
        dest = UNIT_DIR / unit
        if only_missing and dest.is_file():
            continue
        if not dest.is_file() or dest.read_text() != text:
            if not dest.is_file() and enabled_on_install(unit):
                new_enabled.append(unit)
            run("sudo", "-n", "tee", str(dest), cwd=HOME, timeout=30, stdin=text)
            changed.append(unit)
    if changed:
        run("sudo", "-n", "systemctl", "daemon-reload", cwd=HOME, timeout=60)
        log(f"installed {', '.join(changed)} from {slot.name}")
    for unit in new_enabled:  # a unit that first arrives with a deploy (setup.sh enables the rest)
        now = ["--now"] if unit.endswith(".timer") else []
        run("sudo", "-n", "systemctl", "enable", *now, unit, cwd=HOME, timeout=60)
        log(f"enabled {unit}")
    return changed


def enabled_on_install(unit: str) -> bool:
    """Whether install_units enables ``unit`` the first time it installs it."""
    return unit.endswith(".timer") or unit in ENABLE_ON_INSTALL


def read_live_alloy_config() -> str | None:
    """The installed Alloy config, or None if there is none. Read through sudo, like the writes:
    the alloy package makes /etc/alloy root:alloy 0770, so the deploy user can't open the file
    itself (every pass failed with EACCES until this read went through sudo)."""
    script = 'if [ -e "$1" ]; then printf 1; cat "$1"; else printf 0; fi'
    out = run("sudo", "-n", "sh", "-c", script, "sh", str(ALLOY_CONFIG), cwd=HOME, timeout=30)
    return out[1:] if out.startswith("1") else None


def install_alloy_config(slot: Path) -> bool:
    """Install ``slot``'s Alloy config where it differs from the live one, and reload Alloy.
    True if it changed. Alloy not installed (no /etc/alloy): say so and leave it, since installing
    the agent is setup.sh's job, not a deploy's. If the reload fails, the previous file goes back,
    so the next pass sees a difference and tries again instead of trusting an unapplied file."""
    if not ALLOY_CONFIG.parent.is_dir():
        log(f"Alloy isn't installed ({ALLOY_CONFIG.parent} missing): config left; run setup.sh")
        return False
    text = (slot / ALLOY_CONFIG_SRC).read_text()
    previous = read_live_alloy_config()
    if previous == text:
        return False
    run("sudo", "-n", "tee", str(ALLOY_CONFIG), cwd=HOME, timeout=30, stdin=text)
    try:
        run("sudo", "-n", "systemctl", "reload-or-restart", "alloy", cwd=HOME, timeout=60)
    except (RuntimeError, subprocess.TimeoutExpired):
        if previous is None:
            run("sudo", "-n", "rm", "-f", str(ALLOY_CONFIG), cwd=HOME, timeout=30)
        else:
            run("sudo", "-n", "tee", str(ALLOY_CONFIG), cwd=HOME, timeout=30, stdin=previous)
        raise
    log(f"installed the Alloy config from {slot.name} and reloaded Alloy")
    return True


def reconcile_alloy_config(slot: Path) -> None:
    """install_alloy_config, logged and never raised: telemetry must not block a deploy."""
    try:
        install_alloy_config(slot)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        log(f"WARNING: installing {slot.name}'s Alloy config failed (retried next pass): {e}")


def install_missing_units(slot: Path) -> list[str]:
    """Install the units ``slot`` ships that aren't installed at all, and enable a new timer.

    Every pass runs this from the live slot. A unit added by a commit (blinky-staging.*, #349)
    is first deployed by the previous deploy.py, whose UNITS don't list it; without this the
    unit would wait for the next server restart. Units that are installed are left alone:
    changing those is install_units' job, before a restart."""
    return install_units(slot, only_missing=True)


def stop_drained(
    timeout_s: float,
    popen: Callable[..., Any] = subprocess.Popen,
    status: Callable[[], str] = service_status,
) -> str | None:
    """Stop the server; None once it has. The stop is the drain (it can take minutes: a track,
    a flash), so its status is logged while it waits, for up to ``timeout_s``."""
    proc = popen(
        ["sudo", "-n", "systemctl", "stop", SERVICE],
        cwd=HOME,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + timeout_s
    last = ""
    while True:
        try:
            out, err = proc.communicate(timeout=STATUS_EVERY_S)
            break
        except subprocess.TimeoutExpired:
            now = status()
            if now and now != last:
                log(f"stop waiting on the server: {now}")
                last = now
            if time.monotonic() > deadline:
                proc.kill()
                return f"systemctl stop still waiting after {timeout_s:.0f} s ({last})"
    if proc.returncode != 0:
        return f"systemctl stop -> {proc.returncode}: {(err or out or '')[-2000:]}"
    return None


def switch_to(slot: Path, timeout_s: float) -> str | None:
    """Run the server from ``slot``; None when it is up, else why not. Units first, then stop
    (which drains), and only then point ~/blinky-deploy at ``slot``: the unit runs the venv
    through that link, so a draining server must never see the new one's code."""
    try:
        install_units(slot)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        return f"installing {slot.name}'s units: {e}"
    reconcile_alloy_config(slot)
    stopped = stop_drained(timeout_s)
    if stopped is not None:
        return stopped
    point_at(slot)
    try:
        run("sudo", "-n", "systemctl", "start", SERVICE, cwd=HOME, timeout=180)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        return str(e)
    deadline = time.monotonic() + HEALTH_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            http_get("/api/devices")
            return None
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
            time.sleep(2)
    return f"{SERVICE} not answering {BASE_URL}/api/devices after {HEALTH_TIMEOUT_S} s"


# -- the slots ---------------------------------------------------------------------------------


def live_slot() -> Path:
    return LINK.resolve()


def other_slot(live: Path) -> Path:
    return SLOTS[1] if live == SLOTS[0] else SLOTS[0]


def retire_legacy_slots(live: Path) -> list[str]:
    """Remove the slots of the old layout (``LEGACY_SLOTS``, in ~) except the live one, and
    prune their worktree records. rmtree, not `git worktree remove`: git refuses a worktree
    with a submodule (the corpus) checked out, even with --force. Returns the names removed."""
    removed = []
    for old in LEGACY_SLOTS:
        if old == live or not old.is_dir():
            continue
        shutil.rmtree(old)
        removed.append(old.name)
        log(f"removed {old}, a slot of the old layout (the slots are in {SLOTS[0].parent} now)")
    if removed:
        run("git", "worktree", "prune", cwd=DEV_CLONE)
    return removed


def point_at(slot: Path) -> None:
    """Swap ~/blinky-deploy to `slot` atomically: the server's unit names the link."""
    tmp = LINK.with_name(LINK.name + ".new")
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(slot)
    os.replace(tmp, LINK)


def init_submodules(slot: Path, sha: str) -> list[str]:
    """Check out the SUBMODULES that ``sha`` declares (none before blinky_time#357), at the
    commits it pins. Returns the paths checked out. A .gitmodules git can't parse raises, so
    the slot isn't prepared without its corpus."""
    if not run("git", "ls-tree", "--name-only", sha, "--", ".gitmodules", cwd=slot).strip():
        return []  # no .gitmodules at that commit
    # --list, not --get-regexp: that exits 1 for no match and a malformed file alike.
    listed = run("git", "config", "--blob", f"{sha}:.gitmodules", "--list", cwd=slot)
    paths = [
        value
        for key, _, value in (line.partition("=") for line in listed.splitlines())
        if key.startswith("submodule.") and key.endswith(".path")
    ]
    want = [p for p in SUBMODULES if p in paths]  # a firmware/ entry is skipped, not an error
    if want:
        run("git", "submodule", "sync", "--quiet", "--", *want, cwd=slot)
        run("git", "submodule", "update", "--init", "--quiet", "--", *want, cwd=slot)
    return want


# The C++ scorer every box run is scored with (blinky-corpus cpp/tools/blinky_score.cpp, its "run"
# mode; blinky_server/testing/scorer.py runs it), built from the slot's corpus pin into the
# slot's ignored /build/. Header-only C++17, g++ only (~0.3 s per 35 s run on the box).
SCORER_SRC = Path("corpus/cpp/tools/blinky_score.cpp")
SCORER_BIN = Path("build/blinky_score")
SCORER_USER = Path("blinky-server/blinky_server/testing/scorer.py")  # a server that runs it
SCORER_CXX = ("g++", "-std=c++17", "-O2")


def build_scorer(slot: Path, sha: str, have: str | None) -> str | None:
    """Build the slot's scorer when its corpus pin moved (or the binary is missing); returns the
    pin it was built from, None for a commit whose server doesn't run it (one from before the
    switch, a rollback's) and whose corpus has no C++ scorer. A server that runs it without the
    source to build it raises: the slot isn't ready."""
    if not (slot / SCORER_SRC).is_file():
        if (slot / SCORER_USER).is_file():
            raise RuntimeError(
                f"{sha[:12]}: its server runs the C++ scorer but {SCORER_SRC} is missing"
            )
        return None
    pin = run("git", "rev-parse", f"{sha}:corpus", cwd=slot).strip()
    out = slot / SCORER_BIN
    if have == pin and out.is_file():
        return pin
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".new")
    run(*SCORER_CXX, str(slot / SCORER_SRC), "-o", str(tmp), cwd=slot, timeout=600)
    os.replace(tmp, out)  # never a half-written binary under the server
    log(f"built the C++ scorer from corpus {pin[:12]}")
    return pin


def reconcile_scorer(slot: Path) -> None:
    """build_scorer for the live slot, every pass. The deploy that brings the C++ scorer runs the
    previous deploy.py, which never builds it, and every later pass stops early (the target is
    deployed), so without this the server would run with no scorer until the next server commit.
    A failed build is an ERROR, retried next pass, never raised: the pass must still deploy a
    commit that fixes it. Until then every run fails loudly in scorer.binary()."""
    marker = slot / MARKER
    have = json.loads(marker.read_text()) if marker.exists() else {}
    try:
        sha = run("git", "rev-parse", "HEAD", cwd=slot).strip()
        pin = build_scorer(slot, sha, have.get("scorer"))
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        log(f"ERROR: building {slot.name}'s C++ scorer failed (retried next pass): {e}")
        return
    if pin and have.get("scorer") != pin:
        marker.write_text(json.dumps({**have, "scorer": pin}) + "\n")


def prepare(slot: Path, sha: str) -> None:
    """Make `slot` a ready tree at `sha`: venv, console and C++ scorer built from it."""
    if not (slot / ".git").exists():
        run("git", "worktree", "add", "--quiet", "--detach", str(slot), sha, cwd=DEV_CLONE)
    # --force: the slot must be exactly `sha`, whatever an earlier process left in its tree.
    run("git", "checkout", "--force", "--quiet", "--detach", sha, cwd=slot)
    # No firmware toolchain: every flash converts hex to UF2 with blinky-server's vendored
    # uf2conv (hosttools/uf2conv/, #411), not a core's copy under .arduino.
    init_submodules(slot, sha)
    want = {
        "pyproject": run(
            "git", "rev-parse", f"{sha}:blinky-server/pyproject.toml", cwd=slot
        ).strip(),
        "console": run("git", "rev-parse", f"{sha}:blinky-console", cwd=slot).strip(),
    }
    marker = slot / MARKER
    have = json.loads(marker.read_text()) if marker.exists() else {}
    scorer = build_scorer(slot, sha, have.get("scorer"))
    if scorer:
        want["scorer"] = scorer
    server = slot / "blinky-server"
    py = server / "venv" / "bin" / "python"
    if have.get("pyproject") != want["pyproject"] or not py.exists():
        if not py.exists():
            run("python3", "-m", "venv", str(server / "venv"), cwd=slot)
        run(str(py), "-m", "pip", "install", "-q", "-e", f"{server}[firmware,ble]", cwd=slot)
    if have.get("console") != want["console"] or not (server / "web" / "index.html").exists():
        console = slot / "blinky-console"
        run("npm", "ci", "--no-audit", "--no-fund", "--loglevel=error", cwd=console)
        run("npm", "run", "build", "--silent", cwd=console)
    marker.write_text(json.dumps(want) + "\n")


# -- one pass ----------------------------------------------------------------------------------


def server_changes(old: str, new: str, cwd: Path) -> list[str]:
    # -z: raw paths, NUL-separated. Plain --name-only quotes a non-ASCII path ("blinky-test-
    # player/music/caf\303\251.mp3"), which would then match no prefix and skip the deploy.
    files = run("git", "diff", "--name-only", "-z", old, new, cwd=cwd).split("\0")
    return [f for f in files if f.startswith(SERVER_PATHS)]


def mark_deployable(state: dict[str, Any], sha: str, cwd: Path) -> None:
    run("git", "update-ref", DEPLOYABLE_REF, sha, cwd=cwd)
    state["deployable"] = sha


def load_state() -> dict[str, Any]:
    if STATE.exists():
        state: dict[str, Any] = json.loads(STATE.read_text())
        return state
    return {"deployed": None, "refused": {}, "accepted": {}, "history": []}


def save_state(state: dict[str, Any]) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    state["history"] = state["history"][-50:]
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(STATE)


def deploy_once(dry_run: bool = False) -> int:
    started = time.monotonic()
    state = load_state()
    state.setdefault("accepted", {})
    live = live_slot()
    # No submodule recursion: git's default (on-demand) would also fetch a firmware/ checkout
    # an older deploy.py left in the slot whenever the pin moves, a fetch of a repo nothing
    # here reads that could fail the pass. init_submodules fetches the corpus pin it needs.
    run("git", "fetch", *FETCH, cwd=live, timeout=300)
    target = run("git", "rev-parse", f"origin/{BRANCH}", cwd=live).strip()
    current = run("git", "rev-parse", "HEAD", cwd=live).strip()
    state["deployed"] = current
    if not dry_run:
        install_missing_units(live)
        # Every pass, like the units: the deploy that brings this code runs the previous
        # deploy.py, which has no Alloy step, and a failed reload must be retried.
        reconcile_alloy_config(live)
        reconcile_scorer(live)  # the same: the deploy that brings it runs the old deploy.py
        retire_legacy_slots(live)
    seen = (current, state.get("deployable"))
    if not dry_run and target in seen:
        return 0
    if not dry_run and target in state["refused"]:
        # Every pass while it holds, not once, so the journal shows it for as long as it lasts (no
        # alert since 2026-11-27: `deploy.py --status` gives the reason).
        log(
            f"{target[:12]}: master head refused ({state['refused'][target]}); nothing deploys until "
            f"master moves or `deploy.py --accept {target[:12]} REASON`"
        )
        return 0
    if target in state["accepted"]:
        verdict, why = "deploy", f"accepted by the owner: {state['accepted'][target]}"
    else:
        verdict, why = gate(target, gh_api, time.time())
    log(f"{target[:12]}: {verdict} ({why})")
    if dry_run or verdict == "wait":
        return 0
    if verdict == "reject":
        state["refused"][target] = why
        save_state(state)
        log(f"{target[:12]}: refused; `deploy.py --accept {target[:12]} REASON` overrides")
        return 0

    # Against what the server runs, not just the last commit: an earlier server change that
    # merged in the same window still deploys.
    touched = server_changes(current, target, live)
    if not touched:
        mark_deployable(state, target, live)
        state["history"].append({"sha": target, "at": time.time(), "result": "no server change"})
        save_state(state)
        log(f"{target[:12]}: no server change since {current[:12]}; deployable, no restart")
        return 0
    log(f"{target[:12]}: server change ({', '.join(touched[:5])})")

    new = other_slot(live)
    t0 = time.time()
    try:
        prepare(new, target)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        log(f"{target[:12]}: preparing {new.name} failed, the server is untouched: {e}")
        state["refused"][target] = f"prepare failed: {e}"
        save_state(state)
        return 1
    left = PASS_BUDGET_S - (time.monotonic() - started) - HEALTH_TIMEOUT_S - ROLLBACK_RESERVE_S
    if left < MIN_RESTART_S:
        log(
            f"{target[:12]}: prepared in {new.name}; restarting on the next pass, which has "
            f"the time for a full drain ({left:.0f} s left in this one)"
        )
        return 0
    log(f"{target[:12]}: prepared in {new.name}; stopping the server (it drains first)")
    failure = switch_to(new, left)
    entry = {
        "sha": target,
        "from": current,
        "slot": new.name,
        "at": time.time(),
        "seconds": round(time.time() - t0),
    }
    if failure is None:
        state["deployed"] = target
        mark_deployable(state, target, new)
        state["history"].append({**entry, "result": "deployed"})
        save_state(state)
        log(f"{target[:12]}: deployed from {new.name} in {entry['seconds']} s (was {current[:12]})")
        return 0

    log(f"{target[:12]}: FAILED ({failure}); rolling back to {current[:12]} in {live.name}")
    back = switch_to(
        live, max(PASS_BUDGET_S - (time.monotonic() - started) - HEALTH_TIMEOUT_S, 60.0)
    )
    state["refused"][target] = f"deploy failed: {failure}"
    state["history"].append({**entry, "result": "rolled back", "error": failure})
    save_state(state)
    if back:
        log(f"ROLLBACK FAILED too ({back}): the server is down; see journalctl -u blinky-server")
    return 1


def accept(sha_prefix: str, reason: str) -> int:
    state = load_state()
    state.setdefault("accepted", {})
    full = run("git", "rev-parse", "--verify", f"{sha_prefix}^{{commit}}", cwd=live_slot()).strip()
    state["accepted"][full] = reason
    state["refused"].pop(full, None)
    save_state(state)
    log(f"{full[:12]}: accepted ({reason}); the next pass deploys it if it is master's head")
    return 0


def init() -> int:
    """First install (setup.sh): slot a at origin/master, and ~/blinky-deploy pointing at it."""
    if LINK.exists() or LINK.is_symlink():
        log(f"{LINK} exists (-> {LINK.resolve()}); nothing to do")
        return 0
    run("git", "fetch", *FETCH, cwd=DEV_CLONE, timeout=300)
    sha = run("git", "rev-parse", f"origin/{BRANCH}", cwd=DEV_CLONE).strip()
    prepare(SLOTS[0], sha)
    point_at(SLOTS[0])
    run("git", "update-ref", DEPLOYABLE_REF, sha, cwd=SLOTS[0])
    log(f"{LINK} -> {SLOTS[0].name} at {sha[:12]}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="gate the latest master; change nothing")
    ap.add_argument("--status", action="store_true", help="print the deploy state")
    ap.add_argument(
        "--accept",
        nargs=2,
        metavar=("SHA", "REASON"),
        help="deploy a commit the gate refused (recorded with the reason)",
    )
    ap.add_argument("--init", action="store_true", help="first install, from setup.sh")
    a = ap.parse_args(argv)
    if a.init:
        return init()
    if a.status:
        print(json.dumps(load_state(), indent=2))
        return 0
    if a.accept:
        return accept(*a.accept)
    return deploy_once(a.dry_run)


if __name__ == "__main__":
    sys.exit(main())
