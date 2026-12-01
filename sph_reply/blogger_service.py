"""评论博主的业务：电脑小助手的配对与令牌、派任务、收结果、AI 写稿、超时清理。

- 配对码 8 位、10 分钟有效、只用一次，库里只存 SHA-256；换到的长期令牌是 "sphh_" + 随机串，同样只存哈希。
- 令牌失效：小助手被移除、所属用户被停用或删除。helper_for_token 每次都核对小助手和所属用户的状态，
  所以不需要在用户服务里加钩子。
- 不 import sph_reply.web（避免循环）；对象不存在或不属于调用者时抛 NotYours，由网页层转成 404。
- 读懂视频再评论：有能力的小助手领 material 任务，交回截图、音轨和热评；平台把文件放在 material_dir/<视频id>/，
  后台 tick 转文字、让千问写摘要、存库、删文件；写稿时用上摘要和热评。任何一环失败都退回更少的素材，不卡住写稿。
"""
from __future__ import annotations

import json
import logging
import random
import re
import secrets
import shutil
import tempfile
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable

from . import generator, limiter
from .blogger_store import MAX_MATERIAL_NOTE, BloggerStore
from .db import DatabaseError
from .downloads import version_key
from .service import UNCONFIRMED, ActionError
from .users import token_hash

ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LEN = 8
PAIR_TTL = 600
TOKEN_PREFIX = "sphh_"
MAX_HELPERS = 3
# helpers.exec_kind：wechat_pc＝电脑小助手；server_<平台>＝平台服务器上用使用者自己的号替他读视频、发评论的执行者。
# 每种服务器执行者在这张表里一行：(账号所在平台, 博主主页网址 → 博主 id 的解析函数)。以后加 B站、快手等，在这里加一行即可
# （解析函数要放在表之前定义；解析不了就抛 ActionError）。
SERVER_PLATFORMS: dict[str, tuple[str, Callable[[str], str]]] = {}


def is_server_kind(kind: Any) -> bool:
    return kind in SERVER_PLATFORMS
BAD_DOUYIN_URL = "请填抖音博主的主页网址，形如 https://www.douyin.com/user/…"
SERVER_MATERIAL_MAX = 10           # 服务器执行者每小时最多读几个视频的素材（每个要在页面里待一会儿）
BAD_BILIBILI_URL = "请填B站博主的空间网址，形如 https://space.bilibili.com/数字"
BAD_KUAISHOU_URL = "请填快手博主的主页网址，形如 https://www.kuaishou.com/profile/3x…（分享短链请先在浏览器里打开再复制地址栏）"
BAD_XIAOHONGSHU_URL = "请填小红书博主的主页网址，形如 https://www.xiaohongshu.com/user/profile/5f…（分享短链请先在浏览器里打开再复制地址栏）"
BAD_HEYBOX_URL = "请填小黑盒博主的主页网址，形如 https://www.xiaoheihe.cn/app/user/profile/12345678"
SERVER_LOGIN_HINT = "账号登录已失效：请在账号页重新扫码"
SERVER_CAPTCHA_HINT = "平台弹了验证码：请人工在网页里处理，再恢复这台执行者"
BAD_CODE = "配对码不对或已过期"
REVOKED_REASON = "电脑已移除"

# 限额（每天、每小时、两条间隔）没有上下限，页面只给建议值，设多少用多少。
# 只留逻辑上必需的检查（blogger_web 的 PATCH）：每天、每小时 >= 1，最短间隔 >= 0，最长间隔不比最短短；
# 另有一个只为了存得下数据库 INT 列的技术上限，页面不显示、不提
LIMIT_MAX = 2_000_000_000
SEND_NOW_GAP = 20               # 「立即发送」两条之间的硬下限；这台电脑的最短间隔更小时跟着变小（send_now_gap）
SEND_NOW_POLL = 20              # 有评论排队时，小助手空闲等待不超过这么多秒（点了「立即发送」约 20 秒内被领走）
# 旧版小助手本机有每天条数上限：低于 20261116-h8 最多 50 条（h7 guard.HARD_PER_DAY），20261116-h8 最多 100 条，
# 20261116-h9 起不限（只看平台下发的「每天最多」）。超过就把领到的评论报失败，所以这样的电脑实际每天上限取较小的，
# 免得立即发送连串失败
OLD_HELPER_PER_DAY = 50
H8_PER_DAY = 100
NEW_CAP_HELPER = "20261116-h8"          # 低于它：最多 OLD_HELPER_PER_DAY
REPLY_THRESHOLD = 20                    # 评论数严格大于它才可能回热评
REPLY_SHARE = 0.5                       # 超过门槛的视频里，回复占的比例
REPLY_MIN_CHARS = 4                     # 热评去掉空白、标点、表情后至少这么多个字才回
REPLY_MIN_HELPER = "20261116-h11"       # 回热评要求的小助手最低版本
REPLY_NO_TARGET = "评论多但没读到可回复的热评，改发评论"
REPLY_DECLINE = generator.REPLY_DECLINE
REPLY_DECLINED = "热评不适合接话，改发评论"
REPLY_GONE = "要回复的热评已不在，改发评论"
REPLY_GONE_PREFIX = "要回复的热评不在了"       # 小助手报 failed 的原因以它开头：回复目标已被删，平台退回改写一级评论
REPLY_GONE_REASON = "要回复的热评不在了，改发评论"
REPLY_OLD_HELPER = f"这台电脑的小助手版本太旧，不能回复热评：请更新到 {REPLY_MIN_HELPER} 或以上"
# 每个博主的回复比例（bloggers.reply_share，0–100）：100 ＝只回复别人的评论，不看门槛、绝不发一级评论
REPLY_ALL = 100
REPLY_NO_ONE = "评论区没有可回复的评论，按设置不发一级评论"
REPLY_NO_READ = "没读到评论区，按设置不发一级评论"
REPLY_ALL_OLD_HELPER = f"这台电脑的小助手版本太旧，不能回复评论：请更新到 {REPLY_MIN_HELPER} 或以上"
REPLY_MORE_HELPER = "20261118-h12"       # 不低于它：回复人数超过 10 时会翻页多读评论（打包前改成实际版本号）
REPLY_MORE_HINT = "这台电脑的小助手每个视频最多读到 10 人，更新到 h12 后能读更多"
REPLY_READ_OLD_PEOPLE = 10               # 低于 REPLY_MORE_HELPER 的小助手每个视频最多读到这么多人
# 一个视频回复多人（主行 reply_slot = 0，兄弟行 1…）、换人（设计 5.2 第 2–10 条）
REPLY_SWAP_TRIES = 3                    # AI 说不适合接话时，每行同一轮最多换这么多次人（每次占一次 AI 次数）
REPLY_SIBLING_GONE = "要回复的评论已不在，也没有别人可回"
REPLY_SWAP_OUT = "换了 3 个人都不适合接话，这条不回"
REPLY_FULL = "这个视频已经回够设置的人数"
REPLY_SENT_NO_ONE = "这个视频已经有回复发出，没人可再回，这条不写"
REPLY_HAS_COMMENT = "这个视频已经有一级评论，这条不再写"
REPLY_REPICK = "要回复的评论不在了，换一个人重写"        # 小助手报 REPLY_GONE_PREFIX：回到 pending，重写时换人（设计 5.4）
REPLY_ALL_RESET = "改成只回复别人的评论，重新写"          # 比例从低于 100 改成 100：没发的评论改回 pending（设计 5.5）
REREAD_RESET = "换了新版小助手，重新读视频时这条和别的回复撞了，不发"  # 重读重置时撞唯一键、没改回重写的那一行记跳过的原因
MAYBE_OUT = ("sent", "sending", "failed")      # 已发出或可能已发出的行：占着名额和人
UNSENT = ("pending", "drafted", "flagged", "approved")   # 还没发出的行（改回重写时兄弟行直接删的那几种）
# 「跳过已评论」（每个博主一个开关 bloggers.skip_commented，默认关）：这个微信评论过的视频不再评论，按发的时候
# 记下的微信认（blog_comments.sender_wx / sender_self）。同一台电脑换一个微信照常评论，别的微信评论过的不算
#
SKIP_SAME_WECHAT = "这个微信已经评论过这个视频，跳过"
NO_CAP_HELPER = "20261116-h9"           # 低于它（且不低于 NEW_CAP_HELPER）：最多 H8_PER_DAY；不低于它：不限
REREAD_HELPER = "20261116-h10"          # 不低于它：找得到主页里很早的视频；换上它的电脑做一次「重新读视频再写」
# material_note 含这些说明的 fallback 视频，是「读不到视频、评论只按文案写」（别的原因的 fallback 不算）
BLIND_NOTES = ("主页翻了", "主页第一页都没有这条作品")
READ_FAIL_REASON = "发评论前读取视频信息失败"        # 以它开头的失败评论确定没发出
OLD_HELPER_DAY_HINT = f"这台电脑的小助手是旧版，每天最多 {OLD_HELPER_PER_DAY} 条，换新版小助手后不受这个限制"
H8_DAY_HINT = f"这台电脑的小助手是 h8 版，每天最多 {H8_PER_DAY} 条，换新版小助手后不受这个限制"
MIN_SCAN_MINUTES = 15
MAX_SCAN_MINUTES = 1440                 # 看主页间隔最长一天（防误填 4500）
FOLLOW_HOURS_MAX = 72                   # 新视频跟进期最长多少小时（博主自己设，0＝不跟进）
# 新视频跟进（设计 4.2、4.3）：主行以这几个原因跳过的才复活（原因字符串完全相等，白名单），别的跳过一律不动
FOLLOW_REVIVE = (REPLY_NO_ONE, REPLY_NO_READ, REPLY_SIBLING_GONE)
# 主行以这几个原因跳过的：主行不复活，但有名额时照样补兄弟行；主行以别的原因跳过（使用者手动跳过、跳过已评论等）
# 说明使用者不想管这个视频，整个视频都不跟进（控制器裁决）
FOLLOW_SIBLING_OK = (REPLY_SENT_NO_ONE, REPLY_SWAP_OUT, REPLY_FULL)
FOLLOW_BLIND_GAP = 3600                 # 小助手读不到评论数（报 0）时，同一个视频隔这么多秒才盲读一次
MAX_COMMENT_LEN = 200
MAX_BLOGGERS_PER_HELPER = 20
MAX_SCANS_PER_DAY = 200
# 主页上已有的旧视频评论多少条（每个博主自己设，h8 共同约定 scan-backlog-contract.md）
BACKLOG_DEFAULT = 20
BACKLOG_ALL = -1                # 全部
BACKLOG_MAX = 500               # 自定义数字 1–500
SCAN_PAGE = 15                  # 补够了：只看主页第一页（约 15 条）找新视频
SCAN_ALL = 1000                 # 「全部」时一次最多读这么多条；也是一次扫描上报视频条数的上限
MAX_INSTALL_DIR = 260           # 小助手安装文件夹最多存这么多个字（和 helpers.install_dir 的列宽一致）

ONLINE_SECONDS = 90            # 心跳在这么多秒内算在线
SENDING_TIMEOUT = 600           # sending 超过这么多秒没回报，记成「结果未确认」
PAUSE_SECONDS = 86400           # 风控后暂停 24 小时
OLD_HELPER = "小助手版本太旧，不会报告这一项：请在平台下载新版小助手"
CERT_HINT = "证书还没有信任：请在电脑上双击「准备环境.cmd」，弹窗点「是」"
CERT_OFFLINE_FIRST = "双击「准备环境.cmd」，弹窗点「是」；再双击「启动小助手.cmd」，窗口保持开着"
CERT_OFFLINE_TRUSTED = "双击小助手文件夹里的「启动小助手.cmd」，窗口保持开着"
COMMENT_HINT = "请在视频号里点开一条视频的评论区"
SEARCH_TTL = 300                # 搜索请求在内存里保留 5 分钟
TIMEOUT_REASON = f"{UNCONFIRMED}：小助手 10 分钟没有回报"
RISK = "风控"                    # 报风控的失败评论，原因以「风控：」开头（可能已经发出，重发要人确认）
MAYBE_SENT = (UNCONFIRMED, f"{RISK}：")    # 失败但原因以这些开头的评论可能已经发出：「跳过已评论」当成评论过
AI_BACKOFF = 120                # AI 调用失败后停止写稿这么多秒
OUTCOMES = ("sent", "sent_unverified", "failed", "unknown", "risk")

# 读懂视频再评论（素材）
MATERIAL_STATUSES = ("wait", "busy", "uploaded", "ready", "fallback")
MATERIAL_TIMEOUT = 1200         # busy 超过这么多秒没交回素材就退回（小助手收集最长 840 秒，再给上传留余量）
MATERIAL_MAX_TRIES = 2          # 收集这么多次都超时就放弃（fallback）
MATERIAL_SAVE_BACKOFF = 600     # 写完摘要、存库出错：同一条这么多秒内不再处理（不重复调 AI）
MATERIAL_MAX_FRAMES = 16
MATERIAL_MAX_BYTES = 8 * 1024 * 1024    # 截图加音频的原始字节合计上限
MATERIAL_KINDS = ("video", "images")
USED_ORDER = ("frames", "images", "cover", "music", "audio", "comments")    # material_used 的取值和排列顺序
VISUAL_USED = frozenset({"frames", "images", "cover"})
MAX_SUMMARY = 300
MAX_CAPTION = 1000              # 平台交回的笔记正文（小红书 desc）最多存几个字
CAPTION_PREFIX = "笔记正文："     # 没有摘要时正文当摘要，前面加这个
MAX_HOT = 20
MAX_HOT_CHARS = 100
MAX_MUSIC = 100
MAX_UPLOADED_SCAN = 10000       # 启动清理时最多看这么多条 uploaded
META_FILE = "meta.json"
AUDIO_FILE = "audio.m4a"
TMP_PREFIX = ".tmp-"            # 写到一半的临时目录（写完才改名成 <视频id>）
NO_MATERIAL = "小助手没有交回素材"
NOTHING_UPLOADED = "小助手没有收集到画面和音频"
MATERIAL_LOST = "素材文件不见了（平台重启或被删除），按文案和热评写"
MATERIAL_LATE = "这个素材任务已经结束（超时退回或已经交过），不用再上传"
BLOGGER_GONE = "博主已删除，不再写摘要"
# 视频号页面没连上：刚重启小助手时最常见（小助手启动前就开着的视频号窗口注入不进去），提示里要说关掉重开
PAGE_HINT = "请在电脑微信里点开视频号，保持窗口开着（可以最小化）；小助手启动前就开着的视频号窗口要关掉重开"

# 「处理中」：还没写稿（pending）的评论现在在等什么（pending_stage 照真实流程算，页面照这个 key 显示）。
# 前四个是正常往前走的阶段，页面顶部的进度摘要分别计数；其余是卡在某处，合起来算「暂时停着」
PROGRESS_STAGES = ("read_wait", "read_busy", "ai_look", "writing")
STUCK_STAGES = ("blogger_off", "auto_off", "pc_offline", "pc_paused", "pc_not_ready", "read_off",
                "no_ai", "ai_quota", "ai_retry")
UNVERIFIED_REASON = "已发出，小助手暂时没在评论区读到（评论很多或还在审核时常见，可以到视频下看一眼）"
STAGES = PROGRESS_STAGES + STUCK_STAGES

_log = logging.getLogger("sph_reply.blogger")
_LEVELS = {"error": logging.ERROR, "warn": logging.WARNING, "info": logging.INFO}


def parse_douyin_blogger(url: str) -> str:
    """抖音博主主页网址 → sec_uid（https://www.douyin.com/user/<sec_uid>，可带参数）。
    不是 www.douyin.com／douyin.com 的博主主页（视频页、别的网站、短链）→ ActionError。"""
    from urllib.parse import urlsplit
    parts = urlsplit((url or "").strip())
    segments = [x for x in parts.path.split("/") if x]
    if (parts.scheme not in ("http", "https") or (parts.hostname or "") not in ("www.douyin.com", "douyin.com")
            or len(segments) != 2 or segments[0] != "user" or not re.fullmatch(r"[A-Za-z0-9_\-]{10,200}", segments[1])):
        raise ActionError(BAD_DOUYIN_URL)
    return segments[1]


SERVER_PLATFORMS["server_douyin"] = ("douyin", parse_douyin_blogger)


def parse_bilibili_blogger(url: str) -> str:
    """B站博主空间网址 → mid（https://space.bilibili.com/<数字>，可带 /video 等子路径和参数）。
    视频页、b23.tv 短链、动态页、别的网站 → ActionError。"""
    from urllib.parse import urlsplit
    parts = urlsplit((url or "").strip())
    segments = [x for x in parts.path.split("/") if x]
    if (parts.scheme not in ("http", "https") or (parts.hostname or "") != "space.bilibili.com"
            or not segments or not re.fullmatch(r"[0-9]{1,20}", segments[0]) or int(segments[0]) == 0
            or (len(segments) > 1 and segments[1] == "dynamic")):
        raise ActionError(BAD_BILIBILI_URL)
    return str(int(segments[0]))


SERVER_PLATFORMS["server_bilibili"] = ("bilibili", parse_bilibili_blogger)


