"""小红书客户端（sph_reply/platforms/xiaohongshu.py）：读的一半和写的一半（回复一级评论）。

全部用假的浏览器页面，绝不打开真网站。样本来自 tests/fixtures/platforms/xiaohongshu-*.json
（真页面采样后去敏的）。号主 uid 在样本里是 "owner"。
唯一用真浏览器的是选择器测试（SPH_TEST_BROWSER=1 才跑）：在本机 127.0.0.1 加载 DOM 样本页，不联网。
"""
from __future__ import annotations

import copy
import http.server
import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from sph_reply import service
from sph_reply.browser.cdp import CdpError
from sph_reply.browser.pool import BrowserBusy
from sph_reply.client import (AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, IncompleteReplies,
                              NeedsManualCheck, RepliesUnreadable, RiskControl)
from sph_reply.config import load_config
from sph_reply.platforms import xiaohongshu as X
from sph_reply.platforms.douyin import NOT_SENT
from sph_reply.platforms.login import profile_name
from sph_reply.platforms.xiaohongshu import XiaohongshuClient, map_comment, map_note
from sph_reply.store import Storage

ROOT = Path(__file__).resolve().parent.parent
LOCAL_CHROMIUM = ROOT / "spikes" / "browser109" / "chrome-win" / "chrome.exe"
real_browser = pytest.mark.skipif(os.environ.get("SPH_TEST_BROWSER") != "1", reason="设 SPH_TEST_BROWSER=1 才跑真浏览器")
FIX = Path(__file__).resolve().parent / "fixtures" / "platforms"
STATE = {"cookies": [{"name": "web_session", "value": "s3cret", "domain": ".xiaohongshu.com", "path": "/"}],
         "profile": "acct-xiaohongshu-test", "uid": "owner", "nickname": "我的号"}
NOTE_URL_PREFIX = "https://www.xiaohongshu.com/explore/"


def fx(name):
    return json.loads((FIX / f"xiaohongshu-{name}.json").read_text(encoding="utf-8"))


def clone_page(page, prefix, has_more=True):
    """把一页评论的 id 都加上前缀，造出「另一页」。"""
    out = copy.deepcopy(page)
    for c in out["data"]["comments"]:
        c["id"] = prefix + c["id"]
        for s in c.get("sub_comments") or []:
            s["id"] = prefix + s["id"]
    out["data"]["has_more"] = has_more
    return out


def resp(path, body, status=200, host="https://edith.xiaohongshu.com"):
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    return {"url": host + path + "?x=1", "status": status, "text": text}


# ---------------------------------------------------------------- 假页面、假浏览器池、假世界

class FakePage:
    def __init__(self, world):
        self.world = world

    def capture(self, url, paths, wait_seconds=15):
        return self.world.capture(url, paths)

    def eval_capture(self, expr, paths, wait_seconds=10):
        return self.world.eval_capture(expr, paths)

    def click(self, element_js):
        return self.world.click(element_js)

    def click_capture(self, element_js, paths, wait_seconds=15):
        return self.world.click_capture(element_js, paths)

    def insert_text(self, text):
        self.world.insert_text(text)

    def evaluate(self, expr, await_promise=False):
        return self.world.evaluate(expr)

    def url(self):
        return self.world.location

    def cookies(self):
        return copy.deepcopy(self.world.jar)


class FakePool:
    """像真的 BrowserPool：每个 key 一个常驻浏览器，离开 with 块不关，close(key) 才关。
    同一个资料夹（user-data-dir）同时只能被一个浏览器用：别的 key 来开正被占着的资料夹 → CdpError。"""

    def __init__(self, world, root=Path("C:/nonexistent-profiles")):
        self.world, self.profile_root = world, root
        self.keys = []
        self.cookie_args = []
        self.busy = False
        self.close_error = False        # 离开 with 块时浏览器出错
        self.holders = {}               # 资料夹名 → 正开着它的浏览器的 key
        self.closed = []                # close(key) 关过的 key

    def close(self, key):
        self.closed.append(key)
        self.holders = {p: k for p, k in self.holders.items() if k != key}

    @contextmanager
    def page(self, key, profile, cookies=None):
        if self.busy:
            raise BrowserBusy("忙")
        self.keys.append((key, Path(profile).name))
        self.cookie_args.append(copy.deepcopy(cookies))
        holder = self.holders.setdefault(Path(profile).name, key)
        if holder != key:
            raise CdpError("launch", f"资料夹 {Path(profile).name} 正被 {holder} 的浏览器占着")
        try:
            yield FakePage(self.world)
        finally:
            if self.close_error:
                raise CdpError("close", "断线")


class World:
    """一个号主 owner、一篇笔记 n1（token tok1）的假小红书。

    n1 的评论页默认是 comment-page 的第 1 页（c2..c11）、comment-page-2 的第 2 页、再后面两页克隆页，都 has_more；
    测试按需改 pages。每个动作都记在 opened（打开的网址）和 actions（点击、滚动等）里。"""

    def __init__(self):
        self.notes = fx("note-manager")
        self.user_info = fx("user-info")
        p1, p2 = fx("comment-page"), fx("comment-page-2")
        self.pages = {"n1": [p1, p2, clone_page(p2, "d"), clone_page(p2, "e")]}
        self.cursor = {}
        self.opened, self.actions = [], []
        self.location = "about:blank"
        self.jar = []
        self.status = 200               # 所有响应的 HTTP 状态
        self.login_url = ""             # 非空：打开任何页面都停在这个网址（登录页、验证页）
        self.no_comment_response = False
        self.override = {}              # 路径 → 整段响应文字（造错误码）
        self.path_status = {}           # 路径 → 这条路径响应的 HTTP 状态（不给就用 status）
        self.expand_lands_on = ""       # 非空：点「展开」时页面被带去这个网址（登录页、验证页），没有 sub/page
        # ---- 写的那一半（回复）用的页面状态。打开笔记页时重置（像真的换页）
        self.rendered = []              # 页面上现在显示的一级评论 id（打开、滚动后才有）
        self.reply_for = None           # 点过哪条评论的「回复」（回复框出来了）
        self.focused = False            # 点过回复框
        self.input_text = ""            # 回复框里的字
        self.typed = []                 # 每次 insert_text 的文字（不管有没有焦点）
        self.posted = []                # 点「发送」时回复框里的字＝真的发出去的
        # 可以改的情况
        self.reply_buttons = True       # 评论上有没有「回复」
        self.input_appears = True       # 点了「回复」后回复框会不会出来
        self.send_ready = True          # 有字之后「发送」会不会变成可点
        self.send_button = True         # 点「发送」时按钮还在不在
        self.post_status = 200
        self.post_body = {"code": 0, "success": True, "msg": "成功", "data": {"comment": {"id": "new1"}}}
        self.post_hits = None           # 不为 None：点「发送」时原样返回（造「没等到回应」「回应看不懂」）
        self.lands = True               # 发表成功后，新回复会不会出现在这条评论的楼中楼里
        self.land_in_sub_page = False   # 新回复只在点「展开」后的 sub/page 里（最后一页）
        self.sub_pages = {}             # 根评论 id → 依次点「展开」得到的 sub/page 响应体（每次打开页面都从头点起）
        self.sub_cursor = {}            # 根评论 id → 这次打开页面后点过几次「展开」
        self.hidden = set()             # 数据里有、页面上却没画出来的评论 id
        self.after_post = None          # 点了「发送」之后要发生的事（登录失效、要验证……）
        self.target_text = None         # 不为 None：回复框上方「回复 @某人」那块显示的字（默认＝回复 + 那条评论的昵称）
        self.input_shown = None         # 不为 None：回复框里显示的字（默认＝插进去的字）

    def _r(self, path, body):
        text = self.override.get(path)
        return resp(path, body if text is None else text, status=self.path_status.get(path, self.status))

    def _note_id(self):
        return urlsplit(self.location).path.rsplit("/", 1)[1]

    @staticmethod
    def _ids(page):
        """一页 comment/page 画到页面上的评论：一级评论和它们自带的楼中楼。"""
        out = []
        for c in page["data"]["comments"]:
            out.append(c["id"])
            out += [s["id"] for s in c.get("sub_comments") or []]
        return out

    def capture(self, url, paths):
        self.opened.append(url)
        self.rendered, self.reply_for, self.focused, self.input_text = [], None, False, ""
        self.sub_cursor = {}
        if self.login_url:
            self.location = self.login_url
            return []
        self.location = url
        parts = urlsplit(url)
        out = []
        if parts.path == "/new/note-manager":
            out = [self._r(X.POSTED, self.notes), self._r(X.USER_INFO, self.user_info)]
        elif parts.path.startswith("/explore/"):
            note_id = parts.path.rsplit("/", 1)[1]
            self.cursor[note_id] = 0
            if not self.no_comment_response and note_id in self.pages:
                first = self.pages[note_id][0]
                self.rendered = self._ids(first)
                out = [self._r(X.COMMENT_PAGE, first)]
        return [r for r in out if urlsplit(r["url"]).path in paths]

    def eval_capture(self, expr, paths):
        self.actions.append(("eval", expr))
        note_id = self._note_id()
        pages = self.pages.get(note_id, [])
        nxt = self.cursor.get(note_id, 0) + 1
        if expr != X.SCROLL_COMMENTS_JS or nxt >= len(pages):
            return []
        self.cursor[note_id] = nxt
        self.rendered += self._ids(pages[nxt])
        return [self._r(X.COMMENT_PAGE, pages[nxt])]

    # ---- 点击、输入（只认客户端给的那几段 JS）

    def evaluate(self, expr):
        self.actions.append(("evaluate", expr))
        if expr == X.present_js(X.INPUT_JS):
            return self.reply_for is not None and self.input_appears
        if expr == X.SEND_READY_JS:
            return bool(self.input_text) and self.send_ready
        if expr == X.REPLY_TARGET_JS:
            if self.reply_for is None:
                return None
            return self.target_text if self.target_text is not None else "回复 " + self._nickname(self.reply_for)
        if expr == X.INPUT_TEXT_JS:
            if self.reply_for is None:
                return None
            return self.input_shown if self.input_shown is not None else self.input_text
        for cid in self.rendered:
            if expr == X.present_js(X.comment_el_js(cid)):
                return cid not in self.hidden
            if expr == X.present_js(X.reply_btn_js(cid)):
                return self.reply_buttons and cid not in self.hidden
            if expr == X.present_js(X.expand_btn_js(cid)):
                return self.sub_cursor.get(cid, 0) < len(self.sub_pages.get(cid) or [])
        return None

    def click(self, js):
        self.actions.append(("click", js))
        if js == X.INPUT_JS:
            if self.reply_for is not None and self.input_appears:
                self.focused = True
                return True
            return False
        for cid in self.rendered:
            if js == X.reply_btn_js(cid) and self.reply_buttons and cid not in self.hidden:
                self.reply_for = cid
                return True
        return False

    def insert_text(self, text):
        self.actions.append(("insert_text", text))
        self.typed.append(text)
        if self.focused:
            self.input_text += text

    def click_capture(self, js, paths):
        self.actions.append(("click_capture", js))
        if js == X.SEND_BTN_JS:
            if not self.send_button or self.reply_for is None:
                return None
            return self._post()
        for cid in self.rendered:
            if js == X.expand_btn_js(cid):
                if self.expand_lands_on:
                    self.location = self.expand_lands_on
                    return []
                pages = self.sub_pages.get(cid) or []
                i = self.sub_cursor.get(cid, 0)
                if i >= len(pages):
                    return None                         # 没有「展开」了
                self.sub_cursor[cid] = i + 1
                self.rendered += [s["id"] for s in pages[i]["data"]["comments"]]
                return [self._r(X.SUB_PAGE, pages[i])]
        return None

    def _post(self):
        self.posted.append(self.input_text)
        if self.post_hits is not None:
            hits = self.post_hits
        else:
            hits = [resp(X.COMMENT_POST, self.post_body, status=self.post_status)]
            body = self.post_body if isinstance(self.post_body, dict) else {}
            new_id = ((body.get("data") or {}).get("comment") or {}).get("id")
            if self.lands and new_id and body.get("code") == 0 and self.post_status == 200:
                self._land(self.reply_for, new_id, self.input_text)
        if self.after_post:
            self.after_post()
        return hits

    def _find(self, cid):
        """(根评论, 这条评论) 的原始数据：一级评论的根就是它自己；楼中楼在根评论自带的、或「展开」取到的里面找。"""
        for page in self.pages.get(self._note_id(), []):
            for c in page["data"]["comments"]:
                if c["id"] == cid:
                    return c, c
                subs = list(c.get("sub_comments") or [])
                for more in self.sub_pages.get(c["id"]) or []:
                    subs += more["data"]["comments"]
                for s in subs:
                    if s["id"] == cid:
                        return c, s
        return None, None

    def _nickname(self, cid):
        _, c = self._find(cid)
        return c["user_info"]["nickname"] if c else ""

    def _land(self, cid, new_id, text):
        """新回复（回的是 cid）出现在 cid 那一串楼中楼里：cid 是楼中楼时，就在它的根评论下面。"""
        root, _ = self._find(cid)
        new = sub(new_id, "owner", target=cid)
        new["content"] = text
        if self.land_in_sub_page:
            self.sub_pages[root["id"]][-1]["data"]["comments"].append(new)
            return
        root.setdefault("sub_comments", []).append(new)
        root["sub_comment_count"] = str(int(root.get("sub_comment_count") or 0) + 1)


