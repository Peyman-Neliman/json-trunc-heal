"""Comprehensive tests for json-trunc-heal repair rules JTH001-JTH008 and edge cases."""

from __future__ import annotations

import json

import pytest

from json_trunc_heal import (
    RULES,
    HealError,
    heal_json,
    loads_healed,
)


def test_valid_strict_json_fast_path() -> None:
    raw = '{"service": "billing", "ok": true, "count": 3, "items": [1, 2.5, -1e3, null, "café"]}'
    res = heal_json(raw)
    assert res.ok is True
    assert res.was_valid is True
    assert res.actions == ()
    assert res.error is None
    assert res.healed_text == raw
    assert res.data["items"][-1] == "café"
    assert loads_healed(raw) == res.data


def test_jth001_bom_and_conversational_prose() -> None:
    bom_raw = '\ufeff{"a": 1}'
    res_bom = heal_json(bom_raw)
    assert res_bom.ok is True
    assert res_bom.was_valid is False
    assert res_bom.data == {"a": 1}
    assert [a.code for a in res_bom.actions] == ["JTH001"]
    assert res_bom.actions[0].offset == 0

    prose_raw = 'Note [info] for {user}: Here is the JSON:\n{"x": 1, "y": [2, 3]}\nHope this helps!'
    res_prose = heal_json(prose_raw)
    assert res_prose.ok is True
    assert res_prose.data == {"x": 1, "y": [2, 3]}
    assert [a.code for a in res_prose.actions] == ["JTH001", "JTH001"]


def test_jth002_markdown_fences_closed_unclosed_and_multi() -> None:
    closed = 'Sure! Here you go:\n```json\n{"a": 1, "code": "keep ``` inside"}\n```\nThanks!'
    res = heal_json(closed)
    assert res.ok is True
    assert res.data == {"a": 1, "code": "keep ``` inside"}
    assert [a.code for a in res.actions] == ["JTH001", "JTH002", "JTH001"]

    unclosed = '```JSON\n{"a": [1, 2'
    res_unclosed = heal_json(unclosed)
    assert res_unclosed.ok is True
    assert res_unclosed.data == {"a": [1, 2]}
    assert "JTH002" in [a.code for a in res_unclosed.actions]
    assert [a.code for a in res_unclosed.actions].count("JTH007") == 2

    # Multiple code fences: prefer json-tagged fence over earlier text fence
    multi = '```text\nignore this\n```\n```json\n{"picked": true}\n```'
    res_multi = heal_json(multi)
    assert res_multi.ok is True
    assert res_multi.data == {"picked": True}

    # Untagged fence containing JSON array
    untagged = "Preface\n~~~\n[1, 2, 3]\n~~~"
    res_untagged = heal_json(untagged)
    assert res_untagged.ok is True
    assert res_untagged.data == [1, 2, 3]
    assert "JTH002" in [a.code for a in res_untagged.actions]

    # Single untagged fence falling back to first fence
    single_fence = "```\n[true]\n```"
    assert loads_healed(single_fence) == [True]

    # Trailing closing fence with no opening fence
    trailing_fence = '{"a": 1}\n```\nDone!'
    res_tf = heal_json(trailing_fence)
    assert res_tf.ok is True
    assert res_tf.data == {"a": 1}
    assert "JTH002" in [a.code for a in res_tf.actions]
    assert "JTH001" in [a.code for a in res_tf.actions]


def test_jth003_comments_outside_strings_only() -> None:
    raw = """
    // leading comment
    {
      /* block comment */
      "url": "https://example.com/a//b /* keep */",
      "count": 42 // inline comment
    }
    /* trailing unclosed comment"""
    res = heal_json(raw)
    assert res.ok is True
    assert res.data == {"url": "https://example.com/a//b /* keep */", "count": 42}
    assert [a.code for a in res.actions] == ["JTH003", "JTH003", "JTH003", "JTH003"]


def test_jth004_trailing_commas() -> None:
    raw = '{"a": [1, 2,], "b": {"c": 3,},}'
    res = heal_json(raw)
    assert res.ok is True
    assert res.data == {"a": [1, 2], "b": {"c": 3}}
    assert [a.code for a in res.actions] == ["JTH004", "JTH004", "JTH004"]

    # Trailing comma right at truncated EOF in both object and array
    assert loads_healed('{"a": 1,') == {"a": 1}
    assert loads_healed("[1, 2,") == [1, 2]


def test_jth005_truncated_strings_and_escapes() -> None:
    # Plain unterminated string
    r1 = heal_json('{"msg": "hello wor')
    assert r1.ok and r1.data == {"msg": "hello wor"}
    assert [a.code for a in r1.actions] == ["JTH005", "JTH007"]

    # Dangling single trailing backslash vs even double backslash vs triple backslash
    assert loads_healed('{"p": "abc\\') == {"p": "abc"}
    assert loads_healed('{"p": "abc\\\\') == {"p": "abc\\"}
    assert loads_healed('{"p": "abc\\\\\\') == {"p": "abc\\"}

    # Incomplete Unicode escapes at EOF vs valid \u00e9 vs invalid mid-string \uZZZZ
    assert loads_healed('{"u": "caf\\u00') == {"u": "caf"}
    assert loads_healed('{"u": "caf\\u00e9"}') == {"u": "café"}
    r_bad_u = heal_json('{"u": "\\uZZZZ"}')
    assert r_bad_u.ok and r_bad_u.data == {"u": "\\uZZZZ"}
    assert "JTH005" in [a.code for a in r_bad_u.actions]

    # Invalid escapes (\' and \a) and unescaped control characters inside string
    r_ctrl = heal_json('{"s": "line1\nline2\t\\\'\\a"}')
    assert r_ctrl.ok and r_ctrl.data == {"s": "line1\nline2\t'\\a"}
    assert all(a.code == "JTH005" for a in r_ctrl.actions)

    # Standalone truncated scalar string
    assert loads_healed('"unterminated scalar') == "unterminated scalar"


