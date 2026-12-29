#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod appearance;
mod csp;
mod managed;
mod policy;
mod proxy;

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use managed::{Installation, ManagedBackend};

use proxy::{Backend, Proxy};
use tauri::ipc::CapabilityBuilder;
use tauri::webview::{NewWindowResponse, PermissionResponse};
use tauri::{AppHandle, Manager, State, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder};
use tauri_plugin_dialog::DialogExt;
use tokio::sync::{Mutex as AsyncMutex, oneshot, watch};
use tokio::time::timeout;

const MAIN: &str = "sandbox";
const NO_ACCESS: &str = "Unauthorized desktop IPC caller.";
const DASHBOARD_UNAVAILABLE: &str = "The Sandbox dashboard could not be opened.";

enum Source {
    External(Backend),
    Managed(Installation),
}

struct Connection {
    source: Source,
    proxy: Proxy,
}

#[derive(Clone)]
struct Desktop {
    connection: Arc<Result<Connection, &'static str>>,
    appearance: Arc<appearance::Store>,
    dashboard_ready: Arc<AtomicBool>,
    bridge_key: Arc<Mutex<String>>,
    connecting: Arc<AsyncMutex<()>>,
    picking: Arc<AsyncMutex<()>>,
    managed: Arc<Mutex<Option<ManagedBackend>>>,
}

impl Desktop {
    fn new(app: &AppHandle) -> Self {
        let connection = (|| {
            let source = configured_source(app)?;
            let proxy =
                Proxy::start().map_err(|_| "The desktop loopback proxy could not start.")?;
            app.add_capability(
                CapabilityBuilder::new("dashboard")
                    .local(false)
                    .remote(format!("{}*", proxy.origin()))
                    .webview(MAIN)
                    .permission("allow-choose-project-directory")
                    .permission("allow-desktop-appearance"),
            )
            .map_err(|_| "The desktop picker boundary could not be initialized.")?;
            Ok(Connection { source, proxy })
        })();
        Self {
            connection: Arc::new(connection),
            appearance: Arc::new(appearance::Store::new(app.path().app_local_data_dir().ok())),
            dashboard_ready: Arc::default(),
            bridge_key: Arc::default(),
            connecting: Arc::default(),
            picking: Arc::default(),
            managed: Arc::default(),
        }
    }

    fn dashboard(&self) -> Option<&Url> {
        self.connection
            .as_ref()
            .as_ref()
            .ok()
            .map(|connection| connection.proxy.origin())
    }

    fn is_dashboard_origin(&self, url: &Url) -> bool {
        self.dashboard()
            .is_some_and(|origin| policy::same_origin(url, origin))
    }

    fn authorized(&self, window: &WebviewWindow, key: &str) -> bool {
        window.label() == MAIN
            && self.bridge_key.lock().is_ok_and(|expected| {
                !expected.is_empty() && policy::matches_token(key, expected.as_str())
            })
    }

    fn dashboard_authorized(&self, window: &WebviewWindow, key: &str) -> bool {
        self.authorized(window, key)
            && self.dashboard_ready.load(Ordering::Acquire)
            && window.url().is_ok_and(|url| {
                self.is_dashboard_origin(&url) && url.path() != proxy::BOOTSTRAP_PATH
            })
    }
}

fn configured_source(app: &AppHandle) -> Result<Source, &'static str> {
    if let Some(executable) =
        std::env::var_os("SANDBOX_DESKTOP_SB").filter(|value| !value.is_empty())
    {
        if ["SANDBOX_DESKTOP_DEV_URL", "SANDBOX_DESKTOP_URL"]
            .iter()
            .any(|name| std::env::var_os(name).is_some_and(|value| !value.is_empty()))
        {
            return Err("Configure either managed Sandbox or an external dashboard URL.");
        }
        let state = match std::env::var_os("SANDBOX_DESKTOP_MANAGED_HOME") {
            Some(path) => PathBuf::from(path),
            None => app
                .path()
                .app_data_dir()
                .map_err(|_| "The managed Sandbox state location could not be resolved.")?
                .join("backend"),
        };
        return Installation::inspect(executable.into(), state).map(Source::Managed);
    }
    Backend::new(policy::configured_backend()?, None)
        .map(Source::External)
        .map_err(|_| "The desktop network client could not be initialized.")
}

