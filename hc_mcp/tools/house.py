"""Tools only the in-app chat offers.

The MCP server keeps its tool list as it was; these exist because a person
chatting in the app sees a screen, not JSON:

- ``list_scenes`` / ``run_scene`` / ``list_rooms``: the plain household
  words, so "movie time" does not take three device reads.
- ``show_devices``: puts a list of devices on screen as a card ("Still on").
- ``suggest_replies``: one tap answers under the reply.

The two screen tools return what the chat draws; the chat loop turns that
into an item on the stream (see ``chat.py``).
"""

from __future__ import annotations

from ..homecore_client import seg
from ..server_state import client

#: Device types that count for security when the device has made no choice
#: itself, as the web app counts them (src/lib/security.ts).
SECURITY_TYPES = {
    "lock",
    "contact_sensor",
    "door",
    "window",
    "cover",
    "garage",
    "garage_door",
    "gate",
    "shade",
    "blind",
}


def is_security(device: dict) -> bool:
    """Whether a device counts for security: its own ``security`` choice
    when it has one, else its type."""
    choice = device.get("security")
    if choice is not None:
        return bool(choice)
    return (device.get("device_type") or "") in SECURITY_TYPES


def device_label(device: dict) -> str:
    return device.get("name_override") or device.get("name") or device.get("device_id", "")


def device_room(device: dict) -> str | None:
    return device.get("area_override") or device.get("area")


def describe_state(device: dict, units: str | None = None) -> str:
    """A device's state in a few words: "On, 80%", "Open", "Locked", "21.5 °C"
    (in °F when *units* is ``"F"``)."""
    a = device.get("attributes") or {}
    if not device.get("available", True):
        return "Not responding"
    if "locked" in a:
        return "Locked" if a["locked"] else "Unlocked"
    if "open" in a and isinstance(a["open"], bool):
        return "Open" if a["open"] else "Closed"
    if "on" in a and isinstance(a["on"], bool):
        if not a["on"]:
            return "Off"
        level = a.get("brightness_pct")
        return f"On, {round(level)}%" if isinstance(level, int | float) else "On"
    if isinstance(a.get("position"), int | float):
        return f"{round(a['position'])}% open"
    if isinstance(a.get("temperature"), int | float):
        if units == "F":
            return f"{round(a['temperature'] * 9 / 5 + 32, 1)} °F"
        return f"{round(a['temperature'], 1)} °C"
    if "motion" in a:
        return "Motion" if a["motion"] else "No motion"
    return ""


def is_lit(device: dict) -> bool:
    """Whether the state reads as on or open, for the card's warm color."""
    a = device.get("attributes") or {}
    return a.get("on") is True or a.get("open") is True or a.get("locked") is False


async def list_scenes() -> list[dict]:
    """Every scene in the house: id and name. Run one with ``run_scene``."""
    scenes = await client().list_scenes()
    return [{"id": s.get("id"), "name": s.get("name")} for s in scenes]


async def run_scene(scene_id: str) -> dict:
    """Run a scene by its id (from ``list_scenes``).

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=device_commands`` (or
    ``all``); a scene that sets a lock, door or other device that counts for
    security also needs ``security`` in it."""
    return await client().activate_scene(scene_id)


async def list_rotations() -> list[dict]:
    """Every rotation: a list of presets, playlists or favorites a device
    plays one at a time ("Bathroom music", "Porch at sunset"), with every
    choice in its order (position from 1, its name as the device lists it,
    and the command it sends), how it steps through them (``in_turn``:
    first to last; ``shuffle``; ``random``), what plays now and next, and
    any choice its device no longer has. ``upcoming``: what plays after now,
    in order (in turn: a lap from the next; shuffled: the rest of this
    round, then it shuffles again; ``null`` for random, and from a homeCore
    older than 0.3.6, which doesn't say). Play the next with
    ``play_rotation``; skip one with ``skip_rotation``."""
    out = []
    for r in await client().list_rotations():
        now = r.get("now") or {}
        out.append(
            {
                "id": r.get("id"),
                "name": r.get("name"),
                "device_id": r.get("device_id"),
                "order": r.get("order") or "in_turn",
                "choices": _choices(r.get("choices") or [], now.get("names") or []),
                "now": now.get("current_name"),
                "now_position": _position(now.get("current")),
                "next": now.get("next_name"),
                "next_position": _position(now.get("next")),
                "missing": now.get("missing_names") or [],
                # What plays after now, in order (homeCore 0.3.6): in turn, a
                # lap from the next; shuffled, the rest of this round; None
                # for random, and on an older core.
                "upcoming": now.get("upcoming_names"),
            }
        )
    return out


def _position(index: object) -> int | None:
    return index + 1 if isinstance(index, int) else None


