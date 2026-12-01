"""小黑盒客户端（sph_reply/platforms/heybox.py）：映射（计划任务 1）、读的一半（任务 2）、回复和回读（任务 3）。

全部用手写的数据或去敏样本，绝不打开真网站。样本 tests/fixtures/platforms/heybox-*.json 是 对公开帖子页的
只读采样，id 类数字已去敏成 1…1、字符串换成 <text len=N>：**样本只用来核对键和类型，不核对 id 之间的关系**。
"""
from __future__ import annotations

import copy
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from sph_reply.browser.pool import BrowserBusy
from sph_reply.browser.cdp import CdpError
from sph_reply.client import (AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, IncompleteReplies,
                              NeedsManualCheck, RepliesUnreadable, RiskControl)
from sph_reply.platforms import heybox as H
from sph_reply.platforms.douyin import NOT_SENT
from sph_reply.platforms.heybox import HeyboxClient
from sph_reply.platforms.login import profile_name

FIX = Path(__file__).resolve().parent / "fixtures" / "platforms"
COMMENT_KEYS = {"commentId", "commentNickname", "username", "commentContent", "commentCreatetime",
                "commentLikeCount", "commentHeadurl", "levelTwoComment", "replyCount", "isAuthor", "images",
                "ipLocation", "rootCommentId", "targetCommentId"}
POST_KEYS = {"exportId", "createTime", "commentCount", "desc", "link", "likeCount", "forwardCount"}


def _sample(name: str, path: str) -> dict:
    data = json.loads((FIX / name).read_text(encoding="utf-8"))
    return next(r["body"] for r in data["requests"] if r["request"]["path"] == path)


def _moment(**over):
    raw = {"linkid": 475646140, "userid": 7, "title": "标题", "description": "正文", "create_at": 1772545038,
           "comment_num": 12, "up": 3, "forward_num": 1, "hide_comment": 0,
           "thumbs": ["https://imgheybox1.max-c.com/a.jpg"]}
    raw.update(over)
    return raw


def test_map_moment_keeps_own_posts_with_comments_open():
    post = H.map_moment(_moment(), "7")
    assert post is not None
    assert post["exportId"] == "475646140"
    assert post["commentCount"] == 12
    assert post["link"].endswith("/app/bbs/link/475646140")
    assert post["createTime"] == 1772545038
    assert post["desc"]["description"] == "标题"
    assert post["desc"]["media"][0]["coverUrl"] == "https://imgheybox1.max-c.com/a.jpg"
    assert post["likeCount"] == 3 and post["forwardCount"] == 1
    assert H.map_moment(_moment(userid=8), "7") is None
    assert H.map_moment(_moment(hide_comment=1), "7") is None
    assert H.map_moment(_moment(linkid=None), "7") is None
    assert H.map_moment(_moment(), "") is None
    long = "一二三四五六七八九十" * 4
    assert H.map_moment(_moment(title="", description=long), "7")["desc"]["description"] == long[:30]
    assert H.map_moment(_moment(title="", description=""), "7")["desc"]["description"] == "帖子"
    assert H.map_moment(_moment(thumbs=[]), "7")["desc"]["media"] == []


def test_map_moment_matches_the_real_sample():
    raw = dict(_sample("heybox-posts.json", H.EVENTS)["result"]["moments"][0])
    raw["hide_comment"] = 0         # 去敏把不认识的数字键（0／1 开关）都换成了 1…1，这个值在样本里不是真的
    post = H.map_moment(raw, str(raw["userid"]))
    assert post is not None
    assert set(post) == POST_KEYS
    assert post["exportId"].isdigit()


def test_map_floor_splits_root_and_preview_children():
    floor = {"comment": [
        {"commentid": 100, "userid": 1, "child_num": 5, "has_more": 0, "text": "根", "create_at": 1772545038,
         "up": 2, "user": {"userid": 1, "username": "甲", "avatar": "https://a/1.png"}},
        {"commentid": 101, "replyid": 100, "userid": 2, "text": "回根", "user": {"username": "乙"}},
        {"commentid": 102, "replyid": 101, "userid": 7, "is_link_owner": 1, "text": "号主回乙"},
    ]}
    got = H.map_floor(floor)
    assert got is not None
    root, subs = got
    assert root["commentId"] == "100"
    assert root["replyCount"] == 5
    assert root["commentNickname"] == "甲" and root["commentHeadurl"] == "https://a/1.png"
    assert root["targetCommentId"] == ""
    assert [s["commentId"] for s in root["levelTwoComment"]] == ["101", "102"]
    first, second = root["levelTwoComment"]
    assert first["targetCommentId"] == "100" and not first["isAuthor"]
    assert second["targetCommentId"] == "101" and second["isAuthor"]
    assert [s["commentid"] for s in subs] == [101, 102]
    assert H.map_floor({"comment": []}) is None
    assert H.map_floor({"comment": [{"text": "没有 id"}]}) is None


def test_map_comment_fields_from_the_real_sample():
    floor = _sample("heybox-comments.json", H.TREE)["result"]["comments"][0]
    root, _ = H.map_floor(floor)
    assert set(root) == COMMENT_KEYS
    row = H.map_comment(_sample("heybox-comments.json", H.SUB)["result"]["comments"][0])
    assert set(row) == COMMENT_KEYS
    for c in (root, row):
        assert isinstance(c["ipLocation"], str) and isinstance(c["images"], list)
        assert c["levelTwoComment"] == [] or c is root


def test_is_author_by_uid_or_link_owner():
    assert H.map_comment({"commentid": 1, "userid": 7}, "7")["isAuthor"] is True
    assert H.map_comment({"commentid": 1, "userid": 9, "is_link_owner": 1}, "")["isAuthor"] is True
    assert H.map_comment({"commentid": 1, "userid": 9, "is_link_owner": 0}, "7")["isAuthor"] is False
    assert H.map_comment({"commentid": 1, "user": {"userid": 7}}, "7")["username"] == "7"


def test_floor_complete_trusts_child_num_not_has_more():
    assert H.floor_complete(5, 2, False) is False          # Review Focus 1：child_num 比带回的多，has_more 却是 0
    assert H.floor_complete(2, 2, False) is True
    assert H.floor_complete(0, 0, False) is True
    assert H.floor_complete(2, 2, True) is False
    assert H.floor_complete(None, 3, False) is False
    assert H.floor_complete("x", 3, False) is False
    assert H.floor_complete(True, 3, False) is False


def test_child_num_missing_is_unknown_reply_count():
    assert H.map_comment({"commentid": 1})["replyCount"] is None
    assert H.map_comment({"commentid": 1, "child_num": "x"})["replyCount"] is None
    assert H.map_comment({"commentid": 1, "child_num": 0})["replyCount"] == 0


def test_ip_location_and_images():
    assert H.map_comment({"commentid": 1, "ip_location": " 四川 "})["ipLocation"] == "四川"
    assert H.map_comment({"commentid": 1, "ip_location": "一" * 13})["ipLocation"] == ""
    imgs = [{"url": "https://imgheybox1.max-c.com/x.png"}, {"url": ""}, "bad", {"url": None}]
    assert H.map_comment({"commentid": 1, "imgs": imgs})["images"] == ["https://imgheybox1.max-c.com/x.png"]


def test_reply_text_limits():
    with pytest.raises(ChannelsError) as e:
        H.reply_text("字" * 301)
    assert e.value.code == NOT_SENT
    with pytest.raises(ChannelsError) as e:
        H.reply_text(" \n ")
    assert e.value.code == NOT_SENT
    assert H.reply_text("a\nb\r\nc d") == "a b c d"
    assert H.reply_text("字" * 300) == "字" * 300
    assert H.reply_text("[cube_doge] 好") == "[cube_doge] 好"


def test_link_url():
    assert H.link_url("475646140") == "https://www.xiaoheihe.cn/app/bbs/link/475646140"


# ================================================================ 任务 2：读的一半（假浏览器）

UID = "7"
STATE = {"cookies": [{"name": "user_heybox_id", "value": "s3cret", "domain": ".xiaoheihe.cn", "path": "/"}],
         "profile": "acct-heybox-test", "uid": UID, "nickname": "我的号"}
LINK = "475646140"
API = "https://api.xiaoheihe.cn"


def hit(path, body, status=200):
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    return {"url": API + path + "?hkey=x&_time=1&nonce=n", "status": status, "text": text}


def ok(result):
    return {"status": "ok", "msg": "", "result": result}


def c(cid, uid=1, **over):
    """一条评论的原始数据（tree 的 comment[] 一项或 sub/comments 的一行）。"""
    raw = {"commentid": cid, "userid": uid, "text": f"评论{cid}", "create_at": 1772545038, "up": 0,
           "ip_location": "四川", "user": {"userid": str(uid), "username": f"用户{uid}", "avatar": ""}}
    raw.update(over)
    return raw


def floor(root, *subs):
    return {"comment": [root, *subs]}


class World:
    """假的小黑盒：按网址给页面自己发的请求的响应，按客户端给的 JS 片段给求值、点击的结果。"""

    def __init__(self):
        # 11-18 真号扫码核对的样子（uid 只认 account_detail.userid）
        self.restore = ok({"account_detail": {"userid": int(UID), "username": "我的号"},
                           "profile": {"heybox_id": int(UID), "nickname": "我的号"}})
        self.moments = []
        self.trees = {}                 # 帖子 id → tree 的 body（dict／字符串），或楼列表
        self.subs = {}                  # 根评论 id → [sub/comments 的 body…]
        self.cursor = {}
        self.risk = False
        self.captcha = False            # 页面上有没有腾讯滑块遮罩（CAPTCHA_JS 的结果）
        self.risk_on_click = None       # 不是 None：点「全部 N 条回复」之后页面上的验证框变成这个
        self.hidden = set()             # 数据里有、页面上没画出来的评论 id
        self.events_result = None       # 不是 None：主页 events 的 result 原样用它
        self.more_pages = {}            # 帖子 id → 第 2、3…页：楼列表／tree 的 body（dict、字符串）／None（这次滚动没取到）
        self.page_cursor = 0            # 这次打开后 more_pages 用到第几项
        self.page_no = 1                # 这次打开后取到的最后一页的页码
        self.served = []                # 每次滚到底给出的页码（第 2 页起），没给出记 0
        self.scroll_paths = []          # 每次滚到底时客户端要记的路径
        self.risk_on_scroll = False     # 真：滚到底之后页面上出现验证框
        self.opened = []
        self.clicked = []
        self.capture_paths = []         # 每次打开页面时客户端要记的路径
        self.permission = ok({"post_comment_permission": 1})    # 帖子页自己查的权限接口的 body；None＝没等到这个响应
        self.permission_status = 200
        self.location = "about:blank"
        self.jar = [{"name": "user_heybox_id", "value": "fresh", "domain": ".xiaoheihe.cn", "path": "/"},
                    {"name": "other", "value": "x", "domain": ".example.com", "path": "/"}]

    def tree_body(self, link):
        got = self.trees.get(link)
        if got is None:
            return None
        if isinstance(got, (dict, str)):
            return got
        later = self.more_pages.get(link) or []
        return ok({"comments": got, "has_more_floors": 1 if later else 0, "total_page": self.total_pages(link)})

    def total_pages(self, link):
        """总页数：第一页加上 more_pages 里真的有的页（None＝那次滚动没取到，不是一页）。"""
        return 1 + sum(1 for x in self.more_pages.get(link) or [] if x is not None)

    def page_body(self, link, i):
        """第 i+2 页的 body（楼列表照 tree_body 的写法补上 has_more_floors、total_page）。"""
        later = self.more_pages.get(link) or []
        got = later[i]
        if got is None or isinstance(got, (dict, str)):
            return got
        return ok({"comments": got, "has_more_floors": 1 if i + 1 < len(later) else 0,
                   "total_page": self.total_pages(link)})

    def all_floors(self):
        for t in list(self.trees.values()) + [pg for pages in self.more_pages.values() for pg in pages]:
            for f in t if isinstance(t, list) else []:
                yield f

    def eval_capture(self, expr, paths):
        if expr != H.SCROLL_JS:
            return []
        link = self.location[len(H.LINK_URL):] if self.location.startswith(H.LINK_URL) else ""
        later = self.more_pages.get(link) or []
        self.scroll_paths.append(tuple(paths))
        if self.risk_on_scroll:
            self.risk = True
        out = []
        if self.page_cursor < len(later):
            i = self.page_cursor
            self.page_cursor += 1
            body = self.page_body(link, i)
            if body is None:
                self.served.append(0)           # 这次没取到：不占页码，下一次取到的还是下一页
            else:
                self.page_no += 1
                self.served.append(self.page_no)
                r = hit(H.TREE, body)
                r["url"] += f"&page={self.page_no}&is_first=0"
                out.append(r)
        else:
            self.served.append(0)
        return [r for r in out if urlsplit(r["url"]).path in paths]

    def capture(self, url, paths):
        self.opened.append(url)
        self.capture_paths.append(tuple(paths))
        self.location = url
        self.cursor = {}
        self.page_cursor = 0
        self.page_no = 1
        out = []
        if self.restore is not None:
            out.append(hit(H.RESTORE, self.restore))
        if url.startswith(H.PROFILE_URL):
            out.append(hit(H.EVENTS, ok(self.events_result if self.events_result is not None
                                        else {"moments": self.moments, "lastval": ""})))
        elif url.startswith(H.LINK_URL):
            body = self.tree_body(url[len(H.LINK_URL):])
            if body is not None:
                out.append(hit(H.TREE, body))
            if self.permission is not None:
                out.append(hit(H.PERMISSION, self.permission, self.permission_status))
        return [r for r in out if urlsplit(r["url"]).path in paths]

    def _pages_left(self, root):
        return root not in self.hidden and self.cursor.get(root, 0) < len(self.subs.get(root) or [])

    def _roots(self):
        for f in self.all_floors():
            yield str(f["comment"][0]["commentid"])

    def evaluate(self, expr):
        if expr == H.RISK_DIALOG_JS:
            return self.risk
        if expr == H.CAPTCHA_JS:
            return self.captcha
        if expr == H.COMMENTS_SHOWN_JS:
            return True
        for root in self.subs:
            if expr == H.present_js(H.load_all_js(root)):
                return self._pages_left(root)
        for root in self._roots():
            if expr == H.present_js(H.root_item_js(root)):
                return root not in self.hidden
        return None

    def click_capture(self, js, paths):
        for root, pages in self.subs.items():
            if js == H.load_all_js(root):
                if not self._pages_left(root):
                    return None
                body = pages[self.cursor.get(root, 0)]
                self.cursor[root] = self.cursor.get(root, 0) + 1
                self.clicked.append(("load_all", root))
                if self.risk_on_click is not None:
                    self.risk = self.risk_on_click
                return [hit(H.SUB, body)] if body is not None else []
        return None


class FakePage:
    def __init__(self, world):
        self.world = world

    def capture(self, url, paths, wait_seconds=15):
        return self.world.capture(url, paths)

    def click_capture(self, element_js, paths, wait_seconds=15):
        return self.world.click_capture(element_js, paths)

    def eval_capture(self, expr, paths, wait_seconds=10):
        return self.world.eval_capture(expr, paths)

    def evaluate(self, expr, await_promise=False):
        return self.world.evaluate(expr)

    def url(self):
        return self.world.location

    def cookies(self):
        return copy.deepcopy(self.world.jar)


class FakePool:
    def __init__(self, world):
        self.world = world
        self.profile_root = Path("C:/nonexistent-profiles")
        self.keys = []
        self.busy = False
        self.closed = []

    @contextmanager
    def page(self, key, profile_dir, cookies=None):
        if self.busy:
            raise BrowserBusy("忙")
        self.keys.append(key)
        yield FakePage(self.world)

    def close(self, key):
        self.closed.append(key)


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def sleep(self, s):
        self.slept.append(s)
        self.now += s

    def __call__(self):
        return self.now


def client(world, state=STATE, *, sub=False, pages=3):
    clock = Clock()
    cl = HeyboxClient(FakePool(world), sleep=clock.sleep, clock=clock, rand=lambda a, b: 5.0)
    cl.import_session(dict(state))
    cl.configure({"sync": {"comment_pages": pages, "reply_sub_comments": sub}})
    cl.test_clock = clock
    return cl


def test_identity_of_reads_status_and_uid():
    assert H.identity_of({"status": "login", "result": {}}) is None
    assert H.identity_of({"status": "ok", "result": {"account_detail": {"userid": 7, "username": "n"}}}) == {
        "uid": "7", "nickname": "n"}
    assert H.identity_of({"status": "ok", "result": {"account_detail": {"userid": "abc"}}}) is None
    assert H.identity_of("bad") is None


