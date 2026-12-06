"""Diagnosis tools: where to look first when something in the house is wrong.

All read-only. Each wraps one homeCore endpoint (``plugin_health`` reads
the plugin list and puts the unhappy ones first; ``whats_wrong`` reads
``/diagnostics`` and boils it down) and returns what it says, so the
answers are homeCore's own.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from ..server_state import client

#: A plugin in one of these is doing its job.
_OK_STATUSES = {"active"}
#: Health problems that mean commands are going astray, in the order to
#: mention them: another copy or connection under the plugin's id first.
FLAGGED_PROBLEMS = ("duplicate_instance", "knocked_off", "unconfirmed", "silent")
_STATE_RANK = {"failing": 0, "degraded": 1}
#: whats_wrong keeps at most this many of each list.
_KEEP = 10


def _instance(inst: Any) -> dict | None:
    """The parts of a plugin's ``instance`` that say something is off."""
    if not isinstance(inst, dict):
        return None
    out = {
        k: inst[k]
        for k in ("instance_id", "pid", "connects", "replaced", "dropped_commands",
                  "last_heartbeat_at")
        if inst.get(k) is not None
    }  # fmt: skip
    copies = inst.get("copies")
    if isinstance(copies, list) and len(copies) > 1:
        out["copies"] = copies
    if inst.get("diagnostics"):
        out["diagnostics"] = inst["diagnostics"]
    return out or None


def _health_row(p: dict) -> dict:
    health = p.get("health") if isinstance(p.get("health"), dict) else {}
    problems = [x for x in health.get("problems") or [] if isinstance(x, dict)]
    codes = {x.get("code") for x in problems}
    row = {
        "plugin_id": p.get("plugin_id"),
        "status": p.get("status"),
        "enabled": p.get("enabled"),
        "health": health.get("state"),
        "problems": problems,
        "flags": [c for c in FLAGGED_PROBLEMS if c in codes],
    }
    if health.get("remediation"):
        row["remediation"] = health["remediation"]
    inst = _instance(p.get("instance"))
    if inst:
        row["instance"] = inst
    return row


async def plugin_health() -> dict:
    """Every plugin's health, the ones needing attention first (failing,
    then degraded).

    Each row: plugin_id, status (``active`` is running; ``offline``,
    ``not_responding``, ``degraded``, ``starting`` are not), enabled,
    version, device_count, restart_count, last_heartbeat, ``notices``
    (what the plugin itself says is wrong), and homeCore's own judgement:
    ``health`` (``ok``, ``degraded`` or ``failing``) with its ``problems``
    (code, state, message, remedy, count, since) and ``remediation`` (when
    homeCore last restarted the plugin by itself, and whether that helped).
    ``instance`` is the running copy: pid, connects, replaced (connections
    knocked off within seconds), dropped_commands, and ``copies`` when more
    than one process is sending heartbeats.

    ``flags`` names the problems that mean commands go astray:
    ``duplicate_instance`` (two copies of the plugin running at once),
    ``knocked_off`` (something else keeps connecting under its id; see
    ``broker_connections``), ``unconfirmed`` (commands aren't seen to work)
    and ``silent`` (commands sent, no device heard from). Follow each
    problem's remedy.

    Use it when devices of one kind ignore commands or stop reporting,
    usually after ``whats_wrong`` has pointed at a plugin. ``status`` only
    says the process is alive: ``health`` says whether it works."""
    plugins = await client().list_plugins()
    rows = []
    for p in plugins:
        h = _health_row(p)
        rows.append(
            {
                "plugin_id": p.get("plugin_id"),
                "status": p.get("status"),
                "enabled": p.get("enabled"),
                "version": p.get("version"),
                "device_count": p.get("device_count"),
                "restart_count": p.get("restart_count"),
                "last_heartbeat": p.get("last_heartbeat"),
                "notices": p.get("notices") or [],
                "health": h["health"],
                "problems": h["problems"],
                "flags": h["flags"],
                **{k: h[k] for k in ("remediation", "instance") if k in h},
            }
        )

    def needs_attention(r: dict) -> bool:
        down = r["enabled"] and r["status"] not in _OK_STATUSES
        unhealthy = r["health"] not in (None, "ok") or bool(r["problems"])
        return bool(down or r["notices"] or unhealthy)

    attention = sorted(
        (r for r in rows if needs_attention(r)),
        key=lambda r: _STATE_RANK.get(r["health"], 2),
    )
    return {
        "attention": attention,
        "ok": [r["plugin_id"] for r in rows if not needs_attention(r)],
        "total": len(rows),
    }


def _first(items: Any, n: int = _KEEP) -> dict:
    """At most *n* of *items*, saying how many there were."""
    items = items if isinstance(items, list) else []
    out: dict = {"count": len(items), "items": items[:n]}
    if len(items) > n:
        out["more"] = len(items) - n
    return out


