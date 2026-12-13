"""The build worker: no network, non-root, the pinned toolchain baked into its image.

It takes queued jobs from the shared volume one at a time and runs the firmware's own
steps exactly as blinky-firmware's .github/workflows/staging-build.yml does, for every build
target of the commit (tools/build_targets.py list: the nRF52840 and the ESP32-S3):
  scripts/build.sh --target <id> --dev --output-dir <out>/<id>   (each writes build.json:
                                           the stamped version and the manifest's toolchain)
  tools/firmware_release.py package --dev --target <id>=<out>/<id> ...
  the Version.h check
and writes package/ (manifest.json and every target's artifacts: blinky-things-b<N>.hex, .uf2,
-esp32s3.bin, -esp32s3.app.bin), build.log, compile-<id>.log and status.json back into the
job. Then the commit's off-chip gate (blinky-firmware tests/offchip/gate.py: the virtual chip
and both images in emulators, with the tools the image copies from the off-chip image) runs on
what was just built; its verdict is status.json's ``gate`` (pass | fail | error, or absent: a
commit from before the gate; unavailable: an image without the tools) and its report and logs
are offchip/ in the job. The gate never fails the build: the box's dev loop reads the verdict
and refuses to flash a build that failed it (blinky_time docs/DEV_LOOP.md).

A check job (kind ``check:<job>``, checks.py) runs one heavy job of the commit's own
.github/workflows/pr-validation.yml instead, step for step, in the same persistent checkout
with the corpus the commit pins (from the job) at corpus/, and writes its ``conclusion``
(success | failure) and each step's outcome and time into status.json. ``failed`` stays an
infrastructure error: a job the image can't run as written, a toolchain mismatch, a timeout.

A study job (kind ``study``, studies.py) runs the commit's own scripts/ci/tracker_study.sh in the
same way on the corpus the job carries, with the repo's branch heads fetched too (before_after's
base), and packs what it wrote into results.tar.gz, a failed study's too.

The checkout it builds in is one persistent tree at a fixed path (BLINKY_BUILD_SRC), moved
between commits with `git checkout`, so arduino-cli's sketch build directory (keyed by the
sketch path) stays warm and unchanged files keep their mtimes: an incremental build
recompiles only what changed. The build cache itself is on the cache volume. The pinned
toolchains sit at <src>/.arduino (the nRF52840's) and <src>/.arduino-<target> (each other
target's arduino_dir), root-owned and read-only to the build: arduino-cli
canonicalizes library paths and the firmware's tools/check_build_libs.py requires them
under <checkout>/<arduino_dir>, so they can't be symlinks.

Configuration (environment):
  BLINKY_BUILD_JOBS       the shared job volume (default /jobs)
  BLINKY_BUILD_CACHE      the warm build cache volume (default /cache): per toolchain,
                          arduino-cli's build cache ($XDG_CACHE_HOME) and TMPDIR
  BLINKY_BUILD_SRC        the persistent checkout, holding .arduino (default /opt/blinky/src)
  BLINKY_BUILD_TOOLCHAIN  the image's toolchain fingerprint (default /opt/blinky/toolchain.json)
  BLINKY_BUILD_OUTPUT     where scripts/build.sh writes, one directory per target
                          (default /tmp/blinky-build)
  BLINKY_BUILD_TIMEOUT    seconds per step (default 1800)
  BLINKY_BUILD_ROLE       build, check or study: only those jobs (default: every job). Workers on
                          one job volume need different roles and their own cache volumes
  BLINKY_OFFCHIP          the off-chip gate's tools (default /opt/offchip; the off-chip image's
                          layout: renode/, qemu/, NRF52840.svd.gz, the S140 hex)
"""

import importlib.metadata
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

from . import checks, studies, toolchain
from .gitutil import SAFE_CONFIG, safe_env
from .jobs import BUILD_BENCH, JobStore

HEARTBEAT_S = 10
ROLES = ("", "build", "check", "study")  # BLINKY_BUILD_ROLE: every job, or only that sort
GATE_SCRIPT = "tests/offchip/gate.py"
GATE_TIMEOUT_S = 20 * 60
GATE_DETAIL_CHARS = 1500
TARGET_ID_RE = re.compile(r"^[a-z0-9]+$")  # tools/build_targets.py's ID_RE


def log(msg):
    print(f"[worker {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] {msg}", file=sys.stderr,
          flush=True)


