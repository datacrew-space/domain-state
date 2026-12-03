"""`build_router(domain, service, principal_dependency)`: the generated HTTP surface (design, "Generated HTTP
surface"; R11-R27).

Every route is a thin shell over `DomainService`: it builds an `OpContext` from the request envelope and
the host's `Principal`, calls one service method and returns its result. The service owns every rule;
this module owns the wire shape: paths, request envelopes, headers, status codes, response models and
OpenAPI metadata.

Payloads (`data`, `patch`, `fields`, `args`) are documented with the core's generated models but passed
through to the service as raw objects, so the service's field-class checks (field_not_writable with a
hint) see them before plain schema validation would flatten them into validation_failed.

This module deliberately does not use `from __future__ import annotations`: route handlers are closures
annotated with per-collection models created at build time, and FastAPI reads those annotations.
"""

import inspect
import typing
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Header, Query, Response
from pydantic import BaseModel, ConfigDict, Field, PlainValidator, create_model

from domain_state.definition import AggregateType, Domain, NoArgs, Verb
from domain_state.errors import ValidationFailedError
from domain_state.fastapi.errors import ERROR_RESPONSES_READ, ERROR_RESPONSES_WRITE
from domain_state.fastapi.openapi import EXTENSION, check_unique, operation_id
from domain_state.frames import Changes, Frame
from domain_state.model import Item, Verdict
from domain_state.ops import ItemRead, ListPage, ListRow, MutationResult, Op, OpContext, ReadResult
from domain_state.patch import make_create_model, make_patch_model
from domain_state.service import DomainService
from domain_state.types import Concurrency, Principal

ITEM_RESERVED = frozenset({"verdict", "move", "reparent", "transition"})
ROOT_RESERVED = frozenset({"outline", "history", "changes", "views", "batch", "transition"})


class MutationEnvelope(BaseModel):
    """R13: the fields every mutation body carries. The payload sits beside them under its own key."""

    model_config = ConfigDict(extra="forbid")

    op_id: str | None = Field(
        default=None,
        min_length=1,
        description="Required, here or as the Idempotency-Key header: your tool-call id or a UUID per user "
        "action. Resending the same op_id with the same request replays the stored result.",
    )
    base_version: int | None = Field(
        default=None,
        ge=0,
        description="The aggregate version you read (also accepted as If-Match). Required on strict operations.",
    )
    reason: str | None = Field(default=None, description="Why; stored in the op log.")
    dry_run: bool = Field(default=False, description="Run every check and return the would-be result; write nothing.")


def _must_be_object(value: Any) -> Any:
    if not isinstance(value, dict):
        raise ValueError("must be a JSON object")  # noqa: TRY004 - pydantic only converts ValueError
    return value


def _raw(model: type[BaseModel]) -> Any:
    """A JSON object documented as `model` but handed to the service unparsed (see module docstring)."""
    return Annotated[dict[str, Any], PlainValidator(_must_be_object, json_schema_input_type=model)]


def _camel(snake: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in snake.replace(":", "_").split("_"))


def _parse_version(raw: str, header: str) -> int:
    value = raw.strip()
    value = value.removeprefix("W/")
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    if not value.isdigit():
        raise ValidationFailedError(
            f'{header} must be the aggregate version, as "3" or 3; got {raw!r}',
            field=header,
            hint="Send the ETag of your last read, or base_version in the body.",
        )
    return int(value)


def _etag_matches(if_none_match: str | None, version: int) -> bool:
    if if_none_match is None:
        return False
    tags = [t.strip() for t in if_none_match.split(",")]
    if "*" in tags:
        return True
    return any(t.removeprefix("W/") == f'"{version}"' for t in tags)


def _etag(version: int) -> str:
    return f'"{version}"'


