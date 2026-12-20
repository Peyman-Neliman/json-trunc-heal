"""Security, home-path redaction, read-only, and secret canary non-leak tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from json_trunc_heal import ExitCode, heal_json
from json_trunc_heal.cli import main
from json_trunc_heal.redactor import REDACTED, redact_json_value, redact_path, redact_text

CANARY = "CANARY_SECRET_DO_NOT_LEAK_99"


def test_home_paths_are_redacted_across_windows_and_posix() -> None:
    assert redact_path(r"C:\Users\Alice\payloads\out.txt") == r"~\payloads\out.txt"
    assert redact_path("C:/Users/Alice/payloads/out.txt") == "~/payloads/out.txt"
    assert redact_path("/home/alice/payloads/out.txt") == "~/payloads/out.txt"
    assert redact_path("/Users/alice/payloads/out.txt") == "~/payloads/out.txt"
    assert redact_path("") == ""
    assert redact_text("") == ""


def test_redactor_scrubs_all_secret_patterns() -> None:
    sample = (
        f"path=C:\\Users\\Alice\\dir API_KEY={CANARY} AUTH_TOKEN={CANARY} "
        f'CLIENT_SECRET="{CANARY}" DB_PASS={CANARY} CREDENTIAL={CANARY} '
        f"PRIVATE_KEY={CANARY} DB_DSN={CANARY} WEBHOOK_URL={CANARY} "
        f"SESSION_COOKIE={CANARY} Authorization: Bearer {CANARY} "
        f'"TOKEN": "{CANARY}" hf_CANARY0000000000000000 ghp_CANARY0000000000000000'
    )
    scrubbed = redact_text(sample)
    assert "Alice" not in scrubbed
    assert CANARY not in scrubbed
    assert "hf_CANARY" not in scrubbed
    assert "ghp_CANARY" not in scrubbed
    assert REDACTED in scrubbed


def test_canary_secrets_never_leak_in_reports_tables_or_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Missing Windows-style user home path must redact username on stderr
    assert main(["heal", r"C:\Users\AlicePrivate\missing_payload.txt"]) == int(ExitCode.ERROR)
    cap = capsys.readouterr()
    assert "AlicePrivate" not in cap.err
    assert "AlicePrivate" not in cap.out
    assert "~" in cap.err

    # 2. Truncated JSON containing secret canary must NEVER leak in table or report-json
    secret_trunc = tmp_path / "secret_truncated.txt"
    secret_trunc.write_text(
        f'```json\n{{"API_KEY": "{CANARY}", "AUTH_TOKEN": "Bearer {CANARY}", '
        f'"WEBHOOK": "https://hooks.example.com/{CANARY}", "note": "cut off',
        encoding="utf-8",
    )

    assert main(["heal", str(secret_trunc), "--format", "table"]) == int(ExitCode.OK)
    cap_tbl = capsys.readouterr()
    assert CANARY not in cap_tbl.out
    assert CANARY not in cap_tbl.err

    assert main(["heal", str(secret_trunc), "--format", "report-json"]) == int(ExitCode.OK)
    cap_rep = capsys.readouterr()
    assert CANARY not in cap_rep.out
    assert CANARY not in cap_rep.err

    # 3. --redact-secrets scrubs secret values and home paths inside healed JSON payload
    secret_with_path = tmp_path / "secret_with_path.txt"
    secret_with_path.write_text(
        f'{{"API_KEY": "{CANARY}", "DB_PASS": "{CANARY}", "status": "ok", '
        f'"log_path": "C:/Users/AlicePrivate/run.log", '
        f'"nested": [{{"bearer": "Bearer {CANARY}", "count": 2',
        encoding="utf-8",
    )
    assert main(["heal", str(secret_with_path), "--redact-secrets"]) == int(ExitCode.OK)
    cap_red = capsys.readouterr()
    assert CANARY not in cap_red.out
    assert "AlicePrivate" not in cap_red.out
    parsed = json.loads(cap_red.out)
    assert parsed["API_KEY"] == REDACTED
    assert parsed["DB_PASS"] == REDACTED
    assert parsed["status"] == "ok"
    assert parsed["log_path"] == "~/run.log"
    assert parsed["nested"][0]["bearer"] == REDACTED
    assert parsed["nested"][0]["count"] == 2

    # 4. Unrecoverable input containing canary secret must never leak on stderr/stdout
    broken_secret = tmp_path / "broken_secret.txt"
    broken_secret.write_text(
        f'API_SECRET="{CANARY}" not valid json {{invalid_token: {CANARY}}}',
        encoding="utf-8",
    )
    assert main(["heal", str(broken_secret)]) == int(ExitCode.UNRECOVERABLE)
    cap_bad = capsys.readouterr()
    assert CANARY not in cap_bad.out
    assert CANARY not in cap_bad.err

    res_bad = heal_json(f"TOKEN={CANARY} no json here")
    assert res_bad.ok is False
    assert res_bad.error is not None
    assert CANARY not in res_bad.error


def test_redact_json_value_preserves_primitives() -> None:
    data = {"count": 5, "ok": True, "secret_token": CANARY, "items": ["safe", f"Bearer {CANARY}"]}
    red = redact_json_value(data)
    assert red["count"] == 5
    assert red["ok"] is True
    assert red["secret_token"] == REDACTED
    assert red["items"] == ["safe", f"Bearer {REDACTED}"]


def test_cli_is_strictly_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "input.txt"
    original = '```json\n{"a": 1, "b": "trunc'
    target.write_text(original, encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert main(["heal", str(target)]) == int(ExitCode.OK)
    assert main(["heal", str(target), "--format", "table"]) == int(ExitCode.OK)
    assert main(["heal", str(target), "--format", "report-json"]) == int(ExitCode.OK)
    assert target.read_text(encoding="utf-8") == original
    assert [p.name for p in tmp_path.iterdir()] == ["input.txt"]