def make_client(world=None, cfg=None, **kw):
    world = world or World()
    pool = FakePool(world)
    sleeps = []
    client = XiaohongshuClient(pool, sleep=sleeps.append, clock=kw.pop("clock", lambda: 0.0),
                               rand=kw.pop("rand", lambda a, b: (a + b) / 2), **kw)
    client.import_session(copy.deepcopy(STATE))
    if cfg is not None:
        client.configure(cfg)
    client.sleeps = sleeps
    return client, world, pool


# ---------------------------------------------------------------- 映射

def test_map_note_from_sample():
    raw = fx("note-manager")["data"]["notes"][0]
    n = map_note(raw)
    assert n["exportId"] == "n1"
    assert n["desc"]["description"] == "笔记标题1"
    assert n["commentCount"] == 1
    assert (n["likeCount"], n["favCount"], n["forwardCount"], n["readCount"]) == (0, 0, 0, 23)
    assert n["desc"]["media"] == [{"coverUrl": "https://example.invalid/x.jpg"}]
    # createTime：「time」是东八区的 ""，换成整数秒
    assert isinstance(n["createTime"], int) and n["createTime"] == 1794967260


def test_map_note_create_time_falls_back_to_visible_time():
    raw = fx("note-manager")["data"]["notes"][0]
    raw["time"] = ""
    assert map_note(raw)["createTime"] == 1794967314


def test_map_comment_from_sample():
    page = fx("comment-page")["data"]["comments"]
    raw = page[0]                                   # c2：一条带回的楼中楼 s1
    c = map_comment(raw, "owner")
    assert c["commentId"] == "c2"
    assert c["username"] == "u2" and c["commentNickname"] == raw["user_info"]["nickname"]
    assert c["commentContent"] == raw["content"]
    assert c["commentCreatetime"] == raw["create_time"] // 1000       # 毫秒 → 秒
    assert c["replyCount"] == 1 and c["commentLikeCount"] == int(raw["like_count"])
    assert c["isAuthor"] is False and c["images"] == [] and c["rootCommentId"] == "" and c["targetCommentId"] == ""
    [sub] = c["levelTwoComment"]
    assert sub["commentId"] == "s1" and sub["username"] == "u3"
    assert sub["targetCommentId"] == "c2" and sub["rootCommentId"] == ""
    assert sub["commentCreatetime"] == raw["sub_comments"][0]["create_time"] // 1000


def test_map_comment_images_from_pictures():
    raw = [c for c in fx("comment-page-2")["data"]["comments"] if c.get("pictures")][0]
    c = map_comment(raw, "owner")
    assert c["images"] == [raw["pictures"][0]["url_default"]]


def test_map_comment_owner_is_self():
    raw = fx("comment-page-own")["data"]["comments"][0]
    raw["user_info"]["user_id"] = "owner"
    c = map_comment(raw, "owner")
    assert c["isAuthor"] is True and c["username"] == "owner"
    assert map_comment(fx("comment-page-own")["data"]["comments"][0], "owner")["isAuthor"] is False


def test_map_comment_bad_reply_count_is_none():
    raw = fx("comment-page-own")["data"]["comments"][0]
    raw["sub_comment_count"] = None
    assert map_comment(raw, "owner")["replyCount"] is None


# ---------------------------------------------------------------- 读笔记

def test_list_posts_reads_note_manager_and_keeps_tokens():
    client, world, pool = make_client(cfg={})
    notes = client.list_posts(20)
    assert [n["exportId"] for n in notes] == ["n1"]
    assert world.opened == [X.NOTE_MANAGER]
    assert pool.keys == [("xiaohongshu:acct-xiaohongshu-test", "acct-xiaohongshu-test")]     # key 只按资料夹定
    client.list_comments("n1")
    q = parse_qs(urlsplit(world.opened[-1]).query)
    assert world.opened[-1].startswith(NOTE_URL_PREFIX + "n1?") and q["xsec_token"] == ["tok1"]
    assert q["xsec_source"] == ["pc_creatormng"]
    assert len(world.opened) == 2                   # 有 token 了，不再读笔记管理


def test_list_posts_page_size_truncates():
    world = World()
    base = world.notes["data"]["notes"][0]
    for i in (2, 3):
        extra = copy.deepcopy(base)
        extra["id"] = f"n{i}"
        world.notes["data"]["notes"].append(extra)
    client, _, _ = make_client(world, cfg={})
    assert [n["exportId"] for n in client.list_posts(2)] == ["n1", "n2"]


# ---------------------------------------------------------------- 读评论

def test_list_comments_reads_up_to_comment_pages():
    client, world, _ = make_client(cfg={"sync": {"comment_pages": 3}})
    client.list_posts()
    comments = client.list_comments("n1")
    assert len(comments) == 30
    assert [c["commentId"] for c in comments][:2] == ["c2", "c3"]
    assert len([o for o in world.opened if "/explore/" in o]) == 1
    assert [a for a in world.actions if a[0] == "eval"] == [("eval", X.SCROLL_COMMENTS_JS)] * 2     # 第 4 页不读


def test_list_comments_default_pages_when_setting_missing():
    client, world, _ = make_client(cfg={"sync": {}})
    client.list_posts()
    assert len(client.list_comments("n1")) == 30
    assert client.reply_sub_comments is False


def test_list_comments_stops_when_has_more_false():
    world = World()
    world.pages["n1"][1]["data"]["has_more"] = False
    client, _, _ = make_client(world, cfg={"sync": {"comment_pages": 5}})
    client.list_posts()
    assert len(client.list_comments("n1")) == 20
    assert len([a for a in world.actions if a[0] == "eval"]) == 1


def test_list_comments_stops_when_scroll_brings_nothing():
    world = World()
    world.pages["n1"] = world.pages["n1"][:1]          # 第一页说还有，但滚动之后没有新的 comment/page
    client, _, _ = make_client(world, cfg={"sync": {"comment_pages": 3}})
    client.list_posts()
    assert len(client.list_comments("n1")) == 10


def test_list_comments_dedups_by_id():
    world = World()
    world.pages["n1"][1] = copy.deepcopy(world.pages["n1"][0])        # 第 2 页和第 1 页一样
    client, _, _ = make_client(world, cfg={"sync": {"comment_pages": 2}})
    client.list_posts()
    assert len(client.list_comments("n1")) == 10


def test_list_comments_missing_response_fails_only_this_note():
    world = World()
    world.no_comment_response = True
    client, _, _ = make_client(world, cfg={})
    client.list_posts()
    with pytest.raises(ChannelsError) as e:
        client.list_comments("n1")
    assert not isinstance(e.value, (AuthExpired, RiskControl)) and e.value.code is None


def test_list_comments_error_code_fails_only_this_note():
    world = World()
    world.override[X.COMMENT_PAGE] = json.dumps({"code": -510001, "success": False, "msg": "笔记不存在"})
    client, _, _ = make_client(world, cfg={})
    client.list_posts()
    with pytest.raises(ChannelsError) as e:
        client.list_comments("n1")
    assert not isinstance(e.value, (AuthExpired, RiskControl)) and e.value.code is None
    assert "-510001" in str(e.value) and "笔记不存在" in str(e.value)


def test_list_comments_without_token_reads_note_manager_once():
    client, world, _ = make_client(cfg={})
    comments = client.list_comments("n1")           # 内存里没 token：先读笔记管理
    assert world.opened[0] == X.NOTE_MANAGER and world.opened[1].startswith(NOTE_URL_PREFIX + "n1?")
    assert comments
    with pytest.raises(ChannelsError) as e:
        client.list_comments("nope")                # 笔记管理里也没有：只读一次笔记管理，然后报错
    assert e.value.code is None and not isinstance(e.value, (AuthExpired, RiskControl))
    assert world.opened.count(X.NOTE_MANAGER) == 2


def test_list_replies_from_thread_read_in_list_comments():
    world = World()
    client, _, _ = make_client(world, cfg={"sync": {"comment_pages": 1}})
    client.list_posts()
    client.list_comments("n1")
    opened = len(world.opened)
    full = client.list_replies("c2", 1)
    assert [r["commentId"] for r in full] == ["s1"] and full[0]["targetCommentId"] == "c2"
    with pytest.raises(IncompleteReplies) as e:     # c3 的 sub_comment_has_more 为真：没读全
        client.list_replies("c3", 2)
    assert [r["commentId"] for r in e.value.replies] == ["s2"] and e.value.code is None
    assert client.list_replies("c6", 0) == []       # 没有楼中楼的评论：读全了，空
    assert len(world.opened) == opened and not [a for a in world.actions if a[0] == "eval"]    # 不打开新页面


