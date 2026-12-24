# team-african-crocodile

# Сервис выполнения заданий (базовый вариант)

## Сервис решит эти проблемы

Нам нужен единый, универсальный способ выполнения небольших вычислений по запросу, который позволял бы отслеживать результат и безопасно повторять операцию в случае сбоя. Без этого каждая такая операция превращается в отдельный скрипт или эндпоинт без сохранения состояния — без истории выполнения и возможности безопасного повторного запуска.
## Для кого этот сервис

- **Разработчики**, которым необходимо выполнять небольшие операции через единый API, вместо того чтобы интегрировать каждого поставщика услуг по отдельности.
- **Студенты и рецензенты** данного курса, использующие этот сервис в качестве эталонной реализации.
- **Научные исследователи**, проводящие экспериментальные измерения, которым требуются прослеживаемые, воспроизводимые преобразования величин и метеорологические данные.
- **Инженеры-строители**, которым необходимы точные измерения с корректным учетом единиц величин.

## Что входит и не входит в систему

- **Жизненный цикл задачи**: `created → running → done / error`; недопустимые переходы
  отклоняются ядром доменной логики.
- **Подключаемые инструменты, работающие по единому контракту** (интерфейс `Tool` + `Registry`):
  добавление нового инструмента не требует внесения изменений в диспетчер или управляющую логику.
  - **Конвертер величин** — преобразование значений между единицами измерения одной размерности:
    - температура (°C, °F, K) — использование канонических формул, настройка точности, опциональный
      расчет погрешностей;
    - длина (например, км → мили) — использование коэффициентов из реестра единиц измерения (точное значение:
      `1 км = 0,621371192237334 мили`), округление методом «половина вверх» (half-up);
    - отклонение запросов с несовместимыми размерностями (например, метры → килограммы) с указанием
      кода ошибки и списка допустимых вариантов преобразования.
- **Погода** — получение текущих погодных условий для заданного города через **API OpenWeatherMap**
  (температура, влажность, давление, скорость ветра); разрешение названий городов, валидация полей,
  кэширование с временем жизни (TTL) 10 минут.
- **Текстовый преобразователь** — выполнение трансформаций текста (например, приведение к формату Title-case,
  профиль `title-basic-v1`) с сохранением истории преобразований.

- **Хранилище с поддержкой миграций** для ведения истории задач и сохранения результатов
  (включая привязку к идентификаторам экспериментов или образцов).
- **Диагностика**: структурированные логи с использованием идентификаторов корреляции (correlation ID),
  проверка работоспособности (health check), конфигурация через переменные окружения.

## Что не входит в систему

- Пользовательский интерфейс: сервис доступен только через HTTP API.
- Регистрация пользователей, аутентификация и разграничение доступа к заданиям (ADR-0004).
- Отмена выполняющегося задания и фоновая (асинхронная) очередь заданий (ADR-0002).
- Прогноз и архив погоды: только текущая погода через OpenWeatherMap.
- Единицы измерения сверх перечисленных в требованиях (температура: °C, °F, K; длина: mm, cm, m, km, in, ft, yd, mi;
  масса: mg, g, kg, t, lb, oz — названы в сценарии 6).
- Преобразования текста, кроме профиля `title-basic-v1`.
- Персональные данные: идентификаторы в параметрах — непрозрачные метки.

## Запуск

Нужен Python 3.10 или новее. Сервису нужен один сторонний пакет — драйвер PostgreSQL `psycopg` (`requirements.txt`,
ADR-0008); для тестов — ещё `pytest`, `PyYAML`, `jsonschema` (`requirements-dev.txt`).

### Запуск в Docker — одна команда (Practice 7)

Нужны Docker и Docker Compose v2. Личные токены, ключи и файл `.env` **не нужны**: без `.env` берутся локальные
значения по умолчанию из `compose.yaml`. Чтобы их поменять — `cp .env.example .env` и правка `.env` (он в `.gitignore`).

```bash
docker compose up -d --build --wait     # или: make up — собирает образ, поднимает PostgreSQL и сервис,
                                        # применяет миграции и ждёт готовности (healthcheck = /health/ready)
```

Проверка готовности:

```bash
curl -s http://127.0.0.1:8000/health/ready   # {"status":"ok","checks":{"database":"ok"},...}  HTTP 200
curl -s http://127.0.0.1:8000/health/live    # {"status":"ok",...}  HTTP 200 — процесс жив, БД не трогает
docker compose ps                            # app: healthy, db: healthy
```

