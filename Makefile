# Changeworks: every command you run, in one place (DESIGN §2.8).
#
# Nothing here deploys unless you type a deploy target. Order on day one:
#   make ready         tests and lint, offline
#   make bundle        the Lambda code for Linux ARM64 (downloads wheels)
#   make deploy-guard  the Budget and the breaker, alone, first (§2.6)
#   make deploy        the rest, once `changeworks doctor` is green
#   make destroy       everything, then the "0 billable resources" audit

.PHONY: ready test lint bundle synth diff deploy-guard deploy destroy \
	audit clean

PY := uv run --offline
CDK := npx --no-install cdk
BUNDLE := build/lambda
# The exact OIDC subjects of the repos in CHANGEWORKS_REPOS, as one JSON
# list for `-c oidc_subjects=`. Refuses an empty list while a callback
# role is deployed: deploying [] would delete it (scripts/subject.py).
SUBJECTS := $(PY) python scripts/subject.py --deploy
# The guard stack's optional e-mail for both budget alerts and the
# breaker. Kept in your shell, never in the repo; set it to `none` to
# deploy with no e-mail on purpose. Unset, a guard deploy would delete
# the subscriptions an earlier deploy made, so deploy-guard refuses.
ALERT_EMAIL := $(strip $(CHANGEWORKS_ALERT_EMAIL))
ALERT := $(if $(filter-out none,$(ALERT_EMAIL)),-c alert_email=$(ALERT_EMAIL),)
# Lambda runs Python 3.14 on ARM64 (Graviton): the wheels must match it,
# not your laptop. manylinux_2_28 is the glibc of Amazon Linux 2023.
PLATFORM := aarch64-manylinux_2_28

ready: lint test

test:
	$(PY) pytest -q

lint:
	$(PY) ruff check .
	$(PY) ruff format --check src tests infra app.py scripts

# The bundle is the `changeworks` package plus its runtime dependencies
# (pydantic, cryptography, boto3 pinned) built for Lambda, not for your
# machine. This is the one target that downloads: Linux wheels from PyPI.
bundle:
	rm -rf $(BUNDLE)
	mkdir -p $(BUNDLE)
	uv export --frozen --no-dev --no-group infra --no-emit-project \
		--no-hashes -o build/requirements.txt
	uv pip install --target $(BUNDLE) --python-version 3.14 \
		--python-platform $(PLATFORM) --only-binary :all: \
		-r build/requirements.txt
	cp -R src/changeworks $(BUNDLE)/changeworks
	find $(BUNDLE) -name __pycache__ -type d -prune -exec rm -rf {} +
	@du -sh $(BUNDLE)

synth: $(BUNDLE)
	$(CDK) synth --quiet

diff: $(BUNDLE)
	@subs="$$($(SUBJECTS))" && echo "oidc_subjects: $$subs" && \
		$(CDK) diff --all -c oidc_subjects="$$subs" $(ALERT)

# Owner step B: the Budget ($1 and $5 alerts) and the breaker, before
# anything that could cost money exists.
deploy-guard: $(BUNDLE)
	@test -n "$(ALERT_EMAIL)" || { echo "CHANGEWORKS_ALERT_EMAIL is unset: \
	export it (your alert address), or set it to none to deploy without \
	e-mail alerts" >&2; exit 1; }
	$(CDK) deploy ChangeworksGuard $(ALERT)

# Owner step D: approve the diff `make diff` printed first. Set
# CHANGEWORKS_REPOS (e.g. `export CHANGEWORKS_REPOS=me/demo`) once the
# target repos exist, so the callback role trusts exactly them.
deploy: $(BUNDLE)
	$(PY) changeworks doctor
	@subs="$$($(SUBJECTS))" && echo "oidc_subjects: $$subs" && \
		$(CDK) deploy Changeworks -c oidc_subjects="$$subs"

# `cdk destroy --all --force`, then a tag and log-group audit that exits
# non-zero if anything still bills.
destroy:
	$(PY) changeworks destroy

audit:
	$(PY) changeworks destroy --audit-only

clean:
	rm -rf build cdk.out

$(BUNDLE):
	@echo "no Lambda bundle: run 'make bundle' first" >&2 && exit 1
