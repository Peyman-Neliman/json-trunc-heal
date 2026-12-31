"""Regression tests for the Wave 6 pre-push audit (cut-off values, JSONL, encodings, hardening)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from json_trunc_heal import _paths, cli, heal_json, heal_jsonl
from json_trunc_heal.cli import main
from json_trunc_heal.models import ExitCode
from json_trunc_heal.redactor import redact_text

SRC = Path(__file__).resolve().parents[1] / "src"
WRAPPERS = {
    "bare": "{}",
    "LF": "{}\n",
    "CRLF": "{}\r\n",
    "blank lines": "{}\n\n\n",
    "open fence": "```json\n{}",
    "closed fence": "Here:\n```json\n{}\n```\n",
}


def _run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    rc = main(argv)
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def _cli(stdin: bytes, *argv: str) -> subprocess.CompletedProcess[bytes]:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUNBUFFERED", "PYTHONUTF8")}
    env.update(PYTHONPATH=str(SRC), PYTHONIOENCODING="cp1252")
    return subprocess.run(  # noqa: S603
        [sys.executable, "-m", "json_trunc_heal", *argv],
        input=stdin,
        capture_output=True,
        env=env,
        check=False,
    )


# --- A cut-off value is recognised whatever follows it ------------------------------------


@pytest.mark.parametrize("wrapper", WRAPPERS)
@pytest.mark.parametrize("cut", ["125", "12.", "1.5e", "1.5e+"])
def test_cut_off_number_is_numeric_eof_and_never_kept(wrapper: str, cut: str) -> None:
    text = WRAPPERS[wrapper].replace("{}", '{"id": 7, "amount": ' + cut)
    result = heal_json(text)
    assert result.ok and result.was_truncated
    assert result.truncation_risk == "numeric-eof"
    dropped = heal_json(text, drop_incomplete=True)
    assert dropped.data == {"id": 7} and dropped.dropped_incomplete_items == 1
    assert not heal_json(text, fail_on_truncation=True).ok


@pytest.mark.parametrize("wrapper", WRAPPERS)
def test_every_cut_of_a_document_heals_without_inventing_values(wrapper: str) -> None:
    whole = {"n": -12.5e3, "s": 'a"\\é😀\n', "l": [True, None, 125], "o": {"k": "v"}}
    for ascii_only in (True, False):
        text = json.dumps(whole, ensure_ascii=ascii_only)
        for cut in range(1, len(text)):
            broken = WRAPPERS[wrapper].replace("{}", text[:cut])
            assert not heal_json(broken, fail_on_truncation=True).ok, broken
            healed = heal_json(broken)
            assert healed.ok, broken
            assert healed.healed_text is not None and healed.healed_text.encode("utf-8")
            kept = heal_json(broken, drop_incomplete=True).data
            assert all(whole[k] == v for k, v in kept.items() if k in ("n", "s")), broken
            assert kept.get("l", []) == [True, None, 125][: len(kept.get("l", []))], broken


def test_key_without_value_counts_as_truncated() -> None:
    for text in ('{"id": 1, "total": }', '{"id": 1, "total"}'):
        assert heal_json(text).data == {"id": 1}
        assert heal_json(text).was_truncated
        refused = heal_json(text, fail_on_truncation=True)
        assert (refused.ok, refused.truncation_risk) == (False, "structural")


# --- JSON Lines ---------------------------------------------------------------------------


def test_jsonl_keeps_records_with_unicode_line_separators() -> None:
    records = [{"id": i, "t": f"a{ch}b"} for i, ch in enumerate("\u2028\u2029\u0085")]
    text = "\r\n".join(json.dumps(r, ensure_ascii=False) for r in records)
    result = heal_jsonl(text)
    assert (result.lines_valid, result.lines_total) == (3, 3)
    assert [r.data for r in result.results] == records


@pytest.mark.parametrize(
    ("text", "codes"),
    [
        ('\ufeff{"a": 1}\n', ["JTH001"]),
        ('<think>x</think>\n{"a": 1}\n', ["JTH009"]),
        ('```jsonl\n{"a": 1}\n```\n', ["JTH002"]),
        ('```jsonl\n{"a": 1}\n', ["JTH002"]),
    ],
)
def test_jsonl_check_sees_the_wrapper(
    text: str, codes: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "x.jsonl"
    path.write_text(text, encoding="utf-8")
    rc, out, _ = _run(["heal", str(path), "--jsonl", "--check", "--report"], capsys)
    doc = json.loads(out)
    assert rc == int(ExitCode.UNRECOVERABLE)
    assert [a["code"] for a in doc["wrapper_actions"]] == codes
    assert doc["was_truncated"] is (not text.endswith("```\n") and text.startswith("```"))
    rc, out, _ = _run(["heal", str(path), "--jsonl", "--format", "table"], capsys)
    assert rc == 0 and "status=REPAIRED" in out and f"{codes[0]} (whole input)" in out


def test_jsonl_unclosed_fence_is_a_truncated_stream() -> None:
    text = '```jsonl\n{"a": 1}\n{"b": 2}\n'
    assert heal_jsonl(text).ok
    refused = heal_jsonl(text, fail_on_truncation=True)
    assert not refused.ok and "unclosed markdown code fence" in (refused.error or "")
    assert heal_jsonl(text + "```\n", fail_on_truncation=True).ok


# --- Encodings ----------------------------------------------------------------------------


def test_lone_surrogates_never_crash() -> None:
    assert heal_json('{"t": "ok \\ud83d').data == {"t": "ok "}
    assert heal_json('{"t": "ok \\ud83d\\ude').data == {"t": "ok "}
    for text in (b'{"t": "ok \\ud83d', b'{"t":"\\ud83d"}', b'{"\\udc00": "\\\\\\ud83d"}'):
        proc = _cli(text, "heal", "-", "--compact")
        assert (proc.returncode, proc.stderr) == (0, b"")
        json.loads(proc.stdout.decode("utf-8"))
    assert json.loads(_cli(b'{"t":"\\ud83d"}', "heal", "-").stdout) == {"t": "\ud83d"}


def test_stdin_is_utf8_whatever_the_locale() -> None:
    # Windows decodes a pipe with the ANSI code page in text mode; PYTHONIOENCODING simulates it.
    text = '{"city": "Álvaro Café € 5 😀"}'
    proc = _cli(text.encode("utf-8"), "heal", "-", "--compact")
    assert proc.returncode == 0
    assert json.loads(proc.stdout.decode("utf-8")) == json.loads(text)
    for raw, hint in ((text.encode("utf-16"), b"UTF-16"), (b'{"a": "\xe9"}', b"not valid UTF-8")):
        proc = _cli(raw, "heal", "-")
        assert proc.returncode == int(ExitCode.ERROR)
        assert hint in proc.stderr and b"Traceback" not in proc.stderr


def test_text_only_stdin_still_works(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"é": 1'))
    rc, out, _ = _run(["heal", "-", "--compact"], capsys)
    assert (rc, json.loads(out)) == (0, {"é": 1})


# --- Diagnostics and hardening ------------------------------------------------------------


def test_own_error_messages_are_not_redacted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "x.json"
    path.write_text('{"a": @}', encoding="utf-8")
    rc, _, err = _run(["heal", str(path)], capsys)
    assert rc == 1 and err == "ERROR: Unexpected token while expecting a JSON value.\n"
    assert "[REDACTED]" in redact_text("Token 9f8e7d6c5b4a") + redact_text("Bearer abcdefgh")


def test_redact_secrets_covers_passwords_in_urls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "x.json"
    urls = ["postgres://app:Hunter2Pw@db/x", "redis://:Hunter2Pw@cache", "https://h/p?q=a@b"]
    path.write_text(json.dumps({"urls": urls}), encoding="utf-8")
    rc, out, _ = _run(["heal", str(path), "--redact-secrets", "--compact"], capsys)
    assert rc == 0 and json.loads(out) == {
        "urls": ["postgres://app:[REDACTED]@db/x", "redis://:[REDACTED]@cache", urls[2]]
    }


@pytest.mark.parametrize(
    "template",
    [
        "credentials: password = %s",
        "credentials: password: %s",
        "credentials: {password: %s}",
        "key: password=%s",
        "api_key: 'x' = %s",
        "{'password': '%s'}",
        r"{\"password\": \"%s\"}",
        r'{"password": "a\"%s"}',
        "password => '%s'",
        'password := "%s"',
        r"password = 'it\'s %s'",
        'password="%s',
        "token = %sKey==",
        "Cookie: theme=dark; sessionid=%s",
        "redis://:%s@cache:6379",
        "postgres://app:P@%s@db/x",
    ],
)
def test_secrets_written_as_assignments_are_redacted(template: str) -> None:
    assert "hunter2Pw" not in redact_text(template % "hunter2Pw")


def test_ordinary_text_is_not_redacted() -> None:
    for text in (
        "Cannot read 'tokenizer.gguf': Permission denied",
        "unknown field 'token': expected a number",
        "see https://example.com/a?mail=bob@example.com",
    ):
        assert redact_text(text) == text


def test_unexpected_errors_exit_2_with_a_redacted_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("bad state in C:\\Users\\bob\\x")

    path = tmp_path / "x.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cli, "heal_json", boom)
    rc, out, err = _run(["heal", str(path)], capsys)
    assert (rc, out) == (int(ExitCode.ERROR), "")
    assert err.startswith("ERROR: internal error (RuntimeError)") and "bob" not in err


def test_nt_namespace_spellings_of_a_share_are_refused(capsys: pytest.CaptureFixture[str]) -> None:
    share = r"\\?\GLOBALROOT\Device\Mup\nas\share\x.json"
    assert _paths.is_network_path(share)
    rc, _, err = _run(["heal", share], capsys)
    assert rc == int(ExitCode.ERROR) and "network or remote path" in err
    local = r"\\?\Volume{0f1e2d3c}\x.json"
    assert not _paths.is_network_path(local) and _paths._strip_win_device_prefix(local) == local


@pytest.mark.parametrize(
    ("scan", "text"),
    [
        (heal_json, "```" + " " * 60_000 + "!"),
        (heal_json, '{"a": "' + "\n" * 60_000),
        (heal_json, '{"a": "' + "\\ud83d" * 10_000),
        (redact_text, "key." * 15_000),
        (redact_text, '"key' * 15_000),
        (redact_text, "\\" * 60_000),
        (redact_text, "a://b:" * 10_000),
        (redact_text, "a://b:c@" * 7_500),
        (redact_text, 'key="\\' * 10_000),
        (redact_text, "key = " * 10_000),
        (redact_text, "key:((" * 10_000),
    ],
)
def test_hostile_60kb_inputs_are_linear(scan: Callable[[str], object], text: str) -> None:
    start = time.perf_counter()
    scan(text)
    assert time.perf_counter() - start < 1.0


def test_real_closed_pipe_exits_2_silently() -> None:
    read_end, write_end = os.pipe()
    os.close(read_end)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
    env["PYTHONPATH"] = str(SRC)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "json_trunc_heal", "rules"],
            stdout=write_end,
            stderr=subprocess.PIPE,
            env=env,
            check=False,
        )
    finally:
        os.close(write_end)
    assert (proc.returncode, proc.stderr) == (int(ExitCode.ERROR), b"")
