from __future__ import annotations

import re
from typing import Final

from scraper.locale import Locale
from scraper.langs import EN_US, JA_JP, KO_KR, ZH_CN, ZH_TW
from scraper.translation import Translation


# 读取翻译文件
def _load_translations():
    translations: dict[Locale, Translation] = {
        Locale.en_us: EN_US,
        Locale.ja_jp: JA_JP,
        Locale.ko_kr: KO_KR,
        Locale.zh_cn: ZH_CN,
        Locale.zh_tw: ZH_TW,
    }
    return translations


class Dlsite(object):
    TRANSLATIONS: Final = _load_translations()
    WORKNO_PATTERN: Final = re.compile(r'[RBV]J(\d{6}|\d{8})(?!\d+)')
    RJCODE_PATTERN: Final = re.compile(r'RJ(\d{6}|\d{8})(?!\d+)')
    RGCODE_PATTERN: Final = re.compile(r'RG(\d{5})(?!\d+)')
    SRICODE_PATTERN: Final = re.compile(r'SRI(\d{10})(?!\d+)')

    # 提取字符串中的 workno
    @staticmethod
    def parse_workno(string: str, *, folder_path: str | None = None):
        from file_ops import parse_rj_code, allow_bare_rj_digit_match
        allow_bare = False
        if folder_path:
            allow_bare = allow_bare_rj_digit_match(directory_roots=[folder_path])
        return parse_rj_code(string, allow_bare=allow_bare)

    @staticmethod
    def compile_product_api_url(rjcode: str):
        return f'https://www.dlsite.com/maniax/api/=/product.json?workno={rjcode}'
