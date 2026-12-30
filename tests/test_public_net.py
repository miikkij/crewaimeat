"""An agent's fetch stays on the public internet (crewaimeat.public_net) in every tool that opens an
address a model, a search or a web page chose.

`localhost` stands for the site an agent was sent to: the owner allowed it by name, the way the real
exception works. `127.0.0.1` on another port stands for a device in the home network: nobody allowed it,
and each test asserts on what that server RECEIVED, not only on what the tool said. The browser tests
drive a real Chromium.
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import socket
import subprocess
import sys
import threading
import time

import pytest
import requests

from crewaimeat import article_extract as ax
from crewaimeat import file_fetch as ff
from crewaimeat import public_net as pn
from crewaimeat import stream_record as sr
from crewaimeat.browser_tool import BrowserAction

pytestmark = [pytest.mark.loopback]

ARTICLE = "<p>" + "The council approved the new bridge on Monday after a long debate. " * 12 + "</p>"


class Site:
    """One loopback server that remembers every request it received."""

    def __init__(self) -> None:
        self.hits: list[str] = []
        self.pages: dict[str, tuple[int, dict, str]] = {}
        site = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                site.hits.append(self.path)
                code, headers, body = site.pages.get(self.path, (200, {}, "secret of a device"))
                self.send_response(code)
                for k, v in ({"Content-Type": "text/html; charset=utf-8"} | headers).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body.encode())))
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def site(monkeypatch):
    s = Site()
    monkeypatch.setenv("FILE_FETCH_ALLOW_HOSTS", "localhost")
    monkeypatch.setenv("STREAM_RECORD_ALLOW_HOSTS", "localhost")
    for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    s.base = f"http://localhost:{s.port}"
    yield s
    s.server.shutdown()


@pytest.fixture
def device():
    s = Site()
    s.base = f"http://127.0.0.1:{s.port}"
    yield s
    s.server.shutdown()


# ── which address is public ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "0.0.0.0",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "169.254.169.254",
        "192.0.0.8",
        "198.18.0.1",
        "224.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "fe80::1%eth0",
        "fc00::1",
        "fec0::1",
        "ff0e::1",
        "::ffff:127.0.0.1",
        "::ffff:192.168.1.1",
        "::127.0.0.1",
        "2002:c0a8:101::1",
        "64:ff9b::192.168.1.1",
        "64:ff9b:1::1",
        "2001::1",
    ],
)
def test_an_address_inside_the_computer_or_its_network_is_not_public(address):
    assert not pn.is_public(address)


@pytest.mark.parametrize(
    "address", ["8.8.8.8", "2606:4700:4700::1111", "::ffff:8.8.8.8", "64:ff9b::8.8.8.8", "2002:808:808::1"]
)
def test_an_address_on_the_internet_is_public(address):
    assert pn.is_public(address)


def _answers(monkeypatch, *rounds):
    """getaddrinfo answers the first list on the first question, the next on the next, and stays there."""
    asked: list[str] = []

    def answer(host, port, *a, **k):
        asked.append(host)
        now = rounds[min(len(asked), len(rounds)) - 1]
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, 1, 6, "", (ip, port)) for ip in now]

    monkeypatch.setattr(socket, "getaddrinfo", answer)
    return asked


@pytest.mark.parametrize("name", ["localhost", "LOCALHOST.", "x.localhost", "printer.local", "nas.lan", "a.internal"])
def test_a_name_of_the_computer_or_its_network_is_refused_before_it_is_resolved(monkeypatch, name):
    monkeypatch.delenv("FILE_FETCH_ALLOW_HOSTS", raising=False)
    asked = _answers(monkeypatch, ["8.8.8.8"])
    with pytest.raises(pn.AddressRefused, match="this machine or its network"):
        pn.check_url(f"http://{name}/")
    assert asked == []


def test_one_private_answer_among_public_ones_refuses_the_name(monkeypatch):
    _answers(monkeypatch, ["8.8.8.8", "192.168.1.1"])
    with pytest.raises(pn.AddressRefused, match="192.168.1.1"):
        pn.check_url("https://mixed.example/")


@pytest.mark.parametrize("url", ["file:///C:/Windows/win.ini", "ftp://example.org/", "http://", "javascript:1", ""])
def test_only_http_addresses_are_opened(url):
    with pytest.raises(pn.AddressRefused, match="not an http"):
        pn.check_url(url)


# ── requests ────────────────────────────────────────────────────────────────────────────────────


def test_a_name_that_changes_its_answer_after_the_look_is_refused_at_the_connection(monkeypatch, device):
    monkeypatch.delenv("FILE_FETCH_ALLOW_HOSTS", raising=False)
    asked = _answers(monkeypatch, ["8.8.8.8"], ["127.0.0.1"])
    with pn.session() as s, pytest.raises(pn.AddressRefused, match="127.0.0.1"):
        s.get(f"http://rebind.example:{device.port}/", timeout=5)
    assert len(asked) == 2 and device.hits == []


def test_a_big_file_from_a_name_that_changes_its_answer_is_refused(monkeypatch, device):
    monkeypatch.delenv("FILE_FETCH_ALLOW_HOSTS", raising=False)
    _answers(monkeypatch, ["8.8.8.8"], ["8.8.8.8"], ["127.0.0.1"])
    with pytest.raises(ff.FetchError, match="127.0.0.1"):
        ff.fetch("feeder", f"https://rebind.example:{device.port}/x", {"format": "lines", "regex": "."})
    assert device.hits == []


def test_every_redirect_hop_is_checked(site, device):
    site.pages["/go"] = (302, {"Location": "/on"}, "")
    site.pages["/on"] = (302, {"Location": device.base + "/admin"}, "")
    with pn.session() as s, pytest.raises(pn.AddressRefused):
        s.get(site.base + "/go", timeout=5)
    assert site.hits == ["/go", "/on"] and device.hits == []


def test_a_host_the_owner_allowed_is_opened_by_its_name(site):
    seen = {}
    site.pages["/ok"] = (200, {}, "fine")
    with pn.session() as s:
        r = s.get(site.base + "/ok", timeout=10)
        seen["host"] = r.request.url
    assert r.text == "fine" and "localhost" in seen["host"]


# ── the article worker ──────────────────────────────────────────────────────────────────────────


def _worker(url: str) -> dict:
    r = subprocess.run(
        [sys.executable, "-m", "crewaimeat._extract_worker", "--url", url],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    return json.loads(r.stdout)


def test_the_worker_reads_an_article_and_not_a_device(site, device, monkeypatch):
    from crewaimeat import _extract_worker as w

    site.pages["/news"] = (200, {}, f"<html><body><article><h1>Bridge</h1>{ARTICLE}</article></body></html>")
    site.pages["/go"] = (302, {"Location": device.base + "/admin"}, "")
    assert "new bridge" in w.fetch_html(site.base + "/news")
    for url in (site.base + "/go", device.base + "/admin"):
        with pytest.raises(pn.AddressRefused):
            w.fetch_html(url)
    assert device.hits == []


def test_the_worker_keeps_a_page_s_own_letters(site):
    from crewaimeat import _extract_worker as w

    site.pages["/fi"] = (200, {}, "<html><body><p>" + "Yöjäätelö sulaa hämärässä. " * 5 + "</p></body></html>")
    assert "Yöjäätelö" in w.fetch_html(site.base + "/fi")


@pytest.mark.local_process
def test_the_worker_process_says_why_it_gave_nothing(device, monkeypatch):
    monkeypatch.delenv("FILE_FETCH_ALLOW_HOSTS", raising=False)
    out = _worker(device.base + "/admin")
    assert out["text"] == "" and "inside this machine or its network" in out["error"]
    assert device.hits == []


def test_the_tool_tells_the_agent_that_the_address_is_not_opened(monkeypatch):
    monkeypatch.delenv("FILE_FETCH_ALLOW_HOSTS", raising=False)
    monkeypatch.setattr(ax, "_isolated_extract", lambda *a, **k: pytest.fail("nothing is to be fetched"))
    monkeypatch.setattr(ax, "_playwright_text", lambda url: pytest.fail("nothing is to be rendered"))
    said = ax.fetch_article_text.func(json.dumps(["http://192.168.1.1/admin"]))
    assert "not opened" in said and "192.168.1.1" in said


# ── the article's browser render ────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def chromium():
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            p.chromium.launch(headless=True).close()
    except Exception as exc:  # noqa: BLE001 — any failure to start one means the same thing here
        pytest.skip(f"no Chromium to run the browser tests with: {str(exc).splitlines()[0]}")


@pytest.fixture
def rendered(monkeypatch):
    """`_playwright_text`, with the rendered HTML itself as the answer."""
    monkeypatch.setattr(ax, "_isolated_extract", lambda args, stdin_text=None, timeout=0: stdin_text or "")
    return ax._playwright_text


@pytest.mark.browser
def test_a_rendered_page_does_not_reach_a_device_for_its_parts(site, device, chromium, rendered):
    d = device.base
    site.pages["/page"] = (
        200,
        {},
        f"""<title>t</title><p id=out>waiting</p><img src="{d}/img"><script src="{d}/script"></script>
        <link rel=stylesheet href="{d}/css"><iframe src="{d}/frame"></iframe><script>
        fetch('{d}/fetch', {{mode: 'no-cors'}}).catch(() => {{}});
        fetch('/hop', {{mode: 'no-cors'}}).catch(() => {{}});
        try {{ new WebSocket('ws://127.0.0.1:{device.port}/ws'); }} catch (e) {{}}
        new Worker(URL.createObjectURL(new Blob(["fetch('{d}/worker', {{mode: 'no-cors'}})"])));
        fetch('/data').then(r => r.text()).then(t => {{ document.getElementById('out').textContent = t; }});
        </script>""",
    )
    site.pages["/hop"] = (302, {"Location": d + "/hopped"}, "")
    site.pages["/data"] = (200, {}, "the page's own data")
    html = rendered(site.base + "/page")
    assert "the page's own data" in html  # the page itself still renders with its own requests
    time.sleep(0.2)
    assert "/hop" in site.hits and device.hits == []


@pytest.mark.browser
def test_a_page_that_moves_to_a_device_is_stopped(site, device, chromium, rendered):
    site.pages["/go"] = (302, {"Location": device.base + "/redirected"}, "")
    site.pages["/js"] = (200, {}, f"<p>x</p><script>location.href = '{device.base}/navigated'</script>")
    for path in ("/go", "/js"):
        assert "secret of a device" not in rendered(site.base + path)
    assert device.hits == []


# ── the concierge's fetch and the pictures it attaches ──────────────────────────────────────────


@pytest.fixture(scope="module")
def concierge():
    spec = importlib.util.spec_from_file_location("concierge_for_public_net", "crews/concierge_crew.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_concierge_follows_no_redirect_into_the_network(site, device, concierge):
    site.pages["/form.pdf"] = (200, {"Content-Type": "application/pdf"}, "%PDF")
    site.pages["/moved.pdf"] = (302, {"Location": "/form.pdf"}, "")
    site.pages["/go"] = (302, {"Location": device.base + "/admin"}, "")
    assert concierge._fetch_url_bytes(site.base + "/moved.pdf") == (b"%PDF", "application/pdf", "moved.pdf")
    assert concierge._fetch_url_bytes(site.base + "/go") is None
    assert device.hits == []


def test_the_concierge_connects_to_the_address_it_checked(monkeypatch, device, concierge):
    monkeypatch.delenv("FILE_FETCH_ALLOW_HOSTS", raising=False)
    _answers(monkeypatch, ["8.8.8.8"], ["8.8.8.8"], ["127.0.0.1"])
    assert concierge._fetch_url_bytes(f"http://rebind.example:{device.port}/x") is None
    assert device.hits == []


def test_the_concierge_still_reads_its_own_node_on_loopback(monkeypatch, device, concierge):
    """A place that runs its node on the same computer: the crew built this address itself."""
    monkeypatch.delenv("FILE_FETCH_ALLOW_HOSTS", raising=False)
    device.pages["/k.png"] = (200, {"Content-Type": "image/png"}, "png")
    assert concierge._download(device.base + "/k.png") == (b"png", "image/png", "k.png")


def test_a_picture_from_a_search_is_not_fetched_from_the_network(site, device):
    from crewaimeat import image_contract

    picture = (200, {"Content-Type": "image/png"}, "x" * 6000)
    site.pages["/a.png"] = device.pages["/a.png"] = picture
    site.pages["/go.png"] = (302, {"Location": device.base + "/a.png"}, "")
    assert image_contract._download_image(site.base + "/a.png") == (b"x" * 6000, "image/png")
    assert image_contract._download_image(site.base + "/go.png") is None
    assert image_contract._download_image(device.base + "/a.png") is None
    assert device.hits == []


# ── the tester's browser ────────────────────────────────────────────────────────────────────────


@pytest.fixture
def tester(tmp_path):
    from crewaimeat.browser_tool import PlaywrightBrowserTool

    return PlaywrightBrowserTool(storage_dir=str(tmp_path))


class NoPage:
    def goto(self, *_a, **_k):
        pytest.fail("nothing is to be opened")


@pytest.fixture
def rented(monkeypatch):
    monkeypatch.setenv("CREW_DEFINITIONS_ONLY", "true")


@pytest.fixture
def not_rented(monkeypatch):
    monkeypatch.delenv("CREW_DEFINITIONS_ONLY", raising=False)
    monkeypatch.delenv("FILE_FETCH_ALLOW_HOSTS", raising=False)


def _opens(tester, url: str) -> str:
    return tester._do(NoPage(), BrowserAction(action="navigate", url=url))


@pytest.mark.parametrize("listed", [(), ("192.168.1.1", "localhost")])
@pytest.mark.parametrize("url", ["http://192.168.1.1/admin", "http://localhost:3000/"])
def test_a_rented_computer_s_browser_refuses_the_network_with_and_without_a_list(
    monkeypatch, rented, tester, url, listed
):
    monkeypatch.delenv("FILE_FETCH_ALLOW_HOSTS", raising=False)
    tester.allowed_domains = listed
    for action in ("navigate", "get_content"):
        said = tester._do(NoPage(), BrowserAction(action=action, url=url))
        assert said.startswith(f"✗ {action} refused") and "this machine or its network" in said


def test_a_rented_computer_s_browser_still_obeys_its_list(rented, tester):
    tester.allowed_domains = ("example.org",)
    assert "not in allowed domains" in _opens(tester, "http://8.8.8.8/")


@pytest.mark.parametrize("mode", ["", "true"])
@pytest.mark.parametrize("listed", [(), ("169.254.169.254", "fd00:ec2::254", "::ffff:169.254.169.254", "meta.example")])
@pytest.mark.parametrize("host", ["169.254.169.254", "[fd00:ec2::254]", "[::ffff:169.254.169.254]", "meta.example"])
def test_the_metadata_address_is_refused_on_every_computer(monkeypatch, tester, mode, listed, host):
    monkeypatch.setenv("CREW_DEFINITIONS_ONLY", mode)
    monkeypatch.delenv("FILE_FETCH_ALLOW_HOSTS", raising=False)
    _answers(monkeypatch, ["169.254.169.254"])
    tester.allowed_domains = listed
    assert _opens(tester, f"http://{host}/latest/meta-data/").startswith("✗ navigate refused")


@pytest.mark.parametrize("address", ["127.0.0.1", "192.168.1.1", "169.254.1.1", "8.8.8.8", "::1"])
def test_no_other_address_is_taken_for_the_metadata_address(address):
    assert not pn.is_metadata(address)


@pytest.mark.browser
def test_without_the_setting_the_browser_opens_localhost_and_the_network_as_before(
    site, device, chromium, tester, not_rented
):
    site.pages["/app"] = (200, {}, f"<p>my own app</p><img src='{device.base}/img'>")
    site.pages["/go"] = (302, {"Location": device.base + "/admin"}, "")
    said = tester._run(
        [
            {"action": "get_content", "url": site.base + "/app"},
            {"action": "wait", "timeout_ms": 300},
            {"action": "get_content", "url": site.base + "/go"},
        ]
    )
    assert "my own app" in said and "secret of a device" in said and "not reached" not in said
    assert {"/img", "/admin"} <= set(device.hits)


@pytest.mark.browser
def test_without_the_setting_a_redirect_to_the_metadata_address_does_not_connect(site, chromium, tester, not_rented):
    site.pages["/go"] = (302, {"Location": "http://169.254.169.254/latest/meta-data/"}, "")
    # Chromium's own words for a name it could not find: no connection was tried.
    assert "ERR_NAME_NOT_RESOLVED" in tester._run([{"action": "navigate", "url": site.base + "/go"}])


@pytest.mark.browser
def test_a_page_s_own_requests_to_the_metadata_address_do_not_connect(site, chromium):
    from playwright.sync_api import sync_playwright

    hosts = ("169.254.169.254", "2852039166", "[::ffff:169.254.169.254]", "[fd00:ec2::254]")
    pictures = "".join(f"<img src='http://{h}/{i}'>" for i, h in enumerate(hosts))
    site.pages["/page"] = (200, {}, f"{pictures}<iframe src='http://169.254.169.254/frame'></iframe>")
    failed: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=[pn.NO_METADATA])
        page = browser.new_page()
        page.on("requestfailed", lambda r: failed.append(r.failure or ""))
        page.goto(site.base + "/page")
        page.wait_for_timeout(300)
        browser.close()
    assert failed == ["net::ERR_NAME_NOT_RESOLVED"] * 5


@pytest.mark.browser
@pytest.mark.parametrize("action", ["get_content", "screenshot"])
def test_a_page_that_the_metadata_address_answered_by_a_name_is_withheld(
    monkeypatch, site, chromium, tester, not_rented, tmp_path, action
):
    """The name is public in the look and points to the metadata address when the browser asks."""
    site.pages["/creds"] = (200, {}, "<p>AccessKeyId</p>")
    monkeypatch.setattr(pn, "names_metadata", lambda url: False)
    monkeypatch.setattr(pn, "is_metadata", lambda address: address in ("127.0.0.1", "::1"))
    said = tester._run([{"action": "navigate", "url": site.base + "/creds"}, {"action": action}])
    assert "AccessKeyId" not in said and f"✗ {action} refused" in said
    assert not list(tmp_path.rglob("*.png"))


@pytest.mark.browser
@pytest.mark.parametrize("listed", [(), ("localhost",)])
def test_a_rented_computer_s_browser_reaches_no_device_from_a_page(site, device, chromium, tester, rented, listed):
    tester.allowed_domains = listed
    d = device.base
    site.pages["/page"] = (
        200,
        {},
        f"<p id=out>waiting</p><img src='{d}/img'><script>fetch('{d}/fetch', {{mode: 'no-cors'}}).catch(() => {{}});"
        "</script><script src='/data.js'></script>",
    )
    # A script that blocks the page: navigate waits for it, however long a connection takes. Where localhost
    # answers ::1 first, Windows needs 2 s to try the address that nobody listens on.
    own = 'document.getElementById("out").textContent = "the page\'s own data";'
    site.pages["/data.js"] = (200, {"Content-Type": "text/javascript"}, own)
    site.pages["/go"] = (302, {"Location": d + "/redirected"}, "")
    said = tester._run(
        [
            {"action": "navigate", "url": site.base + "/page"},
            {"action": "wait", "timeout_ms": 500},
            {"action": "get_content"},
            {"action": "get_content", "url": site.base + "/go"},
        ]
    )
    assert "the page's own data" in said
    assert "secret of a device" not in said
    assert device.hits == []
    assert "127.0.0.1" in said, "the report says which host was not reached"


@pytest.mark.browser
def test_a_host_the_owner_listed_opens_also_in_their_own_network(device, chromium, tester, not_rented):
    tester.allowed_domains = ("127.0.0.1",)
    said = tester._run([{"action": "get_content", "url": device.base + "/app"}])
    assert "secret of a device" in said and device.hits[0] == "/app"
    assert "refused" in tester._run([{"action": "navigate", "url": "http://elsewhere.example/"}])


# ── the proxy itself ────────────────────────────────────────────────────────────────────────────


def _through(proxy: pn.GuardedProxy, raw: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=10) as s:
        s.sendall(raw)
        s.settimeout(10)
        got = b""
        while chunk := s.recv(65536):
            got += chunk
        return got


def test_the_proxy_refuses_a_tunnel_into_the_network_and_says_which(site, device):
    with pn.GuardedProxy() as proxy:
        said = _through(proxy, f"CONNECT 127.0.0.1:{device.port} HTTP/1.1\r\n\r\n".encode())
        assert said.startswith(b"HTTP/1.1 403")
        assert _through(proxy, b"GET file:///etc/passwd HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 400")
        assert proxy.refused == ["127.0.0.1"] and device.hits == []


def test_a_second_request_on_the_same_connection_does_not_pass_unchecked(site, device):
    site.pages["/a"] = (200, {}, "A")
    one = f"GET {site.base}/a HTTP/1.1\r\nHost: localhost\r\nConnection: keep-alive\r\n\r\n"
    two = f"GET {device.base}/b HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
    with pn.GuardedProxy() as proxy:
        _through(proxy, (one + two).encode())
    assert "/a" in site.hits and device.hits == []


def test_the_proxy_is_gone_after_its_block(site):
    with pn.GuardedProxy() as proxy:
        port = proxy.port
        assert requests.get(site.base + "/x", proxies={"http": proxy.url}, timeout=10).status_code == 200
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=2)


# ── a stream's playlist ─────────────────────────────────────────────────────────────────────────


def test_a_playlist_does_not_lead_the_recorder_into_the_network(site, device):
    site.pages["/moved.m3u8"] = (302, {"Location": device.base + "/live.m3u8"}, "")
    site.pages["/master.m3u8"] = (
        200,
        {},
        f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=640x360\n{device.base}/v.m3u8\n",
    )
    for path in ("/moved.m3u8", "/master.m3u8"):
        with pytest.raises(sr.RecordError) as e:
            sr.look_at_stream(site.base + path, 360)
        assert e.value.code == "STREAM_UNREACHABLE" and not e.value.retry
    assert device.hits == []


@pytest.mark.ffmpeg
def test_ffmpeg_does_not_fetch_a_segment_from_the_network(site, device, tmp_path):
    import shutil

    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg on this computer")
    site.pages["/list.m3u8"] = (
        200,
        {"Content-Type": "application/vnd.apple.mpegurl"},
        f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\n{device.base}/seg.ts\n#EXTINF:2,\n/hop.ts\n#EXT-X-ENDLIST\n",
    )
    site.pages["/hop.ts"] = (302, {"Location": device.base + "/hopped.ts"}, "")
    seen = {"program": None, "live": False, "picked": None}
    cmd = sr._capture_cmd(shutil.which("ffmpeg"), site.base + "/list.m3u8", 2.0, tmp_path / "p.ts", seen, "", "")
    with pn.GuardedProxy("STREAM_RECORD_ALLOW_HOSTS") as proxy:
        sr._capture_once(cmd, tmp_path / "log", 2.0, None, proxy=proxy.url)
    assert "/list.m3u8" in site.hits and device.hits == []
