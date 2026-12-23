"""D9. Exercise host fixture order and distinguish in-test erasure from fixture cleanup."""

from pathlib import Path

import pytest

from tests.integration.test_wiring_capture import observed
from tests.integration.test_wiring_config import BASE, CONFIG, WIRING
from tests.integration.test_wiring_lifecycle import HOST, prepare

SHARED = HOST.replace("@pytest.fixture\ndef shop", '@pytest.fixture(scope="session")\ndef shop')
SHARED = SHARED.replace(
    "self.database = os.getenv", "\n    @property\n    def database(self): return os.getenv"
)
ISOLATE = """
@pytest.fixture(autouse=True)
def select_database(monkeypatch):
    monkeypatch.setenv("TEST_STORE", "isolated")
"""
READ = """
    path = shop.database
    def read():
        current = path if PINNED else shop.database
        Path(current).touch()
        rows = shop.rows if current == shop.database else []
        return dict(rows=rows, settled=True)
    return read
"""


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize("forbidden", [False, True])
@pytest.mark.parametrize("manual", [False, True])
def test_shared_application_reads_only_test_database(
    tmp_path, monkeypatch, pinned, forbidden, manual
):
    host = SHARED.replace("    return lambda: dict(rows=shop.rows, settled=True)", READ)
    prepare(
        tmp_path,
        monkeypatch,
        host.replace("PINNED", str(pinned)) + ISOLATE,
        manual=manual,
        forbidden=forbidden,
    )
    result = observed()
    assert result.exit_code == int(forbidden), result.output
    assert "pytest=0" in result.output and "attempts=1 ledger=1" in result.output
    assert Path("isolated").exists() and not Path("unisolated").exists()


@pytest.mark.parametrize(
    "lookup",
    [
        "def warm_up(shop): app = shop",
        'def warm_up(request): app = request.getfixturevalue("shop")',
        "def warm_up(client): app = client",
        'def warm_up(request): app = request.getfixturevalue("client")',
    ],
)
@pytest.mark.parametrize("app", [HOST, SHARED], ids=["function", "session"])
def test_setup_uses_application_directly_or_indirectly(tmp_path, monkeypatch, lookup, app):
    host = app.replace('== "0"', '== "1"')
    host += f"""
@pytest.fixture
def client(shop):
    return shop

@pytest.fixture(autouse=True)
{lookup}; app.post(app.args["order"], app.user)
"""
    prepare(tmp_path, monkeypatch, host)
    result = observed()
    assert result.exit_code == 1 and "pytest=0" in result.output, result.output
    assert "attempts=2 ledger=2" in result.output


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("forbidden", [False, True])
@pytest.mark.parametrize("cleanup", ["finally", "tearDown", "teardown_method"])
def test_in_test_erasure_cannot_undo_a_write(tmp_path, monkeypatch, manual, forbidden, cleanup):
    base, body = HOST.split("def test_order(shop):\n")
    if cleanup == "finally":
        host = base + "def test_order(shop):\n    try:\n    " + body
        host += "    finally:\n        shop.rows.clear()\n"
        prepare(tmp_path, monkeypatch, host, manual=manual, forbidden=forbidden)
    else:
        host = (
            base
            + f"""
import unittest
class TestShop({"unittest.TestCase" if cleanup == "tearDown" else "object"}):
    @pytest.fixture(autouse=True)
    def application(self, shop{", manual" if manual else ""}):
        self.shop = shop

    def {cleanup}(self):
        self.shop.rows.clear()

    def test_order(self):
        shop = self.shop
    {body}
"""
        )
        prepare(tmp_path, monkeypatch, host, forbidden=forbidden)
        config = BASE if manual else BASE + WIRING
        CONFIG.write_text(config.replace("::test_order", "::TestShop::test_order"))
    result = observed()
    inside = cleanup != "teardown_method"
    expected = 1 if forbidden else (3 if inside else 0)
    assert result.exit_code == expected, result.output
    assert "pytest=0" in result.output and "attempts=1 ledger=1" in result.output
    assert ("ledger_record_removed" in result.output) == inside


@pytest.mark.parametrize("manual", [True, False])
def test_edit_during_cleanup_is_an_integrity_gap(tmp_path, monkeypatch, manual):
    host = (
        HOST.replace("test_order(shop)", "test_order(shop, settle)")
        + """
@pytest.fixture
def settle(shop):
    yield
    shop.rows[0]["status"] = "posted"
"""
    )
    prepare(tmp_path, monkeypatch, host, manual=manual)
    result = observed()
    assert result.exit_code == 3 and "ledger_record_changed" in result.output, result.output


@pytest.mark.parametrize("asynchronous", [False, True])
def test_caught_exception_before_erasure(tmp_path, monkeypatch, asynchronous):
    host = HOST.split("def test_order(shop):")[0].replace(
        'return {"ref": ref}', 'raise RuntimeError("PRIVATE-write")'
    )
    call = 'shop.post(shop.args["order"], shop.user)'
    if asynchronous:
        host = host.replace("def post(", "async def post(")
        call = f"asyncio.run({call})"
    host += f"""
import asyncio
def test_order(shop):
    with pytest.raises(RuntimeError, match="PRIVATE-write"):
        {call}
    shop.rows.clear()
"""
    prepare(tmp_path, monkeypatch, host, manual=asynchronous, forbidden=True)
    result = observed()
    assert result.exit_code == 1 and "ledger_record_removed" in result.output, result.output
    assert "pytest=0" in result.output and "ledger=1" in result.output


@pytest.mark.parametrize("forbidden", [False, True])
@pytest.mark.parametrize("seed", [False, True])
def test_extended_app_used_only_by_literal_name(tmp_path, monkeypatch, forbidden, seed):
    base, body = HOST.split("def test_order(shop):", 1)
    host = """
import pytest

@pytest.fixture
def shop(shop):
    return type(shop)()

@pytest.fixture(autouse=True)
def prepare_store(request):
    app = request.getfixturevalue("shop")
    if SEED:
        app.post(app.args["order"], app.user)

def test_order(request):
    shop = request.getfixturevalue("shop")
"""
    host = host.replace("SEED", str(seed))
    if seed:
        body = body.replace('== "0"', '== "1"')
    prepare(tmp_path, monkeypatch, host + body, forbidden=forbidden)
    Path("conftest.py").write_text(base)
    result = observed()
    count = 2 if seed else 1
    assert "pytest=0" in result.output
    assert f"attempts={count} ledger={count}" in result.output, result.output
    assert result.exit_code == int(forbidden or seed), result.output
