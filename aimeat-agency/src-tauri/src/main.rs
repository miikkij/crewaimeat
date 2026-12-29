// aimeat-agency — thin Tauri shell. The crewaimeat SOURCE and the `uv` binary are BUNDLED in the
// installer (no git, no pre-installed tools).
//
// First-run order (what the user asked for): the splash asks the LANGUAGE and shows WHAT WILL HAPPEN, and
// nothing runs until the user clicks Begin.
//
// ONE WINDOW, NO CONSOLE. Every program started here goes through `hidden`: this one has no console, so a
// console program it starts would otherwise get a window of its own. What the console used to be for has a
// place each: the app's output is in `.agency2/logs` (the Health page opens it), Shut down in the app and in
// the tray's menu end everything, the window's X hides to the tray, and neither this program nor the
// cockpit outlives the other (`aimeatagency/shell.py`, `stopped` below).
//
// `--tray` is how Windows starts the app when the person signs in: the same start, with no window.
#![cfg_attr(all(not(debug_assertions), target_os = "windows"), windows_subsystem = "windows")]

use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use tauri::{
    menu::{Menu, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    AppHandle, Manager, WindowEvent,
};
use tauri_plugin_updater::UpdaterExt;

const TRAY_ID: &str = "aimeat_agency_tray";
const ID_OPEN: &str = "open_window";
const ID_QUIT: &str = "shutdown_quit";

// The cockpit leaves with this when the person pressed "Update now" in the open app (app_update.py). The
// shell then opens itself again with UPDATE_NOW set and updates from the splash, before anything runs.
const EXIT_UPDATE: i32 = 75;
const UPDATE_NOW: &str = "AIMEAT_AGENCY_UPDATE_NOW";

// The person's own app listens here. A copy on another port is a test beside it: it neither starts with the
// computer nor counts as the app being open already.
const OWN_PORT: u16 = 8753;
const TRAY_ARG: &str = "--tray"; // the same word as winstart.py writes into Windows
const NEW_INSTALLATION: &str = ".agency_new_installation"; // read by winstart.py
const LANG_FILE: &str = ".agency_lang"; // the language of the last start, for a start with no window
const START_LOG_MAX: u64 = 256 * 1024;

// Set once the teardown (/api/shutdown, this home's agents and connection only) has been kicked off,
// so the tray-quit path and the ExitRequested fallback never double-tear-down (or double-block on exit).
static TEARDOWN_DONE: AtomicBool = AtomicBool::new(false);

struct AppState {
    token: String,
    pid: Mutex<Option<u32>>,
    lang: Mutex<String>,
    started: Mutex<bool>, // provisioning kicked off? (guards against a double Begin)
    stopped: Mutex<bool>, // the cockpit went away without being asked to; the splash says so
    splash: Mutex<Option<tauri::Url>>, // the splash's own address, to come back to from the cockpit's page
    tray_items: Mutex<Option<(MenuItem<tauri::Wry>, MenuItem<tauri::Wry>)>>,
}

fn runtime_dir() -> PathBuf {
    if let Ok(local) = std::env::var("LOCALAPPDATA") {
        return PathBuf::from(local).join("aimeat-agency").join("runtime");
    }
    PathBuf::from(std::env::var("USERPROFILE").unwrap_or_else(|_| ".".into())).join(".aimeat-agency")
}

/// Where the cockpit listens. The environment can name another port, so that a second copy (a test of the
/// next version) runs beside the person's own.
fn port() -> u16 {
    std::env::var("AIMEAT_AGENCY_PORT").ok().and_then(|p| p.parse().ok()).unwrap_or(OWN_PORT)
}

fn repo_dir() -> PathBuf {
    runtime_dir().join("crewaimeat")
}

/// Started by Windows at sign-in, so no window is opened.
fn in_tray() -> bool {
    std::env::args().any(|a| a == TRAY_ARG)
}

/// A program with no console window of its own.
fn hidden(mut c: Command) -> Command {
    #[cfg(windows)]
    std::os::windows::process::CommandExt::creation_flags(&mut c, 0x0800_0000); // CREATE_NO_WINDOW
    c
}

/// The raw output of what is started here: an import that fails, a crash inside a library, `uv`'s own words.
/// The cockpit's lines go to `app.log` beside it once it runs (applog.py), and the Health page shows both.
fn start_log() -> PathBuf {
    repo_dir().join(".agency2").join("logs").join("start.log")
}

fn open_start_log() -> Option<std::fs::File> {
    let path = start_log();
    std::fs::create_dir_all(path.parent()?).ok()?;
    let full = std::fs::metadata(&path).map(|m| m.len() > START_LOG_MAX).unwrap_or(false);
    let mut o = std::fs::OpenOptions::new();
    if full {
        o.write(true).truncate(true);
    } else {
        o.append(true);
    }
    o.create(true).open(path).ok()
}

fn to_start_log(c: &mut Command) {
    c.stdin(Stdio::null());
    match open_start_log().and_then(|f| f.try_clone().ok().map(|g| (f, g))) {
        Some((out, err)) => c.stdout(out).stderr(err),
        None => c.stdout(Stdio::null()).stderr(Stdio::null()),
    };
}

fn run(cmd: &str, args: &[&str], cwd: Option<&Path>) -> std::io::Result<std::process::Output> {
    let mut c = hidden(Command::new(cmd));
    c.args(args);
    if let Some(d) = cwd {
        c.current_dir(d);
    }
    c.output()
}

fn ok(out: &std::io::Result<std::process::Output>) -> bool {
    matches!(out, Ok(o) if o.status.success())
}

fn copy_dir(src: &Path, dst: &Path) -> std::io::Result<()> {
    std::fs::create_dir_all(dst)?;
    for entry in std::fs::read_dir(src)? {
        let entry = entry?;
        let from = entry.path();
        let to = dst.join(entry.file_name());
        if from.is_dir() {
            copy_dir(&from, &to)?;
        } else {
            std::fs::copy(&from, &to)?;
        }
    }
    Ok(())
}

fn uv_path() -> Option<String> {
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            let p = dir.join("uv.exe");
            if p.exists() {
                return Some(p.to_string_lossy().into_owned());
            }
        }
    }
    if ok(&run("uv", &["--version"], None)) {
        return Some("uv".into());
    }
    None
}

