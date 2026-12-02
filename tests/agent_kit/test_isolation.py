"""The web layers are optional: the port, the runner and the test kit import without FastAPI or httpx."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"


def _run(code: str) -> None:
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    subprocess.run([sys.executable, "-c", code], check=True, env=env, timeout=60)


def test_the_port_the_runner_and_the_test_kit_load_no_web_framework():
    _run(
        "import sys, agent_kit, agent_kit.port, agent_kit.turns, agent_kit.testing;"
        "loaded = [m for m in ('fastapi', 'starlette', 'httpx') if m in sys.modules];"
        "assert not loaded, loaded"
    )


def test_the_http_and_tool_layers_are_what_load_the_web_stack():
    _run(
        "import sys, agent_kit.http, agent_kit.tools;"
        "assert 'fastapi' in sys.modules and 'httpx' in sys.modules"
    )
