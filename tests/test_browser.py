"""浏览器层：最小 CDP 客户端 + BrowserPool。

单测用 websockets 在本机起一个假的 CDP 服务（按 method 回固定结果，可以「不回应」「断线」「推事件」），
Pool 注入假的 launcher，不真的起浏览器。
SPH_TEST_BROWSER=1 时另跑真 Chromium 109 的冒烟测试（只打开 data: 网址和本机 127.0.0.1，不联网）。
"""
from __future__ import annotations

import asyncio
import base64
import http.server
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from websockets.asyncio.server import serve

from sph_reply.browser import (BrowserBusy, BrowserError, BrowserPool, CdpConnection, CdpError,
                               find_chrome)
from sph_reply.browser import pool as pool_mod

ROOT = Path(__file__).resolve().parent.parent
LOCAL_CHROMIUM = ROOT / "spikes" / "browser109" / "chrome-win" / "chrome.exe"
SPH_TEST_BROWSER = os.environ.get("SPH_TEST_BROWSER") == "1"
UA = ("Mozilla/5.0 (Windows NT 6.3; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "HeadlessChrome/109.0.5414.168 Safari/537.36")
REDUCED_109 = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/109.0.0.0 Safari/537.36")
win_only = pytest.mark.skipif(sys.platform != "win32", reason="只在 Windows 上")
real_browser = pytest.mark.skipif(not SPH_TEST_BROWSER, reason="设 SPH_TEST_BROWSER=1 才跑真浏览器")


# ---------------------------------------------------------------- 假的 CDP 服务

class FakeCdp:
    """本机 websocket 服务，假装是浏览器的 DevTools 端口。在自己的线程和事件循环里跑。"""

    def __init__(self) -> None:
        self.results: dict = {
            "Browser.getVersion": {"product": "HeadlessChrome/109.0.5414.168", "userAgent": UA},
            "Target.getTargets": {"targetInfos": [{"targetId": "T1", "type": "page", "url": "about:blank"}]},
            "Target.attachToTarget": {"sessionId": "S1"},
            "Runtime.evaluate": {"result": {"type": "number", "value": 2}},
        }
        self.errors: dict[str, str] = {}      # method -> CDP 错误信息
        self.hang: set[str] = set()           # 收到这些 method 不回应
        self.drop: set[str] = set()           # 收到这些 method 直接断线（模拟浏览器崩溃）
        self.events: dict[str, list[dict]] = {}   # 回完这个 method 之后推的事件
        self.received: list[dict] = []
        self.connections = 0
        self._open: list = []
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._stop: asyncio.Future | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.port = 0

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/devtools/browser/fake"

    def start(self) -> "FakeCdp":
        self._thread.start()
        assert self._ready.wait(5)
        return self

    def stop(self) -> None:
        self._loop.call_soon_threadsafe(self._stop.set_result, None)
        self._thread.join(5)

    def abort_all(self) -> None:
        """把现有连接全部直接断掉（模拟浏览器在两次使用之间崩溃）。"""
        done = threading.Event()

        def abort() -> None:
            for ws in self._open:
                ws.transport.abort()
            done.set()

        self._loop.call_soon_threadsafe(abort)
        assert done.wait(5)
        time.sleep(0.2)                                     # 让客户端的读循环看到断线

    def push(self, event: dict) -> None:
        """给所有还开着的连接推一个事件。"""
        async def send_all() -> None:
            for ws in list(self._open):
                try:
                    await ws.send(json.dumps(event))
                except Exception:  # noqa: BLE001 — 已经断了的连接
                    pass

        asyncio.run_coroutine_threadsafe(send_all(), self._loop).result(5)
        time.sleep(0.2)                                     # 让客户端的读循环处理完

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._main())
        finally:
            self._loop.close()

    async def _main(self) -> None:
        self._stop = self._loop.create_future()
        async with serve(self._handler, "127.0.0.1", 0) as server:
            self.port = server.sockets[0].getsockname()[1]
            self._ready.set()
            await self._stop

    async def _handler(self, ws) -> None:
        self.connections += 1
        self._open.append(ws)
        async for raw in ws:
            msg = json.loads(raw)
            self.received.append(msg)
            method = msg["method"]
            if method in self.drop:
                ws.transport.abort()           # 不发 close 帧，直接断 TCP：和进程被杀一样
                return
            if method in self.hang:
                continue
            reply: dict = {"id": msg["id"]}
            if method in self.errors:
                reply["error"] = {"code": -32000, "message": self.errors[method]}
            else:
                res = self.results.get(method, {})
                reply["result"] = res(msg.get("params", {})) if callable(res) else res
            if "sessionId" in msg:
                reply["sessionId"] = msg["sessionId"]
            await ws.send(json.dumps(reply))
            for ev in self.events.get(method, []):
                await ws.send(json.dumps(ev))


class FakeProc:
    def __init__(self, launcher: "FakeLauncher", pid: int) -> None:
        self.launcher, self.pid, self.dead = launcher, pid, False
        self.ws_url = launcher.server.url

    def alive(self) -> bool:
        return not self.dead

    def kill(self) -> None:
        self.launcher.killed.append(self.pid)
        self.dead = True


class FakeLauncher:
    def __init__(self, server: FakeCdp) -> None:
        self.server = server
        self.started: list[Path] = []
        self.killed: list[int] = []
        self.procs: list[FakeProc] = []
        self.user_agent: str | None = None      # 和 ChromeLauncher 一样：池会在第一次启动后填上
        self.uas: list[str | None] = []

    def __call__(self, profile: Path) -> FakeProc:
        self.started.append(profile)
        self.uas.append(self.user_agent)
        proc = FakeProc(self, 1000 + len(self.started))
        self.procs.append(proc)
        return proc


@pytest.fixture
def fake():
    server = FakeCdp().start()
    yield server
    server.stop()


def make_pool(tmp_path, fake, clock=None, **browser):
    cfg = {"browser": {"call_timeout": 1, **browser}}
    launcher = FakeLauncher(fake)
    kw = {"clock": clock} if clock else {}
    pool = BrowserPool(cfg, tmp_path, launcher=launcher, **kw)
    pool.start()
    return pool, launcher


def prof(pool: BrowserPool, name: str) -> Path:
    return pool.profile_root / name


def sleeper() -> subprocess.Popen:
    """一次性的子进程，当作「浏览器」或「主人」用。"""
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


def dead_identity() -> tuple[int, int]:
    """一个已经结束的进程的（进程号，创建时间）。"""
    p = sleeper()
    created = pool_mod.process_created(p.pid)
    p.kill()
    p.wait(10)
    return p.pid, created


def wait_until(pred, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.2)
    return bool(pred())


# ---------------------------------------------------------------- CdpConnection

def test_send_and_receive_with_fake_cdp(fake):
    fake.events["Page.navigate"] = [{"method": "Page.loadEventFired", "params": {"timestamp": 1.5},
                                     "sessionId": "S1"}]
    got: list = []

    async def main():
        conn = CdpConnection()
        await conn.connect(fake.url)
        conn.on("Page.loadEventFired", lambda params, sid: got.append((params, sid)))
        ver = await conn.send("Browser.getVersion")
        res = await conn.send("Page.navigate", {"url": "about:blank"}, session_id="S1", timeout=2)
        for _ in range(50):
            if got:
                break
            await asyncio.sleep(0.02)
        await conn.close()
        return ver, res, conn.closed

    ver, res, closed = asyncio.run(main())
    assert ver["product"].startswith("HeadlessChrome/109")
    assert res == {}
    assert got == [({"timestamp": 1.5}, "S1")]
    assert closed is True
    nav = fake.received[-1]
    assert nav["method"] == "Page.navigate" and nav["sessionId"] == "S1" and nav["params"] == {"url": "about:blank"}
    assert "sessionId" not in fake.received[0]
    assert len({m["id"] for m in fake.received}) == 2          # 每个请求的 id 都不一样


