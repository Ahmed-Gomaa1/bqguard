"""Machine-readable JSON reporter for CI pipelines and IDE extensions."""

from __future__ import annotations

import json

from bqguard.models import AnalysisSummary


def render_json(summary: AnalysisSummary) -> str:
    """Serialize an AnalysisSummary into formatted JSON."""
    payload = summary.model_dump(mode="json")
    payload["summary"] = {
        "passed": summary.passed,
        "total_queries": summary.total_queries,
        "total_errors": summary.total_errors,
        "total_warnings": summary.total_warnings,
        "total_gb_processed": summary.total_gb_processed,
        "total_estimated_cost_usd": summary.total_estimated_cost_usd,
        "total_estimated_savings_per_run_usd": summary.total_estimated_savings_per_run_usd,
        "total_estimated_monthly_savings_usd": summary.total_estimated_monthly_savings_usd,
        "runs_per_month": summary.runs_per_month,
        "pr_cost_diff": (
            summary.pr_cost_diff.model_dump(mode="json") if summary.pr_cost_diff else None
        ),
        "pr_budget_exceeded_error": summary.pr_budget_exceeded_error,
        "baseline_suppressed_count": summary.baseline_suppressed_count,
        "inline_ignored_count": summary.total_inline_ignored,
        "metadata_age_days": summary.metadata_age_days,
        "metadata_generated_at": summary.metadata_generated_at,
        "metadata_warning": summary.metadata_warning,
    }
    return json.dumps(payload, indent=2) + "\n"
