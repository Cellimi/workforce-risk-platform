"""The in-browser demo's bridge says what the API says.

`demo/bridge.py` stands in for the API inside the visitor's browser. Each view here is set
against the API's answer to the same request, on the same county, so that the shareable
demo can never show a figure, or release a small group, that the product itself would not.
"""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from wri_engine.api.main import app
from wri_engine.api.state import STATE
from wri_engine.generator import generate
from wri_engine.paths import SYNTHETIC_DIR

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "demo"))
import bridge  # noqa: E402

HOT = {"role_family": "corrections_officer", "work_location": "Main Detention Center"}
EXEC = "leadership"
ADMIN = "consultant"


@pytest.fixture(scope="module")
def county(tmp_path_factory):
    folder = tmp_path_factory.mktemp("county")
    generate(seed=20260917).write(folder)
    STATE.load(folder)
    yield folder, TestClient(app)
    STATE.load(SYNTHETIC_DIR / "sample")


def call(demo: bridge.Demo, view: str, **args) -> dict:
    out = json.loads(demo.call(view, json.dumps(args)))
    assert "error" not in out, out
    return out


def api(client, path, role, session, method="get", **kw):
    headers = {"X-WRI-Role": role, "X-WRI-Session": session}
    response = getattr(client, method)(path, headers=headers, **kw)
    assert response.status_code == 200, response.text
    return response.json()


def same(a: dict, b: dict, *, skip=("caption", "agency_note")) -> None:
    strip = lambda d: {k: v for k, v in d.items() if k not in skip}  # noqa: E731
    assert json.loads(json.dumps(strip(a), default=str)) == json.loads(
        json.dumps(strip(b), default=str)
    )


def test_the_headline_and_the_matrix_are_the_apis(county):
    folder, client = county
    demo = bridge.Demo(folder)
    same(call(demo, "summary", role=EXEC), api(client, "/costs/summary", "executive", "b1"))
    # A fresh reader on each side: suppression depends on what that reader was shown before.
    for rows, cols in (("role_family", "misconduct_category"), ("department", "action_type")):
        ours = call(demo, "matrix", role=EXEC, rows=rows, cols=cols)
        theirs = api(client, f"/costs/matrix?rows={rows}&cols={cols}", "executive", "b1")
        same(ours, theirs)
        assert ours["suppression"]["suppressed_cells"] > 0


@pytest.mark.parametrize(("role", "api_role"), [(EXEC, "executive"), (ADMIN, "admin")])
@pytest.mark.parametrize("by", ["misconduct", "overall"])
def test_patterns_release_what_the_api_releases(county, role, api_role, by):
    folder, client = county
    demo = bridge.Demo(folder)
    session = f"b-{role}-{by}"
    same(
        call(demo, "hotspots", role=role, by=by),
        api(client, f"/detection/hotspots?by={by}", api_role, session),
    )
    same(
        call(demo, "drift", role=role, by=by),
        api(client, f"/detection/drift?by={by}", api_role, session),
    )


def test_a_leadership_reader_gets_no_records_and_no_appraisal(county):
    folder, _client = county
    demo = bridge.Demo(folder)
    for name in ("actions", "library"):
        assert "error" in json.loads(demo.call(name, json.dumps({"role": EXEC})))
    assert "error" in json.loads(demo.call("appraise", json.dumps({"role": EXEC, **HOT})))
    refused = json.loads(demo.call("set_overrides", json.dumps({"role": EXEC, "overrides": {}})))
    assert "error" in refused


def test_one_action_is_explained_line_by_line_as_the_api_explains_it(county):
    folder, client = county
    demo = bridge.Demo(folder)
    top = call(demo, "actions", role=ADMIN)["actions"][0]
    ours = call(demo, "action", role=ADMIN, action_id=top["action_id"])
    theirs = api(client, f"/costs/actions/{top['action_id']}", "admin", "b2")
    assert ours["net"] == theirs["net"]
    assert [i["formula"] for i in ours["line_items"]] == [
        i["formula"] for i in theirs["line_items"]
    ]
    assert [a["id"] for a in ours["assumptions_used"]] == [
        a["id"] for a in theirs["assumptions_used"]
    ]


def test_an_appraisal_is_the_apis_with_the_same_placeholder_sentence(county):
    folder, client = county
    demo = bridge.Demo(folder)
    body = {
        **HOT,
        "misconduct_category": "attendance_awol",
        "name": "Childcare subsidy",
        "library_id": "childcare_subsidy",
        "one_time_cost_per_person": "0",
        "annual_cost_per_person": "3000",
        "people_covered": 20,
        "years": 3,
        "targets": ["attendance_awol"],
        "reduction_low": "0.05",
        "reduction_expected": "0.15",
        "reduction_high": "0.30",
        "basis": "Library figures",
    }
    ours = call(demo, "appraise", role=ADMIN, **body)
    theirs = api(client, "/interventions/appraise", "admin", "b3", method="post", json=body)
    same(ours, theirs)
    assert ours["placeholder_note"]


