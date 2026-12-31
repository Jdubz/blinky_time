"""The hit nudge model's split, packing and trainer (scripts/nudge_set.py, nudge_train.py), on made-up rows."""

from __future__ import annotations

import argparse
import gzip
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

ML = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ML))

import nudge_train as T

from scripts import nudge_set as N

MADE = "firmware=abc config=test"
HEAD = ["cycle", "report", "place", "places", "at", "width", "period", "lock", "changed", "steady", "estimate", "predicted", "fold", "evidence", "hits", "checked", "support", "agree", "agreelock", "reppred", "peakiness", "trust", "answer", "label"] + [
            f"{c}{k}" for k in range(1, 9) for c in ("p", "off", "low", "str")]
SIGNALS = range(HEAD.index("support"), HEAD.index("trust") + 1)


def song_rows(rng, cycles: int = 12, places: int = 16) -> list[list]:
    """A drum where the last bar had one (p1), in nine places of ten; one place in ten has no answer."""
    out = []
    for c in range(cycles):
        heard = rng.random(places) < 0.3
        for p in range(places):
            r = dict.fromkeys(HEAD, 0.0)
            drum = bool(heard[p]) ^ (rng.random() < 0.1)
            r.update(cycle=c, report=c * 100, place=p, places=places, at=c * 100 + p * 8, width=8, period=128, estimate=rng.random(),
                     label=int(drum), answer=-1 if rng.random() < 0.1 else int(drum), p1=0.9 if heard[p] else 0.0, p8=-1)
            row = [r[h] for h in HEAD]
            if c == 0:
                for i in SIGNALS:
                    row[i] = ""
            out.append(row)
    return out


def write(d: Path, song: str, rows: list[list], made: str = MADE) -> None:
    d.mkdir(exist_ok=True)
    (d / f"{song}.csv").write_text(f"# song={song} {made}\n{','.join(HEAD)}\n" + "".join(",".join(map(str, r)) + "\n" for r in rows))


@pytest.fixture
def packed(tmp_path, monkeypatch):
    monkeypatch.setattr(N, "SHARD_ROWS", 1000)
    rng = np.random.default_rng(1)
    parts = ["held"] * 4 + ["val"] * 3 + ["train"] * 12
    lines = [",".join(N.FIELDS)]
    for i, part in enumerate(parts):
        write(tmp_path / "rows", f"s{i}", song_rows(rng))
        lines.append(f"s{i},a{i},house,{part},{i}")
    (tmp_path / "songs.csv").write_text("\n".join(lines) + "\n")
    monkeypatch.setattr(sys, "argv", ["x", "pack", str(tmp_path / "songs.csv"), str(tmp_path / "rows"), str(tmp_path / "set")])
    assert N.main() == 0
    return tmp_path


def test_an_artist_is_in_one_part_and_the_split_is_fixed():
    songs = [{"song": f"fma-{i}", "source": "fma", "artist_id": str(i % 300), "style": "dnb"} for i in range(900)]
    got = N.split(songs)
    assert got == N.split(songs[::-1])
    part = {}
    for r in got:
        assert part.setdefault(r["artist"], r["part"]) == r["part"]
    n = {p: sum(r["part"] == p for r in got) for p in ("held", "val", "train")}
    assert N.HELD <= n["held"] < N.HELD + 3 and N.VAL <= n["val"] < N.VAL + 3 and sum(n.values()) == 900
    assert [r["rank"] for r in got if r["part"] == "train"] == list(range(n["train"]))


def test_packing_keeps_every_value_and_refuses_a_mix(packed):
    d = T.load(sorted((packed / "set").glob("*.npz")))
    assert len(list((packed / "set").glob("*.npz"))) > 1
    assert d["songs"] == [f"s{i}" for i in range(19)] and d["made"] == MADE
    _, _, x = N.read_rows(packed / "rows" / "s7.csv", "s7")
    np.testing.assert_array_equal(d["x"][d["song"] == 7], x)
    write(packed / "rows", "s18", song_rows(np.random.default_rng(2)), "firmware=other config=test")
    with pytest.raises(SystemExit, match="another firmware"):
        N.cmd_pack(type("A", (), {"songs": packed / "songs.csv", "rows": packed / "rows", "out": packed / "set2"}))


