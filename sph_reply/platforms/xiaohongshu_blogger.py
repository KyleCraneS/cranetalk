"""小红书评论博主客户端。设计 docs/superpowers/specs/2026-11-26-xiaohongshu-blogger-design.md（第一阶段只读）、
docs/superpowers/specs/2026-11-26-xiaohongshu-material-and-send-design.md（读懂笔记＋真发一级评论）。

XiaohongshuBloggerClient 包住现有的 XiaohongshuClient（登录、会话导入导出、_browser 页面管理、登录页／验证页判断），
不改 xiaohongshu.py 里「回复自己笔记评论」的老功能；浏览器 key 与老功能相同（xiaohongshu:<资料夹>），两边互相排队。

读页面只读页面自己发出的接口响应（Page.capture／wheel_capture）和网页里服务器写好的 window.__INITIAL_STATE__：绝不 fetch、
不自己拼签名、不改指纹、不做反检测；页面上弹验证就停（CaptchaError），不碰它、不重试。
素材：笔记页内嵌的 note（desc、imageList、video，字段名按公开资料写，**没在登录页面核对过**，读法全防御：类型不对
就当没有、在素材说明里写缺了哪块）给出正文和图片／视频地址，交给 media_fetch 下载（只认 xhscdn.com、带 Referer、不带 cookie、
不跟随重定向），图文最多 9 张图转 JPEG，视频抽 16 张画面，失败退回封面，再不行只用正文和热评。

 在本机不登录只读看过的公开页面（只看结构，没登录、没点任何东西）：
- 博主主页 www.xiaohongshu.com/user/profile/<24 位十六进制>：**不带 xsec_token 不登录会被带去 /login**；带 token 时网页内嵌
  __INITIAL_STATE__.user：userPageData.basicInfo.nickname 是名字；notes[0] 是第一屏笔记，每条 {id, xsecToken, noteCard:{noteId,
  displayTitle, type, time(毫秒), interactInfo.likedCount, user.userId}}（不登录时 id、noteId 是空串，登录后才有）。
  第一屏不发接口；往下滚页面自己调 /api/sns/web/v1/user_posted（data.notes[{note_id, xsec_token, display_title, ...}]、has_more）。
- 笔记页 www.xiaohongshu.com/explore/<id>?xsec_token=…：**不带 token 跳 /404（error_code=300031「当前笔记暂时无法浏览」）**；
  带 token 时内嵌 note.noteDetailMap[<id>]：note（time、interactInfo.commentCount、user）和 comments.list（第一页一级评论，
  驼峰：id、content、likeCount、userInfo.userId）。往下滚才调 /api/sns/web/v2/comment/page（下划线：like_count、user_info）。
- 评论框：底部 div.interactions.engage-bar 里的 p#content-textarea.content-input（contenteditable），没点之前外面是
  div.not-active.inner-when-not-active；老功能实测点了以后出现 button.btn.submit（没字时带 gray）。
- 笔记 id 是 MongoDB ObjectId：前 8 位十六进制就是发布时间（秒），实测和 note.time 一致。列表里没给时间时用它
  （不然 blogger_service 会把发布时间是 0 的旧笔记全当成新笔记）。

所以：笔记要带 xsec_token 才打得开。list_videos 读到的 token 记在内存（tokens），也放进视频的 nonce_id（存库）；
collect_material／send_comment 先用调用方给的 nonce_id，没给就用内存里的，都没有就不开页面（服务重启后要先看一次主页）。
登录后不带 token 能不能打开博主主页没核对过：主页被带去 /login 时先读一次创作者后台的账号，账号还在就报「主页要带 xsec_token」
（不当登录失效），账号没了才是 AuthExpired。博主编号也可以带上主页链接的参数（<id>?xsec_token=…&xsec_source=…）。

第二阶段：真发一级评论（send_comment，照老功能 xiaohongshu.py 的发送写，全程在同一个 with 页面块里）：
1. 编号、token、文字（reply_text：换行变空格、去首尾空白、最多 280 字）不对 → 没发（NOT_SENT），不开页面。
2. 不知道自己的 uid 先读创作者后台账号；打开笔记页，第一页评论读不到 → 没发；有这个号的一级评论或一模一样的字 → AlreadyReplied。
3. 点底栏评论框（.engage-bar 里**没有**看得见的 .reply-content 的那个，绝不往「回复某人」的框里写）→ 等输入框 → 点它 →
   输入框原来有字 → 没发；插入文字后和要发的不一致 → 没发；「发送」一直灰或被挡 → 没发；按下前再核一次。
4. tab.pressed_send = True 后 click_capture 记 /api/sns/web/v1/comment/post：按钮不见了（None）→ 没按下去、没发。
5. 回应交给 XiaohongshuClient._judge_post：461／471／300011 → RiskControl；code≠0 → 带码拒收（没发出）；5xx、看不懂、
   没等到、浏览器出错 → NeedsManualCheck（结果未确认，不重发）；code 0 拿新评论 id。
6. 隔 READBACK_DELAY 秒重开笔记页：看到新 id → {"outcome": "sent"}；没看到或回读出任何错（登录失效、验证、浏览器出错）
   → {"outcome": "sent_unverified"}。点了「发送」之后任何不确定都不会变成可重发。
   结果的 note 只记点发送后页面新调的接口路径（不写地址参数、评论内容、昵称）。
"""
from __future__ import annotations

import json
import random
import re
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from .. import media_fetch
from ..browser.cdp import BrowserError
from ..client import AlreadyReplied, AuthExpired, ChannelsError, NeedsManualCheck, RiskControl
from .douyin import NOT_SENT, parse_time
from .human_check import CaptchaError, evidence_of
from .xiaohongshu import (COMMENT_PAGE, COMMENT_POST, NO_RESPONSE_TEXT, NOTE_URL, POLL_STEP, POST_WAIT,  # noqa: F401
                          READBACK_DELAY, READY_WAIT, RISK_CODES, RISK_HTTP, SEND_GONE_TEXT, XiaohongshuClient, _iife,
                          _is_login_url, _is_verify_url, _Tab, present_js, reply_text)

