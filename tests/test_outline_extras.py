"""The outline extension seam (R26, R35, #27): an aggregate type adds typed extras to its outline, folded from the
same load as the library's own outline, so one version covers everything the agent reads."""

from __future__ import annotations

import httpx
import pydantic
import pytest
from pydantic import BaseModel, Field

from domain_state.definition import Domain, OutlineExtrasError
from domain_state.errors import NotFoundError
from domain_state.model import Aggregate, Item
from domain_state.ops import Outline
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from tests.conftest import OWNER, VIEWER, ctx
from tests.fastapi.conftest import client_for, make_app, op


class Task(Item):
    title: str
    done: bool = False


class Board(Aggregate):
    title: str
    tasks: list[Task] = Field(default_factory=list)


class OpenTask(BaseModel):
    id: str
    title: str


class BoardOutline(Outline):
    brief: str
    open_tasks: list[OpenTask]


def make_domain() -> tuple[Domain, object]:
    domain = Domain("boards", roles=["owner", "viewer"])
    boards = domain.aggregate(Board, name="board", path="boards")

    @boards.outline_extras(BoardOutline)
    def extras(state: dict) -> dict:
        return {
            "brief": state["title"],
            "open_tasks": [{"id": t["id"], "title": t["title"]} for t in state["tasks"] if not t["done"]],
        }

    return domain, boards


@pytest.fixture
def service() -> DomainService:
    domain, _ = make_domain()
    return DomainService(domain, InMemoryStore(), AllowAllAuthorizer())


async def test_the_service_outline_carries_the_extras_and_the_library_fold(service):
    board = (await service.create("board", {"title": "Plan"}, ctx())).aggregate_id
    await service.create_item("board", board, "tasks", {"title": "a"}, ctx())
    outline = await service.outline("board", board, OWNER)
    assert isinstance(outline, BoardOutline)
    assert outline.brief == "Plan"
    assert [t.title for t in outline.open_tasks] == ["a"]
    assert outline.counts == {"tasks": 1}
    assert outline.version == 2
    assert [e.title for e in outline.items] == ["a"]


async def test_over_http_the_outline_route_serves_the_declared_model_with_one_etag():
    domain, _ = make_domain()
    service = DomainService(domain, InMemoryStore(), AllowAllAuthorizer())
    app = make_app(domain, service)
    async with client_for(app) as http:
        board = (await http.post("/boards", json=op(data={"title": "Plan"}))).json()["aggregate_id"]
        await http.post(f"/boards/{board}/tasks", json=op(data={"title": "a"}))
        response = await http.get(f"/boards/{board}/outline")
        assert response.status_code == 200
        assert response.headers["etag"] == '"2"'
        body = response.json()
        assert body["version"] == 2
        assert body["brief"] == "Plan"
        assert body["open_tasks"][0]["title"] == "a"
        schema = (await http.get("/openapi.json")).json()
        ref = schema["paths"]["/boards/{aggregate_id}/outline"]["get"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]["$ref"]
        assert ref.endswith("/BoardOutline")


async def test_a_type_without_extras_keeps_the_plain_outline(estimates, estimate):
    outline = await estimates.outline("estimate", estimate, OWNER)
    assert type(outline) is Outline


def test_the_model_must_extend_outline():
    domain = Domain("d", roles=["owner"])
    boards = domain.aggregate(Board, name="board", path="boards")
    with pytest.raises(OutlineExtrasError, match="subclass of Outline"):
        boards.outline_extras(OpenTask)


def test_extras_register_once_per_type():
    _, boards = make_domain()
    with pytest.raises(OutlineExtrasError, match="already registered"):
        boards.outline_extras(BoardOutline)


async def test_extras_may_not_override_a_library_field():
    domain = Domain("d", roles=["owner"])
    boards = domain.aggregate(Board, name="board", path="boards")

    @boards.outline_extras(BoardOutline)
    def extras(state: dict) -> dict:
        return {"brief": "x", "open_tasks": [], "version": 99}

    service = DomainService(domain, InMemoryStore(), AllowAllAuthorizer())
    board = (await service.create("board", {"title": "Plan"}, ctx())).aggregate_id
    with pytest.raises(OutlineExtrasError, match="version"):
        await service.outline("board", board, OWNER)