class BuildFailed(Exception):
    pass


class StepFailed(BuildFailed):
    """A command exited non-zero or timed out: for a build, the build failed; for a check,
    its verdict (a timeout fails a job on GitHub too). ``rc``: the exit code (None: timed out)."""

    def __init__(self, msg, rc=None):
        super().__init__(msg)
        self.rc = rc


class Config:
    def __init__(self, jobs, cache, src, toolchain_file, output, timeout, poll=1.0, home=None,
                 offchip="/opt/offchip", role=""):
        if role not in ROLES:
            raise ValueError(f"BLINKY_BUILD_ROLE is {role!r}, expected one of {ROLES}")
        self.role = role
        self.jobs, self.cache, self.src = Path(jobs), Path(cache), Path(src)
        self.toolchain_file, self.output = Path(toolchain_file), Path(output)
        self.timeout, self.poll = timeout, poll
        self.home = Path(home) if home else Path(os.environ.get("HOME", "/tmp"))
        self.offchip = Path(offchip)

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        return cls(
            jobs=env.get("BLINKY_BUILD_JOBS", "/jobs"),
            cache=env.get("BLINKY_BUILD_CACHE", "/cache"),
            src=env.get("BLINKY_BUILD_SRC", "/opt/blinky/src"),
            toolchain_file=env.get("BLINKY_BUILD_TOOLCHAIN", "/opt/blinky/toolchain.json"),
            output=env.get("BLINKY_BUILD_OUTPUT", "/tmp/blinky-build"),
            timeout=int(env.get("BLINKY_BUILD_TIMEOUT", "1800")),
            poll=float(env.get("BLINKY_BUILD_POLL", "1.0")),
            offchip=env.get("BLINKY_OFFCHIP", "/opt/offchip"),
            role=env.get("BLINKY_BUILD_ROLE", ""),
        )


# Written into the persistent checkout's .git/config before every sync: whatever a build
# changed there (it runs repo code with write access to its own tree) is discarded.
GIT_CONFIG = """[core]
\trepositoryformatversion = 0
\tfilemode = true
\tbare = false
\thooksPath = /dev/null
\tfsmonitor = false
[gc]
\tautoDetach = false
"""


