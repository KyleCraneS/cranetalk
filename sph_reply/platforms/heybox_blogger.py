"""小黑盒评论博主客户端（第一阶段：只读＋诊断，发送开关关着）。设计 docs/superpowers/specs/2026-11-26-heybox-blogger-design.md。

HeyboxBloggerClient 包住现有的 HeyboxClient（登录、会话导入导出、_browser 页面管理、滑块判断都用它的），不改 heybox.py
里「回复自己作品评论」的老功能；浏览器 key 与老功能相同（heybox:<资料夹>），两边互相排队。

只读页面自己发出的接口响应（Page.capture／wheel_capture）：绝不 fetch、不自己拼签名、不改指纹、不做反检测；
页面上弹滑块、接口回 show_captcha 就停（RiskControl），不碰它、不重试。

 本机不登录只读核对：别人的主页上，名字来自 /bbs/app/profile/user/profile（带 userid），作品卡片来自
/bbs/app/profile/user/link/list_v2（list_type=article、offset、limit=30）；登录后自己主页读的是 /bbs/app/profile/events
（moments）。**登录后别人的主页走哪个、响应体长什么样本机看不到**，所以两个接口都听，按结构找作品（带 linkid 和标题的对象），
什么都没解析出来时把「页面发了哪些接口、顶层键」写进失败原因（≤200 字，不含内容），方便在服务器上核对。
评论框是帖子页底部的 div.link-reply.link-comment__reply（不展开时 collapse，里面只有编辑器和占位字，没有「发送」）。
发评论（send_comment）在 SEND_CONFIRMED 为假时不发：只读地记下这个评论框的状态写进「没发出」的原因，不点、不聚焦、不输入。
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

from ..client import AuthExpired, ChannelsError, RiskControl
from . import heybox as H
from .douyin import NOT_SENT, parse_time, to_count
from .heybox import HeyboxClient

_log = logging.getLogger("sph_reply.heybox_blogger")

PROFILE_URL = "https://www.xiaoheihe.cn/app/user/profile/"
PROFILE_INFO = "/bbs/app/profile/user/profile"           # 主页资料（名字、帖子数）
LIST_V2 = "/bbs/app/profile/user/link/list_v2"           # 别人主页上的作品列表（不登录时页面自己发的）
LIST_PATHS = [LIST_V2, H.EVENTS]                         # 作品列表可能走的接口（登录后自己主页是 events）
OPEN_PATHS = [H.RESTORE, PROFILE_INFO, LIST_V2, H.EVENTS]
SEND_CONFIRMED = False                 # 第一阶段：不真发；打开前要使用者在场、按服务器上记下的结构核对过
OPEN_WAIT = 10                         # 秒：打开主页最多等响应这么久（两个列表接口只会出现一个，所以总是等满）
SETTLE = 1.5                           # 秒：响应收完后再等这么久没有新请求才算页面取完
MORE_WAIT = 8                          # 秒：滚一下后最多等新一批作品
MAX_SCAN_PAGES = 3                     # 一次看主页最多滚几次（加上第一屏）
WHEEL_GAP = (3.0, 8.0)                 # 秒：两次滚动之间随机停多久
WHEEL_DELTA = 3000
HOT_TARGET = 10                        # 素材最多留几条热评
DIAG_MAX = 200                         # 诊断文字最长几个字
MAX_CHARS = H.MAX_REPLY_CHARS          # 评论最长字数（同回复：小黑盒的上限没查到，先用 300）

NO_VIDEOS_TEXT = "博主主页上没读到作品"
NO_NAME_TEXT = "博主主页上没读到名字"
NO_COMMENTS_TEXT = "帖子页上没读到评论"
NO_ID_TEXT = "作品没有编号，这次没发"
EMPTY_TEXT = "评论内容是空的，这次没发"
TOO_LONG_TEXT = f"评论超过 {MAX_CHARS} 字，这次没发"
GONE_TEXT = "没读到这篇帖子（可能已删除），这次没发"
SEND_OFF_TEXT = "小黑盒评论博主的发送还在核对（第一条真发要使用者在场），这次没发"
SEND_TODO_TEXT = "小黑盒评论博主的真发还没做，这次没发"

# 发送开关关着时的只读探查：不点、不聚焦、不输入，只读 DOM。
# 关卡（REPLY_GATE_JS）、评论框是不是展开了、有没有编辑器、占位字（最多 20 字，里面是「评论 (已有 N条评论)」，不含评论内容）、
# 滑块遮罩、页面上有没有「登录」按钮。
BOX_PROBE_JS = H._iife(
    f"const gate = {H.REPLY_GATE_JS};"
    " const g = document.querySelector('.link-reply.link-comment__reply') || document.querySelector('.link-reply');"
    " const e = g ? g.querySelector('.ProseMirror.hb-editor') : null;"
    " const ph = g ? g.querySelector('.link-reply__placeholder') : null;"
    " const login = [...document.querySelectorAll('button, a, div, span')]"
    " .some(x => vis(x) && (x.innerText || '').trim() === '登录');"
    f" return {{gate: gate, expanded: !!g && g.classList.contains('expand'), editor: !!e,"
    " placeholder: ph ? String(ph.innerText || '').trim().slice(0, 20) : '',"
    f" captcha: {H.CAPTCHA_JS}, login: login}};")


# ---------------------------------------------------------------- 解析

def blogger_id_of(url: Any) -> str | None:
    """博主主页网址 → 数字用户 id（https://www.xiaoheihe.cn/app/user/profile/<数字>，xiaoheihe.cn 不带 www 也收，可带参数）。
    帖子页、别的网站、非数字、0、超过 20 位的一律 None。"""
    if not isinstance(url, str):
        return None
    parts = urlsplit(url.strip())
    segments = [x for x in parts.path.split("/") if x]
    if (parts.scheme not in ("http", "https") or (parts.hostname or "") not in ("www.xiaoheihe.cn", "xiaoheihe.cn")
            or len(segments) != 4 or segments[:3] != ["app", "user", "profile"]
            or not re.fullmatch(r"[0-9]{1,20}", segments[3]) or int(segments[3]) == 0):
        return None
    return str(int(segments[3]))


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


def _id(value: Any) -> str:
    """数字 id 变成字符串（去掉前导 0）；没给、0、不是数字的是 ""。"""
    return str(int(H._uid(value))) if H._uid(value) else ""


def map_post(raw: dict[str, Any], pid: str) -> dict[str, Any] | None:
    """一个帖子对象（events 的 moment、list_v2 的一项）→ 评论博主认得的作品（同快手、B站）。
    不是这个博主发的（带作者而作者不是 pid：转发、别人的）、关了评论（hide_comment 是 1）、没有编号、没有标题也没有正文的返回 None。
    列表不带作者的照收。"""
    if not isinstance(raw, dict):
        return None
    link = _id(raw.get("linkid"))
    user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
    author = _id(raw.get("userid")) or _id(user.get("userid"))
    if not link or (author and author != pid) or to_count(raw.get("hide_comment")) == 1:
        return None
    title = H._text(raw.get("title")).strip() or H._text(raw.get("description")).strip()[:30]
    if not title:
        return None
    return {
        "object_id": link,
        "nonce_id": "",
        "description": title,
        "published_at": parse_time(raw.get("create_at")),
        "comment_count": to_count(raw.get("comment_num")),
        "like_count": to_count(raw.get("up")),
    }


def find_posts(bodies: list[Any], pid: str) -> list[dict[str, Any]]:
    """响应里的帖子（按出现顺序、按编号去重）：带 linkid 的对象。收不收都不再往它里面找（转发的原帖在里面）。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for body in bodies:
        stack = [body]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict) and "linkid" in cur:
                post = map_post(cur, pid)
                if post and post["object_id"] not in seen:
                    seen.add(post["object_id"])
                    out.append(post)
            elif isinstance(cur, dict):
                stack.extend(reversed(list(cur.values())))
            elif isinstance(cur, list):
                stack.extend(reversed(cur))
    return out