def test_list_replies_unread_comment_is_incomplete():
    client, _, _ = make_client(cfg={})
    with pytest.raises(IncompleteReplies):
        client.list_replies("never-read", 1)


def world_with_two_notes():
    """n1 之外再加一篇 n2（token tok2）：只有一页，评论和楼中楼的 id 前面都加 x。"""
    world = World()
    extra = copy.deepcopy(world.notes["data"]["notes"][0])
    extra["id"], extra["xsec_token"] = "n2", "tok2"
    world.notes["data"]["notes"].append(extra)
    world.pages["n2"] = [clone_page(world.pages["n1"][0], "x", has_more=False)]
    return world


def test_reread_replaces_this_notes_threads_and_keeps_others():
    world = world_with_two_notes()
    client, _, _ = make_client(world, cfg={"sync": {"comment_pages": 1}})
    client.list_comments("n1")
    client.list_comments("n2")
    assert [r["commentId"] for r in client.list_replies("c2", 1)] == ["s1"]
    world.pages["n1"][0]["data"]["comments"].pop(0)         # c2 被删了
    client.list_comments("n1")
    with pytest.raises(IncompleteReplies) as e:              # 上次记下的 c2 那串作废，不拿旧的回答
        client.list_replies("c2", 1)
    assert e.value.replies == []
    assert [r["commentId"] for r in client.list_replies("c5", 1)] == ["s4"]       # 这次读到的照常
    assert [r["commentId"] for r in client.list_replies("xc2", 1)] == ["xs1"]     # 别的笔记的照旧
    world.no_comment_response = True
    with pytest.raises(ChannelsError):
        client.list_comments("n1")                           # 这一篇这次没读成：一开始就把它上次的作废
    with pytest.raises(IncompleteReplies):
        client.list_replies("c5", 1)
    assert [r["commentId"] for r in client.list_replies("xc2", 1)] == ["xs1"]


def test_thread_cap_never_drops_the_batch_being_stored(monkeypatch):
    monkeypatch.setattr(X, "MAX_THREADS", 5)
    world = world_with_two_notes()
    client, _, _ = make_client(world, cfg={"sync": {"comment_pages": 1}})
    client.list_comments("n1")                               # 10 串，超过上限也一串不丢
    assert [r["commentId"] for r in client.list_replies("c2", 1)] == ["s1"]
    assert client.list_replies("c11", 0) == []
    client.list_comments("n2")                               # 超过上限：丢的是别的笔记（n1），这一篇的一串不丢
    assert [r["commentId"] for r in client.list_replies("xc2", 1)] == ["xs1"]
    assert client.list_replies("xc11", 0) == []
    with pytest.raises(IncompleteReplies):
        client.list_replies("c2", 1)


# ---------------------------------------------------------------- 登录、风控

@pytest.mark.parametrize("url", ["https://creator.xiaohongshu.com/login?redirectReason=401",
                                 "https://www.xiaohongshu.com/login"])
def test_redirect_to_login_is_auth_expired(url):
    world = World()
    world.login_url = url
    client, _, _ = make_client(world, cfg={})
    with pytest.raises(AuthExpired) as e:
        client.list_posts()
    assert str(e.value) == X.LOGIN_LOST


def test_note_page_login_redirect_is_auth_expired():
    world = World()
    client, _, _ = make_client(world, cfg={})
    client.list_posts()
    world.login_url = "https://www.xiaohongshu.com/login"
    with pytest.raises(AuthExpired):
        client.list_comments("n1")


@pytest.mark.parametrize("status", [461, 471])
def test_http_461_471_are_risk_control(status):
    world = World()
    world.status = status
    client, _, _ = make_client(world, cfg={})
    with pytest.raises(RiskControl) as e:
        client.list_posts()
    assert e.value.code == status and str(e.value) == X.RISK_TEXT


def test_json_code_300011_is_risk_control():
    world = World()
    world.override[X.POSTED] = json.dumps({"code": 300011, "success": False, "msg": "账号异常"})
    client, _, _ = make_client(world, cfg={})
    with pytest.raises(RiskControl) as e:
        client.list_posts()
    assert e.value.code == 300011


@pytest.mark.parametrize("url", ["https://www.xiaohongshu.com/website-login/captcha?redirectPath=x",
                                 "https://edith.xiaohongshu.com/verify/page"])
def test_verify_page_is_risk_control(url):
    world = World()
    world.login_url = url
    client, _, _ = make_client(world, cfg={})
    with pytest.raises(RiskControl):
        client.list_posts()


def test_token_in_note_url_is_not_mistaken_for_verify_page():
    world = World()
    world.notes["data"]["notes"][0]["xsec_token"] = "tokverifycaptcha"
    client, _, _ = make_client(world, cfg={})
    client.list_posts()
    assert client.list_comments("n1")               # 网址里 token 带 verify 字样：只看域名和路径，不当验证页


def test_other_error_code_is_plain_channels_error():
    world = World()
    world.override[X.POSTED] = json.dumps({"code": -1, "success": False, "msg": "出错了"})
    client, _, _ = make_client(world, cfg={})
    with pytest.raises(ChannelsError) as e:
        client.list_posts()
    assert not isinstance(e.value, (AuthExpired, RiskControl)) and e.value.code is None
    assert "-1" in str(e.value) and "出错了" in str(e.value)


def test_check_login_reads_user_info():
    client, world, _ = make_client(cfg={})
    client.check_login()                            # uid 对得上
    assert world.opened == [X.NOTE_MANAGER] and client.nickname == "用户1"
    world.user_info["data"]["userId"] = "someone-else"
    with pytest.raises(AuthExpired) as e:
        client.check_login()
    assert str(e.value) == X.OTHER_ACCOUNT


def test_check_login_empty_user_is_auth_expired():
    world = World()
    world.user_info["data"]["userId"] = ""
    client, _, _ = make_client(world, cfg={})
    with pytest.raises(AuthExpired):
        client.check_login()


def test_finder_username_reads_login_when_session_has_no_uid():
    world = World()
    pool = FakePool(world)
    client = XiaohongshuClient(pool, sleep=lambda s: None)
    client.import_session({"cookies": [], "profile": "acct-xiaohongshu-test"})
    assert client.finder_username == "owner"
    assert client.export_session()["uid"] == "owner" and client.export_session()["nickname"] == "用户1"


@pytest.mark.parametrize("trouble", ["verify_page", "http_461"])
def test_finder_username_does_not_swallow_risk_control(trouble):
    """会话里没有 uid、一打开就要验证：finder_username 照实抛 RiskControl（引擎按风控处理），
    不像 check_login 那样当成「还登着」吞掉、拿空 uid 接着一篇篇开页面。"""
    world = World()
    if trouble == "verify_page":
        world.login_url = "https://www.xiaohongshu.com/website-login/captcha?redirectPath=x"
    else:
        world.status = 461
    client, _, _ = make_client(world, cfg={})
    client.import_session(login_state())
    with pytest.raises(RiskControl):
        client.finder_username
    assert world.opened == [X.NOTE_MANAGER] and client.export_session()["uid"] == ""


def test_finder_username_user_info_without_uid_is_auth_expired():
    """user-info 里没有 uid：照 _read_identity 的规矩是登录失效（AuthExpired 也是 ChannelsError），同 check_login。"""
    world = World()
    world.user_info["data"]["userId"] = ""
    client, _, _ = make_client(world, cfg={})
    client.import_session(login_state())
    with pytest.raises(ChannelsError) as e:
        client.finder_username
    assert isinstance(e.value, AuthExpired) and str(e.value) == X.LOGIN_LOST


def test_finder_username_still_empty_after_reading_is_channels_error(monkeypatch):
    """读完身份 uid 还是空的（页面没给出 uid）：抛 ChannelsError（code 为 None），不返回空字符串。"""
    client, world, _ = make_client(cfg={})
    client.import_session(login_state())
    monkeypatch.setattr(client, "_read_identity", lambda tab: None)
    with pytest.raises(ChannelsError) as e:
        client.finder_username
    assert e.value.code is None and not isinstance(e.value, (AuthExpired, RiskControl, BrowserBusyError))
    assert "读不到小红书账号 id" in str(e.value)


def test_check_login_risk_control_still_logged_in():
    world = World()
    world.status = 461
    client, _, _ = make_client(world, cfg={})
    client.check_login()                            # 要验证说明号还登着（同抖音），不当作失效


# ---------------------------------------------------------------- ping、忙、节奏

def test_ping_skips_page_within_10_minutes():
    now = [1000.0]
    client, world, _ = make_client(cfg={}, clock=lambda: now[0])
    client.list_posts()                              # 成功读过页面
    assert len(world.opened) == 1
    now[0] += 599
    client.ping()
    assert len(world.opened) == 1
    now[0] += 2                                      # 一共过了 601 秒
    client.ping()
    assert world.opened == [X.NOTE_MANAGER, X.NOTE_MANAGER]
    client.ping()                                    # ping 成功也记下时间
    assert len(world.opened) == 2


def test_ping_without_any_read_opens_page():
    client, world, _ = make_client(cfg={})
    client.ping()
    assert world.opened == [X.NOTE_MANAGER]


def test_read_when_browser_busy():
    client, _, pool = make_client(cfg={})
    pool.busy = True
    for call in (client.list_posts, client.check_login, lambda: client.list_comments("n1")):
        with pytest.raises(BrowserBusyError) as e:
            call()
        assert e.value.code is None


def test_browser_error_is_channels_error_without_code():
    world = World()
    client, _, _ = make_client(world, cfg={})

    def boom(url, paths):
        raise CdpError("capture", "断线")

    world.capture = boom
    with pytest.raises(ChannelsError) as e:
        client.list_posts()
    assert e.value.code is None and not isinstance(e.value, (AuthExpired, RiskControl, BrowserBusyError))


def test_pages_are_spaced_3_to_8_seconds():
    calls = []

    def rand(a, b):
        calls.append((a, b))
        return 5.5

    client, world, _ = make_client(cfg={}, rand=rand)
    client.list_comments("n1")                       # 没有 token：读笔记管理，再开笔记页 → 两次打开
    assert calls == [(3, 8)] and client.sleeps == [5.5]      # 客户端第一次打开不停
    assert len(world.opened) == 2
    client.list_posts()                              # 新的 with 块也一样：时钟没走，停满 3–8 秒
    assert calls == [(3, 8)] * 2 and client.sleeps == [5.5, 5.5]
    assert len(world.opened) == 3


def test_page_gap_counts_time_since_last_open_across_blocks():
    """间隔按客户端算：一次同步里「我是谁」、读笔记、每篇读评论各是一个 with 块，块与块之间也要隔开；
    距上次打开已经过了足够久就不停，只过了一部分就只补差额。"""
    now = [1000.0]
    client, world, _ = make_client(cfg={}, clock=lambda: now[0])
    client.list_posts()                              # 第一次打开：不停
    assert client.sleeps == []
    now[0] += 9                                      # 过了 9 秒，超过 5.5
    client.list_comments("n1")
    assert client.sleeps == []
    now[0] += 2                                      # 只过了 2 秒：补 3.5 秒
    client.list_posts()
    assert client.sleeps == [3.5]
    now[0] += 5.5                                    # 正好够
    client.check_login()
    assert client.sleeps == [3.5] and len(world.opened) == 4


