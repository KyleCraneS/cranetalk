"""浏览器池：每个账号一个 Chrome 109 进程（独立资料夹），原始 CDP 控制。

调用方（引擎线程、FastAPI 的同步接口）都是同步的：BrowserPool 自己开一个 asyncio 事件循环线程，
对外的方法用 run_coroutine_threadsafe(...).result(超时) 等结果。

    pool = BrowserPool(cfg, root); pool.start()          # 一个服务进程只建一个池，web 和引擎共用
    with pool.page("acct-12", pool.profile_root / "acct-12", cookies=saved) as page:
        page.goto("https://creator.douyin.com/")
        r = page.fetch("https://creator.douyin.com/aweme/v1/...", method="POST", body="...")
    pool.stop()

- 资料夹必须是 profile_root（默认 data/browser）的直接子目录；同一个 profile_root 同时只能有一个池（独占锁）。
- 同一个 key 同时只给一个调用者，其他调用者最多等 call_timeout 秒，等不到抛 BrowserBusy。
- 每个调用都有超时；超时、断线、标签页崩溃或被分离 → 这个 key 的浏览器整棵进程树杀掉，下次 page() 重开。
- 常驻数、同时启动数有上限；空闲超时、开太久（一天）的由 sweep() 回收，start() 起的后台线程每分钟调一次。
- 浏览器进程放进「本进程退出就全部结束」的 Windows 作业对象：Python 被强杀也不留孤儿；
  万一作业对象用不了，下次 start() 按 pid 文件（主人已不在才动）清理。
- 日志只记 key、动作、耗时、错误类型；不记网址、cookie、页面内容和请求体。
"""
from __future__ import annotations

import asyncio
import atexit
import base64
import concurrent.futures
import functools
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Coroutine, Iterator
from urllib.parse import urlsplit

from ..config import browser_settings
from .cdp import BrowserError, CdpConnection, CdpError, CdpTimeout

log = logging.getLogger("sph_reply.browser")

CHROME_CANDIDATES = (
    "C:/Program Files/Google/Chrome/Application/chrome.exe",
    "C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
    "C:/Program Files/Microsoft/Edge/Application/msedge.exe",
    "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
)
LOCAL_CHROMIUM = ("spikes", "browser109", "chrome-win", "chrome.exe")   # 本机开发用，相对项目根
CHROME_ARGS = (
    "--headless",                     # 老式 headless：109 上成熟的那一种（服务器实测可用）
    "--disable-gpu",                  # Windows 上老式 headless 需要
    "--remote-debugging-port=0",      # 随机端口，从资料夹里的 DevToolsActivePort 读
    # 闸门 ② 裁决（接受）：调试端口只绑本机回环（Chrome 默认 127.0.0.1），故意不加 --remote-debugging-address。
    # 能连本机回环的进程本来就能解开服务器上 LocalMachine DPAPI 加密的数据库密码，调试端口不增加新的攻击面。
    "--no-first-run",
    "--no-default-browser-check",
    "--lang=zh-CN",
    "--window-size=1366,900",
    "--disable-blink-features=AutomationControlled",   # 否则 navigator.webdriver 为 true
)
# setUserAgentOverride 的 acceptLanguage 是语言列表，q 值由 Chrome 自己加：传 "zh-CN,zh" → 请求头
# Accept-Language: zh-CN,zh;q=0.9（实测；直接传 "zh-CN,zh;q=0.9" 会变成 "zh-CN,zh;q=0.9;q=0.9"）
ACCEPT_LANGUAGE = "zh-CN,zh"
PORT_FILE = "DevToolsActivePort"
PID_FILE = "sph-chrome.pid"           # 浏览器和主人（开它的 Python）的进程号＋创建时间
LOCK_FILE = ".sph-pool.lock"          # profile_root 下的独占锁：同一时间只有一个池管这些资料夹
SWEEP_EVERY = 60
MAX_AGE_SECONDS = 24 * 3600           # 开了超过一天的浏览器，空下来就关掉重开（防内存越涨越多）
COOKIE_FIELDS = frozenset({"name", "value", "url", "domain", "path", "secure", "httpOnly", "sameSite", "expires",
                           "priority", "sameParty", "sourceScheme", "sourcePort", "partitionKey"})
# 收到这些事件说明我们的标签页没了（渲染进程崩溃、被关掉、被分离），浏览器不能再用
BROKEN_SESSION_EVENTS = ("Inspector.targetCrashed", "Inspector.detached")
BROKEN_TARGET_EVENTS = ("Target.detachedFromTarget", "Target.targetCrashed", "Target.targetDestroyed")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class BrowserBusy(BrowserError):
    """这个账号的浏览器正被别人用（或同时启动的太多），限定时间内没等到。"""


# ---------------------------------------------------------------- 找浏览器

def find_chrome(chrome_path: str = "", root: Path | None = None,
                exists: Callable[[Any], bool] = os.path.isfile) -> Path:
    """配置了 chrome_path 就只用它（相对路径按项目根）；没配置按顺序找 Chrome、Edge、项目里的 Chromium 109。"""
    base = Path(root) if root is not None else Path.cwd()
    if chrome_path:
        p = Path(chrome_path)
        if not p.is_absolute():
            p = base / p
        if exists(p):
            return p
        raise BrowserError(f"找不到配置的浏览器 [browser] chrome_path：{p}")
    for p in (*(Path(c) for c in CHROME_CANDIDATES), base.joinpath(*LOCAL_CHROMIUM)):
        if exists(p):
            return p
    raise BrowserError("找不到 Chrome 或 Edge，请在配置 [browser] chrome_path 里指定 chrome.exe 的位置")


