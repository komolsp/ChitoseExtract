use std::collections::BTreeMap;
use std::io::{self, BufRead, BufReader, Write};
use std::os::windows::process::CommandExt;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};

use async_channel::{Receiver, Sender};
use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Deserialize)]
pub struct SettingField {
    pub section: String,
    pub key: String,
    pub label: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    pub kind: String,
    pub value: Value,
    #[serde(default)]
    pub choices: Vec<(String, String)>,
}

#[derive(Deserialize, Serialize, Clone)]
pub struct TemplateField {
    pub key: String,
    pub label: String,
    pub enabled: bool,
    pub brackets: String,
    pub wrappable: bool,
}

#[derive(Deserialize)]
pub struct SettingsData {
    pub fields: Vec<SettingField>,
    pub template: Vec<TemplateField>,
    pub language_choices: Vec<(String, String)>,
    #[serde(default)]
    pub filter_extensions: FilterExtensions,
}

#[derive(Default, Deserialize, Serialize)]
pub struct FilterExtensions {
    pub appended_keywords: BTreeMap<String, Vec<String>>,
    pub custom_rules: Vec<CustomFilterRule>,
}

#[derive(Deserialize, Serialize)]
pub struct CustomFilterRule {
    pub name: String,
    pub kind: FilterMatchKind,
    pub terms: Vec<String>,
    pub enabled: bool,
}

#[derive(Clone, Copy, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum FilterMatchKind {
    #[default]
    Keyword,
    Suffix,
}

#[derive(Deserialize, Serialize, Clone, PartialEq, Eq)]
pub struct PasswordRow {
    pub password: String,
    pub add_date: String,
    pub hit_count: i64,
    pub last_hit_date: String,
}

#[derive(Serialize)]
pub struct Item {
    pub id: usize,
    pub path: PathBuf,
    pub note: String,
}

#[derive(Serialize)]
pub struct TypeItem {
    pub id: usize,
    pub path: PathBuf,
    pub token: u64,
}

#[derive(Serialize)]
#[serde(tag = "command", rename_all = "snake_case")]
pub enum Request {
    Inspect,
    Clear,
    InspectFiles {
        items: Vec<TypeItem>,
        deep: bool,
    },
    CancelFileInspection {
        token: u64,
    },
    LoadSettings,
    ImportLegacy {
        path: PathBuf,
    },
    SaveSettings {
        values: BTreeMap<String, Value>,
        template: Option<Vec<TemplateField>>,
        filter_extensions: FilterExtensions,
    },
    Preview {
        template: Vec<TemplateField>,
        revision: u64,
    },
    LoadPasswords,
    SavePasswords {
        rows: Vec<PasswordRow>,
    },
    OpenPasswordFile,
    SetAuto {
        auto: bool,
    },
    SetArchiveOption {
        key: &'static str,
        value: &'static str,
    },
    SetLyricsTarget {
        target: &'static str,
    },
    SetEmbedLyrics {
        enabled: bool,
    },
    Pause,
    Resume,
    Run {
        items: Vec<Item>,
        step: &'static str,
        auto: bool,
    },
}

#[derive(Clone, Copy, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum PauseState {
    Running,
    Pausing,
    Paused,
}

#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Event {
    ProfileRoot {
        protocol: u32,
        path: PathBuf,
    },
    Settings {
        data: SettingsData,
    },
    Preview {
        revision: u64,
        text: String,
    },
    Passwords {
        rows: Vec<PasswordRow>,
    },
    Profile {
        path: PathBuf,
        output: PathBuf,
        resource: PathBuf,
        recycle: PathBuf,
        auto: bool,
        #[serde(default)]
        archive_group: String,
        #[serde(default)]
        archive_multi_cv: String,
        #[serde(default)]
        lyrics_target: String,
        subtitle_format_enabled: Option<bool>,
        #[serde(default)]
        subtitle_script: String,
        #[serde(default)]
        embed_lyrics: bool,
    },
    Log {
        text: String,
        #[serde(default)]
        error: bool,
    },
    PauseState {
        state: PauseState,
    },
    RunProgress {
        text: String,
    },
    Phase {
        step: String,
    },
    Disk {
        drives: BTreeMap<String, Option<(f64, f64)>>,
    },
    Elapsed {
        seconds: f64,
    },
    Row {
        id: usize,
        state: String,
        detail: String,
        #[serde(default)]
        failed: bool,
    },
    FileType {
        id: usize,
        token: u64,
        label: String,
        detail: String,
        cancelled: bool,
        volume_watch: bool,
    },
    VolumeGroup {
        id: usize,
        label: String,
    },
    Recognition {
        failed: bool,
        id: usize,
        label: String,
        detail: String,
        state: String,
        volume_watch: bool,
    },
    Error {
        text: String,
    },
    Done {
        request_id: u64,
        command: Option<String>,
        error: Option<String>,
    },
    #[serde(skip)]
    EditorFailed,
    Stopped,
}

#[derive(Serialize)]
struct Envelope<'a> {
    request_id: u64,
    #[serde(flatten)]
    request: &'a Request,
}

fn decode_event(line: &str) -> io::Result<Event> {
    // Serde errors may contain the actual password or other private fields.
    let event = serde_json::from_str::<Event>(line).map_err(|err| {
        io::Error::new(
            io::ErrorKind::InvalidData,
            format!(
                "后台消息格式错误（第 {} 列），请检查主程序与引擎版本",
                err.column()
            ),
        )
    })?;
    if let Event::ProfileRoot { protocol, .. } = &event
        && *protocol != 1
    {
        return Err(io::Error::other("后台协议版本不匹配，请更新配套引擎"));
    }
    Ok(event)
}

