"""评论博主回复比例（写稿）：一个视频回复多人（兄弟行）、先占人再调 AI、撞唯一键换人、AI 拒绝换人（设计 5.2 第 2–10 条）。
假 rng、假 completer，只用 SQLite。"""
import pytest

from sph_reply.blogger_service import (REPLY_DECLINED, REPLY_FULL, REPLY_HAS_COMMENT, REPLY_SENT_NO_ONE,
                                       REPLY_SIBLING_GONE, REPLY_SWAP_OUT, REPLY_SWAP_TRIES, choose_reply_target,
                                       choose_reply_targets)
from sph_reply.db import DatabaseError
from test_blogger_material import NOON, REPLY, cheap_scrypt  # noqa: F401  (autouse fixture)
from test_blogger_reply_draft import Rng, cand, env, setup_video  # noqa: F401  (env 是 fixture)

pytestmark = pytest.mark.no_fresh_check   # 假 AI 每条写同一句：关掉 内容兜底（见 conftest）

DECLINE = "不适合回复。"


def five():
    return [cand(i) for i in range(1, 6)]


def prep(env, *, share=100, people=1, cands=None, count=21, oid="o1", rng=None):
    """按博主设置建一个视频（主行 pending），返回视频 id。"""
    env.store.update_blogger(env.blogger, reply_share=share, reply_people=people)
    env.svc.rng = rng or Rng((0.1,))
    return setup_video(env, count, five() if cands is None else cands, oid=oid)


def rows(env, vid):
    return env.st.db.all(f"SELECT * FROM {env.st.db.t('blog_comments')} WHERE video_id = ? ORDER BY reply_slot, id",
                         (vid,))


def add_row(env, vid, slot, status, cid, nick):
    """直接插一行回复（模拟改回重写后留下来的兄弟行）。"""
    t = env.st.db.t
    return env.st.db.insert(
        f"INSERT INTO {t('blog_comments')} (owner_id, blogger_id, video_id, helper_id, content, status, created_at,"
        f" kind, reply_comment_id, reply_nickname, reply_content, reply_slot)"
        f" VALUES (?, ?, ?, ?, '回过了', ?, ?, 'reply', ?, ?, '旧内容', ?)",
        (env.alice["id"], env.blogger, vid, env.helper["id"], status, NOON, cid, nick, slot))


def set_cands(env, vid, cands):
    import json
    t = env.st.db.t
    env.st.db.execute(f"UPDATE {t('blog_videos')} SET reply_candidates = ? WHERE id = ?",
                      (json.dumps(cands, ensure_ascii=False), vid))


def answers(env, *seq):
    """completer 依次回答 seq，用完回 REPLY；收到的 prompt 照样记在 env.prompts。"""
    left = list(seq)

    def call(system, user):
        env.prompts.append((system, user))
        return left.pop(0) if left else REPLY
    env.svc.completer = lambda: call


# ---- 挑人 ----

def test_choose_reply_targets_rules():
    row = {"reply_candidates": __import__("json").dumps(
        [cand(1, "甲"), cand(2, "甲"), cand(3, "乙"), cand(4, "丙"), cand(5, "丁", content="太短")])}
    got = choose_reply_targets(row, set(), Rng(), set(), 10)
    assert [c["nickname"] for c in got] == ["甲", "乙", "丙"]                # 同昵称只算一个人，太短的不算
    got = choose_reply_targets(row, set(), Rng(), {"甲"}, 2, taken={"c3"})
    assert [c["nickname"] for c in got] == ["丙", "甲"]                       # 没回过的在前；被占的评论不挑
    assert choose_reply_targets(row, set(), Rng(), set(), 5, taken={"甲", "乙", "丙"}) == []
    assert choose_reply_target(row, set(), Rng())["comment_id"] == "c1"


# ---- 一个视频回多人 ----

def test_three_people_three_rows(env):
    vid = prep(env, people=3)
    assert env.svc.tick() == 1
    rs = rows(env, vid)
    assert [r["reply_slot"] for r in rs] == [0, 1, 2]
    assert all(r["kind"] == "reply" for r in rs) and len({r["reply_nickname"] for r in rs}) == 3
    assert len({r["reply_comment_id"] for r in rs}) == 3
    assert rs[0]["status"] == "drafted" and [(r["status"], r["content"]) for r in rs[1:]] == [("pending", "")] * 2
    assert len(env.prompts) == 1                                             # 兄弟行这一轮不调 AI
    env.svc.tick()
    env.svc.tick()
    rs = rows(env, vid)
    assert all(r["status"] == "drafted" and r["content"] == REPLY for r in rs)
    assert len(env.prompts) == 3
    assert all(r["reply_content"] in p[1] for r, p in zip(rs, env.prompts))  # 每行按自己的目标写


