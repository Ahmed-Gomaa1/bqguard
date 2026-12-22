"""BigQuery SQL parser, inline ignore directive extractor, and AST helper utilities."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from bqguard.models import normalize_table_name

# Matches comments like:
#   -- bqguard: ignore=BQ001,BQ003
#   -- bqguard: ignore=BQ006 -- reason: deduplication required
#   -- bqguard: ignore
#   /* bqguard: ignore=BQ002 */
_IGNORE_RE = re.compile(
    r"(?:--|/\*)\s*bqguard\s*:\s*ignore(?:-file)?(?:=([A-Za-z0-9_]+(?:\s*,\s*[A-Za-z0-9_]+)*))?",
    re.IGNORECASE,
)


@dataclass
class IgnoreDirectives:
    """Inline rule suppression directives parsed from SQL comments."""

    file_wide_all: bool = False
    file_wide_rules: set[str] = field(default_factory=set)
    line_all: set[int] = field(default_factory=set)
    line_rules: dict[int, set[str]] = field(default_factory=dict)

    def is_ignored(self, rule_id: str, line: int | None) -> bool:
        code = rule_id.upper()
        if self.file_wide_all or code in self.file_wide_rules:
            return True
        if line is None:
            return False
        # Allow directive on the same line OR immediately preceding line
        for candidate_line in (line, line - 1):
            if candidate_line in self.line_all:
                return True
            if code in self.line_rules.get(candidate_line, set()):
                return True
        return False


@dataclass
class ParsedQuery:
    """Result of parsing a SQL script into BigQuery AST expressions."""

    sql: str
    expressions: list[exp.Expression]
    ignores: IgnoreDirectives
    lines: list[str]
    parse_error: str | None = None

    def find_line(self, needle: str | None, fallback_keywords: tuple[str, ...] = ()) -> int | None:
        """Find best-effort 1-based line number for a SQL fragment."""
        if needle:
            compact = " ".join(needle.split()).lower()
            for idx, line in enumerate(self.lines, start=1):
                if compact and compact in " ".join(line.split()).lower():
                    return idx
        for kw in fallback_keywords:
            kw_low = kw.lower()
            for idx, line in enumerate(self.lines, start=1):
                if kw_low in line.lower():
                    return idx
        return 1 if self.lines else None


def extract_ignore_directives(sql: str) -> IgnoreDirectives:
    """Extract `-- bqguard: ignore...` directives from SQL comments."""
    directives = IgnoreDirectives()
    lines = sql.splitlines()

    seen_code = False
    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        match = _IGNORE_RE.search(line)
        is_comment_only = stripped.startswith("--") or stripped.startswith("/*") or stripped == ""

        if match:
            raw_rules = match.group(1)
            parsed_rules: set[str] = set()
            if raw_rules:
                for token in raw_rules.replace("*/", "").split(","):
                    cleaned = token.strip().upper()
                    if cleaned:
                        parsed_rules.add(cleaned)

            # A directive at the very top of the file before any SQL code applies file-wide
            # ONLY when marked with `ignore-file` or when it's on line 1 before comments/blank lines.
            if not seen_code and "ignore-file" in line.lower():
                if parsed_rules:
                    directives.file_wide_rules.update(parsed_rules)
                else:
                    directives.file_wide_all = True
            else:
                if parsed_rules:
                    directives.line_rules.setdefault(idx, set()).update(parsed_rules)
                else:
                    directives.line_all.add(idx)

        if not is_comment_only:
            seen_code = True

    return directives


def parse_sql(sql: str, dialect: str = "bigquery") -> ParsedQuery:
    """Parse one or more SQL statements for the configured dialect using sqlglot."""
    sql = sql.lstrip("\ufeff")
    lines = sql.splitlines()
    ignores = extract_ignore_directives(sql)
    try:
        raw_exprs = sqlglot.parse(sql, read=dialect)
        exprs = [e for e in raw_exprs if e is not None]
        return ParsedQuery(sql=sql, expressions=exprs, ignores=ignores, lines=lines)
    except ParseError as exc:
        return ParsedQuery(
            sql=sql,
            expressions=[],
            ignores=ignores,
            lines=lines,
            parse_error=str(exc),
        )


def parse_bigquery_sql(sql: str) -> ParsedQuery:
    """Backwards-compatible helper to parse BigQuery SQL statements."""
    return parse_sql(sql, dialect="bigquery")


def table_full_name(table: exp.Table) -> str:
    """Return normalized full BigQuery table name (catalog.db.table)."""
    parts = [p for p in (table.catalog, table.db, table.name) if p]
    return normalize_table_name(".".join(parts))


def get_cte_names(root: exp.Expression) -> set[str]:
    """Collect all CTE names defined within an expression."""
    ctes: set[str] = set()
    for cte in root.find_all(exp.CTE):
        alias = cte.alias
        if alias:
            ctes.add(alias.lower())
    return ctes


def get_select_table_aliases(
    select: exp.Select,
    cte_names: set[str],
) -> tuple[dict[str, str], list[str]]:
    """Return (alias_to_fqn_map, physical_tables_in_select) for a SELECT's FROM/JOINs.

    Excludes CTE references and subqueries so physical BigQuery tables are cleanly resolved.
    """
    alias_map: dict[str, str] = {}
    physical_tables: list[str] = []

    sources: list[exp.Expression] = []
    from_clause = select.args.get("from_")
    if from_clause is not None and from_clause.this is not None:
        sources.append(from_clause.this)
    for join in select.args.get("joins") or []:
        if join.this is not None:
            sources.append(join.this)

    for src in sources:
        if isinstance(src, exp.Table):
            fqn = table_full_name(src)
            if not fqn or fqn in cte_names:
                continue
            physical_tables.append(fqn)
            short_name = src.name.lower() if src.name else fqn
            alias = src.alias.lower() if src.alias else short_name
            alias_map[alias] = fqn
            alias_map[short_name] = fqn
            alias_map[fqn] = fqn

    return alias_map, physical_tables


def build_cte_source_map(root: exp.Expression) -> dict[str, list[str]]:
    """Map each CTE name to the physical tables it directly reads (transitively)."""
    cte_names = get_cte_names(root)
    direct: dict[str, list[str]] = {}
    cte_deps: dict[str, list[str]] = {}

    for cte in root.find_all(exp.CTE):
        name = cte.alias.lower() if cte.alias else ""
        if not name:
            continue
        phys: list[str] = []
        deps: list[str] = []
        for tbl in cte.this.find_all(exp.Table):
            fqn = table_full_name(tbl)
            if not fqn:
                continue
            if fqn in cte_names:
                deps.append(fqn)
            else:
                phys.append(fqn)
        direct[name] = phys
        cte_deps[name] = deps

    resolved: dict[str, list[str]] = {}

    def resolve(name: str, visiting: set[str]) -> list[str]:
        if name in resolved:
            return resolved[name]
        if name in visiting:
            return []
        visiting.add(name)
        tables = list(direct.get(name, []))
        for dep in cte_deps.get(name, []):
            tables.extend(resolve(dep, visiting))
        visiting.remove(name)
        # Preserve order, deduplicate
        deduped = list(dict.fromkeys(tables))
        resolved[name] = deduped
        return deduped

    for name in cte_names:
        resolve(name, set())

    return resolved
