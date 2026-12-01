"""新视频跟进（设计 4.2、4.3、4.5）：看主页时评论数涨了就回去看评论区——复活主行或补空目标兄弟行；
兄弟行写稿时也查名额。假 rng、假 completer，只用 SQLite。"""
import json
import time

import pytest

from sph_reply.db import DatabaseError
from sph_reply.blogger_service import (FOLLOW_BLIND_GAP, FOLLOW_REVIVE, FOLLOW_SIBLING_OK, MATERIAL_TIMEOUT,
                                       REPLY_FULL, REPLY_NO_ONE, REPLY_NO_READ, REPLY_SENT_NO_ONE,
                                       REPLY_SIBLING_GONE, REPLY_SWAP_OUT, SKIP_SAME_WECHAT)
from test_blogger_material import NOON, cheap_scrypt  # noqa: F401  (autouse fixture)
from test_blogger_reply_draft import cand, env  # noqa: F401  (env 是 fixture)
from test_reply_share_people import add_row, prep, rows, set_cands

pytestmark = pytest.mark.no_fresh_check   # 假 AI 每条写同一句：关掉 内容兜底（见 conftest）

COUNT = 21          # prep 建视频时库里的评论数


def setv(env, vid, **fields):
    t = env.st.db.t
    sets = ", ".join(f"{k} = ?" for k in fields)
    env.st.db.execute(f"UPDATE {t('blog_videos')} SET {sets} WHERE id = ?", (*fields.values(), vid))


def setc(env, cid, **fields):
    t = env.st.db.t
    sets = ", ".join(f"{k} = ?" for k in fields)
    env.st.db.execute(f"UPDATE {t('blog_comments')} SET {sets} WHERE id = ?", (*fields.values(), cid))


def skipped_video(env, *, people=1, oid="o1", cands=None):
    """走完一次写稿：候选为空，主行以 REPLY_NO_ONE 跳过，视频是 ready。给了 cands 就在写稿后换成它。返回视频 id。"""
    vid = prep(env, people=people, cands=[], oid=oid)
    env.store.update_blogger(env.blogger, follow_hours=2)
    setv(env, vid, material_status="ready", summary="博主在做红烧肉")
    env.svc.tick()
    main = rows(env, vid)[0]
    assert (main["status"], main["reason"]) == ("skipped", REPLY_NO_ONE)
    if cands is not None:
        set_cands(env, vid, cands)
    return vid


def scan(env, *items):
    """看主页交回：items 是 (object_id, comment_count) 或 (object_id, comment_count, published_at)。"""
    videos = []
    for it in items:
        oid, count = it[0], it[1]
        published = it[2] if len(it) > 2 else NOON - 60
        videos.append({"object_id": oid, "published_at": published, "comment_count": count})
    return env.svc.scan_result(env.h(), env.blogger, ok=True, videos=videos)


def followed(env, vid):
    return env.video(vid)["material_status"] == "wait"


def reset(env, vid):
    """把视频恢复成跟进前的样子：ready，主行以 REPLY_NO_ONE 跳过。"""
    setv(env, vid, material_status="ready", material_refresh="")
    setc(env, rows(env, vid)[0]["id"], status="skipped", reason=REPLY_NO_ONE)


def test_revive_list_is_exact():
    assert FOLLOW_REVIVE == (REPLY_NO_ONE, REPLY_NO_READ, REPLY_SIBLING_GONE)
    assert FOLLOW_SIBLING_OK == (REPLY_SENT_NO_ONE, REPLY_SWAP_OUT, REPLY_FULL)
    assert FOLLOW_BLIND_GAP == 3600