def chrome_major(chrome: Path) -> str | None:
    """Chrome／Edge 安装目录里有一个以完整版本号命名的子目录（如 109.0.5414.168），取主版本号；没有返回 None。"""
    try:
        names = [p.name for p in Path(chrome).parent.iterdir()
                 if p.is_dir() and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", p.name)]
    except OSError:
        return None
    if not names:
        return None
    return max(names, key=lambda n: tuple(int(x) for x in n.split("."))).split(".")[0]


# ---------------------------------------------------------------- Windows：进程身份、作业对象、杀进程树

@functools.lru_cache(maxsize=1)
def _kernel32() -> Any:
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    k32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    k32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    return k32


def process_created(pid: Any) -> int | None:
    """Windows：进程还在就返回它的创建时间（FILETIME 整数），不在或查不到返回 None。
    进程号会被重用，所以认进程要「进程号＋创建时间」一起对上。"""
    if sys.platform != "win32" or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    import ctypes
    from ctypes import wintypes
    k32 = _kernel32()
    handle = k32.OpenProcess(0x1000, False, pid)      # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:   # STILL_ACTIVE
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    finally:
        k32.CloseHandle(handle)


def _alive_as(pid: Any, created: Any) -> bool:
    """记录里的进程（进程号＋创建时间）现在还活着。"""
    return bool(created) and process_created(pid) == created


@functools.lru_cache(maxsize=1)
def _self_identity() -> tuple[int, int | None]:
    return os.getpid(), process_created(os.getpid())


_job_lock = threading.Lock()
_job_handle: int | None = None
_job_failed = False


def _create_kill_on_close_job() -> int:
    import ctypes
    from ctypes import wintypes

    class IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in ("ReadOperationCount", "WriteOperationCount",
                                                      "OtherOperationCount", "ReadTransferCount",
                                                      "WriteTransferCount", "OtherTransferCount")]

    class BasicLimit(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER), ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class ExtendedLimit(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BasicLimit), ("IoInfo", IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = _kernel32()
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    info = ExtendedLimit()
    info.BasicLimitInformation.LimitFlags = 0x2000                 # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):   # ExtendedLimitInformation
        err = ctypes.WinError(ctypes.get_last_error())
        k32.CloseHandle(job)
        raise err
    return job


def bind_to_lifetime(pid: int) -> bool:
    """Windows：把进程放进一个作业对象，这个 Python 进程一退出（包括被强杀），系统就把它连同子进程一起结束。
    作业对象的句柄整个进程只开一个、从不关闭。做不到（非 Windows、权限、嵌套限制）返回 False 并记日志，不影响启动。"""
    global _job_handle, _job_failed
    if sys.platform != "win32":
        return False
    import ctypes
    with _job_lock:
        if _job_handle is None and not _job_failed:
            try:
                _job_handle = _create_kill_on_close_job()
            except OSError as exc:
                _job_failed = True
                log.warning("建不了作业对象（%s），Python 被强杀时浏览器会留下来，要靠下次启动清理", type(exc).__name__)
        job = _job_handle
    if not job:
        return False
    k32 = _kernel32()
    handle = k32.OpenProcess(0x0100 | 0x0001, False, pid)          # PROCESS_SET_QUOTA | PROCESS_TERMINATE
    if not handle:
        log.warning("没能把浏览器进程放进作业对象（打不开进程，错误 %s），Python 被强杀时可能留下浏览器",
                    ctypes.get_last_error())
        return False
    try:
        if not k32.AssignProcessToJobObject(job, handle):
            log.warning("没能把浏览器进程放进作业对象（错误 %s），Python 被强杀时可能留下浏览器", ctypes.get_last_error())
            return False
        return True
    finally:
        k32.CloseHandle(handle)


def kill_tree(pid: int) -> None:
    """连子进程一起杀（Chrome 的渲染、GPU、网络进程都是它的子进程）。"""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, creationflags=_NO_WINDOW)
    else:
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            os.kill(pid, signal.SIGKILL)


def _lock_root(root: Path) -> int:
    """在 profile_root 放一个独占锁文件并锁住（进程退出时系统自动放开）。已被别的池锁住 → BrowserError。"""
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if sys.platform == "win32":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise BrowserError(f"浏览器资料夹 {root} 已经被另一个浏览器池占用：一个服务进程只能建一个 BrowserPool"
                           "（web 和引擎要共用同一个）；服务在运行时不要另开命令行去同步或发送") from None
    return fd


def _unlock_root(fd: int) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    finally:
        os.close(fd)


# ---------------------------------------------------------------- 起浏览器

class ChromeProcess:
    """用 subprocess.Popen 起的一个浏览器。持有 Popen（Windows 上进程句柄不放，进程号就不会被重用）。"""

    def __init__(self, popen: subprocess.Popen, profile: Path) -> None:
        self.popen = popen
        self.pid = popen.pid
        self.profile = profile
        self.ws_url = ""

    def alive(self) -> bool:
        return self.popen.poll() is None

    def kill(self) -> None:
        if self.popen.poll() is None:
            try:
                kill_tree(self.pid)
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                self.popen.wait(10)
            except subprocess.TimeoutExpired:
                self.popen.kill()
        try:
            (self.profile / PID_FILE).unlink(missing_ok=True)
        except OSError:
            pass