fn show_recovery(window: &WebviewWindow, desktop: &Desktop, reason: &str) -> tauri::Result<()> {
    desktop.dashboard_ready.store(false, Ordering::Release);
    let mut url = policy::recovery_url();
    url.query_pairs_mut().append_pair("reason", reason);
    if let Ok(connection) = desktop.connection.as_ref() {
        connection.proxy.set_backend(None);
        match &connection.source {
            Source::External(backend) => {
                url.query_pairs_mut()
                    .append_pair("endpoint", &backend.origin().origin().ascii_serialization());
            }
            Source::Managed(_) => {
                url.query_pairs_mut()
                    .append_pair("endpoint", "Managed local dashboard")
                    .append_pair("managed", "1");
            }
        }
    }
    window.navigate(url)
}

async fn connect(window: &WebviewWindow, desktop: &Desktop, key: &str) -> Result<(), &'static str> {
    let _connecting = desktop
        .connecting
        .try_lock()
        .map_err(|_| "A connection attempt is already running.")?;
    let connection = desktop
        .connection
        .as_ref()
        .as_ref()
        .map_err(|error| *error)?;
    let (backend, starting) = timeout(Duration::from_secs(15), async {
        let running = desktop
            .managed
            .lock()
            .expect("managed backend lock")
            .as_ref()
            .filter(|owner| !*owner.exited.borrow())
            .map(|owner| owner.backend.clone());
        match (&connection.source, running) {
            (Source::External(backend), _) => {
                backend.handshake().await?;
                Ok::<_, &'static str>((backend.clone(), None))
            }
            (Source::Managed(_), Some(backend)) => {
                backend.handshake().await?;
                Ok((backend, None))
            }
            (Source::Managed(install), None) => {
                let owner = install.start().await?;
                Ok((owner.backend.clone(), Some(owner)))
            }
        }
    })
    .await
    .map_err(|_| "The Sandbox dashboard did not connect within 15 seconds.")??;
    if !desktop.authorized(window, key) {
        return Err(NO_ACCESS);
    }
    // The system webview can suppress Strict cookies on the first
    // navigation from packaged recovery. An authenticated, single-use
    // landing page establishes the Strict cookie on the proxy origin.
    let (landing, token) = connection
        .proxy
        .begin_navigation()
        .map_err(|_| "The desktop navigation session could not be created.")?;
    let cookie = tauri::webview::Cookie::build((proxy::BOOTSTRAP_COOKIE, token))
        .domain("127.0.0.1")
        .path(proxy::BOOTSTRAP_PATH)
        .http_only(true)
        .secure(false)
        .same_site(tauri::webview::cookie::SameSite::Lax)
        .build();
    window
        .set_cookie(cookie)
        .map_err(|_| "The desktop session cookie could not be installed.")?;
    connection.proxy.set_backend(Some(backend));
    desktop.dashboard_ready.store(true, Ordering::Release);
    if window.navigate(landing).is_err() {
        desktop.dashboard_ready.store(false, Ordering::Release);
        connection.proxy.set_backend(None);
        return Err(DASHBOARD_UNAVAILABLE);
    }
    if let Some(owner) = starting {
        let exited = owner.exited.clone();
        *desktop.managed.lock().expect("managed backend lock") = Some(owner);
        tauri::async_runtime::spawn(managed_exit(
            window.clone(),
            desktop.clone(),
            key.to_owned(),
            exited,
        ));
    }
    Ok(())
}

async fn managed_exit(
    window: WebviewWindow,
    desktop: Desktop,
    key: String,
    mut exited: watch::Receiver<bool>,
) {
    let _ = exited.wait_for(|done| *done).await;
    let _connecting = desktop.connecting.lock().await;
    let disconnected = {
        let mut owned = desktop.managed.lock().expect("managed backend lock");
        if owned
            .as_ref()
            .is_some_and(|owner| owner.exited.same_channel(&exited))
        {
            owned.take()
        } else {
            None
        }
    };
    if disconnected.is_some() && desktop.authorized(&window, &key) {
        let _ = show_recovery(
            &window,
            &desktop,
            "The managed Sandbox dashboard stopped. Reconnect to start it again.",
        );
    }
}

