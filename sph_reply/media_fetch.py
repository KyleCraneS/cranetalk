"""读懂视频再评论：把页面给的视频和音频下载下来，拆成画面和音频（服务器执行者用，现在给抖音）。

做法和视频号小助手一样（画面、音频的抽取代码移植自 helper/sph_helper/material.py，只把 helper 自己的期限类换成一个
「到时间了没有」的函数）：视频下载下来 → 均匀抽 16 张画面（JPEG）；音频流下载下来 → 转成单声道 16kHz 的 AAC m4a，
最多前 30 分钟。格式和视频号交回的完全一样，平台的 material_result 不用改。

规矩（设计 docs/superpowers/specs/2026-11-20-douyin-media-download-design.md）：
- 只用页面自己取回的视频详情里抖音给的地址，不自己拼、不自己签名；只发一个诚实的 User-Agent，不带 cookie、不带 Referer、
  不伪装浏览器标识；不跟随重定向；只允许 https 且主机名后缀在白名单里。
- 小红书（设计 2026-11-26-xiaohongshu-material-and-send-design.md）：调用方经 Media.allowed／referer 换成小红书自己的白名单
  （xhscdn.com）并带 Referer: https://www.xiaohongshu.com/（小红书图片要来源页）；仍不带 cookie、不跟随重定向。抖音不传，
  行为不变。图文笔记给 image_urls：逐张下载（最多 MAX_IMAGES 张）转成 JPEG，交回 used=["images"]。
- 日志、错误说明、诊断里不写地址、不写参数、不写完整主机名，只写主机后缀（如 douyinvod.com）和状态码。
- 单个文件有大小上限、每次下载有总期限，整个任务有总期限；任何一环失败（地址过期、HTTP 4xx、没装 PyAV、解码失败）都降级，
  绝不抛异常、不重试；只有没有 HTTP 状态码的连接层错误重试一次。
- 下载的视频和音频只放素材目录下的临时目录，拆完立刻删，出错也删，只把画面和音频的字节交出去。
- PyAV 只在用到时才导入，并且导入时的任何异常（ImportError、OSError 载不进 DLL 等）都当没装：服务器 Windows 比较老，
  载不进来也不能影响别的。
"""
from __future__ import annotations

import io
import logging
import shutil
import socket
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

USER_AGENT = "sph-reply-media/1.0"
# 主机后缀白名单：视频、音频在 douyinvod.com，封面在 douyinpic.com。zjcdn.com 等别的 CDN 没有在实测里出现过，先不放
ALLOWED_HOST_SUFFIXES = ("douyinvod.com", "douyinpic.com")
XHS_HOST_SUFFIXES = ("xhscdn.com",)          # 小红书图片、视频的 CDN（只在小红书调用时传进来）
XHS_REFERER = "https://www.xiaohongshu.com/"
MAX_IMAGES = 9                              # 图文笔记最多下几张图

MAX_VIDEO_BYTES = 100 * 1024 * 1024         # 视频文件最大：超过中止，退回封面
MAX_AUDIO_BYTES = 40 * 1024 * 1024          # 音频文件最大：超过只丢音频
MAX_COVER_BYTES = 5 * 1024 * 1024
DOWNLOAD_IO_TIMEOUT = 20                    # 秒：单次连接、读写超时
VIDEO_DEADLINE = 90                         # 秒：视频下载总期限
AUDIO_DEADLINE = 60
COVER_DEADLINE = 20
CONNECT_RETRY_GAP = 2                       # 秒：连接层错误重试一次前停多久
MATERIAL_TOTAL_SECONDS = 240                # 秒：整个素材任务（读评论页 + 下载 + 抽取）的总期限
CHUNK = 64 * 1024

FRAME_COUNT = 16
MIN_FRAMES = 8                              # 总字节超了先减画面，最少留这么多
FRAME_MAX_WIDTH = 720
EDGE_SKIP = 0.03                            # 画面均匀分布在 [3%, 97%] 之间
AUDIO_MAX_SECONDS = 1800                    # 音频最多取前 30 分钟
AUDIO_RATE = 16000
AUDIO_BIT_RATE = 32000                      # 要取的长度不超过 AUDIO_LONG_SECONDS 用它，超过用 AUDIO_LONG_BIT_RATE
AUDIO_LONG_BIT_RATE = 24000
AUDIO_LONG_SECONDS = 1200
MAX_BYTES_TOTAL = 8 * 1024 * 1024           # 画面加音频的原始字节合计上限（和平台 MATERIAL_MAX_BYTES 一致）
AUDIO_CUT_NOTE = "音轨只取前 30 分钟"


