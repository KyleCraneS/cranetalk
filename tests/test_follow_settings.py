"""新视频跟进：按博主的看主页间隔，以及「看主页间隔」「新视频跟进时长」两个设置的接口。"""
import pytest

from sph_reply.blogger_service import MIN_SCAN_MINUTES
from test_blogger_material import Env
from test_web_bloggers import H, NOON, World, ready_helper

BAD_SCAN = "「看主页间隔」要填 15 到 1440 的整数"
BAD_FOLLOW = "「新视频跟进时长」要填 0 到 72 的整数"


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.st.close()


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    yield world
    world.manager.stop()
    world.storage.close()


def dispatch_scan(env):
    env.store.update_blogger(env.blogger, next_scan_at=0)
    assert env.next()["kind"] == "scan"
    return env.store.get_blogger(env.blogger)["next_scan_at"] - env.now


def test_scan_interval_uses_blogger_value(env):
    env.store.update_blogger(env.blogger, scan_minutes=20)
    assert 1200 <= dispatch_scan(env) <= 1800


def test_scan_interval_null_uses_platform(env):
    env.cfg["scan_minutes"] = 45
    env.store.update_blogger(env.blogger, scan_minutes=None)
    assert 2700 <= dispatch_scan(env) <= 3300


def test_scan_interval_floor_15(env):
    env.store.update_blogger(env.blogger, scan_minutes=5)
    assert env.svc.scan_interval(env.store.get_blogger(env.blogger)) == MIN_SCAN_MINUTES == 15
    env.cfg["scan_minutes"] = 3
    assert env.svc.scan_interval({"scan_minutes": None}) == 15
    assert env.svc.scan_interval({"scan_minutes": 30}) == 30


def test_patch_scan_minutes_validates(w):
    alice = w.client("alice")
    _hid, _bearer, bid = ready_helper(w, alice)
    r = alice.patch(f"/api/bloggers/{bid}", json={"scan_minutes": 14}, headers=H)
    assert r.status_code == 400 and BAD_SCAN in r.text
    for bad in (True, "20", 1.5):
        assert alice.patch(f"/api/bloggers/{bid}", json={"scan_minutes": bad}, headers=H).status_code == 400
    assert w.store.get_blogger(bid)["scan_minutes"] is None
    assert alice.patch(f"/api/bloggers/{bid}", json={"scan_minutes": 15}, headers=H).status_code == 200
    assert w.store.get_blogger(bid)["scan_minutes"] == 15
    r = alice.patch(f"/api/bloggers/{bid}", json={"scan_minutes": 1441}, headers=H)     # 上限一天
    assert r.status_code == 400 and BAD_SCAN in r.text
    assert w.store.get_blogger(bid)["scan_minutes"] == 15
    assert alice.patch(f"/api/bloggers/{bid}", json={"scan_minutes": 1440}, headers=H).status_code == 200
    assert w.store.get_blogger(bid)["scan_minutes"] == 1440


def test_patch_follow_hours_validates(w):
    alice = w.client("alice")
    _hid, _bearer, bid = ready_helper(w, alice)
    for bad in (73, -1):
        r = alice.patch(f"/api/bloggers/{bid}", json={"follow_hours": bad}, headers=H)
        assert r.status_code == 400 and BAD_FOLLOW in r.text
    assert w.store.get_blogger(bid)["follow_hours"] == 2
    for ok in (0, 72):
        assert alice.patch(f"/api/bloggers/{bid}", json={"follow_hours": ok}, headers=H).status_code == 200
        assert w.store.get_blogger(bid)["follow_hours"] == ok


def test_patch_scan_minutes_pulls_next_scan_earlier(w):
    alice = w.client("alice")
    _hid, _bearer, bid = ready_helper(w, alice)
    w.store.update_blogger(bid, last_scan_at=NOON - 1000, next_scan_at=NOON + 2000)
    assert alice.patch(f"/api/bloggers/{bid}", json={"scan_minutes": 15}, headers=H).status_code == 200
    assert w.store.get_blogger(bid)["next_scan_at"] == max(NOON, NOON - 1000 + 900) == NOON
    # 调大：不往后推
    w.store.update_blogger(bid, next_scan_at=NOON + 2000)
    assert alice.patch(f"/api/bloggers/{bid}", json={"scan_minutes": 120}, headers=H).status_code == 200
    assert w.store.get_blogger(bid)["next_scan_at"] == NOON + 2000
    # 新间隔算出来的时间还在以后：提前到那个时间，不是立刻
    w.store.update_blogger(bid, last_scan_at=NOON - 100, next_scan_at=NOON + 5000)
    assert alice.patch(f"/api/bloggers/{bid}", json={"scan_minutes": 30}, headers=H).status_code == 200
    assert w.store.get_blogger(bid)["next_scan_at"] == NOON - 100 + 1800


def test_patch_scan_minutes_and_backlog_take_the_smaller(w):
    alice = w.client("alice")
    _hid, _bearer, bid = ready_helper(w, alice)
    w.store.update_blogger(bid, last_scan_at=NOON - 100, next_scan_at=NOON + 5000)
    r = alice.patch(f"/api/bloggers/{bid}", json={"scan_minutes": 30, "backlog": 50}, headers=H)
    assert r.status_code == 200, r.text
    assert w.store.get_blogger(bid)["next_scan_at"] == NOON       # 改补旧视频要马上看一次主页，比 30 分钟更早


def test_patch_follow_hours_allowed_on_douyin(w):
    alice = w.client("alice")
    _hid, _bearer, bid = ready_helper(w, alice)
    w.storage.db.execute(f"UPDATE {w.storage.db.t('bloggers')} SET platform = 'douyin' WHERE id = ?", (bid,))
    r = alice.patch(f"/api/bloggers/{bid}", json={"follow_hours": 3}, headers=H)
    assert r.status_code == 200, r.text
    assert w.store.get_blogger(bid)["follow_hours"] == 3


def test_list_returns_follow_fields(w):
    alice = w.client("alice")
    _hid, _bearer, bid = ready_helper(w, alice)
    row = alice.get("/api/bloggers/overview").json()["bloggers"][0]
    assert row["scan_minutes"] is None and row["follow_hours"] == 2
    assert row["scan_minutes_default"] == max(15, int(w.service.cfg["scan_minutes"]))
    w.service.cfg["scan_minutes"] = 5                              # 平台配置比下限小：显示下限
    w.store.update_blogger(bid, scan_minutes=20, follow_hours=0)
    row = alice.get("/api/bloggers/overview").json()["bloggers"][0]
    assert (row["scan_minutes"], row["follow_hours"], row["scan_minutes_default"]) == (20, 0, 15)
