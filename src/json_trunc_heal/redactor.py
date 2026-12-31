"""Privacy path redaction and secret scrubbing utilities."""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"

_WIN_SEGMENT = r"(?:[^\\/\s\"']+(?: [^\\/\s\"']+)*(?=\\)|[^\\/\s\"']+)"
_FWD_SEGMENT = r"(?:[^\\/\s\"']+(?: [^\\/\s\"']+)*(?=/)|[^\\/\s\"']+)"

_WSL_UNC_HOME_RE = re.compile(
    r"(?i)(?<!\\)\\\\+wsl(?:\$|\.localhost)\\+[^\\/\s\"']+\\+home\\+" + _WIN_SEGMENT
)
_UNC_ADMIN_SHARE_RE = re.compile(
    r"(?i)(?<!\\)\\\\+[^\\/\s\"']+\\+[A-Za-z]\$\\+Users\\+" + _WIN_SEGMENT
)
_WIN_USER_PATH_RE = re.compile(r"(?i)[A-Za-z]:\\+Users\\+" + _WIN_SEGMENT)
_WIN_USER_FWD_RE = re.compile(r"(?i)[A-Za-z]:/Users/" + _FWD_SEGMENT)
_POSIX_HOME_RE = re.compile(r"(?:/mnt/[A-Za-z])?/(?:home|Users)/" + _FWD_SEGMENT)

_INVISIBLE_AND_CONTROL_RE = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028\u2029"
    "\u202a-\u202e\u2060\u2066-\u2069\ufeff\U000e0000-\U000e007f\U000e0100-\U000e01ef]"
)

_SECRET_KEY_RE = re.compile(
    r"(?i)(?:KEY|TOKEN|SECRET|PASS|AUTH|CREDENTIAL|BEARER|PRIVATE|DSN|WEBHOOK|COOKIE)"
)

_SENSITIVE_NAME = r"(?:KEY|TOKEN|SECRET|PASS|AUTH|CREDENTIAL|BEARER|PRIVATE|DSN|WEBHOOK|COOKIE)"
# These run on untrusted text, so they must stay linear: a look-behind enters each name once and
# a look-ahead finds the secret word once, instead of trying every split of the name.
_NAME = r"(?<![A-Z0-9_.-])(?=[A-Z0-9_.-]*?" + _SENSITIVE_NAME + r")[A-Z0-9_.-]+"
_ASSIGN = r"\s*(?:=>|[:=]=|[:=])\s*"
# Quoted text including escaped quotes, also written as \"x\" (JSON inside JSON).
_QUOTED = "|".join(
    rf"\\+{q}[^{q}]*{q}|[A-Z]{{0,2}}{q}(?:[^{q}\\]|\\.)*{q}|{q}[^{q}]*{q}" for q in "\"'"
)
_VALUE = rf"""(?:\[REDACTED\]|{_QUOTED}|["']?[^\s,;&"'\]]+)"""
# The value can start with another name ("credentials: password = x"), so it includes that name and
# every value chained to it.
_SECRET_KV_RE = re.compile(
    rf"(?is)({_NAME})({_ASSIGN})"
    rf"""((?:[\[({{]*{_NAME}\\*["']?{_ASSIGN})*{_VALUE}(?:{_ASSIGN}{_VALUE})*)"""
)
_QUOTED_NAME_KV_RE = re.compile(rf"""(?is)({_NAME})(\\*["'])({_ASSIGN})(?:{_QUOTED})""")
# A `Cookie:` header holds several name=value pairs.
_COOKIE_RE = re.compile(rf"""(?i)(cookie{_ASSIGN})(?![=>])[^\s"',;]+(?:;\s*[^\s"',;]+)*""")
_JSON_SECRET_KV_RE = re.compile(
    rf"""(?is)("(?=[^"]*?{_SENSITIVE_NAME})[^"]*"\s*:\s*")(?:(?:[^"\\]|\\.)*|[^"]*)(")"""
)
# "Bearer x" is always a credential. "Basic" and "Token" are also ordinary words ("Basic plan",
# "Unexpected token while ..."), so those two need a value that looks like a credential.
_AUTH_SCHEME_RE = re.compile(
    r"(?i)\b(Bearer|(?:Basic|Token)(?=\s+[^\s\"',;\]}]{8})"
    r"(?=\s+[^\s\"',;\]}]*?(?:[0-9=+/_]|(?-i:[a-z][A-Z]))))"
    r"\s+(\[REDACTED\]|[^\s\"',;\]}]+)"
)
# Only text up to an `@` can hold URL credentials. Cutting each word there first, and entering
# each scheme name once, keeps this linear.
_BEFORE_AT_RE = re.compile(r"(?<!\S)\S*@")
# The password may contain an unescaped `@`; the host starts after the last one before a slash.
_URL_CREDS_RE = re.compile(
    r"(?<![a-zA-Z0-9+.-])([a-zA-Z0-9+.-]+://[^:/\s@]*:)[^@\s]+(?:@[^\s/?#@]*)*(@)"
)
_PROVIDER_TOKEN_RE = re.compile(
    r"\b(?:hf_[A-Za-z0-9]{12,}|gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,}|"
    r"sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,}|"
    r"xox[baprs]-[0-9A-Za-z-]{10,}|pypi-AgEI[A-Za-z0-9_-]{16,}|npm_[A-Za-z0-9]{20,})\b"
)
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")


def redact_path(path_text: str) -> str:
    """Replace absolute Windows/UNC/WSL/POSIX user home prefixes with '~'."""
    if not path_text:
        return path_text
    out = _WSL_UNC_HOME_RE.sub("~", path_text)
    out = _UNC_ADMIN_SHARE_RE.sub("~", out)
    out = _WIN_USER_PATH_RE.sub("~", out)
    out = _WIN_USER_FWD_RE.sub("~", out)
    out = _POSIX_HOME_RE.sub("~", out)
    return out


def redact_text(text: str) -> str:
    """Scrub user home paths, invisible/bidi controls, and secret tokens from diagnostics."""
    if not text:
        return text
    out = _INVISIBLE_AND_CONTROL_RE.sub("", text)
    out = redact_path(out)
    out = _PRIVATE_KEY_RE.sub(REDACTED, out)
    out = _BEFORE_AT_RE.sub(lambda m: _URL_CREDS_RE.sub(rf"\1{REDACTED}\2", m.group()), out)
    out = _AUTH_SCHEME_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", out)
    out = _JSON_SECRET_KV_RE.sub(rf"\1{REDACTED}\2", out)
    out = _QUOTED_NAME_KV_RE.sub(rf"\1\2\3\2{REDACTED}\2", out)
    out = _COOKIE_RE.sub(rf"\1{REDACTED}", out)
    out = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2).strip()}{REDACTED}", out)
    out = _PROVIDER_TOKEN_RE.sub(REDACTED, out)
    return out


def sanitize_output(text: str) -> str:
    """Strip invisible Unicode Tags, Bidi overrides, ANSI controls, and redact paths/secrets."""
    return redact_text(text)


def redact_json_value(value: Any) -> Any:
    """Recursively redact secret-named keys, token strings, and home paths in JSON data."""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _SECRET_KEY_RE.search(key_str):
                result[key_str] = REDACTED
            else:
                result[key_str] = redact_json_value(v)
        return result
    if isinstance(value, list):
        return [redact_json_value(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value
