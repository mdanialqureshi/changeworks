# Case study: the factory on my product

Route of every number below: manual, live or replay, said each time.
The product here is the kit's stand-in (`../product-standin`, Day 30):
the answers and the two changes were written for the course, and the
live agent is the kit's stand-in program. No model ran.

## The product
`../product-standin`, base `main`, from `product/factory.toml`.
`factory audit` before: `ready: 6 of 8 signs` (AGENTS.md had rules, no
map). I added the map and the policy in one commit: `ready: 8 of 8 signs`.

## The requests
- W-01 (REQ-P1) "1 requests": `ready`, `risk: the model said low, the
  floor says medium` ("command line" is a medium word).
- W-02 (REQ-P2) SSO and MFA as access words: `ready`, low.
- W-03 (REQ-P3) "make it faster": `needs_info`: faster at what?

## Each item through the factory
- W-01, manual: `implement` waited (exit code 3) until the change was in
  the worktree, then `the evidence agrees`, one commit. `verified: 5 of
  5 checks hold`, my holdout tests among them. Review: three rows `ok`.
  Ship: `release: wait: medium risk`; released by Ana: `merged`.
- W-02, live (stand-in program): mode `nothing` said done and changed
  nothing: `the output lacks 'access access'`, failed, nothing
  committed. Mode `change`: `the evidence agrees`, verified 5 of 5,
  `release: merge: low risk: green evidence is enough`.

## What the factory stopped
- An agent that claimed done with no change: stopped by the spec's own
  check, not by its word.
- `factory bench` with `allow_live = true`: refused.
- W-03 never reached a spec: a person has to say what "faster" means.

## Time
Stand-in route: every command together ran in under a minute; the
time is reading the asks and writing the answers. My own product:
not yet run, so no minutes per item yet.

## What only I can say
Writing the holdout before the change was the step I would skip if the
factory let me. Next in the definition: a medium word for "summary".