def test_cdp_error_raises(fake):
    fake.errors["Runtime.evaluate"] = "Cannot find context with specified id"

    async def main():
        conn = CdpConnection()
        await conn.connect(fake.url)
        try:
            with pytest.raises(CdpError) as info:
                await conn.send("Runtime.evaluate", {"expression": "1"})
            still_ok = await conn.send("Browser.getVersion")    # CDP 报错不等于连接坏了
        finally:
            await conn.close()
        return info.value, still_ok

    err, still_ok = asyncio.run(main())
    assert err.method == "Runtime.evaluate"
    assert err.message == "Cannot find context with specified id"
    assert isinstance(err, BrowserError)
    assert still_ok["product"]


def test_cdp_send_times_out_and_closed_connection_fails_fast(fake):
    fake.hang.add("Runtime.evaluate")
    fake.drop.add("Page.crash")

    async def main():
        conn = CdpConnection()
        await conn.connect(fake.url)
        t0 = time.monotonic()
        with pytest.raises(BrowserError) as timeout:
            await conn.send("Runtime.evaluate", {"expression": "1"}, timeout=0.3)
        waited = time.monotonic() - t0
        with pytest.raises(BrowserError) as closed:
            await conn.send("Page.crash", timeout=5)
        with pytest.raises(BrowserError):
            await conn.send("Browser.getVersion", timeout=5)
        is_closed = conn.closed
        await conn.close()
        return timeout.value, waited, closed.value, is_closed

    timeout, waited, closed, is_closed = asyncio.run(main())
    assert not isinstance(timeout, CdpError) and waited < 2
    assert not isinstance(closed, CdpError)
    assert is_closed is True


# ---------------------------------------------------------------- BrowserPool

def test_page_lock_serializes_same_key(tmp_path, fake):
    pool, launcher = make_pool(tmp_path, fake, call_timeout=2)
    order: list[str] = []
    entered = threading.Event()

    def holder():
        with pool.page("acct-1", prof(pool, "p1")) as page:
            order.append("A-in")
            entered.set()
            time.sleep(0.4)
            page.evaluate("1+1")
            order.append("A-out")

    try:
        t = threading.Thread(target=holder)
        t.start()
        assert entered.wait(5)
        with pool.page("acct-2", prof(pool, "p2")):           # 别的 key 不受影响，不用等
            order.append("other")
        with pool.page("acct-1", prof(pool, "p1")) as page:
            order.append("B-in")
            assert page.evaluate("1+1") == 2
        t.join(5)
        assert order == ["A-in", "other", "A-out", "B-in"]
        assert launcher.started == [prof(pool, "p1"), prof(pool, "p2")]   # 同一个 key 复用同一个浏览器
    finally:
        pool.stop()


def test_page_busy_when_lock_not_released_in_time(tmp_path, fake):
    pool, launcher = make_pool(tmp_path, fake, call_timeout=0.3)
    release = threading.Event()
    entered = threading.Event()

    def holder():
        with pool.page("acct-1", prof(pool, "p1")):
            entered.set()
            release.wait(5)

    try:
        t = threading.Thread(target=holder)
        t.start()
        assert entered.wait(5)
        t0 = time.monotonic()
        with pytest.raises(BrowserBusy):
            with pool.page("acct-1", prof(pool, "p1")):
                pass
        assert 0.25 <= time.monotonic() - t0 < 2
        release.set()
        t.join(5)
        with pool.page("acct-1", prof(pool, "p1")) as page:   # 放开之后照常能用
            assert page.evaluate("1") == 2
    finally:
        release.set()
        pool.stop()


def test_page_invalid_after_with_block(tmp_path, fake):
    pool, launcher = make_pool(tmp_path, fake)
    try:
        with pool.page("acct-1", prof(pool, "p1")) as page:
            assert page.evaluate("1") == 2
        sent = len(fake.received)
        for call in (lambda: page.evaluate("1"), lambda: page.goto("about:blank"), page.cookies,
                     lambda: page.fetch("https://x.com/"), page.screenshot, page.url):
            with pytest.raises(BrowserError):
                call()
        assert len(fake.received) == sent                       # 根本没发到浏览器
        assert pool.live() == ["acct-1"] and launcher.killed == []   # 浏览器本身没事
        with pool.page("acct-1", prof(pool, "p1")) as page2:
            assert page2.evaluate("1") == 2
        assert len(launcher.started) == 1
    finally:
        pool.stop()


def test_profile_must_be_direct_child_of_profile_root(tmp_path, fake):
    pool, launcher = make_pool(tmp_path, fake)
    try:
        bad = [tmp_path / "elsewhere", pool.profile_root, pool.profile_root / "a" / "b",
               pool.profile_root / "..", tmp_path / "data" / "browser2" / "x", "acct-1"]
        for p in bad:
            with pytest.raises(ValueError):
                with pool.page("k", p):
                    pass
        assert launcher.started == []
        with pool.page("k", "data/browser/acct-1"):           # 相对路径按项目根
            pass
        with pool.page("k2", str(pool.profile_root / "acct-2")):
            pass
        assert launcher.started == [pool.profile_root / "acct-1", pool.profile_root / "acct-2"]
    finally:
        pool.stop()


def test_call_times_out_and_page_is_recycled(tmp_path, fake):
    pool, launcher = make_pool(tmp_path, fake, call_timeout=0.5)
    try:
        fake.hang.add("Runtime.evaluate")
        with pool.page("acct-1", prof(pool, "p1")) as page:
            t0 = time.monotonic()
            with pytest.raises(BrowserError) as info:
                page.evaluate("while(true){}")
            assert time.monotonic() - t0 < 4                  # 不会把引擎线程卡死
            assert not isinstance(info.value, CdpError)
            with pytest.raises(BrowserError):                  # 这个 Page 已经作废，立刻报错
                page.evaluate("1")
        assert launcher.killed == [1001]                       # 卡住的浏览器被关掉（进程树一起杀）
        assert pool.live() == []
        fake.hang.clear()
        with pool.page("acct-1", prof(pool, "p1")) as page:   # 下一次自动重开
            assert page.evaluate("1+1") == 2
        assert len(launcher.started) == 2
        assert pool.live() == ["acct-1"]
    finally:
        pool.stop()


def test_crashed_browser_restarts_on_next_use(tmp_path, fake):
    pool, launcher = make_pool(tmp_path, fake)
    try:
        # 1) 用着用着连接断了（浏览器崩溃）：这次调用报错，下次 page() 重开
        with pool.page("acct-1", prof(pool, "p1")) as page:
            fake.drop.add("Runtime.evaluate")
            with pytest.raises(BrowserError):
                page.evaluate("1")
        assert launcher.killed == [1001]
        fake.drop.clear()
        with pool.page("acct-1", prof(pool, "p1")) as page:
            assert page.evaluate("1") == 2
        assert len(launcher.started) == 2

        # 2) 两次使用之间进程自己退出了：下次 page() 直接重开，调用方看不到错误
        launcher.procs[-1].dead = True
        with pool.page("acct-1", prof(pool, "p1")) as page:
            assert page.evaluate("1") == 2
        assert len(launcher.started) == 3
        assert 1002 in launcher.killed                         # 旧的也照样收拾一遍

        # 3) 两次使用之间连接断了（进程还在但调试连接没了）：同样直接重开
        fake.abort_all()
        with pool.page("acct-1", prof(pool, "p1")) as page:
            assert page.evaluate("1") == 2
        assert len(launcher.started) == 4
        assert 1003 in launcher.killed
        assert pool.live() == ["acct-1"]
    finally:
        pool.stop()


