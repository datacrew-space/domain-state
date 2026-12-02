"""One agent turn, start to finish, through the app's own routes: the turn is recorded, the reply lands in the
transcript, and an inline agent's tool call writes to the record as the agent."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx

from tests.conftest import Running, make_app
from tests.fake_openai import build_fake_openai
from tests.support import WAIT_SECONDS, serve


async def start_turn(running: Running, headers: dict[str, str], record_id: str, text: str) -> httpx.Response:
    return await running.client.post(
        f"/records/{record_id}/turns", headers=headers, json={"op_id": uuid.uuid4().hex, "text": text}
    )


async def finished_record(running: Running, headers: dict[str, str], record_id: str) -> dict[str, Any]:
    """The record once its first turn is no longer running."""

    async def wait() -> dict[str, Any]:
        while True:
            body = (await running.client.get(f"/records/{record_id}", headers=headers)).json()["aggregate"]
            if body["runs"] and body["runs"][0]["status"] != "running":
                return body
            await asyncio.sleep(0.02)

    return await asyncio.wait_for(wait(), WAIT_SECONDS)


async def test_a_turn_is_recorded_and_its_reply_is_kept(running):
    headers = running.headers()
    record_id = await running.create_record(headers)

    started = await start_turn(running, headers, record_id, "hello there")

    assert started.status_code == 202, started.text
    record = await finished_record(running, headers, record_id)
    assert record["runs"][0]["status"] == "completed"
    assert record["runs"][0]["agent"] == "echo"
    assert [(item["role"], item["text"]) for item in record["transcript"]] == [
        ("user", "hello there"),
        ("assistant", "echo: hello there"),
    ]


async def test_a_turn_on_someone_elses_record_is_a_404_and_runs_nothing(running):
    record_id = await running.create_record(running.headers())
    stranger = running.headers("person-b", "person-b@example.test")

    response = await start_turn(running, stranger, record_id, "let me in")

    assert response.status_code == 404
    owner_view = (await running.client.get(f"/records/{record_id}", headers=running.headers())).json()["aggregate"]
    assert owner_view["runs"] == []


async def test_a_turn_with_nothing_in_it_is_refused_with_422(running):
    headers = running.headers()
    record_id = await running.create_record(headers)
    response = await running.client.post(f"/records/{record_id}/turns", headers=headers, json={"op_id": "x1"})
    assert response.status_code == 422


async def test_an_openai_compatible_agent_calls_a_tool_and_the_entry_is_written_by_the_agent():
    fake = build_fake_openai(reply="I added the entry.", entry_title="From the agent")
    with serve(fake) as endpoint:
        app, issuer = make_app({"plugin": "openai_compatible", "base_url": f"{endpoint}/v1", "model": "fake"})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app.test") as client:
            running = Running(app, issuer, client)
            headers = running.headers()
            record_id = await running.create_record(headers)

            started = await start_turn(running, headers, record_id, "add an entry")

            assert started.status_code == 202, started.text
            record = await finished_record(running, headers, record_id)
    assert record["runs"][0]["status"] == "completed", record["runs"][0]
    assert [e["title"] for e in record["entries"]] == ["From the agent"]
    assert record["transcript"][-1]["text"] == "I added the entry."
    sent = fake.state.requests
    assert len(sent) == 2, "one request for the tool call, one after its result"
    assert "ak1." not in str(sent), "the per-turn credential must never reach the model endpoint"
