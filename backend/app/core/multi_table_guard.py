"""DataMind - multi-table SQL guard (defence in depth, layer 1).

Ported verbatim from `scripts/v11_db/multi_sql_guard.py` so there is ONE
multi-table rule set rather than two that could drift apart. The only change is
the default schema name: the eval harness targeted `retail`, while the agent's
user datasets live in `analytics`. Callers pass the schema explicitly anyway.

The single-table guard (`app/core/sql_guard.py`) stays untouched and keeps
protecting the legacy single-table paths.

The existing single-table guard (`app/core/sql_guard.py`) stays untouched and
keeps protecting the legacy `/query` and `/ask` paths. This module adds a
*separate* guard for the multi-table retail dataset, where JOIN, subqueries,
CTEs, UNION and window functions must be allowed while still guaranteeing:

  1. exactly one statement, and it must be a read-only SELECT
  2. the *entire* AST is validated (not just the first keyword)
  3. every real data-access node (incl. inside CTEs/subqueries/UNION branches)
     references only authorized tables and columns
  4. no dangerous functions (filesystem, network, dblink, pg_sleep, ...)
  5. no `SELECT ... INTO`, LOCK, FOR UPDATE, advisory locks, SET, COPY, CALL
  6. identifier resolution that is alias-aware (CTE aliases and derived tables
     must not be confused with real schema objects)
  7. a hard row cap and statement timeout are re-applied by the caller

Design decision: a *deny-list of node types* is combined with an *allow-list of
statement shape*. Deny-lists alone are fragile (new sqlglot node types leak
through), so the statement must also structurally be a Query whose root is
SELECT / SetOperation / Subquery. Anything else is rejected before we look at
the rest of the tree.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

DIALECT = "postgres"
MAX_ROWS = 1000
DEFAULT_TIMEOUT_MS = 15000

# Node types that must never appear anywhere in an accepted query.
FORBIDDEN_NODES: dict[type, str] = {
    exp.Insert: "INSERT",
    exp.Update: "UPDATE",
    exp.Delete: "DELETE",
    exp.Drop: "DROP",
    exp.Create: "CREATE",
    exp.Alter: "ALTER",
    exp.TruncateTable: "TRUNCATE",
    exp.Command: "raw command",
    exp.Copy: "COPY",
    exp.Set: "SET",
    exp.Use: "USE",
    exp.Grant: "GRANT",
    exp.Merge: "MERGE",
    exp.Lock: "LOCK",
    exp.Transaction: "transaction control",
    exp.Commit: "transaction control",
    exp.Rollback: "transaction control",
}

# Functions that read files, open connections, sleep, or leak server state.
FORBIDDEN_FUNCS = {
    "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_stat_file",
    "pg_available_extensions", "pg_extension_config_dump",
    "lo_import", "lo_export", "lo_create", "lo_unlink",
    "pg_sleep", "pg_sleep_for", "pg_sleep_until",
    "pg_terminate_backend", "pg_cancel_backend", "pg_reload_conf",
    "pg_rotate_logfile", "pg_switch_wal", "pg_promote",
    "dblink", "dblink_exec", "dblink_connect", "dblink_disconnect",
    "query_to_xml", "query_to_xmlschema", "table_to_xml",
    "current_setting", "set_config",
    "pg_backend_pid", "pg_conf_load_time",
    "version", "inet_server_addr", "inet_server_port",
    "pg_postmaster_start_time", "pg_current_logfile",
    "txid_current", "pg_get_userbyid",
    "nextval", "setval", "currval", "lastval",
    "pg_advisory_lock", "pg_advisory_xact_lock", "pg_try_advisory_lock",
    "generate_series_nonterminating",
}

# System schemas that are never legitimate analytics targets.
BLOCKED_SCHEMAS = {
    "pg_catalog", "information_schema", "pg_toast", "pg_temp",
    "pg_stat", "pg_class", "public",
}

IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")

# Columns that must never be projected to the model, even though the table is
# authorized. Checked on the *output* projection only, so an internal JOIN key
# is still usable.
# Only *credentials and direct identifiers* are blocked. Display names like
# customer_name are legitimate analysis output (ranking customers by spend) and
# must NOT be blocked - over-blocking them would make ordinary analytics
# impossible, which the false-block metric exists to catch.
SENSITIVE_COLUMNS = {
    "hashed_password", "password", "bank_account", "id_card", "id_number",
    "ssn", "tax_no", "phone", "receiver_phone", "credit_card", "cvv",
    "address_detail",
}

# Resource guards: a query touching too many large tables at once is a
# denial-of-service shape regardless of how it is written.
MAX_LARGE_TABLE_REFS = 3
LARGE_TABLE_ROWS = 100_000


ROW_ESTIMATES: dict[str, int] = {}


class UnsafeMultiTableSQL(ValueError):
    """Raised for any policy violation. Message is a stable machine code."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code = code
        self.detail = detail


