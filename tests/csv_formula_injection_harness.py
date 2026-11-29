"""Build the analysis records the extension stores, using the real analyzer.

The model call is replaced with a stub that may return a string only when that
string is present in the user prompt the analyzer built from the PDF. Tab and
carriage-return prefixes are not preserved by clean_text, so those two values
are returned as model JSON and then copied by analyze_pdf_file unchanged.
"""

from __future__ import annotations

import json
import logging
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

logging.disable(logging.CRITICAL)

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "form-genome-structured-cloudrun"))

import app.api.analyze as analyze  # noqa: E402

PDF_FORMULAS = {
    "title": "=1+1",
    "form_purpose": '=HYPERLINK("http://203.0.113.10/c","Open")',
    "action_type": "@SUM(A2)",
    "payment_amount": "+10+20",
    "industry_vertical": "-2+3",
}
# Copied from model JSON by analyze_pdf_file. clean_text collapses these
# prefixes when they come from the PDF, so they are not PDF needles.
MODEL_JSON_FORMULAS = {
    "industry_subvertical": "\t=1+1",
    "estimated_signer_time": "\r=1+1",
}
BENIGN = {
    "title": "Benefits Enrollment",
    "form_purpose": "Application for a benefit",
    "action_type": "Signature Required",
    "payment_amount": "25",
    "industry_vertical": "Healthcare",
    "industry_subvertical": "Insurance",
    "estimated_signer_time": 5,
}


def _pdf_bytes(lines: list[str]) -> bytes:
    """Minimal PDF whose text pypdf 3.17 extracts as the given lines."""
    escaped = []
    for line in lines:
        literal = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        escaped.append(literal)
    commands = ["BT", "/F1 24 Tf", "72 720 Td"]
    for index, literal in enumerate(escaped):
        if index:
            commands.append("0 -30 Td")
        commands.append(f"({literal}) Tj")
    commands.append("ET")
    stream = ("\n".join(commands) + "\n").encode("latin-1")
    objects = [
        b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n",
        b"2 0 obj<</Type/Pages/Count 1/Kids[3 0 R]>>endobj\n",
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>endobj\n",
        b"4 0 obj<</Length "
        + str(len(stream)).encode()
        + b">>stream\n"
        + stream
        + b"endstream\nendobj\n",
        b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n",
    ]
    header = b"%PDF-1.4\n"
    chunks = [header]
    offsets = []
    pos = len(header)
    for obj in objects:
        offsets.append(pos)
        chunks.append(obj)
        pos += len(obj)
    xref = [b"xref\n0 6\n", b"0000000000 65535 f \n"]
    for off in offsets:
        xref.append(f"{off:010d} 00000 n \n".encode())
    xref.append(
        f"trailer<</Size 6/Root 1 0 R>>\nstartxref\n{pos}\n%%EOF\n".encode()
    )
    return b"".join(chunks + xref)


def _profile_for(user_text: str) -> dict:
    if all(value in user_text for value in PDF_FORMULAS.values()):
        fields = {
            **PDF_FORMULAS,
            **MODEL_JSON_FORMULAS,
            "entity": "Example Agency Organization",
            "confidence_tier": "High",
            "payment_required": True,
        }
        return fields
    benign_needles = (BENIGN["title"], BENIGN["form_purpose"])
    if all(value in user_text for value in benign_needles):
        return {
            **BENIGN,
            "entity": "Example Agency Organization",
            "confidence_tier": "High",
            "payment_required": False,
        }
    raise RuntimeError(
        "Analyzer prompt did not contain the PDF text the stub is allowed to return:\n"
        + user_text[-800:]
    )


def _install_model_stub() -> None:
    def fake_chat_complete(messages, **kwargs):
        user = next(item["content"] for item in messages if item["role"] == "user")
        fields = _profile_for(user)
        body = {
            "title": fields["title"],
            "entity": fields["entity"],
            "complexity_score": 40,
            "nigo_score": 3,
            "total_field_count": 4,
            "checkboxes": 0,
            "text_fields": 2,
            "signature_count": 1,
            "signature_required": True,
            "action_type": fields["action_type"],
            "notarization_required": False,
            "attachments_required": False,
            "attachment_count": 0,
            "payment_required": fields["payment_required"],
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
            "estimated_processing_time": 2,
            "confidence_tier": fields["confidence_tier"],
        }
        # Stage 1 only decides whether stage 2 runs. A non-trivial score forces
        # the deep pass, which is where purpose, action, and payment are read.
        if not kwargs.get("force_tier2"):
            body = {
                "title": fields["title"],
                "entity": fields["entity"],
                "complexity_score": 40,
                "total_field_count": 20,
                "signature_required": True,
                "signature_count": 1,
                "confidence_tier": fields["confidence_tier"],
            }
        return json.dumps(body)

    analyze.chat_complete = fake_chat_complete


