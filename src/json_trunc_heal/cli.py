"""Command-line interface for json-trunc-heal."""

from __future__ import annotations

import argparse
import contextlib
import errno
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from json_trunc_heal import __version__
from json_trunc_heal._paths import safe_resolve
from json_trunc_heal.formatters import (
    render_healed_json,
    render_jsonl_healed,
    render_jsonl_report_json,
    render_jsonl_report_table,
    render_report_json,
    render_report_table,
    render_rules_json,
    render_rules_table,
)
from json_trunc_heal.healer import heal_json, heal_jsonl
from json_trunc_heal.models import RULES, ExitCode, InputError
from json_trunc_heal.redactor import redact_path, redact_text

MAX_INPUT_BYTES = 5 * 1024 * 1024  # 5 MiB safety bound
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")


def configure_utf8_streams() -> None:
    """Ensure stdout/stderr emit UTF-8 cleanly on Windows cp1252 consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(OSError):
                reconfigure(encoding="utf-8", errors="replace")


def _decode_utf8(raw_bytes: bytes, label: str) -> str:
    if raw_bytes[:2] in _UTF16_BOMS:
        raise InputError(
            f"Input file is not valid UTF-8 (it is UTF-16, typical of Windows PowerShell 5.1 '>' "
            f"or Out-File; re-save it as UTF-8): {label}"
        )
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InputError(f"Input file is not valid UTF-8: {label}") from exc


def _read_stdin() -> str:
    """Read stdin as UTF-8 bytes: in text mode, Windows decodes a pipe with the ANSI code page."""
    buffer = getattr(sys.stdin, "buffer", None)
    raw: str | bytes = (buffer or sys.stdin).read(MAX_INPUT_BYTES + 1)
    raw_bytes = raw.encode("utf-8", errors="replace") if isinstance(raw, str) else raw
    if len(raw_bytes) > MAX_INPUT_BYTES:
        raise InputError(f"Stdin payload exceeds {MAX_INPUT_BYTES // (1024 * 1024)} MiB limit.")
    return raw if isinstance(raw, str) else _decode_utf8(raw, "<stdin>")


def _read_input(target: str) -> tuple[str, str]:
    """Read raw UTF-8 text from stdin ('-') or a local file path (strictly read-only)."""
    if target == "-":
        return _read_stdin(), "<stdin>"

    path = Path(target)
    safe_label = redact_path(target)
    resolved = safe_resolve(path)
    try:
        if not resolved.exists():
            raise InputError(f"Input file not found: {safe_label}")
        if resolved.is_dir():
            raise InputError(f"Input path is a directory, expected file: {safe_label}")
        with resolved.open("rb") as fh:
            if os.fstat(fh.fileno()).st_size > MAX_INPUT_BYTES:
                raise InputError(
                    f"Input file exceeds {MAX_INPUT_BYTES // (1024 * 1024)} MiB limit: {safe_label}"
                )
            raw_bytes = fh.read(MAX_INPUT_BYTES + 1)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise InputError(f"Failed to read input file {safe_label}: {reason}") from None

    if len(raw_bytes) > MAX_INPUT_BYTES:
        raise InputError(
            f"Input file exceeds {MAX_INPUT_BYTES // (1024 * 1024)} MiB limit: {safe_label}"
        )

    return _decode_utf8(raw_bytes, safe_label), target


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
    heal_p.add_argument(
        "--fail-on-truncation",
        action="store_true",
        help=(
            "Allow syntax-only repairs (fences, prose, comments, trailing commas, JTH008/JTH009) "
            "but exit 1 if the payload was truncated (e.g. cut-off numbers or unclosed containers)."
        ),
    )
    heal_p.add_argument(
        "--drop-incomplete",
        action="store_true",
        help=(
            "Drop partially-truncated trailing array elements or incomplete key/value fields "
            "instead of preserving half-written values."
        ),
    )
    heal_p.add_argument(
        "--jsonl",
        action="store_true",
        help="Repair streaming NDJSON / JSON Lines input line-by-line.",
    )

    # rules subcommand
    rules_p = subparsers.add_parser(
        "rules",
        help="List all deterministic JSON repair rules (JTH001-JTH009).",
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


def _is_closed_pipe(exc: BaseException) -> bool:
    """Windows reports a reader that went away as EINVAL instead of EPIPE."""
    return isinstance(exc, BrokenPipeError) or (
        os.name == "nt" and isinstance(exc, OSError) and exc.errno == errno.EINVAL
    )


def _discard_stdout() -> None:
    """Point stdout at the null device so the interpreter's exit flush cannot fail again."""
    with contextlib.suppress(OSError, ValueError):
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning clean POSIX/Windows exit codes (0, 1, 2)."""
    try:
        code = _run(argv)
        # stdout is block-buffered on a pipe: flush here, or a closed reader only surfaces at
        # interpreter shutdown as exit code 120 plus an "Exception ignored" message.
        sys.stdout.flush()
        return code
    except Exception as exc:
        if _is_closed_pipe(exc):
            _discard_stdout()
            return int(ExitCode.ERROR)
        # Last-resort guard: a traceback exits 1, which callers read as "unrecoverable JSON", and
        # leaks home paths from frame filenames. Report a redacted one-liner and exit 2.
        detail = " ".join(redact_text(str(exc)).split())[:300]
        print(f"ERROR: internal error ({type(exc).__name__}): {detail}", file=sys.stderr)
        return int(ExitCode.ERROR)


def _run(argv: Sequence[str] | None) -> int:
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

        effective_format = args.output_format
        if effective_format is None:
            effective_format = "report-json" if args.report else "json"
        elif args.report and effective_format == "json":
            effective_format = "report-json"

        if args.jsonl:
            jsonl_res = heal_jsonl(
                raw_text,
                strict_mode=bool(args.strict),
                fail_on_truncation=bool(args.fail_on_truncation),
                drop_incomplete=bool(args.drop_incomplete),
            )
            if effective_format == "table":
                print(
                    render_jsonl_report_table(
                        jsonl_res,
                        source=source_label,
                        tool_version=__version__,
                    )
                )
            elif effective_format == "report-json":
                print(
                    render_jsonl_report_json(
                        jsonl_res,
                        source=source_label,
                        tool_version=__version__,
                    )
                )
            else:
                healed_ndjson = render_jsonl_healed(
                    jsonl_res, redact_secrets=bool(args.redact_secrets)
                )
                if healed_ndjson:
                    print(healed_ndjson)
                if not jsonl_res.ok:
                    safe_err = redact_text(
                        jsonl_res.error or "JSONL input contained unrecoverable lines."
                    )
                    print(f"ERROR: {safe_err}", file=sys.stderr)

            if not jsonl_res.ok:
                return int(ExitCode.UNRECOVERABLE)
            untouched = (
                jsonl_res.lines_valid == jsonl_res.lines_total and not jsonl_res.wrapper_actions
            )
            if args.check and not untouched:
                return int(ExitCode.UNRECOVERABLE)
            return int(ExitCode.OK)

        result = heal_json(
            raw_text,
            strict_mode=bool(args.strict),
            fail_on_truncation=bool(args.fail_on_truncation),
            drop_incomplete=bool(args.drop_incomplete),
        )
        input_bytes = len(raw_text.encode("utf-8"))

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
