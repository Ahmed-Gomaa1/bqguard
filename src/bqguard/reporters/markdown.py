"""GitHub Pull Request Markdown comment reporter."""

from __future__ import annotations

from bqguard.models import AnalysisSummary, CostEstimate, Severity


def _escape_md(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _format_scan(est: CostEstimate) -> str:
    if est.tb_processed >= 1.0:
        return f"{est.tb_processed:.2f} TB"
    if est.gb_processed >= 1.0:
        return f"{est.gb_processed:,.2f} GB"
    return f"{est.bytes_processed / (1024**2):,.2f} MB"


def _sev_icon(sev: Severity) -> str:
    if sev == Severity.ERROR:
        return "ERROR"
    if sev == Severity.WARNING:
        return "WARN"
    return "INFO"


def render_markdown(summary: AnalysisSummary) -> str:
    """Render an AnalysisSummary as a clean GitHub PR comment in Markdown."""
    status = "PASSED" if summary.passed else "FAILED"
    lines: list[str] = [
        "<!-- bqguard-pr-report -->",
        "## bqguard — BigQuery Cost & Performance Report",
        "",
        f"**Status:** `{status}` | **Queries:** `{summary.total_queries}` | "
        f"**Errors:** `{summary.total_errors}` | **Warnings:** `{summary.total_warnings}`",
    ]
    if summary.baseline_suppressed_count > 0:
        lines.append(f"**Suppressed by Baseline:** `{summary.baseline_suppressed_count}`")
    if summary.total_inline_ignored > 0:
        lines.append(f"**Suppressed by Inline Ignore:** `{summary.total_inline_ignored}`")
    if summary.metadata_age_days is not None:
        lines.append(
            f"**Metadata Snapshot Age:** `{summary.metadata_age_days}d` "
            f"(`{summary.metadata_generated_at}`)"
        )
    if summary.metadata_warning:
        lines.append(f"\n> **Metadata Warning:** {_escape_md(summary.metadata_warning)}")

    if summary.total_gb_processed > 0 or summary.total_estimated_cost_usd > 0:
        lines.append(
            f"**Total Estimated Scan (Dry Run):** `{summary.total_gb_processed:,.2f} GB` "
            f"(~`${summary.total_estimated_cost_usd:,.4f}` / run)"
        )

    lines.append("")

    for report in summary.reports:
        has_issues = bool(report.findings or report.parse_error)
        file_badge = "FAIL" if (report.error_count > 0 or report.parse_error) else ("WARN" if report.warning_count > 0 else "PASS")
        lines.append(f"### `{report.target.source_path}` — `{file_badge}`")

        if report.cost_estimate is not None:
            if report.cost_estimate.error:
                lines.append(f"> **Dry Run:** {_escape_md(report.cost_estimate.error)}")
            else:
                lines.append(
                    f"> **Estimated Scan:** `{_format_scan(report.cost_estimate)}` "
                    f"(~`${report.cost_estimate.estimated_cost_usd:,.4f}` / run)"
                )

        if report.parse_error:
            lines.append(f"\n> **Parse Error:** {_escape_md(report.parse_error)}\n")
            continue

        if not has_issues:
            lines.append("\nNo cost or performance issues detected.\n")
            continue

        lines.append("")
        lines.append("| Severity | Rule | Line | Finding | Suggested Fix |")
        lines.append("| :--- | :--- | :---: | :--- | :--- |")
        for f in report.findings:
            loc = str(f.line) if f.line is not None else "-"
            lines.append(
                f"| `{_sev_icon(f.severity)}` | `{f.rule_id}` | {loc} | "
                f"{_escape_md(f.message)} | {_escape_md(f.suggestion)} |"
            )
        lines.append("")

    return "\n".join(lines).strip() + "\n"
