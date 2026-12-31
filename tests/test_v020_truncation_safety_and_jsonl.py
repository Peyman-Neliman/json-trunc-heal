"""v0.2.0 tests: truncation-safety (--fail-on-truncation, --drop-incomplete), JTH009 & JSONL."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from json_trunc_heal import (
    ExitCode,
    HealError,
    _paths,
    heal_json,
    heal_jsonl,
    loads_healed,
)
from json_trunc_heal.cli import MAX_INPUT_BYTES, main
from json_trunc_heal.models import InputError
from json_trunc_heal.redactor import sanitize_output

CANARY_SECRET = "sk-" + "proj-" + "JsonHealCanarySecret9988776655"


def _run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    rc = main(argv)
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


# --- 1. Truncation vs Syntax-Only (--fail-on-truncation & numeric-eof) ------------------


def test_numeric_eof_and_structural_truncation_classification() -> None:
    # Cut-off number at EOF (e.g. 12500 -> 125) flagged explicitly as numeric-eof
    r_num = heal_json('{"amount": 125')
    assert r_num.ok is True
    assert r_num.data == {"amount": 125}
    assert r_num.was_truncated is True
    assert r_num.truncation_risk == "numeric-eof"

    # Under fail_on_truncation=True, cut-off number is REJECTED so it never sneaks past schema check
    r_num_blocked = heal_json('{"amount": 125', fail_on_truncation=True)
    assert r_num_blocked.ok is False
    assert r_num_blocked.was_truncated is True
    assert r_num_blocked.truncation_risk == "numeric-eof"
    assert r_num_blocked.error is not None and "numeric-eof" in r_num_blocked.error

    # Truncated decimal tail at EOF is also numeric-eof
    r_dec = heal_json('{"price": 12.', fail_on_truncation=True)
    assert r_dec.ok is False
    assert r_dec.truncation_risk == "numeric-eof"

    # Truncated string / unclosed container -> structural
    r_str = heal_json('{"msg": "hello wor')
    assert r_str.ok is True
    assert r_str.was_truncated is True
    assert r_str.truncation_risk == "structural"

    with pytest.raises(HealError, match="fail-on-truncation"):
        loads_healed('{"msg": "hello wor', fail_on_truncation=True)

    # Unclosed markdown fence at EOF -> structural truncation
    r_fence = heal_json('```json\n{"ok": true}\n', fail_on_truncation=True)
    assert r_fence.ok is False
    assert r_fence.was_truncated is True
    assert r_fence.truncation_risk == "structural"


def test_syntax_only_repairs_pass_fail_on_truncation(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Closed fence + prose + comment + trailing comma + Python True + <think> block = NOT truncated!
    syntax_only = (
        "<think>Let me format the response cleanly.</think>\n"
        "Here is your JSON:\n"
        "```json\n"
        "{\n"
        "  // comment\n"
        '  "ok": True,\n'
        '  "items": [1, 2, 3,],\n'
        "}\n"
        "```\n"
        "Hope that helps!"
    )
    res = heal_json(syntax_only, fail_on_truncation=True)
    assert res.ok is True
    assert res.was_valid is False
    assert res.was_truncated is False
    assert res.truncation_risk == "none"
    assert res.data == {"ok": True, "items": [1, 2, 3]}

    # CLI --fail-on-truncation passes syntax-only (exit 0) and rejects cut-off number (exit 1)
    monkeypatch.setattr(sys, "stdin", io.StringIO(syntax_only))
    rc_ok, out_ok, _ = _run(["heal", "-", "--fail-on-truncation", "--report"], capsys)
    assert rc_ok == int(ExitCode.OK)
    rep_ok = json.loads(out_ok)
    assert rep_ok["was_truncated"] is False
    assert rep_ok["truncation_risk"] == "none"

    monkeypatch.setattr(sys, "stdin", io.StringIO('{"total": 125'))
    rc_fail, out_fail, _ = _run(["heal", "-", "--fail-on-truncation", "--report"], capsys)
    assert rc_fail == int(ExitCode.UNRECOVERABLE)
    rep_fail = json.loads(out_fail)
    assert rep_fail["ok"] is False
    assert rep_fail["was_truncated"] is True
    assert rep_fail["truncation_risk"] == "numeric-eof"


# --- 2. --drop-incomplete for streaming previews -----------------------------------------


def test_drop_incomplete_prunes_partial_array_items_and_trailing_fields() -> None:
    # Partial object inside an array -> dropped cleanly
    raw_arr = '{"items": [{"id": 1, "name": "alpha"}, {"id": 2, "na'
    res = heal_json(raw_arr, drop_incomplete=True)
    assert res.ok is True
    assert res.data == {"items": [{"id": 1, "name": "alpha"}]}
    assert res.dropped_incomplete_items == 1
    assert res.was_truncated is True

    # Nested unclosed array inside unclosed array element -> entire partial element dropped once
    raw_nested = '{"items": [{"id": 1}, {"id": 2, "tags": ["a", "be'
    res_n = heal_json(raw_nested, drop_incomplete=True)
    assert res_n.ok is True
    assert res_n.data == {"items": [{"id": 1}]}
    assert res_n.dropped_incomplete_items == 1

    # Cut-off numeric value at EOF inside object -> field dropped
    raw_num = '{"currency": "USD", "amount": 125'
    res_num = heal_json(raw_num, drop_incomplete=True)
    assert res_num.ok is True
    assert res_num.data == {"currency": "USD"}
    assert res_num.dropped_incomplete_items == 1
    assert res_num.truncation_risk == "numeric-eof"

    # Truncated string value inside array -> element dropped
    raw_str_arr = '["ok", "cut off'
    res_sa = heal_json(raw_str_arr, drop_incomplete=True)
    assert res_sa.ok is True
    assert res_sa.data == ["ok"]
    assert res_sa.dropped_incomplete_items == 1

    # Truncated literal prefix inside object -> field dropped
    raw_lit = '{"a": 1, "b": tru'
    res_lit = heal_json(raw_lit, drop_incomplete=True)
    assert res_lit.ok is True
    assert res_lit.data == {"a": 1}
    assert res_lit.dropped_incomplete_items == 1


# --- 3. Reasoning / thinking tags (JTH009) -----------------------------------------------


@pytest.mark.parametrize("tag", ["think", "reasoning", "thought"])
def test_jth009_strips_thinking_blocks_and_rejects_unclosed(tag: str) -> None:
    raw = f'<{tag}>Internal chain of thought with {{"not": "json"}}</{tag}>\n{{"answer": 42}}'
    res = heal_json(raw)
    assert res.ok is True
    assert res.data == {"answer": 42}
    assert [a.code for a in res.actions] == ["JTH009"]
    assert res.was_truncated is False

    # Unclosed thinking block fails cleanly (exit 1)
    unclosed = f"<{tag}>Still thinking when max_tokens hit..."
    res_bad = heal_json(unclosed)
    assert res_bad.ok is False
    assert res_bad.was_truncated is True
    assert res_bad.error is not None and f"<{tag}>" in res_bad.error


def test_jth009_linear_time_on_60kb_thinking_block() -> None:
    big_think = "<think>" + ("reasoning token " * 4000) + '</think>\n{"done": true}'
    assert len(big_think) > 60_000
    t0 = time.perf_counter()
    res = heal_json(big_think)
    elapsed = time.perf_counter() - t0
    assert res.ok is True
    assert res.data == {"done": True}
    assert elapsed < 1.5


# --- 4. Streaming JSON Lines (--jsonl / heal_jsonl) --------------------------------------


def test_heal_jsonl_api_and_cli_all_formats(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ndjson = "\n".join(
        [
            "<think>Streaming records</think>",
            "```jsonl",
            '{"id": 1, "ok": true}',
            '{"id": 2, "ok": True,}',
            '{"id": 3, "note": "cut off',
            "```",
        ]
    )
    res = heal_jsonl(ndjson)
    assert res.ok is True
    assert (
        res.lines_total,
        res.lines_valid,
        res.lines_healed,
        res.lines_truncated,
        res.lines_failed,
    ) == (
        3,
        1,
        2,
        1,
        0,
    )
    assert [r.data for r in res.results] == [
        {"id": 1, "ok": True},
        {"id": 2, "ok": True},
        {"id": 3, "note": "cut off"},
    ]

    # With fail_on_truncation=True, line 3 fails
    res_strict = heal_jsonl(ndjson, fail_on_truncation=True)
    assert res_strict.ok is False
    assert res_strict.lines_failed == 1

    # CLI --jsonl in json, table, report-json, and --check
    f = tmp_path / "stream.jsonl"
    f.write_text(ndjson, encoding="utf-8")

    rc_j, out_j, _ = _run(["heal", str(f), "--jsonl"], capsys)
    assert rc_j == int(ExitCode.OK)
    parsed_lines = [json.loads(ln) for ln in out_j.strip().splitlines()]
    assert len(parsed_lines) == 3

    rc_t, out_t, _ = _run(["heal", str(f), "--jsonl", "--format", "table"], capsys)
    assert rc_t == int(ExitCode.OK)
    assert "mode=jsonl" in out_t
    assert "REPAIRED:" in out_t

    rc_r, out_r, _ = _run(["heal", str(f), "--jsonl", "--report"], capsys)
    assert rc_r == int(ExitCode.OK)
    rep = json.loads(out_r)
    assert rep["mode"] == "jsonl"
    assert rep["summary"]["lines_total"] == 3
    assert rep["summary"]["lines_truncated"] == 1

    rc_c, _, _ = _run(["heal", str(f), "--jsonl", "--check"], capsys)
    assert rc_c == int(ExitCode.UNRECOVERABLE)


def test_heal_jsonl_empty_and_unclosed_think() -> None:
    assert heal_jsonl("   \n\n").ok is False
    assert heal_jsonl("<think>never closed").ok is False
    assert heal_jsonl("```jsonl\n\n```").ok is False


# --- 5. Wave 5 hardening parity (Policy P1, 5 MiB bound, UTF-16 hint, junction, pipe) ----


def test_utf16_bom_hint_and_5mib_cap(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert MAX_INPUT_BYTES == 5 * 1024 * 1024
    utf16 = tmp_path / "ps.json"
    utf16.write_bytes(b"\xff\xfe" + '{"a": 1}'.encode("utf-16-le"))
    rc, _, err = _run(["heal", str(utf16)], capsys)
    assert rc == int(ExitCode.ERROR)
    assert "UTF-16" in err and "PowerShell" in err


def _is_test_harness_frame() -> bool:
    """Return True if an OS hook came from pytest/coverage/gettext rather than app code."""
    frame: Any = sys._getframe(2)
    for _ in range(8):
        if frame is None:
            break
        fname = str(frame.f_code.co_filename).replace("\\", "/")
        if (
            "/coverage/" in fname
            or "/_pytest/" in fname
            or "/pluggy/" in fname
            or fname.endswith("/gettext.py")
        ):
            return True
        if "/json_trunc_heal/" in fname:
            return False
        frame = frame.f_back
    return False


def test_policy_p1_zero_os_calls_on_network_paths(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[str] = []
    real_lstat = os.lstat
    real_open = Path.open

    def guarded(real_fn: Any) -> Any:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if _is_test_harness_frame():
                return real_fn(*args, **kwargs)
            calls.append(str(args))
            raise AssertionError(f"OS probed network path: {args}")

        return wrapper

    with monkeypatch.context() as mp:
        mp.setattr(os, "lstat", guarded(real_lstat))
        mp.setattr(Path, "open", guarded(real_open))
        mp.setattr(
            _paths,
            "_get_drive_type",
            lambda root: _paths.DRIVE_REMOTE if root.startswith("Z:") else 3,
        )

        for net in (
            r"\\nas\share\out.json",
            "//nas/share/out.json",
            r"\\wsl$\Ubuntu\home\bob\out.json",
            r"Z:\out.json",
        ):
            rc, _, err = _run(["heal", net], capsys)
            assert rc == int(ExitCode.ERROR)
            assert "network or remote path" in err
    assert calls == []


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS junction test")
def test_real_windows_ntfs_junction_local_file_and_network_escape_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    sample = real_dir / "payload.txt"
    sample.write_text('{"ok": True,}', encoding="utf-8")

    junc_dir = tmp_path / "junc"
    comspec = os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe")
    res = subprocess.run(  # noqa: S603
        [comspec, "/c", "mklink", "/J", str(junc_dir), str(real_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    try:
        resolved = _paths.safe_resolve(junc_dir / "payload.txt")
        assert resolved.is_file()
        assert heal_json(resolved.read_text(encoding="utf-8")).data == {"ok": True}
    finally:
        subprocess.run([comspec, "/c", "rmdir", str(junc_dir)], check=False)  # noqa: S603

    # Simulated link pointing to UNC share blocked before touching share
    fake = tmp_path / "evil.json"
    fake.write_text("{}", encoding="utf-8")
    ino = os.lstat(fake).st_ino
    monkeypatch.setattr(_paths, "_is_link_stat", lambda st: st.st_ino == ino)
    monkeypatch.setattr(os, "readlink", lambda _p: r"\\nas\evil\secret.json")
    with pytest.raises(InputError, match="network or remote path"):
        _paths.safe_resolve(fake)


def test_sanitize_output_and_broken_pipe_and_canary_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dirty = f"msg {CANARY_SECRET} \U000e0041 \u202e \x1b[31m"
    cleaned = sanitize_output(dirty)
    assert CANARY_SECRET not in cleaned
    assert "\U000e0041" not in cleaned
    assert "\u202e" not in cleaned
    assert "\x1b" not in cleaned

    class BrokenStdout(io.StringIO):
        def write(self, s: str) -> int:
            raise BrokenPipeError("pipe closed")

    monkeypatch.setattr(sys, "stdout", BrokenStdout())
    assert main(["rules"]) == int(ExitCode.ERROR)