def test_identity_of_takes_uid_from_one_field_only():
    """uid 只认 account_detail.userid，没有退路（login.py：同一个号绝不能因为换了来源而按两个 uid 绑两次）。
    别的字段（profile.heybox_id、夜里猜的 account_info、result 顶层）有值也不拿来当 uid，宁可登录失败。"""
    for result in ({"profile": {"heybox_id": "123", "nickname": "乙"}}, {"account_info": {"userid": 7, "heybox_id": 7}},
                   {"userid": "123", "heybox_id": "123"}, {"account_detail": {}, "profile": {"heybox_id": "123"}}):
        assert H.identity_of({"status": "ok", "result": result}) is None, result


def test_identity_of_reads_the_real_logged_in_shape():
    #  真号扫码后 restore_login 的样子（值是假的）：account_detail.userid／username、profile.heybox_id／nickname
    body = {"status": "ok", "result": {"account_detail": {"userid": "12345678", "username": "甲", "level_info": {}},
                                       "profile": {"heybox_id": "12345678", "nickname": "乙"},
                                       "pkey": "x", "expire_at": 1}}
    assert H.identity_of(body) == {"uid": "12345678", "nickname": "甲"}
    no_name = {"status": "ok", "result": {"account_detail": {"userid": "12345678"}, "profile": {"nickname": "乙"}}}
    assert H.identity_of(no_name) == {"uid": "12345678", "nickname": "乙"}      # 昵称不是身份，可以从 profile 补


def test_list_posts_reads_own_profile_events():
    w = World()
    w.moments = [_moment(linkid=1, userid=7), _moment(linkid=2, userid=8), _moment(linkid=3, userid=7)]
    cl = client(w)
    posts = cl.list_posts()
    assert [p["exportId"] for p in posts] == ["1", "3"]
    assert w.opened[-1] == H.PROFILE_URL + UID
    assert cl.list_posts(page_size=1)[0]["exportId"] == "1"


def test_no_events_response_is_channels_error():
    w = World()
    cl = client(w)
    w.capture = lambda url, paths: [hit(H.RESTORE, w.restore)]
    with pytest.raises(ChannelsError) as e:
        cl.list_posts()
    assert e.value.code is None and not isinstance(e.value, AuthExpired)


def test_restore_login_says_login_is_auth_expired():
    """Review Focus 3：同步途中登录失效，不能当成「这篇没评论」。"""
    w = World()
    w.trees[LINK] = [floor(c(100))]
    w.restore = {"status": "login", "msg": "", "result": {}}
    with pytest.raises(AuthExpired) as e:
        client(w).list_comments(LINK)
    assert "小黑盒登录已失效" in str(e.value)
    w.restore = {"status": "relogin", "msg": "", "result": {}}
    with pytest.raises(AuthExpired):
        client(w).list_posts()


def test_tree_says_login_is_auth_expired_and_other_status_is_plain_error():
    w = World()
    w.trees[LINK] = {"status": "login", "msg": "", "result": {}}
    with pytest.raises(AuthExpired):
        client(w).list_comments(LINK)
    w.trees[LINK] = {"status": "failed", "msg": "帖子不存在", "result": {}}
    with pytest.raises(ChannelsError) as e:
        client(w).list_comments(LINK)
    assert e.value.code is None and not isinstance(e.value, AuthExpired) and "帖子不存在" in str(e.value)
    w.trees[LINK] = "<html>"
    with pytest.raises(ChannelsError) as e:
        client(w).list_comments(LINK)
    assert e.value.code is None
    del w.trees[LINK]
    with pytest.raises(ChannelsError) as e:
        client(w).list_comments(LINK)
    assert "没读到这篇帖子的评论" in str(e.value)


def test_risk_dialog_is_risk_control():
    w = World()
    w.trees[LINK] = [floor(c(100))]
    w.risk = True
    with pytest.raises(RiskControl) as e:
        client(w).list_comments(LINK)
    assert e.value.code is not None and "安全验证" in str(e.value)


def test_list_comments_dedupes_floors_and_keeps_owner_root():
    """Review Focus 5：同一楼出现两次只要一条；号主自己的一级评论照样返回（isAuthor 为真）。"""
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=0)), floor(c(200, uid=7, child_num=0)), floor(c(100, child_num=0))]
    got = client(w).list_comments(LINK)
    assert [x["commentId"] for x in got] == ["100", "200"]
    assert got[1]["isAuthor"] is True
    assert got[0]["repliesRead"] is True and got[0]["replyCount"] == 0


def test_switch_off_does_not_expand_and_marks_incomplete():
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=5, has_more=1), c(101, replyid=100), c(102, replyid=100))]
    w.subs["100"] = [ok({"comments": [c(103, replyid=100)], "has_more": False})]
    cl = client(w, sub=False)
    got = cl.list_comments(LINK)
    assert w.clicked == []
    assert [x["commentId"] for x in got] == ["100"]
    assert got[0]["replyCount"] == 5 and "repliesRead" not in got[0]
    with pytest.raises(IncompleteReplies) as e:
        cl.list_replies("100", 5)
    assert len(e.value.replies) == 2


def test_child_num_more_but_has_more_zero_is_incomplete():
    """Review Focus 1：child_num 比带回的多、has_more 却是 0 → 算没读全。"""
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=5, has_more=0), c(101, replyid=100), c(102, replyid=100))]
    cl = client(w)
    got = cl.list_comments(LINK)
    assert "repliesRead" not in got[0]
    with pytest.raises(IncompleteReplies):
        cl.list_replies("100", 5)


def test_complete_floor_without_expanding():
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=2, has_more=0), c(101, replyid=100), c(102, uid=7, replyid=101))]
    cl = client(w)
    got = cl.list_comments(LINK)
    assert got[0]["repliesRead"] is True
    assert [s["commentId"] for s in cl.list_replies("100", 2)] == ["101", "102"]
    with pytest.raises(IncompleteReplies):
        cl.list_replies("999", 0)                         # 没读过的


def test_switch_on_expands_up_to_comment_pages_and_adds_rows():
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=40, has_more=1), c(101, uid=2, replyid=100))]

    def page(start):
        return ok({"comments": [c(start + i, uid=2, replyid=100) for i in range(10)], "has_more": True})

    w.subs["100"] = [page(110), page(120), page(130)]
    w.subs["100"][0]["result"]["comments"][0] = c(110, uid=7, replyid=100)      # 号主写的楼中楼不成行
    cl = client(w, sub=True, pages=2)
    got = cl.list_comments(LINK)
    assert w.clicked == [("load_all", "100"), ("load_all", "100")]
    root, rows = got[0], got[1:]
    assert "repliesRead" not in root
    assert len(root["levelTwoComment"]) == 21
    assert "110" not in [r["commentId"] for r in rows] and len(rows) == 20
    assert all(r["rootCommentId"] == "100" and r["replyCount"] is None for r in rows)


def test_switch_on_complete_floor_sets_replies_read():
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=3, has_more=1), c(101, uid=2, replyid=100))]
    w.subs["100"] = [ok({"comments": [c(101, uid=2, replyid=100), c(102, uid=3, replyid=101),
                                      c(103, uid=7, replyid=102)], "has_more": False})]
    cl = client(w, sub=True)
    got = cl.list_comments(LINK)
    assert got[0]["repliesRead"] is True
    assert [s["commentId"] for s in cl.list_replies("100", 3)] == ["101", "102", "103"]
    rows = {r["commentId"]: r for r in got[1:]}
    assert set(rows) == {"101", "102"}                     # 号主写的 103 不成行
    assert rows["102"]["targetCommentId"] == "101"
    assert [t["commentId"] for t in rows["102"]["levelTwoComment"]] == ["103"]     # 号主回的正是 102
    assert rows["102"]["repliesRead"] is True


def test_expand_stops_on_error_and_no_button():
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=9, has_more=1)), floor(c(200, child_num=9, has_more=1))]
    w.subs["100"] = [{"status": "failed", "msg": "x", "result": {}}]
    cl = client(w, sub=True)
    got = cl.list_comments(LINK)
    assert all("repliesRead" not in x for x in got)          # 100 回了错误、200 没有按钮：都算没读全，不抛错
    w.subs["100"] = [{"status": "login", "msg": "", "result": {}}]
    with pytest.raises(AuthExpired):
        client(w, sub=True).list_comments(LINK)


def test_pages_are_spaced_3_to_8_seconds():
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    cl = client(w)
    cl.list_posts()
    assert cl.test_clock.slept == []                     # 第一次打开不停
    cl.test_clock.now += 2.0
    cl.list_comments(LINK)
    assert cl.test_clock.slept == [3.0]                  # rand 给 5 秒，已经过了 2 秒


def test_identity_read_and_mismatch():
    w = World()
    cl = client(w, {**STATE, "uid": ""})
    assert cl.finder_username == UID and cl.nickname == "我的号"
    assert w.opened[-1] == H.HOME
    w.restore = ok({"account_detail": {"userid": 8, "username": "别人"}})
    with pytest.raises(AuthExpired) as e:
        client(w).check_login()
    assert "另一个小黑盒号" in str(e.value)
    w.restore = ok({"account_info": {"userid": int(UID)}})   # 说登着，却读不到 uid：字段名可能改了，不当登录失效
    with pytest.raises(ChannelsError) as e:
        client(w, {**STATE, "uid": ""}).check_login()
    assert not isinstance(e.value, AuthExpired) and e.value.code is None


def test_check_login_swallows_risk_and_ping_skips_within_600_seconds():
    w = World()
    w.risk = True
    client(w).check_login()                              # 要验证说明号还登着
    w.risk = False
    cl = client(w)
    cl.ping()
    n = len(w.opened)
    cl.test_clock.now += 599
    cl.ping()
    assert len(w.opened) == n
    cl.test_clock.now += 2
    cl.ping()
    assert len(w.opened) == n + 1


def test_browser_busy_and_cookies():
    w = World()
    cl = client(w)
    cl.pool.busy = True
    with pytest.raises(BrowserBusyError) as e:
        cl.list_posts()
    assert e.value.code is None
    cl.pool.busy = False
    cl.list_posts()
    assert cl.pool.keys[-1] == "heybox:acct-heybox-test"
    cookies = cl.export_session()["cookies"]
    assert [(x["name"], x["value"]) for x in cookies] == [("user_heybox_id", "fresh")]
    cl2 = client(w, {**STATE, "profile": ""})
    cl2.list_posts()
    assert cl2.pool.keys[-1] == "heybox:" + profile_name("heybox", UID)
    cl2.release_browser()
    assert cl2.pool.closed == ["heybox:" + profile_name("heybox", UID)]


def test_element_js_keeps_ids_out_of_selectors():
    evil = '1"]; alert(1); //'
    js = H.root_item_js(evil)
    assert json.dumps(evil) in js and "getAttribute('data-comment-id')" in js
    assert H.load_all_js("100").count("comment-children__load-all") == 1


def test_child_num_missing_is_unknown_not_zero():
    w = World()
    w.trees[LINK] = [floor(c(100), c(101, replyid=100))]
    cl = client(w)
    got = cl.list_comments(LINK)
    assert got[0]["replyCount"] is None and "repliesRead" not in got[0]
    with pytest.raises(IncompleteReplies):
        cl.list_replies("100", 1)


def test_switch_on_expands_by_child_num_even_when_has_more_is_zero():
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=3, has_more=0), c(101, uid=2, replyid=100))]
    w.subs["100"] = [ok({"comments": [c(102, uid=3, replyid=100), c(103, uid=4, replyid=100)], "has_more": 0})]
    got = client(w, sub=True).list_comments(LINK)
    assert w.clicked == [("load_all", "100")]
    assert got[0]["repliesRead"] is True and len(got[0]["levelTwoComment"]) == 3


def test_unrendered_floor_is_not_expanded_and_not_waited_for():
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=9, has_more=1))]
    w.subs["100"] = [ok({"comments": [c(101, uid=2, replyid=100)], "has_more": False})]
    w.hidden = {"100"}
    cl = client(w, sub=True)
    got = cl.list_comments(LINK)
    assert w.clicked == [] and "repliesRead" not in got[0]
    assert cl.test_clock.slept == []                     # 没画出来的楼不轮询等按钮


def test_risk_dialog_after_expanding_is_risk_control():
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=9, has_more=1))]
    w.subs["100"] = [None]                               # 点了没取到 sub/comments
    w.risk_on_click = True
    with pytest.raises(RiskControl):
        client(w, sub=True).list_comments(LINK)


def test_unreadable_shapes_are_errors_not_empty():
    w = World()
    w.trees[LINK] = ok({"link": {"comment_num": 5}})     # 没有 comments 键，帖子却说有 5 条
    with pytest.raises(ChannelsError) as e:
        client(w).list_comments(LINK)
    assert e.value.code is None and "看不懂" in str(e.value)
    w.trees[LINK] = ok({"link": {"comment_num": 0}})
    assert client(w).list_comments(LINK) == []
    w.events_result = {"lastval": ""}
    with pytest.raises(ChannelsError):
        client(w).list_posts()
    w.events_result = {"lastval": "", "user": {"post_article_count": 0}}
    assert client(w).list_posts() == []


# ---- 浏览数（帖子页 tree 的 link.click → 作品的 readCount）----

def _tree_with_link(link):
    """一页读完的 tree，带帖子自己的 link（真样本 heybox-login-records.json：link.click 是整数）。"""
    return ok({"comments": [floor(c(100, child_num=0))], "has_more_floors": 0, "total_page": 1, "link": link})


def test_tree_click_becomes_read_count_on_next_list_posts():
    """列表接口（profile/events）不带浏览数：读评论时从 tree 的 link.click 记下，下一次 list_posts 交给 service。"""
    w = World()
    w.moments = [_moment()]
    w.trees[LINK] = _tree_with_link({"click": 11, "comment_num": 1})
    cl = client(w)
    assert "readCount" not in cl.list_posts()[0]        # 还没读过评论：不给这个键（service 沿用库里的），不写 0
    cl.list_comments(LINK)
    assert cl.list_posts()[0]["readCount"] == 11
    w.trees[LINK] = _tree_with_link({"click": "12", "comment_num": 1})     # 字符串形式的整数也认
    cl.list_comments(LINK)
    assert cl.list_posts()[0]["readCount"] == 12
    w.trees[LINK] = _tree_with_link({"click": 0, "comment_num": 1})        # 平台明说是 0 就是 0
    cl.list_comments(LINK)
    assert cl.list_posts()[0]["readCount"] == 0


@pytest.mark.parametrize("link", [{"comment_num": 1}, None, "x"])
def test_tree_without_click_leaves_read_count_out_and_keeps_the_last_one(link):
    w = World()
    w.moments = [_moment()]
    w.trees[LINK] = _tree_with_link(link)
    cl = client(w)
    cl.list_comments(LINK)
    assert "readCount" not in cl.list_posts()[0]        # 没 click：不给键，不当 0
    w.trees[LINK] = _tree_with_link({"click": 11})
    cl.list_comments(LINK)
    w.trees[LINK] = _tree_with_link(link)
    cl.list_comments(LINK)
    assert cl.list_posts()[0]["readCount"] == 11        # 后来那次没 click：不盖掉记下的


@pytest.mark.parametrize("bad", ["abc", "1.2万", "", "²", "１２", None, True, False, -1, "-3", 1.5, [], {}])
def test_tree_click_not_a_count_is_ignored(bad):
    w = World()
    w.moments = [_moment()]
    w.trees[LINK] = _tree_with_link({"click": bad})
    cl = client(w)
    cl.list_comments(LINK)
    assert "readCount" not in cl.list_posts()[0]
    w.trees[LINK] = _tree_with_link({"click": 11})
    cl.list_comments(LINK)
    w.trees[LINK] = _tree_with_link({"click": bad})
    cl.list_comments(LINK)
    assert cl.list_posts()[0]["readCount"] == 11


def test_read_count_flows_into_the_post_table_and_survives_a_restart():
    """接上 service：第一轮读评论时记下浏览数，下一轮（评论数没变、不重读 tree）写进作品表；
    程序重启（客户端记的没了）也不把库里的盖成 0。"""
    from sph_reply import service
    from sph_reply.config import load_config
    from sph_reply.store import Store
    w = World()
    w.moments = [_moment(comment_num=1)]
    w.trees[LINK] = _tree_with_link({"click": 11, "comment_num": 1})
    store, cfg = Store(), load_config()
    cl = client(w)
    service.sync(cl, store, cfg, now=1772600000)
    assert store.get_post(LINK)["read_count"] == 0       # 第一轮：list_posts 在读评论之前，还没有数
    opened = len(w.opened)
    service.sync(cl, store, cfg, now=1772600015)
    assert store.get_post(LINK)["read_count"] == 11
    assert len(w.opened) == opened + 1                   # 评论数没变：只开了主页，没为浏览数多开帖子页
    service.sync(client(w), store, cfg, now=1772600030)  # 新客户端＝重启
    assert store.get_post(LINK)["read_count"] == 11


