#!/usr/bin/env python3
"""A label set: one training-label directory assembled from several Spark jobs' published labels.

The training corpus's drum labels come from one `adtof_corpus_job.py` job per two-digit clip-id
prefix, each publishing `<id>.kick_weighted.json`, `<id>.act.npz` and a `PROVENANCE.json` under its
own key in the Spark's object store. A label set (`label_sets/<name>.json`, committed) names those
jobs, so a training run uses exactly the labels it says and never a superseded job's.

The file:
  name               the set's name; the assembled dir records it (LABEL_SET.json)
  generator_version  every PROVENANCE.json and every label file must carry this version
  stems              optional: what every PROVENANCE.json must say about the drum stems
  clips              how many clips the set labels, in total
  store_prefix       the store key of a job's labels, with `{job}` for its id
  jobs               {two-digit prefix: job id}, one job per prefix
  superseded         {job id: why}: jobs that must never be used

Assembly (`assemble`) takes each job's staged labels (on the Spark, the training job's inputs
`labels_<prefix>`; locally, what `fetch` downloaded) and copies the label files into one dir. It
refuses unless:
- each job's PROVENANCE.json names that job (never a superseded one) and the generator version;
- each job labelled only clips under its own prefix, and its label files are exactly the clips its
  provenance lists;
- every label file records the generator version and the same decoder as its provenance, and all
  the jobs record the same decoder (prep then checks it against its own, adtof_labels.check_decoder);
- the set holds `clips` clips, and, given the corpus's clip ids, exactly one label file per clip.

The dir also gets LABEL_SET.json: the set, each job's generator record and the decoder.
prepare_dataset.py refuses a config's label set unless that record matches (`check_assembled`).

  show LABEL_SET             validate the file and print the training job's inputs (no network)
  verify LABEL_SET           check each job's PROVENANCE.json against the store's manifest (Spark API)
  fetch LABEL_SET OUT        download every label file and assemble them into OUT (Spark API)

LABEL_SET is relative to ml-training/ (e.g. label_sets/adtof_v3.json). The Spark commands read
SPARK_JOB_API and SPARK_API_KEY as adtof_corpus_submit.py does. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

ML = Path(__file__).resolve().parents[1]
SCHEMA = 1
LABEL_SUFFIX = ".kick_weighted.json"
PROVENANCE = "PROVENANCE.json"
RECORD = "LABEL_SET.json"
INPUT_PREFIX = "labels_"  # a job's input name: labels_00 ... (SPARK_INPUT_LABELS_00 on the Spark)
JOB_ID = re.compile(r"^[0-9a-f]{32}$")
PREFIX = re.compile(r"^[0-9]{2}$")
AUDIO_EXTENSIONS = (".mp3", ".wav", ".flac", ".ogg")  # as prepare_dataset.py pairs audio with labels


class LabelSetError(RuntimeError):
    pass


def validate(ls: Mapping[str, Any]) -> dict[str, Any]:
    """The label set, checked: well formed, one distinct job per prefix, no superseded job."""
    if ls.get("schema") != SCHEMA:
        raise LabelSetError(f"label set schema {ls.get('schema')!r}: this code reads {SCHEMA}")
    for key, kind in (("name", str), ("generator_version", int), ("clips", int), ("store_prefix", str),
                      ("jobs", dict), ("superseded", dict)):
        if not isinstance(ls.get(key), kind):
            raise LabelSetError(f"label set: {key!r} must be a {kind.__name__}")
    if not re.fullmatch(r"[a-z0-9_]+", ls["name"]):
        raise LabelSetError(f"label set name {ls['name']!r}: lowercase letters, digits and _ only")
    if "{job}" not in ls["store_prefix"] or not ls["store_prefix"].endswith("/"):
        raise LabelSetError(f"store_prefix {ls['store_prefix']!r} must contain {{job}} and end in /")
    if not ls["jobs"]:
        raise LabelSetError("label set names no jobs")
    for prefix, job in ls["jobs"].items():
        if not PREFIX.match(prefix) or not isinstance(job, str) or not JOB_ID.match(job):
            raise LabelSetError(f"jobs: {prefix!r}: {job!r} is not a two-digit prefix and a job id")
    jobs = list(ls["jobs"].values())
    if len(set(jobs)) != len(jobs):
        raise LabelSetError("jobs: the same job is named for two prefixes")
    stale = sorted(j for j in jobs if j in ls["superseded"])
    if stale:
        raise LabelSetError(f"jobs: superseded job(s) {stale} must not be used: "
                            + "; ".join(str(ls["superseded"][j]) for j in stale))
    if "stems" in ls and not isinstance(ls["stems"], bool):
        raise LabelSetError("label set: 'stems' must be true or false")
    return dict(ls)


def load(path: str | Path) -> dict[str, Any]:
    """A label set file; a relative path is relative to ml-training/ (the bundle root on the Spark)."""
    p = Path(path)
    if not p.is_absolute():
        p = ML / p
    try:
        doc = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        raise LabelSetError(f"label set {path}: {e}") from None
    return validate(doc)


def store_key(ls: Mapping[str, Any], prefix: str) -> str:
    return str(ls["store_prefix"]).format(job=ls["jobs"][prefix])


def inputs(ls: Mapping[str, Any]) -> dict[str, str]:
    """The training job's extra inputs: {labels_<prefix>: that job's labels key prefix}."""
    return {INPUT_PREFIX + p: store_key(ls, p) for p in sorted(ls["jobs"])}


def staged_dirs(ls: Mapping[str, Any], environ: Mapping[str, str]) -> dict[str, Path]:
    """{prefix: staged dir} from the gpu_task environment (SPARK_INPUT_LABELS_<prefix>). Raises
    naming every input that wasn't staged."""
    out, missing = {}, []
    for p in sorted(ls["jobs"]):
        var = "SPARK_INPUT_" + (INPUT_PREFIX + p).upper()
        raw = environ.get(var, "")
        if not raw or not Path(raw).is_dir():
            missing.append(var)
        else:
            out[p] = Path(raw)
    if missing:
        raise LabelSetError(f"label set {ls['name']}: inputs not staged: {', '.join(missing)}. Submit with "
                            f"`spark_jobs.py train CONFIG --label-set <its label_set>`")
    return out