def test_failed_open_still_counts_for_page_gap():
    """打开时浏览器出错（不知道页面开了没有）也记下时刻：下一次打开照样隔开。"""
    world = World()
    client, _, _ = make_client(world, cfg={})
    real = world.capture
    world.capture = _boom
    with pytest.raises(ChannelsError):
        client.list_posts()
    world.capture = real
    client.list_posts()
    assert client.sleeps == [5.5]


def test_never_opens_notification_page():
    client, world, _ = make_client(cfg={})
    client.list_posts()
    client.list_comments("n1")
    client.check_login()
    client.ping()
    assert world.opened and not [u for u in world.opened if "/notification" in u or "you/mentions" in u]


# ---------------------------------------------------------------- 会话

def test_cookies_are_passed_and_refreshed_from_browser():
    world = World()
    client, _, pool = make_client(world, cfg={})
    world.jar = [{"name": "web_session", "value": "fresh", "domain": ".xiaohongshu.com", "path": "/", "size": 20},
                 {"name": "other", "value": "x", "domain": ".example.com", "path": "/"}]
    client.list_posts()
    assert pool.cookie_args[0][0]["value"] == "s3cret"
    state = client.export_session()
    assert [c["value"] for c in state["cookies"] if c["name"] == "web_session"] == ["fresh"]
    assert all("size" not in c and c["name"] != "other" for c in state["cookies"])
    assert state["profile"] == "acct-xiaohongshu-test" and state["uid"] == "owner"
    client.list_posts()
    assert pool.cookie_args[1][0]["value"] == "fresh"


def test_profile_name_when_session_has_none():
    world = World()
    pool = FakePool(world)
    client = XiaohongshuClient(pool, sleep=lambda s: None)
    client.import_session({"cookies": [], "uid": "owner"})
    client.list_posts()
    assert pool.keys[0][1] == profile_name("xiaohongshu", "owner")
    assert pool.keys[0][0] == "xiaohongshu:" + profile_name("xiaohongshu", "owner")     # key 只按资料夹定


def login_state(uid="owner"):
    """扫码登录存下的那种会话（login._on_success）：只有 cookie 和资料夹，没有 uid、昵称。cookie 是新扫码拿到的。"""
    return {"cookies": [dict(STATE["cookies"][0], value="n3w")], "profile": profile_name("xiaohongshu", uid)}


def test_session_without_uid_keeps_one_browser_key_through_a_sync():
    """刚扫码绑定的号第一次同步：先问「我是谁」、读到 uid 之后再读笔记和评论，始终是同一个浏览器（同一个 key）。
    key 随 uid 变的话，同一个资料夹会被两个 key 各开一个浏览器（真的浏览器池里第二个起不来）。"""
    world = World()
    world.pages["n1"] = [own_page()]
    client, _, pool = make_client(world, cfg=svc_cfg())
    client.import_session(login_state())
    result = service.sync(client, svc_store(), svc_cfg(), now=SVC_NOW, force=True)
    assert result["failed"] == [] and result["fetched"] == 1, result
    assert client.export_session()["uid"] == "owner"
    profile = profile_name("xiaohongshu", "owner")
    assert len(pool.keys) == 3                                       # 我是谁、笔记管理、笔记页
    assert set(pool.keys) == {("xiaohongshu:" + profile, profile)}


def test_release_browser_closes_the_browser_key():
    world = World()
    pool = FakePool(world)
    client = XiaohongshuClient(pool, sleep=lambda s: None)
    client.import_session(login_state())
    before = client._browser_key()
    assert client.finder_username == "owner"
    assert client._browser_key() == before == "xiaohongshu:" + profile_name("xiaohongshu", "owner")    # 读到 uid 前后不变
    client.release_browser()
    assert pool.closed == [before] and pool.holders == {}
    XiaohongshuClient(None).release_browser()                        # 没有浏览器池：什么都不做，不抛错


def test_rescan_releases_the_old_browser_of_the_same_account():
    """重新扫码（accounts._finish_login）：新会话没有 uid，release_browser 关掉的正是引擎里旧客户端开着的那个浏览器。"""
    world = World()
    old, _, pool = make_client(world, cfg={})
    old.import_session(dict(copy.deepcopy(STATE), profile=profile_name("xiaohongshu", "owner")))
    old.list_posts()                                                 # 旧浏览器开着，拿着旧登录
    new = XiaohongshuClient(pool, sleep=lambda s: None)
    new.import_session(login_state())
    new.release_browser()
    assert pool.closed == [old._browser_key()] and pool.holders == {}
    assert new.list_comments("n1")                                   # 按新 cookie 重开
    assert pool.cookie_args[-1][0]["value"] == "n3w"


# ---------------------------------------------------------------- 回复一级评论（写的那一半）

def own_page(**c1_fields):
    """自己笔记 n1 的评论页：只有 c1（评论人 u1，没有楼中楼，has_more 为假）。可以改 c1 的字段。"""
    page = fx("comment-page-own")
    page["data"]["comments"][0].update(c1_fields)
    return page


def sub(sid, uid, target="c1"):
    """一条楼中楼（回的是 target）。"""
    return {"id": sid, "content": "回复内容", "create_time": 1794967400000, "like_count": "0",
            "user_info": {"user_id": uid, "nickname": "昵称" + uid, "image": "https://example.invalid/x.jpg"},
            "target_comment": {"id": target, "user_info": {"user_id": "u1"}}}


def sub_page(*subs, has_more=False):
    return {"code": 0, "success": True, "msg": "成功",
            "data": {"comments": list(subs), "cursor": "", "has_more": has_more}}


def note_url_with_anchor(cid, note="n1", token="tok1"):
    return NOTE_URL_PREFIX + note + "?" + urlencode({"xsec_token": token, "xsec_source": "pc_creatormng",
                                                      "anchorCommentId": cid})


def comment_c1():
    """同步时存下的 c1（service 交给 reply 的就是它）。"""
    return map_comment(fx("comment-page-own")["data"]["comments"][0], "owner")


def reply_setup(pages=None, cfg=None, read_tokens=True):
    """n1 默认只有自己笔记那一页（c1）。先 list_posts 拿到 token（像同步过），再清掉记录：之后记下的都是 reply 做的。"""
    world = World()
    world.pages["n1"] = pages if pages is not None else [own_page()]
    client, _, pool = make_client(world, cfg=cfg if cfg is not None else {})
    if read_tokens:
        client.list_posts()
    world.opened.clear()
    world.actions.clear()
    client.sleeps.clear()
    pool.keys.clear()
    return client, world, pool, comment_c1()


def actions_of(world, kind):
    return [a[1] for a in world.actions if a[0] == kind]


def _boom(*args, **kwargs):
    raise CdpError("capture", "断线")


def test_reply_success_after_readback_sees_new_id():
    client, world, pool, c1 = reply_setup()
    client.reply("n1", c1, "谢谢喜欢")
    assert world.typed == ["谢谢喜欢"] and world.opened.count(note_url_with_anchor("c1")) == 2
    assert world.posted == ["谢谢喜欢"]
    assert actions_of(world, "click") == [X.reply_btn_js("c1"), X.INPUT_JS]
    assert actions_of(world, "click_capture") == [X.SEND_BTN_JS]
    assert len(pool.keys) == 1                              # 全程同一个 with pool.page 块
    # 同步（reply_setup 里的 list_posts）刚开过页面、时钟没走：打开笔记页前先停 3–8 秒；发完先等 5 秒，重开前再停 3–8 秒
    assert client.sleeps == [5.5, X.READBACK_DELAY, 5.5]


@pytest.mark.parametrize("content, typed", [("第一行\n第二行", "第一行 第二行"),
                                            ("  第一行\r\n第二行\n", "第一行 第二行"),
                                            ("好的\U0001F60A\n谢谢", "好的\U0001F60A 谢谢")])
def test_reply_flattens_newlines(content, typed):
    client, world, _, c1 = reply_setup()
    client.reply("n1", c1, content)
    assert world.typed == [typed] and world.posted == [typed]


def test_reply_over_280_chars_not_sent():
    client, world, pool, c1 = reply_setup()
    with pytest.raises(ChannelsError) as e:
        client.reply("n1", c1, "字" * 281)
    assert e.value.code == NOT_SENT and "280" in str(e.value)
    assert world.opened == [] and pool.keys == [] and world.typed == []     # 没打开页面
    client, world, _, c1 = reply_setup()
    client.reply("n1", c1, "字" * 280)                     # 正好 280 字照发
    assert world.posted == ["字" * 280]


def test_reply_empty_text_not_sent():
    client, world, pool, c1 = reply_setup()
    with pytest.raises(ChannelsError) as e:
        client.reply("n1", c1, " \n\r\n ")
    assert e.value.code == NOT_SENT and world.opened == [] and pool.keys == []


def test_reply_comment_not_found_not_sent():
    client, world, _, c1 = reply_setup(pages=World().pages["n1"])      # c2.. 每页都说还有，没有 c1
    with pytest.raises(ChannelsError) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == NOT_SENT and str(e.value) == X.NOT_FOUND_TEXT
    assert not isinstance(e.value, (AuthExpired, RiskControl, NeedsManualCheck, AlreadyReplied))
    assert len(actions_of(world, "eval")) == 2              # 一共看了 3 页（comment_pages 默认 3）
    assert actions_of(world, "click") == [] and world.typed == []


def test_reply_owner_already_replied_not_sent():
    page = lambda: own_page(sub_comments=[sub("s9", "owner")], sub_comment_count="1")
    client, world, _, c1 = reply_setup(pages=[page()])
    with pytest.raises(AlreadyReplied) as e:
        client.reply("n1", c1, "谢谢")
    assert not isinstance(e.value, RepliesUnreadable)
    assert e.value.code == NOT_SENT and str(e.value) == X.OWNER_REPLIED_TEXT
    assert world.typed == [] and actions_of(world, "click") == []
    client, world, _, c1 = reply_setup(pages=[page()])
    with pytest.raises(AlreadyReplied):                     # 人看过也不发：号主回过是读到的
        client.reply("n1", c1, "谢谢", person_checked=True)
    assert world.typed == []


def test_reply_incomplete_thread_needs_person():
    page = lambda: own_page(sub_comments=[sub("s9", "u9")], sub_comment_count="3", sub_comment_has_more=True)
    client, world, _, c1 = reply_setup(pages=[page()])
    with pytest.raises(RepliesUnreadable) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == NOT_SENT and "小红书" in str(e.value) and "抖音" not in str(e.value)
    assert world.typed == [] and actions_of(world, "click") == []
    client, world, _, c1 = reply_setup(pages=[page()])
    client.reply("n1", c1, "谢谢", person_checked=True)     # 人到小红书里看过：照发
    assert world.posted == ["谢谢"]


def test_reply_risk_on_post_is_risk_control():
    client, world, _, c1 = reply_setup()
    world.post_status = 461
    with pytest.raises(RiskControl) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == 461
    assert world.opened.count(note_url_with_anchor("c1")) == 1      # 平台拒收：不回读


