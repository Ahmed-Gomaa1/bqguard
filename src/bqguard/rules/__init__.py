"""Built-in SQL cost and performance rules and specs."""

from __future__ import annotations

from typing import Any

from bqguard.rules.specs import RULE_SPECS, SPECS_BY_ID, RuleSpec

__all__ = ["ALL_RULES", "BaseRule", "RULE_SPECS", "RuleContext", "RuleSpec", "SPECS_BY_ID"]


def __getattr__(name: str) -> Any:
    if name in ("BaseRule", "RuleContext"):
        from bqguard.rules import base

        return getattr(base, name)
    if name == "ALL_RULES":
        from bqguard.rules import builtin

        return builtin.ALL_RULES
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
