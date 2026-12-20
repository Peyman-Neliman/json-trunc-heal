"""Command-line interface for json-trunc-heal."""

from __future__ import annotations

import argparse
import contextlib
import sys
from collections.abc import Sequence
from pathlib import Path

from json_trunc_heal import __version__
from json_trunc_heal.formatters import (
    render_healed_json,
    render_report_json,
    render_report_table,
    render_rules_json,
    render_rules_table,
)
from json_trunc_heal.healer import heal_json
from json_trunc_heal.models import RULES, ExitCode, InputError
from json_trunc_heal.redactor import redact_path, redact_text

MAX_INPUT_BYTES = 10 * 1024 * 1024  # 10 MiB safety bound


def configure_utf8_streams() -> None:
    """Ensure stdout/stderr emit UTF-8 cleanly on Windows cp1252 consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(OSError):
                reconfigure(encoding="utf-8", errors="replace")


def _read_input(target: str) -> tuple[str, str]:
    """Read raw UTF-8 text from stdin ('-') or a local file path (strictly read-only)."""
    if target == "-":
        raw = sys.stdin.read(MAX_INPUT_BYTES + 1)
        if len(raw.encode("utf-8", errors="replace")) > MAX_INPUT_BYTES:
            raise InputError(f"Stdin payload exceeds {MAX_INPUT_BYTES // (1024 * 1024)} MiB limit.")
        return raw, "<stdin>"

    path = Path(target)
    safe_label = redact_path(target)
    try:
        if not path.exists():
            raise InputError(f"Input file not found: {safe_label}")
        if path.is_dir():
            raise InputError(f"Input path is a directory, expected file: {safe_label}")
        size = path.stat().st_size
        if size > MAX_INPUT_BYTES:
            raise InputError(
                f"Input file exceeds {MAX_INPUT_BYTES // (1024 * 1024)} MiB limit: {safe_label}"
            )
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise InputError(f"Failed to read input file {safe_label}: {exc}") from exc

    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InputError(f"Input file is not valid UTF-8: {safe_label}") from exc

    return raw_text, target


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="json-trunc-heal",
        description=(
            "Deterministic, zero-dependency Python CLI and library for repairing truncated "
            "or markdown-fenced LLM JSON outputs with structured repair reports."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"json-trunc-heal {__version__}",
    )

    subparsers = parser.add_subparsers(dest="subcommand")

    # heal subcommand
    heal_p = subparsers.add_parser(
        "heal",
        help="Repair truncated or markdown-fenced JSON from a file or stdin ('-').",
    )
    heal_p.add_argument(
        "target",
        nargs="?",
        default="-",
        help="Path to input file, or '-' to read from stdin (default: '-').",
    )
    heal_p.add_argument(
        "--report",
        action="store_true",
        help="Emit a structured repair report instead of raw JSON (defaults to report-json).",
    )
    heal_p.add_argument(
        "--format",
        choices=("json", "table", "report-json"),
        default=None,
        dest="output_format",
        help="Output format: json (default), table, or report-json.",
    )
    heal_p.add_argument(
        "--compact",
        action="store_true",
        help="Emit single-line compact JSON when outputting repaired JSON.",
    )
    heal_p.add_argument(
        "--check",
        action="store_true",
        help="Exit 0 only if input is already valid JSON requiring zero repairs; else exit 1.",
    )
    heal_p.add_argument(
        "--strict",
        action="store_true",
        help="Disallow JTH008 non-JSON syntax conversions (Python/JS literals and single quotes).",
    )
    heal_p.add_argument(
        "--redact-secrets",
        action="store_true",
        help="Redact secret-named keys, tokens, and home paths in emitted JSON payloads.",
    )

    # rules subcommand
    rules_p = subparsers.add_parser(
        "rules",
        help="List all deterministic JSON repair rules (JTH001-JTH008).",
    )
    rules_p.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON.",
    )

    # version subcommand
    subparsers.add_parser("version", help="Print the installed json-trunc-heal version.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning clean POSIX/Windows exit codes (0, 1, 2)."""
    configure_utf8_streams()
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else int(ExitCode.ERROR)

    if args.subcommand == "version":
        print(f"json-trunc-heal {__version__}")
        return int(ExitCode.OK)

    if args.subcommand == "rules":
        output = (
            render_rules_json(RULES, tool_version=__version__)
            if args.as_json
            else render_rules_table(RULES)
        )
        print(output)
        return int(ExitCode.OK)

    if args.subcommand == "heal":
        try:
            raw_text, source_label = _read_input(args.target)
        except InputError as exc:
            print(f"ERROR: {redact_text(str(exc))}", file=sys.stderr)
            return int(ExitCode.ERROR)

        result = heal_json(raw_text, strict_mode=bool(args.strict))
        input_bytes = len(raw_text.encode("utf-8"))

        effective_format = args.output_format
        if effective_format is None:
            effective_format = "report-json" if args.report else "json"
        elif args.report and effective_format == "json":
            effective_format = "report-json"

        healed_payload: str | None = None
        output_bytes: int | None = None
        if result.ok:
            healed_payload = render_healed_json(
                result,
                compact=bool(args.compact),
                redact_secrets=bool(args.redact_secrets),
            )
            output_bytes = len(healed_payload.encode("utf-8"))

        if effective_format == "table":
            print(
                render_report_table(
                    result,
                    source=source_label,
                    tool_version=__version__,
                    input_bytes=input_bytes,
                    output_bytes=output_bytes,
                )
            )
        elif effective_format == "report-json":
            print(
                render_report_json(
                    result,
                    source=source_label,
                    tool_version=__version__,
                    input_bytes=input_bytes,
                    output_bytes=output_bytes,
                )
            )
        else:
            if result.ok and healed_payload is not None:
                print(healed_payload)
            else:
                safe_err = redact_text(result.error or "Input cannot be repaired into valid JSON.")
                print(f"ERROR: {safe_err}", file=sys.stderr)

        if not result.ok:
            return int(ExitCode.UNRECOVERABLE)
        if args.check and not result.was_valid:
            return int(ExitCode.UNRECOVERABLE)
        return int(ExitCode.OK)

    parser.print_help()
    return int(ExitCode.OK)


if __name__ == "__main__":
    raise SystemExit(main())
