"""One turn in a real browser: the page signs in with the local issuer, sends a message, and shows the agent's reply
and the entry the agent wrote. The model is a fake OpenAI-compatible endpoint. Skipped (never faked) when Playwright
or a browser is not installed."""

from __future__ import annotations

import pytest

playwright_api = pytest.importorskip("playwright.sync_api")

from agent_kit.plugins import load_agent  # noqa: E402

from app.identity_local import LocalIdentity, LocalIssuer  # noqa: E402
from app.main import build_app, open_store  # noqa: E402
from app.settings import Settings  # noqa: E402
from tests.fake_openai import build_fake_openai  # noqa: E402
from tests.support import serve  # noqa: E402

pytestmark = pytest.mark.browser

REPLY = "Done: I added an entry."
ENTRY = "From the agent"


@pytest.fixture
def browser():
    with playwright_api.sync_playwright() as driver:
        try:
            instance = driver.chromium.launch()
        except playwright_api.Error as err:
            pytest.skip(f"no browser can be launched: {str(err).splitlines()[0]}")
        yield instance
        instance.close()


def test_a_person_sends_a_message_and_sees_the_agents_reply_and_entry(browser):
    with serve(build_fake_openai(reply=REPLY, entry_title=ENTRY)) as endpoint:
        settings = Settings(
            database=":memory:",
            agent={"plugin": "openai_compatible", "base_url": f"{endpoint}/v1", "model": "fake"},
        )
        app = build_app(
            settings,
            identity=LocalIdentity(LocalIssuer()),
            agent=load_agent(settings.agent),
            store=open_store(":memory:"),
        )
        with serve(app) as url:
            page = browser.new_page()
            page.goto(f"{url}/")
            playwright_api.expect(page.locator("#send")).to_be_enabled(timeout=15000)
            page.fill("#msg", "please add an entry")
            page.click("#send")
            playwright_api.expect(page.locator("#reply")).to_contain_text(REPLY, timeout=30000)
            playwright_api.expect(page.locator("#entries")).to_contain_text(ENTRY, timeout=30000)
            page.close()
