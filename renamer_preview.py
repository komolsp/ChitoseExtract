"""Shared metadata and naming preview for the desktop interfaces."""

import copy
import json

from dlrenamer.runner import create_renamer_from_dict
from scraper.work_metadata import WorkMetadata
from template_logic import finalize_folder_name, resolve_rename_template


# config.yaml 注释中的示例作品 RJ363096（桃色CODE / 道草屋）
SAMPLE_PREVIEW_METADATA: WorkMetadata = {
    'rjcode': 'RJ363096',
    'work_name': '道草屋 なつな2...',
    'maker_id': 'RG56961',
    'maker_name': '桃色CODE',
    'release_date': '2024-03-15',
    'series_id': 'SR00001234',
    'series_name': '道草屋',
    'age_category': 'R18',
    'tags': ['舔耳', 'ASMR', '姐姐', '治愈', '耳舐め'],
    'cvs': ['なつな'],
    'cover_url': '',
    'rjcodes_by_locale': {'ja_jp': 'RJ363095', 'zh_cn': 'RJ363096'},
}


def _load_preview_metadata() -> WorkMetadata:
    """优先使用本地刮削缓存中的真实元数据，否则回退到示例作品。"""
    sample = copy.deepcopy(SAMPLE_PREVIEW_METADATA)
    try:
        from scraper.db import WorkMetadataCache, db

        db.connect(reuse_if_open=True)
        for rjcode in ('RJ363096',):
            row = WorkMetadataCache.get_or_none(WorkMetadataCache.rjcode == rjcode)
            if row:
                cached = json.loads(row.metadata)
                return _merge_preview_metadata(sample, cached)
        row = WorkMetadataCache.select().order_by(WorkMetadataCache.rjcode).first()
        if row:
            cached = json.loads(row.metadata)
            return _merge_preview_metadata(sample, cached)
    except Exception:
        pass
    return sample


def _merge_preview_metadata(sample: WorkMetadata, cached: WorkMetadata) -> WorkMetadata:
    """用示例作品补全缓存中缺失的预览字段（如 series_name）。"""
    merged = copy.deepcopy(cached)
    for key, value in sample.items():
        current = merged.get(key)
        if current is None or current == '':
            merged[key] = value
    return merged


def _compile_name_preview(
        template: str, renamer_overrides: dict | None = None, *,
        renamer_config: dict | None = None, metadata: WorkMetadata | None = None,
) -> tuple[str, WorkMetadata]:
    if metadata is None:
        metadata = _load_preview_metadata()
    if not template:
        return '', metadata

    exec_template, _strip_rj = resolve_rename_template(template)
    renamer_cfg = copy.deepcopy(renamer_config or {})
    renamer_cfg['renamer_template'] = exec_template
    if renamer_overrides:
        renamer_cfg.update(renamer_overrides)
    # 预览时始终展示 age_cat，便于用户在模板中查看年龄分级效果
    renamer_cfg['renamer_age_cat_ignore_r18'] = False
    renamer, _errors = create_renamer_from_dict(renamer_cfg)
    if not renamer:
        return '', metadata
    try:
        compiled = renamer.preview_folder_name(metadata, exec_template)
        return finalize_folder_name(template, compiled), metadata
    except Exception:
        return '', metadata
