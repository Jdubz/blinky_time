"""The worker against a stub firmware tree: package, toolchain check, persistence, recovery."""

import hashlib
import json
import time

from conftest import TOOLCHAIN, run_git

from blinky_build import toolchain


def test_build_produces_a_staging_style_package(client, service, remote, worker_env):
    w = worker_env()
    _, b = client.post_sha(remote.tip)
    assert w.run_once()
    code, view = client.req("GET", f"/v1/builds/{b['id']}")
    assert view["state"] == "done", view
    assert view["version"] == f"b211-dev-{remote.tip[:8]}"
    assert view["error"] is None and "done in" in view["log_tail"]
    pkg = service.cfg.jobs / b["id"] / "package"
    # Every target's artifacts, the ESP32-S3's included, as the staging build packages them.
    assert sorted(p.name for p in pkg.iterdir()) == [
        "blinky-things-b211-esp32s3.app.bin", "blinky-things-b211-esp32s3.bin",
        "blinky-things-b211.hex", "blinky-things-b211.uf2", "manifest.json"]
    m = json.loads((pkg / "manifest.json").read_text())
    assert m["channel"] == "dev" and m["git_sha"] == remote.tip
    # Each target built in its own directory, packaged from its build.json.
    assert m["platforms"] == {"nrf52840": {"core": "nrf52840"}, "esp32s3": {"core": "esp32s3"}}
    assert (pkg / "blinky-things-b211-esp32s3.bin").read_bytes().startswith(b"merged:")
    build_log = (service.cfg.jobs / b["id"] / "build.log").read_text()
    assert "scripts/build.sh --target nrf52840 --dev" in build_log
    assert "scripts/build.sh --target esp32s3 --dev" in build_log
    for t in ("nrf52840", "esp32s3"):
        assert (service.cfg.jobs / b["id"] / f"compile-{t}.log").is_file()
    for name, digest in m["files"].items():
        assert hashlib.sha256((pkg / name).read_bytes()).hexdigest() == digest
    assert not (service.cfg.jobs / b["id"] / "src").exists()  # removed after the build
    assert not w.run_once()  # nothing left


def test_toolchain_mismatch_fails_clearly(client, service, remote, worker_env):
    other = toolchain.fingerprint(remote.work)
    other["toolchain"] = {**other["toolchain"], "core": "Seeeduino:nrf52@1.1.9"}
    w = worker_env(other)
    _, b = client.post_sha(remote.tip)
    w.run_once()
    view = client.req("GET", f"/v1/builds/{b['id']}")[1]
    assert view["state"] == "failed"
    assert view["error"].startswith("toolchain mismatch: rebuild the worker image")
    assert "core: commit 'Seeeduino:nrf52@1.1.10', image 'Seeeduino:nrf52@1.1.9'" in view["error"]
    assert not (service.cfg.jobs / b["id"] / "package").exists()


def test_toolchain_mismatch_on_a_target_pin(client, service, remote, worker_env):
    """The image installs every target's toolchain: a commit asking for another ESP32-S3 core
    (or a target the image lacks) is a mismatch; a target's build-only fields are not."""
    fp = toolchain.fingerprint(remote.work)
    other = json.loads(json.dumps(fp))
    other["targets"]["esp32s3"]["core"] = "esp32:esp32@3.3.11"
    assert toolchain.differences(fp, other) == [
        "esp32s3 core: commit 'esp32:esp32@3.3.12', image 'esp32:esp32@3.3.11'"]
    del other["targets"]["esp32s3"]
    assert toolchain.differences(fp, other) == ["target esp32s3: in the commit, not in the image"]
    spec = json.loads((remote.work / "tools/targets/esp32s3.json").read_text())
    spec["defines"] = {"BLINKY_CORE_RENDER": 0}
    (remote.work / "tools/targets/esp32s3.json").write_text(json.dumps(spec))
    assert toolchain.differences(toolchain.fingerprint(remote.work), fp) == []


def test_one_target_failing_fails_the_build(client, service, remote, worker_env):
    new = remote.commit_file("FAIL_BUILD_esp32s3", "1\n", "broken S3")
    remote.push()
    w = worker_env()
    _, b = client.post_sha(new)
    w.run_once()
    view = client.req("GET", f"/v1/builds/{b['id']}")[1]
    assert view["state"] == "failed"
    assert "scripts/build.sh --target esp32s3 --dev failed" in view["error"]
    assert "esp32s3 compile.log, last" in view["log_tail"]
    assert not (service.cfg.jobs / b["id"] / "package").exists()


