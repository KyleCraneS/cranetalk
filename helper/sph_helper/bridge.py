"""进程与视频号页面之间的命令通道（页面轮询取命令、回传结果）。

电脑微信里视频号的首页、博主主页、视频页是几个同时存在的页面，都在轮询。页面轮询时报上本窗口能做什么
（comment=有评论区上下文，blogger=知道当前打开的博主），需要能力的命令只交给有这个能力的窗口。
poll() 和 call() 里「看有没有被领走 → 撤回」都在同一个事件循环里同步完成，中间没有 await，所以领取和撤回不会交错。"""
from __future__ import annotations

import asyncio
import time
import uuid
from collections import deque
from typing import Any, Callable, Iterable

# 页面不可见时浏览器会把计时器降频（spec §5：单条命令容忍 60 秒），两个窗口都要扛得住
PAGE_READY_SECONDS = 90
CLAIM_SECONDS = 60                     # 需要能力的命令入队后这么久没有合适的窗口来领，就撤回
IDENTITY_KEYS = ("username", "nickname")
NEEDS = {"post_comment": "comment", "verify_comment": "comment", "search": "blogger",
         "hot_comments": "comment", "post_media": "comment"}     # 读热评、作品信息都靠评论区的请求模板
UNCLAIMED = {
    "post_comment": "还没有打开过视频评论区的窗口：请在电脑微信里打开任意一个视频的评论区",
    "verify_comment": "还没有打开过视频评论区的窗口，没法回读核对",
    "search": "没有找到打开着的博主主页：请在电脑微信里打开博主主页后再点一次",
    "hot_comments": "还没有打开过视频评论区的窗口，没法读热评",
    "post_media": "还没有打开过视频评论区的窗口，没法读作品信息",
}


class PageError(Exception):
    """页面执行命令失败（页面回 ok=false）。

    not_sent=True 表示页面明确说「没发出」（结果里带 sent:false）；其余情况不确定。"""

    not_sent: bool = False


class PageTimeout(Exception):
    """页面没有在限定时间内回结果。"""


class PageBridge:
    def __init__(self, clock: Callable[[], float] = time.monotonic, claim_seconds: float = CLAIM_SECONDS) -> None:
        self._clock = clock
        self.claim_seconds = claim_seconds
        self._queue: deque[dict[str, Any]] = deque()
        self._waiters: dict[str, asyncio.Future] = {}
        self._claimed: set[str] = set()
        self._last_poll: float | None = None
        self._last_comment_poll: float | None = None
        self.self_info: dict[str, Any] = {}

    @property
    def page_ready(self) -> bool:
        return self._last_poll is not None and self._clock() - self._last_poll <= PAGE_READY_SECONDS

    @property
    def comment_ready(self) -> bool:
        """最近 PAGE_READY_SECONDS 内有带评论区能力（comment）的轮询。"""
        return self._last_comment_poll is not None and self._clock() - self._last_comment_poll <= PAGE_READY_SECONDS

    def note_page(self, info: dict[str, Any]) -> None:
        """合并页面报来的信息；没带或为空的身份字段不覆盖已知值（后打开的窗口先发不带身份的 hello）。"""
        merged = {**self.self_info, **info}
        for key in IDENTITY_KEYS:
            if not info.get(key) and self.self_info.get(key):
                merged[key] = self.self_info[key]
        self.self_info = merged

    def poll(self, can: Iterable[str] = ()) -> dict[str, Any]:
        """把这个窗口能做的第一条命令交给它；队首做不了的命令不挡后面的。"""
        self._last_poll = self._clock()
        caps = set(can)
        if "comment" in caps:
            self._last_comment_poll = self._last_poll
        for i, cmd in enumerate(self._queue):
            need = NEEDS.get(cmd.get("action", ""))
            if need is None or need in caps:
                del self._queue[i]
                self._claimed.add(cmd["id"])
                return cmd
        return {"action": "noop"}

    def deliver(self, result: dict[str, Any]) -> None:
        if not isinstance(result, dict):
            return
        fut = self._waiters.get(str(result.get("id", "")))
        if fut is not None and not fut.done():
            fut.set_result(result)

    def _withdraw(self, cmd_id: str) -> None:
        self._queue = deque(c for c in self._queue if c["id"] != cmd_id)

    async def call(self, action: str, params: dict[str, Any], timeout: float = 60) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        cmd_id = uuid.uuid4().hex
        fut: asyncio.Future = loop.create_future()
        self._waiters[cmd_id] = fut
        self._queue.append({**params, "id": cmd_id, "action": action})
        try:
            if action in NEEDS:
                await asyncio.wait({fut}, timeout=min(self.claim_seconds, timeout))
                if cmd_id not in self._claimed:            # 没被领走：同步撤回，之后谁也领不到
                    self._withdraw(cmd_id)
                    err = PageError(UNCLAIMED[action])
                    err.not_sent = action == "post_comment"
                    raise err
            try:
                result = await asyncio.wait_for(fut, max(deadline - loop.time(), 0))
            except asyncio.TimeoutError:
                raise PageTimeout(f"页面 {timeout:g} 秒内没有回应：{action}") from None
        finally:
            # 超时、取消、正常结束都要清理：没被取走的命令不能留在队列里
            self._waiters.pop(cmd_id, None)
            self._claimed.discard(cmd_id)
            self._withdraw(cmd_id)
        if not result.get("ok"):
            err = PageError(str(result.get("error") or "页面执行失败"))
            data = result.get("data")
            err.not_sent = result.get("sent") is False or (isinstance(data, dict) and data.get("sent") is False)
            raise err
        data = result.get("data")
        return data if isinstance(data, dict) else {}
