"""任务带发布时间；换 h10 小助手后，读不到视频、只按文案写的评论重新读视频再写（每台电脑一次）。"""
import pytest

from sph_reply.blogger_service import BloggerService
from tests.test_blogger_material import CAPS, NOON, Env

BLIND_NOTE = "拿不到作品媒体信息：评论详情和主页第一页都没有这条作品"
PAGES_NOTE = "博主主页：主页翻了 3 页也没有这条作品"
READ_FAIL = "发评论前读取视频信息失败：博主主页：主页翻了 3 页也没有这条作品（评论没有发出）"


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.st.close()


def blind(env, oid, *, status="approved", note=PAGES_NOTE, approved_by=None, reason="", helper=None, mat="fallback"):
    """造一条「读不到视频、只按文案写」的评论：视频 fallback、评论是 status。返回 (视频 id, 评论 id)。"""
    helper = helper or env.helper
    vid = env.new_video(oid) if helper["id"] == env.helper["id"] else None
    if vid is None:
        vid = env.store.add_video(env.blogger, oid, env.now, "n-" + oid, "文案", env.now - 60)
        env.store.add_comment(env.alice["id"], env.blogger, vid, helper["id"], "", "pending", env.now)
    t = env.st.db.t
    env.st.db.execute(f"UPDATE {t('blog_videos')} SET material_status = ?, material_note = ?, material_tries = 2,"
                      f" summary = '旧摘要', hot_comments = '[1]', material_used = 'x' WHERE id = ?", (mat, note, vid))
    row = env.st.db.one(f"SELECT id FROM {t('blog_comments')} WHERE video_id = ? AND helper_id = ?",
                        (vid, helper["id"]))
    env.st.db.execute(f"UPDATE {t('blog_comments')} SET status = ?, content = '旧稿', reason = ?, approved_by = ?,"
                      f" send_now_at = ?, claimed_at = ? WHERE id = ?",
                      (status, reason, approved_by, 0 if status == "approved" else 5, env.now, row["id"]))
    return vid, row["id"]


def poll(env, version, helper=None):
    # next_comment_at 推到很后面：排队的评论这几次轮询不会被领走（领走了就不是 approved 了，测不出来）
    env.store.update_helper((helper or env.helper)["id"], version=version, next_comment_at=NOON + 10 ** 6)
    return env.next(helper=helper)


def cm(env, cid):
    return env.store.get_comment(cid)


def test_tasks_carry_published_at(env):
    vid = env.new_video("o1", published=NOON - 5000)
    t = env.next()
    assert t["kind"] == "material" and t["published_at"] == NOON - 5000
    env.upload(vid)
    env.svc.tick()
    cid = env.comment_of(vid)["id"]
    env.store.transition_comment(cid, "drafted", "approved")
    t = env.next()
    assert t["kind"] == "comment" and t["video"]["published_at"] == NOON - 5000
    assert t["video"]["object_id"] == "o1"


def test_h9_does_not_reset_h10_does_once(env):
    vid, cid = blind(env, "o1")
    poll(env, "20261116-h9")
    assert cm(env, cid)["status"] == "approved" and env.video(vid)["material_status"] == "fallback"
    poll(env, "20261116-h10")
    c, v = cm(env, cid), env.video(vid)
    assert c["status"] == "pending"
    assert c["content"] == "" and c["send_now_at"] == 0 and c["claimed_at"] == 0
    assert v["material_status"] in ("wait", "busy")      # 同一次轮询可能已把它派出去读
    assert v["summary"] == "" and v["hot_comments"] == "" and v["material_used"] == ""
    assert v["material_note"] == ""
    assert env.h()["reread_done"] == 1
    n_logs = len([m for _l, m in env.logs if "重新读视频再写" in m])
    assert n_logs == 1
    # 再把另一条改回 fallback：不会再被重置
    vid2, cid2 = blind(env, "o2")
    poll(env, "20261116-h10")
    assert cm(env, cid2)["status"] == "approved" and env.video(vid2)["material_status"] == "fallback"
    assert len([m for _l, m in env.logs if "重新读视频再写" in m]) == 1


