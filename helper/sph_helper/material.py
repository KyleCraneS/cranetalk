"""收集「读懂视频再评论」的素材，整理成平台 POST /api/helper/material 要的 JSON（base64）。

流程：页面读热评 → 页面取作品媒体信息 →
- 视频：下载最低清晰度 → ISAAC64 解密前 128 KiB → PyAV 抽 16 张画面和音轨；
- 图片作品：按顺序下载最多 16 张图，缩成 JPEG；背景音乐只取「歌名 — 歌手」一行字。
任何一环失败都退回更少的素材（封面、只有热评），collect 本身不抛异常。

规则（计划 Global Constraints）：
- 视频和图片只放在本机临时目录（tmp_root 下的 material-xxxx），返回前删掉，出错也删。
- 下载地址、url_token、解密钥匙、图片地址只在本机使用：不写日志、不进错误说明、不上传平台。
  错误说明只写「下载失败：HTTP 403」这类不含地址的话，最后再按已知的地址和钥匙整体脱敏一遍。
- 热评只取文字和点赞数，最多 20 条、每条最多 100 字。
- 画面 16 张，均匀分布在整条视频上（跳过开头结尾各 3%），宽不超过 720 的 JPEG；
  音轨单声道 16 kHz，AAC 装进 m4a，最多前 1800 秒（30 分钟）：要取的长度不超过 1200 秒用 32 kbps，
  超过用 24 kbps。实测编出来比名义码率大一点：24k 约 24.7 kbps（1800 秒约 5.55 MB），
  32k 约 32.6 kbps（1200 秒约 4.9 MB）。
- 视频不论多长都下载（h8 取消了 900 秒的限制）；下载超过 1024 MB 中止，退回封面。
- 上传的原始字节合计不超过 8 MB。截图实测每张约 72–280 KB（画面细节越多越大），长视频的音轨加 16 张
  可能超过：有音轨时先从后往前减截图，最少留 8 张；还超才丢音轨（连同「音轨只取前 30 分钟」的说明），
  再按需从后往前减截图。说明里写明截图减了几张、是否丢了音轨。
- collect 在工作线程里跑（Runner 给 840 秒），线程没法从外面取消，所以这里自己有总期限（720 秒）和取消信号。
PyAV 只在用到时才导入：它万一加载不了，小助手照样发评论，素材退回只有热评。
"""
from __future__ import annotations

import base64
import io
import math
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlsplit

from . import channels_video

