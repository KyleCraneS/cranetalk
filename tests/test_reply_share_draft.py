"""评论博主的回复比例、门槛（写稿主行）：比例 100 只回复、不发一级评论；门槛、比例按博主设置。假 rng、假 completer。"""
from collections import Counter

import pytest

from sph_reply.blogger_service import (REPLY_ALL, REPLY_ALL_OLD_HELPER, REPLY_MIN_HELPER, REPLY_NO_ONE,
                                       REPLY_NO_READ, want_reply)
from test_blogger_material import HOUR, NOON, REPLY, cheap_scrypt  # noqa: F401  (autouse fixture)
from test_blogger_reply_draft import Rng, cand, env, setup_video  # noqa: F401  (env 是 fixture)

SHORT = [cand(1, content="👍👍！"), cand(2, content="太短")]      # 全都不够 4 个字：没人可回


def run(env, rng, *, share=50, threshold=20, count=21, cands=None, oid="o1", force=0, expect=1, before=None):
    """按博主设置建一个视频、写一轮稿，返回这个视频的评论行。before(env, vid) 在写稿前调整数据。"""
    env.store.update_blogger(env.blogger, reply_share=share, reply_threshold=threshold)
    env.svc.rng = rng
    vid = setup_video(env, count, cands, oid=oid)
    t = env.st.db.t
    env.st.db.execute(f"UPDATE {t('blog_comments')} SET force_comment = ? WHERE video_id = ?", (force, vid))
    if before:
        before(env, vid)
    assert env.svc.tick() == expect
    return env.comment_of(vid)


def set_video(env, vid, **fields):
    t = env.st.db.t
    sets = ", ".join(f"{k} = ?" for k in fields)
    env.st.db.execute(f"UPDATE {t('blog_videos')} SET {sets} WHERE id = ?", (*fields.values(), vid))


def stage_of(env, vid):
    cid = env.comment_of(vid)["id"]
    row = next(r for r in env.store.list_comments(env.alice["id"], "pending") if r["id"] == cid)
    helpers = {h["id"]: h for h in env.store.list_helpers(env.alice["id"])}
    return env.svc.pending_stage(row, helpers, env.svc.progress_context())


# ---- 选择函数 ----

def test_want_reply_uses_share_and_threshold():
    assert REPLY_ALL == 100
    assert want_reply(5, Rng((0.99,)), share=100, threshold=20)        # 100：不看门槛、不抽签
    assert not want_reply(500, Rng((0.0,)), share=0)
    assert want_reply(11, Rng((0.69,)), share=70, threshold=10) and not want_reply(10, Rng((0.0,)), share=70, threshold=10)
    assert not want_reply(11, Rng((0.70,)), share=70, threshold=10)


def test_reason_texts_verbatim():
    assert REPLY_NO_ONE == "评论区没有可回复的评论，按设置不发一级评论"
    assert REPLY_NO_READ == "没读到评论区，按设置不发一级评论"
    assert REPLY_ALL_OLD_HELPER == f"这台电脑的小助手版本太旧，不能回复评论：请更新到 {REPLY_MIN_HELPER} 或以上"


# ---- 比例低于 100 ----

def test_default_settings_behave_like_before(env):
    assert run(env, Rng((0.1,)), count=21)["kind"] == "reply"
    assert run(env, Rng((0.0,)), count=20, oid="o2")["kind"] == "comment"


def test_threshold_zero_applies_share_to_small_videos(env):
    c = run(env, Rng((0.1,)), share=50, threshold=0, count=3)
    assert c["kind"] == "reply" and c["reply_comment_id"] == "c1"


def test_share_zero_never_replies(env):
    assert run(env, Rng((0.0,)), share=0, threshold=0, count=500)["kind"] == "comment"


# ---- 比例 100：只回复 ----

def test_share_all_replies_on_small_video(env):
    c = run(env, Rng((0.99,)), share=100, count=0)
    assert (c["kind"], c["reply_comment_id"], c["content"]) == ("reply", "c1", REPLY)


def test_share_all_no_candidate_skips(env):
    c = run(env, Rng((0.1,)), share=100, cands=SHORT, expect=0)
    assert c["status"] == "skipped" and c["reason"] == REPLY_NO_ONE and c["content"] == ""
    assert env.prompts == []                                            # 没调 AI、没有一级评论稿


def test_share_all_fallback_material_skips_as_unread(env):
    c = run(env, Rng((0.1,)), share=100, cands=[], expect=0,
            before=lambda e, vid: set_video(e, vid, material_status="fallback"))
    assert c["status"] == "skipped" and c["reason"] == REPLY_NO_READ and env.prompts == []


