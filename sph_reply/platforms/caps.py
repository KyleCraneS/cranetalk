"""平台能力表：平台之间的差异集中写在这里，页面和引擎里不写 if platform == ...。

- login：qr_http＝纯 HTTP 扫码（视频号）；qr_browser＝服务器上的无头浏览器扫码（BrowserLoginDriver）
- verify：扫码后可能要求的二次验证（sms＝短信验证码；平台不收登录密码，只能输密码的验证以出错结束）
- reply_max_len：一条回复最多几个字（新平台的值实测后可改）
- threaded_replies：能不能回复楼中楼（回复某条评论下面的回复）
- thread_readback：读评论时能不能读到楼中楼（回复列表）。False 的平台，同步看不到「我们的回复有没有发出」，
  不能下「已核对、没发出」的结论，「结果未确认」要一直留给人确认
- default_interval_seconds：默认多久同步一次（秒；page_based 以外的平台都按 config 的 run.interval_seconds 同步，这里只是参考值）
- page_based：True＝读评论要在服务器浏览器里开页面（小红书、快手）。这样的平台不按 run.interval_seconds 同步，
  按这个号自己的 sync.page_interval_seconds（引擎另外保证不低于 PAGE_SYNC_MIN_SECONDS）；没有这个键＝不是
- sub_comment_rows：True＝能把楼中楼里别人的回复变成评论行（设置键 sync.reply_sub_comments 打开时）；号设置页据此给不给这个开关，没有这个键＝不能
  （抖音另有白名单：服务器配置 [platforms] douyin_sub_comment_accounts 里的账号 id 才能开，见 sub_comment_rows_allowed）
- send_per_hour、send_gap_seconds：自动发送的保守节奏（每号每小时上限、两条之间随机间隔的范围）
"""
from __future__ import annotations

from typing import Any

PLATFORM_CAPS: dict[str, dict[str, Any]] = {
    "channels": {
        "login": "qr_http", "verify": [],
        "reply_max_len": 500,                 # 沿用 service.MAX_REPLY_CHARS
        "threaded_replies": True, "thread_readback": True,
        "default_interval_seconds": 15,       # 沿用 config DEFAULTS["run"]
        "send_per_hour": 20, "send_gap_seconds": (20, 60),   # 沿用 config DEFAULTS["limits"]
    },
    "douyin": {
        "login": "qr_browser", "verify": ["sms"],
        "reply_max_len": 100, "threaded_replies": True, "thread_readback": False,
        "default_interval_seconds": 900, "sub_comment_rows": True,
        "send_per_hour": 20, "send_gap_seconds": (20, 60),
    },
    "kuaishou": {
        "login": "qr_browser", "verify": [],
        "reply_max_len": 254, "threaded_replies": True, "thread_readback": False,
        "default_interval_seconds": 900, "page_based": True, "sub_comment_rows": True,
        "send_per_hour": 20, "send_gap_seconds": (20, 60),
    },
    "xiaohongshu": {
        "login": "qr_browser", "verify": [],
        "reply_max_len": 280, "threaded_replies": True, "thread_readback": False,
        "default_interval_seconds": 900, "page_based": True, "sub_comment_rows": True,
        "send_per_hour": 20, "send_gap_seconds": (20, 60),
    },
    "bilibili": {
        "login": "qr_browser", "verify": [],
        "reply_max_len": 1000, "threaded_replies": True, "thread_readback": False,
        "default_interval_seconds": 300, "page_based": True, "sub_comment_rows": True,
        "send_per_hour": 10, "send_gap_seconds": (60, 180),
    },
    # 小黑盒：同步只随楼带回 0–2 条楼中楼，看不到我们的新回复，thread_readback 必须是 False（否则「结果未确认」会被改成可以重发）
    "heybox": {
        "login": "qr_browser", "verify": [],
        "reply_max_len": 300, "threaded_replies": True, "thread_readback": False,
        "default_interval_seconds": 300, "page_based": True, "sub_comment_rows": True,
        "send_per_hour": 10, "send_gap_seconds": (60, 180),
    },
}


def sub_comment_rows_allowed(file_cfg: dict[str, Any], platform: str, account_id: int) -> bool:
    """这个号能不能打开「也回楼中楼里别人的回复」：平台有 sub_comment_rows；抖音另外要账号 id 在
    [platforms] douyin_sub_comment_accounts（整数列表）里。没写、不是列表都当空列表；不是整数的项忽略（bool 不算）。"""
    if not (PLATFORM_CAPS.get(platform) or {}).get("sub_comment_rows", False):
        return False
    if platform != "douyin":
        return True
    platforms = file_cfg.get("platforms") if isinstance(file_cfg, dict) else None
    listed = platforms.get("douyin_sub_comment_accounts") if isinstance(platforms, dict) else None
    if not isinstance(listed, list):
        return False
    return any(isinstance(x, int) and not isinstance(x, bool) and x == account_id for x in listed)


def needs_browser(platform: str) -> bool:
    """这个平台的扫码要不要服务器上的浏览器。"""
    return (PLATFORM_CAPS.get(platform) or {}).get("login") == "qr_browser"
