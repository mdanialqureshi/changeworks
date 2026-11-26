# Before this repo goes public or to the classroom

The README describes the finished project. These are the parts it names that don't exist yet, or claims that need checking, as of 25 Nov 2026. Each must be built, verified or removed from the README before the repo is shared. Remove this file before sharing.

The owner decides when the repo is shared. It is not shared with the classroom until he says so.

## Built later (named in the README)

| README mentions | Status |
|---|---|
| `changeworks replay`, `cloud-check`, `status`, `cost`, `metrics`, `autonomy`, `history --remote`, `bench` | built 26 Nov 2026 and tested offline (replay runs W-01 to W-05 end to end); the live checks are build test #4 (`notes/build-tests.md`) |
| `scripts/app_manifest.py` (and `--rotate`, `subject.py`, `seed_bench.py`) | `app_manifest.py` (with `--rotate`), `subject.py`, `seed_holdouts.py` and `seed_readiness.py` built 26 Nov 2026; `seed_bench.py` not built: `changeworks bench` seeds each task's holdouts itself, so drop it unless something still names it |
| `SECURITY.md` (threat table mapped to OWASP's agentic top 10) | done 25 Nov 2026, mapped to the 2026 edition (published 9 Dec 2025); turn private vulnerability reporting on in the repo's settings before sharing |
| `LICENSE` | done: MIT (owner's choice, 25 Nov 2026) |
| Results table | pending the frozen bench (M7); fill it from the ledger, with route labels |
| "Live test, pending" rows in the security table | pending build tests #1 and #2 (`notes/build-tests.md`) |
| Per-lesson tags (`cw-l01` …) | live in the learner-path repo (`reference/changeworks-path`), cut from this repo at `cw-course-base`; `cw-m0b-rules` was deleted 26 Nov 2026 because it marked M2–M6 code, not M0b |
| Port fixtures | `tests/core/factory_v1/notes/` keeps only `threat-model.md` (the one file a test reads); the others named Month 4's sealed runs and were removed 26 Nov 2026 |

## Check before sharing

- The three Mermaid diagrams render on GitHub. The syntax was reviewed by hand but not run through a renderer: the browser check was blocked.
- `make ready` timing in "Getting started" matches a real run.
- Every command in "Getting started" runs as written, from a clean clone.
- The README's tool versions (Python 3.14, AWS CLI ≥ 2.32.0, Node LTS) match `pyproject.toml` and `doctor`.
- Remove the "Status: reference build in progress" note once results are in.
- No placeholder (`__FACTORY_OWNER__` and the like) is left outside `templates/`.
- Nothing from the private bench (`quillstack-bench`: task list, scorers, reference patches) is in this repo.
- ~~R6~~ done 26 Nov: before the App exists, an unsigned POST to the ingress URL returned 502 (`ConfigError: secret 'webhook-secret' is not set`, raised before the signature check). It now returns 503 `not configured` (test `test_no_webhook_secret_yet_is_503_before_anything`); the lesson that deploys the stack must say so (build test 7.3). Redeploy to take effect.
