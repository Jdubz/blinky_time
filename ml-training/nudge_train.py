"""Train the hit nudge model: the Spark `gpu_task` entry point (blinky-firmware docs/HIT_NUDGE_DESIGN_2026_12.md).

At the start of each cycle of the pattern lock, how likely is a drum at each 16th place in it? The rows are made by the
firmware's own C++ (tests/tracker/nudge_data.cpp) and packed by scripts/nudge_set.py; nothing here measures audio, and
nothing here decides anything: the held-out scores go back to the firmware's nudge_judge.cpp, which holds the rule.

Two models on the same inputs: `sum`, one weight an input (a logistic regression), and `net`, two hidden layers of 96.
Each is trained on the first 100, 200, 400, 800 and all training songs (a learning curve), three times. Training stops
when the validation songs' loss stops falling; the held-out songs are only scored.

Environment (the gpu_task contract, scripts/supervision.py):
  SPARK_INPUT_ROWS*      the packed rows, rows-*.npz, one or more inputs
  SPARK_OUTPUT_MODEL     <run>.csv.gz (each val and held song's scores), <run>.npz (the weights), summary.json
  SPARK_CHECKPOINT_DIR   finished runs, so a preempted job carries on after the last one

    python3 nudge_train.py [--epochs N] [--sizes 100 200 ...] [--seeds N]
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from scripts.supervision import Preemption, Progress, fingerprint

BARS = 8  # nudge_rows.h BACK
NEAR = 4  # places either side that are read too
CYCLE = ("lock", "changed", "steady", "evidence", "hits", "checked", "width", "period", "places")
SIGNALS = ("support", "agree", "agreelock", "reppred", "peakiness", "trust")  # not measured yet: blank
HIDDEN = 96
BATCH = 8192
PATIENCE = 5
RATE = {"sum": 1e-2, "net": 1e-3}
DECAY = 1e-4


def load(files: list[Path]) -> dict:
    """The shards as one table: x (rows x columns), names, song index per row, and each song's name, part and rank."""
    if not files:
        raise SystemExit("no rows-*.npz among the inputs")
    xs, idx, songs, parts, ranks = [], [], [], [], []
    names: list[str] = []
    made = ""
    for f in sorted(files, key=lambda p: p.name):
        z = np.load(f)
        n, m = [str(v) for v in z["names"]], str(z["made"])
        if names and (n != names or m != made):
            raise SystemExit(f"{f.name}: other columns, or made by another firmware or settings")
        names, made = n, m
        idx.append(z["song"].astype(np.int64) + len(songs))
        xs.append(z["x"])
        songs += [str(v) for v in z["songs"]]
        parts += [str(v) for v in z["parts"]]
        ranks += [int(v) for v in z["ranks"]]
    if len(set(songs)) != len(songs):
        raise SystemExit("a song is in two shards")
    return {"x": np.concatenate(xs), "names": names, "made": made, "song": np.concatenate(idx), "songs": songs,
            "parts": np.array(parts), "ranks": np.array(ranks)}


def input_names() -> list[str]:
    """features()'s names, in order: the firmware fills its network's inputs in this order (HitNudge.h)."""
    near = [f"{c}@{by:+d}" for by in range(-NEAR, NEAR + 1) for c in ("estimate", *(f"p{k}" for k in range(1, BARS + 1)))]
    return [*CYCLE, *(n for c in SIGNALS for n in (f"{c}?", c)), "predicted",
            *(f"{c}{k}" for k in range(1, BARS + 1) for c in ("off", "low", "str")), *(n for c in near for n in (f"{c}?", c))]


