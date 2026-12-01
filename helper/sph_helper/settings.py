"""本机配置：helper.json 只存平台地址和小助手编号；令牌只经 DPAPI 存 token.dpapi。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from . import dpapi
from .paths import data_dir

CONFIG_NAME = "helper.json"
TOKEN_NAME = "token.dpapi"


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def save(server: str, helper_id: int, token: str) -> None:
    base = data_dir()
    _atomic_write(base / TOKEN_NAME, dpapi.protect(token.encode("utf-8")))
    _atomic_write(base / CONFIG_NAME,
                  json.dumps({"server": server, "helper_id": int(helper_id)}, ensure_ascii=False).encode("utf-8"))


def load() -> dict[str, Any]:
    """{"server", "helper_id", "token"}；没配对或文件坏了返回 {}。"""
    base = data_dir()
    try:
        cfg = json.loads((base / CONFIG_NAME).read_text(encoding="utf-8"))
        token = dpapi.unprotect((base / TOKEN_NAME).read_bytes()).decode("utf-8")
        server = str(cfg["server"])
        helper_id = int(cfg["helper_id"])
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    if not server or not token:
        return {}
    return {"server": server, "helper_id": helper_id, "token": token}
