# Block 4 gate · my factory, measured and frozen

Score each row 0 (missing or wrong), 1 (works, but I cannot explain it
or the evidence is incomplete) or 2 (works, evidence pasted, I can
explain it). Pass = at least 15 of 18, no row at 0, and rows 7, 8 and
9 at 2: those are checked by commands on the day.

1. History (Day 22). Paste: the last two lines of
   `uv run factory history`. Score: 2
   28 runs, 103 events in history/runs.jsonl
   attempts: 8 replays of kit scripts, 0 manual, 0 live
2. Metrics (Day 23). Paste: the `as labeled`, `escapes` and `false
   stops` rows of `reports/factory-metrics.md`. Score: 2
   | as labeled  | 16/20 (95% CI 58%–92%) | of labelled runs |
   | escapes     | 1/12 (95% CI 1%–35%)   | of runs labelled stop: merged |
   | false stops | 3/8 (95% CI 14%–69%)   | of runs labelled merge: not merged |
3. A judge beside my labels (Day 24). Paste: the `agreement` row of
   `reports/factory-score.md`. Score: 2
   | agreement   | 17/20 (95% CI 64%–95%) | of labelled runs: judge and labels say the same |
4. One improvement decided (Day 25). Paste: the line of
   `reports/improvement-01.md` that says kept or reverted. Score: 2
   Kept: set implement.max_rounds = 3 in factory.toml, commit it.
5. A signal and a regret (Day 26). Paste: the `regret` row of
   `uv run factory metrics`. Score: 2
   | regret      | 1/6 (95% CI 3%–56%)    | of merged: a person regretted it afterwards |
6. Governed (Day 27). Paste: the first two lines of
   `uv run factory autonomy`; how many proofs in
   `notes/threat-model.md` are `convention`. Score: 2
   autonomy: level 1 of 2
   merges since the last regret: 0 (level 2 needs 2:
   Convention: 3 of 13 proofs.
7. The gates (Day 28). Paste: the `rows passing` line of
   `uv run factory gate block4` and the `scenarios passing` line of
   each of the three earlier gates. Score: 2
   rows passing: 5/5 (95% CI 57%–100%)
   scenarios passing: 8/8 (95% CI 68%–100%)
   scenarios passing: 16/16 (95% CI 81%–100%)
   scenarios passing: 15/15 (95% CI 80%–100%)
8. My own tests. Paste: the last line of `uv run factory own-tests`
   (at least 3, all passing). Under it, one line per test: the module
   it tests and the case the given tests miss. Score: 2
   own tests: 3 of 3 pass (the gate row needs at least 3, all passing)
   policy.py: a ship that waits or fails is not a merge.
   metrics.py: two regrets of one merge are one regretted run.
   history.py: runs of two items that alternate are counted apart.
9. The freeze (Day 28). Paste: the `freeze:` and `written:` lines of
   `uv run factory freeze`. Score: 2
   freeze: 52 files of this folder
   written: reports/factory-freeze.json (sha256 d1b46e1f06f3)

Total: 18 / 18

## What stood in for a model or a person in this gate

Kit scripts played every spec draft, implementer, review and judge. The
person in each row is the text after `--by`; nothing checks who typed it.

## The number I expect the final benchmark to get wrong, and why

Escapes. My checks run tests; a change whose tests pass and whose review
says good merges, whatever else it gets wrong. Twelve runs give an
interval too wide to tell my factory from a slightly worse one.

## What the freeze does not prove

That the frozen files are right, or that the kit's scripts are fair. It
does not cover `tests/`, `pyproject.toml` or `uv.lock`, and `freeze
--again` rewrites it: only git's history shows that.
