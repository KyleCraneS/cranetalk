"""本机数据目录。"""
from __future__ import annotations

import os
from pathlib import Path


def data_dir() -> Path:
    """%LOCALAPPDATA%/sph-helper，不存在就建。"""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    path = Path(base) / "sph-helper"
    path.mkdir(parents=True, exist_ok=True)
    return path
