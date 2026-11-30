# app/services/safe_http.py
# Outbound HTTP for caller-supplied URLs.
#
# Every connection resolves its host once, refuses the connection unless every
# resolved address is publicly routable, and connects to the address it
# checked. Redirects open new connections through the same path, so a
# redirect or a second DNS answer cannot reach loopback, private, link-local
# or metadata addresses.

import ipaddress
import socket
import sys
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError
from urllib3.util import connection as urllib3_connection

__all__ = [
    "UnsafeURLError",
    "PublicOnlyAdapter",
    "is_public_address",
    "check_url",
    "public_session",
    "get",
]

_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")
_NAT64_PREFIXES = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


class UnsafeURLError(requests.exceptions.ConnectionError):
    """The URL points at an address that outbound fetches may not reach."""


class _BlockedDestination(Exception):
    # Deliberately not an OSError: urllib3 would otherwise treat it as a
    # retryable connection failure.
    pass


def is_public_address(ip) -> bool:
    try:
        addr = ipaddress.ip_address(str(ip).split("%", 1)[0])
    except ValueError:
        return False
    if addr.version == 6:
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif addr.sixtofour is not None:
            addr = addr.sixtofour
        elif addr.teredo is not None:
            return False
        elif addr in _IPV4_COMPATIBLE:
            return False
        else:
            for net in _NAT64_PREFIXES:
                if addr in net:
                    addr = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
                    break
    return addr.is_global and not addr.is_multicast


def check_url(url: str) -> str:
    """Validate a caller URL without resolving it and return it with a scheme.

    Rejects schemes other than http/https, missing hosts, and hosts written as
    non-public IP literals. Hostnames are enforced at connection time.
    """
    url = (url or "").strip()
    if "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https"):
        raise UnsafeURLError("Only http and https URLs are supported")
    host = parts.hostname
    if not host:
        raise UnsafeURLError("URL has no host")
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return url
    if not is_public_address(host):
        raise UnsafeURLError("URL points at a non-public address")
    return url


def _connect_public(conn):
    host = conn._dns_host
    try:
        infos = socket.getaddrinfo(
            host, conn.port, urllib3_connection.allowed_gai_family(), socket.SOCK_STREAM
        )
    except socket.gaierror as e:
        raise NameResolutionError(conn.host, conn, e) from e

    if not infos or not all(is_public_address(info[4][0]) for info in infos):
        raise _BlockedDestination(f"Refusing to connect to {conn.host}: not a public address")

    err = None
    for _family, _type, _proto, _canon, sockaddr in infos:
        try:
            sock = urllib3_connection.create_connection(
                (sockaddr[0], conn.port),
                conn.timeout,
                source_address=conn.source_address,
                socket_options=conn.socket_options,
            )
        except socket.timeout as e:
            raise ConnectTimeoutError(
                conn,
                f"Connection to {conn.host} timed out. (connect timeout={conn.timeout})",
            ) from e
        except OSError as e:
            err = e
            continue
        sys.audit("http.client.connect", conn, conn.host, conn.port)
        return sock
    raise NewConnectionError(conn, f"Failed to establish a new connection: {err}")


class _PublicHTTPConnection(HTTPConnection):
    def _new_conn(self):
        return _connect_public(self)


class _PublicHTTPSConnection(HTTPSConnection):
    def _new_conn(self):
        return _connect_public(self)


class _PublicHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection


class _PublicHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


class PublicOnlyAdapter(HTTPAdapter):
    """HTTPAdapter whose connections only reach publicly routable addresses.

    Proxies are ignored: a proxy would resolve the destination itself, out of
    reach of the address check.
    """

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _PublicHTTPConnectionPool,
            "https": _PublicHTTPSConnectionPool,
        }

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        try:
            return super().send(
                request, stream=stream, timeout=timeout, verify=verify, cert=cert, proxies={}
            )
        except _BlockedDestination as e:
            raise UnsafeURLError(str(e), request=request) from e


def public_session(adapter: HTTPAdapter | None = None) -> requests.Session:
    session = requests.Session()
    adapter = adapter or PublicOnlyAdapter()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def get(url: str, **kwargs) -> requests.Response:
    """requests.get() restricted to public addresses."""
    with public_session() as session:
        return session.get(url, **kwargs)
