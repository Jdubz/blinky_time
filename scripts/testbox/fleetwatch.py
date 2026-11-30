#!/usr/bin/env python3
"""Watch the alerting host from outside, and raise the alarm if it goes dark (docs/TEST_BOX.md "Alerts").

Every alert is evaluated on the alerting host: its Prometheus, Alertmanager and the triage agent that
emails the owner. That host can't report its own outage, and it always reads itself online on the
tailnet. So the box, which needs it anyway, checks it every 2 minutes (blinky-fleetwatch.timer):
- the host is online on the tailnet (`tailscale status --json`);
- each health URL answers 200.

After FAIL_RUNS failed passes in a row it sends one `repository_dispatch` (`triage-issue`) to the repo
with the triage notify workflow. That workflow files the issue as github-actions[bot], @mentioning the
owner: the same GitHub-email path every other alert takes, no new service. When the host is back, it
comments on that issue. If the box itself is off the tailnet it files nothing: the alerting host sees
the box go quiet and alerts on that (BlinkyTestBoxOffline).

Born of 2026-11-30, when the Spark's node key expired and the only alerts went where nobody saw them.

Config: ~/.config/blinky/fleetwatch.env. It names hosts and addresses, so it's private config, never in
this repo:
    FLEETWATCH_NODE=<the alerting host's Tailscale host name>
    FLEETWATCH_URLS=prometheus=http://<host>:<port>/-/healthy,alertmanager=http://<host>:<port>/-/healthy
    FLEETWATCH_REPO=<owner>/<repo>    # the repo with .github/workflows/triage-notify.yml
State: ~/.local/state/blinky/fleetwatch.json. Uses the box user's `gh` auth, as pr_queue.py does.
"""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

FAIL_RUNS = 3  # passes 2 min apart: an outage of 6 min files, a blip doesn't
KEY = "ObservabilityHostUnreachable/fleetwatch"  # triage's dedup key: "alertname/service"
TITLE = f"[triage:outage] {KEY}"  # the notify workflow requires the title to end with "] <key>"
LABEL = "triage/auto"
CONFIG = Path.home() / ".config/blinky/fleetwatch.env"
STATE = Path.home() / ".local/state/blinky/fleetwatch.json"


def read_env(path: Path) -> dict[str, str]:
    """KEY=value lines (quotes stripped), parsed, never sourced."""
    out: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip("'\"")
    return out


def parse_urls(raw: str) -> dict[str, str]:
    out = {}
    for item in raw.split(","):
        name, _, url = item.strip().partition("=")
        if name and url:
            out[name] = url
    return out


def tailscale_status() -> dict[str, Any]:
    r = subprocess.run(
        ["tailscale", "status", "--json"], capture_output=True, text=True, timeout=20, check=False
    )
    if r.returncode != 0:
        raise RuntimeError(f"tailscale status failed: {r.stderr.strip()[:200]}")
    return dict(json.loads(r.stdout))


def http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return bool(resp.status == 200)
    except Exception:  # noqa: BLE001 — any failure is "not healthy"
        return False


def check(
    node: str, urls: dict[str, str], status: dict[str, Any], probe: Callable[[str], bool]
) -> tuple[bool, list[str]]:
    """(box on the tailnet, failures). Failures name the check, never an address."""
    if status.get("BackendState") != "Running":
        return False, []
    peers = [p for p in (status.get("Peer") or {}).values() if p.get("HostName") == node]
    failures = []
    if not peers:
        failures.append(f"{node} is not in this box's tailnet peer list")
    elif not peers[0].get("Online"):
        failures.append(f"{node} is offline on the tailnet (last seen {peers[0].get('LastSeen')})")
    failures += [f"{name} health check failed" for name, url in urls.items() if not probe(url)]
    return True, failures


def gh(args: list[str], stdin: str | None = None) -> str:
    r = subprocess.run(
        ["gh", *args], input=stdin, capture_output=True, text=True, timeout=60, check=False
    )
    if r.returncode != 0:
        raise RuntimeError(
            f"gh {args[0]} {args[1] if len(args) > 1 else ''} failed: {r.stderr[:300]}"
        )
    return r.stdout


