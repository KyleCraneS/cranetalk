"""小红书（creator.xiaohongshu.com、www.xiaohongshu.com）客户端：读的一半，和写的一半（回复一级评论和楼中楼）。

和 DouyinClient 同一套接口（nickname、finder_username、list_posts、list_comments、list_replies、reply、
import_session、export_session、check_login、ping），service.sync／service.send 不用改。字段、选择器来自 
对真页面的采样（tests/fixtures/platforms/xiaohongshu-*），这些是网页自己用的内部接口和页面结构，没有官方文件，改版时可能失效。

做法和抖音最大的不同：**读和写都经过浏览器页面**——打开页面，读页面自己发出的请求的响应（Page.capture）；
回复是在页面上像人一样点「回复」、输入、点「发送」。不自己拼签名请求、不用 HTTP、不用页面里的 fetch；
不改浏览器指纹、不做任何反检测。

读：

- 读笔记：打开笔记管理页，读页面自己取的笔记列表（POSTED）；每篇笔记的 xsec_token 记在内存里，打开笔记页要用。
- 读评论（R3 的读那一步）：打开这一篇的网址（带 xsec_token），读页面自己取的第一页 comment/page；
  还要更多页就把评论区滚到底，页面自己会取下一页，最多读 comment_pages 页（默认 3）。
  评论里自带的楼中楼记下来给 list_replies 用（每篇笔记重读时整篇换新）。
- 楼中楼开关（sync.reply_sub_comments）关着：不点「展开」，sub_comment_has_more 为真的那串楼中楼读不全
  （list_replies 抛 IncompleteReplies），也不给楼中楼单独成行。
- 开关打开：每串还有更多的楼中楼在页面上点「展开」（每串最多 comment_pages 次），读页面自己取的 sub/page 并进来；
  楼中楼里别人写的每一条各成一行（thread_rows），带上根评论 id 和它回的是谁。某一串没展开完只算这一串没读全
  （那几行的回复数是 None，service 转人工、自动不发），不算这一篇失败。
- 评论里没有「是不是号主」的字段（show_tags 里的 is_author 指的是笔记作者，公开笔记上不是我们）：靠 user_id 和号主 uid 比。
- 同一个号连续打开两个网址之间至少隔随机的 3–8 秒，按客户端算、跨 with 块也算（距上次打开不足就停够差额）；
  一个号同一时间只有一个页面（浏览器池本来就这样）。
- 绝不打开通知页（www.xiaohongshu.com/notification、you/mentions）。
- 登录失效 = 页面被带到 /login；要验证 = HTTP 461／471、JSON code 300011、或停在含 captcha／verify 的页面（只看域名和路径，
  不看参数：xsec_token 是随机串）。笔记删了、token 过期、没读到评论响应只算这一篇失败（ChannelsError，code 为 None），
  不当登录失效，同步接着读别的笔记。
- 读路径的错误一律 code 为 None（引擎不拿它去判登录失效）：浏览器忙是 BrowserBusyError，其他浏览器错误是 ChannelsError。

写（reply，回复一级评论或楼中楼；全程在同一个 with pool.page 块里，**点了「发送」之后绝不自动重发**）：
1. 文字先处理：换行换成空格（在输入框里按回车可能直接发出去），去掉首尾空白；超过 280 字不打开页面。
2. 带 anchorCommentId 打开这篇笔记（回楼中楼时锚点是它的根评论）。实测锚点对第 2 页以后的评论无效，
   所以以「在评论区滚动找，最多 comment_pages 页」为准。
3. 发送前用这次读到的楼中楼复查：号主回过不发；楼中楼没读全又没看到号主，要人到小红书里看过（person_checked）才发。
   回楼中楼时先把这串点「展开」读全（最多 comment_pages 次；看到这一条也不停），只有号主写的、回的正是这一条的
   才算回过（号主回根评论、回别的楼中楼不算）；这串里没有这一条、页面上没画出这一条，都是没找到。不看开关：
   库里已有的楼中楼行，开关关了照样能回。
4. 点这条评论自己的「回复」，等回复框出来（.engage-bar.active 里出现 .reply-content，才说明是「回复某条评论」，
   不是给笔记写评论），点回复框、插入文字，等「发送」不再是灰色。按「发送」前再核对两件事，任一不符就不按：
   回复对象那块（.reply-content）的文字里有这条评论的评论人昵称；回复框里的文字就是要发的这份。
5. 点「发送」的同时记页面自己的 comment/post 响应。
6. 发表响应：461／471、300011、验证页 → 要验证；HTTP 5xx（不管 body 写什么）→ 「结果未确认」；
   其他错误码 → 平台拒收（带平台原文）；code 0 并带新评论 id → 第 7 步；
   等不到、看不懂 → 「结果未确认」（NeedsManualCheck）。新评论 id 按 data.comment.id 取（真响应还没采到， 核对）。
7. 停几秒，再带锚点打开一次，在这条评论（回楼中楼时是它的根评论）那串楼中楼里找新 id
   （没读全就点「展开」，最多 comment_pages 次）；看到才算发出，看不到或这一步出任何错都是「结果未确认」。
错误的分法：点「发送」之前出错是「没发出」——一般错误、浏览器忙都带 code=NOT_SENT，登录失效（AuthExpired）、
要验证（RiskControl）照原样抛（引擎把这条放回待发送）；点了「发送」之后只有平台明确拒收（RiskControl、带平台错误码的
ChannelsError）算没发出，其余一切不确定都是 NeedsManualCheck（code 为 None，不自动重发，请人到小红书里看）。
页面上找元素的 JS 片段只认看得见的元素（宽高都大于 0）：浏览器层对零尺寸的元素也会照点，点到别处。
限制：页面设了平滑滚动时 Page.click 可能点偏（Chrome 109 的 scrollIntoView 不认 behavior:'instant'）；
点偏到别的评论会被上面的昵称核对拦下，点偏回复框、「发送」只会变成没发出或未确认。
"""
from __future__ import annotations

import json
import random
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator
from urllib.parse import urlencode, urlsplit

from ..browser.cdp import BrowserError
from ..browser.pool import BrowserBusy
from ..client import (AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, IncompleteReplies,
                      NeedsManualCheck, RepliesUnreadable, RiskControl)
from .douyin import NOT_SENT, parse_time, reply_count_of, to_count
from .login import profile_name

