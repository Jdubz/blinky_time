"""The box's side of a tracker study on the build service (tracker_study.py)."""

from __future__ import annotations

import importlib.util
import io
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
_spec = importlib.util.spec_from_file_location("tracker_study", HERE / "tracker_study.py")
assert _spec and _spec.loader
ts = importlib.util.module_from_spec(_spec)
sys.modules["tracker_study"] = ts
_spec.loader.exec_module(ts)
dev = sys.modules["dev"]

SHA = "a" * 40
DONE: dict[str, Any] = {
    "id": "s1",
    "state": "done",
    "conclusion": "success",
    "study": {"study": "x"},
    "sha": SHA,
    "corpus": "c" * 40,
    "duration_s": 1500,
    "log_tail": "the end",
}


def archive(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text.encode()))
    return buf.getvalue()


class Service:
    """The build service: its answers in turn, the last one kept."""

    def __init__(self, *recs: Any) -> None:
        self.recs = list(recs)
        self.asked: list[tuple[str, dict[str, str]]] = []
        self.refuse: Exception | None = None

    def submit_study(self, sha: str, inputs: dict[str, str]) -> dict[str, Any]:
        if self.refuse:
            raise self.refuse
        self.asked.append((sha, inputs))
        return {"id": "s1"}

    def get_study(self, study_id: str) -> dict[str, Any]:
        assert study_id == "s1"
        r = self.recs.pop(0) if len(self.recs) > 1 else self.recs[0]
        if isinstance(r, Exception):
            raise r
        return dict(r)

    def study_results(self, study_id: str) -> bytes:
        return archive({"study/study.txt": "noise\nRESULTS: 1\nrow\n", "study/study.json": "{}"})


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    def go(svc: Service, *args: str) -> int:
        monkeypatch.setattr(ts, "BuildService", lambda *a: svc)
        monkeypatch.setattr(ts, "build_config", lambda: ("u", "t"))
        monkeypatch.setattr(ts, "POLL_S", 0.001)
        return int(ts.main([*args, "--out", str(tmp_path / "out")]))

    return go


def test_a_study_is_asked_waited_for_and_collected(run: Any, tmp_path: Path, capsys: Any) -> None:
    svc = Service({"state": "queued"}, dev.Unreachable("away"), {"state": "building"}, DONE)
    assert run(svc, "x", "--ref", SHA, "--shifts=0,-0.5", "--features", "K") == 0
    assert svc.asked == [(SHA, {"study": "x", "features": "K", "shifts": "0,-0.5"})]
    out = capsys.readouterr().out
    assert "RESULTS: 1\nrow" in out and "noise" not in out and "25 min" in out
    assert (tmp_path / "out/study.json").read_text() == "{}"


def test_a_failed_study_is_1_and_keeps_its_files(run: Any, tmp_path: Path, capsys: Any) -> None:
    assert run(Service({**DONE, "conclusion": "failure"}), "x", "--ref", SHA) == 1
    assert "the end" in capsys.readouterr().err and (tmp_path / "out/study.txt").exists()


def test_no_service_names_the_same_study_on_github(run: Any, capsys: Any) -> None:
    svc = Service(DONE)
    svc.refuse = dev.Unreachable("no answer")
    assert run(svc, "x", "--ref", SHA, "--base", "staging") == 2
    err = capsys.readouterr().err
    assert "gh workflow run tracker-study.yml" in err and "-f study=x -f base=staging" in err
    assert run(Service({**DONE, "state": "failed", "error": "no script"}), "x", "--ref", SHA) == 2


def test_a_deadline_leaves_the_study_to_be_collected(run: Any, capsys: Any) -> None:
    svc = Service({"state": "building"})
    assert run(svc, "x", "--ref", SHA, "--deadline-min", "0") == 3
    assert "--collect s1" in capsys.readouterr().err
    assert run(Service(DONE), "--collect", "s1") == 0


def test_nothing_is_unpacked_outside_the_directory(tmp_path: Path) -> None:
    with pytest.raises(tarfile.FilterError):
        ts.unpack(archive({"study/../../evil": "x"}), tmp_path / "out")
    assert not (tmp_path / "evil").exists()


def test_a_bad_ref_and_a_bad_archive_are_errors_not_tracebacks(
    run: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    svc = Service(DONE)
    monkeypatch.setattr(svc, "study_results", lambda i: archive({"study/../../evil": "x"}))
    assert run(svc, "x", "--ref", SHA) == 2
    assert "can't be unpacked safely" in capsys.readouterr().err

    def no_ref(*_: str) -> str:
        raise RuntimeError("gh api: no such commit")

    monkeypatch.setattr(ts, "gh", no_ref)
    assert run(Service(DONE), "x", "--ref", "nope") == 2
    assert "no such commit" in capsys.readouterr().err
