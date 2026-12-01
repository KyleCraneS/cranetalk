"""「处理中」的阶段：每条还没写稿（pending）的评论现在在等什么。

阶段由平台照真实流程算（BloggerService.pending_stage），这里每个阶段都同时核对真实行为：
说「等小助手读视频」时，小助手来领任务就能领到这条视频；说「AI 正在写评论」时，后台 tick 真的会写它；
说卡在某处时（电脑离线、暂停、没就绪、AI 次数用完……），后台和小助手确实都不动它。
假时钟、假 AI，沿用 test_blogger_material 的 Env。
"""
from collections import Counter

import pytest

from sph_reply.blogger_service import PROGRESS_STAGES, STAGES, STUCK_STAGES
from test_blogger_material import CAPS, HOUR, NOON, Env, at, cheap_scrypt  # noqa: F401  (cheap_scrypt 是 fixture)


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.store.set_material_cap(e.helper["id"], True)        # 新版小助手：会收集素材（不先领任务，免得马上派走）
    yield e
    e.st.close()


def rows(env):
    return env.store.list_comments(env.alice["id"], "pending")


def stage(env, vid):
    """这条视频的评论现在的 (阶段, 说明)。"""
    cid = env.comment_of(vid)["id"]
    row = next(r for r in rows(env) if r["id"] == cid)
    helpers = {h["id"]: h for h in env.store.list_helpers(env.alice["id"])}
    return env.svc.pending_stage(row, helpers, env.svc.progress_context())


def test_stage_keys_are_split_into_progress_and_stuck():
    assert PROGRESS_STAGES == ("read_wait", "read_busy", "ai_look", "writing")
    assert set(STAGES) == set(PROGRESS_STAGES) | set(STUCK_STAGES) and not set(PROGRESS_STAGES) & set(STUCK_STAGES)


def test_stages_follow_the_material_flow(env):
    vid = env.new_video()
    assert stage(env, vid) == ("read_wait", "")
    assert env.svc.tick() == 0                                          # 真的在等素材：不写稿
    t = env.next()
    assert t["kind"] == "material" and t["video_id"] == vid             # 小助手来领就领到这一条
    assert stage(env, vid)[0] == "read_busy"
    row = next(r for r in rows(env) if r["id"] == env.comment_of(vid)["id"])
    assert row["material_at"] == NOON and row["material_status"] == "busy"      # 页面据此算「已读几分钟」
    env.upload(vid)
    assert stage(env, vid)[0] == "ai_look"
    assert env.svc.process_materials() == 1                             # 平台真的在让 AI 看
    assert env.video(vid)["material_status"] == "ready"
    assert stage(env, vid)[0] == "writing"
    assert env.svc.tick() == 1 and env.comment_of(vid)["status"] == "drafted"


def test_old_helper_without_material_cap_writes_from_text(env):
    env.store.set_material_cap(env.helper["id"], False)
    vid = env.new_video()
    st, hint = stage(env, vid)
    assert st == "writing" and "旧版" in hint and "不读视频" in hint
    assert env.svc.tick() == 1 and env.comment_of(vid)["status"] == "drafted"


def test_read_video_off_writes_from_text(env):
    env.cfg["read_video"] = False
    vid = env.new_video()
    st, hint = stage(env, vid)
    assert st == "writing" and "读视频" in hint
    assert env.svc.tick() == 1 and env.comment_of(vid)["status"] == "drafted"


def test_waited_too_long_writes_from_text(env):
    vid = env.new_video()
    env.now += 6 * HOUR + 1
    st, hint = stage(env, vid)
    assert st == "writing" and "6 小时" in hint
    assert env.svc.tick() == 1 and env.comment_of(vid)["status"] == "drafted"


def test_fallback_material_writes_with_comments(env):
    vid = env.new_video()
    assert env.next()["kind"] == "material"
    env.upload(vid, frames=[], audio=b"", audio_format="")             # 什么文件都没交回 → fallback
    assert env.video(vid)["material_status"] == "fallback"
    st, hint = stage(env, vid)
    assert st == "writing" and "没读到视频" in hint


