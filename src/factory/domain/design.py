"""What the Architect agent produces, and the deterministic checks on it.

The database design is structured data rendered to DDL here, not SQL written by the model, so
identifiers are validated before they are ever quoted into a statement.
"""

import json
import re
from enum import StrEnum
from typing import Any

from openapi_spec_validator import validate
from pydantic import BaseModel, ConfigDict

from factory.domain.compliance import valid_asgi_target
from factory.domain.dag import longest_path_lengths
from factory.domain.errors import InvalidDocumentError

_IDENT = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
# Every HTTP system is health-checked and scraped; these may serve no listed requirement.
_OPERATIONAL = ("/health", "/metrics")
_METHODS = ("get", "put", "post", "delete", "patch", "options", "head")


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ColumnType(StrEnum):
    UUID = "uuid"
    TEXT = "text"
    INTEGER = "integer"
    BIGINT = "bigint"
    BOOLEAN = "boolean"
    TIMESTAMPTZ = "timestamptz"
    NUMERIC = "numeric"
    JSONB = "jsonb"
    DATE = "date"


class Column(_Out):
    name: str
    type: ColumnType
    nullable: bool
    primary_key: bool
    unique: bool
    # "table.column", or an empty string when this column references nothing.
    references: str


class Index(_Out):
    columns: list[str]
    unique: bool


class Table(_Out):
    name: str
    purpose: str
    columns: list[Column]
    indexes: list[Index]


class Module(_Out):
    name: str
    responsibility: str
    owned_paths: list[str]
    depends_on: list[str]
    # Functional requirement ids this module is responsible for.
    covers: list[str]


class Decision(_Out):
    title: str
    decision: str
    rationale: str
    alternatives_rejected: list[str]


class ArchitectureDraft(_Out):
    title: str
    summary: str
    # A complete OpenAPI 3.1 document as JSON text. Every operation carries an
    # `x-requirements` list naming the requirement ids it serves.
    openapi_json: str
    # Where the generated FastAPI application object will live, as "package.module:attribute"
    # (for example "app.main:app"), or empty if the system has no HTTP API. Verification
    # imports it to compare the real API with the approved one.
    asgi_app: str
    tables: list[Table]
    modules: list[Module]
    decisions: list[Decision]
    constraints: list[str]
    risks: list[str]


def render_ddl(tables: list[Table], *, temporary: bool = False) -> list[str]:
    """Statements that create the tables, foreign keys last so order does not matter."""
    keyword = "CREATE TEMP TABLE" if temporary else "CREATE TABLE"
    creates: list[str] = []
    later: list[str] = []
    for table in tables:
        lines = []
        for c in table.columns:
            line = f'"{c.name}" {c.type.value}'
            if not c.nullable or c.primary_key:
                line += " NOT NULL"
            if c.unique and not c.primary_key:
                line += " UNIQUE"
            lines.append(line)
            if c.references:
                target, column = c.references.split(".")
                later.append(
                    f'ALTER TABLE "{table.name}" ADD FOREIGN KEY ("{c.name}") '
                    f'REFERENCES "{target}" ("{column}")'
                )
        keys = ", ".join(f'"{c.name}"' for c in table.columns if c.primary_key)
        lines.append(f"PRIMARY KEY ({keys})")
        creates.append(f'{keyword} "{table.name}" (\n  ' + ",\n  ".join(lines) + "\n)")
        for n, index in enumerate(table.indexes, 1):
            columns = ", ".join(f'"{c}"' for c in index.columns)
            unique = "UNIQUE " if index.unique else ""
            later.append(
                f'CREATE {unique}INDEX "ix_{table.name}_{n}" ON "{table.name}" ({columns})'
            )
    return [*creates, *later]


def parse_openapi(text: str) -> dict[str, Any]:
    """Parse and validate; raises InvalidDocumentError with a model-readable reason."""
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise InvalidDocumentError(f"openapi_json is not valid JSON: {exc}") from exc
    if not isinstance(document, dict) or not str(document.get("openapi", "")).startswith("3.1"):
        raise InvalidDocumentError("openapi_json must be an OpenAPI 3.1 document")
    try:
        validate(document)
    except Exception as exc:
        raise InvalidDocumentError(f"invalid OpenAPI document: {str(exc)[:500]}") from exc
    return document


def check_design(
    draft: ArchitectureDraft, requirement_ids: set[str], must_ids: set[str]
) -> list[str]:
    """Problems with the design. Empty means fine. Does not touch the database."""
    problems: list[str] = []
    try:
        openapi = parse_openapi(draft.openapi_json)
    except InvalidDocumentError as exc:
        problems.append(str(exc))
        openapi = {}
    problems += _check_operations(openapi, requirement_ids)
    if paths := openapi.get("paths"):
        for required in _OPERATIONAL:
            if "get" not in (paths.get(required) or {}):
                problems.append(f"the API must include GET {required} for monitoring")
    if draft.asgi_app and not valid_asgi_target(draft.asgi_app):
        problems.append(f"asgi_app {draft.asgi_app!r} must look like 'package.module:attribute'")
    if openapi.get("paths") and not draft.asgi_app:
        problems.append("the design has API operations, so asgi_app must name the application")
    problems += _check_tables(draft.tables)
    problems += _check_modules(draft.modules, requirement_ids, must_ids)
    return problems


