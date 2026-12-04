"""Offline loader for historical warehouse spend (`INFORMATION_SCHEMA.JOBS` / `system.billing`)."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from bqguard.models import normalize_table_name


def load_jobs_cost_map(
    path: str | Path,
    price_per_tb_usd: float = 6.25,
) -> dict[str, float]:
    """Load a mapping of normalized_table_name -> historical USD spend from CSV or JSON.

    Supports exports from BigQuery `INFORMATION_SCHEMA.JOBS` (`table_name` / `referenced_table`
    with `total_cost_usd` or `total_bytes_billed`) or Databricks `system.billing.usage`.
    """
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"Jobs cost export file not found: {file_path}")

    rows: list[dict[str, object]] = []
    if file_path.suffix.lower() == ".json":
        raw = json.loads(file_path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            rows = [r for r in raw if isinstance(r, dict)]
        elif isinstance(raw, dict):
            # Support { "table_name": cost_usd } shorthand or { "rows": [...] }
            if "rows" in raw and isinstance(raw["rows"], list):
                rows = [r for r in raw["rows"] if isinstance(r, dict)]
            else:
                return {
                    normalize_table_name(str(k)): round(float(v), 4)
                    for k, v in raw.items()
                    if normalize_table_name(str(k))
                }
    else:
        with file_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            rows = [dict(r) for r in reader]

    costs: dict[str, float] = {}
    for row in rows:
        lower = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
        raw_name = (
            lower.get("table_name")
            or lower.get("referenced_table")
            or lower.get("table")
            or lower.get("name")
        )
        if not raw_name:
            continue
        norm = normalize_table_name(str(raw_name))
        if not norm:
            continue

        usd: float | None = None
        for usd_key in ("total_cost_usd", "cost_usd", "historical_cost_usd", "spend_usd"):
            if lower.get(usd_key) not in (None, ""):
                try:
                    usd = float(lower[usd_key])  # type: ignore[arg-type]
                    break
                except (ValueError, TypeError):
                    pass

        if usd is None:
            for bytes_key in ("total_bytes_billed", "bytes_billed", "total_bytes_processed"):
                if lower.get(bytes_key) not in (None, ""):
                    try:
                        b = float(lower[bytes_key])  # type: ignore[arg-type]
                        usd = (b / (1024**4)) * price_per_tb_usd
                        break
                    except (ValueError, TypeError):
                        pass

        if usd is not None and usd >= 0:
            costs[norm] = round(costs.get(norm, 0.0) + usd, 4)

    return costs
