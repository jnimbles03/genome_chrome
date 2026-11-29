"""Team CSV exports must neutralize spreadsheet formulas.

An unauthenticated POST /api/team/sync (and POST /api/team/update) stores text
fields, GET /api/team/forms returns them, and each team dashboard writes a CSV
when Export CSV is clicked. A cell whose text starts with =, +, -, or @ is a
formula when the file is opened in a spreadsheet. The export must keep the
original text and prefix one single quote, including when the value also
contains a comma, a quote, or a newline.

These tests fail while that prefix is missing.

Not exercised here, because a synced team form is not an input they read:
personal dashboard exportAllToCSV (browser or chrome local storage only) in
dashboard/dashboard.js and the copies under FormGenome_Extension_*/dashboard
and extracted_chrome_share/dashboard, and popup generateCSVContent /
downloadCSV in popup/reportGenerator.js and the matching extension copies.
A leading tab or carriage return is also outside the prefix rule above.
"""

import csv
import io
import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest

os.environ.setdefault("DB_HOST", "127.0.0.1")
os.environ.setdefault("DB_PORT", "5432")
os.environ.setdefault("DB_USER", "formgenome")
os.environ.setdefault("DB_PASSWORD", "")
os.environ.setdefault("DB_NAME", "formgenome")

API_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = API_DIR.parent
TEST_DIR = Path(__file__).resolve().parent
EXPORTER = TEST_DIR / "export_team_csv.js"

import sys

sys.path.insert(0, str(API_DIR))

from app.services.storage import get_db  # noqa: E402
from main import create_app  # noqa: E402

FORMULA_PREFIXES = ("=", "+", "-", "@")

# Text submitted through the public sync body. Markers stay free of formula
# prefixes so a row can still be found after neutralization.
FORMULA_FORM = {
    "user_id": "=userid",
    "form_name": '=HYPERLINK("http://example.invalid/x","n")',
    "entity_name": "+1+1",
    "source_url": "-2+3",
    "payment_amount": "@SUM(A1)",
    "form_purpose": "=1+1,2",
    "confidence_tier": "=High",
    "action_type": "+approve",
    "industry_vertical": "marker-formulas",
    "industry_subvertical": "-sub",
    "estimated_signer_time": "@5 min",
    "estimated_processing_time": "=2 days",
    "pages": "=1+1",
    "signature_count": "=2",
}

SAFE_FORM = {
    "user_id": "user_safe",
    "form_name": "total=5",
    "entity_name": "Acme, Inc",
    "source_url": "http://example.invalid/safe.pdf",
    "payment_amount": "100.00",
    "form_purpose": "File a claim",
    "confidence_tier": "High",
    "action_type": "submit",
    "industry_vertical": "marker-safe",
    "industry_subvertical": "payroll",
    "estimated_signer_time": "10 min",
    "estimated_processing_time": "2 days",
    "pages": 2,
    "signature_count": 1,
}

MINUS_FORM = {
    "user_id": "user_minus",
    "form_name": "Fee form",
    "entity_name": "Payroll",
    "source_url": "http://example.invalid/fee.pdf",
    "payment_amount": "-10",
    "form_purpose": "Fee",
    "confidence_tier": "High",
    "action_type": "pay",
    "industry_vertical": "marker-minus",
    "industry_subvertical": "fees",
    "estimated_signer_time": "1 min",
    "estimated_processing_time": "1 day",
    "pages": 1,
    "signature_count": 0,
}

NEWLINE_FORM = {
    "user_id": "user_newline",
    "form_name": "=1+1\n2",
    "entity_name": "Newline Co",
    "source_url": "http://example.invalid/newline.pdf",
    "payment_amount": "5",
    "form_purpose": "Wrapped",
    "confidence_tier": "High",
    "action_type": "file",
    "industry_vertical": "marker-newline",
    "industry_subvertical": "records",
    "estimated_signer_time": "3 min",
    "estimated_processing_time": "1 day",
    "pages": 1,
    "signature_count": 0,
}

UPDATE_BEFORE = {
    "user_id": "user_update",
    "form_name": "Original Title",
    "entity_name": "Original Entity",
    "source_url": "http://example.invalid/update.pdf",
    "payment_amount": "20",
    "form_purpose": "Original purpose",
    "confidence_tier": "High",
    "action_type": "file",
    "industry_vertical": "marker-update",
    "industry_subvertical": "records",
    "estimated_signer_time": "4 min",
    "estimated_processing_time": "1 day",
    "pages": 1,
    "signature_count": 0,
}

UPDATE_AFTER = {
    "form_name": '=HYPERLINK("http://example.invalid/y","edited")',
    "entity_name": "+edited",
    "payment_amount": "@SUM(B1)",
    "form_purpose": "=edited,1",
}

HEADER_TO_FIELD = {
    "Form Name": "form_name",
    "Entity Name": "entity_name",
    "PDF URL": "source_url",
    "Pages": "pages",
    "Confidence Tier": "confidence_tier",
    "Action Type": "action_type",
    "Signature Count": "signature_count",
    "Payment Amount": "payment_amount",
    "Form Purpose": "form_purpose",
    "Industry Vertical": "industry_vertical",
    "Industry Subvertical": "industry_subvertical",
    "Estimated Signer Time": "estimated_signer_time",
    "Estimated Processing Time": "estimated_processing_time",
    "User ID": "user_id",
}


