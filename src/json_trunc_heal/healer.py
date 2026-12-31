"""Deterministic state-machine JSON parser and repair engine."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal, NoReturn

from json_trunc_heal.models import HealError, HealResult, JsonlHealResult, RepairAction
from json_trunc_heal.redactor import redact_text

MAX_CONTAINER_DEPTH = 512

# The language and the blanks after it are optional together: two adjacent `[ \t]*` runs would
# split a long run of blanks in every possible way (quadratic).
_OPEN_FENCE_RE = re.compile(r"(?m)^[ \t]*(```+|~~~+)[ \t]*(?:([A-Za-z0-9_+-]+)[ \t]*)?(?:\r?\n|$)")
# JSON Lines records end at a line break. U+2028, U+2029 and U+0085 are legal inside JSON strings,
# so `str.splitlines()` would cut valid records apart. The other separators here never are.
_RECORD_BREAK_RE = re.compile("\r\n|[\n\r\x0b\x0c\x1c-\x1e]")
_LONE_SURROGATE_RE = re.compile("[\ud800-\udfff]")
_THINK_OPEN_RE = re.compile(r"[ \t\r\n]*<(think|reasoning|thought)(?:\s[^>]*)?>", re.IGNORECASE)
_THINK_CLOSE_PATTERNS: dict[str, re.Pattern[str]] = {
    "think": re.compile(r"</think\s*>", re.IGNORECASE),
    "reasoning": re.compile(r"</reasoning\s*>", re.IGNORECASE),
    "thought": re.compile(r"</thought\s*>", re.IGNORECASE),
}
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_VALID_ESCAPES = frozenset('"\\/bfnrt')
_WHITESPACE = frozenset(" \t\r\n")
_DELIMITERS = frozenset(" \t\r\n,}]")

_NON_JSON_LITERALS: dict[str, str] = {
    "True": "true",
    "False": "false",
    "None": "null",
    "NaN": "null",
    "Infinity": "null",
    "undefined": "null",
}

_TRUNC_LITERAL_PREFIXES: dict[str, str] = {
    "t": "true",
    "tr": "true",
    "tru": "true",
    "f": "false",
    "fa": "false",
    "fal": "false",
    "fals": "false",
    "n": "null",
    "nu": "null",
    "nul": "null",
}

_TRUNC_PYTHON_PREFIXES: dict[str, str] = {
    "T": "true",
    "Tr": "true",
    "Tru": "true",
    "F": "false",
    "Fa": "false",
    "Fal": "false",
    "Fals": "false",
    "No": "null",
    "Non": "null",
}

_PREFERRED_FENCE_LANGS = frozenset({"json", "jsonc", "json5", "jsonl", "ndjson"})


def _reject_constant(token: str) -> NoReturn:
    raise ValueError(f"Non-standard JSON constant: {token}")


def _strict_json_loads(text: str) -> Any:
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except RecursionError:
        # The stdlib decoder recurses per container; adversarial nesting (e.g. 100k '[')
        # must surface as a clean, unrecoverable result instead of a traceback.
        raise ValueError("Maximum container nesting depth exceeded.") from None


def dump_json(value: Any, *, compact: bool = False) -> str:
    """Serialize as RFC 8259 JSON that always encodes to UTF-8.

    A lone surrogate is legal in JSON as an escape only, so it stays `\\udXXX`.
    """
    text = (
        json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if compact
        else json.dumps(value, ensure_ascii=False, indent=2)
    )
    return _LONE_SURROGATE_RE.sub(lambda m: f"\\u{ord(m.group()):04x}", text)


def _drop_half_surrogate(buf: list[str]) -> None:
    """Remove a high surrogate at the cut: the second half of the emoji was never written."""
    if len(buf) >= 2 and buf[-2] == "\\u" and 0xD800 <= int(buf[-1], 16) <= 0xDBFF:
        del buf[-2:]


def _peek_past_ws_and_comments(text: str, pos: int) -> int:
    """Return index of next non-whitespace, non-comment character (no mutations)."""
    n = len(text)
    while pos < n:
        ch = text[pos]
        if ch in _WHITESPACE:
            pos += 1
            continue
        if ch == "/" and pos + 1 < n:
            nxt = text[pos + 1]
            if nxt == "/":
                nl = text.find("\n", pos + 2)
                pos = n if nl == -1 else nl + 1
                continue
            if nxt == "*":
                end = text.find("*/", pos + 2)
                pos = n if end == -1 else end + 2
                continue
        break
    return pos


def _read_ident(text: str, pos: int) -> tuple[str, int]:
    n = len(text)
    end = pos
    while end < n and (text[end].isalnum() or text[end] == "_"):
        end += 1
    return text[pos:end], end


def _looks_like_container_start(text: str, pos: int, *, strict_mode: bool) -> bool:
    """Heuristically verify '{' or '[' starts a JSON structure rather than prose."""
    ch = text[pos]
    nxt = _peek_past_ws_and_comments(text, pos + 1)
    if nxt >= len(text):
        return True
    c = text[nxt]
    if ch == "{":
        if c in {'"', "}"}:
            return True
        return (not strict_mode) and c == "'"
    if ch == "[":
        if c in {"{", "[", '"', "]", "-"}:
            return True
        if c.isdigit():
            return True
        if not strict_mode and c == "'":
            return True
        if c.isalpha():
            tok, after = _read_ident(text, nxt)
            if tok in {"true", "false", "null"}:
                return True
            if not strict_mode and tok in _NON_JSON_LITERALS:
                return True
            after_ws = _peek_past_ws_and_comments(text, after)
            if after_ws >= len(text) and (
                tok in _TRUNC_LITERAL_PREFIXES
                or (not strict_mode and tok in _TRUNC_PYTHON_PREFIXES)
            ):
                return True
    return False


def _find_closing_fence(
    raw: str, body_start: int, fence_char: str, fence_len: int
) -> tuple[int, int] | None:
    """Locate the first standalone closing markdown fence outside double-quoted strings."""
    n = len(raw)
    i = body_start
    in_str = False
    escaped = False
    at_line_start = True

    while i < n:
        if at_line_start and not in_str:
            j = i
            while j < n and raw[j] in (" ", "\t"):
                j += 1
            k = j
            while k < n and raw[k] == fence_char:
                k += 1
            if k - j >= fence_len:
                m = k
                while m < n and raw[m] in (" ", "\t"):
                    m += 1
                if m == n or raw[m] in ("\r", "\n"):
                    end = m
                    if end < n and raw[end] == "\r":
                        end += 1
                    if end < n and raw[end] == "\n":
                        end += 1
                    return i, end
            at_line_start = False

        ch = raw[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True

        if ch == "\n":
            at_line_start = True
        i += 1

    return None


def _strip_thinking_blocks(
    raw: str,
    pos: int,
    actions: list[RepairAction],
) -> tuple[int, str | None]:
    """Strip leading <think>/<reasoning>/<thought> blocks (JTH009) in linear time."""
    while pos < len(raw):
        match = _THINK_OPEN_RE.match(raw, pos)
        if match is None:
            break
        tag = match.group(1).lower()
        open_token_start = match.start() + (len(match.group(0)) - len(match.group(0).lstrip()))
        close_m = _THINK_CLOSE_PATTERNS[tag].search(raw, match.end())
        if close_m is None:
            return (
                pos,
                f"Input ended inside an unclosed <{tag}> reasoning block with no JSON payload.",
            )
        actions.append(
            RepairAction(
                code="JTH009",
                description=f"Stripped <{tag}>...</{tag}> reasoning block",
                offset=open_token_start,
            )
        )
        pos = close_m.end()
    return pos, None


def _extract_payload(
    raw: str,
    actions: list[RepairAction],
    *,
    strict_mode: bool,
) -> tuple[str, int, bool, bool, str | None]:
    """Strip BOM, thinking blocks, markdown fences, and conversational prose.

    Returns `(payload_slice, base_offset, had_fence, unclosed_fence, extract_error)`.
    """
    pos = 0
    if raw.startswith("\ufeff"):
        while pos < len(raw) and raw[pos] == "\ufeff":
            pos += 1
        actions.append(
            RepairAction(code="JTH001", description="Stripped UTF-8 BOM prefix", offset=0)
        )

    pos, think_err = _strip_thinking_blocks(raw, pos, actions)
    if think_err is not None:
        return "", pos, False, True, think_err

    first_non_ws = _peek_past_ws_and_comments(raw, pos)
    starts_with_container = (
        first_non_ws < len(raw)
        and raw[first_non_ws] in {"{", "["}
        and _looks_like_container_start(raw, first_non_ws, strict_mode=strict_mode)
    )

    matches = [] if starts_with_container else list(_OPEN_FENCE_RE.finditer(raw, pos))
    chosen_match: re.Match[str] | None = None
    if matches:
        for m in matches:
            if (m.group(2) or "").lower() in _PREFERRED_FENCE_LANGS:
                chosen_match = m
                break
        if chosen_match is None:
            for m in matches:
                peek = _peek_past_ws_and_comments(raw, m.end())
                if peek < len(raw) and (
                    raw[peek] in {"{", "["}
                    and _looks_like_container_start(raw, peek, strict_mode=strict_mode)
                ):
                    chosen_match = m
                    break
        if chosen_match is None and len(matches) == 1:
            peek = _peek_past_ws_and_comments(raw, matches[0].end())
            if peek < len(raw) and (raw[peek] in {"{", "[", '"', "'", "-"} or raw[peek].isdigit()):
                chosen_match = matches[0]

    if chosen_match is not None:
        fence_token = chosen_match.group(1)
        fence_char = fence_token[0]
        fence_len = len(fence_token)
        fence_start = chosen_match.start()
        body_start = chosen_match.end()

        if raw[pos:fence_start].strip():
            actions.append(
                RepairAction(
                    code="JTH001",
                    description="Stripped leading conversational prose before JSON payload",
                    offset=pos,
                )
            )

        closing = _find_closing_fence(raw, body_start, fence_char, fence_len)
        if closing is not None:
            close_start, close_end = closing
            actions.append(
                RepairAction(
                    code="JTH002",
                    description="Unwrapped markdown code fence",
                    offset=fence_start,
                )
            )
            if raw[close_end:].strip():
                actions.append(
                    RepairAction(
                        code="JTH001",
                        description="Stripped trailing conversational prose after JSON payload",
                        offset=close_end,
                    )
                )
            return raw[body_start:close_start], body_start, True, False, None

        actions.append(
            RepairAction(
                code="JTH002",
                description="Unwrapped unclosed markdown code fence",
                offset=fence_start,
            )
        )
        return raw[body_start:], body_start, True, True, None

    body = raw[pos:]
    body_offset = pos
    peek = _peek_past_ws_and_comments(body, 0)
    if peek >= len(body):
        return body, body_offset, False, False, None

    first = body[peek]
    if first in {"{", "["}:
        return body, body_offset, False, False, None

    # Check if input starts directly with a standalone string, number, or literal (no prose)
    if first == '"' or (not strict_mode and first == "'"):
        return body, body_offset, False, False, None
    if first == "-" or first.isdigit():
        return body, body_offset, False, False, None
    if first.isalpha():
        tok, after = _read_ident(body, peek)
        after_ws = _peek_past_ws_and_comments(body, after)
        is_exact_lit = tok in {"true", "false", "null"} or (
            not strict_mode and tok in _NON_JSON_LITERALS
        )
        is_trunc_lit = after_ws >= len(body) and (
            tok in _TRUNC_LITERAL_PREFIXES or (not strict_mode and tok in _TRUNC_PYTHON_PREFIXES)
        )
        if (is_exact_lit and after_ws >= len(body)) or is_trunc_lit:
            return body, body_offset, False, False, None

    # Scan for the first plausible JSON container ('{' or '[') preceded by prose
    idx = 0
    while idx < len(body):
        if body[idx] in {"{", "["} and _looks_like_container_start(
            body, idx, strict_mode=strict_mode
        ):
            if body[:idx].strip():
                actions.append(
                    RepairAction(
                        code="JTH001",
                        description="Stripped leading conversational prose before JSON payload",
                        offset=body_offset,
                    )
                )
            return body[idx:], body_offset + idx, False, False, None
        idx += 1

    return body, body_offset, False, False, None


@dataclass
class _Frame:
    kind: Literal["{", "["]
    state: str
    entry_start_idx: int
    comma_idx: int | None = None
    comma_offset: int | None = None
    key_offset: int | None = None
    drops_before: int = 0


class _RepairParser:
    """Single-pass deterministic state-machine JSON repair engine."""

    def __init__(
        self,
        src: str,
        base_offset: int,
        actions: list[RepairAction],
        *,
        strict_mode: bool,
        drop_incomplete: bool = False,
        unclosed_fence: bool = False,
    ) -> None:
        self.src = src
        self.n = len(src)
        # Where the payload stops: files, editors, and a closing fence add line breaks after a
        # value that was cut off, and those say nothing about the value being complete.
        self.content_end = len(src.rstrip("\r\n"))
        self.pos = 0
        self.base_offset = base_offset
        self.actions = actions
        self.strict_mode = strict_mode
        self.drop_incomplete = drop_incomplete
        self.unclosed_fence = unclosed_fence
        self.out: list[str] = []
        self.stack: list[_Frame] = []
        self.error: str | None = None
        self.root_is_container = False
        self.was_truncated = unclosed_fence
        self.numeric_eof_risk = False
        self.dropped_incomplete_items = 0

    def _abs_offset(self, rel_pos: int | None = None) -> int:
        p = self.pos if rel_pos is None else rel_pos
        return self.base_offset + p

    def _skip_ws_and_comments(self) -> None:
        while self.pos < self.n:
            ch = self.src[self.pos]
            if ch in _WHITESPACE:
                self.pos += 1
                continue
            if ch == "/" and self.pos + 1 < self.n:
                nxt = self.src[self.pos + 1]
                if nxt == "/":
                    start = self.pos
                    nl = self.src.find("\n", self.pos + 2)
                    self.pos = self.n if nl == -1 else nl + 1
                    self.actions.append(
                        RepairAction(
                            code="JTH003",
                            description="Stripped single-line comment",
                            offset=self._abs_offset(start),
                        )
                    )
                    continue
                if nxt == "*":
                    start = self.pos
                    end = self.src.find("*/", self.pos + 2)
                    if end == -1:
                        self.pos = self.n
                        desc = "Stripped unclosed block comment"
                    else:
                        self.pos = end + 2
                        desc = "Stripped block comment"
                    self.actions.append(
                        RepairAction(
                            code="JTH003",
                            description=desc,
                            offset=self._abs_offset(start),
                        )
                    )
                    continue
            break

    def _scan_string(self, *, quote: str, is_key: bool) -> tuple[str | None, bool]:
        """Scan a double- or single-quoted string literal.

        Returns `(emitted_json_string, was_unterminated)`.
        When `is_key=True` and the string is unterminated at EOF, returns `(None, True)`
        so the caller can drop the truncated object key cleanly as JTH006.
        """
        start = self.pos
        self.pos += 1
        buf: list[str] = ['"']
        local_actions: list[RepairAction] = []

        if quote == "'":
            local_actions.append(
                RepairAction(
                    code="JTH008",
                    description="Converted single-quoted string to double-quoted JSON string",
                    offset=self._abs_offset(start),
                )
            )

        while self.pos < self.n:
            ch = self.src[self.pos]
            if ch == quote:
                self.pos += 1
                buf.append('"')
                self.actions.extend(local_actions)
                return "".join(buf), False

            if ch == '"':
                # Only reachable when quote == "'"
                buf.append('\\"')
                self.pos += 1
                continue

            if ch == "\\":
                esc_pos = self.pos
                if self.pos + 1 >= self.content_end:
                    self.pos = self.n
                    if is_key:
                        return None, True
                    _drop_half_surrogate(buf)
                    buf.append('"')
                    self.actions.extend(local_actions)
                    self.actions.append(
                        RepairAction(
                            code="JTH005",
                            description=(
                                "Removed dangling trailing backslash escape "
                                "and closed truncated string"
                            ),
                            offset=self._abs_offset(esc_pos),
                        )
                    )
                    return "".join(buf), True

                nxt = self.src[self.pos + 1]
                if nxt in _VALID_ESCAPES:
                    buf.append("\\")
                    buf.append(nxt)
                    self.pos += 2
                    continue
                if nxt == "u":
                    rem = self.src[self.pos + 2 : min(self.pos + 6, self.content_end)]
                    if len(rem) == 4 and all(c in _HEX_DIGITS for c in rem):
                        buf.append("\\u")
                        buf.append(rem)
                        self.pos += 6
                        continue
                    at_end = self.pos + 2 + len(rem) >= self.content_end
                    if at_end and all(c in _HEX_DIGITS for c in rem):
                        self.pos = self.n
                        if is_key:
                            return None, True
                        _drop_half_surrogate(buf)
                        buf.append('"')
                        self.actions.extend(local_actions)
                        self.actions.append(
                            RepairAction(
                                code="JTH005",
                                description=(
                                    "Removed incomplete Unicode escape and closed truncated string"
                                ),
                                offset=self._abs_offset(esc_pos),
                            )
                        )
                        return "".join(buf), True
                    buf.append("\\\\u")
                    self.pos += 2
                    local_actions.append(
                        RepairAction(
                            code="JTH005",
                            description="Escaped invalid Unicode escape sequence in string literal",
                            offset=self._abs_offset(esc_pos),
                        )
                    )
                    continue
                if nxt == "'":
                    buf.append("'")
                    self.pos += 2
                    if quote == '"':
                        local_actions.append(
                            RepairAction(
                                code="JTH005",
                                description="Normalized invalid single-quote escape in string",
                                offset=self._abs_offset(esc_pos),
                            )
                        )
                    continue

                buf.append("\\\\")
                self.pos += 1
                if ord(nxt) >= 0x20:  # a raw control character still needs its own escape
                    buf.append(nxt)
                    self.pos += 1
                local_actions.append(
                    RepairAction(
                        code="JTH005",
                        description="Escaped invalid backslash sequence in string literal",
                        offset=self._abs_offset(esc_pos),
                    )
                )
                continue

            code_pt = ord(ch)
            if code_pt < 0x20:
                if self.pos >= self.content_end:
                    # Trailing file newline right at EOF of an unterminated string: do not escape
                    self.pos = self.n
                    break
                ctrl_map = {"\n": "\\n", "\r": "\\r", "\t": "\\t", "\b": "\\b", "\f": "\\f"}
                buf.append(ctrl_map.get(ch, f"\\u{code_pt:04x}"))
                local_actions.append(
                    RepairAction(
                        code="JTH005",
                        description="Escaped unescaped control character in string literal",
                        offset=self._abs_offset(self.pos),
                    )
                )
                self.pos += 1
                continue

            buf.append(ch)
            self.pos += 1

        # Reached EOF without closing quote
        if is_key:
            return None, True
        _drop_half_surrogate(buf)
        buf.append('"')
        self.actions.extend(local_actions)
        self.actions.append(
            RepairAction(
                code="JTH005",
                description="Closed unterminated string literal",
                offset=self._abs_offset(start),
            )
        )
        return "".join(buf), True

    def _scan_number(self) -> tuple[str | None, bool]:
        """Parse and repair a JSON number (or `-Infinity` when non-strict).

        Returns `(emitted_token, incomplete_sign_only)`.
        """
        start = self.pos
        if self.src.startswith("-Infinity", start):
            after = start + len("-Infinity")
            if after >= self.n or not (self.src[after].isalnum() or self.src[after] == "_"):
                if self.strict_mode:
                    self.error = "Non-JSON literal '-Infinity' is disallowed in strict mode."
                    return None, False
                self.pos = after
                self.actions.append(
                    RepairAction(
                        code="JTH008",
                        description="Replaced non-JSON literal '-Infinity' with null",
                        offset=self._abs_offset(start),
                    )
                )
                return "null", False

        if self.src[self.pos] == "-":
            self.pos += 1
            if self.pos >= self.n or not self.src[self.pos].isdigit():
                if self.pos >= self.n or self.src[self.pos] in _DELIMITERS:
                    return None, True
                self.error = "Invalid numeric literal after '-'."
                return None, False

        if self.src[self.pos] == "0":
            self.pos += 1
            if self.pos < self.n and self.src[self.pos].isdigit():
                self.error = "Leading zeros are invalid in JSON numbers."
                return None, False
        elif self.src[self.pos].isdigit():
            while self.pos < self.n and self.src[self.pos].isdigit():
                self.pos += 1
        else:
            self.error = "Expected numeric digit."
            return None, False

        num_end = self.pos

        # Optional fractional part
        if self.pos < self.n and self.src[self.pos] == ".":
            dot_pos = self.pos
            self.pos += 1
            frac_start = self.pos
            while self.pos < self.n and self.src[self.pos].isdigit():
                self.pos += 1
            if self.pos == frac_start:
                # Trailing decimal with no fraction digits (e.g., "12.")
                if self.pos >= self.n or self.src[self.pos] in _DELIMITERS:
                    self.was_truncated = True
                    if self.pos >= self.content_end:
                        self.numeric_eof_risk = True
                    self.actions.append(
                        RepairAction(
                            code="JTH006",
                            description="Trimmed incomplete numeric decimal tail",
                            offset=self._abs_offset(dot_pos),
                        )
                    )
                    return self.src[start:num_end], False
                self.error = "Invalid characters after decimal point in number."
                return None, False
            num_end = self.pos

        # Optional exponent part
        if self.pos < self.n and self.src[self.pos] in ("e", "E"):
            exp_pos = self.pos
            self.pos += 1
            if self.pos < self.n and self.src[self.pos] in ("+", "-"):
                self.pos += 1
            exp_digits_start = self.pos
            while self.pos < self.n and self.src[self.pos].isdigit():
                self.pos += 1
            if self.pos == exp_digits_start:
                if self.pos >= self.n or self.src[self.pos] in _DELIMITERS:
                    self.was_truncated = True
                    if self.pos >= self.content_end:
                        self.numeric_eof_risk = True
                    self.actions.append(
                        RepairAction(
                            code="JTH006",
                            description="Trimmed incomplete numeric exponent tail",
                            offset=self._abs_offset(exp_pos),
                        )
                    )
                    return self.src[start:num_end], False
                self.error = "Invalid characters in numeric exponent."
                return None, False
            num_end = self.pos

        if self.pos < self.n and (self.src[self.pos].isalnum() or self.src[self.pos] == "_"):
            self.error = "Unexpected trailing identifier characters after number."
            return None, False

        if self.pos >= self.content_end and (self.stack or self.unclosed_fence):
            self.was_truncated = True
            self.numeric_eof_risk = True

        return self.src[start:num_end], False

    def _scan_identifier_value(self) -> tuple[str | None, bool]:
        start = self.pos
        tok, end = _read_ident(self.src, start)
        self.pos = end

        if tok in {"true", "false", "null"}:
            return tok, False

        if tok in _NON_JSON_LITERALS:
            if self.strict_mode:
                self.error = f"Non-JSON literal '{tok}' is disallowed in strict mode."
                return None, False
            mapped = _NON_JSON_LITERALS[tok]
            self.actions.append(
                RepairAction(
                    code="JTH008",
                    description=f"Replaced non-JSON literal '{tok}' with {mapped}",
                    offset=self._abs_offset(start),
                )
            )
            return mapped, False

        peek_after = _peek_past_ws_and_comments(self.src, self.pos)
        if peek_after >= self.n:
            if tok in _TRUNC_LITERAL_PREFIXES:
                self.was_truncated = True
                mapped = _TRUNC_LITERAL_PREFIXES[tok]
                self.actions.append(
                    RepairAction(
                        code="JTH006",
                        description=f"Completed truncated literal prefix to {mapped}",
                        offset=self._abs_offset(start),
                    )
                )
                return mapped, True
            if not self.strict_mode and tok in _TRUNC_PYTHON_PREFIXES:
                self.was_truncated = True
                mapped = _TRUNC_PYTHON_PREFIXES[tok]
                self.actions.append(
                    RepairAction(
                        code="JTH006",
                        description=f"Completed truncated Python literal prefix to {mapped}",
                        offset=self._abs_offset(start),
                    )
                )
                return mapped, True

        self.error = "Unrecognized bare identifier in JSON value position."
        return None, False

    def _handle_incomplete_value_drop(self, start_pos: int, reason: str) -> bool:
        """Drop a dangling incomplete value inside a container, or fail at root."""
        self.was_truncated = True
        if not self.stack:
            self.error = reason
            return False
        top = self.stack[-1]
        del self.out[top.entry_start_idx :]
        top.comma_idx = None
        top.comma_offset = None
        top.state = (
            "KEY_OR_END"
            if top.kind == "{" and self.out and self.out[-1] == "{"
            else (
                "VAL_OR_END"
                if top.kind == "[" and self.out and self.out[-1] == "["
                else "COMMA_OR_END"
            )
        )
        if self.drop_incomplete:
            self.dropped_incomplete_items += 1
        self.actions.append(
            RepairAction(
                code="JTH006",
                description=reason,
                offset=self._abs_offset(
                    top.key_offset if top.key_offset is not None else start_pos
                ),
            )
        )
        return True

    def _parse_value(self) -> bool:
        """Parse a value at current position and update top frame state."""
        if self.pos >= self.n:
            return False
        ch = self.src[self.pos]

        if ch == "{":
            if len(self.stack) >= MAX_CONTAINER_DEPTH:
                self.error = "Maximum container nesting depth exceeded."
                return False
            self.pos += 1
            if not self.stack:
                self.root_is_container = True
            self.out.append("{")
            self.stack.append(
                _Frame(
                    kind="{",
                    state="KEY_OR_END",
                    entry_start_idx=len(self.out),
                    drops_before=self.dropped_incomplete_items,
                )
            )
            return True

        if ch == "[":
            if len(self.stack) >= MAX_CONTAINER_DEPTH:
                self.error = "Maximum container nesting depth exceeded."
                return False
            self.pos += 1
            if not self.stack:
                self.root_is_container = True
            self.out.append("[")
            self.stack.append(
                _Frame(
                    kind="[",
                    state="VAL_OR_END",
                    entry_start_idx=len(self.out),
                    drops_before=self.dropped_incomplete_items,
                )
            )
            return True

        if ch == '"':
            str_start = self.pos
            token, unterminated = self._scan_string(quote='"', is_key=False)
            assert token is not None
            if unterminated:
                self.was_truncated = True
                if self.drop_incomplete and self.stack:
                    return self._handle_incomplete_value_drop(
                        str_start, "Dropped truncated trailing string item"
                    )
            self.out.append(token)
            self._mark_value_complete()
            return True

        if ch == "'":
            if self.strict_mode:
                self.error = "Single-quoted strings are disallowed in strict mode."
                return False
            str_start = self.pos
            token, unterminated = self._scan_string(quote="'", is_key=False)
            assert token is not None
            if unterminated:
                self.was_truncated = True
                if self.drop_incomplete and self.stack:
                    return self._handle_incomplete_value_drop(
                        str_start, "Dropped truncated trailing string item"
                    )
            self.out.append(token)
            self._mark_value_complete()
            return True

        if ch == "-" or ch.isdigit():
            num_start = self.pos
            num_tok, incomplete_minus = self._scan_number()
            if incomplete_minus:
                return self._handle_incomplete_value_drop(
                    num_start, "Dropped incomplete numeric sign without digits"
                )
            if num_tok is None:
                return False
            # The risk flag is only ever set by a number that touches the end of the payload.
            if self.drop_incomplete and self.stack and self.numeric_eof_risk:
                return self._handle_incomplete_value_drop(
                    num_start, "Dropped truncated trailing numeric item at EOF"
                )
            self.out.append(num_tok)
            self._mark_value_complete()
            return True

        if ch.isalpha():
            lit_start = self.pos
            lit_tok, was_trunc_lit = self._scan_identifier_value()
            if lit_tok is None:
                return False
            if self.drop_incomplete and self.stack and was_trunc_lit:
                return self._handle_incomplete_value_drop(
                    lit_start, "Dropped truncated trailing literal item"
                )
            self.out.append(lit_tok)
            self._mark_value_complete()
            return True

        self.error = "Unexpected token while expecting a JSON value."
        return False

    def _note_missing_value(self) -> None:
        """A key without its value is lost content, even when the object itself is closed."""
        self.was_truncated = True
        if self.drop_incomplete:
            self.dropped_incomplete_items += 1

    def _mark_value_complete(self) -> None:
        if self.stack:
            top = self.stack[-1]
            top.state = "COMMA_OR_END"
            top.comma_idx = None
            top.comma_offset = None
            top.key_offset = None

    def _close_container(self, close_char: Literal["}", "]"]) -> None:
        self.stack.pop()
        self.out.append(close_char)
        if self.stack:
            parent = self.stack[-1]
            parent.state = "COMMA_OR_END"
            parent.comma_idx = None
            parent.comma_offset = None
            parent.key_offset = None

    def _unwind_unclosed_containers(self) -> None:
        eof_offset = self._abs_offset(self.n)
        if self.stack:
            self.was_truncated = True

        # Under --drop-incomplete, discard any unclosed trailing element inside an open array
        # (e.g., `{"items": [{"id": 1}, {"id": 2, "na` -> `{"items": [{"id": 1}]}`).
        if self.drop_incomplete and len(self.stack) >= 2:
            for arr_idx in range(len(self.stack) - 1):
                if self.stack[arr_idx].kind == "[":
                    arr_frame = self.stack[arr_idx]
                    child_frame = self.stack[arr_idx + 1]
                    del self.out[arr_frame.entry_start_idx :]
                    del self.stack[arr_idx + 1 :]
                    arr_frame.comma_idx = None
                    arr_frame.comma_offset = None
                    arr_frame.state = (
                        "VAL_OR_END" if self.out and self.out[-1] == "[" else "COMMA_OR_END"
                    )
                    self.dropped_incomplete_items = child_frame.drops_before + 1
                    self.actions.append(
                        RepairAction(
                            code="JTH006",
                            description="Dropped incomplete trailing array element",
                            offset=eof_offset,
                        )
                    )
                    break

        while self.stack:
            top = self.stack[-1]
            if top.kind == "{":
                if top.state == "KEY_OR_END" and top.comma_idx is not None:
                    del self.out[top.comma_idx :]
                    self.actions.append(
                        RepairAction(
                            code="JTH004",
                            description="Removed trailing comma before end of object",
                            offset=top.comma_offset if top.comma_offset is not None else eof_offset,
                        )
                    )
                elif top.state == "AFTER_KEY":
                    del self.out[top.entry_start_idx :]
                    if self.drop_incomplete:
                        self.dropped_incomplete_items += 1
                    self.actions.append(
                        RepairAction(
                            code="JTH006",
                            description="Dropped dangling trailing object key without value",
                            offset=top.key_offset if top.key_offset is not None else eof_offset,
                        )
                    )
                elif top.state == "VALUE":
                    del self.out[top.entry_start_idx :]
                    if self.drop_incomplete:
                        self.dropped_incomplete_items += 1
                    self.actions.append(
                        RepairAction(
                            code="JTH006",
                            description="Dropped incomplete key/value pair without value",
                            offset=top.key_offset if top.key_offset is not None else eof_offset,
                        )
                    )
                self.actions.append(
                    RepairAction(
                        code="JTH007",
                        description="Closed unclosed object with '}'",
                        offset=eof_offset,
                    )
                )
                self._close_container("}")
            else:
                if top.state == "VAL_OR_END" and top.comma_idx is not None:
                    del self.out[top.comma_idx :]
                    self.actions.append(
                        RepairAction(
                            code="JTH004",
                            description="Removed trailing comma before end of array",
                            offset=top.comma_offset if top.comma_offset is not None else eof_offset,
                        )
                    )
                self.actions.append(
                    RepairAction(
                        code="JTH007",
                        description="Closed unclosed array with ']'",
                        offset=eof_offset,
                    )
                )
                self._close_container("]")

    def parse(self) -> str | None:
        self._skip_ws_and_comments()
        if self.pos >= self.n:
            self.error = "No JSON structure found in input."
            return None

        if not self._parse_value():
            return None

        while self.stack:
            self._skip_ws_and_comments()
            if self.pos >= self.n:
                self._unwind_unclosed_containers()
                break

            top = self.stack[-1]
            ch = self.src[self.pos]

            if top.kind == "{":
                if top.state == "KEY_OR_END":
                    if ch == "}":
                        if top.comma_idx is not None:
                            del self.out[top.comma_idx :]
                            self.actions.append(
                                RepairAction(
                                    code="JTH004",
                                    description="Removed trailing comma before '}'",
                                    offset=(
                                        top.comma_offset
                                        if top.comma_offset is not None
                                        else self._abs_offset()
                                    ),
                                )
                            )
                        self.pos += 1
                        self._close_container("}")
                        continue

                    if ch == '"' or (ch == "'" and not self.strict_mode):
                        key_start_abs = self._abs_offset()
                        key_tok, unterminated = self._scan_string(quote=ch, is_key=True)
                        if unterminated or key_tok is None:
                            self.was_truncated = True
                            del self.out[top.entry_start_idx :]
                            top.comma_idx = None
                            top.comma_offset = None
                            top.state = "COMMA_OR_END"
                            if self.drop_incomplete:
                                self.dropped_incomplete_items += 1
                            self.actions.append(
                                RepairAction(
                                    code="JTH006",
                                    description="Dropped truncated trailing object key",
                                    offset=key_start_abs,
                                )
                            )
                            self._unwind_unclosed_containers()
                            break
                        top.comma_idx = None
                        top.comma_offset = None
                        top.key_offset = key_start_abs
                        self.out.append(key_tok)
                        top.state = "AFTER_KEY"
                        continue

                    if ch == "'" and self.strict_mode:
                        self.error = "Single-quoted object keys are disallowed in strict mode."
                        return None

                    self.error = "Expected string key or '}' inside object."
                    return None

                if top.state == "AFTER_KEY":
                    if ch == ":":
                        self.pos += 1
                        self.out.append(":")
                        top.state = "VALUE"
                        continue
                    if ch == "}":
                        self._note_missing_value()
                        del self.out[top.entry_start_idx :]
                        self.actions.append(
                            RepairAction(
                                code="JTH006",
                                description="Dropped dangling object key without value",
                                offset=(
                                    top.key_offset
                                    if top.key_offset is not None
                                    else self._abs_offset()
                                ),
                            )
                        )
                        self.pos += 1
                        self._close_container("}")
                        continue
                    self.error = "Expected ':' after object key."
                    return None

                if top.state == "VALUE":
                    if ch == "}":
                        self._note_missing_value()
                        del self.out[top.entry_start_idx :]
                        self.actions.append(
                            RepairAction(
                                code="JTH006",
                                description="Dropped incomplete key/value pair without value",
                                offset=(
                                    top.key_offset
                                    if top.key_offset is not None
                                    else self._abs_offset()
                                ),
                            )
                        )
                        self.pos += 1
                        self._close_container("}")
                        continue
                    if not self._parse_value():
                        return None
                    continue

                if top.state == "COMMA_OR_END":
                    if ch == ",":
                        comma_abs = self._abs_offset()
                        top.entry_start_idx = len(self.out)
                        top.comma_idx = len(self.out)
                        top.comma_offset = comma_abs
                        self.out.append(",")
                        self.pos += 1
                        top.state = "KEY_OR_END"
                        continue
                    if ch == "}":
                        self.pos += 1
                        self._close_container("}")
                        continue
                    self.error = "Expected ',' or '}' in object."
                    return None

            else:  # top.kind == "["
                if top.state == "VAL_OR_END":
                    if ch == "]":
                        if top.comma_idx is not None:
                            del self.out[top.comma_idx :]
                            self.actions.append(
                                RepairAction(
                                    code="JTH004",
                                    description="Removed trailing comma before ']'",
                                    offset=(
                                        top.comma_offset
                                        if top.comma_offset is not None
                                        else self._abs_offset()
                                    ),
                                )
                            )
                        self.pos += 1
                        self._close_container("]")
                        continue
                    if not self._parse_value():
                        return None
                    continue

                if top.state == "COMMA_OR_END":
                    if ch == ",":
                        comma_abs = self._abs_offset()
                        top.entry_start_idx = len(self.out)
                        top.comma_idx = len(self.out)
                        top.comma_offset = comma_abs
                        self.out.append(",")
                        self.pos += 1
                        top.state = "VAL_OR_END"
                        continue
                    if ch == "]":
                        self.pos += 1
                        self._close_container("]")
                        continue
                    self.error = "Expected ',' or ']' in array."
                    return None

        # Handle trailing whitespace, comments, closing fence, or conversational prose
        self._skip_ws_and_comments()
        if self.pos < self.n:
            rem = self.src[self.pos :]
            if rem.startswith(("```", "~~~")):
                fence_offset = self._abs_offset()
                nl = self.src.find("\n", self.pos)
                self.pos = self.n if nl == -1 else nl + 1
                self.actions.append(
                    RepairAction(
                        code="JTH002",
                        description="Stripped trailing markdown code fence",
                        offset=fence_offset,
                    )
                )
                self._skip_ws_and_comments()

        if self.pos < self.n:
            ch = self.src[self.pos]
            if self.root_is_container and ch not in {",", ":", "}", "]"}:
                self.actions.append(
                    RepairAction(
                        code="JTH001",
                        description="Stripped trailing conversational prose after JSON payload",
                        offset=self._abs_offset(),
                    )
                )
            else:
                self.error = "Unexpected trailing tokens after JSON payload."
                return None

        return "".join(self.out)


def heal_json(
    raw: str,
    *,
    strict_mode: bool = False,
    fail_on_truncation: bool = False,
    drop_incomplete: bool = False,
) -> HealResult:
    """Deterministically repair truncated, fenced, or slightly non-standard JSON text.

    Args:
        raw: Input text potentially containing truncated or markdown-wrapped JSON.
        strict_mode: When True, disables JTH008 non-JSON syntax conversions
            (Python/JS literals and single-quoted strings).
        fail_on_truncation: When True, permits syntax-only repairs (BOM/prose, closed fences,
            comments, trailing commas, JTH008, JTH009 thinking tags) while rejecting any
            truncated payload (unclosed containers/strings, cut-off numbers, unclosed fences).
        drop_incomplete: When True, prunes partially-truncated trailing array elements or
            trailing key/value items instead of keeping half-written values.

    Returns:
        HealResult containing validity & truncation flags, repaired JSON text, parsed value,
        ordered RepairAction tuple, and redacted error details when unrecoverable.
    """
    if not raw.strip():
        return HealResult(
            ok=False,
            was_valid=False,
            healed_text=None,
            data=None,
            actions=(),
            error="Input is empty or contains no JSON structure.",
        )

    # Fast path: input is already strict RFC 8259 valid JSON (no BOM, no NaN/Infinity)
    if not raw.startswith("\ufeff"):
        try:
            parsed = _strict_json_loads(raw)
        except (json.JSONDecodeError, ValueError):
            pass
        else:
            return HealResult(
                ok=True,
                was_valid=True,
                healed_text=raw,
                data=parsed,
                actions=(),
                error=None,
                was_truncated=False,
                truncation_risk="none",
                dropped_incomplete_items=0,
            )

    actions: list[RepairAction] = []
    payload, base_offset, _had_fence, unclosed_fence, extract_err = _extract_payload(
        raw, actions, strict_mode=strict_mode
    )
    if extract_err is not None:
        return HealResult(
            ok=False,
            was_valid=False,
            healed_text=None,
            data=None,
            actions=tuple(actions),
            error=redact_text(extract_err),
            was_truncated=True,
            truncation_risk="structural",
            dropped_incomplete_items=0,
        )

    parser = _RepairParser(
        payload,
        base_offset,
        actions,
        strict_mode=strict_mode,
        drop_incomplete=drop_incomplete,
        unclosed_fence=unclosed_fence,
    )
    candidate = parser.parse()
    trunc_risk = (
        "numeric-eof"
        if parser.numeric_eof_risk
        else ("structural" if parser.was_truncated else "none")
    )
    if candidate is None:
        return HealResult(
            ok=False,
            was_valid=False,
            healed_text=None,
            data=None,
            actions=tuple(actions),
            error=redact_text(parser.error or "Input cannot be repaired into valid JSON."),
            was_truncated=parser.was_truncated,
            truncation_risk=trunc_risk,
            dropped_incomplete_items=parser.dropped_incomplete_items,
        )

    if fail_on_truncation and parser.was_truncated:
        return HealResult(
            ok=False,
            was_valid=False,
            healed_text=None,
            data=None,
            actions=tuple(actions),
            error=(
                "Refused to repair truncated JSON payload under --fail-on-truncation "
                f"(truncation_risk={trunc_risk})."
            ),
            was_truncated=True,
            truncation_risk=trunc_risk,
            dropped_incomplete_items=0,
        )

    try:
        data = _strict_json_loads(candidate)
    except (json.JSONDecodeError, ValueError):
        return HealResult(
            ok=False,
            was_valid=False,
            healed_text=None,
            data=None,
            actions=tuple(actions),
            error="Repaired candidate failed strict RFC 8259 JSON verification.",
            was_truncated=parser.was_truncated,
            truncation_risk=trunc_risk,
            dropped_incomplete_items=parser.dropped_incomplete_items,
        )

    healed_text = dump_json(data)
    return HealResult(
        ok=True,
        was_valid=len(actions) == 0,
        healed_text=healed_text,
        data=data,
        actions=tuple(actions),
        error=None,
        was_truncated=parser.was_truncated,
        truncation_risk=trunc_risk,
        dropped_incomplete_items=parser.dropped_incomplete_items,
    )


def heal_jsonl(
    raw: str,
    *,
    strict_mode: bool = False,
    fail_on_truncation: bool = False,
    drop_incomplete: bool = False,
) -> JsonlHealResult:
    """Deterministically repair streaming NDJSON / JSON Lines payloads line-by-line."""
    if not raw.strip():
        return JsonlHealResult(
            ok=False,
            lines_total=0,
            lines_valid=0,
            lines_healed=0,
            lines_truncated=0,
            lines_failed=0,
            results=(),
            error="Input is empty or contains no JSONL lines.",
        )

    wrapper_actions: list[RepairAction] = []
    pos = 0
    if raw.startswith("\ufeff"):
        while pos < len(raw) and raw[pos] == "\ufeff":
            pos += 1
        wrapper_actions.append(
            RepairAction(code="JTH001", description="Stripped UTF-8 BOM prefix", offset=0)
        )

    pos, think_err = _strip_thinking_blocks(raw, pos, wrapper_actions)
    if think_err is not None:
        return JsonlHealResult(
            ok=False,
            lines_total=0,
            lines_valid=0,
            lines_healed=0,
            lines_truncated=0,
            lines_failed=1,
            results=(),
            error=redact_text(think_err),
            wrapper_actions=tuple(wrapper_actions),
            was_truncated=True,
        )

    body = raw[pos:]
    unclosed_fence = False
    # Unwrap an outer Markdown fence if the entire NDJSON stream was fenced.
    # In JSONL each record is single-line, so a closing fence line at the end always
    # closes the block even when the final record itself has an unterminated string.
    stripped_body = body.lstrip()
    fence_m = _OPEN_FENCE_RE.match(stripped_body)
    if fence_m is not None:
        fence_tok = fence_m.group(1)
        fence_ch = fence_tok[0]
        fence_len = len(fence_tok)
        raw_lines = _RECORD_BREAK_RE.split(stripped_body[fence_m.end() :])
        while raw_lines and not raw_lines[-1].strip():
            raw_lines.pop()
        closing = [
            i
            for i, ln in enumerate(raw_lines)
            if len(ln.strip()) >= fence_len and set(ln.strip()) == {fence_ch}
        ]
        unclosed_fence = not closing
        if closing and closing[-1] == len(raw_lines) - 1:
            raw_lines.pop()
        body = "\n".join(raw_lines)
        wrapper_actions.append(
            RepairAction(
                code="JTH002",
                description=(
                    "Unwrapped unclosed markdown code fence"
                    if unclosed_fence
                    else "Unwrapped markdown code fence"
                ),
                offset=len(raw) - len(stripped_body),
            )
        )

    non_empty_lines = [ln for ln in _RECORD_BREAK_RE.split(body) if ln.strip()]
    if not non_empty_lines:
        return JsonlHealResult(
            ok=False,
            lines_total=0,
            lines_valid=0,
            lines_healed=0,
            lines_truncated=0,
            lines_failed=0,
            results=(),
            error="Input contains no JSONL records after unwrapping.",
            wrapper_actions=tuple(wrapper_actions),
            was_truncated=unclosed_fence,
        )

    results: list[HealResult] = []
    lines_valid = 0
    lines_healed = 0
    lines_truncated = 0
    lines_failed = 0

    for line in non_empty_lines:
        res = heal_json(
            line,
            strict_mode=strict_mode,
            fail_on_truncation=fail_on_truncation,
            drop_incomplete=drop_incomplete,
        )
        results.append(res)
        if res.was_truncated:
            lines_truncated += 1
        if not res.ok:
            lines_failed += 1
        elif res.was_valid:
            lines_valid += 1
        else:
            lines_healed += 1

    error: str | None = None
    if lines_failed:
        error = f"{lines_failed} JSONL line(s) could not be repaired."
    elif unclosed_fence and fail_on_truncation:
        error = (
            "Refused to repair truncated JSONL payload under --fail-on-truncation "
            "(unclosed markdown code fence)."
        )

    return JsonlHealResult(
        ok=error is None,
        lines_total=len(results),
        lines_valid=lines_valid,
        lines_healed=lines_healed,
        lines_truncated=lines_truncated,
        lines_failed=lines_failed,
        results=tuple(results),
        error=error,
        wrapper_actions=tuple(wrapper_actions),
        was_truncated=unclosed_fence or lines_truncated > 0,
    )


def loads_healed(
    raw: str,
    *,
    strict_mode: bool = False,
    fail_on_truncation: bool = False,
    drop_incomplete: bool = False,
) -> Any:
    """Repair JSON text and return the parsed Python value, or raise HealError."""
    result = heal_json(
        raw,
        strict_mode=strict_mode,
        fail_on_truncation=fail_on_truncation,
        drop_incomplete=drop_incomplete,
    )
    if not result.ok:
        raise HealError(result.error or "Unable to heal JSON input.")
    return result.data
