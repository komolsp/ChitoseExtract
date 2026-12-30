#![windows_subsystem = "windows"]

mod engine;
mod folder_open;
mod instance;
mod palette;
mod passwords;
mod placement;
mod settings;
mod shell_menu;
mod status_gif;

const APP_VERSION: &str = "2.0.2";

use std::collections::{BTreeMap, VecDeque};
use std::path::PathBuf;
use std::time::{Duration, Instant};

use engine::{Event, Item, PauseState, Request, TypeItem};
use gpui_kit::assets::IconName;
use gpui_kit::component::{
    ActiveTheme, Disableable, Icon, Sizable, Theme, ThemeMode,
    button::{Button, ButtonVariants},
    input::{Input, InputEvent, InputState},
    menu::{DropdownMenu, PopupMenuItem},
    scroll::{ScrollableElement, Scrollbar, ScrollbarMode},
    table::{Column, DataTable, TableDelegate, TableEvent, TableState},
};
use gpui_kit::prelude::FluentBuilder;
use gpui_kit::*;
use serde::Serialize;

fn profile_root() -> Option<PathBuf> {
    if let Some(path) = std::env::var_os("CHITOSE_GPUI_PROFILE").filter(|p| !p.is_empty()) {
        return Some(PathBuf::from(path));
    }
    Some(
        PathBuf::from(std::env::var_os("LOCALAPPDATA")?).join("ChitoseExtract-GPUI/Profile"),
    )
}

const STEPS: [(&str, &str); 8] = [
    ("recognize", "文件识别"),
    ("unzip", "解压"),
    ("archive", "归档"),
    ("filter", "过滤"),
    ("rename", "重命名"),
    ("convert_audio", "转 FLAC"),
    ("convert_lyrics", "字幕转换"),
    ("tag_audio", "写入元数据"),
];

fn speed(rate: f64) -> String {
    let mut value = rate.max(0.);
    for unit in ["B/s", "KB/s", "MB/s", "GB/s"] {
        if value < 1024. || unit == "GB/s" {
            return format!("{value:.1} {unit}");
        }
        value /= 1024.;
    }
    unreachable!()
}

fn gif_frame(image: &RenderImage, elapsed: Duration) -> usize {
    let delay = |index| {
        let (numerator, denominator) = image.delay(index).numer_denom_ms();
        (u128::from(numerator) / u128::from(denominator.max(1))).max(16)
    };
    let frame_count = image.frame_count();
    let total: u128 = (0..frame_count).map(delay).sum();
    let mut offset = elapsed.as_millis() % total.max(1);
    for index in 0..frame_count {
        let duration = delay(index);
        if offset < duration {
            return index;
        }
        offset -= duration;
    }
    0
}

#[derive(Serialize)]
struct Row {
    #[serde(skip_serializing)]
    run_success: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    completion: Option<String>,
    path: PathBuf,
    state: String,
    detail: String,
    file_type: String,
    type_detail: String,
    #[serde(skip_serializing)]
    inspection: Option<(u64, bool)>,
    #[serde(skip_serializing)]
    volume_watch: bool,
    #[serde(skip_serializing)]
    note: String,
}

#[derive(Default)]
struct Queue {
    rows: Vec<Row>,
}

impl Queue {
    fn cell(&self, row: usize, column: usize) -> String {
        let row = &self.rows[row];
        match column {
            0 => row
                .path
                .file_name()
                .unwrap_or(row.path.as_os_str())
                .to_string_lossy()
                .into_owned(),
            1 => row.completion.clone().unwrap_or_else(|| row.state.clone()),
            _ => row.detail.clone(),
        }
    }
}

impl TableDelegate for Queue {
    fn columns_count(&self, _: &App) -> usize {
        3
    }

    fn rows_count(&self, _: &App) -> usize {
        self.rows.len()
    }

    fn column(&self, col: usize, _: &App) -> Column {
        match col {
            0 => Column::new("input", "输入").width(px(220.)),
            1 => Column::new("state", "步骤").width(px(185.)),
            _ => Column::new("output", "输出").width(px(350.)),
        }
    }

    fn render_td(
        &mut self,
        row: usize,
        col: usize,
        _: &mut Window,
        _: &mut Context<TableState<Self>>,
    ) -> impl IntoElement {
        let entry = &self.rows[row];
        let value = div().w_full().truncate().child(self.cell(row, col));
        if col == 1 && entry.completion.is_some() && entry.state != "已完成" {
            return div()
                .w_full()
                .flex()
                .flex_col()
                .justify_center()
                .child(value.line_height(px(21.)))
                .child(div().truncate().text_xs().line_height(px(18.)).child(entry.state.clone()));
        }
        if col != 0 {
            return value;
        }
        let label = match entry.inspection {
            Some((_, true)) => "深度检测中…",
            Some((_, false)) => "识别中…",
            None => entry.file_type.as_str(),
        };
        div()
            .w_full()
            .flex()
            .flex_col()
            .justify_center()
            .gap_px()
            .child(value.line_height(px(21.)).flex_shrink_0())
            .child(
                div()
                    .text_xs()
                    .line_height(px(18.))
                    .flex_shrink_0()
                    .text_color(rgb(0x756259))
                    .truncate()
                    .child(label.to_owned()),
            )
    }

    fn cell_label(&self, row: usize, col: usize, _: &App) -> Option<SharedString> {
        let value = self.cell(row, col);
        if col == 0 && !self.rows[row].file_type.is_empty() {
            Some(
                format!(
                    "{}
{}",
                    value, self.rows[row].file_type
                )
                .into(),
            )
        } else {
            Some(value.into())
        }
    }
}

enum Editor {
    LoadingSettings,
    LoadingPasswords,
    Settings(Entity<settings::SettingsEditor>),
    Passwords(Entity<passwords::PasswordEditor>),
}

struct LogResize;

impl Render for LogResize {
    fn render(&mut self, _: &mut Window, _: &mut Context<Self>) -> impl IntoElement {
        div().size(px(0.))
    }
}

struct Workspace {
    table: Entity<TableState<Queue>>,
    note: Entity<InputState>,
    logs: VecDeque<String>,
    log_scroll: UniformListScrollHandle,
    log_height: Pixels,
    run_path: Option<PathBuf>,
    profile: Option<PathBuf>,
    editor: Option<Editor>,
    resource: PathBuf,
    recycle: PathBuf,
    commands: async_channel::Sender<Request>,
    inspection_token: u64,
    step: usize,
    phase: String,
    progress: String,
    status_error: Option<String>,
    auto: bool,
    archive_group: String,
    archive_multi_cv: String,
    lyrics_target: String,
    subtitle_format_enabled: bool,
    subtitle_script: String,
    embed_lyrics: bool,
    elapsed: Option<f64>,
    run_completed: bool,
    drives: BTreeMap<String, Option<(f64, f64)>>,
    animation_started: Option<Instant>,
    animation_task: Option<Task<()>>,
    busy: bool,
    pause_state: PauseState,
    pause_command_pending: bool,
    closing: bool,
    close_prompt_open: bool,
    backend_stopped: bool,
    smoke_result: Option<PathBuf>,
    smoke_auto_start: bool,
    _run_task: Task<()>,
}

