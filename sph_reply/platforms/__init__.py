"""抖音、快手、小红书：能力表（caps.py）、浏览器扫码登录（login.py）、本机采样命令（probe.py）。

CLIENT_PLATFORMS：已经有读评论客户端的平台。配置 [platforms] enabled 里只有这些会真的开放；
抖音已开放；小红书已开放（真号只读同步和一条真回复核对过）；快手客户端做好了（本机真号只读同步核对过），线上要等扫码号服务器只读同步通过、再写进 enabled 才开放。
小黑盒：在线上自己扫码，第一条真回复由使用者自己点发送）。
"""
from __future__ import annotations

CLIENT_PLATFORMS: frozenset[str] = frozenset({"channels", "douyin", "kuaishou", "xiaohongshu", "bilibili", "heybox"})
