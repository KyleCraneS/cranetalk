"""评论博主：自动评论总开关与就绪检查（spec §4.8）。假时钟、假 completer，不连网。"""
import random
import time

import pytest

from sph_reply import auth, config
from sph_reply.blogger_service import BloggerService, NotYours
from sph_reply.blogger_store import BloggerStore
from sph_reply.store import Storage
from sph_reply.users import UserService

NOON = int(time.mktime((2027, 1, 15, 14, 0, 0, 0, 0, -1)))

KEYS = ["online", "cert", "wechat", "version", "page", "identity", "comment", "bloggers"]
LABELS = ["小助手在线", "证书已信任", "电脑微信在运行", "微信版本是 4.1.x", "视频号页面已打开", "已识别视频号身份",
          "评论区已打开", "至少有一个启用的博主"]


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT", {"n": 2 ** 8, "r": 8, "p": 1})


class Env:
    def __init__(self):
        self.now = NOON
        self.st = Storage.sqlite()
        self.users = UserService(self.st, clock=lambda: self.now)
        self.alice = self.users.add_user("alice", "alice-pass-1")
        self.bob = self.users.add_user("bob", "bob-pass-123")
        self.store = BloggerStore(self.st.db)
        self.cfg = dict(config.DEFAULTS["blogger"])
        self.svc = BloggerService(self.store, self.cfg, completer=lambda: None, clock=lambda: self.now,
                                  rng=random.Random(0))
        started = self.svc.start_pairing(self.alice["id"], "电脑")
        self.svc.pair(started["code"], "PC", "0.1.0")
        self.hid = started["helper_id"]
        self.blogger = self.store.add_blogger(self.alice["id"], self.hid, "v2_blogger", "老张", NOON - 100)
        self.store.update_blogger(self.blogger, next_scan_at=0)

    def ready(self, **over):
        fields = dict(auto_enabled=1, wechat_running=1, wechat_version="4.1.13.65", self_username="v2_me",
                      page_ready=1, cert_trusted=1, comment_ready=1, last_seen_at=self.now)
        fields.update(over)
        self.store.update_helper(self.hid, **fields)

    def set_enabled(self, value):
        self.st.db.execute(f"UPDATE {self.st.db.t('bloggers')} SET enabled = ? WHERE id = ?", (value, self.blogger))

    def h(self):
        return self.store.get_helper(self.hid)

    def task(self):
        return self.svc.next_task(self.h())


@pytest.fixture
def env():
    e = Env()
    yield e
    e.st.close()


def test_auto_off_only_search(env):
    env.ready(auto_enabled=0)
    t = env.task()
    assert t["kind"] == "idle" and t["why"] == "自动评论未开启"          # 有到期博主也不 scan
    sid = env.svc.request_search(env.alice["id"], env.hid, "")
    assert env.task() == {"kind": "search", "search_id": sid, "query": ""}
    # 开着 → scan
    env.ready()
    assert env.task()["kind"] == "scan"
    # 关着时有已批准的评论也不派
    env.ready(auto_enabled=0)
    vid = env.store.add_video(env.blogger, "o1", env.now, "n", "文案", env.now - 60)
    env.store.add_comment(env.alice["id"], env.blogger, vid, env.hid, "好", "approved", env.now)
    assert env.task()["kind"] == "idle"
    env.ready()
    assert env.task()["kind"] == "comment"


def test_search_needs_page_ready_but_not_switch(env):
    env.ready(auto_enabled=0, page_ready=0)
    env.svc.request_search(env.alice["id"], env.hid, "")
    t = env.task()
    assert t["kind"] == "idle" and "请在电脑微信里打开视频号" in t["why"]
    env.ready(auto_enabled=0)
    assert env.task()["kind"] == "search"       # 一直在待办里


