#!/usr/bin/env python3
"""Every drum label's offset from its attack, by the reviewer's own attack snap (read-only).

    python attack_offsets.py measure --out offsets.json [--page URL] [--stem STEM ...]   # needs playwright
    python attack_offsets.py report offsets.json [--plan moves.json]                       # stdlib only

`measure` opens the live reviewer page (`index.html`, as deployed) in headless Chromium, opens each track, lets
the page decode the audio and run its own analysis (the worker that builds `S.ana`), then calls the page's own
`snapTime(time, type, GRID_ATTACK_WIN)` for every hit: the attack peak in the 150 Hz-5 kHz onset strength
(`S.ana.mid`, the "attack" snap target) within +-15 ms. Nothing is re-implemented, so the check is the attack the
owner sees and snaps to. The page is read-only here: every request but GET/HEAD/OPTIONS is aborted.

`report` prints per-track |offset| statistics (median, IQR, p90, count over 10 ms, count with no attack within
15 ms) and flags a track whose median signed offset is beyond 3 ms (a systematic shift: a lag, not label error).
`--plan` writes the moves the owner's rule allows (2026-12-08): a hit whose attack is over 10 ms and at most
15 ms away moves onto it, unless it's flagged `minor`, its track has a systematic shift, or another hit of the
same drum is already (or would be) within 1 ms of the target. Moves are not sent from here.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

PAGE = "https://blinky-time.joshwentworth.com/labels/"
HELP_SEEN = "drumReviewer.helpSeen.v1"
WIN_S = 0.015  # GRID_ATTACK_WIN; the page's own constant is read and checked against this
FAR_S = 0.010
SHIFT_S = 0.003
COLLIDE_S = 0.001

# Run in the page once a track's analysis is done: each hit's attack by the page's own snapTime.
MEASURE_JS = """(win) => {
  if ($("snap-ref").value !== "attack") throw new Error("snap target is not 'attack': " + $("snap-ref").value);
  const raw = new Map((S.meta.onsets || []).map(o => [o.id, o]));
  return {
    stem: S.stem, rev: SY.rev, audio_sha256: S.meta.audio_sha256, manifest_duration: S.meta.manifest_duration,
    decoded_duration: S.duration, sr: S.sr, hop_s: S.ana.hopSec, grid_attack_win: GRID_ATTACK_WIN,
    bands: S.ana.bands, page_version: PAGE_VERSION || null,
    hits: S.onsets.map(o => {
      const s15 = snapTime(o.time, o.type, win), s25 = snapTime(o.time, o.type);
      return { id: o.id, time: o.time, type: o.type, minor: !!(raw.get(o.id) || {}).minor,
               snap: s15 === null ? null : s15, snap25: s25 === null ? null : s25 };
    }),
  };
}"""


def measure(args: argparse.Namespace) -> None:
    from playwright.sync_api import sync_playwright

    out: dict = {"page": args.page, "tracks": {}}
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        ctx = browser.new_context(bypass_csp=True)  # the site's CSP forbids eval, which evaluate() needs
        ctx.add_init_script(f"try {{ localStorage.setItem({json.dumps(HELP_SEEN)}, '1'); }} catch (e) {{}}")

        def guard(route):  # read-only: nothing this page does may reach the labels
            if route.request.method in ("GET", "HEAD", "OPTIONS"):
                route.continue_()
            else:
                errors.append(f"blocked {route.request.method} {route.request.url}")
                route.abort()

        ctx.route("**/*", guard)
        page = ctx.new_page()
        page.on("pageerror", lambda e: errors.append(f"page error: {e}"))
        page.goto(args.page, wait_until="load")
        page.wait_for_function("() => typeof S !== 'undefined' && Array.isArray(S.tracks) && S.tracks.length > 0",
                               timeout=60_000)
        stems = args.stem or sorted(page.evaluate("() => S.tracks.map(t => t.stem)"))
        for stem in stems:
            page.evaluate("(s) => openTrack(s)", stem)
            page.wait_for_function("(s) => S.stem === s && S.ana && !S.analyzing", arg=stem, timeout=300_000)
            r = page.evaluate(MEASURE_JS, WIN_S)
            if abs(r["grid_attack_win"] - WIN_S) > 1e-9:
                sys.exit(f"the page's GRID_ATTACK_WIN is {r['grid_attack_win']}, not {WIN_S}")
            out["tracks"][stem] = r
            n_null = sum(h["snap"] is None for h in r["hits"])
            print(f"{stem}: {len(r['hits'])} hits, sr {r['sr']}, decoded {r['decoded_duration']:.3f} s "
                  f"(manifest {r['manifest_duration']}), rev {r['rev']}, no attack {n_null}", flush=True)
        browser.close()
    out["errors"] = errors
    Path(args.out).write_text(json.dumps(out, indent=1))
    if errors:
        print("\n".join(errors), file=sys.stderr)


def q(xs: list[float], p: float) -> float | None:
    """Linear-interpolated quantile (numpy's default)."""
    if not xs:
        return None
    s = sorted(xs)
    k = (len(s) - 1) * p
    i = int(k)
    return s[i] + (s[min(i + 1, len(s) - 1)] - s[i]) * (k - i)


def stats(hits: list[dict]) -> dict:
    offs = [h["snap"] - h["time"] for h in hits if h["snap"] is not None]
    ab = [abs(d) for d in offs]
    ms = lambda x: None if x is None else round(1000 * x, 2)  # noqa: E731
    return {"n": len(hits), "with_attack": len(offs), "no_attack": len(hits) - len(offs),
            "med_signed_ms": ms(statistics.median(offs)) if offs else None,
            "med_ms": ms(q(ab, 0.5)), "iqr_ms": ms(q(ab, 0.75) - q(ab, 0.25)) if ab else None,
            "p90_ms": ms(q(ab, 0.9)), "over10": sum(d > FAR_S for d in ab)}


def plan(tracks: dict, shifted: set[str]) -> tuple[list[dict], list[dict]]:
    moves, held = [], []
    for stem, r in tracks.items():
        hits = r["hits"]
        for h in hits:
            if h["snap"] is None:
                held.append({"stem": stem, **h, "why": "no attack within 15 ms"})
                continue
            d = h["snap"] - h["time"]
            if abs(d) <= FAR_S:
                continue
            target = round(h["snap"], 4)
            if h.get("minor"):
                why = "minor"
            elif stem in shifted:
                why = "systematic shift on this track"
            elif any(o["id"] != h["id"] and o["type"] == h["type"] and abs(o["time"] - target) <= COLLIDE_S
                     for o in hits):
                why = "another hit of the same drum within 1 ms of the attack"
            elif any(m["stem"] == stem and m["type"] == h["type"] and abs(m["to"] - target) <= COLLIDE_S
                     for m in moves):
                why = "another moved hit of the same drum lands within 1 ms"
            else:
                moves.append({"stem": stem, "id": h["id"], "type": h["type"], "from": h["time"], "to": target,
                              "d_ms": round(1000 * (target - h["time"]), 2)})
                continue
            held.append({"stem": stem, **h, "why": why, "d_ms": round(1000 * d, 2)})
    return moves, held


def report(args: argparse.Namespace) -> None:
    doc = json.loads(Path(args.offsets).read_text())
    tracks = doc["tracks"]
    hdr = f"{'track':26} {'n':>4} {'med':>5} {'IQR':>5} {'p90':>5} {'>10':>4} {'none':>4} {'signed':>7}  kick/snare signed"
    print("|offset| to the page's attack snap (ms)\n" + hdr)
    shifted: set[str] = set()
    for stem in sorted(tracks):
        r = tracks[stem]
        s = stats(r["hits"])
        per = {ty: stats([h for h in r["hits"] if h["type"] == ty]) for ty in ("kick", "snare")}
        flag = s["med_signed_ms"] is not None and abs(s["med_signed_ms"]) > 1000 * SHIFT_S
        if flag:
            shifted.add(stem)
        f = lambda x: "-" if x is None else f"{x:.1f}"  # noqa: E731
        print(f"{stem:26} {s['n']:4} {f(s['med_ms']):>5} {f(s['iqr_ms']):>5} {f(s['p90_ms']):>5} {s['over10']:4} "
              f"{s['no_attack']:4} {f(s['med_signed_ms']):>7}  {f(per['kick']['med_signed_ms'])}/"
              f"{f(per['snare']['med_signed_ms'])}{'  SHIFT' if flag else ''}")
    allh = [h for r in tracks.values() for h in r["hits"]]
    s = stats(allh)
    print(f"{'ALL':26} {s['n']:4} {s['med_ms']:5.1f} {s['iqr_ms']:5.1f} {s['p90_ms']:5.1f} {s['over10']:4} "
          f"{s['no_attack']:4} {s['med_signed_ms']:7.1f}")
    if args.plan:
        moves, held = plan(tracks, shifted)
        Path(args.plan).write_text(json.dumps({"shifted": sorted(shifted), "moves": moves, "held": held}, indent=1))
        print(f"\nplan: {len(moves)} moves, {len(held)} held -> {args.plan}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("measure")
    m.add_argument("--page", default=PAGE)
    m.add_argument("--out", required=True)
    m.add_argument("--stem", action="append")
    r = sub.add_parser("report")
    r.add_argument("offsets")
    r.add_argument("--plan")
    args = ap.parse_args()
    (measure if args.cmd == "measure" else report)(args)


if __name__ == "__main__":
    main()
