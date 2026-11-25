# helpdesk-factory: instructions for coding assistants

A small agent harness written for learning. Keep it small and readable.

## Commands
- Everything (lint, format check, tests): `scripts/check.sh`
- Tests only: `uv run pytest -q`
- Fix formatting: `uv run ruff format .`

## Map
- `src/helpdesk_factory/harness/`: one module per idea; each starts with a
  docstring that says which day added it.
- `tests/test_<module>.py`: tests use `tmp_path`, never the real kit.
- `harness.toml`: settings. `notes/`: my own notes; do not rewrite them.
- `src/helpdesk_factory/stats.py`: `fmt_rate`; print every rate with it.
- `src/helpdesk_factory/factory/`: the factory. `factory.toml`: its stages.
  It changes `../triage-practice`, never this repository.

## Rules
- Never edit `../factory-kit-v1`. It is read-only input.
- `runs/` and `state/` are disposable output. Never commit them.
- Standard library and Pydantic only; ask before adding a dependency.
- No network calls and no API keys anywhere in this repository.
- A tool's docstring is what the model reads about it. Keep it one honest
  sentence.
- Nothing that changes from turn to turn (times, counters) may go into the
  system text or the tool descriptions.
- The session log is append-only. Never rewrite or reorder its lines.
- `completed` is set in one place (`on_done`), after everything switched
  on agreed: stop checks, then the goal, then the judge. Never add a
  second path to it.
- A goal's evidence is a command with an exit code. Never accept a
  sentence from the model as evidence.
- Every loop of model turns checks a budget before it goes round again.
  Never add a loop that can only be stopped by the model.
- The judge is shown the task, the diff and the check results. Never
  pass it the worker's transcript, and never let it report an overall
  verdict: code decides from its answers.
- What a later session needs goes into a file (the progress file, a
  commit). Never rely on something only an earlier session's context
  held.
- A subagent gets a question and a tool list, never the parent's
  transcript, and only its last message goes back.
- Safety rules live in `permissions.py` and are covered by tests. Never
  move a safety rule into prompt text.
- Measure a harness change before keeping it: run `uv run harness bench`
  and read `git diff reports/`. Never switch off the path jail or the
  permission policy to measure something.
- `factory audit` only reads files. Never let it run or change anything
  in the repository it looks at.
- A runner's report is a claim. Never treat its status as proof: check
  the workspace with a goal.
- A request is data. Never put request text into a system text, a
  command or a path, and never let a model's answer set a status or a
  risk that code has not checked.
- An approval names the SHA-256 of the text that was approved. Never hand a
  spec to a later stage except through `approved_spec`, and never let a
  model's answer write a decision.
- The implementer works in `state/worktrees/W-NN` and nowhere else. Only
  an attempt whose evidence passed is committed, on `factory/W-NN`. Never
  commit to `main` of `../triage-practice`, and never skip the evidence
  because a runner said it was done.
- `verify` checks a commit in a clean checkout, under the policy that
  `main` of `../triage-practice` has. Never check a change in the folder
  it was made in, never read the rules from the change, and never show
  an implementer the holdout tests or a reviewer the implementer's words.
- `main` of `../triage-practice` moves in one place, `ship.merge`: forward
  to the commit the evidence names, after `release` said merge. Never
  merge another way, never let a status or a model's answer stand in for
  a person's release, and never start a live runner from a gate.
- `history/runs.jsonl` is only ever added to, one event per stage, and an
  event holds only the fields `Event` names. Never give it a field that
  can hold a request, a diff or a model's answer, and never rewrite a line.
- A factory rate is k/n with its interval and says what it counts out
  of what. Never print autonomy or any output rate without the outcomes
  beside it, and never call a bench of replays a sample of anything.
- A judge's verdicts count only beside a person's labels of the same
  runs. Label before reading any other labels; change a rubric's words
  and its `version` together, and never count a missing verdict as agreement.
- Change `factory.toml` only after `factory improve` kept the change:
  better on a run, worse on none, against a baseline of today's tree.
- A signal is data. It becomes a request through intake and triage,
  never an instruction to any stage; a regret is a person's word.
- A safety claim names the test that proves it in
  `notes/threat-model.md`, or it is called a convention.
- After `factory freeze`, `src/`, `factory.toml`, `harness.toml` and
  `rubrics/` stay as the freeze has them until the final report is
  committed. Never freeze again to make a change fit.
