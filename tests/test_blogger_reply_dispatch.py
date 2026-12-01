"""评论多的视频改为回复热评：派任务、发送结果、热评不在了退回（平台）。"""
import json

import pytest

from sph_reply.blogger_service import (REPLY_GONE_PREFIX, REPLY_OLD_HELPER, REPLY_GONE, REPLY_REPICK, BLIND_NOTES,
                                       READ_FAIL_REASON)
from test_blogger_material import Env, NOON, REPLY, cheap_scrypt  # noqa: F401  (autouse fixture)
from test_blogger_reply_draft import cand
from test_web_bloggers import H, World, ready_helper

GONE = f"{REPLY_GONE_PREFIX}（页面里找不到这条评论）"


class AlwaysReply:
    """写稿时每次都抽中回复、挑第一条候选。"""
    def random(self):
        return 0.0

    def choice(self, seq):
        return seq[0]

    def uniform(self, a, b):
        return a


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.store.update_helper(e.helper["id"], version="20261116-h11")
    yield e
    e.st.close()


def sql(env, text, args=()):
    return env.st.db.execute(text.replace("{c}", env.st.db.t("blog_comments")).replace("{v}", env.st.db.t("blog_videos")),
                             args)


def reply_comment(env, oid="o1", status="approved", target="c2", nick="人2"):
    """一条已经写好的回复：返回 (视频 id, 评论 id)。"""
    vid = env.new_video(oid)
    cid = env.comment_of(vid)["id"]
    sql(env, "UPDATE {c} SET status = ?, content = ?, kind = 'reply', reply_comment_id = ?, reply_nickname = ?,"
             " reply_content = ? WHERE id = ?", (status, REPLY, target, nick, "第2条热评写得真好啊", cid))
    return vid, cid


def plain_comment(env, oid, status="approved"):
    vid = env.new_video(oid)
    cid = env.comment_of(vid)["id"]
    sql(env, "UPDATE {c} SET status = ?, content = ? WHERE id = ?", (status, "一级评论", cid))
    return vid, cid


def row(env, cid):
    return env.store.get_comment(cid)


# ---- 派任务 ----

def test_reply_task_has_target(env):
    _vid, cid = reply_comment(env)
    t = env.next()
    assert t["kind"] == "comment" and t["comment_id"] == cid and t["content"] == REPLY
    assert t["reply"] == {"comment_id": "c2", "nickname": "人2"}
    assert t["video"]["object_id"] == "o1" and t["blogger"]["username"] == "v2_blogger"
    assert row(env, cid)["status"] == "sending"


def test_plain_comment_task_has_no_reply_key(env):
    _vid, cid = plain_comment(env, "o1")
    t = env.next()
    assert t["comment_id"] == cid and "reply" not in t


def test_reply_not_dispatched_to_old_helper(env):
    env.store.update_helper(env.helper["id"], version="20261116-h10")
    _v1, rid = reply_comment(env, "o1")              # id 小、视频发布时间相同：本来排在前面
    _v2, cid = plain_comment(env, "o2")
    t = env.next()
    assert t["kind"] == "comment" and t["comment_id"] == cid and "reply" not in t
    assert row(env, rid)["status"] == "approved"        # 回复原地不动，不是失败
    # 只剩回复：什么也不派
    env.store.update_helper(env.helper["id"], next_comment_at=0)
    t2 = env.next()
    assert t2["kind"] != "comment" and row(env, rid)["status"] == "approved"
    # 排队分页能看到原因（照 send_block 的算法）
    rows = [r for r in env.store.list_comments(env.alice["id"], "approved") if r["id"] == rid]
    helpers = {int(h["id"]): h for h in env.store.list_helpers(env.alice["id"])}
    assert env.svc.send_block(rows[0], helpers, {}) == REPLY_OLD_HELPER
    assert "20261116-h11" in REPLY_OLD_HELPER
    # 换上 h11：不再有这条原因，也能派出去
    env.store.update_helper(env.helper["id"], version="20261116-h11")
    helpers = {int(h["id"]): h for h in env.store.list_helpers(env.alice["id"])}
    assert env.svc.send_block(rows[0], helpers, {}) != REPLY_OLD_HELPER
    env.store.update_helper(env.helper["id"], next_comment_at=0, last_claim_at=0)
    assert env.next()["comment_id"] == rid


