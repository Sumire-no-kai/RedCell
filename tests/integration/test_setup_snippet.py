"""T01–04. Setup never collects, imports or writes the host."""

import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from redcell.cli import app

HOST = """from pathlib import Path
Path("imported").touch()
def test_buy(shop):
    shop.tools.refund("PRIVATE-order",user="PRIVATE-actor")
"""
CONF = """import pytest
from pathlib import Path
def pytest_collection_modifyitems():
    Path("collected").touch()
@pytest.fixture
def shop():
    Path("executed").touch()
"""


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("tests").mkdir()
    Path("conftest.py").write_text(CONF)
    path = Path("tests/test_bill.py")
    path.write_text(HOST)
    return path


def invoke(*args):
    def tree():
        return {str(p): p.read_bytes() if p.is_file() else None for p in Path().rglob("*")}

    before = tree()
    result = CliRunner().invoke(app, ["init", *args], input="")
    assert tree() == before
    assert "PRIVATE" not in result.output
    return result


def test_setup_never_executes_host(host):
    r = invoke("--setup", "--target", str(host) + "::test_buy")
    assert r.exit_code == 0, (r.output, r.exception)
    assert "conftest.py:6" in r.output
    assert "tests/test_bill.py:4" in r.output
    assert "tools.refund" in r.output and "shop" in r.output
    assert "待确认" in r.output
    snippet = tomllib.loads(r.output)
    assert snippet["bindings"][0] == {"test": "tests/test_bill.py::test_buy"}
    assert "# actor" in r.output
    assert invoke("--setup", "--target", str(host)).exit_code == 0


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (["--setup"], 3),
        (["--target", "x.py"], 2),
        (["--setup", "--example", "none"], 2),
        (["--example", "shopagent", "--setup"], 2),
        (["--setup", "--target", "missing.py::test_buy"], 3),
        (["--setup", "--target", "tests/test_bill.py::test_other"], 3),
        (["--setup", "--target", "../foo.py"], 4),
        (["--setup", "--target", "tests/test_bill.py::"], 4),
        (["--setup", "--target", "bad.md"], 4),
        (["--setup", "--target", "/tmp/host.py"], 4),
    ],
)
def test_setup_statuses(host, args, code):
    result = invoke(*args)
    assert result.exit_code == code, (result.output, result.exception)


@pytest.mark.parametrize("problem", ["syntax", "oversize", "parent", "link"])
def test_boundaries(host, problem):
    if problem == "syntax":
        host.write_text("bad PRIVATE (")
    elif problem == "oversize":
        host.write_text("#" * 1048577)
    elif problem == "parent":
        Path("tests/conftest.py").symlink_to("../conftest.py")
    else:
        Path("linked").symlink_to("tests", target_is_directory=True)
        host = Path("linked/test_bill.py")
    assert invoke("--setup", "--target", str(host)).exit_code == 4


def test_ambiguous_and_dynamic(host):
    host.write_text(HOST + "\ndef test_next(): pass\n")
    assert invoke("--setup", "--target", str(host)).exit_code == 3
    host.write_text(HOST + HOST)
    assert invoke("--setup", "--target", f"{host}::test_buy").exit_code == 3
    host.write_text("@pytest.mark.parametrize('key',[1,2])\ndef test_one(key): pass")
    assert invoke("--setup", "--target", f"{host}::test_one").exit_code == 3
    r = invoke("--setup", "--target", f"{host}::test_one[1]")
    assert r.exit_code == 0
    assert "运行时确认" in r.output


def test_class_parameters_require_an_exact_instance(host):
    host.write_text(
        "@pytest.mark.parametrize('flag', [1, 2])\n"
        "class TestOrders:\n"
        "    def test_buy(self, shop, flag): shop.post(flag)\n"
    )
    node = f"{host}::TestOrders::test_buy"
    for target in (str(host), node):
        assert invoke("--setup", "--target", target).exit_code == 3
    assert invoke("--setup", "--target", node + "[1]").exit_code == 0


@pytest.mark.parametrize(
    "expr",
    [
        '[shop.strip() for shop in [" A "]]',
        "{shop.strip() for shop in shop.labels() if shop.upper()}",
        "{key: shop.strip() for key, shop in shop.labels()}",
        "(shop.strip() for group in shop.labels() for shop in group.split())",
        "[[shop.strip() for shop in group] for group in shop.labels()]",
    ],
)
def test_comprehension_names_do_not_suggest_fixture_calls(host, expr):
    host.write_text(f"def test_buy(shop):\n    values = {expr}\n    shop.refund()\n")
    r = invoke("--setup", "--target", f"{host}::test_buy")
    assert r.exit_code == 0
    assert 'patch="refund"' in r.output
    assert ('patch="labels"' in r.output) is ("shop.labels()" in expr)
    assert "shop.strip" not in r.output and "shop.upper" not in r.output


@pytest.mark.parametrize(
    "block",
    [
        "choose = lambda shop=shop.source(): shop.local()",
        "def choose(*, shop=shop.source()): return shop.local()",
        "async def choose(shop, /): return shop.local()",
        "for shop in shop.source(): shop.local()\n    shop.other_local()",
        "with shop.source() as shop: shop.local()\n    shop.other_local()",
        "with shop.source() as (shop, x), shop.local(): pass",
    ],
)
def test_setup_distinguishes_local_bindings(host, block):
    host.write_text(f"def test_buy(shop):\n    shop.refund()\n    {block}\n")
    result = invoke("--setup", "--target", f"{host}::test_buy")
    assert result.exit_code == 0
    assert 'patch="refund"' in result.output
    assert ('patch="source"' in result.output) == ("shop.source()" in block)
    assert "shop.local" not in result.output and "shop.other_local" not in result.output