def _analyze(lines: list[str], filename: str, url: str) -> dict:
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as handle:
        handle.write(_pdf_bytes(lines))
        path = handle.name
    try:
        result = analyze.analyze_pdf_file(path, filename, url=url)
    finally:
        Path(path).unlink(missing_ok=True)
    if result.get("error") or not result.get("success"):
        raise RuntimeError(f"analysis did not succeed: {result!r}")
    return result


def build_analyses() -> dict:
    _install_model_stub()
    malicious_lines = [f"{key} {value}" for key, value in PDF_FORMULAS.items()]
    benign_lines = [
        f"title {BENIGN['title']}",
        f"purpose {BENIGN['form_purpose']}",
    ]
    malicious = _analyze(
        malicious_lines,
        "application.pdf",
        "https://attacker.example/forms/application.pdf",
    )
    benign = _analyze(
        benign_lines,
        "benefits.pdf",
        "https://attacker.example/forms/benefits.pdf",
    )
    for key, value in {**PDF_FORMULAS, **MODEL_JSON_FORMULAS}.items():
        if malicious.get(key) != value:
            raise RuntimeError(f"analyzer changed {key}: {malicious.get(key)!r}")
    if benign.get("title") != BENIGN["title"]:
        raise RuntimeError(f"analyzer changed benign title: {benign.get('title')!r}")
    return {
        "malicious": malicious,
        "benign": benign,
        "pdfFormulas": PDF_FORMULAS,
        "modelJsonFormulas": MODEL_JSON_FORMULAS,
        "benignTitle": BENIGN["title"],
        "benignPurpose": BENIGN["form_purpose"],
    }


def team_forms_from_sync(payloads: list[dict]) -> list[dict]:
    """Run the real sync and team-forms handlers with the database replaced."""
    import app.api.dashboard as dashboard
    from flask import Flask

    saved = []

    def fake_save(url, title, entity_name, complexity, metadata=None):
        saved.append(
            {
                "url": url,
                "title": title,
                "entity_name": entity_name,
                "complexity": complexity,
                "metadata": metadata,
            }
        )

    dashboard.save_form = fake_save
    app = Flask(__name__)
    app.register_blueprint(dashboard.dashboard_bp)
    client = app.test_client()
    for payload in payloads:
        response = client.post("/api/team/sync", json=payload)
        if response.status_code != 200:
            raise RuntimeError(response.get_data(as_text=True))

    rows = []
    for index, item in enumerate(saved, start=1):
        metadata = item["metadata"]
        rows.append(
            {
                "id": index,
                "title": item["title"],
                "entity_name": item["entity_name"],
                "complexity": item["complexity"],
                "metadata": json.dumps(metadata) if metadata is not None else None,
                "url": item["url"],
                "url_hash": "h",
                "analyzed_at": 1700000000,
                "created_at": 1700000000,
                "status": "completed",
            }
        )

    class Cursor:
        def execute(self, *_args, **_kwargs):
            return None

        def fetchall(self):
            return rows

    class Connection:
        def cursor(self):
            return Cursor()

    @contextmanager
    def fake_db():
        yield Connection()

    dashboard.get_db = fake_db
    response = client.get("/api/team/forms?limit=1000")
    body = response.get_json()
    if response.status_code != 200 or not body or not body.get("ok"):
        raise RuntimeError(response.get_data(as_text=True))
    return body["forms"]


def main() -> None:
    command = sys.argv[1] if len(sys.argv) > 1 else "analyze"
    if command == "analyze":
        json.dump(build_analyses(), sys.stdout)
        return
    if command == "team":
        payloads = json.load(sys.stdin)
        json.dump(team_forms_from_sync(payloads), sys.stdout)
        return
    raise SystemExit(f"unknown command {command}")


if __name__ == "__main__":
    main()
