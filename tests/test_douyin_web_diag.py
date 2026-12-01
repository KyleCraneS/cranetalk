"""抖音网页版客户端：「抖音返回的不是 JSON」的诊断、博主资料、读名字。假浏览器页面，不连网。"""
from __future__ import annotations

import pytest

from sph_reply.client import ChannelsError
from sph_reply.platforms import douyin_web as D
from test_douyin_web import HOST, ME, env, posts_page, resp  # noqa: F401  （env 是 fixture）

SEC = "MS4wLjABAAAAtest"


def profile_resp(user=None, status_code=0, sec=SEC, nickname="某博主"):
    user = {"sec_uid": sec, "nickname": nickname, "aweme_count": 3} if user is None else user
    return resp(D.PROFILE, {"status_code": status_code, "user": user})


def test_diag_lists_status_length_and_kind_without_content():
    rows = [{"url": HOST + D.POSTS + "?x=1", "status": 200, "text": ""},
            {"url": HOST + D.POSTS, "status": 200, "text": "<html>secret</html>"},
            {"url": HOST + D.PROFILE, "status": 200, "text": "{}"}]
    text = D.diag(rows, D.POSTS)
    assert "HTTP 200、正文 0 字符、开头空" in text and "正文 19 字符、开头<" in text
    assert "secret" not in text and D.diag(rows, D.DETAIL) == "没有收到"


def test_parse_skips_unreadable_when_a_readable_one_exists():
    """页面同一个请求发了几次，没收完／被取消的那次正文是空的：有读得出来的就用它，不报错。"""
    rows = [resp(D.POSTS, ""), resp(D.POSTS, posts_page(0, 3, False)), resp(D.POSTS, "")]
    assert len(D._parse(rows, D.POSTS)) == 1


def test_parse_all_unreadable_raises_with_diagnostics():
    with pytest.raises(ChannelsError) as e:
        D._parse([resp(D.POSTS, "")], D.POSTS)
    assert "不是 JSON" in str(e.value) and "正文 0 字符" in str(e.value) and e.value.code is None


def test_list_videos_unreadable_error_also_reports_the_profile_response(env):
    client, world, _p, _s, _c = env
    world.capture = lambda url, paths: [resp(D.POSTS, ""), profile_resp()]
    with pytest.raises(ChannelsError) as e:
        client.list_videos(SEC, 10)
    assert "用户资料响应：HTTP 200、正文" in str(e.value)


def test_list_videos_invalid_profile_says_check_the_url(env):
    """用户资料返回错误码、用户是空的（博主网址不对、已注销）：不再说「页面改版」，直接说核对网址。"""
    client, world, _p, _s, _c = env
    world.capture = lambda url, paths: [resp(D.PROFILE, {"status_code": 2, "user": {}})]
    with pytest.raises(ChannelsError) as e:
        client.list_videos(SEC, 10)
    assert "抖音返回错误 2" in str(e.value) or "核对博主主页网址" in str(e.value)


def test_list_videos_empty_user_without_error_code_says_check_the_url(env):
    client, world, _p, _s, _c = env
    world.capture = lambda url, paths: [resp(D.PROFILE, {"status_code": 0, "user": {}})]
    with pytest.raises(ChannelsError) as e:
        client.list_videos(SEC, 10)
    assert "核对博主主页网址" in str(e.value)


def test_list_videos_remembers_the_nickname_when_sec_uid_matches(env):
    client, world, _p, _s, _c = env
    base = world.capture
    world.capture = lambda url, paths: [profile_resp(), *base(url, paths)]
    client.list_videos(SEC, 5)
    assert client.nicknames == {SEC: "某博主"}


def test_list_videos_does_not_remember_a_nickname_for_another_sec_uid(env):
    client, world, _p, _s, _c = env
    base = world.capture
    world.capture = lambda url, paths: [profile_resp(sec="MS4wOTHER"), *base(url, paths)]
    client.list_videos(SEC, 5)
    assert client.nicknames == {}


def test_read_nickname_cleans_spaces_and_uses_the_shared_browser_key(env):
    client, world, pool, _s, _c = env
    world.capture = lambda url, paths: [profile_resp(nickname="  好  博主 ")]
    assert client.read_nickname(SEC) == "好 博主"
    assert pool.keys[-1][0] == f"douyin:{ME}"


@pytest.mark.parametrize("name", ["none", "other_sec", "empty_name", "error"])
def test_read_nickname_failures(env, name):
    client, world, _p, _s, _c = env
    rows = {"none": [], "other_sec": [profile_resp(sec="MS4wOTHER")], "empty_name": [profile_resp(nickname="")],
            "error": [profile_resp(user={}, status_code=2)]}[name]
    world.capture = lambda url, paths: rows
    with pytest.raises(ChannelsError) as e:
        client.read_nickname(SEC)
    assert e.value.code is None


def test_list_videos_keeps_first_page_when_scrolled_page_body_is_empty(env):
    """第一页作品读到了，滚动取下一页时抖音回了 HTTP 200、空正文。不能把已读到的整页丢掉报错：
    读到哪算哪，也不当成翻到底。"""
    client, world, _p, _s, _c = env
    world.wheel_capture = lambda paths: [resp(D.POSTS, "")]
    videos, end = client.list_videos(SEC, 100)
    assert len(videos) == 18 and end is False


def test_list_videos_reports_the_nickname_as_soon_as_the_profile_is_read(env):
    """看主页一读到用户资料就通知执行者写名字，不等翻页读完作品。"""
    client, world, _p, _s, _c = env
    base = world.capture
    world.capture = lambda url, paths: [profile_resp(), *base(url, paths)]
    told = []
    client.on_nickname = lambda sec, name: told.append((sec, name))
    client.list_videos(SEC, 5)
    assert told == [(SEC, "某博主")]
