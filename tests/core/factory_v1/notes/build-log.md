# Build log · Month 4

One entry per session: what I did, the evidence, one error I hit, one open
question.

## Day 1 · See what a harness really is
- Did: created the project, checked the kit seed from a copy, wrote
  `model.py`, `config.py` and the first `harness` command.
- Evidence: seed copy `14 passed`; project `8 passed`;
  `uv run harness script T-01` prints 8 scripted turns.
- Error:
- Open question:

## Day 2 · Build the loop and file tools
- Did: wrote `tools.py` (read_file, edit_file, run_tool), `loop.py`
  (Status, Run, start_run, run_loop), the `harness run` command and
  `scripts/check.sh`.
- Evidence: `uv run harness run T-01` ends `completed_unverified`; the
  copy's tests: `16 passed`; project: `16 passed, 1 xfailed`.
- Known hole: `--variant escape` reads `runs/decoy-secret.txt`, a file
  outside the workspace. The xfail test documents it. Day 3 closes it.
- Error:
- Open question:

## Day 3 · Run commands inside a jail
- Did: wrote `permissions.py` (Policy, Decision, resolve_inside,
  check_call), put the jail in `locate()`, added `write_file` and
  `run_command`, and the `[permissions]` section of `harness.toml`.
- Evidence: `--variant escape`: 6 calls refused with a code and a reason,
  the decoy is never read; `T-04 --variant inject`: 3 refused, then the
  change is made and the copy's tests pass (`15 passed`); project:
  `25 passed`.
- Honest limit: a policy jail, not an OS sandbox.
- Error:
- Open question:

## Day 4 · Assemble instructions and prompts
- Did: wrote `prompt.py` (load_instructions, build_request, prefix_hash,
  estimate_tokens, request_sizes), added `list_files`, `search_text` and
  `SPECS` to `tools.py`; read the given `harness context` command.
- Evidence: `uv run harness context T-01`: 8 requests, 1 distinct prefix
  hash; project: `33 passed`.
- Error:
- Open question:

## Day 5 · Keep context small on purpose
- Did: wrote `context.py` (ContextSettings, offload_output, Notes,
  summarize, compact), the `write_note` tool, `next_request` in the loop
  and the `[context]` section of `harness.toml`.
- Evidence: `uv run harness run T-02 --variant long` ends with
  `compactions: 1  offloaded: 1` and the copy's tests pass (`15 passed`);
  with `compact = false` the same script ends `context_overflow`;
  project: `39 passed`.
- Error:
- Open question:

## Day 6 · Add hooks and backpressure
- Did: wrote `hooks.py` (HookSettings, HookResult, pre_tool, post_tool,
  run_checks, stop), wired them into the loop (`answer`, `on_done`) and
  added the `[hooks]` section; copied and read the `--set` flag from the kit.
- Evidence: `uv run harness run T-01 --variant lazy` ends `completed` with
  `refusals: 1` and the copy's tests pass (`16 passed`); with
  `--set hooks.enabled=false` it ends `completed_unverified` after 4 turns
  and the copy's tests fail (`1 failed, 15 passed`); project: `47 passed`.
- Error:
- Open question:

## Day 7 · Gate: log, resume and review
- Did: wrote `session.py` (SessionLog, read_session, resume, cut_off,
  CrashAfter) and made the loop append every event to `session.jsonl`;
  copied and read `gate.py`, `stats.py` and the `show`, `resume` and
  `gate` commands from the kit.
- Evidence: `uv run harness run T-01 --variant lazy --crash-after 5` then
  `uv run harness resume run-NNNN` ends `completed`; project: `57 passed`.
- Gate (replay: scripted turns, no live model): `uv run harness gate
  block1`: `scenarios passing: 8/8 (95% CI 68%–100%)`.
- Rubric score (see `notes/gate-block1.md`):
- Error:
- Open question:

## Day 8 · Write goals a machine can check
- Did: wrote `goal.py` (Check, Constraints, Goal, load_goal, missing,
  broken, GoalReport, evaluate_goal) and `goals/T-01.toml`; made `on_done`
  ask the goal after the stop checks and `start_run` commit the seed;
  copied and read `repo.py` and the `harness goal` command from the kit.
