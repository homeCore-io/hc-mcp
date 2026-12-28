# hc-mcp

Claude for [homeCore](https://github.com/homeCore-io/homeCore), two ways from
one set of tools:

- **The Assistant.** Installed as a plugin, it puts an **Ask** button on every
  page of the homeCore app. Ask what is wrong, why an automation didn't run, or
  to turn something on, and it answers from the live house.
- **An MCP server.** Claude Desktop, Claude Code or any other
  [Model Context Protocol](https://modelcontextprotocol.io) client can read a
  running homeCore and, where you allow it, change it.

```text
You        Why didn't the porch light come on at sunset?
Assistant  (reads the automation, its last runs and the lamp's history)
           "Porch at sunset" ran at 4:46 PM and sent On, but the lamp never
           confirmed it: it has been offline since 2:10 PM.
```

*An example of the kind of answer, not a recording.*

Both read as much as they like and change only what you switch on, and
anything that touches a lock, door or alarm needs its own switch as well.

Docs: [the Assistant](https://homecore.io/docs/plugins/assistant) and
[hc-mcp](https://homecore.io/docs/tools/hc-mcp). The design and the full tool
inventory are in [`DESIGN.md`](DESIGN.md).

## The Assistant

Install **Assistant** from the Catalog in the app (Settings › Plugins). It is
the plugin `plugin.mcp` and runs in a Python plugin runtime. The **Ask**
button then opens a chat with Claude about the house. Everyone signed in can
chat, and it never goes beyond what the person asking may do.

To run it by hand:

```bash
hc-mcp plugin /path/to/config.toml        # by hand
python -m hc_mcp.plugin /path/to/config.toml   # how a Python runtime runs it
```

homeCore passes the config file (its `[homecore]` table: broker and plugin
credentials), mints the plugin its own REST key on every start (the manifest's
`api_scopes`; nothing to paste), and says who is asking with every action.
The plugin needs `homecore-plugin-sdk` 0.5.13 or later.

**Settings** (Settings > Plugins > Assistant, admins only): the Claude API key
(from console.anthropic.com; stored by the plugin, never sent back to a
browser), the model (Claude Sonnet 5.5 by default, Opus 5.5, Haiku 4.5), what
it may do (control devices, make and change automations, locks, doors and
security, ask before every change), how long chats are kept (30 days, 7
days, or not at all), and under **Admin access** an optional admin API key.
Without that key the tools that need an admin (logs, the broker's
connections) are not offered in a chat.

**What it may do in chat** is the intersection of three things: the tool's
category is switched on in the settings, the person asking holds the tool's
homeCore scopes, and the plugin's own key does. Anything that changes the
house shows a confirm card first (unless "Ask before every change" is off),
and a device that counts for security needs "Locks, doors and security" too.

**Where it keeps things**: `settings.json` and one folder of chats per
person, in its data folder: `HC_MCP_DATA_DIR`, else `[assistant].data_dir`
in the config, else (in a runtime) `.../plugins/plugin.mcp/data` so upgrades
keep it, else `hc-mcp-data` beside the config. Chats never go to homeCore.

**The screens** ship in `ui/` (plain custom elements, no build step):
`hc-mcp-chat` (slot `app.assistant`) and `hc-mcp-settings` (slot
`plugin.page`). The wheel carries them as `hc_mcp/ui`. What the chat action
streams to them is in [`docs/chat-events.md`](docs/chat-events.md).

### Releasing

Bump the version in `pyproject.toml` and `hc_mcp/__init__.py`, merge to
`main` and tag `v<version>`. `.github/workflows/release.yml` calls hc-scripts'
`python-release.yml`, which builds the runtime artifact (the plugin, the SDK
and every dependency as wheels, for x86_64 and aarch64), installs it offline
and starts it against a broker, then publishes the release and lists it in the
registry, where the Catalog finds it.

To build the artifact by hand: `hc-scripts/build-python-artifact.sh --plugin
clients/hc-mcp --sdk sdks/hc-plugin-sdk-py`.

## The MCP server's tools

### Read-only (always on)

| Tool | Endpoint | Use |
|---|---|---|
| `system_health` | `GET /system/status` | First-stop overall health |
| `whats_wrong` | `GET /diagnostics` | **Start here when something isn't working.** Everything homeCore knows is wrong, summary first, then plugins, broker, lost commands, quiet devices, rule steps, restarts, log counts. Falls back to plugin health + alerts on a core before 0.1.133 |
| `broker_diagnose` | `GET /broker/connections` + `/plugins` | Is the broker letting plugins talk: duplicate client ids, knock-offs, replaced and refused connections, stale heartbeats. Heartbeats only on an older core or an external broker |
| `broker_connections` | `GET /broker/connections` | Every live and recent broker connection with its peer address; narrow with `client_id` (admin, core 0.1.133) |
| `broker_deny` | `GET /broker/deny` | `action="list"` reads the deny list; `add` / `remove` are write-gated, see below (admin, core 0.1.133) |
| `list_plugins` | `GET /plugins` | Status of every plugin |
| `plugin_status` | `GET /plugins/:id` | One plugin in detail |
| `plugin_capabilities` | `GET /plugins/:id/capabilities` | Declared actions for a plugin |
| `list_devices` | `GET /devices` | Registered devices + state |
| `device_state` | `GET /devices/:id` + `/schema` | Single device + schema |
| `device_history` | `GET /devices/:id/history` | Time-series for a device attribute |
| `list_rules` | `GET /automations` | All automations |
| `get_rule` | `GET /automations/:id` | One automation full body |
| `rule_firings` | `GET /automations/:id/history` | Recent fire history; runs whose steps warned, failed or weren't confirmed carry `step_problems` |
| `rule_test` | `POST /automations/:id/test` | Dry-run a rule against current state, or as of a time (`at`) |
| `test_draft_rule` | `POST /automations/test` | Dry-run a rule body before saving it |
| `recent_events` | `GET /events` | Tail of the event ring buffer |
| `correlation_trace` | client-side filter | Walk a command's life cycle by the `correlation_id` `command_device` returns |
| `core_logs` | `GET /logs` | The newest lines of homeCore's log (`level`, `target`, `since`, `q` text search, `grep`, `persisted` for the log on disk) |
| `plugin_logs` | `GET /logs?plugin_id=` | The same for one plugin's process |
| `find_recent_errors` | `GET /logs?level=warn` | Warnings and errors across core + every plugin |
| `log_summary` | `GET /logs/summary` | What the log keeps saying: lines grouped by level, target and message, with counts (grouped client-side on an older core) |
| `list_plugin_actions` | (caps fanout) | Flatten every plugin manifest into one list of actions |
| `query_plugin_action` | `POST /plugins/:id/query` | Run a plugin action that only reads |
| `plugin_health` | `GET /plugins` | Every plugin's `health` (problems, remedies, remediation) and `instance`, flagging `duplicate_instance`, `knocked_off`, `unconfirmed` and `silent`; the ones needing attention first |
| `list_alerts` | `GET /alerts` | What needs attention now (wet, smoke, jammed, battery, offline, rules, plugins) |
| `audit_log` | `GET /audit` | Who changed what, filtered by event, actor, target, result and time |
| `paused_rules` | `GET /automations/paused` | Automations another automation has paused |
| `stale_rule_refs` | `GET /automations/stale-refs` | Automations naming devices that no longer exist |
| `hub_variables` | `GET /automations/variables` | The variables automations have set, as they are now |
| `orphaned_devices` | `GET /devices/orphaned` | Devices no plugin manages any more |
| `vocabulary_check` | `GET /system/vocabulary-check` | Commands and conditions a device won't take, and why |
| `system_versions` | `GET /system/versions` | Which version of everything is running |
| `plugin_runtimes` | `GET /plugin-runtimes` + `/placements` | Runtimes, their health, and which plugins run where (admin) |
| `list_backups` | `GET /system/backups` | The scheduled backups homeCore keeps (admin) |
| `list_scenes` / `list_rooms` | `GET /scenes`, `GET /areas` | The house's scenes and rooms, by id and name |
| `list_rotations` | `GET /rotations` | Presets, playlists and favorites a device plays one at a time: every choice in order by name, how it steps (in turn, shuffle, random), what plays now and next, and what plays after (names and upcoming need core 0.3.6) |
| `list_modes` | `GET /modes` | Every mode, whether it is on, and how a sun-following one follows the sun |
| `list_helpers` | `GET /glue` | homeCore's own virtual devices (switches, timers, counters…) and what each holds |
| `get_scene` | `GET /scenes/:id` | What a scene sets, device by device |
| `calendar_events` | `GET /calendars` + `/calendars/:id/events` | Events coming up in the house's calendars |
| `list_alert_rules` | `GET /alert-rules` + `/alert-ignores` | What raises alerts, and the alerts someone hid |
| `list_rule_groups` | `GET /automations/groups` | Automation groups and the automations in each |
| `removed_devices` | `GET /devices/removed` | Plugin devices someone removed, kept out |
| `notify_channels` | `GET /notify/channels` | The notification channels automations and alert rules can use |

The log tools, `broker_connections` and `broker_deny` need an admin's key:
homeCore serves logs and the broker's connections to admins only, and an API
key is an admin only if it holds `users:write`. The key
`hc-mcp setup` makes leaves that out on purpose (`users:write` can make
users and keys); add it with `--scopes` if hc-mcp should read them.
`whats_wrong` works with any key: without an admin's it reports plugin health
and alerts and says what it couldn't read.

### Write-gated (require `HC_MCP_ALLOW_WRITE`)

| Tool | Category | Effect |
|---|---|---|
| `invoke_plugin_action` | `plugin_actions` | POST `/plugins/:id/command` for non-streaming manifest actions (`/query` for read-only ones) |
| `await_streaming_plugin_action` | `plugin_actions` | POST + read SSE stream for streaming manifest actions; returns aggregated terminal payload |
| `command_device` | `device_commands` | PATCH `/devices/:id/state`: turn things on/off, set brightness, lock doors, etc. |
| `bulk_command` | `device_commands` | Fan out commands across many devices, 8 at a time; per-device success reported |
| `run_scene` | `device_commands` | POST `/scenes/:id/activate` |
| `play_rotation` | `device_commands` | POST `/rotations/:id/play`: the next preset or playlist, on its device or another |
| `skip_rotation` | `device_commands` | POST `/rotations/:id/advance`: move it on without playing |
| `acknowledge_alert` | `device_commands` | POST `/alerts/:id/acknowledge`: marks it seen; it stays until it clears |
| `room_lights` | `device_commands` | POST `/areas/:id/on` or `/off`: a room's lights only, restored as they were |
| `resume_rule` | `rule_mutations` | DELETE `/automations/:id/pause`: undo another automation's pause |
| `plugin_control` | `plugin_actions` | POST `/plugins/:id/start`, `/stop` or `/restart` (plugins homeCore runs) |
| `set_plugin_log_level` | `plugin_actions` | PATCH `/plugins/:id` `log_level`: lasts; put it back after debugging |
| `broker_deny` (`add` / `remove`) | `broker` | POST `/broker/deny` refuses logins by client id and/or address for a while; DELETE `/broker/deny/:id` lifts one. `list` needs no category |
| `enable_rule` / `disable_rule` | `rule_mutations` | PATCH `/automations/:id` to flip the enabled flag |
| `delete_rule` | `rule_mutations` | DELETE `/automations/:id`: permanent; read it first if it might be wanted again |
| `create_rule` | `rule_mutations` | POST `/automations` with a full Rule body |
| `update_rule` | `rule_mutations` | PUT `/automations/:id`: full replace of the rule body |
| `set_mode` | `device_commands` | PATCH `/devices/core.mode_*/state`: turn a mode on or off |
| `timer` | `device_commands` | PATCH `/devices/core.timer_*/state`: start, pause, resume, cancel, restart or extend a timer |
| `run_rule` | `rule_mutations` | POST `/automations/:id/run`: run an automation now, with or without its only-ifs |
| `set_rule_group` | `rule_mutations` | POST `/automations/groups/:id/enable` or `/disable`: every automation in a group |
| `update_device` | `house_setup` | PATCH `/devices/:id`: rename a device or move it to another room (never whether it counts for security) |
| `bring_back_device` | `house_setup` | DELETE `/devices/removed/:id`: stop keeping a removed device out |
| `save_scene` / `delete_scene` | `house_setup` | POST `/scenes`, PUT or DELETE `/scenes/:id` |
| `save_rotation` / `delete_rotation` | `house_setup` | POST `/rotations`, PUT or DELETE `/rotations/:id` |
| `create_helper` / `update_helper` / `delete_helper` | `house_setup` | POST `/glue`, PATCH or DELETE `/glue/:id` |
| `save_alert_rule` / `delete_alert_rule` | `house_setup` | POST `/alert-rules`, PUT or DELETE `/alert-rules/:id` (`automations=disable` or `delete` for a rule that starts automations) |
| `ignore_alerts` / `unignore_alerts` | `house_setup` | POST `/alert-ignores`, DELETE `/alert-ignores/:id` |

Set `HC_MCP_ALLOW_WRITE` to a comma-separated list of categories (or
`all`) in the hc-mcp environment to enable. Each category is opt-in
independently. For example, `HC_MCP_ALLOW_WRITE=device_commands` lets
Claude turn on lights but not edit rules.

`broker` is for the broker's deny list only: it can refuse a plugin's own
client id, so it is kept apart from `plugin_actions`. A deny entry lives
in homeCore's memory and a restart clears it.

**Locks, doors and security.** A change that touches a device counting
for security (locks, doors, windows, covers, garages, alarms, or any
device marked so) also needs `security` in the list:
`HC_MCP_ALLOW_WRITE=device_commands,security`. That covers a device
command, a scene or automation that names one, and a plugin action that
names one or belongs to a plugin that owns one (a read-only action never
counts), running an automation or group that names one, and house setup
that reaches one: a scene or rotation for it, an alert rule on it, or
hiding alerts that could be its. `all` includes it.
The in-app chat applies the same check, with
its "Locks, doors and security" setting.

```bash
# In your Claude Desktop / Claude Code MCP server entry:
"env": {
  "HC_MCP_ALLOW_WRITE": "device_commands,rule_mutations,house_setup,plugin_actions"
}
```

Streaming plugin actions are handled by `await_streaming_plugin_action`,
which reads the SSE stream until a terminal stage and returns the
aggregated result. Tools work universally regardless of how homeCore
was installed (local, docker, remote): they all go through the REST
API.

## Skills: how-to guides

hc-mcp ships homeCore's skills from
[homeCore-io/skills](https://github.com/homeCore-io/skills):
`dev-environment`, `install-and-setup`, `plugin-development` and
`espresense-tuning`. An MCP client
sees each as a prompt (start a conversation with it), can read every file as a
`homecore-skill://<skill>/<file>` resource, and has two tools, `list_skills`
and `read_skill`. The Assistant knows the skills by name and reads one when
someone asks how to do something.

The copy lives in `hc_mcp/skills`. After the skills repo changes, refresh it
with `scripts/sync-skills.sh` (it reads `../../skills`, or a path you give it).

## Install the MCP server

```bash
cd clients/hc-mcp
python3 -m venv .venv
.venv/bin/pip install -e .
```

Python ≥ 3.11 required (TOML stdlib + modern type syntax).

## Configure

The packaged `hc-mcp setup` command issues an API key against a running
homeCore and writes the config file at `~/.config/hc-mcp/config.toml`
(0600). Two auth paths into homeCore:

```bash
# Option A: you already have an admin JWT (e.g. from the admin UI's
#            "API tokens" panel):
hc-mcp setup --base-url http://192.168.1.10:8080 \
             --admin-token "$ADMIN_JWT"

# Option B: log in via /auth/login first:
hc-mcp setup --base-url http://192.168.1.10:8080 \
             --username admin
# (password prompted on stdin)

# To rotate the key on a host that's already configured:
hc-mcp setup --rotate
```

Defaults: label `hc-mcp`, scopes
`areas:read,automations:read,automations:write,audit:read,devices:command,devices:read,plugins:read,plugins:write,scenes:read,scenes:run`
(the scope behind each `HC_MCP_ALLOW_WRITE` category, so allowing one works),
no expiry. Override with `--label`, `--scopes a,b,c`, `--expires-days N`.

> The admin JWT is only used for the `/auth/api-keys` POST during
> setup; hc-mcp never stores it. The persisted config holds only the
> generated long-lived API key.

### Manual fallback

If you'd rather not run setup, write the config yourself:

```toml
[homecore]
base_url = "http://127.0.0.1:8080"
api_key  = "hc_sk_…"        # from the admin UI or a prior setup run
# timeout_secs = 30.0
```

Or set `HC_MCP_BASE_URL` / `HC_MCP_API_KEY` env vars.

## Wire into a Claude client

### Claude Code

Add to `~/.claude.json` (or a project's `.mcp.json`):

```json
{
  "mcpServers": {
    "homecore": {
      "command": "/path/to/hc-mcp/.venv/bin/hc-mcp"
    }
  }
}
```

### Claude Desktop

`~/Library/Application Support/Claude/claude_desktop_config.json` (macOS)
or the equivalent on your platform, in the same shape as above.

## Run standalone

To smoke-test outside an MCP client:

```bash
.venv/bin/hc-mcp --help
```

The server speaks MCP over stdio; you can drive it with the MCP
inspector or any conformant client.

## Current limitations

- **stdio only.** HTTP/SSE transport (so Claude Desktop on another
  machine can connect over Tailscale) lands in a follow-up.
- **No install-aware substrate.** Tools that would need direct host
  access (journalctl, `docker logs`, config-file reads, service
  restarts) are not yet implemented.
- **No live MQTT tap.** `mqtt_tap` needs a persistent MQTT client;
  deferred to Phase 4.

## Roadmap

See `DESIGN.md`. Briefly:

- **Phase 3**: plugin scaffolding (`scaffold_plugin`, `check_plugin`).
- **Phase 4 (advanced)**: MQTT tap, rule graph, anomaly detection,
  audit tools.
- **Install-aware substrate**: deferred; to be looked at again after a scope review.

## License

Apache-2.0 OR MIT.