def test_ai_quota_used_up(env):
    env.store.update_helper(env.helper["id"], ai_per_hour=0)            # 这台电脑本小时 AI 次数用完
    vid = env.new_video()
    assert env.next()["kind"] == "material"
    env.upload(vid)
    st, hint = stage(env, vid)
    assert st == "ai_quota" and "次数" in hint
    assert env.svc.process_materials() == 0 and env.video(vid)["material_status"] == "uploaded"   # 真的没看
    env.cfg["read_video"] = False
    vid2 = env.new_video("o2")
    assert stage(env, vid2)[0] == "ai_quota"
    assert env.svc.tick() == 0 and env.comment_of(vid2)["status"] == "pending"                  # 真的没写


def test_no_ai_and_ai_backoff(env):
    env.cfg["read_video"] = False
    vid = env.new_video()
    real = env.svc.completer
    env.svc.completer = lambda: None                                    # 还没配置 AI
    st, hint = stage(env, vid)
    assert st == "no_ai" and "配置" in hint
    assert env.svc.tick() == 0
    env.svc.completer = real
    env.svc._ai_wait_until = env.now + 100                              # AI 刚出错，退避中
    assert stage(env, vid)[0] == "ai_retry"
    assert env.svc.tick() == 0
    env.svc._ai_wait_until = 0
    assert stage(env, vid)[0] == "writing" and env.svc.tick() == 1


def test_waiting_for_the_helper_explains_why_it_does_not_come(env):
    vid = env.new_video()
    hid = env.helper["id"]
    env.store.update_helper(hid, last_seen_at=NOON - 91)                # 离线
    st, hint = stage(env, vid)
    assert st == "pc_offline" and "离线" in hint
    assert env.svc.tick() == 0
    env.store.update_helper(hid, last_seen_at=env.now)

    env.store.update_helper(hid, paused_until=NOON + 60, pause_reason="评论受限或操作频繁，已暂停 24 小时")
    st, hint = stage(env, vid)
    assert st == "pc_paused" and "评论受限" in hint
    assert env.next()["kind"] == "idle"
    env.store.update_helper(hid, paused_until=0, pause_reason="")

    env.store.update_helper(hid, page_ready=0)                          # 环境没就绪
    st, hint = stage(env, vid)
    assert st == "pc_not_ready" and "视频号" in hint
    assert env.next()["kind"] == "idle"
    env.store.update_helper(hid, page_ready=1)

    assert stage(env, vid)[0] == "read_wait"
    assert env.next()["video_id"] == vid

    env.now = at(21)                                                    # 没有静默时段，深夜发现的视频照样排队读
    late = env.new_video("q1")
    env.now = at(22) + 60
    env.store.update_helper(hid, last_seen_at=env.now)                  # 小助手一直在线
    st, hint = stage(env, late)                                       # 还没等满 6 小时：仍在等素材（等小助手读）
    assert st == "read_wait" and "静默" not in hint and "22:00" not in hint
    assert stage(env, vid)[0] == "writing"                              # 中午那条已等满 6 小时：先按文案写
    assert env.svc.tick() == 1
    assert env.comment_of(vid)["status"] == "drafted" and env.comment_of(late)["status"] == "pending"


def test_switches_off_stop_everything(env):
    vid = env.new_video()
    env.store.update_blogger(env.blogger, enabled=0)
    st, hint = stage(env, vid)
    assert st == "blogger_off" and "暂停" in hint
    assert env.svc.tick() == 0 and env.next()["kind"] != "material"
    env.store.update_blogger(env.blogger, enabled=1)
    env.store.update_helper(env.helper["id"], auto_enabled=0)
    st, hint = stage(env, vid)
    assert st == "auto_off" and "自动评论" in hint
    assert env.svc.tick() == 0 and env.next()["kind"] == "idle"