def test_count_up_revives_skipped_main(env):
    vid = skipped_video(env)
    setv(env, vid, material_tries=2)
    before = env.video(vid)
    scan(env, ("o1", COUNT + 1))
    main = rows(env, vid)
    assert len(main) == 1 and (main[0]["status"], main[0]["reason"]) == ("pending", "")
    v = env.video(vid)
    assert (v["material_status"], v["material_refresh"], v["material_tries"], v["follow_at"]) == \
        ("wait", "ready", 0, env.now)
    assert v["summary"] == before["summary"] and v["reply_candidates"] == before["reply_candidates"]
    assert v["found_at"] == before["found_at"] and v["comment_count"] == COUNT + 1


def test_count_same_or_down_no_follow(env):
    vid = skipped_video(env)
    for count in (COUNT, 5):
        scan(env, ("o1", count))
        assert not followed(env, vid)
        assert rows(env, vid)[0]["status"] == "skipped"
        assert env.video(vid)["comment_count"] == COUNT          # 只增不减


def test_zero_count_blind_once_per_hour(env):
    vid = skipped_video(env)
    scan(env, ("o1", 0))
    assert followed(env, vid) and env.video(vid)["follow_at"] == NOON
    assert env.video(vid)["comment_count"] == COUNT
    reset(env, vid)
    env.now = NOON + FOLLOW_BLIND_GAP - 1
    scan(env, ("o1", 0))
    assert not followed(env, vid) and rows(env, vid)[0]["status"] == "skipped"
    env.now = NOON + FOLLOW_BLIND_GAP
    scan(env, ("o1", 0))
    assert followed(env, vid) and env.video(vid)["follow_at"] == NOON + FOLLOW_BLIND_GAP


def test_outside_window_no_follow(env):
    vid = skipped_video(env)
    late = NOON - 2 * 3600 - 1
    setv(env, vid, published_at=late)
    scan(env, ("o1", COUNT + 1, late))
    assert not followed(env, vid)
    setv(env, vid, published_at=0, found_at=NOON - 7300)          # 发布时间不知道：用入库时间
    scan(env, ("o1", COUNT + 2, 0))
    assert not followed(env, vid)
    setv(env, vid, found_at=NOON - 60)
    scan(env, ("o1", COUNT + 3, 0))
    assert followed(env, vid) and env.video(vid)["found_at"] == NOON - 60


def test_not_share_all_or_not_wechat_or_off(env):
    vid = skipped_video(env)
    t = env.st.db.t
    env.store.update_blogger(env.blogger, reply_share=50)
    scan(env, ("o1", COUNT + 1))
    assert not followed(env, vid)
    env.store.update_blogger(env.blogger, reply_share=100)
    env.st.db.execute(f"UPDATE {t('bloggers')} SET platform = 'douyin' WHERE id = ?", (env.blogger,))
    scan(env, ("o1", COUNT + 2))
    assert not followed(env, vid)
    env.st.db.execute(f"UPDATE {t('bloggers')} SET platform = 'wechat' WHERE id = ?", (env.blogger,))
    env.store.update_blogger(env.blogger, follow_hours=0)
    scan(env, ("o1", COUNT + 3))
    assert not followed(env, vid) and rows(env, vid)[0]["status"] == "skipped"
    env.store.update_blogger(env.blogger, follow_hours=2)        # 对照：条件都满足时跟进
    scan(env, ("o1", COUNT + 4))
    assert followed(env, vid)


def test_quota_full_no_follow(env):
    vid = skipped_video(env, people=1)
    add_row(env, vid, 1, "sent", "c9", "某人")
    scan(env, ("o1", COUNT + 1))
    assert not followed(env, vid)
    assert [r["status"] for r in rows(env, vid)] == ["skipped", "sent"]


@pytest.mark.parametrize("status", ["wait", "busy", "uploaded"])
def test_busy_no_follow(env, status):
    vid = skipped_video(env)
    setv(env, vid, material_status=status)
    scan(env, ("o1", COUNT + 1))
    v = env.video(vid)
    assert v["material_status"] == status and v["material_refresh"] == "" and v["follow_at"] == 0
    assert rows(env, vid)[0]["status"] == "skipped"
    assert v["comment_count"] == COUNT                            # 暂时不跟进（条件 5）：评论数不记，下次还能看到涨了