def test_people_larger_than_candidates(env):
    vid = prep(env, people=1000, cands=[cand(1), cand(2), cand(3, content="太短")])
    assert env.svc.tick() == 1
    assert len(rows(env, vid)) == 2
    assert env.svc.tick() == 1
    assert env.svc.tick() == 0
    rs = rows(env, vid)
    assert len(rs) == 2 and all(r["status"] == "drafted" for r in rs)


def test_same_nickname_counts_once(env):
    vid = prep(env, people=3, cands=[cand(1, "甲"), cand(2, "甲"), cand(3, "甲"), cand(4, "乙")])
    env.svc.tick()
    rs = rows(env, vid)
    assert len(rs) == 2 and {r["reply_nickname"] for r in rs} == {"甲", "乙"}


def test_recent_people_last(env):
    t = env.st.db.t
    for n, nick in enumerate(("A", "B")):
        old = env.store.add_video(env.blogger, f"old{n}", NOON)
        c = env.store.add_comment(env.alice["id"], env.blogger, old, env.helper["id"], "x", "sent", NOON)
        env.st.db.execute(f"UPDATE {t('blog_comments')} SET kind = 'reply', reply_nickname = ? WHERE id = ?", (nick, c))
    vid = prep(env, people=2, cands=[cand(1, "A"), cand(2, "B"), cand(3, "C"), cand(4, "D")])
    env.svc.tick()
    assert {r["reply_nickname"] for r in rows(env, vid)} == {"C", "D"}


def test_sibling_insert_conflict_does_not_break_tick(env, monkeypatch):
    vid = prep(env, people=3)
    vid2 = prep(env, people=3, oid="o2")
    real = env.store.add_sibling
    calls = []

    def flaky(*a, **kw):
        calls.append(a)
        if len(calls) == 1:
            raise DatabaseError("模拟旧唯一键还在")
        return real(*a, **kw)
    monkeypatch.setattr(env.store, "add_sibling", flaky)
    assert env.svc.tick() == 2                                               # 不抛错，两个视频的主行都写好
    first, second = sorted((vid, vid2), key=lambda v: rows(env, v)[0]["id"])
    rs = rows(env, first)
    assert len(rs) == 1 and rs[0]["status"] == "drafted" and rs[0]["kind"] == "reply"
    assert any(lv == "warn" for lv, _ in env.logs)
    assert len(rows(env, second)) == 3                                       # 别的视频照常插兄弟行
    assert len(calls) == 3                                                   # 撞了的视频不再插


def test_sibling_slot_after_kept_sent_row(env):
    vid = prep(env, people=3)
    add_row(env, vid, 2, "sent", "c9", "人9")
    env.svc.tick()
    assert [r["reply_slot"] for r in rows(env, vid)] == [0, 2, 3]


def test_kept_sent_reply_limits_people(env):
    vid = prep(env, people=3)
    add_row(env, vid, 1, "sent", "c1", "人1")
    env.svc.tick()
    rs = rows(env, vid)
    assert [r["reply_slot"] for r in rs] == [0, 1, 2]                       # 主行 + 留下的 + 1 条新兄弟行
    new = [r for r in rs if r["status"] != "sent"]
    assert all(r["reply_nickname"] != "人1" for r in new)
    assert len({r["reply_nickname"] for r in rs}) == 3
    assert env.svc.tick() == 1                                               # 新兄弟行写稿
    # 人数 1：已经回过 1 人，主行跳过
    before = len(env.prompts)
    vid2 = prep(env, people=1, oid="o2")
    add_row(env, vid2, 1, "sent", "c1", "人1")
    assert env.svc.tick() == 0
    main = rows(env, vid2)[0]
    assert (main["status"], main["reason"]) == ("skipped", REPLY_FULL) and len(env.prompts) == before


def test_unsent_sibling_counts_once(env):
    """留着 1 条还没发的兄弟行（人1）：它占的人已不在可回的人里，人数名额只扣一次（修复第 1 轮）。"""
    vid = prep(env, people=5, cands=[cand(i) for i in range(1, 5)])
    add_row(env, vid, 1, "drafted", "c1", "人1")
    assert env.svc.tick() == 1
    rs = rows(env, vid)
    assert len(rs) == 4                                                      # 主行 + 留下的 + 新插 2 条
    assert {r["reply_comment_id"] for r in rs} == {"c1", "c2", "c3", "c4"}