def test_progress_counts_match_the_rows(env):
    env.cfg["material_per_hour"] = 100
    looked = env.new_video("o1")
    assert env.next()["video_id"] == looked
    env.upload(looked)                                                  # o1：AI 看视频
    busy = env.new_video("o2")
    assert env.next()["video_id"] == busy                               # o2：正在读
    env.new_video("o3")                                                 # o3：等小助手读（同时只读一个）
    done = env.new_video("o4")
    env.store.set_material(done, "wait", material_status="ready")      # o4：写评论
    helpers = env.store.list_helpers(env.alice["id"])
    got = env.svc.progress(env.alice["id"], helpers)
    by_id = {h["id"]: h for h in helpers}
    ctx = env.svc.progress_context()
    want = Counter(env.svc.pending_stage(r, by_id, ctx)[0] for r in rows(env))
    assert want == Counter({"read_busy": 1, "ai_look": 1, "read_wait": 1, "writing": 1})
    assert got["total"] == 4 and got["stages"] == {k: want.get(k, 0) for k in STAGES}
    assert env.svc.progress(env.bob["id"], [])["total"] == 0           # 只算自己的


# ---- 小助手控制台：读视频这一步为什么没派 ----

def test_idle_reason_while_previous_material_is_not_back(env):
    vid = env.new_video("o1")
    assert env.next()["video_id"] == vid                                # 14:00 派出
    env.new_video("o2")
    t = env.next()
    assert t["kind"] == "idle" and t["why"] == "上一个视频的素材还没交回，约 14:20 还没交回就重新读"   # MATERIAL_TIMEOUT 1200 秒


def test_idle_reason_when_material_hour_is_used_up(env):
    env.store.update_helper(env.helper["id"], material_per_hour=1)
    vid = env.new_video("o1")
    assert env.next()["video_id"] == vid
    env.upload(vid)
    env.new_video("o2")
    t = env.next()
    assert t["kind"] == "idle" and t["why"] == "这个小时已经读了 1 个视频，15:00 后接着读"


def test_material_per_hour_defaults_to_60(env):
    """使用者 ：每台电脑每小时最多读 60 个视频（原来 10 个）。配置里没写时也按 60。"""
    from sph_reply.config import DEFAULTS
    assert DEFAULTS["blogger"]["material_per_hour"] == 60
    env.cfg.pop("material_per_hour", None)
    for i in range(60):
        vid = env.new_video(f"o{i}")
        assert env.next()["video_id"] == vid
        env.upload(vid)
    env.new_video("o60")
    t = env.next()
    assert t["kind"] == "idle" and t["why"] == "这个小时已经读了 60 个视频，15:00 后接着读"


# ---- 修正 1----

def scan(env, helper, blogger, oid):
    """某台电脑看了某个博主的主页，报上来一条新视频（入库、排一条 pending 评论）。返回视频 id。"""
    env.svc.scan_result(env.store.get_helper(helper["id"]), blogger, ok=True, videos=[
        {"object_id": oid, "nonce_id": "n-" + oid, "description": "文案", "published_at": env.now - 60}])
    return env.store.video_by_object(blogger, oid)["id"]


def test_busy_material_on_offline_pc_says_offline(env):
    """M-8：素材派出去后电脑断线，不再显示「小助手正在读视频 · 已读 N 分钟」，直接说电脑离线。"""
    vid = env.new_video()
    assert env.next()["video_id"] == vid
    env.now += 5 * 60
    env.store.update_helper(env.helper["id"], last_seen_at=env.now)
    assert stage(env, vid) == ("read_busy", "")                          # 电脑还在线：照常在读
    env.store.update_helper(env.helper["id"], last_seen_at=env.now - 91)
    st, hint = stage(env, vid)
    assert st == "pc_offline" and "离线" in hint
    env.store.update_helper(env.helper["id"], status="revoked")          # 电脑被移除：同样交不回素材
    st, hint = stage(env, vid)
    assert st == "pc_offline" and "移除" in hint


