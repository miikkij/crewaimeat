"""Integration: postman's mail on a machine with no SMTP reaches the owner's mailbox through the node.

suositus 11, osa D, the owner's decision of 2026-12-21: with no SMTP settings in .env (a hosted place),
`mail_contract.send_mail` mails the owner with aimeat_notify, email true. This runs it against a REAL
node, through a REAL serve daemon, with the NODE's mail pointed at a small SMTP receiver in this test:
the owner proves an address with the code the node mails, and postman's mail then lands in that
mailbox, addressed to the proven address. The machine's own SMTP settings are not used: crewaimeat
sees none of them.

Skips without an aimeat-protocol checkout (AIMEAT_PROTOCOL_DIR, else ../aimeat-protocol, `pnpm install`
done): a fleet machine's test, not CI's.
"""

from __future__ import annotations

import email
import os
import re
import socketserver
import threading
import time
from email import policy
from pathlib import Path

import pytest
import requests
from owner_login import register_owner
from test_concierge_followup_live import _start_node
from test_concierge_propose_live import _free_port, _kill, _token, connector_start
from test_concierge_propose_live import pytestmark as _live_marks

pytestmark = _live_marks

AGENT = "postman"  # mail_contract.AGENT: the notify is sent as this agent
OWNER_ADDRESS = "omistaja@example.test"
SMTP_VARS = ("AIMEAT_SMTP_HOST", "AIMEAT_SMTP_USER", "AIMEAT_SMTP_PASS", "AIMEAT_MAIL_TO", "AIMEAT_SMTP_PORT")


class Mailbox(socketserver.ThreadingTCPServer):
    """Just enough SMTP to take a message: no TLS, no login, every message kept."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, port: int):
        self.messages: list[email.message.EmailMessage] = []
        super().__init__(("127.0.0.1", port), _Session)


class _Session(socketserver.StreamRequestHandler):
    def _say(self, line: str) -> None:
        self.wfile.write((line + "\r\n").encode())

    def handle(self) -> None:
        self._say("220 test-mailbox")
        while True:
            line = self.rfile.readline()
            if not line:
                return
            verb = line.decode(errors="replace").strip().upper()
            if verb.startswith(("EHLO", "HELO")):
                self._say("250 test-mailbox")
            elif verb.startswith(("MAIL", "RCPT", "RSET", "NOOP")):
                self._say("250 OK")
            elif verb == "DATA":
                self._say("354 go on")
                raw = bytearray()
                while (chunk := self.rfile.readline()) not in (b".\r\n", b".\n", b""):
                    raw += chunk[1:] if chunk.startswith(b"..") else chunk
                self.server.messages.append(email.message_from_bytes(bytes(raw), policy=policy.default))
                self._say("250 kept")
            elif verb == "QUIT":
                self._say("221 bye")
                return
            else:
                self._say("250 OK")


def _text(msg) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    return part.get_content() if part is not None else ""


def _wait_for(box: Mailbox, n: int, timeout: float = 30) -> list:
    deadline = time.monotonic() + timeout
    while len(box.messages) < n and time.monotonic() < deadline:
        time.sleep(0.2)
    return box.messages


class Scene:
    base = ""
    home: Path | None = None
    box: Mailbox | None = None


@pytest.fixture(scope="module")
def scene(tmp_path_factory):
    s = Scene()
    tmp = tmp_path_factory.mktemp("mail-road-live")
    s.home = tmp / "home"
    (s.home / "tokens").mkdir(parents=True)
    s.box = Mailbox(_free_port())
    threading.Thread(target=s.box.serve_forever, daemon=True).start()
    port = _free_port()
    s.base = f"http://localhost:{port}"
    saved = {k: os.environ.get(k) for k in (*SMTP_VARS, "AIMEAT_SMTP_SECURE", "AIMEAT_HOME")}
    # The NODE's mail goes to the mailbox above; set only while the node starts, so crewaimeat sees none.
    os.environ.update(
        AIMEAT_SMTP_HOST="127.0.0.1", AIMEAT_SMTP_PORT=str(s.box.server_address[1]), AIMEAT_SMTP_SECURE="false"
    )
    for k in ("AIMEAT_SMTP_USER", "AIMEAT_SMTP_PASS", "AIMEAT_MAIL_TO"):
        os.environ.pop(k, None)
    try:
        node = _start_node(tmp, port, s.base)
    finally:
        for k in (*SMTP_VARS, "AIMEAT_SMTP_SECURE"):
            os.environ.pop(k, None)
    serve_pid = None
    try:
        owner, headers = register_owner(s.base, f"mrowner{int(time.time())}")
        r = requests.post(f"{s.base}/v1/ghii/email/verify", headers=headers, json={"email": OWNER_ADDRESS}, timeout=20)
        assert r.ok, r.text
        [code_mail] = _wait_for(s.box, 1)
        code = re.search(r"\b(\d{6})\b", _text(code_mail)).group(1)
        r = requests.post(f"{s.base}/v1/ghii/email/confirm", headers=headers, json={"code": code}, timeout=20)
        assert r.ok, r.text
        s.box.messages.clear()

        r = requests.post(
            f"{s.base}/v1/agents",
            headers=headers,
            json={
                "name": AGENT,
                "owner": owner,
                "capabilities": ["memory"],
                "scopes": ["memory:read", "notifications:send"],
            },
            timeout=20,
        )
        assert r.status_code == 201, r.text
        data = r.json()["data"]
        token = _token(s.base, data["agent"]["gaii"], data["private_key"], agent=True)
        (s.home / "tokens" / f"{AGENT}@{owner}.token").write_text(token, encoding="utf-8")
        cfg = s.home / "agents" / AGENT
        cfg.mkdir(parents=True)
        (cfg / "config.yaml").write_text(
            f"agent: {AGENT}\nowner: {owner}\nnode_url: {s.base}\nprimary: true\n", encoding="utf-8"
        )
        os.environ["AIMEAT_HOME"] = str(s.home)
        from aimeat_crewai.mcp_client import ensure_serve

        doc = ensure_serve(**connector_start(), env={**os.environ, "AIMEAT_HOME": str(s.home)}, start_timeout=120)
        serve_pid = doc.get("pid")
        yield s
    finally:
        _kill(serve_pid)
        if node.poll() is None:
            node.kill()
            node.wait(timeout=20)
        s.box.shutdown()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.fixture
def live(scene, monkeypatch):
    monkeypatch.setenv("AIMEAT_HOME", str(scene.home))
    for k in SMTP_VARS:
        monkeypatch.delenv(k, raising=False)
    from crewaimeat import aimeat_crew

    aimeat_crew._serve_reset()
    scene.box.messages.clear()
    return scene


def test_without_smtp_postman_s_mail_lands_in_the_owner_s_mailbox(live):
    from crewaimeat import mail_contract

    assert mail_contract.mail_road() == "notify"
    err = mail_contract.send_mail("Market scan 21.12.", "# Tulokset\n\nKolme uutta kilpailijaa.")
    [got] = _wait_for(live.box, 1)
    print("\nMEASURED", {"send_mail": err, "to": got["To"], "subject": got["Subject"], "text": _text(got)[:200]})

    assert err is None, err
    assert OWNER_ADDRESS in got["To"]
    assert "Market scan 21.12." in got["Subject"]
    assert "Kolme uutta kilpailijaa." in _text(got)


def test_a_named_recipient_is_refused_and_nothing_is_mailed(live):
    from crewaimeat import mail_contract

    err = mail_contract.send_mail("Muille", "Teksti", to="joku@example.test")
    time.sleep(2)
    assert err and "reaches only the owner" in err
    assert live.box.messages == []
