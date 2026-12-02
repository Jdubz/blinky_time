"""Label sets (scripts/label_set.py): the committed adtof_v3 set, assembly from staged labelling
jobs and every refusal, the Spark-side verify and fetch through a stub client (no network), and
spark_entry.py's wiring. Stdlib only, apart from the config test (pyyaml)."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

ML = Path(__file__).resolve().parents[1]
REPO = ML.parent
sys.path.insert(0, str(ML))

import spark_entry  # noqa: E402
from scripts import label_set as L  # noqa: E402

DECODER = {"function": "librosa.load", "librosa": "1.0.0", "soundfile": "0.14.0", "libsndfile": "1.2.2"}
JOB_A, JOB_B, OLD = "a" * 32, "b" * 32, "c" * 32


def make_set(tmp: Path | None = None, **over) -> dict:
    ls = {"schema": 1, "name": "test_set", "generator_version": 3, "stems": True, "clips": 4,
          "store_prefix": "blinky/labels/{job}/labels/", "jobs": {"00": JOB_A, "01": JOB_B},
          "superseded": {OLD: "made without stems"}}
    ls.update(over)
    return ls


def stage(root: Path, prefix: str, job: str, clips: list[str], *, version: int = 3,
          decoder: dict | None = None, stems: bool = True, files: list[str] | None = None) -> Path:
    """A staged labelling job's output, as adtof_corpus_job.py publishes it."""
    d = root / prefix
    d.mkdir(parents=True)
    gen = {"algorithm": "adtof_frame_rnn", "version": version, "decoder": decoder or DECODER}
    (d / L.PROVENANCE).write_text(json.dumps(
        {"generator": gen, "inputs": {"clips": clips, "stems": stems}, "job": job}))
    for c in files if files is not None else clips:
        (d / f"{c}{L.LABEL_SUFFIX}").write_text(json.dumps(
            {"onsets": [{"time": 0.5, "weight": 1.0, "type": "kick"}], "generator": gen}))
        (d / f"{c}.act.npz").write_bytes(b"not read")
    return d


@pytest.fixture
def staged(tmp_path: Path) -> dict[str, Path]:
    return {"00": stage(tmp_path / "in", "00", JOB_A, ["000001", "000002"]),
            "01": stage(tmp_path / "in", "01", JOB_B, ["010001", "010002"])}


CLIPS = ["000001", "000002", "010001", "010002"]


# --- the committed set ---------------------------------------------------------------------------


def test_the_committed_set_names_one_job_per_prefix_and_no_superseded_one():
    ls = L.load("label_sets/adtof_v3.json")
    assert ls["name"] == "adtof_v3" and ls["clips"] == 6093 and ls["generator_version"] == 3
    assert sorted(ls["jobs"]) == [f"{i:02d}" for i in range(16)]
    assert "35909a79d9df443cbf656c4ff248fbdd" in ls["superseded"]
    assert not set(ls["jobs"].values()) & set(ls["superseded"])
    ins = L.inputs(ls)
    assert sorted(ins) == [f"labels_{i:02d}" for i in range(16)]
    assert ins["labels_00"] == "blinky/adtof-labels-v2/2442cb87a9214d02a611ae9541bfda14/labels/"


def test_the_committed_set_matches_the_corpus_findings_table():
    doc = REPO / "corpus" / "docs" / "DRUM_LABEL_FINDINGS.md"
    if not doc.is_file():
        pytest.skip("corpus submodule not checked out")
    text = doc.read_text()
    m = re.search(r"^## The adapted training labels \(generator v3.*?(?=^## )", text, re.M | re.S)
    assert m, "the findings no longer have the generator-v3 section: re-point this test"
    table = dict(re.findall(r"^\| (\d\d) \| ([0-9a-f]{32}) \|$", m.group(0), re.M))
    assert table == L.load("label_sets/adtof_v3.json")["jobs"]
    assert "35909a79d9df443cbf656c4ff248fbdd" in m.group(0)  # the superseded job, named there too


def test_the_v38_config_trains_on_the_set(monkeypatch):
    pytest.importorskip("yaml")
    from scripts.audio import load_config

    monkeypatch.setenv("BLINKY_DATA", "/vol/data")
    monkeypatch.setenv("BLINKY_WORK", "/vol/work")
    cfg = load_config(str(ML / "configs" / "conv1d_w16_onset_v38_adtof_v3.yaml"))
    labels = cfg["labels"]
    assert labels["labels_type"] == "kick_weighted"
    assert L.load(labels["label_set"])["name"] == "adtof_v3"
    assert labels["kick_weighted_dir"] == cfg["data"]["labels_dir"] == "/vol/work/labels/adtof_v3"