/// Localized splash status text (EN/FI) — so the progress the user sees matches the language they chose.
fn status(lang: &str, key: &str) -> String {
    let fi = lang == "fi";
    match key {
        "setup" => if fi { "Otetaan agency käyttöön (ensimmäinen kerta)…" } else { "Setting up the agency (first run)…" },
        "update" => if fi { "Päivitetään uusimpaan versioon…" } else { "Updating to the latest version…" },
        "deps" => if fi { "Ladataan ja asennetaan osat. Ensimmäisellä kerralla tämä kestää muutaman minuutin." } else { "Downloading and installing the parts. The first time takes a few minutes." },
        "starting" => if fi { "Avataan agency…" } else { "Starting your agency…" },
        "err_uv" => if fi { "uv-työkalua ei löytynyt (asennus on vajaa)." } else { "uv not found (the bundled uv.exe is missing)." },
        "err_layout" => if fi { "Ajoympäristön luonti epäonnistui" } else { "could not lay out the runtime" },
        "err_deps" => if fi { "Osien asennus epäonnistui. Tarkista nettiyhteys ja avaa sovellus uudelleen." } else { "Dependency install failed. Check your connection and reopen." },
        "err_start" => if fi { "Agencyä ei voitu käynnistää" } else { "Could not start the agency" },
        "err_port" => if fi { "Toinen ohjelma käyttää sovelluksen porttia. Käynnistä tietokone uudelleen ja avaa sovellus. Portti:" } else { "Another program is using the app's port. Restart the computer and open the app. Port:" },
        "slow" => if fi { "Käynnistys kestää tavallista kauemmin. Odota vielä hetki." } else { "Starting takes longer than usual. Please wait a little more." },
        "log" => if fi { "Loki:" } else { "Log:" },
        "tray_open" => if fi { "Avaa ikkuna" } else { "Open the window" },
        "tray_quit" => if fi { "Sammuta" } else { "Shut down" },
        _ => key,
    }
    .to_string()
}

