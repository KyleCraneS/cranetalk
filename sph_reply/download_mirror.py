"""微信安装包改从腾讯官方地址下载时的核对。

选 A，设计见 docs/superpowers/specs/2026-11-13-download-offload-design.md。

为什么分流：服务器公网出口只有约 3 Mbps。244 MB 的微信安装包从服务器下载要约 11 分钟，
而且会占满出口，拖慢同一台服务器上的其他项目。

核对什么：对配置 [downloads] wechat_url 发 HEAD（不跟随转向，用 certifi 验证证书；每一步超时 5 秒，
整次核对含 DNS 也最多 5 秒）。以下三条都满足才算可用：
  - 返回 200；
  - Content-Length 等于服务器副本的大小（manifest 的 size，本机核对过腾讯签名的那份）；
  - Last-Modified 等于配置里的 wechat_last_modified。
另外，地址里的版本必须等于服务器副本的版本。

兜底：任何一条不满足（腾讯下架、换了文件、连不上、副本版本和配置对不上），check 都返回 (None, 原因)，
路由照旧发服务器副本，并把原因写进事件日志。核对结果缓存在进程里：成功 1 小时，失败 10 分钟；
同一个失败原因在缓存期内只记一次警告。
"""
from __future__ import annotations

import http.client
import logging
import re
import ssl
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit

import certifi

log = logging.getLogger(__name__)

URL_RE = re.compile(r"^https://dldir1(?:v6)?\.qq\.com/weixin/Universal/Windows/WeChatWin_(4\.1\.\d+)\.exe$")
TIMEOUT = 5.0                   # 每一步（连接一个地址、TLS 握手、读响应）的超时
TOTAL_TIMEOUT = 5.0             # 整次核对的上限：DNS 解析和逐个地址重试都算在里面
OK_TTL = 3600
FAIL_TTL = 600

Head = Callable[[str, float], "tuple[int, dict[str, str]]"]


def head_request(url: str, timeout: float, *, connection: Any = http.client.HTTPSConnection,
                 context: ssl.SSLContext | None = None) -> tuple[int, dict[str, str]]:
    """发一次 HEAD，不跟随转向。返回状态码和响应头（键一律小写）。网络错误照常抛出。
    证书用 certifi 验证，和项目里其他对外 HTTPS 一样，不依赖服务器的 Windows 证书库。"""
    parts = urlsplit(url)
    ctx = context if context is not None else ssl.create_default_context(cafile=certifi.where())
    conn = connection(parts.hostname, timeout=timeout, context=ctx)
    try:
        conn.request("HEAD", parts.path, headers={"User-Agent": "sph-reply"})
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}
    finally:
        conn.close()


def _short(value: Any) -> str:
    """写进原因的响应头值：截到 64 个字符，免得畸形的头把日志撑大。"""
    text = str(value).strip()
    return (text[:64] + "…") if len(text) > 64 else (text or "未知")


