"""最小的 Chrome DevTools Protocol 客户端（websockets，asyncio）。

只管收发：一条 websocket 连到浏览器级的调试地址，页面用 Target.attachToTarget(flatten) 拿到的
sessionId 区分。不认识具体的 CDP 方法，也不写日志（调用方只记动作和耗时，不记内容）。
"""
from __future__ import annotations

import asyncio
import inspect
import json
from typing import Any, Callable

from websockets.asyncio.client import connect as ws_connect

MAX_MESSAGE = 64 * 1024 * 1024          # 整页截图的 base64 可能有几 MB

EventCallback = Callable[[dict, "str | None"], Any]


class BrowserError(Exception):
    """浏览器层的错误：浏览器起不来、卡住、断线，或者 CDP／页面报错。"""


class CdpError(BrowserError):
    """浏览器回了错误（方法不存在、参数不对、页面里的 JS 抛异常……）。连接本身还是好的。"""

    def __init__(self, method: str, message: str) -> None:
        super().__init__(f"{method}: {message}")
        self.method = method
        self.message = message


class CdpTimeout(BrowserError):
    """浏览器在限定时间内没回应。"""


class CdpClosed(BrowserError):
    """连接已经断了（浏览器退出、崩溃或被关掉）。"""


def _connect_kwargs() -> dict:
    kw: dict[str, Any] = {"max_size": MAX_MESSAGE, "ping_interval": None, "compression": None,
                          "close_timeout": 2, "open_timeout": None}
    # websockets 15 起默认会读 HTTP_PROXY 等环境变量走代理；连本机调试端口绝不能走代理
    if "proxy" in inspect.signature(ws_connect.__init__).parameters:
        kw["proxy"] = None
    return kw


class CdpConnection:
    """一条到浏览器调试端口的连接。所有方法都要在同一个事件循环里调用。"""

    def __init__(self) -> None:
        self._ws: Any = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._handlers: dict[str, list[EventCallback]] = {}
        self._reader: asyncio.Task | None = None
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    async def connect(self, ws_url: str, timeout: float = 30) -> None:
        try:
            self._ws = await asyncio.wait_for(ws_connect(ws_url, **_connect_kwargs()), timeout)
        except asyncio.TimeoutError:
            raise CdpTimeout(f"连不上浏览器调试端口（{timeout:g} 秒）") from None
        except OSError as e:
            raise CdpClosed(f"连不上浏览器调试端口：{type(e).__name__}") from None
        self._reader = asyncio.get_running_loop().create_task(self._read_loop())

    async def send(self, method: str, params: dict | None = None, session_id: str | None = None,
                   timeout: float = 30) -> dict:
        if self._closed or self._ws is None:
            raise CdpClosed(f"{method}: 连接已断开")
        self._next_id += 1
        msg_id = self._next_id
        fut = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut
        msg: dict[str, Any] = {"id": msg_id, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        try:
            try:
                await self._ws.send(json.dumps(msg, ensure_ascii=False))
            except Exception as e:  # noqa: BLE001 — 发不出去就是连接断了
                raise CdpClosed(f"{method}: 连接已断开（{type(e).__name__}）") from None
            try:
                reply = await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError:
                raise CdpTimeout(f"{method}: {timeout:g} 秒没有回应") from None
        finally:
            self._pending.pop(msg_id, None)
        if "error" in reply:
            err = reply["error"]
            raise CdpError(method, str(err.get("message", err)) if isinstance(err, dict) else str(err))
        return reply.get("result") or {}

    def on(self, event: str, callback: EventCallback) -> None:
        """订阅事件：callback(params, session_id)。回调在事件循环线程里执行，要快、不能阻塞。"""
        self._handlers.setdefault(event, []).append(callback)

    def off(self, event: str, callback: EventCallback) -> None:
        handlers = self._handlers.get(event, [])
        if callback in handlers:
            handlers.remove(callback)

    async def close(self) -> None:
        self._mark_closed()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001 — 已经断了也没关系
                pass
        if self._reader is not None and not self._reader.done():
            self._reader.cancel()
            try:
                await self._reader
            except BaseException:  # noqa: BLE001
                pass

    def _mark_closed(self) -> None:
        self._closed = True
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(CdpClosed("连接已断开"))
        self._pending.clear()

    async def _read_loop(self) -> None:
        try:
            async for raw in self._ws:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                msg_id = msg.get("id")
                if msg_id is not None:
                    fut = self._pending.get(msg_id)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                    continue
                for cb in list(self._handlers.get(msg.get("method", ""), ())):
                    try:
                        cb(msg.get("params") or {}, msg.get("sessionId"))
                    except Exception:  # noqa: BLE001 — 一个回调出错不能拖垮整条连接
                        pass
        except Exception:  # noqa: BLE001 — 断线（ConnectionClosed 等）：下面统一标记
            pass
        finally:
            self._mark_closed()
