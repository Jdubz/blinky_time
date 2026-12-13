"""Tracker studies (studies.py; docs/DEV_LOOP.md, "Studies"): the inputs' forms, the api's trust,
the worker's run of the commit's own script and the results' way back."""

import io
import json
import tarfile

import pytest
from conftest import run_git

from blinky_build import studies

SCRIPT = """#!/usr/bin/env bash
set -euo pipefail
echo "study $STUDY base ${BASE:-none} features ${FEATURES:-none}"
echo "corpus $(cat corpus/edm/track.json)"
echo "the base is $(git rev-parse --short=12 "origin/${BASE:-staging}")"
echo partial > "$1/study.txt"
ln -s /etc/passwd "$1/link"
[ "$STUDY" != broken ] || exit 1
echo '{"f": 0.5}' > "$1/study.json"
"""


@pytest.fixture
def ready(remote):
    """The firmware with the study script, and a corpus main ahead of the firmware's pin."""
    work = remote.corpus_bare.parent / "corpus-work"
    run_git(work, "reset", "-q", "--hard", remote.corpus_pin)
    (work / "edm/track.json").write_text('{"bpm": 174}\n')
    run_git(work, "commit", "-q", "-am", "a review")
    remote.corpus_main = run_git(work, "rev-parse", "HEAD")
    run_git(work, "push", "-q", str(remote.corpus_bare), "HEAD:refs/heads/main")
    remote.commit_file("scripts/ci/tracker_study.sh", SCRIPT, "the study script")
    remote.push()
    return remote


def post(client, sha, repo="Jdubz/blinky-firmware", **inputs):
    body = json.dumps({"repo": repo, "sha": sha, "inputs": inputs}).encode()
    return client.req("POST", "/v1/studies", body, "application/json")


def view(client, b):
    return client.req("GET", f"/v1/studies/{b['id']}")[1]


def results(client, b):
    code, data = client.req("GET", f"/v1/studies/{b['id']}/results", raw=True)
    if code != 200:
        return code, None
    tar = tarfile.open(fileobj=io.BytesIO(data))
    return code, {m.name: m for m in tar.getmembers()}


def test_a_study_runs_the_commits_script_on_the_corpus_main(client, service, ready, worker_env):
    w = worker_env(role="study")
    code, b = post(client, ready.head(), study="contribution", features="K_snare,K", base="staging")
    assert code == 202 and b["corpus"] == ready.corpus_main != ready.corpus_pin
    assert results(client, b)[0] == 409  # not yet
    assert w.run_once()
    v = view(client, b)
    assert (v["state"], v["conclusion"]) == ("done", "success"), v
    assert v["study"] == {"study": "contribution", "features": "K_snare,K", "base": "staging"}
    assert "study contribution base staging features K_snare,K" in v["log_tail"]
    assert 'corpus {"bpm": 174}' in v["log_tail"]
    assert f"the base is {ready.head()[:12]}" in v["log_tail"]  # the branch heads are there
    code, files = results(client, b)
    assert code == 200 and {"study/study.txt", "study/study.json"} <= set(files)
    assert files["study/link"].issym()  # a link stays a link: nothing of the worker's is read
    job = service.cfg.jobs / b["id"]
    assert not (job / "src").exists() and not (job / "corpus").exists()


def test_a_failed_study_says_so_and_still_gives_what_it_wrote(client, ready, worker_env):
    _, b = post(client, ready.head(), study="broken")
    worker_env(role="study").run_once()
    assert (view(client, b)["state"], view(client, b)["conclusion"]) == ("done", "failure")
    code, files = results(client, b)
    assert code == 200 and "study/study.json" not in files and "study/study.txt" in files


def test_a_commit_without_the_script_is_no_verdict(client, remote, ready, worker_env):
    _, b = post(client, remote.tip, study="contribution")
    worker_env(role="study").run_once()
    v = view(client, b)
    assert v["state"] == "failed" and "merge staging" in v["error"] and v["conclusion"] is None
    assert results(client, b)[0] == 404


def test_a_study_is_always_a_new_run_and_only_its_own_worker_takes_it(client, ready, worker_env):
    _, a = post(client, ready.head(), study="contribution")
    _, b = post(client, ready.head(), study="contribution")
    assert a["id"] != b["id"]
    assert not worker_env(role="build").run_once() and not worker_env(role="check").run_once()
    # Not a check or a build by another path.
    assert client.req("GET", f"/v1/checks/{a['id']}")[0] == 404
    assert client.req("GET", f"/v1/builds/{a['id']}")[0] == 404
    assert client.req("GET", f"/v1/builds/{a['id']}/package")[0] == 404
    assert client.req("GET", f"/v1/studies/{a['id']}/other")[0] == 404


def test_a_fork_commit_is_refused_and_so_is_no_token(client, ready):
    assert post(client, ready.fork, study="contribution")[0] == 403
    assert post(client, ready.head(), repo="someone/fork", study="contribution")[0] == 400
    req = {"repo": "Jdubz/blinky-firmware", "sha": ready.head(), "inputs": {"study": "x"}}
    code, _ = client.req("POST", "/v1/studies", json.dumps(req).encode(), "application/json",
                         token=None)
    assert code == 401
    assert client.req("GET", "/v1/studies/x/results", token=None)[0] == 401


@pytest.mark.parametrize(
    "inputs",
    [
        {}, None, [], {"study": 3}, {"study": "a b"}, {"study": "../x"}, {"study": "x\n"},
        {"study": "x", "base": "-x"}, {"study": "x", "base": "a..b"}, {"study": "x", "base": "a b"},
        {"study": "x", "fps": "60;id"}, {"study": "x", "features": "$(id)"},
        {"study": "x", "shifts": "0 1"}, {"study": "x", "PATH": "/tmp"},
    ],
)
def test_bad_inputs_are_refused(inputs):
    with pytest.raises(ValueError):
        studies.parse(inputs)


def test_the_inputs_become_the_scripts_environment():
    inputs = {"study": "contribution", "fps": "60", "shifts": "0,-0.5", "features": ""}
    want = {"STUDY": "contribution", "FPS": "60", "SHIFTS": "0,-0.5", "FEATURES": ""}
    assert studies.environment(inputs) == want
