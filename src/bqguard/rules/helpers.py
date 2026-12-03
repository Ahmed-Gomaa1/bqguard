"""Shared AST inspection helpers used by both rules and the auto-fixer."""

from __future__ import annotations

from dataclasses import dataclass

from sqlglot import exp

from bqguard.models import MetadataCatalog, Severity, TableMetadata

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
