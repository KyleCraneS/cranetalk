"""哔哩哔哩（bilibili.com、member.bilibili.com）客户端：常量、映射函数，和 BilibiliClient（读评论、发回复并回读核对）。

BilibiliClient 做好后和 XiaohongshuClient 同一套接口，service.sync／service.send 不用改。字段来自 
对真页面的采样（tests/fixtures/platforms/bilibili-*），这些是网页自己用的内部接口，没有官方文件，改版时可能失效。

做法（做法 A）：**读和写都经过已登录的 B站页面**。
- 不要签名的接口（x/v2/reply、x/v2/reply/reply、x/v2/reply/add、x/web-interface/nav）在页面里 fetch；
- 要签名的接口（动态列表 feed/space）只读页面自己发出的请求（Page.capture）；
- 不自己拼签名（Wbi 的 w_rid、wts，动态接口的 dm_img_*），不改浏览器指纹、不做任何反检测。
发评论的请求一旦发出就不自动重发，没核对到的不写成「已发出」。

作品的 exportId 是 "<评论区类型>:<oid>"：视频 "1:<aid>"，动态是它自己的评论区类型（11 图文、17 文字／转发）和 oid。
动态只收图文（DRAW）、文字（WORD）、转发（FORWARD）三种。
"""
from __future__ import annotations

import json
import random
import re
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator
from urllib.parse import urlencode, urlsplit

from ..browser.cdp import BrowserError
from ..browser.pool import BrowserBusy
from ..client import (AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, IncompleteReplies, NeedsManualCheck,
                      RepliesUnreadable, RiskControl)
from .douyin import NOT_SENT, parse_time, reply_count_of, to_count
from .login import profile_name
from .xiaohongshu import thread_rows

API = "https://api.bilibili.com"
MEMBER_HOME = "https://member.bilibili.com/platform/home"
UPLOAD_MANAGER = "https://member.bilibili.com/platform/upload-manager/article"
ARCHIVES = "/x/web/archives"
FEED_SPACE = "/x/polymer/web-dynamic/v1/feed/space"
DYNAMIC_KINDS = ("DYNAMIC_TYPE_DRAW", "DYNAMIC_TYPE_WORD", "DYNAMIC_TYPE_FORWARD")
MAX_REPLY_CHARS = 1000
MAX_EMOTES = 50
EMOTE_URL = re.compile(r"^https://i[0-2]\.hdslb\.com/")
VIDEO_URL = "https://www.bilibili.com/video/"
DYNAMIC_URL = "https://t.bilibili.com/"
TITLE_CHARS = 30                      # 动态没有标题，取正文前这么多字
MAX_IP_CHARS = 12
IP_PREFIX = "IP属地："


def _dict(value: Any) -> dict[str, Any]:
    """不是 dict 就当空的（接口改版、采样占位都不抛错）。"""
    return value if isinstance(value, dict) else {}


def split_export(export_id: str) -> tuple[int, str]:
    """"1:170001" → (1, "170001")。类型要是数字写的整数、oid 不能空，否则 ChannelsError（code=NOT_SENT）。"""
    kind, sep, oid = str(export_id or "").partition(":")
    if not sep or not kind.isascii() or not kind.isdigit() or not oid:
        raise ChannelsError(f"作品编号「{str(export_id)[:40]}」格式不对，没法打开它的评论区，这次没发", code=NOT_SENT)
    return int(kind), oid


def map_archive(raw: dict[str, Any]) -> dict[str, Any] | None:
    """稿件管理的一行（arc_audits[i]）→ service 认得的作品（键同 xiaohongshu.map_note）。没有 aid 是 None。"""
    arc = _dict(_dict(raw).get("Archive"))
    stat = _dict(_dict(raw).get("stat"))
    aid = str(arc.get("aid") or "")
    if not aid:
        return None
    bvid = str(arc.get("bvid") or "")
    cover = str(arc.get("cover") or "")
    return {
        "exportId": f"1:{aid}",
        "createTime": parse_time(arc.get("ctime")),
        "commentCount": to_count(stat.get("reply")),
        "desc": {"description": str(arc.get("title") or ""),
                 "media": [{"coverUrl": cover}] if cover else []},
        "link": VIDEO_URL + bvid if bvid else "",
        "likeCount": to_count(stat.get("like")),
        "favCount": to_count(stat.get("favorite")),
        "forwardCount": to_count(stat.get("share")),
        "readCount": to_count(stat.get("view")),
    }


def map_dynamic(raw: dict[str, Any]) -> dict[str, Any] | None:
    """feed/space 的一条动态 → 作品。不是图文／文字／转发、或者没有评论区（类型 0、oid 空）的是 None。"""
    raw = _dict(raw)
    if raw.get("type") not in DYNAMIC_KINDS:
        return None
    basic = _dict(raw.get("basic"))
    try:
        comment_type = int(basic.get("comment_type") or 0)
    except (TypeError, ValueError):
        comment_type = 0
    oid = str(basic.get("comment_id_str") or "")
    if comment_type <= 0 or not oid:
        return None
    mods = _dict(raw.get("modules"))
    stat = _dict(mods.get("module_stat"))
    text = str(_dict(_dict(mods.get("module_dynamic")).get("desc")).get("text") or "").strip()
    id_str = str(raw.get("id_str") or "")
    return {
        "exportId": f"{comment_type}:{oid}",
        "createTime": parse_time(_dict(mods.get("module_author")).get("pub_ts")),
        "commentCount": to_count(_dict(stat.get("comment")).get("count")),
        "desc": {"description": text[:TITLE_CHARS] or "动态", "media": []},
        "link": DYNAMIC_URL + id_str if id_str else "",
        "likeCount": to_count(_dict(stat.get("like")).get("count")),
        "favCount": 0,
        "forwardCount": to_count(_dict(stat.get("forward")).get("count")),
        "readCount": 0,
    }