# ================================================================ 任务 3：回复（一级评论和楼中楼）＋回读核对（假浏览器）

def _new_id_of(create):
    """假页面自己取新评论 id 的小函数（和被测代码同样的取法，故意不 import 它的私有函数）。"""
    result = (create.get("result") if isinstance(create, dict) else None) or {}
    if not isinstance(result, dict):
        return None
    comment = result.get("comment")
    if isinstance(comment, dict) and isinstance(comment.get("comment"), list):
        comment = comment["comment"]
    if isinstance(comment, list):
        first = comment[0] if comment else None
        return first.get("commentid") if isinstance(first, dict) else None
    cands = [result.get("commentid"), comment.get("commentid") if isinstance(comment, dict) else None,
             result.get("comment_id")]
    return next((x for x in cands if x), None)


class ReplyWorld(World):
    """在 World 上加：页面上画出了哪些评论、点评论正文后的回复框、输入、点「发送」、发完平台上多出新回复。"""

    def __init__(self):
        super().__init__()
        self.reply_for = None           # 点了哪条评论的正文（回复框指着它）
        self.target_text = None         # 回复对象那块的文字（None＝照实显示 reply_for 的正文）
        self.editor_text = None         # 编辑器里显示的文字（None＝照实显示输进去的）
        self.focused = False
        self.input_text = ""
        self.send_ready = True
        self.send_button = True
        self.create = ok({"comment": [{"commentid": 999}]})      # 真页面的形状
        self.create_status = 200
        self.create_hits = None         # 不是 None 就原样当点「发送」的结果
        self.send_raises = None
        self.insert_raises = None
        self.target_after_typing = None # 不是 None：输入之后回复对象那块变成这段文字（回复框被换掉）
        self.readback_into = "tree"     # 发成功后新回复出现在哪：tree（随楼带回）／subs（要点展开）／None（没出现）
        self.gate = ["allowed"]         # 评论权限关卡：每求值一次 REPLY_GATE_JS 取下一个，取完停在最后一个
        self.gate_i = -1                # 已经取到第几个（-1＝还没取过，现在的关卡是第一个）
        self.gate_evals = 0             # REPLY_GATE_JS 一共求值了几次
        self.gate_on_click = False      # True：点评论正文的那一下，关卡也往后走一格（页面在点之前才变）
        self.gate_after_typing = None   # 不是 None：输入文字后关卡换成这一串
        self.gate_reopen = None         # 不是 None：同一次发送里第二次打开帖子页后，关卡换成这一串（gate_i 归 -1）
        self.permission_reopen = None   # 不是 None：重开（第二次打开）时权限接口的 body 换成 permission_reopen[0]（里面放 None＝重开时没等到）
        self.editor_click_fails = False # True：点编辑器返回 False（点不到）
        self.link_opens = 0             # 打开帖子页的次数
        self.box_opens = True           # False：关卡放行、点了评论正文，回复框也不出来
        self.send_point = "send"        # 点「发送」前 SEND_POINT_JS 的结果（按钮在、回复框在时）
        self.after_send = None          # 点「发送」后没等到响应时 AFTER_SEND_JS 的结果
        self.after_send_raises = None   # 不是 None：求值 AFTER_SEND_JS 时抛这个
        self.unanswered = []            # 点「发送」后发出了、但没收到响应的请求（page.unanswered）
        self.actions = []

    def _gate_now(self):
        return self.gate[max(self.gate_i, 0)]

    def _gate_open(self):
        return self._gate_now() == "allowed"

    def _raws(self):
        for f in self.all_floors():
            yield from f["comment"]
        for pages in self.subs.values():
            for p in pages:
                yield from (p or {}).get("result", {}).get("comments", [])

    def _text(self, cid):
        return next((r["text"] for r in self._raws() if str(r["commentid"]) == cid), None)

    def _ids(self):
        return {str(r["commentid"]) for r in self._raws()}

    def capture(self, url, paths):
        self.reply_for, self.focused, self.input_text = None, False, ""
        if url.startswith(H.LINK_URL):
            self.link_opens += 1
            if self.link_opens == 2 and self.gate_reopen is not None:
                self.gate, self.gate_i = list(self.gate_reopen), -1
            if self.link_opens == 2 and self.permission_reopen is not None:
                self.permission = self.permission_reopen[0]
        return super().capture(url, paths)

    def evaluate(self, expr):
        self.actions.append(("evaluate", expr))
        if expr == H.REPLY_GATE_JS:
            self.gate_evals += 1
            self.gate_i = min(self.gate_i + 1, len(self.gate) - 1)
            return self.gate[self.gate_i]
        if expr == H.REPLY_READY_JS:
            return self.reply_for is not None and self._gate_open()
        if expr == H.TARGET_TEXT_JS:
            if self.reply_for is None:
                return None
            return self.target_text if self.target_text is not None else self._text(self.reply_for)
        if expr == H.EDITOR_TEXT_JS:
            if self.reply_for is None:
                return None
            return self.editor_text if self.editor_text is not None else self.input_text
        if expr == H.SEND_READY_JS:
            return bool(self.input_text) and self.send_ready and self._gate_open()
        if expr == H.SEND_POINT_JS:
            if not self.send_button or self.reply_for is None:
                return "none"
            if isinstance(self.send_point, list):     # 按顺序给，给完停在最后一个
                self.point_i = min(getattr(self, "point_i", -1) + 1, len(self.send_point) - 1)
                return self.send_point[self.point_i]
            return self.send_point
        if expr == H.AFTER_SEND_JS:
            if self.after_send_raises is not None:
                raise self.after_send_raises
            return self.after_send
        for cid in self._ids():
            for js in (H.root_content_js(cid), H.sub_content_js(cid)):
                if expr == H.present_js(js):
                    return cid not in self.hidden
                if expr == H.text_of_js(js):
                    return None if cid in self.hidden else self._text(cid)
                if expr == H.same_text_count_js(js):
                    if cid in self.hidden:
                        return None
                    return sum(1 for o in self._ids() if o != cid and o not in self.hidden
                               and self._text(o) == self._text(cid))
        return super().evaluate(expr)

    def click(self, js):
        self.actions.append(("click", js))
        if js == H.EDITOR_JS:
            if self.reply_for is None or self.editor_click_fails:
                return False
            self.focused = True
            return True
        for cid in self._ids():
            if js in (H.root_content_js(cid), H.sub_content_js(cid)) and cid not in self.hidden:
                if self.gate_on_click:
                    self.gate_i = min(self.gate_i + 1, len(self.gate) - 1)
                if self._gate_open() and self.box_opens:    # 关卡关着：真页面先看 commentDisabled 就返回，回复框不展开
                    self.reply_for = cid
                return True
        return False

    def insert_text(self, text):
        self.actions.append(("insert_text", text))
        if self.insert_raises is not None:
            raise self.insert_raises
        if self.focused:
            self.input_text += text
        if self.target_after_typing is not None:
            self.target_text = self.target_after_typing
        if self.gate_after_typing is not None:
            self.gate, self.gate_i = list(self.gate_after_typing), -1

    def _root_of(self, cid):
        for f in self.all_floors():
            if any(str(r["commentid"]) == cid for r in f["comment"]):
                return f
        for root, pages in self.subs.items():
            for p in pages:
                if any(str(r["commentid"]) == cid for r in (p or {}).get("result", {}).get("comments", [])):
                    return next(f for f in self.all_floors() if str(f["comment"][0]["commentid"]) == root)
        return None

    def click_capture(self, js, paths):
        if js == H.SEND_BTN_JS:
            self.actions.append(("send", self.reply_for, self.input_text))
            if self.send_raises is not None:
                raise self.send_raises
            if not self.send_button or self.reply_for is None:
                return None
            if self.create_hits is not None:
                return self.create_hits
            new = _new_id_of(self.create)
            if self.create_status == 200 and isinstance(self.create, dict) and self.create.get("status") == "ok" and new:
                f = self._root_of(self.reply_for)
                row = c(new, uid=int(UID), replyid=int(self.reply_for), is_link_owner=1)
                if self.readback_into == "tree":
                    f["comment"].append(row)
                elif self.readback_into == "subs":
                    root = str(f["comment"][0]["commentid"])
                    self.subs.setdefault(root, []).append(ok({"comments": [row], "has_more": False}))
            return [hit(H.CREATE, self.create, self.create_status)]
        self.actions.append(("click_capture", js))
        return super().click_capture(js, paths)


class ReplyPage(FakePage):
    @property
    def unanswered(self):
        return list(self.world.unanswered)

    def click(self, element_js):
        return self.world.click(element_js)

    def insert_text(self, text):
        self.world.insert_text(text)


class ReplyPool(FakePool):
    @contextmanager
    def page(self, key, profile_dir, cookies=None):
        if self.busy:
            raise BrowserBusy("忙")
        self.keys.append(key)
        yield ReplyPage(self.world)


def reply_client(world, *, pages=3):
    clock = Clock()
    cl = HeyboxClient(ReplyPool(world), sleep=clock.sleep, clock=clock, rand=lambda a, b: 5.0)
    cl.import_session(dict(STATE))
    cl.configure({"sync": {"comment_pages": pages, "reply_sub_comments": False}})
    cl.test_clock = clock
    return cl


def _clicks(w):
    return [a for a in w.actions if a[0] in ("click", "click_capture", "insert_text", "send")]


def test_reply_clicks_types_sends_and_confirms():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0)), floor(c(200, child_num=0))]
    cl = reply_client(w)
    cl.reply(LINK, {"commentId": "100"}, "谢谢\n支持")
    assert _clicks(w) == [("click", H.root_content_js("100")), ("click", H.EDITOR_JS),
                          ("insert_text", "谢谢 支持"), ("send", "100", "谢谢 支持")]
    assert w.opened == [H.link_url(LINK), H.link_url(LINK)]          # 打开一次，回读再打开一次
    assert H.READBACK_DELAY in cl.test_clock.slept


def test_reply_to_sub_row_expands_and_clicks_sub_content():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=2, has_more=1), c(101, uid=2, replyid=100))]
    w.subs["100"] = [ok({"comments": [c(102, uid=3, replyid=101)], "has_more": False})]
    reply_client(w).reply(LINK, {"commentId": "102", "rootCommentId": "100"}, "好")
    clicks = _clicks(w)
    assert clicks[0] == ("click_capture", H.load_all_js("100"))
    assert ("click", H.sub_content_js("102")) in clicks
    assert clicks[-1] == ("send", "102", "好")


def test_target_mismatch_is_not_sent():
    """Review Focus 2：回复框指着别的评论 → 不输入、不发。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.target_text = "别的评论的正文"
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT and "回复对象不是这条评论" in str(e.value)
    assert not any(a[0] in ("insert_text", "send") for a in w.actions)


def test_editor_text_mismatch_is_not_sent():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.editor_text = "上次的草稿谢谢"
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT and "文字和要发的不一致" in str(e.value)
    assert not any(a[0] == "send" for a in w.actions)


def test_comment_not_on_any_page_is_not_sent():
    """Review Focus 4：读完所有页都没有这条评论（删了）→ 没发出；滚不出下一页、没读完也一样。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.more_pages[LINK] = [[floor(c(200, child_num=0))]]
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "555"}, "谢谢")
    assert e.value.code == NOT_SENT and str(e.value) == H.NOT_FOUND_TEXT == "帖子页上没找到这条评论，这次没发"
    assert _clicks(w) == [] and len(w.opened) == 1 and w.served == [2]
    w2 = ReplyWorld()
    w2.trees[LINK] = [floor(c(100, child_num=0))]
    w2.more_pages[LINK] = [None, None, [floor(c(555, child_num=0))]]       # 滚两次都没取到：没读完
    with pytest.raises(ChannelsError) as e:
        reply_client(w2).reply(LINK, {"commentId": "555"}, "谢谢")
    assert e.value.code == NOT_SENT and str(e.value) == H.NOT_FOUND_TEXT
    assert _clicks(w2) == [] and w2.served == [0, 0]


def test_comment_not_rendered_is_not_sent():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.hidden = {"100"}
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT and "点不到这条评论" in str(e.value)
    assert not any(a[0] in ("insert_text", "send") for a in w.actions)


def test_owner_already_replied_is_not_sent():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=1), c(101, uid=int(UID), replyid=100))]
    with pytest.raises(AlreadyReplied) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT and not isinstance(e.value, RepliesUnreadable)
    assert _clicks(w) == []


def test_sub_row_owner_reply_must_target_it():
    def world():
        w = ReplyWorld()
        w.trees[LINK] = [floor(c(100, child_num=3), c(101, uid=2, replyid=100), c(102, uid=3, replyid=100),
                               c(103, uid=int(UID), replyid=101))]
        return w

    w = world()
    reply_client(w).reply(LINK, {"commentId": "102", "rootCommentId": "100"}, "好")     # 号主回的是 101，不是 102
    assert _clicks(w)[-1] == ("send", "102", "好")
    w = world()
    with pytest.raises(AlreadyReplied):
        reply_client(w).reply(LINK, {"commentId": "101", "rootCommentId": "100"}, "好")
    assert _clicks(w) == []
    w = world()
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "109", "rootCommentId": "100"}, "好")
    assert e.value.code == NOT_SENT and str(e.value) == H.NOT_FOUND_TEXT


def test_incomplete_floor_needs_person_check():
    def world():
        w = ReplyWorld()
        w.trees[LINK] = [floor(c(100, child_num=5, has_more=1), c(101, uid=2, replyid=100))]
        return w                                          # 没有「全部 N 条回复」可点：读不全

    w = world()
    with pytest.raises(RepliesUnreadable) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT and "小黑盒" in str(e.value)
    assert not any(a[0] in ("insert_text", "send") for a in w.actions)
    w = world()
    reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢", person_checked=True)
    assert _clicks(w)[-1] == ("send", "100", "谢谢")


def test_owner_reply_found_after_expanding_is_already_replied_even_with_person_check():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=2, has_more=1), c(101, uid=2, replyid=100))]
    w.subs["100"] = [ok({"comments": [c(102, uid=int(UID), replyid=101)], "has_more": False})]
    with pytest.raises(AlreadyReplied):
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢", person_checked=True)


@pytest.mark.parametrize("create, status, hits, error, code", [
    ({"status": "login", "msg": "", "result": {}}, 200, None, AuthExpired, None),
    ({"status": "failed", "msg": "请完成安全验证", "result": {}}, 200, None, RiskControl, "any"),
    ({"status": "failed", "msg": "你已被禁言", "result": {}}, 200, None, RiskControl, "any"),
    ({"status": "failed", "msg": "内容含敏感词", "result": {}}, 200, None, ChannelsError, H.REJECTED),
    ({"status": "failed", "msg": "评论字数超出限制", "result": {}}, 200, None, ChannelsError, H.REJECTED),
    ({"status": "ok", "msg": "", "result": {}}, 200, None, NeedsManualCheck, None),
    ({"status": "ok", "msg": "", "result": {"commentid": 999}}, 502, None, NeedsManualCheck, None),
    ({"status": "login", "msg": "", "result": {}}, 503, None, NeedsManualCheck, None),      # 5xx 不管 body 写什么
    ("<html>", 200, None, NeedsManualCheck, None),
    ({"msg": "没有 status"}, 200, None, NeedsManualCheck, None),
    (None, 200, [], NeedsManualCheck, None),
])
def test_create_results(create, status, hits, error, code):
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.create, w.create_status, w.create_hits = create, status, hits
    with pytest.raises(error) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert type(e.value) is error
    if code == "any":
        assert e.value.code is not None
    else:
        assert e.value.code == code
    assert len(w.opened) == 1                             # 没有成功就不回读


def test_readback_from_expanded_sub_comments():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.readback_into = "subs"
    reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert _clicks(w)[-1] == ("click_capture", H.load_all_js("100"))


def test_readback_miss_is_needs_manual_check_after_10_pages():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.readback_into = None
    w.subs["100"] = [ok({"comments": [c(1000 + i, uid=2, replyid=100)], "has_more": True}) for i in range(12)]
    with pytest.raises(NeedsManualCheck) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert str(e.value) == H.UNCONFIRMED_TEXT
    assert sum(1 for a in w.actions if a == ("click_capture", H.load_all_js("100"))) == H.READBACK_PAGES