def _team_dashboards():
    paths = sorted(REPO_ROOT.glob("**/team-dashboard.js"))
    assert paths, "no team dashboard scripts found"
    return paths


def _sync_payload(fields):
    """Same keys the extension posts from services/sync.js."""
    form_data = {
        "form_name": fields["form_name"],
        "entity_name": fields["entity_name"],
        "source_url": fields["source_url"],
        "complexity_score": 3,
        "nigo_score": 1,
        "pages": fields["pages"],
        "total_field_count": 4,
        "confidence_tier": fields["confidence_tier"],
        "action_type": fields["action_type"],
        "signature_required": False,
        "signature_count": fields["signature_count"],
        "notarization_required": False,
        "attachments_required": False,
        "attachment_count": 0,
        "payment_required": True,
        "payment_amount": fields["payment_amount"],
        "identification_required": False,
        "conditional_logic": False,
        "third_party_involved": False,
        "witnesses_required": False,
        "deadlines_present": False,
        "form_purpose": fields["form_purpose"],
        "industry_vertical": fields["industry_vertical"],
        "industry_subvertical": fields["industry_subvertical"],
        "estimated_signer_time": fields["estimated_signer_time"],
        "estimated_processing_time": fields["estimated_processing_time"],
        "analyzed_at": 1700000000000,
    }
    return {"user_id": fields["user_id"], "analysis_id": f"analysis_{uuid.uuid4().hex}", "form_data": form_data}


def _expected_cell(original):
    text = str(original)
    if text[:1] in FORMULA_PREFIXES:
        return "'" + text
    return text


@pytest.fixture(scope="module")
def team_forms_payload(tmp_path_factory):
    app = create_app()
    client = app.test_client()
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("TRUNCATE forms RESTART IDENTITY")

    for fields in (FORMULA_FORM, SAFE_FORM, MINUS_FORM, NEWLINE_FORM, UPDATE_BEFORE):
        response = client.post("/api/team/sync", json=_sync_payload(fields))
        assert response.status_code == 200, response.get_data(as_text=True)
        assert response.get_json()["ok"] is True

    listed = client.get("/api/team/forms?limit=1000")
    assert listed.status_code == 200
    body = listed.get_json()
    assert body["ok"] is True
    update_row = next(row for row in body["forms"] if row["industry_vertical"] == "marker-update")

    updated = client.post(
        "/api/team/update",
        json={
            "analysis_id": update_row["analysis_id"],
            "form_data": {
                "form_name": UPDATE_AFTER["form_name"],
                "entity_name": UPDATE_AFTER["entity_name"],
                "payment_amount": UPDATE_AFTER["payment_amount"],
                "form_purpose": UPDATE_AFTER["form_purpose"],
            },
        },
    )
    assert updated.status_code == 200, updated.get_data(as_text=True)
    assert updated.get_json()["ok"] is True

    listed = client.get("/api/team/forms?limit=1000")
    assert listed.status_code == 200
    body = listed.get_json()
    alias = client.get("/api/records_unique?limit=1000")
    assert alias.status_code == 200
    assert alias.get_json()["forms"] == body["forms"]

    payload_path = tmp_path_factory.mktemp("forms") / "team-forms.json"
    payload_path.write_text(json.dumps(body))
    return payload_path


@pytest.mark.parametrize("dashboard_js", _team_dashboards(), ids=lambda path: str(path.relative_to(REPO_ROOT)))
def test_team_csv_export_neutralizes_formula_prefixes(dashboard_js, team_forms_payload, tmp_path):
    html_path = dashboard_js.with_name("team-dashboard.html")
    assert html_path.is_file(), html_path
    out_path = tmp_path / "export.csv"
    completed = subprocess.run(
        ["node", str(EXPORTER), str(html_path), str(dashboard_js), str(team_forms_payload), str(out_path)],
        cwd=str(TEST_DIR),
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    csv_text = out_path.read_text()
    rows = list(csv.reader(io.StringIO(csv_text)))
    assert rows, "export was empty"
    header = rows[0]
    for column in HEADER_TO_FIELD:
        assert column in header, header
    marker_index = header.index("Industry Vertical")
    by_marker = {row[marker_index]: row for row in rows[1:]}

    expectations = {
        "marker-formulas": FORMULA_FORM,
        "marker-safe": SAFE_FORM,
        "marker-minus": MINUS_FORM,
        "marker-newline": NEWLINE_FORM,
        "marker-update": {**UPDATE_BEFORE, **UPDATE_AFTER},
    }
    for marker, fields in expectations.items():
        assert marker in by_marker, f"{marker} was not in the export from {dashboard_js}"
        row = by_marker[marker]
        for column, field in HEADER_TO_FIELD.items():
            cell = row[header.index(column)]
            expected = _expected_cell(fields[field])
            assert cell == expected, (
                f"{dashboard_js.name} column {column} for {marker}: "
                f"got {cell!r}, expected {expected!r}"
            )
