"""GitHub Pull Request Inline Review JSON reporter.

Produces a payload directly compatible with GitHub's
`POST /repos/{owner}/{repo}/pulls/{pull_number}/reviews` REST API,
including 1-click ```` ```suggestion ```` blocks for auto-fixable findings (BQ003, BQ005).
"""

from __future__ import annotations

import difflib
import json

from bqguard.models import AnalysisSummary, QueryReport, Severity

_DOCS_BASE = "https://github.com/Ahmed-Gomaa1/bqguard/blob/main/docs/rules"


def _normalize_path(path: str) -> str:
    clean = path.replace("\\", "/")
    if clean.startswith("./"):
        clean = clean[2:]
    return clean


def _extract_line_suggestions(original_sql: str, fixed_sql: str) -> dict[int, tuple[int, str]]:
    """Map 1-based original line numbers to (end_line, replacement_text) for 1-click suggestions."""
    orig_lines = original_sql.splitlines()
    fixed_lines = fixed_sql.splitlines()
    matcher = difflib.SequenceMatcher(None, orig_lines, fixed_lines)
    suggestions: dict[int, tuple[int, str]] = {}

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "replace" and i2 > i1:
            start_line = i1 + 1
            end_line = i2
            replacement = "\n".join(fixed_lines[j1:j2])
            for ln in range(start_line, end_line + 1):
                suggestions[ln] = (end_line, replacement)
        elif tag == "delete" and i2 > i1:
            start_line = i1 + 1
            end_line = i2
            for ln in range(start_line, end_line + 1):
                suggestions[ln] = (end_line, "")

    return suggestions


def _format_comment_body(report: QueryReport, finding_idx: int, suggestion_text: str | None) -> str:
    f = report.findings[finding_idx]
    rule_url = f"{_DOCS_BASE}/{f.rule_id}.md"
    sev_label = f.severity.value.upper()
    parts = [f"**`{sev_label}` [`{f.rule_id}`]({rule_url})** (`{f.rule_name}`, confidence: `{f.confidence}`)"]

    if f.estimated_savings_per_run_usd and f.estimated_savings_per_run_usd > 0:
        parts[0] += f" — Est. savings: **`~${f.estimated_savings_per_run_usd:,.2f}/run`**"

    parts.append("")
    parts.append(f.message)
    parts.append("")
    parts.append(f"**Fix:** {f.suggestion}")

    if suggestion_text is not None:
        parts.append("")
        parts.append("```suggestion")
        if suggestion_text != "":
            parts.append(suggestion_text)
        parts.append("```")

    return "\n".join(parts)


def render_github_review(summary: AnalysisSummary) -> str:
    """Render an AnalysisSummary as a GitHub Pull Request Review API JSON payload."""
    comments: list[dict[str, object]] = []

    for report in summary.reports:
        norm_path = _normalize_path(report.target.source_path)
        line_suggestions: dict[int, tuple[int, str]] = {}
        if report.suggested_fix_sql:
            line_suggestions = _extract_line_suggestions(report.target.sql, report.suggested_fix_sql)

        for idx, f in enumerate(report.findings):
            line_no = max(1, f.line or 1)
            suggestion_entry = line_suggestions.get(line_no)
            suggestion_text = suggestion_entry[1] if suggestion_entry is not None else None

            comment: dict[str, object] = {
                "path": norm_path,
                "line": line_no,
                "side": "RIGHT",
                "body": _format_comment_body(report, idx, suggestion_text),
            }
            if suggestion_entry is not None and suggestion_entry[0] > line_no:
                comment["start_line"] = line_no
                comment["start_side"] = "RIGHT"
                comment["line"] = suggestion_entry[0]

            comments.append(comment)

    status = "PASSED" if summary.passed else "FAILED"
    body_lines = [
        "### bqguard — SQL & dbt FinOps Review",
        "",
        f"**Status:** `{status}` | **Queries:** `{summary.total_queries}` | "
        f"**Errors:** `{summary.total_errors}` | **Warnings:** `{summary.total_warnings}`",
    ]
    if summary.pr_cost_diff is not None:
        d = summary.pr_cost_diff
        sign = "+" if d.delta_usd > 0 else ""
        pct = f" ({sign}{d.delta_pct:.1f}%)" if d.delta_pct is not None else ""
        body_lines.append(
            f"**PR Cost Diff vs `{d.base_ref}`:** `${d.base_estimated_cost_usd:,.2f}` -> "
            f"`${d.head_estimated_cost_usd:,.2f}` (**`{sign}${d.delta_usd:,.2f}/run{pct}`**)"
        )
    if summary.total_estimated_savings_per_run_usd > 0:
        body_lines.append(
            f"**Est. Potential Savings:** ~`${summary.total_estimated_savings_per_run_usd:,.2f}/run` "
            f"(~`${summary.total_estimated_monthly_savings_usd:,.2f}/mo` at `{summary.runs_per_month}` runs/mo)"
        )
    if summary.pr_budget_exceeded_error:
        body_lines.append("")
        body_lines.append(f"> **Budget Gate Failed:** {summary.pr_budget_exceeded_error}")

    payload = {
        "event": "REQUEST_CHANGES" if not summary.passed and comments else "COMMENT",
        "body": "\n".join(body_lines),
        "comments": comments,
    }
    return json.dumps(payload, indent=2)