def parse_kuaishou_blogger(url: str) -> str:
    """快手博主主页网址 → 主页 id（https://www.kuaishou.com/profile/<id>，live.kuaishou.com 同形状也收，可带参数）。
    作品页、v.kuaishou.com 短链、别的网站 → ActionError。"""
    from urllib.parse import urlsplit
    parts = urlsplit((url or "").strip())
    segments = [x for x in parts.path.split("/") if x]
    if (parts.scheme not in ("http", "https") or (parts.hostname or "") not in ("www.kuaishou.com", "kuaishou.com", "live.kuaishou.com")
            or len(segments) != 2 or segments[0] != "profile" or not re.fullmatch(r"[A-Za-z0-9_\-]{3,64}", segments[1])):
        raise ActionError(BAD_KUAISHOU_URL)
    return segments[1]


SERVER_PLATFORMS["server_kuaishou"] = ("kuaishou", parse_kuaishou_blogger)


def parse_xiaohongshu_blogger(url: str) -> str:
    """小红书博主主页网址 → 24 位十六进制用户 id（https://www.xiaohongshu.com/user/profile/<id>，可带参数）。
    第一阶段只存 id（参数里的 xsec_token 不存，见设计 2026-11-26-xiaohongshu-blogger-design.md 风险 1）。
    笔记页、xhslink 短链、别的网站 → ActionError。"""
    from urllib.parse import urlsplit
    parts = urlsplit((url or "").strip())
    segments = [x for x in parts.path.split("/") if x]
    uid = segments[2].lower() if len(segments) == 3 else ""
    if (parts.scheme not in ("http", "https") or (parts.hostname or "") not in ("www.xiaohongshu.com", "xiaohongshu.com")
            or segments[:2] != ["user", "profile"] or not re.fullmatch(r"[0-9a-f]{24}", uid)):
        raise ActionError(BAD_XIAOHONGSHU_URL)
    return uid


SERVER_PLATFORMS["server_xiaohongshu"] = ("xiaohongshu", parse_xiaohongshu_blogger)


def parse_heybox_blogger(url: str) -> str:
    """小黑盒博主主页网址 → 数字用户 id（规则同 platforms.heybox_blogger.blogger_id_of）；不对 → ActionError。"""
    from .platforms.heybox_blogger import blogger_id_of
    pid = blogger_id_of(url)
    if pid is None:
        raise ActionError(BAD_HEYBOX_URL)
    return pid


SERVER_PLATFORMS["server_heybox"] = ("heybox", parse_heybox_blogger)


class NotYours(Exception):
    """对象不存在，或不属于调用者（网页层统一回 404，不暴露别人的数据存在与否）。"""


class MaterialLate(Exception):
    """素材状态已经不是 busy（超时退回、已经交过、已经结束）：迟到的上传，网页层回 409，不写任何文件。"""


def clean_hot_comments(comments: Any) -> list[dict[str, Any]]:
    """热评只留文字和点赞数（绝不留评论者的用户名、昵称），最多 20 条、每条 100 字；空的、不是字典的跳过。"""
    out: list[dict[str, Any]] = []
    for item in comments if isinstance(comments, list) else []:
        if not isinstance(item, dict):
            continue
        text = " ".join(str(item.get("content") or "").split())[:MAX_HOT_CHARS]
        if not text:
            continue
        likes = item.get("like_count")
        likes = likes if isinstance(likes, int) and not isinstance(likes, bool) else 0
        out.append({"content": text, "like_count": max(0, min(likes, 10 ** 9))})
        if len(out) >= MAX_HOT:
            break
    return out


def _load_hot(text: Any) -> list[dict[str, Any]]:
    """库里存的热评 JSON → 列表（读出来再过一遍 clean_hot_comments）。坏的当没有。"""
    try:
        data = json.loads(text or "[]")
    except (TypeError, ValueError):
        return []
    return clean_hot_comments(data)


def want_reply(comment_count: int, rng, share: int = round(REPLY_SHARE * 100),
               threshold: int = REPLY_THRESHOLD) -> bool:
    """这条写成回复还是一级评论（share 是博主的回复比例 0–100，threshold 是门槛）：
    比例 100 一律回复（不看门槛、不抽签）；比例 0 一律一级评论；其余评论数超过门槛才按比例抽签。"""
    share = int(share)
    if share >= REPLY_ALL:
        return True
    if share <= 0:
        return False
    return int(comment_count or 0) > int(threshold) and rng.random() < share / 100


_EMOJI_CODE = re.compile(r"\[[^\[\]]{1,8}\]")


def _reply_chars(text: Any) -> int:
    """热评里真正的文字数：字母、汉字、数字，不算空白、标点、表情。
    微信表情是方括号文字码（如 [捂脸]），先整个去掉再数。「表情是方括号文字码」是按微信一贯格式推断的，
    探查记录没有逐字核对。"""
    return sum(1 for ch in _EMOJI_CODE.sub("", str(text or "")) if unicodedata.category(ch)[0] in "LN")


def _reply_pool(video_row: dict, self_ids: set[str]) -> list[dict[str, Any]]:
    """视频的回复候选里可回的：不是自己（用户名或昵称在 self_ids 里）发的、文字不少于 4 个字、昵称不空。
    同一昵称只算一个人，留排在前面的那条（候选按点赞从高到低存）。"""
    ids = {i for i in self_ids if i}
    cands: list[dict[str, Any]] = []
    try:
        raw = json.loads(video_row.get("reply_candidates") or "[]")
    except (TypeError, ValueError):
        raw = []
    for item in raw if isinstance(raw, list) else []:
        one = clean_reply_candidates([item])
        if one:
            # 库里的候选现在只存 4 个字段；小助手以后若多报了 username，这里照样用来排除自己
            cands.append({**one[0], "username": str(item.get("username") or "")})
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for c in cands:
        if (_reply_chars(c["content"]) >= REPLY_MIN_CHARS and c["nickname"].strip() and c["nickname"] not in ids
                and c["username"] not in ids and c["nickname"] not in seen):
            seen.add(c["nickname"])
            out.append(c)
    return out


def _is_taken(cand: dict[str, Any], taken: set[str] | frozenset[str]) -> bool:
    return cand["comment_id"] in taken or cand["nickname"] in taken


def _person(cand: dict[str, Any]) -> set[str]:
    """一个回复目标在 taken 里占的两项：评论 ID 和昵称。"""
    return {str(cand["comment_id"]), str(cand["nickname"])}


def choose_reply_targets(video_row: dict, self_ids: set[str], rng, recent_nicknames: set[str], k: int,
                         taken: set[str] | frozenset[str] = frozenset()) -> list[dict]:
    """从视频的回复候选里随机挑至多 k 个可回的人（规则见 _reply_pool）：taken 是这个视频别的行已占用（或本轮拒绝过、
    占不到）的评论 ID 和昵称，不挑；结果昵称互不相同。先挑不在 recent_nicknames（这个博主最近回过的人）里的，
    不够再挑在的。随机只按要挑的个数调 rng.choice。"""
    pool = [c for c in _reply_pool(video_row, self_ids) if not _is_taken(c, taken)]
    out: list[dict[str, Any]] = []
    for group in ([c for c in pool if c["nickname"] not in recent_nicknames],
                  [c for c in pool if c["nickname"] in recent_nicknames]):
        while group and len(out) < k:
            pick = rng.choice(group)
            group.remove(pick)
            out.append(pick)
    return out


def choose_reply_target(video_row: dict, self_ids: set[str], rng,
                        recent_nicknames: set[str] = frozenset()) -> dict | None:
    """挑一个人（choose_reply_targets 的 k = 1）；没有可回的返回 None。"""
    got = choose_reply_targets(video_row, self_ids, rng, recent_nicknames, 1)
    return got[0] if got else None


def _find_candidate(text: Any, comment_id: Any) -> dict[str, Any] | None:
    """视频的回复候选里 comment_id 相同的那条（没有返回 None）。"""
    cid = str(comment_id or "")
    return next((c for c in _load_candidates(text) if cid and c["comment_id"] == cid), None)


MAX_CANDIDATE_BYTES = 60_000            # 存进库的回复候选 JSON（ensure_ascii=False，UTF-8）最多这么多字节
MAX_REPLY_NICKNAME = 60