MAX_FRAMES = 16
FRAME_MAX_WIDTH = 720
EDGE_SKIP = 0.03                      # 跳过开头结尾各 3%
AUDIO_RATE = 16000
AUDIO_BIT_RATE = 32000                # 单声道语音够用；要取的音轨不超过 1200 秒时用，实测约 32.6 kbps，1200 秒约 4.9 MB
# 要取的音轨超过 1200 秒时用：实测约 24.7 kbps，1800 秒约 5.55 MB，只给截图留下约 2.45 MB（16 张平均不到
# 153 KB），画面细节多的会超，超了先减截图（见 _Result.body）
AUDIO_LONG_BIT_RATE = 24000
AUDIO_LONG_SECONDS = 1200
AUDIO_MAX_SECONDS = 1800              # 音轨只取前 30 分钟
AUDIO_CUT_NOTE = f"音轨只取前 {AUDIO_MAX_SECONDS // 60} 分钟"
# 有音轨又超 8 MB 时截图最少留这么多张，还超才丢音轨。8 张最大的（约 280 KB）约 2.24 MB，
# 加上最长的音轨约 5.55 MB 仍在 8 MB 以内，所以实际只有异常情况才会丢音轨
MIN_FRAMES_WITH_AUDIO = 8
MAX_VIDEO_BYTES = 1024 * 1024 * 1024  # Content-Length 或累计字节超过就中止（spec.file_size 都是 0，不能预判）
MAX_IMAGES = 16
MAX_IMAGE_BYTES = 30 * 1024 * 1024    # 单张图片、封面
# 平台按「解码后合计不超过 8 MB」校验；取十进制的 8 MB，比 8 MiB 还小一点，平台按哪种算都放得下
MAX_UPLOAD_BYTES = 8 * 1000 * 1000
MAX_COMMENTS = 20
MAX_REPLY_CANDIDATES = 10             # 没带 reply_want（h11 行为）时的候选上限
MAX_REPLY_CANDIDATES_WANT = 500       # 带 reply_want（h12）时的上限：min(2 × reply_want, 这个数)
# 多读几页评论时截止时间比 Python 这边的期限提前这么多秒：页面判断能不能再翻一页时已经把最长停顿（4 秒）和
# 一次读接口最长（20 秒）算进去了，这里再留结果回传的余量，保证截止前回来、第一页的热评和候选不丢
REPLY_RESERVE_SECONDS = 25
COMMENT_CHARS = 100
MUSIC_CHARS = 100
NOTE_CHARS = 200
# 一个页面动作（读热评、读画面）最多等多久（h10，原来 90）：要等评论区窗口来领（最多 60 秒）；页面那边读自己身份
# 最多 20 秒，再在博主主页里找这条视频（同发评论前：最多 70 页，100 秒后不再开始读新的一页，正在读的一页最多再 20 秒），
# 读热评还要读评论区第一页（最多 20 秒）：60 + 20 + 120 + 20 = 220 秒，留 20 秒余量。
# 总期限不改：热评找到了这条，读画面就直接用页面主页缓存里的媒体信息（不再读主页）；热评没找到，读画面多半也找不到、
# 就没有下载。所以两个页面动作加起来通常远不到 2 × 240 秒，最坏 480 秒也还给下载留 240 秒、抽帧另有宽限
PAGE_TIMEOUT = 240
COLLECT_DEADLINE = 720                # 页面动作和下载的总期限，比 Runner 的 840 秒短
FINAL_GRACE = 60                      # 抽帧、下封面可以在总期限之后再用这么久（720 + 60 仍小于 840）
EXTRACT_SECONDS = 240                 # 抽帧和音轨自己的上限
ITEM_SECONDS = 60                     # 单张图片、封面的下载期限
SOCKET_TIMEOUT = 30                   # 单次连接、读取的超时
CHUNK = 256 * 1024
MAX_ROUNDS = 50                       # 服务器只给一段（206）时最多接着要这么多次
TMP_PREFIX = "material-"
STALE_SECONDS = 3600                  # 以前没删掉的临时目录，超过这么久就清
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
USED_ORDER = ("frames", "images", "cover", "music", "audio", "comments")


def _log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


# ---------------------------------------------------------------------------
# 期限和取消
# ---------------------------------------------------------------------------

class Budget:
    """一个期限（time.monotonic 的时刻）加一个可选的取消信号。"""

    def __init__(self, deadline: float, cancel: threading.Event | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.deadline, self.cancel, self.clock = deadline, cancel, clock

    def remaining(self) -> float:
        return max(0.0, self.deadline - self.clock())

    def cancelled(self) -> bool:
        return self.cancel is not None and self.cancel.is_set()

    def expired(self) -> bool:
        return self.cancelled() or self.remaining() <= 0

    def child(self, seconds: float, grace: float = 0.0) -> "Budget":
        """更短的期限：最多 seconds 秒，也不超过本期限再加 grace 秒；取消信号共用。"""
        return Budget(min(self.clock() + seconds, self.deadline + grace), self.cancel, self.clock)


# ---------------------------------------------------------------------------
# 下载（错误说明一律不含地址）
# ---------------------------------------------------------------------------

class MaterialError(Exception):
    """说明文字安全（不含地址、令牌、钥匙）的失败。"""


class DownloadError(MaterialError):
    pass


class TooLarge(DownloadError):
    pass


class Expired(DownloadError):
    pass


_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)")


