from __future__ import annotations

import json
import os
import copy
import tempfile
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

import pk_logger
from config_file import DEFAULT_CONFIG as RENAMER_DEFAULT_CONFIG
from filter_rules import (
    build_filter_keywords, extra_filter_keywords, normalize_filter_extensions, resolve_filter_rules,
)
from lyric_formats import FORMATS as SUBTITLE_FORMATS

logger = pk_logger.Pk_logger('config_logger', 'log.txt').get_logger()

CONFIG_PATH = 'config.yaml'
LEGACY_RENAMER_CONFIG_PATH = os.path.join('dlrenamer', 'config.json')

# 缺失时自动补全的非关键项默认值
_SCRIPT_FLAGS = {
    'subtitle_format_enabled': True,
    'subtitle_script_enabled': False,
    'subtitle_convert_text': True,
    'subtitle_convert_name': False,
}
_CONFIG_DEFAULTS: dict[str, Any] = {
    **_SCRIPT_FLAGS,
    'subtitle_script': 't2s',
    'logical_deletion': True,
    'flatten_wrappers': True,
    'archive_group': 'none',
    'archive_multi_cv': 'junction',
    'del_after_unzip': False,
    'del_after_reunzip': True,
    'auto_next': True,
    'lyrics_target': 'lrc',
    'subtitle_sources': list(SUBTITLE_FORMATS),
    'subtitle_recycle_source': False,
    'max_thread': 4,
    'parallel_unzip_formats': ['aes_zip'],
    'native_aes_single_entry': True,
    'thread_threshold_mb': 25.6,
    'thread_compression_ratio': 50,
    'blacklist': [],
}
_PARALLEL_UNZIP_FORMATS = ('zip', 'split_zip', '7z', 'aes_zip', 'nested_zip', 'encrypted_7z')
_STRICT_TOP_LEVEL_BOOLEAN_FIELDS = (
    *_SCRIPT_FLAGS,
    'logical_deletion',
    'flatten_wrappers',
    'native_aes_single_entry',
    'del_after_unzip',
    'del_after_reunzip',
    'auto_next',
    'subtitle_recycle_source',
)

_AUDIO_CONVERT_DEFAULTS: dict[str, Any] = {
    'source_extensions': ['.wav', '.aif', '.aiff'],
    'flac_compression': 5,
    'delete_source': True,
    'flac_path': '',
    'ffmpeg_fallback_path': '',
    'max_workers': 4,
}

_AUDIO_TAG_DEFAULTS: dict[str, Any] = {
    'extensions': ['.flac', '.mp3', '.wav'],
    'embed_cover': True,
    'embed_lyrics': False,
    'save_cover_jpg': True,
    'force_retag': False,
    'cv_max_count': 4,
    'max_workers': 4,
}

# 流水线步骤（顺序固定）；默认仅常规四步参与 auto_next
WORKFLOW_STEP_OPTIONS: tuple[tuple[str, str], ...] = (
    ('recognize', '文件识别'),
    ('unzip', '解压'),
    ('archive', '归档'),
    ('filter', '过滤'),
    ('rename', '重命名'),
    ('convert_audio', '转flac'),
    ('convert_lyrics', '字幕转换'),
    ('tag_audio', '写入元数据'),
)
WORKFLOW_STEP_IDS: tuple[str, ...] = tuple(step_id for step_id, _ in WORKFLOW_STEP_OPTIONS)
DEFAULT_WORKFLOW_STEPS: dict[str, bool] = {
    'recognize': True,
    'unzip': True,
    'archive': True,
    'filter': True,
    'rename': True,
    'convert_audio': False,
    'convert_lyrics': False,
    'tag_audio': False,
}


class ConfigError(Exception):
    """配置文件缺少关键项或格式不正确。"""

    def __init__(self, message: str, details: list[str] | None = None):
        self.details = list(details or [])
        detail_text = '\n'.join(f'  • {item}' for item in self.details)
        if detail_text:
            message = f'{message.rstrip()}\n\n{detail_text}'
        super().__init__(message)


