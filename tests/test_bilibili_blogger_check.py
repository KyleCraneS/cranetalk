"""B站评论博主的未登录核对（check_public）：假浏览器，不联网。核对只读，永不抛错。"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from sph_reply.browser.pool import BrowserBusy
from sph_reply.platforms.bilibili import BilibiliClient
from sph_reply.platforms.bilibili_blogger import CAPTCHA_JS, CHECK_KEY, BilibiliBloggerClient

AID, BVID, RPID = "170001", "BV1check", "9001"


def body(rpids, code=0):
    """评论详情接口（按 rpid 直接查）的响应：rpids 里有 RPID 就是查得到（root 是这条），没有就是 B站说这条不存在（12022）；
    code 不是 0 时原样回那个错误码。"""
    if code != 0:
        return json.dumps({"code": code, "message": "错误"})
    if RPID in [str(r) for r in rpids]:
        return json.dumps({"code": 0, "message": "0", "data": {"root": {"rpid": int(RPID), "rpid_str": RPID}}})
    return json.dumps({"code": 12022, "message": "评论已删除"})


class World:
    def __init__(self):
        self.location = "about:blank"
        self.fetches, self.gotos, self.evals, self.posts = [], [], [], []
        self.reply = {"status": 200, "text": body([RPID])}
        self.pages = {}                                  # 第 N 页（N>=2）的响应
        self.captcha = {"url_hit": False, "el_hit": False, "text_hit": False}
        self.pool_calls = []
        self.busy = False


class FakePage:
    def __init__(self, world):
        self.world = world

    def url(self):
        return self.world.location

    def goto(self, url, wait_seconds=6):
        self.world.gotos.append(url)
        self.world.location = url

    def evaluate(self, expr, await_promise=False):
        self.world.evals.append(expr)
        if expr != CAPTCHA_JS:
            self.world.posts.append(expr)               # 核对只许看极验，别的 JS（含发评论）都算违规
            raise AssertionError("核对不准执行别的 JS")
        return dict(self.world.captcha)

    def fetch(self, url, method="GET", body=None, headers=None):
        if method != "GET" or body is not None:
            self.world.posts.append((method, url))
        parts = urlsplit(url)
        self.world.fetches.append((parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}))
        pn = parse_qs(parts.query).get("pn", ["1"])[0]
        r = self.world.pages.get(pn, self.world.reply) if pn != "1" else self.world.reply
        if isinstance(r, Exception):
            raise r
        return r


class FakePool:
    profile_root = Path("C:/nonexistent-profiles")

    def __init__(self, world):
        self.world = world

    @contextmanager
    def page(self, key, profile, cookies=None):
        self.world.pool_calls.append((key, Path(profile).name, cookies))
        if self.world.busy:
            raise BrowserBusy("忙")
        yield FakePage(self.world)

    def close(self, key):
        pass


def make():
    world = World()
    inner = BilibiliClient(FakePool(world), sleep=lambda s: None)
    inner.import_session({"cookies": [{"name": "SESSDATA", "value": "s", "domain": ".bilibili.com", "path": "/"}],
                          "profile": "acct-bilibili-test", "uid": "77", "nickname": "我的号"})
    return world, BilibiliBloggerClient(inner, sleep=lambda s: None)


def test_check_public_uses_separate_cookieless_profile():
    world, client = make()
    client.check_public(AID, BVID, RPID)
    assert world.pool_calls == [(CHECK_KEY, "bilibili-check", None)]
    assert CHECK_KEY == "bilibili-check"
    assert world.gotos == [f"https://www.bilibili.com/video/{BVID}"]


def test_check_public_falls_back_to_av_url_without_bvid():
    world, client = make()
    client.check_public(AID, "", RPID)
    assert world.gotos == [f"https://www.bilibili.com/video/av{AID}"]


def test_check_public_finds_rpid_true():
    world, client = make()
    assert client.check_public(AID, BVID, RPID) is True
    path, query = world.fetches[0]
    assert path == "/x/v2/reply/detail"                      # 没登录时列表只给前几条，按编号直接查这一条才准
    assert (query["type"], query["oid"], query["root"]) == ("1", AID, RPID)


def test_check_public_missing_rpid_false():
    world, client = make()
    world.reply = {"status": 200, "text": body(["1", "2"])}
    assert client.check_public(AID, BVID, RPID) is False


@pytest.mark.parametrize("reply", [
    {"status": 200, "text": body([], code=-352)},
    {"status": 412, "text": "<html>"},
    {"status": 200, "text": "不是 JSON"},
    {"status": 200, "text": body([], code=12002)},
    RuntimeError("页面崩了"),
])
def test_check_public_risk_code_returns_none(reply):
    world, client = make()
    world.reply = reply
    assert client.check_public(AID, BVID, RPID) is None


@pytest.mark.parametrize("hit", ["url_hit", "el_hit"])
def test_check_public_captcha_returns_none_and_never_raises(hit):
    world, client = make()
    world.captcha[hit] = True
    assert client.check_public(AID, BVID, RPID) is None
    assert world.fetches == []                               # 有极验就不再读


def test_check_public_browser_busy_returns_none():
    world, client = make()
    world.busy = True
    assert client.check_public(AID, BVID, RPID) is None


def test_check_public_without_pool_returns_none():
    _, client = make()
    client.inner.pool = None
    assert client.check_public(AID, BVID, RPID) is None


def test_check_public_does_not_reopen_page_already_on_the_video():
    world, client = make()
    client.check_public(AID, BVID, RPID)
    client.check_public(AID, BVID, RPID)
    assert len(world.gotos) == 1 and len(world.fetches) == 2


def test_check_public_never_sends_anything():
    world, client = make()
    client.check_public(AID, BVID, RPID)
    world.reply = {"status": 200, "text": body([])}
    client.check_public(AID, BVID, RPID)
    assert world.posts == []
    assert all(e == CAPTCHA_JS for e in world.evals)
    assert all("reply/add" not in p for p, _ in world.fetches)


def test_check_public_other_comment_in_root_gives_false():
    world, client = make()
    world.reply = {"status": 200, "text": json.dumps({"code": 0, "data": {"root": {"rpid": 777, "rpid_str": "777"}}})}
    assert client.check_public(AID, BVID, RPID) is False


def test_check_public_empty_root_gives_none():
    world, client = make()
    world.reply = {"status": 200, "text": json.dumps({"code": 0, "data": {}})}
    assert client.check_public(AID, BVID, RPID) is None


def test_check_public_reads_exactly_one_detail_request():
    world, client = make()
    client.check_public(AID, BVID, RPID)
    assert len(world.fetches) == 1


def test_check_public_text_only_captcha_hit_is_ignored():
    world, client = make()
    world.captcha["text_hit"] = True
    assert client.check_public(AID, BVID, RPID) is True
