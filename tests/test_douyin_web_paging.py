"""读博主主页翻页：页面自己连发的几页一次读全（settle）、不够用真实滚轮分步滚、读不到的页不当成翻到底。假浏览器页面。"""
from __future__ import annotations

import pytest

from sph_reply.client import ChannelsError
from sph_reply.platforms import douyin_web as D
from test_douyin_web import FakePage, env, posts_page, resp  # noqa: F401  （env 是 fixture）

SEC = "MS4wLjABAAAAtest"


def page_hits(*pages, late=()):
    """页面打开后自己连发的几页作品列表（每页 18 条）；late 里的下标那一页是「录制开始前就在途」的（text 空、late 真）。"""
    rows = []
    for i, p in enumerate(pages):
        r = resp(D.POSTS, p)
        if i in late:
            r = {**r, "text": "", "late": True}
        rows.append(r)
    return rows


@pytest.fixture
def calls(monkeypatch):
    """记下 capture 和 wheel_capture 收到的参数。"""
    got = {"capture": [], "wheel": []}
    real_capture, real_wheel = FakePage.capture, FakePage.wheel_capture

    def capture(self, url, paths, wait_seconds=15, settle=0.0):
        got["capture"].append((url, list(paths), wait_seconds, settle))
        return real_capture(self, url, paths, wait_seconds, settle)

    def wheel(self, x, y, delta_y, paths, wait_seconds=10, settle=0.0):
        got["wheel"].append((x, y, delta_y, list(paths), wait_seconds, settle))
        return real_wheel(self, x, y, delta_y, paths, wait_seconds, settle)

    monkeypatch.setattr(FakePage, "capture", capture)
    monkeypatch.setattr(FakePage, "wheel_capture", wheel)
    return got


def test_the_pages_that_load_by_themselves_are_all_read_without_any_wheel(env, calls):
    """页面打开后自己连发 3 页（54 个视频）：录到安静就全读回来，够数就不滚。"""
    client, world, _p, sleeps, _c = env
    world.capture = lambda url, paths: page_hits(posts_page(0, 18, True), posts_page(18, 18, True), posts_page(36, 18, True))
    videos, end = client.list_videos(SEC, 40)
    assert len(videos) == 40 and end is False and world.actions == []
    url, paths, wait, settle = calls["capture"][0]
    assert D.POSTS in paths and settle == D.POSTS_SETTLE and wait == D.POSTS_WAIT


def test_wheel_is_a_real_scroll_with_pauses_between_steps(env, calls):
    client, world, _p, sleeps, _c = env
    world.capture = lambda url, paths: page_hits(posts_page(0, 18, True))
    world.pages = [posts_page(18, 18, True), posts_page(36, 18, True), posts_page(54, 5, False)]
    world.cursor = 0
    videos, end = client.list_videos(SEC, 500)
    assert len(videos) == 18 + 18 + 18 + 5 and end is True and world.actions == ["wheel"] * 3
    assert [(c[0], c[1], c[2], c[4], c[5]) for c in calls["wheel"]] == \
        [(700, 450, 900, D.WHEEL_WAIT, D.POSTS_SETTLE)] * 3
    assert len(sleeps) >= 3 and all(D.WHEEL_GAP[0] <= s <= D.WHEEL_GAP[1] + 3 for s in sleeps[:3])   # 每次滚之前停一会儿


def test_a_page_that_was_already_in_flight_is_skipped_not_an_error_and_end_is_not_claimed(env):
    """late 的那页读不到正文：不报「不是 JSON」，别的页照用；这次不当成翻到底（下一轮再读）。"""
    client, world, _p, _s, _c = env
    world.capture = lambda url, paths: page_hits(posts_page(0, 18, True), posts_page(18, 18, True),
                                                 posts_page(36, 4, False), late={1})
    world.pages = []
    videos, end = client.list_videos(SEC, 500)
    assert len(videos) == 18 + 4 and end is False


def test_only_late_responses_is_an_error_with_diagnostics(env):
    client, world, _p, _s, _c = env
    world.capture = lambda url, paths: page_hits(posts_page(0, 18, True), late={0})
    with pytest.raises(ChannelsError) as e:
        client.list_videos(SEC, 10)
    assert "录制开始前就在途" in str(e.value) and e.value.code is None


def test_two_quiet_wheels_stop_and_do_not_claim_the_end(env):
    """滚了两次页面都没再加载（却还说有更多）：停下，已读到的照用，不当成翻到底。"""
    client, world, _p, _s, _c = env
    world.capture = lambda url, paths: page_hits(posts_page(0, 18, True))
    world.pages = []
    videos, end = client.list_videos(SEC, 500)
    assert len(videos) == 18 and end is False and world.actions == ["wheel", "wheel"]


def test_duplicate_videos_across_pages_are_counted_once(env):
    client, world, _p, _s, _c = env
    world.capture = lambda url, paths: page_hits(posts_page(0, 18, True), posts_page(10, 18, False))
    videos, end = client.list_videos(SEC, 500)
    assert len(videos) == 28 and end is True


def test_wheel_count_is_capped(env, monkeypatch):
    client, world, _p, _s, _c = env
    monkeypatch.setattr(D, "MAX_WHEELS", 3)
    world.capture = lambda url, paths: page_hits(posts_page(0, 18, True))
    world.pages = [posts_page(18 * (i + 1), 18, True) for i in range(10)]
    videos, end = client.list_videos(SEC, 10_000)
    assert world.actions == ["wheel"] * 3 and end is False and len(videos) == 18 * 4


def test_response_count_is_capped(env, monkeypatch):
    client, world, _p, _s, _c = env
    monkeypatch.setattr(D, "MAX_POST_RESPONSES", 3)
    world.capture = lambda url, paths: page_hits(*[posts_page(18 * i, 18, True) for i in range(3)])
    videos, end = client.list_videos(SEC, 10_000)
    assert world.actions == [] and end is False and len(videos) == 54