# --- validation ----------------------------------------------------------------------------------


@pytest.mark.parametrize("over, match", [
    ({"jobs": {"00": OLD}}, "superseded"),
    ({"jobs": {"00": JOB_A, "01": JOB_A}}, "same job"),
    ({"jobs": {"0": JOB_A}}, "two-digit"),
    ({"jobs": {"00": "short"}}, "two-digit"),
    ({"jobs": {}}, "no jobs"),
    ({"store_prefix": "blinky/labels/"}, "{job}"),
    ({"schema": 2}, "schema"),
    ({"clips": "4"}, "'clips' must be a int"),
])
def test_a_malformed_set_is_refused(over, match):
    with pytest.raises(L.LabelSetError, match=re.escape(match)):
        L.validate(make_set(**over))


# --- assembly ------------------------------------------------------------------------------------


def test_assemble_copies_one_label_file_per_clip_and_records_the_set(staged, tmp_path):
    out = tmp_path / "work" / "labels" / "test_set"
    rec = L.assemble(make_set(), staged, out, CLIPS)
    assert sorted(f.name for f in out.iterdir()) == sorted(
        [f"{c}{L.LABEL_SUFFIX}" for c in CLIPS] + [L.RECORD])  # no activations, no provenance
    assert rec["clips"] == 4 and rec["decoder"] == DECODER
    assert {p: j["job"] for p, j in rec["jobs"].items()} == {"00": JOB_A, "01": JOB_B}
    assert L.check_assembled(out, make_set())["label_set"]["name"] == "test_set"
    # Again (a requeued job): the assembled dir is replaced, not merged into.
    (out / "999999.kick_weighted.json").write_text("{}")
    L.assemble(make_set(), staged, out, CLIPS)
    assert not (out / "999999.kick_weighted.json").exists()


def test_assemble_refuses_to_replace_a_dir_it_did_not_make(staged, tmp_path):
    out = tmp_path / "kick_weighted_drums"
    out.mkdir()
    (out / "000001.kick_weighted.json").write_text("{}")  # old band-generator labels
    with pytest.raises(L.LabelSetError, match="isn't an assembled label set"):
        L.assemble(make_set(), staged, out, CLIPS)
    assert (out / "000001.kick_weighted.json").read_text() == "{}"


def test_a_superseded_job_is_refused_even_when_staged_under_a_prefix(tmp_path):
    # The superseded job labelled four prefixes at once: staged as one of them, it fails twice over.
    dirs = {"00": stage(tmp_path, "00", OLD, ["000001", "000002"]),
            "01": stage(tmp_path, "01", JOB_B, ["010001", "010002"])}
    with pytest.raises(L.LabelSetError, match="superseded job"):
        L.assemble(make_set(), dirs, tmp_path / "out", CLIPS)


@pytest.mark.parametrize("case, match", [
    ("wrong_job", "the label set names"),
    ("old_version", "generator version 2"),
    ("no_stems", "stems=False"),
    ("outside_prefix", "outside its prefix"),
    ("missing_file", "without a label file"),
    ("extra_file", "unlisted label file"),
    ("file_version", "000002.kick_weighted.json's generator record differs from its job's (version 2 vs 3)"),
    ("decoder", "decoded with"),
    ("no_provenance", "PROVENANCE.json"),
])
def test_assemble_refuses_a_bad_job(tmp_path, case, match):
    root = tmp_path / "in"
    kw: dict = {}
    clips00, files00 = ["000001", "000002"], None
    job00 = JOB_A
    if case == "wrong_job":
        job00 = "d" * 32
    elif case == "old_version":
        kw["version"] = 2
    elif case == "no_stems":
        kw["stems"] = False
    elif case == "outside_prefix":
        clips00 = files00 = ["000001", "070001"]
    elif case == "missing_file":
        files00 = ["000001"]
    elif case == "extra_file":
        files00 = ["000001", "000002", "000003"]
    elif case == "decoder":
        kw["decoder"] = {**DECODER, "libsndfile": "1.0.31"}
    d00 = stage(root, "00", job00, clips00, files=files00, **kw)
    if case == "file_version":
        p = d00 / f"000002{L.LABEL_SUFFIX}"
        doc = json.loads(p.read_text())
        doc["generator"]["version"] = 2
        p.write_text(json.dumps(doc))
    if case == "no_provenance":
        (d00 / L.PROVENANCE).unlink()
    dirs = {"00": d00, "01": stage(root, "01", JOB_B, ["010001", "010002"])}
    with pytest.raises(L.LabelSetError, match=re.escape(match)):
        L.assemble(make_set(), dirs, tmp_path / "out", CLIPS)
    assert not (tmp_path / "out").exists()


