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


_RULE_DOCS_BASE = "https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules"


def _format_usd(amount: float) -> str:
    if amount >= 100:
        return f"${amount:,.0f}"
    if amount >= 1:
        return f"${amount:,.2f}"
    return f"${amount:,.4f}"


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
    if summary.pr_cost_diff is not None:
        d = summary.pr_cost_diff
        sign = "+" if d.delta_usd > 0 else ""
        pct_str = f" ({sign}{d.delta_pct:.1f}%)" if d.delta_pct is not None else ""
        lines.append(
            f"**PR Cost Diff vs `{d.base_ref}`:** "
            f"`{_format_usd(d.base_estimated_cost_usd)}` -> `{_format_usd(d.head_estimated_cost_usd)}` "
            f"**`{sign}{_format_usd(d.delta_usd)} / run{pct_str}`**"
        )
    if summary.total_estimated_savings_per_run_usd > 0:
        lines.append(
            f"**Est. Potential Savings:** ~`{_format_usd(summary.total_estimated_savings_per_run_usd)} / run` "
            f"(~`{_format_usd(summary.total_estimated_monthly_savings_usd)} / month` "
            f"at `{summary.runs_per_month}` runs/mo)"
        )
    if summary.baseline_suppressed_count > 0:
        lines.append(f"**Suppressed by Baseline:** `{summary.baseline_suppressed_count}`")
    if summary.total_inline_ignored > 0:
        lines.append(f"**Suppressed by Inline Ignore:** `{summary.total_inline_ignored}`")
    if summary.metadata_age_days is not None:
        lines.append(
            f"**Metadata Snapshot Age:** `{summary.metadata_age_days}d` "
            f"(`{summary.metadata_generated_at}`)"
        )
    if summary.pr_budget_exceeded_error:
        lines.append(f"\n> **PR Budget Gate Failed:** {_escape_md(summary.pr_budget_exceeded_error)}")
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

        if report.cost_diff is not None:
            d = report.cost_diff
            sign = "+" if d.delta_usd > 0 else ""
            pct_str = f" ({sign}{d.delta_pct:.1f}%)" if d.delta_pct is not None else ""
            lines.append(
                f"> **Cost Diff vs `{d.base_ref}`:** "
                f"`{_format_usd(d.base_estimated_cost_usd)}` -> `{_format_usd(d.head_estimated_cost_usd)}` "
                f"(`{sign}{_format_usd(d.delta_usd)}/run{pct_str}`)"
            )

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
        lines.append("| Severity | Confidence | Rule | Line | Est. Savings / Run | Finding | Suggested Fix |")
        lines.append("| :--- | :---: | :--- | :---: | :---: | :--- | :--- |")
        for f in report.findings:
            loc = str(f.line) if f.line is not None else "-"
            rule_link = f"[`{f.rule_id}`]({_RULE_DOCS_BASE}/{f.rule_id}.md)"
            if f.estimated_savings_per_run_usd and f.estimated_savings_per_run_usd > 0:
                savings_cell = (
                    f"~`{_format_usd(f.estimated_savings_per_run_usd)}` "
                    f"(`{_format_usd(f.estimated_cost_before_usd or 0)}` -> "
                    f"`{_format_usd(f.estimated_cost_after_usd or 0)}`)"
                )
            else:
                savings_cell = "-"
            hist_note = (
                f" *(30d spend: `{_format_usd(f.historical_cost_usd)}`)*"
                if f.historical_cost_usd is not None and f.historical_cost_usd > 0
                else ""
            )
            lines.append(
                f"| `{_sev_icon(f.severity)}` | `{f.confidence}` | {rule_link} | {loc} | {savings_cell} | "
                f"{_escape_md(f.message)}{hist_note} | {_escape_md(f.suggestion)} |"
            )
        lines.append("")

        if report.suggested_fix_sql:
            lines.append("<details>")
            lines.append(
                f"<summary>Suggested Auto-Fix ({len(report.suggested_fix_changes)} surgical change(s) ready)</summary>"
            )
            lines.append("")
            for change in report.suggested_fix_changes:
                lines.append(f"- {change}")
            lines.append("")
            if report.suggested_fix_diff:
                lines.append("```diff")
                lines.append(report.suggested_fix_diff.rstrip("\n"))
                lines.append("```")
                lines.append("")
            lines.append("```suggestion")
            lines.append(report.suggested_fix_sql.rstrip("\n"))
            lines.append("```")
            lines.append("</details>")
            lines.append("")

    return "\n".join(lines).strip() + "\n"