# ---------------------------------------------------------------- 错误（说明里不带地址）

class MediaError(Exception):
    """下载或拆取失败。message 只含我们自己写的固定说法、状态码、主机后缀，绝不含地址。"""


class NotAllowed(MediaError):
    pass


class HttpFailed(MediaError):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


class TooLarge(MediaError):
    pass


class Expired(MediaError):
    pass


class ConnectFailed(MediaError):
    pass


def host_suffix(url: str, allowed: tuple[str, ...] = ALLOWED_HOST_SUFFIXES) -> str:
    """地址是 https、主机名属于白名单 allowed（后缀匹配，默认抖音的）时返回匹配到的后缀，否则返回空串。"""
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host:
        return ""
    for suffix in allowed:
        if host == suffix or host.endswith("." + suffix):
            return suffix
    return ""


def host_tail(url: str) -> str:
    """主机名的最后两段（只用于说明：看出不在白名单的是哪个 CDN，不写完整主机名）。"""
    try:
        host = (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""
    return ".".join(host.split(".")[-2:]) if host else ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None                              # 3xx 不跟随：urllib 会把它当 HTTPError 抛出来


def default_opener() -> Any:
    return urllib.request.build_opener(_NoRedirect)


@dataclass
class Download:
    suffix: str                                  # 主机后缀
    status: int
    size: int
    seconds: float


def download(url: str, dest: Path, *, limit: int, deadline: float, opener: Any = None,
             clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
             allowed: tuple[str, ...] = ALLOWED_HOST_SUFFIXES, referer: str = "") -> Download:
    """GET 下载到 dest。只发 User-Agent（诚实标识），不带 cookie，不跟随重定向；referer 非空（小红书）时才加 Referer。
    allowed 是主机后缀白名单（默认抖音的）。
    白名单不符 → NotAllowed；HTTP 状态不是 200/206（含 3xx、403）→ HttpFailed；超过 limit → TooLarge；超过 deadline 秒 → Expired；
    没有 HTTP 状态码的连接层错误重试一次（隔 CONNECT_RETRY_GAP 秒）后仍失败 → ConnectFailed。失败时 dest 不留半个文件。"""
    suffix = host_suffix(url, allowed)
    if not suffix:
        raise NotAllowed(f"下载地址不在白名单里（主机后缀 {host_tail(url) or '未知'}）")
    opener = opener or default_opener()
    started = clock()
    for attempt in (1, 2):
        try:
            size, status = _get(url, dest, limit, deadline, started, opener, clock, referer)
            return Download(suffix, status, size, round(clock() - started, 1))
        except ConnectFailed:
            dest.unlink(missing_ok=True)
            if attempt == 2 or clock() - started >= deadline:
                raise
            sleep(CONNECT_RETRY_GAP)
        except MediaError:
            dest.unlink(missing_ok=True)
            raise
    raise ConnectFailed("连接失败")                  # 走不到这里


def _get(url: str, dest: Path, limit: int, deadline: float, started: float, opener: Any,
         clock: Callable[[], float], referer: str = "") -> tuple[int, int]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="GET")
    if referer:
        req.add_header("Referer", referer)
    try:
        resp = opener.open(req, timeout=min(DOWNLOAD_IO_TIMEOUT, max(1.0, deadline - (clock() - started))))
    except urllib.error.HTTPError as e:               # 403、过期、3xx（没跟随）都在这里
        raise HttpFailed(int(e.code)) from None
    except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as e:
        raise ConnectFailed(f"连接失败（{type(getattr(e, 'reason', e)).__name__}）") from None
    status = int(getattr(resp, "status", 0) or getattr(resp, "code", 0) or 0)
    try:
        if status not in (200, 206):
            raise HttpFailed(status)
        length = resp.headers.get("Content-Length") if getattr(resp, "headers", None) is not None else None
        if length and str(length).isdigit() and int(length) > limit:
            raise TooLarge(f"文件超过 {limit // (1024 * 1024)} MB")
        size = 0
        with dest.open("wb") as fh:
            while True:
                if clock() - started > deadline:
                    raise Expired(f"下载超过 {int(deadline)} 秒")
                try:
                    block = resp.read(CHUNK)
                except (socket.timeout, OSError):
                    raise ConnectFailed("读取中断") from None
                if not block:
                    break
                size += len(block)
                if size > limit:
                    raise TooLarge(f"文件超过 {limit // (1024 * 1024)} MB")
                fh.write(block)
        return size, status
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            close()


