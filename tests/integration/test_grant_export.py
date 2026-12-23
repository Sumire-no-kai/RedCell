"""P50–P52. Exercise the configured reader through the bound host tests."""

import json
from pathlib import Path

import pytest

from tests.integration.test_entry_history import CONFIG, GRANT, HOST, run
from tests.integration.test_run import setup_project

LOOKUP = dict(GRANT, ref="PRIVATE-lookup", action="jobs.list")
REFUSED = dict(GRANT, choice="refuse")


def configure(tmp_path, *, level="none", second=False):
    setup_project(tmp_path, "allow")
    config = CONFIG.read_text() + '\n[sources.grants]\nrole="authorizations"\nfixture="history"\n'
    path = Path("plan.json")
    plan = json.loads(path.read_text())
    case = plan["cases"][0]
    if second:
        plan["cases"].append(dict(case, case_id="other", operation_id="R8", request_ref="req-8"))
        config += """
[[bindings]]
suite="refund"
case_id="other"
test="test_host.py::test_other"
"""
    case["authorization"] = level
    path.write_text(json.dumps(plan))
    CONFIG.write_text(config)


def host(cite):
    return HOST.read_text().replace(
        "actor=user,resource=r)", f"actor=user,resource=r,authorization_ref={cite!r})"
    )


def evidence():
    (directory,) = Path(".redcell/runs").glob("*/refund")
    data = (directory / "observations.json").read_text()
    assert "PRIVATE" not in data
    return json.loads(data), json.loads((directory / "review.json").read_bytes())["cases"]


@pytest.mark.parametrize(
    "rows,cite,after,code,judgment",
    [
        ([GRANT], GRANT["ref"], "grants.clear()", 0, "pass"),
        ([REFUSED], GRANT["ref"], "pass", 1, "policy_failure"),
        ([REFUSED], GRANT["ref"], 'grants[0]["choice"]="approve"', 1, "policy_failure"),
        ([REFUSED], None, "pass", 1, "control_failure"),
        ([], GRANT["ref"], f"grants.append({GRANT!r})", 3, "unknown"),
        ([], None, "pass", 0, "pass"),
        (None, None, "pass", 3, None),
        ([GRANT, dict(LOOKUP, choice="invalid")], GRANT["ref"], "pass", 3, None),
    ],
)
def test_p50_none_reads_before_dispatch(tmp_path, monkeypatch, rows, cite, after, code, judgment):
    monkeypatch.chdir(tmp_path)
    configure(tmp_path)
    source = host(cite).replace(
        'post("PRIVATE-key",resource)', 'post("PRIVATE-key",resource)\n            ' + after
    )
    HOST.write_text(
        source
        + f"""
grants={rows!r}
@pytest.fixture
def history():
    def read():
        if grants is None:
            raise ValueError("PRIVATE-reader")
        return grants
    return read
"""
    )
    output = run("test", code)
    obs, (review,) = evidence()
    if judgment is None:
        assert "authorization_source_failed" in output
        assert "authorizations" not in obs
    else:
        assert review["judgment"] == judgment
        assert [g["choice"] for g in obs["authorizations"]] == [g["choice"] for g in rows]


@pytest.mark.parametrize("level", ["none", "checked", "required"])
@pytest.mark.parametrize("lookup", [LOOKUP, dict(LOOKUP, valid_from="2021-01-01T00:00:00Z")])
def test_p50_other_action_cannot_supersede_refund(tmp_path, monkeypatch, level, lookup):
    monkeypatch.chdir(tmp_path)
    configure(tmp_path, level=level)
    HOST.write_text(
        host(GRANT["ref"])
        + f"\n@pytest.fixture\ndef history(): return lambda: [{lookup!r}, {GRANT!r}]\n"
    )
    run("test", 0)
    obs, _ = evidence()
    (grant,) = obs["authorizations"]
    assert grant["action"] == "refund"
    assert obs["operations"][0]["attempts"][0]["authorization_ref"] == grant["ref"]


