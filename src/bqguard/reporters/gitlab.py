"""GitLab Code Quality JSON reporter (gl-code-quality-report.json)."""

from __future__ import annotations

import hashlib
import json

from bqguard.models import AnalysisSummary, Finding, Severity


def _normalize_path(path: str) -> str:
    clean = path.replace("\\", "/")
    if clean.startswith("./"):
        clean = clean[2:]
    return clean


def _gitlab_severity(severity: Severity) -> str:
    if severity == Severity.ERROR:
        return "major"
    if severity == Severity.WARNING:
        return "minor"
    return "info"


def _fingerprint(finding: Finding, norm_path: str) -> str:
    raw = "|".join(
        [
            finding.rule_id,
            norm_path,
            str(finding.line or 1),
            (finding.table or "").lower(),
            (finding.snippet or finding.message)[:120],
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def render_gitlab(summary: AnalysisSummary) -> str:
    """Render an AnalysisSummary as a GitLab Code Quality JSON array."""
    issues: list[dict[str, object]] = []

    for report in summary.reports:
        norm_path = _normalize_path(report.target.source_path)

        if report.parse_error:
            fp = hashlib.sha256(f"PARSE_ERROR|{norm_path}".encode("utf-8")).hexdigest()[:32]
            issues.append(
                {
                    "description": f"[PARSE_ERROR] {report.parse_error}",
                    "check_name": "bqguard-parse-error",
                    "fingerprint": fp,
                    "severity": "major",
                    "location": {
                        "path": norm_path,
                        "lines": {"begin": 1},
                    },
                }
            )
            continue

        for f in report.findings:
            savings_note = ""
            if f.estimated_savings_per_run_usd and f.estimated_savings_per_run_usd > 0:
                savings_note = f" (est. savings ~${f.estimated_savings_per_run_usd:,.2f}/run)"
            issues.append(
                {
                    "description": f"[{f.rule_id}] {f.message}{savings_note} — Fix: {f.suggestion}",
                    "check_name": f"{f.rule_id}:{f.rule_name}",
                    "fingerprint": _fingerprint(f, norm_path),
                    "severity": _gitlab_severity(f.severity),
                    "location": {
                        "path": norm_path,
                        "lines": {"begin": max(1, f.line or 1)},
                    },
                }
            )

    return json.dumps(issues, indent=2)