def test_target_crash_or_detach_marks_browser_broken(tmp_path, fake):
    pool, launcher = make_pool(tmp_path, fake)
    try:
        # 1) 用着的时候渲染进程崩溃（Inspector.targetCrashed，页面级事件）：同一个 Page 再用就报错并关掉
        with pool.page("acct-1", prof(pool, "p1")) as page:
            assert page.evaluate("1") == 2
            fake.push({"method": "Inspector.targetCrashed", "params": {}, "sessionId": "S1"})
            with pytest.raises(BrowserError):
                page.evaluate("1")
        assert launcher.killed == [1001]
        with pool.page("acct-1", prof(pool, "p1")) as page:   # 下次重开
            assert page.evaluate("1") == 2
        assert len(launcher.started) == 2

        # 2) 两次使用之间标签页被分离（Target.detachedFromTarget，浏览器级事件，参数里带 sessionId）
        fake.push({"method": "Target.detachedFromTarget", "params": {"sessionId": "S1", "targetId": "T1"}})
        with pool.page("acct-1", prof(pool, "p1")) as page:
            assert page.evaluate("1") == 2
        assert len(launcher.started) == 3 and 1002 in launcher.killed

        # 3) 别的标签页的事件不算
        fake.push({"method": "Inspector.targetCrashed", "params": {}, "sessionId": "OTHER"})
        fake.push({"method": "Target.detachedFromTarget", "params": {"sessionId": "OTHER", "targetId": "T9"}})
        with pool.page("acct-1", prof(pool, "p1")) as page:
            assert page.evaluate("1") == 2
        assert len(launcher.started) == 3

        # 4) 没人用的时候坏了：sweep 也会收掉
        fake.push({"method": "Inspector.detached", "params": {"reason": "Render process gone."}, "sessionId": "S1"})
        pool.sweep()
        assert pool.live() == [] and 1003 in launcher.killed
        assert any(m["method"] == "Inspector.enable" and m.get("sessionId") == "S1" for m in fake.received)
    finally:
        pool.stop()


def test_sweep_closes_idle_and_lru(tmp_path, fake):
    now = [0.0]
    pool, launcher = make_pool(tmp_path, fake, clock=lambda: now[0], max_live=2, idle_seconds=100)
    try:
        for t, key in ((0, "k1"), (10, "k2")):
            now[0] = t
            with pool.page(key, prof(pool, key)):
                pass
        now[0] = 20
        with pool.page("k3", prof(pool, "k3")):               # 满了：先关最久没用的 k1 腾位置
            pass
        assert pool.live() == ["k2", "k3"]
        assert launcher.killed == [1001]

        pool.sweep(105)                                         # k2 空闲 95 秒，还没到 100
        assert pool.live() == ["k2", "k3"]
        pool.sweep(115)                                         # k2 空闲 105 秒 → 关；k3 空闲 95 秒 → 留
        assert pool.live() == ["k3"]

        now[0] = 116
        with pool.page("k3", prof(pool, "k3")):
            with pool.page("k5", prof(pool, "k5")):
                with pool.page("k4", prof(pool, "k4")):       # 三个都在用：腾不出位置，先超额
                    assert pool.live() == ["k3", "k4", "k5"]
                    pool.sweep(116.5)                           # 用着的不关
                    assert pool.live() == ["k3", "k4", "k5"]
                now[0] = 117                                    # k4 用完于 116，k5 于 117，k3 于 118
            now[0] = 118
        pool.sweep(119)                                         # 超过 max_live：关最久没用的 k4
        assert pool.live() == ["k3", "k5"]

        now[0] = 116 + 86400 + 1                                # k5 一直有人用，但开了超过一天：用完后回收
        with pool.page("k5", prof(pool, "k5")):
            pass
        pool.sweep(now[0] + 1)                                  # k5 才空闲 1 秒，是因为太老被关；k3 是空闲太久
        assert pool.live() == []
    finally:
        pool.stop()


def test_close_key(tmp_path, fake):
    pool, launcher = make_pool(tmp_path, fake, call_timeout=5)
    try:
        with pool.page("a", prof(pool, "pa")), pool.page("b", prof(pool, "pb")):
            pass
        pool.close("a")
        assert pool.live() == ["b"] and launcher.killed == [1001]
        pool.close("nope")                                      # 没开过的 key：什么都不做
        t0 = time.monotonic()
        with pool.page("b", prof(pool, "pb")) as page:
            pool.close("b")                                     # 在自己的 with 里关：不用等自己放锁
            with pytest.raises(BrowserError):
                page.evaluate("1")
        assert time.monotonic() - t0 < 2
        assert pool.live() == [] and launcher.killed == [1001, 1002]
    finally:
        pool.stop()


def test_find_chrome_order(tmp_path):
    root = tmp_path / "proj"
    candidates = [
        Path("C:/Program Files/Google/Chrome/Application/chrome.exe"),
        Path("C:/Program Files (x86)/Google/Chrome/Application/chrome.exe"),
        Path("C:/Program Files/Microsoft/Edge/Application/msedge.exe"),
        Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"),
        root / "spikes" / "browser109" / "chrome-win" / "chrome.exe",
    ]
    present = set(candidates)

    def exists(p) -> bool:
        return Path(p) in present

    for expected in candidates:
        assert find_chrome("", root, exists=exists) == expected
        present.discard(expected)
    with pytest.raises(BrowserError):
        find_chrome("", root, exists=exists)

    present = set(candidates)
    custom = Path("D:/tools/chrome109/chrome.exe")
    present.add(custom)
    assert find_chrome(str(custom), root, exists=exists) == custom          # 配置了就用配置的
    present.add(root / "bin" / "chrome.exe")
    assert find_chrome("bin/chrome.exe", root, exists=exists) == root / "bin" / "chrome.exe"   # 相对路径按项目根
    with pytest.raises(BrowserError):                                        # 配置了但不存在：报错，不偷偷换别的
        find_chrome("D:/nope/chrome.exe", root, exists=exists)


def test_chrome_launcher_args_and_user_agent(tmp_path):
    app = tmp_path / "Application"
    (app / "109.0.5414.168").mkdir(parents=True)
    (app / "108.0.5359.125").mkdir()
    launcher = pool_mod.ChromeLauncher(app / "chrome.exe")
    assert launcher.user_agent == REDUCED_109              # 安装目录有版本号子目录：第一次启动就带 --user-agent
    args = launcher.args(tmp_path / "prof")
    assert args[0] == str(app / "chrome.exe") and args[-1] == "about:blank"
    for flag in ("--headless", "--disable-gpu", "--remote-debugging-port=0", "--lang=zh-CN",
                 "--window-size=1366,900", f"--user-agent={REDUCED_109}", f"--user-data-dir={tmp_path / 'prof'}"):
        assert flag in args
    assert "--no-sandbox" not in args and "--headless=new" not in args
    bare = pool_mod.ChromeLauncher(tmp_path / "chrome-win" / "chrome.exe")  # 解压版没有版本号目录
    assert bare.user_agent is None
    assert not any(a.startswith("--user-agent") for a in bare.args(tmp_path / "p"))


def test_pool_reads_browser_defaults(tmp_path):
    from sph_reply.config import DEFAULTS, load_config
    assert DEFAULTS["browser"] == {"chrome_path": "", "max_live": 20, "max_starting": 2, "idle_seconds": 900,
                                   "call_timeout": 30, "profile_root": "data/browser"}
    pool = BrowserPool(load_config(None), tmp_path)
    assert pool.max_live == 20 and pool.max_starting == 2 and pool.idle_seconds == 900
    assert pool.call_timeout == 30 and pool.profile_root == tmp_path / "data" / "browser"
    pool2 = BrowserPool({"browser": {"max_live": 3, "profile_root": "x/b"}}, tmp_path)
    assert pool2.max_live == 3 and pool2.call_timeout == 30 and pool2.profile_root == tmp_path / "x" / "b"