def _require_yaml_bool(value: Any, field_path: str) -> bool:
    """只接受 YAML 原生布尔值，防止非空字符串 ``"false"`` 被当作真。"""
    if type(value) is not bool:
        raise ConfigError(
            '配置文件中的布尔值格式错误：',
            [
                f'{field_path} — 必须写为 true 或 false（不要加引号；'
                f'当前类型：{type(value).__name__}）',
            ],
        )
    return value


def resolve_workflow_steps(raw: Any) -> dict[str, bool]:
    """从 config.workflow_steps 解析各步骤开关。"""
    steps = dict(DEFAULT_WORKFLOW_STEPS)
    if raw is None:
        return steps
    if not isinstance(raw, dict):
        raise ConfigError(
            '配置文件格式错误：',
            ['workflow_steps — 必须是 YAML 映射（键值对）'],
        )
    # 兼容旧版 insert_rj 配置
    if 'archive' not in raw and 'insert_rj' in raw:
        steps['archive'] = _require_yaml_bool(
            raw['insert_rj'], 'workflow_steps.insert_rj',
        )
    for step_id in WORKFLOW_STEP_IDS:
        if step_id in raw:
            steps[step_id] = _require_yaml_bool(
                raw[step_id], f'workflow_steps.{step_id}',
            )
    return steps


def build_run_pipeline(
    start_process: str,
    *,
    auto_next: bool,
    workflow_steps: dict[str, bool] | None = None,
) -> list[str]:
    """按起始步骤与勾选结果生成本次实际执行的步骤列表。

    - 起始步骤始终执行（即使用户在设置里关掉了它）
    - auto_next=False 时只跑起始一步
    - auto_next=True 时从起始步骤起，按固定顺序追加已勾选的后续步骤
    """
    full = list(WORKFLOW_STEP_IDS)
    if start_process not in full:
        return [start_process]
    enabled = resolve_workflow_steps(workflow_steps)
    start_idx = full.index(start_process)
    if not auto_next:
        return [start_process]
    pipeline: list[str] = []
    for index, step_id in enumerate(full):
        if index < start_idx:
            continue
        if index == start_idx or enabled.get(step_id, False):
            pipeline.append(step_id)
    return pipeline


_yaml: YAML | None = None


def _normalize_config_path(path: str) -> str:
    """保存到 YAML 前将 Windows 路径转为正斜杠，避免双引号内 \\ 转义问题。"""
    return str(path or '').strip().replace('\\', '/')


def _get_yaml() -> YAML:
    global _yaml
    if _yaml is None:
        _yaml = YAML()
        _yaml.preserve_quotes = True
        _yaml.default_flow_style = False
        _yaml.width = 4096
        _yaml.indent(mapping=2, sequence=4, offset=2)
    return _yaml


def _to_plain_dict(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [_to_plain_dict(item) for item in value]
    if isinstance(value, dict):
        return {key: _to_plain_dict(item) for key, item in value.items()}
    if hasattr(value, 'items'):
        return {key: _to_plain_dict(item) for key, item in value.items()}
    return value


def _load_yaml(path: str):
    with open(path, 'r', encoding='utf-8') as conf:
        data = _get_yaml().load(conf)
    if data is None:
        return CommentedMap()
    return data


def _save_yaml(path: str, data):
    directory = os.path.dirname(os.path.abspath(path))
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory,
                                         prefix='.config-', delete=False) as conf:
            temporary = conf.name
            _get_yaml().dump(data, conf)
        os.replace(temporary, path)
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)


def _append_bool_field_error(
        errors: list[str], section: dict, key: str, field_path: str) -> None:
    if key not in section or type(section[key]) is bool:
        return
    errors.append(
        f'{field_path} — 必须写为 true 或 false（不要加引号；'
        f'当前类型：{type(section[key]).__name__}）'
    )


