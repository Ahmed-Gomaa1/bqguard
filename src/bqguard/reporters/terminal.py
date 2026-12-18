"""Human-friendly colorized terminal reporter."""

from __future__ import annotations

from colorama import Fore, Style

from bqguard.models import AnalysisSummary, CostEstimate, Severity


def _format_bytes_human(estimate: CostEstimate) -> str:
    if estimate.tb_processed >= 1.0:
        return f"{estimate.tb_processed:.2f} TB"
    if estimate.gb_processed >= 1.0:
        return f"{estimate.gb_processed:,.2f} GB"
    mb = estimate.bytes_processed / (1024**2)
    return f"{mb:,.2f} MB"


def _severity_badge(severity: Severity, use_color: bool = True) -> str:
    label = severity.value.upper()
    if not use_color:
        return f"[{label}]"
    if severity == Severity.ERROR:
        return f"{Fore.RED}{Style.BRIGHT}[ERROR]{Style.RESET_ALL}"
    if severity == Severity.WARNING:
        return f"{Fore.YELLOW}{Style.BRIGHT}[WARN ]{Style.RESET_ALL}"
    return f"{Fore.CYAN}[INFO ]{Style.RESET_ALL}"


def render_terminal(summary: AnalysisSummary, use_color: bool = True) -> str:
    """Render an AnalysisSummary for developer terminal output."""
    lines: list[str] = []
    bold = Style.BRIGHT if use_color else ""
    dim = Style.DIM if use_color else ""
    reset = Style.RESET_ALL if use_color else ""
    green = Fore.GREEN if use_color else ""
    red = Fore.RED if use_color else ""
    cyan = Fore.CYAN if use_color else ""

    lines.append(f"{bold}bqguard — BigQuery SQL Cost & Performance Guardrail{reset}")
    lines.append("-" * 68)
    if summary.metadata_warning:
        yellow = Fore.YELLOW if use_color else ""
        lines.append(f"{yellow}[WARN ] {summary.metadata_warning}{reset}")

    for report in summary.reports:
        badge = f"{green}PASS{reset}" if (report.error_count == 0 and not report.parse_error) else f"{red}FAIL{reset}"
        kind = f" ({report.target.source_type})" if report.target.source_type == "dbt" else ""
        lines.append(f"\n{badge} {bold}{report.target.source_path}{reset}{kind}")

        if report.cost_estimate is not None:
            if report.cost_estimate.error:
                lines.append(f"  {Fore.YELLOW if use_color else ''}Dry Run:{reset} {report.cost_estimate.error}")
            else:
                scan_str = _format_bytes_human(report.cost_estimate)
                lines.append(
                    f"  {cyan}Dry Run Estimate:{reset} {bold}{scan_str}{reset} "
                    f"(~${report.cost_estimate.estimated_cost_usd:,.4f}/run)"
                )

        if report.parse_error:
            lines.append(f"  {_severity_badge(Severity.ERROR, use_color)} PARSE_ERROR: {report.parse_error}")
            continue

        if not report.findings:
            lines.append(f"  {green}No cost or performance issues detected.{reset}")
            continue

        for f in report.findings:
            loc = f"L{f.line}" if f.line is not None else "L?"
            hist_tag = (
                f", spend: ${f.historical_cost_usd:,.2f}"
                if f.historical_cost_usd is not None and f.historical_cost_usd > 0
                else ""
            )
            lines.append(
                f"  {_severity_badge(f.severity, use_color)} {bold}{f.rule_id}{reset} "
                f"{dim}({f.rule_name}, {loc}, confidence: {f.confidence}{hist_tag}){reset}"
            )
            lines.append(f"    Issue: {f.message}")
            lines.append(f"    {cyan}Fix:{reset}   {f.suggestion}")

    lines.append("\n" + "=" * 68)
    status_text = f"{green}{bold}PASSED{reset}" if summary.passed else f"{red}{bold}FAILED{reset}"
    lines.append(
        f"Status: {status_text} | Queries: {summary.total_queries} | "
        f"Errors: {summary.total_errors} | Warnings: {summary.total_warnings}"
    )
    if summary.pr_cost_diff is not None:
        d = summary.pr_cost_diff
        sign = "+" if d.delta_usd > 0 else ""
        pct_str = f" ({sign}{d.delta_pct:.1f}%)" if d.delta_pct is not None else ""
        lines.append(
            f"PR Cost Diff vs {d.base_ref}: ${d.base_estimated_cost_usd:,.2f} -> "
            f"${d.head_estimated_cost_usd:,.2f} ({sign}${d.delta_usd:,.2f}/run{pct_str})"
        )
    if summary.pr_budget_exceeded_error:
        lines.append(f"{red}{bold}[BUDGET FAIL]{reset} {summary.pr_budget_exceeded_error}")
    if summary.total_estimated_savings_per_run_usd > 0:
        lines.append(
            f"Est. Potential Savings: ~${summary.total_estimated_savings_per_run_usd:,.2f}/run "
            f"(~${summary.total_estimated_monthly_savings_usd:,.2f}/mo at {summary.runs_per_month} runs/mo)"
        )
    if summary.baseline_suppressed_count > 0:
        lines.append(f"Suppressed by baseline: {summary.baseline_suppressed_count}")
    if summary.total_inline_ignored > 0:
        lines.append(f"Suppressed by inline ignore: {summary.total_inline_ignored}")
    if summary.metadata_age_days is not None:
        lines.append(
            f"Metadata snapshot age: {summary.metadata_age_days}d "
            f"(generated_at: {summary.metadata_generated_at})"
        )
    if summary.total_gb_processed > 0 or summary.total_estimated_cost_usd > 0:
        lines.append(
            f"Total Dry-Run Scan: {summary.total_gb_processed:,.2f} GB "
            f"(~${summary.total_estimated_cost_usd:,.4f}/run)"
        )
    if summary.auto_detected_dbt_dir:
        lines.append(f"{dim}Auto-detected compiled dbt project: {summary.auto_detected_dbt_dir}{reset}")
    if summary.zero_config_mode:
        lines.append(
            f"{dim}Tip: Running in Zero-Config Mode (no metadata.yaml). "
            f"Run `bqguard init` or `bqguard sync-sql` to unlock USD cost estimates & partition-size enforcement.{reset}"
        )

    return "\n".join(lines)
