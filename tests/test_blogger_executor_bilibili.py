"""B站服务器执行者：同一个 ServerExecutor，客户端由 AccountClients(platform="bilibili", factory=…) 提供。
真的库和 BloggerService，假的 B站客户端，不连网。"""
import random
import time

import pytest

from sph_reply import auth, config
from sph_reply.blogger_executor import AFTER_BLOCK, AccountClients, ServerExecutor
from sph_reply.blogger_service import BloggerService
from sph_reply.blogger_store import BloggerStore
from sph_reply.client import AuthExpired, NeedsManualCheck, RiskControl
from sph_reply.platforms.human_check import CaptchaError
from sph_reply.store import Storage
from sph_reply.users import UserService

NOON = int(time.mktime((2027, 1, 15, 14, 0, 0, 0, 0, -1)))
MID = "123456"


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT", {"n": 2 ** 8, "r": 8, "p": 1})


class FakeBili:
    def __init__(self):
        self.sent, self.scanned, self.released = [], [], 0
        self.send_error = self.scan_error = None
        self.session = None
        self.outcome = {"outcome": "sent", "detail": "别人看得见"}
        self.videos = [{"object_id": "170001", "nonce_id": "BV1x", "description": "新视频", "published_at": NOON,
                        "comment_count": 3, "like_count": 0}]

    def import_session(self, state):
        self.session = state

    def release_browser(self):
        self.released += 1

    def list_videos(self, mid, max_videos):
        self.scanned.append((mid, max_videos))
        if self.scan_error:
            raise self.scan_error
        return list(self.videos), True

    def send_comment(self, aid, text, bvid=""):
        self.sent.append((aid, text))
        if self.send_error:
            raise self.send_error
        return dict(self.outcome)


class Proxy:
    """真账号库，只把解密会话换成固定的。"""

    def __init__(self, st):
        self.st = st

    def get_account(self, aid):
        return self.st.get_account(aid)

    def load_session(self, aid, cipher):
        return {"cookies": [], "profile": "p", "uid": "77"}


class Env:
    def __init__(self):
        self.now = NOON
        self.st = Storage.sqlite()
        self.users = UserService(self.st, clock=lambda: self.now)
        self.alice = self.users.add_user("alice", "alice-pass-1")["id"]
        self.bob = self.users.add_user("bob", "bob-pass-1234")["id"]
        self.store = BloggerStore(self.st.db)
        self.svc = BloggerService(self.store, dict(config.DEFAULTS["blogger"]), completer=lambda: None,
                                  clock=lambda: self.now, rng=random.Random(0))
        self.aid = self.account("bilibili", "u1", self.alice)
        self.made = []
        self.client = FakeBili()
        self.clients = AccountClients(Proxy(self.st), None, object(), platform="bilibili", factory=self.factory)
        self.hid = self.store.create_server_helper(self.alice, self.aid, "我的B站号", self.now,
                                                   config.DEFAULTS["blogger"], "server_bilibili")
        self.store.update_helper(self.hid, auto_enabled=1, last_seen_at=self.now)
        self.bid = self.store.add_blogger(self.alice, self.hid, MID, "", self.now, platform="bilibili")
        self.exe = ServerExecutor(self.svc, self.store, {"server_bilibili": self.clients}, clock=lambda: self.now)

    def factory(self, helper):
        self.made.append(int(helper["id"]))
        return self.client

    def account(self, platform, uid, owner):
        aid, _new = self.st.upsert_account(platform, uid, "号", "", 1, owner_id=owner)
        return aid

    def helper(self):
        return self.store.get_helper(self.hid)

    def approved(self, aweme="170001"):
        vid = self.store.add_video(self.bid, aweme, self.now, description="视频")
        return self.store.add_comment(self.alice, self.bid, vid, self.hid, "写得真好", "approved", self.now)

    def row(self, cid):
        return self.store.get_comment(cid)


@pytest.fixture
def env():
    e = Env()
    yield e
    e.st.close()


def test_executor_picks_bilibili_client_for_bilibili_helper(env):
    got = env.exe.client_for(env.helper())
    assert got is env.client and env.made == [env.hid] and env.client.session["uid"] == "77"
    assert env.exe.client_for(env.helper()) is env.client and env.made == [env.hid]      # 缓存


def test_bilibili_account_on_douyin_helper_gets_none(env):
    """账号平台和执行者种类对不上：取不到客户端，account_state 说 gone。"""
    dy = AccountClients(Proxy(env.st), None, object())
    helper = env.helper()
    assert dy(helper) is None and dy.account_state(helper) == "gone"
    douyin_account = env.account("douyin", "d1", env.alice)
    other = dict(helper, account_id=douyin_account)
    assert env.clients(other) is None and env.clients.account_state(other) == "gone"
    assert dy.account_state(other) == "ok"                       # 反过来抖音号在抖音执行者上是对的