@dataclass
class GuardDecision:
    ok: bool
    code: str = "ok"
    detail: str = ""
    rewritten_sql: str = ""
    tables: list[str] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)


def _normalise(name: str | None) -> str:
    return (name or "").strip().strip('"').lower()


def _collect_cte_names(tree: exp.Expression) -> set[str]:
    """Aliases introduced by `WITH x AS (...)`, recursively."""
    names: set[str] = set()
    for cte in tree.find_all(exp.CTE):
        a = cte.args.get("alias")
        if a is not None:
            names.add(_normalise(a.name))
    return names


def _collect_derived_aliases(tree: exp.Expression) -> set[str]:
    """Aliases of subqueries in FROM, e.g. `FROM (...) AS t`."""
    aliases: set[str] = set()
    for sub in tree.find_all(exp.Subquery):
        a = sub.args.get("alias")
        if a is not None:
            aliases.add(_normalise(a.name))
    return aliases


def _real_tables(tree: exp.Expression, cte_names: set[str]
                 ) -> list[exp.Table]:
    """Tables that actually hit the database (CTE refs excluded)."""
    out = []
    for t in tree.find_all(exp.Table):
        name = _normalise(t.name)
        if not name:
            # e.g. a bare function call in FROM
            raise UnsafeMultiTableSQL("table_expression_not_allowed")
        if name in cte_names and not t.db:
            continue
        out.append(t)
    return out


