"""小黑盒评论博主客户端（sph_reply/platforms/heybox_blogger.py，第一阶段：只读＋诊断，发送开关关着）：假浏览器，不联网。

读路径只准用 capture／wheel_capture 和只读的 evaluate：fetch、click、click_capture、insert_text 一调就报错。
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from sph_reply.browser.pool import BrowserBusy
from sph_reply.client import AuthExpired, BrowserBusyError, ChannelsError, RiskControl
from sph_reply.platforms import heybox as H
from sph_reply.platforms import heybox_blogger as HB
from sph_reply.platforms.douyin import NOT_SENT
from sph_reply.platforms.heybox import HeyboxClient

STATE = {"cookies": [{"name": "user_heybox_id", "value": "s3cret", "domain": ".xiaoheihe.cn", "path": "/"}],
         "profile": "acct-heybox-test", "uid": "7", "nickname": "我的号"}
PID = "51153409"
API = "https://api.xiaoheihe.cn"


def hit(path, body, status=200):
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    return {"url": API + path + "?hkey=x&_time=1&nonce=n&userid=" + PID, "status": status, "text": text}


def ok(result):
    return {"status": "ok", "msg": "", "result": result}


def moment(link, userid=PID, **over):
    raw = {"linkid": link, "userid": int(userid) if userid is not None else None, "title": f"标题{link}", "description": "正文", "create_at": 1772545038,
           "comment_num": 12, "up": 3, "forward_num": 1, "hide_comment": 0}
    raw.update(over)
    return raw


def events(*moments_):
    """/bbs/app/profile/events 的响应（moments）。"""
    return hit(H.EVENTS, ok({"moments": list(moments_)}))


def list_v2(*items, key="links"):
    """/bbs/app/profile/user/link/list_v2 的响应（外层键本机没看到，按结构找，所以外层键换着写也要读得到）。"""
    return hit(HB.LIST_V2, ok({key: list(items)}))


def profile(name="博主甲", userid=PID, count=5):
    return hit(HB.PROFILE_INFO, ok({"account_detail": {"userid": int(userid), "username": name},
                                    "bbs_info": {"post_link_num": count}}))


def tree_hit(*texts, link=None):
    rows = [{"comment": [{"commentid": 1000 + i, "userid": 9, "text": t, "up": 10 - i, "child_num": 0}]}
            for i, t in enumerate(texts)]
    return hit(H.TREE, ok({"comments": rows, "has_more_floors": 0, "total_page": 1, "link": link or {"comment_num": len(rows)}}))


class World:
    def __init__(self):
        self.first = {}                 # 网址 → 页面自己发的响应
        self.default = []
        self.wheels = []                # 每次 wheel_capture 依次返回的批
        self.captured, self.wheeled, self.evals = [], [], []
        self.risk = False               # 页面上有人机验证框（RISK_DIALOG_JS）
        self.captcha = False            # 滑块遮罩（CAPTCHA_JS）
        self.location = ""
        self.box = {"gate": "allowed", "expanded": False, "editor": True, "placeholder": "评论 (已有42条评论)",
                    "captcha": False, "login": False}


class FakePage:
    def __init__(self, world):
        self.world = world

    def fetch(self, *a, **k):
        raise AssertionError("不准 fetch")

    def click(self, *a, **k):
        raise AssertionError("第一阶段不准点任何东西")

    def click_capture(self, *a, **k):
        raise AssertionError("第一阶段不准点任何东西")

    def eval_capture(self, *a, **k):
        raise AssertionError("第一阶段不准滚动以外的页面操作")

    def insert_text(self, *a, **k):
        raise AssertionError("第一阶段不准输入")

    def capture(self, url, paths, wait_seconds=15, settle=0.0):
        w = self.world
        w.captured.append((url, list(paths), settle))
        w.location = url
        got = w.first.get(url, w.default)
        return [r for r in got if urlsplit(r["url"]).path in paths]

    def wheel_capture(self, x, y, delta_y, paths, wait_seconds=10, settle=0.0):
        self.world.wheeled.append((x, y, delta_y, list(paths)))
        got = self.world.wheels.pop(0) if self.world.wheels else []
        return [r for r in got if urlsplit(r["url"]).path in paths]

    def evaluate(self, expr, await_promise=False):
        self.world.evals.append(expr)
        if expr == H.RISK_DIALOG_JS:
            return self.world.risk or self.world.captcha
        if expr == H.CAPTCHA_JS:
            return self.world.captcha
        if expr == HB.BOX_PROBE_JS:
            return self.world.box
        raise AssertionError("只准只读地看验证、记评论框结构：" + expr[:60])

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
    def page(self, key, profile_dir, cookies=None):
        if self.busy:
            raise BrowserBusy("忙")
        self.keys.append(key)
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
        inner = HeyboxClient(self.pool, sleep=self.sleeps.append, clock=lambda: self.now[0], rand=rand)
        inner.import_session(dict(STATE))
        self.client = HB.HeyboxBloggerClient(inner, sleep=self.sleeps.append, clock=lambda: self.now[0], rand=rand)

    @property
    def profile_url(self):
        return HB.PROFILE_URL + PID

    def profile(self, *responses):
        self.world.first[self.profile_url] = list(responses)


@pytest.fixture
def rig():
    return Rig()


# ---------------------------------------------------------------- 博主网址

@pytest.mark.parametrize("url,want", [
    ("https://www.xiaoheihe.cn/app/user/profile/51153409", "51153409"),
    ("  https://xiaoheihe.cn/app/user/profile/51153409?a=1#x ", "51153409"),
    ("http://www.xiaoheihe.cn/app/user/profile/51153409/", "51153409"),
])
def test_blogger_id_of_accepts_profile_urls(url, want):
    assert HB.blogger_id_of(url) == want


@pytest.mark.parametrize("url", [
    "", "51153409", "https://www.xiaoheihe.cn/app/bbs/link/301091799", "https://www.xiaoheihe.cn/app/user/profile/abc",
    "https://www.xiaoheihe.cn/app/user/profile/", "https://www.xiaoheihe.cn/app/user/profile/0",
    "https://www.xiaoheihe.cn/app/user/profile/123/456", "https://evil.example.com/app/user/profile/51153409",
    "https://www.xiaoheihe.cn.evil.com/app/user/profile/51153409", "ftp://www.xiaoheihe.cn/app/user/profile/51153409",
    "https://www.xiaoheihe.cn/app/user/profile/1" + "9" * 20, None])
def test_blogger_id_of_rejects_everything_else(url):
    assert HB.blogger_id_of(url) is None


# ---------------------------------------------------------------- 解析

def test_map_post_fields_and_skips():
    got = HB.map_post(moment(111, title="标题", comment_num="5", up=7), PID)
    assert got == {"object_id": "111", "nonce_id": "", "description": "标题", "published_at": 1772545038,
                   "comment_count": 5, "like_count": 7}
    assert HB.map_post(moment(111, hide_comment=1), PID) is None             # 关了评论：没法评论
    assert HB.map_post(moment(111, userid=8), PID) is None                   # 转发、别人的
    assert HB.map_post({"linkid": 5, "title": "无作者", "comment_num": 1}, PID)["object_id"] == "5"   # 列表不带作者就收
    assert HB.map_post({"linkid": 0, "title": "x"}, PID) is None
    assert HB.map_post({"linkid": "abc", "title": "x"}, PID) is None
    assert HB.map_post({"linkid": 5}, PID) is None                            # 没有标题也没有正文：不是帖子
    assert HB.map_post(moment(5, title="", description="只有正文很长" * 10), PID)["description"] == ("只有正文很长" * 10)[:30]
    assert HB.map_post(moment(5, user={"userid": "8"}, userid=None), PID) is None   # 作者在 user 里


def test_find_posts_is_structural_and_dedupes():
    a, b = moment(1), moment(2)
    nested = {"result": {"x": [{"anything": [a, b, a]}]}}
    assert [p["object_id"] for p in HB.find_posts([nested], PID)] == ["1", "2"]
    inner = moment(3, forward_link=moment(9, userid=8))
    assert [p["object_id"] for p in HB.find_posts([{"r": [inner]}], PID)] == ["3"]   # 收了的帖子不再往里找


def test_find_name_from_profile_or_post_author():
    assert HB.find_name([ok({"account_detail": {"userid": int(PID), "username": " 博主甲 "}})], PID) == "博主甲"
    assert HB.find_name([ok({"account_detail": {"userid": 8, "username": "别人"}})], PID) == ""
    assert HB.find_name([ok({"moments": [{"linkid": 1, "userid": int(PID), "user": {"userid": PID, "username": "乙"}}]})],
                        PID) == "乙"
    assert HB.find_name([ok({})], PID) == ""


# ---------------------------------------------------------------- list_videos

def test_list_videos_reads_events_and_name(rig):
    rig.profile(profile(), events(moment(11), moment(12, hide_comment=1), moment(13, userid=8), moment(14)))
    got = []
    rig.client.on_nickname = lambda pid, name: got.append((pid, name))
    videos, end = rig.client.list_videos(PID, 15)
    assert [v["object_id"] for v in videos] == ["11", "14"]
    assert videos[0]["description"] == "标题11" and videos[0]["comment_count"] == 12
    assert rig.client.nicknames == {PID: "博主甲"} and got == [(PID, "博主甲")]
    url, paths, settle = rig.world.captured[0]
    assert url == rig.profile_url and set(paths) == {H.RESTORE, HB.PROFILE_INFO, HB.LIST_V2, H.EVENTS}
    assert rig.pool.keys == ["heybox:acct-heybox-test"]                       # 和老功能同一个浏览器 key
    assert end is True and len(rig.world.wheeled) == 1                         # 不够 15 条就滚一次；滚了没有新的＝到底


def test_list_videos_reads_list_v2_whatever_the_outer_key(rig):
    rig.profile(profile(), list_v2(moment(21), moment(22), key="items"))
    videos, _ = rig.client.list_videos(PID, 15)
    assert [v["object_id"] for v in videos] == ["21", "22"]


def test_list_videos_scrolls_until_enough_or_nothing_new(rig):
    rig.profile(profile(), events(moment(1), moment(2)))
    rig.world.wheels = [[events(moment(2), moment(3))], [events(moment(4))]]
    videos, end = rig.client.list_videos(PID, 10)
    assert [v["object_id"] for v in videos] == ["1", "2", "3", "4"] and end is False
    assert len(rig.world.wheeled) == 2 and rig.sleeps.count(HB.WHEEL_GAP[0]) == 2
    assert all(set(w[3]) == {HB.LIST_V2, H.EVENTS} for w in rig.world.wheeled)  # 滚动只等作品列表
    r2 = Rig()
    r2.profile(profile(), events(moment(1)))
    r2.world.wheels = [[events(moment(1))]]                                    # 滚了没有新作品：到底
    videos, end = r2.client.list_videos(PID, 10)
    assert [v["object_id"] for v in videos] == ["1"] and end is True
    r3 = Rig()
    r3.profile(profile(), events(moment(1), moment(2), moment(3)))
    videos, end = r3.client.list_videos(PID, 2)
    assert [v["object_id"] for v in videos] == ["1", "2"] and end is False and r3.world.wheeled == []


def test_list_videos_scroll_is_capped(rig):
    rig.profile(profile(), events(moment(1)))
    rig.world.wheels = [[events(moment(10 + i))] for i in range(20)]
    videos, end = rig.client.list_videos(PID, 100)
    assert len(rig.world.wheeled) == HB.MAX_SCAN_PAGES - 1 and len(videos) == HB.MAX_SCAN_PAGES and end is False


def test_list_videos_blogger_with_no_posts_is_end_not_error(rig):
    rig.profile(profile(count=0), events())
    assert rig.client.list_videos(PID, 15) == ([], True)
    r2 = Rig()
    r2.profile(profile(count=7), events())              # 帖子数不是 0 却读到空：看不懂，不当「没有帖子」
    with pytest.raises(ChannelsError):
        r2.client.list_videos(PID, 15)


def test_list_videos_nothing_parsed_reports_diagnosis_without_content(rig):
    rig.profile(profile(), hit(HB.LIST_V2, ok({"weird": [{"a": 1}]})), hit("/bbs/app/other", ok({})))
    with pytest.raises(ChannelsError) as e:
        rig.client.list_videos(PID, 15)
    msg = str(e.value)
    assert msg.startswith(HB.NO_VIDEOS_TEXT) and len(msg) <= HB.DIAG_MAX + len(HB.NO_VIDEOS_TEXT) + 4
    assert "list_v2" in msg and "xiaoheihe.cn" in msg
    assert "博主甲" not in msg and PID not in msg.split("xiaoheihe.cn", 1)[1]    # 诊断里没有名字、没有内容


def test_list_videos_no_response_at_all_is_diagnosed(rig):
    rig.profile()
    with pytest.raises(ChannelsError) as e:
        rig.client.list_videos(PID, 15)
    assert str(e.value).startswith(HB.NO_VIDEOS_TEXT)


@pytest.mark.parametrize("status", ["login", "relogin"])
def test_list_videos_login_status_is_auth_expired(rig, status):
    rig.profile(hit(H.RESTORE, {"status": status, "result": {}}), events(moment(1)))
    with pytest.raises(AuthExpired):
        rig.client.list_videos(PID, 15)


def test_list_videos_show_captcha_stops_as_risk_control(rig):
    rig.profile(profile(), hit(HB.LIST_V2, {"status": "show_captcha", "msg": "", "result": {}}))
    with pytest.raises(RiskControl) as e:
        rig.client.list_videos(PID, 15)
    assert "滑块" in str(e.value) and e.value.code == -1


def test_list_videos_captcha_overlay_stops_even_with_data(rig):
    rig.profile(profile(), events(moment(1)))
    rig.world.captcha = True
    with pytest.raises(RiskControl):
        rig.client.list_videos(PID, 15)
    assert rig.world.wheeled == []                       # 看到滑块就停，不再滚


def test_list_videos_other_endpoint_error_is_not_fatal_when_data_is_there(rig):
    rig.profile(profile(), hit(HB.LIST_V2, {"status": "failed", "msg": "x", "result": None}), events(moment(1)))
    assert [v["object_id"] for v in rig.client.list_videos(PID, 15)[0]] == ["1"]


def test_list_videos_browser_busy(rig):
    rig.pool.busy = True
    with pytest.raises(BrowserBusyError):
        rig.client.list_videos(PID, 15)


def test_list_videos_is_read_only(rig):
    rig.profile(profile(), events(moment(1)))
    rig.world.wheels = [[events(moment(2))]]
    rig.client.list_videos(PID, 15)
    assert set(rig.world.evals) <= {H.RISK_DIALOG_JS, H.CAPTCHA_JS}


# ---------------------------------------------------------------- read_nickname

def test_read_nickname_from_profile(rig):
    rig.profile(profile("博主乙"))
    got = []
    rig.client.on_nickname = lambda pid, name: got.append((pid, name))
    assert rig.client.read_nickname(PID) == "博主乙" and got == [(PID, "博主乙")]
    assert rig.client.nicknames == {PID: "博主乙"}


def test_read_nickname_failure_is_diagnosed(rig):
    rig.profile(hit(HB.PROFILE_INFO, ok({"account_detail": {"userid": int(PID)}})))
    with pytest.raises(ChannelsError) as e:
        rig.client.read_nickname(PID)
    assert str(e.value).startswith(HB.NO_NAME_TEXT) and "profile" in str(e.value)


def test_read_nickname_callback_error_is_swallowed(rig):
    rig.profile(profile("博主乙"))

    def boom(pid, name):
        raise RuntimeError("x")
    rig.client.on_nickname = boom
    assert rig.client.read_nickname(PID) == "博主乙"


# ---------------------------------------------------------------- collect_material

def test_collect_material_hot_comments(rig):
    texts = [f"热评{i}" for i in range(14)]
    rig.world.first[H.link_url("5")] = [tree_hit(*texts)]
    got = rig.client.collect_material("5", want_audio=True, work_dir=None)
    assert got["kind"] == "video" and got["frames"] == [] and got["audio"] == b"" and got["used"] == ["comments"]
    assert [c["content"] for c in got["comments"]] == texts[:HB.HOT_TARGET]
    assert got["comments"][0] == {"content": "热评0", "like_count": 10}      # 只留文字和点赞数
    assert "昵称" not in json.dumps(got["comments"], ensure_ascii=False) and "昵称" not in got["note"]


def test_collect_material_skips_blank_and_duplicate_comments(rig):
    rig.world.first[H.link_url("5")] = [tree_hit("  ", "好看", "好看", "第二")]
    assert [c["content"] for c in rig.client.collect_material("5")["comments"]] == ["好看", "第二"]


def test_collect_material_no_comments_is_channels_error(rig):
    rig.world.first[H.link_url("5")] = [tree_hit()]
    with pytest.raises(ChannelsError) as e:
        rig.client.collect_material("5")
    assert str(e.value).startswith(HB.NO_COMMENTS_TEXT)


def test_collect_material_login_lost_and_captcha(rig):
    rig.world.first[H.link_url("5")] = [hit(H.TREE, {"status": "login", "result": {}})]
    with pytest.raises(AuthExpired):
        rig.client.collect_material("5")
    r2 = Rig()
    r2.world.first[H.link_url("5")] = [hit(H.TREE, {"status": "show_captcha", "result": {}})]
    with pytest.raises(RiskControl):
        r2.client.collect_material("5")


# ---------------------------------------------------------------- send_comment（发送开关关着）

def test_send_is_off_in_phase_one():
    assert HB.SEND_CONFIRMED is False


def test_send_off_probes_the_box_and_reports_not_sent(rig):
    rig.world.first[H.link_url("5")] = [tree_hit("一条")]
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment("5", "写得好")
    assert e.value.code == NOT_SENT and str(e.value).startswith(HB.SEND_OFF_TEXT)
    msg = str(e.value)
    assert "放行" in msg and "折叠" in msg and "编辑器" in msg and "评论 (已有" in msg
    assert "写得好" not in msg                              # 不把稿子写进原因
    assert HB.BOX_PROBE_JS in rig.world.evals               # 只读地记了结构；FakePage 里 click／insert_text／click_capture 一调就报错
    assert rig.pool.keys == ["heybox:acct-heybox-test"]


@pytest.mark.parametrize("box,words", [
    ({"gate": "denied", "expanded": False, "editor": True, "placeholder": "暂无评论权限", "captcha": False, "login": False},
     "暂无评论权限"),
    ({"gate": "none", "expanded": False, "editor": False, "placeholder": "", "captcha": False, "login": True},
     "没找到评论框"),
    ({"gate": "allowed", "expanded": True, "editor": True, "placeholder": "", "captcha": True, "login": False}, "滑块"),
])
def test_send_probe_text_reflects_the_page(rig, box, words):
    rig.world.box = box
    rig.world.first[H.link_url("5")] = [tree_hit("一条")]
    try:
        rig.client.send_comment("5", "写得好")
    except RiskControl as e:                                 # 滑块：停下报告，不是普通的「没发出」
        assert words in str(e) and box["captcha"]
        return
    except ChannelsError as e:
        assert words in str(e) and e.code == NOT_SENT and len(str(e)) <= HB.DIAG_MAX + len(HB.SEND_OFF_TEXT) + 4
        return
    raise AssertionError("应该报没发出")


def test_send_probe_unreadable_box(rig):
    rig.world.box = None
    rig.world.first[H.link_url("5")] = [tree_hit("一条")]
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment("5", "写得好")
    assert e.value.code == NOT_SENT and "没读出来" in str(e.value)


@pytest.mark.parametrize("object_id,content,code", [("", "好", NOT_SENT), ("5", "", NOT_SENT), ("5", "  \n ", NOT_SENT),
                                                    ("5", "字" * (HB.MAX_CHARS + 1), NOT_SENT)])
def test_send_bad_input_is_not_sent_before_opening_a_page(rig, object_id, content, code):
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment(object_id, content)
    assert e.value.code == code and rig.world.captured == []


def test_send_page_errors_keep_their_meaning(rig):
    rig.world.first[H.link_url("5")] = [hit(H.TREE, {"status": "login", "result": {}})]
    with pytest.raises(AuthExpired):
        rig.client.send_comment("5", "好")
    r2 = Rig()
    r2.world.first[H.link_url("5")] = []                      # 帖子打不开／已删除
    with pytest.raises(ChannelsError) as e:
        r2.client.send_comment("5", "好")
    assert e.value.code == NOT_SENT
    r3 = Rig()
    r3.pool.busy = True
    with pytest.raises(BrowserBusyError) as e3:
        r3.client.send_comment("5", "好")
    assert e3.value.code == NOT_SENT


# ---------------------------------------------------------------- 会话转给 inner

def test_session_and_login_are_forwarded(rig):
    assert rig.client.export_session()["uid"] == "7"
    rig.client.import_session({**STATE, "uid": "8"})
    assert rig.client.inner.finder_username == "8" and rig.client.platform == "heybox"
    rig.client.release_browser()                              # 没有浏览器池里的这个浏览器也不报错


def test_diagnose_is_short_and_content_free():
    pairs = [(HB.PROFILE_INFO, {"status": "ok", "result": {"account_detail": {}}}), (HB.LIST_V2, {"status": "failed"})]
    text = HB.diagnose(pairs, "https://www.xiaoheihe.cn/app/user/profile/51153409")
    assert len(text) <= HB.DIAG_MAX and "xiaoheihe.cn" in text and "list_v2" in text and "failed" in text
    assert len(HB.diagnose([(f"/p{i}", {"status": "ok", "result": {"k" * 40: 1}}) for i in range(20)], "https://x.cn/" + "a" * 300)) <= HB.DIAG_MAX
