"""过滤规则定义与 config 解析（无 task_runner 依赖，避免循环导入）。"""

from __future__ import annotations

import re
from typing import Any

# 预设规则：group 为 GUI 分组标题；label 为勾选项文案；patterns 为底层匹配逻辑
FILTER_GROUPS: tuple[str, ...] = (
    '无 SE 版本',
    '特殊音轨',
    '删除整类文件',
    '其他附件',
)

# GUI 布局：分组在设置面板中的位置与组内列数
FILTER_GROUP_LAYOUT: dict[str, dict[str, int]] = {
    '无 SE 版本': {'row': 0, 'col': 0, 'columns': 2},
    '特殊音轨': {'row': 0, 'col': 1, 'columns': 2},
    '删除整类文件': {'row': 1, 'col': 0, 'colspan': 2, 'columns': 4},
    '其他附件': {'row': 2, 'col': 0, 'colspan': 2, 'columns': 3},
}

# 无 SE / 无效果音常见写法（中日简繁、文件夹名与路径片段）
# 含「効果音カット / 效果音删减版 / 效果音CUT」等切除效果音命名
_NO_SE_CUT_WORD = r'カット|CUT|删减|削減|削除|去除|裁剪|删减版|削減版'
_NO_SE_PATH_MARKER = (
    r'无效果音|無效果音|'
    r'(?:效果音|効果音)(?:[な無无]し|なし|無し|CUT|カット|无|無|删减|削減|削除|去除)|'
    r'(?:NO|无|無)[ _\-]?(?:SE|效果音|効果音|音效)|'
    r'SE(?:[な無无]し|なし|無し|CUT|カット)|'
    r'(?:SE|音|音效)(?:[な無]し|CUT|カット)|'
    r'NOSE|'
    rf'(?:効果音|效果音|SE|音效).{{0,6}}(?:{_NO_SE_CUT_WORD})版?'
)

FILTER_RULES: tuple[dict[str, Any], ...] = (
    {
        'id': 'no_se_wav',
        'group': '无 SE 版本',
        'label': '无 SE 的 WAV',
        'default': True,
        'patterns': [
            (
                r'(?:SE|音|音效|效果音|効果音)(?:[な無无]し|なし|無し|CUT).*\.WAV$|'
                r'(?:NO|无|無)(?:SE|音效|效果音|効果音).*\.WAV$|'
                rf'(?:{_NO_SE_PATH_MARKER}).*\.WAV$'
            ),
        ],
    },
    {
        'id': 'no_se_folder',
        'group': '无 SE 版本',
        'label': '无 SE 文件夹（无 se、SEなし、无效果音 等）',
        'default': True,
        'patterns': [
            (
                r'WAV.*(?:SE|音|音效|效果音|効果音)(?:[な無]し|CUT)[^\\]*$|'
                r'(?:SE|音|音效|效果音|効果音)(?:[な無]し|CUT)[^\.]WAV[^\\]*$|'
                r'WAV.*(?:NO|无|無)(?:SE|音效|效果音|効果音)[^\\]*$|'
                r'(?:NO|无|無)(?:SE|音效|效果音|効果音)[^\.]*WAV[^\\]*$|'
                rf'WAV.*(?:{_NO_SE_PATH_MARKER})[^\\]*$|'
                rf'(?:{_NO_SE_PATH_MARKER})[^\\.]*WAV[^\\]*$'
            ),
            # 文件夹名可带序号前缀，如 03_効果音カット版
            rf'[\\/][^\\/]*(?:{_NO_SE_PATH_MARKER})[^\\/]*(?:[\\/]|$)',
        ],
    },
    {
        'id': 'no_se_all',
        'group': '无 SE 版本',
        'label': '所有无 SE 内容（更彻底，慎用）',
        'default': False,
        'patterns': [
            _NO_SE_PATH_MARKER,
        ],
    },
    {
        'id': 'full',
        'group': '特殊音轨',
        'label': 'FULL 整轨',
        'default': True,
        'patterns': ['FULL'],
    },
    {
        'id': 'reversed',
        'group': '特殊音轨',
        'label': '左右反转音轨',
        'default': True,
        'patterns': ['反転'],
    },
    {
        'id': 'wav',
        'group': '删除整类文件',
        'label': '所有 WAV',
        'default': False,
        'patterns': [r'\.WAV$'],
    },
    {
        'id': 'mp3',
        'group': '删除整类文件',
        'label': '所有 MP3',
        'default': False,
        'patterns': [r'\.MP3$'],
    },
    {
        'id': 'flac',
        'group': '删除整类文件',
        'label': '所有 FLAC',
        'default': False,
        'patterns': [r'\.FLAC$'],
    },
    {
        'id': 'ogg',
        'group': '删除整类文件',
        'label': '所有 OGG / Opus',
        'default': False,
        'patterns': [r'\.(OGG|OPUS)$'],
    },
    {
        'id': 'm4a',
        'group': '删除整类文件',
        'label': '所有 M4A / AAC',
        'default': False,
        'patterns': [r'\.(M4A|AAC)$'],
    },
    {
        'id': 'video',
        'group': '删除整类文件',
        'label': '所有视频',
        'default': False,
        'patterns': [r'\.(MP4|MKV|AVI|WMV|MOV|WEBM|FLV|M4V|TS)$'],
    },
    {
        'id': 'image',
        'group': '删除整类文件',
        'label': '所有图片',
        'default': False,
        'patterns': [r'\.(JPG|JPEG|PNG|GIF|BMP|WEBP|ICO|TIFF)$'],
    },
    {
        'id': 'subtitle',
        'group': '其他附件',
        'label': '字幕',
        'default': False,
        'patterns': [r'\.(SRT|ASS|SSA|VTT|LRC)$'],
    },
    {
        'id': 'text_doc',
        'group': '其他附件',
        'label': '说明文档',
        'default': False,
        'patterns': [r'\.(TXT|PDF|DOC|DOCX|RTF|MD)$'],
    },
    {
        'id': 'macos_junk',
        'group': '其他附件',
        'label': 'macOS 附带垃圾',
        'default': False,
        'patterns': [r'__MACOSX|\.DS_STORE'],
    },
)