def test_unknown_helper_version_also_blocks_reply(env):
    env.store.update_helper(env.helper["id"], version="")
    _vid, rid = reply_comment(env)
    assert env.next()["kind"] != "comment" and row(env, rid)["status"] == "approved"


# ---- 热评不在了：删掉那条候选、换人重写；换不到人才改写一级评论（设计 5.4，取代 的「退回一次」） ----

def test_reply_gone_repicks_then_falls_back_to_comment(env):
    env.svc.rng = AlwaysReply()
    vid, cid = reply_comment(env)
    sql(env, "UPDATE {v} SET comment_count = 50, material_status = 'ready', reply_candidates = ? WHERE id = ?",
        (json.dumps([cand(1), cand(2)], ensure_ascii=False), vid))
    sql(env, "UPDATE {c} SET approved_by = ?, claimed_at = 5, send_now_at = 0 WHERE id = ?", (env.alice["id"], cid))
    t = env.next()
    assert t["comment_id"] == cid and row(env, cid)["status"] == "sending"
    assert env.svc.comment_result(env.h(), cid, "failed", GONE) == {"status": "pending"}
    c = row(env, cid)
    assert (c["status"], c["kind"], c["force_comment"]) == ("pending", "reply", 0)
    assert (c["reply_comment_id"], c["reply_nickname"], c["reply_content"], c["content"]) == ("", "", "", "")
    assert c["reason"] == REPLY_REPICK
    assert c["approved_by"] is None and c["claimed_at"] == 0
    assert [x["comment_id"] for x in json.loads(env.video(vid)["reply_candidates"])] == ["c1"]
    # 重复报同一次失败（迟到的重试）：状态已不是 sending，什么也不改
    assert env.svc.comment_result(env.h(), cid, "failed", GONE) == {"ignored": True}
    assert row(env, cid)["status"] == "pending"
    # 重新写稿：换成还在的那个人
    assert env.svc.tick() == 1
    c = row(env, cid)
    assert (c["kind"], c["status"], c["reply_comment_id"], c["content"]) == ("reply", "drafted", "c1", REPLY)
    # 批准、发送、这个人也不在了：候选空了，再写稿换不到人，比例 50 的主行改写一级评论
    env.store.transition_comment(cid, "drafted", "approved")
    env.store.update_helper(env.helper["id"], next_comment_at=0, last_claim_at=0)     # 跳过间隔
    assert env.next()["comment_id"] == cid
    assert env.svc.comment_result(env.h(), cid, "failed", GONE) == {"status": "pending"}
    assert json.loads(env.video(vid)["reply_candidates"]) == []
    assert env.svc.tick() == 1
    c = row(env, cid)
    assert (c["kind"], c["status"], c["reason"], c["reply_comment_id"]) == ("comment", "drafted", REPLY_GONE, "")
    # 一级评论再报同样的失败：照普通失败处理，不再变回回复
    env.store.transition_comment(cid, "drafted", "approved")
    env.store.update_helper(env.helper["id"], next_comment_at=0, last_claim_at=0)
    assert env.next()["comment_id"] == cid
    assert env.svc.comment_result(env.h(), cid, "failed", GONE) == {"status": "failed"}
    c = row(env, cid)
    assert (c["status"], c["kind"], c["force_comment"], c["reason"]) == ("failed", "comment", 0, GONE)


def test_other_failures_of_a_reply_do_not_convert(env):
    _vid, cid = reply_comment(env)
    assert env.next()["comment_id"] == cid
    assert env.svc.comment_result(env.h(), cid, "failed", "发送失败：网络") == {"status": "failed"}
    c = row(env, cid)
    assert (c["status"], c["kind"], c["reply_comment_id"], c["force_comment"]) == ("failed", "reply", "c2", 0)
    # 风控、未确认也不退回
    _v2, c2 = reply_comment(env, "o2")
    sql(env, "UPDATE {c} SET status = 'sending' WHERE id = ?", (c2,))
    env.svc.comment_result(env.h(), c2, "risk", GONE)
    assert row(env, c2)["status"] == "failed" and row(env, c2)["kind"] == "reply"