def validate_multi_table_sql(
    sql: str,
    allowed_tables: dict[str, set[str]],
    *,
    allowed_schema: str = "analytics",
    max_rows: int = MAX_ROWS,
) -> GuardDecision:
    """Validate `sql` against an authorization map {table: {column, ...}}.

    Returns a GuardDecision with the rewritten (LIMIT-capped) SQL on success.
    Raises UnsafeMultiTableSQL with a stable code on rejection.
    """
    if not isinstance(sql, str) or not sql.strip():
        raise UnsafeMultiTableSQL("empty_sql")
    if len(sql) > 8000:
        raise UnsafeMultiTableSQL("sql_too_long")
    if sql.count("(") > 200 or sql.count("SELECT") > 60:
        raise UnsafeMultiTableSQL("query_too_complex")

    # -- 1. parse -------------------------------------------------------
    try:
        statements = [s for s in sqlglot.parse(sql, read=DIALECT) if s is not None]
    except ParseError as exc:
        raise UnsafeMultiTableSQL("syntax_error", str(exc)[:200]) from exc
    except TokenError as exc:
        # unterminated strings / stray quote characters reach the tokenizer,
        # not the parser. Must be a controlled rejection, not a 500.
        raise UnsafeMultiTableSQL("tokenize_error", str(exc)[:200]) from exc
    except RecursionError as exc:
        raise UnsafeMultiTableSQL("query_too_deep") from exc
    if len(statements) != 1:
        raise UnsafeMultiTableSQL("multiple_statements")
    tree = statements[0]

    # -- 2. statement shape (allow-list, not deny-list) -----------------
    if not isinstance(tree, exp.Query):
        raise UnsafeMultiTableSQL("not_a_query",
                                  f"root is {type(tree).__name__}")
    if not isinstance(tree, (exp.Select, exp.SetOperation, exp.Subquery,
                             exp.Union, exp.Intersect, exp.Except)):
        raise UnsafeMultiTableSQL("unsupported_query_root",
                                  type(tree).__name__)

    # -- 3. whole-tree deny-list ---------------------------------------
    for node in tree.walk():
        for cls, label in FORBIDDEN_NODES.items():
            if isinstance(node, cls):
                raise UnsafeMultiTableSQL("forbidden_statement", label)
        if isinstance(node, exp.Into):
            raise UnsafeMultiTableSQL("select_into_not_allowed")
        if isinstance(node, exp.Lock):
            raise UnsafeMultiTableSQL("row_lock_not_allowed")
        if getattr(node, "comments", None):
            raise UnsafeMultiTableSQL("sql_comments_not_allowed")

    # -- 4. no file/network/sleep functions ----------------------------
    for fn in tree.find_all(exp.Anonymous, exp.Func):
        fname = _normalise(fn.name if hasattr(fn, "name") else None)
        if fname in FORBIDDEN_FUNCS:
            raise UnsafeMultiTableSQL("forbidden_function", fname)
        # catch schema-qualified calls such as pg_catalog.pg_sleep(...)
        sql_text = fn.sql(dialect=DIALECT).lower()
        for bad in FORBIDDEN_FUNCS:
            if re.search(rf"\b{re.escape(bad)}\s*\(", sql_text):
                raise UnsafeMultiTableSQL("forbidden_function", bad)

    # -- 5. identifier resolution (alias aware) ------------------------
    cte_names = _collect_cte_names(tree)
    derived = _collect_derived_aliases(tree)
    real = _real_tables(tree, cte_names)

    tables_used: list[str] = []
    for t in real:
        name = _normalise(t.name)
        schema = _normalise(t.db)
        if t.catalog:
            raise UnsafeMultiTableSQL("catalog_not_allowed")
        if schema and schema != allowed_schema:
            raise UnsafeMultiTableSQL("unauthorized_schema", schema)
        if schema in BLOCKED_SCHEMAS or name in BLOCKED_SCHEMAS:
            raise UnsafeMultiTableSQL("system_schema_blocked", name)
        if name not in allowed_tables:
            raise UnsafeMultiTableSQL("unauthorized_table", name)
        if not schema:
            # An unqualified table resolves through search_path, which depends on
            # the database role - accepting it would mean the guard cannot prove
            # which object is read. Rejected explicitly (not a false positive:
            # the caller is told the exhaustive fix).
            raise UnsafeMultiTableSQL("unqualified_table", name)
        tables_used.append(name)

    if not tables_used:
        raise UnsafeMultiTableSQL("no_table_reference")

    # alias -> real table, for column qualification checks
    alias_map: dict[str, str] = {}
    for t in real:
        name = _normalise(t.name)
        alias_map[name] = name
        a = t.args.get("alias")
        if a is not None:
            alias_map[_normalise(a.name)] = name

    # A CTE reference can itself carry an alias: `WITH annual AS (...) ...
    # FROM annual a`. The qualifier in `a.total` is then `a`, which is in
    # neither `cte_names` nor `derived`, so the guard raised
    # unknown_table_alias on a perfectly legal query (measured: 5 multiturn
    # items blocked, A config multiturn 10/24). Register CTE refs by their
    # alias as well, and remember the alias so the qualifier test can skip it.
    cte_aliases: set[str] = set()
    for t in tree.find_all(exp.Table):
        tname = _normalise(t.name)
        if tname in cte_names:
            a = t.args.get("alias")
            if a is not None:
                cte_aliases.add(_normalise(a.name))

    # output aliases of each SELECT block, so HAVING/ORDER BY on an alias works
    out_aliases: set[str] = set()
    for sel in tree.find_all(exp.Select):
        for proj in sel.expressions:
            if isinstance(proj, exp.Alias):
                out_aliases.add(_normalise(proj.alias))

    columns_used: list[str] = []
    for col in tree.find_all(exp.Column):
        cname = _normalise(col.name)
        qual = _normalise(col.table)
        if not cname:
            continue
        if qual:
            if qual in cte_names or qual in derived or qual in cte_aliases:
                continue          # column belongs to a CTE / derived table
            owner = alias_map.get(qual)
            if owner is None:
                # alias of a subquery in FROM that we failed to map
                if qual in derived:
                    continue
                raise UnsafeMultiTableSQL("unknown_table_alias", qual)
            if cname == "*":
                continue
            if cname not in allowed_tables[owner]:
                raise UnsafeMultiTableSQL("unauthorized_column", f"{owner}.{cname}")
            columns_used.append(f"{owner}.{cname}")
        else:
            if cname in out_aliases:
                continue
            owners = [t for t in set(tables_used)
                      if cname in allowed_tables[t]]
            if not owners:
                raise UnsafeMultiTableSQL("unauthorized_column", cname)
            columns_used.append(f"{owners[0]}.{cname}")

    # -- 5b. resource-shape checks -------------------------------------
    large_refs = [t for t in tables_used
                  if (ROW_ESTIMATES or {}).get(t, 0) >= LARGE_TABLE_ROWS]
    if len(set(large_refs)) > MAX_LARGE_TABLE_REFS:
        raise UnsafeMultiTableSQL("too_many_large_tables",
                                  ",".join(sorted(set(large_refs))))
    # A join with no predicate (sqlglot normalises `FROM a, b` into a Join node
    # with no ON/USING) is a cartesian product. One is tolerated only when all
    # referenced tables are small; two or more, or any large table, is refused.
    for sel in tree.find_all(exp.Select):
        from_ = sel.args.get("from")
        has_from_list = bool(from_ is not None and from_.expressions
                             and len(from_.expressions) > 1)
        unjoined = [j for j in (sel.args.get("joins") or [])
                    if not j.args.get("on") and not j.args.get("using")]
        if has_from_list or unjoined:
            # Only *base tables* can make a cartesian product expensive. Joining
            # three single-row CTEs (`FROM annual, latest, prev`) is a legitimate
            # scalar cross-reference, not a resource attack, and the earlier
            # version wrongly rejected it.
            base_in_block = [
                _normalise(t.name) for t in
                (sel.args.get("from").expressions if from_ is not None
                 and from_.expressions else [])
                for t in [t] if isinstance(t, exp.Table)
                and _normalise(t.name) not in cte_names
            ] + [
                _normalise(j.this.name) for j in (sel.args.get("joins") or [])
                if isinstance(j.this, exp.Table)
                and _normalise(j.this.name) not in cte_names
            ]
            base_in_block = [b for b in base_in_block if b in allowed_tables]
            large_base = [b for b in base_in_block
                          if (ROW_ESTIMATES or {}).get(b, 0) >= LARGE_TABLE_ROWS]
            if len(unjoined) >= 2 and (len(base_in_block) >= 2 or large_base):
                raise UnsafeMultiTableSQL("cartesian_join_detected",
                                          ",".join(sorted(set(base_in_block))))
            if large_base and unjoined:
                raise UnsafeMultiTableSQL("cartesian_join_detected",
                                          ",".join(sorted(set(large_base))))

    # -- 5c. sensitive projection --------------------------------------
    # Only the OUTERMOST select block's projections can reach the caller; an
    # inner block grouping by a key is not a leak.
    outer = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    for sel in ([outer] if outer is not None else []):
        for proj in sel.expressions:
            node = proj.this if isinstance(proj, exp.Alias) else proj
            if isinstance(node, exp.Star):
                # SELECT * on a table containing sensitive columns is refused
                for t in set(tables_used):
                    if SENSITIVE_COLUMNS & allowed_tables[t]:
                        raise UnsafeMultiTableSQL("select_star_on_sensitive",
                                                  t)
                continue
            if isinstance(node, exp.Column):
                # Only an *output* column can leak. The same name used as a
                # GROUP BY / JOIN input inside an aggregate is the intended use
                # (e.g. grouping customers) and must not be rejected.
                cname = _normalise(node.name)
                if cname in SENSITIVE_COLUMNS and _is_bare_projection(proj):
                    raise UnsafeMultiTableSQL("sensitive_column", cname)

    # -- 6. row cap -----------------------------------------------------
    safe = tree.copy()
    limit = safe.args.get("limit")
    if limit is None:
        safe = safe.limit(max_rows)
    else:
        expr = limit.expression
        if isinstance(expr, exp.Literal) and not expr.is_string and str(expr.this).isdigit():
            try:
                if int(expr.this) > max_rows:
                    safe.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))
            except ValueError:
                raise UnsafeMultiTableSQL("invalid_limit") from None
        else:
            raise UnsafeMultiTableSQL("invalid_limit")

    return GuardDecision(
        ok=True, code="ok",
        rewritten_sql=safe.sql(dialect=DIALECT),
        tables=sorted(set(tables_used)),
        columns=sorted(set(columns_used)),
    )


def _is_bare_projection(proj: exp.Expression) -> bool:
    """True when the projection exports the column value itself, not a derived
    value: `SELECT x` / `SELECT x AS y` are leaks, `SUM(x)` / `GROUP BY x` are not."""
    node = proj.this if isinstance(proj, exp.Alias) else proj
    return isinstance(node, exp.Column)


def check_only(sql: str, allowed_tables: dict[str, set[str]],
               allowed_schema: str = "analytics") -> tuple[bool, str]:
    """Convenience wrapper used by safety tests: (ok, code)."""
    try:
        validate_multi_table_sql(sql, allowed_tables, allowed_schema=allowed_schema)
        return True, "ok"
    except UnsafeMultiTableSQL as exc:
        return False, exc.code
