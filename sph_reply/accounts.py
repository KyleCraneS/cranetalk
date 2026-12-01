"""多账号：每个绑定的平台账号一个引擎（各自的线程），用数据库租约保证同一个账号只有一个程序在跑。

- AccountManager.start()：给每个 active / login_required 的账号建引擎（active 的载入加密保存的会话）、
  开线程、每 30 秒续租（租期 90 秒）。拿不到租约的引擎不同步、不发送、不碰平台后台，
  界面上显示「另一个程序正在管理这个账号」。租约到期没人续，别的程序就能接手。
- 扫码绑定：start_login → 平台登录器（LoginDriver）轮询 → 成功后 upsert_account（带扫码的使用者）
  → 加密保存会话 → 建立或重设这个号的引擎（登录后先全量同步、同步成功前不自动发）。
  号已经绑在别人名下时拒绝：什么都不存、不建引擎。新绑定（含解绑后重新绑定、认领没有擁有者的号）的号先用
  「我确认后发」，库里排好的回复也撤回等确认（引擎只看队列、不看回复模式）；解绑、管理员转移（transfer）同样撤回。
  解绑过的号换了擁有者、管理员转移时，先清掉前一个擁有者留下的这个号专属的设置、规则和快捷回复（历史评论留着）。
- 登录器：视频号包住 ChannelsClient.login_steps()（不会要求二次验证）。抖音、快手、小红书用
  platforms.login.BrowserLoginDriver（服务器上的无头浏览器扫码，拿到自己的 uid 才算成功），只给配置
  [platforms] enabled 里开放、而且已有客户端的平台注册（self.enabled_platforms）。
  抖音要的短信验证码经 submit_login_verification 直接转交给登录器，不落地、不写日志。
- 浏览器池（BrowserPool）：一个进程只有一个，由 AccountManager 持有（pool 参数），web 和所有引擎共用；
  开放了要浏览器的平台时 start() 起一次，stop() 时关掉。
- 设置：每个号合并后的设置缓存 60 秒（远程 MySQL 上每次合并要 5 个查询，引擎每秒都要读）；这个程序里改了
  设置、换了擁有者、解绑，都调用 invalidate_config 立刻生效。只有绕过本程序直接改库，才会晚到 60 秒。

线程：self._lock 保护 _engines / _held / _tried / _logins / 设置缓存，数据库读写不在这把锁里做。
引擎会在自己的锁里来问租约（会拿 self._lock），所以拿着 self._lock 时绝不能再去拿引擎的锁。
_attach_lock（可重入）让「登录成功后写库并登记引擎」与「解绑」一次只做一件；锁的顺序是
_attach_lock → 引擎的锁 → self._lock。换客户端（要等引擎的锁）在 _attach_lock 外面做。
"""
from __future__ import annotations

import copy
import hashlib
import logging
import os
import secrets
import shutil
import socket
import threading
import time
from typing import Any, Callable, Protocol

from . import generator, service
from .browser.cdp import BrowserError
from .config import PLATFORMS, enabled_platforms
from .crypto import SessionCipher
from .platforms import CLIENT_PLATFORMS
from .platforms.caps import needs_browser
from .engine import AUTO, ActionError, Engine, make_qr
from .store import OWNED_MESSAGE, OwnershipError, Storage

log = logging.getLogger("sph_reply.accounts")

LEASE_TTL = 90          # 租期（秒）
LEASE_RENEW = 30        # 多久续一次租约；拿不到时也是隔这么久再试
LEASE_MARGIN = 30       # 离到期不到这么多秒就当作已经没有租约：发一条回复的网络请求最长要这么久
CONFIG_TTL = 60         # 合并后的设置缓存这么多秒（改设置的路径都会 invalidate_config，不靠过期）
STOP_WAIT = 10.0        # 停引擎时最多等它的线程这么久，等到了才放租约
LOGIN_TIMEOUT = 600     # 一次扫码登录最长这么久
LOGIN_VERIFY_KEEP = 600  # 停在「要二次验证」这么久没人填，就关掉登录器
LOGIN_KEEP = 1800       # 登录记录留这么久（让界面读到结果）
LOGIN_POLL = 1.0        # 登录器的状态没变时，隔这么久再问
MAX_LOGINS_PER_OWNER = 3

NOT_FOUND = "找不到这个账号"
COMING_SOON = "这个平台即将支持"
UNKNOWN_PLATFORM = "未知的平台"
NO_VERIFY = "现在不需要验证"
NO_LOGIN = "找不到这次登录，请重新扫码"
TOO_MANY_LOGINS = "同时进行的扫码太多，请先完成或关闭之前的"
UNBOUND_DURING_LOGIN = "这个账号已解绑，扫码已取消"
WRONG_TARGET = "扫到的不是这个账号，请用这个号的手机扫码"     # 「只更新指定号」的扫码扫到了别的号
LOGIN_OVER = "这次扫码已经结束，请重新开始"
NOT_REFRESHABLE = "现在不能换二维码，请稍等"
NEW_ACCOUNT_MODE = "review"
PENDING_BIND = "pending_bind:"   # 设置名前缀（作用域 platform:<平台>）：绑定写了一半的标记
# no_account：扫码的微信下没有可以登录的号（视频号 NO_ACCOUNT）；不算结束，号主在手机上选号时也会先回这个
LOGIN_STATES = ("starting", "waiting", "scanned", "no_account", "verify_required", "verifying", "ok", "expired", "error")
REFRESHABLE = ("waiting", "scanned", "no_account")     # 这几种状态可以「换一张」二维码
# engine_options 不能盖掉的参数：这些由 AccountManager 自己给
_RESERVED_ENGINE_OPTIONS = frozenset({"client", "client_factory", "completer", "clock", "demo", "spawn",
                                      "account", "config_source", "can_run"})


