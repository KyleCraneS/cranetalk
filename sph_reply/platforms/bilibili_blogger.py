"""B站评论博主客户端：读指定博主的投稿视频（后面的任务再加发一级评论、未登录核对）。

BilibiliBloggerClient 包住现有的 BilibiliClient（登录、会话导入导出、_browser 页面管理、风控判断），
不改 bilibili.py 里「回复自己作品评论」的老功能；浏览器 key 与老功能相同，所以两边互相排队、不会同时开两个页面。

读投稿只读页面自己发出的请求（Page.capture / click_capture）：
- 绝不 fetch、不自己拼 Wbi 签名（w_rid、wts）、不拼 dm_img_*，不改指纹、不做任何反检测；
- 唯一的 evaluate 是只读的「看有没有极验滑块」；遇到极验只停下（CaptchaError），不碰它、不重试。

CaptchaError 是各平台共用的（platforms/human_check.py）。
"""
from __future__ import annotations

import math
import random
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator
from urllib.parse import urlencode, urlsplit

from ..client import AlreadyReplied, ChannelsError, NeedsManualCheck, RiskControl
from .bilibili import (API, GONE_CODES, NO_ANSWER_TEXT, PAGE_SIZE, REPLY_LIST, RISK_HTTP, RISK_TEXT, VIDEO_URL, BilibiliClient,
                       _ApiError, _dict, _parse, _Tab, add_js, map_comment, reply_count_of, reply_text)
from .douyin import NOT_SENT, parse_time, to_count
from .human_check import CaptchaError, evidence_of, hits_text

ARC_SEARCH = "/x/space/wbi/arc/search"
REPLY_DETAIL = "/x/v2/reply/detail"
ACC_INFO = "/x/space/wbi/acc/info"             # 博主空间页自己会取的用户资料（名字在 data.name）
NO_NAME_TEXT = "没读到博主的名字"
SPACE_VIDEO_URL = "https://space.bilibili.com/{mid}/video"
HOME_URL = "https://www.bilibili.com/"
CAPTCHA_TEXT = "B站弹了极验滑块，需要人工处理"
CHECK_KEY = "bilibili-check"          # 未登录核对用的浏览器：池 key 和资料夹名相同，资料夹是空的、不带任何 cookie
DEFAULT_READBACK_TIMES = (5, 15, 25)  # 发出后第几秒各核对一次（秒，从发出算起）
MAX_READBACK_TIMES = 10
SEEN_TEXT = "别人看得见"
HIDDEN_TEXT = "B站回了成功，但没登录的人看不到这条，可能被审核或设成仅自己可见，请用手机抽查"
UNCHECKED_TEXT = "没能核对别人看不看得见"
MINE_TEXT = "这个号已经在这个视频下评论过了，这次没发"
READ_FAIL_TEXT = "没读到这个视频的评论，评论没有发出"

DEFAULT_PAGE_GAP_MIN = 3.0            # 翻页之间的随机间隔下限（秒）
DEFAULT_PAGE_GAP_MAX = 8.0
DEFAULT_MAX_SCAN_PAGES = 10           # 一次最多读几页

# 投稿页分页的「下一页」按钮（找不到返回 null，click_capture 就什么都不点）。
# 待探查确认：B站空间投稿页的分页控件选择器还没在真页面上核对过。
NEXT_PAGE_JS = """(() => {
  const btns = [...document.querySelectorAll('.vui_pagenation--btns button, .vui_pagenation button, .be-pager-next')];
  return btns.find(b => ((b.textContent || '').trim() === '下一页' || b.classList.contains('be-pager-next'))
                        && !b.disabled && !b.classList.contains('be-pager-disabled')) || null;
})()"""

# 极验：只认网址带 captcha／geetest，或页面上有「看得见」的极验元素／iframe。
# 不看页面文字：评论、标题里可能出现「安全验证」「验证码」等字，会误停。
CAPTCHA_JS = """(() => {
  const url = location.href.toLowerCase();
  const seen = e => { const r = e.getBoundingClientRect(); return e.offsetParent !== null && r.width > 0 && r.height > 0; };
  const el = [...document.querySelectorAll('[class*="geetest"], [id*="geetest"], #captcha_container, iframe[src*="geetest"]')].some(seen);
  return {url_hit: /captcha|geetest/.test(url), el_hit: el};
})()"""


