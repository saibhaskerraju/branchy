.PHONY: print help test test-postgres test-no-postgres eval eval-llm check topiocqa datasets eval-real adversarial stress perf test-plan eval-real-llm llm-stability test-plan-llm diagrams

PY = /workspace/.venv/bin/python

# plain `make` (also run by the dev container on start) shows the help
.DEFAULT_GOAL := help

# the Postgres service in compose.yml; the dev container already sets this,
# and a value from the environment wins
BRANCHY_TEST_POSTGRES_DSN ?= postgresql://branchy:branchy@postgres:5432/branchy_test

# LLM targets read LLM_MODEL, LLM_API_KEY, LLM_API_BASE from this file
# (git-ignored; python-dotenv also handles Windows line endings)
ENV_FILE ?= .env.local
WITH_LLM_ENV = $(PY) -m dotenv -f $(ENV_FILE) run --

# the command that activates the virtual environment
print:
	@echo "source /workspace/.venv/bin/activate"

define HELP
branchy make commands. Run inside the dev container
(activate the environment with: source /workspace/.venv/bin/activate).

ON EVERY CHANGE  (a few minutes, no network)
  make test              unit tests on SQLite and Postgres; the LLM is faked
  make eval              routing accuracy; fails if it differs from eval/baseline.json
  make check             make test, then make eval
  make test-no-postgres  unit tests without Postgres
  make test-postgres     only the Postgres store tests

BEFORE A RELEASE  (no LLM)
  make stress            storage, concurrency, faults, viewer security (~17 min)
  make test-plan         datasets, eval-real, adversarial, stress, perf, in order (~1.5 h)

WITH THE REAL LLM  (key from .env.local or ENV_FILE=...; costs money; answers cached)
  make llm-stability     21 end-to-end checks through BranchingChat (~5 min)
  make eval-real-llm     routing quality, rules vs rules + LLM, real datasets (~15 min)
  make test-plan-llm     make eval-real-llm, then make llm-stability
  make eval-llm          make eval with the LLM check (bundled sets, TopiOCQA if downloaded)

DATA AND SINGLE STEPS  (results in eval/results/, summarised in REPORT.md)
  make datasets          download TopiOCQA, QReCC, MultiWOZ 2.2, oasst2 (once per clone)
  make topiocqa          download the TopiOCQA rows used by make eval (optional)
  make eval-real         routing quality on the real datasets, rules only (~2 min)
  make adversarial       routing on hard inputs (bare follow-ups, returns, cues)
  make perf              latency, throughput, viewer size, memory (~45 min)

DOCS
  make diagrams          redraw docs/images/story-turn-*.svg (README story) with the real router

ONE-TIME SETUP
  playwright install chromium   needed by make stress (viewer tests)
  make datasets                 needed by eval-real, adversarial and the LLM commands
endef
export HELP

help:
	@echo "$$HELP"

# unit tests on every store, Postgres included (the LLM is replaced by a
# fake). Stops at once if the Postgres service cannot be reached.
test:
	BRANCHY_TEST_POSTGRES_DSN=$(BRANCHY_TEST_POSTGRES_DSN) $(PY) -m pytest -q

# only the PostgresStore tests (contract, route/record, two processes)
test-postgres:
	BRANCHY_TEST_POSTGRES_DSN=$(BRANCHY_TEST_POSTGRES_DSN) $(PY) -m pytest -q -k "postgres or two_process"

# unit tests without Postgres (its tests are skipped)
test-no-postgres:
	env -u BRANCHY_TEST_POSTGRES_DSN $(PY) -m pytest -q

# routing accuracy on every eval set, one table (offline, rules only);
# fails if the bundled sets' counts differ from eval/baseline.json
eval:
	$(PY) eval/summary.py --check-baseline eval/baseline.json

# the same, with the LLM review of TENTATIVE placements (key from $(ENV_FILE)).
# Answers are cached in eval/llm_cache/; TopiOCQA answers end up there too, so
# do not commit them (the dataset is CC BY-NC-SA 4.0).
eval-llm:
	$(WITH_LLM_ENV) $(PY) eval/summary.py --llm

# after changing code or datasets: unit tests, then the accuracy table
check: test eval

# download and convert TopiOCQA into eval/scenarios-topiocqa/ (git-ignored)
topiocqa:
	$(PY) tools/build_topiocqa_eval.py

# ------------------------------------------------------------ test plan (docs/test-plan.md)
# results land in eval/results/ (git-ignored); REPORT.md summarises them

# download (pinned revisions + sha256) and convert TopiOCQA, QReCC, MultiWOZ 2.2,
# oasst2 into eval/scenarios-real/ (git-ignored); 500 conversations per dataset
datasets:
	$(PY) tools/build_eval_datasets.py

# section 2: routing quality on the real sets, teacher-forced and free-running,
# 95% bootstrap intervals, disagreement samples for the audit (rules only)
eval-real:
	$(PY) eval/real.py

# section 3: adversarial and metamorphic routing rates
adversarial:
	$(PY) eval/adversarial.py

# sections 3-5 pass/fail: properties, differential, concurrency, faults, viewer.
# A known bug is marked as a strict xfail with its BUG-n id (REPORT.md). Needs
# Postgres and `playwright install chromium` for the browser tests. ~17 min.
stress:
	BRANCHY_TEST_POSTGRES_DSN=$(BRANCHY_TEST_POSTGRES_DSN) $(PY) -m pytest -m stress tests/stress -q -p no:cacheprovider --junitxml eval/results/stress.xml

# section 6: latency, throughput, viewer size, memory (100K turns: ~30 min)
perf:
	BRANCHY_TEST_POSTGRES_DSN=$(BRANCHY_TEST_POSTGRES_DSN) $(PY) tools/stress_perf.py

# everything in the test plan, in order
test-plan: datasets eval-real adversarial stress perf

# ------------------------------------------------------------ with the real LLM (REPORT.md, section 12)
# These call the model and cost money. Answers are cached in
# eval/results/llm-cache.json (git-ignored); delete it to ask the model again.

# routing quality, rules vs rules + LLM check, on the real sets (~15 min uncached)
eval-real-llm:
	$(WITH_LLM_ENV) $(PY) eval/real.py --llm

# end-to-end checks through BranchingChat with the real model: live traffic on
# both stores, real replies, writers on one thread, faults, burst (~5 min)
llm-stability:
	BRANCHY_TEST_POSTGRES_DSN=$(BRANCHY_TEST_POSTGRES_DSN) $(WITH_LLM_ENV) $(PY) tools/llm_stability.py

# both, after `make datasets`
test-plan-llm: eval-real-llm llm-stability

# ------------------------------------------------------------ docs
# the README story pictures, still and animated; fails if the router no longer
# places the story's messages as drawn (tests/test_story_diagrams.py checks it)
diagrams:
	$(PY) tools/make_story_diagrams.py