impl Workspace {
    fn new(
        window: &mut Window,
        cx: &mut Context<Self>,
        smoke_result: Option<PathBuf>,
        smoke_auto_start: bool,
    ) -> Self {
        let table = cx.new(|cx| TableState::new(Queue::default(), window, cx));
        let note = cx.new(|cx| InputState::new(window, cx).placeholder("RJ 号 / 一次性密码"));
        cx.subscribe_in(&table, window, |view, table, event, window, cx| {
            if let TableEvent::SelectRow(idx) = *event {
                let value = table.read(cx).delegate().rows[idx].note.clone();
                view.note
                    .update(cx, |input, cx| input.set_value(value, window, cx));
                cx.notify();
            } else if matches!(event, TableEvent::DoubleClickedRow(_)) {
                view.note.update(cx, |input, cx| input.focus(window, cx));
            }
        })
        .detach();
        cx.subscribe_in(&note, window, |view, _, event, _, cx| {
            if matches!(event, InputEvent::PressEnter { .. }) {
                view.save_note(cx);
            }
        })
        .detach();

        let this = cx.entity().downgrade();
        window.on_window_should_close(cx, move |window, cx| {
            this.update(cx, |view, cx| {
                if view.backend_stopped {
                    placement::save(window, cx);
                    return true;
                }
                view.close_editor(true, window, cx);
                false
            })
            .unwrap_or(true)
        });

        let (commands, requests) = async_channel::unbounded();
        let (sender, receiver) = async_channel::bounded(128);
        std::thread::spawn(move || engine::execute(requests, sender));
        let run_task = cx.spawn_in(window, async move |this, cx| {
            while let Ok(event) = receiver.recv().await {
                let _ = cx.update(|window, cx| {
                    let _ = this.update(cx, |view, cx| view.apply_event(event, window, cx));
                });
            }
        });
        let _ = commands.try_send(Request::Inspect);
        Self {
            table,
            note,
            logs: VecDeque::new(),
            log_scroll: UniformListScrollHandle::new(),
            log_height: px(158.),
            run_path: None,
            profile: None,
            editor: None,
            resource: PathBuf::new(),
            recycle: PathBuf::new(),
            commands,
            inspection_token: 0,
            step: usize::from(smoke_auto_start),
            phase: String::new(),
            progress: String::new(),
            status_error: None,
            auto: false,
            archive_group: "none".into(),
            archive_multi_cv: "junction".into(),
            lyrics_target: "lrc".into(),
            subtitle_format_enabled: true,
            subtitle_script: String::new(),
            embed_lyrics: false,
            elapsed: None,
            run_completed: false,
            drives: BTreeMap::new(),
            animation_started: None,
            animation_task: None,
            busy: false,
            pause_state: PauseState::Running,
            pause_command_pending: false,
            closing: false,
            close_prompt_open: false,
            backend_stopped: false,
            smoke_result,
            smoke_auto_start,
            _run_task: run_task,
        }
    }

    fn close_editor(&mut self, exit: bool, window: &mut Window, cx: &mut Context<Self>) {
        if self.closing || self.close_prompt_open {
            return;
        }
        if let Some(Editor::Passwords(editor)) = &self.editor
            && editor.read(cx).has_changes()
            && !editor.read(cx).saving
        {
            self.close_prompt_open = true;
            let answer = window.prompt(
                PromptLevel::Warning,
                "密码库有未保存的修改",
                None,
                &["继续编辑", "放弃修改"],
                cx,
            );
            cx.spawn(async move |this, cx| {
                let confirmed = answer.await == Ok(1);
                let _ = this.update(cx, |view, cx| {
                    view.close_prompt_open = false;
                    if confirmed {
                        view.finish_close_editor(exit, cx);
                    }
                });
            })
            .detach();
            return;
        }
        self.finish_close_editor(exit, cx);
    }

    fn finish_close_editor(&mut self, exit: bool, cx: &mut Context<Self>) {
        self.editor = None;
        if exit {
            self.closing = true;
            self.commands.close();
            if self.busy {
                self.push_log("当前任务结束后关闭窗口".to_owned());
            }
        }
        cx.notify();
    }

    fn add_paths(&mut self, paths: Vec<PathBuf>, cx: &mut Context<Self>) {
        if self.busy {
            return;
        }
        let mut items = Vec::new();
        let mut token = self.inspection_token;
        self.table.update(cx, |table, cx| {
            let rows = &mut table.delegate_mut().rows;
            let existing = rows.len();
            let mut queued = rows
                .iter()
                .map(|row| row.path.clone())
                .collect::<std::collections::HashSet<_>>();
            for path in paths {
                if queued.insert(path.clone()) {
                    token += 1;
                    items.push(TypeItem {
                        id: rows.len(),
                        path: path.clone(),
                        token,
                    });
                    rows.push(Row {
                        run_success: false,
                        completion: None,
                        path,
                        state: "等待解压".to_owned(),
                        detail: String::new(),
                        file_type: String::new(),
                        type_detail: String::new(),
                        inspection: Some((token, false)),
                        volume_watch: false,
                        note: String::new(),
                    });
                }
            }
            let folders = items
                .iter()
                .filter_map(|item| item.path.parent())
                .map(|path| path.to_string_lossy().to_lowercase())
                .collect::<std::collections::HashSet<_>>();
            for (id, row) in rows[..existing].iter_mut().enumerate() {
                if (row.volume_watch || matches!(row.inspection, Some((_, false))))
                    && !matches!(row.inspection, Some((_, true)))
                    && row.path.parent().is_some_and(|path| {
                        folders.contains(&path.to_string_lossy().to_lowercase())
                    })
                {
                    token += 1;
                    items.push(TypeItem {
                        id,
                        path: row.path.clone(),
                        token,
                    });
                    row.inspection = Some((token, false));
                }
            }
            cx.notify();
        });
        self.inspection_token = token;
        if !items.is_empty() {
            self.dismiss_completion(cx);
            self.request_file_types(items, false, cx);
        }
        cx.notify();
    }

    fn request_file_types(&mut self, items: Vec<TypeItem>, deep: bool, cx: &mut Context<Self>) {
        if let Err(error) = self
            .commands
            .try_send(Request::InspectFiles { items, deep })
            && let Request::InspectFiles { items, .. } = error.into_inner()
        {
            self.table.update(cx, |table, cx| {
                for item in items {
                    let row = &mut table.delegate_mut().rows[item.id];
                    row.inspection = None;
                    row.type_detail = "无法连接识别后台".to_owned();
                    if row.file_type.is_empty() {
                        row.file_type = "识别失败".to_owned();
                    }
                }
                cx.notify();
            });
        }
    }

    fn scan_selected_file(&mut self, cx: &mut Context<Self>) {
        let table = self.table.read(cx);
        let Some(id) = table.selected_row() else {
            return;
        };
        let row = &table.delegate().rows[id];
        if let Some((token, deep)) = row.inspection {
            if deep {
                let _ = self
                    .commands
                    .try_send(Request::CancelFileInspection { token });
            }
            return;
        }
        let path = row.path.clone();
        self.inspection_token += 1;
        let token = self.inspection_token;
        self.table.update(cx, |table, cx| {
            table.delegate_mut().rows[id].inspection = Some((token, true));
            cx.notify();
        });
        self.request_file_types(vec![TypeItem { id, path, token }], true, cx);
        cx.notify();
    }