def map_vlist(raw: Any) -> dict[str, Any] | None:
    """博主投稿列表的一行（data.list.vlist[i]）→ 评论博主认得的视频。缺 aid 或 bvid 返回 None。
    B站投稿列表没有点赞数，like_count 恒为 0。"""
    raw = _dict(raw)
    aid = str(raw.get("aid") or "")
    bvid = str(raw.get("bvid") or "")
    if not aid or aid == "0" or not bvid:
        return None
    return {
        "object_id": aid,
        "nonce_id": bvid,
        "description": str(raw.get("title") or ""),
        "published_at": parse_time(raw.get("created")),
        "comment_count": to_count(raw.get("comment")),
        "like_count": 0,
    }


def _number(value: Any, default: float, low: float) -> float:
    """tuning 里的数字：不是数（含 bool）、不是有限值、小于下限一律用默认值。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < low:
        return default
    return value


class BilibiliBloggerClient:
    """评论博主的 B站客户端。对外：list_videos（本任务）；后面加 send_comment、check_public。"""

    platform = "bilibili"

    def __init__(self, inner: BilibiliClient, *, tuning: Callable[[], dict] | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 rand: Callable[[float, float], float] = random.uniform) -> None:
        self.nicknames: dict[str, str] = {}
        self.on_nickname: Any = None
        self.inner = inner
        self._tuning = tuning
        self._sleep = sleep
        self._clock = clock
        self._rand = rand

    # ---- 会话（转给 inner） ----

    def _remember_name(self, mid: str, name: Any) -> str:
        """空白压成一个空格、最多 100 字；空的不记。记进 self.nicknames 并通知 on_nickname。返回记下的名字或空串。"""
        clean = " ".join(str(name or "").split())[:100]
        if not clean:
            return ""
        self.nicknames[str(mid)] = clean
        if callable(self.on_nickname):
            try:
                self.on_nickname(str(mid), clean)
            except Exception:  # noqa: BLE001 —— 写名字失败不能影响读视频
                pass
        return clean

    def read_nickname(self, mid: str) -> str:
        """博主的名字：打开博主空间页，读页面自己取回的 acc/info（mid 要对得上）。
        读不到、对不上都是 ChannelsError。只读页面自己的请求，不 fetch。"""
        with self.inner._browser() as tab:
            bodies = self.inner._open(tab, SPACE_VIDEO_URL.format(mid=mid), ACC_INFO)
            self._stop_if_captcha(tab)
            for body in bodies:
                data = _dict(body.get("data"))
                if str(data.get("mid") or "") == str(mid):
                    name = self._remember_name(mid, data.get("name"))
                    if name:
                        return name
            self.inner._last_ok = self._clock()
        raise ChannelsError(NO_NAME_TEXT)

    def import_session(self, state: dict[str, Any]) -> None:
        self.inner.import_session(state)

    def export_session(self) -> dict[str, Any]:
        return self.inner.export_session()

    def release_browser(self) -> None:
        self.inner.release_browser()

    def check_login(self) -> None:
        """重新检查登录是否有效：失效 AuthExpired；页面弹了极验 CaptchaError（只停下）；其他错误是 ChannelsError。"""
        inner = self.inner
        with inner._browser() as tab:
            inner._space_out()
            try:
                tab.page.goto(HOME_URL)
            finally:
                inner._opened_at = self._clock()
            inner._check_page(tab)
            self._stop_if_captcha(tab)
            try:
                inner._read_identity(tab)
            except RiskControl:
                pass                                    # 平台要验证说明号还登着，不当作失效（同老功能 check_login）
            inner._last_ok = self._clock()

    # ---- 可调参数：每次用时现读，缺键、坏值、回调出错都用默认值 ----

    def _tune(self) -> dict[str, Any]:
        if self._tuning is None:
            return {}
        try:
            got = self._tuning()
        except Exception:  # noqa: BLE001 —— 读不到设置就用默认值，不能让读投稿因此失败
            return {}
        return got if isinstance(got, dict) else {}

    def _page_gap(self, tune: dict[str, Any]) -> tuple[float, float]:
        low = _number(tune.get("page_gap_min"), DEFAULT_PAGE_GAP_MIN, 0)
        high = _number(tune.get("page_gap_max"), DEFAULT_PAGE_GAP_MAX, 0)
        return low, max(low, high)

    # ---- 人工过验证 ----

    @contextmanager
    def human_page(self) -> Iterator[Any]:
        """人工过验证：这个号的浏览器页面（拿不到同 _browser 的报错）。网页只拿它截图、看验证、转发使用者自己的鼠标，
        程序自己不点。"""
        with self.inner._browser(stay=True) as tab:          # 不跳个人中心：留在弹验证的那一页
            yield tab.page

    @staticmethod
    def captcha_visible(page: Any) -> bool:
        """页面上极验还在不在（同 _stop_if_captcha 的判断，只读）。"""
        got = page.evaluate(CAPTCHA_JS) or {}
        return isinstance(got, dict) and bool(got.get("url_hit") or got.get("el_hit"))

    # ---- 读博主投稿 ----

    @staticmethod
    def _stop_if_captcha(tab: _Tab) -> None:
        """页面有极验 → CaptchaError（只读，不碰它）。"""
        got = tab.page.evaluate(CAPTCHA_JS) or {}
        if isinstance(got, dict) and (got.get("url_hit") or got.get("el_hit")):
            raise CaptchaError(evidence=evidence_of(tab.page, hits_text({**got, "text_hit": False})))

    @staticmethod
    def _bodies(responses: Any) -> list[dict[str, Any]]:
        """capture／click_capture 的响应 → 解析好的 JSON（只留 arc/search 的）。HTTP 412 → RiskControl，code -352 等也是。"""
        rows = [r for r in responses or [] if isinstance(r, dict)]
        for r in rows:
            if r.get("status") == RISK_HTTP:
                raise RiskControl(RISK_TEXT, code=RISK_HTTP)
        return [_parse(r.get("status"), r.get("text")) for r in rows
                if urlsplit(str(r.get("url") or "")).path == ARC_SEARCH]

    def list_videos(self, mid: str, max_videos: int) -> tuple[list[dict[str, Any]], bool]:
        """博主 mid 的投稿视频，新的在前，最多 max_videos 条；第二个值是有没有翻到底（读到的数量覆盖了 page.count）。
        第一页读页面自己发的 arc/search；后面点页面上的「下一页」读。什么都没抓到返回 ([], False)（不能说读到底了）。
        HTTP 412、-352 等 → RiskControl；被带去登录页 → AuthExpired；极验 → CaptchaError；浏览器忙 → BrowserBusyError。"""
        tune = self._tune()
        max_pages = int(_number(tune.get("max_scan_pages"), DEFAULT_MAX_SCAN_PAGES, 1))
        gap_low, gap_high = self._page_gap(tune)
        wanted = max(0, int(max_videos))
        videos: list[dict[str, Any]] = []
        seen: set[str] = set()
        count: int | None = None
        got_any = False

        def take(bodies: list[dict[str, Any]]) -> int:
            """记下一页的投稿，返回这页有几条投稿。"""
            nonlocal count, got_any
            if not bodies:
                return -1
            got_any = True
            data = _dict(bodies[-1].get("data"))
            total = _dict(data.get("page")).get("count")
            if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
                count = total
            rows = [r for r in _dict(data.get("list")).get("vlist") or [] if isinstance(r, dict)]
            for r in rows:
                if mid not in self.nicknames and str(r.get("mid") or "") == str(mid):
                    self._remember_name(mid, r.get("author"))        # 投稿行自带作者名：mid 对得上才记
                video = map_vlist(r)
                if video and video["object_id"] not in seen:
                    seen.add(video["object_id"])
                    videos.append(video)
            return len(rows)

        with self.inner._browser() as tab:
            bodies = self.inner._open(tab, SPACE_VIDEO_URL.format(mid=mid), ARC_SEARCH)
            self._stop_if_captcha(tab)
            take(bodies)
            pages = 1
            while got_any and pages < max_pages and len(videos) < wanted:
                if count is not None and len(videos) >= count:
                    break
                self._sleep(self._rand(gap_low, gap_high))
                try:
                    responses = tab.page.click_capture(NEXT_PAGE_JS, [ARC_SEARCH])
                finally:
                    self.inner._opened_at = self._clock()
                if responses is None:                       # 页面上没有「下一页」可点
                    break
                self.inner._check_page(tab)
                self._stop_if_captcha(tab)
                pages += 1
                rows_on_page = take(self._bodies(responses))
                if rows_on_page <= 0:                       # 点了没有新响应，或翻过头了
                    if rows_on_page == 0:
                        count = len(videos)                 # 空页：已经没有更多
                    break
            self.inner._last_ok = self._clock()
        videos = videos[:wanted]
        reached_end = got_any and count is not None and len(videos) >= count
        return videos, reached_end

    # ---- 未登录核对 ----

    @staticmethod
    def _video_url(aid: str, bvid: str) -> str:
        return VIDEO_URL + (bvid if bvid else f"av{aid}")

    @staticmethod
    def _detail_query(aid: str, rpid: str) -> str:
        """按评论编号直接查这一条（旧版接口，不要签名）。没登录时评论列表只给前几条，翻列表找不到，按编号查才准
        （探查：没登录读时间序列表 0～3 条；detail 按 rpid 能查到，root 里是这条评论）。"""
        return API + REPLY_DETAIL + "?" + urlencode({"type": 1, "oid": aid, "root": rpid})

    def check_public(self, aid: str, bvid: str, rpid: str) -> bool | None:
        """用空资料夹、不带 cookie、不登录的浏览器（池 key bilibili-check）打开视频页，按评论编号直接查这一条：
        查得到且就是它 True；B站说这条不存在（12022 等）False；读不了（-352、412、极验、浏览器忙、看不懂、任何异常）返回 None。
        永不抛错；只读，不发任何 POST，不用 add_js。"""
        try:
            pool = self.inner.pool
            if pool is None:
                return None
            url = self._video_url(str(aid), str(bvid or ""))
            with pool.page(CHECK_KEY, pool.profile_root / CHECK_KEY, cookies=None) as page:
                if not str(page.url() or "").startswith(url):      # 已经停在这个视频页就不再打开
                    page.goto(url)
                self._stop_if_captcha(_Tab(page))
                got = page.fetch(self._detail_query(str(aid), str(rpid)))
                got = got if isinstance(got, dict) else {}
                try:
                    body = _parse(got.get("status"), got.get("text"))
                except _ApiError as e:
                    return False if e.bili_code in GONE_CODES else None
                root = _dict(_dict(body.get("data")).get("root"))
                if not root:
                    return None
                return str(root.get("rpid_str") or root.get("rpid") or "") == str(rpid)
        except Exception:  # noqa: BLE001 —— 核对不了就是 None，绝不影响已发出评论的结果
            return None

    def _readback_times(self, tune: dict[str, Any]) -> list[float]:
        """tuning 的 readback_times：数字列表（秒，小的在前）；不是列表、空、含坏值就用默认 [5, 15, 25]。"""
        got = tune.get("readback_times")
        if isinstance(got, (list, tuple)) and got:
            times = [_number(t, -1, 0) for t in got[:MAX_READBACK_TIMES]]
            if all(t >= 0 for t in times):
                return sorted(times)
        return [float(t) for t in DEFAULT_READBACK_TIMES]

    def _verify_public(self, aid: str, bvid: str, rpid: str, tune: dict[str, Any]) -> dict[str, str]:
        """发出之后的核对：按 readback_times 逐次看，看到就算 sent；全都没看到才写「被审核或仅自己可见」；
        只要有一次没能读，就写「没能核对」。这一步任何意外都不能让已发出的评论变成失败。"""
        if tune.get("check_public") is False:
            return {"outcome": "sent_unverified", "detail": UNCHECKED_TEXT}
        seen: list[bool | None] = []
        try:
            elapsed = 0.0
            for at in self._readback_times(tune):
                if at > elapsed:
                    self._sleep(at - elapsed)
                    elapsed = at
                found = self.check_public(aid, bvid, rpid)
                if found is True:
                    return {"outcome": "sent", "detail": SEEN_TEXT}
                seen.append(found)
        except Exception:  # noqa: BLE001
            seen.append(None)
        if seen and all(x is False for x in seen):
            return {"outcome": "sent_unverified", "detail": HIDDEN_TEXT}
        return {"outcome": "sent_unverified", "detail": UNCHECKED_TEXT}

    # ---- 发一级评论 ----

    def _already_mine(self, tab: _Tab, aid: str) -> bool:
        """最新几页（最多 inner.comment_pages 页，短页或读到总数就停）一级评论里有没有自己的（评论人 mid 等于登录号的 mid）。读不了 → 没发出（NOT_SENT）；风控、登录失效照原样抛。"""
        uid = str(self.inner._uid)
        seen = 0
        for pn in range(1, max(1, int(self.inner.comment_pages)) + 1):
            try:
                body = self.inner._api_get(tab, REPLY_LIST, {"type": 1, "oid": aid, "sort": 0, "nohot": 1,
                                                             "ps": PAGE_SIZE, "pn": pn})
            except _ApiError as e:
                raise ChannelsError(f"{READ_FAIL_TEXT}（{e}）", code=NOT_SENT) from e
            data = _dict(body.get("data"))
            rows = [r for r in data.get("replies") or [] if isinstance(r, dict)]
            if uid and any(map_comment(r, uid)["username"] == uid for r in rows):
                return True
            seen += len(rows)
            total = reply_count_of(_dict(data.get("page")).get("count"))
            if len(rows) < PAGE_SIZE or (total is not None and seen >= total):
                break
        return False

    def send_comment(self, aid: str, text: str, bvid: str = "") -> dict[str, str]:
        """给视频 aid 发一条一级评论（type=1、oid=aid、root=0、parent=0），返回 {"outcome": "sent" | "sent_unverified", "detail"}。

        执行发评论的 JS 之前出错、或 B站明确拒收：ChannelsError(code=NOT_SENT)（没发出；风控 RiskControl、
        极验 CaptchaError、登录失效或错号 AuthExpired 照原样抛）；这个号已经评论过 AlreadyReplied；
        执行之后出错或没回应：NeedsManualCheck，**绝不重发**。发出后用未登录浏览器核对（见 _verify_public）。"""
        aid = str(aid or "").strip()
        body = reply_text(text)                                     # 空、超长在打开页面之前拒绝
        if not aid or aid == "0":
            raise ChannelsError("视频没有编号，这次没发", code=NOT_SENT)
        tune = self._tune()
        inner = self.inner
        with inner._browser(sending=True) as tab:
            inner._space_out()
            try:
                tab.page.goto(self._video_url(aid, str(bvid or "")))   # 让页面停在 www.bilibili.com 下
            finally:
                inner._opened_at = self._clock()
            inner._check_page(tab)
            self._stop_if_captcha(tab)
            try:
                inner._read_identity(tab)                           # 登录失效、号不对都在这里停（不发）
            except _ApiError as e:
                raise ChannelsError(f"{e}；评论没有发出", code=NOT_SENT) from e
            if self._already_mine(tab, aid):
                raise AlreadyReplied(MINE_TEXT, code=NOT_SENT)
            tab.pressed_send = True                                 # 从这里起出任何错都不知道发出去没有；不重试
            try:
                got = tab.page.evaluate(add_js(1, aid, "0", "0", body), await_promise=True)
                rpid = inner._judge_add(got)
            except ChannelsError as e:
                if type(e) is ChannelsError and e.code != NOT_SENT:    # B站明确拒收（带 B站错误码）：没发出
                    raise ChannelsError(str(e), code=NOT_SENT) from e
                raise                                               # 风控、登录失效、NeedsManualCheck 原样抛
            except Exception as e:  # noqa: BLE001 —— 发出之后漏出来的任何意外：请人去看，绝不重发
                raise NeedsManualCheck(NO_ANSWER_TEXT) from e
        return self._verify_public(aid, str(bvid or ""), rpid, tune)

