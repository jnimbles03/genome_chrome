"""Spec tests for synchronous site-crawl denial of service.

POST /api/batch/create with a JSON body that has ``url`` and no ``urls`` list
runs website discovery on the gunicorn request thread. These tests fail while
that is true. They pass once the handler stores the job and returns without
waiting for the crawl, discovery runs off the request thread under a global
cap, a scan past that cap is rejected before it opens a crawl connection or
writes a batch row, and crawl I/O stops within the gunicorn worker timeout.

Run from form-genome-structured-cloudrun:

    python -m pytest tests/test_sync_discovery_dos.py -vv

The production server under test is the Dockerfile command: one gunicorn
worker, eight threads, worker timeout 120 seconds.

Not covered, because they are not this bug:

* ``discover_async`` in app/api/batch.py is not called by any route.
* POST /api/analyze/upload fetches a single URL with its own short timeout
  and does not call hybrid discovery.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psycopg2
import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]

# Production process model from form-genome-structured-cloudrun/Dockerfile.
GUNICORN_WORKERS = 1
GUNICORN_THREADS = 8
GUNICORN_TIMEOUT_SECONDS = 120

# Ceiling the fix must enforce. It is below the request-thread pool so
# discovery cannot occupy every thread that also serves /health.
MAX_CONCURRENT_DISCOVERY_CRAWLS = 2

# The handler must accept or reject before discovery can finish.
RETURN_WITHIN_SECONDS = 1.5

ACCEPTED = {200, 201, 202}
REJECTED = 429

DB_SETTINGS = {
    "host": "127.0.0.1",
    "port": 5432,
    "user": "formgenome_test",
    "password": "placeholder",
    "dbname": "formgenome",
}


def _db_conn():
    return psycopg2.connect(**DB_SETTINGS)


def _batch_count() -> int:
    with _db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_name = 'batch_jobs'"
            )
            if cur.fetchone()[0] == 0:
                return 0
            cur.execute("SELECT COUNT(*) FROM batch_jobs")
            return cur.fetchone()[0]


@pytest.fixture(scope="session", autouse=True)
def discovery_database():
    """Local database the app's storage layer can actually write."""
    subprocess.check_call(
        [
            "sudo",
            "-u",
            "postgres",
            "psql",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "DO $$ BEGIN "
            "CREATE ROLE formgenome_test LOGIN PASSWORD 'placeholder'; "
            "EXCEPTION WHEN duplicate_object THEN "
            "ALTER ROLE formgenome_test WITH LOGIN PASSWORD 'placeholder'; "
            "END $$;",
        ]
    )
    exists = subprocess.check_output(
        [
            "sudo",
            "-u",
            "postgres",
            "psql",
            "-tAc",
            "SELECT 1 FROM pg_database WHERE datname='formgenome'",
        ],
        text=True,
    ).strip()
    if exists != "1":
        subprocess.check_call(
            ["sudo", "-u", "postgres", "createdb", "-O", "formgenome_test", "formgenome"]
        )
    with _db_conn() as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
    yield


@pytest.fixture(scope="session", autouse=True)
def local_hostnames():
    """Hostnames that select the longer auto-discovery budgets, on loopback."""
    marker = "genome-chrome-discovery-dos"
    path = Path("/etc/hosts")
    if marker not in path.read_text():
        subprocess.run(
            ["sudo", "tee", "-a", str(path)],
            input=f"\n# {marker}\n127.0.0.1 scan.gov.invalid credit.invalid\n",
            text=True,
            stdout=subprocess.DEVNULL,
            check=True,
        )
    yield


