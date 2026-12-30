# Claude Code Instructions for Blinky Project (tooling)

This file contains **critical behavior rules only**. Architecture, status, and historical context live in `docs/` (see the index at the bottom).

## Repositories (#357)

- **blinky_time** (this repo): the tooling: blinky-server (fleet, flashing, validation, the test box's staging suite), blinky-console (web UI, web flasher), ml-training, blinky-serial-mcp, the test box scripts (`scripts/testbox/`), fleet deploys (`scripts/deploy.sh`), device configs (`devices/registry/`). PRs go to `master` with CI green and the review addressed.
- **[blinky-firmware](https://github.com/Jdubz/blinky-firmware)**: the firmware (`blinky-things/`), bootloader, simulator, its tests, and its approval and release flow: a PR to `staging` (the box runs the blocking hardware checks on a firmware PR's head first: `Hardware test (PR)`, below), the box's confirmation of them for the `staging` commit (`Hardware test (staging)`, required for staging → master) and its non-blocking quality suite, then `master` and a candidate, promoted to stable by the owner. Its `CLAUDE.md` holds the firmware rules (bootloader changes, build workflow, audio changes in firmware). **This repo has no copy or checkout of it** (owner, 2026-11-24: the repos are completely decoupled; no submodule, no source dependency). blinky-server's release client and UF2 flash tool are its own, in `blinky-server/hosttools/` (vendored from blinky-firmware's `tools/` at `33e0059`; a fix to one copy doesn't reach the other).
- **[blinky-corpus](https://github.com/Jdubz/blinky-corpus)**: the validation corpus (`edm/`) and its scorers (`blinky_scoring`), pinned here as the **`corpus/` submodule**, the only one. The test box scores every run with its C++ scorer (`cpp/tools/blinky_score.cpp`, built into each deploy slot by `scripts/testbox/deploy.py`, run by `blinky_server/testing/scorer.py`); blinky-server imports none of its Python.
- **The repos meet only through published artifacts, the mel contract files and service APIs:**
  - **Artifacts:** releases (`bN`), staging builds (the `staging-firmware-<sha>` artifact and its manifest) and the on-demand dev builds the box falls back to when its build service is unreachable (`dev-firmware-<sha>`, `dev-build.yml`) are blinky-firmware's; blinky-server and the console's release mirror download them (`hosttools/firmware_release.py`).
  - **Contract files:** the mel front end, `ml-training/spec/mel_frontend_v1.json` and `mel_golden_v1.npz`, carried identically by both repos, each checking its own side in CI.
  - **Service APIs:** the box posts the "Hardware test (staging)" status on blinky-firmware and opens its promotion PRs, and posts "Hardware test (PR)" and a report comment on each firmware PR to `staging` (`scripts/testbox/pr_queue.py`: PRs from a branch of the repo only, never a fork's; the blocking yes/no hardware checks: upload, lights, audio, response, interfaces; a rig fault stays pending, never red; docs/TEST_BOX.md, "Hardware checks"). For the staging head it confirms them (same tree as a PR head that passed) or runs them, then runs the quality suite, whose "Quality suite (staging)" status is always success: scores never block; blinky-firmware's `release_promote.py` dispatches this repo's console deploy workflow; its `uf2_upload.py` calls blinky-server's HTTP API.
- **Cross-repo changes are a PR in each.** Wire protocols (`json info`, BLE, record, OTA) are mirrored by hand in blinky-server and blinky-console, which cite blinky-firmware's headers as their source: a protocol change is a firmware PR plus a PR here. A model from ml-training ships as a PR to blinky-firmware that copies the exported header in (`ml-training/README.md`, "Exporting a model").

## Git hooks: the fast CI checks run before every commit

Run `./scripts/install-hooks.sh` in every clone, scratch clones included: `hooks/pre-commit` and `hooks/pre-push` run `scripts/fast_checks.sh`, CI's lint, format and topology checks on just the changed files, with CI's pinned ruff (`docs/DEVELOPMENT.md`, "First-time setup"). A hook failure is a CI failure caught early: fix it, don't `--no-verify` past it.

## CRITICAL: Upload Safety (nRF52840)

**NEVER use `arduino-cli upload` or `adafruit-nrfutil dfu serial` on nRF52840.** The DFU serial protocol has race conditions that can brick devices, requiring SWD hardware to recover.

**Flashing connected devices: every deploy must run deploy.sh's hardened pipeline.** What's required is the mechanisms, not the script's name:
- a **stable release only**, downloaded and sha256-verified (`blinky-server/hosttools/firmware_release.py download`);
- an **explicit target list** (or `all`), with every ID validated;
- the **single flash path** (`FleetManager.flash_device` / `flash_fleet`), with auto-recovery armed for exactly the targets;
- `restore_runtime_settings` + `save`;
- the **post-deploy assertion** (exact version, audio counters, no error/DFU state).

Dropping any of these is what's forbidden. Two entry points run all of them:
- `./scripts/deploy.sh` from a workstation;
- `POST /api/fleet/deploy` on blinky-server (`blinky_server/firmware/deploy_pipeline.py`, the same modules; #269). It never compiles, and never flashes a local build.

Direct `curl` against the low-level `/api/fleet/upload`, `/api/fleet/flash`, or `/api/devices/{id}/command` with a device-mutating command (`device upload`, `reboot`) skips the pipeline, so it's forbidden. The server enforces this with an `X-Deploy-Tool` header that only `deploy.sh` sets: manual curl gets 403, and the API key alone isn't enough. When adding a new deploy path, build it on the same modules rather than reimplementing or skipping a step. From a workstation, use:

`./scripts/deploy.sh` requires an explicit `--devices` target — passing `all`, an explicit comma-separated list of device IDs, or `list` to enumerate candidates. Unscoped fleet flashes were removed in PR #140 after the cart_inner brick incident.

```bash
./scripts/deploy.sh --devices=all                   # latest STABLE release → all devices + verify
./scripts/deploy.sh --devices=cart_inner,cart_outer # scope to a subset
./scripts/deploy.sh --devices=list                  # show candidates and exit
./scripts/deploy.sh --devices=ID --release b214     # a specific STABLE release (deploy.sh is stable-only, #251)
```

Candidates and `--dev` builds go only through blinky-firmware's `tools/deploy_local.py` to a test device on this machine's USB, or the test box's dev mode (`scripts/testbox/dev.py`: build-service builds of owner commits, or their GitHub dev builds when the service is unreachable, to the box's test chips only; docs/DEV_LOOP.md). Staging builds go only through the test box's hardware checks and staging suite (`POST /api/test/hardware-checks`, `/api/test/staging`, or `/api/fleet/deploy-staging`: a server started with `--staging`, to the box's own enrolled chips only).

deploy.sh runs the full pipeline (select firmware → upload → flash → version-verify) and fails loud on any error. Bypassing it (even just to "save time") loses the version-verify step that catches partial flashes.

## CRITICAL: Only stable releases reach fleet and new devices

**Fleet and new devices get the latest *stable* GitHub release, never a local build.** See blinky-firmware's `docs/RELEASE_PROCESS.md`.

**Releases are made in blinky-firmware** (its `docs/RELEASE_PROCESS.md`): every merge to its master cuts a candidate, and only the owner promotes one to stable. Never promote on your own.

**Firmware that isn't stable** (candidates, and `--dev` builds of a clean tree, versioned `bN-dev-<sha>`) goes to exactly one device listed in blinky-firmware's `devices/test_devices.json`. The deploy tools refuse every other device. Never flash an uncommitted or unreleased build to any other device "just to try it": that is how b210 (12 fps) and b211 (silent mic) reached the hat.

**The deploy.sh-only rule is broader than firmware flashing.** It also covers any sequence of API calls that mutates persistent device state or device lifecycle: `device upload` (writes config to flash), `reboot`, `wipe_device_identity` (and its deprecated aliases `factory` / `reset`), fleet-wide config sweeps that loop over multiple settings, etc. Even though those go through `/api/devices/{id}/command` (not `/api/fleet/upload`), running them in an ad-hoc loop without a tested workflow leaves devices in `error`/`connecting` states and requires manual recovery. The server enforces this for the destructive subset (`device upload`, `reboot`, `wipe_device_identity`, `factory`, `reset` — see `blinky_server/api/deps.py:_DEPLOY_GATED_COMMAND_LIST` for the canonical list); for everything else the discipline is on the operator. **If a real test needs different device configurations, build firmware variants with each config baked in and deploy each via `deploy.sh` — do NOT script API config flips on running fleet devices.**

**The test box is the exception** (owner, 2026-11-23: "This is a test box, not strictly a validation CI box"). On a server started with `--staging`:
- `device upload`, `reboot` and the rest of the gated list go straight to one chip through `/api/devices/{id}/command`, with no `X-Deploy-Tool` header. Never forge that header anywhere. Fleet-wide broadcasts (`/api/fleet/command`) stay gated on the box too.
- Staging and dev builds, and every automatic test, go only to the chips enrolled in the box's `box_chips.json` (owner, 2026-12-30; `deploy_pipeline.require_test_devices`, `scripts/testbox/staging.py` `test_devices`). Any other device plugged in, a fleet device being set up say, is left alone and never waited for.
- The box's server keeps each chip on its device config entry: it compares on connect, uploads only on a difference and reboots once to apply it (`blinky_server/testing/box_config.py`, `docs/TEST_BOX.md`). Enrol a chip on the box (`~/.config/blinky/devices/`, `box_chips.json`), not by hand.
- **Device configs are private.** Real entries and chip serials never go in this repo: the box's are in `~/.config/blinky/devices/`, the fleet's in `~/.config/blinky/devices/fleet/` on the box. The repo has the format (`devices/registry/README.md`) and a made-up `example.json`, and ignores every other JSON there.
- The box's chips idle dark (config brightness 0) and test runs light them with the firmware's runtime-only `leds` override (`blinky_server/testing/leds.py`, `docs/TEST_BOX.md`). `leds` is box-only: the server refuses it on any other server and in fleet broadcasts, so fleet devices always keep their configured brightness.
- Stable deploys still go through `POST /api/fleet/deploy`. The firmware's 60-second rule between resets (below) still applies to every chip: space resets in any script that reconfigures one.

**Bare-chip recovery only:** blinky-firmware's `make uf2-upload UPLOAD_PORT=/dev/ttyACM0` (use when a device is bricked and not yet enrolled in the fleet).

**Device on THIS machine's USB (not the fleet server's):** blinky-firmware's `python tools/deploy_local.py --port COM4 --device-id <id>`. It carries deploy.sh's gates locally:
- **Explicit target:** `json info` `device.id` must match `--device-id`.
- **Pre-flight:** the device must be configured, with ≥ 75 s uptime if its `json info` reports `resetReason` (its reboot counter counts only fault resets), else ≥ 5 min 15 s (older firmware counts every boot until 5 min of uptime).
- **Firmware:** the latest stable release by default (downloaded, sha256-verified). `--release bN` selects a specific release, and `--dev` a local build of a clean tree (test devices only). Then the server's hex/UF2 validators run.
- **Bootloader identity before writing:** the drive's USB serial must equal the chip's, and the bootloader must be 0.8.0-10.
- **Post-deploy:** version, identity, config and BLE are checked *before* `save`, then `restore_runtime_settings` + `save` and a 75 s stability wait.
- **Audit:** every attempt is logged to `~/.local/share/blinky/local_flash_attempts.jsonl`.

Use `--dry-run` first. If an identity check refuses the drive, the bootloader times out back to the old app on its own.

**A personal device, from a browser (anyone, no repo):** `blinky-time.joshwentworth.com/#firmware` (blinky-console `FirmwarePage`; live since 2026-10-21 (PR #266), USB only. The Firebase deploy sets `VITE_FIRMWARE_UPDATES=on`, and removing that is the kill switch). It installs **stable releases only**, through the device's **signed OTA** path over USB (Web Serial; Bluetooth/NUS is built but hidden, `BLE_UPDATES_ENABLED`, until it passes on hardware): an Ed25519-signed manifest, then the image staged in QSPI while the old firmware runs, then `ota commit` (re-verified) and the bootloader installs it. It runs deploy_local.py's gates in the browser, except the uptime holds: it waits for 75 s of uptime (not 5 min 15 s) before resetting, since signed OTA only runs on b215+, whose reboot counter counts only fault resets (not the soft reset `ota commit` ends in); it watches the first 75 s after an update in the background instead of blocking. Don't weaken a gate in `blinky-console/src/services/firmware/` or `blinky-things/ota/` without changing the matching Python tool first. It is not a fleet-ops tool; use deploy.sh for the fleet. Design, bench results, rollout checklist and open items: blinky-firmware's `docs/WEB_FLASHER.md`.

**Release signing key:** blinky-firmware's concern (its `CLAUDE.md`, "Release signing key"). It lives only in blinky-firmware's environment `release-signing`, which has signed releases since b217; this repo's copy and `transfer-secrets.yml` were deleted afterwards. No offline backup has been verified to exist. Make one only to a recipient the owner gives, pinned in a reviewed workflow in blinky-firmware, never through a dispatch input.

blinky-server owns all serial/BLE connections — no port contention. See `docs/SAFETY.md` for the full safety model, `docs/BLE_REFERENCE.md` for BLE and BLE-DFU details.

**The test box's blinky-server runs this repo's merged master only.** Its PR runner (`scripts/testbox/pr_queue.py`) runs the blocking hardware checks on each firmware PR's head before it merges into `staging`; its staging runner (`scripts/testbox/staging.py`) confirms them for blinky-firmware's `staging` head (or runs them), posts the status there, and then runs the non-blocking quality suite. It runs from `~/blinky-deploy`, a symlink to one of two worktrees detached at master. `blinky-deploy.timer` (`scripts/testbox/deploy.py`) moves it to a new commit only after the commit's CI is green and its PR's last commit has a clean Claude review verdict ("No issues found"). It also has to change one of the server's paths (`SERVER_PATHS`: `blinky-server/`, `blinky-console/`, `scripts/testbox/`, and the `corpus` submodule; not `firmware`). Any other gated commit only moves `refs/blinky/deployable`, which the Spark training bundle is built from. Anything else is refused unless the owner runs `deploy.py --accept SHA REASON`. The deployer installs into the idle worktree and that slot's systemd units, then stops the server, which drains first (#325): new work is refused, every step or flash in flight finishes (`KillMode=mixed`, so only the server gets the SIGTERM), and durable jobs resume on the new code from their next step. Only then does it move the link and start the server; it switches back if the server comes up unhealthy. To change what the server runs, merge a PR. Never point the service at, or restart it from, the dev clone `~/blinky_time`. State: `deploy.py --status`; log: `journalctl -u blinky-deploy` (`docs/TEST_BOX.md`, Software setup).

**Risky firmware:** always test on unenclosed bare chips first (reset button + SWD pads accessible). Installed devices have no physical access.

**Unresponsive device recovery:** `uhubctl -a cycle -p <port>` → server flash → wait for re-enumeration. Last resort: physical reset. On the test box, blinky-server recovers a chip sitting in its USB bootloader by itself (120 s grace, armed stable image), and SWD through the chip's XIAO Debug Mate (blinky-firmware `scripts/swd_recover.sh`) is the last resort; a real cold boot there cuts both hub ports (chip and Debug Mate). See `docs/TEST_BOX.md`, "Recovery chain".

## Bootloader and firmware builds

Bootloader changes (`deploy-bootloader.sh`, the verifier, SWD recovery) and firmware builds (`scripts/build.sh`, the pinned toolchain) live in blinky-firmware with their rules. SWD recovery (the test box's XIAO Debug Mate, `docs/SWD_RECOVERY.md`) is described there; it is the only SWD path (the old SWD Pi is retired).

## CRITICAL: Single Flash Entry Point (blinky-server)

**Inside blinky-server, every flash routes through `FleetManager.flash_device()` → `_run_flash_job` → the guarded write impl. There is exactly one entry point; direct calls to the `_impl` functions are forbidden by design and raise `OutsideFlashJobContextError` at runtime.**

This is the structural fix for the 2026-05-17 cart_inner cascade: the legacy fleet had multiple parallel flash paths (`upload_firmware`, `upload_via_uf2`, `upload_uf2`, `upload_ble_dfu`, plus auto-recovery's separate code), each maintaining its own dedup state. A UF2 write succeeded but the route's verify timed out, the route then marked it FAILED, and auto-recovery's separate state machine saw "DFU device, not recently flashed" and re-flashed via BLE-DFU — over a successful UF2 write. Closing every parallel path is what makes the recurrence impossible. History and rationale: `docs/archive/FLASH_LOCKDOWN_PLAN.md`.

**The invariant** (do not break this without understanding why):

1. **There is exactly one public entry point: `FleetManager.flash_device(device_id, firmware_path, *, force=True)`.** Operator-facing routes (`POST /api/devices/{id}/flash`, `POST /api/fleet/flash` via `FleetManager.flash_fleet()`, `POST /api/flash-jobs` for explicit job creation) call it with `force=True` (default). The auto-recovery loop calls it with `force=False`. There is no other caller in production code.
2. **`force=False` consults dedup**: returns `None` if `should_attempt_auto_recovery` says no (in-flight, recent attempt within `FLASH_DEDUP_WINDOW_S=600s`, max attempts hit, or inside exponential backoff). `force=True` ignores those checks — the operator already accepted the cost.
3. **The actual writes live in guarded `_impl` functions**: `firmware.uf2_upload._uf2_write_impl_for_job` and `firmware.ble_dfu._ble_dfu_write_impl`. Each is `_`-prefixed, has `assert_inside_orchestrator(...)` as its first line, and raises `OutsideFlashJobContextError` if called outside `_run_flash_job` (the orchestrator that sets the `_inside_flash_job_orchestrator` ContextVar). The legacy public wrappers (`upload_uf2`, `upload_ble_dfu`, `upload_firmware`, `upload_via_uf2`) are deleted.
4. **The audit log is the persistent ledger.** Every terminal FlashJob writes one JSONL line to `~/.local/share/blinky-server/flash_attempts.jsonl`. On server start, the loader rebuilds `_recent_flash_attempts` from entries within the dedup window. The 10-minute "I just flashed this device" window survives restarts.

**Adding a new flash caller** (operator-facing, future MCP tool, etc.):
- Call `await fleet.flash_device(device_id, firmware_path)` with `force=True`.
- Wait on the returned `FlashJob` via `await job.wait_until_terminal(timeout=...)`.
- Inspect `job.state` for COMPLETED vs FAILED/ABANDONED, `job.error` for the failure detail.
- Do NOT import or call `_uf2_write_impl_for_job` / `_ble_dfu_write_impl` directly — the ContextVar guard will refuse them.

**Adding a new auto-recovery-style caller** (something that should respect dedup + max-attempts + backoff):
- Call with `force=False`. Returned `FlashJob` may be `None` if blocked.
- Don't track your own retry counter; the orchestrator's `_recovery_retry_state` is the single source of truth.

**Routes that mutate device state but aren't strictly "flashing"** still gate on `X-Deploy-Tool` (see the top of this file). Examples: `device upload <JSON>` (writes config to flash), `reboot`, `wipe_device_identity`. Those go through `/api/devices/{id}/command`, not `flash_device`. They have their own gating (`_DEPLOY_GATED_COMMAND_LIST` in `blinky_server/api/deps.py`) and should NOT route through the flash orchestrator — flashing is destructive in a specific way (writes the application slot of flash memory) that the orchestrator is calibrated for.

**Audit-trail use:** `flash_attempts.jsonl` is also a forensic record. If a device's behavior since deploy is suspicious, `grep <device_id> ~/.local/share/blinky-server/flash_attempts.jsonl` gives the canonical history of every flash that touched it, with timestamps, transport, source (operator vs auto-recovery), and final state.

## CRITICAL: 60-second rule between device resets

The firmware's `SafeBootWatchdog::markStable()` is **deferred to 60s of uptime** (`blinky-things.ino:613-614`) so that mid-init crashes still count toward the BLE-DFU recovery threshold (F3 in SCULPTURE_BLE_RECOVERY_PLAN.md). The corollary: **any sequence of resets faster than 60s apart bumps `RebootFrequencyCounter` and, at 5 cumulative trips, fires the quarantine hook (`configStorage.quarantineDeviceConfig()` in `.ino:189`)**. That hook flips `data_.device.isValid = false`, and the device boots into safeMode with `{"status":"unconfigured"}` the next time around — even though nothing actually crashed.

This burns hours when you don't know about it: you flash a BL, drop a UF2, send `reboot` over CDC, do another `bootloader` cmd, etc. — each is a real reset, the counter accumulates silently, and the device suddenly forgets its config. Re-uploading the config via `device upload` works, but only if you THEN let uptime cross 60s before the next reset.

Rules:
- **Between any two resets** (CDC `reboot`, CDC `bootloader`, SWD reset, UF2 drop), insert **at least one full 60-second uptime window** so `markStable()` fires and clears the counter.
- **Don't chain `device upload` + `reboot` + `device upload` + `reboot`** to "verify persistence" — that's the exact pattern that trips the trap. Upload once, wait >60s, optionally do one verification reboot, then wait >60s again.
- **If a previously-configured device boots into safeMode unexpectedly**, the watchdog quarantine is the most likely cause. Recovery, in order — do NOT shortcut to ad-hoc UF2 drops or direct `curl` against the device API:
  1. `./scripts/deploy.sh --devices=<id>` (or `--devices=<mac>` if not enrolled) → boots latest firmware to APP.
  2. Wait ≥75s of uptime so `SafeBootWatchdog::markStable()` fires and clears the RebootFrequencyCounter.
  3. Push the device config via the fleet API's `device upload` command — gated through deploy.sh's `X-Deploy-Tool` header (per the upload-safety section at the top of this file). If you have access only to local CDC, `device upload <JSON>` over `/dev/ttyACM0` is acceptable for the bench device but NEVER for an enrolled fleet device.
  4. Wait another ≥75s for the new config's first stable boot before any further reset.
- For BL iteration cycles (SWD-flash → bl_characterize → SWD-flash again), this is also the reason `bl_characterize.sh` works at 30s WAIT_TIMEOUT but back-to-back wait_test.sh runs are flaky — bl_characterize sleeps 2s between iters but each iter is itself >30s (timeout + recovery), keeping cycle time above 60s.

The 60s threshold is intentional and load-bearing for sculpture-device recovery. Don't tune it down; tune your test scripts up.

## CRITICAL: Task is Drum-Hit Detection, Not Beat Detection

**The firmware detects DRUM HITS: kicks and snares** (owner, 2026-10-22). Hi-hats, cymbals and non-percussive changes (bass notes, synth stabs, swells, vocals) are not targets; a flash on one is a false positive. **Metrical position does not decide what counts:** a kick on an off-beat or a syncopated 8th is a target exactly like one on the downbeat. Beat-detection framing is still wrong: scoring against beat positions, or training on beat consensus, teaches the detector to suppress off-beat hits we want.

How strongly a hit shows is a separate, later layer: its weight in the learned rhythm *pattern* (bar-level, per drum class, syncopation-aware, not a quarter-note grid), applied as a strength multiplier. Preferring triggers on the pattern (the soft rhythm-pattern bias on the picker's δ, `onsetPatternBias`) is wanted too: it is how musical repetition shows. What to fix is a pattern tracker that is wrong or too strict, not the preference.

Concrete consequences:
- **Score detectors on kicks and snares**, not on all onsets: kick/snare recall at ±30/±50 ms and the share of detections that land on a kick or snare, against cleaned `kick_weighted` labels. All-onset F1 at ±100 ms scored 0.68 while the hat looked "almost entirely random" (#280); it is a secondary number at most.
- **Training labels must be onset-flavored drum labels** (`kick_weighted_drums`, `onsets_consensus`). Never use `consensus_v*` (beat tracker output) or anything from `allin1`/`beat_this`/`beatnet`/`demucs_beats` as a training target. Those directories are archived under `_archive_beats_2026_04_29/`. `prepare_dataset.py` refuses to load paths with those markers.
- **Eval ground truth is onset labels**, never `.beats.json`. The blinky-server validation harness reads `.onsets_consensus.json` (required since 2026-04-29). Beat GT files were archived out of `corpus/edm/`.
- **Beat-tracking systems (allin1, beat_this, beatnet, demucs_beats, the BPM half of madmom)** still exist as reference scripts but their *output is beats* and must not flow into the training-label pipeline.
- **BPM in firmware (PLP / ACF tempo tracking)** is fine: it phase-locks the visualizer animation and supplies period/phase to the rhythm-pattern layer. `beatGridPatternMin=0.0` (b149+ default) keeps the beat-grid AND-gate off.

## CRITICAL: Audio Changes Fix Root Causes, Backed by Literature

**No guess-and-check tuning and no stacked patches in the audio pipeline** (owner, 2026-10-22). Every change to detection, picking or gating must:
1. **name the root cause** it removes, shown with a measurement on edm/ (e.g. "61% of missed kicks are blocked by an earlier non-drum detection"), not a symptom;
2. **follow a published, proven method** for that problem, cited (paper + what it reports), and say where we deviate and why; see blinky-firmware's `docs/ONSET_DETECTION_LITERATURE_2026_05_02.md` and `reports/`;
3. **replace mechanisms rather than add to them:** when a new structure makes a gate, threshold or special case redundant, delete it in the same change. A new knob that compensates for another knob is a patch, and is refused;
4. **be measured for both detectors** through the `OnsetDetector` / `AudioTracker::pickOnset` abstraction, with the drum metrics above, before and after.

Parameter sweeps are fine *inside* a literature-backed design (to set its constants); they are not a design method.

## CRITICAL: Validation Corpus

**The only validation corpus is `corpus/edm/` (18 tracks).** It contains representative EDM with clear percussion (techno×5, trance×3, dnb×2, breakbeat×2, dubstep, garage, reggaeton, trap, afrobeat, amapiano) — the content the system is designed to perform on. Lock in performance here before measuring anything else.

**Do NOT introduce a "held-out" / "hard" / "adversarial" corpus and use it as a headline metric.** This has happened multiple times — most recently `edm_holdout/` (GiantSteps LOFI: ambient, phrase-shifting, intentionally challenging). Reporting F1 on adversarial content as the primary number normalises low scores ("F1 0.47 is fine, that's hard content") and burns weeks chasing model fixes for problems that look smaller on representative content. The adversarial-corpus pattern was deleted 2026-04-27 as part of a structural fix, not a policy.

If you need to test against harder material, do it *after* edm/ is solid and report it as a tier-2 number with separate framing, not next to the headline F1. New corpora must clear that bar before being added — and never as a default in scripts.

## CRITICAL: No Silent Fallbacks

**Errors must fail LOUDLY. Never silently substitute defaults, zero-fills, clamps, or empty values for invalid state.** A silent fallback is a production bug waiting to happen — it lets configuration drift, version mismatches, hardware faults, and model corruption masquerade as "working." When in doubt, assert, panic, or log at ERROR — never quietly continue with degraded data.

**The reference incident (2026-04-27, v33):** `MelBandDef MEL_BANDS[NUM_MEL_BANDS] = { /* 30 entries */ }` was left at the v32 size when `NUM_MEL_BANDS` bumped 30 → 50. C++ aggregate-init silently zero-filled the missing 20 entries to `{0,0,0}`, all reading FFT bin 0 (DC). The neural network received garbage in 40% of its input bands and the activation distribution collapsed. There was no compile error, no runtime error, no warning. Two weeks of training experiments and threshold sweeps were spent chasing a model-side hypothesis for a firmware-side data corruption.

**Concrete patterns to refuse:**

1. **Array literals smaller than the declared size.** Always either (a) static_assert that the initializer count equals the size, or (b) generate the full table programmatically. *Never rely on aggregate-init zero-fill for tail entries.*
2. **Ternary fallbacks that mask invalid state.** `(weightSum > 0) ? sum / weightSum : 0.0f` is wrong when `weightSum == 0` represents a configuration bug, not a runtime case — assert instead. The principled exception is denormal/silence handling where 0 is the *correct* answer (e.g., NaN guards on FFT magnitudes during true silence) — those must be commented as such.
3. **`validate*` / `clamp*` functions that silently coerce out-of-range values.** A corrupt config value should boot-loop with a logged error, not silently clamp to a default. If clamping is intentional (e.g., user-typed input), log every coercion at WARN with the original value.
4. **Functions that return `false` / `0` / `nullptr` / empty without a serial log.** Callers may not check; the symptom is a feature that "just doesn't work." If returning a sentinel is unavoidable, log on the way out.
5. **`switch` defaults / catchall `else` branches that absorb unexpected enum values.** Either handle every case explicitly or `panic("unhandled <enum>")` in the default. The whole point of the enum is exhaustiveness.
6. **`if (!initialized) { init_with_defaults(); }` patterns.** Lazy init can mask a forgotten explicit init. Fail at the call site if state is uninitialized.
7. **TFLite / TF status checks like `if (status != kTfLiteOk) return;` without a serial log.** The model silently stops inferring; the visualizer keeps running on stale activations.
8. **`#ifdef` / `#elif` chains with an unguarded `#else` that compiles to a placeholder.** Use `#error` in the unhandled case so the wrong build never ships.
9. **NaN/Inf substitution to 0** is acceptable only for known denormal cases (must be commented). For everything else, increment a counter *and* log on first occurrence.

When you discover a silent fallback, the fix is to (a) assert / panic at the failing site, (b) add a `[FALLBACK]` serial log with file:line and the offending value, or (c) add a compile-time check that prevents the bad state. Do not just "improve" the comment.

## CRITICAL: blinky-server work survives any restart (#325)

**A restart can arrive at any moment (a deploy, `systemctl restart`, a reboot, a crash), and no in-flight work may be lost to it.** Every long-running server job is a durable workflow on the work store, `blinky-server/blinky_server/work/durable.py` (DBOS, embedded, SQLite): `@durable.workflow` for the job, `@durable.step` for each non-interruptible unit (one track run, one device's flash, one Spark submission). After a restart DBOS replays the workflow and completed steps return their recorded result, so jobs have no resume code of their own. Never run long work as a bare `asyncio.create_task` or inside a request handler.

- **Follow the four rules in `durable.py`'s docstring:** the workflow body is deterministic (device I/O, files and the clock go in steps); a step runs at least once, so it is self-contained and safe to repeat (check-then-act for a flash: `durable.rerun`); per-run setup (locks, device state, streaming) lives in the workflow body, inside `durable.hold`, so it is set up again after a restart; step results are small (bulk data goes to a file).
- **Device or Spark I/O outside a step goes in `durable.hold`**, or a drain won't wait for it and the fleet will stop under it.
- **The drain:** on SIGTERM the server refuses new work (503 + Retry-After), lets every step and hold in flight finish (holding systemd's stop open), stops each workflow at its next step boundary, and DBOS resumes them on the next start. `KillMode=mixed` (the unit, installed by the deployer) keeps the SIGTERM off the ffplay, UF2 copy or download a step is waiting for.
- **Every workflow needs a restart test** (kill it mid-unit, start it again, compare with an uninterrupted run): `RESTART_TESTS` in `tests/test_durable_work.py` fails CI for one without.
- **`SCHEMA_VERSION`** in `durable.py`: bump it when a workflow's sequence of steps changes incompatibly; unfinished workflows of the old version are then cancelled, loudly, at the next start.

## CRITICAL: Long-Running Scripts

**NEVER run ML training or other long-running scripts as Claude session tasks** — they die when the session ends.

Always use tmux:
```bash
# Paths come from the storage roots (docs/ML_STORAGE_LAYOUT.md): set
# BLINKY_DATA / BLINKY_WORK to wherever your local copy lives.
OUT="${BLINKY_WORK:?set BLINKY_WORK (docs/ML_STORAGE_LAYOUT.md)}/outputs"
tmux new-session -d -s training "cd ml-training && source venv/bin/activate && PYTHONUNBUFFERED=1 python train.py --config configs/<name>.yaml --output-dir $OUT/<experiment> 2>&1 | tee $OUT/<experiment>/training.log"
```

`train.py` enforces this — it refuses to start outside tmux/screen unless `--allow-foreground` is passed.

**GPU work runs on the DGX Spark as jobs through its job API** (my-spark): stem separation through blinky-server's Spark client (`blinky_server/spark/`, `/api/spark/*`; `ml-training/scripts/spark_jobs.py` is its CLI, #288). A whole-corpus separation is `spark_jobs.py corpus start`, which runs batches of at most 50 that each drain before the next; the first batch waits for a stems check and `corpus continue` (#314). It reads the store's corpus manifest (my-spark #1556), and `separate` itself takes at most 50 files. Training runs as blinky's own code through the platform's `gpu_task` job type (my-spark plan 0239). `train.py` meets its supervision contract (`ml-training/scripts/supervision.py`, #304): `STEP n/total` lines, the checkpoint in `$SPARK_CHECKPOINT_DIR` with a run fingerprint checked before resuming, exit 42 after SIGTERM, the dataset from `$SPARK_INPUT_DATA` and results into `$SPARK_OUTPUT_MODEL`. A real eviction today arrives as SIGKILL (my-spark #1548), so the per-epoch checkpoint is what bounds the loss. Submitting it (#305): `ml-training/scripts/spark_jobs.py train CONFIG [-- TRAIN_ARGS]`. blinky-server bundles `ml-training/` at HEAD (commit first) and runs `spark_entry.py` on the Spark, which preps from the corpus in the store (`datasets/blinky-corpus/`) into the job's checkpoint dir, then runs `train.py`. The model comes back under `outputs/<job>/model/`, reaped after 7 days. It needs librosa, scipy, pyyaml and tqdm in the platform's runtime image (my-spark #1550). Large assets (stems) stay in the Spark's object store; the test box keeps only the ledger and test files. Everything goes through the job API: never start GPU processes over ssh (blinky's `blinky` account there is denied the GPU by design; ssh is for troubleshooting only). The build host runs one-shot CPU scripts only, with nothing left running, with one exception the owner chose: the dev loop's build service (docs/DEV_LOOP.md), which builds owner commits of blinky-firmware for the test box and runs their heavy test job, sandboxed, reachable only privately.

## Device Workflow Discipline

- Don't ad-hoc flash or reconfigure devices; use scripted workflows.
- Validation resets devices to defaults before each run — device settings persist across flashes and can corrupt tests otherwise.
- `run_test` / `run_validation_suite` / `check_test_result` MCP tools submit jobs to blinky-server; no direct port management needed.

## CRITICAL: No network topology in the repos

blinky_time, blinky-firmware and blinky-corpus are public. Nothing in them names a host, a private or tailnet address, an mDNS name or a real machine's mount: name machines by role (the fleet server, the test box, the build host, the NAS, the Spark), use `192.0.2.x` and `example.invalid` in examples and tests, and say "ssh to the build host (an alias in your ssh config)" rather than an alias. Code reads endpoints from private config and never defaults to a real host (localhost defaults are fine where the tool really is local); a missing key fails, naming the file and the key.

Private config lives in `~/.config/blinky/` (dir 700, files 600; `KEY=value`, parsed, never sourced; the environment overrides the file). Keys only; values are in the owner's private notes:

| File | Keys |
|---|---|
| `hosts.env` (template `scripts/hosts.env.example`) | `BLINKY_FLEET_URL` (fleet server; `deploy.sh`), `BLINKY_SERIAL_SSH` (fleet server ssh target; `.mcp.json` expands it from the environment, so export it) |
| `observability.env` (template `scripts/testbox/observability.env.example`) | `LOKI_PUSH_URL`, `PROM_RW_URL`, `TEMPO_OTLP_ENDPOINT` (test box Alloy) |
| `spark.env` | `SPARK_JOB_API`, `SPARK_API_KEY`, `SPARK_WEBHOOK_SECRET` |
| `build.env` | `BLINKY_BUILD_URL`, `BLINKY_BUILD_TOKEN` (build service, `docs/DEV_LOOP.md`) |
| `fleetwatch.env` | `FLEETWATCH_NODE`, `FLEETWATCH_URLS`, `FLEETWATCH_REPO` (the box watching the alerting host, `docs/TEST_BOX.md` "Alerts") |

blinky-console's dev proxy target is `BLINKY_DEV_PROXY_TARGET` in its gitignored `.env.local` (template `blinky-console/.env.example`; unset, localhost). `scripts/check_topology.py` runs in CI (Documentation Check) in all three repos; a justified exception goes in `.topology-allowlist` with its reason.

## Documentation Guidelines

**Only create docs with future value:** architecture specs, implementation plans, outstanding-action todo lists, testing/calibration guides.

**Do NOT create:**
- Code review documents (delete after fixes land)
- Analysis reports of completed work (vanity docs)
- Historical "what we did" summaries (git log is the record)
- Post-mortems (capture lessons in architecture docs or commit messages)

Reviews and analysis must focus on **outstanding actions**, not documenting past work.

## Documentation Index

| Document | Purpose |
|----------|---------|
| `docs/ML_STORAGE_LAYOUT.md` | Where the ML data is (the NAS archive, the Spark's object store) and the `${BLINKY_DATA}`/`${BLINKY_WORK}` storage roots |
| `docs/ROADMAP.md` | **Priorities across all three repos** (P0 tooling, P1 audio, P2 smoothness, P3 ESP32-S3), quality bars, parked work and open owner decisions. GitHub issues, labelled `P0-tooling` / `P1-audio` / `P2-smoothness` / `P3-esp32` / `parked`, are the system of record. |
| `docs/ML_IMPROVEMENT_PLAN.md` | ML status: NN shelved on the nRF52840 and why, the gate to turn it back on, ESP32-S3 feasibility (P3), paused items |
| `docs/TEST_BOX.md` | The test box: hosts and roles, hardware as built (Pi 5, a XIAO Sense Plus in a Debug Mate and a XIAO ESP32-S3, each on an 8x8 grid), hands-off recovery chain, setup, blue/green deployer, the blocking hardware checks (phases, rules, the response stimulus, rig errors), staging runner, PR hardware queue |
| `docs/TEST_BOX_CAMERA_HARNESS_PLAN.md` | The box camera (OV5647) watching the grids, a secondary review, never a gate (one exception: the hardware checks' lights check, a blocking yes/no). Built (`scripts/testbox/camera/`): capture, region discovery, calibration with the firmware's `testpattern` (walk, timing reference, PWM), and `camera_review.py` (detection-to-light lag as distributions with a timing budget, per device). Not built: the follow test, sound-to-light, reviews attached to staging reports |
| `docs/DEVELOPMENT.md` | Tooling development: git hooks, console + server dev |
| `docs/TESTING_METHODOLOGY.md` | Tiered testing (host harness to full validation on the box chip), drum metrics, removed metrics |
| `docs/SAFETY.md` | Flashing safety mechanisms |
| `docs/BLE_REFERENCE.md` | BLE today: NUS connections, fleet broadcast, BLE DFU protocol, known limitations |
| `docs/PHONE_RECORD_MODE_PLAN.md` | Parked (#243 re-scope supersedes it): phone field recorder over Web Bluetooth, wire format, integrity rules |
| `blinky-test-player/PARAMETER_TUNING_HISTORY.md` | Historical calibration results |
| `docs/archive/` | Finished plans and audits kept for their rationale (flash lockdown, BLE build, server consolidation, console refactor, hybrid features, the 2026-04 audio audit); not current guidance |
| [blinky-firmware `docs/`](https://github.com/Jdubz/blinky-firmware/tree/master/docs) | Firmware architecture (`AUDIO_ARCHITECTURE.md`, `HARDWARE.md`, ...), `RELEASE_PROCESS.md`, `WEB_FLASHER.md` (browser updates, signed OTA), `WEB_UPDATE_RESEARCH_2026_10.md`, `SWD_RECOVERY.md`, `BOOTLOADER_WORKFLOW.md`, `ONSET_DETECTION_LITERATURE_2026_05_02.md` (quote it before claiming "the literature says X"), `GLOSSARY.md`, `DEVELOPMENT.md`, build and bootloader docs |