    fn choose(&self, directories: bool, cx: &mut Context<Self>) {
        let picked = cx.prompt_for_paths(PathPromptOptions {
            files: !directories,
            directories,
            multiple: true,
            prompt: None,
        });
        cx.spawn(async move |this, cx| {
            if let Ok(Ok(Some(paths))) = picked.await {
                let _ = this.update(cx, |view, cx| view.add_paths(paths, cx));
            }
        })
        .detach();
    }

    fn save_note(&mut self, cx: &mut Context<Self>) {
        let value = self.note.read(cx).value().to_string();
        self.table.update(cx, |table, cx| {
            if let Some(index) = table.selected_row() {
                table.delegate_mut().rows[index].note = value;
                cx.notify();
            }
        });
        cx.notify();
    }

    fn open_folder(&self, name: &'static str, path: &std::path::Path, cx: &mut Context<Self>) {
        let path = match &self.profile {
            Some(profile) if !path.is_absolute() => profile.join(path),
            _ => path.to_path_buf(),
        };
        let work = cx.background_executor().spawn(async move {
            let result = folder_open::open(&path);
            (path, result)
        });
        cx.spawn(async move |this, cx| {
            let (path, result) = work.await;
            if let Err(error) = result {
                let _ = this.update(cx, |view, cx| {
                    view.push_error(format!("打开{name}失败（{}）：{error}", path.display()));
                    cx.notify();
                });
            }
        })
        .detach();
    }

    fn push_log(&mut self, line: String) {
        if self.logs.len() == 5000 {
            self.logs.pop_front();
        }
        self.logs.push_back(line);
    }

    fn push_error(&mut self, text: String) {
        self.status_error = Some(text.clone());
        self.push_log(text);
    }

    fn dismiss_completion(&mut self, cx: &mut Context<Self>) {
        if self.run_completed {
            self.run_completed = false;
            self.elapsed = None;
            cx.notify();
        }
    }

    fn start_or_toggle_pause(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if !self.busy {
            self.start(window, cx);
        } else if !self.closing && !self.pause_command_pending {
            let command = if self.pause_state == PauseState::Running {
                Request::Pause
            } else {
                Request::Resume
            };
            match self.commands.try_send(command) {
                Ok(()) => self.pause_command_pending = true,
                Err(_) => self.push_error("无法连接工作流后台".into()),
            }
            cx.notify();
        }
    }

    fn start(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.busy || self.closing {
            return;
        }
        let items: Vec<_> = self
            .table
            .read(cx)
            .delegate()
            .rows
            .iter()
            .enumerate()
            .map(|(id, row)| Item {
                id,
                path: row.path.clone(),
                note: row.note.clone(),
            })
            .collect();
        if items.is_empty() {
            return;
        }
        self.busy = true;
        self.table.update(cx, |table, _| {
            for row in &mut table.delegate_mut().rows {
                row.run_success = false;
            }
        });
        self.run_completed = false;
        self.elapsed = None;
        self.progress.clear();
        self.status_error = None;
        if self
            .commands
            .try_send(Request::Run {
                items,
                step: STEPS[self.step].0,
                auto: self.auto,
            })
            .is_err()
        {
            self.finish(Some("无法连接工作流后台".into()), window, cx);
        }
        cx.notify();
    }

    fn animate_status(&mut self, playing: bool, window: &Window, cx: &mut Context<Self>) {
        if !playing {
            self.animation_task = None;
            self.animation_started = None;
        } else if self.animation_task.is_none() {
            self.animation_started = Some(Instant::now());
            self.animation_task = Some(cx.spawn_in(window, async move |_, cx| {
                loop {
                    cx.background_executor()
                        .timer(Duration::from_millis(32))
                        .await;
                    if cx.update(|window, _| window.refresh()).is_err() {
                        break;
                    }
                }
            }));
        }
    }

