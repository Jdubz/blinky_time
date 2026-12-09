# Ported from Jdubz/blinky-firmware tests/tools/test_staging_download.py at commit
# 33e005982c34e7c3664215cacf767bd20910deb2, for blinky-server's own copy in hosttools/
# (2026-11-24 decoupling). Changes are marked "[blinky_time: ...]".
"""firmware_release.download_staging (#349): only a verified staging build of exactly that commit."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

# [blinky_time: hosttools/, the vendored copies]
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import firmware_release as fr  # noqa: E402

SHA = "ab" * 20
SLUG = fr.FIRMWARE_REPO  # [blinky_time: the explicit repo, not a checkout's remote]


def fake_gh(tmp: Path, **over: Any) -> Any:
    """gh as GitHub would answer for a good staging build of SHA; ``over`` breaks one part."""
    hexb, uf2b = b":00000001FF\n", b"UF2"
    manifest = {"build": 216, "version": f"b216-dev-{SHA[:8]}", "channel": "dev", "git_sha": SHA,
                "files": {"blinky-things-b216.hex": hashlib.sha256(hexb).hexdigest(),
                          "blinky-things-b216.uf2": hashlib.sha256(uf2b).hexdigest()}}
    manifest.update(over.get("manifest", {}))
    # [blinky_time: dev=True answers for a dev-build.yml artifact (download_dev).]
    dev = over.get("dev", False)
    prefix = "dev-firmware" if dev else "staging-firmware"
    run = {"path": fr.DEV_WORKFLOW if dev else fr.STAGING_WORKFLOW,
           "event": "workflow_dispatch" if dev else "workflow_run", "conclusion": "success",
           "repository": {"full_name": SLUG}, **over.get("run", {})}
    arts = over.get("artifacts", [{"expired": False, "created_at": "2026-11-04T00:00:00Z",
                                   "workflow_run": {"id": 9}}])
    compare = {"status": over.get("compare", "ahead")}

    def gh(*args: str, capture: bool = True) -> str:
        if args[0] == "api" and "actions/artifacts" in args[1]:
            assert f"name={prefix}-{SHA}" in args[1]
            return json.dumps({"artifacts": arts})
        if args[0] == "api" and "actions/runs/9" in args[1]:
            return json.dumps(run)
        if args[0] == "api" and "/compare/" in args[1]:
            assert not dev  # a dev build is on some branch, not necessarily staging
            return json.dumps(compare)
        if args[:2] == ("run", "download"):
            assert args[-2:] == ("-R", SLUG)  # [blinky_time: names the repo, never the cwd's]
            assert args[args.index("--name") + 1] == f"{prefix}-{SHA}"
            out = Path(args[args.index("--dir") + 1])
            (out / "manifest.json").write_text(json.dumps(manifest))
            (out / "blinky-things-b216.hex").write_bytes(over.get("hex", hexb))
            (out / "blinky-things-b216.uf2").write_bytes(uf2b)
            return ""
        raise AssertionError(args)

    return gh


def test_a_good_staging_build_downloads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fr, "gh", fake_gh(tmp_path))
    keep = tmp_path / "unrelated.txt"
    keep.write_text("x")
    r = fr.download_staging(SHA, tmp_path)
    assert r["manifest"]["version"] == f"b216-dev-{SHA[:8]}" and r["hex"].is_file()
    assert r["hex"].parent == tmp_path / SHA and keep.exists()  # nothing else under out is touched


@pytest.mark.parametrize("over,why", [
    ({"artifacts": []}, "no staging build"),
    ({"artifacts": [{"expired": True, "created_at": "x", "workflow_run": {"id": 9}}]}, "no staging build"),
    ({"run": {"path": ".github/workflows/release.yml"}}, "not built by"),
    ({"run": {"event": "push"}}, "not built by"),
    ({"run": {"repository": {"full_name": "someone/fork"}}}, "another repository"),
    ({"run": {"conclusion": "failure"}}, "concluded failure"),
    ({"compare": "diverged"}, "not on staging"),
    ({"manifest": {"channel": "release"}}, "not the dev build"),
    ({"manifest": {"git_sha": "cd" * 20}}, "not the dev build"),
    ({"manifest": {"version": "b216-abababab"}}, "not the dev build"),
    ({"hex": b"tampered"}, "sha256 mismatch"),
])
def test_anything_else_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                  over: dict[str, Any], why: str) -> None:
    monkeypatch.setattr(fr, "gh", fake_gh(tmp_path, **over))
    with pytest.raises(fr.ReleaseError, match=why):
        fr.download_staging(SHA, tmp_path)


def test_a_short_sha_is_refused() -> None:
    with pytest.raises(fr.ReleaseError, match="full commit sha"):
        fr.download_staging(SHA[:12], "/nonexistent")


# [blinky_time: download_dev, the box's GitHub fallback for the build service: a dev-build.yml
# artifact, the same verification.]
def test_a_good_github_dev_build_downloads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fr, "gh", fake_gh(tmp_path, dev=True))
    r = fr.download_dev(SHA, tmp_path)
    assert r["manifest"]["version"] == f"b216-dev-{SHA[:8]}" and r["hex"].parent == tmp_path / SHA
    assert r["channel"] == "dev" and r["stable"] is False and r["sha"] == SHA


@pytest.mark.parametrize("over,why", [
    ({"artifacts": []}, "no GitHub dev build"),
    ({"run": {"path": fr.STAGING_WORKFLOW}}, "not built by"),
    # A fork PR's workflow runs as pull_request: whatever it names its artifact, it is refused.
    ({"run": {"event": "pull_request"}}, "not built by"),
    ({"run": {"event": "push"}}, "not built by"),
    ({"run": {"repository": {"full_name": "someone/fork"}}}, "another repository"),
    ({"run": {"conclusion": "failure"}}, "concluded failure"),
    ({"manifest": {"git_sha": "cd" * 20}}, "not the dev build"),
    ({"hex": b"tampered"}, "sha256 mismatch"),
])
def test_anything_else_from_github_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                              over: dict[str, Any], why: str) -> None:
    monkeypatch.setattr(fr, "gh", fake_gh(tmp_path, dev=True, **over))
    with pytest.raises(fr.ReleaseError, match=why):
        fr.download_dev(SHA, tmp_path)
    with pytest.raises(fr.ReleaseError, match="full commit sha"):
        fr.download_dev(SHA[:12], tmp_path)


# [blinky_time: verify_dev_package, the checks download_staging runs on the artifact, shared
# with the build service's packages (build-service/, docs/DEV_LOOP.md).]
def write_package(d: Path, **manifest_over: Any) -> Path:
    hexb, uf2b = b":00000001FF\n", b"UF2"
    d.mkdir(parents=True, exist_ok=True)
    (d / "blinky-things-b216.hex").write_bytes(hexb)
    (d / "blinky-things-b216.uf2").write_bytes(uf2b)
    m = {"build": 216, "version": f"b216-dev-{SHA[:8]}", "channel": "dev", "git_sha": SHA,
         "files": {"blinky-things-b216.hex": hashlib.sha256(hexb).hexdigest(),
                   "blinky-things-b216.uf2": hashlib.sha256(uf2b).hexdigest()}}
    m.update(manifest_over)
    (d / "manifest.json").write_text(json.dumps(m))
    return d


def test_a_good_dev_package_verifies(tmp_path: Path) -> None:
    r = fr.verify_dev_package(write_package(tmp_path / "pkg"), SHA)
    assert r["manifest"]["version"] == f"b216-dev-{SHA[:8]}"
    assert r["hex"].name == "blinky-things-b216.hex" and r["uf2"].name == "blinky-things-b216.uf2"


@pytest.mark.parametrize("over,why", [
    ({"channel": "release"}, "not the dev build"),
    ({"git_sha": "cd" * 20}, "not the dev build"),
    ({"version": "b216-dev-cdcdcdcd"}, "not the dev build"),
    ({"build": 215}, "not the dev build"),
    ({"files": {"blinky-things-b216.uf2": "0" * 64}}, "no sha256 for blinky-things-b216.hex"),
])
def test_a_wrong_dev_package_is_refused(tmp_path: Path, over: dict[str, Any], why: str) -> None:
    with pytest.raises(fr.ReleaseError, match=why):
        fr.verify_dev_package(write_package(tmp_path / "pkg", **over), SHA)


def test_a_tampered_or_incomplete_dev_package_is_refused(tmp_path: Path) -> None:
    d = write_package(tmp_path / "pkg")
    (d / "blinky-things-b216.uf2").write_bytes(b"tampered")
    with pytest.raises(fr.ReleaseError, match="sha256 mismatch"):
        fr.verify_dev_package(d, SHA)
    (d / "blinky-things-b216.uf2").unlink()
    with pytest.raises(fr.ReleaseError, match="missing"):
        fr.verify_dev_package(d, SHA)
    with pytest.raises(fr.ReleaseError, match="manifest.json"):
        fr.verify_dev_package(tmp_path / "empty", SHA)
    with pytest.raises(fr.ReleaseError, match="full commit sha"):
        fr.verify_dev_package(d, SHA[:12])


# [blinky_time: a newer artifact of the same name from a run that isn't trusted (a fork PR's)
# doesn't shadow the good one: the newest whose run passes the checks is taken.]
def test_a_newer_artifact_from_an_untrusted_run_does_not_shadow_a_good_one(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    arts = [{"expired": False, "created_at": "2026-11-05T00:00:00Z", "workflow_run": {"id": 10}},
            {"expired": False, "created_at": "2026-11-04T00:00:00Z", "workflow_run": {"id": 9}}]
    good = fake_gh(tmp_path, dev=True, artifacts=arts)
    fork = {"path": ".github/workflows/pr.yml", "event": "pull_request", "conclusion": "success",
            "repository": {"full_name": "someone/fork"}}
    downloaded: list[str] = []

    def gh(*args: str, capture: bool = True) -> str:
        if args[0] == "api" and "actions/runs/10" in args[1]:
            return json.dumps(fork)
        if args[:2] == ("run", "download"):
            downloaded.append(args[2])
        return good(*args, capture=capture)

    monkeypatch.setattr(fr, "gh", gh)
    r = fr.download_dev(SHA, tmp_path)
    assert downloaded == ["9"] and r["sha"] == SHA
    # Only the untrusted one: refused, with its reason.
    monkeypatch.setattr(fr, "gh", lambda *a, **k: json.dumps({"artifacts": arts[:1]})
                        if "actions/artifacts" in a[1] else gh(*a, **k))
    with pytest.raises(fr.ReleaseError, match="not built by"):
        fr.download_dev(SHA, tmp_path)
