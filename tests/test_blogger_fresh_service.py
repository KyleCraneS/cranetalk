"""内容兜底接到平台写稿：把这个号最近写好、发过的评论交给 generator，太像的重写一次，还像就转人工。"""
import pytest

from tests.test_blogger_material import REPLY, Env


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.st.close()


def draft(env, oid):
    vid = env.new_video(oid)
    env.next()
    env.upload(vid)
    env.svc.tick()
    return env.comment_of(vid)


def test_second_draft_same_as_first_is_rewritten_then_flagged(env):
    first = draft(env, "o1")
    assert (first["status"], first["content"]) == ("drafted", REPLY)
    calls = len(env.prompts)
    second = draft(env, "o2")                      # 假 AI 每次都写同一句：和第一条一样
    assert second["status"] == "flagged" and "太像" in second["reason"]
    rewrite = [s for s, _u in env.prompts[calls:] if "这一次是重写" in s]
    assert rewrite and REPLY in rewrite[0]


def test_failed_and_flagged_rows_do_not_count_as_recent(env):
    first = draft(env, "o1")
    env.store.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET status = 'failed' WHERE id = ?", (first["id"],))
    assert draft(env, "o2")["status"] == "drafted"


def test_recent_contents_only_this_helper_newest_first(env):
    a = draft(env, "o1")
    other = env.new_helper(env.bob)
    env.store.add_comment(env.bob["id"], env.blogger, a["video_id"], other["id"], "别人的号写的", "sent", env.now)
    env.store.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET content = '第二条', status = 'approved' WHERE id = ?",
                         (draft(env, "o2")["id"],))
    got = env.store.recent_contents(env.helper["id"], exclude_id=0)
    assert got[0] == "第二条" and "别人的号写的" not in got
    assert env.store.recent_contents(env.helper["id"], exclude_id=a["id"]) == ["第二条"]
