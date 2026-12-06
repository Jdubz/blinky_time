"""The strict rules' section of a run's report (blinky-server testing/strict_rules.py; docs/DEV_LOOP.md,
"Strict rules"), for the staging runner, the PR queue and dev.py. Stdlib only.

A report's ``strict`` is {"rules": [one row per rule], "devices": {...}}; each row has its rule,
mode (warn | block), status (pass | warn | fail | no data), worst value and where it was read,
the threshold (and a graded rule's ``block_at``: it warns past the threshold, fails past
that), the blinky-firmware issues it waits on, and for detection_latency the tracks it
left out (``left_out``: too few
kicks detected for the music's check). Warn rows never change a status; the description may say
how many.
"""

from __future__ import annotations

from typing import Any

FW_ISSUES = "https://github.com/Jdubz/blinky-firmware/issues/"
MARK = {"pass": "✅ pass", "warn": "⚠️ warn", "fail": "❌ FAIL (blocks)", "no data": "— no data"}
TEXT = {"pass": "pass", "warn": "WARN", "fail": "FAIL (blocks)", "no data": "no data"}


def rows(strict: dict[str, Any] | None) -> list[dict[str, Any]]:
    return list((strict or {}).get("rules") or [])


def warnings(strict: dict[str, Any] | None) -> int:
    return sum(r.get("status") == "warn" for r in rows(strict))


def suffix(strict: dict[str, Any] | None) -> str:
    """For a commit status's description: " · fps fails (blocking) · 2 strict warnings"
    (nothing when every rule passed). A failing block rule only reaches a passing status's
    description from the quality suite, whose status is always success."""
    failed = [str(r.get("rule")) for r in rows(strict) if r.get("status") == "fail"]
    out = (
        f" · {', '.join(failed)} fail{'s' if len(failed) == 1 else ''} (blocking)" if failed else ""
    )
    n = warnings(strict)
    return out + (f" · {n} strict warning{'' if n == 1 else 's'}" if n else "")


def _num(v: Any) -> str:
    return f"{float(v):g}" if isinstance(v, (int, float)) else "?"


def limit(r: dict[str, Any]) -> str:
    """The rule's limit, and for a graded rule its block level: "±10 ms, blocks past ±30 ms"."""
    op = {"max": "≤", "min": "≥", "abs": "±"}.get(str(r.get("worst_is")), "≥")
    sep = "" if op == "±" else " "
    unit = f" {r.get('unit')}" if r.get("unit") else ""
    out = f"{op}{sep}{_num(r.get('threshold'))}{unit}"
    if r.get("block_at") is not None:
        out += f", blocks past {op}{sep}{_num(r.get('block_at'))}{unit}"
    return out


def worst(r: dict[str, Any]) -> str:
    if r.get("worst") is None:
        return ""
    v = r["worst"]
    # A signed offset (an "abs" rule) keeps its sign: +3 ms is later, -3 sooner.
    signed = r.get("worst_is") == "abs" and isinstance(v, (int, float))
    shown = f"{float(v):+g}" if signed else _num(v)
    return f"{shown} {r.get('unit') or ''}".rstrip()


def where(r: dict[str, Any]) -> str:
    parts = [str(r[k]) for k in ("where", "at") if r.get(k)]
    if r.get("samples"):
        parts.append(f"{r['samples']} reads")
    if r.get("device") and len(str(r["device"])) > 0:
        parts.append(str(r["device"])[:8])
    return ", ".join(parts)


def title(strict: dict[str, Any] | None) -> str:
    """The section's title, e.g. strict rules (fps block; detection_latency blocks past ±30 ms)."""
    rs = rows(strict)
    plain = [r["rule"] for r in rs if r.get("mode") == "block" and r.get("block_at") is None]
    graded = [
        f"{r['rule']} blocks past {limit(r).split('blocks past ')[-1]}"
        for r in rs
        if r.get("mode") == "block" and r.get("block_at") is not None
    ]
    if not plain and not graded:
        return "⚠ strict rules (non-blocking)"
    parts = [f"{', '.join(plain)} block"] if plain else []
    parts += graded
    if any(r.get("mode") != "block" for r in rs):
        parts.append("the rest warn")
    return f"strict rules ({'; '.join(parts)})"


def left_out_lines(strict: dict[str, Any] | None) -> list[str]:
    """Every track a rule left out, said: "detection_latency: dubstep-edm-halftime (+57.2 ms) left
    out: kickR50 0.25 < 0.5: ...". No loop window is ever excluded (blinky-firmware#49 removed the
    settings-save stall, and with it the server's save exclusion)."""
    out = []
    for r in rows(strict):
        for e in r.get("left_out") or []:
            off = e.get("offset_ms")
            shown = f" ({float(off):+g} ms)" if isinstance(off, (int, float)) else ""
            out.append(f"{r['rule']}: {e.get('track')}{shown} left out: {e.get('why')}")
    return out


