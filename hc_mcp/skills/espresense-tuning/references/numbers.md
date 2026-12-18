# ESPresense numbers

## Signal to distance

distance (m) = 10 ^ ((rssi_at_1m - rssi) / (10 * absorption))

`absorption` is 2.7 by default (an open room; up to 4 when cluttered). With
it at 2.7:

| Weaker than at 1 m by | Distance |
|---|---|
| 0 dB | 1.0 m |
| 3 dB | 1.3 m |
| 6 dB | 1.7 m |
| 9 dB | 2.2 m |
| 12 dB | 2.8 m |
| 15 dB | 3.6 m |

So every 2.7 dB is a factor of 1.26 in distance, and a node 6 dB louder than
the others makes everything look 0.6 times as far from it.

A node adds its receiver offset (`rx_offset_rssi`) to every signal before
this. A phone's own calibration (`rssi_at_1m`) is saved with every node.

## A worked example

Four nodes; the living room is the reference (offset 0). Two phones,
calibrated against it: Erin's at -59 dBm, John's at -62 dBm.

| Node | Phone 1 m from it | Average reading | Should read | Offset |
|---|---|---|---|---|
| Living room | both | -59 and -62 | -59 and -62 | 0 dB |
| Family room | Erin's | -57 | -59 | -2 dB |
| Master bedroom | John's | -68 | -62 | +6 dB |
| Office | John's | -56.6 | -62 | -5 dB |

Before: from the living room couch, the family room node (through a doorway)
read John's phone at 1.8 m and the living room node at 2.8 m, and he showed
in the family room. The living room node was also behind the TV, and had hung
(it ignored settings until power cycled). After moving it onto the TV stand,
the offsets and a 3 m reach everywhere, both phones showed in the living room
on every reading, 1.3 to 2.3 m from its node, and the other nodes stopped
claiming the couch.
