"""抖音网页版客户端的素材任务：读热评（多读几页）、解出媒体地址、交给下载拆取（假的）。假浏览器页面，不连网。"""
from __future__ import annotations

import pytest

from sph_reply import media_fetch
from sph_reply.client import ChannelsError
from sph_reply.platforms import douyin_web as D
from test_douyin_web import comment, env, resp  # noqa: F401  （env 是 fixture）

VOD = "https://v11-weba.douyinvod.com/aaa/video.mp4?x=1"
VOD2 = "https://v26-web.douyinvod.com/bbb/video.mp4?x=1"
AUDIO = "https://v11-weba.douyinvod.com/ccc/audio.mp4?x=1"
COVER = "https://p3-pc-sign.douyinpic.com/ddd/cover.jpeg?x=1"


def gear(rate, *urls, h265=1):
    return {"bit_rate": rate, "is_h265": h265, "gear_name": f"g{rate}", "play_addr": {"url_list": list(urls), "data_size": 1}}


def detail_body(**video):
    base = {"duration": 229249, "cdn_url_expired": 1_795_000_000,
            "bit_rate": [gear(900, VOD2), gear(300, "https://www.douyin.com/aweme/v1/play/?sign=x", VOD),
                         gear(500, "https://x.zjcdn.com/a.mp4")],
            "bit_rate_audio": [{"audio_meta": {"url_list": {"main_url": AUDIO, "backup_url": []}}}],
            "cover": {"url_list": [COVER]}}
    base.update(video)
    return {"status_code": 0, "aweme_detail": {"desc": "视频文案", "statistics": {"comment_count": 99}, "video": base}}


class Fetcher:
    """假的下载拆取：记下收到的参数，交回固定结果。"""

    def __init__(self):
        self.calls = []
        self.result = media_fetch.Fetched(frames=[b"\xff\xd8\xff" + b"1" * 20] * 3, audio=b"", duration=229,
                                          used=["frames"], notes=["av=有", "画面 3 张"])

    def __call__(self, media, **kw):
        self.calls.append((media, kw))
        return self.result


@pytest.fixture
def cm(env):
    client, world, pool, sleeps, clock = env
    world.detail = detail_body()
    fetcher = Fetcher()
    client.media_fetcher = fetcher
    return client, world, fetcher, sleeps


# ---------------------------------------------------------------- 解出媒体地址

def test_pick_media_takes_the_lowest_bitrate_allowed_video_audio_cover_and_expiry():
    m = D.pick_media(detail_body())
    assert m.video_url == VOD                        # 码率最低的一档里，抖音自己的播放入口（www.douyin.com）不要，取白名单里的
    assert m.audio_url == AUDIO and m.cover_url == COVER
    assert m.expires == 1_795_000_000 and m.duration == 229


def test_pick_media_skips_gears_whose_hosts_are_not_whitelisted():
    body = detail_body(bit_rate=[gear(300, "https://www.douyin.com/aweme/v1/play/?sign=x"),
                                gear(400, "https://x.zjcdn.com/a.mp4"), gear(900, VOD2)])
    assert D.pick_media(body).video_url == VOD2


def test_pick_media_falls_back_to_play_addr_and_accepts_list_audio_urls():
    body = detail_body(bit_rate=[], play_addr={"url_list": [VOD]},
                       bit_rate_audio=[{"audio_meta": {"url_list": [AUDIO]}}])
    m = D.pick_media(body)
    assert m.video_url == VOD and m.audio_url == AUDIO


@pytest.mark.parametrize("body", [{}, {"aweme_detail": None}, {"aweme_detail": {"video": []}},
                                  {"aweme_detail": {"video": {"bit_rate": "坏的", "cover": 3}}}])
def test_pick_media_with_nothing_usable_gives_empty_media(body):
    m = D.pick_media(body)
    assert (m.video_url, m.audio_url, m.cover_url, m.expires, m.duration) == ("", "", "", 0, 0)


# ---------------------------------------------------------------- collect_material

def test_collect_material_hands_the_media_to_the_fetcher_with_a_total_deadline(cm, tmp_path):
    client, world, fetcher, _s = cm
    got = client.collect_material("7500001", True, tmp_path)
    media, kw = fetcher.calls[0]
    assert media.video_url == VOD and media.audio_url == AUDIO
    assert kw["want_audio"] is True and kw["work_dir"] == tmp_path
    assert kw["deadline"] == media_fetch.MATERIAL_TOTAL_SECONDS            # 总期限：开始时刻 + 常量（假时钟停在 0）
    assert got["kind"] == "video" and len(got["frames"]) == 3 and got["audio"] == b"" and got["audio_format"] == ""
    assert got["duration"] == 229 and got["used"] == ["frames", "comments"]
    assert world.opened == ["https://www.douyin.com/video/7500001"]


