"""平台下载：读服务器上的 manifest.json，决定哪些安装包可以下载。

manifest.json 格式：{"items": [{"key", "file", "title", "version", "size", "sha256", "uploaded_at"}]}
- key 只认 helper（电脑小助手）、wechat（微信 4.1.x 安装包）。
- file 只能是纯文件名（不含目录、不含 .. ），文件路径只用 folder / file 拼。
- 每次调用都重新读，上传后不用重启服务。
- 不合格的项（类型不对、文件不存在、实际大小和 size 不符）直接跳过，永远不抛错。
  sha256 只是存着给人核对，这里不校验（每次请求都算哈希太慢）。
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

KEYS = ("helper", "wechat")
MANIFEST = "manifest.json"
MAX_MANIFEST_BYTES = 1_000_000
FILE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
VERSION_RE = re.compile(r"^(\d{8})-h(\d+)$")


def version_key(v: Any) -> tuple[int, int] | None:
    """小助手版本 YYYYMMDD-hN → (日期, N)；格式不对返回 None（版本未知）。"""
    m = VERSION_RE.match(v) if isinstance(v, str) else None
    return (int(m.group(1)), int(m.group(2))) if m else None


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _valid(folder: Path, it: Any) -> bool:
    if not isinstance(it, dict) or it.get("key") not in KEYS:
        return False
    file, title, version = it.get("file"), it.get("title"), it.get("version")
    if not isinstance(file, str) or not FILE_RE.match(file) or file != Path(file).name or file in (".", ".."):
        return False
    if not isinstance(title, str) or not isinstance(version, str):
        return False
    size, sha, at = it.get("size"), it.get("sha256"), it.get("uploaded_at")
    if not _is_int(size) or size < 0 or not _is_int(at):
        return False
    if not isinstance(sha, str) or not SHA_RE.match(sha):
        return False
    try:
        path = folder / file
        return path.is_file() and path.stat().st_size == size
    except OSError:
        return False


def load_manifest(folder: Path | None) -> dict[str, dict[str, Any]]:
    """key → 条目，只含通过检查的项。同一个 key 出现多次时，后面的覆盖前面的。"""
    if folder is None:
        return {}
    try:
        path = folder / MANIFEST
        if not path.is_file() or path.stat().st_size > MAX_MANIFEST_BYTES:
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for it in items:
        try:
            if _valid(folder, it):
                out[it["key"]] = it
        except Exception:                       # 防御：一个坏项不能拖垮整个列表
            log.warning("下载清单里有一项无法检查，已跳过")
    return out


def public_items(manifest: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """给网页看的：不含 file、sha256 和任何路径。"""
    return [{"key": k, "title": it["title"], "version": it["version"], "size": it["size"]}
            for k, it in manifest.items()]


def latest_helper_version(manifest: dict[str, dict[str, Any]]) -> str | None:
    """平台上最新的小助手版本；没有或格式不对返回 None。"""
    it = manifest.get("helper")
    return it["version"] if it and version_key(it["version"]) else None
