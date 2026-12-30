"""Settings and password operations shared with the GPUI desktop client."""

import re
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import config
import password
from filter_rules import EXTENSION_ONLY_RULE_IDS, FILTER_RULES, directory_name_patterns_for_rule
from renamer_preview import SAMPLE_PREVIEW_METADATA, _compile_name_preview
from scraper.rjcode_locales import RJCODE_DISPLAY_LOCALES, RJCODE_TEMPLATE_FIELDS, normalize_display_locales
from template_logic import (
    BRACKET_OPTION_FIELDS, TEMPLATE_FIELDS, build_renamer_wrapper_overrides,
    build_template_string, parse_bracket_styles_from_config, parse_bracket_styles_from_template,
    parse_template_items,
)


LANGUAGES = [
    ("zh_cn", "简体中文"), ("ja_jp", "日本語"), ("en_us", "English"),
    ("ko_kr", "한국어"), ("zh_tw", "繁體中文"),
]

SUBTITLE_FORMAT_CHOICES = [(fmt, fmt.upper()) for fmt in config.SUBTITLE_FORMATS]
CHOICES = {
    "archive_group": [("none", "不分类"), ("maker", "按社团名称"), ("cv", "按 CV 名称")],
    "archive_multi_cv": [("junction", "首位实体，其余联接"), ("first", "仅首位"),
                         ("combined", "名称组合"), ("multiple", "多人作品")],
    "scraper_locale": LANGUAGES,
    "subtitle_sources": SUBTITLE_FORMAT_CHOICES,
    "lyrics_target": SUBTITLE_FORMAT_CHOICES,
    "subtitle_script": [("t2s", "繁转简"), ("s2t", "简转繁")],
}

NO_SE_MARKER_EXAMPLES = "无 SE、SEなし、无效果音、効果音カット等"
FILTER_DESCRIPTIONS = {
    "filter_dir": "同时过滤命中的文件夹 · 格式目录先移出应保留的文件",
    "no_se_wav": f"后缀 .wav 且路径含 {NO_SE_MARKER_EXAMPLES}",
    "no_se_folder": f"目录名含 {NO_SE_MARKER_EXAMPLES} · 也匹配 WAV_SEなし 等命名",
    "no_se_all": f"路径含 {NO_SE_MARKER_EXAMPLES} · 任意后缀",
    "full": "关键词 FULL",
    "reversed": "关键词 反転",
    "macos_junk": "关键词 __MACOSX、.DS_Store",
}


def _filter_description(rule):
    rule_id = rule["id"]
    if rule_id in EXTENSION_ONLY_RULE_IDS:
        extensions = [f".{name.lower()}" for pattern in rule["patterns"]
                      for name in re.findall(r"[A-Z0-9]+", pattern)]
        description = f"后缀 {'、'.join(extensions)}"
        dir_names = [name for pattern in directory_name_patterns_for_rule(rule_id)
                     for name in re.findall(r"[A-Z0-9]+", pattern)]
        if dir_names:
            description += f" · 目录名含 {'、'.join(dir_names)}"
        if rule_id == "mp3":
            description += " · 无 WAV、FLAC、AIF、AIFF 时保留 MP3 文件"
        return description
    return FILTER_DESCRIPTIONS[rule_id]


