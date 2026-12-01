"""探查记录只留结构：不保留字符串原值，只保留少量非敏感的标识字段和枚举值。"""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

MAX_DEPTH = 12
SMALL_INT = 100000
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,40}$")
# 记录顶层原样保留的标识字段
KEEP_FIELDS = ("kind", "api", "method", "cgi_cmdid", "status")
URL_FIELDS = ("url", "path", "page")
_MAX_KEEP_LEN = 200


def structure(value: Any, depth: int = 0) -> Any:
    if depth > MAX_DEPTH:
        return "..."
    if isinstance(value, dict):
        return {(k if isinstance(k, str) and _KEY_RE.match(k) else "<key>"): structure(v, depth + 1)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        first = structure(value[0], depth + 1) if value else None
        return {"list": len(value), "item": first}
    if isinstance(value, str):
        return f"str:{len(value)}"
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if abs(value) < SMALL_INT else f"int:{len(str(abs(value)))}"
    if isinstance(value, float):
        return "float"
    if value is None:
        return None
    return type(value).__name__


def safe_url(url: str) -> str:
    """只留 协议+主机+路径；查询参数留键名，值换成结构。"""
    try:
        parts = urlsplit(url)
    except ValueError:
        return f"str:{len(url)}"
    base = (f"{parts.scheme}://{parts.netloc}" if parts.netloc else "") + parts.path
    if parts.query:
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        base += "?" + "&".join(
            f"{k if _KEY_RE.match(k) else '<key>'}={structure(v)}" for k, v in pairs)
    return base[:_MAX_KEEP_LEN]


def _record(d: dict) -> dict:
    out = structure(d)
    for k in KEEP_FIELDS:
        v = d.get(k)
        if isinstance(v, str):
            out[k] = v[:_MAX_KEEP_LEN]
        elif isinstance(v, (int, bool)):
            out[k] = v
    for k in URL_FIELDS:
        if isinstance(d.get(k), str):
            out[k] = safe_url(d[k])
    return out


def probe_record(data: Any) -> Any:
    """脱敏一条探查记录：信封和其中的 data 都保留标识字段，其余只留结构。"""
    if not isinstance(data, dict):
        return structure(data)
    out = _record(data)
    inner = data.get("data")
    if isinstance(inner, dict):
        out["data"] = _record(inner)
    return out


# ---- 探查结构行（h10 附带）：页面报来的请求/返回结构打到小助手控制台 ----
# 页面发来的东西不可信：只认结构写法（"str:长度" 这类），别的值一律换成 "?"，像取值的键名换成 <key>，
# 所以就算页面脚本出错把取值塞进来，控制台也打不出来
SHAPE_MAX_DEPTH = 12
SHAPE_MAX_KEYS = 80
_SHAPE_LEAF_RE = re.compile(r"^(?:(?:str|arr|obj):\d{1,9}|num|bool|null|undef|function|symbol|bigint)$")
_ARR_HEAD_RE = re.compile(r"^arr:\d{1,9}$")
_CGI_RE = re.compile(r"^[a-z][a-z0-9_]{0,59}$")
_SHAPE_DIRS = {"req": "请求", "res": "返回"}
_SHAPE_STATUS = {"ok": "成功", "rejected": "被拒", "unclear": "说不清"}
_ERR_NAME_RE = re.compile(r"^[A-Za-z]{1,40}$")


def _shape_key(k: Any) -> str:
    if isinstance(k, str) and _KEY_RE.match(k) and not re.search(r"\d{3}", k) and not k.lower().startswith("wxid_"):
        return k
    return "<key>"


def clean_shape(value: Any, depth: int = 0) -> Any:
    """只留结构写法：对象逐个字段（最多 80 个）；数组只认 ["arr:长度", 第一项]；叶子不是结构写法就换成 "?"。"""
    if depth > SHAPE_MAX_DEPTH:
        return "?"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for i, (k, v) in enumerate(value.items()):
            if i >= SHAPE_MAX_KEYS:
                break
            out[_shape_key(k)] = clean_shape(v, depth + 1)
        return out
    if isinstance(value, list):
        head = value[0] if value and isinstance(value[0], str) and _ARR_HEAD_RE.match(value[0]) else "?"
        return [head] + [clean_shape(v, depth + 1) for v in value[1:2]]
    if isinstance(value, str) and _SHAPE_LEAF_RE.match(value):
        return value
    return "?"


def shape_line(data: Any) -> str | None:
    """页面报来的一份结构 → 控制台的一行；接口名、方向不对就不打（None）。
    例：探查：页面自己的 pc_findercomment 返回结构（成功） {"envelope":{…},"resp":{…}}"""
    if not isinstance(data, dict):
        return None
    cgi, way, shape, status = data.get("cgi"), data.get("dir"), data.get("shape"), data.get("status")
    if not isinstance(cgi, str) or not _CGI_RE.match(cgi) or re.search(r"\d{3}", cgi):
        return None
    if not isinstance(way, str) or way not in _SHAPE_DIRS or not isinstance(shape, dict):
        return None
    judged = _SHAPE_STATUS.get(status) if way == "res" and isinstance(status, str) else None
    body = json.dumps(clean_shape(shape), ensure_ascii=False, separators=(",", ":"))
    return f"探查：页面自己的 {cgi} {_SHAPE_DIRS[way]}结构{f'（{judged}）' if judged else ''} {body}"


def note_line(data: Any) -> str | None:
    """页面脚本自己的简短说明（只认写好的几种，带异常类型，不带取值）。"""
    if not isinstance(data, dict) or data.get("what") != "cache_error":
        return None
    err = data.get("error")
    name = err if isinstance(err, str) and _ERR_NAME_RE.match(err) else "Error"
    return f"页面脚本：主页缓存记录出错，已跳过（{name}），不影响扫描和找视频"