def clean_reply_candidates(items: Any) -> list[dict[str, Any]]:
    """小助手上报的回复候选：只留 comment_id（非空字符串）、nickname（≤60 字）、content（≤100 字）、
    like_count（非负整数，不是整数当 0）。不是字典、没有 comment_id、没有文字的跳过；多带的字段（用户名等）丢掉。
    按点赞从高到低（同赞保持原顺序）保留，直到存进库的 JSON（和 _hot_json 同样的写法）会超过 MAX_CANDIDATE_BYTES 为止。"""
    cleaned: list[dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        cid = item.get("comment_id")
        if not isinstance(cid, str) or not cid.strip():
            continue
        text = " ".join(str(item.get("content") or "").split())[:MAX_HOT_CHARS]
        if not text:
            continue
        likes = item.get("like_count")
        likes = likes if isinstance(likes, int) and not isinstance(likes, bool) else 0
        cleaned.append({"comment_id": cid.strip()[:128],
                        "nickname": " ".join(str(item.get("nickname") or "").split())[:MAX_REPLY_NICKNAME],
                        "content": text, "like_count": max(0, min(likes, 10 ** 9))})
    cleaned.sort(key=lambda c: -c["like_count"])          # 稳定排序：同赞保持原顺序
    out: list[dict[str, Any]] = []
    size = 2                                              # "[]"
    for c in cleaned:
        size += len(json.dumps(c, ensure_ascii=False).encode("utf-8")) + (2 if out else 0)    # 条之间的 ", "
        if size > MAX_CANDIDATE_BYTES:
            break
        out.append(c)
    return out


def _load_candidates(text: Any) -> list[dict[str, Any]]:
    """库里存的回复候选 JSON → 列表（读出来再过一遍 clean_reply_candidates）。NULL、空、坏的都当 []。"""
    try:
        data = json.loads(text or "[]")
    except (TypeError, ValueError):
        return []
    return clean_reply_candidates(data)


def _hot_json(hot: list[dict[str, Any]]) -> str:
    return json.dumps(hot, ensure_ascii=False)


def _ordered_used(names: Any) -> list[str]:
    """小助手报的 used：只留认得的名字，去重，按固定顺序排。"""
    got = {u for u in names if isinstance(u, str)} if isinstance(names, (list, tuple, set, frozenset)) else set()
    return [u for u in USED_ORDER if u in got]


def _final_used(reported: Any, kind: str, *, summary: bool, transcript: bool, hot: bool, music: bool) -> str:
    """写完摘要后记下的 material_used：AI 真正用上的素材。画面、音轨、背景音乐只经由摘要用上；热评直接给写稿。"""
    said = set(_ordered_used(reported))
    got: set[str] = set()
    if summary:
        got |= (said & VISUAL_USED) or {"images" if kind == "images" else "frames"}
        if music:
            got.add("music")
        if transcript:
            got.add("audio")
    if hot:
        got.add("comments")
    return ",".join(u for u in USED_ORDER if u in got)


def _clean_caption(caption: Any) -> str:
    """平台交回的笔记正文：不是字符串当空，空白折叠，截到 MAX_CAPTION。"""
    return " ".join(caption.split())[:MAX_CAPTION] if isinstance(caption, str) else ""


def _caption_summary(caption: str) -> str:
    return (CAPTION_PREFIX + caption)[:MAX_SUMMARY]


def _brief_error(e: Exception) -> str:
    """AI 出错的简短说法，写进 material_note（页面上看得到）：不带接口地址，详细原因另记事件。"""
    code = getattr(getattr(e, "response", None), "status_code", None)
    if isinstance(code, int):
        return f"接口返回 {code}"
    if "timeout" in type(e).__name__.lower():
        return "超时"
    return type(e).__name__


def _about(ts: int, now: int) -> str:
    """「约 14:05」；不是今天就写「约明天 02:00」「约 1月17日 14:05」。按服务器时区（小助手控制台照原样打印）。"""
    t = time.localtime(int(ts))
    hm = time.strftime("%H:%M", t)
    if t[:3] == time.localtime(now)[:3]:
        return f"约 {hm}"
    if t[:3] == time.localtime(now + 86400)[:3]:
        return f"约明天 {hm}"
    return f"约 {t.tm_mon}月{t.tm_mday}日 {hm}"


def _remove(path: Path) -> None:
    """删目录或文件；不存在就算了。"""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def _newest_first(video: dict[str, Any]) -> float:
    """scan_result 处理顺序的排序键：发布时间新的在前；发布时间不知道（0、缺、写错）的排最前。"""
    try:
        published = int(video.get("published_at") or 0)
    except (TypeError, ValueError):
        published = 0
    return -float(published) if published > 0 else float("-inf")


class BloggerService:
    def __init__(self, store: BloggerStore, cfg: dict[str, Any], *, completer: Callable[[], Any | None],
                 clock: Callable[[], float] = time.time, rng: random.Random | None = None,
                 log: Callable[[str, str], None] = lambda level, msg: None,
                 material_dir: str | Path | None = None,
                 vision: Callable[[], generator.VisionCompleter | None] | None = None,
                 transcriber: Callable[[], generator.Transcriber | None] | None = None):
        """completer、vision、transcriber 都是「取当前那个函数」的无参函数，没配置时返回 None（写法同 completer）。
        material_dir 是素材临时目录；不给（None）就不派素材任务、不写文件（只有网页平台会给）。"""
        self.store = store
        self.cfg = cfg
        self.completer = completer
        self.clock = clock
        self.rng = rng or random.Random()
        self.log = log
        self.material_dir = Path(material_dir) if material_dir else None
        self.captcha_proof: dict[int, dict[str, Any]] = {}     # 执行者 id → 最近一次弹验证的证据（只在内存里）
        self.vision: Callable[[], generator.VisionCompleter | None] = vision or (lambda: None)
        self.transcriber: Callable[[], generator.Transcriber | None] = transcriber or (lambda: None)
        # 每台电脑各自的上限（helpers.ai_per_hour）：这里的 limit 只是缺省，实际每次 take / full 都带电脑的值
        self._ai_quota = limiter.Quota(int(cfg.get("ai_per_hour", 30)), 3600, clock)
        self._searches: dict[str, dict[str, Any]] = {}
        self._search_lock = threading.Lock()
        # 素材：派任务（每小时次数先读后加）、收文件、超时退回、启动清理都在这把锁里做。平台只跑一个程序，
        # 所以同一台小助手并发的轮询不会多派，收文件和超时退回也不会交错
        self._material_lock = threading.Lock()
        self._ai_wait_until = 0         # AI 失败退避到这个时间
        self._ai_down = False           # 这一段 AI 故障已经记过事件
        self._material_retry_at: dict[int, int] = {}   # 摘要存库出错的视频 id → 这个时间之前不再处理（只在后台线程用）

    def _now(self) -> int:
        return int(self.clock())

    def _safe_log(self, level: str, msg: str) -> None:
        """后台任务记事件：self.log 也写库，数据库不可用时它也会抛错，这时退回标准 logging。"""
        try:
            self.log(level, msg)
        except Exception as e:
            try:
                _log.log(_LEVELS.get(level, logging.ERROR), "%s（事件没写进库：%s）", msg, e)
            except Exception:
                pass

    # ---- 配对与令牌 ----

    def start_pairing(self, owner_id: int, name: str) -> dict[str, Any]:
        """新建一台待配对的电脑，返回配对码（只在这里出现一次）。已有 3 台没移除的 → ActionError。"""
        now = self._now()
        self.store.delete_expired_pending(owner_id, now)
        if self.store.count_live_helpers(owner_id) >= MAX_HELPERS:
            raise ActionError(f"最多只能添加 {MAX_HELPERS} 台电脑")
        code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
        expires = now + PAIR_TTL
        hid = self.store.create_helper(owner_id, (name or "").strip()[:60], now, self.cfg,
                                       pair_code_hash=token_hash(code), pair_expires_at=expires)
        return {"helper_id": hid, "code": code, "expires_at": expires}

    def pair(self, code: str, device_name: str, version: str) -> dict[str, Any]:
        """小助手用配对码换长期令牌。码不对、过期、用过 → ActionError（同一句话，不透露是哪种）。"""
        code = (code or "").strip().upper()
        if len(code) != CODE_LEN or not set(code) <= set(ALPHABET):
            raise ActionError(BAD_CODE)
        now = self._now()
        digest = token_hash(code)
        helper = self.store.helper_by_pair_code(digest, now)
        if helper is None:
            raise ActionError(BAD_CODE)
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        changed = self.store.activate_helper(helper["id"], digest, token_hash(token), now,
                                             (version or "")[:32], (device_name or "").strip()[:60])
        if changed != 1:                                    # 被同一个码的另一个请求抢先了
            raise ActionError(BAD_CODE)
        self.log("info", f"电脑 {helper['id']} 配对成功")
        return {"helper_id": helper["id"], "token": token}

    def helper_for_token(self, token: str | None) -> dict[str, Any] | None:
        if not token or not isinstance(token, str):
            return None
        return self.store.helper_by_token(token_hash(token))

    def revoke(self, hid: int) -> None:
        """移除一台电脑：令牌作废，还没被领走的评论退回草稿。"""
        helper = self.store.get_helper(hid)
        if helper is None:
            return
        self.store.update_helper(hid, status="revoked", token_hash=None, pair_code_hash=None, page_ready=0)
        self.captcha_proof.pop(int(hid), None)                  # 移除了：弹验证的截图也不留
        released = self.store.release_approved(hid, REVOKED_REASON)
        self.log("info", f"电脑 {hid} 已移除，{released} 条待发评论退回草稿")

    # ---- 限额（设多少用多少，不再夹到上下限；库里已有的值照原样用） ----

    def _limits(self, helper: dict[str, Any]) -> dict[str, int]:
        """没有静默时段（评论博主全天都可以评论、读视频、看主页）；库里的 quiet_start / quiet_end 不读。
        最长间隔比最短间隔短的旧数据按最短算。"""
        gap_min = max(0, int(helper["gap_min_sec"]))
        return {
            "per_day": max(0, int(helper["per_day"])),
            "per_hour": max(0, int(helper["per_hour"])),
            "gap_min_sec": gap_min,
            "gap_max_sec": max(gap_min, int(helper["gap_max_sec"])),
            "scan_minutes": max(MIN_SCAN_MINUTES, int(self.cfg["scan_minutes"])),
            "comment_max_len": self._clamped_len(),
        }

    def scan_interval(self, blogger: dict[str, Any]) -> int:
        """这个博主多少分钟看一次主页：博主自己设了用自己的，没设（NULL）用平台配置；永远不短于下限。"""
        own = blogger.get("scan_minutes")
        return max(MIN_SCAN_MINUTES, int(own if own else self.cfg["scan_minutes"]))

    def limits(self, helper: dict[str, Any]) -> dict[str, int]:
        """网页展示用：库里的限额（每天上限是设置值，旧版小助手本机的条数上限另在逐条说明里讲），
        另带这台电脑每小时最多 AI 次数、每小时最多读视频。"""
        return {**self._limits(helper), "ai_per_hour": self._ai_limit(helper),
                "material_per_hour": self._material_per_hour(helper)}

    def send_now_gap(self, helper: dict[str, Any]) -> int:
        """「立即发送」两条之间、领评论占位的硬下限：min(20, 这台电脑的最短间隔)，最短间隔设 0 就是 0。"""
        return min(SEND_NOW_GAP, self._limits(helper)["gap_min_sec"])

    @staticmethod
    def _day_cap(helper: dict[str, Any], per_day: int) -> int:
        """这台电脑实际每天最多发几条：小助手本机有自己的每天上限——低于 20261116-h8 最多 50 条、h8 最多 100 条、
        h9 及以上不限（只看设置值），取较小的。版本没报或格式不对（version_key 是 None）也当最旧版：
        多挡几条比让立即发送连串失败好。"""
        have = version_key(helper.get("version"))
        h8, h9 = version_key(NEW_CAP_HELPER), version_key(NO_CAP_HELPER)
        if have is None or (h8 is not None and have < h8):
            return min(per_day, OLD_HELPER_PER_DAY)
        if h9 is not None and have < h9:
            return min(per_day, H8_PER_DAY)
        return per_day

    @staticmethod
    def _helper_can_reply(version: Any) -> bool:
        have, need = version_key(version), version_key(REPLY_MIN_HELPER)
        return have is not None and need is not None and have >= need

    @staticmethod
    def reply_hint(blogger: dict[str, Any], helper_version: Any) -> str:
        """概览里博主的回复提示：负责的电脑版本不够时告诉使用者要更新（页面接在小字后面显示）。
        可能回复（比例 > 0）、人数超过旧版读得到的 10 人、电脑不低于 h11 又低于 REPLY_MORE_HELPER → REPLY_MORE_HINT；
        只回复（比例 100）而电脑低于 h11 → REPLY_ALL_OLD_HELPER；其余为空。"""
        share, people = int(blogger["reply_share"]), int(blogger["reply_people"])
        have, more = version_key(helper_version), version_key(REPLY_MORE_HELPER)
        if (share > 0 and people > REPLY_READ_OLD_PEOPLE and BloggerService._helper_can_reply(helper_version)
                and (have is None or more is None or have < more)):
            return REPLY_MORE_HINT
        if share >= REPLY_ALL and not BloggerService._helper_can_reply(helper_version):
            return REPLY_ALL_OLD_HELPER
        return ""

    @staticmethod
    def _wechat(helper: dict[str, Any]) -> tuple[str, ...]:
        """电脑现在登录的微信：个人微信号、视频号身份（去掉空的）。"""
        return tuple(i for i in (str(helper.get(k) or "").strip() for k in ("wx_username", "self_username")) if i)

    def _already_commented(self, cid: int, object_id: Any, helper: dict[str, Any],
                           video_id: int | None = None) -> str:
        """这台电脑现在登录的微信是不是已经评论过这个视频（派任务领走后用，cid 是这条评论自己）：是就返回跳过的原因，
        不是、或者认不出电脑的微信返回空串。只在博主开了「跳过已评论」时调用。「评论过」包括正在发、结果未确认、
        报风控（都可能已经发出）。video_id 是这条评论所在的视频记录：同一视频记录、同一台电脑下的主行和兄弟行不互相挡，
        别的博主记录下同一个视频、或换电脑前旧电脑发的评论照样挡。"""
        oid = str(object_id or "")
        found = bool(oid) and self.store.video_commented(oid, int(cid), MAYBE_SENT, self._wechat(helper),
                                                         exclude_video_id=video_id,
                                                         exclude_helper_id=int(helper["id"]))
        return SKIP_SAME_WECHAT if found else ""

    def _commented_by(self, rows: list[dict[str, Any]]) -> set[int]:
        """一批还没发的评论（带 object_id 和负责电脑的 wx_username / self_username）里，视频已经被这台电脑现在的微信
        评论过的有哪些（评论 id）。按微信分组，每组一句（最多每 200 个视频一句）查询。同一视频记录、同一台电脑下的主行和兄弟行不互相算：
        别的博主记录下同一个 object_id、或同一视频换电脑前旧电脑发的评论才算命中。"""
        groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        for r in rows:
            ids = self._wechat(r)
            if ids and r["object_id"]:
                groups.setdefault(ids, []).append(r)
        out: set[int] = set()
        for ids, part in groups.items():
            found = self.store.commented_videos([str(r["object_id"]) for r in part], MAYBE_SENT, ids)
            out.update(int(r["id"]) for r in part
                       if found.get(str(r["object_id"]), set()) - {(int(r["video_id"]), int(r["helper_id"]))})
        return out

    def skip_commented_now(self, blogger: dict[str, Any]) -> int:
        """刚打开「跳过已评论」：这个博主还没发出的评论里，视频已经被这个微信评论过的一次标成跳过（不用等写稿、派发时
        才跳）。跳掉的里面有旧视频、旧视频已经补完、而且不是「全部」时，重新补：跳掉的不占「主页上已有的视频」的条数，
        往更早的视频补够（「全部」本来就都入库了，没有更早的可补，不白白深翻一次主页）。返回跳过了几条。"""
        n, old = 0, False
        added_at = int(blogger["added_at"] or 0)
        rows = self.store.unsent_of_blogger(int(blogger["id"]))
        hit = self._commented_by(rows)
        for row in rows:
            if int(row["id"]) in hit and self.store.transition_comment(
                    row["id"], row["status"], "skipped", reason=SKIP_SAME_WECHAT,
                    reply_comment_id="", reply_nickname=""):
                n += 1
                old = old or 0 < int(row["published_at"] or 0) < added_at
        if old and int(blogger["backlog_done"] or 0) and int(blogger["backlog"]) != BACKLOG_ALL:
            self.store.update_blogger(int(blogger["id"]), backlog_done=0, next_scan_at=self._now())
        if n:
            self._safe_log("info", f"博主「{blogger['nickname'] or blogger['finder_username']}」打开了跳过已评论：{n} 条评论没有发（{SKIP_SAME_WECHAT}）")
        return n

    @classmethod
    def _day_hint(cls, helper: dict[str, Any]) -> str:
        """被小助手本机的每天条数上限挡住时的说明（_day_cap 比设置值小的时候用）。"""
        have, h8 = version_key(helper.get("version")), version_key(NEW_CAP_HELPER)
        return OLD_HELPER_DAY_HINT if have is None or (h8 is not None and have < h8) else H8_DAY_HINT

    def comment_max_len(self) -> int:
        return self._clamped_len()

    def _clamped_len(self) -> int:
        return max(1, min(MAX_COMMENT_LEN, int(self.cfg["comment_max_len"])))

    def _fresh(self, helper: dict[str, Any]) -> dict[str, Any]:
        return self.store.get_helper(helper["id"]) or helper

    def _pause(self, helper_id: int, reason: str) -> None:
        self.store.update_helper(helper_id, paused_until=self._now() + PAUSE_SECONDS, pause_reason=reason)
        self.log("warn", f"电脑 {helper_id} 暂停 24 小时：{reason}")

    # ---- 心跳 ----

    @staticmethod
    def _tri(value: Any) -> int:
        """三态：没报（旧小助手）-1，否 0，是 1。"""
        return -1 if value is None else (1 if value else 0)

    def heartbeat(self, helper: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
        # 小助手放在哪个文件夹：有值且变了才写；空值不盖掉旧值（旧小助手不报这个字段）
        install_dir = str(info.get("install_dir") or "").strip()[:MAX_INSTALL_DIR]
        moved = {"install_dir": install_dir} if install_dir and install_dir != helper.get("install_dir") else {}
        self.store.update_helper(
            helper["id"], **moved, wx_nickname=str(info.get("wx_nickname") or "")[:60],
            wx_username=str(info.get("wx_username") or "")[:100], version=str(info.get("version") or "")[:32],
            page_ready=1 if info.get("page_ready") else 0,
            wechat_running=1 if info.get("wechat_running") else 0,
            wechat_version=str(info.get("wechat_version") or "")[:40],
            self_username=str(info.get("self_username") or "")[:191],
            cert_trusted=self._tri(info.get("cert_trusted")), comment_ready=self._tri(info.get("comment_ready")),
            last_seen_at=self._now())
        row = self._fresh(helper)
        return {"limits": self._limits(row), "paused_until": int(row["paused_until"]),
                "pause_reason": row["pause_reason"], "readiness": self.readiness(row)}

    # ---- 自动评论总开关与就绪检查 ----

    def readiness(self, helper: dict[str, Any], *, online: bool | None = None,
                  bloggers: bool | None = None) -> dict[str, Any]:
        """八项就绪检查。online 为 True 时「小助手在线」直接算通过（next_task 里，请求本身就证明在线）；
        不给就按 90 秒内有心跳来判断。cert / comment 为 -1 表示旧小助手没报过，一律不算通过。
        bloggers 是「至少有一个启用的博主」：调用方已经知道时传进来，不用再查库（算处理中阶段时逐条用）。"""
        now = self._now()
        if online is None:
            online = now - int(helper["last_seen_at"]) <= ONLINE_SECONDS
        if bloggers is None:
            bloggers = self.store.count_enabled_bloggers(helper["id"]) > 0
        if is_server_kind(helper.get("exec_kind")):
            return self._server_readiness(helper, bool(online), bool(bloggers))
        version = str(helper["wechat_version"] or "")
        cert, comment = int(helper["cert_trusted"]), int(helper["comment_ready"])
        checks = (
            ("online", bool(online), "小助手在线", "请在电脑上运行小助手"),
            ("cert", cert == 1, "证书已信任", OLD_HELPER if cert < 0 and online else CERT_HINT),
            ("wechat", bool(helper["wechat_running"]), "电脑微信在运行", "请打开电脑微信并登录"),
            ("version", version.startswith("4.1."), "微信版本是 4.1.x",
             f"当前是 {version or '未知'}，4.2 起视频号改成本地小程序，注入不进去，请装 4.1 并关闭自动更新"),
            ("page", bool(helper["page_ready"]), "视频号页面已打开", PAGE_HINT),
            ("identity", bool(str(helper["self_username"] or "").strip()), "已识别视频号身份",
             "打开视频号页面后稍等几秒；还不行就关掉视频号窗口重新打开"),
            ("comment", comment == 1, "评论区已打开", OLD_HELPER if comment < 0 and online else COMMENT_HINT),
            ("bloggers", bool(bloggers), "至少有一个启用的博主", "请先添加博主"),
        )
        steps = [{"key": k, "ok": ok, "label": label, "hint": "" if ok else hint} for k, ok, label, hint in checks]
        return {"auto_enabled": bool(helper["auto_enabled"]), "ready": all(s["ok"] for s in steps), "steps": steps}

    def _server_readiness(self, helper: dict[str, Any], online: bool, bloggers: bool) -> dict[str, Any]:
        """平台服务器上的账号执行者的就绪检查：执行者在运行、登录有效、浏览器可用、没被验证码拦住、至少有一个启用的博主。
        状态由执行者线程用 set_server_state 写进 cert_trusted（登录）、wechat_running（浏览器）、comment_ready（没被验证码拦住）：
        **只有明确失败（0）才算没通过**——还没检查过（-1）算通过，不然新执行者永远领不到第一个任务。
        暂停另有 paused_until；恢复接口把这几项清回「没检查过」。"""
        login, browser, captcha = int(helper["cert_trusted"]), bool(helper["wechat_running"]), int(helper["comment_ready"])
        checks = (
            ("online", online, "服务器执行者在运行", "平台里的执行者没有在运行：请联系管理员看一下平台日志"),
            ("login", login != 0, "账号登录有效", SERVER_LOGIN_HINT),
            ("browser", browser, "浏览器可用", "服务器上的浏览器打不开：请联系管理员看一下平台日志"),
            ("captcha", captcha != 0, "没有被验证码拦住", SERVER_CAPTCHA_HINT),
            ("bloggers", bloggers, "至少有一个启用的博主", "请先添加博主"),
        )
        steps = [{"key": k, "ok": ok, "label": label, "hint": "" if ok else hint} for k, ok, label, hint in checks]
        return {"auto_enabled": bool(helper["auto_enabled"]), "ready": all(s["ok"] for s in steps), "steps": steps}

    def reset_server_state(self, helper_id: int) -> None:
        """恢复一台服务器执行者：清暂停，登录和验证码状态回到「没检查过」（-1），执行者线程下次重新检查。
        上一次弹验证的截图也清掉（再弹会留新的）。"""
        self.store.update_helper(helper_id, paused_until=0, pause_reason="", cert_trusted=-1, comment_ready=-1)
        self.captcha_proof.pop(int(helper_id), None)

    def keep_captcha_proof(self, helper_id: int, evidence: Any) -> None:
        """弹验证时留证据：记一条事件（命中了哪一项、停在哪个页面，不含任何内容），截图放内存给网页看。"""
        ev = evidence if isinstance(evidence, dict) else {}
        hit, where, shot = str(ev.get("hit") or "没记下"), str(ev.get("where") or "没记下"), ev.get("shot") or b""
        url = ev.get("url") if isinstance(ev.get("url"), str) else ""      # 完整网址只在内存（重开页面用）
        self.captcha_proof[int(helper_id)] = {"at": self._now(), "hit": hit, "where": where,
                                              "shot": shot if isinstance(shot, bytes) else b"", "url": url}
        self._safe_log("warn", f"执行者 {int(helper_id)} 弹了验证：命中「{hit}」；页面 {where}；"
                               + ("截图已留，可在评论博主页面查看" if shot else "没截到图"))

    def captcha_proof_view(self, helper_id: int) -> dict[str, Any] | None:
        """网页总览用：最近一次弹验证的时间、命中项、页面、有没有截图（不含截图本身）。"""
        p = self.captcha_proof.get(int(helper_id))
        return None if p is None else {"at": p["at"], "hit": p["hit"], "where": p["where"], "shot": bool(p["shot"])}

    def set_server_state(self, helper_id: int, *, login: bool | None = None, captcha: bool | None = None,
                         browser: bool | None = None) -> None:
        """执行者线程报告状态：login＝抖音号登录有效；captcha＝True 是没被验证码拦住，False 是弹了验证码；
        browser＝浏览器可用。没给的不动。"""
        fields: dict[str, Any] = {}
        if login is not None:
            fields["cert_trusted"] = 1 if login else 0
        if captcha is not None:
            fields["comment_ready"] = 1 if captcha else 0
        if browser is not None:
            fields["wechat_running"] = 1 if browser else 0
        if fields:
            self.store.update_helper(helper_id, **fields)

    # ---- 开通自动评论步骤条 ----

    STEP_LABELS = (("download", "下载小助手"), ("pair", "添加电脑并配对"), ("cert", "准备环境（信任证书）"),
                   ("start", "启动小助手"), ("wechat", "电脑微信 4.1.x"), ("page", "打开视频号和评论区"),
                   ("bloggers", "添加博主"), ("auto", "打开自动评论"))

    def _steps_for(self, helper: dict[str, Any] | None) -> list[dict[str, str]]:
        """一台电脑（或没有电脑）的 8 个步骤：[{key, state(ok/fail/todo), label, hint}]。"""
        st: dict[str, tuple[str, str]] = {}
        why: dict[str, str] = {}             # 机器可读的原因，前端不靠解析提示文字
        if helper is None:
            st["download"] = ("todo", "下载解压后，点「添加电脑」拿配对码，在小助手里双击「配对.cmd」填进去")
            st["pair"] = ("todo", "下载后，在这里添加电脑，把配对码填进小助手")
        else:
            st["download"] = ("ok", "")
            st["pair"] = ("ok", "")
            online = (helper["status"] == "active"
                      and self._now() - int(helper["last_seen_at"]) <= ONLINE_SECONDS)
            if not online:
                st["start"] = ("todo", "请在电脑上运行小助手")
                st["cert"] = ("todo", CERT_OFFLINE_TRUSTED if int(helper["cert_trusted"]) == 1 else CERT_OFFLINE_FIRST)
                for k in ("wechat", "page"):
                    st[k] = ("todo", "先启动小助手")
            else:
                st["start"] = ("ok", "")
                cert, comment = int(helper["cert_trusted"]), int(helper["comment_ready"])
                st["cert"] = ("ok", "") if cert == 1 else ("fail", OLD_HELPER if cert < 0 else CERT_HINT)
                if cert < 0:
                    why["cert"] = "old_helper"
                version = str(helper["wechat_version"] or "")
                if not helper["wechat_running"]:
                    st["wechat"] = ("fail", "请打开电脑微信并登录")
                    why["wechat"] = "not_running"
                elif not version.startswith("4.1."):
                    st["wechat"] = ("fail", f"当前是 {version or '未知'}，请装 4.1.x 并关闭自动更新")
                    why["wechat"] = "wrong_version"
                else:
                    st["wechat"] = ("ok", "")
                if not helper["page_ready"]:
                    st["page"] = ("fail", PAGE_HINT)
                elif not str(helper["self_username"] or "").strip():
                    st["page"] = ("fail", "已打开视频号，请稍等几秒识别身份；还不行就关掉视频号窗口重新打开")
                elif comment < 0:
                    st["page"] = ("fail", OLD_HELPER)
                    why["page"] = "old_helper"
                elif comment == 0:
                    st["page"] = ("fail", COMMENT_HINT)
                else:
                    st["page"] = ("ok", "")
            if self.store.count_enabled_bloggers(helper["id"]) > 0:
                st["bloggers"] = ("ok", "")
            else:
                st["bloggers"] = ("todo", "请先添加要评论的博主")
            st["auto"] = ("ok", "") if helper["auto_enabled"] else ("todo", "打开自动评论总开关")
        default = ("todo", "先添加电脑并启动小助手")
        out = []
        for k, label in self.STEP_LABELS:
            state, hint = st.get(k, default)
            out.append({"key": k, "state": state, "label": label, "hint": "" if state == "ok" else hint,
                        "reason": why.get(k, "")})
        return out

    def onboarding(self, owner_id: int, latest_helper: str | None) -> dict[str, Any]:
        """owner_id 自己的开通进度。多台电脑时挑一台：先在线的，再通过项最多的，再最近有心跳的。"""
        best, best_steps, best_rank = None, None, None
        for h in self.store.list_helpers(owner_id):
            if h["status"] != "active" or is_server_kind(h.get("exec_kind")):
                continue
            steps = self._steps_for(h)
            online = self._now() - int(h["last_seen_at"]) <= ONLINE_SECONDS
            rank = (online, sum(x["state"] == "ok" for x in steps), int(h["last_seen_at"]))
            if best_rank is None or rank > best_rank:
                best, best_steps, best_rank = h, steps, rank
        steps = best_steps if best is not None else self._steps_for(None)
        done = sum(x["state"] == "ok" for x in steps)
        current = next((x["key"] for x in steps if x["state"] != "ok"), None)
        update = None
        if best is not None:
            have, want = version_key(best["version"]), version_key(latest_helper)
            if have is not None and want is not None and have < want:
                update = {"current": best["version"], "latest": latest_helper}
        return {"helper_id": int(best["id"]) if best is not None else None,
                "helper_name": best["name"] if best is not None else "", "done": done, "total": len(steps),
                "all_done": done == len(steps), "current": current, "steps": steps, "update": update}

    def set_auto(self, owner_id: int, helper_id: int, enabled: bool) -> dict[str, Any]:
        helper = self.store.get_helper(helper_id)
        if helper is None or helper["owner_id"] != owner_id or helper["status"] != "active":
            raise NotYours()
        self.store.update_helper(helper_id, auto_enabled=1 if enabled else 0)
        self.log("info", f"电脑 {helper_id} 自动评论已{'开启' if enabled else '关闭'}")
        return self.readiness(self.store.get_helper(helper_id) or helper)

    def retry_all_failed(self, owner_id: int | None, dry_run: bool = False, platform: str | None = None) -> dict[str, int]:
        """评论队列「失败与未确认」的全部重发（规则见 store.retry_all_failed）：结果未确认、风控的要逐条确认；
        读不到视频、电脑还没换上 REREAD_HELPER 的不重发（换新版后会自动重新读视频再写）。"""
        want = version_key(REREAD_HELPER)

        def reread_ok(version: Any) -> bool:                    # 版本空、格式不对算低于
            have = version_key(version)
            return have is not None and want is not None and have >= want

        hit: list[int] = []
        got = self.store.retry_all_failed(owner_id, (UNCONFIRMED, f"{RISK}："), READ_FAIL_REASON, reread_ok, dry_run,
                                          rewrite_reason=REPLY_ALL_RESET, on_skip=lambda cid, e: hit.append(cid),
                                          platform=platform)
        self._log_rewrite_skips(hit)
        return got

    def retry_rewrite(self, cid: int) -> str | None:
        """单条重发：比例 100（只回复）博主的失败一级评论改回重写（store.rewrite_failed_comment，原因 REPLY_ALL_RESET）。
        返回 'rewritten' / 'skipped'（撞唯一键记成跳过）/ None（不是这种评论，调用方照旧改成 approved）。"""
        hit: list[int] = []
        got = self.store.rewrite_failed_comment(cid, REPLY_ALL_RESET, on_skip=lambda i, e: hit.append(i))
        if got == "rewritten":
            self._safe_log("info", f"评论 {cid} 重发：博主只回复别人的评论，改成重新写回复")
        self._log_rewrite_skips(hit)
        return got

    def _log_rewrite_skips(self, hit: list[int]) -> None:
        if hit:
            self._safe_log("warn", f"重发时 {len(hit)} 条只回复博主的一级评论改回重写撞了唯一键，记成跳过"
                                   f"（评论 {self._ids(hit)}）")

    def _reread_blind(self, helper: dict[str, Any]) -> dict[str, Any]:
        """这台电脑第一次报 REREAD_HELPER 及以上版本时做一次（之后 reread_done = 1 不再做）：之前读不到视频、
        只按文案写的评论，重新读视频再写。旧版本（含版本没报、格式不对）不做。先重置再记标记：中途出错下次轮询接着做
        （重置只改还符合条件的行，重复做不会出事）。"""
        if int(helper.get("reread_done") or 0):
            return helper
        have, want = version_key(helper.get("version")), version_key(REREAD_HELPER)
        if have is None or want is None or have < want:
            return helper
        hit: list[int] = []
        n = self.store.reset_blind_comments(helper["id"], BLIND_NOTES, READ_FAIL_REASON, self._now(),
                                             self._material_per_hour(helper), skip_reason=REREAD_RESET,
                                             on_skip=lambda cid, e: hit.append(cid))
        self.store.update_helper(helper["id"], reread_done=1)
        if n:
            self.log("info", f"电脑 {helper['id']} 换了新版小助手：{n} 条之前读不到视频、只按文案写的评论，重新读视频再写")
        if hit:
            self._safe_log("warn", f"电脑 {helper['id']} 重新读视频再写时 {len(hit)} 条评论撞了唯一键，记成跳过（评论 {self._ids(hit)}）")
        return {**helper, "reread_done": 1}

    @staticmethod
    def _ids(ids: list[int], most: int = 10) -> str:
        """事件里列评论 id：最多列 most 个，多的写「等 N 条」。"""
        shown = "、".join(str(i) for i in ids[:most])
        return shown + (f" 等 {len(ids)} 条" if len(ids) > most else "")

    def apply_share_all(self, blogger: dict[str, Any]) -> int:
        """比例从低于 100 改成 100（设计 5.5，blogger 是改过之后的博主行）：这个博主还没发出的评论改回重写
        （store.reset_unsent_of_blogger，原因 REPLY_ALL_RESET）。这些视频里已存回复候选比「每个视频回复几个人」少的，
        先把视频素材重置成 wait 重新读（先重置素材再改评论：反过来后台写稿可能在两步之间按旧候选写掉）；
        正在读（busy / uploaded）的不打断，读视频没开、博主那台电脑不收集素材或每小时读 0 个时不重读（读不了，
        清掉候选只会全部跳过）。记一条事件，返回改回 pending 的条数。"""
        bid = int(blogger["id"])
        name = blogger["nickname"] or blogger["finder_username"]
        helper = self.store.get_helper(int(blogger["helper_id"])) if blogger.get("helper_id") else None
        per_hour = self._material_per_hour(helper)
        reread = 0
        if self._reading() and helper is not None and int(helper.get("material_cap") or 0) and per_hour > 0:
            people = int(blogger["reply_people"])
            short = [int(v["id"]) for v in self.store.unsent_main_videos(bid)
                     if v["material_status"] not in ("busy", "uploaded")
                     and len(_load_candidates(v["reply_candidates"])) < people]
            reread = self.store.restagger_materials(short, self._now(), per_hour)
        hit: list[int] = []
        n = len(self.store.reset_unsent_of_blogger(bid, REPLY_ALL_RESET, on_skip=lambda cid, e: hit.append(cid)))
        if n or reread:
            self._safe_log("info", f"博主「{name}」改成只回复别人的评论：{n} 条还没发的评论重新写"
                                   + (f"，{reread} 个视频重新读评论区" if reread else ""))
        if hit:
            self._safe_log("warn", f"博主「{name}」改成只回复别人的评论时 {len(hit)} 条评论撞了唯一键，记成跳过"
                                   f"（评论 {self._ids(hit)}）")
        return n

    # ---- 派任务 ----

    @staticmethod
    def _idle(wait: float, why: str) -> dict[str, Any]:
        return {"kind": "idle", "wait": int(min(300, max(15, wait))), "why": why}

    def next_task(self, helper: dict[str, Any], caps: frozenset[str] = frozenset()) -> dict[str, Any]:
        """caps 是小助手声明的能力（旧小助手不声明）。声明了 material 的记下 material_cap = 1，没声明的记 0
        （只在变化时写库）：写稿等不等素材看的就是这一项。"""
        now = self._now()
        self.store.expire_sending(now, SENDING_TIMEOUT, TIMEOUT_REASON, helper["id"])
        can_material = "material" in caps       # 电脑小助手声明的能力；服务器执行者的客户端有 collect_material 时执行者替它声明
        if int(helper.get("material_cap") or 0) != int(can_material):
            self.store.set_material_cap(helper["id"], can_material)
        helper = self._fresh(helper)
        hid = helper["id"]
        helper = self._reread_blind(helper)
        if int(helper["paused_until"]) > now:
            return self._idle(int(helper["paused_until"]) - now, f"已暂停：{helper['pause_reason'] or '暂停中'}")

        # 使用者主动发起的搜索：不看总开关，但要视频号页面开着
        if not is_server_kind(helper.get("exec_kind")) and self._has_search(hid):
            if not helper["page_ready"]:
                return self._idle(30, "请在电脑微信里打开视频号（小助手启动前就开着的视频号窗口要关掉重开）")
            search = self._take_search(hid)
            if search is not None:
                return search
        if not helper["auto_enabled"]:
            return self._idle(60, "自动评论未开启")
        ready = self.readiness(helper, online=True)
        if not ready["ready"]:
            # 空闲原因会原样打印在小助手控制台：说这一步要怎么做，而不是「××未就绪」（看不懂）
            first = next(s for s in ready["steps"] if not s["ok"])
            return self._idle(30, f"还差一步：{first['hint']}" if first["hint"] else f"{first['label']}：还没好")

        limits = self._limits(helper)
        day_set = limits["per_day"]
        limits["per_day"] = self._day_cap(helper, day_set)              # 旧版小助手本机每天最多 50 / 100 条
        day_full = self._day_hint(helper) if limits["per_day"] < day_set else f"已达每日上限 {limits['per_day']} 条"
        blocked = ""
        wait_until = 0                                      # 只差间隔时：下一条最早什么时候发
        floor = self.send_now_gap(helper)                              # 立即发送、领评论占位的硬下限（只在 send_now_gap 里算）
        # 电脑的小助手不能回热评（版本低于 REPLY_MIN_HELPER）：回复不派，原地排队，原因在排队分页（send_block）
        # 同一视频回复间隔没到的回复也不取（设计 5.3，在 SQL 里过滤），排在后面的别的评论照常领
        can_reply = self._helper_can_reply(helper.get("version"))
        candidates = self.store.approved_for_helper(hid, allow_reply=can_reply, now=now)
        urgent = bool(candidates) and int(candidates[0]["send_now_at"] or 0) > 0     # 「立即发送」的排在最前
        if candidates:
            sent = self.store.sent_times(hid, now - 86400, UNCONFIRMED)
            prev = int(helper["next_comment_at"])
            if urgent:
                # 立即发送：不等间隔、不看每小时上限；每天上限照旧，离上一条至少 floor 秒（硬下限 min(20, 最短间隔)）
                ok, why = True, ""
                if sum(1 for t in sent if now - t < 86400) >= limits["per_day"]:
                    ok, why = False, day_full
                elif now - max(sent, default=0) < floor:
                    ok, wait_until = False, max(sent) + floor
                pool = [c for c in candidates if int(c["send_now_at"] or 0) > 0]   # 只领要求了立即发送的
            else:
                ok, why = limiter.check(now, sent, limits)
                if why.startswith("已达每日上限"):
                    why = day_full
                if ok and now < prev:
                    ok, wait_until = False, prev
                pool = candidates
            last = int(helper.get("last_claim_at") or 0)
            # 下限为 0（最短间隔设 0）时，同一秒的并发轮询可能多领一条；小助手是串行轮询（领一条、报结果、再来领），
            # 现实中不会（Minor-2）
            if ok and not self.store.take_claim_slot(hid, now, floor):
                # 先占住这台电脑的「上次领取时间」：离上次领取至少 floor 秒写在同一句条件更新里，并发的轮询（哪怕在不同进程）
                # 只有一个占得到，两次交错的轮询绕不过立即发送的硬下限（MB-1）
                ok = False
                wait_until = max(now + 1, int(self._fresh(helper).get("last_claim_at") or 0) + floor)
            if ok:
                gap = int(self.rng.uniform(limits["gap_min_sec"], limits["gap_max_sec"]))
                if urgent:
                    # 发完这条，普通排队的照样隔一个间隔再发；不提前原来的时间。+1 保证值有变化，条件更新认得出是我改的
                    reserved = max(now + gap, prev + 1)
                    took = self.store.swap_gap(hid, prev, reserved)
                else:
                    reserved = now + gap
                    took = self.store.reserve_gap(hid, now, reserved)
                if not took:                                # 同一台电脑的另一个轮询抢先占住了
                    self.store.free_claim_slot(hid, now, last)
                    ok = False
                    wait_until = now + floor if urgent else int(self._fresh(helper)["next_comment_at"])
                else:
                    for c in pool:
                        if self.store.claim_comment(c["id"], hid, now, helper.get("wx_username") or "",
                                                    helper.get("self_username") or ""):
                            # 领走之后再查一次：写稿到现在，别的号可能刚发了这个视频。领走后查，两台电脑同时领到
                            # 同一个视频时彼此都看得见对方「正在发」，宁可两条都跳过也不重复
                            skip = self._already_commented(c["id"], c["object_id"], helper, c["video_id"]) if c["skip_commented"] else ""
                            if skip:                # 已批准（可能还点过立即发送）的评论不声不响消失不好：记一条事件
                                self.store.transition_comment(c["id"], "sending", "skipped", reason=skip,
                                                              reply_comment_id="", reply_nickname="")
                                self._safe_log("info", f"评论 {c['id']} 没有发：{skip}")
                                continue
                            task = {"kind": "comment", "comment_id": c["id"], "content": c["content"],
                                    "video": {"object_id": c["object_id"], "nonce_id": c["nonce_id"],
                                              "published_at": int(c["published_at"] or 0)},
                                    "blogger": {"username": c["finder_username"], "nickname": c["nickname"]}}
                            if c["kind"] == "reply":        # 回热评：多带目标评论编号和昵称，小助手发楼中楼回复
                                task["reply"] = {"comment_id": c["reply_comment_id"], "nickname": c["reply_nickname"]}
                            return task
                    self.store.release_gap(hid, reserved, prev)        # 被抢光了：不白白推迟
                    self.store.free_claim_slot(hid, now, last)
            if not ok:
                queued = self.store.count_approved(hid)
                blocked = f"有 {queued} 条评论排队，" + (f"下一条{_about(wait_until, now)} 发" if wait_until else why)
                if urgent and wait_until:
                    # 立即发送只差那几秒：不派看主页、读视频（它们要占小助手几十秒），到点就来领
                    return self._idle(wait_until - now, blocked)

        # 看博主主页、读视频素材全天都可以（取消了静默时段）；暂停、环境未就绪时前面已经返回
        scan_blocked = ""
        material, material_why = self._material_task(helper, now) if can_material else (None, "")
        if material is not None:                            # 收集素材：在领评论之后、扫描之前
            return material
        today = int(time.strftime("%Y%m%d", time.localtime(now)))
        scans = int(helper["scans_today"]) if int(helper["scan_day"]) == today else 0
        if scans >= MAX_SCANS_PER_DAY:
            scan_blocked = f"今天看主页已达 {MAX_SCANS_PER_DAY} 次"
        else:
            due = self.store.due_bloggers(hid, now, 1)
            if due:
                b = due[0]
                nxt = now + self.scan_interval(b) * 60 + int(self.rng.uniform(0, 600))   # 只向后抖，不会短于下限
                self.store.update_blogger(b["id"], next_scan_at=nxt)
                self.store.update_helper(hid, scan_day=today, scans_today=scans + 1)
                return {"kind": "scan", "blogger_id": b["id"], "username": b["finder_username"],
                        "max_videos": self.scan_size(b, self._skipped_old(b))}

        nxt_scan = self.store.next_scan_time(hid)
        upcoming = [] if nxt_scan is None else [nxt_scan - now]
        if candidates:
            upcoming.append(int(helper["next_comment_at"]) - now)
            upcoming.append(SEND_NOW_POLL)                  # 有评论排队：随时可能有人点「立即发送」
        elif self.store.approved_for_helper(hid, 1, allow_reply=can_reply):
            upcoming.append(SEND_NOW_POLL)                  # 只剩同一视频回复间隔没到的回复：也可能有人点「立即发送」
        why = blocked or material_why or scan_blocked
        if not why:                                         # 什么都不用做：说下次什么时候再看主页
            # 这台电脑真会读视频（新版小助手、平台开着读视频、每小时上限不是 0）才说「视频都读完了」（M-13）
            reads = can_material and self._reading() and self._material_per_hour(helper) > 0
            why = (("视频都读完了，" if reads else "") + f"下次看博主主页{_about(nxt_scan, now)}"
                   if nxt_scan is not None and nxt_scan > now else "暂时没有任务")
        return self._idle(min(upcoming) if upcoming else 60, why)

    # ---- 扫描结果 ----

    @staticmethod
    def scan_size(blogger: dict[str, Any], skipped_old: int = 0) -> int:
        """派扫描任务时让小助手最多读几条（max_videos）：旧视频补够了只看第一页（15 条）找新视频；
        还没补够读 backlog + 15 条，再加上「跳过已评论」跳掉的旧视频数（它们不占 backlog 条数，却仍在主页顶上占着位置，
        不多读就永远补不到更早的； 重要 1），最多 1000 条；「全部」读 1000 条。旧小助手不认识这一项，照旧只读第一页。"""
        if int(blogger["backlog_done"] or 0):
            return SCAN_PAGE
        backlog = int(blogger["backlog"])
        return SCAN_ALL if backlog == BACKLOG_ALL else min(SCAN_ALL, backlog + max(0, int(skipped_old)) + SCAN_PAGE)

    def _skipped_old(self, blogger: dict[str, Any]) -> int:
        """还在补旧视频（不是「全部」）的博主，「跳过已评论」跳掉了几条旧视频；补完了、或「全部」不用查。"""
        if int(blogger["backlog_done"] or 0) or int(blogger["backlog"]) == BACKLOG_ALL:
            return 0
        return self.store.count_skipped_old(int(blogger["id"]), int(blogger["added_at"] or 0), SKIP_SAME_WECHAT)

    def scan_result(self, helper: dict[str, Any], blogger_id: int, *, ok: bool, videos: list[dict[str, Any]],
                    error: str = "", risk: bool = False, reached_end: bool | None = None) -> dict[str, int]:
        """小助手看完博主主页。视频按主页顺序上报（置顶的排最前），这里按发布时间从新到旧处理：
        添加博主之后发的视频一律入库并排队写稿；之前发的（旧视频）只在这个博主已入库的旧视频不到 backlog 条
        （或 backlog 是全部）时才入库并排队，否则跳过、不入库（以后调大 backlog 还能补上），所以补的是最近的那些。
        补够了、或小助手报告主页翻到底了（reached_end），就记下 backlog_done = 1。
        还在补（派出去的 max_videos > 15）、上报 ok、reached_end 是 false，而这次读到的旧视频全是以前已经入库的
        （一条旧视频都没新入库），也记 backlog_done = 1（控制器裁决）：小助手一次最多翻 70 页 / 120 秒（约 900 条），
        视频极多的博主选「全部」时永远翻不到底，不这样就每轮都深翻 60 页。
        reached_end 是 None 表示旧小助手没报这一项：这时只按「补够 backlog」记，上面两种都不算。
        「派出去的是补旧视频的扫描」用 backlog_done 还是 0、而且 next_scan_at 还在以后来认：派扫描时 next_scan_at
        推到几十分钟后，使用者改 backlog 时改回现在；改设置之前派出的扫描晚到了，不能拿它把新设置记成补完。
        发布时间不知道（0）的当新视频：宁可多评一条，也不能把新视频当成旧视频永远跳过。"""
        blogger = self.store.get_blogger(blogger_id)
        if blogger is None or blogger["helper_id"] != helper["id"]:
            raise NotYours()
        now = self._now()
        out = {"new_videos": 0, "queued": 0}
        if risk:
            self._pause(helper["id"], "微信提示操作频繁或受限，已暂停 24 小时")
            self.store.update_blogger(blogger_id, last_scan_at=now, last_error=(error or "触发风控")[:200])
            return out
        if not ok:
            self.store.update_blogger(blogger_id, last_scan_at=now, last_error=(error or "查看主页失败")[:200])
            return out
        self.store.update_blogger(blogger_id, last_scan_at=now, last_error="")
        added_at = int(blogger["added_at"] or 0)
        backlog = int(blogger["backlog"])
        known = self.store.known_video_rows(blogger_id, [str(v.get("object_id") or "") for v in videos])
        seen = set(known)
        try:
            self._follow_known(helper, blogger, known, videos, now)
        except Exception as e:                          # 跟进出错不能拖垮这次看主页：新视频照常入库
            self._safe_log("warn", f"博主 {blogger_id} 新视频跟进出错，这次跳过：{e}")
        old = self.store.count_old_videos(blogger_id, added_at, not_reason=SKIP_SAME_WECHAT)    # 跳过已评论跳掉的不算
        took_old = 0                                    # 这次补进来几条旧视频（跳过已评论跳掉的也算：翻到了新的旧视频）
        skipped = 0
        # 开了「跳过已评论」：这次报上来的新视频里，这个微信评论过哪些（一句查询，不按条查库）
        done = (self.store.commented_objects([str(v.get("object_id") or "") for v in videos
                                              if str(v.get("object_id") or "") not in seen], MAYBE_SENT,
                                             self._wechat(helper))
                if int(blogger.get("skip_commented") or 0) else set())
        # 按发布时间从新到旧处理：主页上置顶的视频排在最前面，往往是很早发的；
        # 照主页顺序挑旧视频的话，「主页上已有的视频」填 1 会挑中置顶那条而不是最新那条。发布时间不知道的排最前（当新视频）
        for v in sorted(videos, key=_newest_first):
            object_id = str(v.get("object_id") or "")
            if not object_id or object_id in seen:
                continue
            seen.add(object_id)                         # 同一次上报里重复的只算一次
            published = int(v.get("published_at") or 0)
            is_old = 0 < published < added_at
            if is_old and backlog != BACKLOG_ALL and old >= backlog:
                continue                                # 旧视频已经补够：不入库
            try:
                vid = self.store.add_video(blogger_id, object_id, now, str(v.get("nonce_id") or ""),
                                           str(v.get("description") or ""), published,
                                           int(v.get("comment_count") or 0), int(v.get("like_count") or 0))
            except DatabaseError:                       # 同时来了两份相同的上报：唯一键挡住，当没看到
                continue
            took_old += is_old
            out["new_videos"] += 1
            # 开了「跳过已评论」：自己（或这个微信）评论过的视频直接记成跳过，不读视频、不写稿，也不占旧视频的条数
            if object_id in done:
                try:
                    self.store.add_comment(blogger["owner_id"], blogger_id, vid, helper["id"], "", "skipped", now,
                                           reason=SKIP_SAME_WECHAT)
                    skipped += 1
                except DatabaseError:
                    pass
                continue
            old += is_old
            # 入库的视频一律排队写稿，不限发布多久；旧视频评论多少条由每个
            # 博主的 backlog 决定。领取、写稿都是新视频优先，再加上限额和间隔，不会一下子刷屏。
            # 视频是这一次刚插入的，不会已经有评论，不用先查（MB-3：「全部」时省掉近千句查询）；
            # 万一撞上唯一键 (video_id, helper_id) 照旧吞掉
            try:
                self.store.add_comment(blogger["owner_id"], blogger_id, vid, helper["id"], "", "pending", now)
                out["queued"] += 1
            except DatabaseError:
                pass
        if skipped:
            self._safe_log("info", f"博主「{blogger['nickname'] or blogger['finder_username']}」{skipped} 个视频没有评论：{SKIP_SAME_WECHAT}")
        if not int(blogger["backlog_done"] or 0):
            full = backlog != BACKLOG_ALL and old >= backlog
            # 下面两种只认报了 reached_end 的新小助手：旧小助手（h7）不报这一项、只读第一页，
            # 两次读到的旧视频都一样，不能因此当成补完；它只按「补够 backlog」记
            reported = reached_end is not None
            stalled = reported and not took_old and int(blogger["next_scan_at"] or 0) > now    # 补不出新的旧视频了
            if bool(reached_end) or full or stalled:
                self.store.finish_backlog(blogger_id, backlog)
        return out

    def _follow_known(self, helper: dict[str, Any], blogger: dict[str, Any], known: dict[str, dict[str, Any]],
                      videos: list[dict[str, Any]], now: int) -> int:
        """新视频跟进（设计 4.2、4.3）：这次上报里已入库的视频，看要不要回去看评论区。上报的评论数只在博主跟进、
        视频在跟进期内时记进库（只增不减）；条件 5 不满足（素材在读、有没发出的行）暂时不跟进时不记，留给下次看主页。五条都满足才跟进：博主比例 100、跟进时长 > 0、是视频号；还在跟进期内（发布时间不知道用入库时间）；
        评论数比库里多（报 0 ＝读不到，同一个视频一小时最多盲读一次）；这台电脑在这个视频已占的名额（已发、正在发、
        发失败，口径同 _draft_row）不到回复人数；素材不在读（不是 wait / busy / uploaded），也没有还没发出的行。
        另外：主行以 FOLLOW_REVIVE、FOLLOW_SIBLING_OK 以外的原因跳过的（使用者手动跳过、跳过已评论等）不跟进；
        已经发过一级评论的不跟进。跟进卡在 wait（没有要写的行、超过 MATERIAL_TIMEOUT）的先自愈改回原状态。
        同一次扫描跟进的视频合成一条事件（跟进到最晚的那个跟进期结束）。返回跟进了几个视频。"""
        hours = int(blogger.get("follow_hours") or 0)
        on = (int(blogger["reply_share"]) >= REPLY_ALL and hours > 0
              and (blogger.get("platform") or "wechat") == "wechat")
        people = int(blogger["reply_people"] or 0)
        followed = until = 0                            # until：这次跟进的视频里最晚的跟进期结束时间
        done: set[str] = set()
        for v in videos:
            object_id = str(v.get("object_id") or "")
            row = known.get(object_id)
            if row is None or object_id in done:
                continue
            done.add(object_id)                         # 同一次上报里重复的只看一次
            try:
                count = max(0, int(v.get("comment_count") or 0))
            except (TypeError, ValueError):
                count = 0
            vid = int(row["id"])
            stored = int(row["comment_count"] or 0)
            if (row["material_status"] == "wait" and row["material_refresh"]
                    and int(row["follow_at"] or 0) <= now - MATERIAL_TIMEOUT):
                # 跟进标了 wait 却没有行可写（数据层没有事务，start_follow 中途崩溃时会这样）：素材任务永远不会派，
                # 改回跟进前的状态（还有没发出的行就是正常在等读评论，不动）。评论数不记：自愈后下次看主页还能看到涨了
                if not any(r["status"] in UNSENT for r in self.store.video_rows(vid, helper["id"])):
                    if self.store.heal_follow(vid, int(row["follow_at"] or 0)):
                        self._safe_log("warn", f"视频 {vid} 跟进卡在等读评论（没有要写的行），已改回原来的素材状态")
                continue
            if not on:
                continue                                # 博主不跟进：评论数也不记（「全部」博主每次上千条，省掉逐条更新）
            base = int(row["published_at"] or 0) or int(row["found_at"] or 0)
            end = base + hours * 3600
            if now > end:
                continue                                # 过了跟进期：评论数不再有用，不记
            if count > 0:
                if count <= stored:
                    continue                            # 评论没有多
            elif now - int(row["follow_at"] or 0) < FOLLOW_BLIND_GAP:
                continue                                # 读不到评论数：一小时内盲读过了
            # 条件 5（素材还在读，或还有没发出的行）只是暂时不跟进：评论数不记，下次看主页还能看到涨了。
            # 别的情况（跟进了、名额满了、使用者不想管这个视频）照旧记下（只增不减）
            if row["material_status"] not in ("ready", "fallback"):
                continue                                # 素材还在读（wait / busy / uploaded）：下次看主页再判断
            rows = self.store.video_rows(vid, helper["id"])
            if any(r["status"] in UNSENT for r in rows):
                continue                                # 还有没发出的行：下次看主页再判断
            if count > stored:
                self.store.raise_comment_count(vid, count)
            main = next((r for r in rows if int(r["reply_slot"] or 0) == 0), None)
            if main is None:
                continue                                # 不是这台电脑的视频
            if main["status"] == "skipped" and main["reason"] not in FOLLOW_REVIVE + FOLLOW_SIBLING_OK:
                continue                                # 使用者手动跳过、跳过已评论等：使用者不想管这个视频
            if any(r["kind"] == "comment" and r["status"] in MAYBE_OUT for r in rows):
                continue                                # 已经发过一级评论：一个视频不能既有一级评论又有回复
            used = sum(1 for r in rows if r["status"] in MAYBE_OUT)
            if used >= people:
                continue                                # 名额已满
            try:
                n = self.store.start_follow(vid, helper["id"], now, FOLLOW_REVIVE, people - used,
                                            blogger["owner_id"], blogger["id"])
            except DatabaseError as e:
                self._safe_log("warn", f"视频 {vid} 跟进时补回复行失败：{e}")
                continue
            if n > 0:
                followed += 1
                until = max(until, end)
        if followed:
            name = blogger["nickname"] or blogger["finder_username"]
            hm = time.strftime("%H:%M", time.localtime(until))     # 服务器时区，和别的事件一样
            self._safe_log("info", f"博主「{name}」{followed} 个新视频评论多了，回去看评论区（跟进到 {hm}）")
        return followed

    # ---- 读懂视频：派素材任务、收素材、写摘要、清理 ----

    def _reading(self) -> bool:
        """读视频开着、配置了看图的 AI、有素材目录：才派素材任务，写稿时才等素材。三者缺一就按「只有文案」写。"""
        return bool(self.cfg.get("read_video", True)) and self.material_dir is not None and self.vision() is not None

    def _helper_hourly(self, helper: dict[str, Any] | None, key: str, default: int) -> int:
        """这台电脑的每小时上限（库里的列）；拿不到电脑行、值缺失或不是非负整数时用平台配置。"""
        try:
            fallback = max(0, int(self.cfg.get(key, default)))
        except (TypeError, ValueError):
            fallback = default
        if helper is None:
            return fallback
        value = helper.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            return fallback
        try:
            n = int(value)
        except ValueError:
            return fallback
        return n if n >= 0 else fallback

    def _material_per_hour(self, helper: dict[str, Any] | None) -> int:
        """这台电脑每小时最多派几个素材任务（helpers.material_per_hour，缺值退回平台配置）；0 就是永远不派。"""
        n = self._helper_hourly(helper, "material_per_hour", 60)
        if helper is not None and is_server_kind(helper.get("exec_kind")):
            n = min(n, SERVER_MATERIAL_MAX)                 # 服务器执行者：库里旧行建时是 60，这里封顶，不用改库
        return n

    def _ai_limit(self, helper: dict[str, Any] | None) -> int:
        """这台电脑每小时最多几次 AI（看视频写摘要、写稿共用；helpers.ai_per_hour，缺值退回平台配置）。"""
        return self._helper_hourly(helper, "ai_per_hour", 30)

    @staticmethod
    def _ai_key(helper_id: Any, owner_id: Any) -> Any:
        """AI 次数按电脑记；行里没有电脑（拿不到）时退回按使用者记，免得不同人的次数混在一起。"""
        return int(helper_id) if helper_id is not None else ("owner", owner_id)

    def _material_wait(self) -> int:
        """写稿最多等素材多少秒；不读视频时 0（不等，免得写稿白等 6 小时）。"""
        if not self._reading():
            return 0
        return max(0, int(float(self.cfg.get("material_wait_hours", 6)) * 3600))

    def _set_material(self, video_id: int, expect: str, **fields: Any) -> bool:
        """写素材栏位前的把关：状态只能是那五个；摘要、热评等文字栏位 None 变空串（SQLite NOT NULL、MySQL 可空，
        两边要一致）；摘要截到 300 字。material_note 由数据层截到 200 字。"""
        if expect not in MATERIAL_STATUSES:
            raise ValueError(f"不认识的素材状态：{expect}")
        if "material_status" in fields and fields["material_status"] not in MATERIAL_STATUSES:
            raise ValueError(f"不认识的素材状态：{fields['material_status']}")
        for key in ("summary", "hot_comments", "material_used", "material_note"):
            if key in fields and fields[key] is None:
                fields[key] = ""
        if isinstance(fields.get("summary"), str):
            fields["summary"] = fields["summary"][:MAX_SUMMARY]
        return self.store.set_material(video_id, expect, **fields)

    def _material_task(self, helper: dict[str, Any], now: int) -> tuple[dict[str, Any] | None, str]:
        """给声明了能力的小助手派一个收集素材的任务（调用方已排除暂停、未就绪；没有静默时段）。
        这一小时派满这台电脑的 material_per_hour 个、或者这台小助手已有一个在收集（busy），都不派。
        每小时次数是先读后加，整段放在锁里：同一个程序里并发的轮询不会多派。
        返回 (任务, 没派的原因)：原因给小助手控制台看，没有要读的视频时是空串。"""
        if not self._reading():
            return None, ""
        hour_key = int(time.strftime("%Y%m%d%H", time.localtime(now)))
        hid = int(helper["id"])
        per_hour = self._material_per_hour(helper)
        with self._material_lock:
            busy = self.store.busy_materials(hid)
            if busy:
                b = busy[0]
                then = "就重新读" if int(b["material_tries"]) < MATERIAL_MAX_TRIES else "就不读了，按文案写"
                return None, (f"上一个视频的素材还没交回，{_about(int(b['material_at']) + MATERIAL_TIMEOUT, now)}"
                              f" 还没交回{then}")
            # 小助手低于 h11 不能回复：「只回复」的博主的视频不派（派了也读不出候选，只会白等）
            waiting = self.store.videos_needing_material(
                hid, 1, skip_share_all=not self._helper_can_reply(helper.get("version")))
            if not waiting:
                return None, ""
            if self.store.material_count(hid, hour_key) >= per_hour:
                if not per_hour:
                    return None, ""
                lt = time.localtime(now)
                next_hour = time.strftime("%H:%M", time.localtime(now - lt.tm_min * 60 - lt.tm_sec + 3600))
                return None, f"这个小时已经读了 {per_hour} 个视频，{next_hour} 后接着读"
            for v in waiting:
                if self.store.claim_material(v["id"], now):
                    self.store.add_material_count(hid, hour_key)
                    task = {"kind": "material", "video_id": int(v["id"]), "object_id": v["object_id"],
                            "nonce_id": v["nonce_id"], "username": v["finder_username"],
                            "published_at": int(v["published_at"] or 0),
                            "want_audio": self.transcriber() is not None}
                    share, people = int(v["reply_share"]), int(v["reply_people"])
                    if share >= REPLY_ALL or (share > 0 and int(v["comment_count"]) > int(v["reply_threshold"])):
                        task["reply_want"] = people        # 可能被抽中回复：小助手翻页多读几个候选
                    if v["material_refresh"]:
                        # 新视频跟进只重读评论：已回过的人会被排除，要多读已占名额那么多个候选才有新人（设计 4.4）
                        used = sum(1 for r in self.store.video_rows(int(v["id"]), hid) if r["status"] in MAYBE_OUT)
                        task["reply_want"] = people + used
                    return task, ""
        return None, ""

    def _video_dir(self, video_id: int) -> Path:
        """material_dir/<视频id>。视频 id 只能是正整数，拼出来的路径跑不出素材目录。"""
        if isinstance(video_id, bool) or not isinstance(video_id, int) or video_id < 1 or self.material_dir is None:
            raise ValueError("视频 id 不对或没有素材目录")
        return self.material_dir / str(video_id)

    def _discard(self, path: Path) -> None:
        """清理用：删不掉只记一条警告（启动清理时会再删一次），不让清理的错误盖掉原来的错误。"""
        try:
            _remove(path)
        except OSError as e:
            self._safe_log("warn", f"素材临时文件删不掉：{path.name}（{e}）")

    def _write_material(self, video_id: int, frames: list[bytes], audio: bytes, meta: dict[str, Any]) -> Path:
        """先写进 .tmp- 开头的临时目录，全部写好才改名成 <视频id>：任何一步失败都不留下半个目录。"""
        final = self._video_dir(video_id)
        root = final.parent
        root.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=f"{TMP_PREFIX}{video_id}-", dir=root))
        try:
            for i, img in enumerate(frames):
                (tmp / f"frame_{i:02d}.jpg").write_bytes(img)
            if audio:
                (tmp / AUDIO_FILE).write_bytes(audio)
            (tmp / META_FILE).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            _remove(final)                      # 状态已核对是 busy：同名目录只可能是以前的残留
            tmp.rename(final)
        except BaseException:
            self._discard(tmp)
            raise
        return final

    def material_result(self, helper: dict[str, Any], video_id: int, *, ok: bool, kind: str, frames: list[bytes],
                        audio: bytes, audio_format: str, duration: int, music: str, comments: list[dict[str, Any]],
                        used: list[str], note: str, reply_candidates: Any = None, caption: str = "") -> dict[str, Any]:
        """小助手交回素材。视频不属于这台小助手的博主 → NotYours；状态不是 busy → MaterialLate；两种都不写任何文件。
        有截图或音频：写进 material_dir/<视频id>/（frame_00.jpg…、audio.m4a、meta.json），状态 uploaded；
        什么文件都没有：热评直接存库，状态 fallback，原因写进 material_note。热评上传时就存进库，
        之后看图失败、文件丢了也照样能用。
        caption：平台读到的笔记正文（小红书，别的平台不传）。空白折叠、截到 MAX_CAPTION；有文件时存进 meta.json，
        写摘要时并进文案；没文件时直接当摘要（「笔记正文：…」，截到 MAX_SUMMARY），状态仍 fallback。"""
        if isinstance(video_id, bool) or not isinstance(video_id, int) or video_id < 1:
            raise NotYours()
        row = self.store.material_video(video_id)
        if row is None or row["helper_id"] != helper["id"]:
            raise NotYours()
        if row["material_status"] != "busy":
            raise MaterialLate(MATERIAL_LATE)
        kind = kind if kind in MATERIAL_KINDS else "video"
        if row["material_refresh"]:
            return self._refresh_result(video_id, str(row["material_refresh"]), comments, reply_candidates)
        frames = [bytes(f) for f in (frames or []) if f][:MATERIAL_MAX_FRAMES]
        audio = bytes(audio or b"") if audio_format == "m4a" else b""
        if self.material_dir is None:           # 平台没有素材目录：当作没收到文件
            frames, audio = [], b""
        if sum(map(len, frames)) + len(audio) > MATERIAL_MAX_BYTES:
            raise ActionError(f"素材太大（最多 {MATERIAL_MAX_BYTES // 1024 // 1024} MB）")
        hot = clean_hot_comments(comments)
        candidates = _hot_json(clean_reply_candidates(reply_candidates))     # 旧小助手不带：[]；和热评分开存
        reported = _ordered_used(used)
        note = " ".join(str(note or "").split())[:MAX_MATERIAL_NOTE]
        music = " ".join(str(music or "").split())[:MAX_MUSIC]
        caption = _clean_caption(caption)
        if not frames and not audio:
            extra = {"summary": _caption_summary(caption)} if caption else {}
            if not self._set_material(video_id, "busy", material_status="fallback", hot_comments=_hot_json(hot),
                                      reply_candidates=candidates, material_used="comments" if hot else "",
                                      material_note=note or NOTHING_UPLOADED, **extra):
                raise MaterialLate(MATERIAL_LATE)
            return {"ok": True, "status": "fallback"}
        meta = {"kind": kind, "music": music, "duration": max(0, int(duration or 0)), "ok": bool(ok),
                "used": reported, "note": note, "comments": hot}
        if caption:
            meta["caption"] = caption
        with self._material_lock:
            current = self.store.material_video(video_id)       # 拿到锁之后再核对一次（超时退回也在这把锁里）
            if current is None or current["helper_id"] != helper["id"]:
                raise NotYours()
            if current["material_status"] != "busy":
                raise MaterialLate(MATERIAL_LATE)
            final = self._write_material(video_id, frames, audio, meta)
            try:
                changed = self._set_material(video_id, "busy", material_status="uploaded",
                                             hot_comments=_hot_json(hot), reply_candidates=candidates,
                                             material_used=",".join(reported), material_note=note)
            except BaseException:
                self._discard(final)
                raise
            if not changed:
                self._discard(final)
                raise MaterialLate(MATERIAL_LATE)
        return {"ok": True, "status": "uploaded"}

    def _refresh_result(self, video_id: int, back: str, comments: list[dict[str, Any]],
                        reply_candidates: Any) -> dict[str, Any]:
        """新视频跟进的素材交回（设计 4.4）：只收热评和回复候选。截图、音频一律丢弃（不写素材目录、不调看图 AI），
        热评、候选非空才替换旧的，摘要和 material_used 不动；状态改回跟进前的 back，清空 material_refresh。"""
        fields: dict[str, Any] = {"material_status": back, "material_refresh": ""}
        hot = clean_hot_comments(comments)
        if hot:
            fields["hot_comments"] = _hot_json(hot)
        cands = clean_reply_candidates(reply_candidates)
        if cands:
            fields["reply_candidates"] = _hot_json(cands)
        with self._material_lock:
            if not self._set_material(video_id, "busy", **fields):
                raise MaterialLate(MATERIAL_LATE)
        return {"ok": True, "status": back}

    def _read_material(self, video_id: int) -> tuple[dict[str, Any], list[bytes], bytes] | None:
        """读回 material_dir/<视频id>/ 里的 meta.json、截图（按序号）和音频。目录或 meta.json 不在、读不了就是 None。"""
        if self.material_dir is None:
            return None
        d = self._video_dir(video_id)
        try:
            meta = json.loads((d / META_FILE).read_text(encoding="utf-8"))
            frames = [p.read_bytes() for p in sorted(d.glob("frame_*.jpg"))][:MATERIAL_MAX_FRAMES]
            audio_path = d / AUDIO_FILE
            audio = audio_path.read_bytes() if audio_path.is_file() else b""
        except (OSError, ValueError):
            return None
        if not isinstance(meta, dict):
            return None
        return meta, frames, audio

    def _expire_materials(self, now: int) -> None:
        """busy 超过 MATERIAL_TIMEOUT（1200 秒）没交回：第一次退回 wait 再派，第二次放弃（fallback）。"""
        retried, gave_up = 0, 0
        with self._material_lock:
            for r in self.store.busy_materials():
                if now - int(r["material_at"]) <= MATERIAL_TIMEOUT:
                    continue
                if int(r["material_tries"]) < MATERIAL_MAX_TRIES:
                    retried += self._set_material(r["id"], "busy", material_status="wait")
                elif r["material_refresh"]:
                    # 跟进重读放弃：回到跟进前的状态，旧候选、摘要照用（写稿时已回过的人在 taken 里，不会重复）
                    gave_up += self._set_material(r["id"], "busy", material_status=r["material_refresh"],
                                                  material_refresh="")
                else:
                    gave_up += self._set_material(r["id"], "busy", material_status="fallback",
                                                  material_note=NO_MATERIAL)
        if retried or gave_up:
            self._safe_log("warn", f"视频素材超过 {MATERIAL_TIMEOUT // 60} 分钟没交回：{retried} 个重新收集，"
                                   f"{gave_up} 个放弃（按文案和热评写）")

    def _process_one(self, row: dict[str, Any], vision: Any, transcriber: Any) -> bool:
        """处理一条 uploaded：转文字（有截图、有看图的 AI 时才转，转写只给摘要用）→ 写摘要 → 存库 → 删目录。
        返回 False 表示这一条这一轮没处理成，留在 uploaded：这台电脑本小时 AI 次数用完，
        或者最后存库出错（还回 AI 次数，这条退避 MATERIAL_SAVE_BACKOFF 秒再试，目录留着）。"""
        vid, owner = int(row["id"]), row["owner_id"]
        key, cap = self._ai_key(row["helper_id"], owner), self._ai_limit({"ai_per_hour": row.get("helper_ai_per_hour")})
        if not self._ai_quota.take(key, cap):               # 这台电脑（视频 → 博主 → 电脑）本小时 AI 次数用完
            return False
        found = self._read_material(vid)
        if found is None:
            self._ai_quota.give_back(key)                   # 没调 AI
            hot = _load_hot(row["hot_comments"])
            self._set_material(vid, "uploaded", material_status="fallback", material_note=MATERIAL_LOST,
                               material_used="comments" if hot else "")
            if self.material_dir is not None:
                self._discard(self._video_dir(vid))         # 目录在、只是 meta.json 坏了：一并删掉
            return True
        meta, frames, audio = found
        kind = meta.get("kind") if meta.get("kind") in MATERIAL_KINDS else "video"
        caption = _clean_caption(meta.get("caption"))
        description = str(row["description"] or "")
        if caption:
            description = f"{description}\n{caption}"          # 小红书：标题＋正文一起给看图的 AI
        music = " ".join(str(meta.get("music") or "").split())[:MAX_MUSIC]
        hot = clean_hot_comments(meta.get("comments"))
        reported = set(_ordered_used(meta.get("used")))
        cover = "cover" in reported and not reported & {"frames", "images"}   # 只交回了封面：提示词要说明
        notes: list[str] = []                               # 平台自己的原因；小助手的说明最后再接上
        transcript, summary = "", ""
        if frames and vision is not None:
            if audio and transcriber is not None:
                try:
                    transcript = str(transcriber(audio, AUDIO_FILE) or "").strip()
                except Exception as e:                      # 语音出错：摘要照写
                    notes.append(f"语音识别失败（{_brief_error(e)}）")
                    self._safe_log("warn", f"视频 {vid} 语音识别失败，摘要照写：{e}")
            try:
                summary = generator.summarize_video(description, str(row["nickname"] or ""),
                                                    frames, transcript, vision, kind=kind, music=music,
                                                    cover=cover,
                                                    platform=generator.platform_name(row.get("platform"))).strip()
            except Exception as e:                          # 看图出错：只记这条的原因，不让写稿退避
                notes.append(f"AI 看图失败（{_brief_error(e)}），按文案和热评写")
                self._safe_log("warn", f"视频 {vid} 写摘要失败，按文案和热评写：{e}")
            else:
                if not summary:
                    notes.append("AI 没有写出摘要，按文案和热评写")
        elif not frames:
            notes.append("没有画面，写不了摘要，按文案和热评写")
        else:
            notes.append("没有配置看图的 AI，按文案和热评写")
        summary = summary[:MAX_SUMMARY]
        # 平台的原因在前、小助手的说明在后，合起来截到 200 字：小助手写满 200 字也挤不掉「AI 看图失败」这类原因
        helper_note = " ".join(str(meta.get("note") or "").split())
        if helper_note:
            notes.append(helper_note)
        used = _final_used(meta.get("used"), kind, summary=bool(summary), transcript=bool(transcript),
                           hot=bool(hot), music=bool(music))
        status = "ready" if summary else "fallback"
        if not summary and caption:
            summary = _caption_summary(caption)                 # 没摘要：正文当摘要（状态仍 fallback，画面没用上）
        try:
            self._set_material(vid, "uploaded", material_status=status, summary=summary,
                               hot_comments=_hot_json(hot), material_used=used,
                               material_note="；".join(notes)[:MAX_MATERIAL_NOTE])
        except Exception as e:                              # 存库出错：不能每 5 秒对同一条再调一次 AI
            self._ai_quota.give_back(key)
            self._material_retry_at[vid] = self._now() + MATERIAL_SAVE_BACKOFF
            self._safe_log("warn", f"视频 {vid} 的摘要存库失败，{MATERIAL_SAVE_BACKOFF // 60} 分钟后再试：{e}")
            return False
        self._material_retry_at.pop(vid, None)
        self._discard(self._video_dir(vid))                 # 写完摘要就删（存库失败时文件留着，退避过后再试）
        return True

    def _drop_orphan(self, row: dict[str, Any]) -> None:
        """博主已删除的 uploaded：截图不再有用，改成 fallback 并删掉目录（设计 §3：平台收到的截图用完就删）。"""
        vid = int(row["id"])
        hot = _load_hot(row["hot_comments"])
        self._set_material(vid, "uploaded", material_status="fallback", material_note=BLOGGER_GONE,
                           material_used="comments" if hot else "")
        if self.material_dir is not None:
            self._discard(self._video_dir(vid))

    def process_materials(self, limit: int = 1) -> int:
        """后台（tick 里、写稿之前）：先把超时的 busy 退回，再处理 uploaded。每条占用博主那台电脑一次 AI 次数；
        次数用完的留在 uploaded 等下一轮（不改成 fallback）。写稿刚因 AI 出错在退避时，先不处理 uploaded
        （AI 多半不通，处理了也只会白白退回）。博主已删除的 uploaded 直接 fallback 并删目录（不算在 limit 里）；
        存库刚出错的那条退避期内跳过。返回写了摘要（或退回）的 uploaded 条数。"""
        now = self._now()
        self._expire_materials(now)
        if now < self._ai_wait_until:
            return 0
        vision, transcriber = self.vision(), self.transcriber()
        self._material_retry_at = {k: t for k, t in self._material_retry_at.items() if t > now}
        done = 0
        for row in self.store.uploaded_materials(max(1, limit) * 20):   # 多取几条：前面的人次数用完，后面的照样处理
            if done >= limit:
                break
            if row["owner_id"] is None:                     # 博主已删除：不调 AI，改 fallback、删目录，不算一条
                self._drop_orphan(row)
                continue
            if int(row["id"]) in self._material_retry_at:
                continue                                    # 存库刚出错、还在退避
            if self._process_one(row, vision, transcriber):
                done += 1
        return done

    def clean_materials(self) -> None:
        """平台启动时调用一次（run_forever 开头）。素材目录不存在就建。
        uploaded 但目录或 meta.json 不在了 → fallback 并写原因；目录在、状态却不是 uploaded → 删掉目录；
        写到一半的 .tmp- 目录 → 删掉。只碰本程序起的名字（纯数字的目录、.tmp- 开头的目录），
        素材目录里别的东西一律不动，以防目录配错指到了别处。"""
        root = self.material_dir
        if root is None:
            return
        root.mkdir(parents=True, exist_ok=True)
        lost = removed = 0
        with self._material_lock:
            keep: set[int] = set()
            for row in self.store.uploaded_materials(MAX_UPLOADED_SCAN):
                vid = int(row["id"])
                if (root / str(vid) / META_FILE).is_file():
                    keep.add(vid)
                    continue
                hot = _load_hot(row["hot_comments"])
                lost += self._set_material(vid, "uploaded", material_status="fallback", material_note=MATERIAL_LOST,
                                           material_used="comments" if hot else "")
            for entry in root.iterdir():
                name = entry.name
                ours = entry.is_dir() and not entry.is_symlink() and (
                    (name.isascii() and name.isdigit()) or name.startswith(TMP_PREFIX))
                if not ours or (name.isascii() and name.isdigit() and int(name) in keep):
                    continue
                self._discard(entry)
                removed += 1
        if lost or removed:
            self._safe_log("info", f"清理素材临时目录：{lost} 个已上传的素材文件不见了（改为按文案和热评写），"
                                   f"删掉 {removed} 个残留目录")

    # ---- 处理中：每条还没写稿的评论在等什么（页面的「处理中」分页和进度摘要） ----

    def progress_context(self) -> dict[str, Any]:
        """算阶段要的全局状态，一次请求取一次：读不读视频、写稿最多等素材多久、AI 配没配、是不是在退避。
        每小时上限（AI 次数、读视频）是每台电脑各自的，pending_stage 照行所属电脑的值算。"""
        now = self._now()
        wait = self._material_wait()
        return {"now": now, "reading": self._reading(), "wait": wait, "cutoff": now - wait if wait > 0 else None,
                "ai": self.completer() is not None, "backoff": now < self._ai_wait_until}

    @staticmethod
    def _pc_gone(mh: dict[str, Any] | None, now: int) -> tuple[str, str] | None:
        """博主那台电脑移除了或离线（90 秒没心跳）：不会来领素材任务，派出去的素材也交不回来。"""
        if mh is None or mh["status"] != "active":
            return "pc_offline", "博主用的电脑已经移除：在博主列表里点「编辑要求」给他换一台电脑"
        if now - int(mh["last_seen_at"]) > ONLINE_SECONDS:
            return "pc_offline", "电脑离线：在电脑上运行小助手后，接着读视频"
        return None

    def _helper_block(self, mh: dict[str, Any] | None, now: int) -> tuple[str, str] | None:
        """博主那台电脑为什么不来领素材任务（顺序照 next_task：先要在线，再看暂停、总开关、就绪；没有静默时段）。
        能来领就是 None（同时只读一个、每小时有上限，都还算在等）。"""
        gone = self._pc_gone(mh, now)
        if gone:
            return gone
        assert mh is not None
        if int(mh["paused_until"]) > now:
            return "pc_paused", f"电脑暂停中（{mh['pause_reason'] or '暂停中'}），暂停结束后接着读视频"
        if not mh["auto_enabled"]:
            return "auto_off", "这台电脑的「自动评论」关着：不读视频，也不写评论"
        # 博主是这台电脑的、没暂停：「至少有一个启用的博主」这一项一定通过，不用再查库
        ready = self.readiness(mh, online=True, bloggers=True)
        if not ready["ready"]:
            first = next(s for s in ready["steps"] if not s["ok"])
            return "pc_not_ready", f"电脑还差一步：{first['hint'] or first['label']}"
        return None

    def _ai_block(self, helper: dict[str, Any] | None, ctx: dict[str, Any], owner_id: Any = None,
                  helper_id: Any = None) -> tuple[str, str] | None:
        """AI 这一步为什么先不动：刚出错在退避、这台电脑本小时次数用完（看图写摘要和写稿共用次数）。
        helper 是评论（写稿）或博主（看视频）所属的电脑行，helper_id 是那台电脑的 id（行不在时也认得它）；
        两者都拿不到（电脑已移除）时按平台配置的次数算，次数记在 owner_id 名下。"""
        if ctx["backoff"]:
            return "ai_retry", f"AI 刚才出错了，约 {AI_BACKOFF // 60} 分钟后重试"
        cap = self._ai_limit(helper)
        if helper_id is None and helper is not None:
            helper_id = helper["id"]
        if self._ai_quota.full(self._ai_key(helper_id, owner_id), cap):
            return "ai_quota", f"这个小时的 AI 次数（{cap} 次）用完了，下个小时接着"
        return None

    def pending_stage(self, row: dict[str, Any], helpers: dict[int, dict[str, Any]],
                      ctx: dict[str, Any]) -> tuple[str, str]:
        """一条 pending 评论现在的 (阶段, 说明)。row 是 list_comments 或 pending_groups 的一行；helpers 是
        id → 电脑（list_helpers 的整行）；ctx 是 progress_context()。判断和真实流程一一对应：
        写不写稿照 tick + pending_for_drafting（博主没暂停、评论那台电脑总开关开着，再加「不等素材」的三个条件），
        等素材时照 process_materials（uploaded）和 next_task / _material_task（wait）。不查库。"""
        now = ctx["now"]
        if not int(row["blogger_on"] or 0):
            return "blogger_off", "博主已暂停：不读视频，也不写评论；在博主列表里点「恢复」"
        if not int(row["auto_on"] or 0):
            return "auto_off", "这台电脑的「自动评论」关着：不读视频，也不写评论"
        share_all = int(row.get("reply_share", REPLY_SHARE * 100) or 0) >= REPLY_ALL
        if share_all and not self._helper_can_reply((helpers.get(int(row["helper_id"] or 0)) or {}).get("version")):
            return "pc_not_ready", REPLY_ALL_OLD_HELPER      # 只回复而小助手太旧：tick 不写稿，留在待写稿
        st = row["material_status"] or "wait"
        cap = bool(int(row["material_cap"] or 0))
        if share_all:
            late = False                                # 只回复：一定等素材读完，不受超时放行（pending_for_drafting）
        elif "waited_out" in row:
            late = bool(row["waited_out"])
        else:
            # 视频行缺失（素材状态为空）不算超时：和分组 SQL 的 CASE（NULL → 0）一致；真实写稿要 JOIN 视频，
            # 缺视频行的评论本来就不会因为超时被写（M-11）
            late = (ctx["cutoff"] is not None and bool(row["material_status"])
                    and int(row["found_at"] or 0) <= ctx["cutoff"])
        # 读视频开着时，比例 100 的不论等多久（material_wait_hours = 0 也一样）都要等素材（pending_for_drafting）
        nowait = ctx["wait"] <= 0 and not (share_all and ctx["reading"])
        if nowait or not cap or st in ("ready", "fallback") or late:     # 写稿不再等素材
            if not ctx["ai"]:
                return "no_ai", "还没有配置 AI，评论会等配置好后再写"
            block = self._ai_block(helpers.get(int(row["helper_id"] or 0)), ctx, row["owner_id"], row["helper_id"])
            if block:
                return block
            if nowait:
                why = "" if ctx["reading"] else "平台没开「读视频」，AI 按视频文案写"
            elif not cap:
                why = "这台电脑的小助手是旧版，不读视频，AI 按视频文案写；更新小助手后会先看视频再写"
            elif st == "fallback":
                why = "没读到视频，AI 按文案和热评写"
            elif st == "ready":
                why = ""
            else:
                why = f"等视频素材超过 {ctx['wait'] // 3600} 小时，AI 先按文案写"
            return "writing", why
        mh = helpers.get(int(row["blogger_helper_id"] or 0))
        if st == "uploaded":                                # 平台在让 AI 看截图、写摘要：用博主那台电脑的次数
            return self._ai_block(mh, ctx, row["owner_id"], row["blogger_helper_id"]) or ("ai_look", "")
        if st == "busy":                                    # 电脑断线就交不回素材：不说「正在读」（M-8）
            return self._pc_gone(mh, now) or ("read_busy", "")
        if self._material_per_hour(mh) <= 0:                # _material_task 永远不派：不能说在等小助手
            if share_all:                                   # 比例 100：tick 直接按「没读到评论区」跳过（_draft_row）
                return "read_off", "这台电脑每小时读视频的上限是 0（平台设置），不会读视频；只回复的视频会按设置跳过"
            return "read_off", (f"这台电脑每小时读视频的上限是 0（平台设置），不会读视频；"
                                f"视频发现满 {ctx['wait'] // 3600} 小时后 AI 按文案写")
        return self._helper_block(mh, now) or ("read_wait", "")

    def send_block(self, row: dict[str, Any], helpers: dict[int, dict[str, Any]],
                   ready: dict[int, dict[str, Any]], sends: dict[int, int] | None = None) -> str:
        """一条已批准（排队发送）的评论为什么还没发（「立即发送」也发不了）；能发就是空串。照真实流程：
        approved_for_helper 要博主没暂停；next_task 要发这条的电脑（评论的 helper_id）在线、没暂停、总开关开着、
        就绪，近 24 小时没发满每天上限（立即发送也受这一条限制）。每小时上限、间隔是排队本身，立即发送不受它们限制，
        「排队发送」顶部的说明已经写了，不逐条写。
        row 是 list_comments 的一行；helpers 是 id → 电脑；ready 是调用方给的缓存（电脑 id → 就绪结果），
        同一台电脑只算一次；sends 是电脑 id → 近 24 小时发了几条（recent_send_counts），不给就不看每天上限。"""
        if not int(row["blogger_on"] or 0):
            return "博主已暂停，恢复后才发"
        h = helpers.get(int(row["helper_id"] or 0))
        now = self._now()
        if h is None or h["status"] != "active":
            return "发这条评论的电脑已经移除，发不出去"
        if row.get("kind") == "reply" and not self._helper_can_reply(h.get("version")):
            return REPLY_OLD_HELPER                         # 回复不派给旧小助手（next_task 跳过），停在这里
        if now - int(h["last_seen_at"]) > ONLINE_SECONDS:
            return "电脑离线，运行小助手后接着发"
        if int(h["paused_until"]) > now:
            return f"电脑暂停中（{h['pause_reason'] or '暂停中'}），暂停结束后接着发"
        if not h["auto_enabled"]:
            return "这台电脑的「自动评论」关着，打开后才发"
        hid = int(h["id"])
        if hid not in ready:
            # 这条的博主没暂停：博主还归这台电脑时，「至少有一个启用的博主」一定通过，不查库；换过电脑才查一次
            same = int(row["blogger_helper_id"] or 0) == hid
            ready[hid] = self.readiness(h, online=True, bloggers=True if same else None)
        if not ready[hid]["ready"]:
            first = next(s for s in ready[hid]["steps"] if not s["ok"])
            return f"电脑还差一步：{first['hint'] or first['label']}"
        per_day = self._limits(h)["per_day"]
        cap = self._day_cap(h, per_day)
        if sends is not None and sends.get(hid, 0) >= cap:
            if cap < per_day:                               # 设置值比旧版小助手本机的每天条数大：是小助手挡住的
                return self._day_hint(h)
            return f"近 24 小时已发满 {per_day} 条（每天上限），晚点再发或调高上限"
        return ""

    def progress(self, owner_id: int | None, helpers: list[dict[str, Any]], platform: str | None = None) -> dict[str, Any]:
        """总览用：处理中的条数，按阶段分（一条分组 SQL）。helpers 是调用方已经查好的 list_helpers(owner_id)；
        platform 给了就只算这个平台的博主的评论（评论博主页的平台分页）。"""
        ctx = self.progress_context()
        by_id = {int(h["id"]): h for h in helpers}
        stages = {k: 0 for k in STAGES}
        for g in self.store.pending_groups(owner_id, ctx["cutoff"] if ctx["cutoff"] is not None else -1, platform):
            stages[self.pending_stage(g, by_id, ctx)[0]] += g["n"]
        return {"total": sum(stages.values()), "stages": stages}

    # ---- 后台：写稿与超时清理 ----

    def tick(self, limit: int = 3) -> int:
        now = self._now()
        n = self.store.expire_sending(now, SENDING_TIMEOUT, TIMEOUT_REASON)
        if n:
            self._safe_log("warn", f"{n} 条评论发出后 10 分钟没有回报，记为结果未确认")
        try:
            self.process_materials()                    # 先写摘要，再写稿
        except Exception as e:                          # 素材出错不能挡住写稿
            self._safe_log("error", f"处理视频素材出错：{e}")
        now = self._now()
        if now < self._ai_wait_until:
            return 0                                    # AI 刚失败过：退避期内不写稿
        completer = self.completer()
        if completer is None:
            return 0                                    # 还没配置 AI：评论先留着，配好后自动接着写
        done = 0
        skipped: dict[str, int] = {}
        # 比例 100（只回复）的博主在旧小助手电脑上写不了稿：在 SQL 里排除，免得占满 200 条挡住别的视频
        old = {hid for hid, ver in self.store.helper_versions().items() if not self._helper_can_reply(ver)}
        reading = self._reading()
        # 读视频开着时比例 100 的博主一定等素材读完（material_wait_hours = 0 也等）；那台电脑每小时读 0 个就不等、按没读到跳过
        rows = self.store.pending_for_drafting(200, now=now, wait_seconds=self._material_wait(), old_helpers=old,
                                               reading=reading, material_fallback=self._material_per_hour(None))
        # 开了「跳过已评论」的博主：这台电脑现在的微信评论过的视频，一轮一起查（每个微信一句），不按条查库（次要 1）
        hit = self._commented_by([r for r in rows if r["skip_commented"]])
        for row in rows:
            if done >= limit:
                break
            if int(row["id"]) in hit:                   # 这个视频这个微信已经评论过：不写稿、不花 AI 次数
                if self.store.skip_comment(row["id"], "pending", SKIP_SAME_WECHAT):
                    skipped[SKIP_SAME_WECHAT] = skipped.get(SKIP_SAME_WECHAT, 0) + 1
                continue
            share_all = int(row["reply_share"]) >= REPLY_ALL
            if share_all and not self._helper_can_reply(row["helper_version"]):
                continue                                # SQL 已排除；取完行到这里之间刚换了版本的保险：留在待写稿
            wrote = self._draft_row(row, completer, reading, skipped)
            if wrote is None:
                break                                   # AI 多半不通，别一条条试
            done += wrote
        for why, n in skipped.items():                  # 一轮合成一条事件：刚打开开关时可能一次跳过几十条
            self._safe_log("info", f"{n} 条评论没有写：{why}")
        return done

    def _draft_row(self, row: dict[str, Any], completer: Any, reading: bool, skipped: dict[str, int]) -> int | None:
        """写一行稿（设计 5.2）。先定去向：回复谁、还是一级评论、还是跳过；回复和一级评论都先 reserve_target 把去向写进库
        （状态仍是 pending），写成了才调 AI，所以撞唯一键时不白花 AI 次数，也不会挡住整个写稿循环（第 10 条）。
        返回写好了几行（0 或 1）；AI 接口出错返回 None（已退避、已记事件）。skipped 收集这一轮跳过的原因和条数。"""
        if self._ai_quota.full(self._ai_key(row["helper_id"], row["owner_id"]),
                               self._ai_limit({"ai_per_hour": row["ai_per_hour"]})):
            return 0                                    # 这台电脑本小时 AI 次数已用完：不查库、不占人，留待下次
        cid = int(row["id"])
        share_all = int(row["reply_share"]) >= REPLY_ALL
        can_reply = self._helper_can_reply(row["helper_version"])
        main = int(row["reply_slot"] or 0) == 0
        others = [r for r in self.store.video_rows(row["video_id"], row["helper_id"]) if int(r["id"]) != cid]
        # 已占名额：这个视频这台电脑别的行里已发出、正在发送、失败的（第 2 条）；占用的人：别的行里目标非空的
        used = sum(1 for r in others if r["status"] in MAYBE_OUT)
        taken = {str(r[k]) for r in others for k in ("reply_comment_id", "reply_nickname") if str(r[k] or "")}
        self_ids = {str(row[k] or "").strip() for k in ("self_username", "wx_username", "wx_nickname")}
        free = [c for c in _reply_pool(row, self_ids) if not _is_taken(c, taken)]

        def skip(why: str) -> int:
            if self.store.skip_comment(cid, "pending", why):
                skipped[why] = skipped.get(why, 0) + 1
            return 0

        # 以前定下了回复目标（兄弟行、重写的主行），或者目标不在了退回重写（目标已清，设计 5.4）：按第 5 条换人
        had = row["kind"] == "reply" and (bool(row["reply_comment_id"]) or row.get("reason") == REPLY_REPICK)
        old = _find_candidate(row["reply_candidates"], row["reply_comment_id"]) if had else None
        if old is not None and _is_taken(old, taken):
            old = None                                  # 目标被这个视频别的行占了：当作不在，换人
        people = int(row["reply_people"])
        if not main:                                    # 兄弟行：永远不改成一级评论（第 5、6、7 条）
            # 看主页补行和写稿之间又有回复发出、或使用者调小了人数：名额满了就不写（设计 4.3）。
            # 已经写好稿的回复行（drafted / flagged / approved，不论编号）随时会发，也算占名额；
            # 还没写稿的（pending）只算排在前面（编号更小）的，它们会先写。宁可少回一个，也不超人数
            slot = int(row["reply_slot"] or 0)
            ahead = sum(1 for r in others if r["kind"] == "reply" and r["status"] in UNSENT
                        and (r["status"] != "pending" or int(r["reply_slot"] or 0) < slot))
            if people - used - ahead <= 0:
                return skip(REPLY_FULL)
            none_fb, out_fb = ("skip", REPLY_SIBLING_GONE), ("skip", REPLY_SWAP_OUT)
        elif used > 0:                                  # 视频已经有回复发出去了：不抽签，直接回复（第 3a 条）
            if people - used <= 0:
                return skip(REPLY_FULL)
            none_fb, out_fb = ("skip", REPLY_SENT_NO_ONE), ("skip", REPLY_SWAP_OUT)
        elif share_all:                                 # 只回复：没人可回就跳过，不写一级评论（第 1、3、8 条）
            # 读不了：平台没开读视频、素材读失败放弃、或者博主那台电脑每小时读 0 个（素材永远停在 wait）
            unread = not reading or row["material_status"] == "fallback" or (
                row["material_status"] == "wait" and row.get("material_per_hour") is not None
                and self._material_per_hour({"material_per_hour": row["material_per_hour"]}) <= 0)
            why = REPLY_SIBLING_GONE if had else (REPLY_NO_READ if unread else REPLY_NO_ONE)
            none_fb, out_fb = ("skip", why), ("skip", REPLY_SWAP_OUT)
        elif any(int(r["reply_slot"] or 0) > 0 and r["kind"] == "reply" and r["status"] in UNSENT for r in others):
            # 视频下还有没发出的回复兄弟行：这个视频已定为回复，主行没人可回或换满了就跳过，不改发一级评论
            # （同第 3a 条的本意：一个视频不会既有回复又有一级评论）
            none_fb, out_fb = ("skip", REPLY_SIBLING_GONE), ("skip", REPLY_SWAP_OUT)
        elif row["force_comment"]:                      # 退回过的：比例低于 100 时照旧只发一级评论（第 8 条）
            return self._write_comment(row, completer, "", skip)
        elif had:                                       # 评论还是回复定下来就不再变；目标不在了按第 5 条换人
            none_fb, out_fb = ("comment", REPLY_GONE), ("comment", REPLY_DECLINED)
        elif can_reply and want_reply(row["comment_count"], self.rng, row["reply_share"], row["reply_threshold"]):
            none_fb, out_fb = ("comment", REPLY_NO_TARGET), ("comment", REPLY_DECLINED)
        else:
            return self._write_comment(row, completer, "", skip)
        extra = 0                                       # 主行写成回复后再插几条兄弟行
        if main:
            # k = min(人数 − 已占名额, 可回的人数)，主行占 1 个；别的还没发出的回复行（正常情况下改回重写时已删掉）
            # 也占人数名额，从名额里扣（它们的人已在 taken 里、不在 free 里，不能再从可回人数里扣第二次）
            live = sum(1 for r in others if r["kind"] == "reply" and r["status"] not in MAYBE_OUT + ("skipped",))
            extra = max(0, min(people - used - live, len(free)) - 1)
        return self._write_reply(row, completer, old, taken, self_ids, none_fb, out_fb, extra, skip)

    def _write_reply(self, row: dict[str, Any], completer: Any, target: dict[str, Any] | None, taken: set[str],
                     self_ids: set[str], none_fb: tuple[str, str], out_fb: tuple[str, str], extra: int,
                     skip: Callable[[str], int]) -> int | None:
        """写回复稿：target 是沿用的目标（None 就挑人）。先 reserve_target 占人：撞唯一键就把这个人当作已占用、换下一个
        （不占 AI 次数、不算换人次数）；占到了才拿 AI 次数、调 AI。AI 说不适合接话就同一轮换人，最多 REPLY_SWAP_TRIES 次。
        没人可回用 none_fb，拒绝后换不到或换满了用 out_fb：("skip", 原因) 或 ("comment", 原因)。
        写成回复（ok 或 flagged）后给主行插 extra 条兄弟行。"""
        cid = int(row["id"])
        tried = set(taken)                              # 别的行占用的、本轮占不到的、本轮拒绝过的
        recent = self.store.recent_reply_nicknames(row["blogger_id"])
        declines = 0
        while True:
            if target is None:
                got = choose_reply_targets(row, self_ids, self.rng, recent, 1, tried)
                if not got:
                    return self._give_up(row, completer, out_fb if declines else none_fb, skip, bool(declines))
                target = got[0]
            try:
                if not self.store.reserve_target(cid, target):
                    return 0                            # 这一行已经不是 pending（使用者刚动过）：不调 AI
            except DatabaseError:
                tried |= _person(target)                # 这个人被这个视频别的行占了：换下一个
                target = None
                continue
            if not self._take_ai(row):
                return 0                                # 本小时 AI 次数用完：去向已经占好，留待下次
            try:
                outcome, text = generator.generate_reply(
                    row["description"], row["nickname"], self._draft_cfg(), completer, target=target,
                    instruction=row["instruction"], banned_words=None, summary=row["summary"] or "",
                    hot_comments=_load_hot(row["hot_comments"]), rng=self.rng,
                    platform=generator.platform_name(row.get("platform")), recent=self._recent(row))
            except Exception as e:
                return self._ai_failed(row, e)
            self._ai_ok()
            if outcome == generator.DECLINED:
                declines += 1
                tried |= _person(target)
                target = None
                if declines > REPLY_SWAP_TRIES:
                    return self._give_up(row, completer, out_fb, skip, True)
                continue
            changed = self._finish(row, outcome, text, "", target)
            if changed and extra > 0:
                self._add_siblings(row, extra, tried | _person(target), self_ids, recent)
            return int(changed)

    def _give_up(self, row: dict[str, Any], completer: Any, fallback: tuple[str, str], skip: Callable[[str], int],
                 declined: bool) -> int | None:
        """回复不成：("skip", 原因) 跳过（清目标、让出那个人），("comment", 原因) 改发一级评论。
        AI 拒绝后改发一级评论时和以前一样，不另拿 AI 次数（最后一次回复拿的那次一并用来写一级评论）。"""
        kind, why = fallback
        if kind == "skip":
            return skip(why)
        return self._write_comment(row, completer, why, skip, take_quota=not declined)

    def _write_comment(self, row: dict[str, Any], completer: Any, note: str, skip: Callable[[str], int],
                       take_quota: bool = True) -> int | None:
        """写一级评论稿：先 reserve_target(None) 把去向改成一级评论、清目标；这个视频这台电脑已经有一级评论（撞唯一键）
        就跳过（REPLY_HAS_COMMENT），不调 AI。"""
        try:
            if not self.store.reserve_target(int(row["id"]), None):
                return 0
        except DatabaseError:
            return skip(REPLY_HAS_COMMENT)
        if take_quota and not self._take_ai(row):
            return 0
        try:
            outcome, text = generator.generate_comment(
                row["description"], row["nickname"], self._draft_cfg(), completer, instruction=row["instruction"],
                banned_words=None, summary=row["summary"] or "", hot_comments=_load_hot(row["hot_comments"]),
                rng=self.rng, platform=generator.platform_name(row.get("platform")), recent=self._recent(row))
        except Exception as e:
            return self._ai_failed(row, e)
        self._ai_ok()
        return int(self._finish(row, outcome, text, note))

    def _recent(self, row: dict[str, Any]) -> list[str]:
        """这个号最近写好、发过的评论（内容兜底）。读不出来就当没有，不挡写稿。"""
        try:
            return self.store.recent_contents(int(row["helper_id"] or 0), int(row["id"]), generator.RECENT_MAX)
        except Exception as e:  # noqa: BLE001
            self._safe_log("warn", f"读这个号最近的评论出错，这一条不比相似度：{type(e).__name__}")
            return []

    def _add_siblings(self, row: dict[str, Any], n: int, tried: set[str], self_ids: set[str],
                      recent: set[str]) -> None:
        """主行写成回复后，再挑 n 个人各插一条兄弟行（设计 5.2 第 4、10 条）。插的时候撞唯一键：重读这个视频的行，
        那个人确实被别的行占了就换下一个人再插；不是这个原因（旧唯一键还在、编号被并发占了）就不再给这个视频插，
        记一条事件，继续写别的。"""
        tried = set(tried)
        picks = choose_reply_targets(row, self_ids, self.rng, recent, n, tried)
        while picks:
            c = picks.pop(0)
            tried |= _person(c)
            try:
                self.store.add_sibling(row["owner_id"], row["blogger_id"], row["video_id"], row["helper_id"], c,
                                       self._now())
            except DatabaseError as e:
                rows = self.store.video_rows(row["video_id"], row["helper_id"])
                if any(r["reply_comment_id"] == c["comment_id"] or r["reply_nickname"] == c["nickname"] for r in rows):
                    queued = set().union(*(_person(p) for p in picks))
                    picks += choose_reply_targets(row, self_ids, self.rng, recent, 1, tried | queued)
                    continue
                self._safe_log("warn", f"视频 {row['video_id']} 插回复行撞了唯一键（不是人被占了），这个视频不再多回人：{e}")
                return

    def _draft_cfg(self) -> dict[str, Any]:
        return {**self.cfg, "comment_max_len": self._clamped_len()}

    def _take_ai(self, row: dict[str, Any]) -> bool:
        """评论那台电脑（视频 → 博主 → 电脑）本小时的 AI 次数先拿一次；用完了返回 False。"""
        return self._ai_quota.take(self._ai_key(row["helper_id"], row["owner_id"]),
                                   self._ai_limit({"ai_per_hour": row["ai_per_hour"]}))

    def _ai_failed(self, row: dict[str, Any], e: Exception) -> None:
        """AI 接口出错、配置缺项：这次的 AI 次数退回，退避 2 分钟再试（评论留在待写稿）；同一段故障只记一条事件。
        返回 None，tick 停这一轮。"""
        self._ai_quota.give_back(self._ai_key(row["helper_id"], row["owner_id"]))
        self._ai_wait_until = self._now() + AI_BACKOFF
        if not self._ai_down:
            self._ai_down = True
            self._safe_log("error", f"AI 写稿失败，{AI_BACKOFF // 60} 分钟后再试（评论 {row['id']} 留在待写稿）：{e}")
        return None

    def _ai_ok(self) -> None:
        if self._ai_down:
            self._ai_down = False
            self._safe_log("info", "AI 写稿恢复正常")

    def _finish(self, row: dict[str, Any], outcome: str, text: str, note: str,
                target: dict[str, Any] | None = None) -> bool:
        """AI 写好后只改稿子、状态、原因（去向在调 AI 前已经占好，这一步不会撞唯一键）。target 是占好的回复目标（None＝一级评论）。
        条件更新带 status = 'pending'、去向和原因没变：改到 0 行说明使用者同时动了这一行（删了、换电脑、改参数改回重写），
        丢掉这次的稿子（AI 次数照算，不退回）。"""
        kind, target_id = ("reply", str(target["comment_id"])) if target is not None else ("comment", "")
        if outcome == "ok":
            status = "approved" if row["auto_send"] else "drafted"
            return self.store.finish_draft(row["id"], status, kind, target_id, row["reason"], content=text, reason=note)
        return self.store.finish_draft(row["id"], "flagged", kind, target_id, row["reason"], reason=text)

    def run_forever(self, stop: threading.Event, interval: float = 5.0) -> None:
        try:
            self.clean_materials()                      # 启动时清一次素材残留
        except Exception as e:
            self._safe_log("error", f"清理素材临时目录出错：{e}")
        while not stop.is_set():
            try:
                self.tick()
            except Exception as e:                      # 后台线程不能因为一次出错就退出（数据库短暂不可用也一样）
                self._safe_log("error", f"评论博主后台任务出错：{e}")
            stop.wait(interval)

    # ---- 评论结果 ----

    def comment_result(self, helper: dict[str, Any], comment_id: int, outcome: str,
                       detail: str = "") -> dict[str, Any]:
        if outcome not in OUTCOMES:
            raise ActionError(f"不认识的结果：{outcome}")
        row = self.store.get_comment(comment_id)
        if row is None or row["helper_id"] != helper["id"]:
            return {"ignored": True}
        now = self._now()
        detail = (detail or "").strip()[:200]
        fields: dict[str, Any]
        if outcome == "sent":
            to, fields = "sent", {"reason": "", "sent_at": now, "verified_at": now}
        elif outcome == "sent_unverified":
            # B站执行者的 detail 写明了原因（被审核／仅自己可见／没能核对），照它写；视频号、抖音沿用原来的固定文字
            own_reason = detail if detail and helper.get("exec_kind") not in (None, "wechat_pc", "server_douyin") else ""
            to, fields = "sent", {"reason": own_reason or UNVERIFIED_REASON, "sent_at": now}
        elif outcome == "failed":
            if row["kind"] == "reply" and detail.startswith(REPLY_GONE_PREFIX) and row["status"] == "sending":
                # 要回复的评论被删了（设计 5.4）：先从视频的回复候选里删掉它（条件更新，只删这一条），再把这一行退回
                # pending 换人重写（重写时按 5.2 第 5 条换人；没人可换时主行在比例低于 100 改发一级评论、否则跳过）。
                # 候选每次少一条，不会无限循环
                self.store.drop_candidate(row["video_id"], row["reply_comment_id"])
                if self.store.reply_gone_repick(comment_id, REPLY_REPICK):
                    self.log("info", f"评论 {comment_id} 要回复的评论不在了，换一个人重写")
                    return {"status": "pending"}
            to, fields = "failed", {"reason": detail or "发送失败"}
        elif outcome == "unknown":
            to, fields = "failed", {"reason": f"{UNCONFIRMED}：{detail or '超时或断线，没有拿到发送结果'}"}
        else:
            to, fields = "failed", {"reason": f"{RISK}：{detail or '评论受限或操作频繁'}"}
        changed = self.store.transition_comment(comment_id, "sending", to, **fields)
        if not changed and outcome in ("sent", "sent_unverified", "failed"):
            changed = self.store.overwrite_unconfirmed(comment_id, helper["id"], to, UNCONFIRMED, **fields)
        if outcome == "risk":                           # 评论状态已不能改，风控照样要暂停
            self._pause(helper["id"], "评论受限或操作频繁，已暂停 24 小时")
        if not changed:
            return {"ignored": True}
        return {"status": to}

    # ---- 按昵称搜博主（只放内存，5 分钟过期） ----

    def request_search(self, owner_id: int, helper_id: int, query: str) -> str:
        helper = self.store.get_helper(helper_id)
        if helper is None or helper["owner_id"] != owner_id or helper["status"] != "active":
            raise NotYours()
        sid = secrets.token_hex(8)
        with self._search_lock:
            self._prune_searches()
            self._searches[sid] = {"owner_id": owner_id, "helper_id": helper_id, "query": (query or "").strip()[:60],
                                   "created": self._now(), "dispatched": False, "state": "waiting",
                                   "accounts": [], "error": ""}
        return sid

    def _prune_searches(self) -> None:
        cutoff = self._now() - SEARCH_TTL
        for k in [k for k, v in self._searches.items() if v["created"] < cutoff]:
            del self._searches[k]

    def _has_search(self, helper_id: int) -> bool:
        with self._search_lock:
            self._prune_searches()
            return any(s["helper_id"] == helper_id and s["state"] == "waiting" and not s["dispatched"]
                       for s in self._searches.values())

    def _take_search(self, helper_id: int) -> dict[str, Any] | None:
        with self._search_lock:
            self._prune_searches()
            for sid, s in self._searches.items():
                if s["helper_id"] == helper_id and s["state"] == "waiting" and not s["dispatched"]:
                    s["dispatched"] = True
                    return {"kind": "search", "search_id": sid, "query": s["query"]}
        return None

    def search_result(self, helper: dict[str, Any], search_id: str, accounts: list[dict[str, Any]],
                      error: str = "") -> None:
        with self._search_lock:
            s = self._searches.get(search_id)
            if s is None or s["helper_id"] != helper["id"] or s["state"] != "waiting":
                return
            if error:
                s["state"], s["error"] = "error", str(error)[:200]
            else:
                s["state"] = "done"
                s["accounts"] = [{"username": str(a.get("username") or ""), "nickname": str(a.get("nickname") or "")}
                                 for a in (accounts or [])[:20] if a.get("username")]

    def search_state(self, owner_id: int, search_id: str, *, any_owner: bool = False) -> dict[str, Any]:
        with self._search_lock:
            self._prune_searches()
            s = self._searches.get(search_id)
            if s is None:
                return {"state": "expired", "accounts": [], "error": ""}
            if s["owner_id"] != owner_id and not any_owner:
                raise NotYours()
            return {"state": s["state"], "accounts": list(s["accounts"]), "error": s["error"]}