def test_reply_300011_on_post_is_risk_control():
    client, world, _, c1 = reply_setup()
    world.post_body = {"code": 300011, "success": False, "msg": "账号异常"}
    with pytest.raises(RiskControl) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == 300011


@pytest.mark.parametrize("hits", [[], [resp(X.COMMENT_POST, "")]])
def test_reply_no_post_response_is_unconfirmed(hits):
    client, world, _, c1 = reply_setup()
    world.post_hits = hits                                  # 没等到回应／回应没有内容
    with pytest.raises(NeedsManualCheck) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code is None and str(e.value) == X.NO_RESPONSE_TEXT
    assert world.posted == ["谢谢"] and world.opened.count(note_url_with_anchor("c1")) == 1


@pytest.mark.parametrize("verify_url", ["https://www.xiaohongshu.com/website-login/captcha?redirectPath=x",
                                        "https://www.xiaohongshu.com/verify/page"])
def test_reply_no_post_response_on_verify_page_is_unconfirmed(verify_url):
    client, world, _, c1 = reply_setup()
    world.post_hits = []                                    # 按了发送，comment/post 没回应
    world.after_post = lambda: setattr(world, "location", verify_url)     # 页面停在验证页
    with pytest.raises(NeedsManualCheck) as e:
        client.reply("n1", c1, "谢谢")
    assert not isinstance(e.value, RiskControl) and e.value.code is None and e.value.code != NOT_SENT
    assert str(e.value) == X.NO_RESPONSE_TEXT and world.posted == ["谢谢"]


@pytest.mark.parametrize("status, body", [
    (500, {"code": -1, "success": False, "msg": "服务器繁忙"}),
    (502, {"code": -9101, "success": False, "msg": "评论内容违规"}),
    (503, {"code": 300011, "success": False, "msg": "账号异常"}),         # 5xx 不管 body 里是什么码
    (500, "<html>Internal Server Error</html>"),
])
def test_reply_post_5xx_is_unconfirmed(status, body):
    client, world, _, c1 = reply_setup()
    world.post_hits = [resp(X.COMMENT_POST, body, status=status)]
    with pytest.raises(NeedsManualCheck) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code is None and not isinstance(e.value, RiskControl)
    assert str(status) in str(e.value)
    assert world.opened.count(note_url_with_anchor("c1")) == 1      # 不回读：没有新 id


def test_reply_post_4xx_error_code_still_rejected():
    client, world, _, c1 = reply_setup()
    world.post_hits = [resp(X.COMMENT_POST, {"code": -9101, "success": False, "msg": "评论内容违规"}, status=400)]
    with pytest.raises(ChannelsError) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == -9101 and not isinstance(e.value, NeedsManualCheck)


@pytest.mark.parametrize("text, location, kind", [
    ("<html>出错了</html>", None, NeedsManualCheck),
    ("<html>安全验证</html>", "https://www.xiaohongshu.com/website-login/captcha?redirectPath=x", RiskControl),
    (json.dumps({"success": True}), None, NeedsManualCheck),               # 没有 code
    (json.dumps({"code": "0", "data": {"comment": {"id": "new1"}}}), None, NeedsManualCheck),   # code 不是数字
])
def test_reply_post_response_unclear(text, location, kind):
    client, world, _, c1 = reply_setup()
    world.post_hits = [resp(X.COMMENT_POST, text)]
    if location:
        world.after_post = lambda: setattr(world, "location", location)
    with pytest.raises(kind) as e:
        client.reply("n1", c1, "谢谢")
    if kind is NeedsManualCheck:
        assert e.value.code is None and str(e.value) == X.NO_RESPONSE_TEXT
    else:
        assert e.value.code is not None


def test_reply_code_0_without_id_is_unconfirmed():
    client, world, _, c1 = reply_setup()
    world.post_body = {"code": 0, "success": True, "msg": "成功", "data": {}}
    with pytest.raises(NeedsManualCheck) as e:
        client.reply("n1", c1, "谢谢")
    assert str(e.value) == X.UNCONFIRMED_TEXT
    assert world.opened.count(note_url_with_anchor("c1")) == 1      # 没有 id 可找：不回读


def test_reply_readback_missing_is_unconfirmed():
    client, world, _, c1 = reply_setup()
    world.lands = False                                     # 发表说成功，但楼中楼里看不到
    with pytest.raises(NeedsManualCheck) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code is None and str(e.value) == X.UNCONFIRMED_TEXT
    assert world.opened.count(note_url_with_anchor("c1")) == 2


def test_reply_login_lost_during_readback_is_unconfirmed():
    client, world, _, c1 = reply_setup()
    world.after_post = lambda: setattr(world, "login_url", "https://www.xiaohongshu.com/login")
    with pytest.raises(NeedsManualCheck) as e:
        client.reply("n1", c1, "谢谢")
    assert not isinstance(e.value, AuthExpired) and e.value.code is None
    assert str(e.value) == X.UNCONFIRMED_TEXT
    assert world.opened[-1] == note_url_with_anchor("c1")   # 回读确实打开过（被带去了登录页）


@pytest.mark.parametrize("trouble", ["risk", "verify", "browser", "error_code", "no_response"])
def test_reply_readback_errors_are_unconfirmed(trouble):
    client, world, _, c1 = reply_setup()

    def after():
        if trouble == "risk":
            world.status = 461
        elif trouble == "verify":
            world.login_url = "https://www.xiaohongshu.com/website-login/captcha?redirectPath=x"
        elif trouble == "browser":
            world.capture = _boom
        elif trouble == "error_code":
            world.override[X.COMMENT_PAGE] = json.dumps({"code": -510001, "success": False, "msg": "笔记不存在"})
        else:
            world.no_comment_response = True

    world.after_post = after
    with pytest.raises(NeedsManualCheck) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code is None and str(e.value) == X.UNCONFIRMED_TEXT


def test_reply_readback_expands_thread_to_find_new_id():
    page = own_page(sub_comments=[sub("s9", "u9")], sub_comment_count="2", sub_comment_has_more=True)
    client, world, _, c1 = reply_setup(pages=[page])
    world.sub_pages["c1"] = [sub_page(sub("s8", "u8"), has_more=True), sub_page()]
    world.land_in_sub_page = True                          # 新回复只在第二次「展开」里
    client.reply("n1", c1, "谢谢", person_checked=True)     # 楼中楼没读全：人看过才发
    assert actions_of(world, "click_capture") == [X.SEND_BTN_JS, X.expand_btn_js("c1"), X.expand_btn_js("c1")]


def test_reply_readback_expand_stops_at_comment_pages():
    page = own_page(sub_comments=[sub("s9", "u9")], sub_comment_count="9", sub_comment_has_more=True)
    client, world, _, c1 = reply_setup(pages=[page], cfg={"sync": {"comment_pages": 2}})
    world.sub_pages["c1"] = [sub_page(sub(f"s{i}", "u8"), has_more=True) for i in range(5)]
    world.lands = False
    with pytest.raises(NeedsManualCheck) as e:
        client.reply("n1", c1, "谢谢", person_checked=True)
    assert str(e.value) == X.UNCONFIRMED_TEXT
    assert actions_of(world, "click_capture").count(X.expand_btn_js("c1")) == 2


def test_reply_platform_rejects_with_code():
    client, world, _, c1 = reply_setup()
    world.post_body = {"code": -9101, "success": False, "msg": "评论内容违规"}
    with pytest.raises(ChannelsError) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == -9101
    assert not isinstance(e.value, (RiskControl, NeedsManualCheck, AlreadyReplied, AuthExpired))
    assert "-9101" in str(e.value) and "评论内容违规" in str(e.value)
    assert world.opened.count(note_url_with_anchor("c1")) == 1


def test_reply_when_browser_busy_not_sent():
    client, world, pool, c1 = reply_setup()
    pool.busy = True
    with pytest.raises(BrowserBusyError) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == NOT_SENT and world.opened == []


def test_reply_anchor_not_first_scrolls_to_find():
    client, world, _, c1 = reply_setup(pages=[fx("comment-page"), own_page()])    # c1 在第 2 页
    client.reply("n1", c1, "谢谢")
    assert world.posted == ["谢谢"]
    assert len(actions_of(world, "eval")) == 2              # 发送前滚一次、回读时又滚一次


def test_reply_button_missing_not_sent():
    client, world, _, c1 = reply_setup()
    world.reply_buttons = False
    with pytest.raises(ChannelsError) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == NOT_SENT and world.typed == [] and actions_of(world, "click_capture") == []


def test_reply_input_never_appears_not_sent():
    client, world, _, c1 = reply_setup()
    world.input_appears = False
    with pytest.raises(ChannelsError) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == NOT_SENT and world.typed == [] and actions_of(world, "click_capture") == []


def test_reply_send_never_ready_not_sent():
    client, world, _, c1 = reply_setup()
    world.send_ready = False
    with pytest.raises(ChannelsError) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == NOT_SENT and world.typed == ["谢谢"]
    assert actions_of(world, "click_capture") == [] and world.posted == []


@pytest.mark.parametrize("shown", ["回复 用户9", "回复 ", ""])
def test_reply_target_nickname_mismatch_not_sent(shown):
    client, world, _, c1 = reply_setup()
    world.target_text = shown                               # 回复框上方显示的回复对象不是 c1 的评论人（用户2）
    with pytest.raises(ChannelsError) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == NOT_SENT and str(e.value) == X.WRONG_TARGET_TEXT
    assert X.SEND_BTN_JS not in actions_of(world, "click_capture") and world.posted == []


def test_reply_target_nickname_matches_with_extra_text():
    client, world, _, c1 = reply_setup()
    world.target_text = "回复 @用户2：评论内容3"              # 昵称前后还有别的字：包含就算对
    client.reply("n1", c1, "谢谢")
    assert world.posted == ["谢谢"]


@pytest.mark.parametrize("shown", ["谢谢谢谢", "草稿谢谢", "谢", ""])
def test_reply_input_text_mismatch_not_sent(shown):
    client, world, _, c1 = reply_setup()
    world.input_shown = shown                               # 回复框里显示的字和要发的不一致
    with pytest.raises(ChannelsError) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == NOT_SENT and str(e.value) == X.INPUT_MISMATCH_TEXT
    assert X.SEND_BTN_JS not in actions_of(world, "click_capture") and world.posted == []


def test_reply_input_text_nbsp_and_trailing_newline_still_match():
    client, world, _, c1 = reply_setup()
    world.input_shown = "第一行 第二行\n"                # 回复框把空格显示成 &nbsp;、末尾多一个换行
    client.reply("n1", c1, "第一行\n第二行")
    assert world.posted == ["第一行 第二行"]


def test_reply_without_commenter_nickname_not_sent():
    page = own_page()
    page["data"]["comments"][0]["user_info"]["nickname"] = ""
    client, world, _, c1 = reply_setup(pages=[page])
    c1["commentNickname"] = ""
    with pytest.raises(ChannelsError) as e:                 # 核对不了回复对象：不按发送
        client.reply("n1", c1, "谢谢")
    assert e.value.code == NOT_SENT and X.SEND_BTN_JS not in actions_of(world, "click_capture")


