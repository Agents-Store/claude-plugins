# Run modes and budgets

These numbers are starting hypotheses taken from the research. The pilots calibrate them
(spec section 6.5). `state.py` holds the same numbers in `MODES` and `SURFACE_LIMITS`, and a
test keeps this file and the code equal.

A run stops asking for model work when its token budget is exhausted. `state.py budget` exits 4
at that point, and with `--surface` it exits 4 when that surface's limit is reached.

| Mode | Run token budget | Covers |
|---|---|---|
| quick | 2,000,000 | detection, static analysis, smoke flows for the main roles |
| standard | 8,000,000 | every surface in scope |
| deep | 25,000,000 | plus fuzz stages, the deep AI security pass, cross-surface chains |

Per-surface limits count guarded actions (`action.start` entries plus the `count` of `actions`
entries in the run's ledger) and tokens. A dash means no limit. iOS takes Android's numbers
(the author's call).

The security budget of 60 actions counts the guarded dynamic runs only: one for each ZAP, Nuclei or dalfox run and
one for each replay of a candidate (a candidate needs two reproductions, so 60 covers about twenty candidates and the
scans around them). Static scanners and ledger notes are not actions. Like every number here it is a starting
hypothesis for the pilots to calibrate.

| Surface | Actions | Tokens |
|---|---|---|
| web | 150 | 2,000,000 |
| android | 100 | 1,500,000 |
| ios | 100 | 1,500,000 |
| api | 300 | — |
| mcp | 300 | — |
| cli | 300 | — |
| telegram | 80 | — |
| security | 60 | — |
