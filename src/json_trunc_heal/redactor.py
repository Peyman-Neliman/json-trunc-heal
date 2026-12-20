"""Privacy path redaction and secret scrubbing utilities."""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"

_WIN_USER_PATH_RE = re.compile(r"(?i)[A-Za-z]:\\Users\\[^\\/\s\"']+")
_WIN_USER_FWD_RE = re.compile(r"(?i)[A-Za-z]:/Users/[^\\/\s\"']+")
_POSIX_HOME_RE = re.compile(r"/(?:home|Users)/[^/\s\"']+")

_SECRET_KEY_RE = re.compile(
    r"(?i)(?:KEY|TOKEN|SECRET|PASS|AUTH|CREDENTIAL|BEARER|PRIVATE|DSN|WEBHOOK|COOKIE)"
)

_SECRET_KV_RE = re.compile(
    r"""(?i)\b([A-Z0-9_.-]*(?:KEY|TOKEN|SECRET|PASS|AUTH|CREDENTIAL|BEARER|PRIVATE|DSN|WEBHOOK|COOKIE)[A-Z0-9_.-]*)\s*([:=])\s*(\[REDACTED\]|"[^"]*"|'[^']*'|[^\s,;&"'\]]+)"""
)
_JSON_SECRET_KV_RE = re.compile(
    r"""(?i)("([^"]*(?:KEY|TOKEN|SECRET|PASS|AUTH|CREDENTIAL|BEARER|PRIVATE|DSN|WEBHOOK|COOKIE)[^"]*)"\s*:\s*")([^"]*)(")"""
)
_AUTH_SCHEME_RE = re.compile(r"(?i)\b(Bearer|Basic|Token)\s+(\[REDACTED\]|[^\s\"',;\]}]+)")
_PROVIDER_TOKEN_RE = re.compile(
    r"\b(?:hf_[A-Za-z0-9]{12,}|gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,}|"
    r"sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,}|"
    r"xox[baprs]-[0-9A-Za-z-]{10,}|pypi-AgEI[A-Za-z0-9_-]{16,}|npm_[A-Za-z0-9]{20,})\b"
)
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")


def redact_path(path_text: str) -> str:
    """Replace absolute Windows/POSIX user home prefixes with '~'."""
    if not path_text:
        return path_text
    out = _WIN_USER_PATH_RE.sub("~", path_text)
    out = _WIN_USER_FWD_RE.sub("~", out)
    out = _POSIX_HOME_RE.sub("~", out)
    return out


def redact_text(text: str) -> str:
    """Scrub user home paths and sensitive secret tokens from diagnostic messages."""
    if not text:
        return text
    out = redact_path(text)
    out = _PRIVATE_KEY_RE.sub(REDACTED, out)
    out = _AUTH_SCHEME_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", out)
    out = _JSON_SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{REDACTED}{m.group(4)}", out)
    out = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", out)
    out = _PROVIDER_TOKEN_RE.sub(REDACTED, out)
    return out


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
