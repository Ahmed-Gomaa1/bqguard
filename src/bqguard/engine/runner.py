"""Main analysis runner coordinating AST rules, ignores, and optional Dry Run."""

from __future__ import annotations

from typing import TYPE_CHECKING

from bqguard.engine.parser import parse_sql
from bqguard.estimators.bigquery_dryrun import CostEstimator
from bqguard.loaders.sql_loader import has_uncompiled_jinja
from bqguard.models import (
    AnalysisSummary,
    CostEstimate,
    Finding,
    MetadataCatalog,
    QueryReport,
    QueryTarget,
    Severity,
)
from bqguard.rules.base import BaseRule, RuleContext
from bqguard.rules.builtin import ALL_RULES
from bqguard.rules.specs import SPECS_BY_ID

if TYPE_CHECKING:
    from bqguard.config import BQGuardConfig


class AnalysisEngine:
    """Executes static AST rules and optional BigQuery Dry Run cost checks."""

    def __init__(
        self,
        config: BQGuardConfig | None = None,
        catalog: MetadataCatalog | None = None,
        rules: list[BaseRule] | None = None,
        estimator: CostEstimator | None = None,
        jobs_cost_map: dict[str, float] | None = None,
    ) -> None:
        if config is None:
            from bqguard.config import BQGuardConfig

            config = BQGuardConfig()
        self.config = config
        self.catalog = catalog or MetadataCatalog()
        self.rules = rules if rules is not None else list(ALL_RULES)
        self.estimator = estimator
        self.jobs_cost_map = jobs_cost_map or {}

    def analyze_target(self, target: QueryTarget) -> QueryReport:
        """Analyze a single SQL query or compiled dbt model."""
        # Guardrail against raw uncompiled dbt Jinja files passed without --dbt-dir
        if target.source_type == "sql" and has_uncompiled_jinja(target.sql):
            return QueryReport(
                target=target,
                parse_error=(
                    "Detected uncompiled Jinja/dbt template syntax (`{{ ... }}` or `{% ... %}`). "
                    "Run `dbt compile` and pass `--dbt-dir <project_root>` instead of raw model files."
                ),
            )

        parsed = parse_sql(target.sql, dialect=self.config.dialect)
        if parsed.parse_error:
            return QueryReport(target=target, parse_error=parsed.parse_error)

        findings: list[Finding] = []
        ignored_rules: list[str] = []
        for expr in parsed.expressions:
            ctx = RuleContext(
                target=target,
                parsed=parsed,
                expression=expr,
                catalog=self.catalog,
                config=self.config,
            )
            for rule in self.rules:
                if not self.config.is_rule_enabled(rule.rule_id):
                    continue
                for finding in rule.check(ctx):
                    if parsed.ignores.is_ignored(finding.rule_id, finding.line):
                        ignored_rules.append(finding.rule_id)
                        continue
                    findings.append(finding)

        cost_estimate: CostEstimate | None = None
        if self.estimator is not None:
            cost_estimate = self.estimator.estimate(target.sql)
            cost_finding = self._evaluate_cost_threshold(target, cost_estimate)
            if cost_finding is not None:
                if parsed.ignores.is_ignored("BQ008", 1):
                    ignored_rules.append("BQ008")
                else:
                    findings.append(cost_finding)

        # Enrich findings with confidence scores, adapter cost estimates, and historical JOBS spend
        self._attach_confidence(findings)
        self._attach_cost_estimates(findings)
        self._attach_historical_costs(findings)

        # Sort findings deterministically: highest historical cost first (if provided),
        # then severity (error -> warning -> info), highest estimated savings, line, rule_id
        sev_rank = {Severity.ERROR: 0, Severity.WARNING: 1, Severity.INFO: 2, Severity.OFF: 3}
        findings.sort(
            key=lambda f: (
                -(f.historical_cost_usd or 0.0),
                sev_rank.get(f.severity, 9),
                -(f.estimated_savings_per_run_usd or 0.0),
                f.line or 0,
                f.rule_id,
            )
        )

        # Precompute non-destructive surgical fix preview for PR suggestion blocks
        suggested_fix_sql: str | None = None
        suggested_fix_diff: str | None = None
        suggested_fix_changes: list[str] = []
        if target.source_type == "sql" and any(f.rule_id in ("BQ003", "BQ005") for f in findings):
            from bqguard.engine.fixer import SQLAutoFixer

            fix_res = SQLAutoFixer(config=self.config, catalog=self.catalog).fix_target(target)
            if fix_res.changed:
                suggested_fix_sql = fix_res.fixed_sql
                suggested_fix_diff = fix_res.unified_diff()
                suggested_fix_changes = fix_res.changes

        return QueryReport(
            target=target,
            findings=findings,
            cost_estimate=cost_estimate,
            inline_ignored_count=len(ignored_rules),
            inline_ignored_rules=sorted(set(ignored_rules)),
            suggested_fix_sql=suggested_fix_sql,
            suggested_fix_diff=suggested_fix_diff,
            suggested_fix_changes=suggested_fix_changes,
        )

    def analyze_many(self, targets: list[QueryTarget]) -> AnalysisSummary:
        reports = [self.analyze_target(t) for t in targets]
        return AnalysisSummary(
            reports=reports,
            fail_on=self.config.fail_on,
            runs_per_month=self.config.cost.runs_per_month,
        )

    def _attach_confidence(self, findings: list[Finding]) -> None:
        """Assign high/medium/low confidence to each finding based on metadata backing."""
        for finding in findings:
            if finding.rule_id in ("BQ005", "BQ006", "BQ008", "BQ010", "BQ012", "BQ015"):
                finding.confidence = "high"
                continue
            meta = self.catalog.lookup(finding.table) if finding.table else None
            if meta is not None and meta.size_gb > 0:
                finding.confidence = "high"
            elif finding.severity == Severity.ERROR:
                finding.confidence = "medium"
            else:
                finding.confidence = "medium" if finding.table else "low"

    def _attach_historical_costs(self, findings: list[Finding]) -> None:
        """Attach historical USD spend from INFORMATION_SCHEMA.JOBS / system.billing when available."""
        if not self.jobs_cost_map:
            return
        from bqguard.models import normalize_table_name

        for finding in findings:
            if not finding.table:
                continue
            norm = normalize_table_name(finding.table)
            usd = self.jobs_cost_map.get(norm)
            if usd is None:
                # Suffix match (e.g. `dataset.table` vs `project.dataset.table`)
                matches = [
                    v
                    for k, v in self.jobs_cost_map.items()
                    if k.endswith(f".{norm}") or norm.endswith(f".{k}")
                ]
                if len(matches) == 1:
                    usd = matches[0]
            if usd is not None:
                finding.historical_cost_usd = usd

    def _attach_cost_estimates(self, findings: list[Finding]) -> None:
        """Attach conservative adapter-driven before/after USD cost estimates to findings."""
        from bqguard.adapters import get_adapter

        adapter = get_adapter(self.config.dialect)
        price_per_tb = self.config.cost.price_per_tb_usd
        for finding in findings:
            if not finding.table:
                continue
            meta = self.catalog.lookup(finding.table)
            if meta is None or meta.size_gb <= 0:
                continue

            est = adapter.estimate_finding_cost(finding, meta, price_per_tb_usd=price_per_tb)
            if est is not None:
                before_usd, after_usd = est
                savings_usd = round(max(0.0, before_usd - after_usd), 4)
                finding.estimated_cost_before_usd = before_usd
                finding.estimated_cost_after_usd = after_usd
                finding.estimated_savings_per_run_usd = savings_usd

    def estimate_report_static_cost_usd(self, report: QueryReport) -> float:
        """Estimate a query's current per-run USD cost from metadata and its AST findings."""
        if report.parse_error:
            return 0.0
        from sqlglot import exp

        from bqguard.adapters import get_adapter
        from bqguard.engine.parser import get_cte_names, table_full_name

        parsed = parse_sql(report.target.sql, dialect=self.config.dialect)
        if parsed.parse_error or not parsed.expressions:
            return 0.0

        adapter = get_adapter(self.config.dialect)
        price_per_tb = self.config.cost.price_per_tb_usd

        # Collect distinct physical tables referenced in the query
        physical_metas = {}
        for expr in parsed.expressions:
            cte_names = get_cte_names(expr)
            for tbl in expr.find_all(exp.Table):
                fqn = table_full_name(tbl)
                if not fqn or fqn in cte_names:
                    continue
                meta = self.catalog.lookup(fqn)
                if meta is not None and meta.size_gb > 0:
                    physical_metas[meta.normalized_name] = meta

        # Map rule IDs hitting each normalized table
        rules_by_table: dict[str, set[str]] = {}
        for f in report.findings:
            if f.table:
                meta = self.catalog.lookup(f.table)
                key = meta.normalized_name if meta else f.table.lower()
                rules_by_table.setdefault(key, set()).add(f.rule_id)

        total_gb = 0.0
        for key, meta in physical_metas.items():
            table_rules = rules_by_table.get(key, set())
            has_full_scan_issue = bool(table_rules & {"BQ002", "BQ003", "BQ009"})
            has_select_star = "BQ001" in table_rules

            if has_full_scan_issue:
                scan_gb = meta.size_gb
            elif meta.normalized_partition_column:
                scan_gb = meta.size_gb / 30.0
            else:
                scan_gb = meta.size_gb

            if not has_select_star:
                scan_gb *= 0.5
            if "BQ011" in table_rules:
                scan_gb *= 2.0

            total_gb += scan_gb

        return adapter.gb_to_usd(total_gb, price_per_tb_usd=price_per_tb)

    def _evaluate_cost_threshold(
        self,
        target: QueryTarget,
        estimate: CostEstimate,
    ) -> Finding | None:
        if estimate.error or not self.config.is_rule_enabled("BQ008"):
            return None

        bq008 = SPECS_BY_ID["BQ008"]
        cost_cfg = self.config.cost
        base_sev = self.config.get_rule_severity(bq008.id, bq008.default_severity)

        if cost_cfg.max_cost_usd is not None and estimate.estimated_cost_usd > cost_cfg.max_cost_usd:
            return Finding(
                rule_id=bq008.id,
                rule_name=bq008.name,
                severity=base_sev,
                message=(
                    f"BigQuery Dry Run estimates `{estimate.gb_processed:,.2f} GB` scanned "
                    f"(~`${estimate.estimated_cost_usd:,.2f}`/run), exceeding `max_cost_usd` "
                    f"(`${cost_cfg.max_cost_usd:,.2f}`)."
                ),
                suggestion=(
                    "Narrow the partition date range, select fewer columns, or pre-aggregate "
                    "into an incremental materialized/dbt table."
                ),
                source_path=target.source_path,
                line=1,
            )

        if cost_cfg.max_gb_scanned is not None and estimate.gb_processed > cost_cfg.max_gb_scanned:
            return Finding(
                rule_id=bq008.id,
                rule_name=bq008.name,
                severity=base_sev,
                message=(
                    f"BigQuery Dry Run estimates `{estimate.gb_processed:,.2f} GB` scanned, "
                    f"exceeding `max_gb_scanned` (`{cost_cfg.max_gb_scanned:,.2f} GB`)."
                ),
                suggestion="Add tighter partition/cluster filters or reduce selected columns.",
                source_path=target.source_path,
                line=1,
            )

        if cost_cfg.warn_cost_usd is not None and estimate.estimated_cost_usd > cost_cfg.warn_cost_usd:
            return Finding(
                rule_id=bq008.id,
                rule_name=bq008.name,
                severity=Severity.WARNING,
                message=(
                    f"BigQuery Dry Run estimates `{estimate.gb_processed:,.2f} GB` scanned "
                    f"(~`${estimate.estimated_cost_usd:,.2f}`/run), exceeding `warn_cost_usd` "
                    f"(`${cost_cfg.warn_cost_usd:,.2f}`)."
                ),
                suggestion="Review partition pruning and column selection before scheduling frequently.",
                source_path=target.source_path,
                line=1,
            )

        return None
