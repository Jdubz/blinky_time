"""scripts/testbox/fleetwatch.py: the box watching the alerting host from outside."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import fleetwatch as fw

NODE = "obs-host"
URLS = {"prometheus": "http://p/-/healthy", "alertmanager": "http://a/-/healthy"}


def status(online: bool | None = True, backend: str = "Running") -> dict[str, Any]:
    peers = {} if online is None else {"x": {"HostName": NODE, "Online": online, "LastSeen": "t"}}
    return {"BackendState": backend, "Peer": peers}


def test_healthy_is_no_failure() -> None:
    assert fw.check(NODE, URLS, status(), lambda u: True) == (True, [])


def test_offline_node_and_failed_urls_are_named_without_addresses() -> None:
    on, fails = fw.check(NODE, URLS, status(False), lambda u: "a/" not in u)
    assert on and fails == [
        f"{NODE} is offline on the tailnet (last seen t)",
        "alertmanager health check failed",
    ]
    assert all("http" not in f for f in fails)
    assert fw.check(NODE, {}, status(None), lambda u: True)[1] == [
        f"{NODE} is not in this box's tailnet peer list"
    ]


def test_box_off_the_tailnet_checks_nothing() -> None:
    assert fw.check(NODE, URLS, status(False, backend="NeedsLogin"), lambda u: False) == (False, [])
    assert fw.step({"fails": 5}, False, [], "now") == ({"fails": 5}, "")


def test_three_failed_passes_open_once_then_recovery_comments() -> None:
    s: dict[str, Any] = {}
    actions = []
    for t in ("t1", "t2", "t3", "t4"):
        s, a = fw.step(s, True, ["down"], t)
        actions.append(a)
    assert actions == [
        "",
        "",
        "open",
        "",
    ]  # one dispatch per outage: no mention spam while it stays down
    assert s["since"] == "t1" and s["notified"]
    s, a = fw.step(s, True, [], "t5")
    assert a == "recovered" and s == {"fails": 0, "notified": False, "since": None}
    assert fw.step(s, True, [], "t6")[1] == ""  # healthy and never notified: nothing


def test_a_blip_never_files() -> None:
    s, a = fw.step({}, True, ["down"], "t1")
    s, a2 = fw.step(s, True, [], "t2")
    assert (a, a2) == ("", "") and s["fails"] == 0


def test_config_parsing(tmp_path: Path) -> None:
    p = tmp_path / "fleetwatch.env"
    p.write_text(
        '# c\nFLEETWATCH_NODE="n"\nFLEETWATCH_URLS=a=http://x/-/healthy, b=http://y/-/healthy\n'
    )
    cfg = fw.read_env(p)
    assert cfg["FLEETWATCH_NODE"] == "n"
    assert fw.parse_urls(cfg["FLEETWATCH_URLS"]) == {
        "a": "http://x/-/healthy",
        "b": "http://y/-/healthy",
    }


def test_open_dispatches_the_notify_payload(monkeypatch: Any) -> None:
    calls: list[tuple[list[str], str | None]] = []
    monkeypatch.setattr(fw, "gh", lambda args, stdin=None: calls.append((args, stdin)) or "")
    fw.notify_open("o/r", NODE, ["prometheus health check failed"], "t1")
    args, stdin = calls[0]
    assert args[:2] == ["api", "repos/o/r/dispatches"]
    body = json.loads(stdin or "")
    assert body["event_type"] == "triage-issue"
    p = body["client_payload"]
    assert p["action"] == "open" and p["key"] == fw.KEY and p["title"].endswith(f"] {fw.KEY}")
    assert "prometheus health check failed" in p["body"]


def test_recovery_comments_only_on_this_alerts_issue(monkeypatch: Any) -> None:
    calls: list[list[str]] = []
    listing = json.dumps(
        [{"number": 3, "title": "[triage:outage] Other/x"}, {"number": 7, "title": fw.TITLE}]
    )

    def fake(args: list[str], stdin: str | None = None) -> str:
        calls.append(args)
        return listing if args[:2] == ["issue", "list"] else ""

    monkeypatch.setattr(fw, "gh", fake)
    fw.comment_recovered("o/r", NODE)
    assert [c[:3] for c in calls[1:]] == [["issue", "comment", "7"]]