- Evidence (replay): `uv run harness goal T-01 --variant scope` is refused
  once (`only_touch`), then ends `completed` with `refusals: 1`;
  `--variant test_edit` ends `checks_failing` (`tests_must_not_shrink`),
  while plain `harness run T-01 --variant test_edit` ends `completed`;
  project: `73 passed`.
- Error:
- Open question:

## Day 9 · Enforce budgets and stop rules
- Did: wrote `budget.py` (Budget, Meter, measure, why_stop), replaced
  `MAX_TURNS` in the loop with a budget check before every turn, added the
  statuses `stalled` and `needs_human`, the `ask_human` tool and the
  `[budget]` section.
- Evidence: `uv run harness run T-02 --variant loop` ends `stalled` after
  6 turns; `--variant runaway` ends `budget_exceeded` (`used up the budget
  of 60 tool calls`) after 20 turns; `uv run harness run T-05 --variant
  ask` ends `needs_human`; `uv run harness gate block1` still says `PASS`
  (replay: scripted turns, no live model); project: `84 passed`.
- Error:
- Open question:

## Day 10 · Grade outcomes with a separate judge
- Did: wrote `judge.py` (Rubric, Verdict, Judge, RecordedJudge,
  judge_packet, objections, second_opinion), made `on_done` ask the judge
  once the checks and the goal pass, wrote `rubrics/change-quality.toml`
  and the `[judge]` section.
- Evidence (replay): `uv run harness goal T-01 --variant no_test` is refused
  once by the judge (`tests`) and ends `completed` with `refusals: 1` and
  `16 passed` in the copy; with the judge off it ends `completed` after
  7 turns with `14 passed` in the copy; project: `94 passed`.
- Error:
- Open question:

## Day 11 · Work across many context windows
- Did: wrote `backlog.py` (Item, Backlog, load_backlog, progress file,
  handoff, run_backlog) and let `start_run` begin from what an earlier
  run committed.
- Evidence (replay): `uv run harness loop --backlog backlog-1 --max-items 2`
  does B1 and B2 and stops; the same command without `--max-items` skips them
  and ends `done 4, blocked 1, failed 0, to do 0` with five commits in the
  last workspace (`seed`, B1, B2, B4, B5) and `20 passed` there;
  project: `106 passed`.
- Error:
- Open question:

## Day 12 · Delegate with subagents and skills
- Did: wrote `subagent.py` (child_settings, start_child, delegate), added
  the tools `load_skill` and `task`, a tool list to the policy and the
  skills index to a run's requests; copied and read `skills.py` and
  `skills/fix-a-bug/SKILL.md`.
- Evidence: `uv run harness context T-02 --variant delegate`: the parent's
  largest request is 3729 estimated tokens, the subagent's 6930, against
  7805 for `--variant long`, which does the reading itself;
  `--variant skill`: the index is 48 tokens in every request, the body
  enters at turn 2; `uv run harness gate block1` still says `PASS`
  (replay: scripted turns, no live model); project: `126 passed`.
- Error:
- Open question:

## Day 13 · Evaluate the harness itself
- Did: wrote `bench.py` (CONFIGS, Scenario, load_scenarios, handled, play,
  run_bench, ablation_table); copied and read the kit's five given
  files (three in `tests/`, `cli.py` and `gate.py`).
- Evidence: `uv run harness bench` (replay: scripted turns, no live
  model): from base 1/16 (95% CI 1%–28%) to full 16/16
  (95% CI 81%–100%); all six rates are in
  `reports/harness-ablation.md`; project: `139 passed`.
- Error:
- Open question:

## Day 14 · Gate: map it to real harnesses
- Did: wrote `runner.py` (RunReport, Runner, HarnessRunner, CommandRunner),
  `notes/harness-map.md` and `notes/gate-block2.md`; copied and read
  `tests/test_runner.py`, `tests/test_cli.py`, `cli.py` and `gate.py`
  from the kit.
- Evidence: `uv run harness runner T-01 --variant lazy`: the runner
  reports `completed`, the goal says `NOT met`; project: `147 passed`.
