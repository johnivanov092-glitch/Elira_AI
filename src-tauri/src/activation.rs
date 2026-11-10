//! Visibility-only secondary-instance relay. It never starts a backend or companion.
use serde::Serialize;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};
use tauri::Manager;

const MAGIC: &str = "EliraDesktopActivation";
const VERSION: u8 = 1;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Target {
    Main,
    Helpnet,
}

#[derive(Debug, PartialEq, Eq)]
pub struct Request {
    pub target: Target,
    pub nonce: String,
}

pub fn parse(args: &[String]) -> Result<Option<Request>, String> {
    if !args.iter().skip(1).any(|arg| arg == "--activate-only") {
        return Ok(None);
    }
    if args.len() != 6
        || args[1] != "--activate-only"
        || args[2] != "--target"
        || args[4] != "--nonce"
    {
        return Err("Invalid activation argument shape".into());
    }
    let target = match args[3].as_str() {
        "main" => Target::Main,
        "helpnet" => Target::Helpnet,
        _ => return Err("Activation target must be main or helpnet".into()),
    };
    if !valid_nonce(&args[5]) {
        return Err("Activation nonce must be 32 lowercase hex characters".into());
    }
    Ok(Some(Request {
        target,
        nonce: args[5].clone(),
    }))
}

fn valid_nonce(nonce: &str) -> bool {
    nonce.len() == 32
        && nonce
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

pub fn plugin() -> tauri::plugin::TauriPlugin<tauri::Wry> {
    tauri_plugin_single_instance::init(|app, args, _cwd| match parse(&args) {
        Ok(Some(request)) => {
            let result = match request.target {
                Target::Main => app
                    .get_webview_window("main")
                    .ok_or("Main window is unavailable".into())
                    .and_then(|window| {
                        crate::companion::restore_window(&window).map_err(|error| error.to_string())
                    }),
                Target::Helpnet => crate::show_helpnet_window(app),
            };
            if let Err(error) = acknowledge(&request, result) {
                eprintln!("[Elira] Activation acknowledgement failed: {error}");
            }
        }
        Ok(None) => crate::companion::show_main(app),
        Err(error) => eprintln!("[Elira] Activation rejected: {error}"),
    })
}

pub fn clear_activation_windows(context: &mut tauri::Context<tauri::Wry>) {
    context.config_mut().app.windows.clear();
}

pub fn run_activation_only() -> tauri::Result<()> {
    let mut context = tauri::generate_context!();
    clear_activation_windows(&mut context);
    // The vendor plugin forwards to an existing instance before setup. If there
    // is no receiver, this branch has no user windows and exits with code3.
    tauri::Builder::default()
        .plugin(plugin())
        .setup(|app| {
            app.handle().exit(3);
            Ok(())
        })
        .run(context)
}

pub fn plain_path(path: &Path) -> Result<(), String> {
    if !path.is_absolute() {
        return Err("Activation path must be absolute".into());
    }
    #[cfg(target_os = "windows")]
    if let Some(std::path::Component::Prefix(prefix)) = path.components().next() {
        if !matches!(
            prefix.kind(),
            std::path::Prefix::Disk(_) | std::path::Prefix::VerbatimDisk(_)
        ) {
            return Err("Activation path must use a local drive".into());
        }
    }
    for component in path.ancestors() {
        match fs::symlink_metadata(component) {
            Ok(metadata) => {
                #[cfg(target_os = "windows")]
                let reparse = {
                    use std::os::windows::fs::MetadataExt;
                    metadata.file_attributes() & 0x400 != 0
                };
                #[cfg(not(target_os = "windows"))]
                let reparse = metadata.file_type().is_symlink();
                if reparse {
                    return Err("Activation path contains a link/reparse point".into());
                }
            }
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => return Err(format!("Activation path cannot be inspected: {error}")),
        }
    }
    Ok(())
}

#[cfg(target_os = "windows")]
pub fn registered_path(name: &str) -> Result<PathBuf, String> {
    use std::os::windows::ffi::OsStringExt;
    use windows::core::PCWSTR;
    use windows::Win32::System::Registry::{
        RegGetValueW, HKEY_LOCAL_MACHINE, RRF_RT_REG_SZ, RRF_SUBKEY_WOW6464KEY,
    };
    if !matches!(name, "Data" | "Platform") {
        return Err("Unsupported Foundation path binding".into());
    }
    let key: Vec<u16> = "SOFTWARE\\Elira\\EliraFoundation\0"
        .encode_utf16()
        .collect();
    let value: Vec<u16> = name.encode_utf16().chain(Some(0)).collect();
    let flags = RRF_RT_REG_SZ | RRF_SUBKEY_WOW6464KEY;
    let mut size = 0;
    unsafe {
        RegGetValueW(
            HKEY_LOCAL_MACHINE,
            PCWSTR(key.as_ptr()),
            PCWSTR(value.as_ptr()),
            flags,
            None,
            None,
            Some(&mut size),
        )
    }
    .ok()
    .map_err(|error| format!("Foundation path lookup failed: {error}"))?;
    if size == 0 || size > 65536 || size % 2 != 0 {
        return Err("Invalid Foundation path length".into());
    }
    let mut buffer = vec![0u16; size as usize / 2];
    unsafe {
        RegGetValueW(
            HKEY_LOCAL_MACHINE,
            PCWSTR(key.as_ptr()),
            PCWSTR(value.as_ptr()),
            flags,
            None,
            Some(buffer.as_mut_ptr().cast()),
            Some(&mut size),
        )
    }
    .ok()
    .map_err(|error| format!("Foundation path lookup failed: {error}"))?;
    let length = buffer
        .iter()
        .position(|value| *value == 0)
        .ok_or("Unterminated Foundation path")?;
    let path = PathBuf::from(std::ffi::OsString::from_wide(&buffer[..length]));
    plain_path(&path)?;
    Ok(path)
}

#[cfg(not(target_os = "windows"))]
pub fn registered_path(_name: &str) -> Result<PathBuf, String> {
    Err("Foundation activation is Windows-only".into())
}

fn ack_path(data: &Path, nonce: &str) -> Result<PathBuf, String> {
    if !valid_nonce(nonce) || !data.is_dir() {
        return Err("Invalid activation data/nonce".into());
    }
    plain_path(data)?;
    let directory = data.join(".activation");
    plain_path(&directory)?;
    fs::create_dir_all(&directory).map_err(|error| error.to_string())?;
    plain_path(&directory)?;
    Ok(directory.join(format!("{nonce}.json")))
}

#[derive(Serialize)]
struct Acknowledgement<'a> {
    magic: &'static str,
    version: u8,
    nonce: &'a str,
    target: Target,
    ui_pid: u32,
    created_unix_ms: u128,
    ok: bool,
    error: Option<String>,
}