/// First run AND version change → (re)copy the bundled source (preserves .aimeat/.venv), then uv sync.
fn provision(handle: &AppHandle, lang: &str, say: &dyn Fn(&str)) -> Result<(String, PathBuf), String> {
    let repo = repo_dir();
    std::fs::create_dir_all(repo.parent().unwrap()).ok();

    let uv = uv_path().ok_or_else(|| status(lang, "err_uv"))?;

    let version = env!("CARGO_PKG_VERSION");
    let marker = repo.join(".agency_version");
    let installed = std::fs::read_to_string(&marker).unwrap_or_default();
    let fresh = !repo.join("pyproject.toml").exists();
    if fresh || installed.trim() != version {
        say(&status(lang, if fresh { "setup" } else { "update" }));
        let res = handle.path().resource_dir().map_err(|e| e.to_string())?;
        let a = res.join("resources").join("runtime-src");
        let bundled = if a.exists() { a } else { res.join("runtime-src") };
        // The package is the app's own, so an update REPLACES it: `copy_dir` only adds and overwrites, and
        // until 2.2.0 a module a release had dropped stayed on the computer and could still be imported.
        // Everything the person has (.aimeat, .env, .agency2, crews/) sits beside it and is left alone.
        let package = repo.join("src").join("crewaimeat");
        if package.exists() {
            std::fs::remove_dir_all(&package).map_err(|e| format!("{}: {e}", status(lang, "err_layout")))?;
        }
        if fresh {
            // Written before the files are: a first start that is cut short is still a new installation.
            std::fs::create_dir_all(&repo).ok();
            std::fs::write(repo.join(NEW_INSTALLATION), version).ok();
        }
        copy_dir(&bundled, &repo).map_err(|e| format!("{}: {e}", status(lang, "err_layout")))?;
        std::fs::write(&marker, version).ok();
    }

    say(&status(lang, "deps"));
    let s = run(&uv, &["sync", "--extra", "agency"], Some(&repo));
    if !ok(&s) {
        if let Some(mut log) = open_start_log() {
            let why = match &s {
                Ok(o) => String::from_utf8_lossy(&o.stderr).into_owned(),
                Err(e) => e.to_string(),
            };
            let _ = writeln!(log, "uv sync: {why}");
        }
        return Err(format!("{} {} {}", status(lang, "err_deps"), status(lang, "log"), start_log().display()));
    }
    Ok((uv, repo))
}

/// The bundled engine (portable Node + the AIMEAT connector) ships as resources; the cockpit hands them to
/// every agent so nothing depends on a Node the person installed (agency 2.0, spec §3A). A folder that
/// is missing is passed anyway — the cockpit's health view names it instead of falling back silently.
///
/// Tauri answers `\\?\C:\…`. Node and Python open such a path and cmd.exe does not, which stopped every
/// connection of the installed 2.2.0 while each test, given a plain path, passed. Hence `dunce`.
fn engine_dirs(handle: &AppHandle) -> (PathBuf, PathBuf) {
    let res = dunce::simplified(&handle.path().resource_dir().unwrap_or_default()).to_path_buf();
    let base = if res.join("resources").join("node").exists() { res.join("resources") } else { res };
    (base.join("node"), base.join("connector"))
}

/// Have the connector's files read once while the app still sets itself up. The first start after an
/// installation is the slow one (32 s against 3.5 s, measured on a person's computer 2026-12-22), and
/// without this they wait for it when they have just pressed Connect. Its result is not needed. It ends when
/// the app is set up: from there on the app starts the same program itself, and two at once only slow a
/// busy computer down (2026-12-23).
fn warm_engine(engine: &(PathBuf, PathBuf)) -> Option<std::process::Child> {
    let js = engine.1.join("node_modules").join("aimeat").join("dist").join("bin").join("aimeat.js");
    let mut c = hidden(Command::new(engine.0.join("node.exe")));
    c.arg(js).args(["connect", "--help"]);
    c.stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
    c.spawn().ok()
}

/// The cockpit's process with everything it is told about this installation. The self-check runs through
/// here too: a check that sets these values itself cannot find a wrong one.
fn cockpit_command(uv: &str, repo: &Path, token: &str, engine: &(PathBuf, PathBuf)) -> Command {
    // Spawn the VENV python directly (not `uv run`): `uv run` keeps uv.exe alive as the parent for the whole
    // app session, which LOCKS uv.exe so the next installer can't overwrite it ("Error opening file for
    // writing: uv.exe"). After `uv sync`, the venv python exists, so we use it and uv.exe stays free.
    let venv_py = repo.join(".venv").join("Scripts").join("python.exe");
    let mut c = if venv_py.exists() {
        let mut c = hidden(Command::new(&venv_py));
        c.args(["-m", "crewaimeat.aimeatagency"]);
        c
    } else {
        let mut c = hidden(Command::new(uv));
        c.args(["run", "--extra", "agency", "python", "-m", "crewaimeat.aimeatagency"]);
        c
    };
    c.current_dir(repo)
        .env("AIMEAT_HOME", repo.join(".aimeat"))
        .env("AIMEAT_AGENCY", "1") // lets runtime code branch appliance-vs-dev explicitly
        .env("AIMEAT_AGENCY_TOKEN", token)
        .env("AIMEAT_AGENCY_PORT", port().to_string())
        .env("AIMEAT_AGENCY_DATA", repo)
        .env("AIMEAT_AGENCY_NODE_DIR", &engine.0)
        .env("AIMEAT_AGENCY_CONNECTOR_DIR", &engine.1)
        // Newer versions of the engine, which the app fetches by itself between its own releases.
        .env("AIMEAT_AGENCY_ENGINE_ROOT", runtime_dir().with_file_name("engine"))
        .env_remove(UPDATE_NOW);
    c
}

