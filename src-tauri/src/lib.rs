use std::fs::{self, File};
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;

use tauri::{Emitter, LogicalPosition, Manager, RunEvent, WebviewUrl, WebviewWindowBuilder, WindowEvent};
use tauri_plugin_window_state::{AppHandleExt, StateFlags};

const ENGINE_PORT: &str = "48731";
const PYTHON_VERSION: &str = "3.12";
const MAIN_LABEL: &str = "main";
const OVERLAY_LABEL: &str = "overlay";
const OVERLAY_WIDTH: f64 = 1000.0;
const OVERLAY_HEIGHT: f64 = 400.0;
/// The height earlier versions created the overlay with, too short for several lines.
const FIRST_OVERLAY_HEIGHT: f64 = 190.0;
const OVERLAY_BOTTOM_MARGIN: f64 = 110.0;
const AREA_LABEL: &str = "area";
const SCREEN_LABEL: &str = "screen";
/// The frame's border, which lies inside the window and must stay out of the picture.
const AREA_BORDER: f64 = 3.0;
const CREATE_NO_WINDOW: u32 = 0x0800_0000;
/// Set when building the English-only installer; fixes the subtitle language for that build.
const LOCKED_TARGET: Option<&str> = option_env!("LIVE_SUBTITLES_LOCK_TARGET");
const SETUP_MESSAGE: &str =
    "Setting up the speech engine. This one-time step downloads about 2.5 GB and takes a few minutes.";

struct EngineProcess(Mutex<Option<Child>>);
struct EngineSetup(Mutex<String>);
struct Arranging(AtomicBool);
struct AreaArranging(AtomicBool);

/// Where the engine's code and its Python environment live for this build.
struct EnginePaths {
    source: PathBuf,
    python: PathBuf,
    /// Present only in installed builds, which create their environment on first run.
    install: Option<EngineInstall>,
}

struct EngineInstall {
    uv: PathBuf,
    environment: PathBuf,
    log: PathBuf,
}

fn saved_window_state() -> StateFlags {
    StateFlags::POSITION | StateFlags::SIZE
}

fn data_dir() -> PathBuf {
    if let Some(dir) = std::env::var_os("LIVE_SUBTITLES_DATA_DIR") {
        return PathBuf::from(dir);
    }
    let local = std::env::var_os("LOCALAPPDATA").map(PathBuf::from).unwrap_or_else(std::env::temp_dir);
    local.join("LiveSubtitles")
}

fn engine_paths(app: &tauri::AppHandle) -> EnginePaths {
    let python_in = |environment: &Path| environment.join("Scripts").join("python.exe");
    if cfg!(debug_assertions) {
        let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("..").join("engine");
        return EnginePaths { python: python_in(&source.join(".venv")), source, install: None };
    }
    let resources = app.path().resource_dir().unwrap_or_default();
    let environment = data_dir().join("env");
    EnginePaths {
        source: resources.join("engine"),
        python: python_in(&environment),
        install: Some(EngineInstall {
            uv: resources.join("uv.exe"),
            environment,
            log: data_dir().join("setup.log"),
        }),
    }
}

fn run_logged(command: &mut Command, log: &Path) -> Result<(), String> {
    let output = File::options().create(true).append(true).open(log).map_err(|error| error.to_string())?;
    let errors = output.try_clone().map_err(|error| error.to_string())?;
    let status = command
        .stdout(Stdio::from(output))
        .stderr(Stdio::from(errors))
        .creation_flags(CREATE_NO_WINDOW)
        .status()
        .map_err(|error| error.to_string())?;
    if status.success() { Ok(()) } else { Err(format!("exit code {:?}", status.code())) }
}

