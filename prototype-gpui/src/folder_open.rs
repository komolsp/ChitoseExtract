use std::{ffi::c_void, fs, io, os::windows::ffi::OsStrExt, path::Path, ptr};

#[link(name = "shell32")]
unsafe extern "system" {
    fn ShellExecuteW(
        window: *mut c_void,
        verb: *const u16,
        item: *const u16,
        arguments: *const u16,
        directory: *const u16,
        show: i32,
    ) -> isize;
}

#[link(name = "ole32")]
unsafe extern "system" {
    fn CoInitializeEx(reserved: *mut c_void, flags: u32) -> i32;
    fn CoUninitialize();
}

pub fn open(path: &Path) -> io::Result<()> {
    let path_wide: Vec<_> = path.as_os_str().encode_wide().collect();
    if path_wide.contains(&0) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid folder path",
        ));
    }
    fs::create_dir_all(path)?;
    let item: Vec<_> = path_wide.into_iter().chain([0]).collect();

    // Some folder handlers require an STA, including Shell extensions.
    const COINIT_APARTMENTTHREADED: u32 = 0x2;
    const COINIT_DISABLE_OLE1DDE: u32 = 0x4;
    let apartment = unsafe {
        CoInitializeEx(
            ptr::null_mut(),
            COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE,
        )
    };
    if apartment < 0 {
        return Err(io::Error::from_raw_os_error(apartment));
    }

    // A null verb lets Windows choose the registered default for the folder.
    const SW_SHOWNORMAL: i32 = 1;
    let result = unsafe {
        ShellExecuteW(
            ptr::null_mut(),
            ptr::null(),
            item.as_ptr(),
            ptr::null(),
            ptr::null(),
            SW_SHOWNORMAL,
        )
    };
    unsafe { CoUninitialize() };
    if result > 32 {
        Ok(())
    } else {
        Err(io::Error::other(format!(
            "Windows ShellExecuteW 错误 {result}"
        )))
    }
}