#[tauri::command]
async fn retry_backend(
    window: WebviewWindow,
    desktop: State<'_, Desktop>,
    key: String,
) -> Result<Option<&'static str>, &'static str> {
    if !desktop.authorized(&window, &key)
        || !window.url().is_ok_and(|url| policy::is_recovery(&url))
    {
        return Err(NO_ACCESS);
    }
    Ok(connect(&window, &desktop, &key).await.err())
}

#[tauri::command]
async fn desktop_appearance(
    window: WebviewWindow,
    desktop: State<'_, Desktop>,
    key: String,
    change: Option<appearance::Change>,
) -> Result<appearance::Preferences, &'static str> {
    if !desktop.dashboard_authorized(&window, &key) {
        return Err(NO_ACCESS);
    }
    let store = Arc::clone(&desktop.appearance);
    tauri::async_runtime::spawn_blocking(move || match change {
        Some(change) => store.set(change),
        None => Ok(store.get()),
    })
    .await
    .ok()
    .and_then(Result::ok)
    .ok_or("Desktop appearance preferences could not be saved.")
}

#[tauri::command]
async fn choose_project_directory(
    window: WebviewWindow,
    desktop: State<'_, Desktop>,
    key: String,
) -> Result<Option<String>, &'static str> {
    if !desktop.dashboard_authorized(&window, &key) {
        return Err(NO_ACCESS);
    }
    let _picking = desktop
        .picking
        .try_lock()
        .map_err(|_| "The folder picker is already open.")?;
    let (send, receive) = oneshot::channel();
    let mut dialog = window
        .dialog()
        .file()
        .set_title("Choose a Sandbox project")
        .set_parent(&window);
    if let Some(directory) = wsl_start_directory()? {
        dialog = dialog.set_directory(directory);
    }
    dialog.pick_folder(move |path| {
        let _ = send.send(path);
    });
    let path = receive
        .await
        .map_err(|_| "The native folder picker did not complete.")?;
    if !desktop.dashboard_authorized(&window, &key) {
        return Err(NO_ACCESS);
    }
    path.map(|path| {
        let path = path
            .into_path()
            .map_err(|_| "Choose a folder on the dashboard's filesystem.")?;
        project_path(&path)
    })
    .transpose()
}

#[cfg(not(target_os = "windows"))]
fn wsl_start_directory() -> Result<Option<PathBuf>, &'static str> {
    Ok(None)
}

#[cfg(not(target_os = "windows"))]
fn project_path(path: &Path) -> Result<String, &'static str> {
    path.to_str()
        .map(str::to_owned)
        .ok_or("The selected folder path must be UTF-8.")
}

#[cfg(target_os = "windows")]
fn wsl_distro() -> Result<String, &'static str> {
    std::env::var("SANDBOX_DESKTOP_WSL_DISTRO")
        .ok()
        .filter(|name| {
            !matches!(name.as_str(), "" | "." | "..")
                && name
                    .chars()
                    .all(|c| c.is_ascii_alphanumeric() || matches!(c, ' ' | '.' | '_' | '-'))
        })
        .ok_or("Set SANDBOX_DESKTOP_WSL_DISTRO to the WSL distribution running sb web.")
}

#[cfg(target_os = "windows")]
fn wsl_start_directory() -> Result<Option<PathBuf>, &'static str> {
    Ok(Some(PathBuf::from(format!(
        r"\\wsl.localhost\{}\",
        wsl_distro()?
    ))))
}