/// Builds the Python environment, or rebuilds it after an update changed the package list.
fn install_environment(paths: &EnginePaths, install: &EngineInstall) -> Result<(), String> {
    let requirements = paths.source.join("requirements.txt");
    let wanted = fs::read_to_string(&requirements).map_err(|error| error.to_string())?;
    let installed_marker = install.environment.join("requirements.installed");
    if paths.python.exists() && fs::read_to_string(&installed_marker).is_ok_and(|have| have == wanted) {
        return Ok(());
    }
    fs::create_dir_all(data_dir()).map_err(|error| error.to_string())?;
    // uv fetches its own Python, so the PC needs none installed.
    run_logged(
        Command::new(&install.uv).args(["venv", "--clear", "--python", PYTHON_VERSION]).arg(&install.environment),
        &install.log,
    )?;
    run_logged(
        Command::new(&install.uv)
            .args(["pip", "install", "--python"])
            .arg(&paths.python)
            .arg("-r")
            .arg(&requirements),
        &install.log,
    )?;
    fs::write(installed_marker, wanted).map_err(|error| error.to_string())
}

fn spawn_engine(paths: &EnginePaths) -> std::io::Result<Child> {
    Command::new(&paths.python)
        .arg(paths.source.join("server.py"))
        .args(["--port", ENGINE_PORT])
        .args(["--parent-pid", &std::process::id().to_string()])
        .args(["--lock-target", LOCKED_TARGET.unwrap_or("")])
        .current_dir(&paths.source)
        // The install folder may be read-only, so Python must not try to write caches there.
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .creation_flags(CREATE_NO_WINDOW)
        .spawn()
}

fn set_setup_message(app: &tauri::AppHandle, message: String) {
    *app.state::<EngineSetup>().0.lock().unwrap() = message;
}

/// Runs off the main thread: the first-run install takes minutes and must not freeze the window.
fn start_engine(app: tauri::AppHandle) {
    let paths = engine_paths(&app);
    if let Some(install) = &paths.install {
        set_setup_message(&app, SETUP_MESSAGE.into());
        if let Err(error) = install_environment(&paths, install) {
            let log = install.log.display();
            set_setup_message(&app, format!("Engine setup failed ({error}). Details are in {log}"));
            return;
        }
    }
    match spawn_engine(&paths) {
        Ok(engine) => {
            *app.state::<EngineProcess>().0.lock().unwrap() = Some(engine);
            set_setup_message(&app, String::new());
        }
        Err(error) => set_setup_message(&app, format!("Could not start the speech engine: {error}")),
    }
}

fn stop_engine(app: &tauri::AppHandle) {
    if let Ok(mut engine) = app.state::<EngineProcess>().0.lock() {
        if let Some(mut child) = engine.take() {
            let _ = child.kill();
        }
    }
}

fn default_overlay_position(app: &tauri::AppHandle) -> Option<LogicalPosition<f64>> {
    let monitor = app.primary_monitor().ok()??;
    let scale = monitor.scale_factor();
    let origin = monitor.position().to_logical::<f64>(scale);
    let size = monitor.size().to_logical::<f64>(scale);
    Some(LogicalPosition::new(
        origin.x + (size.width - OVERLAY_WIDTH) / 2.0,
        origin.y + size.height - OVERLAY_HEIGHT - OVERLAY_BOTTOM_MARGIN,
    ))
}

fn build_overlay(app: &tauri::AppHandle) -> Result<tauri::WebviewWindow, String> {
    let mut builder =
        WebviewWindowBuilder::new(app, OVERLAY_LABEL, WebviewUrl::App("index.html?view=overlay".into()))
            .title("Live Subtitles Overlay")
            .inner_size(OVERLAY_WIDTH, OVERLAY_HEIGHT)
            .resizable(true)
            .decorations(false)
            .transparent(true)
            .always_on_top(true)
            .skip_taskbar(true)
            .shadow(false)
            .visible(false)
            .focused(false);
    if let Some(position) = default_overlay_position(app) {
        builder = builder.position(position.x, position.y);
    }
    let window = builder
        .build()
        .map_err(|error| format!("Failed to create the overlay window: {error}"))?;
    grow_first_overlay(&window);
    // Clicks pass through to the game unless the overlay is being arranged.
    window.set_ignore_cursor_events(true).map_err(|error| error.to_string())?;
    Ok(window)
}