def new_session() -> urllib.request.OpenerDirector:
    """和 platform.py 一样不走系统代理（ProxyHandler({})）。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _check(budget: Budget) -> None:
    if budget.cancelled():
        raise Expired("收集已取消")
    if budget.remaining() <= 0:
        raise Expired("超时")


def _open(session: Any, url: str, headers: dict[str, str], budget: Budget) -> Any:
    timeout = max(1.0, min(SOCKET_TIMEOUT, budget.remaining()))
    try:
        return session.open(urllib.request.Request(url, headers=headers), timeout=timeout)
    except urllib.error.HTTPError as exc:
        code = exc.code
        try:
            exc.close()
        except Exception:
            pass
        raise DownloadError(f"HTTP {code}") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise DownloadError("连接超时") from None
        raise DownloadError("连不上下载服务器") from None
    except TimeoutError:
        raise DownloadError("连接超时") from None
    except Exception as exc:                        # 地址写错等：只留异常类型，不留原文（原文里有地址）
        raise DownloadError(f"连不上下载服务器（{type(exc).__name__}）") from None


def download(session: Any, url: str, path: Path, *, limit: int, budget: Budget) -> int:
    """流式下载到 path，返回字节数。只带普通浏览器的 UA 和 Accept: */*，不带 Referer、Cookie。

    服务器只给一段（206）就从已下载的字节数接着要，Content-Range 的起点必须对得上。
    Content-Length 或累计字节超过 limit 抛 TooLarge；期限到了或被取消抛 Expired；其余失败抛 DownloadError。
    地址只认 https:// 和 http://，别的（file:、ftp: 等）一个请求都不发就抛 DownloadError。"""
    try:
        scheme = urlsplit(url).scheme.lower()
    except ValueError:
        scheme = ""
    if scheme not in ("http", "https"):
        raise DownloadError("下载地址不是 http(s)，没有下载")
    got, total = 0, None
    with path.open("wb") as fh:
        for _ in range(MAX_ROUNDS):
            _check(budget)
            before = got
            headers = {"User-Agent": UA, "Accept": "*/*"}
            if got:
                headers["Range"] = f"bytes={got}-"
            resp = _open(session, url, headers, budget)
            with resp:
                status = int(getattr(resp, "status", 200) or 200)
                if status not in (200, 206) or (got and status != 206):
                    raise DownloadError(f"HTTP {status}")
                if status == 206:
                    m = _RANGE_RE.match(str(resp.headers.get("Content-Range") or ""))
                    if not m or int(m.group(1)) != got or m.group(3) == "*":
                        raise DownloadError("分段下载的范围对不上")
                    this_total: int | None = int(m.group(3))
                else:
                    length = str(resp.headers.get("Content-Length") or "").strip()
                    this_total = int(length) if length.isdigit() else None
                if total is None:
                    total = this_total
                elif this_total is not None and this_total != total:
                    raise DownloadError("文件长度变了")
                if total is not None and total > limit:
                    raise TooLarge("文件太大")
                while True:
                    _check(budget)
                    try:
                        chunk = resp.read(CHUNK)
                    except TimeoutError:
                        raise DownloadError("读取超时") from None
                    except Exception as exc:
                        raise DownloadError(f"连接中断（{type(exc).__name__}）") from None
                    if not chunk:
                        break
                    got += len(chunk)
                    if got > limit:
                        raise TooLarge("文件太大")
                    fh.write(chunk)
            if total is None or got >= total:
                if got == 0:
                    raise DownloadError("下载到的是空文件")
                return got
            if got == before:
                raise DownloadError("下载没有进展")
    raise DownloadError("分段太多")


def video_url(media: dict[str, Any]) -> str:
    """选 bit_rate 最低的清晰度（0 当作不知道，排最后），接 X-snsvideoflag；没有清晰度就直接用 url（台账）。"""
    url = str(media.get("url") or "")
    raw = media.get("specs")
    specs = [s for s in (raw if isinstance(raw, list) else [])
             if isinstance(s, dict) and str(s.get("file_format") or "").strip()]
    if not specs:
        return url

    def rank(item: tuple[int, dict]) -> tuple[float, float, int]:
        i, s = item
        rate = _nonneg_int(s.get("bit_rate"))
        pixels = _nonneg_int(s.get("width")) * _nonneg_int(s.get("height"))
        return (rate or math.inf, pixels or math.inf, i)

    _, low = min(enumerate(specs), key=rank)
    sep = "&" if "?" in url else "?"
    return url + sep + "X-snsvideoflag=" + quote(str(low["file_format"]).strip(), safe="")


# ---------------------------------------------------------------------------
# PyAV：抽帧、音轨、图片
# ---------------------------------------------------------------------------

def _jpeg(frame: Any) -> bytes:
    """一帧缩到宽 720 以内（宽高取偶数），用 mjpeg 编成 JPEG。"""
    import av

    w, h = frame.width, frame.height
    if w > FRAME_MAX_WIDTH:
        h, w = round(h * FRAME_MAX_WIDTH / w), FRAME_MAX_WIDTH
    w, h = max(2, w - w % 2), max(2, h - h % 2)
    img = frame.reformat(width=w, height=h, format="yuvj420p")
    img.pts = 0
    cc = av.CodecContext.create("mjpeg", "w")
    cc.width, cc.height, cc.pix_fmt = w, h, "yuvj420p"
    cc.time_base = Fraction(1, 25)
    data = b"".join(bytes(p) for p in list(cc.encode(img)) + list(cc.encode(None)))
    if data[:3] != b"\xff\xd8\xff":
        raise MaterialError("编出来的不是 JPEG")
    return data


