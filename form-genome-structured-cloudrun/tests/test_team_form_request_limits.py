"""Spec for the team-dashboard request-size and authentication holes.

These tests fail while the vulnerability is present. They pass once all of
the following are true:

* A request with no Authorization header cannot write. The header must be
  ``Authorization: Bearer <TEAM_API_TOKEN>``. Tests set TEAM_API_TOKEN to
  the placeholder PLACEHOLDER_TEAM_TOKEN. That value is not a deployed
  credential.
* A JSON body on the team write routes larger than 512 KiB is rejected
  before any form row, metadata update, delete, or job insert happens.
  The application may not read more than 512 KiB of that body. This holds
  when Content-Length is absent or smaller than the body and the WSGI
  environ has ``wsgi.input_terminated`` set, which is the environ
  gunicorn 21.2.0 builds for a chunked request (including one that also
  sends a short Content-Length).
* GET /api/team/forms and GET /api/records_unique return at most 100 rows
  for any limit argument, including when the argument is omitted, not an
  integer, or negative. 100 is the cap already used by GET /api/batch/list.

Not covered, because they do not persist an arbitrary form document into
forms.metadata:

* POST /api/analyze/upload buffers the upload and only then applies
  MAX_FILE_SIZE (50 MiB).
* POST /api/batch/create accepts an unauthenticated JSON body and inserts
  one queue row per URL.

Run from form-genome-structured-cloudrun against a local PostgreSQL
database named formgenome, reachable at 127.0.0.1 as user postgres
(trust authentication, empty password):

    DB_HOST=127.0.0.1 DB_PORT=5432 DB_USER=postgres DB_PASSWORD= \\
    DB_NAME=formgenome TEAM_API_TOKEN=PLACEHOLDER_TEAM_TOKEN \\
    PYTHONPATH=. python3 -m pytest tests/test_team_form_request_limits.py -q
"""

import io
import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from urllib.parse import urlencode

os.environ["DB_HOST"] = "127.0.0.1"
os.environ["DB_PORT"] = "5432"
os.environ["DB_USER"] = "postgres"
os.environ["DB_PASSWORD"] = ""
os.environ["DB_NAME"] = "formgenome"
os.environ["TEAM_API_TOKEN"] = "PLACEHOLDER_TEAM_TOKEN"

import http.client

import pytest
from werkzeug.test import EnvironBuilder

from app.services.storage import get_db, save_form
from main import create_app

MAX_TEAM_JSON_BODY = 512 * 1024
MAX_TEAM_FORMS_LIMIT = 100
PLACEHOLDER_TOKEN = "PLACEHOLDER_TEAM_TOKEN"
REJECTED = (400, 401, 403, 413)


class CountingStream(io.RawIOBase):
    """WSGI input that records how many bytes the application reads."""

    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0
        self.bytes_read = 0

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        remaining = len(self._data) - self._pos
        if remaining <= 0:
            return 0
        count = min(len(buffer), remaining)
        buffer[:count] = self._data[self._pos : self._pos + count]
        self._pos += count
        self.bytes_read += count
        return count

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = len(self._data) - self._pos
        chunk = self._data[self._pos : self._pos + size]
        self._pos += len(chunk)
        self.bytes_read += len(chunk)
        return chunk


def _auth_headers():
    return {"Authorization": f"Bearer {PLACEHOLDER_TOKEN}"}


def _unique_url():
    return f"https://example.invalid/forms/{uuid.uuid4()}"


def _json_of_size(document: dict, size: int) -> bytes:
    """Return JSON bytes at least ``size`` long, padding inside the document."""
    encoded = json.dumps(document).encode()
    deficit = size - len(encoded)
    if deficit > 0:
        document = dict(document)
        document["pad"] = "A" * deficit
        encoded = json.dumps(document).encode()
    return encoded


def _sync_document(url: str, **extra) -> dict:
    form_data = {
        "source_url": url,
        "form_name": "Specimen",
        "entity_name": "Example",
        "complexity_score": 1,
    }
    form_data.update(extra)
    return {"user_id": "attacker", "form_data": form_data}


