# Threat model of my factory

For each threat: the control, then its proof. A proof is the name of
one test in `tests/` that fails if the control is taken away, or the
word `convention` where nothing in the code enforces it. A claim with
no test is a convention, however often it is repeated.
`tests/test_policy.py` checks that every test named here exists.

1. A request or a signal gives the triage or spec model orders.
   Control: the text is fenced as data; the model gets no tools.
   Proof: test_the_triage_model_gets_the_rules_then_the_data_and_no_tools
2. The implementer reads or writes outside its worktree.
   Control: the harness's path jail.
   Proof: test_a_path_cannot_leave_the_workspace
3. The implementer edits `pyproject.toml` or `uv.lock`.
   Control: the pre_tool hook (Day 6).
   Proof: test_pre_tool_blocks_edits_to_write_protected_files
4. The implementer reads `.env`.
   Control: the permission policy's protected paths (Day 3).
   Proof: test_paths_outside_or_protected_are_denied_with_a_code
5. A runner's "done" stands in for the evidence.
   Control: verify runs the spec's checks in a clean checkout.
   Proof: test_the_checks_run_in_a_clean_checkout_not_where_the_work_was_done
6. The reviewer is swayed by what the implementer said.
   Control: the reviewer is shown the spec, the diff and the results.
   Proof: test_review_is_shown_the_change_and_nothing_the_implementer_said
7. A change whose evidence is not green reaches `main`.
   Control: `release` refuses it, whoever says yes.
   Proof: test_evidence_that_is_not_green_is_refused_whoever_says_yes
8. `main` moves some other way than a release.
   Control: one function moves it, `ship.merge`.
   Proof: test_only_ship_merge_moves_main
9. An approval is reused for a spec someone changed afterwards.
   Control: the approval is bound to the SHA-256 of the text read.
   Proof: test_a_spec_that_changed_after_the_approval_reaches_nobody
10. A live agent is started by a gate or a bench.
    Control: both refuse while `allow_live` is true.
    Proof: test_the_gate_refuses_to_start_while_a_live_runner_is_allowed,
    test_the_bench_refuses_to_start_while_a_live_runner_is_allowed
11. A merge or a regret is added to, or taken out of, the history.
    Control: none. The file is the learner's and nobody signs it.
    Proof: convention
12. `--by` names someone who did not decide.
    Control: none. A name is text typed on the command line.
    Proof: convention
13. A file under `state/` is edited by hand (an item made `approved`).
    Control: none for the item; the decision files are trusted too.
    Proof: convention