def frame_times(duration: float, count: int = MAX_FRAMES) -> list[float]:
    """在 [3%, 97%] 之间均匀取 count 个时间点（秒）。"""
    start, end = duration * EDGE_SKIP, duration * (1 - EDGE_SKIP)
    if count <= 1:
        return [(start + end) / 2]
    return [start + (end - start) * i / (count - 1) for i in range(count)]


def _duration(container: Any, stream: Any) -> float:
    if container.duration:
        return container.duration / 1_000_000
    if stream.duration and stream.time_base:
        return float(stream.duration * stream.time_base)
    return 0.0


def _grab_frames(container: Any, stream: Any, duration: float, budget: Budget | None) -> list[bytes]:
    import av

    def over() -> bool:
        return budget is not None and budget.expired()

    out: list[bytes] = []
    seen: set[float] = set()
    for t in frame_times(duration):
        if over():
            break
        try:
            if stream.time_base:
                container.seek(int(t / stream.time_base), stream=stream, backward=True)
            else:
                container.seek(int(t * 1_000_000), backward=True)
            for fr in container.decode(stream):
                if over():                              # 关键帧很稀时要解很多帧才到目标时间：每帧都看期限
                    return out
                if fr.time is not None and fr.time < t - 0.001:
                    continue
                key = round(fr.time, 3) if fr.time is not None else -1.0 - len(out)
                if key not in seen:                     # 很短的视频几个时间点会落在同一帧
                    seen.add(key)
                    out.append(_jpeg(fr))
                break
        except av.error.FFmpegError:
            continue                                    # 这一个时间点读不出来就跳过
    return out


def audio_bit_rate(duration: float) -> int:
    """音轨码率：要取的长度（视频时长，最多 AUDIO_MAX_SECONDS）超过 1200 秒用 24 kbps，否则 32 kbps。"""
    return AUDIO_LONG_BIT_RATE if min(duration, AUDIO_MAX_SECONDS) > AUDIO_LONG_SECONDS else AUDIO_BIT_RATE


def _encode_audio(path: Path, budget: Budget | None, bit_rate: int | None = None) -> bytes:
    """音轨转单声道 16 kHz AAC，装进 m4a（ipod 封装，开头是 ftyp），最多前 AUDIO_MAX_SECONDS 秒。没有音轨返回 b""。"""
    import av

    buf = io.BytesIO()
    encoded = 0
    with av.open(str(path)) as src:
        if not src.streams.audio:
            return b""
        ins = src.streams.audio[0]
        with av.open(buf, "w", format="ipod") as dst:
            out = dst.add_stream("aac", rate=AUDIO_RATE, layout="mono")
            out.codec_context.bit_rate = bit_rate or AUDIO_BIT_RATE
            for fr in src.decode(ins):
                if fr.time is not None and fr.time >= AUDIO_MAX_SECONDS:
                    break
                if budget is not None and budget.expired():
                    break
                fr.pts = None                           # 让编码器自己排时间戳（PyAV 会顺带重采样）
                for p in out.encode(fr):
                    dst.mux(p)
                    encoded += 1
            for p in out.encode(None):
                dst.mux(p)
                encoded += 1
    data = buf.getvalue()
    return data if encoded and data[4:8] == b"ftyp" else b""


def extract(path: Path, *, want_audio: bool, budget: Budget | None = None) -> tuple[list[bytes], bytes, int]:
    """返回（截图 JPEG 列表、m4a 音频、时长秒数）。截图一张都抽不出来就抛异常；音轨出错只当没有音轨。"""
    import av

    with av.open(str(path)) as container:
        if not container.streams.video:
            raise MaterialError("视频里没有画面")
        stream = container.streams.video[0]
        duration = _duration(container, stream)
        if duration <= 0:
            raise MaterialError("读不到视频时长")
        frames = _grab_frames(container, stream, duration, budget)
    if not frames:
        raise MaterialError("一张画面都没抽出来")
    audio = b""
    if want_audio and not (budget is not None and budget.expired()):
        try:
            audio = _encode_audio(path, budget, audio_bit_rate(duration))
        except Exception:
            audio = b""
    return frames, audio, int(round(duration))


