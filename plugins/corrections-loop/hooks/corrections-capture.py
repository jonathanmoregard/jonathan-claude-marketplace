#!/usr/bin/env python3
"""UserPromptSubmit hook: append correction-shaped prompts as JSON lines to
~/.claude/observations/corrections.jsonl, for the RSI nightly reviewer.

Regex classification only, no LLM: anything without a specific bucket is
recorded as "unknown". Stdlib only. Every failure exits 0, and nothing is
printed, because UserPromptSubmit stdout is injected into the session's context.
"""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

EXCERPT_MAX_CHARS = 200

# Same patterns as ~/.claude/hooks/prompt-log.py: corrections often quote the
# offending paste. Order matters: most specific shapes first.
SECRET_PATTERNS = (
    (re.compile(r"-----BEGIN (?:[A-Z0-9 ]*)PRIVATE KEY-----[\s\S]+?-----END (?:[A-Z0-9 ]*)PRIVATE KEY-----"), "<REDACTED:pem>"),
    (re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"), "<REDACTED:jwt>"),
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"), "<REDACTED:anthropic>"),
    (re.compile(r"sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}"), "<REDACTED:openai>"),
    (re.compile(r"(?:sk|rk|pk|whsec)_(?:live|test)_[A-Za-z0-9]{20,}"), "<REDACTED:stripe>"),
    (re.compile(r"ghp_[A-Za-z0-9]{20,}"), "<REDACTED:github-pat>"),
    (re.compile(r"gho_[A-Za-z0-9]{20,}"), "<REDACTED:github-oauth>"),
    (re.compile(r"ghs_[A-Za-z0-9]{20,}"), "<REDACTED:github-server>"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "<REDACTED:github-fine-grained>"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "<REDACTED:aws-access-key>"),
    (re.compile(r"ASIA[0-9A-Z]{16}"), "<REDACTED:aws-sts>"),
    (re.compile(r"AIza[0-9A-Za-z_\-]{35}"), "<REDACTED:google-api-key>"),
    (re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}"), "<REDACTED:slack>"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{20,}"), "Bearer <REDACTED:bearer>"),
    (re.compile(
        r"(?i)\b(?:password|passwd|secret|token|"
        r"api[_\-]?key|api[_\-]?secret|"
        r"access[_\-]?(?:key|token|secret)|"
        r"refresh[_\-]?token|"
        r"client[_\-]?(?:secret|key)|"
        r"secret[_\-]?(?:key|token|id)|"
        r"private[_\-]?key|"
        r"auth[_\-]?(?:token|key)|"
        r"bearer[_\-]?token|"
        r"session[_\-]?(?:token|key)|"
        r"db[_\-]?password|database[_\-]?url|"
        r"encryption[_\-]?key|signing[_\-]?key|master[_\-]?key|"
        r"shared[_\-]?access[_\-]?key|account[_\-]?key"
        r")['\"]?\s*[:=]\s*(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s]+)"
    ), "<REDACTED:kv-secret>"),
    (re.compile(r"\b[a-z][a-z0-9+.\-]*://[^\s/@:]+:[^\s/@]+@[^\s]+"), "<REDACTED:url-userinfo>"),
    # Must stay last: _redact_cwd drops the final pattern.
    (re.compile(r"\b[A-Za-z0-9+=_]{40,}\b"), "<REDACTED:high-entropy-blob>"),
)


def redact(text):
    for pat, marker in SECRET_PATTERNS:
        text = pat.sub(marker, text)
    return text

# First match wins: specific patterns precede broader ones that would shadow
# them. skill_misuse = wrong artifact, approach or tool; memory_update = lost
# context it already had or was given.
PATTERNS = (
    ("told_you_never", re.compile(r"\bi\s+told\s+you\s+never\b", re.IGNORECASE), "rule"),
    ("not_supposed_to", re.compile(r"\byou'?re\s+not\s+supposed\s+to\b", re.IGNORECASE), "rule"),
    ("already_did", re.compile(r"\byou(?:'ve|\s+have)?\s+already\s+(?:did|tried|done)\b", re.IGNORECASE), "memory_update"),
    ("i_said_told", re.compile(r"\bi\s+(?:said|told\s+you)\b", re.IGNORECASE), "memory_update"),
    ("stop_doing", re.compile(r"\bstop\s+doing\b", re.IGNORECASE), "behavioral"),
    ("dont_do_again", re.compile(r"\b(?:don'?t|do\s+not|never)\s+do\s+that\s+again\b", re.IGNORECASE), "behavioral"),
    ("undo_revert", re.compile(r"\b(?:undo|revert)\s+that\b", re.IGNORECASE), "behavioral"),
    ("wrong_target", re.compile(r"\bwrong\s+(?:file|approach|direction|tool|command|branch)\b", re.IGNORECASE), "skill_misuse"),
    ("i_prefer", re.compile(r"\bi(?:'d|\s+would)\s+rather\b|\bi\s+prefer\b", re.IGNORECASE), "preference"),
    ("no_not_that", re.compile(r"\bno,?\s+not\s+that\b", re.IGNORECASE), "unknown"),
    ("not_what_i_asked", re.compile(r"\bnot\s+what\s+i\s+(?:asked|meant|wanted)\b", re.IGNORECASE), "unknown"),
)

# \t \n \r \v \f become a space; other C0 controls and DEL are removed.
_CTRL_TABLE = {i: " " for i in (9, 10, 11, 12, 13)}
_CTRL_TABLE.update({i: None for i in range(32) if i not in (9, 10, 11, 12, 13)})
_CTRL_TABLE[127] = None


def classify(prompt):
    """Return (pattern_id, bucket) for the first matching pattern, else None."""
    for pattern_id, regex, bucket in PATTERNS:
        if regex.search(prompt):
            return (pattern_id, bucket)
    return None


def make_excerpt(text):
    """Redact before truncating, or a cut secret's head would no longer match."""
    return redact(text).translate(_CTRL_TABLE)[:EXCERPT_MAX_CHARS]


def _redact_cwd(text):
    for pat, marker in SECRET_PATTERNS[:-1]:
        text = pat.sub(marker, text)
    return text


def default_out_path():
    # Resolved at call time, not import, so a changed HOME takes effect.
    return Path.home() / ".claude" / "observations" / "corrections.jsonl"


def write_entry(entry, path):
    """Append one line in a single O_APPEND write (atomic on POSIX at this size)."""
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    prev_umask = os.umask(0o077)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
        # os.open's mode applies only at creation; tighten a pre-existing file.
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        os.umask(prev_umask)


def main():
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return
        match = classify(prompt)
        if match is None:
            return
        pattern_id, bucket = match
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "session_id": str(payload.get("session_id") or ""),
            # Without the high-entropy pattern, so long path segments survive.
            "cwd": _redact_cwd(str(payload.get("cwd") or "")),
            "bucket": bucket,
            "pattern_id": pattern_id,
            "excerpt": make_excerpt(prompt),
        }
        write_entry(entry, default_out_path())
    except Exception:
        pass


if __name__ == "__main__":
    main()
    sys.exit(0)