def test_kept_sent_reply_no_one_left_skips_never_comment(env):
    vid = prep(env, share=50, people=3, cands=[cand(1)], rng=Rng((0.9,)))     # 抽签会抽成一级评论
    add_row(env, vid, 1, "failed", "c1", "人1")
    assert env.svc.tick() == 0
    main = rows(env, vid)[0]
    assert (main["status"], main["reason"], main["kind"]) == ("skipped", REPLY_SENT_NO_ONE, "comment")
    assert env.prompts == []


# ---- 先占人、再调 AI（撞唯一键） ----

def test_reserve_conflict_swaps_without_ai(env, monkeypatch):
    vid = prep(env)
    vid2 = prep(env, oid="o2")
    real = env.store.reserve_target
    calls = []

    def flaky(cid, target):
        calls.append((cid, target and target["comment_id"]))
        if len(calls) == 1:
            raise DatabaseError("模拟撞唯一键")
        return real(cid, target)
    monkeypatch.setattr(env.store, "reserve_target", flaky)
    assert env.svc.tick() == 2
    first = min((vid, vid2), key=lambda v: rows(env, v)[0]["id"])
    assert calls[0][1] == "c1" and calls[1] == (calls[0][0], "c2")          # 同一行换下一个人
    c = rows(env, first)[0]
    assert (c["kind"], c["reply_comment_id"], c["status"]) == ("reply", "c2", "drafted")
    assert len(env.prompts) == 2                                             # 每行只调 1 次 AI


def test_comment_reserve_conflict_skips(env, monkeypatch):
    vid = prep(env, share=50, rng=Rng((0.9,)))                               # 抽中一级评论
    real = env.store.reserve_target

    def flaky(cid, target):
        if target is None:
            raise DatabaseError("模拟这个视频已有一级评论")
        return real(cid, target)
    monkeypatch.setattr(env.store, "reserve_target", flaky)
    assert env.svc.tick() == 0
    c = rows(env, vid)[0]
    assert (c["status"], c["reason"]) == ("skipped", REPLY_HAS_COMMENT) and env.prompts == []


@pytest.mark.parametrize("share", [50, 100])
def test_conflicting_row_not_retried_with_ai(env, monkeypatch, share):
    vid = prep(env, share=share)
    vid2 = prep(env, share=share, oid="o2")
    bad = rows(env, vid)[0]["id"]
    real = env.store.reserve_target

    def flaky(cid, target):
        if cid == bad:
            raise DatabaseError("模拟每次都撞")
        return real(cid, target)
    monkeypatch.setattr(env.store, "reserve_target", flaky)
    for _ in range(3):
        env.svc.tick()
    c = rows(env, vid)[0]
    assert c["status"] == "skipped" and c["content"] == ""
    assert rows(env, vid2)[0]["status"] == "drafted"                        # 后面的行照常写
    assert len(env.prompts) == 1                                             # 撞的那一行一次 AI 都没调


def test_row_changed_during_ai_discards_draft(env):
    vid = prep(env, people=2)
    cid = rows(env, vid)[0]["id"]
    t = env.st.db.t

    def call(system, user):                    # 使用者在 AI 写稿时把这一行跳过了
        env.prompts.append((system, user))
        env.st.db.execute(f"UPDATE {t('blog_comments')} SET status = 'skipped' WHERE id = ?", (cid,))
        return REPLY
    env.svc.completer = lambda: call
    assert env.svc.tick() == 0
    rs = rows(env, vid)
    assert len(rs) == 1 and rs[0]["status"] == "skipped" and rs[0]["content"] == ""


# ---- AI 拒绝：换人 ----

def test_decline_swaps_person_then_gives_up(env):
    answers(env, DECLINE, DECLINE)
    vid = prep(env)
    assert env.svc.tick() == 1
    c = rows(env, vid)[0]
    assert (c["kind"], c["reply_comment_id"], c["status"]) == ("reply", "c3", "drafted")
    assert len(env.prompts) == 3
    # 全部拒绝：比例 100 跳过
    answers(env, *[DECLINE] * 9)
    env.prompts.clear()
    vid2 = prep(env, oid="o2")
    assert env.svc.tick() == 0
    c = rows(env, vid2)[0]
    assert (c["status"], c["reason"], c["kind"], c["reply_comment_id"]) == ("skipped", REPLY_SWAP_OUT, "reply", "")
    assert len(env.prompts) == 1 + REPLY_SWAP_TRIES == 4
    # 全部拒绝：比例 50 改发一级评论
    answers(env, *[DECLINE] * 4)
    env.prompts.clear()
    vid3 = prep(env, share=50, oid="o3", rng=Rng((0.1,)))
    assert env.svc.tick() == 1
    c = rows(env, vid3)[0]
    assert (c["kind"], c["reason"], c["content"], c["reply_comment_id"]) == ("comment", REPLY_DECLINED, REPLY, "")
    assert len(env.prompts) == 5 and "<reply_target>" not in env.prompts[-1][1]


