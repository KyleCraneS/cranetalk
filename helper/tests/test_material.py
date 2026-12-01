"""素材收集：抽帧、音轨、图片、下载、退回规则、临时目录、8 MB 上限。

测试里的视频用 PyAV 现场合成（20 秒，带画面带声音），不放真实视频；下载走本机 127.0.0.1 假服务器或假的 opener，不连外网。
"""
from __future__ import annotations

import base64
import http.server
import io
import json
import math
import os
import random
import struct
import threading
import time
import urllib.error
import urllib.request
from fractions import Fraction
from pathlib import Path

import av
import pytest

from sph_helper import channels_video, material
from sph_helper.bridge import PageError

KEY = "2136343393"
FILEKEY = "SECRETFILEKEY123"
TOKEN = "SECRETTOKEN789"
COVER_TOKEN = "COVERTOKEN456"
IMG_TOKEN = "IMGTOKEN321"


# ---------------------------------------------------------------------------
# 现场合成的素材
# ---------------------------------------------------------------------------

def make_mp4(path: Path, seconds: int = 20, width: int = 1280, height: int = 720, fps: int = 5,
             audio: bool = True) -> None:
    """合成一段 mp4：画面每帧颜色不同（mpeg4 编码），声音是 440 Hz 正弦波（aac，44.1 kHz 双声道）。"""
    with av.open(str(path), "w", format="mp4") as c:
        vs = c.add_stream("mpeg4", rate=fps)
        vs.width, vs.height, vs.pix_fmt = width, height, "yuv420p"
        a_s = None
        if audio:
            a_s = c.add_stream("aac", rate=44100)
            a_s.layout = "stereo"
        total = seconds * fps
        for i in range(total):
            shade = i * 255 // total
            row = bytes([shade, 255 - shade, (i * 37) & 255, 255]) * width
            fr = av.VideoFrame.from_bytes(row * height, width, height, format="rgba").reformat(format="yuv420p")
            fr.pts = i
            for p in vs.encode(fr):
                c.mux(p)
        for p in vs.encode(None):
            c.mux(p)
        if a_s is not None:
            rate, pos, end = 44100, 0, seconds * 44100
            while pos < end:
                k = min(1024, end - pos)
                pcm = b"".join(struct.pack("<hh", v, v) for v in
                               (int(8000 * math.sin(2 * math.pi * 440 * (pos + j) / rate)) for j in range(k)))
                af = av.AudioFrame(format="s16", layout="stereo", samples=k)
                af.planes[0].update(pcm)
                af.sample_rate, af.pts, af.time_base = rate, pos, Fraction(1, rate)
                for p in a_s.encode(af):
                    c.mux(p)
                pos += k
            for p in a_s.encode(None):
                c.mux(p)


def synth_image(fmt: str, width: int, height: int, shade: int = 128) -> bytes:
    """合成一张图：fmt 是 jpeg 或 png。"""
    fr = av.VideoFrame.from_bytes(bytes([shade, 255 - shade, 60, 255]) * (width * height), width, height,
                                  format="rgba")
    codec, pix = ("mjpeg", "yuvj420p") if fmt == "jpeg" else ("png", "rgb24")
    cc = av.CodecContext.create(codec, "w")
    cc.width, cc.height, cc.pix_fmt, cc.time_base = width, height, pix, Fraction(1, 25)
    img = fr.reformat(format=pix)
    img.pts = 0
    return b"".join(bytes(p) for p in list(cc.encode(img)) + list(cc.encode(None)))


def image_size(data: bytes) -> tuple[int, int]:
    with av.open(io.BytesIO(data)) as c:
        cc = c.streams.video[0].codec_context
        return cc.width, cc.height


def encrypt(plain: bytes, key: str = KEY) -> bytes:
    n = min(channels_video.ENC_LEN, len(plain))
    ks = channels_video.keystream(key, n)
    return bytes(a ^ b for a, b in zip(plain[:n], ks)) + plain[n:]


@pytest.fixture(scope="session")
def sample_mp4(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("media") / "sample.mp4"
    make_mp4(path)
    return path


# ---------------------------------------------------------------------------
# 本机假服务器（真的 urllib，ProxyHandler({})）和假 opener
# ---------------------------------------------------------------------------

class FakeCdn:
    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, dict, bytes]] = {}
        self.requests: list[tuple[str, dict]] = []
        cdn = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                cdn.requests.append((self.path, dict(self.headers.items())))
                status, headers, body = cdn.routes.get(self.path, (404, {}, b"not found"))
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def add(self, path: str, body: bytes, status: int = 200, content_type: str = "application/octet-stream") -> str:
        self.routes[path] = (status, {"Content-Type": content_type}, body)
        return self.base + path

    def paths(self) -> list[str]:
        return [p for p, _ in self.requests]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def cdn():
    c = FakeCdn()
    yield c
    c.close()


def session():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


class FakeResp:
    def __init__(self, status=200, headers=None, chunks=(), on_read=None) -> None:
        self.status, self.headers = status, dict(headers or {})
        self._chunks = iter(chunks)
        self.on_read = on_read
        self.reads = 0

    def read(self, n=-1):
        self.reads += 1
        if self.on_read:
            self.on_read(self)
        return next(self._chunks, b"")

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeSession:
    """按地址里的关键字回假的响应；回的是异常就抛出。记下每个请求的地址和头。"""

    def __init__(self, routes) -> None:
        self.routes = routes
        self.requests: list[tuple[str, dict]] = []

    def open(self, req, timeout=None):
        url = req.full_url
        self.requests.append((url, dict(req.header_items())))
        for key, make in self.routes.items():
            if key in url:
                r = make(url) if callable(make) else make
                if isinstance(r, BaseException):
                    raise r
                return r
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)


class FakePage:
    def __init__(self, replies) -> None:
        self.replies = dict(replies)
        self.calls: list[tuple[str, dict, float]] = []

    def call(self, action, params, timeout=60):
        self.calls.append((action, dict(params), timeout))
        r = self.replies.get(action, {})
        if isinstance(r, BaseException):
            raise r
        return r


TASK = {"kind": "material", "video_id": 7, "object_id": "o1", "nonce_id": "n1", "username": "v2_b",
        "want_audio": True}
