"""评论博主回复比例：读视频任务带 reply_want、平台收更多候选、概览的 reply_hint（任务 8）。

读视频任务和候选的测试借用 test_blogger_material 的假环境；概览的测试借用 test_web_bloggers 的假世界。
"""
import json

import pytest

from sph_reply.blogger_service import (MAX_CANDIDATE_BYTES, REPLY_ALL_OLD_HELPER, REPLY_MORE_HELPER,
                                       REPLY_MORE_HINT, clean_reply_candidates)
from test_blogger_material import CAPS, Env, cheap_scrypt  # noqa: F401  (cheap_scrypt 是 autouse 夹具)
from test_web_bloggers import H, World, beat


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.store.update_helper(e.helper["id"], version="20261116-h11")      # 够新，能回复（新建的电脑版本是 0.1.0）
    yield e
    e.st.close()


@pytest.fixture
def env_web(tmp_path):
    world = World(tmp_path)
    yield world
    world.storage.close()


def setup_share(env, vid, *, share, people=1, threshold=20, count=0):
    env.store.update_blogger(env.blogger, reply_share=share, reply_people=people, reply_threshold=threshold)
    env.store.db.execute(f"UPDATE {env.st.db.t('blog_videos')} SET comment_count = ? WHERE id = ?", (count, vid))


def test_material_task_carries_reply_want(env):
    vid = env.new_video("w1")
    setup_share(env, vid, share=100, people=7, count=0)               # 只回复：不看门槛
    assert env.next()["reply_want"] == 7
    env.upload(vid)
    vid2 = env.new_video("w2")
    setup_share(env, vid2, share=50, people=7, count=21)              # 比例 > 0 且评论数超过门槛
    assert env.next()["reply_want"] == 7
    env.upload(vid2)
    vid3 = env.new_video("w3")
    setup_share(env, vid3, share=50, people=7, count=20)              # 评论数不严格大于门槛
    assert "reply_want" not in env.next()
    env.upload(vid3)
    vid4 = env.new_video("w4")
    setup_share(env, vid4, share=0, people=7, count=500)              # 比例 0：永远不回复
    assert "reply_want" not in env.next()


def test_old_helper_skips_share_all_videos(env):
    env.store.update_helper(env.helper["id"], version="20261116-h10")
    vid = env.new_video("old1")
    setup_share(env, vid, share=100)
    assert env.next()["kind"] != "material"
    assert env.video(vid)["material_status"] == "wait"
    other = env.store.add_blogger(env.alice["id"], env.helper["id"], "v2_other", "老李", env.now - 100, auto_send=0)
    env.store.update_blogger(other, next_scan_at=env.now + 10 ** 7, reply_share=50)
    env.svc.scan_result(env.h(), other, ok=True, videos=[
        {"object_id": "o9", "nonce_id": "n9", "description": "x", "published_at": env.now - 120}])
    vid9 = env.store.video_by_object(other, "o9")["id"]
    t = env.next()
    assert t["kind"] == "material" and t["video_id"] == vid9           # 比例 50 的照派（旧小助手不带 reply_want 也行）
    # 新版小助手：比例 100 的也派
    env.upload(vid9)
    env.store.update_helper(env.helper["id"], version="20261116-h11")
    assert env.next()["video_id"] == vid


def test_videos_needing_material_skip_share_all_store(env):
    vid = env.new_video("s1")
    setup_share(env, vid, share=100, people=4, threshold=9, count=3)
    rows = env.store.videos_needing_material(env.helper["id"], 5)
    assert [r["id"] for r in rows] == [vid]
    assert (rows[0]["reply_share"], rows[0]["reply_threshold"], rows[0]["reply_people"], rows[0]["comment_count"]) \
        == (100, 9, 4, 3)
    assert env.store.videos_needing_material(env.helper["id"], 5, skip_share_all=True) == []


def cand(i, likes, content="字" * 20):
    return {"comment_id": f"c{i}", "nickname": f"人{i}", "content": content, "like_count": likes}


def test_candidates_keep_more_than_ten_by_likes():
    items = [cand(i, (i * 7) % 40) for i in range(40)]
    out = clean_reply_candidates(items)
    assert len(out) == 40
    assert [c["like_count"] for c in out] == sorted((c["like_count"] for c in items), reverse=True)
    same = clean_reply_candidates([cand(1, 5), cand(2, 5), cand(3, 9)])
    assert [c["comment_id"] for c in same] == ["c3", "c1", "c2"]       # 同赞保持原顺序


def test_candidates_capped_by_bytes(env):
    items = [{"comment_id": f"id{i:04d}", "nickname": "昵称", "content": "字" * 100, "like_count": i}
             for i in range(400)]
    out = clean_reply_candidates(items)
    size = len(json.dumps(out, ensure_ascii=False).encode("utf-8"))
    assert 0 < len(out) < 400 and size <= MAX_CANDIDATE_BYTES
    nxt = json.dumps(out + [{"comment_id": "id0000", "nickname": "昵称", "content": "字" * 100, "like_count": 0}],
                     ensure_ascii=False).encode("utf-8")
    assert len(nxt) > MAX_CANDIDATE_BYTES                              # 再多放一条就超了：没有少留
    assert [c["like_count"] for c in out] == list(range(399, 399 - len(out), -1))   # 留的是点赞最高的
    vid = env.new_video("big")
    assert env.next()["kind"] == "material"
    env.upload(vid, reply_candidates=items)
    stored = env.video(vid)["reply_candidates"]
    assert len(stored.encode("utf-8")) <= MAX_CANDIDATE_BYTES and json.loads(stored) == out


def test_reply_hint(env_web):
    w = env_web
    alice = w.client("alice")
    hid, bearer = w.pair(alice)
    bid = alice.post("/api/bloggers", json={"helper_id": hid, "finder_username": "v2_b", "nickname": "甲"},
                     headers=H).json()["id"]

    def hint(version, share, people):
        w.store.update_helper(hid, version=version)
        w.store.update_blogger(bid, reply_share=share, reply_people=people)
        return alice.get("/api/bloggers/overview").json()["bloggers"][0]["reply_hint"]

    assert hint("20261116-h11", 50, 12) == REPLY_MORE_HINT
    assert hint(REPLY_MORE_HELPER, 50, 12) == ""
    assert hint("20261116-h10", 100, 12) == REPLY_ALL_OLD_HELPER
    assert hint("20261116-h11", 50, 10) == ""                          # 人数不超过 10：旧版也读得够
    assert hint("20261116-h11", 0, 12) == ""                           # 不回复
    assert hint("20261116-h10", 50, 12) == ""                          # 低于 h11 且不是只回复：这里不提示
    assert hint("20261116-h11", 100, 12) == REPLY_MORE_HINT
    assert hint("", 100, 1) == REPLY_ALL_OLD_HELPER                    # 版本没报过当最旧
