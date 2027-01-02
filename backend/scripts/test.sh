#!/usr/bin/env bash

set -e
set -x

# Workers run in parallel against per-worker databases cloned from the
# migrated POSTGRES_DB (see tests/conftest.py); --dist loadfile keeps one
# file's tests on one worker. At most 8 workers: each one holds its own
# PostgreSQL connections (100 by default for the whole server) and its own
# Redis database (16 by default).
# Workers are subprocesses, so COVERAGE_PROCESS_START makes each start
# coverage with its own data file; combine before reporting. Erase first:
# a failed run stops before combine and leaves its data files behind.
export COVERAGE_PROCESS_START="$PWD/pyproject.toml"
coverage erase
coverage run -m pytest tests/ -m "not performance" -n auto --maxprocesses=8 --dist loadfile
# The stress tests measure latency, so nothing else may run beside them
coverage run -m pytest tests/ -m performance
coverage combine
coverage report
coverage html --title "${@-coverage}"