# Section order matches the old dialog. Nested keys are expanded on save.
FIELDS = [
    ("路径", "output_path", "音声库", "directory"),
    ("路径", "resource_path", "资源库（可选）", "directory"),
    ("路径", "recycle_path", "回收站", "directory"),
    ("解压与删除", "logical_deletion", "逻辑删除（移入回收站）", "check"),
    ("解压与删除", "del_after_unzip", "首次解压后删除原始压缩包", "check"),
    ("解压与删除", "del_after_reunzip", "套娃解压后删除中间层压缩包", "check"),
    ("解压与删除", "flatten_wrappers", "删除套娃文件夹，保留内部结构", "check"),
    ("过滤", "filter_dir", "按规则过滤目录", "check"),
    *(("过滤", f"filter_rules.{rule['id']}", f"{rule['group']} · {rule['label']}", "check")
      for rule in FILTER_RULES),
    ("工作流", "auto_next", "自动执行后续已勾选步骤", "check"),
    *(("工作流", f"workflow_steps.{step}", title, "check")
      for step, title in config.WORKFLOW_STEP_OPTIONS),
    ("归档", "archive_group", "分类方式", "choice"),
    ("归档", "archive_multi_cv", "多人 CV", "choice"),
    ("音频", "flac_compression", "FLAC 压缩等级（0–12）", "number"),
    ("音频", "flac_max_workers", "转 FLAC 并行线程数", "number"),
    ("音频", "subtitle_sources", "字幕来源格式", "multi_choice"),
    ("音频", "subtitle_format_enabled", "格式转换", "check"),
    ("音频", "lyrics_target", "字幕目标格式", "choice"),
    ("音频", "subtitle_recycle_source", "转换成功后将原字幕移入逻辑回收站", "check"),
    ("音频", "subtitle_script_enabled", "繁简转换", "check"),
    ("音频", "subtitle_script", "转换方向", "choice"),
    ("音频", "subtitle_convert_text", "转换字幕正文", "check"),
    ("音频", "subtitle_convert_name", "转换字幕和音频文件名", "check"),
    ("音频", "tag_max_workers", "写入元数据并行线程数", "number"),
    ("音频", "tag_embed_lyrics", "内嵌同名歌词", "check"),
    ("音频", "tag_embed_cover", "嵌入封面到音频文件", "check"),
    ("音频", "tag_save_cover_jpg", "在音频目录保存 cover.jpg", "check"),
    ("重命名", "scraper_locale", "元数据语言", "choice"),
    ("重命名", "scraper_http_proxy", "刮削代理（留空使用系统代理）", "proxy"),
]


def _bounded_integer(value, low, high, default):
    try:
        parsed = int(value)
    except (ValueError, TypeError):
        return default
    return max(low, min(high, parsed))


NUMBERS = {
    "flac_compression": (0, 12, 5),
    "flac_max_workers": (1, 32, 4),
    "tag_max_workers": (1, 32, 4),
}


def _legacy_rj_fields(renamer, items):
    if ("rjcode", True) not in items or any(
        enabled and key in RJCODE_TEMPLATE_FIELDS for key, enabled in items
    ):
        return []
    locales = normalize_display_locales(renamer.get("renamer_rjcode_display_locales"))
    if not locales and renamer.get("renamer_include_alt_rjcodes"):
        locales = RJCODE_DISPLAY_LOCALES
    return [key for key, locale in RJCODE_TEMPLATE_FIELDS.items() if locale in locales]


def load():
    conf = config.Config()
    renamer = conf.renamer_config
    values = {key: getattr(conf, key) for _, key, _, kind in FIELDS
              if not key.startswith(("workflow_steps.", "filter_rules."))
              and key not in NUMBERS and not key.startswith(("tag_", "scraper_"))}
    values.update({f"workflow_steps.{k}": v for k, v in conf.workflow_steps.items()})
    values.update({f"filter_rules.{k}": v for k, v in conf.filter_rules.items()})
    values.update(
        flac_compression=conf.audio_convert_config.get("flac_compression"),
        flac_max_workers=conf.audio_convert_config.get("max_workers"),
        tag_max_workers=conf.audio_tag_config.get("max_workers"),
        tag_embed_lyrics=bool(conf.audio_tag_config.get("embed_lyrics", False)),
        tag_embed_cover=bool(conf.audio_tag_config.get("embed_cover", True)),
        tag_save_cover_jpg=bool(conf.audio_tag_config.get("save_cover_jpg", True)),
        scraper_locale=renamer.get("scraper_locale", "zh_cn"),
        scraper_http_proxy=renamer.get("scraper_http_proxy") or "",
    )
    for key, limits in NUMBERS.items():
        values[key] = _bounded_integer(values[key], *limits)
    template = renamer.get("renamer_template", "")
    brackets = parse_bracket_styles_from_config(renamer, template)
    labels = dict(TEMPLATE_FIELDS)
    items = parse_template_items(template)
    localized_keys = _legacy_rj_fields(renamer, items)
    if localized_keys:
        index = items.index(("rjcode", True))
        items.pop(index)
        items = [(key, enabled) for key, enabled in items if key not in localized_keys]
        items[index:index] = [(key, True) for key in localized_keys]
        items.append(("rjcode", False))
        for key in localized_keys:
            brackets[key] = brackets.get("rjcode", "none")
    fields = [{"section": section, "key": key, "label": label, "kind": kind, "value": values[key]}
              for section, key, label, kind in FIELDS]
    filter_descriptions = {f"filter_rules.{rule['id']}": _filter_description(rule) for rule in FILTER_RULES}
    filter_descriptions["filter_dir"] = FILTER_DESCRIPTIONS["filter_dir"]
    descriptions = {
        **filter_descriptions,
        "flatten_wrappers": "仅移除顶层连续的单子目录外壳。关闭时保留原目录结构。",
    }
    for field in fields:
        if field["key"] in CHOICES:
            field["choices"] = CHOICES[field["key"]]
        if field["key"] in descriptions:
            field["description"] = descriptions[field["key"]]
    return {
        "fields": fields,
        "template": [{"key": key, "label": labels[key], "enabled": enabled,
                      "brackets": brackets.get(key, "none"), "wrappable": key in BRACKET_OPTION_FIELDS}
                     for key, enabled in items],
        "language_choices": LANGUAGES,
        "filter_extensions": conf.filter_extensions,
    }


