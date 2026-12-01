"""评论博主回复比例（派发、发送结果）：同一视频回复间隔压住第二条、小助手报「要回复的评论不在了」时换人重写
（设计 5.3、5.4）。假 rng、假 completer，只用 SQLite。"""
import json

import pytest

from sph_reply.blogger_service import REPLY_GONE, REPLY_GONE_PREFIX, REPLY_REPICK, REPLY_SIBLING_GONE
from test_blogger_material import NOON, REPLY, cheap_scrypt  # noqa: F401  (autouse fixture)
from test_blogger_reply_dispatch import AlwaysReply, env, row, sql  # noqa: F401  (env 是 fixture)
from test_blogger_reply_draft import cand

GONE = f"{REPLY_GONE_PREFIX}（页面里找不到这条评论）"


def go(env):
    """跳过这台电脑平常的发送间隔，只看同一视频回复间隔。"""
    env.store.update_helper(env.helper["id"], next_comment_at=0, last_claim_at=0)
    return env.next()


def video_with_replies(env, oid="o1", n=2, status="approved", cands=None):
    """一个视频 n 条写好的回复（主行 + 兄弟行），目标 c1…cn：返回 (视频 id, [评论 id…])。"""
    vid = env.new_video(oid)
    main = env.comment_of(vid)["id"]
    sql(env, "UPDATE {c} SET status = ?, content = ?, kind = 'reply', reply_comment_id = 'c1', reply_nickname = '人1',"
             " reply_content = '第1条热评写得真好啊' WHERE id = ?", (status, REPLY, main))
    ids = [main]
    for i in range(2, n + 1):
        ids.append(env.st.db.insert(
            f"INSERT INTO {env.st.db.t('blog_comments')} (owner_id, blogger_id, video_id, helper_id, content, status,"
            f" created_at, kind, reply_comment_id, reply_nickname, reply_content, reply_slot)"
            f" VALUES (?, ?, ?, ?, ?, ?, ?, 'reply', ?, ?, ?, ?)",
            (env.alice["id"], env.blogger, vid, env.helper["id"], REPLY, status, NOON, f"c{i}", f"人{i}",
             f"第{i}条热评写得真好啊", i - 1)))
    sql(env, "UPDATE {v} SET comment_count = 50, material_status = 'ready', reply_candidates = ? WHERE id = ?",
        (json.dumps(cands if cands is not None else [cand(i) for i in range(1, n + 2)], ensure_ascii=False), vid))
    return vid, ids


def other_video(env, oid="o9"):
    """另一个视频的一级评论，发布得更早（排在同一视频第二条回复后面）。"""
    vid = env.new_video(oid, published=env.now - 3600)
    cid = env.comment_of(vid)["id"]
    sql(env, "UPDATE {c} SET status = 'approved', content = '一级评论' WHERE id = ?", (cid,))
    return cid


def cands_of(env, vid):
    return [c["comment_id"] for c in json.loads(env.video(vid)["reply_candidates"] or "[]")]


# ---- 同一视频回复间隔 ----

def test_same_video_gap_holds_second_reply(env):
    _vid, (first, second) = video_with_replies(env)
    other = other_video(env)
    assert go(env)["comment_id"] == first                     # gap 默认 10 分钟
    env.now += 5 * 60
    t = go(env)
    assert t["kind"] == "comment" and t["comment_id"] == other    # 第二条被压住，别的视频照常领
    assert row(env, second)["status"] == "approved"
    env.now += 6 * 60                                          # 离第一条领走 11 分钟
    assert go(env)["comment_id"] == second


def test_gap_zero_and_send_now_ignore_gap(env):
    env.store.update_blogger(env.blogger, reply_gap_minutes=0)
    _vid, (first, second) = video_with_replies(env)
    assert go(env)["comment_id"] == first
    assert go(env)["comment_id"] == second                     # 间隔 0：紧接着派
    env.store.update_blogger(env.blogger, reply_gap_minutes=10)
    _v2, (a, b) = video_with_replies(env, "o2")
    env.now += 60
    assert go(env)["comment_id"] == a
    env.now += 60
    assert env.store.request_send_now(b, env.now)
    env.now += 30                                              # 过了立即发送的硬下限
    assert go(env)["comment_id"] == b                          # 点了立即发送：不等同一视频回复间隔


def test_gap_counts_sent_and_failed_not_withdrawn(env):
    _vid, (first, second) = video_with_replies(env)
    hid = env.helper["id"]

    def ids():
        return [c["id"] for c in env.store.approved_for_helper(hid, now=env.now)]

    sql(env, "UPDATE {c} SET status = 'sent', sent_at = ? WHERE id = ?", (env.now - 60, first))
    assert ids() == [] and go(env)["kind"] != "comment"        # 已发出 1 分钟：挡
    assert [c["id"] for c in env.store.approved_for_helper(hid)] == [second]     # 不给 now：不过滤
    sql(env, "UPDATE {c} SET status = 'failed', sent_at = 0, claimed_at = ? WHERE id = ?", (env.now - 60, first))
    assert ids() == []                                         # 失败（可能已发出）：按领走时间挡
    sql(env, "UPDATE {c} SET status = 'sent', sent_at = ? WHERE id = ?", (env.now - 11 * 60, first))
    assert ids() == [second]                                   # 发出超过 10 分钟：不挡
    sql(env, "UPDATE {c} SET status = 'drafted', sent_at = 0, claimed_at = 0 WHERE id = ?", (first,))
    assert ids() == [second] and go(env)["comment_id"] == second     # 撤回回到 drafted：不挡


