"""小红书评论博主客户端（sph_reply/platforms/xiaohongshu_blogger.py，读主页／素材＋ 真发一级评论）：假浏览器，不联网。

读路径只准用 capture／wheel_capture 和只读的 evaluate（读内嵌数据、看验证）：fetch、click、insert_text 一调就报错。
发送测试（srig）才打开 world.allow_actions，点、输入、click_capture 都记下来。
数据形状照 本机不登录只读看到的公开页面（主页内嵌 user.notes／userPageData，笔记页内嵌 noteDetailMap.comments）。
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from sph_reply import media_fetch
from sph_reply.browser.pool import BrowserBusy
from sph_reply.browser.cdp import BrowserError
from sph_reply.client import AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, NeedsManualCheck, RiskControl
from sph_reply.platforms import xiaohongshu_blogger as XB
from sph_reply.platforms.douyin import NOT_SENT
from sph_reply.platforms.human_check import CaptchaError
from sph_reply.platforms.xiaohongshu import COMMENT_POST, NOTE_MANAGER, READBACK_DELAY, USER_INFO, XiaohongshuClient, present_js

STATE = {"cookies": [{"name": "web_session", "value": "s3cret", "domain": ".xiaohongshu.com", "path": "/"}],
         "profile": "acct-xhs-test", "uid": "5f0000000000000000000001", "nickname": "我的号"}
PID = "624a9431117c1ba57b7c20da"
N1, N2, N3, N4 = "6a7bdaad771b2244bd4f9474", "6a7bdaad771b2244bd4f9475", "6a7bdaad771b2244bd4f9476", "6a7bdaad771b2244bd4f9477"
TOKEN = "AB2GXcrI7lTB2fkN83iji9j7NUEP0lPGyBtiD_m8n5sS3="


def card(nid, *, author=PID, token=TOKEN, ts=1795490977000, likes="118"):
    """主页内嵌 user.notes[0] 里的一条（登录后 id、noteId 才有值）。"""
    return {"id": nid, "xsecToken": token, "index": 0,
            "noteCard": {"noteId": nid, "displayTitle": f"标题{nid[-2:]}", "type": "normal", "time": ts,
                         "interactInfo": {"likedCount": likes, "sticky": False},
                         "user": {"userId": author, "nickname": "示例博主", "nickName": "示例博主"}, "xsecToken": token}}


def state(notes=(), name="示例博主", has_more=True):
    return {"user": {"userPageData": {"basicInfo": {"nickname": name, "redId": "1311"}, "result": {"code": 0}} if name else None,
                     "notes": [list(notes), [], [], [], []],
                     "noteQueries": [{"cursor": "", "hasMore": has_more, "num": 30, "page": 1, "userId": PID}]},
            "note": {"noteDetailMap": {}}}


def posted(ids, has_more=True, author=PID):
    """/api/sns/web/v1/user_posted 的响应（往下滚时页面自己取）。"""
    return {"code": 0, "success": True, "data": {"cursor": "c1", "has_more": has_more, "notes": [
        {"note_id": i, "xsec_token": TOKEN, "display_title": f"标题{i[-2:]}", "type": "normal",
         "interact_info": {"liked_count": "3", "sticky": False}, "user": {"user_id": author, "nickname": "示例博主"}}
        for i in ids]}}


def comment(cid, text, likes="7", uid="5f3dc7bbf89e8ad7f989080c", snake=False):
    if snake:
        return {"id": cid, "content": text, "like_count": likes, "user_info": {"user_id": uid, "nickname": "某人"},
                "sub_comments": []}
    return {"id": cid, "content": text, "likeCount": likes, "userInfo": {"userId": uid, "nickname": "某人"},
            "subComments": [{"id": cid + "s", "content": "楼中楼", "likeCount": "1", "userInfo": {"userId": "x"}}]}


def note_state(nid=N1, comments=(), kind="normal", **extra):
    note = {"noteId": nid, "type": kind, "time": 1786501805000, "interactInfo": {"commentCount": "111"}}
    note.update(extra)
    return {"user": {"userPageData": None, "notes": None, "noteQueries": None},
            "note": {"noteDetailMap": {nid: {"note": note,
                                             "comments": {"list": list(comments), "cursor": "c", "hasMore": True}}}}}


IMG1 = "https://sns-webpic-qc.xhscdn.com/202611/1040g2sg31-a!nd_dft_wlteh_webp_3"
IMG2 = "https://sns-webpic-qc.xhscdn.com/202611/1040g2sg31-b!nd_dft_wlteh_webp_3"
VID = "https://sns-video-bd.xhscdn.com/stream/1/110/259/01e9a-master.mp4"


def hit(body, path, status=200):
    return {"url": "https://edith.xiaohongshu.com" + path + "?num=30", "status": status,
            "text": body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)}


class World:
    def __init__(self):
        self.first = []                  # 打开主页／笔记页时页面自己发的响应
        self.wheels = []
        self.state = None
        self.captured, self.wheeled, self.evals = [], [], []
        self.captcha = False
        self.lands_on = ""
        self.location = ""
        self.identity = {"code": 0, "data": {"userId": STATE["uid"], "userName": "我的号"}}
        self.apis = ["/api/sns/web/v1/user_posted"]
        # 发送
        self.allow_actions = False
        self.present = {}                # JS 元素表达式 → 在不在（默认在）
        self.ready = True                # 「发送」不灰
        self.clear = True                # 「发送」中心点没被挡
        self.draft = ""                  # 输入框里原来的字
        self.typed = ""
        self.mangle = None               # 插入后输入框显示成这个（字被页面改了）
        self.post = [hit({"code": 0, "data": {"comment": {"id": "c9"}}}, COMMENT_POST)]
        self.post_error = None
        self.pressed = False
        self.clicks, self.inserted, self.click_captures = [], [], []
        self.apis_after = ["/api/sns/web/v1/user_posted", COMMENT_POST]
        self.after_state = None          # 回读时的内嵌数据
        self.readback_error = None
        self.note_opens = 0


class FakePage:
    def __init__(self, world):
        self.world = world

    def fetch(self, *a, **k):
        raise AssertionError("不准 fetch")

    def _act(self):
        if not self.world.allow_actions:
            raise AssertionError("读路径不准点、不准输入")

    def click(self, expr, *a, **k):
        self._act()
        self.world.clicks.append(expr)
        return self.world.present.get(expr, True)

    def click_capture(self, expr, paths, wait_seconds=15, *a, **k):
        self._act()
        w = self.world
        w.click_captures.append((expr, list(paths), wait_seconds))
        if w.post_error:
            raise w.post_error
        if w.post is not None:
            w.pressed = True
        return w.post

    def insert_text(self, text, *a, **k):
        self._act()
        self.world.inserted.append(text)
        self.world.typed += text

    def eval_capture(self, *a, **k):
        raise AssertionError("不准在页面里执行动作")

    def capture(self, url, paths, wait_seconds=15, settle=0.0):
        w = self.world
        w.captured.append((url, list(paths)))
        if url == NOTE_MANAGER:                                          # 老客户端读账号
            w.location = url
            return [hit(w.identity, USER_INFO)]
        if url.startswith(XB.NOTE_URL):
            w.note_opens += 1
            if w.note_opens >= 2:                                        # 回读
                if w.readback_error is not None:
                    raise w.readback_error
                if w.after_state is not None:
                    w.state = w.after_state
        w.location = w.lands_on or url
        return [r for r in w.first if urlsplit(r["url"]).path in paths]

    def wheel_capture(self, x, y, delta_y, paths, wait_seconds=10, settle=0.0):
        self.world.wheeled.append(list(paths))
        got = self.world.wheels.pop(0) if self.world.wheels else []
        return [r for r in got if urlsplit(r["url"]).path in paths]

    def evaluate(self, expr, await_promise=False):
        w = self.world
        w.evals.append(expr)
        if expr == XB.CAPTCHA_JS:
            return w.captcha
        if expr == XB.STATE_JS:
            return w.state
        if expr in (XB.APIS_JS, XB.APIS_ALL_JS):
            return w.apis_after if w.pressed else w.apis
        if w.allow_actions:
            if expr == XB.INPUT_TEXT_JS:
                return w.mangle if (w.typed and w.mangle is not None) else w.draft + w.typed
            if expr == XB.SEND_READY_JS:
                return w.ready
            if expr == XB.CLEAR_JS(XB.SEND_BTN_JS):
                return w.clear
            for el in (XB.BOX_JS, XB.INPUT_JS, XB.SEND_BTN_JS):
                if expr == present_js(el):
                    return w.present.get(el, True)
        raise AssertionError("只准只读地读内嵌数据、看验证")

    def url(self):
        return self.world.location

    def cookies(self):
        return []

    def screenshot(self, *a, **k):
        return b""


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
        inner = XiaohongshuClient(self.pool, sleep=self.sleeps.append, clock=lambda: self.now[0], rand=rand)
        inner.import_session(dict(STATE))
        self.client = XB.XiaohongshuBloggerClient(inner, sleep=self.sleeps.append, clock=lambda: self.now[0], rand=rand)
        self.fetched = []                                   # 假下载器收到的 (Media, kwargs)
        self.fetch_result = media_fetch.Fetched(notes=["av=有"])

        def fake_fetch(media, **kw):
            self.fetched.append((media, kw))
            return self.fetch_result

        self.client.media_fetcher = fake_fetch


@pytest.fixture
def rig():
    return Rig()


# ---------------------------------------------------------------- 解析

@pytest.mark.parametrize("raw,want", [(12, 12), ("34", 34), ("1.2万", 12000), ("3.5w", 35000), ("10+", 10),
                                      ("1万+", 10000), (None, 0), (True, 0), ("abc", 0), (-3, 0)])
def test_count_of(raw, want):
    assert XB.count_of(raw) == want


def test_id_time_is_objectid_seconds():
    assert XB.id_time(N1) == 1786501805                     # 实测和笔记页 note.time 1786501805000 一致
    assert XB.id_time("abc") == 0 and XB.id_time("") == 0 and XB.id_time("Z" * 24) == 0


def test_map_note_fields_from_card():
    c = card(N1, ts=1795490977123, likes="1.2万")
    assert XB.map_note(c["noteCard"], c) == {"object_id": N1, "nonce_id": TOKEN, "description": "标题74",
                                             "published_at": 1795490977, "comment_count": 0, "like_count": 12000}


def test_map_note_without_time_uses_id():
    c = card(N1)
    del c["noteCard"]["time"]
    assert XB.map_note(c["noteCard"], c)["published_at"] == XB.id_time(N1)


@pytest.mark.parametrize("nid", ["", "abc", "6A7BDAAD0000000033018E74", N1 + "0", "带中文"])
def test_map_note_bad_id_is_none(nid):
    c = card(nid)
    assert XB.map_note(c["noteCard"], c) is None


def test_unlogged_cards_without_id_are_skipped():
    c = card("")                                            # 不登录时 id、noteId 是空串
    assert XB.find_notes([state([c])], PID) == []


def test_split_pid_and_urls():
    assert XB.split_pid(PID) == (PID, {})
    uid, params = XB.split_pid(PID + "?xsec_token=ABpw27SDF245E=&xsec_source=pc_feed&channel_type=x")
    assert uid == PID and params == {"xsec_token": "ABpw27SDF245E=", "xsec_source": "pc_feed"}
    assert XB.profile_url(PID) == XB.PROFILE_URL + PID
    assert parse_qs(urlsplit(XB.profile_url(PID + "?xsec_token=ABpw27SDF245E=")).query) == {"xsec_token": ["ABpw27SDF245E="]}
    q = parse_qs(urlsplit(XB.note_url(N1, TOKEN)).query)
    assert q == {"xsec_token": [TOKEN], "xsec_source": ["pc_user"]}


def test_find_end_only_from_posted_list():
    assert XB.find_end([posted([N1], has_more=False)]) is True
    assert XB.find_end([posted([N1], has_more=True)]) is False
    assert XB.find_end([state([card(N1)], has_more=False)]) is False       # 内嵌的 hasMore 不算（不登录也写 false）


def test_find_comments_root_only_both_shapes():
    bodies = [note_state(comments=[comment("c1" * 12, "是夹子", "10+"), comment("c2" * 12, "  ")]),
              {"code": 0, "data": {"comments": [comment("c3" * 12, "第三条", "5", snake=True),
                                                comment("c1" * 12, "是夹子")], "cursor": "x", "has_more": False}}]
    assert XB.find_comments(bodies) == [{"content": "是夹子", "like_count": 10}, {"content": "第三条", "like_count": 5}]


def test_comment_rows_none_when_no_list():
    assert XB.comment_rows([{"code": 0, "data": {}}]) is None
    rows = XB.comment_rows([note_state(comments=[comment("c1" * 12, "a  b", uid="u1")])])
    assert rows == [{"cid": "c1" * 12, "author": "u1", "text": "a b"}]


def test_diagnose_has_no_content():
    text = XB.diagnose([(XB.STATE_OP, state([card(N1)])), ("v1/user_posted", posted([N2]))],
                       "https://www.xiaohongshu.com/user/profile/x?xsec_token=SECRET", apis=["/api/sns/web/v1/user_posted"])
    assert "SECRET" not in text and "示例博主" not in text and "标题" not in text
    assert text.startswith("页面 www.xiaohongshu.com/user/profile/x；页面调过 v1/user_posted；")
    assert "资料有 笔记1条" in text and len(text) <= XB.DIAG_MAX


# ---------------------------------------------------------------- list_videos

def test_list_videos_reads_initial_state_and_name(rig):
    rig.world.state = state([card(N1), card(N2)])
    got = []
    rig.client.on_nickname = lambda pid, name: got.append((pid, name))
    videos, end = rig.client.list_videos(PID, 2)
    assert [v["object_id"] for v in videos] == [N1, N2] and end is False
    assert videos[0]["nonce_id"] == TOKEN and rig.client.tokens == {N1: TOKEN, N2: TOKEN}
    assert rig.client.nicknames == {PID: "示例博主"} and got == [(PID, "示例博主")]
    assert rig.world.captured[0] == (XB.PROFILE_URL + PID, XB.PROFILE_PATHS)
    assert rig.pool.keys == ["xiaohongshu:acct-xhs-test"]                    # 和老功能同一个浏览器 key
    assert rig.world.wheeled == []                                           # 够了就不滚


def test_list_videos_scrolls_for_more_until_no_more(rig):
    rig.world.state = state([card(N1)])
    rig.world.wheels = [[hit(posted([N1, N2]), XB.USER_POSTED)], [hit(posted([N3], has_more=False), XB.USER_POSTED)]]
    videos, end = rig.client.list_videos(PID, 10)
    assert [v["object_id"] for v in videos] == [N1, N2, N3] and end is True
    assert rig.world.wheeled == [[XB.USER_POSTED], [XB.USER_POSTED]] and rig.sleeps.count(XB.WHEEL_GAP[0]) == 2


def test_list_videos_stops_when_nothing_new_and_caps_pages(rig):
    rig.world.state = state([card(N1)])
    rig.world.wheels = [[hit(posted([N1]), XB.USER_POSTED)]]
    videos, end = rig.client.list_videos(PID, 10)
    assert [v["object_id"] for v in videos] == [N1] and end is False and len(rig.world.wheeled) == 1
    r2 = Rig()
    r2.world.state = state([card(N1)])
    r2.world.wheels = [[hit(posted([n]), XB.USER_POSTED)] for n in (N2, N3, N4, "6a7bdaad771b2244bd4f9478",
                                                                       "6a7bdaad771b2244bd4f9479")]
    videos, _ = r2.client.list_videos(PID, 50)
    assert len(r2.world.wheeled) == XB.MAX_SCAN_PAGES - 1 and len(videos) == XB.MAX_SCAN_PAGES


def test_list_videos_skips_other_authors(rig):
    rig.world.state = state([card(N1), card(N2, author="5c95b8566e4a5707ece58b60")])
    videos, _ = rig.client.list_videos(PID, 10)
    assert [v["object_id"] for v in videos] == [N1]


def test_list_videos_profile_param_token_used(rig):
    rig.world.state = state([card(N1)])
    rig.client.list_videos(PID + "?xsec_token=ABpw27SDF245E=&xsec_source=pc_feed", 1)
    url = rig.world.captured[0][0]
    assert url.startswith(XB.PROFILE_URL + PID + "?") and "xsec_token=ABpw27SDF245E%3D" in url


def test_list_videos_nothing_parsed_raises_with_diagnosis(rig):
    rig.world.state = state([card("")])                                     # 不登录的样子：笔记没有 id
    with pytest.raises(ChannelsError) as e:
        rig.client.list_videos(PID, 10)
    assert str(e.value).startswith(XB.NO_VIDEOS_TEXT) and "笔记1条" in str(e.value)
    assert e.value.code is None and len(str(e.value)) <= XB.DIAG_MAX


def test_empty_profile_is_end_not_error(rig):
    rig.world.state = state([])
    rig.world.first = [hit(posted([], has_more=False), XB.USER_POSTED)]
    assert rig.client.list_videos(PID, 10) == ([], True)


def test_profile_login_redirect_with_valid_login_is_not_auth_expired(rig):
    rig.world.lands_on = "https://www.xiaohongshu.com/login?redirectPath=x"
    with pytest.raises(ChannelsError) as e:
        rig.client.list_videos(PID, 10)
    assert not isinstance(e.value, AuthExpired) and str(e.value) == XB.PROFILE_TOKEN_TEXT
    assert rig.world.captured[-1][0] == NOTE_MANAGER                          # 先核对过账号


def test_profile_login_redirect_with_lost_login_is_auth_expired(rig):
    rig.world.lands_on = "https://www.xiaohongshu.com/login?redirectPath=x"
    rig.world.identity = {"code": 0, "data": {"userId": ""}}
    with pytest.raises(AuthExpired):
        rig.client.list_videos(PID, 10)


@pytest.mark.parametrize("how", ["page", "url", "http", "code"])
def test_captcha_stops(rig, how):
    rig.world.state = state([card(N1)])
    if how == "page":
        rig.world.captcha = True
    elif how == "url":
        rig.world.lands_on = "https://www.xiaohongshu.com/website-login/captcha?redirectPath=x"
    elif how == "http":
        rig.world.first = [hit("{}", XB.USER_POSTED, status=461)]
    else:
        rig.world.first = [hit({"code": 300011, "msg": "验证"}, XB.USER_POSTED)]
    with pytest.raises(CaptchaError):
        rig.client.list_videos(PID, 10)


def test_busy_browser_is_busy_error(rig):
    rig.pool.busy = True
    with pytest.raises(BrowserBusyError):
        rig.client.list_videos(PID, 10)


def test_page_spacing_between_opens(rig):
    rig.world.state = state([card(N1)])
    rig.client.list_videos(PID, 1)
    rig.client.read_nickname(PID)
    assert rig.sleeps == [3.0]                                               # 同一个号两次开页面之间隔 3–8 秒


# ---------------------------------------------------------------- read_nickname

def test_read_nickname(rig):
    rig.world.state = state([card(N1)])
    assert rig.client.read_nickname(PID) == "示例博主" and rig.client.tokens == {N1: TOKEN}


def test_read_nickname_falls_back_to_card_author(rig):
    rig.world.state = state([card(N1)], name="")
    assert rig.client.read_nickname(PID) == "示例博主"


def test_read_nickname_missing_raises(rig):
    rig.world.state = state([], name="")
    with pytest.raises(ChannelsError) as e:
        rig.client.read_nickname(PID)
    assert str(e.value).startswith(XB.NO_NAME_TEXT)


# ---------------------------------------------------------------- collect_material

def test_collect_material_hot_comments(rig):
    rig.client.tokens[N1] = TOKEN
    rig.world.state = note_state(comments=[comment(f"{i:024x}", f"评论{i}", str(i)) for i in range(1, 14)])
    got = rig.client.collect_material(N1, False, None)
    assert len(got["comments"]) == XB.HOT_TARGET and got["comments"][0] == {"content": "评论1", "like_count": 1}
    assert got["kind"] == "images" and got["frames"] == [] and got["used"] == ["comments"]
    assert "第一期" not in got["note"] and got["caption"] == ""
    url = rig.world.captured[0][0]
    assert url.startswith(XB.NOTE_URL + N1 + "?") and parse_qs(urlsplit(url).query)["xsec_token"] == [TOKEN]


# ---- 正文、图片、视频

def test_note_caption_topics_and_limit():
    assert XB.note_caption({"desc": "好看#穿搭[话题]#  真的"}) == "好看#穿搭 真的"
    assert XB.note_caption({"desc": "a#OOTD[话题]##日常[话题]#\nb"}) == "a#OOTD#日常 b"
    assert len(XB.note_caption({"desc": "字" * 2000})) == 1000
    assert XB.note_caption({"desc": 123}) == "" and XB.note_caption({}) == "" and XB.note_caption(None) == ""


def test_pick_note_media_images():
    note = {"type": "normal", "imageList": [
        {"urlDefault": IMG1, "infoList": [{"imageScene": "WB_PRV", "url": "https://x.xhscdn.com/prv"}]},
        {"infoList": [{"imageScene": "WB_PRV", "url": "https://x.xhscdn.com/prv2"}, {"imageScene": "WB_DFT", "url": IMG2}]}]}
    media, kind, missing = XB.pick_note_media(note)
    assert kind == "images" and media.image_urls == [IMG1, IMG2] and media.video_url == ""
    assert media.allowed == media_fetch.XHS_HOST_SUFFIXES and media.referer == media_fetch.XHS_REFERER
    assert missing == []
    many = {"type": "normal", "imageList": [{"urlDefault": IMG1 + str(i)} for i in range(12)]}
    assert len(XB.pick_note_media(many)[0].image_urls) == media_fetch.MAX_IMAGES


def test_pick_note_media_video():
    note = {"type": "video", "imageList": [{"urlDefault": IMG1}],
            "video": {"media": {"stream": {"h264": [{"masterUrl": VID, "backupUrls": [VID + "?b"]}]}},
                      "capa": {"duration": 37}}}
    media, kind, missing = XB.pick_note_media(note)
    assert kind == "video" and media.video_url == VID and media.cover_url == IMG1 and media.duration == 37
    assert media.image_urls == [] and missing == []
    assert media.allowed == media_fetch.XHS_HOST_SUFFIXES and media.referer == media_fetch.XHS_REFERER
    note["video"]["media"]["stream"]["h264"][0]["masterUrl"] = ""
    assert XB.pick_note_media(note)[0].video_url == VID + "?b"                 # 没有 masterUrl 用 backupUrls[0]


@pytest.mark.parametrize("note", [
    {"imageList": "x", "video": None},
    {"type": "normal", "imageList": [{"urlDefault": "http://evil.example.com/a.xhscdn.com"}, 5, None,
                                     {"urlDefault": 7, "infoList": "x"}, {"infoList": [None, {"imageScene": "WB_DFT"}]}]},
    {"type": "video", "video": {"media": {"stream": {"h264": "x"}}, "capa": {"duration": "很久"}}, "imageList": None},
    {"type": "video", "video": {"media": None, "capa": None}},
    {"type": "video", "video": {"media": {"stream": {"h264": [None, {"masterUrl": VID}]}}}},
    {"type": "video", "video": {"media": {"stream": {"h264": [{"masterUrl": 5, "backupUrls": "x"}]}}}},
    {"desc": 123, "type": None, "imageList": [[IMG1]]},
    {}, "不是字典", None, 42,
])
def test_pick_note_media_garbage(note):
    media, kind, missing = XB.pick_note_media(note)
    assert kind in ("images", "video") and missing
    assert media.image_urls == [] and media.video_url == "" and media.cover_url == ""
    assert isinstance(media.duration, int)
    assert all("http" not in m for m in missing)


def test_collect_material_reads_caption_and_images(rig):
    rig.client.tokens[N1] = TOKEN
    rig.world.state = note_state(comments=[comment("c1" * 12, "好看"), comment("c2" * 12, "收藏了")],
                                 desc="今天的穿搭#OOTD[话题]#", imageList=[{"urlDefault": IMG1}, {"urlDefault": IMG2}])
    rig.fetch_result = media_fetch.Fetched(frames=[b"\xff\xd8\xff1", b"\xff\xd8\xff2"], used=["images"],
                                           notes=["av=有", "图片 2 张"])
    rig.now[0] = 100.0
    got = rig.client.collect_material(N1, False, "C:/m", nonce_id=TOKEN)
    media, kw = rig.fetched[0]
    assert media.image_urls == [IMG1, IMG2] and media.referer == media_fetch.XHS_REFERER
    assert kw["work_dir"] == "C:/m" and kw["want_audio"] is False
    assert kw["deadline"] == 100.0 + media_fetch.MATERIAL_TOTAL_SECONDS                 # 从打开页面前算起
    assert got["kind"] == "images" and got["caption"] == "今天的穿搭#OOTD" and len(got["frames"]) == 2
    assert got["used"] == ["images", "comments"] and got["comments"][0]["content"] == "好看"
    assert got["note"].startswith("小红书：正文 10 字、图片 2 张、热评 2 条；下载诊断：av=有")
    assert len(got["note"]) <= 200 and IMG1 not in got["note"] and "今天的穿搭" not in got["note"]


def test_collect_material_video_frames_note(rig):
    rig.client.tokens[N1] = TOKEN
    rig.world.state = note_state(comments=[comment("c1" * 12, "好看")], kind="video", desc="",
                                 imageList=[{"urlDefault": IMG1}],
                                 video={"media": {"stream": {"h264": [{"masterUrl": VID}]}}, "capa": {"duration": 20}})
    rig.fetch_result = media_fetch.Fetched(frames=[b"f"] * 16, used=["frames"], duration=21, notes=["画面 16 张"])
    got = rig.client.collect_material(N1, False, None)
    assert rig.fetched[0][0].video_url == VID and rig.fetched[0][0].cover_url == IMG1
    assert got["kind"] == "video" and got["duration"] == 21 and got["used"] == ["frames", "comments"]
    assert got["note"].startswith("小红书：正文 0 字、画面 16 张、热评 1 条")
    rig.fetch_result = media_fetch.Fetched(frames=[b"c"], used=["cover"], notes=["视频下载失败：HTTP 403"])
    got = rig.client.collect_material(N1, False, None)
    assert got["used"] == ["cover", "comments"] and "、封面、" in got["note"] and "HTTP 403" in got["note"]


def test_collect_material_media_fetch_empty_still_returns_hot(rig):
    rig.client.tokens[N1] = TOKEN
    rig.world.state = note_state(comments=[comment("c1" * 12, "好看")], desc="正文", imageList="坏的", video=None)
    got = rig.client.collect_material(N1, False, None)
    assert got["used"] == ["comments"] and "没拿到图" in got["note"] and got["frames"] == []
    assert got["caption"] == "正文" and got["comments"] == [{"content": "好看", "like_count": 7}]
    assert len(got["note"]) <= 200


def test_collect_material_fetcher_blowing_up_still_returns_hot(rig):
    rig.client.tokens[N1] = TOKEN
    rig.world.state = note_state(comments=[comment("c1" * 12, "好看")], imageList=[{"urlDefault": IMG1}])

    def boom(media, **kw):
        raise RuntimeError("意外")

    rig.client.media_fetcher = boom
    got = rig.client.collect_material(N1, False, None)
    assert got["used"] == ["comments"] and "没拿到图" in got["note"]


def test_collect_material_video_kind_and_nonce_param(rig):
    rig.world.state = note_state(comments=[comment("c1" * 12, "好看")], kind="video")
    got = rig.client.collect_material(N1, False, None, nonce_id="ABtokenFromDb=")
    assert got["kind"] == "video"
    assert parse_qs(urlsplit(rig.world.captured[0][0]).query)["xsec_token"] == ["ABtokenFromDb="]


def test_collect_material_without_token_does_not_open(rig):
    with pytest.raises(ChannelsError) as e:
        rig.client.collect_material(N1, False, None)
    assert str(e.value) == XB.NO_TOKEN_TEXT and rig.world.captured == []


def test_collect_material_new_note_without_comments_keeps_caption(rig):
    rig.client.tokens[N1] = TOKEN
    rig.world.state = note_state(comments=[], desc="新笔记正文")
    got = rig.client.collect_material(N1, False, None)
    assert got["caption"] == "新笔记正文" and got["comments"] == [] and "comments" not in got["used"]
    assert "热评 0 条" in got["note"]


def test_collect_material_no_comments_no_note_data_raises(rig):
    rig.client.tokens[N1] = TOKEN
    rig.world.state = None
    with pytest.raises(ChannelsError) as e:
        rig.client.collect_material(N1, False, None)
    assert str(e.value).startswith(XB.NO_COMMENTS_TEXT)


def test_note_404_is_gone(rig):
    rig.client.tokens[N1] = TOKEN
    rig.world.lands_on = "https://www.xiaohongshu.com/404?source=x&error_code=300031&error_msg=y"
    with pytest.raises(ChannelsError) as e:
        rig.client.collect_material(N1, False, None)
    assert str(e.value) == XB.NOTE_GONE_TEXT % "错误 300031" and not isinstance(e.value, AuthExpired)


# ---------------------------------------------------------------- send_comment（真发一级评论）

@pytest.fixture
def srig():
    r = Rig()
    r.client.tokens[N1] = TOKEN
    r.world.allow_actions = True
    r.world.state = note_state(comments=[comment("c1" * 12, "是夹子")])
    return r


def mine_state(cid="c9"):
    return note_state(comments=[comment(cid, "写得好 真的", uid=STATE["uid"]), comment("c1" * 12, "是夹子")])


def test_send_switch_is_on_and_probe_is_gone():
    assert XB.SEND_CONFIRMED is True
    assert not hasattr(XB, "SEND_PROBE_JS") and not hasattr(XB, "SEND_OFF_TEXT")
    assert not hasattr(XB.XiaohongshuBloggerClient, "_probe_only")


def test_send_js_only_targets_the_note_comment_bar():
    for js in (XB.BOX_JS, XB.INPUT_JS, XB.SEND_BTN_JS):
        assert ".engage-bar" in js and ".reply-content" in js            # 回复某人的框（有 .reply-content）不认
    assert ".not-active" in XB.BOX_JS and "#content-textarea.content-input" in XB.INPUT_JS
    assert "button.btn.submit" in XB.SEND_BTN_JS and "gray" in XB.SEND_READY_JS and "disabled" in XB.SEND_READY_JS
    assert "elementFromPoint" in XB.CLEAR_JS(XB.SEND_BTN_JS) and XB.SEND_BTN_JS in XB.CLEAR_JS(XB.SEND_BTN_JS)


def test_send_happy_path_sent(srig):
    srig.world.after_state = mine_state()
    got = srig.client.send_comment(N1, "  写得好\n真的 ")
    w = srig.world
    assert got["outcome"] == "sent" and got["detail"] == ""
    assert w.inserted == ["写得好 真的"]                                   # 换行换成空格、去首尾空白
    assert w.clicks == [XB.BOX_JS, XB.INPUT_JS]
    assert w.click_captures == [(XB.SEND_BTN_JS, [COMMENT_POST], XB.POST_WAIT)]
    assert got["note"].startswith("点发送后页面新调的接口：") and "comment/post" in got["note"]
    assert "写得好" not in got["note"]
    assert READBACK_DELAY in srig.sleeps and w.note_opens == 2
    assert all(u.startswith(XB.NOTE_URL + N1 + "?") for u, _ in w.captured)


def test_send_already_mine_not_sent(srig):
    srig.world.state = mine_state("c7")
    with pytest.raises(AlreadyReplied) as e:
        srig.client.send_comment(N1, "别的话")
    assert e.value.code == NOT_SENT and str(e.value) == "这篇笔记下已经有这个号的评论，这次没发"
    assert srig.world.clicks == [] and srig.world.inserted == [] and srig.world.click_captures == []


def test_send_same_text_already_there_not_sent(srig):
    srig.world.state = note_state(comments=[comment("c1" * 12, "写得好  真的")])     # 别人的号（或公开 id 不同）写的同样的字
    with pytest.raises(AlreadyReplied):
        srig.client.send_comment(N1, "写得好 真的")
    assert srig.world.clicks == []


def test_send_reads_identity_first_when_unknown(srig):
    srig.client.inner._uid = ""
    srig.world.after_state = mine_state()
    assert srig.client.send_comment(N1, "写得好 真的")["outcome"] == "sent"
    assert srig.world.captured[0][0] == NOTE_MANAGER and srig.client.inner._uid == STATE["uid"]


def test_send_no_comment_list_not_sent(srig):
    srig.world.state = {"user": {}, "note": {"noteDetailMap": {}}}
    with pytest.raises(ChannelsError) as e:
        srig.client.send_comment(N1, "写得好")
    assert e.value.code == NOT_SENT and str(e.value).startswith(XB.NO_COMMENTS_TEXT) and srig.world.clicks == []


def test_send_empty_text_not_sent_without_opening(srig):
    with pytest.raises(ChannelsError) as e:
        srig.client.send_comment(N1, " \n ")
    assert e.value.code == NOT_SENT and srig.world.captured == []


def test_send_draft_in_box_not_sent(srig):
    srig.world.draft = "旧草稿"
    with pytest.raises(ChannelsError) as e:
        srig.client.send_comment(N1, "写得好")
    assert e.value.code == NOT_SENT and str(e.value) == "评论框里原来就有字，这次没发"
    assert srig.world.inserted == [] and srig.world.click_captures == []


def test_send_text_mismatch_not_sent(srig):
    srig.world.mangle = "写得"
    with pytest.raises(ChannelsError) as e:
        srig.client.send_comment(N1, "写得好")
    assert e.value.code == NOT_SENT and str(e.value) == "评论框里的文字和要发的不一致，这次没发"
    assert srig.world.inserted == ["写得好"] and srig.world.click_captures == []


def test_send_nbsp_in_box_still_matches(srig):
    srig.world.mangle = "写得好\xa0真的\n"
    srig.world.after_state = mine_state()
    assert srig.client.send_comment(N1, "写得好 真的")["outcome"] == "sent"


@pytest.mark.parametrize("what", ["box", "input"])
def test_send_box_or_input_missing_not_sent(srig, what):
    srig.world.present[XB.BOX_JS if what == "box" else XB.INPUT_JS] = False
    with pytest.raises(ChannelsError) as e:
        srig.client.send_comment(N1, "写得好")
    assert e.value.code == NOT_SENT and srig.world.click_captures == []


@pytest.mark.parametrize("how", ["covered", "gray"])
def test_send_button_covered_not_sent(srig, how):
    if how == "covered":
        srig.world.clear = False
    else:
        srig.world.ready = False
    with pytest.raises(ChannelsError) as e:
        srig.client.send_comment(N1, "写得好")
    assert e.value.code == NOT_SENT and str(e.value) == "文字输进去了，但「发送」一直点不了，这次没发"
    assert srig.world.click_captures == [] and srig.world.pressed is False


def test_send_button_gone_not_sent(srig):
    srig.world.post = None
    with pytest.raises(ChannelsError) as e:
        srig.client.send_comment(N1, "写得好")
    assert e.value.code == NOT_SENT and str(e.value) == "「发送」按钮不见了，没有点下去，这次没发"
    assert not isinstance(e.value, NeedsManualCheck)


def test_send_button_gone_clears_pressed_flag(srig, monkeypatch):
    tabs = []
    real = srig.client.inner._browser

    from contextlib import contextmanager

    @contextmanager
    def spy(**k):
        with real(**k) as tab:
            tabs.append(tab)
            yield tab

    monkeypatch.setattr(srig.client.inner, "_browser", spy)
    srig.world.post = None
    with pytest.raises(ChannelsError):
        srig.client.send_comment(N1, "写得好")
    assert tabs[0].pressed_send is False


def test_send_rejected_code(srig):
    srig.world.post = [hit({"code": -1, "msg": "x"}, COMMENT_POST)]
    with pytest.raises(ChannelsError) as e:
        srig.client.send_comment(N1, "写得好")
    assert e.value.code == -1 and not isinstance(e.value, NeedsManualCheck)


def test_send_risk_code(srig):
    srig.world.post = [hit("{}", COMMENT_POST, status=461)]
    with pytest.raises(RiskControl):
        srig.client.send_comment(N1, "写得好")
    srig2 = Rig()
    srig2.client.tokens[N1] = TOKEN
    srig2.world.allow_actions = True
    srig2.world.state = note_state(comments=[comment("c1" * 12, "是夹子")])
    srig2.world.post = [hit({"code": 300011, "msg": "验证"}, COMMENT_POST)]
    with pytest.raises(RiskControl):
        srig2.client.send_comment(N1, "写得好")


@pytest.mark.parametrize("post", [[], [hit("不是 JSON", COMMENT_POST)], [hit({"msg": "没 code"}, COMMENT_POST)],
                                  [hit({"code": 0, "data": {}}, COMMENT_POST)], [hit({"code": 0}, COMMENT_POST, status=502)]])
def test_send_no_response_needs_manual_check(srig, post):
    srig.world.post = post
    with pytest.raises(NeedsManualCheck) as e:
        srig.client.send_comment(N1, "写得好")
    assert e.value.code != NOT_SENT


def test_send_browser_error_while_pressing_needs_manual_check(srig):
    srig.world.post_error = BrowserError("断了")
    with pytest.raises(NeedsManualCheck):
        srig.client.send_comment(N1, "写得好")


def test_send_readback_missing_is_unverified(srig):
    got = srig.client.send_comment(N1, "写得好")                          # 回读的评论里没有 c9
    assert got["outcome"] == "sent_unverified"
    assert got["detail"] == "小红书回了发表成功，但重新打开没看到这条评论，请到小红书里查看"
    assert got["note"].startswith("点发送后页面新调的接口：")


@pytest.mark.parametrize("error", [AuthExpired("登录失效"), CaptchaError(), BrowserError("断了"), ChannelsError("打不开"),
                                   RuntimeError("意外")])
def test_send_readback_error_is_unverified(srig, error):
    srig.world.readback_error = error
    got = srig.client.send_comment(N1, "写得好")
    assert got["outcome"] == "sent_unverified" and "写得好" not in got["detail"]


@pytest.mark.parametrize("oid,want", [("", XB.NO_ID_TEXT), ("abc", XB.BAD_ID_TEXT), (N1, XB.NO_TOKEN_TEXT + "，这次没发")])
def test_send_bad_id_or_no_token_not_sent_without_opening(rig, oid, want):
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment(oid, "写得好")
    assert str(e.value) == want and e.value.code == NOT_SENT and rig.world.captured == []


def test_send_note_gone_is_not_sent(rig):
    rig.world.lands_on = "https://www.xiaohongshu.com/404?error_code=300031"
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment(N1, "写得好", nonce_id=TOKEN)
    assert e.value.code == NOT_SENT and "错误 300031" in str(e.value)


def test_send_captcha_and_busy(rig):
    rig.client.tokens[N1] = TOKEN
    rig.world.captcha = True
    with pytest.raises(CaptchaError):
        rig.client.send_comment(N1, "写得好")
    r2 = Rig()
    r2.client.tokens[N1] = TOKEN
    r2.pool.busy = True
    with pytest.raises(BrowserBusyError) as e:
        r2.client.send_comment(N1, "写得好")
    assert e.value.code == NOT_SENT


def test_send_login_lost_is_auth_expired(rig):
    rig.client.tokens[N1] = TOKEN
    rig.world.lands_on = "https://www.xiaohongshu.com/login?redirectPath=x"
    rig.world.identity = {"code": 0, "data": {"userId": ""}}
    with pytest.raises(AuthExpired):
        rig.client.send_comment(N1, "写得好")


def test_pick_note_media_upgrades_http_xhscdn_only():
    note = {"type": "normal", "imageList": [{"urlDefault": "http://sns-webpic-qc.xhscdn.com/a"},
                                            {"urlDefault": "http://ci.xiaohongshu.com/b"},
                                            {"urlDefault": "http://xhscdn.com.evil.cn/c"}]}
    media, _, _ = XB.pick_note_media(note)
    assert media.image_urls == ["https://sns-webpic-qc.xhscdn.com/a"]


def test_pick_note_media_video_http_upgraded():
    note = {"type": "video", "imageList": [{"urlDefault": "http://sns-webpic-qc.xhscdn.com/cover"}],
            "video": {"media": {"stream": {"h264": [{"masterUrl": "http://sns-video-bd.xhscdn.com/v.mp4"}]}}}}
    media, kind, _ = XB.pick_note_media(note)
    assert kind == "video" and media.video_url == "https://sns-video-bd.xhscdn.com/v.mp4"
    assert media.cover_url == "https://sns-webpic-qc.xhscdn.com/cover"