def op_context(
    body: MutationEnvelope | None, principal: Principal, idempotency_key: str | None, if_match: str | None
) -> OpContext:
    """Reconcile the body envelope with the Idempotency-Key / If-Match headers (both may carry the value;
    if both do and they differ, the request is refused rather than guessed at)."""
    op_id = body.op_id if body is not None else None
    if idempotency_key:
        if op_id is not None and op_id != idempotency_key:
            raise ValidationFailedError(
                "op_id in the body and the Idempotency-Key header differ",
                field="op_id",
                hint="Send one op_id, or the same value in both places.",
            )
        op_id = idempotency_key
    if not op_id:
        raise ValidationFailedError(
            "op_id is required on every mutation",
            field="op_id",
            hint="Send op_id in the body or an Idempotency-Key header: your tool-call id, or a new UUID per "
            "user action. Reuse it only to retry the same request.",
        )
    base_version = body.base_version if body is not None else None
    if if_match is not None:
        header_version = _parse_version(if_match, "If-Match")
        if base_version is not None and base_version != header_version:
            raise ValidationFailedError(
                f"base_version {base_version} and If-Match {if_match} differ",
                field="base_version",
                hint="Send one version, or the same value in both places.",
            )
        base_version = header_version
    return OpContext(
        principal=principal,
        op_id=op_id,
        base_version=base_version,
        reason=body.reason if body is not None else None,
        dry_run=body.dry_run if body is not None else False,
    )


def _first_line(doc: str | None) -> str | None:
    if not doc:
        return None
    return inspect.cleandoc(doc).splitlines()[0].strip() or None


def _return_type(compute: Callable[..., Any]) -> Any:
    try:
        return typing.get_type_hints(compute).get("return", Any)
    except Exception:  # noqa: BLE001 - an unresolvable annotation just means an untyped view schema
        return Any


class TurnGrant(BaseModel):
    """A held turn (R17b). Send `token` as `X-Turn-Token` to release it; it lapses at `expires_at` anyway."""

    aggregate_id: str
    token: str
    expires_at: datetime


