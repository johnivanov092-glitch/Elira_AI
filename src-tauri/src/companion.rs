//! Desktop companion (John 2026-10-15, variant B): a small transparent window that stays on top,
//! with Elira standing at the screen edge. The page is the same frontend bundle; it tells the
//! companion view apart by its window label. Clicks pass through everywhere except the regions the
//! page reports (her figure, bubbles, input), so the window never blocks the programs below it.
use std::sync::Mutex;
use std::time::Duration;

use base64::Engine as _;
use serde::{Deserialize, Serialize};
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, PhysicalPosition, WebviewUrl, WebviewWindow, WebviewWindowBuilder};
use tauri_plugin_global_shortcut::{Code, GlobalShortcutExt, Modifiers, Shortcut, ShortcutState};

pub const LABEL: &str = "companion";
const TITLE: &str = "Elira companion";
const WIDTH: f64 = 560.0;
const HEIGHT: f64 = 480.0;
const EXPLAIN_EVENT: &str = "companion://explain-screen";
const SELECTION_EVENT: &str = "companion://selection";
const OPEN_SESSION_EVENT: &str = "companion://open-session";
const MAX_CAPTURE_WIDTH: u32 = 1600;

/// Rectangles in logical pixels of the companion window where it takes the mouse.
#[derive(Default)]
pub struct HitRegions(Mutex<Vec<Region>>);

#[derive(Clone, Copy, Debug, Deserialize)]
pub struct Region {
    x: f64,
    y: f64,
    width: f64,
    height: f64,
}

impl Region {
    fn contains(&self, x: f64, y: f64) -> bool {
        x >= self.x && x <= self.x + self.width && y >= self.y && y <= self.y + self.height
    }
}

fn explain_shortcut() -> Shortcut {
    Shortcut::new(Some(Modifiers::CONTROL | Modifiers::SHIFT), Code::KeyE)
}

fn selection_shortcut() -> Shortcut {
    Shortcut::new(Some(Modifiers::CONTROL | Modifiers::SHIFT), Code::KeyQ)
}

/// Ctrl+Shift+E shows the companion and asks it to explain the screen.
/// Ctrl+Shift+Q hands it the text selected in the program the user is in (John 2026-12-02).
pub fn plugin() -> tauri::plugin::TauriPlugin<tauri::Wry> {
    tauri_plugin_global_shortcut::Builder::new()
        .with_handler(|app, shortcut, event| {
            if event.state() != ShortcutState::Pressed {
                return;
            }
            if *shortcut == explain_shortcut() {
                if let Some(window) = app.get_webview_window(LABEL) {
                    let _ = window.show();
                }
                let _ = app.emit_to(LABEL, EXPLAIN_EVENT, ());
            } else if *shortcut == selection_shortcut() {
                send_selection(app.clone());
            }
        })
        .build()
}

#[derive(Clone, Serialize)]
struct SelectionCapture {
    text: Option<String>,
    error: Option<String>,
}

/// Copies the selection off the UI thread, then shows it in the companion. The companion window is
/// shown only after copying: showing it first could take the focus, and Ctrl+C would go to it.
fn send_selection(app: AppHandle) {
    std::thread::spawn(move || {
        let capture = match selection::copy_selected_text() {
            Ok(text) => SelectionCapture { text, error: None },
            Err(error) => SelectionCapture { text: None, error: Some(error) },
        };
        if let Some(window) = app.get_webview_window(LABEL) {
            let _ = window.show();
        }
        let _ = app.emit_to(LABEL, SELECTION_EVENT, capture);
    });
}

#[cfg(windows)]
mod selection {
    use std::time::{Duration, Instant};

    use windows::Win32::Foundation::{GlobalFree, HANDLE, HGLOBAL};
    use windows::Win32::System::DataExchange::{
        CloseClipboard, EmptyClipboard, GetClipboardData, GetClipboardSequenceNumber, IsClipboardFormatAvailable, OpenClipboard,
        SetClipboardData,
    };
    use windows::Win32::System::Memory::{GlobalAlloc, GlobalLock, GlobalUnlock, GMEM_MOVEABLE};
    use windows::Win32::UI::Input::KeyboardAndMouse::{
        GetAsyncKeyState, SendInput, INPUT, INPUT_0, INPUT_KEYBOARD, KEYBDINPUT, KEYBD_EVENT_FLAGS, KEYEVENTF_KEYUP, VIRTUAL_KEY, VK_C,
        VK_CONTROL, VK_LWIN, VK_MENU, VK_Q, VK_RWIN, VK_SHIFT,
    };

