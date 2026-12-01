"""新视频跟进端到端（设计 4.2–4.5）：看主页入库 → 读素材没人可回跳过 → 评论数涨了跟进 → 只重读评论交回 →
写给两个不同的人 → 名额满了再涨也不跟进。全程走真实的 scan_result / next_task / material_result / tick，只用 SQLite。"""
import pytest

from sph_reply.blogger_service import MaterialLate, REPLY_NO_ONE
from test_blogger_material import CAPS, HOT, NOON, cheap_scrypt  # noqa: F401  (autouse fixture)
from test_blogger_reply_draft import cand, env  # noqa: F401  (env 是 fixture)
from test_follow_scan import followed, scan, setc, set_cands
from test_reply_share_people import rows

pytestmark = pytest.mark.no_fresh_check   # 假 AI 每条写同一句：关掉 内容兜底（见 conftest）


def comments_only(env, vid, cands):
    """跟进的素材任务交回：只重读了评论（没有截图、没有音频）。"""
    return env.svc.material_result(env.h(), vid, ok=True, kind="video", frames=[], audio=b"", audio_format="",
                                   duration=0, music="", comments=HOT, used=["comments"], note="",
                                   reply_candidates=cands)


def test_follow_end_to_end(env):
    env.store.update_blogger(env.blogger, reply_share=100, reply_people=2, follow_hours=2)
    # 1. 第一次看主页：新视频入库，主行 pending
    assert scan(env, ("o1", 5))["new_videos"] == 1
    vid = env.store.video_by_object(env.blogger, "o1")["id"]
    # 2. 读素材：评论区还没人可回 → 主行以 REPLY_NO_ONE 跳过
    t = env.next(caps=CAPS)
    assert t["kind"] == "material" and t["video_id"] == vid
    assert env.upload(vid, reply_candidates=[])["status"] == "uploaded"
    assert env.svc.process_materials() == 1 and env.video(vid)["material_status"] == "ready"
    env.svc.tick()
    assert [(r["status"], r["reason"]) for r in rows(env, vid)] == [("skipped", REPLY_NO_ONE)]
    # 3. 再看主页：评论数涨了 → 跟进（主行复活，视频等重读评论）
    env.now += 15 * 60
    scan(env, ("o1", 8))
    assert followed(env, vid) and env.video(vid)["comment_count"] == 8
    assert [(r["status"], r["reason"]) for r in rows(env, vid)] == [("pending", "")]
    # 4. 素材任务只重读评论：要 2 个候选（人数 2，还没占名额）
    t = env.next(caps=CAPS)
    assert t["kind"] == "material" and t["video_id"] == vid and t["reply_want"] == 2
    assert comments_only(env, vid, [cand(1), cand(2)]) == {"ok": True, "status": "ready"}
    # 5. 写稿：回复给两个不同的人
    env.svc.tick()
    env.svc.tick()
    rs = rows(env, vid)
    assert [(r["kind"], r["status"]) for r in rs] == [("reply", "drafted"), ("reply", "drafted")]
    assert sorted(r["reply_comment_id"] for r in rs) == ["c1", "c2"]
    # 6. 两条都发出；评论数再涨、评论区多了一个人：名额已满，不跟进、不再写
    for r in rs:
        setc(env, r["id"], status="sent")
    env.now += 15 * 60
    scan(env, ("o1", 12))
    assert not followed(env, vid) and env.video(vid)["material_status"] == "ready"
    assert env.video(vid)["comment_count"] == 12                      # 名额满了不是暂时的：评论数照样记下
    task = env.next(caps=CAPS)
    assert not (task["kind"] == "material" and task.get("video_id") == vid)
    with pytest.raises(MaterialLate):                                 # 视频没在读：交回的候选不收
        comments_only(env, vid, [cand(1), cand(2), cand(3)])
    set_cands(env, vid, [cand(1), cand(2), cand(3)])                  # 就算候选里多了人也不写
    env.svc.tick()
    after = rows(env, vid)
    assert len(after) == 2 and all(r["status"] == "sent" for r in after)
    # 绝不回复同一个人两次，回复数不超过人数，也没有一级评论
    ids = [r["reply_comment_id"] for r in after]
    assert len(ids) == len(set(ids)) <= 2
    assert all(r["kind"] == "reply" for r in after)