def reduced_ua(major: str) -> str:
    """真 Chrome 107 起的桌面「缩减版」UA：系统一律 Windows NT 10.0，版本一律 <主版本>.0.0.0。"""
    return (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{major}.0.0.0 Safari/537.36")


class ChromeLauncher:
    """默认的启动方式：老式 headless、随机调试端口，等资料夹里出现 DevToolsActivePort。

    user_agent：启动参数 --user-agent（让 Worker 发的请求也不带 HeadlessChrome）。能从安装目录的版本号子目录
    算出来就一开始就用；算不出来（例如解压版 Chromium）由池在第一次启动拿到版本号后填上。"""

    def __init__(self, chrome: Path, timeout: float = 30) -> None:
        self.chrome = Path(chrome)
        self.timeout = timeout
        major = chrome_major(self.chrome)
        self.user_agent: str | None = reduced_ua(major) if major else None

    def args(self, profile: Path) -> list[str]:
        args = [str(self.chrome), *CHROME_ARGS]
        if self.user_agent:
            args.append(f"--user-agent={self.user_agent}")
        return [*args, f"--user-data-dir={profile}", "about:blank"]

    def __call__(self, profile: Path) -> ChromeProcess:
        profile = Path(profile)
        profile.mkdir(parents=True, exist_ok=True)
        port_file = profile / PORT_FILE
        port_file.unlink(missing_ok=True)            # 上次留下的旧端口不能用
        extra: dict[str, Any] = {"creationflags": _NO_WINDOW} if sys.platform == "win32" else {"start_new_session": True}
        popen = subprocess.Popen(self.args(profile), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, **extra)
        bind_to_lifetime(popen.pid)                  # 尽早放进作业对象（之后它开的子进程自动也在里面）
        proc = ChromeProcess(popen, profile)
        try:
            owner_pid, owner_created = _self_identity()
            (profile / PID_FILE).write_text(json.dumps({
                "pid": popen.pid, "created": process_created(popen.pid),
                "owner_pid": owner_pid, "owner_created": owner_created}), encoding="utf-8")
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    parts = port_file.read_text(encoding="utf-8").split()
                except OSError:
                    parts = []
                if len(parts) >= 2 and parts[0].isdigit():
                    break
                if popen.poll() is not None:
                    raise BrowserError(f"浏览器启动后马上退出了（退出码 {popen.returncode}），"
                                       "可能这个资料夹正被另一个浏览器占用")
                if time.monotonic() > deadline:
                    raise BrowserError(f"浏览器 {self.timeout:g} 秒内没有打开调试端口")
                time.sleep(0.1)
            proc.ws_url = f"ws://127.0.0.1:{int(parts[0])}{parts[1]}"
            return proc
        except BaseException:
            proc.kill()
            raise


# ---------------------------------------------------------------- UA、cookie

_WIN_PLATFORM_VERSION = {(6, 1): "0.1.0", (6, 2): "0.2.0", (6, 3): "0.3.0"}


def _platform_version(user_agent: str) -> str:
    """客户端提示里的 Windows 版本：UA 里是真实系统（不是缩减版的 10.0）就用它，否则问本机（浏览器就在本机）。"""
    m = re.search(r"Windows NT (\d+)\.(\d+)", user_agent)
    nt = (int(m.group(1)), int(m.group(2))) if m else None
    if (nt is None or nt == (10, 0)) and sys.platform == "win32":
        v = sys.getwindowsversion()
        nt = (v.major, v.minor)
    return _WIN_PLATFORM_VERSION.get(nt, "10.0.0")


def ua_override(version: dict) -> dict | None:
    """老式 headless 的 UA 带 HeadlessChrome、navigator.userAgentData 的品牌是空的：换成和真 Chrome 109
    一样的缩减版 UA，补上客户端提示（版本保持真实的 109，不冒充新版）和 Accept-Language。
    版本号从 Browser.getVersion 的 product（总是 HeadlessChrome/x.y.z.w，不受 --user-agent 影响）取。
    不是 headless 返回 None。"""
    product = str(version.get("product") or "")
    user_agent = str(version.get("userAgent") or "")
    if "Headless" not in product and "HeadlessChrome" not in user_agent:
        return None
    m = re.search(r"Chrome/((\d+)[\d.]*)", product) or re.search(r"Chrome/((\d+)[\d.]*)", user_agent)
    full, major = (m.group(1), m.group(2)) if m else ("109.0.0.0", "109")
    brands = [("Not_A Brand", "99"), ("Google Chrome", major), ("Chromium", major)]
    return {
        "userAgent": reduced_ua(major),
        "acceptLanguage": ACCEPT_LANGUAGE,
        "platform": "Win32",
        "userAgentMetadata": {
            "brands": [{"brand": b, "version": v} for b, v in brands],
            "fullVersionList": [{"brand": b, "version": full if v == major else "99.0.0.0"} for b, v in brands],
            "fullVersion": full,
            "platform": "Windows",
            "platformVersion": _platform_version(user_agent),
            "architecture": "x86",
            "bitness": "64",
            "model": "",
            "mobile": False,
            "wow64": False,
        },
    }


def clean_cookies(cookies: list[dict]) -> list[dict]:
    """Storage.getCookies 拿到的 cookie 带 size、session 等只读字段；写回去之前只留 CookieParam 认的字段。
    会话 cookie（expires ≤ 0）不带 expires。"""
    out = []
    for c in cookies or []:
        if not isinstance(c, dict) or not c.get("name"):
            continue
        d = {k: v for k, v in c.items() if k in COOKIE_FIELDS}
        exp = d.get("expires")
        if c.get("session") or isinstance(exp, bool) or not isinstance(exp, (int, float)) or exp <= 0:
            d.pop("expires", None)
        out.append(d)
    return out


def drop_older_cookies(mine: list[dict], have: list[dict]) -> list[dict]:
    """浏览器启动时要写进去的 cookie（mine，已经 clean_cookies）里，去掉浏览器资料夹里已经有的、到期时间更晚的同名 cookie
    （name＋domain＋path 相同）：资料夹里的是页面自己续过的新登录，库里存的是更早那份，写进去会把新的盖成旧的
    （服务器重启后登录莫名失效）。只有两边都有到期时间、而且浏览器这份严格更晚才不写；会话 cookie（没有到期时间）
    分不出新旧，照旧写。重新扫码拿到的登录到期时间更晚，照样写得进去。"""
    best: dict[tuple, float] = {}
    for c in have or []:
        exp = c.get("expires") if isinstance(c, dict) else None
        if isinstance(c, dict) and not c.get("session") and isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > 0:
            best[(c.get("name"), c.get("domain"), c.get("path") or "/")] = exp
    out = []
    for c in mine:
        exp = c.get("expires")
        theirs = best.get((c.get("name"), c.get("domain"), c.get("path") or "/"))
        if theirs is not None and isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > 0 and theirs > exp:
            continue
        out.append(c)
    return out


def _js_error(details: dict) -> str:
    exc = details.get("exception") or {}
    desc = str(exc.get("description") or details.get("text") or "页面脚本出错").splitlines()[0]
    return desc[:200]


# ---------------------------------------------------------------- 池

class _Entry:
    def __init__(self, key: str, profile: Path, proc: Any, now: float) -> None:
        self.key = key
        self.profile = profile
        self.proc = proc
        self.conn: CdpConnection | None = None
        self.target_id = ""
        self.session_id = ""
        self.started = now
        self.last_used = now
        self.dead = False
        self.broken = ""              # 非空＝标签页没了（崩溃、被关、被分离），原因是事件名

    def healthy(self) -> bool:
        if self.dead or self.broken or self.conn is None or self.conn.closed:
            return False
        try:
            return bool(self.proc.alive())
        except Exception:  # noqa: BLE001
            return False


class Page:
    """一个账号浏览器里的那个标签页（同步接口）。只在 pool.page(...) 的 with 块里有效，离开后调用抛 BrowserError。"""

    def __init__(self, pool: "BrowserPool", entry: _Entry) -> None:
        self._pool = pool
        self._e = entry
        self._valid = True
        # 最近一次 capture／click_capture／eval_capture 里，名单路径上页面发出了、却没收到响应的请求（失败或等满还没回）：
        # [{"path", "failed"（Chrome 的失败原因，没失败＝还没回时是空字符串）}]。只当失败证据，返回值不含它们
        self.unanswered: list[dict[str, str]] = []

    @property
    def key(self) -> str:
        return self._e.key

    # ---- 对外的方法

    def goto(self, url: str, wait_seconds: float = 6) -> None:
        """打开网址，等到页面 load 事件，最多等 wait_seconds 秒（单页应用之后的内容请调用方自己轮询）。"""
        wait = max(0.0, float(wait_seconds))
        self._call("goto", self._goto(url, wait), extra=wait)

    def evaluate(self, expr: str, await_promise: bool = False) -> Any:
        """在页面里执行表达式，返回 JSON 化后的值（undefined → None）。页面里抛异常 → CdpError。"""
        return self._call("evaluate", self._evaluate(expr, await_promise))

    def fetch(self, url: str, method: str = "GET", body: str | None = None, headers: dict | None = None) -> dict:
        """在页面里发 fetch（带上这个站点的 cookie，签名由站点自己的 JS 处理），返回 {"status", "text"}。"""
        opts: dict[str, Any] = {"method": method, "credentials": "include"}
        if headers:
            opts["headers"] = dict(headers)
        if body is not None:
            opts["body"] = body
        expr = (f"fetch({json.dumps(url)}, {json.dumps(opts)})"
                ".then(async r => ({status: r.status, text: await r.text()}))")
        r = self._call("fetch", self._evaluate(expr, True))
        if not isinstance(r, dict):
            raise CdpError("fetch", "页面返回的格式不对")
        return {"status": int(r.get("status") or 0), "text": str(r.get("text") or "")}

    def capture(self, url: str, paths: list[str], wait_seconds: float = 15, settle: float = 0.0) -> list[dict]:
        """打开网址，记下页面自己发出的、路径（不含参数）在 paths 里的请求的响应：[{"url", "status", "text"}]，按收到的顺序；
        页面发的请求带请求体（POST）时多一个 "post"（请求体原文）。
        自己不发请求，只读页面已经拿到的响应（Network.getResponseBody）。paths 每个都拿到一个就提前返回，最多等 wait_seconds 秒。
        settle > 0：这些路径都收完后，还要等到它们连续 settle 秒没有新请求、新响应、新完成（而且没有还在路上的）才返回——页面
        可能一口气发好几个同一路径的请求（例如抖音主页自己连发 3 页作品列表），第一个收完就返回会丢掉后面的。
        这时录制开始前就已经在途的响应（没见过它的 requestWillBeSent）读不到正文，条目带 "late": True、text 是空串。"""
        wait = max(0.0, float(wait_seconds))
        return self._call("capture", self._capture(url, list(paths), wait, max(0.0, float(settle))), extra=wait)

    def click(self, element_js: str) -> bool:
        """像人一样点一个元素：先滚到视野中间，再在它中心发真的鼠标移动、按下、松开。
        element_js 是求值结果为元素或 null 的 JS 表达式。找不到元素返回 False、什么都不做（不抛异常：
        _call 会把非 CdpError 的异常当成浏览器坏了而关掉浏览器）。"""
        return bool(self._call("click", self._click(element_js)))

    def insert_text(self, text: str) -> None:
        """往当前有焦点的元素插入文字（Input.insertText：emoji、换行外的字符原样进去，不触发按键）。"""
        self._call("insert_text", self._send("Input.insertText", {"text": str(text)}))

    def click_capture(self, element_js: str, paths: list[str], wait_seconds: float = 15,
                      settle: float = 0.0) -> list[dict] | None:
        """先开始记请求，再点元素，再等响应；返回格式同 capture（含 settle）。找不到元素返回 None（没点、也没记）。"""
        wait = max(0.0, float(wait_seconds))
        return self._call("click_capture", self._record(list(paths), wait, lambda: self._click(element_js),
                                                        max(0.0, float(settle))), extra=wait)

    def eval_capture(self, expr: str, paths: list[str], wait_seconds: float = 10, settle: float = 0.0) -> list[dict]:
        """先开始记请求，再在页面里执行 expr（例如滚动评论区），再等响应；返回格式同 capture（含 settle）。"""
        wait = max(0.0, float(wait_seconds))

        async def trigger() -> bool:
            await self._evaluate(expr, True)
            return True

        return self._call("eval_capture", self._record(list(paths), wait, trigger, max(0.0, float(settle))),
                          extra=wait)

    def wheel_capture(self, x: float, y: float, delta_y: float, paths: list[str], wait_seconds: float = 10,
                      settle: float = 0.0) -> list[dict]:
        """先开始记请求，再在 (x, y) 处发一个真实的鼠标滚轮事件（Input.dispatchMouseEvent mouseWheel，和使用者自己滚鼠标
        一样的输入，不改指纹、不自己发请求），再等响应；返回格式同 capture（含 settle）。页面自己决定要不要加载下一批。"""
        wait = max(0.0, float(wait_seconds))

        async def trigger() -> bool:
            await self._send("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": float(x), "y": float(y),
                                                           "deltaX": 0, "deltaY": float(delta_y)})
            return True

        return self._call("wheel_capture", self._record(list(paths), wait, trigger, max(0.0, float(settle))),
                          extra=wait)

    def screenshot(self, clip: dict | None = None, fmt: str = "png", quality: int | None = None) -> bytes:
        params: dict[str, Any] = {"format": "jpeg" if fmt == "jpeg" else "png"}
        if params["format"] == "jpeg" and quality is not None:
            params["quality"] = max(1, min(100, int(quality)))
        if clip:
            params["clip"] = {"scale": 1, **clip}
        r = self._call("screenshot", self._send("Page.captureScreenshot", params))
        return base64.b64decode(r.get("data") or "")

    def viewport(self) -> dict:
        """画面的 CSS 宽高 {"width", "height"}（截图不带 clip 时就是这么大）。"""
        r = self.evaluate("({w: innerWidth, h: innerHeight})")
        r = r if isinstance(r, dict) else {}
        return {"width": int(r.get("w") or 0), "height": int(r.get("h") or 0)}

    def mouse_path(self, points: list[dict]) -> int:
        """把使用者自己的一次鼠标动作原样发给页面（人工过验证）：points 是 [{x, y, t}]（CSS 坐标、毫秒，t 递增）。
        多个点＝按下—移动…—松开，按 t 的间隔发；只有一个点＝单击。程序自己从不调用它，只转发网页上人拖的轨迹。
        返回发了几个点。"""
        pts = [(float(p["x"]), float(p["y"]), float(p.get("t") or 0)) for p in points or []]
        if not pts:
            return 0
        t0 = pts[0][2]
        span = max(0.0, (pts[-1][2] - t0) / 1000.0)

        async def run() -> int:
            x, y, _ = pts[0]
            await self._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
            await self._send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left",
                                                          "buttons": 1, "clickCount": 1})
            last = t0
            for px, py, pt in pts[1:]:
                gap = max(0.0, (pt - last) / 1000.0)
                if gap:
                    await asyncio.sleep(gap)
                last = pt
                await self._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": px, "y": py,
                                                              "button": "left", "buttons": 1})
                x, y = px, py
            await self._send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left",
                                                          "buttons": 0, "clickCount": 1})
            return len(pts)

        return self._call("mouse_path", run(), extra=span)

    def cookies(self) -> list[dict]:
        r = self._call("cookies", self._send("Storage.getCookies", {}, browser_level=True))
        return list(r.get("cookies") or [])

    def set_cookies(self, cookies: list[dict]) -> None:
        self._call("set_cookies", self._send("Storage.setCookies", {"cookies": clean_cookies(cookies)},
                                             browser_level=True))

    def url(self) -> str:
        return str(self.evaluate("location.href") or "")

    # ---- 内部

    async def _send(self, method: str, params: dict, browser_level: bool = False) -> dict:
        sid = None if browser_level else self._e.session_id
        return await self._e.conn.send(method, params, session_id=sid, timeout=self._pool.call_timeout)

    async def _evaluate(self, expr: str, await_promise: bool) -> Any:
        r = await self._send("Runtime.evaluate", {"expression": expr, "returnByValue": True,
                                                  "awaitPromise": bool(await_promise)})
        if r.get("exceptionDetails"):
            raise CdpError("Runtime.evaluate", _js_error(r["exceptionDetails"]))
        return (r.get("result") or {}).get("value")

    async def _goto(self, url: str, wait: float) -> None:
        conn, sid = self._e.conn, self._e.session_id
        loaded = asyncio.Event()

        def on_load(_params: dict, session_id: str | None) -> None:
            if session_id == sid:
                loaded.set()

        conn.on("Page.loadEventFired", on_load)
        try:
            r = await conn.send("Page.navigate", {"url": url}, session_id=sid, timeout=self._pool.call_timeout)
            if r.get("errorText"):
                raise CdpError("Page.navigate", str(r["errorText"])[:200])
            if wait > 0:
                try:
                    await asyncio.wait_for(loaded.wait(), wait)
                except asyncio.TimeoutError:
                    pass
        finally:
            conn.off("Page.loadEventFired", on_load)

    async def _click(self, element_js: str) -> bool:
        pt = await self._evaluate(
            f"(() => {{ const el = ({element_js}); if (!el) return null;"
            " el.scrollIntoView({block: 'center'}); const r = el.getBoundingClientRect();"
            " return {x: r.left + r.width / 2, y: r.top + r.height / 2}; })()", False)
        if not isinstance(pt, dict):
            return False
        x, y = float(pt["x"]), float(pt["y"])
        await self._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        for kind in ("mousePressed", "mouseReleased"):
            await self._send("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "button": "left",
                                                          "clickCount": 1})
        return True

    async def _capture(self, url: str, paths: list[str], wait: float, settle: float = 0.0) -> list[dict]:
        async def navigate() -> bool:
            r = await self._send("Page.navigate", {"url": url})
            if r.get("errorText"):
                raise CdpError("Page.navigate", str(r["errorText"])[:200])
            return True

        return await self._record(paths, wait, navigate, settle) or []

    async def _record(self, paths: list[str], wait: float, trigger: Callable[[], Coroutine],
                      settle: float = 0.0) -> list[dict] | None:
        """登记 Network 事件 → 触发（trigger 是 async 回调，返回 False 表示没触发成）→ 等所有路径收完 → 取响应内容 → 解除登记。
        没触发成就返回 None。"""
        conn, sid, t = self._e.conn, self._e.session_id, self._pool.call_timeout
        hits: dict[str, dict] = {}            # requestId -> {"url", "status"}，按收到的顺序
        ended: set[str] = set()               # 已经收完（或失败）的 requestId
        preflights: set[str] = set()          # 跨站请求的预检（OPTIONS）：没有内容，不是页面要的响应
        bodies: dict[str, str] = {}           # requestId -> 页面发出的请求体（POST 才有；太大时 Chrome 不给，就没有）
        sent: dict[str, str] = {}             # requestId -> 路径：名单路径上页面发出的请求（不含预检）
        failed: dict[str, str] = {}           # requestId -> Chrome 给的失败原因
        late: set[str] = set()                # settle > 0 时：录制开始前就在途的响应（没见过它的请求），读不到正文
        last = [0.0]                          # 名单路径上最近一次有动静的时刻（settle 用）
        self.unanswered = []

        def on_request(p: dict, session_id: str | None) -> None:
            if session_id != sid:
                return
            req = p.get("request") or {}
            if str(req.get("method") or "").upper() == "OPTIONS":
                preflights.add(str(p.get("requestId")))
                return
            if isinstance(req.get("postData"), str):
                bodies[str(p.get("requestId"))] = req["postData"]
            path = urlsplit(str(req.get("url") or "")).path
            if path in paths and p.get("requestId"):
                sent[str(p["requestId"])] = path
                last[0] = asyncio.get_running_loop().time()

        def on_response(p: dict, session_id: str | None) -> None:
            resp = p.get("response") or {}
            u = str(resp.get("url") or "")
            rid = str(p.get("requestId") or "")
            if (session_id == sid and rid and urlsplit(u).path in paths and rid not in preflights
                    and p.get("type") != "Preflight"):
                hits[rid] = {"url": u, "status": int(resp.get("status") or 0)}
                last[0] = asyncio.get_running_loop().time()
                if settle > 0 and rid not in sent:
                    late.add(rid)

        def on_end(p: dict, session_id: str | None) -> None:
            if session_id == sid and str(p.get("requestId")) in hits:
                ended.add(str(p["requestId"]))
                last[0] = asyncio.get_running_loop().time()

        def on_failed(p: dict, session_id: str | None) -> None:
            if session_id == sid:
                failed[str(p.get("requestId"))] = str(p.get("errorText") or "")[:80]
            on_end(p, session_id)

        handlers = (("Network.requestWillBeSent", on_request), ("Network.responseReceived", on_response),
                    ("Network.loadingFinished", on_end), ("Network.loadingFailed", on_failed))
        for name, cb in handlers:
            conn.on(name, cb)
        try:
            await conn.send("Network.enable", {}, session_id=sid, timeout=t)
            if not await trigger():
                return None
            loop = asyncio.get_running_loop()
            until = loop.time() + wait
            last[0] = loop.time()
            while loop.time() < until:
                if set(paths) <= {urlsplit(hits[i]["url"]).path for i in ended}:
                    if settle <= 0:
                        break
                    # 还在路上的（发出了没收完）要等；都收完了再安静 settle 秒才算页面发完了
                    if not [r for r in sent if r not in ended] and loop.time() - last[0] >= settle:
                        break
                await asyncio.sleep(0.1)
            out = []
            for rid, info in list(hits.items()):
                text = ""
                if rid in late:
                    out.append({**info, "text": "", "late": True})     # 录制开始前就在途：Chrome 没给它缓存正文
                    continue
                if rid in ended:
                    try:
                        b = await conn.send("Network.getResponseBody", {"requestId": rid}, session_id=sid, timeout=t)
                        raw = str(b.get("body") or "")
                        text = base64.b64decode(raw).decode("utf-8", "replace") if b.get("base64Encoded") else raw
                    except CdpError:          # 请求失败、响应已被丢掉：没有内容
                        pass
                entry = {**info, "text": text}
                if rid in bodies:
                    entry["post"] = bodies[rid]        # 只有带请求体的请求才有这个键
                out.append(entry)
            self.unanswered = [{"path": path, "failed": failed.get(rid, "")} for rid, path in sent.items()
                               if rid not in hits]
            return out
        finally:
            for name, cb in handlers:
                conn.off(name, cb)
            try:
                await conn.send("Network.disable", {}, session_id=sid, timeout=t)
            except BrowserError:
                pass

    def _call(self, action: str, coro: Coroutine, extra: float = 0.0) -> Any:
        e = self._e
        if not self._valid:
            coro.close()
            raise BrowserError(f"这个 Page 已经失效：离开 with pool.page(...) 之后不能再用（{e.key}）")
        if e.dead:
            coro.close()
            raise BrowserError(f"这个浏览器已经关掉了，请重新打开（{e.key}）")
        if e.broken:
            coro.close()
            self._pool._discard(e, f"标签页不可用（{e.broken}）")
            raise BrowserError(f"浏览器标签页已经不可用（{e.broken}），已关闭，下次会重开")
        t0 = time.monotonic()
        try:
            result = self._pool._run(coro, self._pool.call_timeout + extra + 2)
        except CdpError as exc:
            if e.broken:              # 调用过程中标签页崩溃／被分离：浏览器不能再用
                log.warning("浏览器 %s %s 失败（标签页不可用：%s，%.1fs），关掉，下次重开", e.key, action, e.broken,
                            time.monotonic() - t0)
                self._pool._discard(e, f"标签页不可用（{e.broken}）")
                raise BrowserError(f"浏览器标签页已经不可用（{e.broken}），已关闭，下次会重开") from exc
            log.info("浏览器 %s %s 返回错误（%s，%.1fs）", e.key, action, type(exc).__name__, time.monotonic() - t0)
            raise
        except Exception as exc:  # noqa: BLE001 — 超时、断线等：浏览器不可信了，整个关掉
            log.warning("浏览器 %s %s 失败（%s，%.1fs），关掉，下次重开", e.key, action, type(exc).__name__,
                        time.monotonic() - t0)
            self._pool._discard(e, f"{action} 失败")
            raise BrowserError(f"浏览器{action}失败（{type(exc).__name__}），已关闭，下次会重开") from exc
        e.last_used = self._pool._clock()
        log.debug("浏览器 %s %s 用时 %.2fs", e.key, action, time.monotonic() - t0)
        return result


