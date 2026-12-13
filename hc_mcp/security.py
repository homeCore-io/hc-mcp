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
from collections.abc import Callable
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
#: Tools that act on one device by its id, as ``command_device`` does,
#: under their own argument's name. A device marked Security (an "Armed"
#: mode, a relock timer) is as much a lock's business as the lock.
DEVICE_TOOLS = {
    "set_mode": "mode_id",
    "timer": "timer_id",
    "update_helper": "helper_id",
    "delete_helper": "helper_id",
    "update_device": "device_id",
}
#: Alert kinds homeCore raises about a device, which an automation's alert
#: trigger can name (``kind:<kind>``).
DEVICE_ALERT_KINDS = ("wet", "smoke", "carbon_monoxide", "offline", "jammed", "low_battery")
#: The attributes that raise each kind, as homeCore checks them
#: (hc-core alerts.rs). ``offline`` is any device's.
ALERT_ATTRIBUTES = {
    "wet": {"water_detected", "leak", "wet"},
    "smoke": {"smoke", "smoke_detected"},
    "carbon_monoxide": {"co_detected"},
    "jammed": {"jammed", "last_alert"},
    "low_battery": {"battery_pct", "battery", "battery_level", "battery_low"},
}

CHECKED = (
    "command_device",
    "bulk_command",
    "run_scene",
    "play_rotation",
    "set_rule_group",
    *DEVICE_TOOLS,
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
    elif tool in DEVICE_TOOLS:
        device = args.get(DEVICE_TOOLS[tool])
        ids = {device} & secure.keys()
        if tool in ("update_helper", "delete_helper"):
            # Deleting a helper turns off the automations that use it, and
            # changing one changes when they run: "when the timer ends, lock
            # the door" is the lock's business, as disable_rule on it is.
            by_id = {d.get("device_id"): d for d in devices}
            ids |= await _reach(c, await _rules_naming(c, device, by_id), secure)
        if tool == "update_device" and args.get("name"):
            # A name a security device answers to, given to another device:
            # rules find devices by name when they load, so the lock's rules
            # could reach this one instead.
            ids |= _named({args["name"]}, secure)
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
        strings = strings_in(args.get("rule"))
        if args.get("rule_id"):
            # The rule as it is too: an update that leaves the lock out still
            # changes what happens to the lock. A lookup that fails for any
            # reason but a missing rule raises, rather than letting it pass.
            strings |= await _rule_strings(c, args["rule_id"])
        ids = await _reach(c, strings, secure)
    elif tool == "set_rule_group":
        # Every automation in the group, as each would be checked alone.
        group = await c.get(f"/automations/groups/{seg(args.get('group_id'))}")
        strings: set[str] = set()
        for rule_id in group.get("rule_ids") or []:
            strings |= await _rule_strings(c, rule_id)
        ids = await _reach(c, strings, secure)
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
            # A rule step may play it on another device of the kind
            # (PlayFromRotation's device_id): changing its commands changes
            # what that device is sent.
            ids |= await _played_on(c, args["rotation_id"])
    elif tool in ("save_alert_rule", "delete_alert_rule"):
        ids |= set((args.get("rule") or {}).get("device_ids") or [])
        if args.get("rule_id"):
            rules = await c.get("/alert-rules")
            now = next((r for r in rules if same_id(r.get("id"), args["rule_id"])), {})
            ids |= set(now.get("device_ids") or [])
            # The automations its alerts start: turning it off, changing
            # when it fires or deleting it (and with it, perhaps, them) is
            # their business too.
            want = _uuid(args["rule_id"])
            ids |= await _reach(
                c,
                await _started_by_alerts(c, lambda s: _uuid(s.removeprefix("rule:")) == want),
                secure,
            )
    elif tool == "ignore_alerts":
        ignore = args.get("ignore") or {}
        ids |= await _hidden(c, ignore, secure)
        # An ignored alert is never raised, so the automations it would
        # start never run: "on smoke, unlock the front door".
        ids |= await _reach(c, await _started_by_alerts(c, _source_matcher(ignore)), secure)
    return {i for i in ids if isinstance(i, str)} & secure.keys()


async def _hidden(c: Any, ignore: dict, secure: dict[str, dict]) -> set[str]:
    """The security devices whose alerts an ignore could hide."""
    kind = ignore.get("kind")
    if kind == "config":
        # About homeCore's own files, never a device.
        return set()
    if ignore.get("device_id"):
        if kind == "refused":
            # A refused alert's device_id is the plugin refused: hiding it
            # hides a plugin trying to take another's devices.
            owned = {i for i, d in secure.items() if d.get("plugin_id") == ignore["device_id"]}
            return owned or {ignore["device_id"]}
        return {ignore["device_id"]}
    if ignore.get("rule_id"):
        rules = await c.get("/alert-rules")
        rule = next((r for r in rules if same_id(r.get("id"), ignore["rule_id"])), {})
        return set(rule.get("device_ids") or [])
    if ignore.get("plugin_id"):
        return {i for i, d in secure.items() if d.get("plugin_id") == ignore["plugin_id"]}
    if kind in ALERT_ATTRIBUTES:
        # Every device's alerts of the kind: those of the security devices
        # that can raise it (a door sensor raises no smoke alert).
        attrs = ALERT_ATTRIBUTES[kind]
        return {
            i
            for i, d in secure.items()
            if attrs & set((d.get("attributes") or {}).keys())
            # A lock that has never jammed may not say so yet.
            or (kind == "jammed" and d.get("device_type") == "lock")
        }
    # Every device's alerts of every kind, or of one any device can raise
    # (offline), or an automation turned off over one, a plugin refused one.
    return set(secure)


def _source_matcher(ignore: dict) -> Callable[[str], bool]:
    """Which alert sources (``rule:<id>``, ``kind:<kind>``,
    ``plugin:<id>/<topic>``, as ``GET /alerts/automations`` lists them) an
    ignore covers. Erring wide: a source it might cover counts."""
    kind = ignore.get("kind")
    if kind in ("config", "refused", "automation"):
        return lambda _s: False  # no alert trigger names these
    if kind in DEVICE_ALERT_KINDS:
        return lambda s: s == f"kind:{kind}"
    if kind == "rule" or ignore.get("rule_id"):
        want = _uuid(ignore.get("rule_id"))
        return lambda s: (
            s.startswith("rule:") and (want is None or _uuid(s.removeprefix("rule:")) == want)
        )
    if kind == "plugin" or ignore.get("plugin_id"):
        prefix = "plugin:"
        if ignore.get("plugin_id"):
            prefix += f"{ignore['plugin_id']}/"
            if ignore.get("topic"):
                return lambda s: s == f"{prefix}{ignore['topic']}"
        return lambda s: s.startswith(prefix)
    # A device's alerts, of any kind.
    return lambda _s: True


async def _started_by_alerts(c: Any, matches: Callable[[str], bool]) -> set[str]:
    """Every string of the automations an alert source *matches* starts."""
    out: set[str] = set()
    for auto in await c.get("/alerts/automations"):
        sources = [s for link in auto.get("links") or [] for s in link.get("sources") or []]
        if any(isinstance(s, str) and matches(s) for s in sources):
            out |= await _rule_strings(c, auto.get("id"))
    return out


async def _played_on(c: Any, rotation_id: str) -> set[str]:
    """The devices automations play a rotation on instead of its own: the
    ``device_id`` beside its id in a rule step."""
    out: set[str] = set()
    for rule in await c.list_automations():
        stack: list[Any] = [rule]
        while stack:
            v = stack.pop()
            if isinstance(v, dict):
                names_it = any(same_id(x, rotation_id) for x in v.values() if isinstance(x, str))
                if names_it and isinstance(v.get("device_id"), str):
                    out.add(v["device_id"])
                stack.extend(v.values())
            elif isinstance(v, list):
                stack.extend(v)
    return out


async def _rule_strings(c: Any, rule_id: Any) -> set[str]:
    """Every string in an automation; none when it is gone. Any other
    failure raises, rather than letting the change pass."""
    try:
        return strings_in(await c.get_automation(rule_id))
    except httpx.HTTPStatusError as e:
        if e.response.status_code != 404:
            raise
        return set()


async def _rules_naming(c: Any, device_id: Any, devices: dict[str, dict]) -> set[str]:
    """Every string of the automations that name a device, by id or by a
    name homeCore resolves to it."""
    if not isinstance(device_id, str):
        return set()
    target = {device_id: devices.get(device_id) or {"device_id": device_id}}
    out: set[str] = set()
    for rule in await c.list_automations():
        s = strings_in(rule)
        if _mentioned(s, target):
            out |= s
    return out


async def _reach(c: Any, strings: set[str], secure: dict[str, dict]) -> set[str]:
    """The security devices automations with these *strings* reach: named
    in them, or through what they name. Automations they run by id
    (``RunRuleActions``, ``PauseRule``…) are followed in turn, then the
    scenes and rotations any of them name."""
    strings = set(strings)
    rules: dict[uuid.UUID, dict] | None = None
    followed: set[uuid.UUID] = set()
    frontier = set(strings)
    while frontier:
        wanted = {u for u in (_uuid(s) for s in frontier) if u is not None} - followed
        if not wanted:
            break
        if rules is None:
            rules = {u: r for r in await c.list_automations() if (u := _uuid(r.get("id")))}
        new: set[str] = set()
        for u in wanted:
            followed.add(u)
            if u in rules:
                new |= strings_in(rules[u])
        frontier = new - strings
        strings |= new
    strings |= await _through_scenes_and_rotations(c, strings)
    return _mentioned(strings, secure)


def _mentioned(strings: set[str], devices: dict[str, dict]) -> set[str]:
    """The *devices* these strings name: by id, by a name homeCore resolves,
    or inside longer text — a script's ``set_device_state("lock.front",
    …)``, a URL, or the device's MQTT topic
    (``homecore/devices/<instance>/<local id>/cmd``)."""
    out = (strings & devices.keys()) | _named(strings, devices)
    for device_id in devices.keys() - out:
        instance, _, local = device_id.partition(".")
        topic = f"homecore/devices/{instance}/{local}/" if local else None
        if any(device_id in s or (topic and topic in s) for s in strings):
            out.add(device_id)
    return out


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
