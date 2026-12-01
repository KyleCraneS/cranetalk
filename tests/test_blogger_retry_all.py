"""评论队列「失败与未确认」的「全部重发」：POST /api/blog-comments/retry-all。

规则：范围同「全部立即发送」；只动 failed；结果未确认、风控的跳过计 unconfirmed；
读取视频信息失败且电脑版本低于 REREAD_HELPER 的跳过计 blind；其余 → approved，approved_by 不改。
"""
import pytest

from sph_reply.blogger_service import READ_FAIL_REASON, REREAD_HELPER
from sph_reply.service import UNCONFIRMED
from test_engine_speed import SqlLog
from test_web_bloggers import NOON, H, World, cheap_scrypt, ready_helper  # noqa: F401  (cheap_scrypt 是 fixture)

URL = "/api/blog-comments/retry-all"


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    yield world
    world.storage.close()


def add(w, bid, hid, oid, status="failed", reason="发送失败：网络", owner=None, approved_by=None, send_now_at=0):
    vid = w.store.add_video(bid, oid, w.clock.now, "n-" + oid, "文案", w.clock.now - 60)
    cid = w.store.add_comment(owner or w.alice, bid, vid, hid, "写得真好", status, w.clock.now)
    w.storage.db.execute(
        f"UPDATE {w.storage.db.t('blog_comments')} SET reason = ?, approved_by = ?, send_now_at = ?, claimed_at = 77"
        f" WHERE id = ?", (reason, approved_by, send_now_at, cid))
    return cid


def row(w, cid):
    return w.store.get_comment(cid)


def test_plain_failures_requeue_and_keep_approved_by(w):
    alice = w.client("alice")
    hid, _b, bid = ready_helper(w, alice)
    w.store.update_helper(hid, version=REREAD_HELPER)
    a = add(w, bid, hid, "a")
    b = add(w, bid, hid, "b", approved_by=w.alice, send_now_at=5)
    r = alice.post(URL, json={}, headers=H)
    assert r.status_code == 200 and r.json() == {"count": 2, "unconfirmed": 0, "blind": 0, "rewritten": 0}
    for cid, who in ((a, None), (b, w.alice)):
        c = row(w, cid)
        assert c["status"] == "approved" and c["reason"] == "" and c["send_now_at"] == 0 and c["claimed_at"] == 0
        assert c["approved_by"] == who                                   # 不改
    assert alice.post(URL, headers=H).json() == {"count": 0, "unconfirmed": 0, "blind": 0, "rewritten": 0}   # body 可省


def test_unconfirmed_and_risk_are_skipped_and_counted(w):
    alice = w.client("alice")
    hid, _b, bid = ready_helper(w, alice)
    w.store.update_helper(hid, version=REREAD_HELPER)
    u = add(w, bid, hid, "u", reason=f"{UNCONFIRMED}：超时")
    k = add(w, bid, hid, "k", reason="风控：请稍后再试")
    ok = add(w, bid, hid, "ok", reason="这条没有风控：只是提到")                 # 不是开头：照常重发
    r = alice.post(URL, json={}, headers=H)
    assert r.json() == {"count": 1, "unconfirmed": 2, "blind": 0, "rewritten": 0}
    assert row(w, u)["status"] == "failed" and row(w, k)["status"] == "failed"
    assert row(w, ok)["status"] == "approved"


def test_read_failure_depends_on_the_helper_version(w):
    alice = w.client("alice")
    hid, _b, bid = ready_helper(w, alice)
    hid2, _b2 = w.pair(alice, ip="10.0.0.9")
    bid2 = alice.post("/api/bloggers", json={"helper_id": hid2, "finder_username": "v2_x", "nickname": "乙"},
                      headers=H).json()["id"]
    w.store.update_helper(hid, version="20261116-h9")
    w.store.update_helper(hid2, version=REREAD_HELPER)
    old = add(w, bid, hid, "old", reason=READ_FAIL_REASON + "：超时")
    new = add(w, bid2, hid2, "new", reason=READ_FAIL_REASON)
    r = alice.post(URL, json={}, headers=H)
    assert r.json() == {"count": 1, "unconfirmed": 0, "blind": 1, "rewritten": 0}
    assert row(w, old)["status"] == "failed" and row(w, old)["reason"].startswith(READ_FAIL_REASON)
    assert row(w, new)["status"] == "approved"