def check_provenance(ls: Mapping[str, Any], prefix: str, prov: Mapping[str, Any]) -> list[str]:
    """One job's PROVENANCE.json against the set: its clip ids, sorted."""
    want = ls["jobs"][prefix]
    job = prov.get("job")
    if job in ls["superseded"]:
        raise LabelSetError(f"{prefix}: {PROVENANCE} is superseded job {job}: {ls['superseded'][job]}")
    if job != want:
        raise LabelSetError(f"{prefix}: {PROVENANCE} is job {job}, the label set names {want}")
    gen = prov.get("generator") or {}
    if gen.get("version") != ls["generator_version"]:
        raise LabelSetError(f"{prefix}: job {job} is generator version {gen.get('version')}, "
                            f"the label set is version {ls['generator_version']}")
    if not gen.get("decoder"):
        raise LabelSetError(f"{prefix}: job {job} records no decoder")
    prov_inputs = prov.get("inputs") or {}
    if "stems" in ls and prov_inputs.get("stems") is not ls["stems"]:
        raise LabelSetError(f"{prefix}: job {job} ran with stems={prov_inputs.get('stems')}, "
                            f"the label set says stems={ls['stems']}")
    clips = prov_inputs.get("clips")
    if not isinstance(clips, list) or not clips:
        raise LabelSetError(f"{prefix}: job {job}'s {PROVENANCE} lists no clips")
    stray = [c for c in clips if not str(c).startswith(prefix)]
    if stray:
        raise LabelSetError(f"{prefix}: job {job} labelled {len(stray)} clip(s) outside its prefix, "
                            f"e.g. {stray[:3]}")
    if len(set(clips)) != len(clips):
        raise LabelSetError(f"{prefix}: job {job} lists a clip twice")
    return sorted(str(c) for c in clips)


def check_coverage(ls: Mapping[str, Any], by_prefix: Mapping[str, list[str]],
                   clips: Iterable[str] | None) -> list[str]:
    """Every clip in exactly one job, the set's count, and (given) exactly the corpus's clips."""
    seen: dict[str, str] = {}
    for prefix, ids in sorted(by_prefix.items()):
        for c in ids:
            if c in seen:
                raise LabelSetError(f"clip {c} is labelled by both {seen[c]} and {prefix}")
            seen[c] = prefix
    if len(seen) != ls["clips"]:
        raise LabelSetError(f"label set {ls['name']} holds {len(seen)} clips, it says {ls['clips']}")
    if clips is not None:
        want = set(clips)
        missing, extra = sorted(want - seen.keys()), sorted(seen.keys() - want)
        if missing or extra:
            raise LabelSetError(f"label set {ls['name']} against the corpus: {len(missing)} clip(s) without a "
                                f"label file (e.g. {missing[:3]}), {len(extra)} label file(s) for no clip "
                                f"(e.g. {extra[:3]})")
    return sorted(seen)


