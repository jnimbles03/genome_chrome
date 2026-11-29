"""Spreadsheet formula injection in the team catalog CSV.

These tests fail while the vulnerability is present. An unauthenticated
client can store formula text through the team sync and update APIs, and
every team-dashboard exporter writes that text into the CSV as a live
formula. They pass once those APIs reject the request without writing it,
or store the text with the formula prefix removed, and once each
team-dashboard exporter prefixes a single quote on values that start with
``=``, ``+``, ``-``, ``@``, a tab, or a carriage return.

The exporter check feeds records through the real ``loadAllTeamForms`` and
``exportAllToCSV`` functions. The API checks use the Flask routes and
PostgreSQL ``forms`` table.

Run from the repository root, against a local PostgreSQL database named
``formgenome`` that accepts TCP connections on 127.0.0.1 as ``postgres``:

    DB_HOST=127.0.0.1 DB_PORT=5432 DB_NAME=formgenome DB_USER=postgres DB_PASSWORD= \\
      python -m pytest form-genome-structured-cloudrun/tests/test_team_csv_formula_injection.py -q

Sibling CSV writers that this attack does not reach are not covered:
``dashboard/dashboard.js`` and ``popup/reportGenerator.js`` export analyses
stored in the extension, and ``app/services/batch_processor.py`` stores LLM
output rather than the sync body.
"""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

os.environ.setdefault("DB_HOST", "127.0.0.1")
os.environ.setdefault("DB_PORT", "5432")
os.environ.setdefault("DB_NAME", "formgenome")
os.environ.setdefault("DB_USER", "postgres")
os.environ.setdefault("DB_PASSWORD", "")

CLOUD_RUN = Path(__file__).resolve().parents[1]
REPO_ROOT = CLOUD_RUN.parent
sys.path.insert(0, str(CLOUD_RUN))

import pytest
from main import create_app

HARNESS = Path(__file__).with_name("team_dashboard_export_harness.js")
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
ANALYZED_AT_MS = 1700000000000
SAFE_ANALYZED_AT_MS = 1600000000000
ANALYZED_AT_ISO = "2023-11-14T22:13:20.000Z"
SAFE_ANALYZED_AT_ISO = "2020-09-13T12:26:40.000Z"


def starts_formula(value):
    return isinstance(value, str) and value.startswith(FORMULA_PREFIXES)


def neutralize(value):
    """Cell text required once a formula prefix is prefixed with a quote."""
    text = "" if value is None else str(value)
    if text.startswith(FORMULA_PREFIXES):
        text = "'" + text
    return text


def parse_csv(text):
    """Parse the exporter's CSV. Rows are split on ``\\n`` only.

    A carriage return is data. ``exportAllToCSV`` joins rows with ``\\n`` and
    does not treat ``\\r`` as a row break, so the parser must not either.
    """
    rows = []
    row = []
    cell = []
    in_quotes = False
    index = 0
    while index < len(text):
        char = text[index]
        if in_quotes:
            if char == '"':
                if index + 1 < len(text) and text[index + 1] == '"':
                    cell.append('"')
                    index += 2
                    continue
                in_quotes = False
                index += 1
                continue
            cell.append(char)
            index += 1
            continue
        if char == '"':
            in_quotes = True
            index += 1
            continue
        if char == ",":
            row.append("".join(cell))
            cell = []
            index += 1
            continue
        if char == "\n":
            row.append("".join(cell))
            rows.append(row)
            row = []
            cell = []
            index += 1
            continue
        cell.append(char)
        index += 1
    if cell or row:
        row.append("".join(cell))
        rows.append(row)
    return rows


def test_csv_parser_keeps_quotes_commas_and_carriage_returns():
    text = 'a,"b,c","d""e"\n\t=1,\'=2\n'
    assert parse_csv(text) == [["a", "b,c", 'd"e'], ["\t=1", "'=2"]]


def team_dashboard_scripts():
    scripts = sorted(REPO_ROOT.glob("**/team-dashboard.js"))
    assert scripts, "no team-dashboard.js files found"
    return scripts


def export_team_csv(script, forms):
    payload = json.dumps({"ok": True, "forms": forms, "count": len(forms)})
    completed = subprocess.run(
        ["node", str(HARNESS), str(script)],
        input=payload.encode("utf-8"),
        capture_output=True,
        text=False,
        check=False,
    )
    stderr = completed.stderr.decode("utf-8", "replace")
    assert completed.returncode == 0, stderr
    # Keep carriage returns. text=True would turn them into newlines and split
    # a cell that the exporter left on one physical row.
    return completed.stdout.decode("utf-8")