async def whats_wrong() -> dict:
    """Everything homeCore knows is wrong right now, in one call, most
    important first. Start here whenever something isn't working and you
    don't yet know why: devices ignore commands, an automation "ran" but
    nothing happened, devices went quiet, a plugin misbehaves.

    Returns, in this order (empty parts left out):
      - ``summary``: homeCore's own plain sentences about what's wrong.
        Read these first; often they are the answer.
      - ``plugins``: those not ok, each with health, problems (with
        remedies), flags (duplicate_instance, knocked_off, unconfirmed,
        silent), remediation and instance. homeCore lists only unwell
        plugins here; for every plugin, ok ones included, use
        ``plugin_health``.
      - ``broker``: client ids being knocked off and the deny list.
      - ``commands``: recent device commands that failed or were never seen
        to work.
      - ``silent_devices``: per plugin, devices sent commands but not heard
        from.
      - ``rule_steps``: automation steps that warned or failed.
      - ``restarts``: plugins homeCore restarted by itself, and why.
      - ``logs``: warning and error counts and the newest few lines.
    Long lists keep the first 10 and say how many ``more``.

    Then drill in: ``plugin_health`` for a plugin, ``broker_connections``
    for a knock-off, ``rule_firings`` for an automation, ``log_summary`` or
    ``plugin_logs`` for what was logged. On a core older than 0.1.133 (no
    ``/diagnostics``) it falls back to plugin health and alerts and says so
    in ``note``."""
    try:
        d = await client().diagnostics()
    except httpx.HTTPStatusError as e:
        code = e.response.status_code
        if code == 404:
            return await _whats_wrong_fallback(
                "This homeCore is older than 0.1.133 and has no diagnostics report; "
                "this is from plugin health and alerts only."
            )
        if code == 403:
            return await _whats_wrong_fallback(
                "homeCore's diagnostics report is for admins and this key isn't one; "
                "this is from plugin health and alerts only."
            )
        raise
    if not isinstance(d, dict):
        return {"summary": [], "raw": d}
    return _digest(d)


def _digest(d: dict) -> dict:
    out: dict = {"summary": d.get("summary") or []}
    core = d.get("core")
    if isinstance(core, dict):
        out["core"] = {k: core.get(k) for k in ("version", "uptime_secs") if k in core}
    plugins = [p for p in d.get("plugins") or [] if isinstance(p, dict)]
    rows = [{"name": p.get("name"), **_health_row(p)} for p in plugins]
    bad = [
        r
        for r in rows
        if r["health"] not in (None, "ok")
        or r["problems"]
        or (r["enabled"] is not False and r["status"] not in (None, *_OK_STATUSES))
    ]
    bad.sort(key=lambda r: _STATE_RANK.get(r["health"], 2))
    if bad:
        out["plugins"] = bad

    broker = d.get("broker")
    if isinstance(broker, dict):
        b: dict = {"available": broker.get("available")}
        if broker.get("knocked_off"):
            b["knocked_off"] = broker["knocked_off"][:_KEEP]
        deny = broker.get("deny")
        if isinstance(deny, dict) and (deny.get("entries") or deny.get("enforced") is False):
            b["deny"] = {
                "enforced": deny.get("enforced"),
                "entries": (deny.get("entries") or [])[:_KEEP],
            }
        if len(b) > 1 or b["available"] is False:
            out["broker"] = b

    commands = d.get("commands")
    if isinstance(commands, dict):
        c = {k: _first(commands.get(k)) for k in ("failed", "unconfirmed") if commands.get(k)}
        if c:
            out["commands"] = c

    silent = [s for s in d.get("silent_devices") or [] if isinstance(s, dict)]
    if silent:
        out["silent_devices"] = [
            {"plugin_id": s.get("plugin_id"), **_first(s.get("devices"), 5)} for s in silent
        ]

    for key in ("rule_steps", "restarts"):
        if d.get(key):
            out[key] = _first(d[key])

    logs = d.get("logs")
    if isinstance(logs, dict) and (logs.get("counts") or logs.get("recent")):
        out["logs"] = {
            "counts": logs.get("counts"),
            # Newest first, as homeCore sends them.
            "recent": (logs.get("recent") or [])[:5],
        }
    if d.get("generated_at"):
        out["generated_at"] = d["generated_at"]
    return out


async def _whats_wrong_fallback(note: str) -> dict:
    health, alerts = await asyncio.gather(plugin_health(), _alerts_or_none())
    summary = []
    for r in health["attention"]:
        problems = r["problems"] or r["notices"]
        said = "; ".join(str(x.get("message")) for x in problems if x.get("message"))
        state = r["health"] if r["health"] not in (None, "ok") else r["status"]
        summary.append(f"{r['plugin_id']} is {state}" + (f": {said}" if said else ""))
    out: dict = {"note": note, "summary": summary}
    if health["attention"]:
        out["plugins"] = health["attention"]
    out["plugins_ok"] = health["ok"]
    if isinstance(alerts, list) and alerts:
        summary.append(f"{len(alerts)} alert{'s' if len(alerts) != 1 else ''} raised")
        out["alerts"] = _first(alerts)
    return out


