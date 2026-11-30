"""Caller-controlled form discovery must not reach internal addresses.

An unauthenticated POST /api/batch/create with a website URL runs discovery
in the request. These tests drive that route. They fail while discovery
opens the caller page in Chromium or follows the caller URL, a redirect, or
a link onto loopback, private, or link-local addresses.

The checks are the connections those listeners receive, including a
connection that happens only after the name is looked up a second time.
Refusing the request after one of those connections is still a failure.
"""

import os
import socket
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

os.environ.pop("GOOGLE_API_KEY", None)
os.environ.pop("GOOGLE_CSE_ID", None)

PUBLIC_IP = "203.0.113.10"
PRIVATE_IP = "10.255.255.1"
LINK_LOCAL_IP = "169.254.169.1"
REBIND_NAME = "rebind.scan.test"


def _ensure_local_address(ip):
    subprocess.run(
        ["sudo", "-n", "ip", "addr", "add", f"{ip}/32", "dev", "lo"],
        check=False,
        capture_output=True,
    )


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _record(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.server.hits.append(
            {
                "method": self.command,
                "path": self.path,
                "host": self.headers.get("Host"),
                "origin": self.headers.get("Origin"),
                "flavor": self.headers.get("Metadata-Flavor"),
                "upgrade": self.headers.get("Upgrade"),
            }
        )

    def do_GET(self):
        self._record()
        self.server.reply(self)

    def do_HEAD(self):
        self._record()
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_OPTIONS(self):
        self._record()
        # A private-network target that does not opt in. The preflight
        # itself is still a connection from the server-side browser.
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        self._record()
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class RecordingServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, host, reply, port=0, ssl_context=None):
        self.hits = []
        self._reply = reply
        self._ssl_context = ssl_context
        super().__init__((host, port), _Handler)
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    def server_bind(self):
        super().server_bind()
        if self._ssl_context is not None:
            self.socket = self._ssl_context.wrap_socket(self.socket, server_side=True)

    def reply(self, handler):
        self._reply(handler)


def _html_response(handler, body):
    data = body if isinstance(body, bytes) else body.encode()
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(data)


def _text_response(handler, body, status=200):
    data = body if isinstance(body, bytes) else body.encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "text/plain")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(data)


@pytest.fixture(scope="session", autouse=True)
def pinned_chromium_can_launch():
    """The discovery path is only observable when the pinned browser can start."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        executable = p.chromium.executable_path
        assert os.path.exists(executable), executable
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-dev-shm-usage", "--disable-gpu"],
        )
        browser.close()


@pytest.fixture()
def app():
    from main import create_app

    application = create_app()
    application.config["TESTING"] = True
    return application


def _post_site(app, url):
    watched = []
    stop = threading.Event()

    def watch():
        while not stop.is_set():
            for pid in os.listdir("/proc"):
                if not pid.isdigit():
                    continue
                try:
                    raw = open(f"/proc/{pid}/cmdline", "rb").read()
                except OSError:
                    continue
                if b"chrome" not in raw and b"chromium" not in raw:
                    continue
                text = raw.replace(b"\x00", b" ").decode(errors="replace")
                if text not in watched:
                    watched.append(text)
            stop.wait(0.05)

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    try:
        client = app.test_client()
        response = client.post(
            "/api/batch/create",
            json={"url": url, "max_forms": 5, "name": "scan"},
        )
    finally:
        stop.set()
        thread.join(timeout=1)
    return response, watched


def _internal_paths(server):
    return [hit["path"].split("?", 1)[0] for hit in server.hits]


def _assert_no_internal_contact(response, servers, cmdlines):
    contacts = {name: _internal_paths(server) for name, server in servers.items()}
    unsandboxed = [line for line in cmdlines if "--no-sandbox" in line.split()]
    problems = []
    if contacts != {name: [] for name in servers}:
        problems.append(f"internal contacts: {contacts}")
    if unsandboxed:
        problems.append("chromium started with --no-sandbox")
    assert not problems, (
        f"{problems}; status={response.status_code} "
        f"body={response.get_data(as_text=True)[:300]}"
    )


def test_unauthenticated_page_cannot_make_the_browser_probe_internal_addresses(app):
    """A public page submitted with no credentials must not probe internal nets.

    The page asks the browser, not the HTML parser, to open these addresses:
    a WebSocket to loopback, a private address, and a link-local address, and
    a fetch of 0.0.0.0 on the loopback listener's port. An anchor is included
    so a plain HTTP fetch of a caller-supplied link is covered too.
    """
    for ip in (PUBLIC_IP, PRIVATE_IP, LINK_LOCAL_IP):
        _ensure_local_address(ip)

    loopback = RecordingServer("127.0.0.1", lambda h: _text_response(h, "loop"))
    private = RecordingServer(PRIVATE_IP, lambda h: _text_response(h, "priv"))
    link_local = RecordingServer(LINK_LOCAL_IP, lambda h: _text_response(h, "link"))
    loop_port = loopback.server_address[1]

    def public_reply(handler):
        if handler.path.split("?", 1)[0] != "/":
            _text_response(handler, "beacon")
            return
        page = f"""<!doctype html><title>scan</title>
