"""An app made from the template names none of our hosts or private services, and installs from a clean environment.

The first is checked on every run by searching the instantiated files. The second builds a virtual environment, so it
is slow and needs `uv` and the network; it runs only when RUN_INSTALL_TEST=1."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agent_kit.instantiate import instantiate

REPO = Path(__file__).resolve().parents[2]

# Hosts and private services of the people who made the template. A name here appearing in an app that outsiders
# will instantiate would leak where we run things.
PRIVATE_NAMES = re.compile(
    r"datacrew\.space|datacrew-space|jaewilson07|emmabot|bonker|cubby|infisical|mdrag|letta|paperclip|"
    r"trigger\.dev|langfuse|hector|tailscale|\.ts\.net|\b192\.168\.|\b10\.\d+\.\d+\.\d+\b",
    re.IGNORECASE,
)
"""The earlier sign-on package (dc-auth) is named nowhere in an app: sign-in is the imported `agent_kit.identity`,
which is built on crew-auth."""
DCAUTH_PATTERN = re.compile(r"dc[_-]auth|datacrew_issuer", re.IGNORECASE)


def findings(root: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if PRIVATE_NAMES.search(line):
                found.append(f"{relative}:{number}: private name")
            if DCAUTH_PATTERN.search(line):
                found.append(f"{relative}:{number}: dc-auth named in the app")
    return found


def test_an_instantiated_app_names_none_of_our_hosts_or_private_services(tmp_path):
    instantiate(tmp_path / "app", name="notes")
    assert findings(tmp_path / "app") == []


def test_the_check_finds_a_name_that_is_planted(tmp_path):
    root = tmp_path / "app"
    instantiate(root, name="notes")
    (root / "app" / "main.py").write_text("HOST = 'https://api.datacrew.space'\n", encoding="utf-8")
    (root / "app" / "domain.py").write_text("import dc_auth\n", encoding="utf-8")
    assert sorted(findings(root)) == [
        "app/domain.py:1: dc-auth named in the app",
        "app/main.py:1: private name",
    ]


def test_the_default_install_names_no_package_index_and_no_verification_library(tmp_path):
    root = tmp_path / "app"
    instantiate(root, name="notes")
    text = (root / "pyproject.toml").read_text(encoding="utf-8")
    dependencies = text.split("dependencies = [", 1)[1].split("]", 1)[0]
    assert "auth" not in dependencies and "jwt" not in dependencies.lower()
    assert "index-url" not in text.lower() and "[[tool.uv" not in text and "http" not in dependencies


def test_an_instantiated_app_has_no_sign_in_or_key_set_files_and_names_no_jwt_library(tmp_path):
    """Sign-in is the imported `agent_kit.signin`: nothing in the app decodes a token, caches keys or signs a cookie."""
    root = tmp_path / "app"
    instantiate(root, name="notes")
    names = sorted(p.name for p in (root / "app").glob("*.py"))
    assert not [n for n in names if any(word in n for word in ("signin", "jwks", "session", "cookie"))], names
    for path in (root / "app").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "import jwt" not in text and "JwksCache" not in text, f"{path.name} carries token code"


@pytest.mark.skipif(
    os.environ.get("RUN_INSTALL_TEST") != "1", reason="slow: builds a virtual environment (RUN_INSTALL_TEST=1)"
)
def test_a_clean_environment_installs_the_app_and_its_tests_pass_with_no_edits(tmp_path):
    uv = shutil.which("uv")
    assert uv, "uv is needed for this test"
    app = tmp_path / "notes-app"
    instantiate(app, name="notes", domain_state=f"domain-state[fastapi,agent-kit] @ {REPO.as_uri()}")
    venv = tmp_path / "venv"
    subprocess.run([uv, "venv", "--python", "3.13", str(venv)], check=True)
    python = venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    subprocess.run([uv, "pip", "install", "--python", str(python), "-e", f"{app}[dev]"], check=True)
    result = subprocess.run(
        [str(python), "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=app, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-1000:]