def test_toolchain_mismatch_on_patch_or_tflite(remote):
    fp = toolchain.fingerprint(remote.work)
    changed = json.loads(json.dumps(fp))
    changed["patches"]["tinyusb-cdc-patched-marker.patch"] = "0" * 64
    changed["tflite_ref"] = "1" * 40
    diffs = toolchain.differences(fp, changed)
    assert any(d.startswith("patches/tinyusb-cdc-patched-marker.patch") for d in diffs)
    assert any(d.startswith("tflite_ref") for d in diffs)
    # The comment key is not part of the pin.
    pin = dict(TOOLCHAIN, _comment="reworded")
    (remote.work / "tools/firmware_toolchain.json").write_text(json.dumps(pin))
    assert toolchain.differences(toolchain.fingerprint(remote.work), fp) == []


def test_build_failure_reports_log(client, service, remote, worker_env):
    new = remote.commit_file("FAIL_BUILD_nrf52840", "1\n", "broken")
    remote.push()
    w = worker_env()
    _, b = client.post_sha(new)
    w.run_once()
    view = client.req("GET", f"/v1/builds/{b['id']}")[1]
    assert view["state"] == "failed"
    assert "scripts/build.sh --target nrf52840 --dev failed" in view["error"]
    assert "build broken on purpose" in view["log_tail"]
    assert "x.cpp:1: the real error" in view["log_tail"]  # compile.log's tail, not build.sh's grep
    assert (service.cfg.jobs / b["id"] / "compile-nrf52840.log").is_file()


def test_incremental_tree_keeps_unchanged_mtimes(client, service, remote, worker_env, tmp_path):
    w = worker_env()
    _, b1 = client.post_sha(remote.tip)
    w.run_once()
    src = tmp_path / "src"
    other = src / "blinky-things/other.cpp"
    main = src / "blinky-things/main.cpp"
    other_mtime, main_mtime = other.stat().st_mtime_ns, main.stat().st_mtime_ns
    time.sleep(0.05)
    new = remote.commit_file("blinky-things/main.cpp", "int main() { return 42; }\n", "change")
    remote.push()
    _, b2 = client.post_sha(new)
    w.run_once()
    assert client.req("GET", f"/v1/builds/{b2['id']}")[1]["state"] == "done"
    assert other.stat().st_mtime_ns == other_mtime  # untouched: arduino-cli reuses its object
    assert main.stat().st_mtime_ns > main_mtime  # changed: rebuilt
    assert run_git(src, "rev-parse", "HEAD") == new


def test_build_cannot_persist_git_config(client, service, remote, worker_env, tmp_path):
    w = worker_env()
    _, b1 = client.post_sha(remote.tip)
    w.run_once()
    cfg = tmp_path / "src/.git/config"
    cfg.write_text(cfg.read_text() + "[core]\n\thooksPath = scripts\n")
    (tmp_path / "src/.git/info").mkdir(exist_ok=True)
    (tmp_path / "src/.git/info/attributes").write_text("* filter=evil\n")
    _, b2 = client.post_sha(remote.base)
    w.run_once()
    assert client.req("GET", f"/v1/builds/{b2['id']}")[1]["state"] == "done"
    assert "hooksPath = scripts" not in cfg.read_text()
    assert not (tmp_path / "src/.git/info/attributes").exists()


def test_build_cache_is_per_toolchain_and_stale_ones_pruned(client, remote, worker_env, tmp_path):
    w = worker_env()
    _, b = client.post_sha(remote.tip)
    w.run_once()
    mine = f"tc-{toolchain.fingerprint_id(w.baked)}"
    assert (tmp_path / "cache" / mine / "tmp").is_dir()
    # arduino-cli's build cache ($XDG_CACHE_HOME/arduino) is on the cache volume, not in HOME,
    # one per target.
    for t in ("nrf52840", "esp32s3"):
        marker = tmp_path / "cache" / mine / f"xdg-cache-{t}" / "arduino" / "last-build"
        assert marker.read_text().strip() == remote.tip[:8]
    (tmp_path / "cache" / "tc-0123456789abcdef").mkdir()
    w.prune_caches()
    assert sorted(p.name for p in (tmp_path / "cache").iterdir()) == [mine]