def load_images(paths: list[Path]) -> list[bytes]:
    """按顺序把图片缩到宽 720 以内转 JPEG，最多 16 张；打不开的跳过。"""
    import av

    out: list[bytes] = []
    for p in paths:
        if len(out) >= MAX_IMAGES:
            break
        try:
            with av.open(str(p)) as c:
                if not c.streams.video:
                    continue
                for fr in c.decode(c.streams.video[0]):
                    out.append(_jpeg(fr))
                    break
        except Exception:
            continue
    return out


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _nonneg_int(value: Any) -> int:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(number):
        return 0
    return max(0, int(number))


def clean_comments(raw: Any) -> list[dict[str, Any]]:
    """只留文字（压空白、最多 100 字）和点赞数，最多 20 条；评论者的用户名、昵称一律不带。"""
    out: list[dict[str, Any]] = []
    for c in raw if isinstance(raw, list) else []:
        if not isinstance(c, dict):
            continue
        text = " ".join(str(c.get("content") or "").split())[:COMMENT_CHARS]
        if not text:
            continue
        out.append({"content": text, "like_count": _nonneg_int(c.get("like_count"))})
        if len(out) >= MAX_COMMENTS:
            break
    return out


def reply_want(raw: Any) -> int | None:
    """任务里的 reply_want（平台 h12 起带：这个视频要回复几个人）：正整数才算；没给、写错（旧平台）是 None。"""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        return None
    return raw


def clean_reply_candidates(raw: Any, limit: int = MAX_REPLY_CANDIDATES) -> list[dict[str, Any]]:
    """回复候选（平台写稿时挑一条热评去回复）：只留 comment_id、nickname、content（压空白、最多 100 字）、
    like_count，最多 limit 条（默认 10，带 reply_want 时是 min(2 × reply_want, 500)）；没有编号或内容的不要。
    昵称只放在这里，不进 comments。"""
    out: list[dict[str, Any]] = []
    for c in raw if isinstance(raw, list) else []:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("comment_id") or "").strip()
        text = " ".join(str(c.get("content") or "").split())[:COMMENT_CHARS]
        if not cid or not text:
            continue
        out.append({"comment_id": cid, "nickname": " ".join(str(c.get("nickname") or "").split()), "content": text,
                    "like_count": _nonneg_int(c.get("like_count"))})
        if len(out) >= limit:
            break
    return out


def published_at(raw: Any) -> int | None:
    """任务里视频的发布时间（整数秒，平台评论任务的 video、素材任务都带）：正整数才算；
    没给、写错（旧平台）是 None，不传给页面，页面照旧从博主主页第 1 页找。"""
    if isinstance(raw, bool):
        return None
    try:
        n = int(raw)
    except (TypeError, ValueError, OverflowError):      # OverflowError：int(float("inf"))
        return None
    return n if n > 0 else None


def music_text(music: Any) -> str:
    """背景音乐写成「歌名 — 歌手」；只有一样就只写那一样；最多 100 字。"""
    if not isinstance(music, dict):
        return ""
    name = " ".join(str(music.get("name") or "").split())
    artist = " ".join(str(music.get("artist") or "").split())
    text = f"{name} — {artist}" if name and artist else (name or artist)
    return text[:MUSIC_CHARS]


_URL_RE = re.compile(r"https?://\S+", re.I)
_QUERY_RE = re.compile(r"[?&][A-Za-z0-9_.\-]+=[^\s，。；、）)]*")
_KV_RE = re.compile(r"(?i)\b(url_token|decode_key|encfilekey|token|sign|svrnonce|basedata)\s*[=:]\s*[^\s，。；、）)]+")
NOTE_PART_CHARS = 80                  # 每一条说明先脱敏再截短，免得截断把地址、钥匙切成认不出的半截


def scrub(text: str, secrets: list[str] = ()) -> str:  # type: ignore[assignment]
    """去掉已知的地址、钥匙，再去掉任何像网址、查询参数、令牌的片段。"""
    s = str(text)
    for secret in sorted({x for x in secrets if x and len(x) >= 4}, key=len, reverse=True):
        s = s.replace(secret, "<已隐藏>")
    s = _URL_RE.sub("<地址已隐藏>", s)
    s = _QUERY_RE.sub("<参数已隐藏>", s)
    return _KV_RE.sub("<参数已隐藏>", s)