/// A saved overlay still at its original height is grown upward so several lines fit.
fn grow_first_overlay(window: &tauri::WebviewWindow) {
    let (Ok(size), Ok(position), Ok(scale)) = (window.inner_size(), window.outer_position(), window.scale_factor())
    else {
        return;
    };
    let logical = size.to_logical::<f64>(scale);
    if (logical.height - FIRST_OVERLAY_HEIGHT).abs() > 1.0 {
        return;
    }
    let extra = ((OVERLAY_HEIGHT - FIRST_OVERLAY_HEIGHT) * scale) as i32;
    let _ = window.set_size(tauri::LogicalSize::new(logical.width, OVERLAY_HEIGHT));
    let _ = window.set_position(tauri::PhysicalPosition::new(position.x, position.y - extra));
}

/// Creates the overlay on first show. Async because building a window in a sync command deadlocks on Windows.
#[tauri::command]
async fn set_overlay_visible(app: tauri::AppHandle, visible: bool) -> Result<(), String> {
    let window = match app.get_webview_window(OVERLAY_LABEL) {
        Some(window) => window,
        None if visible => build_overlay(&app)?,
        None => return Ok(()),
    };
    if visible {
        window.show().map_err(|error| error.to_string())?;
        window.set_always_on_top(true).map_err(|error| error.to_string())
    } else {
        window.hide().map_err(|error| error.to_string())
    }
}

#[tauri::command]
fn set_overlay_arranging(app: tauri::AppHandle, arranging: bool) -> Result<(), String> {
    app.state::<Arranging>().0.store(arranging, Ordering::SeqCst);
    if let Some(window) = app.get_webview_window(OVERLAY_LABEL) {
        window.set_ignore_cursor_events(!arranging).map_err(|error| error.to_string())?;
        app.emit_to(OVERLAY_LABEL, "arranging", arranging).map_err(|error| error.to_string())?;
    }
    if !arranging {
        app.save_window_state(saved_window_state()).map_err(|error| error.to_string())?;
    }
    Ok(())
}

/// A freshly created overlay asks for this, since it may have missed the last "arranging" event.
#[tauri::command]
fn is_overlay_arranging(app: tauri::AppHandle) -> bool {
    app.state::<Arranging>().0.load(Ordering::SeqCst)
}

fn build_area(app: &tauri::AppHandle) -> Result<tauri::WebviewWindow, String> {
    let window = WebviewWindowBuilder::new(app, AREA_LABEL, WebviewUrl::App("index.html?view=area".into()))
        .title("Live Subtitles Screen Area")
        .inner_size(720.0, 460.0)
        .resizable(true)
        .decorations(false)
        .transparent(true)
        .always_on_top(true)
        .skip_taskbar(true)
        .shadow(false)
        .visible(false)
        .focused(false)
        // Windows leaves protected windows out of screen captures, so the frame never reads itself.
        .content_protected(true)
        .build()
        .map_err(|error| format!("Failed to create the screen area frame: {error}"))?;
    let arranging = app.state::<AreaArranging>().0.load(Ordering::SeqCst);
    window.set_ignore_cursor_events(!arranging).map_err(|error| error.to_string())?;
    Ok(window)
}

fn build_screen_panel(app: &tauri::AppHandle) -> Result<tauri::WebviewWindow, String> {
    WebviewWindowBuilder::new(app, SCREEN_LABEL, WebviewUrl::App("index.html?view=screen".into()))
        .title("Screen translation")
        .inner_size(420.0, 560.0)
        .min_inner_size(260.0, 200.0)
        .always_on_top(true)
        .visible(false)
        // The panel may sit over the area it translates and must not be read back in.
        .content_protected(true)
        .build()
        .map_err(|error| format!("Failed to create the screen translation panel: {error}"))
}

/// Shows or hides the area frame, and the translation panel when that is where translations go.
#[tauri::command]
async fn set_screen_visible(app: tauri::AppHandle, visible: bool, panel: bool) -> Result<(), String> {
    let windows: [(&str, bool, fn(&tauri::AppHandle) -> Result<tauri::WebviewWindow, String>); 2] =
        [(AREA_LABEL, visible, build_area), (SCREEN_LABEL, visible && panel, build_screen_panel)];
    for (label, visible, build) in windows {
        let window = match app.get_webview_window(label) {
            Some(window) => window,
            None if visible => build(&app)?,
            None => continue,
        };
        if visible {
            window.show().map_err(|error| error.to_string())?;
        } else {
            window.hide().map_err(|error| error.to_string())?;
        }
    }
    Ok(())
}