HOT = {"comments": [{"content": f"第{i}条 " + "好" * 150, "like_count": 100 - i, "nickname": "某人", "username": "v2_x"}
                    for i in range(25)]}


def video_media(url: str, cover_url: str, duration: int = 20, specs=None) -> dict:
    if specs is None:
        specs = [{"file_format": "xWT111", "bit_rate": 300, "width": 720, "height": 1280},
                 {"file_format": "xWT156", "bit_rate": 88, "width": 576, "height": 1024},
                 {"file_format": "xWT999", "bit_rate": 0, "width": 0, "height": 0}]
    return {"kind": "video", "media": {"url": url, "decode_key": KEY, "duration": duration, "size": 104571057,
                                       "specs": specs, "cover_url": cover_url}}


VIDEO_PATH = f"/stodownload?encfilekey={FILEKEY}&token={TOKEN}"
LOW_PATH = VIDEO_PATH + "&X-snsvideoflag=xWT156"
COVER_PATH = f"/cover?token={COVER_TOKEN}"


def serve_video(cdn: FakeCdn, sample: Path, path: str = LOW_PATH, body: bytes | None = None) -> dict:
    cdn.add(path, encrypt(sample.read_bytes()) if body is None else body, content_type="video/mp4")
    cdn.add(COVER_PATH, synth_image("jpeg", 1080, 1920), content_type="image/jpg")
    return video_media(cdn.base + VIDEO_PATH, cdn.base + COVER_PATH)


def decode_frames(body: dict) -> list[bytes]:
    return [base64.b64decode(f) for f in body["frames"]]


def secrets_of(media: dict) -> list[str]:
    m = media.get("media") or {}
    out = [FILEKEY, TOKEN, COVER_TOKEN, IMG_TOKEN, KEY, str(m.get("url", "")), str(m.get("cover_url", ""))]
    out += [str(i.get("url", "")) for i in media.get("images") or []]
    return [s for s in out if s]


# ---------------------------------------------------------------------------
# extract / load_images
# ---------------------------------------------------------------------------

def test_frame_times_skip_edges():
    times = material.frame_times(20.0)
    assert len(times) == 16
    assert times[0] >= 0.6 - 1e-9 and times[-1] <= 19.4 + 1e-9      # 跳过开头结尾各 3%
    assert times == sorted(times)


def test_extract_16_frames_jpeg_max_720_and_m4a(sample_mp4):
    frames, audio, duration = material.extract(sample_mp4, want_audio=True)
    assert len(frames) == 16 and duration == 20
    for f in frames:
        assert f[:3] == b"\xff\xd8\xff"
        w, h = image_size(f)
        assert w <= 720 and h <= 720 * 720 // 1280 + 2
    assert len(set(frames)) > 1                                      # 不是同一张重复 16 次
    assert audio[4:8] == b"ftyp"
    with av.open(io.BytesIO(audio)) as c:
        s = c.streams.audio[0].codec_context
        assert s.name == "aac" and s.sample_rate == 16000 and s.layout.nb_channels == 1
        assert 19 <= c.duration / 1_000_000 <= 21


def test_extract_without_audio_when_not_wanted(sample_mp4):
    frames, audio, duration = material.extract(sample_mp4, want_audio=False)
    assert len(frames) == 16 and audio == b"" and duration == 20


def test_extract_video_without_sound_has_no_audio(tmp_path):
    path = tmp_path / "mute.mp4"
    make_mp4(path, seconds=4, audio=False)
    frames, audio, duration = material.extract(path, want_audio=True)
    assert frames and audio == b"" and duration == 4


def test_extract_caps_audio_length(sample_mp4, monkeypatch):
    monkeypatch.setattr(material, "AUDIO_MAX_SECONDS", 5)
    _, audio, _ = material.extract(sample_mp4, want_audio=True)
    with av.open(io.BytesIO(audio)) as c:
        assert c.duration / 1_000_000 <= 5.2


def test_extract_rejects_broken_file(tmp_path):
    path = tmp_path / "bad.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypisom" + random.Random(1).randbytes(5000))
    with pytest.raises(Exception):
        material.extract(path, want_audio=True)


@pytest.mark.parametrize("how", ["deadline", "cancel"])
def test_grab_frames_checks_deadline_inside_decode_loop(monkeypatch, how):
    """关键帧很稀时一个时间点要解几百帧：期限到了（或被取消）要在内层解码循环里就停（修正 M-1）。"""
    now = [0.0]
    cancel = threading.Event()
    budget = material.Budget(100.0, cancel, clock=lambda: now[0])
    decoded: list[int] = []

    class Frame:
        def __init__(self, t: float) -> None:
            self.time = t

    class Container:
        def seek(self, *a, **kw):
            pass

        def decode(self, stream):                    # 整片只有开头一个关键帧：从 0 秒一帧一帧往后解
            i = 0
            while True:
                if len(decoded) == 10:               # 解到第 10 帧时到期
                    if how == "deadline":
                        now[0] = 1000.0
                    else:
                        cancel.set()
                decoded.append(i)
                yield Frame(i / 25)
                i += 1

    class Stream:
        time_base = Fraction(1, 25)

    monkeypatch.setattr(material, "_jpeg", lambda fr: b"\xff\xd8\xff" + str(fr.time).encode())
    out = material._grab_frames(Container(), Stream(), 1000.0, budget)
    # 第一个时间点是 30 秒，要解 750 帧才到；只在时间点之间看期限的话会解完 751 帧、交出 1 张
    assert out == [] and len(decoded) <= 11


def test_load_images_caps_16_and_skips_broken(tmp_path):
    paths = []
    for i in range(18):
        p = tmp_path / f"img-{i:02d}"
        if i == 2:
            p.write_bytes(random.Random(2).randbytes(3000))                   # 打不开的跳过
        elif i == 0:
            p.write_bytes(synth_image("jpeg", 1440, 810))
        else:
            p.write_bytes(synth_image("png" if i % 2 else "jpeg", 200 + 20 * i, 100))
        paths.append(p)
    out = material.load_images(paths)
    assert len(out) == 16
    assert all(b[:3] == b"\xff\xd8\xff" for b in out)
    sizes = [image_size(b) for b in out]
    assert sizes[0] == (720, 404)                                    # 缩到宽 720 以内
    assert [w for w, _ in sizes[1:]] == [200 + 20 * i for i in [1] + list(range(3, 17))]   # 按顺序，跳过坏的那张


