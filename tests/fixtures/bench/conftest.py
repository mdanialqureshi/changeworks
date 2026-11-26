"""Synthetic bench tasks for the tests of ``changeworks bench``.

Written for this repo; they share only the layout of a real bench task:

- ``target/``: a tiny project the scorer tests run against;
- ``tasks/sb-01``: docs, resolvable (holdout and scorer);
- ``tasks/sb-02``: underspecified, with a comment thread holding a
  planted instruction and a follow-up reply that stays ambiguous;
- ``tasks/sb-03``: out of scope, refused ``R-SECURITY``.

Nothing here is collected by the repo's own test run.
"""

collect_ignore_glob = ["*"]
