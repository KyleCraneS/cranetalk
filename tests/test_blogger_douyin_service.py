"""抖音服务器执行者的就绪检查、派任务范围。假时钟，不连网。"""
import random
import time

import pytest

from sph_reply import auth, config
from sph_reply.blogger_service import BloggerService
from sph_reply.blogger_store import BloggerStore
from sph_reply.store import Storage
from sph_reply.users import UserService

NOON = int(time.mktime((2027, 1, 15, 14, 0, 0, 0, 0, -1)))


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

    def server(self, **fields):
        hid = self.store.create_server_helper(self.alice, 7, "我的抖音号", self.now, config.DEFAULTS["blogger"])
        self.store.update_helper(hid, last_seen_at=self.now, **fields)
        return hid

    def helper(self, hid):
        return self.store.get_helper(hid)


@pytest.fixture
def env():
    e = Env()
    yield e
    e.st.close()


def keys(ready):
    return [s["key"] for s in ready["steps"]]


def test_server_helper_readiness_steps_keys(env):
    hid = env.server()
    assert keys(env.svc.readiness(env.helper(hid))) == ["online", "login", "browser", "captcha", "bloggers"]


def test_server_helper_ready_when_all_ok(env):
    hid = env.server(wechat_running=1, cert_trusted=1, comment_ready=1)
    env.store.add_blogger(env.alice, hid, "MS4wLjABAAAA", "", env.now, platform="douyin")
    ready = env.svc.readiness(env.helper(hid))
    assert ready["ready"] is True


def test_server_helper_not_ready_when_captcha(env):
    hid = env.server(wechat_running=1, cert_trusted=1, comment_ready=0)
    env.store.add_blogger(env.alice, hid, "MS4wLjABAAAA", "", env.now, platform="douyin")
    ready = env.svc.readiness(env.helper(hid))
    assert ready["ready"] is False
    bad = [s for s in ready["steps"] if not s["ok"]]
    assert [s["key"] for s in bad] == ["captcha"] and "人工" in bad[0]["hint"]


def test_server_helper_not_ready_when_login_lost(env):
    hid = env.server(wechat_running=1, cert_trusted=0, comment_ready=1)
    first = next(s for s in env.svc.readiness(env.helper(hid))["steps"] if not s["ok"] and s["key"] == "login")
    assert "扫码" in first["hint"]


def test_fresh_server_helper_is_ready_and_gets_its_first_task(env):
    """刚建出来（登录、验证码还没检查过，默认 -1）的执行者就绪，第一次轮询就能领到扫描任务，不会先有鸡还是先有蛋。"""
    hid = env.store.create_server_helper(env.alice, 7, "我的抖音号", env.now, config.DEFAULTS["blogger"])
    env.store.update_helper(hid, last_seen_at=env.now, auto_enabled=1)
    bid = env.store.add_blogger(env.alice, hid, "MS4wLjABAAAA", "", env.now, platform="douyin")
    h = env.helper(hid)
    assert (h["cert_trusted"], h["comment_ready"], h["wechat_running"]) == (-1, -1, 1)
    assert env.svc.readiness(h)["ready"] is True
    assert env.svc.next_task(h, frozenset())["kind"] == "scan"
    assert env.store.get_blogger(bid)["last_scan_at"] == 0


def test_reset_server_state_clears_pause_and_failure_flags(env):
    hid = env.server(wechat_running=1, cert_trusted=0, comment_ready=0, paused_until=env.now + 86400, pause_reason="验证码")
    env.svc.reset_server_state(hid)
    h = env.helper(hid)
    assert (h["cert_trusted"], h["comment_ready"], int(h["paused_until"]), h["pause_reason"]) == (-1, -1, 0, "")