PROFILE_URL = "https://www.xiaohongshu.com/user/profile/"
USER_POSTED = "/api/sns/web/v1/user_posted"     # 主页往下滚时页面自己取的笔记列表
OTHER_INFO = "/api/sns/web/v1/user/otherinfo"   # 博主资料（第一屏一般已在内嵌数据里，不一定会调）
PROFILE_PATHS = [USER_POSTED, OTHER_INFO]
NOTE_PATHS = [COMMENT_PAGE]
STATE_OP = "INITIAL_STATE"                      # 诊断里网页内嵌数据的名字
NOTE_SOURCE = "pc_user"                         # 从博主主页点进笔记时网址带的 xsec_source
SEND_CONFIRMED = True                  # 真发一级评论
OPEN_WAIT = 10                         # 秒：打开主页／笔记页最多等接口响应这么久（第一屏不发接口，常常等满）
SETTLE = 2.0
MORE_WAIT = 10                         # 秒：滚一下后最多等新一批笔记
MAX_SCAN_PAGES = 5                     # 一次看主页最多滚几次（加上第一屏）
WHEEL_GAP = (3.0, 8.0)                 # 秒：两次滚动之间随机停多久
WHEEL_DELTA = 3000
HOT_TARGET = 10                        # 素材最多留几条热评
MAX_CAPTION = 1000                     # 素材里的笔记正文最多几个字（同 blogger_service.MAX_CAPTION）
NOTE_MAX = 200                         # 素材说明最长几个字
TOPIC_RE = re.compile(r"#([^#\[\]\s]+)\[[^\[\]#]{0,20}\]#")   # 正文里的话题标记 #穿搭[话题]# → #穿搭
DIAG_MAX = 200                         # 诊断文字最长几个字
NOTE_ID_RE = re.compile(r"[0-9a-f]{24}")
TOKEN_RE = re.compile(r"[A-Za-z0-9_\-=+/]{8,200}")
SOURCE_RE = re.compile(r"[A-Za-z0-9_]{1,40}")

# 网页里服务器写好的数据（只读）：只挑主页、笔记页要用的几块，Vue 的 ref 取原值，转成纯 JSON；读不了是 null。
STATE_JS = """(() => { try {
  const s = window.__INITIAL_STATE__; if (!s) return null;
  const raw = x => (x && typeof x === 'object' && '_rawValue' in x) ? x._rawValue
      : ((x && typeof x === 'object' && '__v_isRef' in x) ? x._value : x);
  const pick = (o, ks) => { const r = {}; for (const k of ks) {
    try { const v = raw(o ? o[k] : null); r[k] = v === undefined ? null : JSON.parse(JSON.stringify(v)); } catch (e) { r[k] = null; } }
    return r; };
  return {user: pick(s.user, ['userPageData', 'notes', 'noteQueries']), note: pick(s.note, ['noteDetailMap'])};
} catch (e) { return null; } })()"""
# 这个页面自己调过哪些小红书接口（只要路径，不要参数和内容），诊断用。接口在 edith.xiaohongshu.com，和页面不同域。
APIS_JS = """(() => { try {
  return [...new Set(performance.getEntriesByType('resource')
    .filter(e => e.initiatorType === 'xmlhttprequest' || e.initiatorType === 'fetch')
    .map(e => new URL(e.name)).filter(u => u.hostname.endsWith('xiaohongshu.com') && u.pathname.startsWith('/api/sns/'))
    .map(u => u.pathname))].slice(0, 12);
} catch (e) { return []; } })()"""
# 同上但不截断（最多 200 个）：点「发送」前后取差集用，免得页面加载时已调过 12 个以上接口，新调的 comment/post 进不了列表。
APIS_ALL_JS = APIS_JS.replace(".slice(0, 12)", ".slice(0, 200)")

# 验证：只看「看得见」的验证元素／iframe（class、id、src 带 captcha）；不看页面文字（评论里可能有「验证码」等字）。
CAPTCHA_JS = """(() => {
  const seen = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden'; };
  return [...document.querySelectorAll('[class*="captcha"], [id*="captcha"], iframe[src*="captcha"]')].some(seen);
})()"""

# 发一级评论用的页面元素（求值为元素或 null，交给 Page.click／click_capture）。只认看得见的元素（宽高都大于 0），
# 只认底部 .engage-bar 里**没有**看得见的 .reply-content 的那个：有 .reply-content 是「回复某人」的框，绝不能往那里写。
_COMMENT_BAR = ("const bars = [...document.querySelectorAll('.engage-bar')]"
                ".filter(b => vis(b) && !vis(b.querySelector('.reply-content')));")
# 评论框：还没激活时是 .not-active 那块，已经激活了就是输入框本身
BOX_JS = _iife(_COMMENT_BAR + " for (const bar of bars) {"
               " const n = bar.querySelector('.not-active'); if (vis(n)) return n; }"
               " for (const bar of bars) {"
               " const e = bar.querySelector('#content-textarea.content-input'); if (vis(e)) return e; }"
               " return null;")
INPUT_JS = _iife(_COMMENT_BAR + " for (const bar of bars) {"
                 " const e = bar.querySelector('#content-textarea.content-input'); if (vis(e)) return e; }"
                 " return null;")
SEND_BTN_JS = _iife(_COMMENT_BAR + " for (const bar of bars) {"
                    " const b = bar.querySelector('button.btn.submit'); if (vis(b)) return b; }"
                    " return null;")
# 「发送」存在、不是灰色（没字时带 gray）、不 disabled
SEND_READY_JS = _iife(f"const b = {SEND_BTN_JS}; return !!b && !b.classList.contains('gray') && !b.disabled;")
# 输入框里现在的字（没有输入框是 null）
INPUT_TEXT_JS = _iife(f"const e = {INPUT_JS}; return e ? e.innerText : null;")


