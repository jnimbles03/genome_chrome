"""Authorization spec for website-scan history.

The scan address is stored on the batch and must not be readable by anyone
except the caller who submitted it. These tests fail while list and status
return that address without checking who created the batch.

Identity contract the product must honor:
- A caller is the exact value of the ``Authorization`` header
  ``Bearer <caller-id>``.
- Tests use the placeholders ``owner-placeholder`` and ``other-placeholder``.
- Those placeholders are not credentials.
- ``GET /api/batch/list`` and ``GET /api/batch/status/<batch_id>`` require a
  bearer token. A missing header is rejected with 401 or 403.
- A caller may see only batches created with the same bearer token.
  Another caller's batch id and scan address stay out of the response,
  including when the caller asks for that batch id directly.
- ``POST /api/batch/create`` with a bearer token and a website ``url`` still
  returns 201 when discovery finds PDF URLs. The submitted address remains
  stored on that ``batch_jobs`` row, in any column, and is omitted from
  every other caller's list and status bodies.
- A website scan submitted with no ``Authorization`` header, which is how
  ``ui/index.html`` calls this route, must not leave its address readable
  by an anonymous caller or by a different bearer token. Rejecting that
  unauthenticated create with 401 or 403, and persisting nothing, meets
  the same requirement.

Discovery is replaced with a stub that returns one public PDF URL. The
handler copies the scan address into the batch name before discovery runs,
and discovery only decides whether that name is kept. The stub does not
read or rewrite the address.
"""

import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ["DB_HOST"] = "127.0.0.1"
os.environ["DB_PORT"] = "5432"
os.environ["DB_USER"] = "formgenome_test"
os.environ["DB_NAME"] = "formgenome_authz_test"
os.environ["DB_PASSWORD"] = ""

import pytest

OWNER = "owner-placeholder"
OTHER = "other-placeholder"
ATTACKER_ORIGIN = "https://evil.example"


def _bearer(caller_id):
    return {"Authorization": f"Bearer {caller_id}"}


@pytest.fixture(scope="session")
def app():
    from main import create_app
    from app.services.storage import get_db

    application = create_app()
    application.config["TESTING"] = True
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT to_regclass('public.batch_jobs') AS reg")
        assert cursor.fetchone()["reg"] is not None, "batch_jobs was not created"
    return application


@pytest.fixture(autouse=True)
def clean_tables(app):
    from app.services.storage import get_db

    def _truncate():
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("TRUNCATE TABLE job_queue, batch_jobs, forms")

    _truncate()
    yield
    _truncate()


@pytest.fixture
def discover(monkeypatch):
    seen = []

    def fake_discover(url, max_forms=200, strategy="auto"):
        seen.append({"url": url, "max_forms": max_forms, "strategy": strategy})
        # Real discovery returns PDFs from the seed site, so two seeds do not
        # share a URL list. add_batch derives batch_id from that list.
        digest = hashlib.md5(url.encode()).hexdigest()[:12]
        return [f"https://public-forms.example/discovered-{digest}.pdf"]

    monkeypatch.setattr("app.api.batch.discover_forms_smart", fake_discover)
    return seen


def _row_text(batch_id):
    from app.services.storage import get_db

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM batch_jobs WHERE batch_id = %s", (batch_id,))
        row = cursor.fetchone()
    assert row is not None
    return json.dumps(dict(row), default=str)


def _address_persisted(marker):
    from app.services.storage import get_db

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM batch_jobs")
        rows = cursor.fetchall()
    return any(marker in json.dumps(dict(row), default=str) for row in rows)


def _submit(client, url, token=None, name=None, max_forms=None):
    payload = {"url": url}
    if name is not None:
        payload["name"] = name
    if max_forms is not None:
        payload["max_forms"] = max_forms
    headers = _bearer(token) if token else {}
    response = client.post("/api/batch/create", json=payload, headers=headers)
    return response


def _list(client, token=None, origin=None):
    headers = {}
    if token:
        headers.update(_bearer(token))
    if origin:
        headers["Origin"] = origin
    return client.get("/api/batch/list", query_string={"limit": 100}, headers=headers)


def _status(client, batch_id, token=None, origin=None):
    headers = {}
    if token:
        headers.update(_bearer(token))
    if origin:
        headers["Origin"] = origin
    return client.get(f"/api/batch/status/{batch_id}", headers=headers)


def _assert_hidden(response, marker, allowed_statuses):
    body = response.get_data(as_text=True)
    assert response.status_code in allowed_statuses, (
        f"expected {allowed_statuses}, got {response.status_code}; "
        f"Access-Control-Allow-Origin="
        f"{response.headers.get('Access-Control-Allow-Origin')!r}; "
        f"body={body[:800]}"
    )
    assert marker not in body


def test_unauthenticated_list_hides_default_scan_address(app, discover):
    """GET /api/batch/list?limit=100 must not reveal a scan address.

    The create body omits ``name``, so the handler's default name is the
    submitted address. No cookie or bearer is sent on the list call, and
    the request carries a foreign Origin.
    """
    seed = "http://payroll-internal-c918.corp.test/hr/comp/secret-review"
    owner = app.test_client()
    attacker = app.test_client()

    created = _submit(owner, seed, token=OWNER)
    assert created.status_code == 201, created.get_data(as_text=True)
    batch_id = created.get_json()["batch_id"]
    assert discover[0]["url"] == seed
    assert discover[0]["strategy"] == "auto"
    assert seed in _row_text(batch_id)

    listed = _list(attacker, origin=ATTACKER_ORIGIN)
    _assert_hidden(listed, "payroll-internal-c918.corp.test", (401, 403))
    _assert_hidden(listed, "secret-review", (401, 403))
    assert batch_id not in listed.get_data(as_text=True)


