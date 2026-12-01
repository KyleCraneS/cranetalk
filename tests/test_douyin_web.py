"""抖音网页版客户端（sph_reply/platforms/douyin_web.py）的读：作品列表、视频页。全部用假的浏览器页面，绝不打开真网站。"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from sph_reply.browser.cdp import CdpError
from sph_reply.browser.pool import BrowserBusy
from sph_reply.client import AuthExpired, BrowserBusyError, ChannelsError
from sph_reply.platforms import douyin_web as D
from sph_reply.platforms.douyin_web import CaptchaError, DouyinWebClient, map_hot, map_video

ME = "7000000000000000001"
STATE = {"cookies": [{"name": "sessionid", "value": "s3cret", "domain": ".douyin.com", "path": "/"}],
         "profile": "acct-douyin-test", "uid": ME, "nickname": "我的号"}
HOST = "https://www.douyin.com"


def resp(path, body):
    return {"url": HOST + path + "?device_platform=webapp&a_bogus=x", "status": 200,
            "text": body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)}


def aweme(i, **extra):
    return {"aweme_id": f"75{i:05d}", "desc": f"作品{i}", "create_time": 1_800_000_000 - i,
            "statistics": {"comment_count": 10 + i, "digg_count": 100 + i}, **extra}


def posts_page(start, n, more):
    return {"status_code": 0, "has_more": 1 if more else 0, "aweme_list": [aweme(i) for i in range(start, start + n)]}


def comment(i, uid="u1", text=None, likes=0):
    return {"cid": f"c{i}", "text": text or f"评论{i}", "digg_count": likes, "create_time": 1_800_000_000,
            "user": {"uid": uid, "sec_uid": f"sec{uid}", "nickname": f"昵称{i}"}}


class World:
    def __init__(self):
        self.pages = [posts_page(0, 18, True), posts_page(18, 18, True), posts_page(36, 4, False)]
        self.cursor = 0
        self.comments = {"status_code": 0, "total": 106, "has_more": 1, "cursor": 5,
                         "comments": [comment(i, likes=50 - i) for i in range(5)]}
        self.detail = {"status_code": 0, "aweme_detail": {"desc": "视频文案", "statistics": {"comment_count": 99}}}
        self.opened, self.actions = [], []
        self.location = HOST + "/"
        self.captcha = {"url_hit": False, "el_hit": False, "text_hit": False}
        self.jar = [{"name": "sessionid", "value": "v", "domain": ".douyin.com", "path": "/"}]
        self.no_posts = False
        self.no_comments = False
        self.posts_status = 0
        self.list_point = {"x": 700, "y": 400}
        self.comment_pages = []                          # 评论列表上滚一次得到的下一页评论

    def capture(self, url, paths):
        self.opened.append(url)
        self.location = url
        if "/user/" in url and not self.no_posts:
            self.cursor = 1
            page = {**self.pages[0], "status_code": self.posts_status}
            return [resp(D.POSTS, page)]
        if "/video/" in url:
            out = []
            if not self.no_comments:
                out.append(resp(D.COMMENTS, self.comments))
            out.append(resp(D.DETAIL, self.detail))
            return out
        return []

    def wheel_capture(self, paths):
        self.actions.append("wheel")
        if paths == [D.COMMENTS]:                      # 评论列表上滚：页面自己再取下一页评论
            return [resp(D.COMMENTS, self.comment_pages.pop(0))] if self.comment_pages else []
        if self.cursor >= len(self.pages):
            return []
        page = self.pages[self.cursor]
        self.cursor += 1
        return [resp(D.POSTS, page)]

    def evaluate(self, expr):
        if "comment-list" in expr:                       # 素材任务：评论列表的中心点（真实滚轮滚在上面）
            if isinstance(self.list_point, Exception):
                raise self.list_point
            return self.list_point
        assert "url_hit" in expr, "读路径只会求值验证码检查和评论列表位置"
        return dict(self.captcha)


class FakePage:
    """没有 fetch、没有 click：只有打开、滚、读。"""

    def __init__(self, world):
        self.world = world

    def capture(self, url, paths, wait_seconds=15, settle=0.0):
        return self.world.capture(url, paths)

    def wheel_capture(self, x, y, delta_y, paths, wait_seconds=10, settle=0.0):
        return self.world.wheel_capture(paths)

    def evaluate(self, expr, await_promise=False):
        return self.world.evaluate(expr)

    def cookies(self):
        return list(self.world.jar)

    def url(self):
        return self.world.location


class FakePool:
    def __init__(self, world):
        self.world, self.profile_root = world, Path("C:/nonexistent-profiles")
        self.keys, self.closed, self.busy, self.error = [], [], False, None

    def close(self, key):
        self.closed.append(key)

    @contextmanager
    def page(self, key, profile, cookies=None):
        if self.busy:
            raise BrowserBusy("忙")
        if self.error:
            raise self.error
        self.keys.append((key, Path(profile).name))
        yield FakePage(self.world)


@pytest.fixture
def env():
    world = World()
    pool = FakePool(world)
    sleeps = []
    clock = {"t": 0.0}
    client = DouyinWebClient(pool, sleep=lambda s: sleeps.append(s), clock=lambda: clock["t"],
                             rand=lambda a, b: 5.0)
    client.import_session(STATE)
    return client, world, pool, sleeps, clock


def test_map_video_fields():
    v = map_video(aweme(3))
    assert v == {"object_id": "7500003", "nonce_id": "", "description": "作品3", "published_at": 1_799_999_997,
                 "comment_count": 13, "like_count": 103}
    assert map_video({"aweme_id": 5, "statistics": "坏的", "create_time": "x"})["comment_count"] == 0


def test_map_hot_drops_username_and_nickname():
    hot = map_hot(comment(1, uid="u9", text="好看", likes=7))
    assert hot == {"content": "好看", "like_count": 7}


def test_list_videos_reads_first_page_via_capture_only(env):
    client, world, pool, _s, _c = env
    videos, end = client.list_videos("MS4wLjABAAAAx", 10)
    assert len(videos) == 10 and end is False
    assert world.opened == ["https://www.douyin.com/user/MS4wLjABAAAAx"]
    assert world.actions == []                                     # 够了就不滚
    assert pool.keys == [(f"douyin:{ME}", "acct-douyin-test")]    # 有 uid：和 douyin.py 同一个 key


def test_list_videos_scrolls_for_next_page_until_max(env):
    client, world, _p, _s, _c = env
    videos, end = client.list_videos("sec", 30)
    assert len(videos) == 30 and world.actions == ["wheel"] and end is False


def test_list_videos_reached_end_when_has_more_zero(env):
    client, world, _p, _s, _c = env
    videos, end = client.list_videos("sec", 100)
    assert len(videos) == 40 and end is True and world.actions == ["wheel", "wheel"]


def test_list_videos_stalled_scroll_is_not_end(env):
    client, world, _p, _s, _c = env
    world.pages = world.pages[:1]
    videos, end = client.list_videos("sec", 100)
    assert len(videos) == 18 and end is False


def test_list_videos_no_response_is_channels_error_without_code(env):
    client, world, _p, _s, _c = env
    world.no_posts = True
    with pytest.raises(ChannelsError) as e:
        client.list_videos("sec", 10)
    assert e.value.code is None


def test_list_videos_status_code_error(env):
    client, world, _p, _s, _c = env
    world.posts_status = 8
    with pytest.raises(ChannelsError):
        client.list_videos("sec", 10)


def test_read_video_returns_hot_and_flags(env):
    client, world, _p, _s, _c = env
    got = client.read_video("7500001")
    assert got["description"] == "视频文案" and got["comment_count"] == 106
    assert [h["content"] for h in got["hot_comments"]] == [f"评论{i}" for i in range(5)]
    assert set(got["hot_comments"][0]) == {"content", "like_count"}
    assert got["mine"] is False
    assert world.opened == ["https://www.douyin.com/video/7500001"]


def test_read_video_mine_when_my_comment_in_first_page(env):
    client, world, _p, _s, _c = env
    world.comments["comments"][2] = comment(2, uid=ME)
    assert client.read_video("7500001")["mine"] is True


def test_read_video_without_comment_response(env):
    client, world, _p, _s, _c = env
    world.no_comments = True
    with pytest.raises(ChannelsError) as e:
        client.read_video("7500001")
    assert e.value.code is None


@pytest.mark.parametrize("flag", ["url_hit", "el_hit", "text_hit"])
def test_captcha_raises_captcha_error(env, flag):
    client, world, _p, _s, _c = env
    world.captcha[flag] = True
    with pytest.raises(CaptchaError):
        client.list_videos("sec", 10)


def test_login_words_do_not_trigger_captcha():
    assert "'验证码'" not in D.CAPTCHA_JS                      # 登录弹窗里的「短信验证码登录」不算验证码
    assert "offsetParent !== null" in D.CAPTCHA_JS             # 只算看得见的元素


def test_missing_session_cookie_raises_auth_expired(env):
    client, world, _p, _s, _c = env
    world.jar = []
    with pytest.raises(AuthExpired):
        client.read_video("7500001")


def test_page_gap_3_to_8_seconds(env):
    client, _w, _p, sleeps, clock = env
    client.read_video("7500001")
    assert sleeps == []                                         # 第一次打开不停
    clock["t"] = 1.0
    client.read_video("7500002")
    assert sleeps == [4.0]                                      # 随机间隔 5 秒，距上次 1 秒，补 4 秒


def test_busy_and_browser_errors_have_no_code(env):
    client, _w, pool, _s, _c = env
    pool.busy = True
    with pytest.raises(BrowserBusyError) as e:
        client.read_video("1")
    assert e.value.code is None
    pool.busy, pool.error = False, CdpError("x", "断线")
    with pytest.raises(ChannelsError) as e2:
        client.read_video("1")
    assert e2.value.code is None and not isinstance(e2.value, BrowserBusyError)


def test_no_fetch_or_signature_in_source():
    src = Path(D.__file__).read_text(encoding="utf-8")
    for bad in ("fetch(", "page.fetch", "a_bogus", "msToken", "X-Bogus", "_send_reply"):            # 页面里不 fetch、不自己签名
        assert bad not in src


@pytest.mark.parametrize("state", [STATE, {**STATE, "uid": ""}, {**STATE, "profile": ""}, {"cookies": []}])
def test_browser_key_is_the_same_as_douyin_py(state):
    """创作者中心客户端（回复自己作品的评论）和网页版客户端必须用同一个浏览器 key，两边才会互相排队、release 才关对。"""
    from sph_reply.platforms.douyin import DouyinClient
    old, new = DouyinClient(None), DouyinWebClient(None)
    old.import_session(state)
    new.import_session(state)
    assert new._browser_key() == old._browser_key()
    if state.get("uid"):
        assert new._browser_key() == f"douyin:{state['uid']}"