Launcher = Callable[[Path], Any]      # launcher(profile) -> 有 ws_url、pid、alive()、kill() 的对象；可选属性 user_agent


class BrowserPool:
    def __init__(self, cfg: dict, root: Path, *, launcher: Launcher | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        # [browser] 写错（类型不对、不是正数）就在这里抛 ValueError，讯息说清楚是哪一项（config.browser_settings）
        merged = browser_settings(cfg or {})
        self.root = Path(root)
        self.chrome_path = str(merged["chrome_path"] or "")
        self.max_live = max(1, int(merged["max_live"]))
        self.max_starting = max(1, int(merged["max_starting"]))
        self.idle_seconds = float(merged["idle_seconds"])
        self.call_timeout = float(merged["call_timeout"])
        profile_root = Path(merged["profile_root"])
        self.profile_root = profile_root if profile_root.is_absolute() else self.root / profile_root
        self._launcher = launcher
        self._clock = clock
        self._lock = threading.Lock()                 # 保护 _entries、_key_locks、_owners
        self._entries: dict[str, _Entry] = {}
        self._key_locks: dict[str, threading.Lock] = {}
        self._owners: dict[str, int] = {}             # key -> 正在用它的线程
        self._starting = threading.BoundedSemaphore(self.max_starting)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._sweeper: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._running = False
        self._root_lock: int | None = None

    # ---- 生命周期

    def start(self) -> None:
        """锁住 profile_root（已被别的池占用 → BrowserError），清理上次留下的浏览器，起事件循环和清理线程。"""
        with self._lock:
            if self._running:
                return
        fd = _lock_root(self.profile_root)
        with self._lock:
            if self._running:
                _unlock_root(fd)
                return
            self._running = True
            self._root_lock = fd
        self._stop_event.clear()
        self._clean_stale()
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def run() -> None:
            asyncio.set_event_loop(loop)
            loop.call_soon(ready.set)
            try:
                loop.run_forever()
            finally:
                tasks = asyncio.all_tasks(loop)
                for t in tasks:
                    t.cancel()
                if tasks:
                    loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
                loop.close()

        self._loop = loop
        self._loop_thread = threading.Thread(target=run, name="browser-pool-loop", daemon=True)
        self._loop_thread.start()
        ready.wait(10)
        self._sweeper = threading.Thread(target=self._sweep_loop, name="browser-pool-sweep", daemon=True)
        self._sweeper.start()
        atexit.register(self.stop)

    def stop(self) -> None:
        """关掉所有浏览器（进程树一起杀），停掉事件循环和清理线程，放开 profile_root 的锁。可以重复调用。"""
        with self._lock:
            if not self._running:
                return
            self._running = False
            entries = list(self._entries.values())
        self._stop_event.set()
        for e in entries:
            self._discard(e, "浏览器池停止")
        if self._sweeper is not None and self._sweeper is not threading.current_thread():
            self._sweeper.join(10)
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._loop_thread is not None and self._loop_thread is not threading.current_thread():
            self._loop_thread.join(10)
        with self._lock:
            fd, self._root_lock = self._root_lock, None
        if fd is not None:
            _unlock_root(fd)
        atexit.unregister(self.stop)

    # ---- 对外

    @contextmanager
    def page(self, key: str, profile: Path, cookies: list[dict] | None = None) -> Iterator[Page]:
        """拿这个 key 的页面（必要时启动浏览器）。profile 必须是 profile_root 的直接子目录（否则 ValueError）。
        cookies 只在浏览器这次启动时写进去，已经开着的不覆盖。返回的 Page 离开 with 块就失效。"""
        profile = self._check_profile(profile)
        if not self._running:
            raise BrowserError("浏览器池没有在运行")
        lock = self._key_lock(key)
        if not lock.acquire(timeout=self.call_timeout):
            log.warning("浏览器 %s 忙，%.0f 秒内没等到", key, self.call_timeout)
            raise BrowserBusy(f"这个账号的浏览器正在被别的任务使用（{key}）")
        with self._lock:
            self._owners[key] = threading.get_ident()
        entry: _Entry | None = None
        handle: Page | None = None
        try:
            entry = self._ensure(key, profile, cookies)
            entry.last_used = self._clock()
            handle = Page(self, entry)
            yield handle
        finally:
            if handle is not None:
                handle._valid = False
            if entry is not None:
                entry.last_used = self._clock()
            with self._lock:
                self._owners.pop(key, None)
            lock.release()

    def close(self, key: str) -> None:
        """关掉这个 key 的浏览器。别人正在用就先等它用完（最多 call_timeout 秒），等不到也照样关。"""
        lock = self._key_lock(key)
        with self._lock:
            mine = self._owners.get(key) == threading.get_ident()   # 在自己的 with pool.page(key) 里关
        got = False if mine else lock.acquire(timeout=self.call_timeout)
        try:
            with self._lock:
                e = self._entries.get(key)
            if e is not None:
                self._discard(e, "调用方关闭")
        finally:
            if got:
                lock.release()

    def live(self) -> list[str]:
        with self._lock:
            return sorted(k for k, e in self._entries.items() if not e.dead)

    def sweep(self, now: float | None = None) -> None:
        """关掉空闲超过 idle_seconds、开了超过一天、进程已退出或标签页没了的；再超过 max_live 就从最久没用的关起。
        正在用的不关。"""
        now = self._clock() if now is None else now
        with self._lock:
            entries = list(self._entries.values())
        for e in entries:
            if now - e.last_used > self.idle_seconds:
                self._close_if_idle(e, "空闲超时")
            elif now - e.started > MAX_AGE_SECONDS:
                self._close_if_idle(e, "开了超过一天，回收")
            elif not e.healthy():
                self._close_if_idle(e, "进程已退出、连接已断或标签页不可用")
        with self._lock:
            rest = sorted(self._entries.values(), key=lambda x: x.last_used)
        excess = len(rest) - self.max_live
        for e in rest:
            if excess <= 0:
                break
            if self._close_if_idle(e, "超过常驻上限，关掉最久没用的"):
                excess -= 1

    # ---- 内部

    def _check_profile(self, profile: Path | str) -> Path:
        """资料夹只能是 profile_root 的直接子目录（相对路径按项目根）：启动清理只看这一层，资料夹也不能乱放。"""
        p = Path(profile)
        if not p.is_absolute():
            p = self.root / p
        if p.name in ("", ".", "..") or p.parent.resolve() != self.profile_root.resolve():
            raise ValueError(f"浏览器资料夹必须是 {self.profile_root} 下的一层子目录：{p}")
        return p

    def _key_lock(self, key: str) -> threading.Lock:
        with self._lock:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = self._key_locks[key] = threading.Lock()
            return lock

    def _ensure(self, key: str, profile: Path, cookies: list[dict] | None) -> _Entry:
        with self._lock:
            e = self._entries.get(key)
        if e is not None:
            if e.healthy():
                return e
            self._discard(e, f"进程已退出、连接已断或标签页不可用{('（' + e.broken + '）') if e.broken else ''}")
        self._make_room(key)
        if not self._starting.acquire(timeout=self.call_timeout):
            log.warning("浏览器 %s 等不到启动名额（同时最多启动 %d 个）", key, self.max_starting)
            raise BrowserBusy("同时启动的浏览器太多，稍后再试")
        try:
            return self._launch(key, profile, cookies)
        finally:
            self._starting.release()

    def _make_room(self, key: str) -> None:
        with self._lock:
            others = sorted((e for e in self._entries.values() if e.key != key), key=lambda x: x.last_used)
        excess = len(others) + 1 - self.max_live
        for e in others:
            if excess <= 0:
                break
            if self._close_if_idle(e, "常驻数已满，关掉最久没用的"):
                excess -= 1
        if excess > 0:
            log.warning("常驻浏览器超过上限 %d 个（其余都在使用中），先超额启动 %s", self.max_live, key)

    def _close_if_idle(self, e: _Entry, reason: str) -> bool:
        lock = self._key_lock(e.key)
        if not lock.acquire(blocking=False):
            return False
        try:
            with self._lock:
                current = self._entries.get(e.key) is e
            if current:
                self._discard(e, reason)
            return current
        finally:
            lock.release()

    def _launcher_or_default(self) -> Launcher:
        if self._launcher is None:
            self._launcher = ChromeLauncher(find_chrome(self.chrome_path, self.root), self.call_timeout)
        return self._launcher

    def _launch(self, key: str, profile: Path, cookies: list[dict] | None) -> _Entry:
        t0 = time.monotonic()
        launcher = None
        try:
            launcher = self._launcher_or_default()
            proc = launcher(profile)
        except Exception as exc:  # noqa: BLE001
            log.warning("浏览器 %s 启动失败（%s，%.1fs）", key, type(exc).__name__, time.monotonic() - t0)
            if isinstance(exc, BrowserError):
                raise
            raise BrowserError(f"浏览器启动失败（{type(exc).__name__}）") from exc
        e = _Entry(key, profile, proc, self._clock())
        try:
            override = self._run(self._open(e, cookies), self.call_timeout + 5)
        except Exception as exc:  # noqa: BLE001
            log.warning("浏览器 %s 连接失败（%s，%.1fs）", key, type(exc).__name__, time.monotonic() - t0)
            self._kill(e)
            raise BrowserError(f"浏览器启动失败（{type(exc).__name__}）") from exc
        if override and hasattr(launcher, "user_agent") and not getattr(launcher, "user_agent"):
            launcher.user_agent = override["userAgent"]    # 之后启动直接用 --user-agent，Worker 也不带 Headless
        with self._lock:
            stopped = not self._running
            if not stopped:
                self._entries[key] = e
        if stopped:
            self._discard(e, "浏览器池已停止")
            raise BrowserError("浏览器池没有在运行")
        log.info("浏览器 %s 已启动（pid %s，%.1fs）", key, getattr(proc, "pid", None), time.monotonic() - t0)
        return e

    async def _open(self, e: _Entry, cookies: list[dict] | None) -> dict | None:
        """连上浏览器，接管它的第一个标签页（没有就新开一个），盯住崩溃／分离事件，改掉 headless 的 UA，写入 cookie。
        返回用过的 UA 改写参数（不是 headless 时为 None）。"""
        t = self.call_timeout
        conn = CdpConnection()
        await conn.connect(e.proc.ws_url, timeout=t)
        try:
            version = await conn.send("Browser.getVersion", timeout=t)
            infos = (await conn.send("Target.getTargets", timeout=t)).get("targetInfos") or []
            target = next((i["targetId"] for i in infos if i.get("type") == "page" and i.get("targetId")), None)
            if target is None:
                target = (await conn.send("Target.createTarget", {"url": "about:blank"}, timeout=t))["targetId"]
            session = (await conn.send("Target.attachToTarget", {"targetId": target, "flatten": True},
                                       timeout=t))["sessionId"]
            e.target_id, e.session_id = target, session
            self._watch(conn, e)
            await conn.send("Page.enable", session_id=session, timeout=t)
            try:
                await conn.send("Inspector.enable", session_id=session, timeout=t)   # 收 targetCrashed／detached
            except CdpError:
                pass
            override = ua_override(version)
            if override:
                await conn.send("Emulation.setUserAgentOverride", override, session_id=session, timeout=t)
            if cookies:
                to_write = clean_cookies(cookies)
                try:                      # 资料夹里有更新的同名 cookie 就不写（见 drop_older_cookies）；读不到就照旧全写
                    have = (await conn.send("Storage.getCookies", timeout=t)).get("cookies") or []
                    to_write = drop_older_cookies(to_write, have)
                except CdpError:
                    pass
                if to_write:
                    await conn.send("Storage.setCookies", {"cookies": to_write}, timeout=t)
        except BaseException:
            await conn.close()
            raise
        e.conn = conn
        return override

    def _watch(self, conn: CdpConnection, e: _Entry) -> None:
        def mark(reason: str) -> None:
            if not e.broken and not e.dead:
                e.broken = reason
                log.warning("浏览器 %s 的标签页不可用了（%s），下次使用时重开", e.key, reason)

        for name in BROKEN_SESSION_EVENTS:
            conn.on(name, lambda _p, sid, name=name: sid == e.session_id and mark(name))
        for name in BROKEN_TARGET_EVENTS:
            conn.on(name, lambda p, _sid, name=name: (p.get("sessionId") == e.session_id
                                                       or p.get("targetId") == e.target_id) and mark(name))

    def _run(self, coro: Coroutine, timeout: float) -> Any:
        loop = self._loop
        if loop is None or loop.is_closed() or not loop.is_running():
            coro.close()
            raise BrowserError("浏览器池没有在运行")
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return fut.result(timeout)
        except concurrent.futures.TimeoutError:
            fut.cancel()
            raise CdpTimeout(f"{timeout:g} 秒没有完成") from None

    def _kill(self, e: _Entry) -> None:
        try:
            e.proc.kill()
        except Exception as exc:  # noqa: BLE001
            log.warning("关浏览器 %s 的进程时出错（%s）", e.key, type(exc).__name__)

    def _discard(self, e: _Entry, reason: str) -> None:
        """把这个浏览器标记为坏的、从池里拿掉、杀掉进程树、关掉连接。可以重复调用。"""
        with self._lock:
            if e.dead:
                return
            e.dead = True
            if self._entries.get(e.key) is e:
                del self._entries[e.key]
        self._kill(e)
        if e.conn is not None:
            try:
                self._run(e.conn.close(), 5)
            except Exception:  # noqa: BLE001 — 进程已经杀掉了，连接关不干净也无所谓
                pass
        log.info("浏览器 %s 已关闭（%s）", e.key, reason)

    def _sweep_loop(self) -> None:
        while not self._stop_event.wait(SWEEP_EVERY):
            try:
                self.sweep()
            except Exception as exc:  # noqa: BLE001
                log.warning("清理浏览器时出错（%s）", type(exc).__name__)

    def _clean_stale(self) -> None:
        """服务启动时清理 profile_root 下每个资料夹：主人（开浏览器的 Python）还活着的不动；
        主人不在了而浏览器还在（进程号＋创建时间都对上）就整棵杀掉；再删掉旧的 pid 文件和 DevToolsActivePort。"""
        try:
            dirs = [d for d in self.profile_root.iterdir() if d.is_dir()]
        except OSError:
            return
        for d in dirs:
            pid_file = d / PID_FILE
            try:
                info = json.loads(pid_file.read_text(encoding="utf-8"))
                if not isinstance(info, dict):
                    info = {}
            except (OSError, ValueError):
                info = {}
            if _alive_as(info.get("owner_pid"), info.get("owner_created")):
                log.info("资料夹 %s 的浏览器属于一个还在运行的进程，不动它", d.name)
                continue
            if _alive_as(info.get("pid"), info.get("created")):
                log.warning("清理上次留下的浏览器进程（%s，pid %s）", d.name, info.get("pid"))
                try:
                    kill_tree(info["pid"])
                except (OSError, subprocess.SubprocessError) as exc:
                    log.warning("清理上次留下的浏览器进程失败（%s）", type(exc).__name__)
            for f in (pid_file, d / PORT_FILE):
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    pass