def find_name(bodies: list[Any], pid: str) -> str:
    """博主名字：带 userid（等于 pid）和 username 的对象（主页资料的 account_detail，或帖子里的 user）。读不到是空串。"""
    for body in bodies:
        for d in _walk(body):
            name = d.get("username")
            if isinstance(name, str) and name.strip() and _id(d.get("userid")) == pid:
                return name.strip()
    return ""


def zero_posts(bodies: list[Any]) -> bool:
    """平台明说这个博主没有帖子（主页资料的 post_link_num、或 events 的 user.post_article_count 是整数 0）。没给的不算。"""
    for body in bodies:
        for d in _walk(body):
            for key in ("post_link_num", "post_article_count"):
                value = d.get(key)
                if value is not None and not isinstance(value, bool) and to_count(value) == 0 and str(value).strip() in ("0", "00"):
                    return True
    return False


def hot_comments(floors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """tree 里每楼的一级评论（页面顺序＝热度顺序）→ 最多 HOT_TARGET 条 {content, like_count}；空的、文字一样的只留第一条。
    只留文字和点赞数（不留昵称、头像）。"""
    out, seen = [], set()
    for f in floors:
        rows = f.get("comment") if isinstance(f, dict) else None
        root = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
        text = H._text(root.get("text")).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append({"content": text, "like_count": to_count(root.get("up"))})
        if len(out) >= HOT_TARGET:
            break
    return out


def diagnose(pairs: list[tuple[str, Any]], url: str = "", budget: int = DIAG_MAX) -> str:
    """诊断：停在哪个页面（只留域名和路径，路径里的数字 id 换成 N，放最前面）、这次听到的接口响应（路径→status:顶层键前三个）。
    不含名字、标题、评论等任何内容。最长 budget 个字。"""
    parts = []
    for path, body in pairs[:8]:
        result = body.get("result") if isinstance(body, dict) else None
        keys = list(result)[:3] if isinstance(result, dict) else ["?"]
        status = body.get("status") if isinstance(body, dict) else "?"
        parts.append(f"{path.removeprefix('/bbs/app/')}→{status}:{','.join(str(k) for k in keys)}")
    where = urlsplit(url)
    head = f"页面 {where.hostname}{re.sub(r'[0-9]{3,}', 'N', where.path)}；" if url else ""
    return (head + f"接口 {len(pairs)} 个：" + ("；".join(parts) or "无"))[:max(0, budget)]


def _with_diag(prefix: str, diag: str) -> str:
    """前缀＋（诊断），合计不超过 DIAG_MAX（存库时还会截到 200，所以按前缀扣掉预算）。"""
    return f"{prefix}（{diag[:max(0, DIAG_MAX - len(prefix) - 2)]}）"


def _probe_text(got: Any) -> str:
    """BOX_PROBE_JS 的结果 → 一句话（≤DIAG_MAX 字）。"""
    if not isinstance(got, dict):
        return "评论框结构没读出来"
    gate = got.get("gate")
    label = H.GATE_LABELS.get(gate, H.GATE_UNKNOWN_LABEL) if isinstance(gate, str) else H.GATE_UNKNOWN_LABEL
    state = "没找到评论框" if gate == "none" else ("已展开" if got.get("expanded") else "折叠")
    holder = H._text(got.get("placeholder")).strip()[:20]
    text = (f"关卡：{label}；评论框：{state}；编辑器：{'有' if got.get('editor') else '无'}；占位：「{holder}」；"
            f"{'页面上有「登录」按钮' if got.get('login') else '没看到「登录」按钮'}")
    return text[:DIAG_MAX]


class HeyboxBloggerClient:
    """评论博主的小黑盒客户端。对外：list_videos、read_nickname、collect_material、send_comment、check_login。"""

    platform = "heybox"

    def __init__(self, inner: HeyboxClient, *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 rand: Callable[[float, float], float] = random.uniform) -> None:
        self.inner = inner
        self._sleep = sleep
        self._clock = clock
        self._rand = rand
        self.nicknames: dict[str, str] = {}
        self.on_nickname: Callable[[str, str], None] | None = None

    # ---- 会话（转给 inner） ----

    def import_session(self, state: dict[str, Any]) -> None:
        self.inner.import_session(state)

    def export_session(self) -> dict[str, Any]:
        return self.inner.export_session()

    def release_browser(self) -> None:
        self.inner.release_browser()

    def check_login(self) -> None:
        """登录还有效没有（打开首页读 restore_login）：失效 AuthExpired；平台要验证不算失效。"""
        self.inner.check_login()

    # ---- 人工过滑块 ----

    @contextmanager
    def human_page(self) -> Iterator[Any]:
        """人工过验证：这个号的浏览器页面。网页只拿它截图、看验证、转发使用者自己的鼠标，程序自己不点。"""
        with self.inner._browser() as tab:
            yield tab.page

    @staticmethod
    def captcha_visible(page: Any) -> bool:
        """滑块还在不在：页面上有看得见的滑块遮罩（只读）。"""
        return page.evaluate(H.CAPTCHA_JS) is True

    # ---- 页面 ----

    @staticmethod
    def _pairs(responses: Any) -> list[tuple[str, Any]]:
        """capture 的响应 → [(接口路径, 解析好的 JSON)]（去掉 restore_login、不是 JSON 的）。
        status 是 login／relogin → AuthExpired；show_captcha → RiskControl（要滑块：停下，不报成「没读到」）。
        别的不是 ok 的照留（只当诊断，找作品时不看）。"""
        out: list[tuple[str, Any]] = []
        for r in responses or []:
            if not isinstance(r, dict):
                continue
            path = H._path_of(str(r.get("url") or ""))
            if path == H.RESTORE:
                continue
            try:
                body = json.loads(str(r.get("text") or ""))
            except ValueError:
                continue
            if not isinstance(body, dict):
                continue
            status = body.get("status")
            if status in H.LOGIN_STATUSES:
                raise AuthExpired(H.LOGIN_LOST)
            if status in H.CAPTCHA_STATUSES:
                raise RiskControl(H.CAPTCHA_TEXT, code=-1)
            out.append((path, body))
        return out

    @staticmethod
    def _ok_bodies(pairs: list[tuple[str, Any]]) -> list[Any]:
        return [b for _, b in pairs if isinstance(b, dict) and b.get("status") == "ok"]

    def _open_profile(self, tab: Any, pid: str) -> list[tuple[str, Any]]:
        """打开博主主页，记下页面自己发的资料和作品列表响应。登录失效 AuthExpired；页面上有验证框或接口要滑块 RiskControl。"""
        inner = self.inner
        inner._space_out()
        try:
            responses = tab.page.capture(PROFILE_URL + quote(pid, safe=""), list(OPEN_PATHS), OPEN_WAIT, SETTLE)
        finally:
            inner._opened_at = self._clock()
        inner._check_restore(responses)
        inner._check_risk(tab)
        return self._pairs(responses)

    @staticmethod
    def _here(tab: Any) -> str:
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
        """博主 pid 主页上的作品（页面顺序，最多 max_videos 条）；第二个值是有没有翻到底（滚了没有新作品，或平台说没有帖子）。
        第一屏读页面自己取的资料和作品列表；不够就用真实滚轮让页面自己加载下一批，最多 MAX_SCAN_PAGES 屏。
        一个作品都没读到 → ChannelsError（带诊断）；登录失效 AuthExpired；要滑块 RiskControl。"""
        pid = str(pid).strip()
        wanted = max(0, int(max_videos))
        inner = self.inner
        with inner._browser() as tab:
            pairs = self._open_profile(tab, pid)
            bodies = self._ok_bodies(pairs)
            self._remember_name(pid, bodies)
            videos = find_posts(bodies, pid)
            if not videos:
                if zero_posts(bodies):
                    inner._last_ok = self._clock()
                    return [], True                          # 博主一个帖子都没有：读到底了，不是读失败
                inner._raise_if_captcha(tab)                 # 滑块常比响应晚画出来
                raise ChannelsError(_with_diag(NO_VIDEOS_TEXT, diagnose(pairs, self._here(tab))))
            end = False
            pages = 1
            while len(videos) < wanted and pages < MAX_SCAN_PAGES:
                self._sleep(self._rand(*WHEEL_GAP))
                try:
                    got = tab.page.wheel_capture(683, 600, WHEEL_DELTA, list(LIST_PATHS), MORE_WAIT, 1.5)
                finally:
                    inner._opened_at = self._clock()
                inner._check_risk(tab)
                pages += 1
                known = {v["object_id"] for v in videos}
                fresh = [v for v in find_posts(self._ok_bodies(self._pairs(got)), pid) if v["object_id"] not in known]
                if not fresh:
                    end = True
                    break
                videos.extend(fresh)
            inner._last_ok = self._clock()
        return videos[:wanted], end

    def read_nickname(self, pid: str) -> str:
        """博主名字（打开主页读页面自己取的 user/profile）；读不到 ChannelsError（带诊断）。"""
        pid = str(pid).strip()
        with self.inner._browser() as tab:
            pairs = self._open_profile(tab, pid)
            name = self._remember_name(pid, self._ok_bodies(pairs))
            if not name:
                self.inner._raise_if_captcha(tab)
                raise ChannelsError(_with_diag(NO_NAME_TEXT, diagnose(pairs, self._here(tab))))
            self.inner._last_ok = self._clock()
        return name

    # ---- 素材 ----

    def collect_material(self, object_id: str, want_audio: bool = False, work_dir: Any = None) -> dict[str, Any]:
        """素材：帖子页上页面自己取回的第一页评论（按热度排），最多 HOT_TARGET 条，只留文字和点赞数。第一期不看图片、视频。
        没读到评论 → ChannelsError（带诊断），执行者会改按文案写。"""
        with self.inner._browser() as tab:
            floors, result = self.inner._read_tree(tab, str(object_id).strip())
            hot = hot_comments(floors)
            if not hot:
                raise ChannelsError(_with_diag(NO_COMMENTS_TEXT, diagnose([(H.TREE, {"status": "ok", "result": result})],
                                                                          self._here(tab))))
            self.inner._last_ok = self._clock()
        return {"kind": "video", "frames": [], "audio": b"", "audio_format": "", "duration": 0, "music": "",
                "comments": hot, "used": ["comments"], "note": f"小黑盒热评 {len(hot)} 条（第一期不看画面）"}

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

    def send_comment(self, object_id: str, content: str) -> dict[str, str]:
        """给帖子发一条一级评论。第一阶段 SEND_CONFIRMED 为假：不点、不聚焦、不输入，只读地记下评论框状态写进原因，
        抛 ChannelsError(NOT_SENT)；页面上有滑块遮罩抛 RiskControl（停下，不重试）。真发是第二阶段（见设计）。"""
        object_id = str(object_id or "").strip()
        if not object_id:
            raise ChannelsError(NO_ID_TEXT, code=NOT_SENT)
        self.comment_text(content)
        if not SEND_CONFIRMED:
            return self._probe_only(object_id)
        raise ChannelsError(SEND_TODO_TEXT, code=NOT_SENT)

    def _probe_only(self, object_id: str) -> dict[str, str]:
        """发送开关关着：打开帖子页，只读地记下评论框状态，抛 ChannelsError(NOT_SENT)。"""
        with self.inner._browser(sending=True) as tab:
            try:
                bodies = self.inner._open(tab, H.link_url(object_id), H.TREE)
            except (AuthExpired, RiskControl):
                raise
            except ChannelsError as e:
                raise ChannelsError(str(e), code=NOT_SENT) from e
            if not bodies:
                raise ChannelsError(GONE_TEXT, code=NOT_SENT)
            try:
                got = tab.page.evaluate(BOX_PROBE_JS)
            except Exception:  # noqa: BLE001 —— 只是记结构
                got = None
        text = _with_diag(SEND_OFF_TEXT, _probe_text(got))
        if isinstance(got, dict) and got.get("captcha") is True:
            raise RiskControl(f"{H.CAPTCHA_TEXT}（{_probe_text(got)}）"[:DIAG_MAX + len(H.CAPTCHA_TEXT)], code=-1)
        raise ChannelsError(text, code=NOT_SENT)