def collect(ls: Mapping[str, Any], dirs: Mapping[str, Path],
            clips: Iterable[str] | None = None) -> tuple[dict[str, Path], dict[str, Any]]:
    """({clip id: its label file}, the record) from each prefix's staged dir, checked as the module
    docstring says."""
    if set(dirs) != set(ls["jobs"]):
        raise LabelSetError(f"staged prefixes {sorted(dirs)} != the label set's {sorted(ls['jobs'])}")
    files: dict[str, Path] = {}
    by_prefix: dict[str, list[str]] = {}
    generators: dict[str, Any] = {}
    decoder = None
    for prefix in sorted(dirs):
        d = dirs[prefix]
        try:
            prov = json.loads((d / PROVENANCE).read_text())
        except (OSError, ValueError) as e:
            raise LabelSetError(f"{prefix}: {d / PROVENANCE}: {e}") from None
        ids = check_provenance(ls, prefix, prov)
        gen = prov["generator"]
        if decoder is None:
            decoder = gen["decoder"]
        elif gen["decoder"] != decoder:
            raise LabelSetError(f"{prefix}: job {prov['job']} decoded with {gen['decoder']}, "
                                f"other jobs with {decoder}")
        have = {f.name[: -len(LABEL_SUFFIX)]: f for f in d.iterdir() if f.name.endswith(LABEL_SUFFIX)}
        missing, extra = sorted(set(ids) - have.keys()), sorted(have.keys() - set(ids))
        if missing or extra:
            raise LabelSetError(f"{prefix}: job {prov['job']}: {len(missing)} listed clip(s) without a label "
                                f"file (e.g. {missing[:3]}), {len(extra)} unlisted label file(s) "
                                f"(e.g. {extra[:3]})")
        for c in ids:
            try:
                g = json.loads(have[c].read_text()).get("generator") or {}
            except (OSError, ValueError) as e:
                raise LabelSetError(f"{prefix}: {have[c].name}: {e}") from None
            # The whole generator record (version, decoder, refinement and the adapt model's fit), not just
            # its version: LABEL_SET.json records the job's generator as the one that made these targets.
            if g != gen:
                raise LabelSetError(f"{prefix}: {have[c].name}'s generator record differs from its job's "
                                    f"(version {g.get('version')} vs {gen.get('version')}): not this job's labels")
            files[c] = have[c]
        by_prefix[prefix] = ids
        generators[prefix] = {"job": prov["job"], "clips": len(ids), "generator": gen}
    check_coverage(ls, by_prefix, clips)
    record = {"label_set": dict(ls), "clips": len(files), "decoder": decoder, "jobs": generators}
    return files, record


def assemble(ls: Mapping[str, Any], dirs: Mapping[str, Path], out: Path,
             clips: Iterable[str] | None = None) -> dict[str, Any]:
    """Copy the checked label files into `out` (built beside it, then moved into place) and write
    its LABEL_SET.json. An existing `out` is replaced only if it is an assembled dir or empty."""
    files, record = collect(ls, dirs, clips)
    out = Path(out)
    if out.exists() and any(out.iterdir()) and not (out / RECORD).is_file():
        raise LabelSetError(f"{out} exists and isn't an assembled label set (no {RECORD}): not replacing it")
    tmp = out.with_name(out.name + ".assembling")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    for c, src in files.items():
        shutil.copyfile(src, tmp / f"{c}{LABEL_SUFFIX}")
    (tmp / RECORD).write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")
    if out.exists():
        shutil.rmtree(out)
    tmp.rename(out)
    return record


def check_assembled(labels_dir: Path, ls: Mapping[str, Any]) -> dict[str, Any]:
    """Raise unless `labels_dir` was assembled from exactly this label set (its record) and still
    holds every label file. Returns the record."""
    try:
        record = json.loads((Path(labels_dir) / RECORD).read_text())
    except (OSError, ValueError) as e:
        raise LabelSetError(f"{labels_dir} is not an assembled label set ({e}): assemble it with "
                            f"scripts/label_set.py (docs/ML_STORAGE_LAYOUT.md)") from None
    got = record.get("label_set") or {}
    for key in ("name", "generator_version", "clips", "jobs"):
        if got.get(key) != ls.get(key):
            raise LabelSetError(f"{labels_dir} was assembled from a different label set: {key} "
                                f"{got.get(key)!r} != {ls.get(key)!r}")
    n = sum(1 for f in Path(labels_dir).iterdir() if f.name.endswith(LABEL_SUFFIX))
    if n != ls["clips"]:
        raise LabelSetError(f"{labels_dir} holds {n} label files, its label set {ls['clips']}")
    return record


