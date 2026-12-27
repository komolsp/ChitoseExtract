from __future__ import annotations

import os
import shutil
import sys

APP_NAME = 'ChitoseExtract'
LEGACY_STAGING_DIR_NAMES = frozenset({'Prekikoeru-KM'})


def is_staging_dir_name(name: str) -> bool:
    if name.startswith('.pk_'):
        return True
    if name in LEGACY_STAGING_DIR_NAMES:
        return True
    return name == APP_NAME


_SYSTEM_7ZIP_DIRS = (
    r'C:\Program Files\7-Zip',
    r'C:\Program Files (x86)\7-Zip',
)


def is_frozen() -> bool:
    return getattr(sys, 'frozen', False)


def app_dir() -> str:
    if is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def bundle_path(*parts: str) -> str:
    if is_frozen():
        base = getattr(sys, '_MEIPASS', app_dir())
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, *parts)


def user_path(*parts: str) -> str:
    return os.path.join(app_dir(), *parts)


def _tool(folder: str, name: str) -> str | None:
    """Respect existing sidecar tools, otherwise use the read-only bundle."""
    for path in dict.fromkeys((user_path(folder, name), bundle_path(folder, name))):
        if os.path.isfile(path):
            return path
    return None


def seven_zip_exe() -> str:
    tool = _tool('7zip', '7z.exe')
    if tool:
        return tool
    for folder in _SYSTEM_7ZIP_DIRS:
        candidate = os.path.join(folder, '7z.exe')
        if os.path.isfile(candidate):
            return candidate
    return user_path('7zip', '7z.exe')


def flac_exe() -> str | None:
    return _tool('flac', 'flac.exe') or shutil.which('flac')


def ffmpeg_minimal_exe() -> str | None:
    return _tool('ffmpeg-minimal', 'ffmpeg.exe')
