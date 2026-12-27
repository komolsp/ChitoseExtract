"""无 SE / 无效果音过滤规则单元测试。"""

import re
import unittest

from filter_rules import (
    DEFAULT_FILTER_RULES,
    build_filter_keywords,
    compile_user_filter_patterns,
    normalize_filter_extensions,
    resolve_filter_rules,
)


def _matches_any(path: str, keywords: list[str]) -> bool:
    upper = path.upper()
    return any(re.search(keyword, upper) for keyword in keywords)


class TestNoSeFilterRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.keywords = build_filter_keywords(dict(DEFAULT_FILTER_RULES))

    def test_no_sfx_chinese_folder_wav(self):
        path = (
            r'曾经当作自慰配菜的憧憬的JK偶像组成了淫乱的女仆后宫'
            r'\正篇(无效果音ver)\WAV\01：序章.wav'
        )
        self.assertTrue(_matches_any(path, self.keywords))

    def test_no_sfx_chinese_folder_segment(self):
        path = r'D:\work\正篇(无效果音ver)\WAV'
        self.assertTrue(_matches_any(path, self.keywords))

    def test_normal_version_not_matched_by_no_se_wav(self):
        path = r'work\正篇(普通ver)\WAV\01.wav'
        self.assertFalse(_matches_any(path, self.keywords))

    def test_japanese_koukaon_nashi_still_matches(self):
        path = r'ダブルメイドまとめ\2.効果音無し本編\wav\NonSE.wav'
        self.assertTrue(_matches_any(path, self.keywords))

    def test_no_se_folder_name(self):
        path = r'D:\音声\[RJ12345678]秘书\wav_NO SE\01.wav'
        self.assertTrue(_matches_any(path, self.keywords))

    def test_koukaon_cut_folder(self):
        """日文「効果音カット版」应命中无 SE 规则。"""
        path = r'D:\work\[RJ01330941]title\03_効果音カット版\02_wav\01.flac'
        self.assertTrue(_matches_any(path, self.keywords))

    def test_koukaon_cut_folder_segment(self):
        path = r'D:\work\title\03_効果音カット版'
        self.assertTrue(_matches_any(path, self.keywords))

    def test_chinese_sfx_cut_folder(self):
        """中文「效果音删减版」应命中无 SE 规则。"""
        path = r'D:\work\title\03_效果音删减版\02_wav\01.flac'
        self.assertTrue(_matches_any(path, self.keywords))

    def test_chinese_sfx_cut_folder_segment(self):
        path = r'D:\work\title\03_效果音删减版'
        self.assertTrue(_matches_any(path, self.keywords))

    def test_chinese_sfx_jianxiao_variant(self):
        path = r'D:\work\title\效果音削減版'
        self.assertTrue(_matches_any(path, self.keywords))


class TestFilterRuleDefaults(unittest.TestCase):
    def test_missing_or_empty_filter_section_uses_defaults(self):
        self.assertEqual(resolve_filter_rules(None), DEFAULT_FILTER_RULES)
        self.assertEqual(resolve_filter_rules({}), DEFAULT_FILTER_RULES)

    def test_explicit_empty_legacy_keyword_list_disables_rules(self):
        resolved = resolve_filter_rules({'keyword': []})
        self.assertTrue(resolved)
        self.assertFalse(any(resolved.values()))


class TestMp3LosslessGuard(unittest.TestCase):
    """有 FLAC 等无损时允许删 MP3；仅有 MP3 时保护。"""

    def test_skip_mp3_when_no_lossless(self):
        from filter import Filter

        f = Filter([r'\.MP3$'], True, logger=_NullLogger())
        self.assertTrue(f._skip_mp3_without_lossless(r'D:\a\track.mp3', has_lossless=False))
        self.assertFalse(f._skip_mp3_without_lossless(r'D:\a\track.mp3', has_lossless=True))
        self.assertFalse(f._skip_mp3_without_lossless(r'D:\a\cover.jpg', has_lossless=False))

    def test_scope_detects_flac(self):
        from filter import Filter

        self.assertTrue(Filter._scope_has_lossless(['02_wav', '01.flac', 'cover.jpg']))
        self.assertFalse(Filter._scope_has_lossless(['01_mp3', '01.mp3', 'cover.jpg']))


class TestUserFilterRules(unittest.TestCase):
    def test_added_keywords_are_literal_and_follow_the_builtin_switch(self):
        from filter import Filter

        added = normalize_filter_extensions({'full': ['[Bonus]', '[bonus]']}, [])
        self.assertEqual(added['appended_keywords'], {'full': ['[Bonus]']})
        entries = ['01.wav', '[bONus]/01.wav', 'unrelated.wav', '01_FULL.wav']
        matcher = Filter(['FULL'], False, _NullLogger(),
                         user_patterns=compile_user_filter_patterns({'full': True}, added))
        self.assertEqual(matcher.pre_filter(entries), ['01.wav', 'unrelated.wav'])
        matcher = Filter([], False, _NullLogger(),
                         user_patterns=compile_user_filter_patterns({'full': False}, added))
        self.assertIsNone(matcher.pre_filter(entries))

    def test_custom_suffix_does_not_match_a_parent_folder(self):
        from filter import Filter

        extensions = normalize_filter_extensions({}, [
            {'name': 'Artwork', 'kind': 'suffix', 'terms': ['psd', '.PSD'], 'enabled': True},
            {'name': 'Drafts', 'kind': 'keyword', 'terms': ['draft', 'sample'], 'enabled': True},
            {'name': 'Disabled', 'kind': 'keyword', 'terms': ['keep'], 'enabled': False},
        ])
        self.assertEqual(extensions['custom_rules'][0]['terms'], ['.psd'])
        matcher = Filter([], True, _NullLogger(), user_patterns=compile_user_filter_patterns({}, extensions))
        self.assertIsNone(matcher._matches_directory(r'work\art.PSD', 'work'))
        self.assertIsNotNone(matcher._matches_directory(r'work\draft', 'work'))
        entries = ['art.PSD', 'art.psd/keep.wav', 'draft/1.wav', 'sample.txt', 'keep.wav', 'fake.psd.bak']
        self.assertEqual(matcher.pre_filter(entries), ['art.psd/keep.wav', 'keep.wav', 'fake.psd.bak'])


class _NullLogger:
    def info(self, *a, **k):
        pass

    def warning(self, *a, **k):
        pass


if __name__ == '__main__':
    unittest.main()