def test_readback_error_is_needs_manual_check():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.readback_into = None
    real_capture = w.capture

    def capture(url, paths):
        out = real_capture(url, paths)
        if len(w.opened) == 2:
            w.restore = {"status": "login", "msg": "", "result": {}}
            return [hit(H.RESTORE, w.restore)]
        return out

    w.capture = capture
    with pytest.raises(NeedsManualCheck):
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")


def test_browser_error_after_send_is_needs_manual_check_and_button_gone_is_not_sent():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.send_raises = CdpError("click_capture", "断线")
    with pytest.raises(NeedsManualCheck):
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.send_button = False
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT and not isinstance(e.value, NeedsManualCheck)


def test_send_never_ready_is_not_sent():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.send_ready = False
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT
    assert not any(a[0] == "send" for a in w.actions)


# ---- 评论权限关卡：关着就不点、不输、不发（报关卡自己的原因，code=NOT_SENT）

OK_EVIDENCE = "。证据：权限接口 HTTP 200，status=ok，post_comment_permission=1"


def test_gate_checking_then_allowed_sends():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.gate = ["checking"] * 3 + ["allowed"]
    cl = reply_client(w)
    cl.reply(LINK, {"commentId": "100"}, "谢谢")
    assert _clicks(w) == [("click", H.root_content_js("100")), ("click", H.EDITOR_JS),
                          ("insert_text", "谢谢"), ("send", "100", "谢谢")]
    assert cl.test_clock.slept.count(H.POLL_STEP) >= 3


@pytest.mark.parametrize("state,text", [("denied", H.GATE_DENIED_TEXT), ("grey", H.GATE_GREY_TEXT),
                                        ("error", H.GATE_ERROR_TEXT)])
def test_gate_closed_is_not_sent_without_clicking(state, text):
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.gate = [state]
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    label = H.GATE_LABELS[state]
    assert type(e.value) is ChannelsError and e.value.code == NOT_SENT
    assert str(e.value) == text + OK_EVIDENCE + f"；网页关卡停在「{label}」" + (f"；重开过一次帖子页（第一次：权限接口 HTTP 200，status=ok，post_comment_permission=1；停在「{label}」）"
                                                                       if state == "error" else "")
    assert _clicks(w) == []
    assert w.gate_evals == (2 if state == "error" else 1)       # 没权限、灰的不等不重开；出错重开一次（重开后还是出错）
    assert len(w.opened) == (2 if state == "error" else 1)


def test_gate_checking_forever_is_not_sent():
    """校验中等满：重开一次帖子页再等满，还是校验中才没发出，原因写重开过。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.gate = ["checking"]
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert type(e.value) is ChannelsError and e.value.code == NOT_SENT
    assert str(e.value) == H.GATE_CHECKING_TEXT + OK_EVIDENCE + ("；网页关卡停在「评论权限校验中」；重开过一次帖子页（第一次：权限接口 HTTP 200，status=ok，"
                                                                    "post_comment_permission=1；停在「评论权限校验中」）")
    assert "第一次：" in str(e.value)
    assert _clicks(w) == []
    assert w.opened == [H.link_url(LINK)] * 2
    assert w.gate_evals == 2 * (int(H.GATE_WAIT / H.POLL_STEP) + 1)


@pytest.mark.parametrize("gate", [["none"], [None], [7]])
def test_gate_none_waits_then_tries_as_before(gate):
    """页面上找不到回复框、脚本返回的不是字符串：当「还不知道」，等满后照旧往下点，由「回复框没出来」兜住。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.gate = gate
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert type(e.value) is ChannelsError and e.value.code == NOT_SENT
    assert str(e.value) == H.NO_INPUT_TEXT + OK_EVIDENCE + "；网页关卡停在「" + H.GATE_LABELS.get(gate[0], "看不懂") + "」"
    assert _clicks(w) == [("click", H.root_content_js("100"))]
    first_click = next(i for i, a in enumerate(w.actions) if a[0] == "click")
    before = sum(1 for a in w.actions[:first_click] if a == ("evaluate", H.REPLY_GATE_JS))
    assert before == int(H.GATE_WAIT / H.POLL_STEP) + 1          # 点之前等满；点之后 _raise_if_gated 还会再看一次
    assert w.gate_evals == before + 1


def test_gate_closes_after_click_reports_the_gate():
    """点评论时关卡还放行、点下去之后关了：回复框没出来，报关卡的原因，不报「回复框没出来」。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.gate = ["allowed", "error"]
    w.gate_on_click = True
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert type(e.value) is ChannelsError and e.value.code == NOT_SENT
    assert str(e.value) == H.GATE_ERROR_TEXT + OK_EVIDENCE + "；网页关卡停在「评论权限获取失败」"
    assert w.opened == [H.link_url(LINK)]                       # 点了评论以后才关的不重开
    assert not any(a[0] in ("insert_text", "send") for a in w.actions)


def test_gate_closes_while_typing_is_not_sent():
    """输完字时关卡关了：「发送」一直点不了，报关卡的原因，不报 SEND_NOT_READY_TEXT。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.gate = ["allowed"]
    w.gate_after_typing = ["denied"]
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert type(e.value) is ChannelsError and e.value.code == NOT_SENT
    assert str(e.value) == H.GATE_DENIED_TEXT + OK_EVIDENCE + "；网页关卡停在「暂无评论权限」"
    assert not any(a[0] == "send" for a in w.actions)


def test_gate_checked_right_before_send():
    """正常路径上关卡只求值两次：点评论前一次、按「发送」前一次；第二次不是放行就不按。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.gate = ["allowed", "checking"]
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert type(e.value) is ChannelsError and e.value.code == NOT_SENT
    assert str(e.value) == H.GATE_CHECKING_TEXT + OK_EVIDENCE + "；网页关卡停在「评论权限校验中」"
    assert w.gate_evals == 2
    assert w.opened == [H.link_url(LINK)]                       # 按发送前才变的不重开
    assert not any(a[0] == "send" for a in w.actions)


def test_gate_none_right_before_send_is_gone():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.gate = ["allowed", "none"]
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert type(e.value) is ChannelsError and e.value.code == NOT_SENT
    assert str(e.value) == H.SEND_GONE_TEXT + OK_EVIDENCE + "；网页关卡停在「没找到回复框」"
    assert not any(a[0] == "send" for a in w.actions)


def _gate_world(gate, **over):
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.gate = gate
    for k, v in over.items():
        setattr(w, k, v)
    return w


def _reply_error(w, cl=None):
    with pytest.raises(ChannelsError) as e:
        (cl or reply_client(w)).reply(LINK, {"commentId": "100"}, "谢谢")
    return e.value


@pytest.mark.parametrize("hits,want", [
    ([hit(H.PERMISSION, ok({"post_comment_permission": 0}))], "权限接口 HTTP 200，status=ok，post_comment_permission=0"),
    ([hit(H.PERMISSION, {"status": "failed", "msg": "某某说不行", "code": 1001, "result": {}})],
     "权限接口 HTTP 200，status=failed，错误码=1001，没有 post_comment_permission"),
    ([hit(H.PERMISSION, "<html>", 502)], "权限接口 HTTP 502，返回的不是 JSON"),
    ([hit(H.PERMISSION, "", 200)], "权限接口 HTTP 200，没有内容"),
    ([hit(H.PERMISSION, " \n ", 200)], "权限接口 HTTP 200，没有内容"),
    ([hit(H.PERMISSION, ok({"post_comment_permission": "ok\n"}))],
     "权限接口 HTTP 200，status=ok，post_comment_permission=（看不懂）"),
    ([], "权限接口没等到响应"),
    ([hit(H.TREE, ok({}))], "权限接口没等到响应"),
    ([hit(H.PERMISSION, ok({"post_comment_permission": "很长的中文"}))],
     "权限接口 HTTP 200，status=ok，post_comment_permission=（看不懂）"),
    ([hit(H.PERMISSION, {"post_comment_permission": True})], "权限接口 HTTP 200，post_comment_permission=true"),
    ([hit(H.PERMISSION, ok({"error_code": "E_X", "post_comment_permission": None}))],
     "权限接口 HTTP 200，status=ok，错误码=E_X，post_comment_permission=null"),
    ([hit(H.PERMISSION, ok({"post_comment_permission": 0})), hit(H.PERMISSION, ok({"post_comment_permission": 1}))],
     "权限接口 HTTP 200，status=ok，post_comment_permission=1"),
])
def test_permission_evidence_shapes(hits, want):
    assert H.permission_evidence(hits) == want


def test_gate_denied_reason_carries_evidence_and_does_not_reopen():
    w = _gate_world(["denied"], permission=ok({"post_comment_permission": 0}))
    e = _reply_error(w)
    assert str(e) == (H.GATE_DENIED_TEXT + "。证据：权限接口 HTTP 200，status=ok，post_comment_permission=0；"
                      "网页关卡停在「暂无评论权限」")
    assert type(e) is ChannelsError and e.code == NOT_SENT
    assert w.opened == [H.link_url(LINK)] and _clicks(w) == []


def test_gate_checking_reopens_once_then_sends():
    w = _gate_world(["checking"], gate_reopen=["allowed"])
    cl = reply_client(w)
    cl._rand = lambda a, b: 30.0                # 页面间隔 30 秒：等关卡花了 GATE_WAIT，重开前要补停差额
    cl.reply(LINK, {"commentId": "100"}, "谢谢")
    assert w.opened == [H.link_url(LINK)] * 3   # 打开、重开、回读
    assert 30.0 - H.GATE_WAIT in cl.test_clock.slept
    assert _clicks(w) == [("click", H.root_content_js("100")), ("click", H.EDITOR_JS),
                          ("insert_text", "谢谢"), ("send", "100", "谢谢")]


def test_gate_error_twice_is_not_sent_with_evidence():
    w = _gate_world(["error"], permission={"status": "failed", "msg": "x", "code": 500})
    e = _reply_error(w)
    assert type(e) is ChannelsError and e.code == NOT_SENT
    assert str(e) == (H.GATE_ERROR_TEXT + "。证据：权限接口 HTTP 200，status=failed，错误码=500，没有 post_comment_permission；"
                      "网页关卡停在「评论权限获取失败」；重开过一次帖子页（第一次：权限接口 HTTP 200，status=failed，错误码=500，"
                      "没有 post_comment_permission；停在「评论权限获取失败」）")
    assert len(w.opened) == 2 and _clicks(w) == []


def test_gate_error_then_denied_after_reopen():
    w = _gate_world(["error"], gate_reopen=["denied"])
    e = _reply_error(w)
    assert type(e) is ChannelsError and e.code == NOT_SENT
    assert str(e) == H.GATE_DENIED_TEXT + OK_EVIDENCE + ("；网页关卡停在「暂无评论权限」；重开过一次帖子页（第一次：权限接口 HTTP 200，status=ok，"
                                                                    "post_comment_permission=1；停在「评论权限获取失败」）")
    assert len(w.opened) == 2 and _clicks(w) == []


def test_gate_reopen_keeps_first_evidence_when_it_differs():
    w = _gate_world(["error"], gate_reopen=["denied"], permission=None, permission_reopen=[ok({"post_comment_permission": 0})])
    e = _reply_error(w)
    assert type(e) is ChannelsError and e.code == NOT_SENT
    assert str(e) == (H.GATE_DENIED_TEXT + "。证据：权限接口 HTTP 200，status=ok，post_comment_permission=0；"
                      "网页关卡停在「暂无评论权限」；重开过一次帖子页（第一次：权限接口没等到响应；停在「评论权限获取失败」）")


def test_reopen_open_also_watches_permission():
    w = _gate_world(["checking"], gate_reopen=["allowed"])
    reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert H.PERMISSION in w.capture_paths[0] and H.PERMISSION in w.capture_paths[1] and H.PERMISSION not in w.capture_paths[2]


def test_send_not_ready_reason_carries_exact_evidence():
    w = _gate_world(["allowed"], send_ready=False)
    e = _reply_error(w)
    assert type(e) is ChannelsError and e.code == NOT_SENT
    assert str(e) == H.SEND_NOT_READY_TEXT + OK_EVIDENCE + "；网页关卡停在「放行」"


def test_second_send_on_same_client_does_not_inherit_state():
    w = _gate_world(["error"])
    cl = reply_client(w)
    first = _reply_error(w, cl)
    assert "重开过一次帖子页" in str(first)
    w.gate, w.gate_i, w.link_opens, w.permission = ["denied"], -1, 0, ok({"post_comment_permission": 0})
    second = _reply_error(w, cl)
    assert str(second) == (H.GATE_DENIED_TEXT + "。证据：权限接口 HTTP 200，status=ok，post_comment_permission=0；"
                           "网页关卡停在「暂无评论权限」")
    assert "重开过" not in str(second)


def test_editor_click_fails_while_gate_closed_reports_gate():
    w = _gate_world(["allowed", "error"], editor_click_fails=True)
    e = _reply_error(w)
    assert type(e) is ChannelsError and e.code == NOT_SENT
    assert str(e) == H.GATE_ERROR_TEXT + OK_EVIDENCE + "；网页关卡停在「评论权限获取失败」"
    assert not any(a[0] in ("insert_text", "send") for a in w.actions)


def test_editor_click_fails_while_gate_open_is_no_input():
    w = _gate_world(["allowed"], editor_click_fails=True)
    e = _reply_error(w)
    assert type(e) is ChannelsError and e.code == NOT_SENT
    assert str(e) == H.NO_INPUT_TEXT + OK_EVIDENCE + "；网页关卡停在「放行」"


def test_client_keeps_only_evidence_string_not_raw_response():
    w = _gate_world(["allowed"], permission={"status": "ok", "msg": "私密昵称", "result": {"post_comment_permission": 1}})
    cl = reply_client(w)
    cl.reply(LINK, {"commentId": "100"}, "谢谢")
    assert isinstance(cl._permission_seen, str) and "私密昵称" not in cl._permission_seen
    assert not hasattr(cl, "_watched")


def test_no_input_reason_carries_evidence():
    w = _gate_world(["allowed"], box_opens=False)
    e = _reply_error(w)
    assert type(e) is ChannelsError and e.code == NOT_SENT
    assert str(e) == H.NO_INPUT_TEXT + OK_EVIDENCE + "；网页关卡停在「放行」"


def test_permission_not_seen_is_in_evidence():
    w = _gate_world(["denied"], permission=None)
    assert "证据：权限接口没等到响应；网页关卡停在「暂无评论权限」" in str(_reply_error(w))


def test_evidence_has_no_private_fields():
    w = _gate_world(["denied"], permission={"status": "ok", "msg": "私密昵称", "result": {
        "post_comment_permission": 0, "userid": int(UID), "nickname": "私密昵称"}})
    cl = reply_client(w)
    with pytest.raises(ChannelsError) as e:
        cl.reply(LINK, {"commentId": "100"}, "独一无二的回复")
    reason = str(e.value)
    assert "证据" in reason
    assert "私密昵称" not in reason and UID not in reason and "独一无二的回复" not in reason


def test_only_reply_open_watches_permission():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert H.PERMISSION in w.capture_paths[0] and H.PERMISSION not in w.capture_paths[1]
    w2 = World()
    w2.trees[LINK] = [floor(c(100, child_num=0))]
    client(w2).list_comments(LINK)
    assert all(H.PERMISSION not in paths for paths in w2.capture_paths)


def test_success_path_unchanged_with_permission():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0)), floor(c(200, child_num=0))]
    reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢\n支持")
    assert _clicks(w) == [("click", H.root_content_js("100")), ("click", H.EDITOR_JS),
                          ("insert_text", "谢谢 支持"), ("send", "100", "谢谢 支持")]


def test_errors_before_send():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    cl = reply_client(w)
    with pytest.raises(ChannelsError) as e:
        cl.reply(LINK, {"commentId": "100"}, "  ")
    assert e.value.code == NOT_SENT and w.opened == []           # 文字先处理，不打开页面
    with pytest.raises(ChannelsError) as e:
        cl.reply(LINK, {"commentId": ""}, "谢谢")
    assert e.value.code == NOT_SENT and w.opened == []
    w.trees[LINK] = {"status": "failed", "msg": "帖子不存在", "result": {}}
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT                               # 读页面的一般错误：明确没发出
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.restore = {"status": "login", "msg": "", "result": {}}
    with pytest.raises(AuthExpired):
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    w.restore = ok({"account_detail": {"userid": int(UID)}})
    w.risk = True
    with pytest.raises(RiskControl):
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    w.risk = False
    rc = reply_client(w)
    rc.pool.busy = True
    with pytest.raises(BrowserBusyError) as e:
        rc.reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT


def test_same_text_elsewhere_on_page_is_not_sent():
    """回复对象那块只显示正文：页面上有一字不差的别的评论，就核对不出点到的是哪条，不发。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0, text="沙发")), floor(c(200, child_num=0, text="沙发"))]
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT and str(e.value) == H.SAME_TEXT_TEXT
    assert _clicks(w) == []
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0, text="沙发")), floor(c(200, child_num=0, text="沙发"))]
    w.hidden = {"200"}                                    # 一样的那条没画出来：点不偏到它，照发
    reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert _clicks(w)[-1] == ("send", "100", "谢谢")