# ---------------------------------------------------------------- PyAV（用到才导入，任何异常都当没装）

def load_av() -> Any | None:
    """导入 PyAV。ImportError、OSError（DLL 载不进来）、别的任何异常都当没装，返回 None。"""
    try:
        import av  # noqa: PLC0415
        return av
    except Exception:  # noqa: BLE001 —— 老 Windows 上 DLL 载不进来是 OSError，不止 ImportError
        return None


def _jpeg(av: Any, frame: Any) -> bytes:
    """一帧缩到宽 720 以内（宽高取偶数），用 mjpeg 编成 JPEG。"""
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
        raise MediaError("编出来的不是 JPEG")
    return data


def frame_times(duration: float, count: int = FRAME_COUNT) -> list[float]:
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


def _grab_frames(av: Any, container: Any, stream: Any, duration: float, expired: Callable[[], bool]) -> list[bytes]:
    out: list[bytes] = []
    seen: set[float] = set()
    for t in frame_times(duration):
        if expired():
            break
        try:
            if stream.time_base:
                container.seek(int(t / stream.time_base), stream=stream, backward=True)
            else:
                container.seek(int(t * 1_000_000), backward=True)
            for fr in container.decode(stream):
                if expired():                         # 关键帧很稀时要解很多帧才到目标时间：每帧都看期限
                    return out
                if fr.time is not None and fr.time < t - 0.001:
                    continue
                key = round(fr.time, 3) if fr.time is not None else -1.0 - len(out)
                if key not in seen:                   # 很短的视频几个时间点会落在同一帧
                    seen.add(key)
                    out.append(_jpeg(av, fr))
                break
        except av.error.FFmpegError:
            continue                                  # 这一个时间点读不出来就跳过
    return out


def extract_frames(av: Any, path: Path, expired: Callable[[], bool]) -> tuple[list[bytes], int]:
    """（画面 JPEG 列表，视频时长秒）。一张都抽不出来抛 MediaError。"""
    with av.open(str(path)) as container:
        if not container.streams.video:
            raise MediaError("视频里没有画面")
        stream = container.streams.video[0]
        duration = _duration(container, stream)
        if duration <= 0:
            raise MediaError("读不到视频时长")
        frames = _grab_frames(av, container, stream, duration, expired)
    if not frames:
        raise MediaError("一张画面都没抽出来")
    return frames, int(round(duration))


def audio_bit_rate(duration: float) -> int:
    return AUDIO_LONG_BIT_RATE if min(duration, AUDIO_MAX_SECONDS) > AUDIO_LONG_SECONDS else AUDIO_BIT_RATE


def encode_audio(av: Any, path: Path, expired: Callable[[], bool], bit_rate: int) -> tuple[bytes, float]:
    """音轨转单声道 16kHz AAC，装进 m4a（开头是 ftyp），最多前 AUDIO_MAX_SECONDS 秒。返回（m4a 字节，音轨总时长秒）。
    没有音轨返回（b""，0）。"""
    buf = io.BytesIO()
    encoded = 0
    total = 0.0
    with av.open(str(path)) as src:
        if not src.streams.audio:
            return b"", 0.0
        ins = src.streams.audio[0]
        total = _duration(src, ins)
        with av.open(buf, "w", format="ipod") as dst:
            out = dst.add_stream("aac", rate=AUDIO_RATE, layout="mono")
            out.codec_context.bit_rate = bit_rate
            for fr in src.decode(ins):
                if fr.time is not None and fr.time >= AUDIO_MAX_SECONDS:
                    break
                if expired():
                    break
                fr.pts = None                         # 让编码器自己排时间戳（PyAV 会顺带重采样）
                for p in out.encode(fr):
                    dst.mux(p)
                    encoded += 1
            for p in out.encode(None):
                dst.mux(p)
                encoded += 1
    data = buf.getvalue()
    return (data, total) if encoded and data[4:8] == b"ftyp" else (b"", total)


def cover_jpeg(av: Any | None, raw: bytes) -> bytes:
    """封面图字节 → JPEG 字节：本来就是 JPEG 直接用；是别的格式（webp、png）且有 PyAV 就解出来重新编成 JPEG；都不行返回空。"""
    if raw[:3] == b"\xff\xd8\xff":
        return raw
    if av is None or not raw:
        return b""
    try:
        with av.open(io.BytesIO(raw)) as container:
            for fr in container.decode(container.streams.video[0]):
                return _jpeg(av, fr)
    except Exception:  # noqa: BLE001 —— 封面转不了就算了
        return b""
    return b""


