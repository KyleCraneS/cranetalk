"""抖音号在浏览器池里的 key：创作者中心客户端（douyin.py，回复自己作品的评论）和网页版客户端（douyin_web.py，评论博主）
必须用同一个 key，同一个号的浏览器才只开一个、两边才会互相排队（release_browser 也才关得对）。两边都只调这个函数。"""
from __future__ import annotations

from .login import profile_name


def douyin_browser_key(uid: str, profile: str) -> str:
    """douyin:<uid>；还没有 uid 时用资料夹名，再没有就按 uid 算出资料夹名（uid 为空时和以前一样）。"""
    return f"douyin:{uid or profile or profile_name('douyin', uid)}"
