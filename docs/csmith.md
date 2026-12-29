# Csmith differential check

`tools/csmith_check.py` checks that reduction keeps what C does, on programs unlike
deity-informant's: [Csmith](https://github.com/csmith-project/csmith) generates random C
free of undefined behaviour that prints a checksum of its globals. For each seed the
original and its `wayward-eagle reduce` output are built with gcc and run; the checksums
must match. A seed whose original does not build or finish within `--timeout` is skipped.

```sh
docker build -f docker/csmith.Dockerfile -t wayward-eagle-csmith .
mkdir -p out/csmith
docker run --rm --network none --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$PWD/out:/src/out" wayward-eagle-csmith \
  python3 tools/csmith_check.py --seeds 1:501 -j 8
```

`--seeds` picks seeds, comma-separated seeds and `A:B` ranges (`1:501,1271`), `--csmith-args` replaces the default
Csmith options (`--max-funcs 6 --max-block-depth 4`; `""` for Csmith's own defaults).
Outcomes are `same`, `differs`, `reduce-error`, `reduce-timeout`, `reduced-no-build` and
`skipped`; each failing seed's `orig.c`, `reduced.c` and `outcome.txt` stay in
`OUT/<seed>/`, and the exit status is 1 if any seed fails.

## Volatile accesses

Values alone do not show a dropped or added volatile access, which C counts as observable
behaviour. With `--volatile`, a seeded share (`--volatile-rate`, default 0.3) of each
program's scalar locals whose address is never taken is made `volatile` (Csmith makes few
volatile locals of its own; adding `volatile` never changes what a program computes). Both
programs are then built with clang at `-O0` to textual LLVM IR, where each volatile access is
one `load volatile`, `store volatile` or volatile `llvm.mem*` call in the order the abstract
machine makes them. `tools/volatile_trace.py` rewrites each into a call that logs its kind,
type and value through the runtime `tools/volatile_trace.c` (pointer values and addresses are
not logged), which writes the number of accesses, their hash and the first 256 to the file
`$VOLATILE_TRACE` at exit. A seed is `volatile-differs` when checksums match but traces do not;
a seed with no local made volatile is skipped. `tools/volatile_triage.py OUT/<seed>...` (in the same
image) reduces each function of a failing seed alone and names those whose reduction changes
the trace.

CI runs seeds 1 to 500 on every pull request and push, and 2000 fresh seeds weekly, both
without and with `--volatile`;
failing seeds are uploaded as the `csmith-failures` artifact.

## Reduction ratchet

CI measures seeds 1 through 50 and the 30 fuzz fixtures separately on
every run. All inputs participate, including programs whose original
execution times out. Each pair must compile, retain the original function
definitions and have reduced scores that agree with the AST breakdown.
The [census adapter](census.md#ratchet) remains available for user corpora.

Build the image above from the revision under test. Run from the checkout
with Virtuous Cycles installed in the host environment.

```sh
pip install git+https://github.com/anarkiwi/virtuous-cycles@16397c66087a6b7cc0e4fb66f4f1fbdd163d661a
mkdir -p out/ratchet
docker run --rm --network none --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$PWD/out:/src/out" wayward-eagle-csmith \
  python3 tools/reduction_metrics.py --ratchet --out out/ratchet -j 4
virtuous-cycles report
virtuous-cycles check --against origin/main
virtuous-cycles tighten
git diff -- budgets/reduction.json
```

Commit any tighter budgets with the improvement. Pull requests must pass
the measured limits, keep or tighten the base budgets, and leave no diff
after `tighten`. Regenerate measurements after each reducer change.
The JSON adapter reads `out/ratchet/ratchet.json` from the last successful
measurement. A failed measurement removes that file.

- `total`, `maximum`, `over25` and `excess25` cover all functions defined in
  the output, including helpers. Each function contributes
  `max(0, score - 25)` to excess. Header definitions are excluded.
- `helpers` counts new definitions by name. `tiny_helpers` counts those
  scoring below three. `gotos` counts goto statements.
- `lost_comments` counts missing comment spellings with multiplicity.
  `unstable` counts files changed on a second pass. Both must stay zero.

Inspect `out/ratchet/metrics.json` for per-function costs. The zero-based
row number identifies the directory containing `before.c` and `after.c`.
Timing, memory, object size and line churn remain diagnostic.

## Proposal for closing the complexity gap

On reducer 32d9350 the 50 Csmith inputs score 11,061 before reduction and
9,985 after it. In 40 files, 97 functions exceed 25 by 5,698 points in
total. Of those functions, 96 are generated program bodies. Every one
of the 256 new helpers comes from a `main`. Only seed 37 still has a
`main` over 25, at 31.

The 97 functions account for 8,123 points. The measured breakdown is
4,306 nesting penalties, 1,399 loops, 1,359 logical operator sequences,
732 conditionals and 327 else arms. Even removing every nesting penalty
while retaining all base costs would leave 64 functions above 25 and
1,591 excess points.

1. **Consolidate repeated loops in the drivers.** Compare parameterized
   loop bodies after normalizing induction variables. Share a body only
   when types, evaluation order and volatile access sequences agree.
   Recover helper capacity from the 112 tiny helpers before spending it
   on the generated functions. Keep every checksum and diagnostic call.
2. **Flatten proven control flow in place.** Start with seed 37
   `func_35` (360 points, 194 from nesting) and seed 6 `func_55` (333).
   Use CFG dominance and exit edges to identify guards, redundant tests
   and loop exits. Keep declarations, labels and macros in their scopes.
   Prioritize by measured reduction in excess. The ten highest scores
   account for 1,955 excess points.
3. **Outline independent regions in the remaining bodies.** Extend the
   [region selector](regions.md) to reason about each candidate's incoming
   and outgoing edges, live values, address escapes and aliasing.
   Reject crossing gotos and uncertain captures. Permit unrelated arrays
   elsewhere in the function. Charge exit dispatch and every helper in
   the candidate score. Reparse and remeasure the complete output.

Close when the fixed corpus has zero excess, the other budgets hold and
both differential suites pass. Validate on fresh seeds as well. Track
original timeouts and missing volatile candidates separately from matches.
