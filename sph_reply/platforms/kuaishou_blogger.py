"""快手评论博主客户端（第一步：只读＋记下页面结构；发送开关关着）。设计 docs/superpowers/specs/2026-11-23-kuaishou-blogger-design.md。

KuaishouBloggerClient 包住现有的 KuaishouClient（登录、会话导入导出、_browser 页面管理、登录页／验证页判断），
不改 kuaishou.py 里「回复自己作品评论」的老功能；浏览器 key 与老功能相同（kuaishou:<资料夹>），两边互相排队。

只读页面自己发出的接口响应（Page.capture／wheel_capture）和网页里服务器写好的 INIT_STATE：绝不 fetch、不自己拼签名、
不改指纹、不做反检测；页面上弹验证就停（CaptchaError），不碰它、不重试。

（在真页面上核对）：博主主页不再走 GraphQL——作品列表是页面自己 POST 的 /rest/v/profile/feed
（请求体带 user_id、pcursor、page），资料是 /rest/v/profile/get，两个都带快手自己的签名（所以只能听，不能自己调）；
网页里的 window.INIT_STATE 也存着服务器取好的资料（profile.user_name、user_id，不登录也有）。作品页（short-video）还是 /graphql。

本机打不开 www.kuaishou.com，接口名和响应形状没在真页面上核对过，所以这里**按结构**找作品和评论（不写死接口名）：
- 作品：带 id 和 caption 的对象（photo）；评论：带 commentId 和 content 的对象；
- 什么都没解析出来时，把这次页面发了哪些 GraphQL 操作、响应的顶层键写进错误文字（诊断），方便在服务器上核对。
发评论（send_comment）在 SEND_CONFIRMED 为假时不发：只读地记下评论框附近的结构写进「没发出」的原因。

 真发（照– 在服务器上记下的结构：评论框 textarea.pl-textarea「说点什么...」、按钮 button.submit-button，
有字后带 valid）：打开作品页 → 复查这个号评论过没有 → 点评论框、输入、核对文字 → 点「发送」，记下页面自己发出的
GraphQL／评论接口的响应 → 从按下算起第 12、22、35 秒回读评论区。快手网页版发评论的接口没有公开资料，所以按结构认结果
（响应里带 commentId、内容和稿子一样的对象），认不出就靠回读；点了「发送」之后绝不重发：认不出、回读没看到都是
「已发出未核实」或「结果未确认」，并把页面点发送后调过的接口路径写进说明，方便核对。
"""
from __future__ import annotations

import json
import logging
import random
import re
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator
from urllib.parse import quote, urlsplit

from ..client import AlreadyReplied, ChannelsError, NeedsManualCheck, RiskControl
from .douyin import NOT_SENT, parse_time
from .human_check import CaptchaError, evidence_of
from .kuaishou import (ABNORMAL_RESULT, ABNORMAL_TEXT, GRAPHQL, LOGIN_RESULTS, PHOTO_URL, KuaishouClient,  # noqa: F401
                       _Tab, _is_verify_url, ready_js)

_log = logging.getLogger("sph_reply.kuaishou_blogger")

PROFILE_URL = "https://www.kuaishou.com/profile/"
PROFILE_FEED = "/rest/v/profile/feed"         # 主页作品列表（页面自己 POST，请求体 user_id 是博主）
PROFILE_GET = "/rest/v/profile/get"           # 主页资料
PROFILE_PATHS = [PROFILE_FEED, PROFILE_GET]
INIT_OP = "INIT_STATE"                        # 诊断里网页内嵌数据的名字
SEND_CONFIRMED = True                  # 打开：第一条真发由使用者在场时打开快手执行者的「自动评论」来控制
OPEN_WAIT = 15                         # 秒：打开主页／作品页最多等 GraphQL 响应这么久
SETTLE = 2.0                           # 秒：GraphQL 收完后再等这么久没有新请求才算页面取完（主页可能连发几个）
MORE_WAIT = 10                         # 秒：滚一下后最多等新一批作品
MAX_SCAN_PAGES = 5                     # 一次看主页最多滚几次（加上第一屏）
WHEEL_GAP = (3.0, 8.0)                 # 秒：两次滚动之间随机停多久
WHEEL_DELTA = 3000
HOT_TARGET = 10                        # 素材最多留几条热评
DIAG_MAX = 200                         # 诊断文字最长几个字

# 网页里服务器写好的数据（只读；转成纯 JSON，读不了是 null）。
INIT_STATE_JS = """(() => { try { return JSON.parse(JSON.stringify(window.INIT_STATE || null)); } catch (e) { return null; } })()"""
# 这个页面自己调过哪些本站接口（只要路径，不要参数和内容），诊断用。
APIS_JS = """(() => { try {
  return [...new Set(performance.getEntriesByType('resource')
    .filter(e => e.initiatorType === 'xmlhttprequest' || e.initiatorType === 'fetch')
    .map(e => new URL(e.name)).filter(u => u.hostname === location.hostname).map(u => u.pathname))].slice(0, 12);
} catch (e) { return []; } })()"""

