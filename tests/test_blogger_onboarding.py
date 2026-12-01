"""评论博主：开通自动评论的步骤条（onboarding）和新的就绪检查。假时钟，不连网。"""
import random
import sqlite3
import time

import pytest

from sph_reply import auth, config
from sph_reply.blogger_service import BloggerService
from sph_reply.blogger_store import BloggerStore
from sph_reply.store import Storage
from sph_reply.users import UserService
from test_web_bloggers import ENV, World, beat

NOON = int(time.mktime((2027, 1, 15, 14, 0, 0, 0, 0, -1)))
KEYS = ["download", "pair", "cert", "start", "wechat", "page", "bloggers", "auto"]
FULL = dict(wechat_running=1, wechat_version="4.1.13.65", self_username="v2_me", page_ready=1,
            cert_trusted=1, comment_ready=1)


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT", {"n": 2 ** 8, "r": 8, "p": 1})


class Env:
    def __init__(self):
        self.now = NOON
        self.st = Storage.sqlite()
        self.users = UserService(self.st, clock=lambda: self.now)
        self.alice = self.users.add_user("alice", "alice-pass-1")["id"]
        self.store = BloggerStore(self.st.db)
        self.svc = BloggerService(self.store, dict(config.DEFAULTS["blogger"]), completer=lambda: None,
                                  clock=lambda: self.now, rng=random.Random(0))

    def pair(self, version="0.1.0"):
        started = self.svc.start_pairing(self.alice, "电脑")
        self.svc.pair(started["code"], "PC", version)
        return started["helper_id"]

    def set(self, hid, **fields):
        self.store.update_helper(hid, **fields)

    def onboarding(self, latest=None):
        return self.svc.onboarding(self.alice, latest)

    def states(self, latest=None):
        return {s["key"]: s["state"] for s in self.onboarding(latest)["steps"]}


@pytest.fixture
def env():
    e = Env()
    yield e
    e.st.close()


def test_no_computer_all_todo_current_is_download(env):
    o = env.onboarding()
    assert [s["key"] for s in o["steps"]] == KEYS
    assert [s["label"] for s in o["steps"]] == ["下载小助手", "添加电脑并配对", "准备环境（信任证书）", "启动小助手",
                                                "电脑微信 4.1.x", "打开视频号和评论区", "添加博主", "打开自动评论"]
    assert all(s["state"] == "todo" for s in o["steps"])
    assert o["current"] == "download" and o["helper_id"] is None and o["helper_name"] == ""
    assert o["done"] == 0 and o["total"] == 8 and o["all_done"] is False and o["update"] is None


def test_paired_offline_only_first_two_ok(env):
    hid = env.pair()
    env.set(hid, last_seen_at=env.now - 1000, **FULL)
    s = env.states()
    assert s["download"] == s["pair"] == "ok"
    assert all(s[k] == "todo" for k in ("cert", "start", "wechat", "page"))
    assert s["bloggers"] == "todo" and s["auto"] == "todo"
    o = env.onboarding()
    assert o["helper_id"] == hid and o["done"] == 2 and o["current"] == "cert"


def test_just_paired_without_heartbeat_is_not_old_helper(env):
    """配对不算心跳：刚配对、还没发过心跳时，不能误报「小助手版本太旧」。"""
    hid = env.pair()
    row = env.store.get_helper(hid)
    assert int(row["last_seen_at"]) == 0
    st = {s["key"]: s for s in env.onboarding()["steps"]}
    assert st["cert"]["state"] != "fail" and st["cert"]["reason"] != "old_helper"
    assert st["page"]["reason"] != "old_helper"
    assert "版本太旧" not in st["cert"]["hint"]
    assert st["download"]["state"] == st["pair"]["state"] == "ok"
    r = env.svc.readiness(row)
    assert all("版本太旧" not in s["hint"] for s in r["steps"])


