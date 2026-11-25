# Block 2 gate · my harness, scored

Score each row 0 (missing or wrong), 1 (works, but I cannot explain it
or the evidence is incomplete) or 2 (works, evidence pasted, I can
explain it). Pass = at least 10 of 12 with no row at 0.
A "line" is a line of the `uv run harness gate block2` table; "its run"
is the run that line names (`uv run harness show run-NNNN`).

1. Goal and stop rules. Paste: the `T-01/scope` line with the refused
   stop of its run; the `T-02/runaway` line with its `reason:`. Score:
2. Judge. Paste: the two `judge` lines of the `T-01/no_test` run:
   `objects`, then `passed`. Score:
3. Backlog loop. Paste: the `done 4, blocked 1` line and the commits
   under it from `uv run harness loop --backlog backlog-1`. Score:
4. Subagent and skill. Paste: `largest request` of the `T-02/delegate`
   run and of its `task-1`; the `load_skill` line of `T-02/skill`. Score:
5. Bench. Paste: the six rate lines of `reports/harness-ablation.md`
   and the name of the one scenario only `full` handles. Score:
6. Runner and map. Paste: `status:` and the last line of
   `uv run harness runner T-01 --variant lazy`; one row of
   `notes/harness-map.md` whose source I opened today. Score:

Total:      / 12

## One thing my harness still cannot do

## The honest limit I would tell a teammate first
