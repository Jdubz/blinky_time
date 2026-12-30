# labels-service

The drum-label reviewer. The owner and helpers fix the corpus's kick and snare labels together, for the 18 `edm/` test tracks (blinky-corpus#4) and for the training songs, from the page at `https://blinky-time.joshwentworth.com/labels/`.

- There are no users, names, drafts, locks or Save button.
- **Each track has one shared set of labels.** Every edit saves by itself and appears on everyone else's page within a few seconds.
- **The labels reach blinky-corpus by themselves.** The corpus's scheduled workflow pulls them, checks their schema, and auto-merges them. The service holds no credential.
- The site serves the page, built from this directory. The service here is its API, deployed on the build host from `deploy/build-host/labels/`.

## How it works

- **`state.py`: the shared labels.** Each track has one state: hits with stable ids, reviewed ranges, reviewer notes, section markers, and a revision number.
  - The page sends edits as operations as they happen: `add`, `move`, `type`, `minor` and `del` on hit ids, `review` on a time range (the page marks the whole track at once), `note_add`, `note_edit` and `note_del` on note ids, and `section_add`, `section_move`, `section_type`, `section_del` on marker ids plus `sections_reviewed`. It debounces them by 1 s and sends the difference between what it shows and what the server has.
  - The server applies operations in order, one revision each.
  - Every page pulls the operations it hasn't seen yet every 3 s and merges them in.
  - Two people never overwrite each other: they change different hits, and on the same hit the later edit wins.
  - Undo only undoes your own edits: incoming edits are applied to the undo history too.
  - A track's state starts from its human file, or else from its best seed (`seeds.json` in the corpus, `tools/labels/seeds.json`).
- **Publishing: the corpus pulls; the service holds no credential.** `GET /api/export` lists every edited track whose labels differ from the corpus's `main`. It's `ready` once nobody has edited for 3 minutes, or 15 minutes after the first unpublished edit while people keep editing.
  - blinky-corpus's workflow `labels-sync.yml` runs on a schedule (every 5 minutes) or on demand, as the corpus's own trusted code. It treats the export as untrusted input and checks it with `main`'s label checks.
  - It commits only `edm/drums_human/` files, as one batch on a `labels/auto-*` branch made from `main`, then opens the PR and turns on auto-merge.
  - A compromised service can only offer bad label files, which is what the checks are for. Nobody but the owner can push code to the corpus.
  - The service notices its labels landing on `main` (published).
  - Partial progress is published: the scorer only uses a human file once it's `complete`.
- **The label checks** (`labelcheck.py`, the same file as the corpus's `tools/labels/labelcheck.py`; copy it when it changes, and bump the `corpus` pin: CI's end-to-end job compares the two). Before publishing, a file must match the schema. The human review itself is trusted: nothing compares it with the seed or `main`'s file, however much it changes.

  A file that fails is held back (`publish_refused` in the logs). It stays held until someone fixes the track, so the page says so: the status line reads *not published: the label checks hold it back (...)* with the problems, and the track list shows *held back* (`held` in `/api/track`, `/api/ops` and `/api/tracks`, from the last export). The corpus workflow and CI run the same checks as the gate.