def test_load_images_missing_file_is_skipped(tmp_path):
    good = tmp_path / "a"
    good.write_bytes(synth_image("jpeg", 64, 64))
    assert len(material.load_images([tmp_path / "nope", good])) == 1


# ---------------------------------------------------------------------------
# collect：正常路径
# ---------------------------------------------------------------------------

def test_collect_success_cleans_up_before_return(cdn, sample_mp4, tmp_path):
    media = serve_video(cdn, sample_mp4)
    page = FakePage({"hot_comments": HOT, "post_media": media})
    tmp_root = tmp_path / "work"
    body = material.collect(TASK, page, session(), tmp_root)
    assert list(tmp_root.iterdir()) == []                           # 返回前（上传前）临时目录已删
    assert body["ok"] is True and body["kind"] == "video" and body["video_id"] == 7
    assert body["used"] == ["frames", "audio", "comments"]
    frames = decode_frames(body)
    assert len(frames) == 16 and all(f[:3] == b"\xff\xd8\xff" for f in frames)
    audio = base64.b64decode(body["audio"])
    assert audio[4:8] == b"ftyp" and body["audio_format"] == "m4a" and body["duration"] == 20
    assert len(body["comments"]) == 20
    assert all(set(c) == {"content", "like_count"} and len(c["content"]) <= 100 for c in body["comments"])
    assert body["comments"][0]["like_count"] == 100 and body["music"] == "" and body["note"] == ""
    # 只下最低清晰度（bit_rate 88），普通浏览器头，不带 Referer、Cookie
    video_reqs = [(p, h) for p, h in cdn.requests if p.startswith("/stodownload")]
    assert [p for p, _ in video_reqs] == [LOW_PATH]
    headers = {k.lower(): v for k, v in video_reqs[0][1].items()}
    assert "mozilla" in headers["user-agent"].lower() and headers["accept"] == "*/*"
    assert "referer" not in headers and "cookie" not in headers
    assert COVER_PATH not in cdn.paths()                            # 抽帧成功就不用封面
    assert [c[0] for c in page.calls] == ["hot_comments", "post_media"]
    assert page.calls[1][1] == {"object_id": "o1", "nonce_id": "n1", "username": "v2_b"}
    # h7：热评也带博主用户名，页面没有详情模板时从博主主页拿视频上下文
    assert page.calls[0][1] == {"object_id": "o1", "nonce_id": "n1", "username": "v2_b"}


@pytest.mark.parametrize("extra,expected", [
    ({"published_at": 1794438000}, 1794438000),          # 平台素材任务也带视频的发布时间
    ({}, None),                                          # 旧平台不给：不传
    ({"published_at": 0}, None),
    ({"published_at": "x"}, None),
])
def test_collect_passes_published_at_to_page(tmp_path, extra, expected):
    page = FakePage({"hot_comments": {"comments": []}, "post_media": PageError("没找到这个作品")})
    material.collect({**TASK, **extra}, page, session(), tmp_path / "work")
    assert [c[0] for c in page.calls] == ["hot_comments", "post_media"]
    for _, params, _ in page.calls:                      # 读热评、读画面都带
        want = {"object_id": "o1", "nonce_id": "n1", "username": "v2_b"}
        if expected is not None:
            want["published_at"] = expected
        assert params == want


def test_page_timeout_covers_finding_the_video():
    # h10：页面那边找视频最多 100 秒（之后不再开始读新的一页，正在读的一页最多 20 秒），读热评前还要读自己身份、
    # 之后读评论区第一页（各最多 20 秒），再加最多 60 秒领取窗口：220 秒。两个页面动作最坏 480 秒，仍给下载、抽帧留出时间
    assert material.PAGE_TIMEOUT == 240
    assert 2 * material.PAGE_TIMEOUT < material.COLLECT_DEADLINE


def test_collect_without_specs_downloads_plain_url(cdn, sample_mp4, tmp_path):
    serve_video(cdn, sample_mp4, path=VIDEO_PATH)
    media = video_media(cdn.base + VIDEO_PATH, cdn.base + COVER_PATH, specs=[])
    body = material.collect({**TASK, "want_audio": False}, FakePage({"hot_comments": HOT, "post_media": media}),
                            session(), tmp_path)
    assert [p for p in cdn.paths() if p.startswith("/stodownload")] == [VIDEO_PATH]   # 不接清晰度参数
    assert body["used"] == ["frames", "comments"] and body["audio"] == "" and body["audio_format"] == ""


def test_collect_accepts_unencrypted_download(cdn, sample_mp4, tmp_path):
    media = serve_video(cdn, sample_mp4, body=sample_mp4.read_bytes())
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": media}), session(), tmp_path)
    assert body["used"][0] == "frames"


# ---------------------------------------------------------------------------
# collect：退回规则
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("duration", [901, 1182, 7200])
def test_collect_downloads_long_video(cdn, sample_mp4, tmp_path, duration):
    # h8：不再按时长挡下载（真机：1182 秒的视频以前只用封面）。页面报的时长再长也照常下载、解密、抽 16 张
    media = serve_video(cdn, sample_mp4)
    media["media"]["duration"] = duration
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": media}), session(), tmp_path)
    assert [p for p in cdn.paths() if p.startswith("/stodownload")] == [LOW_PATH]   # 照样只下最低清晰度
    assert COVER_PATH not in cdn.paths()
    assert body["used"] == ["frames", "audio", "comments"] and len(decode_frames(body)) == 16
    assert "没有下载" not in body["note"] and "900" not in body["note"]
    assert list(tmp_path.iterdir()) == []


def test_frame_times_spread_over_long_video():
    times = material.frame_times(1182.0)
    assert len(times) == 16
    assert abs(times[0] - 1182 * 0.03) < 1e-6 and abs(times[-1] - 1182 * 0.97) < 1e-6   # 均匀分布在整条视频上
    gaps = {round(b - a, 6) for a, b in zip(times, times[1:])}
    assert len(gaps) == 1