    fn apply_event(&mut self, event: Event, window: &mut Window, cx: &mut Context<Self>) {
        match event {
            Event::ProfileRoot { path, .. } => self.profile = Some(path),
            Event::Settings { data } => {
                if matches!(self.editor, Some(Editor::LoadingSettings)) {
                    let profile = self.profile.clone().unwrap_or_default();
                    self.editor = Some(Editor::Settings(cx.new(|cx| {
                        settings::SettingsEditor::new(
                            data,
                            profile,
                            self.commands.clone(),
                            window,
                            cx,
                        )
                    })));
                }
            }
            Event::Passwords { rows } => {
                if matches!(self.editor, Some(Editor::LoadingPasswords)) {
                    self.editor = Some(Editor::Passwords(cx.new(|cx| {
                        passwords::PasswordEditor::new(rows, self.commands.clone(), window, cx)
                    })));
                }
            }
            Event::Preview { revision, text } => {
                if let Some(Editor::Settings(editor)) = self.editor.as_ref() {
                    editor.update(cx, |view, cx| view.update_preview(revision, text, cx));
                }
            }

            Event::Profile {
                path,
                output,
                resource,
                recycle,
                auto,
                archive_group,
                archive_multi_cv,
                lyrics_target,
                subtitle_format_enabled,
                subtitle_script,
                embed_lyrics,
            } => {
                self.profile = Some(path);
                self.run_path = Some(output);
                self.resource = resource;
                self.recycle = recycle;
                self.archive_group = archive_group;
                self.archive_multi_cv = archive_multi_cv;
                if !lyrics_target.is_empty() {
                    self.lyrics_target = lyrics_target;
                }
                self.subtitle_format_enabled = subtitle_format_enabled.unwrap_or(true);
                self.subtitle_script = subtitle_script;
                self.embed_lyrics = embed_lyrics;
                if !self.busy {
                    self.auto = auto;
                }
            }
            Event::Log { text, error } => {
                if error {
                    self.push_error(text);
                } else {
                    self.push_log(text);
                }
            }
            Event::PauseState { state } => {
                self.pause_state = state;
                let animated = matches!(
                    self.phase.as_str(),
                    "recognize" | "unzip" | "convert_audio" | "tag_audio"
                );
                self.animate_status(animated && state != PauseState::Paused, window, cx);
            }
            Event::RunProgress { text } => self.progress = text,
            Event::Phase { step } => {
                let animated = matches!(
                    step.as_str(),
                    "recognize" | "unzip" | "convert_audio" | "tag_audio"
                );
                self.phase = step;
                self.progress.clear();
                self.animate_status(animated, window, cx);
            }
            Event::Disk { drives } => self.drives = drives,
            Event::Elapsed { seconds } => {
                self.elapsed = Some(seconds);
            }
            Event::Row {
                id,
                state,
                detail,
                failed,
            } => {
                if failed && self.status_error.is_none() {
                    self.status_error = Some(format!("{state}：{detail}"));
                }
                self.update_row(id, state, detail, failed, cx);
            }
            Event::FileType {
                id,
                token,
                label,
                detail,
                cancelled,
                volume_watch,
            } => {
                self.table.update(cx, |table, cx| {
                    if let Some(row) = table.delegate_mut().rows.get_mut(id)
                        && row.inspection.is_some_and(|(active, _)| active == token)
                    {
                        row.inspection = None;
                        if cancelled && !row.file_type.is_empty() {
                            row.type_detail = label;
                        } else {
                            row.file_type = label;
                            row.type_detail = detail;
                            row.volume_watch = volume_watch;
                        }
                        cx.notify();
                    }
                });
            }
            Event::Recognition {
                id,
                label,
                detail,
                state,
                volume_watch,
                failed,
            } => {
                if failed && self.status_error.is_none() {
                    self.status_error = Some(format!("{state}：{detail}"));
                }
                self.table.update(cx, |table, cx| {
                    if let Some(row) = table.delegate_mut().rows.get_mut(id) {
                        row.file_type = label;
                        row.type_detail = detail;
                        row.inspection = None;
                        row.volume_watch = volume_watch;
                        if failed || matches!(
                            row.state.as_str(),
                            "等待解压" | "待处理" | "已识别" | "识别失败" | "识别部分失败"
                        ) {
                            row.state = state;
                            row.run_success = !failed;
                            row.completion = None;
                        }
                        cx.notify();
                    }
                });
            }
            Event::VolumeGroup { id, label } => {
                self.table.update(cx, |table, cx| {
                    if let Some(row) = table.delegate_mut().rows.get_mut(id) {
                        row.file_type = label;
                        row.type_detail.clear();
                        row.inspection = None;
                        row.volume_watch = false;
                        cx.notify();
                    }
                });
            }
            Event::Error { text } => {
                self.finish(Some(text), window, cx);
            }
            Event::Done { command, error, .. } => match command.as_deref() {
                Some("run") => self.finish(error, window, cx),
                Some("pause" | "resume") => {
                    self.pause_command_pending = false;
                    if let Some(error) = error {
                        self.push_error(error);
                    }
                }
                Some("set_archive_option" | "set_lyrics_target" | "set_embed_lyrics") => {
                    if let Some(error) = error {
                        self.push_error(error);
                        let _ = self.commands.try_send(Request::Inspect);
                    }
                }
                Some("save_settings" | "import_legacy") => {
                    if let Some(Editor::Settings(editor)) = self.editor.as_ref() {
                        if let Some(error) = error {
                            editor.update(cx, |view, cx| {
                                view.error = Some(error);
                                view.saving = false;
                                cx.notify();
                            });
                        } else {
                            self.editor = None;
                        }
                    }
                }
                Some("save_passwords") => {
                    if let Some(Editor::Passwords(editor)) = self.editor.as_ref() {
                        if let Some(error) = error {
                            editor.update(cx, |view, cx| {
                                view.error = Some(error);
                                view.saving = false;
                                cx.notify();
                            });
                        } else {
                            self.editor = None;
                        }
                    }
                }
                _ => {
                    if let Some(error) = error {
                        if matches!(command.as_deref(), Some("load_settings" | "load_passwords")) {
                            self.editor = None;
                        }
                        self.push_error(error);
                    }
                }
            },
            Event::EditorFailed => {
                if matches!(self.editor, Some(Editor::LoadingSettings | Editor::LoadingPasswords)) {
                    self.editor = None;
                }
                self.push_error("编辑器数据格式异常，请重新打开".into());
            }
            Event::Stopped => {
                self.backend_stopped = true;
                match &self.editor {
                    Some(Editor::LoadingSettings | Editor::LoadingPasswords) => self.editor = None,
                    Some(Editor::Settings(editor)) => editor.update(cx, |view, cx| {
                        view.saving = false;
                        view.error = Some("后台已停止，请重启程序".into());
                        cx.notify();
                    }),
                    Some(Editor::Passwords(editor)) => editor.update(cx, |view, cx| {
                        view.saving = false;
                        view.error = Some("后台已停止，请重启程序".into());
                        cx.notify();
                    }),
                    None => {}
                }
                self.table.update(cx, |table, cx| {
                    for row in &mut table.delegate_mut().rows {
                        if row.inspection.take().is_some() && row.file_type.is_empty() {
                            row.file_type = "识别失败".to_owned();
                        }
                    }
                    cx.notify();
                });
                if self.closing || self.smoke_result.is_some() {
                    placement::save(window, cx);
                    window.remove_window();
                    cx.quit();
                }
            }
        }
        cx.notify();
    }

    fn update_row(
        &mut self,
        id: usize,
        state: String,
        detail: String,
        failed: bool,
        cx: &mut Context<Self>,
    ) {
        self.table.update(cx, |table, cx| {
            if let Some(row) = table.delegate_mut().rows.get_mut(id) {
                row.run_success = !failed;
                row.completion = None;
                row.state = state;
                row.detail = detail;
                cx.notify();
            }
        });
    }

    fn finish(&mut self, error: Option<String>, window: &mut Window, cx: &mut Context<Self>) {
        self.run_completed = self.busy && error.is_none() && self.status_error.is_none();
        if self.busy && error.is_none() {
            if let Some(seconds) = self.elapsed {
                self.table.update(cx, |table, cx| {
                    for row in &mut table.delegate_mut().rows {
                        if row.run_success {
                            row.completion = Some(format!("已完成 · 耗时 {seconds:.1} 秒"));
                        }
                    }
                    cx.notify();
                });
            }
        }
        self.busy = false;
        self.pause_state = PauseState::Running;
        self.pause_command_pending = false;
        if let Some(error) = &error {
            self.push_error(error.clone());
        }
        self.phase.clear();
        self.animate_status(false, window, cx);
        self.drives.clear();
        self.progress.clear();
        if let Some(path) = &self.smoke_result {
            let result = serde_json::json!({
                "rows": self.table.read(cx).delegate().rows,
                "output": self.run_path,
                "error": error,
                "status_error": self.status_error,
                "close_requested": self.closing,
                "logs": self.logs,
            });
            if let Ok(bytes) = serde_json::to_vec_pretty(&result) {
                let _ = std::fs::write(path, bytes);
            }
        }
        if self.closing || self.smoke_result.is_some() {
            self.commands.close();
        }
        let _ = (window, cx);
    }
}

