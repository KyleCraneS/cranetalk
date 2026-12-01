"""抖音服务器执行者线程（blogger_executor）：真的库和 BloggerService，假的抖音客户端，不连网。"""
import random
import threading
import time

import pytest

from sph_reply import auth, config
from sph_reply.blogger_executor import AFTER_BLOCK, AccountClients, ServerExecutor
from sph_reply.blogger_service import BloggerService
from sph_reply.blogger_store import BloggerStore
from sph_reply.client import (AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, NeedsManualCheck)
from sph_reply.platforms.douyin import NOT_SENT
from sph_reply.platforms.douyin_web import CaptchaError
from sph_reply.store import Storage
from sph_reply.users import UserService

NOON = int(time.mktime((2027, 1, 15, 14, 0, 0, 0, 0, -1)))


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT", {"n": 2 ** 8, "r": 8, "p": 1})


class FakeClient:
    def __init__(self):
        self.sent, self.scanned = [], []
        self.send_error = None
        self.scan_error = None
        self.outcome = {"outcome": "sent", "detail": ""}
        self.videos = [{"object_id": "7500001", "nonce_id": "", "description": "新视频", "published_at": NOON,
                        "comment_count": 3, "like_count": 1}]

    def list_videos(self, sec_uid, max_videos):
        self.scanned.append((sec_uid, max_videos))
        if self.scan_error:
            raise self.scan_error
        return list(self.videos), True

    def send_comment(self, aweme_id, text):
        self.sent.append((aweme_id, text))
        if self.send_error:
            raise self.send_error
        return dict(self.outcome)


class Env:
    def __init__(self):
        self.now = NOON
        self.st = Storage.sqlite()
        self.users = UserService(self.st, clock=lambda: self.now)
        self.alice = self.users.add_user("alice", "alice-pass-1")["id"]
        self.store = BloggerStore(self.st.db)
        self.svc = BloggerService(self.store, dict(config.DEFAULTS["blogger"]), completer=lambda: None,
                                  clock=lambda: self.now, rng=random.Random(0))
        self.client = FakeClient()
        self.hid = self.store.create_server_helper(self.alice, 7, "我的抖音号", self.now, config.DEFAULTS["blogger"])
        # 刚建出来的样子：登录、验证码状态是「没检查过」（-1），不预先写成通过
        self.store.update_helper(self.hid, auto_enabled=1, last_seen_at=self.now)
        self.bid = self.store.add_blogger(self.alice, self.hid, "MS4wLjABAAAA", "", self.now, platform="douyin")
        self.exe = ServerExecutor(self.svc, self.store, {"server_douyin": lambda h: self.client}, clock=lambda: self.now)

    def helper(self):
        return self.store.get_helper(self.hid)

    def approved(self, status="approved"):
        vid = self.store.add_video(self.bid, "7500001", self.now, description="视频")
        return self.store.add_comment(self.alice, self.bid, vid, self.hid, "写得真好", status, self.now)

    def row(self, cid):
        return self.store.get_comment(cid)


@pytest.fixture
def env():
    e = Env()
    yield e
    e.st.close()


def test_scan_task_reads_videos_and_queues_them(env):
    wait = env.exe.step(env.helper())
    assert env.client.scanned == [("MS4wLjABAAAA", 35)] and wait < 60
    assert env.store.video_by_object(env.bid, "7500001") is not None
    assert env.helper()["last_seen_at"] == env.now


def test_comment_task_sent(env):
    cid = env.approved()
    env.exe.step(env.helper())
    assert env.client.sent == [("7500001", "写得真好")] and env.row(cid)["status"] == "sent"


def test_sent_unverified_keeps_sent_status_with_reason(env):
    cid = env.approved()
    env.client.outcome = {"outcome": "sent_unverified", "detail": "x"}
    env.exe.step(env.helper())
    assert env.row(cid)["status"] == "sent" and env.row(cid)["reason"]


def test_needs_manual_check_is_unknown_and_never_resent(env):
    cid = env.approved()
    env.client.send_error = NeedsManualCheck("没等到回应")
    env.exe.step(env.helper())
    assert env.row(cid)["status"] == "failed" and env.row(cid)["reason"].startswith("结果未确认")
    env.now += 4000
    env.exe.step(env.helper())
    assert len(env.client.sent) == 1                       # 第二次轮询不会再发这一条


