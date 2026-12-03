"""Shared AST inspection helpers used by both rules and the auto-fixer."""

from __future__ import annotations

from dataclasses import dataclass

from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope

from bqguard.models import MetadataCatalog, Severity, TableMetadata, normalize_table_name

_LIKELY_PARTITION_HINTS = (
    "_date",
    "_dt",
    "_at",
    "_ts",
    "_timestamp",
    "timestamp",
    "event_date",
    "created_date",
    "order_date",
    "partition_date",
    "date",
    "dt",
)


@dataclass(frozen=True)
class ColumnRole:
    """Metadata classification for a column referenced inside a filter predicate."""

    table_label: str | None
    meta: TableMetadata | None
    is_partition: bool
    is_cluster: bool
    severity_override: Severity | None


def resolve_column_table(
    col: exp.Column,
    alias_map: dict[str, str],
    physical_tables: list[str],
) -> str | None:
    """Resolve a column AST node to its underlying physical table name."""
    if col.table:
        tbl_ref = col.table.lower()
        if tbl_ref in alias_map:
            return alias_map[tbl_ref]
    if len(physical_tables) == 1:
        return physical_tables[0]
    return None


def is_likely_partition_name(col_name: str) -> bool:
    """Heuristic check for date/timestamp column names when metadata is unavailable."""
    low = col_name.lower()
    return low in _LIKELY_PARTITION_HINTS or any(low.endswith(h) for h in _LIKELY_PARTITION_HINTS)


def iter_predicate_roots(
    select: exp.Select,
    include_join_on: bool = True,
) -> list[exp.Expression]:
    """Return WHERE and (optionally) JOIN ON clause AST roots for a SELECT."""
    roots: list[exp.Expression] = []
    where = select.args.get("where")
    if where is not None:
        roots.append(where)
    if include_join_on:
        for join in select.args.get("joins") or []:
            on_clause = join.args.get("on")
            if on_clause is not None:
                roots.append(on_clause)
    return roots


def classify_filter_column(
    col: exp.Column,
    alias_map: dict[str, str],
    physical_tables: list[str],
    catalog: MetadataCatalog,
    min_gb: float,
) -> ColumnRole | None:
    """Determine if a filtered column is an eligible partition/cluster key to check or fix."""
    col_name = col.name
    if not col_name:
        return None

    resolved_tbl = resolve_column_table(col, alias_map, physical_tables)
    meta = catalog.lookup(resolved_tbl) if resolved_tbl else None

    is_partition = False
    is_cluster = False
    severity_override: Severity | None = None

    if meta is not None:
        if meta.size_gb < min_gb and not meta.require_partition_filter:
            return None
        is_partition = meta.normalized_partition_column == col_name.lower()
        is_cluster = col_name.lower() in meta.normalized_cluster_columns
        if not (is_partition or is_cluster):
            return None
        if is_cluster and not is_partition:
            severity_override = Severity.WARNING
    else:
        if not is_likely_partition_name(col_name):
            return None
        severity_override = Severity.WARNING

    return ColumnRole(
        table_label=meta.name if meta else resolved_tbl,
        meta=meta,
        is_partition=is_partition,
        is_cluster=is_cluster,
        severity_override=severity_override,
    )


def node_position(node: exp.Expression | None) -> tuple[int, int] | None:
    """Return the minimum (1-based line, 0-based char start) over all positioned descendants."""
    if node is None:
        return None
    best: tuple[int, int] | None = None
    for child in node.walk():
        meta = getattr(child, "meta", None)
        if meta and "line" in meta:
            pos = (int(meta["line"]), int(meta.get("start", 0)))
            if best is None or pos < best:
                best = pos
    return best


def node_line(node: exp.Expression | None) -> int | None:
    """Return the 1-based start line of an AST node from sqlglot token metadata."""
    pos = node_position(node)
    return pos[0] if pos is not None else None


