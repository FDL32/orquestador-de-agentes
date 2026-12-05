"""Tests for the no-redirect transport boundary (WOT-2026-258a)."""

from __future__ import annotations

import ast
import io
import sys
import traceback
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path

import pytest


_MOTOR_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = _MOTOR_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import ensemble_dispatch as ed  # noqa: E402


_REDIRECT_CODES = (301, 302, 303, 307, 308)
_FAKE_KEY = "sk-fake-258a-NOT-REAL"
_EVIL_URL = "https://evil.example.invalid/hook" + chr(63) + "key=" + _FAKE_KEY


class _RedirectProbe:
    """HTTP handler double that exposes redirect-following attempts."""

    def __init__(self, code: int) -> None:
        self.code = code
        self.calls: list[str] = []

    def do_open(self, _http_class, req, **_kwargs):
        url = req.full_url
        self.calls.append(url)
        if "evil.example.invalid" in url:
            raise AssertionError("redirect followed to the second host")
        headers = Message()
        headers["Location"] = _EVIL_URL
        return urllib.error.HTTPError(
            url,
            self.code,
            "redirect",
            headers,
            io.BytesIO(b""),
        )


def _install_redirect_probe(monkeypatch, code: int) -> _RedirectProbe:
    probe = _RedirectProbe(code)
    monkeypatch.setattr(
        urllib.request.HTTPHandler,
        "do_open",
        probe.do_open,
    )
    monkeypatch.setattr(
        urllib.request.HTTPSHandler,
        "do_open",
        probe.do_open,
    )
    return probe


def _invoke(route: str) -> None:
    if route == "_transport_api":
        ed._transport_api(
            {
                "api_key_env": "WOT_258A_KEY",
                "api_base_url": "http://origin.example/v1/chat/completions",
                "model": "fake-model",
            },
            {},
            [{"role": "user", "content": "hello"}],
            timeout=1,
        )
    elif route == "fetch_usage_report":
        ed.fetch_usage_report(
            start_date="2026-12-01",
            end_date="2026-12-02",
            config={
                "ensemble_profiles": {
                    "nan": {
                        "backend": "nan_api",
                        "api_base_url": "http://origin.example/v1/chat/completions",
                    }
                }
            },
            timeout=1,
        )
    elif route == "fetch_provider_models":
        ed.fetch_provider_models(
            "WOT_258A_KEY",
            "http://origin.example/v1/chat/completions",
            timeout=1,
        )
    else:
        ed._transport_anthropic(
            {
                "api_key_env": "WOT_258A_KEY",
                "api_base_url": "https://api.anthropic.com/v1/messages",
                "model": "fake-model",
            },
            {},
            [{"role": "user", "content": "hello"}],
            timeout=1,
        )


@pytest.mark.parametrize(
    "route",
    (
        "_transport_api",
        "fetch_usage_report",
        "fetch_provider_models",
        "_transport_anthropic",
    ),
)
@pytest.mark.parametrize("code", _REDIRECT_CODES)
def test_redirect_is_rejected_for_all_routes_and_codes(monkeypatch, route, code):
    """m-01: every redirect code is rejected before another host is contacted."""
    monkeypatch.setenv("WOT_258A_KEY", _FAKE_KEY)
    monkeypatch.setenv("NAN_API_KEY", _FAKE_KEY)
    probe = _install_redirect_probe(monkeypatch, code)

    # Positive control: a mutant restoring urllib.request.urlopen follows the redirect.
    with pytest.raises(ed.TransportError):
        _invoke(route)
    assert not any("evil.example.invalid" in url for url in probe.calls)


@pytest.mark.parametrize(
    "route",
    (
        "_transport_api",
        "fetch_usage_report",
        "fetch_provider_models",
        "_transport_anthropic",
    ),
)
def test_redirect_error_does_not_leak_key_or_location(monkeypatch, route):
    """m-02: sanitized errors exclude both the key and Location query string."""
    monkeypatch.setenv("WOT_258A_KEY", _FAKE_KEY)
    monkeypatch.setenv("NAN_API_KEY", _FAKE_KEY)
    _install_redirect_probe(monkeypatch, 302)

    # Positive control: a mutant returning the raw HTTPError leaks the Location URL.
    with pytest.raises(ed.TransportError) as caught:
        _invoke(route)
    rendered = str(caught.value) + repr(caught.value.args) + traceback.format_exc()
    assert _FAKE_KEY not in rendered
    assert _EVIL_URL not in rendered


def test_no_direct_urlopen_calls_remain_in_dispatch_module():
    """m-03: AST census protects the single no-redirect transport seam."""
    source = (_SCRIPTS_DIR / "ensemble_dispatch.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    # Positive control: a mutant adding any direct urlopen call makes this census red.
    assert [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "urlopen"
    ] == []
