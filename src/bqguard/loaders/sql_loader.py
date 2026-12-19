"""Loader for raw SQL files and directories."""

from __future__ import annotations

import re
from pathlib import Path

from bqguard.models import QueryTarget

_JINJA_PATTERN = re.compile(r"(\{\{.*?\}\}|\{%.*?%\})", re.DOTALL)


def has_uncompiled_jinja(sql: str) -> bool:
    """Detect dbt/Jinja templates in raw SQL files."""
    return bool(_JINJA_PATTERN.search(sql))


def _is_ignored(path: Path, ignore_paths: list[str]) -> bool:
    parts = set(path.parts)
    for ignored in ignore_paths:
        if ignored in parts or path.name == ignored:
            return True
    return False


def load_sql_targets(
    paths: list[str | Path],
    ignore_paths: list[str] | None = None,
) -> list[QueryTarget]:
    """Recursively discover and load .sql files from files or directories."""
    ignored = ignore_paths or []
    targets: list[QueryTarget] = []
    seen: set[Path] = set()

    for raw_path in paths:
        p = Path(raw_path)
        if not p.exists():
            raise FileNotFoundError(f"SQL path not found: {p}")

        candidates: list[Path]
        if p.is_file():
            candidates = [p]
        else:
            candidates = sorted(p.rglob("*.sql"))

        for file_path in candidates:
            resolved = file_path.resolve()
            if resolved in seen or _is_ignored(file_path, ignored):
                continue
            seen.add(resolved)

            sql_text = file_path.read_text(encoding="utf-8-sig").strip()
            if not sql_text:
                continue

            targets.append(
                QueryTarget(
                    source_path=str(file_path).replace("\\", "/"),
                    sql=sql_text,
                    model_name=file_path.stem,
                    source_type="sql",
                )
            )

    return targets