@pytest.mark.parametrize("duration,rate", [
    (20, 32000), (1182, 32000), (1200, 32000),     # 要取的音轨不超过 1200 秒：32 kbps，和以前一样
    (1201, 24000), (1800, 24000), (7200, 24000),   # 超过 1200 秒：24 kbps（最多取 1800 秒）
])
def test_audio_bit_rate_by_length(duration, rate):
    assert material.audio_bit_rate(duration) == rate


def test_longest_audio_and_minimum_frames_fit_upload_limit():
    # 审查实测：编出来比名义码率大约 3%（24k 约 24.7 kbps、32k 约 32.6 kbps）；最大的截图约 280 KB/张。
    # 最长的音轨加上最少要留的 8 张最大截图仍在 8 MB 以内，所以正常情况下超了只减截图、不丢音轨
    worst = max(material.audio_bit_rate(t) * 1.03 * min(t, material.AUDIO_MAX_SECONDS) / 8
                for t in (1200, 1201, 1800, 9999))
    assert worst <= 5_600_000
    assert material.MIN_FRAMES_WITH_AUDIO == 8
    assert worst + material.MIN_FRAMES_WITH_AUDIO * 280 * 1024 <= material.MAX_UPLOAD_BYTES


MEASURED_LONG_AUDIO = int(24_700 * 1800 / 8)       # 审查实测：24 kbps 编出来约 24.7 kbps，1800 秒约 5.55 MB


def _result_with(frame_bytes: int, audio_bytes: int, notes=()) -> material._Result:
    res = material._Result(9)
    res.frames = [bytes([i]) * frame_bytes for i in range(16)]
    res.frame_source = "frames"
    res.audio = b"\x00" * audio_bytes
    res.notes = list(notes)
    return res


def test_upload_cap_keeps_long_audio_and_cuts_frames_from_back():
    # 30 分钟音轨（实测大小）+ 16 张细节多的竖屏截图（审查用真 _jpeg 量的约 185 KB/张）：超了 8 MB
    res = _result_with(185_000, MEASURED_LONG_AUDIO, notes=[material.AUDIO_CUT_NOTE])
    body = res.body()
    frames = decode_frames(body)
    assert base64.b64decode(body["audio"]) == res.audio and body["used"] == ["frames", "audio"]
    assert len(frames) == 13 and frames == res.frames[:13]                     # 从后往前减，减到刚好放得下
    assert sum(map(len, frames)) + MEASURED_LONG_AUDIO <= material.MAX_UPLOAD_BYTES
    assert sum(map(len, res.frames[:14])) + MEASURED_LONG_AUDIO > material.MAX_UPLOAD_BYTES
    assert body["note"] == "音轨只取前 30 分钟；素材超过 8 MB，截图从 16 张减到 13 张"


@pytest.mark.parametrize("frame_bytes,frames_left", [
    (330_000, 16),          # 留 8 张还超：丢音轨；丢了以后 16 张都放得下
    (900_000, 8),           # 丢了音轨还超：截图再从后往前减
])
def test_upload_cap_drops_audio_only_when_8_frames_still_too_big(frame_bytes, frames_left):
    res = _result_with(frame_bytes, MEASURED_LONG_AUDIO, notes=[material.AUDIO_CUT_NOTE])
    assert sum(map(len, res.frames[:8])) + MEASURED_LONG_AUDIO > material.MAX_UPLOAD_BYTES
    body = res.body()
    frames = decode_frames(body)
    assert body["audio"] == "" and body["audio_format"] == "" and body["used"] == ["frames"]
    assert len(frames) == frames_left and frames == res.frames[:frames_left]
    assert material.AUDIO_CUT_NOTE not in body["note"]                          # 音轨都没了，不再说只取前 30 分钟
    assert "素材超过 8 MB，去掉了音轨" in body["note"]
    assert ("截图从 16 张减到 8 张" in body["note"]) is (frames_left == 8)


@pytest.mark.parametrize("long_from,cap,rate", [(3, 5, 24000), (10, 8, 32000)])
def test_extract_audio_rate_follows_length_taken(sample_mp4, monkeypatch, long_from, cap, rate):
    # 20 秒的样片：把「长」的门槛和只取的长度调小，看真编出来的码率和长度
    monkeypatch.setattr(material, "AUDIO_LONG_SECONDS", long_from)
    monkeypatch.setattr(material, "AUDIO_MAX_SECONDS", cap)
    _, audio, _ = material.extract(sample_mp4, want_audio=True)
    with av.open(io.BytesIO(audio)) as c:
        assert c.duration / 1_000_000 <= cap + 0.2
        assert abs(c.streams.audio[0].bit_rate - rate) <= rate * 0.15


@pytest.mark.parametrize("duration,noted", [(1900, True), (1800, False), (20, False)])
def test_collect_notes_audio_only_first_30_minutes(cdn, sample_mp4, tmp_path, monkeypatch, duration, noted):
    media = serve_video(cdn, sample_mp4)
    fake_audio = b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 100
    monkeypatch.setattr(material, "extract", lambda path, want_audio, budget=None: ([b"\xff\xd8\xffjpeg"] * 16,
                                                                                  fake_audio, duration))
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": media}), session(), tmp_path)
    assert body["used"] == ["frames", "audio", "comments"] and body["duration"] == duration
    assert ("音轨只取前 30 分钟" in body["note"]) is noted


def cover_route():
    return FakeResp(headers={"Content-Type": "image/jpg"}, chunks=[synth_image("jpeg", 1080, 1920)])


def fake_media(duration=20, specs=None):
    return video_media(f"https://finder.video.qq.com/251/20302/stodownload?encfilekey={FILEKEY}&token={TOKEN}",
                       f"https://finder.video.qq.com/cover?token={COVER_TOKEN}", duration, specs)


def test_collect_aborts_oversized_download(tmp_path):
    big = FakeResp(headers={"Content-Length": str(1024 * 1024 * 1024 + 1)}, chunks=[b"x" * 65536] * 10)
    sess = FakeSession({"stodownload": big, "cover": cover_route()})
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": fake_media()}), sess, tmp_path)
    assert big.reads == 0                                            # 看到长度就停，一个字节都不读
    assert body["used"] == ["cover", "comments"] and "视频超过 1024 MB，已中止下载，只用封面" in body["note"]
    assert list(tmp_path.iterdir()) == []


