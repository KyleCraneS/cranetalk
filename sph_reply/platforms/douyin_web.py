"""抖音网页版（www.douyin.com）客户端：评论博主用，读别的博主的作品和评论，（第 4 个任务起）给视频发一级评论。

和 douyin.py（创作者中心、回复自己作品的评论）是两套东西，只共用浏览器池里同一个号的浏览器（key 一样，所以互相排队）。
只读页面自己的东西：打开页面，读页面自己发出的请求的响应（Page.capture / eval_capture / click_capture）；
不自己拼签名请求、不在页面里 fetch、不改浏览器指纹、不做任何反检测。遇到滑块或验证码只识别并停下（CaptchaError）。

读（本机探查，使用者自己扫码、只读）：
- 博主主页 /user/<sec_uid>：页面自己取 /aweme/v1/web/aweme/post/（一次 18 条，has_more、max_cursor 翻页）；
- 视频页 /video/<aweme_id>：页面自己取 /aweme/v1/web/comment/list/（一次 5 条，total、cursor、has_more）和
  /aweme/v1/web/aweme/detail/。
这些是网页自己用的内部接口，没有官方文件，改版时可能失效；失效时读到空或抛 ChannelsError，不会乱发。
读路径的错误一律 code 为 None（不拿它去判登录失效）。
"""
from __future__ import annotations

import json
import logging
import random
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator
from urllib.parse import quote, urlsplit

from ..browser.cdp import BrowserError
from ..browser.pool import BrowserBusy
from .. import media_fetch
from ..client import AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, NeedsManualCheck
from .browser_key import douyin_browser_key
from .douyin import NOT_SENT
from .kuaishou import present_js, ready_js
from .human_check import CaptchaError, evidence_of, hits_text  # noqa: F401  （各平台共用，这里照旧能 import）
from .login import profile_name

log = logging.getLogger(__name__)

HOME = "https://www.douyin.com/"
USER_URL = HOME + "user/"
VIDEO_URL = HOME + "video/"
POSTS = "/aweme/v1/web/aweme/post/"
COMMENTS = "/aweme/v1/web/comment/list/"
DETAIL = "/aweme/v1/web/aweme/detail/"
PROFILE = "/aweme/v1/web/user/profile/other/"        # 博主主页自己取的用户资料（昵称、sec_uid）
# 登录检查：首页打开时页面自己取「我是谁」的请求（登录了才取得到身份）。这几个路径是按网页的习惯列的候选，还没在真页面上
# 核对过（不登真号）：上线前要用只读诊断看一次真实回应，对不上就改这个元组。读不出身份一律「没能核对」，不当成已登录。
IDENTITY_PATHS = ("/aweme/v1/web/user/profile/self/", "/passport/account/info/v2/", "/passport/web/account/info/")
CHECK_WAIT = 12                   # 秒：打开首页后最多等这么久（候选路径没发的话要等满）
NOT_CHECKED_TEXT = "没能核对抖音登录是否有效（页面没给出可认的「我是谁」）"
# 读主页翻页：页面打开后自己会连发好几页作品列表（本机实测 2–4 秒内 3 页共 54 个视频）；录制要等到页面安静下来才收工。
# 还不够就用真实的鼠标滚轮事件分步滚（和使用者自己滚鼠标一样的输入），页面自己一批批加载。
POSTS_SETTLE = 3.0                # 秒：作品列表请求连续这么久没有新动静才算这一批发完
NAME_SETTLE = 2.0                 # 秒：单独读博主名字时，用户资料请求这么久没新动静才算读完
NAME_WAIT = 15                    # 秒：单独读博主名字时打开主页后最多等这么久
POSTS_WAIT = 25                   # 秒：打开主页后最多等这么久
WHEEL_WAIT = 14                   # 秒：每次滚轮之后最多等这么久
WHEEL_POINT = (700, 450)          # 滚轮事件的位置（页面中部）
WHEEL_DELTA = 900                 # 每次滚多少像素
WHEEL_GAP = (1.5, 2.5)            # 秒：两次滚轮之间随机停多久
MAX_WHEELS = 40                   # 一次扫描最多滚几次
MAX_POST_RESPONSES = 60           # 一次扫描最多读几个作品列表响应（够 1000 个视频）
PAGE_GAP = (3, 8)                 # 秒：同一个客户端连续打开两个网址之间随机停多久
MAX_HOT = 5                       # read_video 的热评最多留几条（页面一次给 5 条）
# 素材任务多读热评（为了接梗）：评论列表里用真实滚轮让页面自己加载更多页，最多 HOT_TARGET 条
HOT_TARGET = 20
MAX_HOT_WHEELS = 5                # 最多滚几次
HOT_WHEEL_DELTA = 700
HOT_PAGE_SECONDS = 45             # 读评论页最多花这么久（页面时间）
SESSION_COOKIES = ("sessionid", "sessionid_ss")      # 登录后才有的 cookie 名（只看名字，不看值）
BROWSER_COOKIE_FIELDS = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")
BUSY_TEXT = "浏览器正忙，稍后再试"
LOGIN_LOST = "抖音登录已失效，请重新扫码"
NO_POSTS_TEXT = "没读到这个博主的作品列表（博主号可能改了，或页面改版）"
NO_PROFILE_TEXT = "读不到这个博主的资料（抖音说没有这个用户或参数不对），请核对博主主页网址对不对"
NO_NAME_TEXT = "这个博主没有可用的昵称"
NO_COMMENTS_TEXT = "没读到这个视频的评论（视频可能已删除，或评论区已关闭）"