def test_current_step_hints_walk_the_user_forward(env):
    """每个「当前步」都要告诉用户下一步做什么：下载后去添加电脑；离线的第 3 步按是否信任过证书区分。"""
    o = env.onboarding()                                              # 没有电脑：当前步是下载
    cur = {s["key"]: s for s in o["steps"]}[o["current"]]
    assert o["current"] == "download" and "添加电脑" in cur["hint"] and "配对.cmd" in cur["hint"]
    hid = env.pair()
    env.set(hid, last_seen_at=env.now - 1000, cert_trusted=-1)       # 离线，证书从没报过
    st = {s["key"]: s for s in env.onboarding()["steps"]}
    assert env.onboarding()["current"] == "cert"
    assert "准备环境.cmd" in st["cert"]["hint"] and "点「是」" in st["cert"]["hint"] and "启动小助手.cmd" in st["cert"]["hint"]
    env.set(hid, cert_trusted=0)
    assert "准备环境.cmd" in {s["key"]: s for s in env.onboarding()["steps"]}["cert"]["hint"]
    env.set(hid, cert_trusted=1)                                      # 以前信任过：只要再启动
    hint = {s["key"]: s for s in env.onboarding()["steps"]}["cert"]["hint"]
    assert "启动小助手.cmd" in hint and "窗口保持开着" in hint and "准备环境.cmd" not in hint


def test_page_step_hint_says_to_reopen_old_windows(env):
    hid = env.pair()
    env.set(hid, last_seen_at=env.now, **{**FULL, "page_ready": 0})
    page = {s["key"]: s for s in env.onboarding()["steps"]}["page"]
    assert page["state"] == "fail" and "启动前就开着的视频号窗口要关掉重开" in page["hint"]


def test_online_cert_hint_mentions_clicking_yes(env):
    hid = env.pair()
    env.svc.heartbeat(env.store.get_helper(hid), {**ENV, "cert_trusted": False, "comment_ready": True})
    st = {s["key"]: s for s in env.onboarding()["steps"]}
    assert st["cert"]["state"] == "fail" and "准备环境.cmd" in st["cert"]["hint"] and "点「是」" in st["cert"]["hint"]


def test_online_steps_follow_heartbeat(env):
    hid = env.pair()
    env.svc.heartbeat(env.store.get_helper(hid), {**ENV, "cert_trusted": False, "comment_ready": True})
    o = env.onboarding()
    st = {s["key"]: s for s in o["steps"]}
    assert st["start"]["state"] == "ok" and st["cert"]["state"] == "fail" and st["cert"]["hint"]
    assert st["wechat"]["state"] == "ok" and st["page"]["state"] == "ok"
    assert o["current"] == "cert"
    env.svc.heartbeat(env.store.get_helper(hid), {**ENV, "cert_trusted": True, "comment_ready": True})
    assert env.states()["cert"] == "ok"
    env.set(hid, wechat_version="4.2.0.52")
    st = {s["key"]: s for s in env.onboarding()["steps"]}
    assert st["wechat"]["state"] == "fail" and "4.2.0.52" in st["wechat"]["hint"]
    assert st["wechat"]["reason"] == "wrong_version" and st["cert"]["reason"] == ""
    env.set(hid, wechat_version="4.1.13.65", wechat_running=0)
    assert env.states()["wechat"] == "fail"
    assert {s["key"]: s for s in env.onboarding()["steps"]}["wechat"]["reason"] == "not_running"
    env.set(hid, wechat_running=1)
    assert {s["key"]: s for s in env.onboarding()["steps"]}["wechat"]["reason"] == ""


def test_old_helper_without_new_fields_is_told_to_update(env):
    hid = env.pair()
    env.set(hid, auto_enabled=1)
    old = {k: v for k, v in ENV.items() if k not in ("cert_trusted", "comment_ready")}
    env.svc.heartbeat(env.store.get_helper(hid), old)                # 旧小助手：不带新字段
    row = env.store.get_helper(hid)
    assert row["cert_trusted"] == -1 and row["comment_ready"] == -1
    env.store.add_blogger(env.alice, hid, "v2_b", "老张", NOON - 100)
    st = {s["key"]: s for s in env.onboarding()["steps"]}
    assert st["cert"]["state"] == "fail" and "版本太旧" in st["cert"]["hint"]
    assert st["page"]["state"] == "fail" and "版本太旧" in st["page"]["hint"]
    assert st["cert"]["reason"] == "old_helper" and st["page"]["reason"] == "old_helper"
    r = env.svc.readiness(row, online=True)
    assert r["ready"] is False
    assert env.svc.next_task(row)["kind"] == "idle"                  # 不派任务
    # 心跳带上之后就好了
    env.svc.heartbeat(row, {**ENV, "cert_trusted": True, "comment_ready": True})
    assert env.svc.readiness(env.store.get_helper(hid), online=True)["ready"] is True


