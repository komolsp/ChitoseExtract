import unittest

import task_runner
from workflow_status import row_status, STATES
from timeline import Archive, Timeline
from zip import Zip


class RunStatusManual7zTests(unittest.TestCase):
    def test_failure_ops_have_readable_labels(self):
        self.assertEqual(STATES.get('archive_failed'), '归档失败')
        self.assertEqual(STATES.get('filter_failed'), '过滤失败')
        self.assertEqual(STATES.get('rename_failed'), '重命名失败')
        self.assertEqual(STATES.get('convert_audio_failed'), '转换失败')
        self.assertEqual(STATES.get('tag_audio_failed'), '写入元数据失败')
        self.assertEqual(STATES.get('convert_audio_skip'), '已跳过转换')
        self.assertEqual(STATES.get('tag_audio_skip'), '已跳过写入元数据')

    def test_manual_password_row_includes_detail(self):
        zip_obj = Zip(r'D:\下载\RJ01990001.7z', [], False)
        zip_obj.manual_password_only = True
        zip_obj.compression_ratio_info['manual_password_only'] = True
        zip_obj.compression_ratio_info['manual_7z_probe'] = {
            'listable_without_password': True,
            'blocks': 1,
            'store_encrypted': True,
            'file_size': 3775660497,
        }
        timeline = Timeline(Archive(r'D:\下载\RJ01990001.7z'), 'unzip_failed', zip_obj)
        state, detail, failed = row_status(task_runner, [timeline])
        self.assertEqual(state, '特殊 7z · 待输密码')
        self.assertTrue(failed)
        self.assertIn('RJ01990001.7z', detail)
        self.assertIn('双击任务填密码', detail)

    def test_successful_last_audio_step_is_complete(self):
        root = r'D:\音声库\RJ01665169'
        timeline = Timeline(Archive(root), 'tag_audio', Archive(root))
        self.assertEqual(row_status(task_runner, [timeline]), ('已写入元数据', root, False))

    def test_nested_failure_is_not_hidden_by_success(self):
        root = r'D:\音声库\RJ01665169'
        completed = Timeline(Archive(root), 'tag_audio', Archive(root))
        failed = Timeline(Archive(root), 'unzip_failed', Archive(root))
        self.assertEqual(row_status(task_runner, [failed, completed]), ('解压失败', root, True))
