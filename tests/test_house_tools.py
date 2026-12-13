"""The 0.2.2 tools: more of the house to read, modes, timers, running a
rule, groups, and changing the house setup, each on the right endpoint and
each that reaches a lock gated for security."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fakes import FakeHomeCore

from hc_mcp import security
from hc_mcp.registry import BY_NAME, HOUSE_SETUP
from hc_mcp.server_state import using_client
from hc_mcp.tools import house, operations, setup

ROTATION = "0b5a1f1e-0000-4000-8000-00000000a1a1"
LOCK_ROTATION = "0b5a1f1e-0000-4000-8000-00000000b2b2"


def run(coro):
    return asyncio.run(coro)


def _missing(path: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", f"http://hc/api/v1{path}")
    return httpx.HTTPStatusError(
        "404", request=request, response=httpx.Response(404, request=request)
    )


class HouseHomeCore(FakeHomeCore):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[str, str, dict | None]] = []
        self.paths: dict[str, object] = {
            "/modes": [
                {
                    "config": {"id": "core.mode_night", "name": "Night", "kind": "solar",
                               "on_event": "Sunset", "off_event": "Sunrise",
                               "on_offset_minutes": 0, "off_offset_minutes": 0},
                    "state": {"attributes": {"on": True}},
                    "definition": None,
                },
                {
                    "config": {"id": "core.mode_guests", "name": "Guests", "kind": "manual"},
                    "state": {"attributes": {"on": False}},
                    "definition": None,
                },
            ],
            "/glue": [
                {"device_id": "core.timer_tea", "device_type": "timer", "name": "Tea",
                 "attributes": {"state": "idle"}},
            ],
            "/scenes/scene-lockup": self.scenes[1],
            "/scenes/scene-night": self.scenes[0],
            f"/rotations/{LOCK_ROTATION}": {"id": LOCK_ROTATION, "device_id": "lock.front"},
            f"/rotations/{ROTATION}": {"id": ROTATION, "device_id": "light.lamp"},
            "/alert-rules": [
                {"id": "ar-door", "name": "Door open late", "device_ids": ["lock.front"],
                 "attribute": "locked", "value": False},
                {"id": "ar-lamp", "name": "Lamp on late", "device_ids": ["light.lamp"],
                 "attribute": "on", "value": True},
            ],
            "/alert-ignores": [],
            "/automations/groups": [
                {"id": "g-1", "name": "Holiday", "rule_ids": ["rule-1", "rule-lock"]},
            ],
            "/automations/groups/g-1": {"id": "g-1", "name": "Holiday", "rule_ids": ["rule-lock"]},
            "/automations/groups/g-2": {"id": "g-2", "name": "Lamps", "rule_ids": ["rule-1"]},
            "/calendars": [{"id": "bins"}, {"id": "holidays"}],
            "/calendars/bins/events": {"events": [
                {"summary": "Recycling", "start": "2026-12-16T07:00:00Z"}]},
            "/calendars/holidays/events": {"events": [
                {"summary": "Christmas", "start": "2026-12-25T00:00:00Z"}]},
            "/devices/removed": [{"device_id": "hue.old", "plugin_id": "plugin.hue"}],
            "/notify/channels": {"channels": ["pushover"]},
        }  # fmt: skip
        self.rules["rule-lock"] = {
            "id": "rule-lock",
            "name": "Unlock at 7",
            "actions": [{"SetDeviceState": {"device_id": "lock.front"}}],
        }
        self.got: list[tuple[str, dict]] = []

    async def get(self, path: str, **params):
        self.got.append((path, params))
        if path not in self.paths:
            raise _missing(path)
        return self.paths[path]

    async def send(self, method: str, path: str, body: dict | None = None):
        self.sent.append((method, path, body))
        return {"ok": True}

    async def list_automations(self) -> list[dict]:
        return list(self.rules.values())

    async def list_rotations(self) -> list[dict]:
        return [self.paths[f"/rotations/{ROTATION}"], self.paths[f"/rotations/{LOCK_ROTATION}"]]


# ── reading ───────────────────────────────────────────────────────────────


def test_modes_say_which_are_on_and_how_they_follow_the_sun():
    with using_client(HouseHomeCore()):
        got = run(house.list_modes())
    assert got[0] == {
        "id": "core.mode_night", "name": "Night", "kind": "solar", "on": True,
        "on_event": "Sunset", "off_event": "Sunrise",
        "on_offset_minutes": 0, "off_offset_minutes": 0,
    }  # fmt: skip
    assert got[1] == {"id": "core.mode_guests", "name": "Guests", "kind": "manual", "on": False}


def test_a_scene_says_what_it_sets_by_name():
    with using_client(HouseHomeCore()):
        got = run(house.get_scene("scene-lockup"))
    assert got["devices"] == [
        {"device_id": "lock.front", "name": "Front door lock", "missing": False,
         "state": {"locked": True}},
    ]  # fmt: skip


def test_calendar_events_come_from_every_calendar_in_order():
    hc = HouseHomeCore()
    with using_client(hc):
        got = run(house.calendar_events(days=30))
        assert [e["summary"] for e in got] == ["Recycling", "Christmas"]
        assert run(house.calendar_events(calendar_id="bins"))[0]["calendar"] == "bins"
        with pytest.raises(ValueError, match="bins, holidays"):
            run(house.calendar_events(calendar_id="school"))
    path, params = hc.got[1]
    assert path == "/calendars/bins/events" and params["from"] < params["to"]


def test_rule_groups_name_their_automations():
    with using_client(HouseHomeCore()):
        got = run(house.list_rule_groups())
    assert got == [
        {"id": "g-1", "name": "Holiday", "automations": [
            {"id": "rule-1", "name": "Good night"}, {"id": "rule-lock", "name": "Unlock at 7"}]},
    ]  # fmt: skip


def test_the_other_reads_pass_homecore_through():
    with using_client(HouseHomeCore()):
        assert run(house.list_helpers())[0]["id"] == "core.timer_tea"
        assert run(house.list_alert_rules())["ignores"] == []
        assert run(house.removed_devices())[0]["device_id"] == "hue.old"
        assert run(house.notify_channels()) == ["pushover"]


# ── modes, timers, rules, groups ──────────────────────────────────────────


def test_modes_timers_rules_and_groups_go_to_the_right_endpoints():
    hc = HouseHomeCore()
    with using_client(hc):
        run(operations.set_mode("core.mode_guests", on=True))
        run(operations.timer("core.timer_tea", "start", duration_secs=240))
        run(operations.timer("core.timer_tea", "cancel"))
        run(operations.run_rule("rule-1", checks=False))
        run(operations.set_rule_group("g-1", enabled=False))
    assert hc.sent == [
        ("PATCH", "/devices/core.mode_guests/state", {"on": True}),
        ("PATCH", "/devices/core.timer_tea/state", {"command": "start", "duration_secs": 240}),
        ("PATCH", "/devices/core.timer_tea/state", {"command": "cancel"}),
        ("POST", "/automations/rule-1/run", {"checks": False}),
        ("POST", "/automations/groups/g-1/disable", None),
    ]


@pytest.mark.parametrize(
    "call",
    [
        lambda: operations.set_mode("light.lamp", on=True),
        lambda: operations.timer("core.switch_x", "start"),
        lambda: operations.timer("core.timer_tea", "explode"),
        lambda: operations.timer("core.timer_tea", "extend"),
        lambda: operations.timer("core.timer_tea", "pause", duration_secs=5),
        lambda: operations.timer("core.timer_tea", "start", duration_secs=0),
    ],
)
def test_wrong_mode_and_timer_calls_are_refused_before_homecore(call):
    hc = HouseHomeCore()
    with using_client(hc), pytest.raises(ValueError):
        run(call())
    assert hc.sent == []


# ── house setup ───────────────────────────────────────────────────────────


def test_house_setup_goes_to_the_right_endpoints():
    hc = HouseHomeCore()
    with using_client(hc):
        run(setup.update_device("light.lamp", name="Reading lamp", room="living_room"))
        run(setup.update_device("light.lamp", room=""))
        run(setup.bring_back_device("hue.old"))
        run(setup.save_scene("Movie", {"light.lamp": {"on": False}}))
        run(setup.save_scene("Movie", {"light.lamp": {"on": True}}, scene_id="s-1"))
        run(setup.delete_scene("s-1"))
        rotation = {"name": "Deck", "device_id": "wled.deck", "choices": [{"command": {}}],
                    "id": "drop-me", "now": {}}  # fmt: skip
        run(setup.save_rotation(rotation))
        run(setup.delete_rotation(ROTATION))
        run(setup.create_helper("timer", "Garage close!", {"duration_secs": 300}))
        run(setup.update_helper("core.timer_garage_close", {"duration_secs": 600}))
        run(setup.delete_helper("core.timer_garage_close"))
        rule = {"name": "Lamp late", "device_ids": ["light.lamp"], "attribute": "on",
                "value": True}  # fmt: skip
        run(setup.save_alert_rule(rule, rule_id="ar-lamp"))
        run(setup.delete_alert_rule("ar-lamp"))
        run(setup.ignore_alerts({"kind": "low_battery", "device_id": "light.lamp"}))
        run(setup.unignore_alerts("ig-1"))
    assert hc.sent == [
        ("PATCH", "/devices/light.lamp", {"name": "Reading lamp", "area": "living_room"}),
        ("PATCH", "/devices/light.lamp", {"area": None}),
        ("DELETE", "/devices/removed/hue.old", None),
        ("POST", "/scenes", {"name": "Movie", "states": {"light.lamp": {"on": False}}}),
        ("PUT", "/scenes/s-1", {"name": "Movie", "states": {"light.lamp": {"on": True}}}),
        ("DELETE", "/scenes/s-1", None),
        ("POST", "/rotations",
         {"name": "Deck", "device_id": "wled.deck", "choices": [{"command": {}}]}),
        ("DELETE", f"/rotations/{ROTATION}", None),
        ("POST", "/glue", {"type": "timer", "id": "core.timer_garage_close",
                           "name": "Garage close!", "config": {"duration_secs": 300}}),
        ("PATCH", "/glue/core.timer_garage_close", {"config": {"duration_secs": 600}}),
        ("DELETE", "/glue/core.timer_garage_close", None),
        ("PUT", "/alert-rules/ar-lamp", rule),
        ("DELETE", "/alert-rules/ar-lamp", None),
        ("POST", "/alert-ignores", {"kind": "low_battery", "device_id": "light.lamp"}),
        ("DELETE", "/alert-ignores/ig-1", None),
    ]  # fmt: skip


def test_a_device_update_cannot_change_whether_it_counts_for_security():
    # Taking a lock out of security would get round the security switch, so
    # the tool has no way to say it.
    assert "security" not in BY_NAME["update_device"].input_schema["properties"]


@pytest.mark.parametrize(
    "call",
    [
        lambda: setup.update_device("light.lamp"),
        lambda: setup.update_device("light.lamp", name="  "),
        lambda: setup.save_scene("Movie", {}),
        lambda: setup.save_rotation({"name": "Deck"}),
        lambda: setup.create_helper("robot", "Rex"),
        lambda: setup.create_helper("switch", "!!!"),
        lambda: setup.update_helper("core.timer_tea", {}),
        lambda: setup.save_alert_rule({"name": "x", "device_ids": ["a"], "attribute": "on"}),
        lambda: setup.ignore_alerts({"note": "too many"}),
    ],
)
def test_incomplete_setup_changes_are_refused_before_homecore(call):
    hc = HouseHomeCore()
    with using_client(hc), pytest.raises(ValueError):
        run(call())
    assert hc.sent == []


def test_house_setup_is_its_own_write_category(monkeypatch):
    monkeypatch.setenv("HC_MCP_ALLOW_WRITE", "device_commands,rule_mutations")
    hc = HouseHomeCore()
    with using_client(hc), pytest.raises(PermissionError, match="house_setup"):
        run(BY_NAME["delete_scene"].mcp_callable()(scene_id="scene-night"))
    assert hc.sent == []
    assert BY_NAME["save_scene"].category == HOUSE_SETUP


# ── security ──────────────────────────────────────────────────────────────


def touched(tool: str, **args) -> list[str]:
    with using_client(HouseHomeCore()):
        return run(security.touched(tool, args))


LOCK = ["Front door lock"]


def test_running_a_lock_rule_or_its_group_counts_for_security():
    assert touched("run_rule", rule_id="rule-lock") == LOCK
    assert touched("run_rule", rule_id="rule-1") == []
    assert touched("set_rule_group", group_id="g-1", enabled=True) == LOCK
    assert touched("set_rule_group", group_id="g-2", enabled=True) == []


def test_a_scene_that_sets_or_set_the_lock_counts_for_security():
    assert touched("save_scene", name="x", states={"lock.front": {"locked": False}}) == LOCK
    # Dropping the lock from its scene still changes what happens to it.
    assert (
        touched("save_scene", name="x", states={"light.lamp": {}}, scene_id="scene-lockup") == LOCK
    )
    assert touched("delete_scene", scene_id="scene-lockup") == LOCK
    assert touched("delete_scene", scene_id="scene-night") == []


def test_a_rotation_on_the_lock_counts_for_security():
    assert touched("save_rotation", rotation={"device_id": "lock.front"}) == LOCK
    assert touched("save_rotation", rotation={"device_id": "light.lamp"},
                   rotation_id=LOCK_ROTATION) == LOCK  # fmt: skip
    assert touched("delete_rotation", rotation_id=LOCK_ROTATION) == LOCK
    assert touched("delete_rotation", rotation_id=ROTATION) == []


def test_an_alert_rule_on_the_lock_counts_for_security():
    assert touched("save_alert_rule", rule={"device_ids": ["lock.front"]}) == LOCK
    assert touched("delete_alert_rule", rule_id="ar-door") == LOCK
    assert touched("delete_alert_rule", rule_id="ar-lamp") == []


def test_hiding_alerts_that_could_be_the_locks_counts_for_security():
    assert touched("ignore_alerts", ignore={"device_id": "lock.front"}) == LOCK
    assert touched("ignore_alerts", ignore={"rule_id": "ar-door"}) == LOCK
    # Every device's jammed alerts: the lock's among them.
    assert "Front door lock" in touched("ignore_alerts", ignore={"kind": "jammed"})
    assert touched("ignore_alerts", ignore={"kind": "config"}) == []
    assert touched("ignore_alerts", ignore={"device_id": "light.lamp"}) == []
    # Showing alerts again hides nothing.
    assert touched("unignore_alerts", ignore_id="ig-1") == []


def test_mcp_house_setup_on_a_lock_needs_security(monkeypatch):
    monkeypatch.setenv("HC_MCP_ALLOW_WRITE", "house_setup")
    hc = HouseHomeCore()
    with using_client(hc):
        with pytest.raises(PermissionError, match="Front door lock"):
            run(BY_NAME["delete_scene"].mcp_callable()(scene_id="scene-lockup"))
        run(BY_NAME["delete_scene"].mcp_callable()(scene_id="scene-night"))
    assert hc.sent == [("DELETE", "/scenes/scene-night", None)]


# ── the chat's confirm card ───────────────────────────────────────────────


SETUP_CALLS = {
    "set_mode": {"mode_id": "core.mode_guests", "on": True},
    "timer": {"timer_id": "core.timer_tea", "command": "start", "duration_secs": 60},
    "run_rule": {"rule_id": "rule-1"},
    "set_rule_group": {"group_id": "g-1", "enabled": False},
    "update_device": {"device_id": "light.lamp", "name": "Reading lamp"},
    "bring_back_device": {"device_id": "hue.old"},
    "save_scene": {"name": "Movie", "states": {"light.lamp": {}}},
    "delete_scene": {"scene_id": "scene-night"},
    "save_rotation": {"rotation": {"name": "Deck", "choices": [{}, {}]}},
    "delete_rotation": {"rotation_id": ROTATION},
    "create_helper": {"type": "timer", "name": "Tea"},
    "update_helper": {"helper_id": "core.timer_tea", "config": {"duration_secs": 5}},
    "delete_helper": {"helper_id": "core.timer_tea"},
    "save_alert_rule": {"rule": {"name": "Lamp late"}},
    "delete_alert_rule": {"rule_id": "ar-lamp"},
    "ignore_alerts": {"ignore": {"kind": "low_battery"}},
    "unignore_alerts": {"ignore_id": "ig-1"},
}


def test_every_new_change_has_its_own_confirm_words():
    from hc_mcp.chat import Turn

    news = {n for n, t in BY_NAME.items() if t.mutates and t.category == HOUSE_SETUP}
    assert news <= SETUP_CALLS.keys()
    hc = HouseHomeCore()
    hc.paths["/scenes/scene-night"] = {"name": "Night"}
    with using_client(hc):
        for name, args in SETUP_CALLS.items():
            got = run(Turn._setup_titles(None, name, args))  # type: ignore[arg-type]
            assert set(got) == {name}, name
            title, button = got[name]
            assert title and button, name
            assert "plugin" not in title, name
        titles = {n: run(Turn._setup_titles(None, n, a))[n][0] for n, a in SETUP_CALLS.items()}
    assert titles["delete_scene"] == "Delete Night"
    assert titles["set_rule_group"] == "Turn every automation in Holiday off"
    assert titles["save_rotation"] == "Make the rotation Deck (2 choices)"