class _Builder:
    def __init__(
        self,
        domain: Domain,
        service: DomainService,
        principal_dependency: Callable[..., Any],
        *,
        turn_routes: bool = False,
        scope_dependency: Callable[..., Any] | None = None,
    ) -> None:
        self.domain = domain
        self.service = service
        self.turn_routes = turn_routes
        self.scope = Annotated[str | None, Depends(scope_dependency)] if scope_dependency is not None else None
        self.router = APIRouter()
        self.principal = Annotated[Principal, Depends(principal_dependency)]
        self.operation_ids: list[str] = []

    # --- registration helpers ------------------------------------------------------------------

    def request_model(self, op_id: str, doc: str | None = None, **fields: Any) -> type[MutationEnvelope]:
        model = create_model(f"{_camel(op_id)}Request", __base__=MutationEnvelope, __doc__=doc, **fields)
        return model

    def add(
        self,
        at: AggregateType,
        method: str,
        path: str,
        endpoint: Callable[..., Any],
        *,
        verb: str,
        target: str,
        summary: str,
        description: str | None = None,
        response_model: Any,
        extension: dict[str, Any],
        write: bool,
        status_code: int = 200,
    ) -> None:
        op_id = operation_id(self.domain, verb, target)
        self.operation_ids.append(op_id)
        self.router.add_api_route(
            path,
            endpoint,
            methods=[method],
            operation_id=op_id,
            summary=summary,
            description=description or summary,
            response_model=response_model,
            status_code=status_code,
            tags=[at.name],
            responses=dict(ERROR_RESPONSES_WRITE if write else ERROR_RESPONSES_READ),
            openapi_extra={EXTENSION: {"aggregate": at.name, **extension}},
        )

    def mutation_extension(
        self, at: AggregateType, op: str, concurrency: Concurrency, collection: str | None = None, **extra: Any
    ) -> dict[str, Any]:
        ext: dict[str, Any] = {"op": op, "concurrency": concurrency.value}
        if collection is not None:
            ext["collection"] = collection
        ext.update({k: v for k, v in extra.items() if v is not None})
        return ext

    # --- one aggregate type --------------------------------------------------------------------

    def aggregate_type(self, at: AggregateType) -> None:
        root_reserved = ROOT_RESERVED | ({"turn"} if self.turn_routes else set())
        for name in at.verbs.values():
            reserved = root_reserved | set(at.collections) if name.collection is None else ITEM_RESERVED
            if name.name in reserved:
                raise ValueError(f"verb {name.name!r} on {at.name} clashes with a generated route; rename it")
        if self.turn_routes and "turn" in at.collections:
            raise ValueError(f"collection 'turn' on {at.name} clashes with the turn routes; rename it")
        self.reads(at)
        if at.is_listable:
            self.list_route(at)
        self.root_mutations(at)
        if self.turn_routes:
            self.turn_routes_for(at)
        for collection, item_cls in at.collections.items():
            self.item_routes(at, collection, item_cls)

    def reads(self, at: AggregateType) -> None:
        service, principal_t, name = self.service, self.principal, at.name
        base = f"/{at.path}/{{aggregate_id}}"
        noun = at.cls.__name__
        type_doc = _first_line(at.cls.__doc__)
        read_model = create_model(f"{noun}Read", __base__=ReadResult, aggregate=(at.cls, ...))

        async def get(
            aggregate_id: str,
            response: Response,
            principal: principal_t,
            if_none_match: Annotated[str | None, Header(alias="If-None-Match")] = None,
        ) -> Any:
            result = await service.get(name, aggregate_id, principal)
            if _etag_matches(if_none_match, result.version):
                return Response(status_code=304, headers={"ETag": _etag(result.version)})
            response.headers["ETag"] = _etag(result.version)
            return result

        self.add(
            at, "GET", base, get, verb="get", target=name, response_model=read_model, write=False,
            summary=f"Read a whole {name}, with its version (also the ETag).",
            description=type_doc, extension={"op": "get"},
        )  # fmt: skip

        async def outline(aggregate_id: str, response: Response, principal: principal_t) -> Any:
            result = await service.outline(name, aggregate_id, principal)
            response.headers["ETag"] = _etag(result.version)
            return result

        self.add(
            at, "GET", f"{base}/outline", outline, verb="outline", target=name, response_model=at.outline_model, write=False,
            summary=f"Outline a {name}: item ids, titles, verdicts, statuses and counts, no bodies.",
            extension={"op": "outline"},
        )  # fmt: skip

        async def history(
            aggregate_id: str,
            principal: principal_t,
            item_id: Annotated[str | None, Query(description="Only frames about this item.")] = None,
        ) -> Any:
            return await service.history(name, aggregate_id, principal, item_id=item_id)

        self.add(
            at, "GET", f"{base}/history", history, verb="history", target=name, response_model=list[Frame],
            write=False, summary=f"The op log of a {name}: one frame per primitive op, with actor and snapshots.",
            extension={"op": "history"},
        )  # fmt: skip

        async def changes(
            aggregate_id: str,
            principal: principal_t,
            since_version: Annotated[int, Query(description="The version you last saw.")],
        ) -> Any:
            return await service.changes(name, aggregate_id, since_version, principal)

        self.add(
            at, "GET", f"{base}/changes", changes, verb="changes", target=name, response_model=Changes, write=False,
            summary=f"Frames after since_version, or the full {name} when a delta cannot be built.",
            extension={"op": "changes"},
        )  # fmt: skip

        for view in at.views.values():
            self.view_route(at, view.name, view.compute)

    def list_route(self, at: AggregateType) -> None:
        """`GET /{path}`: the caller's own aggregates of this type, only for a type that declared `listable()`."""
        service, principal_t, name = self.service, self.principal, at.name
        noun = at.cls.__name__
        row_model = create_model(
            f"{noun}ListRow", __base__=ListRow, summary=((at.list_summary_model or dict[str, Any]) | None, ...)
        )
        page_model = create_model(
            f"{noun}ListPage",
            __base__=ListPage,
            items=(list[row_model], ...),  # type: ignore[valid-type]
        )

        async def list_own(
            principal: principal_t,
            limit: Annotated[
                int | None,
                Query(ge=1, description="Rows per page; capped by the server (the cap applies silently)."),
            ] = None,
            cursor: Annotated[
                str | None,
                Query(description="The next_cursor of the previous page. Opaque; only yours, for this list."),
            ] = None,
        ) -> Any:
            return await service.list_own(name, principal, limit=limit, cursor=cursor)

        self.add(
            at, "GET", f"/{at.path}", list_own, verb="list", target=name, response_model=page_model, write=False,
            summary=f"List your own {name}s, newest activity first, one page at a time.",
            description=f"Only aggregates you created, found by your verified user id. Rows carry id, kind, created_at, "
            f"updated_at and a small summary, never the {name}'s state. Follow next_cursor until it is null.",
            extension={"op": "list"},
        )  # fmt: skip

    def view_route(self, at: AggregateType, view_name: str, compute: Callable[..., Any]) -> None:
        service, principal_t, name = self.service, self.principal, at.name

        async def view(aggregate_id: str, response: Response, principal: principal_t) -> Any:
            result = await service.view(name, aggregate_id, view_name, principal)
            response.headers["ETag"] = _etag(result.version)
            return result.value

        self.add(
            at, "GET", f"/{at.path}/{{aggregate_id}}/views/{view_name}", view, verb=f"view_{view_name}", target=name,
            response_model=_return_type(compute), write=False,
            summary=_first_line(compute.__doc__) or f"The {view_name} view of a {name}, computed on read.",
            extension={"op": "view", "view": view_name},
        )  # fmt: skip

    def root_mutations(self, at: AggregateType) -> None:
        service, principal_t, name, d = self.service, self.principal, at.name, self.domain
        base = f"/{at.path}/{{aggregate_id}}"

        create_fields: dict[str, Any] = {
            "data": (_raw(make_create_model(at.cls)), Field(description=f"The new {name}'s fields."))
        }
        if self.scope is None:
            create_fields["scope_id"] = (
                str | None,
                Field(default=None, description="The scope (collection, property) that owns it."),
            )
        create_req = self.request_model(operation_id(d, "create", name), **create_fields)

        if self.scope is None:

            async def create(
                body: create_req, response: Response, principal: principal_t, h: HeadersDep
            ) -> MutationResult:
                ctx = op_context(body, principal, h.idempotency_key, h.if_match)
                result = await service.create(name, body.data, ctx, scope_id=body.scope_id)
                return _respond(response, result, created=True)

        else:
            scope_t = self.scope

            async def create(  # type: ignore[misc]
                body: create_req, response: Response, principal: principal_t, h: HeadersDep, scope: scope_t
            ) -> MutationResult:
                ctx = op_context(body, principal, h.idempotency_key, h.if_match)
                result = await service.create(name, body.data, ctx, scope_id=scope)
                return _respond(response, result, created=True)

        self.add(
            at, "POST", f"/{at.path}", create, verb="create", target=name, response_model=MutationResult,
            write=True, status_code=201, summary=f"Create a {name}.", description=_first_line(at.cls.__doc__),
            extension=self.mutation_extension(at, "create", at.concurrency_of("create")),
        )  # fmt: skip

        update_req = self.request_model(
            operation_id(d, "update", name),
            patch=(
                _raw(make_patch_model(at.cls)),
                Field(description="Merge patch: omitted = unchanged, null = clear."),
            ),
        )

        async def update(
            aggregate_id: str, body: update_req, response: Response, principal: principal_t, h: HeadersDep
        ) -> MutationResult:
            ctx = op_context(body, principal, h.idempotency_key, h.if_match)
            return _respond(response, await service.update_root(name, aggregate_id, body.patch, ctx))

        self.add(
            at, "PATCH", base, update, verb="update", target=name, response_model=MutationResult, write=True,
            summary=f"Patch the {name}'s own fields (merge patch).",
            extension=self.mutation_extension(at, "update_root", at.concurrency_of("update_root")),
        )  # fmt: skip

        if at.cls.lifecycle is not None:
            self.transition_route(at, None, at.cls)

        for verb in at.verbs.values():
            if verb.collection is None:
                self.verb_route(at, verb)

        batch_req = self.request_model(
            operation_id(d, "batch", name),
            ops=(list[Op], Field(min_length=1, description="Applied in order, atomically, under one version.")),
        )

        async def batch(
            aggregate_id: str, body: batch_req, response: Response, principal: principal_t, h: HeadersDep
        ) -> MutationResult:
            ctx = op_context(body, principal, h.idempotency_key, h.if_match)
            return _respond(response, await service.apply(name, aggregate_id, body.ops, ctx))

        self.add(
            at, "POST", f"{base}/batch", batch, verb="batch", target=name, response_model=MutationResult, write=True,
            summary=f"Apply ordered ops to a {name} atomically; new items may take $aliases later ops use.",
            extension=self.mutation_extension(
                at, "batch", Concurrency.strict, note="strict if any member op is strict"
            ),
        )  # fmt: skip

    def turn_routes_for(self, at: AggregateType) -> None:
        """R17b over HTTP: take and release the aggregate's turn lock across requests (opt-in)."""
        service, principal_t, name = self.service, self.principal, at.name
        path = f"/{at.path}/{{aggregate_id}}/turn"
        extension = {"op": "turn", "note": "lock control; writes no aggregate state, so it takes no op_id"}

        async def begin_turn(aggregate_id: str, principal: principal_t) -> TurnGrant:
            held = await service.begin_turn(name, aggregate_id, principal)
            return TurnGrant(aggregate_id=aggregate_id, token=held.token, expires_at=held.expires_at)

        self.add(
            at, "POST", path, begin_turn, verb="begin_turn", target=name, response_model=TurnGrant, write=True,
            status_code=201,
            summary=f"Take the {name}'s turn lock so your multi-step turn does not interleave with another.",
            description="409 turn_in_progress while another unexpired turn holds it. Mutations do not consult "
            "the lock: it orders turns, and version checks still protect every write.",
            extension=extension,
        )  # fmt: skip

        async def end_turn(
            aggregate_id: str,
            principal: principal_t,
            token: Annotated[str, Header(alias="X-Turn-Token", description="The token begin_turn returned.")],
        ) -> Response:
            await service.end_turn(name, aggregate_id, token, principal)
            return Response(status_code=204)

        self.add(
            at, "DELETE", path, end_turn, verb="end_turn", target=name, response_model=None, write=True,
            status_code=204, summary=f"Release the {name}'s turn lock (a token that no longer holds is a no-op).",
            extension=extension,
        )  # fmt: skip

    def transition_route(self, at: AggregateType, collection: str | None, model_cls: type[BaseModel]) -> None:
        service, principal_t, name = self.service, self.principal, at.name
        lifecycle = model_cls.lifecycle  # type: ignore[attr-defined]
        names = tuple(t.name for t in lifecycle.transitions)
        target = collection or name
        req = self.request_model(
            operation_id(self.domain, "transition", target),
            name=(Literal[names], Field(description="The named transition to run.")),
            fields=(
                _raw(make_patch_model(model_cls)),
                Field(default_factory=dict, description="Fields that change together with the state."),
            ),
        )
        roles = {t.name: sorted(t.roles) if t.roles is not None else "any" for t in lifecycle.transitions}
        path = f"/{at.path}/{{aggregate_id}}" + (f"/{collection}/{{item_id}}" if collection else "") + "/transition"
        what = f"a {collection} item" if collection else f"the {name}"
        summary = f"Run a lifecycle transition on {what} ({', '.join(names)})."
        extension = self.mutation_extension(
            at, "transition", at.concurrency_of("transition"), collection, transitions=roles
        )

        if collection is None:

            async def transition(
                aggregate_id: str, body: req, response: Response, principal: principal_t, h: HeadersDep
            ) -> MutationResult:
                ctx = op_context(body, principal, h.idempotency_key, h.if_match)
                result = await service.transition(name, aggregate_id, body.name, ctx, fields=body.fields)
                return _respond(response, result)

        else:

            async def transition(  # type: ignore[misc]
                aggregate_id: str,
                item_id: str,
                body: req,
                response: Response,
                principal: principal_t,
                h: HeadersDep,
            ) -> MutationResult:
                ctx = op_context(body, principal, h.idempotency_key, h.if_match)
                result = await service.transition(
                    name, aggregate_id, body.name, ctx, collection=collection, item_id=item_id, fields=body.fields
                )
                return _respond(response, result)

        self.add(
            at, "POST", path, transition, verb="transition", target=target, response_model=MutationResult,
            write=True, summary=summary, extension=extension,
        )  # fmt: skip

    def verb_route(self, at: AggregateType, verb: Verb) -> None:
        service, principal_t, name, collection = self.service, self.principal, at.name, verb.collection
        required = any(f.is_required() for f in verb.args.model_fields.values())
        fields: dict[str, Any] = {}
        if verb.args is not NoArgs:
            fields["args"] = (
                _raw(verb.args),
                Field(description="The verb's arguments.") if required else Field(default_factory=dict),
            )
        req = self.request_model(operation_id(self.domain, verb.name, collection or name), verb.description, **fields)
        target = collection or name

        if collection is None:

            async def call(
                aggregate_id: str, body: req, response: Response, principal: principal_t, h: HeadersDep
            ) -> MutationResult:
                ctx = op_context(body, principal, h.idempotency_key, h.if_match)
                args = getattr(body, "args", {})
                return _respond(response, await service.call_verb(name, aggregate_id, verb.name, ctx, args=args))

            path = f"/{at.path}/{{aggregate_id}}/{verb.name}"
        else:

            async def call(  # type: ignore[misc]
                aggregate_id: str,
                item_id: str,
                body: req,
                response: Response,
                principal: principal_t,
                h: HeadersDep,
            ) -> MutationResult:
                ctx = op_context(body, principal, h.idempotency_key, h.if_match)
                args = getattr(body, "args", {})
                result = await service.call_verb(
                    name, aggregate_id, verb.name, ctx, collection=collection, item_id=item_id, args=args
                )
                return _respond(response, result)

            path = f"/{at.path}/{{aggregate_id}}/{collection}/{{item_id}}/{verb.name}"

        self.add(
            at, "POST", path, call, verb=verb.name, target=target, response_model=MutationResult, write=True,
            summary=_first_line(verb.description) or f"Run {verb.name} on {'a ' + collection + ' item' if collection else 'the ' + name}.",
            description=verb.description,
            extension=self.mutation_extension(
                at, "verb", verb.concurrency, collection, verb=verb.name,
                roles=sorted(verb.roles) if verb.roles is not None else None,
                elevated=True if verb.elevated else None,
            ),
        )  # fmt: skip

    def item_routes(self, at: AggregateType, collection: str, item_cls: type[Item]) -> None:
        service, principal_t, name, d = self.service, self.principal, at.name, self.domain
        base = f"/{at.path}/{{aggregate_id}}/{collection}"
        one = f"{base}/{{item_id}}"
        read_model = create_model(f"{item_cls.__name__}Read", __base__=ItemRead, item=(item_cls, ...))
        conc = at.concurrency_of

        async def get_item(aggregate_id: str, item_id: str, response: Response, principal: principal_t) -> Any:
            result = await service.get_item(name, aggregate_id, collection, item_id, principal)
            response.headers["ETag"] = _etag(result.version)
            return result

        self.add(
            at, "GET", one, get_item, verb="get", target=collection, response_model=read_model, write=False,
            summary=f"Read one {collection} item by id.", description=_first_line(item_cls.__doc__),
            extension={"op": "get_item", "collection": collection},
        )  # fmt: skip

        create_fields: dict[str, Any] = {
            "data": (_raw(make_create_model(item_cls)), Field(description=f"The new {collection} item's fields."))
        }
        if item_cls.parent_collection is not None:
            create_fields["parent_id"] = (
                str | None,
                Field(default=None, description=f"Id of the {item_cls.parent_collection} item it nests under."),
            )
        create_req = self.request_model(operation_id(d, "create", collection), **create_fields)

        async def create_item(
            aggregate_id: str, body: create_req, response: Response, principal: principal_t, h: HeadersDep
        ) -> MutationResult:
            ctx = op_context(body, principal, h.idempotency_key, h.if_match)
            result = await service.create_item(
                name, aggregate_id, collection, body.data, ctx, parent_id=getattr(body, "parent_id", None)
            )
            return _respond(response, result, created=True)

        self.add(
            at, "POST", base, create_item, verb="create", target=collection, response_model=MutationResult,
            write=True, status_code=201, summary=f"Add a {collection} item; the server mints its id.",
            extension=self.mutation_extension(at, "create", conc("create"), collection),
        )  # fmt: skip

        update_req = self.request_model(
            operation_id(d, "update", collection),
            patch=(
                _raw(make_patch_model(item_cls)),
                Field(description="Merge patch: omitted = unchanged, null = clear."),
            ),
        )

        async def update_item(
            aggregate_id: str,
            item_id: str,
            body: update_req,
            response: Response,
            principal: principal_t,
            h: HeadersDep,
        ) -> MutationResult:
            ctx = op_context(body, principal, h.idempotency_key, h.if_match)
            result = await service.update_item(name, aggregate_id, collection, item_id, body.patch, ctx)
            return _respond(response, result)

        self.add(
            at, "PATCH", one, update_item, verb="update", target=collection, response_model=MutationResult,
            write=True, summary=f"Patch a {collection} item (merge patch).",
            extension=self.mutation_extension(at, "update", conc("update"), collection),
        )  # fmt: skip

        verdict_req = self.request_model(
            operation_id(d, "set_verdict", collection),
            verdict=(Verdict, Field(description="kept, or dismissed (archived: still readable, flagged).")),
        )

        async def set_verdict(
            aggregate_id: str,
            item_id: str,
            body: verdict_req,
            response: Response,
            principal: principal_t,
            h: HeadersDep,
        ) -> MutationResult:
            ctx = op_context(body, principal, h.idempotency_key, h.if_match)
            result = await service.set_verdict(
                name, aggregate_id, collection, item_id, body.verdict, ctx, reason=body.reason
            )
            return _respond(response, result)

        self.add(
            at, "PUT", f"{one}/verdict", set_verdict, verb="set_verdict", target=collection,
            response_model=MutationResult, write=True,
            summary=f"Keep or dismiss a {collection} item; `reason` is stored on the item and in the log.",
            extension=self.mutation_extension(at, "set_verdict", conc("set_verdict"), collection),
        )  # fmt: skip

        move_req = self.request_model(
            operation_id(d, "move", collection),
            after_id=(str | None, Field(default=None, description="Place it right after this sibling.")),
            before_id=(str | None, Field(default=None, description="Place it right before this sibling.")),
        )

        async def move(
            aggregate_id: str,
            item_id: str,
            body: move_req,
            response: Response,
            principal: principal_t,
            h: HeadersDep,
        ) -> MutationResult:
            ctx = op_context(body, principal, h.idempotency_key, h.if_match)
            result = await service.move(
                name, aggregate_id, collection, item_id, ctx, after_id=body.after_id, before_id=body.before_id
            )
            return _respond(response, result)

        self.add(
            at, "POST", f"{one}/move", move, verb="move", target=collection, response_model=MutationResult,
            write=True, summary=f"Reorder a {collection} item among its siblings (neither id = first).",
            extension=self.mutation_extension(at, "move", conc("move"), collection),
        )  # fmt: skip

        if item_cls.parent_collection is not None:
            reparent_req = self.request_model(
                operation_id(d, "reparent", collection),
                parent_id=(str | None, Field(description=f"The new {item_cls.parent_collection} parent, or null.")),
            )

            async def reparent(
                aggregate_id: str,
                item_id: str,
                body: reparent_req,
                response: Response,
                principal: principal_t,
                h: HeadersDep,
            ) -> MutationResult:
                ctx = op_context(body, principal, h.idempotency_key, h.if_match)
                result = await service.reparent(name, aggregate_id, collection, item_id, body.parent_id, ctx)
                return _respond(response, result)

            self.add(
                at, "POST", f"{one}/reparent", reparent, verb="reparent", target=collection,
                response_model=MutationResult, write=True,
                summary=f"Move a {collection} item under another {item_cls.parent_collection} item (appended last).",
                extension=self.mutation_extension(at, "reparent", conc("reparent"), collection),
            )  # fmt: skip

        if item_cls.lifecycle is not None:
            self.transition_route(at, collection, item_cls)

        for verb in at.verbs.values():
            if verb.collection == collection:
                self.verb_route(at, verb)

        delete_req = self.request_model(operation_id(d, "delete", collection))

        async def delete_item(
            aggregate_id: str,
            item_id: str,
            response: Response,
            principal: principal_t,
            h: HeadersDep,
            body: Annotated[delete_req | None, Body()] = None,
        ) -> MutationResult:
            ctx = op_context(body, principal, h.idempotency_key, h.if_match)
            return _respond(response, await service.delete_item(name, aggregate_id, collection, item_id, ctx))

        self.add(
            at, "DELETE", one, delete_item, verb="delete", target=collection, response_model=MutationResult,
            write=True,
            summary=f"Hard-delete an unreferenced {collection} item (owner only); prefer set_verdict dismissed.",
            extension=self.mutation_extension(
                at, "delete", conc("delete"), collection, roles=sorted(self.domain.owner_roles)
            ),
        )  # fmt: skip


