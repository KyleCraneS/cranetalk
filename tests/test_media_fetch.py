"""media_fetch：下载（白名单、请求头、重定向、上限、期限、重试）和整条流程的降级。假下载器、假拆取，不连网、不需要 PyAV。"""
from __future__ import annotations

import builtins
import io
import re
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from sph_reply import media_fetch as M

VOD = "https://v11-weba.douyinvod.com/aaa/video.mp4?x=secret-token"
AUDIO = "https://v26-web.douyinvod.com/bbb/audio.mp4?x=secret-token"
COVER = "https://p3-pc-sign.douyinpic.com/ccc/cover.jpeg?x=secret-token"
JPEG = b"\xff\xd8\xff\xe0" + b"c" * 30


class Resp:
    def __init__(self, body=b"data", status=200, length=None):
        self.status, self.body, self._pos = status, body, 0
        self.headers = {"Content-Length": str(len(body) if length is None else length)}
        self.closed = False

    def read(self, n):
        chunk = self.body[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk

    def close(self):
        self.closed = True


class Opener:
    """按顺序给结果：Resp 照常返回；异常实例就抛出去。记下每次请求。"""

    def __init__(self, *results):
        self.results, self.requests, self.timeouts = list(results), [], []

    def open(self, req, timeout=None):
        self.requests.append(req)
        self.timeouts.append(timeout)
        r = self.results.pop(0) if self.results else Resp()
        if isinstance(r, Exception):
            raise r
        return r


def http_error(code):
    return urllib.error.HTTPError("https://x", code, "msg", {}, io.BytesIO(b""))


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


# ---------------------------------------------------------------- 白名单

@pytest.mark.parametrize("url,want", [
    (VOD, "douyinvod.com"), (COVER, "douyinpic.com"), ("https://douyinvod.com/a", "douyinvod.com"),
    ("http://v11-weba.douyinvod.com/a", ""),                      # 不是 https
    ("https://evil-douyinvod.com/a", ""), ("https://douyinvod.com.evil.com/a", ""),
    ("https://douyinvod.com@evil.com/a", ""), ("https://www.douyin.com/aweme/v1/play/?sign=x", ""),
    ("https://x.zjcdn.com/a.mp4", ""), ("", ""), ("not a url", ""), ("https:///path", ""),
])
def test_host_suffix_whitelist(url, want):
    assert M.host_suffix(url) == want


# ---------------------------------------------------------------- download

def test_download_sends_only_an_honest_user_agent_no_cookie_no_referer_get(tmp_path):
    opener = Opener(Resp(b"abc" * 100))
    got = M.download(VOD, tmp_path / "v.mp4", limit=10_000, deadline=60, opener=opener, clock=Clock())
    assert (tmp_path / "v.mp4").read_bytes() == b"abc" * 100
    assert (got.suffix, got.status, got.size) == ("douyinvod.com", 200, 300)
    req = opener.requests[0]
    assert req.get_method() == "GET" and dict(req.header_items()) == {"User-agent": M.USER_AGENT}
    assert opener.results == [] and opener.timeouts[0] <= M.DOWNLOAD_IO_TIMEOUT


def test_download_accepts_206_and_rejects_other_statuses(tmp_path):
    assert M.download(VOD, tmp_path / "a", limit=100, deadline=60, opener=Opener(Resp(b"x", status=206)), clock=Clock()).status == 206
    with pytest.raises(M.HttpFailed) as e:
        M.download(VOD, tmp_path / "b", limit=100, deadline=60, opener=Opener(Resp(b"x", status=204)), clock=Clock())
    assert e.value.status == 204 and not (tmp_path / "b").exists()


def test_not_whitelisted_host_is_refused_without_any_request(tmp_path):
    opener = Opener()
    with pytest.raises(M.NotAllowed) as e:
        M.download("https://x.zjcdn.com/a.mp4?token=1", tmp_path / "v", limit=100, deadline=60, opener=opener, clock=Clock())
    assert opener.requests == [] and "zjcdn.com" in str(e.value)
    assert "x.zjcdn.com" not in str(e.value) and "token" not in str(e.value)        # 说明里只有主机后缀


def test_redirects_are_not_followed():
    handler = M._NoRedirect()
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://evil.com/") is None
    assert any(isinstance(h, M._NoRedirect) for h in M.default_opener().handlers)


@pytest.mark.parametrize("code", [301, 302, 403, 404, 410, 500])
def test_http_errors_are_failures_and_never_retried(tmp_path, code):
    opener = Opener(http_error(code))
    with pytest.raises(M.HttpFailed) as e:
        M.download(VOD, tmp_path / "v", limit=100, deadline=60, opener=opener, clock=Clock())
    assert e.value.status == code and len(opener.requests) == 1 and not (tmp_path / "v").exists()
    assert "secret-token" not in str(e.value)


def test_a_connection_error_is_retried_once_after_two_seconds(tmp_path):
    clock = Clock()
    opener = Opener(urllib.error.URLError(ConnectionResetError("reset")), Resp(b"ok"))
    got = M.download(VOD, tmp_path / "v", limit=100, deadline=60, opener=opener, clock=clock, sleep=clock.sleep)
    assert got.size == 2 and len(opener.requests) == 2 and clock.t == M.CONNECT_RETRY_GAP


def test_two_connection_errors_give_up(tmp_path):
    clock = Clock()
    opener = Opener(urllib.error.URLError(TimeoutError()), TimeoutError("again"))
    with pytest.raises(M.ConnectFailed):
        M.download(VOD, tmp_path / "v", limit=100, deadline=60, opener=opener, clock=clock, sleep=clock.sleep)
    assert len(opener.requests) == 2 and not (tmp_path / "v").exists()


def test_content_length_over_the_limit_is_refused_before_reading(tmp_path):
    resp = Resp(b"x" * 10, length=10_000_000)
    with pytest.raises(M.TooLarge):
        M.download(VOD, tmp_path / "v", limit=1000, deadline=60, opener=Opener(resp), clock=Clock())
    assert resp._pos == 0 and resp.closed and not (tmp_path / "v").exists()


def test_streaming_over_the_limit_stops_and_leaves_no_file(tmp_path):
    resp = Resp(b"x" * 500_000, length=0)                    # 头里不说大小：边读边数
    with pytest.raises(M.TooLarge):
        M.download(VOD, tmp_path / "v", limit=100_000, deadline=60, opener=Opener(resp), clock=Clock())
    assert not (tmp_path / "v").exists() and resp.closed


def test_download_deadline_stops_a_slow_download(tmp_path):
    clock = Clock()

    class Slow(Resp):
        def read(self, n):
            clock.t += 40                                    # 每读一块过去 40 秒
            return super().read(n)

    with pytest.raises(M.Expired):
        M.download(VOD, tmp_path / "v", limit=10**9, deadline=90, opener=Opener(Slow(b"x" * 10**6, length=0)), clock=clock)
    assert not (tmp_path / "v").exists()


def test_limits_are_the_documented_constants():
    assert (M.MAX_VIDEO_BYTES, M.MAX_AUDIO_BYTES) == (100 * 1024 * 1024, 40 * 1024 * 1024)
    assert (M.DOWNLOAD_IO_TIMEOUT, M.VIDEO_DEADLINE, M.AUDIO_DEADLINE, M.MATERIAL_TOTAL_SECONDS) == (20, 90, 60, 240)
    assert (M.FRAME_COUNT, M.AUDIO_MAX_SECONDS, M.MAX_BYTES_TOTAL) == (16, 1800, 8 * 1024 * 1024)


# ---------------------------------------------------------------- load_av：任何异常都当没装

def test_load_av_treats_import_error_and_os_error_as_not_installed(monkeypatch):
    real_import = builtins.__import__

    def failing(error):
        def fake(name, *a, **k):
            if name == "av":
                raise error
            return real_import(name, *a, **k)
        return fake

    for error in (ImportError("no av"), OSError("DLL load failed"), RuntimeError("weird")):
        monkeypatch.setattr(builtins, "__import__", failing(error))
        assert M.load_av() is None
    monkeypatch.setattr(builtins, "__import__", real_import)


# ---------------------------------------------------------------- fetch_material（假拆取）

class FakeAv:
    """只是个占位：真正的拆取函数在测试里换成假的。"""


@pytest.fixture
def flow(monkeypatch, tmp_path):
    state = {"frames": [JPEG] * 4, "duration": 229, "audio": b"\x00\x00\x00\x18ftypM4A ", "extract_error": None,
             "audio_error": None, "seen": []}

    def extract_frames(av, path, expired):
        state["seen"].append(("video", path.read_bytes()))
        assert path.exists()                                    # 拆的时候文件在
        if state["extract_error"]:
            raise state["extract_error"]
        return list(state["frames"]), state["duration"]

    def encode_audio(av, path, expired, bit_rate):
        state["seen"].append(("audio", path.read_bytes()))
        if state["audio_error"]:
            raise state["audio_error"]
        return state["audio"], 229.0

    monkeypatch.setattr(M, "extract_frames", extract_frames)
    monkeypatch.setattr(M, "encode_audio", encode_audio)
    state["work"] = tmp_path / "material"
    return state


def run(flow, opener, *, want_audio=False, media=None, av=FakeAv(), deadline=240.0, clock=None, wall=lambda: 1_700_000_000):
    clock = clock or Clock()
    media = media or M.Media(video_url=VOD, audio_url=AUDIO, cover_url=COVER, expires=1_800_000_000, duration=229)
    out = M.fetch_material(media, want_audio=want_audio, work_dir=flow["work"], deadline=deadline, clock=clock,
                           opener=opener, av_loader=lambda: av, wall=wall, sleep=clock.sleep)
    return out


def no_leftovers(flow):
    work = flow["work"]
    assert not work.exists() or list(work.iterdir()) == []         # 下载的临时目录拆完就删


def test_video_only_when_audio_is_not_wanted(flow):
    opener = Opener(Resp(b"VIDEO"))
    out = run(flow, opener)
    assert out.frames == [JPEG] * 4 and out.audio == b"" and out.used == ["frames"] and out.duration == 229
    assert len(opener.requests) == 1 and flow["seen"] == [("video", b"VIDEO")]    # 没下音频
    assert out.notes[0] == "av=有" and "画面 4 张" in out.notes
    no_leftovers(flow)


def test_video_and_audio_when_audio_is_wanted(flow):
    out = run(flow, Opener(Resp(b"VIDEO"), Resp(b"AUDIO")), want_audio=True)
    assert out.used == ["frames", "audio"] and out.audio.endswith(b"M4A ") and len(out.frames) == 4
    assert [k for k, _ in flow["seen"]] == ["video", "audio"]
    no_leftovers(flow)


def test_audio_failure_keeps_the_frames(flow):
    flow["audio_error"] = RuntimeError("boom")
    out = run(flow, Opener(Resp(b"V"), Resp(b"A")), want_audio=True)
    assert out.used == ["frames"] and out.audio == b"" and len(out.frames) == 4
    assert any("转音频失败" in n for n in out.notes)
    no_leftovers(flow)


def test_audio_download_failure_keeps_the_frames(flow):
    out = run(flow, Opener(Resp(b"V"), http_error(403)), want_audio=True)
    assert out.used == ["frames"] and any("音频下载失败：HTTP 403" in n for n in out.notes)


def test_video_download_failure_falls_back_to_the_cover(flow):
    out = run(flow, Opener(http_error(403), Resp(JPEG)))
    assert out.frames == [JPEG] and out.used == ["cover"]
    assert any("视频下载失败：HTTP 403" in n for n in out.notes)
    no_leftovers(flow)


def test_decode_failure_falls_back_to_the_cover(flow):
    flow["extract_error"] = M.MediaError("一张画面都没抽出来")
    out = run(flow, Opener(Resp(b"V"), Resp(JPEG)))
    assert out.frames == [JPEG] and out.used == ["cover"]
    no_leftovers(flow)


def test_nothing_works_means_nothing_is_returned_and_never_an_exception(flow):
    out = run(flow, Opener(http_error(403), http_error(404)))
    assert out.frames == [] and out.audio == b"" and out.used == []
    assert any("封面下载失败：HTTP 404" in n for n in out.notes)


def test_no_av_means_cover_only_and_a_note(flow):
    out = run(flow, Opener(Resp(JPEG)), av=None)
    assert out.notes[0] == "av=无" and "没装 PyAV，不拆视频" in out.notes
    assert out.frames == [JPEG] and out.used == ["cover"]
    assert flow["seen"] == []


def test_no_av_and_a_non_jpeg_cover_gives_nothing(flow):
    out = run(flow, Opener(Resp(b"RIFFwebp")), av=None)
    assert out.frames == [] and "封面转不成 JPEG" in out.notes


def test_expired_address_is_not_downloaded(flow):
    opener = Opener()
    out = run(flow, opener, media=M.Media(video_url=VOD, expires=1_600_000_000), wall=lambda: 1_700_000_000)
    assert opener.requests == [] and "地址已过期" in out.notes and out.frames == []


def test_not_whitelisted_urls_degrade_without_requests(flow):
    opener = Opener()
    out = run(flow, opener, media=M.Media(video_url="https://x.zjcdn.com/a.mp4", cover_url="https://www.douyin.com/c.jpeg"))
    assert opener.requests == [] and out.frames == []
    assert any("视频下载失败" in n and "zjcdn.com" in n for n in out.notes)


def test_no_work_dir_means_nothing_is_downloaded(flow):
    opener = Opener()
    out = M.fetch_material(M.Media(video_url=VOD), want_audio=True, work_dir=None, deadline=10, clock=Clock(),
                           opener=opener, av_loader=lambda: FakeAv())
    assert opener.requests == [] and "没有素材目录" in out.notes


def test_the_total_deadline_stops_everything_and_returns_what_it_has(flow):
    clock = Clock()
    clock.t = 241.0                                           # 已经过了总期限
    opener = Opener()
    out = run(flow, opener, clock=clock, deadline=240.0)
    assert opener.requests == [] and out.frames == [] and out.audio == b""


def test_deadline_between_steps_keeps_the_frames(flow, monkeypatch):
    clock = Clock()

    def extract_frames(av, path, expired):
        clock.t += 200                                        # 抽画面花了很久：音频就不下了
        return [JPEG] * 2, 229

    monkeypatch.setattr(M, "extract_frames", extract_frames)
    opener = Opener(Resp(b"V"), Resp(b"A"))
    out = run(flow, opener, want_audio=True, clock=clock, deadline=150.0)
    assert out.used == ["frames"] and len(opener.requests) == 1


def test_temp_files_are_removed_even_when_something_unexpected_happens(flow, monkeypatch):
    def boom(*a, **k):
        raise KeyError("意外")

    monkeypatch.setattr(M, "extract_frames", boom)
    out = run(flow, Opener(Resp(b"V"), Resp(JPEG)))
    assert out.frames == [JPEG] and out.used == ["cover"]       # 意外在拆取里被接住，退回封面
    no_leftovers(flow)
    monkeypatch.setattr(M, "_fetch_into", boom)
    out = run(flow, Opener(Resp(b"V")))
    assert out.frames == [] and out.used == [] and any("意外" in n for n in out.notes)
    no_leftovers(flow)


def test_notes_never_contain_addresses_tokens_or_full_hostnames(flow):
    opener = Opener(Resp(b"V"), http_error(403), http_error(404))
    out = run(flow, opener, want_audio=True)
    text = "；".join(out.notes)
    for bad in ("http", "secret-token", "?", "v11-weba", "v26-web", "p3-pc-sign", "/aaa/", "/bbb/"):
        assert bad not in text, bad
    assert "douyinvod.com" in text                              # 只有主机后缀


# ---------------------------------------------------------------- 总字节

def test_fit_budget_drops_frames_before_audio_then_audio():
    notes = []
    keep, audio = M.fit_budget([b"f" * 600_000] * 16, b"a" * 1_000_000, notes)
    assert len(keep) == 12 and audio and sum(map(len, keep)) + len(audio) <= M.MAX_BYTES_TOTAL      # 先减画面
    assert "画面减到 12 张" in notes
    notes = []
    keep, audio = M.fit_budget([b"f" * 1_000_000] * 9, b"a" * 3_000_000, notes)                     # 减到 8 张还超：丢音频
    assert audio == b"" and "音频太大已丢" in notes and len(keep) == 8
    keep, audio = M.fit_budget([b"f" * 100] * 16, b"a" * 100, [])                                   # 不超就原样
    assert len(keep) == 16 and audio == b"a" * 100


def test_audio_is_dropped_from_used_when_it_does_not_fit(flow, monkeypatch):
    flow["frames"] = [b"f" * 1_000_000] * 9
    flow["audio"] = b"a" * 3_000_000
    out = run(flow, Opener(Resp(b"V"), Resp(b"A")), want_audio=True)
    assert out.audio == b"" and "audio" not in out.used and len(out.frames) == 8


def test_media_fetch_source_never_sends_cookies_or_referer():
    src = Path(M.__file__).read_text(encoding="utf-8")
    assert not re.search(r"""["'](Cookie|Authorization|X-Bogus)["']""", src, re.I)             # 代码里没有这些请求头
    assert not re.search(r"a_bogus|msToken", src)
    assert re.findall(r"headers=\{[^}]*\}", src) == ['headers={"User-Agent": USER_AGENT}']
    # Referer 只在调用方给了 referer 参数时加（小红书），抖音不传就不带
    assert re.findall(r"""["']Referer["']""", src, re.I) == ['"Referer"']
    assert 'req.add_header("Referer", referer)' in src


# ---------------------------------------------------------------- 小红书：白名单参数、Referer、图片列表

XHS_IMG = "https://sns-webpic-qc.xhscdn.com/202611/abc/1040g?x=secret-token"


def test_download_xhs_needs_allowed_param(tmp_path):
    with pytest.raises(M.NotAllowed):
        M.download(XHS_IMG, tmp_path / "a.jpg", limit=1000, deadline=60, opener=Opener(Resp(JPEG)), clock=Clock())
    got = M.download(XHS_IMG, tmp_path / "a.jpg", limit=1000, deadline=60, opener=Opener(Resp(JPEG)), clock=Clock(),
                     allowed=M.XHS_HOST_SUFFIXES)
    assert got.suffix == "xhscdn.com" and (tmp_path / "a.jpg").read_bytes() == JPEG
    assert M.host_suffix(XHS_IMG) == "" and M.host_suffix(XHS_IMG, M.XHS_HOST_SUFFIXES) == "xhscdn.com"
    assert M.host_suffix(VOD, M.XHS_HOST_SUFFIXES) == ""                   # 小红书的白名单不认抖音的
    assert M.ALLOWED_HOST_SUFFIXES == ("douyinvod.com", "douyinpic.com")   # 抖音白名单不变


def test_download_sends_referer_only_when_given(tmp_path):
    opener = Opener(Resp(JPEG), Resp(JPEG))
    M.download(XHS_IMG, tmp_path / "a", limit=1000, deadline=60, opener=opener, clock=Clock(),
               allowed=M.XHS_HOST_SUFFIXES, referer=M.XHS_REFERER)
    M.download(XHS_IMG, tmp_path / "b", limit=1000, deadline=60, opener=opener, clock=Clock(),
               allowed=M.XHS_HOST_SUFFIXES)
    assert opener.requests[0].get_header("Referer") == M.XHS_REFERER == "https://www.xiaohongshu.com/"
    assert opener.requests[1].get_header("Referer") is None
    assert opener.requests[0].get_header("Cookie") is None and opener.requests[0].get_header("User-agent") == M.USER_AGENT


def xhs_media(n, cover=""):
    return M.Media(image_urls=[XHS_IMG + str(i) for i in range(n)], cover_url=cover, allowed=M.XHS_HOST_SUFFIXES,
                   referer=M.XHS_REFERER)


def test_fetch_images_converts_and_caps(flow):
    opener = Opener(*[Resp(JPEG) for _ in range(12)])
    out = run(flow, opener, media=xhs_media(12))
    assert out.frames == [JPEG] * M.MAX_IMAGES == [JPEG] * 9 and out.used == ["images"]
    assert len(opener.requests) == 9 and "图片 9 张" in out.notes
    assert all(r.get_header("Referer") == M.XHS_REFERER for r in opener.requests)
    assert flow["seen"] == []                                             # 图片分支不碰视频
    text = "；".join(out.notes)
    assert "http" not in text and "secret-token" not in text and "sns-webpic" not in text
    no_leftovers(flow)


def test_fetch_images_webp_needs_av_and_bad_ones_are_dropped(flow, monkeypatch):
    monkeypatch.setattr(M, "cover_jpeg", lambda av, raw: JPEG if raw == b"RIFFwebp" else b"")
    out = run(flow, Opener(Resp(b"RIFFwebp"), Resp(b"garbage")), media=xhs_media(2))
    assert out.frames == [JPEG] and out.used == ["images"] and "图片 1 张" in out.notes


def test_fetch_images_all_fail_falls_back_to_cover(flow):
    cover = "https://sns-webpic-qc.xhscdn.com/cover?x=secret-token"
    out = run(flow, Opener(http_error(403), http_error(403), Resp(JPEG)), media=xhs_media(2, cover=cover))
    assert out.used == ["cover"] and out.frames == [JPEG]
    assert "图片都没拿到" in out.notes and any("HTTP 403" in n for n in out.notes)
    no_leftovers(flow)


def test_fetch_images_all_fail_no_cover(flow):
    out = run(flow, Opener(http_error(403), http_error(404)), media=xhs_media(2))
    assert out.frames == [] and out.used == [] and "图片都没拿到" in out.notes