def _choices(choices: list[dict], names: list[str]) -> list[dict]:
    """Each choice in order. The device's name for it comes from homeCore
    0.3.6; an older core sends none, so the label or the command's own words
    stand in, as homeCore itself names a choice."""
    out = []
    for i, c in enumerate(choices):
        command = c.get("command")
        name = names[i] if i < len(names) else _choice_words(c)
        item = {"position": i + 1, "name": name, "command": command}
        if c.get("only_when"):
            item["only_when"] = c["only_when"]
        out.append(item)
    return out


def _choice_words(choice: dict) -> str:
    """A choice's name as homeCore gives it (``RotationChoice::name``): its
    label, else its command's first parameter (keys in sorted order, as
    homeCore keeps them), else the action, else the command itself."""
    label = choice.get("label")
    if isinstance(label, str) and label.strip():
        return label
    command = choice.get("command")
    if not isinstance(command, dict):
        return _json(command)
    for key in sorted(command):
        if key != "action":
            value = command[key]
            return value if isinstance(value, str) else _json(value)
    if isinstance(command.get("action"), str):
        return command["action"]
    return _json(command)


def _json(value: object) -> str:
    """JSON as homeCore writes it: compact, keys sorted."""
    import json

    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


async def play_rotation(rotation_id: str, device_id: str | None = None) -> dict:
    """Play a rotation's choice for now (from ``list_rotations``) on its
    device, or on ``device_id``: "put some music on in the bathroom".

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=device_commands`` (or ``all``)."""
    return await client().play_rotation(rotation_id, device_id)


async def skip_rotation(rotation_id: str) -> dict:
    """Move a rotation on to its next choice without playing it ("skip
    this one"); the next play is the new choice.

    Write-gated: requires ``HC_MCP_ALLOW_WRITE=device_commands`` (or ``all``)."""
    return await client().advance_rotation(rotation_id)


async def list_rooms() -> list[dict]:
    """Every room (area) in the house, with its id and name."""
    areas = await client().list_areas()
    return [{"id": a.get("id"), "name": a.get("name")} for a in areas]


async def show_devices(title: str, device_ids: list[str]) -> dict:
    """Show the person a list of devices as a card, each with its room and
    state, for example the lights still on. Use this instead of writing a
    long list in the reply. ``title`` is a short heading ("Still on")."""
    return await device_card(title, device_ids)


async def device_card(title: str, device_ids: list[str], units: str | None = None) -> dict:
    """``show_devices``'s card, its temperatures in *units* (the person's,
    which the chat knows and the tool's arguments don't carry)."""
    wanted = list(dict.fromkeys(device_ids))
    by_id = {d.get("device_id"): d for d in await client().list_devices()}
    rows = []
    for device_id in wanted:
        d = by_id.get(device_id)
        if d is None:
            continue
        rows.append(
            {
                "device_id": device_id,
                "name": device_label(d),
                "room": device_room(d),
                "state": describe_state(d, units),
                "lit": is_lit(d),
            }
        )
    return {"title": title, "rows": rows, "missing": [i for i in wanted if i not in by_id]}


async def suggest_replies(options: list[str]) -> dict:
    """Offer the person up to three short replies they can tap, for example
    "Dim it at night instead". Call it at most once, at the end of a reply,
    and only when a follow up is likely."""
    return {"options": [o.strip() for o in options if o.strip()][:3]}


# ── more of the house, read ───────────────────────────────────────────────


async def list_modes() -> list[dict]:
    """Every mode (Night, Away, Guests...): its id (``core.mode_<name>``),
    name, whether it is on now, and its kind (``solar``: follows the sun,
    with its events and offsets; ``manual``: on and off by hand or by
    automations). Turn one on or off with ``set_mode``."""
    out = []
    for m in await client().get("/modes"):
        config = m.get("config") or {}
        attrs = (m.get("state") or {}).get("attributes") or {}
        item = {
            "id": config.get("id"),
            "name": config.get("name"),
            "kind": config.get("kind"),
            "on": attrs.get("on"),
        }
        if config.get("kind") == "solar":
            for key in ("on_event", "off_event", "on_offset_minutes", "off_offset_minutes"):
                if config.get(key) is not None:
                    item[key] = config[key]
        if m.get("definition"):
            item["criteria"] = (m["definition"] or {}).get("criteria")
        out.append(item)
    return out


async def list_helpers() -> list[dict]:
    """Every helper: homeCore's own virtual devices (switches, timers,
    counters, numbers, selects, texts, buttons, dates, groups, thresholds,
    schedules), with its id (``core.<type>_<name>``), type, name and what it
    holds now (its attributes). Change one's value with ``command_device``
    (a timer with ``timer``); change what it is with ``update_helper``."""
    out = []
    for d in await client().get("/glue"):
        out.append(
            {
                "id": d.get("device_id"),
                "type": d.get("device_type"),
                "name": device_label(d),
                "room": device_room(d),
                "attributes": d.get("attributes") or {},
            }
        )
    return out


