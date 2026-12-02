#!/usr/bin/env python3
"""The Spark `gpu_task` entry point (#305): prep the dataset from the corpus, then train.

blinky-server bundles this tree and submits it (blinky_server/spark/, `spark_jobs.py train`). The
platform runs `python3 spark_entry.py <args>` in its runtime image with:

  SPARK_INPUT_CORPUS    the raw corpus (`datasets/blinky-corpus/`), read-only
  SPARK_OUTPUT_MODEL    where train.py writes the model; published on success
  SPARK_CHECKPOINT_DIR  preserved across a requeue; holds the prepared tensors and train.py's checkpoint

The prepared tensors are far too big for the store (about 200 GB at v36's size), so they are made
here, once per job, into the checkpoint dir. A requeued attempt finds them (or prep's own resume
manifest) and carries on. Prep is plain `scripts/prepare_dataset.py` and training is plain
`train.py`, run as children; this file only wires paths, progress and SIGTERM between them.

usage: spark_entry.py --config configs/X.yaml [--audio-dir audio] [--labels-dir DIR]
                      [--label-set label_sets/X.json] [--no-augment] [--prep-arg=ARG]...
                      [-- TRAIN_ARG...]
Corpus directories are relative to the corpus input. Left out, the config's `${BLINKY_DATA}` paths
apply, with BLINKY_DATA set to the corpus.

A config whose `labels.label_set` names a label set (scripts/label_set.py) trains on labels that
aren't in the corpus: the submission adds one input per labelling job (SPARK_INPUT_LABELS_<prefix>,
`spark_jobs.py train CONFIG --label-set ...`), and this assembles them into the config's
`kick_weighted_dir` before prep, refusing a superseded job, a clip in the audio dir without exactly
one label file, or labels from another generator. The set's record goes into spark_run.json.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from scripts import label_set
from scripts.supervision import PREEMPTED_EXIT, Preemption, Progress, fingerprint

HERE = Path(__file__).resolve().parent

# Not in the platform's runtime image yet: my-spark #1550. Checked first, so a job on an image
# without them fails in seconds instead of after staging and prep.
REQUIRED_MODULES = ("yaml", "librosa", "scipy", "tqdm")

PREP_DONE = ".prep_done.json"

# tqdm bars in prep write at most once a minute, to keep the log readable.
TQDM_MININTERVAL_S = "60"

# The platform's no-progress watchdog (1800 s) counts ONLY lines starting with `STEP `; other
# output, however much, does not reset it (my-spark _container_drive.drive; #315). Prep doesn't
# speak that, so supervise_prep turns its progress lines into STEP lines: the per-file
# `[train] 120/5000 files` and the merge's `[train] merged 3/40 shards`, both printed at least
# every 30 s while the phase moves. Any other prep output repeats the last STEP without
# advancing it. A phase that prints nothing for 1800 s is killed, as the watchdog intends.
PREP_PROGRESS = re.compile(r"^\s*\[(\w+)\] (?:merged )?(\d+)/(\d+) (files|shards)\b")


def fail(msg: str) -> int:
    print(f"ERROR: {msg}", file=sys.stderr, flush=True)
    return 1


def parse(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    train_args: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, train_args = argv[:i], argv[i + 1 :]
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", required=True, help="config path inside the bundle")
    ap.add_argument("--audio-dir", default=None, help="flat audio dir, relative to the corpus")
    ap.add_argument("--labels-dir", default=None, help="labels dir, relative to the corpus")
    ap.add_argument("--label-set", default=None,
                    help="the label set the submission staged (must be the config's labels.label_set)")
    ap.add_argument("--no-augment", action="store_true", help="prep without acoustic augmentation")
    ap.add_argument("--prep-arg", action="append", default=[],
                    help="passed to prepare_dataset.py verbatim (repeatable; --prep-arg=--seed)")
    return ap.parse_args(argv), train_args


def describe(corpus: Path) -> None:
    """Print the corpus's top two levels with file counts: the first thing to read when a path
    in the config doesn't match what was staged."""
    print(f"corpus {corpus}:", flush=True)
    for d in sorted(p for p in corpus.iterdir() if p.is_dir()):
        subs = sorted(p for p in d.iterdir() if p.is_dir())
        files = sum(1 for p in d.iterdir() if p.is_file())
        print(f"  {d.name}/ {files} files" + (f", dirs: {', '.join(s.name for s in subs)}"
                                              if subs else ""), flush=True)


def corpus_path(corpus: Path, rel: str | None, configured: str | None) -> Path | None:
    if rel is not None:
        return corpus / rel
    return Path(configured) if configured else None


