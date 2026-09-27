"""The pytest adapter, used exactly as a domain repo would: one import, one assignment."""

import subprocess
import sys
from pathlib import Path

from domain_state.testing.pytest_plugin import make_conformance_tests
from tests.conformance.apps import estimate_setup

test_estimate_conforms = make_conformance_tests(estimate_setup)

ROOT = Path(__file__).resolve().parents[2]
DOMAIN_REPO_TEST_FILE = """
from domain_state.testing.pytest_plugin import make_conformance_tests
from tests.conformance.apps import research_setup

test_research_conforms = make_conformance_tests(research_setup)
"""


def test_a_five_line_file_generates_one_test_per_check_and_skips_what_the_profile_lacks(tmp_path):
    test_file = tmp_path / "test_domain_conforms.py"
    test_file.write_text(DOMAIN_REPO_TEST_FILE)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", str(test_file), "-q", "-rs", "-p", "no:cacheprovider", "--rootdir", str(ROOT)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "11 passed, 2 skipped" in result.stdout, result.stdout
    assert "C11 history survives identity rename: profile supplies no rename_identity hook" in result.stdout