def features(d: dict) -> tuple[np.ndarray, list[str]]:
    """The model's inputs: the place's own history, the lock's estimate and hits at the places near it, and the cycle's
    signals. What isn't known is 0 with its own flag beside it, so it can't be read as a measured 0."""
    col = {n: i for i, n in enumerate(d["names"])}
    x = d["x"]
    if np.isinf(x).any() or np.isnan(np.delete(x, [col[s] for s in SIGNALS], axis=1)).any():
        raise SystemExit("a value is missing or infinite where none may be")
    out: list[np.ndarray] = []
    names: list[str] = []

    def add(name: str, v: np.ndarray, known: np.ndarray | None = None) -> None:
        if known is not None:
            out.append(known.astype(np.float32))
            names.append(f"{name}?")
            v = np.where(known, v, 0)
        out.append(v.astype(np.float32))
        names.append(name)

    for c in CYCLE:
        add(c, x[:, col[c]])
    for c in SIGNALS:
        v = x[:, col[c]]
        add(c, v, ~np.isnan(v))
    add("predicted", x[:, col["predicted"]])
    for k in range(1, BARS + 1):
        for c in ("off", "low", "str"):
            add(f"{c}{k}", x[:, col[f"{c}{k}"]])
    # The places near it, in the same cycle: rows are in order, one a place.
    song, cycle, place = d["song"], x[:, col["cycle"]], x[:, col["place"]]
    for by in range(-NEAR, NEAR + 1):
        at = np.arange(len(x)) + by
        there = (at >= 0) & (at < len(x))
        at = np.clip(at, 0, len(x) - 1)
        there &= (song[at] == song) & (cycle[at] == cycle)
        if not (place[at] - place == by)[there].all():
            raise SystemExit("the rows of a cycle are not in place order")
        for c in ("estimate", *(f"p{k}" for k in range(1, BARS + 1))):
            v = x[at, col[c]]
            add(f"{c}@{by:+d}", v, there & (v >= 0))
    return np.stack(out, axis=1), names


def runs(train_songs: int, sizes: list[int], seeds: int) -> list[tuple[str, int, int]]:
    """(model, songs, seed), the small ones first."""
    n = sorted({s for s in sizes if s < train_songs} | {train_songs})
    return [(m, s, k) for s in n for m in ("sum", "net") for k in range(seeds)]


def build(model: str, width: int):
    from torch import nn
    if model == "sum":
        return nn.Linear(width, 1)
    return nn.Sequential(nn.Linear(width, HIDDEN), nn.ReLU(), nn.Linear(HIDDEN, HIDDEN), nn.ReLU(), nn.Linear(HIDDEN, 1))


