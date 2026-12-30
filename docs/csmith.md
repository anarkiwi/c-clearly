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

CI measures three fixed corpora on each run. They contain the four
handwritten inputs (cJSON, inih, LodePNG compiled as C, and zlib's zpipe),
Csmith seeds 1 through 50 and the 30 fuzz fixtures. All inputs participate, including programs whose original
execution times out. Each pair must compile, retain the original function
definitions and preserve comment spellings. The generated corpora require
exact agreement between the AST breakdown and clang-tidy. On handwritten
inputs, `hand:model_gap` ratchets the sum of absolute per-function
differences. The independent clang-tidy score determines all complexity
budgets.
The [census adapter](census.md#ratchet) remains available for user corpora.

Build the image above from the revision under test. Run from the checkout
with Virtuous Cycles installed in the host environment.

```sh
pip install git+https://github.com/anarkiwi/virtuous-cycles@16397c66087a6b7cc0e4fb66f4f1fbdd163d661a
mkdir -p out/ratchet
docker run --rm --network none --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$PWD/out:/src/out" wayward-eagle-csmith \
  python3 tools/reduction_metrics.py --ratchet --out out/ratchet -j 4
cat out/ratchet/comparison.md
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
Timing, memory and object size remain diagnostic.

## Competitive comparison

The CI job summary shows the original, clang-tidy fixes and Wayward Eagle
for each corpus. All three use GNU C11, the same include paths and the
pinned clang-tidy complexity check. Older comparisons using strict C99
or including headers have different totals. The Docker build caches
[checksum-verified source archives](../tools/hand_sources.sh) separately
from reducer code and copies only the needed C files and headers. The
measurement runs offline.

[Five readability checks](../tools/competition.py) apply fixes to a fresh
copy of each original. When GCC rejects the edits, retry once from the
original without `readability-else-after-return`, which can expose
conflicting declarations. A second failure fails the measurement.
Unchanged inputs reuse the original scores. Changed files get a GCC
syntax check and a fresh score for the input definitions. These checks
measure static complexity. The separate differential jobs still test
Wayward Eagle behaviour. The comparison adds no executable runs.

For each of `total`, `maximum`, `over25` and `excess25`, the corresponding
`behind_*` budget sums this quantity over files in one corpus.

```text
max(0, reduced - min(original, clang_tidy_fixed))
```

The zero limit requires each file to match or improve on both baselines
for each metric. Absolute budgets also preserve improvements when both
baselines are worse. Inspect the `before`, `tidy`, `fallback` and `after`
fields in `metrics.json` for individual results. Only the fixed inputs
receive this comparison. The larger differential sweeps skip it.

## Complexity on the fixed corpus

The 50 inputs score 11,061 before reduction. The following measurements
include every generated helper and exclude header definitions.

| Metric | Reducer 32d9350 | With loop and region reduction |
| --- | ---: | ---: |
| Total complexity | 9,985 | 5,077 |
| Maximum | 360 | 25 |
| Functions above 25 | 97 | 0 |
| Excess above 25 | 5,698 | 0 |
| Helpers | 256 | 196 |
| Helpers below three | 112 | 48 |
| Gotos | 82 | 65 |
| Lost comments | 0 | 0 |
| Files changed on a second pass | 0 | 0 |

Of the original 97 functions above the limit, 96 were generated program
bodies and one was a driver. Removing every nesting penalty alone would
still leave 64 over the limit. The [source reducer](source-reduction.md)
shares repeated driver guards, simplifies proven loop entries and array
fills, then splits remaining large bodies at statement boundaries.

The ceiling applies to this fixed corpus. Check behaviour on additional
seeds with both differential modes. Report skips separately from matches,
including timeouts of the original and missing volatile candidates.
