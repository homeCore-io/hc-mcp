---
name: espresense-tuning
description: Troubleshoots, tunes and optimizes room presence from the hc-espresense plugin (ESPresense nodes, one ESP32 per room, locating phones and watches by Bluetooth signal). Covers someone shown in the wrong room or none, flipping between neighbouring rooms, an automation that didn't run because presence was wrong, calibrating a phone, evening out the nodes' receivers, reach (max distance), live versus saved node settings, a node that has hung, and the locator's timing settings. Use it when someone says presence, ESPresense, a room, "it thinks I'm in", "not detected", "keeps switching", or an automation with a room condition didn't run. Also suits homeCore's in-app Assistant doing the tuning with the person, step by step.
license: MIT OR Apache-2.0
---

# Tune ESPresense room presence

Each room has an ESPresense node. Every node hears each phone's Bluetooth
signal (RSSI, in dBm: -50 is loud and close, -85 is faint) and turns it into
a distance with the phone's calibration. The plugin puts each person in the
room whose node is nearest, with some stickiness. Distances are only as true
as the signal behind them: walls, bodies, the TV and differences between the
node boards all move them. Most problems are one of five things, in this
order of likelihood:

1. **The phone's calibration is wrong** (its signal at 1 m).
2. **The nodes don't hear alike** (one board 5 dB louder than another).
3. **A node is badly placed** (behind the TV, in a cabinet, near metal).
4. **A node's reach (max distance) is too short or too long.**
5. **A node has hung or restarted** and lost live settings.

The locator's own timing (below) is rarely the cause; don't start there.

## If you are homeCore's Assistant

- Work with the person: they move the phones, you read the nodes. Ask for one
  physical step at a time ("put your phone 1 m from the office node, in the
  open, and tell me when it's there"), wait 15 s for readings to settle, then
  read.
- Reading is always safe: `query_plugin_action` on `plugin.espresense` with
  `readings` or `status`, `device_history` on a person's device, `get_rule`
  and `rule_firings` for an automation.
- Changing anything (calibrate, node settings, saving to a node, which
  restarts it) is a write: say exactly what you'll change on which node and
  get a yes first. `node_settings` and `save_node_settings` need an admin.
- Show the numbers you based a change on, in a short table, so the person can
  follow and check.

## Tools and actions

| What | How |
|---|---|
| Where everyone is, each node's signal for each phone, each node's live settings | `query_plugin_action` `status` |
| Each phone's average signal per node over the last 30 s, room changes in the last hour, settings a node never confirmed (0.1.10) | `query_plugin_action` `readings` (`window_secs`, optional `id`) |
| A person's rooms over time | `device_history` on `espresense.person_…`, attribute `room` |
| Why an automation didn't run | `rule_firings` (each condition's actual value) |
| Save a phone's calibration | `invoke_plugin_action` `calibrate` `{id, rssi_at_1m}` |
| Change a node's setting now, not saved | `invoke_plugin_action` `node_command` `{room, command: {max_distance_m, rx_offset_rssi, …}}` |
| What a node has saved | `invoke_plugin_action` `node_settings` `{room}` (admin) |
| Save settings on a node (it restarts, about 15 s) | `invoke_plugin_action` `save_node_settings` `{room, settings: {max_dist, rx_offset_rssi, …}}` (admin) |

Before 0.1.10 there is no `readings`: call `status` five or six times, 8 to
10 s apart, and average each node's `signal[room].rssi` yourself.

## Step 1: See what's wrong

1. `status`: for the person, `room`, `distances` (per node, only nodes within
   their reach), `signal` (per node `rssi`, and `rssi_at_1m`, the phone's
   calibration). Each node's `online`, `uptime_s`, `settings`.
2. `device_history` for `room` over the problem time. Many changes between
   two rooms means flipping; `null` gaps mean no node heard them.
3. For an automation: `rule_firings` shows which condition failed and the
   value it saw, at the moment of the trigger. A rule triggered by something
   else (the TV starting) checks presence only at that moment.
4. Read the numbers with the person where they actually are:
   - The right node hears them clearly louder (5 dB or more) than the others:
     fine; if they still show elsewhere, check the timing settings.
   - Two or three nodes read within a few dB: nothing to choose between; go
     to Step 3 (nodes) and Step 4 (placement).
   - The right node doesn't hear them at all: placement or reach (Step 4).
   - A phone's `rssi_at_1m` outside -50 to -80, or far from another phone of
     the same model: calibration (Step 2).

## Step 2: Calibrate the phones

A calibration is the phone's signal 1 m from a node, in the open.

1. The person holds or sets the phone 1 m from one node with a clear line of
   sight (not behind the TV), and leaves it 30 s.
2. Read that node's average signal for the phone (`readings`, or several
   `status`es). Use the node you trust most; it becomes the reference for
   Step 3.
3. `calibrate` with that average, rounded. Typical iPhones read -55 to -65.

Mistakes to catch: calibrating with the phone against the node (about -45,
every distance then reads about 3 times too long, and nodes drop the person
beyond their reach), or from the person's seat (too quiet, every distance
squeezed together under the switching margin). If a saved value differs from
your measurement by more than 3 dB, say so and propose the measured one.