    const CF_UNICODETEXT: u32 = 13;

    /// The text selected in the focused program. The hotkey's keys are let go first (a held Shift
    /// would turn Ctrl+C into Ctrl+Shift+C), Ctrl+C is pressed for that program, and the clipboard's
    /// previous text is put back. None when the program copied nothing.
    pub fn copy_selected_text() -> Result<Option<String>, String> {
        wait_keys_released(&[VK_SHIFT, VK_CONTROL, VK_MENU, VK_LWIN, VK_RWIN, VK_Q], Duration::from_millis(1500));
        let previous = read_text().ok().flatten();
        let before = unsafe { GetClipboardSequenceNumber() };
        press_copy()?;
        let deadline = Instant::now() + Duration::from_millis(800);
        while unsafe { GetClipboardSequenceNumber() } == before {
            if Instant::now() >= deadline {
                return Ok(None);
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        std::thread::sleep(Duration::from_millis(40));
        let copied = read_text()?;
        if let Some(previous) = previous {
            let _ = write_text(&previous);
        }
        Ok(copied.filter(|text| !text.trim().is_empty()))
    }

    fn wait_keys_released(keys: &[VIRTUAL_KEY], limit: Duration) {
        let deadline = Instant::now() + limit;
        while Instant::now() < deadline && keys.iter().any(|key| unsafe { GetAsyncKeyState(i32::from(key.0)) } < 0) {
            std::thread::sleep(Duration::from_millis(15));
        }
    }

    fn key(code: VIRTUAL_KEY, up: bool) -> INPUT {
        INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: code,
                    wScan: 0,
                    dwFlags: if up { KEYEVENTF_KEYUP } else { KEYBD_EVENT_FLAGS(0) },
                    time: 0,
                    dwExtraInfo: 0,
                },
            },
        }
    }

    fn press_copy() -> Result<(), String> {
        let inputs = [key(VK_CONTROL, false), key(VK_C, false), key(VK_C, true), key(VK_CONTROL, true)];
        let sent = unsafe { SendInput(&inputs, std::mem::size_of::<INPUT>() as i32) };
        if sent as usize == inputs.len() {
            Ok(())
        } else {
            Err("Windows не дала нажать Ctrl+C в этой программе (она запущена от администратора?)".into())
        }
    }

    /// The clipboard is open while this lives; another program may hold it for a moment.
    struct OpenedClipboard;

    impl OpenedClipboard {
        fn open() -> Result<Self, String> {
            for _ in 0..10 {
                if unsafe { OpenClipboard(None) }.is_ok() {
                    return Ok(Self);
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            Err("буфер обмена занят другой программой".into())
        }
    }

    impl Drop for OpenedClipboard {
        fn drop(&mut self) {
            let _ = unsafe { CloseClipboard() };
        }
    }

    fn read_text() -> Result<Option<String>, String> {
        let _clipboard = OpenedClipboard::open()?;
        unsafe {
            if IsClipboardFormatAvailable(CF_UNICODETEXT).is_err() {
                return Ok(None);
            }
            let Ok(handle) = GetClipboardData(CF_UNICODETEXT) else { return Ok(None) };
            let global = HGLOBAL(handle.0);
            let pointer = GlobalLock(global) as *const u16;
            if pointer.is_null() {
                return Ok(None);
            }
            let mut length = 0;
            while *pointer.add(length) != 0 {
                length += 1;
            }
            let text = String::from_utf16_lossy(std::slice::from_raw_parts(pointer, length));
            let _ = GlobalUnlock(global);
            Ok(Some(text))
        }
    }

    fn write_text(text: &str) -> Result<(), String> {
        let wide: Vec<u16> = text.encode_utf16().chain(std::iter::once(0)).collect();
        let _clipboard = OpenedClipboard::open()?;
        unsafe {
            EmptyClipboard().map_err(|error| error.to_string())?;
            let global = GlobalAlloc(GMEM_MOVEABLE, wide.len() * 2).map_err(|error| error.to_string())?;
            let pointer = GlobalLock(global) as *mut u16;
            if pointer.is_null() {
                let _ = GlobalFree(Some(global));
                return Err("не удалось занять память для буфера обмена".into());
            }
            std::ptr::copy_nonoverlapping(wide.as_ptr(), pointer, wide.len());
            let _ = GlobalUnlock(global);
            if let Err(error) = SetClipboardData(CF_UNICODETEXT, Some(HANDLE(global.0))) {
                let _ = GlobalFree(Some(global));
                return Err(error.to_string());
            }
        }
        Ok(())
    }
}

#[cfg(not(windows))]
mod selection {
    pub fn copy_selected_text() -> Result<Option<String>, String> {
        Err("выделенный текст пока работает только в Windows".into())
    }
}

pub fn setup(app: &tauri::App) -> tauri::Result<()> {
    // The application tray must remain available even if the optional companion cannot open.
    tray(app)?;
    let window = WebviewWindowBuilder::new(app, LABEL, WebviewUrl::App("index.html".into()))
        .title(TITLE)
        .inner_size(WIDTH, HEIGHT)
        .resizable(false)
        .decorations(false)
        .transparent(true)
        .shadow(false)
        .always_on_top(true)
        .skip_taskbar(true)
        .focused(false)
        .visible(false)
        // Files dropped on the spark reach the page as ordinary HTML drops (with their contents).
        .disable_drag_drop_handler()
        .build()?;
    place_bottom_right(&window);
    let _ = window.set_ignore_cursor_events(true);
    let _ = window.show();
    for (shortcut, name) in [(explain_shortcut(), "Ctrl+Shift+E"), (selection_shortcut(), "Ctrl+Shift+Q")] {
        if let Err(error) = app.global_shortcut().register(shortcut) {
            eprintln!("[Elira] {name} is not available: {error}");
        }
    }
    start_hit_test(app.handle().clone());
    Ok(())
}

fn place_bottom_right(window: &WebviewWindow) {
    let Ok(Some(monitor)) = window.primary_monitor() else { return };
    let scale = monitor.scale_factor();
    let area = monitor.work_area();
    let x = area.position.x + area.size.width as i32 - ((WIDTH + 8.0) * scale) as i32;
    let y = area.position.y + area.size.height as i32 - (HEIGHT * scale) as i32;
    let _ = window.set_position(PhysicalPosition::new(x, y));
}

fn tray(app: &tauri::App) -> tauri::Result<()> {
    let open = MenuItem::with_id(app, "open-main", "Открыть Elira", true, None::<&str>)?;
    let helpnet = MenuItem::with_id(app, "open-helpnet", "Открыть Helpnet", true, None::<&str>)?;
    let toggle = MenuItem::with_id(app, "companion-toggle", "Показать или спрятать Элиру", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit-elira", "Закрыть Elira", true, None::<&str>)?;
    let menu = Menu::with_items(
        app,
        &[&open, &helpnet, &PredefinedMenuItem::separator(app)?, &toggle, &PredefinedMenuItem::separator(app)?, &quit],
    )?;
    let mut builder = TrayIconBuilder::with_id("elira")
        .tooltip("Elira")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id().as_ref() {
            "open-main" => show_main(app),
            "open-helpnet" => {
                if let Err(error) = crate::show_helpnet_window(app) {
                    eprintln!("[Elira] Could not open Helpnet from tray: {error}");
                }
            },
            "companion-toggle" => toggle_companion(app),
            "quit-elira" => quit_app(app),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = event {
                show_main(tray.app_handle());
            }
        });
    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }
    builder.build(app)?;
    Ok(())
}