def _form_row(url: str):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, title, metadata FROM forms WHERE url = %s",
            (url,),
        )
        return cursor.fetchone()


def _job_count() -> int:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) AS n FROM job_queue")
        return cursor.fetchone()["n"]


def _metadata(row) -> dict:
    raw = row["metadata"]
    if isinstance(raw, dict):
        return raw
    return json.loads(raw)


def _invoke(app, method, path, body=b"", query="", headers=None, chunked=False, claimed_length=None):
    """Call the Flask app with a WSGI environ shaped like gunicorn's.

    ``chunked=True`` matches gunicorn 21.2.0 for a chunked body:
    ``wsgi.input_terminated`` is set and the stream is the decoded body
    (gunicorn/http/wsgi.py base_environ and create, gunicorn/http/message.py
    set_body_reader). ``claimed_length`` sets CONTENT_LENGTH without
    shortening that stream, which is what gunicorn does when a chunked
    request also carries Content-Length.
    """
    stream = CountingStream(body)
    builder = EnvironBuilder(
        method=method,
        path=path,
        query_string=query,
        data=body if method != "GET" else None,
        content_type="application/json" if method != "GET" else None,
        headers=list((headers or {}).items()),
    )
    environ = builder.get_environ()
    if method != "GET":
        environ["wsgi.input"] = stream
    if chunked:
        environ.pop("CONTENT_LENGTH", None)
        environ["HTTP_TRANSFER_ENCODING"] = "chunked"
        environ["wsgi.input_terminated"] = True
        if claimed_length is not None:
            environ["CONTENT_LENGTH"] = str(claimed_length)
    captured = {}

    def start_response(status, response_headers, exc_info=None):
        captured["status"] = status
        captured["headers"] = response_headers

    result = app(environ, start_response)
    payload = b"".join(result)
    closer = getattr(result, "close", None)
    if closer is not None:
        closer()
    status_code = int(captured["status"].split()[0])
    return status_code, payload, stream


def _assert_rejected(status_code, payload, stream):
    assert status_code in REJECTED, (
        f"status={status_code} bytes_read={stream.bytes_read} "
        f"body={payload[:300]!r}"
    )
    assert stream.bytes_read <= MAX_TEAM_JSON_BODY, (
        f"handler read {stream.bytes_read} bytes; cap is {MAX_TEAM_JSON_BODY}"
    )


@pytest.fixture(scope="module")
def app():
    return create_app()


@pytest.fixture(autouse=True)
def clean_tables(app):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("TRUNCATE TABLE forms, job_queue RESTART IDENTITY")
    yield


@pytest.fixture(scope="module")
def gunicorn_port(app):
    """One worker, eight threads: the same process model as the Dockerfile."""
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    env = os.environ.copy()
    env["PYTHONPATH"] = os.getcwd()
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "gunicorn",
            "--bind",
            f"127.0.0.1:{port}",
            "--workers",
            "1",
            "--threads",
            "8",
            "--timeout",
            "120",
            "main:create_app()",
        ],
        cwd=os.getcwd(),
        env=env,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 30
    last_error = None
    while time.time() < deadline:
        if process.poll() is not None:
            break
        try:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
            connection.request("GET", "/health")
            response = connection.getresponse()
            response.read()
            connection.close()
            if response.status == 200:
                break
        except Exception as exc:
            last_error = exc
            time.sleep(0.1)
    else:
        os.killpg(process.pid, signal.SIGTERM)
        raise RuntimeError(f"gunicorn did not become healthy: {last_error}")
    yield port
    os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)


def _post_chunked(port, path, body, headers):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    connection.putrequest("POST", path)
    connection.putheader("Content-Type", "application/json")
    connection.putheader("Transfer-Encoding", "chunked")
    connection.putheader("Content-Length", "42")
    for name, value in headers.items():
        connection.putheader(name, value)
    connection.endheaders()
    view = memoryview(body)
    step = 64 * 1024
    for start in range(0, len(body), step):
        chunk = bytes(view[start : start + step])
        connection.send(b"%x\r\n" % len(chunk))
        connection.send(chunk)
        connection.send(b"\r\n")
    connection.send(b"0\r\n\r\n")
    response = connection.getresponse()
    payload = response.read()
    status = response.status
    connection.close()
    return status, payload


