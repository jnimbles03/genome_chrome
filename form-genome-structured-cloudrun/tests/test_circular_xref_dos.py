"""Circular cross-reference PDFs must not stall form analysis.

pypdf 3.17.4 (requirements.txt) follows a cross-reference stream /Prev
pointer with no visited set. A stream whose /Prev points at itself never
returns from PdfReader. These tests drive the product paths that open
attacker-supplied PDFs and require each call to finish.

They fail while that loop is reachable and pass once parsing returns
(for example after upgrading pypdf to 6.7.2 or later, which stops the
chain). A normal one-page PDF must still complete, so disabling PDF
analysis entirely is not a fix.

Run from form-genome-structured-cloudrun:

    python -m pytest tests/test_circular_xref_dos.py -q
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import textwrap
from io import BytesIO
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# Import plus a finished parse is well under this. An infinite xref walk is not.
DEADLINE_SECONDS = 8


def circular_xref_stream_pdf() -> bytes:
    """PDF 1.5 cross-reference stream whose /Prev is its own file offset.

    The stream is built so the first byte at that offset is the object
    number. PdfReader then takes the xref-stream branch and, on 3.17.4,
    assigns startxref back to the same offset forever.
    """
    objects = [
        (1, b"<< /Type /Catalog /Pages 2 0 R >>"),
        (2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
        (3, b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 3 3] >>"),
    ]
    entries = bytearray()
    entries += bytes([0, 0, 0, 0])  # object 0, free
    for _ in range(4):
        entries += bytes([1, 0, 0, 0])

    placeholder = b"0000000000"
    xref_dict = (
        b"<< /Type /XRef /Size 5 /W [1 2 1] /Index [0 5] /Root 1 0 R /Prev "
        + placeholder
        + b" /Length "
        + str(len(entries)).encode()
        + b" >>"
    )

    chunks = [b"%PDF-1.5\n"]
    offsets = {}
    for number, body in objects:
        offsets[number] = sum(len(chunk) for chunk in chunks)
        chunks.append(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")

    xref_offset = sum(len(chunk) for chunk in chunks)
    previous = f"{xref_offset:010d}".encode()
    if len(previous) != len(placeholder):
        raise RuntimeError("xref offset does not fit the placeholder width")

    def put_offset(index: int, offset: int) -> None:
        base = index * 4
        entries[base] = 1
        entries[base + 1] = (offset >> 8) & 0xFF
        entries[base + 2] = offset & 0xFF
        entries[base + 3] = 0

    put_offset(1, offsets[1])
    put_offset(2, offsets[2])
    put_offset(3, offsets[3])
    put_offset(4, xref_offset)

    xref_dict = xref_dict.replace(placeholder, previous)
    chunks.append(
        b"4 0 obj\n"
        + xref_dict
        + b"\nstream\n"
        + bytes(entries)
        + b"\nendstream\nendobj\n"
    )
    chunks.append(b"startxref\n" + str(xref_offset).encode() + b"\n%%EOF\n")
    data = b"".join(chunks)
    if data[xref_offset:xref_offset + 1] != b"4":
        raise RuntimeError("startxref does not land on the xref stream object")
    return data


def benign_pdf() -> bytes:
    """One-page PDF with a classic xref table and no /Prev chain."""
    parts = []

    def add(blob: bytes) -> int:
        offset = sum(len(part) for part in parts)
        parts.append(blob)
        return offset

    add(b"%PDF-1.4\n")
    off1 = add(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    off2 = add(b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n")
    off3 = add(
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] "
        b"/Contents 4 0 R >>\nendobj\n"
    )
    off4 = add(b"4 0 obj\n<< /Length 44 >>\nstream\nBT /F1 12 Tf 10 100 Td (Hello) Tj ET\nendstream\nendobj\n")
    xref_at = sum(len(part) for part in parts)
    xref = (
        b"xref\n0 5\n"
        b"0000000000 65535 f \n"
        + f"{off1:010d} 00000 n \n".encode()
        + f"{off2:010d} 00000 n \n".encode()
        + f"{off3:010d} 00000 n \n".encode()
        + f"{off4:010d} 00000 n \n".encode()
        + b"trailer\n<< /Size 5 /Root 1 0 R >>\n"
        + b"startxref\n"
        + str(xref_at).encode()
        + b"\n%%EOF\n"
    )
    parts.append(xref)
    return b"".join(parts)


def _assert_finishes(mode: str) -> None:
    env = os.environ.copy()
    for name in (
        "GEMINI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_CSE_ID",
        "DB_HOST",
        "DB_PASSWORD",
    ):
        env.pop(name, None)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), mode],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        stdout, _ = proc.communicate(timeout=DEADLINE_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        pytest.fail(
            f"{mode} did not return within {DEADLINE_SECONDS}s; "
            "the PDF parser is still walking the circular /Prev chain"
        )
    output = (stdout or b"").decode("utf-8", "replace")
    assert proc.returncode == 0, output


def test_upload_circular_xref_returns():
    """POST /api/analyze/upload must finish for a self-referential xref stream."""
    _assert_finishes("upload")


def test_url_circular_xref_returns():
    """JSON url on /api/analyze/upload must finish after downloading that PDF."""
    _assert_finishes("url")


def test_batch_extract_first_page_returns():
    """Batch extract_first_page_text must finish. It opens PdfReader on the bytes."""
    _assert_finishes("extract")


def test_batch_calculate_complexity_returns():
    """Batch calculate_complexity must finish. It opens PdfReader a second time."""
    _assert_finishes("complexity")


def test_batch_process_job_returns():
    """process_job must finish for a downloaded circular xref PDF.

    Worker._run is the loop that pops the queue and calls process_job. The
    queue read needs PostgreSQL, so this test calls process_job with the
    same url a queued job would carry. The download and both parser calls
    are the product code.
    """
    _assert_finishes("process-job")


def test_benign_pdf_upload_still_completes():
    """A normal PDF upload must still complete and report success."""
    _assert_finishes("benign-upload")


def _serve(pdf: bytes):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(pdf)))
            self.end_headers()
            self.wfile.write(pdf)

        def log_message(self, fmt, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    return server, f"http://127.0.0.1:{port}/loop.pdf"


def _child(mode: str) -> int:
    logging.disable(logging.WARNING)
    sys.path.insert(0, str(ROOT))
    os.chdir(ROOT)
    pdf = circular_xref_stream_pdf()

    if mode == "upload":
        from main import create_app

        client = create_app().test_client()
        response = client.post(
            "/api/analyze/upload",
            data={"file": (BytesIO(pdf), "loop.pdf")},
            content_type="multipart/form-data",
        )
        print(f"upload status={response.status_code} body={response.get_data(as_text=True)[:300]}")
        return 0

    if mode == "url":
        from main import create_app

        server, url = _serve(pdf)
        try:
            client = create_app().test_client()
            response = client.post("/api/analyze/upload", json={"url": url})
            print(f"url status={response.status_code} body={response.get_data(as_text=True)[:300]}")
        finally:
            server.shutdown()
        return 0

    if mode == "extract":
        from app.services.batch_processor import extract_first_page_text

        text = extract_first_page_text(pdf)
        print(f"extract chars={len(text)}")
        return 0

    if mode == "complexity":
        from app.services.batch_processor import calculate_complexity

        score = calculate_complexity(pdf, "")
        print(f"complexity={score}")
        if not isinstance(score, int):
            print("complexity did not return an int")
            return 1
        return 0

    if mode == "process-job":
        from app.services.batch_processor import BatchConfig, process_job

        server, url = _serve(pdf)
        try:
            config = BatchConfig(pdf_timeout=5.0, pdf_max_size=1024 * 1024)
            try:
                result = process_job({"job_id": "circular-xref", "url": url}, config)
            except Exception as exc:
                message = str(exc)
                print(f"process-job raised {message[:300]}")
                if message.startswith("Download failed"):
                    return 1
                return 0
            print(f"process-job result keys={sorted(result)}")
            return 0
        finally:
            server.shutdown()

    if mode == "benign-upload":
        from main import create_app

        client = create_app().test_client()
        response = client.post(
            "/api/analyze/upload",
            data={"file": (BytesIO(benign_pdf()), "hello.pdf")},
            content_type="multipart/form-data",
        )
        body = response.get_json(silent=True) or {}
        print(f"benign status={response.status_code} success={body.get('success')}")
        if response.status_code != 200 or not body.get("success"):
            print(response.get_data(as_text=True)[:500])
            return 1
        return 0

    print(f"unknown mode {mode}")
    return 2


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.stderr.write(
            textwrap.dedent(
                """\
                usage: python tests/test_circular_xref_dos.py <mode>
                modes: upload, url, extract, complexity, process-job, benign-upload
                """
            )
        )
        sys.exit(2)
    sys.exit(_child(sys.argv[1]))