def test_reply_send_button_gone_not_sent():
    client, world, _, c1 = reply_setup()
    world.send_button = False                               # click_capture 找不到按钮：没点
    with pytest.raises(ChannelsError) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == NOT_SENT and not isinstance(e.value, NeedsManualCheck)
    assert world.posted == [] and world.opened.count(note_url_with_anchor("c1")) == 1


@pytest.mark.parametrize("where", ["capture", "click", "insert_text", "evaluate"])
def test_reply_browser_error_before_send_not_sent(where):
    client, world, _, c1 = reply_setup()
    setattr(world, where, _boom)
    with pytest.raises(ChannelsError) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == NOT_SENT and not isinstance(e.value, (NeedsManualCheck, BrowserBusyError))
    assert world.posted == []


def test_reply_browser_error_after_send_is_unconfirmed():
    client, world, _, c1 = reply_setup()
    real = world.click_capture

    def flaky(js, paths):
        if js == X.SEND_BTN_JS:
            raise CdpError("click_capture", "断线")
        return real(js, paths)

    world.click_capture = flaky
    with pytest.raises(NeedsManualCheck) as e:
        client.reply("n1", c1, "谢谢")
    assert str(e.value) == X.NO_RESPONSE_TEXT


def test_reply_browser_error_leaking_after_send_never_becomes_not_sent():
    client, world, pool, c1 = reply_setup()
    world.lands = False
    pool.close_error = True                                 # 点了发送之后，浏览器错误从 with 块漏出来
    with pytest.raises(NeedsManualCheck) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code is None and world.posted == ["谢谢"]
    client, world, pool, c1 = reply_setup()
    world.reply_buttons = False
    pool.close_error = True                                 # 还没点发送：照样是「没发出」
    with pytest.raises(ChannelsError) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == NOT_SENT and not isinstance(e.value, NeedsManualCheck)


@pytest.mark.parametrize("trouble", ["missing", "error_code"])
def test_reply_comment_page_trouble_not_sent(trouble):
    client, world, _, c1 = reply_setup()
    if trouble == "missing":
        world.no_comment_response = True
    else:
        world.override[X.COMMENT_PAGE] = json.dumps({"code": -510001, "success": False, "msg": "笔记不存在"})
    with pytest.raises(ChannelsError) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == NOT_SENT and not isinstance(e.value, NeedsManualCheck) and world.typed == []


def test_reply_login_page_before_send_is_auth_expired():
    client, world, _, c1 = reply_setup()
    world.login_url = "https://www.xiaohongshu.com/login"
    with pytest.raises(AuthExpired):                        # 还没点发送：没发出，引擎等重新扫码后再发
        client.reply("n1", c1, "谢谢")
    assert world.typed == [] and actions_of(world, "click") == []


def test_reply_risk_before_send_is_risk_control():
    client, world, _, c1 = reply_setup()
    world.status = 471
    with pytest.raises(RiskControl) as e:
        client.reply("n1", c1, "谢谢")
    assert e.value.code == 471 and world.typed == []


def test_reply_reads_note_manager_in_same_block_and_spaces_pages():
    client, world, pool, c1 = reply_setup(read_tokens=False)
    client.reply("n1", c1, "谢谢")
    assert world.opened == [X.NOTE_MANAGER, note_url_with_anchor("c1"), note_url_with_anchor("c1")]
    assert len(pool.keys) == 1 and client.sleeps == [5.5, X.READBACK_DELAY, 5.5]
    assert not [u for u in world.opened if "/notification" in u or "you/mentions" in u]


# ---------------------------------------------------------------- 楼中楼开关：读和回复

SWITCH_ON = {"sync": {"reply_sub_comments": True}}


def thread_page(*subs, count=None, has_more=False):
    """自己笔记 n1 的评论页：只有 c1，带着这些楼中楼（回复数默认就是带回的条数）。"""
    return own_page(sub_comments=list(subs), sub_comment_count=str(len(subs) if count is None else count),
                    sub_comment_has_more=has_more)


def switch_world(page):
    world = World()
    world.pages["n1"] = [page]
    return world


def by_id(comments):
    return {c["commentId"]: c for c in comments}


def sub_row(sid, *raw_subs):
    """同步时存下的楼中楼那一行（开关打开时 list_comments 给的那种）：c1 那串里的 sid。"""
    subs = [map_comment(s, "owner") for s in raw_subs]
    return next(r for r in X.thread_rows(comment_c1(), subs, True, "owner") if r["commentId"] == sid)


def test_switch_off_returns_only_root_comments():
    world = World()
    world.sub_pages["c3"] = [fx("sub-page")]                # 有「展开」可点，开关关着也不点
    client, _, _ = make_client(world, cfg={"sync": {"comment_pages": 1}})
    comments = client.list_comments("n1")
    assert [c["commentId"] for c in comments] == [f"c{i}" for i in range(2, 12)]
    assert all(c["rootCommentId"] == "" for c in comments)
    assert actions_of(world, "click_capture") == []


def test_switch_on_adds_sub_comment_rows_from_others():
    owner_reply = sub("s2", "owner", target="s1")
    no_target = sub("s3", "u5")
    del no_target["target_comment"]                         # 页面没给回的是谁：当成回根评论
    world = switch_world(thread_page(sub("s1", "u3"), owner_reply, no_target))
    client, _, _ = make_client(world, cfg=SWITCH_ON)
    rows = by_id(client.list_comments("n1"))
    assert list(rows) == ["c1", "s1", "s3"]                 # 号主自己写的 s2 不成行
    s1, s3 = rows["s1"], rows["s3"]
    assert (s1["rootCommentId"], s1["targetCommentId"]) == ("c1", "c1")
    assert s1["levelTwoComment"] == [map_comment(owner_reply, "owner")] and s1["replyCount"] == 1
    assert (s3["rootCommentId"], s3["targetCommentId"]) == ("c1", "c1")
    assert s3["levelTwoComment"] == [] and s3["replyCount"] == 0
    assert s1["isAuthor"] is False and s1["commentNickname"] == "昵称u3"
    c1 = rows["c1"]
    assert c1["rootCommentId"] == "" and [s["commentId"] for s in c1["levelTwoComment"]] == ["s1", "s2", "s3"]
    assert actions_of(world, "click_capture") == []         # 这串读全了：不点「展开」


def test_switch_on_expands_up_to_comment_pages():
    world = switch_world(thread_page(sub("s1", "u3"), count=9, has_more=True))
    world.sub_pages["c1"] = [sub_page(sub(f"s{i}", "u8"), has_more=True) for i in (2, 3, 4)]
    client, _, _ = make_client(world, cfg={"sync": {"comment_pages": 2, "reply_sub_comments": True}})
    comments = client.list_comments("n1")
    assert actions_of(world, "click_capture") == [X.expand_btn_js("c1")] * 2
    subs = [c for c in comments if c["rootCommentId"] == "c1"]
    assert [c["commentId"] for c in subs] == ["s1", "s2", "s3"]
    assert all(c["replyCount"] is None for c in subs)       # 没读全：回复数当不知道（转人工，自动不发）
    c1 = by_id(comments)["c1"]
    assert [s["commentId"] for s in c1["levelTwoComment"]] == ["s1", "s2", "s3"] and c1["replyCount"] == 9
    with pytest.raises(IncompleteReplies) as e:
        client.list_replies("c1", 9)
    assert [r["commentId"] for r in e.value.replies] == ["s1", "s2", "s3"]


def test_switch_on_merges_expanded_subs_and_marks_unexpandable_incomplete():
    world = World()
    world.sub_pages["c3"] = [fx("sub-page")]                # c3：点一次「展开」就读全（s5）；c4：点不到「展开」
    client, _, _ = make_client(world, cfg={"sync": {"comment_pages": 1, "reply_sub_comments": True}})
    rows = by_id(client.list_comments("n1"))
    assert [s["commentId"] for s in rows["c3"]["levelTwoComment"]] == ["s2", "s5"]
    assert (rows["s5"]["rootCommentId"], rows["s5"]["targetCommentId"]) == ("c3", "c3")
    assert rows["s2"]["replyCount"] == 0 and rows["s5"]["replyCount"] == 0
    assert [r["commentId"] for r in client.list_replies("c3", 2)] == ["s2", "s5"]
    assert rows["s3"]["replyCount"] is None and rows["s3"]["rootCommentId"] == "c4"   # 这串没读全，笔记照样读完
    with pytest.raises(IncompleteReplies):
        client.list_replies("c4", 2)
    assert rows["s1"]["replyCount"] == 0 and rows["s4"]["replyCount"] == 0           # 本来就读全的两串
    assert actions_of(world, "click_capture") == [X.expand_btn_js("c3"), X.expand_btn_js("c4")]


def test_switch_on_expand_risk_control_propagates():
    world = World()
    world.sub_pages["c3"] = [fx("sub-page")]
    world.override[X.SUB_PAGE] = json.dumps({"code": 300011, "success": False, "msg": "账号异常"})
    client, _, _ = make_client(world, cfg={"sync": {"comment_pages": 1, "reply_sub_comments": True}})
    with pytest.raises(RiskControl) as e:
        client.list_comments("n1")
    assert e.value.code == 300011


SUB_TROUBLE = [json.dumps({"code": -1, "success": False, "msg": "评论不存在"}), "<html>出错了</html>"]


@pytest.mark.parametrize("body", SUB_TROUBLE)
def test_switch_on_expand_error_leaves_only_that_thread_incomplete(body):
    world = World()
    world.sub_pages["c3"] = [fx("sub-page")]
    world.override[X.SUB_PAGE] = body                       # 例如根评论在读页和点「展开」之间被删了
    client, _, _ = make_client(world, cfg={"sync": {"comment_pages": 1, "reply_sub_comments": True}})
    rows = by_id(client.list_comments("n1"))                # 这一篇照样读完
    assert all(f"c{i}" in rows for i in range(2, 12))       # 一级评论都在，包括 c3
    assert rows["s2"]["rootCommentId"] == "c3" and rows["s2"]["replyCount"] is None
    assert "s5" not in rows and rows["s1"]["replyCount"] == 0
    with pytest.raises(IncompleteReplies):
        client.list_replies("c3", 2)
    assert actions_of(world, "click_capture") == [X.expand_btn_js("c3"), X.expand_btn_js("c4")]    # 别的串照样展开


def test_switch_on_expand_to_login_page_is_auth_expired():
    world = World()
    world.sub_pages["c3"] = [fx("sub-page")]
    world.expand_lands_on = "https://www.xiaohongshu.com/login"
    client, _, _ = make_client(world, cfg={"sync": {"comment_pages": 1, "reply_sub_comments": True}})
    with pytest.raises(AuthExpired):
        client.list_comments("n1")
    assert actions_of(world, "click_capture") == [X.expand_btn_js("c3")]      # 被带去登录页就不再点别的串