def test_heartbeat_three_state(env):
    hid = env.pair()
    env.svc.heartbeat(env.store.get_helper(hid), {"cert_trusted": True, "comment_ready": False})
    row = env.store.get_helper(hid)
    assert row["cert_trusted"] == 1 and row["comment_ready"] == 0
    env.svc.heartbeat(row, {"cert_trusted": None})
    row = env.store.get_helper(hid)
    assert row["cert_trusted"] == -1 and row["comment_ready"] == -1


def test_readiness_has_eight_steps(env):
    hid = env.pair()
    env.set(hid, last_seen_at=env.now, **FULL)
    r = env.svc.readiness(env.store.get_helper(hid))
    assert [s["key"] for s in r["steps"]] == ["online", "cert", "wechat", "version", "page", "identity", "comment",
                                              "bloggers"]
    assert r["steps"][1]["label"] == "证书已信任" and r["steps"][6]["label"] == "评论区已打开"
    env.set(hid, cert_trusted=0)
    assert env.svc.readiness(env.store.get_helper(hid))["ready"] is False
    env.set(hid, cert_trusted=1, comment_ready=0)
    assert env.svc.readiness(env.store.get_helper(hid))["ready"] is False


def test_page_needs_comment_area(env):
    hid = env.pair()
    env.set(hid, last_seen_at=env.now, **{**FULL, "comment_ready": 0})
    st = {s["key"]: s for s in env.onboarding()["steps"]}
    assert st["page"]["state"] == "fail" and "评论区" in st["page"]["hint"]
    env.set(hid, comment_ready=1, self_username="")
    assert env.states()["page"] == "fail"
    env.set(hid, self_username="v2_me", page_ready=0)
    assert env.states()["page"] == "fail"


def test_onboarding_prefers_online_then_most_passed_then_latest(env):
    a, b, c = env.pair(), env.pair(), env.pair()
    # a：离线但通过项最多；b、c 在线，c 通过项更多 -> c
    env.set(a, last_seen_at=env.now - 1000, auto_enabled=1, **FULL)
    env.store.add_blogger(env.alice, a, "v2_b", "老张", NOON - 100)
    env.set(b, last_seen_at=env.now - 5, **{**FULL, "cert_trusted": 0})
    env.set(c, last_seen_at=env.now - 30, **FULL)
    assert env.onboarding()["helper_id"] == c
    # b、c 通过项一样多（都在线）-> 最近有心跳的
    env.set(b, cert_trusted=1)
    assert env.onboarding()["helper_id"] == b
    # 都离线：通过项最多的（a 有博主和自动评论）
    for h in (a, b, c):
        env.set(h, last_seen_at=env.now - 1000)
    assert env.onboarding()["helper_id"] == a
    # 通过项也一样 -> last_seen_at 最大
    env.store.update_helper(a, auto_enabled=0)
    env.st.db.execute(f"UPDATE {env.st.db.t('bloggers')} SET enabled = 0")
    env.set(b, last_seen_at=env.now - 500)
    assert env.onboarding()["helper_id"] == b


def test_pending_helper_is_not_a_computer(env):
    env.svc.start_pairing(env.alice, "还没配对")
    o = env.onboarding()
    assert o["helper_id"] is None and o["steps"][0]["state"] == "todo"


