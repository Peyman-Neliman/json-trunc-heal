"""CLI subcommands, output formats, exit codes, and stdin/file tests."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from json_trunc_heal import ExitCode, __version__
from json_trunc_heal.cli import MAX_INPUT_BYTES, main

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_version_and_help_and_rules(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["version"]) == int(ExitCode.OK)
    assert capsys.readouterr().out.strip() == f"json-trunc-heal {__version__}"

    assert main(["--version"]) == int(ExitCode.OK)
    assert capsys.readouterr().out.strip() == f"json-trunc-heal {__version__}"

    assert main([]) == int(ExitCode.OK)
    assert "usage: json-trunc-heal" in capsys.readouterr().out

    assert main(["rules"]) == int(ExitCode.OK)
    table_out = capsys.readouterr().out
    assert "JTH001" in table_out and "JTH008" in table_out

    assert main(["rules", "--json"]) == int(ExitCode.OK)
    rules_payload = json.loads(capsys.readouterr().out)
    assert rules_payload["schema_version"] == "1.0"
    assert len(rules_payload["rules"]) == 8


def test_heal_examples_all_formats_and_check(capsys: pytest.CaptureFixture[str]) -> None:
    trunc_file = str(REPO_ROOT / "examples" / "truncated_llm_output.txt")
    valid_file = str(REPO_ROOT / "examples" / "valid_payload.json")

    # Default JSON output (indented)
    assert main(["heal", trunc_file]) == int(ExitCode.OK)
    healed = json.loads(capsys.readouterr().out)
    assert healed["service"] == "billing-api"
    assert healed["healthy"] is True
    assert len(healed["items"]) == 2

    # Compact JSON output
    assert main(["heal", trunc_file, "--compact"]) == int(ExitCode.OK)
    compact_out = capsys.readouterr().out.strip()
    assert "\n" not in compact_out
    assert json.loads(compact_out) == healed

    # Table report output
    assert main(["heal", trunc_file, "--format", "table"]) == int(ExitCode.OK)
    tbl = capsys.readouterr().out
    assert "status=REPAIRED" in tbl
    assert "JTH001" in tbl and "JTH007" in tbl
    assert "REPAIRED:" in tbl

    # --report flag defaults to report-json (even if --format json also passed)
    assert main(["heal", trunc_file, "--report"]) == int(ExitCode.OK)
    rep = json.loads(capsys.readouterr().out)
    assert rep["schema_version"] == "1.0"
    assert rep["ok"] is True
    assert rep["was_valid"] is False
    assert rep["repair_count"] >= 5

    assert main(["heal", trunc_file, "--report", "--format", "json"]) == int(ExitCode.OK)
    rep2 = json.loads(capsys.readouterr().out)
    assert rep2["status"] == "REPAIRED"

    # --check exits 1 when repairs are required, 0 when already valid
    assert main(["heal", trunc_file, "--check", "--format", "table"]) == int(ExitCode.UNRECOVERABLE)
    capsys.readouterr()

    assert main(["heal", valid_file, "--check", "--format", "table"]) == int(ExitCode.OK)
    valid_tbl = capsys.readouterr().out
    assert "status=VALID" in valid_tbl
    assert "VALID:" in valid_tbl


def test_heal_stdin_and_strict_and_unrecoverable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"from_stdin": tru'))
    assert main(["heal", "-", "--compact"]) == int(ExitCode.OK)
    assert capsys.readouterr().out.strip() == '{"from_stdin":true}'

    # Default omitted target also reads stdin
    monkeypatch.setattr(sys, "stdin", io.StringIO("[1, 2,"))
    assert main(["heal", "--compact"]) == int(ExitCode.OK)
    assert capsys.readouterr().out.strip() == "[1,2]"

    # --strict rejects Python literal with exit 1
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"flag": True}'))
    assert main(["heal", "--strict"]) == int(ExitCode.UNRECOVERABLE)
    err_out = capsys.readouterr().err
    assert "ERROR:" in err_out

    # Unrecoverable file in table and report-json formats
    junk = tmp_path / "junk.txt"
    junk.write_text("Nothing resembling JSON exists here.", encoding="utf-8")

    assert main(["heal", str(junk), "--format", "table"]) == int(ExitCode.UNRECOVERABLE)
    assert "UNRECOVERABLE:" in capsys.readouterr().out

    assert main(["heal", str(junk), "--format", "report-json"]) == int(ExitCode.UNRECOVERABLE)
    bad_rep = json.loads(capsys.readouterr().out)
    assert bad_rep["ok"] is False
    assert bad_rep["status"] == "UNRECOVERABLE"
    assert bad_rep["error"] is not None


def test_cli_operational_errors_exit_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Missing file
    assert main(["heal", str(tmp_path / "does_not_exist.json")]) == int(ExitCode.ERROR)
    assert "ERROR:" in capsys.readouterr().err

    # Directory path
    assert main(["heal", str(tmp_path)]) == int(ExitCode.ERROR)
    assert "directory" in capsys.readouterr().err.lower()

    # Invalid UTF-8 binary file
    bad_utf8 = tmp_path / "binary.dat"
    bad_utf8.write_bytes(b"\xff\xfe\x80\x81")
    assert main(["heal", str(bad_utf8)]) == int(ExitCode.ERROR)
    assert "UTF-8" in capsys.readouterr().err

    # Oversized file (> 10 MiB)
    huge = tmp_path / "huge.json"
    huge.write_bytes(b" " * (MAX_INPUT_BYTES + 16))
    assert main(["heal", str(huge)]) == int(ExitCode.ERROR)
    assert "limit" in capsys.readouterr().err.lower()

    # Oversized stdin
    monkeypatch.setattr(sys, "stdin", io.StringIO("a" * (MAX_INPUT_BYTES + 16)))
    assert main(["heal", "-"]) == int(ExitCode.ERROR)
    assert "limit" in capsys.readouterr().err.lower()

    # Invalid CLI flag
    assert main(["heal", "--unknown-flag"]) == int(ExitCode.ERROR)
    capsys.readouterr()


def test_module_entrypoint_runs_cleanly() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "json_trunc_heal", "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == f"json-trunc-heal {__version__}"


def test_pathological_nesting_does_not_traceback() -> None:
    from json_trunc_heal.healer import heal_json

    result = heal_json("[" * 100_000)
    assert result.ok is False
    assert result.error is not None and "depth" in result.error.lower()