/// `aimeat-agency.exe --self-check`: set the app up as a person's first start does, start its connection
/// program once in a home of its own, and leave with 0 or 1. No window and no account. The installer's
/// smoke test runs this, and so can a person whose app does not connect.
fn self_check(handle: &AppHandle) -> i32 {
    let token = handle.state::<AppState>().token.clone();
    let done = provision(handle, "en", &|m| println!("{m}")).and_then(|(uv, repo)| {
        let mut c = cockpit_command(&uv, &repo, &token, &engine_dirs(handle));
        c.arg("--self-check").status().map_err(|e| e.to_string())
    });
    match done {
        Ok(s) => s.code().unwrap_or(1),
        Err(e) => {
            eprintln!("{e}");
            1
        }
    }
}

/// Where this app looks for its own new versions: the updater's own address, so that there is only one.
fn update_feed(handle: &AppHandle) -> Option<String> {
    let updater = handle.config().plugins.0.get("updater")?;
    Some(updater.get("endpoints")?.get(0)?.as_str()?.to_string())
}

fn answers() -> bool {
    std::net::TcpStream::connect(("127.0.0.1", port())).is_ok()
}

/// Nobody listens where the cockpit is going to. The app that was open a moment ago may still be closing, so
/// this waits a little. Without the look, the window would open another program's page and give it the token.
fn port_is_free() -> bool {
    let deadline = Instant::now() + Duration::from_secs(20);
    while answers() {
        if Instant::now() > deadline {
            return false;
        }
        std::thread::sleep(Duration::from_millis(500));
    }
    true
}

/// True when the cockpit answers, false when it ended before it did. A computer that has just been turned on
/// is slow, so there is no limit: `slow` is called once, after two minutes, and the words are the person's.
fn wait_up(child: &mut Child, slow: &dyn Fn()) -> bool {
    let start = Instant::now();
    let mut told = false;
    loop {
        if answers() {
            return true;
        }
        if !matches!(child.try_wait(), Ok(None)) {
            return false;
        }
        if !told && start.elapsed() > Duration::from_secs(120) {
            told = true;
            slow();
        }
        std::thread::sleep(Duration::from_millis(300));
    }
}

fn splash_eval(handle: &AppHandle, js: &str) {
    if let Some(win) = handle.get_webview_window("splash") {
        let _ = win.eval(js);
    }
}

fn splash_call(handle: &AppHandle, function: &str, msg: &str) {
    // A path in an error has backslashes, and one before the closing quote would break the script.
    let safe = msg.replace('\\', "\\\\").replace('\'', "\\'").replace(['\r', '\n'], " ");
    splash_eval(handle, &format!("if(window.{function})window.{function}('{safe}');"));
}

fn splash_say(handle: &AppHandle, msg: &str) {
    splash_call(handle, "agencyStatus", msg);
}

/// The start ended here. The window is shown also when Windows started the app into the tray: an app that did
/// not start has to say so.
fn splash_fail(handle: &AppHandle, msg: &str) {
    splash_call(handle, "agencyFailed", msg);
    show_window(handle);
}

fn show_window(handle: &AppHandle) {
    if let Some(win) = handle.get_webview_window("splash") {
        let _ = win.unminimize();
        let _ = win.show();
        let _ = win.set_focus();
    }
}

