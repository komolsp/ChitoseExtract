use std::collections::BTreeSet;

use async_channel::Sender;
use gpui_kit::{
    component::menu::{ContextMenuExt, PopupMenuItem},
    component::{
        ActiveTheme, Disableable,
        button::{Button, ButtonVariants},
        checkbox::Checkbox,
        input::{Input, InputEvent, InputState},
        scroll::{Scrollbar, ScrollbarMode},
    },
    prelude::FluentBuilder,
    *,
};

use crate::engine::{PasswordRow, Request};

const ADDED_TIME_WIDTH: Pixels = px(165.);

#[repr(C)]
#[derive(Default)]
struct SystemTime {
    year: u16,
    month: u16,
    day_of_week: u16,
    day: u16,
    hour: u16,
    minute: u16,
    second: u16,
    milliseconds: u16,
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn GetLocalTime(time: *mut SystemTime);
}

fn local_add_time() -> String {
    let mut time = SystemTime::default();
    unsafe { GetLocalTime(&mut time) };
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02}",
        time.year, time.month, time.day, time.hour, time.minute
    )
}

pub struct PasswordEditor {
    rows: Vec<PasswordRow>,
    original: Vec<PasswordRow>,
    selected: BTreeSet<usize>,
    scroll: ScrollHandle,
    editing: Option<usize>,
    input: Entity<InputState>,
    focus: FocusHandle,
    commands: Sender<Request>,
    pub error: Option<String>,
    pub saving: bool,
}