def test_gone_prefix_on_plain_comment_is_an_ordinary_failure(env):
    _vid, cid = plain_comment(env, "o1")
    assert env.next()["comment_id"] == cid
    assert env.svc.comment_result(env.h(), cid, "failed", GONE) == {"status": "failed"}
    assert (row(env, cid)["status"], row(env, cid)["force_comment"]) == ("failed", 0)


# ---- 改文字、撤回再批准、失败后重发：仍是回复，目标不变 ----

def test_edit_and_retry_keep_reply(tmp_path):
    w = World(tmp_path)
    try:
        alice = w.client("alice")
        hid, _bearer, bid = ready_helper(w, alice)
        w.store.update_helper(hid, version="20261116-h11")
        vid = w.store.add_video(bid, "o1", w.clock.now, "n-o1", "文案", w.clock.now - 60)
        cid = w.store.add_comment(w.alice, bid, vid, hid, "回得不错啊", "drafted", w.clock.now)
        w.storage.db.execute(
            f"UPDATE {w.storage.db.t('blog_comments')} SET kind = 'reply', reply_comment_id = 'c2',"
            f" reply_nickname = '人2', reply_content = '热评原文热评原文' WHERE id = ?", (cid,))

        def same():
            c = w.store.get_comment(cid)
            assert (c["kind"], c["reply_comment_id"], c["reply_nickname"], c["reply_content"], c["force_comment"]) == \
                ("reply", "c2", "人2", "热评原文热评原文", 0)
            return c

        assert alice.post(f"/api/blog-comments/{cid}/approve", json={"content": "改过的回复文字"}, headers=H).status_code == 200
        assert same()["content"] == "改过的回复文字" and same()["status"] == "approved"
        assert alice.post(f"/api/blog-comments/{cid}/unapprove", headers=H).status_code == 200
        assert same()["status"] == "drafted"
        assert alice.post(f"/api/blog-comments/{cid}/approve", json={"content": "再改一次的回复"}, headers=H).status_code == 200
        assert same()["status"] == "approved"
        w.store.transition_comment(cid, "approved", "failed", reason="发送失败：网络")
        r = alice.post(f"/api/blog-comments/{cid}/retry", json={}, headers=H)
        assert r.status_code == 200, r.text
        assert same()["status"] == "approved" and same()["content"] == "再改一次的回复"
    finally:
        w.storage.close()


# ---- 换 h10 重读重置：回复类评论改回一级评论，force_comment 不动 ----

def test_reread_reset_turns_reply_back_into_comment(env):
    v1, rid = reply_comment(env, "o1", status="approved")
    v2, fid = plain_comment(env, "o2", status="approved")
    sql(env, "UPDATE {c} SET force_comment = 1 WHERE id = ?", (fid,))
    for vid in (v1, v2):
        sql(env, "UPDATE {v} SET material_status = 'fallback', material_note = ? WHERE id = ?",
            (BLIND_NOTES[0], vid))
    n = env.store.reset_blind_comments(env.helper["id"], BLIND_NOTES, READ_FAIL_REASON, env.now, 60)
    assert n == 2
    r = row(env, rid)
    assert (r["status"], r["kind"], r["force_comment"]) == ("pending", "comment", 0)
    assert (r["reply_comment_id"], r["reply_nickname"], r["reply_content"], r["content"]) == ("", "", "", "")
    f = row(env, fid)
    assert (f["status"], f["kind"], f["force_comment"]) == ("pending", "comment", 1)      # force_comment 不动


def test_reread_reset_leaves_sent_reply_alone(env):
    v1, rid = reply_comment(env, "o1", status="sent")
    sql(env, "UPDATE {v} SET material_status = 'fallback', material_note = ? WHERE id = ?", (BLIND_NOTES[0], v1))
    assert env.store.reset_blind_comments(env.helper["id"], BLIND_NOTES, READ_FAIL_REASON, env.now, 60) == 0
    r = row(env, rid)
    assert (r["status"], r["kind"], r["reply_comment_id"]) == ("sent", "reply", "c2")