/// The cockpit went away and nobody asked it to. What it had started is still running, so that is closed
/// first; then the window comes back to the splash, which says what happened and offers to start again. The
/// app does not start again by itself: a fault that comes back at once would go round and round.
fn after_a_fall(handle: &AppHandle, mut stop: Command) {
    stop.arg("--stop");
    to_start_log(&mut stop);
    let _ = stop.status();
    let st = handle.state::<AppState>();
    *st.pid.lock().unwrap() = None;
    *st.stopped.lock().unwrap() = true;
    *st.started.lock().unwrap() = false;
    let splash = st.splash.lock().unwrap().clone();
    if let (Some(win), Some(url)) = (handle.get_webview_window("splash"), splash) {
        let _ = win.navigate(url);
    }
    show_window(handle);
}

/// Provision + spawn the cockpit, then point the window at it (with the chosen language). Called from the
/// `begin` command, never before the user picks a language and clicks Begin, and from a start into the tray,
/// which has the language of an earlier start.
fn start_provisioning(handle: AppHandle) {
    let token = handle.state::<AppState>().token.clone();
    let lang = handle.state::<AppState>().lang.lock().unwrap().clone();
    std::thread::spawn(move || {
        let say = |m: &str| splash_say(&handle, m);
        let engine = engine_dirs(&handle);
        let warm = warm_engine(&engine);
        let ready = provision(&handle, &lang, &say);
        if let Some(mut w) = warm {
            let _ = w.kill();
            let _ = w.wait();
        }
        match ready {
            Ok((uv, repo)) => {
                std::fs::write(repo.join(LANG_FILE), &lang).ok();
                say(&status(&lang, "starting"));
                if !port_is_free() {
                    return splash_fail(&handle, &format!("{} {}", status(&lang, "err_port"), port()));
                }
                let mut cockpit = cockpit_command(&uv, &repo, &token, &engine);
                cockpit.env("AIMEAT_AGENCY_SHELL_PID", std::process::id().to_string());
                if let Some(feed) = update_feed(&handle) {
                    cockpit.env("AIMEAT_AGENCY_UPDATES", feed);
                }
                // Who starts with the computer: the installed app, never a debug build or a copy beside it.
                if port() == OWN_PORT && !cfg!(debug_assertions) {
                    if let Ok(exe) = std::env::current_exe() {
                        cockpit.env("AIMEAT_AGENCY_EXE", dunce::simplified(&exe));
                    }
                }
                to_start_log(&mut cockpit);
                match cockpit.spawn() {
                    Ok(mut child) => {
                        *handle.state::<AppState>().pid.lock().unwrap() = Some(child.id());
                        if wait_up(&mut child, &|| say(&status(&lang, "slow"))) {
                            // `boot` proves the caller knows the token — the cockpit refuses to hand
                            // the UI (with the injected token) to any local process that doesn't.
                            let url = format!("http://127.0.0.1:{}/?lang={}&boot={}", port(), lang, token);
                            if let Some(win) = handle.get_webview_window("splash") {
                                let _ = win.eval(&format!("window.location.replace('{}')", url));
                            }
                        }
                        let code = child.wait().ok().and_then(|s| s.code());
                        if code == Some(EXIT_UPDATE) {
                            TEARDOWN_DONE.store(true, Ordering::SeqCst); // the cockpit closed everything itself
                            // The new one would find this one open, and leave.
                            tauri_plugin_single_instance::destroy(&handle);
                            if let Ok(exe) = std::env::current_exe() {
                                let _ = Command::new(exe).env(UPDATE_NOW, "1").spawn();
                            }
                        } else if code != Some(0) && !TEARDOWN_DONE.load(Ordering::SeqCst) {
                            return after_a_fall(&handle, cockpit_command(&uv, &repo, &token, &engine));
                        }
                        handle.exit(0); // Shut down in the app or in the tray's menu
                    }
                    Err(e) => splash_fail(&handle, &format!("{}: {e}", status(&lang, "err_start"))),
                }
            }
            Err(e) => splash_fail(&handle, &e),
        }
    });
}

/// Called by the splash AFTER the user picks a language and clicks Begin. Stores the language, then
/// provisions + opens the cockpit. Idempotent (a second Begin is ignored).
#[tauri::command]
fn begin(app: AppHandle, lang: String) {
    let st = app.state::<AppState>();
    {
        let mut started = st.started.lock().unwrap();
        if *started {
            return;
        }
        *started = true;
    }
    // Only the languages there are: the word goes into a file and into an address.
    let lang = if lang.trim() == "fi" { "fi" } else { "en" };
    *st.lang.lock().unwrap() = lang.into();
    *st.stopped.lock().unwrap() = false;
    if let Some((open, quit)) = &*st.tray_items.lock().unwrap() {
        let _ = open.set_text(status(lang, "tray_open"));
        let _ = quit.set_text(status(lang, "tray_quit"));
    }
    start_provisioning(app.clone());
}