def test_unexpected_error_is_unknown_not_resent(env):
    cid = env.approved()
    env.client.send_error = RuntimeError("boom")
    env.exe.step(env.helper())
    assert env.row(cid)["reason"].startswith("结果未确认") and len(env.client.sent) == 1


@pytest.mark.parametrize("error", [AlreadyReplied("已评论过", code=NOT_SENT), BrowserBusyError("忙", code=NOT_SENT),
                                   ChannelsError("拒收", code=2095)])
def test_not_sent_errors_are_failed(env, error):
    cid = env.approved()
    env.client.send_error = error
    env.exe.step(env.helper())
    assert env.row(cid)["status"] == "failed" and not env.row(cid)["reason"].startswith("结果未确认")


def test_captcha_on_send_is_risk_and_marks_helper(env):
    cid = env.approved()
    env.client.send_error = CaptchaError()
    wait = env.exe.step(env.helper())
    assert env.row(cid)["reason"].startswith("风控") and wait == AFTER_BLOCK
    h = env.helper()
    assert h["comment_ready"] == 0 and int(h["paused_until"]) > env.now
    assert len(env.client.sent) == 1


def test_captcha_on_send_and_material_keep_proof(env):
    """发评论时弹验证，客户端给的证据（命中项、页面、截图）交给 service 留着，网页能看。"""
    cid = env.approved()
    env.client.send_error = CaptchaError(evidence={"hit": "页面上有验证提示字", "where": "www.douyin.com/video/1", "shot": b"png"})
    env.exe.step(env.helper())
    assert env.svc.captcha_proof_view(env.hid) == {"at": env.svc.captcha_proof[env.hid]["at"],
                                                       "hit": "页面上有验证提示字", "where": "www.douyin.com/video/1", "shot": True}
    assert env.row(cid)["reason"].startswith("风控")


def test_captcha_on_scan_pauses_and_does_not_retry(env):
    env.client.scan_error = CaptchaError(evidence={"hit": "网址带 captcha／verify", "where": "www.douyin.com/user/x", "shot": b""})
    wait = env.exe.step(env.helper())
    h = env.helper()
    assert wait == AFTER_BLOCK and h["comment_ready"] == 0 and int(h["paused_until"]) > env.now
    assert "验证码" in h["pause_reason"]
    assert env.svc.captcha_proof_view(env.hid)["where"] == "www.douyin.com/user/x"      # 留了证据（没截到图）
    assert env.svc.captcha_proof_view(env.hid)["shot"] is False
    env.exe.step(env.helper())                              # 暂停中：next_task 直接空闲，不再开页面
    assert len(env.client.scanned) == 1


def test_login_lost_stops_and_flags(env):
    env.client.scan_error = AuthExpired("抖音登录已失效")
    env.exe.step(env.helper())
    assert env.helper()["cert_trusted"] == 0
    assert "失效" in env.store.get_blogger(env.bid)["last_error"]


def test_login_lost_on_send_is_failed_and_flags(env):
    cid = env.approved()
    env.client.send_error = AuthExpired("抖音登录已失效")
    env.exe.step(env.helper())
    assert env.row(cid)["status"] == "failed" and env.helper()["cert_trusted"] == 0


def test_no_client_flags_login_and_waits(env):
    env.exe.clients = {"server_douyin": lambda h: None}
    assert env.exe.step(env.helper()) >= 30
    assert env.helper()["cert_trusted"] == 0


def test_reply_task_is_refused_in_phase_one(env):
    cid = env.approved()
    task = {"kind": "comment", "comment_id": cid, "content": "x", "video": {"object_id": "7500001"},
            "reply": {"comment_id": "1", "nickname": "a"}}
    env.store.transition_comment(cid, "approved", "sending")
    env.exe._comment(env.helper(), env.client, task)
    assert env.row(cid)["status"] == "failed" and env.client.sent == []


def test_run_forever_survives_exception_and_keeps_other_helpers_going(env):
    other = env.store.create_server_helper(env.alice, 8, "乙", env.now, config.DEFAULTS["blogger"])
    stop = threading.Event()
    calls = []

    def step(helper):
        calls.append(int(helper["id"]))
        if int(helper["id"]) == env.hid:
            stop.set()
            raise RuntimeError("boom")
        return 60.0

    env.exe.step = step
    env.exe.run_forever(stop, interval=0.01)
    assert sorted(calls) == sorted([env.hid, other])