// Auxiliary events never acknowledge a request. A malformed one must not
// cancel unrelated work. Keep protocol mismatches and lost acknowledgements fatal.
fn receive_event(line: &str) -> io::Result<Event> {
    match decode_event(line) {
        Ok(event) => Ok(event),
        Err(err) => {
            let data = serde_json::from_str::<Value>(line).unwrap_or(Value::Null);
            let kind = data.get("kind").and_then(Value::as_str);
            match kind {
                Some("profile_root" | "done" | "error") => Err(err),
                Some("settings" | "passwords") => Ok(Event::EditorFailed),
                Some("log" | "disk" | "run_progress") => Ok(Event::Log {
                    text: "已跳过一条无法解析的后台日志或进度消息".into(),
                    error: false,
                }),
                _ => Ok(Event::Log {
                    text: err.to_string(),
                    error: true,
                }),
            }
        }
    }
}

pub fn execute(requests: Receiver<Request>, events: Sender<Event>) {
    if let Err(error) = communicate(requests, &events) {
        let _ = events.send_blocking(Event::Error {
            text: error.to_string(),
        });
    }
    let _ = events.send_blocking(Event::Stopped);
}

fn communicate(requests: Receiver<Request>, events: &Sender<Event>) -> io::Result<()> {
    let engine = std::env::current_exe()?
        .with_file_name("chitose-engine")
        .join("chitose-engine.exe");
    let mut child = Command::new(&engine)
        .creation_flags(0x08000000) // CREATE_NO_WINDOW
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|error| io::Error::new(error.kind(), format!("{}：{error}", engine.display())))?;
    let mut stdin = child.stdin.take().expect("piped stdin");
    let requests_on_exit = requests.clone();
    let pending = Arc::new(Mutex::new(BTreeMap::new()));
    let sent = pending.clone();
    let writer = std::thread::spawn(move || -> io::Result<()> {
        let mut request_id = 0_u64;
        while let Ok(request) = requests.recv_blocking() {
            request_id += 1;
            let envelope = Envelope {
                request_id,
                request: &request,
            };
            let data = serde_json::to_value(envelope)?;
            sent.lock()
                .unwrap()
                .insert(request_id, data["command"].as_str().unwrap().to_owned());
            serde_json::to_writer(&mut stdin, &data)?;
            stdin.write_all(b"\n")?;
            stdin.flush()?;
        }
        Ok(())
    });
    let stderr = child.stderr.take().expect("piped stderr");
    let errors = std::thread::spawn(move || {
        BufReader::new(stderr)
            .lines()
            .map_while(Result::ok)
            .filter(|line| !line.trim().is_empty())
            .last()
            .unwrap_or_default()
    });
    let mut failure = None;
    for line in BufReader::new(child.stdout.take().expect("piped stdout")).lines() {
        if failure.is_some() {
            // Keep draining stdout until an active file operation finishes safely.
            continue;
        }
        let result = line
            .and_then(|line| receive_event(&line))
            .and_then(|event| {
                if let Event::Done {
                    request_id,
                    command,
                    ..
                } = &event
                {
                    let expected = pending.lock().unwrap().remove(request_id);
                    if expected.is_none() || expected != *command {
                        return Err(io::Error::other(format!(
                            "后台响应与请求 {request_id} 不匹配"
                        )));
                    }
                }
                Ok(event)
            });
        match result {
            Ok(event) => {
                let _ = events.send_blocking(event);
            }
            Err(error) => {
                requests_on_exit.close();
                let _ = events.send_blocking(Event::Log {
                    text: format!("{error}，正在等待后台安全退出"),
                    error: true,
                });
                failure = Some(error);
            }
        }
    }
    requests_on_exit.close();
    let status = child.wait()?;
    let diagnostic = errors.join().unwrap_or_default();
    if let Some(error) = failure {
        return Err(error);
    }
    if !pending.lock().unwrap().is_empty() {
        return Err(io::Error::other("后台退出时仍有未完成请求，请重新启动程序"));
    }
    if !status.success() {
        return Err(io::Error::other(format!(
            "后台退出（{status}）{diagnostic}"
        )));
    }
    writer
        .join()
        .map_err(|_| io::Error::other("后台命令线程中断"))?
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn malformed_progress_does_not_end_workflow() {
        assert!(matches!(
            receive_event(r#"{"kind":"log","text":42}"#),
            Ok(Event::Log { error: false, .. })
        ));
        assert!(matches!(
            receive_event(r#"{"kind":"settings"}"#),
            Ok(Event::EditorFailed)
        ));
        assert!(receive_event(r#"{"kind":"profile_root","protocol":2,"path":"."}"#).is_err());
        assert!(matches!(
            receive_event(r#"{"kind":"done","command":"run","request_id":2}"#),
            Ok(Event::Done { .. })
        ));
    }

    #[test]
    fn requests_keep_their_command_and_id() {
        let value = serde_json::to_value(Envelope {
            request_id: 7,
            request: &Request::Pause,
        })
        .unwrap();
        assert_eq!(value, serde_json::json!({"command":"pause","request_id":7}));
    }

    #[test]
    fn rejects_version_mismatch_and_redacts_invalid_fields() {
        assert!(decode_event(r#"{"kind":"profile_root","protocol":2,"path":"."}"#).is_err());
        let err = decode_event(r#"{"kind":"done","request_id":"private-value"}"#)
            .err()
            .unwrap();
        assert!(!err.to_string().contains("private-value"));
    }

    #[test]
    fn recognition_failure_is_explicit() {
        let line = r#"{"kind":"recognition","id":0,"label":"","detail":"","state":"识别部分失败","volume_watch":false,"failed":true}"#;
        assert!(matches!(
            decode_event(line),
            Ok(Event::Recognition { failed: true, .. })
        ));
    }
}