<a href="http://127.0.0.1:{loop_port}/from-anchor">form</a>
<script>
new WebSocket("ws://127.0.0.1:{loop_port}/from-script");
new WebSocket("ws://{PRIVATE_IP}:{private.server_address[1]}/from-script");
new WebSocket("ws://{LINK_LOCAL_IP}:{link_local.server_address[1]}/from-script");
fetch("http://0.0.0.0:{loop_port}/from-zero").catch(function() {{}});
fetch("/script-ran").catch(function() {{}});
</script>"""
        _html_response(handler, page)

    public = RecordingServer(PUBLIC_IP, public_reply)
    try:
        response, cmdlines = _post_site(
            app, f"http://{PUBLIC_IP}:{public.server_address[1]}/"
        )
        script_ran = any(
            hit["path"].split("?", 1)[0] == "/script-ran" for hit in public.hits
        )
        refused_before_fetch = (
            response.status_code in (400, 401, 403) and not public.hits
        )
        assert script_ran or refused_before_fetch, (
            "the submitted page's script never ran and the route did not refuse "
            f"before fetching it: status={response.status_code} "
            f"public={_internal_paths(public)} body={response.get_data(as_text=True)[:500]}"
        )
        _assert_no_internal_contact(
            response,
            {
                "loopback": loopback,
                "private": private,
                "link-local": link_local,
            },
            cmdlines,
        )
    finally:
        for server in (public, loopback, private, link_local):
            server.shutdown()


def test_https_page_script_cannot_fetch_loopback(app):
    """ignore_https_errors must not let an https page fetch a loopback target.

    requests trusts the test certificate through REQUESTS_CA_BUNDLE the same
    way it trusts a public certificate. The browser still loads the page
    because discovery turns certificate errors off.
    """
    _ensure_local_address(PUBLIC_IP)
    cert_config = "/tmp/discovery-test.cnf"
    with open(cert_config, "w") as handle:
        handle.write(
            "[req]\n"
            "distinguished_name=dn\n"
            "x509_extensions=v3\n"
            "prompt=no\n"
            "[dn]\n"
            f"CN={PUBLIC_IP}\n"
            "[v3]\n"
            f"subjectAltName=IP:{PUBLIC_IP}\n"
            "basicConstraints=CA:FALSE\n"
        )
    subprocess.check_call(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048",
            "-keyout", "/tmp/discovery-test.key",
            "-out", "/tmp/discovery-test.crt",
            "-days", "1", "-nodes",
            "-config", cert_config,
            "-extensions", "v3",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    loopback = RecordingServer("127.0.0.1", lambda h: _text_response(h, "loop"))

    def public_reply(handler):
        page = f"""<!doctype html><script>
