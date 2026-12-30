# Test box

The test box is a Raspberry Pi 5 with two test chips (a XIAO nRF52840 Sense Plus and a XIAO ESP32-S3, each driving an 8x8 grid), a speaker and a camera. It runs blinky-server from merged master, runs the blocking hardware checks on every firmware PR to blinky-firmware's `staging` and confirms them for the staging head, scores the staging head with the non-blocking quality suite, and recovers its chips without anyone touching it. It is a test box, not a strict CI box (owner, 2026-11-23): every chip on it is a test chip (#382).

The box routes data and captures tests. Heavy work (training, stem separation, label generation, long analysis) goes to CI or to the DGX Spark through its job API, not to the Pi.

## Two hosts, two roles

| | Fleet server (production) | Test box |
|---|---|---|
| Runs | lemon-cart (sibling repo): WiFi AP, Caddy, Hub UI, station-api, blinky-server | blinky-server only (`--no-ble --staging`), including its Spark client (#288): it submits GPU jobs and receives the Spark's webhooks. Large assets stay in the Spark's object store; the box keeps only data it collects and test files. |
| Manages | Finished devices in the fleet | Its own test chips |
| Firmware | Latest **stable** only, through `./scripts/deploy.sh` | Staging builds (the staging suite) and stable releases (`POST /api/fleet/deploy`) |
| Audio | Station audio (PipeWire) for guests | The box speaker, validation corpus only |
| Validation runs | None | All of them |

Rules that follow:

- **The two servers never share devices.** A finished device is never plugged into the box, and a box chip is never enrolled on the fleet server.
- **No BLE on the box server.** It runs with `--no-ble`, and `setup.sh` turns Bluetooth off at the OS level (`dtoverlay=disable-bt`). blinky-server has no discovery allowlist, so with BLE on it could adopt a production device in radio range, and its auto-recovery could flash it.
- **No validation on the fleet server.** A validation run plays music through the host's audio output, which on the fleet server is the station's sound system.
- **`deploy.sh` stays production-only.** It targets the fleet server (`BLINKY_FLEET_URL`, private config below) and ships only stable releases.
- **The box's test chips are the ones in its `box_chips.json`** (owner, 2026-12-30). Runs pick only those, and the server refuses staging and dev builds for anything else, even named (`deploy_pipeline.require_test_devices`). A fleet device plugged in to be set up is left alone: unplug it when it is done. On a `--staging` server (#382), `device upload`, `reboot` and the rest of the gated list go straight to one chip through `/api/devices/{id}/command`, with no `X-Deploy-Tool` header; fleet-wide broadcasts stay gated. The 60-second rule between resets still applies (CLAUDE.md).

## Hardware as built

Owner-stated and checked on 2026-11-23. Don't change this section from guesses; ask.

| Part | As built |
|------|----------|
| Host | Raspberry Pi 5. Its hostname is in the owner's private notes; Alloy labels the box's telemetry with it (`host`). |
| Test chip | One XIAO nRF52840 **Sense Plus**, device config `testbox_grid` (the box's own entry, see "Chip config from the box's entries"; listed in blinky-firmware's `devices/test_devices.json`). All XIAO pins are soldered. Every bootloader and firmware build must run on both the Sense Plus and the fleet's plain Sense. |
| Second chip | A **XIAO ESP32-S3**, attached by the owner on 2026-11-24 (USB cables replaced the same day). Measured: native USB Serial/JTAG (its USB serial is its MAC); it arrived with an old blinky build (`1.0.1`), unconfigured, in safe mode, and has run the staging builds since its first flash through the server (2026-11-27); blinky-server connects to it (`esp32s3`) and `json info` answers in ~2-16 ms. Wiring (owner): the same 8x8 grid layout as the test chip (GRB, `HORIZONTAL_ROTATED_180`), LED data on **D0** (GPIO1). A **Sense**: the PDM mic board is fitted, and so is its Wi-Fi/BLE antenna (owner, 2026-11-27). Device config `testbox_esp32` (the box's own entry, brightness 0), enrolled: see "Chip config from the box's entries". Flashed and recovered with esptool: "ESP32-S3 flash and recovery". |
| SWD probe | Seeed **XIAO Debug Mate**, the chip seated in it. CMSIS-DAP driven with OpenOCD, used for SWD recovery only. |
| USB hub | Belkin hub with per-port power switching (`uhubctl`). The chip's own USB-C and the Debug Mate's USB-C are each on a hub port. |
| LEDs | An 8x8 WS2812 grid, data from **D10** through the Debug Mate's D10 header pin (a direct trace to the socket in Seeed's netlist). The grid has its own external 5 V supply. No level shifter. |
| Grid wiring | Data enters at the bottom-right LED (seen from the front); each row runs right to left, rows go bottom to top, no serpentine. Firmware orientation 5, `HORIZONTAL_ROTATED_180` ([blinky-firmware#46](https://github.com/Jdubz/blinky-firmware/pull/46), in stable releases since b230). |
| Camera | OmniVision OV5647 (Camera Module v1 class) on the Pi's CSI port. Rolling shutter, fixed focus; 640×480 binned at up to 67.5 fps (measured 2026-10-27). Capture and analysis: `scripts/testbox/camera/` (system Python, `python3-picamera2`); the plan and bench numbers: `TEST_BOX_CAMERA_HARNESS_PLAN.md`. |
| Speaker | JBL Pebbles (USB-powered, USB audio, ALSA card name `Pebbles`), plugged into the Pi directly, not into the switched hub, so a port cycle or hub reset can't cut it mid-run. If it doesn't come back after a power cut: "After a power cut". |

Firmware-side details of the chip and grid: blinky-firmware's [HARDWARE.md](https://github.com/Jdubz/blinky-firmware/blob/master/docs/HARDWARE.md).

### XIAO Debug Mate: what to know

From its schematic and firmware; details and sources in blinky-firmware's [SWD_RECOVERY.md](https://github.com/Jdubz/blinky-firmware/blob/master/docs/SWD_RECOVERY.md).

- CMSIS-DAP v1 (HID) on an ESP32-S3, driven with OpenOCD. pyOCD can't open it (its USB serial is empty).
- **No working nRESET.** Every reset is SYSRESETREQ or CTRL-AP. Never configure `reset_config srst_*`.
- **One OpenOCD at a time.** Two sessions, or one killed mid-transaction, wedge the probe. `swd_recover.sh` refuses to run if an OpenOCD is alive.
- It powers the chip from its 5V pin, so the chip runs even with its own USB cable unplugged.
- Its GND at the socket is the low side of its power-analyser shunt, and it is rated 5 V / 1 A. Never power LEDs through it.
- Debugging works only while its screen shows the main dashboard page.

## LEDs: dark unless a test runs

The grids are lit only while a test runs (owner, 2026-11-24). Only the box's chips work this way; every fleet device keeps booting lit, in Fire, at its configured brightness.

- **Idle and at boot: dark.** Each chip's device config, its entry on the box (`testbox_grid.json`, `testbox_esp32.json`), has `brightness: 0`, and the server keeps the chip on it (see "Chip config from the box's entries"). A reboot, a flash or a deploy leaves it dark.
- **During a run: lit at 40.** Test runs light the chip with the firmware's runtime-only `leds` override (blinky-firmware `render/LedBrightness.h`; `leds 0-255 | off | config | status`, never saved), at `TEST_BRIGHTNESS` (`blinky_server/testing/leds.py`): the brightness the camera's exposure and gain were set for (`TEST_BOX_CAMERA_HARNESS_PLAN.md`, "Levels"). It is a box setting, not a device one: any chip in the grid's place needs the camera's level.
- **After a run, however it ends** (pass, failure, cancel, a drain's stop): `leds config`, back to the config's brightness (dark).
- **Restarts.** Lighting is per-run setup in the workflow body, so a job recovered after a restart lights the chip again. When the chip (re)connects, the server sets it back to its config brightness unless a run in this process holds it lit, so a run cut off by a crash doesn't leave it lit.
- **Only the box's chips.** The server sends `leds` only on a `--staging` server and only to configured chips (both box chips: dark when idle, lit only during their runs; checked with the camera). The API refuses `leds` on any other server (command routes, WebSocket commands, test jobs' command lists), and in fleet broadcasts everywhere; a command with a CR or LF in it is refused everywhere, so a second line can't slip past the gates.

Per run type:

| Run | Lit | Needs light | On firmware without `leds` |
|---|---|---|---|
| Hardware checks (`test.hardware-checks`) | from the deploy's end (or the job's start, in dev mode) to the job's end | the lights check does: it sets `leds` itself and judges that it applies | the lights check answers no |
| Staging quality suite (health, validation, music and beat pace, final state) | from the deploy's end to the job's end | no: it reads the chip over serial; lit and dark frames cost the same (the override scales pixel values; generators, renderer and LED DMA run either way) | an ERROR in the server log; the run goes on |
| Validation, parameter sweep, threshold tuning | for the test session | no | an ERROR in the log; the run goes on |
| Camera review (`camera_review.py`: validation with `needs_light`) | for the test session | yes | the job fails (so does a planned chip that isn't connected when the session starts: it would join dark) |
| Camera calibration (`camera_calibrate.py`, `--brightness`, default 40) | for the script | yes | the script refuses |

A camera survey (`camera_capture.py survey`) runs outside any job: light the chip first (`leds 40` through `POST /api/devices/{id}/command`) and send `leds config` after. The survey finds an LED only if it changes during the survey, and an animation can leave rows dark (the fire generator lit only the S3 grid's bottom four rows), so walk the pixels with `testpattern pixel x y 80 80 80` / `testpattern solid 0 0 0` while it runs, then `testpattern off`. Make a map with `camera_analysis.py regions SURVEY --out MAP`, check it with `dev.py test --device ID --hw --phases upload,lights --regions MAP`, and only then point the board's `regions` at it: a missing map is a rig error that holds every run pending.

## Chip config from the box's entries

The box's server keeps each enrolled chip on its device config entry (`blinky_server/testing/box_config.py`). Nobody uploads a box chip's config by hand.

- **Where.** On the box, in `~/.config/blinky/devices/` (700, files 600, like the rest of `~/.config/blinky`): `box_chips.json`, `{"<USB serial>": "<entry>"}`, and one `<entry>.json` per chip, in the format of `devices/registry/README.md`. Device configs are private: real entries and chip serials never go in this repo, which holds only the made-up `devices/registry/example.json`. Nor in what the runners post on GitHub: their statuses and report comments name each chip by its entry (`testbox_grid`), never its serial or MAC (`scripts/testbox/staging.py` `public`). The fleet's entries are kept on the box too, in `~/.config/blinky/devices/fleet/`, until they sync with the production setup.

- **Which entry.** `box_chips.json` maps a chip's USB serial to its entry: the grid's chip runs `testbox_grid`, the ESP32-S3 `testbox_esp32` (keyed by its MAC, its USB serial: the server reports no `hardware_sn` for it). A chip that isn't listed, or whose entry file is missing, is left alone and logged (`no device config entry for this chip`). A new chip whose old build can't take its entry is enrolled first and flashed ("ESP32-S3 flash and recovery", "Enrolment").
- **The SWD chip.** `swd_chips.json` beside it, `{"chips": ["<USB serial>"]}`, names the chip seated in the XIAO Debug Mate, the one the server may restore over SWD ("Recovery chain"). One chip at most: the Debug Mate reports an empty USB serial, so two probes couldn't be told apart (a file listing more, or malformed, means no SWD chip, logged as an error). Missing: no SWD escalation.
- **When.** On every connect, before the chip counts as connected: a boot, a flash, a reconnect, a server restart. That is the one code path. Every run flashes first, so every run starts on a checked config.
- **Compare first.** `device show` (the stored config, with the firmware's defaults for the fields the entry leaves out) and `json info` (the running one) against the entry. A match writes nothing and costs one command.
- **Upload, then reboot once.** If the stored config differs, the server sends `device upload <entry>` (straight to the chip, #382: no deploy header). An upload applies at the next boot, so the server reboots the chip once it has been up 75 s (past markStable: the 60-second rule) and only if nothing uses it then: no test job, no flash, no run holding its LEDs, no held work. Busy, it is left for its next reboot (a run's flash).
- **No loops.** Each reboot is recorded against the entry's hash (`~/.local/share/blinky-server/box-config.json`). A chip that still differs after a reboot for the same entry gets an ERROR in the log (`still differs from its registry entry`) and is left alone until the entry changes or the chip matches. A match clears the record, so a later drift (the reboot-counter quarantine, a hand upload) is fixed again.
- **Changing an entry** needs no restart or deploy: both files are read on every connect, so the chip takes it at its next reconnect (a run's flash, or a server restart).
- **Logs.** `journalctl -u blinky-server | grep -i "registry entry"`: `matches its registry entry`, `uploading its registry entry` (with the fields that differed), `rebooting to apply`.

## Audio start

The drum scorer removes each run's lag, from the audio start to the chip's detections, before matching (blinky-corpus `cpp/blinky_scoring/lag.h`; the box runs the C++ scorer, `blinky_server/testing/scorer.py`). The server measures that start instead of guessing it.

**Where the old lag came from.** Up to 2026-11-25 the server timed the run from spawning ffplay (`audio_start_epoch_ms`), and the detections came 240-318 ms later. In 28 runs, the speaker's ALSA substream was read from `/proc/asound` during live jobs, next to the scorer's lag:

| part | measured (28 runs, 2026-11-25) |
|---|---|
| spawn to the ALSA stream starting (ffplay exec, probe, seek, open) | 113-163 ms, median 134, sd 13 |
| stream start to the chip's detection | 117-171 ms, median 149, sd 16, in steps of about 21 ms |
| the clock sync putting detections on the host clock (#394) | about 3 ms |

The steps in the second part are ffplay: its SDL callback hands out silence, a chunk at a time, until the decoder has the seeked audio. So the music started 0-2 chunks after the stream did. Both parts vary run to run, and neither is the speaker or the chip.

**The method.** The player (`blinky-server/blinky_server/testing/alsa_play.py`) decodes exactly the segment with ffmpeg and writes it to ALSA (`plughw` on the default card) through libasound with ctypes: no new package. After each write it takes `snd_pcm_status`. With timestamp T, delay D (frames queued ahead of the DAC) and W frames written, the first frame was at the DAC at `T - (W - D) / rate`. It uses the median of the first 40 such estimates and reports their spread. Sources: the kernel's timestamping design (`Documentation/sound/designs/timestamping.rst`: the delay is "the time it will take to hear a new sample after all queued samples have been played out"; USB audio dates its position with the bus frame counter, to about 1 ms), and alsa-lib's `snd_pcm_delay` ("the overall latency from the write call to the final DAC"). PortAudio's `outputBufferDacTime` is the same quantity, computed the same way on ALSA. dmix's delay leaves out the frames queued on the USB bus, which is why the player uses `plughw`. The audio lock keeps any other player off the device.

**What the measurement can't see:** the speaker's own processing, the air, and the chip's mic buffering and detection. All of these are fixed for a rig and a firmware. The server adds them as one calibrated constant, `audio_player.AUDIO_PATH_MS` (override: `BLINKY_AUDIO_PATH_MS`). The run is then scored at `lag = (DAC start - spawn) + AUDIO_PATH_MS`, its drum score says `lagSource: measured`, and the scorer's search over the music becomes the cross-check (`lagCheckMs`, `lagNote`). A chip whose detection latency differs from the calibrated one shows up as `lagCheckMs - lagMs`. This follows the evaluation convention of removing a known delay as a fixed, calibrated constant (madmom's `delay`; Böck et al., ISMIR 2012).

**Recalibration (2026-11-30): `AUDIO_PATH_MS` 45 → 55 ms.** The fixed path ends where the firmware stamps an onset (the TRANSIENT line's `timestampMs`). blinky-firmware#148 (2026-11-28) moved that stamp from the start of the loop to the end of the audio update, so it now includes the update's compute. The LEDs didn't change; the stamp now marks when the firmware knows about the hit, which is the honest point (a slower detector shows up as later). Since blinky-firmware#615 a hit the early vote confirms two frames later is stamped back by that delay (owner, 2026-12-27: a hit's time is when it was heard). The delay is the line's `heldMs`, kept in every capture, so `detection_latency` no longer counts it.

| | before #148 | after #148 |
|---|---|---|
| `lagCheckMs − lagMs`, every measured track with kickR50 ≥ 0.5, staging quality suites and the stable's runs | median +3.1 ms (432 track runs) | median +9.8 ms, sd 3.6 (144 track runs: `b211-dev-43d76a1c`, `b211-dev-71e350af`, stable b247) |
| A/B on the box, 5 tracks, two rounds | `122220a2`: +2.9, +5.2 ms | `6003b56c`: +12.9, +15.0 ms |

So 45 + 9.8, rounded: 55 ms. **Per platform:** the calibration is the nRF52840's; a chip whose own path differs gets its entry in `audio_player.AUDIO_PATH_MS_BY_PLATFORM` (each drum score uses its device's). The ESP32-S3's frame-sized mic DMA (blinky-firmware#182) and ESP-DSP's FFT (#184) make it detect earlier than the nRF52840: its entry is **34 ms** (2026-11-30, staging `0e1e9ab5`, the box's S3 scored at 55 ms: `lagCheckMs − lagMs` over 12 track runs, two rounds of 6 tracks, read −17.4 to −25.6 ms, median −20.9; −20.7, sd 2.6, without one outlier, techno-minimal-01 at −76.9, where the check locked onto the hats). Each score line records the value it was scored with (`audioPathMs`, the nRF52840's; lines without it were scored at 45) and, per platform of a scored chip, the value that chip's scores were taken at (`audioPathMsByPlatform`). Stable proposals compare only lines with the same values (`proposals.py`, `setup_key`, which names a platform only where it differs from `audioPathMs`, so the nRF52840's history keeps its key), so the stable runs again under 55 ms, and again for lines carrying the S3's 34 ms.

**Recalibration (2026-12-28): 55 → 36 ms, and the ESP32-S3's 34 → 23 ms.** blinky-firmware#628 stamps an onset with the moment its audio arrived, on the mic's sample count, not with the moment the update ran. The hits didn't move; their stamps are earlier by the compute and the waiting.

| | `lagCheckMs − lagMs` at the old values |
|---|---|
| nRF52840, 17 staging tracks (`b211-dev-8b11b3ad`) | median −18.7 ms (about −1 on the builds before it) |
| nRF52840, 12 plays of 4 tracks (`b211-dev-23dd3dc0`, `-78f459b3`) | median −18.3 ms |
| ESP32-S3, 8 plays of the same tracks and builds | median −10.9 ms (−9.8 to −12.1) |

A firmware from before #628 (stable b321) keeps the old stamps, so under the new values it reads about 19 ms late (`detection_latency` warns) and may lose some tight-window score. In the first stable proposal after this, part of the candidate's lead on those scores is the stamp, not better detection.

**Calibration (2026-11-25, firmware `b211-dev-c5f4d51a`, 28 runs: techno-machine-drum ×5, techno-minimal-01 ×5, edm/ ×1):**

| | measured |
|---|---|
| the player's spawn to the first sample at the DAC (`dac_offset_ms`) | 155-198 ms, median 174, sd 11: Python and ffmpeg start-up, measured each run |
| the estimates' spread within a run | 0.86-0.99 ms (one run 4.0 ms); no underruns, no fallbacks |
| `AUDIO_PATH_MS` = the scorer's lag minus the DAC offset, on the 14 runs it resolves | 42.0-49.7 ms, median 45.2, sd 2.5 (the 14 ambiguous runs: 41-50) |
| the music's check against the measured lag (`lagCheckMs - lagMs`), all 28 runs at 45 ms | -4.2 to +4.9 ms, sd 2.7 |

**Detection latency, watched.** The fixed path includes the chip's own detection latency on purpose: a firmware that detects later loses score instead of having it searched away. Every report that shows scores (the staging quality suite, `dev.py` validate runs, `/api/test/validate`) gives each track's `lagCheckMs − lagMs` and the median over the run's tracks (`detection_latency` in the report; metric `blinky_detection_latency_offset_ms{device,source}`), and the strict rule `detection_latency` warns when that median leaves ±10 ms and blocks when it leaves ±30 ms (graded, owner 2026-11-30: [DEV_LOOP.md](DEV_LOOP.md), "Strict rules"). Only tracks whose lag was measured and whose kickR50 is at least 0.5 count: on sparser tracks the music's check locks onto the few matches it finds (at calibration dubstep-edm-halftime, kickR50 0.25, read +57 ms and edm-trap-electro, 0.31, read −16 ms, while the other 26 runs had kickR50 ≥ 0.58 and sat within −6.1..+6.6 ms, sd 2.9). A track must also have a check the music pins: on techno-minimal-emotion (the nRF firing mostly on lone hats) kickR50 is 0.7–0.8 at every lag from −100 to +40 ms around the measured one, so the check is an arbitrary point of that plateau (or, on the S3, one of two modes 40–90 ms apart), and across staging builds that track read anywhere from −94 to +95 ms while the 18-track median held −2..−4. The C++ scorer (blinky-corpus `cpp/blinky_scoring/lag.h`) reports the check's pin, `lagCheckWidthMs` (the width of its 95% bootstrap interval) and `lagCheckAmbiguous` (another lag in the check window McNemar's test can't tell from it); a track counts only with an unambiguous check at most 40 ms wide (`detection_latency.MAX_CHECK_WIDTH_MS`: on 360 runs of two staging jobs, 1–21 ms on the ten tracks whose check repeats run to run, 47–121 ms on techno-minimal-emotion). A drum score from before the box ran the C++ scorer (2026-12-25) has neither key and is judged on the kickR50 cut alone. Tracks left out are listed with the reason. The ±10 ms is 3.4 sd of a single track, so a one-track run of the calibrated firmware stays inside, and a third of the tight ±30 ms window, so a drift warns before it costs kickR30. A drift past ±50 ms would also lower kickR50 and could leave tracks out; it then shows as the scorer's own `lagNote` and as falling scores. A persistent offset with no firmware change means recalibrating (below); with a firmware change it is that firmware's latency.

To recalibrate after a change of speaker, placement or detection latency: run validation with `persist_raw`, and take the median of `drums.lagCheckMs` minus `audio_start.dac_offset_ms` (the music's lag near the measured one). For a change larger than the check's ±100 ms, start the server with `BLINKY_AUDIO_PATH_MS=none`, which turns the measured lag off so every lag is searched. Then take the median of `lagMs` minus `dac_offset_ms` on the runs the scorer resolves (`lagAmbiguous` false).

**Recorded:** every raw capture keeps `audio_start_epoch_ms` (the spawn: every `t` is measured from it) and adds `audio_dac_start_epoch_ms` and `audio_start` (offset, spread, the lag used, or why there was none). Every validation result carries `audio_start`, and every score carries `audioStart`. It also keeps `music`: every music-stream `"m"` object the chip sent from audio start on, whole, in columns (`t` from audio start, then one list per key, the firmware's `ts` among them), so the coupled-rhythm signals no scorer reads yet (the pattern lock's `plk`, `plc`, `pln`, `plm`, and `lp`, `lsup`, `agr`, `tq`, ...) are in every capture (`test_runner._serialize_raw_capture`).

**Failures are explicit.** If the speaker won't open (unplugged, no libasound), `play_audio` raises `SpeakerError` and the job ends with that error (a hardware check: a rig error). It never falls back to ffplay, which exits 0 with no sound card: on 2026-12-26 a power cut left the USB speaker off the bus and a resumed pattern-lock job recorded 70 runs of silence as played. If only the decode fails, ffplay plays the file. A timestamp spread over 10 ms, an underrun (the audio after it is late by the gap) or a missing calibration leaves the audio playing but the start untrusted. In the last four cases the run isn't measured: `audioStart.measured` is false with the reason, and the server logs a `[FALLBACK]` line. The scorer then searches for the lag, and a tie between periodic aliases goes to the typical lag of the player that ran, which `audioStart.player` records (blinky-corpus `lag.acoustic_search`): 220 ms for the ALSA player (the median of 40 runs the music resolved, 2026-11-25) and 270 ms for ffplay. The drum score's `lagPriorMs` says which prior was used.

## Playback level

**The speaker's `PCM` control is at −32 dB.** It is the loudest level tried at which neither chip's mic clips on any of the 18 tracks (2026-12-13; the first 30 s from each track's seek offset, 4.4 dB to spare on the loudest). At −26 dB the ESP32-S3 clips on 8 of them.

- **Why it matters:** until 2026-12-13 it was at −20 dB, and both mics clipped on loud kicks (1.4 % of dubstep's samples on the nRF52840, 2.1 % on the ESP32-S3). The nRF52840's scores hardly change with it. The ESP32-S3's do: past full scale its spectrum fills to 8 kHz, so its kicks looked stronger than they are and its snares were buried (blinky-firmware's `COUPLED_RHYTHM_PLAN_2026_12.md` §9, "The box played too loud").
- **So a chip result from before that date isn't comparable** with one from after it on the ESP32-S3.
- **What watches it:** the strict rule `mic_clipping` (warn) in the hardware checks, and each pattern-lock run's `clipped` count in the job's result and its published capture.
- **How loud it is:** about 102 dB SPL at the mics on the loudest tracks, reckoned from the mic's datasheet, not measured: a loud dance floor. The old level, about 114 dB, is a place next to the subwoofers. To test a chip there on purpose, set −20 dB for that run and say so with the result.
- **After moving the speaker or a chip,** play dubstep-edm-halftime and techno-deep-ambience (the loudest) and check that `clipSamples` in `json info` doesn't grow.

## Recovery chain (hands-off)

1. **USB, by blinky-server** (#378, #379). A chip enumerating as its UF2 bootloader (`2886:0045`, or `0065` for a Sense Plus factory bootloader) is parked in `DFU_RECOVERY`. After 120 s there, the server flashes the armed stable image through the single flash path onto the drive bound by USB serial, then verifies. Recovery is armed for a device by a stable deploy to it through `POST /api/fleet/deploy`. Verified on 2026-11-21: a chip with no app came back on b217 with nobody touching it.
2. **SWD, by blinky-server** (owner, 2026-12-01). When USB recovery has given up on the chip in the box's SWD probe (its three attempts failed), or the chip has been off USB altogether for 10 minutes (no app and no bootloader enumerating: only SWD reaches it), the server restores it over SWD through the single flash path (`flash_device(force=False, swd=True)`, transport `swd`): `hosttools/swd_restore.py` first reads the chip's FICR DEVICEID and refuses unless it is the expected USB serial, then backs up, CTRL-AP erases, writes MBR + S140 + the fleet bootloader + UICR + the armed stable app + a valid settings page, verifies and resets. The SoftDevice and bootloader come from blinky-firmware's **bootloader kit**: the release the pointer `bootloader-kit-current` names (`bootloader-<version>`, `tools/bootloader_kit.py`), downloaded and sha256-checked into the server's data dir; offline, the newest verified kit already cached. Never a chip that answers (USB recovery's give-up count is cleared when the chip connects), never one an operator holds (a release, a port switched off on purpose), never while the box is in dev mode. At most one SWD restore per chip per 6 hours, across restarts (the flash audit log, from the moment the transport is chosen); a job that failed before the tool reached the probe (no kit, say) doesn't spend it. After two restores that reached the chip and failed, the server gives up until a restart or a successful flash: a chip SWD can't fix needs the owner. The tool takes the probe's lock at `/tmp/blinky-swd-probe.lock` (blinky-firmware's `swd_recover.sh` takes the same one), starts no OpenOCD session that could run past its deadline, and the server kills its whole process group, OpenOCD with it, if it runs past or the job is cancelled. The erase clears the device config; box_config uploads it again on connect. The chip needs USB recovery armed (a stable deploy to it) and its line in `swd_chips.json` (below). By hand, blinky-firmware's `scripts/swd_recover.sh restore` is the same procedure (verified in 3.5 min).
3. **Power:** the hub cuts VBUS per port. A real cold boot cuts **both** ports, the chip's and the Debug Mate's, because the Debug Mate also powers the chip. End SWD sessions with the core running: a core left halted survives a cut of the chip's port alone.

The ESP32-S3 has its own chain, a full re-flash over USB ("ESP32-S3 flash and recovery" below); there is no SWD probe on it.

Three behaviours to expect: the server doesn't auto-recover a device within 30 minutes of a UF2 write to it (the cascade guard); a flash whose UF2 drive is still attached 60 s after the copy (the bootloader never got every block, as when a USB reset cut the copy short on 2026-11-25) copies once more into that bootloader, with the anomaly `uf2_write_retried`, instead of waiting out the guard; and a chip stuck in an enumeration loop can make the hub reset its upstream link, so switch that port off.

## ESP32-S3 flash and recovery

The ESP32-S3 (fw#50, P3) is flashed through the server's single flash entry point (`FleetManager.flash_device`), like the nRF52840, with esptool over the chip's native USB Serial/JTAG instead of UF2. Its USB Serial/JTAG reaches the ROM download mode with no BOOT button: esptool's USB-JTAG reset (DTR/RTS handled by the USB peripheral in silicon) works whatever the firmware is doing, crashing included.

- **The image.** blinky-firmware's ESP32-S3 build publishes one file per build, `blinky-things-b<N>-esp32s3.bin`, listed with its sha256 in the same manifest as the hex and UF2 (releases, candidates, the `staging-firmware-<sha>` artifact). It is the merged full-flash image, written at 0x0 (second-stage bootloader, partition table at 0x8000, boot_app0, app), padded to the 8 MB flash. The manifest also lists the app alone (`-esp32s3.app.bin`, verified, unused by the box) and an `esp32s3` block (image, offsets, partitions, the NVS range). `hosttools/firmware_release.py` downloads and verifies it with the rest and returns it as `esp32s3`; a manifest that lists it while the file is missing is refused, and so is an `esp32s3` block whose image isn't that file at offset 0 or whose NVS range isn't the image's own partition table's (the range a routine flash keeps). Build-service dev packages carry the S3 image and app too (`build_service.PACKAGE_FILE_RE` takes hex, UF2 and bin; DEV_LOOP.md, "Build service").
- **Which image goes where.** The platform is read from the bytes, never from a name (`firmware/images.py`, `platform_of`): an Intel HEX file is the nRF52840's, an ESP image with chip id 9 the ESP32-S3's. A deploy stores the S3 image beside the hex as its companion (same version), and each chip takes its own platform's image (`images.for_platform`). A deploy that names an ESP32-S3 when the build has no S3 image fails before anything is flashed.
- **Before writing, everything is checked**, and a failure writes nothing: the orchestrator refuses an image of the other platform (an ESP32-S3 takes only an ESP32-S3 image, an nRF52840 never one) and picks the transport by the chip's platform (an ESP32-S3 takes esptool over USB, signed OTA over its USB serial link when the flash asks for it, or signed OTA over BLE when USB doesn't reach it; never UF2 or BLE-DFU). Then `hosttools/esp32_flash.py` checks the image (an ESP image for the ESP32-S3 at 0x0, a partition table, an ESP32-S3 app in its app partition), the port (USB 303a:1001 with the chip's MAC as its USB serial; the Debug Mate is an Espressif CMSIS-DAP with another PID, the nRF52840 a Seeed 2886), and the chip in download mode (esptool must report an ESP32-S3 with that MAC, flash large enough). esptool itself refuses a bootloader image for another chip.
- **The write.** The server holds its reconnect off the chip and disconnects; the tool holds blinky's serial lock on the port, as `uf2_upload.py` does. A routine flash (a deploy, the hardware checks, an operator's) writes everything but the NVS partition, so the device config and settings survive, as the nRF52840's settings page survives a UF2 write. esptool verifies each region (MD5) and resets the chip into the app; the server then reconnects it (any serial retry backoff from before is cleared) and verifies the version as for UF2. The tool runs with the server's interpreter: esptool is pinned in blinky-server's `firmware` extra (`esptool==5.6.0`).
- **Recovery.** A crashing ESP32-S3 keeps its USB port but never answers. Armed (a stable deploy to it through `POST /api/fleet/deploy`, with its own image and whitelist, `recovery-firmware-esp32s3.json` in the server's data dir), the server re-flashes an S3 that has stayed on USB without answering for 180 s (`ESP32_RECOVERY_GRACE_S`; a reboot the box causes answers again in seconds), erasing the whole chip first, NVS included (a crash caused by what NVS holds is cleared too; the server uploads the chip's config again when it connects). It goes through `flash_device(force=False)`, so the nRF52840's guards apply: nothing within 10 minutes of any flash of it, backoff, and at most 3 attempts, then an ERROR (`GIVING UP`) and nothing more until an operator flashes it or the server restarts. Resets stay minutes apart, and it never loops. A chip held by an operator's release, being flashed, or off USB is left alone. The firmware parks the S3 in its ROM download mode after 3 failed boots: on USB, not answering, so the same recovery applies. **Recovery arms only with a stable image** (#251): b247 (stable 2026-11-29) is the first stable release with the S3 image, and until a stable deploy to the S3 arms it, the S3 has no armed recovery image and a crashing build stays down (the `BlinkyTestChipDown` alert) until a working build is flashed to it by hand or by a run. A firmware that answers and then crashes every few seconds isn't caught here (it keeps answering); the hardware checks' "stable" check catches that.
- **Over BLE (a server with Bluetooth; not the box, which runs `--no-ble`).** An ESP32-S3 that only BLE reaches takes signed OTA (`FlashTransport.BLE_OTA`, `firmware/ble_ota.py`, blinky-firmware `docs/ESP32S3_OTA.md`). The server sends the firmware's own `ota manifest` / `ota chunk` / `ota commit` lines over NUS. The device verifies the release signature, writes its other app slot and restarts into it, and the server waits for the new version and then for `ota status` image `valid` (the device confirms the image at 60 s; a reset before that rolls it back). A signed stable release has the pair: a deploy stores it beside the S3 image (`images.attach_ota`), and an unsigned image is refused over BLE before anything is sent.
- **Signed OTA over USB serial (the box).** A dev deploy with an `ota_manifest` (DEV_LOOP.md) stores the build's app and that manifest as the S3 image's pair, and the S3 takes it over its USB serial app link (`FlashTransport.SERIAL_OTA`) with the same protocol and checks as over BLE. The link stays open through the restart, so the server applies the new `json info` to the device record itself (#511). Proven on the box with a bench-key build (2026-11-29; blinky-firmware `docs/ESP32S3_OTA.md`, "Bench test").
- **By hand:** `POST /api/devices/{id}/flash` with an S3 image (it accepts an S3 that isn't answering), or a stable deploy naming it. Never esptool against the box's chips outside the server.

**Enrolment.** Its line in `box_chips.json`, `"<its MAC>": "testbox_esp32"` (local config, never in git); the server configures it on its next connect. An enrolled chip is a staging target even before it is configured (`deploy_pipeline.require_test_devices`), so a new chip whose old firmware can't take its entry is enrolled first, flashed with `POST /api/fleet/deploy-staging` (the staging build of a commit whose artifact has the S3 image), and configured from its entry when it reconnects (the first flash, fw#50: the `1.0.1` build refused orientation 5). Until then its old build logs a refused upload on each connect. A software reboot of the S3 (box_config's, `reboot`) keeps its USB Serial/JTAG link up: no re-enumeration and no reconnect, so the "matches its registry entry" line waits for its next real reconnect.

**Where it stands (2026-11-29).** First flash done through the server on 2026-11-27 (staging build `b211-dev-22fd0774`): configured from `testbox_esp32`, 64 LEDs, dark when idle (brightness 0). The mic's full-scale reading was a firmware fault, fixed (blinky-firmware#113, #119). The firmware's dual-core split is on (blinky-firmware#158) and in stable since b247; with render isolation fixed (blinky-firmware#166, #167) it renders about 984 fps with audio on against 1000 with audio disabled. Signed OTA over its USB serial link is proven (above). Recovery is not armed yet: b247 has its image, and no stable deploy to it has armed it. Its board is `testbox_esp32` in the hardware checks (`BOARDS`): 64 LEDs, the ESP32-S3's `ble` report (its NUS state; it has no fleet advertiser since blinky-firmware#110), every check including audio (the PDM mic board is fitted, so no mic or no audio is a fault), and the lights walk through its own camera region map (`regions-esp32-1000us.npz`, surveyed 2026-11-29; the camera sees both grids). Its checks count (owner, 2026-11-28): it is judged like the nRF52840 in `Hardware test (PR)` and `(staging)`, in the same run (one stimulus, both chips captured at once; `test_devices` takes both platforms), and a failure on it, its flash included, fails the status and holds the promotion. PR heads get its image from the build service, which builds every firmware target (DEV_LOOP.md, "Build service").

## Software setup

1. **Provisioning.** Flash Raspberry Pi OS Lite 64-bit with Raspberry Pi Imager (the box's hostname from the owner's private notes, user `jdubz`). Copy `scripts/testbox/` to the card's boot partition as `blinky-testbox/`, add your SSH key under `user:` → `ssh_authorized_keys`, and append `- [ bash, /boot/firmware/blinky-testbox/setup.sh, --user, jdubz ]` to `runcmd` in `user-data`. On first boot cloud-init runs `setup.sh` (log: `/var/log/blinky-testbox-setup.log`; result: `/var/lib/blinky-testbox/setup-ok` or `setup-failed`). It is idempotent: `sudo ~/blinky_time/scripts/testbox/setup.sh` re-runs it.

   **Private config.** This repo is public, so host names, addresses and keys live in `~/.config/blinky/` (the directory mode 700, its files mode 600), never in git. Each file is `KEY=value`, parsed and never sourced; an environment variable of the same name overrides the file, and a tool that needs a missing key fails, naming the file and the key. The values are in the owner's private notes. The files and their keys:
   - `hosts.env` (template `scripts/hosts.env.example`): `BLINKY_FLEET_URL` (the fleet server, for `deploy.sh`), `BLINKY_SERIAL_SSH` (the fleet server's ssh target for `.mcp.json`; export it in your shell, because Claude Code reads only the environment).
   - `observability.env` (template `scripts/testbox/observability.env.example`): `LOKI_PUSH_URL`, `PROM_RW_URL`, `TEMPO_OTLP_ENDPOINT`, the LGTM stack's push endpoints. Until the file exists, setup.sh's Alloy step fails and names the file and keys.
   - `spark.env`: `SPARK_JOB_API`, `SPARK_API_KEY`, `SPARK_WEBHOOK_SECRET` (`blinky_server/spark/service.py`).
   - `build.env`: `BLINKY_BUILD_URL`, `BLINKY_BUILD_TOKEN` (the build service, `DEV_LOOP.md`).

   On first boot, an `observability.env` or `hosts.env` next to `setup.sh` on the card seeds the file; delete the copy afterwards. `scripts/check_topology.py` (CI's Documentation Check) fails on a host name or private address in the repo; a justified exception goes in `.topology-allowlist` with its reason.
2. **What `setup.sh` installs** (its header lists every step): the packages (Python, `ffmpeg` for `ffplay`, `uhubctl`, `udisks2`, `gh`, Node, OpenOCD); the repo clone with its `corpus` submodule; blinky-server with the `firmware` and `ble` extras (the server imports bleak at startup; BLE stays off through `--no-ble` and the overlay); the console build; passwordless sudo for the user (`sudoers.in`: the box is a dedicated dev/test machine administered by the Claude session that develops on it); Bluetooth off (`dtoverlay=disable-bt`); a udev rule for the Debug Mate; the deploy worktrees and units (step 3); and this repo's development tooling (blinky-server's `dev` extra in its own venv, a managed `~/.profile` block that puts `~/.local/bin` on PATH and nothing else, blinky-serial-mcp registered with Claude Code against the box's server, git hooks, Claude Code). No dev venv and no `ml-training/requirements.txt`: ml analysis and training run on CI or the Spark, not the box, and nothing here compiles C++. blinky-server's tests run in its venv (`blinky-server/venv`). No firmware toolchain (arduino-cli, the pinned core, cppcheck, GCC 13, adafruit-nrfutil): the box flashes published images with blinky-server's own host tools (`blinky-server/hosttools/`). To develop firmware on the box, clone blinky-firmware and follow its [BUILD_GUIDE.md](https://github.com/Jdubz/blinky-firmware/blob/master/docs/BUILD_GUIDE.md) (arduino-cli at the pinned version, then `bash scripts/setup_toolchain.sh`). The server creates its API key in `~/.blinky-api-key` on first use. Manual afterwards: `gh auth login`, `gh auth setup-git`, your git `user.name`/`user.email`, and sign in to Claude Code.
3. **Deploys come from master only (blue/green).** blinky-server runs from `~/blinky-deploy`, a symlink to one of two worktrees of the clone, `blinky-deploy-a` and `blinky-deploy-b` in `~/.local/share/blinky-deploy/` (in `~` itself before 2026-12; each pass removes those once the server has moved off them). Each is detached at a master commit, with its own venv and console build. The clone `~/blinky_time` is for development; the server never runs from it.

   `blinky-deploy.timer` runs `scripts/testbox/deploy.py` every 2 minutes. It takes a new master commit only when:
   - it is the merge of a PR into master;
   - every check run on the master commit is green, including `Blinky Server Tests`;
   - the PR's last commit has a clean Claude review: the workflow's sha-stamped verdict comment, posted by `github-actions[bot]`, says "No issues found" (the `claude-review` check alone is green even when the review found issues).

   A commit still in CI waits for the next pass. A red one, or one whose review has findings, is refused. `deploy.py --accept SHA "reason"` deploys a refused commit anyway, as the owner's decision recorded in the state.

   **Only server changes restart the server.** `SERVER_PATHS` in `deploy.py` lists what the server reads or runs from its tree: `blinky-server/`, `blinky-console/`, `scripts/testbox/`, and the `corpus` submodule (with its scorers). The repo has no firmware submodule (the 2026-11-24 decoupling): its host tools are `blinky-server/hosttools/`. Slots prepared before that keep an unused `firmware/` checkout and `.arduino` links until they are cleaned by hand. A commit that passes the gate but touches none of these only moves `refs/blinky/deployable`, which the Spark training bundle is built from; nothing restarts.

   A server change is installed into the idle slot while the server keeps running. The venv is reinstalled only if `blinky-server/pyproject.toml` changed, the console rebuilt only if `blinky-console/` changed, and the slot's systemd units installed where they changed. Then the deployer stops the server, which drains (#325, `blinky_server/work/durable.py`): it refuses new work, lets every step or flash in flight finish, holds each durable job at its next step boundary, and exits. `KillMode=mixed` keeps the SIGTERM off the ffplay or UF2 copy the server is waiting for, and systemd's stop timeout is held open while it drains. Only then does the link move and the new server start. If `/api/devices` doesn't answer within 90 s, the deployer switches back and refuses the commit. `GET /api/work` shows what's in flight.

   - First install: `setup.sh` runs `deploy.py --init`.
   - State: `python3 ~/blinky-deploy/scripts/testbox/deploy.py --status` (`--dry-run` gates the latest master and changes nothing).
   - Log: `journalctl -u blinky-deploy`.
   - Never restart the server against the dev clone. To try a branch, run it on another port from `~/blinky_time`.
4. **USB speaker as the default ALSA card.** The server's player (`testing/alsa_play.py`, run by `audio_player.py`) writes to `plughw` on the default card and measures when the first sample reached the DAC (see "Audio start" above). Its ffplay fallback uses default ALSA routing (dmix), not `AUDIODEV=hw:N,0`. Pi OS Lite has no PipeWire, so without this both play to HDMI. Put the card's name (from `aplay -l`, the word after `card N:`) in `/etc/asound.conf` or the server user's `~/.asoundrc`, by name and with the `!` override (USB card numbers can change between boots, and a plain `defaults.pcm.card <name>` is rejected as "card is not a string"):
   ```
   defaults.pcm.!card Pebbles
   defaults.ctl.!card Pebbles
   ```
   Check with `ffplay -nodisp -autoexit <track>.mp3`. `BLINKY_AUDIO_PCM` in the server's environment names another PCM for the player.
   Then set its level ("Playback level"): `amixer sset PCM -- -32dB && sudo alsactl store`.
5. **Enroll a chip** on the box: its entry in `~/.config/blinky/devices/` and its USB serial (the ESP32-S3's MAC) in `box_chips.json` there, never in this repo. The chip in the Debug Mate also goes in `swd_chips.json` (the SWD tier of "Recovery chain"). The server configures it when it connects (see "Chip config from the box's entries"). The grid's chip takes `testbox_grid.json` (brightness 0: see "LEDs: dark unless a test runs").

## Build service client

Dev builds come from the build service ([build-service/](../build-service/README.md), [DEV_LOOP.md](DEV_LOOP.md)). The box is a client, and its config is private and stays out of git: `~/.config/blinky/build.env` (mode 600), like `spark.env`.

```
BLINKY_BUILD_URL=http://<service address>:<port>
BLINKY_BUILD_TOKEN=<the token from 1Password>
```

The box checks every package with `blinky-server/hosttools/firmware_release.py verify-dev-package --sha SHA --dir DIR`, the same checks `download-staging` runs on a staging artifact. Unpushed work goes as a bundle against a pushed branch, from a commit, never a dirty tree: `dev.py` (see "Dev loop") makes it.

**Without the service** (not configured, or not answering: a connection error or a timeout, never an HTTP error), the PR queue and `dev.py` build a pushed commit on GitHub instead: blinky-firmware's `dev-build.yml`, dispatched with the box's `gh` login, whose artifact `dev-firmware-<sha>` the server downloads and verifies the same way (`firmware_release.py download-dev`). Build ids `gh-<sha>`. Design, trust and limits: [DEV_LOOP.md](DEV_LOOP.md), "GitHub fallback".

## Hardware checks

The box's hardware test has two tiers (owner, 2026-11-25):

1. **The hardware checks: simple yes/no checks that block.** Not quality checks. A PR staging → master must pass them, and a red commit must not reach the history, so they run on each PR head before it merges (`Hardware test (PR)`) and the staging runner only confirms them for the merged commit (`Hardware test (staging)`).
2. **The quality suite: scores, never blocking.** The staging suite (every edm/ track, music and beat pace) on the staging head after its checks pass.

The checks are one durable job, `test.hardware-checks` (`blinky-server/blinky_server/testing/hardware_checks.py`): the audio lock throughout, the chips lit only while it runs and dark after. Each check has a name, a yes/no and its evidence. **The phases run in order and the job stops at the first that fails**: a later phase depends on the earlier ones (no lights, and the camera can't judge anything after).

**Every chip of a run at once** (owner, 2026-11-28). The box has one set of speakers, so a stimulus plays once, and every chip's stream is captured while it plays (`capture` takes them all and drains them concurrently). The per-chip work runs concurrently too: the clock syncs and stream starts before a capture, the upload phase's stability wait, the interfaces phase's serial, stream, settings and BLE stack checks (the host BLE scans stay one at a time: one adapter). A chip that hangs holds the others only as long as its own timeouts. Flashing stays one chip at a time (each flash is a durable step, ordered for restart safety). Every chip counts (owner, 2026-11-28): the box's ESP32-S3 is judged like its nRF52840, in `Hardware test (PR)` and `(staging)` alike. One deploy flashes them, each with its own platform's image, and a chip whose flash fails is a failed `upload: flash` check naming its reason (a chip that comes back still on its old version is a rig error, as before); then every phase runs on all of them.

| Phase | Check | Yes when | Evidence |
|---|---|---|---|
| upload | flash | the build went through the deploy pipeline (`run_deploy`: verified package, single flash path, settings restore, post-deploy version assertion) | the version flashed |
| | version | `json info` reports the build's version | the version |
| | configured | configured as its board (device type), not safe mode | the device id |
| | stable | up 75 s (past the firmware's markStable at 60 s), no reboot since the flash | uptime, how long it was watched, `resetReason` |
| | info | `json info` has every field (`version`, `millis`, the audio counters, `fps`, `maxFrameMs`), `fps` ≥ 30, `mallocIsr` 0, its platform and LED count are the board's, `sn` is the chip's | fps, maxFrameMs, heap |
| lights | leds | `leds 40` applies (the runtime override, never saved) | the `leds` reply |
| | walk | the firmware's `testpattern` (blinky-firmware#53) lights each pixel alone while the camera watches through its board's saved region map (`regions-grid-1000us.npz` for the grid's chip, `regions-esp32-1000us.npz` for the ESP32-S3, in the camera's data dir): every pixel lights a region and every region is seen (a dead pixel or an unseen region fails it); a pixel lighting more than one region, or a region lit by two pixels, is light bleeding between regions as the camera sees it: reported, never a failure (owner, 2026-11-29) | pixels and regions seen; the dead, ambiguous, shared and unseen ones |
| audio | mic | the mic's raw level (`a.raw`) with the box speaker playing 3 s of noise is at least 4× its level in the 3 s of silence just before (medians), and the PDM is alive throughout | the two levels |
| | samples | no `audioOverruns` or `audioSamplesLost` growth while listening | the growth |
| response | one per feature | the feature responds to the stimulus (the table below) | the numbers behind it |
| interfaces | serial | 5 `json info` round trips, each answered | median round trip |
| | stream | `stream on` sends lines within 2 s; `stream off` stops them within 1 s | lines on, lines after off |
| | settings | `get` → `set` → `get` → set back → `get` of a runtime setting (`hueshift`); never saved | the values read back |
| | ble stack | the chip's `ble` report: advertising, its fleet scanner active (nRF52840) | what it reports |
| | ble scan | a host BLE scan (scan only: the server runs `--no-ble`, nothing connects or pairs) sees the chip's address | not applicable on this box: it has no Bluetooth adapter (`setup.sh`: `dtoverlay=disable-bt`) |
| | no reboot | no reset across the checks | uptime |
| | alerts | no firmware `[ASSERT]`/`[FALLBACK]` line since the flash | the lines |

Which checks a chip gets is its board's entry (`BOARDS` in `hardware_checks.py`): `testbox_grid` (nRF52840, 64 LEDs, the grid's region map, the BLE stack report: NUS advertising and the fleet scanner) and `testbox_esp32` (ESP32-S3, 64 LEDs, its own grid's region map; the BLE stack report: its NUS state, the only BLE it has since blinky-firmware#110; "ESP32-S3 flash and recovery"). A chip's board is its entry in `box_chips.json`, or the device type it reports if it isn't enrolled: after an entry is renamed, the chip reports its old id until a reboot applies the new one. The firmware's IMU is a stub (`IMU_ENABLED` off), so there is no IMU check; the mic's power shows as the PDM's `alive` in the audio check.

**The camera here is a gate, once.** The owner made "do the LEDs work" a blocking yes/no, and only the camera can see it. The camera's timing and quality reviews stay secondary and never gate (`TEST_BOX_CAMERA_HARNESS_PLAN.md`). The lights check drives the chip over its serial connection and the camera through a worker on the system Python (`scripts/testbox/camera/camera_lights.py`, one JSON line each way: the server's venv has no picamera2).

### The response stimulus and its rules

A deterministic synthetic WAV (`testing/stimulus.py`, written once per content hash under the server's data dir; the standard library only, the server's venv has no numpy), 60 s at 22.05 kHz, sections separated by 3 s of silence:

| Section | Time | Content |
|---|---|---|
| silence | 0-2 s | |
| kick | 2-10 s | 16 kicks at 120 BPM: a sine swept 180 → 55 Hz, decay 180 ms |
| snare | 13-21 s | 16 snares at 120 BPM: noise band-passed at 3 kHz plus a 190 Hz body, decay 70 ms |
| hat | 24-30 s | 24 hats, 8ths at 120 BPM: noise high-passed at 6 kHz, decay 20 ms |
| groove | 33-57 s | 120 BPM: a kick every beat, snares on 2 and 4, hats on 8ths: long enough for the tempo and the PLP phase to lock |

The stream is captured (debug + fast, and the detection events) on the host clock through the firmware clock (`_sync_clock`). The rig's lag (ffplay's start to the sound at the mic, 0.24-0.53 s) is found as the scorer finds it: the lag where the most kick and snare hits have a detection within 40 ms (the middle of the plateau). Every rule then compares a feature **at the hits** (−20 to +120 ms) with **between the hits** (half a period later), never with silence: the box's chip detects about 3.5 onsets/s in the room's silence, so silence is no baseline. The firmware has no per-drum detector; the kick, snare and hat bands show in the spectral shape.

| Feature | Stream field | Rule (loose: is it alive and wired, not accuracy) | Measured 2026-11-25 (b211-dev), at hits vs between |
|---|---|---|---|
| onsets | TRANSIENT events | a detection at ≥ 60% of kick hits and of snare hits, and 20 points more at the hits than between them, pooled over both (a kick's tail still sounds half a beat on, and the chip detects in it: 56% and 94% between kicks in two runs) | kick 94% vs 56%, snare 100% vs 12%; pooled 97% vs 34% |
| activation | `m.nn` | ×1.3 at kick and snare hits | 0.15 vs 0.09, 0.16 vs 0.05 |
| pulse | `m.p` | +0.1 at kick and snare hits | 0.47 vs 0.31, 0.54 vs 0.15 |
| level | `a.l` | +0.1 at kick and snare hits | 0.68 vs 0.02, 0.43 vs 0.01 |
| energy | `m.e` | +0.05 at kick and snare hits | 0.58 vs 0.30, 0.49 vs 0.30 |
| flux | `m.rflux` | ×3 at kick and snare hits | 0.71 vs 0.02, 0.17 vs 0.002 |
| hfc | `m.hfc` | ×3 at snare and hat hits ("between" ends 40 ms, the lag's tolerance, before the next hit) | 125 vs 0.09, 2.6 vs 0.04 |
| centroid | `m.cent` | at snares and at hats ≥ 2× at kicks | kicks 5, snares 31, hats 45 |
| rolloff | `m.roll` | at hats ≥ 2× at kicks, +1 | kicks 1.3, hats 37 |
| tempo | `m.bpm` | median over the groove's last 12 s within 6% of 120 BPM, or of 60 or 240 | 119.9 |
| period | `m.per` | the ACF period (62.5 Hz frames) within 8% of 120 BPM, or of 60 or 240 | 31 frames (121 BPM) |
| rhythm | `m.str`, `m.a` | strength ≥ 0.5 and active half the groove's last 12 s | 0.89, 100% |
| periodicity | `m.conf` | ≥ 0.5 over the groove's last 12 s | 0.89 |
| phase | `m.ph` | at the groove's late kicks the PLP phase sits at one value (circular concentration ≥ 0.6), and it wraps once per beat of the reported tempo (±25%) | 1.00; 2.00 wraps/s for 2.00 beats/s |
| beats | `m.q` | beat events at the reported tempo's rate (±25%) | 24 in 12 s |
| plp pulse | `m.pp` | +0.05 at the groove's late kicks | 0.26 vs 0.002 |
| density | `m.od` | within 0.5-2× the groove's detection rate | 4.2/s for 4.1/s |
| render | `v.act` | the rendered frame changes ×1.1 more at kick and snare hits (the LEDs follow) | 0.067 vs 0.047 |
| rhythm signals | `m.lp`, `lsup`, `agr`, `agl`, `rp`, `rn`, `fpk`, `tq` | blinky-firmware's coupled-rhythm signals (reported only; its plan's L6): every line carries the eight keys (null until measured; ≥ 95% of lines), every value in its range (shares and probabilities in [0, 1], `rp` ≤ 1, `rn` in [0, 200], `fpk` in [0, 1], `lp` a positive period), each measured on ≥ 50% of the groove's last 12 s, and the lock `lp` within 8% of a beat multiple (×½, 1, 2, 4) | (new 2026-12-04) |

**The shadow record** (blinky-firmware plan 5.3i, Part C): on firmware whose `json info` reports `plShadow`, the response phase runs with `set plshadow 1` and turns it off after. The stream then carries, beside each cycle record `plr`, its shadow `pls`: every expert's prediction and the lock's target events. The rhythm signals check adds the shadows. Each must sit on a line with its record, carry the record's cycle, frame and period, and hold well-formed masks and events. The record's own bins must be its variant's expert's. Once the first shadow has come, every record after it needs one. The strict rules read a window taken at the stream's end with the shadow still on, and the chip's meta keeps the pattern lock stage's µs then (`pattern_lock_stage`: `json info` `rsStageUs`, `rsStageMaxUs` and `rsStageCleanUs` at index 7, and `plsBytes`).

The capture is kept (`hardware-checks/<job>/response.json` in the server's data dir) for a look at a failure.

### A rig error is not a firmware failure

The camera unavailable, the region map missing or not fitting (the frame brightens with every LED on but the regions don't), the speaker or ffplay failing, the build service or a package download failing (anything before the flash), a flash that never took (the chip still on its old version), the job itself crashing: the job ends with `rig_error` set and no verdict. A preflight checks the camera and the speaker before anything is flashed. The runners keep the commit `pending` "rig error: …, retrying" (never red) and try again: the next pass first, then backing off, doubling up to 30 min (`staging.rig_backoff`), so a broken rig isn't flashed every pass. A chip that stops answering or disconnects in any phase is judged a firmware failure, a "chip answers" no for that phase on the chip that stopped (the other chips get n/a: the phase stopped before judging them; an error raised outside any one chip's commands is a no for every chip, marked "not attributed"), never a rig error (a crash is the likely cause): the runners would otherwise retry a crashing build for good. `pr_queue.py --retest PR` and `staging.py --retest` re-queue a head, for a flake that ended in a verdict.

### Strict rules (three block, the rest warn)

The release gate's limits: longest frame ≤ 50 ms, fps ≥ 60 and no overrun growth, which **block** since 2026-11-26 (a failure is a red `Hardware test`); beat pace, music level and onsets, stream lines dropped, and the chip's detection latency (scored runs only; "Audio start"), which still warn ([DEV_LOOP.md](DEV_LOOP.md), "Strict rules"). Every `json info` read the phases make is kept as a loop window, and the rules are judged over them at the end. A warning rule shows in a report section and as "· N strict warnings" on a passing status, never red, until the owner switches it to **block** in `testing/strict_rules.py`, after the readiness tracker shows it passing on 5 builds in a row (the staging report says so and the staging runner opens one blinky_time issue). No window is excluded: since blinky-firmware#49 a settings save doesn't stall the loop. A blocking rule with nothing to judge (the firmware's `json info` stopped reporting `maxFrameMs`, `fps` or `audioOverruns`) is a failing check too, never a silent pass.

### Reports

One comment per head, updated in place: the hardware checks first (the verdict, each phase with its time, the table, the strict rules), then the quality section labelled non-blocking. On a PR head the quality section says the staging suite scores it after merge; on a staging head it fills in when the quality suite ends.

## Staging runner

`blinky-staging.timer` runs `scripts/testbox/staging.py` every 2 minutes from the deploy worktree. For the newest commit on blinky-firmware's `staging`:

- **No change under the firmware's paths, or the same firmware image** (fingerprint) as master's: `success` "hardware test skipped", promoted.
- **Its tree is a PR head's that passed the hardware checks** (the PR that merged it, squash-merged and up to date, so the trees are identical): `Hardware test (staging)` `success` "hardware checks passed before merge as PR #N head <sha8> (same tree)", without a run.
- **Otherwise** (a fork PR's merge, a head nobody checked): the hardware checks on it (`POST /api/test/hardware-checks`, source `staging`), one run on every enrolled, connected, configured chip, the nRF52840 and the ESP32-S3 alike, all judged ("Hardware checks"). A failure on any chip posts `failure`, a rig error stays `pending`. A test chip that can't take the run (enrolled in `box_chips.json` and not seen, not connected or unconfigured) holds it: `pending` "waiting for <entry> (<platform>, <state>) to connect" for 2 minutes (the server's own wait for a run's devices), then `failure` "test chip not connected after N min, not tested: ...", in the status and the report comment. A run never goes ahead on the other chip alone. While the box is busy (`GET /api/box/mode` `busy`: a job that flashes the chips runs, and a chip mid-flash isn't connected) a missing chip isn't counted and nothing is submitted. The PR runner does the same on a PR head. Once the chip is back, `--retest`. A head confirmed from its PR head was tested on both chips there (the PR runner tests both).
- **On a pass** (either way) it opens the staging → master PR and turns on its auto-merge, pinned to that commit. `Hardware test (staging)` is what blinky-firmware's master ruleset requires: every staging commit gets it, and with the checks run before merge nothing red lands from a post-merge run.
- **Then the quality suite** (`POST /api/test/staging`, `blinky_server/testing/staging.py`), non-blocking, on the nRF52840 only (`QUALITY_PLATFORMS`: its scores and the stable proposals compare with the stable release's; b247 is the first stable with an ESP32-S3 image, and the suite isn't widened to the S3 yet): it deploys the staging build, reads 5 min of health (no reboot, every loop window from the deploy on), plays every edm/ track once for validation and the music/beat-pace checks, then checks the version, no reboot and no firmware `[ASSERT]`/`[FALLBACK]`, and judges the strict rules over all of it (release_gate's fps floor, longest frame, overrun growth, music and beat pace; no window excluded). A blocking rule that fails here doesn't change the status either; its description says so ("· fps fails (blocking)"). After it, the runner reports each strict rule's readiness and opens a "Ready to enable strict rule: X" issue for a rule that is ready. It reports in the head's comment and in the score record (`staging-scores.jsonl` in the server's data dir: one line per run, with the job's id, the build, the version, the corpus pin, the setup, the run's health, and each track's drum scores with the scorer's `lagSource`/`lagAmbiguous`, its octave-tolerant tempo error and its repS, label-free, against the corpus's repetition maps: [DEV_LOOP.md](DEV_LOOP.md), "repS"), and posts `Quality suite (staging)`, **always `success`**, with a short score summary. It waits for queue mode and yields to any ready PR head (blocking checks first).

**Stable proposals** (`scripts/testbox/proposals.py`; [DEV_LOOP.md](DEV_LOOP.md), "Stable candidates from scores"). When the runner has nothing of its own to run, it compares blinky-firmware's newest release candidate with the stable release on the quality suite's scores (drum F, kick and snare recall, on-drum, repS, tempo), each judged beyond the box's measured run-to-run noise, and keeps ONE blinky_time issue, "Propose bN for stable", per leading candidate, updated in place; a newer candidate's proposal closes the older one. A candidate with a non-success `Hardware test (staging)`, a reboot or a failing blocking strict rule is never proposed. The scores it lacks it gets by running the quality suite itself, last in line (queue mode, nothing of the PR queue waiting, never preempting): on the candidate's staging commit, or on the stable release (`POST /api/test/staging` with `release`: the stable path, settings on the box's chips only, never counted for the strict rules' readiness), and on the stable once more while the noise is unmeasured; at most 3 stable runs per corpus pin. The owner decides; the box never promotes. `proposals.py` prints the comparison (read-only), `--status` its state (`proposal` in the runner's state).

`staging.py --status` prints the state, `--retest` checks the head again, `--dry-run` prints what a pass would post without posting or submitting anything. Log: `journalctl -u blinky-staging`. The release flow around it is in blinky-firmware's [RELEASE_PROCESS.md](https://github.com/Jdubz/blinky-firmware/blob/master/docs/RELEASE_PROCESS.md).

blinky-firmware's `tools/deploy_local.py` and `tools/release_gate.py` (and `devices/test_devices.json`) live in blinky-firmware and run against a chip on the machine's own USB. On the box blinky-server owns the chip's port, so the hardware checks and the quality suite are how the box tests firmware.

## PR hardware queue

`blinky-pr-queue.timer` runs `scripts/testbox/pr_queue.py` every 2 minutes from the deploy worktree, next to the staging runner and sharing its helpers. It runs the hardware checks on each firmware PR to blinky-firmware's `staging` before it merges, and posts the commit status `Hardware test (PR)` on the PR's head (design: [DEV_LOOP.md](DEV_LOOP.md), "PR hardware queue"). Each pass takes the open PRs to `staging`:

- **Drafts** are ignored.
- **Fork PRs** (the head repo isn't `Jdubz/blinky-firmware`) are never built or tested on the box (DEV_LOOP.md, "Trust"). They get `success`, "fork PR: not hardware-tested before merge; the staging suite tests it after merge", so a required status can't block them forever. The staging runner checks their merged commit.
- **PRs with no change under the firmware's paths** (`tools/firmware_paths.json` at the head, against the merge-base with `staging`) get `success`, "no firmware change: hardware test skipped".
- **PRs whose firmware images (every target's: the nRF52840's and the ESP32-S3's, the combined `Firmware fingerprint`) are byte-identical to their merge base's, when that base already passed** get `success`, "firmware images identical to merge base <sha12>, whose staging hardware test passed: hardware test skipped" (or "which master was merged from"). The verdict comes from blinky-firmware's PR job "Compare the firmware images with base" (`firmware-identical.yml`: a fingerprint build of every target at the head and the merge base, compared byte for byte), posted as the status `Firmware image vs base` with IDENTICAL, CHANGED or UNKNOWN in its description. The per-target fingerprints say which image changed and are information only. That status is informational, never a gate: it is always a success, and IDENTICAL only means this runner skips the PR's hardware test. The base passed when its newest `Hardware test (staging)` is a success, or master was last merged from it. A change under the path list's `unfingerprinted` paths (the bootloader, the OTA signing tools) is tested whatever the image. The status comes a few minutes after the push, usually after the head is queued or running, so a queued head is looked at again each pass, and a running one too (its checks are cancelled when the status turns up IDENTICAL; checks that had already ended keep their verdict). A changed image is expected to have parity or better, so it gets the checks, on both chips.
- **Everything else is queued:** the newest head of each PR, oldest PR first. A head superseded while it waits or runs drops out (a running test is cancelled), is marked `success` "superseded by <sha8> before its hardware test", and its successor keeps its place in the queue.

In queue mode each queued head is built on the build service by sha (a branch of the repo, so the service's trust check passes; a failed build posts `failure` and the log's tail in the PR comment), or on GitHub when the service is unreachable or unconfigured (blinky-firmware's `dev-build.yml`; the statuses and the report say "built on GitHub: build service unreachable"; a build the service failed or refused is never sent there; DEV_LOOP.md, "GitHub fallback"), then the oldest PR's built head goes to the box (`POST /api/test/hardware-checks`, source `dev_build`, or `gh_dev_build` with the sha for a GitHub build): the hardware checks above, the deploy being the build's dev package through the same verified `run_deploy` path as `/api/dev/deploy` (test chips only, stored non-stable, the API key, never `X-Deploy-Tool`), refused until each chip has run 60 s since its last reset.

The result on the head: `success` "hardware checks passed: …" if every check passes, `failure` naming the first failing check, or on a rig error `pending` "rig error: …, retrying" (never red for a rig fault: retried, backing off). One comment per tested head, headed `## Hardware test (PR) — <sha>` and updated in place. Scores are not in the blocking status any more: the staging quality suite scores the merged commit.

- **Dev mode:** nothing is submitted, builds included. Each queued head gets the pending status `queued: box in dev mode since HH:MM (N waiting)`, posted only when the text changes, and the queue shows in `dev.py status`, `GET /api/box/mode` and the metrics. `dev.py mode dev --preempt` cancels running hardware checks too; their head goes back in the queue and is checked again in queue mode.
- **Sharing the box with the staging runner:** the server runs one hardware test at a time (a busy box answers 409, and the runner tries again next pass). Each runner reports its own waiting items, ready ones marked `ready`, and yields to the other's ready item that has waited longer, while the other is still reporting (a stopped runner never blocks one that runs). A head backing off after a rig error isn't reported ready.
- **Closed or merged PRs:** dropped from the queue; running checks are cancelled (`DELETE /api/test/hardware-checks/{id}`); nothing more is posted.
- `pr_queue.py --retest PR` queues the PR's head again (a flake that ended in a verdict). State: `pr_queue.py --status` (`~/.local/share/blinky-server/pr-queue.json`); log: `journalctl -u blinky-pr-queue`. Config: `build.env` ("Build service client" above); without it, heads are built on GitHub.
- **Required:** `Hardware test (PR)` is a required status on blinky-firmware's `staging` ruleset (since 2026-11-26). Fork PRs, firmware-neutral PRs and PRs whose firmware images are identical to a passed base get a `success` without a run, so they still merge; drafts get nothing until they're ready.

## The PRs' heavy test job on the build host

`blinky-pr-checks.timer` runs `scripts/testbox/pr_checks.py` every 30 seconds from the deploy worktree. It answers GitHub's requests to run a firmware PR's `Tracker Harness` job on the build service and posts the verdict as the status `Tracker Harness (build service)` on the PR's head (design and trust: [DEV_LOOP.md](DEV_LOOP.md), "Phase 3"). The box only passes the request on: the tests run on the build host, in the sandbox the builds have.

- Only an open PR from a branch of the repo, and only when GitHub's job has asked. Fork PRs and drafts are never sent.
- Anything that isn't a verdict is the status `error`, and GitHub's job runs the tests itself.
- To run it again: "Re-run all jobs" on the PR's GitHub run.
- State: `~/.local/share/blinky-server/pr-checks.json`; log: `journalctl -u blinky-pr-checks`. Config: `build.env`, as the PR queue.

## Pattern lock measurement

The pattern lock signal (blinky-firmware plan 4.27, #443) is judged on the real chips: "the local test doesn't measure the true success of the algorithm. only the real chip does that" (owner, 2026-12-09). The host harness only screens. `POST /api/test/pattern-lock {sha, device_ids, track_dir}` (API key, `--staging` only; `blinky_server/testing/pattern_lock.py`) measures it. One durable job:

- **What it plays:** every complete human drum review (`drums_human/*.drums.json` with `complete: true`) under each variant of the signal (`variants`, default 0–3: K, K_freeze, K_hold, K_snare, set with the firmware's runtime `set plvariant N`; 0–7: 6 is K_mem, 7 K_q), `runs` times (default 2), on every chip at once.
- **K_mem's bias:** with variant 6, `mem_biases` (e.g. `[7, 0]`, each 0–16; default the firmware's 7) gives K_mem one row per certainty bias, set with `set plmembias b`. A row is one more variant to the order and the check below: each chip must report both `plVariant` and `plMemBias`, and a firmware without the setting fails the unit. The bias is in the unit, the asset's name (`…-v6b7-r1.json.gz`) and the bundle's meta (`mem_bias`).
- **Configs instead of variants** (coupled rhythm plan part C: the full system and its leave-one-outs): `configs: [{"name": "full", "settings": {"plvariant": 5, "verifiervote": 2}}, {"name": "no-vv", "settings": {"plvariant": 5}}]` gives one row per config, its settings sent as `set <name> <value>` after the session's `restore_runtime_settings`, as the variant is (`{}` is a row at the firmware's defaults). It replaces `variants` and `mem_biases` (giving either with it is refused).
  - **Refused by the request (422):** an empty list, more than 32 configs or 16 settings in one, a config name outside `[A-Za-z0-9][A-Za-z0-9_.-]{0,31}` or used twice (case ignored), a setting name that isn't a registry name (`[a-z][a-z0-9_]{0,30}`) or that could name the device or its id, networking, the bootloader, flash or the LEDs (`pattern_lock.refused_setting`), a value that isn't a number or a bool, or a float with more than 6 decimals.
  - **Refused by the chips (the job ends with an error before anything is set):** each config unit, on the build measured, resets every chip and reads its registry (`json settings`), then refuses a setting the build doesn't know, one outside the audio pipeline's categories (`tracker`, `audio`, `slots`), or a value of the wrong type or outside the setting's range (the firmware would clamp it silently). The job never sends `save`: `set` changes RAM only.
  - **Checked:** after the setup every chip's `get <name>` must read each value back (sent again twice, then the job fails; a `plvariant` also in `json info`, as above), and after the run's `restore_runtime_settings` each setting must read its default again (the restore sent again, then the job fails: a leftover would change the next row).
  - **Named everywhere:** the unit (`config`, `settings`), the raw captures (`test-raw/<job id>/<track>-<n>-<config>-<chip>.json`), the asset (`NNN-<track>-<config>-rR.json.gz`) and the bundle's meta (`config`, `settings`).
  - **Scored per row:** each unit's `scores` gives per chip the C++ scorer's `drumF` and `detection_latency` (offset from the rig's calibration, whether it counts and why not: `testing/detection_latency.py`); the result's `rows` gives per config and chip every run's `drumF`, their mean and the median latency of the runs that count.
- **The shadow record:** `"shadow": true` adds `set plshadow 1` to every run's session (blinky-firmware plan 5.3i). Each chip must then report `plShadow` 1 beside `plVariant`, and a firmware without the setting fails the unit. Every capture's `music` then carries `pls` beside `plr`, and the bundle's meta says `shadow`. With `configs`, `plshadow: true` joins each config's settings, checked, read back and restored like the rest. The C++ replay scores it: `chip_pl --shadow`.
- **A run** goes from the track's manifest seek offset to the end of the track, and is at least 90 s long (`min_s`): where less is left after the seek, the start moves back. That is 1856 s of audio per pass on the 18 reviews of 2026-12-09.
- **Each run is its own unit:** a test session (`restore_runtime_settings`, `set plvariant N`, streaming, the chips lit only for the run), a check that every chip's `json info` reports that `plVariant` (the firmware applies the variant at its next cycle report, so a chip that doesn't is sent it again and read every 0.5 s for up to 8 s, with one more set halfway; the unit records the sets sent again in `variant_retries`, and a chip still off fails the job), then `restore_runtime_settings` again.
- **Order:** pass-major (every track and variant once, then again), with the variants rotated per track.
- **The firmware:** the staging build of `sha` on every chip, or with `"source": "gh_dev_build"` a branch commit's `dev-build.yml` build (dispatch that workflow first), to measure a change before it merges. It is deployed before the first run, and again whenever a chip runs anything else (the PR queue flashes PR heads between runs). The 60 s between resets is kept.
- **Sharing the box:** before each run the job yields, checking again every minute in a durable sleep. It yields to:
  - dev mode;
  - an unfinished hardware test, staging suite, dev run or deploy;
  - a runner's waiting item that is ready;
  - any item of the staging runner (its quality suite and the stable proposals' runs).

  A runner's item waits at most for the run in flight: one track, up to about 4.5 min with setup.
- **Runtime:** about 4.1 h of audio for 4 variants × 2 runs, plus about 20 s of setup and syncs per run (144 runs), so about 5 h without yields.
- **Where the captures go:** each run's raw captures (which carry every "m" object: `music`, "Recorded" above) go, as one gzipped JSON per run, to the prerelease `chip-pl-<job id>` of this repository. Chip ids are replaced by platforms there, for blinky-firmware's C++ scorer.
  - A failed upload is logged and recorded in the job's result, never a failed job. The captures stay in `test-raw/<job id>/` for a month, one file per unit and chip (`<track>-<n>-<chip>.json`, a config row's `<track>-<n>-<config>-<chip>.json`, n the asset's NNN), listed in the unit's `raw`.

## What the chips hear

`POST /api/test/capture-pcm {sha, device_ids, track_dir}` (API key, `--staging` only; `blinky_server/testing/pcm_capture.py`) plays each complete review once and saves each chip's raw mic samples, so blinky-firmware's host harness can be run on what the chips hear instead of the clean files. The firmware needs `stream pcm`. Windows, firmware and turn-taking are the pattern lock measurement's, above.

- **Files:** a 16 kHz mono WAV and a JSON per track and chip, in the server's data dir under `pcm/<job id>/`. About 60 MB a chip for the 18 reviews. Delete them when the study is done.
- **Never published:** a room microphone records whoever is in the room. Don't attach them to a release, a PR or a CI run.
- **Losses** are counted from the sample index each line carries (`lost`, `gaps`), and filled with silence so the rest stays in time. A capture with any is reported, not hidden: leave it out or record it again.

## Dev loop

A firmware change can be built, flashed to the box's test chip and checked in a few minutes, before any push or CI (design: [DEV_LOOP.md](DEV_LOOP.md)). From a blinky-firmware checkout on the box (or `--repo PATH`):

```
python3 ~/blinky-deploy/scripts/testbox/dev.py try [REF] [--hw] [--tracks a,b] [--health MIN] [--pace] [--camera] [--wip]
python3 ~/blinky-deploy/scripts/testbox/dev.py status          # mode, what waits behind it, the chips
python3 ~/blinky-deploy/scripts/testbox/dev.py mode queue      # leave dev mode: the hardware runners carry on
python3 ~/blinky-deploy/scripts/testbox/dev.py mode dev [--note TEXT] [--preempt]
python3 ~/blinky-deploy/scripts/testbox/dev.py build [REF] [--wip]
python3 ~/blinky-deploy/scripts/testbox/dev.py flash BUILD_ID
python3 ~/blinky-deploy/scripts/testbox/dev.py test info health=2 validate=techno-machine-drum pace "cmd=set odfgate 0.3"
python3 ~/blinky-deploy/scripts/testbox/dev.py test --hw [--phases upload,lights] [--expect VERSION] [--regions MAP] [--lights-brightness N]
```

- **`try` is the one command.** It switches the box to dev mode if it isn't (and says so), builds the commit on the build service (on GitHub when the service is unreachable or unconfigured: a pushed commit only, and it says so), flashes it, runs the info check plus the ones asked for, and prints the version, the flash result, each check and the `json info` timers. `--hw` runs the hardware checks (above) after the flash, against the flashed version: what the PR queue will run on the head.
- **`test --hw`** runs the hardware checks on the chip as it is (no flash; `--expect` names the version it must run). `--phases` runs a prefix of them; `--regions` names another region map (a missing one shows a rig error); `--lights-brightness 0` shows the lights check failing (runtime only, `leds config` after). In `test`/`try` runs, no reboot, the end-of-run asserts (no `[ASSERT]`/`[FALLBACK]`) and the blocking strict rules pass or fail; the other strict rules warn; scores are reported, never gating. `dev.py status` shows each strict rule's streak. `--camera` then runs `camera_review.py` on the tracks.
- **No push needed.** An unpushed commit goes to the build service as a git bundle on its merge-base with `origin/staging` (then `origin/master`). A dirty tree is refused unless `--wip`, which builds the working tree as a throwaway commit at `refs/dev/wip` without touching your branch, index or stash.
- **Dev mode has no expiry.** While the box is in it, the hardware runners (staging and the PR queue) hold their heads with a pending status (`queued: box in dev mode since HH:MM (N waiting)`), and the wait shows in `dev.py status`, `GET /api/box/mode` and the metrics `blinky_box_mode`, `blinky_hw_queue_depth` and `blinky_hw_queue_oldest_seconds`. Switching to dev while a hardware test (hardware checks or the staging quality suite) runs waits for it; `--preempt` cancels it, and its runner tests that head again in queue mode. Switch back with `dev.py mode queue` when done.
- **Server side:** `GET`/`PUT /api/box/mode`; `POST /api/dev/hardware-checks {device_ids, phases?, expected_version?, regions?, lights_brightness?}`; `POST /api/dev/deploy {build_id | sha, device_ids}` (the staging deploy pipeline with the build service's package, or with `sha` the commit's GitHub dev build, verified like a staging artifact: test chips only, stored non-stable) and `POST /api/dev/run {device_ids, checks}` (`info`, `health`, `validate`, `pace`, `commands`, in order, in one test session), both 409 outside dev mode. Each chip keeps the firmware's 60 s between resets: every route that flashes it (a dev deploy, the hardware checks, the staging suite, a staging deploy) is refused with 409 and Retry-After until it has run 60 s; `dev.py` waits that out once, the runners try again next pass.
- **Config:** `~/.config/blinky/build.env` ("Build service client" above); the server and `dev.py` both read it, the environment overriding it. Without it, `dev.py` builds on GitHub, and a dev deploy by `build_id` answers 503 (by `sha`, a GitHub build, it needs none).

## Memory and logs

The box has 8 GB and 2 GB of zram swap, shared by blinky-server and the Claude sessions. On 2026-12-10 the hardware watchdog reset it 140 units into a pattern lock measurement: blinky-server held 1.9 GB, swap was full, and the journal (in RAM then) went with the reset. Each status poll of the running job (`GET /api/test/jobs/{id}`) read back and parsed every finished unit's raw captures, ~5 MB a unit, on the event loop. A finished validation job's status still inlines its captures (the camera review reads them); every other job's names their files (`raw_capture_path`), and `tests/test_job_memory.py` holds a poll's memory flat across units.

- **Server cap:** `blinky-server.service.in` sets `MemoryHigh=768M`, `MemoryMax=1G` and `MemorySwapMax=256M`. The server's working set is ~130 MB idle and under 400 MB at a unit's peak. At the cap the kernel kills only the server, systemd restarts it, and durable jobs resume from their last finished step. **Inert until the kernel's memory controller is on:** Raspberry Pi OS boots with `cgroup_disable=memory`, so this needs `cgroup_enable=memory` in `/boot/firmware/cmdline.txt` and a reboot (an owner decision; `systemctl show blinky-server -p MemoryCurrent` says `[not set]` until then).
- **Per-process metrics:** Alloy's process exporter (`alloy/testbox.alloy`, `job="process"`) ships `namedprocess_namegroup_memory_bytes{memtype="resident"|"swapped"}`, `namedprocess_namegroup_cpu_seconds_total` and `namedprocess_namegroup_num_procs` in six groups: `blinky-server`, `audio-player` (ffplay, `alsa_play.py`), `alloy`, `claude` (Claude Code's node processes), `git` (git, gh) and `other`. blinky-server's own `process_resident_memory_bytes` and `python_gc_*` are in `job="blinky-server"`.
- **Persistent journal:** `journald-persistent.conf`, installed by setup.sh as `/etc/systemd/journald.conf.d/90-blinky-persistent.conf`: `/var/log/journal`, 256 MB at most, synced every 30 s, so a reset keeps the previous boot's log (`journalctl -b -1`).
- **Boot report:** `blinky-boot-report.service` (`boot_report.py`, a oneshot the deployer installs and enables for the boots after it) logs one line at every boot, in Loki as `{unit="blinky-boot-report.service"} | logfmt`: `kind` is `clean` (the previous boot's journal ends with journald stopping), `watchdog` (it doesn't, and the SoC's reset status `vcgencmd get_rsts` has a watchdog bit), `power-loss` (it doesn't, without one), or `unknown` (no journal of the previous boot). It also gives `rsts`, the device tree's `power_reset`, `vcgencmd get_throttled`, the previous boot's last entry and whether a shutdown began. A clean reboot resets through the watchdog too, so the journal decides "clean". There is no alert on any of this.

## After a power cut

The box comes back by itself and its jobs go on where they were (2026-12-26, after a power cut left the USB speaker off the bus for two hours).

- **The speaker.** After that cut the Pebbles never attached: the kernel logged no connect and no error on its port until it was unplugged and plugged back in. Everything else on USB came back, and the Pi's supply was fine (5 A, no over-current, no undervoltage). `blinky-speaker.service` (`speaker_power.py`) now does the replug in software. At boot, before blinky-server starts, it waits 20 s for the card `~/.asoundrc` names. If it's missing, it cuts the USB power for 10 s, then for 30 s.
- **All four USB ports lose power together** (the Pi 5 has one switch for them), so the hub and the chips drop off too. That is why it runs only before the server. `speaker_power.py --cycle` runs one cycle on the bench: stop blinky-server first. The log is `journalctl -u blinky-speaker`.
- **A job waits for the speaker.** A pattern-lock or PCM capture job that finds it missing says so in its progress, looks again every minute, and then plays the interrupted track again. The hardware checks and the staging suite end with a rig error, and their runners try again.
- **Captures are on disk before their step is recorded** (`paths.write_durable`), so a finished track's file can't come back empty.
- **The audio lock names its boot.** `/tmp` survives a reboot, and the server can come back with the pid its old lock names.
- **What this can't do:** the track that was playing is played again from its start. Only a UPS avoids that.

## Alerts

When the box, its runners or its chip break, an alert says so. The central LGTM stack evaluates them from what the box already ships (journal, node and systemd metrics, blinky-server's `/metrics`), so a dead box can't silence them. Firing alerts go through Alertmanager to the platform's triage agent, which files a GitHub issue (label `triage/auto`) in the private Josh-Wentworth/observability repo and closes it when the alert resolves. **Alerts arrive as GitHub notifications:** the issue is written by `github-actions[bot]` and mentions the owner, so GitHub notifies them like any other mention ("Participating"; by email if that's switched on in their GitHub notification settings). A re-firing alert reopens its issue with a new mention. If that workflow fails, triage still files the issue itself, marked as having notified nobody, and the `TriageNotifyFailed` alert says so. The rules are there too, group `blinky-testbox` in `prometheus/rules/alerts.yml` and `loki/rules/fake/log-alerts.yml` (the stack loads rules only from that repo), with a triage runbook per alert in `triage/runbooks/blinky-*.md`. Strict-rule warnings and quality scores are reports, never alerts.

Every alert files an issue and notifies the owner, so there are only six, each a state the owner has to act on now (owner, 2026-11-27: "only alerts that ACTUALLY need immediate attention or action"). Everything else (heat, under-voltage, a chip without config, a refused deploy head, label-reviewer traffic) is for the dashboards, the journal and `deploy.py --status`, not an alert.

| Alert | Fires when | Do |
|---|---|---|
| `BlinkyTestBoxOffline` | no node metrics from the box for 10 min | Power, network or Alloy. If its journal still reaches Loki, only Alloy's metrics pipeline is broken: `systemctl status alloy`. |
| `BlinkyServerDown` | blinky-server not answering `/metrics` for 10 min (a deploy's drain is ~5 min), or more than 3 automatic restarts (crash or watchdog) in an hour | `systemctl status blinky-server`, the traceback in `journalctl -u blinky-server`, `deploy.py --status`. |
| `BlinkyBoxNotTesting` | per runner (`deploy`, `staging`, `pr-queue`): no successful pass for 45 min (muted while the server is down), or its timer stopped, disabled or not triggered for an hour. PRs need `Hardware test (PR)` to merge, so this blocks work | `journalctl -u blinky-<runner> -n 50` names the error; `systemctl list-timers --all 'blinky-*'`, `sudo systemctl enable --now blinky-<runner>.timer`. |
| `BlinkyTestChipDown` | a chip connected in the last 7 days not connected for 45 min, so the box's own recovery failed; the summary names its state (`dfu_recovery`, `error`, `disconnected`, or gone) | The USB auto-recovery had its chance (the nRF52840: the 120 s park, the 30-min guard; the ESP32-S3: only once a stable deploy to it has armed it, b247 being the first stable with its image). `dev.py status` (it lists the box's chips), then the recovery chain above: the nRF52840's SWD restore, then both hub ports; the ESP32-S3 is re-flashed over USB through the server ("ESP32-S3 flash and recovery"). Both chips' checks count: while a chip is down, the PR and staging runs fail naming it ("Staging runner"), and `--retest` once it is back. |
| `BlinkyHardwareCheckRigError` | 6 rig errors in a row on one head (about an hour of the backoff); rig faults stay pending, never red | The runner's log names the fault (camera, speaker, build service, flash); then `--retest`. |
| `BlinkyLabelsDown` | the public label reviewer logged nothing, not even its healthcheck, for 15 min | Its container's status and logs; redeploy with `deploy/build-host/labels/deploy.sh`. |

**The box also watches the alerting host from outside** (`scripts/testbox/fleetwatch.py`, `blinky-fleetwatch.timer`, every 2 min). Every alert above is evaluated on that host, and it can't report its own outage. So the box checks two things: that the host is online on the tailnet, and that its health URLs answer. After 3 failed passes in a row (6 min) it sends one `repository_dispatch` to the observability repo's notify workflow, which files `ObservabilityHostUnreachable/fleetwatch` as `github-actions[bot]` mentioning the owner, the same email path as every other alert. When the host is back it comments on that issue. If the box itself is off the tailnet it files nothing: the host alerts on the box going quiet. Its targets are private config, `~/.config/blinky/fleetwatch.env` (`FLEETWATCH_NODE`, `FLEETWATCH_URLS`, `FLEETWATCH_REPO`), and it uses the box user's `gh` login. The observability stack watches every other server's tailnet link itself (`TailnetServerOffline`, after 2026-11-30, when the Spark's node key expired and it was dark for 2 h unnoticed).

The stack's shared `DiskFillingUp` (a filesystem under 10 % free for 10 min) covers the box too: `du -xh / | sort -h | tail`; captures and reports in the server's data dir.

Contracts with the rules, named in the code next to each: the `systemd` collector in `alloy/testbox.alloy` (`BlinkyBoxNotTesting` and the crash-loop half of `BlinkyServerDown` read it), and the runners' "rig error N in a row". Test an alert with the stack's harness (observability `test/fire-alerts.sh alert --name ... --label host=...`), never by breaking the box or the chip.

## Needed: per-server device ownership

`--no-ble` keeps the box from adopting production devices only by turning off a transport. The real requirement is that **every device belongs to exactly one server, and a server never touches a device it doesn't own**, whatever the transport or radio range. Proposed shape (to be designed here):

- **An ownership manifest per server** listing each owned device's ID, BLE MAC and USB serial.
- **Refuse what isn't listed.** No connecting to, adopting, commanding, auto-recovering or flashing a device outside the manifest; log every refusal. Unknown devices show as "foreign", read-only.
- **Check identity on connect.** `json info` `device.id` must match the manifest entry for that MAC/serial; a mismatch is a loud error.
- **One owner per device.** A check fails if a device is in both manifests, or a production device is in blinky-firmware's `devices/test_devices.json`.
- **Enrolling a chip** is an explicit, logged step, never something discovery does on its own.

BLE testing in the box waits on this.

## Open questions

- Should the box test BLE (fleet commands, BLE DFU)? It first needs per-server device ownership. Today the hardware checks read the chip's own BLE report and would scan for it (scan only) if the box had a Bluetooth adapter; it has none.

## Ideas (not decided)

Written before the box was built, without an owner request. None of this is a requirement; take any of it up only with the owner.

- **Trusting the box's numbers.** Checks that would let the staging suite gate on validation numbers: host timing (spread of the estimated audio latency over 20 plays of one track, no throttling, logged with `vcgencmd`); repeatability (same firmware and track, 5 runs, small onset-score spread); agreement with earlier bench results for the same build.
- **Acoustic isolation.** An enclosure would make runs independent of room noise. Size, materials and construction are open.
- **Speaker bass.** The Pebbles is small and ported; a sweep would show how well it reproduces kick fundamentals (~50 Hz).
- **Calibration gear.** A measurement mic and an SPL meter to set and record the playback level at the chip.
- **Grid data line.** A series resistor on the data line and a bulk capacitor at the grid's 5 V input are common WS2812 practice; a level shifter if flicker ever appears.