def _page_error(exc: BaseException) -> str:
    return " ".join(str(exc).split()) or type(exc).__name__


def remove_dir(path: Path) -> bool:
    """删临时目录；删不掉（杀毒软件暂时锁住等）隔一会儿再试，还不行就留给下次 clean_stale。"""
    for attempt in range(3):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return True
        if attempt < 2:
            time.sleep(0.5)
    _log(f"素材临时目录暂时没删掉，下次收集时再删：{path}")
    return False


def clean_stale(tmp_root: Path, max_age: float = STALE_SECONDS) -> None:
    """清掉以前（小助手崩溃、断电）没删掉的 material-* 临时目录；正在用的（新的）不碰。"""
    now = time.time()
    try:
        entries = list(Path(tmp_root).iterdir())
    except OSError:
        return
    for d in entries:
        try:
            if d.is_dir() and d.name.startswith(TMP_PREFIX) and now - d.stat().st_mtime > max_age:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            continue


def _unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass                                            # 留给最后整个删临时目录


def _head(path: Path) -> bytes:
    with path.open("rb") as fh:
        return fh.read(8)


# ---------------------------------------------------------------------------
# 收集
# ---------------------------------------------------------------------------

class _Result:
    def __init__(self, video_id: int) -> None:
        self.video_id = video_id
        self.kind = "video"
        self.frames: list[bytes] = []
        self.frame_source = ""                          # frames / images / cover
        self.audio = b""
        self.duration = 0
        self.comments: list[dict[str, Any]] = []
        self.reply_candidates: list[dict[str, Any]] = []
        self.music = ""
        self.cover_url = ""
        self.notes: list[str] = []
        self.secrets: list[str] = []

    def note(self, text: str) -> None:
        self.notes.append(text)

    def body(self) -> dict[str, Any]:
        frames, audio, notes = list(self.frames), self.audio, list(self.notes)
        before = len(frames)

        def over() -> bool:
            return sum(map(len, frames)) + len(audio) > MAX_UPLOAD_BYTES

        if audio and over():
            # 长视频的价值主要在音轨：先从后往前减截图，最少留 MIN_FRAMES_WITH_AUDIO 张，还超才丢音轨
            while len(frames) > MIN_FRAMES_WITH_AUDIO and over():
                frames.pop()
            if over():
                audio, frames = b"", list(self.frames)  # 音轨丢了，截图重新按 8 MB 放
                notes = [n for n in notes if n != AUDIO_CUT_NOTE]
                notes.append("素材超过 8 MB，去掉了音轨")
        while frames and over():
            frames.pop()                                # 从后往前减
        if len(frames) < before:
            notes.append(f"素材超过 8 MB，截图从 {before} 张减到 {len(frames)} 张")
        used = []
        if frames:
            used.append(self.frame_source)
        if self.music:
            used.append("music")
        if audio:
            used.append("audio")
        if self.comments:
            used.append("comments")
        used.sort(key=USED_ORDER.index)
        return {
            "video_id": self.video_id,
            "ok": bool(used),
            "kind": self.kind,
            "frames": [base64.b64encode(f).decode("ascii") for f in frames],
            "audio": base64.b64encode(audio).decode("ascii") if audio else "",
            "audio_format": "m4a" if audio else "",
            "duration": max(0, int(self.duration)),
            "comments": self.comments,
            "reply_candidates": self.reply_candidates,
            "music": self.music,
            "used": used,
            "note": "；".join(scrub(n, self.secrets)[:NOTE_PART_CHARS] for n in notes)[:NOTE_CHARS],
        }


def failed_body(video_id: int, note: str) -> dict[str, Any]:
    """什么素材都没有的上报（Runner 超时、出错时用）：平台据此马上退回只有文案的写法。"""
    return {"video_id": int(video_id), "ok": False, "kind": "video", "frames": [], "audio": "", "audio_format": "",
            "duration": 0, "comments": [], "reply_candidates": [], "music": "", "used": [], "note": scrub(note)[:NOTE_CHARS]}


def summary(body: dict[str, Any]) -> str:
    """给日志看的一行：只有数量和说明，没有地址。"""
    pictures = len(body.get("frames") or [])
    kind = "图片" if body.get("kind") == "images" else "截图"
    text = (f"{kind} {pictures} 张，音轨{'有' if body.get('audio') else '无'}，"
            f"热评 {len(body.get('comments') or [])} 条")
    if body.get("music"):
        text += "，有背景音乐名"
    if body.get("note"):
        text += f"；说明：{body['note']}"
    return text


