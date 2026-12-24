.PHONY: install test test-integration test-postgres coverage migrate run status up down logs demo-advice

export PYTHONPATH := src
JOBSERVICE_DB ?= var/jobservice.db
export JOBSERVICE_DB

install:
	python -m pip install -r requirements-dev.txt

test:
	python -m pytest

# Practice 6: our code against the controllable fake OpenWeatherMap (tests/fake_openweathermap.py).
# No internet and no API key are needed; CI runs the same command.
test-integration:
	python -m pytest tests/integration -ra

# Practice 7: the whole suite, PostgreSQL cases included, against a database the tests may fill and empty
# (e.g. the Compose database: `docker compose up -d db`). Override TEST_DATABASE_URL if yours differs.
TEST_DATABASE_URL ?= postgresql://jobservice:jobservice@localhost:5432/jobservice
test-postgres:
	JOBSERVICE_TEST_DATABASE_URL=$(TEST_DATABASE_URL) python -m pytest -ra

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

# Practice 7, task 7.5: the service and PostgreSQL in Docker (README, «Запуск в Docker»).
up:
	docker compose up -d --build --wait

down:
	docker compose down

logs:
	docker compose logs -f app

# Practice 8: the advice with the mock agent against a running service (README, «Совет оператору»).
demo-advice:
	scripts/demo_advice.sh
