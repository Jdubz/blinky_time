#!/usr/bin/env python3
"""Submit ADTOF refined labelling of the training corpus to the Spark, in resumable batches.

Each batch is one `gpu_task` running `adtof_corpus_job.py` (in the torch-cu130 image, the one that
prepares features) over the clips under one or more key prefixes of `datasets/blinky-corpus/audio/`.
The code bundle is `ml-training/` at a commit plus blinky-corpus's `blinky_scoring/` at the commit the
`corpus` submodule pins, built byte-identically (sorted, fixed mtimes) so the job's `code_sha256` names it.

  plan                                list the batches (two-digit id prefixes) from the store's manifest
  submit PREFIX [PREFIX ...]          one job over those prefixes (e.g. `0101 0140 0159` for a pilot)
         [--stems] [--limit N] [--name NAME]
  all [--stems]                       one job per two-digit prefix not already submitted and live
  status                              every job in the ledger, with its state

Batches are idempotent: the key is the bundle's sha256, the prefixes and the options, so a resubmit
re-attaches to a live or finished job, and a failed one starts fresh. The ledger is
~/.local/share/blinky/adtof_corpus.jsonl. Submits at priority 0 (the platform's ceiling for blinky;
anything lower makes the job the first eviction victim, blinky-server spark/service.py).

Configuration: SPARK_JOB_API and SPARK_API_KEY, from the environment or ~/.config/blinky/spark.env.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import time
from collections import Counter
from pathlib import Path

ML = Path(__file__).resolve().parents[1]
REPO = ML.parent
sys.path.insert(0, str(REPO / "blinky-server"))

AUDIO_PREFIX = "datasets/blinky-corpus/audio/"  # flat <id>.mp3 (the store's MANIFEST.json; docs/ML_STORAGE_LAYOUT.md)
STEMS_PREFIX = "datasets/blinky-stems/htdemucs/"
MANIFEST = "datasets/blinky-corpus/MANIFEST.json"
OUTPUT_PREFIX = "blinky/adtof-labels-v2"
ENTRY_POINT = "adtof_corpus_job.py"
RUNTIME = "torch-cu130"
MEMORY_GB = 8.0  # the platform's gpu_task floor; ADTOF peaks under 0.4 GiB GPU (my-spark api.md, transcribe)
PRIORITY = 0
LEDGER = Path.home() / ".local" / "share" / "blinky" / "adtof_corpus.jsonl"
CONFIG = Path.home() / ".config" / "blinky" / "spark.env"
MTIME = 1700000000


def config(key: str) -> str:
    if os.environ.get(key):
        return os.environ[key]
    if CONFIG.is_file():
        for line in CONFIG.read_text().splitlines():
            k, sep, v = line.partition("=")
            if sep and k.strip() == key and not k.lstrip().startswith("#"):
                return v.strip().strip('"').strip("'")
    raise SystemExit(f"{key} is not set in the environment or in {CONFIG}")


def client():
    from blinky_server.spark.client import Client
    return Client(config("SPARK_JOB_API"), config("SPARK_API_KEY"), timeout=120)


def git(*args: str, cwd: Path = REPO) -> bytes:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout


def build_bundle(out: Path) -> dict:
    """ml-training/ at HEAD plus corpus/blinky_scoring/ at the pinned submodule commit, as a
    reproducible tar.gz. Refuses uncommitted changes in ml-training/."""
    if git("status", "--porcelain", "--untracked-files=no", "--", "ml-training").strip():
        raise SystemExit("ml-training/ has uncommitted changes: commit them so the bundle is a commit")
    commit = git("rev-parse", "HEAD").decode().strip()
    pin = git("rev-parse", "HEAD:corpus").decode().strip()
    trees = [(tarfile.open(fileobj=io.BytesIO(git("archive", "--format=tar", f"{commit}:ml-training"))), "")]
    corpus_tar = git("archive", "--format=tar", f"{pin}:blinky_scoring", cwd=REPO / "corpus")
    trees.append((tarfile.open(fileobj=io.BytesIO(corpus_tar)), "blinky_scoring/"))
    members = []
    for tf, prefix in trees:
        for m in tf.getmembers():
            if m.isfile():
                members.append((prefix + m.name, tf.extractfile(m).read(), m.mode & 0o777))
    members.sort()
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, data, mode in members:
            ti = tarfile.TarInfo(name)
            ti.size, ti.mtime, ti.mode, ti.uid, ti.gid, ti.uname, ti.gname = len(data), MTIME, mode, 0, 0, "", ""
            tar.addfile(ti, io.BytesIO(data))
    gz = io.BytesIO()
    with gzip.GzipFile(fileobj=gz, mode="wb", mtime=0) as g:
        g.write(raw.getvalue())
    out.write_bytes(gz.getvalue())
    return {"path": str(out), "sha256": hashlib.sha256(gz.getvalue()).hexdigest(), "commit": commit, "corpus": pin,
            "files": len(members)}


def ledger() -> list[dict]:
    if not LEDGER.is_file():
        return []
    return [json.loads(line) for line in LEDGER.read_text().splitlines() if line.strip()]


def record(row: dict) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a") as f:
        f.write(json.dumps(row) + "\n")


TERMINAL = ("succeeded", "failed", "canceled")


def job_state(c, row: dict, outcomes: dict[str, str]) -> str:
    """A job's state from the Spark, recording a terminal one in the ledger; the recorded outcome once the
    Spark has pruned the job (24 h after it ends), or "unknown" if it ended unrecorded."""
    from blinky_server.spark.client import NotFound
    if row["job_id"] in outcomes:
        return outcomes[row["job_id"]]
    try:
        state = c.job(row["job_id"]).get("state") or "unknown"
    except NotFound:
        return "unknown"
    if state in TERMINAL:
        record({"t": time.time(), "job_id": row["job_id"], "outcome": state})
        outcomes[row["job_id"]] = state
    return state


def manifest_clips(c) -> list[str]:
    m = json.loads(c.get_artifact(MANIFEST, 256 * 1024 * 1024))
    return sorted(f["key"][len(AUDIO_PREFIX):-4] for f in m["files"]
                  if f["key"].startswith(AUDIO_PREFIX) and f["key"].endswith(".mp3"))


def batch_key(sha: str, prefixes: list[str], stems: bool, limit: int) -> str:
    return "adtof-v2-" + hashlib.sha256(json.dumps([sha, sorted(prefixes), stems, limit]).encode()).hexdigest()[:32]


def current_bundle(c) -> dict:
    """The bundle for HEAD, uploaded once per sha (inputs/ is never reaped)."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        b = build_bundle(Path(tmp) / "adtof-labels-bundle.tar.gz")
        b["code"] = next((r["code"] for r in ledger() if r.get("code_sha256") == b["sha256"]), None) \
            or c.upload(Path(b["path"]))
    return b