def _within(fn: Callable[[], Any], seconds: float) -> Any:
    """在守护线程里执行 fn，最多等 seconds 秒；超时抛 TimeoutError。没做完的线程由 socket 自己的超时收掉。"""
    box: dict[str, Any] = {}

    def work() -> None:
        try:
            box["value"] = fn()
        except BaseException as e:  # noqa: BLE001  原样交回调用方
            box["error"] = e

    worker = threading.Thread(target=work, name="sph-wechat-mirror-check", daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        raise TimeoutError
    if "error" in box:
        raise box["error"]
    return box["value"]


class WechatMirror:
    """配置里的腾讯官方地址，加上核对结果的缓存。由 from_config 建；没配或配错时 from_config 返回 None。"""

    def __init__(self, url: str, version: str, last_modified: str, *, head: Head | None,
                 clock: Callable[[], float]) -> None:
        self.url = url
        self.version = version                      # 地址里的三段版本号，例如 4.1.13
        self.last_modified = last_modified
        self._head = head                           # None：每次在调用当下取模块里的 head_request（测试可替换）
        self._clock = clock
        self._cache: dict[tuple[Any, ...], tuple[str | None, float]] = {}   # 键 → (失败原因或 None, 到期时间)
        self._lock = threading.Lock()

    @classmethod
    def from_config(cls, section: dict[str, Any] | None, *, head: Head | None = None,
                    clock: Callable[[], float] = time.monotonic) -> WechatMirror | None:
        """section 是整段 [downloads]。wechat_url 为空时返回 None；配错时记一条警告并返回 None，不抛错。"""
        section = section if isinstance(section, dict) else {}
        url = section.get("wechat_url", "")
        if url == "" or url is None:
            return None
        match = URL_RE.match(url) if isinstance(url, str) else None
        if match is None:
            log.warning("配置 [downloads] wechat_url 不是腾讯官方的微信 4.1.x 下载地址，微信只从服务器副本下载：%r", url)
            return None
        last_modified = section.get("wechat_last_modified", "")
        if not isinstance(last_modified, str) or not last_modified.strip():
            log.warning("配置 [downloads] 填了 wechat_url 但没填 wechat_last_modified，微信只从服务器副本下载")
            return None
        return cls(url, match.group(1), last_modified.strip(), head=head, clock=clock)

    def url_for(self, item: dict[str, Any]) -> str | None:
        """item 是 load_manifest() 给的 wechat 项。腾讯地址可用时返回它，否则返回 None。"""
        return self.check(item)[0]

    def check(self, item: dict[str, Any]) -> tuple[str | None, str | None]:
        """可用时返回 (腾讯地址, None)；不可用时返回 (None, 原因)。原因会写进路由的事件日志。"""
        version, size = item.get("version"), item.get("size")
        key = (self.url, version, size)
        now = self._clock()
        with self._lock:
            hit = self._cache.get(key)
        if hit is not None and hit[1] > now:
            return (self.url, None) if hit[0] is None else (None, hit[0])
        if version != self.version:
            problem: str | None = (f"服务器副本版本 {_short(version)}，配置地址是 {self.version}，"
                                   "请更新 [downloads] wechat_url 和 wechat_last_modified")
        elif not isinstance(size, int) or isinstance(size, bool):
            problem = "服务器副本没有可用的大小"
        else:
            problem = self._check(size)
        with self._lock:
            self._cache[key] = (problem, now + (OK_TTL if problem is None else FAIL_TTL))
        if problem is not None:
            log.warning("微信没有跳转腾讯官方地址（%s），改发服务器副本，%d 分钟后再核对", problem, FAIL_TTL // 60)
            return None, problem
        return self.url, None

    def _check(self, size: int) -> str | None:
        """整次核对，最多 TOTAL_TIMEOUT 秒。返回失败原因；可用时返回 None。"""
        try:
            return _within(lambda: self._probe(size), TOTAL_TIMEOUT)
        except TimeoutError:
            return f"超过 {TOTAL_TIMEOUT:g} 秒没核对完"
        except Exception as e:  # noqa: BLE001  核对本身出错也一样：改发服务器副本
            return f"核对出错 {type(e).__name__}"

    def _probe(self, size: int) -> str | None:
        head = self._head or head_request
        try:
            status, headers = head(self.url, TIMEOUT)
        except Exception as e:  # noqa: BLE001  连不上、超时、证书不对：改发服务器副本
            return f"连接失败 {type(e).__name__}"
        if status != 200:
            return f"状态码 {status}"
        length = str(headers.get("content-length", "")).strip()
        if not (length.isascii() and length.isdigit() and len(length) <= 20) or int(length) != size:
            return f"大小 {_short(length)}，服务器副本是 {size}"
        last_modified = str(headers.get("last-modified", "")).strip()
        if last_modified != self.last_modified:
            return f"修改时间 {_short(last_modified)}，配置里是 {self.last_modified}"
        return None