def test_readiness_steps_order_and_hints(env):
    env.ready()
    r = env.svc.readiness(env.h())
    assert r["auto_enabled"] is True and r["ready"] is True
    assert [s["key"] for s in r["steps"]] == KEYS
    assert [s["label"] for s in r["steps"]] == LABELS
    assert all(s["ok"] and s["hint"] == "" for s in r["steps"])

    cases = [
        ("online", dict(last_seen_at=env.now - 91), "请在电脑上运行小助手"),
        ("cert", dict(cert_trusted=0), "证书还没有信任：请在电脑上双击「准备环境.cmd」，弹窗点「是」"),
        ("wechat", dict(wechat_running=0), "请打开电脑微信并登录"),
        ("version", dict(wechat_version="4.2.0.52"),
         "当前是 4.2.0.52，4.2 起视频号改成本地小程序，注入不进去，请装 4.1 并关闭自动更新"),
        ("page", dict(page_ready=0),
         "请在电脑微信里点开视频号，保持窗口开着（可以最小化）；小助手启动前就开着的视频号窗口要关掉重开"),
        ("identity", dict(self_username=""), "打开视频号页面后稍等几秒；还不行就关掉视频号窗口重新打开"),
        ("comment", dict(comment_ready=0), "请在视频号里点开一条视频的评论区"),
    ]
    old = "小助手版本太旧，不会报告这一项：请在平台下载新版小助手"
    for key, over in (("cert", dict(cert_trusted=-1)), ("comment", dict(comment_ready=-1))):
        env.ready(**over)
        step = next(s for s in env.svc.readiness(env.h())["steps"] if s["key"] == key)
        assert step["ok"] is False and step["hint"] == old
        env.ready()
    for i, (key, over, hint) in enumerate(cases):
        env.ready(**over)
        r = env.svc.readiness(env.h())
        step = r["steps"][i]
        assert r["ready"] is False and step["key"] == key and step["ok"] is False and step["hint"] == hint
        assert [s["ok"] for s in r["steps"]].count(False) == 1
        env.ready()
    env.set_enabled(0)
    r = env.svc.readiness(env.h())
    assert r["steps"][7] == {"key": "bloggers", "ok": False, "label": LABELS[7], "hint": "请先添加博主"}
    # next_task：第一个不通过项的做法进 why，「还差一步：…」（online 在 next_task 里算通过）
    env.ready(wechat_running=0, page_ready=0, last_seen_at=0)
    env.store.update_helper(env.hid, page_ready=1)
    t = env.task()
    assert t["kind"] == "idle" and t["why"] == "还差一步：请打开电脑微信并登录"
    env.ready(wechat_version="4.2.0.52")
    assert env.task()["why"] == ("还差一步：当前是 4.2.0.52，4.2 起视频号改成本地小程序，注入不进去，"
                                 "请装 4.1 并关闭自动更新")
    env.ready(cert_trusted=-1)                   # 旧小助手：证书一项没报过
    assert env.task()["why"] == "还差一步：小助手版本太旧，不会报告这一项：请在平台下载新版小助手"
    env.ready()                                  # 博主停用
    assert env.task()["why"] == "还差一步：请先添加博主"
    env.set_enabled(1)
    env.ready(last_seen_at=0)
    assert env.task()["kind"] == "scan"          # 请求本身证明在线


def test_version_must_be_41(env):
    env.ready()
    assert env.svc.readiness(env.h())["steps"][3]["ok"] is True
    env.ready(wechat_version="4.2.0.52")
    assert env.svc.readiness(env.h())["steps"][3]["ok"] is False
    env.ready(wechat_version="")
    s = env.svc.readiness(env.h())["steps"][3]
    assert s["ok"] is False and "当前是 未知，" in s["hint"]
    env.ready(wechat_version="4.10.1")
    assert env.svc.readiness(env.h())["steps"][3]["ok"] is False        # 不是 4.1. 开头


def test_heartbeat_stores_env(env):
    hb = env.svc.heartbeat(env.h(), {"page_ready": True, "wechat_running": True, "wechat_version": "v" * 100,
                                     "self_username": "u" * 300})
    row = env.h()
    assert row["wechat_running"] == 1 and row["wechat_version"] == "v" * 40 and row["self_username"] == "u" * 191
    assert set(hb) == {"limits", "paused_until", "pause_reason", "readiness"}
    assert hb["readiness"]["steps"][0]["ok"] is True                     # 刚报过心跳
    env.svc.heartbeat(env.h(), {"wechat_running": "", "wechat_version": None})
    row = env.h()
    assert row["wechat_running"] == 0 and row["wechat_version"] == "" and row["self_username"] == ""


def test_set_auto_not_yours(env):
    r = env.svc.set_auto(env.alice["id"], env.hid, True)
    assert env.h()["auto_enabled"] == 1 and r["auto_enabled"] is True and [s["key"] for s in r["steps"]] == KEYS
    r = env.svc.set_auto(env.alice["id"], env.hid, False)
    assert env.h()["auto_enabled"] == 0 and r["auto_enabled"] is False
    with pytest.raises(NotYours):
        env.svc.set_auto(env.bob["id"], env.hid, True)
    with pytest.raises(NotYours):
        env.svc.set_auto(env.alice["id"], 9999, True)
    env.svc.revoke(env.hid)
    with pytest.raises(NotYours):
        env.svc.set_auto(env.alice["id"], env.hid, True)
    assert env.h()["auto_enabled"] == 0


def test_empty_query_search_allowed(env):
    env.ready(auto_enabled=0)
    sid = env.svc.request_search(env.alice["id"], env.hid, "")
    assert env.svc.search_state(env.alice["id"], sid)["state"] == "waiting"
    sid2 = env.svc.request_search(env.alice["id"], env.hid, "   ")
    assert env.task() == {"kind": "search", "search_id": sid, "query": ""}
    assert env.task()["search_id"] == sid2
