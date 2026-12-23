"""T09–T12. Diagnostics must come from configuration, never runtime values."""

from pathlib import Path

import pytest

from tests.integration.test_entry_history import run
from tests.integration.test_wiring_capture import HOST, project
from tests.integration.test_wiring_config import WIRING


@pytest.mark.parametrize(
    ("name", "prefix", "code"),
    [("shop", "", 0), ("absent", "", 3), ("external", "pytest_plugins=['external']\n", 0)],
)
def test_named_fixtures_without_session(tmp_path, monkeypatch, name, prefix, code):
    spec = WIRING.replace('fixture="shop"', f'fixture="{name}"')
    project(tmp_path, monkeypatch, spec=spec, host=prefix + HOST)
    result = run("doctor", code)
    assert "session_unresolved" not in result
    assert "refund-ok" in result and "jobs.create" in result
    assert ("运行时确认" in result) if not code else ("absent" in result)
    assert not Path("trace").exists()