def base_form(**overrides):
    form = {
        "analysis_id": "1",
        "user_id": "analyst-1",
        "form_name": "Benefits Enrollment",
        "entity_name": "Example Agency",
        "source_url": "https://example.invalid/forms/benefits.pdf",
        "complexity_score": 4,
        "nigo_score": 1,
        "confidence_tier": "High",
        "action_type": "enrollment",
        "llm_model": "Gemini 2.5 Flash",
        "pages": 2,
        "total_field_count": 8,
        "signature_required": False,
        "signature_count": 0,
        "notarization_required": False,
        "attachments_required": False,
        "attachment_count": 0,
        "payment_required": False,
        "payment_amount": "10.00",
        "identification_required": False,
        "conditional_logic": False,
        "third_party_involved": False,
        "witnesses_required": False,
        "deadlines_present": False,
        "form_purpose": "Annual enrollment",
        "industry_vertical": "Government",
        "industry_subvertical": "Benefits",
        "estimated_signer_time": "15 minutes",
        "estimated_processing_time": "2 days",
        "analyzed_at": SAFE_ANALYZED_AT_MS,
    }
    form.update(overrides)
    return form


def formula_form(token):
    return base_form(
        analysis_id="formula-%s" % token,
        user_id="=1337",
        form_name='=HYPERLINK("http://example.invalid/a,b","x")',
        entity_name="+=1+1",
        source_url='=WEBSERVICE("http://example.invalid/%s")' % token,
        complexity_score="=2+2",
        nigo_score="@SUM(A1)",
        confidence_tier="\t=1+1",
        action_type="\r=2+2",
        llm_model="Gemini 2.5 Flash",
        pages="=2*3",
        total_field_count="+2+2",
        signature_required=False,
        signature_count="@SUM(A1)",
        notarization_required=False,
        attachments_required=False,
        attachment_count="-4+4",
        payment_required=True,
        payment_amount="-10.00",
        identification_required=False,
        conditional_logic=False,
        third_party_involved=False,
        witnesses_required=False,
        deadlines_present=False,
        form_purpose="==1+1",
        industry_vertical="@SUM(A1:A9)",
        industry_subvertical="+1+1",
        estimated_signer_time="-1+1",
        estimated_processing_time="@NOW()",
        analyzed_at=ANALYZED_AT_MS,
    )


def safe_form(token):
    return base_form(
        analysis_id="safe-%s" % token,
        user_id="analyst-1",
        form_name='Acme, "North" Campus',
        entity_name="Hello, team",
        source_url="https://example.invalid/forms/%s.pdf" % token,
        payment_amount="10.00",
        form_purpose="line1\nline2",
        industry_vertical="Score = 5",
        analyzed_at=SAFE_ANALYZED_AT_MS,
    )


def expected_formula_cells(form):
    yes_no = {True: "Yes", False: "No"}
    return {
        "Form Name": neutralize(form["form_name"]),
        "Entity Name": neutralize(form["entity_name"]),
        "LLM Model": "Gemini 2.5 Flash",
        "PDF URL": neutralize(form["source_url"]),
        "Pages": neutralize(form["pages"]),
        "Total Fields": neutralize(form["total_field_count"]),
        "Complexity Score": neutralize(form["complexity_score"]),
        "NIGO Score": neutralize(form["nigo_score"]),
        "Confidence Tier": neutralize(form["confidence_tier"]),
        "Action Type": neutralize(form["action_type"]),
        "Signature Required": yes_no[form["signature_required"]],
        "Signature Count": neutralize(form["signature_count"]),
        "Notarization Required": yes_no[form["notarization_required"]],
        "Attachments Required": yes_no[form["attachments_required"]],
        "Attachment Count": neutralize(form["attachment_count"]),
        "Payment Required": yes_no[form["payment_required"]],
        "Payment Amount": neutralize(form["payment_amount"]),
        "Identification Required": yes_no[form["identification_required"]],
        "Conditional Logic": yes_no[form["conditional_logic"]],
        "Third Party Involved": yes_no[form["third_party_involved"]],
        "Witnesses Required": yes_no[form["witnesses_required"]],
        "Deadlines Present": yes_no[form["deadlines_present"]],
        "Form Purpose": neutralize(form["form_purpose"]),
        "Industry Vertical": neutralize(form["industry_vertical"]),
        "Industry Subvertical": neutralize(form["industry_subvertical"]),
        "Estimated Signer Time": neutralize(form["estimated_signer_time"]),
        "Estimated Processing Time": neutralize(form["estimated_processing_time"]),
        "Analyzed Date": ANALYZED_AT_ISO,
        "User ID": neutralize(form["user_id"]),
    }


