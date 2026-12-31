#!/usr/bin/env python3
"""The hit nudge model's data and training job (blinky-firmware docs/HIT_NUDGE_DESIGN_2026_12.md).

  songs  --songs HOST:DIR OUT.csv      the labelled songs, split by artist into train, val and held
  labels SONGS.csv DIR                 each song's labels: <song>.labels.json (corrected), .mix.json and .stem.json
  pack   SONGS.csv ROWSDIR OUTDIR      nudge_data's <song>.csv files as rows-NNN.npz shards
  submit OUTDIR [-- ARG...]            upload the shards and run nudge_train.py on the Spark (gpu_task)
  status                               the training jobs
  fetch  JOB DIR                       a finished job's scores (unpacked for nudge_judge), weights and summary
  score  RUNDIR ROWSDIR OUTDIR         a fetched job's models on other rows of the same firmware (for nudge_sim)
  export RUNDIR RUN --say=SAY OUTDIR   a network as the firmware's hit_nudge_model_data.h and .cpp (blinky-things/audio/);
                                       SAY: yes,no,cut,half, as `nudge_sim constants` prints them

The rows between `labels` and `pack` are made by the firmware's C++ (tests/tracker/nudge_data.cpp), from each song after
the measured microphone path (mic_path.cpp). Configuration: adtof_corpus_submit.py's. Ledger:
~/.local/share/blinky/songs/nudge.jsonl.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

import numpy as np

ML = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ML))

import nudge_train as T

from scripts import adtof_corpus_submit as S
from scripts import song_labels as L

LEDGER = L.DIR / "nudge.jsonl"
ENTRY_POINT = "nudge_train.py"
OUTPUT_PREFIX = "blinky/nudge"
HELD, VAL = 200, 100  # songs, whole artists: "about 200 are held out" (the design, section 6)
SHARD_BYTES = 60 * 1024 * 1024  # POST /artifacts takes 64 MiB
SHARD_ROWS = 300_000
MEMORY_GB = 24.0  # 3.4 M rows x 200 inputs of 4 bytes, twice, and the runtime
FIELDS = ["song", "artist", "style", "part", "rank"]


def split(songs: list[dict]) -> list[dict]:
    """Artists in a fixed, unrelated order; the first ones' songs are held out, the next validate, the rest train, in that
    order (so the learning curve's sets are nested). One artist is never in two parts."""
    by: dict[str, list[dict]] = defaultdict(list)
    for s in songs:
        by[f"{s['source']}:{s['artist_id']}"].append(s)
    out: list[dict] = []
    n = {"held": 0, "val": 0, "train": 0}
    for artist in sorted(by, key=lambda x: hashlib.sha256(f"nudge-1:{x}".encode()).hexdigest()):
        part = "held" if n["held"] < HELD else "val" if n["val"] < VAL else "train"
        for s in sorted(by[artist], key=lambda x: x["song"]):
            out.append({"song": s["song"], "artist": artist, "style": s["style"], "part": part, "rank": n[part]})
            n[part] += 1
    return out


def read_songs(path: Path) -> list[dict]:
    with path.open() as f:
        r = csv.DictReader(f)
        if r.fieldnames != FIELDS:
            raise SystemExit(f"{path}: not a song list")
        return list(r)


def label_keys(rows: list[dict], method: str) -> dict[str, str]:
    """{song: its labels' key prefix} from the labelling ledger, for the current labelling method."""
    out = {}
    for r in rows:
        if r.get("outcome") == "succeeded" and r["method"] == method:
            for a in r["artifacts"]:
                p = PurePosixPath(a)
                if p.name.endswith(".kick_weighted.json"):
                    out[p.name.removesuffix(".kick_weighted.json")] = str(p.parent)
    return out


def three(doc: dict, act: np.ndarray, stem: np.ndarray) -> dict[str, dict]:
    """The three label sources: corrected, and ADTOF's own picks from the mix and from the drum stem."""
    from blinky_scoring import adtof_refine as R
    drums = [(R.CLASSES.index(k), k) for k in ("kick", "snare")]

    def picks(a: np.ndarray) -> dict:
        p = R.stock(a.astype(np.float32))
        return {"onsets": sorted(({"time": round(float(t), 3), "type": k} for i, k in drums for t in p[i]),
                                 key=lambda o: o["time"])}
    return {"labels": {"onsets": doc["onsets"]}, "mix": picks(act), "stem": picks(stem)}


def cmd_songs(a) -> int:
    sys.path.insert(0, str(S.REPO / "corpus"))
    from blinky_server.spark.ledger import Ledger
    have = label_keys(list(Ledger(L.DIR / "labels.jsonl").records().values()), L.method_id())
    listed, _ = L.songs(a.songs)
    rows = split([s for s in listed if s["song"] in have])
    with Path(a.out).open("w", newline="") as f:
        w = csv.DictWriter(f, FIELDS, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    n = {p: sum(r["part"] == p for r in rows) for p in ("train", "val", "held")}
    print(json.dumps({"songs": len(rows), "unlabelled": len(listed) - len(rows), **n}))
    return 0


def cmd_labels(a) -> int:
    sys.path.insert(0, str(S.REPO / "corpus"))
    from blinky_server.spark.ledger import Ledger
    c = S.client()
    have = label_keys(list(Ledger(L.DIR / "labels.jsonl").records().values()), L.method_id())
    out = Path(a.dir)
    out.mkdir(parents=True, exist_ok=True)

    def one(song: str) -> None:
        if (out / f"{song}.stem.json").is_file():  # written last
            return
        doc = json.loads(c.get_artifact(f"{have[song]}/{song}.kick_weighted.json"))
        z = np.load(io.BytesIO(c.get_artifact(f"{have[song]}/{song}.act.npz")))
        for kind, d in three(doc, z["act"], z["stem_act"]).items():
            tmp = out / f"{song}.tmp"
            tmp.write_text(json.dumps(d))
            tmp.replace(out / f"{song}.{kind}.json")

    songs = [r["song"] for r in read_songs(Path(a.songs))]
    with ThreadPoolExecutor(4) as pool:
        for i, _ in enumerate(pool.map(one, songs), 1):
            if i % 100 == 0:
                print(f"{i}/{len(songs)}", flush=True)
    return 0


def read_rows(path: Path, song: str) -> tuple[str, list[str], np.ndarray]:
    """(the firmware commit and settings, the columns, the values); a blank is NaN: not measured yet."""
    with path.open() as f:
        first, head = f.readline().strip(), f.readline().strip().split(",")
        tag = f"# song={song} "
        if not first.startswith(tag):
            raise SystemExit(f"{path}: not {song}'s rows")
        x = np.array([[float(v) if v else np.nan for v in line.rstrip("\n").split(",")] for line in f], np.float32)
    if x.ndim != 2 or x.shape[1] != len(head):
        raise SystemExit(f"{path}: cut short")
    return first[len(tag):], head, x


def cmd_pack(a) -> int:
    songs, src, out = read_songs(Path(a.songs)), Path(a.rows), Path(a.out)
    out.mkdir(parents=True)  # a fresh one: shards of two packings must not mix
    missing = [r["song"] for r in songs if not (src / f"{r['song']}.csv").is_file()]
    if missing:
        raise SystemExit(f"{len(missing)} songs have no rows, take them off the list or make them: {missing[:10]}")
    made, names, shard, n, count = "", [], [], 0, 0

    def flush() -> None:
        nonlocal shard, n, count
        path = out / f"rows-{count:03d}.npz"
        np.savez_compressed(path, x=np.concatenate([x for _, x in shard]), names=np.array(names), made=made,
                            song=np.repeat(np.arange(len(shard), dtype=np.int32), [len(x) for _, x in shard]),
                            songs=np.array([r["song"] for r, _ in shard]), parts=np.array([r["part"] for r, _ in shard]),
                            ranks=np.array([int(r["rank"]) for r, _ in shard]))
        if path.stat().st_size > SHARD_BYTES:
            raise SystemExit(f"{path}: {path.stat().st_size} bytes, more than an upload takes: lower SHARD_ROWS")
        shard, n, count = [], 0, count + 1

    total = 0
    for r in songs:
        m, h, x = read_rows(src / f"{r['song']}.csv", r["song"])
        if made and (m != made or h != names):
            raise SystemExit(f"{r['song']}: made by another firmware or settings")
        made, names = m, h
        shard.append((r, x))
        n, total = n + len(x), total + len(x)
        if n >= SHARD_ROWS:
            flush()
    if shard:
        flush()
    print(json.dumps({"songs": len(songs), "rows": total, "shards": count, "made": made}))
    return 0


def job(bundle: dict, keys: list[str], args: list[str]) -> dict:
    """The gpu_task. An upload has a key prefix of its own, so each shard is one input."""
    inputs = {("rows" if i == 0 else f"rows_{i + 1}"): f"{PurePosixPath(k).parent}/" for i, k in enumerate(keys)}
    key = "nudge-" + hashlib.sha256(json.dumps([bundle["sha256"], keys, args]).encode()).hexdigest()[:32]
    return {"type": "gpu_task",
            "payload": {"code": bundle["code"], "entry_point": ENTRY_POINT, "args": args, "inputs": inputs,
                        "outputs": {"model": True}, "runtime": S.RUNTIME, "output_prefix": OUTPUT_PREFIX},
            "memory_estimate_gb": MEMORY_GB, "priority": S.PRIORITY, "idempotency_key": key,
            "name": "blinky hit nudge training"}


def cmd_submit(a) -> int:
    c = S.client()
    shards = sorted(Path(a.dir).glob("rows-*.npz"))
    if not shards:
        raise SystemExit(f"{a.dir}: no shards")
    known = {}
    if LEDGER.is_file():
        for line in LEDGER.read_text().splitlines():
            known.update(json.loads(line).get("shards", {}))
    keys = {}
    for f in shards:
        sha = hashlib.sha256(f.read_bytes()).hexdigest()
        keys[sha] = known.get(sha) or c.upload(f)
    b = S.current_bundle(c)
    req = job(b, list(keys.values()), a.args)
    resp = c.submit(req)
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a") as out:
        out.write(json.dumps({"t": time.time(), "job_id": resp["id"], "commit": b["commit"], "args": a.args,
                              "idempotency_key": req["idempotency_key"], "shards": keys}) + "\n")
    print(json.dumps({"job_id": resp["id"], "state": resp.get("state"), "shards": len(keys)}))
    return 0


def cmd_status(a) -> int:
    c = S.client()
    for line in LEDGER.read_text().splitlines():
        r = json.loads(line)
        j = c.job(r["job_id"])
        print(json.dumps({"job": r["job_id"], "commit": r["commit"][:8], "state": j.get("state"), "hold": j.get("hold_reason"),
                          "progress": j.get("progress"), "error": (j.get("error") or "")[:500]}))
    return 0


def cmd_fetch(a) -> int:
    c, out = S.client(), Path(a.dir)
    j = c.job(a.job)
    if j.get("state") != "succeeded":
        raise SystemExit(f"{a.job} is {j.get('state')}: {(j.get('error') or '')[:500]}")
    out.mkdir(parents=True)
    for key in j["result"]["artifacts"]:
        name, data = PurePosixPath(key).name, c.get_artifact(key, 256 * 1024 * 1024)
        if name.endswith(".csv.gz"):
            name, data = name[:-3], gzip.decompress(data)
        (out / name).write_bytes(data)
    print(json.dumps({"files": len(list(out.iterdir()))}))
    return 0


def infer(run: Path, F: np.ndarray, names: list[str]) -> np.ndarray:
    """A training run's chance of a drum for each row of inputs (nudge_train.build's layers, on the CPU)."""
    z = np.load(run)
    if [str(v) for v in z["inputs"]] != names:
        raise SystemExit(f"{run.name}: trained on other inputs")
    x = (F - z["mean"]) / z["std"]
    layers = sorted(k.removesuffix("weight") for k in z.files if k.endswith("weight"))  # "" or "0.", "2.", "4."
    for k in layers:
        x = (x if k == layers[0] else np.maximum(x, 0)) @ z[f"{k}weight"].T + z[f"{k}bias"]
    return 1 / (1 + np.exp(-x[:, 0]))


def cmd_score(a) -> int:
    """The finished runs' scores on other rows of the same firmware (blinky-firmware tests/tracker/nudge_sim.cpp's)."""
    rows, out = sorted(Path(a.rows).glob("*.csv")), Path(a.out)
    out.mkdir(parents=True)
    made, xs, names = "", [], []
    for f in rows:
        m, h, x = read_rows(f, f.stem)
        if made and (m != made or h != names):
            raise SystemExit(f"{f}: made by another firmware or settings")
        made, names = m, h
        xs.append(x)
    d = {"x": np.concatenate(xs), "names": names, "song": np.repeat(np.arange(len(xs)), [len(x) for x in xs])}
    F, inputs = T.features(d)
    col = {n: i for i, n in enumerate(names)}
    keys = [f"{rows[s].stem},{int(x[col['cycle']])},{int(x[col['place']])}" for s, x in zip(d["song"], d["x"])]
    runs = sorted(Path(a.run).glob("*.npz"))
    for r in runs:
        made_by = str(np.load(r)["made"])
        if made_by.split()[0] != made.split()[0]:
            raise SystemExit(f"{r.name} was trained on {made_by}, these rows are {made}")
        model, songs, seed = r.stem.split("-")
        with (out / f"{r.stem}.csv").open("w") as f:
            f.write(f"# model={model} songs={songs} seed={seed}\n")
            f.writelines(f"{k},{v:.6g}\n" for k, v in zip(keys, infer(r, F, inputs)))
    print(json.dumps({"files": len(rows), "rows": len(keys), "runs": len(runs)}))
    return 0


def lines(t: list[str]) -> str:
    return ",\n".join("    " + ", ".join(t[i:i + 10]) for i in range(0, len(t), 10))


def c_floats(v: np.ndarray) -> str:
    """float32 values a compiler reads back bit for bit."""
    t = [f"{x:.9g}" for x in np.asarray(v, np.float32).ravel()]
    return lines([(x if any(c in x for c in ".en") else x + ".0") + "f" for x in t])


WIDE = ("0.weight", "2.weight")  # 16 bits a weight: half the memory to read, and the same decisions (nudge_parity.cpp)


def rounded(w: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """A matrix in 16 bits, a scale for each row."""
    most = np.abs(w).max(axis=1).astype(np.float64)
    scale = np.where(most > 0, most / 32767, 1.0).astype(np.float32)
    return np.clip(np.round(w / scale[:, None].astype(np.float64)), -32767, 32767).astype(np.int16), scale


def source(run: Path, say: list[float]) -> tuple[str, str]:
    """The network and the say's constants as HitNudge.h's Model, its header and its weights: apart, so the many files
    that include the header don't each compile and check 29,000 numbers. Only the shape and order the firmware computes."""
    z = np.load(run)
    if [str(v) for v in z["inputs"]] != T.input_names():
        raise SystemExit(f"{run.name}: its inputs aren't nudge_train.features()'s")
    n, h = len(z["inputs"]), T.HIDDEN
    shapes = {"mean": (n,), "std": (n,), "0.weight": (h, n), "0.bias": (h,), "2.weight": (h, h), "2.bias": (h,), "4.weight": (1, h), "4.bias": (1,)}
    for k, want in shapes.items():
        if k not in z.files or z[k].shape != want or not np.isfinite(z[k]).all():
            raise SystemExit(f"{run.name}: {k} isn't {want} finite numbers")
    yes, no, cut, half = say
    if not (no < cut <= yes and half > 0):
        raise SystemExit("the cut isn't between the priors, or no half")
    names = {"mean": "mean", "std": "spread", "0.weight": "w1", "0.bias": "b1", "2.weight": "w2", "2.bias": "b2", "4.weight": "w3", "4.bias": "b3"}
    sha = hashlib.sha256(b"".join(np.asarray(z[k], np.float32).tobytes() for k in shapes)).hexdigest()[:12]
    head = ["#pragma once", "// The hit nudge's network (HitNudge.h). Generated: blinky_time ml-training/scripts/nudge_set.py export. Don't edit.",
           f"// Run {run.stem}, trained on the rows of {z['made']}.", "#include \"HitNudgeRule.h\"", "", "struct HitNudgeModel {",
           f"    static constexpr int IN = {n}, HIDDEN = {h};", f"    static constexpr const char* ID = \"{sha}\";   // of the weights",
           f"    static hitnudge::Say say() {{ return {{{yes!r}, {no!r}, {cut!r}, {half!r}}}; }}",
           "    // the big matrices, a scale a row: weight = q * scale",
           *(f"    static const int16_t* {names[k]}();\n    static const float* {names[k]}Scale();" for k in WIDE),
           *(f"    static const float* {f}();" for k, f in names.items() if k not in WIDE), "};"]
    out = ["// The weights of hit_nudge_model_data.h's network. Generated with it. Don't edit.", '#include "../hal/Platform.h"',
           "#ifdef BLINKY_PLATFORM_ESP32S3", '#include "hit_nudge_model_data.h"', ""]
    def add(kind: str, f: str, body: str, count: int) -> None:
        out.extend([f"const {kind}* HitNudgeModel::{f}() {{", f"    static const {kind} V[] = {{\n{body}}};",
                    f"    static_assert(sizeof V / sizeof V[0] == {count}, \"{f} is cut short\");", "    return V;", "}"])

    for k, f in names.items():
        if k in WIDE:
            q, scale = rounded(z[k])
            add("int16_t", f, lines([str(v) for v in q.ravel()]), q.size)
            add("float", f"{f}Scale", c_floats(scale), len(scale))
        else:
            add("float", f, c_floats(z[k]), int(np.prod(shapes[k])))
    return "\n".join(head) + "\n", "\n".join([*out, "#endif"]) + "\n"


def cmd_export(a) -> int:
    say = [float(v) for v in a.say.split(",")]
    if len(say) != 4:
        raise SystemExit("SAY is yes,no,cut,half")
    head, weights = source(Path(a.run) / f"{a.name}.npz", say)
    (Path(a.out) / "hit_nudge_model_data.h").write_text(head)
    (Path(a.out) / "hit_nudge_model_data.cpp").write_text(weights)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("songs")
    p.add_argument("--songs", required=True, metavar="HOST:DIR")
    p.add_argument("out")
    p = sub.add_parser("labels")
    p.add_argument("songs")
    p.add_argument("dir")
    p = sub.add_parser("pack")
    p.add_argument("songs")
    p.add_argument("rows")
    p.add_argument("out")
    p = sub.add_parser("submit")
    p.add_argument("dir")
    p.add_argument("args", nargs="*", help="nudge_train.py's, after --")
    sub.add_parser("status")
    p = sub.add_parser("fetch")
    p.add_argument("job")
    p.add_argument("dir")
    p = sub.add_parser("score")
    p.add_argument("run")
    p.add_argument("rows")
    p.add_argument("out")
    p = sub.add_parser("export")
    p.add_argument("run")
    p.add_argument("name", metavar="RUN")
    p.add_argument("--say", required=True, metavar="YES,NO,CUT,HALF")
    p.add_argument("out")
    a = ap.parse_args()
    return {"songs": cmd_songs, "labels": cmd_labels, "pack": cmd_pack, "submit": cmd_submit, "status": cmd_status,
            "fetch": cmd_fetch, "score": cmd_score, "export": cmd_export}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