class _Headers:
    """The optional mirrors of the body envelope (R13): Idempotency-Key for op_id, If-Match for base_version."""

    def __init__(
        self,
        idempotency_key: Annotated[
            str | None, Header(alias="Idempotency-Key", description="Same as op_id; must match it if both are sent.")
        ] = None,
        if_match: Annotated[
            str | None,
            Header(alias="If-Match", description='Same as base_version, as "3" or 3; must match it if both are sent.'),
        ] = None,
    ) -> None:
        self.idempotency_key = idempotency_key
        self.if_match = if_match


HeadersDep = Annotated[_Headers, Depends()]


def _respond(response: Response, result: MutationResult, *, created: bool = False) -> MutationResult:
    """201 for a committed create, 200 otherwise (a dry run commits nothing, so it is never 201)."""
    response.status_code = 201 if created and not result.dry_run else 200
    if not result.dry_run:
        response.headers["ETag"] = _etag(result.version)
    return result


def build_router(
    domain: Domain,
    service: DomainService,
    principal_dependency: Callable[..., Any],
    *,
    turn_routes: bool = False,
    scope_dependency: Callable[..., Any] | None = None,
) -> APIRouter:
    """Generate the HTTP surface for every aggregate type of `domain`.

    `principal_dependency` is the host's FastAPI dependency that turns its credential into a core
    `Principal`; the library never builds one. `turn_routes=True` adds `POST`/`DELETE /{ts}/{id}/turn`
    (R17b). `scope_dependency`, a FastAPI dependency returning the scope id (from a path prefix, a header or
    the credential), replaces the create body's `scope_id`; the Authorizer still decides (R23). Raises ValueError at build time if two operations would share an operation id or a verb name
    would shadow a generated route, and `ListingNotSupportedError` if a type declared `listable()` but the service's
    store cannot list (each listable type gets `GET /{path}`).
    """
    if service.domain is not domain:
        raise ValueError("service was built for a different domain")
    if any(at.is_listable for at in domain.types.values()):
        service.require_listing()
    builder = _Builder(
        domain, service, principal_dependency, turn_routes=turn_routes, scope_dependency=scope_dependency
    )
    for at in domain.types.values():
        builder.aggregate_type(at)
    check_unique(builder.operation_ids)
    return builder.router
