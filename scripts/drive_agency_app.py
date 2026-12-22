r"""Click through the BUILT aimeat-agency.exe as a person does, against a throwaway LOCAL node.

    uv run python scripts/drive_agency_app.py --node http://localhost:40261 --owner teemu --token-file T --out DIR

Prints each step with its time and what the page says at that moment, and saves a picture of each. Exits 1
when the connection does not finish, or when a spinner was redrawn while its step went on.

THE TEST COPY runs beside the person's own open app and touches nothing of it:

  1. Build with an identifier of its own (its WebView keeps its files under that name). PowerShell, with
     mingw first on PATH on a computer without MSVC; `resources/{runtime-src,node,connector}` need one file
     each for the build:
         $env:TAURI_CONFIG = '{"identifier":"io.aimeat.agency.test"}'
         cargo build --release --locked --features tauri/custom-protocol
  2. Lay it out as the installer does: aimeat-agency.exe, uv.exe and resources/{runtime-src,node,connector}
     in one folder (`release-agency.yml` says what goes into each).
  3. Start it with LOCALAPPDATA (its runtime), AIMEAT_AGENCY_PORT (not 8753), AIMEAT_AGENCY_NO_BROWSER=1 and
     WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--remote-debugging-port=9333 in its environment.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

import requests

# Counts the spinners the page makes. One per step is right; one per second is the jerk of 2.2.0.
_COUNT = """() => { window.__spins = 0; new MutationObserver(ms => ms.forEach(m => m.addedNodes.forEach(n => {
  if (n.nodeType === 1 && (n.matches('.spin') || n.querySelector('.spin'))) window.__spins++; })))
  .observe(document.body, {subtree: true, childList: true}); }"""
_ROWS = "() => [...document.querySelectorAll('.job li')].map(l => [l.className, l.innerText.replace(/\\s+/g, ' ')])"


def main() -> int:
    a = argparse.ArgumentParser()
    a.add_argument("--node", required=True)
    a.add_argument("--owner", required=True)
    a.add_argument("--token-file", required=True, help="the owner's bearer token on that local node")
    a.add_argument("--out", required=True)
    a.add_argument("--lang", default="fi")
    a.add_argument("--cdp", default="http://127.0.0.1:9333")
    o = a.parse_args()
    if not re.match(r"https?://(localhost|127\.0\.0\.1)[:/]", o.node + "/"):
        raise SystemExit("a local node only: this approves an agent record in the owner's name")
    out = Path(o.out)
    out.mkdir(parents=True, exist_ok=True)
    token = Path(o.token_file).read_text(encoding="utf-8").strip().removeprefix("Bearer ")
    t0 = time.monotonic()

    def say(*what) -> None:
        print(f"{time.monotonic() - t0:6.1f} s ", *what, flush=True)

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        for _ in range(60):
            try:
                browser = p.chromium.connect_over_cdp(o.cdp)
                break
            except Exception:  # noqa: BLE001 — the window is not up yet
                time.sleep(1)
        else:
            raise SystemExit(f"no window answers at {o.cdp}")
        page = browser.contexts[0].pages[0]
        if "127.0.0.1" not in page.url:
            page.select_option("#lang", o.lang)
            page.click("#begin")
            say("pressed Begin")
        page.wait_for_selector("#cOwner, #cBox .job li", timeout=900_000)
        say("the app is open")
        page.evaluate(_COUNT)
        if page.query_selector("#cOwner"):  # else a connection started earlier goes on
            page.click("details summary")
            page.fill("#cUrl", o.node)
            page.fill("#cOwner", o.owner)
            page.click("#cGo")
            say("pressed Connect")
            page.wait_for_selector("#cBox .job li", timeout=20_000)
        seen, approved, active, shots, failed = "", False, set(), 0, ""
        while True:
            rows = page.evaluate(_ROWS)
            now = [text for state, text in rows if state == "active"]
            active.update(re.sub(r"\s?\d+ s\b.*", "", x) for x in now)
            key = re.sub(r"\d+ s\b", "", " ".join(now))
            if key != seen:
                seen, shots = key, shots + 1
                say(*now)
                page.screenshot(path=str(out / f"connect-{shots}.png"))
            again = page.query_selector("[data-open]")
            if again and not approved:
                code = (again.get_attribute("data-open") or "").split("code=")[1]
                r = requests.post(
                    f"{o.node}/v1/agents/verify",
                    json={"user_code": code, "action": "approve", "owner_token": token},
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=20,
                )
                say(f"approved in the owner's name: HTTP {r.status_code}")
                approved = True
            err = page.query_selector("#cBox p.err")
            failed = err.inner_text().strip() if err else ""
            if failed or not page.query_selector("#cBox .job"):
                break
            time.sleep(0.4)
        spins = page.evaluate("window.__spins")
        page.wait_for_timeout(1500)
        page.screenshot(path=str(out / "end.png"))
        say("FAILED: " + failed if failed else "connected; the page now: " + page.inner_text("#main")[:160])
        say(f"spinners made: {spins}, steps that turned: {len(active)}")
        return 1 if failed or spins > len(active) + 2 else 0  # +2: a step too short to see, the next page's own


if __name__ == "__main__":
    sys.exit(main())