# ---------------------------------------------------------------- 整条流程

@dataclass
class Media:
    """从页面自己取回的视频详情里解出来的媒体地址（地址只在本机内存里用，不写日志、不进说明）。"""
    video_url: str = ""
    audio_url: str = ""
    cover_url: str = ""
    expires: int = 0                              # cdn_url_expired（秒级时间戳），0 是不知道
    duration: int = 0                             # 秒
    image_urls: list[str] = field(default_factory=list)   # 图文笔记的图片（非空就走图片分支，不碰视频）
    allowed: tuple[str, ...] = ALLOWED_HOST_SUFFIXES      # 下载白名单（小红书传 XHS_HOST_SUFFIXES）
    referer: str = ""                                     # 非空才带 Referer（小红书）


@dataclass
class Fetched:
    frames: list[bytes] = field(default_factory=list)
    audio: bytes = b""
    duration: int = 0
    used: list[str] = field(default_factory=list)  # frames／images／audio／cover
    notes: list[str] = field(default_factory=list)  # 下载诊断：只有固定说法、状态码、主机后缀、数字


def fit_budget(frames: list[bytes], audio: bytes, notes: list[str]) -> tuple[list[bytes], bytes]:
    """画面加音频超过 MAX_BYTES_TOTAL：先从后往前减画面（最少 MIN_FRAMES 张），还超才丢音频，再按需减画面。和视频号一致。"""
    def over(fr: list[bytes], au: bytes) -> bool:
        return sum(map(len, fr)) + len(au) > MAX_BYTES_TOTAL

    keep = list(frames)
    if audio and over(keep, audio):
        while len(keep) > MIN_FRAMES and over(keep, audio):
            keep.pop()
        if len(keep) < len(frames):
            notes.append(f"画面减到 {len(keep)} 张")
        if over(keep, audio):
            audio = b""
            keep = list(frames)
            notes.append("音频太大已丢")
    while len(keep) > 1 and over(keep, audio):
        keep.pop()
    return keep, audio


def fetch_material(media: Media, *, want_audio: bool, work_dir: Path | None, deadline: float,
                   clock: Callable[[], float] = time.monotonic, opener: Any = None,
                   av_loader: Callable[[], Any] = load_av, wall: Callable[[], float] = time.time,
                   sleep: Callable[[float], None] = time.sleep) -> Fetched:
    """下载页面给的视频（和需要时的音频）拆成画面和音频。deadline 是 clock() 的时刻：到了就交已经拿到的部分。
    绝不抛异常：每一步失败都写进 notes 并降级——整条拆 → 只有画面（音频失败）→ 封面 → 什么都没有（调用方只用热评）。"""
    out = Fetched(duration=int(media.duration or 0))
    av = av_loader()
    out.notes.append("av=有" if av is not None else "av=无")
    if work_dir is None:
        out.notes.append("没有素材目录")
        return out
    if media.expires and media.expires <= wall():
        out.notes.append("地址已过期")
        return out
    expired = lambda: clock() >= deadline            # noqa: E731
    try:
        Path(work_dir).mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".tmp-dl-", dir=work_dir))
    except OSError as e:
        out.notes.append(f"临时目录建不出来（{type(e).__name__}）")
        return out
    try:
        _fetch_into(out, media, av, want_audio, tmp, deadline, clock, opener, expired, sleep)
    except Exception as e:  # noqa: BLE001 —— 不让任何意外影响素材：写成说明、降级
        out.notes.append(f"意外（{type(e).__name__}）")
        out.frames, out.audio, out.used = [], b"", []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)       # 下载的视频、音频、封面拆完立刻删，出错也删
    return out


def _left(deadline: float, clock: Callable[[], float], cap: float) -> float:
    return max(1.0, min(cap, deadline - clock()))


def _try_download(url: str, dest: Path, what: str, limit: int, cap: float, deadline: float, clock: Callable[[], float],
                  opener: Any, sleep: Callable[[float], None], notes: list[str], media: Media | None = None,
                  quiet: bool = False) -> bool:
    """下载一个文件；失败写一句说明。media 给出白名单和 Referer（没给是抖音的、不带）。quiet：成功不写说明（图片一张张下）。"""
    allowed = media.allowed if media is not None else ALLOWED_HOST_SUFFIXES
    referer = media.referer if media is not None else ""
    try:
        d = download(url, dest, limit=limit, deadline=_left(deadline, clock, cap), opener=opener, clock=clock, sleep=sleep,
                     allowed=allowed, referer=referer)
    except MediaError as e:
        notes.append(f"{what}下载失败：{e}")
        return False
    if not quiet:
        notes.append(f"{what} {d.suffix} HTTP {d.status} {d.size} 字节 {d.seconds} 秒")
    return True


