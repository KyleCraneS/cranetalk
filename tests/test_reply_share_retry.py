"""评论博主回复比例 100（只回复别人的评论）：失败的一级评论点「重发」/「全部重发」时不改成 approved（派发端不派，
会一直停在排队中），改成退回重写（同 reset_unsent_of_blogger 对主行的处理，原因 REPLY_ALL_RESET）。
兄弟行（kind='reply'）、比例低于 100 的博主照旧改成 approved。只用 SQLite、假对象。"""
import pytest

from sph_reply.blogger_service import REPLY_ALL_RESET, REREAD_HELPER
from sph_reply.db import DatabaseError
from sph_reply.service import UNCONFIRMED
from test_blogger_material import NOON, cheap_scrypt  # noqa: F401  (autouse fixture)
from test_reply_share_reset import _t, add, env_web, get, video  # noqa: F401  (env_web 是 fixture)
from test_web_bloggers import H

URL_ALL = "/api/blog-comments/retry-all"


def share(w, n):
    w.store.update_blogger(w.bid, reply_share=n)


def failed(w, oid, *, kind="comment", slot=0, reason="发送失败：网络", vid=None):
    target = {"target": "c9", "nick": "人9"} if kind == "reply" else {}
    return add(w, vid or video(w, oid), "failed", kind=kind, slot=slot, reason=reason, approved_by=w.alice,
               send_now_at=NOON, **target)


def retry(w, cid, **body):
    return w.web.post(f"/api/blog-comments/{cid}/retry", json=body, headers=H)


def assert_rewritten(w, cid):
    c = get(w, cid)
    assert (c["status"], c["reason"], c["kind"], c["content"]) == ("pending", REPLY_ALL_RESET, "comment", "")
    assert (c["reply_comment_id"], c["reply_nickname"], c["reply_content"]) == ("", "", "")
    assert (c["approved_by"], c["send_now_at"], c["claimed_at"]) == (None, 0, 0)


def assert_requeued(w, cid):
    c = get(w, cid)
    assert (c["status"], c["reason"], c["send_now_at"]) == ("approved", "", 0)


# ---- 单条重发 ----

def test_retry_share_all_comment_rewrites(env_web):
    w = env_web
    share(w, 100)
    cid = failed(w, "o1")
    r = retry(w, cid)
    assert r.status_code == 200 and r.json() == {"id": cid, "status": "pending", "rewritten": True}, r.text
    assert_rewritten(w, cid)
    assert retry(w, cid).status_code == 400                       # 已经不是失败


def test_retry_share_all_comment_then_tick_writes_reply(env_web):
    w = env_web
    w.store.update_helper(w.hid, version="20261116-h11")           # 能回复的小助手版本
    share(w, 100)
    cid = failed(w, "o1")
    assert retry(w, cid).json()["status"] == "pending"
    w.service.tick()
    c = get(w, cid)
    assert c["status"] in ("drafted", "approved") and c["kind"] == "reply" and c["reply_comment_id"], dict(c)


def test_retry_share_all_unconfirmed_still_needs_confirm(env_web):
    w = env_web
    share(w, 100)
    cid = failed(w, "o1", reason=f"{UNCONFIRMED}：小助手 10 分钟没有回报")
    r = retry(w, cid)
    assert r.status_code == 409 and r.json()["needs_confirm"] is True
    assert retry(w, cid, confirm=False).status_code == 409
    assert get(w, cid)["status"] == "failed"
    r = retry(w, cid, confirm=True)
    assert r.json() == {"id": cid, "status": "pending", "rewritten": True}
    assert_rewritten(w, cid)


def test_retry_share_all_risk_still_needs_confirm(env_web):
    w = env_web
    share(w, 100)
    cid = failed(w, "o1", reason="风控：请稍后再试")
    assert retry(w, cid).status_code == 409
    assert get(w, cid)["status"] == "failed"
    assert retry(w, cid, confirm=True).json()["rewritten"] is True
    assert_rewritten(w, cid)


