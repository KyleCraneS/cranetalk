"""快手评论博主客户端（sph_reply/platforms/kuaishou_blogger.py， 只读＋记结构）：假浏览器，不联网。

读路径只准用 capture／wheel_capture 和只读的 evaluate（看验证、记评论框结构）：fetch、click、insert_text 一调就报错。
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from sph_reply.browser.pool import BrowserBusy
from sph_reply.client import AuthExpired, BrowserBusyError, ChannelsError, RiskControl
from sph_reply.platforms import kuaishou_blogger as KB
from sph_reply.platforms.douyin import NOT_SENT
from sph_reply.platforms.human_check import CaptchaError
from sph_reply.platforms.kuaishou import KuaishouClient

STATE = {"cookies": [{"name": "kuaishou.server.web_st", "value": "s3cret", "domain": ".kuaishou.com", "path": "/"}],
         "profile": "acct-kuaishou-test", "uid": "8992485959", "nickname": "我的号"}
PID = "3xblogger01"


def photo(pid, ts=1795400000000, comments=3, likes="1.2万"):
    return {"id": pid, "caption": f"文案{pid}", "timestamp": ts, "commentCount": comments, "realLikeCount": likes}


def profile_feed(ids, pcursor="1.7e12", author=PID):
    """/rest/v/profile/feed 的响应（主页不再走 GraphQL）。"""
    return {"result": 1, "pcursor": pcursor,
            "feeds": [{"type": 1, "author": {"id": author, "name": "博主甲"}, "photo": photo(i)} for i in ids]}


def profile_info(name="博主甲"):
    """/rest/v/profile/get 的响应。"""
    return {"result": 1, "userProfile": {"profile": {"user_name": name, "user_id": PID}, "ownerCount": {"fan": 3}}}


def rest(body, path=None, user=PID, page="profile"):
    """页面自己发的 /rest/v/profile/* 响应；作品列表的请求体带 user_id、pcursor、page。"""
    path = path or (KB.PROFILE_GET if isinstance(body, dict) and "userProfile" in body else KB.PROFILE_FEED)
    return {"url": "https://www.kuaishou.com" + path + "?__NS_hxfalcon=x&caver=2", "status": 200,
            "text": body if isinstance(body, str) else json.dumps(body, ensure_ascii=False),
            "post": json.dumps({"user_id": user, "pcursor": "", "page": page})}


def hit(body, op="", path="/graphql"):
    return {"url": "https://www.kuaishou.com" + path, "status": 200,
            "text": body if isinstance(body, str) else json.dumps(body, ensure_ascii=False),
            "post": json.dumps({"operationName": op, "variables": {}})}


class World:
    def __init__(self):
        self.first = []
        self.wheels = []                 # 每次 wheel_capture 依次返回的批
        self.captured, self.wheeled, self.evals = [], [], []
        self.captcha = False
        self.init_state = None           # 网页内嵌的 INIT_STATE
        self.apis = ["/rest/v/profile/get", "/rest/v/profile/feed"]
        self.lands_on = ""
        self.location = ""
        self.probe = {"inputs": ["textarea.comment-input「说点什么」"], "buttons": ["button.send-btn「发送」"], "login": False}


class FakePage:
    def __init__(self, world):
        self.world = world

    def fetch(self, *a, **k):
        raise AssertionError("不准 fetch")

    def click(self, *a, **k):
        raise AssertionError("这一步不准点任何东西")

    def click_capture(self, *a, **k):
        raise AssertionError("这一步不准点任何东西")

    def insert_text(self, *a, **k):
        raise AssertionError("这一步不准输入")

    def capture(self, url, paths, wait_seconds=15, settle=0.0):
        w = self.world
        w.captured.append((url, list(paths), settle))
        w.location = w.lands_on or url
        return [r for r in w.first if urlsplit(r["url"]).path in paths]        # 和真浏览器一样只记 paths 里的

    def wheel_capture(self, x, y, delta_y, paths, wait_seconds=10, settle=0.0):
        self.world.wheeled.append((x, y, delta_y, list(paths)))
        got = self.world.wheels.pop(0) if self.world.wheels else []
        return [r for r in got if urlsplit(r["url"]).path in paths]

    def evaluate(self, expr, await_promise=False):
        self.world.evals.append(expr)
        if expr == KB.CAPTCHA_JS:
            return self.world.captcha
        if expr == KB.SEND_PROBE_JS:
            return self.world.probe
        if expr == KB.INIT_STATE_JS:
            return self.world.init_state
        if expr == KB.APIS_JS:
            return self.world.apis
        if expr == "location.href":
            return self.world.location
        raise AssertionError("只准只读地看验证、记评论框结构")

    def url(self):
        return self.world.location

    def cookies(self):
        return []


class FakePool:
    profile_root = Path("C:/nonexistent-profiles")

    def __init__(self, world):
        self.world = world
        self.busy = False
        self.keys = []

    @contextmanager
    def page(self, key, profile, cookies=None):
        self.keys.append(key)
        if self.busy:
            raise BrowserBusy("忙")
        yield FakePage(self.world)

    def close(self, key):
        pass


class Rig:
    def __init__(self):
        self.world = World()
        self.pool = FakePool(self.world)
        self.sleeps = []
        self.now = [0.0]
        rand = lambda a, b: float(a)  # noqa: E731
        inner = KuaishouClient(self.pool, sleep=self.sleeps.append, clock=lambda: self.now[0], rand=rand)
        inner.import_session(dict(STATE))
        self.client = KB.KuaishouBloggerClient(inner, sleep=self.sleeps.append, clock=lambda: self.now[0], rand=rand)


@pytest.fixture
def rig():
    return Rig()


# ---------------------------------------------------------------- 解析

@pytest.mark.parametrize("raw,want", [(12, 12), ("34", 34), ("1.2万", 12000), ("3.5w", 35000), ("10万+", 100000),
                                      (None, 0), (True, 0), ("abc", 0), (-3, 0)])
def test_count_of(raw, want):
    assert KB.count_of(raw) == want


def test_map_photo_fields():
    assert KB.map_photo(photo("3xabc", ts=1795400000123, comments="5", likes=7)) == {
        "object_id": "3xabc", "nonce_id": "", "description": "文案3xabc", "published_at": 1795400000,
        "comment_count": 5, "like_count": 7}


@pytest.mark.parametrize("pid", ["", "a", "带中文", "x" * 80, "a/b"])
def test_map_photo_bad_id_is_none(pid):
    assert KB.map_photo(photo(pid)) is None


# ---------------------------------------------------------------- list_videos

def test_list_videos_reads_profile_feed_and_name(rig):
    rig.world.first = [rest(profile_info()), rest(profile_feed(["3xa1", "3xa2"], "no_more"))]
    got = []
    rig.client.on_nickname = lambda pid, name: got.append((pid, name))
    videos, end = rig.client.list_videos(PID, 15)
    assert [v["object_id"] for v in videos] == ["3xa1", "3xa2"] and end is True
    assert videos[0]["like_count"] == 12000 and videos[0]["published_at"] == 1795400000
    assert rig.client.nicknames == {PID: "博主甲"} and got == [(PID, "博主甲")]
    assert rig.world.captured[0][0] == KB.PROFILE_URL + PID and rig.world.captured[0][1] == KB.PROFILE_PATHS
    assert rig.pool.keys == ["kuaishou:acct-kuaishou-test"]                  # 和老功能同一个浏览器 key


def test_list_videos_scrolls_for_more_until_no_more(rig):
    rig.world.first = [rest(profile_feed(["3xa1", "3xa2"]))]
    rig.world.wheels = [[rest(profile_feed(["3xa2", "3xa3"]))], [rest(profile_feed(["3xa4"], "no_more"))]]
    videos, end = rig.client.list_videos(PID, 10)
    assert [v["object_id"] for v in videos] == ["3xa1", "3xa2", "3xa3", "3xa4"] and end is True
    assert len(rig.world.wheeled) == 2 and rig.sleeps.count(KB.WHEEL_GAP[0]) == 2
    assert all(w[3] == [KB.PROFILE_FEED] for w in rig.world.wheeled)        # 滚动只等作品列表


def test_list_videos_stops_when_enough_or_nothing_new(rig):
    rig.world.first = [rest(profile_feed(["3xa1", "3xa2", "3xa3"]))]
    videos, end = rig.client.list_videos(PID, 2)
    assert [v["object_id"] for v in videos] == ["3xa1", "3xa2"] and end is False and rig.world.wheeled == []
    r2 = Rig()
    r2.world.first = [rest(profile_feed(["3xa1"]))]
    r2.world.wheels = [[rest(profile_feed(["3xa1"]))]]                         # 滚了没有新作品
    videos, end = r2.client.list_videos(PID, 10)
    assert len(videos) == 1 and end is False and len(r2.world.wheeled) == 1


def test_list_videos_caps_scroll_pages(rig):
    rig.world.first = [rest(profile_feed(["3x0"]))]
    rig.world.wheels = [[rest(profile_feed([f"3x{i}"]))] for i in range(1, 20)]
    videos, _ = rig.client.list_videos(PID, 100)
    assert len(videos) == KB.MAX_SCAN_PAGES and len(rig.world.wheeled) == KB.MAX_SCAN_PAGES - 1


def test_list_videos_nothing_parsed_raises_with_diagnosis(rig):
    rig.world.first = [rest({"result": 1, "somethingNew": []}), rest("not json", KB.PROFILE_GET)]
    rig.world.init_state = {"tusjoh.0sftu0x": {"result": 1}, "tusjoh.0sftu0y": {}}
    with pytest.raises(ChannelsError) as e:
        rig.client.list_videos(PID, 15)
    text = str(e.value)
    assert text.startswith(KB.NO_VIDEOS_TEXT + "（页面 www.kuaishou.com/profile/" + PID + "；页面调过 profile/get、profile/feed；")
    assert "profile/feed→result,somethingNew" in text and "INIT_STATE 2 项" in text and "tusjoh" not in text
    assert type(e.value) is ChannelsError and e.value.code is None and len(text) <= KB.DIAG_MAX


def test_list_videos_login_page_is_auth_expired(rig):
    rig.world.first = [rest(profile_feed(["3xa1"]))]
    rig.world.lands_on = "https://passport.kuaishou.com/pc/account/login"
    with pytest.raises(AuthExpired):
        rig.client.list_videos(PID, 15)


def test_list_videos_captcha_stops(rig):
    rig.world.first = [rest(profile_feed(["3xa1"]))]
    rig.world.captcha = True
    with pytest.raises(CaptchaError):
        rig.client.list_videos(PID, 15)
    assert rig.world.wheeled == []


def test_verify_page_is_captcha_on_every_path(rig):
    """快手的验证页（kuaishou.py 报 RiskControl）在评论博主里一律当验证码：读名字、读素材也要让执行者停下。"""
    rig.world.first = [rest(profile_feed(["3xa1"]))]
    rig.world.lands_on = "https://www.kuaishou.com/captcha/verify"
    for call in (lambda: rig.client.list_videos(PID, 15), lambda: rig.client.read_nickname(PID),
                 lambda: rig.client.collect_material("3xv"), lambda: rig.client.send_comment("3xv", "x")):
        with pytest.raises(CaptchaError) as e:
            call()
        assert isinstance(e.value.__cause__, RiskControl)


def test_busy_browser_is_busy_error(rig):
    rig.pool.busy = True
    with pytest.raises(BrowserBusyError):
        rig.client.list_videos(PID, 15)


def test_profile_ignores_graphql_and_other_paths(rig):
    """主页只听 /rest/v/profile/*：GraphQL、别的接口的响应不收（作品页才听 GraphQL）。"""
    rig.world.first = [rest(profile_feed(["3xa1"]), path="/rest/other"),
                       hit({"data": {"visionProfilePhotoList": profile_feed(["3xa2"])}})]
    with pytest.raises(ChannelsError):
        rig.client.list_videos(PID, 15)


def test_feed_for_other_user_or_other_tab_not_trusted(rig):
    """别人的作品列表（请求体 user_id 不是博主）、喜欢／收藏标签页（page 不是 profile）里的作品不收。"""
    rig.world.first = [rest(profile_feed(["3xo1"], author="5501"), user="3xsomeone"),
                       rest(profile_feed(["3xo2"], author="5501"), page="like")]
    with pytest.raises(ChannelsError):
        rig.client.list_videos(PID, 15)


def test_own_feed_trusted_when_author_ids_use_other_format(rig):
    """博主自己的作品列表里作者编号格式和主页网址不一样（一条都对不上）：照样全收，不然一条都读不到。"""
    rig.world.first = [rest(profile_feed(["3xa1", "3xa2"], author="1234567"))]
    rig.world.wheels = [[rest(profile_feed(["3xa3"], "no_more", author="1234567"))]]
    videos, end = rig.client.list_videos(PID, 10)
    assert [v["object_id"] for v in videos] == ["3xa1", "3xa2", "3xa3"] and end is True


def test_init_state_gives_name_and_photos(rig):
    """页面没调接口（服务器已经把数据写进网页）：从 INIT_STATE 读名字；里面作者是博主的作品也收。"""
    rig.world.first = []
    rig.world.init_state = {
        "tusjoh.0sftu0w0qspgjmf0vtfs": {"result": 1, "userProfile": {"profile": {"user_name": "林某", "user_id": PID}}},
        "tusjoh.0sftu0w0qspgjmf0gffe": {"result": 1, "pcursor": "no_more",
                                        "feeds": [{"author": {"id": PID}, "photo": photo("3xi1")},
                                                  {"author": {"id": "3xother"}, "photo": photo("3xi2")}]}}
    assert rig.client.read_nickname(PID) == "林某"
    videos, _ = rig.client.list_videos(PID, 15)
    assert [v["object_id"] for v in videos] == ["3xi1"]


# ---------------------------------------------------------------- read_nickname

def test_read_nickname(rig):
    rig.world.first = [rest(profile_info("博主乙"))]
    assert rig.client.read_nickname(PID) == "博主乙"


def test_read_nickname_falls_back_to_author(rig):
    rig.world.first = [rest(profile_feed(["3xa1"]))]
    assert rig.client.read_nickname(PID) == "博主甲"


def test_read_nickname_missing_raises(rig):
    rig.world.first = [hit({"data": {"x": {}}}, "x")]
    with pytest.raises(ChannelsError) as e:
        rig.client.read_nickname(PID)
    assert str(e.value).startswith(KB.NO_NAME_TEXT)


# ---------------------------------------------------------------- collect_material

def comments_body():
    return {"data": {"visionCommentList": {"commentCount": 3, "pcursor": "no_more", "rootComments": [
        {"commentId": "c1", "authorName": "甲", "content": "第一条", "likedCount": "1.5万",
         "subComments": [{"commentId": "s1", "content": "楼中楼不要"}]},
        {"commentId": "c2", "authorName": "乙", "content": "  ", "likedCount": 3},
        {"commentId": "c3", "authorName": "丙", "content": "第三条", "likedCount": 2}]}}}


def test_collect_material_hot_comments_only_root_text(rig):
    rig.world.first = [hit({"data": {"visionVideoDetail": {"photo": photo("3xv")}}}), hit(comments_body(), "commentListQuery")]
    got = rig.client.collect_material("3xv", True, "D:/tmp")
    assert got["comments"] == [{"content": "第一条", "like_count": 15000}, {"content": "第三条", "like_count": 2}]
    assert got["frames"] == [] and got["audio"] == b"" and got["used"] == ["comments"] and got["kind"] == "video"
    assert rig.world.captured[0][0] == "https://www.kuaishou.com/short-video/3xv"
    assert "甲" not in json.dumps(got["comments"], ensure_ascii=False)        # 不留昵称


def test_collect_material_caps_hot(rig):
    rows = [{"commentId": f"c{i}", "content": f"评论{i}", "likedCount": i} for i in range(30)]
    rig.world.first = [hit({"data": {"visionCommentList": {"rootComments": rows}}})]
    assert len(rig.client.collect_material("3xv")["comments"]) == KB.HOT_TARGET


def test_collect_material_no_comments_raises(rig):
    rig.world.first = [hit({"data": {"visionVideoDetail": {"photo": photo("3xv")}}}, "visionVideoDetail")]
    with pytest.raises(ChannelsError) as e:
        rig.client.collect_material("3xv")
    assert str(e.value).startswith(KB.NO_COMMENTS_TEXT) and "visionVideoDetail" in str(e.value)


# ---------------------------------------------------------------- send_comment 开关关着时（打开，真发见 test_kuaishou_send.py）

def test_send_is_off_and_records_comment_box_structure(rig, monkeypatch):
    monkeypatch.setattr(KB, "SEND_CONFIRMED", False)
    rig.world.first = [hit(comments_body())]
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment("3xv", "写得真好")
    assert type(e.value) is ChannelsError and e.value.code == NOT_SENT
    text = str(e.value)
    assert text.startswith(KB.SEND_OFF_TEXT) and "textarea.comment-input「说点什么」" in text
    assert "button.send-btn「发送」" in text and "没看到「登录」按钮" in text
    assert KB.SEND_PROBE_JS in rig.world.evals                                 # 只读地看过；假页面的点击、输入一调就报错
    assert "写得真好" not in text and len(text) <= KB.DIAG_MAX
    assert text.index("没看到「登录」按钮") < text.index("输入框")                # 登录标记放最前面，不被截掉


def test_send_probe_reports_login_button_and_unreadable(rig, monkeypatch):
    monkeypatch.setattr(KB, "SEND_CONFIRMED", False)
    rig.world.first = [hit(comments_body())]
    rig.world.probe = {"inputs": [], "buttons": [], "login": True}
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment("3xv", "写得真好")
    assert "输入框：无" in str(e.value) and "页面上有「登录」按钮" in str(e.value)
    rig.world.probe = None
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment("3xv", "写得真好")
    assert "评论框结构没读出来" in str(e.value)


def test_send_without_id_not_sent_without_opening(rig):
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment("", "x")
    assert e.value.code == NOT_SENT and rig.world.captured == []


def test_send_login_page_is_auth_expired(rig):
    rig.world.lands_on = "https://passport.kuaishou.com/pc/account/login"
    with pytest.raises(AuthExpired):
        rig.client.send_comment("3xv", "x")


def test_send_switch_is_on():
    assert KB.SEND_CONFIRMED is True                    # 第一条真发由使用者在场时打开「自动评论」来控制


def test_diagnose_has_no_content():
    text = KB.diagnose([("visionProfile", {"data": {"visionProfile": {"user_name": "秘密昵称"}}})], "https://www.kuaishou.com/profile/x?a=secret")
    assert "秘密昵称" not in text and "secret" not in text
    assert text.startswith("页面 www.kuaishou.com/profile/x；接口 1 个：visionProfile")
    with_apis = KB.diagnose([], "https://www.kuaishou.com/profile/x", apis=["/rest/v/profile/feed", 7])
    assert with_apis == "页面 www.kuaishou.com/profile/x；页面调过 profile/feed；接口 0 个：无"


def test_send_switch_off_never_types(rig, monkeypatch):
    """开关关着：只记结构，不点、不输入（假页面的点击、输入一调就报错）。"""
    monkeypatch.setattr(KB, "SEND_CONFIRMED", False)
    rig.world.first = [hit(comments_body())]
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment("3xv", "x")
    assert e.value.code == NOT_SENT and str(e.value).startswith(KB.SEND_OFF_TEXT)


def test_send_captcha_and_busy_are_not_sent(rig):
    rig.world.first = [hit(comments_body())]
    rig.world.captcha = True
    with pytest.raises(CaptchaError):
        rig.client.send_comment("3xv", "x")
    rig.world.captcha = False
    rig.pool.busy = True
    with pytest.raises(BrowserBusyError) as e:
        rig.client.send_comment("3xv", "x")
    assert e.value.code == NOT_SENT


def test_other_authors_photos_are_not_taken(rig):
    """主页上推荐、喜欢的作品（author 不是这个博主）不能收进来，否则会去别人的作品下评论。"""
    feed = profile_feed(["3xa1"])
    feed["feeds"].append({"author": {"id": "3xsomeoneelse", "name": "别人"}, "photo": photo("3xb9")})
    rig.world.first = [rest(feed), rest({"result": 1, "recoFeeds": {"feeds": [{"author": {"id": "3xother"}, "photo": photo("3xc1")}]}}, KB.PROFILE_GET)]
    videos, _ = rig.client.list_videos(PID, 15)
    assert [v["object_id"] for v in videos] == ["3xa1"]


def test_end_only_from_photo_list_cursor(rig):
    rig.world.first = [rest(profile_feed(["3xa1"])), rest({"result": 1, "other": {"pcursor": "no_more"}}, KB.PROFILE_GET)]
    _, end = rig.client.list_videos(PID, 1)
    assert end is False


def test_empty_profile_is_end_not_error(rig):
    rig.world.first = [rest(profile_info()), rest(profile_feed([], "no_more"))]
    assert rig.client.list_videos(PID, 15) == ([], True)


def test_name_must_belong_to_blogger(rig):
    rig.world.first = [rest({"result": 1, "me": {"user_name": "当前登录的号", "user_id": "3xme"}}, KB.PROFILE_GET), rest(profile_info("博主丙"))]
    assert rig.client.read_nickname(PID) == "博主丙"