def test_assemble_refuses_a_count_or_corpus_mismatch(staged, tmp_path):
    with pytest.raises(L.LabelSetError, match="holds 4 clips, it says 5"):
        L.assemble(make_set(clips=5), staged, tmp_path / "out", CLIPS)
    with pytest.raises(L.LabelSetError, match="1 clip\\(s\\) without a label file"):
        L.assemble(make_set(), staged, tmp_path / "out", CLIPS + ["010003"])
    with pytest.raises(L.LabelSetError, match="1 label file\\(s\\) for no clip"):
        L.assemble(make_set(), staged, tmp_path / "out", CLIPS[:3])
    with pytest.raises(L.LabelSetError, match="staged prefixes"):
        L.assemble(make_set(), {"00": staged["00"]}, tmp_path / "out", CLIPS)


def test_check_assembled_refuses_another_set_or_a_partial_dir(staged, tmp_path):
    out = tmp_path / "out"
    with pytest.raises(L.LabelSetError, match="not an assembled label set"):
        L.check_assembled(out, make_set())
    L.assemble(make_set(), staged, out, CLIPS)
    with pytest.raises(L.LabelSetError, match="different label set: jobs"):
        L.check_assembled(out, make_set(jobs={"00": JOB_A, "01": "e" * 32}))
    (out / f"010002{L.LABEL_SUFFIX}").unlink()
    with pytest.raises(L.LabelSetError, match="holds 3 label files"):
        L.check_assembled(out, make_set())


def test_staged_dirs_reads_the_gpu_task_inputs_and_names_the_missing_ones(staged, tmp_path):
    env = {"SPARK_INPUT_LABELS_00": str(staged["00"]), "SPARK_INPUT_LABELS_01": str(staged["01"])}
    assert L.staged_dirs(make_set(), env) == staged
    with pytest.raises(L.LabelSetError, match="SPARK_INPUT_LABELS_01.*--label-set"):
        L.staged_dirs(make_set(), {"SPARK_INPUT_LABELS_00": str(staged["00"])})


# --- verify and fetch through the Job API (a stub client) ---------------------------------------


class StubClient:
    """get_artifact over a dict of store keys; counts the requests."""

    def __init__(self, ls: dict, staged: dict[str, Path], audio: list[str]) -> None:
        self.objects = {L.MANIFEST: json.dumps(
            {"files": [{"key": f"{L.AUDIO_PREFIX}{c}.mp3"} for c in audio]
             + [{"key": "datasets/blinky-corpus/rir/processed/room.wav"}]}).encode()}
        for p, d in staged.items():
            for f in d.iterdir():
                self.objects[L.store_key(ls, p) + f.name] = f.read_bytes()
        self.gets: list[str] = []

    def get_artifact(self, key: str, max_bytes: int = 0) -> bytes:
        self.gets.append(key)
        if key not in self.objects:
            raise KeyError(key)
        return self.objects[key]


def test_verify_reads_only_the_provenance_and_the_manifest(staged):
    c = StubClient(make_set(), staged, CLIPS)
    out = L.verify(c, make_set())
    assert out == {"label_set": "test_set", "clips": 4, "jobs": {"00": 2, "01": 2}, "decoder": DECODER}
    assert len(c.gets) == 3
    with pytest.raises(L.LabelSetError, match="against the corpus"):
        L.verify(StubClient(make_set(), staged, CLIPS + ["020001"]), make_set())


def test_fetch_downloads_assembles_and_resumes(staged, tmp_path):
    c = StubClient(make_set(), staged, CLIPS)
    out = tmp_path / "labels" / "test_set"
    rec = L.fetch(c, make_set(), out, workers=2)
    assert rec["clips"] == 4 and L.check_assembled(out, make_set())
    assert not any(k.endswith(".act.npz") for k in c.gets)  # labels only
    c.gets.clear()
    L.fetch(c, make_set(), out, workers=2)
    assert not any(k.endswith(L.LABEL_SUFFIX) for k in c.gets)  # already downloaded