def test_open_sets_ua_and_cookies_only_when_starting(tmp_path, fake):
    pool, launcher = make_pool(tmp_path, fake)
    cookies = [{"name": "sessionid", "value": "SECRET-COOKIE-1", "domain": ".douyin.com", "path": "/",
                "expires": -1, "size": 30, "httpOnly": True, "secure": True, "session": True, "sameSite": "None"}]
    try:
        with pool.page("acct-1", prof(pool, "p1"), cookies=cookies):
            pass
        with pool.page("acct-1", prof(pool, "p1"), cookies=cookies):   # 已经开着：不再覆盖浏览器里更新过的 cookie
            pass
        sent = [m for m in fake.received if m["method"] == "Storage.setCookies"]
        assert len(sent) == 1 and "sessionId" not in sent[0]
        assert sent[0]["params"]["cookies"] == [{"name": "sessionid", "value": "SECRET-COOKIE-1",
                                                 "domain": ".douyin.com", "path": "/", "httpOnly": True,
                                                 "secure": True, "sameSite": "None"}]
        ua = [m for m in fake.received if m["method"] == "Emulation.setUserAgentOverride"]
        assert len(ua) == 1 and ua[0]["sessionId"] == "S1"
        p = ua[0]["params"]
        # 和真 Chrome 109 一样的缩减版 UA；真实系统版本、完整版本号放在客户端提示里
        assert p["userAgent"] == REDUCED_109
        assert p["acceptLanguage"] == "zh-CN,zh"              # Chrome 自己加 q 值 → 请求头 zh-CN,zh;q=0.9（真浏览器测试核对）
        meta = p["userAgentMetadata"]
        brands = [b["brand"] for b in meta["brands"]]
        assert "Google Chrome" in brands and not any("Headless" in b for b in brands)
        assert {b["version"] for b in meta["brands"] if b["brand"] != "Not_A Brand"} == {"109"}
        assert meta["fullVersion"] == "109.0.5414.168"
        assert meta["platform"] == "Windows" and meta["platformVersion"] == "0.3.0"   # Windows NT 6.3

        # 第一次启动拿到版本号后缓存：之后启动带 --user-agent（Worker 也不带 Headless），页面上的改写照样做
        pool.close("acct-1")
        with pool.page("acct-1", prof(pool, "p1"), cookies=cookies):
            pass
        assert launcher.uas == [None, REDUCED_109]
        assert len([m for m in fake.received if m["method"] == "Emulation.setUserAgentOverride"]) == 2
        assert len([m for m in fake.received if m["method"] == "Storage.setCookies"]) == 2   # 重开时再写一次
    finally:
        pool.stop()


def test_page_methods_send_expected_cdp(tmp_path, fake):
    def evaluate(params):
        expr = params["expression"]
        if expr.startswith("fetch("):
            return {"result": {"type": "object", "value": {"status": 200, "text": "{\"ok\":1}"}}}
        if expr == "location.href":
            return {"result": {"type": "string", "value": "https://creator.douyin.com/"}}
        if expr == "boom()":
            return {"result": {"type": "object"}, "exceptionDetails": {
                "text": "Uncaught", "exception": {"className": "ReferenceError",
                                                  "description": "ReferenceError: boom is not defined\n  at x"}}}
        return {"result": {"type": "undefined"}}

    fake.results["Runtime.evaluate"] = evaluate
    fake.results["Page.navigate"] = {"frameId": "F1"}
    fake.events["Page.navigate"] = [{"method": "Page.loadEventFired", "params": {}, "sessionId": "S1"}]
    fake.results["Page.captureScreenshot"] = {"data": base64.b64encode(b"\x89PNG\r\n\x1a\nxx").decode()}
    fake.results["Storage.getCookies"] = {"cookies": [{"name": "a", "value": "b", "domain": "x.com"}]}
    pool, launcher = make_pool(tmp_path, fake, call_timeout=5)
    try:
        with pool.page("acct-1", prof(pool, "p1")) as page:
            t0 = time.monotonic()
            page.goto("https://creator.douyin.com/", wait_seconds=4)
            assert time.monotonic() - t0 < 2                   # 等到 load 事件就返回，不死等
            r = page.fetch("https://creator.douyin.com/api/x?a=1", method="POST", body="{\"text\":\"SECRET-BODY\"}",
                           headers={"content-type": "application/json"})
            assert r == {"status": 200, "text": "{\"ok\":1}"}
            assert page.evaluate("void 0") is None
            with pytest.raises(CdpError) as info:              # 页面里 JS 出错：报错，但浏览器没坏
                page.evaluate("boom()")
            assert "ReferenceError" in info.value.message
            assert page.url() == "https://creator.douyin.com/"
            assert page.screenshot({"x": 1, "y": 2, "width": 3, "height": 4}).startswith(b"\x89PNG")
            assert page.cookies() == [{"name": "a", "value": "b", "domain": "x.com"}]
            page.set_cookies([{"name": "c", "value": "d", "domain": "x.com", "size": 2}])
        assert pool.live() == ["acct-1"] and launcher.killed == []

        by = {}
        for m in fake.received:
            by.setdefault(m["method"], []).append(m)
        assert by["Page.navigate"][0]["params"] == {"url": "https://creator.douyin.com/"}
        fetch = [m for m in by["Runtime.evaluate"] if m["params"]["expression"].startswith("fetch(")][0]
        assert fetch["sessionId"] == "S1"
        assert fetch["params"]["awaitPromise"] is True and fetch["params"]["returnByValue"] is True
        expr = fetch["params"]["expression"]
        assert '"credentials": "include"' in expr and '"method": "POST"' in expr
        assert '"content-type": "application/json"' in expr and "r.status" in expr and "r.text()" in expr
        assert by["Page.captureScreenshot"][0]["params"] == {
            "format": "png", "clip": {"x": 1, "y": 2, "width": 3, "height": 4, "scale": 1}}
        assert by["Storage.setCookies"][0]["params"] == {"cookies": [{"name": "c", "value": "d", "domain": "x.com"}]}
    finally:
        pool.stop()


def test_page_capture_reads_only_the_pages_own_responses(tmp_path, fake):
    """capture：打开网址，只记下页面自己发出、路径在名单里的请求的响应（不自己发请求）；
    要的路径都拿到就返回，不死等；别的标签页、别的路径不算；拿完关掉 Network。"""
    posted = "https://edith.xiaohongshu.com/api/sns/web/v1/user_posted?num=30&user_id=u1"
    fake.results["Page.navigate"] = {"frameId": "F1"}
    fake.events["Page.navigate"] = [
        # 跨站请求先有一个预检（OPTIONS，没有内容）：不算页面要的响应，也不能让 capture 提前返回
        {"method": "Network.requestWillBeSent", "sessionId": "S1", "params": {
            "requestId": "P2", "request": {"url": posted, "method": "OPTIONS"}}},
        {"method": "Network.responseReceived", "sessionId": "S1", "params": {
            "requestId": "P2", "response": {"url": posted, "status": 204}}},
        {"method": "Network.loadingFinished", "sessionId": "S1", "params": {"requestId": "P2"}},
        {"method": "Network.responseReceived", "sessionId": "S1", "params": {
            "requestId": "P1", "type": "Preflight", "response": {"url": posted, "status": 200}}},
        {"method": "Network.loadingFinished", "sessionId": "S1", "params": {"requestId": "P1"}},
        {"method": "Network.responseReceived", "sessionId": "S1", "params": {
            "requestId": "R2", "response": {"url": "https://edith.xiaohongshu.com/api/sns/web/v1/homefeed", "status": 200}}},
        {"method": "Network.responseReceived", "sessionId": "S1", "params": {
            "requestId": "R1", "response": {"url": posted, "status": 200}}},
        {"method": "Network.responseReceived", "sessionId": "OTHER", "params": {
            "requestId": "R3", "response": {"url": posted, "status": 200}}},
        {"method": "Network.loadingFinished", "sessionId": "S1", "params": {"requestId": "R2"}},
        {"method": "Network.loadingFinished", "sessionId": "S1", "params": {"requestId": "R1"}},
    ]
    body = '{"code":0,"msg":"成功"}'
    fake.results["Network.getResponseBody"] = lambda p: (
        {"body": base64.b64encode(body.encode()).decode(), "base64Encoded": True} if p["requestId"] == "R1"
        else {"body": "别的", "base64Encoded": False})
    pool, _ = make_pool(tmp_path, fake, call_timeout=5)
    try:
        with pool.page("acct-1", prof(pool, "p1")) as page:
            t0 = time.monotonic()
            hits = page.capture("https://www.xiaohongshu.com/user/profile/u1", ["/api/sns/web/v1/user_posted"],
                                wait_seconds=8)
            assert time.monotonic() - t0 < 3
        assert hits == [{"url": posted, "status": 200, "text": body}]
        methods = [m["method"] for m in fake.received]
        assert methods.index("Network.enable") < methods.index("Page.navigate") < methods.index("Network.disable")
        assert "Runtime.evaluate" not in methods                    # 不在页面里自己发请求
        got = [m for m in fake.received if m["method"] == "Network.getResponseBody"]
        assert [m["params"] for m in got] == [{"requestId": "R1"}] and got[0]["sessionId"] == "S1"
    finally:
        pool.stop()


