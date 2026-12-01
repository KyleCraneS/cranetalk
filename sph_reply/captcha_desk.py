"""在网页里人工过滑块：把服务器浏览器的画面给执行者的主人看，把**使用者自己**在画面上拖的轨迹原样转给浏览器。

底线：程序自己从不拖、不点、不识别验证图；只截图、看验证还在不在、转发使用者的鼠标动作。
无状态：每个请求自己拿一下这个号的浏览器（客户端的 human_page），做完就放；执行者暂停期间不会和它抢。
客户端要有 human_page（上下文管理器，交出浏览器 Page）和 captcha_visible(page) -> bool。
"""
from __future__ import annotations

import base64
import math
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from .client import BrowserBusyError, ChannelsError

POINTS_MAX = 400            # 一次拖动最多几个点
SPAN_MAX_MS = 15_000        # 一次拖动最长多少毫秒
DRAG_GAP = 1.0              # 同一台执行者两次拖动至少隔几秒
AFTER_DRAG = 1.5            # 拖完等几秒再截图（页面要时间判定）
JPEG_QUALITY = 60
REOPEN_WAIT = 10            # 重开记下的网址最多等几秒

NOT_PAUSED = "这台执行者现在没有被验证拦住，不用处理"
NO_BROWSER = "这台执行者的浏览器现在用不了（账号要重新扫码，或平台没开浏览器）"
BUSY = "浏览器正被别的任务用，过一会儿再试"
BAD_POINTS = "拖动的轨迹不对（点太多、太长或超出画面），请重新拖一次"
TOO_FAST = "拖得太快了，请隔一秒再拖"
STILL_THERE = "验证还在，请先在画面上过了验证再点「完成」"
REOPENED = "服务器浏览器刚重新打开了弹验证的页面，请看一眼新画面再操作"


class DeskError(Exception):
    """做不了：status 是 HTTP 状态码，消息直接给使用者看。"""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


def _blank(url: str) -> bool:
    u = (url or "").strip().lower()
    return not u or u.startswith("about:") or u.startswith("chrome://") or u.startswith("chrome-error:")


def _where(url: str) -> str:
    u = urlsplit(url or "")
    return f"{u.hostname or ''}{u.path}".rstrip("/").lower()


def check_points(points: Any) -> list[dict[str, float]]:
    """网页送来的轨迹 → [{x, y, t}]（数字、有限、t 不减、总长不超过 SPAN_MAX_MS、最多 POINTS_MAX 个）。不对就 DeskError(400)。
    坐标是否在画面里要等拿到画面宽高再看（in_bounds）。"""
    if not isinstance(points, list) or not 1 <= len(points) <= POINTS_MAX:
        raise DeskError(BAD_POINTS, 400)
    out: list[dict[str, float]] = []
    last = None
    for p in points:
        if not isinstance(p, dict):
            raise DeskError(BAD_POINTS, 400)
        vals = []
        for k in ("x", "y", "t"):
            v = p.get(k, 0 if k == "t" else None)
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise DeskError(BAD_POINTS, 400)
            try:
                fv = float(v)
            except (OverflowError, ValueError):
                raise DeskError(BAD_POINTS, 400) from None
            if not math.isfinite(fv):
                raise DeskError(BAD_POINTS, 400)
            vals.append(fv)
        x, y, t = vals
        if last is not None and t < last:
            raise DeskError(BAD_POINTS, 400)
        last = t
        out.append({"x": x, "y": y, "t": t})
    if out[-1]["t"] - out[0]["t"] > SPAN_MAX_MS:
        raise DeskError(BAD_POINTS, 400)
    return out


def in_bounds(points: list[dict[str, float]], width: int, height: int) -> bool:
    return width > 0 and height > 0 and all(0 <= p["x"] <= width and 0 <= p["y"] <= height for p in points)