class Origin:
    """Site the crawler is pointed at. Each request is held open so a crawl
    cannot finish inside RETURN_WITHIN_SECONDS."""

    def __init__(self, hold_seconds: float):
        self.hold_seconds = hold_seconds
        self._lock = threading.Lock()
        self.inflight = 0
        self.max_inflight = 0
        self.total = 0
        self.paths: list[str] = []
        self._httpd: ThreadingHTTPServer | None = None
        self.port = 0

    def start(self) -> None:
        origin = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                origin._serve(self)

            def do_HEAD(self):
                origin._serve(self)

            def log_message(self, fmt, *args):
                return

        class Server(ThreadingHTTPServer):
            daemon_threads = True

        self._httpd = Server(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()

    def url(self, host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}/"

    def _serve(self, request: BaseHTTPRequestHandler) -> None:
        with self._lock:
            self.inflight += 1
            self.total += 1
            self.max_inflight = max(self.max_inflight, self.inflight)
            self.paths.append(request.path.split("?", 1)[0])
        try:
            # Sleep in slices so a client that gives up (read timeout or an
            # enforced deadline) drops out of the in-flight count immediately.
            deadline = time.monotonic() + self.hold_seconds
            while time.monotonic() < deadline:
                if _client_closed(request):
                    return
                time.sleep(0.1)
            body = b"<html><body><a href=\"/forms/1\">form</a></body></html>"
            request.send_response(200)
            request.send_header("Content-Type", "text/html")
            request.send_header("Content-Length", str(len(body)))
            request.end_headers()
            if request.command != "HEAD":
                request.wfile.write(body)
        except Exception:
            return
        finally:
            with self._lock:
                self.inflight -= 1


class Api:
    def __init__(self, proc: subprocess.Popen, port: int, log_path: Path):
        self.proc = proc
        self.port = port
        self.log_path = log_path

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"


def _client_closed(request: BaseHTTPRequestHandler) -> bool:
    conn = request.connection
    try:
        conn.settimeout(0.0)
        peeked = conn.recv(1, socket.MSG_PEEK)
    except BlockingIOError:
        return False
    except OSError:
        return True
    finally:
        try:
            conn.settimeout(None)
        except OSError:
            return True
    return peeked == b""


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def api(discovery_database):
    port = _free_port()
    log_path = Path(f"/tmp/gunicorn-discovery-dos-{port}.log")
    env = os.environ.copy()
    env.pop("GOOGLE_API_KEY", None)
    env.pop("GOOGLE_CSE_ID", None)
    env["DB_HOST"] = DB_SETTINGS["host"]
    env["DB_PORT"] = str(DB_SETTINGS["port"])
    env["DB_USER"] = DB_SETTINGS["user"]
    env["DB_PASSWORD"] = DB_SETTINGS["password"]
    env["DB_NAME"] = DB_SETTINGS["dbname"]
    env["PYTHONPATH"] = str(ROOT)
    log_handle = log_path.open("w")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "gunicorn",
            "--bind",
            f"127.0.0.1:{port}",
            "--workers",
            str(GUNICORN_WORKERS),
            "--threads",
            str(GUNICORN_THREADS),
            "--timeout",
            str(GUNICORN_TIMEOUT_SECONDS),
            "main:create_app()",
        ],
        cwd=ROOT,
        env=env,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    server = Api(proc, port, log_path)
    try:
        _wait_until_healthy(server)
        yield server
    finally:
        _stop_process(proc)
        log_handle.close()


def _session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    return session


def _wait_until_healthy(api: Api) -> None:
    session = _session()
    deadline = time.monotonic() + 30
    last_error = ""
    while time.monotonic() < deadline:
        if api.proc.poll() is not None:
            raise RuntimeError(
                f"gunicorn exited {api.proc.returncode}: {api.log_path.read_text()[-2000:]}"
            )
        try:
            response = session.get(api.url("/health"), timeout=1)
            if response.status_code == 200:
                return
            last_error = f"status {response.status_code}"
        except requests.RequestException as exc:
            last_error = str(exc)
        time.sleep(0.1)
    raise RuntimeError(f"gunicorn did not become healthy: {last_error}")


def _stop_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, 15)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, 9)
        proc.wait(timeout=5)


def _create_payload(url: str) -> dict:
    return {"url": url, "max_forms": 5000, "name": "Scan"}


def _post_create(api: Api, url: str, timeout: float) -> requests.Response:
    return _session().post(
        api.url("/api/batch/create"),
        json=_create_payload(url),
        timeout=timeout,
    )