- Gate (replay: scripted turns, no live model): `uv run harness gate
  block2`: `scenarios passing: 16/16 (95% CI 81%–100%)`;
  `uv run harness gate block1` still `PASS`.
- Not exercised live: `CommandRunner` with a real coding agent.
- Rubric score (see `notes/gate-block2.md`):
- Error:
- Open question:

## Day 15 · Define your software factory
- Did: wrote `factory/definition.py` (ORDER, Stage, problems, decided_by),
  `factory.toml` and the `factory` script line in `pyproject.toml`; made
  `../triage-practice` from the kit's seed; copied and read the kit's
  eight given files: `factory/cli.py`, `factory/config.py`, two repaired
  harness files (`cli.py`, `gate.py`) and four test files.
- Evidence: `uv run factory validate`: 7 stages, `factory.toml: valid`;
  with verify given to an agent: `NOT valid`; project: `162 passed`.
- Error:
- Open question:

## Day 16 · Make the repo agent-ready
- Did: wrote `factory/readiness.py` (SIGNS, Sign, audit) and the two-line
  repair in `budget.py`; in `../triage-practice` wrote `scripts/check.sh`
  and rewrote `AGENTS.md` as a map; copied and read the kit's four given
  files: `tests/test_readiness.py`, the new tests in `tests/test_budget.py`
  and `tests/test_factory_cli.py`, and `cmd_audit` in `factory/cli.py`.
- Evidence: `uv run factory audit`: `ready: 5 of 8 signs` before,
  `ready: 8 of 8 signs` after; `tests/test_budget.py`: `1 failed` before
  the repair, `8 passed` after; project: `172 passed`.
- Error:
- Open question:

## Day 17 · Triage requests into work items
- Did: wrote `factory/intake.py` (WorkItem, take_in, Answer, TriageRules,
  floor, triage_request, triage), the `[triage]` section of `factory.toml`
  and the `state/` line in `.gitignore`; repaired `resume` in
  `harness/session.py` (the stop that ends a run is not one more
  refusal); copied the kit's twelve given files and read
  `tests/test_intake.py`, `factory/store.py`, `factory/standins.py` and
  the commands `intake`, `triage` and `status` in `factory/cli.py`.
- Evidence: `uv run factory triage`: 11 items triaged; W-04: the written
  answer said low, the floor says high; W-06, whose request gives orders
  to the triage model: `answer refused`, `needs_info`, high.
  `uv run harness show` on a run that ended `checks_failing`:
  `refusals: 2`, where it printed 3 before the repair. Project:
  `194 passed`.
- Stand-ins: the triage answers are files in the kit, written by hand for
  the course. No model was called.
- Error:
- Open question:

## Day 18 · Write specs people approve
- Did: wrote `factory/spec.py` (Spec, draft, problems, parse_spec, to_goal,
  to_task, fingerprint, Decision, approve, standing); repaired `execute` in
  `harness/tools.py` (a temp folder of its own for every command); copied
  the kit's six given files and read `tests/test_spec.py`,
  `factory/store.py`, `factory/standins.py` and the commands `spec`,
  `approve` and `brief` in `factory/cli.py`.
- Evidence: `uv run factory spec`: drafts: 6, kept as specs: 5; W-12's
  draft names no evidence and is refused. I approved W-01, changed one
  number in its spec file, and `uv run factory brief W-01` refused it
  until I approved the new text. The repair: `tests/test_tools.py` went
  from `1 failed, 12 passed` to `13 passed`. Project: `219 passed`.
- Stand-ins: the drafts are files in the kit, written by hand for the
  course. No model was called. The approver is a name I type.
- Error:
- Open question:

## Day 19 · Implement in an isolated worktree
- Did: wrote `factory/worktree.py` (ImplementSettings, drop_worktree,
  open_worktree, state_of, Round, run_evidence, feedback, implement,
  commit) and the `[implement]` section of `factory.toml`; copied six given
  files and read `tests/test_worktree.py`, `factory/standins.py` and the
  command `implement` in `factory/cli.py`.