def test_scan_calls_list_videos_with_mid_and_reports_videos(env):
    env.exe.step(env.helper())
    assert env.client.scanned == [(MID, 35)]
    assert env.store.video_by_object(env.bid, "170001") is not None
    h = env.helper()
    assert h["cert_trusted"] == 1 and h["comment_ready"] == 1


def test_comment_sends_aid_and_text(env):
    cid = env.approved()
    env.exe.step(env.helper())
    assert env.client.sent == [("170001", "写得真好")] and env.row(cid)["status"] == "sent"


def test_sent_unverified_keeps_reason(env):
    cid = env.approved()
    env.client.outcome = {"outcome": "sent_unverified", "detail": "B站回了成功，但没登录的人看不到这条"}
    env.exe.step(env.helper())
    assert env.row(cid)["status"] == "sent" and "没登录的人看不到" in env.row(cid)["reason"]


def test_risk_control_pauses_24h(env):
    cid = env.approved()
    env.client.send_error = RiskControl("B站要求安全验证", code=412)
    env.exe.step(env.helper())
    assert env.row(cid)["reason"].startswith("风控")
    assert int(env.helper()["paused_until"]) >= env.now + 86000


def test_captcha_marks_manual_and_pauses(env):
    cid = env.approved()
    env.client.send_error = CaptchaError()
    assert env.exe.step(env.helper()) == AFTER_BLOCK
    h = env.helper()
    assert h["comment_ready"] == 0 and int(h["paused_until"]) > env.now and env.row(cid)["reason"].startswith("风控")


def test_scan_captcha_pauses_and_does_not_retry(env):
    env.client.scan_error = CaptchaError()
    env.exe.step(env.helper())
    env.exe.step(env.helper())
    assert len(env.client.scanned) == 1 and env.helper()["comment_ready"] == 0
    assert "验证码" in env.helper()["pause_reason"]


def test_unknown_never_resent_across_steps(env):
    cid = env.approved()
    env.client.send_error = NeedsManualCheck("没等到回应")
    env.exe.step(env.helper())
    assert env.row(cid)["reason"].startswith("结果未确认")
    for _ in range(3):
        env.now += 4000
        env.exe.step(env.helper())
    assert len(env.client.sent) == 1


def test_unexpected_error_is_unknown_not_resent(env):
    cid = env.approved()
    env.client.send_error = RuntimeError("boom")
    env.exe.step(env.helper())
    env.now += 4000
    env.exe.step(env.helper())
    assert env.row(cid)["reason"].startswith("结果未确认") and len(env.client.sent) == 1


def test_login_lost_flags_and_recovers_after_rescan(env):
    env.client.scan_error = AuthExpired("B站登录已失效")
    env.exe.step(env.helper())
    assert env.helper()["cert_trusted"] == 0
    env.client.scan_error = None
    env.client.check_login = lambda: None
    env.exe.step(env.helper())
    assert env.helper()["cert_trusted"] == 1


def test_unbound_account_stops_helper_and_never_uses_cached_client(env):
    cid = env.approved()
    env.exe.step(env.helper())                                    # 先正常发一次，客户端进了缓存
    assert len(env.client.sent) == 1
    cid2 = env.approved("170002")
    env.st.set_account_status(env.aid, "unbound")
    env.now += 4000
    env.exe.step(env.helper())
    assert env.helper()["status"] == "revoked" and env.client.released == 1
    assert len(env.client.sent) == 1 and env.row(cid2)["status"] == "drafted"
    assert env.store.list_server_helpers() == [] and env.row(cid)["status"] == "sent"


def test_transferred_account_stops_helper(env):
    env.approved()
    env.st.set_account_owner(env.aid, env.bob)
    env.exe.step(env.helper())
    assert env.helper()["status"] == "revoked" and env.client.sent == [] and env.client.scanned == []


def test_account_needing_scan_flags_login(env):
    env.st.set_account_status(env.aid, "login_required")
    env.exe.step(env.helper())
    assert env.helper()["cert_trusted"] == 0 and env.client.scanned == [] and env.helper()["status"] == "active"


def test_risk_control_on_scan_pauses_and_does_not_retry(env):
    env.client.scan_error = RiskControl("B站要求安全验证", code=412)
    assert env.exe.step(env.helper()) == AFTER_BLOCK
    assert int(env.helper()["paused_until"]) >= env.now + 86000
    env.exe.step(env.helper())
    assert len(env.client.scanned) == 1
