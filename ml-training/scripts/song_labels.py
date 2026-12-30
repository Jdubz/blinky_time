#!/usr/bin/env python3
"""Drum labels for the new training songs (whole songs), made on the Spark as the songs are downloaded.

For each song: its drum stem (`separate`), then the corrected labels from the mix and the stem
(`adtof_corpus_job.py`, the job that labelled the 30 s clips, one input per song). Everything is
resumable: rerun it and it carries on.

  run [--limit N | --only SONG ...] [--minutes M]   submit what's ready and record what finished, until every listed song has
                                  labels, or M minutes have passed
  status                          how far it is, and what failed

What a song's labels depend on is recorded with them, so they are redone only when the labelling method
changes. The detector's own output (onsets, hit history, pattern lock) is never stored here: it changes
with the firmware and is made again from the audio.

The songs stay on the build host. `--songs HOST:DIR` names its folder: `selection.json` (the approved list),
`excluded.json` ({song: why it must not be used}) and `<source>.jsonl` + `<source>/` for each source. A song
is copied here only to be uploaded, then removed.

Ledgers: ~/.local/share/blinky/songs/{stems,labels}.jsonl. Configuration: adtof_corpus_submit.py's.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath

ML = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ML))

from scripts import adtof_corpus_submit as S

DIR = Path.home() / ".local" / "share" / "blinky" / "songs"
SOURCES = ("fma", "jamendo")
OUTPUT_PREFIX = "blinky/song-labels"
STEMS_QUEUED = 20  # `separate` runs one at a time: a deeper queue only costs the Spark (my-spark api.md)
BATCH = 20  # songs per labelling job
POLL_S = 60
OUTAGE_S = 1800  # how long the job API may fail before the run gives up
# ADTOF's network runs on cuDNN, which refuses more than 65,535 frames (655 s at 100 a second), and the failure takes
# the whole batch with it. Longer songs aren't used.
MAX_SECONDS = 650
# The files that decide a label. A change to any of them makes the labels out of date.
METHOD = ("scripts/adtof_labels.py", "blinky_scoring/adtof_adapt.py", "blinky_scoring/adtof_adapt_model.json",
          "blinky_scoring/adtof_refine.py")


# --- the songs ------------------------------------------------------------------------------------


def song_id(row: dict) -> str:
    """fma-000123, jamendo-1054101: unique across sources, and the file name the job sees."""
    return f"{row['source']}-{row['file'].split('.')[0]}"


def in_order(selection: list[dict], rows: dict[tuple[str, str], dict], excluded: dict[str, str]) -> list[dict]:
    """The downloaded, approved songs of at most MAX_SECONDS, the styles in turn, so any first N are balanced."""
    by_style: dict[str, list[dict]] = defaultdict(list)
    for s in selection:
        row = rows.get((s["source"], str(s["id"])))
        if row is None:
            continue  # not downloaded yet
        song = {**row, "style": s["style"], "song": song_id(row)}
        if song["song"] not in excluded and song["duration"] <= MAX_SECONDS:
            by_style[s["style"]].append(song)
    out: list[dict] = []
    for k in range(max(map(len, by_style.values()), default=0)):
        out += [v[k] for _, v in sorted(by_style.items()) if k < len(v)]
    return out


def ssh(host: str, *cmd: str) -> bytes:
    return subprocess.run(["ssh", "-n", host, *cmd], capture_output=True, check=True, timeout=120).stdout


def songs(where: str) -> tuple[list[dict], int]:
    """(the downloaded songs in order, how many of the list are still to download)."""
    host, _, d = where.partition(":")
    rows = {}
    for src in SOURCES:
        for line in ssh(host, "cat", f"{d}/{src}.jsonl").decode().splitlines():
            r = json.loads(line)
            rows[(r["source"], str(r["id"]))] = r
    selection = json.loads(ssh(host, "cat", f"{d}/selection.json"))
    missing = sum((s["source"], str(s["id"])) not in rows for s in selection)
    return in_order(selection, rows, json.loads(ssh(host, "cat", f"{d}/excluded.json"))), missing


def upload(client, where: str, song: dict) -> str:
    """The song into the Spark's store, checked against its recorded sha256; returns its key."""
    with tempfile.TemporaryDirectory() as tmp:
        f = Path(tmp) / f"{song['song']}.mp3"
        subprocess.run(["scp", "-q", f"{where}/{song['source']}/{song['file']}", str(f)], check=True, timeout=300)
        got = hashlib.sha256(f.read_bytes()).hexdigest()
        if got != song["sha256"]:
            raise SystemExit(f"{song['song']}: sha256 {got[:12]} is not the recorded {song['sha256'][:12]}")
        return client.upload(f)