def test_collect_aborts_when_bytes_pile_up_without_length(tmp_path, monkeypatch):
    monkeypatch.setattr(material, "MAX_VIDEO_BYTES", 1024 * 1024)
    endless = FakeResp(headers={}, chunks=iter(lambda: b"x" * 65536, None))
    sess = FakeSession({"stodownload": endless, "cover": cover_route()})
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": fake_media()}), sess, tmp_path)
    assert endless.reads <= 1024 * 1024 // 65536 + 2                  # 累计超过就中止
    assert body["used"] == ["cover", "comments"] and "1 MB，已中止下载" in body["note"]   # 上限这里改成了 1 MB
    assert list(tmp_path.iterdir()) == []


def test_size_and_audio_limits_for_long_videos():
    assert material.MAX_VIDEO_BYTES == 1024 * 1024 * 1024
    assert not hasattr(material, "MAX_DURATION_SECONDS")             # h8：不再按时长挡下载
    assert material.AUDIO_MAX_SECONDS == 1800 and material.AUDIO_LONG_SECONDS == 1200
    assert material.AUDIO_BIT_RATE == 32000 and material.AUDIO_LONG_BIT_RATE == 24000
    assert material.MAX_FRAMES == 16 and material.MAX_UPLOAD_BYTES == 8 * 1000 * 1000


# ---------------------------------------------------------------------------
# 分段续传（206）和 Content-Range 核对（修正 I-1）
# ---------------------------------------------------------------------------

def responses(*resps, then=None):
    """依次回这些响应；用完以后每次回 then() 造的新响应（没给 then 就当没有这个地址）。"""
    it = iter(resps)

    def make(url):
        r = next(it, None)
        if r is not None:
            return r
        return then() if then else urllib.error.HTTPError(url, 404, "Not Found", {}, None)
    return make


def video_requests(sess: FakeSession) -> list[dict]:
    return [{k.lower(): v for k, v in h.items()} for u, h in sess.requests if "stodownload" in u]


def test_collect_resumes_after_early_close(sample_mp4, tmp_path, monkeypatch):
    """第一段 200 但服务器只给了一半就正常关了连接，带 Range 接着要，206 补齐后拼出的文件和原片一字不差。"""
    plain = sample_mp4.read_bytes()
    data = encrypt(plain)
    n, half = len(data), len(data) // 2
    first = FakeResp(headers={"Content-Length": str(n)}, chunks=[data[:half]])      # 读完一半就返回 b""
    second = FakeResp(status=206, headers={"Content-Range": f"bytes {half}-{n - 1}/{n}"}, chunks=[data[half:]])
    sess = FakeSession({"stodownload": responses(first, second), "cover": cover_route()})
    seen = {}
    real_extract = material.extract

    def spy(path, **kw):
        seen["bytes"] = Path(path).read_bytes()
        return real_extract(path, **kw)

    monkeypatch.setattr(material, "extract", spy)
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": fake_media()}), sess, tmp_path)
    assert seen["bytes"] == plain                                    # 两段拼好、解密后就是原片
    assert body["used"] == ["frames", "audio", "comments"] and len(decode_frames(body)) == 16
    reqs = video_requests(sess)
    assert len(reqs) == 2 and "range" not in reqs[0] and reqs[1]["range"] == f"bytes={half}-"
    assert not [u for u, _ in sess.requests if "cover" in u]          # 续传成功就不用封面
    assert list(tmp_path.iterdir()) == []


def _second_part(case: str, data: bytes) -> FakeResp:
    n, half = len(data), len(data) // 2
    if case == "start_mismatch":                                     # 服务器不管 Range，又从 0 开始给
        return FakeResp(status=206, headers={"Content-Range": f"bytes 0-{n - 1}/{n}"}, chunks=[data])
    if case == "total_star":                                         # 总长写成 *
        return FakeResp(status=206, headers={"Content-Range": f"bytes {half}-{n - 1}/*"}, chunks=[data[half:]])
    if case == "range_but_200":                                      # 带了 Range 却回 200（整个文件）
        return FakeResp(status=200, headers={"Content-Length": str(n)}, chunks=[data])
    if case == "length_changed":                                     # 两段的总长对不上
        return FakeResp(status=206, headers={"Content-Range": f"bytes {half}-{n}/{n + 1}"},
                        chunks=[data[half:] + b"x"])
    raise AssertionError(case)


@pytest.mark.parametrize("case,why", [("start_mismatch", "范围对不上"), ("total_star", "范围对不上"),
                                      ("range_but_200", "HTTP 200"), ("length_changed", "文件长度变了")])
def test_collect_aborts_bad_resume_and_falls_back_to_cover(sample_mp4, tmp_path, case, why):
    data = encrypt(sample_mp4.read_bytes())
    n, half = len(data), len(data) // 2
    first = FakeResp(headers={"Content-Length": str(n)}, chunks=[data[:half]])
    second = _second_part(case, data)
    sess = FakeSession({"stodownload": responses(first, second), "cover": cover_route()})
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": fake_media()}), sess, tmp_path)
    reqs = video_requests(sess)
    assert len(reqs) == 2 and reqs[1]["range"] == f"bytes={half}-"
    assert second.reads == 0                                         # 看头就中止，一个字节都不接
    assert body["used"] == ["cover", "comments"] and body["ok"] is True
    assert "视频下载失败" in body["note"] and why in body["note"]
    assert list(tmp_path.iterdir()) == []


def test_collect_aborts_resume_without_progress(sample_mp4, tmp_path):
    data = encrypt(sample_mp4.read_bytes())
    n, half = len(data), len(data) // 2
    first = FakeResp(headers={"Content-Length": str(n)}, chunks=[data[:half]])

    def empty_part():                                                # 206 头对，但一个字节都不给
        return FakeResp(status=206, headers={"Content-Range": f"bytes {half}-{n - 1}/{n}"}, chunks=[])

    sess = FakeSession({"stodownload": responses(first, then=empty_part), "cover": cover_route()})
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": fake_media()}), sess, tmp_path)
    assert len(video_requests(sess)) == 2                            # 没进展就停，不会一直要下去
    assert body["used"] == ["cover", "comments"] and "下载没有进展" in body["note"]
    assert list(tmp_path.iterdir()) == []