FILTER_RULE_IDS: tuple[str, ...] = tuple(rule['id'] for rule in FILTER_RULES)

# 「删除整类文件 / 其他附件」文件按扩展名匹配；勾选 filter_dir 时另用文件夹名模式
EXTENSION_ONLY_RULE_IDS: frozenset[str] = frozenset({
    'wav', 'mp3', 'flac', 'ogg', 'm4a', 'video', 'image', 'subtitle', 'text_doc',
})

# filter_dir 开启时，整类规则可匹配的文件夹名片段（如 01_mp3、02_FLAC）
EXTENSION_ONLY_DIR_NAME_PATTERNS: dict[str, tuple[str, ...]] = {
    'wav': (r'WAV',),
    'mp3': (r'MP3',),
    'flac': (r'FLAC',),
    'ogg': (r'OGG', r'OPUS'),
    'm4a': (r'M4A', r'AAC'),
    'video': (r'(?:MP4|MKV|AVI|WMV|MOV|WEBM|FLV|M4V|TS)',),
    'image': (r'(?:JPG|JPEG|PNG|GIF|BMP|WEBP|ICO|TIFF)',),
}

DEFAULT_FILTER_RULES: dict[str, bool] = {
    rule['id']: bool(rule.get('default', True)) for rule in FILTER_RULES
}
FOLDER_ONLY_PATTERNS = frozenset(
    pattern for rule in FILTER_RULES if rule['id'] == 'no_se_folder' for pattern in rule['patterns']
)

_ALL_PRESET_PATTERNS: frozenset[str] = frozenset(
    pattern for rule in FILTER_RULES for pattern in rule['patterns']
)


def _rule_by_id(rule_id: str) -> dict[str, Any] | None:
    for rule in FILTER_RULES:
        if rule['id'] == rule_id:
            return rule
    return None


def _patterns_for_rule(rule_id: str) -> list[str]:
    rule = _rule_by_id(rule_id)
    return list(rule['patterns']) if rule else []


_LEGACY_PATTERN_RULES: dict[str, str] = {
    'MP3': 'mp3',
}


def _keyword_owned_by_rule(keyword: str) -> str | None:
    legacy = _LEGACY_PATTERN_RULES.get(keyword)
    if legacy:
        return legacy
    for rule in FILTER_RULES:
        if keyword in rule['patterns']:
            return rule['id']
    return None


def directory_name_patterns_for_rule(rule_id: str) -> tuple[str, ...]:
    return EXTENSION_ONLY_DIR_NAME_PATTERNS.get(rule_id, ())


