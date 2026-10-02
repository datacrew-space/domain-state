"""The core package imports nothing from the mdrag extra, and installing without it still imports."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"


def test_importing_the_core_does_not_load_the_extra_or_its_http_client():
    code = (
        "import sys, domain_state, domain_state.citations, domain_state.service;"
        "bad = [m for m in sys.modules if m == 'domain_state.mdrag' or m.startswith('domain_state.mdrag.')];"
        "assert not bad, bad;"
        "assert 'httpx' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True, env={"PYTHONPATH": str(SRC)})


def test_no_core_module_names_the_extra():
    offenders = [
        p.name
        for p in (SRC / "domain_state").glob("*.py")
        if "domain_state.mdrag" in p.read_text() or "from domain_state import mdrag" in p.read_text()
    ]
    assert offenders == []