# 发送
MAX_CHARS = 100                    # 一条评论最多几个字符：真实上限要 G1 核对，先取保守值；超过的稿子不发（NOT_SENT）
READBACK_TIMES = (5.0, 15.0, 25.0)  # 秒：从按下「发送」算起第几秒各回读一次
READY_WAIT = 5.0                   # 秒：等评论框、输入框、发送按钮出现或可点，各最多等这么久
POLL_STEP = 0.5
PUBLISH_WAIT = 15                  # 秒：点「发送」后最多等发布接口的响应这么久
NOT_CONFIRMED_TEXT = "抖音评论框的选择器还没确认（要在使用者在场时读一次），这次没发"
EMPTY_TEXT = "评论内容是空的，这次没发"
TOO_LONG_TEXT = "评论太长（超过 %d 个字符），这次没发"
ALREADY_MINE_TEXT = "这个号已经评论过这个视频，这次没发"
NO_BOX_TEXT = "点不到评论框，这次没发"
NO_EDITOR_TEXT = "点了评论框，但输入框没有出来，这次没发"
MANY_EDITORS_TEXT = "页面上有不止一个看得见的输入框，这次没发"
MISMATCH_TEXT = "输入框里的文字和要发的不一致，这次没发"
SEND_NOT_READY_TEXT = "文字输进去了，但「发送」一直不能点，这次没发"
SEND_GONE_TEXT = "「发送」按钮没点到，这次没发"
NO_RESPONSE_TEXT = "点了发送，但没等到抖音的回应，请到抖音里看这条评论发出去没有"
REFUSED_TEXT = "抖音拒收了这条评论（错误 %s）"
WRONG_CONTENT_TEXT = "抖音回了发布成功，但发出去的内容和稿子对不上，请到抖音里看一下"
UNVERIFIED_TEXT = "已发出，回读时暂时没在评论区看到（还在审核或评论很多时常见），可以到视频下看一眼"


class Selectors:
    """评论框、输入框、发送按钮的页面元素（JS 表达式，求值为元素或 null）和发布接口路径。
    这些要在使用者在场时读一次才能填（G1）：有一项是 None 就不发（NOT_SENT）。
    editor_count_js 求值为「页面上现在看得见的输入框有几个」。"""

    def __init__(self, box_js: str | None = None, editor_js: str | None = None, send_js: str | None = None,
                 editor_count_js: str | None = None, publish_path: str | None = None) -> None:
        self.box_js, self.editor_js, self.send_js = box_js, editor_js, send_js
        self.editor_count_js, self.publish_path = editor_count_js, publish_path

    @property
    def confirmed(self) -> bool:
        return all((self.box_js, self.editor_js, self.send_js, self.editor_count_js, self.publish_path))


# G1（使用者在场）读到的：评论框 .comment-input-inner-container；输入框是 Draft.js 编辑器
# .public-DraftEditor-content（contenteditable，页面上只有这一个看得见）；发送按钮是评论框右边那组图标里最后一个 span，
# 输入文字之后才显示（点它真的发出了一条评论，使用者在抖音里看到了）。类名里 McY63d8B 之类的哈希会变，不用。
# 发布接口路径 publish_path：G1 时没读到请求； 上线后三条评论都记成「结果未确认」，原因就是当时猜的带斜杠路径不对。
# 现在改成从抖音页面自己已加载的脚本里读到的路径 /aweme/v1/web/comment/publish（没有结尾斜杠；只读脚本，没发任何请求）。
# 若线上仍记「结果未确认」，再在使用者在场时用一次真发核对响应里 cid 的位置。路径不对的后果始终是「结果未确认」（不会重发、不会乱发）。
# 已知：用脚本点评论框（CDP 的鼠标事件）在带窗口的浏览器里没有拿到焦点、输入框没出现，使用者自己点就出现——
# 很可能是窗口没有系统焦点；服务器上的浏览器是否也这样，要上线后第一次试发时才知道（点不开就是 NOT_SENT，安全）。
SELECTORS = Selectors(
    box_js="document.querySelector('.comment-input-inner-container')",
    editor_js="document.querySelector('.comment-input-inner-container .public-DraftEditor-content')",
    send_js="document.querySelector('.comment-input-inner-container .commentInput-right-ct > div > span:last-child')",
    editor_count_js="[...document.querySelectorAll('.public-DraftEditor-content')].filter(e => e.offsetParent !== null).length",
    publish_path="/aweme/v1/web/comment/publish")

# 评论列表的中心点（真实滚轮要滚在评论列表上）
COMMENT_LIST_POINT_JS = """(() => {
  const l = document.querySelector('[data-e2e="comment-list"]');
  if (!l) return null;
  const r = l.getBoundingClientRect();
  if (!(r.width > 0 && r.height > 0)) return null;
  return {x: Math.round(r.left + r.width / 2), y: Math.round(Math.min(Math.max(r.top + r.height / 2, 80), innerHeight - 80))};
})()"""
# 滚到页面底，让页面自己再取下一页作品
SCROLL_JS = "(() => { window.scrollTo(0, document.body.scrollHeight); return true; })()"
# 验证码：网址带 captcha／verify，或页面上有「看得见」的验证元素，或出现固定文字。
# 不把单独的「验证码」算进文字：抖音登录弹窗本身有「短信验证码登录」。
CAPTCHA_JS = """(() => {
  const url = location.href.toLowerCase();
  const text = (document.body && document.body.innerText || '');
  const seen = e => { const r = e.getBoundingClientRect(); return e.offsetParent !== null && r.width > 0 && r.height > 0; };
  const el = [...document.querySelectorAll('#captcha_container, [class*="captcha"], [id*="captcha"], iframe[src*="verify"], iframe[src*="captcha"]')].some(seen);
  const words = ['拖动滑块', '请完成下列验证', '安全验证', '请按顺序点击'];
  return {url_hit: /captcha|verify/.test(url), el_hit: el, text_hit: words.some(w => text.includes(w))};
})()"""