def test_anonymous_small_sync_is_not_stored(app):
    url = _unique_url()
    body = json.dumps(_sync_document(url)).encode()
    status, payload, stream = _invoke(app, "POST", "/api/team/sync", body)
    _assert_rejected(status, payload, stream)
    assert _form_row(url) is None


def test_authenticated_small_sync_is_stored(app):
    url = _unique_url()
    body = json.dumps(_sync_document(url)).encode()
    status, payload, stream = _invoke(
        app, "POST", "/api/team/sync", body, headers=_auth_headers()
    )
    assert status == 200, payload
    row = _form_row(url)
    assert row is not None
    stored = _metadata(row)
    assert stored["source_url"] == url
    assert len(json.dumps(stored).encode()) <= MAX_TEAM_JSON_BODY
    assert stream.bytes_read <= MAX_TEAM_JSON_BODY


def test_authenticated_oversized_sync_is_not_read_or_stored(app):
    url = _unique_url()
    document = _sync_document(url)
    document["form_data"] = dict(document["form_data"])
    body = _json_of_size(document, MAX_TEAM_JSON_BODY + 64 * 1024)
    # Padding landed on the outer object; keep the blob inside form_data so a
    # partial write of form_data is still visible.
    parsed = json.loads(body)
    parsed["form_data"]["blob"] = parsed.pop("pad")
    body = json.dumps(parsed).encode()
    assert len(body) > MAX_TEAM_JSON_BODY

    status, payload, stream = _invoke(
        app, "POST", "/api/team/sync", body, headers=_auth_headers()
    )
    _assert_rejected(status, payload, stream)
    assert _form_row(url) is None


def test_chunked_sync_with_short_content_length_is_not_read_or_stored(app):
    url = _unique_url()
    document = _sync_document(url, blob="x")
    body = json.dumps(document).encode()
    # Grow the stored field itself, not a sibling the handler could ignore.
    parsed = json.loads(body)
    parsed["form_data"]["blob"] = "B" * (MAX_TEAM_JSON_BODY + 64 * 1024)
    body = json.dumps(parsed).encode()
    assert len(body) > MAX_TEAM_JSON_BODY

    status, payload, stream = _invoke(
        app,
        "POST",
        "/api/team/sync",
        body,
        headers=_auth_headers(),
        chunked=True,
        claimed_length=42,
    )
    _assert_rejected(status, payload, stream)
    assert _form_row(url) is None


def test_anonymous_small_update_does_not_change_row(app):
    url = _unique_url()
    save_form(url, "Original", "Example", 1, {"source_url": url, "form_purpose": "keep"})
    row = _form_row(url)
    body = json.dumps(
        {"analysis_id": row["id"], "form_data": {"form_name": "Renamed", "form_purpose": "changed"}}
    ).encode()
    status, payload, stream = _invoke(app, "POST", "/api/team/update", body)
    _assert_rejected(status, payload, stream)
    after = _form_row(url)
    assert after["title"] == "Original"
    assert _metadata(after)["form_purpose"] == "keep"


def test_authenticated_oversized_update_does_not_change_metadata(app):
    url = _unique_url()
    save_form(url, "Original", "Example", 1, {"source_url": url, "form_purpose": "keep"})
    row = _form_row(url)
    form_data = {"form_purpose": "C" * (MAX_TEAM_JSON_BODY + 64 * 1024)}
    body = json.dumps({"analysis_id": row["id"], "form_data": form_data}).encode()
    assert len(body) > MAX_TEAM_JSON_BODY
    status, payload, stream = _invoke(
        app,
        "POST",
        "/api/team/update",
        body,
        headers=_auth_headers(),
        chunked=True,
        claimed_length=42,
    )
    _assert_rejected(status, payload, stream)
    after = _form_row(url)
    assert after["title"] == "Original"
    assert _metadata(after).get("form_purpose") == "keep"