# 嵌套量词（(x+)+ / (x*)* / (x+){2,} 形态）在长字符串上会指数级回溯。
# Python 的 re 没有匹配超时，唯一可行的防护是编译期拦截。
# 检测刻意保守：只认「组内已有 [+*]，组外再套 [+*] 或 {n,}」这一形态，
# 正常的 (abc)+、(a|b)+、(?:x)(?:y) 都不会命中。
_NESTED_QUANTIFIER_RE = re.compile(r'\([^)]*[+*][^)]*\)\s*(?:[+*]|\{\d+,\d*\})')

# 编译正则可能抛出的异常：除语法错误外，超大模式还会溢出或耗尽内存。
_PATTERN_ERRORS = (re.error, RecursionError, MemoryError, OverflowError)

# keyword 来自 config.yaml，可被手写成超长模式；上限取得足够宽松，
# 远高于任何内置规则（最长约 400 字符），只用于挡住异常输入。
MAX_FILTER_PATTERN_LENGTH = 10_000


def looks_catastrophic(pattern: str) -> bool:
    """粗判正则是否存在嵌套量词（灾难性回溯的典型来源）。"""
    return bool(_NESTED_QUANTIFIER_RE.search(pattern))


def compile_filter_pattern(pattern: str, logger, label: str = '过滤规则') -> re.Pattern | None:
    """编译过滤正则；无效、过长或存在嵌套量词时跳过并告警，绝不中断调用方。"""
    if len(pattern) > MAX_FILTER_PATTERN_LENGTH:
        if logger:
            logger.warning(
                f'{label}正则过长（{len(pattern)} 字符，上限 '
                f'{MAX_FILTER_PATTERN_LENGTH}），已跳过：[ {pattern[:120]}… ]'
            )
        return None
    if looks_catastrophic(pattern):
        if logger:
            logger.warning(
                f'{label}正则含嵌套量词，存在灾难性回溯风险，已跳过：[ {pattern} ]'
            )
        return None
    try:
        return re.compile(pattern, re.IGNORECASE)
    except _PATTERN_ERRORS as err:
        if logger:
            logger.warning(f'{label}正则无效，已跳过：[ {pattern} ] {err}')
        return None


def compile_directory_name_patterns(
    keyword_list: list,
    logger,
) -> list[tuple[Any, str]]:
    """从已启用的整类文件规则生成文件夹名匹配正则（仅 filter_dir 使用）。"""
    compiled: list[tuple[Any, str]] = []
    seen: set[str] = set()
    for key in keyword_list:
        if not key:
            continue
        owner = _keyword_owned_by_rule(key)
        if owner is None or owner not in EXTENSION_ONLY_RULE_IDS:
            continue
        for pattern in directory_name_patterns_for_rule(owner):
            if pattern in seen:
                continue
            compiled_pattern = compile_filter_pattern(pattern, logger, '文件夹名过滤')
            if compiled_pattern is None:
                continue
            compiled.append((compiled_pattern, f'{owner}:dir'))
            seen.add(pattern)
    return compiled


def pattern_allows_directory_match(pattern: str) -> bool:
    """整类扩展名的文件模式不参与路径匹配；无 SE 等路径规则仍可匹配文件夹。"""
    owner = _keyword_owned_by_rule(pattern)
    if owner is None:
        return True
    return owner not in EXTENSION_ONLY_RULE_IDS


def resolve_filter_rules(filter_section: dict | None) -> dict[str, bool]:
    """从 config.filter 解析各规则开关；兼容仅 keyword 列表的旧版配置。"""
    rules = dict(DEFAULT_FILTER_RULES)
    if not isinstance(filter_section, dict):
        return rules

    raw_rules = filter_section.get('rules')
    if isinstance(raw_rules, dict):
        for rule_id in FILTER_RULE_IDS:
            if rule_id in raw_rules:
                rules[rule_id] = bool(raw_rules[rule_id])
        return rules

    # filter 段缺失或为空时应使用内置默认值。只有明确写出旧版 keyword
    # 列表（包括 keyword: []）时，才按旧配置逐项推导开关。
    if 'keyword' not in filter_section:
        return rules

    keywords = filter_section.get('keyword') or []
    if not isinstance(keywords, list):
        return rules

    for rule_id in FILTER_RULE_IDS:
        patterns = _patterns_for_rule(rule_id)
        rules[rule_id] = bool(patterns) and all(item in keywords for item in patterns)

    return rules


