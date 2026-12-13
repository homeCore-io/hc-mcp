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
    any choice its device no longer has. Play the next with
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
    label = (choice.get("label") or "").strip()
    if label:
        return label
    command = choice.get("command")
    if isinstance(command, dict):
        for key, value in command.items():
            if key != "action":
                return value if isinstance(value, str) else str(value)
    return str(command)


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