def test_the_inputs_say_what_is_unknown_and_never_read_the_answer(packed):
    d = T.load(sorted((packed / "set").glob("*.npz")))
    F, names = T.features(d)
    col = {n: i for i, n in enumerate(names)}
    raw = {n: i for i, n in enumerate(d["names"])}
    assert np.isfinite(F).all() and not {"answer", "label", "cycle", "at", "report"} & set(names)
    first = d["x"][:, raw["cycle"]] == 0
    assert (F[first, col["trust?"]] == 0).all() and (F[~first, col["trust?"]] == 1).all()
    assert (F[:, col["p8@+0?"]] == 0).all() and (F[:, col["p8@+0"]] == 0).all()
    np.testing.assert_array_equal(F[1:16, col["p1@-1"]], d["x"][0:15, raw["p1"]])
    assert F[0, col["p1@-1?"]] == 0 and F[16, col["p1@-1?"]] == 0  # a cycle's first place has none before it
    d["x"][:, raw["answer"]] = 1 - d["x"][:, raw["answer"]]
    d["x"][:, raw["label"]] = 5
    np.testing.assert_array_equal(T.features(d)[0], F)
    d["x"][3, raw["estimate"]] = np.nan
    with pytest.raises(SystemExit, match="missing or infinite"):
        T.features(d)


def test_the_header_holds_the_network_in_the_order_the_firmware_fills(tmp_path, packed):
    _, names = T.features(T.load(sorted((packed / "set").glob("*.npz"))))
    assert names == T.input_names() and len(names) == 208
    n, h, rng = len(names), T.HIDDEN, np.random.default_rng(3)
    w = {"mean": rng.random(n), "std": 1 + rng.random(n), "0.weight": rng.normal(size=(h, n)).astype(np.float32), "0.bias": np.zeros(h),
         "2.weight": rng.normal(size=(h, h)) * 1e-9, "2.bias": np.ones(h), "4.weight": rng.normal(size=(1, h)), "4.bias": np.array([-3.0])}
    np.savez(tmp_path / "net-9-0.npz", inputs=np.array(names), made=MADE, **w)
    export = ["x", "export", str(tmp_path), "net-9-0", "--say=0.6,-1.8,-0.7,16", str(tmp_path)]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sys, "argv", export)
        assert N.main() == 0
    head, text = ((tmp_path / f"hit_nudge_model_data.{e}").read_text() for e in ("h", "cpp"))
    assert "return {0.6, -1.8, -0.7, 16.0};" in head and MADE in head and "V[]" not in head
    def held(f: str) -> list[str]:
        return [v.strip() for v in text.split(f"HitNudgeModel::{f}() {{")[1].split("{")[1].split("}")[0].split(",")]

    def floats(f: str) -> np.ndarray:
        assert all(v.endswith("f") and set(v) & set(".e") for v in held(f))
        return np.array([float(v[:-1]) for v in held(f)], np.float32)

    for k, f in (("mean", "mean"), ("std", "spread"), ("4.weight", "w3"), ("4.bias", "b3")):
        np.testing.assert_array_equal(floats(f), w[k].astype(np.float32).ravel())
    for k, f in (("0.weight", "w1"), ("2.weight", "w2")):  # 16 bits: within half a step of the row's scale
        q, scale = np.array([int(v) for v in held(f)]).reshape(w[k].shape), floats(f + "Scale")[:, None]
        assert (np.abs(q).max(axis=1) == 32767).all() and (np.abs(q * scale - w[k]) <= 0.51 * scale).all()
    with pytest.raises(SystemExit, match="between the priors"):
        N.source(tmp_path / "net-9-0.npz", [0.6, -1.8, -2.0, 16])
    np.savez(tmp_path / "net-9-1.npz", inputs=np.array(names[::-1]), made=MADE, **w)
    with pytest.raises(SystemExit, match="its inputs"):
        N.source(tmp_path / "net-9-1.npz", [0.6, -1.8, -0.7, 16])


def test_the_learning_curve_ends_at_every_song():
    assert T.runs(900, [100, 800, 2000], 2)[-4:] == [("sum", 900, 0), ("sum", 900, 1), ("net", 900, 0), ("net", 900, 1)]
    assert {s for _, s, _ in T.runs(900, [100, 800, 2000], 1)} == {100, 800, 900}