def test_target_changed_while_typing_is_not_sent():
    """Review Focus 2：输入过程中回复框被换成别的评论 → 按「发送」前的第二次核对拦下。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.target_after_typing = "别的评论的正文"
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT and str(e.value) == H.WRONG_TARGET_TEXT
    assert ("insert_text", "谢谢") in w.actions and not any(a[0] == "send" for a in w.actions)


def test_browser_error_before_send_is_not_sent():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.insert_raises = CdpError("insert_text", "断线")
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT and not isinstance(e.value, NeedsManualCheck)


def test_unexpected_error_after_send_is_needs_manual_check(monkeypatch):
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    cl = reply_client(w)

    def boom(tab, hits):
        raise ValueError("意料之外")

    monkeypatch.setattr(cl, "_judge_create", boom)
    with pytest.raises(NeedsManualCheck):
        cl.reply(LINK, {"commentId": "100"}, "谢谢")


def test_sub_row_incomplete_floor_needs_person_check():
    def world():
        w = ReplyWorld()
        w.trees[LINK] = [floor(c(100, child_num=5, has_more=1), c(101, uid=2, replyid=100))]
        return w                                          # 没有「全部 N 条回复」可点：读不全

    w = world()
    with pytest.raises(RepliesUnreadable) as e:
        reply_client(w).reply(LINK, {"commentId": "101", "rootCommentId": "100"}, "好")
    assert e.value.code == NOT_SENT and not any(a[0] == "send" for a in w.actions)
    w = world()
    reply_client(w).reply(LINK, {"commentId": "101", "rootCommentId": "100"}, "好", person_checked=True)
    assert _clicks(w)[-1] == ("send", "101", "好")


# ================================================================ 任务 3b：读全所有页（滚到底一页页取）


def test_list_comments_scrolls_until_no_more_floors():
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.more_pages[LINK] = [[floor(c(200, child_num=0))], [floor(c(300, child_num=0))]]
    cl = client(w)
    gaps = []
    cl._rand = lambda a, b: gaps.append((a, b)) or 3.0
    got = cl.list_comments(LINK)
    assert [x["commentId"] for x in got] == ["100", "200", "300"]
    assert w.served == [2, 3]                       # 第 3 页说没有更多了，就不再滚
    assert w.scroll_paths == [(H.TREE,), (H.TREE,)]  # 只等 tree：滚动时页面不发 restore_login，等它就要白等满
    assert gaps.count(H.SCROLL_GAP) == 2 and H.SCROLL_GAP == (2, 4)
    assert cl.test_clock.slept.count(3.0) == 2


def test_list_comments_dedupes_floors_across_pages():
    """Review Focus 5：第一页的热评、置顶又出现在后面的页里 → 只算一次。"""
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=0)), floor(c(150, child_num=0))]
    w.more_pages[LINK] = [[floor(c(150, child_num=0)), floor(c(200, child_num=0))]]
    assert [x["commentId"] for x in client(w).list_comments(LINK)] == ["100", "150", "200"]


def test_scroll_without_tree_twice_is_partial_error():
    """Review Focus 7：滚到底连着两次没取到下一页 → 整篇报错（下次同步再读），不交半截。"""
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.more_pages[LINK] = [[floor(c(200, child_num=0))], None, None, [floor(c(300, child_num=0))]]
    with pytest.raises(ChannelsError) as e:
        client(w).list_comments(LINK)
    assert e.value.code is None
    assert str(e.value) == "这篇帖子评论没读全（读到第 2／3 页），下次同步再读"
    assert w.served == [2, 0, 0]


def test_one_miss_then_next_page_keeps_going():
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.more_pages[LINK] = [None, [floor(c(200, child_num=0))]]
    assert [x["commentId"] for x in client(w).list_comments(LINK)] == ["100", "200"]
    assert w.served == [0, 2]


def test_max_tree_pages_is_partial_error():
    """Review Focus 7：一直说还有更多 → 读到第 50 页就停，整篇报错。"""
    w = World()
    w.trees[LINK] = ok({"comments": [floor(c(100, child_num=0))], "has_more_floors": 1, "total_page": 99})
    w.more_pages[LINK] = [ok({"comments": [floor(c(1000 + i, child_num=0))], "has_more_floors": 1, "total_page": 99})
                          for i in range(80)]
    with pytest.raises(ChannelsError) as e:
        client(w).list_comments(LINK)
    assert H.MAX_TREE_PAGES == 50 and len(w.served) == 49
    assert e.value.code is None and "读到第 50／99 页" in str(e.value)


def test_unknown_end_of_pages_is_not_treated_as_done():
    """第一页既没有 has_more_floors 也没有 total_page：看不懂就不当读完，滚到确实取不到下一页就报错。"""
    w = World()
    w.trees[LINK] = ok({"comments": [floor(c(100, child_num=0))]})
    with pytest.raises(ChannelsError) as e:
        client(w).list_comments(LINK)
    assert e.value.code is None and "没读全" in str(e.value) and "第 1／? 页" in str(e.value)
    w.trees[LINK] = ok({"comments": [floor(c(100, child_num=0))], "has_more_floors": 1, "total_page": 1})
    assert [x["commentId"] for x in client(w).list_comments(LINK)] == ["100"]    # 已经读到总页数


def test_total_page_wins_over_has_more_floors():
    """给了总页数就读到总页数：第一页说 has_more_floors 0、total_page 却是 2 → 照样滚到第 2 页；
    has_more_floors 一直是 1、读到了总页数 → 算读完（真号上最后一页还说 1）；没给总页数时 has_more_floors 0 才算读完。"""
    w = World()
    w.trees[LINK] = ok({"comments": [floor(c(100, child_num=0))], "has_more_floors": 0, "total_page": 2})
    w.more_pages[LINK] = [ok({"comments": [floor(c(200, child_num=0))], "has_more_floors": 0, "total_page": 2})]
    assert [x["commentId"] for x in client(w).list_comments(LINK)] == ["100", "200"]
    assert w.served == [2]
    w2 = World()
    w2.trees[LINK] = ok({"comments": [floor(c(100, child_num=0))], "has_more_floors": 1, "total_page": 2})
    w2.more_pages[LINK] = [ok({"comments": [floor(c(200, child_num=0))], "has_more_floors": 1, "total_page": 2}),
                           ok({"comments": [], "has_more_floors": 0, "total_page": 2})]
    assert [x["commentId"] for x in client(w2).list_comments(LINK)] == ["100", "200"]
    assert w2.served == [2]                         # 读到第 2 页（总页数）就停，不去取第 3 页
    assert H.tree_done({"has_more_floors": 0}, 1) and not H.tree_done({"has_more_floors": 1}, 5)
    assert not H.tree_done({}, 3) and not H.tree_done({"total_page": "x", "has_more_floors": "y"}, 3)


def test_repeated_page_is_not_counted_as_a_new_page():
    """滚到底时页面重新取了第 1 页（网址里 page=1）：不能当成读到了第 2 页、提前算读完。"""
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.more_pages[LINK] = [[floor(c(200, child_num=0))]]
    original = w.eval_capture

    def again_page_one(expr, paths):
        got = original(expr, paths)
        for r in got:
            r["url"] = r["url"].replace("&page=2", "&page=1")
        return got

    w.eval_capture = again_page_one
    with pytest.raises(ChannelsError) as e:
        client(w).list_comments(LINK)
    assert "没读全" in str(e.value)


def test_skipped_page_number_is_not_read_fully():
    """第 3 页的响应没等到、下一次滚到底直接来了第 4 页：第 3 页的楼没读到，不能算读完。"""
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.more_pages[LINK] = [[floor(c(200, child_num=0))], [floor(c(400, child_num=0))]]
    original = w.eval_capture

    def skip_three(expr, paths):
        got = original(expr, paths)
        for r in got:
            r["url"] = r["url"].replace("&page=3", "&page=4")
        return got

    w.eval_capture = skip_three
    with pytest.raises(ChannelsError) as e:
        client(w).list_comments(LINK)
    assert e.value.code is None and "没读全" in str(e.value)


def test_login_lost_or_risk_while_scrolling():
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.more_pages[LINK] = [[floor(c(200, child_num=0))]]
    w.risk_on_scroll = True
    with pytest.raises(RiskControl):
        client(w).list_comments(LINK)
    w.risk_on_scroll, w.risk = False, False
    w.more_pages[LINK] = [{"status": "login", "msg": "", "result": {}}]
    with pytest.raises(AuthExpired):
        client(w).list_comments(LINK)
    w.more_pages[LINK] = [ok({"link": {}})]                   # 后面的页没有 comments：看不懂，不当空页
    with pytest.raises(ChannelsError) as e:
        client(w).list_comments(LINK)
    assert e.value.code is None and "看不懂" in str(e.value)


def test_switch_on_expands_floors_from_later_pages():
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.more_pages[LINK] = [[floor(c(200, child_num=2, has_more=1), c(201, uid=3, replyid=200))]]
    w.subs["200"] = [ok({"comments": [c(202, uid=4, replyid=200)], "has_more": False})]
    got = client(w, sub=True).list_comments(LINK)
    assert ("load_all", "200") in w.clicked
    root = next(x for x in got if x["commentId"] == "200")
    assert root.get("repliesRead") is True and len(root["levelTwoComment"]) == 2


def test_reply_finds_floor_on_later_page():
    """Review Focus 4：要回的楼在第 3 页 → 滚到第 3 页就停，点这一楼的正文；回读时同样滚到它。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.more_pages[LINK] = [[floor(c(200, child_num=0))], [floor(c(300, child_num=0))], [floor(c(400, child_num=0))]]
    reply_client(w).reply(LINK, {"commentId": "300"}, "谢谢")
    assert w.served == [2, 3, 2, 3]                  # 发之前滚到第 3 页、回读又滚到第 3 页，都没去第 4 页
    assert ("click", H.root_content_js("300")) in _clicks(w)
    assert _clicks(w)[-1] == ("send", "300", "谢谢")


def test_readback_finds_floor_on_later_page():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.more_pages[LINK] = [[floor(c(200, child_num=0))]]
    reply_client(w).reply(LINK, {"commentId": "200"}, "好")      # 新回复随第 2 页的这一楼带回：不抛错就是核对到了
    assert w.served == [2, 2]


def test_readback_floor_unreachable_is_needs_manual_check():
    """回读时滚不出这一楼 → 结果未确认，不能当没发出。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.more_pages[LINK] = [[floor(c(200, child_num=0))]]
    original = w.eval_capture

    def second_open_breaks(expr, paths):
        if len(w.opened) >= 2:
            w.served.append(0)
            return []
        return original(expr, paths)

    w.eval_capture = second_open_breaks
    with pytest.raises(NeedsManualCheck):
        reply_client(w).reply(LINK, {"commentId": "200"}, "好")
    assert any(a[0] == "send" for a in w.actions)


# ================================================================ 终审（11-18 白天，最强模型只读审查）之后补的


def test_expand_sleeps_before_every_click():
    """点「全部 N 条回复」之前都随机停 EXPAND_GAP 秒（原来连着点，只隔网络延迟）。"""
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=40, has_more=1), c(101, uid=2, replyid=100))]
    w.subs["100"] = [ok({"comments": [c(110 + i, uid=2, replyid=100)], "has_more": True}) for i in range(3)]
    cl = client(w, sub=True, pages=3)
    events, gaps = [], []
    cl._rand = lambda a, b: gaps.append((a, b)) or 2.5
    cl._sleep = lambda s: events.append(("sleep", s))
    real = w.click_capture

    def click_capture(js, paths):
        events.append(("click",))
        return real(js, paths)

    w.click_capture = click_capture
    cl.list_comments(LINK)
    assert len(w.clicked) == 3
    assert gaps.count(H.EXPAND_GAP) == 3 and H.EXPAND_GAP == (1.5, 4)
    clicks = [i for i, e in enumerate(events) if e == ("click",)]
    assert clicks and all(events[i - 1] == ("sleep", 2.5) for i in clicks)


def test_expand_at_most_max_floors_per_sync(monkeypatch):
    """一次同步最多展开 MAX_EXPAND_FLOORS 楼；后面的楼不点，算没读全（转人工，下次同步再说）。"""
    assert H.MAX_EXPAND_FLOORS == 20
    monkeypatch.setattr(H, "MAX_EXPAND_FLOORS", 2)
    w = World()
    w.trees[LINK] = [floor(c(100 + i, child_num=5, has_more=1), c(200 + i, uid=2, replyid=100 + i)) for i in range(4)]
    for i in range(4):
        w.subs[str(100 + i)] = [ok({"comments": [c(200 + i, uid=2, replyid=100 + i)]
                                    + [c(300 + i * 10 + k, uid=2, replyid=100 + i) for k in range(4)], "has_more": False})]
    got = client(w, sub=True).list_comments(LINK)
    assert w.clicked == [("load_all", "100"), ("load_all", "101")]
    roots = {x["commentId"]: x for x in got if not x.get("rootCommentId")}
    assert roots["100"]["repliesRead"] is True and roots["101"]["repliesRead"] is True
    assert "repliesRead" not in roots["102"] and "repliesRead" not in roots["103"]


def test_expand_cap_is_shared_by_all_posts_of_one_sync(monkeypatch):
    """全分支终审：上限是一次同步（list_posts 开头）所有帖子加起来，不是每篇各 20 楼。
    第一篇用掉 2 楼，同一轮的第二篇一楼都不点；下一轮同步（又调 list_posts）重新算。"""
    monkeypatch.setattr(H, "MAX_EXPAND_FLOORS", 2)
    other = "195695199"
    w = World()
    w.moments = [_moment(linkid=int(LINK), userid=int(UID)), _moment(linkid=int(other), userid=int(UID))]
    w.trees[LINK] = [floor(c(100 + i, child_num=5, has_more=1), c(200 + i, uid=2, replyid=100 + i)) for i in range(2)]
    w.trees[other] = [floor(c(400 + i, child_num=5, has_more=1), c(500 + i, uid=2, replyid=400 + i)) for i in range(2)]
    for root in [100, 101, 400, 401]:
        w.subs[str(root)] = [ok({"comments": [c(root + 100, uid=2, replyid=root)]
                                 + [c(root * 10 + k, uid=2, replyid=root) for k in range(4)], "has_more": False})] * 3
    cl = client(w, sub=True)
    cl.list_posts()
    cl.list_comments(LINK)
    got = cl.list_comments(other)
    assert w.clicked == [("load_all", "100"), ("load_all", "101")]
    assert not any(x.get("repliesRead") for x in got if not x.get("rootCommentId"))
    cl.list_posts()                                       # 下一轮同步
    got = cl.list_comments(other)
    assert w.clicked[2:] == [("load_all", "400"), ("load_all", "401")]
    assert all(x.get("repliesRead") for x in got if not x.get("rootCommentId"))


def test_total_page_from_first_page_is_kept_when_later_pages_omit_it():
    """只有第一页给 total_page：后面的页说 has_more_floors 0 也不算读完（裁决 10：has_more_floors 不准）。"""
    w = World()
    w.trees[LINK] = ok({"comments": [floor(c(100, child_num=0))], "has_more_floors": 1, "total_page": 3})
    w.more_pages[LINK] = [ok({"comments": [floor(c(101, child_num=0))], "has_more_floors": 0}),
                          ok({"comments": [floor(c(102, child_num=0))], "has_more_floors": 0})]
    got = client(w).list_comments(LINK)
    assert [x["commentId"] for x in got] == ["100", "101", "102"]
    w = World()
    w.trees[LINK] = ok({"comments": [floor(c(100, child_num=0))], "has_more_floors": 1, "total_page": 3})
    w.more_pages[LINK] = [ok({"comments": [floor(c(101, child_num=0))], "has_more_floors": 0}), None, None]
    with pytest.raises(ChannelsError) as e:
        client(w).list_comments(LINK)
    assert e.value.code is None and "第 2／3 页" in str(e.value)


def test_tree_done_uses_known_total():
    assert H.tree_done({"has_more_floors": 0}, 2, total=3) is False
    assert H.tree_done({"has_more_floors": 1}, 3, total=3) is True
    assert H.tree_done({"has_more_floors": 0}, 2) is True                 # 不知道总页数：才信 has_more_floors
    assert H.tree_done({"has_more_floors": 0, "total_page": 4}, 3, total=3) is False   # 这一页给的总页数优先


def _risk_after_send(w):
    real = w.click_capture

    def click_capture(js, paths):
        out = real(js, paths)
        if js == H.SEND_BTN_JS:
            w.risk = True
        return out

    w.click_capture = click_capture


def test_not_json_with_risk_dialog_after_send_is_needs_manual_check():
    """点了发送后回的不是 JSON、页面上又弹了验证框：不知道发没发出，不能是 RiskControl
    （引擎会把 RiskControl 的这条放回待发送，处理完验证点恢复后自动再发，可能回两次）。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.create = "<html>请完成验证</html>"
    _risk_after_send(w)
    with pytest.raises(NeedsManualCheck) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert type(e.value) is NeedsManualCheck and str(e.value) == H.RISK_AFTER_SEND_TEXT
    assert len(w.opened) == 1


