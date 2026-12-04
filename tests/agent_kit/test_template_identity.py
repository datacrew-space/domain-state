"""An app made from the template carries no identity or JWKS code of its own (issue #89).

Sign-in comes from the importable `agent_kit.identity` module, built on crew-auth. The app's own test suite is the
public boundary: it signs users in through the local issuer, refuses forged and expired tokens, and keeps tenants
apart, and it must pass with nothing in `app/` but the wiring."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from agent_kit.instantiate import instantiate

IDENTITY_FILE = re.compile(r"identity|jwks|signin", re.IGNORECASE)
VERIFICATION_IMPORT = re.compile(r"^\s*(import|from)\s+(jwt|crew_auth|dc_auth|cryptography)\b", re.MULTILINE)


def app_files(root: Path) -> list[Path]:
    return sorted((root / "app").rglob("*.py"))


def test_the_app_has_no_identity_or_jwks_files_of_its_own(tmp_path):
    instantiate(tmp_path / "notes", name="notes")
    own = [p.name for p in (tmp_path / "notes").rglob("*") if p.is_file() and IDENTITY_FILE.search(p.name)]
    assert sorted(own) == ["test_identity.py", "test_signin.py"], "only the app's sign-in tests may carry the name"


def test_the_app_imports_no_token_or_key_library_and_signs_in_through_the_module(tmp_path):
    instantiate(tmp_path / "notes", name="notes")
    importers = [p.name for p in app_files(tmp_path / "notes") if VERIFICATION_IMPORT.search(p.read_text("utf-8"))]
    assert importers == []
    main = (tmp_path / "notes" / "app" / "main.py").read_text(encoding="utf-8")
    assert "from agent_kit.identity import" in main


def test_the_app_does_not_depend_on_a_verification_library_directly(tmp_path):
    instantiate(tmp_path / "notes", name="notes")
    text = (tmp_path / "notes" / "pyproject.toml").read_text(encoding="utf-8")
    dependencies = text.split("dependencies = [", 1)[1].split("]", 1)[0]
    assert "jwt" not in dependencies.lower() and "crew-auth" not in dependencies
    assert "app.identity" not in text


def test_an_app_made_from_the_template_passes_its_own_sign_in_tests(tmp_path):
    """Local sign-in, a forged token, an expired token and tenant isolation, through the imported module."""
    app = tmp_path / "notes"
    instantiate(app, name="notes")
    registered = tmp_path / "site" / "notes-0.1.0.dist-info"
    registered.mkdir(parents=True)
    (registered / "METADATA").write_text("Metadata-Version: 2.1\nName: notes\nVersion: 0.1.0\n", encoding="utf-8")
    # What `pip install` of the app records: its own entry points, so the offline `echo` agent is found by name.
    (registered / "entry_points.txt").write_text("[agent_kit.agents]\necho = app.echo_agent:build\n", encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_identity.py", "-q", "-p", "no:cacheprovider"],
        cwd=app,
        env={**os.environ, "PYTHONPATH": str(tmp_path / "site")},
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-1000:]