class LoginDriver(Protocol):
    """一个平台的扫码登录器。构造要快、不做网络或浏览器操作（耗时的放 start()）；
    poll() 可以等一会儿（几秒内）再返回下一个状态。

    poll() 返回 {"state": "waiting"|"scanned"|"no_account"|"verify_required"|"verifying"|"ok"|"expired"|"error",
                 "verify_kind": "sms"|None, "error": str}（平台不收密码：只能输密码的验证以 error 结束）；
    result()（state 为 ok 之后）返回 {"uid", "nickname", "avatar", "session_state"}，
    session_state 是平台客户端 import_session() 认得的登录状态（含 cookie，存库前一定加密）。
    可选的 commit()：号确认归这次扫码的人、会话存好之后调用（浏览器登录器在这时才把临时资料夹改名成这个号的）；
    号属于别人、或这次登录被取消时不调用，close() 会把这次留下的东西清掉。
    可选的 interrupt()：别的线程调用，让正卡在 poll() 里等的那一次尽快返回（「换一张」二维码时用）。
    """

    def start(self) -> None: ...
    def qr_png(self) -> bytes | None: ...
    def poll(self) -> dict[str, Any]: ...
    def submit_verification(self, code: str | None = None) -> None: ...
    def result(self) -> dict[str, Any]: ...
    def close(self) -> None: ...


_CHANNELS_STATES = {"WAITING_SCAN": "waiting", "SCANNED": "scanned", "NO_ACCOUNT": "no_account",
                    "SUCCESS": "ok", "EXPIRED": "expired", "CANCELLED": "expired", "TIMEOUT": "expired"}


class _Interrupted(Exception):
    """登录器被叫停（换二维码、取消）：从 login_steps 的等待里跳出来。"""


class ChannelsLoginDriver:
    """视频号：包住 ChannelsClient.login_steps()。poll() 等到后台的状态变了才返回（每 2 秒问一次后台，
    最多 5 分钟）；interrupt()／close() 让卡住的 poll() 马上回来（当作过期），之后不再问后台。
    视频号不会要求二次验证。"""

    def __init__(self, client_factory: Callable[[], Any]) -> None:
        self._factory = client_factory
        self.client: Any = None
        self._steps: Any = None
        self._qr: bytes | None = None
        self._state = "waiting"
        self._stop = threading.Event()

    def start(self) -> None:
        self.client = self._factory()
        # login_steps 成功时会调用 save_session()：有 session_file 就把明文 cookie 写进文件。
        # 多账号的会话只能加密存库，所以绝不给它文件
        self.client.session_file = None
        self._steps = iter(self.client.login_steps(sleep=self._wait))
        self._advance()                 # 第一步是 ("QR", 扫码网址)

    def _wait(self, seconds: float) -> None:
        if self._stop.wait(seconds):
            raise _Interrupted()

    def interrupt(self) -> None:
        self._stop.set()

    def _advance(self) -> None:
        if self._stop.is_set():
            self._state = "expired"
            return
        try:
            state, info = next(self._steps)
        except (StopIteration, _Interrupted):
            if self._state != "ok":
                self._state = "expired"
            return
        if state == "QR":
            self._qr = make_qr(info)
            self._state = "waiting"
        else:
            self._state = _CHANNELS_STATES.get(state, "waiting")

    def qr_png(self) -> bytes | None:
        return self._qr

    def poll(self) -> dict[str, Any]:
        if self._state not in ("ok", "expired", "error"):
            self._advance()
        return {"state": self._state, "verify_kind": None, "error": ""}

    def submit_verification(self, code: str | None = None) -> None:
        pass                            # 视频号没有二次验证

    def result(self) -> dict[str, Any]:
        return {"uid": self.client.finder_username, "nickname": self.client.nickname,
                "avatar": getattr(self.client, "avatar", "") or "", "session_state": self.client.export_session()}

    def close(self) -> None:
        self._stop.set()                # 别的线程正卡在 poll() 里：下一次等待就跳出来
        close = getattr(self._steps, "close", None)
        if callable(close):
            try:
                close()                 # 停掉还在轮询的生成器
            except ValueError:
                pass                    # 生成器正在别的线程里跑（「generator already executing」）：靠上面的 _stop 收尾


def default_worker_id() -> str:
    """这个程序在租约里的名字：主机名-进程号-随机数（不超过 64 个字）。"""
    return f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(3)}"[:64]


