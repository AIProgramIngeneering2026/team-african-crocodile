"""The core does not depend on HTTP or on a database driver, and the Dispatcher does not know any concrete Tool.
Checked on the source code (imports), not by hand.

Practice 4 adds two edge layers, each allowed exactly one kind of outside dependency:
  * `infrastructure/` may use `sqlite3` (and only it talks to the database);
  * `api/` and `server.py` may use the standard-library WSGI server (and only they know HTTP).
`domain/`, `application/` and `tools/` still import neither.

Outgoing HTTP (an HTTP *client*) belongs only in `infrastructure/` — the future `OpenWeatherMapAdapter`
(architecture.md, ADR-0001). `urllib.parse` is not a client and stays allowed everywhere.

How imports are read: every import is resolved to FULL module paths before any rule is checked, so that
  from ..infrastructure.sqlite_job_repository import X   -> jobservice.infrastructure.sqlite_job_repository
  from jobservice import infrastructure                  -> jobservice.infrastructure
  from urllib import request                             -> urllib.request
cannot slip past a rule. Rules compare full dotted paths on segment boundaries (`matches`), never just the
first segment, so `urllib.request` can be forbidden while `urllib.parse` is allowed.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Iterable

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "jobservice"

DATABASE = {"sqlite3", "sqlalchemy", "psycopg", "psycopg2", "asyncpg", "pymysql", "mysql", "alembic"}
# Web frameworks / HTTP servers. "http" covers http.server and http.client.
HTTP = {"fastapi", "starlette", "flask", "django", "aiohttp", "uvicorn", "wsgiref", "http"}
# HTTP clients (only the future OpenWeatherMap adapter in infrastructure/ may use one).
# Full paths on purpose: "urllib.request" is a client, "urllib.parse" is not.
HTTP_CLIENT = {"urllib.request", "requests", "httpx", "urllib3"}

CORE_FORBIDDEN = DATABASE | HTTP | HTTP_CLIENT
API_FORBIDDEN = {"jobservice.tools", "jobservice.infrastructure", "jobservice.bootstrap"}
APPLICATION_FORBIDDEN = {"jobservice.tools", "jobservice.infrastructure", "jobservice.bootstrap"}
DOMAIN_ALLOWED = {"jobservice.domain", "jobservice.codes"}


# ---- reading imports ------------------------------------------------------------------------------------
def module_name(path: Path) -> tuple[str, bool]:
    """`src/jobservice/api/app.py` -> ("jobservice.api.app", False); `.../api/__init__.py` -> ("jobservice.api", True)."""
    parts = path.resolve().relative_to(SRC.parent).with_suffix("").parts
    if parts[-1] == "__init__":
        return ".".join(parts[:-1]), True
    return ".".join(parts), False


def resolve_imports(source: str, module: str, *, is_package: bool = False) -> set[str]:
    """All modules a piece of source code may reach, as full dotted paths.

    * `import a.b`              -> a.b
    * `from a.b import c`       -> a.b and a.b.c   (`c` may be a submodule; we cannot tell without importing)
    * `from ..x import y`       -> resolved against `module`'s package, then as above
    * `from . import y`         -> <package>.y
    Adding `a.b.c` for names that are really functions/classes is harmless: rules only look for forbidden
    module prefixes, so the over-approximation can only make a check stricter, never let a violation through.
    """
    package = module if is_package else module.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative: one dot = the current package, each further dot = one level up
                parts = package.split(".") if package else []
                up = node.level - 1
                if up >= len(parts):
                    raise ValueError(f"{module}: relative import goes above the top-level package")
                base = ".".join(parts[: len(parts) - up])
                if node.module:
                    base = f"{base}.{node.module}"
            else:
                base = node.module or ""
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names if alias.name != "*")
    return found


def imports_of(path: Path) -> set[str]:
    module, is_package = module_name(path)
    return resolve_imports(path.read_text(encoding="utf-8"), module, is_package=is_package)


def matches(module: str, prefixes: Iterable[str]) -> bool:
    """True if `module` is one of `prefixes` or inside one: `urllib.request.urlopen` matches `urllib.request`,
    `urllib.parse` does not; `jobservice.toolsx` does not match `jobservice.tools`."""
    return any(module == p or module.startswith(p + ".") for p in prefixes)


def offending(modules: Iterable[str], prefixes: Iterable[str]) -> list[str]:
    prefixes = set(prefixes)
    return sorted(m for m in modules if matches(m, prefixes))


def own(modules: Iterable[str]) -> set[str]:
    return {m for m in modules if matches(m, {"jobservice"})}


# ---- the rules ------------------------------------------------------------------------------------------
CORE_FILES = sorted(
    p for layer in ("domain", "application", "tools") for p in (SRC / layer).rglob("*.py")
) + [SRC / "codes.py"]
ALL_FILES = sorted(SRC.rglob("*.py"))


@pytest.mark.parametrize("path", CORE_FILES, ids=lambda p: str(p.relative_to(SRC)))
def test_core_has_no_framework_or_database_imports(path):
    bad = offending(imports_of(path), CORE_FORBIDDEN)
    assert not bad, f"{path.name} imports {bad}"


@pytest.mark.parametrize("path", ALL_FILES, ids=lambda p: str(p.relative_to(SRC)))
def test_database_only_in_infrastructure_and_http_only_in_api(path):
    rel = path.relative_to(SRC)
    imports = imports_of(path)
    in_infrastructure = rel.parts[0] == "infrastructure"
    in_http_edge = rel.parts[0] == "api" or rel.name == "server.py"
    if not in_infrastructure:
        bad = offending(imports, DATABASE)
        assert not bad, f"{rel} talks to the database: {bad}"
        bad = offending(imports, HTTP_CLIENT)
        assert not bad, f"{rel} makes outgoing HTTP calls (only infrastructure adapters may): {bad}"
    if not in_http_edge:
        bad = offending(imports, HTTP)
        assert not bad, f"{rel} knows HTTP: {bad}"


def test_no_third_party_runtime_dependency():
    """ADR-0006: the service runs on the standard library only (tests may use pytest/yaml/jsonschema)."""
    allowed = set(sys.stdlib_module_names) | {"jobservice"}
    for path in ALL_FILES:
        outside = {m.split(".")[0] for m in imports_of(path)} - allowed
        assert not outside, f"{path.relative_to(SRC)} imports {outside}"


def test_domain_imports_nothing_from_other_layers():
    for path in (SRC / "domain").rglob("*.py"):
        # "jobservice" itself appears for `from jobservice import codes`; the submodule is checked as jobservice.codes
        bad = sorted(m for m in own(imports_of(path)) if m != "jobservice" and not matches(m, DOMAIN_ALLOWED))
        assert not bad, (path.name, bad)


@pytest.mark.parametrize("path", sorted((SRC / "application").rglob("*.py")), ids=lambda p: p.name)
def test_application_does_not_know_tools_or_infrastructure(path):
    bad = offending(own(imports_of(path)), APPLICATION_FORBIDDEN)
    assert not bad, (path.name, bad)


def test_dispatcher_source_names_no_concrete_tool():
    text = (SRC / "application" / "dispatcher.py").read_text(encoding="utf-8")
    for concrete in ("UnitConverterTool", "TextTransformTool", "convert_unit", "transform_text", "get_weather"):
        assert concrete not in text


@pytest.mark.parametrize("path", sorted((SRC / "api").rglob("*.py")), ids=lambda p: p.name)
def test_api_is_a_thin_layer_over_the_application(path):
    """p4.md item 1: the API only talks to the application layer; it knows no Tool and no SQL."""
    bad = offending(own(imports_of(path)), API_FORBIDDEN)
    assert not bad, (path.name, bad)


# ---- the checker itself: every import form that used to slip through is now caught ----------------------
@pytest.mark.parametrize(
    ("module", "is_package", "source", "expected"),
    [
        # review comment 1: relative imports were dropped (node.level != 0)
        ("jobservice.api.app", False,
         "from ..infrastructure.sqlite_job_repository import SqliteJobRepository",
         "jobservice.infrastructure.sqlite_job_repository"),
        ("jobservice.api.app", False, "from .. import infrastructure", "jobservice.infrastructure"),
        ("jobservice.api", True, "from ..infrastructure import sqlite_job_repository",
         "jobservice.infrastructure.sqlite_job_repository"),
        ("jobservice.api.app", False, "from .dto import job_to_dto", "jobservice.api.dto"),
        # review comment 1: `from jobservice import infrastructure` was recorded only as "jobservice"
        ("jobservice.api.app", False, "from jobservice import infrastructure", "jobservice.infrastructure"),
        # review comment 2: HTTP client through urllib, in all spellings
        ("jobservice.application.dispatcher", False, "from urllib.request import urlopen", "urllib.request"),
        ("jobservice.application.dispatcher", False, "from urllib import request", "urllib.request"),
        ("jobservice.application.dispatcher", False, "import urllib.request", "urllib.request"),
        # imports inside functions count too
        ("jobservice.tools.x", False, "def f():\n    import urllib.request as r", "urllib.request"),
    ],
)
def test_resolve_imports_returns_full_module_paths(module, is_package, source, expected):
    assert expected in resolve_imports(source, module, is_package=is_package)


@pytest.mark.parametrize(
    "source",
    [
        "from ..infrastructure.sqlite_job_repository import SqliteJobRepository",
        "from .. import infrastructure",
        "from jobservice import infrastructure",
        "from jobservice import bootstrap",
        "import jobservice.tools.unit_converter",
    ],
)
def test_api_rule_catches_every_import_form(source):
    imports = resolve_imports(source, "jobservice.api.app")
    assert offending(own(imports), API_FORBIDDEN), source


@pytest.mark.parametrize(
    "source", ["from urllib.request import urlopen", "from urllib import request", "import urllib.request",
               "import http.client", "import requests"],
)
def test_core_rule_catches_http_clients(source):
    imports = resolve_imports(source, "jobservice.application.dispatcher")
    assert offending(imports, CORE_FORBIDDEN), source


@pytest.mark.parametrize("source", ["from urllib.parse import quote", "from urllib import parse", "import urllib.parse"])
def test_urllib_parse_stays_allowed(source):
    imports = resolve_imports(source, "jobservice.application.dispatcher")
    assert not offending(imports, CORE_FORBIDDEN), source


def test_prefix_match_respects_segment_boundaries():
    assert matches("jobservice.tools.unit_converter", {"jobservice.tools"})
    assert not matches("jobservice.toolsx", {"jobservice.tools"})
    assert not matches("urllib.parse", {"urllib.request"})


def test_relative_import_above_top_level_is_an_error():
    with pytest.raises(ValueError):
        resolve_imports("from .... import x", "jobservice.api.app")