def test_retry_below_all_and_sibling_stay_approved(env_web):
    w = env_web
    share(w, 50)
    half = failed(w, "o1")
    assert retry(w, half).json() == {"id": half, "status": "approved"}
    assert_requeued(w, half)
    share(w, 100)
    vid = video(w, "o2")
    add(w, vid, "sent", kind="reply", target="c1", nick="人1")
    sib = failed(w, "", kind="reply", slot=1, vid=vid)
    assert retry(w, sib).json() == {"id": sib, "status": "approved"}
    assert_requeued(w, sib)
    assert get(w, sib)["reply_comment_id"] == "c9"                # 兄弟行目标不动


def test_retry_rewrite_conflict_falls_back_per_row(env_web, monkeypatch):
    """写入撞 DatabaseError：照「整批 → 逐行」接住，撞的那一行记跳过，不裸 500。"""
    w = env_web
    share(w, 100)
    cid = failed(w, "o1")
    real = w.store.db.execute

    def flaky(sql, params=()):
        if "SET status = 'pending'" in sql:
            raise DatabaseError("模拟撞唯一键")
        return real(sql, params)
    monkeypatch.setattr(w.store.db, "execute", flaky)
    r = retry(w, cid)
    assert r.status_code == 200 and r.json()["status"] == "skipped", r.text
    assert (get(w, cid)["status"], get(w, cid)["reason"]) == ("skipped", REPLY_ALL_RESET)


# ---- 全部重发 ----

def _mixed(w):
    w.store.update_helper(w.hid, version=REREAD_HELPER)
    share(w, 100)
    rows = {"all_comment": failed(w, "a"), "all_comment2": failed(w, "b"),
            "all_unsure": failed(w, "u", reason=f"{UNCONFIRMED}：超时"),
            "all_risk": failed(w, "k", reason="风控：请稍后再试")}
    vid = video(w, "s")
    add(w, vid, "sent", kind="reply", target="c1", nick="人1")
    rows["all_sibling"] = failed(w, "", kind="reply", slot=1, vid=vid)
    bid2 = w.web.post("/api/bloggers", json={"helper_id": w.hid, "finder_username": "v2_half", "nickname": "乙"},
                      headers=H).json()["id"]
    w.store.update_blogger(bid2, reply_share=50)
    vid2 = w.store.add_video(bid2, "h", NOON, "n-h", "文案", NOON)
    rows["half_comment"] = add(w, vid2, "failed", reason="发送失败", blogger=bid2)
    return rows


def test_retry_all_mixed(env_web):
    w = env_web
    rows = _mixed(w)
    r = w.web.post(URL_ALL, json={}, headers=H)
    assert r.json() == {"count": 2, "unconfirmed": 2, "blind": 0, "rewritten": 2}, r.text
    for k in ("all_comment", "all_comment2"):
        assert_rewritten(w, rows[k])
    for k in ("all_sibling", "half_comment"):
        assert_requeued(w, rows[k])
    for k in ("all_unsure", "all_risk"):
        assert get(w, rows[k])["status"] == "failed"
    assert w.web.post(URL_ALL, json={}, headers=H).json() == {"count": 0, "unconfirmed": 2, "blind": 0, "rewritten": 0}


def test_retry_all_dry_run_counts_rewritten_without_changing(env_web):
    w = env_web
    rows = _mixed(w)
    before = {k: dict(get(w, c)) for k, c in rows.items()}
    r = w.web.post(URL_ALL, json={"dry_run": True}, headers=H)
    assert r.json() == {"count": 2, "unconfirmed": 2, "blind": 0, "rewritten": 2}, r.text
    assert {k: dict(get(w, c)) for k, c in rows.items()} == before


def test_retry_all_rewrite_conflict_falls_back_per_row(env_web, monkeypatch):
    w = env_web
    w.store.update_helper(w.hid, version=REREAD_HELPER)
    share(w, 100)
    a, b, c = failed(w, "a"), failed(w, "b"), failed(w, "c")
    real = w.store.db.execute

    def flaky(sql, params=()):
        if "SET status = 'pending'" in sql and (" WHERE id IN (" in sql or b in tuple(params)):
            raise DatabaseError("模拟撞唯一键")
        return real(sql, params)
    monkeypatch.setattr(w.store.db, "execute", flaky)
    r = w.web.post(URL_ALL, json={}, headers=H)
    assert r.status_code == 200 and r.json()["rewritten"] == 2, r.text
    assert_rewritten(w, a)
    assert_rewritten(w, c)
    assert (get(w, b)["status"], get(w, b)["reason"]) == ("skipped", REPLY_ALL_RESET)