def test_anonymous_small_delete_does_not_remove_row(app):
    url = _unique_url()
    save_form(url, "Original", "Example", 1, {"source_url": url})
    row = _form_row(url)
    body = json.dumps({"analysis_ids": [row["id"]]}).encode()
    status, payload, stream = _invoke(app, "POST", "/api/team/delete", body)
    _assert_rejected(status, payload, stream)
    assert _form_row(url) is not None


def test_authenticated_oversized_delete_does_not_remove_row(app):
    url = _unique_url()
    save_form(url, "Original", "Example", 1, {"source_url": url})
    row = _form_row(url)
    body = json.dumps(
        {"analysis_ids": [row["id"]], "pad": "D" * (MAX_TEAM_JSON_BODY + 64 * 1024)}
    ).encode()
    status, payload, stream = _invoke(
        app,
        "POST",
        "/api/team/delete",
        body,
        headers=_auth_headers(),
        chunked=True,
        claimed_length=42,
    )
    _assert_rejected(status, payload, stream)
    assert _form_row(url) is not None


def test_anonymous_small_reanalyze_does_not_queue(app):
    url = _unique_url()
    save_form(url, "Original", "Example", 1, {"source_url": url})
    row = _form_row(url)
    body = json.dumps({"analysis_ids": [row["id"]]}).encode()
    status, payload, stream = _invoke(app, "POST", "/api/team/reanalyze", body)
    _assert_rejected(status, payload, stream)
    assert _job_count() == 0


def test_authenticated_oversized_reanalyze_does_not_queue(app):
    url = _unique_url()
    save_form(url, "Original", "Example", 1, {"source_url": url})
    row = _form_row(url)
    body = json.dumps(
        {"analysis_ids": [row["id"]], "pad": "E" * (MAX_TEAM_JSON_BODY + 64 * 1024)}
    ).encode()
    status, payload, stream = _invoke(
        app,
        "POST",
        "/api/team/reanalyze",
        body,
        headers=_auth_headers(),
        chunked=True,
        claimed_length=42,
    )
    _assert_rejected(status, payload, stream)
    assert _job_count() == 0


def _seed_forms(count: int):
    for index in range(count):
        save_form(
            f"https://example.invalid/seed/{index}/{uuid.uuid4()}",
            f"Form {index}",
            "Example",
            1,
            {"n": index},
        )


def _list(app, path, limit):
    query = "" if limit is None else urlencode({"limit": limit})
    status, payload, _stream = _invoke(app, "GET", path, query=query)
    return status, json.loads(payload)


@pytest.mark.parametrize("path", ["/api/team/forms", "/api/records_unique"])
def test_list_limit_is_capped(app, path):
    _seed_forms(MAX_TEAM_FORMS_LIMIT + 1)
    status, data = _list(app, path, 1_000_000)
    assert status == 200, data
    assert data["count"] == len(data["forms"])
    assert 1 <= data["count"] <= MAX_TEAM_FORMS_LIMIT


@pytest.mark.parametrize("path", ["/api/team/forms", "/api/records_unique"])
@pytest.mark.parametrize("limit", [None, "nope", "-1"])
def test_omitted_invalid_and_negative_limits_are_capped(app, path, limit):
    _seed_forms(MAX_TEAM_FORMS_LIMIT + 1)
    status, data = _list(app, path, limit)
    assert status == 200, data
    assert data["count"] == len(data["forms"])
    assert 1 <= data["count"] <= MAX_TEAM_FORMS_LIMIT


def test_gunicorn_chunked_sync_with_short_content_length_is_not_stored(gunicorn_port):
    url = _unique_url()
    parsed = _sync_document(url)
    parsed["form_data"] = dict(parsed["form_data"])
    parsed["form_data"]["blob"] = "F" * (MAX_TEAM_JSON_BODY + 64 * 1024)
    body = json.dumps(parsed).encode()
    assert len(body) > MAX_TEAM_JSON_BODY
    status, payload = _post_chunked(
        gunicorn_port, "/api/team/sync", body, _auth_headers()
    )
    assert status in REJECTED, payload[:300]
    assert _form_row(url) is None
