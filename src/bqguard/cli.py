"""Command-line interface for bqguard (v0.2 — BigQuery, Snowflake, Databricks)."""

from __future__ import annotations

import sys
from pathlib import Path

import click
from colorama import Fore, Style
from colorama import init as colorama_init

from bqguard import __version__
from bqguard.config import BQGuardConfig, load_config
from bqguard.engine.fixer import SQLAutoFixer
from bqguard.engine.runner import AnalysisEngine
from bqguard.estimators.bigquery_dryrun import BigQueryDryRunEstimator
from bqguard.loaders.dbt_loader import load_dbt_project
from bqguard.loaders.git_loader import (
    GitError,
    filter_targets_by_changed_files,
    get_changed_sql_files,
)
from bqguard.loaders.metadata_loader import generate_metadata_sync_sql, load_metadata_file
from bqguard.loaders.sql_loader import load_sql_targets
from bqguard.models import MetadataCatalog, QueryTarget
from bqguard.reporters import render_json, render_markdown, render_terminal
from bqguard.rules.builtin import ALL_RULES

STARTER_CONFIG_YAML = """# bqguard configuration — SQL & dbt FinOps Guardrail
dialect: bigquery # bigquery | snowflake | databricks
min_table_size_gb: 1.0
fail_on: error # error | warning
metadata_path: metadata.yaml

rules:
  BQ001: error    # SELECT * on large columnar tables
  BQ002: error    # Missing partition filter on large partitioned tables
  BQ003: error    # Non-SARGable predicate on partition/cluster column
  BQ004: error    # Unintended CROSS JOIN / comma join (UNNEST / FLATTEN allowed)
  BQ005: warning  # ORDER BY without LIMIT inside CTE or subquery
  BQ006: warning  # UNION DISTINCT / UNION instead of UNION ALL
  BQ007: warning  # Leading wildcard LIKE '%...' on clustered/large column
  BQ008: error    # BigQuery Dry Run cost/bytes threshold exceeded

cost:
  price_per_tb_usd: 6.25
  max_cost_usd: 5.0
  warn_cost_usd: 1.0
  # max_gb_scanned: 500
"""

STARTER_METADATA_YAML = """# Offline metadata snapshot — zero row data or PII
# Refresh nightly using `bqguard sync-sql --dataset your_project.your_dataset`
tables:
  - name: prod.analytics.user_events
    size_gb: 4500.0
    row_count: 18000000000
    partition_column: event_timestamp
    partition_type: DAY
    cluster_columns:
      - country_code
      - event_name
    require_partition_filter: true

  - name: prod.analytics.dim_countries
    size_gb: 0.002
    row_count: 249
"""


@click.group()
@click.version_option(version=__version__, prog_name="bqguard")
def main() -> None:
    """bqguard — SQL & dbt FinOps and Performance Guardrail (BigQuery, Snowflake, Databricks)."""
    colorama_init()