#[cfg(target_os = "windows")]
fn project_path(path: &Path) -> Result<String, &'static str> {
    use std::path::{Component, Prefix};
    let distro = wsl_distro()?;
    let invalid = "Choose a folder inside the WSL distribution running sb web.";
    let mut parts = path.components();
    if !matches!(parts.next(), Some(Component::Prefix(p)) if matches!(p.kind(),
        Prefix::UNC(server, share) | Prefix::VerbatimUNC(server, share)
        if (server.eq_ignore_ascii_case("wsl.localhost") || server.eq_ignore_ascii_case("wsl$"))
        && share.eq_ignore_ascii_case(&distro)))
        || parts.next() != Some(Component::RootDir)
    {
        return Err(invalid);
    }
    let mut linux = String::new();
    for part in parts {
        let Component::Normal(name) = part else {
            return Err(invalid);
        };
        linux.push('/');
        linux.push_str(name.to_str().ok_or(invalid)?);
    }
    if linux.is_empty() {
        linux.push('/');
    }
    Ok(linux)
}

fn open_external(url: &Url) {
    if policy::allow_external(url) {
        let _ = tauri_plugin_opener::open_url(url.as_str(), None::<&str>);
    }
}

fn launch_window(app: &AppHandle, desktop: &Desktop) -> Result<(), Box<dyn std::error::Error>> {
    let key = policy::new_token().map_err(std::io::Error::other)?;
    desktop
        .bridge_key
        .lock()
        .expect("desktop key lock")
        .clone_from(&key);
    desktop.dashboard_ready.store(false, Ordering::Release);
    let recovery = policy::recovery_url();
    let arguments = serde_json::to_string(&(
        serde_json::json!({"protocol": format!("{}:", recovery.scheme()), "host": recovery.host_str(), "pathname": recovery.path()}),
        desktop
            .dashboard()
            .map(|url| url.origin().ascii_serialization()),
        &key,
        proxy::BOOTSTRAP_PATH,
        if cfg!(target_os = "macos") {
            "darwin"
        } else {
            std::env::consts::OS
        },
    ))?;
    let script = format!("{}(...{arguments});", include_str!("bridge.js"));
    let navigation = desktop.clone();
    let window = WebviewWindowBuilder::new(app, MAIN, WebviewUrl::App("recovery.html".into()))
        .title("Sandbox")
        .inner_size(1280.0, 820.0)
        .min_inner_size(920.0, 600.0)
        .incognito(true)
        .devtools(false)
        .use_https_scheme(cfg!(target_os = "windows"))
        .on_permission_request(|_, _| PermissionResponse::Deny)
        .on_download(|_, _| false)
        .on_navigation(move |url| {
            if policy::is_recovery(url) {
                return true;
            }
            if navigation.is_dashboard_origin(url) {
                return navigation.dashboard_ready.load(Ordering::Acquire);
            }
            // A different bundled URL is never sent to an OS protocol handler.
            if url.host_str() != Some("tauri.localhost") {
                open_external(url);
            }
            false
        })
        .on_new_window(|url, _| {
            if url.host_str() != Some("tauri.localhost") {
                open_external(&url);
            }
            NewWindowResponse::Deny
        })
        .initialization_script(script)
        .build()?;
    let desktop = desktop.clone();
    tauri::async_runtime::spawn(async move {
        if let Err(reason) = connect(&window, &desktop, &key).await
            && desktop.authorized(&window, &key)
        {
            let _ = show_recovery(&window, &desktop, reason);
        }
    });
    Ok(())
}

fn focus_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window(MAIN) {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    } else if let Some(desktop) = app.try_state::<Desktop>() {
        let _ = launch_window(app, &desktop);
    }
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            focus_window(app)
        }))
        .plugin(tauri_plugin_dialog::init())
        .invoke_system(include_str!("transport.js"))
        .invoke_handler(tauri::generate_handler![
            choose_project_directory,
            desktop_appearance,
            retry_backend
        ])
        .setup(|app| {
            let desktop = Desktop::new(app.handle());
            app.manage(desktop.clone());
            launch_window(app.handle(), &desktop)
        })
        .build(tauri::generate_context!())
        .expect("build Sandbox Desktop")
        .run(|app, event| match event {
            #[cfg(target_os = "macos")]
            tauri::RunEvent::Reopen { .. } => focus_window(app),
            tauri::RunEvent::Exit => {
                if let Some(desktop) = app.try_state::<Desktop>() {
                    desktop.managed.lock().expect("managed backend lock").take();
                }
            }
            _ => {}
        });
}