NOTE_MANAGER = "https://creator.xiaohongshu.com/new/note-manager"
NOTE_URL = "https://www.xiaohongshu.com/explore/"
POSTED = "/api/galaxy/v2/creator/note/user/posted"
USER_INFO = "/api/galaxy/user/info"
COMMENT_PAGE = "/api/sns/web/v2/comment/page"
SUB_PAGE = "/api/sns/web/v2/comment/sub/page"
COMMENT_POST = "/api/sns/web/v1/comment/post"
PING_FRESH_SECONDS = 600
PAGE_GAP = (3, 8)
DEFAULT_COMMENT_PAGES = 3
# 把评论区滚到底，页面自己会取下一页 comment/page（采样核对过：滚动容器是 .note-scroller）
SCROLL_COMMENTS_JS = ("(() => { const s = document.querySelector('.note-scroller'); "
                      "if (!s) return false; s.scrollTop = s.scrollHeight; return true; })()")
# 从浏览器拿回来的 cookie 只留这些字段（Storage.getCookies 还带 size、session 这类只读的）
BROWSER_COOKIE_FIELDS = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")
RISK_HTTP = (461, 471)
RISK_CODES = (300011,)
RISK_URL_MARKERS = ("captcha", "verify")
MAX_THREADS = 5000

MAX_REPLY_CHARS = 280                # 一条回复最多几个字（caps 里的 280，实测后再改）
READBACK_DELAY = 5.0                 # 秒：点了发送、拿到新评论 id 之后，隔多久再打开一次核对
READY_WAIT = 5.0                     # 秒：等「回复」按钮、回复框、「发送」可点，各最多等这么久
POLL_STEP = 0.5                      # 秒：等的时候隔多久看一次
POST_WAIT = 15                       # 秒：点「发送」后最多等发表响应这么久
SUB_WAIT = 10                        # 秒：点「展开」后最多等 sub/page 这么久

LOGIN_LOST = "小红书登录已失效，请重新扫码"
OTHER_ACCOUNT = "这份登录属于另一个小红书号，请用这个号重新扫码"
RISK_TEXT = "小红书要求安全验证，需要在小红书网页里手动处理"
BUSY_TEXT = "浏览器正忙，稍后再试"
OWNER_REPLIED_TEXT = "已经回复过（号主在小红书里回过这条评论），这次没发"
NOT_FOUND_TEXT = "笔记页上没找到这条评论，这次没发"
NO_RESPONSE_TEXT = "点了发送，但没等到小红书的回应，请到小红书里查看这条评论有没有回复"
UNCONFIRMED_TEXT = "小红书回了发表成功，但重新打开没看到这条回复，请到小红书里查看"
EMPTY_TEXT = "回复内容是空的，这次没发"
NO_ID_TEXT = "缺少评论 id，没法回复"
NO_NOTE_TEXT = "笔记管理里没找到这篇笔记，没法打开它回复，这次没发"
NO_REPLY_BUTTON_TEXT = "笔记页上点不到这条评论的「回复」，这次没发"
NO_INPUT_TEXT = "点了「回复」，但回复框没有出来，这次没发"
SEND_NOT_READY_TEXT = "文字输进去了，但「发送」一直是灰的，这次没发"
SEND_GONE_TEXT = "「发送」按钮不见了，没有点下去，这次没发"
WRONG_TARGET_TEXT = "回复框里显示的回复对象不是这条评论，这次没发"
NO_NICKNAME_TEXT = "读不到这条评论的评论人昵称，核对不了回复对象，这次没发"
INPUT_MISMATCH_TEXT = "回复框里的文字和要发的不一致，这次没发"


def server_error_text(status: int) -> str:
    """点了发送、发表接口回了 5xx：服务器那边出了错，不知道收下没有。"""
    return f"点了发送，但小红书回了服务器错误（HTTP {status}），不确定发出去没有，请到小红书里查看这条评论有没有回复"


def _squash(text: str) -> str:
    """比对昵称用：&nbsp; 当空格，连续空白并成一个，去掉首尾。"""
    return " ".join(str(text).replace(" ", " ").split())


def replied_unread_text(why: str) -> str:
    """评论已经有回复、楼中楼又读不全：不发、转人工的说法（同 douyin.replied_unread_text，平台换成小红书）。"""
    return f"这条已经有回复，读不到是谁回的（{why.strip()[:60] or '读取失败'}），请到小红书里查看"


def _unread_why(read: int, count: int | None) -> str:
    """楼中楼没读全的原因（交给 replied_unread_text）。"""
    return f"只读到 {read} 条回复" + (f"，回复数是 {count}" if count is not None else "") + "，楼中楼没读全"


def _by_id(rows: Any, cid: str) -> dict[str, Any] | None:
    """原始数据里 id 是 cid 的那条，没有就是 None。"""
    return next((r for r in rows or [] if isinstance(r, dict) and str(r.get("id") or "") == cid), None)


def _merge_subs(subs: Any, more: Any) -> list[dict[str, Any]]:
    """楼中楼原始数据并在一起：subs 原样保留（不是 dict 的丢掉），more 里没有 id、和已有的重复的不要，先后不变。"""
    out = [s for s in subs or [] if isinstance(s, dict)]
    seen = {str(s.get("id") or "") for s in out}
    for s in more or []:
        sid = str(s.get("id") or "") if isinstance(s, dict) else ""
        if sid and sid not in seen:
            seen.add(sid)
            out.append(s)
    return out


def reply_text(content: Any) -> str:
    """发送流程第 1 步：换行换成空格（在输入框里按回车可能直接发出去），去掉首尾空白，emoji 原样。
    空的、超过 MAX_REPLY_CHARS 字的抛 ChannelsError(code=NOT_SENT)（这时还没打开页面）。"""
    text = str(content or "")
    for line_break in ("\r\n", "\r", "\n", " ", " "):
        text = text.replace(line_break, " ")
    text = text.strip()
    if not text:
        raise ChannelsError(EMPTY_TEXT, code=NOT_SENT)
    if len(text) > MAX_REPLY_CHARS:
        raise ChannelsError(f"回复有 {len(text)} 字，超过小红书的 {MAX_REPLY_CHARS} 字上限，这次没发", code=NOT_SENT)
    return text


# ---------------------------------------------------------------- 页面元素（JS 片段）
# 都是求值结果为元素或 null 的 JS 表达式（交给 Page.click／click_capture），选择器来自 的 DOM 采样。
# 只认看得见的元素（宽高都大于 0）：浏览器层对零尺寸的元素也会照点，点到 (0,0) 附近的别的东西。

_VISIBLE = "const vis = e => { if (!e) return false; const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };"


def _iife(body: str) -> str:
    return "(() => { " + _VISIBLE + " " + body + " })()"