class AccountManager:
    def __init__(self, storage: Storage, file_cfg: dict[str, Any], *,
                 client_factory: Callable[[str], Any],
                 cipher: SessionCipher,
                 worker_id: str | None = None,
                 clock: Callable[[], float] = time.time,
                 spawn: Callable[[Callable[[], None]], None] | None = None,
                 completer: Any = AUTO,
                 demo: bool = False,
                 login_drivers: dict[str, Callable[[], LoginDriver]] | None = None,
                 engine_options: dict[str, Any] | None = None,
                 pool: Any = None) -> None:
        """client_factory(平台代码) 返回一个新的平台客户端（引擎用；视频号的默认登录器也用它）。
        spawn 跑扫码登录（测试传同步执行的），也交给每个引擎发通知用。
        engine_options 原样传给每个 Engine（例如 start_paused、sync_interval、notifier）。
        pool：这个进程唯一的 BrowserPool（抖音、快手、小红书的扫码和客户端共用）；None＝不开要浏览器的平台。"""
        options = dict(engine_options or {})
        clash = sorted(set(options) & _RESERVED_ENGINE_OPTIONS)
        if clash:
            raise ValueError(f"engine_options 不能指定：{', '.join(clash)}")
        self.storage = storage
        self.file_cfg = file_cfg
        self.client_factory = client_factory
        self.cipher = cipher
        self.worker_id = (worker_id or default_worker_id())[:64]
        self.clock = clock
        self.demo = demo
        self.engine_options = options
        # AI 设置只在 config.toml，所有账号共用一个
        self.completer = generator.make_completer(file_cfg["ai"]) if completer is AUTO else completer
        self._engine_spawn = spawn
        self._spawn = spawn or (lambda fn: threading.Thread(target=fn, daemon=True).start())
        self.pool = pool
        # 配置开放、而且已经有客户端的平台（其余忽略并记日志）
        self.enabled_platforms: tuple[str, ...] = enabled_platforms(file_cfg, ready=CLIENT_PLATFORMS)
        if login_drivers is None:
            login_drivers = {"channels": self._demo_driver if demo else self._channels_driver}
            if not demo and pool is not None:
                for platform in self.enabled_platforms:
                    if needs_browser(platform):
                        login_drivers[platform] = lambda platform=platform: self._browser_driver(platform)
        self.login_drivers = dict(login_drivers)
        self._sleep = time.sleep

        self._lock = threading.RLock()
        self._attach_lock = threading.RLock()
        self._engines: dict[int, Engine] = {}
        self._held: dict[int, int] = {}         # 账号 -> 我们持有的租约到期时间（0：没有）
        self._tried: dict[int, int] = {}        # 账号 -> 上次拿／续租约的时间
        self._logins: dict[str, dict[str, Any]] = {}
        self._cfg_cache: dict[int, tuple[float, dict[str, Any]]] = {}
        self._cfg_gen = 0
        self._run_threads = False
        self._stopped = False
        self._stop = threading.Event()
        self._renewer: threading.Thread | None = None

    def _channels_driver(self) -> LoginDriver:
        return ChannelsLoginDriver(lambda: self.client_factory("channels"))

    @staticmethod
    def _demo_driver() -> LoginDriver:
        from .demo import DemoLoginDriver
        return DemoLoginDriver(step_seconds=1.0)

    def _browser_driver(self, platform: str) -> LoginDriver:
        from .platforms.login import BrowserLoginDriver
        return BrowserLoginDriver(platform, self.pool, self.pool.profile_root)

    def _start_pool(self) -> None:
        """开放了要浏览器的平台：起浏览器池（只在这里起一次，不在多个线程里并发起），
        再删掉上次没收尾的扫码临时资料夹 login-* 和资料夹改名做到一半留下的 old-acct-*
        （池锁住了 profile_root，这时不会有别的扫码在进行）。

        浏览器池起不来（找不到 Chrome、资料夹被别的程序锁着、建不了资料夹……）不能拖垮整个服务：
        记错误日志和一条系统事件，把要浏览器的平台从 enabled_platforms 和 login_drivers 拿掉
        （界面上显示「即将支持」、扫码会被拒绝、这些平台的号不建引擎），视频号照常启动。"""
        browser = [p for p in self.enabled_platforms if needs_browser(p)]
        if self.pool is None or not browser:
            return
        try:
            self.pool.start()
        except (BrowserError, OSError) as e:
            names = "、".join(PLATFORMS.get(p, p) for p in browser)
            log.error("浏览器池起不来（%s：%s），先停用要浏览器的平台：%s；视频号照常运行", type(e).__name__, e, names)
            try:
                self.storage.log("error", f"服务器上的浏览器起不来，{names}暂时停用（视频号不受影响）：{e}")
            except Exception:
                pass
            try:
                self.pool.stop()        # 起到一半的（例如已经锁住资料夹）收掉；没起过时是空操作
            except Exception:
                pass
            self.enabled_platforms = tuple(p for p in self.enabled_platforms if p not in browser)
            for p in browser:
                self.login_drivers.pop(p, None)
            return
        root = getattr(self.pool, "profile_root", None)
        try:
            leftovers = [d for d in root.iterdir()
                         if d.is_dir() and d.name.startswith(("login-", "old-acct-"))] if root else []
        except OSError:
            leftovers = []
        for d in leftovers:
            shutil.rmtree(d, ignore_errors=True)

    # ---- 启动与停止 ----

    def start(self, run_threads: bool = True) -> None:
        """给每个 active / login_required 的账号建引擎；run_threads 时开引擎线程和续租线程。"""
        self._run_threads = run_threads
        self._start_pool()
        for acct in self.storage.list_accounts():
            if acct["status"] not in ("active", "login_required") or acct["platform"] not in self.enabled_platforms:
                continue
            try:
                self._open(acct)
            except Exception as e:      # 一个号起不来不拖累别的号
                self.storage.log("error", f"账号启动失败：{e}", account_id=int(acct["id"]))
        if run_threads and self._renewer is None:
            self._renewer = threading.Thread(target=self._renew_loop, daemon=True)
            self._renewer.start()

    def stop(self) -> None:
        """停掉所有引擎，等它们的线程结束（最多 STOP_WAIT 秒）后放掉租约，别的程序不用等过期就能接手。
        没在时限内停下的引擎不放租约：让它自己过期，免得它还在发的时候别人接手。"""
        self._stop.set()
        with self._lock:
            self._stopped = True
            engines = list(self._engines.items())
            self._held.clear()
            to_close = self._cancel_logins(lambda lg: True, "")
        for _, engine in engines:
            engine.stop()
        deadline = time.monotonic() + STOP_WAIT
        if self._renewer is not None and self._renewer is not threading.current_thread():
            self._renewer.join(max(0.0, deadline - time.monotonic()))
        for aid, engine in engines:
            if not engine.join(max(0.0, deadline - time.monotonic())):
                continue
            try:
                self.storage.release_lease(aid, self.worker_id)
            except Exception:
                pass                    # 放不掉也没关系：90 秒后自己过期
        for lg in to_close:
            self._close_driver(lg)
        if self.pool is not None:       # 引擎和登录器都停了，最后关浏览器（进程树一起杀、放开资料夹锁）
            try:
                self.pool.stop()
            except Exception:
                pass

    def _open(self, acct: dict[str, Any]) -> Engine:
        """启动时给一个已有的账号建引擎。active 的载入会话；载入不了（没有、解不开）就要重新扫码。"""
        aid = int(acct["id"])
        with self._attach_lock:
            with self._lock:
                if aid in self._engines:
                    return self._engines[aid]
            self._complete_pending_bind(acct["platform"], acct["uid"])   # 上次绑定没做完的先补完，再建引擎
            client = None
            if acct["status"] == "active":
                state = self.storage.load_session(aid, self.cipher)     # 解不开时它会把账号改成 login_required
                if state is not None:
                    client = self._client(acct["platform"], state)
            engine = self._new_engine(acct)
            if client is not None:
                engine.client = client
            else:
                engine.login_required = True
            self._register(aid, engine)
            try:
                engine.start(run_thread=self._run_threads)
            except BaseException:
                self._discard(aid, engine)
                raise
            return engine

    def _new_engine(self, acct: dict[str, Any]) -> Engine:
        aid = int(acct["id"])
        engine = Engine(self.storage.view(aid), self.file_cfg, completer=self.completer, clock=self.clock,
                        demo=self.demo, spawn=self._engine_spawn, account=dict(acct),
                        config_source=lambda: self._config(aid),
                        can_run=lambda: self._has_lease(aid, engine),
                        # 平台刷新过的登录凭证存回库（只换凭证，不动「上次扫码」）：重启时用最新的
                        session_saver=lambda state: self.storage.update_session(aid, state, self.cipher),
                        **self.engine_options)
        return engine

    def _register(self, aid: int, engine: Engine) -> None:
        with self._lock:
            self._engines[aid] = engine
            self._held.pop(aid, None)
            self._tried.pop(aid, None)
        self._renew(aid, engine, int(self.clock()))

    def _discard(self, aid: int, engine: Engine) -> None:
        """建好、登记了却没能启动的引擎：从表里拿掉、停掉、放掉它拿到的租约。"""
        with self._lock:
            mine = self._engines.get(aid) is engine
            if mine:
                del self._engines[aid]
                self._held.pop(aid, None)
                self._tried.pop(aid, None)
        engine.stop()
        if mine:
            try:
                self.storage.release_lease(aid, self.worker_id)
            except Exception:
                pass

    def _client(self, platform: str, state: dict[str, Any]) -> Any:
        try:
            client = self.client_factory(platform)
        except ActionError:
            if platform not in ("douyin", "xiaohongshu", "kuaishou", "bilibili", "heybox") or self.pool is None:
                raise
            # 工厂还没认这个平台：抖音、小红书、快手、B站、小黑盒客户端要浏览器池，这里才有
            if platform == "douyin":
                from .platforms.douyin import DouyinClient
                client = DouyinClient(self.pool)
            elif platform == "kuaishou":
                from .platforms.kuaishou import KuaishouClient
                client = KuaishouClient(self.pool)
            elif platform == "bilibili":
                from .platforms.bilibili import BilibiliClient
                client = BilibiliClient(self.pool)
            elif platform == "heybox":
                from .platforms.heybox import HeyboxClient
                client = HeyboxClient(self.pool)
            else:
                from .platforms.xiaohongshu import XiaohongshuClient
                client = XiaohongshuClient(self.pool)
        load = getattr(client, "import_session", None)
        if callable(load):
            load(state)
        return client

    # ---- 设置（缓存 CONFIG_TTL 秒）----

    def _config(self, aid: int) -> dict[str, Any]:
        """引擎的 config_source：这个号合并后的设置。给出去的是复本，改了也不影响缓存。"""
        now = self.clock()
        with self._lock:
            hit = self._cfg_cache.get(aid)
            gen = self._cfg_gen
        if hit is not None and 0 <= now - hit[0] < CONFIG_TTL:
            return copy.deepcopy(hit[1])
        cfg = self.storage.effective_config(self.file_cfg, aid)
        with self._lock:
            if self._cfg_gen == gen:    # 算的期间有人 invalidate 过：这一份可能是旧的，不放进缓存
                self._cfg_cache[aid] = (now, cfg)
        return copy.deepcopy(cfg)

    def invalidate_config(self, aid: int | None = None) -> None:
        """这个程序改了会影响合并设置的东西之后调用，下一次读设置就是新的。None：全部账号。
        会影响的：account:<id> 的 overrides（含账号人设）、擁有者（owner_id）、user:<擁有者> 的 overrides、
        user:<擁有者>:platform:<平台> 的 overrides 和 persona。规则、快捷回复、运营人、暂停不在合并设置里，不用调。"""
        with self._lock:
            self._cfg_gen += 1
            if aid is None:
                self._cfg_cache.clear()
            else:
                self._cfg_cache.pop(int(aid), None)

    # ---- 租约 ----

    def _has_lease(self, aid: int, engine: Engine) -> bool:
        """引擎的 can_run：这个引擎还是这个号现役的引擎，而且我们持有没快到期的租约。
        该续租（或该再试着拿）的时候顺手去数据库续一次。"""
        now = int(self.clock())
        with self._lock:
            if self._stopped or self._engines.get(aid) is not engine:
                return False
            held = self._held.get(aid, 0)
            tried = self._tried.get(aid)
        if tried is None or now - tried >= LEASE_RENEW or now < tried:
            held = self._renew(aid, engine, now)
            now = int(self.clock())     # 续租那一下可能很慢（远程数据库）：按现在的时间判断还剩多久
        return now < held - LEASE_MARGIN

    def _renew(self, aid: int, engine: Engine, now: int) -> int:
        """去数据库拿或续这个号的租约，返回我们持有的到期时间（0：没有）。
        数据库出错时不延长、也不立刻放弃手上的租约：它本来就会自己到期。"""
        with self._lock:
            if self._stopped or self._engines.get(aid) is not engine:
                return 0
        try:
            ok: bool | None = self.storage.acquire_lease(aid, self.worker_id, now, LEASE_TTL)
        except Exception:
            ok = None
        with self._lock:
            if self._stopped or self._engines.get(aid) is not engine:
                return 0
            self._tried[aid] = now
            if ok:
                self._held[aid] = now + LEASE_TTL
            elif ok is False:
                self._held[aid] = 0
            return self._held.get(aid, 0)

    def renew_leases(self) -> None:
        """给每个引擎续一次租约（续租线程每 30 秒调用；同步很久的时候租约也不会断），顺便清掉过期的登录。"""
        now = int(self.clock())
        with self._lock:
            engines = list(self._engines.items())
        for aid, engine in engines:
            self._renew(aid, engine, now)
        self.purge_logins()

    def _renew_loop(self) -> None:
        while not self._stop.wait(LEASE_RENEW):
            try:
                self.renew_leases()
            except Exception:
                pass                    # 续租线程不能死

    # ---- 查询 ----

    def engine(self, aid: int) -> Engine:
        with self._lock:
            engine = self._engines.get(int(aid))
        if engine is None:
            raise ActionError(NOT_FOUND)
        return engine

    def snapshot(self, with_summary: bool = True) -> dict[str, Any]:
        """每个引擎的精简状态（按账号 id 排；不含发送队列）。不按使用者过滤：网页层自己挑看得到的。
        with_summary=False：不含每个号的 summary，不为任何号查评论表（网页层过滤后用 Storage.summaries 一次补上）。"""
        now = int(self.clock())
        rows = {int(r["id"]): r for r in self.storage.list_accounts(include_unbound=True)}
        with self._lock:
            engines = sorted(self._engines.items())
        accounts = []
        for aid, engine in engines:
            view = engine.overview(with_summary)
            view["account"]["owner_id"] = (rows.get(aid) or {}).get("owner_id")
            accounts.append(view)
        return {"now": now, "demo": self.demo, "accounts": accounts}

    # ---- 账号操作 ----

    def unbind(self, aid: int) -> None:
        """解绑：取消指向这个号的扫码、停引擎（等它的线程结束）、状态改成 unbound、删掉会话、放掉租约。
        历史评论都留着。"""
        aid = int(aid)
        acct = self.storage.get_account(aid)
        if acct is None:
            raise ActionError(NOT_FOUND)
        with self._attach_lock:
            with self._lock:
                engine = self._engines.pop(aid, None)
                self._held.pop(aid, None)
                self._tried.pop(aid, None)
                to_close = self._cancel_logins(lambda lg: lg["target"] == aid, UNBOUND_DURING_LOGIN)
            if engine is not None:
                engine.stop()           # 它之后再被调用，can_run 也只会回答「不是你管」
                engine.join(STOP_WAIT)
            # 先改成 unbound 再放租约：放掉之后别的程序也因为 unbound 拿不到，不会接手一个已经解绑的号
            self.storage.set_account_status(aid, "unbound")
            # 排好的回复撤回等确认：以后重新绑定（可能是别人），旧队列不能不经人确认就发出去
            service.hold_all(self.storage.view(aid))
            self.storage.clear_session(aid)
            self.storage.release_lease(aid, self.worker_id)
            self.invalidate_config(aid)
        for lg in to_close:
            self._close_driver(lg)
        self.storage.log("info", f"已解绑账号：{acct['nickname'] or aid}", account_id=aid)

    def transfer(self, aid: int, owner_id: int) -> int:
        """管理员把号转给另一个使用者。返回撤回等确认的回复数。

        换擁有者和「解绑后换人重新绑定」一样处理：清掉前一个人给这个号设的东西（account:<id> 的覆盖、
        人设、暂停，这个号专属的规则和快捷回复；历史评论、作品、范例留着），改成「我确认后发」、把排好的回复撤回等确认，
        再换擁有者：新的擁有者确认之前，前一个人排的队列一条都不自动发。「需要处理」（attention）也清掉，
        备注和运营人留着。擁有者没变就什么都不做。
        目标使用者不存在时拋 StorageError。"""
        aid = int(aid)
        with self._attach_lock:
            acct = self.storage.get_account(aid)
            if acct is None:
                raise ActionError(NOT_FOUND)
            if acct["owner_id"] is not None and int(acct["owner_id"]) == int(owner_id):
                return 0
            self.storage.reset_account_settings(aid)
            # 「要处理的事」是写给前一个负责人的：换人就清掉（备注描述的是这个号，留着；运营人保留，见 _apply_bind）
            self.storage.set_account_meta(aid, attention="")
            self._start_in_review(aid)
            self.invalidate_config(aid)     # 引擎下一次读设置就是「我确认后发」，不会再排新的回复进队列
            held = service.hold_all(self.storage.view(aid))
            if not self.storage.set_account_owner(aid, owner_id):
                raise ActionError(NOT_FOUND)
            self.invalidate_config(aid)
            with self._lock:
                engine = self._engines.get(aid)
        if engine is not None and engine.paused:
            # 暂停的设置随作用域清掉了，在跑的引擎也跟着恢复（已是「我确认后发」、队列已撤回，不会自己发出去）
            engine.set_paused(False)
        return held

    def set_paused(self, aid: int, paused: bool) -> None:
        self.engine(aid).set_paused(paused)

    def set_all_paused(self, paused: bool) -> None:
        with self._lock:
            engines = list(self._engines.values())
        for engine in engines:
            engine.set_paused(paused)

    # ---- 扫码登录 ----

    def start_login(self, platform: str, account_id: int | None = None, owner_id: int | None = None,
                    strict_target: bool = False) -> str:
        """开始扫码，返回 login_id。account_id：要更新登录的那个号（必须属于 owner_id；
        owner_id 为 None 表示管理员或命令行，不检查）。新绑定或更新的号归 owner_id。
        strict_target=True（「只更新指定号」，运营人代负责人重新扫码用）：一定要给 account_id，而且那个号不能是解绑的；
        扫到的不是那个号就算这次登录失败（WRONG_TARGET）——不新建、不更新任何号、不存 cookie。
        同一个人、同一个平台、同一个目标账号、同一种模式同时只有一次扫码（再叫一次返回同一个 login_id）；
        每个人同时最多 MAX_LOGINS_PER_OWNER 次。"""
        if platform not in self.enabled_platforms or platform not in self.login_drivers:
            raise ActionError(COMING_SOON if platform in PLATFORMS else UNKNOWN_PLATFORM)
        target = None if account_id is None else int(account_id)
        owner = None if owner_id is None else int(owner_id)
        strict = bool(strict_target)
        if strict and target is None:
            raise ActionError(NOT_FOUND)
        if target is not None:
            acct = self.storage.get_account(target)
            if acct is None or acct["platform"] != platform or (owner is not None and acct["owner_id"] != owner):
                raise ActionError(NOT_FOUND)
            if strict and acct["status"] == "unbound":
                raise ActionError(NOT_FOUND)    # 解绑的号只有负责人和管理员能重新绑回来
        now = self.clock()
        login: dict[str, Any] | None = None
        with self._lock:
            stale = self._stale_logins(now)
            live = [lg for lg in self._logins.values() if not lg["finished"] and not lg["cancelled"]]
            same = next((lg for lg in live if (lg["owner_id"], lg["platform"], lg["target"], lg.get("strict", False))
                         == (owner, platform, target, strict)), None)
            if same is None and sum(1 for lg in live if lg["owner_id"] == owner) < MAX_LOGINS_PER_OWNER:
                login_id = secrets.token_urlsafe(16)
                login = {
                    "id": login_id, "platform": platform, "target": target, "owner_id": owner, "strict": strict,
                    "driver": self.login_drivers[platform](), "created": now, "since": now,
                    "state": "starting", "nickname": "", "error": "", "note": "", "qr": None, "verify_kind": None,
                    "account_id": None, "running": True, "started": False, "finished": False, "cancelled": False,
                    "refresh": False,
                }
                self._logins[login_id] = login
        for lg in stale:
            self._close_driver(lg)
        if same is not None:
            return same["id"]
        if login is None:
            raise ActionError(TOO_MANY_LOGINS)
        self._spawn(lambda: self._drive_login(login))
        return login["id"]

    def login_status(self, login_id: str) -> dict[str, Any]:
        """state 见 LOGIN_STATES。account_id 是登录成功后实际更新的号（可能不是指定的那个，见 note）。"""
        with self._lock:
            login = self._logins.get(login_id)
            if login is None:
                raise ActionError(NO_LOGIN)
            return {"state": login["state"], "nickname": login["nickname"], "error": login["error"],
                    "has_qr": login["qr"] is not None, "account_id": login["account_id"], "note": login["note"],
                    "verify_kind": login["verify_kind"], "platform": login["platform"],
                    "owner_id": login["owner_id"]}

    def refresh_login(self, login_id: str) -> None:
        """「换一张」二维码：同一次扫码（login_id 不变）换一个新的登录器、新二维码，旧的关掉。
        只在等扫码、已扫码、扫到的微信没有号（REFRESHABLE）时可以换；状态马上变回 starting、二维码清空，
        跑登录的线程看到 refresh 标记后换登录器（卡在 poll 里的用 interrupt() 叫醒）。
        已经结束的扫码 → LOGIN_OVER（界面改成重新开始一次）。"""
        with self._lock:
            login = self._logins.get(login_id)
            if login is None:
                raise ActionError(NO_LOGIN)
            if login["finished"] or login["cancelled"] or login["state"] in ("ok", "expired", "error"):
                raise ActionError(LOGIN_OVER)
            if login["state"] not in REFRESHABLE or not login["running"]:
                raise ActionError(NOT_REFRESHABLE)
            login.update(refresh=True, state="starting", qr=None, verify_kind=None, error="")
            driver = login["driver"]
        interrupt = getattr(driver, "interrupt", None)
        if callable(interrupt):
            try:
                interrupt()
            except Exception:
                pass

    def _restart_driver(self, login: dict[str, Any], old: Any) -> Any:
        """（跑登录的线程里）关掉旧登录器、开一个新的，从等扫码重新算时间。被取消就不开新的。"""
        try:
            old.close()
        except Exception:
            pass
        new = self.login_drivers[login["platform"]]()
        with self._lock:
            login["driver"] = new
            login["refresh"] = False
            if login["cancelled"]:
                return new                  # 换的途中被取消：新的还没开，finally 会关掉它
            login["created"] = self.clock()  # 换了码，超时从现在算
        new.start()
        self._set(login, state="waiting", qr=new.qr_png(), verify_kind=None, error="")
        return new

    def _set_unless_refreshing(self, login: dict[str, Any], **fields: Any) -> None:
        """等扫码时的例行更新：已经要换码（refresh）的就别把旧状态、旧二维码写回去。"""
        with self._lock:
            if not login["cancelled"] and not login["refresh"]:
                login.update(fields)

    def login_qr(self, login_id: str) -> bytes | None:
        with self._lock:
            login = self._logins.get(login_id)
            return None if login is None else login["qr"]

    def submit_login_verification(self, login_id: str, code: str | None = None) -> None:
        """把短信验证码转交给登录器，然后继续等结果。验证码不保存、不写日志。平台不收密码（网站是明文 http）。"""
        with self._lock:
            login = self._logins.get(login_id)
            if login is None:
                raise ActionError(NO_LOGIN)
            if login["state"] != "verify_required" or login["running"] or login["finished"] or login["cancelled"]:
                raise ActionError(NO_VERIFY)
            login.update(state="verifying", error="", running=True)
        try:
            login["driver"].submit_verification(code=code)
        except Exception:
            # 错误内容可能带着使用者输入的东西：不往外传。用 _set：这中间被取消（解绑、停止）的话不盖掉
            self._set(login, state="verify_required", error="验证没有通过，请重新输入", since=self.clock())
            with self._lock:
                login["running"] = False
                close = login["cancelled"] and not login["finished"]
                if close:
                    login["finished"] = True    # 取消时它正「在跑」，没人替它关登录器：这里关
            if close:
                self._close_driver(login)
            return
        self._spawn(lambda: self._drive_login(login))

    def purge_logins(self) -> None:
        """清掉过期的登录记录；停在二次验证太久的关掉登录器。"""
        with self._lock:
            stale = self._stale_logins(self.clock())
        for lg in stale:
            self._close_driver(lg)

    def _set(self, login: dict[str, Any], **fields: Any) -> None:
        with self._lock:
            if not login["cancelled"]:  # 取消（解绑、停止）之后不再改它的状态
                login.update(fields)

    def _cancel_logins(self, match: Callable[[dict[str, Any]], bool], error: str) -> list[dict[str, Any]]:
        """（拿着 self._lock 调用）取消符合的、还没结束的登录。还在跑的由它自己的线程发现后收尾；
        停着等验证的返回给调用方，在锁外关掉登录器。"""
        to_close = []
        for lg in self._logins.values():
            if lg["finished"] or lg["cancelled"] or not match(lg):
                continue
            if error:
                lg.update(state="error", verify_kind=None, error=error)
            lg["cancelled"] = True
            if not lg["running"]:
                lg["finished"] = True
                to_close.append(lg)
        return to_close

    def _stale_logins(self, now: float) -> list[dict[str, Any]]:
        """（拿着 self._lock 调用）停在二次验证超过 LOGIN_VERIFY_KEEP 秒的改成过期；超过 LOGIN_KEEP 秒的记录拿掉。
        返回登录器还开着、要在锁外关掉的。"""
        to_close = []
        for lg in list(self._logins.values()):
            if lg["running"]:
                continue
            if not lg["finished"] and lg["state"] == "verify_required" and now - lg["since"] > LOGIN_VERIFY_KEEP:
                lg.update(state="expired", verify_kind=None, error="验证超时，请重新扫码", finished=True)
                to_close.append(lg)
            elif now - lg["created"] > LOGIN_KEEP:
                del self._logins[lg["id"]]
                if not lg["finished"]:
                    lg["finished"] = True
                    to_close.append(lg)
        return to_close

    @staticmethod
    def _close_driver(login: dict[str, Any]) -> None:
        try:
            login["driver"].close()
        except Exception:
            pass

    def _drive_login(self, login: dict[str, Any]) -> None:
        """问登录器，直到成功、过期、出错、被取消，或要求二次验证（那时先返回，等 submit_login_verification 再接着跑）。"""
        driver = login["driver"]
        finished = True
        try:
            if not login["started"]:
                login["started"] = True
                driver.start()
                self._set(login, state="waiting", qr=driver.qr_png())
            last = None
            while not login["cancelled"]:
                if self.clock() - login["created"] > LOGIN_TIMEOUT:
                    self._set(login, state="expired", verify_kind=None)
                    return
                status = driver.poll() or {}
                if login["cancelled"]:
                    return
                state = status.get("state")
                # 要换二维码：刚好登录成功或要二次验证的不丢掉，照常往下走；其余（含被叫停回来的「过期」）换登录器
                if login["refresh"] and state not in ("ok", "verify_required"):
                    driver = self._restart_driver(login, driver)
                    last = None
                    continue
                qr = driver.qr_png()
                if qr is not None:
                    self._set_unless_refreshing(login, qr=qr)
                if state == "ok":
                    self._finish_login(login, driver.result())
                    return
                if state in ("expired", "error"):
                    error = "" if state == "expired" else str(status.get("error") or "登录失败，请重新扫码")
                    self._set(login, state=state, verify_kind=None, error=error)
                    return
                if state == "verify_required":
                    finished = False
                    self._set(login, state=state, verify_kind=status.get("verify_kind") or "sms",
                              error=str(status.get("error") or ""), since=self.clock(), refresh=False)
                    return
                # verifying：验证码通过、平台还没跳走（登录器报的）——照样给页面，弹窗继续转圈，不退回「扫码」
                state = state if state in REFRESHABLE or state == "verifying" else "waiting"
                self._set_unless_refreshing(login, state=state, verify_kind=None, error="")
                if state == last:
                    self._sleep(LOGIN_POLL)
                last = state
        except Exception as e:
            finished = True
            self._set(login, state="error", verify_kind=None, error=f"登录失败：{e}")
        finally:
            with self._lock:
                login["running"] = False
                if login["cancelled"]:
                    finished = True
                close = finished and not login["finished"]
                if finished:
                    login["finished"] = True
            if close:
                self._close_driver(login)

    def _finish_login(self, login: dict[str, Any], result: dict[str, Any]) -> None:
        uid = str(result.get("uid") or "")
        state = result.get("session_state")
        if not uid or not isinstance(state, dict):
            self._set(login, state="error", verify_kind=None, error="没有读到账号信息，请重新扫码")
            return
        if not state.get("uid") and not state.get("finder_username"):
            # 浏览器扫码登录器（抖音、小红书）存的会话只有 cookie 和资料夹：补上这次扫到的 uid。客户端从一开始就知道
            # 自己是谁，下面关旧浏览器（release_browser）用的 key 才和平时开浏览器用的一样（抖音是「douyin:<uid>」）——
            # 不补的话抖音关的是「douyin:没有 uid 时的资料夹」，开着旧登录的浏览器留在池里，重新扫码后还拿旧 cookie。存进库的也带上
            state = {**state, "uid": uid}
        nickname = str(result.get("nickname") or "")
        avatar = str(result.get("avatar") or "")
        platform, target = login["platform"], login["target"]
        if login.get("strict") and not self._is_target(platform, target, uid):
            # 「只更新指定号」：扫到别的号就失败，一个号都不碰（不补做别的号的绑定、不存 cookie、不认领登录器留下的东西）
            self._set(login, state="error", verify_kind=None, error=WRONG_TARGET)
            return
        client = self._client(platform, state)
        with self._attach_lock:         # 和解绑互斥：要么解绑看到这次登录的结果，要么这次登录看到取消
            if login["cancelled"]:
                return
            if login.get("strict") and not self._is_target(platform, target, uid, bound_only=True):
                self._set(login, state="error", verify_kind=None, error=WRONG_TARGET)     # 刚好被解绑
                return
            now = int(self.clock())
            self._complete_pending_bind(platform, uid)      # 上一次绑定写到一半断了：先补完
            prior = self.storage.find_account(platform, uid)
            owner = login["owner_id"]
            if owner is None and target is not None and prior is None:
                # 管理员替别人更新登录、扫到的是一个全新的号：归原来那个号的擁有者，不变成没人管的号
                target_acct = self.storage.get_account(target)
                owner = None if target_acct is None or target_acct["owner_id"] is None else int(target_acct["owner_id"])
            unbound = prior is not None and prior["status"] == "unbound"
            # 解绑过的号换了擁有者：前一个人给这个号设的人设、规则、快捷回复、暂停都不该留给新的人
            reset = unbound and prior["owner_id"] is not None and owner is not None and owner != int(prior["owner_id"])
            # 没有擁有者的旧号被人认领：也是换了擁有者，之前排的回复不能不经新主人确认就发
            claimed = prior is not None and prior["owner_id"] is None and owner is not None
            review = prior is None or unbound or claimed    # 新绑定（含解绑后重新绑定、认领）先用「我确认后发」
            marker = self._pending_key(platform, uid) if reset or review else None
            if marker is not None:
                # 先把「这次绑定还要做什么」记进库，再改账号：upsert 之后哪一句写失败了（断线的写入不重试），
                # 下次绑定这个号或启动引擎时照着补做，不会因为号已经是 active 就漏掉
                self.storage.set_setting(*marker, {"uid": uid, "owner": owner, "reset": reset, "review": review,
                                                   "claimed": claimed})
            try:
                # 按 (平台, uid) 找号：扫到的是别的号就更新那个号，绝不把它的 cookie 存到指定的号名下
                aid, created = self.storage.upsert_account(platform, uid, nickname, avatar, now, owner_id=owner)
            except OwnershipError:
                if marker is not None:
                    self._forget_marker(marker)
                self._set(login, state="error", verify_kind=None, nickname=nickname, error=OWNED_MESSAGE)
                return
            if marker is not None:
                self._apply_bind(aid, reset=reset, review=review, claimed=claimed)
                self.storage.delete_setting(*marker)
            self.storage.save_session(aid, state, self.cipher, now)
            self.storage.set_account_status(aid, "active")
            self.invalidate_config(aid)
            engine, new = self._engine_for(aid)
        # 这个号在浏览器池里可能还开着一个旧浏览器，拿的是旧登录（cookie 只在浏览器启动时写，新登录进不去），
        # 也占着资料夹（改不了名）：先关掉，下次要用时按新 cookie 重开。关不掉也照样登录成功
        release = getattr(client, "release_browser", None)
        if callable(release):
            try:
                release()
            except Exception:
                pass
        # 号确认归这次扫码的人、会话也存好了，登录器才认领它留下的东西（浏览器登录器：临时资料夹改名成这个号的）。
        # 号属于别人（上面 OwnershipError 已返回）就不会走到这里：那个号的资料夹绝不被这次登录换掉
        commit = getattr(login["driver"], "commit", None)
        if callable(commit):
            try:
                commit()
            except Exception:
                pass                    # 认领不了也没关系：资料夹只是缓存，客户端用存下的 cookie 重建
        try:
            engine.use_client(client)   # 要等引擎的锁（可能正在同步）：不拿着 _attach_lock 等
            if new:
                engine.start(run_thread=self._run_threads and not self._stopped)
        except BaseException:
            if new:
                self._discard(aid, engine)
            raise
        self.storage.log("info", f"登录成功：{nickname}", now, account_id=aid)
        note = "" if target is None or target == aid else \
            f"你扫的是「{nickname}」，已更新到这个账号；原来的账号仍需重新扫码"
        self._set(login, state="ok", verify_kind=None, nickname=nickname, account_id=aid, note=note, error="")

    def _is_target(self, platform: str, target: int | None, uid: str, bound_only: bool = False) -> bool:
        """扫到的 (平台, uid) 就是指定的那个号（bound_only：而且它现在不是解绑的）。"""
        acct = None if target is None else self.storage.get_account(target)
        return (acct is not None and acct["platform"] == platform and str(acct["uid"]) == uid
                and not (bound_only and acct["status"] == "unbound"))

    @staticmethod
    def _pending_key(platform: str, uid: str) -> tuple[str, str]:
        """「绑定还没做完」标记存在哪：按 (平台, uid) 算，账号还没建出来之前就能写。"""
        return f"platform:{platform}", PENDING_BIND + hashlib.sha256(uid.encode("utf-8")).hexdigest()[:32]

    def _complete_pending_bind(self, platform: str, uid: str) -> None:
        """上一次绑定在改了账号之后、做完清除或「我确认后发」之前失败了：现在补做，再擦掉标记。
        标记只在擁有者就是那次绑定的人时照做（号存在、擁有者对得上）；否则直接擦掉。

        号现在是 unbound 也照做：「绑定中途写库失败 → 新负责人先解绑、再自己重新绑定」时，那次重新绑定的
        擁有者没变（不算换人），不会再清运营人；不在这里补，前一个负责人设的运营人就永远留着。
        reset／claimed 只可能是那次 upsert 已经生效（擁有者已改成标记里的人）后才对得上，补做是安全的。"""
        scope, name = self._pending_key(platform, uid)
        marker = self.storage.get_setting(scope, name)
        if marker is None:
            return
        acct = self.storage.find_account(platform, uid)
        if (isinstance(marker, dict) and marker.get("uid") == uid and acct is not None
                and (marker.get("owner") is None or acct["owner_id"] == marker.get("owner"))):
            self._apply_bind(int(acct["id"]), reset=bool(marker.get("reset")), review=bool(marker.get("review")),
                             claimed=bool(marker.get("claimed")))
        self.storage.delete_setting(scope, name)

    def _apply_bind(self, aid: int, *, reset: bool, review: bool, claimed: bool = False) -> None:
        if reset or claimed:
            # 新负责人通过绑定接手（解绑过的号换人重新绑定、没有负责人的旧号被人认领）：之前设的运营人，
            # 新负责人没同意让他们看，清空（及其补充裁决）。最先做：缩短前运营人看得到新负责人设置的那段时间。
            # 不放进 reset_account_settings：管理员转移也调它，转移时运营人要保留
            self.storage.clear_operators(aid)
            # 前一个负责人那里「要处理的事」不归新负责人：清掉（备注描述的是这个号，留着）
            self.storage.set_account_meta(aid, attention="")
        if reset:
            self.storage.reset_account_settings(aid)
        if review:
            self._start_in_review(aid)
            # 先让设置缓存失效：认领的号引擎已经在跑，拟稿写进队列后会再问一次模式，问到「我确认后发」就退回
            self.invalidate_config(aid)
            # 库里留着的「待发送」（解绑前排好的、旧版解绑没撤回的、认领前别人排的）撤回等确认。
            # 引擎不看回复模式、只看队列，光改成「我确认后发」挡不住它们
            service.hold_all(self.storage.view(aid))
        self.invalidate_config(aid)

    def _forget_marker(self, marker: tuple[str, str]) -> None:
        try:
            self.storage.delete_setting(*marker)
        except Exception:
            pass    # 擦不掉也无害：擁有者对不上，补做时会被当成过期标记擦掉

    def _start_in_review(self, aid: int) -> None:
        """新绑定的号先用「我确认后发」：免得一绑上就用通用人设去回最近几天的旧评论。"""
        scope = f"account:{aid}"
        overrides = self.storage.get_setting(scope, "overrides", {})
        overrides = dict(overrides) if isinstance(overrides, dict) else {}
        reply = overrides.get("reply")
        overrides["reply"] = {**(reply if isinstance(reply, dict) else {}), "mode": NEW_ACCOUNT_MODE}
        self.storage.set_setting(scope, "overrides", overrides)

    def _engine_for(self, aid: int) -> tuple[Engine, bool]:
        """（拿着 _attach_lock 调用）这个号现有的引擎，或者新建并登记一个（还没启动）。返回 (引擎, 是否新建)。"""
        acct = self.storage.get_account(aid)
        with self._lock:
            engine = self._engines.get(aid)
        if engine is not None:
            if acct is not None:
                engine.account = dict(acct)
            return engine, False
        engine = self._new_engine(acct)
        self._register(aid, engine)
        return engine, True