def _template_updates(fields, renamer):
    keys = [field["key"] for field in fields]
    if len(keys) != len(TEMPLATE_FIELDS) or set(keys) != {key for key, _ in TEMPLATE_FIELDS}:
        raise ValueError("命名模板字段无效")
    styles = {field["key"]: field["brackets"] for field in fields}
    if any(style not in {"none", "round", "square"} for style in styles.values()):
        raise ValueError("命名模板的括号样式无效")
    enabled = [field["key"] for field in fields if field["enabled"]]
    original = renamer.get("renamer_template", "")
    legacy_fields = _legacy_rj_fields(renamer, parse_template_items(original))
    updates = {"renamer_rjcode_display_locales": []}
    # The old group can represent the same RJ fields as long as they still form
    # one block with their original member order and brackets.
    rj_fields = [key for key in enabled if key == "rjcode" or key in RJCODE_TEMPLATE_FIELDS]
    if legacy_fields and rj_fields == legacy_fields:
        start = enabled.index(legacy_fields[0])
        end = start + len(legacy_fields)
        original_style = parse_bracket_styles_from_template(original).get("rjcode", "none")
        if enabled[start:end] == legacy_fields and all(styles[key] == original_style for key in legacy_fields):
            enabled[start:end] = ["rjcode"]
            styles["rjcode"] = original_style
            del updates["renamer_rjcode_display_locales"]

    template = build_template_string([(key, True) for key in enabled], styles)
    if not template:
        raise ValueError("请至少启用一个命名字段")
    updates["renamer_template"] = template
    updates.update(build_renamer_wrapper_overrides(styles))
    return updates


def preview(fields):
    renamer = config.Config().renamer_config
    overrides = _template_updates(fields, renamer)
    metadata = None
    if any(field["enabled"] and field["key"] in RJCODE_TEMPLATE_FIELDS for field in fields):
        metadata = {
            **SAMPLE_PREVIEW_METADATA,
            "rjcodes_by_locale": {**SAMPLE_PREVIEW_METADATA["rjcodes_by_locale"], "zh_tw": "RJ363097"},
        }
    compiled, _ = _compile_name_preview(overrides["renamer_template"], overrides,
                                       renamer_config=renamer, metadata=metadata)
    return compiled or "预览生成失败"