def present_js(element_js: str) -> str:
    """「这个元素在不在」：求值为 true／false（用来轮询等它出现）。"""
    return f"!!({element_js})"


def comment_el_js(cid: str) -> str:
    """评论元素 div#comment-<id>.comment-item（楼中楼多一个 comment-item-sub，也认）。id 用 JSON 转义后放进 JS。"""
    return _iife(f"const e = document.getElementById({json.dumps('comment-' + str(cid))});"
                 " return e && e.classList.contains('comment-item') && vis(e) ? e : null;")


def reply_btn_js(cid: str) -> str:
    """这条评论**自己**的「回复」（div.reply.icon-container）：离它最近的 .comment-item 就是这条评论，
    不会找到它下面楼中楼的「回复」。"""
    return _iife(f"const c = {comment_el_js(cid)}; if (!c) return null;"
                 " for (const b of c.querySelectorAll('.reply.icon-container')) {"
                 " if (b.closest('.comment-item') === c && vis(b)) return b; }"
                 " return null;")


def expand_btn_js(root_cid: str) -> str:
    """一级评论那串楼中楼的「展开 N 条回复」（div.show-more）：在这条评论所在的 .parent-comment 里找。
    找不到 .parent-comment 就算没有（不往外层找：外层是整个评论区，会找到别的评论的「展开」）。"""
    return _iife(f"const c = {comment_el_js(root_cid)}; if (!c) return null;"
                 " const box = c.closest('.parent-comment'); if (!box) return null;"
                 " for (const b of box.querySelectorAll('.show-more')) { if (vis(b)) return b; }"
                 " return null;")


# 点了「回复」之后，底部的 .engage-bar 多出 active，里面多出 .reply-content（「回复 @某人」那一块）：
# 只有这时的回复框、「发送」才认。没有 .reply-content 的是给笔记本身写评论的框，绝不能往那里输入、发送。
_REPLY_BAR = ("const bars = [...document.querySelectorAll('.engage-bar.active')]"
              ".filter(b => vis(b.querySelector('.reply-content')));")
INPUT_JS = _iife(_REPLY_BAR + " for (const bar of bars) {"
                 " const e = bar.querySelector('#content-textarea.content-input'); if (vis(e)) return e; }"
                 " return null;")
SEND_BTN_JS = _iife(_REPLY_BAR + " for (const bar of bars) {"
                    " const b = bar.querySelector('button.btn.submit'); if (vis(b)) return b; }"
                    " return null;")
# 「发送」存在并且不是灰色（没字时带 gray，还 disabled）
SEND_READY_JS = _iife(f"const b = {SEND_BTN_JS}; return !!b && !b.classList.contains('gray') && !b.disabled;")
# 按「发送」前核对用（求值为字符串，不在回复状态时为 null）：
# 回复对象那块（.reply-content，「回复 @某人」和被回复的内容）的全部文字；回复框里现在的文字
REPLY_TARGET_JS = _iife(_REPLY_BAR + " return bars.length ? bars[0].querySelector('.reply-content').textContent : null;")
INPUT_TEXT_JS = _iife(f"const e = {INPUT_JS}; return e ? e.innerText : null;")


# ---------------------------------------------------------------- 映射

def map_note(raw: dict[str, Any]) -> dict[str, Any]:
    """笔记管理里的一篇笔记 → service 认得的作品（键同 douyin.map_post，另加点赞、收藏、转发、阅读数）。
    createTime 用页面上显示的发布时间 time（"YYYY-MM-DD HH:MM"，东八区）；它是空或看不懂时用 visible_time（10 位秒）。"""
    images = raw.get("images_list") if isinstance(raw.get("images_list"), list) else []
    first = images[0] if images and isinstance(images[0], dict) else {}
    cover = str(first.get("url") or "")
    note_id = str(raw.get("id") or "")
    return {
        "exportId": note_id,
        "createTime": parse_time(raw.get("time")) or parse_time(raw.get("visible_time")),
        "commentCount": to_count(raw.get("comments_count")),
        "desc": {"description": str(raw.get("display_title") or ""),
                 "media": [{"coverUrl": cover}] if cover else []},
        "link": NOTE_URL + note_id if note_id else "",
        "likeCount": to_count(raw.get("likes")),
        "favCount": to_count(raw.get("collected_count")),
        "forwardCount": to_count(raw.get("shared_count")),
        "readCount": to_count(raw.get("view_count")),
    }


def map_comment(raw: dict[str, Any], self_uid: str = "") -> dict[str, Any]:
    """小红书评论（一级或楼中楼）→ service 认得的评论（键同 douyin.map_comment）。

    评论人 user_id 就是号主 uid 的，isAuthor 为真、username 也就是 uid（filters.is_self 认得出，不会回复自己）。
    commentCreatetime 是秒（create_time 是毫秒）。levelTwoComment 是评论里自带的楼中楼（同样映射）。
    rootCommentId 一律是 ""（楼中楼行的根评论由 thread_rows 填）；targetCommentId 是 target_comment.id，没有就是 ""。
    replyCount 是 sub_comment_count，没给或看不懂是 None（不当 0）。ipLocation 是评论人的 IP 属地（ip_location，到省份），没给是 ""。"""
    user = raw.get("user_info") if isinstance(raw.get("user_info"), dict) else {}
    user_id = str(user.get("user_id") or "")
    target = raw.get("target_comment") if isinstance(raw.get("target_comment"), dict) else {}
    images = []
    for pic in raw.get("pictures") or []:
        url = pic.get("url_default") if isinstance(pic, dict) else None
        if url:
            images.append(str(url))
    subs = [map_comment(s, self_uid) for s in raw.get("sub_comments") or [] if isinstance(s, dict)]
    return {
        "commentId": str(raw.get("id") or ""),
        "commentNickname": str(user.get("nickname") or ""),
        "username": user_id,
        "commentContent": str(raw.get("content") or ""),
        "commentCreatetime": parse_time(raw.get("create_time")),
        "commentLikeCount": to_count(raw.get("like_count")),
        "commentHeadurl": str(user.get("image") or ""),
        "levelTwoComment": subs,
        "replyCount": reply_count_of(raw.get("sub_comment_count")),
        "isAuthor": bool(self_uid) and user_id == self_uid,
        "images": images,
        "ipLocation": str(raw.get("ip_location") or "").strip(),
        "rootCommentId": "",
        "targetCommentId": str(target.get("id") or ""),
    }