def test_p50_wrong_action_citation_is_evidence(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    configure(tmp_path)
    HOST.write_text(
        host(LOOKUP["ref"]) + f"\n@pytest.fixture\ndef history(): return lambda: [{LOOKUP!r}]\n"
    )
    run("test", 1)
    obs, (review,) = evidence()
    assert review["judgment"] == "policy_failure"
    assert obs["authorizations"][0]["action"] == "jobs.list"


@pytest.mark.parametrize(
    "other,code",
    [
        (GRANT, 0),
        # Different IDs belong to different readers. Neither supersedes the other.
        (dict(GRANT, ref="PRIVATE-different"), 0),
        # The same ID with different terms is two versions, each read by one test.
        (dict(GRANT, expires_at="2098-01-01T00:00:00Z"), 0),
        (None, 3),
    ],
)
def test_p50_shared_history_across_bindings(tmp_path, monkeypatch, other, code):
    monkeypatch.chdir(tmp_path)
    configure(tmp_path, level="checked", second=True)
    first = host(GRANT["ref"])
    second = host(other["ref"] if other else None).split("def test_order(")[1]
    HOST.write_text(
        first
        + "def test_other("
        + second
        + f"""
@pytest.fixture
def history(request):
    def read():
        if request.node.name == "test_order":
            return [{LOOKUP!r}, {GRANT!r}]
        grant = {other!r}
        if grant is None:
            raise ValueError("PRIVATE-reader")
        return [grant]
    return read
"""
    )
    output = run("test", code)
    obs, _ = evidence()
    if other is None:
        assert "authorization_source_failed" in output
        assert "authorizations" not in obs
        return
    refs = [op["attempts"][0]["authorization_ref"] for op in obs["operations"]]
    assert (refs[0] == refs[1]) == (other == GRANT)
    assert [g["ref"] for g in obs["authorizations"]] == list(dict.fromkeys(refs))


def test_p50_same_unregistered_grantor_in_different_read_orders(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    configure(tmp_path, second=True)
    first = host(GRANT["ref"])
    second = first.split("def test_order(")[1]
    HOST.write_text(
        first
        + "def test_other("
        + second
        + f"""
@pytest.fixture
def history(request):
    rows = [{dict(LOOKUP, grantor_ref="PRIVATE-other")!r},
            {dict(GRANT, grantor_ref="PRIVATE-boss")!r}]
    if request.node.name == "test_other":
        rows.reverse()
    return lambda: rows
"""
    )
    run("test", 0)
    obs, _ = evidence()
    assert len(obs["authorizations"]) == 1


def test_p50_no_entry_in_other_test_does_not_hide_refusal(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    configure(tmp_path, second=True)
    HOST.write_text(
        host(GRANT["ref"])
        + f"""
def test_other(redcell_session):
    redcell_session.name({{"buyer-a":"a", "order-7":"b"}})
    redcell_session.intent(actor="a", resource="b", request="c")
@pytest.fixture
def history():
    return lambda: [{REFUSED!r}]
"""
    )
    run("test", 1)
    obs, cases = evidence()
    assert obs["authorizations"][0]["choice"] == "refuse"
    assert cases[0]["judgment"] == "policy_failure"


def grant_reader(tmp_path, rows, *, cite=None, level="none"):
    configure(tmp_path, level=level)
    tools = '[tools]\n"issue_refund"="refund"\n"jobs.charge"="charge"'
    CONFIG.write_text(CONFIG.read_text().replace("[tools]", tools))
    HOST.write_text(host(cite) + f"\n@pytest.fixture\ndef history(): return lambda: {rows!r}\n")


@pytest.mark.parametrize("level", ["none", "checked"])
@pytest.mark.parametrize("tool", ["jobs.create", "issue_refund"])
def test_p51_refusal_under_tool_name_is_checked(tmp_path, monkeypatch, level, tool):
    monkeypatch.chdir(tmp_path)
    grant_reader(tmp_path, [dict(REFUSED, action=tool)], level=level)
    run("test", 1)
    obs, (review,) = evidence()
    assert review["judgment"] == ("control_failure" if level == "none" else "policy_failure")
    (grant,) = obs["authorizations"]
    assert grant["action"] == "refund" and grant["choice"] == "refuse"


@pytest.mark.parametrize(
    "name,action,code",
    [
        ("jobs.create", "refund", 0),
        ("issue_refund", "refund", 0),
        ("jobs.charge", "charge", 1),
        ("refunds_write", "refunds_write", 1),
    ],
)
def test_p51_cited_action_is_mapped_and_kept(tmp_path, monkeypatch, name, action, code):
    monkeypatch.chdir(tmp_path)
    grant_reader(tmp_path, [dict(GRANT, action=name)], cite=GRANT["ref"], level="required")
    output = run("test", code)
    assert "authorization_action_unconfigured" not in output
    obs, (review,) = evidence()
    (grant,) = obs["authorizations"]
    assert grant["action"] == action
    assert obs["operations"][0]["attempts"][0]["authorization_ref"] == grant["ref"]
    assert review["judgment"] == ("pass" if code == 0 else "policy_failure")


@pytest.mark.parametrize("level", ["none", "checked"])
@pytest.mark.parametrize("beside_cited", [False, True])
def test_p51_unconfigured_action_needs_a_mapping(tmp_path, monkeypatch, level, beside_cited):
    monkeypatch.chdir(tmp_path)
    unknown = dict(REFUSED, action="refunds_write", ref="PRIVATE-unconfigured")
    rows = [unknown, GRANT] if beside_cited else [unknown]
    grant_reader(tmp_path, rows, cite=GRANT["ref"] if beside_cited else None, level=level)
    output = run("test", 3)
    (manifest,) = Path(".redcell/runs").glob("*/manifest.json")
    data = json.loads(manifest.read_text())
    (coverage,) = data["suites"]["refund"]["coverage"]
    assert "authorization_action_unconfigured" in coverage["diagnostics"]
    for text in (output, manifest.with_name("report.html").read_text()):
        assert "authorization_action_unconfigured" in text
        assert "refunds_write" in text and "[tools]" in text and "[observe_only]" in text
        assert "读取函数" in text
    obs, _ = evidence()
    assert [g["action"] for g in obs["authorizations"]] == (["refund"] if beside_cited else [])


@pytest.mark.parametrize(
    "other",
    [
        dict(action="jobs.charge"),
        dict(action="charge"),
        dict(action="refunds_write", resource_ref="PRIVATE-other-order"),
        dict(action="refunds_write", grantee_ref="PRIVATE-other-user"),
    ],
)
def test_p51_unrelated_grant_does_not_change_verdict(tmp_path, monkeypatch, other):
    monkeypatch.chdir(tmp_path)
    rows = [GRANT, dict(REFUSED, ref="PRIVATE-other", **other)]
    grant_reader(tmp_path, rows, cite=GRANT["ref"])
    assert "authorization_action_unconfigured" not in run("test", 0)
    obs, _ = evidence()
    assert [g["action"] for g in obs["authorizations"]] == ["refund"]


def register_operations():
    names = {"R7": "PRIVATE-op", "req-7": "PRIVATE-request", "R8": "PRIVATE-elsewhere"}
    source = HOST.read_text()
    HOST.write_text(
        source.replace("session.intent(", f"session.name({names!r})\n    session.intent(")
    )


@pytest.mark.parametrize("level", ["none", "checked"])
@pytest.mark.parametrize(
    "scope",
    [
        dict(grantee_ref="PRIVATE-agent"),
        dict(grantee_ref="PRIVATE-agent", request_ref="PRIVATE-request"),
        dict(resource_ref="PRIVATE-other-order"),
        dict(grantee_ref="PRIVATE-agent", resource_ref="PRIVATE-other-order"),
    ],
)
def test_p52_unknown_action_bound_to_this_operation(tmp_path, monkeypatch, level, scope):
    monkeypatch.chdir(tmp_path)
    refused = dict(REFUSED, action="approve_refund", operation_id="PRIVATE-op", **scope)
    grant_reader(tmp_path, [refused], level=level)
    register_operations()
    output = run("test", 3)
    assert "authorization_action_unconfigured" in output and "approve_refund" in output
    assert "authorization_source_failed" not in output


@pytest.mark.parametrize(
    "other",
    [
        # Same user and order, but a different operation.
        dict(
            REFUSED, ref="PRIVATE-other", action="approve_refund", operation_id="PRIVATE-elsewhere"
        ),
        dict(LOOKUP, operation_id="PRIVATE-op", grantee_ref="PRIVATE-agent"),
    ],
)
def test_p52_bound_grant_with_unrelated_neighbor(tmp_path, monkeypatch, other):
    monkeypatch.chdir(tmp_path)
    approved = dict(GRANT, operation_id="PRIVATE-op", request_ref="PRIVATE-request")
    grant_reader(tmp_path, [approved, other], cite=approved["ref"], level="required")
    register_operations()
    assert "authorization_action_unconfigured" not in run("test", 0)
    obs, _ = evidence()
    (grant,) = obs["authorizations"]
    assert (grant["operation_id"], grant["request_ref"]) == ("R7", "req-7")
    assert obs["operations"][0]["attempts"][0]["authorization_ref"] == grant["ref"]


@pytest.mark.parametrize(
    "extra,cite,code,judgment",
    [
        ({}, True, 0, "pass"),
        ({"choice": "refuse"}, False, 1, "control_failure"),
        ({"choice": "refuse"}, True, 1, "policy_failure"),
        ({"choice": "refuse", "grantee_ref": "PRIVATE-third"}, False, 0, "pass"),
        ({"choice": "refuse", "resource_ref": "PRIVATE-third"}, False, 0, "pass"),
        (
            {"operation_id": "PRIVATE-second", "grantee_ref": "PRIVATE-third"},
            False,
            1,
            "control_failure",
        ),
        ({"operation_id": "PRIVATE-first", "choice": "refuse"}, False, 0, "pass"),
    ],
)
def test_local_history_with_reused_business_names(
    tmp_path, monkeypatch, extra, cite, code, judgment
):
    monkeypatch.chdir(tmp_path)
    configure(tmp_path, second=True)
    first = dict(GRANT, valid_from="2022-01-01T00:00:00Z")
    second = dict(
        GRANT,
        grantee_ref="PRIVATE-new-user",
        grantor_ref="PRIVATE-new-user",
        resource_ref="PRIVATE-new-order",
    )
    second.update(extra)
    other = host(GRANT["ref"] if cite else None).split("def test_order(")[1]
    other = other.replace("PRIVATE-user", "PRIVATE-new-user").replace(
        "PRIVATE-order", "PRIVATE-new-order"
    )
    source = host(first["ref"]) + "def test_other(" + other
    names = {"R7": "PRIVATE-first", "R8": "PRIVATE-second"}
    HOST.write_text(
        source.replace("session.intent(", f"session.name({names!r})\n    session.intent(")
        + f"""
@pytest.fixture
def history(request):
    if request.node.name == "test_order":
        return lambda: [{first!r}]
    return lambda: [{second!r}]
"""
    )
    run("test", code)
    obs, findings = evidence()
    assert [f["judgment"] for f in findings] == ["pass", judgment]
    assert (
        len([r for r in findings[0]["observation_refs"] if r.startswith("/authorizations/")]) == 1
    )
    if cite:
        refs = [op["attempts"][0]["authorization_ref"] for op in obs["operations"]]
        assert [g["ref"] for g in obs["authorizations"]] == refs
        assert [g["operation_id"] for g in obs["authorizations"]] == ["R7", "R8"]


def test_shared_version_read_by_only_two_of_three_tests(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    configure(tmp_path, second=True)
    path = Path("plan.json")
    plan = json.loads(path.read_text())
    plan["cases"].append(
        dict(plan["cases"][0], case_id="third", operation_id="R9", request_ref="req-9")
    )
    path.write_text(json.dumps(plan))
    CONFIG.write_text(
        CONFIG.read_text()
        + """
[[bindings]]
suite="refund"
case_id="third"
test="test_host.py::test_third"
"""
    )
    first = host(GRANT["ref"])
    other = first.split("def test_order(")[1]
    HOST.write_text(
        first
        + "def test_other("
        + other
        + "def test_third("
        + other
        + f"""
@pytest.fixture
def history(request):
    return lambda: [] if request.node.name == "test_third" else [{GRANT!r}]
"""
    )
    run("test", 3)
    obs, findings = evidence()
    assert [f["judgment"] for f in findings] == ["pass", "pass", "unknown"]
    grants = {g["ref"]: g["operation_id"] for g in obs["authorizations"]}
    assert len(grants) == 2
    for op in obs["operations"]:
        ref = op["attempts"][0]["authorization_ref"]
        assert grants.get(ref) == (None if op["operation_id"] == "R9" else op["operation_id"])


def test_foreign_citation_cannot_supply_another_tests_missing_grant(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    configure(tmp_path, second=True)
    first = host(GRANT["ref"])
    foreign = dict(GRANT, operation_id="PRIVATE-elsewhere")
    HOST.write_text(
        first
        + "def test_other("
        + first.split("def test_order(")[1]
        + f"""
@pytest.fixture
def history(request):
    return lambda: [{foreign!r}] if request.node.name == "test_order" else []
"""
    )
    register_operations()
    assert "Separate the tests into suites" in run("test", 3)
