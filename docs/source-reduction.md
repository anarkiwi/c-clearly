# Source-derived reduction

## Architecture and API

Clang's JSON importer records source locations and symbols by node identity.
`passes.Manager` shares a lazy `flow.Analysis` for each original function,
including the control flow graph, references, liveness and cognitive score.
A pass that finds no edits stays settled for that tree. Clang validates
batches of edits and isolates rejected groups by bisection. A successful
reparse replaces all node identities and invalidates the entire cache.
Rejected batches leave facts intact. Normalized statement lists have their
own graph and cleanup schedule.

The `error_guards` pass runs before initializer liveness and partitioning.
It can move `if (err) goto fail;` after a conditional assignment block
when the skipped path proves `err` is zero. This introduces a read on that
path, so the next analysis must see it before dropping initializers.
Only the active preprocessing configuration supplies evidence. The edit
keeps the check inside its preprocessing region.

`Analysis.truth.at(node, symbol)` queries an evaluated graph node on entry.
`branch(condition, taken, symbol)` queries an if or loop edge after evaluation.
Results are true for nonzero, false for zero and `None` for unknown.
The lazy analysis splits tested edges on a private graph and intersects
facts at joins. It tracks unaliased automatic integers by declaration,
excludes volatile and atomic objects, and kills facts on possible writes.
Direct tests, negation, comparisons with zero and integer literals that fit
both integer models can establish facts.

The `boolean_flags` pass shares the validation batch with `error_guards`.
It recognizes a local integer initialized or assigned zero followed by
at least two consecutive tests that each set it to one. The replacement
assigns the logical OR of the predicates in source order. A flag starting
at one and cleared by the tests gets the negated disjunction. Each removed
`if` costs at least one point and the outer disjunction adds at most one.

The proof requires the initial value at the first condition and the same
declaration for every store. Predicates must be independent of the flag
and safe to skip once a test succeeds. Calls, writes, floating-point
operations, volatile or atomic reads, macro expansions and intervening
directives prevent combining the affected tests.

### Shared dispatch exits

In C99 and later, `shared_exits` groups guarded `break`, `continue` and
named `goto` statements at the ends of mutually exclusive branches. It
follows only the last statement of each arm through nested blocks and
conditionals. Loops, switches and intervening work stop that search.
The control-flow graph must show a single entry at the dispatch test.
The jumps must agree on their destination and differ from fallthrough.

Each group gets a fresh integer initialized to zero before the chain.
Each participating arm stores the truth of its original test at the
original read site. This preserves conditional and volatile reads even
when a skipped arm leaves the tested object uninitialized. One guard
after the chain performs the jump. Identical exits that can already
share a single test directly keep that simpler form.

The pass leaves directives in place and requires balanced conditional
regions between the new declaration and test. It skips macro-spelled
jumps, hidden work after a test and possible entries past initialization.

### Common terminal loops

For C99 and later, `loop_tails` looks for braced `for` loops that end
separate arms of one conditional chain. It groups loops by AST structure,
abstracting integer literals and reads of private branch locals with the
same converted type. Equal input vectors share one temporary. A branch
records its inputs where its loop began, after evaluating its setup.
If some arms bypass the loop, a flag guards the shared copy so those arms
also skip the counter initialization.

The control-flow graph must show a single entry. A captured local must be
live at loop entry, have a value on every reaching definition and remain
unchanged throughout the loop. This matters even for zero iterations.
Escaped or volatile locals, incoming labels, directives within the chain
and repeated spellings of a macro argument can prevent sharing. Clang
reparses the batch and the expanded loop must match the planned AST
with the new identifiers substituted.

The planner charges the shared body at its new depth and includes the
guard when needed. Small functions can use the result during normalization.
Functions above the complexity budget wait until region allocation finishes
so local savings cannot reduce the helper budget available to other callers.

### Loading and reducing source

For generated C, emit a complete translation unit including declarations.
`load_source` takes text or bytes, uses Clang's standard input (`__FILE__`
is `"<stdin>"`) and accepts the same include paths, flags and target as
`load`. Supply the include directory for quoted headers. Use `load(path)`
when the filename itself matters.

```python
from wayward_eagle import c

unit = c.load_source("int f(int x) { if (x) return 7; else return 3; }",
                     args=["-std=c11"], target=c.HOST)
print(c.reduce_unit(unit))
```