def test_page_capture_keeps_the_request_body_the_page_sent(tmp_path, fake):
    """页面自己发的 POST（快手 cp 的列表请求）：capture 多给一个 "post"＝请求体原文；没有请求体的请求没有这个键。"""
    url = "https://cp.kuaishou.com/rest/cp/creator/comment/commentList?__NS_sig3=abc"
    other = "https://cp.kuaishou.com/rest/cp/creator/comment/photoList"
    fake.results["Page.navigate"] = {"frameId": "F1"}
    fake.events["Page.navigate"] = [
        {"method": "Network.requestWillBeSent", "sessionId": "S1", "params": {
            "requestId": "R1", "request": {"url": url, "method": "POST", "postData": '{"photoId":"p1"}'}}},
        {"method": "Network.requestWillBeSent", "sessionId": "OTHER", "params": {
            "requestId": "R2", "request": {"url": other, "method": "POST", "postData": "别的标签页"}}},
        {"method": "Network.requestWillBeSent", "sessionId": "S1", "params": {
            "requestId": "R2", "request": {"url": other, "method": "GET"}}},
        {"method": "Network.responseReceived", "sessionId": "S1", "params": {
            "requestId": "R1", "response": {"url": url, "status": 200}}},
        {"method": "Network.responseReceived", "sessionId": "S1", "params": {
            "requestId": "R2", "response": {"url": other, "status": 200}}},
        {"method": "Network.loadingFinished", "sessionId": "S1", "params": {"requestId": "R1"}},
        {"method": "Network.loadingFinished", "sessionId": "S1", "params": {"requestId": "R2"}},
    ]
    fake.results["Network.getResponseBody"] = {"body": '{"result":1}', "base64Encoded": False}
    pool, _ = make_pool(tmp_path, fake, call_timeout=5)
    try:
        with pool.page("acct-1", prof(pool, "p1")) as page:
            hits = page.capture("https://cp.kuaishou.com/article/comment",
                                ["/rest/cp/creator/comment/commentList", "/rest/cp/creator/comment/photoList"], wait_seconds=5)
        assert hits == [{"url": url, "status": 200, "text": '{"result":1}', "post": '{"photoId":"p1"}'},
                        {"url": other, "status": 200, "text": '{"result":1}'}]
    finally:
        pool.stop()


def test_page_capture_gives_up_after_wait(tmp_path, fake):
    """页面一直没发要的请求：等满 wait_seconds 返回空列表，照样关掉 Network。"""
    fake.results["Page.navigate"] = {"frameId": "F1"}
    pool, _ = make_pool(tmp_path, fake, call_timeout=5)
    try:
        with pool.page("acct-1", prof(pool, "p1")) as page:
            t0 = time.monotonic()
            assert page.capture("https://www.xiaohongshu.com/", ["/api/x"], wait_seconds=0.6) == []
            assert 0.5 < time.monotonic() - t0 < 3
        assert "Network.disable" in [m["method"] for m in fake.received]
    finally:
        pool.stop()


def test_logs_have_no_cookies_bodies_or_urls(tmp_path, fake, caplog):
    fake.hang.add("Runtime.evaluate")
    pool, launcher = make_pool(tmp_path, fake, call_timeout=0.3)
    caplog.set_level(logging.DEBUG, logger="sph_reply.browser")
    try:
        with pool.page("acct-9", prof(pool, "p9"), cookies=[{"name": "sid", "value": "SECRET-COOKIE-2",
                                                             "domain": "x.com"}]) as page:
            with pytest.raises(BrowserError):
                page.fetch("https://x.com/api?token=SECRET-URL", method="POST", body="SECRET-BODY")
    finally:
        pool.stop()
    text = caplog.text
    assert "acct-9" in text                                    # 记了是哪个号
    for secret in ("SECRET-COOKIE-2", "SECRET-URL", "SECRET-BODY", "x.com"):
        assert secret not in text


# ---------------------------------------------------------------- 启动清理、独占锁、作业对象

@win_only
def test_start_cleans_stale_files_and_stop_kills_all(tmp_path, fake):
    profiles = tmp_path / "data" / "browser"
    for name in ("acct-1", "acct-2"):
        (profiles / name).mkdir(parents=True)
        (profiles / name / "DevToolsActivePort").write_text("9222\n/devtools/browser/old\n")
    # 记录里的进程号是一个活着的进程，但创建时间对不上：不是我们上次开的浏览器，不能杀
    stranger = sleeper()
    try:
        (profiles / "acct-2" / pool_mod.PID_FILE).write_text(json.dumps({"pid": stranger.pid, "created": 1}))
        pool, launcher = make_pool(tmp_path, fake)
        try:
            assert not list(profiles.glob("*/DevToolsActivePort"))
            assert not list(profiles.glob("*/" + pool_mod.PID_FILE))
            assert stranger.poll() is None
            with pool.page("a", prof(pool, "pa")), pool.page("b", prof(pool, "pb")):
                pass
            assert pool.live() == ["a", "b"]
        finally:
            pool.stop()
        assert sorted(launcher.killed) == [1001, 1002]
        assert pool.live() == []
        pool.stop()                                            # 再调一次也没事
        with pytest.raises(BrowserError):
            with pool.page("a", prof(pool, "pa")):
                pass
    finally:
        stranger.kill()
        stranger.wait(10)


@win_only
def test_start_kills_orphan_from_previous_run(tmp_path, fake):
    """上次服务被强杀时留下的浏览器（浏览器的进程号＋创建时间对得上，主人已经不在）：启动时整棵杀掉。"""
    owner_pid, owner_created = dead_identity()
    child = sleeper()
    try:
        created = pool_mod.process_created(child.pid)
        assert created
        prof_dir = tmp_path / "data" / "browser" / "acct-1"
        prof_dir.mkdir(parents=True)
        (prof_dir / pool_mod.PID_FILE).write_text(json.dumps({"pid": child.pid, "created": created,
                                                              "owner_pid": owner_pid, "owner_created": owner_created}))
        pool, launcher = make_pool(tmp_path, fake)
        pool.stop()
        assert child.wait(10) is not None
        assert not (prof_dir / pool_mod.PID_FILE).exists()
    finally:
        if child.poll() is None:
            child.kill()


@win_only
def test_start_skips_browsers_whose_owner_is_alive(tmp_path, fake):
    """主人（开浏览器的 Python）还活着＝那是一个正在运行的池的浏览器：不杀、文件也不动。"""
    profiles = tmp_path / "data" / "browser"
    browser = sleeper()
    try:
        mine = profiles / "acct-1"
        mine.mkdir(parents=True)
        (mine / pool_mod.PID_FILE).write_text(json.dumps({
            "pid": browser.pid, "created": pool_mod.process_created(browser.pid),
            "owner_pid": os.getpid(), "owner_created": pool_mod.process_created(os.getpid())}))
        (mine / "DevToolsActivePort").write_text("9222\n/devtools/browser/live\n")
        stale = profiles / "acct-2"
        stale.mkdir()
        (stale / "DevToolsActivePort").write_text("9223\n/devtools/browser/old\n")
        pool, launcher = make_pool(tmp_path, fake)
        pool.stop()
        assert browser.poll() is None                         # 没被杀
        assert (mine / pool_mod.PID_FILE).exists() and (mine / "DevToolsActivePort").exists()
        assert not (stale / "DevToolsActivePort").exists()    # 别的资料夹照常清理
    finally:
        browser.kill()
        browser.wait(10)


