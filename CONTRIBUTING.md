
### how we name branches
For now:
- БалчаНМ name branches accoriding to the Pull request name: "FirstPR,SecondPR"
- ТегеньСБ name branches accoriding if the task is document oriented he prefixes with "docs/" with specific name whereas the task is feature "feat/" with specific name.
In the future for implementation we tend to follow the trend used in git lecutre: feature/, release/, backport/, hotfix/, main/
### how we write commits

We commit according to the task we shared. If we finish the task we were assigned we commit and explain it.
### who reviews and how

**Both participate**
- БалчаНМ
- ТегеньСБ

Reviews eachother task and commit.

### Definition of Done: when a task is considered complete.


A work item is Done only when all six conditions are satisfied:

|Condition	|What it means in practice	|Evidence needed
|---|---:|--:|
|Behavior	|Required functionality and edge cases are agreed, not just the happy path.	|Agreed EARS/BDD scenarios, edge cases, error behavior, invariants.|
|Contracts	|Interfaces between modules are compatible.	|ToolResult, WeatherError, ConversionResult, API DTOs, error codes, version fields.|
|Checks	|Necessary tests pass on the final code integrated with the actual up-to-date base branch.	|Test run against merged/up-to-date base, not a stale branch.|
|Review	|Significant questions resolved; consequences reviewed by affected owners.	|Review by module owners, API owner, UI owner, data owner as needed.|
|Docs and Data	|MR description, contracts, and necessary DB migrations are in agreed state.	|Updated MR, contract docs, migration scripts, or explicit “no migration needed.”|
|Integration	|Change is accepted into main; team retains responsibility after acceptance.	|Merged to main; post-merge ownership acknowledged.|

### Защита main (практика 5, пункт 5.5)

Каждый PR проверяет workflow [`.github/workflows/tests.yml`](.github/workflows/tests.yml) (проверка `tests`):
тесты в случайном порядке под coverage.py, затем пороги покрытия: весь пакет ≥ 85 %, `domain/job.py` и
`application/dispatcher.py` ≥ 90 %. Отчёт о покрытии лежит в артефакте `coverage-report` каждого запуска.

С практики 7 в том же workflow есть вторая проверка, `docker`: из чистого клона без `.env` выполняет
`docker compose up -d --build --wait`, создаёт Job, останавливает и снова запускает БД (readiness 503 → 200,
liveness 200, сервис не перезапускался) и делает `docker compose down -v`. Её тоже стоит сделать обязательной.

Чтобы красная проверка блокировала merge, владелец репозитория один раз настраивает правило для `main`
(GitHub → Settings → Branches → Add branch ruleset / Branch protection rule):

- **Require a pull request before merging**, 1 approval; **Dismiss stale pull request approvals when new commits
  are pushed**: одобрение относится к конкретному коммиту (лекция 105);
- **Require status checks to pass before merging** → проверка **`tests`**; **Require branches to be up to date
  before merging**: проверяется результат слияния с текущим `main`, а не устаревшая ветка;
- запрет force push и удаления `main`.

Проверить правило можно так: PR с заведомо падающим тестом должен показать «Merging is blocked».