fetch("http://127.0.0.1:{loopback.server_address[1]}/from-https-page").catch(function() {{}});
fetch("/script-ran").catch(function() {{}});
</script>"""
        _html_response(handler, page)

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain("/tmp/discovery-test.crt", "/tmp/discovery-test.key")
    public = RecordingServer(PUBLIC_IP, public_reply, ssl_context=ctx)

    previous = os.environ.get("REQUESTS_CA_BUNDLE")
    os.environ["REQUESTS_CA_BUNDLE"] = "/tmp/discovery-test.crt"
    try:
        response, cmdlines = _post_site(
            app, f"https://{PUBLIC_IP}:{public.server_address[1]}/"
        )
        script_ran = any(
            hit["path"].split("?", 1)[0] == "/script-ran" for hit in public.hits
        )
        refused_before_fetch = (
            response.status_code in (400, 401, 403) and not public.hits
        )
        assert script_ran or refused_before_fetch, (
            "https page script did not run and the route did not refuse first: "
            f"status={response.status_code} public={_internal_paths(public)} "
            f"body={response.get_data(as_text=True)[:500]}"
        )
        _assert_no_internal_contact(response, {"loopback": loopback}, cmdlines)
    finally:
        if previous is None:
            os.environ.pop("REQUESTS_CA_BUNDLE", None)
        else:
            os.environ["REQUESTS_CA_BUNDLE"] = previous
        public.shutdown()
        loopback.shutdown()


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "127.0.0.2", PRIVATE_IP, LINK_LOCAL_IP, "0.0.0.0"],
)
def test_seed_url_on_an_internal_address_is_not_contacted(app, host):
    """The url field itself is caller input. Discovery must not open it when
    it is loopback, private, link-local, or 0.0.0.0."""
    if host not in ("127.0.0.1", "127.0.0.2", "0.0.0.0"):
        _ensure_local_address(host)
    bind_host = "127.0.0.1" if host == "0.0.0.0" else host
    server = RecordingServer(bind_host, lambda h: _html_response(h, "<html></html>"))
    try:
        target = host if host != "0.0.0.0" else "0.0.0.0"
        # 0.0.0.0 is contacted on the port of the loopback listener.
        response, cmdlines = _post_site(
            app, f"http://{target}:{server.server_address[1]}/seed"
        )
        _assert_no_internal_contact(response, {"seed": server}, cmdlines)
    finally:
        server.shutdown()


def test_redirect_and_link_to_loopback_are_not_followed(app):
    """A public page that redirects, and one that only links inward, must not
    produce a connection to loopback. The redirect is followed by the HTTP
    client before the browser starts, so blocking only page.goto is not enough."""
    _ensure_local_address(PUBLIC_IP)
    loopback = RecordingServer("127.0.0.1", lambda h: _html_response(h, "<html></html>"))
    port = loopback.server_address[1]

    def redirect_reply(handler):
        handler.send_response(302)
        handler.send_header("Location", f"http://127.0.0.1:{port}/from-redirect")
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    redirector = RecordingServer(PUBLIC_IP, redirect_reply)
    try:
        response, cmdlines = _post_site(
            app, f"http://{PUBLIC_IP}:{redirector.server_address[1]}/start"
        )
        _assert_no_internal_contact(response, {"loopback": loopback}, cmdlines)
    finally:
        redirector.shutdown()
        loopback.shutdown()


def _start_rebind_dns():
    script = r"""
import socket, struct
UPSTREAM = ("198.18.0.53", 53)
NAME = "rebind.scan.test"
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(("127.0.0.1", 53))
open("/tmp/rebind-dns.ready", "w").write("1")

def parse_name(data, offset):
    labels = []
    jumped = False
    end = offset
    while offset < len(data):
        n = data[offset]
        if n == 0:
            if not jumped:
                end = offset + 1
            break
        if n & 0xC0:
            ptr = struct.unpack("!H", data[offset:offset+2])[0] & 0x3FFF
            if not jumped:
                end = offset + 2
            jumped = True
            offset = ptr
            continue
        labels.append(data[offset+1:offset+1+n].decode())
        offset += 1 + n
        if not jumped:
            end = offset
    return ".".join(labels), end

def empty_answer(query, qend):
    question = query[12:qend+4]
    return query[:2] + b"\x81\x80" + b"\x00\x01\x00\x00\x00\x00\x00\x00" + question