SECOND_POOL = r"""
import sys
from pathlib import Path
from sph_reply.browser import BrowserError, BrowserPool
try:
    BrowserPool({}, Path(sys.argv[1])).start()
    print("started")
except BrowserError as e:
    print("refused", e)
"""


def test_second_pool_on_same_root_refuses_to_start(tmp_path, fake):
    pool, launcher = make_pool(tmp_path, fake)
    other = BrowserPool({"browser": {"call_timeout": 1}}, tmp_path, launcher=FakeLauncher(fake))
    try:
        with pool.page("acct-1", prof(pool, "p1")):
            pass
        with pytest.raises(BrowserError) as info:             # 同一个进程里第二个池
            other.start()
        assert "另一个浏览器池" in str(info.value)
        with pytest.raises(BrowserError):                      # 没启动成功，不能用
            with other.page("acct-1", prof(other, "p1")):
                pass
        out = subprocess.run([sys.executable, "-c", SECOND_POOL, str(tmp_path)], cwd=ROOT, capture_output=True,
                             encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                             timeout=60).stdout                # 另一个进程（例如手动跑命令行）
        assert out.startswith("refused") and "另一个浏览器池" in out
        assert launcher.killed == [] and pool.live() == ["acct-1"]
        with pool.page("acct-1", prof(pool, "p1")) as page:   # 第一个池完全不受影响
            assert page.evaluate("1") == 2
        pool.stop()
        other.start()                                          # 第一个停了之后可以
        with other.page("acct-1", prof(other, "p1")) as page:
            assert page.evaluate("1") == 2
    finally:
        pool.stop()
        other.stop()


JOB_OWNER = r"""
import subprocess, sys, time
from sph_reply.browser import pool
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], stdout=subprocess.DEVNULL)
print(child.pid, pool.bind_to_lifetime(child.pid), flush=True)
time.sleep(60)
"""


@win_only
def test_bind_to_lifetime_kills_child_when_owner_is_killed():
    """作业对象：主人进程被强杀（taskkill /F，不带 /T），放进作业对象的子进程跟着结束。"""
    owner = subprocess.Popen([sys.executable, "-c", JOB_OWNER], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    child_pid = None
    try:
        child_s, bound = owner.stdout.readline().split()
        child_pid = int(child_s)
        assert bound == "True" and pool_mod.process_created(child_pid)
        subprocess.run(["taskkill", "/F", "/PID", str(owner.pid)], capture_output=True)
        owner.wait(10)
        assert wait_until(lambda: pool_mod.process_created(child_pid) is None, 10)
    finally:
        if owner.poll() is None:
            owner.kill()
        if child_pid and pool_mod.process_created(child_pid):
            subprocess.run(["taskkill", "/F", "/PID", str(child_pid)], capture_output=True)
        owner.stdout.close()


# ---------------------------------------------------------------- 真 Chromium 109（可选）

WORKER_UA = """new Promise((resolve, reject) => {
  const w = new Worker(URL.createObjectURL(new Blob(['postMessage(navigator.userAgent)'], {type: 'text/javascript'})));
  w.onmessage = e => resolve(e.data);
  w.onerror = e => reject(new Error('worker ' + e.message));
  setTimeout(() => reject(new Error('worker timeout')), 5000);
})"""
# SharedWorker 是独立的 target，不继承页面上的 UA 改写（Service Worker 同理）：只能靠 --user-agent 启动参数
SHARED_WORKER_UA = """new Promise((resolve, reject) => {
  const src = 'onconnect = e => e.ports[0].postMessage(navigator.userAgent)';
  const w = new SharedWorker(URL.createObjectURL(new Blob([src], {type: 'text/javascript'})));
  w.port.onmessage = e => resolve(e.data);
  w.onerror = () => reject(new Error('shared worker error'));
  setTimeout(() => reject(new Error('shared worker timeout')), 5000);
})"""


class _Echo(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = b"<!doctype html><title>t5</title><p>local</p>"
        if self.path.startswith("/echo"):
            body = json.dumps({"cookie": self.headers.get("Cookie") or "",
                               "al": self.headers.get("Accept-Language") or ""}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _pid_alive(pid: int) -> bool:
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True,
                         text=True).stdout
    return f'"{pid}"' in out


def _chrome_pids_for(profile: Path) -> list[int]:
    ps = ("Get-CimInstance Win32_Process -Filter \"Name = 'chrome.exe'\" | "
          "Where-Object { $_.CommandLine -like '*" + str(profile) + "*' } | ForEach-Object { $_.ProcessId }")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True).stdout
    return [int(x) for x in out.split()]


@real_browser
def test_real_chromium_evaluate_and_screenshot(tmp_path):
    assert LOCAL_CHROMIUM.exists(), LOCAL_CHROMIUM
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Echo)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    pool = BrowserPool({"browser": {"chrome_path": str(LOCAL_CHROMIUM), "call_timeout": 30}}, tmp_path)
    profile = pool.profile_root / "acct-smoke"
    pool.start()
    pids: list[int] = []
    try:
        t0 = time.monotonic()
        with pool.page("acct-smoke", profile) as page:
            started = time.monotonic() - t0
            page.goto("data:text/html;charset=utf-8,<title>t5</title><h1 id=h style='color:red'>你好 109</h1>",
                      wait_seconds=10)
            assert page.evaluate("1+1") == 2
            assert page.evaluate("document.getElementById('h').textContent") == "你好 109"
            assert page.evaluate("new Promise(r => setTimeout(() => r({a: [1, 2]}), 50))",
                                 await_promise=True) == {"a": [1, 2]}
            assert page.url().startswith("data:text/html")
            png = page.screenshot()
            assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) > 1000
            clip = page.screenshot({"x": 0, "y": 0, "width": 50, "height": 40})
            assert clip.startswith(b"\x89PNG")
            assert page.evaluate("navigator.webdriver") is False
            assert page.evaluate("navigator.language") == "zh-CN"
            assert page.evaluate("innerWidth") == 1366

            page.goto(base + "/", wait_seconds=10)
            ua = page.evaluate("navigator.userAgent")
            assert "HeadlessChrome" not in ua and "Chrome/109.0.0.0" in ua
            brands = page.evaluate("navigator.userAgentData.brands.map(b => b.brand)")
            assert "Google Chrome" in brands and "Chromium" in brands
            hints = page.evaluate("navigator.userAgentData.getHighEntropyValues(['fullVersionList', 'platformVersion'])",
                                  await_promise=True)
            assert any(b["version"].startswith("109.0.5414") for b in hints["fullVersionList"])
            assert page.evaluate(WORKER_UA, await_promise=True) == REDUCED_109   # 专用 Worker 跟着页面的改写
            first_worker_ua = page.evaluate(SHARED_WORKER_UA, await_promise=True)
            page.set_cookies([{"name": "sid", "value": "v1", "domain": "127.0.0.1", "path": "/"}])
            got = page.cookies()
            assert any(c["name"] == "sid" and c["value"] == "v1" for c in got)
            page.set_cookies(got)                              # 读出来的 cookie 原样写回去不报错（字段清洗对）
            page.set_cookies([{"name": "keep", "value": "1", "domain": "127.0.0.1", "path": "/",
                               "expires": time.time() + 3600}])
            r = page.fetch(base + "/echo")
            assert r["status"] == 200
            assert json.loads(r["text"]) == {"cookie": "sid=v1; keep=1", "al": "zh-CN,zh;q=0.9"}   # cookie 和语言头都对
            assert page.evaluate("navigator.languages") == ["zh-CN", "zh"]
            r = page.fetch(base + "/echo", method="POST", body="x=1", headers={"X-T": "1"})
            assert r["status"] == 501                          # 本机服务没有 POST：照样拿到状态码
            with pytest.raises(CdpError):                      # 网络错误 → 页面里 fetch 抛异常 → CdpError
                page.fetch("http://127.0.0.1:1/")
            pids.append(pool._entries["acct-smoke"].proc.pid)
        assert pool.live() == ["acct-smoke"]                   # 页面里的错误不会把浏览器关掉
        assert _pid_alive(pids[0])
        running = _chrome_pids_for(profile)
        assert pids[0] in running and len(running) >= 2        # 主进程＋子进程都看得到（下面的检查才有意义）
        assert (profile / pool_mod.PID_FILE).exists()
        # 解压版 Chromium 没有版本号目录：第一次启动时 SharedWorker 里还是 HeadlessChrome；
        # 拿到版本号后缓存，重开时带 --user-agent，SharedWorker 也干净了
        assert "HeadlessChrome" in first_worker_ua
        pool.close("acct-smoke")
        assert not _pid_alive(pids[0])
        with pool.page("acct-smoke", profile) as page:
            page.goto(base + "/", wait_seconds=10)
            worker_ua = page.evaluate(SHARED_WORKER_UA, await_promise=True)
            assert worker_ua == REDUCED_109
            assert page.evaluate("navigator.userAgent") == REDUCED_109
            assert "Google Chrome" in page.evaluate("navigator.userAgentData.brands.map(b => b.brand)")
            # 只记录不断言：被强杀后资料夹里还剩哪些 cookie（会话 cookie 不会留；持久 cookie 可能还没写盘）
            kept = sorted(c["name"] for c in page.cookies() if c.get("domain") == "127.0.0.1")
            pids.append(pool._entries["acct-smoke"].proc.pid)
        print(f"\nreal chromium: start {started:.2f}s pids={pids}\n  shared worker 1st={first_worker_ua!r}"
              f"\n  shared worker 2nd={worker_ua!r}\n  cookies left in profile after kill+restart: {kept}")
    finally:
        pool.stop()
        srv.shutdown()
        srv.server_close()
    assert not any(_pid_alive(p) for p in pids)
    assert _chrome_pids_for(profile) == []                    # 子进程（渲染、GPU…）也都没了
    assert not (profile / pool_mod.PID_FILE).exists()