def submit(c, prefixes: list[str], stems: bool, limit: int, name: str | None, b: dict | None = None) -> dict:
    b = b or current_bundle(c)
    code = b["code"]
    inputs = {("audio" if i == 0 else f"audio_{i + 1}"): AUDIO_PREFIX + p for i, p in enumerate(prefixes)}
    if stems:
        inputs.update({("stems" if i == 0 else f"stems_{i + 1}"): STEMS_PREFIX + p for i, p in enumerate(prefixes)})
    key = batch_key(b["sha256"], prefixes, stems, limit)
    # Staging strips each input's key prefix from the names (audio/0101 -> 010100.mp3 arrives as 00.mp3):
    # the job puts it back.
    args = [f"--prefix={name}={key_prefix.rsplit('/', 1)[1]}" for name, key_prefix in inputs.items()]
    args += ["--limit", str(limit)] if limit else []
    resp = c.submit({"type": "gpu_task",
                     "payload": {"code": code, "entry_point": ENTRY_POINT,
                                 "args": args,
                                 "inputs": inputs, "outputs": {"labels": True}, "runtime": RUNTIME,
                                 "output_prefix": OUTPUT_PREFIX},
                     "memory_estimate_gb": MEMORY_GB, "priority": PRIORITY, "idempotency_key": key,
                     "name": name or f"blinky adtof labels v2 {' '.join(prefixes)}"})
    row = {"t": time.time(), "job_id": resp["id"], "state": resp.get("state"), "reattached": resp.get("reattached"),
           "priority": resp.get("priority"), "priority_clamped": resp.get("priority_clamped"),
           "prefixes": prefixes, "stems": stems, "limit": limit, "idempotency_key": key, "code": code,
           "code_sha256": b["sha256"], "commit": b["commit"], "corpus": b["corpus"]}
    record(row)
    return row


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("plan")
    s = sub.add_parser("submit")
    s.add_argument("prefixes", nargs="+")
    s.add_argument("--stems", action="store_true")
    s.add_argument("--limit", type=int, default=0)
    s.add_argument("--name")
    al = sub.add_parser("all")
    al.add_argument("--stems", action="store_true")
    sub.add_parser("status")
    a = ap.parse_args()
    c = client()
    if a.cmd == "plan":
        n = Counter(x[:2] for x in manifest_clips(c))
        print(json.dumps({"clips": sum(n.values()), "batches": dict(sorted(n.items()))}, indent=1))
    elif a.cmd == "submit":
        print(json.dumps(submit(c, a.prefixes, a.stems, a.limit, a.name), indent=1))
    elif a.cmd == "all":
        # A batch is done or in hand only for this exact bundle and options (its idempotency key): a pilot
        # (--limit), a run without stems or an older bundle doesn't count.
        b = current_bundle(c)
        rows = [r for r in ledger() if "prefixes" in r]
        outcomes = {r["job_id"]: r["outcome"] for r in ledger() if "outcome" in r}
        live = {r["idempotency_key"] for r in rows
                if job_state(c, r, outcomes) in ("queued", "running", "succeeded")}
        for p in sorted({x[:2] for x in manifest_clips(c)}):
            if batch_key(b["sha256"], [p], a.stems, 0) not in live:
                r = submit(c, [p], a.stems, 0, None, b)
                print(p, r["job_id"], r["state"], flush=True)
    elif a.cmd == "status":
        from blinky_server.spark.client import NotFound
        outcomes = {r["job_id"]: r["outcome"] for r in ledger() if "outcome" in r}
        for r in (r for r in ledger() if "prefixes" in r):
            try:
                j = c.job(r["job_id"])
            except NotFound:
                j = {"state": outcomes.get(r["job_id"], "unknown"), "note": "pruned by the Spark"}
            if j.get("state") in TERMINAL and r["job_id"] not in outcomes:
                record({"t": time.time(), "job_id": r["job_id"], "outcome": j["state"]})
                outcomes[r["job_id"]] = j["state"]
            res = j.get("result") or {}
            print(json.dumps({"job": r["job_id"], "prefixes": r["prefixes"], "stems": r["stems"], "limit": r["limit"],
                              "state": j.get("state"), "hold": j.get("hold_reason"), "progress": j.get("progress"),
                              "artifacts": len(res.get("artifacts") or []), "note": j.get("note"),
                              "error": (j.get("error") or "")[:300]}))


if __name__ == "__main__":
    main()
