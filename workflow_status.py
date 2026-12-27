"""Status of one GPUI queue row, including nested tasks."""

STATES = {
    "create_timeline": "待处理", "find_zip": "待解压",
    "unzip_skip": "跳过解压",
    "unzip": "已解压", "unnest": "已解压", "insert_rj": "已识别 RJ",
    "archive": "已归档", "post_filter": "已过滤", "post_filter_skip": "已跳过过滤",
    "rename": "已完成", "rename_duplicate": "库中有重复",
    "convert_audio": "已转 FLAC", "convert_audio_skip": "已跳过转换",
    "convert_lyrics": "已转换字幕", "convert_lyrics_skip": "已跳过字幕转换",
    "convert_lyrics_current": "LRC 已是两位小数",
    "convert_lyrics_failed": "字幕转换失败",
    "tag_audio": "已写入元数据", "tag_audio_skip": "已跳过写入元数据",
    "unzip_failed": "解压失败", "scan_failed": "未发现可解压文件",
    "archive_failed": "归档失败", "filter_failed": "过滤失败",
    "rename_failed": "重命名失败", "convert_audio_failed": "转换失败",
    "tag_audio_failed": "写入元数据失败",
}


def row_status(runner, group):
    failed = [t for t in group if runner._timeline_step_failed(t)]
    manual = next((t for t in failed if runner._timeline_manual_7z_waiting(t)), None)
    last = (failed or group)[-1]
    ops = last.get_current_record().ops
    state = "特殊 7z · 待输密码" if manual else STATES.get(ops, "处理失败" if failed else ops)
    detail = (runner._timeline_manual_7z_status_detail(manual) if manual else
              " | ".join(dict.fromkeys(t.get_current_path() for t in (failed or group))))
    partial = [t.partial_output for t in failed if isinstance(getattr(t, "partial_output", None), str)]
    if partial:
        state = "解压不完整，已保留源包"
        detail += " | 部分产物：" + " | ".join(partial)
    if not failed:
        skipped = sum(getattr(t, 'skipped_flac', 0) for t in group)
        if ops == 'convert_audio_skip' and skipped:
            state = '目标已存在，跳过转换'
        elif ops == 'convert_audio' and skipped:
            state += f'（跳过已有目标 {skipped} 个）'
        if any(getattr(t, 'move_cleanup_pending', False) is True for t in group):
            state += '（已复制，源目录清理未完成）'
        if any(getattr(t, 'cleanup_pending', False) is True for t in group):
            state += '（源包清理未完成）'
        if any(getattr(t, 'retained_audio', False) is True for t in group):
            state += '（已保留源音频）'
    return state, detail, bool(failed)
