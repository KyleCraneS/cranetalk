"""B站评论博主读投稿（sph_reply/platforms/bilibili_blogger.py）：假浏览器，不联网。

读路径只准用 capture / click_capture（和看极验的只读 evaluate）：假页面的 fetch 一调就报错。
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from sph_reply.browser.pool import BrowserBusy
from sph_reply.client import AuthExpired, BrowserBusyError, ChannelsError, RiskControl
from sph_reply.platforms.bilibili import BilibiliClient
from sph_reply.platforms.bilibili_blogger import (ARC_SEARCH, CAPTCHA_JS, NEXT_PAGE_JS, SPACE_VIDEO_URL,
                                                  BilibiliBloggerClient, map_vlist)
from sph_reply.platforms.human_check import CaptchaError

FIX = Path(__file__).resolve().parent / "fixtures" / "platforms"
STATE = {"cookies": [{"name": "SESSDATA", "value": "s3cret", "domain": ".bilibili.com", "path": "/"}],
         "profile": "acct-bilibili-test", "uid": "77", "nickname": "我的号"}
BLOGGER = "5555"


def sample():
    return json.loads((FIX / "bilibili-blogger-arc-search.json").read_text(encoding="utf-8"))


def row(aid):
    return {"aid": aid, "bvid": f"BV{aid}", "title": f"标题{aid}", "created": 1700000000 + aid, "comment": aid % 5, "play": 1}


def page_body(aids, count, pn=1):
    return {"code": 0, "message": "0", "data": {"list": {"vlist": [row(a) for a in aids]},
                                               "page": {"pn": pn, "ps": 30, "count": count}}}


def hit(body, status=200, path=ARC_SEARCH):
    return {"url": "https://api.bilibili.com" + path + "?pn=1", "status": status,
            "text": body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)}


class World:
    def __init__(self):
        self.first = []                 # capture 返回
        self.clicks = []                # 每次 click_capture 依次返回的值（None＝没找到按钮）
        self.captured, self.clicked, self.evals, self.gotos = [], [], [], []
        self.fetch_calls = []
        self.captcha = {"url_hit": False, "el_hit": False, "text_hit": False}
        self.location = "https://www.bilibili.com/"
        self.lands_on = ""


class FakePage:
    def __init__(self, world):
        self.world = world

    def fetch(self, *a, **k):                       # 读路径绝不该走到这里
        self.world.fetch_calls.append(a)
        raise AssertionError("读博主投稿不准 fetch")

    def capture(self, url, paths, wait_seconds=15):
        w = self.world
        w.captured.append((url, list(paths)))
        w.location = w.lands_on or url
        return list(w.first)

    def click_capture(self, element_js, paths, wait_seconds=15):
        w = self.world
        w.clicked.append((element_js, list(paths)))
        return w.clicks.pop(0) if w.clicks else None

    def evaluate(self, expr, await_promise=False):
        self.world.evals.append(expr)
        if expr != CAPTCHA_JS:
            raise AssertionError("读路径的 evaluate 只准看极验")
        return dict(self.world.captcha)

    def goto(self, url, wait_seconds=6):
        self.world.gotos.append(url)
        self.world.location = url

    def url(self):
        return self.world.location

    def cookies(self):
        return []


class FakePool:
    profile_root = Path("C:/nonexistent-profiles")

    def __init__(self, world):
        self.world = world
        self.busy = False

    @contextmanager
    def page(self, key, profile, cookies=None):
        if self.busy:
            raise BrowserBusy("忙")
        yield FakePage(self.world)

    def close(self, key):
        pass


class Rig:
    def __init__(self, tuning=None, use_tuning=True):
        self.world = World()
        self.pool = FakePool(self.world)
        self.sleeps, self.rands = [], []
        self.now = [0.0]

        def rand(a, b):
            self.rands.append((a, b))
            return float(a)

        inner = BilibiliClient(self.pool, sleep=self.sleeps.append, clock=lambda: self.now[0], rand=rand)
        inner.import_session(dict(STATE))
        self.tuning_value = tuning if tuning is not None else {}
        self.client = BilibiliBloggerClient(inner, tuning=(lambda: self.tuning_value) if use_tuning else None,
                                            sleep=self.sleeps.append, clock=lambda: self.now[0], rand=rand)


# ---------------------------------------------------------------- map_vlist

def test_map_vlist_fields():
    raw = sample()["data"]["list"]["vlist"][0]
    assert map_vlist(raw) == {"object_id": "1001", "nonce_id": "BV1aaaaaaaaa", "description": "标题甲",
                              "published_at": 1700000300, "comment_count": 3, "like_count": 0}


@pytest.mark.parametrize("raw", [{"bvid": "BV1"}, {"aid": 1}, {"aid": 0, "bvid": "BV1"}, {}, None, "x"])
def test_map_vlist_missing_ids_returns_none(raw):
    assert map_vlist(raw) is None


# ---------------------------------------------------------------- list_videos

def test_list_videos_reads_first_page_via_capture_only():
    rig = Rig()
    rig.world.first = [hit(sample())]
    videos, end = rig.client.list_videos(BLOGGER, 10)
    assert [v["object_id"] for v in videos] == ["1001", "1002", "1003"]          # 新的在前，原样保留顺序
    assert end is True
    assert rig.world.captured == [(SPACE_VIDEO_URL.format(mid=BLOGGER), [ARC_SEARCH])]
    assert rig.world.fetch_calls == [] and rig.world.clicked == []
    assert all(e == CAPTCHA_JS for e in rig.world.evals)                         # 只有看极验的只读 evaluate


def test_list_videos_clicks_next_until_max_videos():
    rig = Rig()
    rig.world.first = [hit(page_body([1, 2, 3], 9))]
    rig.world.clicks = [[hit(page_body([4, 5, 6], 9, 2))], [hit(page_body([7, 8, 9], 9, 3))]]
    videos, end = rig.client.list_videos(BLOGGER, 5)
    assert [v["object_id"] for v in videos] == ["1", "2", "3", "4", "5"]
    assert end is False                                                           # 够数停下，没翻到底
    assert len(rig.world.clicked) == 1
    assert rig.world.clicked[0] == (NEXT_PAGE_JS, [ARC_SEARCH])
    assert rig.world.fetch_calls == []


def test_list_videos_reached_end_when_count_covered():
    rig = Rig()
    rig.world.first = [hit(page_body([1, 2], 4))]
    rig.world.clicks = [[hit(page_body([3, 4], 4, 2))]]
    videos, end = rig.client.list_videos(BLOGGER, 50)
    assert [v["object_id"] for v in videos] == ["1", "2", "3", "4"]
    assert end is True and len(rig.world.clicked) == 1


def test_list_videos_stops_at_max_scan_pages():
    rig = Rig(tuning={"max_scan_pages": 2})
    rig.world.first = [hit(page_body([1, 2], 100))]
    rig.world.clicks = [[hit(page_body([3, 4], 100, 2))], [hit(page_body([5, 6], 100, 3))]]
    videos, end = rig.client.list_videos(BLOGGER, 50)
    assert [v["object_id"] for v in videos] == ["1", "2", "3", "4"]               # 只读了 2 页
    assert end is False and len(rig.world.clicked) == 1


def test_page_gap_uses_tuning_values():
    rig = Rig(tuning={"page_gap_min": 11, "page_gap_max": 22})
    rig.world.first = [hit(page_body([1, 2], 6))]
    rig.world.clicks = [[hit(page_body([3, 4], 6, 2))], [hit(page_body([5, 6], 6, 3))]]
    rig.client.list_videos(BLOGGER, 50)
    assert rig.rands.count((11, 22)) == 2                                         # 两次翻页之前各取一次
    assert rig.sleeps.count(11.0) == 2


def test_tuning_missing_keys_use_defaults():
    rig = Rig(tuning={})
    rig.world.first = [hit(page_body([1, 2, 3], 1000))]
    rig.world.clicks = [[hit(page_body([100 + i], 1000, i + 2))] for i in range(20)]
    rig.client.list_videos(BLOGGER, 500)
    assert len(rig.world.clicked) == 9                                            # 默认 max_scan_pages=10：首页 + 9 次点击
    assert rig.rands.count((3, 8)) >= 9                                           # 默认页间隔 3–8
    rig2 = Rig(use_tuning=False)                                                  # 没给回调
    rig2.world.first = [hit(sample())]
    assert rig2.client.list_videos(BLOGGER, 5)[1] is True

    def boom():
        raise RuntimeError("库挂了")

    rig3 = Rig(tuning=None)                                                       # 回调抛错
    rig3.client._tuning = boom
    rig3.world.first = [hit(sample())]
    assert rig3.client.list_videos(BLOGGER, 5)[1] is True


def test_bad_tuning_values_fall_back_to_defaults():
    rig = Rig(tuning={"max_scan_pages": "多", "page_gap_min": None, "page_gap_max": True})
    rig.world.first = [hit(page_body([1], 1000))]
    rig.world.clicks = [[hit(page_body([100 + i], 1000, i + 2))] for i in range(20)]
    rig.client.list_videos(BLOGGER, 500)
    assert len(rig.world.clicked) == 9


def test_next_button_missing_keeps_end_false_unless_covered():
    rig = Rig()
    rig.world.first = [hit(page_body([1, 2], 9))]
    rig.world.clicks = [None]                                                     # 找不到「下一页」
    videos, end = rig.client.list_videos(BLOGGER, 50)
    assert [v["object_id"] for v in videos] == ["1", "2"] and end is False


def test_duplicates_across_pages_are_dropped():
    rig = Rig()
    rig.world.first = [hit(page_body([1, 2], 3))]
    rig.world.clicks = [[hit(page_body([2, 3], 3, 2))]]
    videos, end = rig.client.list_videos(BLOGGER, 50)
    assert [v["object_id"] for v in videos] == ["1", "2", "3"] and end is True


@pytest.mark.parametrize("resp", [hit("<html>412</html>", status=412), hit({"code": -352, "message": "x"}),
                                  hit({"code": -412, "message": "x"})])
def test_http_412_raises_risk_control(resp):
    rig = Rig()
    rig.world.first = [resp]
    with pytest.raises(RiskControl):
        rig.client.list_videos(BLOGGER, 5)


def test_http_412_on_next_page_raises_risk_control():
    rig = Rig()
    rig.world.first = [hit(page_body([1, 2], 9))]
    rig.world.clicks = [[hit("<html>", status=412)]]
    with pytest.raises(RiskControl):
        rig.client.list_videos(BLOGGER, 50)


@pytest.mark.parametrize("flag", ["url_hit", "el_hit"])
def test_geetest_visible_raises_captcha_error(flag):
    rig = Rig()
    rig.world.first = []
    rig.world.captcha[flag] = True
    with pytest.raises(CaptchaError):
        rig.client.list_videos(BLOGGER, 5)
    assert isinstance(CaptchaError(), ChannelsError)


def test_login_words_do_not_trigger_captcha():
    # 判断只看「看得见的极验元素」和固定文字；登录弹窗里的字不能进列表
    for word in ("登录", "验证码", "短信", "扫码", "密码"):
        assert word not in CAPTCHA_JS
    assert "geetest" in CAPTCHA_JS
    rig = Rig()                                                                   # 页面没有极验：正常读
    rig.world.first = [hit(sample())]
    assert len(rig.client.list_videos(BLOGGER, 5)[0]) == 3


def test_passport_page_raises_auth_expired():
    rig = Rig()
    rig.world.first = [hit(sample())]
    rig.world.lands_on = "https://passport.bilibili.com/login"
    with pytest.raises(AuthExpired):
        rig.client.list_videos(BLOGGER, 5)


def test_nothing_captured_returns_empty_not_end():
    rig = Rig()
    rig.world.first = []
    assert rig.client.list_videos(BLOGGER, 5) == ([], False)
    assert rig.world.clicked == []


def test_browser_busy_is_browser_busy_error():
    rig = Rig()
    rig.pool.busy = True
    with pytest.raises(BrowserBusyError):
        rig.client.list_videos(BLOGGER, 5)


def test_session_calls_pass_through():
    rig = Rig()
    rig.client.import_session(dict(STATE, nickname="换名"))
    assert rig.client.export_session()["nickname"] == "换名"
    rig.client.release_browser()


# ---------------------------------------------------------------- 博主名字（修：列表里显示 mid 而不是名字）

def named_body(aids, mid="5555", author="某博主"):
    body = page_body(aids, len(aids))
    for r in body["data"]["list"]["vlist"]:
        r["mid"], r["author"] = int(mid), author
    return body


def info_hit(mid="5555", name="某博主"):
    return hit({"code": 0, "message": "0", "data": {"mid": int(mid), "name": name}}, path="/x/space/wbi/acc/info")


def test_list_videos_remembers_author_when_mid_matches():
    rig = Rig()
    rig.world.first = [hit(named_body([1, 2], author="  好  博主 "))]
    seen = []
    rig.client.on_nickname = lambda mid, name: seen.append((mid, name))
    rig.client.list_videos(BLOGGER, 15)
    assert rig.client.nicknames == {BLOGGER: "好 博主"}
    assert seen == [(BLOGGER, "好 博主")]


def test_list_videos_does_not_remember_author_of_another_mid():
    rig = Rig()
    rig.world.first = [hit(named_body([1], mid="9999"))]
    rig.client.list_videos(BLOGGER, 15)
    assert rig.client.nicknames == {}


def test_list_videos_survives_failing_on_nickname_callback():
    rig = Rig()
    rig.world.first = [hit(named_body([1]))]

    def boom(mid, name):
        raise RuntimeError("库挂了")
    rig.client.on_nickname = boom
    videos, _end = rig.client.list_videos(BLOGGER, 15)
    assert len(videos) == 1


def test_read_nickname_reads_acc_info_via_capture_only():
    rig = Rig()
    rig.world.first = [info_hit(name=" 某  博主 ")]
    assert rig.client.read_nickname(BLOGGER) == "某 博主"
    assert rig.world.captured == [(SPACE_VIDEO_URL.format(mid=BLOGGER), ["/x/space/wbi/acc/info"])]
    assert rig.world.fetch_calls == []
    assert rig.client.nicknames == {BLOGGER: "某 博主"}


def test_read_nickname_rejects_other_mid_and_empty_name():
    rig = Rig()
    rig.world.first = [info_hit(mid="9999")]
    with pytest.raises(ChannelsError):
        rig.client.read_nickname(BLOGGER)
    rig.world.first = [info_hit(name="   ")]
    with pytest.raises(ChannelsError):
        rig.client.read_nickname(BLOGGER)
    assert rig.client.nicknames == {}


def test_read_nickname_stops_on_captcha():
    rig = Rig()
    rig.world.first = [info_hit()]
    rig.world.captcha = {"url_hit": False, "el_hit": True}
    with pytest.raises(CaptchaError):
        rig.client.read_nickname(BLOGGER)