def _table_fqn(table: exp.Table) -> str:
    parts = [p for p in (table.catalog, table.db, table.name) if p]
    return normalize_table_name(".".join(parts))


def _lookup_scope_source(scope: Scope, alias: str) -> exp.Table | Scope | None:
    if alias in scope.sources:
        return scope.sources[alias]
    low = alias.lower()
    for key, val in scope.sources.items():
        if key.lower() == low:
            return val
    return None


def _trace_column_to_table_nodes(
    col: exp.Column,
    scope: Scope,
    visiting: set[int],
) -> set[tuple[int, str, str]]:
    """Trace a column in a WHERE clause to its underlying (id(exp.Table), fqn, col_name) tuples."""
    col_name = col.name.lower() if col.name else ""
    if not col_name or id(scope) in visiting:
        return set()

    visiting = visiting | {id(scope)}
    candidates: list[exp.Table | Scope] = []

    if col.table:
        src = _lookup_scope_source(scope, col.table)
        if src is not None:
            candidates.append(src)
    else:
        # Unqualified column: check selected sources in this scope (1 source -> exact, >1 -> any source)
        for _alias, (_node, src) in scope.selected_sources.items():
            candidates.append(src)

    results: set[tuple[int, str, str]] = set()
    for src in candidates:
        if isinstance(src, exp.Table):
            fqn = _table_fqn(src)
            if fqn:
                results.add((id(src), fqn, col_name))
        elif isinstance(src, Scope):
            # Trace through CTE / derived table projections (handles column aliases & SELECT *)
            matched_projection = False
            if isinstance(src.expression, exp.Select):
                for proj in src.expression.expressions:
                    if isinstance(proj, exp.Alias) and proj.alias.lower() == col_name:
                        matched_projection = True
                        for inner_col in proj.this.find_all(exp.Column):
                            results.update(_trace_column_to_table_nodes(inner_col, src, visiting))
                    elif isinstance(proj, exp.Column) and proj.name.lower() == col_name:
                        matched_projection = True
                        results.update(_trace_column_to_table_nodes(proj, src, visiting))
            if not matched_projection:
                # Pass-through (e.g., SELECT * or SELECT e.* in CTE)
                synth_col = exp.Column(this=exp.Identifier(this=col_name))
                results.update(_trace_column_to_table_nodes(synth_col, src, visiting))

    return results


def _collect_filtered_table_node_triples(expression: exp.Expression) -> set[tuple[int, str, str]]:
    try:
        root_scope = build_scope(expression)
    except Exception:
        return set()
    if root_scope is None:
        return set()

    filtered: set[tuple[int, str, str]] = set()
    for scope in root_scope.traverse():
        where = scope.expression.args.get("where") if isinstance(scope.expression, exp.Select) else None
        if where is None:
            continue
        for col in where.find_all(exp.Column):
            filtered.update(_trace_column_to_table_nodes(col, scope, set()))
    return filtered


def collect_filtered_table_node_columns(expression: exp.Expression) -> set[tuple[int, str]]:
    """Return all (id(exp.Table), lowercase_column) pairs filtered in WHERE clauses.

    Tracks individual physical table scan AST nodes so that UNION ALL branches
    and self-joins on the same table are verified independently.
    """
    return {(node_id, col_name) for node_id, _fqn, col_name in _collect_filtered_table_node_triples(expression)}


def collect_filtered_table_columns(expression: exp.Expression) -> set[tuple[str, str]]:
    """Return all (normalized_physical_table, lowercase_column) pairs filtered in WHERE clauses.

    Uses sqlglot Scope analysis so `WHERE b.created_at >= ...` only marks table `b`
    as filtered (never `a`), while outer WHERE filters on CTEs properly trace back
    to the underlying physical table(s) including aliased projections.
    """
    return {
        (fqn, col_name)
        for _node_id, fqn, col_name in _collect_filtered_table_node_triples(expression)
    }
