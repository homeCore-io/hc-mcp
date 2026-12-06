"""Plugin inspection tools."""

from __future__ import annotations

from ..server_state import client


async def list_plugins() -> list[dict]:
    """List all known plugins with status, last heartbeat, version,
    and device count. Plugins that have published a capability manifest
    also show declared actions.

    Each has `health`: whether it can do its job, as homeCore works it
    out (`ok`, `degraded`, `failing`) with the problems behind it, such
    as being knocked off homeCore's broker by another connection under
    its id, not running, or the plugin's own error. `status` only says
    the process is alive: when devices ignore commands, read `health`, or
    start with `whats_wrong`, which covers every plugin and more."""
    return await client().list_plugins()


async def plugin_status(plugin_id: str) -> dict:
    """Detail for a single plugin. Use after `list_plugins` to drill
    into a specific one. The returned record includes `capabilities`
    (declared actions) when the plugin has published a manifest,
    and `health` (see `list_plugins`)."""
    return await client().get_plugin(plugin_id)


async def plugin_capabilities(plugin_id: str) -> dict:
    """Just the capability manifest for a plugin (404 if not yet
    published). Use to discover what plugin-specific commands exist —
    each action carries id, label, params schema, and `requires_role`."""
    return await client().get_plugin_capabilities(plugin_id)
