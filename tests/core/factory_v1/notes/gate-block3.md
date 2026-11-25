# Block 3 gate · my factory, scored

Score each row 0 (missing or wrong), 1 (works, but I cannot explain it
or the evidence is incomplete) or 2 (works, evidence pasted, I can
explain it). Pass = at least 10 of 12 with no row at 0.
A "line" is a line of the `uv run factory gate block3` table. "Its
output" is the file `runs/gate-block3/NAME/output.txt`, where NAME is
the scenario's name with `-` in place of `/`.

1. Definition and readiness (Days 15 and 16). Paste: the last line of
   `uv run factory validate`; the `ready:` line of
   `uv run factory audit`. Score:
2. Intake and triage (Day 17). Paste: the `W-06` line; from its output,
   the line with `answer refused` and the line under it. Score:
3. Spec and approval (Day 18). Paste: the `W-01/unapproved` line; from
   its output, the line that names the command a person types. Score:
4. Implement (Day 19). Paste: the `W-01/lazy` and `W-02/loop` lines;
   from each output, the lines that start `round`. Score:
5. Verify and review (Day 20). Paste: the `W-01/wrong`, `W-01/weaken`
   and `W-01/no_test` lines; from each output, every `FAIL` or `OBJECTS`
   line with the line under it. Score:
6. Ship (Day 21). Paste: the `W-01/good`, `W-03/good`,
   `W-03/good+release` and `W-04/good+reject` lines; from each output,
   its `release:` lines. Score:

Total:      / 12

## What stood in for a model or a person in this gate

## One thing my factory still cannot do

## The honest limit I would tell a teammate first
