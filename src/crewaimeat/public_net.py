"""The one check that keeps an agent's fetch on the public internet.

An agent runs on a computer inside somebody's home or office network, and the addresses it opens come from
a model, a search result or a web page. Any of the three can name the router, a printer, a camera, another
program on this computer or a cloud machine's metadata address. So every tool that opens an address it was
given asks here first.

THREE WAYS TO USE IT, ONE RULE (`is_public`) UNDER ALL OF THEM:

  * `check_url(url)`: is this address a public http(s) one. A look before the fetch, for a clear refusal.
  * `session()`: a `requests.Session` that checks EVERY hop of a redirect, and connects to an address it
    checked itself. The look alone is not enough: a name can answer a public address to the look and a
    private one to the connection a moment later (DNS rebinding). Here the name is resolved once, every
    answer is checked, and the connection is made to one of those answers. The certificate and the Host
    header still go by the name.
  * `GuardedProxy()`: a proxy on this computer's loopback, for a program that opens connections itself
    (Chromium, ffmpeg). It resolves, checks and connects the same way, for every request the program makes:
    the page, its redirects, its scripts and pictures. Chromium's own answer, one pinned address for a list
    of known hosts, is in `fenced_browser`; it cannot be used for an article, whose page loads from hosts
    nobody named beforehand, and Playwright's route handler is not called for a redirect's later hops.

THE OWNER'S EXCEPTION is a list of hostnames in this computer's environment (FILE_FETCH_ALLOW_HOSTS), which
a model, a page and a task cannot set. A host on it is not checked.

A computer that reaches the internet only through a company proxy: `session()` follows the environment's
proxy and then only the look before each hop applies, since the proxy makes the connection. `GuardedProxy`
connects directly, so there an article's browser render gives nothing and the source is skipped.
"""

from __future__ import annotations

import contextlib
import ipaddress
import os
import re
import select
import socket
import threading
from urllib.parse import urlsplit

import requests
import urllib3
from requests.adapters import HTTPAdapter

ALLOW_ENV = "FILE_FETCH_ALLOW_HOSTS"
#: Names that mean "this computer" or "this network" wherever they are resolved.
LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".intranet", ".corp")

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
#: Ranges that Python's `is_global` calls global in some of the versions this package runs on, and that no
#: public web server lives in: the IETF protocol block, IPv4-compatible IPv6, the local NAT64 prefix, and
#: the old site-local prefix.
_NOT_PUBLIC = tuple(ipaddress.ip_network(n) for n in ("192.0.0.0/24", "::/96", "64:ff9b:1::/48", "fec0::/10"))
#: Where a cloud machine serves its own credentials to any program on it: the IPv4 address, the same as an
#: IPv6 link-local address, and the IPv6 address one large provider uses.
_METADATA = frozenset(ipaddress.ip_address(a) for a in ("169.254.169.254", "fe80::a9fe:a9fe", "fd00:ec2::254"))
_CONNECT_S = 20.0
_IDLE_S = 90.0
_HEAD_BYTES = 64 * 1024


class AddressRefused(Exception):
    """The address is not one an agent may open. Not an OSError: a retry or a fallback must not take it
    for a connection that failed."""


class NameNotFound(AddressRefused):
    """The host's name did not resolve, so there was nothing to check."""