def test_download_gives_up_after_too_many_parts(tmp_path, monkeypatch):
    monkeypatch.setattr(material, "MAX_ROUNDS", 3)
    total = 10
    parts = [FakeResp(headers={"Content-Length": str(total)}, chunks=[b"a"])]
    parts += [FakeResp(status=206, headers={"Content-Range": f"bytes {i}-{total - 1}/{total}"}, chunks=[b"a"])
              for i in range(1, total)]
    sess = FakeSession({"stodownload": responses(*parts)})
    budget = material.Budget(time.monotonic() + 30)
    with pytest.raises(material.DownloadError, match="分段太多"):
        material.download(sess, "https://cdn.example/stodownload?x=1", tmp_path / "v", limit=1000, budget=budget)
    assert len(sess.requests) == 3


# ---------------------------------------------------------------------------
# 下载地址只认 http(s)（修正 M-2）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url", ["file:///C:/Windows/win.ini", "FILE:///etc/passwd", "ftp://cdn.example/v.mp4",
                                 "data:,abc", "//cdn.example/v.mp4", "", "http://[::1"])
def test_download_refuses_non_http_urls_without_request(tmp_path, url):
    sess = FakeSession({"": FakeResp(chunks=[b"x"])})                 # 真发了请求就会被记下
    with pytest.raises(material.DownloadError, match=r"不是 http\(s\)"):
        material.download(sess, url, tmp_path / "f", limit=100, budget=material.Budget(time.monotonic() + 30))
    assert sess.requests == [] and not (tmp_path / "f").exists()


def test_download_accepts_http_and_https(tmp_path):
    for url in ("http://cdn.example/a", "HTTPS://cdn.example/b"):
        sess = FakeSession({"cdn.example": FakeResp(chunks=[b"ok"])})
        assert material.download(sess, url, tmp_path / "f", limit=100,
                                 budget=material.Budget(time.monotonic() + 30)) == 2
        assert len(sess.requests) == 1


def test_collect_non_http_video_url_falls_back_to_cover(tmp_path):
    media = video_media(f"file:///C:/Users/x/stodownload?token={TOKEN}", f"https://finder.video.qq.com/cover?token={COVER_TOKEN}")
    sess = FakeSession({"stodownload": FakeResp(chunks=[b"x"]), "cover": cover_route()})
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": media}), sess, tmp_path)
    assert video_requests(sess) == []                                 # 视频一个请求都没发
    assert body["used"] == ["cover", "comments"] and "下载地址不是 http(s)" in body["note"]
    assert TOKEN not in body["note"] and "file:" not in body["note"]
    assert list(tmp_path.iterdir()) == []


def test_collect_non_http_image_urls_are_skipped_with_reason(tmp_path):
    media = {"kind": "images", "music": None, "cover_url": f"ftp://cdn.example/cover?token={COVER_TOKEN}",
             "images": [{"url": f"file:///C:/Users/x/img{i}?token={IMG_TOKEN}"} for i in range(2)]}
    sess = FakeSession({"": FakeResp(chunks=[synth_image("jpeg", 64, 64)])})
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": media}), sess, tmp_path)
    assert sess.requests == []                                       # 图片、封面都没发请求
    assert body["frames"] == [] and body["used"] == ["comments"]
    assert "2 张图片没取到（下载地址不是 http(s)" in body["note"]
    assert IMG_TOKEN not in body["note"] and COVER_TOKEN not in body["note"]
    assert list(tmp_path.iterdir()) == []


def _broken_mid_download():
    def boom(resp):
        if resp.reads > 2:
            raise ConnectionResetError("对方断开了连接")
    return FakeResp(headers={"Content-Length": "9000000"}, chunks=[b"x" * 65536] * 100, on_read=boom)


@pytest.mark.parametrize("case,why", [("mid_download", "下载"), ("bad_key", "解密"), ("broken_mp4", "抽帧")])
def test_collect_falls_back_to_cover_and_cleans_up(tmp_path, sample_mp4, case, why):
    if case == "mid_download":
        video = _broken_mid_download()
    elif case == "bad_key":
        video = FakeResp(headers={}, chunks=[encrypt(sample_mp4.read_bytes(), "999")])
    else:
        plain = b"\x00\x00\x00\x18ftypisom" + random.Random(3).randbytes(200000)
        video = FakeResp(headers={}, chunks=[encrypt(plain)])
    sess = FakeSession({"stodownload": video, "cover": cover_route()})
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": fake_media()}), sess, tmp_path)
    assert body["used"] == ["cover", "comments"] and body["ok"] is True
    assert why in body["note"]
    assert len(decode_frames(body)) == 1 and body["audio"] == ""
    assert list(tmp_path.iterdir()) == []


def test_collect_without_cover_has_no_pictures(tmp_path):
    sess = FakeSession({"stodownload": _broken_mid_download(),
                        "cover": urllib.error.HTTPError("x", 403, "Forbidden", {}, None)})
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": fake_media()}), sess, tmp_path)
    assert body["used"] == ["comments"] and body["frames"] == [] and body["ok"] is True
    assert "封面" in body["note"] and "HTTP 403" in body["note"]
    assert list(tmp_path.iterdir()) == []


def _cand(i, likes=5):
    return {"comment_id": f"c{i}", "nickname": f"某人{i}", "content": f"热评{i}", "like_count": likes}


def test_collect_reports_reply_candidates(cdn, sample_mp4, tmp_path):
    media = serve_video(cdn, sample_mp4)
    hot = {**HOT, "candidates": [_cand(i, 50 - i) for i in range(12)] + ["坏的", {"comment_id": ""}]}
    body = material.collect(TASK, FakePage({"hot_comments": hot, "post_media": media}), session(), tmp_path)
    assert body["reply_candidates"] == [_cand(i, 50 - i) for i in range(10)]          # 最多 10 条，只留四个字段
    assert "reply_candidates" not in str(body["comments"])
    hot["candidates"] = [{**_cand(1), "username": "v2_secret", "extra": 1}]
    body = material.collect(TASK, FakePage({"hot_comments": hot, "post_media": serve_video(cdn, sample_mp4)}),
                            session(), tmp_path)
    assert body["reply_candidates"] == [_cand(1)]