def _check_operations(openapi: dict[str, Any], requirement_ids: set[str]) -> list[str]:
    problems: list[str] = []
    seen: set[str] = set()
    for path, item in (openapi.get("paths") or {}).items():
        for method in _METHODS:
            operation = item.get(method) if isinstance(item, dict) else None
            if operation is None:
                continue
            label = f"{method.upper()} {path}"
            operation_id = operation.get("operationId")
            if not operation_id:
                problems.append(f"{label} has no operationId")
            elif operation_id in seen:
                problems.append(f"operationId {operation_id!r} is used twice")
            seen.add(str(operation_id))
            refs = operation.get("x-requirements")
            if path in _OPERATIONAL and method == "get" and not refs:
                pass
            elif not isinstance(refs, list) or not refs:
                problems.append(f"{label} has no x-requirements")
            elif unknown := sorted({str(r) for r in refs} - requirement_ids):
                problems.append(f"{label} cites unknown requirements {unknown}")
    return problems


def _check_tables(tables: list[Table]) -> list[str]:
    problems: list[str] = []
    names = [t.name for t in tables]
    if duplicates := sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"duplicate table names {duplicates}")
    columns: dict[str, set[str]] = {}
    for table in tables:
        if not _IDENT.match(table.name):
            problems.append(f"table name {table.name!r} must match {_IDENT.pattern}")
        own = [c.name for c in table.columns]
        columns[table.name] = set(own)
        if not table.columns:
            problems.append(f"table {table.name} has no columns")
        if len(own) != len(set(own)):
            problems.append(f"table {table.name} repeats a column name")
        if not any(c.primary_key for c in table.columns):
            problems.append(f"table {table.name} has no primary key")
        problems += [
            f"column name {n!r} in {table.name} must match {_IDENT.pattern}"
            for n in own
            if not _IDENT.match(n)
        ]
        for index in table.indexes:
            if not index.columns or set(index.columns) - set(own):
                problems.append(f"an index on {table.name} names unknown columns {index.columns}")
    for table in tables:
        for c in table.columns:
            if not c.references:
                continue
            target, _, column = c.references.partition(".")
            if column not in columns.get(target, set()):
                problems.append(f"{table.name}.{c.name} references unknown {c.references!r}")
    return problems


def _check_modules(
    modules: list[Module], requirement_ids: set[str], must_ids: set[str]
) -> list[str]:
    problems: list[str] = []
    if not modules:
        return ["there are no modules"]
    names = [m.name for m in modules]
    if duplicates := sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"duplicate module names {duplicates}")
    covered: set[str] = set()
    for m in modules:
        if not m.owned_paths:
            problems.append(f"module {m.name} owns no paths")
        if unknown := sorted(set(m.covers) - requirement_ids):
            problems.append(f"module {m.name} covers unknown requirements {unknown}")
        covered.update(m.covers)
        for p in m.owned_paths:
            if p.startswith(("/", "\\")) or ".." in p.replace("\\", "/").split("/") or ":" in p:
                problems.append(f"module {m.name} path {p!r} must be relative and inside the repo")
    if uncovered := sorted(must_ids - covered):
        problems.append(f"must-have requirements no module covers: {uncovered}")

    for i, a in enumerate(modules):
        for b in modules[i + 1 :]:
            for pa in a.owned_paths:
                for pb in b.owned_paths:
                    if _overlaps(pa, pb):
                        problems.append(f"modules {a.name} and {b.name} both own {pa!r}/{pb!r}")
    try:
        longest_path_lengths({m.name: m.depends_on for m in modules})
    except InvalidDocumentError as exc:
        problems.append(str(exc))
    return problems


def _overlaps(a: str, b: str) -> bool:
    a, b = a.strip("/") + "/", b.strip("/") + "/"
    return a.startswith(b) or b.startswith(a)


def to_architecture_content(draft: ArchitectureDraft) -> dict[str, Any]:
    return {
        "title": draft.title,
        "sections": {
            "summary": draft.summary,
            "openapi": json.loads(draft.openapi_json),
            "asgi_app": draft.asgi_app,
            "tables": [t.model_dump(mode="json") for t in draft.tables],
            "ddl": render_ddl(draft.tables),
            "modules": [m.model_dump(mode="json") for m in draft.modules],
            "decisions": [d.model_dump(mode="json") for d in draft.decisions],
            "constraints": draft.constraints,
            "risks": draft.risks,
        },
    }
