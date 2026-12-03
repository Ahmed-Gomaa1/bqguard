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
    ) -> None:
        if config is None:
            from bqguard.config import BQGuardConfig

            config = BQGuardConfig()
        self.config = config
        self.catalog = catalog or MetadataCatalog()
        self.rules = rules if rules is not None else list(ALL_RULES)
        self.estimator = estimator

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

        # Sort findings deterministically by severity (error -> warning -> info), line, rule_id
        sev_rank = {Severity.ERROR: 0, Severity.WARNING: 1, Severity.INFO: 2, Severity.OFF: 3}
        findings.sort(key=lambda f: (sev_rank.get(f.severity, 9), f.line or 0, f.rule_id))

        return QueryReport(
            target=target,
            findings=findings,
            cost_estimate=cost_estimate,
            inline_ignored_count=len(ignored_rules),
            inline_ignored_rules=sorted(set(ignored_rules)),
        )

    def analyze_many(self, targets: list[QueryTarget]) -> AnalysisSummary:
        reports = [self.analyze_target(t) for t in targets]
        return AnalysisSummary(reports=reports, fail_on=self.config.fail_on)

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
