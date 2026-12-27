use std::{
    ffi::c_void,
    fs,
    hash::{DefaultHasher, Hash, Hasher},
    io,
    path::{Path, PathBuf},
    ptr,
};

type Handle = *mut c_void;

#[link(name = "kernel32")]
unsafe extern "system" {
    fn CreateMutexW(attributes: *const c_void, owner: i32, name: *const u16) -> Handle;
    fn GetLastError() -> u32;
    fn CloseHandle(handle: Handle) -> i32;
    fn ProcessIdToSessionId(process_id: u32, session_id: *mut u32) -> i32;
}

#[link(name = "user32")]
unsafe extern "system" {
    fn FindWindowW(class: *const u16, title: *const u16) -> Handle;
    fn IsIconic(window: Handle) -> i32;
    fn ShowWindow(window: Handle, command: i32) -> i32;
    fn SetForegroundWindow(window: Handle) -> i32;
    fn FlashWindow(window: Handle, invert: i32) -> i32;
    fn MessageBoxW(window: Handle, text: *const u16, title: *const u16, style: u32) -> i32;
}

pub fn open_requests_dir() -> Option<PathBuf> {
    let mut session = 0;
    if unsafe { ProcessIdToSessionId(std::process::id(), &mut session) } == 0 {
        return None;
    }
    Some(crate::profile_root()?.join(format!("open-requests-{session}")))
}

pub fn forward_paths(paths: &[PathBuf]) -> io::Result<()> {
    let directory =
        open_requests_dir().ok_or_else(|| io::Error::other("无法定位当前会话的配置目录"))?;
    fs::create_dir_all(&directory)?;
    let mut file = tempfile::Builder::new().tempfile_in(directory)?;
    serde_json::to_writer(file.as_file_mut(), paths)?;
    // The running instance only reads complete, published requests.
    let ready = file.path().with_extension("json");
    file.persist_noclobber(ready).map_err(|error| error.error)?;
    Ok(())
}

pub fn take_paths(directory: &Path) -> Vec<PathBuf> {
    let Ok(entries) = fs::read_dir(directory) else {
        return Vec::new();
    };
    let mut paths = Vec::new();
    for entry in entries.flatten() {
        let path = entry.path();
        if path
            .extension()
            .is_some_and(|extension| extension == "json")
            && let Ok(bytes) = fs::read(&path)
            && fs::remove_file(path).is_ok()
            && let Ok(request) = serde_json::from_slice::<Vec<PathBuf>>(&bytes)
        {
            paths.extend(request);
        }
    }
    paths
}

pub fn show_open_error(error: io::Error) {
    let title: Vec<u16> = "千岁解压".encode_utf16().chain([0]).collect();
    let message: Vec<u16> = format!("无法将文件交给千岁解压：{error}")
        .encode_utf16()
        .chain([0])
        .collect();
    unsafe { MessageBoxW(ptr::null_mut(), message.as_ptr(), title.as_ptr(), 0x10) };
}

pub struct InstanceGuard(Handle);

impl InstanceGuard {
    pub fn acquire() -> Option<Self> {
        let mut name = String::from("Local\\ChitoseExtract.GPUI.SingleInstance");
        if let Some(profile) = std::env::var_os("CHITOSE_GPUI_PROFILE").filter(|p| !p.is_empty()) {
            let mut hasher = DefaultHasher::new();
            profile.to_string_lossy().to_lowercase().hash(&mut hasher);
            name.push_str(&format!(".{:016x}", hasher.finish()));
        }
        let name: Vec<u16> = name.encode_utf16().chain([0]).collect();
        // The process owns one handle for the lifetime of its window.
        let handle = unsafe { CreateMutexW(ptr::null(), 0, name.as_ptr()) };
        let previous = unsafe { GetLastError() } == 183; // ERROR_ALREADY_EXISTS
        if handle.is_null() {
            return Some(Self(handle));
        }
        if !previous {
            return Some(Self(handle));
        }

        let title: Vec<u16> = "千岁解压".encode_utf16().chain([0]).collect();
        unsafe {
            CloseHandle(handle);
            let window = FindWindowW(ptr::null(), title.as_ptr());
            if !window.is_null() {
                if IsIconic(window) != 0 {
                    ShowWindow(window, 9); // SW_RESTORE
                }
                if SetForegroundWindow(window) == 0 {
                    FlashWindow(window, 1);
                }
            }
        }
        None
    }
}

impl Drop for InstanceGuard {
    fn drop(&mut self) {
        if !self.0.is_null() {
            unsafe {
                CloseHandle(self.0);
            }
        }
    }
}