def CLEAR_JS(element_js: str) -> str:  # noqa: N802 —— 和别的 JS 常量一个写法
    """元素中心点上最上面的就是它本身或它里面的东西（没被遮罩、弹窗挡住）→ true。"""
    return _iife(f"const e = {element_js}; if (!e) return false; const r = e.getBoundingClientRect();"
                 " const t = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);"
                 " return !!t && (t === e || e.contains(t));")

NO_VIDEOS_TEXT = "博主主页上没读到笔记"
NO_NAME_TEXT = "博主主页上没读到名字"
NO_COMMENTS_TEXT = "笔记页上没读到评论"
NO_ID_TEXT = "笔记没有编号，这次没发"
BAD_ID_TEXT = "笔记编号不对（应是 24 位十六进制），这次没发"
NO_TOKEN_TEXT = "还没从博主主页拿到这篇笔记的访问口令（xsec_token），要先看一次博主主页"
NOTE_GONE_TEXT = "小红书打不开这篇笔记（%s），可能已删除、设了仅自己可见，或访问口令过期"
PROFILE_TOKEN_TEXT = "博主主页被带去了登录页，但这个号的登录还有效：主页可能要带访问口令（xsec_token），第一阶段还不支持，请把这条原因发给管理员"
CAPTCHA_TEXT = "小红书弹了验证，需要人工处理"
ALREADY_MINE_TEXT = "这篇笔记下已经有这个号的评论，这次没发"
NO_BOX_TEXT = "笔记页上点不到底部的评论框，这次没发"
NO_INPUT_TEXT = "点了评论框，但输入框没有出来，这次没发"
DRAFT_TEXT = "评论框里原来就有字，这次没发"
MISMATCH_TEXT = "评论框里的文字和要发的不一致，这次没发"
SEND_NOT_READY_TEXT = "文字输进去了，但「发送」一直点不了，这次没发"
UNVERIFIED_TEXT = "小红书回了发表成功，但重新打开没看到这条评论，请到小红书里查看"
SEND_NOTE = "点发送后页面新调的接口："      # 发送结果的 note（执行者写进事件），后面只接接口路径


def _walk(node: Any) -> Iterator[dict[str, Any]]:
    """JSON 里所有的对象（深度优先、按出现顺序）。"""
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            yield cur
            stack.extend(reversed(list(cur.values())))
        elif isinstance(cur, list):
            stack.extend(reversed(cur))


def count_of(value: Any) -> int:
    """小红书的计数：数字、数字串，也认「1.2万」「3.5w」「10+」；看不懂是 0。"""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value).strip().lower().replace(",", "")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(万|w)?\+?", text)
    if not m:
        return 0
    return max(0, int(float(m.group(1)) * (10000 if m.group(2) else 1)))


def id_time(note_id: str) -> int:
    """笔记 id（ObjectId）前 8 位十六进制是发布时间（秒）；不是 24 位十六进制是 0。"""
    return int(note_id[:8], 16) if NOTE_ID_RE.fullmatch(str(note_id or "")) else 0


