"""Input loaders for SQL files, dbt projects, git diffs, and offline metadata snapshots."""

from bqguard.loaders.dbt_loader import load_dbt_project
from bqguard.loaders.git_loader import (
    GitError,
    filter_targets_by_changed_files,
    get_changed_sql_files,
)
from bqguard.loaders.metadata_loader import (
    generate_metadata_sync_sql,
    load_metadata_file,
    load_metadata_text,
    parse_metadata_document,
)
from bqguard.loaders.sql_loader import has_uncompiled_jinja, load_sql_targets

__all__ = [
    "GitError",
    "filter_targets_by_changed_files",
    "generate_metadata_sync_sql",
    "get_changed_sql_files",
    "has_uncompiled_jinja",
    "load_dbt_project",
    "load_metadata_file",
    "load_metadata_text",
    "load_sql_targets",
    "parse_metadata_document",
]