def _config_section(
        raw: dict, key: str, errors: list[str], field_path: str | None = None,
        ) -> dict | None:
    field_path = field_path or key
    section = raw.get(key)
    if section is None:
        return None
    if not isinstance(section, dict):
        errors.append(f'{field_path} — 必须是 YAML 映射（键值对）')
        return None
    return section


def _validate_config_boolean_types(raw: dict) -> list[str]:
    """集中校验会控制删除、过滤或自动流程的布尔配置。"""
    errors: list[str] = []
    for key in _STRICT_TOP_LEVEL_BOOLEAN_FIELDS:
        _append_bool_field_error(errors, raw, key, key)

    workflow = _config_section(raw, 'workflow_steps', errors)
    if workflow is not None:
        for key in (*WORKFLOW_STEP_IDS, 'insert_rj'):
            _append_bool_field_error(errors, workflow, key, f'workflow_steps.{key}')

    filter_section = _config_section(raw, 'filter', errors)
    if filter_section is not None:
        for key in ('filter_dir', 'filte_dir'):
            _append_bool_field_error(errors, filter_section, key, f'filter.{key}')
        rules = _config_section(filter_section, 'rules', errors, 'filter.rules')
        if rules is not None:
            for key in rules:
                _append_bool_field_error(errors, rules, key, f'filter.rules.{key}')

    audio_convert = _config_section(raw, 'audio_convert', errors)
    if audio_convert is not None:
        _append_bool_field_error(
            errors, audio_convert, 'delete_source', 'audio_convert.delete_source',
        )

    audio_tag = _config_section(raw, 'audio_tag', errors)
    if audio_tag is not None:
        for key in ('embed_cover', 'embed_lyrics', 'save_cover_jpg', 'force_retag'):
            _append_bool_field_error(errors, audio_tag, key, f'audio_tag.{key}')
    return errors


def _prepare_config(raw: dict | None) -> dict:
    if raw is None:
        raise ConfigError(
            f'无法读取配置文件：{os.path.normpath(CONFIG_PATH)}',
            ['请确认 config.yaml 存在且 YAML 格式正确。'],
        )
    if not isinstance(raw, dict):
        raise ConfigError(
            f'配置文件格式错误：{os.path.normpath(CONFIG_PATH)}',
            ['根节点必须是 YAML 映射（键值对），不能是空文件或纯列表。'],
        )

    merged = dict(raw)
    # Older profiles stored the on/off state in the direction itself.
    direction = raw.get('subtitle_script', 'off')
    merged.setdefault('subtitle_script_enabled', direction in ('s2t', 't2s'))
    if direction == 'off':
        merged['subtitle_script'] = 't2s'
    merged.setdefault('subtitle_format_enabled', not (
        merged['subtitle_script_enabled'] and raw.get('subtitle_keep_format') is True))
    if raw.get('subtitle_convert_audio_name') is True and 'subtitle_format_enabled' not in raw:
        merged['subtitle_convert_name'] = True
    applied_defaults: list[str] = []
    for key, default in _CONFIG_DEFAULTS.items():
        if key not in merged or (
                merged[key] is None and key not in _STRICT_TOP_LEVEL_BOOLEAN_FIELDS):
            merged[key] = default
            applied_defaults.append(key)

    path_section = merged.get('path')
    if not isinstance(path_section, dict):
        path_section = {}
        merged['path'] = path_section

    critical_errors: list[str] = []
    if not str(path_section.get('output') or '').strip():
        critical_errors.append('path.output — 音声库输出路径（必填）')
    if not str(path_section.get('recycle') or '').strip():
        critical_errors.append('path.recycle — 逻辑删除回收站路径（必填）')
    if critical_errors:
        raise ConfigError(
            '配置文件缺少关键项，请打开 config.yaml 补全后重试：',
            critical_errors,
        )

    if merged['subtitle_script'] not in ('s2t', 't2s'):
        raise ConfigError('字幕繁简转换配置错误：', ['subtitle_script 必须是 s2t 或 t2s'])
    sources = merged['subtitle_sources']
    if not isinstance(sources, list) or any(item not in SUBTITLE_FORMATS for item in sources):
        raise ConfigError('字幕来源格式配置错误：', ['subtitle_sources 必须是仅含 lrc、srt、vtt 的列表'])

    parallel_formats = merged['parallel_unzip_formats']
    if not isinstance(parallel_formats, list) or any(kind not in _PARALLEL_UNZIP_FORMATS
                                                     for kind in parallel_formats):
        raise ConfigError('并行解压格式配置错误：', [
            'parallel_unzip_formats 可包含 zip、split_zip、7z、aes_zip、nested_zip、encrypted_7z',
        ])

    boolean_errors = _validate_config_boolean_types(merged)
    if boolean_errors:
        raise ConfigError(
            '配置文件中的布尔值格式错误，请修正后重试：',
            boolean_errors,
        )

    if applied_defaults:
        logger.info(
            '配置项缺失，已使用默认值：{}'.format(', '.join(applied_defaults)),
        )
    return merged


