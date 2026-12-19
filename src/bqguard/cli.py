"""Command-line interface for bqguard (v0.3 — BigQuery, Snowflake, Databricks)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Literal

import click
from colorama import Fore, Style
from colorama import init as colorama_init

from bqguard import __version__
from bqguard.baseline import save_baseline
from bqguard.config import BQGuardConfig, apply_preset, load_config
from bqguard.loaders.metadata_loader import generate_metadata_sync_sql
from bqguard.reporters import (
    render_github_review,
    render_gitlab,
    render_json,
    render_markdown,
    render_sarif,
    render_terminal,
)
from bqguard.rules.specs import RULE_SPECS
from bqguard.service import BQGuardError, CheckRequest, run_check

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
    "--preset",
    type=click.Choice(["strict", "balanced", "lenient"], case_sensitive=False),
    default=None,
    help="Apply a built-in rule strictness preset (strict | balanced | lenient).",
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
    "--baseline",
    "baseline_path",
    type=click.Path(exists=True),
    default=None,
    help="Path to a bqguard baseline JSON file (suppresses legacy findings, blocks only new ones).",
)
@click.option(
    "--jobs-cost",
    "jobs_cost_path",
    type=click.Path(exists=True),
    default=None,
    help="Path to offline CSV/JSON export from INFORMATION_SCHEMA.JOBS or system.billing to rank findings by real spend.",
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
    "--runs-per-month",
    type=int,
    default=None,
    help="Expected monthly runs per query for projected savings (default: 30; e.g., 720 for hourly).",
)
@click.option(
    "--max-pr-monthly-increase-usd",
    type=float,
    default=None,
    help="Fail PR if projected monthly cost increase vs --base-ref exceeds this USD ceiling.",
)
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
    type=click.Choice(
        ["terminal", "markdown", "json", "sarif", "gitlab", "github-review"],
        case_sensitive=False,
    ),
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
    preset: str | None,
    metadata_path: str | None,
    baseline_path: str | None,
    jobs_cost_path: str | None,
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
    runs_per_month: int | None,
    max_pr_monthly_increase_usd: float | None,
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
    if preset:
        apply_preset(cfg, preset.lower())  # type: ignore[arg-type]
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
    if runs_per_month is not None and runs_per_month > 0:
        cfg.cost.runs_per_month = runs_per_month
    if max_pr_monthly_increase_usd is not None:
        cfg.cost.max_pr_monthly_increase_usd = max_pr_monthly_increase_usd

    fix_mode: Literal["off", "dry-run", "apply"] = (
        "dry-run" if fix_dry_run else ("apply" if fix else "off")
    )
    req = CheckRequest(
        paths=list(paths),
        dbt_dir=dbt_dir,
        dbt_models=set(dbt_models) if dbt_models else None,
        metadata_path=metadata_path,
        baseline_path=baseline_path,
        jobs_cost_path=jobs_cost_path,
        changed_only=use_changed_only,
        base_ref=base_ref,
        fix=fix_mode,
        dry_run_cost=dry_run,
    )

    try:
        outcome = run_check(cfg, req)
    except BQGuardError as exc:
        raise click.ClickException(str(exc)) from exc

    if outcome.summary.total_queries == 0:
        click.echo("No matching SQL queries found to analyze.")
        sys.exit(0)

    fmt = output_format.lower()
    is_machine_fmt = fmt in ("json", "sarif", "gitlab", "github-review")

    if fix_mode != "off":
        cyan = "" if (no_color or is_machine_fmt) else Fore.CYAN
        green = "" if (no_color or is_machine_fmt) else Fore.GREEN
        reset = "" if (no_color or is_machine_fmt) else Style.RESET_ALL
        any_fix = False
        for res in outcome.fix_results:
            if not res.changed:
                continue
            any_fix = True
            mode_label = "DRY-RUN FIX" if fix_mode == "dry-run" else "FIXED"
            click.echo(f"{cyan}[{mode_label}]{reset} {res.source_path}", err=is_machine_fmt)
            for change in res.changes:
                click.echo(f"  {green}+{reset} {change}", err=is_machine_fmt)
            if fix_mode == "dry-run":
                click.echo(res.unified_diff(), err=is_machine_fmt)
        if not any_fix:
            click.echo("No auto-fixable issues (BQ003/BQ005) found.", err=is_machine_fmt)

    if fmt == "markdown":
        rendered = render_markdown(outcome.summary)
    elif fmt == "json":
        rendered = render_json(outcome.summary)
    elif fmt == "sarif":
        rendered = render_sarif(outcome.summary)
    elif fmt == "gitlab":
        rendered = render_gitlab(outcome.summary)
    elif fmt == "github-review":
        rendered = render_github_review(outcome.summary)
    else:
        rendered = render_terminal(outcome.summary, use_color=not no_color)

    if output_file:
        out_path = Path(output_file)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        click.echo(f"Report written to {out_path}")
    else:
        click.echo(rendered)

    sys.exit(0 if outcome.summary.passed else 1)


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
    for spec in RULE_SPECS:
        tag = " [auto-fix]" if spec.autofix else ""
        click.echo(f"  {spec.id}  ({spec.name}){tag}")
        click.echo(f"         {spec.description}")


@main.command("baseline")
@click.argument("paths", nargs=-1, type=click.Path(exists=True))
@click.option("-c", "--config", "config_path", type=click.Path(exists=True), default=None)
@click.option(
    "-d",
    "--dialect",
    type=click.Choice(["bigquery", "snowflake", "databricks"], case_sensitive=False),
    default=None,
)
@click.option("-m", "--metadata", "metadata_path", type=click.Path(exists=True), default=None)
@click.option("--dbt-dir", type=click.Path(exists=True), default=None)
@click.option(
    "-o",
    "--output",
    "output_file",
    type=click.Path(),
    default=".bqguard-baseline.json",
    show_default=True,
    help="Output path for the generated baseline JSON file.",
)
def generate_baseline(
    paths: tuple[str, ...],
    config_path: str | None,
    dialect: str | None,
    metadata_path: str | None,
    dbt_dir: str | None,
    output_file: str,
) -> None:
    """Snapshot current violations into a baseline file so CI blocks only newly introduced issues."""
    if not paths and not dbt_dir:
        raise click.UsageError("Provide at least one SQL file/directory path or `--dbt-dir`.")

    cfg = load_config(config_path)
    if dialect:
        cfg.dialect = dialect.lower()  # type: ignore[assignment]

    req = CheckRequest(paths=list(paths), dbt_dir=dbt_dir, metadata_path=metadata_path)
    try:
        outcome = run_check(cfg, req)
    except BQGuardError as exc:
        raise click.ClickException(str(exc)) from exc

    baseline = save_baseline(outcome.summary, output_file)
    total = sum(e.count for e in baseline.entries)
    click.echo(f"Baseline written to {output_file} ({total} finding(s) across {len(baseline.entries)} fingerprint(s)).")


@main.command("explain-snowflake")
@click.argument("explain_file", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "-f",
    "--format",
    "output_format",
    type=click.Choice(["terminal", "json"], case_sensitive=False),
    default="terminal",
    show_default=True,
    help="Output format.",
)
def explain_snowflake(explain_file: str, output_format: str) -> None:
    """Analyze a Snowflake EXPLAIN (JSON or TEXT) plan for micro-partition pruning efficiency."""
    import json

    from bqguard.adapters import get_adapter

    text = Path(explain_file).read_text(encoding="utf-8")
    report = get_adapter("snowflake").analyze_explain(text)
    if report is None:
        raise click.ClickException(
            "Could not parse Snowflake partition pruning stats (`partitionsAssigned` / `partitionsTotal`)."
        )

    if output_format.lower() == "json":
        click.echo(json.dumps(report.model_dump(mode="json"), indent=2))
    else:
        pruned_pct = round(report.pruned_ratio * 100.0, 1)
        click.echo(
            f"Snowflake EXPLAIN Pruning: {report.partitions_assigned}/{report.partitions_total} "
            f"partitions scanned ({report.scanned_pct}% scanned, {pruned_pct}% pruned)"
        )
        if report.bytes_assigned is not None:
            click.echo(f"Bytes Assigned: {report.bytes_assigned / (1024**3):,.2f} GB")
        if report.pruning_warning:
            click.echo(f"[WARN] {report.pruning_warning}")

    if report.pruning_warning:
        sys.exit(1)


@main.command("explain-databricks")
@click.argument("detail_file", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "-f",
    "--format",
    "output_format",
    type=click.Choice(["terminal", "json"], case_sensitive=False),
    default="terminal",
    show_default=True,
    help="Output format.",
)
def explain_databricks(detail_file: str, output_format: str) -> None:
    """Analyze Databricks `DESCRIBE DETAIL <table>` (JSON or text) for Delta Lake small files & clustering health."""
    import json

    from bqguard.adapters import DatabricksAdapter, get_adapter

    text = Path(detail_file).read_text(encoding="utf-8")
    adapter = get_adapter("databricks")
    assert isinstance(adapter, DatabricksAdapter)
    report = adapter.analyze_describe_detail(text)
    if report is None:
        raise click.ClickException(
            "Could not parse Databricks DESCRIBE DETAIL stats (`numFiles` / `sizeInBytes`)."
        )

    if output_format.lower() == "json":
        click.echo(json.dumps(report.model_dump(mode="json"), indent=2))
    else:
        lbl = report.table_name or "Delta table"
        click.echo(
            f"Databricks Delta Health ({lbl}): {report.size_gb:,.2f} GB across "
            f"{report.num_files:,} file(s) (avg {report.avg_file_size_mb:.1f} MB/file)"
        )
        if report.clustering_columns:
            click.echo(f"Clustering Columns: {', '.join(report.clustering_columns)}")
        if report.partition_columns:
            click.echo(f"Partition Columns: {', '.join(report.partition_columns)}")
        for w in report.warnings:
            click.echo(f"[WARN] {w}")

    if report.warnings:
        sys.exit(1)


@main.command("ui")
@click.option("--host", default="127.0.0.1", show_default=True, help="Host interface to bind.")
@click.option("--port", type=int, default=8765, show_default=True, help="Local port for the playground.")
@click.option("--no-open", is_flag=True, default=False, help="Do not automatically open the browser.")
def web_ui(host: str, port: int, no_open: bool) -> None:
    """Launch the local interactive SQL Cost & Performance Web Playground."""
    from bqguard.web.server import run_web_ui

    run_web_ui(host=host, port=port, open_browser=not no_open)


@main.command("mcp")
def mcp_serve() -> None:
    """Run the bqguard Model Context Protocol (MCP) server over stdio for AI coding agents."""
    from bqguard.mcp_server import run_mcp_stdio

    run_mcp_stdio()


if __name__ == "__main__":
    main()