`reduce_unit` derives file-scope declarators, reserved names, nonreturning
functions, volatile types and language mode from the unit. A name also
declared as an object cannot be assumed to denote a nonreturning function.
The low-level `reduce_function` signature remains for callers that already
build ASTs. Its `outer` affects conversions and memory reasoning,
`noreturn` affects reachability, and `volatile` prevents elimination and
movement of accesses. Omitting `outer` treats unresolved variable names
as possibly volatile. A bare function lacks the unit's use-site proofs.
Migrate by passing the complete generated translation unit through the
example above. No metadata or separate proof input is needed.

Treat loaded nodes as immutable. The unit owns source bytes, ranges, symbols
and implicit conversions. The volatile index is weakly keyed by unit.
`Flow.definitions(use)`, `source(use)`, `copy_at(use)`, `same_value(a,b)`
and `clobbered(definition,use)` refer to original ID occurrences. Their CFG
and lazy worklist results expire with the analysis. A synthetic node has no
Clang facts. Rewrites copy changed paths and reuse untouched nodes. Reparse
the rendered text for a new round of source analysis. Extraction updates
the contracted graph and ancestor scores on each cut and rebuilds for shared
subtrees.

## Limits

* A top-level automatic integer initializer can disappear if it is a
  matching literal or parameter and reaches no read on any path. Calls,
  address escapes, uncertain effects, conditional overwrites and volatile
  accesses restrict these proofs.
* With carries enabled, an unsigned short split into two bytes and joined
  again can become its promoted value. Stable copies may agree at a branch.
  Adjacent in-bounds array reads and distinct fields of one record can lose
  redundant byte conversions. Both loads remain, with their original order
  and shifts. No layout or alignment assumption is needed. A final record
  call can be returned directly or projected once. Unsupported initializer
  lists keep their original spelling.
* A direct choice between two plain int returns can become a conditional
  expression. An immediately advanced private pointer can use postfix
  increment at its load. A peek alone stays a peek.
* Local edits preserve declaration scopes. They can remove a redundant
  `else` after jumps, expose an `else if` through an empty wrapper,
  combine nested guards in evaluation order, share a guarded `goto` after
  both arms and remove a proven dead initializer. They retain comments
  and skip edits across preprocessor branches. A directive anywhere in a
  function disables local initializer removal.
* For complex functions within the existing page-size limit, preorder
  subtree intervals permit exact disjoint selection. At each index compare
  skipping it with taking its saving plus the optimum past its subtree.
  Exit dispatch costs count at call-site depth. The table uses linear
  space and linear time after scoring candidates. Recompute after a cut.
  Compare the completed plan with greedy on total and peak complexity,
  count above 25, function count, parameters, call depth and statement count.
  Accept a dominant plan or a drop in both total and peak with no increase
  in the count above 25. Compatible single-use helpers can share a conditional
  tail. Revisit complex or labelled functions on a worklist, accepting only
  cuts that strictly decrease total complexity. This optimizes a fixed
  candidate set, with no global optimality guarantee across rewrites.
  Long bodies and shared statement lists keep incremental greedy search.

## Large source bodies

A rectangular nest with private integer counters can use one row-major
offset. Dividing by the product of inner extents and taking the remainder
by the current extent recovers each index. In drivers, repeated guards
on direct calls can share a helper. Groups of walks can move together
when their only inputs are globals and the guard parameter.

For local array fills, the reducer checks the target dimensions, the
initializer's scope and stability, intervening uses and the liveness of
the counters after the loop. GNU range designators require a compatible
dialect. A known first comparison can remove a loop with zero iterations
or a body that always exits. Both integer models must agree.

For remaining large bodies, the reducer scores contiguous statements
at caller and file scope. It also considers whole blocks with local
declarations. Each candidate needs a single entry, at least three points
of complexity and a helper score at most 25. Incoming jumps prevent a
cut. Outgoing jumps, breaks, continues and returns use a status checked
in the caller, with a typed result for non-void returns. Pointers to
captured objects preserve aliases, array dimensions and access order.

For a terminal chain of braced branches in a void function, early returns
can expose the final arm at function depth. For extraction, a greedy scan
sets the independent helper budget for each literal body. A partial plan can be dropped when even the
largest cut repeated for every remaining slot cannot match the greedy
plan's reduction in excess. The planner sorts intervals by end position and
finds the last compatible predecessor by binary search. Each layer adds
one helper. At each endpoint it keeps alternatives trading caller relief
against total savings, peak helper score and captures. Only two layers
are needed. The number of surviving alternatives depends on the input.

