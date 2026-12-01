"""平台弹了滑块或验证码：服务器执行者只识别并停下，绝不破解或绕过。各平台的网页客户端都抛这一个异常。"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from ..client import ChannelsError

CAPTCHA_TEXT = "平台弹了验证码或滑块，需要人工处理"


class CaptchaError(ChannelsError):
    """页面弹了滑块或验证码：只识别并停下，绝不破解或绕过；code 为 None。"""

    def __init__(self, message: str = CAPTCHA_TEXT, evidence: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.evidence = evidence          # evidence_of 的结果：命中了哪一项、停在哪个页面、截图


SHOT_MAX = 3 * 1024 * 1024               # 截图最大字节数，超过就不留


def evidence_of(page: Any, hit: str) -> dict[str, Any]:
    """弹验证时留下的证据：hit 是命中了哪一项（如「页面上有验证框」）；where 是停在哪个页面（只留域名和路径，
    不留参数）；shot 是这一刻浏览器画面的 PNG（拍不到、太大是空）；url 是完整网址，只放内存给人工过验证时重开页面用
    （不写日志、不给网页）。只读：截图不点、不动页面。永不抛错。"""
    where, full = "", ""
    try:
        full = str(page.url() or "")[:2000]
        u = urlsplit(full)
        where = f"{u.hostname or ''}{u.path}"[:120]
    except Exception:  # noqa: BLE001 —— 只是证据
        pass
    shot = b""
    try:
        got = page.screenshot()
        shot = got if isinstance(got, bytes) and len(got) <= SHOT_MAX else b""
    except Exception:  # noqa: BLE001
        pass
    return {"hit": str(hit)[:80], "where": where, "shot": shot, "url": full}


def hits_text(got: Any) -> str:
    """CAPTCHA_JS 那种 {url_hit, el_hit, text_hit} → 命中项的说法（顿号隔开）；都没有是空串。"""
    if not isinstance(got, dict):
        return ""
    names = (("url_hit", "网址带 captcha／verify"), ("el_hit", "页面上有看得见的验证框"), ("text_hit", "页面上有验证提示字"))
    return "、".join(label for key, label in names if got.get(key))
