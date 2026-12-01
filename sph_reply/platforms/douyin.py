"""抖音创作者中心（creator.douyin.com）客户端。

和视频号的 ChannelsClient 同一套接口（nickname、finder_username、list_posts、list_comments、reply、
import_session、export_session、check_login、ping），service.sync／send 不用改。
接口、字段、分页都来自 对真号的采样（docs/research/2026-11-12-platform-samples.md），
这些是创作者中心网页自己用的内部接口，没有官方文件，改版时可能失效。

- 读（作品列表、评论列表、自己是谁）：纯 HTTP（requests，只带会话 cookie，trust_env=False）；
  失败一次（网络错误、看不懂的回应）就回落到浏览器页面里的 fetch，再失败才报错。
  登录失效和要验证不回落（回落也是同一个结果，还多打一次平台）。
- 写（回复）：一律走浏览器页面里的 fetch（签名由页面自己的 JS 处理）：BrowserPool.page("douyin:<uid>")。
- 开关 sync.reply_sub_comments 关着时，读评论只读顶层：list_comments 给的 levelTwoComment 是空的（map_comment 本身给空，开关打开时才由 _attach_threads 填上楼中楼）。
  楼中楼另用 list_replies 读： 那个接口连页面自己都回 status_code 4（裁决 31），
  所以只在要判断「是谁回的」时才读，读不全一律当看不到。
  开关打开时，list_comments 读完顶层后按额度（每分钟 THREAD_READS_PER_MINUTE 串）和内存缓存读楼中楼，
  给一级评论带 repliesRead／repliesError／repliesDeferred，别人写的楼中楼追加成行；只走纯 HTTP，不开浏览器。
  「回复发出去了没有」仍靠两样：回复接口自己的回应，或这条评论的回复数加了 1。
- 评论里没有明文 uid，是不是号主自己的评论靠 is_author：映射时把这类评论的 username 换成号主的 uid，
  过滤规则（filters.is_self）才认得出，不会回复自己。
- 回复发出去之后的任何不确定（页面断了、回应看不懂、回读看不到）都抛 code=None 的 ChannelsError：
  service 记「结果未确认」交给人，不自动重发。回读期间的任何错误（含登录失效）也当作不确定，
  因为那时回复可能已经发出，不能让它落回「没发出去、可以重发」。
"""
from __future__ import annotations

import copy
import json
import logging
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator
from urllib.parse import urlencode

import requests

from ..browser.cdp import BrowserError
from ..browser.pool import BrowserBusy, reduced_ua
from ..client import (AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, IncompleteReplies,
                      NeedsManualCheck, RepliesUnreadable, RiskControl)
from .browser_key import douyin_browser_key
from .login import profile_name

log = logging.getLogger(__name__)

ORIGIN = "https://creator.douyin.com"
AID = "2906"
HOME = ORIGIN + "/creator-micro/interactive/comment"      # 评论管理页：当 Referer，也是写之前要先打开的页面
ITEM_LIST = "/aweme/v1/creator/item/list/"
COMMENT_LIST = "/aweme/v1/creator/comment/list/"
COMMENT_REPLY = "/aweme/v1/creator/comment/reply/"
# 楼中楼：页面点「查看N条回复」发的。页面代码写的是不带斜杠，请求库会补上结尾斜杠（抓页面自己的请求核对）；
# 不带斜杠会先被 301，页面里自动加的签名就对不上了。不带 item_id；每页 10 条，翻页用偏移量（每次加 10），和页面一样
COMMENT_REPLY_LIST = "/aweme/v1/creator/comment/reply/list/"
REPLY_PAGE = 10
REPLY_MAX_PAGES = 10                                          # 楼中楼最多翻几页（100 条）；还没完就当读不全
USER_INFO = "/web/api/media/user/info/"
# 作品的播放、赞、收藏、转发：作品列表接口（ITEM_LIST）只给评论数，这几个数用作品管理「作品详情」页自己的接口读
# （页面的 prefetch 配置写着 /web/api/creator/item/mget、fields 和 Agw-Js-Conv: str 头）。 用本机采样会话核对：
# 纯 HTTP 带 cookie 就能读、不用签名；ids 是 item_id_plain（逗号分隔），回 items[].id 和 items[].metrics，
# 带这个头时 id、计数都是字符串。样本 tests/fixtures/platforms/douyin-metrics.json
ITEM_METRICS = "/web/api/creator/item/mget"
METRIC_KEYS = (("view_count", "readCount"), ("like_count", "likeCount"), ("favorite_count", "favCount"),
               ("share_count", "forwardCount"))
# 但 item/mget 的数是平台离线算的（同一个回应里有 metrics_offline_update_time），新作品的播放常是 0。作品管理页自己的
# 作品列表 janus work_list 的 aweme_list[].statistics 是实时的（play_count、digg_count、collect_count、share_count），
#  用本机采样会话核对：纯 HTTP、不用签名，aweme_id 就是 item_id_plain。两边都读到时以它为准。
# 样本 tests/fixtures/platforms/douyin-worklist.json
WORK_LIST = "/janus/douyin/creator/pc/work_list"
WORK_KEYS = (("play_count", "readCount"), ("digg_count", "likeCount"), ("collect_count", "favCount"),
             ("share_count", "forwardCount"))
WORK_PAGES = 3                      # 作品管理列表最多翻几页（每页 PAGE_COUNT 个）找同步的作品；找齐了就停
METRICS_TTL = 300.0                 # 秒：同步 15 秒一轮，这几个数不用那么新，五分钟最多问平台一次（有新作品时马上问）
METRICS_RETRY = 60.0                # 秒：读失败后隔多久再试
METRICS_BATCH = 20                  # 一次问几个作品
# 补发布时间：库里掉出最新 sync.max_posts 条的作品，低频往后翻作品列表（ITEM_LIST）把发布时间补上
# （设计 docs/superpowers/specs/2026-11-18-douyin-post-time-backfill-design.md）
BACKFILL_PAGES = 3                  # 一次最多翻几页（同步拿着引擎的锁，不能翻太久）
BACKFILL_GAP = 1.0                  # 秒：页与页之间停一下
BACKFILL_CONTINUE = 600.0           # 秒：一趟没翻完，隔多久从上次的位置接着翻
BACKFILL_EVERY = 6 * 3600.0         # 秒：一趟翻完了，隔多久才开下一趟（还有要找的作品时）
BACKFILL_RETRY = 1800.0             # 秒：读失败后隔多久从原位置再试
RECOVER_EVERY = 600.0               # 秒：HTTP 读到「登录失效」时，最多这么久用浏览器自己的 cookie 自救一次
# 从浏览器拿回来的 cookie 只留这些字段（Storage.getCookies 还带 size、session 这类只读的）
BROWSER_COOKIE_FIELDS = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")
USER_AGENT = reduced_ua("109")                            # 服务器上的 Chrome 109，去掉 HeadlessChrome

PAGE_COUNT = "20"
LOGIN_CODES = (8,)                                        # status_code 8＝用户未登录（采样核对过）
# 判风控只看结构化信号，不在整段回应文字里找词：评论内容、回复内容里的「滑块」「captcha」都是用户写的
RISK_KEYS = ("verify_required", "captcha", "verify_center", "verify_ticket")     # 回应顶层键
RISK_PAGE_MARKERS = ("captcha", "verifycenter", "verify_center", "verify_required")   # 非 JSON 的验证页
THREAD_READS_PER_MINUTE = 20                              # 开了「回楼中楼」后，每个号每个窗口最多读几串楼中楼
THREAD_WINDOW = 60.0                                      # 秒：额度的固定窗口
THREAD_RETRY_AFTER = 3600.0                               # 秒：读失败的楼中楼，回复数没变时隔多久才再试
READBACK_DELAYS = (2.0, 4.0)                              # 发完后隔多久重读一次评论列表
CST = timezone(timedelta(hours=8))