def fit(model: str, seed: int, X, y, rows, val, epochs: int, beat) -> tuple[object, dict]:
    """The model with the lowest validation loss. rows and val: answered rows' indices. beat(): between epochs."""
    import torch
    torch.manual_seed(seed)
    net = build(model, X.shape[1]).to(X.device)
    opt = torch.optim.AdamW(net.parameters(), lr=RATE[model], weight_decay=DECAY)
    loss_of = torch.nn.BCEWithLogitsLoss()
    best, since, state, curve = float("inf"), 0, None, []
    for _ in range(epochs):
        beat()
        net.train()
        for b in rows[torch.randperm(len(rows), device=X.device)].split(BATCH):
            opt.zero_grad()
            loss_of(net(X[b]).squeeze(1), y[b]).backward()
            opt.step()
        net.eval()
        with torch.no_grad():
            v = float(loss_of(torch.cat([net(X[b]).squeeze(1) for b in val.split(1 << 18)]), y[val]))
        if not np.isfinite(v):
            raise SystemExit(f"{model} seed {seed}: the validation loss is {v}")
        curve.append(v)
        if v < best:
            best, since, state = v, 0, {k: t.detach().clone() for k, t in net.state_dict().items()}
        else:
            since += 1
            if since == PATIENCE:
                break
    net.load_state_dict(state)
    return net, {"val_loss": best, "epochs": len(curve), "stopped": since == PATIENCE}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--epochs", type=int, default=60)
    ap.add_argument("--sizes", type=int, nargs="+", default=[100, 200, 400, 800])
    ap.add_argument("--seeds", type=int, default=3)
    a = ap.parse_args(argv)
    preempt = Preemption().install()
    out, ckpt = Path(os.environ["SPARK_OUTPUT_MODEL"]), Path(os.environ["SPARK_CHECKPOINT_DIR"])
    import torch
    if os.environ.get("SPARK_JOB_ID") and not torch.cuda.is_available():
        raise SystemExit("no GPU in the job")
    device = "cuda" if torch.cuda.is_available() else "cpu"

    dirs = [Path(v) for k, v in sorted(os.environ.items()) if re.fullmatch(r"SPARK_INPUT_ROWS(_\d+)?", k)]
    d = load([f for p in dirs for f in p.rglob("rows-*.npz")])
    F, names = features(d)
    col = {n: i for i, n in enumerate(d["names"])}
    part, answer = d["parts"][d["song"]], d["x"][:, col["answer"]]
    order = [s for s in np.argsort(d["ranks"], kind="stable") if d["parts"][s] == "train"]
    todo = runs(len(order), a.sizes, a.seeds)
    print(f"{d['made']}\n{len(d['songs'])} songs, {len(F)} rows, {len(names)} inputs, {len(todo)} runs on {device}", flush=True)
    progress = Progress(len(todo))
    progress.report(0, force=True)

    who = fingerprint({"made": d["made"], "songs": sorted(zip(d["songs"], d["parts"].tolist(), d["ranks"].tolist())),
                       "rows": len(F), "inputs": names, "epochs": a.epochs,
                       "constants": [HIDDEN, BATCH, PATIENCE, RATE, DECAY]})
    mark = ckpt / "run.json"
    if mark.is_file() and json.loads(mark.read_text())["fingerprint"] != who:
        raise SystemExit(f"{mark} belongs to another run")
    mark.write_text(json.dumps({"fingerprint": who}))

    y = torch.from_numpy((answer == 1).astype(np.float32)).to(device)
    val = torch.from_numpy(np.flatnonzero((part == "val") & (answer >= 0))).to(device)
    scored = np.flatnonzero(part != "train")
    keys = [f"{d['songs'][s]},{int(c)},{int(p)}" for s, c, p in
            zip(d["song"][scored], d["x"][scored, col["cycle"]], d["x"][scored, col["place"]])]
    if not len(val) or "held" not in d["parts"]:
        raise SystemExit("no validation or no held-out songs")
    summary = []
    for i, (model, size, seed) in enumerate(todo):
        name = f"{model}-{size}-{seed}"
        done = ckpt / f"{name}.json"  # written last
        if not done.is_file():
            use = np.isin(d["song"], order[:size])
            rows = np.flatnonzero(use & (answer >= 0))
            mean, std = F[rows].mean(axis=0, dtype=np.float64), F[rows].std(axis=0, dtype=np.float64)
            std[std == 0] = 1.0  # an input that never moves here (a flag that is always 1): 0 after the mean
            X = torch.from_numpy(((F - mean) / std).astype(np.float32)).to(device)

            def beat(i: int = i) -> None:
                preempt.exit_if_requested("between epochs")
                progress.report(i)

            net, info = fit(model, seed, X, y, torch.from_numpy(rows).to(device), val, a.epochs, beat)
            with torch.no_grad():
                p = torch.cat([torch.sigmoid(net(X[b]).squeeze(1)) for b in
                               torch.from_numpy(scored).to(device).split(1 << 18)]).cpu().numpy()
            with gzip.open(ckpt / f"{name}.csv.gz", "wt", compresslevel=4) as f:
                f.write(f"# model={model} songs={size} seed={seed}\n")
                f.writelines(f"{k},{v:.6g}\n" for k, v in zip(keys, p))
            np.savez(ckpt / f"{name}.npz", mean=mean, std=std, inputs=np.array(names), made=d["made"],
                     **{k: t.cpu().numpy() for k, t in net.state_dict().items()})
            tmp = done.with_suffix(".tmp")
            tmp.write_text(json.dumps({"run": name, "rows": len(rows), "drums": int((answer[rows] == 1).sum()),
                                       "weights": sum(t.numel() for t in net.parameters()), **info}))
            tmp.replace(done)
            print(done.read_text(), flush=True)
            del X
        summary.append(json.loads(done.read_text()))
        progress.report(i + 1, force=True)
    for r in summary:
        for ext in ("csv.gz", "npz"):
            shutil.copyfile(ckpt / f"{r['run']}.{ext}", out / f"{r['run']}.{ext}")
    (out / "summary.json").write_text(json.dumps({"made": d["made"], "inputs": names, "runs": summary}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