@pytest.fixture
def origin():
    site = Origin(hold_seconds=30)
    site.start()
    yield site
    site.stop()


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "scan.gov.invalid", "credit.invalid"],
)
def test_create_batch_accepts_scan_without_waiting_for_crawl(api: Api, origin: Origin, host: str):
    """A url-only create must be stored and answered before the crawl finishes.

    127.0.0.1 takes the default auto budget. scan.gov.invalid contains .gov.
    credit.invalid contains the financial keyword. All three are the same
    create_batch discovery branch.
    """
    before = _batch_count()
    started = time.monotonic()
    try:
        response = _post_create(api, origin.url(host), timeout=RETURN_WITHIN_SECONDS)
    except requests.Timeout:
        pytest.fail(
            "POST /api/batch/create was still running after "
            f"{RETURN_WITHIN_SECONDS}s while the origin held "
            f"{origin.paths[:4]} (inflight={origin.inflight}, total={origin.total})"
        )
    elapsed = time.monotonic() - started
    assert elapsed < RETURN_WITHIN_SECONDS
    assert response.status_code in ACCEPTED, response.text
    body = response.json()
    assert body.get("success") is True
    batch_id = body.get("batch_id")
    assert isinstance(batch_id, str) and batch_id

    # Discovery must still be started. The origin holds each response, so a
    # crawl cannot have finished before this wait ends.
    crawl_deadline = time.monotonic() + 5
    while time.monotonic() < crawl_deadline and origin.total < 1:
        time.sleep(0.05)
    assert origin.total >= 1, "accepted scan never contacted the origin"
    status = _session().get(api.url(f"/api/batch/status/{batch_id}"), timeout=2)
    assert status.status_code == 200, status.text
    batch = status.json()["batch"]
    assert batch["batch_id"] == batch_id
    assert batch.get("discovery_status") in {"in_progress", "pending", "queued"}
    assert _batch_count() == before + 1


def test_overlapping_scans_leave_request_threads_and_reject_overflow(api: Api, origin: Origin):
    """Eight overlapping scans must not fill the eight request threads.

    At most MAX_CONCURRENT_DISCOVERY_CRAWLS crawls may touch the origin.
    The rest are rejected with 429 and do not insert a batch row.
    """
    before = _batch_count()
    session = _session()
    results: list[requests.Response | BaseException] = []
    lock = threading.Lock()

    def send() -> None:
        try:
            response = session.post(
                api.url("/api/batch/create"),
                json=_create_payload(origin.url()),
                timeout=RETURN_WITHIN_SECONDS,
            )
        except BaseException as exc:  # requests.Timeout is an Exception
            outcome: requests.Response | BaseException = exc
        else:
            outcome = response
        with lock:
            results.append(outcome)

    threads = [
        threading.Thread(target=send, daemon=True) for _ in range(GUNICORN_THREADS)
    ]
    for thread in threads:
        thread.start()

    # Give the crawls time to seize threads, then ask for /health the way
    # the image health check does.
    deadline = time.monotonic() + RETURN_WITHIN_SECONDS
    while time.monotonic() < deadline and origin.max_inflight < 1:
        time.sleep(0.02)
    health_started = time.monotonic()
    try:
        health = session.get(api.url("/health"), timeout=RETURN_WITHIN_SECONDS)
    except requests.Timeout:
        pytest.fail(
            "GET /health did not return within "
            f"{RETURN_WITHIN_SECONDS}s while discovery inflight peaked at "
            f"{origin.max_inflight} (gunicorn threads={GUNICORN_THREADS})"
        )
    health_elapsed = time.monotonic() - health_started
    for thread in threads:
        thread.join(timeout=RETURN_WITHIN_SECONDS)

    assert health.status_code == 200, health.text
    assert health_elapsed < RETURN_WITHIN_SECONDS
    assert origin.max_inflight <= MAX_CONCURRENT_DISCOVERY_CRAWLS, (
        f"origin saw {origin.max_inflight} overlapping crawl connections; "
        f"cap is {MAX_CONCURRENT_DISCOVERY_CRAWLS}; paths={origin.paths}"
    )
    assert len(results) == GUNICORN_THREADS, (
        f"only {len(results)} creates finished within {RETURN_WITHIN_SECONDS}s; "
        f"inflight={origin.inflight} paths={origin.paths}"
    )
    accepted = []
    for outcome in results:
        assert not isinstance(outcome, BaseException), outcome
        if outcome.status_code in ACCEPTED:
            accepted.append(outcome)
        else:
            assert outcome.status_code == REJECTED, outcome.text
            body = outcome.json()
            assert body.get("success") is False
            assert "batch_id" not in body
    assert 1 <= len(accepted) <= MAX_CONCURRENT_DISCOVERY_CRAWLS
    assert _batch_count() == before + len(accepted)