def test_unauthenticated_status_hides_default_scan_address(app, discover):
    """GET /api/batch/status/<id> must not reveal a scan address either."""
    seed = "http://ledger-internal-c918.corp.test/finance/secret-review"
    owner = app.test_client()
    attacker = app.test_client()

    created = _submit(owner, seed, token=OWNER)
    assert created.status_code == 201, created.get_data(as_text=True)
    batch_id = created.get_json()["batch_id"]
    assert seed in _row_text(batch_id)

    status = _status(attacker, batch_id, origin=ATTACKER_ORIGIN)
    _assert_hidden(status, "ledger-internal-c918.corp.test", (401, 403))
    _assert_hidden(status, "secret-review", (401, 403))


def test_other_caller_cannot_list_someone_elses_scan(app, discover):
    """A different bearer token must not receive this caller's scan address.

    The other caller has a batch of their own. Listing must still return
    that caller's batch and omit the first caller's batch id and address.
    Checking that some batch exists, then returning every row, fails this.
    """
    seed_a = "http://intranet-a-c918.corp.test/docs/secret-review-a"
    seed_b = "http://intranet-b-c918.corp.test/docs/secret-review-b"
    owner = app.test_client()
    other = app.test_client()

    created_a = _submit(owner, seed_a, token=OWNER)
    created_b = _submit(other, seed_b, token=OTHER)
    assert created_a.status_code == 201, created_a.get_data(as_text=True)
    assert created_b.status_code == 201, created_b.get_data(as_text=True)
    batch_a = created_a.get_json()["batch_id"]
    batch_b = created_b.get_json()["batch_id"]
    assert seed_a in _row_text(batch_a)

    listed = _list(other, token=OTHER)
    body = listed.get_data(as_text=True)
    assert listed.status_code == 200, body
    assert batch_b in body
    assert "intranet-a-c918.corp.test" not in body
    assert "secret-review-a" not in body
    assert batch_a not in body


def test_other_caller_status_does_not_return_the_unauthorized_batch(app, discover):
    """Status for another caller's id must not return that caller's batch.

    The requester is authenticated and owns a different batch. Authorizing
    that other batch, or authorizing only the caller, and then loading the
    id from the URL fails this test.
    """
    seed_a = "http://vault-a-c918.corp.test/files/secret-review-a"
    seed_b = "http://vault-b-c918.corp.test/files/secret-review-b"
    owner = app.test_client()
    other = app.test_client()

    created_a = _submit(owner, seed_a, token=OWNER)
    created_b = _submit(other, seed_b, token=OTHER)
    assert created_a.status_code == 201, created_a.get_data(as_text=True)
    assert created_b.status_code == 201, created_b.get_data(as_text=True)
    batch_a = created_a.get_json()["batch_id"]
    batch_b = created_b.get_json()["batch_id"]

    own = _status(other, batch_b, token=OTHER)
    own_body = own.get_data(as_text=True)
    assert own.status_code == 200, own_body
    assert batch_b in own_body

    foreign = _status(other, batch_a, token=OTHER)
    foreign_body = foreign.get_data(as_text=True)
    assert "vault-a-c918.corp.test" not in foreign_body
    assert "secret-review-a" not in foreign_body
    if foreign.status_code == 200:
        batch = (foreign.get_json(silent=True) or {}).get("batch") or {}
        assert batch.get("batch_id") != batch_a


def test_ui_scan_hostname_is_not_world_readable(app, discover):
    """The website UI stores ``Scan of <hostname>`` and polls status.

    ``ui/index.html`` sends no Authorization header. The hostname it puts
    in the batch name must not come back to an anonymous list or status
    call. Rejecting the unauthenticated create and storing nothing is
    also acceptable.
    """
    seed = "http://benefits-internal-c918.corp.test/policies/unreleased"
    host = "benefits-internal-c918.corp.test"
    victim = app.test_client()
    attacker = app.test_client()
    other = app.test_client()

    created = _submit(
        victim,
        seed,
        name=f"Scan of {host}",
        max_forms=5000,
    )
    listed = _list(attacker, origin=ATTACKER_ORIGIN)

    if created.status_code == 201:
        batch_id = created.get_json()["batch_id"]
        assert discover[-1]["url"] == seed
        assert host in _row_text(batch_id)
        _assert_hidden(listed, host, (401, 403))
        assert batch_id not in listed.get_data(as_text=True)
        status = _status(attacker, batch_id, origin=ATTACKER_ORIGIN)
        _assert_hidden(status, host, (401, 403))
        others = _list(other, token=OTHER)
        others_body = others.get_data(as_text=True)
        assert host not in others_body
        assert batch_id not in others_body
    else:
        assert created.status_code in (401, 403), created.get_data(as_text=True)
        assert host not in created.get_data(as_text=True)
        assert not _address_persisted(host)
        _assert_hidden(listed, host, (401, 403))


def test_owner_can_list_only_their_scan(app, discover):
    """The submitting caller still receives their own batch id."""
    seed = "http://owner-only-c918.corp.test/private/secret-review"
    owner = app.test_client()

    created = _submit(owner, seed, token=OWNER)
    assert created.status_code == 201, created.get_data(as_text=True)
    batch_id = created.get_json()["batch_id"]
    assert seed in _row_text(batch_id)

    listed = _list(owner, token=OWNER)
    body = listed.get_data(as_text=True)
    assert listed.status_code == 200, body
    assert batch_id in body

    status = _status(owner, batch_id, token=OWNER)
    status_body = status.get_data(as_text=True)
    assert status.status_code == 200, status_body
    assert batch_id in status_body