def _hot_comments(bridge: Any, ids: dict[str, Any], budget: Budget, res: _Result, want: int | None = None) -> None:
    if budget.expired():
        res.note("热评没读到：超时")
        return
    params = dict(ids)
    timeout = min(PAGE_TIMEOUT, budget.remaining())
    limit = MAX_REPLY_CANDIDATES
    if want:                                            # h12：多读几页评论，页面要知道最晚什么时候停
        params["reply_want"] = want
        # 绝对截止时间（毫秒）：bridge.call 的期限从命令入队（就是现在）算起、含等评论区窗口来领，页面和这里在同一台
        # 电脑上，直接拿 Date.now() 比，等领取用掉的时间也就扣掉了。剩下不到预留时截止已过，页面只读第一页
        params["deadline_ms"] = int((time.time() + timeout - REPLY_RESERVE_SECONDS) * 1000)
        limit = min(2 * want, MAX_REPLY_CANDIDATES_WANT)
    try:
        data = bridge.call("hot_comments", params, timeout=timeout)
    except Exception as exc:
        res.note(f"热评没读到：{_page_error(exc)}")
        return
    res.comments = clean_comments(data.get("comments") if isinstance(data, dict) else None)
    res.reply_candidates = clean_reply_candidates(data.get("candidates") if isinstance(data, dict) else None, limit)


def _post_media(bridge: Any, params: dict[str, Any], budget: Budget, res: _Result) -> dict[str, Any] | None:
    if budget.expired():
        res.note("作品信息没读到：超时")
        return None
    try:
        data = bridge.call("post_media", params, timeout=min(PAGE_TIMEOUT, budget.remaining()))
    except Exception as exc:
        res.note(f"作品信息没读到：{_page_error(exc)}")
        return None
    if not isinstance(data, dict) or data.get("kind") not in ("video", "images"):
        res.note("作品信息看不懂")
        return None
    media = data.get("media") if isinstance(data.get("media"), dict) else {}
    res.secrets += [str(media.get(k) or "") for k in ("url", "decode_key", "cover_url")]
    res.secrets += [str(data.get("cover_url") or "")]
    images = data.get("images")
    res.secrets += [str(i.get("url") or "") for i in (images if isinstance(images, list) else []) if isinstance(i, dict)]
    return data


def _video(info: dict[str, Any], want_audio: bool, work: Path, session: Any, budget: Budget, res: _Result) -> None:
    media = info.get("media") if isinstance(info.get("media"), dict) else {}
    url, key = str(media.get("url") or ""), str(media.get("decode_key") or "")
    res.duration = _nonneg_int(media.get("duration"))
    res.cover_url = str(media.get("cover_url") or "")
    if not url or not key:
        res.note("作品信息里缺少下载地址或解密钥匙，只用封面")
        return
    path = work / "video.mp4"
    stage = "下载"
    try:
        download(session, video_url(media), path, limit=MAX_VIDEO_BYTES, budget=budget)
        stage = "解密"
        if _head(path)[4:8] != b"ftyp":                 # 原文已经是 MP4 就不解（概率上不会误判）
            try:
                channels_video.decrypt_head(path, key)
            except ValueError as exc:                   # 钥匙格式不对：说明文字里不带钥匙
                raise MaterialError(str(exc)) from None
            if _head(path)[4:8] != b"ftyp":
                raise MaterialError("解密后不是 MP4，钥匙可能不对")
        stage = "抽帧"
        frames, audio, duration = extract(path, want_audio=want_audio,
                                          budget=budget.child(EXTRACT_SECONDS, FINAL_GRACE))
    except TooLarge:
        res.note(f"视频超过 {MAX_VIDEO_BYTES // (1024 * 1024)} MB，已中止下载，只用封面")
    except Expired as exc:
        res.note(f"视频{stage}{exc}，只用封面" if not budget.cancelled() else "收集已取消")
    except MaterialError as exc:
        res.note(f"视频{stage}失败：{exc}，只用封面")
    except Exception as exc:                            # PyAV 等意外错误：只留类型名
        res.note(f"视频{stage}失败（{type(exc).__name__}），只用封面")
    else:
        res.frames, res.frame_source, res.audio = frames, "frames", audio
        res.duration = duration or res.duration
        if want_audio and not audio:
            res.note("没取到音轨")
        elif audio and res.duration > AUDIO_MAX_SECONDS:
            res.note(AUDIO_CUT_NOTE)
    finally:
        _unlink(path)                                   # 抽完立刻删，出错也删