def test_newer_versions_also_reset(env):
    vid, cid = blind(env, "o1")
    poll(env, "20261117-h1")
    assert cm(env, cid)["status"] == "pending"


@pytest.mark.parametrize("note", [BLIND_NOTE, PAGES_NOTE, f"读取失败；{PAGES_NOTE}"])
def test_both_blind_notes_reset(env, note):
    vid, cid = blind(env, "o1", note=note)
    poll(env, "20261116-h10")
    assert cm(env, cid)["status"] == "pending"


@pytest.mark.parametrize("status", ["pending", "drafted", "flagged", "approved"])
def test_unsent_statuses_reset(env, status):
    vid, cid = blind(env, "o1", status=status)
    poll(env, "20261116-h10")
    assert cm(env, cid)["status"] == "pending"


def test_failed_read_fail_reason_reset(env):
    vid, cid = blind(env, "o1", status="failed", reason=READ_FAIL)
    poll(env, "20261116-h10")
    c = cm(env, cid)
    assert c["status"] == "pending" and c["reason"] == ""


@pytest.mark.parametrize("status,reason", [
    ("sent", ""), ("sending", ""), ("skipped", ""),
    ("failed", "结果未确认：小助手 10 分钟没有回报"), ("failed", "风控：评论受限"), ("failed", "发送失败"),
])
def test_other_states_untouched(env, status, reason):
    vid, cid = blind(env, "o1", status=status, reason=reason)
    poll(env, "20261116-h10")
    c = cm(env, cid)
    assert c["status"] == status and c["reason"] == reason and c["content"] == "旧稿"
    assert env.video(vid)["material_status"] == "fallback" and env.video(vid)["summary"] == "旧摘要"
    assert not [m for _l, m in env.logs if "重新读视频再写" in m]       # 0 条不写事件
    assert env.h()["reread_done"] == 1                                # 但标记照写


def test_human_approved_untouched(env):
    vid, cid = blind(env, "o1", approved_by=env.alice["id"])
    poll(env, "20261116-h10")
    assert cm(env, cid)["status"] == "approved" and cm(env, cid)["content"] == "旧稿"
    assert env.video(vid)["material_status"] == "fallback"


def test_other_fallback_reasons_untouched(env):
    vid, cid = blind(env, "o1", note="等视频素材超过 2 小时，AI 先按文案写")
    vid2, cid2 = blind(env, "o2", note="", mat="ready")
    poll(env, "20261116-h10")
    assert cm(env, cid)["status"] == "approved" and cm(env, cid2)["status"] == "approved"
    assert env.video(vid)["material_status"] == "fallback"


def test_only_reporting_helper_processed(env):
    other = env.new_helper(env.alice)
    vid1, c1 = blind(env, "o1")
    vid2, c2 = blind(env, "o2", helper=other)
    poll(env, "20261116-h10")
    assert cm(env, c1)["status"] == "pending"
    assert cm(env, c2)["status"] == "approved" and env.video(vid2)["material_status"] == "fallback"
    assert env.h(other)["reread_done"] == 0
    poll(env, "20261116-h10", helper=other)
    assert cm(env, c2)["status"] == "pending" and env.h(other)["reread_done"] == 1


def test_shared_video_other_helper_comment_untouched(env):
    """同一条视频两台电脑各一条评论：只处理报 h10 的那台，另一台的评论不动。"""
    other = env.new_helper(env.alice)
    vid, c1 = blind(env, "o1")
    c2 = env.store.add_comment(env.alice["id"], env.blogger, vid, other["id"], "旧稿2", "approved", env.now)
    poll(env, "20261116-h10")
    assert cm(env, c1)["status"] == "pending"
    assert cm(env, c2)["status"] == "approved" and cm(env, c2)["content"] == "旧稿2"


@pytest.mark.parametrize("auto,target", [(1, "approved"), (0, "drafted")])
def test_reset_flows_through_existing_pipeline(env, auto, target):
    env.store.update_blogger(env.blogger, auto_send=auto)
    vid, cid = blind(env, "o1")
    t = poll(env, "20261116-h10")
    assert t["kind"] == "material" and t["video_id"] == vid and t["published_at"] == env.video(vid)["published_at"]
    env.upload(vid)
    env.svc.tick()
    c = cm(env, cid)
    assert env.video(vid)["material_status"] == "ready"
    assert c["status"] == target and c["content"] and c["approved_by"] is None
    assert "<video_summary>" in env.prompts[-1][1]