def test_failed_with_risk_dialog_after_send_is_risk_control():
    """平台明说 failed（没收下）、页面上又有验证框：照旧 RiskControl（没发出，处理完验证再发不会回两次）。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.create = {"status": "failed", "msg": "操作太频繁", "result": {}}
    _risk_after_send(w)
    with pytest.raises(RiskControl):
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")


@pytest.mark.parametrize("create, status", [
    ({"status": "success", "msg": "", "result": {"commentid": 999}}, 200),     # 没见过的 status：可能就是成功
    ({"status": "busy", "msg": "请完成安全验证", "result": {}}, 200),          # 没见过的 status 带「验证」也不当拒收
    ({"status": "pending", "msg": "", "result": {}}, 403),
])
def test_unknown_create_status_is_needs_manual_check(create, status):
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.create, w.create_status = create, status
    with pytest.raises(NeedsManualCheck) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert type(e.value) is NeedsManualCheck and create["status"] in str(e.value)
    assert len(w.opened) == 1


def test_4xx_with_failed_json_is_rejected():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.create, w.create_status = {"status": "failed", "msg": "参数错误", "result": {}}, 403
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert type(e.value) is ChannelsError and e.value.code == H.REJECTED


@pytest.mark.parametrize("result", [
    {"comment": [{"commentid": 999}]},
    {"comment": {"comment": [{"commentid": 999}]}},
    {"commentid": 999},
    {"comment": {"commentid": 999}},
    {"comment_id": 999},
])
def test_create_new_id_shapes(result):
    """新评论 id 的几种取法：真页面是 result.comment[0].commentid，其余是备用。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.create = ok(result)
    reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert len(w.opened) == 2                             # 发出后回读了一次，看到 999


@pytest.mark.parametrize("result", [
    {"comment": []},
    {"comment": [{"commentid": 0}]},
    {"comment": [{}]},
    {"comment": {"comment": []}},
    {"comment": ["x"]},
])
def test_create_ok_without_usable_id_is_unconfirmed(result):
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.create = ok(result)
    with pytest.raises(NeedsManualCheck) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert str(e.value) == H.UNCONFIRMED_TEXT
    assert len(w.opened) == 1


def test_new_id_equal_to_replied_comment_is_needs_manual_check():
    """comment/create 给的「新 id」就是被回复那条（字段名猜错的样子）：回读一定「看得到」，不能当成发出了。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=1), c(101, uid=2, replyid=100))]
    w.create = ok({"commentid": 101})
    with pytest.raises(NeedsManualCheck) as e:
        reply_client(w).reply(LINK, {"commentId": "101", "rootCommentId": "100"}, "谢谢")
    assert str(e.value) == H.ID_CONFUSED_TEXT
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.create = ok({"commentid": 100})
    with pytest.raises(NeedsManualCheck) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert str(e.value) == H.ID_CONFUSED_TEXT


def test_readback_hit_written_by_someone_else_is_not_confirmed():
    """回读看到的那条 id 不是号主写的：不算发出了。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=1), c(999, uid=2, replyid=100))]
    w.readback_into = None
    with pytest.raises(NeedsManualCheck) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert str(e.value) == H.UNCONFIRMED_TEXT
    w = ReplyWorld()                                      # 展开后才看到的也一样
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.readback_into = None
    w.subs["100"] = [ok({"comments": [c(999, uid=2, replyid=100)], "has_more": False})]
    with pytest.raises(NeedsManualCheck) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert str(e.value) == H.UNCONFIRMED_TEXT


def test_readback_hit_with_author_only_under_user_counts():
    """作者 id 只在 user.userid 里（顶层没有 userid）也认。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.readback_into = None
    row = c(999, uid=int(UID), replyid=100)
    del row["userid"]
    w.subs["100"] = [ok({"comments": [row], "has_more": False})]
    reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")


def test_readback_hit_replying_to_another_comment_is_not_confirmed():
    """全分支终审：回读看到的号主那行 id 对得上，但 replyid 指着别的评论（不是这次回的那条）：不算发出了。
    replyid＝回的是哪一条（设计：样本 20 条楼中楼里 4 条回的是同楼别的楼中楼）。"""
    w = ReplyWorld()                                      # 回楼中楼 102，新那行回的却是 101
    w.trees[LINK] = [floor(c(100, child_num=2), c(101, uid=2, replyid=100), c(102, uid=3, replyid=100))]
    w.readback_into = None
    w.subs["100"] = [ok({"comments": [c(999, uid=int(UID), replyid=101)], "has_more": False})]
    with pytest.raises(NeedsManualCheck) as e:
        reply_client(w).reply(LINK, {"commentId": "102", "rootCommentId": "100"}, "好")
    assert str(e.value) == H.UNCONFIRMED_TEXT
    w = ReplyWorld()                                      # 回一级评论 100，新那行回的却是 101
    w.trees[LINK] = [floor(c(100, child_num=1), c(101, uid=2, replyid=100))]
    w.readback_into = None
    w.subs["100"] = [ok({"comments": [c(999, uid=int(UID), replyid=101)], "has_more": False})]
    with pytest.raises(NeedsManualCheck) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert str(e.value) == H.UNCONFIRMED_TEXT


def test_readback_hit_replying_to_the_target_counts():
    """回楼中楼：新那行 replyid 正是回的这条 → 发出了。回一级评论：replyid 是它或者没给都算（不因为少一个键报未确认）。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=2), c(101, uid=2, replyid=100), c(102, uid=3, replyid=100))]
    w.readback_into = None
    w.subs["100"] = [ok({"comments": [c(999, uid=int(UID), replyid=102)], "has_more": False})]
    reply_client(w).reply(LINK, {"commentId": "102", "rootCommentId": "100"}, "好")
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.readback_into = None
    w.subs["100"] = [ok({"comments": [c(999, uid=int(UID))], "has_more": False})]
    reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    w = ReplyWorld()                                      # 回楼中楼时新那行没给 replyid：分不出回的是谁，不算
    w.trees[LINK] = [floor(c(100, child_num=2), c(101, uid=2, replyid=100), c(102, uid=3, replyid=100))]
    w.readback_into = None
    w.subs["100"] = [ok({"comments": [c(999, uid=int(UID))], "has_more": False})]
    with pytest.raises(NeedsManualCheck):
        reply_client(w).reply(LINK, {"commentId": "102", "rootCommentId": "100"}, "好")


# ================================================================ 任务 4：登记小黑盒（共用文件）


def test_heybox_is_registered():
    from sph_reply.config import DEFAULT_PERSONAS, PLATFORM_DEFAULTS, PLATFORMS
    from sph_reply.platforms.caps import PLATFORM_CAPS, needs_browser, sub_comment_rows_allowed
    from sph_reply.platforms.login import LOGIN_SPECS
    assert PLATFORMS["heybox"] == "小黑盒"
    assert list(PLATFORMS).index("heybox") == list(PLATFORMS).index("bilibili") + 1
    caps = PLATFORM_CAPS["heybox"]
    assert caps["thread_readback"] is False          # Review Focus 6：同步看不到新回复，不能下「没发出」的结论
    assert caps["page_based"] is True and caps["sub_comment_rows"] is True and caps["threaded_replies"] is True
    assert caps["reply_max_len"] == H.MAX_REPLY_CHARS == 300
    assert caps["login"] == "qr_browser" and caps["verify"] == []
    assert caps["default_interval_seconds"] == 300
    assert caps["send_per_hour"] == 10 and tuple(caps["send_gap_seconds"]) == (60, 180)
    assert needs_browser("heybox") and sub_comment_rows_allowed({}, "heybox", 1)
    assert "heybox" in LOGIN_SPECS
    assert PLATFORM_DEFAULTS["heybox"] == {"reply": {"mode": "review"},
                                           "limits": {"per_hour": 10, "min_delay_sec": 60, "max_delay_sec": 180}}
    assert DEFAULT_PERSONAS["heybox"] == ("你是这个小黑盒号的作者本人，像和盒友聊游戏一样回复评论，真诚、有梗、不引战，"
                                          "不打广告、不引流。")


def test_account_manager_builds_heybox_client():
    from sph_reply.accounts import AccountManager, ActionError

    def refuse(platform):
        raise ActionError("这个平台即将支持")

    m = AccountManager.__new__(AccountManager)
    pool = object()
    m.client_factory, m.pool = refuse, pool
    cl = m._client("heybox", dict(STATE))
    assert isinstance(cl, HeyboxClient) and cl.pool is pool
    assert cl.finder_username == UID and cl.nickname == "我的号"
    m.pool = None
    with pytest.raises(ActionError):
        m._client("heybox", {})


def test_heybox_login_spec_wiring():
    from sph_reply.platforms import login as L
    spec = L.LOGIN_SPECS["heybox"]
    assert spec["url"] == spec["home_url"] == H.HOME == L.HEYBOX_HOME
    assert re.search(spec["home_re"], "https://www.xiaoheihe.cn/app/bbs/home")
    assert not re.search(spec["home_re"], "https://api.xiaoheihe.cn/account/restore_login")
    assert spec["switch_js"] == L.HEYBOX_SWITCH_JS and "button.login-btn" in spec["switch_js"]
    assert ".nav-user" in spec["status_js"] and "'agreement'" in spec["status_js"]
    assert spec["whoami"] is L.heybox_whoami
    for k in ("find_qr_js", "refresh_js", "request_code_js"):
        assert spec[k] == L.LOGIN_SPECS["bilibili"][k]
    assert L.AGREEMENT.startswith("需要在小黑盒同意协议")


class WhoamiPage:
    """heybox_whoami 用的假页面：capture 打开首页，按剧本给 restore_login 的响应。"""

    def __init__(self, hits):
        self.hits = hits
        self.captured = []

    def capture(self, url, paths, wait_seconds=15):
        self.captured.append((url, tuple(paths)))
        return [h for h in self.hits if urlsplit(h["url"]).path in paths]

    def evaluate(self, expr, await_promise=False):
        raise AssertionError("小黑盒的正向证据不在页面里跑脚本（不能自己 fetch 带签名的接口）")


def test_heybox_whoami_needs_status_ok():
    from sph_reply.platforms.login import heybox_whoami
    real = {"account_detail": {"userid": 7, "username": "我的号"}, "profile": {"heybox_id": 7, "nickname": "我的号"}}
    page = WhoamiPage([hit(H.RESTORE, ok(real))])
    assert heybox_whoami(page) == {"uid": "7", "nickname": "我的号", "avatar": ""}
    assert page.captured == [(H.HOME, (H.RESTORE,))]
    assert heybox_whoami(WhoamiPage([hit(H.RESTORE, {"status": "login", "msg": "", "result": {}})])) is None
    assert heybox_whoami(WhoamiPage([hit(H.RESTORE, ok({"account_detail": {}}))])) is None
    assert heybox_whoami(WhoamiPage([hit(H.RESTORE, "<html>")])) is None
    assert heybox_whoami(WhoamiPage([hit(H.RESTORE, ok({"account_detail": {"userid": 0}}))])) is None
    assert heybox_whoami(WhoamiPage([])) is None                         # 页面没发 restore_login

    class Broken(WhoamiPage):
        def capture(self, url, paths, wait_seconds=15):
            from sph_reply.browser.cdp import CdpTimeout
            raise CdpTimeout("打开首页超时")

    assert heybox_whoami(Broken([])) is None                             # 这次没打开：没证据，不抛错（驱动过会儿再试）


def test_probe_registers_heybox_read_only():
    from sph_reply.platforms import probe as P
    assert P.PROBE_PLATFORMS[-1] == "heybox" and P._APP["heybox"] == "小黑盒"
    assert P.SAMPLERS["heybox"] is P.sample_heybox
    for path in (H.RESTORE, H.EVENTS, H.TREE, H.SUB):
        P.check_read_only("heybox", "GET", path)
    with pytest.raises(P.NotReadOnly):
        P.check_read_only("heybox", "POST", H.CREATE)
    with pytest.raises(P.NotReadOnly):
        P.check_read_only("heybox", "GET", H.CREATE)


def test_probe_sanitize_keeps_heybox_id_shapes():
    from sph_reply.platforms.probe import sanitize
    raw = {"commentid": 123456789, "linkid": "475646140", "userid": 7654321, "replyid": 111, "replyuserid": 222,
           "root_comment_id": 333, "lastval": "abc123", "heybox_id": "87654321",
           "child_num": 5, "comment_num": 9, "forward_num": 2, "up": 3, "total_page": 12, "total_floor_num": 226,
           "has_more_floors": 1, "has_more": 0, "is_link_owner": 1, "hide_comment": 0, "link_type": 1, "content_type": 2,
           "text": "这是评论正文", "username": "盒友"}
    got = sanitize(raw)
    assert got["commentid"] == 111111111 and got["linkid"] == "111111111" and got["userid"] == 1111111
    assert got["lastval"] == "aaa111" and got["heybox_id"] == "11111111" and got["root_comment_id"] == 111
    for k in ("child_num", "comment_num", "forward_num", "up", "total_page", "total_floor_num",
              "has_more_floors", "has_more", "is_link_owner", "hide_comment", "link_type", "content_type"):
        assert got[k] == raw[k], k
    assert got["text"] == "<text len=6>" and got["username"] == "<text len=2>"


def test_heybox_status_js_reads_dialogs_not_the_feed():
    """小黑盒的「登录页」就是首页信息流（帖子标题里常有「人机验证」「二次验证」「已过期」）：状态脚本只看弹框和
    二维码附近的文字，不拿整页文字判断。老平台的登录页是专门的登录页，照旧看整页（脚本逐字不变）。"""
    from sph_reply.platforms import login as L
    page_text = "const body = document.body ? document.body.innerText : '';"
    hb = L.LOGIN_SPECS["heybox"]["status_js"]
    assert page_text not in hb and "document.body.innerText" not in hb and "const body = dtext;" in hb
    for p in ("douyin", "kuaishou", "xiaohongshu", "bilibili"):
        js = L.LOGIN_SPECS[p]["status_js"]
        assert page_text in js and "const body = dtext;" not in js, p
    assert L._status_js("^x") == L._status_js("^x", page_text=True)


def test_probe_sample_note_lists_heybox_keys():
    """样本文件里的规则说明要和去敏规则一致：小黑盒新加的 id 键、结构键、计数键都写进去。"""
    from sph_reply.platforms import probe as P
    for k in ("commentid", "linkid", "userid", "replyid", "replyuserid", "lastval", "link_type", "hide_comment",
              "child_num", "forward_num", "total_page"):
        assert k in P.SAMPLE_NOTE, k


def test_probe_sanitize_hides_heybox_pkey():
    from sph_reply.platforms.probe import sanitize
    secret = "pk_" + "Zx9" * 20
    body = {"status": "ok", "result": {"pkey": secret, "expire_at": 1795000000,
                                       "account_detail": {"userid": 7, "username": "我的号"}}}
    text = json.dumps(sanitize(body), ensure_ascii=False)
    assert secret not in text and "Zx9" not in text and "我的号" not in text
    assert sanitize(body)["result"]["pkey"] == f"<text len={len(secret)}>"


class SamplePage:
    """sample_heybox 用的假页面：capture／click_capture 按网址给响应，记下做过的每一步。"""

    def __init__(self, world):
        self.world = world
        self.steps = []

    def capture(self, url, paths, wait_seconds=15):
        self.steps.append(("open", url))
        return self.world.capture(url, paths)

    def click_capture(self, element_js, paths, wait_seconds=15):
        self.steps.append(("click", element_js))
        return self.world.click_capture(element_js, paths)

    def evaluate(self, expr, await_promise=False):
        return self.world.evaluate(expr)


