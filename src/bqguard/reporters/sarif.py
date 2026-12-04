"""SARIF 2.1.0 reporter for GitHub Code Scanning and enterprise CI integration."""

from __future__ import annotations

import json
from typing import Any

from bqguard import __version__
from bqguard.models import AnalysisSummary, Severity
from bqguard.rules.specs import RULE_SPECS

SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"


def _sarif_level(severity: Severity) -> str:
    if severity == Severity.ERROR:
        return "error"
    if severity == Severity.WARNING:
        return "warning"
    return "note"


def render_sarif(summary: AnalysisSummary) -> str:
    """Render an AnalysisSummary as a valid SARIF 2.1.0 JSON document."""
    rules: list[dict[str, Any]] = [
        {
            "id": spec.id,
            "name": spec.name,
            "shortDescription": {"text": spec.description},
            "defaultConfiguration": {"level": _sarif_level(spec.default_severity)},
            "properties": {"autofix": spec.autofix},
        }
        for spec in RULE_SPECS
    ]

    results: list[dict[str, Any]] = []
    for report in summary.reports:
        uri = report.target.source_path.replace("\\", "/")
        if report.parse_error:
            results.append(
                {
                    "ruleId": "BQ000",
                    "level": "error",
                    "message": {"text": f"SQL parse error: {report.parse_error}"},
                    "locations": [
                        {
                            "physicalLocation": {
                                "artifactLocation": {"uri": uri},
                                "region": {"startLine": 1},
                            }
                        }
                    ],
                }
            )
            continue

        for finding in report.findings:
            result_item: dict[str, Any] = {
                "ruleId": finding.rule_id,
                "level": _sarif_level(finding.severity),
                "message": {"text": f"{finding.message} Fix: {finding.suggestion}"},
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": uri},
                            "region": {"startLine": finding.line or 1},
                        }
                    }
                ],
            }
            props: dict[str, Any] = {"confidence": finding.confidence}
            if finding.table is not None:
                props["table"] = finding.table
            if finding.column is not None:
                props["column"] = finding.column
            if finding.historical_cost_usd is not None:
                props["historical_cost_usd"] = finding.historical_cost_usd
            result_item["properties"] = props
            results.append(result_item)

    sarif_doc: dict[str, Any] = {
        "$schema": SARIF_SCHEMA,
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "bqguard",
                        "version": __version__,
                        "informationUri": "https://github.com/Ahmed-Gomaa1/bqguard",
                        "rules": rules,
                    }
                },
                "results": results,
            }
        ],
    }
    return json.dumps(sarif_doc, indent=2) + "\n"
