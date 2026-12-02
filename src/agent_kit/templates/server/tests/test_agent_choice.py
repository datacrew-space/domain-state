"""The agent is chosen by configuration alone: the same code runs a different agent when the settings name one,
and a name nothing provides is refused at start with the list of what is installed."""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
from agent_kit.plugins import AgentConfigError, UnknownAgentError, load_agent

from app.main import create_app_from_env
from app.settings import SettingsError, from_environ
from tests.fake_openai import build_fake_openai
from tests.support import WAIT_SECONDS, serve

SCOPE = "someone"


async def one_turn(app, text: str) -> list[dict]:
    """Sign in with the app's own local issuer, make a record, run a turn and return the record's transcript."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        token = (await client.post("/local/token", json={"subject": "someone"})).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        created = await client.post(
            "/records", headers=headers, json={"op_id": uuid.uuid4().hex, "scope_id": SCOPE, "data": {"title": "t"}}
        )
        record_id = created.json()["aggregate_id"]
        started = await client.post(
            f"/records/{record_id}/turns", headers=headers, json={"op_id": uuid.uuid4().hex, "text": text}
        )
        assert started.status_code == 202, started.text

        async def wait() -> list[dict]:
            while True:
                body = (await client.get(f"/records/{record_id}", headers=headers)).json()["aggregate"]
                if body["runs"] and body["runs"][0]["status"] != "running":
                    return body["transcript"]
                await asyncio.sleep(0.02)

        return await asyncio.wait_for(wait(), WAIT_SECONDS)


def environment(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for name in [
        n for n in ("APP_AGENT_PLUGIN", "APP_AGENT_SETTINGS", "APP_AGENT_API_KEY", "APP_AUTH") if n not in values
    ]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APP_DATABASE", ":memory:")
    monkeypatch.setenv("APP_AUTH", values.get("APP_AUTH", "local"))
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def test_the_default_agent_is_the_openai_compatible_plugin_at_a_local_endpoint():
    agent = load_agent(from_environ({"APP_AUTH": "local"}).agent)
    assert agent.name == "openai_compatible"


async def test_two_settings_run_two_different_agents_with_the_same_code(monkeypatch):
    environment(monkeypatch, APP_AGENT_PLUGIN="echo", APP_AGENT_SETTINGS='{"prefix": "first agent: "}')
    first = await one_turn(create_app_from_env(), "hello")

    with serve(build_fake_openai(reply="second agent answers")) as endpoint:
        environment(
            monkeypatch,
            APP_AGENT_PLUGIN="openai_compatible",
            APP_AGENT_SETTINGS=f'{{"base_url": "{endpoint}/v1", "model": "fake"}}',
        )
        second = await one_turn(create_app_from_env(), "hello")

    assert first[-1]["text"] == "first agent: hello"
    assert second[-1]["text"] == "second agent answers"


def test_an_unknown_agent_name_is_refused_and_the_installed_ones_are_listed(monkeypatch):
    environment(monkeypatch, APP_AGENT_PLUGIN="no_such_agent")
    with pytest.raises(UnknownAgentError) as refused:
        create_app_from_env()
    assert "no_such_agent" in str(refused.value)
    assert "echo" in str(refused.value) and "openai_compatible" in str(refused.value)


def test_a_plugin_setting_it_does_not_know_is_refused_without_repeating_the_value():
    with pytest.raises(AgentConfigError) as refused:
        load_agent({"plugin": "echo", "api_key": "sk-never-print-this"})  # pragma: allowlist secret (a made-up value)
    assert "sk-never-print-this" not in str(refused.value)


def test_a_settings_value_that_is_not_json_is_refused_without_repeating_it():
    with pytest.raises(SettingsError) as refused:
        from_environ({"APP_AUTH": "local", "APP_AGENT_SETTINGS": "{secret-looking-value"})
    assert "secret-looking-value" not in str(refused.value)
    assert "APP_AGENT_SETTINGS" in str(refused.value)


def test_the_app_does_not_start_without_an_explicit_identity_choice(monkeypatch):
    environment(monkeypatch)
    monkeypatch.delenv("APP_AUTH")
    with pytest.raises(SettingsError) as refused:
        create_app_from_env()
    assert "APP_AUTH" in str(refused.value)
    assert "local" in str(refused.value)  # it says what the development choice is


def test_an_empty_identity_choice_is_refused_too():
    with pytest.raises(SettingsError):
        from_environ({"APP_AUTH": ""})