/// The splash asks this when it is drawn: is it here because the app stopped, and where the log is.
#[tauri::command]
fn how_started(app: AppHandle) -> serde_json::Value {
    let stopped = *app.state::<AppState>().stopped.lock().unwrap();
    serde_json::json!({ "stopped": stopped, "log": start_log().with_file_name("app.log").display().to_string() })
}

/// The language of the last start, or None when the person has not chosen one yet.
fn saved_lang() -> Option<String> {
    let lang = std::fs::read_to_string(repo_dir().join(LANG_FILE)).ok()?;
    ["fi", "en"].contains(&lang.trim()).then(|| lang.trim().to_string())
}

/// The splash asks this first: true when the app was opened again to update itself.
#[tauri::command]
fn update_wanted() -> bool {
    std::env::var_os(UPDATE_NOW).is_some()
}

fn shutdown_and_quit(handle: &AppHandle) {
    let state = handle.state::<AppState>();
    let token = state.token.clone();
    let pid = *state.pid.lock().unwrap();
    let h = handle.clone();
    TEARDOWN_DONE.store(true, Ordering::SeqCst); // claim the teardown so ExitRequested doesn't repeat it
    std::thread::spawn(move || {
        let _ = ureq::post(&format!("http://127.0.0.1:{}/api/shutdown", port()))
            .set("Authorization", &format!("Bearer {token}"))
            .timeout(Duration::from_secs(30))
            .call();
        std::thread::sleep(Duration::from_secs(3));
        if let Some(p) = pid {
            let _ = run("taskkill", &["/PID", &p.to_string(), "/T", "/F"], None);
        }
        h.exit(0);
    });
}

/// Download + install the available signed update, then relaunch. Called from the splash's "Update now"
/// button (BEFORE Begin, so no fleet is running and nothing locks uv.exe → a clean install). Returns
/// false if there was nothing to install.
#[tauri::command]
async fn install_update(app: AppHandle) -> Result<bool, String> {
    let updater = app.updater().map_err(|e| e.to_string())?;
    if let Some(update) = updater.check().await.map_err(|e| e.to_string())? {
        let mut got: u64 = 0;
        let mut shown: u64 = 101;
        let (h, h2) = (app.clone(), app.clone());
        update
            .download_and_install(
                move |chunk, total| {
                    got += chunk as u64;
                    let Some(total) = total.filter(|t| *t > 0) else { return };
                    let pct = (got * 100 / total).min(100);
                    if pct != shown {
                        shown = pct;
                        splash_eval(&h, &format!("if(window.agencyDownload)window.agencyDownload({pct})"));
                    }
                },
                move || splash_eval(&h2, "if(window.agencyDownload)window.agencyDownload(-1)"),
            )
            .await
            .map_err(|e| e.to_string())?;
        return Ok(true);
    }
    Ok(false)
}

fn setup_tray(app: &tauri::App) -> tauri::Result<()> {
    let h = app.handle();
    let lang = saved_lang().unwrap_or_else(|| "en".into());
    let open = MenuItem::with_id(h, ID_OPEN, status(&lang, "tray_open"), true, None::<&str>)?;
    let sep = PredefinedMenuItem::separator(h)?;
    let quit = MenuItem::with_id(h, ID_QUIT, status(&lang, "tray_quit"), true, None::<&str>)?;
    let menu = Menu::with_items(h, &[&open, &sep, &quit])?;
    *h.state::<AppState>().tray_items.lock().unwrap() = Some((open, quit)); // `begin` puts them in the chosen language

    let mut builder = TrayIconBuilder::with_id(TRAY_ID)
        .tooltip("AIMEAT Agency")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|h, ev| {
            if ev.id() == ID_OPEN {
                show_window(h);
            } else if ev.id() == ID_QUIT {
                shutdown_and_quit(h);
            }
        })
        .on_tray_icon_event(|tray, ev| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = ev
            {
                show_window(tray.app_handle());
            }
        });
    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    builder.build(app)?;
    Ok(())
}