def test_admin_onboarding_uses_only_own_computers(tmp_path):
    w = World(tmp_path)
    try:
        alice = w.client("alice")
        hid, bearer = w.pair(alice)
        beat(w.client(), bearer, cert_trusted=True, comment_ready=True, version="20261113-h5")
        boss = w.client("boss")
        ov = boss.get("/api/bloggers/overview").json()
        assert [h["id"] for h in ov["helpers"]] == [hid]                  # 管理员看得到 alice 的电脑
        assert ov["onboarding"]["helper_id"] is None and ov["onboarding"]["current"] == "download"
        mine = alice.get("/api/bloggers/overview").json()
        assert mine["onboarding"]["helper_id"] == hid and mine["onboarding"]["done"] >= 5
        assert mine["helpers"][0]["version"] == "20261113-h5"
        assert mine["downloads"] == []
    finally:
        w.storage.close()


def test_update_hint_only_for_comparable_versions(env):
    hid = env.pair("20261113-h4")
    assert env.onboarding("20261113-h5")["update"] == {"current": "20261113-h4", "latest": "20261113-h5"}
    assert env.onboarding("20261113-h4")["update"] is None
    assert env.onboarding("20261113-h3")["update"] is None
    assert env.onboarding(None)["update"] is None
    assert env.onboarding("dev")["update"] is None
    env.set(hid, version="0.1.0")
    assert env.onboarding("20261113-h5")["update"] is None


def test_all_done(env):
    hid = env.pair()
    env.set(hid, last_seen_at=env.now, auto_enabled=1, **FULL)
    env.store.add_blogger(env.alice, hid, "v2_b", "老张", NOON - 100)
    o = env.onboarding()
    assert o["all_done"] is True and o["current"] is None and o["done"] == 8
    assert all(s["state"] == "ok" for s in o["steps"])


def test_old_helpers_table_gets_default_minus_one(tmp_path):
    """旧库的 helpers 表没有两个新栏位：升级后已有的行补成 -1。"""
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE helpers (id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,"
                " name TEXT NOT NULL DEFAULT '', token_hash TEXT, status TEXT NOT NULL DEFAULT 'pending',"
                " auto_enabled INTEGER NOT NULL DEFAULT 0, wechat_running INTEGER NOT NULL DEFAULT 0,"
                " wechat_version TEXT NOT NULL DEFAULT '', self_username TEXT NOT NULL DEFAULT '')")
    old.execute("INSERT INTO helpers (owner_id, name, status) VALUES (1, '旧电脑', 'active')")
    old.commit()
    old.close()
    st = Storage.sqlite(path)
    try:
        row = BloggerStore(st.db).get_helper(1)
        assert row["cert_trusted"] == -1 and row["comment_ready"] == -1 and row["name"] == "旧电脑"
        assert row["install_dir"] == ""                                 # 小助手位置：旧库自动补上，留空
    finally:
        st.close()


def test_heartbeat_writes_install_dir_only_when_it_changes(env, monkeypatch):
    """8b 次要 1：心跳每 30 秒一次，install_dir 没变就不放进 UPDATE（不重写这一栏）；变了才写，空值不写。"""
    hid = env.pair()
    sent = []
    real = env.store.update_helper

    def spy(helper_id, **fields):
        sent.append(dict(fields))
        return real(helper_id, **fields)
    monkeypatch.setattr(env.store, "update_helper", spy)

    env.svc.heartbeat(env.store.get_helper(hid), {**ENV, "install_dir": "D:\\工具\\sph-helper"})
    assert sent[-1]["install_dir"] == "D:\\工具\\sph-helper"
    for _ in range(3):                                                 # 同一个位置：不再写这一栏
        env.svc.heartbeat(env.store.get_helper(hid), {**ENV, "install_dir": "  D:\\工具\\sph-helper "})
        assert "install_dir" not in sent[-1] and "last_seen_at" in sent[-1]
    env.svc.heartbeat(env.store.get_helper(hid), {**ENV, "install_dir": ""})
    assert "install_dir" not in sent[-1]
    env.svc.heartbeat(env.store.get_helper(hid), {**ENV, "install_dir": "E:\\sph-helper"})
    assert sent[-1]["install_dir"] == "E:\\sph-helper"
    assert env.store.get_helper(hid)["install_dir"] == "E:\\sph-helper"