class Config:
    def __init__(self):
        raw = get_config(CONFIG_PATH)
        self._apply_config(_prepare_config(raw))

    def _apply_config(self, raw: dict):
        path_section = raw['path']
        self.output_path = str(path_section['output']).strip()
        self.resource_path = (path_section.get('resource') or '').strip()
        self.recycle_path = str(path_section['recycle']).strip()
        self.logical_deletion = raw['logical_deletion']
        self.archive_group = raw['archive_group'] if raw['archive_group'] in ('maker', 'cv') else 'none'
        self.archive_multi_cv = raw['archive_multi_cv'] if raw['archive_multi_cv'] in (
            'first', 'combined', 'multiple', 'junction') else 'first'
        self.flatten_wrappers = raw['flatten_wrappers']
        self.del_after_unzip = raw['del_after_unzip']
        filter_section = raw.get('filter') or {}
        self.filter_rules = resolve_filter_rules(filter_section)
        self.filter_extra_kw = extra_filter_keywords(filter_section, self.filter_rules)
        try:
            self.filter_extensions = normalize_filter_extensions(
                filter_section.get('appended_keywords', {}), filter_section.get('custom_rules', []),
            )
        except ValueError as err:
            raise ConfigError('过滤规则配置错误：', [str(err)]) from err
        self.filter_kw = build_filter_keywords(self.filter_rules, self.filter_extra_kw)
        self.filter_dir = filter_section.get('filter_dir', filter_section.get('filte_dir', True))
        self.del_after_reunzip = raw['del_after_reunzip']
        self.auto_next = raw['auto_next']
        self.lyrics_target = raw['lyrics_target'] if raw['lyrics_target'] in SUBTITLE_FORMATS else 'lrc'
        self.subtitle_sources = tuple(dict.fromkeys(raw['subtitle_sources']))
        self.subtitle_recycle_source = raw['subtitle_recycle_source']
        self.subtitle_script = raw['subtitle_script']
        for key in _SCRIPT_FLAGS:
            setattr(self, key, raw[key])
        self.workflow_steps = resolve_workflow_steps(raw.get('workflow_steps'))
        self.max_thread = int(raw['max_thread'])
        self.parallel_unzip_formats = tuple(dict.fromkeys(raw['parallel_unzip_formats']))
        self.native_aes_single_entry = raw['native_aes_single_entry']
        self.thread_threshold_mb = float(raw['thread_threshold_mb'])
        self.thread_compression_ratio = float(raw['thread_compression_ratio'])
        self.blacklist = raw.get('blacklist') or []
        self.renamer_config = _merge_section_defaults(raw.get('renamer'), RENAMER_DEFAULT_CONFIG)
        self.audio_convert_config = _merge_section_defaults(
            raw.get('audio_convert'),
            _AUDIO_CONVERT_DEFAULTS,
        )
        self.audio_tag_config = _merge_section_defaults(
            raw.get('audio_tag'),
            _AUDIO_TAG_DEFAULTS,
        )


