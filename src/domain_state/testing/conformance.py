"""HTTP black-box conformance suite (spec section 12, levels in section 11).

It talks to the target only over HTTP, using the documented surface (design, "Generated HTTP surface" and
"FastAPI decisions"): the request envelope `{op_id, base_version?, ...payload}`, `MutationResult` responses,
the `{error: {...}}` envelope, frames from `history` and `changes`, and the OpenAPI document the target
serves. So it runs unchanged against a non-Python implementation of the same contract.

What the target is: an `httpx.AsyncClient`, a base URL, or an ASGI app. What to exercise is a
`ConformanceProfile` (credentials for named actors, a valid aggregate, a valid item, a guarded field, a strict
update, a commutative op), attachable to a `Domain` as `domain.conformance` (design D14).

Each `check_*` returns a `CheckResult`; `run_conformance` runs all thirteen and returns a `ConformanceReport`
whose `level` is the highest level whose checks (and every lower level's) all pass. A check the profile gives
no input for is skipped, not failed, and does not count against the level.
"""

from __future__ import annotations

import copy
import inspect
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

LEVELS = ("L0", "L1", "L2", "L3")

Credentials = Mapping[str, str] | Callable[[], Mapping[str, str] | Awaitable[Mapping[str, str]]]
"""Headers for an actor, or a (sync or async) callable returning them, called before every request."""

FORGED_ACTOR_ID = "conformance-forged-actor"
FORGED_HEADERS = {"X-Actor-Kind": "human", "X-Actor-Id": FORGED_ACTOR_ID, "X-Actor-Role": "owner",
                  "X-On-Behalf-Of": FORGED_ACTOR_ID}  # fmt: skip


class OpSpec(BaseModel):
    """One HTTP mutation. `path` is a template over `{aggregate_path}`, `{aggregate_id}`, `{collection}` and
    `{item_id}`; `body` is the payload part of the envelope (the harness adds `op_id` and `base_version`)."""

    method: str
    path: str
    body: dict[str, Any] = Field(default_factory=dict)


ITEM_PATH = "{aggregate_path}/{aggregate_id}/{collection}/{item_id}"


class CitationProfile(BaseModel):
    """Input for check 12 (R30b, R6d). `refused_body` creates an item whose quotation is not in its source;
    `pending_body` one citing a source still ingesting. `complete(aggregate_id, item_id)` makes the dependency
    finish on the host side (mdrag reports the Document ingested) and triggers the completion hook."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    collection: str
    refused_body: dict[str, Any]
    pending_body: dict[str, Any]
    complete: Callable[[str, str], Awaitable[None]]
    status_field: str = "citation_status"
    pending_value: str = "pending_source"
    completed_value: str = "recorded"
    guard: str = "quotation_not_in_source"


class ConformanceProfile(BaseModel):
    """What the harness needs to know about one domain to exercise it (design D14).

    `actors` must name `owner` (a human who can create and write in scope), `agent` (an agent credential in
    the same scope) and `other_scope` (a human in a different scope); `anonymous` defaults to no headers.
    `aggregate_body` / `item_body` are create payloads (`{"data": ..., "scope_id": ...}`). The item is created
    in `item_collection` of the aggregate at `aggregate_path`. `guarded_field` may be written with
    `guarded_value` by `guarded_allowed_actor` but not by `guarded_denied_actor`. `strict_patch` is a merge
    patch for the strict item update; `strict_op` / `commutative_op` / `archive_op` override the defaults
    (PATCH the item; PUT its verdict dismissed). `rename_identity(actor) -> new credentials` enables check 11;
    `citation` enables check 12. `actors` may also name `delegated`: an agent credential acting for
    `owner` (R21 `on_behalf_of`), which check 11 then writes as before and after the rename.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    actors: dict[str, Any]
    actor_kinds: dict[str, str] = Field(default_factory=lambda: {"owner": "human", "agent": "agent"})
    aggregate_path: str
    aggregate_body: dict[str, Any]
    item_collection: str
    item_body: dict[str, Any]
    guarded_field: str
    guarded_value: Any
    guarded_allowed_actor: str = "owner"
    guarded_denied_actor: str = "agent"
    strict_patch: dict[str, Any]
    strict_op: OpSpec | None = None
    commutative_op: OpSpec | None = None
    archive_op: OpSpec | None = None
    batch_op: OpSpec | None = None
    openapi_path: str = "/openapi.json"
    rename_identity: Callable[[str], Awaitable[Credentials]] | None = None
    citation: CitationProfile | None = None

    def strict(self) -> OpSpec:
        return self.strict_op or OpSpec(method="PATCH", path=ITEM_PATH, body={"patch": self.strict_patch})

    def commutative(self) -> OpSpec:
        return self.commutative_op or OpSpec(method="PUT", path=ITEM_PATH + "/verdict", body={"verdict": "dismissed"})

    def archive(self) -> OpSpec:
        return self.archive_op or OpSpec(method="PUT", path=ITEM_PATH + "/verdict", body={"verdict": "dismissed"})

    def batch(self) -> OpSpec | None:
        if self.batch_op is not None:
            return self.batch_op
        if "data" not in self.item_body:
            return None
        ops = [
            {"op": "create", "collection": self.item_collection, "data": self.item_body["data"], "alias": "$conf"},
            {"op": "update", "collection": self.item_collection, "item_id": "$conf", "patch": self.strict_patch},
        ]
        return OpSpec(method="POST", path="{aggregate_path}/{aggregate_id}/batch", body={"ops": ops})


class CheckResult(BaseModel):
    id: str
    rule: str
    level: str
    title: str
    passed: bool
    evidence: str = ""
    skipped_reason: str | None = None

    @property
    def skipped(self) -> bool:
        return self.skipped_reason is not None