class _Spa(http.server.BaseHTTPRequestHandler):
    """一个会在加载后自己 fetch 的页面（像单页应用）：跨站（127.0.0.1 → localhost）带自定义头，浏览器会先发预检 OPTIONS。"""

    def do_OPTIONS(self):  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "X-s")
        self.send_header("Access-Control-Max-Age", "0")
        self.end_headers()

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/api/data"):
            body, kind = json.dumps({"code": 0, "msg": "成功"}).encode(), "application/json"
        else:
            api = f"http://localhost:{self.server.server_port}/api/data?x=1"
            body = ("<!doctype html><title>spa</title><script>setTimeout(() => {"
                    f"fetch('{api}', {{headers: {{'X-s': '1'}}}}); fetch('/api/other');"
                    "}, 300)</script>").encode()
            kind = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@real_browser
def test_real_chromium_capture_reads_the_pages_own_fetch(tmp_path):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Spa)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    pool = BrowserPool({"browser": {"chrome_path": str(LOCAL_CHROMIUM), "call_timeout": 30}}, tmp_path)
    pool.start()
    try:
        with pool.page("acct-spa", pool.profile_root / "acct-spa") as page:
            hits = page.capture(base + "/page", ["/api/data"], wait_seconds=10)
        api = f"http://localhost:{srv.server_port}/api/data?x=1"
        assert hits == [{"url": api, "status": 200, "text": '{"code": 0, "msg": "\\u6210\\u529f"}'}]
    finally:
        pool.stop()
        srv.shutdown()


@real_browser
def test_real_chromium_hang_or_crash_is_killed_and_restarted(tmp_path):
    pool = BrowserPool({"browser": {"chrome_path": str(LOCAL_CHROMIUM), "call_timeout": 3}}, tmp_path)
    profile = pool.profile_root / "acct-hang"
    pool.start()
    pids: list[int] = []
    try:
        with pool.page("acct-hang", profile) as page:
            pids.append(pool._entries["acct-hang"].proc.pid)
            t0 = time.monotonic()
            with pytest.raises(BrowserError):
                page.evaluate("while (true) {}")                # 页面卡死
            assert time.monotonic() - t0 < 10
        assert not _pid_alive(pids[0]) and _chrome_pids_for(profile) == []
        with pool.page("acct-hang", profile) as page:          # 下次自动重开，同一个资料夹能用
            assert page.evaluate("6*7") == 42
            pids.append(pool._entries["acct-hang"].proc.pid)
            try:
                page.goto("chrome://crash", wait_seconds=2)    # 渲染进程崩溃
            except BrowserError:
                pass
            assert wait_until(lambda: pool._entries.get("acct-hang") is None
                              or pool._entries["acct-hang"].broken, 5)
        with pool.page("acct-hang", profile) as page:          # 崩溃之后也是下次重开
            assert page.evaluate("6*7") == 42
            pids.append(pool._entries["acct-hang"].proc.pid)
        assert len(set(pids)) == 3 and not _pid_alive(pids[1])
    finally:
        pool.stop()
    assert not any(_pid_alive(p) for p in pids) and _chrome_pids_for(profile) == []


REAL_OWNER = r"""
import sys, time
from pathlib import Path
from sph_reply.browser import BrowserPool
pool = BrowserPool({"browser": {"chrome_path": sys.argv[2]}}, Path(sys.argv[1]))
pool.start()
with pool.page("acct-job", pool.profile_root / "acct-job") as page:
    assert page.evaluate("1+1") == 2
    print(pool._entries["acct-job"].proc.pid, flush=True)
time.sleep(120)
"""


@real_browser
def test_real_chromium_dies_with_killed_owner(tmp_path):
    """开浏览器的 Python 被强杀（taskkill /F，只杀它）：作业对象让 chrome 整棵进程树跟着结束。"""
    profile = tmp_path / "data" / "browser" / "acct-job"
    owner = subprocess.Popen([sys.executable, "-c", REAL_OWNER, str(tmp_path), str(LOCAL_CHROMIUM)], cwd=ROOT,
                             stdout=subprocess.PIPE, text=True)
    pid = None
    try:
        pid = int(owner.stdout.readline())
        running = _chrome_pids_for(profile)
        assert pid in running and len(running) >= 2
        subprocess.run(["taskkill", "/F", "/PID", str(owner.pid)], capture_output=True)
        owner.wait(10)
        assert wait_until(lambda: not _pid_alive(pid) and _chrome_pids_for(profile) == [], 15)
        print(f"\nowner killed; chrome {pid} and {len(running) - 1} children gone")
    finally:
        if owner.poll() is None:
            owner.kill()
        if pid and _pid_alive(pid):
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
        owner.stdout.close()


def test_chrome_debug_port_stays_on_loopback():
    """闸门 ② 裁决：调试端口是随机端口、只绑本机回环；谁也不能加 --remote-debugging-address 把它开到对外。"""
    from sph_reply.browser import pool as pool_mod
    assert "--remote-debugging-port=0" in pool_mod.CHROME_ARGS
    assert not any("remote-debugging-address" in a for a in pool_mod.CHROME_ARGS)


# ---- 点击、插入文字、触发时记请求（小红书客户端要用）

_ACT_PAGE = """<!doctype html><meta charset=utf-8><title>act</title>
<button id=b style="position:absolute;top:20px;left:20px" onclick="window.__t = event.isTrusted">b</button>
<button id=far style="position:absolute;top:3000px;left:20px" onclick="window.__far = true">far</button>
<p id=ed contenteditable=true style="position:absolute;top:80px;left:20px;width:300px;height:30px">&nbsp;</p>
<button id=send style="position:absolute;top:140px;left:20px"
  onclick="fetch('/api/x', {method: 'POST'})">send</button>
<div style="height:3200px"></div>"""