# ---------------------------------------------------------------- 映射

def to_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def map_video(raw: dict[str, Any]) -> dict[str, Any]:
    """作品列表里的一条 → scan_result 认得的视频（键同视频号小助手上报的）。aweme_id 是视频 id；create_time 是秒。"""
    stats = raw.get("statistics") if isinstance(raw.get("statistics"), dict) else {}
    return {"object_id": str(raw.get("aweme_id") or ""), "nonce_id": "",
            "description": str(raw.get("desc") or ""), "published_at": to_int(raw.get("create_time")),
            "comment_count": to_int(stats.get("comment_count")), "like_count": to_int(stats.get("digg_count"))}


def map_hot(raw: dict[str, Any]) -> dict[str, Any]:
    """评论 → 热评：只留文字和点赞数，绝不留评论者的昵称、用户名。"""
    return {"content": str(raw.get("text") or ""), "like_count": to_int(raw.get("digg_count"))}


def _ids_of(raw: dict[str, Any]) -> set[str]:
    user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
    return {str(user.get(k)) for k in ("uid", "sec_uid", "unique_id", "short_id") if user.get(k)}


def _kind(text: str) -> str:
    """响应正文开头是什么类别（只看类别，不带内容）：空／{／[／<／其他。"""
    head = text.lstrip()[:1]
    return "空" if not text else {"{": "{", "[": "[", "<": "<"}.get(head, "其他")


def diag(responses: list[dict[str, Any]], path: str) -> str:
    """这一批响应里路径是 path 的，每个的状态码、正文长度、开头类别（给「读不出来」的错误提示用，不带正文）。"""
    rows = [f"HTTP {r.get('status')}、正文 {len(str(r.get('text') or ''))} 字符、开头{_kind(str(r.get('text') or ''))}"
            + ("、录制开始前就在途" if r.get("late") else "")
            for r in responses or [] if isinstance(r, dict) and urlsplit(str(r.get("url") or "")).path == path]
    return "；".join(rows) if rows else "没有收到"


def _parse(responses: list[dict[str, Any]], path: str) -> list[dict[str, Any]]:
    """这一批响应里路径是 path 的，按收到的顺序解析成 dict；status_code 不是 0 → ChannelsError。
    不是 JSON 的（页面同一个请求发了几次，没收完或被取消的那次正文是空的）：只要还有一个读得出来的就跳过它，
    一个都没有才报错，错误提示里带上每个响应的状态码、正文长度、开头类别，下次出问题能看出是空内容、网页还是别的。"""
    out: list[dict[str, Any]] = []
    unreadable = 0
    for r in responses or []:
        if not isinstance(r, dict) or urlsplit(str(r.get("url") or "")).path != path:
            continue
        try:
            body = json.loads(str(r.get("text") or ""))
        except ValueError:
            body = None
        if not isinstance(body, dict):
            unreadable += 1
            continue
        if body.get("status_code") not in (0, None):
            raise ChannelsError(f"抖音返回错误 {body.get('status_code')}")
        out.append(body)
    if unreadable and not out:
        raise ChannelsError(f"抖音返回的不是 JSON（{diag(responses, path)}）")
    return out


def _identity_verdict(hits: list[dict[str, Any]]) -> str:
    """首页上页面自己取的「我是谁」（IDENTITY_PATHS）里：给出身份 → "in"；明确没登录（HTTP 401、错误码 8）→ "out"；
    读不出、没有、又有又冲突 → ""（没能核对）。"""
    seen_in = seen_out = False
    for r in hits or []:
        if not isinstance(r, dict) or urlsplit(str(r.get("url") or "")).path not in IDENTITY_PATHS:
            continue
        if r.get("status") == 401:
            seen_out = True
            continue
        try:
            body = json.loads(str(r.get("text") or ""))
        except ValueError:
            continue
        if not isinstance(body, dict):
            continue
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        if 8 in (body.get("status_code"), body.get("error_code"), data.get("error_code")):
            seen_out = True
            continue
        user = body.get("user") if isinstance(body.get("user"), dict) else {}
        for who in (user.get("uid"), user.get("sec_uid"), data.get("user_id_str"), data.get("user_id"), data.get("uid")):
            if who not in (None, "", 0, "0", "null", "None") and not isinstance(who, (bool, dict, list)):
                seen_in = True
                break
    return "out" if seen_out and not seen_in else "in" if seen_in and not seen_out else ""


def _parse_raw(responses: list[dict[str, Any]], path: str) -> list[dict[str, Any]]:
    """同 _parse，但不因 status_code 抛错（发布接口的错误码要交给调用方判断）；不是 JSON 的当没有。"""
    out = []
    for r in responses or []:
        if not isinstance(r, dict) or urlsplit(str(r.get("url") or "")).path != path:
            continue
        try:
            body = json.loads(str(r.get("text") or ""))
        except ValueError:
            continue
        if isinstance(body, dict):
            out.append(body)
    return out


def _first_allowed(urls: Any) -> str:
    """地址列表里第一个在白名单里的（https、主机后缀属于抖音的 CDN）；没有返回空串。"""
    for u in urls if isinstance(urls, list) else []:
        if isinstance(u, str) and media_fetch.host_suffix(u):
            return u
    return ""