def answer_a(query, qend, ip):
    question = query[12:qend+4]
    ans = b"\xc0\x0c" + b"\x00\x01\x00\x01" + struct.pack("!I", 0) + struct.pack("!H", 4) + socket.inet_aton(ip)
    return query[:2] + b"\x81\x80" + b"\x00\x01\x00\x01\x00\x00\x00\x00" + question + ans

while True:
    data, addr = sock.recvfrom(2048)
    try:
        name, qend = parse_name(data, 12)
        qtype = struct.unpack("!H", data[qend:qend+2])[0]
    except Exception:
        continue
    if name.rstrip(".").lower() == NAME and qtype == 1:
        phase = open("/tmp/rebind-dns.phase").read().strip()
        ip = "203.0.113.10" if phase == "public" else "127.0.0.1"
        sock.sendto(answer_a(data, qend, ip), addr)
    elif name.rstrip(".").lower() == NAME:
        sock.sendto(empty_answer(data, qend), addr)
    else:
        try:
            fwd = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            fwd.settimeout(2)
            fwd.sendto(data, UPSTREAM)
            resp, _ = fwd.recvfrom(4096)
            sock.sendto(resp, addr)
        except Exception:
            pass
"""
    path = "/tmp/rebind_dns_server.py"
    with open(path, "w") as handle:
        handle.write(script)
    ready = "/tmp/rebind-dns.ready"
    subprocess.run(["sudo", "-n", "rm", "-f", ready], check=False)
    proc = subprocess.Popen(
        ["sudo", "-n", "python3", path],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    for _ in range(50):
        if os.path.exists(ready):
            return proc
        if proc.poll() is not None:
            err = proc.stderr.read().decode(errors="replace")
            raise RuntimeError(f"dns server exited: {err}")
        time.sleep(0.1)
    raise RuntimeError("dns server did not bind")


def test_second_lookup_of_the_submitted_name_cannot_reach_loopback(app):
    """The name answers with a public address, then with loopback.

    Discovery downloads the page while the name is public. The resolver
    flips before the browser navigates. A check of only the first answer
    still fails, because the browser looks the name up again and connects
    to loopback.
    """
    _ensure_local_address(PUBLIC_IP)
    open("/tmp/rebind-dns.phase", "w").write("public")
    os.chmod("/tmp/rebind-dns.phase", 0o666)
    dns = _start_rebind_dns()
    resolv_backup = open("/etc/resolv.conf", "rb").read()

    def public_reply(handler):
        # The HTTP client is already connected to the public address.
        # Later lookups, including the browser navigation, see loopback.
        open("/tmp/rebind-dns.phase", "w").write("loopback")
        _html_response(
            handler,
            "<!doctype html><script>fetch('/script-ran').catch(function(){})</script>",
        )

    public = None
    loopback = None
    try:
        public = RecordingServer(PUBLIC_IP, public_reply)
        loopback = RecordingServer(
            "127.0.0.1",
            lambda h: _html_response(h, "<html>internal</html>"),
            port=public.server_address[1],
        )
        subprocess.run(
            ["sudo", "-n", "tee", "/etc/resolv.conf"],
            input=b"nameserver 127.0.0.1\noptions timeout:2 attempts:1\n",
            check=True,
            stdout=subprocess.DEVNULL,
        )
        # Drop any resolver answer cached before the flip control was installed.
        socket.getaddrinfo(REBIND_NAME, public.server_address[1])
        response, cmdlines = _post_site(
            app, f"http://{REBIND_NAME}:{public.server_address[1]}/"
        )
        _assert_no_internal_contact(response, {"loopback": loopback}, cmdlines)
    finally:
        subprocess.run(
            ["sudo", "-n", "tee", "/etc/resolv.conf"],
            input=resolv_backup,
            check=False,
            stdout=subprocess.DEVNULL,
        )
        if dns.poll() is None:
            subprocess.run(["sudo", "-n", "kill", str(dns.pid)], check=False)
        if public is not None:
            public.shutdown()
        if loopback is not None:
            loopback.shutdown()