The planner ranks predicted excess above 25, count above 25, total
complexity and peak in that order, then changes in gotos, helper count
and capture count.
It charges each distinct exit test at caller depth and removes the
cost of outgoing gotos converted into returns. An uninitialized
integer local can move into a helper when every reference is inside,
its address cannot escape and its value is dead at entry.

### Switch arms

The source analysis records each direct `case` and `default` at the
nesting depth of its statements. A region can cover consecutive statements
under one label or a block inside them. Shared labels and fallthrough
remain in the caller. A case label inside a loop can introduce an extra
entry, so a cut containing that label must also contain its switch.
A `break` targeting the caller's switch or a `continue` targeting an
outer loop uses caller dispatch. A jump targeting a construct wholly
inside the cut stays in the helper.

Within a literal arm ending in `break`, a braced conditional can break
early and leave its final branch at arm depth. For a two-way conditional
the reducer can invert the test to lift the branch with the larger
nesting cost. It evaluates the condition once and keeps both lexical
scopes. Fallthrough alone cannot justify an early break.

Arm regions compete within the existing helper budget. Even a single
caller can spend its allocation on a region inside a switch instead of
extracting the entire switch. A function with no available helper can
still benefit from early breaks.

### Translation-unit allocation

A single literal interval that brings a caller with macros or directives
to 25 or below earns one helper in its independent plan. An expansion
inside an interval or a preceding preprocessing boundary disqualifies
that interval. Local type definitions and opaque syntax remain barriers.

After local edits settle, the allocator considers the remaining selected
callers together. The independent plans establish the combined helper
budget. A caller brought to 25 or below must stay there. One alternative
is to extract an entire suffix of an `else if` chain, paying for the
remaining `else` and any dispatch tests. This can replace several cuts
in separate branches. Another caller can use the released capacity for
a partial reduction, including a literal interval in a macro-using body.

The allocator solves a multiple-choice knapsack problem. For each suffix
of the caller list and each remaining helper count it computes optimistic
bounds on every cost measure. A forward pass drops combinations that
cannot meet the bounds and retains nondominated prefixes for each pair
of helper count and count above 25. The number of surviving prefixes
depends on the tradeoffs in the input. Ties on the four primary measures
keep the independent plans.

Clang validates a changed allocation as one batch. The reducer cleans
the generated helpers and scores the resulting callers and helpers
together. Acceptance requires a strict primary improvement, no regression
on any primary measure, no extra gotos or helpers, and helper scores
between 3 and 25. A partial cut that would unlock an extra independently
funded cut on the next round also fails review. If validation or review
fails, the reducer retries the independent plans with the original names
and source identities.

## Paired evaluation

Use `tools/reduction_metrics.py` with the same file order and include paths
on both revisions. The file index names the output directory. Each contains
both C inputs and GCC objects. `metrics.json` records every outcome, the
worker's peak RSS through reduction (KiB), elapsed load and reduction
seconds separately, and per-function clang-tidy scores, spans and goto
counts. GCC uses GNU C11 at -O1 for both objects. The score includes every
helper. A compiler or scoring failure fails the command after recording
the failing stage. The report also
counts comments lost by spelling and multiplicity, new helpers and helpers
below three complexity points. `stable` checks byte equality on a second pass.

Run `tools/hand_check.sh` with curl, tar, sha256sum, GCC, zlib development headers and an installed
CLI. It caches pinned sources in `out/hand`, checks the cJSON test output
and inih baseline, compares encoded PNG and compressed bytes, and verifies
the zlib round trip. The scanline driver compares filtered bytes for
all five PNG filter types with and without a previous row. It checks
reconstruction into separate buffers and in place for each supported
byte width. The script downloads and runs upstream examples.
Run it in an isolated development environment.

