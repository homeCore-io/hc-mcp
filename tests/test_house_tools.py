"""The 0.2.2 tools: more of the house to read, modes, timers, running a
rule, groups, and changing the house setup, each on the right endpoint and
each that reaches a lock gated for security."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fakes import FakeHomeCore

from hc_mcp import security
from hc_mcp.registry import BY_NAME, HOUSE_SETUP
from hc_mcp.server_state import using_client
from hc_mcp.tools import house, operations, setup

NOW = datetime.now(UTC)


def _at(**delta) -> str:
    return (NOW + timedelta(**delta)).isoformat()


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
                {"summary": "Recycling", "start": _at(days=3)}]},
            "/calendars/holidays/events": {"events": [
                {"summary": "Christmas", "start": _at(days=12)}]},
            "/devices/removed": [{"device_id": "hue.old", "plugin_id": "plugin.hue"}],
            "/notify/channels": {"channels": ["pushover"]},
            "/alerts/automations": [],
            "/devices/core.timer_garage_close": {"device_id": "core.timer_garage_close",
                                                  "device_type": "timer"},
            "/devices/core.timer_tea": {"device_id": "core.timer_tea", "device_type": "timer"},
            "/devices/light.lamp": {"device_id": "light.lamp", "device_type": "light"},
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
        assert [e["summary"] for e in got["events"]] == ["Recycling", "Christmas"]
        assert got["more"] is False
        bins = run(house.calendar_events(calendar_id="bins"))
        assert bins["events"][0]["calendar"] == "bins"
        with pytest.raises(ValueError, match="bins, holidays"):
            run(house.calendar_events(calendar_id="school"))
    path, params = hc.got[1]
    assert path == "/calendars/bins/events" and params["from"] < params["to"]
    # One more than kept, so a calendar homeCore cut short is noticed.
    assert params["limit"] == house.CALENDAR_EVENTS_MAX + 1


def test_more_calendar_events_than_kept_says_so():
    hc = HouseHomeCore()
    many = [{"summary": f"e{i:03}", "start": _at(days=1, minutes=i)} for i in range(101)]
    hc.paths["/calendars/bins/events"] = {"events": many}
    with using_client(hc):
        got = run(house.calendar_events(days=400))
    assert len(got["events"]) == house.CALENDAR_EVENTS_MAX
    assert got["more"] is True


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


def touched(tool: str, hc: HouseHomeCore | None = None, **args) -> list[str]:
    with using_client(hc or HouseHomeCore()):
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


def test_a_refusal_says_the_key_may_lack_the_permission():
    class Refusing(HouseHomeCore):
        async def send(self, method, path, body=None):
            request = httpx.Request(method, f"http://hc/api/v1{path}")
            raise httpx.HTTPStatusError(
                "403", request=request,
                response=httpx.Response(403, request=request, text='{"error":"forbidden"}'),
            )  # fmt: skip

    with using_client(Refusing()), pytest.raises(RuntimeError) as e:
        run(setup.delete_scene("scene-night"))
    assert "HTTP 403" in str(e.value) and "hc-mcp setup" in str(e.value)


# ── after the 0.2.2 review ────────────────────────────────────────────────

CHAIN = "c4a10000-0000-4000-8000-000000000001"
LOCK_RULE = "c4a10000-0000-4000-8000-000000000002"


def _with_rules(*rules: dict) -> HouseHomeCore:
    hc = HouseHomeCore()
    for r in rules:
        hc.rules[r["id"]] = r
    return hc


def _secure(hc: HouseHomeCore, device_id: str, **extra) -> HouseHomeCore:
    hc.devices.append({"device_id": device_id, "name": device_id, "security": True,
                       "available": True, "attributes": {}, **extra})  # fmt: skip
    return hc


def test_a_security_mode_timer_or_helper_is_gated_like_its_device():
    hc = _secure(HouseHomeCore(), "core.mode_armed")
    assert touched("set_mode", hc, mode_id="core.mode_armed", on=False) == ["core.mode_armed"]
    hc = _secure(HouseHomeCore(), "core.timer_relock")
    assert touched("timer", hc, timer_id="core.timer_relock", command="cancel") == [
        "core.timer_relock"
    ]
    assert touched("set_mode", mode_id="core.mode_guests", on=True) == []


def test_changing_or_deleting_a_helper_a_lock_rule_uses_is_gated():
    hc = _with_rules({"id": "r-relock", "trigger": {"device_id": "core.timer_relock"},
                      "actions": [{"SetDeviceState": {"device_id": "lock.front"}}]})  # fmt: skip
    assert touched("delete_helper", hc, helper_id="core.timer_relock") == LOCK
    assert touched("update_helper", hc, helper_id="core.timer_relock", config={}) == LOCK
    assert touched("delete_helper", hc, helper_id="core.timer_tea") == []


def test_renaming_a_lock_or_taking_its_name_is_gated():
    assert touched("update_device", device_id="lock.front", name="Porch light") == LOCK
    assert touched("update_device", device_id="light.lamp", name="Front door lock") == LOCK
    assert touched("update_device", device_id="light.lamp", name="Reading lamp") == []


def test_a_rule_that_runs_a_lock_rule_is_followed():
    hc = _with_rules(
        {"id": LOCK_RULE, "actions": [{"SetDeviceState": {"device_id": "lock.front"}}]},
        {"id": CHAIN, "actions": [{"RunRuleActions": {"rule_id": LOCK_RULE.upper()}}]},
    )
    assert touched("run_rule", hc, rule_id=CHAIN) == LOCK
    assert (
        touched("create_rule", hc, rule={"actions": [{"RunRuleActions": {"rule_id": CHAIN}}]})
        == LOCK
    )


def test_a_lock_named_in_a_script_url_or_topic_is_found():
    for action in (
        {"RunScript": {"script": 'set_device_state("lock.front", #{locked: false})'}},
        {"CallService": {"url": "http://hc/api/v1/devices/lock.front/state"}},
        {"PublishMqtt": {"topic": "homecore/devices/lock/front/cmd", "payload": "{}"}},
    ):
        assert touched("create_rule", rule={"actions": [action]}) == LOCK, action


def test_hiding_an_alert_that_starts_a_lock_automation_is_gated():
    hc = _with_rules({"id": "r-fire", "trigger": {"AlertRaised": {"kind": "smoke"}},
                      "actions": [{"SetDeviceState": {"device_id": "lock.front"}}]})  # fmt: skip
    hc.paths["/alerts/automations"] = [
        {"id": "r-fire", "links": [{"sources": ["kind:smoke"]}]},
        {"id": "r-late", "links": [{"sources": ["rule:ar-lamp"]}]},
    ]
    assert touched("ignore_alerts", hc, ignore={"kind": "smoke", "device_id": "light.lamp"}) == LOCK
    assert touched("ignore_alerts", hc, ignore={"kind": "low_battery",
                                                "device_id": "light.lamp"}) == []  # fmt: skip


def test_an_alert_rule_that_starts_a_lock_automation_is_gated():
    rule_id = "a1e70000-0000-4000-8000-000000000001"
    hc = _with_rules({"id": "r-late", "actions": [{"SetDeviceState": {"device_id": "lock.front"}}]})
    hc.paths["/alert-rules"] = [{"id": rule_id, "device_ids": ["light.lamp"]}]
    hc.paths["/alerts/automations"] = [
        {"id": "r-late", "links": [{"sources": [f"rule:{rule_id}"]}]}
    ]
    assert touched("save_alert_rule", hc, rule={"device_ids": ["light.lamp"]},
                   rule_id=rule_id.upper()) == LOCK  # fmt: skip
    assert touched("delete_alert_rule", hc, rule_id=rule_id, automations="delete") == LOCK


def test_a_rotation_a_rule_plays_on_the_lock_is_gated():
    hc = _with_rules({"id": "r-play", "actions": [
        {"PlayFromRotation": {"rotation_id": ROTATION, "device_id": "lock.front"}}]})  # fmt: skip
    assert touched("save_rotation", hc, rotation={"device_id": "light.lamp"},
                   rotation_id=ROTATION) == LOCK  # fmt: skip
    assert touched("delete_rotation", rotation_id=ROTATION) == []


def test_hiding_refused_alerts_for_the_locks_plugin_is_gated():
    hc = HouseHomeCore()
    next(d for d in hc.devices if d["device_id"] == "lock.front")["plugin_id"] = "plugin.locks"
    assert (
        touched("ignore_alerts", hc, ignore={"kind": "refused", "device_id": "plugin.locks"})
        == LOCK
    )
    assert "Front door lock" in touched("ignore_alerts", ignore={"kind": "automation"})
    assert touched("ignore_alerts", ignore={"kind": "config"}) == []


def test_helper_settings_homecore_would_drop_are_refused():
    hc = HouseHomeCore()
    with using_client(hc):
        with pytest.raises(ValueError, match="doesn't take length"):
            run(setup.create_helper("timer", "Tea", {"length": 60}))
        with pytest.raises(ValueError, match="takes duration_secs, repeat"):
            run(setup.update_helper("core.timer_tea", {"seconds": 60}))
        with pytest.raises(ValueError, match="isn't a helper"):
            run(setup.update_helper("light.lamp", {"on": True}))
        run(setup.create_helper("number", "Level", {"value": 3, "unit": "%"}))
    assert hc.sent[0][2]["config"] == {"value": 3, "unit": "%"}


def test_deleting_an_alert_rule_says_what_becomes_of_its_automations():
    hc = HouseHomeCore()
    with using_client(hc):
        run(setup.delete_alert_rule("ar-1", automations="disable"))
        with pytest.raises(ValueError):
            run(setup.delete_alert_rule("ar-1", automations="keep"))
    assert hc.sent == [("DELETE", "/alert-rules/ar-1?automations=disable", None)]


@pytest.mark.parametrize(
    ("choice", "name"),
    [
        ({"label": "Calm", "command": {"action": "x", "preset_id": 3}}, "Calm"),
        ({"command": {"action": "apply_preset", "preset_id": 3}}, "3"),
        ({"command": {"action": "play", "zone": "b", "playlist": "Jazz"}}, "Jazz"),
        ({"command": {"action": "next"}}, "next"),
        ({"command": {"action": "x", "shuffle": True}}, "true"),
        ({"command": "raw"}, '"raw"'),
    ],
)
def test_an_older_core_s_choice_names_match_homecore_s(choice, name):
    assert house._choice_words(choice) == name


def test_todays_all_day_events_count_and_past_timed_ones_dont():
    hc = HouseHomeCore()
    hc.paths["/calendars"] = [{"id": "bins"}]
    hc.paths["/calendars/bins/events"] = {"events": [
        {"summary": "Bin day", "start": _at(hours=-5), "is_all_day": True},
        {"summary": "Dentist", "start": _at(hours=-2), "is_all_day": False},
        {"summary": "Recycling", "start": _at(days=2), "is_all_day": False},
    ]}  # fmt: skip
    with using_client(hc):
        got = run(house.calendar_events())
    assert [e["summary"] for e in got["events"]] == ["Bin day", "Recycling"]
    _path, params = hc.got[-1]
    assert params["from"] < NOW.isoformat()


def test_hiding_a_kind_names_only_security_devices_that_can_raise_it():
    hc = _secure(HouseHomeCore(), "nest.hall", name="Hall smoke", attributes={"smoke": False})
    got = touched("ignore_alerts", hc, ignore={"kind": "smoke"})
    assert got == ["Hall smoke"]
    # A lock that has never jammed still can.
    assert touched("ignore_alerts", ignore={"kind": "jammed"}) == LOCK