Тесты на поднятой БД (все случаи PostgreSQL; тесты создают и удаляют свою схему):

```bash
make test-postgres        # = JOBSERVICE_TEST_DATABASE_URL=postgresql://jobservice:jobservice@localhost:5432/jobservice pytest
```

Логи и остановка:

```bash
docker compose logs -f app     # JSON-логи сервиса (make logs)
docker compose stop db         # проверка 7.3: ready -> 503, live -> 200; `docker compose start db` — ready снова 200
docker compose down            # остановить и удалить контейнеры (make down); данные остаются в томе pgdata
docker compose down -v         # то же и удалить том с данными
```

Ключ OpenWeatherMap для `get_weather` — только в своём `.env` (`OWM_API_KEY=...`); без него работают все остальные
операции, а Job погоды завершается ошибкой `SERVICE_CONFIGURATION_ERROR`. Перенос старых Job из SQLite:
`docs/storage-transfer.md`.

**Пароль БД и том `pgdata`.** PostgreSQL задаёт пароль только при первом создании тома. Если стек уже запускался, а
потом в `.env` поменяли `POSTGRES_USER`, `POSTGRES_PASSWORD` или `POSTGRES_DB`, приложение не подключится
(`password authentication failed`). Тогда: `docker compose down -v` (удалит тестовые данные) и снова
`docker compose up -d --build --wait`.

### Совет оператору — демонстрация с mock-агентом (Practice 8)

Дежурный просит у сервиса совет по завершённому Job погоды, видит, на каких фактах Job он основан, и принимает или
отклоняет его с комментарием. Агент — `MockAdvisorTool` с заготовленными ответами: LLM, платные API и личные ключи
не нужны. Контракт и границы агента: [`docs/advice-contract.md`](docs/advice-contract.md),
[`docs/advice-plan.md`](docs/advice-plan.md).

Из чистого клона:

```bash
git clone https://github.com/AIProgramIngeneering2026/team-african-crocodile.git && cd team-african-crocodile
docker compose up -d --build --wait      # сервис + PostgreSQL; миграция 0003 применяется при старте
scripts/demo_advice.sh                   # или: make demo-advice
docker compose down -v
```

Без Docker: `make install && make migrate && make run`, во втором терминале `scripts/demo_advice.sh`.
Скрипт проверяет каждый шаг и завершается с ошибкой, если сервис ведёт себя не так, как описано. Шаги:

```bash
# 1. Job погоды (без OWM_API_KEY он завершится SERVICE_CONFIGURATION_ERROR — это и есть "завершённая ошибка")
curl -s -X POST http://127.0.0.1:8000/jobs -H 'Content-Type: application/json' -H 'Idempotency-Key: advice-demo-1' \
  -d '{"operation":"get_weather","params":{"city":"Yekaterinburg","country":"RU"}}'
# 2. совета ещё нет: 404 PROPOSAL_NOT_FOUND (чтение Job анализ не запускает)
curl -s http://127.0.0.1:8000/jobs/<job_id>/analysis
# 3. запрос анализа: 201, proposal.status = pending, action = check_configuration, evidence из Job
curl -s -X POST http://127.0.0.1:8000/jobs/<job_id>/analysis
# 4. решение оператора: 201, decision с серверным временем; повтор того же — 200, другое решение — 409
curl -s -X POST http://127.0.0.1:8000/proposals/<proposal_id>/decision -H 'Content-Type: application/json' \
  -d '{"choice":"accept","comment":"Проверю настройки поставщика.","operator":"OP-17"}'
# 5. следующая смена видит совет и решение; сам Job не изменился
curl -s http://127.0.0.1:8000/jobs/<job_id>/analysis
curl -s http://127.0.0.1:8000/jobs/<job_id>
```

Журнал: `docker compose logs app | grep -E 'proposal\.|decision\.'` — у запроса анализа и решения разные
`correlation_id`, общие `job_id` и `proposal_id` (docs/observability.md §6). Тесты практики 8 входят в `make test`
и `make test-integration`; в CI они идут на PostgreSQL, а проверка `docker` запускает этот скрипт на стеке Compose.

### Тесты — одна команда

```bash
python -m pip install -r requirements-dev.txt   # один раз
python -m pytest                                # все тесты (≈ 3 с), в случайном порядке
```
Порядок тестов при каждом запуске перемешивает `pytest-randomly`, seed печатается в первой строке вывода.
Повторить прогон с тем же порядком: `python -m pytest --randomly-seed=<seed>`. Без перемешивания:
`python -m pytest -p no:randomly`.

