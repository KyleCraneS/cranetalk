"""小助手版本：打包时 build_dist.py 把 VERSION 写在解压目录根部（和 runtime 目录平级）。"""
from __future__ import annotations

import sys
from pathlib import Path

from . import __version__


def package_version() -> str:
    """读 解压目录里的 VERSION；读不到或为空就用包内的 __version__。"""
    try:
        text = (Path(sys.executable).parents[1] / "VERSION").read_text(encoding="utf-8").strip()
    except (OSError, IndexError, ValueError):
        return __version__
    return text or __version__
