"""The port's value types and event union."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from agent_kit.port import (
    AGENT_EVENT,
    Done,
    ErrorEvent,
    ReplyDelta,
    ToolFinished,
    TurnAction,
    TurnInput,
    render_input,
)


def test_a_turn_needs_text_or_actions():
    with pytest.raises(ValidationError):
        TurnInput()
    assert TurnInput(text="hi").actions == []
    assert TurnInput(actions=[TurnAction(name="approve", payload={"id": 1})]).text is None


def test_action_names_are_snake_case():
    with pytest.raises(ValidationError):
        TurnAction(name="Approve It")


def test_one_renderer_carries_text_then_actions():
    turn = TurnInput(text="go", actions=[TurnAction(name="pick", payload={"b": 2, "a": 1})])
    assert render_input(turn) == 'go\n[action pick] {"a": 1, "b": 2}'
    assert render_input(TurnInput(actions=[TurnAction(name="skip")])) == "[action skip] {}"


def test_events_round_trip_through_the_closed_union():
    events = [
        ReplyDelta(text="a"),
        ToolFinished(call_id="c1", name="t", status="ok"),
        Done(conversation_ref="conv-1"),
        ErrorEvent(code="agent_failed", message="boom"),
    ]
    for event in events:
        assert AGENT_EVENT.validate_python(event.model_dump(mode="json")) == event


def test_the_union_refuses_unknown_types_and_extra_fields():
    with pytest.raises(ValidationError):
        AGENT_EVENT.validate_python({"type": "thinking", "text": "x"})
    with pytest.raises(ValidationError):
        AGENT_EVENT.validate_python({"type": "reply_delta", "text": "x", "extra": 1})
    with pytest.raises(ValidationError):
        AGENT_EVENT.validate_python({"type": "error", "code": "made_up", "message": "x"})


def test_done_needs_a_ref_and_a_delta_needs_text():
    with pytest.raises(ValidationError):
        Done(conversation_ref="")
    with pytest.raises(ValidationError):
        ReplyDelta(text="")