def test_other_platform_kind_uses_its_own_client_from_the_table(env, monkeypatch):
    """加平台只要在表里加一行：另一种 exec_kind 走它自己的客户端，不碰抖音的。"""
    from sph_reply import blogger_service
    monkeypatch.setitem(blogger_service.SERVER_PLATFORMS, "server_fake", ("fake", lambda url: url))
    other = FakeClient()
    hid = env.store.create_server_helper(env.alice, 9, "别的平台", env.now, config.DEFAULTS["blogger"], "server_fake")
    env.store.update_helper(hid, auto_enabled=1, last_seen_at=env.now)
    env.store.add_blogger(env.alice, hid, "someone-else-id", "", env.now, platform="fake")
    env.exe.clients["server_fake"] = lambda h: other
    env.exe.step(env.store.get_helper(hid))
    assert other.scanned and not env.client.scanned


class Maker:
    """像 AccountClients 那样：可调用，另有 account_state 和 forget。"""

    def __init__(self, client):
        self.client, self.state, self.forgot = client, "ok", []

    def __call__(self, helper):
        return self.client

    def account_state(self, helper):
        return self.state

    def forget(self, account_id):
        self.forgot.append(account_id)


def test_first_task_of_a_fresh_server_helper_runs(env):
    """刚建的执行者（登录、验证码都是「没检查过」）第一次 step 就领到扫描任务（不会永远空闲）。"""
    assert env.helper()["cert_trusted"] == -1 and env.helper()["comment_ready"] == -1
    env.exe.step(env.helper())
    assert env.client.scanned
    assert env.helper()["cert_trusted"] == 1 and env.helper()["comment_ready"] == 1      # 做成了就记成通过


def test_unbound_or_transferred_account_stops_the_helper(env):
    cid = env.approved("approved")
    maker = Maker(env.client)
    maker.state = "gone"
    env.exe.clients = {"server_douyin": maker}
    env.exe.step(env.helper())
    assert env.helper()["status"] == "revoked" and maker.forgot == [7]
    assert env.client.sent == [] and env.client.scanned == []           # 一次都没碰这个号
    assert env.row(cid)["status"] == "drafted"                          # 没领走的评论退回草稿
    assert env.store.list_server_helpers() == []                        # 线程不会再管它


def test_account_needing_scan_flags_login_and_does_nothing(env):
    maker = Maker(env.client)
    maker.state = "login_required"
    env.exe.clients = {"server_douyin": maker}
    env.exe.step(env.helper())
    assert env.helper()["cert_trusted"] == 0 and env.helper()["status"] == "active"
    assert env.client.scanned == [] and env.client.sent == []


def test_login_lost_recovers_after_rescan(env):
    env.client.check_login = lambda: None                  # 重新扫码后检查通过
    env.store.update_helper(env.hid, cert_trusted=0)
    env.exe.step(env.helper())
    assert env.helper()["cert_trusted"] == 1 and env.client.scanned    # 清掉失效标记，当场继续领任务


def test_login_lost_stays_when_recheck_still_fails(env):
    def bad():
        raise AuthExpired("还是失效")
    env.client.check_login = bad
    env.store.update_helper(env.hid, cert_trusted=0)
    assert env.exe.step(env.helper()) == AFTER_BLOCK
    assert env.helper()["cert_trusted"] == 0 and env.client.scanned == []


def test_login_recheck_captcha_pauses(env):
    def captcha():
        raise CaptchaError()
    env.client.check_login = captcha
    env.store.update_helper(env.hid, cert_trusted=0)
    env.exe.step(env.helper())
    h = env.helper()
    assert h["comment_ready"] == 0 and int(h["paused_until"]) > env.now


def test_run_forever_heartbeat_even_when_step_is_not_due(env):
    """step 的间隔（5 分钟）比「在线」的 90 秒长：心跳每轮都写，不然页面会显示成离线。"""
    stop = threading.Event()
    calls, rounds = [], []
    env.exe.step = lambda helper: (calls.append(1), 300.0)[1]

    def fake_wait(timeout=None):                            # 每轮过 100 秒，三轮后停
        rounds.append(1)
        env.now += 100
        if len(rounds) >= 3:
            stop.set()
        return True

    stop.wait = fake_wait
    env.exe.run_forever(stop, interval=0.01)
    assert len(calls) == 1                                  # 只做了一次 step（后两轮没到期）
    assert int(env.helper()["last_seen_at"]) >= NOON + 200  # 但心跳一直跟着时钟走


