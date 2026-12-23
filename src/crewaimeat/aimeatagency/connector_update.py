"""The connector on this computer follows npm's newest, without a new version of this app.

The owner's rule (2026-09-18) is that the connector is always npm's latest, and the installer broke it by
design: the bundled copy is npm's newest ON THE DAY OF THE BUILD, so the 2.1.0 app ran 4.7.0 three days
later, when 4.9.0 was out. The bundled copy is now the START, and this keeps it current: once a day, and
from the Health page, it asks npm, installs a newer one into a folder of its own with the bundled npm,
runs it once to see that it starts, and switches over when no agent is working.

A SWITCH THAT DOES NOT CONNECT IS UNDONE. The computer must be online on its instance with the new
connector, or the previous one is taken back and that version is not tried again (`<version>.bad`).
Nothing is changed in the installed app's own folder.

The folder is short on purpose (`<LOCALAPPDATA>/aimeat-agency/engine/<version>`, given by the shell): the
connector's own tree is up to 193 characters deep and Windows stops at 260.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from crewaimeat.aimeatagency import computer, engine, jobs, link, node, paths, procs, store
from crewaimeat.connector_version import npm_latest, older

STEPS = ["look", "download", "try", "wait", "switch"]
EVERY_S = 24 * 3600
FIRST_AFTER_S = 120
_VER = re.compile(r"^\d+\.\d+\.\d+$")

_W = {
    "fi": {
        "npm": "npm-palvelu ei vastannut, joten uutta versiota ei voitu tarkistaa: {why}",
        "install": "Uuden version lataus ei onnistunut. Entinen on edelleen käytössä. {ref}",
        "back": "Versio {v} ei saanut yhteyttä, joten entinen otettiin takaisin käyttöön.",
    },
    "en": {
        "npm": "npm did not answer, so a newer version could not be looked for: {why}",
        "install": "The new version could not be downloaded. The previous one is still in use. {ref}",
        "back": "Version {v} did not connect, so the previous one was taken back into use.",
    },
}


def busy() -> bool:
    """An agent is working right now (the spawner's own status file)."""
    from crewaimeat import spawn_state

    snap = spawn_state.read_json(spawn_state.status_file()) or {}
    return bool(procs.spawner()) and int(snap.get("live_workers") or 0) > 0


def look() -> tuple[str | None, str | None]:
    """npm's newest version, written down for the Health page: (version, None) or (None, why)."""
    latest, why = npm_latest()
    if latest:
        paths.write_json(paths.state_dir() / "connector.json", {"latest": latest, "at": time.time()})
    return latest, why


def start(lang: str = "fi") -> jobs.Job:
    return jobs.start("connector", "connector", list(STEPS), lambda job: _update(job, lang), lang=lang)


def _update(job: jobs.Job, lang: str) -> dict:
    w = _W.get(lang, _W["en"])
    now = engine.connector_version()
    with job.step("look"):
        latest, why = look()
        if latest is None:
            raise jobs.StepFailed(w["npm"].format(why=why))
        job.note(now=now, latest=latest)
        root = engine.updates_dir()
        wanted = _VER.match(latest) and older(now, latest) and not (root / f"{latest}.bad").exists()
    if not engine.bundled() or not wanted:
        for s in STEPS[1:]:
            job.skip(s)
        return {"version": now, "changed": False}
    target = root / latest
    with job.step("download"):
        job.note(version=latest)
        if not (target / engine.READY).is_file():
            _install(latest, target, w)
    with job.step("try"):
        said = subprocess.run(
            [engine.node_exe(), str(engine.js_in(target)), "--version"],
            capture_output=True,
            text=True,
            timeout=600,  # in the background; on a busy computer its first word took minutes
            env=engine.child_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if latest not in (said.stdout or ""):
            raise RuntimeError(f"connector {latest} does not start: {(said.stderr or said.stdout)[-800:]}")
        (target / engine.READY).write_text(latest, encoding="utf-8")
    with job.step("wait"):
        while busy():
            job.note(busy=True)
            job.wait(5)
    with job.step("switch"):
        _switch(job, latest, w)
    _tidy(keep={latest, now or ""})
    return {"version": latest, "changed": True}


def _install(version: str, target: Path, w: dict) -> None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise RuntimeError("connector_update runs npm — never under pytest")
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    cache = target.parent / "npm-cache"
    npm = Path(engine.node_exe() or "").parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
    r = subprocess.run(
        [engine.node_exe(), str(npm), "install", "--prefix", str(target), f"aimeat@{version}"]
        + ["--no-fund", "--no-audit", "--cache", str(cache)],
        cwd=str(target),
        env=engine.child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1800,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    shutil.rmtree(cache, ignore_errors=True)
    if r.returncode != 0 or not engine.js_in(target).is_file():
        from crewaimeat.aimeatagency import problems

        shutil.rmtree(target, ignore_errors=True)
        ref = problems.note(RuntimeError((r.stderr or r.stdout)[-3000:]), "connector.install")
        raise jobs.StepFailed(w["install"].format(ref=f"[ref:{ref}]"))
    for pat in ("*.d.ts", "*.d.cts", "*.d.mts", "*.map"):  # Node never loads them; the installer drops them too
        for f in target.rglob(pat):
            f.unlink(missing_ok=True)


def _online() -> bool:
    urls = [i["url"] for i in store.instances() if computer.holder(i["url"])]
    try:
        return bool(urls) and all((computer.row(u) or {}).get("online") for u in urls)
    except (node.Refused, node.NoDaemon):
        return False


def _switch(job: jobs.Job, version: str, w: dict) -> None:
    had = _online()
    engine.use_newest()
    if not any(computer.holder(i["url"]) for i in store.instances()) and not store.agents():
        return  # nothing is connected yet, so there is no connection to bring over: the next one starts on it
    procs.restart_serve()
    procs.restart_spawner()
    if had and not job.until(_online, timeout=computer.ONLINE_WAIT_S, every=2):
        (engine.updates_dir() / f"{version}.bad").write_text(time.strftime("%Y-%m-%d %H:%M"), encoding="utf-8")
        engine.use_newest()
        procs.restart_serve()
        procs.restart_spawner()
        raise jobs.StepFailed(w["back"].format(v=version))


def _tidy(keep: set[str]) -> None:
    """Older copies go (667 MB each, measured); the one in use and the one before it stay."""
    for d in engine.updates_dir().iterdir():
        if d.is_dir() and _VER.match(d.name) and d.name not in keep:
            shutil.rmtree(d, ignore_errors=True)


def latest_known() -> str | None:
    return (paths.read_json(paths.state_dir() / "connector.json", {}) or {}).get("latest")


def loop() -> None:
    """Two minutes after the start, then once a day, and never beside something the person waits for.

    Measured 2026-12-22: npm writes 40 000 files, and with that going on the connector took 84 s to say its
    first word instead of 4, in the very minute somebody was connecting their computer. A failure is on the
    Health page and is tried again the next day."""
    look()  # one small question to npm, so the Health page knows the newest version from the start
    time.sleep(FIRST_AFTER_S)
    while True:
        while jobs.running() or link.opening() or not any(computer.holder(i["url"]) for i in store.instances()):
            time.sleep(15)
        start()
        time.sleep(EVERY_S)


def run_in_background() -> None:
    if engine.bundled():
        threading.Thread(target=loop, name="connector-updates", daemon=True).start()