def thread_rows(root: dict[str, Any], subs: list[dict[str, Any]], complete: bool, self_uid: str) -> list[dict[str, Any]]:
    """楼中楼开关打开时：一串楼中楼里**别人写的**每一条各成一行（号主自己写的不成行）。
    root、subs 是映射好的一级评论和它的楼中楼（map_comment 的结果），complete 是这串读全没有。每行：
    rootCommentId 是根评论 id；targetCommentId 用 map_comment 填好的（target_comment.id），空的填根 id；
    levelTwoComment 是同一串里回的正是这一行（targetCommentId 是它）的楼中楼——号主回过它，service 就认成「已经回复过」，
    号主回根评论、回别的楼中楼都不算；replyCount 读全了是 levelTwoComment 的条数、行里带 repliesRead，没读全是 None（service 转人工，自动不发）。"""
    root_id = str(root.get("commentId") or "")
    rows = []
    for s in subs:
        sid = str(s.get("commentId") or "")
        if not sid or (self_uid and s.get("username") == self_uid):
            continue
        replies = [dict(t) for t in subs if t.get("targetCommentId") == sid]
        row = dict(s, rootCommentId=root_id, targetCommentId=str(s.get("targetCommentId") or root_id),
                   levelTwoComment=replies, replyCount=len(replies) if complete else None)
        if complete:
            row["repliesRead"] = True
        rows.append(row)
    return rows


# ---------------------------------------------------------------- 回应判断

def _risk(code: int) -> RiskControl:
    return RiskControl(RISK_TEXT, code=code)


def _path_of(url: str) -> str:
    return urlsplit(str(url)).path


def _is_login_url(url: str) -> bool:
    parts = urlsplit(str(url))
    return (parts.hostname or "").endswith("xiaohongshu.com") and parts.path.startswith("/login")


def _is_verify_url(url: str) -> bool:
    parts = urlsplit(str(url))
    where = ((parts.hostname or "") + parts.path).lower()          # 不看参数
    return (parts.hostname or "").endswith("xiaohongshu.com") and any(m in where for m in RISK_URL_MARKERS)


class _Tab:
    """一个 with 块里的页面，记着是不是已经（可能）点了「发送」。（页面之间的间隔按客户端算，见 _space_out。）"""

    def __init__(self, page: Any) -> None:
        self.page = page
        self.pressed_send = False       # 从去点「发送」那一刻起为真：之后的浏览器错误都不知道发出去没有