def notify_open(repo: str, node: str, failures: list[str], since: str) -> None:
    body = (
        f"The blinky test box can't reach the alerting host **{node}** "
        f"({FAIL_RUNS} checks in a row, 2 min apart, since {since}):\n\n"
        + "".join(f"- {f}\n" for f in failures)
        + "\nWhile it's down, no other alert can fire or notify. Check that the machine is powered and "
        "on the LAN, that it's online in the Tailscale admin console (key expiry disabled), then its "
        "Prometheus, Alertmanager and triage containers.\n\nFiled by blinky_time "
        "`scripts/testbox/fleetwatch.py` on the test box (blinky-fleetwatch.timer), from outside."
    )
    payload = {"action": "open", "key": KEY, "title": TITLE, "body": body}
    gh(
        ["api", f"repos/{repo}/dispatches", "--input", "-"],
        stdin=json.dumps({"event_type": "triage-issue", "client_payload": payload}),
    )


def comment_recovered(repo: str, node: str) -> None:
    issues = json.loads(
        gh(
            [
                "issue",
                "list",
                "-R",
                repo,
                "--state",
                "open",
                "--label",
                LABEL,
                "--json",
                "number,title",
            ]
        )
    )
    for i in issues:
        if str(i.get("title", "")).endswith(f"] {KEY}"):
            gh(
                [
                    "issue",
                    "comment",
                    str(i["number"]),
                    "-R",
                    repo,
                    "--body",
                    (
                        f"{node} is reachable again from the test box "
                        f"({datetime.now(UTC).isoformat(timespec='seconds')}). Close this once the "
                        "cause is understood."
                    ),
                ]
            )


def step(
    state: dict[str, Any], on_tailnet: bool, failures: list[str], now: str
) -> tuple[dict[str, Any], str]:
    """The next state and what to do: "", "open" or "recovered"."""
    if not on_tailnet:
        return state, ""
    if failures:
        fails = int(state.get("fails", 0)) + 1
        new = {**state, "fails": fails, "since": state.get("since") or now}
        if fails >= FAIL_RUNS and not state.get("notified"):
            return {**new, "notified": True}, "open"
        return new, ""
    return {"fails": 0, "notified": False, "since": None}, (
        "recovered" if state.get("notified") else ""
    )


def main() -> int:
    if not CONFIG.is_file():
        print(
            f"fleetwatch: no {CONFIG} (FLEETWATCH_NODE, FLEETWATCH_URLS, FLEETWATCH_REPO)",
            file=sys.stderr,
        )
        return 2
    cfg = read_env(CONFIG)
    missing = [
        k for k in ("FLEETWATCH_NODE", "FLEETWATCH_URLS", "FLEETWATCH_REPO") if not cfg.get(k)
    ]
    if missing:
        print(f"fleetwatch: {CONFIG} lacks {', '.join(missing)}", file=sys.stderr)
        return 2
    node, repo, urls = (
        cfg["FLEETWATCH_NODE"],
        cfg["FLEETWATCH_REPO"],
        parse_urls(cfg["FLEETWATCH_URLS"]),
    )
    state = json.loads(STATE.read_text()) if STATE.is_file() else {}
    now = datetime.now(UTC).isoformat(timespec="seconds")
    on_tailnet, failures = check(node, urls, tailscale_status(), http_ok)
    new, action = step(state, on_tailnet, failures, now)
    if action == "open":
        notify_open(repo, node, failures, str(new["since"]))
    elif action == "recovered":
        comment_recovered(repo, node)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(new) + "\n")
    print(
        "fleetwatch: box off the tailnet, nothing checked"
        if not on_tailnet
        else f"fleetwatch: {node} "
        + ("ok" if not failures else f"FAILING ({new['fails']}): {'; '.join(failures)}")
        + (f" -> {action}" if action else "")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
