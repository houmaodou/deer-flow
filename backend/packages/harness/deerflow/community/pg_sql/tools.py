"""PostgreSQL tools - give the agent business/data SQL access to the deployment DB.

Three tools share one deployment-configured DSN (tool config ``dsn`` or the
``DATABASE_URL`` environment variable). The model can run SQL; it can never read
the connection string, and the read-only tool is enforced by the server
(``default_transaction_read_only``) rather than by the prompt.

Safety model:
  * ``sql_query`` opens a READ ONLY transaction; any write fails at the server.
  * ``sql_execute`` runs a single statement in one transaction and refuses
    database/role/privilege-level changes plus DROP/TRUNCATE unless the operator
    explicitly sets ``allow_destructive: true``.
  * Both reject multi-statement input, so one call cannot chain side effects.
"""

import json
import logging
import os
import re
from typing import Any

from langchain.tools import tool

from deerflow.config import get_app_config

logger = logging.getLogger(__name__)

DEFAULT_MAX_ROWS = 200
DEFAULT_MAX_ROWS_CAP = 1000
DEFAULT_STATEMENT_TIMEOUT_MS = 15000
DEFAULT_QUERY_TIMEOUT_MS = 30000

READ_KEYWORDS = {"select", "with", "show", "explain", "table", "values"}
DENIED_ALWAYS = {
    r"\bdrop\s+database\b": "DROP DATABASE",
    r"\bdrop\s+schema\b": "DROP SCHEMA",
    r"\bdrop\s+role\b": "DROP ROLE",
    r"\bdrop\s+user\b": "DROP USER",
    r"\bcreate\s+role\b": "CREATE ROLE",
    r"\bcreate\s+user\b": "CREATE USER",
    r"\balter\s+role\b": "ALTER ROLE",
    r"\balter\s+user\b": "ALTER USER",
    r"\balter\s+system\b": "ALTER SYSTEM",
    r"\bgrant\b": "GRANT",
    r"\brevoke\b": "REVOKE",
    r"\bcopy\b.*\bfrom\s+program\b": "COPY ... FROM PROGRAM",
    r"\bpg_read_(file|binary_file)\b": "pg_read_file",
    r"\blo_import\b": "lo_import",
    r"\bdblink\b": "dblink",
    r"\bcreate\s+extension\b": "CREATE EXTENSION",
}
DENIED_UNLESS_DESTRUCTIVE = {
    r"\btruncate\b": "TRUNCATE",
    r"\bdrop\s+table\b": "DROP TABLE",
    r"\bdrop\s+index\b": "DROP INDEX",
    r"\bdrop\s+view\b": "DROP VIEW",
    r"\bdrop\s+function\b": "DROP FUNCTION",
    r"\bdrop\s+trigger\b": "DROP TRIGGER",
    r"\bdrop\s+policy\b": "DROP POLICY",
    r"\bdrop\s+column\b": "DROP COLUMN",
    r"\bdelete\s+from\b": "DELETE FROM",
}
DSN_SECRET = re.compile(r"://[^:/@\s]+:[^@/\s]*@")


class SqlToolError(RuntimeError):
    """Raised for a rejected or failed SQL call; message is model-safe."""


def _scrub(text: str) -> str:
    return DSN_SECRET.sub("://***:***@", text)


def _tool_config() -> dict[str, Any]:
    config = get_app_config().get_tool_config("sql_query")
    extra = getattr(config, "model_extra", None)
    return extra if isinstance(extra, dict) else {}


def _resolve_dsn() -> str:
    extra = _tool_config()
    dsn = extra.get("dsn") or ""
    if not isinstance(dsn, str):
        dsn = ""
    dsn = dsn.strip()
    if not dsn:
        dsn = (os.environ.get("DATABASE_URL") or "").strip()
    return dsn


def _setting(name: str, default: Any) -> Any:
    value = _tool_config().get(name)
    return default if value is None else value


