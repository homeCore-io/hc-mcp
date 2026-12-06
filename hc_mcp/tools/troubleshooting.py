"""Diagnostic / troubleshooting tools.

The three log tools read ``GET /api/v1/logs``: the newest matching lines of
the ring buffer homeCore keeps of its own log and every plugin's, filtered on
the server. That is real history, so a tool call can look back at what
already happened; to see what an action just caused, note the time first and
pass it as ``since``. From core 0.1.133 they can also search by text (``q``)
and read the log kept on disk (``persisted``), which reaches back past the
ring; ``log_summary`` reads ``GET /logs/summary``, the same lines grouped and
counted.

homeCore serves logs to admins only. A user's token counts if they are an
admin; an API key counts only if it holds ``users:write``.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import httpx

from ..server_state import client

#: GET /logs returns at most this many lines.
MAX_LINES = 1000
#: log_summary looks back at most a week.
MAX_SUMMARY_SECS = 7 * 24 * 3600

_NEEDS_ADMIN = (
    "homeCore serves logs to admins only, and this key isn't one. An API key "
    "counts as an admin only if it holds the users:write scope: use an admin "
    "user's key, or make a key with users:write for hc-mcp."
)
_LOGS_OFF = "Log streaming is turned off in homeCore's config."


def _log_error(e: httpx.HTTPStatusError) -> Exception | None:
    if e.response.status_code == 403:
        return PermissionError(_NEEDS_ADMIN)
    if e.response.status_code == 503:
        return RuntimeError(_LOGS_OFF)
    return None


async def _read(
    *,
    lines: int,
    level: str | None,
    plugin_id: str | None = None,
    target: str | None = None,
    since: str | None = None,
    grep: str | None = None,
    q: str | None = None,
    persisted: bool = False,
) -> dict:
    lines = max(1, min(lines, MAX_LINES))
    grep_re = re.compile(grep) if grep else None
    # Core trims q and ignores it when empty; so do we.
    needle = (q or "").strip()
    try:
        got = await client().logs(
            level=level,
            plugin_id=plugin_id,
            target=target,
            since=since,
            # A grep filters what came back, and an older core ignores q (it
            # is filtered here instead), so ask for the most there is.
            limit=MAX_LINES if grep_re or needle else lines,
            q=needle or None,
            persisted=persisted or None,
        )
    except httpx.HTTPStatusError as e:
        mapped = _log_error(e)
        if mapped:
            raise mapped from e
        raise
    got = got if isinstance(got, dict) else {}
    out = got.get("lines", [])
    # Core 0.1.133 matches q itself (and says `persisted` in its reply): its
    # match is wider than the message, so filtering again would drop lines.
    # An older core ignores q: match as it would, message or any field.
    if needle and "persisted" not in got:
        low = needle.lower()
        out = [
            ln
            for ln in out
            if low in str(ln.get("message", "")).lower()
            or (ln.get("fields") is not None and low in str(ln.get("fields")).lower())
        ]
    if grep_re:
        out = [ln for ln in out if grep_re.search(ln.get("message", ""))]
    out = out[-lines:]
    return {"count": len(out), "lines": out}


async def core_logs(
    lines: int = 100,
    level: str = "info",
    target: str | None = None,
    since: str | None = None,
    grep: str | None = None,
    q: str | None = None,
    persisted: bool = False,
) -> dict:
    """The newest lines of homeCore's log, oldest first: core's own lines
    and every plugin's.

    Filters, all optional:
      - level:  the least severe level to include: trace, debug, info
                (default), warn or error
      - target: a module prefix, such as ``hc_core::engine``
      - since:  an RFC 3339 time; only lines after it. Note the time before
                you trigger something, then read what followed.
      - q:      plain text the line must contain, in its message or any
                field name or value (not case-sensitive), such as a device
                id. Searched on the server, so it finds a line among many.
      - grep:   a regular expression matched against each line's message
      - persisted: true reads the log homeCore keeps on disk instead of the
                in-memory ring, to look back further (hours or days, such
                as before a restart). Core 0.1.133 or later.

    Returns ``{count, lines}``; each line has timestamp, level, target,
    message and fields (a plugin's lines carry ``fields.plugin_id``). At
    most 1000 lines. For "what keeps going wrong?" use ``log_summary``
    first, then this with ``q`` set to one of its messages. Logs are for
    admins: a key without users:write is refused."""
    return await _read(
        lines=lines, level=level, target=target, since=since, grep=grep, q=q, persisted=persisted
    )


async def plugin_logs(
    plugin_id: str,
    lines: int = 100,
    level: str = "info",
    since: str | None = None,
    grep: str | None = None,
    q: str | None = None,
    persisted: bool = False,
) -> dict:
    """The newest lines one plugin's process logged, oldest first.

    ``plugin_id`` is exact (``plugin.hue``), and catches everything that
    process emitted: its own modules, the SDK's and its dependencies'.
    Same ``level``, ``since``, ``q``, ``grep`` and ``persisted`` filters as
    ``core_logs``. Use it once ``whats_wrong`` or ``plugin_health`` has
    named the plugin, to read what it said about itself."""
    return await _read(
        lines=lines,
        level=level,
        plugin_id=plugin_id,
        since=since,
        grep=grep,
        q=q,
        persisted=persisted,
    )


async def find_recent_errors(
    lines: int = 50,
    since: str | None = None,
    q: str | None = None,
    persisted: bool = False,
) -> dict:
    """The newest warnings and errors across core and every plugin, oldest
    first. A first step when something is wrong and you don't yet know
    where: each line's ``target`` and ``fields.plugin_id`` say which part
    is unhappy. ``q`` and ``persisted`` as for ``core_logs``.

    For the same warnings grouped and counted (one noisy line repeated a
    thousand times hides the rest), use ``log_summary``. For errors alone,
    use ``core_logs`` with ``level = "error"``."""
    return await _read(lines=lines, level="warn", since=since, q=q, persisted=persisted)


async def log_summary(since_secs: int = 3600, level: str = "warn", persisted: bool = False) -> dict:
    """What the log keeps saying: lines from the last ``since_secs`` seconds
    (default an hour, at most a week) at ``level`` or worse (default warn),
    grouped by level, target and message, most frequent first.

    ``persisted`` true also counts the warnings kept on disk, older than the
    in-memory ring reaches — use it for a window of hours or days, or for
    what happened before a restart.

    Returns ``{window_secs, groups}``; each group has level, target,
    message, count, and the first and last time it was logged, plus
    ``plugin_id`` when a plugin logged it (absent for core's own lines).
    Reach for it when asked "what's been going wrong?" or when
    ``find_recent_errors`` is one message over and over; then read one
    group in full with ``core_logs(q=...)``, or ``plugin_logs`` for a
    group with a ``plugin_id``. On a core older than 0.1.133 it is worked
    out from the newest 1000 lines instead, and says so in ``note``.
    Admins only."""
    since_secs = max(60, min(since_secs, MAX_SUMMARY_SECS))
    try:
        got = await client().logs_summary(
            since_secs=since_secs, level=level, persisted=persisted or None
        )
    except httpx.HTTPStatusError as e:
        if e.response.status_code != 404:
            mapped = _log_error(e)
            if mapped:
                raise mapped from e
            raise
        return await _summary_from_lines(since_secs, level, persisted)
    if isinstance(got, dict):
        groups = got.get("groups") or []
        got = {**got, "groups": sorted(groups, key=lambda g: -(g.get("count") or 0))}
    return got


async def _summary_from_lines(since_secs: int, level: str, persisted: bool = False) -> dict:
    """An older core has no /logs/summary: group the newest lines here."""
    since = (datetime.now(UTC) - timedelta(seconds=since_secs)).isoformat().replace("+00:00", "Z")
    got = await _read(lines=MAX_LINES, level=level, since=since, persisted=persisted)
    groups: dict[tuple, dict] = {}
    for ln in got["lines"]:
        fields = ln.get("fields")
        plugin_id = fields.get("plugin_id") if isinstance(fields, dict) else None
        key = (ln.get("level"), ln.get("target"), ln.get("message"), plugin_id)
        ts = ln.get("timestamp")
        g = groups.get(key)
        if g is None:
            groups[key] = {
                "level": key[0],
                "target": key[1],
                "message": key[2],
                "count": 1,
                "first": ts,
                "last": ts,
                # As core's groups: present only for a plugin's lines.
                **({"plugin_id": plugin_id} if plugin_id else {}),
            }
        else:
            g["count"] += 1
            g["last"] = ts
    return {
        "window_secs": since_secs,
        "groups": sorted(groups.values(), key=lambda g: -g["count"]),
        "note": (
            "This homeCore is older than 0.1.133 and can't summarise its log; "
            f"this is grouped from the newest {got['count']} lines."
        ),
    }
