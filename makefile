.PHONY: print activate test test-postgres test-no-postgres eval eval-llm check topiocqa datasets eval-real adversarial stress perf test-plan

PY = /workspace/.venv/bin/python

# the Postgres service in compose.yml; the dev container already sets this,
# and a value from the environment wins
BRANCHY_TEST_POSTGRES_DSN ?= postgresql://branchy:branchy@postgres:5432/branchy_test

# default target: run by the dev container on start
print:
	@echo "source /workspace/.venv/bin/activate"

activate:
	@. /workspace/.venv/bin/activate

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

# the same, with the LLM review of TENTATIVE placements (needs LLM_MODEL, LLM_API_KEY).
# Answers are cached in eval/llm_cache/; TopiOCQA answers end up there too, so
# do not commit them (the dataset is CC BY-NC-SA 4.0).
eval-llm:
	$(PY) eval/summary.py --llm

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
# Known bugs are strict xfails (BUG-n in REPORT.md). Needs Postgres and
# `playwright install chromium` for the browser tests.
stress:
	BRANCHY_TEST_POSTGRES_DSN=$(BRANCHY_TEST_POSTGRES_DSN) $(PY) -m pytest -m stress tests/stress -q -p no:cacheprovider --junitxml eval/results/stress.xml

# section 6: latency, throughput, viewer size, memory (100K turns: ~30 min)
perf:
	BRANCHY_TEST_POSTGRES_DSN=$(BRANCHY_TEST_POSTGRES_DSN) $(PY) tools/stress_perf.py

# everything in the test plan, in order
test-plan: datasets eval-real adversarial stress perf