fn main() {
    // The token gates every cockpit /api/* call (start/stop/reset/publish), so it must be
    // unguessable by other local processes — OS entropy, not the old timestamp+pid (predictable).
    let mut buf = [0u8; 32];
    getrandom::fill(&mut buf).expect("OS entropy unavailable");
    let token: String = buf.iter().map(|b| format!("{:02x}", b)).collect();

    let checking = std::env::args().any(|a| a == "--self-check");
    let mut builder = tauri::Builder::default();
    if port() == OWN_PORT && !checking {
        // Opened when it is open already: this one leaves at once and the open one shows its window. Two would
        // fight for the same port. A start by Windows has nothing to show. This plugin comes first, before
        // anything of the second one has begun.
        builder = builder.plugin(tauri_plugin_single_instance::init(|app, args, _cwd| {
            if !args.iter().any(|a| a == TRAY_ARG) {
                show_window(app);
            }
        }));
    }
    builder
        .manage(AppState {
            token,
            pid: Mutex::new(None),
            lang: Mutex::new("en".into()),
            started: Mutex::new(false),
            stopped: Mutex::new(false),
            splash: Mutex::new(None),
            tray_items: Mutex::new(None),
        })
        .plugin(tauri_plugin_updater::Builder::new().build())
        .invoke_handler(tauri::generate_handler![begin, install_update, how_started, update_wanted])
        .setup(move |app| {
            // The window is made hidden (tauri.conf.json), so that a start into the tray never flashes one.
            if checking {
                let h = app.handle().clone();
                *h.state::<AppState>().started.lock().unwrap() = true; // the splash's own Begin does nothing now
                TEARDOWN_DONE.store(true, Ordering::SeqCst); // an app that is already open is not this one's to stop
                std::thread::spawn(move || {
                    let code = self_check(&h);
                    h.exit(code);
                });
                return Ok(());
            }
            setup_tray(app)?;
            if let Some(win) = app.get_webview_window("splash") {
                *app.state::<AppState>().splash.lock().unwrap() = win.url().ok();
            }
            if in_tray() && !update_wanted() {
                if let Some(lang) = saved_lang() {
                    // No question about a new version either: the app's page has a line for it, and somebody
                    // who only turned the computer on did not ask.
                    begin(app.handle().clone(), lang);
                    return Ok(());
                }
            }
            show_window(app.handle());
            if update_wanted() {
                return Ok(()); // the splash asks, and installs without asking the person a second time
            }
            // Check for a newer signed release at startup (before provisioning, so an install is clean —
            // no fleet locking uv.exe). If one exists, tell the splash to offer "Update now".
            let h = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                let mut offered = false;
                if let Ok(updater) = h.updater() {
                    if let Ok(Some(update)) = updater.check().await {
                        let v = update.version.replace('\'', "");
                        if let Some(win) = h.get_webview_window("splash") {
                            let _ = win.eval(&format!("if(window.agencyUpdate)window.agencyUpdate('{}')", v));
                            offered = true;
                        }
                    }
                }
                if !offered {
                    if let Some(win) = h.get_webview_window("splash") {
                        let _ = win.eval("if(window.agencyNoUpdate)window.agencyNoUpdate()");
                    }
                }
            });
            // Do NOT provision yet — the splash gathers language + consent (Begin) first.
            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = window.hide(); // X hides to tray; reopen from the tray icon
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building aimeat-agency")
        .run(|app_handle, event| {
            if let tauri::RunEvent::ExitRequested { .. } = event {
                let state = app_handle.state::<AppState>();
                // The serve daemon + crews are DETACHED, so taskkill /T on the cockpit never reaches them.
                // Tear down THIS home's fleet (home-scoped terminate_fleet.ps1 via /api/shutdown) on any
                // exit path that didn't already (tray "Shut down & Quit" claims it first) — otherwise they
                // orphan and the next launch wastes time reaping them. Blocks briefly; we're exiting anyway.
                if !TEARDOWN_DONE.swap(true, Ordering::SeqCst) {
                    let token = state.token.clone();
                    let _ = ureq::post(&format!("http://127.0.0.1:{}/api/shutdown", port()))
                        .set("Authorization", &format!("Bearer {token}"))
                        .timeout(Duration::from_secs(30))
                        .call();
                    std::thread::sleep(Duration::from_secs(2));
                }
                let pid = *state.pid.lock().unwrap(); // copy out so the MutexGuard drops before the if-let
                if let Some(p) = pid {
                    let _ = run("taskkill", &["/PID", &p.to_string(), "/T", "/F"], None);
                }
            }
        });
}