def _images(info: dict[str, Any], work: Path, session: Any, budget: Budget, res: _Result) -> None:
    res.kind = "images"
    res.music = music_text(info.get("music"))
    res.cover_url = str(info.get("cover_url") or "")
    raw = info.get("images")
    items = [i for i in (raw if isinstance(raw, list) else []) if isinstance(i, dict) and str(i.get("url") or "")]
    items = items[:MAX_IMAGES]
    paths: list[Path] = []
    missed = 0
    reason = ""                                         # 第一次下载失败的原因（不含地址）
    for n, item in enumerate(items):
        if budget.expired():
            missed += len(items) - n
            res.note("下载图片超时")
            break
        path = work / f"image-{n:02d}"
        try:
            download(session, str(item["url"]), path, limit=MAX_IMAGE_BYTES, budget=budget.child(ITEM_SECONDS))
            paths.append(path)
        except DownloadError as exc:
            missed += 1
            reason = reason or str(exc)
            _unlink(path)
    pictures = load_images(paths) if paths else []
    for p in paths:
        _unlink(p)
    missed += len(paths) - len(pictures)
    if missed:
        res.note(f"{missed} 张图片没取到" + (f"（{reason}）" if reason else ""))
    if pictures:
        res.frames, res.frame_source = pictures, "images"


def _cover(work: Path, session: Any, budget: Budget, res: _Result) -> None:
    if not res.cover_url:
        res.note("没有封面地址")
        return
    path = work / "cover"
    try:
        download(session, res.cover_url, path, limit=MAX_IMAGE_BYTES, budget=budget.child(ITEM_SECONDS, FINAL_GRACE))
    except Expired:
        res.note("封面下载超时")
        _unlink(path)
        return
    except DownloadError as exc:
        res.note(f"封面下载失败：{exc}")
        _unlink(path)
        return
    pictures = load_images([path])
    _unlink(path)
    if pictures:
        res.frames, res.frame_source = pictures, "cover"
    else:
        res.note("封面打不开")


def collect(task: dict[str, Any], bridge: Any, session: Any, tmp_root: Path, *,
            cancel: threading.Event | None = None, deadline: float = COLLECT_DEADLINE) -> dict[str, Any]:
    """收集一个视频的素材，返回 MaterialBody 形状的字典（base64 已编码好）。在工作线程里调用。

    bridge.call(action, params, timeout) 是同步的页面通道；session.open(request, timeout=) 用来下载。
    返回前一定删掉这个任务的临时目录。"""
    res = _Result(int(task["video_id"]))
    budget = Budget(time.monotonic() + deadline, cancel)
    want_audio = bool(task.get("want_audio"))
    ids = {"object_id": str(task.get("object_id") or ""), "nonce_id": str(task.get("nonce_id") or "")}
    work: Path | None = None
    try:
        # 热评也带博主用户名：页面没看到评论详情请求时，要从博主主页拿这个视频的 session_buffer（h7）；
        # 平台给了发布时间就一起带上，页面据此从主页缓存里最可能含这条的那一页开始找（h10）
        with_user: dict[str, Any] = {**ids, "username": str(task.get("username") or "")}
        published = published_at(task.get("published_at"))
        if published:
            with_user["published_at"] = published
        _hot_comments(bridge, with_user, budget, res, reply_want(task.get("reply_want")))
        info = _post_media(bridge, with_user, budget, res)
        if info is not None and not budget.cancelled():
            root = Path(tmp_root)
            root.mkdir(parents=True, exist_ok=True)
            clean_stale(root)
            work = Path(tempfile.mkdtemp(prefix=TMP_PREFIX, dir=str(root)))
            if info["kind"] == "images":
                _images(info, work, session, budget, res)
            else:
                _video(info, want_audio, work, session, budget, res)
            if not res.frames and not budget.cancelled():
                _cover(work, session, budget, res)
    except Exception as exc:                            # 兜底：意外错误也交出已有的素材
        res.note(f"收集素材出错（{type(exc).__name__}）")
    finally:
        if work is not None:
            remove_dir(work)
    if budget.cancelled() and "收集已取消" not in res.notes:
        res.note("收集已取消")
    return res.body()