class XiaohongshuClient:
    platform = "xiaohongshu"        # service／引擎按它查平台能力表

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
        self._notes: dict[str, dict[str, str]] = {}                       # 笔记 id → {token, source}
        # 笔记 id → {根评论 id → (楼中楼, 是否读全)}；先后＝记下的先后（超过 MAX_THREADS 串时从最早的丢起）
        self._threads: dict[str, dict[str, tuple[list[dict[str, Any]], bool]]] = {}
        self._last_ok: float | None = None                                # 最近一次成功读页面的时刻（clock）
        self._opened_at: float | None = None                              # 最近一次打开页面的时刻（clock），算页面间隔用

    # ---- 设置 ----

    def configure(self, cfg: dict[str, Any]) -> None:
        """读 sync.comment_pages（每篇笔记最多读几页评论，默认 3）和 sync.reply_sub_comments（默认关）。缺键取默认值。"""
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
        """小红书 uid（供 is_self 用）。会话里没有时先打开页面读一次身份；读不到就抛错
        （宁可这次同步失败，也不在不知道自己是谁的情况下把自己的评论当成别人的去回复）。
        不走 check_login：它把要验证（RiskControl）当成「还登着」吞掉，这里要照实抛给引擎按风控处理，
        不能拿着空 uid 接着一篇篇开页面。"""
        if not self._uid:
            with self._browser() as tab:
                self._read_identity(tab)
            if not self._uid:
                raise ChannelsError("读不到小红书账号 id，分不出哪些评论是号主自己写的")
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
        """用完页面，把浏览器手上小红书的 cookie 拿回来（页面里的请求会让平台刷新 cookie），之后存回库、下次开浏览器用。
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
            if domain.lstrip(".") != "xiaohongshu.com" and not domain.endswith(".xiaohongshu.com"):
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
        """这个号在浏览器池里的 key：只按资料夹定，读到 uid 前后不变（扫码存下的会话没有 uid，第一次同步才读到）。
        key 随 uid 变的话，同一个资料夹会被两个 key 各开一个浏览器（同一个 user-data-dir 第二个起不来或互相抢）。"""
        return f"xiaohongshu:{self._profile or profile_name('xiaohongshu', self._uid)}"

    def release_browser(self) -> None:
        """关掉浏览器池里这个号的浏览器（重新扫码后由 AccountManager 调用：开着的那个拿的是旧登录）。没开着就没事。"""
        if self.pool is not None:
            self.pool.close(self._browser_key())

    @contextmanager
    def _browser(self, *, sending: bool = False) -> Iterator[_Tab]:
        """这个号的浏览器页面。用完把浏览器手上更新的 cookie 拿回来。
        读路径（sending 为假）：浏览器忙 → BrowserBusyError，其他浏览器错误 → ChannelsError，code 都是 None。
        发送路径（sending 为真）：还没去点「发送」时同样这两种，但 code 是 NOT_SENT（明确没发出，下次再发）；
        已经去点「发送」之后（tab.pressed_send）还漏到这里的浏览器错误，一律是 NeedsManualCheck（不知道发出去没有）。"""
        not_sent = NOT_SENT if sending else None
        if self.pool is None:
            raise ChannelsError("没有可用的浏览器", code=not_sent)
        profile = self._profile or profile_name("xiaohongshu", self._uid)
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
                raise ChannelsError(f"浏览器出错（{type(e).__name__}），回复没有发出", code=NOT_SENT) from e
            raise ChannelsError(f"浏览器读取失败：{type(e).__name__}") from e

    def _check_page(self, tab: _Tab) -> None:
        """页面停在登录页 → AuthExpired，停在验证页 → RiskControl。"""
        here = str(tab.page.url() or "")
        if _is_login_url(here):
            raise AuthExpired(LOGIN_LOST)
        if _is_verify_url(here):
            raise _risk(-1)

    def _judge(self, responses: list[dict[str, Any]], path: str) -> list[dict[str, Any]]:
        """这一批响应：任何一个 HTTP 461／471 → RiskControl；路径是 path 的，按收到的顺序解析成 dict
        （JSON code 300011 → RiskControl，其他非 0 → ChannelsError，code 为 None；不是 JSON → ChannelsError）。"""
        for r in responses:
            if isinstance(r, dict) and r.get("status") in RISK_HTTP:
                raise _risk(int(r["status"]))
        bodies = []
        for r in responses:
            if not isinstance(r, dict) or _path_of(r.get("url") or "") != path:
                continue
            try:
                body = json.loads(str(r.get("text") or ""))
            except ValueError:
                body = None
            if not isinstance(body, dict):
                raise ChannelsError(f"小红书返回的不是 JSON（HTTP {r.get('status')}）")
            code = body.get("code")
            if code in RISK_CODES:
                raise _risk(int(code))
            if code not in (0, None):
                raise ChannelsError(f"小红书返回错误 {code}：{str(body.get('msg') or '').strip()[:100]}")
            bodies.append(body)
        return bodies

    def _space_out(self) -> None:
        """打开新页面前：距这个客户端上次打开页面不足随机的 3–8 秒，就停够差额（跨 with 块也算：一次同步里
        「我是谁」、读笔记、每篇读评论各是一个 with 块）。客户端第一次打开不停。"""
        if self._opened_at is None:
            return
        gap = self._rand(*PAGE_GAP)
        waited = max(0.0, self._clock() - self._opened_at)
        if waited < gap:
            self._sleep(gap - waited)

    def _open(self, tab: _Tab, url: str, path: str) -> list[dict[str, Any]]:
        """打开网址，读页面自己发出的 path 的响应（所有打开页面都经过这里）。打开前按 _space_out 停够间隔，
        打开后（出错也算）记下时刻。返回解析好的响应（可能是空的）。"""
        self._space_out()
        try:
            responses = tab.page.capture(url, [path])
        finally:
            self._opened_at = self._clock()
        self._check_page(tab)
        return self._judge(responses, path)

    # ---- 读笔记 ----

    def _read_notes(self, tab: _Tab) -> list[dict[str, Any]]:
        bodies = self._open(tab, NOTE_MANAGER, POSTED)
        if not bodies:
            raise ChannelsError("没读到小红书的笔记列表")
        data = bodies[0].get("data") if isinstance(bodies[0].get("data"), dict) else {}
        notes = []
        for raw in data.get("notes") or []:
            if isinstance(raw, dict) and raw.get("id"):
                note = map_note(raw)
                self._notes[note["exportId"]] = {"token": str(raw.get("xsec_token") or ""),
                                                 "source": str(raw.get("xsec_source") or "pc_creatormng")}
                notes.append(note)
        self._last_ok = self._clock()
        return notes

    def list_posts(self, page_size: int = 20) -> list[dict[str, Any]]:
        with self._browser() as tab:
            notes = self._read_notes(tab)
        return notes[:page_size]

    # ---- 身份核对 ----

    def _read_identity(self, tab: _Tab) -> None:
        bodies = self._open(tab, NOTE_MANAGER, USER_INFO)
        if not bodies:
            raise ChannelsError("没读到小红书的用户信息")
        data = bodies[0].get("data") if isinstance(bodies[0].get("data"), dict) else {}
        uid = str(data.get("userId") or "").strip()
        if not uid or uid in ("0", "null", "None"):
            raise AuthExpired(LOGIN_LOST)
        if self._uid and uid != self._uid:
            raise AuthExpired(OTHER_ACCOUNT)
        self._uid = uid
        self._nickname = str(data.get("userName") or self._nickname)
        self._last_ok = self._clock()

    def check_login(self) -> None:
        """确认登录仍有效。失效抛 AuthExpired，其他错误抛 ChannelsError。平台要验证说明号还登着，不当作失效。"""
        try:
            with self._browser() as tab:
                self._read_identity(tab)
        except RiskControl:
            pass

    def ping(self) -> None:
        """保活。十分钟内刚成功读过页面就不再打开（同步本身就是保活）。要验证（RiskControl）照常往外抛：引擎要知道。"""
        if self._last_ok is not None and self._clock() - self._last_ok < PING_FRESH_SECONDS:
            return
        with self._browser() as tab:
            self._read_identity(tab)

    # ---- 读评论 ----

    def _comment_rows(self, body: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        rows = [r for r in data.get("comments") or [] if isinstance(r, dict)]
        return rows, bool(data.get("has_more"))

    @staticmethod
    def _note_url(export_id: str, note: dict[str, str], anchor: str = "") -> str:
        """笔记页网址（带 xsec_token；anchor 不为空时再带 anchorCommentId）。"""
        query = {"xsec_token": note["token"], "xsec_source": note.get("source") or "pc_creatormng"}
        if anchor:
            query["anchorCommentId"] = anchor
        return NOTE_URL + export_id + "?" + urlencode(query)

    def list_comments(self, export_id: str) -> list[dict[str, Any]]:
        """一篇笔记的一级评论（最多 comment_pages 页，每页约 10 条），评论里自带的楼中楼在 levelTwoComment 里。
        楼中楼开关打开时：每串还有更多（sub_comment_has_more）的楼中楼先点「展开」读（每串最多 comment_pages 次），
        并进那条评论的 levelTwoComment；一级评论后面再加上楼中楼里别人写的每一条（thread_rows）。
        某一串没展开完只算这一串没读全（那几行的回复数是 None），不算这一篇失败；要验证、被带去登录页照常抛。
        这一篇出了问题（笔记删了、token 过期、没读到评论响应）只抛 ChannelsError（code 为 None），不影响别的笔记。"""
        uid = self.finder_username
        self._threads.pop(export_id, None)              # 这一篇上次记下的楼中楼先作废：换成这次读到的
        raw_rows: list[dict[str, Any]] = []
        expanded: dict[str, tuple[list[dict[str, Any]], bool]] = {}     # 根评论 id → (展开取到的楼中楼, 还有没有更多)
        with self._browser() as tab:
            if export_id not in self._notes:
                self._read_notes(tab)                   # 内存里没有这篇的 token：读一次笔记管理
            note = self._notes.get(export_id)
            if not note or not note.get("token"):
                raise ChannelsError("笔记管理里没找到这篇笔记，读不了评论")
            url = self._note_url(export_id, note)
            bodies = self._open(tab, url, COMMENT_PAGE)
            if not bodies:
                raise ChannelsError("没读到这篇笔记的评论（笔记可能已删除，或网址的 token 过期）")
            rows, more = self._comment_rows(bodies[0])
            raw_rows.extend(rows)
            pages = 1
            while more and pages < self.comment_pages:
                got = self._judge(tab.page.eval_capture(SCROLL_COMMENTS_JS, [COMMENT_PAGE]), COMMENT_PAGE)
                if not got:
                    break                               # 滚了之后没有新的一页：读到哪算哪
                for body in got:
                    rows, more = self._comment_rows(body)
                    raw_rows.extend(rows)
                pages += 1
            if self.reply_sub_comments:
                for raw in raw_rows:
                    cid = str(raw.get("id") or "")
                    if cid and cid not in expanded and raw.get("sub_comment_has_more"):
                        expanded[cid] = self._expand(tab, cid)
            self._check_page(tab)
            self._last_ok = self._clock()
        comments: list[dict[str, Any]] = []
        sub_rows: list[dict[str, Any]] = []
        threads: dict[str, tuple[list[dict[str, Any]], bool]] = {}
        seen: set[str] = set()
        for raw in raw_rows:
            cid = str(raw.get("id") or "")
            if not cid or cid in seen:
                continue
            seen.add(cid)
            more = bool(raw.get("sub_comment_has_more"))
            if cid in expanded:
                got, more = expanded[cid]
                raw = dict(raw, sub_comments=_merge_subs(raw.get("sub_comments"), got))
            comment = map_comment(raw, uid)
            subs, count = comment["levelTwoComment"], comment["replyCount"]
            complete = not more and (count is None or len(subs) >= count)     # 读全：没有更多，读到的不比回复数少
            threads[cid] = (subs, complete)
            if complete:
                comment["repliesRead"] = True       # 读全了：service 不必再读楼中楼，别人回的照常拟稿、号主回过的认成已回复
            comments.append(comment)
            if self.reply_sub_comments:
                sub_rows.extend(thread_rows(comment, subs, complete, uid))
        for row in sub_rows:
            if row["commentId"] not in seen:
                seen.add(row["commentId"])
                comments.append(row)
        self._keep_threads(export_id, threads)
        return comments

    def _expand(self, tab: _Tab, root_id: str, want: str = "") -> tuple[list[dict[str, Any]], bool]:
        """点一级评论 root_id 那串楼中楼的「展开」，读页面自己取的 sub/page，直到没有更多、或点满 comment_pages 次；
        want 不为空时，取到 id 是 want 的楼中楼就停。返回 (取到的楼中楼原始数据, 是否还有没读到的)。
        点不到「展开」、点了没取到下一页、sub/page 回一般错误码或不是 JSON（例如根评论刚被删）：到此为止，算没读全
        （先看一眼是不是被带去了登录页、验证页，是就照实抛）。要验证（HTTP 461／471、300011）照 _judge 原样抛。"""
        button = expand_btn_js(root_id)
        got: list[dict[str, Any]] = []
        for _ in range(self.comment_pages):
            self._wait_for(tab, present_js(button))
            hits = tab.page.click_capture(button, [SUB_PAGE], SUB_WAIT)
            try:
                bodies = self._judge(hits, SUB_PAGE) if hits is not None else []
            except (AuthExpired, RiskControl):
                raise                           # 是 ChannelsError 的子类：绝不能被下面当成「这串没读全」吞掉
            except ChannelsError:
                bodies = []                     # 一般错误：只是这一串没读全，不让整篇（或这次回复的判断）跟着失败
            if not bodies:                      # 没有「展开」了，或点了没取到下一页
                self._check_page(tab)
                return got, True
            more = False
            for body in bodies:
                rows, more = self._comment_rows(body)
                got.extend(rows)
            if not more or (want and _by_id(got, want) is not None):
                return got, more
        return got, True

    def _keep_threads(self, export_id: str, threads: dict[str, tuple[list[dict[str, Any]], bool]]) -> None:
        """记下这一篇这次读到的楼中楼（list_replies 用）。所有笔记加起来超过 MAX_THREADS 串时，从最早记下的别的笔记丢起；
        这一篇这次读到的一串都不丢。"""
        self._threads.pop(export_id, None)
        self._threads[export_id] = threads                  # 放到最后：最新
        total = sum(len(t) for t in self._threads.values())
        for old in [k for k in self._threads if k != export_id]:
            if total <= MAX_THREADS:
                break
            total -= len(self._threads.pop(old))

    def list_replies(self, cid: str, reply_count: int) -> list[dict[str, Any]]:
        """一条评论下面的楼中楼，用 list_comments 读到的，不打开新页面。没读全抛 IncompleteReplies（带着读到的那部分）。"""
        thread = next((t[cid] for t in self._threads.values() if cid in t), None)
        if thread is None:
            raise IncompleteReplies("这条评论的楼中楼还没读过", replies=[])
        subs, complete = thread
        if not complete:
            raise IncompleteReplies(f"只读到 {len(subs)} 条回复，楼中楼没读全", replies=subs)
        if len(subs) < reply_count:
            raise IncompleteReplies(f"只读到 {len(subs)} 条回复，回复数是 {reply_count}，没读全", replies=subs)
        return [dict(s) for s in subs]

    # ---- 写：回复一级评论和楼中楼 ----

    def reply(self, export_id: str, comment: dict[str, Any], content: str, *, person_checked: bool = False) -> None:
        """在笔记页上回复一条评论。不抛错＝确认发出了（重新打开页面，在这条评论那串楼中楼里看到了新回复）。
        comment 的 rootCommentId 不为空就是楼中楼那一行：在它的根评论那串楼中楼里找它、回它、回读（不看楼中楼开关）。

        还没点「发送」就出错：明确没发出——一般错误、浏览器忙带 code=NOT_SENT；登录失效（AuthExpired）、
        要验证（RiskControl）照原样抛；号主回过（AlreadyReplied）、楼中楼读不全（RepliesUnreadable）也是 NOT_SENT。
        点了「发送」之后：平台明确拒收（RiskControl、带平台错误码的 ChannelsError）算没发出；其余一切不确定
        （没等到回应、回应看不懂、回读没看到、回读时登录失效／要验证／浏览器出错）都是 NeedsManualCheck，不自动重发。
        person_checked：只在人工发送、使用者到小红书里看过并确认号主没回过时为真——楼中楼读不全也照发；
        读到号主回过的照样不发。"""
        text = reply_text(content)                              # 第 1 步：不打开页面
        cid = str(comment.get("commentId") or "")
        if not cid:
            raise ChannelsError(NO_ID_TEXT, code=NOT_SENT)
        root = str(comment.get("rootCommentId") or "")
        export_id = str(export_id)
        with self._browser(sending=True) as tab:
            try:
                url = self._prepare_reply(tab, export_id, cid, text, person_checked,     # 第 2–4 步
                                          str(comment.get("commentNickname") or ""), root)
            except (AuthExpired, RiskControl, NeedsManualCheck):
                raise                           # 还没点发送：没发出，引擎照登录失效／要验证处理，之后再发
                                                # （NeedsManualCheck 这里不会有；列出来是绝不把「未确认」改成「没发出」）
            except ChannelsError as e:
                if e.code is None:              # 读页面的一般错误（没读到评论、错误码……）：明确没发出
                    raise ChannelsError(f"{e}；回复没有发出", code=NOT_SENT) from e
                raise
            new_id = self._press_send(tab)                      # 第 5–6 步
            self._confirm_reply(tab, url, root or cid, new_id)  # 第 7 步：在根评论那串楼中楼里找

    def _prepare_reply(self, tab: _Tab, export_id: str, cid: str, text: str, person_checked: bool,
                       saved_nickname: str = "", root: str = "") -> str:
        """第 2–4 步：打开这条评论、发送前复查、点「回复」并输入、按「发送」前核对。返回带锚点的笔记网址（回读还要用）。
        saved_nickname：同步时存下的评论人昵称，这次页面数据里没有昵称时才用它。
        root 不为空：回的是楼中楼 cid，root 是它的根评论——带 root 的锚点打开、找到 root，再把这串读全了复查。"""
        if not self._uid:
            self._read_identity(tab)            # 不知道自己是谁就分不出号主回过没有
        if export_id not in self._notes:
            self._read_notes(tab)               # 内存里没有这篇的 token：读一次笔记管理（同一个块，照样隔 3–8 秒）
        note = self._notes.get(export_id)
        if not note or not note.get("token"):
            raise ChannelsError(NO_NOTE_TEXT, code=NOT_SENT)
        url = self._note_url(export_id, note, anchor=root or cid)
        raw = self._find_comment(tab, url, root or cid)         # 第 2 步
        if raw is None:
            raise ChannelsError(NOT_FOUND_TEXT, code=NOT_SENT)
        self._last_ok = self._clock()
        if root:
            raw = self._check_sub_thread(tab, raw, cid, person_checked)     # 第 3 步（楼中楼）：换成这条楼中楼
        else:
            self._check_thread(raw, person_checked)             # 第 3 步
        user = raw.get("user_info") if isinstance(raw.get("user_info"), dict) else {}
        nickname = str(user.get("nickname") or "").strip() or saved_nickname.strip()
        self._type_reply(tab, cid, text, nickname)              # 第 4 步
        return url

    def _find_comment(self, tab: _Tab, url: str, cid: str) -> dict[str, Any] | None:
        """打开 url，在页面自己取的 comment/page 里找这条评论（原始数据）；没找到就把评论区滚到底让页面取下一页，
        一共最多 comment_pages 页。打开后没有评论响应 → ChannelsError（code 为 None，由调用方定性）。"""
        bodies = self._open(tab, url, COMMENT_PAGE)
        if not bodies:
            raise ChannelsError("没读到这篇笔记的评论（笔记可能已删除，或网址的 token 过期）")
        pages = 1
        while True:
            more = False
            for body in bodies:
                rows, more = self._comment_rows(body)
                for raw in rows:
                    if str(raw.get("id") or "") == cid:
                        return raw
            if not more or pages >= self.comment_pages:
                break
            bodies = self._judge(tab.page.eval_capture(SCROLL_COMMENTS_JS, [COMMENT_PAGE]), COMMENT_PAGE)
            if not bodies:
                break                           # 滚了之后没有新的一页
            pages += 1
        self._check_page(tab)                   # 滚动中途被带去登录页／验证页：照实报
        return None

    def _check_thread(self, raw: dict[str, Any], person_checked: bool) -> None:
        """第 3 步：这次读到的楼中楼里有号主写的 → AlreadyReplied；没读全又没看到号主 → 没有 person_checked 时
        RepliesUnreadable。读全的条件比同步时严：sub_comment_has_more 不为真、回复数读得懂、读到的不比回复数少。"""
        comment = map_comment(raw, self._uid)
        subs = comment["levelTwoComment"]
        if any(s["isAuthor"] for s in subs):
            raise AlreadyReplied(OWNER_REPLIED_TEXT, code=NOT_SENT)
        count = comment["replyCount"]
        if raw.get("sub_comment_has_more") or count is None or len(subs) < count:
            if not person_checked:
                raise RepliesUnreadable(replied_unread_text(_unread_why(len(subs), count)), code=NOT_SENT)

    def _check_sub_thread(self, tab: _Tab, root_raw: dict[str, Any], cid: str, person_checked: bool) -> dict[str, Any]:
        """回楼中楼的第 3 步：先把根评论那串楼中楼读全——还有更多就点「展开」，直到没有更多或点满 comment_pages 次
        （看到这一条也不停：号主回它的那条可能在后面几页），再复查。返回这条楼中楼的原始数据。
        - 号主写的、回的正是这一条（target_comment 是它）的 → AlreadyReplied；号主回根评论、回别的楼中楼的不算；
        - 这串里没有这一条 → 没找到（NOT_SENT）；
        - 没读全（读全的条件同 _check_thread）又没看到号主回它 → 没有 person_checked 时 RepliesUnreadable；
        - 页面上看得到这条楼中楼，才去点它的「回复」，看不到也算没找到。"""
        subs = _merge_subs(root_raw.get("sub_comments"), [])
        more = bool(root_raw.get("sub_comment_has_more"))
        if more:
            got, more = self._expand(tab, str(root_raw.get("id") or ""))
            subs = _merge_subs(subs, got)
        if any(s["isAuthor"] and s["targetCommentId"] == cid for s in (map_comment(r, self._uid) for r in subs)):
            raise AlreadyReplied(OWNER_REPLIED_TEXT, code=NOT_SENT)
        target = _by_id(subs, cid)
        if target is None:
            raise ChannelsError(NOT_FOUND_TEXT, code=NOT_SENT)
        count = reply_count_of(root_raw.get("sub_comment_count"))
        if (more or count is None or len(subs) < count) and not person_checked:
            raise RepliesUnreadable(replied_unread_text(_unread_why(len(subs), count)), code=NOT_SENT)
        if not self._wait_for(tab, present_js(comment_el_js(cid))):
            raise ChannelsError(NOT_FOUND_TEXT, code=NOT_SENT)          # 数据里有，页面上没画出来
        return target

    def _wait_for(self, tab: _Tab, expr: str) -> bool:
        """每 POLL_STEP 秒求值一次 expr，等它是 true，最多 READY_WAIT 秒（按次数算，不看时钟）。"""
        tries = int(READY_WAIT / POLL_STEP)
        for i in range(tries + 1):
            if tab.page.evaluate(expr) is True:
                return True
            if i < tries:
                self._sleep(POLL_STEP)
        return False

    def _type_reply(self, tab: _Tab, cid: str, text: str, nickname: str) -> None:
        """第 4 步：点这条评论的「回复」→ 等回复框（回复某人的那种）出来 → 点它 → 插入文字 → 等「发送」可点 →
        按「发送」前核对：回复对象那块的文字里有这条评论的评论人昵称，回复框里的文字就是要发的这份。
        哪一步不成都是没发出（code=NOT_SENT）。"""
        button = reply_btn_js(cid)
        self._wait_for(tab, present_js(button))         # 评论响应到了，页面画出来还要一会儿
        if not tab.page.click(button):
            raise ChannelsError(NO_REPLY_BUTTON_TEXT, code=NOT_SENT)
        if not self._wait_for(tab, present_js(INPUT_JS)) or not tab.page.click(INPUT_JS):
            raise ChannelsError(NO_INPUT_TEXT, code=NOT_SENT)
        tab.page.insert_text(text)
        if not self._wait_for(tab, SEND_READY_JS):
            raise ChannelsError(SEND_NOT_READY_TEXT, code=NOT_SENT)
        # 点偏了（点到别的评论的「回复」）、回复状态被换掉了：回复对象就不是这条评论的评论人
        if not nickname:
            raise ChannelsError(NO_NICKNAME_TEXT, code=NOT_SENT)
        target = tab.page.evaluate(REPLY_TARGET_JS)
        if not isinstance(target, str) or _squash(nickname) not in _squash(target):
            raise ChannelsError(WRONG_TARGET_TEXT, code=NOT_SENT)
        # 回复框里原来有字（草稿）、字没插全、被页面改写了：发出去的就不是这份
        shown = tab.page.evaluate(INPUT_TEXT_JS)
        if not isinstance(shown, str) or shown.replace(" ", " ").strip() != text:
            raise ChannelsError(INPUT_MISMATCH_TEXT, code=NOT_SENT)

    def _press_send(self, tab: _Tab) -> str:
        """第 5–6 步：点「发送」并记页面自己的 comment/post 响应，返回新评论 id。
        click_capture 返回 None＝按钮没了、没点 → 没发出（NOT_SENT）。点的过程中浏览器出错、响应等不到或看不懂 →
        NeedsManualCheck；平台明确拒收 → RiskControl／带平台错误码的 ChannelsError。"""
        tab.pressed_send = True                 # 从这里起，浏览器出错就不知道点下去没有
        try:
            hits = tab.page.click_capture(SEND_BTN_JS, [COMMENT_POST], POST_WAIT)
        except BrowserError as e:
            raise NeedsManualCheck(NO_RESPONSE_TEXT) from e
        if hits is None:
            raise ChannelsError(SEND_GONE_TEXT, code=NOT_SENT)
        try:
            return self._judge_post(tab, hits)
        except (RiskControl, NeedsManualCheck):
            raise
        except ChannelsError as e:
            if e.code is not None:              # 平台带错误码拒收：没发出
                raise
            raise NeedsManualCheck(NO_RESPONSE_TEXT) from e
        except Exception as e:  # noqa: BLE001 —— 点了发送之后，意料之外的错也只能算「没等到回应」，绝不能变成可重发
            raise NeedsManualCheck(NO_RESPONSE_TEXT) from e

    def _judge_post(self, tab: _Tab, hits: list[dict[str, Any]]) -> str:
        """判断发表响应（第 6 步），返回新评论 id（先按 data.comment.id 取）。"""
        for h in hits:
            if isinstance(h, dict) and h.get("status") in RISK_HTTP:
                raise _risk(int(h["status"]))
        for h in hits:
            status = h.get("status") if isinstance(h, dict) else None
            if (isinstance(status, int) and status >= 500
                    and _path_of(h.get("url") or "") == COMMENT_POST):
                # 5xx：不管 body 里写的是什么码，都不能当「平台拒收、没发出」（人工重发可能变成两条）
                raise NeedsManualCheck(server_error_text(status))
        posts = [h for h in hits if isinstance(h, dict) and _path_of(h.get("url") or "") == COMMENT_POST
                 and str(h.get("text") or "").strip()]
        if not posts:
            raise NeedsManualCheck(NO_RESPONSE_TEXT)            # 没等到，或等到了但没有内容
        try:
            body = json.loads(str(posts[0]["text"]))
        except ValueError:
            body = None
        if not isinstance(body, dict):
            if _is_verify_url(str(tab.page.url() or "")):
                raise _risk(-1)                                 # 回的是验证页
            raise NeedsManualCheck(NO_RESPONSE_TEXT)
        code = body.get("code")
        if isinstance(code, bool) or not isinstance(code, int):
            raise NeedsManualCheck(NO_RESPONSE_TEXT)            # 没有 code、code 不是数字：看不懂
        if code in RISK_CODES:
            raise _risk(code)
        if code != 0:
            msg = str(body.get("msg") or "").strip()[:100]
            raise ChannelsError(f"小红书没有接受这条回复（{code}）：{msg}", code=code)
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        posted = data.get("comment") if isinstance(data.get("comment"), dict) else {}
        new_id = str(posted.get("id") or "").strip()
        if not new_id:
            raise NeedsManualCheck(UNCONFIRMED_TEXT)            # 说成功了但没给 id：没法核对
        return new_id

    def _confirm_reply(self, tab: _Tab, url: str, root_id: str, new_id: str) -> None:
        """第 7 步：回读核对（root_id：回的那条评论；回的是楼中楼时是它的根评论）。看到新 id 就返回；看不到，
        或这一步出任何错（登录失效、要验证、浏览器出错……）都是 NeedsManualCheck：回复可能已经发出，不能让它变成可以重发。"""
        try:
            seen = self._seen_on_readback(tab, url, root_id, new_id)
        except Exception as e:  # noqa: BLE001 —— 见上
            raise NeedsManualCheck(UNCONFIRMED_TEXT) from e
        if not seen:
            raise NeedsManualCheck(UNCONFIRMED_TEXT)

    def _seen_on_readback(self, tab: _Tab, url: str, root_id: str, new_id: str) -> bool:
        """停几秒，带锚点重新打开，在 root_id 那串楼中楼里找新 id：自带的里面没有、还有更多，就点「展开」接着找。"""
        self._sleep(READBACK_DELAY)
        raw = self._find_comment(tab, url, root_id)
        if raw is None:
            return False
        if _by_id(raw.get("sub_comments"), new_id) is not None:
            return True
        if not raw.get("sub_comment_has_more"):
            return False
        got, _ = self._expand(tab, root_id, want=new_id)
        return _by_id(got, new_id) is not None