def _merge_section_defaults(section: Any, defaults: dict[str, Any]) -> dict[str, Any]:
    merged = dict(defaults)
    if isinstance(section, dict):
        merged.update(section)
    return merged


def get_config(path):
    try:
        document = _load_yaml(path)
        document = _ensure_renamer_section(document, path)
        document, _ = _normalize_config_keys(document, path)
        return _to_plain_dict(document)
    except Exception as err:
        if isinstance(err, FileNotFoundError):
            logger.error(f'配置文件加载失败："{os.path.normpath(path)}"')
            logger.error(f'FileNotFoundError: {err.strerror}')
        else:
            logger.error(f'配置文件解析失败："{os.path.normpath(path)}"')
            logger.error(f'{type(err).__name__}: {err}')
        return None


def _normalize_config_keys(config, yaml_path: str):
    """将旧版配置键名迁移为统一命名；必要时写回 yaml（保留注释）。"""
    changed = False

    filter_section = config.get('filter')
    if isinstance(filter_section, dict):
        if 'filter_dir' not in filter_section and 'filte_dir' in filter_section:
            filter_section['filter_dir'] = filter_section.pop('filte_dir')
            changed = True

    renamer_section = config.get('renamer')
    if isinstance(renamer_section, dict):
        if 'scanner_max_depth' not in renamer_section and 'scaner_max_depth' in renamer_section:
            renamer_section['scanner_max_depth'] = renamer_section.pop('scaner_max_depth')
            changed = True

    if changed:
        logger.info(f'已迁移旧版配置键名："{os.path.normpath(yaml_path)}"')
        _save_yaml(yaml_path, config)

    return config, changed