def assemble_label_set(cfg: dict, requested: str | None, labels_dir_arg: str | None,
                       audio_dir: Path | None, environ: dict[str, str]) -> dict | None:
    """The config's label set, assembled from the staged labelling jobs into its kick_weighted_dir
    (label_set.assemble), checked against the clips in the audio dir. None when the config names no
    label set. Raises LabelSetError on any mismatch."""
    labels = cfg.get("labels") or {}
    configured = labels.get("label_set")
    if requested and requested != configured:
        raise label_set.LabelSetError(f"--label-set {requested}: the config's labels.label_set is "
                                      f"{configured!r}")
    if not configured:
        return None
    if labels_dir_arg is not None:
        raise label_set.LabelSetError("--labels-dir with a label set: the set decides which labels train")
    kw = labels.get("kick_weighted_dir")
    if labels.get("labels_type") != "kick_weighted" or not kw:
        raise label_set.LabelSetError("a label set needs labels_type kick_weighted and a kick_weighted_dir")
    if (cfg.get("data") or {}).get("labels_dir") != kw:
        raise label_set.LabelSetError(f"data.labels_dir must be the label set's dir, {kw}")
    if audio_dir is None or not audio_dir.is_dir():
        raise label_set.LabelSetError(f"the audio dir {audio_dir} is not in the corpus input")
    ls = label_set.load(HERE / configured)
    record = label_set.assemble(ls, label_set.staged_dirs(ls, environ), Path(kw),
                                label_set.audio_clips(audio_dir))
    print(f"LABELS {ls['name']}: {record['clips']} clips from {len(record['jobs'])} jobs into {kw}",
          flush=True)
    return record


def prep_progress(line: str) -> tuple[str, int, int] | None:
    """(phase, done, total) from one of prep's progress lines, else None."""
    m = PREP_PROGRESS.match(line)
    if m is None:
        return None
    split, done, total, unit = m.groups()
    phase = f"{split} {'merge' if unit == 'shards' else 'files'}"
    return phase, int(done), int(total)