class FakeStorage:
    def __init__(self):
        self.accounts = {7: {"id": 7, "platform": "douyin", "status": "active", "owner_id": 1, "session_saved_at": 100}}
        self.loads = 0

    def get_account(self, aid):
        return dict(self.accounts[aid]) if aid in self.accounts else None

    def load_session(self, aid, cipher):
        self.loads += 1
        return {"cookies": [], "profile": "p", "uid": "123"}


class FakePool:
    profile_root = None

    def __init__(self):
        self.closed = []

    def close(self, key):
        self.closed.append(key)


def helper_row(owner=1):
    return {"id": 1, "owner_id": owner, "account_id": 7}


def test_account_clients_state():
    st = FakeStorage()
    clients = AccountClients(st, None, FakePool())
    assert clients.account_state(helper_row()) == "ok"
    assert clients.account_state(helper_row(owner=2)) == "gone"            # 转给别人了
    st.accounts[7]["status"] = "login_required"
    assert clients.account_state(helper_row()) == "login_required"
    st.accounts[7]["status"] = "unbound"
    assert clients.account_state(helper_row()) == "gone"
    st.accounts[7].update(status="active", platform="kuaishou")
    assert clients.account_state(helper_row()) == "gone"
    del st.accounts[7]
    assert clients.account_state(helper_row()) == "gone"


def test_account_clients_rebuilds_after_rescan_and_closes_old_browser():
    st, pool = FakeStorage(), FakePool()
    clients = AccountClients(st, None, pool)
    first = clients(helper_row())
    assert clients(helper_row()) is first and st.loads == 1               # 没变就不重读会话
    st.accounts[7]["session_saved_at"] = 200                              # 重新扫码了
    second = clients(helper_row())
    assert second is not first and st.loads == 2
    assert pool.closed == ["douyin:123"]                                  # 旧浏览器关了


def test_account_clients_forget_closes_browser():
    st, pool = FakeStorage(), FakePool()
    clients = AccountClients(st, None, pool)
    clients(helper_row())
    clients.forget(7)
    assert pool.closed == ["douyin:123"] and clients(helper_row()) is not None


def test_send_note_goes_to_events_without_content(env):
    """客户端回报的发送诊断（点发送后页面新调了哪些接口）记一条事件，只有路径，不带评论内容。"""
    logs = []
    env.svc.log = lambda level, msg: logs.append((level, msg))
    cid = env.approved()
    env.client.outcome = {"outcome": "sent", "detail": "", "note": "点发送后页面新调的接口：/rest/v/photo/comment/add"}
    env.exe.step(env.helper())
    assert env.row(cid)["status"] == "sent" and not env.row(cid)["reason"]
    hits = [m for _, m in logs if "/rest/v/photo/comment/add" in m]
    assert len(hits) == 1 and f"执行者 {env.hid}" in hits[0] and f"评论 {cid}" in hits[0] and "写得真好" not in hits[0]


def test_no_note_no_extra_event(env):
    logs = []
    env.svc.log = lambda level, msg: logs.append(msg)
    env.approved()
    env.exe.step(env.helper())
    assert not any("新调的接口" in m for m in logs)


class NonceClient(FakeClient):
    platform = "xiaohongshu"

    def send_comment(self, aweme_id, text, *, nonce_id=""):
        self.nonce = nonce_id
        return super().send_comment(aweme_id, text)


def test_xiaohongshu_client_gets_stored_nonce_others_do_not(env):
    """小红书笔记要带 xsec_token（看主页时存进 nonce_id）。只给小红书客户端多传 nonce_id，抖音照旧。"""
    vid = env.store.add_video(env.bid, "7500002", env.now, "tok-abc", description="笔记")
    env.store.add_comment(env.alice, env.bid, vid, env.hid, "写得真好", "approved", env.now)
    env.client = NonceClient()
    env.exe.step(env.helper())
    assert env.client.nonce == "tok-abc" and env.client.sent == [("7500002", "写得真好")]
    from sph_reply.blogger_executor import _nonce
    assert _nonce(FakeClient(), "tok") == {} and _nonce(NonceClient(), "") == {}
