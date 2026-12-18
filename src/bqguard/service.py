"""Application service layer shared by the CLI and the local web playground."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from bqguard.baseline import apply_baseline, load_baseline
from bqguard.config import BQGuardConfig, SupportedDialect
from bqguard.engine.fixer import FixResult, SQLAutoFixer
from bqguard.engine.runner import AnalysisEngine
from bqguard.estimators.bigquery_dryrun import BigQueryDryRunEstimator
from bqguard.loaders.dbt_loader import load_dbt_project
from bqguard.loaders.git_loader import (
    GitError,
    filter_targets_by_changed_files,
    get_changed_sql_files,
    get_file_at_ref,
)
from bqguard.loaders.metadata_loader import load_metadata_file, load_metadata_text
from bqguard.loaders.sql_loader import load_sql_targets
from bqguard.models import AnalysisSummary, CostDiff, MetadataCatalog, QueryTarget
from bqguard.reporters.markdown import render_markdown


class BQGuardError(Exception):
    """Domain/user error raised by bqguard service workflows."""


@dataclass
class CheckRequest:
    """Parameters describing a CLI or programmatic bqguard check run."""

    paths: list[str] = field(default_factory=list)
    dbt_dir: str | None = None
    dbt_models: set[str] | None = None
    metadata_path: str | None = None
    baseline_path: str | None = None
    jobs_cost_path: str | None = None
    changed_only: bool = False
    base_ref: str | None = None
    fix: Literal["off", "dry-run", "apply"] = "off"
    dry_run_cost: bool = False


@dataclass
class CheckOutcome:
    """Result of running optional auto-fixes followed by rule/cost analysis."""

    summary: AnalysisSummary
    fix_results: list[FixResult] = field(default_factory=list)


def _normalize_dialect(dialect: str) -> SupportedDialect:
    low = str(dialect).lower()
    if low in ("bigquery", "snowflake", "databricks"):
        return low  # type: ignore[return-value]
    return "bigquery"


def build_catalog(cfg: BQGuardConfig, metadata_path: str | None = None) -> MetadataCatalog:
    """Load an offline metadata catalog from CLI path or config default."""
    catalog = MetadataCatalog()
    effective_meta_path = metadata_path or cfg.metadata_path
    if effective_meta_path:
        meta_file = Path(effective_meta_path)
        if meta_file.exists():
            catalog.merge(load_metadata_file(meta_file))
        elif metadata_path:
            raise BQGuardError(f"Metadata file not found: {metadata_path}")
    return catalog


def _is_compiled_dbt_project(path: Path) -> bool:
    """Return True if *path* is a compiled dbt project root with target/manifest.json."""
    return (
        path.is_dir()
        and (path / "dbt_project.yml").is_file()
        and (path / "target" / "manifest.json").is_file()
    )


def collect_targets(
    cfg: BQGuardConfig,
    req: CheckRequest,
    catalog: MetadataCatalog,
) -> list[QueryTarget]:
    """Collect SQL and compiled dbt targets, applying git --changed-only filtering when requested."""
    use_changed_only = req.changed_only or bool(req.base_ref)
    changed_files: set[Path] | None = None

    if use_changed_only:
        git_cwd = Path(req.paths[0]) if req.paths else (Path(req.dbt_dir) if req.dbt_dir else Path("."))
        if git_cwd.is_file():
            git_cwd = git_cwd.parent
        try:
            changed_files = get_changed_sql_files(cwd=git_cwd, base_ref=req.base_ref)
        except GitError as exc:
            raise BQGuardError(f"--changed-only failed: {exc}") from exc

    targets: list[QueryTarget] = []
    effective_dbt_dir = req.dbt_dir
    auto_dbt_dirs: list[Path] = []
    raw_sql_paths: list[str] = []

    if req.paths:
        for raw_p in req.paths:
            p = Path(raw_p)
            if not req.dbt_dir and _is_compiled_dbt_project(p):
                auto_dbt_dirs.append(p)
            else:
                raw_sql_paths.append(raw_p)
        if raw_sql_paths:
            targets.extend(load_sql_targets(raw_sql_paths, ignore_paths=cfg.ignore_paths))
    elif use_changed_only and not req.dbt_dir and changed_files:
        targets.extend(load_sql_targets(sorted(changed_files), ignore_paths=cfg.ignore_paths))

    if effective_dbt_dir:
        dbt_targets, dbt_catalog = load_dbt_project(effective_dbt_dir, models_filter=req.dbt_models)
        targets.extend(dbt_targets)
        catalog.merge(dbt_catalog)
    elif auto_dbt_dirs:
        effective_dbt_dir = str(auto_dbt_dirs[0])
        for dbt_dir in auto_dbt_dirs:
            dbt_targets, dbt_catalog = load_dbt_project(dbt_dir, models_filter=req.dbt_models)
            targets.extend(dbt_targets)
            catalog.merge(dbt_catalog)

    if use_changed_only and changed_files is not None:
        targets = filter_targets_by_changed_files(targets, changed_files, dbt_dir=effective_dbt_dir)

    return targets


def check_metadata_freshness(cfg: BQGuardConfig, catalog: MetadataCatalog) -> str | None:
    """Check whether the loaded metadata snapshot exceeds `max_metadata_age_days`."""
    if cfg.max_metadata_age_days is None or len(catalog) == 0:
        return None
    age = catalog.age_days()
    if age is None:
        return None
    if age > cfg.max_metadata_age_days:
        msg = (
            f"Metadata snapshot is {age} days old (generated_at: {catalog.generated_at}, "
            f"max_metadata_age_days: {cfg.max_metadata_age_days}). "
            f"Refresh it with `bqguard sync-sql`."
        )
        if cfg.fail_on_stale_metadata:
            raise BQGuardError(msg)
        return msg
    return None


def run_check(cfg: BQGuardConfig, req: CheckRequest) -> CheckOutcome:
    """Execute the full check pipeline: metadata, target loading, optional fix, and analysis."""
    catalog = build_catalog(cfg, req.metadata_path)
    metadata_warning = check_metadata_freshness(cfg, catalog)
    targets = collect_targets(cfg, req, catalog)

    if not targets:
        return CheckOutcome(
            summary=AnalysisSummary(
                reports=[],
                fail_on=cfg.fail_on,
                metadata_warning=metadata_warning,
            ),
            fix_results=[],
        )

    fix_results: list[FixResult] = []
    if req.fix != "off":
        fixer = SQLAutoFixer(config=cfg, catalog=catalog)
        updated_targets: list[QueryTarget] = []
        for target in targets:
            res = fixer.fix_target(target)
            fix_results.append(res)
            if res.changed and req.fix == "apply":
                Path(target.source_path).write_text(res.fixed_sql, encoding="utf-8")
                updated_targets.append(target.model_copy(update={"sql": res.fixed_sql}))
            else:
                updated_targets.append(target)
        targets = updated_targets

    if req.dry_run_cost and cfg.dialect != "bigquery":
        raise BQGuardError("--dry-run is currently supported for `--dialect bigquery` only.")

    jobs_cost_map: dict[str, float] = {}
    if req.jobs_cost_path:
        from bqguard.loaders.jobs_loader import load_jobs_cost_map

        try:
            jobs_cost_map = load_jobs_cost_map(
                req.jobs_cost_path, price_per_tb_usd=cfg.cost.price_per_tb_usd
            )
        except FileNotFoundError as exc:
            raise BQGuardError(str(exc)) from exc

    estimator = BigQueryDryRunEstimator(cfg.cost) if req.dry_run_cost else None
    engine = AnalysisEngine(
        config=cfg,
        catalog=catalog,
        estimator=estimator,
        jobs_cost_map=jobs_cost_map,
    )
    summary = engine.analyze_many(targets)
    summary.metadata_warning = metadata_warning
    summary.metadata_age_days = catalog.age_days()
    summary.metadata_generated_at = catalog.generated_at
    summary.zero_config_mode = len(catalog) == 0
    if not req.dbt_dir and req.paths:
        for raw_p in req.paths:
            if _is_compiled_dbt_project(Path(raw_p)):
                summary.auto_detected_dbt_dir = str(Path(raw_p))
                break

    # Compute main vs. PR Cost Diff when --base-ref is supplied and metadata is loaded
    if req.base_ref and len(catalog) > 0:
        total_base_usd = 0.0
        total_head_usd = 0.0
        compared_any = False
        for report in summary.reports:
            if report.target.source_type != "sql":
                continue
            base_sql = get_file_at_ref(report.target.source_path, req.base_ref)
            if base_sql is None:
                continue
            base_report = engine.analyze_target(
                QueryTarget(source_path=report.target.source_path, sql=base_sql)
            )
            base_usd = engine.estimate_report_static_cost_usd(base_report)
            head_usd = engine.estimate_report_static_cost_usd(report)
            if base_usd == 0.0 and head_usd == 0.0:
                continue
            delta_usd = round(head_usd - base_usd, 4)
            delta_pct = round(((head_usd - base_usd) / base_usd) * 100.0, 1) if base_usd > 0 else None
            report.cost_diff = CostDiff(
                base_ref=req.base_ref,
                base_estimated_cost_usd=base_usd,
                head_estimated_cost_usd=head_usd,
                delta_usd=delta_usd,
                delta_pct=delta_pct,
            )
            total_base_usd += base_usd
            total_head_usd += head_usd
            compared_any = True

        if compared_any:
            total_base_usd = round(total_base_usd, 4)
            total_head_usd = round(total_head_usd, 4)
            total_delta = round(total_head_usd - total_base_usd, 4)
            total_pct = (
                round(((total_head_usd - total_base_usd) / total_base_usd) * 100.0, 1)
                if total_base_usd > 0
                else None
            )
            summary.pr_cost_diff = CostDiff(
                base_ref=req.base_ref,
                base_estimated_cost_usd=total_base_usd,
                head_estimated_cost_usd=total_head_usd,
                delta_usd=total_delta,
                delta_pct=total_pct,
            )
            if cfg.cost.max_pr_monthly_increase_usd is not None:
                monthly_delta = round(total_delta * summary.runs_per_month, 2)
                if monthly_delta > cfg.cost.max_pr_monthly_increase_usd:
                    summary.pr_budget_exceeded_error = (
                        f"PR increases projected monthly spend by +${monthly_delta:,.2f}/mo "
                        f"(at {summary.runs_per_month} runs/mo), exceeding PR budget ceiling "
                        f"(${cfg.cost.max_pr_monthly_increase_usd:,.2f}/mo)."
                    )

    if req.baseline_path:
        try:
            baseline = load_baseline(req.baseline_path)
        except FileNotFoundError as exc:
            raise BQGuardError(str(exc)) from exc
        summary = apply_baseline(summary, baseline)

    return CheckOutcome(summary=summary, fix_results=fix_results)


def analyze_sql_text(
    sql: str,
    dialect: str = "bigquery",
    metadata_yaml: str = "",
    min_table_size_gb: float = 1.0,
) -> dict[str, Any]:
    """Analyze an in-memory SQL query string and return a structured report dictionary."""
    norm_dialect = _normalize_dialect(dialect)
    catalog = load_metadata_text(metadata_yaml, fmt="yaml")
    cfg = BQGuardConfig(dialect=norm_dialect, min_table_size_gb=min_table_size_gb)
    engine = AnalysisEngine(config=cfg, catalog=catalog)
    summary = engine.analyze_many([QueryTarget(source_path="playground.sql", sql=sql.strip())])
    report = summary.reports[0]

    return {
        "passed": summary.passed,
        "dialect": norm_dialect,
        "error_count": summary.total_errors,
        "warning_count": summary.total_warnings,
        "parse_error": report.parse_error,
        "findings": [f.model_dump(mode="json") for f in report.findings],
        "markdown": render_markdown(summary),
    }


def fix_sql_text(
    sql: str,
    dialect: str = "bigquery",
    metadata_yaml: str = "",
    min_table_size_gb: float = 1.0,
) -> dict[str, Any]:
    """Run safe AST auto-fix on an in-memory SQL query string."""
    norm_dialect = _normalize_dialect(dialect)
    catalog = load_metadata_text(metadata_yaml, fmt="yaml")
    cfg = BQGuardConfig(dialect=norm_dialect, min_table_size_gb=min_table_size_gb)
    fixer = SQLAutoFixer(config=cfg, catalog=catalog)
    res = fixer.fix_target(QueryTarget(source_path="playground.sql", sql=sql.strip()))

    return {
        "changed": res.changed,
        "changes": res.changes,
        "fixed_sql": res.fixed_sql,
        "diff": res.unified_diff(),
        "skipped_reason": res.skipped_reason,
        "strategy": res.strategy,
    }