def test_sample_heybox_reads_only(monkeypatch):
    from sph_reply.platforms import probe as P
    monkeypatch.setattr(P.time, "sleep", lambda s: None)
    w = World()
    w.moments = [{"linkid": 501, "comment_num": 3, "title": "t", "userid": int(UID)},
                 {"linkid": 502, "comment_num": 0, "title": "t", "userid": int(UID)},
                 {"linkid": 503, "comment_num": 2, "title": "t", "userid": int(UID)}]
    w.trees["501"] = [floor(c(100, child_num=4, has_more=1), c(101, uid=2, replyid=100))]
    w.trees["503"] = [floor(c(200, child_num=0))]
    w.subs["100"] = [ok({"comments": [c(102, uid=3, replyid=100)], "has_more": False})]
    page = SamplePage(w)
    posts, comments = P.sample_heybox(page, UID)
    assert [s[1] for s in page.steps if s[0] == "open"] == [H.PROFILE_URL + UID, H.link_url("501"), H.link_url("503")]
    assert [s[1] for s in page.steps if s[0] == "click"] == [H.load_all_js("100")]       # 只点一次展开
    assert [r["request"]["path"] for r in posts] == [H.EVENTS]
    assert [r["request"]["path"] for r in comments] == [H.TREE, H.SUB, H.TREE]
    for r in posts + comments:
        assert r["status"] == 200 and isinstance(r["body"], dict)
    text = json.dumps(P._public(posts + comments), ensure_ascii=False)
    assert "评论100" not in text and "用户2" not in text


# ---- 真浏览器里跑小黑盒的登录页脚本（本机空白页上摆出页头和弹框，不联网）

SPH_TEST_BROWSER = os.environ.get("SPH_TEST_BROWSER") == "1"
real_browser = pytest.mark.skipif(not SPH_TEST_BROWSER, reason="设 SPH_TEST_BROWSER=1 才跑真浏览器")
ROOT = Path(__file__).resolve().parent.parent
QR_IMG = ("<img class='qrcode' style='width:156px;height:156px' src='data:image/png;base64,"
          "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABYMJUWZApUrQGATLFVDrIKPD54wDbUCshVnKBjaDP63w2zhZMJGFADO0RfkUktq=='>")
LOGGED_OUT = "<nav class='nav'><div class='nav-actions'><button class='login-btn'>登录</button></div></nav>"
LOGGED_IN = ("<nav class='nav'><div class='nav-actions'><button class='publish-btn'>发布</button>"
             "<div class='nav-user'><button class='nav-user-trigger'><img class='nav-user-avatar' "
             "style='width:30px;height:30px'></button></div></div></nav>")
FEED = ("<main class='feed'><div class='bbs-item'><p>Steam 人机验证一直过不去怎么办</p></div>"
        "<div class='bbs-item'><p>开了二次验证还是被盗号，账号安全验证有用吗</p></div>"
        "<div class='bbs-item'><p>活动已过期</p><p>刷新</p></div></main>")
CLICK_OPENS_QR = ("document.querySelector('button.login-btn').addEventListener('click', () => {"
                  " const d = document.createElement('div'); d.className = 'login-modal'; d.innerHTML = "
                  + json.dumps("<p>App 扫码登录</p>" + QR_IMG) + "; document.body.appendChild(d); }); true")