def ip_of(reply_control: Any) -> str:
    """评论的 IP 属地：去掉「IP属地：」前缀；不是字符串、空、超过 12 字都是 ""。"""
    location = _dict(reply_control).get("location")
    if not isinstance(location, str):
        return ""
    place = location.strip().removeprefix(IP_PREFIX).strip()
    return place if 0 < len(place) <= MAX_IP_CHARS else ""


def emotes_of(content: Any) -> dict[str, str]:
    """评论里的表情：表情码（「[」开头「]」结尾）→ 图片地址。地址只认 https://i0|i1|i2.hdslb.com/，最多 50 个。"""
    out: dict[str, str] = {}
    for code, info in _dict(_dict(content).get("emote")).items():
        url = _dict(info).get("url")
        if (isinstance(code, str) and code.startswith("[") and code.endswith("]")
                and isinstance(url, str) and EMOTE_URL.match(url)):
            out[code] = url
            if len(out) >= MAX_EMOTES:
                break
    return out


def _link_id(value: Any) -> str:
    """root_str／parent_str／dialog_str："0" 或空是 ""（没有这一层）。"""
    text = str(value or "")
    return "" if text in ("", "0") else text


def map_comment(raw: dict[str, Any], self_uid: str = "") -> dict[str, Any]:
    """B站评论（一级或楼中楼）→ service 认得的评论（键同 xiaohongshu.map_comment，另加 dialogCommentId、upReplied、emotes）。

    评论人 mid 等于号主 uid 的 isAuthor 为真。replyCount 是 rcount，没给或看不懂是 None（不当 0）。
    levelTwoComment 是评论里自带的几条楼中楼（replies，同样映射）。"""
    raw = _dict(raw)
    member = _dict(raw.get("member"))
    content = _dict(raw.get("content"))
    mid = str(raw.get("mid_str") or raw.get("mid") or "")
    images = []
    for pic in content.get("pictures") or []:
        url = _dict(pic).get("img_src")
        if url:
            images.append(str(url))
    subs = [map_comment(s, self_uid) for s in raw.get("replies") or [] if isinstance(s, dict)]
    return {
        "commentId": str(raw.get("rpid_str") or raw.get("rpid") or ""),
        "commentNickname": str(member.get("uname") or ""),
        "username": mid,
        "commentContent": str(content.get("message") or ""),
        "commentCreatetime": parse_time(raw.get("ctime")),
        "commentLikeCount": to_count(raw.get("like")),
        "commentHeadurl": str(member.get("avatar") or ""),
        "levelTwoComment": subs,
        "replyCount": reply_count_of(raw.get("rcount")),
        "isAuthor": bool(self_uid) and mid == str(self_uid),
        "images": images,
        "ipLocation": ip_of(raw.get("reply_control")),
        "emotes": emotes_of(content),
        "rootCommentId": _link_id(raw.get("root_str")),
        "targetCommentId": _link_id(raw.get("parent_str")),
        "dialogCommentId": _link_id(raw.get("dialog_str")),
        "upReplied": bool(_dict(raw.get("up_action")).get("reply")),
    }


# ---------------------------------------------------------------- 客户端（读的一半）

PING_FRESH_SECONDS = 600
PAGE_GAP = (3, 8)                     # 两次打开页面之间（秒）
API_GAP = (2, 4)                      # 两次页面内请求之间（秒）
DEFAULT_COMMENT_PAGES = 3
PAGE_SIZE = 20                        # 评论、楼中楼每页条数
MAX_THREADS = 5000
NAV = "/x/web-interface/nav"
REPLY_LIST = "/x/v2/reply"
REPLY_REPLY = "/x/v2/reply/reply"
RISK_CODES = (-352, -412, -509, 12015)
AUTH_CODE = -101
RISK_HTTP = 412
BROWSER_COOKIE_FIELDS = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")

LOGIN_LOST = "B站登录已失效，请重新扫码"
OTHER_ACCOUNT = "这份登录属于另一个B站号，请用这个号重新扫码"
RISK_TEXT = "B站要求安全验证（风控），需要在B站网页里手动处理"
BUSY_TEXT = "浏览器正忙，稍后再试"
UP_REPLIED_TEXT = "B站标了 UP 主回过，但楼中楼里没看到"

READBACK_DELAY = 5.0                  # 发出后等多久再回读（秒）
GONE_CODES = (12022, 12006, -404)     # 评论（或它的根评论）已经不在了
LOGIN_CODES = (-101, -111)
BAN_CODE = -102
BAN_WORDS = ("禁言", "封禁", "限制评论", "暂时无法评论")
EMPTY_TEXT = "回复内容是空的，这次没发"
NO_ID_TEXT = "这条评论没有编号，没法回复，这次没发"
NO_UID_TEXT = "读不到B站账号 mid，分不出号主有没有回过这条评论，这次没发"
GONE_TEXT = "B站上没找到这条评论，这次没发"
REPLIED_TEXT = "已经回复过（号主在B站回过这条评论），这次没发"
NO_CSRF_TEXT = "拿不到B站的登录凭据，这次没发，请重新扫码"
UNCONFIRMED_TEXT = "B站回了发送成功，但重新读这条评论的回复没看到，请到B站里查看"
NO_ANSWER_TEXT = "已经点了发送，但没拿到B站能看懂的回应，请到B站里查看这条评论有没有回复"
INCOMPLETE_TEXT = "这串楼中楼没读全（或B站标了 UP 主回过却没看到），不能确定号主有没有回过，这次没发"

