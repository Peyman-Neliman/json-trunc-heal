# Changelog

All notable changes to `json-trunc-heal` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.0] - 2026-12-31

### Added
- Explicit truncation classification on `HealResult` (`was_truncated`, `truncation_risk`: `"none" | "structural" | "numeric-eof"`, `dropped_incomplete_items`) plus `--fail-on-truncation` / `fail_on_truncation=True` to allow syntax-only fixes while rejecting cut-off numbers (`12500 -> 125`) and truncated structures before downstream schema validation.
- `--drop-incomplete` / `drop_incomplete=True` to prune partially-truncated trailing array elements or incomplete trailing object fields cleanly for streaming UI previews.
- Rule `JTH009` (`strip-thinking-tags`): strips `<think>...</think>`, `<reasoning>...</reasoning>`, and `<thought>...</thought>` wrapper blocks from reasoning models (and fails cleanly on unclosed thinking blocks).
- Streaming NDJSON / JSON Lines support (`--jsonl` CLI flag and `heal_jsonl()` / `JsonlHealResult` Python API) with `json`, `table`, and `report-json` outputs.

### Security & Hardening
- Policy P1 network-safe path resolution (`_paths.py`): blocks UNC, `\\wsl$\`, mapped Windows remote drives (`GetDriveTypeW == 4`), and links to network shares with zero OS probes.
- Tightened file/stdin cap to bounded 5 MiB reads (`fh.read(MAX_INPUT_BYTES + 1)`), added actionable UTF-16 BOM hint for Windows PowerShell 5.1, invisible Unicode Tag / Bidi / ANSI output sanitization (`sanitize_output`), and silent exit `2` on closed pipes (`BrokenPipeError`).

## [0.1.1] - 2026-12-20

### Fixed
- Pathologically deep container nesting (e.g. `100,000` nested `[`) now returns a clean unrecoverable `HealResult` (exit `1`) instead of raising an unhandled stdlib `RecursionError` traceback.

## [0.1.0] - 2026-12-20

### Added
- Deterministic, zero-dependency state-machine JSON repair engine (`heal_json`, `loads_healed`, `HealResult`, `RepairAction`, `ExitCode`) supporting repair rules `JTH001`–`JTH008`:
  - `JTH001`: UTF-8 BOM and leading/trailing conversational prose stripping.
  - `JTH002`: Closed and unclosed Markdown code fence unwrapping (```` ```json ```` / ```` ``` ````).
  - `JTH003`: Single-line (`//`) and block (`/* ... */`) comment stripping outside strings.
  - `JTH004`: Trailing comma removal before `}` / `]` and at truncated EOF.
  - `JTH005`: Truncated string closing, dangling trailing backslash removal, incomplete `\uXXXX` escape cleanup, and raw control-character escaping.
  - `JTH006`: Truncated key/value pair pruning, incomplete literal prefix completion (`tru`/`fals`/`nul`), and incomplete numeric tail trimming (`12.`, `1e`, `1e+`).
  - `JTH007`: Exact LIFO stack closing of unclosed nested objects `{` and arrays `[`.
  - `JTH008`: Non-JSON Python/JS literal conversion (`True`, `False`, `None`, `NaN`, `Infinity`, `undefined`) and single-quoted string conversion (disabled in `strict_mode=True`).
- CLI (`json-trunc-heal heal`, `rules`, `version` / `--version`) with `--format json|table|report-json`, `--report`, `--compact`, `--check`, `--strict`, `--redact-secrets`, and stdin (`-`) support.
- Home-path and secret redaction across diagnostic tables, JSON reports, and stderr errors, backed by automated secret canary tests (`CANARY_SECRET_DO_NOT_LEAK_99`).
- Hardened 8-job cross-platform SHA-pinned CI workflow and OIDC Trusted Publishing release workflow.
