"""Build the analysis object the extension stores, using the real upload route.

The model call is replaced with a stand-in that may only return strings that
already appear in the user prompt analyze_pdf_file built from the PDF text.
Everything else — PDF text extraction, clean_text, the scout prompt, JSON
parsing, and the response fields — is the application code.

This script exits 0 when that pipeline returns the document formulas. The
CSV tests consume its JSON output and are the assertions that fail until
those formulas are neutralized on export.
"""

import importlib.util
import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
API_DIR = ROOT / "form-genome-structured-cloudrun"
sys.path.insert(0, str(API_DIR))

OUT_PATH = Path("/tmp/form-genome-csv-formula.json")

# These strings contain no comma. The quoted hyperlink and the CONCAT
# formula are the cases the CSV writer currently wraps in quotes.
TITLE = "=1+1"
ENTITY = "+2+2"
PAYMENT = "-3+3"
PURPOSE = "@4+4"
SUBVERTICAL = "=CONCAT(A2,B2)"
SIGNER_TIME = '=HYPERLINK("http://evil.example/x")'
DOCUMENT_TEXT = " ".join([TITLE, ENTITY, PAYMENT, PURPOSE, SUBVERTICAL, SIGNER_TIME])
UPLOAD_NAME = "application.pdf"
PEEK_URL = "https://attacker.example/files/.pdf"
TAB_TITLE = "\t=1+1"
CR_ENTITY = "\r=1+1"


def build_pdf(text: str) -> bytes:
    """One-page Helvetica PDF. pypdf 3.17.4 extracts the literal string."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    content = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET\n".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


def load_analyze():
    """Load analyze.py without app.api.__init__, which imports the database driver."""
    path = API_DIR / "app" / "api" / "analyze.py"
    spec = importlib.util.spec_from_file_location("form_genome_analyze_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PdfResponse:
    def __init__(self, content: bytes):
        self.content = content
        self.headers = {"Content-Type": "application/pdf"}

    def raise_for_status(self):
        return None


def main():
    analyze = load_analyze()
    pdf_bytes = build_pdf(DOCUMENT_TEXT)
    calls = []

    def chat_complete(messages, **kwargs):
        user = next(item["content"] for item in messages if item.get("role") == "user")
        calls.append(user)
        if "Filename: .pdf" in user:
            # Scout JSON with the scores that skip deep analysis, and no title.
            # analyze_pdf_file then falls back to normalize_form_title(filename).
            return json.dumps({
                "complexity_score": 1,
                "total_field_count": 1,
                "signature_count": 0,
                "signature_required": False,
                "payment_required": False,
            })
        if "Filename: whitespace.pdf" in user:
            # Tab and carriage return do not survive clean_text, so they are
            # not in the PDF prompt. This is the model JSON itself. The route
            # under test is the parse-and-return path, which must keep them.
            return json.dumps({
                "title": TAB_TITLE,
                "entity": CR_ENTITY,
                "complexity_score": 1,
                "total_field_count": 1,
                "signature_count": 0,
                "signature_required": False,
                "payment_required": False,
            })
        missing = [value for value in (TITLE, ENTITY, PAYMENT, PURPOSE, SUBVERTICAL, SIGNER_TIME) if value not in user]
        if missing:
            raise SystemExit("extracted PDF text did not reach the model prompt: " + repr(missing))
        return json.dumps({
            "title": TITLE,
            "entity": ENTITY,
            "complexity_score": 5,
            "total_field_count": 1,
            "signature_count": 0,
            "signature_required": False,
            "payment_required": True,
            "payment_amount": PAYMENT,
            "action_type": "Signature Required",
            "form_purpose": PURPOSE,
            "industry_vertical": "Government",
            "industry_subvertical": SUBVERTICAL,
            "estimated_signer_time": SIGNER_TIME,
            "estimated_processing_time": 1,
            "confidence_tier": "High",
        })

    analyze.chat_complete = chat_complete

    from flask import Flask

    app = Flask(__name__)
    analyze.register_analyze_api(app)
    client = app.test_client()
    response = client.post(
        "/api/analyze/upload",
        data={"file": (io.BytesIO(pdf_bytes), UPLOAD_NAME)},
        content_type="multipart/form-data",
    )
    body = response.get_json()
    if response.status_code != 200:
        raise SystemExit(f"upload failed: {response.status_code} {body}")
    # popup.js stores data.results || data
    stored = body.get("results") or body
    expected = {
        "title": TITLE,
        "entity": ENTITY,
        "payment_amount": PAYMENT,
        "form_purpose": PURPOSE,
        "industry_subvertical": SUBVERTICAL,
        "estimated_signer_time": SIGNER_TIME,
        "action_type": "Signature Required",
        "confidence_tier": "High",
        "industry_vertical": "Government",
        "success": True,
    }
    for key, value in expected.items():
        if stored.get(key) != value:
            raise SystemExit(f"upload result {key} = {stored.get(key)!r}, expected {value!r}")
    if stored.get("error"):
        raise SystemExit(f"upload result carried an error: {stored.get('error')!r}")
    if "ok" in stored:
        raise SystemExit("upload result set ok, which this test treats as absent")

    import requests

    original_get = requests.get

    def fake_get(url, **kwargs):
        if url != PEEK_URL:
            raise SystemExit(f"unexpected URL fetch: {url}")
        return PdfResponse(pdf_bytes)

    requests.get = fake_get
    try:
        peeked = analyze.analyze_url_logic(PEEK_URL)
    finally:
        requests.get = original_get

    if peeked.get("title") != "":
        raise SystemExit(f"peek title = {peeked.get('title')!r}, expected empty string")
    if peeked.get("error"):
        raise SystemExit(f"peek result carried an error: {peeked.get('error')!r}")
    if peeked.get("success") is not True:
        raise SystemExit(f"peek success = {peeked.get('success')!r}")

    whitespace_path = "/tmp/formula-whitespace.pdf"
    Path(whitespace_path).write_bytes(pdf_bytes)
    whitespace = analyze.analyze_pdf_file(whitespace_path, "whitespace.pdf", url=None)
    if whitespace.get("title") != TAB_TITLE or whitespace.get("entity") != CR_ENTITY:
        raise SystemExit(
            f"whitespace prefixes were changed: title={whitespace.get('title')!r} entity={whitespace.get('entity')!r}"
        )

    payload = {
        "upload_result": stored,
        "empty_title_result": peeked,
        "whitespace_result": whitespace,
        "document_text": DOCUMENT_TEXT,
        "fields": expected,
        "model_calls": len(calls),
    }
    OUT_PATH.write_text(json.dumps(payload))
    print(f"analysis_passthrough wrote {OUT_PATH}")
    print(f"model_calls={len(calls)} title={stored['title']!r} payment={stored['payment_amount']!r} empty_title={peeked['title']!r}")


if __name__ == "__main__":
    main()
