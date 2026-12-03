"""Base classes for bqguard AST rules."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from sqlglot import exp

from bqguard.config import BQGuardConfig
from bqguard.engine.parser import ParsedQuery
from bqguard.models import Finding, MetadataCatalog, QueryTarget, Severity


@dataclass
class RuleContext:
    """Shared context passed to every rule during query evaluation."""

    target: QueryTarget
    parsed: ParsedQuery
    expression: exp.Expression
    catalog: MetadataCatalog
    config: BQGuardConfig

    def make_finding(
        self,
        rule_id: str,
        rule_name: str,
        message: str,
        suggestion: str,
        *,
        severity_override: Severity | None = None,
        line: int | None = None,
        table: str | None = None,
        column: str | None = None,
        snippet: str | None = None,
    ) -> Finding:
        sev = severity_override or self.config.get_rule_severity(rule_id)
        return Finding(
            rule_id=rule_id,
            rule_name=rule_name,
            severity=sev,
            message=message,
            suggestion=suggestion,
            source_path=self.target.source_path,
            line=line,
            table=table,
            column=column,
            snippet=snippet,
        )


class BaseRule(ABC):
    """Abstract base class for all bqguard static analysis rules."""

    rule_id: str
    rule_name: str
    description: str

    @abstractmethod
    def check(self, ctx: RuleContext) -> list[Finding]:
        """Inspect `ctx.expression` and return any rule findings."""
