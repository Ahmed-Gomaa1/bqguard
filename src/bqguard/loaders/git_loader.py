"""Git integration for scanning only changed SQL files and dbt models in PRs or local dev."""

from __future__ import annotations

import subprocess
from pathlib import Path

from bqguard.models import QueryTarget


class GitError(RuntimeError):
    """Raised when git changed-file detection cannot run in the target directory."""


def _run_git(args: list[str], cwd: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise GitError("`git` executable not found on PATH.") from exc

    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        raise GitError(stderr or f"git {' '.join(args)} failed with exit code {proc.returncode}")
    return proc.stdout


def get_git_repo_root(cwd: str | Path = ".") -> Path:
    """Return the resolved git repository root for `cwd`."""
    out = _run_git(["rev-parse", "--show-toplevel"], Path(cwd)).strip()
    return Path(out).resolve()


def get_changed_sql_files(
    cwd: str | Path = ".",
    base_ref: str | None = None,
) -> set[Path]:
    """Return resolved Paths of changed `.sql` files.

    - If `base_ref` is given (e.g. `origin/main` in CI): includes committed changes in
      `base_ref...HEAD` as well as staged/unstaged/untracked local edits.
    - If `base_ref` is None (local dev): includes staged, unstaged, and untracked `.sql` files.
    """
    repo_root = get_git_repo_root(cwd)
    rel_paths: set[str] = set()

    if base_ref:
        # Try 3-dot merge-base diff first; fall back to 2-dot diff if history is shallow
        try:
            diff_out = _run_git(
                ["diff", "--name-only", "--diff-filter=ACMRT", f"{base_ref}...HEAD"],
                repo_root,
            )
        except GitError:
            diff_out = _run_git(
                ["diff", "--name-only", "--diff-filter=ACMRT", base_ref, "HEAD"],
                repo_root,
            )
        for line in diff_out.splitlines():
            if line.strip():
                rel_paths.add(line.strip())

    # Always include working-tree changes (staged, unstaged, and untracked)
    for cmd in (
        ["diff", "--cached", "--name-only", "--diff-filter=ACMRT"],
        ["diff", "--name-only", "--diff-filter=ACMRT"],
        ["ls-files", "--others", "--exclude-standard"],
    ):
        try:
            out = _run_git(cmd, repo_root)
            for line in out.splitlines():
                if line.strip():
                    rel_paths.add(line.strip())
        except GitError:
            continue

    changed_sql: set[Path] = set()
    for rel in rel_paths:
        if not rel.lower().endswith(".sql"):
            continue
        candidate = (repo_root / rel).resolve()
        if candidate.exists():
            changed_sql.add(candidate)

    return changed_sql


def get_file_at_ref(
    file_path: str | Path,
    ref: str,
    cwd: str | Path | None = None,
) -> str | None:
    """Return the contents of `file_path` at git revision `ref`, or None if it didn't exist."""
    target = Path(file_path).resolve()
    start_dir = Path(cwd).resolve() if cwd else target.parent
    try:
        repo_root = get_git_repo_root(start_dir)
        rel = target.relative_to(repo_root).as_posix()
    except (GitError, ValueError):
        return None

    try:
        return _run_git(["show", f"{ref}:{rel}"], repo_root)
    except GitError:
        return None


def filter_targets_by_changed_files(
    targets: list[QueryTarget],
    changed_files: set[Path],
    dbt_dir: str | Path | None = None,
) -> list[QueryTarget]:
    """Keep only QueryTargets that match the set of git-changed `.sql` files."""
    if not changed_files:
        return []

    changed_norm = {str(p.resolve()).replace("\\", "/").lower() for p in changed_files}
    dbt_base = Path(dbt_dir).resolve() if dbt_dir else None
    if dbt_base and dbt_base.name == "target":
        dbt_base = dbt_base.parent

    matched: list[QueryTarget] = []
    for target in targets:
        if target.source_type == "sql":
            resolved = str(Path(target.source_path).resolve()).replace("\\", "/").lower()
            if resolved in changed_norm:
                matched.append(target)
        else:
            # For dbt models, source_path is original_file_path (e.g. models/marts/fct_daily_orders.sql)
            rel_norm = target.source_path.replace("\\", "/").lstrip("./").lower()
            if dbt_base is not None:
                candidate = str((dbt_base / rel_norm).resolve()).replace("\\", "/").lower()
                if candidate in changed_norm:
                    matched.append(target)
                    continue
            # Suffix fallback when dbt project lives in a repo subdirectory
            if any(p.endswith(f"/{rel_norm}") or p == rel_norm for p in changed_norm):
                matched.append(target)

    return matched