def late_lines(strict: dict[str, Any] | None) -> list[str]:
    """Where each late frame slot happened, per chip: "frames_late +1 (87DE9B58) between lights
    and lights, after the walk (15:24:01.2-15:24:28.9): not staged 1; at the last late slot:
    not staged, render 3120 us (peak 4100 us), lead 5200 us; serial waits +2, stalls +0 (wait
    max 12 ms, high water 8192 B since boot)" (blinky-server strict_rules.late_rises; firmware
    since blinky-firmware#271 says why, older firmware only where)."""
    out = []
    devices = (strict or {}).get("devices") or {}
    for dev, rs in sorted(devices.items()):
        for r in rs:
            for x in r.get("rises") or []:
                line = (
                    f"{r['rule']} +{x.get('late')} ({str(dev)[:8]}) between {x.get('after')} "
                    f"and {x.get('before')} ({x.get('at')})"
                )
                by = x.get("by") or {}
                if by:
                    line += ": " + ", ".join(f"{k} {v}" for k, v in by.items())
                last = x.get("last") or {}
                if last:
                    line += (
                        f"; at the last late slot: {last.get('why')}, render "
                        f"{last.get('render_us')} us (peak {last.get('render_peak_us')} us), "
                        f"lead {last.get('lead_us')} us"
                    )
                ser = x.get("serial") or {}
                if ser:
                    line += (
                        f"; serial waits +{ser.get('waits')}, stalls +{ser.get('stalls')} "
                        f"(wait max {ser.get('wait_max_ms')} ms, high water "
                        f"{ser.get('high_water')} B since boot)"
                    )
                clk = x.get("clock") or {}
                if clk:
                    line += (
                        f"; clock: past-slot wakes +{clk.get('past_slot_wakes')}, wait timeouts "
                        f"+{clk.get('wait_timeouts')}, longest render "
                        f"{clk.get('render_max_ever_us')} us since boot "
                        f"(+{clk.get('render_max_ever_rose')}), lead {clk.get('lead_us')} us; "
                        f"audio update max {clk.get('update_max_us')} us, frame max "
                        f"{clk.get('frame_max_us')} us"
                    )
                out.append(line)
    return out


def md_lines(strict: dict[str, Any] | None) -> list[str]:
    """The section as markdown: a table (rule, result, worst, where, limit, waits on), then
    the tracks a rule left out, never silent."""
    rs = rows(strict)
    if not rs:
        return []
    lines = [
        f"**{title(strict)}**",
        "",
        "| rule | | worst | where | limit | waits on |",
        "|---|---|---|---|---|---|",
    ]
    for r in rs:
        issues = ", ".join(f"[blinky-firmware#{n}]({FW_ISSUES}{n})" for n in r.get("issues") or [])
        lines.append(
            f"| {r['rule']} | {MARK.get(r['status'], r['status'])} | {worst(r)} | "
            f"{where(r).replace('|', '/')} | {limit(r)} | {issues or '—'} |"
        )
    lines.append("")
    ex = left_out_lines(strict) + late_lines(strict)
    if ex:
        lines += [*(f"- {e}" for e in ex), ""]
    lines.append(
        "A warning never changes a status (owner, 2026-11-25); a rule blocks only once the owner "
        "sets its mode to block in blinky-server `testing/strict_rules.py`. A graded rule warns "
        "past its limit and blocks only past its block level."
    )
    return lines


def text_lines(strict: dict[str, Any] | None) -> list[str]:
    """The section as plain text, one line per rule (dev.py)."""
    rs = rows(strict)
    if not rs:
        return []
    lines = [f"{title(strict)}:"]
    for r in rs:
        issues = ", ".join(f"blinky-firmware#{n}" for n in r.get("issues") or [])
        detail = ", ".join(x for x in (worst(r), where(r)) if x)
        lines.append(
            f"  {r['rule']}: {TEXT.get(r['status'], r['status'])}"
            + (f" ({detail})" if detail else "")
            + f", limit {limit(r)}"
            + (f", waits on {issues}" if issues else "")
        )
    lines += [f"  {e}" for e in left_out_lines(strict) + late_lines(strict)]
    return lines


def _serial_at(c: dict[str, Any] | None) -> str:
    if c is None:
        return "n/a"
    if c.get("error"):
        return f"not read ({c['error']})"
    return (
        f"flaps {c.get('flaps')}, disconnects {c.get('disconnects')}, dropped "
        f"{c.get('dropped')} B / {c.get('dropped_lines')} lines"
    )


def serial_lines(serial: dict[str, Any] | None) -> list[str]:
    """The hardware checks' serial link counters per chip (blinky-server hardware_checks.serial_record;
    blinky-firmware#317, since boot), the strict rule serial_dropped's context: "87DE9B58: audio start
    flaps 2, disconnects 1, dropped 1520 B / 12 lines; end flaps 3, ...". n/a: the firmware doesn't
    report them (before #317) or the run stopped before that read."""
    out = []
    for dev, rec in sorted((serial or {}).items()):
        rec = rec or {}
        start, end = rec.get("audio_start"), rec.get("end")
        if start is None and end is None:
            out.append(f"{str(dev)[:8]}: n/a (not reported)")
            continue
        out.append(f"{str(dev)[:8]}: audio start {_serial_at(start)}; end {_serial_at(end)}")
    return out


def readiness_text(got: dict[str, Any]) -> list[str]:
    """GET /api/test/strict-rules as plain text: each rule's mode and streak (dev.py status)."""
    n = got.get("ready_after")
    out = [f"strict rules (ready to block after {n} builds in a row; the owner switches them):"]
    for rule, r in (got.get("readiness") or {}).items():
        tail = ": READY to block" if r.get("ready") and r.get("mode") == "warn" else ""
        broke = r.get("broken_by") or {}
        last = (
            f", last warning {str(broke.get('version') or broke.get('sha') or '?')[:24]}"
            if broke
            else ""
        )
        out.append(f"  {rule}: {r.get('mode')}, streak {r.get('streak')}/{n}{last}{tail}")
    return out