# --- the labelling jobs ---------------------------------------------------------------------------


def method_id() -> str:
    """The sha256 of the files that decide a label, at the bundle's commits."""
    h = hashlib.sha256()
    pin = S.git("rev-parse", "HEAD:corpus").decode().strip()
    for f in METHOD:
        ours = not f.startswith("blinky_scoring/")
        ref = f"HEAD:ml-training/{f}" if ours else f"{pin}:{f}"
        h.update(S.git("show", ref, cwd=S.REPO if ours else S.REPO / "corpus"))
    return h.hexdigest()


def label_inputs(batch: list[dict]) -> tuple[dict[str, str], list[str]]:
    """One audio and one stems input per song. A song's file keeps its name; a stem is always drums.wav,
    so --prefix names its song."""
    inputs, args = {}, []
    for i, r in enumerate(batch):
        n = "" if i == 0 else f"_{i + 1}"
        inputs[f"audio{n}"] = f"{PurePosixPath(r['audio']).parent}/"
        inputs[f"stems{n}"] = f"{PurePosixPath(r['stem']).parent}/"
        args.append(f"--prefix=stems{n}={r['song']}")
    return inputs, args


def submit_labels(c, batch: list[dict], method: str, bundle: dict, ledger) -> None:
    inputs, args = label_inputs(batch)
    key = "songs-" + hashlib.sha256(json.dumps([method, inputs], sort_keys=True).encode()).hexdigest()[:32]
    resp = c.submit({"type": "gpu_task",
                     "payload": {"code": bundle["code"], "entry_point": S.ENTRY_POINT, "args": args, "inputs": inputs,
                                 "outputs": {"labels": True}, "runtime": S.RUNTIME, "output_prefix": OUTPUT_PREFIX},
                     "memory_estimate_gb": S.MEMORY_GB, "priority": S.PRIORITY, "idempotency_key": key,
                     "name": f"blinky song labels ({len(batch)})"})
    ledger.append({"idempotency_key": key, "job_id": resp["id"], "songs": [r["song"] for r in batch],
                   "method": method, "commit": bundle["commit"], "corpus": bundle["corpus"],
                   "code_sha256": bundle["sha256"], "submitted_at": time.time()})


def settle_labels(c, ledger) -> None:
    """Record every labelling job that ended. A success must have published each of its songs."""
    from blinky_server.spark.client import NotFound
    for r in ledger.records().values():
        if r.get("outcome"):
            continue
        row = {"idempotency_key": r["idempotency_key"], "job_id": r["job_id"], "at": time.time()}
        try:
            j = c.job(r["job_id"])
        except NotFound:
            ledger.append({**row, "event": "lost"})
            continue
        if j.get("state") not in S.TERMINAL:
            continue
        artifacts = (j.get("result") or {}).get("artifacts") or []
        names = {PurePosixPath(x).name for x in artifacts}
        missing = [s for s in r["songs"] if f"{s}.kick_weighted.json" not in names]
        if j["state"] == "succeeded" and not missing:
            ledger.append({**row, "event": "succeeded", "artifacts": artifacts})
        else:
            ledger.append({**row, "event": "failed", "state": j["state"],
                           "error": j.get("error") or f"no labels published for {missing}"})


STEPS = ("stem", "stem_running", "label", "label_running", "done", "failed")


def progress(todo: list[dict], stems: dict[str, dict], labels: list[dict], method: str,
             retry: frozenset[str] = frozenset()) -> dict[str, list[dict]]:
    """Each song under its next step (STEPS). A failed song is reported and left, unless its labelling job is in
    `retry` (--retry-failed)."""
    state = {}
    for r in labels:
        if r["method"] == method and r["job_id"] not in retry:
            s = {"succeeded": "done", None: "label_running"}.get(r.get("outcome"), "failed")
            state.update({x: s for x in r["songs"]})
    out: dict[str, list[dict]] = {k: [] for k in STEPS}
    for song in todo:
        rec = stems.get(song["sha256"])
        if rec is None:
            out["stem"].append(song)
        elif rec.get("outcome") is None:
            out["stem_running"].append(song)
        elif rec["outcome"] != "succeeded":
            out["failed"].append(song)
        else:
            out[state.get(song["song"], "label")].append({**song, "audio": rec["audio"], "stem": rec["stems"]["drums"]})
    return out