@main.command()
@click.argument("paths", nargs=-1, type=click.Path(exists=True))
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(exists=True),
    default=None,
    help="Path to bqguard.yaml configuration file.",
)
@click.option(
    "-d",
    "--dialect",
    type=click.Choice(["bigquery", "snowflake", "databricks"], case_sensitive=False),
    default=None,
    help="Target SQL warehouse dialect (overrides bqguard.yaml).",
)
@click.option(
    "-m",
    "--metadata",
    "metadata_path",
    type=click.Path(exists=True),
    default=None,
    help="Path to offline table metadata YAML/JSON snapshot.",
)
@click.option(
    "--dbt-dir",
    type=click.Path(exists=True),
    default=None,
    help="Path to a compiled dbt project root (or target/ directory).",
)
@click.option(
    "--dbt-model",
    "dbt_models",
    multiple=True,
    help="Filter specific dbt model name(s) to check (repeatable).",
)
@click.option(
    "--changed-only",
    is_flag=True,
    default=False,
    help="Only inspect SQL files / dbt models modified in git (working tree or vs --base-ref).",
)
@click.option(
    "--base-ref",
    default=None,
    help="Git base ref for --changed-only diff (e.g., origin/main). Implies --changed-only.",
)
@click.option(
    "--fix",
    is_flag=True,
    default=False,
    help="Automatically apply safe AST fixes (BQ003 SARGable ranges, BQ005 CTE ORDER BY) to .sql files.",
)
@click.option(
    "--fix-dry-run",
    is_flag=True,
    default=False,
    help="Preview unified diffs for safe auto-fixes without modifying files on disk.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Run BigQuery Dry Run API (free) to estimate exact bytes scanned and USD cost.",
)
@click.option("--project", "gcp_project", default=None, help="GCP project ID for BigQuery dry-run.")
@click.option("--max-cost-usd", type=float, default=None, help="Override max allowed USD cost per query.")
@click.option("--max-gb", type=float, default=None, help="Override max allowed GB scanned per query.")
@click.option(
    "--fail-on",
    type=click.Choice(["error", "warning"], case_sensitive=False),
    default=None,
    help="Exit non-zero on errors only (default) or on warnings too.",
)
@click.option(
    "-f",
    "--format",
    "output_format",
    type=click.Choice(["terminal", "markdown", "json"], case_sensitive=False),
    default="terminal",
    show_default=True,
    help="Report output format.",
)
@click.option(
    "-o",
    "--output",
    "output_file",
    type=click.Path(),
    default=None,
    help="Write formatted report to a file (e.g., pr-comment.md).",
)
@click.option("--no-color", is_flag=True, default=False, help="Disable ANSI color codes.")
def check(
    paths: tuple[str, ...],
    config_path: str | None,
    dialect: str | None,
    metadata_path: str | None,
    dbt_dir: str | None,
    dbt_models: tuple[str, ...],
    changed_only: bool,
    base_ref: str | None,
    fix: bool,
    fix_dry_run: bool,
    dry_run: bool,
    gcp_project: str | None,
    max_cost_usd: float | None,
    max_gb: float | None,
    fail_on: str | None,
    output_format: str,
    output_file: str | None,
    no_color: bool,
) -> None:
    """Analyze SQL files and/or a compiled dbt project for cost & performance risks."""
    use_changed_only = changed_only or bool(base_ref)
    if not paths and not dbt_dir and not use_changed_only:
        raise click.UsageError(
            "Provide at least one SQL file/directory path, `--dbt-dir`, or `--changed-only`."
        )

    cfg: BQGuardConfig = load_config(config_path)
    if dialect:
        cfg.dialect = dialect.lower()  # type: ignore[assignment]
    if fail_on:
        cfg.fail_on = fail_on.lower()  # type: ignore[assignment]
    if gcp_project:
        cfg.cost.project_id = gcp_project
    if max_cost_usd is not None:
        cfg.cost.max_cost_usd = max_cost_usd
    if max_gb is not None:
        cfg.cost.max_gb_scanned = max_gb

    catalog = MetadataCatalog()

    # Load offline metadata snapshot (CLI flag takes precedence over config file)
    effective_meta_path = metadata_path or cfg.metadata_path
    if effective_meta_path and Path(effective_meta_path).exists():
        catalog.merge(load_metadata_file(effective_meta_path))
    elif metadata_path:
        raise click.ClickException(f"Metadata file not found: {metadata_path}")

    # Resolve git-changed SQL files when requested
    changed_files: set[Path] | None = None
    if use_changed_only:
        git_cwd = Path(paths[0]) if paths else (Path(dbt_dir) if dbt_dir else Path("."))
        if git_cwd.is_file():
            git_cwd = git_cwd.parent
        try:
            changed_files = get_changed_sql_files(cwd=git_cwd, base_ref=base_ref)
        except GitError as exc:
            raise click.ClickException(f"--changed-only failed: {exc}") from exc

    targets: list[QueryTarget] = []
    if paths:
        targets.extend(load_sql_targets(list(paths), ignore_paths=cfg.ignore_paths))
    elif use_changed_only and not dbt_dir and changed_files:
        targets.extend(load_sql_targets(sorted(changed_files), ignore_paths=cfg.ignore_paths))

    if dbt_dir:
        model_filter = set(dbt_models) if dbt_models else None
        dbt_targets, dbt_catalog = load_dbt_project(dbt_dir, models_filter=model_filter)
        targets.extend(dbt_targets)
        catalog.merge(dbt_catalog)

    if use_changed_only and changed_files is not None:
        targets = filter_targets_by_changed_files(targets, changed_files, dbt_dir=dbt_dir)

    if not targets:
        click.echo("No matching SQL queries found to analyze.")
        sys.exit(0)

    # Optional safe AST auto-fix phase (--fix or --fix-dry-run)
    if fix or fix_dry_run:
        fixer = SQLAutoFixer(config=cfg, catalog=catalog)
        updated_targets: list[QueryTarget] = []
        any_fix = False
        cyan = "" if no_color else Fore.CYAN
        green = "" if no_color else Fore.GREEN
        reset = "" if no_color else Style.RESET_ALL

        for target in targets:
            res = fixer.fix_target(target)
            if res.changed:
                any_fix = True
                mode_label = "DRY-RUN FIX" if fix_dry_run else "FIXED"
                click.echo(f"{cyan}[{mode_label}]{reset} {target.source_path}")
                for change in res.changes:
                    click.echo(f"  {green}+{reset} {change}")
                if fix_dry_run:
                    click.echo(res.unified_diff())
                    updated_targets.append(target)
                else:
                    Path(target.source_path).write_text(res.fixed_sql, encoding="utf-8")
                    updated_targets.append(target.model_copy(update={"sql": res.fixed_sql}))
            else:
                updated_targets.append(target)

        if not any_fix:
            click.echo("No auto-fixable issues (BQ003/BQ005) found.")
        targets = updated_targets

    if dry_run and cfg.dialect != "bigquery":
        raise click.ClickException("--dry-run is currently supported for `--dialect bigquery` only.")

    estimator = BigQueryDryRunEstimator(cfg.cost) if dry_run else None
    engine = AnalysisEngine(config=cfg, catalog=catalog, estimator=estimator)
    summary = engine.analyze_many(targets)

    fmt = output_format.lower()
    if fmt == "markdown":
        rendered = render_markdown(summary)
    elif fmt == "json":
        rendered = render_json(summary)
    else:
        rendered = render_terminal(summary, use_color=not no_color)

    if output_file:
        out_path = Path(output_file)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        click.echo(f"Report written to {out_path}")
    else:
        click.echo(rendered)

    sys.exit(0 if summary.passed else 1)


