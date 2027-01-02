"""Zero-dependency text hygiene: ANSI stripping, secret redaction, failure excerpts."""

from __future__ import annotations

import re

_ANSI_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[A-Za-z]")
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,32}PRIVATE KEY-----"
    r"(?:[\s\S]{0,16384}?-----END [A-Z0-9 ]{0,32}PRIVATE KEY-----"
    r"|(?:[ \t]+[A-Za-z0-9+/=]{6,256})?(?:[ \t]*\r?\n[ \t]*[A-Za-z0-9+/=]{1,128}[ \t]*)*)"
)
_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"sk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{12,256}"
    r"|(?:rk|pk)_(?:live|test)_[A-Za-z0-9]{12,256}"
    r"|gh[pousr]_[A-Za-z0-9]{16,256}|github_pat_[A-Za-z0-9_]{20,256}"
    r"|AIza[0-9A-Za-z_-]{20,256}|ya29\.[0-9A-Za-z._-]{16,512}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}|xox[baprs]-[0-9A-Za-z-]{10,256}"
    r"|hf_[A-Za-z0-9]{16,256}|npm_[A-Za-z0-9]{16,256}|pypi-[A-Za-z0-9_-]{16,256}|glpat-[A-Za-z0-9_-]{16,256}"
    r"|eyJ[A-Za-z0-9_-]{10,1024}\.eyJ[A-Za-z0-9_-]{10,1024}\.[A-Za-z0-9_-]{10,1024}"
    r"|(?i:Bearer\s+)[A-Za-z0-9._+/=-]{12,512}"
    r"|(?i:Basic\s+)(?=[A-Za-z0-9+/=]{12,512}(?:[^A-Za-z0-9+/=]|$))(?=[A-Za-z0-9+/=]*(?:[A-Z][a-z]|[a-z][A-Z]|[0-9+/=]))[A-Za-z0-9+/]{12,512}={0,2}"
    r"|(?i:Token\s+)(?=[A-Za-z0-9._+/=-]{12,512}(?:[^A-Za-z0-9._+/=-]|$))(?=[A-Za-z0-9._+/=-]*[0-9_+/=])[A-Za-z0-9._+/=-]{12,512}"
    r")"
)
_URL_CRED_RE = re.compile(
    r"(?<![A-Za-z0-9+.-])([a-z][a-z0-9+.-]{1,15}://[^/\s:@]{1,128}:)([^/\s@]{1,256})(@)",
    re.I,
)
_HDR_SECRET_RE = re.compile(
    r"(?i)\b(authorization|x-api-key|x-auth-token|cookie|set-cookie)(\s*:\s*)(?:(Bearer|Basic|Token)\s+)?([^\r\n;,]{6,512})"
)
_KV_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_.-])(['\"]?)([A-Za-z0-9_.-]{0,40}"
    r"(?:api[_-]?key|secret[_-]?access[_-]?key|access[_-]?key|auth[_-]?token|access[_-]?token|"
    r"refresh[_-]?token|client[_-]?secret|private[_-]?key|secret[_-]?key|token|secret|password|passwd|pwd|credential))"
    r"\1(\s*[:=]\s*)(?:(['\"])([^\r\n'\"\\]{6,512})\4|([^\s'\"`,;}\]]{6,512}))"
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


def _replace_kv(m: re.Match[str]) -> str:
    kq, kname, sep, vq = m.group(1), m.group(2), m.group(3), m.group(4) or ""
    return f"{kq}{kname}{kq}{sep}{vq}<redacted>{vq}"


def redact_secrets(text: str) -> str:
    """Best-effort linear-time redaction of private keys, tokens, URL creds, headers, and key/value secrets."""
    s = text or ""
    if not s:
        return ""
    if "-----BEGIN " in s:
        s = _PEM_RE.sub("<redacted>", s)
    if "://" in s:
        s = _URL_CRED_RE.sub(r"\1<redacted>\3", s)
    if ":" in s:
        s = _HDR_SECRET_RE.sub(
            lambda m: f"{m.group(1)}{m.group(2)}{m.group(3) + ' ' if m.group(3) else ''}<redacted>",
            s,
        )
    s = _SECRET_RE.sub("<redacted>", s)
    if ":" in s or "=" in s:
        s = _KV_SECRET_RE.sub(_replace_kv, s)
    return s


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
    raw = text or ""
    if not raw:
        return ""
    suffix = "\n...(truncated)"
    scan_cap = max_chars + 4096
    pre_cut = len(raw) > scan_cap
    window = raw[:scan_cap] if pre_cut else raw
    if pre_cut:
        last_ws = max(window.rfind(" "), window.rfind("\n"), window.rfind("\t"))
        if last_ws >= max_chars:
            window = window[:last_ws]
    cleaned = redact_secrets(strip_ansi(window)).strip()
    if not cleaned:
        return ""
    if pre_cut or len(cleaned) > max_chars:
        cut = max(1, max_chars - len(suffix))
        if len(cleaned) > cut:
            head = cleaned[:cut]
            if not cleaned[cut].isspace():
                last_ws = max(head.rfind(" "), head.rfind("\n"), head.rfind("\t"))
                if last_ws > cut - 512 and last_ws > 0:
                    head = head[:last_ws]
                else:
                    lt = head.rfind("<")
                    if lt > cut - 12 and cleaned[lt : lt + 10] == "<redacted>":
                        head = head[:lt]
            return head.rstrip() + suffix
        return cleaned.rstrip() + suffix
    return cleaned
