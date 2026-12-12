# Стратегия тестирования (практика 5)

Тесты для нас — доказательства, а не охота за багами (лекция 106): каждый тест формализует одно требование
из `requirements.md`, `architecture.md` или ADR. Запуск — одна команда `python -m pytest` (≈ 3 с), с покрытием —
`make coverage`. В CI тесты и пороги покрытия проверяются на каждом PR, а красная проверка блокирует merge.

## 1. Уровни и пропорции (пирамида)

| Уровень | Что проверяем | Файлы | Доля* |
|---|---|---|---|
| **Юнит** | Job и таблица переходов, Registry, Dispatcher, Tool по отдельности; злодейства З1–З6 | `test_job.py`, `test_registry.py`, `test_dispatcher.py`, `test_unit_converter.py`, `test_text_transform.py`, `test_villainies.py` (вариант `memory`) | ≈ 38 % |
| **Архитектурные (статические)** | ядро не импортирует фреймворк и драйвер БД; коды ошибок ядра есть в контракте | `test_core_boundaries.py`, `test_contract_consistency.py` | ≈ 21 % |
| **Интеграционные** | API + настоящая SQLite во временном файле; миграции; транзакции; идемпотентность; единый формат ошибок; сверка ответов с `openapi.yaml`; те же тесты Dispatcher/Tool/злодейств на SQLite (вариант `sqlite`) | `test_api.py`, `test_contract_openapi.py`, `test_storage.py`, `test_migrations.py`, `test_violations_n40_n49.py`, `test_bootstrap.py` | ≈ 41 % |
| **E2E** | сервер на настоящем сокете: `POST /jobs` → `GET /jobs/{id}` → результат | `test_api_server.py` | < 1 % |
| **Интеграционные с внешним сервисом** (практика 6) | наш код против управляемого fake OpenWeatherMap по настоящему сокету: успешный ответ, контракт ответа, ошибочные данные, таймауты, повторы | `tests/integration/` (`make test-integration`) | — ** |

\* Из 450 тестов на 2026-12-03 (параметризованные случаи считаются отдельно).
\*\* Уровень добавлен на практике 6; доли выше посчитаны до него.

Пирамида у нас «толще» в середине, чем 70/20/10 из лекции, и это сознательно: SQLite в файле `tmp_path` даёт
интеграционный тест за миллисекунды, весь набор идёт ≈ 3 с. Цель — юнит + статические ≥ 55 %, E2E ≤ 5 %.
Новую проверку логики пишем на нижнем уровне. Наверх поднимаем только то, что живёт на шве: HTTP, SQL, транзакции.

## 2. Что изолируем и чем

| Двойник | Где | Зачем |
|---|---|---|
| **Fake** | `InMemoryJobRepository`, `FakeTool` (`tests/helpers.py`), `RacingRepository` (`test_dispatcher.py`) | рабочая упрощённая реализация хранилища и Tool; `RacingRepository` воспроизводит гонку двух запросов детерминированно |
| **Fake внешнего сервиса** | `FakeOpenWeatherMap` (`tests/fake_openweathermap.py`) | настоящий HTTP-сервер на `127.0.0.1` вместо OpenWeatherMap: тест задаёт ответ (успех, ошибка, заголовки, задержка, обрыв) и видит каждый запрос; самопроверка — `tests/integration/test_fake_openweathermap.py` |
| **Stub** | `StepClock`, `new_id=lambda: "generated"`, `ExplodingDispatcher`/`BrokenProbe` (`test_api.py`) | заранее заданные ответы: время, id, падение хранилища |
| **Spy** | `CountingTool`, счётчики `FakeTool.execute_calls` / `seen_contexts`, `caplog` | проверяем, что повтор запроса **не** запускает Tool и что детали ошибки ушли в лог, а не клиенту |
| **Mock** | не используем (`unittest.mock` нет) | проверяем результат, а не последовательность вызовов (лекция 106, «не перемокать») |

**Не подменяем никогда:** таблицу переходов Job и логику Dispatcher в их собственных тестах, а в интеграционных
тестах — SQLite и миграции (база настоящая, файл во временной папке, свой на каждый тест).

**Детерминизм и независимость.** Нет сети, `sleep` и текущего времени. Время и id подставляются, у каждого теста
своя БД (`tmp_path`). Порядок запуска при каждом прогоне перемешивает `pytest-randomly` (seed печатается
в начале вывода). Падение воспроизводится командой `python -m pytest --randomly-seed=<seed>`, а без перемешивания
тесты запускаются так: `python -m pytest -p no:randomly`.
Исключение — `tests/integration/`: там настоящий сокет на `127.0.0.1` и короткие настоящие ожидания (десятые
доли секунды), иначе зависший или медленный ответ не воспроизвести. Внешней сети и ключа нет и там.

**Соглашения.** Имя — `test_<что>_<при_каких_условиях>_<ожидаемый_результат>`, структура Arrange–Act–Assert
(в новых тестах — с комментариями `# Arrange / # Act / # Assert`), один тест — одно поведение. Наборы входов
оформляем через `@pytest.mark.parametrize`.

## 3. Критические сценарии — не дать регресснуть

| # | Сценарий | Где проверено |
|---|---|---|
| К1 | Разрешённые переходы Job проходят, **все** запрещённые отклоняются `InvalidJobTransition` и ничего не меняют | `test_job.py` (параметризация по всей таблице) |
| К2 | Злодейства З1–З6 отклоняются ядром | `test_villainies.py` |
| К3 | Ответ и падение Tool превращаются в переход Job (`done` / `error`), без внутренних деталей | `test_dispatcher.py` |
| К4 | Неизвестная операция и неверные параметры: ошибка с полем, Job не создаётся, ключ не «сгорает» | `test_dispatcher.py`, `test_api.py` |
| К5 | Идемпотентность: тот же ключ + то же тело → прежний ответ, Tool один раз; другое тело → `409`; гонка 8 потоков → один Job | `test_violations_n40_n49.py` (Н47–Н49), `test_storage.py` |
| К6 | Статус, результат и запись истории — одна транзакция; `done` без результата невозможен | `test_storage.py`, Н46 |
| К7 | Миграции применяются к пустой БД; на старой схеме сервис не стартует | `test_migrations.py` |
| К8 | Единый формат ошибок с правильным статусом; `500`/`503` без трасс, SQL и путей | `test_api.py`, `test_contract_openapi.py` |
| К9 | После перезапуска незавершённые Job становятся `JOB_INTERRUPTED` | `test_storage.py`, `test_villainies.py` (З2), `test_bootstrap.py` |
| К10 | Сквозной путь через настоящий сокет | `test_api_server.py` |
| К11 | Ответ поставщика с правильными статусом и заголовками, но с неправдоподобными данными (Кельвины при `units=metric`) не становится успешным результатом: Job `error`, `INVALID_DATA`, `result = null` | `tests/integration/test_weather_content.py`, `test_weather_tool.py` |
| К12 | Поставщик завис или отвечает слишком медленно (тело «капает»): Job завершается сам, не позже таймаута ответа или общего бюджета операции, `WEATHER_SERVICE_UNAVAILABLE` с `cause` | `tests/integration/test_weather_timeouts.py` |
| К13 | Повтор только там, где он может помочь: временный сбой (503, обрыв) → один повтор и успех; 4xx, 429, нарушение контракта, тайм-аут ответа → ровно один вызов; повторов не больше одного и только в пределах бюджета | `tests/integration/test_weather_retries.py` |

Найденный баг сначала закрепляем тестом, который падает, и только потом исправляем: исправление и тест
идут в одном коммите.

### Регрессия К11 (практика 6, пункт 6.3)

```gherkin
Feature: Текущая погода через OpenWeatherMap (get_weather)

  Scenario: Температура в Кельвинах при units=metric не выдаётся как успешный результат
    Given fake OpenWeatherMap отвечает "200 OK" с заголовком Content-Type "application/json; charset=utf-8"
    And в теле ответа для "Addis Ababa" поле main.temp равно 289.64, хотя запрошено units=metric
    When клиент создаёт Job get_weather с параметрами city "Addis Ababa"
    Then Job завершается в статусе "error" с кодом "INVALID_DATA" и details.field "temperature"
    And result у Job равен null
```

Тест `test_temperature_in_kelvin_for_metric_is_refused_not_returned_as_success` падает на версии Tool без проверки
и проходит после исправления. Проверить локально (bash; в PowerShell — `$FIX = git log …`):

```bash
FIX=$(git log -1 --no-merges --format=%H --grep="^Refuse implausible weather data")
TEST="tests/integration/test_weather_content.py::test_temperature_in_kelvin_for_metric_is_refused_not_returned_as_success"
git restore --source="$FIX~1" -- src/jobservice/tools/weather.py   # временно: WeatherTool без проверки
python -m pytest "$TEST" -p no:randomly    # FAILED: got status 'done' with temperature 289.64 'C'
git restore src/jobservice/tools/weather.py                         # вернуть исправление
python -m pytest "$TEST" -p no:randomly    # 1 passed
```
Крайние случаи, которые нашёл ИИ (пункт 5.6), и наши решения по ним — в [`ai-cases.md`](ai-cases.md).

## 4. Покрытие

Инструмент — coverage.py, считаются строки **и ветви** (`branch = true`, настройки в `pyproject.toml`).

| Что | Порог | Где проверяется |
|---|---|---|
| Весь пакет `jobservice` | **≥ 85 %** | `fail_under` в `pyproject.toml`, шаг CI `coverage report` |
| Критичные модули: `domain/job.py` (переходы), `application/dispatcher.py` (ошибки Tool, идемпотентность) | **≥ 90 %** | отдельный шаг CI |

Процент — не цель. Порог ловит код, который добавили без тестов, а критичные ветви закрыты сценариями К1–К9.
`__main__.py` и цикл `serve` в `server.py` почти не покрыты: это запуск процесса, его проверяют `make run`
и E2E-тест. Мы их не исключаем из отчёта, а честно держим в общем проценте.