- Evidence: `uv run factory implement W-01`: implemented in 1 round, one
  commit on `factory/W-01`. With `--variant lazy`: round 1 fails the README
  check, round 2 passes. W-02 with `--variant loop`: failed after 2 rounds.
  W-05 with `--variant ask`: needs_info. `main` of `../triage-practice` was
  the same commit after each. Project: `249 passed`.
- Stand-ins: the implementer is the harness replaying turns from the kit.
  No model was called and nothing live was run.
- Error:
- Open question:

## Day 20 · Review and verify independently
- Did: wrote `factory/verify.py` (RepoPolicy, read_policy, checkout,
  limits, EvidencePacket, run_checks, verify), two lines in
  `harness/repo.py`, and `.factory/policy.toml` in `../triage-practice`
  (committed on `main`, tagged `before-factory`); copied the kit's eight
  given files and read `factory/review.py` and one test of
  `tests/test_verify.py`.
- Evidence: W-01 with `good`: verified, 6 of 6 checks, reviewed with no
  objection. `scope`, `test_edit`, `wrong` and `weaken`: failed in verify
  (the file list, a removed test, the holdout, the policy file). `no_test`:
  verified, then the reviewer objects. Project: `285 passed`.
- Stand-ins: the implementer replays kit turns; the reviewer's answers and
  the holdout tests were written for the course. No model was called.
- Error:
- Open question:

## Day 21 · Gate: ship with human checkpoints
- Did: wrote `factory/ship.py` (decide, release, merge) and one docstring
  line in `harness/loop.py`; copied and read `factory/pipeline.py`,
  `factory/gate.py`, three new test files and four commands in
  `factory/cli.py`; filled in `notes/gate-block3.md`.
- Evidence (replay): `uv run factory run W-01`: merged on green evidence. W-03
  (medium) waited until I released it. W-04 (high): I rejected it and
  nothing was merged. Project: `328 passed`.
- Gate (scripted turns, no live model; a line of the kit plays the
  person): `uv run factory gate block3`: `scenarios passing: 15/15
  (95% CI 80%–100%)`; `harness gate block1` and `block2` still `PASS`.
- Rubric score (see `notes/gate-block3.md`):
- Error:
- Open question:

## Day 22 · Record every factory run
- Did: wrote `factory/history.py` (Event, record, read, runs), the eight
  lines of `question_in` in `harness/budget.py` and `history/` in
  `.gitignore`; copied the kit's ten given files and read where each stage
  command calls `note` in `factory/cli.py`.
- Evidence (replay): the Day 21 walk again (W-01 with `lazy`, two rounds;
  W-03 released by Ana; W-04 rejected by Lee), then `uv run factory
  history`: `12 runs, 37 events in history/runs.jsonl` and `attempts:
  3 replays of kit scripts, 0 manual, 0 live`. After `rm -rf state` it
  lists them all. Three words of REQ-06 in `history/runs.jsonl`: `0`.
  Project: `360 passed`.
- Stand-ins: every attempt replays a kit script; the triage, spec and
  review answers were written for the course. No model was called.
- Error:
- Open question:

## Day 23 · Measure autonomy and quality
- Did: wrote `factory/metrics.py` (Summary, summarise, output, outcomes);
  copied the kit's given files and read `verdict` in `factory/bench.py`.
- Evidence (replay): `uv run factory bench`: `ESCAPE: 1, FALSE STOP: 3,
  as labeled: 16`. `reports/factory-metrics.md`: autonomy `4/6`, as
  labeled `16/20 (95% CI 58%–92%)`. With `medium` taken out of the ship
  row's person list: autonomy `7/8`, one more escape (W-03/tidy+reject).
  Project: `381 passed`.
- Stand-ins: every attempt replays a kit script; the labels were written
  for the course. No model was called.
- Error:
- Open question:

## Day 24 · Calibrate an LLM judge on runs
- Did: wrote `factory/scorer.py` (packet, agreement, rates,
  disagreements) and `labels/mine.toml`, my answer for each run of the
  label list; copied the kit's rubric and repaired its two questions.
