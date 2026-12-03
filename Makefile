.PHONY: install test coverage migrate run status

export PYTHONPATH := src
JOBSERVICE_DB ?= var/jobservice.db
export JOBSERVICE_DB

install:
	python -m pip install -r requirements-dev.txt

test:
	python -m pytest

# Line + branch coverage; fails below the thresholds of docs/testing.md (the same commands run in CI).
CRITICAL := src/jobservice/domain/job.py,src/jobservice/application/dispatcher.py
coverage:
	python -m coverage run -m pytest
	python -m coverage report
	python -m coverage report --include="$(CRITICAL)" --fail-under=90
	python -m coverage html	

migrate:
	python -m jobservice migrate

status:
	python -m jobservice status

run: migrate
	python -m jobservice serve
