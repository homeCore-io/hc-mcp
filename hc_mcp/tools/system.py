"""System health / status tools, and the embedded MQTT broker.

``broker_connections`` and ``broker_deny`` read and change what homeCore's
broker lets in (core 0.1.133, admins only). Adding or removing a deny entry
is gated by ``HC_MCP_ALLOW_WRITE=broker`` (or ``all``); listing is not.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC

import httpx

from ..permissions import ensure_write
from ..server_state import client

#: The write category for the broker's deny list.
BROKER_WRITE = "broker"
DENY_ACTIONS = ("list", "add", "remove")
#: Stale heartbeat, for the fallback check on an older core.
STALE_HEARTBEAT_SECS = 120

_OLD_CORE = "This homeCore is older than 0.1.133 and can't show broker connections."
_EXTERNAL = (
    "homeCore uses an external MQTT broker ([broker] external_url), so it "
    "can't see or refuse that broker's connections."
)
_NOT_ADMIN = "homeCore shows the broker's connections to admins only, and this key isn't one."


async def system_health() -> dict:
    """Return homeCore overall health: uptime, version, DB sizes,
    plugin/device/rule counts. Use as a first check when investigating
    a "why isn't X working?" question; ``whats_wrong`` says what is
    actually wrong."""
    return await client().system_status()


async def broker_diagnose() -> dict:
    """Is homeCore's embedded MQTT broker letting the plugins talk?

    Reads ``/broker/connections`` (core 0.1.133) and the plugin list:
      - ``live``: how many connections are up; ``duplicate_client_ids``
        lists any client id with more than one live connection
      - ``knocked_off``: client ids the broker keeps dropping because
        another connection came in under the same id (two copies of a
        plugin, or something else using its id), with counts
      - ``replaced``: the recently closed connections that were knocked off,
        with the peer address each came from (which copy it was)
      - ``refused``: recent logins the broker refused or denied
      - ``plugins``: active/offline counts and plugins whose heartbeat is
        over 120 s old
      - ``broker_likely_healthy`` and a plain ``advice``

    Use it when a plugin's devices stop answering or ``plugin_health``
    flags ``knocked_off`` or ``duplicate_instance``; then
    ``broker_connections`` for the full list, ``broker_deny`` to refuse a
    stray connection. On an older core, an external broker or a key that
    isn't an admin's, it falls back to judging by heartbeats alone
    (``source: heartbeats``) and says why in ``note``."""
    c = client()
    status, plugins = await _gather(c)
    heartbeats = _heartbeat_summary(plugins)
    base = {
        "core_uptime_secs": status.get("uptime_seconds"),
        "version": status.get("version"),
        "plugins": heartbeats,
    }
    try:
        conns = await c.broker_connections()
    except httpx.HTTPStatusError as e:
        note = {404: _OLD_CORE, 503: _EXTERNAL, 403: _NOT_ADMIN}.get(e.response.status_code)
        if note is None:
            raise
        return {
            **base,
            "source": "heartbeats",
            "note": note,
            "broker_likely_healthy": (
                status.get("uptime_seconds", 0) > 0
                and heartbeats["active"] > 0
                and len(heartbeats["stale_heartbeat"]) == 0
            ),
        }

    live = [x for x in conns.get("live") or [] if isinstance(x, dict)]
    recent = [x for x in conns.get("recent") or [] if isinstance(x, dict)]
    per_id: dict[str, int] = {}
    for x in live:
        if x.get("client_id"):
            per_id[x["client_id"]] = per_id.get(x["client_id"], 0) + 1
    duplicates = sorted(cid for cid, n in per_id.items() if n > 1)
    knocked = conns.get("knocked_off") or []
    replaced = [_conn(x) for x in recent if x.get("replaced")][:10]
    refused = [_conn(x) for x in recent if x.get("login") in ("refused", "denied")][:10]

    advice = []
    if knocked:
        ids = ", ".join(str(k.get("client_id")) for k in knocked[:3])
        advice.append(
            f"Something else keeps connecting as {ids}, so the broker drops one "
            "connection for the other and commands get lost. Compare the peers in "
            "`replaced` with the live connection: a second copy of the plugin "
            "needs stopping; a stray connection can be refused with broker_deny."
        )
    if heartbeats["stale_heartbeat"]:
        advice.append(
            "Some active plugins haven't sent a heartbeat for over 2 minutes; "
            "see plugin_health and plugin_logs for them."
        )
    return {
        **base,
        "source": "broker",
        "live": len(live),
        "duplicate_client_ids": duplicates,
        "knocked_off": knocked,
        "knocked_off_window_secs": conns.get("knocked_off_window_secs"),
        "replaced": replaced,
        "refused": refused,
        "deny_enforced": conns.get("deny_enforced"),
        "broker_likely_healthy": (
            status.get("uptime_seconds", 0) > 0
            and not knocked
            and not duplicates
            and not heartbeats["stale_heartbeat"]
        ),
        "advice": advice or ["Nothing wrong with the broker's connections."],
    }


async def broker_connections(client_id: str | None = None, recent: int = 50) -> dict:
    """Who is connected to homeCore's MQTT broker, and from where.

    ``live``: every connection up now (client_id, user, peer address,
    listener, connected_at, login, knock_offs), oldest first. ``recent``:
    the newest ``recent`` closed connections (default 50, at most 200),
    each with closed_at and ``reason``; ``replaced: true`` means another
    connection with its client id pushed it off. ``knocked_off``: client
    ids being pushed off, with counts. ``deny_enforced``: whether
    ``broker_deny`` can refuse anything. ``client_id`` narrows it all to
    one id, such as ``plugin.hue``.

    Use it to find a second copy of a plugin or a stray device using a
    plugin's id (``plugin_health`` flags ``knocked_off`` or
    ``duplicate_instance``): the peer addresses say where each copy runs.
    Core 0.1.133 or later, admins only."""
    try:
        got = await client().broker_connections()
    except httpx.HTTPStatusError as e:
        raise _broker_error(e) from e
    recent = max(0, min(recent, 200))
    out = dict(got) if isinstance(got, dict) else {"live": [], "recent": []}

    def mine(x: dict) -> bool:
        return client_id is None or x.get("client_id") == client_id

    out["live"] = [x for x in out.get("live") or [] if mine(x)]
    out["recent"] = [x for x in out.get("recent") or [] if mine(x)][:recent]
    out["knocked_off"] = [x for x in out.get("knocked_off") or [] if mine(x)]
    return out


async def broker_deny(
    action: str = "list",
    client_id: str | None = None,
    peer: str | None = None,
    duration_secs: int = 3600,
    reason: str | None = None,
    deny_id: str | None = None,
) -> dict:
    """The broker's deny list: logins it refuses for a while.

    ``action``:
      - ``list`` (default): ``{enforced, entries}``; each entry has id,
        label, client_id, peer, reason, expires_at and how many logins it
        refused.
      - ``add``: refuse logins by ``client_id`` from anywhere, by ``peer``
        (an IP address) for any client id, or both: that id from that
        address. ``duration_secs`` 60 to 604800 (default an hour);
        ``reason`` in plain words. Prefer both client_id and peer, so the
        real plugin keeps connecting and only the stray copy is refused.
      - ``remove``: lift entry ``deny_id`` (from ``list``).

    Use it after ``broker_connections`` shows a stray connection knocking
    a plugin off. Checked at login: a connection already up stays until it
    reconnects (a knocking one does within seconds). homeCore's own
    connection is never refused. Kept in memory: a restart clears it. If
    ``enforced`` is false the broker asks for no logins and refuses
    nothing. Core 0.1.133 or later, admins only.

    Write-gated: ``add`` and ``remove`` require
    ``HC_MCP_ALLOW_WRITE=broker`` (or ``all``); ``list`` does not."""
    if action not in DENY_ACTIONS:
        raise ValueError(f"action must be one of {', '.join(DENY_ACTIONS)}")
    c = client()
    try:
        if action == "list":
            return await c.broker_deny_list()
        ensure_write(BROKER_WRITE)
        if action == "add":
            if not client_id and not peer:
                raise ValueError("add needs a client_id, a peer address, or both")
            body: dict = {"duration_secs": max(60, min(duration_secs, 604800))}
            if client_id:
                body["client_id"] = client_id
            if peer:
                body["peer"] = peer
            if reason:
                body["reason"] = reason
            return await c.broker_deny_add(body)
        if not deny_id:
            raise ValueError("remove needs the deny_id of an entry (see action='list')")
        return await c.broker_deny_remove(deny_id)
    except httpx.HTTPStatusError as e:
        raise _broker_error(e, action) from e


def _broker_error(e: httpx.HTTPStatusError, action: str | None = None) -> Exception:
    code = e.response.status_code
    if code == 403:
        return PermissionError(_NOT_ADMIN)
    if code == 503:
        return RuntimeError(_EXTERNAL)
    if code == 404 and action == "remove":
        return RuntimeError("No such deny entry; it may already have expired.")
    if code == 404:
        return RuntimeError(_OLD_CORE)
    return RuntimeError(f"broker request failed: HTTP {code} — {e.response.text or '(empty body)'}")


def _conn(x: dict) -> dict:
    keys = ("client_id", "peer", "user", "connected_at", "closed_at", "login", "reason")
    return {k: x[k] for k in keys if x.get(k) is not None}


def _heartbeat_summary(plugins: list[dict]) -> dict:
    now = time.time()
    stale: list[dict] = []
    active = 0
    offline = 0
    for p in plugins:
        hb = p.get("last_heartbeat")
        hb_age = None if hb is None else _seconds_since_iso(hb, now)
        if p.get("status") == "active":
            active += 1
            if hb_age is not None and hb_age > STALE_HEARTBEAT_SECS:
                stale.append(
                    {
                        "plugin_id": p.get("plugin_id"),
                        "status": p.get("status"),
                        "last_heartbeat_age_secs": int(hb_age),
                    }
                )
        else:
            offline += 1
    return {"total": len(plugins), "active": active, "offline": offline, "stale_heartbeat": stale}


async def _gather(c) -> tuple[dict, list[dict]]:
    """Pull system_status + list_plugins concurrently."""
    return await asyncio.gather(
        c.system_status(),
        c.list_plugins(),
    )


def _seconds_since_iso(iso: str, now: float) -> float | None:
    from datetime import datetime

    try:
        # homeCore emits RFC 3339 with a trailing Z, which fromisoformat has
        # accepted natively since 3.11 — this package requires 3.11, so the
        # old `.replace("Z", "+00:00")` dance is gone (ruff FURB162).
        dt = datetime.fromisoformat(iso)
    except (ValueError, TypeError, AttributeError):
        # TypeError covers a non-string — previously that surfaced as
        # AttributeError from the `.replace()` on the way in, so dropping the
        # replace quietly narrowed what this tolerated. system_health reports
        # on every plugin in one call and must not die on one bad field.
        return None
    # A naive datetime means the timestamp carried no offset at all; treat it
    # as UTC rather than letting .timestamp() silently read it as local time.
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return now - dt.timestamp()
