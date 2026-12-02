"""ADTOF refined drum labels for a batch of training clips: the Spark `gpu_task` entry point.

Runs in the platform's torch-cu130 image, the one `spark_entry.py` prepares features in, so the labels
and the mel frames come from the same `librosa.load` decode (scripts/adtof_labels.py, check_decoder).

Environment (the gpu_task contract, my-spark api.md):
  SPARK_INPUT_AUDIO*    the clips, <id>.mp3: one or more narrow prefixes of datasets/blinky-corpus/audio/
                        (inputs named audio, audio_2, ...)
  SPARK_INPUT_STEMS*    optional: HT-Demucs stems, <id>/drums.wav, for the stem_missing flag

The platform stages each input relative to its key prefix, so a prefix that ends inside a name
(audio/0101 for 010100.mp3 ... 010199.mp3) strips those characters from the staged names (00.mp3).
`--prefix NAME=REST` gives them back: the clip id is REST plus the staged name (adtof_corpus_submit.py
passes one per input).
  SPARK_OUTPUT_LABELS   published: <id>.kick_weighted.json, <id>.act.npz, PROVENANCE.json
  SPARK_CHECKPOINT_DIR  finished clips are kept here, so a preempted run resumes where it was

Per clip: the version-2 labels (V2 applied, every change and flag recorded), the mix's activations
(float16, and the stem's beside them), the copied picker's parity with adtof-pytorch's own, and the
wall time. `STEP n/total` per clip; SIGTERM exits 42 after the clip in hand (each write is atomic).

    python3 adtof_corpus_job.py [--prefix audio=0101 ...] [--limit N]
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

PREEMPTED = 42
_stop = False


def _on_term(*_: object) -> None:
    global _stop
    _stop = True


def input_dirs(prefix: str) -> list[tuple[str, Path]]:
    """Every staged input whose name starts with prefix, as (input name, dir): SPARK_INPUT_AUDIO is
    "audio", SPARK_INPUT_AUDIO_2 is "audio_2"."""
    out = []
    for k in sorted(os.environ):
        if k == prefix or k.startswith(prefix + "_"):
            p = Path(os.environ[k])
            if not p.is_dir():
                raise SystemExit(f"{k}={p} is not a directory")
            out.append((k[len("SPARK_INPUT_"):].lower(), p))
    return out


def atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def clips(audio: list[tuple[str, Path]], rest: dict[str, str]) -> list[tuple[str, Path]]:
    """(clip id, file) for every mp3: the id is the input's stripped prefix plus the staged name."""
    found = []
    for name, d in audio:
        for f in d.rglob("*.mp3"):
            rel = f.relative_to(d).with_suffix("").as_posix()
            if "/" in rel:
                raise SystemExit(f"{f}: clips are flat <id>.mp3, not in subdirectories")
            found.append((rest.get(name, "") + rel, f))
    if not found:
        raise SystemExit(f"no .mp3 under {[str(d) for _, d in audio]}")
    ids = [i for i, _ in found]
    if len(set(ids)) != len(ids):
        raise SystemExit("duplicate clip ids across the audio inputs")
    return sorted(found)


def stem_index(stems: list[tuple[str, Path]], rest: dict[str, str]) -> dict[str, Path]:
    """clip id -> its drums.wav: the input's stripped prefix plus the staged directory (<id>/drums.wav)."""
    out = {}
    for name, d in stems:
        for f in d.rglob("drums.wav"):
            rel = f.parent.relative_to(d).as_posix()
            out[rest.get(name, "") + ("" if rel == "." else rel)] = f
    return out


def label_one(clip: str, src: Path, stem: Path | None, done: Path) -> dict:
    import io

    import numpy as np
    from scripts import adtof_labels as A

    t0 = time.monotonic()
    doc, act, stem_act = A.refined_labels(src, stem)
    if act is not None:
        buf = io.BytesIO()
        arrays = {"act": act.astype(np.float16), "fps": np.array([100]),
                  "classes": np.array(["kick", "snare", "tom", "hihat", "cymbal"])}
        if stem_act is not None:
            arrays["stem_act"] = stem_act.astype(np.float16)
        np.savez_compressed(buf, **arrays)
        atomic_write(done / f"{clip}.act.npz", buf.getvalue())
    doc["wall_seconds"] = round(time.monotonic() - t0, 3)
    atomic_write(done / f"{clip}.kick_weighted.json", (json.dumps(doc) + "\n").encode())
    return doc