def pick_media(detail: dict[str, Any]) -> media_fetch.Media:
    """从页面自己取回的视频详情里解出下载地址：最低码率的一档视频、单独的音频流、封面，和地址过期时间、时长。
    地址只在内存里用；不在白名单的主机（例如抖音自己的播放入口 www.douyin.com/aweme/v1/play/）一律不要。"""
    aweme = detail.get("aweme_detail") if isinstance(detail.get("aweme_detail"), dict) else {}
    video = aweme.get("video") if isinstance(aweme.get("video"), dict) else {}
    gears = [g for g in video.get("bit_rate") or [] if isinstance(g, dict) and isinstance(g.get("play_addr"), dict)]
    gears.sort(key=lambda g: to_int(g.get("bit_rate")) or 1 << 60)           # 码率最低的在前
    video_url = ""
    for g in gears:
        video_url = _first_allowed(g["play_addr"].get("url_list"))
        if video_url:
            break
    if not video_url and isinstance(video.get("play_addr"), dict):
        video_url = _first_allowed(video["play_addr"].get("url_list"))
    audio_url = ""
    for b in video.get("bit_rate_audio") or []:
        meta = b.get("audio_meta") if isinstance(b, dict) and isinstance(b.get("audio_meta"), dict) else {}
        ul = meta.get("url_list")
        urls = [ul.get("main_url"), *(ul.get("backup_url") or [])] if isinstance(ul, dict) else ul
        audio_url = _first_allowed(urls)
        if audio_url:
            break
    cover = video.get("cover") if isinstance(video.get("cover"), dict) else {}
    return media_fetch.Media(video_url=video_url, audio_url=audio_url, cover_url=_first_allowed(cover.get("url_list")),
                             expires=to_int(video.get("cdn_url_expired")),
                             duration=to_int(video.get("duration")) // 1000)


class _Tab:
    def __init__(self, page: Any) -> None:
        self.page = page
        self.pressed_send = False       # 从去点「发送」那一刻起为真：之后的浏览器错误都不知道发出去没有


class DouyinWebClient:
    platform = "douyin_web"

    def __init__(self, pool: Any = None, *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 rand: Callable[[float, float], float] = random.uniform) -> None:
        self.pool = pool
        self._sleep = sleep
        self._clock = clock
        self._rand = rand
        self._cookies: list[dict[str, Any]] = []
        self._profile = ""
        self._uid = ""
        self._nickname = ""
        self._opened_at: float | None = None
        self.selectors = SELECTORS
        self.media_fetcher = media_fetch.fetch_material      # 下载并拆视频（测试里换成假的）
        self.nicknames: dict[str, str] = {}          # sec_uid → 昵称：读主页时顺手记下的，执行者拿去写回博主
        self.on_nickname: Any = None                 # 执行者给的回调 (sec_uid, 昵称)：读主页一读到名字就通知，不等翻页

    # ---- 会话 ----

    def import_session(self, state: dict[str, Any]) -> None:
        cookies = state.get("cookies")
        self._cookies = [dict(c) for c in cookies if isinstance(c, dict)] if isinstance(cookies, list) else []
        self._profile = str(state.get("profile") or "")
        self._uid = str(state.get("uid") or state.get("finder_username") or "")
        self._nickname = str(state.get("nickname") or "")

    def export_session(self) -> dict[str, Any]:
        return {"cookies": [dict(c) for c in self._cookies], "profile": self._profile,
                "uid": self._uid, "nickname": self._nickname}

    def _take_browser_cookies(self, page: Any) -> None:
        """用完页面，把浏览器手上抖音的 cookie 拿回来（同 KuaishouClient）。拿不到就算了，绝不抛错。"""
        try:
            got = page.cookies()
        except Exception:  # noqa: BLE001 —— 只是顺手同步
            return
        fresh: dict[tuple[str, str, str], dict[str, Any]] = {}
        for c in got if isinstance(got, list) else []:
            domain = str(c.get("domain") or "") if isinstance(c, dict) else ""
            if not isinstance(c, dict) or not c.get("name") or not (
                    domain.lstrip(".") == "douyin.com" or domain.endswith(".douyin.com")):
                continue
            fresh[(str(c["name"]), domain, str(c.get("path") or "/"))] = {k: c[k] for k in BROWSER_COOKIE_FIELDS if k in c}
        if not fresh:
            return
        merged = []
        for old in self._cookies:
            key = (str(old.get("name")), str(old.get("domain") or ""), str(old.get("path") or "/"))
            merged.append(fresh.pop(key, old))
        self._cookies = merged + list(fresh.values())

    # ---- 浏览器 ----

    def _browser_key(self) -> str:
        """和 douyin.py 同一个函数、同一个 key：同一个号的浏览器只开一个，两边互相排队。"""
        return douyin_browser_key(self._uid, self._profile)

    def release_browser(self) -> None:
        if self.pool is not None:
            self.pool.close(self._browser_key())

    @contextmanager
    def _browser(self, *, sending: bool = False) -> Iterator[_Tab]:
        """这个号的浏览器页面。读路径：浏览器忙 → BrowserBusyError，其他浏览器错误 → ChannelsError，code 都是 None。
        发送路径：还没去点「发送」时同样这两种，但 code 是 NOT_SENT（明确没发出）；已经去点「发送」之后
        （tab.pressed_send）漏到这里的浏览器错误，一律是 NeedsManualCheck（不知道发出去没有）。"""
        not_sent = NOT_SENT if sending else None
        if self.pool is None:
            raise ChannelsError("没有可用的浏览器", code=not_sent)
        profile = self._profile or profile_name("douyin", self._uid)
        tab: _Tab | None = None
        try:
            with self.pool.page(self._browser_key(), self.pool.profile_root / profile,
                                cookies=[dict(c) for c in self._cookies] or None) as page:
                tab = _Tab(page)
                try:
                    yield tab
                finally:
                    self._take_browser_cookies(page)
        except BrowserError as e:
            if tab is not None and tab.pressed_send:
                raise NeedsManualCheck(NO_RESPONSE_TEXT) from e
            if isinstance(e, BrowserBusy):
                raise BrowserBusyError(BUSY_TEXT, code=not_sent) from e
            if sending:
                raise ChannelsError(f"浏览器出错（{type(e).__name__}），评论没有发出", code=NOT_SENT) from e
            raise ChannelsError(f"浏览器读取失败：{type(e).__name__}") from e

    @contextmanager
    def human_page(self) -> Iterator[Any]:
        """人工过验证：这个号的浏览器页面（拿不到同 _browser 的报错）。网页只拿它截图、看验证、转发使用者自己的鼠标，
        程序自己不点。"""
        with self._browser() as tab:
            yield tab.page

    @staticmethod
    def captcha_visible(page: Any) -> bool:
        """页面上验证还在不在（同 check_page 的判断，只读）。"""
        got = page.evaluate(CAPTCHA_JS) or {}
        return isinstance(got, dict) and bool(got.get("url_hit") or got.get("el_hit") or got.get("text_hit"))

    def _space_out(self) -> None:
        """打开新页面前：距上次打开不足随机的 3–8 秒就停够差额（跨 with 块也算）。第一次打开不停。"""
        if self._opened_at is not None:
            gap = self._rand(*PAGE_GAP)
            waited = max(0.0, self._clock() - self._opened_at)
            if waited < gap:
                self._sleep(gap - waited)

    def check_page(self, tab: _Tab) -> None:
        """页面弹了验证码 → CaptchaError；没有登录的会话 cookie → AuthExpired。只看 cookie 的名字。"""
        got = tab.page.evaluate(CAPTCHA_JS) or {}
        if isinstance(got, dict) and (got.get("url_hit") or got.get("el_hit") or got.get("text_hit")):
            raise CaptchaError(evidence=evidence_of(tab.page, hits_text(got)))
        names = {str(c.get("name")) for c in (tab.page.cookies() or []) if isinstance(c, dict)}
        if not names & set(SESSION_COOKIES):
            raise AuthExpired(LOGIN_LOST)

    def _open(self, tab: _Tab, url: str, paths: list[str], *, settle: float = 0.0,
              wait: float | None = None) -> list[dict[str, Any]]:
        self._space_out()
        try:
            if settle > 0 or wait is not None:                   # 只有要等页面发完几批请求的才带这两个参数
                hits = tab.page.capture(url, paths, wait if wait is not None else 15, settle)
            else:
                hits = tab.page.capture(url, paths)
        finally:
            self._opened_at = self._clock()
        self.check_page(tab)
        return hits

    # ---- 读 ----

    def check_login(self) -> None:
        """重新检查登录：打开抖音首页，没有登录的会话 cookie → AuthExpired，弹了验证码 → CaptchaError。
        cookie 在不代表登录有效（会话被平台作废了 cookie 还在），所以还要看页面自己取回的「我是谁」（IDENTITY_PATHS）：
        给出身份才算有效；明确说没登录（HTTP 401、错误码 8）→ AuthExpired；读不出、没取到（接口改了、页面没发）
        → 照 的老规则算有效（cookie 在就过）并记一条警告——IDENTITY_PATHS 还没在真页面上核对，
        不能因为认不出就把已重新扫码的执行者一直卡在「登录失效」（审查）。只读页面自己发的请求。"""
        with self._browser() as tab:
            hits = self._open(tab, HOME, list(IDENTITY_PATHS), wait=CHECK_WAIT)
        verdict = _identity_verdict(hits)
        if verdict == "out":
            raise AuthExpired(LOGIN_LOST)
        if verdict != "in":
            log.warning("%s：先照老规则按 cookie 算有效", NOT_CHECKED_TEXT)

    # ---- 博主名字 ----

    def _remember_name(self, hits: list[dict[str, Any]], sec_uid: str) -> str:
        """页面自己取回的用户资料里，sec_uid 对得上的那一个的昵称，记进 self.nicknames（空昵称、对不上的不记）。返回昵称或空串。"""
        try:
            bodies = _parse(hits, PROFILE)
        except ChannelsError:
            return ""
        for body in bodies:
            user = body.get("user") if isinstance(body.get("user"), dict) else {}
            name = " ".join(str(user.get("nickname") or "").split())[:100]
            if name and str(user.get("sec_uid") or "") == str(sec_uid):
                self.nicknames[str(sec_uid)] = name
                if callable(self.on_nickname):
                    try:
                        self.on_nickname(str(sec_uid), name)
                    except Exception:  # noqa: BLE001 —— 回调出错不影响读主页
                        pass
                return name
        return ""

    @staticmethod
    def _why_no_posts(hits: list[dict[str, Any]]) -> str:
        """没读到作品列表时的说法：用户资料接口返回了错误（博主主页网址不对、号被封、已注销）就直接说，不当成页面改版。"""
        try:
            profile = _parse(hits, PROFILE)
        except ChannelsError as e:
            return f"{NO_POSTS_TEXT}（{e}）"
        for body in profile:
            user = body.get("user") if isinstance(body.get("user"), dict) else {}
            if not user:
                return NO_PROFILE_TEXT
        return NO_POSTS_TEXT

    def read_nickname(self, sec_uid: str) -> str:
        """博主的昵称：打开博主主页，读页面自己取回的用户资料（sec_uid 要对得上）。读不到、对不上、昵称是空的是 ChannelsError。"""
        with self._browser() as tab:
            # 录到页面安静下来再读：只录第一个响应时常常拿到空正文（和作品列表同一个问题），读名字就白白失败
            hits = self._open(tab, USER_URL + quote(str(sec_uid), safe=""), [PROFILE], settle=NAME_SETTLE, wait=NAME_WAIT)
            name = self._remember_name(hits, sec_uid)
            if not name:
                try:
                    bodies = _parse(hits, PROFILE)
                except ChannelsError as e:
                    raise ChannelsError(f"读博主名字失败：{e}") from None
                raise ChannelsError(NO_PROFILE_TEXT if not bodies or not bodies[0].get("user") else NO_NAME_TEXT)
            return name

    def _readable(self, hits: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
        """一批响应里作品列表读得出来的（按到达顺序）和「录制开始前就在途、没录到正文」的个数。
        late 的不当成「不是 JSON」去解析；读得出来的一个都没有、也没有 late 时才报错（带诊断）。"""
        mine = [h for h in hits if isinstance(h, dict) and urlsplit(str(h.get("url") or "")).path == POSTS]
        late = sum(1 for h in mine if h.get("late"))
        rows = [h for h in hits if not (isinstance(h, dict) and h.get("late"))]
        return _parse(rows, POSTS) if len(mine) > late else [], late

    def list_videos(self, sec_uid: str, max_videos: int) -> tuple[list[dict[str, Any]], bool]:
        """博主的作品（新的在前，最多 max_videos 条），和「主页翻到底了没有」。
        打开主页，录到页面安静下来（它自己会连发几页作品列表）；不够再用真实的鼠标滚轮分步滚，页面自己一批批加载，
        每批同样录到安静。某一页读不到正文（录制开始前就在途的 late）：这次不当成翻到底（reached_end 为假），照读别的页，
        下一轮扫描再读；一次也没读到作品列表是 ChannelsError。"""
        videos: list[dict[str, Any]] = []
        seen: set[str] = set()
        more, missed, responses, wheels, quiet = True, False, 0, 0, 0
        with self._browser() as tab:
            hits = self._open(tab, USER_URL + quote(str(sec_uid), safe=""), [PROFILE, POSTS],
                              settle=POSTS_SETTLE, wait=POSTS_WAIT)
            self._remember_name(hits, sec_uid)
            try:
                bodies, late = self._readable(hits)
            except ChannelsError as e:                       # 读不出来：把用户资料那一个响应的情况也说出来，方便判断
                raise ChannelsError(f"{e}；用户资料响应：{diag(hits, PROFILE)}") from None
            if not bodies:
                raise ChannelsError(self._why_no_posts(hits) if not late else f"{NO_POSTS_TEXT}（{diag(hits, POSTS)}）")
            while True:
                responses += len(bodies) + late
                missed = missed or bool(late)
                for body in bodies:
                    for raw in body.get("aweme_list") or []:
                        v = map_video(raw) if isinstance(raw, dict) else None
                        if v and v["object_id"] and v["object_id"] not in seen:
                            seen.add(v["object_id"])
                            videos.append(v)
                    more = bool(body.get("has_more"))
                if len(videos) >= max_videos or not more or wheels >= MAX_WHEELS or responses >= MAX_POST_RESPONSES:
                    break
                wheels += 1
                self._sleep(self._rand(*WHEEL_GAP))                  # 像人一样隔一会儿再滚
                try:
                    got = tab.page.wheel_capture(*WHEEL_POINT, WHEEL_DELTA, [POSTS], WHEEL_WAIT, POSTS_SETTLE)
                    bodies, late = self._readable(got)
                except ChannelsError:                                # 这一批读不出来：已读到的照用，不当成翻到底
                    missed = True
                    bodies, late = [], 0
                if not bodies and not late:
                    quiet += 1
                    if quiet >= 2:                                   # 连着两次滚了没有新的一页：页面不再加载了
                        missed = missed or more                      # 还说有更多却不加载：不当成翻到底
                        break
                    bodies = []
                    continue
                quiet = 0
            self.check_page(tab)
        return videos[:max_videos], (not more) and not missed

    def read_video(self, aweme_id: str) -> dict[str, Any]:
        """视频页：文案、评论总数、热评（只留文字和点赞数，最多 MAX_HOT 条）、这个号自己的评论是否已在第一页里。
        没读到评论响应是 ChannelsError（视频删了、评论区关了、页面改版），只影响这一个视频。"""
        with self._browser() as tab:
            hits = self._open(tab, VIDEO_URL + quote(str(aweme_id), safe=""), [COMMENTS, DETAIL])
            comments = _parse(hits, COMMENTS)
            if not comments:
                raise ChannelsError(NO_COMMENTS_TEXT)
            detail = next(iter(_parse(hits, DETAIL)), {}).get("aweme_detail")
            detail = detail if isinstance(detail, dict) else {}
        rows = [r for r in comments[0].get("comments") or [] if isinstance(r, dict)]
        stats = detail.get("statistics") if isinstance(detail.get("statistics"), dict) else {}
        total = to_int(comments[0].get("total")) or to_int(stats.get("comment_count"))
        mine = bool(self._uid) and any(self._uid in _ids_of(r) for r in rows)
        return {"description": str(detail.get("desc") or ""), "comment_count": total,
                "hot_comments": [map_hot(r) for r in rows[:MAX_HOT]], "mine": mine}

    # ---- 素材（读懂视频再评论）----

    def collect_material(self, aweme_id: str, want_audio: bool = False, work_dir: Any = None) -> dict[str, Any]:
        """评论博主的素材任务：读热评（页面自己取回的评论响应，最多 HOT_TARGET 条，只留文字和点赞数，不留昵称），
        再从页面自己取回的视频详情里解出视频、音频、封面的下载地址，下载下来拆成 16 张画面和（want_audio 时）音频，
        像视频号小助手一样交回（JPEG 画面 + m4a 音频）。下载和拆取在 media_fetch 里：白名单、大小上限、总期限、
        不带 cookie、不跟随重定向、临时文件拆完就删；任何一环失败都降级（画面→封面→只有热评），不抛异常。
        没读到评论响应是 ChannelsError（视频删了、评论区关了）。work_dir 是素材目录（None 就只用热评）。
        整个任务（读评论页 + 下载 + 抽取）有总期限 MATERIAL_TOTAL_SECONDS，到了交已拿到的部分。"""
        started = self._clock()
        deadline = started + media_fetch.MATERIAL_TOTAL_SECONDS
        with self._browser() as tab:
            hits = self._open(tab, VIDEO_URL + quote(str(aweme_id), safe=""), [COMMENTS, DETAIL])
            comments = _parse(hits, COMMENTS)
            if not comments:
                raise ChannelsError(NO_COMMENTS_TEXT)
            rows = self._more_hot(tab, [r for r in comments[0].get("comments") or [] if isinstance(r, dict)], started)
            hot = [map_hot(r) for r in rows[:HOT_TARGET]]
            detail = next(iter(_parse(hits, DETAIL)), {})
        media = pick_media(detail)
        fetched = self.media_fetcher(media, want_audio=want_audio, work_dir=work_dir, deadline=deadline,
                                     clock=self._clock, sleep=self._sleep)
        used = [u for u in ("frames", "cover", "audio") if u in fetched.used]
        if hot:
            used.append("comments")
        note = "下载诊断：" + "；".join(fetched.notes)
        return {"kind": "video", "frames": fetched.frames, "audio": fetched.audio,
                "audio_format": "m4a" if fetched.audio else "", "duration": int(fetched.duration or 0), "music": "",
                "comments": hot, "used": used, "note": note[:200]}

    def _more_hot(self, tab: _Tab, first: list[dict[str, Any]], started: float) -> list[dict[str, Any]]:
        """第一页之后，在评论列表上用真实滚轮让页面自己加载更多页，凑够 HOT_TARGET 条（按 cid 去重）。读不出来就读到哪算哪。"""
        rows = list(first)
        seen = {str(r.get("cid") or "") for r in rows}
        try:
            pos = tab.page.evaluate(COMMENT_LIST_POINT_JS)
        except Exception:  # noqa: BLE001 —— 找不到评论列表就只用第一页
            return rows
        if not isinstance(pos, dict) or len(rows) >= HOT_TARGET:
            return rows
        for _ in range(MAX_HOT_WHEELS):
            if len(rows) >= HOT_TARGET or self._clock() - started > HOT_PAGE_SECONDS:
                break
            self._sleep(self._rand(*WHEEL_GAP))
            try:
                got = tab.page.wheel_capture(pos.get("x", 700), pos.get("y", 450), HOT_WHEEL_DELTA, [COMMENTS],
                                             WHEEL_WAIT, POSTS_SETTLE)
                bodies = _parse([h for h in got if not h.get("late")], COMMENTS)
            except ChannelsError:
                break
            new = [r for b in bodies for r in b.get("comments") or []
                   if isinstance(r, dict) and str(r.get("cid") or "") not in seen]
            if not new:
                break
            for r in new:
                seen.add(str(r.get("cid") or ""))
            rows += new
        return rows

    # ---- 写 ----

    @staticmethod
    def comment_text(content: Any) -> str:
        """发送流程第 1 步：换行换成空格，去掉首尾空白。空的、超过 MAX_CHARS 的抛 ChannelsError(code=NOT_SENT)（这时还没开页面）。"""
        text = str(content or "")
        for line_break in ("\r\n", "\r", "\n", "\x0b", "\x0c", "\x85", " ", " "):
            text = text.replace(line_break, " ")
        text = text.strip()
        if not text:
            raise ChannelsError(EMPTY_TEXT, code=NOT_SENT)
        if len(text) > MAX_CHARS:
            raise ChannelsError(TOO_LONG_TEXT % MAX_CHARS, code=NOT_SENT)
        return text

    def _wait_for(self, check: Callable[[], bool], limit: float = READY_WAIT) -> bool:
        steps = int(limit / POLL_STEP)
        for i in range(steps + 1):
            if check():
                return True
            if i < steps:
                self._sleep(POLL_STEP)
        return False

    def _clickable(self, tab: _Tab, element_js: str, *, wait: bool = True) -> bool:
        """点之前的就绪检查（遮罩、被挡）：过了才返回 True。wait=False 只求值一次（紧挨着按下之前不能再有等待）。"""
        return self._wait_for(lambda: tab.page.evaluate(ready_js(element_js)) == "ok", READY_WAIT if wait else 0.0)

    def send_comment(self, aweme_id: str, content: str) -> dict[str, str]:
        """给视频发一条一级评论。返回 {"outcome": "sent" | "sent_unverified", "detail": 文字}。
        先复查：视频页第一页评论里已经有这个号的评论 → AlreadyReplied（code NOT_SENT）。再点评论框、在输入框输入（不按回车）、
        核对文字、点「发送」，读页面自己发出的发布接口的响应，再从按下算起第 5、15、25 秒回读核对。
        点了「发送」之后不自动重发：出任何错、没等到响应都是 NeedsManualCheck；弹验证码是 CaptchaError。
        选择器还没确认（Selectors.confirmed 为假）一律不发。"""
        text = self.comment_text(content)
        sel = self.selectors
        if not sel.confirmed:
            raise ChannelsError(NOT_CONFIRMED_TEXT, code=NOT_SENT)
        box, editor, send, count, publish = sel.box_js, sel.editor_js, sel.send_js, sel.editor_count_js, sel.publish_path
        assert box and editor and send and count and publish
        url = VIDEO_URL + quote(str(aweme_id), safe="")
        with self._browser(sending=True) as tab:
            hits = self._open(tab, url, [COMMENTS])
            first = next(iter(_parse(hits, COMMENTS)), None)
            if first is None:
                raise ChannelsError(NO_COMMENTS_TEXT, code=NOT_SENT)
            rows = [r for r in first.get("comments") or [] if isinstance(r, dict)]
            if self._uid and any(self._uid in _ids_of(r) for r in rows):
                raise AlreadyReplied(ALREADY_MINE_TEXT, code=NOT_SENT)
            if not self._clickable(tab, box) or not tab.page.click(box):
                raise ChannelsError(NO_BOX_TEXT, code=NOT_SENT)
            if not self._wait_for(lambda: bool(tab.page.evaluate(present_js(editor)))):
                raise ChannelsError(NO_EDITOR_TEXT, code=NOT_SENT)
            if tab.page.evaluate(count) != 1:
                raise ChannelsError(MANY_EDITORS_TEXT, code=NOT_SENT)
            if not tab.page.click(editor):
                raise ChannelsError(NO_EDITOR_TEXT, code=NOT_SENT)
            tab.page.insert_text(text)
            typed = tab.page.evaluate("(() => { const e = " + editor + "; return e ? e.innerText : null; })()")
            if not isinstance(typed, str) or typed.replace("\xa0", " ").strip() != text:
                raise ChannelsError(MISMATCH_TEXT, code=NOT_SENT)
            if not self._clickable(tab, send):
                raise ChannelsError(SEND_NOT_READY_TEXT, code=NOT_SENT)
            if tab.page.evaluate(count) != 1:
                raise ChannelsError(MANY_EDITORS_TEXT, code=NOT_SENT)
            if not self._clickable(tab, send, wait=False):       # 紧挨着按下之前，不再有等待
                raise ChannelsError(SEND_NOT_READY_TEXT, code=NOT_SENT)
            tab.pressed_send = True
            pressed = self._clock()
            got = tab.page.click_capture(send, [publish], PUBLISH_WAIT)
            if got is None:                                       # 元素没点到：确实没按下去
                tab.pressed_send = False
                raise ChannelsError(SEND_GONE_TEXT, code=NOT_SENT)
            self._stop_if_captcha(tab)
            cid = self._published_cid(got, publish, text)
            return self._read_back(tab, url, cid, pressed)

    @staticmethod
    def _stop_if_captcha(tab: _Tab) -> None:
        """按下之后弹了验证码：只停下（CaptchaError，调用方记风险），不碰它、不重试。"""
        got = tab.page.evaluate(CAPTCHA_JS) or {}
        if isinstance(got, dict) and (got.get("url_hit") or got.get("el_hit") or got.get("text_hit")):
            raise CaptchaError(evidence=evidence_of(tab.page, hits_text(got)))

    @staticmethod
    def _published_cid(hits: list[dict[str, Any]], path: str, text: str) -> str:
        """发布接口的响应：没有响应 → NeedsManualCheck；status_code 不是 0 → 平台明确拒收（ChannelsError，code 是错误码）；
        成功但没有新评论的 cid、内容和稿子对不上 → NeedsManualCheck。返回新评论的 cid。"""
        bodies = _parse_raw(hits, path)
        if not bodies:
            raise NeedsManualCheck(NO_RESPONSE_TEXT)
        body = bodies[0]
        code = body.get("status_code")
        if code not in (0, None):
            raise ChannelsError(REFUSED_TEXT % code, code=code if isinstance(code, int) and code != 0 else -1)
        made = body.get("comment") if isinstance(body.get("comment"), dict) else {}
        cid = str(made.get("cid") or "")
        if not cid:
            raise NeedsManualCheck(NO_RESPONSE_TEXT)
        if str(made.get("text") or "").replace("\xa0", " ").strip() != text:
            raise NeedsManualCheck(WRONG_CONTENT_TEXT)
        return cid

    def _read_back(self, tab: _Tab, url: str, cid: str, pressed: float) -> dict[str, str]:
        """从按下算起第 5、15、25 秒各重新打开视频页看一次，第一页评论里有这条 cid 就是 sent；都没看到是 sent_unverified。
        回读时除了验证码的任何错误都当没看到（评论已经发出去了，不能因为回读出错而重发或报失败）。"""
        for at in READBACK_TIMES:
            wait = at - (self._clock() - pressed)
            if wait > 0:
                self._sleep(wait)
            try:
                hits = self._open(tab, url, [COMMENTS])
                rows = [r for b in _parse(hits, COMMENTS) for r in b.get("comments") or [] if isinstance(r, dict)]
            except CaptchaError:
                raise
            except (ChannelsError, BrowserError):
                continue
            if any(str(r.get("cid") or "") == cid for r in rows):
                return {"outcome": "sent", "detail": ""}
        return {"outcome": "sent_unverified", "detail": UNVERIFIED_TEXT}