То же через Makefile: `make install`, затем `make test`.

### Интеграционные тесты внешнего сервиса — одна команда

```bash
make test-integration                     # = python -m pytest tests/integration -ra
```

Тесты из `tests/integration/` проверяют интеграцию с OpenWeatherMap, но обращаются не к настоящему сервису, а к
управляемому fake (`tests/fake_openweathermap.py`): это настоящий HTTP-сервер на `127.0.0.1` со свободным портом.
Каждый тест сам задаёт ответ: успех, ошибка поставщика, неверные заголовки, зависший или медленный ответ,
оборванное соединение. Интернет и API-ключ не нужны, тесты проходят из чистого клона. В CI эта же команда идёт
отдельным шагом, и ключа там нет специально. Обычный `python -m pytest` запускает и эти тесты.

### Покрытие кода

```bash
python -m coverage run -m pytest      # тесты под coverage.py: строки и ветви
python -m coverage report             # отчёт; падает, если покрытие пакета < 85 %
python -m coverage report --include="src/jobservice/domain/job.py,src/jobservice/application/dispatcher.py" --fail-under=90
python -m coverage html               # htmlcov/index.html — какие строки и ветви не покрыты
```

Или одной командой: `make coverage`. Пороги: весь пакет ≥ 85 %, критичные модули ≥ 90 %.

В CI ([`.github/workflows/tests.yml`](.github/workflows/tests.yml)) те же команды выполняются на каждом PR;
красная проверка `tests` блокирует merge (правило защиты `main` — в [CONTRIBUTING.md](CONTRIBUTING.md)).

### Сервис

```bash
make run          # = python -m jobservice migrate && python -m jobservice serve
```

По шагам:

```bash
export PYTHONPATH=src                    # если пакет не установлен через pip install -e .
python -m jobservice migrate             # применяет миграции к var/jobservice.db (создаёт файл)
python -m jobservice status              # версия схемы и неприменённые миграции
python -m jobservice serve               # http://127.0.0.1:8000; без миграций не стартует
```

Настройки — переменные окружения: `JOBSERVICE_DATABASE_URL` (PostgreSQL, `postgresql://user:password@host:5432/db`;
если задана — сервис работает с PostgreSQL, ADR-0008), иначе `JOBSERVICE_DB` (файл SQLite, по умолчанию `var/jobservice.db`),
`JOBSERVICE_HOST` (`127.0.0.1`), `JOBSERVICE_PORT` (`8000`), `JOBSERVICE_LOG_LEVEL` (`INFO`).
Для `get_weather`: `OWM_API_KEY` (ключ OpenWeatherMap) и `OWM_BASE_URL` (по умолчанию
`https://api.openweathermap.org/data/2.5`; тесты подставляют адрес fake). Без ключа сервис стартует, но Job
`get_weather` завершается ошибкой `SERVICE_CONFIGURATION_ERROR`, а запрос к поставщику не отправляется.
Логи — JSON по строке на событие, с `correlation_id`; ключ в логи не попадает.

**Ключ не коммитим.** Он живёт только в переменной окружения вашего терминала (`.env` уже в `.gitignore`):

```bash
export OWM_API_KEY='<ваш ключ>'          # PowerShell: $env:OWM_API_KEY = '<ваш ключ>'
make run
```

### Пример запросов (curl)

```bash
curl -i -X POST http://127.0.0.1:8000/jobs \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: 7b0c1d9e-demo-1' \
  -d '{"operation":"convert_unit","params":{"value":25,"from_unit":"C","to_unit":"F","precision":2}}'
# 201 Created, Location: /jobs/<id>; тот же запрос ещё раз -> 200, Idempotent-Replayed: true

curl -i -X POST http://127.0.0.1:8000/jobs \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: weather-demo-1' \
  -d '{"operation":"get_weather","params":{"city":"Addis Ababa","country":"ET","units":"metric"}}'
# 201 Created: status done и result (температура °C, влажность %, давление hPa, ветер m/s, observed_at);
# если поставщик не ответил или ответил не по контракту — status error и error.code (docs/openweathermap.md)

curl -i http://127.0.0.1:8000/jobs/<id>     # состояние и результат; переживает перезапуск сервиса
curl -i http://127.0.0.1:8000/health/live   # 200 while the process answers (no database)
curl -i http://127.0.0.1:8000/health/ready  # 200 {"status":"ok","checks":{"database":"ok"}}; 503 without the database
```