def test_recover_marks_interrupted_builds_failed(client, service, remote, worker_env):
    w = worker_env()
    _, b = client.post_sha(remote.tip)
    service.store.claim(b["id"])
    service.store.set_status(b["id"], state="building")
    w.recover()
    view = client.req("GET", f"/v1/builds/{b['id']}")[1]
    assert view["state"] == "failed" and "restarted" in view["error"]
    # A resubmit builds again.
    _, again = client.post_sha(remote.tip)
    assert again["id"] != b["id"]
    assert w.run_once()
    assert client.req("GET", f"/v1/builds/{again['id']}")[1]["state"] == "done"


def test_bundle_build_end_to_end(client, service, remote, worker_env, tmp_path):
    new = remote.commit_file("blinky-things/main.cpp", "int main() { return 77; }\n", "dev")
    b = remote.bundle(tmp_path / "e.bundle", [f"{remote.tip}..HEAD"])
    _, job = client.post_bundle(new, b.read_bytes())
    worker_env().run_once()
    view = client.req("GET", f"/v1/builds/{job['id']}")[1]
    assert view["state"] == "done" and view["version"] == f"b211-dev-{new[:8]}"


def test_bench_key_build_is_its_own_build(client, service, remote, worker_env):
    """``ota_bench_key``: every target built with --ota-bench-key, as a separate build of the
    sha (kind build:bench), never served for a plain request of it or the other way round."""
    w = worker_env()
    _, plain = client.post_sha(remote.tip)
    code, bench = client.post_sha(remote.tip, bench=True)
    assert code == 202 and bench["id"] != plain["id"]
    assert client.post_sha(remote.tip, bench=True)[1]["id"] == bench["id"]  # in flight
    assert w.run_once() and w.run_once()
    view = client.req("GET", f"/v1/builds/{bench['id']}")[1]
    assert view["state"] == "done" and view["ota_bench_key"] is True, view
    assert "ota_bench_key" not in client.req("GET", f"/v1/builds/{plain['id']}")[1]
    log = (service.cfg.jobs / bench["id"] / "build.log").read_text()
    for t in ("nrf52840", "esp32s3"):
        assert f"scripts/build.sh --target {t} --dev --ota-bench-key" in log
        assert "bench-key" in (service.cfg.jobs / bench["id"] / f"compile-{t}.log").read_text()
        plain_log = (service.cfg.jobs / plain["id"] / f"compile-{t}.log").read_text()
        assert "release-key" in plain_log
    assert client.post_sha(remote.tip, bench=True)[1] == {
        "id": bench["id"], "state": "done", "sha": remote.tip}
    assert client.post_sha(remote.tip)[1]["id"] == plain["id"]
    code, data = client.req("GET", f"/v1/builds/{bench['id']}/package", raw=True)
    assert code == 200 and data[:2] == b"\x1f\x8b"  # the box downloads a bench build too


# A stub of blinky-firmware's tests/offchip/gate.py: records how it was called, writes the report
# and exits as the real one does (0 pass, 3 fail, 2 setup error) by a marker file in the tree.
GATE_PY = """
import json, os, sys
from pathlib import Path
a = sys.argv[1:]
out = Path(a[a.index("--out") + 1]); out.mkdir(parents=True)
(out / "call.json").write_text(json.dumps({"argv": a, "renode": os.environ.get("RENODE")}))
(out / "renode.log").write_text("renode log\\n")
(out / "frames.bin").write_bytes(b"x" * 1000)
if Path("GATE_SETUP").exists():
    sys.exit(2)
if Path("GATE_GARBLED").exists():
    (out / "gate.json").write_text('["not", "a", "report"]')
    sys.exit(3)
fail = Path("GATE_FAIL").exists()
steps = [{"name": "vchip asan edge-silence bucket", "status": "fail" if fail else "pass",
          "detail": "exit 3:\\n[VCHIP] FAIL render_budget at 1234 ms" if fail else ""},
         {"name": "renode nrf52840", "status": "pass", "detail": ""}]
(out / "gate.json").write_text(json.dumps({"status": "fail" if fail else "pass", "steps": steps}))
print("[GATE]", "FAIL" if fail else "PASS")
sys.exit(3 if fail else 0)
"""