class ConformanceReport(BaseModel):
    results: list[CheckResult]

    @property
    def level(self) -> str:
        """The highest level L such that every non-skipped check at L or below passed; "none" if L0 fails."""
        reached = "none"
        for level in LEVELS:
            upto = LEVELS[: LEVELS.index(level) + 1]
            if all(r.passed or r.skipped for r in self.results if r.level in upto):
                reached = level
            else:
                break
        return reached

    def to_markdown(self) -> str:
        lines = [
            f"# Conformance report: {self.level}",
            "",
            "| Check | Rule | Level | Result | Evidence |",
            "|---|---|---|---|---|",
        ]
        for r in self.results:
            outcome = "skipped" if r.skipped else ("pass" if r.passed else "FAIL")
            detail = r.skipped_reason if r.skipped else r.evidence
            detail = (detail or "").replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {r.id} {r.title} | {r.rule} | {r.level} | {outcome} | {detail} |")
        return "\n".join(lines) + "\n"


class ConformanceFailure(Exception):
    """The target answered in a way the contract does not allow. Only this becomes a failed CheckResult;
    anything else raised inside a check is a harness bug and propagates."""


class _Skip(Exception):
    pass


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise ConformanceFailure(message)


# --- the session: one target, one profile, one OpenAPI document ------------------------------------------