# 发评论前后比一比，找出点发送后新调的接口：按条目数算（不去重；GraphQL 打开页面时就调过，去重就看不出来）
ALL_APIS_JS = """(() => { try {
  const ps = performance.getEntriesByType('resource')
    .filter(e => e.initiatorType === 'xmlhttprequest' || e.initiatorType === 'fetch')
    .map(e => new URL(e.name)).filter(u => u.hostname === location.hostname).map(u => u.pathname);
  return {n: ps.length, tail: ps.slice(-30)};
} catch (e) { return {n: 0, tail: []}; } })()"""

NO_VIDEOS_TEXT = "博主主页上没读到作品"
NO_NAME_TEXT = "博主主页上没读到名字"
NO_COMMENTS_TEXT = "作品页上没读到评论"
NO_ID_TEXT = "视频没有编号，这次没发"
# ---- 真发
BOX_JS = "document.querySelector('textarea.pl-textarea')"
BOX_COUNT_JS = """(() => [...document.querySelectorAll('textarea.pl-textarea')].filter(e => {
  const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; }).length)()"""
BOX_VALUE_JS = "(() => { const e = document.querySelector('textarea.pl-textarea'); return e ? e.value : null; })()"
SEND_JS = "document.querySelector('button.submit-button')"
SEND_READY_JS = """(() => { const b = document.querySelector('button.submit-button'); if (!b) return false;
  const r = b.getBoundingClientRect(); return r.width > 0 && r.height > 0 && !b.disabled && b.classList.contains('valid'); })()"""
PUBLISH_PATHS = [GRAPHQL, "/rest/v/photo/comment/add", "/rest/v/comment/add"]   # 发评论可能走的接口（没公开资料，按结构认）
MAX_CHARS = 254                        # 快手评论最长字数（采样：创作者后台评论框 254 字）
READY_WAIT = 5.0                       # 秒：等评论框、发送按钮可用，各最多等这么久
POLL_STEP = 0.5
PUBLISH_WAIT = 8                       # 秒：点「发送」后等接口响应这么久（名单里的接口不会都出现，所以总是等满）
READBACK_TIMES = (12.0, 22.0, 35.0)    # 秒：从按下「发送」算起第几秒各回读一次（第一次在等响应之后）
EMPTY_TEXT = "评论内容是空的，这次没发"
TOO_LONG_TEXT = f"评论超过 {MAX_CHARS} 字，这次没发"
ALREADY_MINE_TEXT = "这个号已经评论过这个视频，这次没发"
NO_BOX_TEXT = "作品页上找不到评论框（或不止一个、被挡住），这次没发"
NO_LIST_TEXT = "作品页上没读到评论区，没法确认这个号评论过没有，这次没发"
MISMATCH_TEXT = "评论框里的字和稿子对不上，这次没发"
SEND_NOT_READY_TEXT = "「发送」按钮没变成可点，这次没发"
SEND_GONE_TEXT = "要点的时候「发送」按钮不见了，这次没发"
REFUSED_TEXT = "快手拒收了这条评论（%s）"
NO_RESPONSE_TEXT = "点了发送，但没认出快手的回应，请到快手里看这条评论发出去没有"
WRONG_CONTENT_TEXT = "快手回了发布成功，但发出去的内容和稿子对不上，请到快手里看一下"
UNVERIFIED_TEXT = "已发出，回读时暂时没在评论区看到（还在审核或评论很多时常见），可以到视频下看一眼"
SEND_OFF_TEXT = "快手评论博主的发送还在核对（第一条真发要使用者在场），这次没发"
CAPTCHA_TEXT = "快手弹了验证，需要人工处理"

# 验证：只看「看得见」的验证元素／iframe（class、id、src 带 captcha）；不看页面文字（评论里可能有「验证码」等字）。
CAPTCHA_JS = """(() => {
  const seen = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden'; };
  return [...document.querySelectorAll('[class*="captcha"], [id*="captcha"], iframe[src*="captcha"]')].some(seen);
})()"""

# 发送开关关着时的只读探查：评论框附近的输入框、按钮（标签、前两个 class、placeholder、按钮字），页面上有没有「登录」按钮。
# 不点、不聚焦、不输入，只读 DOM；按钮字最多 6 个字，不读评论内容。
SEND_PROBE_JS = """(() => {
  const seen = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const d = e => e.tagName.toLowerCase() + ((typeof e.className === 'string' && e.className.trim())
      ? '.' + e.className.trim().split(/\\s+/).slice(0, 2).join('.') : '');
  const inputs = [...document.querySelectorAll('textarea, input[type="text"], input:not([type]), [contenteditable="true"]')]
      .filter(e => seen(e) && !e.closest('header, [class*="search"]') && !/search|搜索/i.test(String(e.className) + (e.getAttribute('placeholder') || '')))
      .slice(0, 3).map(e => d(e) + (e.getAttribute('placeholder') ? '「' + e.getAttribute('placeholder').slice(0, 12) + '」' : ''));
  const buttons = [...document.querySelectorAll('button, [role="button"], [class*="btn"], [class*="send"], [class*="submit"]')]
      .filter(e => seen(e) && /发送|发布|评论/.test((e.innerText || '').trim()) && (e.innerText || '').trim().length <= 6)
      .slice(0, 3).map(e => d(e) + '「' + (e.innerText || '').trim() + '」');
  const login = [...document.querySelectorAll('button, a, div, span')]
      .some(e => seen(e) && (e.innerText || '').trim() === '登录');
  return {inputs, buttons, login};
})()"""