def test_the_cli_show_needs_no_network(capsys):
    assert L.main(["show", "label_sets/adtof_v3.json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["clips"] == 6093 and len(out["inputs"]) == 16


# --- spark_entry.py ------------------------------------------------------------------------------


def entry_cfg(ls_path: Path | None, kw: str) -> dict:
    labels = {"labels_type": "kick_weighted", "kick_weighted_dir": kw}
    if ls_path is not None:
        labels["label_set"] = str(ls_path)
    return {"labels": labels, "data": {"labels_dir": kw}}


def test_spark_entry_assembles_the_configs_label_set(staged, tmp_path, capsys):
    ls_path = tmp_path / "test_set.json"
    ls_path.write_text(json.dumps(make_set()))
    audio = tmp_path / "corpus" / "audio"
    audio.mkdir(parents=True)
    for c in CLIPS:
        (audio / f"{c}.mp3").write_bytes(b"")
    env = {"SPARK_INPUT_LABELS_00": str(staged["00"]), "SPARK_INPUT_LABELS_01": str(staged["01"])}
    kw = str(tmp_path / "work" / "labels" / "test_set")
    cfg = entry_cfg(ls_path, kw)

    rec = spark_entry.assemble_label_set(cfg, str(ls_path), None, audio, env)
    assert rec["clips"] == 4 and L.check_assembled(Path(kw), make_set())
    assert "LABELS test_set: 4 clips from 2 jobs" in capsys.readouterr().out

    assert spark_entry.assemble_label_set(entry_cfg(None, kw), None, None, audio, env) is None
    with pytest.raises(L.LabelSetError, match="config's labels.label_set is None"):
        spark_entry.assemble_label_set(entry_cfg(None, kw), str(ls_path), None, audio, env)
    with pytest.raises(L.LabelSetError, match="config's labels.label_set"):
        spark_entry.assemble_label_set(cfg, "label_sets/other.json", None, audio, env)
    with pytest.raises(L.LabelSetError, match="--labels-dir with a label set"):
        spark_entry.assemble_label_set(cfg, None, "labels/kick_weighted_drums", audio, env)
    with pytest.raises(L.LabelSetError, match="inputs not staged"):
        spark_entry.assemble_label_set(cfg, None, None, audio, {})
    (audio / "020001.mp3").write_bytes(b"")  # a clip the set doesn't label
    with pytest.raises(L.LabelSetError, match="without a label file"):
        spark_entry.assemble_label_set(cfg, None, None, audio, env)
    bad = entry_cfg(ls_path, kw)
    bad["data"]["labels_dir"] = "/elsewhere"
    with pytest.raises(L.LabelSetError, match="data.labels_dir"):
        spark_entry.assemble_label_set(bad, None, None, audio, env)


def test_a_label_file_from_another_refinement_is_refused(tmp_path):
    """Same version and decoder, but another generator record (another refinement or model fit): not
    this job's labels, whatever its version says."""
    d00 = stage(tmp_path / "in", "00", JOB_A, ["000001", "000002"])
    f = d00 / f"000002{L.LABEL_SUFFIX}"
    doc = json.loads(f.read_text())
    doc["generator"]["refine"] = {"adapt": {"model_fitted_at": "another fit"}}
    f.write_text(json.dumps(doc))
    dirs = {"00": d00, "01": stage(tmp_path / "in", "01", JOB_B, ["010001", "010002"])}
    with pytest.raises(L.LabelSetError, match="generator record differs"):
        L.assemble(make_set(), dirs, tmp_path / "out", CLIPS)


def test_fetch_downloads_a_replacement_jobs_files_afresh(staged, tmp_path):
    """Files fetched for one job are never reused for another job on the same prefix."""
    out = tmp_path / "labels" / "test_set"
    L.fetch(StubClient(make_set(), staged, CLIPS), make_set(), out, workers=2)
    new = "e" * 32
    staged2 = {"00": stage(tmp_path / "in2", "00", new, ["000001", "000002"]), "01": staged["01"]}
    ls2 = make_set(jobs={"00": new, "01": JOB_B})
    c = StubClient(ls2, staged2, CLIPS)
    rec = L.fetch(c, ls2, out, workers=2)
    assert rec["jobs"]["00"]["job"] == new
    got = {k for k in c.gets if k.endswith(L.LABEL_SUFFIX)}
    assert any(new in k for k in got) and not any(JOB_B in k for k in got)  # 00 fetched again, 01 reused