def save(values, template, filter_extensions=None):
    updates = {}
    for _, key, label, kind in FIELDS:
        if key not in values:
            continue
        value = values[key]
        if kind == "number":
            low, high, _ = NUMBERS[key]
            if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value.strip()):
                raise ValueError(f"{label}必须是整数")
            value = int(value.strip())
            if value < low or value > high:
                raise ValueError(f"{label}应在 {low}–{high} 之间")
        elif kind == "directory":
            value = value.strip()
            if not value and key != "resource_path":
                raise ValueError(f"请填写{label}路径")
            if value and not Path(value).is_absolute():
                raise ValueError(f"{label}须填写绝对目录")
        elif kind == "proxy":
            value = value.strip()
            if value.rstrip("/") in {"http:", "https:"}:
                value = ""
            if value:
                url = urlsplit(value)
                if url.scheme not in {"http", "https", "socks5", "socks5h"} or not url.hostname:
                    raise ValueError("刮削代理地址无效")
            value = value or None
        elif kind == "choice":
            if not isinstance(value, str) or not any(value == option for option, _ in CHOICES[key]):
                raise ValueError(f"{label}无效")
        elif kind == "multi_choice":
            allowed = tuple(option for option, _ in CHOICES[key])
            if not isinstance(value, list) or any(item not in allowed for item in value):
                raise ValueError(f"{label}无效")
            value = [option for option in allowed if option in value]
        elif type(value) is not bool:
            raise ValueError(f"{label}必须是布尔值")
        group, dot, subkey = key.partition(".")
        if dot:
            updates.setdefault(group, {})[subkey] = value
        else:
            updates[key] = value

    conf = config.Config()
    output = updates.get("output_path", conf.output_path)
    resource = updates.get("resource_path", conf.resource_path)
    if resource and Path(resource) == Path(output):
        raise ValueError("资源库路径不能与音声库相同")
    if "filter_rules" in updates:
        updates["filter_rules"] = {**conf.filter_rules, **updates["filter_rules"]}
        updates["filter_extra_kw"] = conf.filter_extra_kw
    if filter_extensions is not None:
        if not isinstance(filter_extensions, dict):
            raise ValueError("过滤规则配置无效")
        updates["filter_extensions"] = filter_extensions
    if template is not None:
        updates.update(_template_updates(template, conf.renamer_config))
    ok, error = config.save_settings(updates)
    if not ok:
        raise ValueError(error)


def load_passwords():
    return [vars(row) for row in password.read_password()]


def save_passwords(rows):
    result = []
    for row in rows:
        value = row["password"]
        if not value:
            raise ValueError("密码不能为空")
        if any(separator in value for separator in "\r\n\t"):
            raise ValueError("密码不能含回车、换行或制表符")
        result.append(password.Password(value, row["add_date"] or None,
                                        row["hit_count"], row["last_hit_date"]))
    password.write_password(result)
    return result


def import_legacy(source, target):
    source = Path(source).resolve()
    target = Path(target).resolve()
    if source == target:
        raise ValueError("请选择旧版程序所在目录")
    if not (source / "config.yaml").is_file():
        raise ValueError("所选目录没有 config.yaml")
    config._prepare_config(config._load_yaml(source / "config.yaml"))
    paths = [Path("config.yaml"), Path("password.txt"),
             Path("dlrenamer/config.json"), Path("dlrenamer/cache.db")]
    paths = [entry for entry in paths if (source / entry).is_file()]
    backup_root = target / "profile-backups"
    backup_root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".legacy-", dir=target) as scratch:
        staging = Path(scratch)
        for entry in paths:
            staged = staging / entry
            staged.parent.mkdir(parents=True, exist_ok=True)
            if entry.suffix == ".db":
                from contextlib import closing
                uri = (source / entry).as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as original, closing(sqlite3.connect(staged)) as copy:
                    original.backup(copy)
            else:
                shutil.copy2(source / entry, staged)
        from scraper.db import db
        if not db.is_closed():
            db.close()
        backup = Path(tempfile.mkdtemp(prefix="before-import-", dir=backup_root))
        for entry in paths:
            current = target / entry
            if current.is_file():
                archived = backup / entry
                archived.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(current, archived)
        changed = []
        try:
            for entry in paths:
                current = target / entry
                current.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staging / entry, current)
                changed.append(entry)
        except OSError:
            for entry in reversed(changed):
                archived = backup / entry
                current = target / entry
                if archived.is_file():
                    shutil.copy2(archived, staging / entry)
                    os.replace(staging / entry, current)
                else:
                    current.unlink()
            raise
    return backup
