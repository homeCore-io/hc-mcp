"""Changing how the house is set up: devices' names and rooms, scenes,
rotations, helpers, alert rules and ignores, removed devices.

Each is one homeCore endpoint, in the ``house_setup`` category: the chat's
"Change the house setup" switch, ``house_setup`` in ``HC_MCP_ALLOW_WRITE``
for the MCP server. One that reaches a device counting for security (a
scene that sets a lock, an alert rule on a door) needs the security switch
as well; see ``security.touched``.
"""

from __future__ import annotations

from typing import Any

from ..homecore_client import seg
from ..server_state import client
from .operations import _send

HELPER_TYPES = (
    "switch",
    "timer",
    "counter",
    "number",
    "select",
    "text",
    "button",
    "datetime",
    "group",
    "threshold",
    "schedule",
)

#: The settings each helper type takes, as homeCore reads them (create_glue
#: and glue_config_keys): any other key it would drop without a word.
HELPER_SETTINGS = {
    "switch": (),
    "button": (),
    "timer": ("duration_secs", "repeat"),
    "counter": ("step", "min", "max"),
    "number": ("value", "min", "max", "step", "unit"),
    "select": ("options",),
    "text": ("max_length",),
    "datetime": ("has_date", "has_time"),
    "group": ("members", "member_ids", "attribute", "mode", "expect"),
    "threshold": ("source_device_id", "source_attribute", "threshold", "hysteresis"),
    "schedule": ("blocks",),
}


def _check_settings(helper_type: str, config: dict, creating: bool) -> None:
    """Refuse settings homeCore would drop: a typo, or a key of another type."""
    known = HELPER_SETTINGS.get(helper_type, ())
    if not creating:
        # A number's value is its value, set with command_device.
        known = tuple(k for k in known if k != "value")
    unknown = sorted(set(config) - set(known))
    if unknown:
        takes = ", ".join(known) or "no settings"
        raise ValueError(
            f"a {helper_type} helper doesn't take {', '.join(unknown)}; it takes {takes}"
        )


async def update_device(device_id: str, name: str | None = None, room: str | None = None) -> Any:
    """Rename a device, or move it to another room (``room``: a room id from
    ``list_rooms``; an empty string puts it back in the room its plugin
    gives it, or none). Give at least one. Automations that use its id are
    unaffected; one that names it by its old name won't find it after a
    rename (``stale_rule_refs`` lists those).

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=house_setup`` (or ``all``)."""
    body: dict[str, Any] = {}
    if name is not None:
        if not name.strip():
            raise ValueError("name can't be empty")
        body["name"] = name.strip()
    if room is not None:
        body["area"] = room or None
    if not body:
        raise ValueError("give a new name, a room, or both")
    return await _send("PATCH", f"/devices/{seg(device_id)}", "update_device", body)


async def bring_back_device(device_id: str) -> Any:
    """Stop keeping out a device someone removed (from ``removed_devices``):
    it comes back the next time its plugin offers it.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=house_setup`` (or ``all``)."""
    return await _send("DELETE", f"/devices/removed/{seg(device_id)}", "bring_back_device")


async def save_scene(name: str, states: dict, scene_id: str | None = None) -> Any:
    """Make a scene, or replace one (``scene_id`` from ``list_scenes``).
    ``states``: each device id with the state the scene gives it, as
    ``command_device`` takes it: ``{"hue.abc": {"on": true,
    "brightness_pct": 40}}``. Replacing sets the whole scene: read it first
    with ``get_scene`` and keep the devices that stay.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=house_setup`` (or ``all``)."""
    if not name.strip():
        raise ValueError("a scene needs a name")
    if not isinstance(states, dict) or not states:
        raise ValueError("states must name at least one device and its state")
    body = {"name": name.strip(), "states": states}
    if scene_id:
        return await _send("PUT", f"/scenes/{seg(scene_id)}", "save_scene", body)
    return await _send("POST", "/scenes", "save_scene", body)