The historical table below includes header diagnostics in the totals.
The [current ratchet](csmith.md#reduction-ratchet) counts only functions
defined in each input and its reduced output. For Csmith, subtract 140
points per file from the historical sums to compare them.

The paired run uses ae29c31 as the old reducer. There were 82 successful
pairs, including all 50 Csmith programs for static scoring. Each cell
lists original, old reduction and new reduction in that order.

| Corpus | Sum | Maximum | Above 25 | Functions | Gotos | Lines | Object bytes |
|---|---|---|---|---|---|---|---|
| Csmith 1–50 | 18061 / 17382 / 17084 | 376 / 376 / 360 | 129 / 100 / 97 | 306 / 659 / 661 | 82 / 82 / 82 | 40347 / 41736 / 41662 | 925904 / 925864 / 925864 |
| 30 fuzz fixtures | 405 / 329 / 329 | 20 / 16 / 16 | 0 / 0 / 0 | 188 / 188 / 188 | 0 / 0 / 0 | 2200 / 2266 / 2078 | 78944 / 78904 / 78904 |
| cJSON.c | 640 / 638 / 638 | 42 / 42 / 42 | 7 / 7 / 7 | 113 / 114 / 114 | 43 / 43 / 43 | 3206 / 2876 / 2846 | 34704 / 34720 / 34720 |
| zpipe.c | 67 / 66 / 66 | 30 / 30 / 30 | 1 / 1 / 1 | 4 / 4 / 4 | 0 / 0 / 0 | 206 / 205 / 203 | 6840 / 6840 / 6832 |

On the issue's 48 terminating seeds the sum was 17071 / 16449 / 16158,
with 121 / 94 / 91 above 25. Against the old reducer 36 file totals
improved, none increased, and seed 2 improved most (66 points).
Seeds 12 and 23 each gained one helper. Seed 37's `func_35` retains
local arrays and shadowing so full extraction stays disabled. Braced exit
edits lowered it from 376 to 360. A separate loop regression with three
nested branches yielded 43 summed points with disjoint selection alone
and 38 with greedy. The completed-plan comparison retained greedy.

Csmith 2.3.0 checksum and volatile runs used seeds 1–50 and held-out
70001–70010. The original timed out at ten seconds on 41, 49, 70003
and 70008. All other 56 checksums matched. Volatile instrumentation
selected no local on 5, 13, 17, 18, 21, 33, 34, 70002 and 70005.
All 47 remaining traces matched. The IOCCC differential probe covered
1984–1986 at the tool's pinned revision. Both reducers gave 11 matches
(21 probes), seven untestable entries and no differences or build failures.
Complexity rose from 166 to 168 with both reducers, one point each for
1985/applin and 1986/hague. The cJSON sample driver's stdout matched.
zpipe compressed the cJSON source identically and both builds decompressed
it byte for byte. The fuzz fixtures were compiled and scored only.

### Performance

With four workers per revision running concurrently on a shared host,
summed reduction time across the 82 files rose from 24.32 to 28.49 seconds.
Loading took 113.02 and 119.07 summed seconds respectively. Peak worker RSS
was 319488 and 318076 KiB. End-to-end wall times including compilation and
scoring were 137 and 139 seconds. These are single runs under contention.
The baseline profile showed repeated AST walks and store discovery. The
walker now iterates children directly, flow facts share one store traversal,
and source passes avoid constructing flow for immovable top-level arrays.
The new analyses and second extraction plan still add work.

### Reproduction

Run from the repository root in the development environment with GCC,
Csmith headers, zlib development files and the pinned Python dependencies.
Keep third-party inputs under the ignored `out/` directory.

```sh
mkdir -p out/corpus out/hand
git clone https://github.com/DaveGamble/cJSON out/hand/json
git -C out/hand/json checkout 6d9f2443ab071f86e5d9b43025a40929ec41c46c
git clone https://github.com/madler/zlib out/hand/zlib
git -C out/hand/zlib checkout 3a4e51569cbdf19726935cd308e69d395d051935
for i in $(seq 1 50); do
  csmith --seed "$i" --max-funcs 6 --max-block-depth 4 -o "out/corpus/seed$i.c"
done
python tools/reduction_metrics.py -j 4 --out out/new -I /usr/include/csmith \
  -I tests/fixtures/fuzz out/corpus/*.c tests/fixtures/fuzz/*.c \
  out/hand/json/cJSON.c out/hand/zlib/examples/zpipe.c
python tools/perf.py reduce --profile -I /usr/include/csmith -I tests/fixtures/fuzz \
  out/corpus/*.c tests/fixtures/fuzz/*.c
python tools/csmith_check.py --seeds 1:51,70001:70011
python tools/csmith_check.py --seeds 1:51,70001:70011 --volatile --out out/volatile
python tools/ioccc_score.py --only '198[4-6]/*'
```

For the old reducer, run the same metrics command with
`PYTHONPATH` set to an ae29c31 checkout and a distinct output directory.
Run differential probes in the [Csmith container](csmith.md) with
[IOCCC sources cached](ioccc.md) and networking disabled.