def test_switch_on_owner_reply_to_other_sub_does_not_mark_this_one():
    owner_reply = sub("s4", "owner", target="s3")           # 号主回的是 s3
    world = switch_world(thread_page(sub("s1", "u3"), sub("s3", "u5"), owner_reply))
    client, _, _ = make_client(world, cfg=SWITCH_ON)
    rows = by_id(client.list_comments("n1"))
    assert rows["s1"]["levelTwoComment"] == [] and rows["s1"]["replyCount"] == 0     # s1 不算「已经回复过」
    assert rows["s3"]["levelTwoComment"] == [map_comment(owner_reply, "owner")]
    assert "s4" not in rows


def test_reply_to_sub_comment_clicks_its_reply_button():
    client, world, pool, _ = reply_setup(pages=[thread_page(sub("s1", "u3"))])     # 开关关着也照回（库里已有的行）
    client.reply("n1", sub_row("s1", sub("s1", "u3")), "谢谢")
    assert world.opened == [note_url_with_anchor("c1")] * 2                          # 锚点是根评论 c1
    assert actions_of(world, "click") == [X.reply_btn_js("s1"), X.INPUT_JS]
    assert X.present_js(X.comment_el_js("s1")) in actions_of(world, "evaluate")
    # 回复对象核对用的是 s1 的评论人（昵称u3），回读在 c1 那串楼中楼里看到了新回复
    assert world.posted == ["谢谢"] and len(pool.keys) == 1


@pytest.mark.parametrize("checked", [False, True])          # 人看过也不发：号主回过是读到的
def test_reply_to_sub_comment_owner_replied_not_sent(checked):
    client, world, _, _ = reply_setup(pages=[thread_page(sub("s1", "u3"), sub("s2", "owner", target="s1"))])
    with pytest.raises(AlreadyReplied) as e:
        client.reply("n1", sub_row("s1", sub("s1", "u3")), "谢谢", person_checked=checked)
    assert not isinstance(e.value, RepliesUnreadable)
    assert e.value.code == NOT_SENT and str(e.value) == X.OWNER_REPLIED_TEXT
    assert world.typed == [] and actions_of(world, "click") == []


def test_reply_to_sub_comment_readback_missing_is_unconfirmed():
    client, world, _, _ = reply_setup(pages=[thread_page(sub("s1", "u3"))])
    world.lands = False                                     # 发表说成功，但 c1 那串楼中楼里看不到
    with pytest.raises(NeedsManualCheck) as e:
        client.reply("n1", sub_row("s1", sub("s1", "u3")), "谢谢")
    assert e.value.code is None and str(e.value) == X.UNCONFIRMED_TEXT
    assert world.opened == [note_url_with_anchor("c1")] * 2 and world.posted == ["谢谢"]


def test_reply_to_sub_comment_owner_reply_elsewhere_does_not_count():
    page = thread_page(sub("s1", "u3"), sub("s3", "u5"), sub("s4", "owner", target="s3"),
                       sub("s6", "owner", target="c1"))     # 号主回的是 s3 和根评论，不是 s1
    client, world, _, _ = reply_setup(pages=[page])
    client.reply("n1", sub_row("s1", sub("s1", "u3")), "谢谢")
    assert world.posted == ["谢谢"]


def test_reply_to_sub_comment_reads_whole_thread_before_deciding():
    page = thread_page(sub("s1", "u3"), count=3, has_more=True)
    client, world, _, _ = reply_setup(pages=[page])
    # 号主回 s1 的那条在第二次「展开」里：看到 s1 不能就停
    world.sub_pages["c1"] = [sub_page(sub("s5", "u5"), has_more=True), sub_page(sub("s9", "owner", target="s1"))]
    with pytest.raises(AlreadyReplied) as e:
        client.reply("n1", sub_row("s1", sub("s1", "u3")), "谢谢", person_checked=True)
    assert e.value.code == NOT_SENT and str(e.value) == X.OWNER_REPLIED_TEXT
    assert actions_of(world, "click_capture") == [X.expand_btn_js("c1")] * 2
    assert world.typed == [] and actions_of(world, "click") == []


def test_reply_to_sub_comment_found_after_expanding():
    page = thread_page(sub("s1", "u3"), count=2, has_more=True)
    client, world, _, _ = reply_setup(pages=[page])
    world.sub_pages["c1"] = [sub_page(sub("s5", "u5"))]      # s5 只在「展开」后的 sub/page 里
    client.reply("n1", sub_row("s5", sub("s5", "u5")), "谢谢")
    assert world.posted == ["谢谢"]
    assert actions_of(world, "click") == [X.reply_btn_js("s5"), X.INPUT_JS]
    assert actions_of(world, "click_capture") == [X.expand_btn_js("c1"), X.SEND_BTN_JS]


@pytest.mark.parametrize("trouble", ["not_in_thread", "not_drawn"])
def test_reply_to_sub_comment_not_found_not_sent(trouble):
    client, world, _, _ = reply_setup(pages=[thread_page(sub("s1", "u3"))])
    if trouble == "not_in_thread":
        row = sub_row("s7", sub("s7", "u7"))                # 这串里没有 s7（删了）
    else:
        world.hidden = {"s1"}                               # 数据里有，页面上没画出来
        row = sub_row("s1", sub("s1", "u3"))
    with pytest.raises(ChannelsError) as e:
        client.reply("n1", row, "谢谢")
    assert e.value.code == NOT_SENT and str(e.value) == X.NOT_FOUND_TEXT
    assert not isinstance(e.value, (AlreadyReplied, NeedsManualCheck))
    assert actions_of(world, "click") == [] and world.typed == []


@pytest.mark.parametrize("checked", [False, True])
def test_reply_to_sub_comment_incomplete_thread_needs_person(checked):
    client, world, _, _ = reply_setup(pages=[thread_page(sub("s1", "u3"), count=9, has_more=True)],
                                      cfg={"sync": {"comment_pages": 2}})
    world.sub_pages["c1"] = [sub_page(sub(f"s{i}", "u8"), has_more=True) for i in (5, 6, 7)]
    row = sub_row("s1", sub("s1", "u3"))
    if checked:
        client.reply("n1", row, "谢谢", person_checked=True)       # 人到小红书里看过：照发
        assert world.posted == ["谢谢"]
        return
    with pytest.raises(RepliesUnreadable) as e:                     # 点满 comment_pages 次还有更多，又没看到号主回它
        client.reply("n1", row, "谢谢")
    assert e.value.code == NOT_SENT and "小红书" in str(e.value)
    assert actions_of(world, "click_capture") == [X.expand_btn_js("c1")] * 2
    assert world.typed == []


@pytest.mark.parametrize("trouble", ["http_461", "code_300011", "login"])
def test_reply_to_sub_comment_expand_risk_or_login_is_raised_as_is(trouble):
    client, world, _, _ = reply_setup(pages=[thread_page(sub("s1", "u3"), count=2, has_more=True)])
    world.sub_pages["c1"] = [sub_page(sub("s5", "u5"))]
    if trouble == "http_461":
        world.path_status[X.SUB_PAGE] = 461
    elif trouble == "code_300011":
        world.override[X.SUB_PAGE] = json.dumps({"code": 300011, "success": False, "msg": "账号异常"})
    else:
        world.expand_lands_on = "https://www.xiaohongshu.com/login"
    kind = AuthExpired if trouble == "login" else RiskControl
    with pytest.raises(kind) as e:                          # 人看过也一样：不能吞成「没发出」的一般错误
        client.reply("n1", sub_row("s1", sub("s1", "u3")), "谢谢", person_checked=True)
    assert e.value.code != NOT_SENT
    if kind is RiskControl:
        assert e.value.code == (461 if trouble == "http_461" else 300011)
    assert world.typed == [] and world.posted == []


@pytest.mark.parametrize("checked", [False, True])
def test_reply_to_sub_comment_expand_error_code_is_unreadable(checked):
    client, world, _, _ = reply_setup(pages=[thread_page(sub("s1", "u3"), count=2, has_more=True)])
    world.sub_pages["c1"] = [sub_page(sub("s5", "u5"))]
    world.override[X.SUB_PAGE] = SUB_TROUBLE[0]
    row = sub_row("s1", sub("s1", "u3"))
    if checked:
        # 人到小红书里看过：和点满次数还没读全一样照发；发了就回读核对（这里在 c1 自带的楼中楼里看到了新回复）
        client.reply("n1", row, "谢谢", person_checked=True)
        assert world.posted == ["谢谢"] and world.opened == [note_url_with_anchor("c1")] * 2
        return
    with pytest.raises(RepliesUnreadable) as e:             # 这串没读全：没发出
        client.reply("n1", row, "谢谢")
    assert e.value.code == NOT_SENT and world.typed == [] and world.posted == []


@pytest.mark.parametrize("body", SUB_TROUBLE)
def test_reply_to_sub_comment_readback_expand_error_is_unconfirmed(body):
    client, world, _, _ = reply_setup(pages=[thread_page(sub("s1", "u3"), count=2, has_more=True)])
    world.sub_pages["c1"] = [sub_page(sub("s5", "u5"))]
    world.land_in_sub_page = True                           # 新回复只在「展开」后的 sub/page 里
    world.after_post = lambda: world.override.__setitem__(X.SUB_PAGE, body)      # 回读时「展开」出错
    with pytest.raises(NeedsManualCheck) as e:
        client.reply("n1", sub_row("s1", sub("s1", "u3")), "谢谢")
    assert e.value.code is None and str(e.value) == X.UNCONFIRMED_TEXT and world.posted == ["谢谢"]


def test_reply_to_sub_comment_nickname_falls_back_to_saved():
    page = thread_page(sub("s1", "u3"))
    page["data"]["comments"][0]["sub_comments"][0]["user_info"]["nickname"] = ""
    client, world, _, _ = reply_setup(pages=[page])
    world.target_text = "回复 昵称u3"
    client.reply("n1", sub_row("s1", sub("s1", "u3")), "谢谢")   # 页面数据里没昵称：用同步时存下的
    assert world.posted == ["谢谢"]


# ---------------------------------------------------------------- 选择器（真浏览器，本机样本页）

class _NoteDom(http.server.BaseHTTPRequestHandler):
    """只给 /note 这一个网址：DOM 样本页。别的（样本里的图标精灵等）一律 404。"""

    def do_GET(self):  # noqa: N802
        if self.path != "/note":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = (FIX / "xiaohongshu-note-dom.html").read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


SWAP_REPLY = ("document.querySelector('.engage-bar')"
              ".replaceWith(document.getElementById('after-reply-click').content.cloneNode(true)); true")
SWAP_EXPAND = ("document.querySelector('section[data-sample=public] .list-container')"
               ".replaceWith(document.getElementById('after-expand').content.cloneNode(true)); true")
UNGRAY = ("(() => { const b = document.querySelector('.engage-bar.active button.btn.submit');"
          " b.classList.remove('gray'); b.disabled = false; return true; })()")