def extra_filter_keywords(filter_section: dict | None, rules: dict[str, bool] | None = None) -> list[str]:
    """keyword 列表中不属于任何预设规则、或对应预设已关闭的自定义正则。"""
    if not isinstance(filter_section, dict):
        return []
    keywords = filter_section.get('keyword') or []
    if not isinstance(keywords, list):
        return []
    resolved = rules if rules is not None else resolve_filter_rules(filter_section)
    extras: list[str] = []
    for keyword in keywords:
        if not isinstance(keyword, str) or not keyword:
            continue
        owner = _keyword_owned_by_rule(keyword)
        if owner is None:
            extras.append(keyword)
        elif not resolved.get(owner, False):
            extras.append(keyword)
    return extras


def build_filter_keywords(
    rules: dict[str, bool],
    extra_keywords: list[str] | None = None,
) -> list[str]:
    """根据勾选的预设规则与自定义 keyword 生成最终过滤正则列表。"""
    keywords: list[str] = []
    for rule in FILTER_RULES:
        if rules.get(rule['id'], False):
            for pattern in rule['patterns']:
                if pattern not in keywords:
                    keywords.append(pattern)
    if extra_keywords:
        for keyword in extra_keywords:
            if keyword and keyword not in keywords:
                keywords.append(keyword)
    return keywords


def _normalize_terms(terms, label: str, *, suffix: bool = False) -> list[str]:
    if not isinstance(terms, list) or any(
        not isinstance(term, str) or '\n' in term or '\r' in term for term in terms
    ):
        raise ValueError(f'{label}的匹配项必须逐行填写')
    unique = {}
    for term in terms:
        term = term.strip()
        if not term:
            continue
        if suffix:
            term = term if term.startswith('.') else '.' + term
            if not term.strip('.') or re.search(r'[\\/:*?"<>|]', term):
                raise ValueError(f'{label}的文件后缀无效：{term}')
        unique.setdefault(term.lower(), term)
    return list(unique.values())


def normalize_filter_extensions(appended, custom) -> dict:
    if not isinstance(appended, dict) or any(key not in FILTER_RULE_IDS for key in appended):
        raise ValueError('追加关键词必须对应现有过滤规则')
    if not isinstance(custom, list):
        raise ValueError('自定义过滤规则必须是列表')
    keywords = {}
    for rule_id, terms in appended.items():
        normalized = _normalize_terms(terms, _rule_by_id(rule_id)['label'])
        if normalized:
            keywords[rule_id] = normalized

    rules = []
    for index, row in enumerate(custom, 1):
        label = f'自定义规则 {index}'
        if not isinstance(row, dict) or type(row.get('enabled')) is not bool:
            raise ValueError(f'{label}的启用状态无效')
        name = row.get('name')
        if not isinstance(name, str) or not name.strip() or '\n' in name or '\r' in name:
            raise ValueError(f'请填写{label}的名称')
        kind = row.get('kind')
        if kind not in ('keyword', 'suffix'):
            raise ValueError(f'{label}的匹配方式无效')
        terms = _normalize_terms(row.get('terms'), f'规则「{name.strip()}」', suffix=kind == 'suffix')
        if not terms:
            raise ValueError(f'请为规则「{name.strip()}」填写至少一个匹配项')
        rules.append({'name': name.strip(), 'enabled': row['enabled'], 'kind': kind, 'terms': terms})
    return {'appended_keywords': keywords, 'custom_rules': rules}


def compile_user_filter_patterns(enabled_rules: dict[str, bool], extensions: dict):
    for rule_id, terms in extensions['appended_keywords'].items():
        if enabled_rules.get(rule_id, False):
            label = _rule_by_id(rule_id)['label']
            for term in terms:
                yield re.compile(re.escape(term), re.IGNORECASE), f'{label} · {term}', True

    for rule in extensions['custom_rules']:
        if rule['enabled']:
            is_keyword = rule['kind'] == 'keyword'
            for term in rule['terms']:
                pattern = re.escape(term) + ('' if is_keyword else r'\Z')
                yield re.compile(pattern, re.IGNORECASE), f'{rule["name"]} · {term}', is_keyword
