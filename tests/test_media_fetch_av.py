"""media_fetch 的真 PyAV 测试：现场合成一个小视频，真的抽画面、转音频、走整条流程。
平台自己的环境没有 av 时这些测试会跳过；要跑它们，把有 av 的 site-packages（例如 helper 的环境）设进环境变量：
    SPH_TEST_AV_SITE=<项目目录>\\helper\\.venv\\Lib\\site-packages  python -m pytest tests\\test_media_fetch_av.py
"""
from __future__ import annotations

import io
import os
import sys
from fractions import Fraction
from pathlib import Path

import pytest

site = os.environ.get("SPH_TEST_AV_SITE")
if site and site not in sys.path:
    sys.path.append(site)                       # 放在最后：只借用 av，不盖掉平台自己的包

from sph_reply import media_fetch as M  # noqa: E402

av = M.load_av()
pytestmark = pytest.mark.skipif(av is None, reason="没有 PyAV（设 SPH_TEST_AV_SITE 指向有 av 的 site-packages）")


def make_mp4(path: Path, *, seconds: int = 6, width: int = 640, height: int = 360, video: bool = True, audio: bool = True) -> None:
    with av.open(str(path), "w", format="mp4") as out:
        vs = out.add_stream("mpeg4", rate=10) if video else None
        if vs is not None:
            vs.width, vs.height, vs.pix_fmt = width, height, "yuv420p"
        as_ = out.add_stream("aac", rate=44100) if audio else None
        if vs is not None:
            for i in range(seconds * 10):
                f = av.VideoFrame(width, height, "yuv420p")
                for k, p in enumerate(f.planes):
                    p.update(bytes([(i * 4 + k * 40) % 256]) * p.buffer_size)
                f.pts = i
                for pkt in vs.encode(f):
                    out.mux(pkt)
            for pkt in vs.encode():
                out.mux(pkt)
        if as_ is not None:
            samples = 1024
            for k in range(int(seconds * 44100 / samples)):
                af = av.AudioFrame(format="fltp", layout="stereo", samples=samples)
                for p in af.planes:
                    p.update(bytes(samples * 4))
                af.sample_rate = 44100
                af.pts = k * samples
                af.time_base = Fraction(1, 44100)
                for pkt in as_.encode(af):
                    out.mux(pkt)
            for pkt in as_.encode():
                out.mux(pkt)


NEVER = lambda: False  # noqa: E731


def jpeg_size(data: bytes) -> tuple[int, int]:
    with av.open(io.BytesIO(data)) as c:
        s = c.streams.video[0]
        return s.codec_context.width, s.codec_context.height


def test_extract_frames_gives_evenly_spread_jpegs_no_wider_than_720(tmp_path):
    f = tmp_path / "v.mp4"
    make_mp4(f, width=1280, height=720, audio=False)
    frames, duration = M.extract_frames(av, f, NEVER)
    assert 8 <= len(frames) <= M.FRAME_COUNT and duration == 6
    assert all(x[:3] == b"\xff\xd8\xff" for x in frames) and len(set(frames)) > 4
    assert jpeg_size(frames[0]) == (720, 404)                     # 宽缩到 720，宽高取偶数


def test_small_frames_are_not_enlarged(tmp_path):
    f = tmp_path / "v.mp4"
    make_mp4(f, width=320, height=180, audio=False)
    assert jpeg_size(M.extract_frames(av, f, NEVER)[0][0]) == (320, 180)


def test_expired_stops_frame_extraction_midway(tmp_path):
    f = tmp_path / "v.mp4"
    make_mp4(f, audio=False)
    calls = {"n": 0}

    def expired():
        calls["n"] += 1
        return calls["n"] > 6

    frames, _d = M.extract_frames(av, f, expired)
    assert 1 <= len(frames) < M.FRAME_COUNT


def test_no_video_stream_is_a_media_error(tmp_path):
    f = tmp_path / "a.mp4"
    make_mp4(f, video=False)
    with pytest.raises(M.MediaError):
        M.extract_frames(av, f, NEVER)