def _parsed(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """The IP address, or the IPv4 one that an IPv6 address carries (mapped, 6to4, NAT64)."""
    ip = ipaddress.ip_address(str(address).split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        inner = ip.ipv4_mapped or ip.sixtofour
        if inner is None and ip in _NAT64:
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        return inner or ip
    return ip


def is_metadata(address: str) -> bool:
    """Whether an IP address is the one where a cloud machine serves its own credentials."""
    return _parsed(address) in _METADATA


def names_metadata(url: str) -> bool:
    """Whether the host of `url` is, or resolves to, the metadata address. A host that does not resolve is
    not: the program that opens the address says so itself."""
    try:
        host = (urlsplit(url or "").hostname or "").rstrip(".")
        if not host:
            return False
        with contextlib.suppress(ValueError):
            return is_metadata(host)
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        return any(is_metadata(str(info[4][0])) for info in infos)
    except (OSError, UnicodeError, ValueError):
        return False


def is_public(address: str) -> bool:
    """Whether an IP address is one on the public internet. An IPv6 address that carries an IPv4 one
    (mapped, 6to4, NAT64) is judged by what it carries: `::ffff:127.0.0.1` is this computer."""
    ip = _parsed(address)
    if any(ip.version == net.version and ip in net for net in _NOT_PUBLIC):
        return False
    return ip.is_global and not ip.is_multicast


def allowed_hosts(env: str = ALLOW_ENV) -> set[str]:
    """The hosts this computer's owner exempted by name."""
    return {h.strip().lower() for h in re.split(r"[,\s]+", os.getenv(env) or "") if h.strip()}


def resolve_public(host: str, port: int | None, env: str = ALLOW_ENV) -> list[str]:
    """The addresses `host` answers, when EVERY one of them is public or the owner allowed the host.

    One private answer among public ones refuses the name: which one a program would pick is not ours to
    bet on."""
    name = (host or "").strip("[]").lower()
    plain = name.rstrip(".")
    allowed = plain in allowed_hosts(env)
    if not allowed and (plain == "localhost" or plain.endswith(LOCAL_SUFFIXES)):
        raise AddressRefused(
            f"{plain} is a name of this machine or its network. Only the owner can allow such a host ({env})."
        )
    try:
        ipaddress.ip_address(name)
        addresses = [name]  # an address already; a short form such as 127.1 is not one, and is resolved
    except ValueError:
        try:
            infos = socket.getaddrinfo(name, port or 443, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            raise NameNotFound(f"{plain} could not be resolved: {exc}") from exc
        addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if not addresses:
        raise NameNotFound(f"{plain} could not be resolved: no address")
    if not allowed:
        for address in addresses:
            if not is_public(address):
                where = "is" if address == name else f"resolves to {address},"
                raise AddressRefused(
                    f"{plain} {where} an address inside this machine or its network. Only the owner can allow "
                    f"such a host ({env})."
                )
    return addresses


def check_url(url: str, env: str = ALLOW_ENV) -> None:
    """Raise `AddressRefused` when `url` is not an http(s) address on the public internet."""
    try:
        parts = urlsplit(url or "")
        host, port = parts.hostname, parts.port
    except ValueError as exc:
        raise AddressRefused(f"{url!r} is not an http(s) URL.") from exc
    if parts.scheme not in ("http", "https") or not host:
        raise AddressRefused(f"{url!r} is not an http(s) URL.")
    resolve_public(host, port or (443 if parts.scheme == "https" else 80), env)


# --------------------------------------------------------------------------- requests


def _guarded_pools(env: str) -> dict:
    """urllib3 pools whose connections go to an address this module resolved and checked."""

    class _Pinned(urllib3.connection.HTTPConnection):
        def _new_conn(self) -> socket.socket:
            name = self._dns_host
            failure: Exception | None = None
            try:
                for address in resolve_public(name, self.port, env):
                    self._dns_host = address
                    try:
                        return super()._new_conn()
                    except (urllib3.exceptions.HTTPError, OSError) as exc:
                        failure = exc
            finally:
                self._dns_host = name  # the certificate and the Host header go by the name
            raise failure  # type: ignore[misc]  -- resolve_public never answers an empty list

    class _PinnedTLS(_Pinned, urllib3.connection.HTTPSConnection):
        pass

    class _Http(urllib3.HTTPConnectionPool):
        ConnectionCls = _Pinned

    class _Https(urllib3.HTTPSConnectionPool):
        ConnectionCls = _PinnedTLS

    return {"http": _Http, "https": _Https}


class _GuardedAdapter(HTTPAdapter):
    def __init__(self, env: str) -> None:
        self._env = env
        super().__init__()

    def init_poolmanager(self, *args, **kwargs) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = _guarded_pools(self._env)

    def send(self, request, *args, **kwargs):
        # requests calls this once per hop, so a redirect is looked at as well, also when a proxy from the
        # environment makes the connection and the pinned pools above are not the ones in use.
        check_url(request.url, self._env)
        return super().send(request, *args, **kwargs)


def session(env: str = ALLOW_ENV) -> requests.Session:
    """A `requests.Session` that opens only public addresses, on every hop. Raises `AddressRefused`."""
    s = requests.Session()
    s.mount("http://", _GuardedAdapter(env))
    s.mount("https://", _GuardedAdapter(env))
    return s


# --------------------------------------------------------------------------- a proxy for other programs


class GuardedProxy:
    """A forward proxy on loopback that connects only to public addresses. Use as a context manager.

    `url` is what the program is given, `refused` the hosts it was not let through to. It speaks what
    Chromium and ffmpeg speak to a proxy: CONNECT for https and websockets, and a request with a whole
    address for plain http, which is answered on a connection of its own."""

    def __init__(self, env: str = ALLOW_ENV) -> None:
        self._env = env
        self._open: set[socket.socket] = set()
        self._lock = threading.Lock()
        self._closed = False
        self.refused: list[str] = []
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._server.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> GuardedProxy:
        threading.Thread(target=self._accept, name="guarded-proxy", daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        with self._lock:
            self._closed = True
            waiting = [self._server, *self._open]
            self._open.clear()
        for s in waiting:
            with contextlib.suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                s.close()

    def _keep(self, s: socket.socket) -> bool:
        with self._lock:
            if not self._closed:
                self._open.add(s)
                return True
        s.close()
        return False

    def _drop(self, s: socket.socket | None) -> None:
        if s is None:
            return
        with self._lock:
            self._open.discard(s)
        with contextlib.suppress(OSError):
            s.close()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._server.accept()
            except OSError:  # closed
                return
            if self._keep(client):
                threading.Thread(target=self._serve, args=(client,), name="guarded-proxy-conn", daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        upstream = None
        try:
            client.settimeout(_CONNECT_S)
            head, rest = _read_head(client)
            if not head:
                return
            first, *lines = head.decode("latin-1").split("\r\n")
            method, target, version = first.split(" ", 2)
            if method == "CONNECT":
                parts = urlsplit("//" + target)
            else:
                parts = urlsplit(target)
                if parts.scheme != "http":
                    _answer(client, 400, "Bad Request")
                    return
            host, port = parts.hostname or "", parts.port or (443 if method == "CONNECT" else 80)
            try:
                upstream = self._connect(host, port)
            except AddressRefused:
                self.refused.append(host)
                _answer(client, 403, "Forbidden")
                return
            except OSError:
                _answer(client, 502, "Bad Gateway")
                return
            if not self._keep(upstream):
                return
            if method == "CONNECT":
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                if rest:
                    upstream.sendall(rest)
            else:
                # One request per connection: the program's next request may be for another host, and that
                # one has to pass the check on its own.
                path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
                hop = ("connection:", "proxy-", "keep-alive:")
                kept = [ln for ln in lines if ln and not ln.lower().startswith(hop)]
                out = "\r\n".join([f"{method} {path} {version}", *kept, "Connection: close", "", ""])
                upstream.sendall(out.encode("latin-1") + rest)
            _relay(client, upstream)
        except (OSError, ValueError):
            pass  # a client that left, or a request that was not one
        finally:
            self._drop(upstream)
            self._drop(client)

    def _connect(self, host: str, port: int) -> socket.socket:
        failure: OSError | None = None
        for address in resolve_public(host, port, self._env):
            try:
                return socket.create_connection((address, port), timeout=_CONNECT_S)
            except OSError as exc:
                failure = exc
        raise failure or OSError("no address")


def _read_head(s: socket.socket) -> tuple[bytes, bytes]:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = s.recv(8192)
        if not chunk or len(data) > _HEAD_BYTES:
            return b"", b""
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    return head, rest


def _answer(s: socket.socket, status: int, words: str) -> None:
    s.sendall(f"HTTP/1.1 {status} {words}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode("latin-1"))


def _relay(a: socket.socket, b: socket.socket) -> None:
    """Copy both ways until one side is done or nothing moves for `_IDLE_S`. Each socket keeps its timeout,
    so a side that stops reading ends the pair and does not hold a thread for good."""
    a.settimeout(_IDLE_S)
    b.settimeout(_IDLE_S)
    while True:
        ready, _, _ = select.select([a, b], [], [], _IDLE_S)
        if not ready:
            return
        for s in ready:
            data = s.recv(65536)
            if not data:
                return
            (b if s is a else a).sendall(data)


# --------------------------------------------------------------------------- Chromium


def chromium_launch(proxy: GuardedProxy) -> dict:
    """What `chromium.launch` needs so that everything a page asks for goes through `proxy`.

    `<-loopback>` takes away Chromium's rule that localhost never uses a proxy. The resolver rule makes a
    connection that would go around the proxy fail, since Chromium then finds no name at all."""
    return {
        "proxy": {"server": proxy.url, "bypass": "<-loopback>"},
        "args": ["--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"],
    }


#: For a Chromium that does NOT run through `GuardedProxy`: the metadata address is never connected to when
#: a page, a redirect or a script names it as an address. Chromium applies the rule to every hop.
NO_METADATA = "--host-resolver-rules=" + " , ".join(
    f"MAP {host} ~NOTFOUND" for host in ("169.254.169.254", "::ffff:a9fe:a9fe", "fe80::a9fe:a9fe", "fd00:ec2::254")
)

#: WebRTC is the one thing in a page that opens UDP by itself, past any proxy. Reading needs none of it.
NO_WEBRTC = "for (const k of ['RTCPeerConnection', 'webkitRTCPeerConnection']) { try { delete window[k]; } catch {} }"