async def delete_scene(scene_id: str) -> Any:
    """Delete a scene (``scene_id`` from ``list_scenes``).

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=house_setup`` (or ``all``)."""
    return await _send("DELETE", f"/scenes/{seg(scene_id)}", "delete_scene")


async def save_rotation(rotation: dict, rotation_id: str | None = None) -> Any:
    """Make a rotation, or replace one (``rotation_id`` from
    ``list_rotations``). ``rotation``: ``name``, ``device_id`` and
    ``choices`` (in order, each ``{"command": {...}, "label"?: "...",
    "only_when"?: {"modes"?: [...], "between"?: {"start": "22:00", "end":
    "06:00"}, "days"?: ["Sat", "Sun"]}}``; the command as ``command_device``
    takes it, such as ``{"action": "apply_preset", "preset_id": 3}``), plus
    ``order`` (``in_turn``, ``shuffle``, ``random``) and ``advance``
    (``"each_use"``, ``{"every": {"n": 1, "unit": "day"}}``, or
    ``{"schedule": {"cron": "0 0 18 * * *"}}``). Replacing sets the whole
    rotation and starts it afresh when its choices change.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=house_setup`` (or ``all``)."""
    if not isinstance(rotation, dict):
        raise TypeError("rotation must be an object with name, device_id and choices")
    missing = [k for k in ("name", "device_id", "choices") if not rotation.get(k)]
    if missing:
        raise ValueError(f"rotation needs {', '.join(missing)}")
    body = {k: v for k, v in rotation.items() if k not in ("id", "now")}
    if rotation_id:
        return await _send("PUT", f"/rotations/{seg(rotation_id)}", "save_rotation", body)
    return await _send("POST", "/rotations", "save_rotation", body)


async def delete_rotation(rotation_id: str) -> Any:
    """Delete a rotation (``rotation_id`` from ``list_rotations``).
    Automations that play it then have nothing to play.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=house_setup`` (or ``all``)."""
    return await _send("DELETE", f"/rotations/{seg(rotation_id)}", "delete_rotation")


async def create_helper(type: str, name: str, config: dict | None = None) -> Any:
    """Make a helper: one of homeCore's own virtual devices. ``type``:
    switch, timer, counter, number, select, text, button, datetime, group,
    threshold or schedule. Its id is ``core.<type>_<name in lower case,
    words joined by _>``. ``config`` holds what the type takes: a timer's
    ``duration_secs`` and ``repeat``; a counter's ``step``, ``min``,
    ``max``; a number's ``min``, ``max``, ``step``, ``unit``; a select's
    ``options``; a text's ``max_length``; a group's ``members`` (device
    ids), ``attribute`` and ``mode`` (``any``/``all``); a threshold's
    ``source_device_id``, ``source_attribute``, ``threshold``,
    ``hysteresis``; a schedule's ``blocks``.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=house_setup`` (or ``all``)."""
    if type not in HELPER_TYPES:
        raise ValueError(f"type must be one of {', '.join(HELPER_TYPES)}")
    _check_settings(type, config or {}, creating=True)
    if not name.strip():
        raise ValueError("a helper needs a name")
    local = "_".join(
        "".join(c if c.isascii() and c.isalnum() else " " for c in name.lower()).split()
    )
    if not local:
        raise ValueError("the name needs some letters or digits for the helper's id")
    body = {
        "type": type,
        "id": f"core.{type}_{local}",
        "name": name.strip(),
        "config": config or {},
    }
    return await _send("POST", "/glue", "create_helper", body)


async def update_helper(helper_id: str, config: dict) -> Any:
    """Change what a helper is: its settings, not its value (``helper_id``
    from ``list_helpers``; ``config`` as ``create_helper`` takes it, only
    the keys that change). To change its value, command it with
    ``command_device``.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=house_setup`` (or ``all``)."""
    if not isinstance(config, dict) or not config:
        raise ValueError("config must hold at least one setting to change")
    helper = await client().get(f"/devices/{seg(helper_id)}")
    helper_type = helper.get("device_type") if isinstance(helper, dict) else None
    if helper_type not in HELPER_SETTINGS:
        raise ValueError(f"{helper_id!r} isn't a helper; list_helpers gives their ids.")
    _check_settings(helper_type, config, creating=False)
    return await _send("PATCH", f"/glue/{seg(helper_id)}", "update_helper", {"config": config})