def audio_clips(audio_dir: Path) -> list[str]:
    """The clip ids prep would pair: the audio files directly in the dir."""
    return sorted(f.stem for f in Path(audio_dir).iterdir()
                  if f.is_file() and f.suffix.lower() in AUDIO_EXTENSIONS)


# --- the Spark side: verify and fetch through the Job API (no network in the functions above) -------


MANIFEST = "datasets/blinky-corpus/MANIFEST.json"
AUDIO_PREFIX = "datasets/blinky-corpus/audio/"


def manifest_clips(c: Any) -> list[str]:
    m = json.loads(c.get_artifact(MANIFEST, 256 * 1024 * 1024))
    return sorted(f["key"][len(AUDIO_PREFIX):-4] for f in m["files"]
                  if f["key"].startswith(AUDIO_PREFIX) and f["key"].endswith(".mp3"))


def provenances(c: Any, ls: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {p: json.loads(c.get_artifact(store_key(ls, p) + PROVENANCE)) for p in sorted(ls["jobs"])}


def verify(c: Any, ls: Mapping[str, Any]) -> dict[str, Any]:
    """Each job's PROVENANCE.json against the set, and its clips against the store's manifest: the
    check before a training run, with one request per job."""
    provs = provenances(c, ls)
    by_prefix = {p: check_provenance(ls, p, prov) for p, prov in provs.items()}
    decoders = {json.dumps(prov["generator"]["decoder"], sort_keys=True) for prov in provs.values()}
    if len(decoders) != 1:
        raise LabelSetError(f"the jobs record {len(decoders)} different decoders: {sorted(decoders)}")
    ids = check_coverage(ls, by_prefix, manifest_clips(c))
    return {"label_set": ls["name"], "clips": len(ids), "jobs": {p: len(v) for p, v in by_prefix.items()},
            "decoder": json.loads(decoders.pop())}


def fetch(c: Any, ls: Mapping[str, Any], out: Path, workers: int = 8) -> dict[str, Any]:
    """Download each job's PROVENANCE.json and label files into `<out>.parts/<prefix>/` (resumable:
    files already there are kept), then assemble them into `out` against the store's manifest."""
    from concurrent.futures import ThreadPoolExecutor

    parts = Path(str(out) + ".parts")
    clips = manifest_clips(c)
    dirs = {}
    for p, prov in provenances(c, ls).items():
        ids = check_provenance(ls, p, prov)
        d = parts / f"{p}-{prov['job']}"  # keyed by job: a replacement job never reuses another job's files
        d.mkdir(parents=True, exist_ok=True)
        (d / PROVENANCE).write_text(json.dumps(prov, indent=1) + "\n")
        todo = [i for i in ids if not (d / f"{i}{LABEL_SUFFIX}").is_file()]

        def get(clip: str, d: Path = d, key: str = store_key(ls, p)) -> None:
            data = c.get_artifact(key + clip + LABEL_SUFFIX)
            tmp = d / f"{clip}{LABEL_SUFFIX}.tmp"
            tmp.write_bytes(data)
            tmp.replace(d / f"{clip}{LABEL_SUFFIX}")

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(get, todo))
        print(f"{p}: job {prov['job']}: {len(ids)} label files ({len(todo)} downloaded)", flush=True)
        dirs[p] = d
    return assemble(ls, dirs, out, clips)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("show", "verify"):
        sub.add_parser(name).add_argument("label_set")
    f = sub.add_parser("fetch")
    f.add_argument("label_set")
    f.add_argument("out", type=Path)
    a = ap.parse_args(argv)
    try:
        ls = load(a.label_set)
        if a.cmd == "show":
            print(json.dumps({"name": ls["name"], "clips": ls["clips"], "inputs": inputs(ls)}, indent=1))
            return 0
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from adtof_corpus_submit import client  # SPARK_JOB_API / SPARK_API_KEY, as the labelling runs

        c = client()
        if a.cmd == "verify":
            print(json.dumps(verify(c, ls), indent=1))
        else:
            rec = fetch(c, ls, a.out)
            print(json.dumps({"label_set": ls["name"], "out": str(a.out), "clips": rec["clips"]}, indent=1))
    except LabelSetError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
