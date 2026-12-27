from __future__ import annotations

import datetime
import os
import tempfile

PASSWORD_PATH = 'password.txt'


class Password:
    def __init__(self, password: str, add_date: str | None = None, hit_count: int = 0,
                 last_hit_date: str = ''):
        self.password = password  # 密码内容
        self.add_date = (
            datetime.datetime.now().strftime('%Y-%m-%d %H:%M') if add_date is None else add_date
        )  # 添加日期
        self.hit_count = hit_count  # 命中次数
        self.last_hit_date = last_hit_date  # 最后一次命中日期

    def hit(self):
        """记录密码命中"""
        self.hit_count += 1
        self.last_hit_date = str(datetime.datetime.now().date())


def _added_at(pwd: Password) -> datetime.datetime:
    for pattern in ('%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            return datetime.datetime.strptime(pwd.add_date, pattern)
        except (TypeError, ValueError):
            continue
    return datetime.datetime.min


def sort_passwords(passwords: list, last_hit_weight: float = 0.5) -> list:
    """
    按添加日期和命中次数排序密码列表。

    最近添加的密码优先；添加日期相同时，命中次数更高的优先。

    Args:
        passwords: Password对象列表
        last_hit_weight: 为兼容旧调用保留，不再参与排序

    Returns:
        排序后的Password列表
    """

    return sorted(
        passwords,
        key=lambda pwd: (_added_at(pwd), pwd.hit_count),
        reverse=True,
    )


def latest_added_passwords(passwords: list[Password]) -> tuple[str, ...]:
    dated = [(_added_at(pwd), pwd) for pwd in passwords]
    latest = max((added for added, _ in dated), default=datetime.datetime.min)
    if latest == datetime.datetime.min:
        return ()
    return tuple(pwd.password for pwd in sorted(
        (pwd for added, pwd in dated if added == latest),
        key=lambda pwd: pwd.hit_count, reverse=True,
    ))


def prioritize_latest_hits(passwords: list[Password]) -> list[Password]:
    """将最近一次命中的密码放到快速通道，其余保持原排序。"""
    ordered = sort_passwords(passwords)

    def get_last_hit_date(pwd: Password) -> datetime.date | None:
        try:
            return datetime.datetime.strptime(pwd.last_hit_date, "%Y-%m-%d").date()
        except (TypeError, ValueError):
            return None

    dated = [(pwd, get_last_hit_date(pwd)) for pwd in ordered]
    valid_dates = [date for _pwd, date in dated if date is not None]
    if not valid_dates:
        return ordered

    latest = max(valid_dates)
    fast_lane = [pwd for pwd, date in dated if date == latest]
    fast_lane.sort(key=lambda pwd: pwd.hit_count, reverse=True)
    return fast_lane + [pwd for pwd in ordered if pwd not in fast_lane]


class PasswordEncodingError(ValueError):
    pass


def _decode_library(raw: bytes):
    """Return text, whether migration is needed, and whether saving is safe."""
    for bom, codec in ((b'\xff\xfe\0\0', 'utf-32'), (b'\0\0\xfe\xff', 'utf-32'),
                       (b'\xff\xfe', 'utf-16'), (b'\xfe\xff', 'utf-16'),
                       (b'\xef\xbb\xbf', 'utf-8-sig')):
        if raw.startswith(bom):
            try:
                return raw.decode(codec), codec != 'utf-8-sig', True
            except UnicodeError:
                return '', True, False
    try:
        return raw.decode('utf-8'), False, True
    except UnicodeError:
        pass
    candidates = []
    for codec in ('gbk', 'cp932'):
        try:
            text = raw.decode(codec)
        except UnicodeError:
            continue
        if text not in candidates:
            candidates.append(text)
    if not candidates:
        return '', True, False
    # The preview is provisional. Never commit an ambiguous decoding.
    def score(text):
        return sum(2 if '\u3041' <= c <= '\u30ff' else
                   -1 if '\uff61' <= c <= '\uff9f' else 0 for c in text)
    return max(candidates, key=score), True, len(candidates) == 1


def _read_password_text(path: str) -> str:
    with open(path, 'rb') as file:
        return _decode_library(file.read())[0]


def check_library(path=PASSWORD_PATH):
    try:
        with open(path, 'rb') as file:
            raw = file.read()
    except FileNotFoundError:
        return None, False
    text, legacy, safe = _decode_library(raw)
    if not safe or '\ufffd' in text:
        raise PasswordEncodingError('密码库编码不明确或含替换字符，已保留原文件。请确认原编码并另存为 UTF-8 后再保存。')
    return raw, legacy


def read_password(path: str = PASSWORD_PATH):
    tmp = []
    if not os.path.isfile(path):
        return tmp
    for line in _read_password_text(path).splitlines():
        line = line.strip('\n').strip('\r')  # 去掉换行符
        # 只跳过空行，空格可能是密码的一部分
        if not line:
            continue
        str_pw = line.split("\t")
        pw_text = str_pw[0]
        if not pw_text:
            # 密码本体为空则忽略该行（例如误存了 "\t..." 这样的脏数据）
            continue
        add_date = str_pw[1] if len(str_pw) > 1 and str_pw[1] else str(datetime.datetime.now().date())
        try:
            hit_count = int(str_pw[2]) if len(str_pw) > 2 and str_pw[2] else 0
        except ValueError:
            hit_count = 0
        last_hit_date = str_pw[3] if len(str_pw) > 3 else ''
        tmp.append(Password(pw_text, add_date, hit_count, last_hit_date))
    return tmp


def write_password(passwords: list[Password], path: str = PASSWORD_PATH):
    """写入密码库；先写临时文件再原子替换，避免写入中断损坏文件。"""
    original, legacy = check_library(path)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=os.path.dirname(
                os.path.abspath(path)), prefix='.password-', delete=False) as file:
            tmp_path = file.name
            for item in passwords:
                if '\ufffd' in item.password:
                    raise PasswordEncodingError('密码含替换字符，已取消保存。')
                str_pw = (
                    f'{item.password}\t{item.add_date}\t{item.hit_count}\t{item.last_hit_date}'
                )
                file.write(str_pw + '\n')
        if legacy:
            with tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(path)),
                                             prefix='password-original-', suffix='.bak',
                                             delete=False) as backup:
                backup.write(original)
                backup.flush()
                os.fsync(backup.fileno())
        if check_library(path)[0] != original:
            raise PasswordEncodingError('密码库在保存期间发生变化，已保留原文件。')
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass


def get_str_passwords(passwords: list[Password]):
    str_passwords = []
    for password in passwords:
        str_passwords.append(password.password)
    return str_passwords


def hit_password(passwords: list[Password], str_password: str):
    for password in passwords:
        if password.password == str_password:
            password.hit()
            return True
    return False
