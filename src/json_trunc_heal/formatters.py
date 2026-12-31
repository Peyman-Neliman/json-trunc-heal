"""Terminal table and schema-versioned JSON formatters for json-trunc-heal."""

from __future__ import annotations

import json
from typing import Any

from json_trunc_heal.healer import dump_json
from json_trunc_heal.models import HealResult, JsonlHealResult, RuleSpec
from json_trunc_heal.redactor import redact_json_value, redact_path, redact_text, sanitize_output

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
    return dump_json(payload, compact=compact)


def render_report_table(
    result: HealResult,
    *,
    source: str,
    tool_version: str,
    input_bytes: int,
    output_bytes: int | None,
) -> str:
    """Render a clean, redacted human-readable repair report table."""
    safe_source = sanitize_output(redact_path(source))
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
        "source": sanitize_output(redact_path(source)),
        "status": _status_label(result),
        "ok": result.ok,
        "was_valid": result.was_valid,
        "was_truncated": result.was_truncated,
        "truncation_risk": result.truncation_risk,
        "dropped_incomplete_items": result.dropped_incomplete_items,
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


def render_jsonl_healed(
    jsonl_result: JsonlHealResult,
    *,
    redact_secrets: bool = False,
) -> str:
    """Serialize repaired JSONL lines as compact NDJSON (one JSON object per line)."""
    out_lines: list[str] = []
    for res in jsonl_result.results:
        if res.ok:
            out_lines.append(render_healed_json(res, compact=True, redact_secrets=redact_secrets))
    return "\n".join(out_lines)


def render_jsonl_report_table(
    jsonl_result: JsonlHealResult,
    *,
    source: str,
    tool_version: str,
) -> str:
    """Render a deterministic per-line JSONL repair summary table."""
    safe_source = sanitize_output(redact_path(source))
    overall = (
        "UNRECOVERABLE"
        if not jsonl_result.ok
        else ("REPAIRED" if jsonl_result.lines_healed or jsonl_result.wrapper_actions else "VALID")
    )
    lines: list[str] = [
        (
            f"json-trunc-heal v{tool_version} | mode=jsonl | source={safe_source} "
            f"| status={overall} | lines={jsonl_result.lines_total}"
        ),
        "-" * 78,
        f"{'LINE':>6}  {'STATUS':<14}  {'TRUNCATED':<9}  {'RISK':<12}  {'REPAIRS':>7}",
        "-" * 78,
    ]
    for idx, res in enumerate(jsonl_result.results, start=1):
        lines.append(
            f"{idx:>6}  {_status_label(res):<14}  {str(res.was_truncated).lower():<9}  "
            f"{res.truncation_risk:<12}  {len(res.actions):>7}"
        )
    if not jsonl_result.results:
        lines.append("(none)  No JSONL records detected.")
    lines.append("-" * 78)
    for action in jsonl_result.wrapper_actions:
        lines.append(f"{action.code} (whole input): {redact_text(action.description)}")
    if jsonl_result.error:
        lines.append(f"UNRECOVERABLE: {redact_text(jsonl_result.error)}")
    else:
        lines.append(
            f"{overall}: total={jsonl_result.lines_total}, valid={jsonl_result.lines_valid}, "
            f"healed={jsonl_result.lines_healed}, truncated={jsonl_result.lines_truncated}, "
            f"failed={jsonl_result.lines_failed}."
        )
    return "\n".join(lines)


def render_jsonl_report_json(
    jsonl_result: JsonlHealResult,
    *,
    source: str,
    tool_version: str,
) -> str:
    """Render a redacted schema-versioned JSON diagnostic report for --jsonl mode."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "tool": "json-trunc-heal",
        "version": tool_version,
        "mode": "jsonl",
        "source": sanitize_output(redact_path(source)),
        "ok": jsonl_result.ok,
        "summary": {
            "lines_total": jsonl_result.lines_total,
            "lines_valid": jsonl_result.lines_valid,
            "lines_healed": jsonl_result.lines_healed,
            "lines_truncated": jsonl_result.lines_truncated,
            "lines_failed": jsonl_result.lines_failed,
        },
        "was_truncated": jsonl_result.was_truncated,
        "wrapper_actions": [
            {
                "code": a.code,
                "offset": a.offset,
                "description": redact_text(a.description),
            }
            for a in jsonl_result.wrapper_actions
        ],
        "lines": [
            {
                "line": idx,
                "status": _status_label(res),
                "ok": res.ok,
                "was_valid": res.was_valid,
                "was_truncated": res.was_truncated,
                "truncation_risk": res.truncation_risk,
                "dropped_incomplete_items": res.dropped_incomplete_items,
                "repair_count": len(res.actions),
                "actions": [
                    {
                        "code": a.code,
                        "offset": a.offset,
                        "description": redact_text(a.description),
                    }
                    for a in res.actions
                ],
                "error": redact_text(res.error) if res.error is not None else None,
            }
            for idx, res in enumerate(jsonl_result.results, start=1)
        ],
        "error": redact_text(jsonl_result.error) if jsonl_result.error is not None else None,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def render_rules_table(rules: tuple[RuleSpec, ...] = ()) -> str:
    """Render the built-in JTH001-JTH009 repair rules table."""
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
