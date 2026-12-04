"""The plugin-neutral parts of browser sign-in: the signed cookie, return paths, the same-origin rule and the
access-log redaction. Nothing here names an issuer."""

from __future__ import annotations

import base64
import json
import logging
import time

import jwt
import pytest
from starlette.requests import Request

from agent_kit.signin import (
    CookieInvalidError,
    CookieSigner,
    QueryRedactingFilter,
    origin_allows,
    safe_next,
)

KEY = "k" * 40
OTHER = "o" * 40
ORIGIN = "https://notes.example"


def request(headers: dict[str, str], method: str = "POST") -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "method": method, "path": "/", "headers": raw, "query_string": b""})


def test_a_signed_value_round_trips_and_carries_only_what_it_was_given():
    signer = CookieSigner(KEY)
    value = signer.sign("session", {"user_id": "u-1"}, ttl=60)
    assert signer.verify("session", value)["user_id"] == "u-1"
    claims = jwt.decode(value, options={"verify_signature": False})
    assert set(claims) <= {"user_id", "exp", "iat", "aud"}


def test_a_value_signed_with_another_key_is_refused():
    value = CookieSigner(OTHER).sign("session", {"user_id": "u-1"}, ttl=60)
    with pytest.raises(CookieInvalidError):
        CookieSigner(KEY).verify("session", value)


def test_an_expired_value_is_refused():
    now = [time.time()]
    signer = CookieSigner(KEY, clock=lambda: now[0])
    value = signer.sign("session", {"user_id": "u-1"}, ttl=60)
    now[0] += 61
    with pytest.raises(CookieInvalidError):
        signer.verify("session", value)


def test_a_value_made_for_another_purpose_is_refused():
    signer = CookieSigner(KEY)
    value = signer.sign("state", {"state": "s"}, ttl=60)
    with pytest.raises(CookieInvalidError):
        signer.verify("session", value)


def test_an_unsigned_value_is_refused():
    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    forged = (
        f"{part({'alg': 'none', 'typ': 'JWT'})}.{part({'user_id': 'u-1', 'aud': 'session', 'exp': time.time() + 60})}."
    )
    with pytest.raises(CookieInvalidError):
        CookieSigner(KEY).verify("session", forged)


@pytest.mark.parametrize("junk", ["", "x", "a.b.c", "a" * 5000])
def test_junk_is_refused(junk):
    with pytest.raises(CookieInvalidError):
        CookieSigner(KEY).verify("session", junk)


def test_a_value_without_an_expiry_is_refused():
    value = jwt.encode({"user_id": "u-1", "aud": "session"}, KEY, algorithm="HS256")
    with pytest.raises(CookieInvalidError):
        CookieSigner(KEY).verify("session", value)


def test_a_retired_key_still_verifies_but_never_signs():
    old = CookieSigner(OTHER).sign("session", {"user_id": "u-1"}, ttl=60)
    rotated = CookieSigner(KEY, previous=OTHER)
    assert rotated.verify("session", old)["user_id"] == "u-1"
    fresh = rotated.sign("session", {"user_id": "u-1"}, ttl=60)
    assert CookieSigner(KEY).verify("session", fresh)["user_id"] == "u-1"
    with pytest.raises(CookieInvalidError):
        CookieSigner(OTHER).verify("session", fresh)
    with pytest.raises(CookieInvalidError):
        CookieSigner(KEY).verify("session", old)  # once the old key is dropped, its cookies stop


def test_a_short_key_is_refused_and_the_message_never_holds_it():
    with pytest.raises(ValueError, match="at least") as err:
        CookieSigner("short-secret")
    assert "short-secret" not in str(err.value)


@pytest.mark.parametrize(
    "good",
    ["/", "/#s=abc", "/?as=x#s=abc", "/notes/1", "/a%20b", "/?next=https://elsewhere.example"],
)
def test_a_return_path_on_this_site_is_kept(good):
    assert safe_next(good) == good


@pytest.mark.parametrize(
    "bad",
    [
        "https://evil.example/",
        "http://evil.example",
        "//evil.example",
        "///evil.example",
        "/\\evil.example",
        "\\\\evil.example",
        "\\/evil.example",
        "/%2f/evil.example",
        "/%5cevil.example",
        "javascript:alert(1)",
        "data:text/html,x",
        "evil.example",
        "relative/path",
        "/ok\r\nSet-Cookie: x=1",
        "/ok\nLocation: https://evil.example",
        "/\t/evil.example",
        " //evil.example",
        "/\x00",
        "/" + "a" * 3000,
        "",
        None,
    ],
)
def test_a_return_path_that_could_leave_the_site_becomes_the_front_page(bad):
    assert safe_next(bad) == "/"


@pytest.mark.parametrize(
    ("headers", "allowed"),
    [
        ({"sec-fetch-site": "same-origin", "origin": ORIGIN}, True),
        ({"sec-fetch-site": "same-origin"}, True),
        ({"origin": ORIGIN}, True),
        ({"sec-fetch-site": "cross-site", "origin": "https://evil.example"}, False),
        ({"sec-fetch-site": "cross-site"}, False),
        ({"sec-fetch-site": "same-site", "origin": ORIGIN}, False),
        ({"sec-fetch-site": "none"}, False),
        ({"origin": "https://evil.example"}, False),
        ({"origin": "null"}, False),
        ({"origin": "https://notes.example.evil.example"}, False),
        ({"origin": "http://notes.example"}, False),
        ({"sec-fetch-site": "same-origin", "origin": "https://evil.example"}, False),
        ({}, False),
    ],
)
def test_a_cookie_write_is_allowed_only_from_this_origin(headers, allowed):
    assert origin_allows(request(headers), ORIGIN) is allowed


def test_the_log_filter_hides_the_named_query_values_and_nothing_else():
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", "/auth/datacrew?token=aaa.bbb.ccc&state=zzz&keep=1", "1.1", 303), None,
    )  # fmt: skip
    assert QueryRedactingFilter(("token", "state")).filter(record) is True
    text = record.getMessage()
    assert "aaa" not in text and "zzz" not in text
    assert "token=" in text and "keep=1" in text
