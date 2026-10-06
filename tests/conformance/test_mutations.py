"""Mutation tests: the suite can fail. Each broken variant is an HTTP proxy in front of a conforming app that
reintroduces one real-world bug, and the check that guards against that bug must fail while the rest of the
suite still runs.
"""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from fastapi import Header

from domain_state.testing.conformance import run_conformance
from domain_state.types import Principal
from tests.conformance.apps import Identities, bearer, estimate_setup, research_setup


class Proxy:
    """An ASGI app forwarding every request to `inner`; subclasses rewrite requests or responses."""

    def __init__(self, inner) -> None:
        self.inner = inner

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        chunks = []
        while True:
            message = await receive()
            chunks.append(message.get("body", b""))
            if not message.get("more_body"):
                break
        headers = {k.decode(): v.decode() for k, v in scope["headers"]}
        headers.pop("content-length", None)
        path = scope["path"] + (("?" + scope["query_string"].decode()) if scope["query_string"] else "")
        body = b"".join(chunks)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.inner), base_url="http://inner") as c:
            resp = await self.handle(c, scope["method"], path, headers, json.loads(body) if body else None)
        out = resp.content
        await send(
            {
                "type": "http.response.start",
                "status": resp.status_code,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(out)).encode())],
            }
        )
        await send({"type": "http.response.body", "body": out})

    async def handle(self, client: httpx.AsyncClient, method: str, path: str, headers: dict, body) -> httpx.Response:
        return await client.request(method, path, headers=headers, json=body)


def as_owner(headers: dict) -> dict:
    return {**headers, "authorization": bearer("t-owner")["Authorization"]}


def aggregate_url(path: str) -> str | None:
    parts = path.split("?")[0].strip("/").split("/")
    return f"/{parts[0]}/{parts[1]}" if len(parts) >= 2 else None


class LastWriterWins(Proxy):
    """Ignores base_version: every mutation is rebased onto the current version before it reaches the API."""

    async def handle(self, client, method, path, headers, body):
        if method != "GET" and isinstance(body, dict) and "base_version" in body:
            url = aggregate_url(path)
            current = await client.get(url, headers=headers) if url else None
            if current is not None and current.is_success:
                body = {**body, "base_version": current.json()["version"]}
        return await super().handle(client, method, path, headers, body)


class EscalatesGuardedWrites(Proxy):
    """Lets any role write a guarded field: a field_not_writable refusal is retried with the owner's token."""

    async def handle(self, client, method, path, headers, body):
        resp = await super().handle(client, method, path, headers, body)
        if resp.status_code == 403 and resp.json()["error"]["code"] == "field_not_writable":
            resp = await super().handle(client, method, path, as_owner(headers), body)
        return resp


class DropsIdempotency(Proxy):
    """Drops op_id replay: every request gets a fresh op_id, so a retry writes again."""

    async def handle(self, client, method, path, headers, body):
        if isinstance(body, dict) and "op_id" in body:
            body = {**body, "op_id": uuid.uuid4().hex}
        return await super().handle(client, method, path, headers, body)


class TrustsBodyActor(Proxy):
    """Takes attribution from the request: a body claiming actor_kind human acts as the owner."""

    async def handle(self, client, method, path, headers, body):
        if isinstance(body, dict) and body.get("actor_kind") == "human":
            body = {
                k: v
                for k, v in body.items()
                if k not in ("actor_kind", "actor_id", "role", "ai_assisted", "actor", "on_behalf_of")
            }
            headers = as_owner(headers)
        return await super().handle(client, method, path, headers, body)


class LeaksOtherScopes(Proxy):
    """No scope check on reads: an other-scope caller reads as if it were the owner."""

    async def handle(self, client, method, path, headers, body):
        if method == "GET" and headers.get("authorization") == "Bearer t-other":
            headers = as_owner(headers)
        return await super().handle(client, method, path, headers, body)


class DropsLastFrame(Proxy):
    """A change feed that loses the newest frame of every delta."""

    async def handle(self, client, method, path, headers, body):
        resp = await super().handle(client, method, path, headers, body)
        if "/changes" in path and resp.is_success and resp.json().get("kind") == "delta":
            data = resp.json()
            data["frames"] = data["frames"][:-1]
            return httpx.Response(resp.status_code, json=data)
        return resp


class AcceptsMissingVersion(Proxy):
    """Treats a missing base_version as "whatever is current" instead of refusing with 428."""

    async def handle(self, client, method, path, headers, body):
        if method == "PATCH" and isinstance(body, dict) and "base_version" not in body:
            current = await client.get(aggregate_url(path), headers=headers)
            if current.is_success:
                body = {**body, "base_version": current.json()["version"]}
        return await super().handle(client, method, path, headers, body)


class AlwaysFullView(Proxy):
    """Never builds a delta: /changes always answers with the full aggregate, as if every frame were compacted."""

    async def handle(self, client, method, path, headers, body):
        if method == "GET" and "/changes" in path:
            resp = await client.get(path.split("/changes")[0], headers=headers)
            if not resp.is_success:
                return resp
            full = resp.json()
            return httpx.Response(
                200,
                json={
                    "kind": "full",
                    "aggregate_id": full["aggregate_id"],
                    "version": full["version"],
                    "reason": "compacted",
                    "aggregate": full["aggregate"],
                },
            )
        return await super().handle(client, method, path, headers, body)


