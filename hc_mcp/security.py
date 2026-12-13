"""Which security devices a change would touch.

A device counts for security by its own ``security`` choice, else its type
(``house.is_security``): locks, doors, windows, covers, garages and the like.
Changing one needs the ``security`` switch as well as the tool's own
category, on both surfaces: the chat's "Locks, doors and security" setting,
and ``security`` in ``HC_MCP_ALLOW_WRITE`` for the MCP server. Both ask
``touched`` and refuse when it names anything.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx

from .homecore_client import seg
from .tools import house

#: Tools that change an automation, which touches whatever the rule names.
RULE_TOOLS = (
    "create_rule",
    "update_rule",
    "delete_rule",
    "enable_rule",
    "disable_rule",
    "resume_rule",
    "run_rule",
)
#: Tools that run another plugin's action.
PLUGIN_ACTION_TOOLS = ("invoke_plugin_action", "await_streaming_plugin_action")
#: House setup that reaches devices: what a scene sets, the device a
#: rotation plays on, the devices an alert rule watches, the alerts an
#: ignore hides. Changing any of them for a lock changes what happens to,
#: or what is said about, the lock.
SETUP_TOOLS = (
    "save_scene",
    "delete_scene",
    "save_rotation",
    "delete_rotation",
    "save_alert_rule",
    "delete_alert_rule",
    "ignore_alerts",
)
#: Alert kinds no device raises: an ignore of only these hides nothing
#: about a lock.
NOT_DEVICE_ALERTS = ("automation", "config", "refused")

CHECKED = (
    "command_device",
    "bulk_command",
    "run_scene",
    "play_rotation",
    "set_rule_group",
    *RULE_TOOLS,
    *PLUGIN_ACTION_TOOLS,
    *SETUP_TOOLS,
)


def strings_in(value: Any) -> set[str]:
    """Every string anywhere in *value*: how an automation's devices are
    found without knowing every trigger and action's shape."""
    out: set[str] = set()
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            out.add(v)
        elif isinstance(v, dict):
            stack.extend(v.keys())
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)
    return out


async def touched(tool: str, args: dict) -> list[str]:
    """The names of the security devices *tool* called with *args* would
    touch, sorted; empty when it touches none."""
    if tool not in CHECKED:
        return []
    from .server_state import client

    c = client()
    devices = await c.list_devices()
    secure = {d.get("device_id"): d for d in devices if house.is_security(d)}
    if not secure:
        return []

    ids: set[str] = set()
    if tool == "command_device":
        ids = {args.get("device_id")} & secure.keys()
    elif tool == "bulk_command":
        ids = {e.get("device_id") for e in args.get("commands") or [] if isinstance(e, dict)}
        ids &= secure.keys()
    elif tool == "run_scene":
        # By UUID, as homeCore reads it, like a rotation's below: a scene id
        # in capitals matched no scene here and the lock's scene ran.
        scenes = await c.list_scenes()
        scene = next((s for s in scenes if same_id(s.get("id"), args.get("scene_id"))), None)
        ids = set((scene or {}).get("states", {})) & secure.keys()
    elif tool == "play_rotation":
        # The device it plays on: the one named, else the rotation's own.
        device = args.get("device_id")
        if not device:
            # By UUID, as homeCore reads the id: an upper-case or hyphenless
            # id matched no rotation here, so the gate saw no device and let
            # a lock's rotation through.
            want = _uuid(args.get("rotation_id"))
            rotations = await c.list_rotations()
            rotation = next(
                (r for r in rotations if want is not None and _uuid(r.get("id")) == want), None
            )
            if rotation is None:
                raise PermissionError(
                    "hc-mcp: not done. No rotation has that id; list_rotations names them."
                )
            device = rotation.get("device_id")
        ids = {device} & secure.keys()
    elif tool in RULE_TOOLS:
        ids = strings_in(args.get("rule"))
        if args.get("rule_id"):
            # The rule as it is too: an update that leaves the lock out still
            # changes what happens to the lock. A lookup that fails for any
            # reason but a missing rule raises, rather than letting it pass.
            try:
                ids |= strings_in(await c.get_automation(args["rule_id"]))
            except httpx.HTTPStatusError as e:
                if e.response.status_code != 404:
                    raise
        ids |= await _through_scenes_and_rotations(c, ids)
        ids = (ids & secure.keys()) | _named(ids, secure)
    elif tool == "set_rule_group":
        # Every automation in the group, as each would be checked alone.
        group = await c.get(f"/automations/groups/{seg(args.get('group_id'))}")
        for rule_id in group.get("rule_ids") or []:
            try:
                ids |= strings_in(await c.get_automation(rule_id))
            except httpx.HTTPStatusError as e:
                if e.response.status_code != 404:
                    raise
        ids |= await _through_scenes_and_rotations(c, ids)
        ids = (ids & secure.keys()) | _named(ids, secure)
    elif tool in SETUP_TOOLS:
        ids = await _setup_touches(c, tool, args, secure)
    elif tool in PLUGIN_ACTION_TOOLS:
        ids = await _plugin_action_touches(c, args, secure)
    return sorted(house.device_label(secure[i]) for i in ids)