impl Render for Workspace {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        if let Some(editor) = &self.editor {
            let (title, child) = match editor {
                Editor::LoadingSettings => {
                    ("设置", div().child("正在读取设置…").into_any_element())
                }
                Editor::LoadingPasswords => (
                    "解压密码库",
                    div().child("正在读取密码库…").into_any_element(),
                ),
                Editor::Settings(view) => ("设置", view.clone().into_any_element()),
                Editor::Passwords(view) => ("解压密码库", view.clone().into_any_element()),
            };
            return div()
                .size_full()
                .p_4()
                .flex()
                .flex_col()
                .gap_3()
                .bg(rgb(palette::WHITE))
                .text_color(rgb(palette::INK))
                .child(
                    div()
                        .flex()
                        .justify_between()
                        .items_center()
                        .pb_2()
                        .border_b_2()
                        .border_color(rgb(palette::GOLD_BORDER))
                        .child(
                            div()
                                .text_lg()
                                .font_weight(FontWeight::SEMIBOLD)
                                .child(title),
                        )
                        .child(
                            Button::new("close-editor")
                                .label("返回")
                                .on_click(cx.listener(|view, _, window, cx| {
                                    view.close_editor(false, window, cx);
                                })),
                        ),
                )
                .child(child)
                .into_any_element();
        }
        let scale = window.scale_factor();
        let physical_size = (status_gif::LOGICAL_SIZE * scale).round().max(1.) as u32;
        let gif_size = px(physical_size as f32 / scale);
        let status_title_height = px(20.);
        let status_progress_height = px(18.);
        let rendered_gif = window
            .use_asset::<status_gif::StatusGif>(&physical_size, cx)
            .flatten();
        let theme = cx.theme();
        let table = self.table.read(cx);
        let rows = &table.delegate().rows;
        let selected = table.selected_row().and_then(|index| rows.get(index));
        let ready = !rows.is_empty();
        let current = match self.pause_state {
            PauseState::Pausing => "等待暂停",
            PauseState::Paused => "已暂停",
            PauseState::Running if self.run_completed => "完成",
            PauseState::Running => STEPS
                .iter()
                .find(|(name, _)| *name == self.phase)
                .map(|(_, label)| *label)
                .unwrap_or(if self.busy { "正在准备" } else { "待机" }),
        };
        // Keep failures for the final summary without covering live progress.
        let panel_error = self.status_error.as_ref().filter(|_| !self.busy);
        let status_detail = if self.progress.is_empty() {
            self.elapsed.map(|seconds| format!("耗时 {seconds:.1} 秒"))
        } else {
            Some(self.progress.clone())
        };
        let log_min_height = px(96.);
        let log_max_height = (window.viewport_size().height - px(300.)).max(log_min_height);
        let log_height = self.log_height.clamp(log_min_height, log_max_height);
        let current_title_height = if status_detail.is_some() {
            status_title_height
        } else {
            status_progress_height
        };
        let elapsed = self
            .animation_started
            .filter(|_| !cx.reduce_motion())
            .map(|start| start.elapsed());
        let profile = self.profile.clone();
        let resource = self.resource.clone();
        let recycle = self.recycle.clone();
        let detail = selected.map(|row| {
            if row.detail.is_empty() {
                row.path.display().to_string()
            } else {
                row.detail.clone()
            }
        });
        let output = self.run_path.clone();

