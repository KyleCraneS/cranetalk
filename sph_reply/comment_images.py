"""评论里的图片和贴纸：同步拉到评论时趁平台给的地址还有效存一份，网页从我们自己的服务器读。

为什么要存：抖音评论图片的地址带签名，几个小时就过期（核对：号 8 的两张同步后约 5 小时到期），
直接用地址过一阵就是坏图；小红书评论图片的地址也带日期段、会过期。
文件放 <目录>/<账号 id>/<评论 id 的哈希>/<序号>.<格式>：评论 id 只进哈希，什么字符都拼不出目录外的路径；
文件格式按开头几个字节认，不信地址和平台说的类型。只去拉抖音、小红书图片服务器上的 https 地址，不跟跳转。
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

import requests

log = logging.getLogger(__name__)

HOSTS = (".douyinpic.com", ".xhscdn.com", ".xiaohongshu.com")      # 只拉这些图片服务器上的图
XHS_HOSTS = (".xhscdn.com", ".xiaohongshu.com")                     # 这些带上小红书的来源页
MAX_BYTES = 5 * 1024 * 1024     # 一张最多 5 MB（贴纸一般几十 KB）
MAX_PER_COMMENT = 9             # 一条评论最多存 9 张
MAX_PER_RUN = 8                 # 一次同步最多下载 8 张，剩下的排着下次同步再存（地址几个小时内还有效）
MAX_PENDING = 300               # 排着等下次存的评论最多这么多条，再多丢最早的
RUN_SECONDS = 30                # 一次同步花在下载上的时间最多这么多秒
TIMEOUT = 8
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"
_NAME = re.compile(r"(\d{1,2})\.(jpg|png|gif|webp)")
MEDIA = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}


def kind_of(data: bytes) -> tuple[str, str] | None:
    """按文件开头认格式：(扩展名, 类型)；不是这四种图片就是 None。"""
    if data.startswith(b"\xff\xd8\xff"):
        ext = "jpg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        ext = "png"
    elif data[:6] in (b"GIF87a", b"GIF89a"):
        ext = "gif"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        ext = "webp"
    else:
        return None
    return ext, MEDIA[ext]


def _host(url: str) -> str:
    m = re.match(r"https://([A-Za-z0-9.-]+)(?::443)?(?:[/?#]|$)", url or "")
    return m.group(1).lower() if m else ""


def allowed(url: str) -> bool:
    host = _host(url)
    return bool(host) and host.endswith(HOSTS)


def folder(root: Path, account_id: int, comment_id: str) -> Path:
    return Path(root) / str(int(account_id)) / hashlib.sha256(str(comment_id).encode("utf-8")).hexdigest()[:32]


def saved(root: Path, account_id: int, comment_id: str) -> list[Path]:
    """这条评论存下的图，按序号排。"""
    d = folder(root, account_id, comment_id)
    try:
        names = [(int(m.group(1)), p) for p in d.iterdir() if (m := _NAME.fullmatch(p.name)) and p.is_file()]
    except OSError:
        return []
    return [p for _, p in sorted(names)]


def indexes(root: Path, account_id: int, comment_id: str) -> list[int]:
    """这条评论存下了第几张（从 0 数），从小到大。"""
    return [int(m.group(1)) for p in saved(root, account_id, comment_id) if (m := _NAME.fullmatch(p.name))]


def find(root: Path, account_id: int, comment_id: str, n: int) -> tuple[Path, str] | None:
    """第 n 张（从 0 数）：(文件, 类型)；没有就是 None。"""
    if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n < MAX_PER_COMMENT:
        return None
    for p in saved(root, account_id, comment_id):
        m = _NAME.fullmatch(p.name)
        if m and int(m.group(1)) == n:
            return p, MEDIA[m.group(2)]
    return None


class Keeper:
    """一个号的存图员。get 是 requests.get 那样的函数（测试换成假的）。
    一次没存完的（到了张数或时间上限）排在 pending 里，下次 keep 先存它们。"""

    def __init__(self, root: Path, account_id: int, get: Callable[..., Any] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.root, self.account_id = Path(root), int(account_id)
        self.get = get or requests.get
        self.clock = clock
        self.pending: list[tuple[str, list[str]]] = []
        self._lock = threading.Lock()           # 手动同步和引擎线程同时存：一个一个来

    def keep(self, jobs: Iterable[tuple[str, list[str]]]) -> int:
        """jobs＝[(评论 id, [图片地址…])]。还没存的下载下来，返回这次存了几张。出错只跳过那一张（不重试）。"""
        with self._lock:
            queue = self.pending + [(cid, urls) for cid, urls in jobs if isinstance(cid, str) and cid and isinstance(urls, list)]
            self.pending = []
            done, start = 0, self.clock()
            for i, (cid, urls) in enumerate(queue):
                have = {int(m.group(1)) for p in saved(self.root, self.account_id, cid) if (m := _NAME.fullmatch(p.name))}
                for n, url in enumerate(urls[:MAX_PER_COMMENT]):
                    if n in have or not isinstance(url, str) or not allowed(url):
                        continue
                    if done >= MAX_PER_RUN or self.clock() - start > RUN_SECONDS:
                        self.pending = queue[i:][-MAX_PENDING:]     # 这条剩下的和后面的，下次接着存
                        return done
                    if self._fetch(cid, n, url):
                        done += 1
            return done

    def _fetch(self, cid: str, n: int, url: str) -> bool:
        headers = {"User-Agent": UA}
        if _host(url).endswith(XHS_HOSTS):
            headers["Referer"] = "https://www.xiaohongshu.com/"
        try:
            r = self.get(url, headers=headers, timeout=TIMEOUT, stream=True, allow_redirects=False)
        except Exception as e:                  # noqa: BLE001 —— 网络问题：这张下次再存
            log.debug("评论图片下载失败：%s", type(e).__name__)
            return False
        try:
            if r.status_code != 200:
                return False
            data = bytearray()
            for chunk in r.iter_content(64 * 1024):
                data += chunk
                if len(data) > MAX_BYTES:
                    return False
            kind = kind_of(bytes(data))
            if kind is None:
                return False
            d = folder(self.root, self.account_id, cid)
            d.mkdir(parents=True, exist_ok=True)
            tmp = d / f".{n}.part"
            tmp.write_bytes(bytes(data))
            os.replace(tmp, d / f"{n}.{kind[0]}")
            return True
        except Exception as e:                  # noqa: BLE001 —— 读到一半断了、写盘失败：这张下次再存
            log.debug("评论图片保存失败：%s", type(e).__name__)
            return False
        finally:
            close = getattr(r, "close", None)
            if callable(close):
                close()