def test_the_job_names_each_shard_and_its_key_follows_the_data():
    b = {"sha256": "s", "code": "inputs/c/b.tar.gz"}
    j = N.job(b, ["inputs/u1/rows-000.npz", "inputs/u2/rows-001.npz"], [])
    assert j["payload"]["inputs"] == {"rows": "inputs/u1/", "rows_2": "inputs/u2/"} and j["type"] == "gpu_task"
    assert j["idempotency_key"] != N.job(b, ["inputs/u1/rows-000.npz"], [])["idempotency_key"]


def unzip(p: Path) -> str:
    return gzip.decompress(p.read_bytes()).decode()


def run(packed: Path, out: str, extra: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
    for d in ("ckpt", out):
        (packed / d).mkdir(exist_ok=True)
    shards = sorted((packed / "set").glob("*.npz"))
    env = {**os.environ, "SPARK_OUTPUT_MODEL": str(packed / out), "SPARK_CHECKPOINT_DIR": str(packed / "ckpt")}
    for i, f in enumerate(shards):  # each shard staged alone, as the platform does
        d = packed / f"in{i}"
        d.mkdir(exist_ok=True)
        (d / f.name).write_bytes(f.read_bytes())
        env["SPARK_INPUT_ROWS" + (f"_{i + 1}" if i else "")] = str(d)
    return subprocess.run([sys.executable, str(ML / "nudge_train.py"), "--sizes", "4", "--seeds", "1", "--epochs", "400", *extra],
                          env=env, capture_output=True, text=True, timeout=300, check=False)


def scores(text: str) -> dict[str, float]:
    return {k: float(v) for k, v in (line.rsplit(",", 1) for line in text.splitlines()[1:])}


def test_it_learns_the_pattern_scores_every_place_and_resumes(packed):
    pytest.importorskip("torch")
    r = run(packed, "out")
    assert r.returncode == 0, r.stderr
    assert "STEP 4/4" in r.stdout
    made = sorted(p.name for p in (packed / "out").iterdir())
    assert made == sorted([f"{m}-{s}-0.{e}" for m in ("sum", "net") for s in (4, 12) for e in ("csv.gz", "npz")] + ["summary.json"])
    d = T.load(sorted((packed / "set").glob("*.npz")))
    raw = {n: i for i, n in enumerate(d["names"])}
    heard = {f"{d['songs'][s]},{int(x[raw['cycle']])},{int(x[raw['place']])}": x[raw["p1"]] > 0 for s, x in zip(d["song"], d["x"])}
    for m in ("sum", "net"):
        lines = unzip(packed / "out" / f"{m}-12-0.csv.gz").splitlines()
        assert lines[0] == f"# model={m} songs=12 seed=0" and len(lines) == 1 + 7 * 12 * 16  # val and held only
        score = {k.rsplit(",", 1)[0]: float(k.rsplit(",", 1)[1]) for k in lines[1:]}
        yes, no = ([v for k, v in score.items() if heard[k] == h] for h in (True, False))
        assert np.mean(yes) > 0.6, m
        assert np.mean(no) < 0.35, m
    # The finished models on the rows themselves: the job's own scores again.
    assert N.cmd_score(argparse.Namespace(run=packed / "out", rows=packed / "rows", out=packed / "scored")) == 0
    for m in ("sum-12-0", "net-4-0"):
        text = (packed / "scored" / f"{m}.csv").read_text()
        got, job = scores(text), scores(unzip(packed / "out" / f"{m}.csv.gz"))
        assert text.startswith(f"# model={m[:3]} songs={m[4:-2]} seed=0\n") and set(job) < set(got)
        assert max(abs(got[k] - v) for k, v in job.items()) < 1e-5
    # Preempted after the first run: only the missing ones are trained again, and the result is the same.
    want = unzip(packed / "out" / "net-12-0.csv.gz")
    before = (packed / "ckpt" / "sum-4-0.json").stat().st_mtime_ns
    (packed / "ckpt" / "net-12-0.json").unlink()
    assert run(packed, "out2").returncode == 0
    assert unzip(packed / "out2" / "net-12-0.csv.gz") == want
    assert (packed / "ckpt" / "sum-4-0.json").stat().st_mtime_ns == before
    assert json.loads((packed / "out2" / "summary.json").read_text())["runs"][0]["weights"] > 100
    other = run(packed, "out3", ("--epochs", "3"))
    assert other.returncode != 0 and "another run" in other.stderr