def test_empty_or_odd_version_counts_as_old(w):
    alice = w.client("alice")
    hid, _b, bid = ready_helper(w, alice)
    c1 = add(w, bid, hid, "c1", reason=READ_FAIL_REASON)
    w.store.update_helper(hid, version="乱写")
    c2 = add(w, bid, hid, "c2", reason=READ_FAIL_REASON)
    w.store.update_helper(hid, version="")
    r = alice.post(URL, json={}, headers=H)
    assert r.json() == {"count": 0, "unconfirmed": 0, "blind": 2, "rewritten": 0}
    assert row(w, c1)["status"] == row(w, c2)["status"] == "failed"
    w.store.update_helper(hid, version="20261117-h1")                         # 更新的版本：重发
    assert alice.post(URL, json={}, headers=H).json() == {"count": 2, "unconfirmed": 0, "blind": 0, "rewritten": 0}


def test_scope_member_own_admin_all(w):
    alice, bob, boss = w.client("alice"), w.client("bob"), w.client("boss")
    hid, _b, bid = ready_helper(w, alice)
    bhid, _bb = w.pair(bob, ip="10.0.0.2")
    bbid = bob.post("/api/bloggers", json={"helper_id": bhid, "finder_username": "v2_b", "nickname": "乙"},
                    headers=H).json()["id"]
    for h in (hid, bhid):
        w.store.update_helper(h, version=REREAD_HELPER)
    mine = add(w, bid, hid, "m")
    theirs = add(w, bbid, bhid, "t", owner=w.bob)
    add(w, bbid, bhid, "tu", owner=w.bob, reason=f"{UNCONFIRMED}：x")
    assert alice.post(URL, json={}, headers=H).json() == {"count": 1, "unconfirmed": 0, "blind": 0, "rewritten": 0}
    assert row(w, mine)["status"] == "approved" and row(w, theirs)["status"] == "failed"
    assert boss.post(URL, json={}, headers=H).json() == {"count": 1, "unconfirmed": 1, "blind": 0, "rewritten": 0}
    assert row(w, theirs)["status"] == "approved"


def test_dry_run_counts_without_changing(w):
    alice = w.client("alice")
    hid, _b, bid = ready_helper(w, alice)
    w.store.update_helper(hid, version=REREAD_HELPER)
    a = add(w, bid, hid, "a")
    add(w, bid, hid, "u", reason=f"{UNCONFIRMED}：x")
    r = alice.post(URL, json={"dry_run": True}, headers=H)
    assert r.json() == {"count": 1, "unconfirmed": 1, "blind": 0, "rewritten": 0}
    assert row(w, a)["status"] == "failed" and row(w, a)["reason"] == "发送失败：网络"
    assert alice.post(URL, json={}, headers=H).json()["count"] == 1


def test_other_statuses_untouched(w):
    alice = w.client("alice")
    hid, _b, bid = ready_helper(w, alice)
    w.store.update_helper(hid, version=REREAD_HELPER)
    others = {s: add(w, bid, hid, s, status=s, reason="") for s in ("sent", "approved", "pending", "drafted", "sending")}
    assert alice.post(URL, json={}, headers=H).json() == {"count": 0, "unconfirmed": 0, "blind": 0, "rewritten": 0}
    for s, cid in others.items():
        assert row(w, cid)["status"] == s


def test_many_rows_use_few_updates(w):
    alice = w.client("alice")
    hid, _b, bid = ready_helper(w, alice)
    w.store.update_helper(hid, version=REREAD_HELPER)
    ids = [add(w, bid, hid, f"x{i}") for i in range(450)]
    log = SqlLog(w.storage.db)
    r = alice.post(URL, json={}, headers=H)
    assert r.json() == {"count": 450, "unconfirmed": 0, "blind": 0, "rewritten": 0}
    updates = [s for s in log.sql if s.startswith("UPDATE") and "blog_comments" in s]
    assert 1 <= len(updates) <= 5, len(updates)
    assert all(row(w, i)["status"] == "approved" for i in ids[::50])


def test_route_is_not_taken_as_a_comment_id(w):
    alice = w.client("alice")
    r = alice.post(URL, json={"dry_run": True}, headers=H)
    assert r.status_code == 200 and set(r.json()) == {"count", "unconfirmed", "blind", "rewritten"}
    assert w.client().post(URL, json={}, headers=H).status_code == 401