class PrepSteps:
    """STEP lines for prep. Each phase (train files, train merge, val files, val merge) has its
    own total, so the job's progress moves within a phase instead of sitting at 0/1."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.phase: str | None = None
        self.done = 0
        self.progress = Progress(1, clock=clock)
        self.progress.report(0, force=True)  # prep is starting

    def line(self, text: str) -> None:
        got = prep_progress(text)
        if got is None:
            self.progress.report(self.done)  # rate-limited; never advances the count
            return
        phase, done, total = got
        if phase != self.phase or total != self.progress.total:
            self.phase, self.progress = phase, Progress(total, clock=self.clock)
            self.done = done
            self.progress.report(done, force=True)
            return
        self.done = done
        self.progress.report(done)


def supervise_prep(cmd: list[str], env: dict[str, str], preempt: Preemption) -> int:
    """Run prep, copy its output through, and turn its progress into STEP lines (PrepSteps).
    Prep has no SIGTERM handling of its own: on one, stop it and exit 42. Its resume manifest
    is in the checkpoint dir, so the requeued attempt carries on from the last completed file."""
    steps = PrepSteps()
    proc = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    pending = b""
    while True:
        if preempt.requested:
            proc.terminate()
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            preempt.exit_if_requested("during prep")
        ready, _, _ = select.select([fd], [], [], 1.0)
        if not ready:
            continue
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        sys.stdout.buffer.write(chunk)
        sys.stdout.flush()
        # Whole lines only: a read can end mid-line. tqdm's \r updates count as lines too.
        *lines, pending = (pending + chunk).replace(b"\r", b"\n").split(b"\n")
        for ln in lines:
            steps.line(ln.decode("utf-8", "replace"))
    if pending:
        steps.line(pending.decode("utf-8", "replace"))
    return proc.wait()


def run_train(cmd: list[str], env: dict[str, str]) -> int:
    """train.py speaks the contract itself (STEP lines, exit 42). Forward SIGTERM to it and pass
    its exit code on."""
    proc = subprocess.Popen(cmd, cwd=HERE, env=env)
    signal.signal(signal.SIGTERM, lambda s, f: proc.send_signal(signal.SIGTERM))
    return proc.wait()


def main(argv: list[str] | None = None) -> int:
    args, train_args = parse(sys.argv[1:] if argv is None else argv)
    preempt = Preemption().install()

    env_paths = {}
    for var in ("SPARK_INPUT_CORPUS", "SPARK_OUTPUT_MODEL", "SPARK_CHECKPOINT_DIR"):
        if not os.environ.get(var):
            return fail(f"{var} is unset: submit with the `corpus` input and the `model` output")
        env_paths[var] = Path(os.environ[var])
    corpus = env_paths["SPARK_INPUT_CORPUS"]
    model_dir = env_paths["SPARK_OUTPUT_MODEL"]
    ckpt = env_paths["SPARK_CHECKPOINT_DIR"]

    missing = [m for m in REQUIRED_MODULES if importlib.util.find_spec(m) is None]
    if missing:
        return fail(f"the runtime image lacks {', '.join(missing)}, which prep and train.py "
                    f"import (requested in my-spark #1550)")

    config = HERE / args.config
    if not config.is_file():
        return fail(f"config {args.config} is not in the bundle")
    describe(corpus)

    env = dict(os.environ)
    env.update({
        "BLINKY_DATA": str(corpus),
        "BLINKY_WORK": str(ckpt / "work"),
        "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True",  # as train_pipeline.sh
        "TQDM_MININTERVAL": TQDM_MININTERVAL_S,
        "NUMBA_CACHE_DIR": str(ckpt / "work" / "numba"),  # librosa's numba; /code is read-only
        "PYTHONUNBUFFERED": "1",
    })
    os.environ.update({"BLINKY_DATA": env["BLINKY_DATA"], "BLINKY_WORK": env["BLINKY_WORK"]})
    sys.path.insert(0, str(HERE))
    from scripts.audio import load_config

    cfg = load_config(str(config))
    data = cfg.get("data", {})
    augment = not args.no_augment
    dirs = {
        "audio": corpus_path(corpus, args.audio_dir, data.get("audio_dir")),
        "labels": corpus_path(corpus, args.labels_dir, data.get("labels_dir")),
        "rir": Path(data["rir_dir"]) if augment and data.get("rir_dir") else None,
        "noise": Path(data["noise_dir"]) if augment and data.get("noise_dir") else None,
    }
    if dirs["audio"] is None or dirs["labels"] is None:
        return fail("the config names no audio_dir/labels_dir; pass --audio-dir/--labels-dir")
    try:
        labels_record = assemble_label_set(cfg, args.label_set, args.labels_dir, dirs["audio"],
                                           dict(os.environ))
    except label_set.LabelSetError as e:
        return fail(str(e))
    # Prep silently skips a missing RIR or noise dir. On the Spark that would train on a
    # different augmentation than the config says, so every named dir must exist.
    absent = {k: str(v) for k, v in dirs.items() if v is not None and not v.is_dir()}
    if absent:
        return fail(f"not in the corpus input: {absent}. Pass the dirs relative to the corpus "
                    f"(see the listing above), or --no-augment")

    processed = ckpt / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    (ckpt / "work").mkdir(parents=True, exist_ok=True)
    prep_cmd = [sys.executable, "scripts/prepare_dataset.py", "--config", str(config),
                "--output-dir", str(processed),
                "--audio-dir", str(dirs["audio"]), "--labels-dir", str(dirs["labels"])]
    if augment:
        prep_cmd.append("--augment")
        if dirs["rir"] is not None:
            prep_cmd += ["--rir-dir", str(dirs["rir"])]
        if dirs["noise"] is not None:
            prep_cmd += ["--noise-dir", str(dirs["noise"])]
    prep_cmd += args.prep_arg
    prep_fp = fingerprint({"cmd": prep_cmd[1:], "cfg": cfg})

    done = processed / PREP_DONE
    if done.is_file():
        got = json.loads(done.read_text()).get("fingerprint")
        if got != prep_fp:
            return fail(f"{done} was written by a different prep ({got} != {prep_fp})")
        print(f"PREP already done ({done}); training", flush=True)
    else:
        print(f"PREP: {' '.join(prep_cmd[1:])}", flush=True)
        t0 = time.time()
        rc = supervise_prep(prep_cmd, env, preempt)
        if rc != 0:
            return fail(f"prepare_dataset.py exited {rc}")
        if not (processed / "X_train.npy").is_file():
            return fail("prepare_dataset.py exited 0 but wrote no X_train.npy")
        tmp = done.with_suffix(".tmp")
        tmp.write_text(json.dumps({"fingerprint": prep_fp, "cmd": prep_cmd[1:],
                                   "seconds": round(time.time() - t0)}, indent=2))
        tmp.replace(done)
    preempt.exit_if_requested("after prep")

    env["SPARK_INPUT_DATA"] = str(processed)
    rc = run_train([sys.executable, "train.py", "--config", str(config), *train_args], env)
    if rc != 0:
        if rc != PREEMPTED_EXIT:
            print(f"ERROR: train.py exited {rc}", file=sys.stderr, flush=True)
        return rc
    (model_dir / "spark_run.json").write_text(json.dumps({
        "config": args.config, "train_args": train_args, "prep": json.loads(done.read_text()),
        "job_id": os.environ.get("SPARK_JOB_ID"), "label_set": labels_record,
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
