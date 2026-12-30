use std::{collections::BTreeMap, path::PathBuf};
use std::sync::{Arc, LazyLock};

use async_channel::Sender;
use gpui_kit::{
    component::{
        ActiveTheme, Disableable, IconName,
        button::{Button, ButtonVariants},
        checkbox::Checkbox,
        input::{Input, InputState, Textarea, TextareaState},
        menu::{DropdownMenu, PopupMenuItem},
        scroll::ScrollableElement,
    },
    prelude::FluentBuilder,
    *,
};
use serde_json::Value;

use crate::{
    engine::{CustomFilterRule, FilterExtensions, FilterMatchKind, Request, SettingsData},
    palette, shell_menu, status_gif,
};

const ABOUT: &str = "关于";
static GITHUB_ICON: LazyLock<Arc<Image>> = LazyLock::new(|| {
    Arc::new(Image::from_bytes(ImageFormat::Png, include_bytes!("../../assets/github.png").to_vec()))
});
static FORUM_ICON: LazyLock<Arc<Image>> = LazyLock::new(|| {
    Arc::new(Image::from_bytes(ImageFormat::Png, include_bytes!("../../assets/south-plus.png").to_vec()))
});

fn about_page(window: &mut Window, cx: &mut App) -> impl IntoElement + use<> {
    let scale = window.scale_factor();
    let pixels = (160. * scale).round() as u32;
    let gif = window.use_asset::<status_gif::StatusGif>(&pixels, cx).flatten();
    let link = |id: &'static str, icon: Arc<Image>, url: &'static str| {
        div().id(id).cursor_pointer().size(px(38.)).rounded_full()
            .flex().items_center().justify_center()
            .hover(|style| style.bg(rgb(palette::PINK_SELECTION)))
            .on_click(move |_, _, cx| cx.open_url(url))
            .child(img(icon).size(px(22.)))
    };
    div().flex().flex_col().flex_1().flex_shrink_0()
        .min_h(px(330.)).items_center().justify_center().gap_2()
        .child(div().size(px(pixels as f32 / scale)).flex_shrink_0()
            .when_some(gif, |view, data| view.child(img(data).id("about-gif").size_full())))
        .child(div().text_size(px(28.)).font_weight(FontWeight::BOLD).child("千岁解压"))
        .child(div().flex().items_center().gap_2()
            .child(div().text_size(px(18.)).child("ChitoseExtract"))
            .child(div().rounded_full().bg(rgb(palette::PINK)).px_2().py_1()
                .text_sm().child(format!("v{}", crate::APP_VERSION))))
        .child(div().flex().items_center().text_size(px(14.)).font_family("Segoe Script")
            .text_color(rgb(0x89576a))
            .child("Powered by ")
            .child(div().font_family("KaiTi").child("光默"))
            .child("komo"))
        .child(div().flex().items_center().gap_2()
            .child(link("about-github", GITHUB_ICON.clone(), "https://github.com/komolsp/ChitoseExtract"))
            .child(link("about-forum", FORUM_ICON.clone(), "https://www.south-plus.net/u.php?action-topic-uid-1180561.html")))
}

pub struct SettingsEditor {
    data: SettingsData,
    inputs: BTreeMap<String, Entity<InputState>>,
    appended_keywords: BTreeMap<String, Entity<TextareaState>>,
    expanded_keywords: Option<usize>,
    custom_rules: Vec<CustomFilterRow>,
    next_custom_rule_id: usize,
    section: String,
    template_dirty: bool,
    revision: u64,
    preview: String,
    profile: PathBuf,
    commands: Sender<Request>,
    shell_menu_enabled: bool,
    shell_menu_error: Option<String>,
    pub error: Option<String>,
    pub saving: bool,
}

struct CustomFilterRow {
    id: usize,
    name: Entity<InputState>,
    kind: FilterMatchKind,
    terms: Entity<TextareaState>,
    enabled: bool,
}

fn terms_input(
    terms: &[String],
    window: &mut Window,
    cx: &mut Context<SettingsEditor>,
) -> Entity<TextareaState> {
    cx.new(|cx| {
        TextareaState::new(window, cx)
            .rows(2)
            .placeholder("每行一项")
            .default_value(terms.join("\n"))
    })
}

fn read_terms(input: &Entity<TextareaState>, cx: &App) -> Vec<String> {
    input
        .read(cx)
        .value()
        .lines()
        .map(str::trim)
        .filter(|term| !term.is_empty())
        .map(str::to_owned)
        .collect()
}

