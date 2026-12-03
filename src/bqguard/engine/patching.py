"""Token-aware surgical SQL span calculation and patching utilities."""

from __future__ import annotations

from bisect import bisect_right
from typing import Any

from sqlglot import exp
from sqlglot.dialects.dialect import Dialect

_BACKWARD_PREDICATE_STOPS = frozenset(
    {
        "AND",
        "OR",
        "NOT",
        "WHERE",
        "ON",
        "HAVING",
        "QUALIFY",
        "WHEN",
        "THEN",
        "ELSE",
        "COMMA",
        "SELECT",
    }
)

_FORWARD_PREDICATE_STOPS = frozenset(
    {
        "AND",
        "OR",
        "R_PAREN",
        "SEMICOLON",
        "GROUP_BY",
        "ORDER_BY",
        "LIMIT",
        "QUALIFY",
        "HAVING",
        "WINDOW",
        "UNION",
        "EXCEPT",
        "INTERSECT",
    }
)

_ORDER_FORWARD_STOPS = frozenset(
    {
        "R_PAREN",
        "LIMIT",
        "QUALIFY",
        "SEMICOLON",
        "UNION",
        "EXCEPT",
        "INTERSECT",
        "WINDOW",
    }
)


def tokenize_sql(sql: str, dialect: str) -> list[Any]:
    """Tokenize SQL using sqlglot's dialect tokenizer."""
    return Dialect.get_or_raise(dialect).tokenize(sql)


def _find_token_index(pos: int, tokens: list[Any], starts: list[int]) -> int | None:
    """Return index of token containing character offset `pos`, or None."""
    idx = bisect_right(starts, pos) - 1
    if idx < 0:
        return None
    tok = tokens[idx]
    if tok.start <= pos <= tok.end:
        return idx
    return None


def leaf_token_range(node: exp.Expression, tokens: list[Any]) -> tuple[int, int] | None:
    """Return (i_min, i_max) token indices covering all positioned leaves under `node`."""
    if not tokens:
        return None
    positions: list[int] = []
    for child in node.walk():
        meta = getattr(child, "meta", None)
        if meta and "start" in meta:
            positions.append(int(meta["start"]))
    if not positions:
        return None

    starts = [int(t.start) for t in tokens]
    indices: list[int] = []
    for pos in positions:
        idx = _find_token_index(pos, tokens, starts)
        if idx is None:
            return None
        indices.append(idx)
    return min(indices), max(indices)


def _unmatched_paren_counts(tokens: list[Any], i_min: int, i_max: int) -> tuple[int, int]:
    """Compute (needed_open_before, needed_close_after) for tokens[i_min..i_max]."""
    depth = 0
    min_depth = 0
    for tok in tokens[i_min : i_max + 1]:
        tname = tok.token_type.name
        if tname == "L_PAREN":
            depth += 1
        elif tname == "R_PAREN":
            depth -= 1
            if depth < min_depth:
                min_depth = depth
    return -min_depth, depth - min_depth


def predicate_span(node: exp.Expression, tokens: list[Any]) -> tuple[int, int] | None:
    """Compute exact (char_start, char_end) slice for a predicate AST node."""
    leaf_range = leaf_token_range(node, tokens)
    if leaf_range is None:
        return None
    i_min, i_max = leaf_range
    needed_open, needed_close = _unmatched_paren_counts(tokens, i_min, i_max)

    first = i_min
    j = i_min - 1
    while j >= 0:
        tname = tokens[j].token_type.name
        if tname == "R_PAREN":
            needed_open += 1
            first = j
            j -= 1
            continue
        if tname == "L_PAREN":
            if needed_open == 0:
                break
            needed_open -= 1
            first = j
            j -= 1
            continue
        if needed_open == 0 and tname in _BACKWARD_PREDICATE_STOPS:
            break
        first = j
        j -= 1

    last = i_max
    k = i_max + 1
    while k < len(tokens):
        tname = tokens[k].token_type.name
        if tname == "L_PAREN":
            needed_close += 1
            last = k
            k += 1
            continue
        if tname == "R_PAREN":
            if needed_close == 0:
                break
            needed_close -= 1
            last = k
            k += 1
            continue
        if needed_close == 0 and tname in _FORWARD_PREDICATE_STOPS:
            break
        last = k
        k += 1

    if needed_open != 0 or needed_close != 0:
        return None

    return int(tokens[first].start), int(tokens[last].end) + 1


def order_by_span(
    order_node: exp.Expression,
    tokens: list[Any],
    sql: str | None = None,
) -> tuple[int, int] | None:
    """Compute exact (char_start, char_end) slice to delete an ORDER BY clause cleanly."""
    leaf_range = leaf_token_range(order_node, tokens)
    if leaf_range is None:
        return None
    i_min, i_max = leaf_range
    needed_open, needed_close = _unmatched_paren_counts(tokens, i_min, i_max)

    order_idx: int | None = None
    j = i_min - 1
    while j >= 0:
        tname = tokens[j].token_type.name
        if tname == "R_PAREN":
            needed_open += 1
        elif tname == "L_PAREN":
            if needed_open == 0:
                break
            needed_open -= 1
        elif needed_open == 0 and tname == "ORDER_BY":
            order_idx = j
            break
        j -= 1

    if order_idx is None:
        return None

    last = i_max
    k = i_max + 1
    while k < len(tokens):
        tname = tokens[k].token_type.name
        if tname == "L_PAREN":
            needed_close += 1
        elif tname == "R_PAREN":
            if needed_close == 0:
                break
            needed_close -= 1
        elif needed_close == 0 and tname in _ORDER_FORWARD_STOPS:
            break
        last = k
        k += 1

    if needed_close != 0:
        return None

    if order_idx == 0:
        char_start = int(tokens[0].start)
    else:
        gap_start = int(tokens[order_idx - 1].end) + 1
        order_start = int(tokens[order_idx].start)
        if sql is not None and ("--" in sql[gap_start:order_start] or "/*" in sql[gap_start:order_start]):
            gap = sql[gap_start:order_start]
            nl = gap.rfind("\n")
            char_start = gap_start + nl if nl != -1 else order_start
        else:
            char_start = gap_start

    return char_start, int(tokens[last].end) + 1


def apply_patches(sql: str, patches: list[tuple[int, int, str]]) -> str:
    """Apply non-overlapping (start, end, replacement) patches from highest offset to lowest."""
    if not patches:
        return sql
    ordered = sorted(patches, key=lambda p: (p[0], p[1]))
    for idx in range(len(ordered) - 1):
        _, prev_end, _ = ordered[idx]
        next_start, _, _ = ordered[idx + 1]
        if prev_end > next_start:
            raise ValueError(f"Overlapping SQL patches: {ordered[idx]} and {ordered[idx + 1]}")

    out = sql
    for start, end, repl in reversed(ordered):
        out = out[:start] + repl + out[end:]
    return out