def _walk(node: Any) -> Iterator[dict[str, Any]]:
    """响应 JSON 里所有的对象（深度优先、按出现顺序）。"""
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            yield cur
            stack.extend(reversed(list(cur.values())))
        elif isinstance(cur, list):
            stack.extend(reversed(cur))


def count_of(value: Any) -> int:
    """快手的计数：数字、数字串，也认「1.2万」「3.5w」；看不懂是 0。"""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value).strip().lower().replace(",", "")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(万|w)?\+?", text)
    if not m:
        return 0
    n = float(m.group(1)) * (10000 if m.group(2) else 1)
    return max(0, int(n))


def map_photo(raw: dict[str, Any]) -> dict[str, Any] | None:
    """一个作品对象 → 评论博主认得的视频。id 不像作品编号就 None。快手作品没有 nonce，nonce_id 是空串。"""
    pid = str(raw.get("id") or raw.get("photoId") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-]{3,64}", pid):
        return None
    return {
        "object_id": pid,
        "nonce_id": "",
        "description": str(raw.get("caption") or ""),
        "published_at": parse_time(raw.get("timestamp")),
        "comment_count": count_of(raw.get("commentCount")),
        "like_count": count_of(raw.get("realLikeCount") if raw.get("realLikeCount") is not None else raw.get("likeCount")),
    }


def _author_id(d: dict[str, Any]) -> str:
    author = d.get("author")
    return str(author.get("id") or "") if isinstance(author, dict) else ""