def test_share_all_waits_for_material(env):
    def waiting(e, vid):                       # 读视频开着、电脑能收集素材、素材还在等、视频发现已超过 6 小时
        e.store.set_material_cap(e.helper["id"], True)
        set_video(e, vid, material_status="wait", found_at=NOON - 7 * HOUR)
    c = run(env, Rng((0.1,)), share=100, expect=0, before=waiting)
    assert c["status"] == "pending" and env.prompts == []
    assert stage_of(env, c["video_id"])[0] == "read_wait"               # 不说「等超时、AI 先按文案写」
    env.store.update_blogger(env.blogger, reply_share=50)               # 同样条件、比例 50：照旧超时放行
    env.svc.rng = Rng((0.9,))
    assert env.svc.tick() == 1
    c = env.comment_of(c["video_id"])
    assert c["status"] == "drafted" and c["kind"] == "comment"


def test_share_all_ready_material_is_drafted(env):
    def ready(e, vid):
        e.store.set_material_cap(e.helper["id"], True)
        set_video(e, vid, material_status="ready", found_at=NOON)
    assert run(env, Rng((0.1,)), share=100, before=ready)["kind"] == "reply"


def test_share_all_without_reading_skips_now(env):
    env.vision_on = False                      # 没有看图 AI：_reading() 为假，没有素材可等
    c = run(env, Rng((0.1,)), share=100, cands=[], expect=0)
    assert c["status"] == "skipped" and c["reason"] == REPLY_NO_READ and env.prompts == []


def test_share_all_without_reading_still_uses_stored_candidates(env):
    env.vision_on = False                      # 以前读到的候选还在：照样回复
    assert run(env, Rng((0.1,)), share=100)["kind"] == "reply"


def test_share_all_old_helper_waits_with_reason(env):
    env.store.update_helper(env.helper["id"], version="20261116-h10")
    c = run(env, Rng((0.1,)), share=100, expect=0)
    assert c["status"] == "pending" and c["reason"] == "" and env.prompts == []
    assert REPLY_ALL_OLD_HELPER in stage_of(env, c["video_id"])[1]
    # 进度摘要（分组 SQL）和逐条算的阶段一致
    rows = env.store.list_comments(env.alice["id"], "pending")
    helpers = env.store.list_helpers(env.alice["id"])
    by_id = {h["id"]: h for h in helpers}
    ctx = env.svc.progress_context()
    want = Counter(env.svc.pending_stage(r, by_id, ctx)[0] for r in rows)
    got = env.svc.progress(env.alice["id"], helpers)["stages"]
    assert {k: v for k, v in got.items() if v} == dict(want)


def test_share_low_old_helper_still_writes_comment(env):
    env.store.update_helper(env.helper["id"], version="20261116-h10")
    assert run(env, Rng((0.1,)), share=99, threshold=0)["kind"] == "comment"


def test_share_all_ignores_force_comment(env):
    assert run(env, Rng((0.1,)), share=100, force=1)["kind"] == "reply"


# ---- 跳过时让出那个人（5.2 第 7a 条） ----

def test_skip_clears_target_fields(env):
    def had_target(e, vid):                    # 以前写成回复、回到待写稿；那条评论已不在，也没有别人可回
        t = e.st.db.t
        e.st.db.execute(f"UPDATE {t('blog_comments')} SET kind = 'reply', reply_comment_id = 'c99',"
                        f" reply_nickname = '旧昵称', reply_content = '旧内容' WHERE video_id = ?", (vid,))
    c = run(env, Rng((0.1,)), share=100, cands=SHORT, expect=0, before=had_target)
    assert c["status"] == "skipped" and c["kind"] == "reply"
    assert c["reply_comment_id"] == "" and c["reply_nickname"] == ""


def test_same_wechat_skip_clears_target_fields(env):
    env.store.update_blogger(env.blogger, skip_commented=1)
    env.svc._commented_by = lambda rows: {int(r["id"]) for r in rows}      # 假装这个微信都评论过
    def had_target(e, vid):
        t = e.st.db.t
        e.st.db.execute(f"UPDATE {t('blog_comments')} SET kind = 'reply', reply_comment_id = 'c1',"
                        f" reply_nickname = '人1' WHERE video_id = ?", (vid,))
    c = run(env, Rng((0.1,)), expect=0, before=had_target)
    assert c["status"] == "skipped" and c["kind"] == "reply" and c["reply_comment_id"] == "" and c["reply_nickname"] == ""


def test_skip_comment_refuses_maybe_sent_rows(env):
    vid = setup_video(env, 21)
    cid = env.comment_of(vid)["id"]
    for status in ("sent", "sending", "failed"):
        with pytest.raises(ValueError):
            env.store.skip_comment(cid, status, "x")


# ---- 修复第 1 轮：比例 100 + 旧小助手卡住的行不占 pending_for_drafting 的 200 条 ----