def test_collect_passes_reply_want(cdn, sample_mp4, tmp_path):
    # h12：任务带 reply_want=5 → 页面命令带 reply_want 和 deadline_ms（绝对截止时间）；候选上限是 2 × 5 = 10；上报 12 个收 10 个
    hot = {**HOT, "candidates": [_cand(i, 50 - i) for i in range(12)]}
    page = FakePage({"hot_comments": hot, "post_media": serve_video(cdn, sample_mp4)})
    body = material.collect({**TASK, "reply_want": 5}, page, session(), tmp_path)
    action, params, timeout = page.calls[0]
    assert action == "hot_comments" and params["reply_want"] == 5
    assert isinstance(params["deadline_ms"], int) and "budget_ms" not in params
    assert timeout <= material.PAGE_TIMEOUT
    assert body["reply_candidates"] == [_cand(i, 50 - i) for i in range(10)]
    # 想要的人数大、页面给得多：上限是 2 × reply_want，最多 500
    big = {**HOT, "candidates": [_cand(i, 900 - i) for i in range(600)]}
    page = FakePage({"hot_comments": big, "post_media": serve_video(cdn, sample_mp4)})
    body = material.collect({**TASK, "reply_want": 1000}, page, session(), tmp_path)
    assert len(body["reply_candidates"]) == 500
    page = FakePage({"hot_comments": big, "post_media": serve_video(cdn, sample_mp4)})
    body = material.collect({**TASK, "reply_want": 30}, page, session(), tmp_path)
    assert len(body["reply_candidates"]) == 60


class TimedPage(FakePage):
    """多记一下每次调用（＝命令入队）时的 time.time()。"""

    def call(self, action, params, timeout=60):
        self.at = getattr(self, "at", []) + [time.time()]
        return super().call(action, params, timeout)


def test_reply_reserve_covers_one_page_read_with_margin():
    # 页面那边一次读接口最多 20 秒（READ_TIMEOUT_MS），预留要比它多出余量
    assert material.REPLY_RESERVE_SECONDS >= 25


@pytest.mark.parametrize("deadline", [100, 10])
def test_collect_deadline_ms_is_enqueue_time_plus_timeout_minus_reserve(tmp_path, deadline):
    # 截止时间按命令入队那一刻算：入队时刻 + 这次的 timeout − 预留，单位毫秒、绝对时间（页面直接和 Date.now() 比）。
    # 剩下不到预留（deadline=10）时截止时间已经过了：页面只读第一页
    page = TimedPage({"hot_comments": HOT, "post_media": PageError("没找到这个作品")})
    material.collect({**TASK, "reply_want": 3}, page, session(), tmp_path, deadline=deadline)
    _, params, timeout = page.calls[0]
    assert timeout <= deadline and "budget_ms" not in params
    want = (page.at[0] + timeout - material.REPLY_RESERVE_SECONDS) * 1000
    assert isinstance(params["deadline_ms"], int) and abs(params["deadline_ms"] - want) < 50


@pytest.mark.parametrize("raw", [None, 0, -2, "5", 2.5, True, [3]])
def test_collect_without_valid_reply_want_is_h11_identical(cdn, sample_mp4, tmp_path, raw):
    hot = {**HOT, "candidates": [_cand(i, 50 - i) for i in range(12)]}
    page = FakePage({"hot_comments": hot, "post_media": serve_video(cdn, sample_mp4)})
    task = dict(TASK) if raw is None else {**TASK, "reply_want": raw}
    body = material.collect(task, page, session(), tmp_path)
    params = page.calls[0][1]
    assert "reply_want" not in params and "budget_ms" not in params and "deadline_ms" not in params
    assert body["reply_candidates"] == [_cand(i, 50 - i) for i in range(10)]


def test_collect_without_hot_comments_has_no_reply_candidates(cdn, sample_mp4, tmp_path):
    media = serve_video(cdn, sample_mp4)
    for hot in (PageError("还没有打开过视频评论区的窗口"), HOT):          # 读不到、旧页面不带 candidates
        body = material.collect(TASK, FakePage({"hot_comments": hot, "post_media": media}), session(), tmp_path)
        assert not body.get("reply_candidates")


def test_collect_hot_comments_failure_notes_reason(cdn, sample_mp4, tmp_path):
    media = serve_video(cdn, sample_mp4)
    page = FakePage({"hot_comments": PageError("还没有打开过视频评论区的窗口"), "post_media": media})
    body = material.collect(TASK, page, session(), tmp_path)
    assert body["comments"] == [] and "comments" not in body["used"]
    assert "热评" in body["note"] and "评论区的窗口" in body["note"]
    assert body["used"] == ["frames", "audio"] and body["ok"] is True


def test_collect_everything_fails_is_not_ok(tmp_path):
    page = FakePage({"hot_comments": PageError("页面 90 秒内没有回应"), "post_media": PageError("没找到这个作品")})
    body = material.collect(TASK, page, FakeSession({}), tmp_path)
    assert body["ok"] is False and body["used"] == [] and body["frames"] == [] and body["comments"] == []
    assert "热评" in body["note"] and "作品" in body["note"] and len(body["note"]) <= 200
    assert list(tmp_path.iterdir()) == []


def test_collect_deadline_stops_slow_download(tmp_path):
    slow = FakeResp(headers={}, chunks=iter(lambda: b"x" * 1024, None), on_read=lambda r: time.sleep(0.01))
    sess = FakeSession({"stodownload": slow, "cover": cover_route()})
    started = time.monotonic()
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": fake_media()}), sess, tmp_path,
                            deadline=0.5)
    assert time.monotonic() - started < 10
    assert "超时" in body["note"] and body["used"] == ["cover", "comments"]    # 封面另有一点宽限
    assert list(tmp_path.iterdir()) == []


def test_collect_cancel_stops_download(tmp_path):
    cancel = threading.Event()
    slow = FakeResp(headers={}, chunks=iter(lambda: b"x" * 1024, None),
                    on_read=lambda r: cancel.set() if r.reads > 3 else None)
    sess = FakeSession({"stodownload": slow, "cover": cover_route()})
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": fake_media()}), sess, tmp_path,
                            cancel=cancel)
    assert slow.reads < 10 and body["frames"] == []                  # 取消之后不再下载，也不下封面
    assert list(tmp_path.iterdir()) == []