Контракт API — [`docs/api/openapi.yaml`](docs/api/openapi.yaml) (OpenAPI 3.1, версия 1.2.0 — практика 8 добавила совет оператору). Код проверяется по
нему тестами: каждый ответ в тестах API сверяется со схемой, статусом и заголовками из контракта.

## Структура кода

| Путь | Что там |
|---|---|
| `src/jobservice/domain/job.py` | Job, таблица переходов, `InvalidJobTransition`, `Job.restore` (загрузка из БД с проверкой инвариантов) |
| `src/jobservice/application/tool.py` | Контракт Tool: `Tool`, `ToolResult`, `ToolError`, `ParamsInvalid`, `FieldError` |
| `src/jobservice/application/registry.py` | Registry: имя операции → Tool |
| `src/jobservice/application/dispatcher.py` | Dispatcher: ведёт Job по состояниям, идемпотентность, восстановление после перезапуска |
| `src/jobservice/application/ports.py` | Интерфейс хранения `JobRepository`, `StorageUnavailable`, `JobStateConflict`, `HistoryRecord` |
| `src/jobservice/infrastructure/sqlite_job_repository.py` | Хранение в SQLite: Job + история в одной транзакции |
| `src/jobservice/infrastructure/migrations/*.sql` | Миграции схемы: `0001_create_jobs`, `0002_create_job_history`, `0003_create_proposals` |
| `src/jobservice/infrastructure/migrator.py` | Применение миграций, таблица версий `schema_migrations` |
| `src/jobservice/infrastructure/memory_job_repository.py` | Хранение в памяти — только для модульных тестов |
| `src/jobservice/api/app.py` | HTTP API (WSGI): маршруты, проверки HTTP, таблица «код ошибки → статус» |
| `src/jobservice/api/dto.py` | DTO ответа: Job и единое тело ошибки |
| `src/jobservice/server.py`, `__main__.py` | Сервер, JSON-логи, команды `migrate` / `status` / `serve` / `transfer` |
| `src/jobservice/infrastructure/migrations_postgres/*.sql`, `postgres_*.py`, `storage.py` | PostgreSQL: миграции, репозиторий, выбор хранилища (ADR-0008) |
| `src/jobservice/infrastructure/transfer.py`, `docs/storage-transfer.md` | Перенос Job из SQLite в PostgreSQL |
| `src/jobservice/tools/` | Tool `convert_unit`, `get_weather` (`weather.py`) и `transform_text` |
| `src/jobservice/application/advice.py`, `analysis.py`, `proposals.py` | Совет оператору: контекст по списку полей, проверка ответа агента, сценарий, хранение (практика 8) |
| `src/jobservice/tools/mock_advisor.py` | Mock-агент `MockAdvisorTool` — заготовленные ответы через контракт Tool |
| `scripts/demo_advice.sh` | Демонстрация совета и решения через HTTP |
| `src/jobservice/application/weather.py` | Порт `WeatherProvider`: что Tool погоды получает от поставщика (`WeatherData`, `WeatherError`) |
| `src/jobservice/infrastructure/openweathermap.py` | `OpenWeatherMapAdapter`: единственное место, которое знает OpenWeatherMap |
| `src/jobservice/bootstrap.py` | Точка сборки: Tool, репозиторий, Dispatcher, приложение |
| `docs/testing.md` | Стратегия тестирования: пирамида, двойники, критичные сценарии, пороги покрытия |
| `tests/integration/`, `tests/fake_openweathermap.py` | Интеграция с OpenWeatherMap против управляемого fake (практика 6) |
| `tests/` | Тесты; `test_api.py` — путь и ошибки, `test_contract_openapi.py` — сверка с контрактом, `test_storage.py` — хранение, транзакции, перезапуск, гонки, `test_migrations.py`, `test_violations_n40_n49.py` — Н40–Н49, `test_villainies.py` — З1–З6 |

Решения: [ADR-0006](docs/adr/0006-sqlite-storage-migrations-and-stdlib-http.md) — хранилище, миграции, транзакции, HTTP.
Погода и внешняя интеграция: [ADR-0007](docs/adr/0007-openweathermap-adapter-one-call.md),
контракт поставщика — [docs/openweathermap.md](docs/openweathermap.md). PostgreSQL — на практике 7.