def summarise(done: Path, names: list[str]) -> dict:
    docs = [json.loads((done / f"{n}.kick_weighted.json").read_text()) for n in names]
    live = [d for d in docs if not d.get("skipped")]
    par = {c: [sum(d["stock_parity"][c][i] for d in live) for i in range(3)] for c in ("kick", "snare", "hihat")}
    walls = sorted(d["wall_seconds"] for d in docs)
    sizes = [(done / f"{n}.act.npz").stat().st_size for n in names if (done / f"{n}.act.npz").exists()]
    return {"clips": len(docs), "skipped_silent": len(docs) - len(live),
            "gated": sum(1 for d in live if d["refinement"]["gated"]),
            "method": {m: sum(1 for d in live if d["refinement"].get("method") == m) for m in ("v2", "teacher", "stock")},
            "no_grid": sum(1 for d in live if d["refinement"]["grid"] is None),
            "snares_v0": sum(d["refinement"]["v0_snare_count"] for d in live),
            "snares_final": sum(d["snare_count"] for d in live),
            "changes": sum(len(d["refinement"]["changes"]) for d in live),
            "flags": sum(len(d["refinement"]["flags"]) for d in live),
            "changed_over_30pct": sum(1 for d in live if d["refinement"]["changed_share"] > 0.30),
            "stock_parity_matched_port_copy": par,
            "wall_seconds": {"total": round(sum(walls), 1), "median": walls[len(walls) // 2] if walls else None,
                             "max": walls[-1] if walls else None},
            "act_npz_bytes": {"total": sum(sizes), "median": sorted(sizes)[len(sizes) // 2] if sizes else None}}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--limit", type=int, default=0, help="label only the first N clips (a pilot)")
    ap.add_argument("--prefix", action="append", default=[], metavar="NAME=REST",
                    help="the characters an input's key prefix strips from its staged names")
    a = ap.parse_args(argv)
    signal.signal(signal.SIGTERM, _on_term)
    audio = input_dirs("SPARK_INPUT_AUDIO")
    if not audio:
        raise SystemExit("no SPARK_INPUT_AUDIO*: run as a Spark gpu_task (see the docstring)")
    stems = input_dirs("SPARK_INPUT_STEMS")
    rest = {}
    for item in a.prefix:
        name, sep, value = item.partition("=")
        if not sep or not name:
            raise SystemExit(f"--prefix {item!r}: expected NAME=REST")
        rest[name] = value
    raw_out, raw_ckpt = os.environ.get("SPARK_OUTPUT_LABELS", ""), os.environ.get("SPARK_CHECKPOINT_DIR", "")
    if not raw_out.strip() or not raw_ckpt.strip():
        raise SystemExit("SPARK_OUTPUT_LABELS and SPARK_CHECKPOINT_DIR must be set")
    out, ckpt = Path(raw_out), Path(raw_ckpt)
    done = ckpt / "labels"
    done.mkdir(parents=True, exist_ok=True)
    todo = clips(audio, rest)
    if a.limit:
        todo = todo[:a.limit]
    names = [i for i, _ in todo]
    stem_of = stem_index(stems, rest) if stems else {}
    missing = [i for i in names if stems and i not in stem_of]
    if missing:
        raise SystemExit(f"{len(missing)} clip(s) have no drums.wav under the stems inputs, e.g. {missing[:3]}")
    total = len(todo)
    print(f"STEP 0/{total} clips from {len(audio)} input(s); stems: {bool(stems)}", flush=True)

    from scripts import adtof_labels as A  # torch-free import; the model loads on the first clip

    t_run = time.monotonic()
    for i, (clip, src) in enumerate(todo, 1):
        if (done / f"{clip}.kick_weighted.json").exists():
            print(f"STEP {i}/{total} {clip} (done before)", flush=True)
            continue
        doc = label_one(clip, src, stem_of.get(clip), done)
        r = doc.get("refinement") or {}
        print(f"STEP {i}/{total} {clip} snares {r.get('v0_snare_count')}->{doc['snare_count']} "
              f"gated={r.get('gated')} {doc['wall_seconds']}s", flush=True)
        if _stop:
            print(f"SIGTERM: {i}/{total} done, exiting {PREEMPTED} to resume", flush=True)
            return PREEMPTED

    out.mkdir(parents=True, exist_ok=True)
    for n in names:
        for suffix in (".kick_weighted.json", ".act.npz"):
            f = done / f"{n}{suffix}"
            if f.exists():
                atomic_write(out / f.name, f.read_bytes())
    refine = A.refine_module()
    prov = {"purpose": "ADTOF drum labels for training clips, refined label-free (blinky-corpus "
                       "docs/DRUM_LABEL_FINDINGS.md). V2 is the only rule applied; everything else is a flag.",
            "generator": A.generator_refined(refine, A.decoder_identity()),
            "inputs": {"clips": names, "stems": bool(stems)},
            "job": os.environ.get("SPARK_JOB_ID"), "run_seconds": round(time.monotonic() - t_run, 1),
            "summary": summarise(done, names)}
    atomic_write(out / "PROVENANCE.json", (json.dumps(prov, indent=1) + "\n").encode())
    print(f"DONE {json.dumps(prov['summary'])}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
