# Roadmap

Where the project is going, in priority order, across all three repos:
- blinky_time: tooling
- [blinky-firmware](https://github.com/Jdubz/blinky-firmware): firmware
- [blinky-corpus](https://github.com/Jdubz/blinky-corpus): validation corpus and scorers

**GitHub issues are the system of record.** This page sets the order and links to the issues; it doesn't copy their status. Every open issue carries one of these labels:

| Label | Priority | Open issues |
|---|---|---|
| `P0-tooling` | Test-box hardware testing, Spark and build-host workflow (done 2026-12-01) | [blinky_time](https://github.com/Jdubz/blinky_time/issues?q=is%3Aopen+label%3AP0-tooling) · [blinky-firmware](https://github.com/Jdubz/blinky-firmware/issues?q=is%3Aopen+label%3AP0-tooling) |
| `P1-audio` | Consistent drum-hit reactivity | [blinky-firmware](https://github.com/Jdubz/blinky-firmware/issues?q=is%3Aopen+label%3AP1-audio) · [blinky-corpus](https://github.com/Jdubz/blinky-corpus/issues?q=is%3Aopen+label%3AP1-audio) |
| `P2-smoothness` | LED smoothness, no dropped frames | [blinky-firmware](https://github.com/Jdubz/blinky-firmware/issues?q=is%3Aopen+label%3AP2-smoothness) |
| `P3-esp32` | ESP32-S3: dual cores, NN feasibility | [blinky-firmware](https://github.com/Jdubz/blinky-firmware/issues?q=is%3Aopen+label%3AP3-esp32) · [blinky_time](https://github.com/Jdubz/blinky_time/issues?q=is%3Aopen+label%3AP3-esp32) |
| `parked` | Not scheduled (record mode: after P1–P3) | [blinky_time](https://github.com/Jdubz/blinky_time/issues?q=is%3Aopen+label%3Aparked) · [blinky-firmware](https://github.com/Jdubz/blinky-firmware/issues?q=is%3Aopen+label%3Aparked) |

A new issue gets a label when it's filed. When priorities change, change this page and the labels together.

## Order (owner, 2026-11-23)

> Box tooling will support all other endeavors. We need to solidify the hardware testing in the test box and leverage the Spark and build-host services to their full extent. Once we have an elegant workflow in place then we can focus on real improvements.

1. **P0, tooling.** Solid, hands-off hardware testing on the test box, and full use of the DGX Spark and the build host.
2. **P1, audio.** Consistent reactivity to drum hits.
3. **P2, smoothness.** No dropped frames, ever.
4. **P3, next generation.** The ESP32-S3 again: dual cores, and whether NN analysis is feasible there.

**Prioritised now, alongside P0 (owner, 2026-11-25): the hosted label reviewer.** Fixing the corpus labels ([blinky-corpus#4](https://github.com/Jdubz/blinky-corpus/issues/4)) is slow, laborious work and needs more hands, so the reviewer becomes a public page that the owner and recruited helpers use from anywhere. See "Product: two UIs and the hosted tools" below.

## Quality bars (they hold at every priority)

- **LED smoothness:** exactly 60 fps, consistent (owner, 2026-11-30): one frame per 1/60 s slot, never late and never early or "playing too fast". Dropped frames are never acceptable, and more fps is not a win. "Performance" means accuracy; speed only has to fit the frame budget.
- **The task is drum hits** (kicks and snares), not beats. Telling kicks from snares doesn't matter; consistent reactivity that follows the music as a person hears it does.
- **On the nRF52840, SuperFlux is the detector.** The onset NN is shelved there, because a tie goes to flux.
- **Audio changes** fix a measured root cause with a published method (CLAUDE.md). Research first; don't build, measure and toss.
- **The test box** is a test box, not strict CI. It routes data and captures tests; heavy compute goes to CI or the Spark.

## P0: an elegant test-box workflow

Umbrella: [#386](https://github.com/Jdubz/blinky_time/issues/386). The loop:

> change → CI → staging build → box hardware test (device + camera) → report → promotion

Heavy work runs on the Spark or the build host, never on the box.

**Next: the dev loop** (owner, 2026-11-25; design in [`DEV_LOOP.md`](DEV_LOOP.md)). Build a commit on the build host's build service, flash it to the box's test chip, run only the checks a change needs, then send it through CI. The box gets `dev` and `queue` modes (no expiry; work waiting behind dev mode is visible). Drafts run no heavy CI. Smoke tests block on health, never on scores. Top-scoring builds are proposed for stable. Nothing from a fork reaches the owner's machines.

**Done when** (owner, 2026-11-24): a full dev loop is iterable with adequate observability. Measured 2026-11-24: a firmware PR to promoted master takes about an hour (CI and review ~15-35 min, the box's hardware test ~30 min, promotion ~6-8 min).

**Where it stands (2026-11-24).** The box has its permanent test chip, a XIAO nRF52840 Sense Plus driving an 8x8 grid, and since 2026-11-24 a second chip, a XIAO ESP32-S3 (unconfigured, old firmware; `TEST_BOX.md`). Every chip on the box is a test chip (#382). The staging suite passes end to end, with the flash race fixed (#385, blinky-firmware#47), the health settle (#384) and review verdicts in the report (#383). Built since:
- **Observability:** Alloy ships the box's logs, metrics and traces to the LGTM stack (#390), blinky-server exports Prometheus metrics and OTLP traces (#391; its metrics reached Prometheus only from 2026-11-24, when #407 fixed the deployer's install of the Alloy config), staging reports go to the Spark artifact store (#392), and the box has a Grafana dashboard (observability#162).
- **Camera harness** ([#387](https://github.com/Jdubz/blinky_time/issues/387)): capture, region discovery, calibration with the firmware's `testpattern` (blinky-firmware#53: pixel walk, flash timing reference, PWM) and per-device detection-to-light reviews (#393, #396, #399). It is a secondary review, never a gate (`TEST_BOX_CAMERA_HARNESS_PLAN.md`).
- **Timing you can trust:** the clock sync times the reply line (#395, RTT 3-4 ms), runs record the audio start, clock and the chip's loop timing (#394, #399).
- **CI only runs what a change touches** (#397, blinky-firmware#55).
- **Serial:** a quiet device is no longer dropped as dead (#401).
- **Registry-driven chip config** (2026-11-27): on every connect the box's server checks a chip against its device config entry (`blinky_server/testing/box_config.py`; the entries are private, in the box's `~/.config/blinky/devices/`) and uploads it only if it differs, then reboots once to apply it when the chip is idle and past markStable. A chip with no entry is left alone. `TEST_BOX.md`, "Chip config from the box's entries".
- **Alerting** (2026-11-26): when the box, its runners or its chip break, the LGTM stack raises an alert from what the box ships, evaluated off the box, and the platform's triage agent files it as an issue in the observability repo (`TEST_BOX.md`, "Alerts"). Strict-rule warnings and scores stay reports.
  - **Since 2026-11-30:** the stack also alerts when a server drops off the tailnet or its node key nears expiry (observability `TailnetServerOffline`, `TailnetKeyExpiringSoon`). The servers are `tag:server`, whose keys never expire. Separately, the box watches the alerting host itself from outside (`scripts/testbox/fleetwatch.py`, `TEST_BOX.md` "Alerts").
  - That followed the Spark's 2-hour outage on 2026-11-30, when its key expired and nobody heard.
- **The box can SSH to the build host** (owner-authorized key, 2026-11-24) and fixed the org's CI runners there (homelab-stacks#10).
- **blinky_time and blinky-firmware are decoupled** (owner, 2026-11-24: "they need to be completely decoupled"): no submodule, no source dependency, and neither repo reads the other's tree (#411, #413, #414 and the submodule's removal). They share three things: blinky-firmware's published artifacts (releases `bN` and staging builds with their manifest), which blinky-server and the console mirror download through blinky-server's own host tools (`blinky-server/hosttools/`); the mel contract files (`ml-training/spec/mel_frontend_v1.json` and `mel_golden_v1.npz`), carried identically by both and checked on each side in CI; and service APIs (the box's `Hardware test (staging)` status and promotion PRs, firmware's `release_promote.py` dispatching the console deploy, its `uf2_upload.py` calling blinky-server's HTTP API). A model reaches the firmware by a blinky-firmware PR that copies ml-training's exported header in.

**Done (2026-12-01).** The loop runs hands-off with adequate observability, P0's bar. Closed out today:
- **Recovery chain, hands-off on both tiers.** USB auto-recovery verified on the enrolled test chip (#219): the server parks a chip in its UF2 bootloader, flashes the armed stable after the grace and reconnects it configured; since #545 the recovery completes in seconds after the write instead of timing out its own verify. SWD escalation built (#547, #549; owner, 2026-12-01: "build it") and verified on the box: the test chip, mass-erased on purpose so nothing enumerated, was restored over SWD by the server with nobody touching it (the restore 3 min 44 s, back configured on b247 29.5 min after the erase, most of it the 30-minute cascade guard after the last UF2 write). The SoftDevice and bootloader come from blinky-firmware's bootloader kit release (fw#197).
- **The box's chip now runs the fleet bootloader** (0.8.0-10; it was still on Seeed's factory one), and the firmware's bootloader entry works (fw#196: it wrote the wrong RAM magic and set GPREGRET behind the SoftDevice, so every flash reached UF2 only through a hub power-cycle). A firmware PR's upload phase went from 386 s to 114 s.
- **Concurrent flashes:** a second fleet deploy while one runs is refused ("A fleet deploy is already running"; checked live, the running one wrote once); a deploy flashes its chips one after another (`flash_fleet`), as every hardware-check run does with the two box chips; auto-recovery and operator flashes of one chip meet in the single flash entry point's in-flight set.
- **Already done before today, though the umbrella still listed them:** the ESP32-S3 on the box (fw#50: flash path, recovery armed, camera walk), registry-driven chip config, the box kept light, the release gate's checks run on the box through the server.

**Moved out of P0:**
- Per-server device ownership: closed by the owner (#403); only BLE testing needs it, and none is planned.
- Camera: the follow test against drum labels moves to P1 (it needs the reviewed labels); sound-to-light and a camera review on each staging report wait with the camera's other secondary reviews ("Later").
- The bootloader gate runner (blinky-firmware `docs/BOOTLOADER_WORKFLOW.md`): built when the next bootloader change needs it.
- Heavy work on the Spark: the ADTOF training labels run there (#539); training as a `gpu_task` (#305) sits with P3; validation scoring and the tracker harness on recorded captures, and one view of what ran where, wait ("Later").

## P1: consistent drum-hit reactivity

Umbrella: [blinky-firmware#8](https://github.com/Jdubz/blinky-firmware/issues/8). The primary metric is repS, the label-free repetition-consistency score; drum metrics come second.

- **The rest of #8:**
  - tune and improve the rhythm-pattern bias (`onsetPatternBias`; it stays);
  - the context-dependent threshold and the threshold cliff;
  - the device vs host gap;
  - the flux δ re-tune on the overlapped STFT, and the remaining ~9.6% of frame-phase-sensitive hits (both carried over from #20, closed 2026-11-23).
- **Explore per-track adaptation, with the NN as a teacher (owner, 2026-11-30).** Research: blinky-firmware `docs/ADAPTIVE_DETECTION_RESEARCH_2026_11.md`, judged against the corpus's ADTOF correction evidence (blinky-corpus `docs/DRUM_LABEL_FINDINGS.md`).
  - **The idea:** nudge the proven flux detector toward each track's kick and snare. SuperFlux and the picker stay as they are.
  - **The nudges:** per-track band weights for the flux sum, updated slowly and anchored to uniform; a pattern prior per drum class, using the `onsetPatternBias` slot; a bounded pattern-aware δ.
  - **The teacher:** the NN classifies flux's picks as kick, snare or other, sparsely and off the LED path, and its answers set those weights and patterns. The corrected corpus labels can supply each track's starting anchors.
  - **First question:** does SuperFlux make ADTOF's mistakes at all (hats without the snare crack, ghosts, pattern breaks)? Measure it in the host harness before building anything.
- **[blinky-firmware#26](https://github.com/Jdubz/blinky-firmware/issues/26):** tempo multiple and phase on syncopated content. It feeds the pattern tracker the bias depends on.
- **[blinky-firmware#9](https://github.com/Jdubz/blinky-firmware/issues/9):** simulator visual-impact metrics, the "ships when" check for #8.
- **False onsets when the ESP32-S3's listener lags:** the tracker fires onsets in a quiet room when the listener takes 2+ frames per step. It matters if the onset NN makes the listener heavier (blinky-firmware `docs/ESP32_REFACTOR_PLAN.md`, "Dual-core split: render isolation").
- **The camera's follow test against the drum labels** (moved from P0, 2026-12-01): visual drum accuracy on the box's grid against the reviewed edm/ labels; it waits for those reviews.
- **[blinky-corpus#4](https://github.com/Jdubz/blinky-corpus/issues/4):** hand-curated ground truth for the 18 edm/ tracks (owner time). It anchors absolute recall; repS doesn't need it.
  - **Progress (2026-11-30):** 4 of 18 complete: edm-trap-electro, reggaeton-fuego-lento, dnb-energetic-breakbeat and techno-machine-drum.
  - **What the reviews show:** blinky-corpus `docs/DRUM_LABEL_FINDINGS.md`. ADTOF's snares carry four failure modes:
    - hats labelled snare;
    - ghost double peaks;
    - filter-sweep false snares;
    - kicks also labelled snare.

    The label-free pattern-break rule catches the first three. On the 8 complete reviews (2026-12-01) no variant beats the hard rule on every track, so none replaces the reviews; one, V2 (a per-slot threshold from ADTOF's activations), is never below stock ADTOF on any track and is the only rule applied automatically at corpus scale (`scripts/adtof_post.py`, `blinky_scoring` refinement).
  - **Training labels (2026-12-02, generator v3):** all 6,093 training clips relabelled on the Spark, each with its drum stem, by the method that scores highest on the owner's complete reviews cut into 30 s clips (blinky-corpus `blinky_scoring/adtof_adapt.py`, #49; blinky_time #555): snares by V2 where a clip's pattern passes the gate and by a per-track teacher fitted on the reviews elsewhere, kicks ADTOF's. Snare F, mean over the 11 complete tracks: stock 0.724, V2 0.748, this 0.789. The model is refitted and re-scored as reviews are completed. Which job holds each prefix: blinky-corpus `docs/DRUM_LABEL_FINDINGS.md`. Next: train on them (stock ADTOF against v3, flagged hits optionally masked) and compare through the host tracker harness.
  - Rerun the comparisons as reviews land (`scripts/drum_review_diff.py`, `scripts/adtof_post.py`).

## P2: LED smoothness

- ~~**Exactly 60 fps on both chips**~~ (owner, 2026-11-30: "the leds need to be consistent - our goal is exactly 60 fps"). **Done, stable since b257 (2026-12-02).** Research: blinky-firmware `docs/LED_FRAME_PACING_RESEARCH_2026_11.md`.
  - **Before:** both chips free-ran. The nRF52840's frames swung 4–18 ms with the inline audio work; the S3 rendered ~984 fps against a ~433 fps wire, so most frames were thrown away.
  - **Built:** a 60 Hz hardware frame clock on a crystal on each chip (the S3's GPTimer, blinky-firmware#187; the nRF52840's RTC2, #200), every frame rendered for the time it will appear (dt = 1/60 exactly), late frames counted (`framesLate`), never caught up.
    - **nRF52840:** the audio listener became a task below the renderer, and the frame is started on the wire by the clock itself, through PPI to the PWM, with no software in the path (#202).
    - **Measured on the box at 64 LEDs:** 60.0 fps, `framesLate` 0, worst present error 28 µs (one crystal tick; 912 µs before PPI), render lead ~9.4 ms.
  - **The gate:** the `frames_late` strict rule blocks since 2026-12-02 (#554, owner): a run whose `framesLate` grows fails the hardware checks, and a chip that doesn't report it fails as not measured.
  - **Still to watch:** render time grows with LED count, so `pastSlotWakes` on big fixtures; the heap (~71 B/LED, about 420 LEDs per chip) before the 1024-LED matrices.

- ~~blinky-firmware#49, a settings save stalls the loop ~85–115 ms~~: fixed 2026-11-26 by the settings journal ([blinky-firmware#83](https://github.com/Jdubz/blinky-firmware/pull/83): saves only write flash, erases happen at boot). On the box, windows with a save went from 115–119 ms to 15–19 ms, the same as windows without one.
- ~~blinky-firmware#23, JSON streaming stalls the loop~~: fixed 2026-11-26 ([blinky-firmware#85](https://github.com/Jdubz/blinky-firmware/pull/85): printf-exact integer float formatting, and serial output through a RAM buffer drained by a lower-priority task; whole stream lines skipped and counted in `streamDropped` if the host stops reading). On the box, `maxFrameMs` with any stream mode on is 15–18 ms, the same as streaming off (`nn` was 27–28 ms).
- ~~[blinky-firmware#14](https://github.com/Jdubz/blinky-firmware/issues/14), the LED DMA wait caps fps on large strips~~: fixed 2026-11-26 ([blinky-firmware#89](https://github.com/Jdubz/blinky-firmware/pull/89): `show()` stages the frame and a SEQEND-driven transmit task starts it, newest frame wins). On the box at 384 LEDs, loop time in `show()` dropped from 1.7 ms mean / 9.8 ms max to 0.5 / ≤1 ms, and `minFrameMs` from 12 (the wire time) to 4. At 64 LEDs, fps went from 165 to 182. Still open before the 1024-LED matrices: heap (~71 B/LED, so ~420 LEDs per chip) and render cost (~30 µs/LED). See blinky-firmware `docs/HARDWARE.md`, "LED output".
- ~~blinky-firmware#59, the ~30 ms detection-to-light tail~~: fixed 2026-11-25 by ACF phase 1 ([blinky-firmware#61](https://github.com/Jdubz/blinky-firmware/pull/61), exact incremental lag tables, each decision spread over its cycle). On the box: `maxFrameMs` 31–34 → 15 ms (streaming off), `acfUs` 17–19.5 → 6.4–7.2 ms, and a camera p90 of 29–31 → 19–21 ms; tracker harness unchanged. ACF phase 2 (narrower range or comb filterbank for pass 2, 32-bit table updates) is optional CPU headroom, not a smoothness blocker.
- The frame-time gate: **blocking since 2026-11-26** (owner, after readiness issues #444, #445, #448): longest frame ≤ 50 ms (was 100 ms), fps ≥ 60 and no overrun growth, over every run's `json info` reads with no exclusions, in the box's hardware checks ([`DEV_LOOP.md`](DEV_LOOP.md) "Strict rules") and blinky-firmware's `release_gate.py` alike. The box measures 15–27 ms in every window. The camera harness (P0) can confirm frames from outside.

## P3: ESP32-S3

Umbrella: [blinky-firmware#50](https://github.com/Jdubz/blinky-firmware/issues/50). Design: blinky-firmware `docs/NEXTGEN_ESP32S3_PLAN.md`. A XIAO ESP32-S3 Sense (mic board and antenna fitted) is on the test box since 2026-11-24 (`TEST_BOX.md`), configured as `testbox_esp32` since 2026-11-27. The box's flash path and recovery for it are built (esptool over USB Serial/JTAG, through the single flash entry point; a crashing S3 is recovered by a full re-flash: `TEST_BOX.md`, "ESP32-S3 flash and recovery"). Since 2026-11-28 its image is in staging builds and candidates, the build service builds it for PR heads and the dev loop, and its hardware checks count toward `Hardware test (PR)` and `(staging)` like the nRF52840's, its lights walk included (#512). b247 (stable 2026-11-29) is the first stable release with the S3 images and the dual-core split.
- Bring the build back. Done (2026-11-27).
- Split the work across the two cores: the renderer never waits on audio. Done: built (blinky-firmware#156) and on (#158, 2026-11-29; in stable since b247).
- Signed OTA. Done: built (blinky-firmware#149) and proven on the box with a bench-key build over the S3's USB serial link (#507, #508, #509, #511).
- Render isolation. Done at 64 LEDs (blinky-firmware#166, #167): with audio on the renderer runs at about 984 fps against 1000 with audio disabled. Core 0's load was never slowing core 1; the loop's sleep waited on core 0's tick, and Arduino's `random()` on the hardware RNG (blinky-firmware `docs/ESP32_REFACTOR_PLAN.md`, "Dual-core split: render isolation"). Open: Gate 1 asks for the largest planned LED count and is shown only at the box's 64; frames with over 1 ms of work still round up to whole ticks, which the 60 fps frame clock (P2) replaces.
- The 60 fps hardware frame clock (P2). Done (blinky-firmware#187, merged 2026-12-01 with its review fixes): every frame is rendered for the time it will appear, and `framesLate` stays 0 on the box.
- Measured load and the listener's budget. Done (blinky-firmware#188, #190; numbers in `docs/NEXTGEN_ESP32S3_PLAN.md`, "Measured load and the listener's budget"). Core 0 (the listener) is at 27 % (4.4 ms of every 16 ms frame); core 1 (the renderer) is at 5–12 %. Tempo stays on core 0 with the listener (the sliding-window ACF costs ~0.9 ms a frame). An onset NN has about 7 ms a frame. A load governor sheds work instead of overrunning: a 14 ms burn a frame runs with no overruns, where an ungoverned listener tripped the watchdog at 12 ms. A dead mic no longer reboot-loops the S3 (#191).
- Answer whether a frame-level onset NN fits the audio core *and beats SuperFlux on accuracy*. The budget is measured (above); the training labels are refined first (P1, "Training labels"). Separately, the NN as a sparse teacher for flux (P1, above) needs no per-frame inference and doesn't have to beat flux as a detector.
- **Low priority:**
  - **Wi-Fi (owner, 2026-11-29).** Every S3 has an antenna, and we should use it as well as we can. Research and planning come first, no code until a plan is agreed: blinky-firmware `docs/NEXTGEN_ESP32S3_PLAN.md`, "Wi-Fi (roadmap)".
  - **Frames dropping during an OTA update.** Accepted for now (owner, 2026-11-29); investigate later (the "flash writes stall both cores" risk in the same plan).

Training as a Spark gpu_task (#305) and the mel front end (blinky-firmware#21) belong here. Don't change deployed-fleet code for it.

## Later: after P1–P3

- **Test-box extras moved out of P0 (2026-12-01):** sound-to-light and a camera review attached to each staging report; validation scoring and the tracker harness run on the Spark from recorded captures; one view of what ran where.
- **Record mode (#243):** wanted, but only after a pass at audio, smoothness and ESP32-S3 support (owner, 2026-11-23). Start with the #243 re-scope; its phone checks are listed there.
  - **It no longer fits on the nRF52840, and may be ESP32-S3 only** (owner, 2026-11-26: accepted for now). Record mode allocates one 32 KB block (`RecordStream.cpp`). The free heap fell from about 39 KB to about 25 KB this month: blinky-firmware#61's exact ACF tables took about 27 KB, #85 shrank the heap by about 8 KB, and #89 added the LED staging copy. So `record` now refuses to start with a `[FALLBACK]` error, loudly, not silently. Either it moves to the ESP32-S3 (8 MB PSRAM), or the nRF52 path gets a smaller buffer (under about 24 KB) or RAM back from elsewhere. Decide when #243 is picked up.

## Product: two UIs and the hosted tools (owner, 2026-11-25; the label reviewer is prioritised now, the rest isn't top priority)

Today one app, blinky-console ("Blinky Fleet"), is both the fleet UI (blinky-server mounts the build) and the public site blinky-time.joshwentworth.com (the same build on Firebase, with `VITE_FIRMWARE_UPDATES=on`). They become two UIs:

- **Fleet UI** (served by blinky-server on the fleet server and the test box): fleet operations over many devices, deploys, and the test box's state (mode, queue, hardware checks).
- **Public site** (blinky-time.joshwentworth.com): single-device management for wearables at shows and events.
  - Connect to one device: Web Serial now, Bluetooth once that path passes on hardware (`BLE_UPDATES_ENABLED`).
  - Change its settings.
  - Turn on record mode (#243). The feature itself still waits for P1–P3 (see "Later"); its controls live here.
  - Update its firmware with the signed OTA flow that is live today (blinky-firmware `docs/WEB_FLASHER.md`).
  - Link to further resources and pages, such as the label reviewer and docs.
- **Shared code:** the device protocol, schemas and firmware services stay one shared package, so the two UIs can't drift apart.
- **The label reviewer is a page of the public site, backed by a long-lived service on the build host** (owner, 2026-11-25; prioritised now). Both live in this repo: `labels-service/` (the service and the page) and `deploy/build-host/labels/` (its deployment).
  - **The page:** `https://blinky-time.joshwentworth.com/labels/`, built by the site's deploy from `labels-service/index.html`. Page and service come from the same commit, and the page asks for a reload when the server reports another version. It's ready to fold into the single-device site later.
  - **The API:** `https://blinky-labels-api.joshwentworth.com`. CORS allows only the site's origin.
  - **Review aids** (2026-11-30):
    - the track's fitted beat grid behind the lanes;
    - every hit snaps to the grid, then its attack;
    - red rings on snares that break the track's pattern, with `P` to step through them;
    - the view follows the playhead continuously;
    - marking reviewed is all-or-nothing per track, with a note box;
    - long sections can be selected for notes.

    `labels-service/README.md`.
  - **Simple by design** (owner: "there shouldn't even be the concept of a user"). There are no users, names, drafts, locks or Save button. Each track has one shared set of labels. Every edit saves by itself as an operation, and everyone's page pulls everyone else's edits within seconds.
  - **Autopublish, pulled by the corpus:** the service holds no credential. blinky-corpus's scheduled workflow pulls the changed tracks from the public API, checks them with `main`'s code, commits them as a `labels/auto-*` batch and auto-merges it. Corpus CI's label checks are anti-vandalism only (the schema, no mass deletion, no empty class). Partial progress is published, and the scorer uses a track once it's complete. Git history is the undo.
  - **Access:** no login (owner: nothing on the page is sensitive; watch the traffic and react). Rate limits per client address, logs and alerts in the LGTM stack.
  - **The network:** reached only through an existing Cloudflare tunnel, with no published port. Sandboxed, with egress to private and tailnet ranges blocked (only HTTPS to GitHub).
  - **Deploys:** the build host's pull deployer (`deploy/build-host/deployer/`, like the test box's) deploys a master commit once CI and the review pass. No GitHub runner is involved, and the build service can move onto it later.
  - **Topology:** the repos name only the public product URLs; every host value lives in a gitignored env file on the build host.

## Parked

- On-device NN training for the nRF52840 (see `ML_IMPROVEMENT_PLAN.md`).
- Bootloader self-update over BLE (blinky-firmware#10).
- BLE-DFU MTU (blinky-firmware#11).
- Fleet BLE reach (#221, blinky-firmware#16).
- Fleet deploy and ops checks that need the fleet in range (#215, #217).
- Low-value audio items off the flux path (blinky-firmware#18, #19).
- Drum labels on GPU models (#324): becomes active again with a P0 Spark workload or the ESP32-S3 NN.

## Open owner decisions

Decided 2026-11-23: the old SWD Pi is retired; SWD recovery is the test box's XIAO Debug Mate only. Record mode waits until after P1–P3.

Decided 2026-11-24: P0 is done when a full dev loop is iterable with adequate observability. What P0 uses from the platform (surveyed in [#386](https://github.com/Jdubz/blinky_time/issues/386#issuecomment-7225694177)): box logs, metrics and traces go to the existing Grafana stack on the NAS, reports and captures go to the artifact store, and heavy analysis runs as Spark jobs.

Decided 2026-11-30:
- The LEDs run at exactly 60 fps (P2 above). This replaces the open question of pacing the ESP32-S3's loop on the LED wire.
- `detection_latency` is graded: good within ±10 ms, a warning to ±30 ms, blocking beyond (`DEV_LOOP.md`, "Strict rules").

Still open: none.