def batches(ready: list[dict], more_coming: bool) -> list[list[dict]]:
    """Full batches, and the last short one only when nothing more is coming."""
    cut = [ready[i:i + BATCH] for i in range(0, len(ready), BATCH)]
    return cut[:-1] if cut and more_coming and len(cut[-1]) < BATCH else cut


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=("run", "status"))
    ap.add_argument("--songs", required=True, metavar="HOST:DIR")
    ap.add_argument("--limit", type=int, default=0, help="only the first N songs (balanced by style)")
    ap.add_argument("--only", nargs="+", metavar="SONG", help="only these songs, e.g. fma-000123")
    ap.add_argument("--minutes", type=float, default=0, help="stop after this long (default: when all are done)")
    ap.add_argument("--retry-failed", action="store_true", help="label the songs of the failed labelling jobs again")
    a = ap.parse_args()
    c = S.client()
    from blinky_server.spark.client import NotFound, Refused, SparkError
    from blinky_server.spark.ledger import Ledger
    from blinky_server.spark.service import SparkService
    stems, labels = Ledger(DIR / "stems.jsonl"), Ledger(DIR / "labels.jsonl")
    svc = SparkService(c, stems, [], train_ledger=Ledger(DIR / "train.jsonl"))
    method, start = method_id(), time.monotonic()
    retry = frozenset(r["job_id"] for r in labels.records().values()
                      if a.retry_failed and r.get("outcome") not in (None, "succeeded"))
    bundle: dict = {}
    down_since = None
    while True:
        code = None
        try:
            code = step(a, c, svc, stems, labels, method, retry, bundle)
            down_since = None
        except (NotFound, Refused):
            raise
        except SparkError as e:  # unreachable, or a 5xx: every submission is in the ledger, so the next pass carries on
            down_since = down_since or time.monotonic()
            print(time.strftime("%H:%M"), f"the job API failed: {e}", file=sys.stderr, flush=True)
            if a.cmd == "status" or time.monotonic() - down_since > OUTAGE_S:
                raise
        if code is not None:
            return code
        if a.minutes and time.monotonic() - start > a.minutes * 60:
            return 0
        time.sleep(POLL_S)


def step(a, c, svc, stems, labels, method: str, retry: frozenset[str], bundle: dict) -> int | None:
    """One pass: record what ended, submit what's ready. The exit code when there is nothing left to do."""
    if a.cmd == "run":
        svc.reconcile()
        settle_labels(c, labels)
    todo, undownloaded = songs(a.songs)
    if a.only:
        todo, undownloaded = [s for s in todo if s["song"] in a.only], 0
        if len(todo) != len(set(a.only)):
            raise SystemExit("not downloaded, excluded, too long or not on the list: "
                             f"{set(a.only) - {s['song'] for s in todo}}")
    if a.limit:
        todo, undownloaded = todo[:a.limit], max(0, min(undownloaded, a.limit - len(todo)))
    p = progress(todo, {r["sha256"]: r for r in stems.records().values()}, list(labels.records().values()), method,
                 retry)
    counts = {"undownloaded": undownloaded, **{k: len(v) for k, v in p.items()}}
    print(time.strftime("%H:%M"), json.dumps(counts), flush=True)
    if a.cmd == "status":
        print(json.dumps({"failed": [s["song"] for s in p["failed"]],
                          "done_by_style": Counter(s["style"] for s in p["done"])}))
        return 0
    more = bool(undownloaded or p["stem"] or p["stem_running"])
    for batch in batches(p["label"], more):
        if not bundle:
            bundle.update(S.current_bundle(c))
        submit_labels(c, batch, method, bundle, labels)
    known = stems.records()
    for s in p["stem"][:max(0, STEMS_QUEUED - len(p["stem_running"]))]:
        svc.submit_separate(f"{s['source']}/{s['file']}", s["sha256"], lambda s=s: upload(c, a.songs, s), s["song"],
                            "htdemucs", ["drums"], None, known, {"song": s["song"]})
    if not (more or p["label"] or p["label_running"]):
        print(json.dumps({"failed": [s["song"] for s in p["failed"]]}))
        return 1 if p["failed"] else 0
    return None


if __name__ == "__main__":
    sys.exit(main())