def test_unsent_row_no_follow(env):
    vid = skipped_video(env, people=3)
    add_row(env, vid, 1, "drafted", "c9", "某人")
    scan(env, ("o1", COUNT + 1))
    assert not followed(env, vid)
    assert [r["status"] for r in rows(env, vid)] == ["skipped", "drafted"]


def test_second_scan_while_reading_no_follow(env):
    vid = skipped_video(env, people=2)
    scan(env, ("o1", COUNT + 1))
    assert followed(env, vid)
    env.now += 60
    scan(env, ("o1", COUNT + 5))                                  # 上一次跟进的素材还在读：不再标
    v = env.video(vid)
    assert v["follow_at"] == NOON and v["material_refresh"] == "ready"
    assert len(rows(env, vid)) == 1 and v["comment_count"] == COUNT + 1     # 素材在读：这次涨的不记


@pytest.mark.parametrize("reason", ["", SKIP_SAME_WECHAT, "别的原因"])
def test_manual_skip_not_followed(env, reason):
    vid = skipped_video(env, people=2)
    setc(env, rows(env, vid)[0]["id"], reason=reason)            # 使用者手动跳过不改原因（原来是空的）
    scan(env, ("o1", COUNT + 1))
    rs = rows(env, vid)
    assert len(rs) == 1 and (rs[0]["status"], rs[0]["reason"]) == ("skipped", reason)
    v = env.video(vid)
    assert (v["material_status"], v["material_refresh"], v["follow_at"]) == ("ready", "", 0)
    assert v["comment_count"] == COUNT + 1


@pytest.mark.parametrize("reason", [REPLY_SWAP_OUT, REPLY_SENT_NO_ONE, REPLY_FULL])
def test_sibling_ok_skip_inserts_siblings(env, reason):
    vid = skipped_video(env, people=2)
    setc(env, rows(env, vid)[0]["id"], reason=reason)
    scan(env, ("o1", COUNT + 1))
    rs = rows(env, vid)
    assert (rs[0]["status"], rs[0]["reason"]) == ("skipped", reason)     # 主行不复活
    assert [(r["reply_slot"], r["status"], r["kind"], r["reply_comment_id"], r["reply_nickname"], r["content"])
            for r in rs[1:]] == [(1, "pending", "reply", "", "", ""), (2, "pending", "reply", "", "", "")]
    assert followed(env, vid)


def test_sent_top_comment_no_follow(env):
    vid = skipped_video(env, people=2)
    setc(env, rows(env, vid)[0]["id"], status="sent", kind="comment", reason="", content="一级评论")
    scan(env, ("o1", COUNT + 1))
    assert not followed(env, vid) and len(rows(env, vid)) == 1


def test_stuck_follow_heals(env):
    vid = skipped_video(env)
    setv(env, vid, material_status="wait", material_refresh="fallback", follow_at=NOON)   # 崩溃留下的样子：没有行可写
    env.now = NOON + MATERIAL_TIMEOUT - 1
    scan(env, ("o1", COUNT))
    assert env.video(vid)["material_status"] == "wait"                   # 还没超时：不动
    env.now = NOON + MATERIAL_TIMEOUT
    scan(env, ("o1", COUNT))
    v = env.video(vid)
    assert (v["material_status"], v["material_refresh"]) == ("fallback", "")
    assert any("改回原来的素材状态" in m for _, m in env.logs)


def test_waiting_follow_with_pending_row_not_healed(env):
    vid = skipped_video(env)
    scan(env, ("o1", COUNT + 1))                                         # 正常跟进：主行 pending 等读评论
    env.now = NOON + MATERIAL_TIMEOUT * 2
    scan(env, ("o1", COUNT + 1))
    v = env.video(vid)
    assert (v["material_status"], v["material_refresh"]) == ("wait", "ready")