LOGIN_LOST = "抖音登录已失效，请重新扫码"
LOGIN_REDIRECT = "抖音登录已失效（被带到了登录页），请重新扫码"
RISK_TEXT = "抖音要求验证（滑块或短信），需要在抖音创作者中心里手动处理"
NOT_SENT = -2                                             # 本地就没发出去（浏览器忙、起不来）的错误码
OWNER_REPLIED_TEXT = "已经回复过（号主在抖音里回过这条评论），这次没发"
NO_BASELINE_TEXT = "发送前读不到这条评论现在的回复数，为免重复回复，这次没发"
SUB_GONE_TEXT = "这条楼中楼找不到了（可能被删除），这次没发"
BUSY_TEXT = "浏览器正忙，稍后再试"
UNCONFIRMED_TEXT = ("回复请求发出了，但没能确认抖音收到。抖音无法自动核对，请到抖音里查看这条评论有没有回复，"
                    "确认没发出再重发")


def replied_unread_text(why: str) -> str:
    """评论已经有回复、楼中楼又读不全：不发、转人工的说法（和 service.replied_elsewhere_msg 带原因时一样）。"""
    return f"这条已经有回复，读不到是谁回的（{why.strip()[:60] or '读取失败'}），请到抖音里查看"


# ---------------------------------------------------------------- 映射

ZH_DATE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})(?::(\d{2}))?")


def parse_time(value: Any) -> int:
    """秒级时间戳。认秒、毫秒（数字或数字串），也认日期字符串（ISO、带 Z、`2025-11-11 03:20:00`；没写时区按东八区），
    和中文写法（抖音作品列表的「发布于2023年04月21日 23:01」，东八区）。认不出是 0。"""
    if value is None or isinstance(value, bool):
        return 0
    text = str(value).strip()
    if re.fullmatch(r"\d{9,}", text):
        n = int(text)
        return n // 1000 if n >= 10 ** 11 else n
    if not text:
        return 0
    zh = ZH_DATE.search(text)
    if zh:
        try:
            return int(datetime(*(int(x or 0) for x in zh.groups()), tzinfo=CST).timestamp())
        except ValueError:                 # 没有这一天
            return 0
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return 0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=CST)
    return int(moment.timestamp())


def to_count(value: Any) -> int:
    """计数。抖音有的计数是字符串（digg_count、reply_count），有的是数字。"""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def reply_count_of(value: Any) -> int | None:
    """评论的回复数；没给或看不懂返回 None（不知道），不当成 0——当成 0 就会以为没人回过、直接发。"""
    if isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None            # 负数也看不懂：不当成 0


def map_post(raw: dict[str, Any]) -> dict[str, Any]:
    """抖音作品 → service 认得的作品。exportId 用加密形态的 item_id（评论接口只认它）。"""
    cover = str(raw.get("cover_image_url") or "")
    return {
        "exportId": str(raw.get("item_id") or ""),
        "itemIdPlain": str(raw.get("item_id_plain") or ""),
        "createTime": parse_time(raw.get("create_time")),
        "commentCount": to_count(raw.get("comment_count")),
        "desc": {"description": str(raw.get("title") or ""),
                 "media": [{"coverUrl": cover}] if cover else []},
        "link": str(raw.get("item_link") or ""),
    }