@real_browser
def test_selectors_match_saved_note_dom(tmp_path):
    from sph_reply.browser import BrowserPool
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _NoteDom)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    pool = BrowserPool({"browser": {"chrome_path": str(LOCAL_CHROMIUM), "call_timeout": 30}}, tmp_path)
    pool.start()
    try:
        with pool.page("acct-xhs-dom", pool.profile_root / "acct-xhs-dom") as page:
            page.goto(f"http://127.0.0.1:{srv.server_port}/note", wait_seconds=10)

            def found(js):
                return page.evaluate(X.present_js(js))

            def owner_of(js):            # 找到的元素属于哪条评论
                return page.evaluate(f"(() => {{ const e = {js}; return e ? e.closest('.comment-item').id : null; }})()")

            assert found(X.comment_el_js("c1")) and found(X.comment_el_js("c2")) and found(X.comment_el_js("s1"))
            assert not found(X.comment_el_js("nope"))
            # 「回复」是这条评论自己的（c2 下面有楼中楼 s1，s1 也有「回复」）
            assert owner_of(X.reply_btn_js("c1")) == "comment-c1"
            assert owner_of(X.reply_btn_js("c2")) == "comment-c2"
            assert owner_of(X.reply_btn_js("s1")) == "comment-s1"
            # 「展开」：c3、c4 有；c2（楼中楼读全了）、c1 没有
            assert "展开" in page.evaluate(f"({X.expand_btn_js('c3')}).innerText")
            assert found(X.expand_btn_js("c4"))
            assert not found(X.expand_btn_js("c2")) and not found(X.expand_btn_js("c1"))
            # 还没点「回复」：底部是给笔记写评论的框，INPUT_JS、SEND_BTN_JS 都不认它（不会把回复发成笔记评论）
            assert not found(X.INPUT_JS) and not found(X.SEND_BTN_JS)
            assert page.evaluate(X.SEND_READY_JS) is False
            assert page.evaluate(X.REPLY_TARGET_JS) is None and page.evaluate(X.INPUT_TEXT_JS) is None
            # 换成在 c1 上点了「回复」之后的输入区
            page.evaluate(SWAP_REPLY)
            assert found(X.INPUT_JS) and found(X.SEND_BTN_JS)
            assert page.evaluate(X.SEND_READY_JS) is False      # 没字：「发送」是灰的
            target = page.evaluate(X.REPLY_TARGET_JS)           # 「回复 @某人」那块的字（样本里已去敏）
            assert isinstance(target, str) and target.strip()
            assert page.evaluate(X.INPUT_TEXT_JS) == ""
            assert page.click(X.INPUT_JS) is True
            page.insert_text("好的\U0001F60A 谢谢")
            assert page.evaluate(X.INPUT_TEXT_JS) == "好的\U0001F60A 谢谢"
            page.evaluate(UNGRAY)
            assert page.evaluate(X.SEND_READY_JS) is True
            # 点了一次「展开」之后：c3 读全了（多了 s5、没有「展开」了），c4 还有
            page.evaluate(SWAP_EXPAND)
            assert found(X.comment_el_js("s5")) and owner_of(X.reply_btn_js("s5")) == "comment-s5"
            assert not found(X.expand_btn_js("c3")) and found(X.expand_btn_js("c4"))
            # 展开后的那串：楼中楼的「回复」是它自己的，根评论 c3 的「回复」仍是 c3 自己的（不会找到下面 s2、s5 的）
            assert owner_of(X.reply_btn_js("s2")) == "comment-s2"
            assert owner_of(X.reply_btn_js("c3")) == "comment-c3"
            # 看不见的（宽或高是 0）不算
            page.evaluate("document.querySelector('#comment-c1 .reply.icon-container').style.display = 'none'; true")
            assert found(X.comment_el_js("c1")) and not found(X.reply_btn_js("c1"))
            page.evaluate("document.getElementById('comment-c1').style.display = 'none'; true")
            assert not found(X.comment_el_js("c1"))
            assert page.evaluate(X.SCROLL_COMMENTS_JS) is True
    finally:
        pool.stop()
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------- 跟 service 走一遍（真 Storage.sqlite() + 假浏览器）

SVC_NOW = 1794967373 + 3600                         # 样本评论发出后一小时


def svc_cfg(**sync):
    """回复方式 review、没有发送间隔；sync 里再按需改（如 reply_sub_comments）。"""
    c = load_config()
    c["reply"].update(mode="review", fallback_templates=["谢谢"])
    c["limits"].update(min_delay_sec=0, max_delay_sec=0)
    c["sync"].update(sync)
    return c


def svc_store():
    storage = Storage.sqlite()
    aid = storage.upsert_account("xiaohongshu", "owner", "我的号", "", SVC_NOW)[0]
    return storage.view(aid)


def explored(world):
    """这个世界里打开过的笔记页（只看是哪几篇）。"""
    return [urlsplit(u).path.rsplit("/", 1)[1] for u in world.opened if urlsplit(u).path.startswith("/explore/")]


def svc_setup(page, cfg=None):
    """自己笔记 n1 只有一页（c1），带着 page 里的楼中楼；客户端按 cfg 设置。"""
    world = switch_world(page)
    client, _, pool = make_client(world, cfg=cfg if cfg is not None else svc_cfg())
    return client, world, pool, svc_store()


def test_service_sync_reads_only_changed_notes():
    world = world_with_two_notes()
    world.pages["n1"] = [own_page()]
    world.pages["n2"] = [clone_page(own_page(), "x", has_more=False)]
    client, _, _ = make_client(world, cfg=svc_cfg())
    store, c = svc_store(), svc_cfg()
    first = service.sync(client, store, c, now=SVC_NOW, force=True)
    assert first["posts"] == 2 and first["fetched"] == 2 and first["failed"] == [] and first["bad"] == 0
    assert explored(world) == ["n1", "n2"]
    world.opened.clear()
    world.notes["data"]["notes"][1]["comments_count"] = 2           # n1 评论数不变，n2 变了
    second = service.sync(client, store, c, now=SVC_NOW)
    assert second["fetched"] == 1 and explored(world) == ["n2"]
    row = store.get("c1")
    assert row["export_id"] == "n1" and row["status"] == "pending" and row["reason"] == ""
    assert json.loads(row["raw_json"])["replyCount"] == 0
    assert store.get("xc1")["export_id"] == "n2"


def test_service_sync_flags_comment_with_unread_thread():
    page = thread_page(sub("s1", "u3"), count=3, has_more=True)      # 回复数 3，只带回 1 条，还有更多
    client, world, _, store = svc_setup(page)
    service.sync(client, store, svc_cfg(), now=SVC_NOW, force=True)
    row = store.get("c1")
    assert row["status"] == "flagged" and row["reason"].startswith("这条已经有回复")
    assert actions_of(world, "click_capture") == []                 # 开关关着：不点「展开」


def test_service_sync_complete_thread_from_others_is_drafted():
    page = thread_page(sub("s1", "u3"), sub("s2", "u4"))             # 楼中楼都是别人写的，读全了
    client, world, _, store = svc_setup(page)
    r = service.sync(client, store, svc_cfg(), now=SVC_NOW, force=True)
    row = store.get("c1")
    assert r["bad"] == 0 and row["status"] == "pending", dict(row)
    assert not row["reason"].startswith("这条已经有回复")
    raw = json.loads(row["raw_json"])
    assert raw["replyCount"] == 2 and raw["repliesRead"] is True
    service.draft(store, svc_cfg(), None, now=SVC_NOW)               # 照常拟稿
    assert store.get("c1")["status"] == "drafted"


def test_service_sync_owner_replied_complete_thread_is_marked_replied():
    page = thread_page(sub("s1", "u3"), sub("s2", "owner"))          # 号主回过根评论，读全了
    client, _, _, store = svc_setup(page)
    service.sync(client, store, svc_cfg(), now=SVC_NOW, force=True)
    row = store.get("c1")
    assert (row["status"], row["reason"]) == ("skipped", "已经回复过")
    assert service.draft(store, svc_cfg(), None, now=SVC_NOW)["drafted"] == 0


def claim_c1(store, text="谢谢喜欢"):
    """像引擎那样认领 c1：写好稿、置为「发送中」。"""
    store.set_status("c1", "sending", draft=text, send_after=None)
    return store.get("c1")


def test_service_send_success_marks_sent():
    client, world, _, store = svc_setup(own_page())
    service.sync(client, store, svc_cfg(), now=SVC_NOW, force=True)
    service.send_claimed(client, store, claim_c1(store), SVC_NOW)
    row = store.get("c1")
    assert row["status"] == "sent" and row["draft"] == "谢谢喜欢"
    assert world.posted == ["谢谢喜欢"]


def test_service_send_unconfirmed_needs_person():
    client, world, _, store = svc_setup(own_page())
    service.sync(client, store, svc_cfg(), now=SVC_NOW, force=True)
    world.lands = False                                             # 发了，回读时没看到
    row = claim_c1(store)
    with pytest.raises(ChannelsError) as e:
        service.send_claimed(client, store, row, SVC_NOW)
    service.mark_failed(store, row, e.value, SVC_NOW)
    after = store.get("c1")
    assert after["status"] == "failed" and after["reason"].startswith("结果未确认")
    assert service.needs_confirm(after) and world.posted == ["谢谢喜欢"]


def test_service_sync_with_switch_on_stores_sub_rows():
    page = thread_page(sub("s1", "u3"))
    client, _, _, store = svc_setup(page, cfg=svc_cfg(reply_sub_comments=True))
    service.sync(client, store, svc_cfg(reply_sub_comments=True), now=SVC_NOW, force=True)
    row = store.get("s1")
    assert row is not None and row["export_id"] == "n1"
    raw = json.loads(row["raw_json"])
    assert raw["rootCommentId"] == "c1" and raw["targetCommentId"] == "c1"
    assert row["status"] == "pending" and not row["reason"].startswith("这条已经有回复")   # 读全了、没有号主


def test_complete_threads_carry_replies_read_and_incomplete_do_not():
    full = thread_page(sub("s1", "u3"))
    client, _, _, _ = svc_setup(full, cfg=SWITCH_ON)
    rows = by_id(client.list_comments("n1"))
    assert rows["c1"]["repliesRead"] is True and rows["s1"]["repliesRead"] is True
    cut = thread_page(sub("s1", "u3"), count=3, has_more=True)      # 读不全：开关打开但没有「展开」可点
    client, _, _, _ = svc_setup(cut, cfg=SWITCH_ON)
    rows = by_id(client.list_comments("n1"))
    assert "repliesRead" not in rows["c1"] and "repliesRead" not in rows["s1"]
    client, _, _, _ = svc_setup(cut)                                # 开关关着：只有根评论，读不全一样不带
    assert "repliesRead" not in client.list_comments("n1")[0]


def test_map_comment_keeps_the_ip_location_of_the_commenter():
    """小红书评论自带 IP 属地（ip_location，到省份）；楼中楼也有。没给就是空字符串。"""
    c = map_comment({"id": "c1", "content": "好看", "ip_location": "广东",
                     "sub_comments": [{"id": "s1", "ip_location": " 上海 "}, {"id": "s2"}]})
    assert c["ipLocation"] == "广东"
    assert [s["ipLocation"] for s in c["levelTwoComment"]] == ["上海", ""]
    assert map_comment({"id": "c2", "ip_location": None})["ipLocation"] == ""