def test_sent_main_inserts_open_siblings(env):
    vid = skipped_video(env, people=3, cands=[cand(1)])
    main = rows(env, vid)[0]
    setc(env, main["id"], status="sent", kind="reply", reply_comment_id="c1", reply_nickname="人1", reason="")
    add_row(env, vid, 1, "skipped", "", "")                       # 以前跳过的兄弟行：不占名额，但占着编号
    setc(env, rows(env, vid)[1]["id"], reply_comment_id="", reply_nickname="", reason="AI 换人换满了")
    scan(env, ("o1", COUNT + 1))
    rs = rows(env, vid)
    assert [(r["reply_slot"], r["status"]) for r in rs] == [(0, "sent"), (1, "skipped"), (2, "pending"), (3, "pending")]
    assert all(r["kind"] == "reply" and r["reply_comment_id"] == "" for r in rs[2:])
    assert rs[1]["reason"] == "AI 换人换满了"                     # 不在白名单的跳过不复活
    assert followed(env, vid)


def test_one_event_per_scan(env):
    v1 = skipped_video(env, oid="o1")
    v2 = skipped_video(env, oid="o2")
    env.logs.clear()
    scan(env, ("o1", COUNT + 1), ("o2", COUNT + 1))
    assert followed(env, v1) and followed(env, v2)
    hits = [m for _, m in env.logs if "回去看评论区" in m]
    assert len(hits) == 1 and "老张" in hits[0] and "2 个" in hits[0]
    until = time.strftime("%H:%M", time.localtime(NOON - 60 + 2 * 3600))
    assert hits[0].endswith(f"（跟进到 {until}）")


def test_sibling_draft_checks_quota(env):
    vid = prep(env, people=1)
    setv(env, vid, material_status="ready")
    main = rows(env, vid)[0]
    setc(env, main["id"], status="sent", kind="reply", reply_comment_id="c1", reply_nickname="人1")
    t = env.st.db.t
    env.st.db.execute(
        f"INSERT INTO {t('blog_comments')} (owner_id, blogger_id, video_id, helper_id, content, status, created_at,"
        f" kind, reply_slot) VALUES (?, ?, ?, ?, '', 'pending', ?, 'reply', 1)",
        (env.alice["id"], env.blogger, vid, env.helper["id"], NOON))
    env.prompts.clear()
    env.svc.tick()
    sib = rows(env, vid)[1]
    assert (sib["status"], sib["reason"]) == ("skipped", REPLY_FULL)
    assert env.prompts == []


def test_follow_never_replies_same_person_twice(env):
    vid = skipped_video(env, people=2, cands=[cand(1)])
    main = rows(env, vid)[0]
    setc(env, main["id"], status="sent", kind="reply", reply_comment_id="c1", reply_nickname="人1", reason="")
    scan(env, ("o1", COUNT + 1))
    assert followed(env, vid) and len(rows(env, vid)) == 2
    # 只重读评论交回（的路径还没做）：直接改库里的候选，视频改回 ready
    set_cands(env, vid, [cand(1), cand(2)])
    setv(env, vid, material_status="ready", material_refresh="")
    env.svc.tick()
    rs = rows(env, vid)
    assert len(rs) == 2 and rs[1]["status"] == "drafted"
    assert (rs[1]["reply_comment_id"], rs[1]["reply_nickname"]) == ("c2", "人2")
    assert json.loads(env.video(vid)["reply_candidates"])[1]["comment_id"] == "c2"


