"""任务循环：心跳、向平台要任务、经页面通道执行、上报结果。"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import material, wechat
from .bridge import PageBridge, PageError, PageTimeout
from .guard import LocalGuard
from .paths import data_dir
from .platform import PlatformClient, PlatformError, Unauthorized
from .version import package_version

HEARTBEAT_SECONDS = 30
CERT_POLL_SECONDS = 10
CERT_REFRESH_SECONDS = 60
CERT_OK = "证书已信任，开始工作。之前已经开着的视频号窗口请关掉重开。"
CERT_HINT = "证书还没信任：请双击小助手文件夹里的『准备环境.cmd』，在弹出的窗口里点『是』。信任后会自动开始。"
RETRY_SECONDS = 15
IDLE_MIN, IDLE_MAX, IDLE_DEFAULT = 5, 300, 30
REPORT_TRIES = 3
RISK_WORDS = ("频繁", "受限", "限制", "风险")
VIDEO_KEYS = ("object_id", "nonce_id", "description", "published_at", "comment_count", "like_count")
MAX_VIDEOS = 1000                   # h8：平台按博主设的「已有视频」条数给 max_videos（「全部」是 1000）
DESCRIPTION_MAX = 2000              # 上报前把视频描述截到这么多字（平台也截到 2000），1000 条也不会撑破平台 8 MB 的上限
FIRST_PAGE_MAX_VIDEOS = 50          # 任务里没有 max_videos（旧平台）：只读第一页，旧平台的接口最多收 50 条
# 扫描（h8）会往后翻主页：页面那边 120 秒后不再开始读新的一页，正在读的一页最多再 20 秒，最坏约 140 秒；
# 再加最多 60 秒等页面来领（后台窗口的计时器会被降频），留 20 秒余量
SCAN_TIMEOUT = 220
MAX_ACCOUNTS = 30
DEFAULT_PER_DAY = 20
# 发评论（h10）：bridge 的总超时从入队算起，里面含最多 60 秒的领取窗口（页面在后台时计时器会被降频）。
# 页面发评论前要拿这条视频的 session_buffer：主页缓存里 10 分钟内记下的直接用；否则读评论详情（本窗口有详情模板时），
# 再在博主主页里找——任务给了发布时间就从缓存里最可能含它的那一页开始，没给从第 1 页，按 last_buffer 往后翻，
# 最多 70 页、两页之间停约 1 秒，从开始找算 100 秒后不再开始读新的一页（正在读的一页最多再 20 秒）。
# 页面那边最坏：读自己身份 20 + 找视频 100 + 正在读的一页 20 = 140 秒，加 60 秒领取窗口是 200 秒，剩约 40 秒给发评论本身。
# 发评论 240 + 核对 150 + 上报重试最多约 70 秒 = 460 秒，仍小于平台把「发送中」记成「结果未确认」的 600 秒
POST_TIMEOUT = 240
# 核对（h8）会先等约 3 秒、按页往下翻、没找到再等约 8 秒重读一遍。页面那边最坏约 65 秒：45 秒后不再发新的读请求，
# 再加正在读的一页 20 秒。核对通常复用发评论时刚拿到的上下文；本窗口没有、要重新找视频时（h10，同上的找法），
# 找视频从核对开始算、45 − 3 秒后不再开始读主页新的一页，最坏约 62 秒就报错，所以不用跟着发评论放宽。
# 加 60 秒领取窗口是 125 秒，留 25 秒余量
VERIFY_TIMEOUT = 150
SEARCH_TIMEOUT = 90                 # 读当前打开的博主：领取窗口 60 秒，再留执行时间
# 收集素材在工作线程里跑；线程没法从外面取消，collect 自己有更短的总期限（material.COLLECT_DEADLINE）和取消信号。
# h8 长视频：collect 最长 720 + 60 秒，这里等 840 秒；平台 1200 秒没交回才退回，留出上传的时间
MATERIAL_TIMEOUT = 840
MATERIAL_DIR = "material-tmp"       # %LOCALAPPDATA%\sph-helper\material-tmp：下载的视频、图片，用完就删
LAUNCHER = "启动小助手.cmd"
INSTALL_DIR_MAX = 260


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def _is_risk(text: str) -> bool:
    return any(w in text for w in RISK_WORDS)


def _max_videos(task: dict[str, Any]) -> int:
    """平台要读多少条视频（h8）：正整数，最多 MAX_VIDEOS；没给、写错（旧平台）是 0，只读主页第一页。"""
    raw = task.get("max_videos")
    if isinstance(raw, bool):
        return 0
    try:
        n = int(raw)
    except (TypeError, ValueError, OverflowError):      # OverflowError：int(float("inf"))
        return 0
    return min(n, MAX_VIDEOS) if n > 0 else 0


def _unverified_detail(data: dict[str, Any]) -> str:
    """核对读完了但没找到自己的评论：「评论区前 N 页没读到」；页面提前停下（某页读取出错、用时到了）时括号里带原因。"""
    pages, note = data.get("pages"), data.get("note")
    head = f"评论区前 {pages} 页没读到" if type(pages) is int and pages > 0 else "评论区没读到"
    return f"{head}（{note.strip()}）" if isinstance(note, str) and note.strip() else head


def install_dir(package_dir: Path | None = None) -> str:
    """小助手所在文件夹的绝对路径（心跳带给平台，告诉使用者小助手放在哪）。

    安装包解压后代码在「<文件夹>/app/sph_helper」，「启动小助手.cmd」在 <文件夹> 这一层，所以取再上一层；
    从源码运行时代码在「helper/sph_helper」，取 helper 这一层。最多 260 个字符（超出截断并以「…」结尾）。"""
    pkg = Path(package_dir) if package_dir is not None else Path(os.path.abspath(__file__)).parent
    root = pkg.parent
    if root.name.lower() == "app" and any((root.parent / m).exists() for m in (LAUNCHER, "runtime", "VERSION")):
        root = root.parent
    text = str(root)
    return text if len(text) <= INSTALL_DIR_MAX else text[:INSTALL_DIR_MAX - 1] + "…"


class _ThreadBridge:
    """给工作线程里的 material.collect 用的同步页面通道：命令交回事件循环里的 PageBridge 执行，线程这边等结果。
    取消信号一来（超时、小助手停止）就不再等。"""

    def __init__(self, bridge: PageBridge, loop: asyncio.AbstractEventLoop, cancel: threading.Event) -> None:
        self.bridge, self.loop, self.cancel = bridge, loop, cancel

    def call(self, action: str, params: dict[str, Any], timeout: float = 60) -> dict[str, Any]:
        if self.cancel.is_set():
            raise PageTimeout(f"小助手正在停止，没有执行：{action}")
        coro = self.bridge.call(action, params, timeout=timeout)
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        except RuntimeError:                              # 事件循环已经关了（小助手在退出）
            coro.close()
            raise PageTimeout(f"小助手正在停止，没有执行：{action}") from None
        give_up = time.monotonic() + timeout + 5
        while True:
            try:
                return fut.result(0.2)
            except TimeoutError:
                if fut.done():
                    raise
                if self.cancel.is_set() or time.monotonic() > give_up:
                    fut.cancel()
                    raise PageTimeout(f"页面 {timeout:g} 秒内没有回应：{action}") from None


def _forget(fut: "asyncio.Future[Any]") -> None:
    """超时后不再等的收集任务：结果和异常都丢掉（取一次异常，免得退出时报「异常没人取」）。"""
    if not fut.cancelled():
        fut.exception()


class Runner:
    def __init__(self, client: PlatformClient, bridge: PageBridge, guard: LocalGuard,
                 clock: Callable[[], float] = time.time, *, detect: Callable[[], dict[str, Any]] = wechat.detect,
                 version: str | None = None, cert_check: Callable[[], bool] = lambda: True,
                 material_dir: Path | None = None, collect: Callable[..., dict[str, Any]] | None = None,
                 session: Any = None) -> None:
        self.client, self.bridge, self.guard, self.clock = client, bridge, guard, clock
        self.detect, self.cert_check = detect, cert_check
        self.version = version if version is not None else package_version()
        self.install_dir = install_dir()
        self.material_dir = material_dir                  # 不给就用 %LOCALAPPDATA%\sph-helper\material-tmp
        self.collect = collect or material.collect
        self.session = session                            # 下载用的 opener；不给就每次新建一个不走系统代理的
        self._cert_value: bool | None = None
        self._cert_at = 0.0
        self.limits: dict[str, Any] = {}
        self.unauthorized = False
        self._stop = asyncio.Event()

    # ---- 心跳 ----

    async def _cert_state(self) -> bool:
        """证书是否已信任：缓存，每 60 秒才真正查一次（查询要起子进程，放到线程里）。"""
        now = time.monotonic()
        if self._cert_value is None or now - self._cert_at >= CERT_REFRESH_SECONDS:
            self._cert_value = bool(await asyncio.to_thread(self.cert_check))
            self._cert_at = now
        return self._cert_value

    async def wait_until_cert(self, stop: asyncio.Event, poll: float = CERT_POLL_SECONDS) -> bool:
        """证书还没信任时不启动代理：每轮重新查，同时照常发心跳（cert_trusted=False）让平台看得到。
        信任了返回 True；stop 被设置（Ctrl+C、被移除配对）返回 False。"""
        hinted = False
        while not stop.is_set():
            trusted = bool(await asyncio.to_thread(self.cert_check))
            self._cert_value, self._cert_at = trusted, time.monotonic()
            if trusted:
                if hinted:
                    print(CERT_OK, flush=True)
                return True
            if not hinted:
                print(CERT_HINT, flush=True)
                hinted = True
            try:
                await self.heartbeat(page_ready=False)
            except Unauthorized:
                self._lost_auth(stop)
                return False
            except PlatformError as exc:
                log(f"心跳失败：{exc}")
            except Exception as exc:
                log(f"心跳出错：{exc}")
            await self._nap(stop, poll)
        return False

    async def heartbeat(self, page_ready: bool | None = None) -> None:
        info_page = self.bridge.self_info or {}
        wx = await asyncio.to_thread(self.detect)
        info = {
            "wx_nickname": str(info_page.get("nickname") or ""),
            "wx_username": str(info_page.get("username") or ""),
            "version": self.version,
            "page_ready": bool(self.bridge.page_ready) if page_ready is None else page_ready,
            "wechat_running": bool(wx.get("running")),
            "wechat_version": str(wx.get("version") or ""),
            "self_username": str(info_page.get("username") or ""),
            "cert_trusted": await self._cert_state(),
            "comment_ready": bool(self.bridge.comment_ready) if page_ready is None else False,
            "install_dir": self.install_dir,              # 旧平台不认这个字段，会忽略
        }
        reply = await asyncio.to_thread(self.client.heartbeat, info)
        if isinstance(reply, dict) and isinstance(reply.get("limits"), dict):
            self.limits = reply["limits"]

    async def _heartbeat_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.heartbeat()
            except Unauthorized:
                self._lost_auth(stop)
                return
            except PlatformError as exc:
                log(f"心跳失败：{exc}")
            except Exception as exc:                      # 本机检测等意外错误不能让心跳停掉
                log(f"心跳出错：{exc}")
            await self._nap(stop, HEARTBEAT_SECONDS)

    def _lost_auth(self, stop: asyncio.Event) -> None:
        if not self.unauthorized:
            print("需要重新配对：小助手已被移除或令牌失效。请在平台生成新的配对码，再运行 "
                  "python -m sph_helper pair <平台地址> <配对码>", flush=True)
        self.unauthorized = True
        stop.set()

    async def _nap(self, stop: asyncio.Event, seconds: float) -> None:
        try:
            await asyncio.wait_for(stop.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    # ---- 主循环 ----

    def _tmp_root(self) -> Path:
        return self.material_dir if self.material_dir is not None else data_dir() / MATERIAL_DIR

    def _clean_material_tmp(self) -> None:
        """启动时清掉 material-tmp 里以前（崩溃、断电）留下的临时目录，博主的视频不能长期留在使用者电脑上。
        这时还没有正在收集的任务，所以不看新旧全清；出错只记一条日志，不挡启动。"""
        try:
            material.clean_stale(self._tmp_root(), max_age=0)
        except Exception as exc:
            log(f"清理素材临时目录出错，下次收集时再清：{type(exc).__name__}")

    async def run(self, stop: asyncio.Event) -> None:
        self._stop = stop
        await asyncio.to_thread(self._clean_material_tmp)
        beat = asyncio.create_task(self._heartbeat_loop(stop))
        try:
            while not stop.is_set():
                try:
                    wait = await self.step()
                except Unauthorized:
                    self._lost_auth(stop)
                    break
                except PlatformError as exc:
                    log(f"和平台通信失败，稍后重试：{exc}")
                    wait = RETRY_SECONDS
                except Exception as exc:                  # 意外错误：记下来，退避后继续，不让小助手悄悄退出
                    log(f"处理任务时出了意外错误，{RETRY_SECONDS} 秒后继续：{type(exc).__name__}: {exc}")
                    wait = RETRY_SECONDS
                if wait:
                    await self._nap(stop, wait)
        finally:
            stop.set()
            await beat

    async def step(self) -> float:
        """取一个任务并处理。返回接下来要等的秒数（刚做完事返回 0）。"""
        task = await asyncio.to_thread(self.client.next)
        kind = task.get("kind")
        if kind == "comment":
            await self._comment(task)
        elif kind == "scan":
            await self._scan(task)
        elif kind == "search":
            await self._search(task)
        elif kind == "material":
            await self._material(task)
        else:
            try:
                wait = float(task.get("wait"))
            except (TypeError, ValueError):
                wait = IDLE_DEFAULT
            if wait != wait:                                # NaN
                wait = IDLE_DEFAULT
            if task.get("why"):
                log(f"暂无任务：{task['why']}")
            return max(IDLE_MIN, min(IDLE_MAX, wait))
        return 0

    async def _report(self, fn: Callable[..., Any], *args: Any, **kw: Any) -> bool:
        """上报结果：网络抖动、5xx 重试几次；4xx 是我们这边的问题，重试也没用，记下就算；令牌失效照常抛出。

        返回平台是否收下了：收下 True；拒收（4xx）或重试用完 False。"""
        for attempt in range(REPORT_TRIES):
            try:
                await asyncio.to_thread(fn, *args, **kw)
                return True
            except Unauthorized:
                raise
            except PlatformError as exc:
                if 400 <= exc.status < 500:
                    log(f"平台拒收了这条上报（{exc.status}），不再重试：{exc}")
                    return False
                log(f"上报失败（第 {attempt + 1} 次）：{exc}")
                if attempt + 1 < REPORT_TRIES:
                    await self._nap(self._stop, 5)
        return False

    def _per_day(self) -> int:
        try:
            return int(self.limits.get("per_day") or DEFAULT_PER_DAY)
        except (TypeError, ValueError):
            return DEFAULT_PER_DAY

    def _record(self) -> None:
        try:
            self.guard.record()
        except Exception as exc:                          # 磁盘错误不能挡住结果上报
            log(f"写本机发送记录失败：{exc}")

    @staticmethod
    def _int(task: dict[str, Any], key: str) -> int | None:
        try:
            return int(task[key])
        except (KeyError, TypeError, ValueError):
            log(f"平台给的任务缺少或写错了 {key}，已跳过：{task.get('kind')}")
            return None

    # ---- 评论 ----

    async def _comment(self, task: dict[str, Any]) -> None:
        cid = self._int(task, "comment_id")
        if cid is None:
            return
        video = task.get("video") if isinstance(task.get("video"), dict) else {}
        blogger = task.get("blogger") if isinstance(task.get("blogger"), dict) else {}
        if not self.guard.allow(self._per_day()):
            log("本机已达每日上限，这条评论不发。")
            await self._report(self.client.report_comment, cid, "failed", "本机已达每日上限")
            return
        params = {"object_id": video.get("object_id", ""), "nonce_id": video.get("nonce_id", ""),
                  "content": task.get("content", ""), "username": blogger.get("username", "")}
        published = material.published_at(video.get("published_at"))
        if published:                                       # 平台给；旧平台不给就不传，页面照旧从主页第 1 页找
            params["published_at"] = published              # 发评论、核对都带（核对的 params 由这份展开）
        reply = task.get("reply") if isinstance(task.get("reply"), dict) else {}
        reply_id = str(reply.get("comment_id") or "").strip()
        if reply_id:                                        # 回复热评（h11）：发评论、核对都带被回复的热评编号；没有就照旧发一级评论
            params["reply_comment_id"] = reply_id
        try:
            posted = await self.bridge.call("post_comment", params, timeout=POST_TIMEOUT)
        except PageTimeout as exc:
            self._record()                                  # 可能已经发出去了，保守计入
            await self._report(self.client.report_comment, cid, "unknown", str(exc))
            return
        except PageError as exc:
            text = str(exc)
            not_sent = bool(getattr(exc, "not_sent", False))
            if not not_sent:
                self._record()                              # 页面没说「没发出」：可能已发出，保守计入
            outcome = "risk" if _is_risk(text) else ("failed" if not_sent else "unknown")
            await self._report(self.client.report_comment, cid, outcome, text)
            return
        except Exception as exc:
            self._record()
            await self._report(self.client.report_comment, cid, "unknown", f"小助手出错：{exc}")
            return
        self._record()
        verified, detail = False, ""
        verify_params = {**params, "sent_at": int(self.clock())}
        sent_id = str(posted.get("comment_id") or "").strip() if reply_id and isinstance(posted, dict) else ""
        if sent_id:                                         # 发回复的返回里有这条的编号：核对时在楼中楼里也按编号找
            verify_params["sent_comment_id"] = sent_id
        try:
            data = await self.bridge.call("verify_comment", verify_params, timeout=VERIFY_TIMEOUT)
            verified = bool(data.get("found"))
            if not verified:
                detail = _unverified_detail(data)
        except Exception as exc:                            # 核对不了就按「已发送未核对」报，评论已经发出
            detail = f"核对出错：{str(exc) or type(exc).__name__}"
        await self._report(self.client.report_comment, cid, "sent" if verified else "sent_unverified", detail)
        log(f"评论 {cid} 已发送（{'已核对' if verified else '未能核对：' + detail}）")

    # ---- 看主页 ----

    async def _scan(self, task: dict[str, Any]) -> None:
        bid = self._int(task, "blogger_id")
        if bid is None:
            return
        want = _max_videos(task)
        params: dict[str, Any] = {"username": task.get("username", "")}
        if want:
            params["max_videos"] = want
        try:
            data = await self.bridge.call("user_videos", params, timeout=SCAN_TIMEOUT)
        except (PageError, PageTimeout) as exc:
            text = str(exc)
            await self._report(self.client.report_scan, blogger_id=bid, ok=False, videos=[], error=text,
                               risk=isinstance(exc, PageError) and _is_risk(text))
            return
        except Exception as exc:
            await self._report(self.client.report_scan, blogger_id=bid, ok=False, videos=[],
                               error=f"小助手出错：{exc}", risk=False)
            return
        # 页面往后翻到第 n 页（n ≥ 2）出错时不报错，带回前面读到的视频和 stopped（哪一页出错、服务器原文）。
        # 原文像风控就照旧整次报风控（暂停优先）；否则先报读到的，下次扫描再接着读
        stopped = data.get("stopped")
        stopped = stopped.strip() if isinstance(stopped, str) else ""
        if stopped and _is_risk(stopped):
            await self._report(self.client.report_scan, blogger_id=bid, ok=False, videos=[], error=stopped, risk=True)
            return
        raw = data.get("videos")
        valid = [{k: v[k] for k in VIDEO_KEYS if k in v} for v in (raw if isinstance(raw, list) else [])
                 if isinstance(v, dict) and v.get("object_id")]              # 没有 object_id 会让整批被拒
        for v in valid:
            if isinstance(v.get("description"), str):
                v["description"] = v["description"][:DESCRIPTION_MAX]
        limit = want or FIRST_PAGE_MAX_VIDEOS
        videos = valid[:limit]
        # 确实翻到底、而且一条没少报才是 true；旧平台不认这个字段，会忽略
        reached_end = not stopped and data.get("reached_end") is True and len(valid) <= limit
        await self._report(self.client.report_scan, blogger_id=bid, ok=True, videos=videos, error="", risk=False,
                           reached_end=reached_end)
        if stopped:
            log(f"博主 {bid} 主页没翻完，先报读到的 {len(videos)} 个视频（{stopped}）")
        else:
            log(f"博主 {bid} 主页看完了，{len(videos)} 个视频{'（已翻到底）' if reached_end else ''}")

    # ---- 搜索 ----

    async def _search(self, task: dict[str, Any]) -> None:
        if not task.get("search_id"):
            log("平台给的搜索任务缺少 search_id，已跳过")
            return
        sid = str(task["search_id"])
        try:
            data = await self.bridge.call("search", {"query": str(task.get("query") or "")}, timeout=SEARCH_TIMEOUT)
        except Exception as exc:
            await self._report(self.client.report_search, sid, [], str(exc))
            return
        raw = data.get("accounts")
        accounts = [{"username": str(a.get("username") or ""), "nickname": str(a.get("nickname") or "")}
                    for a in (raw if isinstance(raw, list) else []) if isinstance(a, dict)][:MAX_ACCOUNTS]
        await self._report(self.client.report_search, sid, accounts, "")

    # ---- 收集素材（读懂视频再评论） ----

    async def _material(self, task: dict[str, Any]) -> None:
        vid = self._int(task, "video_id")
        if vid is None:
            return
        cancel = threading.Event()
        page = _ThreadBridge(self.bridge, asyncio.get_running_loop(), cancel)
        tmp_root = self._tmp_root()
        session =self.session if self.session is not None else material.new_session()
        log(f"开始收集视频 {vid} 的素材")
        job = asyncio.ensure_future(asyncio.to_thread(self.collect, task, page, session, tmp_root, cancel=cancel))
        job.add_done_callback(_forget)
        stopper = asyncio.ensure_future(self._stop.wait())
        try:
            await asyncio.wait({job, stopper}, timeout=MATERIAL_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopper.cancel()
            if not job.done():
                cancel.set()                              # 线程不会被取消：给它信号，让它自己收尾、删临时目录
        if job.done() and not job.cancelled():
            exc = job.exception()
            if exc is None:
                body = job.result()
            else:                                         # 不带异常原文：里面可能有地址
                body = material.failed_body(vid, f"小助手出错（{type(exc).__name__}），素材没收集到")
        elif self._stop.is_set():
            body = material.failed_body(vid, "小助手正在停止，素材没收集完")
        else:
            body = material.failed_body(vid, f"收集素材超过 {MATERIAL_TIMEOUT:g} 秒，没有完成")
        if await self._report(self.client.report_material, **body):
            log(f"视频 {vid} 的素材已上报：{material.summary(body)}")
        else:                                             # 平台拒收或重试用完：不能写「已上报」
            log(f"视频 {vid} 的素材上报没成功（平台拒收或重试用完，原因见上一条日志）：{material.summary(body)}")
