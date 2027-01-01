"""Zero-dependency text hygiene: ANSI stripping, secret redaction, failure excerpts."""

from __future__ import annotations

import re

_ANSI_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[A-Za-z]")
_PEM_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")
_SECRET_RE = re.compile(
    r"sk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{12,}"
    r"|(?:rk|pk)_(?:live|test)_[A-Za-z0-9]{12,}"
    r"|gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|AIza[0-9A-Za-z_-]{20,}|ya29\.[0-9A-Za-z._-]{16,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}|xox[baprs]-[0-9A-Za-z-]{10,}"
    r"|hf_[A-Za-z0-9]{16,}|npm_[A-Za-z0-9]{16,}|pypi-[A-Za-z0-9_-]{16,}|glpat-[A-Za-z0-9_-]{16,}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"|(?i:(?:Bearer|Basic|Token)\s+)[A-Za-z0-9._+/=-]{8,}"
)
_URL_CRED_RE = re.compile(r"([a-z][a-z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)(@)", re.I)
_HDR_SECRET_RE = re.compile(
    r"(?i)\b(authorization|x-api-key|x-auth-token|cookie|set-cookie)(\s*:\s*)(?:(Bearer|Basic|Token)\s+)?([^\r\n;,]{6,})"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_.-]*(?:api[_-]?key|secret[_-]?access[_-]?key|access[_-]?key|auth[_-]?token|access[_-]?token|refresh[_-]?token|client[_-]?secret|private[_-]?key|secret[_-]?key|token|secret|password|passwd|pwd|credential))(\s*[:=]\s*)(['\"]?)([^\s'\"`,;]{6,})\3"
)
_FAIL_ANCHORS = ("FAILED", "FAIL ", "AssertionError", "Traceback", "Error:", "error[", "panic:", "Exception")
_DIVIDERS = ("--- STDOUT ---", "--- STDERR ---")


def strip_ansi(text: str) -> str:
    """Remove ANSI CSI/OSC escape sequences and collapse carriage-return overwrites."""
    cleaned = _ANSI_RE.sub("", text or "").replace("\r\n", "\n")
    out_lines: list[str] = []
    for raw in cleaned.split("\n"):
        out_lines.append(raw.rsplit("\r", 1)[-1] if "\r" in raw else raw)
    return "\n".join(out_lines)


def redact_secrets(text: str) -> str:
    """Best-effort redaction of private keys, provider tokens, URL creds, auth headers, and key=value secrets."""
    s = _PEM_RE.sub("<redacted>", text or "")
    s = _URL_CRED_RE.sub(r"\1<redacted>\3", s)
    s = _HDR_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3) + ' ' if m.group(3) else ''}<redacted>", s)
    s = _SECRET_RE.sub("<redacted>", s)
    return _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}<redacted>{m.group(3)}", s)


def extract_failure_excerpt(text: str, *, max_chars: int = 900) -> str:
    """Extract a compact, ANSI-free, redacted failure snippet for token-efficient diagnostics."""
    lines = [
        ln.rstrip()
        for ln in strip_ansi(text).splitlines()
        if ln.strip() and ln.strip() not in _DIVIDERS and not ln.strip().startswith("--- TIMEOUT (")
    ]
    if not lines:
        return ""
    anchor: int | None = None
    for idx, ln in enumerate(lines):
        if any(tok in ln for tok in _FAIL_ANCHORS):
            anchor = idx
    if anchor is not None:
        start = max(0, anchor - 2)
        chunk = lines[start : start + 16]
    else:
        chunk = lines[-12:]
    joined = redact_secrets("\n".join(chunk)).strip()
    if len(joined) > max_chars:
        return joined[: max(1, max_chars - 1)].rstrip() + "…"
    return joined


def clean_dialogue_text(text: str, *, max_chars: int = 16000) -> str:
    """Strip terminal noise and redact secrets from user/operator/assistant dialogue prose."""
    cleaned = redact_secrets(strip_ansi(text)).strip()
    if not cleaned:
        return ""
    if len(cleaned) > max_chars:
        suffix = "\n...(truncated)"
        return cleaned[: max(1, max_chars - len(suffix))].rstrip() + suffix
    return cleaned
