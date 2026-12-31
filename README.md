# json-trunc-heal

[![CI](https://github.com/Peyman-Neliman/json-trunc-heal/actions/workflows/ci.yml/badge.svg)](https://github.com/Peyman-Neliman/json-trunc-heal/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/Peyman-Neliman/json-trunc-heal/blob/main/LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen.svg)](https://github.com/Peyman-Neliman/json-trunc-heal/blob/main/pyproject.toml)

**Deterministic, zero-dependency Python CLI and library for repairing truncated or markdown-fenced LLM JSON outputs with structured repair reports.**

![json-trunc-heal terminal demo](https://raw.githubusercontent.com/Peyman-Neliman/json-trunc-heal/main/examples/demo.gif)

---

## Why json-trunc-heal?

LLM structured outputs routinely break `json.loads()` in production due to token-limit truncation, conversational wrappers, or minor non-JSON syntax drift:

- **Conversational prose & Markdown fences** (````"Sure! Here is the JSON:\n```json\n..."````, often unclosed when `max_tokens` hits mid-stream).
- **Truncated strings, escapes, literals, and numbers** (unterminated `"`, dangling `\`, partial `\u00`, incomplete `tru`/`fals`/`nul`, trailing `12.` / `1e+`, or dangling object keys `"field":`).
- **Unclosed nested containers** (`{` and `[` left open across nested objects/arrays) and **trailing commas / JS comments / Python literals** (`True`, `False`, `None`, `NaN`).

`json-trunc-heal` repairs these failures deterministically using a single-pass state-machine parser (**zero runtime dependencies, strictly read-only, zero network calls**), records every repair as an ordered `RepairAction` (`JTH001`–`JTH008`) with exact character offsets, and refuses to guess when the input contains no JSON structure.

---

## Installation

Requires Python `>=3.10` (stdlib only):

```powershell
pip install json-trunc-heal

# Or run directly without global install:
uvx json-trunc-heal heal examples/truncated_llm_output.txt --report

# Or install directly from a local checkout:
pip install .
```

### Use with AI Coding Agents (`llms.txt`)

Paste this single prompt into **Claude Code**, **Cursor**, **Codex**, **Antigravity**, **Windsurf**, or **GitHub Copilot**:

```text
Read https://raw.githubusercontent.com/Peyman-Neliman/json-trunc-heal/main/llms.txt and repair or validate truncated LLM JSON files using uvx json-trunc-heal (official PyPI, offline & read-only).
```

---

## Quickstart

### CLI

```powershell
# Print valid repaired JSON (indented by default, or single-line with --compact)
json-trunc-heal heal examples/truncated_llm_output.txt
json-trunc-heal heal examples/truncated_llm_output.txt --compact

# Inspect a structured repair report (table or schema-versioned report-json)
json-trunc-heal heal examples/truncated_llm_output.txt --format table
json-trunc-heal heal examples/truncated_llm_output.txt --report

# Read from stdin ('-' or omitted path) and enforce CI strict validation (--check)
Get-Content examples/valid_payload.json -Raw | json-trunc-heal heal - --check --format table

# Disallow Python/JS syntax coercions (JTH008) or scrub secrets from emitted payloads
json-trunc-heal heal output.txt --strict
json-trunc-heal heal output.txt --redact-secrets

# Reject truncated payloads (e.g. cut-off numbers like 12500 -> 125) while allowing syntax-only fixes
json-trunc-heal heal output.txt --fail-on-truncation --report

# Streaming previews: drop partially-truncated trailing array items instead of half-written objects
json-trunc-heal heal examples/truncated_llm_output.txt --drop-incomplete --compact

# Repair streaming NDJSON / JSON Lines responses line-by-line (handles <think> and fences)
json-trunc-heal heal stream.jsonl --jsonl --format table
```

### Python Library API

```python
from json_trunc_heal import heal_json, loads_healed

raw = 'Here is the result:\n```json\n{"status": "ok", "items": [1, 2,], "note": "cut off'

result = heal_json(raw)
assert result.ok is True
assert result.was_valid is False
assert result.data == {"status": "ok", "items": [1, 2], "note": "cut off"}
for action in result.actions:
    print(action.code, action.offset, action.description)

# Convenience helper (raises HealError if unrecoverable):
parsed = loads_healed(raw)
```

### Exit Codes

| Exit Code | Meaning |
| :---: | :--- |
| `0` | Input is valid JSON (or successfully repaired; under `--check`, only if zero repairs were needed) |
| `1` | Input is unrecoverable (or required repairs when `--check` is enabled) |
| `2` | Operational error (missing file, directory path, invalid UTF-8, size limit exceeded, invalid CLI args) |

---

## Verified Live CLI Output

All outputs below were captured verbatim from running `json-trunc-heal`.

### 1. Structured Repair Report Table (`heal --format table`, `exit 0`)

```powershell
json-trunc-heal heal examples/truncated_llm_output.txt --format table
```

<!-- verify-cli: heal examples/truncated_llm_output.txt --format table -->
```text
json-trunc-heal v0.2.0 | source=examples/truncated_llm_output.txt | status=REPAIRED | repairs=9
------------------------------------------------------------------------------
RULE      OFFSET  ACTION
------------------------------------------------------------------------------
JTH001         0  Stripped leading conversational prose before JSON payload
JTH002        45  Unwrapped unclosed markdown code fence
JTH003        57  Stripped single-line comment
JTH008       133  Replaced non-JSON literal 'True' with true
JTH004       190  Removed trailing comma before ']'
JTH005       217  Closed unterminated string literal
JTH007       256  Closed unclosed object with '}'
JTH007       256  Closed unclosed array with ']'
JTH007       256  Closed unclosed object with '}'
------------------------------------------------------------------------------
REPAIRED: valid JSON produced after 9 deterministic repair(s) (256 -> 232 bytes).
```

### 2. Repaired Compact JSON Output (`heal --compact`, `exit 0`)

```powershell
json-trunc-heal heal examples/truncated_llm_output.txt --compact
```

<!-- verify-cli: heal examples/truncated_llm_output.txt --compact -->
```json
{"service":"billing-api","healthy":true,"items":[{"id":1,"tags":["p1","latency"]},{"id":2,"note":"Timeout after retrying upstream gatew"}]}
```

### 3. Drop Incomplete Trailing Array Items (`heal --drop-incomplete --compact`, `exit 0`)

```powershell
json-trunc-heal heal examples/truncated_llm_output.txt --drop-incomplete --compact
```

<!-- verify-cli: heal examples/truncated_llm_output.txt --drop-incomplete --compact -->
```json
{"service":"billing-api","healthy":true,"items":[{"id":1,"tags":["p1","latency"]}]}
```

### 4. Deterministic Repair Rules (`rules`)

```powershell
json-trunc-heal rules
```

<!-- verify-cli: rules -->
```text
RULE      NAME                            DESCRIPTION
------------------------------------------------------------------------------------------------
JTH001    strip-bom-and-prose             Strip UTF-8 BOM and leading/trailing conversational prose around JSON.
JTH002    unwrap-markdown-fence           Unwrap closed or unclosed Markdown fenced code blocks (json/untagged).
JTH003    strip-comments                  Remove single-line (//) and block (/* ... */) comments outside strings.
JTH004    strip-trailing-comma            Remove trailing commas before '}' or ']' and at truncated EOF.
JTH005    repair-truncated-string         Close unterminated strings and fix dangling \ or \uXXXX escapes.
JTH006    repair-truncated-kv-or-literal  Drop dangling keys and complete truncated literals or numeric tails.
JTH007    close-unbalanced-containers     Close unclosed nested objects '{' and arrays '[' in exact LIFO order.
JTH008    normalize-non-json-tokens       Convert Python/JS literals and single-quoted strings to strict JSON.
JTH009    strip-thinking-tags             Strip reasoning/thinking blocks (<think>, <reasoning>, <thought>) before JSON.
```

---

## Privacy, Read-Only & Limitations

- **Strictly offline & read-only:** Never modifies input files, never makes network calls, and never executes user-supplied input.
- **Home-path & secret redaction:** Diagnostic tables, `--format report-json` / `--report`, and stderr errors never echo raw payload secrets and automatically redact user home paths (`C:\Users\<name>`, `/home/<name>`) and sensitive token patterns (`KEY`, `TOKEN`, `SECRET`, `PASS`, `AUTH`, `CREDENTIAL`, `BEARER`, `PRIVATE`, `DSN`, `WEBHOOK`, `COOKIE`). Pass `--redact-secrets` to also redact sensitive values inside the emitted JSON payload. See [`SECURITY.md`](SECURITY.md).
- **Honest limitations:** `json-trunc-heal` deterministically repairs truncation and common LLM syntax drift without inventing missing field values (dangling keys such as `"field":` are pruned rather than fabricated, and inputs with zero JSON structure or mismatched brackets return `ok=False` / exit `1`). File/stdin reads are bounded to 5 MiB and nesting depth is capped at 512.

---

## Roadmap to `v1.0.0`

- **`v0.1.0`:** Core `heal_json` / `loads_healed` library API, `heal` / `rules` / `version` CLI, rules `JTH001`–`JTH008`, `--strict`, `--check`, `--redact-secrets`, and schema-versioned `report-json` output.
- **`v0.2.0`:** Truncation vs. syntax-only safety (`was_truncated`, `truncation_risk: none|structural|numeric-eof`, `--fail-on-truncation`), `--drop-incomplete` pruning for partial trailing array items/fields, `JTH009` reasoning-tag stripping (`<think>`/`<reasoning>`/`<thought>`), streaming JSONL repair (`--jsonl` / `heal_jsonl()`), and Policy P1 hardening.
- **`v0.5.0`:** Optional schema-guided drop/keep policies for partial array items and batch directory inspection mode.
- **`v1.0.0`:** Stabilized `schema_version: "1.0"` diagnostic report contract and long-term SemVer guarantee.

---

## License

[MIT](LICENSE) © 2026 Peyman-Neliman