def test_stuck_old_helper_rows_do_not_block_older_videos(env):
    env.vision_on = False                      # 读视频关着：wait_seconds = 0，卡住的行每轮都会被取到
    env.store.update_helper(env.helper["id"], version="20261116-h10")
    env.store.update_blogger(env.blogger, reply_share=100)
    for i in range(205):                       # 205 条比例 100、旧小助手的待写稿，视频都比下面那条新
        vid = env.store.add_video(env.blogger, f"s{i}", NOON, published_at=NOON - i)
        env.store.add_comment(env.alice["id"], env.blogger, vid, env.helper["id"], "", "pending", NOON)
    other = env.store.add_blogger(env.alice["id"], env.helper["id"], "v2_other", "别人", NOON - 100, auto_send=0)
    env.store.update_blogger(other, next_scan_at=NOON + 10 ** 7)
    old_vid = env.store.add_video(other, "old", NOON, description="今天讲讲怎么做红烧肉", published_at=NOON - 10 ** 6)
    env.store.add_comment(env.alice["id"], other, old_vid, env.helper["id"], "", "pending", NOON)
    env.svc.rng = Rng((0.9,))
    assert env.svc.tick() == 1
    c = env.comment_of(old_vid)
    assert c["status"] == "drafted" and c["kind"] == "comment"
    stuck = env.store.list_comments(env.alice["id"], "pending", blogger_id=env.blogger, limit=1)[0]
    helpers = {h["id"]: h for h in env.store.list_helpers(env.alice["id"])}
    assert env.svc.pending_stage(stuck, helpers, env.svc.progress_context())[1] == REPLY_ALL_OLD_HELPER


def test_pending_for_drafting_excludes_given_old_helpers(env):
    env.store.update_blogger(env.blogger, reply_share=100)
    vid = setup_video(env, 21)
    assert any(r["video_id"] == vid for r in env.store.pending_for_drafting(200))
    assert any(r["video_id"] == vid for r in env.store.pending_for_drafting(200, old_helpers=set()))
    assert not any(r["video_id"] == vid for r in env.store.pending_for_drafting(200, old_helpers={env.helper["id"]}))
    env.store.update_blogger(env.blogger, reply_share=99)          # 比例低于 100：旧小助手照旧写一级评论，不排除
    assert any(r["video_id"] == vid for r in env.store.pending_for_drafting(200, old_helpers={env.helper["id"]}))


# ---- 终审修复 1：比例 100 + 电脑每小时读 0 个视频、material_wait_hours = 0 ----

def test_share_all_zero_reads_per_hour_skips_as_unread(env):
    env.store.update_blogger(env.blogger, reply_share=100)
    env.svc.rng = Rng((0.1,))
    env.store.set_material_cap(env.helper["id"], True)
    env.store.update_helper(env.helper["id"], material_per_hour=0)      # 这台电脑永远不派读视频任务
    vid = setup_video(env, 21, cands=[])
    set_video(env, vid, material_status="wait", found_at=NOON)
    stage, text = stage_of(env, vid)
    assert stage == "read_off" and "AI 按文案写" not in text and "跳过" in text
    assert env.svc.tick() == 0
    c = env.comment_of(vid)
    assert c["status"] == "skipped" and c["reason"] == REPLY_NO_READ and env.prompts == []


def test_share_low_zero_reads_per_hour_still_waits_out(env):
    env.store.update_blogger(env.blogger, reply_share=50)               # 比例低于 100：照旧等超时后按文案写
    env.store.set_material_cap(env.helper["id"], True)
    env.store.update_helper(env.helper["id"], material_per_hour=0)
    vid = setup_video(env, 21, cands=[])
    set_video(env, vid, material_status="wait", found_at=NOON)
    stage, text = stage_of(env, vid)
    assert stage == "read_off" and "AI 按文案写" in text
    assert env.svc.tick() == 0 and env.comment_of(vid)["status"] == "pending"


def test_share_all_zero_reads_busy_material_keeps_waiting(env):
    env.store.update_blogger(env.blogger, reply_share=100)              # 已经派出去的素材：等它交回，不跳过
    env.store.set_material_cap(env.helper["id"], True)
    env.store.update_helper(env.helper["id"], material_per_hour=0)
    vid = setup_video(env, 21, cands=[])
    set_video(env, vid, material_status="busy", found_at=NOON, material_at=NOON)
    assert env.svc.tick() == 0 and env.comment_of(vid)["status"] == "pending"


def test_share_all_waits_for_material_even_when_wait_hours_zero(env):
    env.cfg["material_wait_hours"] = 0          # 不等素材：比例 100 仍要等素材读完，不能直接跳过
    env.store.update_blogger(env.blogger, reply_share=100)
    env.svc.rng = Rng((0.1,))
    env.store.set_material_cap(env.helper["id"], True)
    vid = setup_video(env, 21, cands=[])
    set_video(env, vid, material_status="wait", found_at=NOON)
    assert env.svc.tick() == 0
    c = env.comment_of(vid)
    assert c["status"] == "pending" and env.prompts == []
    assert stage_of(env, vid)[0] == "read_wait"
    env.store.update_blogger(env.blogger, reply_share=50)               # 比例低于 100：不等素材，照旧马上写
    env.svc.rng = Rng((0.9,))
    assert env.svc.tick() == 1 and env.comment_of(vid)["kind"] == "comment"
