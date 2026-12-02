"""A fake OpenAI-compatible chat-completions endpoint, so a turn can run with no model and no network.

On the first request of a turn it asks for one tool call (it picks, from the tools it was offered, the one whose
name ends in `create_entry`); once the conversation holds that tool's result it streams `reply` as the answer.
`requests` keeps every request body, so a test can see what the app sent."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse

TOOL_SUFFIX = "create_entry"


def _chunk(delta: dict[str, Any], finish: str | None = None) -> str:
    body = {
        "id": "chatcmpl-fake",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(body)}\n\n"


def build_fake_openai(*, reply: str = "Done: I added an entry.", entry_title: str = "From the agent") -> FastAPI:
    app = FastAPI(title="fake openai")
    requests: list[dict[str, Any]] = []
    app.state.requests = requests

    @app.post("/v1/chat/completions")
    async def completions(request: Request) -> StreamingResponse:
        body = await request.json()
        requests.append(body)
        messages = body.get("messages", [])
        offered = [tool["function"]["name"] for tool in body.get("tools", [])]

        def stream() -> Iterator[str]:
            if any(m.get("role") == "tool" for m in messages):
                half = len(reply) // 2
                yield _chunk({"role": "assistant", "content": reply[:half]})
                yield _chunk({"content": reply[half:]})
                yield _chunk({}, "stop")
            else:
                names = [name for name in offered if name.endswith(TOOL_SUFFIX)]
                if not names:
                    raise HTTPException(status_code=400, detail=f"no tool ending in {TOOL_SUFFIX!r} was offered")
                arguments = json.dumps(app.state.tool_arguments(messages, entry_title))
                function = {"name": names[0], "arguments": arguments}
                yield _chunk(
                    {
                        "role": "assistant",
                        "tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": function}],
                    }
                )
                yield _chunk({}, "tool_calls")
            yield "data: [DONE]\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    app.state.tool_arguments = lambda messages, title: {"title": title}
    return app