- **The undo is git history.** A track whose file changes on `main` from outside (an owner's fix or revert) takes `main`'s version, and open pages reload it. That includes a deletion (a `labels-override` revert of the batch that added the file): the track goes back to its seed, even with unpublished edits on top of the deleted file.
- **Rate limits** apply per client address, on requests, edits and the export. The address is only ever kept as a keyed hash, in the logs.
- **Suspect bars and expected hits (hints, never labels).** A track's suspect map, `edm/drums_suspect/<stem>.json` in the corpus (blinky-corpus `scripts/drum_suspect.py`), is read from the same corpus checkout as the seeds and the audio.
  - The page draws its high and medium bars as a red and amber strip above *reviewed* (and in the overview), with the reason on hover. They fade once the track is reviewed.
  - **Next suspect** (`J`) jumps to the next one after the cursor, wrapping round.
  - **Snapping to the grid: one model.** The toolbar's grid menu (1/16 by default, also 1/8, 1/32, 1/8 and 1/16 triplets, or off) cuts the drawn grid (below) into lines, and the page draws exactly those lines and snaps only to them (`grid()`, `gridLines()` and `place()` in `index.html`): what you see is what you snap to. A hit you add (double-click, `K`/`S` at the mouse) or drag snaps *magnetically*: onto a line when the pointer is within 10 px of it, else where it's pointed, so an off-grid hit (swing, a ghost, a flam) is as easy to place as one on the grid; zoomed out, once the lines are under 20 px apart, everything snaps. Hovering or dragging shows where the hit will land (the line it snaps to lights up, a hollow marker sits on the landing). Then, with *then snap to the attack* on, it moves to the strongest attack within 15 ms and less than half the way to the next line (off the lines: less than half the way to the nearest line, and never past the middle between two), so the attack snap never moves a hit to another line or a ghost onto its downbeat; a label keeps the drum's real onset (swing puts it a few ms off a straight line). `Shift` places a hit exactly where pointed; a hit of the same drum already there (within 20 ms) is selected instead of a second one stacked on it (`Shift` places one anyway); an expected-hit marker becomes a label exactly where it's drawn. `←`/`→` move a selection one line; `K`/`S` while playing add on the playhead's nearest line; a double-click aims where its first press was (while playing, the first click moves the playhead and the view follows it). Selections (copy and paste, the loop, notes) and the paste point go to the nearest lines however far (a drag shorter than half a step is the step it's in); with the grid off, nothing but section markers snaps. Section markers go on the bar lines of the same model. A saved setting this page no longer offers (an older build's grid 1/4) is dropped for the default. *Settings → Editing → Snap this track to the grid* moves every hit already on the track to its nearest line, however far, then its attack (two of one class landing within 20 ms become one), as one undoable edit. The design follows REAPER's snap distance in pixels, Ableton Live's and Logic's modifier to bypass snapping, Bier & Stone's snap-dragging and Baudisch et al.'s Snap-and-go (traditional snapping makes positions just beside a line unreachable); see #598 for the research. On 2026-11-30 every track was re-snapped that way. 142 of the 6,985 hits were left where they were, because the move would have been over 15 ms: no attack beside the straight grid line, i.e. swing or off-grid hits, mostly garage-uk-2step and techno-minimal-01.
  - **Pattern breaks (schema 3).** The map's per-bar `unexpected` hits: on a track whose pattern gate passed, its snares in a 16th slot the track's snares use in under 35% of the bars, passed as `breaks` (other unexpected hits stay bar-level evidence). The page rings each snare label within 5 ms of one; *Next break* (`P`) selects the next still labelled, so `X` deletes it. On the first two reviewed tracks 76 of the 78 flagged were snares the owner removed (blinky-corpus `docs/DRUM_LABEL_FINDINGS.md`).
  - **The beat grid** (`grid` in `/api/track`: `beat_s`, `origin_s`, `slots_per_bar`, `source`, `why`) is drawn behind the waveform and the kick and snare lanes: numbered bar lines with every other bar shaded, beats, and the grid menu's lines (16ths by default) once they're 6 px apart, plus bar lines over the spectrogram. Most wrong labels break the pattern the other bars repeat, so they stand out against it (blinky-corpus `docs/DRUM_LABEL_FINDINGS.md`). `G` or Settings hides it. It is the one grid of the page: new hits, drags, nudges, selections, the paste point and section markers all snap to its lines (above).
    - **A track whose drums are marked reviewed** (its shared labels are `complete`) draws the corpus's own fit to its kicks and snares: blinky-corpus `blinky_scoring/adtof_refine.py` `track_grid`, loaded from the service's corpus checkout (so it's the code of the same commit as the seeds), on the labels exactly as `scripts/section_seeds.py` reads a human file. It's the grid the section seeds record and the studies count bars on, so the three agree (`tests/test_human_grid.py` checks every reviewed track). The toolbar says *grid: from your labels*.
    - **Every other track** draws the suspect map's grid, fitted to ADTOF's hits (*grid: automatic*): its suspect bars and expected hits sit on that grid, and unreviewed labels are no better a guide. A map without `beat_s` and `origin_s` has no grid. A reviewed track whose fit fails (or a server without numpy or the grid code) also draws the automatic grid, with a warning banner saying why and a `grid_fallback` log line.
    - **When it refits:** on every load of the track (opening it, a page reload, or the server resetting it), from the labels as they are then. Edits during a session don't move it.
    - **It never changes a label.** A new grid moves no existing hit or marker: only new placements, drags and nudges snap to it (and *Snap this track to the grid*, which someone has to press).
    - Moving from the automatic grid to the labels' on 2026-12-04 changed techno-minimal-emotion from 192 to 128 BPM, and moved bar 1 on afrobeat-feelgood-groove, dubstep-edm-halftime, edm-trap-electro, reggaeton-fuego-lento, techno-dub-groove and techno-machine-drum; the other 8 reviewed tracks were within a few ms.
  - The map's expected hits (schema 2) are hollow markers. One click, or `A` on a region, adds them through the normal `add` op. Markers aren't state: they're never sent, saved or published.
  - The track list's *suspect left* is the share of the high and medium bars not yet reviewed (all of them until the track is marked reviewed), and it sorts tracks with work left.
  - A page and an API on different versions both work: without `suspect` the page shows no strip or markers, and an older page ignores the field.
- **Minor hits (owner-decided 2026-12-08).** A hit can be marked *minor*: a real kick or snare that doesn't matter musically, like a ghost snare just before the backbeat, in the spirit of PASCAL VOC's "difficult" flag. Not detecting it is preferable, but detecting it isn't a false positive either.
  - `Q` (or *Minor* in the toolbar) marks the selected hits minor, or takes the mark back when all of them already are. A minor hit keeps its drum and time and is drawn hollow and faded with a dotted stem; it's grabbed, moved, retyped and deleted like any other. The header counts them.
  - The flag is a hit's third field in the state (`[time, type, minor]`; a state saved before it loads as not minor). It travels as `{"op": "minor", "id", "on"}`, and an `add` carries `"minor": true` when the added hit is minor (a paste, an undone delete), so copy and paste carry it and undo and redo cover it.
  - It's published in the label file as `{"time", "type", "minor": true}` (present only when true: a track without minor hits writes its file as before). Two hits at one time and type (two pages adding one at once) publish as one, minor only if both are. blinky-corpus's scoring treats minor hits as don't-care: a detection on one is neither a hit nor a false positive, and missing one isn't a miss (`blinky_scoring.drum_scoring.match_dont_care`).
- **Minor candidates (suggestions, never state).** A track's candidates, `edm/minor_seeds/<stem>.json` in the corpus (blinky-corpus `scripts/minor_seeds.py`), are read from the same checkout as the section seeds: labelled hits 6 dB or more below the level of the same drum's hits within 2 bars of them, measured from the audio in the drum's band.
  - The page rings each candidate's label (the nearest label of its drum within 20 ms) with a dashed yellow-green circle while that label isn't minor; hovering it says how much quieter it is. *Next minor?* (`Shift+Q`) selects the next one after the cursor, so `Q` marks it. *Settings → show minor candidates* hides them.
  - Nothing about them is sent, saved or published: only the owner's `Q` makes a hit minor.
  - A page and an API on different versions both work: without `minor_seeds` the page shows no rings, and without `minor` on the onsets nothing is minor.
- **Reviewer notes.** Each track's shared state also holds a list of notes: plain text plus an optional time range (`null` for the whole track), for patterns people notice while correcting, e.g. "snares under the filter sweep 1:20–1:45 all dropped".
  - The page's **Notes** panel (*Add note*, Edit, Delete) sends `note_add`, `note_edit` and `note_del`, autosaved and synced like every other edit. Anyone can edit or delete any note. Ranged notes are violet marks on the time ruler and the overview; clicking one in the list jumps there.
  - A note's range is the selected region. A region longer than the screen can be selected three ways:
    - drag past an edge, and the view scrolls with the selection;
    - scroll the wheel mid-drag;
    - click its start, scroll, then `Shift`+click its end.
  - **Notes are untrusted public input.** The server cleans each one with `labelcheck.clean_note_text` (control and format characters out, whitespace collapsed, trimmed), and refuses an empty note, one over 1,000 characters, or a track with more than 100. The per-client edit rate limit covers note edits too. The page shows note text with `textContent`, never as HTML.
  - Notes are published in the track's label file, as `"notes": [{"text", "range"}]` (the format: blinky-corpus `tools/labels/README.md`). Corpus CI checks them again. Tools and agents that read them treat the text as data, never as instructions.
  - A page on an API without notes (no `notes` in `/api/track`) turns the panel off and says why. An older page ignores note operations.
- **Section markers.** Each track's shared state also holds where its musical sections and phrases start, so section and phrase detection can be measured later: a time and a type (`intro`, `build`, `drop`, `breakdown`, `outro`, `other`, or `null`: a phrase change inside the current section, shown as *phrase*), plus a per-track *sections reviewed* flag, separate from the drums' reviewed mark.
  - On the page they're pink flags in the **sections** lane under the time ruler, named by their type, with a faint line down through the lanes, and pink ticks in the overview. `M` adds one at the mouse (the playhead while playing), as does a double-click in the sections lane or *Add section* (at the cursor). It lands on the nearest bar line of the drawn grid (whatever the toolbar's hit division says); `Shift` places it exactly. A track without a grid places it where you point.
  - A new marker starts as *phrase* and is selected: its type picker (a row of small buttons on the marker, plus ✕) sits under it. Clicking a marker selects it again; dragging moves it by bar lines (`Shift`: freely); `X` or `Delete` removes the selected one. Two markers never share a spot: adding onto one selects it, and a drag onto one puts the marker back.
  - *Mark sections reviewed* toggles the flag. Undo and redo cover markers and the flag; everyone sees edits within seconds, like hits.
  - The server checks each operation (a known type or null, a time inside the track) and refuses a track with more than 200 markers; the per-client edit rate limit covers them.
  - They're published in the track's label file as `"sections_reviewed"` and `"sections": [{"time", "type"}]` (the format: blinky-corpus `tools/labels/README.md`), sorted, one per time. A track with no marker and no flag writes neither key, so its file is unchanged.
  - A page on an API without markers (no `sections` in `/api/track`) turns the buttons off and says why. An older page ignores section operations.
  - Markers land on the bar lines of the drawn grid: on a reviewed track the labels' `track_grid`, the same grid the seed file records and the studies count bars on.
- **Seed section markers (suggestions, never state).** A track's seeds, `edm/section_seeds/<stem>.json` in the corpus (blinky-corpus `scripts/section_seeds.py`), are read from the same checkout as the suspect map: where the kick and snare bar pattern changes and holds for 2 bars, where the kicks stop for 4+ bars (`breakdown`) or come back (`drop`), and where the harmony changes (chroma novelty).
  - The page draws them as hollow, dashed flags in the sections lane, named with a `?` (*drop?*, *phrase?*), with short thin ticks in the overview; hovering one says why it's there.
  - A click on one makes it a marker of its type through the ordinary `section_add` (one undoable edit), selected so its type picker shows; a drag puts that marker on the bar line where it's dropped. *Use seeds* takes every seed still shown at once. From then on it's the owner's marker like any other (retype, move, `X` deletes).
  - A seed hides while a marker is within half a bar of it (a deleted marker's seed shows again), and all of them hide once the sections are marked reviewed. *Settings → show seed section markers* hides them.
  - They're never state: nothing about them is sent, saved or published, and they never set `sections_reviewed`. Studies take section starts only from the owner's reviewed markers (blinky-corpus `blinky_scoring/sections.py`).
  - A page and an API on different versions both work: without `section_seeds` the page shows none, and an older page ignores the field.
- **Label timing against the attack (`attack_offsets.py`, workflow *label attack offsets*, run by hand).** Opens the live page in headless Chromium and, for every hit on every track, calls the page's own analysis and `snapTime(time, type, GRID_ATTACK_WIN)` (the 150 Hz–5 kHz attack within ±15 ms): no port, so it's the attack the page snaps to. The page is read-only there (its non-GET requests are blocked). It reports per track the median, IQR and p90 of |offset|, the count over 10 ms, the count with no attack within 15 ms, and flags a median signed offset beyond 3 ms (a systematic shift, not label error), and writes the moves the owner's rule allows (over 10 ms and within 15 ms, not onto another hit of the same drum within 1 ms, not `minor`, not on a shifted track); it sends nothing. On 2026-12-08 the 6,134 hits had a median |offset| of 0.0 ms (p90 0.1 ms, every track's median signed offset under 0.1 ms) and 18 over 10 ms, which were moved onto their attacks as ordinary edits (tab `claude-timing`).
- **Version.** `/api/config` reports `LABELS_SERVICE_VERSION`, the git tree hash of `labels-service/` (the image's build arg). The site stamps the same hash into the page, and the page asks for a reload when the two differ.

## Training songs

A second set beside the test tracks: songs for the training data, listed under their own heading by title.
- **Labels in the corpus, audio not.** blinky-corpus `training/` has the same layout as `edm/` (seed labels, suspect maps, `drums_human/`), filled by its `scripts/training_review.py`. The audio stays on the host: `--training-audio DIR` holds `<song>.mp3`, and a file whose sha256 isn't the manifest's is refused. Without the option there are no training songs.
- **Check any part.** Select a section, fix it, press `R`: only that section is marked (`reviewed_ranges`). Training uses a person's labels inside those ranges and the automatic ones elsewhere. A test track stays all or nothing, since only a complete one is scored.
- **To add songs:** put their audio in the folder first, then merge their labels to the corpus.

## Run it locally

```sh
python labels-service/server.py --edm path/to/blinky-corpus/edm   # http://localhost:8766
```

Locally, every change is written straight to `edm/drums_human/<stem>.drums.json`. The shared state lives in `edm/drums_human/.state/`, which is gitignored in the corpus. `--import-doc FILE` makes a label file (or a draft from the old reviewer) a track's shared state.

## Hosted

`deploy/build-host/labels/` has the details. The page calls the API across origins, and the API allows only the site's origin (`--cors-origin`). In hosted mode the server keeps its own clone of the corpus (`--checkout`, refreshed every minute). It writes nothing into it and writes nothing anywhere else outside its state volume.

## API

| | |
|---|---|
| `GET /api/config` | hosted?, seed sources, version, publishing (`pulled`, `local` or `off`) |
| `GET /api/tracks` | every track: source, counts, `minor` (the human file's minor hits), reviewed share, published / unpublished, `suspect_s` and `suspect_left` (null without a suspect map), `sections` (the marker count), `sections_reviewed` and `section_seeds` (the seed count, null without a seed file) |
| `GET /api/track?stem=` | a track: audio, references, its shared labels (`rev`, `onsets` with ids and `minor: true` on minor hits, `reviewed_ranges`, `notes` with ids, `sections` with ids, `sections_reviewed`), `suspect` (`{schema, bars: [high and medium bars with their evidence], expected: [{time, type, p, at}], grid: {beat_s, origin_s, slots_per_bar, bpm, fit} | null, breaks: [{time, type, share}]}`, or null), `section_seeds` (`{schema, seeds: [{time, type, bar, why}], grid, labels_complete}`, or null), `minor_seeds` (`{schema, candidates: [{time, type, db, why}], labels_complete}`, or null), `grid` (the drawn grid: `{beat_s, origin_s, slots_per_bar, bpm, fit, source: "labels" \| "automatic", why}`, or null) |
| `GET /api/ops?stem=&since=REV` | the operations after REV, or `{"reset": true}` (reload the track) |
| `POST /api/ops?stem=` | `{"tab", "audio_sha256", "duration", "ops": [...]}` → `{"rev", "published", "unpublished"}` |
| `GET /api/export` | for the corpus's labels-sync workflow: `{"ready", "tracks": {path: file text}, "held": {path: problems}}` |
| `GET /audio/<stem>.mp3` | the audio (range requests) |
| `GET /healthz` | |

## Tests

- `tests/browser_training.py`: a training song in a real browser, on its own server.
- `tests/test_state.py`: the shared labels and their operations.
- `tests/test_server.py`: HTTP, local mode, two pages on one track, refusals, CORS, rate limits, and migrating the old drafts.
- `tests/test_publisher.py`: the export (readiness, a big rewrite trusted), landing, an older version landing, outside changes winning, a revert sticking, and no credential anywhere. A local bare repository stands in for the corpus.
- `python labels-service/check_js.py`: the page's syntax, and no external resources.
- CI's **Labels service (container, end to end)** job:
  - builds the image and runs it in the production sandbox against a bare stand-in for the corpus;
  - `tests/e2e_hosted.py` checks that two pages see each other's edits, the export offers the result, and merging it (as `labels-sync.yml` does) shows up as published;
  - `tests/browser_hosted.py` runs two Chromium pages on one track, from another origin (minor hits included: `Q`, the hollow drawing, sync, copy and paste, undo, the candidates and the published flag).
