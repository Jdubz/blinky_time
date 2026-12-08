"""The shared labels of each track: one state per track that everyone edits together.

There are no users, drafts or saves. A page sends each edit as an operation as soon as it happens,
the server applies operations in order (each gets the next revision number), and every open page
pulls the operations it hasn't seen yet. Hits have stable ids, so two people editing the same track
change different hits and never overwrite each other; on the same hit, the later edit wins.

    {"op": "add",    "id": "...", "time": 1.2345, "type": "kick"}   (an existing id: move + retype; "minor": true
                                                                       adds it minor, e.g. a pasted or undone one)
    {"op": "move",   "id": "...", "time": 1.2361}
    {"op": "type",   "id": "...", "type": "snare"}
    {"op": "minor",  "id": "...", "on": true}                         (the owner's minor flag: a real hit that
                                                                       doesn't matter musically, e.g. a ghost snare)
    {"op": "del",    "id": "..."}
    {"op": "review", "a": 0.0, "b": 6.0, "on": true}                 (mark a range reviewed or not)
    {"op": "note_add",  "id": "...", "text": "...", "range": [a, b] | null}   (a reviewer note)
    {"op": "note_edit", "id": "...", "text": "...", "range": ...}             (either or both)
    {"op": "note_del",  "id": "..."}
    {"op": "section_add",  "id": "...", "time": 30.4615, "type": "drop" | null}  (an existing id: move + retype)
    {"op": "section_move", "id": "...", "time": 30.5}
    {"op": "section_type", "id": "...", "type": "breakdown" | null}
    {"op": "section_del",  "id": "..."}
    {"op": "sections_reviewed", "on": true}                       (the track's sections are the final word)
    {"op": "reset"}                                                   (server only: reload the track)

Reviewer notes are untrusted public text: the server cleans each one (labelcheck.clean_note_text:
no control or format characters, trimmed), caps it at labelcheck.MAX_NOTE_CHARS and a track at
labelcheck.MAX_NOTES, and refuses an empty one. They're published in the label file's "notes".

A hit is [time, type, minor]. A minor hit keeps its time and type; the label file writes it as
{"time", "type", "minor": true} (labelcheck.MINOR_KEY), and a file without minor hits is unchanged.

Section markers say where the track's sections and phrases start: a time and a type (one of
labelcheck.SECTION_TYPES, or null for a phrase boundary inside the current section), at most
labelcheck.MAX_SECTIONS per track, with a per-track "sections reviewed" flag. They're published in the
label file's "sections" and "sections_reviewed", and neither key is written while a track has no marker
and isn't marked reviewed.

State lives in <root>/<stem>.json, written atomically after every change. A track's state starts
from its human file (or its best seed) the first time anyone opens it. Python standard library only.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

import hosted
import labelcheck

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
TAB_RE = re.compile(r"^[A-Za-z0-9_-]{4,40}$")
MAX_OPS_PER_REQUEST = 500
MAX_HITS = 50_000
MAX_NOTE_INPUT = 4 * labelcheck.MAX_NOTE_CHARS  # raw text longer than this is refused before cleaning
NOTE_OPS = ("note_add", "note_edit", "note_del")
SECTION_OPS = ("section_add", "section_move", "section_type", "section_del", "sections_reviewed")
KEEP_OPS = 2000  # recent operations kept for pulling; a page further behind reloads the track


class OpError(ValueError):
    pass


def _finite(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


class TrackStore:
    """All tracks' shared state. `initial(stem)` builds a track's first state (from the corpus);
    `on_change(stem)` is called after every applied batch (local mode writes the file there)."""

    def __init__(self, root: Path, initial: Callable[[str], dict[str, Any]],
                 on_change: Callable[[str], None] | None = None, clock: Callable[[], float] = time.time):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.initial, self.on_change, self.clock = initial, on_change, clock
        self._lock = threading.RLock()
        self._cache: dict[str, dict[str, Any]] = {}

    # -- storage
    def _path(self, stem: str) -> Path:
        return self.root / f"{stem}.json"

    def _load(self, stem: str) -> dict[str, Any]:
        st = self._cache.get(stem)
        if st is None:
            p = self._path(stem)
            st = json.loads(p.read_text()) if p.is_file() else self._fresh(stem, self.initial(stem))
            st.setdefault("notes", {})  # a state saved before notes existed
            st.setdefault("sections", {})  # ... or before section markers
            st.setdefault("sections_reviewed", False)
            for h in st["hits"].values():  # a state saved before minor hits: [time, type]
                if len(h) == 2:
                    h.append(False)
            self._cache[stem] = st
        return st

    def _save(self, st: dict[str, Any]) -> None:
        hosted.atomic_write_text(self._path(st["stem"]), json.dumps(st, separators=(",", ":")))

    def _fresh(self, stem: str, init: dict[str, Any], rev: int = 0) -> dict[str, Any]:
        """A state from {"onsets": [{time, type}], "reviewed_ranges", "started_from", "seed",
        "audio_sha256", "duration", "updated"}. `base_rev` marks it as matching its source: only
        edits after it are worth publishing."""
        # Ids are unique per generation of the state (h1.. at first, r<rev>h1.. after a reset), so an
        # operation a page built from an older generation finds no hit and changes nothing.
        prefix = "h" if rev == 0 else f"r{rev}h"
        hits = {f"{prefix}{i + 1}": [round(float(o["time"]), 4), o["type"], o.get(labelcheck.MINOR_KEY) is True]
                for i, o in enumerate(sorted(init["onsets"], key=lambda o: (o["time"], o["type"])))
                if o["type"] in labelcheck.LABEL_TYPES}
        notes = {f"{prefix[:-1]}n{i + 1}": {"text": n["text"], "range": n.get("range")}
                 for i, n in enumerate(init.get("notes") or [])
                 if isinstance(n, dict) and isinstance(n.get("text"), str) and n["text"]}
        sections = {f"{prefix[:-1]}s{i + 1}": [round(float(m["time"]), 4), m.get("type")]
                    for i, m in enumerate(init.get("sections") or [])
                    if isinstance(m, dict) and _finite(m.get("time"))
                    and (m.get("type") is None or m.get("type") in labelcheck.SECTION_TYPES)}
        return {"stem": stem, "rev": rev, "base_rev": rev, "hits": hits, "notes": notes,
                "sections": sections, "sections_reviewed": init.get("sections_reviewed") is True,
                "reviewed": labelcheck.merge_ranges(init.get("reviewed_ranges") or []),
                "started_from": init.get("started_from"), "seed": init.get("seed"),
                "audio_sha256": init["audio_sha256"], "duration": init.get("duration"),
                "updated": init.get("updated"), "edited_at": None, "ops": [],
                "base_blob": init.get("base_blob")}

    def stems(self) -> list[str]:
        with self._lock:
            return sorted({p.stem for p in self.root.glob("*.json")} | set(self._cache))

    def has(self, stem: str) -> bool:
        with self._lock:
            return stem in self._cache or self._path(stem).is_file()

    # -- reading
    def view(self, stem: str) -> dict[str, Any]:
        with self._lock:
            st = self._load(stem)
            return {"rev": st["rev"], "reviewed_ranges": st["reviewed"],
                    "onsets": sorted(({"id": i, "time": t, "type": ty, **({"minor": True} if m else {})}
                                      for i, (t, ty, m) in st["hits"].items()),
                                     key=lambda o: o["time"]),
                    "notes": [{"id": i, **n} for i, n in st["notes"].items()],
                    "sections": sorted(({"id": i, "time": t, "type": ty} for i, (t, ty) in st["sections"].items()),
                                       key=lambda m: m["time"]),
                    "sections_reviewed": st["sections_reviewed"],
                    "updated": st["updated"], "seed": st["seed"], "started_from": st["started_from"],
                    "edited": st["rev"] > st["base_rev"]}

    def since(self, stem: str, rev: int) -> dict[str, Any]:
        """The operations after `rev`, or {"reset": True} when the page is too far behind (or the
        track was reset): it reloads the track."""
        with self._lock:
            st = self._load(stem)
            if rev == st["rev"]:
                return {"rev": rev, "ops": []}
            ops = [o for o in st["ops"] if o[0] > rev]
            if rev > st["rev"] or not ops or ops[0][0] != rev + 1 or any(o[2]["op"] == "reset" for o in ops):
                return {"rev": st["rev"], "reset": True}
            return {"rev": st["rev"], "ops": ops}

    def edited_since_base(self, stem: str) -> bool:
        with self._lock:
            st = self._load(stem)
            return st["rev"] > st["base_rev"]

    def base_blob(self, stem: str) -> str | None:
        """The blob of main's file this state started from (None: it started from a seed)."""
        with self._lock:
            return self._load(stem).get("base_blob")

    def edited_at(self, stem: str) -> float | None:
        with self._lock:
            return self._load(stem).get("edited_at")

    # -- writing
    def apply(self, stem: str, ops: Any, tab: str, audio_sha256: Any, duration: Any,
              manifest_duration: float | None) -> int:
        if not isinstance(tab, str) or not TAB_RE.match(tab):
            raise OpError("bad tab id")
        if not isinstance(ops, list) or not 0 < len(ops) <= MAX_OPS_PER_REQUEST:
            raise OpError(f"ops must be a list of 1-{MAX_OPS_PER_REQUEST} operations")
        with self._lock:
            st = self._load(stem)
            if audio_sha256 != st["audio_sha256"]:
                raise OpError("the audio changed since this page loaded it: reload")
            dur = st["duration"]
            if dur is None and _finite(duration) and duration > 0:  # the decoded length, first seen
                if manifest_duration is not None and abs(manifest_duration - duration) > labelcheck.DURATION_TOL_S:
                    raise OpError(f"duration {duration:.3f}s disagrees with track_manifest.json")
                st["duration"] = dur = round(float(duration), 4)
            limit = (dur or manifest_duration or 3600.0) + labelcheck.END_TOL_S
            clean = [self._check(o, limit) for o in ops]  # all or nothing
            if len(st["hits"]) + sum(1 for o in clean if o["op"] == "add") > MAX_HITS:
                raise OpError("too many hits")
            new_notes = {o["id"] for o in clean if o["op"] == "note_add"} - set(st["notes"])
            if len(st["notes"]) + len(new_notes) > labelcheck.MAX_NOTES:
                raise OpError(f"a track has at most {labelcheck.MAX_NOTES} notes")
            secs = set(st["sections"])  # the markers after the batch (a page sends its deletes with its adds)
            for o in clean:
                if o["op"] == "section_add":
                    secs.add(o["id"])
                elif o["op"] == "section_del":
                    secs.discard(o["id"])
            if len(secs) > labelcheck.MAX_SECTIONS:
                raise OpError(f"a track has at most {labelcheck.MAX_SECTIONS} section markers")
            rev0 = st["rev"]
            for op in clean:
                if self._apply_one(st, op):
                    st["rev"] += 1
                    st["ops"].append([st["rev"], tab, op])
            rev = st["rev"]
            if rev == rev0:  # nothing changed (e.g. two pages deleted the same hit): touch nothing
                return rev
            del st["ops"][:-KEEP_OPS]
            st["edited_at"] = self.clock()
            st["updated"] = hosted.now_iso()
            self._save(st)
        if self.on_change:
            self.on_change(stem)
        return rev

    @staticmethod
    def _check(o: Any, limit: float) -> dict[str, Any]:
        if not isinstance(o, dict) or o.get("op") not in ("add", "move", "type", "del", "minor", "review") + NOTE_OPS + SECTION_OPS:
            raise OpError(f"bad operation {str(o)[:200]}")
        kind = o["op"]
        if kind in NOTE_OPS:
            return TrackStore._check_note(o, limit)
        if kind in SECTION_OPS:
            return TrackStore._check_section(o, limit)
        if kind == "review":
            a, b = o.get("a"), o.get("b")
            if not (_finite(a) and _finite(b) and 0 <= a < b <= limit) or not isinstance(o.get("on"), bool):
                raise OpError(f"bad review range {o!r}")
            return {"op": kind, "a": round(float(a), 3), "b": round(float(b), 3), "on": o["on"]}
        if not isinstance(o.get("id"), str) or not ID_RE.match(o["id"]):
            raise OpError(f"bad hit id in {o!r}")
        out: dict[str, Any] = {"op": kind, "id": o["id"]}
        if kind in ("add", "move"):
            t = o.get("time")
            if not _finite(t) or not 0 <= t <= limit:
                raise OpError(f"hit time out of range in {o!r}")
            out["time"] = round(float(t), 4)
        if kind in ("add", "type"):
            if o.get("type") not in labelcheck.LABEL_TYPES:
                raise OpError(f"type must be kick or snare in {o!r}")
            out["type"] = o["type"]
        if kind == "add" and "minor" in o:
            if not isinstance(o["minor"], bool):
                raise OpError(f"minor must be true or false in {str(o)[:200]}")
            if o["minor"]:
                out["minor"] = True
        if kind == "minor":
            if not isinstance(o.get("on"), bool):
                raise OpError(f"minor needs on: true or false in {str(o)[:200]}")
            out["on"] = o["on"]
        return out

    @staticmethod
    def _check_note(o: dict[str, Any], limit: float) -> dict[str, Any]:
        """A note operation, its text cleaned (labelcheck.clean_note_text) and checked."""
        kind = o["op"]
        if not isinstance(o.get("id"), str) or not ID_RE.match(o["id"]):
            raise OpError(f"bad note id in {kind}")
        out: dict[str, Any] = {"op": kind, "id": o["id"]}
        if kind == "note_del":
            return out
        if kind == "note_add" and not ("text" in o and "range" in o):
            raise OpError("note_add needs text and range")
        if kind == "note_edit" and not ("text" in o or "range" in o):
            raise OpError("note_edit needs text or range")
        if "text" in o:
            t = o["text"]
            if not isinstance(t, str) or len(t) > MAX_NOTE_INPUT:
                raise OpError("a note's text must be a string")
            t = labelcheck.clean_note_text(t)
            if not 0 < len(t) <= labelcheck.MAX_NOTE_CHARS:
                raise OpError(f"a note's text must be 1-{labelcheck.MAX_NOTE_CHARS} characters of plain text")
            out["text"] = t
        if "range" in o:
            r = o["range"]
            if r is not None:
                if (not isinstance(r, list) or len(r) != 2 or not all(_finite(x) for x in r)
                        or not 0 <= r[0] < r[1] <= limit):
                    raise OpError("a note's range must be null or [start, end] inside the track")
                r = [round(float(r[0]), 3), round(float(r[1]), 3)]
                if r[1] <= r[0]:
                    raise OpError("a note's range is empty")
            out["range"] = r
        return out

    @staticmethod
    def _check_section(o: dict[str, Any], limit: float) -> dict[str, Any]:
        """A section-marker operation, checked: a time inside the track, a known type or null."""
        kind = o["op"]
        if kind == "sections_reviewed":
            if not isinstance(o.get("on"), bool):
                raise OpError("sections_reviewed needs on: true or false")
            return {"op": kind, "on": o["on"]}
        if not isinstance(o.get("id"), str) or not ID_RE.match(o["id"]):
            raise OpError(f"bad section id in {kind}")
        out: dict[str, Any] = {"op": kind, "id": o["id"]}
        if kind in ("section_add", "section_move"):
            t = o.get("time")
            if not _finite(t) or not 0 <= t <= limit:
                raise OpError(f"section time out of range in {str(o)[:200]}")
            out["time"] = round(float(t), 4)
        if kind in ("section_add", "section_type"):
            if "type" not in o or not (o["type"] is None or (isinstance(o["type"], str) and o["type"] in labelcheck.SECTION_TYPES)):
                raise OpError(f"a section's type must be one of {', '.join(labelcheck.SECTION_TYPES)} or null")
            out["type"] = o["type"]
        return out

    @staticmethod
    def _apply_section(st: dict[str, Any], op: dict[str, Any]) -> bool:
        kind = op["op"]
        if kind == "sections_reviewed":
            if st["sections_reviewed"] == op["on"]:
                return False
            st["sections_reviewed"] = op["on"]
            return True
        secs, cur = st["sections"], st["sections"].get(op["id"])
        if kind == "section_add":
            new = [op["time"], op["type"]]
        elif cur is None:
            return False
        elif kind == "section_del":
            del secs[op["id"]]
            return True
        elif kind == "section_move":
            new = [op["time"], cur[1]]
        else:
            new = [cur[0], op["type"]]
        if new == cur:
            return False
        secs[op["id"]] = new
        return True

    @staticmethod
    def _apply_note(st: dict[str, Any], op: dict[str, Any]) -> bool:
        notes, kind, cur = st["notes"], op["op"], st["notes"].get(op["id"])
        if kind == "note_add":
            new = {"text": op["text"], "range": op["range"]}
        elif cur is None:
            return False
        elif kind == "note_del":
            del notes[op["id"]]
            return True
        else:
            new = {"text": op.get("text", cur["text"]), "range": op["range"] if "range" in op else cur["range"]}
        if new == cur:
            return False
        notes[op["id"]] = new
        return True

    @staticmethod
    def _apply_one(st: dict[str, Any], op: dict[str, Any]) -> bool:
        """Apply one operation; False when it changes nothing (e.g. it names a hit someone deleted)."""
        hits, kind = st["hits"], op["op"]
        if kind in NOTE_OPS:
            return TrackStore._apply_note(st, op)
        if kind in SECTION_OPS:
            return TrackStore._apply_section(st, op)
        if kind == "review":
            before = st["reviewed"]
            if op["on"]:
                st["reviewed"] = labelcheck.merge_ranges(before + [[op["a"], op["b"]]])
            else:
                out = []
                for x, y in before:
                    if y <= op["a"] or x >= op["b"]:
                        out.append([x, y])
                        continue
                    if x < op["a"]:
                        out.append([x, op["a"]])
                    if y > op["b"]:
                        out.append([op["b"], y])
                st["reviewed"] = labelcheck.merge_ranges(out)
            return st["reviewed"] != before
        cur = hits.get(op["id"])
        if kind == "add":
            new = [op["time"], op["type"], op.get("minor") is True]
        elif cur is None:
            return False
        elif kind == "del":
            del hits[op["id"]]
            return True
        elif kind == "move":
            new = [op["time"], cur[1], cur[2]]
        elif kind == "minor":
            new = [cur[0], cur[1], op["on"]]
        else:
            new = [cur[0], op["type"], cur[2]]
        if new == cur:
            return False
        hits[op["id"]] = new
        return True

    def reset(self, stem: str, init: dict[str, Any]) -> int:
        """Replace a track's state (its file changed on main from outside, e.g. a revert). Pages
        reload it."""
        with self._lock:
            old = self._load(stem)
            st = self._fresh(stem, init, rev=old["rev"] + 1)
            st["ops"] = [[st["rev"], "server", {"op": "reset"}]]
            self._cache[stem] = st
            self._save(st)
            return st["rev"]

    def import_doc(self, stem: str, init: dict[str, Any]) -> None:
        """Make `init` the track's state as an edit (it gets published), e.g. a migrated draft."""
        with self._lock:
            rev = self._load(stem)["rev"] + 1 if self.has(stem) else 1
            st = self._fresh(stem, init, rev=rev)
            st["base_rev"] = rev - 1  # an edit: it gets published
            st["edited_at"], st["updated"] = self.clock(), init.get("updated") or hosted.now_iso()
            if rev > 1:
                st["ops"] = [[rev, "server", {"op": "reset"}]]
            self._cache[stem] = st
            self._save(st)

    # -- the label file
    def doc(self, stem: str) -> dict[str, Any] | None:
        """The track's human label file (edm/drums_human/<stem>.drums.json), or None while its
        duration is unknown (no page has decoded it and the manifest doesn't list it)."""
        with self._lock:
            st = self._load(stem)
            dur = st["duration"]
            if dur is None:
                return None
            # One onset per time and type; two hits there (two pages adding one at once) are minor only if both are.
            flags: dict[tuple[float, str], bool] = {}
            for t, ty, m in st["hits"].values():
                flags[(t, ty)] = flags.get((t, ty), True) and m
            onsets = sorted(flags)
            ranges = [[round(a, 3), round(min(b, dur), 3)] for a, b in st["reviewed"] if min(b, dur) > a]
            ranges = labelcheck.merge_ranges(ranges)
            out = {"schema": labelcheck.SCHEMA, "track": stem, "audio_sha256": st["audio_sha256"],
                   "duration": dur, "started_from": st["started_from"], "reviewed_ranges": ranges,
                   "complete": labelcheck.is_complete(ranges, dur),
                   "onsets": [{"time": t, "type": ty, **({labelcheck.MINOR_KEY: True} if flags[(t, ty)] else {})}
                              for t, ty in onsets],
                   "updated": st["updated"] or hosted.now_iso()}
            notes = [{"text": n["text"], "range": n["range"] if n["range"] is None or n["range"][1] <= dur + labelcheck.END_TOL_S
                      else None} for n in st["notes"].values()]
            if notes:  # no "notes" key without notes: such a file stays byte-identical to before
                out[labelcheck.NOTES_KEY] = notes
            if st["sections"] or st["sections_reviewed"]:  # likewise: no section keys without either
                out[labelcheck.SECTIONS_REVIEWED_KEY] = st["sections_reviewed"]
                out[labelcheck.SECTIONS_KEY] = self._doc_sections(st["sections"].values(), dur)
            return out

    @staticmethod
    def _doc_sections(markers: Any, dur: float) -> list[dict[str, Any]]:
        """The markers as the file has them: sorted by time, one per time. Two markers at one time (two
        pages placing one on the same bar at once) are one: a typed one wins over null, then the first
        type in SECTION_TYPES. A marker past the track's end (placed before its length was known) is
        left out."""
        order = {t: i for i, t in enumerate(labelcheck.SECTION_TYPES)}
        out: dict[float, Any] = {}
        for t, ty in sorted(markers, key=lambda m: (m[0], m[1] is None, order.get(m[1], 0))):
            if t <= dur + labelcheck.END_TOL_S and t not in out:
                out[t] = ty
        return [{"time": t, "type": ty} for t, ty in out.items()]

    def text(self, stem: str) -> str | None:
        d = self.doc(stem)
        return labelcheck.dumps_doc(d) if d else None