def _first(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return None


def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _uid(user: Any) -> str:
    u = _dict(user)
    return str(u.get("userId") or u.get("user_id") or "")


def split_pid(pid: str) -> tuple[str, dict[str, str]]:
    """博主编号 → (24 位 id, 主页网址要带的参数)。编号可以是纯 id，也可以是 id 后面带上主页链接的参数
    （?xsec_token=…&xsec_source=…，只留这两个）。"""
    text = str(pid or "").strip()
    head, _, query = text.partition("?")
    params = {}
    for k in ("xsec_token", "xsec_source"):
        got = parse_qs(query).get(k)
        if got and (TOKEN_RE if k == "xsec_token" else SOURCE_RE).fullmatch(got[0]):
            params[k] = got[0]
    return head.strip().strip("/"), params


def profile_url(pid: str) -> str:
    uid, params = split_pid(pid)
    return PROFILE_URL + quote(uid, safe="") + ("?" + urlencode(params) if params else "")


def note_url(note_id: str, token: str) -> str:
    return NOTE_URL + quote(note_id, safe="") + "?" + urlencode({"xsec_token": token, "xsec_source": NOTE_SOURCE})


def map_note(raw: dict[str, Any], outer: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """一条笔记（内嵌数据的 noteCard 或 user_posted 里的一条；outer 是包着 noteCard 的那层）→ 评论博主认得的视频。
    id 不是 24 位十六进制就 None。nonce_id 放 xsec_token（打开笔记要用）；发布时间没给就按 id 算；列表里没有评论数，是 0。"""
    outer = outer or {}
    nid = str(_first(raw, "noteId", "note_id") or _first(outer, "id", "noteId", "note_id") or "").strip()
    if not NOTE_ID_RE.fullmatch(nid):
        return None
    token = str(_first(outer, "xsecToken", "xsec_token") or _first(raw, "xsecToken", "xsec_token") or "")
    inter = _dict(raw.get("interactInfo")) or _dict(raw.get("interact_info"))
    return {
        "object_id": nid,
        "nonce_id": token if TOKEN_RE.fullmatch(token) else "",
        "description": str(_first(raw, "displayTitle", "display_title", "title") or ""),
        "published_at": parse_time(raw.get("time")) or id_time(nid),
        "comment_count": count_of(_first(inter, "commentCount", "comment_count")),
        "like_count": count_of(_first(inter, "likedCount", "liked_count")),
    }


def find_notes(bodies: list[Any], pid: str = "") -> list[dict[str, Any]]:
    """响应和内嵌数据里的笔记（按出现顺序、按 id 去重）：带 noteCard 的那层，或本身带 note_id／noteId＋标题的对象。
    给了 pid：作者（user.userId）不是 pid 的一律不收。笔记详情（noteDetailMap 里的 note）不算列表，不收。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    handled: set[int] = set()
    for body in bodies:
        for d in _walk(body):
            if id(d) in handled:
                continue
            card = d.get("noteCard")
            if isinstance(card, dict):
                handled.add(id(card))
                raw, outer = card, d
            elif _first(d, "note_id", "noteId") and ("display_title" in d or "displayTitle" in d):
                raw, outer = d, {}
            else:
                continue
            author = _uid(raw.get("user"))
            if pid and author and author != pid:
                continue
            video = map_note(raw, outer)
            if video and video["object_id"] not in seen:
                seen.add(video["object_id"])
                out.append(video)
    return out


def find_end(bodies: list[Any]) -> bool:
    """笔记列表（带 notes 列表的 user_posted 响应）说没有更多了（has_more 为 false）。内嵌数据的 hasMore 不算
    （不登录时只给十来条也写 false）。"""
    return any(d.get("has_more") is False for body in bodies for d in _walk(body) if isinstance(d.get("notes"), list))


def find_name(bodies: list[Any], pid: str) -> str:
    """博主名字：资料里的 basicInfo.nickname（basic_info 也认）；没有就找 userId 等于 pid 的对象的 nickname／nickName。"""
    for body in bodies:
        for d in _walk(body):
            basic = _dict(d.get("basicInfo")) or _dict(d.get("basic_info"))
            name = basic.get("nickname")
            if isinstance(name, str) and name.strip():
                return name.strip()
    for body in bodies:
        for d in _walk(body):
            if _uid(d) == pid:
                name = _first(d, "nickname", "nickName", "nick_name")
                if isinstance(name, str) and name.strip():
                    return name.strip()
    return ""


def _root_comments(bodies: list[Any]) -> list[dict[str, Any]] | None:
    """一级评论（原始）：comment/page 的 data.comments、内嵌数据 comments.list（带 hasMore／cursor 的那层）。
    一个评论列表都没有是 None（没读到评论区）。楼中楼（subComments、sub_comments）不算。"""
    listed = False
    rows: list[dict[str, Any]] = []
    for body in bodies:
        for d in _walk(body):
            got = None
            if isinstance(d.get("comments"), list) and ("has_more" in d or "cursor" in d):
                got = d["comments"]
            elif isinstance(d.get("list"), list) and ("hasMore" in d or "cursor" in d):
                got = d["list"]
            if got is not None:
                listed = True
                rows.extend(r for r in got if isinstance(r, dict))
    return rows if listed else None


def find_comments(bodies: list[Any]) -> list[dict[str, Any]]:
    """热评（按出现顺序、按 id 去重）：只留文字和点赞数（不留昵称、头像、用户 id）。"""
    out, seen = [], set()
    for r in _root_comments(bodies) or []:
        cid, text = str(r.get("id") or ""), str(r.get("content") or "").strip()
        if not cid or not text or cid in seen:
            continue
        seen.add(cid)
        out.append({"content": text, "like_count": count_of(_first(r, "likeCount", "like_count"))})
    return out


def comment_rows(bodies: list[Any]) -> list[dict[str, str]] | None:
    """笔记页上的一级评论：id、评论人 uid、文字（只在内存里比对：发送前查这个号评论过没有）。没读到评论区是 None。"""
    roots = _root_comments(bodies)
    if roots is None:
        return None
    return [{"cid": str(r.get("id") or ""), "author": _uid(r.get("userInfo") or r.get("user_info")),
             "text": " ".join(str(r.get("content") or "").split())} for r in roots if r.get("id")]


def note_caption(note: Any) -> str:
    """笔记正文：desc（不是字符串当空），话题标记 #穿搭[话题]# 变成 #穿搭，空白折叠，截到 MAX_CAPTION 字。"""
    desc = _dict(note).get("desc")
    if not isinstance(desc, str):
        return ""
    return " ".join(TOPIC_RE.sub(r"#\1", desc).split())[:MAX_CAPTION]


def _https(v: Any) -> str:
    """是 https 地址的字符串才要（只在内存里交给下载器，不写日志、不进说明）。
    小红书内嵌数据里的图片、视频地址常是 http://…xhscdn.com/…：主机属于 xhscdn.com 的改成 https 再交出去
    （下载仍只走 https＋白名单）；别的主机的 http 地址不要。"""
    if not isinstance(v, str):
        return ""
    url = v.strip()
    if url.lower().startswith("https://"):
        return url
    if url.lower().startswith("http://"):
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            return ""
        if any(host == s or host.endswith("." + s) for s in media_fetch.XHS_HOST_SUFFIXES):
            return "https://" + url[len("http://"):]
    return ""


def _image_url(item: Any) -> str:
    """imageList 里的一张图：urlDefault，没有就 infoList 里 imageScene 为 WB_DFT 的 url；都不是 https 是空串。"""
    d = _dict(item)
    url = _https(d.get("urlDefault"))
    if url:
        return url
    infos = d.get("infoList")
    for info in infos if isinstance(infos, list) else []:
        info = _dict(info)
        if info.get("imageScene") == "WB_DFT" and _https(info.get("url")):
            return _https(info.get("url"))
    return ""


def _video_url(video: Any) -> str:
    """video.media.stream.h264[0] 的 masterUrl，没有就 backupUrls[0]。"""
    h264 = _dict(_dict(_dict(video).get("media")).get("stream")).get("h264")
    first = _dict(h264[0]) if isinstance(h264, list) and h264 else {}
    url = _https(first.get("masterUrl"))
    if url:
        return url
    backups = first.get("backupUrls")
    return _https(backups[0]) if isinstance(backups, list) and backups else ""


def _seconds(v: Any) -> int:
    if isinstance(v, bool):
        return 0
    if isinstance(v, (int, float)):
        return max(0, int(v))
    return int(v) if isinstance(v, str) and v.strip().isdigit() else 0


def pick_note_media(note: Any) -> tuple[media_fetch.Media, str, list[str]]:
    """笔记数据 → (交给 media_fetch 的 Media, kind, 缺了什么)。字段名按公开资料写、没在登录页面核对过：
    任何一块类型不对都当没有，绝不抛；缺了哪块只写固定说法（不写地址、不写内容）。
    视频笔记（type 是 video，或有视频地址）：video_url、时长 video.capa.duration、封面＝第一张图；
    图文笔记：image_urls 最多 MAX_IMAGES 张。白名单 xhscdn.com、带 Referer（media_fetch 里只对小红书生效）。"""
    media = media_fetch.Media(allowed=media_fetch.XHS_HOST_SUFFIXES, referer=media_fetch.XHS_REFERER)
    d = _dict(note)
    if not d:
        return media, "images", ["没读到笔记数据"]
    missing: list[str] = []
    raw_images = d.get("imageList")
    images = [u for u in (_image_url(i) for i in raw_images) if u] if isinstance(raw_images, list) else []
    video = d.get("video")
    video_url = _video_url(video)
    if d.get("type") == "video" or video_url:
        media.video_url = video_url
        media.cover_url = images[0] if images else ""
        media.duration = _seconds(_dict(_dict(video).get("capa")).get("duration"))
        if not video_url:
            missing.append("没读到视频地址")
        if not images:
            missing.append("没读到封面地址")
        return media, "video", missing
    media.image_urls = images[:media_fetch.MAX_IMAGES]
    if not isinstance(raw_images, list):
        missing.append("图片列表读不懂")
    elif not images:
        missing.append("没读到图片地址")
    return media, "images", missing


def _seen_text(used: list[str], frames: int) -> str:
    """素材说明里「看到了什么」那一段。"""
    if "images" in used:
        return f"图片 {frames} 张"
    if "frames" in used:
        return f"画面 {frames} 张"
    if "cover" in used:
        return "封面"
    return "没拿到图"


def _note_detail(state: Any, note_id: str) -> dict[str, Any]:
    """内嵌数据里这篇笔记的 note（没有是空 dict）。"""
    m = _dict(_dict(_dict(state).get("note")).get("noteDetailMap"))
    return _dict(_dict(m.get(note_id)).get("note"))


def _bodies(responses: Any, paths: list[str]) -> list[tuple[str, Any]]:
    """capture 的响应 → [(路径去掉 /api/sns/web/, 解析好的 JSON)]；路径不在 paths 里的、不是 JSON 的丢掉。"""
    out = []
    for r in responses or []:
        path = urlsplit(str(r.get("url") or "")).path if isinstance(r, dict) else ""
        if path not in paths:
            continue
        try:
            body = json.loads(str(r.get("text") or ""))
        except ValueError:
            continue
        out.append((path.removeprefix("/api/sns/web/"), body))
    return out


def diagnose(pairs: list[tuple[str, Any]], url: str = "", budget: int = DIAG_MAX, apis: list[Any] | None = None) -> str:
    """诊断：停在哪个网址（只留域名和路径）、页面调过的小红书接口路径、这次听到的响应（名字→data 下或顶层的前三个键；
    内嵌数据记每块有没有、笔记几条）。不含任何内容。最长 budget 个字。"""
    parts = []
    for op, body in pairs[:8]:
        if op == STATE_OP:
            user = _dict(_dict(body).get("user"))
            notes = user.get("notes")
            first = notes[0] if isinstance(notes, list) and notes and isinstance(notes[0], list) else []
            detail = _dict(_dict(_dict(body).get("note")).get("noteDetailMap"))
            parts.append(f"{STATE_OP} 资料{'有' if user.get('userPageData') else '无'} 笔记{len(first)}条 详情{len(detail)}项")
            continue
        data = body.get("data") if isinstance(body, dict) else None
        keys = list(data)[:3] if isinstance(data, dict) else (list(body)[:3] if isinstance(body, dict) else ["?"])
        parts.append(f"{op or '（无名）'}→{','.join(str(k) for k in keys)}")
    where = urlsplit(url)
    head = f"页面 {where.hostname}{where.path}；" if url else ""
    called = [str(a).removeprefix("/api/sns/web/") for a in (apis or []) if isinstance(a, str)][:8]
    mid = f"页面调过 {'、'.join(called) or '无'}；" if apis is not None else ""
    return (head + mid + f"数据 {len(pairs)} 份：" + ("；".join(parts) or "无"))[:max(0, budget)]


def _with_diag(prefix: str, diag: str) -> str:
    """前缀＋（诊断），合计不超过 DIAG_MAX。"""
    return f"{prefix}（{diag[:max(0, DIAG_MAX - len(prefix) - 2)]}）"


def _gone_code(url: str) -> str:
    """停在 /404 时网址里的 error_code（只留数字），没有就「404」。"""
    got = parse_qs(urlsplit(url).query).get("error_code") or [""]
    return f"错误 {got[0]}" if got[0].isdigit() else "404"


def _box_text(shown: Any) -> str | None:
    """输入框里的字：不换行空格换成空格、去首尾空白；读不到（不是字符串）是 None。"""
    return shown.replace("\xa0", " ").strip() if isinstance(shown, str) else None


class XiaohongshuBloggerClient:
    """评论博主的小红书客户端。对外：list_videos、read_nickname、collect_material、send_comment、check_login。"""

    platform = "xiaohongshu"

    def __init__(self, inner: XiaohongshuClient, *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 rand: Callable[[float, float], float] = random.uniform) -> None:
        self.inner = inner
        self._sleep = sleep
        self._clock = clock
        self._rand = rand
        self.nicknames: dict[str, str] = {}
        self.on_nickname: Callable[[str, str], None] | None = None
        self.tokens: dict[str, str] = {}        # 笔记 id → xsec_token（看主页时记下，只在内存）
        self.media_fetcher = media_fetch.fetch_material      # 下载图片／视频并转成画面（测试里换成假的）

    # ---- 会话（转给 inner） ----

    def import_session(self, state: dict[str, Any]) -> None:
        self.inner.import_session(state)

    def export_session(self) -> dict[str, Any]:
        return self.inner.export_session()

    def release_browser(self) -> None:
        self.inner.release_browser()

    def check_login(self) -> None:
        """登录还有效没有（打开一次创作者后台读账号）：失效 AuthExpired；平台要验证不算失效。"""
        self.inner.check_login()

    # ---- 人工过验证（同快手） ----

    @contextmanager
    def human_page(self) -> Iterator[Any]:
        """这个号的浏览器页面：网页只拿它截图、看验证、转发使用者自己的鼠标，程序自己不点。"""
        with self.inner._browser() as tab:
            yield tab.page

    @staticmethod
    def captcha_visible(page: Any) -> bool:
        return _is_verify_url(str(page.url() or "")) or page.evaluate(CAPTCHA_JS) is True

    # ---- 页面 ----

    def _here(self, tab: _Tab) -> str:
        try:
            return str(tab.page.url() or "")
        except Exception:  # noqa: BLE001 —— 只是诊断
            return ""

    def _apis(self, tab: _Tab, expr: str = APIS_JS) -> list[Any]:
        try:
            got = tab.page.evaluate(expr)
        except Exception:  # noqa: BLE001 —— 只是诊断
            return []
        return got if isinstance(got, list) else []

    def _check(self, tab: _Tab, responses: list[dict[str, Any]], *, profile: bool = False) -> None:
        """打开页面之后：被带去登录页 → 先读一次创作者后台的账号（账号没了 AuthExpired；还在：主页是「要带 token」，
        笔记页是读失败）；停在验证页、响应 HTTP 461／471、code 300011、页面上有看得见的验证框 → CaptchaError；
        停在 /404 → ChannelsError（笔记打不开）。"""
        here = self._here(tab)
        if _is_verify_url(here):
            raise CaptchaError(CAPTCHA_TEXT, evidence=evidence_of(tab.page, "停在小红书的验证页"))
        for r in responses:
            code = None
            try:
                body = json.loads(str(r.get("text") or ""))
                code = body.get("code") if isinstance(body, dict) else None
            except ValueError:
                pass
            if r.get("status") in RISK_HTTP or code in RISK_CODES:
                raise CaptchaError(CAPTCHA_TEXT, evidence=evidence_of(tab.page, "小红书接口要求验证"))
        if tab.page.evaluate(CAPTCHA_JS) is True:
            raise CaptchaError(CAPTCHA_TEXT, evidence=evidence_of(tab.page, "页面上有看得见的验证框"))
        if _is_login_url(here):
            try:
                self.inner._read_identity(tab)          # 登录真失效会在这里抛 AuthExpired
            except RiskControl as e:
                raise CaptchaError(CAPTCHA_TEXT, evidence=evidence_of(tab.page, "停在小红书的验证页")) from e
            raise ChannelsError(PROFILE_TOKEN_TEXT if profile else "笔记页被带去了登录页，但这个号的登录还有效")
        parts = urlsplit(here)
        if (parts.hostname or "").endswith("xiaohongshu.com") and parts.path.startswith("/404"):
            raise ChannelsError(NOTE_GONE_TEXT % _gone_code(here))

    def _open(self, tab: _Tab, url: str, paths: list[str], *, profile: bool = False) -> list[tuple[str, Any]]:
        """停够页面间隔，打开 url，记下页面自己发的、路径在 paths 里的响应，再读内嵌数据 → [(名字, JSON)]（内嵌数据名字是 STATE_OP）。"""
        inner = self.inner
        inner._space_out()
        try:
            responses = tab.page.capture(url, list(paths), OPEN_WAIT, SETTLE)
        finally:
            inner._opened_at = self._clock()
        responses = [r for r in responses or [] if isinstance(r, dict)]
        self._check(tab, responses, profile=profile)
        pairs = _bodies(responses, paths)
        try:
            state = tab.page.evaluate(STATE_JS)
        except Exception:  # noqa: BLE001 —— 读不到内嵌数据就只用接口响应
            state = None
        if isinstance(state, dict) and state:
            pairs.append((STATE_OP, state))
        return pairs

    def _remember_name(self, pid: str, bodies: list[Any]) -> str:
        name = find_name(bodies, pid)
        if name:
            self.nicknames[pid] = name
            if self.on_nickname is not None:
                try:
                    self.on_nickname(pid, name)
                except Exception:  # noqa: BLE001 —— 写名字失败不影响看主页
                    pass
        return name

    def _remember_tokens(self, videos: list[dict[str, Any]]) -> None:
        for v in videos:
            if v["nonce_id"]:
                self.tokens[v["object_id"]] = v["nonce_id"]

    def _note_url(self, note_id: str, nonce_id: str, *, sending: bool = False) -> str:
        """笔记网址（带 token）：先用调用方给的 nonce_id，再用内存里的；编号不对、没有 token → ChannelsError
        （发送路径带 NOT_SENT）。这时还没开页面。"""
        code = NOT_SENT if sending else None
        note_id = str(note_id or "").strip()
        if not note_id:
            raise ChannelsError(NO_ID_TEXT, code=code)
        if not NOTE_ID_RE.fullmatch(note_id):
            raise ChannelsError(BAD_ID_TEXT, code=code)
        token = str(nonce_id or "").strip()
        token = token if TOKEN_RE.fullmatch(token) else self.tokens.get(note_id, "")
        if not token:
            raise ChannelsError(NO_TOKEN_TEXT + ("，这次没发" if sending else ""), code=code)
        return note_url(note_id, token)

    # ---- 读博主笔记 ----

    def list_videos(self, pid: str, max_videos: int) -> tuple[list[dict[str, Any]], bool]:
        """博主 pid 主页上的笔记（页面顺序，最多 max_videos 条）；第二个值是有没有翻到底（user_posted 说 has_more 为 false）。
        第一屏读网页内嵌数据；不够就用真实滚轮让页面自己调 user_posted，最多 MAX_SCAN_PAGES 屏。
        一篇都没读到 → ChannelsError（带诊断）；登录失效 AuthExpired；验证 CaptchaError。"""
        uid, _ = split_pid(pid)
        wanted = max(0, int(max_videos))
        with self.inner._browser() as tab:
            pairs = self._open(tab, profile_url(pid), PROFILE_PATHS, profile=True)
            bodies = [b for _, b in pairs]
            self._remember_name(str(pid), bodies)
            videos = find_notes(bodies, uid)
            end = find_end(bodies)
            if not videos and end:
                self.inner._last_ok = self._clock()
                return [], True                              # 博主一篇笔记都没有：读到底了
            if not videos:
                raise ChannelsError(_with_diag(NO_VIDEOS_TEXT, diagnose(pairs, self._here(tab), apis=self._apis(tab))))
            pages = 1
            while not end and len(videos) < wanted and pages < MAX_SCAN_PAGES:
                self._sleep(self._rand(*WHEEL_GAP))
                try:
                    got = tab.page.wheel_capture(683, 600, WHEEL_DELTA, [USER_POSTED], MORE_WAIT, 1.5)
                finally:
                    self.inner._opened_at = self._clock()
                got = [r for r in got or [] if isinstance(r, dict)]
                self._check(tab, got, profile=True)
                pages += 1
                more = [b for _, b in _bodies(got, [USER_POSTED])]
                known = {v["object_id"] for v in videos}
                fresh = [v for v in find_notes(more, uid) if v["object_id"] not in known]
                end = find_end(more)
                if not fresh:
                    break
                videos.extend(fresh)
            self.inner._last_ok = self._clock()
        self._remember_tokens(videos)
        return videos[:wanted], end

    def read_nickname(self, pid: str) -> str:
        """博主名字（打开主页读内嵌的 userPageData.basicInfo）；读不到 ChannelsError（带诊断）。"""
        with self.inner._browser() as tab:
            pairs = self._open(tab, profile_url(pid), PROFILE_PATHS, profile=True)
            bodies = [b for _, b in pairs]
            self._remember_tokens(find_notes(bodies, split_pid(pid)[0]))
            name = self._remember_name(str(pid), bodies)
            if not name:
                raise ChannelsError(_with_diag(NO_NAME_TEXT, diagnose(pairs, self._here(tab), apis=self._apis(tab))))
            self.inner._last_ok = self._clock()
        return name

    # ---- 素材 ----

    def collect_material(self, object_id: str, want_audio: bool = False, work_dir: Any = None, *,
                         nonce_id: str = "") -> dict[str, Any]:
        """素材：笔记页内嵌的第一页热评（最多 HOT_TARGET 条，只留文字和点赞数）＋笔记正文（caption）＋
        图文笔记的图片（最多 MAX_IMAGES 张）或视频笔记的画面（抽 16 张，失败退回封面）。
        图片、视频只用笔记数据里小红书给的地址，经 media_fetch 下载（xhscdn.com 白名单、带 Referer、不带 cookie、
        不跟随重定向）；任何一环失败都降级（画面→封面→只有正文和热评），不抛。
        总期限 MATERIAL_TOTAL_SECONDS 从打开页面前算起。没 token、没读到评论 → ChannelsError（带诊断），执行者会改按文案写。
        note：「小红书：正文 N 字、<图片 K 张|画面 K 张|封面|没拿到图>、热评 M 条；下载诊断：…」，不写地址和内容。"""
        url = self._note_url(object_id, nonce_id)
        deadline = self._clock() + media_fetch.MATERIAL_TOTAL_SECONDS
        with self.inner._browser() as tab:
            pairs = self._open(tab, url, NOTE_PATHS)
            hot = find_comments([b for _, b in pairs])[:HOT_TARGET]
            state = next((b for op, b in pairs if op == STATE_OP), None)
            detail = _note_detail(state, str(object_id).strip())
            if not hot and not detail:          # 评论和笔记数据都没读到：页面没打开对。新笔记零评论照样交正文和图片
                raise ChannelsError(_with_diag(NO_COMMENTS_TEXT, diagnose(pairs, self._here(tab))))
            self.inner._last_ok = self._clock()
        caption = note_caption(detail)
        media, kind, missing = pick_note_media(detail)
        try:
            fetched = self.media_fetcher(media, want_audio=want_audio, work_dir=work_dir, deadline=deadline,
                                         clock=self._clock, sleep=self._sleep)
        except Exception as e:  # noqa: BLE001 —— 下载器本身不抛；万一抛了也只当没拿到图
            fetched = media_fetch.Fetched(notes=[f"意外（{type(e).__name__}）"])
        used = [u for u in ("frames", "images", "cover") if u in fetched.used]
        frames = list(fetched.frames) if used else []
        audio = fetched.audio if "audio" in fetched.used else b""
        if audio:
            used.append("audio")
        if hot:
            used.append("comments")
        head =f"小红书：正文 {len(caption)} 字、{_seen_text(used, len(frames))}、热评 {len(hot)} 条"
        if missing:
            head += "；" + "、".join(missing)
        note = head + "；下载诊断：" + "；".join(str(n) for n in fetched.notes)
        return {"kind": kind, "frames": frames, "audio": audio, "audio_format": "m4a" if audio else "",
                "duration": int(fetched.duration or media.duration or 0), "music": "", "comments": hot,
                "caption": caption, "used": used, "note": note[:NOTE_MAX]}

    # ---- 发一级评论（第二阶段：真发） ----

    def send_comment(self, object_id: str, content: str, *, nonce_id: str = "") -> dict[str, str]:
        """给笔记发一条一级评论。返回 {"outcome": "sent" | "sent_unverified", "detail": 文字, "note": 接口路径}。
        点「发送」之前出错都是没发（NOT_SENT；登录失效 AuthExpired、验证 CaptchaError、这个号评论过 AlreadyReplied）；
        点了之后只有平台明确拒收（RiskControl、带平台错误码的 ChannelsError）算没发出，其余不确定都是 NeedsManualCheck
        或 sent_unverified，绝不变成可重发。步骤见文件头。"""
        url = self._note_url(object_id, nonce_id, sending=True)
        text = reply_text(content)                              # 空的、太长的：NOT_SENT，不开页面
        with self.inner._browser(sending=True) as tab:
            self._prepare_send(tab, url, text)
            new_id, note = self._press_send(tab)
            seen = self._seen_on_readback(tab, url, new_id)
        if seen:
            self.inner._last_ok = self._clock()
            return {"outcome": "sent", "detail": "", "note": note}
        return {"outcome": "sent_unverified", "detail": UNVERIFIED_TEXT, "note": note}

    def _wait_for(self, tab: _Tab, expr: str) -> bool:
        """每 POLL_STEP 秒求值一次 expr，等它是 true，最多 READY_WAIT 秒（按次数算，不看时钟）。"""
        tries = int(READY_WAIT / POLL_STEP)
        for i in range(tries + 1):
            if tab.page.evaluate(expr) is True:
                return True
            if i < tries:
                self._sleep(POLL_STEP)
        return False

    def _mine(self, rows: list[dict[str, str]], text: str) -> bool:
        """第一页评论里有没有这个号的一级评论，或一模一样的字（上次可能已经发出去了）。"""
        uid, want = self.inner._uid, " ".join(text.split())
        return any((uid and r["author"] == uid) or r["text"] == want for r in rows)

    def _prepare_send(self, tab: _Tab, url: str, text: str) -> None:
        """点「发送」之前的全部步骤；出错一律是没发出：一般错误变成 NOT_SENT，登录失效、验证、这个号评论过照原样抛。"""
        try:
            if not self.inner._uid:
                try:
                    self.inner._read_identity(tab)              # 不知道自己是谁就分不出这个号评论过没有
                except RiskControl as e:
                    raise CaptchaError(CAPTCHA_TEXT, evidence=evidence_of(tab.page, "停在小红书的验证页")) from e
            pairs = self._open(tab, url, NOTE_PATHS)
            rows = comment_rows([b for _, b in pairs])
            if rows is None:
                raise ChannelsError(_with_diag(NO_COMMENTS_TEXT, diagnose(pairs, self._here(tab))), code=NOT_SENT)
            if self._mine(rows, text):
                raise AlreadyReplied(ALREADY_MINE_TEXT, code=NOT_SENT)
            self._type_comment(tab, text)
        except (AuthExpired, CaptchaError, NeedsManualCheck):
            raise                                               # NeedsManualCheck 这里不会有；列出来是绝不把它改成没发出
        except ChannelsError as e:
            if e.code is None:                                  # 打不开笔记等一般错误：明确没发出
                raise ChannelsError(f"{e}；这次没发", code=NOT_SENT) from e
            raise

    def _type_comment(self, tab: _Tab, text: str) -> None:
        """点评论框 → 等输入框 → 点它 → 确认原来是空的 → 插入 → 核对文字 → 等「发送」可点、没被挡 → 紧挨着按下前再核一次。"""
        page = tab.page
        if not self._wait_for(tab, present_js(BOX_JS)) or not page.click(BOX_JS):
            raise ChannelsError(NO_BOX_TEXT, code=NOT_SENT)
        if not self._wait_for(tab, present_js(INPUT_JS)) or not page.click(INPUT_JS):
            raise ChannelsError(NO_INPUT_TEXT, code=NOT_SENT)
        before = _box_text(page.evaluate(INPUT_TEXT_JS))
        if before is None:
            raise ChannelsError(NO_INPUT_TEXT, code=NOT_SENT)
        if before:
            raise ChannelsError(DRAFT_TEXT, code=NOT_SENT)      # 原来有草稿：插进去发出的就不是这份
        page.insert_text(text)
        if _box_text(page.evaluate(INPUT_TEXT_JS)) != text:
            raise ChannelsError(MISMATCH_TEXT, code=NOT_SENT)
        clear = CLEAR_JS(SEND_BTN_JS)
        if not self._wait_for(tab, SEND_READY_JS) or not self._wait_for(tab, clear):
            raise ChannelsError(SEND_NOT_READY_TEXT, code=NOT_SENT)
        if page.evaluate(SEND_READY_JS) is not True or page.evaluate(clear) is not True:     # 紧挨着按下之前，不再等
            raise ChannelsError(SEND_NOT_READY_TEXT, code=NOT_SENT)

    def _press_send(self, tab: _Tab) -> tuple[str, str]:
        """点「发送」并记页面自己的 comment/post 响应，返回（新评论 id，note）。按钮没了（None）→ 没发出；
        点的过程中浏览器出错、回应等不到或看不懂 → NeedsManualCheck；平台明确拒收 → RiskControl／带码的 ChannelsError。"""
        before = self._apis(tab, APIS_ALL_JS)
        tab.pressed_send = True                                 # 从这里起，浏览器出错就不知道点下去没有
        try:
            hits = tab.page.click_capture(SEND_BTN_JS, [COMMENT_POST], POST_WAIT)
        except BrowserError as e:
            raise NeedsManualCheck(NO_RESPONSE_TEXT) from e
        if hits is None:                                        # 元素没点到：确实没按下去
            tab.pressed_send = False
            raise ChannelsError(SEND_GONE_TEXT, code=NOT_SENT)
        fresh = [str(a) for a in self._apis(tab, APIS_ALL_JS) if isinstance(a, str) and a not in before]
        note = SEND_NOTE + ("、".join(fresh[:8]) or "无")
        try:
            new_id = self.inner._judge_post(tab, list(hits) if isinstance(hits, list) else [])
        except (RiskControl, NeedsManualCheck):
            raise
        except ChannelsError as e:
            if e.code is not None and e.code != NOT_SENT:       # 平台带错误码拒收：没发出
                raise
            raise NeedsManualCheck(NO_RESPONSE_TEXT) from e
        except Exception as e:  # noqa: BLE001 —— 点了发送之后，意料之外的错也只能算「没等到回应」，绝不能变成可重发
            raise NeedsManualCheck(NO_RESPONSE_TEXT) from e
        return new_id, note

    def _seen_on_readback(self, tab: _Tab, url: str, new_id: str) -> bool:
        """隔 READBACK_DELAY 秒重开笔记页，第一页评论里有没有新 id。这一步出任何错（登录失效、验证、浏览器出错……）
        都当没看到：评论可能已经发出，只能是「结果未确认」。"""
        try:
            self._sleep(READBACK_DELAY)
            pairs = self._open(tab, url, NOTE_PATHS)
            rows = comment_rows([b for _, b in pairs]) or []
        except Exception:  # noqa: BLE001 —— 见上
            return False
        return any(r["cid"] == new_id for r in rows)