@real_browser
def test_real_heybox_login_scripts_on_stubbed_page(tmp_path):
    """真浏览器里跑小黑盒的切到扫码、状态脚本：按 11-18 白天在真页面上看到的结构摆出页头（没登录是
    div.nav-actions > button.login-btn，已登录是 div.nav-user 头像），核对点的是按钮、离开登录页认头像、协议提示停下。"""
    import http.server
    import shutil
    import threading

    from sph_reply.browser.pool import BrowserPool
    from sph_reply.platforms import login as L

    class Blank(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<!doctype html><html><body></body></html>")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Blank)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    chromium = ROOT / "spikes" / "browser109" / "chrome-win" / "chrome.exe"
    pool = BrowserPool({"browser": {"chrome_path": str(chromium), "profile_root": str(tmp_path / "browser")}}, ROOT)
    pool.start()
    spec = L.LOGIN_SPECS["heybox"]

    def show(page, html, *js):
        page.goto(url, wait_seconds=10)
        assert page.evaluate("document.body.innerHTML = " + json.dumps(html) + "; true") is True
        for x in js:
            assert page.evaluate(x) is True

    try:
        with pool.page("heybox-login", pool.profile_root / "heybox-login") as page:
            # 没登录：没有二维码 → 点 button.login-btn（不是外层 div），弹出二维码；之后再跑说已经有了
            show(page, LOGGED_OUT, CLICK_OPENS_QR)
            assert page.evaluate(spec["status_js"]) == "waiting"
            assert page.evaluate(spec["switch_js"]) == "clicked"
            assert page.evaluate(spec["find_qr_js"])["w"] == 156
            assert page.evaluate(spec["switch_js"]) == "has-qr"
            assert page.evaluate(spec["status_js"]) == "waiting"
            # 没有登录按钮也没有二维码（页头还没画出来）：不算离开登录页
            show(page, "<nav class='nav'></nav>")
            assert page.evaluate(spec["switch_js"]) == "no-tab"
            assert page.evaluate(spec["status_js"]) == "waiting"
            # 已登录：头像在、登录按钮和二维码都没了 → 离开登录页（网址没变）
            show(page, LOGGED_IN)
            assert page.evaluate(spec["status_js"]) == "left_login_page"
            # 首页信息流里的帖子写着「人机验证」「二次验证」「已过期」「刷新」：不当成验证、过期，照样离开登录页
            show(page, LOGGED_IN + FEED)
            assert page.evaluate(spec["status_js"]) == "left_login_page"
            # 没登录、扫码框没打开：信息流里的这些字也不算验证或过期
            show(page, LOGGED_OUT + FEED)
            assert page.evaluate(spec["status_js"]) == "waiting"
            # 扫码后扫码框里没了二维码、只写着「扫码成功，请在手机上确认」：看弹框里的字，算已扫码
            show(page, LOGGED_OUT + FEED + "<div class='login-modal'><p>扫码成功</p><p>请在手机上确认登录</p></div>")
            assert page.evaluate(spec["status_js"]) == "scanned"
            # 弹框里真的要人机验证：照旧停下
            show(page, LOGGED_OUT + FEED + "<div class='login-modal'><p>请完成下列验证</p><p>向右滑动完成拼图</p></div>")
            assert page.evaluate(spec["status_js"]) == "captcha"
            # 头像在，但扫码框还开着：还在登录
            show(page, LOGGED_IN + "<div class='login-modal'>" + QR_IMG + "</div>")
            assert page.evaluate(spec["status_js"]) == "waiting"
            # 平台要先勾协议：停下（不替人勾）；页面上只是写着「我已阅读并同意」不算
            show(page, LOGGED_OUT + "<div class='login-modal'>" + QR_IMG + "<label><span class='box'></span>"
                 "我已阅读并同意《用户协议》和《隐私政策》</label></div>")
            assert page.evaluate(spec["status_js"]) == "waiting"
            show(page, LOGGED_OUT + "<div class='login-modal'>" + QR_IMG + "</div>"
                 "<div class='hb-toast'>请先阅读并勾选用户协议</div>")
            assert page.evaluate(spec["status_js"]) == "agreement"
            # 老平台的状态脚本不认 agreement：同一页面上照旧是 waiting
            assert page.evaluate(L.LOGIN_SPECS["bilibili"]["status_js"]) == "waiting"
    finally:
        pool.stop()
        server.shutdown()
        shutil.rmtree(tmp_path / "browser", ignore_errors=True)


# 帖子页底部回复框的结构按 公开源码（index-Dl9lYtpi.js）摆：根 div.link-reply.link-comment__reply 带 collapse／expand，
# 关卡关着多一个 link-reply--disabled；里面编辑器外壳 div.link-reply__editor（ProseMirror 的 contenteditable 是字符串）、
# 占位 div.link-reply__placeholder、回复对象 p.link-comment__target--comment、「发送」按钮、评论按钮外的 span.link-reply__comment-tooltip。
def _gate_html(*, expand=False, disabled=False, editable="true", placeholder=None, tooltip=None, editor_text="", target=False):
    cls = "link-reply link-comment__reply " + ("expand" if expand else "collapse") + (" link-reply--disabled" if disabled else "")
    tip = (f"<span class='link-reply__comment-tooltip link-reply__comment-tooltip--disabled' data-tooltip='{tooltip}'>评论</span>"
           if tooltip else "")
    ph = f"<div class='link-reply__placeholder'>{placeholder}</div>" if placeholder else ""
    tgt = ("<div class='link-comment__target-box'><p class='link-comment__target--comment'>被回复的评论</p></div>"
           if target else "")
    return (f"<div class='{cls}' data-reply_wrapper='true'>{tgt}<div class='link-reply__main-box'>"
            "<div class='link-reply__input-wrapper'><div class='link-reply__editor link-reply__input'>"
            f"<div class='ProseMirror hb-editor' contenteditable='{editable}' style='min-height:20px;width:200px'>{editor_text}</div>"
            f"</div>{ph}</div>{tip}"
            "<button class='link-reply__menu-btn hb-color__btn--confirm'>发送</button></div></div>")


@real_browser
def test_real_reply_gate_scripts_on_stubbed_page(tmp_path):
    """真浏览器里跑评论权限关卡脚本：按帖子页底部回复框的真结构摆出各种样子，核对三段脚本的判断。"""
    import http.server
    import shutil
    import threading

    from sph_reply.browser.pool import BrowserPool

    class Blank(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<!doctype html><html><body></body></html>")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Blank)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    chromium = ROOT / "spikes" / "browser109" / "chrome-win" / "chrome.exe"
    pool = BrowserPool({"browser": {"chrome_path": str(chromium), "profile_root": str(tmp_path / "browser")}}, ROOT)
    pool.start()
    cases = [
        ("收起、放行", _gate_html(placeholder="评论 (已有3条评论)"), "allowed", False, False),
        ("收起、校验中", _gate_html(disabled=True, placeholder="评论权限校验中"), "checking", False, False),
        ("收起、获取失败", _gate_html(disabled=True, placeholder="评论权限获取失败，点击重试"), "error", False, False),
        ("收起、暂无权限", _gate_html(disabled=True, placeholder="暂无评论权限"), "denied", False, False),
        ("收起、灰的", _gate_html(disabled=True, placeholder="评论"), "grey", False, False),
        ("收起、有草稿没占位、看 tooltip", _gate_html(disabled=True, editor_text="草稿", tooltip="暂无评论权限"),
         "denied", False, False),
        ("展开、放行", _gate_html(expand=True, target=True, placeholder="回复"), "allowed", True, True),
        ("展开、disabled、编辑器 false", _gate_html(expand=True, disabled=True, editable="false", target=True,
                                                 placeholder="暂无评论权限"), "denied", False, False),
        ("展开、disabled 类但编辑器 true、占位暂无权限", _gate_html(expand=True, disabled=True, target=True,
                                                         placeholder="暂无评论权限"), "denied", False, False),
        ("收起、disabled、tooltip 校验中、没占位", _gate_html(disabled=True, editor_text="草稿", tooltip="评论权限校验中"),
         "checking", False, False),
        ("收起、disabled、tooltip 获取失败、没占位", _gate_html(disabled=True, editor_text="草稿", tooltip="评论权限获取失败，点击重试"),
         "error", False, False),
        ("展开、没 disabled 类但编辑器 false", _gate_html(expand=True, editable="false", target=True), "allowed", False, False),
        ("没有回复框", "<p>评论区</p>", "none", False, False),
    ]
    try:
        with pool.page("heybox-gate", pool.profile_root / "heybox-gate") as page:
            for name, html, gate, reply_ready, send_ready in cases:
                page.goto(url, wait_seconds=10)
                assert page.evaluate("document.body.innerHTML = " + json.dumps(html) + "; true") is True
                assert (page.evaluate(H.REPLY_GATE_JS), page.evaluate(H.REPLY_READY_JS),
                        page.evaluate(H.SEND_READY_JS)) == (gate, reply_ready, send_ready), name
    finally:
        pool.stop()
        server.shutdown()
        shutil.rmtree(tmp_path / "browser", ignore_errors=True)


# ================================================================ 任务 6：接进账号管理，用 service 端到端跑一遍

SVC_NOW = 1772545038 + 3600                         # 评论发出后一小时
LINK_B = "195695193"
HB_IMG = "https://imgheybox1.max-c.com/x.png"


def svc_cfg(**sync):
    """回复方式 review、没有发送间隔；sync 里再按需改。"""
    from sph_reply.config import load_config
    cfg = load_config()
    cfg["reply"].update(mode="review", fallback_templates=["谢谢"])
    cfg["limits"].update(min_delay_sec=0, max_delay_sec=0)
    cfg["sync"].update(sync)
    return cfg


def svc_store():
    from sph_reply.store import Storage
    storage = Storage.sqlite()
    return storage.view(storage.upsert_account("heybox", UID, "我的号", "", SVC_NOW)[0])


def svc_client(world, cfg):
    """走 AccountManager._client 建小黑盒客户端（池是假的）；不真的等：sleep 空转、随机取下限。"""
    from sph_reply.accounts import AccountManager, ActionError

    def refuse(platform):
        raise ActionError("这个平台即将支持")

    m = AccountManager.__new__(AccountManager)
    m.client_factory, m.pool = refuse, ReplyPool(world)
    cl = m._client("heybox", dict(STATE))
    assert isinstance(cl, HeyboxClient)
    cl._sleep, cl._clock, cl._rand = (lambda s: None), (lambda: 0.0), (lambda a, b: float(a))
    cl.configure(cfg)
    return cl


def svc_world(counts=(4, 1)):
    """两篇帖子。LINK 下：100 没人回（带 IP 属地和图）；101 号主回过（随楼带回）；
    102 楼中楼 3 条只带回 1 条、都不是号主（楼中楼开关关着，读不全）。LINK_B 下：200 没人回。"""
    w = ReplyWorld()
    w.moments = [_moment(linkid=int(LINK), userid=int(UID), comment_num=counts[0]),
                 _moment(linkid=int(LINK_B), userid=int(UID), comment_num=counts[1])]
    w.trees[LINK] = [floor(c(100, child_num=0, imgs=[{"url": HB_IMG}])),
                     floor(c(101, child_num=1), c(110, uid=int(UID), replyid=101, is_link_owner=1)),
                     floor(c(102, child_num=3, has_more=1), c(120, uid=2, replyid=102))]
    w.trees[LINK_B] = [floor(c(200, child_num=0))]
    return w


def tree_opens(world, link):
    return [u for u in world.opened if u == H.link_url(link)]


def approve(store, cid, text="谢谢"):
    store.set_status(cid, "approved", draft=text, send_after=None)


def sends(world):
    return [a for a in world.actions if a[0] == "send"]


def test_service_sync_end_to_end():
    from sph_reply import service
    cfg = svc_cfg()
    world = svc_world()
    cl, store = svc_client(world, cfg), svc_store()
    first = service.sync(cl, store, cfg, now=SVC_NOW, force=True)
    assert first["posts"] == 2 and first["fetched"] == 2 and first["failed"] == [] and first["bad"] == 0
    assert sends(world) == [] and not any(a[0] in ("click", "insert_text") for a in world.actions)   # 同步不点、不输入、不发
    # 号主回过的：已经回复过（随楼带回的楼中楼里看到了号主）
    assert (store.get("101")["status"], store.get("101")["reason"]) == ("skipped", "已经回复过")
    # 没人回的：待处理，读全了
    for cid in ("100", "200"):
        row = store.get(cid)
        raw = json.loads(row["raw_json"])
        assert row["status"] == "pending" and row["reason"] == "", cid
        assert raw["replyCount"] == 0 and raw["repliesRead"] is True, cid
    # 楼中楼比读到的多、读到的里没有号主：转人工，不拟稿，也没有被当成读全
    row = store.get("102")
    assert row["status"] == "flagged" and row["reason"].startswith(service.REPLIED_PREFIX)
    assert json.loads(row["raw_json"]).get("repliesRead") is not True
    assert service.draft(store, cfg, None, now=SVC_NOW)["drafted"] == 2    # 只给 100、200 拟稿
    assert {store.get(cid)["status"] for cid in ("100", "200")} == {"drafted"}
    assert store.get("102")["status"] == "flagged"
    # ipLocation、images 进了 raw_json
    raw100 = json.loads(store.get("100")["raw_json"])
    assert raw100["ipLocation"] == "四川" and raw100["images"] == [HB_IMG]
    assert json.loads(store.get("200")["raw_json"])["images"] == []


def test_service_sync_skips_posts_whose_comment_count_did_not_change():
    from sph_reply import service
    cfg = svc_cfg()
    world = svc_world()
    cl, store = svc_client(world, cfg), svc_store()
    service.sync(cl, store, cfg, now=SVC_NOW, force=True)
    assert tree_opens(world, LINK) and tree_opens(world, LINK_B)
    world.opened.clear()
    # 第二轮：LINK 评论数变了；LINK_B 没变 → 不打开它的帖子页
    world.moments[0]["comment_num"] = 5
    second = service.sync(cl, store, cfg, now=SVC_NOW + 60)
    assert second["posts"] == 2 and second["fetched"] == 1
    assert tree_opens(world, LINK) and tree_opens(world, LINK_B) == []
    assert store.get("200")["status"] == "pending" and store.get("101")["status"] == "skipped"


def test_service_send_end_to_end_marks_sent():
    from sph_reply import service
    cfg = svc_cfg()
    world = svc_world()
    cl, store = svc_client(world, cfg), svc_store()
    service.sync(cl, store, cfg, now=SVC_NOW, force=True)
    approve(store, "100", "谢谢支持")
    result = service.send(cl, store, cfg, sleep=lambda s: None, clock=lambda: SVC_NOW)
    assert result["sent"] == 1 and result["failed"] == 0 and result["stopped"] == ""
    row = store.get("100")
    assert row["status"] == "sent" and row["draft"] == "谢谢支持" and row["sent_by"] == "auto"
    assert sends(world) == [("send", "100", "谢谢支持")]


def test_service_send_readback_miss_is_unconfirmed_and_never_auto_resent():
    from sph_reply import service
    cfg = svc_cfg()
    world = svc_world()
    cl, store = svc_client(world, cfg), svc_store()
    service.sync(cl, store, cfg, now=SVC_NOW, force=True)
    world.readback_into = None                       # 小黑盒回了发送成功，但回读时页面上没有我们这条
    approve(store, "100")
    result = service.send(cl, store, cfg, sleep=lambda s: None, clock=lambda: SVC_NOW)
    assert result["sent"] == 0 and result["failed"] == 1
    row = store.get("100")
    assert row["status"] == "failed" and row["reason"].startswith(service.UNCONFIRMED) and service.needs_confirm(row)
    assert len(sends(world)) == 1
    # 之后再同步（「结果未确认」会让这篇下一轮被重读）、拟稿、发送：一直留给人确认，不会被自动发第二次
    service.sync(cl, store, cfg, now=SVC_NOW + 600)
    service.sync(cl, store, cfg, now=SVC_NOW + 1200, force=True)
    service.draft(store, cfg, None, now=SVC_NOW + 1200)
    again = service.send(cl, store, cfg, sleep=lambda s: None, clock=lambda: SVC_NOW + 1300)
    assert again["sent"] == 0 and again["failed"] == 0
    row = store.get("100")
    assert row["status"] == "failed" and service.needs_confirm(row) and service.CHECKED_MSG not in row["reason"]
    assert len(sends(world)) == 1                    # 假页面上「发送」只被点过一次


def test_unconfirmed_stays_after_sync():
    """Review Focus 6：「结果未确认」的评论，下一轮同步随楼带回的楼中楼里没有我们的回复（别人回了一条）→
    状态和原因一字不变，不会变成「已核对……可以重新发送」（小黑盒 thread_readback 是 False）。"""
    from sph_reply import service
    cfg = svc_cfg()
    world = svc_world()
    cl, store = svc_client(world, cfg), svc_store()
    service.sync(cl, store, cfg, now=SVC_NOW, force=True)
    world.readback_into = None
    approve(store, "100")
    service.send(cl, store, cfg, sleep=lambda s: None, clock=lambda: SVC_NOW)
    before = store.get("100")
    assert before["status"] == "failed" and before["reason"].startswith(service.UNCONFIRMED)
    # 下一轮：100 这楼随楼带回一条别人的楼中楼（读全了），里面没有我们的回复
    world.trees[LINK][0] = floor(c(100, child_num=1, imgs=[{"url": HB_IMG}]), c(130, uid=3, replyid=100))
    world.moments[0]["comment_num"] = 5
    service.sync(cl, store, cfg, now=SVC_NOW + 600, force=True)
    after = store.get("100")
    assert (after["status"], after["reason"]) == (before["status"], before["reason"])
    assert service.CHECKED_MSG not in after["reason"] and service.needs_confirm(after)


# ================================================================：滑块遮罩盖住页面时点「发送」被吞（11-19 号 12 三次都没等到回应）


def _sent(w):
    return [a for a in w.actions if a[0] == "send"]


def test_captcha_js_knows_tencent_mask_and_risk_dialog_includes_it():
    """腾讯滑块（本机匿名打开帖子页实测）：全屏遮罩 #t_mask、#tcaptcha_transform_dy、iframe#tcaptcha_iframe_dy。"""
    for sel in ("#t_mask", "[id^=tcaptcha_]", "iframe[src*=captcha i]"):
        assert sel in H.CAPTCHA_JS
    assert "visibility" in H.CAPTCHA_JS                 # visibility:hidden 的遮罩还占地方，不能算看得见
    assert H.CAPTCHA_JS in H.RISK_DIALOG_JS


def test_captcha_text_says_not_sent_and_what_to_do():
    t = H.CAPTCHA_TEXT
    assert "滑块验证" in t and "不会替你做" in t and "没有发出任何回复" in t and "放心重发" in t
    assert "再试" in t and "重新扫码" in t


def test_read_with_captcha_mask_is_risk_control_with_captcha_text():
    w = World()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.risk, w.captcha = True, True
    with pytest.raises(RiskControl) as e:
        client(w).list_comments(LINK)
    assert str(e.value) == H.CAPTCHA_TEXT and e.value.code == -1
    w.captcha = False                                   # 别的验证框：照旧
    with pytest.raises(RiskControl) as e:
        client(w).list_comments(LINK)
    assert str(e.value) == H.RISK_TEXT


def test_send_point_on_captcha_is_risk_control_and_not_clicked():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.send_point = "captcha"
    with pytest.raises(RiskControl) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert str(e.value) == H.CAPTCHA_TEXT and e.value.code == -1
    assert not _sent(w)


@pytest.mark.parametrize("point, shown", [
    ("covered:DIV.t-mask", "DIV.t-mask"),
    ("offscreen", "不在屏幕里"),
    (None, "看不懂"),
    ({"x": 1}, "看不懂"),
])
def test_send_point_not_on_button_is_not_sent_and_not_clicked(point, shown):
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.send_point = point
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT and not isinstance(e.value, (NeedsManualCheck, RiskControl))
    assert str(e.value).startswith(H.COVERED_TEXT) and shown in str(e.value)
    assert "放心重发" in H.COVERED_TEXT
    assert not _sent(w)


def test_send_point_none_is_send_gone():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.send_point = "none"
    with pytest.raises(ChannelsError) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT and str(e.value).startswith(H.SEND_GONE_TEXT)
    assert not _sent(w)


def test_send_point_checked_right_before_click():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    i = next(k for k, a in enumerate(w.actions) if a[0] == "send")
    assert w.actions[i - 1] == ("evaluate", H.SEND_POINT_JS)


def test_send_point_js_measures_same_point_as_click():
    """和 pool._click 一样：先 scrollIntoView({block:'center'})，再取中心点、看最上面的元素。"""
    js = H.SEND_POINT_JS
    assert H.SEND_BTN_JS in js and "scrollIntoView({block: 'center'})" in js and "elementFromPoint" in js
    assert H.CAPTCHA_JS in js


def test_no_response_reports_no_create_request_and_page_state():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.create_hits = []
    w.after_send = {"captcha": False, "expanded": True, "editor": 2, "placeholder": False, "toast": ""}
    with pytest.raises(NeedsManualCheck) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    m = str(e.value)
    assert m.startswith(H.NO_RESPONSE_TEXT)
    assert "没看到页面发出 create 请求" in m and "回复框还开着" in m and "编辑器里还有 2 个字" in m
    assert "没有滑块" in m and "点之前按钮没被遮住" in m


def test_no_response_reports_create_sent_but_unanswered():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.create_hits = []
    w.unanswered = [{"path": H.CREATE, "failed": "net::ERR_TIMED_OUT"}, {"path": "/other", "failed": ""}]
    w.after_send = {"captcha": True, "expanded": False, "editor": 0, "placeholder": True, "toast": "操作太频繁"}
    with pytest.raises(NeedsManualCheck) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    m = str(e.value)
    assert "create 请求发出了，没收到响应（net::ERR_TIMED_OUT）" in m
    assert "页面上有滑块" in m and "回复框收起了" in m and "编辑器空了" in m and "提示「操作太频繁」" in m
    assert "/other" not in m


def test_no_response_evidence_never_breaks_needs_manual_check():
    for after, boom in ((None, None), ("x", None), (None, CdpError("evaluate", "断线"))):
        w = ReplyWorld()
        w.trees[LINK] = [floor(c(100, child_num=0))]
        w.create_hits = []
        w.after_send, w.after_send_raises = after, boom
        with pytest.raises(NeedsManualCheck) as e:
            reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
        assert str(e.value).startswith(H.NO_RESPONSE_TEXT) and "点后页面状态读不到" in str(e.value)


def test_no_response_evidence_has_no_long_toast():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.create_hits = []
    w.after_send = {"captcha": False, "expanded": True, "editor": 2, "placeholder": False, "toast": "长" * 80}
    with pytest.raises(NeedsManualCheck) as e:
        reply_client(w).reply(LINK, {"commentId": "100"}, "谢谢")
    assert "长" * 31 not in str(e.value)


# ---- 补：同步这条路碰到滑块（主会话 11-19：号 12 10:58「没读到小黑盒的帖子列表」，不能报成没读到／帖子已删）


def test_show_captcha_status_is_captcha_risk_not_generic_error():
    """页面源码：任何接口回 status=show_captcha，页面就弹腾讯滑块（本机匿名打开帖子页 tree 就回这个）。"""
    w = World()
    w.trees[LINK] = {"status": "show_captcha", "msg": "", "result": {}}
    with pytest.raises(RiskControl) as e:
        client(w).list_comments(LINK)
    assert str(e.value) == H.CAPTCHA_TEXT and e.value.code == -1


def test_missing_tree_with_captcha_mask_is_captcha_risk():
    w = World()
    w.captcha = True                                # 响应没等到，页面上是滑块遮罩
    with pytest.raises(RiskControl) as e:
        client(w).list_comments(LINK)
    assert str(e.value) == H.CAPTCHA_TEXT


def test_missing_tree_mask_appearing_late_is_still_seen():
    w = World()
    real = w.evaluate
    n = {"k": 0}

    def evaluate(expr):
        if expr == H.CAPTCHA_JS:
            n["k"] += 1
            return n["k"] >= 3                      # 第三次看才画出来
        return real(expr)

    w.evaluate = evaluate
    with pytest.raises(RiskControl):
        client(w).list_comments(LINK)


def test_missing_tree_without_mask_keeps_old_reason_and_waits_bounded():
    w = World()
    cl = client(w)
    slept = []
    cl._sleep = slept.append
    with pytest.raises(ChannelsError) as e:
        cl.list_comments(LINK)
    assert not isinstance(e.value, RiskControl) and "帖子可能已删除" in str(e.value)
    assert sum(slept) <= H.CAPTCHA_WAIT + H.PAGE_GAP[1]


def test_missing_post_list_with_captcha_mask_is_captcha_risk():
    w = World()
    w.captcha = True
    real = w.capture

    def capture(url, paths):
        return [r for r in real(url, paths) if urlsplit(r["url"]).path != H.EVENTS]

    w.capture = capture
    with pytest.raises(RiskControl) as e:
        client(w).list_posts()
    assert str(e.value) == H.CAPTCHA_TEXT
    w.captcha = False
    with pytest.raises(ChannelsError) as e:
        client(w).list_posts()
    assert not isinstance(e.value, RiskControl) and "没读到小黑盒的帖子列表" in str(e.value)


# ================================================================：「发送」那排菜单进场动画（0.5 秒）期间点不到，点前等它稳下来


def _points(w):
    return [a for a in w.actions if a == ("evaluate", H.SEND_POINT_JS)]


def _reply(w):
    cl = reply_client(w)
    slept = []
    cl._sleep = slept.append
    return cl, slept


def test_moving_menu_waits_then_clicks_once_after_two_steady_reads():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.send_point = ["moving", "moving", "send:940,855", "send:940,855"]
    cl, slept = _reply(w)
    cl.reply(LINK, {"commentId": "100"}, "谢谢")
    assert len(_sent(w)) == 1 and len(_points(w)) == 4
    assert slept.count(H.POLL_STEP) >= 3


def test_covered_by_input_wrapper_then_steady_clicks():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.send_point = ["covered:DIV.link-reply__input-wrapper", "send:940,855", "send:940,855"]
    cl, _ = _reply(w)
    cl.reply(LINK, {"commentId": "100"}, "谢谢")
    assert len(_sent(w)) == 1


def test_position_change_keeps_waiting():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.send_point = ["send:976,851", "send:940,855", "send:940,855"]
    cl, _ = _reply(w)
    cl.reply(LINK, {"commentId": "100"}, "谢谢")
    assert len(_sent(w)) == 1 and len(_points(w)) == 3


def test_never_steady_is_not_sent_without_clicking_and_waits_bounded():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.send_point = "moving"
    cl, slept = _reply(w)
    with pytest.raises(ChannelsError) as e:
        cl.reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT and not isinstance(e.value, (NeedsManualCheck, RiskControl))
    m = str(e.value)
    assert m.startswith(H.NOT_STEADY_TEXT) and "动画一直没结束" in m and "放心重发" in H.NOT_STEADY_TEXT
    assert not _sent(w)
    assert len(_points(w)) == int(H.READY_WAIT / H.POLL_STEP) + 1
    assert slept.count(H.POLL_STEP) <= int(H.READY_WAIT / H.POLL_STEP) + int(H.GATE_WAIT / H.POLL_STEP)


def test_position_never_settles_is_not_sent():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.send_point = [f"send:{900 + i},855" for i in range(20)]
    cl, _ = _reply(w)
    with pytest.raises(ChannelsError) as e:
        cl.reply(LINK, {"commentId": "100"}, "谢谢")
    assert str(e.value).startswith(H.NOT_STEADY_TEXT) and "位置一直在变" in str(e.value)
    assert not _sent(w)


def test_still_covered_after_wait_reports_what_covers_it():
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.send_point = "covered:DIV.link-reply__input-wrapper"
    cl, _ = _reply(w)
    with pytest.raises(ChannelsError) as e:
        cl.reply(LINK, {"commentId": "100"}, "谢谢")
    assert str(e.value).startswith(H.COVERED_TEXT) and "DIV.link-reply__input-wrapper" in str(e.value)
    assert not _sent(w)


@pytest.mark.parametrize("seq, err", [(["moving", "captcha"], RiskControl), (["moving", "none"], ChannelsError)])
def test_captcha_or_gone_while_waiting_stops_at_once(seq, err):
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.send_point = seq
    cl, _ = _reply(w)
    with pytest.raises(err):
        cl.reply(LINK, {"commentId": "100"}, "谢谢")
    assert not _sent(w) and len(_points(w)) == 2


def test_send_point_js_knows_menu_animation():
    js = H.SEND_POINT_JS
    assert "link-reply__menu-box" in js and "link-reply-menu-" in js and "getAnimations" in js
    assert "'moving'" in js and "'send:'" in js
    assert js.index(H.CAPTCHA_JS) < js.index("'moving'")         # 滑块先看：有滑块就不等


def test_wait_happens_before_pressed_send():
    """等待只在点之前：一直不稳定就不设 pressed_send（浏览器这时出错也算没发出）。"""
    w = ReplyWorld()
    w.trees[LINK] = [floor(c(100, child_num=0))]
    w.send_point = ["moving", CdpError("evaluate", "断线")]
    real = w.evaluate

    def evaluate(expr):
        out = real(expr)
        if isinstance(out, Exception):
            raise out
        return out

    w.evaluate = evaluate
    cl, _ = _reply(w)
    with pytest.raises(ChannelsError) as e:
        cl.reply(LINK, {"commentId": "100"}, "谢谢")
    assert e.value.code == NOT_SENT and not isinstance(e.value, NeedsManualCheck)