def _search_path() -> str:
    raw = _setting("search_path", "public")
    if not isinstance(raw, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*(,\s*[A-Za-z_][A-Za-z_0-9]*)*", raw):
        return "public"
    return raw.replace(" ", "")


def _ms_setting(name: str, default: int) -> int:
    try:
        value = int(_setting(name, default))
    except (TypeError, ValueError, OverflowError):
        return default
    return value if 100 <= value <= 600000 else default


def _single_statement(sql: str) -> str:
    text = (sql or "").strip()
    if not text:
        raise SqlToolError("Empty SQL statement.")
    body = text[:-1] if text.endswith(";") else text
    if ";" in body:
        raise SqlToolError("Only one SQL statement per call; remove the extra ';' separated statement.")
    if not body.strip():
        raise SqlToolError("Empty SQL statement.")
    return body


def _first_keyword(sql: str) -> str:
    match = re.match(r"\s*(?:/\*.*?\*/\s*)*([A-Za-z]+)", sql, re.S)
    return match.group(1).lower() if match else ""


def _bind(statement: str, params: list[Any] | None) -> tuple[str, list[Any] | None]:
    """Translate $1..$n placeholders to the driver's %s form.

    Values are bound client-side, so literal percent signs in the statement are
    escaped first; placeholders are documented as $1, $2, ... only.
    """
    if not params:
        return statement, None
    escaped = statement.replace("%", "%%")
    order: list[int] = []

    def swap(match: re.Match[str]) -> str:
        index = int(match.group(1))
        if index < 1 or index > len(params):
            raise SqlToolError(f"Placeholder ${index} has no matching value in params ({len(params)} given).")
        order.append(index)
        return "%s"

    bound = re.sub(r"\$(\d+)", swap, escaped)
    return bound, [params[i - 1] for i in order]


def _reject(sql: str, *, destructive_allowed: bool) -> None:
    lowered = sql.lower()
    for pattern, label in DENIED_ALWAYS.items():
        if re.search(pattern, lowered):
            raise SqlToolError(f"Statement rejected: {label} is not allowed by policy.")
    if destructive_allowed:
        return
    for pattern, label in DENIED_UNLESS_DESTRUCTIVE.items():
        if re.search(pattern, lowered):
            raise SqlToolError(f"Statement rejected: {label} needs allow_destructive: true in the tool config.")


def _connect(*, readonly: bool):
    try:
        import psycopg
    except ImportError:  # pragma: no cover - deployment dependency
        raise SqlToolError("psycopg is not installed in this environment.") from None
    dsn = _resolve_dsn()
    if not dsn:
        raise SqlToolError("No SQL database configured: set tools.sql_query.dsn or DATABASE_URL.")
    options = "-c default_transaction_read_only=on" if readonly else None
    kwargs: dict[str, Any] = {
        "connect_timeout": 5,
        "autocommit": False,
        "application_name": "deerflow-sql-tool",
    }
    if options:
        kwargs["options"] = options
    try:
        conn = psycopg.connect(dsn, **kwargs)
    except psycopg.Error as exc:
        raise SqlToolError(f"Database connection failed: {type(exc).__name__}: {_scrub(str(exc))}") from None
    return conn


def _encode(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(bytes(value))} bytes>"
    return str(value)


def _rows_payload(cursor, max_rows: int) -> str:
    columns = [d.name for d in (cursor.description or [])]
    fetched = cursor.fetchmany(max_rows + 1)
    truncated = len(fetched) > max_rows
    rows = [[_encode(v) for v in row] for row in fetched[:max_rows]]
    payload = {
        "columns": columns,
        "row_count": len(rows),
        "truncated": truncated,
        "rows": rows,
    }
    return json.dumps(payload, ensure_ascii=False, default=str)


@tool("sql_query", parse_docstring=True)
def sql_query_tool(sql: str, params: list[Any] | None = None, max_rows: int | None = None) -> str:
    """Run one read-only SQL statement against the deployment PostgreSQL database.

    Use this for business questions that need data: aggregations, joins,
    reporting, sanity checks. The transaction is READ ONLY, so any write fails at
    the server. Discover the schema first with sql_schema.

    Args:
        sql: A single SELECT/WITH/SHOW/EXPLAIN statement. Use $1, $2 placeholders
            and pass values in params instead of pasting literals.
        params: Positional parameter values matching $1, $2, ...
        max_rows: Rows to return (default 200, capped by the deployment config).
    """
    try:
        statement = _single_statement(sql)
        if _first_keyword(statement) not in READ_KEYWORDS:
            raise SqlToolError("sql_query only runs read-only statements (SELECT/WITH/SHOW/EXPLAIN/TABLE/VALUES); use sql_execute for writes.")
        _reject(statement, destructive_allowed=False)
        bound, args = _bind(statement, params)
        cap = int(_setting("max_rows_cap", DEFAULT_MAX_ROWS_CAP) or DEFAULT_MAX_ROWS_CAP)
        limit = DEFAULT_MAX_ROWS if max_rows is None else int(max_rows)
        limit = max(1, min(limit, cap))
        timeout = _ms_setting("query_timeout_ms", DEFAULT_QUERY_TIMEOUT_MS)
        conn = _connect(readonly=True)
        try:
            with conn:
                conn.execute(f"SET LOCAL statement_timeout = {int(timeout)}")
                conn.execute(f"SET LOCAL search_path TO {_search_path()}, pg_catalog")
                with conn.cursor() as cur:
                    cur.execute(bound, args)
                    if cur.description is None:
                        return json.dumps({"columns": [], "row_count": 0, "truncated": False, "rows": []})
                    return _rows_payload(cur, limit)
        finally:
            conn.close()
    except SqlToolError as exc:
        return f"SQL error: {exc}"
    except Exception as exc:  # pragma: no cover - driver/runtime errors
        return f"SQL error: {type(exc).__name__}: {_scrub(str(exc))}"


@tool("sql_execute", parse_docstring=True)
def sql_execute_tool(sql: str, params: list[Any] | None = None) -> str:
    """Run one writing SQL statement against the deployment PostgreSQL database.

    Use this to create tables or change data for business records (INSERT,
    UPDATE, CREATE TABLE/INDEX, ALTER TABLE ... ADD COLUMN). The statement runs in
    a single transaction and is committed only on success. Destructive statements
    (DROP, TRUNCATE, DELETE) stay blocked unless the operator enabled them.

    Args:
        sql: One statement. Use $1, $2 placeholders with params for values.
        params: Positional parameter values matching $1, $2, ...
    """
    try:
        statement = _single_statement(sql)
        keyword = _first_keyword(statement)
        if keyword in READ_KEYWORDS:
            raise SqlToolError("This statement only reads; use sql_query so it runs in a read-only transaction.")
        if not keyword:
            raise SqlToolError("Statement does not start with a SQL keyword.")
        destructive_allowed = bool(_setting("allow_destructive", False))
        _reject(statement, destructive_allowed=destructive_allowed)
        bound, args = _bind(statement, params)
        timeout = _ms_setting("statement_timeout_ms", DEFAULT_STATEMENT_TIMEOUT_MS)
        conn = _connect(readonly=False)
        try:
            with conn:
                conn.execute(f"SET LOCAL statement_timeout = {int(timeout)}")
                conn.execute(f"SET LOCAL search_path TO {_search_path()}, pg_catalog")
                with conn.cursor() as cur:
                    cur.execute(bound, args)
                    affected = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
                    returned: list[Any] = []
                    if cur.description is not None:
                        returned = [[_encode(v) for v in row] for row in cur.fetchmany(50)]
                        columns = [d.name for d in cur.description]
                    else:
                        columns = []
            logger.info("sql_execute committed (%s, affected=%s)", keyword, affected)
            return json.dumps(
                {"committed": True, "affected_rows": affected, "columns": columns, "rows": returned},
                ensure_ascii=False,
                default=str,
            )
        finally:
            conn.close()
    except SqlToolError as exc:
        return f"SQL error: {exc}"
    except Exception as exc:  # pragma: no cover - driver/runtime errors
        return f"SQL error: {type(exc).__name__}: {_scrub(str(exc))}"


@tool("sql_schema", parse_docstring=True)
def sql_schema_tool(schema_name: str | None = None, table_name: str | None = None) -> str:
    """Inspect the deployment PostgreSQL schema before writing SQL.

    Without arguments it lists schemas and their tables. With ``schema`` it lists
    that schema's tables with row estimates and column counts. With ``schema_name``
    and ``table_name`` it returns the columns, types, nullability and defaults.

    Args:
        schema_name: Schema name, for example "public" or a business schema.
        table_name: Table name inside that schema; requires schema_name.
    """
    try:
        conn = _connect(readonly=True)
        try:
            with conn:
                conn.execute("SET LOCAL statement_timeout = 8000")
                with conn.cursor() as cur:
                    if table_name and not schema_name:
                        raise SqlToolError("Pass schema together with table.")
                    if table_name:
                        cur.execute(
                            "SELECT column_name, data_type, is_nullable, column_default, "
                            "character_maximum_length, numeric_precision, numeric_scale "
                            "FROM information_schema.columns WHERE table_schema = %s AND table_name = %s "
                            "ORDER BY ordinal_position",
                            (schema_name, table_name),
                        )
                        rows = cur.fetchall()
                        if not rows:
                            raise SqlToolError(f"Table {schema_name}.{table_name} not found.")
                        columns = ["column", "type", "nullable", "default", "max_length", "precision", "scale"]
                        return json.dumps(
                            {"schema": schema_name, "table": table_name, "columns": columns, "rows": [[_encode(v) for v in r] for r in rows]},
                            ensure_ascii=False,
                            default=str,
                        )
                    if schema_name:
                        cur.execute(
                            "SELECT c.relname, c.reltuples::bigint, "
                            "(SELECT count(*) FROM information_schema.columns col "
                            " WHERE col.table_schema = %s AND col.table_name = c.relname) "
                            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                            "WHERE n.nspname = %s AND c.relkind IN ('r','p','v','m') ORDER BY 1",
                            (schema_name, schema_name),
                        )
                        rows = cur.fetchall()
                        return json.dumps(
                            {"schema": schema_name, "columns": ["table", "estimated_rows", "columns"], "rows": [[_encode(v) for v in r] for r in rows]},
                            ensure_ascii=False,
                            default=str,
                        )
                    cur.execute(
                        "SELECT n.nspname, count(*) FILTER (WHERE c.relkind IN ('r','p')) AS tables, "
                        "count(*) FILTER (WHERE c.relkind = 'v') AS views "
                        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_%%' "
                        "GROUP BY n.nspname ORDER BY n.nspname"
                    )
                    rows = cur.fetchall()
                    return json.dumps(
                        {"columns": ["schema", "tables", "views"], "rows": [[_encode(v) for v in r] for r in rows]},
                        ensure_ascii=False,
                        default=str,
                    )
        finally:
            conn.close()
    except SqlToolError as exc:
        return f"SQL error: {exc}"
    except Exception as exc:  # pragma: no cover - driver/runtime errors
        return f"SQL error: {type(exc).__name__}: {_scrub(str(exc))}"
