"""B站评论博主发一级评论（send_comment）：假浏览器，不联网，sleep 不真等。"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from sph_reply.browser.cdp import BrowserError
from sph_reply.browser.pool import BrowserBusy
from sph_reply.client import (AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, NeedsManualCheck,
                              RiskControl)
from sph_reply.platforms.bilibili import BilibiliClient
from sph_reply.platforms.bilibili_blogger import (CAPTCHA_JS, CHECK_KEY, HIDDEN_TEXT, SEEN_TEXT, UNCHECKED_TEXT,
                                                  BilibiliBloggerClient)
from sph_reply.platforms.douyin import NOT_SENT
from sph_reply.platforms.human_check import CaptchaError

AID, BVID, UID = "170001", "BV1send", "77"
STATE = {"cookies": [{"name": "SESSDATA", "value": "s", "domain": ".bilibili.com", "path": "/"}],
         "profile": "acct-bilibili-test", "uid": UID, "nickname": "我的号"}
NEW_RPID = "9001"


def ok(data):
    return {"status": 200, "text": json.dumps({"code": 0, "message": "0", "data": data})}


def replies(*mids):
    return ok({"replies": [{"rpid": 100 + i, "rpid_str": str(100 + i), "mid": m, "content": {"message": "x"},
                            "member": {}} for i, m in enumerate(mids)]})


class World:
    def __init__(self):
        self.location = "about:blank"
        self.nav = ok({"isLogin": True, "mid": int(UID), "uname": "我的号"})
        self.list = replies(5, 6)                                # 评论区最新一页
        self.pages = {}                                          # 第 N 页（N>=2）的评论列表响应
        self.add = ok({"rpid": int(NEW_RPID), "rpid_str": NEW_RPID})
        self.eval_error = None
        self.captcha = {"url_hit": False, "el_hit": False, "text_hit": False}
        self.public = []                                         # 每次未登录核对依次返回的 fetch 响应
        self.fetches, self.gotos, self.sent, self.log = [], [], [], []
        self.pool_calls = []
        self.busy = set()                                        # 忙的池 key


class FakePage:
    def __init__(self, world, key):
        self.world, self.key = world, key

    def url(self):
        return self.world.location

    def goto(self, url, wait_seconds=6):
        self.world.gotos.append((self.key, url))
        self.world.location = url

    def cookies(self):
        return []

    def evaluate(self, expr, await_promise=False):
        w = self.world
        if expr == CAPTCHA_JS:
            return dict(w.captcha)
        w.log.append("add")
        if w.eval_error is not None:
            raise w.eval_error
        w.sent.append(json.loads(expr.split("/*ARGS*/", 1)[1].split("/*END*/", 1)[0]))
        return w.add

    def fetch(self, url, method="GET", body=None, headers=None):
        w = self.world
        parts = urlsplit(url)
        w.fetches.append((self.key, parts.path))
        if self.key == CHECK_KEY:
            w.log.append("public")
            r = w.public.pop(0) if w.public else {"status": 200, "text": "没有预设"}
            if isinstance(r, Exception):
                raise r
            return r
        w.log.append("fetch" + parts.path)
        if parts.path == "/x/web-interface/nav":
            return w.nav
        pn = parse_qs(parts.query).get("pn", ["1"])[0]
        return w.pages.get(pn, w.list) if pn != "1" else w.list


class FakePool:
    profile_root = Path("C:/nonexistent-profiles")

    def __init__(self, world):
        self.world = world

    @contextmanager
    def page(self, key, profile, cookies=None):
        self.world.pool_calls.append((key, Path(profile).name, cookies))
        if key in self.world.busy:
            raise BrowserBusy("忙")
        yield FakePage(self.world, CHECK_KEY if key == CHECK_KEY else "main")

    def close(self, key):
        pass


class Rig:
    def __init__(self, tuning=None):
        self.world = World()
        self.sleeps = []
        inner = BilibiliClient(FakePool(self.world), sleep=lambda s: None, clock=lambda: 0.0, rand=lambda a, b: float(a))
        inner.import_session(dict(STATE))
        self.tuning_value = tuning if tuning is not None else {}
        self.client = BilibiliBloggerClient(inner, tuning=lambda: self.tuning_value, sleep=self.sleeps.append,
                                            clock=lambda: 0.0, rand=lambda a, b: float(a))

    def public(self, *rows):
        """未登录核对依次的结果（按评论编号直接查）：参数里有 NEW_RPID 就是查得到，空列表就是 B站说这条不存在（12022）。"""
        self.world.public = [ok({"root": {"rpid": int(NEW_RPID), "rpid_str": NEW_RPID}})
                             if NEW_RPID in [str(r) for r in rpids]
                             else {"status": 200, "text": json.dumps({"code": 12022, "message": "评论已删除"})}
                             for rpids in rows]


def public_calls(rig):
    return rig.world.log.count("public")


# ---------------------------------------------------------------- 发之前

@pytest.mark.parametrize("text", ["", "   ", "\n\u3000", "字" * 1001])
def test_send_cleans_text_and_rejects_empty_or_too_long_before_opening_page(text):
    rig = Rig()
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment(AID, text, BVID)
    assert e.value.code == NOT_SENT
    assert rig.world.pool_calls == [] and rig.world.gotos == []


def test_send_cleans_newlines_before_posting():
    rig = Rig()
    rig.public([NEW_RPID])
    rig.client.send_comment(AID, "  第一行\n第二行\u3000末尾 ", BVID)
    assert rig.world.sent[0]["message"] == "第一行 第二行 末尾"


def test_send_checks_mine_before_posting():
    rig = Rig()
    rig.world.list = replies(5, int(UID))
    with pytest.raises(AlreadyReplied):
        rig.client.send_comment(AID, "你好", BVID)
    assert rig.world.sent == [] and "add" not in rig.world.log


def test_send_finds_my_comment_on_page_two_and_never_posts():
    rig = Rig()
    rig.world.list = replies(*range(1000, 1020))                 # 第 1 页满 20 条，没有自己的
    rig.world.pages = {"2": replies(5, int(UID))}
    with pytest.raises(AlreadyReplied):
        rig.client.send_comment(AID, "你好", BVID)
    assert rig.world.sent == [] and "add" not in rig.world.log


def test_already_mine_stops_at_short_page_and_at_comment_pages():
    rig = Rig()
    rig.public([NEW_RPID])
    rig.client.send_comment(AID, "你好", BVID)                   # 第 1 页是短页：只读 1 页
    assert rig.world.log.count("fetch/x/v2/reply") == 1
    rig = Rig()
    rig.world.list = replies(*range(1000, 1020))
    rig.world.pages = {"2": replies(*range(2000, 2020)), "3": replies(*range(3000, 3020)), "4": replies(int(UID))}
    rig.public([NEW_RPID])
    rig.client.send_comment(AID, "你好", BVID)                   # 默认最多 3 页，第 4 页不读
    assert rig.world.log.count("fetch/x/v2/reply") == 3


def test_send_reads_identity_then_comments_before_posting():
    rig = Rig()
    rig.public([NEW_RPID])
    rig.client.send_comment(AID, "你好", BVID)
    assert rig.world.log[:3] == ["fetch/x/web-interface/nav", "fetch/x/v2/reply", "add"]
    mine = [u for k, u in rig.world.gotos if k == "main"]
    assert mine[-1] == f"https://www.bilibili.com/video/{BVID}"       # 先由 _browser 带到会员中心，再去视频页


def test_send_posts_once_with_type1_oid_aid_root0_parent0():
    rig = Rig()
    rig.public([NEW_RPID])
    rig.client.send_comment(AID, "你好", BVID)
    assert rig.world.sent == [{"type": 1, "oid": AID, "root": "0", "parent": "0", "message": "你好"}]
    assert rig.world.log.count("add") == 1


def test_send_without_bvid_opens_av_url():
    rig = Rig()
    rig.public([NEW_RPID])
    rig.client.send_comment(AID, "你好")
    assert [u for k, u in rig.world.gotos if k == "main"][-1] == f"https://www.bilibili.com/video/av{AID}"


def test_send_wrong_account_raises_auth_expired_and_never_posts():
    rig = Rig()
    rig.world.nav = ok({"isLogin": True, "mid": 99, "uname": "别人"})
    with pytest.raises(AuthExpired):
        rig.client.send_comment(AID, "你好", BVID)
    assert rig.world.sent == []


def test_send_logged_out_raises_auth_expired_and_never_posts():
    rig = Rig()
    rig.world.nav = ok({"isLogin": False})
    with pytest.raises(AuthExpired):
        rig.client.send_comment(AID, "你好", BVID)
    assert rig.world.sent == []


def test_page_text_with_security_words_but_no_element_is_not_captcha():
    rig = Rig()
    rig.public([NEW_RPID])
    rig.world.captcha = {"url_hit": False, "el_hit": False, "text_hit": True}   # 只有文字命中：不算极验
    assert "安全验证" not in CAPTCHA_JS
    assert rig.client.send_comment(AID, "你好", BVID)["outcome"] == "sent"


def test_send_captcha_before_post_stops_and_never_posts():
    rig = Rig()
    rig.world.captcha["el_hit"] = True
    with pytest.raises(CaptchaError):
        rig.client.send_comment(AID, "你好", BVID)
    assert rig.world.sent == []


def test_send_unreadable_comment_list_is_not_sent():
    rig = Rig()
    rig.world.list = {"status": 200, "text": json.dumps({"code": 12002, "message": "评论区已关闭"})}
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment(AID, "你好", BVID)
    assert e.value.code == NOT_SENT and rig.world.sent == []


def test_send_does_not_block_on_busy_browser_double_open():
    rig = Rig()
    rig.world.busy = {rig.client.inner._browser_key()}
    with pytest.raises(BrowserBusyError) as e:
        rig.client.send_comment(AID, "你好", BVID)
    assert e.value.code == NOT_SENT and rig.world.sent == []
    assert [c[0] for c in rig.world.pool_calls] == [rig.client.inner._browser_key()]      # 没去开第二个


# ---------------------------------------------------------------- 发之后

def test_error_after_post_is_needs_manual_check_and_never_retried():
    rig = Rig()
    rig.world.eval_error = BrowserError("断线了")
    with pytest.raises(NeedsManualCheck):
        rig.client.send_comment(AID, "你好", BVID)
    assert rig.world.log.count("add") == 1 and public_calls(rig) == 0


def test_unexpected_error_after_post_is_needs_manual_check():
    rig = Rig()
    rig.world.eval_error = RuntimeError("意外")
    with pytest.raises(NeedsManualCheck):
        rig.client.send_comment(AID, "你好", BVID)
    assert rig.world.log.count("add") == 1


@pytest.mark.parametrize("add", [{"status": 200, "text": "<html>"}, {"status": 502, "text": ""},
                                 {"status": 200, "text": json.dumps({"code": 0, "data": {}})}, None])
def test_unreadable_answer_after_post_is_needs_manual_check(add):
    rig = Rig()
    rig.world.add = add
    with pytest.raises(NeedsManualCheck):
        rig.client.send_comment(AID, "你好", BVID)
    assert rig.world.log.count("add") == 1


def test_http_412_after_post_is_risk_control():
    rig = Rig()
    rig.world.add = {"status": 412, "text": "<html>"}
    with pytest.raises(RiskControl):
        rig.client.send_comment(AID, "你好", BVID)
    assert rig.world.log.count("add") == 1


def test_rejected_by_bilibili_is_not_sent():
    rig = Rig()
    rig.world.add = {"status": 200, "text": json.dumps({"code": 12002, "message": "评论区已关闭"})}
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment(AID, "你好", BVID)
    assert type(e.value) is ChannelsError and e.value.code == NOT_SENT
    assert rig.world.log.count("add") == 1 and public_calls(rig) == 0


# ---------------------------------------------------------------- 未登录核对

def test_public_check_found_gives_sent():
    rig = Rig()
    rig.public([NEW_RPID])
    got = rig.client.send_comment(AID, "你好", BVID)
    assert got == {"outcome": "sent", "detail": SEEN_TEXT}
    assert public_calls(rig) == 1 and rig.sleeps == [5]


def test_public_check_found_on_later_try_stops_checking():
    rig = Rig()
    rig.public([], [NEW_RPID])
    got = rig.client.send_comment(AID, "你好", BVID)
    assert got["outcome"] == "sent" and public_calls(rig) == 2
    assert rig.sleeps == [5, 10]


def test_public_check_missing_gives_sent_unverified_with_hidden_reason():
    rig = Rig()
    rig.public([], [], [])
    got = rig.client.send_comment(AID, "你好", BVID)
    assert got == {"outcome": "sent_unverified", "detail": HIDDEN_TEXT}
    assert "审核" in got["detail"] and "仅自己可见" in got["detail"] and "手机抽查" in got["detail"]
    assert public_calls(rig) == 3 and rig.sleeps == [5, 10, 10]


def test_public_check_none_gives_sent_unverified_with_unchecked_reason():
    rig = Rig()
    rig.world.public = [{"status": 412, "text": "x"}] * 3
    got = rig.client.send_comment(AID, "你好", BVID)
    assert got == {"outcome": "sent_unverified", "detail": UNCHECKED_TEXT}


def test_public_check_mixed_none_and_missing_is_unchecked_not_hidden():
    rig = Rig()
    rig.world.public = [ok({"replies": []}), {"status": 412, "text": "x"}, ok({"replies": []})]
    assert rig.client.send_comment(AID, "你好", BVID)["detail"] == UNCHECKED_TEXT


def test_public_check_never_turns_a_sent_comment_into_an_error():
    rig = Rig()
    rig.world.public = [RuntimeError("核对炸了")] * 3
    assert rig.client.send_comment(AID, "你好", BVID)["outcome"] == "sent_unverified"

    rig2 = Rig()

    def boom(*a, **k):
        raise RuntimeError("意外")

    rig2.client.check_public = boom
    assert rig2.client.send_comment(AID, "你好", BVID) == {"outcome": "sent_unverified", "detail": UNCHECKED_TEXT}


def test_check_off_in_tuning_skips_public_check_and_gives_sent_unverified():
    rig = Rig(tuning={"check_public": False})
    got = rig.client.send_comment(AID, "你好", BVID)
    assert got == {"outcome": "sent_unverified", "detail": UNCHECKED_TEXT}
    assert public_calls(rig) == 0 and rig.sleeps == []
    assert all(c[0] != CHECK_KEY for c in rig.world.pool_calls)


def test_readback_times_follow_tuning():
    rig = Rig(tuning={"readback_times": [1, 2]})
    rig.public([], [])
    got = rig.client.send_comment(AID, "你好", BVID)
    assert public_calls(rig) == 2 and rig.sleeps == [1, 1]
    assert got["detail"] == HIDDEN_TEXT


@pytest.mark.parametrize("bad", ["5,15", [], [None], [-1, 5], 7])
def test_bad_readback_times_fall_back_to_defaults(bad):
    rig = Rig(tuning={"readback_times": bad})
    rig.public([], [], [])
    rig.client.send_comment(AID, "你好", BVID)
    assert public_calls(rig) == 3 and rig.sleeps == [5, 10, 10]


def test_public_check_runs_after_the_post_and_with_the_cookieless_profile():
    rig = Rig()
    rig.public([NEW_RPID])
    rig.client.send_comment(AID, "你好", BVID)
    assert rig.world.log.index("add") < rig.world.log.index("public")
    key, profile, cookies = rig.world.pool_calls[-1]
    assert (key, profile, cookies) == (CHECK_KEY, "bilibili-check", None)


# ---------------------------------------------------------------- 重新检查登录（执行者用）

def test_check_login_ok_reads_identity_and_posts_nothing():
    rig = Rig()
    rig.client.check_login()
    assert "fetch/x/web-interface/nav" in rig.world.log and rig.world.sent == []


def test_check_login_expired_raises_auth_expired():
    rig = Rig()
    rig.world.nav = ok({"isLogin": False})
    with pytest.raises(AuthExpired):
        rig.client.check_login()


def test_check_login_captcha_raises_captcha_error():
    rig = Rig()
    rig.world.captcha = {"url_hit": False, "el_hit": True, "text_hit": False}
    with pytest.raises(CaptchaError):
        rig.client.check_login()
