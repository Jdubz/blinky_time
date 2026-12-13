#!/usr/bin/env python3
"""One tracker study of a pushed blinky-firmware commit on the build service (docs/DEV_LOOP.md,
"Studies"), from the test box, which only asks and collects:

    tracker_study.py contribution --features K_snare,K --shifts 0
    tracker_study.py before_after --ref fix/x --base staging --out ~/notes/x
    tracker_study.py --collect ID           # a study started earlier

The study runs the commit's own scripts/ci/tracker_study.sh on the corpus's current main: the
harnesses, the test gate, then the study. This waits for it (or returns at once with --no-wait),
unpacks the results into --out (default: a directory under ~/.cache/blinky/studies/) and prints
study.txt's results. Exit codes: 0 the study ran, 1 it or its test gate failed, 2 it couldn't run
(the service down or refusing: run the same study on GitHub, the message has the command), 3 still
running at the deadline: collect it later.

Stdlib only.
"""

from __future__ import annotations

import argparse
import io
import re
import shlex
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

from dev import BuildService, DevError, Unreachable, build_config
from staging import GH_REPO, gh

POLL_S = 30
DEADLINE_MIN = 270  # the service's own limit for a study, and a wait behind another
CACHE = Path.home() / ".cache" / "blinky" / "studies"
OPTIONS = ("base", "fps", "features", "shifts")


def resolve(ref: str) -> str:
    """The commit GitHub has at ``ref`` (a branch or a sha): what the service can run."""
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        return ref
    return gh("api", f"repos/{GH_REPO}/commits/{ref}", "--jq", ".sha").strip()


def on_github(ref: str, inputs: dict[str, str]) -> str:
    args = [x for k, v in inputs.items() for x in ("-f", f"{k}={v}")]
    return shlex.join(
        ["gh", "workflow", "run", "tracker-study.yml", "-R", GH_REPO, "--ref", ref, *args]
    )


def unpack(data: bytes, out: Path) -> list[str]:
    """The study's files into ``out``: written by the commit's code, so unpacked with tarfile's
    "data" filter (nothing outside ``out``, no links out of it, no devices)."""
    out.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for m in tar.getmembers():
            _, _, m.name = m.name.partition("/")  # study/x -> x
            if m.name:
                tar.extract(m, out, filter="data")
    return sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file())


def results_text(text: str) -> str:
    """study.txt from its first heading on, as tracker-study.yml's summary shows it."""
    lines = text.splitlines()
    at = next((i for i, ln in enumerate(lines) if re.match(r"[A-Z][A-Z ]*[:(]", ln)), 0)
    return "\n".join(lines[at:])


def wait(svc: BuildService, study_id: str, polls: int) -> dict[str, Any] | None:
    """The study once it ended, or None after ``polls`` looks. The service being away for a
    while doesn't end the wait: the study goes on there."""
    for i in range(polls):
        if i:
            time.sleep(POLL_S)
        try:
            rec = svc.get_study(study_id)
        except Unreachable as e:
            print(e, file=sys.stderr, flush=True)
            continue
        if rec["state"] in ("done", "failed"):
            return rec
    return None


def collect(svc: BuildService, rec: dict[str, Any], out: Path) -> int:
    mins = float(rec.get("duration_s") or 0) / 60
    if rec["state"] == "failed":
        print(f"the study couldn't run: {rec.get('error')}", file=sys.stderr)
        return 2
    files = unpack(svc.study_results(rec["id"]), out)
    if rec.get("conclusion") != "success":
        print(rec.get("log_tail") or "", file=sys.stderr)
        print(f"FAILED after {mins:.0f} min (above, and {out})", file=sys.stderr)
        return 1
    print(results_text((out / "study.txt").read_text(errors="replace")))
    print(
        f"\n{rec['id']}: {rec['study']} of {rec['sha'][:12]} on corpus {str(rec['corpus'])[:12]}, "
        f"{mins:.0f} min\n{out}: {', '.join(files)}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("study", nargs="?", help="which study (tracker-study.yml lists them)")
    ap.add_argument("--ref", default="staging", help="a pushed branch or a full sha")
    for o in OPTIONS:
        ap.add_argument(f"--{o}")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--collect", metavar="ID", help="wait for a study started earlier")
    ap.add_argument("--no-wait", action="store_true")
    ap.add_argument("--deadline-min", type=float, default=DEADLINE_MIN)
    a = ap.parse_args(argv)
    if bool(a.study) == bool(a.collect):
        ap.error("give a study, or --collect ID")
    inputs = {o: v for o in OPTIONS if (v := getattr(a, o)) is not None}
    if a.study:
        inputs = {"study": a.study, **inputs}
    try:
        svc = BuildService(*build_config())
        study_id = a.collect or svc.submit_study(resolve(a.ref), inputs)["id"]
    except (DevError, RuntimeError) as e:  # RuntimeError: gh couldn't name the ref's commit
        print(f"{e}\nOn GitHub: {on_github(a.ref, inputs)}", file=sys.stderr)
        return 2
    again = f"{Path(__file__).name} --collect {study_id}"
    print(f"study {study_id}" + (f"; collect it with: {again}" if a.no_wait else ""), flush=True)
    if a.no_wait:
        return 0
    try:
        rec = wait(svc, study_id, 1 + int(a.deadline_min * 60 / POLL_S))
        if rec is None:
            print(f"still running; collect it with: {again}", file=sys.stderr)
            return 3
        return collect(svc, rec, a.out or CACHE / study_id)
    except DevError as e:
        print(e, file=sys.stderr)
        return 2
    except tarfile.TarError as e:
        print(f"study {study_id}: its results can't be unpacked safely: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
