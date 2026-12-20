"""json-trunc-heal: Deterministic, zero-dependency JSON repair for LLM outputs."""

from __future__ import annotations

__version__ = "0.1.0"

from json_trunc_heal.healer import heal_json, loads_healed
from json_trunc_heal.models import (
    RULES,
    ExitCode,
    HealError,
    HealResult,
    RepairAction,
    RuleSpec,
)

__all__ = [
    "RULES",
    "ExitCode",
    "HealError",
    "HealResult",
    "RepairAction",
    "RuleSpec",
    "__version__",
    "heal_json",
    "loads_healed",
]