impl CustomFilterRow {
    fn new(
        id: usize,
        rule: CustomFilterRule,
        window: &mut Window,
        cx: &mut Context<SettingsEditor>,
    ) -> Self {
        Self {
            id,
            name: cx.new(|cx| {
                InputState::new(window, cx)
                    .placeholder("规则名称")
                    .default_value(rule.name)
            }),
            kind: rule.kind,
            terms: terms_input(&rule.terms, window, cx),
            enabled: rule.enabled,
        }
    }
}

struct TemplateDrag {
    index: usize,
    label: String,
}

struct DragPreview(String);

impl Render for DragPreview {
    fn render(&mut self, _: &mut Window, _: &mut Context<Self>) -> impl IntoElement {
        div()
            .p_2()
            .bg(rgb(palette::PINK_SELECTION))
            .rounded_md()
            .child(self.0.clone())
    }
}

impl SettingsEditor {
    pub fn new(
        mut data: SettingsData,
        profile: PathBuf,
        commands: Sender<Request>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Self {
        let inputs = data
            .fields
            .iter()
            .filter(|field| matches!(field.kind.as_str(), "directory" | "number" | "proxy"))
            .map(|field| {
                let value = field
                    .value
                    .as_str()
                    .map(ToOwned::to_owned)
                    .unwrap_or_else(|| field.value.to_string());
                let input = cx.new(|cx| {
                    let input = InputState::new(window, cx).default_value(value);
                    if field.kind == "proxy" {
                        input.placeholder("例如 http://127.0.0.1:7890")
                    } else {
                        input
                    }
                });
                (field.key.clone(), input)
            })
            .collect();
        let extensions = std::mem::take(&mut data.filter_extensions);
        let appended_keywords = data
            .fields
            .iter()
            .filter_map(|field| {
                let rule = field.key.strip_prefix("filter_rules.")?;
                let terms = extensions
                    .appended_keywords
                    .get(rule)
                    .map(Vec::as_slice)
                    .unwrap_or_default();
                Some((rule.to_owned(), terms_input(terms, window, cx)))
            })
            .collect();
        let next_custom_rule_id = extensions.custom_rules.len();
        let custom_rules = extensions
            .custom_rules
            .into_iter()
            .enumerate()
            .map(|(id, rule)| CustomFilterRow::new(id, rule, window, cx))
            .collect();
        let section = data
            .fields
            .first()
            .map(|field| field.section.clone())
            .unwrap_or_default();
        let (shell_menu_enabled, shell_menu_error) = match shell_menu::enabled() {
            Ok(enabled) => (enabled, None),
            Err(error) => (false, Some(format!("读取右键菜单失败：{error}"))),
        };
        let mut editor = Self {
            data,
            inputs,
            appended_keywords,
            expanded_keywords: None,
            custom_rules,
            next_custom_rule_id,
            section,
            template_dirty: false,
            revision: 0,
            preview: String::new(),
            profile,
            commands,
            shell_menu_enabled,
            shell_menu_error,
            error: None,
            saving: false,
        };
        editor.request_preview();
        editor
    }

    fn request_preview(&mut self) {
        self.revision += 1;
        let _ = self.commands.try_send(Request::Preview {
            template: self.data.template.clone(),
            revision: self.revision,
        });
    }

    pub fn update_preview(&mut self, revision: u64, text: String, cx: &mut Context<Self>) {
        if self.revision == revision {
            self.preview = text;
            cx.notify();
        }
    }

    fn move_field(&mut self, from: usize, to: usize, cx: &mut Context<Self>) {
        if from == to {
            return;
        }
        let field = self.data.template.remove(from);
        self.data.template.insert(to, field);
        self.template_dirty = true;
        self.request_preview();
        cx.notify();
    }

    fn set_template_field_enabled(&mut self, index: usize, enabled: bool, cx: &mut Context<Self>) {
        self.data.template[index].enabled = enabled;
        self.template_dirty = true;
        self.request_preview();
        cx.notify();
    }

    fn save(&mut self, cx: &mut Context<Self>) {
        let values = self
            .data
            .fields
            .iter()
            .map(|field| {
                let value = self
                    .inputs
                    .get(&field.key)
                    .map(|input| Value::String(input.read(cx).value().to_string()))
                    .unwrap_or_else(|| field.value.clone());
                (field.key.clone(), value)
            })
            .collect();
        let command = Request::SaveSettings {
            values,
            template: self.template_dirty.then(|| self.data.template.clone()),
            filter_extensions: FilterExtensions {
                appended_keywords: self
                    .appended_keywords
                    .iter()
                    .filter_map(|(rule, input)| {
                        let terms = read_terms(input, cx);
                        (!terms.is_empty()).then(|| (rule.clone(), terms))
                    })
                    .collect(),
                custom_rules: self
                    .custom_rules
                    .iter()
                    .map(|row| CustomFilterRule {
                        name: row.name.read(cx).value().to_string(),
                        enabled: row.enabled,
                        kind: row.kind,
                        terms: read_terms(&row.terms, cx),
                    })
                    .collect(),
            },
        };
        if self.commands.try_send(command).is_ok() {
            self.saving = true;
            self.error = None;
        } else {
            self.error = Some("后台连接已关闭".into());
        }
        cx.notify();
    }

    fn custom_filters(&self, cx: &Context<Self>) -> impl IntoElement {
        let border = cx.theme().border;
        div()
            .mt_2()
            .p_2()
            .border_1()
            .border_color(border)
            .rounded_md()
            .flex()
            .flex_col()
            .gap_2()
            .child(
                div()
                    .flex()
                    .items_center()
                    .gap_3()
                    .child(div().font_weight(FontWeight::SEMIBOLD).child("自定义规则"))
                    .child(Button::new("add-custom-filter").label("添加规则").on_click(
                        cx.listener(|view, _, window, cx| {
                            let row = CustomFilterRow::new(
                                view.next_custom_rule_id,
                                CustomFilterRule {
                                    name: String::new(),
                                    enabled: true,
                                    kind: FilterMatchKind::Keyword,
                                    terms: Vec::new(),
                                },
                                window,
                                cx,
                            );
                            view.next_custom_rule_id += 1;
                            row.name.update(cx, |input, cx| input.focus(window, cx));
                            view.custom_rules.insert(0, row);
                            cx.notify();
                        }),
                    )),
            )
            .when(!self.custom_rules.is_empty(), |panel| {
                panel.child(
                    div()
                        .text_sm()
                        .text_color(rgb(0x756259))
                        .child("每行一项 · 关键词按路径包含匹配 · 后缀仅匹配文件"),
                )
            })
            .children(self.custom_rules.iter().enumerate().map(|(index, row)| {
                let id = row.id;
                div()
                    .id(("custom-filter", id))
                    .flex()
                    .flex_col()
                    .gap_2()
                    .p_2()
                    .border_1()
                    .border_color(border)
                    .rounded_md()
                    .child(
                        div()
                            .flex()
                            .items_center()
                            .gap_2()
                            .child(
                                Checkbox::new("enabled")
                                    .label("启用")
                                    .checked(row.enabled)
                                    .on_click(cx.listener(move |view, enabled, _, cx| {
                                        view.custom_rules[index].enabled = *enabled;
                                        cx.notify();
                                    })),
                            )
                            .child(div().flex_1().child(Input::new(&row.name)))
                            .children(
                                [
                                    (FilterMatchKind::Keyword, "关键词"),
                                    (FilterMatchKind::Suffix, "后缀"),
                                ]
                                .into_iter()
                                .enumerate()
                                .map(
                                    |(kind_index, (kind, label))| {
                                        Button::new(("filter-kind", kind_index))
                                            .label(label)
                                            .when(row.kind == kind, Button::primary)
                                            .on_click(cx.listener(move |view, _, _, cx| {
                                                view.custom_rules[index].kind = kind;
                                                cx.notify();
                                            }))
                                    },
                                ),
                            )
                            .child(Button::new("remove").label("删除").on_click(cx.listener(
                                move |view, _, _, cx| {
                                    view.custom_rules.remove(index);
                                    cx.notify();
                                },
                            ))),
                    )
                    .child(Textarea::new(&row.terms))
            }))
    }

    fn template(&self, cx: &mut Context<Self>) -> impl IntoElement {
        let theme = cx.theme();
        let has_enabled_fields = self.data.template.iter().any(|field| field.enabled);
        let fields = self
            .data
            .template
            .iter()
            .enumerate()
            .filter(|(_, field)| field.enabled)
            .map(|(index, field)| {
                let (label, brackets) = match field.brackets.as_str() {
                    "round" if field.key == "cv_list_str" => {
                        (format!("(CV {})", field.label), "( )")
                    }
                    "round" => (format!("({})", field.label), "( )"),
                    "square" => (format!("[{}]", field.label), "[ ]"),
                    _ => (field.label.clone(), "无括号"),
                };
                div()
                    .id(("template-field", index))
                    .flex()
                    .flex_col()
                    .flex_shrink_0()
                    .min_w(px(116.))
                    .border_1()
                    .border_color(rgb(palette::GOLD_BORDER))
                    .rounded_md()
                    .overflow_hidden()
                    .on_drop(cx.listener(move |view, drag: &TemplateDrag, _, cx| {
                        view.move_field(drag.index, index, cx);
                    }))
                    .child(
                        div()
                            .id(("template-drag", index))
                            .h(px(38.))
                            .flex()
                            .items_center()
                            .justify_center()
                            .cursor_move()
                            .whitespace_nowrap()
                            .px_3()
                            .bg(rgb(palette::SURFACE))
                            .hover(|style| style.bg(rgb(palette::PINK_SELECTION)))
                            .font_weight(FontWeight::SEMIBOLD)
                            .child(label.clone())
                            .on_drag(TemplateDrag { index, label }, |drag, _, _, cx| {
                                cx.new(|_| DragPreview(drag.label.clone()))
                            }),
                    )
                    .child(
                        div()
                            .h(px(40.))
                            .flex()
                            .items_center()
                            .justify_center()
                            .gap_2()
                            .px_2()
                            .border_t_1()
                            .border_color(rgb(palette::LINE))
                            .when(field.wrappable, |row| {
                                row.child(
                                    Button::new(("brackets", index)).label(brackets).on_click(
                                        cx.listener(move |view, _, _, cx| {
                                            let brackets = &mut view.data.template[index].brackets;
                                            *brackets = match brackets.as_str() {
                                                "none" => "square",
                                                "square" => "round",
                                                _ => "none",
                                            }
                                            .into();
                                            view.template_dirty = true;
                                            view.request_preview();
                                            cx.notify();
                                        }),
                                    ),
                                )
                            })
                            .child(
                                Checkbox::new(("template-check", index))
                                    .checked(true)
                                    .label("启用")
                                    .on_click(cx.listener(move |view, checked, _, cx| {
                                        view.set_template_field_enabled(index, *checked, cx);
                                    })),
                            ),
                    )
            });

        let (unused_locales, unused_fields): (Vec<_>, Vec<_>) = self
            .data
            .template
            .iter()
            .enumerate()
            .filter(|(_, field)| !field.enabled)
            .partition(|(_, field)| field.key.starts_with("rjcode_"));
        let unused_locales = unused_locales
            .into_iter()
            .map(|(index, field)| (index, field.label.clone()))
            .collect::<Vec<_>>();
        let owner = cx.weak_entity();

        div()
            .flex()
            .flex_col()
            .gap_3()
            .p_3()
            .border_1()
            .border_color(theme.border)
            .rounded_md()
            .child(
                div()
                    .flex()
                    .flex_wrap()
                    .items_center()
                    .gap_3()
                    .child(div().font_weight(FontWeight::SEMIBOLD).child("命名模板"))
                    .child(
                        div()
                            .text_sm()
                            .text_color(rgb(0x756259))
                            .child("拖动字段文字调整顺序  ·  点按括号可切换类型"),
                    ),
            )
            .when(has_enabled_fields, |editor| {
                editor.child(
                    div()
                        .id("template-strip")
                        .flex()
                        .w_full()
                        .min_w(px(0.))
                        .child(div().flex().flex_shrink_0().gap_2().pb_2().children(fields))
                        .overflow_x_scrollbar(),
                )
            })
            .child(
                div()
                    .flex()
                    .flex_wrap()
                    .items_center()
                    .gap_2()
                    .children(unused_fields.into_iter().map(|(index, field)| {
                        Button::new(("template-add", index))
                            .label(format!("＋ {}", field.label))
                            .on_click(cx.listener(move |view, _, _, cx| {
                                view.set_template_field_enabled(index, true, cx);
                            }))
                    }))
                    .when(!unused_locales.is_empty(), |row| {
                        row.child(
                            Button::new("template-add-rj-locales")
                                .label("多语种 RJ 号")
                                .icon(IconName::ChevronDown)
                                .dropdown_menu(move |menu, _, _| {
                                    unused_locales.iter().fold(menu, |menu, (index, label)| {
                                        let owner = owner.clone();
                                        let index = *index;
                                        menu.item(PopupMenuItem::new(label.clone()).on_click(
                                            move |_, _, cx| {
                                                let _ = owner.update(cx, |view, cx| {
                                                    view.set_template_field_enabled(
                                                        index, true, cx,
                                                    );
                                                });
                                            },
                                        ))
                                    })
                                }),
                        )
                    }),
            )
            .child(
                div()
                    .bg(rgb(palette::GOLD_WASH))
                    .p_3()
                    .rounded_md()
                    .child(format!("示例预览  {}", self.preview)),
            )
    }
}

impl SettingsEditor {
    fn config_actions(&self, cx: &mut Context<Self>) -> impl IntoElement + use<> {
        let profile = self.profile.join("config.yaml");
        div()
            .flex()
            .items_center()
            .gap_2()
            .child(
                Button::new("import-legacy")
                    .label("导入旧版配置…")
                    .disabled(self.saving)
                    .on_click(cx.listener(|view, _, _, cx| {
                        let selected = cx.prompt_for_paths(PathPromptOptions {
                            files: false,
                            directories: true,
                            multiple: false,
                            prompt: Some("请选择含有旧版 config.yaml 的目录".into()),
                        });
                        let commands = view.commands.clone();
                        cx.spawn(async move |view, cx| {
                            if let Ok(Ok(Some(paths))) = selected.await
                                && let Some(path) = paths.into_iter().next()
                            {
                                let _ = view.update(cx, |editor, cx| {
                                    if commands
                                        .try_send(Request::ImportLegacy { path })
                                        .is_ok()
                                    {
                                        editor.saving = true;
                                        editor.error = None;
                                        cx.notify();
                                    }
                                });
                            }
                        })
                        .detach();
                    })),
            )
            .child(
                Button::new("advanced-settings")
                    .label("打开 config.yaml")
                    .on_click(move |_, _, _| {
                        let _ = std::process::Command::new("notepad.exe")
                            .arg(&profile)
                            .spawn();
                    }),
            )
    }
}

impl Render for SettingsEditor {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let about = (self.section == ABOUT).then(|| about_page(window, cx));
        let theme = cx.theme();
        let window_handle = window.window_handle();
        let mut sections = self
            .data
            .fields
            .iter()
            .map(|field| field.section.as_str())
            .collect::<Vec<_>>();
        sections.dedup();
        sections.push(ABOUT);
        let enabled = |key: &str| {
            self.data.fields.iter().find(|field| field.key == key)
                .and_then(|field| field.value.as_bool()).unwrap_or(true)
        };
        let format_enabled = enabled("subtitle_format_enabled");
        let script_enabled = enabled("subtitle_script_enabled");
        let archive_option = |key: &str| {
            self.data.fields.iter().find(|field| field.key == key)
                .and_then(|field| field.value.as_str()).unwrap_or_default()
        };
        let by_cv = archive_option("archive_group") == "cv";
        let preview = match archive_option("archive_group") {
            "maker" => "音声库 ／ 社团名称 ／ 作品文件夹",
            "cv" => match archive_option("archive_multi_cv") {
                "combined" => "音声库 ／ CV 甲、CV 乙 ／ 作品文件夹",
                "multiple" => "音声库 ／ 多人作品 ／ 作品文件夹",
                _ => "音声库 ／ CV 甲 ／ 作品文件夹",
            },
            _ => "音声库 ／ 作品文件夹",
        };
        let fields = self
            .data
            .fields
            .iter()
            .enumerate()
            .filter(|(_, field)| field.section == self.section && (by_cv || field.key != "archive_multi_cv"))
            .map(|(index, field)| {
                let label = field.label.clone();
                let disabled = match field.key.as_str() {
                    "lyrics_target" | "subtitle_recycle_source" => !format_enabled,
                    "subtitle_script" | "subtitle_convert_text" | "subtitle_convert_name" => !script_enabled,
                    _ => false,
                };
                if field.kind == "check" {
                    let keyword_input = field
                        .key
                        .strip_prefix("filter_rules.")
                        .and_then(|rule| self.appended_keywords.get(rule));
                    let expanded = self.expanded_keywords == Some(index);
                    return div()
                        .flex()
                        .flex_col()
                        .flex_shrink_0()
                        .gap_1()
                        .p_1()
                        .child(
                            div()
                                .flex()
                                .items_center()
                                .gap_2()
                                .child(
                                    Checkbox::new(("setting-check", index))
                                        .label(label)
                                        .disabled(disabled)
                                        .checked(field.value.as_bool().unwrap_or(false))
                                        .on_click(cx.listener(move |view, checked, _, cx| {
                                            view.data.fields[index].value = Value::Bool(*checked);
                                            cx.notify();
                                        })),
                                )
                                .when_some(keyword_input.cloned(), |header, input| {
                                    let count = read_terms(&input, cx).len();
                                    let label = match (expanded, count) {
                                        (true, _) => "收起关键词".to_owned(),
                                        (false, 0) => "追加关键词".to_owned(),
                                        (false, count) => format!("追加关键词（{count}）"),
                                    };
                                    header.child(
                                        Button::new(("edit-filter-keywords", index))
                                            .label(label)
                                            .on_click(cx.listener(move |view, _, window, cx| {
                                                view.expanded_keywords =
                                                    (!expanded).then_some(index);
                                                if !expanded {
                                                    input.update(cx, |input, cx| {
                                                        input.focus(window, cx)
                                                    });
                                                }
                                                cx.notify();
                                            })),
                                    )
                                }),
                        )
                        .when_some(field.description.clone(), |row, description| {
                            row.child(
                                div()
                                    .pl_6()
                                    .text_sm()
                                    .text_color(rgb(0x756259))
                                    .child(description),
                            )
                        })
                        .when_some(keyword_input.filter(|_| expanded), |row, input| {
                            row.child(
                                div()
                                    .pl_6()
                                    .flex()
                                    .flex_col()
                                    .gap_1()
                                    .child(
                                        div()
                                            .text_sm()
                                            .text_color(rgb(0x756259))
                                            .child("每行一个关键词 · 路径含任一项即命中"),
                                    )
                                    .child(Textarea::new(input)),
                            )
                        })
                        .when(field.key == "filter_dir", |row| {
                            row.child(self.custom_filters(cx))
                        })
                        .into_any_element();
                }
                // Choice indices repeat across fields, so scope their GPUI state to the row.
                let mut row = div()
                    .id(("settings-field", index))
                    .flex()
                    .flex_shrink_0()
                    .items_center()
                    .gap_2()
                    .when(field.key == "archive_multi_cv", |row| row.flex_wrap())
                    .child(div().w(px(if field.key.starts_with("archive_") { 130. } else { 230. })).child(label));
                if field.kind == "choice" {
                    let choices = if field.choices.is_empty() {
                        &self.data.language_choices
                    } else {
                        &field.choices
                    };
                    for (choice, (key, label)) in choices.iter().enumerate() {
                        let selected = field.value.as_str() == Some(key);
                        let key = key.clone();
                        let button = Button::new(("setting-choice", choice))
                            .label(label.clone())
                            .disabled(disabled)
                            .when(selected, Button::primary)
                            .on_click(cx.listener(move |view, _, _, cx| {
                                view.data.fields[index].value = Value::String(key.clone());
                                cx.notify();
                            }));
                        row = row.child(button);
                    }
                } else if field.kind == "multi_choice" {
                    for (choice, (key, label)) in field.choices.iter().enumerate() {
                        let key = Value::String(key.clone());
                        let selected = field
                            .value
                            .as_array()
                            .is_some_and(|values| values.contains(&key));
                        row = row.child(
                            Checkbox::new(("setting-multi", choice))
                                .label(label.clone())
                                .checked(selected)
                                .on_click(cx.listener(move |view, checked, _, cx| {
                                    if let Some(values) =
                                        view.data.fields[index].value.as_array_mut()
                                    {
                                        values.retain(|value| value != &key);
                                        if *checked {
                                            values.push(key.clone());
                                        }
                                    }
                                    cx.notify();
                                })),
                        );
                    }
                } else if let Some(input) = self.inputs.get(&field.key) {
                    row = row.child(div().flex_1().child(Input::new(input)));
                    if field.kind == "directory" {
                        let input = input.clone();
                        row = row.child(Button::new(("browse", index)).label("浏览…").on_click(
                            cx.listener(move |_, _, _, cx| {
                                let dialog = cx.prompt_for_paths(PathPromptOptions {
                                    files: false,
                                    directories: true,
                                    multiple: false,
                                    prompt: None,
                                });
                                let input = input.clone();
                                cx.spawn(async move |_, cx| {
                                    if let Ok(Ok(Some(paths))) = dialog.await {
                                        if let Some(path) = paths.first() {
                                            let value = path.display().to_string();
                                            let _ = window_handle.update(cx, |_, window, cx| {
                                                input.update(cx, |input, cx| {
                                                    input.set_value(value, window, cx)
                                                })
                                            });
                                        }
                                    }
                                })
                                .detach();
                            }),
                        ));
                    }
                }
                row.into_any_element()
            });
        div()
            .flex()
            .flex_col()
            .flex_1()
            .min_h(px(0.))
            .gap_3()
            .child(
                div()
                    .flex()
                    .gap_2()
                    .flex_wrap()
                    .children(sections.into_iter().enumerate().map(|(index, section)| {
                        let section = section.to_owned();
                        let selected = section == self.section;
                        let button = Button::new(("section", index))
                            .label(section.clone())
                            .on_click(cx.listener(move |view, _, _, cx| {
                                view.section = section.clone();
                                cx.notify();
                            }));
                        if selected { button.primary() } else { button }
                    })),
            )
            .child(
                div()
                    .id("settings-scroll")
                    .overflow_y_scroll()
                    .flex_1()
                    .min_h(px(0.))
                    .flex()
                    .flex_col()
                    .gap_2()
                    .p_3()
                    .border_1()
                    .border_color(theme.border)
                    .rounded_md()
                    .bg(rgb(if about.is_some() { status_gif::PANEL_COLOR } else { palette::WHITE }))
                    .when_some(about, |view, page| view.child(page))
                    .children(fields)
                    .when(self.section == "归档", |page| {
                        page.child(
                            div().mt_2().p_3().rounded_md().bg(rgb(palette::GOLD_WASH))
                                .flex().flex_col().gap_2()
                                .child(format!("目录示例    {preview}"))
                                .when(archive_option("archive_group") == "none", |card| {
                                    card.child("归档时，选中的已分类作品会移回音声库根目录，并清理对应的程序联接。同名冲突会跳过。")
                                })
                                .when(by_cv && archive_option("archive_multi_cv") == "junction", |card| {
                                    card.child("CV 甲存放实体，其余 CV 目录通过联接访问。删除联接内的文件也会删除实体文件。")
                                })
                        )
                        .child(div().text_sm().text_color(theme.muted_foreground)
                            .child("仅在执行归档时应用。更改设置不会自动移动已有作品。"))
                    })
                    .when(self.section == "路径", |view| {
                        view.child(
                            Checkbox::new("explorer-context-menu")
                                .label("在资源管理器右键菜单显示「用千岁解压打开」")
                                .checked(self.shell_menu_enabled)
                                .on_click(cx.listener(|view, enabled, _, cx| {
                                    match shell_menu::set_enabled(*enabled) {
                                        Ok(()) => {
                                            view.shell_menu_enabled = *enabled;
                                            view.shell_menu_error = None;
                                        }
                                        Err(error) => {
                                            view.shell_menu_error =
                                                Some(format!("更新右键菜单失败：{error}"));
                                        }
                                    }
                                    cx.notify();
                                })),
                        )
                        .when_some(self.shell_menu_error.clone(), |view, error| {
                            view.child(div().text_color(rgb(0x992347)).child(error))
                        })
                        .child(
                            div()
                                .flex()
                                .flex_col()
                                .flex_shrink_0()
                                .gap_2()
                                .mt_4()
                                .pt_4()
                                .border_t_1()
                                .border_color(rgb(palette::LINE))
                                .child(div().font_weight(FontWeight::SEMIBOLD).child("配置管理"))
                                .child(self.config_actions(cx)),
                        )
                    })
                    .when(self.section == "重命名", |view| {
                        view.child(self.template(cx))
                    }),
            )
            .when_some(self.error.clone(), |view, error| {
                view.child(div().text_color(rgb(0x992347)).child(error))
            })
            .child(
                div()
                    .flex()
                    .gap_2()
                    .child(
                        Button::new("save-settings")
                            .label("保存设置")
                            .primary()
                            .disabled(self.saving)
                            .on_click(cx.listener(|view, _, _, cx| view.save(cx))),
                    ),
            )
    }
}