/// Helpnet has its own visible restore target instead of relying on Elira's tray menu.
pub fn ensure_helpnet_tray(app: &AppHandle) -> tauri::Result<()> {
    if app.tray_by_id("helpnet").is_some() {
        return Ok(());
    }
    let open = MenuItem::with_id(app, "restore-helpnet", "Открыть Helpnet", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "close-helpnet", "Закрыть Helpnet", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&open, &PredefinedMenuItem::separator(app)?, &quit])?;
    TrayIconBuilder::with_id("helpnet")
        .tooltip("Helpnet")
        .icon(tauri::include_image!("icons/helpnet.png"))
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id().as_ref() {
            "restore-helpnet" => {
                if let Err(error) = crate::show_helpnet_window(app) {
                    eprintln!("[Helpnet] Could not restore the window from tray: {error}");
                }
            },
            "close-helpnet" => close_helpnet(app),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = event {
                if let Err(error) = crate::show_helpnet_window(tray.app_handle()) {
                    eprintln!("[Helpnet] Could not restore the window from tray: {error}");
                }
            }
        })
        .build(app)?;
    Ok(())
}

/// Closes the Helpnet window and its tray icon; Elira keeps running. The Helpnet server is its own
/// scheduled task and does not depend on this window, so none of Helpnet's work stops here.
/// «Открыть Helpnet» in Elira's tray brings both back.
fn close_helpnet(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("helpnet") {
        // destroy() skips CloseRequested, which for Helpnet only hides the window.
        if let Err(error) = window.destroy() {
            eprintln!("[Helpnet] Could not close the window: {error}");
        }
    }
    let _ = app.remove_tray_by_id("helpnet");
}