# 在已登录的 B站页面里发评论。参数（全部经 json.dumps，消息文字出不了字符串）夹在 /*ARGS*/ 和 /*END*/ 之间。
# csrf（cookie 里的 bili_jct）只在页面里用，不返回、不写日志；返回值只有 {status, text}。
ADD_JS = r"""(async () => {
  const args = /*ARGS*/__ARGS__/*END*/;
  const hit = document.cookie.match(/(?:^|;\s*)bili_jct=([^;]+)/);
  if (!hit) return {status: 0, error: "no-csrf"};
  const body = new URLSearchParams({type: String(args.type), oid: args.oid, root: args.root, parent: args.parent,
                                    message: args.message, plat: "1", csrf: decodeURIComponent(hit[1])});
  const r = await fetch("https://api.bilibili.com/x/v2/reply/add", {method: "POST", credentials: "include",
    headers: {"Content-Type": "application/x-www-form-urlencoded"}, body: body});
  return {status: r.status, text: await r.text()};
})()"""


def reply_text(content: Any) -> str:
    """发送第 1 步：各种换行（含垂直制表、换页、NEL、U+2028、U+2029）和不换行空格换成空格，去掉首尾空白。空的、超过 1000 字的抛 ChannelsError(code=NOT_SENT)（这时还没打开页面）。"""
    text = str(content or "")
    for line_break in ("\r\n", "\r", "\n", "\x0b", "\x0c", "\x85", "\u2028", "\u2029", "\xa0", "\u3000"):
        text = text.replace(line_break, " ")
    text = text.strip()
    if not text:
        raise ChannelsError(EMPTY_TEXT, code=NOT_SENT)
    if len(text) > MAX_REPLY_CHARS:
        raise ChannelsError(f"回复有 {len(text)} 字，超过B站的 {MAX_REPLY_CHARS} 字上限，这次没发", code=NOT_SENT)
    return text


def add_js(ctype: int, oid: str, root: str, parent: str, message: str) -> str:
    """ADD_JS 填好参数。json.dumps 默认把非 ASCII（含 U+2028）转义，这里再把 < 也转义。"""
    args = json.dumps({"type": ctype, "oid": oid, "root": root, "parent": parent, "message": message})
    return ADD_JS.replace("__ARGS__", args.replace("<", "\\u003c"))


class _ApiError(ChannelsError):
    """B站接口回了非 0 的 code（不是风控、不是登录失效），或回的看不懂。code 恒为 None（引擎不拿它判登录失效）；
    bili_code 是 B站自己的 code（回的不是能读的 JSON 时为 None），任务 3 用它认出评论已被删（12022、12006、-404）。"""

    def __init__(self, message: str, bili_code: int | None = None) -> None:
        super().__init__(message)
        self.bili_code = bili_code


def _parse(status: Any, text: Any) -> dict[str, Any]:
    """一个接口响应 → 解析好的 JSON（code 为 0）。HTTP 412（body 是网页不是 JSON）、code -352／-412／-509／12015 →
    RiskControl（code 是 412 或 B站的 code）；code -101 → AuthExpired；其他一律 _ApiError。"""
    if status == RISK_HTTP:
        raise RiskControl(RISK_TEXT, code=RISK_HTTP)
    try:
        body = json.loads(str(text or ""))
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise _ApiError(f"B站返回的不是 JSON（HTTP {status}）")
    code = body.get("code")
    code = code if isinstance(code, int) and not isinstance(code, bool) else None
    if code == 0:
        return body
    if code in RISK_CODES:
        raise RiskControl(RISK_TEXT, code=code)
    if code == AUTH_CODE:
        raise AuthExpired(LOGIN_LOST)
    raise _ApiError(f"B站返回错误 {code}：{str(body.get('message') or '').strip()[:100]}", bili_code=code)


def _is_bilibili(url: str) -> bool:
    host = urlsplit(str(url)).hostname or ""
    return host == "bilibili.com" or host.endswith(".bilibili.com")


def _is_passport(url: str) -> bool:
    return urlsplit(str(url)).hostname == "passport.bilibili.com"


class _Tab:
    """一个 with 块里的页面。"""

    def __init__(self, page: Any) -> None:
        self.page = page
        self.pressed_send = False       # 从执行发评论的 JS 那一刻起为真：之后的浏览器错误都不知道发出去没有