def test_collect_material_with_audio_reports_m4a(cm):
    client, _w, fetcher, _s = cm
    fetcher.result = media_fetch.Fetched(frames=[b"x"], audio=b"\x00\x00\x00\x18ftyp", duration=60,
                                         used=["frames", "audio"], notes=["av=有"])
    got = client.collect_material("7500001", True)
    assert got["audio_format"] == "m4a" and got["audio"].startswith(b"\x00\x00\x00\x18ftyp")
    assert got["used"] == ["frames", "audio", "comments"]


def test_cover_only_is_reported_as_cover(cm):
    client, _w, fetcher, _s = cm
    fetcher.result = media_fetch.Fetched(frames=[b"x"], used=["cover"], notes=["av=无"])
    assert client.collect_material("7500001")["used"] == ["cover", "comments"]


def test_nothing_fetched_still_returns_the_hot_comments(cm):
    client, _w, fetcher, _s = cm
    fetcher.result = media_fetch.Fetched(notes=["av=无", "没装 PyAV，不拆视频"])
    got = client.collect_material("7500001")
    assert got["frames"] == [] and got["audio"] == b"" and got["used"] == ["comments"]
    assert got["comments"] and got["note"] == "下载诊断：av=无；没装 PyAV，不拆视频"


def test_the_note_is_the_download_diagnostic_and_fits_the_limit(cm):
    client, _w, fetcher, _s = cm
    fetcher.result = media_fetch.Fetched(notes=["av=有", "视频 douyinvod.com HTTP 200 6171173 字节 7.7 秒"] + ["很长的说明" * 20])
    note = client.collect_material("7500001")["note"]
    assert note.startswith("下载诊断：av=有；视频 douyinvod.com HTTP 200") and len(note) <= 200
    assert "http" not in note and "?" not in note                         # 说明里没有地址和参数


def test_hot_comments_keep_only_text_and_likes(cm):
    client, _w, _f, _s = cm
    got = client.collect_material("7500001")
    assert all(set(h) == {"content", "like_count"} for h in got["comments"])
    assert "昵称" not in repr(got["comments"])


def test_collect_material_without_comment_response_is_a_plain_error_and_fetches_nothing(cm):
    client, world, fetcher, _s = cm
    world.no_comments = True
    with pytest.raises(ChannelsError) as e:
        client.collect_material("7500001")
    assert e.value.code is None and fetcher.calls == []


def test_default_fetcher_is_the_real_one_and_without_a_work_dir_only_comments_are_used(env):
    client, world, _p, _s, _c = env
    world.detail = detail_body()
    assert client.media_fetcher is media_fetch.fetch_material
    got = client.collect_material("7500001", False, None)
    assert got["frames"] == [] and got["used"] == ["comments"] and "没有素材目录" in got["note"]


# ---------------------------------------------------------------- 多读热评（为了接梗）

def page(start, n):
    return {"status_code": 0, "comments": [comment(i) for i in range(start, start + n)]}


def test_more_hot_comments_are_loaded_by_real_wheel_on_the_comment_list(cm):
    client, world, _f, sleeps = cm
    world.comment_pages = [page(5, 5), page(10, 5), page(15, 5)]
    got = client.collect_material("7500001")
    assert len(got["comments"]) == D.HOT_TARGET and world.actions == ["wheel"] * 3
    assert len(sleeps) >= 3                                               # 每次滚之前停一会儿


def test_hot_comments_stop_when_a_wheel_brings_nothing_new(cm):
    client, world, _f, _s = cm
    world.comment_pages = [page(0, 5)]                                   # 和第一页一样：全是重复的 cid
    assert len(client.collect_material("7500001")["comments"]) == 5


def test_hot_comments_wheel_count_is_capped(cm, monkeypatch):
    client, world, _f, _s = cm
    monkeypatch.setattr(D, "MAX_HOT_WHEELS", 2)
    world.comment_pages = [page(5, 1), page(6, 1), page(7, 1), page(8, 1)]
    assert len(client.collect_material("7500001")["comments"]) == 7 and world.actions == ["wheel"] * 2


def test_hot_comments_without_a_comment_list_use_only_the_first_page(cm):
    client, world, _f, _s = cm
    world.list_point = None
    world.comment_pages = [page(5, 5)]
    assert len(client.collect_material("7500001")["comments"]) == 5 and world.actions == []


def test_hot_comments_evaluate_error_uses_only_the_first_page(cm):
    client, world, _f, _s = cm
    world.list_point = RuntimeError("boom")
    assert len(client.collect_material("7500001")["comments"]) == 5


def test_late_comment_pages_are_ignored_not_an_error(cm):
    client, world, _f, _s = cm
    world.wheel_capture = lambda paths: [{**resp(D.COMMENTS, ""), "late": True}]
    assert len(client.collect_material("7500001")["comments"]) == 5


def test_hot_comments_page_time_is_capped(cm, monkeypatch):
    client, world, _f, _s = cm
    client._clock = lambda: 0.0 if not world.actions else 1000.0          # 滚过一次之后时间就超了
    world.comment_pages = [page(5, 5), page(10, 5), page(15, 5)]
    assert world.actions == [] or True
    got = client.collect_material("7500001")
    assert len(got["comments"]) == 10 and world.actions == ["wheel"]
