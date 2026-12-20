"""Deterministic state-machine JSON parser and repair engine."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal, NoReturn

from json_trunc_heal.models import HealError, HealResult, RepairAction
from json_trunc_heal.redactor import redact_text

MAX_CONTAINER_DEPTH = 512

_OPEN_FENCE_RE = re.compile(r"(?m)^[ \t]*(```+|~~~+)[ \t]*([A-Za-z0-9_+-]*)[ \t]*(?:\r?\n|$)")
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

_PREFERRED_FENCE_LANGS = frozenset({"json", "jsonc", "json5"})


def _reject_constant(token: str) -> NoReturn:
    raise ValueError(f"Non-standard JSON constant: {token}")


def _strict_json_loads(text: str) -> Any:
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except RecursionError:
        # The stdlib decoder recurses per container; adversarial nesting (e.g. 100k '[')
        # must surface as a clean, unrecoverable result instead of a traceback.
        raise ValueError("Maximum container nesting depth exceeded.") from None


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


def _extract_payload(
    raw: str,
    actions: list[RepairAction],
    *,
    strict_mode: bool,
) -> tuple[str, int, bool]:
    """Strip BOM, unwrap markdown fences, and strip leading conversational prose.

    Returns `(payload_slice, base_offset, had_fence)`.
    """
    pos = 0
    if raw.startswith("\ufeff"):
        while pos < len(raw) and raw[pos] == "\ufeff":
            pos += 1
        actions.append(
            RepairAction(code="JTH001", description="Stripped UTF-8 BOM prefix", offset=0)
        )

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
            if m.group(2).lower() in _PREFERRED_FENCE_LANGS:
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
            return raw[body_start:close_start], body_start, True

        actions.append(
            RepairAction(
                code="JTH002",
                description="Unwrapped unclosed markdown code fence",
                offset=fence_start,
            )
        )
        return raw[body_start:], body_start, True

    body = raw[pos:]
    body_offset = pos
    peek = _peek_past_ws_and_comments(body, 0)
    if peek >= len(body):
        return body, body_offset, False

    first = body[peek]
    if first in {"{", "["}:
        return body, body_offset, False

    # Check if input starts directly with a standalone string, number, or literal (no prose)
    if first == '"' or (not strict_mode and first == "'"):
        return body, body_offset, False
    if first == "-" or first.isdigit():
        return body, body_offset, False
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
            return body, body_offset, False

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
            return body[idx:], body_offset + idx, False
        idx += 1

    return body, body_offset, False


@dataclass
class _Frame:
    kind: Literal["{", "["]
    state: str
    entry_start_idx: int
    comma_idx: int | None = None
    comma_offset: int | None = None
    key_offset: int | None = None


class _RepairParser:
    """Single-pass deterministic state-machine JSON repair engine."""

    def __init__(
        self,
        src: str,
        base_offset: int,
        actions: list[RepairAction],
        *,
        strict_mode: bool,
    ) -> None:
        self.src = src
        self.n = len(src)
        self.pos = 0
        self.base_offset = base_offset
        self.actions = actions
        self.strict_mode = strict_mode
        self.out: list[str] = []
        self.stack: list[_Frame] = []
        self.error: str | None = None
        self.root_is_container = False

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
                if self.pos + 1 >= self.n:
                    self.pos = self.n
                    if is_key:
                        return None, True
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
                    rem = self.src[self.pos + 2 : self.pos + 6]
                    if len(rem) == 4 and all(c in _HEX_DIGITS for c in rem):
                        buf.append("\\u")
                        buf.append(rem)
                        self.pos += 6
                        continue
                    if self.pos + 2 + len(rem) >= self.n and all(c in _HEX_DIGITS for c in rem):
                        self.pos = self.n
                        if is_key:
                            return None, True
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
                buf.append(nxt)
                self.pos += 2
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
                if ch in ("\r", "\n") and self.src[self.pos :].strip("\r\n") == "":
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

        return self.src[start:num_end], False

    def _scan_identifier_value(self) -> str | None:
        start = self.pos
        tok, end = _read_ident(self.src, start)
        self.pos = end

        if tok in {"true", "false", "null"}:
            return tok

        if tok in _NON_JSON_LITERALS:
            if self.strict_mode:
                self.error = f"Non-JSON literal '{tok}' is disallowed in strict mode."
                return None
            mapped = _NON_JSON_LITERALS[tok]
            self.actions.append(
                RepairAction(
                    code="JTH008",
                    description=f"Replaced non-JSON literal '{tok}' with {mapped}",
                    offset=self._abs_offset(start),
                )
            )
            return mapped

        peek_after = _peek_past_ws_and_comments(self.src, self.pos)
        if peek_after >= self.n:
            if tok in _TRUNC_LITERAL_PREFIXES:
                mapped = _TRUNC_LITERAL_PREFIXES[tok]
                self.actions.append(
                    RepairAction(
                        code="JTH006",
                        description=f"Completed truncated literal prefix to {mapped}",
                        offset=self._abs_offset(start),
                    )
                )
                return mapped
            if not self.strict_mode and tok in _TRUNC_PYTHON_PREFIXES:
                mapped = _TRUNC_PYTHON_PREFIXES[tok]
                self.actions.append(
                    RepairAction(
                        code="JTH006",
                        description=f"Completed truncated Python literal prefix to {mapped}",
                        offset=self._abs_offset(start),
                    )
                )
                return mapped

        self.error = "Unrecognized bare identifier in JSON value position."
        return None

    def _handle_incomplete_value_drop(self, start_pos: int, reason: str) -> bool:
        """Drop a dangling incomplete value inside a container, or fail at root."""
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
            self.stack.append(_Frame(kind="{", state="KEY_OR_END", entry_start_idx=len(self.out)))
            return True

        if ch == "[":
            if len(self.stack) >= MAX_CONTAINER_DEPTH:
                self.error = "Maximum container nesting depth exceeded."
                return False
            self.pos += 1
            if not self.stack:
                self.root_is_container = True
            self.out.append("[")
            self.stack.append(_Frame(kind="[", state="VAL_OR_END", entry_start_idx=len(self.out)))
            return True

        if ch == '"':
            token, _ = self._scan_string(quote='"', is_key=False)
            assert token is not None
            self.out.append(token)
            self._mark_value_complete()
            return True

        if ch == "'":
            if self.strict_mode:
                self.error = "Single-quoted strings are disallowed in strict mode."
                return False
            token, _ = self._scan_string(quote="'", is_key=False)
            assert token is not None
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
            self.out.append(num_tok)
            self._mark_value_complete()
            return True

        if ch.isalpha():
            lit_tok = self._scan_identifier_value()
            if lit_tok is None:
                return False
            self.out.append(lit_tok)
            self._mark_value_complete()
            return True

        self.error = "Unexpected token while expecting a JSON value."
        return False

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
                    self.actions.append(
                        RepairAction(
                            code="JTH006",
                            description="Dropped dangling trailing object key without value",
                            offset=top.key_offset if top.key_offset is not None else eof_offset,
                        )
                    )
                elif top.state == "VALUE":
                    del self.out[top.entry_start_idx :]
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
                            del self.out[top.entry_start_idx :]
                            top.comma_idx = None
                            top.comma_offset = None
                            top.state = "COMMA_OR_END"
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


def heal_json(raw: str, *, strict_mode: bool = False) -> HealResult:
    """Deterministically repair truncated, fenced, or slightly non-standard JSON text.

    Args:
        raw: Input text potentially containing truncated or markdown-wrapped JSON.
        strict_mode: When True, disables JTH008 non-JSON syntax conversions
            (Python/JS literals and single-quoted strings) while keeping structural
            truncation, BOM/prose, fence, comment, and trailing-comma repairs.

    Returns:
        HealResult containing validity flags, repaired JSON text, parsed value,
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
            )

    actions: list[RepairAction] = []
    payload, base_offset, _ = _extract_payload(raw, actions, strict_mode=strict_mode)

    parser = _RepairParser(payload, base_offset, actions, strict_mode=strict_mode)
    candidate = parser.parse()
    if candidate is None:
        return HealResult(
            ok=False,
            was_valid=False,
            healed_text=None,
            data=None,
            actions=tuple(actions),
            error=redact_text(parser.error or "Input cannot be repaired into valid JSON."),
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
        )

    healed_text = json.dumps(data, ensure_ascii=False, indent=2)
    return HealResult(
        ok=True,
        was_valid=len(actions) == 0,
        healed_text=healed_text,
        data=data,
        actions=tuple(actions),
        error=None,
    )


def loads_healed(raw: str, *, strict_mode: bool = False) -> Any:
    """Repair JSON text and return the parsed Python value, or raise HealError."""
    result = heal_json(raw, strict_mode=strict_mode)
    if not result.ok:
        raise HealError(result.error or "Unable to heal JSON input.")
    return result.data