/// Quits the whole application the same way as closing the main window: its Destroyed handler
/// stops the backend this process started and exits.
fn quit_app(app: &AppHandle) {
    let destroyed = app.get_webview_window("main").map(|window| window.destroy());
    if !matches!(destroyed, Some(Ok(()))) {
        app.exit(0);
    }
}

fn toggle_companion(app: &AppHandle) {
    if let Some(window) = app.get_webview_window(LABEL) {
        if window.is_visible().unwrap_or(false) {
            let _ = window.hide();
        } else {
            let _ = window.show();
        }
    }
}

pub fn restore_window(window: &WebviewWindow) -> tauri::Result<()> {
    window.set_skip_taskbar(false)?;
    window.unminimize()?;
    window.show()?;
    window.set_focus()
}

pub fn show_main(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        if let Err(error) = restore_window(&window) {
            eprintln!("[Elira] Could not restore the main window: {error}");
        }
    }
}

/// Clicks go through the window except over the regions the page reported.
fn start_hit_test(app: AppHandle) {
    std::thread::spawn(move || {
        let mut passing = true;
        loop {
            std::thread::sleep(Duration::from_millis(40));
            let Some(window) = app.get_webview_window(LABEL) else { break };
            if !window.is_visible().unwrap_or(false) {
                continue;
            }
            let (Ok(cursor), Ok(origin), Ok(scale)) = (window.cursor_position(), window.outer_position(), window.scale_factor()) else {
                continue;
            };
            let x = (cursor.x - f64::from(origin.x)) / scale;
            let y = (cursor.y - f64::from(origin.y)) / scale;
            let inside = app
                .state::<HitRegions>()
                .0
                .lock()
                .map(|regions| regions.iter().any(|region| region.contains(x, y)))
                .unwrap_or(false);
            if inside == passing {
                passing = !inside;
                let _ = window.set_ignore_cursor_events(passing);
            }
        }
    });
}

#[tauri::command]
pub fn companion_set_regions(regions: Vec<Region>, state: tauri::State<HitRegions>) {
    if let Ok(mut current) = state.0.lock() {
        *current = regions;
    }
}

#[tauri::command]
pub fn companion_open_main(app: AppHandle, session_id: Option<String>) {
    show_main(&app);
    if let Some(id) = session_id {
        let _ = app.emit_to("main", OPEN_SESSION_EVENT, id);
    }
}

/// «Открыть Helpnet» on the companion's signal about new Helpnet alerts.
#[tauri::command]
pub fn companion_open_helpnet(app: AppHandle) -> Result<(), String> {
    crate::show_helpnet_window(&app)
}

#[derive(Serialize)]
pub struct Capture {
    image_base64: String,
    title: String,
    app_name: String,
    width: u32,
    height: u32,
    source: &'static str,
}

/// A snapshot of the window the user is looking at (or the primary screen), as PNG.
#[tauri::command]
pub async fn companion_capture() -> Result<Capture, String> {
    tauri::async_runtime::spawn_blocking(capture_target)
        .await
        .map_err(|e| e.to_string())?
}

#[derive(Debug)]
pub struct Candidate {
    pub index: usize,
    pub own: bool,
    pub title: String,
    pub focused: bool,
    pub minimized: bool,
    pub width: u32,
    pub height: u32,
}

