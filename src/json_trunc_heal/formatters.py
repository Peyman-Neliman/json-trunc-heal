"""Terminal table and schema-versioned JSON formatters for json-trunc-heal."""

from __future__ import annotations

import json
from typing import Any

from json_trunc_heal.models import HealResult, RuleSpec
from json_trunc_heal.redactor import redact_json_value, redact_path, redact_text

SCHEMA_VERSION = "1.0"


def _status_label(result: HealResult) -> str:
    if not result.ok:
        return "UNRECOVERABLE"
    return "VALID" if result.was_valid else "REPAIRED"


def render_healed_json(
    result: HealResult,
    *,
    compact: bool = False,
    redact_secrets: bool = False,
) -> str:
    """Serialize repaired JSON payload as formatted or compact RFC 8259 JSON."""
    payload: Any = redact_json_value(result.data) if redact_secrets else result.data
    if compact:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(payload, ensure_ascii=False, indent=2)


def render_report_table(
    result: HealResult,
    *,
    source: str,
    tool_version: str,
    input_bytes: int,
    output_bytes: int | None,
) -> str:
    """Render a clean, redacted human-readable repair report table."""
    safe_source = redact_path(source)
    status = _status_label(result)
    lines: list[str] = [
        (
            f"json-trunc-heal v{tool_version} | source={safe_source} "
            f"| status={status} | repairs={len(result.actions)}"
        ),
        "-" * 78,
        f"{'RULE':<8}  {'OFFSET':>6}  ACTION",
        "-" * 78,
    ]

    if result.actions:
        for action in result.actions:
            safe_desc = redact_text(action.description)
            lines.append(f"{action.code:<8}  {action.offset:>6}  {safe_desc}")
    elif result.ok:
        lines.append("(none)         -  Input is already valid strict JSON; zero repairs applied.")
    else:
        lines.append("(none)         -  No recoverable JSON structure detected.")

    lines.append("-" * 78)

    if not result.ok:
        safe_err = redact_text(result.error or "Input cannot be repaired into valid JSON.")
        lines.append(f"UNRECOVERABLE: {safe_err}")
    elif result.was_valid:
        lines.append(f"VALID: input is already strict JSON ({input_bytes} bytes, 0 repairs).")
    else:
        out_len = output_bytes if output_bytes is not None else 0
        lines.append(
            f"REPAIRED: valid JSON produced after {len(result.actions)} "
            f"deterministic repair(s) ({input_bytes} -> {out_len} bytes)."
        )

    return "\n".join(lines)


def render_report_json(
    result: HealResult,
    *,
    source: str,
    tool_version: str,
    input_bytes: int,
    output_bytes: int | None,
) -> str:
    """Render a redacted schema-versioned JSON diagnostic repair report."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "tool": "json-trunc-heal",
        "version": tool_version,
        "source": redact_path(source),
        "status": _status_label(result),
        "ok": result.ok,
        "was_valid": result.was_valid,
        "repair_count": len(result.actions),
        "input_bytes": input_bytes,
        "output_bytes": output_bytes,
        "actions": [
            {
                "code": action.code,
                "offset": action.offset,
                "description": redact_text(action.description),
            }
            for action in result.actions
        ],
        "error": redact_text(result.error) if result.error is not None else None,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def render_rules_table(rules: tuple[RuleSpec, ...]) -> str:
    """Render the built-in JTH001-JTH008 repair rules table."""
    lines: list[str] = [
        f"{'RULE':<8}  {'NAME':<30}  DESCRIPTION",
        "-" * 96,
    ]
    for rule in rules:
        lines.append(f"{rule.code:<8}  {rule.name:<30}  {rule.description}")
    return "\n".join(lines)


def render_rules_json(rules: tuple[RuleSpec, ...], *, tool_version: str) -> str:
    """Render built-in repair rules as schema-versioned JSON."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "tool": "json-trunc-heal",
        "version": tool_version,
        "rules": [{"code": r.code, "name": r.name, "description": r.description} for r in rules],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)