async def _existing(c: Any, path: str) -> dict:
    """The thing as it is now, for a change or delete; empty when there is
    none. Any other failure raises, rather than letting the change pass."""
    try:
        got = await c.get(path)
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            return {}
        raise
    return got if isinstance(got, dict) else {}


async def _setup_touches(c: Any, tool: str, args: dict, secure: dict[str, dict]) -> set[str]:
    """The security devices a house-setup change reaches, as it would be
    and as it is now: a scene that drops the lock still changes what
    happens to the lock."""
    ids: set[str] = set()
    if tool in ("save_scene", "delete_scene"):
        ids |= set(args.get("states") or {})
        if args.get("scene_id"):
            ids |= set((await _existing(c, f"/scenes/{seg(args['scene_id'])}")).get("states") or {})
    elif tool in ("save_rotation", "delete_rotation"):
        ids.add((args.get("rotation") or {}).get("device_id"))
        if args.get("rotation_id"):
            now = await _existing(c, f"/rotations/{seg(args['rotation_id'])}")
            ids.add(now.get("device_id"))
    elif tool in ("save_alert_rule", "delete_alert_rule"):
        ids |= set((args.get("rule") or {}).get("device_ids") or [])
        if args.get("rule_id"):
            rules = await c.get("/alert-rules")
            now = next((r for r in rules if same_id(r.get("id"), args["rule_id"])), {})
            ids |= set(now.get("device_ids") or [])
    elif tool == "ignore_alerts":
        ignore = args.get("ignore") or {}
        if ignore.get("kind") in NOT_DEVICE_ALERTS:
            return set()
        if ignore.get("device_id"):
            ids.add(ignore["device_id"])
        elif ignore.get("rule_id"):
            rules = await c.get("/alert-rules")
            rule = next((r for r in rules if same_id(r.get("id"), ignore["rule_id"])), {})
            ids |= set(rule.get("device_ids") or [])
        elif ignore.get("plugin_id"):
            ids |= {i for i, d in secure.items() if d.get("plugin_id") == ignore["plugin_id"]}
        else:
            # Every device's alerts of a kind: the locks' among them.
            ids |= set(secure)
    return {i for i in ids if isinstance(i, str)} & secure.keys()


def _name_key(value: str) -> str:
    """A name as homeCore's rule resolver compares it
    (``normalize_name_segment``): lower-case ASCII letters and digits, every
    run of anything else one ``_``, none at the ends."""
    raw = "".join(c.lower() if c.isascii() and c.isalnum() else "_" for c in value)
    return "_".join(p for p in raw.split("_") if p)


def _named(strings: set[str], secure: dict[str, dict]) -> set[str]:
    """The security devices *strings* name the way an automation may: homeCore
    turns a device's canonical name, name or name override in a rule into its
    id, so a rule that says "Front door lock" reaches the lock."""
    keys = {_name_key(s) for s in strings if isinstance(s, str)} - {""}
    out: set[str] = set()
    for device_id, d in secure.items():
        names = (d.get("name"), d.get("name_override"))
        if d.get("canonical_name") in strings or any(
            isinstance(n, str) and _name_key(n) in keys for n in names
        ):
            out.add(device_id)
    return out


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


async def _through_scenes_and_rotations(c: Any, names: set[str]) -> set[str]:
    """The devices an automation reaches through the scenes and rotations it
    names (``ActivateScenePerMode``, ``PlayFromRotation``): a rule that runs
    the lock's scene changes the lock as surely as one that sets it."""
    wanted = {u for u in (_uuid(n) for n in names) if u is not None}
    if not wanted:
        return set()
    out: set[str] = set()
    for scene in await c.list_scenes():
        if _uuid(scene.get("id")) in wanted:
            out |= set(scene.get("states") or {})
    for rotation in await c.list_rotations():
        if _uuid(rotation.get("id")) in wanted and rotation.get("device_id"):
            out.add(rotation["device_id"])
    return out


def same_id(a: Any, b: Any) -> bool:
    """Whether two ids name the same thing as homeCore reads them: as UUIDs
    when both are, else exactly."""
    ua, ub = _uuid(a), _uuid(b)
    if ua is not None and ub is not None:
        return ua == ub
    return a is not None and a == b


async def _plugin_action_touches(c: Any, args: dict, secure: dict[str, dict]) -> set[str]:
    """A plugin action touches the security devices its params name. One
    that names none still touches every security device its plugin owns,
    because an action such as disarming an alarm acts on them without
    naming one. A read-only action touches nothing."""
    plugin_id = args.get("plugin_id")
    action = args.get("action")
    try:
        caps = await c.get_plugin_capabilities(plugin_id)
        spec = next((a for a in caps.get("actions", []) if a.get("id") == action), None)
    except httpx.HTTPError:
        spec = None
    if spec is not None and is_read_only(spec):
        return set()
    named = strings_in(args.get("params")) & secure.keys()
    if named:
        return named
    return {i for i, d in secure.items() if d.get("plugin_id") == plugin_id}


def is_read_only(action: dict) -> bool:
    """Whether a plugin's action only reads: core answers it on
    ``/plugins/{id}/query`` for anyone who can read devices."""
    return action.get("requires_role") == "read_only" and not action.get("stream")