async def _outline_with(extras_fn, model: type[Outline] = BoardOutline):
    domain = Domain("d", roles=["owner"])
    boards = domain.aggregate(Board, name="board", path="boards")
    boards.outline_extras(model)(extras_fn)
    service = DomainService(domain, InMemoryStore(), AllowAllAuthorizer())
    board = (await service.create("board", {"title": "Plan"}, ctx())).aggregate_id
    return await service.outline("board", board, OWNER)


async def test_extras_may_not_return_a_field_the_model_does_not_declare():
    """A misspelt key would otherwise be dropped by the model and the declared default served in its place."""

    class Defaulted(Outline):
        brief: str = ""

    with pytest.raises(OutlineExtrasError, match="breif"):
        await _outline_with(lambda state: {"breif": state["title"]}, Defaulted)


async def test_extras_must_return_a_dict():
    with pytest.raises(OutlineExtrasError, match="dict"):
        await _outline_with(lambda state: None)


def test_the_model_may_not_redeclare_a_library_field():
    """The library owns `version` and the fold; a subclass that retypes one changes the outline contract."""

    class Retyped(Outline):
        version: str  # type: ignore[assignment]

    domain = Domain("d", roles=["owner"])
    boards = domain.aggregate(Board, name="board", path="boards")
    with pytest.raises(OutlineExtrasError, match="version"):
        boards.outline_extras(Retyped)


class OwnerOnly:
    """Only OWNER may see anything; everyone else gets not_found (R23)."""

    async def can_read(self, principal, meta) -> bool:
        return principal.actor_id == OWNER.actor_id

    async def can_write(self, principal, meta) -> bool:
        return principal.actor_id == OWNER.actor_id


async def test_extras_never_run_for_a_missing_or_unauthorized_aggregate():
    """The authorizer-gated load comes first: not-yours and missing are the same 404, and the hook sees nothing."""
    seen: list[dict] = []
    domain = Domain("d", roles=["owner", "viewer"])
    boards = domain.aggregate(Board, name="board", path="boards")
    boards.outline_extras(BoardOutline)(lambda state: seen.append(state) or {"brief": "", "open_tasks": []})
    service = DomainService(domain, InMemoryStore(), OwnerOnly())
    board = (await service.create("board", {"title": "Plan"}, ctx())).aggregate_id
    for principal, aggregate_id in [(VIEWER, board), (OWNER, "no-such-board")]:
        with pytest.raises(NotFoundError):
            await service.outline("board", aggregate_id, principal)
    assert seen == []


async def test_an_extras_failure_bubbles_and_is_not_served():
    def broken(state: dict) -> dict:
        raise RuntimeError("extras broke")

    with pytest.raises(RuntimeError, match="extras broke"):
        await _outline_with(broken)

    domain = Domain("d", roles=["owner"])
    domain.aggregate(Board, name="board", path="boards").outline_extras(BoardOutline)(broken)
    service = DomainService(domain, InMemoryStore(), AllowAllAuthorizer())
    board = (await service.create("board", {"title": "Plan"}, ctx())).aggregate_id
    transport = httpx.ASGITransport(app=make_app(domain, service), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        assert (await http.get(f"/boards/{board}/outline")).status_code == 500


async def test_two_types_with_same_named_outline_models_keep_distinct_schemas():
    class Note(Item):
        title: str

    class Card(Aggregate):
        title: str
        notes: list[Note] = Field(default_factory=list)

    domain = Domain("d", roles=["owner"])
    for cls, name, field in [(Board, "board", "brief"), (Card, "card", "summary")]:
        model = pydantic.create_model("BoardOutline", __base__=Outline, **{field: (str, "")})
        domain.aggregate(cls, name=name, path=f"{name}s").outline_extras(model)(lambda state, f=field: {f: ""})
    service = DomainService(domain, InMemoryStore(), AllowAllAuthorizer())
    async with client_for(make_app(domain, service)) as http:
        schema = (await http.get("/openapi.json")).json()
    refs = {
        path: schema["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
        for path in ("/boards/{aggregate_id}/outline", "/cards/{aggregate_id}/outline")
    }
    assert len(set(refs.values())) == 2
    components = schema["components"]["schemas"]
    board_ref, card_ref = (ref.rsplit("/", 1)[1] for ref in refs.values())
    assert "brief" in components[board_ref]["properties"]
    assert "summary" in components[card_ref]["properties"]
