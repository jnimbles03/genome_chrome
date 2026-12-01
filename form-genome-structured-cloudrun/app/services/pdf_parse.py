# app/services/pdf_parse.py
# Bounded PDF parsing: pypdf runs in a child process with a wall-clock limit
#
# Untrusted PDFs can drive the parser into very long or endless work. Running
# it in a separate interpreter means a stuck parse is killed at the deadline
# instead of holding a web or worker thread. This file is executed directly as
# the child script, so it must only import the standard library and pypdf.

import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = float(os.getenv("PDF_PARSE_TIMEOUT", "30"))
METADATA_KEYS = ("/Title", "/Author")


class PdfParseError(Exception):
    """The PDF could not be parsed."""


class PdfParseTimeout(PdfParseError):
    """Parsing did not finish within the wall-clock limit."""


@dataclass
class PdfContent:
    num_pages: int
    page_texts: List[Optional[str]] = field(default_factory=list)
    page_errors: List[Optional[str]] = field(default_factory=list)
    metadata: Dict[str, str] = field(default_factory=dict)


def parse_pdf(pdf_bytes: bytes, max_pages: int = 5, timeout: Optional[float] = None) -> PdfContent:
    """Parse a PDF in a child process and return page count, text and metadata.

    Text is extracted for at most ``max_pages`` pages. Raises PdfParseTimeout
    when the child does not finish within ``timeout`` seconds and
    PdfParseError for any other parse failure.
    """
    timeout = DEFAULT_TIMEOUT if timeout is None else timeout
    try:
        proc = subprocess.run(
            [sys.executable, os.path.abspath(__file__), str(int(max_pages))],
            input=pdf_bytes,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        logger.warning(f"PDF parsing exceeded {timeout:.0f}s and was stopped")
        raise PdfParseTimeout(f"PDF parsing exceeded {timeout:.0f}s limit")

    try:
        result = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        detail = proc.stderr.decode("utf-8", "replace").strip()[-500:]
        raise PdfParseError(f"PDF parser exited with code {proc.returncode}: {detail}")

    if "error" in result:
        raise PdfParseError(result["error"])

    return PdfContent(
        num_pages=result["num_pages"],
        page_texts=result["page_texts"],
        page_errors=result["page_errors"],
        metadata=result["metadata"],
    )


def _parse_in_child(pdf_bytes: bytes, max_pages: int) -> Dict:
    from io import BytesIO
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(pdf_bytes))
    num_pages = len(reader.pages)

    page_texts: List[Optional[str]] = []
    page_errors: List[Optional[str]] = []
    for i in range(min(max_pages, num_pages)):
        try:
            page_texts.append(reader.pages[i].extract_text())
            page_errors.append(None)
        except Exception as e:
            page_texts.append(None)
            page_errors.append(str(e) or type(e).__name__)

    metadata: Dict[str, str] = {}
    try:
        info = reader.metadata
        if info:
            for key in METADATA_KEYS:
                if key in info and info[key] is not None:
                    metadata[key] = str(info[key])
    except Exception:
        pass

    return {
        "num_pages": num_pages,
        "page_texts": page_texts,
        "page_errors": page_errors,
        "metadata": metadata,
    }


def _child_main(argv: List[str]) -> int:
    logging.disable(logging.CRITICAL)
    max_pages = int(argv[1]) if len(argv) > 1 else 5
    pdf_bytes = sys.stdin.buffer.read()
    try:
        result = _parse_in_child(pdf_bytes, max_pages)
    except ImportError:
        result = {"error": "pypdf not installed. Run: pip install pypdf"}
    except Exception as e:
        result = {"error": str(e) or type(e).__name__}
    sys.stdout.write(json.dumps(result))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(_child_main(sys.argv))