def test_jth006_truncated_kv_literals_and_numbers() -> None:
    # Dangling bare key, key with colon, truncated key string
    assert loads_healed('{"a": 1, "name"') == {"a": 1}
    assert loads_healed('{"a": 1, "name":') == {"a": 1}
    assert loads_healed('{"a": 1, "na') == {"a": 1}
    assert loads_healed('{"a": 1, "name\\') == {"a": 1}
    assert loads_healed('{"a": 1, "name\\u12') == {"a": 1}
    assert loads_healed('{"a": 1, "name"}') == {"a": 1}
    assert loads_healed('{"a": 1, "name": }') == {"a": 1}

    # Truncated literal prefixes at EOF
    assert loads_healed('{"flag": tru') == {"flag": True}
    assert loads_healed('{"flag": fals') == {"flag": False}
    assert loads_healed('{"flag": nul') == {"flag": None}
    assert loads_healed('{"flag": Tr') == {"flag": True}
    assert loads_healed('{"flag": Fal') == {"flag": False}
    assert loads_healed('{"flag": Non') == {"flag": None}
    assert loads_healed("tru") is True

    # Trailing decimal, incomplete exponent, and lone minus sign
    assert loads_healed('{"n": 12.') == {"n": 12}
    assert loads_healed('{"n": 1e') == {"n": 1}
    assert loads_healed('{"n": 1.5E+') == {"n": 1.5}
    assert loads_healed('{"n": 1.5e-') == {"n": 1.5}
    assert loads_healed('{"a": 1, "n": -') == {"a": 1}
    assert loads_healed('{"n": -') == {}
    assert loads_healed("[1, -") == [1]
    assert loads_healed("[-") == []
    assert loads_healed("12.") == 12


def test_jth007_lifo_nested_container_closing() -> None:
    raw = '{"root": [{"k": [1, {"deep": "ok'
    res = heal_json(raw)
    assert res.ok is True
    assert res.data == {"root": [{"k": [1, {"deep": "ok"}]}]}
    # Verify exact LIFO sequence of JTH007 descriptions
    closes = [a.description for a in res.actions if a.code == "JTH007"]
    assert closes == [
        "Closed unclosed object with '}'",
        "Closed unclosed array with ']'",
        "Closed unclosed object with '}'",
        "Closed unclosed array with ']'",
        "Closed unclosed object with '}'",
    ]
    assert res.healed_text is not None
    assert json.loads(res.healed_text) == res.data


def test_jth008_non_json_tokens_and_strict_mode() -> None:
    raw = (
        "{'k': 'say \"hi\" it\\'s ok', 'a': True, 'b': False, 'c': None, "
        "'d': NaN, 'e': Infinity, 'f': -Infinity, 'g': undefined}"
    )
    res = heal_json(raw)
    assert res.ok is True
    assert res.data == {
        "k": 'say "hi" it\'s ok',
        "a": True,
        "b": False,
        "c": None,
        "d": None,
        "e": None,
        "f": None,
        "g": None,
    }
    assert all(a.code == "JTH008" for a in res.actions)

    # Strict mode rejects JTH008 constructs
    for strict_bad in (
        "{'a': 1}",
        "{\"a\": 'x'}",
        '{"a": True}',
        '{"a": None}',
        '{"a": NaN}',
        '{"a": Infinity}',
        '{"a": -Infinity}',
        '{"a": undefined}',
    ):
        strict_res = heal_json(strict_bad, strict_mode=True)
        assert strict_res.ok is False, f"strict_mode should reject: {strict_bad}"

    # Strict mode still repairs fences, comments, trailing commas, and truncation
    strict_ok = '```json\n{"a": [1, 2,], "b": "hi\n'
    res_sok = heal_json(strict_ok, strict_mode=True)
    assert res_sok.ok is True
    assert res_sok.data == {"a": [1, 2], "b": "hi"}


@pytest.mark.parametrize(
    "bad_input",
    [
        "",
        "   \n\t  ",
        "Just plain English with zero JSON structure.",
        "Note: [Warning] check {placeholder} before running.",
        '{"a": [1, 2}',
        '{"a": 1}}',
        '{"a": 1}, {"b": 2}',
        '{"a": 1,, "b": 2}',
        '{"a": unknown_ident}',
        '{"a": 01}',
        '{"a": 12.x}',
        '{"a": 1e+x}',
        '{"a": 12abc}',
        '{"a": -x}',
        '{"a" 1}',
        '{"a": 1 "b": 2}',
        "[1 2]",
        "{123: 1}",
        "123 trailing words",
        "-",
        "// only a comment",
        "[" * 600,
        "{" * 600,
    ],
)
def test_unrecoverable_inputs_never_silently_guess(bad_input: str) -> None:
    res = heal_json(bad_input)
    assert res.ok is False
    assert res.healed_text is None
    assert res.error is not None
    with pytest.raises(HealError):
        loads_healed(bad_input)


def test_rules_registry_has_jth001_to_jth009() -> None:
    assert [r.code for r in RULES] == [f"JTH00{i}" for i in range(1, 10)]
