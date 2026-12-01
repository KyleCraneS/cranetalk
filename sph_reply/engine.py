"""后台引擎：定时同步、按时发送、保活、登录流程，并给界面提供状态。

线程模型：一个后台线程每秒调用一次 tick；网页请求在别的线程里调用人工操作。
self.lock 保护「访问微信后台」和「检查状态后发送」这两类操作，保证同一条评论不会被发两次。
AI 拟稿不拿这把锁（可能很慢），靠数据库的条件更新避免盖掉使用者的操作。

少打库：每秒的 tick 只有「被叫醒」（wake：同步／拟稿完成、人点了批准或恢复、刚发完一条）
或「距上次查已满 DUE_CHECK_EVERY 秒」才查一次发送队列，到点的回复最多晚这么几秒发出。
线上每个号一条线程时，第一次同步和之后每次同步的时间加 0 到 min(间隔 × 2/3, SYNC_JITTER_MAX) 秒的随机偏移，
几十个号不会挤在同一秒同步（默认 15 秒一轮：每轮隔 15–25 秒）。
"""
from __future__ import annotations

import collections
import hashlib
import io
import json
import logging
import random
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import comment_images, generator, limiter, notify, service
from .client import AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, RiskControl
from .config import merge_config
from .platforms.caps import PLATFORM_CAPS
from .service import ActionError
from .store import Store

log = logging.getLogger("sph_reply.engine")
AUTO: Any = object()
FULL_REFRESH_EVERY = 6     # 每 6 轮同步强制把所有作品的评论重拉一遍……
FULL_REFRESH_SECONDS = 360  # ……而且两次至少隔这么多秒的同步间隔：15 秒一轮时是 24 轮，不随同步变勤而变勤
MIN_SYNC_SECONDS = 10       # 同步间隔下限：配置文件里写了更小的数也按这个算，不能每秒都去平台后台
PAGE_SYNC_MIN_SECONDS = 60  # 用页面读评论的平台（小红书）的同步间隔下限：每轮都要在服务器浏览器里开页面，配置里硬写更小的也按这个算
PAGE_FULL_REFRESH_SECONDS = 1800    # 用页面读评论的平台全量（每篇笔记都开页面重读）至少隔 30 分钟：60 秒一轮是 30 轮一次
RESUME_GRACE = 60           # 恢复自动发送后，过期的回复延后这么多秒再发
FAIL_LIMIT = 3              # 连续发送失败这么多次就自动暂停
RETRY_AFTER = 60            # 同步失败后隔这么多秒再试（不等满一个同步间隔）
DUE_CHECK_EVERY = 5         # 没被叫醒时，最多隔这么多秒查一次「有没有到点要发的」
SYNC_JITTER_MAX = 60        # 同步时间错开：每次加 0 到 min(同步间隔 × 2/3, 这么多秒) 的随机秒数
SESSION_SAVE_EVERY = 600    # 平台刷新过的登录凭证最多隔这么多秒比一次、变了才存回库
LOGIN_EXPIRED = "登录已失效，请重新扫码"
MANAGED_ELSEWHERE = "另一个程序正在管理这个账号"
LOGIN_EXPIRED_REASON = "登录已过期，请重新扫码"       # 写进账号的 invalid_reason（异常没带更具体的平台原因时）


def make_qr(url: str) -> bytes:
    import qrcode
    image = qrcode.make(url, border=2, box_size=8)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