async def get_scene(scene_id: str) -> dict:
    """One scene (``scene_id`` from ``list_scenes``) with what it sets: each
    device by id and name, and the state the scene gives it."""
    scene = await client().get(f"/scenes/{seg(scene_id)}")
    by_id = {d.get("device_id"): d for d in await client().list_devices()}
    states = scene.get("states") or {}
    return {
        "id": scene.get("id"),
        "name": scene.get("name"),
        "devices": [
            {
                "device_id": device_id,
                "name": device_label(by_id[device_id]) if device_id in by_id else None,
                "missing": device_id not in by_id,
                "state": state,
            }
            for device_id, state in states.items()
        ],
    }


#: The most events calendar_events returns; ``more`` says when there were
#: others.
CALENDAR_EVENTS_MAX = 100


async def calendar_events(days: int = 14, calendar_id: str | None = None) -> dict:
    """Events coming up in the house's calendars (holidays, bin days, trash
    pickup, school terms...) from now until ``days`` ahead (1 to 400), in
    every calendar or only ``calendar_id``: ``events``, each with its
    calendar, summary, start and whether it is all day (today's all-day
    events included), soonest first, at most 100; ``more``
    is true when there were others (ask for fewer days or one calendar)."""
    from datetime import UTC, datetime, timedelta

    days = max(1, min(int(days), 400))
    now = datetime.now(UTC)
    # homeCore gives events starting in the window, and an all-day event
    # starts at midnight: from now alone, today's bin day was missing. A day
    # back, keeping only the all-day events that are still today's.
    since = now - timedelta(days=1)
    window = {"from": since.isoformat(), "to": (now + timedelta(days=days)).isoformat()}
    calendars = await client().get("/calendars")
    ids = [c.get("id") for c in calendars if c.get("id")]
    if calendar_id is not None:
        if calendar_id not in ids:
            raise ValueError(
                f"No calendar {calendar_id!r}; the calendars are: {', '.join(ids) or 'none'}."
            )
        ids = [calendar_id]
    out = []
    cut = False
    for cid in ids:
        # One more than the most kept, so a calendar cut short is known:
        # homeCore stops at its limit without saying so.
        got = await client().get(
            f"/calendars/{seg(cid)}/events", **window, limit=CALENDAR_EVENTS_MAX + 1
        )
        events = got.get("events") or []
        cut = cut or len(events) > CALENDAR_EVENTS_MAX
        for e in events:
            if not e.get("is_all_day") and _when(e.get("start")) < now:
                continue
            out.append({"calendar": cid, **e})
    out.sort(key=lambda e: _when(e.get("start")))
    more = cut or len(out) > CALENDAR_EVENTS_MAX
    return {"events": out[:CALENDAR_EVENTS_MAX], "more": more}


async def list_alert_rules() -> dict:
    """What raises and hides alerts. ``rules``: the alert time rules ("the
    garage door is open after 22:00 for 10 minutes": devices, attribute,
    value, op, after/until, for_minutes, severity, notify). ``ignores``:
    alerts someone asked not to be shown (by kind, device, rule or plugin,
    for good or until a time). Change them with ``save_alert_rule``,
    ``delete_alert_rule``, ``ignore_alerts`` and ``unignore_alerts``."""
    return {
        "rules": await client().get("/alert-rules"),
        "ignores": await client().get("/alert-ignores"),
    }


async def list_rule_groups() -> list[dict]:
    """Every automation group ("Holiday", "Vacation"): its id, name and the
    automations in it. Turn a whole group on or off with
    ``set_rule_group``."""
    groups = await client().get("/automations/groups")
    names = {r.get("id"): r.get("name") for r in await client().list_automations()}
    return [
        {
            "id": g.get("id"),
            "name": g.get("name"),
            "automations": [{"id": rid, "name": names.get(rid)} for rid in g.get("rule_ids") or []],
        }
        for g in groups
    ]


async def removed_devices() -> list[dict]:
    """Plugin devices someone removed, which homeCore keeps out even though
    their plugin still offers them: id, plugin, name when removed and when.
    Bring one back with ``bring_back_device``."""
    return await client().get("/devices/removed")


async def notify_channels() -> list:
    """The notification channels automations and alert rules can send to
    (Pushover, email, Telegram...), by name; ``all`` sends to every one."""
    got = await client().get("/notify/channels")
    return got.get("channels", []) if isinstance(got, dict) else got


def _when(value: object):
    """An event's start as a time, for comparing with now; an unreadable one
    counts as coming, so it is shown rather than lost."""
    from datetime import UTC, datetime

    try:
        t = datetime.fromisoformat(str(value))
    except ValueError:
        return datetime.max.replace(tzinfo=UTC)
    return t if t.tzinfo else t.replace(tzinfo=UTC)