# ---- 修正轮 1：found_at 重新计时（C1）、按派任务顺序错开（I1）、分批更新（I2） ----

def bulk_blind(env, n, *, published_base=None):
    """直接入库 n 条读不到视频的 approved 评论（视频发布时间依次变早：第 0 条最新）。返回 [(视频 id, 评论 id)]。"""
    t = env.st.db.t
    base = env.now - 1000 if published_base is None else published_base
    out = []
    for i in range(n):
        vid = env.store.add_video(env.blogger, f"b{i}", env.now - 10 * 3600, f"n{i}", "文案", base - i)
        cid = env.store.add_comment(env.alice["id"], env.blogger, vid, env.helper["id"], "旧稿", "approved", env.now)
        out.append((vid, cid))
    env.st.db.execute(f"UPDATE {t('blog_videos')} SET material_status = 'fallback', material_note = ?,"
                      f" material_tries = 2", (PAGES_NOTE,))
    return out


def test_reset_restarts_wait_clock_so_tick_does_not_draft_from_copy(env):
    vid, cid = blind(env, "o1")
    env.st.db.execute(f"UPDATE {env.st.db.t('blog_videos')} SET found_at = ? WHERE id = ?", (env.now - 10 * 3600, vid))
    poll(env, "20261116-h10")
    assert env.video(vid)["found_at"] >= env.now
    assert env.svc.tick() == 0                                          # 视频发现很久了，但重置后重新计时：不按文案写
    assert cm(env, cid)["status"] == "pending" and not env.prompts
    env.upload(vid)
    assert env.svc.tick() == 1
    assert cm(env, cid)["status"] == "drafted" and "<video_summary>" in env.prompts[-1][1]


def test_found_at_staggered_in_dispatch_order_and_not_late(env):
    env.cfg["material_per_hour"] = 60
    rows = bulk_blind(env, 130)
    poll(env, "20261116-h10")
    found = {vid: env.video(vid)["found_at"] for vid, _ in rows}
    assert found[rows[0][0]] == env.now and found[rows[59][0]] == env.now
    assert found[rows[60][0]] - found[rows[0][0]] == 3600                # 第 0 条和第 60 条相差 1 小时
    assert found[rows[120][0]] == env.now + 2 * 3600
    # 分组统计：未来的 found_at 不算等素材超时
    cutoff = env.now - env.svc._material_wait()
    groups = env.store.pending_groups(env.alice["id"], cutoff)
    assert groups and all(not g["waited_out"] for g in groups)
    assert env.svc.tick() == 0                                          # 一条都不会被按文案写


def test_dispatch_order_matches_stagger(env):
    env.cfg["material_per_hour"] = 100
    rows = bulk_blind(env, 3)
    t = poll(env, "20261116-h10")                                        # 这次轮询重置后就派出第一个素材任务
    assert t["kind"] == "material" and t["video_id"] == rows[0][0]       # 发布最新的先读，它的 found_at 最小


def test_reset_uses_few_updates(env):
    env.cfg["material_per_hour"] = 60
    bulk_blind(env, 450)
    seen = []
    real = env.st.db.execute

    def counting(sql, params=()):
        seen.append(sql)
        return real(sql, params)
    env.st.db.execute = counting
    n = env.store.reset_blind_comments(env.helper["id"], ("主页翻了",), "发评论前读取视频信息失败", env.now, 60)
    env.st.db.execute = real
    assert n == 450
    updates = [q for q in seen if q.lstrip().upper().startswith("UPDATE")]
    assert len(updates) <= 12                                           # 8 个小时分组的视频更新 + 3 批评论，不是 900 句
    assert env.store.db.one(f"SELECT COUNT(*) AS n FROM {env.st.db.t('blog_comments')} WHERE status = 'pending'")["n"] == 450