async def _alerts_or_none() -> Any:
    try:
        got = await client().get("/alerts")
    except httpx.HTTPError:
        return None
    if isinstance(got, dict):
        got = got.get("alerts", [])
    return got


async def list_alerts() -> Any:
    """What needs attention now: the alerts homeCore is raising, most
    serious first, then newest.

    homeCore raises and clears them itself: something wet, smoke, a jammed
    lock, a low battery, a device offline for five minutes, an alert rule's
    time condition, or a plugin's own alert about its devices. Each has a
    kind, severity, device, message, when it was raised and whether it was
    acknowledged; a plugin's alert may carry an ``action`` (its button).
    Ignored alerts are left out."""
    return await client().get("/alerts")


async def audit_log(
    event_type: str | None = None,
    actor_id: str | None = None,
    target_kind: str | None = None,
    target_id: str | None = None,
    result: str | None = None,
    from_: str | None = None,
    to: str | None = None,
    limit: int = 50,
) -> Any:
    """Who changed what: homeCore's audit log, newest first.

    Every change made through the API is recorded: sign-ins, keys, users,
    devices, rooms, scenes, automations, plugin settings, backups. Filters,
    all optional:
      - event_type: such as ``automation.updated`` or ``auth.login``
      - actor_id:   the user or key owner's id
      - target_kind / target_id: what was changed (``automation`` and a
                    rule id, ``api_key``, ``user``, ``device``, ...)
      - result:     ``success``, ``denied`` or ``error``
      - from_ / to: RFC 3339 times
    Answers "who turned this automation off?" or "what changed last
    night?". Needs the audit:read scope."""
    return await client().get(
        "/audit",
        event_type=event_type,
        actor_id=actor_id,
        target_kind=target_kind,
        target_id=target_id,
        result=result,
        **{"from": from_},
        to=to,
        limit=max(1, min(limit, 500)),
    )


async def paused_rules() -> Any:
    """The automations another automation has paused: ``{paused: [rule ids]}``.

    A rule's PauseRule step pauses another until a ResumeRule step or a
    person resumes it; a paused rule doesn't run even though it is turned
    on, which is a common answer to "why didn't it run?". Pauses are kept
    in memory: a restart resumes them all."""
    return await client().get("/automations/paused")


async def stale_rule_refs() -> Any:
    """Automations that name devices homeCore no longer has, and which.

    A device that was removed or renamed leaves its id behind in rules
    that used it; those triggers never fire and those actions go nowhere.
    Another common answer to "why didn't it run?"."""
    return await client().get("/automations/stale-refs")


async def hub_variables() -> Any:
    """The hub variables automations have set, as they are now.

    Rules can set and test variables (counters, flags, last-seen times).
    A rule whose condition reads one behaves on its current value, so this
    shows what it saw. Variables live in memory: after a restart there are
    none until a rule sets one."""
    return await client().get("/automations/variables")


async def orphaned_devices() -> Any:
    """Devices homeCore holds that no plugin manages any more.

    Usually left behind by a plugin that was removed, or that renamed its
    devices. They never update, and automations that use them do nothing."""
    return await client().get("/devices/orphaned")


async def vocabulary_check() -> Any:
    """Automations, scenes and devices checked against what devices take.

    Finds commands and conditions that use a name or value a device doesn't
    accept, most serious first: ``broken`` (a device that isn't there, an
    action it never declared), ``undeclared`` (a key its schema doesn't
    have), ``rename`` (an old spelling, with what to use ``instead``) and
    ``unit`` (another unit, such as a temperature not in °C). Such a
    command is accepted and then does nothing, so this explains "the
    automation ran but the light didn't change". Changes nothing."""
    return await client().get("/system/vocabulary-check")


async def system_versions() -> Any:
    """Which version of everything is running: core, its parts, the web app
    and each plugin. Check it before reading a changelog or blaming a bug
    that a release fixed."""
    return await client().get("/system/versions")


async def plugin_runtimes() -> dict:
    """The plugin runtimes (the hosts that run Python and other non-Rust
    plugins away from homeCore), how each is doing, and which plugins are
    placed on which, with the interpreter each runs on.

    ``runtimes`` rows carry the runtime's status, host version, last
    contact and whether it is outdated; ``placements`` say which plugin
    version is meant to be on which runtime. Admins only (plugins:write)."""
    c = client()
    runtimes = await c.get("/plugin-runtimes")
    placements = await c.get("/plugin-runtimes/placements")
    return {
        "runtimes": runtimes.get("runtimes", runtimes) if isinstance(runtimes, dict) else runtimes,
        "placements": placements.get("placements", placements)
        if isinstance(placements, dict)
        else placements,
    }


async def list_backups() -> Any:
    """The backups homeCore keeps on its own schedule: each one's name, size
    and when it was made, with how often it makes one and how many it keeps.
    Check it before a risky change, or when asked whether the house is
    backed up. Admins only."""
    return await client().get("/system/backups")