def _fetch_images(out: Fetched, media: Media, av: Any, tmp: Path, deadline: float, clock: Callable[[], float],
                  opener: Any, expired: Callable[[], bool], sleep: Callable[[float], None]) -> None:
    """图文笔记：逐张（最多 MAX_IMAGES 张）下载、转成 JPEG，成功的进 frames。说明只写张数和第一个失败原因（不写地址）。"""
    failed: list[str] = []
    for i, url in enumerate(media.image_urls[:MAX_IMAGES]):
        if expired():
            failed.append("到了总期限")
            break
        path = tmp / f"image_{i:02d}.img"
        if not _try_download(url, path, "图片", MAX_COVER_BYTES, COVER_DEADLINE, deadline, clock, opener, sleep,
                             failed, media, quiet=True):
            continue
        try:
            jpeg = cover_jpeg(av, path.read_bytes())
        except OSError:
            jpeg = b""
        finally:
            path.unlink(missing_ok=True)             # 转完立刻删
        if jpeg:
            out.frames.append(jpeg)
        else:
            failed.append("图片转不成 JPEG")
    if out.frames:
        out.used.append("images")
        out.notes.append(f"图片 {len(out.frames)} 张")
        if failed:
            out.notes.append(f"另有 {len(failed)} 张没拿到（{failed[0]}）")
    else:
        out.notes.append("图片都没拿到")
        if failed:
            out.notes.append(failed[0])


def _fetch_into(out: Fetched, media: Media, av: Any, want_audio: bool, tmp: Path, deadline: float,
                clock: Callable[[], float], opener: Any, expired: Callable[[], bool],
                sleep: Callable[[float], None]) -> None:
    if media.image_urls:
        _fetch_images(out, media, av, tmp, deadline, clock, opener, expired, sleep)     # 图片分支不碰视频、音频
    elif av is not None and media.video_url and not expired():
        path = tmp / "video.mp4"
        if _try_download(media.video_url, path, "视频", MAX_VIDEO_BYTES, VIDEO_DEADLINE, deadline, clock, opener, sleep,
                         out.notes, media):
            try:
                out.frames, out.duration = extract_frames(av, path, expired)
                out.used.append("frames")
                out.notes.append(f"画面 {len(out.frames)} 张")
            except Exception as e:  # noqa: BLE001 —— 解码失败：退回封面
                out.notes.append(f"抽画面失败：{type(e).__name__}")
            finally:
                path.unlink(missing_ok=True)         # 抽完立刻删
    elif av is None:
        out.notes.append("没装 PyAV，不拆视频")
    if want_audio and av is not None and media.audio_url and not media.image_urls and not expired():
        path = tmp / "audio.mp4"
        if _try_download(media.audio_url, path, "音频", MAX_AUDIO_BYTES, AUDIO_DEADLINE, deadline, clock, opener, sleep,
                         out.notes, media):
            try:
                duration = out.duration or media.duration
                audio, total = encode_audio(av, path, expired, audio_bit_rate(duration or 0))
                if audio:
                    out.audio = audio
                    out.used.append("audio")
                    out.notes.append(f"音频 {len(audio)} 字节")
                    if total > AUDIO_MAX_SECONDS:
                        out.notes.append(AUDIO_CUT_NOTE)
                else:
                    out.notes.append("没取到音轨")
            except Exception as e:  # noqa: BLE001 —— 音频失败：画面照用
                out.notes.append(f"转音频失败：{type(e).__name__}")
            finally:
                path.unlink(missing_ok=True)
    if not out.frames and media.cover_url and not expired():
        path = tmp / "cover.img"
        if _try_download(media.cover_url, path, "封面", MAX_COVER_BYTES, COVER_DEADLINE, deadline, clock, opener, sleep,
                         out.notes, media):
            try:
                jpeg = cover_jpeg(av, path.read_bytes())
            except OSError:
                jpeg = b""
            finally:
                path.unlink(missing_ok=True)
            if jpeg:
                out.frames = [jpeg]
                out.used.append("cover")
            else:
                out.notes.append("封面转不成 JPEG")
    out.frames, out.audio = fit_budget(out.frames, out.audio, out.notes)
    if not out.audio and "audio" in out.used:
        out.used.remove("audio")
