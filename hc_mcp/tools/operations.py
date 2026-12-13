"""Everyday operations: acknowledge an alert, resume a paused automation,
room lights, and keeping a plugin running.

Each is a small write on one homeCore endpoint, gated like the rest: device
commands for alerts and rooms, rule mutations for resuming, plugin actions
for a plugin's process and log level.
"""

from __future__ import annotations

from typing import Any

import httpx

from ..homecore_client import seg
from ..server_state import client

PLUGIN_OPS = ("start", "stop", "restart")
LOG_LEVELS = ("error", "warn", "info", "debug", "trace")


#: Said with a 403: the key, not the person, is usually what lacks the
#: scope. A key made by an older ``hc-mcp setup`` has no devices:write or
#: scenes:write, which the house-setup tools need (0.2.2).
FORBIDDEN_HINT = (
    " homeCore refused it: the person asking, or the API key hc-mcp uses, lacks the "
    "permission. In the app, restarting the Assistant (Settings > Plugins) gets it a "
    "new key; for the MCP server, make a new key with `hc-mcp setup`, which asks for "
    "everything the tools use."
)


def _fail(label: str, e: httpx.HTTPStatusError) -> RuntimeError:
    hint = FORBIDDEN_HINT if e.response.status_code == 403 else ""
    return RuntimeError(
        f"{label} failed: HTTP {e.response.status_code} — "
        f"{e.response.text or '(empty body)'}.{hint}"
    )


async def _send(method: str, path: str, label: str, body: dict | None = None) -> Any:
    try:
        return await client().send(method, path, body)
    except httpx.HTTPStatusError as e:
        raise _fail(label, e) from e


async def acknowledge_alert(alert_id: str) -> Any:
    """Acknowledge an alert (from ``list_alerts``): someone has seen it.

    It stays listed, marked acknowledged, until what raised it clears; it
    is not dismissed. homeCore keeps acknowledgements in memory, so after a
    restart an alert that is still true is unacknowledged again.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=device_commands`` (or
    ``all``)."""
    return await _send("POST", f"/alerts/{seg(alert_id)}/acknowledge", "acknowledge_alert")


async def resume_rule(rule_id: str) -> Any:
    """Resume an automation another automation paused (see
    ``paused_rules``), so its own trigger runs it again.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=rule_mutations`` (or
    ``all``)."""
    return await _send("DELETE", f"/automations/{seg(rule_id)}/pause", "resume_rule")


async def room_lights(room_id: str, on: bool) -> Any:
    """Turn a room's lights off, or back on (``room_id`` from ``list_rooms``).

    Off saves how each light was; on brings them back that way, scenes
    first. With nothing saved, on turns every light in the room on at full
    brightness. Only lights (and switches shown as lights): never locks,
    doors or covers.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=device_commands`` (or
    ``all``)."""
    return await _send("POST", f"/areas/{seg(room_id)}/{'on' if on else 'off'}", "room_lights")


async def plugin_control(plugin_id: str, op: str) -> Any:
    """Start, stop or restart a plugin's process (``op``: start, stop or
    restart). A restart is the first thing to try for a plugin that is
    running but not answering (see ``plugin_health``).

    While a plugin is stopped its devices are offline and nothing it watches
    (locks, sensors, alarms) is reported; ``plugin_control(id, "start")``
    brings it back.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=plugin_actions`` (or
    ``all``)."""
    if op not in PLUGIN_OPS:
        raise ValueError(f"op must be one of {', '.join(PLUGIN_OPS)}")
    return await _send("POST", f"/plugins/{seg(plugin_id)}/{seg(op)}", "plugin_control")


async def set_plugin_log_level(plugin_id: str, level: str) -> Any:
    """Change how much one plugin logs: error, warn, info, debug or trace.

    Takes effect at once and lasts (it is written to the plugin's config).
    Set ``debug`` to see more of what a misbehaving plugin does in
    ``plugin_logs``, and put it back to ``info`` afterwards.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=plugin_actions`` (or
    ``all``)."""
    level = level.lower()
    if level not in LOG_LEVELS:
        raise ValueError(f"level must be one of {', '.join(LOG_LEVELS)}")
    return await _send(
        "PATCH", f"/plugins/{seg(plugin_id)}", "set_plugin_log_level", {"log_level": level}
    )


TIMER_COMMANDS = ("start", "pause", "resume", "cancel", "restart", "extend")


async def set_mode(mode_id: str, on: bool) -> Any:
    """Turn a mode on or off (``mode_id`` from ``list_modes``, such as
    ``core.mode_guests``). Automations that follow the mode react as they
    would to any change. A sun-following mode is set again by the sun at its
    next event.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=device_commands`` (or
    ``all``)."""
    if not str(mode_id).startswith("core.mode_"):
        raise ValueError(f"{mode_id!r} isn't a mode; list_modes gives their ids (core.mode_…).")
    return await _send("PATCH", f"/devices/{seg(mode_id)}/state", "set_mode", {"on": bool(on)})


async def timer(timer_id: str, command: str, duration_secs: int | None = None) -> Any:
    """Start, pause, resume, cancel, restart or extend a timer helper
    (``timer_id`` such as ``core.timer_garage_close``, from
    ``list_helpers``). ``duration_secs``: for start, how long (the timer's
    own length when left out); for extend, how much to add (required).

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=device_commands`` (or
    ``all``)."""
    if command not in TIMER_COMMANDS:
        raise ValueError(f"command must be one of {', '.join(TIMER_COMMANDS)}")
    if not str(timer_id).startswith("core.timer_"):
        raise ValueError(f"{timer_id!r} isn't a timer; list_helpers gives their ids.")
    body: dict[str, Any] = {"command": command}
    if command == "extend" and duration_secs is None:
        raise ValueError("extend needs duration_secs: how many seconds to add")
    if duration_secs is not None:
        if command not in ("start", "extend"):
            raise ValueError("duration_secs goes only with start or extend")
        if int(duration_secs) <= 0:
            raise ValueError("duration_secs must be more than 0")
        body["duration_secs"] = int(duration_secs)
    return await _send("PATCH", f"/devices/{seg(timer_id)}/state", "timer", body)


async def run_rule(rule_id: str, checks: bool = True) -> Any:
    """Run an automation now (``rule_id`` from ``list_rules``), as if its
    moment came, whether it is on or off. With ``checks`` (the default) its
    only-ifs still decide; ``checks=false`` just does its steps. The answer
    comes before the run does: ``rule_firings`` shows how it went.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=rule_mutations`` (or
    ``all``)."""
    return await _send(
        "POST", f"/automations/{seg(rule_id)}/run", "run_rule", {"checks": bool(checks)}
    )


async def set_rule_group(group_id: str, enabled: bool) -> Any:
    """Turn every automation in a group on or off at once (``group_id``
    from ``list_rule_groups``): "turn the holiday automations on".

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=rule_mutations`` (or
    ``all``)."""
    action = "enable" if enabled else "disable"
    return await _send("POST", f"/automations/groups/{seg(group_id)}/{action}", "set_rule_group")