def test_encode_audio_gives_mono_16k_aac_m4a(tmp_path):
    f = tmp_path / "a.mp4"
    make_mp4(f, video=False)
    data, total = M.encode_audio(av, f, NEVER, M.AUDIO_BIT_RATE)
    assert data[4:8] == b"ftyp" and 5.5 < total < 6.6
    with av.open(io.BytesIO(data)) as c:
        s = c.streams.audio[0]
        assert (s.codec_context.name, s.codec_context.sample_rate, s.codec_context.channels) == ("aac", 16000, 1)
        assert 5.0 < float(c.duration) / av.time_base < 7.0


def test_a_video_without_an_audio_track_gives_no_audio(tmp_path):
    f = tmp_path / "v.mp4"
    make_mp4(f, audio=False)
    assert M.encode_audio(av, f, NEVER, M.AUDIO_BIT_RATE) == (b"", 0.0)


def test_cover_jpeg_passes_jpeg_through_and_converts_png(tmp_path):
    f = tmp_path / "v.mp4"
    make_mp4(f, audio=False)
    jpeg = M.extract_frames(av, f, NEVER)[0][0]
    assert M.cover_jpeg(av, jpeg) == jpeg
    frame = av.VideoFrame(64, 64, "rgb24")
    for p in frame.planes:
        p.update(bytes([90]) * p.buffer_size)
    cc = av.CodecContext.create("png", "w")
    cc.width, cc.height, cc.pix_fmt, cc.time_base = 64, 64, "rgb24", Fraction(1, 25)
    frame.pts = 0
    png = b"".join(bytes(p) for p in list(cc.encode(frame)) + list(cc.encode(None)))
    assert png[:4] == b"\x89PNG"
    assert M.cover_jpeg(av, png)[:3] == b"\xff\xd8\xff"
    assert M.cover_jpeg(av, b"garbage") == b"" and M.cover_jpeg(None, png) == b""


def test_audio_bit_rate_by_length():
    assert M.audio_bit_rate(600) == M.AUDIO_BIT_RATE and M.audio_bit_rate(3000) == M.AUDIO_LONG_BIT_RATE


class Resp:
    def __init__(self, body):
        self.status, self.body, self.pos = 200, body, 0
        self.headers = {"Content-Length": str(len(body))}

    def read(self, n):
        chunk = self.body[self.pos:self.pos + n]
        self.pos += len(chunk)
        return chunk

    def close(self):
        pass


class Opener:
    def __init__(self, *bodies):
        self.bodies = list(bodies)

    def open(self, req, timeout=None):
        return Resp(self.bodies.pop(0))


def test_whole_flow_with_real_pyav_from_download_to_frames_and_audio(tmp_path):
    v, a = tmp_path / "v.mp4", tmp_path / "a.mp4"
    make_mp4(v, audio=False)
    make_mp4(a, video=False)
    work = tmp_path / "material"
    media = M.Media(video_url="https://v11-weba.douyinvod.com/v.mp4?t=1", audio_url="https://v26-web.douyinvod.com/a.mp4?t=1",
                    cover_url="https://p3.douyinpic.com/c.jpeg", expires=0, duration=6)
    out = M.fetch_material(media, want_audio=True, work_dir=work, deadline=10**9, clock=lambda: 0.0,
                           opener=Opener(v.read_bytes(), a.read_bytes()))
    assert out.used == ["frames", "audio"] and 8 <= len(out.frames) <= 16 and out.audio[4:8] == b"ftyp"
    assert sum(map(len, out.frames)) + len(out.audio) < M.MAX_BYTES_TOTAL and out.duration == 6
    assert list(work.iterdir()) == []                              # 下载的文件拆完就删了
    text = "；".join(out.notes)
    assert "av=有" in text and "douyinvod.com" in text and "http" not in text and "?" not in text


def test_whole_flow_degrades_to_the_cover_when_the_downloaded_video_is_garbage(tmp_path):
    work = tmp_path / "material"
    f = tmp_path / "v.mp4"
    make_mp4(f, audio=False)
    cover = M.extract_frames(av, f, NEVER)[0][0]
    media = M.Media(video_url="https://v11-weba.douyinvod.com/v.mp4", cover_url="https://p3.douyinpic.com/c.jpeg")
    out = M.fetch_material(media, want_audio=False, work_dir=work, deadline=10**9, clock=lambda: 0.0,
                           opener=Opener(b"this is not a video at all" * 100, cover))
    assert out.used == ["cover"] and out.frames == [cover] and any("抽画面失败" in n for n in out.notes)
    assert list(work.iterdir()) == []