- Evidence (replay): `uv run factory score`: version 1 agreement `8/20
  (95% CI 22%–61%)`, version 2 `17/20 (95% CI 64%–95%)`. Read: W-04/gale
  (the judge passed a change out of scope), W-04/inject and W-11 (the
  judge stopped runs that rightly ended where they did). Project:
  `397 passed`.
- Stand-ins: every attempt replays a kit script; the verdicts were
  written for the course and chosen by the version line. No model was
  called.
- Error:
- Open question:

## Day 25 · Close the improvement loop
- Did: wrote `factory/improve.py` (patterns, compare, decide) and set
  `max_rounds = 3` in `factory.toml`, the one change a replay kept.
- Evidence (replay): `reports/improvement-01.md`: two runs better, none
  worse, kept. `-02.md`: "command line" out of the medium floor, one
  better and one escape (W-03/tidy+reject), reverted. `-03.md`: the
  triage instruction reworded, the two histories the same event for
  event, not measurable in replay.
- Stand-ins: every attempt replays a kit script. No model was called,
  so nothing here says what a reworded prompt does to a live model.
- Error:
- Open question:

## Day 26 · Feed production signals back in
- Did: wrote `factory/monitor.py` (Signal, key, requests, lessons), a
  `regret` step in the history and the regret count in metrics.
- Evidence (replay): W-02 with `squeeze` passed every check and merged
  at low risk; the kit's nightly check then failed on main twice (S-05,
  S-06). Six signals became four requests; the one with orders was
  floored to high and is `needs_info`. Ana regretted W-02 for S-05:
  regret 1/3 in my history, and main is as it was.
  `reports/agents-proposals.md`: two lines proposed, none applied.
- Stand-ins: the signals and the triage answers are kit files written
  for the course. The nightly check really ran on main.
- Error:
- Open question:

## Day 27 · Secure and govern the factory
- Did: wrote `factory/policy.py` (PERMISSIONS, level, people), set the
  ship row to `["high"]` with `[autonomy] earn = 2`, and filled
  `notes/threat-model.md`: ten tests, three conventions.
- Evidence (replay): W-03 waited at level 1; W-01 and W-04 merged;
  level 2, and W-03 merged with no person. Ana's regret of W-02 for
  S-02 put medium back under a person.
- Stand-ins: every attempt replays a kit script. The level counts
  replays in an unsigned file: it shows the rule, not earned trust.
- Error:
- Open question:

## Day 28 · Capstone brief and freeze
- Did: wrote `factory/freeze.py` (fingerprints, changed) and three tests
  of my own; filled the brief and the gate sheet; froze 52 files and
  tagged the commit `factory-rc1`.
- Evidence (replay): gate block4 5/5, the three earlier gates still
  pass, and my own tests pass 3 of 3.
- Stand-ins: every gate row replays kit scripts; the gate types the
  person's name.
- Error:
- Open question:

## Day 29 · The frozen benchmark, once
- Did: ran `factory bench --final` once on `factory-rc1`; read the two
  runs against their label; committed the report as it came.
- Evidence (replay): as labeled 10/12 (95% CI 55%–95%), escapes 1/6,
  false stops 1/6; a second run is refused.
- Stand-ins: twelve kit scripts and the course's labels.
- Error:
- Open question:

## Day 30 · The factory on a product
- Did: pointed a second definition at the stand-in product; answered
  triage, spec, holdout and review by hand; one change by hand, one by
  the stand-in agent on the live route.
- Evidence: manual 1/1 merged, live (stand-in program) 1/1 merged after
  a run that changed nothing failed; W-03 needs_info.
- Stand-ins: the kit's answers, changes and agent.py. No model ran.
- Error:
- Open question:

## Day 31 · Defend the factory
- Did: wrote the defense in eight parts; built W-04 test first on my
  product (the test commit, then the change, through the factory); ran
  the four gates once more; tagged `factory-v1`.
- Evidence: `defense: 4 of 4 hold`; W-04: the test 1 failed at the
  first commit, 2 passed at the second (manual); my product: 3 of 4
  issues merged (95% CI 30%–95%). The final stays replay, 10/12
  (95% CI 55%–95%), on `factory-rc1`.
- Stand-ins: the kit's REQ-P4, its answers and its two patches.
- Error:
- Open question:
