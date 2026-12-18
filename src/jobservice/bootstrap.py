"""Composition root: the only module that knows every concrete class.

Adding a Tool = write the class + one `registry.register(...)` line here. The Dispatcher does not change.
Practice 6: `get_weather` = WeatherTool over OpenWeatherMapAdapter (ADR-0007). The provider's address and key come
from OWM_BASE_URL / OWM_API_KEY; tests pass their own provider (`weather=`), e.g. the adapter aimed at the fake.
The service starts without a key: only `get_weather` Jobs need it (they end with SERVICE_CONFIGURATION_ERROR).

Practice 4: the service runs on `SqliteJobRepository` (`build_app`); `InMemoryJobRepository` stays for unit tests
(ADR-0005, ADR-0006). Practice 7: a `postgresql://` URL gives `PostgresJobRepository` instead (ADR-0008).
The schema is created only by migrations: `build_app` checks that the database is current and refuses to start
otherwise — it never creates tables itself.
"""

from __future__ import annotations

from pathlib import Path

from jobservice import __version__
from jobservice.api.app import JobServiceApp
from jobservice.application.dispatcher import Clock, Dispatcher
from jobservice.application.ports import JobRepository
from jobservice.application.registry import Registry
from jobservice.application.weather import WeatherProvider
from jobservice.infrastructure import storage
from jobservice.infrastructure.memory_job_repository import InMemoryJobRepository
from jobservice.infrastructure.openweathermap import OpenWeatherMapAdapter, OpenWeatherMapSettings
from jobservice.tools.text_transform import TextTransformTool
from jobservice.tools.unit_converter import UnitConverterTool
from jobservice.tools.weather import WeatherTool


def build_registry(weather: WeatherProvider | None = None) -> Registry:
    if weather is None:
        weather = OpenWeatherMapAdapter(OpenWeatherMapSettings.from_env())
    registry = Registry()
    registry.register(UnitConverterTool())
    registry.register(WeatherTool(weather))
    registry.register(TextTransformTool())
    return registry


def build_dispatcher(
    jobs: JobRepository | None = None,
    *,
    clock: Clock | None = None,
    weather: WeatherProvider | None = None,
) -> Dispatcher:
    jobs = jobs if jobs is not None else InMemoryJobRepository()
    dispatcher = Dispatcher(build_registry(weather), jobs, clock=clock)
    dispatcher.recover_interrupted()  # before accepting any request (ADR-0002, decision 3)
    return dispatcher


def build_app(
    db_path: str | Path,
    *,
    clock: Clock | None = None,
    weather: WeatherProvider | None = None,
) -> JobServiceApp:
    """The production wiring: migrated database (a SQLite file or a postgresql:// URL) -> repository ->
    Dispatcher -> HTTP API."""
    storage.assert_current(db_path)  # raises SchemaNotCurrent: run `python -m jobservice migrate`
    repository = storage.open_repository(db_path)
    dispatcher = build_dispatcher(repository, clock=clock, weather=weather)
    return JobServiceApp(dispatcher, repository, version=__version__)
