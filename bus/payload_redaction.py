"""Deterministic redaction for payloads sent to external backends.

Before: the caller has a string or JSON-like message structure that has
already passed the privacy preflight.
During: versioned publication redaction patterns are applied with the closed
placeholder policy and the small set of measured false-positive guards.
After: a new redacted value is returned; the input and process state are
unchanged.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import scripts.classify_publication as cp


_PLAINTEXT_USER = "<user>"
_PLAINTEXT_HOME_USER = "/home/user"
_PLAINTEXT_EMAIL = "<redacted-email>"
_PLAINTEXT_HOST = "<redacted-host>.local"
_PLAUSIBLE_HOME_USER = re.compile(r"^[A-Za-z0-9._-]+$")


def _redact_windows(match: re.Match[str], text: str) -> str:
    """Before: a Windows user-path match. During: apply its boundary guard.
    After: return the same path with only its user segment replaced.
    """
    candidate = match.group(0)
    if match.start() and (
        text[match.start() - 1].isalnum() or text[match.start() - 1] == "_"
    ):
        return candidate
    marker = "\\users\\"
    marker_start = candidate.lower().find(marker)
    if marker_start < 0:
        return candidate
    return candidate[: marker_start + len(marker)] + _PLAINTEXT_USER


def _redact_home(match: re.Match[str], text: str) -> str:
    """Before: a ``/home/`` match. During: validate user and prefix guards.
    After: return ``/home/user`` or the unchanged candidate.
    """
    candidate = match.group(0)
    user = candidate[len("/home/") :]
    if not _PLAUSIBLE_HOME_USER.fullmatch(user):
        return candidate
    if match.start():
        previous = text[match.start() - 1]
        if previous.isalnum() or previous in "_.:-":
            return candidate
    return _PLAINTEXT_HOME_USER


def _redact_email(match: re.Match[str], text: str) -> str:
    """Before: an email-pattern match. During: reject measured plus/scp FPs.
    After: return the closed email placeholder or the original candidate.
    """
    candidate = match.group(0)
    local_part = candidate.split("@", 1)[0]
    if local_part.endswith("+"):
        return candidate
    if match.end() < len(text) and text[match.end()] == ":":
        return candidate
    return _PLAINTEXT_EMAIL


def _redact_local(match: re.Match[str], text: str) -> str:
    """Before: a ``.local`` hostname match. During: reject code-like suffixes.
    After: return the closed hostname placeholder or the original candidate.
    """
    following = text[match.end() :]
    if following.startswith(("(", "_")) or re.match(r"\s*=", following):
        return match.group(0)
    return _PLAINTEXT_HOST


def _replacement(match: re.Match[str], text: str, pattern_index: int) -> str:
    """Before: one versioned pattern match and its source text.
    During: preserve allowlisted values and dispatch to its class guard.
    After: return the closed placeholder or the original match unchanged.
    """
    candidate = match.group(0)
    if cp._is_pii_placeholder(candidate):
        return candidate
    handlers = (_redact_windows, _redact_home, _redact_email, _redact_local)
    if pattern_index >= len(handlers):
        return candidate
    return handlers[pattern_index](match, text)


def redact_payload_text(text: str) -> str:
    """Redact versioned PII and machine-route patterns from text.

    Before: ``text`` is the original payload string and the source patterns
    live in :mod:`scripts.classify_publication`.
    During: each current pattern is consulted at call time, with its
    allowlist and class-specific guards applied to every match.
    After: a deterministic, idempotent redacted string is returned without
    I/O, network access, environment reads, randomness, or mutation.
    """
    result = text
    for pattern_index, pattern in enumerate(cp.REDACTION_PATTERNS):
        result = pattern.sub(
            lambda match, source=result, index=pattern_index: _replacement(
                match, source, index
            ),
            result,
        )
    return result


def redact_messages(messages: Any) -> Any:
    """Return a recursively redacted copy of JSON-like message structures.

    Before: ``messages`` is a list/dict tree containing message values.
    During: every string value (and string mapping key) is copied through
    :func:`redact_payload_text`; nested containers are rebuilt recursively.
    After: a new structure is returned and the input tree is untouched.
    """
    if isinstance(messages, str):
        return redact_payload_text(messages)
    if isinstance(messages, Mapping):
        return {
            redact_payload_text(key) if isinstance(key, str) else key: redact_messages(
                value
            )
            for key, value in messages.items()
        }
    if isinstance(messages, list):
        return [redact_messages(value) for value in messages]
    if isinstance(messages, tuple):
        return tuple(redact_messages(value) for value in messages)
    return messages