def test_rejected_scan_does_not_start_crawl_or_insert_batch(api: Api, origin: Origin):
    """Fill the cap, then reject the next scan before any side effect."""
    session = _session()
    holders: list[threading.Thread] = []
    held: list[requests.Response | BaseException] = []
    lock = threading.Lock()

    def hold() -> None:
        try:
            response = session.post(
                api.url("/api/batch/create"),
                json=_create_payload(origin.url()),
                timeout=5,
            )
        except BaseException as exc:
            outcome: requests.Response | BaseException = exc
        else:
            outcome = response
        with lock:
            held.append(outcome)

    for _ in range(MAX_CONCURRENT_DISCOVERY_CRAWLS):
        thread = threading.Thread(target=hold, daemon=True)
        holders.append(thread)
        thread.start()

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and len(held) < MAX_CONCURRENT_DISCOVERY_CRAWLS:
        time.sleep(0.02)
    assert len(held) == MAX_CONCURRENT_DISCOVERY_CRAWLS, (
        f"cap-filling creates did not finish; inflight={origin.inflight} held={held}"
    )
    for outcome in held:
        if isinstance(outcome, BaseException):
            pytest.fail(
                "create did not return before discovery finished, so a full "
                f"cap cannot be distinguished from a blocked handler ({outcome})"
            )
        assert outcome.status_code in ACCEPTED, outcome.text

    connections_before = origin.total
    batches_before = _batch_count()
    try:
        rejected = session.post(
            api.url("/api/batch/create"),
            json=_create_payload(origin.url()),
            timeout=RETURN_WITHIN_SECONDS,
        )
    except requests.Timeout:
        pytest.fail(
            "overflow POST /api/batch/create blocked instead of rejecting "
            f"(origin total {origin.total}, was {connections_before})"
        )
    assert rejected.status_code == REJECTED, rejected.text
    assert rejected.json().get("success") is False
    assert "batch_id" not in rejected.json()
    assert origin.total == connections_before
    assert origin.max_inflight <= MAX_CONCURRENT_DISCOVERY_CRAWLS
    assert _batch_count() == batches_before


def test_crawl_io_stops_within_gunicorn_timeout(api: Api):
    """A non-responding origin must not keep discovery running past the
    worker timeout. The create call itself still has to return immediately."""
    site = Origin(hold_seconds=GUNICORN_TIMEOUT_SECONDS + 30)
    site.start()
    try:
        box: dict = {}

        def send() -> None:
            try:
                box["response"] = _post_create(
                    api, site.url(), timeout=GUNICORN_TIMEOUT_SECONDS + 15
                )
            except BaseException as exc:
                box["error"] = exc

        started = time.monotonic()
        thread = threading.Thread(target=send, daemon=True)
        thread.start()
        thread.join(RETURN_WITHIN_SECONDS)
        returned_fast = (
            not thread.is_alive()
            and "response" in box
            and box["response"].status_code in ACCEPTED
        )
        remaining = (started + GUNICORN_TIMEOUT_SECONDS) - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
        # One extra second so an in-flight read that began at the deadline
        # is visible if the crawler does not cancel it.
        time.sleep(1)
        assert returned_fast, (
            "create did not accept the scan within "
            f"{RETURN_WITHIN_SECONDS}s (alive={thread.is_alive()} box={list(box)} "
            f"origin_total={site.total} inflight={site.inflight})"
        )
        assert site.inflight == 0, (
            "discovery still held an origin connection "
            f"{GUNICORN_TIMEOUT_SECONDS + 1:.0f}s after create; "
            f"gunicorn timeout is {GUNICORN_TIMEOUT_SECONDS}s; paths={site.paths}"
        )
    finally:
        site.stop()
