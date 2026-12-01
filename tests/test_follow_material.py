"""新视频跟进的素材任务（设计 4.4）：只重读评论——reply_want 加上已占名额，交回时丢弃截图、不调看图 AI、
保留摘要，超时第二次放弃时回到原状态。假 AI，只用 SQLite。"""
import json

import pytest

from sph_reply.blogger_service import MaterialLate, NO_MATERIAL
from test_blogger_material import CAPS, NOON, cheap_scrypt  # noqa: F401  (autouse fixture)
from test_blogger_reply_draft import cand, env  # noqa: F401  (env 是 fixture)
from test_follow_scan import COUNT, scan, setv, skipped_video
from test_reply_share_people import add_row, rows

pytestmark = pytest.mark.no_fresh_check   # 假 AI 每条写同一句：关掉 内容兜底（见 conftest）

NEW = [cand(7, "新人甲"), cand(8, "新人乙")]


def follow(env, *, people=1, back="ready"):
    """先跟进一次：视频处于 wait、material_refresh = back，旧候选和摘要还在。返回视频 id。"""
    vid = skipped_video(env, people=people, cands=[cand(1, "旧人")])
    if back != "ready":
        setv(env, vid, material_status=back)
    scan(env, ("o1", COUNT + 1))
    v = env.video(vid)
    assert (v["material_status"], v["material_refresh"]) == ("wait", back)
    return vid


def test_refresh_task_reply_want_adds_used(env):
    vid = follow(env, people=2)
    add_row(env, vid, 1, "sent", "c1", "旧人")
    t = env.next(caps=CAPS)
    assert t["kind"] == "material" and t["video_id"] == vid
    assert t["reply_want"] == 3                                         # reply_people 2 + 已占名额 1


def test_refresh_task_reply_want_without_used(env):
    vid = follow(env, people=2)
    assert env.next(caps=CAPS)["reply_want"] == 2


def test_refresh_result_keeps_summary_and_drops_frames(env):
    vid = follow(env)
    before = env.video(vid)
    assert env.next(caps=CAPS)["video_id"] == vid
    out = env.upload(vid, reply_candidates=NEW)
    assert out == {"ok": True, "status": "ready"}
    v = env.video(vid)
    assert (v["material_status"], v["material_refresh"]) == ("ready", "")
    assert v["summary"] == before["summary"] and v["material_used"] == before["material_used"]
    assert [c["comment_id"] for c in json.loads(v["reply_candidates"])] == ["c7", "c8"]
    assert json.loads(v["hot_comments"]) != [] and v["hot_comments"] != before["hot_comments"]
    assert env.entries() == [] and env.seen == [] and env.heard == []   # 没写素材目录、没调看图 AI
    assert env.svc.process_materials() == 0 and env.seen == []


def test_refresh_result_from_fallback_returns_fallback(env):
    vid = follow(env, back="fallback")
    assert env.next(caps=CAPS)["video_id"] == vid
    assert env.upload(vid, reply_candidates=NEW) == {"ok": True, "status": "fallback"}
    v = env.video(vid)
    assert (v["material_status"], v["material_refresh"]) == ("fallback", "")


def test_refresh_result_empty_keeps_old(env):
    vid = follow(env)
    setv(env, vid, hot_comments='[{"text": "旧热评"}]')
    before = env.video(vid)
    assert env.next(caps=CAPS)["video_id"] == vid
    out = env.svc.material_result(env.h(), vid, ok=True, kind="video", frames=[], audio=b"", audio_format="",
                                  duration=0, music="", comments=[], used=[], note="")      # 老小助手：没带候选
    assert out == {"ok": True, "status": "ready"}
    v = env.video(vid)
    assert v["reply_candidates"] == before["reply_candidates"] and json.loads(v["reply_candidates"]) != []
    assert v["hot_comments"] == before["hot_comments"]
    assert (v["material_status"], v["material_refresh"]) == ("ready", "")


def test_refresh_timeout_gives_back_old_state(env):
    vid = follow(env)
    before = env.video(vid)
    assert env.next(caps=CAPS)["video_id"] == vid
    env.now += 1201
    env.svc.process_materials()
    v = env.video(vid)
    assert (v["material_status"], v["material_refresh"]) == ("wait", "ready")       # 第一次：退回 wait 重派
    assert env.next(caps=CAPS)["video_id"] == vid
    env.now += 1201
    env.svc.process_materials()
    v = env.video(vid)
    assert (v["material_status"], v["material_refresh"]) == ("ready", "")           # 第二次：回到原状态
    assert v["reply_candidates"] == before["reply_candidates"] and v["summary"] == before["summary"]
    assert v["material_note"] != NO_MATERIAL and v["material_note"] == before["material_note"]


def test_refresh_late_result(env):
    vid = follow(env)
    assert env.next(caps=CAPS)["video_id"] == vid
    setv(env, vid, material_status="ready")                              # 视频不再是 busy（例如被别处重置）
    with pytest.raises(MaterialLate):
        env.upload(vid, reply_candidates=NEW)
    v = env.video(vid)
    assert v["material_status"] == "ready" and v["material_refresh"] == "ready"      # 标记留着，下次重置时清
    assert json.loads(v["reply_candidates"])[0]["comment_id"] == "c1"


def test_restagger_clears_refresh(env):
    vid = follow(env)
    env.store.restagger_materials([vid], NOON, 60)
    v = env.video(vid)
    assert (v["material_status"], v["material_refresh"]) == ("wait", "")


def test_normal_material_unchanged(env):
    vid = env.new_video("n1")
    assert env.video(vid)["material_refresh"] == ""
    t = env.next(caps=CAPS)
    assert t["video_id"] == vid
    assert env.upload(vid)["status"] == "uploaded"
    assert env.video(vid)["material_status"] == "uploaded" and env.entries() == [str(vid)]
    assert env.svc.process_materials() == 1
    assert env.video(vid)["material_status"] == "ready" and env.seen
