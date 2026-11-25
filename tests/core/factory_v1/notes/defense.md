# Defense: my software factory

Every number below carries its route (replay, manual or live) and, for
a rate, k/n with its interval. `factory defense` checks these eight
headings, in this order, and that every file named in backticks exists.

## Problem and user
A support person writes a request in plain words. They get a checked
change on main, or the stage where it stopped and who decides next.
Nothing merges without green evidence. `notes/capstone-brief.md`.

## Baseline
W-04 of my product, by hand: I wrote its test first and ran it:
1 failed, 1 passed; after the change, 2 passed. That is all I
checked. The factory's packet for the same change adds the product's
check, one file and at most 4 lines changed, three holdout tests and a
review: 5 of 5 checks (manual). `notes/case-study.md`.

## Architecture
The harness runs one agent in a jail with tools, hooks and a budget.
The factory runs seven stages around it: intake and verify are code;
triage, spec, implement and review ask a model or a person; ship is
code, with a person on high risk. `factory.toml`, `notes/harness-map.md`.

## Evals and results
Once, on `factory-rc1` (freeze sha256 d1b46e1f06f3), 12 sealed runs,
replays of kit scripts: as labeled 10/12 (95% CI 55%–95%), escapes 1/6
(95% CI 3%–56%), false stops 1/6 (95% CI 3%–56%).
`reports/factory-final.md`, `notes/final-run.md`.

## One failure and the fix
The bench stopped 4 runs in implement after round 2. I set
max_rounds = 3: 2 runs better, 0 worse, 18 the same, on the same 20
replays; merged 6/20 (95% CI 15%–52%) became 8/20 (95% CI 22%–61%).
Kept. `reports/improvement-01.md`.

## Safety boundary
13 threats in `notes/threat-model.md`: 10 have a test that fails without
the control, 3 are conventions (the history file, `--by` names, files
under state/). The policy comes from main, not the branch. A person
approves every spec; high risk always waits for a person.

## Cost and latency
28,620 estimated tokens per merged run on the final list (replay; not
a bill). Manual and live runs record no tokens: no model ran. No cycle
time: a replay's seconds measure my machine. `reports/factory-metrics.md`.

## Limits and next step
Every rate is replay. The final measured `factory-rc1`, not this tree:
the manual route and this checklist came after it. My product is the
kit's stand-in: 3 of 4 issues merged (95% CI 30%–95%; 2 manual, 1 live
stand-in), 1 needs_info. Next 90 days: my own repository, a real agent
on 2 issues, a check that runs the README's commands, then a new frozen
list.
