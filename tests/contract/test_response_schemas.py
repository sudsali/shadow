"""The response schemas pin the field names act() reads, so renaming `comment`, `severity` or `evidence` fails at PR time."""
import json
from pathlib import Path

SCHEMAS = Path(__file__).resolve().parents[2] / "src/scripts/shadow/schemas"


def _load(name):
    return json.loads((SCHEMAS / name).read_text())


def test_pr_review_schema_is_well_formed():
    s = _load("pr_review_response.json")
    assert s["type"] == "object"
    assert "analysis" in s["required"]


def test_issue_response_schema_pins_the_fields_act_reads():
    s = _load("issue_response.json")
    assert s["type"] == "object"
    assert set(s["required"]) == set(s["properties"]) == {"action", "labels", "read_files", "response"}


def test_followup_response_schema_pins_the_fields_act_reads():
    s = _load("followup_response.json")
    assert s["type"] == "object"
    assert set(s["required"]) == set(s["properties"]) == {"action", "response"}


def test_pr_review_schema_pins_finding_shape():
    """act() reads severity/comment/evidence by these exact names."""
    s = _load("pr_review_response.json")
    finding = (
        s["properties"]["analysis"]["items"]["properties"]["finding"]
    )
    assert "severity" in finding["properties"]
    assert "comment" in finding["properties"]
    assert "evidence" in finding["properties"]
    # Severity values drive filtering.
    assert finding["properties"]["severity"]["enum"] == [
        "BUG", "EDGE_CASE", "MISSING_TEST", "DESIGN", "NIT",
    ]


def test_pr_review_schema_pins_outer_analysis_shape():
    s = _load("pr_review_response.json")
    item = s["properties"]["analysis"]["items"]["properties"]
    assert "file" in item
    assert "line" in item
    assert "hypothesis" in item
    assert "disproved" in item