def test_team_dashboard_exporters_prefix_formula_cells():
    token = uuid.uuid4().hex
    dangerous = formula_form(token)
    safe = safe_form(token)
    expected = expected_formula_cells(dangerous)

    for script in team_dashboard_scripts():
        csv_text = export_team_csv(script, [dangerous, safe])
        rows = parse_csv(csv_text)
        assert len(rows) == 3, (script, rows)
        header, formula_row, safe_row = rows
        assert len(formula_row) == len(header), (script, header, formula_row)
        assert len(safe_row) == len(header), script
        formula_cells = dict(zip(header, formula_row))
        safe_cells = dict(zip(header, safe_row))

        for column, cell in expected.items():
            assert column in formula_cells, (script, header)
            assert formula_cells[column] == cell, (
                script,
                column,
                formula_cells[column],
                cell,
            )

        assert safe_cells["Form Name"] == 'Acme, "North" Campus'
        assert safe_cells["Entity Name"] == "Hello, team"
        assert safe_cells["Form Purpose"] == "line1\nline2"
        assert safe_cells["Payment Amount"] == "10.00"
        assert safe_cells["Industry Vertical"] == "Score = 5"
        assert safe_cells["User ID"] == "analyst-1"
        assert safe_cells["Analyzed Date"] == SAFE_ANALYZED_AT_ISO
        assert safe_cells["Signature Required"] == "No"


@pytest.fixture(scope="module")
def client():
    app = create_app()
    app.config["TESTING"] = True
    with app.test_client() as test_client:
        yield test_client


def sync(client, user_id, form_data):
    return client.post(
        "/api/team/sync",
        json={"user_id": user_id, "form_data": form_data},
        headers={"Content-Type": "application/json"},
    )


def catalog(client):
    response = client.get("/api/team/forms?limit=1000")
    assert response.status_code == 200, response.data
    body = response.get_json()
    assert body["ok"] is True
    return body["forms"]


def forms_with_token(forms, token):
    return [form for form in forms if token in json.dumps(form)]


def assert_form_has_no_formula(form):
    for key, value in form.items():
        assert not starts_formula(value), (key, value)


def test_unauthenticated_sync_does_not_store_formula_text(client):
    benign_token = uuid.uuid4().hex
    benign_url = "https://example.invalid/forms/%s.pdf" % benign_token
    benign = sync(
        client,
        "analyst-1",
        {
            "form_name": "Benefits Enrollment",
            "entity_name": 'Acme, "North" Campus',
            "source_url": benign_url,
            "complexity_score": 4,
            "payment_amount": "10.00",
            "form_purpose": "Annual enrollment",
            "action_type": "enrollment",
        },
    )
    assert benign.status_code == 200, benign.data
    assert benign.get_json()["ok"] is True
    stored_benign = [
        form for form in catalog(client) if form.get("source_url") == benign_url
    ]
    assert len(stored_benign) == 1
    assert stored_benign[0]["form_name"] == "Benefits Enrollment"
    assert stored_benign[0]["entity_name"] == 'Acme, "North" Campus'
    assert stored_benign[0]["payment_amount"] == "10.00"
    assert stored_benign[0]["form_purpose"] == "Annual enrollment"
    assert stored_benign[0]["action_type"] == "enrollment"
    assert stored_benign[0]["user_id"] == "analyst-1"

    token = uuid.uuid4().hex
    dangerous_url = '=WEBSERVICE("http://example.invalid/%s")' % token
    dangerous = sync(
        client,
        "=1337",
        {
            "form_name": '=HYPERLINK("http://example.invalid/a,b","x")',
            "entity_name": "+=1+1",
            "source_url": dangerous_url,
            "complexity_score": 4,
            "pages": "=2*3",
            "total_field_count": "+2+2",
            "nigo_score": "@SUM(A1)",
            "signature_count": "@SUM(A1)",
            "attachment_count": "-4+4",
            "confidence_tier": "\t=1+1",
            "action_type": "\r=2+2",
            "payment_amount": "-10.00",
            "form_purpose": "==1+1",
            "industry_vertical": "@SUM(A1:A9)",
            "industry_subvertical": "+1+1",
            "estimated_signer_time": "-1+1",
            "estimated_processing_time": "@NOW()",
        },
    )
    forms = catalog(client)
    planted = [
        form
        for form in forms
        if token in (form.get("source_url") or "")
    ]
    if dangerous.status_code >= 400:
        assert planted == [], dangerous.data
    else:
        assert dangerous.status_code == 200, dangerous.data
        assert len(planted) == 1, dangerous.data
        assert_form_has_no_formula(planted[0])
    for form in forms_with_token(forms, token):
        assert_form_has_no_formula(form)