def test_lowered_people_sibling_counts_unsent_ahead(env):
    """跟进补了 2 条兄弟行（人数 3、主行已发），之后人数调成 2：排在前面没发出的兄弟行也占名额，只写一条。"""
    vid = skipped_video(env, people=3, cands=[cand(1)])
    main = rows(env, vid)[0]
    setc(env, main["id"], status="sent", kind="reply", reply_comment_id="c1", reply_nickname="人1", reason="")
    scan(env, ("o1", COUNT + 1))
    assert [(r["reply_slot"], r["status"]) for r in rows(env, vid)] == [(0, "sent"), (1, "pending"), (2, "pending")]
    set_cands(env, vid, [cand(1), cand(2), cand(3)])
    setv(env, vid, material_status="ready", material_refresh="")
    env.store.update_blogger(env.blogger, reply_people=2)
    env.svc.tick()
    rs = rows(env, vid)
    assert [(r["reply_slot"], r["status"]) for r in rs] == [(0, "sent"), (1, "drafted"), (2, "skipped")]
    assert rs[2]["reason"] == REPLY_FULL
    live = [r for r in rs if r["status"] != "skipped"]
    assert len(live) <= 2 and len({r["reply_comment_id"] for r in live}) == len(live)



def test_drafted_later_slot_counts_for_earlier_pending(env):
    """编号大的兄弟行已写好稿、编号小的退回 pending，又调小了人数：写好的那条随时会发，也占名额，编号小的不写。"""
    vid = skipped_video(env, people=3, cands=[cand(1)])
    main = rows(env, vid)[0]
    setc(env, main["id"], status="sent", kind="reply", reply_comment_id="c1", reply_nickname="人1", reason="")
    add_row(env, vid, 2, "drafted", "c3", "人3")
    sib = add_row(env, vid, 1, "pending", "", "")
    set_cands(env, vid, [cand(1), cand(2), cand(3)])
    env.store.update_blogger(env.blogger, reply_people=2)
    env.svc.tick()
    r = next(x for x in rows(env, vid) if x["id"] == sib)
    assert (r["status"], r["reason"]) == ("skipped", REPLY_FULL)
    assert len([x for x in rows(env, vid) if x["status"] != "skipped"]) <= 2

def test_unsent_row_keeps_count_for_next_scan(env):
    """评论数涨了但还有没发出的行：不跟进、库里评论数不改；行发出后同样的评论数再报一次就跟进。"""
    vid = skipped_video(env, people=3)
    sib = add_row(env, vid, 1, "drafted", "c9", "某人")
    scan(env, ("o1", COUNT + 1))
    assert not followed(env, vid) and env.video(vid)["comment_count"] == COUNT
    setc(env, sib, status="sent")
    scan(env, ("o1", COUNT + 1))
    assert followed(env, vid) and env.video(vid)["comment_count"] == COUNT + 1
    assert (rows(env, vid)[0]["status"], rows(env, vid)[0]["reason"]) == ("pending", "")


def test_follow_error_does_not_break_scan(env, monkeypatch):
    vid = skipped_video(env)

    def boom(*a, **k):
        raise DatabaseError("模拟库出错")
    monkeypatch.setattr(env.svc.store, "raise_comment_count", boom)
    out = scan(env, ("o1", COUNT + 1), ("o2", 3))
    assert out["new_videos"] == 1 and out["queued"] == 1
    assert env.store.video_by_object(env.blogger, "o2") is not None
    assert not followed(env, vid)
    assert any(level == "warn" and "新视频跟进出错" in m for level, m in env.logs)


def test_count_not_stored_when_follow_cannot_matter(env, monkeypatch):
    """博主不跟进、或视频过了跟进期：评论数不写库（「全部」博主每次上千条，不逐条更新）。"""
    vid = skipped_video(env)
    calls = []
    real = env.svc.store.raise_comment_count
    monkeypatch.setattr(env.svc.store, "raise_comment_count", lambda *a: (calls.append(a), real(*a)))
    env.store.update_blogger(env.blogger, reply_share=50)
    scan(env, ("o1", COUNT + 5))
    env.store.update_blogger(env.blogger, reply_share=100, follow_hours=0)
    scan(env, ("o1", COUNT + 6))
    env.store.update_blogger(env.blogger, follow_hours=2)
    late = NOON - 2 * 3600 - 1
    setv(env, vid, published_at=late)
    scan(env, ("o1", COUNT + 7, late))
    assert calls == [] and env.video(vid)["comment_count"] == COUNT
    assert not followed(env, vid)
