import pytest

from tests.mdrag.fake_mdrag import FakeMdrag

KIND = "research.citation"


@pytest.fixture
def fake() -> FakeMdrag:
    """mdrag as the mirror sees it: the plugin's kind is owned, so writing it needs the app credential."""
    return FakeMdrag(owned_kinds={KIND})