class Worker:
    def __init__(self, cfg):
        self.cfg = cfg
        self.store = JobStore(cfg.jobs)
        baked = json.loads(cfg.toolchain_file.read_text(encoding="utf-8"))
        baked.pop("id", None)
        self.baked = baked
        self._stop = threading.Event()

    # ------------------------------------------------------------------ loop ---

    def heartbeat(self):
        d = self.cfg.jobs / ".worker"
        d.mkdir(parents=True, exist_ok=True)
        name = f"heartbeat-{self.cfg.role}" if self.cfg.role else "heartbeat"
        (d / name).write_text(f"{time.time()}\n", encoding="utf-8")

    def _heartbeats(self):
        while not self._stop.wait(HEARTBEAT_S):
            try:
                self.heartbeat()
            except OSError as e:
                log(f"heartbeat failed: {e}")

    def takes(self, kind):
        """Whether this worker runs jobs of ``kind``: a build never waits behind a check, nor
        either of them behind a study."""
        if kind.startswith("check:"):
            return self.cfg.role in ("", "check")
        return self.cfg.role in ("", "study" if kind == studies.KIND else "build")

    def recover(self):
        """A job left `building` (or claimed and never started) by a dead worker failed.
        One worker per role and job volume."""
        for job_id in self.store.ids():
            if not self.takes(self.store.kind(self.store.meta(job_id))):
                continue
            d = self.cfg.jobs / job_id
            st = self.store.status(job_id) or {}
            if st.get("state") == "building" or (
                (d / "claim").exists() and not (d / "status.json").exists()
            ):
                self.store.set_status(job_id, state="failed",
                                      error="the worker restarted during this build; submit again")
                shutil.rmtree(d / "src", ignore_errors=True)
                shutil.rmtree(d / "corpus", ignore_errors=True)
                log(f"{job_id}: marked failed (worker restarted)")

    def prune_caches(self):
        """Drop build caches of other toolchains: this image builds only its own."""
        keep = f"tc-{toolchain.fingerprint_id(self.baked)}"
        if not self.cfg.cache.is_dir():
            return
        for d in self.cfg.cache.iterdir():
            if d.name.startswith("tc-") and d.name != keep:
                shutil.rmtree(d, ignore_errors=True)
                log(f"removed the build cache of another toolchain: {d.name}")

    def run_once(self):
        job_id = self.store.next_queued(self.takes)
        if not job_id or not self.store.claim(job_id):
            return False
        kind = self.store.kind(self.store.meta(job_id))
        if kind.startswith("check:"):
            self.check(job_id, kind.split(":", 1)[1])
        elif kind == studies.KIND:
            self.check(job_id, kind)
        else:
            self.build(job_id, bench=kind == BUILD_BENCH)
        return True

    def run_forever(self):
        self.recover()
        self.prune_caches()
        self.heartbeat()
        threading.Thread(target=self._heartbeats, daemon=True).start()
        log(f"ready; toolchain {toolchain.fingerprint_id(self.baked)}")
        while True:
            if not self.run_once():
                time.sleep(self.cfg.poll)

    # ----------------------------------------------------------------- build ---

    def build(self, job_id, bench=False):
        d = self.cfg.jobs / job_id
        sha = self.store.meta(job_id)["sha"]
        t0 = time.monotonic()
        self.store.set_status(job_id, state="building", started_at=time.time())
        log(f"{job_id}: building {sha[:12]}")
        gate = None
        with open(d / "build.log", "a", encoding="utf-8") as logf:
            try:
                version, gate = self._build(d, sha, logf, bench)
            except BuildFailed as e:
                err, version = str(e), None
            except Exception as e:  # noqa: BLE001 - every failure ends the job, with a reason
                err, version = f"internal error: {e!r}", None
            else:
                err = None
            dur = round(time.monotonic() - t0, 1)
            if err:
                logf.write(f"\n=== FAILED after {dur}s: {err}\n")
            else:
                logf.write(f"\n=== done in {dur}s: {version}, off-chip gate {gate['status']}\n")
        shutil.rmtree(d / "src", ignore_errors=True)
        if err:
            self.store.set_status(job_id, state="failed", error=err, finished_at=time.time(),
                                  duration_s=dur)
            log(f"{job_id}: failed after {dur}s: {err}")
        else:
            self.store.set_status(job_id, state="done", version=version, error=None, gate=gate,
                                  finished_at=time.time(), duration_s=dur)
            log(f"{job_id}: done in {dur}s: {version}, off-chip gate {gate['status']}")

    # ----------------------------------------------------------------- check ---

    def image(self):
        """What this image provides for a check's download steps (checks.plan)."""
        names = set()
        for dist in importlib.metadata.distributions():
            name = dist.metadata.get("Name")
            if name:
                names.add(checks._norm(name))
        return {
            "python": f"{sys.version_info.major}.{sys.version_info.minor}",
            "arduino_cli": str((self.baked.get("toolchain") or {}).get("arduino_cli", "")),
            "pip": names & checks.PROVIDED_PIP,
        }

    def check(self, job_id, job):
        d = self.cfg.jobs / job_id
        sha = self.store.meta(job_id)["sha"]
        t0 = time.monotonic()
        self.store.set_status(job_id, state="building", started_at=time.time())
        log(f"{job_id}: check {job} of {sha[:12]}")
        steps, conclusion, err = [], None, None
        run = self._study if job == studies.KIND else self._check
        with open(d / "build.log", "a", encoding="utf-8") as logf:
            try:
                conclusion = run(d, sha, job, logf, steps)
            except BuildFailed as e:
                err = str(e)
            except Exception as e:  # noqa: BLE001 - every failure ends the job, with a reason
                err = f"internal error: {e!r}"
            dur = round(time.monotonic() - t0, 1)
            logf.write(f"\n=== {'FAILED: ' + err if err else conclusion} after {dur}s\n")
        shutil.rmtree(d / "src", ignore_errors=True)
        shutil.rmtree(d / "corpus", ignore_errors=True)
        if err:
            self.store.set_status(job_id, state="failed", error=err, steps=steps,
                                  finished_at=time.time(), duration_s=dur)
            log(f"{job_id}: check failed to run after {dur}s: {err}")
        else:
            self.store.set_status(job_id, state="done", conclusion=conclusion, error=None,
                                  steps=steps, finished_at=time.time(), duration_s=dur)
            log(f"{job_id}: check {job} {conclusion} in {dur}s")

    def _check(self, d, sha, job, logf, steps):
        import yaml  # the image's PyYAML (requirements-worker.txt); data only: safe_load

        logf.write(f"=== check {job} of {sha} (job {d.name})\n")
        logf.flush()
        self.sync(d / "src", sha, logf)
        src = self.cfg.src
        try:
            want = toolchain.fingerprint(src)
        except toolchain.ToolchainError as e:
            raise BuildFailed(f"cannot read this commit's toolchain pin: {e}") from None
        diffs = toolchain.differences(want, self.baked)
        if diffs:
            raise BuildFailed("toolchain mismatch: rebuild the worker image. " + "; ".join(diffs))
        self._corpus(d)
        try:
            wf = yaml.safe_load((src / checks.WORKFLOW).read_text(encoding="utf-8"))
            plan = checks.plan(wf, job, self.image())
        except (OSError, yaml.YAMLError) as e:
            raise BuildFailed(f"{checks.WORKFLOW} unreadable: {e}") from None
        except checks.Unsupported as e:
            raise BuildFailed(f"can't run as written: {e}") from None
        deadline = time.monotonic() + checks.job_timeout_s(wf, job, self.cfg.timeout)
        base = self._check_env()
        failed = False
        for step in plan:
            if step.provided:
                steps.append({"name": step.name, "outcome": "provided", "seconds": 0.0})
                logf.write(f"\n=== {step.name}: provided by the image ({step.provided})\n")
                continue
            if failed:
                steps.append({"name": step.name, "outcome": "skipped", "seconds": None})
                continue
            left = deadline - time.monotonic()
            if left <= 0:  # as on GitHub: the job timed out, a failure
                logf.write(f"\n=== {step.name}: the job's timeout passed\n")
                steps.append({"name": step.name, "outcome": "failure", "seconds": 0.0})
                failed = True
                continue
            t = time.monotonic()
            try:
                self._run(logf, ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c",
                                 step.script], {**base, **step.env}, step.name,
                          timeout=min(left, step.timeout_s or left))
                outcome = "success"
            except StepFailed:
                outcome, failed = "failure", True
            steps.append({"name": step.name, "outcome": outcome,
                          "seconds": round(time.monotonic() - t, 1)})
        return "failure" if failed else "success"

    def _corpus(self, d):
        """The job's corpus, at corpus/ in the checkout."""
        if not (d / "corpus").is_dir():
            raise BuildFailed("the job has no corpus")
        shutil.rmtree(self.cfg.src / "corpus", ignore_errors=True)
        shutil.copytree(d / "corpus", self.cfg.src / "corpus", symlinks=True)

    def _check_env(self):
        """The environment a check's or a study's commands start from, with an empty TMPDIR."""
        tmp = self.cfg.cache / "check-tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        self.cfg.home.mkdir(parents=True, exist_ok=True)
        return {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(self.cfg.home),
            "TMPDIR": str(tmp),
            "LANG": "C.UTF-8",
            "CI": "true",
            "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            **self.safe_directory(),
        }

    def _study(self, d, sha, _job, logf, _steps):
        """One tracker study (studies.py): its verdict is only whether the script succeeded."""
        meta = self.store.meta(d.name)
        try:
            inputs = studies.environment(meta.get("inputs"))
        except ValueError as e:
            raise BuildFailed(f"the job's inputs: {e}") from None
        logf.write(f"=== study of {sha} (job {d.name}) on corpus {meta.get('corpus')}: {inputs}\n")
        logf.flush()
        self.sync(d / "src", sha, logf, branches=True)
        if not (self.cfg.src / studies.SCRIPT).is_file():
            raise BuildFailed(f"this commit has no {studies.SCRIPT}: merge staging into its branch")
        self._corpus(d)
        env = self._check_env()
        out = Path(env["TMPDIR"]) / "study"
        out.mkdir()
        try:
            self._run(logf, ["bash", studies.SCRIPT, out], {**env, **inputs}, "study",
                      timeout=studies.TIMEOUT_S)
            return "success"
        except StepFailed:
            return "failure"
        finally:
            partial = d / f".{studies.RESULTS}.partial"
            with tarfile.open(partial, "w:gz") as tar:
                tar.add(out, arcname="study")
            os.replace(partial, d / studies.RESULTS)

    def safe_directory(self):
        """Git config, as environment (protected, like -c), that trusts the checkout: its
        directory is root's (sticky, so a build can't swap .arduino: Dockerfile.worker) while
        the repository in it is this user's, which git would otherwise refuse as "dubious
        ownership". The build's own git calls (scripts/build.sh) need it too. The worker
        rewrites .git/config before every sync, so trusting it adds nothing a build planted."""
        return {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": str(self.cfg.src),
        }

    def _git(self, logf, *args):
        cmd = ["git"]
        for c in SAFE_CONFIG:
            cmd += ["-c", c]
        cmd += ["-C", str(self.cfg.src), *map(str, args)]
        env = {**safe_env(), **self.safe_directory()}
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            logf.write(r.stdout + r.stderr)
            raise BuildFailed(f"git {args[0]} failed: {r.stderr.strip()[:300]}")
        return r.stdout.strip()

    def sync(self, job_src, sha, logf, branches=False):
        """Move the persistent checkout to ``sha`` from the job's checkout (local, no network).
        ``branches``: the repo's branch heads too, as origin/*, exactly as the job has them."""
        src = self.cfg.src
        src.mkdir(parents=True, exist_ok=True)
        if not (src / ".git").is_dir():
            self._git(logf, "init", "--quiet")
        (src / ".git/config").write_text(GIT_CONFIG, encoding="utf-8")
        for stray in ("info/attributes", "hooks"):
            p = src / ".git" / stray
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists():
                p.unlink()
        self._git(logf, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules",
                  "--no-write-fetch-head", *(["--prune"] if branches else []),
                  str(Path(job_src).resolve()), "+HEAD:refs/build/head",
                  *(["+refs/remotes/origin/*:refs/remotes/origin/*"] if branches else []))
        got = self._git(logf, "rev-parse", "refs/build/head")
        if got != sha:
            raise BuildFailed(f"job checkout is at {got}, not {sha}")
        self._git(logf, "checkout", "--quiet", "--force", "--detach", sha)
        # .arduino and .arduino-<target> (the baked toolchains) are ignored by the repo and
        # must survive -x.
        self._git(logf, "clean", "-ffdxq", "-e", "/.arduino", "-e", "/.arduino-*")
        if self._git(logf, "rev-parse", "HEAD") != sha:
            raise BuildFailed("checkout did not land on the job's commit")

    def _run(self, logf, cmd, env, what, timeout=None):
        timeout = self.cfg.timeout if timeout is None else timeout
        logf.write(f"\n=== {what}: {' '.join(map(str, cmd))}\n")
        logf.flush()
        t0 = time.monotonic()
        p = subprocess.Popen([str(c) for c in cmd], cwd=self.cfg.src, env=env, stdout=logf,
                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True)
        try:
            rc = p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            raise StepFailed(f"{what} timed out after {timeout:.0f}s") from None
        logf.write(f"=== {what}: exit {rc} in {time.monotonic() - t0:.1f}s\n")
        logf.flush()
        if rc != 0:
            raise StepFailed(f"{what} failed (exit {rc}); see the log", rc)

    def _build(self, d, sha, logf, bench=False):
        logf.write(f"=== job {d.name}: {sha}\n")
        logf.flush()
        self.sync(d / "src", sha, logf)
        src = self.cfg.src

        try:
            want = toolchain.fingerprint(src)
        except toolchain.ToolchainError as e:
            raise BuildFailed(f"cannot read this commit's toolchain pin: {e}") from None
        diffs = toolchain.differences(want, self.baked)
        if diffs:
            raise BuildFailed(
                "toolchain mismatch: rebuild the worker image (FIRMWARE_TOOLCHAIN_REF at a commit "
                "with this toolchain). " + "; ".join(diffs)
            )
        tc_id = toolchain.fingerprint_id(want)
        logf.write(f"=== toolchain {tc_id} (matches the image)\n")

        tc_cache = self.cfg.cache / f"tc-{tc_id}"
        tmp = tc_cache / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        self.cfg.home.mkdir(parents=True, exist_ok=True)
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(self.cfg.home),
            "TMPDIR": str(tmp),
            "LANG": "C.UTF-8",
            "PYTHON": sys.executable,
            "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            **self.safe_directory(),
        }
        # staging-build.yml, step for step: every target of the commit (tools/targets/,
        # `build_targets.py list`, the nRF52840 first) built by scripts/build.sh --target <id>
        # --dev into its own directory, then one `package --dev` of all of them.
        targets = self._targets(env)
        logf.write(f"=== targets: {' '.join(targets)}\n")
        out_root = self.cfg.output
        shutil.rmtree(out_root, ignore_errors=True)
        dirs = {}
        for t in targets:
            out = out_root / t
            # arduino-cli 1.3.1 keeps its sketch build directories and core cache in
            # build_cache.path, which defaults to os.UserCacheDir()/arduino, i.e.
            # $XDG_CACHE_HOME/arduino: on the cache volume, one tree per toolchain and target,
            # so the two targets' builds of the one sketch never share a build directory.
            xdg = tc_cache / f"xdg-cache-{t}"
            xdg.mkdir(parents=True, exist_ok=True)
            # A bench build (kind build:bench): firmware that trusts the bench OTA key, not
            # the release key (blinky-firmware blinky-things/ota/OtaKeys.h; -dev- only).
            extra = ["--ota-bench-key"] if bench else []
            what = f"scripts/build.sh --target {t} --dev{' --ota-bench-key' if bench else ''}"
            try:
                self._run(logf, ["bash", "scripts/build.sh", "--target", t, "--dev",
                                 "--output-dir", out, *extra],
                          {**env, "XDG_CACHE_HOME": str(xdg)}, what)
            except BuildFailed:
                # build.sh shows only a summary of its compile log, which the compiler's
                # -Werror flags can fill: the log's own tail has the real error.
                self._keep_compile_log(out, d, t, logf, tail=True)
                raise
            self._keep_compile_log(out, d, t, logf, tail=False)
            dirs[t] = out

        n = (src / "blinky-things/BUILD_NUMBER").read_text(encoding="utf-8").strip()
        if not n.isdigit():
            raise BuildFailed(f"BUILD_NUMBER is not a number: {n!r}")
        partial = d / "package.partial"
        shutil.rmtree(partial, ignore_errors=True)
        cmd = [sys.executable, "tools/firmware_release.py", "package", "--dev", "--build", n,
               "--sha", sha, "--out", partial]
        for t, out in dirs.items():
            cmd += ["--target", f"{t}={out}"]
        self._run(logf, cmd, env, "firmware_release.py package --dev")
        version = f"b{n}-dev-{sha[:8]}"
        self._check_package(partial, sha, int(n), version, self._artifacts(targets, int(n)))
        version_h = (src / "blinky-things/types/Version.h").read_text(encoding="utf-8")
        if f'"{version}"' not in version_h:
            raise BuildFailed(f"Version.h does not carry {version}")
        shutil.rmtree(d / "package", ignore_errors=True)
        os.replace(partial, d / "package")
        return version, self._gate(d, dirs, env, tmp, logf)

    def _gate(self, d, dirs, env, tmp, logf):
        """The commit's off-chip gate on the images just built: {status, seconds, failed}.
        status: pass | fail | error (it couldn't run as asked: a setup error or a timeout) |
        absent (the commit has no gate) | unavailable (this image has no tools). Its report
        (gate.json) and every step's log go to offchip/ in the job; the bulky outputs (frames,
        transcripts) stay in the cache's tmp."""
        if not (self.cfg.src / GATE_SCRIPT).is_file():
            logf.write(f"\n=== off-chip gate: absent (no {GATE_SCRIPT} in this commit)\n")
            return {"status": "absent", "seconds": 0.0, "failed": []}
        tools = {
            "RENODE": self.cfg.offchip / "renode" / "renode",
            "QEMU_XTENSA": self.cfg.offchip / "qemu" / "bin" / "qemu-system-xtensa",
            "RENODE_NRF52840_SVD": self.cfg.offchip / "NRF52840.svd.gz",
            "OFFCHIP_SOFTDEVICE": self.cfg.offchip / "s140_nrf52_7.3.0_softdevice.hex",
        }
        missing = [str(p) for p in tools.values() if not p.is_file()]
        if missing:
            logf.write(f"\n=== off-chip gate: unavailable (no {', '.join(missing)})\n")
            return {"status": "unavailable", "seconds": 0.0, "failed": []}
        work = tmp / "offchip"
        shutil.rmtree(work, ignore_errors=True)
        cmd = [sys.executable, GATE_SCRIPT, "--out", work]
        for t, flag in (("nrf52840", "--nrf"), ("esp32s3", "--s3")):
            if t in dirs:
                cmd += [flag, dirs[t]]
            else:
                cmd += ["--skip", "renode" if t == "nrf52840" else "qemu"]
        t0 = time.monotonic()
        try:
            self._run(logf, cmd, {**env, **{k: str(v) for k, v in tools.items()}},
                      "off-chip gate", timeout=GATE_TIMEOUT_S)
            rc_status = "pass"
        except StepFailed as e:
            rc_status = "fail" if e.rc == 3 else "error"  # gate.py: 3 failed, 2 setup error
        secs = round(time.monotonic() - t0, 1)
        failed = []
        keep = d / "offchip"
        shutil.rmtree(keep, ignore_errors=True)
        keep.mkdir()
        try:
            report = json.loads((work / "gate.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            report = None
        steps = report.get("steps") if isinstance(report, dict) else None
        if not isinstance(steps, list):
            rc_status = "error"  # a verdict without a readable report is no verdict
        else:
            shutil.copyfile(work / "gate.json", keep / "gate.json")
            for s in steps:
                if isinstance(s, dict) and s.get("status") in ("fail", "error"):
                    failed.append({"name": str(s.get("name"))[:200],
                                   "detail": str(s.get("detail", ""))[-GATE_DETAIL_CHARS:]})
        for p in work.glob("*.log"):
            shutil.copyfile(p, keep / p.name)
        for p in work.glob("vchip/*.log"):  # their own names: never over a top-level log
            shutil.copyfile(p, keep / f"vchip-{p.name}")
        lines = [f"=== off-chip gate: {rc_status} in {secs}s"]
        lines += [f"    {f['name']}: {(f['detail'].splitlines() or [''])[0]}" for f in failed]
        logf.write("\n".join(lines) + "\n")
        return {"status": rc_status, "seconds": secs, "failed": failed}

    def _targets(self, env):
        """The commit's build targets, as its own tools/build_targets.py lists them."""
        if not (self.cfg.src / "tools/build_targets.py").is_file():
            raise BuildFailed("this commit has no tools/build_targets.py (from before the build "
                              "targets): build it with the tooling of its own time")
        r = subprocess.run([sys.executable, "tools/build_targets.py", "list"], cwd=self.cfg.src,
                           env=env, capture_output=True, text=True, timeout=60)
        ids = r.stdout.split()
        if r.returncode != 0 or not ids or not all(TARGET_ID_RE.match(t) for t in ids):
            raise BuildFailed(f"build_targets.py list failed (exit {r.returncode}): "
                              f"{(r.stderr or r.stdout).strip()[:300]}")
        return ids

    def _artifacts(self, targets, n):
        """The file names the package must hold: each target's "artifacts" for build n."""
        names = set()
        for t in targets:
            try:
                spec = json.loads((self.cfg.src / f"tools/targets/{t}.json").read_text("utf-8"))
                names |= {a["name"].replace("{N}", str(n)) for a in spec["artifacts"]}
            except (OSError, ValueError, KeyError, TypeError) as e:
                raise BuildFailed(f"tools/targets/{t}.json: no artifact list ({e})") from None
        return names

    @staticmethod
    def _keep_compile_log(out, d, target, logf, tail):
        log_path = out / "compile.log"
        if not log_path.is_file():
            return
        shutil.copyfile(log_path, d / f"compile-{target}.log")
        if tail:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            logf.write(f"\n=== {target} compile.log, last {min(len(lines), 40)} lines:\n")
            logf.write("\n".join(line[:400] for line in lines[-40:]) + "\n")

    @staticmethod
    def _check_package(pkg, sha, n, version, names):
        import hashlib

        m = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
        if (m.get("channel"), m.get("git_sha"), m.get("version"), m.get("build")) != (
            "dev", sha, version, n
        ):
            raise BuildFailed(f"package manifest is not the dev build of {sha[:12]}: {m}")
        files = m.get("files") or {}
        if set(files) != names or {p.name for p in pkg.iterdir()} != names | {"manifest.json"}:
            raise BuildFailed(f"package files are not {sorted(names)} + manifest.json")
        for name in names:
            if hashlib.sha256((pkg / name).read_bytes()).hexdigest() != files[name]:
                raise BuildFailed(f"{name}: sha256 differs from the manifest")


def main():
    cfg = Config.from_env()
    Worker(cfg).run_forever()


if __name__ == "__main__":
    main()