def test_build_without_a_gate_says_absent(client, service, remote, worker_env):
    w = worker_env()
    _, b = client.post_sha(remote.tip)
    w.run_once()
    view = client.req("GET", f"/v1/builds/{b['id']}")[1]
    assert view["state"] == "done"
    assert view["gate"] == {"status": "absent", "seconds": 0.0, "failed": []}


def test_gate_runs_on_the_build_and_its_verdict_is_reported(
    client, service, remote, worker_env, tmp_path
):
    new = remote.commit_file("tests/offchip/gate.py", GATE_PY, "gate")
    remote.push()
    w = worker_env()
    _, b = client.post_sha(new)
    w.run_once()
    view = client.req("GET", f"/v1/builds/{b['id']}")[1]
    assert view["state"] == "done", view
    assert view["gate"]["status"] == "pass" and view["gate"]["failed"] == []
    assert "off-chip gate pass" in view["log_tail"]
    job = service.cfg.jobs / b["id"]
    # The report and the step logs are kept with the job; the bulky outputs are not.
    assert sorted(p.name for p in (job / "offchip").iterdir()) == ["gate.json", "renode.log"]
    call = json.loads(next((tmp_path / "cache").glob("tc-*/tmp/offchip/call.json")).read_text())
    out = str(tmp_path / "blinky-build-out")
    assert call["argv"][call["argv"].index("--nrf") + 1] == f"{out}/nrf52840"
    assert call["argv"][call["argv"].index("--s3") + 1] == f"{out}/esp32s3"
    assert call["renode"] == str(tmp_path / "offchip" / "renode" / "renode")


def test_gate_failure_keeps_the_build_and_says_what_failed(client, service, remote, worker_env):
    remote.commit_file("tests/offchip/gate.py", GATE_PY, "gate")
    new = remote.commit_file("GATE_FAIL", "1\n", "broken on purpose")
    remote.push()
    w = worker_env()
    _, b = client.post_sha(new)
    w.run_once()
    view = client.req("GET", f"/v1/builds/{b['id']}")[1]
    assert view["state"] == "done"  # the build is fine; the box refuses to flash it
    assert view["gate"]["status"] == "fail"
    assert view["gate"]["failed"] == [{"name": "vchip asan edge-silence bucket",
                                       "detail": "exit 3:\n[VCHIP] FAIL render_budget at 1234 ms"}]
    assert (service.cfg.jobs / b["id"] / "package" / "manifest.json").is_file()


def test_gate_that_cannot_run_is_an_error_not_a_verdict(client, service, remote, worker_env):
    remote.commit_file("tests/offchip/gate.py", GATE_PY, "gate")
    new = remote.commit_file("GATE_SETUP", "1\n", "setup error")
    remote.push()
    w = worker_env()
    _, b = client.post_sha(new)
    w.run_once()
    assert client.req("GET", f"/v1/builds/{b['id']}")[1]["gate"]["status"] == "error"


def test_gate_without_the_tools_is_unavailable(client, service, remote, worker_env):
    new = remote.commit_file("tests/offchip/gate.py", GATE_PY, "gate")
    remote.push()
    w = worker_env(tools=False)
    _, b = client.post_sha(new)
    w.run_once()
    view = client.req("GET", f"/v1/builds/{b['id']}")[1]
    assert view["state"] == "done"
    assert view["gate"] == {"status": "unavailable", "seconds": 0.0, "failed": []}


def test_gate_verdict_is_typed_on_the_way_out(service):
    from blinky_build.jobs import JobStore

    st = {"state": "done", "gate": {"status": "maybe", "seconds": "x",
                                    "failed": [{"name": 1, "detail": "d" * 5000}, "junk"]}}
    g = JobStore._gate_result(st)
    assert g["status"] == "fail" and g["seconds"] is None
    assert g["failed"] == [{"name": "1", "detail": "d" * 2000}]
    assert JobStore._gate_result({"state": "building", "gate": {"status": "pass"}}) is None


def test_gate_with_a_garbled_report_is_an_error(client, service, remote, worker_env):
    remote.commit_file("tests/offchip/gate.py", GATE_PY, "gate")
    new = remote.commit_file("GATE_GARBLED", "1\n", "garbled report")
    remote.push()
    w = worker_env()
    _, b = client.post_sha(new)
    w.run_once()
    view = client.req("GET", f"/v1/builds/{b['id']}")[1]
    assert view["state"] == "done" and view["gate"]["status"] == "error", view