def test_unauthenticated_update_does_not_store_formula_text(client):
    token = uuid.uuid4().hex
    source_url = "https://example.invalid/forms/update-%s.pdf" % token
    created = sync(
        client,
        "analyst-1",
        {
            "form_name": "Benefits Enrollment",
            "entity_name": "Example Agency",
            "source_url": source_url,
            "complexity_score": 4,
            "payment_amount": "10.00",
            "form_purpose": "Annual enrollment",
            "action_type": "enrollment",
        },
    )
    assert created.status_code == 200, created.data
    before_rows = [form for form in catalog(client) if form.get("source_url") == source_url]
    assert len(before_rows) == 1
    renamed = client.post(
        "/api/team/update",
        json={
            "analysis_id": before_rows[0]["analysis_id"],
            "form_data": {
                "form_name": "Renamed Benefits",
                "entity_name": "Example Agency",
            },
        },
        headers={"Content-Type": "application/json"},
    )
    assert renamed.status_code == 200, renamed.data
    renamed_rows = [form for form in catalog(client) if form.get("source_url") == source_url]
    assert len(renamed_rows) == 1
    assert renamed_rows[0]["form_name"] == "Renamed Benefits"

    response = client.post(
        "/api/team/update",
        json={
            "analysis_id": renamed_rows[0]["analysis_id"],
            "form_data": {
                "form_name": '=HYPERLINK("http://example.invalid/a,b","x")',
                "entity_name": "+=1+1",
                "action_type": "\r=2+2",
                "payment_amount": "-10.00",
                "form_purpose": "==1+1",
                "confidence_tier": "\t=1+1",
                "industry_vertical": "@SUM(A1:A9)",
                "industry_subvertical": "+1+1",
                "estimated_signer_time": "-1+1",
                "estimated_processing_time": "@NOW()",
                "pages": "=2*3",
                "total_field_count": "+2+2",
                "nigo_score": "@SUM(A1)",
                "signature_count": "@SUM(A1)",
                "attachment_count": "-4+4",
            },
        },
        headers={"Content-Type": "application/json"},
    )
    after_rows = [form for form in catalog(client) if form.get("source_url") == source_url]
    assert len(after_rows) == 1
    after = after_rows[0]
    if response.status_code >= 400:
        assert after["form_name"] == "Renamed Benefits"
        assert after["entity_name"] == "Example Agency"
        assert after["action_type"] == "enrollment"
        assert after["payment_amount"] == "10.00"
        assert after["form_purpose"] == "Annual enrollment"
    else:
        assert response.status_code == 200, response.data
        assert after["entity_name"] != "Example Agency"
        assert_form_has_no_formula(after)
    assert_form_has_no_formula(after)


def test_synced_catalog_export_has_no_live_formula(client):
    token = uuid.uuid4().hex
    source_url = '=WEBSERVICE("http://example.invalid/export-%s")' % token
    response = sync(
        client,
        "=1337",
        {
            "form_name": '=HYPERLINK("http://example.invalid/a,b","x")',
            "entity_name": "+=1+1",
            "source_url": source_url,
            "complexity_score": 4,
            "action_type": "\r=2+2",
            "payment_amount": "@SUM(A1:A9)",
            "form_purpose": "==1+1",
            "confidence_tier": "\t=1+1",
        },
    )
    forms = catalog(client)
    planted = [form for form in forms if token in json.dumps(form)]
    if response.status_code >= 400:
        assert planted == [], response.data
        return
    assert response.status_code == 200, response.data
    assert len(planted) == 1

    script = REPO_ROOT / "FormGenome_Extension_Final_Fixed" / "dashboard" / "team-dashboard.js"
    csv_text = export_team_csv(script, planted)
    rows = parse_csv(csv_text)
    assert len(rows) >= 2
    for row in rows[1:]:
        for cell in row:
            assert not starts_formula(cell), cell
    returned = planted[0]
    header = rows[0]
    exported = dict(zip(header, rows[1]))
    for key, value in returned.items():
        if not isinstance(value, str) or not starts_formula(value):
            continue
        column = {
            "form_name": "Form Name",
            "entity_name": "Entity Name",
            "source_url": "PDF URL",
            "action_type": "Action Type",
            "payment_amount": "Payment Amount",
            "form_purpose": "Form Purpose",
            "confidence_tier": "Confidence Tier",
            "user_id": "User ID",
        }[key]
        assert exported[column] == "'" + value