async def delete_helper(helper_id: str) -> Any:
    """Delete a helper (``helper_id`` from ``list_helpers``). Automations
    that use it are turned off, with an alert saying so.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=house_setup`` (or ``all``)."""
    return await _send("DELETE", f"/glue/{seg(helper_id)}", "delete_helper")


async def save_alert_rule(rule: dict, rule_id: str | None = None) -> Any:
    """Make an alert time rule, or replace one (``rule_id`` from
    ``list_alert_rules``). ``rule``: ``name``, ``device_ids``,
    ``attribute`` and ``value`` (``{"name": "Garage left open",
    "device_ids": ["zwave.garage"], "attribute": "open", "value": true,
    "after": "22:00", "until": "06:00", "for_minutes": 10}``), optionally
    ``op`` (eq, ne, above, below), ``state_label``, ``severity`` (warning,
    critical), ``notify`` (a channel from ``notify_channels``) and
    ``enabled``.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=house_setup`` (or ``all``)."""
    if not isinstance(rule, dict):
        raise TypeError("rule must be an object")
    missing = [k for k in ("name", "device_ids", "attribute") if not rule.get(k)]
    if "value" not in rule:
        missing.append("value")
    if missing:
        raise ValueError(f"rule needs {', '.join(missing)}")
    body = {k: v for k, v in rule.items() if k != "id"}
    if rule_id:
        return await _send("PUT", f"/alert-rules/{seg(rule_id)}", "save_alert_rule", body)
    return await _send("POST", "/alert-rules", "save_alert_rule", body)


async def delete_alert_rule(rule_id: str, automations: str | None = None) -> Any:
    """Delete an alert time rule (``rule_id`` from ``list_alert_rules``).

    A rule that starts automations isn't deleted until ``automations`` says
    what becomes of the ones only it starts: ``disable`` keeps them, turned
    off; ``delete`` deletes them. Without it, homeCore refuses and names
    them: tell the person and ask which. An automation with another trigger
    keeps running on that one either way.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=house_setup`` (or ``all``)."""
    path = f"/alert-rules/{seg(rule_id)}"
    if automations is not None:
        if automations not in ("disable", "delete"):
            raise ValueError("automations must be disable or delete")
        path += f"?automations={automations}"
    return await _send("DELETE", path, "delete_alert_rule")


async def ignore_alerts(ignore: dict) -> Any:
    """Stop showing some alerts. ``ignore`` names at least one of ``kind``
    (wet, smoke, carbon_monoxide, offline, jammed, low_battery, rule, plugin,
    automation, refused, config), ``device_id``, ``rule_id`` (an alert time
    rule) or ``plugin_id`` (with ``topic`` and ``key`` for one plugin
    alert); every part given must match. ``until`` (date-time) ends it; for
    good when left out. ``note``: why, in the person's words.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=house_setup`` (or ``all``)."""
    if not isinstance(ignore, dict) or not any(
        ignore.get(k) for k in ("kind", "device_id", "rule_id", "plugin_id")
    ):
        raise ValueError("ignore must name a kind, device_id, rule_id or plugin_id")
    body = {k: v for k, v in ignore.items() if k not in ("id", "by", "created_at")}
    return await _send("POST", "/alert-ignores", "ignore_alerts", body)


async def unignore_alerts(ignore_id: str) -> Any:
    """Show alerts again that an ignore hid (``ignore_id`` from
    ``list_alert_rules``); what it hid, if still true, is raised at once.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=house_setup`` (or ``all``)."""
    return await _send("DELETE", f"/alert-ignores/{seg(ignore_id)}", "unignore_alerts")