@main.command()
@click.option(
    "--dir",
    "target_dir",
    type=click.Path(),
    default=".",
    show_default=True,
    help="Directory where starter bqguard.yaml and metadata.yaml will be created.",
)
@click.option("--force", is_flag=True, default=False, help="Overwrite existing starter files.")
def init(target_dir: str, force: bool) -> None:
    """Create starter bqguard.yaml and metadata.yaml files."""
    base = Path(target_dir)
    base.mkdir(parents=True, exist_ok=True)

    files = {
        base / "bqguard.yaml": STARTER_CONFIG_YAML,
        base / "metadata.yaml": STARTER_METADATA_YAML,
    }
    for path, content in files.items():
        if path.exists() and not force:
            click.echo(f"Skipped existing file: {path} (use --force to overwrite)")
            continue
        path.write_text(content, encoding="utf-8")
        click.echo(f"Created {path}")


@main.command("sync-sql")
@click.option(
    "--dataset",
    required=True,
    help="Target dataset/schema (BigQuery: project.dataset, Snowflake: DB.SCHEMA, Databricks: catalog.schema).",
)
@click.option(
    "-d",
    "--dialect",
    type=click.Choice(["bigquery", "snowflake", "databricks"], case_sensitive=False),
    default="bigquery",
    show_default=True,
    help="Target warehouse dialect.",
)
def sync_sql(dataset: str, dialect: str) -> None:
    """Print a safe INFORMATION_SCHEMA query to refresh your offline metadata.yaml."""
    click.echo(generate_metadata_sync_sql(dataset, dialect=dialect))


@main.command("rules")
def list_rules() -> None:
    """List all built-in cost and performance rules."""
    click.echo("Built-in bqguard rules:\n")
    for rule in ALL_RULES:
        click.echo(f"  {rule.rule_id}  ({rule.rule_name})")
        click.echo(f"         {rule.description}")
    click.echo("  BQ008  (cost-threshold-exceeded)")
    click.echo("         Flag queries whose BigQuery Dry Run cost/bytes exceed configured limits.")


@main.command("ui")
@click.option("--host", default="127.0.0.1", show_default=True, help="Host interface to bind.")
@click.option("--port", type=int, default=8765, show_default=True, help="Local port for the playground.")
@click.option("--no-open", is_flag=True, default=False, help="Do not automatically open the browser.")
def web_ui(host: str, port: int, no_open: bool) -> None:
    """Launch the local interactive SQL Cost & Performance Web Playground."""
    from bqguard.web.server import run_web_ui

    run_web_ui(host=host, port=port, open_browser=not no_open)


if __name__ == "__main__":
    main()