# ---- 要回复的评论不在了：换人重写 ----

def test_reply_gone_repicks_another_person(env):
    env.svc.rng = AlwaysReply()
    vid, (cid,) = video_with_replies(env, n=1, cands=[cand(1), cand(2), cand(3)])
    sql(env, "UPDATE {c} SET approved_by = ? WHERE id = ?", (env.alice["id"], cid))
    assert go(env)["reply"] == {"comment_id": "c1", "nickname": "人1"}
    assert env.svc.comment_result(env.h(), cid, "failed", GONE) == {"status": "pending"}
    assert cands_of(env, vid) == ["c2", "c3"]
    c = row(env, cid)
    assert (c["status"], c["kind"], c["reason"], c["force_comment"]) == ("pending", "reply", REPLY_REPICK, 0)
    assert REPLY_REPICK == "要回复的评论不在了，换一个人重写"
    assert (c["reply_comment_id"], c["reply_nickname"], c["reply_content"], c["content"]) == ("", "", "", "")
    assert c["approved_by"] is None and c["send_now_at"] == 0 and c["claimed_at"] == 0
    assert env.svc.comment_result(env.h(), cid, "failed", GONE) == {"ignored": True}    # 迟到的重报：不再动
    assert cands_of(env, vid) == ["c2", "c3"]
    assert env.svc.tick() == 1
    c = row(env, cid)
    assert (c["status"], c["kind"], c["reply_comment_id"], c["reply_nickname"]) == ("drafted", "reply", "c2", "人2")
    assert c["content"] == REPLY


def test_reply_gone_last_person(env):
    # 比例 100：只剩的那个人不在了 → 跳过，不写一级评论
    env.store.update_blogger(env.blogger, reply_share=100)
    env.svc.rng = AlwaysReply()
    v1, (c1,) = video_with_replies(env, "o1", n=1, cands=[cand(1)])
    assert go(env)["comment_id"] == c1
    assert env.svc.comment_result(env.h(), c1, "failed", GONE) == {"status": "pending"}
    assert cands_of(env, v1) == []
    assert env.svc.tick() == 0
    r = row(env, c1)
    assert (r["status"], r["kind"], r["reason"], r["reply_comment_id"]) == ("skipped", "reply", REPLY_SIBLING_GONE, "")
    # 比例 50 的主行：换不到人 → 改发一级评论
    env.store.update_blogger(env.blogger, reply_share=50)
    env.now += 3600
    v2, (c2,) = video_with_replies(env, "o2", n=1, cands=[cand(1)])
    assert go(env)["comment_id"] == c2
    assert env.svc.comment_result(env.h(), c2, "failed", GONE) == {"status": "pending"}
    assert env.svc.tick() == 1
    r = row(env, c2)
    assert (r["status"], r["kind"], r["reason"], r["reply_comment_id"]) == ("drafted", "comment", REPLY_GONE, "")
    assert cands_of(env, v2) == []


def test_reply_gone_sibling_skips_when_no_one_left(env):
    # 两条回复要回复人数 2：人数是默认的 1 时，兄弟行写稿会先以「已经回够人数」跳过（设计 4.3 兄弟行查名额）
    env.store.update_blogger(env.blogger, reply_gap_minutes=0, reply_people=2)
    vid, (main, sib) = video_with_replies(env, n=2, cands=[cand(1), cand(2)])
    assert go(env)["comment_id"] == main
    assert go(env)["comment_id"] == sib
    assert env.svc.comment_result(env.h(), sib, "failed", GONE) == {"status": "pending"}
    assert cands_of(env, vid) == ["c1"]                        # c1 还被正在发送的主行占着
    env.svc.tick()
    r = row(env, sib)
    assert (r["status"], r["kind"], r["reason"]) == ("skipped", "reply", REPLY_SIBLING_GONE)


# ---- 删候选：条件更新 ----

def test_drop_candidate_conditional_update(env, monkeypatch):
    vid, _ids = video_with_replies(env, n=1, cands=[cand(1), cand(2, nickname="小王"), cand(3)])
    assert env.store.drop_candidate(vid, "c9") is False         # 不在候选里：不改
    assert env.store.drop_candidate(vid, "c2") is True
    assert cands_of(env, vid) == ["c1", "c3"]
    assert "小王" not in env.video(vid)["reply_candidates"]
    # 读出来到写回去之间别人改了候选：重读再删，别人的改动保留
    real = env.store.db.execute
    state = {"n": 0}

    def racing(text, args=()):
        if "reply_candidates = ? WHERE id = ? AND reply_candidates = ?" in text and state["n"] == 0:
            state["n"] += 1
            real(f"UPDATE {env.st.db.t('blog_videos')} SET reply_candidates = ? WHERE id = ?",
                 (json.dumps([cand(1), cand(3), cand(4)], ensure_ascii=False), vid))
        return real(text, args)

    monkeypatch.setattr(env.store.db, "execute", racing)
    assert env.store.drop_candidate(vid, "c1") is True
    assert cands_of(env, vid) == ["c3", "c4"]
    # 一直被抢：重试几次后返回 False，不抛
    def always(text, args=()):
        if "AND reply_candidates = ?" in text:
            return 0
        return real(text, args)

    monkeypatch.setattr(env.store.db, "execute", always)
    assert env.store.drop_candidate(vid, "c3") is False