/// The focused window, else the topmost real one (windows come in z-order); never the companion.
pub fn pick_window(candidates: &[Candidate]) -> Option<usize> {
    let real = |c: &&Candidate| {
        !c.own && !c.minimized && c.width >= 200 && c.height >= 120
            && !c.title.trim().is_empty() && c.title != "Program Manager"
    };
    candidates
        .iter()
        .filter(real)
        .find(|c| c.focused)
        .or_else(|| candidates.iter().find(real))
        .map(|c| c.index)
}

fn capture_target() -> Result<Capture, String> {
    let own_pid = std::process::id();
    let windows = xcap::Window::all().map_err(|e| format!("window list: {e}"))?;
    let candidates: Vec<Candidate> = windows
        .iter()
        .enumerate()
        .map(|(index, window)| {
            let title = window.title().unwrap_or_default();
            Candidate {
                index,
                own: window.pid().map(|pid| pid == own_pid).unwrap_or(false) && title == TITLE,
                title,
                focused: window.is_focused().unwrap_or(false),
                minimized: window.is_minimized().unwrap_or(true),
                width: window.width().unwrap_or(0),
                height: window.height().unwrap_or(0),
            }
        })
        .collect();
    if let Some(index) = pick_window(&candidates) {
        let window = &windows[index];
        let image = window.capture_image().map_err(|e| format!("window capture: {e}"))?;
        return encode(image, window.title().unwrap_or_default(), window.app_name().unwrap_or_default(), "window");
    }
    let monitor = xcap::Monitor::all()
        .map_err(|e| format!("monitor list: {e}"))?
        .into_iter()
        .find(|monitor| monitor.is_primary().unwrap_or(false))
        .ok_or("no primary monitor")?;
    let image = monitor.capture_image().map_err(|e| format!("screen capture: {e}"))?;
    encode(image, String::new(), String::new(), "screen")
}

fn encode(image: xcap::image::RgbaImage, title: String, app_name: String, source: &'static str) -> Result<Capture, String> {
    use xcap::image::{imageops::FilterType, DynamicImage, ImageFormat};
    let mut image = DynamicImage::ImageRgba8(image);
    if image.width() > MAX_CAPTURE_WIDTH {
        image = image.resize(MAX_CAPTURE_WIDTH, u32::MAX, FilterType::Triangle);
    }
    let mut png = Vec::new();
    image
        .write_to(&mut std::io::Cursor::new(&mut png), ImageFormat::Png)
        .map_err(|e| format!("png: {e}"))?;
    Ok(Capture {
        image_base64: base64::engine::general_purpose::STANDARD.encode(&png),
        title,
        app_name,
        width: image.width(),
        height: image.height(),
        source,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn candidate(index: usize, title: &str, focused: bool) -> Candidate {
        Candidate { index, own: false, title: title.into(), focused, minimized: false, width: 1200, height: 800 }
    }

    #[test]
    fn focused_window_wins_over_z_order() {
        let list = [candidate(0, "Notepad", false), candidate(1, "docs.python.org", true)];
        assert_eq!(pick_window(&list), Some(1));
    }

    #[test]
    fn companion_tiny_untitled_and_desktop_windows_are_skipped() {
        let mut own = candidate(0, TITLE, true);
        own.own = true;
        let mut tiny = candidate(1, "Tooltip", false);
        tiny.width = 80;
        let list = [own, tiny, candidate(2, "", false), candidate(3, "Program Manager", false), candidate(4, "Excel", false)];
        assert_eq!(pick_window(&list), Some(4));
    }

    #[test]
    fn companion_may_open_links_of_an_answer_in_the_browser() {
        // Without these the page's openUrl is refused and a click on a link does nothing (John 2026-12-02).
        let capability: serde_json::Value = serde_json::from_str(include_str!("../capabilities/companion.json")).unwrap();
        let permissions = capability["permissions"].as_array().unwrap();
        for needed in ["opener:allow-open-url", "opener:allow-default-urls"] {
            assert!(permissions.iter().any(|permission| permission == needed), "{needed} is missing");
        }
    }

    #[test]
    fn regions_take_the_mouse_only_inside() {
        let region = Region { x: 10.0, y: 20.0, width: 100.0, height: 50.0 };
        assert!(region.contains(10.0, 20.0) && region.contains(110.0, 70.0));
        assert!(!region.contains(9.0, 20.0) && !region.contains(50.0, 71.0));
    }
}
