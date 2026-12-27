"""Shared naming templates for preview, settings and library operations."""

from __future__ import annotations

import re

from scraper.rjcode_locales import RJCODE_LOCALE_LABELS, RJCODE_TEMPLATE_FIELDS

# (占位符, 中文名)
TEMPLATE_FIELDS = [
    ('rjcode', 'RJ 号'),
    ('work_name', '作品名'),
    ('maker_id', '社团 RG 号'),
    ('maker_name', '社团名'),
    ('series_name', '系列名'),
    ('release_date', '发售日'),
    ('cv_list_str', '声优列表'),
    ('tags_list_str', '标签列表'),
    ('age_cat', '年龄分级'),
    *((key, f'{RJCODE_LOCALE_LABELS[locale]}语 RJ 号' if locale == 'ja_jp'
       else f'{RJCODE_LOCALE_LABELS[locale]}中 RJ 号') for key, locale in RJCODE_TEMPLATE_FIELDS.items()),
]

_BRACKET_FIELDS = frozenset({'rjcode', 'maker_id', 'maker_name', 'series_name', *RJCODE_TEMPLATE_FIELDS})
# 可在设置界面选择 [] / () 包裹的字段
BRACKET_OPTION_FIELDS = frozenset({
    'rjcode', 'maker_id', 'maker_name', 'series_name',
    'cv_list_str', 'tags_list_str', 'age_cat', *RJCODE_TEMPLATE_FIELDS,
})
_FIELD_KEYS = [key for key, _ in TEMPLATE_FIELDS]
_DEFAULT_TEMPLATE = '[rjcode][maker_name] work_name cv_list_str'

BRACKET_STYLE_NONE = 'none'
BRACKET_STYLE_SQUARE = 'square'
BRACKET_STYLE_ROUND = 'round'

CV_ROUND_LEFT = '(CV '
CV_ROUND_RIGHT = ')'

def parse_bracket_style_from_wrappers(left: str, right: str, *, field: str) -> str:
    left = str(left or '')
    right = str(right or '')
    if not left.strip() and not right.strip():
        return BRACKET_STYLE_NONE
    if left == '[' and right == ']':
        return BRACKET_STYLE_SQUARE
    if field == 'cv_list_str' and left == CV_ROUND_LEFT and right == CV_ROUND_RIGHT:
        return BRACKET_STYLE_ROUND
    if field in {'tags_list_str', 'age_cat'} and left == '(' and right == ')':
        return BRACKET_STYLE_ROUND
    if left or right:
        return BRACKET_STYLE_ROUND
    return BRACKET_STYLE_NONE


def wrapper_values_for_field(field: str, style: str) -> tuple[str, str]:
    if style == BRACKET_STYLE_SQUARE:
        return '[', ']'
    if style == BRACKET_STYLE_ROUND:
        if field == 'cv_list_str':
            return CV_ROUND_LEFT, CV_ROUND_RIGHT
        return '(', ')'
    return '', ''


def parse_bracket_styles_from_template(template: str) -> dict[str, str]:
    """从 renamer_template 解析 _BRACKET_FIELDS 各字段的包裹样式。"""
    styles: dict[str, str] = {}
    for key in _BRACKET_FIELDS:
        if re.search(rf'\[{re.escape(key)}\]', template or ''):
            styles[key] = BRACKET_STYLE_SQUARE
        elif re.search(rf'\({re.escape(key)}\)', template or ''):
            styles[key] = BRACKET_STYLE_ROUND
        elif re.search(rf'(?<![a-z_]){re.escape(key)}(?![a-z_])', template or ''):
            styles[key] = BRACKET_STYLE_NONE
    return styles


def parse_bracket_styles_from_config(renamer_config: dict | None, template: str = '') -> dict[str, str]:
    """合并模板与 config 中的括号设置，供设置界面初始化。"""
    renamer = renamer_config or {}
    styles = parse_bracket_styles_from_template(template)
    styles['cv_list_str'] = parse_bracket_style_from_wrappers(
        renamer.get('renamer_cv_list_left', CV_ROUND_LEFT),
        renamer.get('renamer_cv_list_right', CV_ROUND_RIGHT),
        field='cv_list_str',
    )
    if styles['cv_list_str'] == BRACKET_STYLE_NONE and not renamer:
        styles['cv_list_str'] = BRACKET_STYLE_ROUND
    styles['tags_list_str'] = parse_bracket_style_from_wrappers(
        renamer.get('renamer_tags_list_left', ''),
        renamer.get('renamer_tags_list_right', ''),
        field='tags_list_str',
    )
    styles['age_cat'] = parse_bracket_style_from_wrappers(
        renamer.get('renamer_age_cat_left', '('),
        renamer.get('renamer_age_cat_right', ')'),
        field='age_cat',
    )
    if styles['age_cat'] == BRACKET_STYLE_NONE and renamer.get('renamer_age_cat_left', '('):
        styles['age_cat'] = BRACKET_STYLE_ROUND
    return styles