#[tauri::command]
fn set_area_arranging(app: tauri::AppHandle, arranging: bool) -> Result<(), String> {
    app.state::<AreaArranging>().0.store(arranging, Ordering::SeqCst);
    if let Some(window) = app.get_webview_window(AREA_LABEL) {
        window.set_ignore_cursor_events(!arranging).map_err(|error| error.to_string())?;
        app.emit_to(AREA_LABEL, "area-arranging", arranging).map_err(|error| error.to_string())?;
    }
    if !arranging {
        app.save_window_state(saved_window_state()).map_err(|error| error.to_string())?;
    }
    Ok(())
}

/// Lets screenshots see the frame and panel, which are normally hidden from every screen capture.
#[tauri::command]
fn set_screen_capturable(app: tauri::AppHandle, capturable: bool) -> Result<(), String> {
    for label in [AREA_LABEL, SCREEN_LABEL] {
        if let Some(window) = app.get_webview_window(label) {
            window.set_content_protected(!capturable).map_err(|error| error.to_string())?;
        }
    }
    Ok(())
}

#[tauri::command]
fn is_area_arranging(app: tauri::AppHandle) -> bool {
    app.state::<AreaArranging>().0.load(Ordering::SeqCst)
}

/// The part of the screen inside the frame, in screen pixels: left, top, width, height.
#[tauri::command]
fn screen_area(app: tauri::AppHandle) -> Option<(i32, i32, u32, u32)> {
    let window = app.get_webview_window(AREA_LABEL)?;
    let position = window.inner_position().ok()?;
    let size = window.inner_size().ok()?;
    let border = (AREA_BORDER * window.scale_factor().ok()?).ceil() as u32;
    Some((
        position.x + border as i32,
        position.y + border as i32,
        size.width.saturating_sub(2 * border),
        size.height.saturating_sub(2 * border),
    ))
}

/// What the control window shows until the engine answers; empty once the engine has started.
#[tauri::command]
fn engine_setup_message(app: tauri::AppHandle) -> String {
    app.state::<EngineSetup>().0.lock().unwrap().clone()
}

pub fn run() {
    let app = tauri::Builder::default()
        // A second launch would start a second engine on the same port; focus the first instead.
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            if let Some(window) = app.get_webview_window(MAIN_LABEL) {
                let _ = window.unminimize();
                let _ = window.set_focus();
            }
        }))
        .plugin(
            tauri_plugin_window_state::Builder::default()
                .with_state_flags(saved_window_state())
                .build(),
        )
        .manage(EngineProcess(Mutex::new(None)))
        .manage(EngineSetup(Mutex::new(String::new())))
        .manage(Arranging(AtomicBool::new(false)))
        .manage(AreaArranging(AtomicBool::new(false)))
        .invoke_handler(tauri::generate_handler![
            set_overlay_visible,
            set_overlay_arranging,
            is_overlay_arranging,
            set_screen_visible,
            set_area_arranging,
            set_screen_capturable,
            is_area_arranging,
            screen_area,
            engine_setup_message
        ])
        .setup(|app| {
            let handle = app.handle().clone();
            std::thread::spawn(move || start_engine(handle));
            Ok(())
        })
        .on_window_event(|window, event| {
            // The hidden overlay would otherwise keep the app alive after its control window closes.
            if window.label() == MAIN_LABEL && matches!(event, WindowEvent::CloseRequested { .. }) {
                window.app_handle().exit(0);
            }
            if window.label() == AREA_LABEL && matches!(event, WindowEvent::Moved(_) | WindowEvent::Resized(_)) {
                let _ = window.app_handle().emit_to(AREA_LABEL, "area-moved", ());
            }
            // Closing the panel ends screen translation; the control window hides both windows.
            if window.label() == SCREEN_LABEL {
                if let WindowEvent::CloseRequested { api, .. } = event {
                    api.prevent_close();
                    let _ = window.app_handle().emit_to(MAIN_LABEL, "screen-panel-closed", ());
                }
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building the application");

    app.run(|app, event| {
        if let RunEvent::Exit = event {
            stop_engine(app);
        }
    });
}
