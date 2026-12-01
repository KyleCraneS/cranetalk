"""B站客户端（sph_reply/platforms/bilibili.py）的映射函数。

样本来自 tests/fixtures/platforms/bilibili-*.json（真页面采样后去敏，字符串是占位符，只有键名、类型、结构是真的）。
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from sph_reply.browser.pool import BrowserBusy
from sph_reply.browser.cdp import BrowserError
from sph_reply.client import (AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, IncompleteReplies,
                              NeedsManualCheck, RepliesUnreadable, RiskControl)
from sph_reply.platforms.bilibili import (ARCHIVES, FEED_SPACE, MEMBER_HOME, UPLOAD_MANAGER, BilibiliClient, emotes_of,
                                          ip_of, map_archive, map_comment, map_dynamic, reply_text, split_export, ADD_JS,
                                          add_js)
from sph_reply.platforms.douyin import NOT_SENT

FIX = Path(__file__).resolve().parent / "fixtures" / "platforms"
FEED = "/x/polymer/web-dynamic/v1/feed/space"


def fx(name):
    return json.loads((FIX / f"bilibili-{name}.json").read_text(encoding="utf-8"))


def dyn(kind, comment_type=17, oid="555", text="正文"):
    """手写一条动态。"""
    return {"type": kind, "id_str": "9001",
            "basic": {"comment_type": comment_type, "comment_id_str": oid},
            "modules": {"module_author": {"pub_ts": 1700000000},
                        "module_dynamic": {"desc": {"text": text}},
                        "module_stat": {"comment": {"count": 3}, "like": {"count": 4}, "forward": {"count": 5}}}}


def test_split_export_parses_type_and_oid():
    assert split_export("1:170001") == (1, "170001")
    assert split_export("17:1234567890123456789") == (17, "1234567890123456789")
    for bad in ("x", "1:", ":5", "a:5"):
        with pytest.raises(ChannelsError) as err:
            split_export(bad)
        assert err.value.code == NOT_SENT


def test_map_archive_builds_video_post():
    raw = {"Archive": {"aid": 170001, "bvid": "BV1x", "title": "标题", "cover": "https://i0.hdslb.com/c.jpg",
                       "ctime": 1700000000},
           "stat": {"reply": 7, "like": 2, "favorite": 3, "share": 4, "view": 5}}
    post = map_archive(raw)
    assert post["exportId"] == "1:170001"
    assert post["commentCount"] == 7
    assert post["link"].endswith("/video/BV1x")
    assert post["createTime"] == 1700000000
    assert post["desc"] == {"description": "标题", "media": [{"coverUrl": "https://i0.hdslb.com/c.jpg"}]}
    assert (post["likeCount"], post["favCount"], post["forwardCount"], post["readCount"]) == (2, 3, 4, 5)
    assert map_archive({}) is None


def test_map_dynamic_keeps_only_draw_word_forward():
    for kind, ctype in (("DYNAMIC_TYPE_DRAW", 11), ("DYNAMIC_TYPE_WORD", 17), ("DYNAMIC_TYPE_FORWARD", 17)):
        post = map_dynamic(dyn(kind, ctype))
        assert post["exportId"] == f"{ctype}:555"
        assert post["commentCount"] == 3
        assert post["link"] == "https://t.bilibili.com/9001"
        assert post["createTime"] == 1700000000
        assert (post["likeCount"], post["forwardCount"], post["favCount"], post["readCount"]) == (4, 5, 0, 0)
    for kind in ("DYNAMIC_TYPE_AV", "DYNAMIC_TYPE_ARTICLE", "DYNAMIC_TYPE_LIVE_RCMD"):
        assert map_dynamic(dyn(kind)) is None
    assert map_dynamic(dyn("DYNAMIC_TYPE_FORWARD", comment_type=0)) is None
    assert map_dynamic(dyn("DYNAMIC_TYPE_FORWARD", oid="")) is None
    assert map_dynamic(dyn("DYNAMIC_TYPE_WORD", text="字" * 40))["desc"]["description"] == "字" * 30
    assert map_dynamic(dyn("DYNAMIC_TYPE_WORD", text=""))["desc"]["description"] == "动态"


def test_map_dynamic_matches_the_real_sample():
    rec = next(r for r in fx("posts")["requests"] if r["request"]["path"] == FEED)
    item = dict(rec["body"]["data"]["items"][0])
    assert map_dynamic(item) is None          # 样本里 type 已去敏成占位符，不在白名单
    post = map_dynamic(dict(item, type="DYNAMIC_TYPE_FORWARD"))
    assert post is not None and post["exportId"].startswith("17:")


def test_map_comment_fields_from_the_real_sample():
    row = map_comment(fx("comments")["requests"][0]["body"]["data"]["replies"][0])
    assert row["commentId"]
    assert isinstance(row["replyCount"], int)
    assert not row["ipLocation"].startswith("IP属地")
    assert isinstance(row["levelTwoComment"], list)


def test_map_comment_marks_self_and_targets():
    top = {"rpid_str": "9", "root_str": "0", "parent_str": "0", "dialog_str": "0", "mid": 77, "mid_str": "77",
           "member": {"uname": "我", "avatar": "https://i0.hdslb.com/a.png"}, "content": {"message": "好"},
           "ctime": 1700000000, "like": 2, "rcount": 1, "up_action": {"reply": True},
           "replies": [{"rpid_str": "10", "root_str": "9", "parent_str": "10", "dialog_str": "10", "mid": 5,
                        "member": {"uname": "他"}, "content": {"message": "嗯"}, "rcount": 0}]}
    row = map_comment(top, self_uid="77")
    assert row["isAuthor"] is True and row["username"] == "77"
    assert row["rootCommentId"] == row["targetCommentId"] == row["dialogCommentId"] == ""
    assert row["upReplied"] is True
    assert (row["commentNickname"], row["commentContent"], row["commentLikeCount"]) == ("我", "好", 2)
    sub = row["levelTwoComment"][0]
    assert (sub["rootCommentId"], sub["targetCommentId"], sub["dialogCommentId"]) == ("9", "10", "10")
    assert sub["isAuthor"] is False and sub["username"] == "5" and sub["upReplied"] is False
    assert map_comment(top)["isAuthor"] is False
    # 乱七八糟的子对象不抛错
    odd = map_comment({"rpid_str": "1", "member": 5, "content": "x", "reply_control": [], "replies": [3, None]})
    assert odd["commentId"] == "1" and odd["levelTwoComment"] == [] and odd["emotes"] == {}


def test_ip_of_strips_prefix_and_rejects_odd_values():
    assert ip_of({"location": "IP属地：广东"}) == "广东"
    assert ip_of({}) == "" and ip_of(None) == "" and ip_of({"location": 5}) == ""
    assert ip_of({"location": "IP属地：" + "字" * 13}) == ""


def test_emotes_of_keeps_only_https_hdslb_and_caps_at_50():
    good = "https://i0.hdslb.com/bfs/emote/a.png"
    emote = {"[好]": {"url": good},
             "[http]": {"url": "http://i0.hdslb.com/bfs/emote/a.png"},
             "[evil]": {"url": "https://evil.com/a.png"},
             "[js]": {"url": "javascript:alert(1)"},
             "无括号": {"url": good},
             "[空]": {}}
    assert emotes_of({"emote": emote}) == {"[好]": good}
    many = {f"[e{i}]": {"url": good} for i in range(60)}
    assert len(emotes_of({"emote": many})) == 50
    assert emotes_of(None) == {} and emotes_of({"emote": "x"}) == {}


# ---------------------------------------------------------------- BilibiliClient 读的一半（假浏览器，不联网）

MID = "77"
STATE = {"cookies": [{"name": "SESSDATA", "value": "s3cret", "domain": ".bilibili.com", "path": "/"}],
         "profile": "acct-bilibili-test", "uid": MID, "nickname": "我的号"}
REPLY, REPLY_REPLY, NAV = "/x/v2/reply", "/x/v2/reply/reply", "/x/web-interface/nav"
SPACE_DYNAMIC = f"https://space.bilibili.com/{MID}/dynamic"
PASSPORT = "https://passport.bilibili.com/login"


def ok(data):
    return {"status": 200, "text": json.dumps({"code": 0, "message": "0", "data": data}, ensure_ascii=False)}


def failure(code, status=200):
    return {"status": status, "text": json.dumps({"code": code, "message": "平台原文"}, ensure_ascii=False)}


def hit(path, body, status=200):
    return {"url": "https://api.bilibili.com" + path + "?x=1", "status": status,
            "text": body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)}


def raw_reply(rpid, mid="5", root="0", parent="0", rcount=0, up=False, replies=None):
    return {"rpid_str": str(rpid), "mid_str": str(mid), "root_str": str(root), "parent_str": str(parent),
            "dialog_str": "0", "member": {"uname": f"u{mid}"}, "content": {"message": f"内容{rpid}"},
            "ctime": 1700000000, "like": 0, "rcount": rcount, "up_action": {"reply": up}, "replies": replies or []}


class FakePage:
    def __init__(self, world):
        self.world = world

    def fetch(self, url, method="GET", body=None, headers=None):
        parts = urlsplit(url)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        self.world.fetches.append((parts.path, query))
        preset = self.world.api.get(parts.path)
        return preset(query) if callable(preset) else preset

    def evaluate(self, expr, await_promise=False):
        """发评论的 JS：不真的跑，只取出嵌在里面的参数（/*ARGS*/ 和 /*END*/ 之间的 JSON）。"""
        w = self.world
        w.evals.append(expr)
        if w.eval_error is not None:
            raise w.eval_error
        args = json.loads(expr.split("/*ARGS*/", 1)[1].split("/*END*/", 1)[0])
        w.sent.append(args)
        return w.add(args) if callable(w.add) else w.add

    def capture(self, url, paths, wait_seconds=15):
        self.world.location = url
        self.world.captures.append(url)
        return [h for h in self.world.cap.get(url, []) if urlsplit(h["url"]).path in paths]

    def goto(self, url, wait_seconds=6):
        self.world.location = self.world.goto_lands_on or url
        self.world.gotos.append(url)

    def url(self):
        return self.world.location

    def cookies(self):
        return []


class FakePool:
    profile_root = Path("C:/nonexistent-profiles")

    def __init__(self, world):
        self.world = world
        self.keys = []
        self.busy = False

    @contextmanager
    def page(self, key, profile, cookies=None):
        if self.busy:
            raise BrowserBusy("忙")
        self.keys.append((key, Path(profile).name))
        yield FakePage(self.world)

    def close(self, key):
        pass


class World:
    def __init__(self):
        self.api, self.cap = {}, {}
        self.fetches, self.captures, self.gotos = [], [], []
        self.evals, self.sent, self.add, self.eval_error = [], [], None, None
        self.location = "about:blank"
        self.goto_lands_on = ""         # 不为空：goto 之后页面实际停在这里（例如被带去登录页）


class Rig:
    """一个号主 mid=77 的客户端；时钟不走，sleep 只记录，rand 取下限。"""

    def __init__(self, state=STATE, cfg=None, comment_pages=None):
        self.world = World()
        self.pool = FakePool(self.world)
        self.sleeps, self.rands, self.now = [], [], [0.0]
        self.client = BilibiliClient(self.pool, sleep=self.sleeps.append, clock=lambda: self.now[0],
                                     rand=lambda a, b: (self.rands.append((a, b)), float(a))[1])
        self.client.import_session(dict(state))
        config = dict(cfg or {})
        if comment_pages is not None:
            config["sync"] = dict(config.get("sync") or {}, comment_pages=comment_pages)
        self.client.configure(config)

    def calls(self, path):
        return [q for p, q in self.world.fetches if p == path]


def paged(rows_by_page, count):
    """x/v2/reply、x/v2/reply/reply 的假接口：按 pn 给 rows_by_page[pn-1]，page.count 是 count。"""
    def handler(query):
        pn = int(query["pn"])
        rows = rows_by_page[pn - 1] if pn <= len(rows_by_page) else []
        return ok({"page": {"num": pn, "size": 20, "count": count}, "replies": rows})
    return handler


def sub_rows(first, n, mid="5", root="9"):
    return [raw_reply(first + i, mid=mid, root=root, parent=root) for i in range(n)]


def test_list_posts_merges_videos_and_whitelisted_dynamics():
    rig = Rig()
    video = {"Archive": {"aid": 170001, "bvid": "BV1x", "title": "视频", "ctime": 1700000000}, "stat": {"reply": 3}}
    rig.world.cap[UPLOAD_MANAGER] = [hit(ARCHIVES, {"code": 0, "data": {"arc_audits": [video]}})]
    items = [{"type": "DYNAMIC_TYPE_DRAW", "id_str": "1", "basic": {"comment_type": 11, "comment_id_str": "555"},
              "modules": {}},
             {"type": "DYNAMIC_TYPE_AV", "id_str": "2", "basic": {"comment_type": 1, "comment_id_str": "666"},
              "modules": {}}]
    rig.world.cap[SPACE_DYNAMIC] = [hit(FEED_SPACE, {"code": 0, "data": {"items": items}})]
    posts = rig.client.list_posts()
    assert [p["exportId"] for p in posts] == ["1:170001", "11:555"]
    assert posts[0]["commentCount"] == 3
    assert rig.world.captures == [UPLOAD_MANAGER, SPACE_DYNAMIC]
    assert (3, 8) in rig.rands and rig.sleeps and all(3 <= s <= 8 for s in rig.sleeps)
    assert rig.pool.keys[0] == (f"bilibili:{STATE['profile']}", STATE["profile"])
    assert len(rig.client.list_posts(page_size=1)) == 1


def test_list_posts_keeps_the_side_that_was_read():
    rig = Rig()
    video = {"Archive": {"aid": 170001, "bvid": "BV1x"}, "stat": {}}
    rig.world.cap[UPLOAD_MANAGER] = [hit(ARCHIVES, {"code": 0, "data": {"arc_audits": [video]}})]
    assert [p["exportId"] for p in rig.client.list_posts()] == ["1:170001"]      # 动态页没发 FEED_SPACE
    rig.world.cap.clear()
    with pytest.raises(ChannelsError):
        rig.client.list_posts()


def test_list_comments_reads_up_to_comment_pages_pages():
    rig = Rig(comment_pages=2)
    rig.world.api[REPLY] = paged([[raw_reply(100 * pn + i) for i in range(20)] for pn in (1, 2, 3)], count=100)
    comments = rig.client.list_comments("1:170001")
    assert len(comments) == 40
    calls = rig.calls(REPLY)
    assert [q["pn"] for q in calls] == ["1", "2"]
    assert (calls[0]["type"], calls[0]["oid"], calls[0]["ps"], calls[0]["sort"], calls[0]["nohot"]) == \
        ("1", "170001", "20", "0", "1")
    assert (2, 4) in rig.rands and [s for s in rig.sleeps if 2 <= s <= 4] == [2.0]
    assert rig.world.fetches[0][0] == REPLY                      # 不用先 list_posts，也不用先读身份


def test_list_comments_stops_on_a_short_page():
    rig = Rig(comment_pages=3)
    rig.world.api[REPLY] = paged([[raw_reply(i) for i in range(5)]], count=100)
    assert len(rig.client.list_comments("1:170001")) == 5
    assert len(rig.calls(REPLY)) == 1


def test_up_replied_without_visible_owner_reply_makes_count_unknown():
    rig = Rig()
    rows = [raw_reply(9, rcount=3, up=True, replies=[raw_reply(11, root=9, parent=9)]),       # 号主回过但预览里看不到
            raw_reply(10, rcount=1, up=True, replies=[raw_reply(12, mid=MID, root=10, parent=10)]),  # 预览里就有号主
            raw_reply(13, rcount=1, replies=[raw_reply(14, root=13, parent=13)]),            # 预览够数
            raw_reply(15, rcount=0, up=True)]                                                # 标了回过，回复数却是 0
    rig.world.api[REPLY] = paged([rows], count=4)
    by_id = {c["commentId"]: c for c in rig.client.list_comments("1:170001")}
    assert by_id["9"]["replyCount"] == 3 and "repliesRead" not in by_id["9"]
    assert by_id["10"]["replyCount"] == 1 and by_id["10"]["repliesRead"] is True
    assert by_id["13"]["repliesRead"] is True
    assert by_id["15"]["replyCount"] is None and "repliesRead" not in by_id["15"]


def test_switch_on_thread_that_hit_the_page_cap_is_not_marked_read():
    rig = Rig(cfg={"sync": {"reply_sub_comments": True}}, comment_pages=2)
    rig.world.api[REPLY] = paged([[raw_reply(9, rcount=40, replies=sub_rows(1, 3))]], count=1)
    rig.world.api[REPLY_REPLY] = paged([sub_rows(100, 20), sub_rows(200, 20), sub_rows(300, 5)], count=45)
    comments = rig.client.list_comments("1:170001")
    top, rows = comments[0], comments[1:]
    assert "repliesRead" not in top and len(rows) == 40
    assert all(r["replyCount"] is None and "repliesRead" not in r for r in rows)


def test_service_flags_unreadable_threads_and_passes_fully_read_ones():
    from sph_reply import service
    from sph_reply.config import load_config
    now = 1700000000 + 100
    kw = dict(nick="我的号", user=MID, strict=False, now=now, platform="bilibili")

    def classify(comment):
        return service.classify_comment(load_config(), comment, **kw)[0]

    rig = Rig(cfg={"sync": {"reply_sub_comments": True}})
    rows = [raw_reply(9, rcount=3, up=True, replies=[raw_reply(11, root=9, parent=9)]),      # (a) 号主回过但看不到
            raw_reply(20, rcount=1, replies=[raw_reply(21, root=20, parent=20)])]            # 读全、没号主、没标回过
    rig.world.api[REPLY] = paged([rows], count=2)
    rig.world.api[REPLY_REPLY] = lambda q: ok({"page": {"count": 3}, "replies": [
        raw_reply(11, root=9, parent=9), raw_reply(12, root=9, parent=9)]}) if q["root"] == "9" else         ok({"page": {"count": 1}, "replies": [raw_reply(21, root=20, parent=20)]})
    comments = {c["commentId"]: c for c in rig.client.list_comments("1:170001")}
    assert comments["9"]["replyCount"] == 3 and classify(comments["9"]) == "flagged"
    assert classify(comments["20"]) == "pending"
    # (b) 没读完的一串里别人写的行：replyCount 为 None
    capped = Rig(cfg={"sync": {"reply_sub_comments": True}}, comment_pages=1)
    capped.world.api[REPLY] = paged([[raw_reply(9, rcount=40, replies=sub_rows(1, 3))]], count=1)
    capped.world.api[REPLY_REPLY] = paged([sub_rows(100, 20), sub_rows(200, 20)], count=40)
    got = capped.client.list_comments("1:170001")
    sub_row = next(c for c in got if c["rootCommentId"] == "9")
    assert sub_row["replyCount"] is None and classify(sub_row) == "flagged"
    assert classify(got[0]) == "flagged"


def test_list_replies_reads_all_pages_or_raises_incomplete():
    rig = Rig(comment_pages=2)
    rig.world.api[REPLY] = paged([[raw_reply(9, rcount=40, replies=sub_rows(1, 3))]], count=1)
    rig.client.list_comments("1:170001")
    rig.world.api[REPLY_REPLY] = paged([sub_rows(100, 20), sub_rows(200, 20)], count=40)
    replies = rig.client.list_replies("9", 40)
    assert len(replies) == 40
    first = rig.calls(REPLY_REPLY)[0]
    assert (first["type"], first["oid"], first["root"], first["ps"], first["pn"]) == ("1", "170001", "9", "20", "1")
    rig.client.configure({"sync": {"comment_pages": 1}})
    rig.world.api[REPLY_REPLY] = paged([sub_rows(100, 20), sub_rows(200, 20), sub_rows(300, 5)], count=45)
    before = len(rig.calls(REPLY_REPLY))
    with pytest.raises(IncompleteReplies) as err:
        rig.client.list_replies("9", 45)
    assert len(err.value.replies) == 20 and err.value.code is None
    assert len(rig.calls(REPLY_REPLY)) - before == 1                 # 只翻 comment_pages 页


def test_list_replies_for_unknown_comment_does_not_open_a_page():
    rig = Rig()
    with pytest.raises(IncompleteReplies) as err:
        rig.client.list_replies("404", 3)
    assert err.value.replies == [] and rig.pool.keys == []


def test_list_replies_raises_when_up_replied_but_no_owner_reply():
    rig = Rig()
    rig.world.api[REPLY] = paged([[raw_reply(9, rcount=2, up=True, replies=sub_rows(1, 1))]], count=1)
    rig.client.list_comments("1:170001")
    rig.world.api[REPLY_REPLY] = paged([sub_rows(1, 2)], count=2)
    with pytest.raises(IncompleteReplies, match="UP 主回过") as err:
        rig.client.list_replies("9", 2)
    assert len(err.value.replies) == 2
    rig.world.api[REPLY_REPLY] = paged([sub_rows(1, 1) + [raw_reply(3, mid=MID, root=9, parent=9)]], count=2)
    assert len(rig.client.list_replies("9", 2)) == 2                 # 读全且看到号主：照常返回


def test_sub_comment_rows_when_switch_on():
    rig = Rig(cfg={"sync": {"reply_sub_comments": True}})
    preview = [raw_reply(11, mid="5", root=9, parent=9)]
    rig.world.api[REPLY] = paged([[raw_reply(9, rcount=3, replies=preview)]], count=1)
    rig.world.api[REPLY_REPLY] = paged([[raw_reply(11, mid="5", root=9, parent=9),
                                          raw_reply(12, mid=MID, root=9, parent=11),
                                          raw_reply(13, mid="6", root=9, parent=11)]], count=3)
    comments = rig.client.list_comments("1:170001")
    assert [c["commentId"] for c in comments] == ["9", "11", "13"]       # 号主自己写的 12 不成行
    top, row11, row13 = comments
    assert top["repliesRead"] is True and top["replyCount"] == 3
    assert (row11["rootCommentId"], row11["targetCommentId"]) == ("9", "9")
    assert (row13["rootCommentId"], row13["targetCommentId"]) == ("9", "11")
    assert [r["commentId"] for r in row11["levelTwoComment"]] == ["12", "13"]    # 回的正是 11 的
    assert [r["commentId"] for r in row13["levelTwoComment"]] == []
    assert rig.calls(REPLY_REPLY)[0]["root"] == "9"
    off = Rig()
    off.world.api[REPLY] = rig.world.api[REPLY]
    assert [c["commentId"] for c in off.client.list_comments("1:170001")] == ["9"]


@pytest.mark.parametrize("preset, error, code", [
    ({"status": 412, "text": "<html>被拦截</html>"}, RiskControl, 412),
    (failure(-352), RiskControl, -352),
    (failure(-412), RiskControl, -412),
    (failure(12015), RiskControl, 12015),
    (failure(-101), AuthExpired, None),
    (failure(12002), ChannelsError, None),
    ({"status": 500, "text": "oops"}, ChannelsError, None),
])
def test_read_errors_are_classified(preset, error, code):
    rig = Rig()
    rig.world.api[REPLY] = preset
    with pytest.raises(error) as err:
        rig.client.list_comments("1:170001")
    assert type(err.value).__name__ == error.__name__ or error is ChannelsError
    if error is RiskControl:
        assert err.value.code == code
    if error is ChannelsError:
        assert err.value.code is None


def test_api_error_carries_bili_code():
    rig = Rig()
    rig.world.api[REPLY] = failure(12002)
    with pytest.raises(ChannelsError) as err:
        rig.client.list_comments("1:170001")
    assert err.value.code is None and err.value.bili_code == 12002 and "平台原文" in str(err.value)


def test_identity_mismatch_is_auth_expired():
    rig = Rig()
    rig.world.api[NAV] = ok({"isLogin": True, "mid": 99, "uname": "别人"})
    with pytest.raises(AuthExpired, match="另一个B站号"):
        rig.client.check_login()
    rig.world.api[NAV] = ok({"isLogin": False})
    with pytest.raises(AuthExpired, match="登录已失效"):
        rig.client.check_login()
    rig.world.api[NAV] = ok({"isLogin": True, "mid": int(MID), "uname": "新昵称"})
    rig.client.check_login()
    assert rig.client.nickname == "新昵称" and rig.client.finder_username == MID
    rig.world.api[NAV] = {"status": 412, "text": "<html></html>"}
    rig.client.check_login()                                            # 风控说明号还登着，check_login 不抛


def test_unknown_mid_is_read_before_list_posts():
    rig = Rig(state={"cookies": [], "profile": "p1", "nickname": "x"})
    rig.world.api[NAV] = ok({"isLogin": True, "mid": 88, "uname": "我"})
    rig.world.cap[UPLOAD_MANAGER] = [hit(ARCHIVES, {"code": 0, "data": {"arc_audits": []}})]
    rig.world.cap["https://space.bilibili.com/88/dynamic"] = [hit(FEED_SPACE, {"code": 0, "data": {"items": []}})]
    assert rig.client.list_posts() == []
    assert rig.client.export_session()["uid"] == "88"
    assert rig.client.export_session()["profile"] == "p1"


def test_ping_skips_within_600_seconds():
    rig = Rig()
    rig.world.api[NAV] = ok({"isLogin": True, "mid": int(MID), "uname": "我"})
    rig.client.check_login()
    opened = len(rig.pool.keys)
    rig.now[0] = 599
    rig.client.ping()
    assert len(rig.pool.keys) == opened
    rig.now[0] = 601
    rig.client.ping()
    assert len(rig.pool.keys) == opened + 1


def test_busy_browser_and_page_checks():
    rig = Rig()
    rig.pool.busy = True
    with pytest.raises(BrowserBusyError, match="浏览器正忙"):
        rig.client.list_comments("1:170001")
    rig.pool.busy = False
    rig.world.api[NAV] = ok({"isLogin": True, "mid": int(MID), "uname": "我"})
    rig.client.check_login()
    assert rig.world.gotos == [MEMBER_HOME]                              # 空白页：先打开 MEMBER_HOME
    rig.world.location = "https://www.bilibili.com/video/BV1x"
    rig.client.check_login()
    assert rig.world.gotos == [MEMBER_HOME]                              # 已经在 *.bilibili.com：不再打开
    rig.world.location = PASSPORT
    rig.world.goto_lands_on = PASSPORT
    with pytest.raises(AuthExpired, match="登录已失效"):
        rig.client.check_login()                                         # 打开后还停在登录页


# ---------------------------------------------------------------- 发回复（假页面，不真的发）

def sub_row(rpid, mid="5", root="9", parent=None, dialog="0"):
    row = raw_reply(rpid, mid=mid, root=root, parent=parent or root)
    row["dialog_str"] = str(dialog)
    return row


def reply_rig(before, add="auto", **kw):
    """REPLY_REPLY 回 before 里的行（分页）；add 为 "auto" 时发评论成功，新评论 rpid 500 落在这一串末尾。"""
    rig = Rig(**kw)
    rows = list(before)

    def serve(query):
        pages = [rows[i:i + 20] for i in range(0, len(rows), 20)] or [[]]
        return paged(pages, count=len(rows))(query)

    def accept(args):
        rows.append(sub_row(500, mid=MID, root=args["root"], parent=args["parent"]))
        return ok({"rpid": 500, "rpid_str": "500"})

    rig.world.api[REPLY_REPLY] = serve
    rig.world.add = accept if add == "auto" else add
    return rig


def top_comment(cid="9", **extra):
    return dict({"commentId": cid, "rootCommentId": "", "upReplied": False}, **extra)


def test_reply_posts_form_and_confirms_by_readback():
    rig = reply_rig(sub_rows(1, 3))
    rig.client.reply("1:170001", top_comment(), "谢谢\n支持")
    assert rig.world.sent == [{"type": 1, "oid": "170001", "root": "9", "parent": "9", "message": "谢谢 支持"}]
    assert 5.0 in rig.sleeps                                         # 回读前等 5 秒
    assert len(rig.world.evals) == 1                                 # 只发了一次
    assert rig.calls(REPLY_REPLY)[-1]["pn"] == "1"                    # 回读读的是 root 这串


def test_reply_to_sub_row_uses_root_and_parent():
    rig = reply_rig([sub_row(10, root="9"), sub_row(11, root="9")])
    rig.client.reply("1:170001", {"commentId": "10", "rootCommentId": "9"}, "好的")
    sent = rig.world.sent[0]
    assert (sent["root"], sent["parent"]) == ("9", "10")
    assert {q["root"] for q in rig.calls(REPLY_REPLY)} == {"9"}


def test_coordinates_come_from_export_id_with_empty_threads():
    rig = reply_rig([])
    assert rig.client._threads == {}
    rig.client.reply("17:123456789012345678", top_comment("42"), "hi")
    assert rig.world.sent[0]["type"] == 17 and rig.world.sent[0]["oid"] == "123456789012345678"
    first = rig.calls(REPLY_REPLY)[0]
    assert (first["type"], first["oid"], first["root"]) == ("17", "123456789012345678", "42")


def test_up_replied_flag_comes_from_threads_when_known():
    rig = reply_rig([])
    rig.client._threads["9"] = (1, "170001", [], True)               # 同步时记下：B站标了号主回过
    with pytest.raises(RepliesUnreadable) as err:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert err.value.code == NOT_SENT and rig.world.evals == []


def test_message_cannot_break_out_of_the_js():
    nasty = 'a"b\\c</script> d\n$e`f${g}\'h'
    rig = reply_rig([])
    rig.client.reply("1:170001", top_comment(), nasty)
    assert rig.world.sent[0]["message"] == nasty.replace("\n", " ").replace("\u2028", " ")   # 换行和 U+2028 都换成空格（原消息里的 U+2028 在这条测试里仍是原字符）
    expr = rig.world.evals[0]
    assert "</script>" not in expr and " " not in expr and "bili_jct" in expr
    assert expr.count("/*ARGS*/") == 1 and expr.count("/*END*/") == 1
    assert "SESSDATA" not in expr and "s3cret" not in expr


def test_owner_already_replied_is_not_sent():
    rig = reply_rig(sub_rows(1, 2) + [sub_row(3, mid=MID)])
    with pytest.raises(AlreadyReplied, match="已经回复过") as err:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert not isinstance(err.value, RepliesUnreadable)
    assert err.value.code == NOT_SENT and rig.world.evals == []


def test_visible_owner_reply_blocks_even_when_person_checked():
    rig = reply_rig([sub_row(3, mid=MID)])
    with pytest.raises(AlreadyReplied):
        rig.client.reply("1:170001", top_comment(), "hi", person_checked=True)
    assert rig.world.evals == []


def test_sub_row_owner_reply_by_dialog_counts():
    mine = sub_row(12, mid=MID, parent="11", dialog="10")            # 号主回了 11，但对话串是从 10 起的
    rig = reply_rig([sub_row(10), sub_row(11), mine])
    with pytest.raises(AlreadyReplied) as err:
        rig.client.reply("1:170001", {"commentId": "10", "rootCommentId": "9"}, "hi")
    assert err.value.code == NOT_SENT and rig.world.evals == []
    other = reply_rig([sub_row(10), sub_row(11), sub_row(12, mid=MID, parent="11", dialog="11")])
    other.client.reply("1:170001", {"commentId": "10", "rootCommentId": "9"}, "hi")   # 号主回的不是 10：照发
    assert other.world.sent[0]["parent"] == "10"
    by_parent = reply_rig([sub_row(10), sub_row(13, mid=MID, parent="10")])
    with pytest.raises(AlreadyReplied):
        by_parent.client.reply("1:170001", {"commentId": "10", "rootCommentId": "9"}, "hi")


def test_incomplete_thread_needs_person_check():
    full = sub_rows(1, 20) + sub_rows(21, 20)
    rig = reply_rig(full, comment_pages=1)
    with pytest.raises(RepliesUnreadable) as err:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert err.value.code == NOT_SENT and rig.world.evals == []
    again = reply_rig(full, comment_pages=1)
    again.client.reply("1:170001", top_comment(), "hi", person_checked=True)
    assert len(again.world.sent) == 1


def test_up_replied_but_owner_invisible_needs_person_check():
    rig = reply_rig(sub_rows(1, 2))
    with pytest.raises(RepliesUnreadable):
        rig.client.reply("1:170001", top_comment(upReplied=True), "hi")
    ok_rig = reply_rig(sub_rows(1, 2))
    ok_rig.client.reply("1:170001", top_comment(upReplied=True), "hi", person_checked=True)
    assert len(ok_rig.world.sent) == 1


def test_missing_csrf_is_not_sent():
    rig = reply_rig(sub_rows(1, 2), add={"status": 0, "error": "no-csrf"})
    with pytest.raises(ChannelsError, match="拿不到B站的登录凭据") as err:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert err.value.code == NOT_SENT
    assert len(rig.calls(REPLY_REPLY)) == 1 and 5.0 not in rig.sleeps    # 只有发送前复查，没有回读


@pytest.mark.parametrize("code", [12022, 12006, -404])
def test_deleted_comment_is_not_sent(code):
    rig = reply_rig([])
    rig.world.api[REPLY_REPLY] = failure(code)
    with pytest.raises(ChannelsError, match="B站上没找到这条评论，这次没发") as err:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert err.value.code == NOT_SENT and rig.world.evals == []


def test_other_precheck_api_error_is_not_sent_and_risk_propagates():
    rig = reply_rig([])
    rig.world.api[REPLY_REPLY] = failure(12002)
    with pytest.raises(ChannelsError) as err:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert err.value.code == NOT_SENT and rig.world.evals == []
    rig.world.api[REPLY_REPLY] = failure(-352)
    with pytest.raises(RiskControl):
        rig.client.reply("1:170001", top_comment(), "hi")
    rig.world.api[REPLY_REPLY] = failure(-101)
    with pytest.raises(AuthExpired):
        rig.client.reply("1:170001", top_comment(), "hi")
    assert rig.world.evals == []


@pytest.mark.parametrize("preset, error, code", [
    ({"status": 412, "text": "<html>拦了</html>"}, RiskControl, 412),
    (failure(-352), RiskControl, -352),
    (failure(-509), RiskControl, -509),
    (failure(12015), RiskControl, 12015),
    (failure(-102), RiskControl, -102),
    ({"status": 200, "text": json.dumps({"code": 12035, "message": "账号被禁言"}, ensure_ascii=False)},
     RiskControl, 12035),
    (failure(-101), AuthExpired, None),
    (failure(-111), AuthExpired, None),
    (failure(12051), ChannelsError, 12051),
    (failure(12002), ChannelsError, 12002),
    ({"status": 500, "text": "oops"}, NeedsManualCheck, None),
    ({"status": 200, "text": "<html>"}, NeedsManualCheck, None),
    (ok({}), NeedsManualCheck, None),
])
def test_send_error_codes(preset, error, code):
    rig = reply_rig(sub_rows(1, 2), add=preset)
    with pytest.raises(error) as err:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert type(err.value) is error
    if error in (RiskControl, ChannelsError):
        assert err.value.code == code
    if error is NeedsManualCheck:
        assert err.value.code is None and "B站" in str(err.value)
    assert len(rig.world.evals) == 1 and 5.0 not in rig.sleeps    # 发出后不重试，错误不回读


def test_platform_message_in_error_is_kept_short():
    long_text = json.dumps({"code": 12002, "message": "原" * 300}, ensure_ascii=False)
    rig = reply_rig([], add={"status": 200, "text": long_text})
    with pytest.raises(ChannelsError) as err:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert err.value.code == 12002 and len(str(err.value)) < 150


def test_readback_miss_is_needs_manual_check():
    rig = reply_rig(sub_rows(1, 2), add=ok({"rpid_str": "999"}))     # 号称成功，但回读里没有
    with pytest.raises(NeedsManualCheck, match="B站回了发送成功，但重新读这条评论的回复没看到") as err:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert err.value.code is None and len(rig.world.evals) == 1
    assert 5.0 in rig.sleeps


def test_readback_starts_at_the_last_page():
    rig = reply_rig(sub_rows(1, 20))                                 # 已满一页：新回复在第 2 页
    rig.client.reply("1:170001", top_comment(), "hi")
    pns = [q["pn"] for q in rig.calls(REPLY_REPLY)]
    assert pns == ["1", "2"]                                         # 复查读第 1 页（20 条读够了），回读直接读第 2 页
    miss = reply_rig(sub_rows(1, 20), add=ok({"rpid_str": "888"}))   # 找不到：往前最多 comment_pages 页
    with pytest.raises(NeedsManualCheck):
        miss.client.reply("1:170001", top_comment(), "hi")
    assert [q["pn"] for q in miss.calls(REPLY_REPLY)] == ["1", "2", "1"]


def test_readback_errors_are_needs_manual_check():
    for failing in (failure(-352), failure(-101), {"status": 412, "text": "<html>"}, failure(12022)):
        rig = reply_rig(sub_rows(1, 2))
        rig.world.add = lambda a, rig=rig, failing=failing: (rig.world.api.__setitem__(REPLY_REPLY, failing),
                                                              ok({"rpid_str": "500"}))[1]
        with pytest.raises(NeedsManualCheck, match="重新读这条评论的回复没看到"):
            rig.client.reply("1:170001", top_comment(), "hi")
        assert len(rig.world.evals) == 1


def test_browser_error_after_send_is_needs_manual_check():
    rig = reply_rig(sub_rows(1, 2))
    rig.world.eval_error = BrowserError("连接断了")
    with pytest.raises(NeedsManualCheck) as err:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert err.value.code is None and len(rig.world.evals) == 1


def test_browser_problems_before_send_are_not_sent():
    rig = reply_rig([])
    rig.pool.busy = True
    with pytest.raises(BrowserBusyError) as busy:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert busy.value.code == NOT_SENT
    rig.pool.busy = False
    rig.client.pool = None
    with pytest.raises(ChannelsError) as gone:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert gone.value.code == NOT_SENT


def test_reply_validates_before_any_browser_work():
    rig = reply_rig([])
    for bad_content, bad_comment, export in (("   ", top_comment(), "1:170001"),
                                             ("a" * 1001, top_comment(), "1:170001"),
                                             ("hi", {"commentId": ""}, "1:170001"),
                                             ("hi", top_comment(), "bad")):
        with pytest.raises(ChannelsError) as err:
            rig.client.reply(export, bad_comment, bad_content)
        assert err.value.code == NOT_SENT
    assert rig.pool.keys == []


def test_reply_text_limits():
    assert reply_text("a\nb") == "a b"
    assert reply_text("  a\r\nb  ") == "a b"
    assert reply_text("字" * 1000) == "字" * 1000
    for odd in ("\x0b", "\x0c", "\x85", "\u2028", "\u2029", "\xa0", "\u3000"):
        assert reply_text(f"a{odd}b") == "a b"                       # 各种换行、不换行空格都换成空格
    for bad in ("a" * 1001, "   ", "", None, "\n"):
        with pytest.raises(ChannelsError) as err:
            reply_text(bad)
        assert err.value.code == NOT_SENT


def test_unknown_mid_is_read_before_the_precheck_and_owner_reply_blocks():
    rig = reply_rig(sub_rows(1, 2) + [sub_row(3, mid="88")], state={"cookies": [], "profile": "p1", "nickname": "x"})
    rig.world.api[NAV] = ok({"isLogin": True, "mid": 88, "uname": "我"})
    with pytest.raises(AlreadyReplied) as err:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert err.value.code == NOT_SENT and rig.world.evals == []
    assert rig.world.fetches[0][0] == NAV                             # 先读身份，再复查


def test_unknown_mid_nav_errors_are_not_sent():
    rig = reply_rig([], state={"cookies": [], "profile": "p1", "nickname": "x"})
    rig.world.api[NAV] = failure(12002)
    with pytest.raises(ChannelsError) as err:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert err.value.code == NOT_SENT and rig.world.evals == []
    rig.world.api[NAV] = ok({"isLogin": False})
    with pytest.raises(AuthExpired):
        rig.client.reply("1:170001", top_comment(), "hi")
    rig.world.api[NAV] = {"status": 412, "text": "<html>"}
    with pytest.raises(RiskControl):
        rig.client.reply("1:170001", top_comment(), "hi")
    assert rig.world.evals == []
    ok_rig = reply_rig([], state={"cookies": [], "profile": "p1", "nickname": "x"})
    ok_rig.world.api[NAV] = ok({"isLogin": True, "mid": 88, "uname": "我"})
    ok_rig.client.reply("1:170001", top_comment(), "hi")              # 读到身份、没人回过：照发
    assert len(ok_rig.world.sent) == 1


def test_deleted_sub_row_is_not_sent():
    rig = reply_rig([sub_row(11), sub_row(12)])                       # 读全了，里面没有 10
    with pytest.raises(ChannelsError, match="B站上没找到这条评论，这次没发") as err:
        rig.client.reply("1:170001", {"commentId": "10", "rootCommentId": "9"}, "hi")
    assert err.value.code == NOT_SENT and rig.world.evals == []
    partial = reply_rig(sub_rows(1, 20) + sub_rows(21, 20), comment_pages=1)    # 没读全：走 RepliesUnreadable
    with pytest.raises(RepliesUnreadable):
        partial.client.reply("1:170001", {"commentId": "10", "rootCommentId": "9"}, "hi")


@pytest.mark.parametrize("code", [12022, 12006, -404])
def test_add_rejected_because_comment_is_gone_is_not_sent(code):
    rig = reply_rig(sub_rows(1, 2), add=failure(code))
    with pytest.raises(ChannelsError, match="B站上没找到这条评论，这次没发") as err:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert err.value.code == NOT_SENT and len(rig.world.evals) == 1


def test_unexpected_error_after_send_is_needs_manual_check(monkeypatch):
    rig = reply_rig(sub_rows(1, 2))

    def boom(got):
        raise KeyError("data")
    monkeypatch.setattr(BilibiliClient, "_judge_add", staticmethod(boom))
    with pytest.raises(NeedsManualCheck) as err:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert err.value.code is None and len(rig.world.evals) == 1 and 5.0 not in rig.sleeps


@pytest.mark.parametrize("bad", [{"status": 200, "text": '{"code": 0, "data": [1]}'},
                                 {"status": 200, "text": '{"code": 0, "data": null}'},
                                 {"status": 200, "text": '[1, 2]'}, "没有结构", None, 5])
def test_odd_add_responses_are_needs_manual_check(bad):
    rig = reply_rig(sub_rows(1, 2), add=bad)
    with pytest.raises(NeedsManualCheck):
        rig.client.reply("1:170001", top_comment(), "hi")
    assert len(rig.world.evals) == 1


def test_unexpected_error_in_readback_is_needs_manual_check(monkeypatch):
    rig = reply_rig(sub_rows(1, 2))
    real = BilibiliClient._api_get
    calls = []

    def flaky(self, tab, path, params):
        calls.append(1)
        if rig.world.evals:                                      # 发出之后读的那一页：抛意料之外的错
            raise KeyError("page")
        return real(self, tab, path, params)
    monkeypatch.setattr(BilibiliClient, "_api_get", flaky)
    with pytest.raises(NeedsManualCheck, match="重新读这条评论的回复没看到"):
        rig.client.reply("1:170001", top_comment(), "hi")
    assert len(rig.world.evals) == 1


def test_unexpected_error_in_the_evaluate_call_is_needs_manual_check():
    rig = reply_rig(sub_rows(1, 2))
    rig.world.eval_error = TypeError("意外")
    with pytest.raises(NeedsManualCheck):
        rig.client.reply("1:170001", top_comment(), "hi")
    assert len(rig.world.evals) == 1


def test_unexpected_error_before_send_is_left_alone(monkeypatch):
    rig = reply_rig(sub_rows(1, 2))
    monkeypatch.setattr(BilibiliClient, "_precheck", lambda *a, **k: (_ for _ in ()).throw(KeyError("x")))
    with pytest.raises(KeyError):                                # 发出前：明确没发，不包成 NeedsManualCheck
        rig.client.reply("1:170001", top_comment(), "hi")
    assert rig.world.evals == []


def test_service_marks_unexpected_error_after_send_as_unconfirmed(monkeypatch):
    from sph_reply import service
    from sph_reply.store import Storage
    now = 1700000000
    storage = Storage.sqlite()
    store = storage.view(storage.upsert_account("bilibili", MID, "我的号", "", now)[0])
    raw = {"commentId": "9", "rootCommentId": "", "upReplied": False}
    store.add(comment_id="9", export_id="1:170001", video_title="视频", nickname="u5", content="好", created_at=now,
              status="pending", reason="", raw=raw, seen_at=now)
    store.set_status("9", "sending", draft="谢谢", send_after=None)
    rig = reply_rig(sub_rows(1, 2))
    monkeypatch.setattr(BilibiliClient, "_judge_add", staticmethod(lambda got: {}["rpid"]))   # KeyError
    row = store.get("9")
    with pytest.raises(Exception) as err:
        service.send_claimed(rig.client, store, row, now)
    service.mark_failed(store, row, err.value, now)
    after = store.get("9")
    assert after["status"] == "failed" and after["reason"].startswith("结果未确认")
    assert service.needs_confirm(after) and "发送出错" not in after["reason"]
    assert len(rig.world.evals) == 1


# ---------------------------------------------------------------- 登记进共用文件（任务 4）

def test_bilibili_is_registered():
    from sph_reply.config import DEFAULT_PERSONAS, PLATFORM_DEFAULTS, PLATFORMS
    from sph_reply.platforms.caps import PLATFORM_CAPS, needs_browser
    from sph_reply.platforms.login import LOGIN_SPECS
    from sph_reply.platforms.probe import PROBE_PLATFORMS, SAMPLERS
    assert PLATFORMS["bilibili"] == "哔哩哔哩"
    caps = PLATFORM_CAPS["bilibili"]
    assert caps["page_based"] is True and needs_browser("bilibili")
    assert caps["thread_readback"] is False          # True 会让 service 把 replyCount=None 当 0、并下「没发出」结论
    assert caps["sub_comment_rows"] is True and caps["threaded_replies"] is True
    assert caps["reply_max_len"] == 1000 and caps["default_interval_seconds"] == 300
    assert caps["send_per_hour"] == 10 and tuple(caps["send_gap_seconds"]) == (60, 180)
    assert "bilibili" in LOGIN_SPECS and "bilibili" in PROBE_PLATFORMS and "bilibili" in SAMPLERS
    assert PLATFORM_DEFAULTS["bilibili"]["reply"]["mode"] == "review"
    assert PLATFORM_DEFAULTS["bilibili"]["limits"] == {"per_hour": 10, "min_delay_sec": 60, "max_delay_sec": 180}
    assert "UP主" in DEFAULT_PERSONAS["bilibili"]


def test_bilibili_login_spec_values():
    import re
    from sph_reply.platforms.login import LOGIN_SPECS
    spec = LOGIN_SPECS["bilibili"]
    assert spec["url"].startswith("https://passport.bilibili.com/login?gourl=")
    assert spec["home_url"] == MEMBER_HOME
    for url in ("https://member.bilibili.com/platform/home", "https://www.bilibili.com/", "https://space.bilibili.com/1"):
        assert re.search(spec["home_re"], url)
    assert not re.search(spec["home_re"], "https://passport.bilibili.com/login")


def test_account_manager_builds_bilibili_client():
    from sph_reply.accounts import AccountManager, ActionError

    def refuse(platform):
        raise ActionError("这个平台即将支持")

    m = AccountManager.__new__(AccountManager)
    pool = object()
    m.client_factory, m.pool = refuse, pool
    client = m._client("bilibili", dict(STATE, profile="acct-bilibili-test", uid="12345", nickname="我的号"))
    assert isinstance(client, BilibiliClient) and client.pool is pool
    assert client.finder_username == "12345" and client.nickname == "我的号"
    m.pool = None
    with pytest.raises(ActionError):
        m._client("bilibili", {})


class EvalPage:
    def __init__(self, value):
        self.value = value

    def evaluate(self, expr, await_promise=False):
        return self.value


def test_bili_whoami_needs_is_login():
    from sph_reply.platforms.login import LOGIN_SPECS
    whoami = LOGIN_SPECS["bilibili"]["whoami"]
    assert whoami(EvalPage({"uid": "", "nickname": "x", "avatar": ""})) is None
    assert whoami(EvalPage(None)) is None
    assert whoami(EvalPage({"uid": 12345, "nickname": "号", "avatar": None})) == {"uid": "12345", "nickname": "号", "avatar": ""}


def test_bili_whoami_script_requires_login_flag_and_mid():
    from sph_reply.platforms.login import BILI_WHOAMI_JS
    assert "/x/web-interface/nav" in BILI_WHOAMI_JS and "isLogin !== true" in BILI_WHOAMI_JS and "d.mid" in BILI_WHOAMI_JS


def test_bilibili_read_only_whitelist_has_no_write_endpoints():
    from sph_reply.platforms.probe import READ_ONLY, NotReadOnly, check_read_only
    assert ("GET", "/x/v2/reply") in READ_ONLY["bilibili"] and ("GET", FEED) in READ_ONLY["bilibili"]
    for method, path in (("POST", "/x/v2/reply/add"), ("GET", "/x/v2/reply/add"), ("POST", "/x/v2/reply")):
        with pytest.raises(NotReadOnly):
            check_read_only("bilibili", method, path)


class SamplerFakePage:
    """假页面：capture 回页面自己发的请求，fetch 记下方法和路径。"""

    def __init__(self):
        self.requests, self.visited = [], []
        self.answers = {
            "/x/v2/reply/up/fulllist": {"code": 0, "data": {"replies": []}},
            "/x/web/archives": {"code": 0, "data": {"arc_audits": [
                {"Archive": {"aid": 170001, "title": "我的视频"}, "stat": {"reply": 3}}]}},
            FEED: {"code": 0, "data": {"items": [
                {"type": "DYNAMIC_TYPE_DRAW", "basic": {"comment_type": 11, "comment_id_str": "555"},
                 "modules": {"module_stat": {"comment": {"count": 2}}}}]}},
            "/x/v2/reply": {"code": 0, "data": {"replies": [{"rpid": 1, "rcount": 2, "member": {"uname": "真名小王"}}]}},
            "/x/v2/reply/reply": {"code": 0, "data": {"replies": [{"rpid": 2}]}},
        }

    def capture(self, url, paths, wait_seconds=15):
        self.visited.append(url)
        out = []
        for p in paths:
            self.requests.append(("GET", p))
            out.append({"url": "https://api.bilibili.com" + p + "?pn=1", "status": 200, "text": json.dumps(self.answers[p])})
        return out

    def fetch(self, url, method="GET", body=None, headers=None):
        path = urlsplit(url).path
        self.requests.append((method, path))
        return {"status": 200, "text": json.dumps(self.answers[path])}

    def url(self):
        return self.visited[-1] if self.visited else ""


def test_bilibili_sampler_only_calls_read_only_endpoints(monkeypatch, tmp_path):
    from sph_reply.platforms import probe
    monkeypatch.setattr(probe.time, "sleep", lambda s: None)
    page = SamplerFakePage()
    posts, comments = probe.SAMPLERS["bilibili"](page, "77")
    assert page.requests and set(page.requests) <= probe.READ_ONLY["bilibili"]
    assert len(posts) == 3 and len(comments) >= 2
    paths = probe._write_samples(tmp_path, "bilibili", posts, comments)
    text = "".join(p.read_text(encoding="utf-8") for p in paths)
    for secret in ("真名小王", "我的视频", "_json"):
        assert secret not in text, secret


def test_probe_app_name_for_bilibili():
    from sph_reply.platforms import probe
    assert probe._APP["bilibili"] == "哔哩哔哩"


# ---------------------------------------------------------------- 跟 service 走一遍（真 Storage.sqlite() + 假浏览器池 + 真 AccountManager._client）

SVC_NOW = 1700000000 + 3600                         # 评论发出后一小时
GOOD_EMOTE = "https://i0.hdslb.com/bfs/emote/ok.png"


def svc_cfg(**sync):
    """回复方式 review、没有发送间隔；sync 里再按需改。"""
    from sph_reply.config import load_config
    c = load_config()
    c["reply"].update(mode="review", fallback_templates=["谢谢"])
    c["limits"].update(min_delay_sec=0, max_delay_sec=0)
    c["sync"].update(sync)
    return c


def svc_store():
    from sph_reply.store import Storage
    storage = Storage.sqlite()
    return storage.view(storage.upsert_account("bilibili", MID, "我的号", "", SVC_NOW)[0])


def svc_client(world, cfg):
    """走 AccountManager._client 建 B站客户端（池是假的）；不真的等：sleep 空转、随机取下限。"""
    from sph_reply.accounts import AccountManager, ActionError

    def refuse(platform):
        raise ActionError("这个平台即将支持")

    m = AccountManager.__new__(AccountManager)
    m.client_factory, m.pool = refuse, FakePool(world)
    client = m._client("bilibili", dict(STATE))
    assert isinstance(client, BilibiliClient)
    client._sleep, client._clock, client._rand = (lambda s: None), (lambda: 0.0), (lambda a, b: float(a))
    client.configure(cfg)
    return client


def video(aid, replies):
    return {"Archive": {"aid": aid, "bvid": f"BV{aid}", "title": f"视频{aid}", "ctime": 1700000000},
            "stat": {"reply": replies}}


def svc_world(counts=(3, 2)):
    """两个视频。170001 下：9 没人回；10 号主回过（预览里有）；13 带 IP 属地和表情。
    170002 下：11 B站标了 UP 主回过但预览里没有号主（预览够数）；12 回复数大于预览、读全后也没有号主。"""
    w = World()
    w.cap[UPLOAD_MANAGER] = [hit(ARCHIVES, {"code": 0, "data": {"arc_audits": [video(170001, counts[0]),
                                                                                 video(170002, counts[1])]}})]
    c13 = raw_reply(13)
    c13["reply_control"] = {"location": "IP属地：四川"}
    c13["content"] = {"message": "这个视频讲得很清楚[好]", "emote": {"[好]": {"url": GOOD_EMOTE}, "[坏]": {"url": "http://evil.com/a.png"}}}
    tops = {
        "170001": [raw_reply(9), raw_reply(10, rcount=1, replies=[raw_reply(100, mid=MID, root=10, parent=10)]), c13],
        "170002": [raw_reply(11, rcount=1, up=True, replies=[raw_reply(110, mid="6", root=11, parent=11)]),
                   raw_reply(12, rcount=2, up=True, replies=[raw_reply(120, mid="6", root=12, parent=12)])],
    }
    threads = {"11": [raw_reply(110, mid="6", root=11, parent=11)],
               "12": [raw_reply(120, mid="6", root=12, parent=12), raw_reply(121, mid="7", root=12, parent=12)]}

    def top(query):
        rows = tops[query["oid"]]
        return paged([rows], count=len(rows))(query)

    def sub(query):
        rows = threads.get(query["root"], [])
        return paged([rows], count=len(rows))(query)

    w.api[REPLY], w.api[REPLY_REPLY] = top, sub
    return w


def top_reads(world, oid):
    return [q for p, q in world.fetches if p == REPLY and q["oid"] == oid]


def thread_reads(world, root):
    return [q for p, q in world.fetches if p == REPLY_REPLY and q["root"] == root]


def test_service_sync_end_to_end():
    from sph_reply import service
    cfg = svc_cfg()
    world = svc_world()
    client, store = svc_client(world, cfg), svc_store()
    first = service.sync(client, store, cfg, now=SVC_NOW, force=True)
    assert first["posts"] == 2 and first["fetched"] == 2 and first["failed"] == [] and first["bad"] == 0
    assert world.sent == [] and world.evals == []                       # 同步不发任何东西
    # 号主回过的：已经回复过（楼中楼里看到了号主）
    assert (store.get("10")["status"], store.get("10")["reason"]) == ("skipped", "已经回复过")
    # 没人回的：待处理，读全了，回复数是 0
    for cid in ("9", "13"):
        row = store.get(cid)
        raw = json.loads(row["raw_json"])
        assert row["status"] == "pending" and row["reason"] == "", cid
        assert raw["replyCount"] == 0 and raw["repliesRead"] is True
    # upReplied 读不到号主的：转人工，不拟稿，也没有被当成读全
    for cid in ("11", "12"):
        row = store.get(cid)
        assert row["status"] == "flagged" and row["reason"].startswith(service.REPLIED_PREFIX), cid
        assert json.loads(row["raw_json"]).get("repliesRead") is not True
    assert thread_reads(world, "12") and not thread_reads(world, "11")   # 12 回复数大于预览：service 去读了楼中楼；11 预览够数
    assert service.draft(store, cfg, None, now=SVC_NOW)["drafted"] == 2   # 只给 9、13 拟稿
    assert {store.get(c)["status"] for c in ("9", "13")} == {"drafted"}
    assert store.get("11")["status"] == "flagged" and store.get("12")["status"] == "flagged"
    # ipLocation、emotes 进了 raw_json；不可信的表情地址已被滤掉
    raw13 = json.loads(store.get("13")["raw_json"])
    assert raw13["ipLocation"] == "四川" and raw13["emotes"] == {"[好]": GOOD_EMOTE}
    raw9 = json.loads(store.get("9")["raw_json"])
    assert raw9["ipLocation"] == "" and raw9["emotes"] == {}


def test_service_sync_skips_posts_whose_comment_count_did_not_change():
    from sph_reply import service
    cfg = svc_cfg()
    world = svc_world()
    client, store = svc_client(world, cfg), svc_store()
    service.sync(client, store, cfg, now=SVC_NOW, force=True)
    assert top_reads(world, "170001") and top_reads(world, "170002")
    world.fetches.clear()
    # 第二轮：170001 评论数没变；170002 评论数变了
    world.cap[UPLOAD_MANAGER] = [hit(ARCHIVES, {"code": 0, "data": {"arc_audits": [video(170001, 3), video(170002, 4)]}})]
    second = service.sync(client, store, cfg, now=SVC_NOW + 60)
    assert second["posts"] == 2 and second["fetched"] == 1
    assert top_reads(world, "170001") == [] and top_reads(world, "170002") != []
    assert store.get("10")["status"] == "skipped" and store.get("9")["status"] == "pending"   # 没变的作品，库里原样


def approve(store, cid, text="谢谢"):
    store.set_status(cid, "approved", draft=text, send_after=None)


def serve_root9(world, rows):
    """评论 9 这一串的楼中楼读 rows（发评论成功时往里加），别的串照旧。"""
    base = world.api[REPLY_REPLY]
    world.api[REPLY_REPLY] = lambda q: (paged([rows], count=len(rows))(q) if q["root"] == "9" else base(q))


def accept_add(world, rows, lands):
    """发评论回成功（rpid 500）；lands 为真时它出现在评论 9 这串末尾，否则回读看不到。"""
    def accept(args):
        if lands:
            rows.append(raw_reply(500, mid=MID, root=args["root"], parent=args["parent"]))
        return ok({"rpid": 500, "rpid_str": "500"})
    world.add = accept


def test_service_send_end_to_end_marks_sent():
    from sph_reply import service
    cfg = svc_cfg()
    world = svc_world()
    client, store = svc_client(world, cfg), svc_store()
    service.sync(client, store, cfg, now=SVC_NOW, force=True)
    rows = []
    serve_root9(world, rows)
    accept_add(world, rows, lands=True)
    approve(store, "9", "谢谢支持")
    result = service.send(client, store, cfg, sleep=lambda s: None, clock=lambda: SVC_NOW)
    assert result["sent"] == 1 and result["failed"] == 0 and result["stopped"] == ""
    row = store.get("9")
    assert row["status"] == "sent" and row["draft"] == "谢谢支持" and row["sent_by"] == "auto"
    assert world.sent == [{"type": 1, "oid": "170001", "root": "9", "parent": "9", "message": "谢谢支持"}]


def test_service_send_readback_miss_is_unconfirmed_and_never_auto_resent():
    from sph_reply import service
    cfg = svc_cfg()
    world = svc_world()
    client, store = svc_client(world, cfg), svc_store()
    service.sync(client, store, cfg, now=SVC_NOW, force=True)
    rows = []
    serve_root9(world, rows)
    accept_add(world, rows, lands=False)                                 # B站回了成功，但回读的楼中楼里没有我们这条
    approve(store, "9")
    result = service.send(client, store, cfg, sleep=lambda s: None, clock=lambda: SVC_NOW)
    assert result["sent"] == 0 and result["failed"] == 1
    row = store.get("9")
    assert row["status"] == "failed" and row["reason"].startswith(service.UNCONFIRMED)
    assert "B站回了发送成功" in row["reason"] and service.needs_confirm(row)
    assert len(world.evals) == 1
    # 之后再同步（「结果未确认」会让这个作品下一轮被重拉）、拟稿、发送：一直留给人确认，不会被自动发第二次
    service.sync(client, store, cfg, now=SVC_NOW + 600)
    service.sync(client, store, cfg, now=SVC_NOW + 1200, force=True)
    service.draft(store, cfg, None, now=SVC_NOW + 1200)
    again = service.send(client, store, cfg, sleep=lambda s: None, clock=lambda: SVC_NOW + 1300)
    assert again["sent"] == 0 and again["failed"] == 0
    row = store.get("9")
    assert row["status"] == "failed" and service.needs_confirm(row)      # 没有变成「已核对、可重发」
    assert service.CHECKED_MSG not in row["reason"]
    assert len(world.evals) == 1 and len(world.sent) == 1               # 假页面上发评论只被调过一次


# ---------------------------------------------------------------- 终审修复：短页但回复数更大

def test_short_page_with_bigger_count_is_not_complete_for_precheck():
    """B站说有 5 条楼中楼，只读到 3 条（这一页不满 20 条）：不能当读全，发送前复查转人工，发评论的脚本一次都不跑。"""
    rig = reply_rig(sub_rows(1, 3))
    rig.world.api[REPLY_REPLY] = paged([sub_rows(1, 3)], count=5)
    with pytest.raises(RepliesUnreadable) as err:
        rig.client.reply("1:170001", top_comment(), "hi")
    assert err.value.code == NOT_SENT and rig.world.evals == []


def test_short_page_with_bigger_count_raises_incomplete_in_list_replies():
    rig = Rig()
    rig.world.api[REPLY] = paged([[raw_reply(9, rcount=5, replies=sub_rows(1, 1))]], count=1)
    rig.client.list_comments("1:170001")
    rig.world.api[REPLY_REPLY] = paged([sub_rows(1, 3)], count=5)
    with pytest.raises(IncompleteReplies) as err:
        rig.client.list_replies("9", 5)
    assert len(err.value.replies) == 3 and err.value.code is None


def test_short_page_equal_to_count_is_complete():
    rig = reply_rig(sub_rows(1, 3))                                  # 回复数 3、读到 3：照旧读全
    rig.client.reply("1:170001", top_comment(), "hi")
    assert len(rig.world.sent) == 1
    lst = Rig()
    lst.world.api[REPLY] = paged([[raw_reply(9, rcount=3, replies=sub_rows(1, 1))]], count=1)
    lst.client.list_comments("1:170001")
    lst.world.api[REPLY_REPLY] = paged([sub_rows(1, 3)], count=3)
    assert len(lst.client.list_replies("9", 3)) == 3


# ---------------------------------------------------------------- 终审修复：补测试

def test_add_js_key_fragments():
    for fragment in ("https://api.bilibili.com/x/v2/reply/add", 'plat: "1"', "csrf: decodeURIComponent(hit[1])",
                     '"Content-Type": "application/x-www-form-urlencoded"', 'credentials: "include"', 'method: "POST"'):
        assert fragment in ADD_JS


def test_add_js_escapes_line_separators_and_lt():
    expr = add_js(1, "170001", "0", "0", "a\u2028b\u2029c</script>")
    assert "\u2028" not in expr and "\u2029" not in expr and "</script>" not in expr
    args = json.loads(expr.split("/*ARGS*/", 1)[1].split("/*END*/", 1)[0])
    assert args["message"] == "a\u2028b\u2029c</script>"


def test_captured_page_request_with_http_412_is_risk_control():
    rig = Rig()
    rig.world.cap[UPLOAD_MANAGER] = [hit(ARCHIVES, "<html>拦了</html>", status=412)]
    rig.world.cap["https://space.bilibili.com/77/dynamic"] = [hit(FEED_SPACE, {"code": 0, "data": {"items": []}})]
    with pytest.raises(RiskControl) as err:
        rig.client.list_posts()
    assert err.value.code == 412