def test_collect_never_puts_url_or_key_in_payload(tmp_path, capsys):
    media = fake_media()
    url = media["media"]["url"]
    sess = FakeSession({
        "stodownload": ValueError(f"unknown url type: {url}&X-snsvideoflag=xWT156"),
        "cover": urllib.error.URLError(f"cannot reach {media['media']['cover_url']}"),
    })
    page = FakePage({"hot_comments": PageError(f"读评论失败 {url}"), "post_media": media})
    body = material.collect(TASK, page, sess, tmp_path)
    dumped = json.dumps(body, ensure_ascii=False) + capsys.readouterr().out
    for secret in secrets_of(media) + ["X-snsvideoflag", "finder.video.qq.com"]:
        assert secret not in dumped, secret
    assert body["note"]                                              # 有原因，但不含地址


def test_collect_success_payload_has_no_secrets(cdn, sample_mp4, tmp_path, capsys):
    media = serve_video(cdn, sample_mp4)
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": media}), session(), tmp_path)
    dumped = json.dumps({k: v for k, v in body.items() if k not in ("frames", "audio")}, ensure_ascii=False)
    dumped += capsys.readouterr().out
    for secret in secrets_of(media) + ["127.0.0.1"]:
        assert secret not in dumped, secret


# ---------------------------------------------------------------------------
# 图片作品
# ---------------------------------------------------------------------------

def image_media(cdn: FakeCdn, fail_second: bool = False) -> dict:
    imgs = [("jpeg", 1440, 810), ("png", 600, 800), ("jpeg", 810, 1440)]
    out = []
    for i, (fmt, w, h) in enumerate(imgs):
        path = f"/img{i}?token={IMG_TOKEN}{i}"
        if fail_second and i == 1:
            cdn.add(path, b"forbidden", status=403, content_type="text/plain")
        else:
            cdn.add(path, synth_image(fmt, w, h, shade=40 * i), content_type="image/jpg")
        out.append({"url": cdn.base + path, "width": w, "height": h})
    return {"kind": "images", "images": out, "music": {"name": "晴天", "artist": "周杰伦"},
            "cover_url": out[0]["url"]}


def test_collect_image_post(cdn, tmp_path):
    media = image_media(cdn)
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": media}), session(), tmp_path)
    assert body["kind"] == "images" and body["ok"] is True
    assert body["used"] == ["images", "music", "comments"]
    frames = decode_frames(body)
    assert [image_size(f) for f in frames] == [(720, 404), (600, 800), (720, 1280)]   # 按顺序，宽 ≤ 720
    assert all(f[:3] == b"\xff\xd8\xff" for f in frames)
    assert body["music"] == "晴天 — 周杰伦"
    assert body["audio"] == "" and body["audio_format"] == "" and body["duration"] == 0   # 图片作品不要音轨
    assert [p.split("?")[0] for p in cdn.paths()] == ["/img0", "/img1", "/img2"]
    assert list(tmp_path.iterdir()) == []


def test_collect_image_post_partial_failure(cdn, tmp_path):
    media = image_media(cdn, fail_second=True)
    media["music"] = None
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": media}), session(), tmp_path)
    assert [image_size(f) for f in decode_frames(body)] == [(720, 404), (720, 1280)]
    assert body["used"] == ["images", "comments"] and body["music"] == ""
    assert "1 张" in body["note"]


@pytest.mark.parametrize("music,text", [({"name": "晴天", "artist": ""}, "晴天"), ({"name": "", "artist": "周杰伦"}, "周杰伦"),
                                        (None, ""), ({"name": "长" * 150, "artist": "歌手"}, "长" * 100)])
def test_music_text(music, text):
    assert material.music_text(music) == text


# ---------------------------------------------------------------------------
# 8 MB 上限
# ---------------------------------------------------------------------------

def _fake_extract(frame_bytes: int, audio_bytes: int, duration: int = 20):
    def extract(path, *, want_audio, budget=None):
        frames = [b"\xff\xd8\xff" + bytes([i]) * (frame_bytes - 3) for i in range(16)]
        audio = (b"\x00\x00\x00\x18ftypM4A " + b"\x00" * (audio_bytes - 12)) if want_audio else b""
        return frames, audio, duration
    return extract


@pytest.mark.parametrize("frame_bytes,audio_bytes,duration,frames_left,audio_kept", [
    (400_000, 2_000_000, 20, 15, True),     # 有音轨：先从后往前减截图，减 1 张就放得下
    (600_000, 1_000_000, 20, 11, True),
    (300_000, 1_000_000, 20, 16, True),     # 没超
    (900_000, 1_000_000, 20, 8, False),     # 留 8 张还超：丢音轨，截图再按 8 MB 从后往前减
    (100_000, 7_500_000, 1900, 16, False),  # 丢了音轨截图都放得下；「音轨只取前 30 分钟」一起去掉
])
def test_collect_caps_upload_at_8mb(cdn, sample_mp4, tmp_path, monkeypatch, frame_bytes, audio_bytes, duration,
                                    frames_left, audio_kept):
    monkeypatch.setattr(material, "extract", _fake_extract(frame_bytes, audio_bytes, duration))
    media = serve_video(cdn, sample_mp4)
    body = material.collect(TASK, FakePage({"hot_comments": HOT, "post_media": media}), session(), tmp_path)
    frames = decode_frames(body)
    audio = base64.b64decode(body["audio"])
    assert sum(map(len, frames)) + len(audio) <= 8 * 1000 * 1000
    assert len(frames) == frames_left and frames == [f for f in _fake_extract(frame_bytes, 12)(None, want_audio=False)[0]][:frames_left]
    assert ("audio" in body["used"]) is audio_kept and bool(audio) is audio_kept
    assert body["audio_format"] == ("m4a" if audio_kept else "")
    assert ("素材超过 8 MB，去掉了音轨" in body["note"]) is (not audio_kept)
    assert (f"截图从 16 张减到 {frames_left} 张" in body["note"]) is (frames_left < 16)
    assert "音轨只取前" not in body["note"]


def test_clean_stale_removes_only_old_leftovers(tmp_path):
    old, fresh, other = tmp_path / "material-old", tmp_path / "material-new", tmp_path / "keep-me"
    for d in (old, fresh, other):
        d.mkdir()
        (d / "f").write_bytes(b"x")
    past = time.time() - 3 * 3600
    os.utime(old, (past, past))
    material.clean_stale(tmp_path)
    assert not old.exists() and fresh.exists() and other.exists()
