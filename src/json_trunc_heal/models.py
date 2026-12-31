"""Core data models, rule registry, and exit codes for json-trunc-heal."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from typing import Any


class ExitCode(IntEnum):
    """Standard process exit codes for json-trunc-heal."""

    OK = 0
    UNRECOVERABLE = 1
    ERROR = 2


class HealError(ValueError):
    """Raised when input cannot be healed into valid RFC 8259 JSON."""


class InputError(Exception):
    """Raised on operational CLI errors (missing file, unreadable UTF-8, size limit)."""


@dataclass(frozen=True)
class RuleSpec:
    """Metadata describing a deterministic repair rule."""

    code: str
    name: str
    description: str


RULES: tuple[RuleSpec, ...] = (
    RuleSpec(
        code="JTH001",
        name="strip-bom-and-prose",
        description="Strip UTF-8 BOM and leading/trailing conversational prose around JSON.",
    ),
    RuleSpec(
        code="JTH002",
        name="unwrap-markdown-fence",
        description="Unwrap closed or unclosed Markdown fenced code blocks (json/untagged).",
    ),
    RuleSpec(
        code="JTH003",
        name="strip-comments",
        description="Remove single-line (//) and block (/* ... */) comments outside strings.",
    ),
    RuleSpec(
        code="JTH004",
        name="strip-trailing-comma",
        description="Remove trailing commas before '}' or ']' and at truncated EOF.",
    ),
    RuleSpec(
        code="JTH005",
        name="repair-truncated-string",
        description="Close unterminated strings and fix dangling \\ or \\uXXXX escapes.",
    ),
    RuleSpec(
        code="JTH006",
        name="repair-truncated-kv-or-literal",
        description="Drop dangling keys and complete truncated literals or numeric tails.",
    ),
    RuleSpec(
        code="JTH007",
        name="close-unbalanced-containers",
        description="Close unclosed nested objects '{' and arrays '[' in exact LIFO order.",
    ),
    RuleSpec(
        code="JTH008",
        name="normalize-non-json-tokens",
        description="Convert Python/JS literals and single-quoted strings to strict JSON.",
    ),
    RuleSpec(
        code="JTH009",
        name="strip-thinking-tags",
        description=(
            "Strip reasoning/thinking blocks (<think>, <reasoning>, <thought>) before JSON."
        ),
    ),
)

RULE_CODES: frozenset[str] = frozenset(rule.code for rule in RULES)


@dataclass(frozen=True)
class RepairAction:
    """Single deterministic repair applied during JSON healing."""

    code: str
    description: str
    offset: int


@dataclass(frozen=True)
class HealResult:
    """Structured result returned by heal_json()."""

    ok: bool
    was_valid: bool
    healed_text: str | None
    data: Any
    actions: tuple[RepairAction, ...]
    error: str | None = None
    # v0.2.0 truncation-safety fields (additive defaults preserve v0.1.x call sites)
    was_truncated: bool = False
    truncation_risk: str = "none"  # "none" | "structural" | "numeric-eof"
    dropped_incomplete_items: int = 0


@dataclass(frozen=True)
class JsonlHealResult:
    """Structured result returned by heal_jsonl() for streaming NDJSON/JSONL payloads."""

    ok: bool
    lines_total: int
    lines_valid: int
    lines_healed: int
    lines_truncated: int
    lines_failed: int
    results: tuple[HealResult, ...]
    error: str | None = None
    # Repairs around the records (BOM, reasoning tags, Markdown fence), which no line reports.
    wrapper_actions: tuple[RepairAction, ...] = ()
    # The stream itself was cut off (its Markdown fence never closes).
    was_truncated: bool = False