def find_photos(bodies: list[Any], pid: str = "") -> list[dict[str, Any]]:
    """响应里的作品（按出现顺序、按 id 去重）：feeds 里的 {photo: {...}}，或本身带 id＋caption 的对象。
    给了 pid：带作者（author.id）而作者不是 pid 的一律不收（主页上的推荐、喜欢、合集是别人的作品）。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    handled: set[int] = set()            # feed 里的 photo 已经随 feed 判过（收或不收），往下走到它本身时不再单独判
    for body in bodies:
        for d in _walk(body):
            if id(d) in handled:
                continue
            raw = d.get("photo") if isinstance(d.get("photo"), dict) else (d if "caption" in d and "id" in d else None)
            if isinstance(d.get("photo"), dict):
                handled.add(id(d["photo"]))
            if not isinstance(raw, dict) or (pid and any(a and a != pid for a in (_author_id(d), _author_id(raw)))):
                continue
            video = map_photo(raw)
            if video and video["object_id"] not in seen:
                seen.add(video["object_id"])
                out.append(video)
    return out


def _feeds(body: Any) -> list[dict[str, Any]]:
    """响应里带 feeds 列表的对象（作品列表本身）。"""
    return [d for d in _walk(body) if isinstance(d.get("feeds"), list)]


def find_end(bodies: list[Any]) -> bool:
    """作品列表（带 feeds 的对象）的分页游标说「没有更多了」（pcursor = no_more）；别的响应里的游标不算。"""
    return any(str(d.get("pcursor") or "") == "no_more" for body in bodies for d in _feeds(body))


def find_name(bodies: list[Any], pid: str) -> str:
    """博主名字：资料里的 user_name；没有就找作者对象里 id 等于 pid 的 name。读不到是空串。"""
    for body in bodies:
        for d in _walk(body):
            name = d.get("user_name")
            owner = str(d.get("user_id") or d.get("userId") or "")
            if isinstance(name, str) and name.strip() and (not owner or owner == pid):   # 带 user_id 的必须是这个博主
                return name.strip()
    for body in bodies:
        for d in _walk(body):
            if str(d.get("id") or "") == pid and isinstance(d.get("name"), str) and d["name"].strip():
                return d["name"].strip()
    return ""


def find_comments(bodies: list[Any]) -> list[dict[str, Any]]:
    """一级评论（按出现顺序，按 commentId 去重）：有 rootComments 就只取它里面的，没有就取所有带 commentId＋content 的对象。
    只留文字和点赞数（不留昵称、头像）。"""
    roots: list[Any] = []
    for body in bodies:
        for d in _walk(body):
            if isinstance(d.get("rootComments"), list):
                roots.extend(d["rootComments"])
    rows = [r for r in roots if isinstance(r, dict)] if roots else [
        d for body in bodies for d in _walk(body) if "commentId" in d and isinstance(d.get("content"), str)]
    out, seen = [], set()
    for r in rows:
        cid, text = str(r.get("commentId") or ""), str(r.get("content") or "").strip()
        if not cid or not text or cid in seen:
            continue
        seen.add(cid)
        out.append({"content": text, "like_count": count_of(r.get("likedCount") if r.get("likedCount") is not None
                                                               else r.get("likeCount"))})
    return out


def comment_rows(bodies: list[Any]) -> list[dict[str, str]] | None:
    """作品页上的一级评论（同 find_comments 的找法），留 commentId、authorId（3x 开头的公开 id）、content
    （只在内存里比对，不写库、不记日志）。响应里一个 rootComments 列表都没有、也没有评论对象：没读到评论区，返回 None。"""
    roots: list[Any] = []
    listed = False
    for body in bodies:
        for d in _walk(body):
            if isinstance(d.get("rootComments"), list):
                listed = True
                roots.extend(d["rootComments"])
    rows = [r for r in roots if isinstance(r, dict)] if roots else [
        d for body in bodies for d in _walk(body) if "commentId" in d and isinstance(d.get("content"), str)]
    if not listed and not rows:
        return None
    return [{"cid": str(r.get("commentId") or ""), "author": str(r.get("authorId") or ""),
             "text": _norm(r.get("content"))} for r in rows if r.get("commentId")]


def _norm(text: Any) -> str:
    return " ".join(str(text or "").replace("\xa0", " ").split())


SEND_NOTE = "点发送后页面新调的接口："      # 发送结果的 note（执行者写进事件），后面只接接口路径和操作名
ABNORMAL = "abnormal"                  # published() 认出快手回「号状态异常」（119120）


def published(rows: list[tuple[str, Any, Any]], text: str) -> tuple[str, str]:
    """点「发送」后收到的响应 [(操作名或路径, HTTP 状态, 正文)] → (新评论的 commentId, 拒收原因)。都认不出是 ("", "")。
    - 新评论：带 commentId、content 和稿子一样的对象（不论哪个接口）；
    - 拒收：只认名字明确是发评论的响应（REST 路径带 comment/add，或 GraphQL 操作名同时带 comment 和 add），而且
      HTTP 状态低于 500、result 是整数（不是 bool）、不是 1、不是登录失效（109/110）；GraphQL 还要 data 是空的。
      result 是 119120（号状态异常）时拒收原因是 ABNORMAL，调用方抛 RiskControl。同 kuaishou.py 回复评论的规矩。其余一律认不出（之后靠回读，绝不当成没发）。"""
    want = _norm(text)
    for _, _, body in rows:
        for d in _walk(body):
            if d.get("commentId") and _norm(d.get("content")) == want:
                return str(d["commentId"]), ""
    for op, status, body in rows:
        name = op.lower()
        if not (("comment" in name and "add" in name) or "comment/add" in name) or not isinstance(body, dict):
            continue
        if not isinstance(status, int) or isinstance(status, bool) or status >= 500:
            continue
        result = body.get("result")
        errors = body.get("errors")
        data = body.get("data")
        if errors and not data and result is None:                    # GraphQL：没有数据、只有错误
            why = errors[0].get("message") if isinstance(errors, list) and errors and isinstance(errors[0], dict) else ""
            return "", str(why or "GraphQL 出错")[:60]
        if result == ABNORMAL_RESULT and not isinstance(result, bool):
            return "", ABNORMAL                                       # 号状态异常：调用方当风控（暂停、算可能已发出）
        if isinstance(result, int) and not isinstance(result, bool) and result not in (1, *LOGIN_RESULTS):
            return "", str(body.get("error_msg") or body.get("message") or f"result {result}")[:60]
    return "", ""


def publish_rows(responses: Any) -> list[tuple[str, Any, Any]]:
    """click_capture 的响应 → [(GraphQL 操作名或 REST 路径去掉 /rest/v/, HTTP 状态, 解析好的正文)]；解析不了的正文是 None。"""
    out = []
    for r in responses or []:
        if not isinstance(r, dict):
            continue
        path = urlsplit(str(r.get("url") or "")).path
        op = str(_post(r).get("operationName") or "") if path == GRAPHQL else path.removeprefix("/rest/v/")
        try:
            body = json.loads(str(r.get("text") or ""))
        except ValueError:
            body = None
        out.append((op, r.get("status"), body))
    return out


def _post(r: dict[str, Any]) -> dict[str, Any]:
    try:
        post = json.loads(str(r.get("post") or "") or "{}")
    except ValueError:
        return {}
    return post if isinstance(post, dict) else {}


def _bodies(responses: Any, paths: list[str] | None = None) -> list[tuple[str, Any]]:
    """capture 的响应 → [(名字, 解析好的 JSON)]；路径不在 paths（默认只认 /graphql）里的、不是 JSON 的丢掉。
    名字：GraphQL 是请求体里的操作名（读不到空串），/rest/v/ 接口是 /rest/v/ 后面那段（如 profile/feed）。"""
    allowed = paths or [GRAPHQL]
    out = []
    for r in responses or []:
        path = urlsplit(str(r.get("url") or "")).path if isinstance(r, dict) else ""
        if path not in allowed:
            continue
        try:
            body = json.loads(str(r.get("text") or ""))
        except ValueError:
            continue
        op = str(_post(r).get("operationName") or "") if path == GRAPHQL else path.removeprefix("/rest/v/")
        out.append((op, body))
    return out


def own_feeds(responses: Any, pid: str) -> list[Any]:
    """页面为这个博主取的「作品」列表：/rest/v/profile/feed、请求体 user_id 就是 pid、page 是 profile（或没写）；
    喜欢、收藏等别的标签页（page 是别的）不算。"""
    out = []
    for r in responses or []:
        if (isinstance(r, dict) and urlsplit(str(r.get("url") or "")).path == PROFILE_FEED
                and str(_post(r).get("user_id") or "") == pid and str(_post(r).get("page") or "profile") == "profile"):
            try:
                out.append(json.loads(str(r.get("text") or "")))
            except ValueError:
                pass
    return out


def diagnose(pairs: list[tuple[str, Any]], url: str = "", budget: int = DIAG_MAX, apis: list[Any] | None = None) -> str:
    """诊断：停在哪个网址（只留域名和路径，放最前面）、这次听到的接口响应（名字→data 下或顶层的前三个键，名字和键一样只写一次）、
    页面自己调过的本站接口路径（apis）。不含任何内容。最长 budget 个字。"""
    parts = []
    for op, body in pairs[:8]:
        if op == INIT_OP:                                   # 内嵌数据的键是编码过的长串，只记条数
            parts.append(f"{INIT_OP} {len(body) if isinstance(body, dict) else 0} 项")
            continue
        data = body.get("data") if isinstance(body, dict) else None
        keys = list(data)[:3] if isinstance(data, dict) else (list(body)[:3] if isinstance(body, dict) else ["?"])
        parts.append(op if op and keys == [op] else f"{op or '（无名）'}→{','.join(str(k) for k in keys)}")
    where = urlsplit(url)
    head = f"页面 {where.hostname}{where.path}；" if url else ""
    called = [str(a).removeprefix("/rest/v/") for a in (apis or []) if isinstance(a, str)][:8]
    mid = f"页面调过 {'、'.join(called) or '无'}；" if apis is not None else ""     # 放在前面，截断时先丢后面的
    return (head + mid + f"接口 {len(pairs)} 个：" + ("；".join(parts) or "无"))[:max(0, budget)]


def _with_diag(prefix: str, diag: str) -> str:
    """前缀＋（诊断），合计不超过 DIAG_MAX（存库时还会截到 200，所以按前缀扣掉预算）。"""
    return f"{prefix}（{diag[:max(0, DIAG_MAX - len(prefix) - 2)]}）"


class KuaishouBloggerClient:
    """评论博主的快手客户端。对外：list_videos、read_nickname、collect_material、send_comment、check_login。"""

    platform = "kuaishou"

    def __init__(self, inner: KuaishouClient, *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 rand: Callable[[float, float], float] = random.uniform) -> None:
        self.inner = inner
        self._sleep = sleep
        self._clock = clock
        self._rand = rand
        self.nicknames: dict[str, str] = {}
        self.on_nickname: Callable[[str, str], None] | None = None
        self.public_id = ""                  # 这个号在快手的公开 id（3x 开头）：第一次发出、回读认出自己的评论后记下（只在内存）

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

    # ---- 人工过验证 ----

    @contextmanager
    def human_page(self) -> Iterator[Any]:
        """人工过验证：这个号的浏览器页面（拿不到同 _browser 的报错）。网页只拿它截图、看验证、转发使用者自己的鼠标，
        程序自己不点。"""
        with self.inner._browser() as tab:
            yield tab.page

    @staticmethod
    def captcha_visible(page: Any) -> bool:
        """验证还在不在：停在快手的验证页，或页面上有看得见的验证框（同 _check 的判断，只读）。"""
        return _is_verify_url(str(page.url() or "")) or page.evaluate(CAPTCHA_JS) is True

    # ---- 页面 ----

    @staticmethod
    def _stop_if_captcha(tab: _Tab) -> None:
        if tab.page.evaluate(CAPTCHA_JS) is True:
            raise CaptchaError(CAPTCHA_TEXT, evidence=evidence_of(tab.page, "页面上有看得见的验证框"))

    def _check(self, tab: _Tab) -> None:
        """停在登录页 → AuthExpired；停在验证页（kuaishou.py 报 RiskControl）或弹了验证 → CaptchaError。
        验证页一律当验证码：执行者在读名字、读素材时也会因此暂停，不会接着开页面。"""
        try:
            self.inner._check_page(tab)
        except RiskControl as e:
            raise CaptchaError(CAPTCHA_TEXT, evidence=evidence_of(tab.page, "停在快手的验证页")) from e
        self._stop_if_captcha(tab)

    def _open_raw(self, tab: _Tab, url: str, paths: list[str]) -> list[dict[str, Any]]:
        """停够页面间隔，打开 url，记下页面自己发的、路径在 paths 里的响应（原样）；停在登录页、验证页、弹验证照实抛。"""
        inner = self.inner
        inner._space_out()
        tab.new_page()
        try:
            responses = tab.page.capture(url, list(paths), OPEN_WAIT, SETTLE)
        finally:
            inner._opened_at = self._clock()
        self._check(tab)
        return [r for r in responses or [] if isinstance(r, dict)]

    def _open(self, tab: _Tab, url: str) -> list[tuple[str, Any]]:
        """打开作品页，记下页面自己发的 GraphQL 响应。"""
        return _bodies(self._open_raw(tab, url, [GRAPHQL]))

    def _open_profile(self, tab: _Tab, pid: str) -> tuple[list[tuple[str, Any]], list[Any]]:
        """打开博主主页：返回 (听到的 /rest/v/profile/* 响应＋网页内嵌 INIT_STATE 的 [(名字, JSON)], 这个博主自己的作品列表响应)。"""
        raw = self._open_raw(tab, PROFILE_URL + quote(pid, safe=""), PROFILE_PATHS)
        pairs = _bodies(raw, PROFILE_PATHS)
        try:
            state = tab.page.evaluate(INIT_STATE_JS)
        except Exception:  # noqa: BLE001 —— 读不到内嵌数据就只用接口响应
            state = None
        if isinstance(state, dict) and state:
            pairs.append((INIT_OP, state))
        return pairs, own_feeds(raw, pid)

    def _api_log(self, tab: _Tab) -> dict[str, Any]:
        """页面到现在调过几次本站接口、最后 30 次的路径（诊断用，读不到是 0 次）。"""
        try:
            got = tab.page.evaluate(ALL_APIS_JS)
        except Exception:  # noqa: BLE001 —— 只是诊断
            got = None
        if not isinstance(got, dict) or not isinstance(got.get("n"), int) or not isinstance(got.get("tail"), list):
            return {"n": 0, "tail": []}
        return {"n": got["n"], "tail": got["tail"]}

    def _apis(self, tab: _Tab, js: str = APIS_JS) -> list[Any]:
        try:
            got = tab.page.evaluate(js)
        except Exception:  # noqa: BLE001 —— 只是诊断
            return []
        return got if isinstance(got, list) else []

    @staticmethod
    def _photos(pairs: list[tuple[str, Any]], own: list[Any], pid: str) -> list[dict[str, Any]]:
        """这个博主的作品：他自己的作品列表响应里的全收；别的响应（含 INIT_STATE）只收作者是他的。按 id 去重、保持顺序。"""
        out = find_photos(own, pid) or find_photos(own)      # 作者编号对得上就照样筛；格式对不上（一条都不剩）才全收
        known = {v["object_id"] for v in out}
        out += [v for v in find_photos([b for _, b in pairs], pid) if v["object_id"] not in known]
        return out

    def _here(self, tab: _Tab) -> str:
        try:
            return str(tab.page.url() or "")
        except Exception:  # noqa: BLE001 —— 只是诊断
            return ""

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

    # ---- 读博主作品 ----

    def list_videos(self, pid: str, max_videos: int) -> tuple[list[dict[str, Any]], bool]:
        """博主 pid 主页上的作品（页面顺序，最多 max_videos 条）；第二个值是有没有翻到底（游标说 no_more）。
        第一屏读页面自己 POST 的 /rest/v/profile/feed（和内嵌 INIT_STATE）；不够就用真实滚轮让页面自己加载下一批，最多 MAX_SCAN_PAGES 屏。
        一个作品都没读到 → ChannelsError（带诊断）；登录页 → AuthExpired；验证页 RiskControl；弹验证 CaptchaError。"""
        pid = str(pid).strip()
        wanted = max(0, int(max_videos))
        with self.inner._browser() as tab:
            pairs, own = self._open_profile(tab, pid)
            bodies = [b for _, b in pairs]
            self._remember_name(pid, bodies)
            videos = self._photos(pairs, own, pid)
            if not videos and find_end(own) and any(_feeds(b) for b in own):
                self.inner._last_ok = self._clock()
                return [], True                              # 博主一个作品都没有：读到底了，不是读失败
            if not videos:
                raise ChannelsError(_with_diag(NO_VIDEOS_TEXT, diagnose(pairs, self._here(tab), apis=self._apis(tab))))
            end = find_end(own)
            pages = 1
            while not end and len(videos) < wanted and pages < MAX_SCAN_PAGES:
                self._sleep(self._rand(*WHEEL_GAP))
                try:
                    got = tab.page.wheel_capture(683, 600, WHEEL_DELTA, [PROFILE_FEED], MORE_WAIT, 1.5)
                finally:
                    self.inner._opened_at = self._clock()
                self._check(tab)
                pages += 1
                more = own_feeds(got, pid)
                known = {v["object_id"] for v in videos}
                fresh = [v for v in (find_photos(more, pid) or find_photos(more)) if v["object_id"] not in known]
                end = find_end(more)
                if not fresh:
                    break
                videos.extend(fresh)
            self.inner._last_ok = self._clock()
        return videos[:wanted], end

    def read_nickname(self, pid: str) -> str:
        """博主名字（打开主页读网页内嵌的 INIT_STATE 和页面自己取回的 /rest/v/profile/*）；读不到 ChannelsError（带诊断）。"""
        pid = str(pid).strip()
        with self.inner._browser() as tab:
            pairs, _own = self._open_profile(tab, pid)
            name = self._remember_name(pid, [b for _, b in pairs])
            if not name:
                raise ChannelsError(_with_diag(NO_NAME_TEXT, diagnose(pairs, self._here(tab), apis=self._apis(tab))))
            self.inner._last_ok = self._clock()
        return name

    # ---- 素材 ----

    def collect_material(self, object_id: str, want_audio: bool = False, work_dir: Any = None) -> dict[str, Any]:
        """素材：作品页上页面自己取回的热评（最多 HOT_TARGET 条，只留文字和点赞数）。第一期不下载视频、不抽画面。
        没读到评论 → ChannelsError（带诊断），执行者会改按文案写。"""
        with self.inner._browser() as tab:
            pairs = self._open(tab, PHOTO_URL + quote(str(object_id), safe=""))
            hot = find_comments([b for _, b in pairs])[:HOT_TARGET]
            if not hot:
                raise ChannelsError(_with_diag(NO_COMMENTS_TEXT, diagnose(pairs, self._here(tab))))
            self.inner._last_ok = self._clock()
        return {"kind": "video", "frames": [], "audio": b"", "audio_format": "", "duration": 0, "music": "",
                "comments": hot, "used": ["comments"], "note": f"快手热评 {len(hot)} 条（第一期不看画面）"}

    # ---- 发一级评论 ----

    @staticmethod
    def comment_text(content: Any) -> str:
        """换行换成空格、去掉首尾空白；空的、超过 MAX_CHARS 的 ChannelsError(NOT_SENT)（这时还没开页面）。"""
        text = str(content or "").replace("\r", " ").replace("\n", " ").strip()
        if not text:
            raise ChannelsError(EMPTY_TEXT, code=NOT_SENT)
        if len(text) > MAX_CHARS:
            raise ChannelsError(TOO_LONG_TEXT, code=NOT_SENT)
        return text

    def _wait_for(self, check: Callable[[], bool], wait: float = READY_WAIT) -> bool:
        end = self._clock() + wait
        while True:
            if check():
                return True
            if self._clock() >= end:
                return False
            self._sleep(POLL_STEP)

    def _mine(self, rows: list[dict[str, str]], text: str) -> bool:
        """评论区里有没有这个号的评论：作者是这个号（公开 id，发出过一条、回读认出来之后才知道），或内容和这条稿子一模一样
        （上次可能已经发出去了）。登录拿到的 uid 是创作者后台的数字 id，和评论里 3x 开头的公开 id 不是一套，不能拿来比。"""
        want = _norm(text)
        return any((self.public_id and r["author"] == self.public_id) or r["text"] == want for r in rows)

    def send_comment(self, object_id: str, content: str) -> dict[str, str]:
        """给作品发一条一级评论。返回 {"outcome": "sent" | "sent_unverified", "detail": 文字}。
        先复查：作品页第一页评论里已经有这个号的评论（或一模一样的字）→ AlreadyReplied（NOT_SENT）。再点评论框、输入、
        核对文字、等「发送」可点、点「发送」，记下页面自己发出的接口响应，再从按下算起第 12、22、35 秒回读。
        点了「发送」之后不自动重发：认不出结果是 NeedsManualCheck（结果未确认）；快手明确拒收是 ChannelsError；弹验证 CaptchaError。
        SEND_CONFIRMED 为假时不发，只记下评论框结构。"""
        object_id = str(object_id or "").strip()
        if not object_id:
            raise ChannelsError(NO_ID_TEXT, code=NOT_SENT)
        if not SEND_CONFIRMED:
            return self._probe_only(object_id)
        text = self.comment_text(content)
        url = PHOTO_URL + quote(object_id, safe="")
        with self.inner._browser(sending=True) as tab:
            pairs = self._open(tab, url)
            rows = comment_rows([b for _, b in pairs])
            if rows is None:
                raise ChannelsError(_with_diag(NO_LIST_TEXT, diagnose(pairs, self._here(tab))), code=NOT_SENT)
            if self._mine(rows, text):
                raise AlreadyReplied(ALREADY_MINE_TEXT, code=NOT_SENT)
            page = tab.page
            if (page.evaluate(BOX_COUNT_JS) != 1 or not self.inner._ready_to_click(tab, BOX_JS)
                    or not page.click(BOX_JS)):
                raise ChannelsError(NO_BOX_TEXT, code=NOT_SENT)
            page.insert_text(text)
            typed = page.evaluate(BOX_VALUE_JS)
            if not isinstance(typed, str) or _norm(typed) != _norm(text):
                raise ChannelsError(MISMATCH_TEXT, code=NOT_SENT)
            if not self._wait_for(lambda: page.evaluate(SEND_READY_JS) is True):
                raise ChannelsError(SEND_NOT_READY_TEXT, code=NOT_SENT)
            if not self.inner._ready_to_click(tab, SEND_JS):                     # 没被遮罩、问卷卡片挡住
                raise ChannelsError(SEND_NOT_READY_TEXT, code=NOT_SENT)
            before = self._api_log(tab)
            if (page.evaluate(BOX_COUNT_JS) != 1 or page.evaluate(SEND_READY_JS) is not True
                    or not self.inner._ready_to_click(tab, SEND_JS, wait=False)):  # 紧挨着按下之前，不再等
                raise ChannelsError(SEND_NOT_READY_TEXT, code=NOT_SENT)
            tab.pressed_send = True
            pressed = self._clock()
            got = page.click_capture(SEND_JS, PUBLISH_PATHS, PUBLISH_WAIT)
            if got is None:                                       # 元素没点到：确实没按下去
                tab.pressed_send = False
                raise ChannelsError(SEND_GONE_TEXT, code=NOT_SENT)
            self._stop_if_captcha(tab)
            after = self._api_log(tab)
            fresh = after["tail"][-(after["n"] - before["n"]):] if after["n"] > before["n"] else []
            got_rows = publish_rows(got)
            apis = [str(a) for a in fresh] + [op for op, _, _ in got_rows if op and op not in fresh]   # 只要路径和操作名
            _log.info("快手发评论：点发送后页面新调的接口 %s", "、".join(apis[:8]) or "无")
            cid, refused = published(got_rows, text)
            if refused == ABNORMAL and not cid:                    # 同 kuaishou.py：记风控、暂停，算可能已发出
                raise RiskControl(ABNORMAL_TEXT, code=ABNORMAL_RESULT)
            if refused and not cid:
                raise ChannelsError(REFUSED_TEXT % refused, code=-1)
            got = self._read_back(tab, url, cid, text, pressed, apis)
            got["note"] = SEND_NOTE + ("、".join(str(a) for a in apis[:8]) or "无")    # 执行者记事件：只有接口路径
            return got

    def _read_back(self, tab: _Tab, url: str, cid: str, text: str, pressed: float, apis: list[Any]) -> dict[str, str]:
        """从按下算起第 12、22、35 秒（READBACK_TIMES）各重新打开作品页看一次：有这条 commentId（认出了时）或这个号的这句话就是 sent。
        都没看到：认出过新评论是 sent_unverified；什么都没认出是 NeedsManualCheck（结果未确认，不重发）。
        回读时除了验证码的任何错误都当没看到。"""
        where = "；页面点发送后新调的接口：" + ("、".join(str(a) for a in apis[:8]) or "无")
        for at in READBACK_TIMES:
            wait = at - (self._clock() - pressed)
            if wait > 0:
                self._sleep(wait)
            try:
                rows = comment_rows([b for _, b in self._open(tab, url)]) or []
            except CaptchaError:
                raise
            except Exception:  # noqa: BLE001 —— 评论可能已经发出去了，回读出错不能当失败
                continue
            want = _norm(text)
            hit = next((r for r in rows if (cid and r["cid"] == cid) or r["text"] == want), None)
            if hit is not None:
                if hit["author"] and (cid and hit["cid"] == cid):
                    self.public_id = hit["author"]                     # 认出自己的评论：记下公开 id，以后复查用
                return {"outcome": "sent", "detail": ""}
        if cid:
            return {"outcome": "sent_unverified", "detail": UNVERIFIED_TEXT}
        raise NeedsManualCheck(_with_diag(NO_RESPONSE_TEXT, where[1:]))

    def _probe_only(self, object_id: str) -> dict[str, str]:
        """发送开关关着：打开作品页，只读地记下评论框附近的结构写进原因，抛 ChannelsError(NOT_SENT)。"""
        with self.inner._browser(sending=True) as tab:
            self._open(tab, PHOTO_URL + quote(object_id, safe=""))
            try:
                got = tab.page.evaluate(SEND_PROBE_JS)
            except Exception:  # noqa: BLE001 —— 只是记结构
                got = None
        raise ChannelsError(_with_diag(SEND_OFF_TEXT, _probe_text(got)), code=NOT_SENT)


def _probe_text(got: Any) -> str:
    """SEND_PROBE_JS 的结果 → 一句话（≤DIAG_MAX 字）。"""
    if not isinstance(got, dict):
        return "评论框结构没读出来"
    inputs = "、".join(str(x) for x in (got.get("inputs") or [])[:3]) or "无"
    buttons = "、".join(str(x) for x in (got.get("buttons") or [])[:3]) or "无"
    text = f"{'页面上有「登录」按钮' if got.get('login') else '没看到「登录」按钮'}；输入框：{inputs}；按钮：{buttons}"
    return text[:DIAG_MAX]