@pytest.mark.parametrize("cands", [[cand(1)], five()])
def test_share_all_decline_never_writes_comment(env, cands):
    """比例 100：AI 拒绝后换人，换不到或换满了都跳过，绝不改发一级评论（控制者要求）。"""
    answers(env, *[DECLINE] * 20)
    vid = prep(env, cands=cands)
    assert env.svc.tick() == 0
    c = rows(env, vid)[0]
    assert (c["status"], c["reason"], c["kind"], c["content"]) == ("skipped", REPLY_SWAP_OUT, "reply", "")
    assert len(env.prompts) == min(len(cands), 1 + REPLY_SWAP_TRIES)
    assert all("<reply_target>" in p[1] for p in env.prompts)               # 一次一级评论稿都没写


def test_sibling_decline_skips(env):
    vid = prep(env, people=2, cands=[cand(1), cand(2)])
    env.svc.tick()
    answers(env, *[DECLINE] * 9)
    env.svc.tick()
    sib = rows(env, vid)[1]
    assert (sib["status"], sib["reason"], sib["kind"]) == ("skipped", REPLY_SWAP_OUT, "reply")


# ---- 兄弟行目标不在了 ----

def test_sibling_target_gone_picks_another_or_skips(env):
    vid = prep(env, people=2)
    env.svc.tick()
    main, sib = rows(env, vid)
    set_cands(env, vid, [cand(int(main["reply_comment_id"][1:])), cand(7)])    # 兄弟行的目标被删了，c7 没人占
    env.svc.tick()
    sib = rows(env, vid)[1]
    assert (sib["status"], sib["reply_comment_id"], sib["kind"]) == ("drafted", "c7", "reply")
    # 没人可换：跳过、让出那个人
    vid2 = prep(env, people=2, oid="o2", cands=[cand(1), cand(2)])
    env.svc.tick()
    main, sib = rows(env, vid2)
    set_cands(env, vid2, [cand(int(main["reply_comment_id"][1:]))])
    env.svc.tick()
    sib = rows(env, vid2)[1]
    assert (sib["status"], sib["reason"], sib["kind"], sib["reply_comment_id"]) == \
        ("skipped", REPLY_SIBLING_GONE, "reply", "")


def test_sibling_never_becomes_comment(env):
    vid = prep(env, people=2)
    env.svc.tick()
    env.store.update_blogger(env.blogger, reply_share=0)
    env.svc.tick()
    sib = rows(env, vid)[1]
    assert (sib["status"], sib["kind"]) == ("drafted", "reply")
    env.store.update_blogger(env.blogger, reply_share=100)
    vid2 = prep(env, people=2, oid="o2", cands=[cand(1), cand(2)])
    env.svc.tick()
    env.store.update_blogger(env.blogger, reply_share=0)
    main = rows(env, vid2)[0]
    set_cands(env, vid2, [cand(int(main["reply_comment_id"][1:]))])
    env.svc.tick()
    sib = rows(env, vid2)[1]
    assert (sib["status"], sib["reason"], sib["kind"]) == ("skipped", REPLY_SIBLING_GONE, "reply")


# ---- 终审修复 3：主行退回换人没人可换、视频下还有没发出的回复兄弟行：跳过，不改发一级评论 ----

def test_repick_main_with_unsent_sibling_skips_never_comment(env):
    from sph_reply.blogger_service import REPLY_REPICK
    vid = prep(env, share=50, people=2, cands=[cand(2)], rng=Rng((0.9,)))      # 候选只剩兄弟行占着的人2
    t = env.st.db.t
    env.st.db.execute(f"UPDATE {t('blog_comments')} SET kind = 'reply', reason = ? WHERE video_id = ? AND reply_slot = 0",
                      (REPLY_REPICK, vid))                                     # 热评不在了退回：目标已清
    add_row(env, vid, 1, "drafted", "c2", "人2")
    assert env.svc.tick() == 0
    main, sib = rows(env, vid)
    assert (main["status"], main["reason"], main["kind"]) == ("skipped", REPLY_SIBLING_GONE, "reply")
    assert (main["reply_comment_id"], main["reply_nickname"]) == ("", "")
    assert sib["status"] == "drafted"
    assert not [r for r in rows(env, vid) if r["kind"] == "comment" and r["status"] != "skipped"]
    assert env.prompts == []
