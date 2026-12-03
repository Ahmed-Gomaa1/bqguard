"""Configuration schema and loader for bqguard.yaml."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from bqguard.models import Severity
from bqguard.rules.specs import RULE_SPECS

DEFAULT_RULE_SEVERITIES: dict[str, Severity] = {
    spec.id: spec.default_severity for spec in RULE_SPECS
}


class CostConfig(BaseModel):
    """BigQuery pricing and dry-run budget thresholds."""

    price_per_tb_usd: float = Field(default=6.25, gt=0)
    max_cost_usd: float | None = Field(default=5.0, ge=0)
    warn_cost_usd: float | None = Field(default=1.0, ge=0)
    max_gb_scanned: float | None = Field(default=None, ge=0)
    project_id: str | None = None
    location: str | None = None


SupportedDialect = Literal["bigquery", "snowflake", "databricks"]


class BQGuardConfig(BaseModel):
    """Top-level configuration for bqguard."""

    dialect: SupportedDialect = "bigquery"
    min_table_size_gb: float = Field(default=1.0, ge=0.0)
    max_metadata_age_days: int | None = Field(default=30, ge=1)
    fail_on_stale_metadata: bool = False
    fail_on: Literal["error", "warning"] = "error"
    metadata_path: str | None = None
    rules: dict[str, Severity] = Field(default_factory=lambda: dict(DEFAULT_RULE_SEVERITIES))
    cost: CostConfig = Field(default_factory=CostConfig)
    ignore_paths: list[str] = Field(
        default_factory=lambda: [".git", ".venv", "venv", "node_modules", "__pycache__"]
    )

    def get_rule_severity(self, rule_id: str, default: Severity = Severity.WARNING) -> Severity:
        return self.rules.get(rule_id.upper(), DEFAULT_RULE_SEVERITIES.get(rule_id.upper(), default))

    def is_rule_enabled(self, rule_id: str) -> bool:
        return self.get_rule_severity(rule_id) != Severity.OFF


def load_config(config_path: str | Path | None = None) -> BQGuardConfig:
    """Load bqguard configuration from YAML, falling back to defaults."""
    resolved: Path | None = None
    if config_path is not None:
        resolved = Path(config_path)
        if not resolved.exists():
            raise FileNotFoundError(f"Config file not found: {resolved}")
    else:
        for candidate in ("bqguard.yaml", "bqguard.yml", ".bqguard.yaml", ".bqguard.yml"):
            p = Path(candidate)
            if p.exists():
                resolved = p
                break

    if resolved is None:
        return BQGuardConfig()

    raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid config format in {resolved}: expected a YAML mapping.")

    merged_rules = dict(DEFAULT_RULE_SEVERITIES)
    if "rules" in raw and isinstance(raw["rules"], dict):
        for k, v in raw["rules"].items():
            merged_rules[str(k).upper()] = Severity(str(v).lower())
    raw["rules"] = merged_rules

    cfg = BQGuardConfig.model_validate(raw)
    if cfg.metadata_path:
        meta_p = Path(cfg.metadata_path)
        if not meta_p.is_absolute():
            rel_to_cfg = resolved.parent / meta_p
            if rel_to_cfg.exists():
                cfg.metadata_path = str(rel_to_cfg)
    return cfg