def test_material_per_hour_zero_is_stuck_not_waiting(env):
    """M-8 附注：每小时读视频上限配成 0 时永远不派素材任务，不能显示成「等小助手读视频」。"""
    env.store.update_helper(env.helper["id"], material_per_hour=0)       # 这台电脑每小时读视频的上限是 0
    vid = env.new_video()
    st, hint = stage(env, vid)
    assert st == "read_off" and st in STUCK_STAGES and "上限是 0" in hint
    t = env.next()
    assert t["kind"] == "idle" and "视频都读完了" not in t["why"]          # 真的不派，也不说「读完了」（M-13）
    assert env.svc.tick() == 0                                          # 6 小时内也不写稿
    env.now += 6 * HOUR + 1
    assert stage(env, vid)[0] == "writing" and env.svc.tick() == 1      # 等满了按文案写


def test_idle_reason_says_all_read_only_when_videos_are_read(env):
    """M-13：会读视频时才说「视频都读完了」；旧版小助手、平台没开读视频时只说下次什么时候看主页。"""
    env.store.update_blogger(env.blogger, next_scan_at=NOON + 45 * 60)   # 14:45
    t = env.next()
    assert t["kind"] == "idle" and t["why"] == "视频都读完了，下次看博主主页约 14:45"
    assert env.next(caps=frozenset())["why"] == "下次看博主主页约 14:45"   # 旧版小助手：不读视频
    env.cfg["read_video"] = False                                       # 平台没开读视频
    assert env.next()["why"] == "下次看博主主页约 14:45"


def test_progress_groups_match_rows_for_stuck_late_and_missing(env):
    """M-11、M-16：分组计数和逐条判断，在卡住的阶段、等素材超时、视频行缺失时都一致。"""
    t = env.st.db.t
    env.new_video("o1")                                                 # 等小助手读
    late = env.new_video("o2")
    env.store.db.execute(f"UPDATE {t('blog_videos')} SET found_at = ? WHERE id = ?", (NOON - 7 * HOUR, late))
    gone = env.new_video("o3")
    env.store.db.execute(f"DELETE FROM {t('blog_videos')} WHERE id = ?", (gone,))     # 视频行缺失（旧数据）
    off = env.store.add_blogger(env.alice["id"], env.helper["id"], "v2_off", "暂停的", NOON, auto_send=0)
    scan(env, env.helper, off, "p1")
    env.store.update_blogger(off, enabled=0)                            # 博主已暂停
    pc2 = env.new_helper(env.alice)
    env.store.set_material_cap(pc2["id"], True)
    b2 = env.store.add_blogger(env.alice["id"], pc2["id"], "v2_b2", "二号", NOON, auto_send=0)
    scan(env, pc2, b2, "q1")
    env.store.update_helper(pc2["id"], last_seen_at=NOON - 91)          # 博主那台电脑离线
    pc3 = env.new_helper(env.alice)
    b3 = env.store.add_blogger(env.alice["id"], pc3["id"], "v2_b3", "三号", NOON, auto_send=0)
    scan(env, pc3, b3, "r1")
    env.store.update_helper(pc3["id"], auto_enabled=0)                  # 总开关关着
    helpers = env.store.list_helpers(env.alice["id"])
    by_id = {h["id"]: h for h in helpers}
    ctx = env.svc.progress_context()
    want = Counter(env.svc.pending_stage(r, by_id, ctx)[0] for r in rows(env))
    assert want == Counter({"read_wait": 2, "writing": 1, "blogger_off": 1, "pc_offline": 1, "auto_off": 1})
    got = env.svc.progress(env.alice["id"], helpers)
    assert got["total"] == 6 and got["stages"] == {k: want.get(k, 0) for k in STAGES}
    for h in helpers:                                                   # 每台电脑读视频上限都是 0：两边都算卡住
        env.store.update_helper(h["id"], material_per_hour=0)
    helpers = env.store.list_helpers(env.alice["id"])
    by_id = {h["id"]: h for h in helpers}
    want = Counter(env.svc.pending_stage(r, by_id, env.svc.progress_context())[0] for r in rows(env))
    # 电脑的设置挡住读视频：离线那台的也先说这个（电脑修好了也不会读）
    assert want["read_off"] == 3 and "read_wait" not in want and "pc_offline" not in want
    assert env.svc.progress(env.alice["id"], helpers)["stages"] == {k: want.get(k, 0) for k in STAGES}