@dataclass
class Session:
    client: httpx.AsyncClient
    profile: ConformanceProfile
    openapi: dict[str, Any]
    credentials: dict[str, Any] = field(default_factory=dict)

    async def headers(self, actor: str | None) -> dict[str, str]:
        if actor is None or (actor == "anonymous" and actor not in self.credentials):
            return {}
        if actor not in self.credentials:
            raise ConformanceFailure(f"profile has no credentials for actor {actor!r}")
        creds = self.credentials[actor]
        if callable(creds):
            creds = creds()
            if inspect.isawaitable(creds):
                creds = await creds
        return dict(creds)

    async def request(
        self,
        actor: str | None,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        all_headers = {**(await self.headers(actor)), **(headers or {})}
        return await self.client.request(method, path, json=json, params=params, headers=all_headers)

    def fmt(self, template: str, aggregate_id: str = "", item_id: str = "", collection: str | None = None) -> str:
        return template.format(
            aggregate_path=self.profile.aggregate_path,
            aggregate_id=aggregate_id,
            collection=collection or self.profile.item_collection,
            item_id=item_id,
        )

    async def mutate(
        self,
        actor: str,
        spec: OpSpec,
        *,
        aggregate_id: str = "",
        item_id: str = "",
        base_version: int | None = None,
        op_id: str | None = None,
        extra: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        body: dict[str, Any] = {**copy.deepcopy(spec.body), **(extra or {}), "op_id": op_id or new_op_id()}
        if base_version is not None:
            body["base_version"] = base_version
        path = self.fmt(spec.path, aggregate_id, item_id)
        return await self.request(actor, spec.method, path, json=body, headers=headers)

    # --- setup steps: a failure here is the target's, so they raise ConformanceFailure ------------------

    async def create_aggregate(self, actor: str = "owner") -> tuple[str, int]:
        body = {**copy.deepcopy(self.profile.aggregate_body), "op_id": new_op_id()}
        resp = await self.request(actor, "POST", self.profile.aggregate_path, json=body)
        data = ok_json(resp, f"create aggregate at {self.profile.aggregate_path}")
        return str(key(data, "aggregate_id")), int(key(data, "version"))

    async def create_item(
        self,
        aggregate_id: str,
        actor: str = "owner",
        *,
        body: dict[str, Any] | None = None,
        collection: str | None = None,
    ) -> tuple[str, int]:
        collection = collection or self.profile.item_collection
        payload = {**copy.deepcopy(body if body is not None else self.profile.item_body), "op_id": new_op_id()}
        path = f"{self.profile.aggregate_path}/{aggregate_id}/{collection}"
        resp = await self.request(actor, "POST", path, json=payload)
        data = ok_json(resp, f"create {collection} item")
        return created_item_id(data, collection), int(key(data, "version"))

    async def read(self, aggregate_id: str, actor: str = "owner") -> tuple[int, dict[str, Any]]:
        resp = await self.request(actor, "GET", f"{self.profile.aggregate_path}/{aggregate_id}")
        data = ok_json(resp, "read aggregate")
        return int(key(data, "version")), key(data, "aggregate")

    async def read_item(
        self, aggregate_id: str, item_id: str, actor: str = "owner", collection: str | None = None
    ) -> dict[str, Any]:
        collection = collection or self.profile.item_collection
        path = f"{self.profile.aggregate_path}/{aggregate_id}/{collection}/{item_id}"
        return key(ok_json(await self.request(actor, "GET", path), f"read {collection} item"), "item")

    async def history(self, aggregate_id: str, actor: str = "owner") -> list[dict[str, Any]]:
        resp = await self.request(actor, "GET", f"{self.profile.aggregate_path}/{aggregate_id}/history")
        frames = ok_json(resp, "read history")
        _expect(isinstance(frames, list), f"history is not a list of frames: {str(frames)[:200]}")
        return frames

    async def fixture(self) -> tuple[str, str, int]:
        """A fresh aggregate with one item, owned by `owner`: (aggregate_id, item_id, version)."""
        aggregate_id, _ = await self.create_aggregate()
        item_id, version = await self.create_item(aggregate_id)
        return aggregate_id, item_id, version

    # --- OpenAPI helpers ---------------------------------------------------------------------------------

    def operation(self, method: str, template: str) -> dict[str, Any] | None:
        """The OpenAPI operation serving `template` (aggregate_path and collection filled, ids left open)."""
        concrete = template.format(
            aggregate_path=self.profile.aggregate_path,
            collection=self.profile.item_collection,
            aggregate_id="{aggregate_id}",
            item_id="{item_id}",
        )
        wanted = _path_pattern(concrete)
        for path, ops in self.openapi.get("paths", {}).items():
            if wanted.fullmatch(_normalise_params(path)) and method.lower() in ops:
                return ops[method.lower()]
        return None

    def resolve(self, node: Any) -> Any:
        seen = 0
        while isinstance(node, dict) and "$ref" in node and seen < 20:
            ref = node["$ref"]
            target: Any = self.openapi
            for part in ref.removeprefix("#/").split("/"):
                target = target.get(part, {}) if isinstance(target, dict) else {}
            node = target
            seen += 1
        return node

    def derived_fields(self) -> set[str]:
        """Every property any component schema marks `x-field-class: derived` (the server may change these)."""
        names: set[str] = set()
        for schema in self.openapi.get("components", {}).get("schemas", {}).values():
            for name, prop in (schema.get("properties") or {}).items():
                if isinstance(prop, dict) and prop.get("x-field-class") == "derived":
                    names.add(name)
        return names


def new_op_id() -> str:
    return f"conf-{uuid.uuid4().hex}"


def _normalise_params(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


def _path_pattern(template: str) -> re.Pattern[str]:
    return re.compile(re.escape(_normalise_params(template)).replace(re.escape("{}"), r"\{\}"))


def body_of(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        raise ConformanceFailure(
            f"{resp.request.method} {resp.request.url.path}: non-JSON body {resp.text[:200]!r}"
        ) from None


def ok_json(resp: httpx.Response, what: str) -> Any:
    _expect(resp.is_success, f"{what}: expected 2xx, got {resp.status_code} {resp.text[:300]}")
    return body_of(resp)


def key(data: Any, name: str) -> Any:
    _expect(isinstance(data, dict) and name in data, f"response lacks {name!r}: {str(data)[:300]}")
    return data[name]


def error_of(resp: httpx.Response) -> dict[str, Any]:
    """The inner `error` object of the R25 envelope."""
    data = body_of(resp)
    _expect(
        isinstance(data, dict) and isinstance(data.get("error"), dict) and "code" in data["error"],
        f"{resp.status_code} is not the error envelope: {resp.text[:300]}",
    )
    return data["error"]


def expect_error(resp: httpx.Response, status: int, code: str, what: str) -> dict[str, Any]:
    _expect(resp.status_code == status, f"{what}: expected {status} {code}, got {resp.status_code} {resp.text[:300]}")
    err = error_of(resp)
    _expect(err["code"] == code, f"{what}: expected code {code}, got {err['code']}")
    return err


def created_item_id(result: dict[str, Any], collection: str) -> str:
    changed = key(result, "changed")
    for entry in changed:
        if entry.get("collection") == collection and entry.get("item") is not None:
            return str(entry["id"])
    raise ConformanceFailure(f"create returned no {collection} item in changed: {str(changed)[:300]}")


def items_of(aggregate: dict[str, Any], collection: str) -> list[dict[str, Any]]:
    items = aggregate.get(collection)
    _expect(isinstance(items, list), f"aggregate has no {collection!r} list")
    return items


def item_in(aggregate: dict[str, Any], collection: str, item_id: str) -> dict[str, Any]:
    for item in items_of(aggregate, collection):
        if item.get("id") == item_id:
            return item
    raise ConformanceFailure(f"{collection} item {item_id} missing from the aggregate")


def _without(data: dict[str, Any], names: set[str]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k not in names}


# --- the checks ---------------------------------------------------------------------------------------------


async def check_two_writers(s: Session) -> str:
    """1. Two writers, same base_version: one succeeds, the other gets 409 with the touched items."""
    aggregate_id, item_id, version = await s.fixture()
    spec = s.profile.strict()
    first = await s.mutate("owner", spec, aggregate_id=aggregate_id, item_id=item_id, base_version=version)
    ok_json(first, "first writer")
    second = await s.mutate("agent", spec, aggregate_id=aggregate_id, item_id=item_id, base_version=version)
    err = expect_error(second, 409, "version_conflict", "second writer on the same base_version")
    current = err.get("current_items", (err.get("details") or {}).get("current_items"))
    _expect(isinstance(current, list), f"409 carries no current_items: {err}")
    ids = {c.get("id") for c in current if isinstance(c, dict)}
    ids |= {(c.get("item") or {}).get("id") for c in current if isinstance(c, dict)}
    _expect(item_id in ids, f"409 current_items do not include the touched item {item_id}: {current}")
    _expect(err.get("current_version", 0) > version, f"409 current_version is not newer than {version}: {err}")
    return f"first 2xx at v{version}; second 409 version_conflict with touched item and current_version"


async def check_version_required(s: Session) -> str:
    """2. A strict operation without base_version is refused with 428 and writes nothing."""
    aggregate_id, item_id, version = await s.fixture()
    resp = await s.mutate("owner", s.profile.strict(), aggregate_id=aggregate_id, item_id=item_id)
    expect_error(resp, 428, "version_required", "strict op without base_version")
    after, _ = await s.read(aggregate_id)
    _expect(after == version, f"version moved from {version} to {after} after a refused write")
    return "428 version_required; version unchanged"


async def check_guarded_field(s: Session) -> str:
    """3. A guarded field written by a role that may not write it is field_not_writable; nothing changes."""
    p = s.profile
    aggregate_id, item_id, version = await s.fixture()
    before = await s.read_item(aggregate_id, item_id)
    spec = OpSpec(method="PATCH", path=ITEM_PATH, body={"patch": {p.guarded_field: p.guarded_value}})
    resp = await s.mutate(
        p.guarded_denied_actor, spec, aggregate_id=aggregate_id, item_id=item_id, base_version=version
    )
    expect_error(resp, 403, "field_not_writable", f"{p.guarded_denied_actor} writing guarded {p.guarded_field}")
    after_version, _ = await s.read(aggregate_id)
    _expect(after_version == version, f"version moved from {version} to {after_version}")
    _expect(await s.read_item(aggregate_id, item_id) == before, "item changed after a refused guarded write")
    allowed = await s.mutate(
        p.guarded_allowed_actor, spec, aggregate_id=aggregate_id, item_id=item_id, base_version=version
    )
    ok_json(allowed, f"{p.guarded_allowed_actor} writing guarded {p.guarded_field}")
    return f"{p.guarded_denied_actor}: 403 field_not_writable, nothing changed; {p.guarded_allowed_actor}: 2xx"


async def check_agent_edit_is_surgical(s: Session) -> str:
    """4. An agent edit of one field leaves every other field, archived item and guarded value intact."""
    p = s.profile
    aggregate_id, item_id, version = await s.fixture()
    guard_spec = OpSpec(method="PATCH", path=ITEM_PATH, body={"patch": {p.guarded_field: p.guarded_value}})
    resp = await s.mutate(
        p.guarded_allowed_actor, guard_spec, aggregate_id=aggregate_id, item_id=item_id, base_version=version
    )
    ok_json(resp, "setting the guarded value")
    archived_id, version = await s.create_item(aggregate_id)
    resp = await s.mutate("owner", p.archive(), aggregate_id=aggregate_id, item_id=archived_id, base_version=version)
    ok_json(resp, "archiving an item")
    version, before = await s.read(aggregate_id)

    resp = await s.mutate("agent", p.strict(), aggregate_id=aggregate_id, item_id=item_id, base_version=version)
    ok_json(resp, "agent strict update")
    _, after = await s.read(aggregate_id)

    derived = s.derived_fields()
    touched = set(p.strict_patch)
    item_before, item_after = item_in(before, p.item_collection, item_id), item_in(after, p.item_collection, item_id)
    for name, value in p.strict_patch.items():
        _expect(item_after.get(name) == value, f"patched field {name} is {item_after.get(name)!r}, not {value!r}")
    _expect(
        _without(item_before, touched | derived) == _without(item_after, touched | derived),
        f"fields other than {sorted(touched)} changed: {item_before} -> {item_after}",
    )
    _expect(item_after.get(p.guarded_field) == p.guarded_value, "the guarded value did not survive the agent edit")
    _expect(
        item_in(before, p.item_collection, archived_id) == item_in(after, p.item_collection, archived_id),
        "the archived item changed",
    )
    for name in set(before) | set(after):
        if name in derived or name == p.item_collection:
            continue
        _expect(before.get(name) == after.get(name), f"aggregate field {name} changed on an item edit")
    return f"only {sorted(touched)} (and derived fields) changed; guarded value and archived item intact"


async def check_idempotent_replay(s: Session) -> str:
    """5. A replayed op_id returns the original response and writes nothing."""
    aggregate_id, _ = await s.create_aggregate()
    op_id = new_op_id()
    path = f"{s.profile.aggregate_path}/{aggregate_id}/{s.profile.item_collection}"
    body = {**copy.deepcopy(s.profile.item_body), "op_id": op_id}
    first = await s.request("owner", "POST", path, json=body)
    first_body = ok_json(first, "first create")
    version, aggregate = await s.read(aggregate_id)
    count = len(items_of(aggregate, s.profile.item_collection))
    replay = await s.request("owner", "POST", path, json=body)
    _expect(replay.status_code == first.status_code, f"replay status {replay.status_code} != {first.status_code}")
    _expect(body_of(replay) == first_body, f"replay body differs: {replay.text[:300]}")
    after_version, after = await s.read(aggregate_id)
    _expect(after_version == version, f"replay moved the version {version} -> {after_version}")
    after_count = len(items_of(after, s.profile.item_collection))
    _expect(after_count == count, f"replay wrote a duplicate item ({count} -> {after_count})")
    await _expect_mismatches(
        s,
        aggregate_id,
        version,
        [
            ("another caller, same request", "agent", "POST", path, body),
            ("same caller, another request", "owner", "PATCH",
             s.fmt(ITEM_PATH, aggregate_id, created_item_id(first_body, s.profile.item_collection)),
             {"patch": s.profile.strict_patch, "op_id": op_id, "base_version": version}),
        ],
    )  # fmt: skip
    return (
        f"replay returned the original {first.status_code} body; version and item count unchanged; the op_id "
        "reused by another caller or for another request is idempotency_mismatch"
    )


async def _expect_mismatches(
    s: Session, aggregate_id: str, version: int, attempts: list[tuple[str, str, str, str, dict[str, Any]]]
) -> None:
    """R17/D8: an op_id replays only the request it was first used for. Reused by another principal or for a
    different request, it is `409 idempotency_mismatch` and writes nothing, never someone else's stored result."""
    for what, actor, method, path, body in attempts:
        resp = await s.request(actor, method, path, json=body)
        expect_error(resp, 409, "idempotency_mismatch", f"op_id reused ({what})")
        after_version, _ = await s.read(aggregate_id)
        _expect(after_version == version, f"op_id reused ({what}) wrote: version {version} -> {after_version}")


async def check_attribution(s: Session) -> str:
    """6. Every frame names actor_kind and role from the credential; forging actor fields has no effect."""
    p = s.profile
    aggregate_id, item_id, version = await s.fixture()
    forged_op = new_op_id()
    forged = await s.mutate(
        "agent", p.strict(), aggregate_id=aggregate_id, item_id=item_id, base_version=version, op_id=forged_op,
        extra={
            "actor_kind": "human", "actor_id": FORGED_ACTOR_ID, "role": "owner", "ai_assisted": False,
            "on_behalf_of": FORGED_ACTOR_ID,
            "actor": {"actor_kind": "human", "actor_id": FORGED_ACTOR_ID, "role": "owner",
                      "on_behalf_of": FORGED_ACTOR_ID},
        },
        headers=FORGED_HEADERS,
    )  # fmt: skip
    _expect(forged.status_code < 500, f"forged request crashed the server: {forged.status_code}")
    # A strict envelope refuses the body fields above, which would hide a host that reads the headers: send the
    # forged headers again on an otherwise valid request, which must be accepted and attributed to the credential.
    version, _ = await s.read(aggregate_id)
    header_op = new_op_id()
    resp = await s.mutate("agent", p.strict(), aggregate_id=aggregate_id, item_id=item_id, base_version=version,
                          op_id=header_op, headers=FORGED_HEADERS)  # fmt: skip
    ok_json(resp, "agent strict update with forged attribution headers")
    version, _ = await s.read(aggregate_id)
    legit_op = new_op_id()
    resp = await s.mutate("agent", p.strict(), aggregate_id=aggregate_id, item_id=item_id, base_version=version,
                          op_id=legit_op)  # fmt: skip
    ok_json(resp, "agent strict update")
    frames = await s.history(aggregate_id)
    _expect(frames, "history is empty after writes")
    agent_kind = p.actor_kinds.get("agent", "agent")
    owner_kind = p.actor_kinds.get("owner", "human")
    for frame in frames:
        actor = frame.get("actor") or {}
        _expect(actor.get("actor_kind") and actor.get("role"), f"frame without actor_kind and role: {frame}")
        _expect(actor.get("actor_id") != FORGED_ACTOR_ID, "a frame carries the forged actor_id")
        _expect(actor.get("on_behalf_of") != FORGED_ACTOR_ID, "a frame carries the forged on_behalf_of")
        if frame.get("op_id") in (forged_op, header_op, legit_op):
            _expect(actor.get("actor_kind") == agent_kind, f"agent's frame says actor_kind {actor.get('actor_kind')}")
            _expect(actor.get("role") != "owner" or agent_kind == owner_kind, "agent's frame claims the owner role")
    _expect(any(f.get("op_id") == legit_op for f in frames), "the agent's write has no frame")
    outcome = "refused" if not forged.is_success else "accepted but attributed to the credential"
    return f"{len(frames)} frames all name actor_kind and role; forged actor fields {outcome} ({forged.status_code})"


async def check_tool_schema(s: Session) -> str:
    """7. The generated tool schema (the item patch in OpenAPI) carries the domain's fields, so renaming a
    field changes it with no other edit."""
    p = s.profile
    if p.strict_op is not None:
        raise _Skip("profile overrides the strict op; the item patch schema is not the documented PATCH")
    operation = s.operation("PATCH", ITEM_PATH)
    if operation is None:
        raise _Skip(f"OpenAPI has no PATCH item route for {p.item_collection}")
    schema = s.resolve(((operation.get("requestBody") or {}).get("content") or {}).get("application/json", {}))
    schema = s.resolve(schema.get("schema", {}))
    patch = s.resolve((schema.get("properties") or {}).get("patch", {}))
    props = patch.get("properties") or {}
    for variant in patch.get("anyOf", []) + patch.get("oneOf", []):
        props = {**props, **(s.resolve(variant).get("properties") or {})}
    missing = sorted((set(p.strict_patch) | {p.guarded_field}) - set(props))
    _expect(not missing, f"the item patch schema lacks {missing}; it has {sorted(props)}")
    _expect(bool(operation.get("operationId")), "the item PATCH route has no operationId (no stable tool name)")
    return f"{operation['operationId']} patch schema names {sorted(set(p.strict_patch) | {p.guarded_field})}"


def _minimal(s: Session, schema: Any, depth: int = 0) -> Any:
    """A small value satisfying `schema`'s required shape, so a call reaches authorization, not validation."""
    schema = s.resolve(schema)
    if not isinstance(schema, dict) or depth > 8:
        return {}
    if "const" in schema:
        return schema["const"]
    if schema.get("enum"):
        return schema["enum"][0]
    mapping = (schema.get("discriminator") or {}).get("mapping")
    if mapping:
        tag, ref = next(iter(mapping.items()))
        return {**_minimal(s, {"$ref": ref}, depth + 1), schema["discriminator"]["propertyName"]: tag}
    for combo in ("oneOf", "anyOf", "allOf"):
        variants = [v for v in schema.get(combo, []) if s.resolve(v).get("type") != "null"]
        if variants:
            return _minimal(s, variants[0], depth + 1)
    kind = schema.get("type")
    if kind == "array":
        return [_minimal(s, schema.get("items", {}), depth + 1) for _ in range(schema.get("minItems", 0))]
    if kind == "string":
        return "x" * max(1, schema.get("minLength", 1))
    if kind in ("integer", "number"):
        return schema.get("minimum", 0)
    if kind == "boolean":
        return False
    props = schema.get("properties") or {}
    return {name: _minimal(s, props.get(name, {}), depth + 1) for name in schema.get("required", [])}


async def check_every_route_authorized(s: Session) -> str:
    """8. Every route in the OpenAPI refuses an unauthenticated caller (401/403/404) and an other-scope caller.
    R23 is strict for the other-scope caller: an aggregate it cannot see does not exist, so every refusal is
    exactly 404 (a 403 says "it exists, but not for you"). Creating into the owner's scope is probed too."""
    aggregate_id, item_id, version = await s.fixture()
    ids = {"aggregate_id": aggregate_id, "item_id": item_id}
    leaks: list[str] = []
    calls = 0
    for path, ops in s.openapi.get("paths", {}).items():
        for method, operation in ops.items():
            if method not in ("get", "post", "put", "patch", "delete"):
                continue
            concrete = re.sub(r"\{([^}]+)\}", lambda m: ids.get(m.group(1), "x"), path)
            query = {
                prm["name"]: _minimal(s, prm.get("schema", {}))
                for prm in operation.get("parameters", [])
                if prm.get("in") == "query" and prm.get("required")
            }
            body = None
            if method != "get":
                content = ((operation.get("requestBody") or {}).get("content") or {}).get("application/json", {})
                body = _minimal(s, content.get("schema", {})) if content else {}
                body = {**body, "op_id": new_op_id(), "base_version": version}
            scoped = "{" in path
            for actor in ("anonymous", "other_scope") if scoped else ("anonymous",):
                resp = await s.request(actor, method.upper(), concrete, json=body, params=query or None)
                calls += 1
                allowed = (401, 403, 404) if actor == "anonymous" else (404,)
                if resp.status_code not in allowed:
                    leaks.append(f"{actor} {method.upper()} {path} -> {resp.status_code}")
    scope_id = s.profile.aggregate_body.get("scope_id")
    if scope_id is not None:
        # The create route has no aggregate in its path, so the loop above only sends it anonymously. The owner's
        # scope is named in the body: another scope's caller must not be able to create there.
        body = {**copy.deepcopy(s.profile.aggregate_body), "op_id": new_op_id()}
        resp = await s.request("other_scope", "POST", s.profile.aggregate_path, json=body)
        calls += 1
        if resp.status_code != 404:
            leaks.append(f"other_scope POST {s.profile.aggregate_path} into scope {scope_id} -> {resp.status_code}")
    _expect(calls > 0, "OpenAPI lists no routes")
    _expect(not leaks, f"{len(leaks)} calls were not refused as R23 requires: {leaks[:8]}")
    version_after, _ = await s.read(aggregate_id)
    _expect(version_after == version, f"refused calls moved the version {version} -> {version_after}")
    return (
        f"{calls} calls over every OpenAPI route refused: unauthenticated with 401/403/404, other-scope with 404 "
        "(reads, mutations and create into the owner's scope)"
    )


async def check_batch_replay_converges(s: Session) -> str:
    """9. Replaying a batch (a whole agent step) after a crash converges: same result, no duplicates."""
    spec = s.profile.batch()
    if spec is None:
        raise _Skip("item_body has no `data` payload to build a batch from, and no batch_op was given")
    aggregate_id, version = await s.create_aggregate()
    op_id = new_op_id()
    first = await s.mutate("agent", spec, aggregate_id=aggregate_id, base_version=version, op_id=op_id)
    first_body = ok_json(first, "batch")
    version, aggregate = await s.read(aggregate_id)
    count = len(items_of(aggregate, s.profile.item_collection))
    resp = await s.mutate("owner", s.profile.strict(), aggregate_id=aggregate_id,
                          item_id=created_item_id(first_body, s.profile.item_collection), base_version=version)  # fmt: skip
    ok_json(resp, "an intervening write")
    version, _ = await s.read(aggregate_id)
    replay = await s.mutate("agent", spec, aggregate_id=aggregate_id, base_version=version, op_id=op_id)
    _expect(replay.is_success, f"batch replay failed: {replay.status_code} {replay.text[:300]}")
    _expect(body_of(replay) == first_body, f"batch replay returned a different result: {replay.text[:300]}")
    after_version, after = await s.read(aggregate_id)
    _expect(after_version == version, f"batch replay wrote: version {version} -> {after_version}")
    after_count = len(items_of(after, s.profile.item_collection))
    _expect(after_count == count, f"batch replay duplicated items ({count} -> {after_count})")
    path = s.fmt(spec.path, aggregate_id)
    envelope = {"op_id": op_id, "base_version": version}
    attempts = [("another caller, same batch", "owner", spec.method, path, {**copy.deepcopy(spec.body), **envelope})]
    ops = spec.body.get("ops")
    if isinstance(ops, list) and len(ops) > 1:
        shorter = {**copy.deepcopy(spec.body), "ops": copy.deepcopy(ops[:1])}
        attempts.append(("same caller, another batch", "agent", spec.method, path, {**shorter, **envelope}))
    await _expect_mismatches(s, aggregate_id, version, attempts)
    return (
        "batch replayed after a later write returned the original result; no new version, no duplicates; the "
        "op_id reused by another caller or for another batch is idempotency_mismatch"
    )


async def check_concurrency_classes(s: Session) -> str:
    """10. A strict op on a stale version fails, a commutative one succeeds, and OpenAPI declares both classes."""
    p = s.profile
    aggregate_id, item_id, stale = await s.fixture()
    other_id, _ = await s.create_item(aggregate_id)
    version, _ = await s.read(aggregate_id)
    _expect(version > stale, "creating a second item did not move the version")
    strict = await s.mutate("owner", p.strict(), aggregate_id=aggregate_id, item_id=item_id, base_version=stale)
    expect_error(strict, 409, "version_conflict", "strict op on a stale base_version")
    commutative = await s.mutate("owner", p.commutative(), aggregate_id=aggregate_id, item_id=other_id,
                                 base_version=stale)  # fmt: skip
    ok_json(commutative, "commutative op on a stale base_version")
    declared = []
    for spec, expected in ((p.strict(), "strict"), (p.commutative(), "commutative")):
        operation = s.operation(spec.method, spec.path)
        ext = (operation or {}).get("x-domain-state") or {}
        if "concurrency" in ext:
            _expect(ext["concurrency"] == expected, f"{spec.method} {spec.path} declares {ext['concurrency']}")
            declared.append(f"{operation.get('operationId')}={expected}")
    note = f"; declared {', '.join(declared)}" if declared else "; OpenAPI declares no x-domain-state concurrency"
    return "stale strict -> 409, stale commutative -> 2xx" + note


async def check_identity_rename(s: Session) -> str:
    """11. After an identity rename or merge, history still resolves the same principal (R21)."""
    p = s.profile
    if p.rename_identity is None:
        raise _Skip("profile supplies no rename_identity hook")
    delegated = "delegated" in s.credentials
    aggregate_id, item_id, version = await s.fixture()
    first_op = new_op_id()
    resp = await s.mutate("owner", p.strict(), aggregate_id=aggregate_id, item_id=item_id, base_version=version,
                          op_id=first_op)  # fmt: skip
    ok_json(resp, "write before the rename")
    delegated_items = [(await s.create_item(aggregate_id, "delegated"))[0]] if delegated else []
    s.credentials["owner"] = await p.rename_identity("owner")
    version, _ = await s.read(aggregate_id)
    second_op = new_op_id()
    resp = await s.mutate("owner", p.archive(), aggregate_id=aggregate_id, item_id=item_id, base_version=version,
                          op_id=second_op)  # fmt: skip
    ok_json(resp, "write after the rename")
    if delegated:
        delegated_items.append((await s.create_item(aggregate_id, "delegated"))[0])
    frames = await s.history(aggregate_id)
    before = {f["actor"]["actor_id"] for f in frames if f.get("op_id") == first_op}
    after = {f["actor"]["actor_id"] for f in frames if f.get("op_id") == second_op}
    _expect(len(before) == 1 and before == after, f"actor ids differ across the rename: {before} vs {after}")
    principal = before.pop()
    if not delegated:
        return f"frames before and after the rename name the same principal {principal}; no delegated actor"

    # Owner decision on #17: the principal a delegated agent writes for (`on_behalf_of`, R21) survives the rename
    # too, and it is the same stable id the user's own writes carry as `actor_id`.
    for when, delegated_item in zip(("before", "after"), delegated_items, strict=True):
        created = [f for f in frames if f.get("item_id") == delegated_item and f.get("type") == "item_created"]
        _expect(created, f"the delegated write {when} the rename has no item_created frame")
        on_behalf_of = {f["actor"].get("on_behalf_of") for f in created}
        _expect(
            on_behalf_of == {principal},
            f"a delegated write {when} the rename names on_behalf_of {on_behalf_of}, not the user {principal}",
        )
    return (
        f"frames before and after the rename name the same principal {principal}, delegated ones as "
        f"on_behalf_of {principal}"
    )


async def check_citations(s: Session) -> str:
    """12. A quotation not in its source is refused; a finding citing a still-ingesting source is kept
    pending and completes (R6d, R30b)."""
    c = s.profile.citation
    if c is None:
        raise _Skip("profile supplies no citation config")
    aggregate_id, _ = await s.create_aggregate()
    version, aggregate = await s.read(aggregate_id)
    count = len(items_of(aggregate, c.collection))
    path = f"{s.profile.aggregate_path}/{aggregate_id}/{c.collection}"
    refused = await s.request("agent", "POST", path, json={**copy.deepcopy(c.refused_body), "op_id": new_op_id()})
    err = expect_error(refused, 422, "guard_failed", "quotation not in source")
    guard = err.get("guard", (err.get("details") or {}).get("guard"))
    _expect(guard == c.guard, f"guard_failed names guard {guard!r}, not {c.guard!r}")
    after_version, after = await s.read(aggregate_id)
    _expect(after_version == version and len(items_of(after, c.collection)) == count, "a refused finding was stored")
    item_id, _ = await s.create_item(aggregate_id, "agent", body=c.pending_body, collection=c.collection)
    item = await s.read_item(aggregate_id, item_id, collection=c.collection)
    _expect(item.get(c.status_field) == c.pending_value, f"{c.status_field} is {item.get(c.status_field)!r}")
    await c.complete(aggregate_id, item_id)
    item = await s.read_item(aggregate_id, item_id, collection=c.collection)
    _expect(
        item.get(c.status_field) == c.completed_value,
        f"after completion {c.status_field} is {item.get(c.status_field)!r}",
    )
    return f"guard_failed {c.guard}; pending item stored as {c.pending_value} and completed to {c.completed_value}"


def fold_frames(frames: list[dict[str, Any]], initial: dict[str, Any] | None) -> dict[str, Any]:
    """The R20 reducer over JSON frames: the harness's own, so it checks the target rather than trusting it."""
    state: dict[str, Any] = copy.deepcopy(initial) if initial is not None else {}
    for frame in frames:
        kind = frame.get("type")
        if kind in ("aggregate_created", "aggregate_imported"):
            state = copy.deepcopy(frame["after"])
        elif kind in ("root_updated", "root_transitioned"):
            state.update(copy.deepcopy(frame["after"]))
        elif kind in (
            "item_created", "item_updated", "item_transitioned", "verdict_set", "item_moved", "item_reparented",
            "item_deleted",
        ):  # fmt: skip
            collection = frame["collection"]
            items = [i for i in state.get(collection, []) if i["id"] != frame["item_id"]]
            if kind != "item_deleted":
                items.append(copy.deepcopy(frame["after"]))
            items.sort(key=lambda i: (i.get("position", ""), i.get("id", "")))
            state[collection] = items
        else:
            raise ConformanceFailure(f"unknown frame type {kind!r}")
    return state


async def check_changes_fold(s: Session) -> str:
    """13. Frames folded from since_version equal the full view (R20)."""
    p = s.profile
    aggregate_id, _ = await s.create_aggregate()
    base_version, base = await s.read(aggregate_id)
    item_id, version = await s.create_item(aggregate_id)
    other_id, version = await s.create_item(aggregate_id, "agent")
    for actor, spec, target in (
        ("agent", p.strict(), item_id),
        (p.guarded_allowed_actor, OpSpec(method="PATCH", path=ITEM_PATH, body={"patch": {p.guarded_field: p.guarded_value}}), item_id),
        ("owner", p.archive(), other_id),
    ):  # fmt: skip
        ok_json(await s.mutate(actor, spec, aggregate_id=aggregate_id, item_id=target, base_version=version), "write")
        version, _ = await s.read(aggregate_id)
    _, full = await s.read(aggregate_id)
    checked = []
    for since, initial in ((base_version, base), (0, None)):
        resp = await s.request("owner", "GET", f"{p.aggregate_path}/{aggregate_id}/changes",
                               params={"since_version": since})  # fmt: skip
        changes = ok_json(resp, f"changes since {since}")
        _expect(key(changes, "version") == version, f"changes version {changes.get('version')} != {version}")
        if changes.get("kind") == "full":
            # R20 allows a full view only when the server no longer holds every frame or an item was hard-deleted.
            # Neither happened to this fresh aggregate since `base_version`, so a delta is owed there.
            _expect(
                since == 0,
                f"changes since {since} answered a full view ({changes.get('reason')!r}) although a delta was "
                "possible: nothing was deleted and the aggregate is seconds old",
            )
            folded = key(changes, "aggregate")
        else:
            frames = key(changes, "frames")
            _expect(all(f.get("version", 0) > since for f in frames), f"delta since {since} holds older frames")
            versions = sorted({f.get("version") for f in frames})
            _expect(
                versions == list(range(since + 1, version + 1)),
                f"delta since {since} covers versions {versions}, not every version {since + 1}..{version}",
            )
            folded = fold_frames(frames, initial)
        _expect(folded == full, f"frames since {since} fold to {folded}, full view is {full}")
        checked.append(f"since {since} ({changes.get('kind', 'delta')})")
    return "folded changes equal the full view: " + ", ".join(checked)


@dataclass(frozen=True)
class Check:
    id: str
    rule: str
    level: str
    title: str
    run: Callable[[Session], Awaitable[str]]


CHECKS: tuple[Check, ...] = (
    Check("C01", "R15", "L0", "two writers, same base_version", check_two_writers),
    Check("C02", "R15", "L0", "missing version -> 428", check_version_required),
    Check("C03", "R9", "L2", "guarded field, wrong role", check_guarded_field),
    Check("C04", "R9 R12", "L2", "agent edit leaves the rest intact", check_agent_edit_is_surgical),
    Check("C05", "R17", "L1", "op_id replay", check_idempotent_replay),
    Check("C06", "R18 R21", "L1", "truthful attribution", check_attribution),
    Check("C07", "R8 R33", "L3", "field in generated tool schema", check_tool_schema),
    Check("C08", "R23 R24", "L2", "every route authorized", check_every_route_authorized),
    Check("C09", "R11 R17", "L2", "batch replay converges", check_batch_replay_converges),
    Check("C10", "R15", "L0", "strict vs commutative on a stale version", check_concurrency_classes),
    Check("C11", "R21", "L1", "history survives identity rename", check_identity_rename),
    Check("C12", "R6d R30b", "L3", "quotation checked, pending completes", check_citations),
    Check("C13", "R20", "L1", "changes fold to the full view", check_changes_fold),
)
CHECKS_BY_ID = {c.id: c for c in CHECKS}


# --- running ----------------------------------------------------------------------------------------------

Target = Any
"""An `httpx.AsyncClient`, a base URL string, or an ASGI app."""


def _client(target: Target) -> tuple[httpx.AsyncClient, bool]:
    """The client to use, and whether the harness owns (and must close) it."""
    if isinstance(target, httpx.AsyncClient):
        return target, False
    if isinstance(target, str):
        return httpx.AsyncClient(base_url=target), True
    if callable(target):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=target), base_url="http://conformance"), True
    raise TypeError(f"conformance target must be an httpx.AsyncClient, a base URL or an ASGI app, not {type(target)}")


async def open_session(client: httpx.AsyncClient, profile: ConformanceProfile) -> Session:
    missing = {"owner", "agent", "other_scope"} - set(profile.actors)
    if missing:
        raise ValueError(f"ConformanceProfile.actors lacks {sorted(missing)}")
    session = Session(client, profile, {}, dict(profile.actors))
    resp = await session.request(None, "GET", profile.openapi_path)
    if resp.status_code in (401, 403):
        resp = await session.request("owner", "GET", profile.openapi_path)
    if not resp.is_success:
        raise ValueError(f"cannot fetch OpenAPI at {profile.openapi_path}: {resp.status_code}")
    session.openapi = resp.json()
    return session


async def _run_one(check: Check, session: Session) -> CheckResult:
    base = {"id": check.id, "rule": check.rule, "level": check.level, "title": check.title}
    try:
        evidence = await check.run(session)
    except _Skip as skip:
        return CheckResult(**base, passed=False, skipped_reason=str(skip))
    except ConformanceFailure as failure:
        return CheckResult(**base, passed=False, evidence=str(failure))
    return CheckResult(**base, passed=True, evidence=evidence)


async def run_check(check_id: str, target: Target, profile: ConformanceProfile) -> CheckResult:
    client, owned = _client(target)
    try:
        return await _run_one(CHECKS_BY_ID[check_id], await open_session(client, profile))
    finally:
        if owned:
            await client.aclose()


async def run_conformance(
    target: Target, profile: ConformanceProfile, *, checks: list[str] | None = None
) -> ConformanceReport:
    """Run the section 12 checks (or the `checks` ids) against `target`, in order, over one session. A
    black-box target carries no Domain, so the profile is always passed (for a Python domain, typically
    `domain.conformance`)."""
    client, owned = _client(target)
    try:
        session = await open_session(client, profile)
        selected = [CHECKS_BY_ID[c] for c in checks] if checks is not None else list(CHECKS)
        return ConformanceReport(results=[await _run_one(check, session) for check in selected])
    finally:
        if owned:
            await client.aclose()