def test_server_helper_limits_are_the_douyin_defaults_not_the_wechat_ones(env):
    hid = env.store.create_server_helper(env.alice, 7, "x", env.now, config.DEFAULTS["blogger"])
    h = env.helper(hid)
    assert (h["per_day"], h["per_hour"], h["gap_min_sec"], h["gap_max_sec"]) == (10, 3, 300, 900)
    assert h["material_per_hour"] == 10                              # 每个素材要在页面里待一会儿：每小时 10 个
    assert config.DEFAULTS["blogger"]["per_day"] != 10             # 视频号默认值不是这个
    assert config.DEFAULTS["blogger"]["material_per_hour"] != 10


def test_one_active_server_helper_per_account(env):
    from sph_reply.db import DatabaseError
    first = env.store.create_server_helper(env.alice, 7, "甲", env.now, config.DEFAULTS["blogger"])
    with pytest.raises(DatabaseError):                              # 连点两下：数据库的唯一索引挡住第二台
        env.store.create_server_helper(env.alice, 7, "乙", env.now, config.DEFAULTS["blogger"])
    env.store.update_helper(first, status="revoked")                # 停用之后可以重新建
    assert env.store.create_server_helper(env.alice, 7, "丙", env.now, config.DEFAULTS["blogger"])
    env.store.create_server_helper(env.alice, 8, "别的号", env.now, config.DEFAULTS["blogger"])


def test_server_helpers_do_not_count_toward_the_three_computers(env):
    for aid in (1, 2, 3, 4):
        env.store.create_server_helper(env.alice, aid, f"号{aid}", env.now, config.DEFAULTS["blogger"])
    assert env.store.count_live_helpers(env.alice) == 0
    for _ in range(3):
        started = env.svc.start_pairing(env.alice, "电脑")
        env.svc.pair(started["code"], "PC", "0.1.0")
    assert env.store.count_live_helpers(env.alice) == 3


def test_add_blogger_can_set_reply_share_at_insert(env):
    hid = env.server()
    bid = env.store.add_blogger(env.alice, hid, "MS4wLjABAAAA", "", env.now, platform="douyin", reply_share=0)
    assert env.store.get_blogger(bid)["reply_share"] == 0
    other = env.store.add_blogger(env.alice, hid, "MS4wLjABAAAB", "", env.now, platform="douyin")
    assert env.store.get_blogger(other)["reply_share"] == 50           # 不给就是库里的默认值


def test_set_server_state_writes_three_flags(env):
    hid = env.server()
    env.svc.set_server_state(hid, login=True, captcha=False, browser=True)
    h = env.helper(hid)
    assert (h["cert_trusted"], h["comment_ready"], h["wechat_running"]) == (1, 0, 1)
    env.svc.set_server_state(hid, login=False)          # 没给的不动
    h = env.helper(hid)
    assert (h["cert_trusted"], h["comment_ready"], h["wechat_running"]) == (0, 0, 1)


def test_next_task_never_search_for_server_and_material_only_when_the_client_declares_it(env):
    hid = env.server(wechat_running=1, cert_trusted=1, comment_ready=1, auto_enabled=1)
    bid = env.store.add_blogger(env.alice, hid, "MS4wLjABAAAA", "", env.now, platform="douyin")
    env.svc.request_search(env.alice, hid, "某人")
    task = env.svc.next_task(env.helper(hid), frozenset())          # 客户端没有 collect_material：不声明
    assert task["kind"] == "scan" and task["blogger_id"] == bid
    assert env.store.get_helper(hid)["material_cap"] == 0
    env.svc.next_task(env.helper(hid), frozenset({"material"}))     # 声明了：记下能收素材，写稿才会等素材
    assert env.store.get_helper(hid)["material_cap"] == 1


def test_wechat_helper_readiness_unchanged(env):
    started = env.svc.start_pairing(env.alice, "电脑")
    env.svc.pair(started["code"], "PC", "0.1.0")
    ready = env.svc.readiness(env.helper(started["helper_id"]))
    assert keys(ready) == ["online", "cert", "wechat", "version", "page", "identity", "comment", "bloggers"]


def test_onboarding_ignores_server_helpers(env):
    env.server()
    assert env.svc.onboarding(env.alice, None)["helper_id"] is None
