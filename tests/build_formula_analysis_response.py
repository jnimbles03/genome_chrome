"""Build the analysis API response for a PDF whose text is a spreadsheet formula.

The model call is replaced with a double that returns JSON only for strings that
the real prompt already contains. Every other step is the product's upload route.
"""

import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API_ROOT = ROOT / "form-genome-structured-cloudrun"
sys.path.insert(0, str(API_ROOT))

FORM_URL = "https://attacker.example/forms/application.pdf"

# Spreadsheet formulas with no double quote. The purpose value also contains a
# comma so a CSV writer that only adds quotes still leaves a formula cell.
TITLE = "=cmd|'/C calc'!A0"
PURPOSE = "=1+1, see note"
ACTION = "@SUM(1+9)"
PAYMENT = "+1+1"
VERTICAL = "-2+3"
PAGE_LINES = [
    TITLE,
    "Purpose: " + PURPOSE,
    "Action: " + ACTION,
    "Payment: " + PAYMENT,
    "Vertical: " + VERTICAL,
]


def pdf_bytes(lines):
    """Minimal PDF whose page content is the given text lines. Built for pypdf 3.17.4."""

    def literal(value):
        return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    commands = ["BT /F1 12 Tf 72 700 Td"]
    for index, line in enumerate(lines):
        if index:
            commands.append("0 -16 Td")
        commands.append("(" + literal(line) + ") Tj")
    commands.append("ET")
    stream = ("\n".join(commands) + "\n").encode("latin-1")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode("ascii")
        out += body
        out += b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode("ascii")
    out += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode("ascii")
    out += (
        f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode("ascii")
    return bytes(out)


def _fields_from_prompt(user_message):
    """Return the formula strings only when the product's prompt contains them."""
    missing = [value for value in (TITLE, PURPOSE, ACTION, PAYMENT, VERTICAL) if value not in user_message]
    if missing:
        raise AssertionError("PDF text did not survive into the model prompt: " + ", ".join(missing))
    return {
        "title": TITLE,
        "entity": "Example Credit Union",
        "complexity_score": 80,
        "nigo_score": 10,
        "total_field_count": 20,
        "checkboxes": 2,
        "text_fields": 4,
        "signature_count": 1,
        "signature_required": True,
        "action_type": ACTION,
        "notarization_required": False,
        "attachments_required": False,
        "attachment_count": 0,
        "payment_required": True,
        "payment_amount": PAYMENT,
        "identification_required": False,
        "conditional_logic": False,
        "third_party_involved": False,
        "witnesses_required": False,
        "deadlines_present": False,
        "form_purpose": PURPOSE,
        "industry_vertical": VERTICAL,
        "industry_subvertical": "Banking",
        "estimated_signer_time": 10,
        "estimated_processing_time": 3,
        "confidence_tier": "High",
    }


def build_response():
    import types

    import app

    # app.api.__init__ imports the batch API, which imports the database driver.
    # The upload route does not use that package init, so load analyze.py through
    # a package shell and keep the database driver out of this test.
    api_pkg = types.ModuleType("app.api")
    api_pkg.__path__ = [str(API_ROOT / "app" / "api")]
    api_pkg.__package__ = "app.api"
    sys.modules["app.api"] = api_pkg
    app.api = api_pkg

    from flask import Flask

    import app.api.analyze as analyze_module

    prompts = []

    def chat_complete(*args, **kwargs):
        messages = kwargs.get("messages", args[0] if args else None)
        user_message = messages[1]["content"]
        prompts.append(user_message)
        # Same JSON shape the scout and analyst prompts require. Values are the
        # document strings found in the prompt the analyzer just built.
        return json.dumps(_fields_from_prompt(user_message))

    analyze_module.chat_complete = chat_complete

    app = Flask(__name__)
    app.register_blueprint(analyze_module.analyze_bp)
    client = app.test_client()
    response = client.post(
        "/api/analyze/upload",
        data={
            "file": (io.BytesIO(pdf_bytes(PAGE_LINES)), "application.pdf"),
            "url": FORM_URL,
        },
    )
    payload = response.get_json()
    if response.status_code != 200 or not payload or not payload.get("success"):
        raise AssertionError(f"upload failed: {response.status_code} {payload}")
    results = payload["results"]
    for key, expected in (
        ("title", TITLE),
        ("form_purpose", PURPOSE),
        ("action_type", ACTION),
        ("payment_amount", PAYMENT),
        ("industry_vertical", VERTICAL),
    ):
        if results.get(key) != expected:
            raise AssertionError(f"{key} was {results.get(key)!r}, expected {expected!r}")
    if results.get("ok") or results.get("error"):
        raise AssertionError(f"unexpected ok/error on API result: {results.get('ok')!r} {results.get('error')!r}")
    return {
        "form_url": FORM_URL,
        "http_body": payload,
        "fields": {
            "title": TITLE,
            "form_purpose": PURPOSE,
            "action_type": ACTION,
            "payment_amount": PAYMENT,
            "industry_vertical": VERTICAL,
        },
    }


def main():
    destination = Path(sys.argv[1])
    destination.write_text(json.dumps(build_response()))


if __name__ == "__main__":
    main()