class BilibiliClient:
    """B站客户端，接口同 XiaohongshuClient：读作品和评论（list_posts、list_comments、list_replies），
    发回复并回读核对（reply）。"""

    platform = "bilibili"

    def __init__(self, pool: Any = None, *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 rand: Callable[[float, float], float] = random.uniform) -> None:
        """pool：BrowserPool。sleep、clock、rand 可注入（测试里不真的等）。"""
        self.pool = pool
        self._sleep = sleep
        self._clock = clock
        self._rand = rand
        self.comment_pages = DEFAULT_COMMENT_PAGES
        self.reply_sub_comments = False
        self._cookies: list[dict[str, Any]] = []
        self._profile = ""
        self._uid = ""
        self._nickname = ""
        self._posts: dict[str, tuple[int, str]] = {}                       # exportId → (评论区类型, oid)，只是记录
        # 评论 id → (评论区类型, oid, 楼中楼, upReplied)；先后＝记下的先后，最多 MAX_THREADS 条，满了丢最早的
        self._threads: dict[str, tuple[int, str, list[dict[str, Any]], bool]] = {}
        self._last_ok: float | None = None                                 # 最近一次成功读页面的时刻（clock）
        self._opened_at: float | None = None                               # 最近一次打开页面的时刻
        self._api_at: float | None = None                                  # 最近一次页面内请求的时刻

    # ---- 设置 ----

    def configure(self, cfg: dict[str, Any]) -> None:
        """读 sync.comment_pages（最多读几页，默认 3）和 sync.reply_sub_comments（默认关）。缺键取默认值。"""
        sync = cfg.get("sync") if isinstance(cfg, dict) and isinstance(cfg.get("sync"), dict) else {}
        try:
            self.comment_pages = max(1, int(sync.get("comment_pages", DEFAULT_COMMENT_PAGES)))
        except (TypeError, ValueError):
            self.comment_pages = DEFAULT_COMMENT_PAGES
        self.reply_sub_comments = sync.get("reply_sub_comments", False) is True

    # ---- 身份与会话 ----

    @property
    def nickname(self) -> str:
        return self._nickname               # 不联网：引擎每秒都会读

    @property
    def finder_username(self) -> str:
        """B站 mid（供 is_self 用）。会话里没有时先打开页面读一次身份；读不到就抛错
        （宁可这次同步失败，也不在不知道自己是谁的情况下把自己的评论当成别人的去回复）。"""
        if not self._uid:
            with self._browser() as tab:
                self._read_identity(tab)
            if not self._uid:
                raise ChannelsError("读不到B站账号 mid，分不出哪些评论是号主自己写的")
        return self._uid

    def import_session(self, state: dict[str, Any]) -> None:
        """只设定状态，不联网；要确认有效请接着 check_login()。"""
        cookies = state.get("cookies")
        self._cookies = [dict(c) for c in cookies if isinstance(c, dict)] if isinstance(cookies, list) else []
        self._profile = str(state.get("profile") or "")
        self._uid = str(state.get("uid") or state.get("finder_username") or "")
        self._nickname = str(state.get("nickname") or "")

    def export_session(self) -> dict[str, Any]:
        """目前的登录状态（可存进数据库）。内含 cookie，呼叫端要加密后才能保存。"""
        return {"cookies": [dict(c) for c in self._cookies], "profile": self._profile,
                "uid": self._uid, "nickname": self._nickname}

    def _take_browser_cookies(self, page: Any) -> None:
        """用完页面，把浏览器手上 B站的 cookie 拿回来（页面里的请求会让平台刷新 cookie）。
        同名同域同路径的用浏览器的，我们有它没有的留着。拿不到、拿到空的就算了，绝不抛错。"""
        try:
            got = page.cookies()
        except Exception:  # noqa: BLE001 —— 只是顺手同步
            return
        fresh: dict[tuple[str, str, str], dict[str, Any]] = {}
        for c in got if isinstance(got, list) else []:
            if not isinstance(c, dict) or not c.get("name"):
                continue
            domain = str(c.get("domain") or "")
            if domain.lstrip(".") != "bilibili.com" and not domain.endswith(".bilibili.com"):
                continue
            fresh[(str(c["name"]), domain, str(c.get("path") or "/"))] = {k: c[k] for k in BROWSER_COOKIE_FIELDS if k in c}
        if not fresh:
            return
        merged = []
        for old in self._cookies:
            key = (str(old.get("name")), str(old.get("domain") or ""), str(old.get("path") or "/"))
            merged.append(fresh.pop(key, old))
        self._cookies = merged + list(fresh.values())

    # ---- 页面 ----

    def _browser_key(self) -> str:
        """这个号在浏览器池里的 key：只按资料夹定，读到 mid 前后不变（同一个资料夹不能被两个 key 各开一个浏览器）。"""
        return f"bilibili:{self._profile or profile_name('bilibili', self._uid)}"

    def release_browser(self) -> None:
        """关掉浏览器池里这个号的浏览器（重新扫码后调用：开着的那个拿的是旧登录）。没开着就没事。"""
        if self.pool is not None:
            self.pool.close(self._browser_key())

    @contextmanager
    def _browser(self, *, sending: bool = False, stay: bool = False) -> Iterator[_Tab]:
        """这个号的浏览器页面。块开头先确认页面在 *.bilibili.com 且不在 passport 上，不在就打开 MEMBER_HOME，
        打开后还在 passport → AuthExpired。用完把浏览器手上更新的 cookie 拿回来。
        读路径：浏览器忙 → BrowserBusyError，其他浏览器错误 → ChannelsError，code 都是 None。
        发送路径（sending）：还没执行发评论的 JS 时同样这两种，但 code 是 NOT_SENT（明确没发出）；
        执行之后（tab.pressed_send）漏到这里的浏览器错误一律是 NeedsManualCheck（不知道发出去没有）。
        stay：页面在哪就留在哪，不跳个人中心（人工过验证用）。"""
        not_sent = NOT_SENT if sending else None
        if self.pool is None:
            raise ChannelsError("没有可用的浏览器", code=not_sent)
        profile = self._profile or profile_name("bilibili", self._uid)
        tab: _Tab | None = None
        try:
            with self.pool.page(self._browser_key(), self.pool.profile_root / profile,
                                cookies=[dict(c) for c in self._cookies] or None) as page:
                tab = _Tab(page)
                try:
                    if not stay:
                        self._ensure_page(tab)
                    yield tab
                finally:
                    self._take_browser_cookies(page)
        except BrowserError as e:
            if tab is not None and tab.pressed_send:
                raise NeedsManualCheck(NO_ANSWER_TEXT) from e
            if isinstance(e, BrowserBusy):
                raise BrowserBusyError(BUSY_TEXT, code=not_sent) from e
            if sending:
                raise ChannelsError(f"浏览器出错（{type(e).__name__}），回复没有发出", code=NOT_SENT) from e
            raise ChannelsError(f"浏览器读取失败：{type(e).__name__}") from e

    def _ensure_page(self, tab: _Tab) -> None:
        """页面不在 *.bilibili.com（或在 passport 上）就打开 MEMBER_HOME；打开后还在 passport → AuthExpired。"""
        here = str(tab.page.url() or "")
        if _is_bilibili(here) and not _is_passport(here):
            return
        self._space_out()
        try:
            tab.page.goto(MEMBER_HOME)
        finally:
            self._opened_at = self._clock()
        self._check_page(tab)

    def _check_page(self, tab: _Tab) -> None:
        """页面停在登录页（passport.bilibili.com）→ AuthExpired。"""
        if _is_passport(str(tab.page.url() or "")):
            raise AuthExpired(LOGIN_LOST)

    def _space_out(self) -> None:
        """打开新页面前：距上次打开页面不足随机的 3–8 秒，就停够差额（跨 with 块也算）。第一次打开不停。"""
        if self._opened_at is None:
            return
        gap = self._rand(*PAGE_GAP)
        waited = max(0.0, self._clock() - self._opened_at)
        if waited < gap:
            self._sleep(gap - waited)

    def _open(self, tab: _Tab, url: str, path: str) -> list[dict[str, Any]]:
        """打开网址，读页面自己发出的 path 的响应（只读，不自己拼请求）。返回解析好的 JSON（可能是空的）。
        任何一个响应是 HTTP 412 → RiskControl；被带去登录页 → AuthExpired。"""
        self._space_out()
        try:
            responses = tab.page.capture(url, [path])
        finally:
            self._opened_at = self._clock()
        self._check_page(tab)
        for r in responses:
            if isinstance(r, dict) and r.get("status") == RISK_HTTP:
                raise RiskControl(RISK_TEXT, code=RISK_HTTP)
        return [_parse(r.get("status"), r.get("text")) for r in responses
                if isinstance(r, dict) and urlsplit(str(r.get("url") or "")).path == path]

    def _api_get(self, tab: _Tab, path: str, params: dict[str, Any]) -> dict[str, Any]:
        """在已登录的 B站页面里 fetch API + path，返回解析好的 JSON（code 为 0，调用方读 body["data"]）。
        和上一次页面内请求至少隔随机的 2–4 秒。错误的分法见 _parse：风控 RiskControl、登录失效 AuthExpired、
        其他 _ApiError（code 为 None，bili_code 是 B站的 code）。"""
        if self._api_at is not None:
            gap = self._rand(*API_GAP)
            waited = max(0.0, self._clock() - self._api_at)
            if waited < gap:
                self._sleep(gap - waited)
        try:
            got = tab.page.fetch(API + path + "?" + urlencode(params))
        finally:
            self._api_at = self._clock()
        got = got if isinstance(got, dict) else {}
        return _parse(got.get("status"), got.get("text"))

    # ---- 身份核对 ----

    def _read_identity(self, tab: _Tab) -> None:
        data = _dict(self._api_get(tab, NAV, {}).get("data"))
        if data.get("isLogin") is not True:
            raise AuthExpired(LOGIN_LOST)
        mid = str(data.get("mid") or "").strip()
        if not mid or mid == "0":
            raise AuthExpired(LOGIN_LOST)
        if self._uid and mid != self._uid:
            raise AuthExpired(OTHER_ACCOUNT)
        self._uid = mid
        self._nickname = str(data.get("uname") or self._nickname)
        self._last_ok = self._clock()

    def check_login(self) -> None:
        """确认登录仍有效。失效抛 AuthExpired，其他错误抛 ChannelsError。平台要验证说明号还登着，不当作失效。"""
        try:
            with self._browser() as tab:
                self._read_identity(tab)
        except RiskControl:
            pass

    def ping(self) -> None:
        """保活。十分钟内刚成功读过就不再开页面。要验证（RiskControl）照常往外抛：引擎要知道。"""
        if self._last_ok is not None and self._clock() - self._last_ok < PING_FRESH_SECONDS:
            return
        with self._browser() as tab:
            self._read_identity(tab)

    # ---- 读作品 ----

    def _read_side(self, tab: _Tab, url: str, path: str, key: str,
                   mapper: Callable[[dict[str, Any]], dict[str, Any] | None]) -> tuple[list[dict[str, Any]] | None, ChannelsError | None]:
        """读一边作品（视频或动态）：返回 (作品, None)；没读到（没有响应、接口回错）返回 (None, 原因或 None)。
        要验证、登录失效照常往外抛。"""
        try:
            bodies = self._open(tab, url, path)
        except _ApiError as e:
            return None, e
        if not bodies:
            return None, None
        rows = _dict(bodies[0].get("data")).get(key) or []
        return [p for p in (mapper(r) for r in rows if isinstance(r, dict)) if p], None

    def list_posts(self, page_size: int = 20) -> list[dict[str, Any]]:
        """自己的作品：视频（稿件管理页自己取的 archives）在前，动态（空间动态页自己取的 feed/space，只收图文、文字、转发）在后，
        最多 page_size 个。某一边没读到，只少那一边；两边都没读到才抛 ChannelsError。"""
        mid = self.finder_username                      # 空间动态网址要 mid；不知道就先读身份
        with self._browser() as tab:
            videos, video_err = self._read_side(tab, UPLOAD_MANAGER, ARCHIVES, "arc_audits", map_archive)
            dynamics, dynamic_err = self._read_side(tab, f"https://space.bilibili.com/{mid}/dynamic", FEED_SPACE,
                                                    "items", map_dynamic)
        if videos is None and dynamics is None:
            raise video_err or dynamic_err or ChannelsError("没读到B站的作品列表")
        self._last_ok = self._clock()
        posts = ((videos or []) + (dynamics or []))[:page_size]
        for post in posts:
            self._posts[post["exportId"]] = split_export(post["exportId"])
        return posts

    # ---- 读评论 ----

    def _read_thread(self, tab: _Tab, ctype: int, oid: str, root: str) -> tuple[list[dict[str, Any]], bool, int | None]:
        """读一串楼中楼（按评论区类型、oid、根评论 id；不依赖 list_posts／list_comments 跑过）。
        x/v2/reply/reply，每页 20 条，最多 comment_pages 页，读够 page.count 条或这一页不满 20 条就停。
        返回 (映射好的楼中楼，页面顺序；是否读完；page.count，没给是 None)。到页数上限还没读够、
        或者短页但读到的比 page.count 少，都是 False；page.count 没给时短页算读完。"""
        subs: list[dict[str, Any]] = []
        seen: set[str] = set()
        count: int | None = None
        for pn in range(1, self.comment_pages + 1):
            data = _dict(self._api_get(tab, REPLY_REPLY, {"type": ctype, "oid": oid, "root": root,
                                                          "ps": PAGE_SIZE, "pn": pn}).get("data"))
            rows = [r for r in data.get("replies") or [] if isinstance(r, dict)]
            count = reply_count_of(_dict(data.get("page")).get("count"))
            for row in rows:
                sub = map_comment(row, self._uid)
                if sub["commentId"] and sub["commentId"] not in seen:
                    seen.add(sub["commentId"])
                    subs.append(sub)
            if count is not None and len(subs) >= count:
                return subs, True, count
            if len(rows) < PAGE_SIZE:                               # 短页：B站给了回复数、读到的却比它少 → 没读全
                return subs, count is None or len(subs) >= count, count
        return subs, False, count

    def _owner_replied(self, subs: list[dict[str, Any]]) -> bool:
        return any(s.get("username") == self._uid for s in subs)

    def _keep_thread(self, cid: str, thread: tuple[int, str, list[dict[str, Any]], bool]) -> None:
        """记下一条评论的楼中楼；超过 MAX_THREADS 条时从最早记下的丢起。"""
        self._threads.pop(cid, None)
        self._threads[cid] = thread
        while len(self._threads) > MAX_THREADS:
            del self._threads[next(iter(self._threads))]

    def list_comments(self, export_id: str) -> list[dict[str, Any]]:
        """一个作品的一级评论（x/v2/reply，每页 20 条，最多 comment_pages 页），评论里自带的几条楼中楼在 levelTwoComment。
        作品坐标取自 export_id，不用先跑 list_posts。号主自己写的一级评论照样返回（filters 会跳过）。
        一条评论读全了（回复数读得懂、预览不比它少，且没有「UP 主回过却看不到」）就带 repliesRead；
        upReplied 为真、预览里又没有号主的回复：回复数 >= 1 时照给但不带 repliesRead（service 转人工，并去调 list_replies），
        回复数是 0 或看不懂时设成 None。读器没读完（到页数上限）的也不带 repliesRead。
        楼中楼开关打开：回复数大于预览的，先读全那一串（_read_thread），再把别人写的每条加在后面（thread_rows）；
        某一串读不了只算这一串没读全。"""
        ctype, oid = split_export(export_id)
        uid = self.finder_username
        raw_rows: list[dict[str, Any]] = []
        full: dict[str, tuple[list[dict[str, Any]], bool]] = {}     # 评论 id → (读到的楼中楼, 读器说读完了没有)
        with self._browser() as tab:
            for pn in range(1, self.comment_pages + 1):
                data = _dict(self._api_get(tab, REPLY_LIST, {"type": ctype, "oid": oid, "sort": 0, "nohot": 1,
                                                             "ps": PAGE_SIZE, "pn": pn}).get("data"))
                rows = [r for r in data.get("replies") or [] if isinstance(r, dict)]
                raw_rows.extend(rows)
                count = reply_count_of(_dict(data.get("page")).get("count"))
                if len(rows) < PAGE_SIZE or (count is not None and len(raw_rows) >= count):
                    break
            if self.reply_sub_comments:
                for raw in raw_rows:
                    cid = str(raw.get("rpid_str") or raw.get("rpid") or "")
                    preview = [s for s in raw.get("replies") or [] if isinstance(s, dict)]
                    rcount = reply_count_of(raw.get("rcount"))
                    if cid and cid not in full and rcount is not None and rcount > len(preview):
                        try:
                            full[cid] = self._read_thread(tab, ctype, oid, cid)[:2]
                        except _ApiError:
                            pass                                    # 这一串读不了：留着预览，算没读全
            self._check_page(tab)
            self._last_ok = self._clock()
        comments: list[dict[str, Any]] = []
        sub_rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in raw_rows:
            comment = map_comment(raw, uid)
            cid = comment["commentId"]
            if not cid or cid in seen:
                continue
            seen.add(cid)
            read_all = True                                         # 读器有没有读完（预览本身不经过读器，算读完）
            if cid in full:
                comment["levelTwoComment"], read_all = full[cid]
            subs, count = comment["levelTwoComment"], comment["replyCount"]
            up_unseen = comment["upReplied"] and not self._owner_replied(subs)
            complete = read_all and count is not None and len(subs) >= count and not up_unseen
            if up_unseen and not count:
                comment["replyCount"] = None                        # 回复数是 0 或看不懂：不能说「没人回」
            # up_unseen 且回复数 >= 1：回复数照给、不带 repliesRead，service 转人工并去读楼中楼
            if complete:
                comment["repliesRead"] = True
            self._keep_thread(cid, (ctype, oid, subs, comment["upReplied"]))
            comments.append(comment)
            if self.reply_sub_comments:
                sub_rows.extend(thread_rows(comment, subs, complete, uid))
        for row in sub_rows:
            if row["commentId"] not in seen:
                seen.add(row["commentId"])
                comments.append(row)
        return comments

    def list_replies(self, cid: str, reply_count: int) -> list[dict[str, Any]]:
        """一条评论下面的楼中楼：按 list_comments 记下的作品坐标重新读全（最多 comment_pages 页）。
        读完返回全部；到页数上限还没完、或短页但读到的比回复数少 → IncompleteReplies（带着读到的）；读完了但 B站标了 UP 主回过、又没看到号主 →
        也是 IncompleteReplies；这条评论没读过 → IncompleteReplies（replies 为空，不开页面）。"""
        thread = self._threads.get(str(cid))
        if thread is None:
            raise IncompleteReplies("这条评论的楼中楼还没读过", replies=[])
        ctype, oid, _, up_replied = thread
        _ = self.finder_username                                    # 有副作用的属性：不知道 mid 时先读一次身份，之后才分得出号主的回复
        with self._browser() as tab:
            subs, complete, count = self._read_thread(tab, ctype, oid, str(cid))
            self._last_ok = self._clock()
        self._keep_thread(str(cid), (ctype, oid, subs, up_replied))
        if not complete:
            raise IncompleteReplies(f"只读到 {len(subs)} 条回复" + (f"，回复数是 {count}" if count is not None else "")
                                    + "，楼中楼没读全", replies=subs)
        if up_replied and not self._owner_replied(subs):
            raise IncompleteReplies(UP_REPLIED_TEXT, replies=subs)
        return [dict(s) for s in subs]

    # ---- 写：回复一级评论和楼中楼 ----

    def _precheck(self, tab: _Tab, ctype: int, oid: str, root: str, cid: str, is_sub: bool, up_replied: bool,
                  person_checked: bool) -> int:
        """发送前复查：读 root 这串楼中楼。返回已读到的条数（回读定位用）。不该发就抛（都是 code=NOT_SENT，
        登录失效、要验证照原样抛）。"""
        try:
            subs, complete, count = self._read_thread(tab, ctype, oid, root)
        except _ApiError as e:
            if e.bili_code in GONE_CODES:
                raise ChannelsError(GONE_TEXT, code=NOT_SENT) from e
            raise ChannelsError(f"{e}；回复没有发出", code=NOT_SENT) from e
        if is_sub and complete and cid not in {s.get("commentId") for s in subs}:
            raise ChannelsError(GONE_TEXT, code=NOT_SENT)           # 根评论还在，这条楼中楼已经被删了
        if is_sub:
            mine = any(s.get("username") == self._uid and cid in (s.get("targetCommentId"), s.get("dialogCommentId"))
                       for s in subs)
        else:
            mine = self._owner_replied(subs)
        if mine:
            raise AlreadyReplied(REPLIED_TEXT, code=NOT_SENT)
        if (not complete or (up_replied and not self._owner_replied(subs))) and not person_checked:
            raise RepliesUnreadable(INCOMPLETE_TEXT, code=NOT_SENT)
        return count if count is not None else len(subs)

    @staticmethod
    def _judge_add(got: Any) -> str:
        """发评论的响应 → 新评论的 rpid_str。明确被拒的抛对应的错；看不懂的、HTTP 5xx 抛 NeedsManualCheck。"""
        got = got if isinstance(got, dict) else {}
        if got.get("error") == "no-csrf":
            raise ChannelsError(NO_CSRF_TEXT, code=NOT_SENT)
        status, text = got.get("status"), got.get("text")
        if status == RISK_HTTP:
            raise RiskControl(RISK_TEXT, code=RISK_HTTP)
        if isinstance(status, int) and status >= 500:
            raise NeedsManualCheck(NO_ANSWER_TEXT)
        try:
            body = json.loads(str(text or ""))
        except ValueError:
            body = None
        code = body.get("code") if isinstance(body, dict) else None
        if not isinstance(code, int) or isinstance(code, bool):
            raise NeedsManualCheck(NO_ANSWER_TEXT)
        message = str(body.get("message") or "").strip()[:100]
        if code == 0:
            rpid = str(_dict(body.get("data")).get("rpid_str") or _dict(body.get("data")).get("rpid") or "")
            if not rpid:
                raise NeedsManualCheck(NO_ANSWER_TEXT)
            return rpid
        if code in GONE_CODES:
            raise ChannelsError(GONE_TEXT, code=NOT_SENT)           # B站明确拒收：评论已经不在了
        if code in RISK_CODES or code == BAN_CODE or any(w in message for w in BAN_WORDS):
            raise RiskControl(RISK_TEXT if code in RISK_CODES else f"{RISK_TEXT}（{message}）", code=code)
        if code in LOGIN_CODES:
            raise AuthExpired(LOGIN_LOST)
        raise ChannelsError(f"B站没接受这条回复（{code}）：{message}", code=code)

    def _read_back(self, tab: _Tab, ctype: int, oid: str, root: str, known: int, rpid: str) -> None:
        """等 READBACK_DELAY 秒，读 root 这串的最后一页，没有就往前一页，最多 comment_pages 次请求。找到 rpid 就返回；
        找不到、或读的时候出任何错（要验证、登录失效、浏览器错都算），一律 NeedsManualCheck。"""
        try:
            self._sleep(READBACK_DELAY)
            pn = max(1, -(-(known + 1) // PAGE_SIZE))
            for _ in range(self.comment_pages):
                data = _dict(self._api_get(tab, REPLY_REPLY, {"type": ctype, "oid": oid, "root": root,
                                                              "ps": PAGE_SIZE, "pn": pn}).get("data"))
                rows = [r for r in data.get("replies") or [] if isinstance(r, dict)]
                if any(str(r.get("rpid_str") or r.get("rpid") or "") == rpid for r in rows):
                    return
                count = reply_count_of(_dict(data.get("page")).get("count"))
                last = -(-count // PAGE_SIZE) if count else pn
                pn = last if last > pn else pn - 1
                if pn < 1:
                    break
        except Exception as e:  # noqa: BLE001 —— 回读出任何错都只能请人去看，不能说没发
            raise NeedsManualCheck(UNCONFIRMED_TEXT) from e
        raise NeedsManualCheck(UNCONFIRMED_TEXT)

    def reply(self, export_id: str, comment: dict[str, Any], content: str, *, person_checked: bool = False) -> None:
        """在B站上回复一条评论。不抛错＝确认发出了（发完重新读这串楼中楼，看到了新回复）。
        comment 的 rootCommentId 不为空就是楼中楼那一行：root 是它的根评论，parent 是它自己。作品坐标取自 export_id，
        不依赖同步记下的东西（服务重启后也能发）。

        执行发评论的 JS 之前出错：明确没发出（code=NOT_SENT；登录失效、要验证照原样抛）；号主回过 AlreadyReplied，
        楼中楼读不全 RepliesUnreadable。执行之后：B站明确拒收（RiskControl、带 B站错误码的 ChannelsError）算没发出；
        其余不确定（没回应、回应看不懂、HTTP 5xx、回读没看到、回读出错、浏览器出错）都是 NeedsManualCheck，绝不重发。
        person_checked：人工发送、使用者到B站看过并确认号主没回过时为真——读不全也照发；读到号主回过的照样不发。"""
        text = reply_text(content)                                  # 不打开页面
        cid = str(comment.get("commentId") or "")
        if not cid:
            raise ChannelsError(NO_ID_TEXT, code=NOT_SENT)
        ctype, oid = split_export(export_id)
        root = str(comment.get("rootCommentId") or "")
        is_sub = bool(root)
        root = root or cid
        known = self._threads.get(root)
        up_replied = known[3] if known is not None else bool(comment.get("upReplied"))
        with self._browser(sending=True) as tab:
            if not self._uid:                                       # 不知道自己是谁，就分不出号主回过没有
                try:
                    self._read_identity(tab)
                except _ApiError as e:
                    raise ChannelsError(f"{e}；回复没有发出", code=NOT_SENT) from e
                if not self._uid:
                    raise ChannelsError(NO_UID_TEXT, code=NOT_SENT)
            count = self._precheck(tab, ctype, oid, root, cid, is_sub, up_replied, person_checked)
            tab.pressed_send = True                                 # 从这里起，出任何错都不知道发出去没有；不重试
            try:
                got = tab.page.evaluate(add_js(ctype, oid, root, cid, text), await_promise=True)
                rpid = self._judge_add(got)
                self._read_back(tab, ctype, oid, root, count, rpid)
            except ChannelsError:
                raise                       # 有意抛的：明确被拒（RiskControl、AuthExpired、带码、NOT_SENT）或 NeedsManualCheck
            except Exception as e:  # noqa: BLE001 —— 发出之后漏出来的任何意外都不知道发出去没有：请人去看，绝不重发
                raise NeedsManualCheck(NO_ANSWER_TEXT) from e