class CaptchaDesk:
    def __init__(self, service: Any, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.service = service
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._last_drag: dict[int, float] = {}
        self._seen: dict[int, Any] = {}         # 执行者 id → 已经来看过的那次弹验证（captcha_proof 的 at）

    # ---- 对外：网页三个接口 ----

    def live(self, helper: dict[str, Any], client: Any) -> dict[str, Any]:
        """当前画面（JPEG data URL）、画面 CSS 宽高、验证还在不在；浏览器被回收了就先重开弹验证时的网址。"""
        hid = self._ready(helper, client)
        with self._page(client) as page:
            reopened = self._ensure_page(hid, page)
            return {**self._snap(page, client), "reopened": reopened}

    def drag(self, helper: dict[str, Any], client: Any, points: Any, seen: str | None = None) -> dict[str, Any]:
        """把使用者的一次拖动（或单击）原样转给浏览器，等一会儿返回新画面。seen 是使用者拖的那张画面的 page 标识：
        页面刚重开、或已经不是那一页了，就不回放（轨迹是按旧画面画的），返回新画面和 moved=True 让他重新拖。"""
        hid = self._ready(helper, client)
        pts = check_points(points)
        with self._lock:
            now = self._clock()
            if now - self._last_drag.get(hid, -1e9) < DRAG_GAP:
                raise DeskError(TOO_FAST, 429)
            self._last_drag[hid] = now
        with self._page(client) as page:
            reopened = self._ensure_page(hid, page)
            if reopened or (seen is not None and _where(str(page.url() or "")) != seen):
                return {**self._snap(page, client), "reopened": reopened, "moved": True}
            vp = page.viewport()
            if not in_bounds(pts, vp["width"], vp["height"]):
                raise DeskError(BAD_POINTS, 400)
            page.mouse_path(pts)
            self._sleep(AFTER_DRAG)
            snap = self._snap(page, client)
        what = "点了一次" if len(pts) == 1 else "拖动一次"
        self.service._safe_log("info", f"执行者 {hid} 人工处理验证：{what}（{'验证还在' if snap['captcha'] else '验证不见了'}）")
        return {**snap, "reopened": False, "moved": False}

    def done(self, helper: dict[str, Any], client: Any) -> dict[str, Any]:
        """再看一次：验证没了就恢复执行者（等于点「恢复」）；还在就 DeskError。"""
        hid = self._ready(helper, client)
        with self._page(client) as page:
            reopened = self._ensure_page(hid, page)
            still = bool(client.captcha_visible(page))
        if reopened:
            raise DeskError(REOPENED)
        if still:
            raise DeskError(STILL_THERE)
        self.service.reset_server_state(hid)
        self._last_drag.pop(hid, None)
        self._seen.pop(hid, None)
        self.service._safe_log("info", f"执行者 {hid} 人工处理验证：已经过了，恢复评论")
        return {"ok": True}

    # ---- 内部 ----

    @staticmethod
    def _ready(helper: dict[str, Any], client: Any) -> int:
        if int(helper.get("comment_ready", -1)) != 0:
            raise DeskError(NOT_PAUSED)
        if client is None or not callable(getattr(client, "human_page", None)):
            raise DeskError(NO_BROWSER)
        return int(helper["id"])

    def _page(self, client: Any) -> Any:
        return _Guard(client)

    def _ensure_page(self, hid: int, page: Any) -> bool:
        """需要时打开弹验证时记下的网址，返回有没有重开：
        - 页面是空白（浏览器被回收后重开的）就重开；
        - 这次弹验证后第一次来、页面却不在弹验证的那一页（例如 B站客户端拿页面时先回了个人中心）也重开一次；
          之后页面走开了不再拉回去（过了验证，平台自己会跳走）。"""
        proof = self.service.captcha_proof.get(hid) or {}
        url, at = str(proof.get("url") or ""), proof.get("at")
        here = str(page.url() or "")
        first = self._seen.get(hid) != at
        self._seen[hid] = at
        if not url:
            return False
        if not _blank(here) and not (first and _where(here) != _where(url)):
            return False
        page.goto(url, wait_seconds=REOPEN_WAIT)
        return True

    @staticmethod
    def _snap(page: Any, client: Any) -> dict[str, Any]:
        shot = page.screenshot(fmt="jpeg", quality=JPEG_QUALITY)
        vp = page.viewport()
        return {"image": "data:image/jpeg;base64," + base64.b64encode(shot).decode("ascii"),
                "width": vp["width"], "height": vp["height"], "captcha": bool(client.captcha_visible(page)),
                "page": _where(str(page.url() or ""))}       # 只有域名和路径：拖动时带回来，对得上才回放


class _Guard:
    """with client.human_page() as page，把浏览器错误换成给使用者看的 DeskError。"""

    def __init__(self, client: Any) -> None:
        self._cm = client.human_page()

    def __enter__(self) -> Any:
        try:
            return self._cm.__enter__()
        except BrowserBusyError as e:
            raise DeskError(BUSY) from e
        except ChannelsError as e:
            raise DeskError(f"浏览器打不开：{e}") from e

    def __exit__(self, *exc: Any) -> bool:
        try:
            self._cm.__exit__(*exc)
        except BrowserBusyError as e:
            raise DeskError(BUSY) from e
        except ChannelsError as e:
            if exc[0] is None or not isinstance(exc[1], DeskError):
                raise DeskError(f"浏览器出错：{e}") from e
        return False