        let log_owner = cx.entity().downgrade();
        let log_entries = uniform_list("runtime-lines", self.logs.len(), move |range, _, cx| {
            let Some(owner) = log_owner.upgrade() else {
                return Vec::new();
            };
            let logs = &owner.read(cx).logs;
            range
                .filter_map(|index| logs.get(logs.len().checked_sub(index + 1)?))
                .map(|line| div().h(px(22.)).truncate().child(line.clone()))
                .collect()
        })
        .track_scroll(&self.log_scroll)
        .flex_1()
        .min_h(px(0.))
        .px_3()
        .text_sm()
        .text_color(theme.muted_foreground);
        let step_width = px(94.);
        let step_button = |index: usize| {
            Button::new(("step", index))
                .label(STEPS[index].1)
                .w(step_width)
                .disabled(self.busy)
                .when(self.step == index, Button::primary)
                .on_click(cx.listener(move |view, _, _, cx| {
                    view.step = index;
                    cx.notify();
                }))
        };
        let arrow = |direction, size| {
            Icon::new(direction)
                .size(px(size))
                .text_color(rgb(palette::GOLD_ACCENT))
        };
        let workflow_rows = STEPS.chunks(2).enumerate().map(|(row, steps)| {
            // Alternate directions so each row leads directly into the next.
            let right_to_left = row % 2 == 1;
            div()
                .flex()
                .flex_col()
                .child(
                    div()
                        .flex()
                        .items_center()
                        .justify_between()
                        .when(right_to_left, |line| line.flex_row_reverse())
                        .child(step_button(row * 2))
                        .when(steps.len() == 2, |line| {
                            line.child(arrow(
                                if right_to_left {
                                    IconName::ArrowLeft
                                } else {
                                    IconName::ArrowRight
                                },
                                16.,
                            ))
                            .child(step_button(row * 2 + 1))
                        }),
                )
                .when((row + 1) * 2 < STEPS.len(), |group| {
                    group.child(
                        div()
                            .flex()
                            .when(!right_to_left, |line| line.justify_end())
                            .child(
                                div()
                                    .flex()
                                    .w(step_width)
                                    .justify_center()
                                    .child(arrow(IconName::ArrowDown, 12.)),
                            ),
                    )
                })
        });
        let sidebar = div()
            .id("workflow-sidebar")
            .w(px(234.))
            .flex_shrink_0()
            .overflow_y_scroll()
            .bg(rgb(palette::WHITE))
            .border_1()
            .border_color(rgb(palette::LINE))
            .rounded_md()
            .p_3()
            .flex()
            .flex_col()
            .gap_3()
            .child(
                div()
                    .text_lg()
                    .font_weight(FontWeight::SEMIBOLD)
                    .child("工作流"),
            )
            .child(
                div()
                    .flex()
                    .flex_col()
                    .gap_2()
                    .child(div().flex().flex_col().children(workflow_rows))
                    .when(STEPS[self.step].0 == "archive", |group| {
                        let choices = [("none", "不分类"), ("maker", "社团"), ("cv", "CV")];
                        group.child(
                            div().flex().items_center().justify_between()
                                .children(choices.into_iter().map(|(value, label)| {
                                    Button::new(value).label(label).w(px(65.))
                                        .disabled(self.busy || profile.is_none())
                                        .when(self.archive_group == value, Button::primary)
                                        .on_click(cx.listener(move |view, _, _, cx| {
                                            if view.commands.try_send(Request::SetArchiveOption {
                                                key: "archive_group", value,
                                            }).is_ok() {
                                                view.archive_group = value.into();
                                                cx.notify();
                                            }
                                        }))
                                }))
                        ).when(self.archive_group == "cv", |group| {
                            let policies = [("junction", "首位实体，其余联接"), ("first", "仅首位"),
                                            ("combined", "名称组合"), ("multiple", "多人作品")];
                            let current = policies.iter().find(|(key, _)| *key == self.archive_multi_cv)
                                .map_or("选择处理方式", |(_, label)| *label);
                            let owner = cx.weak_entity();
                            group.child(div().text_sm().child("多人 CV"))
                                .child(Button::new("archive-multi-cv").w_full()
                                    .disabled(self.busy || profile.is_none())
                                    .label(current).icon(IconName::ChevronDown)
                                    .dropdown_menu(move |menu, _, _| {
                                        policies.into_iter().fold(menu, |menu, (value, label)| {
                                            let owner = owner.clone();
                                            menu.item(PopupMenuItem::new(label).on_click(move |_, _, cx| {
                                                let _ = owner.update(cx, |view, cx| {
                                                    if !view.busy && view.commands.try_send(Request::SetArchiveOption {
                                                        key: "archive_multi_cv", value,
                                                    }).is_ok() {
                                                        view.archive_multi_cv = value.into();
                                                        cx.notify();
                                                    }
                                                });
                                            }))
                                        })
                                    }))
                        })
                    })
                    .when(STEPS[self.step].0 == "convert_lyrics", |group| {
                        if !self.subtitle_format_enabled {
                            let status = match self.subtitle_script.as_str() {
                                "t2s" => "仅繁转简 · 保留原格式",
                                "s2t" => "仅简转繁 · 保留原格式",
                                _ => "字幕转换已关闭",
                            };
                            return group.child(div().text_sm().child(status));
                        }
                        group.child(
                            div()
                                .flex()
                                .items_center()
                                .justify_between()
                                .child(div().text_sm().child("目标"))
                                .children(
                                    [("lrc", "LRC"), ("srt", "SRT"), ("vtt", "VTT")]
                                        .into_iter()
                                        .map(|(target, label)| {
                                            Button::new(target)
                                                .label(label)
                                                .disabled(self.busy)
                                                .when(self.lyrics_target == target, Button::primary)
                                                .on_click(cx.listener(move |view, _, _, cx| {
                                                    if view
                                                        .commands
                                                        .try_send(Request::SetLyricsTarget {
                                                            target,
                                                        })
                                                        .is_ok()
                                                    {
                                                        view.lyrics_target = target.into();
                                                        cx.notify();
                                                    }
                                                }))
                                        }),
                                ),
                        )
                    })
                    .when(STEPS[self.step].0 == "tag_audio", |group| {
                        group.child(
                            Button::new("embed-lyrics")
                                .w_full()
                                .label(if self.embed_lyrics {
                                    "内嵌歌词 ✓"
                                } else {
                                    "内嵌歌词"
                                })
                                .disabled(self.busy)
                                .on_click(cx.listener(|view, _, _, cx| {
                                    let enabled = !view.embed_lyrics;
                                    if view
                                        .commands
                                        .try_send(Request::SetEmbedLyrics { enabled })
                                        .is_ok()
                                    {
                                        view.embed_lyrics = enabled;
                                        cx.notify();
                                    }
                                })),
                        )
                    })
                    .child(
                        Button::new("auto")
                            .w_full()
                            .label(if self.auto {
                                "自动后续 ✓"
                            } else {
                                "自动后续"
                            })
                            .disabled(self.busy)
                            .on_click(cx.listener(|view, _, _, cx| {
                                let auto = !view.auto;
                                if view.commands.try_send(Request::SetAuto { auto }).is_ok() {
                                    view.auto = auto;
                                    cx.notify();
                                }
                            })),
                    ),
            )
            .child(
                Button::new("start")
                    .label(if !self.busy {
                        "启动"
                    } else if self.pause_state == PauseState::Running {
                        "暂停"
                    } else {
                        "继续"
                    })
                    .primary()
                    .w_full()
                    .disabled(self.closing || self.pause_command_pending || (!self.busy && !ready))
                    .on_click(
                        cx.listener(|view, _, window, cx| view.start_or_toggle_pause(window, cx)),
                    ),
            )
            .child(
                div()
                    .pt_3()
                    .border_t_2()
                    .border_color(rgb(palette::GOLD_BORDER))
                    .text_sm()
                    .font_weight(FontWeight::SEMIBOLD)
                    .child("常用操作"),
            )
            .child(
                div()
                    .flex()
                    .flex_wrap()
                    .items_center()
                    .gap_2()
                    .child(
                        Button::new("files")
                            .w(px(100.))
                            .label("添加文件")
                            .disabled(self.busy)
                            .on_click(cx.listener(|view, _, _, cx| view.choose(false, cx))),
                    )
                    .child(
                        Button::new("folder")
                            .w(px(100.))
                            .label("添加文件夹")
                            .disabled(self.busy)
                            .on_click(cx.listener(|view, _, _, cx| view.choose(true, cx))),
                    )
                    .child(
                        Button::new("clear")
                            .w(px(100.))
                            .label("清除队列")
                            .disabled(self.busy || !ready)
                            .on_click(cx.listener(|view, _, window, cx| {
                                if view.commands.try_send(Request::Clear).is_ok() {
                                    view.table.update(cx, |table, cx| {
                                        *table = TableState::new(Queue::default(), window, cx);
                                        cx.notify();
                                    });
                                    view.note
                                        .update(cx, |input, cx| input.set_value("", window, cx));
                                    view.logs.clear();
                                    view.log_scroll = UniformListScrollHandle::new();
                                    view.elapsed = None;
                                    view.status_error = None;
                                    cx.notify();
                                }
                            })),
                    )
                    .child(
                        Button::new("settings")
                            .w(px(100.))
                            .label("设置")
                            .disabled(self.busy || profile.is_none())
                            .on_click(cx.listener(|view, _, _, cx| {
                                if view.commands.try_send(Request::LoadSettings).is_ok() {
                                    view.editor = Some(Editor::LoadingSettings);
                                }
                                cx.notify();
                            })),
                    )
                    .child(
                        Button::new("password")
                            .w(px(100.))
                            .label("密码库")
                            .disabled(self.busy || profile.is_none())
                            .on_click(cx.listener(|view, _, _, cx| {
                                if view.commands.try_send(Request::LoadPasswords).is_ok() {
                                    view.editor = Some(Editor::LoadingPasswords);
                                    cx.notify();
                                }
                            })),
                    )
                    .when(self.run_path.is_none() && profile.is_some(), |bar| {
                        let file = profile.as_ref().unwrap().join("config.yaml");
                        bar.child(
                            Button::new("repair-config")
                                .w_full()
                                .label("打开配置文件")
                                .on_click(move |_, _, _| {
                                    let _ = std::process::Command::new("notepad.exe")
                                        .arg(&file)
                                        .spawn();
                                }),
                        )
                    })
                    .when(!resource.as_os_str().is_empty(), |bar| {
                        bar.child(
                            Button::new("resource")
                                .w(px(100.))
                                .label("资源库")
                                .on_click(cx.listener(move |view, _, _, cx| {
                                    view.open_folder("资源库", &resource, cx)
                                })),
                        )
                    })
                    .when(!recycle.as_os_str().is_empty(), |bar| {
                        bar.child(Button::new("recycle").w(px(100.)).label("回收站").on_click(
                            cx.listener(move |view, _, _, cx| {
                                view.open_folder("回收站", &recycle, cx)
                            }),
                        ))
                    })
                    .when_some(output, |bar, path| {
                        bar.child(Button::new("output").w(px(100.)).label("音声库").on_click(
                            cx.listener(move |view, _, _, cx| {
                                view.open_folder("音声库", &path, cx)
                            }),
                        ))
                    }),
            );
        div()
            .size_full()
            .flex()
            .flex_col()
            .gap_3()
            .p_4()
            .bg(theme.background)
            .text_color(theme.foreground)
            .when(self.run_completed, |root| {
                root.capture_any_mouse_down(cx.listener(|view, _, _, cx| view.dismiss_completion(cx)))
                    .capture_key_down(cx.listener(|view, _, _, cx| view.dismiss_completion(cx)))
                    .on_scroll(cx.listener(|view, _, _, cx| view.dismiss_completion(cx)))
            })
            .on_drop(cx.listener(|view, paths: &ExternalPaths, window, cx| {
                view.add_paths(paths.paths().to_vec(), cx);
                if view.smoke_auto_start {
                    view.start(window, cx);
                }
            }))
            .child(
                div()
                    .flex()
                    .flex_1()
                    .min_h(px(0.))
                    .gap_4()
                    .child(
                        div()
                            .flex()
                            .flex_col()
                            .flex_1()
                            .min_w(px(0.))
                            .min_h(px(0.))
                            .gap_3()
                            .child(
                                div()
                                    .flex_1()
                                    .min_h(px(0.))
                                    .overflow_hidden()
                                    .rounded_md()
                                    .border_1()
                                    .border_color(theme.border)
                                    .bg(rgb(0xffffff))
                                    .when(rows.is_empty(), |panel| {
                                        panel.child(
                                            div()
                                                .h_full()
                                                .flex()
                                                .items_center()
                                                .justify_center()
                                                .bg(rgb(palette::SURFACE))
                                                .text_color(theme.muted_foreground)
                                                .child("将文件或文件夹拖到这里"),
                                        )
                                    })
                                    .when(!rows.is_empty(), |panel| {
                                        panel.child(
                                            DataTable::new(&self.table)
                                                .stripe(true)
                                                .with_size(px(52.))
                                                .header_row_height(px(44.)),
                                        )
                                    }),
                            )
                            .child(
                                div()
                                    .flex()
                                    .items_center()
                                    .gap_2()
                                    .child(
                                        div().flex_1().child(
                                            Input::new(&self.note).disabled(selected.is_none()),
                                        ),
                                    )
                                    .child(
                                        Button::new("save-note")
                                            .label("保存备注")
                                            .disabled(selected.is_none())
                                            .on_click(
                                                cx.listener(|view, _, _, cx| view.save_note(cx)),
                                            ),
                                    )
                                    .child(
                                        Button::new("inspect-file")
                                            .label(
                                                if selected.is_some_and(|row| {
                                                    matches!(row.inspection, Some((_, true)))
                                                }) {
                                                    "取消检测"
                                                } else {
                                                    "深度检测"
                                                },
                                            )
                                            .disabled(
                                                self.busy
                                                    || selected.is_none_or(|row| {
                                                        matches!(row.inspection, Some((_, false)))
                                                    }),
                                            )
                                            .on_click(cx.listener(|view, _, _, cx| {
                                                view.scan_selected_file(cx)
                                            })),
                                    ),
                            )
                            .when_some(
                                selected.filter(|row| !row.type_detail.is_empty()),
                                |panel, row| {
                                    panel.child(
                                        div()
                                            .text_sm()
                                            .text_color(theme.muted_foreground)
                                            .truncate()
                                            .child(format!(
                                                "{}  ·  {}",
                                                row.file_type, row.type_detail
                                            )),
                                    )
                                },
                            )
                            .when_some(detail, |panel, detail| {
                                panel.child(
                                    div()
                                        .text_sm()
                                        .text_color(theme.muted_foreground)
                                        .truncate()
                                        .child(detail),
                                )
                            })
                            .child(
                                div()
                                    .flex()
                                    .items_center()
                                    .h(px(if panel_error.is_some() { 88. } else { 68. }))
                                    .flex_shrink_0()
                                    .gap_3()
                                    .px_3()
                                    .overflow_hidden()
                                    .rounded_md()
                                    .border_2()
                                    .border_color(rgb(palette::GOLD_BORDER))
                                    .bg(rgb(status_gif::PANEL_COLOR))
                                    .when_some(panel_error.cloned(), |panel, error| {
                                        panel.child(
                                            div()
                                                .size_full()
                                                .flex()
                                                .flex_col()
                                                .py_1()
                                                .text_color(theme.danger)
                                                .child(
                                                    div()
                                                        .flex_shrink_0()
                                                        .line_height(status_title_height)
                                                        .font_weight(FontWeight::SEMIBOLD)
                                                        .child("处理出错"),
                                                )
                                                .child(
                                                    div()
                                                        .id("status-error-detail")
                                                        .flex_1()
                                                        .min_h(px(0.))
                                                        .text_sm()
                                                        .line_height(status_progress_height)
                                                        .child(error)
                                                        .overflow_y_scrollbar(),
                                                ),
                                        )
                                    })
                                    .when(panel_error.is_none(), |panel| panel.child(
                                        div()
                                            .flex_1()
                                            .min_w(px(0.))
                                            .flex()
                                            .flex_col()
                                            .h(status_title_height + status_progress_height)
                                            .justify_end()
                                            .text_right()
                                            .child(
                                                div()
                                                    .h(current_title_height)
                                                    .line_height(current_title_height)
                                                    .font_weight(FontWeight::SEMIBOLD)
                                                    .truncate()
                                                    .child(current),
                                            )
                                            .when_some(status_detail, |panel, detail| {
                                                panel.child(
                                                    div()
                                                        .h(status_progress_height)
                                                        .line_height(status_progress_height)
                                                        .text_sm()
                                                        .truncate()
                                                        .child(detail),
                                                )
                                            }),
                                    )
                                    .child(
                                        canvas(
                                            |_, _, _| (),
                                            move |bounds, (), window, _| {
                                                if let Some(data) = rendered_gif {
                                                    let index = elapsed
                                                        .map_or(0, |time| gif_frame(&data, time));
                                                    let _ = window.paint_image(
                                                        bounds,
                                                        bounds,
                                                        Corners::default(),
                                                        data,
                                                        index,
                                                        false,
                                                    );
                                                }
                                            },
                                        )
                                        .size(gif_size)
                                        .flex_shrink_0(),
                                    )
                                    .child(
                                        div()
                                            .flex_1()
                                            .min_w(px(0.))
                                            .flex()
                                            .flex_col()
                                            .child(div().h(status_title_height))
                                            .child(
                                                div()
                                                    .id("status-disk-speeds")
                                                    .h(status_progress_height)
                                                    .flex()
                                                    .flex_col()
                                                    .children(self.drives.iter().map(
                                                        |(drive, values)| {
                                                            let (read, write) = match values {
                                                                Some((read, write)) => {
                                                                    (speed(*read), speed(*write))
                                                                }
                                                                None => ("—".into(), "—".into()),
                                                            };
                                                            div()
                                                                .h(status_progress_height)
                                                                .flex_shrink_0()
                                                                .flex()
                                                                .items_center()
                                                                .gap_1()
                                                                .text_sm()
                                                                .line_height(status_progress_height)
                                                                .child(
                                                                    div()
                                                                        .w(px(26.))
                                                                        .truncate()
                                                                        .child(format!("{drive}:")),
                                                                )
                                                                .child(
                                                                    div()
                                                                        .min_w(px(0.))
                                                                        .w(px(102.))
                                                                        .truncate()
                                                                        .child(format!(
                                                                            "读 {read}"
                                                                        )),
                                                                )
                                                                .child(
                                                                    div()
                                                                        .min_w(px(0.))
                                                                        .w(px(102.))
                                                                        .truncate()
                                                                        .child(format!(
                                                                            "写 {write}"
                                                                        )),
                                                                )
                                                        },
                                                    ))
                                                    .overflow_y_scrollbar(),
                                            ),
                                    )),
                            )
                            .child(
                                div()
                                    .flex()
                                    .flex_col()
                                    .h(log_height)
                                    .flex_shrink_0()
                                    .rounded_md()
                                    .border_1()
                                    .border_color(theme.border)
                                    .bg(rgb(palette::WHITE))
                                    .child(
                                        div()
                                            .id("resize-runtime-log")
                                            .h(px(12.))
                                            .flex_shrink_0()
                                            .flex()
                                            .items_center()
                                            .justify_center()
                                            .cursor_row_resize()
                                            .bg(rgb(palette::SURFACE))
                                            .hover(|style| style.bg(rgb(palette::PINK_SELECTION)))
                                            .child(
                                                div()
                                                    .w(px(32.))
                                                    .h(px(2.))
                                                    .rounded_full()
                                                    .bg(theme.muted_foreground),
                                            )
                                            .on_drag(LogResize, |_, _, _, cx| cx.new(|_| LogResize))
                                            .on_drag_move(cx.listener(
                                                move |view, event: &DragMoveEvent<LogResize>, window, cx| {
                                                    let height = window.viewport_size().height
                                                        - event.event.position.y - px(10.);
                                                    view.log_height = height.clamp(log_min_height, log_max_height);
                                                    cx.notify();
                                                },
                                            )),
                                    )
                                    .child(
                                        div()
                                            .px_3()
                                            .py_1()
                                            .border_b_1()
                                            .border_color(theme.border)
                                            .bg(rgb(palette::SURFACE))
                                            .flex()
                                            .items_center()
                                            .justify_between()
                                            .child("运行日志")
                                            .child(
                                                Button::new("copy-logs")
                                                    .label("复制日志")
                                                    .disabled(self.logs.is_empty())
                                                    .on_click(cx.listener(|view, _, _, cx| {
                                                        let text = view
                                                            .logs
                                                            .iter()
                                                            .cloned()
                                                            .collect::<Vec<_>>()
                                                            .join("\n");
                                                        cx.write_to_clipboard(
                                                            ClipboardItem::new_string(text),
                                                        );
                                                    })),
                                            ),
                                    )
                                    .child(
                                        div()
                                            .relative()
                                            .flex()
                                            .flex_1()
                                            .min_h(px(0.))
                                            .pr(Scrollbar::width())
                                            .overflow_hidden()
                                            .child(log_entries)
                                            .child(
                                                div()
                                                    .absolute()
                                                    .top_0()
                                                    .bottom_0()
                                                    .right_0()
                                                    .w(Scrollbar::width())
                                                    .child(
                                                        Scrollbar::vertical(&self.log_scroll)
                                                            .mode(ScrollbarMode::Always)
                                                            .viewport_from_layout(),
                                                    ),
                                            ),
                                    ),
                            ),
                    )
                    .child(sidebar),
            )
            .into_any_element()
    }
}

