"""The plugin-robustness tools (core 0.1.133) against a stand-in homeCore:
whats_wrong on /diagnostics, plugin health with its problems and instance,
the broker's connections and deny list, log search and summary, and rule
steps that weren't confirmed. Each also on an older core that lacks the
endpoint."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fakes import FakeHomeCore

from hc_mcp.chat import system_prompt
from hc_mcp.config import Config
from hc_mcp.homecore_client import HomeCoreClient
from hc_mcp.registry import BY_NAME
from hc_mcp.server_state import using_client
from hc_mcp.settings import Settings
from hc_mcp.tools import diagnosis, rules, system, troubleshooting


def run(coro):
    return asyncio.run(coro)


def _status(code: int, path: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", f"http://hc/api/v1{path}")
    return httpx.HTTPStatusError(
        str(code), request=request, response=httpx.Response(code, request=request)
    )


KNOCKED = {
    "code": "knocked_off",
    "state": "failing",
    "message": "Something else keeps connecting as plugin.hue.",
    "remedy": "Find it with the broker's connections.",
    "source": "homecore",
    "count": 120,
}
DUPLICATE = {
    "code": "duplicate_instance",
    "state": "failing",
    "message": "Two copies are running.",
    "source": "homecore",
    "count": 2,
}
SILENT = {"code": "silent", "state": "degraded", "message": "No device heard from.",
          "source": "homecore", "count": 2}  # fmt: skip

PLUGINS = [
    {"plugin_id": "plugin.zwave", "name": "Z-Wave", "status": "active", "enabled": True,
     "health": {"state": "degraded", "problems": [SILENT]}},
    {"plugin_id": "plugin.hue", "name": "Hue", "status": "active", "enabled": True,
     "health": {"state": "failing", "problems": [KNOCKED, DUPLICATE],
                "remediation": {"last_restart_at": "2026-12-05T10:00:00Z",
                                "reason": "kept being knocked off",
                                "result": "knock_offs_continued"}},
     "instance": {"instance_id": "a1", "pid": 7, "connects": 40, "replaced": 39,
                  "dropped_commands": 3, "diagnostics": {"bridge": "ok"},
                  "copies": [{"instance_id": "a1", "pid": 7},
                             {"instance_id": "b2", "pid": 9}]}},
    {"plugin_id": "plugin.lutron", "name": "Lutron", "status": "active", "enabled": True,
     "health": {"state": "ok", "problems": []}, "instance": {"pid": 5, "connects": 1}},
    {"plugin_id": "plugin.old", "name": "Old", "status": "offline", "enabled": False,
     "health": {"state": "ok", "problems": []}},
]  # fmt: skip


class RobustHomeCore(FakeHomeCore):
    """The 0.1.133 endpoints. Set ``missing`` to answer one with a status."""

    def __init__(self) -> None:
        super().__init__()
        self.missing: dict[str, int] = {}
        self.calls: list[tuple] = []
        self.plugins = PLUGINS
        self.alerts: list[dict] = [{"id": "a-1", "message": "Basement wet"}]
        self.log_lines = [
            {"timestamp": "t1", "level": "WARN", "target": "hc_hue", "message": "bridge timeout"},
            {"timestamp": "t2", "level": "WARN", "target": "hc_hue", "message": "Bridge Timeout"},
            {"timestamp": "t3", "level": "ERROR", "target": "hc_core", "message": "rule failed"},
            {"timestamp": "t4", "level": "WARN", "target": "hc_hue", "message": "bridge timeout"},
        ]
        # In /diagnostics' recent, after the four above (it's newest first).
        self.older_lines = [
            {"timestamp": f"t0.{i}", "level": "WARN", "target": "hc_x", "message": "old"}
            for i in range(3)
        ]
        #: Answer /logs as core 0.1.133 does.
        self.new_logs = False
        self.connections = {
            "live": [
                {"id": 41, "client_id": "plugin.hue", "peer": "127.0.0.1:53422",
                 "connected_at": "2026-12-05T10:00:02Z", "login": "accepted",
                 "replaced": False, "knock_offs": 120},
                {"id": 12, "client_id": "plugin.lutron", "peer": "127.0.0.1:50000",
                 "connected_at": "2026-12-05T09:00:00Z", "replaced": False, "knock_offs": 0},
            ],
            "recent": [
                {"id": 40, "client_id": "plugin.hue", "peer": "172.18.0.4:40112",
                 "connected_at": "2026-12-05T10:00:00Z", "closed_at": "2026-12-05T10:00:02Z",
                 "replaced": True, "knock_offs": 120, "reason": "knocked off"},
                {"id": 39, "client_id": "stray", "peer": "10.0.0.9:1", "login": "denied",
                 "connected_at": "2026-12-05T09:59:00Z", "replaced": False, "knock_offs": 0},
            ],
            "knocked_off": [{"client_id": "plugin.hue", "count": 120,
                             "first": "2026-12-05T09:56:00Z", "last": "2026-12-05T10:00:02Z"}],
            "knocked_off_window_secs": 1800,
            "deny_enforced": True,
        }  # fmt: skip

    def _check(self, path: str) -> None:
        self.calls.append(("GET", path))
        if path in self.missing:
            raise _status(self.missing[path], path)

    async def system_status(self) -> dict:
        return {"uptime_seconds": 100, "version": "0.1.133"}

    async def list_plugins(self) -> list[dict]:
        return self.plugins

    async def get(self, path: str, **params):
        self._check(path)
        if path == "/alerts":
            return self.alerts
        raise AssertionError(path)

    async def diagnostics(self) -> dict:
        self._check("/diagnostics")
        return {
            "generated_at": "2026-12-05T10:01:00Z",
            "core": {"version": "0.1.133", "started_at": "x", "uptime_secs": 100},
            "summary": ["Hue is being knocked off the broker by another connection."],
            # homeCore lists only the plugins that aren't ok.
            "plugins": [p for p in PLUGINS if p["health"]["state"] != "ok"],
            "broker": {"available": True, "knocked_off": self.connections["knocked_off"],
                       "deny": {"enforced": True, "entries": []}},
            # Newest first.
            "logs": {"counts": {"warn": 3, "error": 1},
                     "recent": list(reversed(self.log_lines)) + self.older_lines},
            "silent_devices": [{"plugin_id": "plugin.zwave", "devices": [
                {"device_id": f"zw_{i}", "name": f"Node {i}", "last_seen": "t"}
                for i in range(7)]}],
            "commands": {"unconfirmed": [{"device_id": f"hue_{i}"} for i in range(12)],
                         "failed": []},
            "rule_steps": [{"rule_id": "r1", "rule_name": "Porch", "run_at": "t",
                            "step": "Turn on Porch", "step_index": 0,
                            "action_type": "SetDeviceState", "status": "warning",
                            "message": "no state change followed"}],
            "restarts": [],
        }  # fmt: skip

    async def logs(self, **kwargs) -> dict:
        self._check("/logs")
        self.calls.append(("logs", kwargs))
        if self.new_logs:
            # Core 0.1.133: it matched q itself, and says `persisted`.
            return {"count": len(self.log_lines), "lines": self.log_lines,
                    "persisted": bool(kwargs.get("persisted"))}  # fmt: skip
        return {"count": len(self.log_lines), "lines": self.log_lines}

    async def logs_summary(self, since_secs=None, level=None, persisted=None) -> dict:
        self._check("/logs/summary")
        self.calls.append(("summary", since_secs, level, persisted))
        return {
            "window_secs": since_secs,
            "groups": [
                {"level": "ERROR", "target": "hc_core", "message": "rule failed", "count": 1},
                {"level": "WARN", "target": "hc_hue", "message": "bridge timeout", "count": 30},
            ],
        }

    async def broker_connections(self) -> dict:
        self._check("/broker/connections")
        return self.connections

    async def broker_deny_list(self) -> dict:
        self._check("/broker/deny")
        return {"enforced": True, "entries": []}

    async def broker_deny_add(self, body: dict) -> dict:
        self.calls.append(("POST", "/broker/deny", body))
        return {"id": "deny-1", **body, "enforced": True}

    async def broker_deny_remove(self, deny_id: str) -> dict:
        self.calls.append(("DELETE", f"/broker/deny/{deny_id}"))
        if deny_id in self.missing:
            raise _status(self.missing[deny_id], f"/broker/deny/{deny_id}")
        return {"ok": True}

    async def automation_history(self, rule_id: str, limit=None) -> list[dict]:
        return [
            {"run": 1, "actions": [{"index": 0, "description": "Porch on",
                                     "outcome": {"status": "ok"}, "confirmation": "confirmed"}]},
            {"run": 2, "actions": [
                {"index": 0, "description": "Porch on",
                 "outcome": {"status": "warning",
                             "message": "no state change followed within 5 s: Porch"},
                 "confirmation": "unconfirmed"},
                {"index": 1, "description": "Wait", "outcome": {"status": "ok"}},
            ]},
        ]  # fmt: skip


# ── whats_wrong ───────────────────────────────────────────────────────────


def test_whats_wrong_puts_the_summary_first_and_the_worst_plugin_next():
    hc = RobustHomeCore()
    with using_client(hc):
        out = run(diagnosis.whats_wrong())
    keys = list(out)
    assert keys[0] == "summary"
    assert out["summary"] == ["Hue is being knocked off the broker by another connection."]
    assert [p["plugin_id"] for p in out["plugins"]] == ["plugin.hue", "plugin.zwave"]
    hue = out["plugins"][0]
    assert hue["flags"] == ["duplicate_instance", "knocked_off"]
    assert hue["remediation"]["result"] == "knock_offs_continued"
    assert hue["instance"]["pid"] == 7 and len(hue["instance"]["copies"]) == 2
    assert out["plugins"][1]["flags"] == ["silent"]
    # /diagnostics lists only unwell plugins: no list of ok ones is promised.
    assert "plugins_ok" not in out
    assert out["broker"]["knocked_off"][0]["client_id"] == "plugin.hue"
    # Long lists are cut short, saying by how much; empty ones left out.
    assert out["commands"]["unconfirmed"]["count"] == 12
    assert len(out["commands"]["unconfirmed"]["items"]) == 10
    assert out["commands"]["unconfirmed"]["more"] == 2
    assert "failed" not in out["commands"]
    assert out["silent_devices"][0]["more"] == 2
    assert "restarts" not in out
    assert out["rule_steps"]["count"] == 1
    step = out["rule_steps"]["items"][0]
    assert (step["step"], step["step_index"], step["action_type"]) == (
        "Turn on Porch",
        0,
        "SetDeviceState",
    )
    # The newest five, as homeCore sends them: newest first.
    assert [ln["timestamp"] for ln in out["logs"]["recent"]] == ["t4", "t3", "t2", "t1", "t0.0"]


def test_whats_wrong_on_an_older_core_falls_back_and_says_so():
    hc = RobustHomeCore()
    hc.missing["/diagnostics"] = 404
    with using_client(hc):
        out = run(diagnosis.whats_wrong())
    assert "older than 0.1.133" in out["note"]
    assert [p["plugin_id"] for p in out["plugins"]] == ["plugin.hue", "plugin.zwave"]
    assert out["summary"][0].startswith("plugin.hue is failing: Something else")
    assert out["summary"][-1] == "1 alert raised"
    assert out["alerts"]["items"] == hc.alerts


def test_whats_wrong_without_admin_falls_back_too_and_survives_no_alerts():
    hc = RobustHomeCore()
    hc.missing["/diagnostics"] = 403
    hc.missing["/alerts"] = 403
    with using_client(hc):
        out = run(diagnosis.whats_wrong())
    assert "admins" in out["note"]
    assert "alerts" not in out


def test_whats_wrong_passes_other_failures_on():
    hc = RobustHomeCore()
    hc.missing["/diagnostics"] = 500
    with using_client(hc), pytest.raises(httpx.HTTPStatusError):
        run(diagnosis.whats_wrong())


# ── plugin_health ─────────────────────────────────────────────────────────


def test_plugin_health_reads_health_and_flags_what_loses_commands():
    hc = RobustHomeCore()
    with using_client(hc):
        out = run(diagnosis.plugin_health())
    # Failing before degraded.
    assert [r["plugin_id"] for r in out["attention"]] == ["plugin.hue", "plugin.zwave"]
    hue = out["attention"][0]
    assert hue["health"] == "failing"
    assert [p["code"] for p in hue["problems"]] == ["knocked_off", "duplicate_instance"]
    assert hue["flags"] == ["duplicate_instance", "knocked_off"]
    assert hue["instance"]["replaced"] == 39
    assert hue["instance"]["dropped_commands"] == 3
    assert hue["remediation"]["reason"] == "kept being knocked off"
    assert out["ok"] == ["plugin.lutron", "plugin.old"]


def test_plugin_health_flags_unconfirmed_commands():
    hc = RobustHomeCore()
    hc.plugins = [
        {"plugin_id": "plugin.wled", "status": "active", "enabled": True,
         "health": {"state": "degraded", "problems": [
             {"code": "unconfirmed", "state": "degraded", "message": "3 of 10 lost",
              "source": "homecore", "count": 3}]}},
    ]  # fmt: skip
    with using_client(hc):
        out = run(diagnosis.plugin_health())
    assert out["attention"][0]["flags"] == ["unconfirmed"]
    # A single connection is no news.
    assert "instance" not in out["attention"][0]


# ── broker ────────────────────────────────────────────────────────────────


def test_broker_diagnose_reads_the_connections():
    hc = RobustHomeCore()
    hc.connections["live"].append(dict(hc.connections["live"][0], id=42))
    with using_client(hc):
        out = run(system.broker_diagnose())
    assert out["source"] == "broker"
    assert out["live"] == 3
    assert out["duplicate_client_ids"] == ["plugin.hue"]
    assert out["knocked_off"][0]["count"] == 120
    assert out["replaced"] == [
        {"client_id": "plugin.hue", "peer": "172.18.0.4:40112",
         "connected_at": "2026-12-05T10:00:00Z", "closed_at": "2026-12-05T10:00:02Z",
         "reason": "knocked off"}
    ]  # fmt: skip
    assert out["refused"][0]["client_id"] == "stray"
    assert out["broker_likely_healthy"] is False
    assert "plugin.hue" in out["advice"][0]


def test_broker_diagnose_with_nothing_wrong():
    hc = RobustHomeCore()
    hc.connections.update(live=hc.connections["live"][:1], recent=[], knocked_off=[])
    with using_client(hc):
        out = run(system.broker_diagnose())
    assert out["broker_likely_healthy"] is True
    assert out["advice"] == ["Nothing wrong with the broker's connections."]


@pytest.mark.parametrize(("code", "words"), [(404, "older"), (503, "external"), (403, "admins")])
def test_broker_diagnose_falls_back_to_heartbeats(code, words):
    hc = RobustHomeCore()
    hc.missing["/broker/connections"] = code
    with using_client(hc):
        out = run(system.broker_diagnose())
    assert out["source"] == "heartbeats"
    assert words in out["note"]
    assert out["plugins"]["active"] == 3
    assert out["broker_likely_healthy"] is True


def test_broker_connections_narrows_to_one_client_id():
    hc = RobustHomeCore()
    with using_client(hc):
        out = run(system.broker_connections(client_id="plugin.hue", recent=5))
    assert [c["id"] for c in out["live"]] == [41]
    assert [c["id"] for c in out["recent"]] == [40]
    assert out["deny_enforced"] is True
    with using_client(hc):
        assert run(system.broker_connections(recent=0))["recent"] == []


def test_broker_connections_explains_an_external_broker():
    hc = RobustHomeCore()
    hc.missing["/broker/connections"] = 503
    with using_client(hc), pytest.raises(RuntimeError, match="external"):
        run(system.broker_connections())


def test_broker_deny_lists_without_write_but_changes_need_broker(monkeypatch):
    monkeypatch.setenv("HC_MCP_ALLOW_WRITE", "plugin_actions")
    hc = RobustHomeCore()
    tool = BY_NAME["broker_deny"].mcp_callable()
    with using_client(hc):
        assert run(tool(action="list")) == {"enforced": True, "entries": []}
        with pytest.raises(PermissionError, match="broker"):
            run(tool(action="add", client_id="plugin.hue", peer="172.18.0.4"))
        with pytest.raises(PermissionError, match="broker"):
            run(tool(action="remove", deny_id="deny-1"))
    assert not [c for c in hc.calls if c[0] in ("POST", "DELETE")]


def test_broker_deny_adds_and_removes(monkeypatch):
    monkeypatch.setenv("HC_MCP_ALLOW_WRITE", "broker")
    hc = RobustHomeCore()
    with using_client(hc):
        got = run(system.broker_deny("add", client_id="plugin.hue", peer="172.18.0.4",
                                     duration_secs=10, reason="old copy"))  # fmt: skip
        run(system.broker_deny("remove", deny_id="deny-1"))
        with pytest.raises(ValueError):
            run(system.broker_deny("add"))
        with pytest.raises(ValueError):
            run(system.broker_deny("remove"))
        with pytest.raises(ValueError):
            run(system.broker_deny("purge"))
        hc.missing["deny-9"] = 404
        with pytest.raises(RuntimeError, match="expired"):
            run(system.broker_deny("remove", deny_id="deny-9"))
    assert got["id"] == "deny-1"
    assert hc.calls[0] == (
        "POST",
        "/broker/deny",
        # The duration is kept within what homeCore takes.
        {"duration_secs": 60, "client_id": "plugin.hue", "peer": "172.18.0.4",
         "reason": "old copy"},
    )  # fmt: skip
    assert hc.calls[1] == ("DELETE", "/broker/deny/deny-1")


def test_the_broker_and_diagnosis_tools_are_admin_reads():
    for name in ("broker_connections", "broker_deny", "log_summary"):
        assert BY_NAME[name].admin_only and not BY_NAME[name].chat, name
    for name in ("whats_wrong", "broker_connections", "broker_deny", "log_summary"):
        assert not BY_NAME[name].mutates, name
    assert BY_NAME["whats_wrong"].chat


# ── logs ──────────────────────────────────────────────────────────────────


def test_log_tools_pass_q_and_persisted_and_filter_q_themselves():
    hc = RobustHomeCore()
    with using_client(hc):
        out = run(troubleshooting.plugin_logs("plugin.hue", q="bridge timeout", persisted=True))
    args = next(c[1] for c in hc.calls if c[0] == "logs")
    assert args["q"] == "bridge timeout" and args["persisted"] is True
    # An older core ignores q, so the tool filters too, not minding case.
    assert [ln["timestamp"] for ln in out["lines"]] == ["t1", "t2", "t4"]
    with using_client(hc):
        run(troubleshooting.find_recent_errors(q="rule"))
    args = [c[1] for c in hc.calls if c[0] == "logs"][-1]
    assert args["level"] == "warn" and args["persisted"] is None


def test_an_older_core_q_matches_fields_too_trimmed_and_asks_for_the_most_lines():
    hc = RobustHomeCore()
    hc.log_lines = [
        *hc.log_lines,
        {"timestamp": "t5", "level": "WARN", "target": "hc_core", "message": "no reply",
         "fields": {"device_id": "hue_bridge_timeout_lamp"}},
    ]  # fmt: skip
    with using_client(hc):
        out = run(troubleshooting.core_logs(lines=3, q="  Bridge_Timeout "))
    args = next(c[1] for c in hc.calls if c[0] == "logs")
    assert args["q"] == "Bridge_Timeout"
    assert args["limit"] == troubleshooting.MAX_LINES
    assert [ln["timestamp"] for ln in out["lines"]] == ["t5"]
    with using_client(hc):
        out = run(troubleshooting.core_logs(lines=2, q="bridge timeout"))
    # The newest of what matched, at most `lines`.
    assert [ln["timestamp"] for ln in out["lines"]] == ["t2", "t4"]


def test_a_newer_core_q_is_left_to_core():
    hc = RobustHomeCore()
    hc.new_logs = True
    with using_client(hc):
        out = run(troubleshooting.core_logs(q="porch"))
    # Core matched q (message or any field): nothing is dropped here.
    assert out["count"] == len(hc.log_lines)
    assert next(c[1] for c in hc.calls if c[0] == "logs")["q"] == "porch"
    with using_client(hc):
        out = run(troubleshooting.core_logs(q="   "))
    assert [c[1] for c in hc.calls if c[0] == "logs"][-1]["q"] is None


def test_log_summary_reads_the_summary_most_frequent_first():
    hc = RobustHomeCore()
    with using_client(hc):
        out = run(troubleshooting.log_summary(since_secs=10, level="error"))
    assert ("summary", 60, "error", None) in hc.calls
    assert [g["count"] for g in out["groups"]] == [30, 1]
    with using_client(hc):
        run(troubleshooting.log_summary(persisted=True))
    assert hc.calls[-1] == ("summary", 3600, "warn", True)


def test_log_summary_keeps_a_groups_plugin_id():
    hc = RobustHomeCore()
    with using_client(hc):
        got = run(troubleshooting.log_summary())
    assert all("plugin_id" not in g for g in got["groups"])

    async def with_plugin(**_kw):
        return {"window_secs": 3600, "groups": [
            {"level": "WARN", "target": "hc_hue", "message": "x", "count": 2,
             "plugin_id": "plugin.hue"},
            {"level": "WARN", "target": "hc_core", "message": "y", "count": 1},
        ]}  # fmt: skip

    hc.logs_summary = with_plugin
    with using_client(hc):
        got = run(troubleshooting.log_summary())
    assert got["groups"][0]["plugin_id"] == "plugin.hue"
    assert "plugin_id" not in got["groups"][1]


def test_the_older_core_summary_groups_by_plugin_too():
    hc = RobustHomeCore()
    hc.missing["/logs/summary"] = 404
    hc.log_lines = [
        {"timestamp": "t1", "level": "WARN", "target": "sdk", "message": "lost",
         "fields": {"plugin_id": "plugin.hue"}},
        {"timestamp": "t2", "level": "WARN", "target": "sdk", "message": "lost",
         "fields": {"plugin_id": "plugin.wled"}},
        {"timestamp": "t3", "level": "WARN", "target": "sdk", "message": "lost"},
    ]  # fmt: skip
    with using_client(hc):
        out = run(troubleshooting.log_summary())
    assert [g.get("plugin_id") for g in out["groups"]] == ["plugin.hue", "plugin.wled", None]
    assert "plugin_id" not in out["groups"][2]


def test_log_summary_on_an_older_core_groups_lines_itself():
    hc = RobustHomeCore()
    hc.missing["/logs/summary"] = 404
    with using_client(hc):
        out = run(troubleshooting.log_summary())
    assert "older than 0.1.133" in out["note"]
    top = out["groups"][0]
    assert (top["message"], top["count"], top["first"], top["last"]) == (
        "bridge timeout",
        2,
        "t1",
        "t4",
    )
    assert next(c[1] for c in hc.calls if c[0] == "logs")["since"].endswith("Z")


def test_log_summary_for_a_key_that_is_not_an_admin():
    hc = RobustHomeCore()
    hc.missing["/logs/summary"] = 403
    with using_client(hc), pytest.raises(PermissionError, match="users:write"):
        run(troubleshooting.log_summary())


# ── rules ─────────────────────────────────────────────────────────────────


def test_rule_firings_marks_steps_that_were_not_confirmed():
    hc = RobustHomeCore()
    with using_client(hc):
        runs = run(rules.rule_firings("r1"))
    assert "step_problems" not in runs[0]
    assert runs[1]["step_problems"] == [
        {"index": 0, "description": "Porch on", "status": "warning",
         "confirmation": "unconfirmed",
         "message": "no state change followed within 5 s: Porch"}
    ]  # fmt: skip


def test_rule_firings_lists_pending_steps_apart_not_as_problems():
    hc = RobustHomeCore()

    async def history(rule_id, limit=None):
        return [{"run": 3, "actions": [
            {"index": 0, "description": "Porch on", "outcome": {"status": "ok"},
             "confirmation": "pending"},
        ]}]  # fmt: skip

    hc.automation_history = history
    with using_client(hc):
        runs = run(rules.rule_firings("r1"))
    assert "step_problems" not in runs[0]
    assert runs[0]["steps_awaiting"] == [
        {"index": 0, "description": "Porch on", "status": "ok", "confirmation": "pending"}
    ]


# ── the HTTP calls themselves ─────────────────────────────────────────────


def test_the_client_asks_the_right_urls():
    seen: list[tuple[str, str]] = []

    def answer(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, str(req.url).removeprefix("http://hc/api/v1")))
        return httpx.Response(204 if req.method == "DELETE" else 200, json={})

    c = HomeCoreClient(Config(base_url="http://hc", api_key="k", timeout_secs=1))
    c._client = httpx.AsyncClient(
        base_url="http://hc/api/v1", transport=httpx.MockTransport(answer)
    )

    async def go():
        await c.logs(level="warn", q="hue bridge", persisted=True, limit=5)
        await c.logs(level="warn")
        await c.logs_summary(since_secs=600, level="warn")
        await c.logs_summary(since_secs=600, level="warn", persisted=True)
        await c.diagnostics()
        await c.broker_connections()
        await c.broker_deny_list()
        await c.broker_deny_add({"client_id": "plugin.hue"})
        assert await c.broker_deny_remove("deny/1") == {"ok": True}

    run(go())
    assert seen == [
        ("GET", "/logs?level=warn&limit=5&q=hue+bridge&persisted=true"),
        ("GET", "/logs?level=warn"),
        ("GET", "/logs/summary?since_secs=600&level=warn"),
        ("GET", "/logs/summary?since_secs=600&level=warn&persisted=true"),
        ("GET", "/diagnostics"),
        ("GET", "/broker/connections"),
        ("GET", "/broker/deny"),
        ("POST", "/broker/deny"),
        ("DELETE", "/broker/deny/deny%2F1"),
    ]


# ── the Assistant ─────────────────────────────────────────────────────────


def test_the_assistant_is_pointed_at_whats_wrong_only_when_it_has_it():
    from fakes import ADMIN

    with_it = system_prompt(caller=ADMIN, tools=[BY_NAME["whats_wrong"]], settings=Settings(),
                            units=None)  # fmt: skip
    again = system_prompt(caller=ADMIN, tools=[BY_NAME["whats_wrong"]], settings=Settings(),
                          units=None)  # fmt: skip
    without = system_prompt(caller=ADMIN, tools=[], settings=Settings(), units=None)
    assert "call whats_wrong first" in with_it
    assert "whats_wrong" not in without
    assert with_it == again