def save_settings(updates: dict) -> tuple[bool, str | None]:
    """将设置对话框中的字段写回 config.yaml，尽量保留原有注释。"""
    try:
        document = _load_yaml(CONFIG_PATH)
        document, _ = _normalize_config_keys(document, CONFIG_PATH)
        document = _ensure_renamer_section(document, CONFIG_PATH)

        path_section = document.setdefault('path', CommentedMap())
        if 'output_path' in updates:
            path_section['output'] = _normalize_config_path(updates['output_path'])
        if 'resource_path' in updates:
            path_section['resource'] = _normalize_config_path(updates['resource_path'])
        if 'recycle_path' in updates:
            path_section['recycle'] = _normalize_config_path(updates['recycle_path'])

        for key in ('logical_deletion', 'del_after_unzip', 'del_after_reunzip', 'auto_next',
                    'flatten_wrappers', 'archive_group', 'archive_multi_cv',
                    'max_thread', 'lyrics_target', 'subtitle_sources', 'subtitle_recycle_source',
                    'subtitle_script', *_SCRIPT_FLAGS):
            if key in updates:
                document[key] = updates[key]

        if 'subtitle_format_enabled' in updates and 'subtitle_script_enabled' in updates:
            for key in ('subtitle_keep_format', 'subtitle_convert_audio_name', 'subtitle_convert_title'):
                document.pop(key, None)

        if 'workflow_steps' in updates:
            steps_map = CommentedMap()
            resolved = resolve_workflow_steps(updates['workflow_steps'])
            for step_id in WORKFLOW_STEP_IDS:
                steps_map[step_id] = bool(resolved.get(step_id, False))
            document['workflow_steps'] = steps_map

        if any(key in updates for key in ('filter_dir', 'filter_rules', 'filter_extensions')):
            filter_section = document.setdefault('filter', CommentedMap())
            if 'filter_dir' in updates:
                filter_section['filter_dir'] = updates['filter_dir']
            if 'filter_rules' in updates:
                rules_map = CommentedMap()
                for rule_id, enabled in updates['filter_rules'].items():
                    rules_map[rule_id] = bool(enabled)
                filter_section['rules'] = rules_map
                extras = updates.get('filter_extra_kw') or []
                filter_section['keyword'] = build_filter_keywords(
                    updates['filter_rules'], extras,
                )
            if 'filter_extensions' in updates:
                extensions = updates['filter_extensions']
                filter_section.update(normalize_filter_extensions(
                    extensions.get('appended_keywords', filter_section.get('appended_keywords', {})),
                    extensions.get('custom_rules', filter_section.get('custom_rules', [])),
                ))

        renamer_section = document.setdefault('renamer', CommentedMap())
        renamer_keys = {
            'scraper_locale': 'scraper_locale',
            'scraper_http_proxy': 'scraper_http_proxy',
            'renamer_template': 'renamer_template',
            'renamer_cv_list_left': 'renamer_cv_list_left',
            'renamer_cv_list_right': 'renamer_cv_list_right',
            'renamer_tags_list_left': 'renamer_tags_list_left',
            'renamer_tags_list_right': 'renamer_tags_list_right',
            'renamer_age_cat_left': 'renamer_age_cat_left',
            'renamer_age_cat_right': 'renamer_age_cat_right',
            'renamer_rjcode_display_locales': 'renamer_rjcode_display_locales',
        }
        for update_key, yaml_key in renamer_keys.items():
            if update_key in updates:
                value = updates[update_key]
                if update_key == 'renamer_rjcode_display_locales':
                    from scraper.rjcode_locales import normalize_display_locales
                    renamer_section[yaml_key] = normalize_display_locales(value)
                    renamer_section.pop('renamer_include_alt_rjcodes', None)
                else:
                    renamer_section[yaml_key] = value

        if 'flac_compression' in updates or 'flac_max_workers' in updates:
            audio_section = document.setdefault('audio_convert', CommentedMap())
            if 'flac_compression' in updates:
                try:
                    level = int(updates['flac_compression'])
                except (TypeError, ValueError):
                    level = 5
                audio_section['flac_compression'] = max(0, min(12, level))
            if 'flac_max_workers' in updates:
                try:
                    workers = int(updates['flac_max_workers'])
                except (TypeError, ValueError):
                    workers = 4
                audio_section['max_workers'] = max(1, min(32, workers))

        if any(key in updates for key in ('tag_max_workers', 'tag_embed_cover', 'tag_embed_lyrics', 'tag_save_cover_jpg')):
            tag_section = document.setdefault('audio_tag', CommentedMap())
            if 'tag_max_workers' in updates:
                try:
                    workers = int(updates['tag_max_workers'])
                except (TypeError, ValueError):
                    workers = 4
                tag_section['max_workers'] = max(1, min(32, workers))
            if 'tag_embed_cover' in updates:
                tag_section['embed_cover'] = bool(updates['tag_embed_cover'])
            if 'tag_embed_lyrics' in updates:
                tag_section['embed_lyrics'] = updates['tag_embed_lyrics']
            if 'tag_save_cover_jpg' in updates:
                tag_section['save_cover_jpg'] = bool(updates['tag_save_cover_jpg'])

        _save_yaml(CONFIG_PATH, document)
        return True, None
    except Exception as err:
        logger.error(f'保存配置失败："{os.path.normpath(CONFIG_PATH)}"')
        logger.error(f'{type(err).__name__}: {err}')
        return False, str(err)


def _ensure_renamer_section(config, yaml_path: str):
    """确保 config 含有 renamer 段；缺失时从旧版 config.json 迁移。"""
    if config.get('renamer'):
        return config

    if os.path.isfile(LEGACY_RENAMER_CONFIG_PATH):
        with open(LEGACY_RENAMER_CONFIG_PATH, encoding='utf-8') as f:
            legacy = json.load(f)
        if not legacy.get('_deprecated'):
            config['renamer'] = CommentedMap(legacy)
            logger.info(f'已从 {LEGACY_RENAMER_CONFIG_PATH} 迁移重命名配置到 {yaml_path}')
            _save_yaml(yaml_path, config)
        else:
            config['renamer'] = CommentedMap(copy.deepcopy(RENAMER_DEFAULT_CONFIG))
    else:
        config['renamer'] = CommentedMap(copy.deepcopy(RENAMER_DEFAULT_CONFIG))
    return config
