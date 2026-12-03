"""Line-independent baseline fingerprinting for incremental bqguard adoption."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field

from bqguard.models import AnalysisSummary, Finding, QueryReport


class BaselineEntry(BaseModel):
    """A single fingerprinted legacy violation stored in a baseline file."""

    fingerprint: str
    source_path: str
    rule_id: str
    table: str | None = None
    column: str | None = None
    count: int = Field(default=1, ge=1)


class Baseline(BaseModel):
    """Serialized snapshot of known legacy findings to suppress in future runs."""

    version: int = 1
    generated_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    entries: list[BaselineEntry] = Field(default_factory=list)

    def counts(self) -> Counter[str]:
        return Counter({e.fingerprint: e.count for e in self.entries})


def _normalize_path(path: str) -> str:
    norm = path.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lower()


def finding_fingerprint(finding: Finding) -> str:
    """Compute a deterministic, line-independent fingerprint for a Finding.

    Omits line numbers so inserting/deleting lines above a legacy violation
    does not break baseline suppression.
    """
    norm_path = _normalize_path(finding.source_path)
    detail = " ".join((finding.snippet or finding.message).split()).lower()
    raw_key = "|".join(
        [
            norm_path,
            finding.rule_id.upper(),
            (finding.table or "").lower(),
            (finding.column or "").lower(),
            detail,
        ]
    )
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:16]


def create_baseline(summary: AnalysisSummary) -> Baseline:
    """Build a Baseline object from an AnalysisSummary."""
    counts: Counter[str] = Counter()
    samples: dict[str, Finding] = {}

    for report in summary.reports:
        for finding in report.findings:
            fp = finding_fingerprint(finding)
            counts[fp] += 1
            samples.setdefault(fp, finding)

    entries = [
        BaselineEntry(
            fingerprint=fp,
            source_path=_normalize_path(samples[fp].source_path),
            rule_id=samples[fp].rule_id,
            table=samples[fp].table,
            column=samples[fp].column,
            count=count,
        )
        for fp, count in sorted(counts.items(), key=lambda kv: (samples[kv[0]].source_path, samples[kv[0]].rule_id, kv[0]))
    ]
    return Baseline(entries=entries)


def save_baseline(summary: AnalysisSummary, path: str | Path) -> Baseline:
    """Generate and persist a JSON baseline file."""
    baseline = create_baseline(summary)
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(baseline.model_dump(mode="json"), indent=2) + "\n", encoding="utf-8")
    return baseline


def load_baseline(path: str | Path) -> Baseline:
    """Load and validate a JSON baseline file."""
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"Baseline file not found: {file_path}")
    data = json.loads(file_path.read_text(encoding="utf-8"))
    return Baseline.model_validate(data)


def apply_baseline(summary: AnalysisSummary, baseline: Baseline) -> AnalysisSummary:
    """Return a new AnalysisSummary with baseline-matched legacy findings suppressed."""
    remaining = baseline.counts()
    suppressed = 0
    new_reports: list[QueryReport] = []

    for report in summary.reports:
        kept: list[Finding] = []
        for finding in report.findings:
            fp = finding_fingerprint(finding)
            if remaining[fp] > 0:
                remaining[fp] -= 1
                suppressed += 1
            else:
                kept.append(finding)
        new_reports.append(report.model_copy(update={"findings": kept}))

    return summary.model_copy(
        update={
            "reports": new_reports,
            "baseline_suppressed_count": summary.baseline_suppressed_count + suppressed,
        }
    )