def build_renamer_wrapper_overrides(bracket_styles: dict[str, str]) -> dict[str, str]:
    """将 UI 括号选择转为 renamer 配置键（cv / tags / age_cat）。"""
    overrides: dict[str, str] = {}
    for field, config_prefix in (
        ('cv_list_str', 'renamer_cv_list'),
        ('tags_list_str', 'renamer_tags_list'),
        ('age_cat', 'renamer_age_cat'),
    ):
        left, right = wrapper_values_for_field(field, bracket_styles.get(field, BRACKET_STYLE_NONE))
        overrides[f'{config_prefix}_left'] = left
        overrides[f'{config_prefix}_right'] = right
    return overrides


_TEMPLATE_TOKEN_RE = re.compile(rf'(?<![a-z_])({"|".join(_FIELD_KEYS)})(?![a-z_])')


def parse_template_items(template: str) -> list[tuple[str, bool]]:
    """解析 renamer_template → [(key, enabled), ...]，顺序与模板一致。"""
    seen: set[str] = set()
    items: list[tuple[str, bool]] = []

    for match in _TEMPLATE_TOKEN_RE.finditer(template or ''):
        key = match.group(1)
        if key in seen:
            continue
        seen.add(key)
        items.append((key, True))

    if not items:
        return parse_template_items(_DEFAULT_TEMPLATE)

    for key in _FIELD_KEYS:
        if key not in seen:
            items.append((key, False))
    return items


def build_template_string(
        items: list[tuple[str, bool]],
        bracket_styles: dict[str, str] | None = None) -> str:
    """按列表顺序与勾选状态生成 renamer_template。"""
    styles = bracket_styles or {}
    parts: list[str] = []
    for key, enabled in items:
        if not enabled:
            continue
        if key in _BRACKET_FIELDS:
            style = styles.get(key, BRACKET_STYLE_NONE)
            if style == BRACKET_STYLE_ROUND:
                token = f'({key})'
            elif style == BRACKET_STYLE_SQUARE:
                token = f'[{key}]'
            else:
                token = key
        else:
            token = key
        if not parts:
            parts.append(token)
            continue
        if token.startswith(('[', '(')):
            if parts[-1].endswith((']', ')')):
                parts[-1] += token
            else:
                parts.append(' ' + token)
        else:
            parts.append(' ' + token)
    return ''.join(parts)


def template_includes_rjcode(template: str) -> bool:
    return any(enabled and (key == 'rjcode' or key in RJCODE_TEMPLATE_FIELDS)
               for key, enabled in parse_template_items(template))


def _resolve_bracket_styles(
        user_template: str,
        bracket_styles: dict[str, str] | None = None) -> dict[str, str]:
    """合并模板内已有括号样式与 UI 显式传入的样式。"""
    styles = parse_bracket_styles_from_template(user_template)
    if bracket_styles:
        styles.update(bracket_styles)
    return styles


def build_rename_template(template: str, bracket_styles: dict[str, str] | None = None) -> str:
    """重命名执行用模板：用户未启用 RJ 号时临时 prepend [rjcode]。"""
    items = parse_template_items(template)
    styles = _resolve_bracket_styles(template, bracket_styles)
    if template_includes_rjcode(template):
        return build_template_string(items, styles)
    enabled_items = [(key, enabled) for key, enabled in items if enabled]
    if 'rjcode' not in styles:
        styles['rjcode'] = BRACKET_STYLE_SQUARE
    return build_template_string([('rjcode', True)] + enabled_items, styles)


def resolve_rename_template(
        user_template: str,
        bracket_styles: dict[str, str] | None = None) -> tuple[str, bool]:
    """返回 (执行用模板, 重命名后是否移除 RJ 号)。"""
    styles = _resolve_bracket_styles(user_template, bracket_styles)
    if template_includes_rjcode(user_template):
        return build_template_string(parse_template_items(user_template), styles), False
    return build_rename_template(user_template, styles), True


def finalize_folder_name(user_template: str, compiled_name: str) -> str:
    """按用户对 RJ 号的启用状态，得到最终展示的文件夹名。"""
    if template_includes_rjcode(user_template):
        return compiled_name
    from file_ops import strip_rj_from_basename
    return strip_rj_from_basename(compiled_name)