class ReplaysByOpIdAlone(Proxy):
    """Caches results by op_id alone: a reused op_id from another caller, route or body gets the stored result
    instead of idempotency_mismatch."""

    def __init__(self, inner) -> None:
        super().__init__(inner)
        self.cache: dict[str, httpx.Response] = {}

    async def handle(self, client, method, path, headers, body):
        op_id = body.get("op_id") if isinstance(body, dict) else None
        if op_id in self.cache:
            return self.cache[op_id]
        resp = await super().handle(client, method, path, headers, body)
        if op_id and resp.is_success:
            self.cache[op_id] = resp
        return resp


class OtherScopeGets403(Proxy):
    """Tells an authenticated caller who cannot see an aggregate that it exists (403 instead of R23's 404)."""

    async def handle(self, client, method, path, headers, body):
        resp = await super().handle(client, method, path, headers, body)
        if resp.status_code == 404 and headers.get("authorization") == "Bearer t-other":
            return httpx.Response(
                403, json={"error": {"code": "field_not_writable", "message": "exists", "retryable": False}}
            )
        return resp


class CreatesInAnyScope(Proxy):
    """No scope check on create: a caller may create an aggregate in a scope that is not its own."""

    async def handle(self, client, method, path, headers, body):
        if method == "POST" and path.count("/") == 1 and headers.get("authorization") == "Bearer t-other":
            headers = as_owner(headers)
        return await super().handle(client, method, path, headers, body)


MUTANTS = [
    (AlwaysFullView, {"C13"}),
    (ReplaysByOpIdAlone, {"C05", "C09"}),
    (OtherScopeGets403, {"C08"}),
    (CreatesInAnyScope, {"C08"}),
    (LastWriterWins, {"C01", "C10"}),
    (AcceptsMissingVersion, {"C02"}),
    (EscalatesGuardedWrites, {"C03"}),
    (DropsIdempotency, {"C05", "C09"}),
    (TrustsBodyActor, {"C06"}),
    (LeaksOtherScopes, {"C08"}),
    (DropsLastFrame, {"C13"}),
]


@pytest.mark.parametrize("setup", [estimate_setup, research_setup], ids=["estimate", "research"])
@pytest.mark.parametrize(("mutant", "expected"), MUTANTS, ids=[m.__name__ for m, _ in MUTANTS])
async def test_each_broken_variant_fails_the_check_that_guards_it(setup, mutant, expected):
    app, profile = setup()
    report = await run_conformance(mutant(app), profile)
    failed = {r.id for r in report.results if not r.passed and not r.skipped}
    assert expected <= failed, report.to_markdown()


async def test_an_unbroken_proxy_passes_so_the_proxy_itself_is_not_the_failure():
    app, profile = estimate_setup()
    report = await run_conformance(Proxy(app), profile)
    assert all(r.passed or r.skipped for r in report.results), report.to_markdown()


async def test_a_broken_variant_lowers_the_reported_level():
    """Fresh app per run: the rename check re-issues the owner's token, as a real identity rename would."""
    levels = {}
    for wrap in (None, LastWriterWins, EscalatesGuardedWrites):
        app, profile = estimate_setup()
        levels[wrap] = (await run_conformance(wrap(app) if wrap else app, profile)).level
    assert levels == {None: "L3", LastWriterWins: "none", EscalatesGuardedWrites: "L1"}


class TrustsOnBehalfOfHeader(Identities):
    """A host bug no proxy can fake: the credential dependency takes the principal from a request header."""

    async def principal(  # type: ignore[override]
        self, authorization: str | None = Header(None), x_on_behalf_of: str | None = Header(None)
    ) -> Principal:
        principal = await super().principal(authorization)
        return principal.model_copy(update={"on_behalf_of": x_on_behalf_of}) if x_on_behalf_of else principal


@pytest.mark.parametrize("setup", [estimate_setup, research_setup], ids=["estimate", "research"])
async def test_a_host_that_takes_on_behalf_of_from_a_header_fails_attribution(setup):
    """R21/S6: the principal comes from the credential only. A forged header on an otherwise valid request is
    accepted by the router, so C06 must look at that request's frame, not only at a request it refuses."""
    app, profile = setup(identities=TrustsOnBehalfOfHeader())
    report = await run_conformance(app, profile)
    failed = {r.id for r in report.results if not r.passed and not r.skipped}
    assert "C06" in failed, report.to_markdown()


class OnBehalfOfFollowsTheHandle(Identities):
    """A host bug: delegated tokens name the user by a handle that a rename changes, not by the stable id."""

    async def rename(self, actor: str) -> dict[str, str]:
        renamed = await super().rename(actor)
        delegated = self.tokens["t-delegated"]
        self.tokens["t-delegated"] = delegated.model_copy(update={"on_behalf_of": f"{delegated.on_behalf_of}-new"})
        return renamed


async def test_a_host_whose_on_behalf_of_changes_on_rename_fails_identity_rename():
    """Owner decision on #17: conformance test 11 must hold for `on_behalf_of` too, so it writes as a delegated
    agent before and after the rename."""
    app, profile = estimate_setup(identities=OnBehalfOfFollowsTheHandle())
    report = await run_conformance(app, profile)
    failed = {r.id for r in report.results if not r.passed and not r.skipped}
    assert "C11" in failed, report.to_markdown()


async def test_identity_rename_checks_the_delegated_principal_when_the_profile_names_one():
    app, profile = estimate_setup()
    report = await run_conformance(app, profile, checks=["C11"])
    (result,) = report.results
    assert result.passed and "on_behalf_of p-owner" in result.evidence, report.to_markdown()