fn acknowledge(request: &Request, result: Result<(), String>) -> Result<(), String> {
    let path = ack_path(&registered_path("Data")?, &request.nonce)?;
    let ack = Acknowledgement {
        magic: MAGIC,
        version: VERSION,
        nonce: &request.nonce,
        target: request.target,
        ui_pid: std::process::id(),
        created_unix_ms: SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(|error| error.to_string())?
            .as_millis(),
        ok: result.is_ok(),
        error: result.err(),
    };
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(path)
        .map_err(|error| error.to_string())?;
    file.write_all(&serde_json::to_vec(&ack).map_err(|error| error.to_string())?)
        .map_err(|error| error.to_string())?;
    file.sync_all().map_err(|error| error.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    fn arguments(target: &str, nonce: &str) -> Vec<String> {
        [
            "elira.exe",
            "--activate-only",
            "--target",
            target,
            "--nonce",
            nonce,
        ]
        .map(str::to_owned)
        .to_vec()
    }
    #[test]
    fn activation_accepts_only_bounded_target_and_nonce() {
        let nonce = "0123456789abcdef0123456789abcdef";
        assert_eq!(
            parse(&arguments("helpnet", nonce)).unwrap().unwrap().target,
            Target::Helpnet
        );
        assert!(parse(&arguments("powershell", nonce)).is_err());
        assert!(parse(&arguments("main", "../outside")).is_err());
        assert!(parse(&arguments("main", "A123456789abcdef0123456789abcdef")).is_err());
        let mut extra = arguments("main", nonce);
        extra.push("--execute".into());
        assert!(parse(&extra).is_err());
        assert!(parse(&["elira.exe".into()]).unwrap().is_none());
    }
    #[test]
    fn activation_only_context_has_no_user_windows() {
        let mut context = tauri::generate_context!();
        assert!(!context.config().app.windows.is_empty());
        clear_activation_windows(&mut context);
        assert!(context.config().app.windows.is_empty());
    }
    #[test]
    fn marker_matches_compiled_activation_protocol() {
        let marker: serde_json::Value =
            serde_json::from_str(include_str!("../activation.json")).unwrap();
        assert_eq!(
            marker,
            serde_json::json!({"magic": MAGIC, "version": VERSION})
        );
        assert!(plain_path(Path::new("relative/.activation")).is_err());
    }
}
