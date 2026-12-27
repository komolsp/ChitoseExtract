use std::{
    ffi::{OsString, c_void},
    io, ptr,
};

use winreg::{
    RegKey,
    enums::{HKEY_CURRENT_USER, KEY_READ, KEY_SET_VALUE},
};

const VERB: &str = r"Software\Classes\*\shell\ChitoseExtract.GPUI.Open";
pub const OPEN_ARGUMENT: &str = "--shell-open";

#[link(name = "shell32")]
unsafe extern "system" {
    fn SHChangeNotify(event: i32, flags: u32, item1: *const c_void, item2: *const c_void);
}

pub fn enabled() -> io::Result<bool> {
    let user = RegKey::predef(HKEY_CURRENT_USER);
    match user.open_subkey(format!(r"{VERB}\command")) {
        Ok(_) => Ok(true),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error),
    }
}

fn menu_values() -> io::Result<(OsString, OsString)> {
    let mut executable = OsString::from("\"");
    executable.push(std::env::current_exe()?);
    executable.push("\"");
    let mut command = executable.clone();
    command.push(format!(" {OPEN_ARGUMENT} \"%1\""));
    executable.push(",0");
    Ok((command, executable))
}

pub fn add_missing_icon() -> io::Result<()> {
    let user = RegKey::predef(HKEY_CURRENT_USER);
    let verb = match user.open_subkey_with_flags(VERB, KEY_READ | KEY_SET_VALUE) {
        Ok(verb) => verb,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error),
    };
    match verb.get_raw_value("Icon") {
        Ok(_) => return Ok(()),
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error),
    }
    let (command, icon) = menu_values()?;
    let registered: OsString = verb.open_subkey("command")?.get_value("")?;
    if registered == command {
        verb.set_value("Icon", &icon)?;
        notify_explorer();
    }
    Ok(())
}

pub fn set_enabled(enabled: bool) -> io::Result<()> {
    let user = RegKey::predef(HKEY_CURRENT_USER);
    if enabled {
        let (command, icon) = menu_values()?;
        let (verb, _) = user.create_subkey(VERB)?;
        let result = (|| {
            verb.set_value("MUIVerb", &"用千岁解压打开")?;
            verb.set_value("Icon", &icon)?;
            let (key, _) = verb.create_subkey("command")?;
            key.set_value("", &command)
        })();
        if let Err(error) = result {
            drop(verb);
            let _ = user.delete_subkey_all(VERB);
            return Err(error);
        }
    } else {
        let removed = user.delete_subkey_all(VERB);
        match removed {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }
    }
    notify_explorer();
    Ok(())
}

fn notify_explorer() {
    // SHCNE_ASSOCCHANGED / SHCNF_IDLIST
    unsafe { SHChangeNotify(0x0800_0000, 0, ptr::null(), ptr::null()) };
}