fn main() {
    let mut args = std::env::args_os().skip(1);
    let first = args.next();
    let auto_start = first.as_deref().is_some_and(|arg| arg == "--smoke-result");
    let manual_smoke = first.as_deref().is_some_and(|arg| arg == "--smoke-manual");
    let (smoke_result, paths) = if auto_start || manual_smoke {
        (
            args.next().map(PathBuf::from),
            args.map(PathBuf::from).collect::<Vec<_>>(),
        )
    } else if first.as_deref().is_some_and(|arg| arg == shell_menu::OPEN_ARGUMENT) {
        (None, args.map(PathBuf::from).collect())
    } else {
        (
            None,
            first.into_iter().chain(args).map(PathBuf::from).collect(),
        )
    };
    let Some(_instance) = instance::InstanceGuard::acquire() else {
        if !auto_start && !manual_smoke && !paths.is_empty()
            && let Err(error) = instance::forward_paths(&paths)
        {
            instance::show_open_error(error);
        }
        return;
    };
    if !auto_start && !manual_smoke {
        let _ = shell_menu::add_missing_icon();
    }
    gpui_kit::application()
        .with_assets(gpui_kit::assets::Assets)
        .run(move |cx| {
            gpui_kit::init(cx);
            Theme::change(ThemeMode::Light, None, cx);
            Theme::update(cx, |theme| {
                let colors = &mut theme.colors;
                colors.background = rgb(palette::WHITE).into();
                colors.foreground = rgb(palette::INK).into();
                colors.border = rgb(palette::LINE).into();
                colors.primary = rgb(palette::PINK).into();
                colors.primary_foreground = rgb(palette::INK).into();
                colors.button_primary = colors.primary;
                colors.button_primary_foreground = colors.primary_foreground;
                colors.button_primary_hover = rgb(palette::PINK_HOVER).into();
                colors.button_primary_active = rgb(palette::PINK_ACTIVE).into();
                colors.table_active = rgb(palette::PINK_SELECTION).into();
                colors.table_active_border = rgb(palette::GOLD_BORDER).into();
                colors.table_even = rgb(palette::SURFACE).into();
                colors.table_hover = rgb(palette::PINK_SELECTION).into();
                colors.selection = rgb(palette::PINK_SELECTION).into();
                colors.muted_foreground = rgb(palette::INK).into();
            });
            let restored = placement::restore(cx);
            gpui_kit::open_window(
                WindowOptions {
                    titlebar: Some(TitlebarOptions {
                        title: Some(format!("千岁解压 · ChitoseExtract {APP_VERSION}").into()),
                        ..Default::default()
                    }),
                    window_bounds: Some(restored.map(|(bounds, _)| bounds).unwrap_or_else(|| {
                        WindowBounds::centered(None, size(px(1040.), px(680.)), cx)
                    })),
                    display_id: restored.map(|(_, display)| display),
                    ..Default::default()
                },
                cx,
                move |window, cx| {
                    cx.new(|cx| {
                        let mut view = Workspace::new(window, cx, smoke_result, auto_start);
                        view.add_paths(paths, cx);
                        if !auto_start && !manual_smoke
                            && let Some(directory) = instance::open_requests_dir()
                        {
                            cx.spawn(async move |this, cx| {
                                loop {
                                    cx.background_executor().timer(Duration::from_millis(250)).await;
                                    let result = this.update(cx, |view, cx| {
                                        if !view.busy && !view.closing && !view.backend_stopped {
                                            let paths = instance::take_paths(&directory);
                                            if !paths.is_empty() {
                                                view.add_paths(paths, cx);
                                            }
                                        }
                                    });
                                    if result.is_err() {
                                        break;
                                    }
                                }
                            })
                            .detach();
                        }
                        if auto_start {
                            view.start(window, cx);
                        }
                        view
                    })
                },
            )
            .expect("open ChitoseExtract prototype window");
            cx.activate(true);
        });
}