impl PasswordEditor {
    pub fn new(
        rows: Vec<PasswordRow>,
        commands: Sender<Request>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Self {
        let input = cx.new(|cx| InputState::new(window, cx).placeholder("新密码"));
        cx.subscribe_in(&input, window, |view, _, event, window, cx| {
            if matches!(event, InputEvent::PressEnter { .. }) {
                view.accept_text(window, cx);
            }
        })
        .detach();
        let focus = cx.focus_handle();
        window.focus(&focus, cx);
        Self {
            original: rows.clone(),
            rows,
            selected: BTreeSet::new(),
            scroll: ScrollHandle::new(),
            editing: None,
            input,
            focus,
            commands,
            error: None,
            saving: false,
        }
    }

    pub fn has_changes(&self) -> bool {
        self.rows != self.original
    }

    fn add_lines(&mut self, input: &str, cx: &mut Context<Self>) {
        self.selected.clear();
        let mut first = None;
        let added_at = local_add_time();
        for line in input.lines() {
            let value = line.split('\t').next().unwrap_or_default();
            if value.is_empty() {
                continue;
            }
            if let Some(index) = self.rows.iter().position(|row| row.password == value) {
                first.get_or_insert(index);
                self.selected.insert(index);
                continue;
            }
            first.get_or_insert(self.rows.len());
            self.selected.insert(self.rows.len());
            self.rows.push(PasswordRow {
                password: value.into(),
                add_date: added_at.clone(),
                hit_count: 0,
                last_hit_date: String::new(),
            });
        }
        if let Some(index) = first {
            self.scroll.scroll_to_item(index);
        }
        cx.notify();
    }

    fn accept_text(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let text = self.input.read(cx).value().to_string();
        if text.is_empty() {
            return;
        }
        if let Some(index) = self.editing {
            if self
                .rows
                .iter()
                .enumerate()
                .any(|(i, row)| i != index && row.password == text)
            {
                self.error = Some("这个密码已经存在".into());
                cx.notify();
                return;
            }
            self.rows[index].password = text;
            self.editing = None;
        } else {
            self.add_lines(&text, cx);
        }
        self.error = None;
        self.input
            .update(cx, |input, cx| input.set_value("", window, cx));
        cx.notify();
    }

    fn edit_selected(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.selected.len() != 1 {
            return;
        }
        let index = *self.selected.first().unwrap();
        self.editing = Some(index);
        let text = self.rows[index].password.clone();
        self.input.update(cx, |input, cx| {
            input.set_value(text, window, cx);
            input.focus(window, cx);
        });
        cx.notify();
    }

    fn delete_selected(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        for &index in self.selected.iter().rev() {
            self.rows.remove(index);
        }
        self.selected.clear();
        self.editing = None;
        self.input
            .update(cx, |input, cx| input.set_value("", window, cx));
        cx.notify();
    }

    fn move_selected(&mut self, amount: isize, cx: &mut Context<Self>) {
        if self.selected.len() != 1 {
            return;
        }
        let index = *self.selected.first().unwrap();
        let Some(target) = index
            .checked_add_signed(amount)
            .filter(|target| *target < self.rows.len())
        else {
            return;
        };
        self.rows.swap(index, target);
        self.selected = BTreeSet::from([target]);
        self.editing = None;
        cx.notify();
    }

    fn paste(&mut self, cx: &mut Context<Self>) {
        if let Some(text) = cx.read_from_clipboard().and_then(|item| item.text()) {
            self.add_lines(&text, cx);
        }
    }

    fn copy(&self, cx: &mut Context<Self>) {
        if !self.selected.is_empty() {
            let text = self
                .selected
                .iter()
                .map(|idx| self.rows[*idx].password.as_str())
                .collect::<Vec<_>>()
                .join("\n");
            cx.write_to_clipboard(ClipboardItem::new_string(text));
        }
    }

    fn save(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.editing.is_some() {
            self.accept_text(window, cx);
            if self.error.is_some() {
                return;
            }
        }
        if self
            .commands
            .try_send(Request::SavePasswords {
                rows: self.rows.clone(),
            })
            .is_ok()
        {
            self.error = None;
            self.saving = true;
        } else {
            self.error = Some("后台连接已关闭".into());
        }
        cx.notify();
    }
}

impl Render for PasswordEditor {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let theme = cx.theme();
        let single = self.selected.len() == 1;
        let has_selection = !self.selected.is_empty();
        let owner = cx.entity().downgrade();
        let rows = self.rows.iter().enumerate().map(|(index, row)| {
            let selected = self.selected.contains(&index);
            div()
                .id(("password-row", index))
                .flex()
                .items_center()
                .gap_2()
                .p_2()
                .border_b_1()
                .border_color(theme.border)
                .bg(rgb(if selected {
                    crate::palette::PINK_SELECTION
                } else {
                    0xffffff
                }))
                .on_mouse_down(
                    MouseButton::Right,
                    cx.listener(move |view, _, window, cx| {
                        window.focus(&view.focus, cx);
                        if !view.selected.contains(&index) {
                            view.selected = BTreeSet::from([index]);
                            cx.notify();
                        }
                    }),
                )
                .on_click(cx.listener(move |view, event: &ClickEvent, window, cx| {
                    window.focus(&view.focus, cx);
                    if !event.modifiers().control {
                        view.selected.clear();
                    }
                    view.selected.insert(index);
                    if event.click_count() == 2 {
                        view.edit_selected(window, cx);
                    }
                    cx.notify();
                }))
                .child(
                    Checkbox::new(("password-select", index))
                        .checked(selected)
                        .on_click(cx.listener(move |view, checked, _, cx| {
                            cx.stop_propagation();
                            if *checked {
                                view.selected.insert(index);
                            } else {
                                view.selected.remove(&index);
                            }
                            cx.notify();
                        })),
                )
                .child(div().flex_1().truncate().child(row.password.clone()))
                .child(div().w(ADDED_TIME_WIDTH).child(if row.add_date.is_empty() {
                    "今日".into()
                } else {
                    row.add_date.clone()
                }))
                .child(div().w(px(75.)).child(row.hit_count.to_string()))
                .child(div().w(px(125.)).child(row.last_hit_date.clone()))
                .context_menu({
                    let owner = owner.clone();
                    move |menu, _, _| {
                        let copy = owner.clone();
                        let paste = owner.clone();
                        let edit = owner.clone();
                        let delete = owner.clone();
                        let all = owner.clone();
                        menu.item(PopupMenuItem::new("复制密码").on_click(move |_, _, cx| {
                            let _ = copy.update(cx, |view, cx| view.copy(cx));
                        }))
                        .item(PopupMenuItem::new("粘贴并添加").on_click(move |_, _, cx| {
                            let _ = paste.update(cx, |view, cx| view.paste(cx));
                        }))
                        .item(PopupMenuItem::new("编辑").on_click(move |_, window, cx| {
                            let _ = edit.update(cx, |view, cx| view.edit_selected(window, cx));
                        }))
                        .item(PopupMenuItem::new("删除").on_click(move |_, window, cx| {
                            let _ = delete.update(cx, |view, cx| view.delete_selected(window, cx));
                        }))
                        .item(PopupMenuItem::new("全选").on_click(move |_, _, cx| {
                            let _ = all.update(cx, |view, cx| {
                                view.selected = (0..view.rows.len()).collect();
                                cx.notify();
                            });
                        }))
                    }
                })
        });
        div()
            .id("passwords")
            .flex()
            .flex_col()
            .flex_1()
            .min_h(px(0.))
            .gap_3()
            .track_focus(&self.focus)
            .on_key_down(cx.listener(|view, event: &KeyDownEvent, window, cx| {
                if view.input.read(cx).focus_handle(cx).is_focused(window) {
                    return;
                }
                let key = &event.keystroke;
                match (key.modifiers.control, key.key.as_str()) {
                    (true, "v") => view.paste(cx),
                    (true, "c") => view.copy(cx),
                    (true, "a") => {
                        view.selected = (0..view.rows.len()).collect();
                        cx.notify();
                    }
                    (false, "delete") => view.delete_selected(window, cx),
                    (false, "f2") => view.edit_selected(window, cx),
                    _ => return,
                }
                cx.stop_propagation();
            }))
            .child(
                div()
                    .flex()
                    .gap_2()
                    .child(div().flex_1().child(Input::new(&self.input)))
                    .child(
                        Button::new("password-add")
                            .label(if self.editing.is_some() {
                                "确认编辑"
                            } else {
                                "添加"
                            })
                            .on_click(
                                cx.listener(|view, _, window, cx| view.accept_text(window, cx)),
                            ),
                    )
                    .child(
                        Button::new("password-paste")
                            .label("粘贴并添加")
                            .on_click(cx.listener(|view, _, _, cx| view.paste(cx))),
                    ),
            )
            .child(
                div()
                    .flex()
                    .gap_2()
                    .p_2()
                    .pr(px(8.) + Scrollbar::width())
                    .rounded_md()
                    .bg(rgb(crate::palette::SURFACE))
                    .child(div().flex_1().pl_6().child("密码"))
                    .child(div().w(ADDED_TIME_WIDTH).child("添加时间"))
                    .child(div().w(px(75.)).child("命中次数"))
                    .child(div().w(px(125.)).child("最近命中日期")),
            )
            .child(
                div()
                    .relative()
                    .min_h(px(0.))
                    .flex_1()
                    .overflow_hidden()
                    .border_1()
                    .border_color(theme.border)
                    .rounded_md()
                    .child(
                        div()
                            .id("password-list")
                            .size_full()
                            .pr(Scrollbar::width())
                            .overflow_y_scroll()
                            .track_scroll(&self.scroll)
                            .children(rows),
                    )
                    .child(
                        div()
                            .absolute()
                            .top_0()
                            .bottom_0()
                            .right_0()
                            .w(Scrollbar::width())
                            .child(
                                Scrollbar::vertical(&self.scroll)
                                    .mode(ScrollbarMode::Always)
                                    .viewport_from_layout(),
                            ),
                    ),
            )
            .child(
                div()
                    .flex()
                    .gap_2()
                    .flex_wrap()
                    .child(
                        Button::new("password-copy")
                            .label("复制")
                            .disabled(!has_selection)
                            .on_click(cx.listener(|view, _, _, cx| view.copy(cx))),
                    )
                    .child(
                        Button::new("password-edit")
                            .label("编辑")
                            .disabled(!single)
                            .on_click(
                                cx.listener(|view, _, window, cx| view.edit_selected(window, cx)),
                            ),
                    )
                    .child(
                        Button::new("password-delete")
                            .label("删除")
                            .disabled(!has_selection)
                            .on_click(
                                cx.listener(|view, _, window, cx| view.delete_selected(window, cx)),
                            ),
                    )
                    .child(
                        Button::new("password-up")
                            .label("上移")
                            .disabled(!single)
                            .on_click(cx.listener(|view, _, _, cx| view.move_selected(-1, cx))),
                    )
                    .child(
                        Button::new("password-down")
                            .label("下移")
                            .disabled(!single)
                            .on_click(cx.listener(|view, _, _, cx| view.move_selected(1, cx))),
                    )
                    .child(
                        Button::new("password-all")
                            .label("全选")
                            .on_click(cx.listener(|view, _, _, cx| {
                                view.selected = (0..view.rows.len()).collect();
                                cx.notify();
                            })),
                    ),
            )
            .when_some(self.error.clone(), |view, error| {
                view.child(div().text_color(rgb(0x992347)).child(error))
            })
            .child(
                div()
                    .flex()
                    .gap_2()
                    .child(
                        Button::new("password-save")
                            .label("保存密码库")
                            .primary()
                            .disabled(self.saving)
                            .on_click(cx.listener(|view, _, window, cx| view.save(window, cx))),
                    )
                    .child(
                        Button::new("password-open")
                            .label("打开 password.txt")
                            .on_click(cx.listener(|view, _, _, _| {
                                let _ = view.commands.try_send(Request::OpenPasswordFile);
                            })),
                    ),
            )
    }
}