class Engine:
    def __init__(self, store: Store, file_cfg: dict[str, Any], *,
                 client: Any = None,
                 client_factory: Callable[[], Any] | None = None,
                 completer: Any = AUTO,
                 clock: Callable[[], float] = time.time,
                 rng: random.Random | None = None,
                 demo: bool = False,
                 sync_interval: int | None = None,
                 start_paused: bool = False,
                 notifier: Callable[[str, str], None] | None = None,
                 spawn: Callable[[Callable[[], None]], None] | None = None,
                 account: dict[str, Any] | None = None,
                 config_source: Callable[[], dict[str, Any]] | None = None,
                 can_run: Callable[[], bool] | None = None,
                 jitter_rng: random.Random | None = None,
                 session_saver: Callable[[dict[str, Any]], Any] | None = None) -> None:
        """多账号时（AccountManager）另外给三样，不给就和单账号时一模一样：
        account 是这个引擎管的账号资料；config_source 返回这个账号合并后的设置；
        can_run 回答「现在是不是由我管这个账号」（持有租约）——为假时不同步、不发送、不碰微信后台。
        jitter_rng：同步时间错开用的随机源（测试给固定种子的）。不给的话，start(run_thread=True)
        （线上每个号一条线程）时自己建一个；不开线程、手动 tick 的（测试、命令行）不错开，时间点和以前一样。
        session_saver：把客户端 export_session() 的登录状态存回库（多账号时给）；访问成功之后、变了才调。
        """
        self.store = store
        self.file_cfg = file_cfg
        self.client = client
        self.client_factory = client_factory
        self.completer = generator.make_completer(file_cfg["ai"]) if completer is AUTO else completer
        self.clock = clock
        self.rng = rng or random.Random()
        self.demo = demo
        self.sync_interval = sync_interval
        self.notifier = notifier or notify.send_webhook
        self._spawn = spawn or (lambda fn: threading.Thread(target=fn, daemon=True).start())
        self.account = account
        self.config_source = config_source
        self.can_run = can_run
        self.session_saver = session_saver
        # 评论里的图片、贴纸同步时存一份（平台的图片地址几个小时就过期）：多账号、不是演示、目录是绝对路径
        # （cli 按项目文件夹算好）时才存；测试、命令行的相对路径不往当前文件夹里写
        img_dir = str((file_cfg.get("comment_images") or {}).get("dir") or "")
        self.images: Any = (comment_images.Keeper(Path(img_dir), int(account["id"]))
                            if account is not None and not demo and img_dir and Path(img_dir).is_absolute() else None)
        self._session_check_at = 0              # 到这个时间才再比一次登录凭证
        self._session_digest = ""               # 上次存回库的登录状态的摘要（只在内存，不含凭证本身）

        self.lock = threading.RLock()
        self.login_required = False
        self._paused = bool(start_paused or store.get_setting("paused", False))
        self.risk_held = False      # 平台要求过验证：人点「恢复」之前，不同步、不保活、不发送（不自动重试）
        self.syncing = False
        self.last_sync_at = 0
        self.next_sync_at = 0
        self.last_contact = 0       # 上次成功访问微信后台的时间
        self.next_send_at = 0.0
        self.cycle = 0
        self.last_error = ""
        self.blocked = ""           # 现在为什么不自动发（达到上限）
        self.fail_streak = 0
        self._busy_logged_at = -10**9           # 上次写「浏览器正忙」事件的时间
        # 启动或重新登录之后，要先成功同步一次才允许自动发送：
        # 断线期间使用者可能已经在手机上回过某些评论，不同步就发会回第二次。
        self.synced_ok = False
        self.unverified: set[str] = set()       # 上次同步没拉到评论的作品：它们下面的回复先不发
        self._attempts: dict[str, int] = {}     # 每条评论尝试发送过几次（防止排队的人工发送重复发）
        self._unrecorded: list[int] = []        # 发出去了但没记进数据库的回复的时间，也要算进限速
        self._gen = 0                           # 每次重新登录加一：登录前开始的同步结果作废
        self._notes: collections.deque[str] = collections.deque(maxlen=100)    # 别的线程交回来、待引擎线程写的记录
        self._sync_requested = False            # 「全部账号」的同步：下一次 tick 就全量同步一次
        self._lease_lost = False                # 多账号：有过「不是我管」的时候，重新拿到租约后先全量同步
        self._jitter = jitter_rng               # None：不错开同步时间
        self._woken = True                      # 下一次 tick 要查发送队列（不等 DUE_CHECK_EVERY 秒）
        self._due_at: int | None = None         # 上次查发送队列的时间
        self._sync_lock = threading.Lock()
        self._login: dict[str, Any] = {"state": "IDLE", "nickname": "", "error": "", "qr": None}
        self._login_running = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- 配置与状态 ----

    def cfg(self) -> dict[str, Any]:
        """文件配置，加上设置页里改过的值。每次现读，改完立刻生效。"""
        if self.config_source is not None:
            return self.config_source()
        return merge_config(self.file_cfg, self.store.get_setting("overrides", {}))

    def _may_run(self) -> bool:
        """现在是不是由这个引擎管这个账号（没有 can_run 就一直是）。问不出来就当不是：宁可少发。
        回答「不是」时记下来：之后重新拿到租约，要先全量同步才能再发（中间别的程序可能回过一些）。"""
        if self.can_run is None:
            return True
        try:
            ok = bool(self.can_run())
        except Exception:
            ok = False
        if not ok:
            self._lease_lost = True
        return ok

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def nickname(self) -> str:
        return getattr(self.client, "nickname", "") if self.client is not None else ""

    def _account_info(self) -> dict[str, Any]:
        if self.account is None:
            return {"nickname": self.nickname, "login_required": self.login_required}
        acct = self.account
        return {
            "id": acct.get("id"),
            "platform": acct.get("platform"),
            "uid": acct.get("uid"),
            "nickname": acct.get("nickname") or self.nickname,
            "avatar": acct.get("avatar") or "",
            "status": "login_required" if self.login_required else "active",
            "login_required": self.login_required,
            "managed_elsewhere": not self._may_run(),
        }

    def _engine_info(self, cfg: dict[str, Any]) -> dict[str, Any]:
        return {
            "paused": self.paused,
            "syncing": self.syncing,
            "last_sync_at": self.last_sync_at,
            "next_sync_at": self.next_sync_at,
            "last_error": self.last_error,
            "blocked": self.blocked,
            "synced_ok": self.synced_ok,
            "interval": self._interval(cfg),
            "next_send_at": int(self.next_send_at),
            "unverified_posts": len(self.unverified),
        }

    def overview(self, with_summary: bool = True) -> dict[str, Any]:
        """精简的状态：账号、引擎、回复模式、统计（不含发送队列）。多账号的总表用。
        with_summary=False 时不查统计（不碰数据库），由调用方用 Storage.summaries 一次补齐所有号的。"""
        cfg = self.cfg()
        out = {"account": self._account_info(), "engine": self._engine_info(cfg), "mode": cfg["reply"]["mode"]}
        if with_summary:
            out["summary"] = self.store.summary(int(self.clock()))
        return out

    def snapshot(self, with_summary: bool = True) -> dict[str, Any]:
        """with_summary=False：不含 summary（调用方另外批量算）。"""
        cfg = self.cfg()
        now = int(self.clock())
        ai = cfg["ai"]
        out = {
            "now": now,
            "demo": self.demo,
            "account": self._account_info(),
            "engine": self._engine_info(cfg),
            "mode": cfg["reply"]["mode"],
            "delay_minutes": cfg["reply"]["delay_minutes"],
            "limits": {k: cfg["limits"][k] for k in ("per_hour", "per_day", "min_delay_sec", "max_delay_sec")},
            "ai": {"configured": self.completer is not None, "provider": ai["provider"], "model": ai["model"]},
        }
        if with_summary:
            out["summary"] = self.store.summary(now)
        out["queue"] = self.store.queue()
        return out

    # ---- 启动与停止 ----

    def start(self, run_thread: bool = True) -> None:
        # 上次运行时发到一半就中断的回复：不知道微信收到没有，交给人处理，并让下次同步去核对。
        # 账号由别的程序管着时不动：那边可能正在发（拿到租约后第一次同步时会处理）
        if self._may_run():
            service.park_interrupted(self.store, manual=self._manual_check())
        if self.client is None and self.client_factory is not None:
            candidate = self.client_factory()
            try:
                if candidate.load_session():
                    self.client = candidate
                else:
                    self.login_required = True
            except AuthExpired:
                self.login_required = True
                self.store.log("warn", "上次的登录已失效，需要重新扫码")
            except ChannelsError as e:
                # 网络问题：先用保存的登录信息，下次同步再确认
                self.client = candidate
                self.last_error = str(e)
        if run_thread and self._jitter is None:
            self._jitter = random.Random()          # 线上（每个号一条线程）：同步时间错开
        if self._jitter is not None and self._gen == 0 and self.next_sync_at == 0:
            # 程序刚启动：第一次同步也错开，几十个号不在同一秒一起全量同步（同步成功前本来就不自动发）。
            # 刚扫码登录的号（use_client 过，_gen 不是 0）不错开：马上同步
            try:
                self.next_sync_at = self._later(int(self.clock()), 0)
            except Exception:
                pass                                # 读不到设置：照旧马上同步
        if run_thread:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def join(self, timeout: float | None = None) -> bool:
        """等引擎线程结束（先 stop()）。返回线程是否已经结束（没开线程也算）。"""
        thread = self._thread
        if thread is None or thread is threading.current_thread():
            return True
        thread.join(timeout)
        return not thread.is_alive()

    def _run(self) -> None:
        while not self._stop.wait(1.0):
            self.guarded_tick()

    def guarded_tick(self) -> None:
        """跑一次 tick，任何异常都不外抛：引擎线程不能死，哪怕连日志都写不进。"""
        try:
            self.tick()
        except Exception as e:
            message = f"内部错误：{e}"
            try:
                self._problem(message)
            except Exception:
                self.last_error = message

    # ---- 每秒一次 ----

    def tick(self, now: int | None = None) -> None:
        now = int(now if now is not None else self.clock())
        self._write_notes()
        if not self._may_run():         # 账号由别的程序管着：不同步、不发、不保活
            return
        if self._lease_lost:
            # 刚重新拿到租约：中间别的程序可能已经回过一些评论。马上全量同步，同步成功前不自动发
            self._lease_lost = False
            self.synced_ok = False
            self.next_sync_at = 0
        if self.client is None or self.login_required or self.risk_held:
            return
        cfg = self.cfg()
        keepalive = int(cfg["run"].get("keepalive_seconds", 0))
        # 系统时间被往回调的话，各个「下次什么时候」会落在很远的将来，引擎就像停了一样。把它们拉回来
        # （错开同步时间加上去的那一段不算「很远」）
        interval = self._interval(cfg)
        if self.next_sync_at - now > interval + self._jitter_cap(interval):
            self.next_sync_at = now + interval
        if self.next_send_at - now > cfg["limits"]["max_delay_sec"]:
            self.next_send_at = now + cfg["limits"]["max_delay_sec"]
        self.last_contact = min(self.last_contact, now)
        if now >= self.next_sync_at or self._sync_requested:
            # 启动、重新登录或上次同步失败之后，第一次成功的同步必须是全量的：不能凭评论数没变就跳过。
            # 使用者在「全部账号」点了同步（request_sync）也是全量的，和单个号的「立刻同步」一样
            self._sync(now, force=(not self.synced_ok) or self._sync_requested
                       or self.cycle % self._full_every(interval) == 0)
        elif keepalive and now - self.last_contact >= keepalive:
            self._keepalive(now)
        if not self.paused and not self.login_required and self.synced_ok and self._due_check(now):
            self._send_due(now)

    def wake(self) -> None:
        """可能有回复到点了（同步／拟稿完成、人点了批准或恢复、刚发完一条）：下一次 tick 就查发送队列，
        不等 DUE_CHECK_EVERY 秒。只设一个标志：不碰数据库、不拿锁，哪个线程都能调用。"""
        self._woken = True

    def _due_check(self, now: int) -> bool:
        """这一秒要不要查发送队列：被叫醒了，或者距上次查已满 DUE_CHECK_EVERY 秒（时钟往回调了也查）。"""
        last = self._due_at
        return self._woken or last is None or now - last >= DUE_CHECK_EVERY or now < last

    def _interval(self, cfg: dict[str, Any] | None = None) -> int:
        """同步间隔（秒）。cfg 是这一轮已经算好的设置，给了就不再合并一次。"""
        if self.sync_interval:
            return int(self.sync_interval)
        cfg = cfg if cfg is not None else self.cfg()
        if self._page_based():
            # 页面读评论的平台不按管理员定的 run.interval_seconds，按这个号自己的 sync.page_interval_seconds
            return max(PAGE_SYNC_MIN_SECONDS, int(cfg["sync"]["page_interval_seconds"]))
        return max(MIN_SYNC_SECONDS, int(cfg["run"]["interval_seconds"]))

    def _page_based(self) -> bool:
        """这个号的平台是不是用页面读评论（小红书）：看账号资料的 platform，没有再看客户端的。"""
        platform = (self.account or {}).get("platform") or getattr(self.client, "platform", "channels")
        return bool((PLATFORM_CAPS.get(platform) or {}).get("page_based"))

    def _retry_after(self, interval: int) -> int:
        """同步失败、或有作品评论没拉到之后，隔几秒再试：一般 min(间隔, RETRY_AFTER)；
        用页面读评论的平台按这个号的同步间隔（每轮都要开页面，不能 60 秒就整轮重来）。"""
        return interval if self._page_based() else min(interval, RETRY_AFTER)

    def _jitter_cap(self, interval: int) -> int:
        """同步时间最多往后错开几秒：min(间隔 × 2/3, SYNC_JITTER_MAX)，15 秒一轮时最多 10 秒；不错开时是 0。"""
        return max(0, min(int(interval) * 2 // 3, SYNC_JITTER_MAX)) if self._jitter is not None else 0

    def _full_every(self, interval: int) -> int:
        """每几轮同步全量重拉一次：至少 FULL_REFRESH_EVERY 轮，而且这些轮的间隔加起来至少 FULL_REFRESH_SECONDS 秒
        （60 秒以上一轮照旧 6 轮；15 秒一轮是 24 轮，加上错开约 6–10 分钟一次）。
        用页面读评论的平台改成至少 PAGE_FULL_REFRESH_SECONDS 秒（300 秒一轮仍是 6 轮，60 秒一轮是 30 轮）。"""
        seconds = PAGE_FULL_REFRESH_SECONDS if self._page_based() else FULL_REFRESH_SECONDS
        return max(FULL_REFRESH_EVERY, -(-seconds // max(1, int(interval))))

    def _later(self, now: int, delay: int, interval: int | None = None) -> int:
        """下一次同步的时间：now + delay，错开时再加 0 到 _jitter_cap 秒（含两端）。"""
        if self._jitter is None:
            return now + delay
        cap = self._jitter_cap(self._interval() if interval is None else interval)
        return now + delay + (self._jitter.randint(0, cap) if cap else 0)

    def _problem(self, message: str) -> None:
        if message != self.last_error:      # 同样的错误不重复记
            self.store.log("error", message)
        self.last_error = message

    def _session_dead(self) -> bool:
        """后台报了看不懂的错误码时，问一次「我是谁」：连这个都报错，就当登录失效。"""
        check = getattr(self.client, "check_login", None)
        if check is None:
            return False
        try:
            check()
        except AuthExpired:
            return True
        except BrowserBusyError:
            return False                    # 浏览器忙不说明登录失效
        except ChannelsError as e:
            return e.code is not None
        except Exception:
            return False
        return False

    def _manual_check(self) -> bool:
        """这个号的平台读不到楼中楼：同步核对不了发送结果，要请人到平台里看。"""
        platform = (self.account or {}).get("platform") or getattr(self.client, "platform", "channels")
        return not PLATFORM_CAPS.get(platform, {}).get("thread_readback", True)

    def _risk_hit(self, error: BaseException) -> None:
        """平台要求验证：停掉自动发送、写「要处理的事」、通知。不自动重试，人处理完点恢复才继续。"""
        self.risk_held = True
        self._emergency_pause(str(error))

    def _meta(self, **fields: Any) -> None:
        """把「最近确认／同步」「需要处理」「登录失效原因」记到账号表。只是给账号页看的，写不进去不能让引擎倒下；
        但也不悄悄吞掉：限频记一条 warning（同一个号、同一种异常每 10 分钟最多一条；只记异常类型和账号 id）。"""
        try:
            self.store.storage.set_account_meta(self.store.account_id, **fields)
        except Exception as e:
            aid = self.store.account_id
            service.warn_throttled(log, ("account_meta", aid, type(e).__name__),
                                   "账号 %s 的附加资料（最近同步、需要处理等）没写进数据库（%s）", aid, type(e).__name__)

    @staticmethod
    def _invalid_reason(exc: BaseException | None) -> str:
        """登录失效的原因：异常带了具体的平台原话就用那个，通用的「登录已失效」换成统一的说法。"""
        text = str(exc).strip() if exc is not None else ""
        return text if text and text != LOGIN_EXPIRED else LOGIN_EXPIRED_REASON

    def _auth_lost(self, exc: BaseException | None = None) -> None:
        if self.login_required:
            return
        self.login_required = True
        self.synced_ok = False
        self._meta(invalid_reason=self._invalid_reason(exc))
        if self.account is not None:
            # 账号表也记下来：重启后直接显示要扫码，不必再撞一次失效、再通知一次（只改 active 的，不把解绑的号救回来）
            try:
                self.store.storage.mark_login_required(self.store.account_id)
            except Exception:
                pass
        lasted = self._login_lasted()
        self.store.log("error", "登录已失效" + (f"（这次扫码维持了 {lasted}）" if lasted else "") + "，自动回复已停止。请重新扫码登录")
        self.notify("CraneTalk：登录已失效，自动回复已停止，请打开平台重新扫码。")

    def _login_lasted(self) -> str:
        """这次扫码维持了多久（「26 小时 5 分」「40 分钟」），用来回答「扫一次码能用多久」；
        单账号模式或读不到扫码时间就是空字符串。只写进记录，读失败不影响引擎。"""
        if self.account is None:
            return ""
        try:
            acc = self.store.storage.get_account(self.store.account_id)
            saved = int((acc or {}).get("session_saved_at") or 0)
        except Exception:
            return ""
        if saved <= 0:
            return ""
        hours, minutes = divmod(max(0, int(self.clock()) - saved) // 60, 60)
        return f"{hours} 小时 {minutes} 分" if hours else f"{minutes} 分钟"

    def _sync(self, now: int, force: bool) -> str:
        """同步一次。返回 ok / failed / busy（已经有一次同步在跑）/ stale（中途重新登录了，结果作废）。"""
        if not self._sync_lock.acquire(blocking=False):
            return "busy"
        self._sync_requested = False    # 这一次同步就是被要求的那一次（拿到锁之后才清：正在跑的那次不算）
        self.syncing = True
        found = drafted = None
        outcome = "failed"
        gen = self._gen
        images: list[tuple[str, list[str]]] = []
        try:
            cfg = self.cfg()
            with self.lock:
                gen, client = self._gen, self.client
                # 多账号：核对「发送中」的那一步只在还持有租约时做（接手的程序可能正在发）
                lease = {"can_write": self._may_run} if self.can_run is not None else {}
                configure = getattr(client, "configure", None)
                if callable(configure):
                    configure(cfg)      # 把这一轮合并好的设置交给客户端（小红书读 sync.comment_pages 等）
                if self.images is not None:
                    lease["images"] = images     # 存评论图片时才要这一轮拉到的图片地址
                found = service.sync(client, self.store, cfg, now=now, force=force, **lease)
                if gen == self._gen:
                    if self._may_run():
                        # 拿着发送锁，这时本程序不可能有回复正在发：还停在「发送中」的都是没人管的，交给人。
                        # 租约丢了就不动：可能是接手的那个程序正在发
                        service.park_interrupted(self.store, manual=self._manual_check())
                    # 不管租约在不在都要记：哪些作品这次没拉到，它们下面的回复先不发
                    self.unverified = set(found["failed"])
            if gen != self._gen:
                outcome = "stale"
                return outcome
            self.last_contact = now
            self.synced_ok = True
            outcome = "ok"
            self._save_session(now, gen)
            drafted = service.draft(self.store, cfg, self.completer, self.rng, now=now,
                                    current_mode=lambda: self.cfg()["reply"]["mode"])
            self.last_error = ""
        except AuthExpired as e:
            if gen == self._gen:
                self._auth_lost(e)
        except RiskControl as e:
            if gen == self._gen:
                self._risk_hit(e)
        except ChannelsError as e:
            if gen == self._gen:
                if e.code is not None and not isinstance(e, BrowserBusyError) and self._session_dead():
                    self._auth_lost()
                else:
                    self._problem(f"同步失败：{e}")
        except Exception as e:
            self._problem(f"同步出错：{e}")
        finally:
            self.syncing = False
            self._sync_lock.release()
            if gen == self._gen:        # 中途重新登录的话，登录那边已经把这些都重置好了，别盖掉
                self.last_sync_at = now
                interval = self._interval()
                if outcome == "ok":
                    self.cycle += 1
                    self.next_sync_at = self._later(now, interval, interval)
                else:
                    self.synced_ok = False
                    self.next_sync_at = self._later(now, self._retry_after(interval), interval)
        if outcome == "ok":
            self.wake()                 # 刚拟好、排进队列的回复：下一次 tick 就看要不要发
            self._meta(last_checked_at=int(now), last_synced_at=int(now))
            self._keep_images(images)
        if outcome == "ok" and found is not None:
            if found["failed"]:
                if found["error_code"] is not None and self._session_dead():
                    self._auth_lost()
                    return "failed"
                self._problem(f"有 {len(found['failed'])} 个作品的评论没拉到（{found['error']}）。"
                              "这些作品下的回复先不发，稍后重试")
                interval = self._interval()
                self.next_sync_at = self._later(now, self._retry_after(interval), interval)
            if drafted is not None:
                self._report(found, drafted, now)
        return outcome

    def _keep_images(self, jobs: list[tuple[str, list[str]]]) -> None:
        """这次同步拉到的评论里的图片、贴纸存一份（锁已经放开，不挡发送）。出错只记日志，不影响同步。"""
        if self.images is None:
            return
        try:
            self.images.keep(jobs)
        except Exception as e:      # noqa: BLE001 —— 存图是附带的：磁盘满、目录建不了都不该让同步算失败
            log.warning("评论图片没存成：%s", type(e).__name__)

    def _report(self, found: dict[str, int], drafted: dict[str, int], now: int) -> None:
        human = found["flagged"] + drafted["flagged"]
        if found["new"]:
            self.store.log(
                "info",
                f"同步到 {found['new']} 条新评论：已拟回复 {drafted['drafted'] + drafted['scheduled']} 条，"
                f"转人工 {human} 条，忽略 {found['skipped'] + drafted['skipped']} 条", now)
        if found.get("revived"):
            self.store.log("info", f"{found['revived']} 条评论重新处理（以前因超过天数被忽略，"
                                   "或已有回复、这次读到都是别人回的）", now)
        if drafted["errors"]:
            self._problem(f"AI 拟稿失败 {drafted['errors']} 条，下次同步时重试。请检查 AI 服务是否正常")
        if human or found["leads"]:
            parts = []
            if human:
                parts.append(f"{human} 条需要人工处理的评论")
            if found["leads"]:
                parts.append(f"{found['leads']} 条线索")
            # 昵称和评论是粉丝写的：压成一行、去掉尖括号，免得在群里伪造出别的消息或 @ 所有人
            lines = [f"{generator._one_line(r['nickname'], 20)}：{generator._one_line(r['content'], 40)}"
                     for r in self.store.list_comments("todo", limit=20) if r["status"] == "flagged"][:3]
            self.notify("CraneTalk：新增 " + "、".join(parts) + "。\n" + "\n".join(lines))

    def _keepalive(self, now: int) -> None:
        ping = getattr(self.client, "ping", None)
        self.last_contact = now
        if ping is None:
            return
        try:
            with self.lock:
                ping()
        except AuthExpired as e:
            self._auth_lost(e)
        except RiskControl as e:
            self._risk_hit(e)
        except ChannelsError as e:
            self._problem(f"连不上视频号后台：{e}")
        else:
            self._meta(last_checked_at=int(now))
            self._save_session(now, self._gen)

    def _save_session(self, now: int, gen: int) -> None:
        """平台在访问时刷新过的登录凭证存回库（只换凭证，不动「上次扫码」的时间）：程序重启时用最新的，
        不退回扫码那时的旧 cookie。只在这次访问成功之后、还由本引擎管这个号时存；十分钟最多比一次，没变不写。
        存不进去不影响同步：限频记一条 warning（只记异常类型和账号 id，不带凭证）。"""
        if self.session_saver is None or now < self._session_check_at:
            return
        export = getattr(self.client, "export_session", None)
        if not callable(export):
            return
        self._session_check_at = now + SESSION_SAVE_EVERY
        try:
            with self.lock:
                if gen != self._gen or self.login_required or not self._may_run():
                    return
                state = export()
                digest = hashlib.sha256(json.dumps(state, sort_keys=True, ensure_ascii=False, default=str)
                                        .encode("utf-8")).hexdigest()
                if digest == self._session_digest:
                    return
                self.session_saver(state)
                self._session_digest = digest
        except Exception as e:
            aid = getattr(self.store, "account_id", None)
            service.warn_throttled(log, ("session_save", aid, type(e).__name__),
                                   "账号 %s 刷新过的登录凭证没存回数据库（%s）", aid, type(e).__name__)

    def _send_due(self, now: int) -> None:
        if now < self.next_send_at:
            return
        with self.lock:
            # 同步可能花了很久：认领前再确认一次租约还在。这一轮中间丢过租约（哪怕又拿回来了）也不发：
            # 要等下一轮先全量同步（下一次 tick 开头会安排）
            if not self._may_run() or self._lease_lost:
                return
            # 先清标志再查：查的这一下别的线程又叫醒的话，下一次 tick 还会再查
            self._woken = False
            self._due_at = now
            rows = [r for r in self.store.due(now) if r["export_id"] not in self.unverified]
            if not rows:
                self.blocked = ""
                return
            limits = self.cfg()["limits"]
            self._unrecorded = [t for t in self._unrecorded if now - t < 86400]
            ok, why = limiter.check(now, self.store.sent_times(now - 86400) + self._unrecorded, limits)
            self.blocked = why
            if not ok:
                return
            row = rows[0]
            cid = row["comment_id"]
            # 先把下一次发送的时间往后推：无论这一条结果如何，都不会每秒重试
            self.next_send_at = now + self.rng.uniform(limits["min_delay_sec"], limits["max_delay_sec"])
            # 这一条处理完（不管结果）后面可能还有到点的：到了 next_send_at 那一秒马上查，不再多等 5 秒
            self.wake()
            if not row["draft"].strip():
                self.store.transition(cid, ("approved",), "failed", reason="回复内容是空的", send_after=None)
                return
            # 认领：只有这一步成功才发。使用者同一瞬间按了暂缓、忽略或改了字，这里就认领不到
            if not self.store.transition(cid, ("approved",), "sending", sent_by="auto"):
                return
            self._attempts[cid] = self._attempts.get(cid, 0) + 1
            row = self.store.get(cid)
            try:
                service.send_claimed(self.client, self.store, row, now)
            except AuthExpired as e:
                self.store.transition(cid, ("sending",), "approved")     # 没发出去，登录恢复后再发
                self._auth_lost(e)
            except RiskControl as e:
                self.store.transition(cid, ("sending",), "approved")     # 没发出去，处理完验证、点恢复后再发
                self._risk_hit(e)
            except BrowserBusyError:
                # 没拿到浏览器，这条没发出去：放回待发送，下一轮再发。不算失败（不计入连续失败，不写失败原因）
                self.store.transition(cid, ("sending",), "approved")
                if now - self._busy_logged_at >= 600:          # 一直忙的话不要每一轮都写一条
                    self._busy_logged_at = now
                    try:
                        self.store.log("info", f"浏览器正忙，下一轮再发（{row['nickname']}）", now)
                    except Exception:
                        pass
            except service.SentButNotRecorded as e:
                # 数据库写不进：再发下去每一条都会「发了却没记上」，先停下来叫人
                self._unrecorded.append(now)
                self._emergency_pause(f"给 {row['nickname']} 的回复已经发出，但没能记到数据库（{e}）。"
                                      "已暂停自动发送；这条不会自动重发，下次同步会核对并补记")
                try:
                    self.store.set_post_checked(row["export_id"], None)
                except Exception:
                    pass
            except Exception as e:
                service.mark_failed(self.store, row, e, now)
                # 因为评论已经有回复而拒发：是这条评论的情况，不是发送出了问题，不计入连续失败
                if not isinstance(e, AlreadyReplied):
                    self.fail_streak += 1
                if self.fail_streak >= FAIL_LIMIT:
                    self.set_paused(True)
                    self._meta(attention=f"连续发送失败 {FAIL_LIMIT} 次，已暂停自动发送")
                    self.store.log("warn", f"连续 {FAIL_LIMIT} 次发送失败，已暂停自动发送", now)
                    self.notify(f"CraneTalk：连续 {FAIL_LIMIT} 次发送失败，已暂停自动发送，请打开平台查看原因。")
            else:
                self.fail_streak = 0
                self.last_contact = now

    def _emergency_pause(self, message: str) -> None:
        """出了不能自己恢复的事：停掉自动发送并通知。数据库这时可能写不进，每一步都不能让引擎线程倒下。"""
        self._paused = True
        for step in (lambda: self.store.set_setting("paused", True),
                     lambda: self.store.storage.set_account_meta(self.store.account_id, attention=message),
                     lambda: self._problem(message),
                     lambda: self.notify("CraneTalk：" + message)):
            try:
                step()
            except Exception:
                self.last_error = message

    # ---- 通知 ----

    def notify(self, text: str) -> None:
        """在另一条线程里发（对方可能很慢）。那条线程只管发、不碰数据库：发失败的记录交回引擎线程，
        下一次 tick 时写进事件记录（短命的线程写库，MySQL 上每条都会多开一条连线）。"""
        url = self.cfg()["notify"]["webhook_url"]
        if not url:
            return

        def run() -> None:
            try:
                self.notifier(url, text)
            except Exception as e:
                self._notes.append(f"通知发送失败：{e}")

        self._spawn(run)

    def _write_notes(self) -> None:
        """（引擎线程）把别的线程交回来的记录写进事件记录。数据库写不进就留着下次再写，不耽误同步和发送。"""
        try:
            while self._notes:
                self.store.log("warn", self._notes[0])
                self._notes.popleft()
        except Exception:
            pass

    def test_notify(self) -> None:
        url = self.cfg()["notify"]["webhook_url"]
        if not url:
            raise ActionError("还没有填通知地址")
        try:
            self.notifier(url, "CraneTalk：这是一条测试通知。")
        except Exception as e:
            raise ActionError(f"通知发送失败：{e}") from e

    # ---- 界面上的操作 ----

    def set_paused(self, paused: bool) -> None:
        """暂停或恢复自动发送。同步和拟稿不受影响。"""
        paused = bool(paused)
        now = int(self.clock())
        if not paused:
            # 先把过期的排程往后挪，再打开发送：顺序反过来的话，中间那一秒可能立刻发出一条
            self.fail_streak = 0
            self.risk_held = False
            self.store.bump_overdue(now, now + RESUME_GRACE)
            self._meta(attention="")            # 人点了恢复：之前写的「要处理的事」算处理过了
        self._paused = paused
        if not paused:
            self.wake()                         # 恢复了：下一次 tick 就看队列（还没过宽限期的照样不发）
        self.store.set_setting("paused", paused)
        self.store.log("info", "已暂停自动发送" if paused else "已恢复自动发送", now)

    def _require_login(self) -> None:
        if not self._may_run():
            raise ActionError(MANAGED_ELSEWHERE)
        if self.client is None or self.login_required:
            raise AuthExpired(LOGIN_EXPIRED)

    def sync_now(self) -> None:
        """立刻同步一次，所有作品的评论都重拉。"""
        self._require_login()
        outcome = self._sync(int(self.clock()), force=True)
        if outcome == "busy":
            raise ActionError("正在同步，请稍等")
        if self.login_required:
            raise AuthExpired(LOGIN_EXPIRED)
        if self.last_error:
            raise ActionError(self.last_error)

    def request_sync(self) -> None:
        """「全部账号」的同步：不在网页请求里等（一个号同步加 AI 拟稿可能要好几分钟），
        只叫引擎线程下一次 tick（一秒内）就全量同步一次。要重新登录、由别的程序管着时拋错，说明为什么没安排。"""
        self._require_login()
        self._sync_requested = True

    def send_manual(self, comment_id: str, text: str, confirm: bool = False, confirm_replied: bool = False) -> None:
        self._require_login()
        row = self.store.get(comment_id)
        if row is not None and row["status"] == "sending":
            # 不排队等：等到那一次失败了再发，微信那边可能就是两条
            raise ActionError(service.SENDING_MSG)
        seen = self._attempts.get(comment_id, 0)
        now = int(self.clock())
        with self.lock:
            if self._attempts.get(comment_id, 0) != seen:
                raise ActionError("这条回复刚刚已经尝试发送过一次，请刷新看结果，不要重复发送")
            self._attempts[comment_id] = seen + 1
            try:
                service.send_manual(self.client, self.store, comment_id, text, now, confirm=confirm,
                                    confirm_replied=confirm_replied)
            except AuthExpired as e:
                self._auth_lost(e)
                raise
        self.last_contact = now

    def regenerate(self, comment_id: str, instruction: str) -> str:
        return service.regenerate(self.store, self.cfg(), self.completer, comment_id, instruction, self.rng)

    def try_reply(self, content: str, title: str = "") -> dict[str, str]:
        return service.try_reply(self.store, self.cfg(), self.completer, content, title, self.rng)

    # ---- 扫码登录 ----

    def use_client(self, client: Any) -> None:
        """换上刚扫码登录好的客户端（单账号的扫码流程和 AccountManager 都用这里）。"""
        with self.lock:
            now = int(self.clock())
            self.client = client
            self.login_required = False
            self.last_error = ""
            self.fail_streak = 0
            self.last_contact = now
            self._meta(invalid_reason="", last_checked_at=now)      # 刚扫码成功：登录有效
            # 登录后马上做一次全量同步；同步成功前不自动发，过期的排程再给一段宽限
            self.synced_ok = False
            self.unverified = set()
            self._gen += 1
            self._session_digest = ""          # 新扫码的号：下一次访问成功后马上比、存（不等上一个号的十分钟）
            self._session_check_at = 0
            self.cycle = 0
            self.next_sync_at = 0
            self.store.bump_overdue(now, now + RESUME_GRACE)

    def start_login(self) -> None:
        if self.client_factory is None:
            raise ActionError("当前模式不需要登录")
        with self.lock:
            if self._login_running:
                return
            self._login_running = True
            self._login = {"state": "STARTING", "nickname": "", "error": "", "qr": None}
        self._spawn(self._login_worker)

    def _login_worker(self) -> None:
        assert self.client_factory is not None
        try:
            client = self.client_factory()
            for state, info in client.login_steps():
                if state == "QR":
                    self._login.update(state="WAITING_SCAN", qr=make_qr(info))
                elif state == "SUCCESS":
                    self.use_client(client)
                    self._login.update(state="SUCCESS", nickname=info)
                    self.store.log("info", f"登录成功：{info}")
                    return
                else:
                    self._login["state"] = state
            if self._login["state"] not in ("EXPIRED", "CANCELLED", "TIMEOUT"):
                self._login["state"] = "EXPIRED"
        except Exception as e:
            self._login.update(state="ERROR", error=str(e))
        finally:
            self._login_running = False

    def login_status(self) -> dict[str, Any]:
        info = self._login
        return {"state": info["state"], "nickname": info["nickname"], "error": info["error"],
                "has_qr": info["qr"] is not None}

    def login_qr(self) -> bytes | None:
        return self._login["qr"]