def _expiry(value: Any) -> int | None:
    """cookie 的到期时间（秒）；会话 cookie（没有、≤0、看不懂）是 None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return int(value)


def map_metrics(raw: dict[str, Any]) -> dict[str, int]:
    """item/mget 里一个作品 → {readCount, likeCount, favCount, forwardCount}。没给或看不懂的不放：
    同步就沿用库里原来的数，不会因为一次没读到就把播放量写成 0。"""
    metrics = raw.get("metrics") if isinstance(raw, dict) else None
    if not isinstance(metrics, dict):
        return {}
    out: dict[str, int] = {}
    for src, dst in METRIC_KEYS:
        n = reply_count_of(metrics.get(src))       # 同一套：字符串数字认，看不懂是 None
        if n is not None:
            out[dst] = n
    return out


def map_work_stats(raw: dict[str, Any]) -> dict[str, int]:
    """作品管理列表（WORK_LIST）里一个作品 → {readCount, likeCount, favCount, forwardCount}。没给或看不懂的不放。"""
    stats = raw.get("statistics") if isinstance(raw, dict) else None
    if not isinstance(stats, dict):
        return {}
    out: dict[str, int] = {}
    for src, dst in WORK_KEYS:
        n = reply_count_of(stats.get(src))
        if n is not None:
            out[dst] = n
    return out


def map_comment(raw: dict[str, Any], self_uid: str = "", self_nickname: str = "") -> dict[str, Any]:
    """抖音顶层评论 → service 认得的评论（键名沿用视频号的，过滤、分类、拟稿都不用改）。

    is_author（评论人就是作者本人）的评论：username 换成号主的 uid、昵称换成号主昵称，
    filters.is_self 才认得出是自己发的。其余评论的 username 是平台给的加密 user_id。
    levelTwoComment 在这里是空的（开关打开时同步再由 _attach_threads 填上楼中楼；平时楼中楼另外用 list_replies 读）；replyCount 是回复数，回读核对要用，
    没给或看不懂时是 None（service 当「不知道有没有回复」转人工，reply 当读不到基准不发）。
    authorId／replyToUserId 是原始的作者 id 和「回给谁」的 id，给楼中楼行（sub_comment_rows）按人认回复用。"""
    user = raw.get("user_info") if isinstance(raw.get("user_info"), dict) else {}
    username = str(user.get("user_id") or "")
    author_id = username  # 原始作者 id：号主的也不换成 self_uid，楼中楼按人认「回给谁」用
    reply_to = raw.get("reply_to_user_info") if isinstance(raw.get("reply_to_user_info"), dict) else {}
    nickname = str(user.get("screen_name") or "")
    is_author = raw.get("is_author") is True
    if is_author and self_uid:
        username = self_uid
        nickname = self_nickname or nickname
    images = []
    for img in raw.get("image_list") or []:
        urls = img.get("url_list") if isinstance(img, dict) else None
        if isinstance(urls, list) and urls:
            images.append(str(urls[0]))
    return {
        "commentId": str(raw.get("comment_id") or ""),
        "commentNickname": nickname,
        "username": username,
        "commentContent": str(raw.get("text") or ""),
        "commentCreatetime": parse_time(raw.get("create_time")),
        "commentLikeCount": to_count(raw.get("digg_count")),
        "commentHeadurl": str(user.get("avatar_url") or ""),
        "levelTwoComment": [],
        "replyCount": reply_count_of(raw.get("reply_count")),
        "isAuthor": is_author,
        "images": images,
        "authorId": author_id,
        "replyToUserId": str(reply_to.get("user_id") or ""),
    }


def owner_replies_to(subs: list[dict], author_id: str, since: int, self_uid: str) -> list[dict]:
    """楼中楼 subs 里，号主在 since 时间（含）之后回给 author_id 那个人的那些条（逐条复制）。

    抖音楼中楼只能按「人 + 时间」认回过没有，认不准时宁可少回，保底两条：
    号主那条没有「回给谁」（replyToUserId 为空），算回给这串里它之前所有人；
    被回的人自己没有作者 id（author_id 为空），号主之后写的任何一条都算回过他。
    号主那条时间认不出（0）时算在 S 之后，宁可少回。
    号主＝isAuthor 为真，或 self_uid 非空且 username == self_uid。
    """
    out = []
    for s in subs:
        owner = s.get("isAuthor") is True or (bool(self_uid) and s.get("username") == self_uid)
        if not owner:
            continue
        to = s.get("replyToUserId") or ""
        if author_id and to and to != author_id:
            continue
        t = int(s.get("commentCreatetime") or 0)
        if t and t < since:      # t 为 0＝时间认不出，算在 S 之后（宁可少回）
            continue
        out.append(dict(s))
    return out


def sub_comment_rows(root: dict, subs: list[dict], complete: bool, self_uid: str) -> list[dict]:
    """把一串楼中楼 subs（已 map_comment）变成评论行：别人写的每一条一行，号主写的不成行。

    行里 rootCommentId 指向一级评论 root，targetUserId 是这条的作者 id，
    levelTwoComment 是号主之后回给这个人的楼中楼（见 owner_replies_to）。
    complete（这一串读全了）时 replyCount 是号主回过的条数并带 repliesRead；
    没读全时 replyCount 为 None，不能据此判断「号主没回过」。没有 commentId 的跳过。
    """
    rows = []
    for s in subs:
        if s.get("isAuthor") is True or (self_uid and s.get("username") == self_uid):
            continue
        if not s.get("commentId"):
            continue
        author_id = s.get("authorId") or ""
        mine = owner_replies_to(subs, author_id, int(s.get("commentCreatetime") or 0), self_uid)
        row = dict(s, rootCommentId=root["commentId"], targetUserId=author_id, levelTwoComment=mine,
                   replyCount=len(mine) if complete else None)
        if complete:
            row["repliesRead"] = True
        rows.append(row)
    return rows


# ---------------------------------------------------------------- 回应判断

def _is_risk(body: dict[str, Any]) -> bool:
    """JSON 回应里的验证信号：status_msg 恰好是 verify_required，或顶层有 verify_required／captcha 之类的键。
    status_code 是 0 的绝不是风控（回应里可能回显用户写的内容）。"""
    if body.get("status_code") == 0:
        return False
    msg = str(body.get("status_msg") or "").strip().lower()
    return msg == "verify_required" or any(body.get(k) for k in RISK_KEYS)


def _is_risk_page(text: str) -> bool:
    head = text.lstrip()[:3000].lower()
    return head.startswith("<") and any(m in head for m in RISK_PAGE_MARKERS)


def _looks_like_login_page(text: str) -> bool:
    head = text.lstrip()[:2000].lower()
    return head.startswith("<") and ("login" in head or "登录" in head or "passport" in head)


def _json_dict(text: str) -> dict[str, Any] | None:
    try:
        body = json.loads(text)
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _risk(status_code: Any = None) -> RiskControl:
    return RiskControl(RISK_TEXT, code=status_code if isinstance(status_code, int) and status_code != 0 else -1)


def _status_msg(body: dict[str, Any]) -> str:
    return str(body.get("status_msg") or "").strip()[:100]


@dataclass
class _Thread:
    """一串楼中楼上次读的结果（内存缓存）。count 是读的时候一级评论的回复数。"""
    count: int
    subs: list[dict]
    complete: bool
    failed: bool
    error: str
    read_at: float


class DouyinClient:
    platform = "douyin"         # service／引擎按它查平台能力表（thread_readback 等）

    def __init__(self, pool: Any = None, http: requests.Session | None = None, *,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> None:
        """pool：BrowserPool（写，以及读失败时的回落；None＝只有 HTTP）。http、clock 只给测试用。"""
        self.pool = pool
        self.http = http or requests.Session()
        self.http.trust_env = False                 # 不读系统代理等环境设置
        self._sleep = sleep
        self._clock = clock
        self._metrics: dict[str, dict[str, int]] = {}     # item_id_plain → map_metrics 的结果（上次读到的）
        self._metrics_due = 0.0                           # 到这个时刻（clock）才重读
        self._metrics_retry_at = 0.0                      # 读失败后，到这个时刻之前不再试
        self._recover_at = 0.0                            # 到这个时刻之前不再用浏览器的 cookie 自救
        self._bf_due = 0.0                                # 补发布时间：到这个时刻（clock）之前不翻
        self._bf_cursor = ""                              # 这一趟翻到哪了（"" ＝下一次从最新作品开始新的一趟）
        self._bf_pass: set[str] = set()                   # 这一趟开始时要找的作品
        self._bf_seen: set[str] = set()                   # 这一趟里见到过的作品（要找的那些）
        self._bf_gone: set[str] = set()                   # 不再找的：一整趟都没见到，或见到了时间认不出
        self.reply_sub_comments = False                   # 开关 sync.reply_sub_comments（configure 设）
        self._threads: dict[str, dict[str, _Thread]] = {}     # 作品 id → 一级评论 id → 楼中楼缓存
        self._thread_window_at: float | None = None       # 当前额度窗口的开始时刻（clock）
        self._thread_reads = 0                            # 当前窗口里读过的串数
        self._cookies: list[dict[str, Any]] = []
        self._profile = ""
        self._uid = ""
        self._nickname = ""

    def configure(self, cfg: dict[str, Any]) -> None:
        """读这个号的设置：sync.reply_sub_comments 恰好是 True 才算开；缺键、不是 dict 都当关。"""
        sync = cfg.get("sync") if isinstance(cfg, dict) else None
        self.reply_sub_comments = isinstance(sync, dict) and sync.get("reply_sub_comments") is True

    # ---- 身份与会话 ----

    @property
    def nickname(self) -> str:
        return self._nickname               # 不联网：引擎每秒都会读

    @property
    def finder_username(self) -> str:
        """抖音 uid（供 is_self 用）。扫码登录存下的会话只有 cookie 和资料夹，第一次要用时问平台一次。
        问不到就抛错（宁可这次同步失败，也不在不知道自己是谁的情况下把自己的评论当成别人的去回复）。"""
        self._ensure_identity()
        return self._uid

    def import_session(self, state: dict[str, Any]) -> None:
        """只设定状态，不联网；要确认有效请接着 check_login()。"""
        cookies = state.get("cookies")
        self._cookies = [dict(c) for c in cookies if isinstance(c, dict)] if isinstance(cookies, list) else []
        for c in self._cookies:
            if c.get("name"):
                self.http.cookies.set(str(c["name"]), str(c.get("value") or ""),
                                      domain=str(c.get("domain") or ".douyin.com"), path=str(c.get("path") or "/"),
                                      expires=_expiry(c.get("expires")))
        self._profile = str(state.get("profile") or "")
        self._uid = str(state.get("uid") or state.get("finder_username") or "")
        self._nickname = str(state.get("nickname") or "")

    def export_session(self) -> dict[str, Any]:
        """目前的登录状态（可存进数据库）。内含 cookie，呼叫端要加密后才能保存。"""
        return {"cookies": self._fresh_cookies(), "profile": self._profile, "uid": self._uid, "nickname": self._nickname}

    def _fresh_cookies(self) -> list[dict[str, Any]]:
        """扫码存下的 cookie，值和到期时间换成 HTTP 会话里现在的（读的时候平台用 Set-Cookie 刷新过的）。
        按名字＋域＋路径对（同名不同域的不会拿错）；会话里没有到期时间的，保留存下的那个。"""
        jar = {(c.name, c.domain, c.path): c for c in self.http.cookies if c.value is not None}
        out = []
        for c in self._cookies:
            have = jar.get((c.get("name"), str(c.get("domain") or ".douyin.com"), str(c.get("path") or "/")))
            if have is None:
                out.append(dict(c))
                continue
            fresh = {**c, "value": have.value}
            if have.expires is not None:
                fresh["expires"] = have.expires
            out.append(fresh)
        return out

    def _take_browser_cookies(self, page: Any) -> None:
        """浏览器用过之后，把它手上抖音的、比我们新的 cookie 拿回来（页面里的请求也会让平台刷新 cookie）：
        之后的 HTTP 读、存回库、下次开浏览器都用新的，不再拿旧值去盖浏览器。只认到期时间比我们晚的
        （刷新过的会往后延；没有到期时间的会话 cookie 分不出新旧，不拿），我们没有的就加上。拿不到就算了。"""
        try:
            self._merge_browser_cookies(page.cookies(), force=False)
        except Exception:  # noqa: BLE001 —— 只是顺手同步，绝不能抛：发完回复之后抛错会被当成「没发出去」
            return

    def _merge_browser_cookies(self, got: Any, *, force: bool) -> None:
        """浏览器的抖音 cookie 并进来（HTTP 会话和要存回库的那份）。force=False 只拿比我们新的；
        force=True（浏览器确认还登着、我们这边已失效）全拿，会话 cookie 也拿。"""
        mine = {(c.name, c.domain, c.path): c for c in self.http.cookies}
        for c in got if isinstance(got, list) else []:
            if not isinstance(c, dict) or not c.get("name"):
                continue
            domain = str(c.get("domain") or "")
            if domain.lstrip(".") != "douyin.com" and not domain.endswith(".douyin.com"):
                continue
            path = str(c.get("path") or "/")
            expires = _expiry(c.get("expires"))
            have = mine.get((str(c["name"]), domain, path))
            if have is not None:
                if have.value == c.get("value"):
                    continue
                if not force and (expires is None or expires <= (have.expires or 0)):
                    continue
            keep = {k: c[k] for k in BROWSER_COOKIE_FIELDS if k in c}
            self.http.cookies.set(str(c["name"]), str(c.get("value") or ""), domain=domain, path=path, expires=expires)
            for i, old in enumerate(self._cookies):
                if (old.get("name"), str(old.get("domain") or ".douyin.com"), str(old.get("path") or "/")) == \
                        (c["name"], domain, path):
                    self._cookies[i] = keep
                    break
            else:
                self._cookies.append(keep)

    def check_login(self) -> None:
        """确认登录仍有效。失效抛 AuthExpired，网络或其他错误抛 ChannelsError。
        平台要验证说明号还登着，不当作失效。"""
        try:
            self._ensure_identity(force=True)
        except RiskControl:
            pass

    def ping(self) -> None:
        self._get(USER_INFO, {})            # 要验证（RiskControl）照常往外抛：引擎要知道

    def _ensure_identity(self, force: bool = False) -> None:
        if self._uid and not force:
            return
        body = self._get(USER_INFO, {})
        user = body.get("user") if isinstance(body.get("user"), dict) else {}
        uid = str(user.get("uid") or "").strip()
        if not uid or uid in ("0", "null", "None"):
            raise AuthExpired(LOGIN_LOST)
        if self._uid and uid != self._uid:
            raise AuthExpired("这份登录属于另一个抖音号，请用这个号重新扫码")
        self._uid = uid
        self._nickname = str(user.get("nickname") or self._nickname)

    # ---- 读 ----

    def _headers(self) -> dict[str, str]:
        return {"User-Agent": USER_AGENT, "Referer": HOME, "Accept": "application/json, text/plain, */*"}

    def _read_body(self, status: int, text: str, location: str = "") -> dict[str, Any]:
        """读接口的回应整理成 dict。登录失效 → AuthExpired，要验证 → RiskControl，其余看不懂的 → ChannelsError。"""
        if 300 <= status < 400:
            if re.search(r"login|passport", location, re.I):
                raise AuthExpired(LOGIN_REDIRECT)
            raise ChannelsError(f"抖音返回了跳转（{status}）")
        if status == 401:
            raise AuthExpired(LOGIN_LOST)
        body = _json_dict(text)
        if body is None:
            if _is_risk_page(text):
                raise _risk()
            if status < 500 and _looks_like_login_page(text):
                raise AuthExpired(LOGIN_REDIRECT)
            raise ChannelsError(f"抖音返回的不是 JSON（HTTP {status}）")
        if _is_risk(body):
            raise _risk(body.get("status_code"))
        code = body.get("status_code")
        if code in LOGIN_CODES:
            raise AuthExpired(LOGIN_LOST)
        if code not in (0, None):
            raise ChannelsError(f"抖音返回错误 {code}：{_status_msg(body)}", code=code if isinstance(code, int) else None)
        return body

    def _http_get(self, path: str, params: dict[str, Any], headers: dict[str, str] | None = None) -> dict[str, Any]:
        try:
            resp = self.http.get(ORIGIN + path, params=params, headers={**self._headers(), **(headers or {})},
                                 timeout=30, allow_redirects=False)
            status, text = int(resp.status_code), str(resp.text or "")
            location = str((resp.headers or {}).get("Location") or "")
        except requests.RequestException as e:
            raise ChannelsError(f"网络错误 {path}：{type(e).__name__}") from e
        return self._read_body(status, text, location)

    def _page_get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        url = ORIGIN + path + ("?" + urlencode(params) if params else "")
        try:
            with self._page() as page:
                self._open_home(page)
                result = page.fetch(url, "GET")
        except BrowserBusy as e:
            # 读路径：不带错误码（带了引擎会当成「后台报了看不懂的错误码」去问登录，把浏览器忙误判成登录失效）
            raise BrowserBusyError(BUSY_TEXT) from e
        except BrowserError as e:
            raise ChannelsError(f"浏览器读取失败：{type(e).__name__}") from e
        return self._read_body(int(result.get("status") or 0), str(result.get("text") or ""))

    def _get(self, path: str, params: dict[str, Any], *, fallback: bool = True) -> dict[str, Any]:
        """读：先纯 HTTP，失败一次回落到页面里的 fetch。登录失效时先试一次浏览器自己的 cookie（_recover_from_browser），
        救回来了用新 cookie 再读一次；要验证不回落。fallback=False：平台错误码、网络错误直接往外抛，不开浏览器。"""
        params = {**params, "aid": AID}
        try:
            return self._http_get(path, params)
        except AuthExpired:
            if not self._recover_from_browser():
                raise
            return self._http_get(path, params)
        except RiskControl:
            raise
        except ChannelsError as first:
            if self.pool is None or not fallback:
                raise first
        return self._page_get(path, params)

    def _recover_from_browser(self) -> bool:
        """HTTP 读到「登录失效」：这个号的浏览器资料夹里可能还有更新的登录（页面自己续过，HTTP 这边还是旧的）。
        打开浏览器时不写我们的 cookie（写了就把它的新 cookie 盖掉了），在页面里问一次「我是谁」：
        还登着、还是这个号，就把浏览器的抖音 cookie 全拿过来，返回 True；也失效、是别的号、浏览器忙或开不了，
        返回 False（照旧当登录失效）。十分钟最多试一次（真掉线时不反复开浏览器）。只用于读，回复的路不变。
        不知道自己的 uid 就不试（认不出浏览器里登的是不是同一个号）。开了浏览器却没救回来，就把它关掉：
        留在池里的是个掉线的浏览器，重新扫码后新 cookie 写不进去（只在启动时写），第一条回复又会「登录已失效」。"""
        now = self._clock()
        if self.pool is None or not self._uid or now < self._recover_at:
            return False
        self._recover_at = now + RECOVER_EVERY
        key = self._browser_key()                      # 有 uid：douyin:<uid>，和 _page() 同一个
        profile = self._profile or profile_name("douyin", self._uid)
        opened, got = False, None
        try:
            with self.pool.page(key, self.pool.profile_root / profile, cookies=None) as page:
                opened = True
                self._open_home(page)
                result = page.fetch(ORIGIN + USER_INFO + "?" + urlencode({"aid": AID}), "GET")
                body = self._read_body(int(result.get("status") or 0), str(result.get("text") or ""))
                user = body.get("user") if isinstance(body.get("user"), dict) else {}
                uid = str(user.get("uid") or "").strip()
                if uid == self._uid:
                    got = page.cookies()
        except (ChannelsError, BrowserError):
            got = None
        try:
            if got is not None:
                self._merge_browser_cookies(got, force=True)
                return True
        except Exception:  # noqa: BLE001 - 拿不进来就当没救回来
            pass
        if opened:
            try:
                self.pool.close(key)
            except Exception:  # noqa: BLE001 - 关不掉也只是少一次清理，照旧当登录失效
                pass
        return False

    def list_posts(self, page_size: int = 20, max_pages: int = 10) -> list[dict[str, Any]]:
        posts: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(max_pages):
            body = self._get(ITEM_LIST, {"cursor": cursor})
            for raw in body.get("item_info_list") or []:
                if isinstance(raw, dict) and raw.get("item_id"):
                    posts.append(map_post(raw))
            nxt = str(body.get("cursor") or "")
            if len(posts) >= page_size or not body.get("has_more") or not nxt or nxt == cursor:
                break
            cursor = nxt
        posts = posts[:page_size]
        self._attach_metrics(posts)
        return posts

    def _attach_metrics(self, posts: list[dict[str, Any]]) -> None:
        """给作品补上播放、赞、收藏、转发：item/mget（ITEM_METRICS）打底，作品管理列表（WORK_LIST，实时）盖上。
        五分钟最多读一次，有没读过的作品时马上读；只走 HTTP（不为这几个数开浏览器、和发回复抢页面）。
        读不到不影响同步：两个都读不到，这次的作品就沿用上次的数（第一次就不带），一分钟后再试；只读到一个，
        用读到的那个，另一个沿用上次的（作品管理列表读不到时不退回 mget 的离线旧数），也是一分钟后再试。
        说没登录、要验证也一样（作品列表已经读到了；真掉线时接着读评论自然会报），不为几个统计数字让整轮同步失败。"""
        ids = list(dict.fromkeys(str(p.get("itemIdPlain") or "") for p in posts if p.get("itemIdPlain")))
        now = self._clock()
        missing = any(i not in self._metrics for i in ids)
        if ids and now >= self._metrics_retry_at and (missing or now >= self._metrics_due):
            base: dict[str, dict[str, int]] = {i: {} for i in ids}
            mget_ok = live_ok = True
            try:
                for start in range(0, len(ids), METRICS_BATCH):
                    body = self._http_get(ITEM_METRICS, {"ids": ",".join(ids[start:start + METRICS_BATCH]),
                                                         "fields": "metrics", "aid": AID},
                                          headers={"Agw-Js-Conv": "str"})
                    for raw in body.get("items") or []:
                        if isinstance(raw, dict) and str(raw.get("id") or "") in base:
                            base[str(raw["id"])] = map_metrics(raw)
            except ChannelsError:                  # 含说没登录、要验证
                mget_ok = False
            try:
                live = self._work_stats(set(ids))
            except ChannelsError:
                live_ok, live = False, {}
            if not mget_ok and not live_ok:
                self._metrics_retry_at = now + METRICS_RETRY
            else:
                old = self._metrics
                fresh: dict[str, dict[str, int]] = {}        # 平台没回的作品也记下（空的），免得每轮都问
                for i in ids:
                    if live_ok:
                        fresh[i] = {**(base[i] if mget_ok else old.get(i, {})), **live.get(i, {})}
                    else:
                        fresh[i] = {**base[i], **old.get(i, {})}
                self._metrics = fresh
                self._metrics_due = now + (METRICS_TTL if mget_ok and live_ok else METRICS_RETRY)
        for p in posts:
            p.update(self._metrics.get(str(p.get("itemIdPlain") or ""), {}))

    def _work_stats(self, ids: set[str]) -> dict[str, dict[str, int]]:
        """作品管理列表里这些作品（aweme_id＝item_id_plain）的实时计数。从最新的作品往后翻，最多 WORK_PAGES 页，
        找齐了、没有下一页、游标不前进就停。读失败抛 ChannelsError（调用方沿用上次的数）。"""
        out: dict[str, dict[str, int]] = {}
        cursor = "0"
        for _ in range(WORK_PAGES):
            body = self._http_get(WORK_LIST, {"status": "0", "count": PAGE_COUNT, "max_cursor": cursor, "aid": AID})
            for raw in body.get("aweme_list") or []:
                if isinstance(raw, dict) and str(raw.get("aweme_id") or "") in ids:
                    out[str(raw["aweme_id"])] = map_work_stats(raw)
            nxt = str(body.get("max_cursor") if body.get("max_cursor") is not None else "")
            if ids <= set(out) or not body.get("has_more") or not nxt or nxt == cursor:
                break
            cursor = nxt
        return out

    def backfill_post_times(self, missing: set[str]) -> dict[str, int]:
        """补发布时间：missing 是库里发布时间还是 0、又不在这轮最新作品里的作品（export_id＝加密 item_id），
        往后翻作品列表找它们，返回 {export_id: 秒级时间}。只走 HTTP。
        一趟＝从最新作品翻到最后一页、或要找的都找到了；一趟分几次翻：每次最多 BACKFILL_PAGES 页、页间停 BACKFILL_GAP 秒，
        没翻完隔 BACKFILL_CONTINUE 从上次的位置接着翻，翻完了隔 BACKFILL_EVERY 才开下一趟。
        一整趟都没见到的（作品删了、拿不到）和见到了时间却认不出的不再找（记在内存里，重启后重来一趟）。
        读失败（网络、看不懂的错误码）这次到此为止，隔 BACKFILL_RETRY 从原位置再试；登录失效、要验证往外抛，
        下次从这次开始的位置重翻（这次找到的时间没交出去）：登录失效隔 BACKFILL_RETRY，要验证隔 BACKFILL_EVERY
        （平台已经要求验证，别反复去撞）。"""
        now = self._clock()
        want = {m for m in missing if m} - self._bf_gone
        if not want or now < self._bf_due:
            return {}
        if not self._bf_cursor:                        # 开始新的一趟
            self._bf_pass, self._bf_seen = set(want), set()
        self._bf_due = now + BACKFILL_RETRY            # 往外抛异常时也不马上再翻；正常出口下面会改
        found: dict[str, int] = {}
        try:
            return self._backfill_pages(want, found, now)
        except Exception as e:
            self._bf_seen -= set(found)                # 游标还在这次开始的位置：下次重读到时再交出去
            if isinstance(e, RiskControl):
                self._bf_due = now + BACKFILL_EVERY
            raise

    def _backfill_pages(self, want: set[str], found: dict[str, int], now: float) -> dict[str, int]:
        """backfill_post_times 的翻页：从 _bf_cursor 往后最多翻 BACKFILL_PAGES 页，找到的放进 found。"""
        cursor = self._bf_cursor
        for page in range(BACKFILL_PAGES):
            if page:
                self._sleep(BACKFILL_GAP)
            try:
                body = self._get(ITEM_LIST, {"cursor": cursor}, fallback=False)
            except (AuthExpired, RiskControl):
                raise
            except ChannelsError as e:
                from ..service import warn_throttled      # 局部导入，避免循环导入
                warn_throttled(log, ("douyin_backfill", self._uid, type(e).__name__),
                               "补抖音作品发布时间时读作品列表失败（%s），稍后从原位置接着翻", type(e).__name__)
                self._bf_cursor, self._bf_due = cursor, now + BACKFILL_RETRY
                return found
            for raw in body.get("item_info_list") or []:
                eid = str(raw.get("item_id") or "") if isinstance(raw, dict) else ""
                if eid not in want or eid in self._bf_seen:
                    continue
                self._bf_seen.add(eid)
                t = parse_time(raw.get("create_time"))
                if t > 0:
                    found[eid] = t
                else:
                    self._bf_gone.add(eid)            # 见到了，时间认不出：不再找
            nxt = str(body.get("cursor") or "")
            end = not body.get("has_more") or not nxt or nxt == cursor
            if end or want <= self._bf_seen:
                if end:                                # 一整趟翻完：这一趟开始时就要找、却没见到的，不再找
                    self._bf_gone |= (self._bf_pass & want) - self._bf_seen
                self._bf_cursor, self._bf_due = "", now + BACKFILL_EVERY
                log.info("抖音补发布时间：这一趟翻完，这次补上 %d 条，累计 %d 条不再找", len(found), len(self._bf_gone))
                return found
            cursor = nxt
        self._bf_cursor, self._bf_due = cursor, now + BACKFILL_CONTINUE
        return found

    def list_comments(self, export_id: str, max_pages: int = 10, stop_id: str = "") -> list[dict[str, Any]]:
        """作品的评论（export_id 是加密形态的 item_id）。stop_id：读到这条评论所在的页就不再翻页。
        开关关着：只有顶层评论。开着：顶层评论之后，按额度和缓存读楼中楼，给顶层评论带标记，别人写的楼中楼追加成行。"""
        roots = self._list_top(export_id, max_pages, stop_id)
        if not self.reply_sub_comments:
            return roots
        out = list(roots)
        seen = {c["commentId"] for c in out}
        for row in self._attach_threads(export_id, roots):
            if row["commentId"] not in seen:
                seen.add(row["commentId"])
                out.append(row)
        return out

    def _list_top(self, export_id: str, max_pages: int = 10, stop_id: str = "") -> list[dict[str, Any]]:
        """作品的顶层评论（只读一级评论，不碰楼中楼）。"""
        self._ensure_identity()
        comments: list[dict[str, Any]] = []
        seen: set[str] = set()
        cursor = "0"
        for _ in range(max_pages):
            body = self._get(COMMENT_LIST, {"cursor": cursor, "count": PAGE_COUNT, "item_id": export_id,
                                            "sort": "TIME"})
            for raw in body.get("comment_info_list") or []:
                if not isinstance(raw, dict) or raw.get("level") not in (None, 1):
                    continue
                comment = map_comment(raw, self._uid, self._nickname)
                if comment["commentId"] and comment["commentId"] not in seen:
                    seen.add(comment["commentId"])
                    comments.append(comment)
            nxt = str(body.get("cursor") if body.get("cursor") is not None else "")
            if stop_id and stop_id in seen:
                break
            if not body.get("has_more") or not nxt or nxt == cursor:
                break
            cursor = nxt
        return comments

    def _take_thread_read(self) -> bool:
        """额度：固定窗口，窗口开始超过 THREAD_WINDOW 秒就重开；本窗口读过的串数不到上限才给读，并计一次。"""
        now = self._clock()
        if self._thread_window_at is None or now - self._thread_window_at > THREAD_WINDOW:
            self._thread_window_at, self._thread_reads = now, 0
        if self._thread_reads >= THREAD_READS_PER_MINUTE:
            return False
        self._thread_reads += 1
        return True

    def _read_thread(self, cid: str, count: int) -> _Thread | None:
        """读一串楼中楼（纯 HTTP，不回落浏览器）。浏览器忙＝None（当额度用完）；登录失效、要验证往外抛，不记缓存。"""
        replies: list[dict[str, Any]] = []
        now = self._clock()
        try:
            self._read_replies(cid, count, replies, fallback=False)
        except (AuthExpired, RiskControl):
            raise
        except BrowserBusyError:
            return None
        except IncompleteReplies as e:
            return _Thread(count, list(e.replies), False, False, str(e), now)
        except ChannelsError as e:
            return _Thread(count, [], False, True, str(e), now)
        except Exception as e:  # noqa: BLE001 - 意外错误也只记这一串读失败，不拖垮整次同步
            from ..service import warn_throttled      # 局部导入，避免循环导入
            warn_throttled(log, ("douyin_thread", type(e).__name__),
                           "读抖音楼中楼时遇到意外错误（%s），这一串转人工", type(e).__name__)
            return _Thread(count, [], False, True, f"读取失败：{type(e).__name__}", now)
        return _Thread(count, replies, True, False, "", now)

    def _attach_threads(self, export_id: str, roots: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """给回复数是正整数的一级评论读楼中楼（缓存、额度见上），在一级评论上带标记，返回别人写的楼中楼行。
        一级评论和行里放的都是缓存的副本，不会改到缓存。结束时这个作品的缓存只留这次列表里出现的一级评论。"""
        cache = self._threads.setdefault(export_id, {})
        rows: list[dict[str, Any]] = []
        for root in roots:
            count = root.get("replyCount")
            if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
                continue
            cid = root["commentId"]
            t = cache.get(cid)
            use = None                                          # 要用的缓存条目
            if t is not None and t.count == count and (not t.failed or self._clock() - t.read_at < THREAD_RETRY_AFTER):
                use = t
            elif self._take_thread_read():
                got = self._read_thread(cid, count)
                if got is not None:
                    cache[cid] = use = got
            if use is None:
                # 额度用完（或浏览器忙）：旧数据只照「没读全」出行，不拿它判断「号主没回过」
                root["repliesDeferred"] = True
                if t is not None and not t.failed:
                    subs = copy.deepcopy(t.subs)
                    root["levelTwoComment"] = copy.deepcopy(subs)
                    rows += sub_comment_rows(root, subs, False, self._uid)
                continue
            subs = copy.deepcopy(use.subs)
            if use.failed:
                root["repliesError"] = use.error
                continue
            root["levelTwoComment"] = copy.deepcopy(subs)
            if use.complete:
                root["repliesRead"] = True
            else:
                root["repliesError"] = use.error
            rows += sub_comment_rows(root, subs, use.complete, self._uid)
        ids = {r["commentId"] for r in roots}
        self._threads[export_id] = {k: v for k, v in cache.items() if k in ids}
        return rows

    def list_replies(self, cid: str, reply_count: int) -> list[dict[str, Any]]:
        """一条顶层评论下面的回复（楼中楼），照 map_comment 映射：号主自己的回复 username 是号主 uid。

        读完才算数：抖音报错、回应里没有回复列表、没有 has_more（不知道读完没有）、读到的比回复数少、
        翻了 REPLY_MAX_PAGES 页还没完，都抛 ChannelsError——看不全就当看不到，绝不拿半截的回复去判断「号主没回过」。
        认号主也宁可多认：回复里 is_author 不是 true/false（接口还没成功用过，字段是照顶层评论推的）就当读失败；
        昵称和号主一样的也算号主回的（误认只会少回，不会多回）。登录失效、要验证照常往外抛。"""
        self._ensure_identity()
        replies: list[dict[str, Any]] = []
        try:
            return self._read_replies(cid, reply_count, replies)
        except (AuthExpired, RiskControl, BrowserBusyError):
            raise
        except ChannelsError as e:
            # 读到一半出错：把已经读到的那部分挂在错误上（reply() 拿它判断「号主回过」，读到号主就不发）
            if not getattr(e, "replies", None):
                e.replies = list(replies)       # type: ignore[attr-defined]
            raise

    def _read_replies(self, cid: str, reply_count: int, replies: list[dict[str, Any]], *,
                      fallback: bool = True) -> list[dict[str, Any]]:
        """list_replies 的翻页本体：读到的回复边读边放进 replies（出错时调用方还拿得到读到的那部分）。
        fallback=False：读失败不回落到浏览器（开关打开后批量读楼中楼用）。"""
        seen: set[str] = set()
        offset = 0
        for _ in range(REPLY_MAX_PAGES):
            body = self._get(COMMENT_REPLY_LIST, {"cursor": str(offset), "count": str(REPLY_PAGE), "comment_id": cid},
                             fallback=fallback)
            items = body.get("comment_info_list")
            if not isinstance(items, list):
                # 接口没成功用过、回应长什么样还没见过：把有哪些键写进原因，下次照着改
                raise ChannelsError(f"抖音回应里没有回复列表（{','.join(sorted(map(str, body))[:6])}）")
            for raw in items:
                if not isinstance(raw, dict):
                    raise ChannelsError("回复列表里有看不懂的条目")      # 跳过的那条可能正是号主回的
                if not isinstance(raw.get("is_author"), bool):
                    raise ChannelsError("回复里认不出是不是号主（没有 is_author）")
                reply = map_comment(raw, self._uid, self._nickname)
                if not reply["commentId"]:
                    raise ChannelsError("回复里有一条没有 comment_id")
                if not reply["isAuthor"] and self._nickname and reply["commentNickname"] == self._nickname:
                    reply.update(isAuthor=True, username=self._uid or reply["username"])   # 同名当号主：宁可少回
                if reply["commentId"] not in seen:
                    seen.add(reply["commentId"])
                    replies.append(reply)
            if "has_more" not in body:
                raise ChannelsError("抖音回应里没有 has_more，不知道回复读完没有")
            if not body.get("has_more"):
                break
            offset += REPLY_PAGE                # 页面就是这样翻的：不看回应里的 cursor
        else:
            raise IncompleteReplies(f"回复超过 {REPLY_MAX_PAGES} 页，没读完", replies=replies)
        if len(replies) < reply_count:
            raise IncompleteReplies(f"只读到 {len(replies)} 条回复，回复数是 {reply_count}，没读全", replies=replies)
        return replies

    def _owner_replied(self, replies: list[dict[str, Any]]) -> bool:
        return any(r.get("isAuthor") or (self._uid and r.get("username") == self._uid) for r in replies)

    # ---- 写 ----

    def _browser_key(self) -> str:
        return douyin_browser_key(self._uid, self._profile)

    def release_browser(self) -> None:
        """关掉浏览器池里这个号的浏览器（重新扫码后由 AccountManager 调用：开着的那个拿的是旧登录）。没开着就没事。"""
        if self.pool is not None:
            self.pool.close(self._browser_key())

    @contextmanager
    def _page(self) -> Iterator[Any]:
        """这个号的浏览器页面。浏览器这次启动时写进去的是 HTTP 刷新过的 cookie；用完把浏览器手上更新的拿回来。"""
        if self.pool is None:
            raise ChannelsError("没有可用的浏览器", code=NOT_SENT)
        profile = self._profile or profile_name("douyin", self._uid)
        with self.pool.page(self._browser_key(), self.pool.profile_root / profile,
                            cookies=self._fresh_cookies() or None) as page:
            try:
                yield page
            finally:
                self._take_browser_cookies(page)

    @staticmethod
    def _open_home(page: Any) -> None:
        """页面里的 fetch 要在 creator.douyin.com 这个来源下才带得上 cookie、读得到回应。"""
        if not str(page.url() or "").startswith(ORIGIN):
            page.goto(HOME)

    def reply(self, export_id: str, comment: dict[str, Any], content: str, *, person_checked: bool = False) -> None:
        """回复一条顶层评论。不抛错＝确认发出去了（回复接口自己说成功，或这条评论的回复数加了 1）。

        登录失效（AuthExpired）、要验证（RiskControl）、平台明确拒绝、本地就没发出去，都是「没发出去」；
        发出请求之后的任何不确定，抛 code=None 的 ChannelsError（service 记「结果未确认」）。
        person_checked：只在人工发送、使用者到抖音里看过并确认号主没回过时为真——楼中楼读不到也照发；
        读得到（哪怕只读到一部分）而且号主回过，照样不发；读不到回复数基准也照样不发。
        楼中楼行（带 rootCommentId，sub_comment_rows 给的）走 _reply_sub：回给那条楼中楼，不看开关。"""
        self._ensure_identity()
        root = str(comment.get("rootCommentId") or "")
        if root:
            return self._reply_sub(export_id, root, comment, content, person_checked=person_checked)
        cid = str(comment.get("commentId") or "")
        if not cid:
            raise ChannelsError("缺少评论 id，没法回复", code=NOT_SENT)
        baseline = self._reply_count(export_id, cid)          # 发之前重读：库里存的回复数可能已经旧了
        if baseline is not None and baseline > 0:
            # 已经有回复：读楼中楼看是谁回的。号主回过不发；读不全（可能号主在抖音里回过）要人看过才发
            try:
                replies = self.list_replies(cid, baseline)
            except (AuthExpired, RiskControl, BrowserBusyError):
                raise
            except ChannelsError as e:
                partial = getattr(e, "replies", None)
                if isinstance(partial, list) and self._owner_replied(partial):   # 没读全，但读到的那部分里就有号主
                    raise AlreadyReplied(OWNER_REPLIED_TEXT, code=NOT_SENT) from e
                if not person_checked:
                    raise RepliesUnreadable(replied_unread_text(str(e)), code=NOT_SENT) from e
                replies = []
            if self._owner_replied(replies):
                raise AlreadyReplied(OWNER_REPLIED_TEXT, code=NOT_SENT)
        if baseline is None:
            # 读不到基准（网络错、接口错、找不到这条评论）：之后没法核对有没有发出去，发了可能重复，不发
            raise ChannelsError(NO_BASELINE_TEXT, code=NOT_SENT)
        body = json.dumps({"comment_Id": cid, "item_id": export_id, "text": content}, ensure_ascii=False)
        self._send_reply(body)          # 回应说成功也只算「收下了」，一律回读：看到回复数增加才算发出
        if self._seen_on_readback(export_id, cid, baseline):
            return
        raise NeedsManualCheck(UNCONFIRMED_TEXT)

    def _reply_sub(self, export_id: str, root: str, comment: dict[str, Any], content: str, *,
                   person_checked: bool) -> None:
        """回复一条楼中楼 S（comment 是 sub_comment_rows 给的行，root 是它所在一级评论的 id）。不抛错＝确认发出去了。

        发前：一级评论现在的回复数当基准（读不到不发），再重读这一串——读全了找不到 S 不发（SUB_GONE_TEXT）；
        号主在 S 之后回过 S 的作者（owner_replies_to，按人和时间认）不发；没读全时读到的部分里号主回过也不发，
        没有就要 person_checked 才发（读到的部分不当作「号主没回过」的依据）。S 的作者和时间优先用这次读到的。
        发后核对从严（_seen_sub_on_readback），都没看到抛 NeedsManualCheck（结果未确认，不自动重发）。
        登录失效、要验证、浏览器忙、平台明确拒绝、本地没发出，和 reply 一级评论时一样是「没发出去」。"""
        sid = str(comment.get("commentId") or "")
        if not sid:
            raise ChannelsError("缺少评论 id，没法回复", code=NOT_SENT)
        baseline = self._reply_count(export_id, root)         # 一级评论的回复数：发后重读这一串失败时的退路
        if baseline is None:
            raise ChannelsError(NO_BASELINE_TEXT, code=NOT_SENT)
        try:
            replies = self.list_replies(root, baseline)
        except (AuthExpired, RiskControl, BrowserBusyError):
            raise
        except ChannelsError as e:
            partial = getattr(e, "replies", None)
            partial = [r for r in partial if isinstance(r, dict)] if isinstance(partial, list) else []
            author_id, since = self._sub_target(partial, comment)
            if owner_replies_to(partial, author_id, since, self._uid):   # 没读全，但读到的那部分里号主就回过这个人
                raise AlreadyReplied(OWNER_REPLIED_TEXT, code=NOT_SENT) from e
            if not person_checked:
                raise RepliesUnreadable(replied_unread_text(str(e)), code=NOT_SENT) from e
            before = {str(r.get("commentId") or "") for r in partial}
        else:
            if not any(r.get("commentId") == sid for r in replies):
                raise ChannelsError(SUB_GONE_TEXT, code=NOT_SENT)
            author_id, since = self._sub_target(replies, comment)
            if owner_replies_to(replies, author_id, since, self._uid):
                raise AlreadyReplied(OWNER_REPLIED_TEXT, code=NOT_SENT)
            before = {str(r.get("commentId") or "") for r in replies}
        body = json.dumps({"comment_Id": sid, "item_id": export_id, "text": content}, ensure_ascii=False)
        self._send_reply(body)          # 回应说成功也只算「收下了」，一律回读
        if self._seen_sub_on_readback(export_id, root, baseline, before, author_id):
            return
        raise NeedsManualCheck(UNCONFIRMED_TEXT)

    @staticmethod
    def _sub_target(subs: list[dict[str, Any]], comment: dict[str, Any]) -> tuple[str, int]:
        """要回的楼中楼 S 的作者 id 和时间：这次读到了 S 就用读到的，没读到用行里存的 targetUserId、commentCreatetime。
        认不出的时间是 0（号主在这串里写的都算在 S 之后：宁可少回）。"""
        sid = str(comment.get("commentId") or "")
        for r in subs:
            if r.get("commentId") == sid:
                return str(r.get("authorId") or ""), parse_time(r.get("commentCreatetime"))
        return str(comment.get("targetUserId") or ""), parse_time(comment.get("commentCreatetime"))

    def _seen_sub_on_readback(self, export_id: str, root: str, baseline: int, before: set[str], author_id: str) -> bool:
        """回楼中楼之后核对：每隔 READBACK_DELAYS 重读这一串，出现一条发之前（before）没有的、号主回给 author_id
        的楼中楼才算发出。重读这一串成功却没看到，不算——就算一级评论回复数 +1 也不算（可能回到了别处，例如一级评论下）。
        只有重读这一串出错时，先看错误上挂着的已读部分，再退回「一级评论回复数 ≥ 基准 + 1」。
        这里的任何错误（含登录失效、要验证、意外的异常）都只算「没看到」：回复可能已经发出，不能让它变成可以重发。"""
        for delay in READBACK_DELAYS:
            self._sleep(delay)
            try:
                replies = self.list_replies(root, baseline)
            except Exception as e:  # noqa: BLE001 - 见上：发出之后什么错都不能往外抛
                if self._new_owner_reply(getattr(e, "replies", None), before, author_id):
                    return True
                try:
                    count = self._reply_count(export_id, root)
                except Exception:  # noqa: BLE001 - 同上
                    continue
                if count is not None and count >= baseline + 1:
                    return True
                continue
            if self._new_owner_reply(replies, before, author_id):
                return True
        return False

    def _new_owner_reply(self, replies: Any, before: set[str], author_id: str) -> bool:
        """replies 里有没有发之前（before）没有的、号主回给 author_id 的楼中楼。看不懂的一律当没有，绝不抛错（发出之后调用）。"""
        try:
            new = [r for r in replies if isinstance(r, dict) and r.get("commentId") not in before]
            return bool(owner_replies_to(new, author_id, 0, self._uid))
        except Exception:  # noqa: BLE001 - 发出之后：什么错都不能往外抛
            return False

    def _reply_count(self, export_id: str, cid: str) -> int | None:
        """这条评论现在的回复数；读不到、找不到返回 None。登录失效和要验证照常往外抛（这时还没发）。"""
        try:
            for c in self._list_top(export_id, stop_id=cid):
                if c["commentId"] == cid:
                    n = c["replyCount"]
                    return n if isinstance(n, int) else None        # 回复数没给：当读不到基准，不发
        except (AuthExpired, RiskControl, BrowserBusyError):
            raise
        except ChannelsError:
            pass
        return None

    def _send_reply(self, body: str) -> str:
        """发回复请求。返回 "accepted"（回应说成功：只是收下了）或 "unknown"（发出了，但回应不能说明成功与否）。"""
        sent = False
        try:
            with self._page() as page:
                self._open_home(page)
                sent = True                         # 从这里开始，任何错误都不知道平台收到没有
                result = page.fetch(ORIGIN + COMMENT_REPLY + "?" + urlencode({"aid": AID}), "POST", body,
                                    {"Content-Type": "application/json"})
        except BrowserBusy as e:
            if sent:
                return "unknown"
            raise BrowserBusyError(BUSY_TEXT, code=NOT_SENT) from e
        except BrowserError as e:
            if sent:
                return "unknown"
            raise ChannelsError(f"浏览器没能打开，回复没有发出：{type(e).__name__}", code=NOT_SENT) from e
        return self._judge_reply(int(result.get("status") or 0), str(result.get("text") or ""))

    @staticmethod
    def _judge_reply(status: int, text: str) -> str:
        if status == 401:
            raise AuthExpired(LOGIN_LOST)
        body = _json_dict(text)
        if body is None:
            if _is_risk_page(text):
                raise _risk()
            if status < 500 and _looks_like_login_page(text):      # 5xx 网关页里带登录链接不算：不知道发没发出
                raise AuthExpired(LOGIN_REDIRECT)
            return "unknown"
        if _is_risk(body):
            raise _risk(body.get("status_code"))
        code = body.get("status_code")
        if code in LOGIN_CODES:
            raise AuthExpired(LOGIN_LOST)
        if code == 0:
            return "accepted"
        if isinstance(code, int):
            raise ChannelsError(f"抖音没有接受这条回复（{code}）：{_status_msg(body)}", code=code)
        return "unknown"

    def _seen_on_readback(self, export_id: str, cid: str, baseline: int | None) -> bool:
        """重读评论列表，这条评论的回复数比发之前多了至少 1。基准一定读到了（读不到就不发）。
        这里的任何错误（含登录失效、要验证、意外的异常）都只算「没看到」：回复可能已经发出，不能让它变成可以重发。"""
        assert baseline is not None         # 读不到基准的 reply() 在发送前就拒发了，到不了这里
        for delay in READBACK_DELAYS:
            self._sleep(delay)
            try:
                count = self._reply_count(export_id, cid)
            except Exception:  # noqa: BLE001 - 见上：发出之后什么错都不能往外抛
                continue
            if count is not None and count >= baseline + 1:
                return True
        return False