class _Act(http.server.BaseHTTPRequestHandler):
    def _reply(self):
        if self.path.startswith("/api/"):
            body, kind = json.dumps({"ok": True}).encode(), "application/json"
        else:
            body, kind = _ACT_PAGE.encode(), "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _reply  # noqa: N815

    def log_message(self, *args):
        pass


@pytest.fixture
def act_page(tmp_path):
    """开一个真浏览器，打开本地的 _Act 页面，交出 Page。"""
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Act)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    pool = BrowserPool({"browser": {"chrome_path": str(LOCAL_CHROMIUM), "call_timeout": 30}}, tmp_path)
    pool.start()
    try:
        with pool.page("acct-act", pool.profile_root / "acct-act") as page:
            page.goto(f"http://127.0.0.1:{srv.server_port}/page", wait_seconds=10)
            yield page
    finally:
        pool.stop()
        srv.shutdown()
        srv.server_close()


@real_browser
def test_click_dispatches_real_mouse_events(act_page):
    assert act_page.click("document.querySelector('#b')") is True
    assert act_page.evaluate("window.__t") is True          # 是真的鼠标事件，不是 element.click()


@real_browser
def test_click_returns_false_when_element_missing(act_page):
    assert act_page.click("document.querySelector('#nope')") is False
    assert act_page.evaluate("1+1") == 2                    # 找不到元素不会把浏览器弄坏


@real_browser
def test_click_scrolls_offscreen_element_into_view(act_page):
    assert act_page.click("document.querySelector('#far')") is True
    assert act_page.evaluate("window.__far") is True


@real_browser
def test_insert_text_into_contenteditable_keeps_emoji(act_page):
    act_page.evaluate("document.querySelector('#ed').innerText = ''")
    act_page.click("document.querySelector('#ed')")
    act_page.insert_text("好的😊 谢谢")
    assert act_page.evaluate("document.querySelector('#ed').innerText") == "好的😊 谢谢"


@real_browser
def test_click_capture_records_request_fired_by_click(act_page):
    hits = act_page.click_capture("document.querySelector('#send')", ["/api/x"], 5)
    assert len(hits) == 1 and hits[0]["status"] == 200 and '"ok"' in hits[0]["text"]


@real_browser
def test_click_capture_returns_none_when_element_missing(act_page):
    assert act_page.click_capture("document.querySelector('#nope')", ["/api/x"], 2) is None


@real_browser
def test_eval_capture_records_request_fired_by_script(act_page):
    from urllib.parse import urlsplit
    hits = act_page.eval_capture("fetch('/api/y').then(() => 1)", ["/api/y"], 5)
    assert [urlsplit(h["url"]).path for h in hits] == ["/api/y"]


def test_page_records_requests_sent_but_never_answered(tmp_path, fake):
    """名单里的路径，页面发出了请求但没收到响应（失败或一直没回）：返回值照旧不含它们，
    另记在 page.unanswered（路径＋失败原因）；预检、别的标签页、收到响应的都不算。每次记录前清空。"""
    url = "https://api.xiaoheihe.cn/bbs/app/comment/create?x=1"
    fake.results["Page.navigate"] = {"frameId": "F1"}
    fake.events["Page.navigate"] = [
        {"method": "Network.requestWillBeSent", "sessionId": "S1", "params": {
            "requestId": "P1", "request": {"url": url, "method": "OPTIONS"}}},
        {"method": "Network.requestWillBeSent", "sessionId": "S1", "params": {
            "requestId": "R1", "request": {"url": url, "method": "POST", "postData": "a=1"}}},
        {"method": "Network.loadingFailed", "sessionId": "S1", "params": {
            "requestId": "R1", "errorText": "net::ERR_TIMED_OUT", "canceled": False}},
        {"method": "Network.requestWillBeSent", "sessionId": "S1", "params": {
            "requestId": "R2", "request": {"url": url, "method": "POST"}}},
        {"method": "Network.requestWillBeSent", "sessionId": "OTHER", "params": {
            "requestId": "R3", "request": {"url": url, "method": "POST"}}},
        {"method": "Network.requestWillBeSent", "sessionId": "S1", "params": {
            "requestId": "R4", "request": {"url": "https://api.xiaoheihe.cn/other", "method": "GET"}}},
    ]
    pool, _ = make_pool(tmp_path, fake, call_timeout=5)
    try:
        with pool.page("acct-1", prof(pool, "p1")) as page:
            assert page.unanswered == []
            hits = page.capture("https://www.xiaoheihe.cn/app/bbs/link/1", ["/bbs/app/comment/create"],
                                wait_seconds=1)
            assert hits == []
            assert page.unanswered == [{"path": "/bbs/app/comment/create", "failed": "net::ERR_TIMED_OUT"},
                                       {"path": "/bbs/app/comment/create", "failed": ""}]
            fake.events["Page.navigate"] = []
            page.capture("https://www.xiaoheihe.cn/app/bbs/link/1", ["/bbs/app/comment/create"], wait_seconds=0.3)
            assert page.unanswered == []
    finally:
        pool.stop()


def test_mouse_path_replays_press_moves_release_with_timing(tmp_path, fake):
    """人工过验证：按下—移动…—松开，按 t 的间隔发；一个点就是单击。另有 JPEG 截图和画面宽高。"""
    fake.results["Runtime.evaluate"] = {"result": {"type": "object", "value": {"w": 1280, "h": 720}}}
    fake.results["Page.captureScreenshot"] = {"data": base64.b64encode(b"\xff\xd8jpg").decode()}
    pool, _ = make_pool(tmp_path, fake, call_timeout=5)
    try:
        with pool.page("acct-1", prof(pool, "p1")) as page:
            t0 = time.monotonic()
            assert page.mouse_path([{"x": 10, "y": 20, "t": 0}, {"x": 30, "y": 21, "t": 150},
                                    {"x": 60, "y": 22, "t": 300}]) == 3
            assert time.monotonic() - t0 >= 0.28                     # 照原来的时间间隔发
            assert page.mouse_path([{"x": 5, "y": 6, "t": 0}]) == 1
            assert page.mouse_path([]) == 0
            assert page.viewport() == {"width": 1280, "height": 720}
            assert page.screenshot(fmt="jpeg", quality=60) == b"\xff\xd8jpg"
        ev = [(m["params"]["type"], m["params"]["x"], m["params"].get("buttons"))
              for m in fake.received if m["method"] == "Input.dispatchMouseEvent"]
        assert ev == [("mouseMoved", 10, None), ("mousePressed", 10, 1), ("mouseMoved", 30, 1), ("mouseMoved", 60, 1),
                      ("mouseReleased", 60, 0),
                      ("mouseMoved", 5, None), ("mousePressed", 5, 1), ("mouseReleased", 5, 0)]
        shot = [m for m in fake.received if m["method"] == "Page.captureScreenshot"][-1]
        assert shot["params"] == {"format": "jpeg", "quality": 60}
    finally:
        pool.stop()


@real_browser
def test_mouse_path_drags_a_real_slider(act_page):
    act_page.evaluate("""(() => { document.body.insertAdjacentHTML('beforeend',
      '<div id=knob style="position:fixed;left:20px;top:300px;width:40px;height:40px;background:#888"></div>');
      const k = document.querySelector('#knob'); let down = false, sx = 0; window.__moved = 0;
      k.addEventListener('mousedown', e => { down = e.isTrusted; sx = e.clientX; });
      document.addEventListener('mousemove', e => { if (down && e.buttons === 1) window.__moved = e.clientX - sx; });
      document.addEventListener('mouseup', () => { down = false; }); return true; })()""")
    pts = [{"x": 40 + i * 10, "y": 320, "t": i * 20} for i in range(11)]
    assert act_page.mouse_path(pts) == 11
    assert act_page.evaluate("window.__moved") == 100
    vp = act_page.viewport()
    assert vp["width"] > 0 and vp["height"] > 0
    assert act_page.screenshot(fmt="jpeg", quality=50)[:2] == b"\xff\xd8"