## Step 3: Even out the nodes (receiver offsets)

Boards differ by up to 10 dB. A node 6 dB louder than the rest makes
everything look about 40 % closer to it, so it wins rooms it shouldn't. The
receiver offset (`rx_offset_rssi`, dB added to everything the node hears)
fixes it.

1. With the phones calibrated against the reference node (offset 0), put a
   calibrated phone 1 m from each other node in turn, in the open, 30 s each.
   Two phones can do two nodes at once.
2. Each node's offset = the phone's calibration minus that node's average
   reading. Round to whole dB.
3. Show the table (node, reading, should read, offset) and get a yes.
4. Apply live: `node_command` `{room, command: {rx_offset_rssi: n}}` for
   each. Confirm each node reports the new value in `status` (`settings`).
5. Check with the people back in their usual spots (Step 5), then save
   (Step 6).

See [references/numbers.md](references/numbers.md) for the distance formula
and a worked example.

## Step 4: Placement and reach

- **Placement:** chest height, facing the room's seating, clear line of
  sight. Not behind or under the TV, not inside a cabinet, not beside a
  soundbar or metal. A node that hears the room's own seats more weakly than a
  node in another room is badly placed; moving it fixes what no setting can.
- **Reach** (`max_distance_m` live, `max_dist` saved): the node doesn't report
  phones it reads farther than this. About 3 m suits most rooms; 4 m a large
  open room. Lower a node's reach only to stop it claiming seats in a
  neighbouring room after Steps 2 and 3, and say what it costs: that room's
  far corners drop out. A reach that cuts right at someone's usual reading
  makes them flip in and out.

## Step 5: Check where people really sit

With the phones in the usual spots (on the couch, at the desk, in bed), read
for a minute. Each person should be in the right room every reading, the
right node at least 0.5 m nearer than the next. If someone is right at a
limit (reach, or a margin within 0.3 m), say so: it will flip (see "Someone
flipping between two rooms" below).

## Step 6: Make it stick (live versus saved)

A setting sent with `node_command` works at once but isn't saved on the node;
a restart or power cut brings back the saved value. Once the numbers work:

- `save_node_settings` `{room, settings: {max_dist, rx_offset_rssi}}` for
  each node, one at a time, waiting for it to come back (`uptime_s` small and
  `online`) before the next. Then `node_settings` should show the new values.
- From hc-espresense 0.1.9 the node's settings form in the app shows the value
  in use, notes where the saved one differs, and has Save and restart.

## A node that has hung

Signs: `online` false; or `uptime_s` not changing; or a setting sent with
`node_command` that never shows in its `settings` (0.1.10 lists it under
`unconfirmed`). Ask the person to power cycle it (unplug, wait 5 s, plug in).
After it comes back, send its live settings again or, better, save them
(Step 6). If the same node hangs again, note its `free_heap` against the
others; a node with much less memory may need fewer devices reported (its
`include` / `exclude` filters) or a firmware update (`node_command`
`{action: "update"}`).

## The locator's timing

Plugin settings (Settings › Plugins › ESPresense › Settings, or its
Rooms tab), changed by a person:

| Setting | Default | Meaning |
|---|---|---|
| `timeout_secs` | 30 | Out of a room when its node hasn't heard them this long |
| `stay_secs` | 120 | When no node hears them, kept in their last room this much longer |
| `away_secs` | 300 | Not home when no node has heard them this long |
| `switch_margin_m` | 0.5 | Another room's node must be nearer by this much to move them |
| `switch_hold_secs` | 5 | ...and stay nearer this long |
| `edge_timeout_secs` | 5 | A last reading near a node's reach (80 % of it) counts only this long: they walked out (0.1.11) |
| `smoothing_secs` | 6 | Rooms are compared by each node's median reading over this long, about three readings; 0: the latest alone (0.1.13) |

The `readings` and `status` actions show the values in use under `tuning`.

**Someone flipping between two rooms while sitting still.** Read the
device's `room` history (`/devices/{id}/history?attribute=room`): many
changes a minute apart or less, each undone within seconds, while
`readings` averages put one node clearly nearer, means single readings are
crossing the margin. Before 0.1.13 that was every stray reading; from
0.1.13 smoothing removes one-offs. If it still flips:

- on 0.1.12 or older, update the plugin first;
- averages within 0.5 m of each other: the seat really is between the
  rooms. Even the nodes out (Steps 2 and 3) or lower the farther room's
  reach (Step 4);
- averages 0.5 to 1 m apart: raise `smoothing_secs` (to 10) before the
  margin, since it costs less on walking in (about half the extra seconds
  later); then the margin to 1 m.

Every one of these makes walking into a room both nodes hear a little
slower; walking out of a node's reach is unaffected. A person who cares
most about arriving fast (lights on walking in) wants the smallest change
that stops the flips. Raise `stay_secs` when people drop out of a room while
sitting still.

## Automations on presence

A rule triggered by something else (a TV starting, a door) with "person in
room" conditions checks presence once. If presence settles a minute later,
it never runs. Offer a second rule triggered by the person's `room` changing
to that room, with the other thing as a condition (the TV playing), so it
runs whichever happens last.