def test_the_visitors_own_values_move_every_view(county):
    folder, _client = county
    demo = bridge.Demo(folder)
    before = call(demo, "summary", role=EXEC)["total_net"]
    changed = call(
        demo, "set_overrides", role=ADMIN, overrides={"c4_outside_counsel_hourly_rate": "500"}
    )
    assert changed["net_before"] == before != changed["net_after"]
    assert call(demo, "summary", role=EXEC)["total_net"] == changed["net_after"]
    listed = call(demo, "assumptions", role=ADMIN)
    assert listed["override_count"] == 1
    bad = json.loads(
        demo.call("set_overrides", json.dumps({"role": ADMIN, "overrides": {"nope": "1"}}))
    )
    assert "error" in bad
    call(demo, "reset")
    assert call(demo, "summary", role=EXEC)["total_net"] == before


#: What a person would choose for the county's own codes on the mapping screen.
COUNTY_CODES = {
    "employees": {
        "flsa_status": {"K": "7k", "N": "non_exempt", "E": "exempt"},
        "separation_reason": {
            "RES": "voluntary_resignation",
            "RET": "retirement",
            "PRB": "end_of_probation",
            "LAY": "layoff",
            "RFC": "removal_for_cause",
            "RILR": "resignation_in_lieu_of_removal",
        },
    },
    "actions": {
        "action_type": {
            "CNS": "documented_counseling",
            "WRP": "written_reprimand",
            "SP1": "suspension_1_3",
            "SP2": "suspension_4_14",
            "SP3": "suspension_15_plus",
            "DEM": "demotion",
            "RMV": "removal",
        },
        "investigation_type": {"IAD": "internal_affairs", "SUP": "supervisory", "HRI": "hr"},
        "deciding_official_level": {
            "1": "supervisor",
            "2": "division_head",
            "3": "department_head",
            "4": "county_administrator",
        },
    },
    "appeals": {
        "forum": {"GRV": "grievance_step", "CSB": "civil_service_board", "ARB": "arbitration"},
        "outcome": {
            "SUS": "sustained",
            "PND": "pending",
            "STL": "settled",
            "OVR": "overturned",
            "MIT": "mitigated",
        },
    },
    "separations": {
        "separation_reason": {"RFC": "removal_for_cause", "RILR": "resignation_in_lieu_of_removal"}
    },
}


def test_an_export_in_its_own_layout_is_mapped_previewed_and_loaded(county, tmp_path, monkeypatch):
    """The county's raw export, as a visitor would bring their own: the suggestion matches
    the columns, a person finishes what it cannot know, and only then does it load."""
    folder, _client = county
    monkeypatch.setattr(bridge, "INTAKE_DIR", tmp_path / "intake")
    demo = bridge.Demo(folder)
    offered = call(demo, "intake_sample")
    assert "hr_disc_actn.csv" in offered["files"]
    mapping = offered["suggestion"]["suggested_mapping"]
    # As suggested, three required employee fields have no column: nothing is usable yet.
    first = call(demo, "intake_preview", mapping=mapping)
    assert first["ready_to_commit"] is False
    refused = json.loads(demo.call("intake_commit", json.dumps({"mapping": mapping})))
    assert "error" in refused
    assert call(demo, "meta")["synthetic"] is True, "a refused load changes nothing"

    employees = mapping["tables"]["employees"]
    employees["columns"]["job_family"] = "CLASS_CD"
    employees["constants"].update(
        {"work_schedule": "weekday_8", "turnover_profile": "civilian_standard"}
    )
    for table, fields in COUNTY_CODES.items():
        mapping["tables"][table]["values"].update(fields)
    preview = call(demo, "intake_preview", mapping=mapping, client_name="Test County")
    assert preview["ready_to_commit"] is True
    assert preview["counts"]["actions"] > 500
    # Only the misconduct codes are left, and they are kept as the client's own categories.
    assert set(preview["codes_to_translate"]) == {"actions"}
    assert set(preview["codes_to_translate"]["actions"]) == {"misconduct_category"}

    meta = call(demo, "intake_commit", mapping=mapping, client_name="Test County")
    assert meta["synthetic"] is False and meta["agency"] == "Test County"
    summary = call(demo, "summary", role=EXEC)
    assert summary["actions_costed"] > 500 and Decimal(summary["total_net"]) > 0
