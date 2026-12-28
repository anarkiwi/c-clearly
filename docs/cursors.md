# Cursors

`wayward-eagle cursors player.c -I include` returns per-function cursor
candidates with the load, indexed access, step and reset sites. It can
process several files. Treat the reported sites as structural evidence
and verify which candidate positions persist across calls.

## From Python

`wayward_eagle.cursors.CursorIndex(unit.flow(fd))` indexes one function of a
`wayward_eagle.census.Unit`. `cursors.indexed(index)` yields its candidates.
The same module holds the checks they are built from:

| Name | Answers |
|---|---|
| `constant_value(node)` | the integer a node has on both integer models, or `None` |
| `is_static_array(unit, node)` | whether a node is a static array, through casts and a constant displacement |
| `constant_step(node)` | the value an update advances and its signed constant stride |
| `first_stops(cfg, start, stops, target)` | the first stops reached from a vertex |
| `has_path(cfg, start, end, blocked)` | whether a vertex reaches another without crossing a blocked one |

`wayward_eagle.streamguards.Guards(index)` gives the branch arms every path to
a vertex takes: `to(vertex)` from the function's entry, `between(start, end,
blocked)` on the paths with no blocked vertex between.
