"""看主页交回的视频按发布时间从新到旧处理：置顶的旧视频排在主页最前面，「主页上已有的视频」填 1 时
不能挑中它，要挑最新发布的那条。。"""
import pytest

from tests.test_blogger_material import NOON, Env


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.st.close()


def scan(env, videos):
    env.svc.scan_result(env.h(), env.blogger, ok=True, videos=videos)


def stored(env):
    return {r["object_id"] for r in env.st.db.all(f"SELECT object_id FROM {env.st.db.t('blog_videos')}")}


def old(oid, days):
    return {"object_id": oid, "nonce_id": "n-" + oid, "description": "旧视频", "published_at": NOON - days * 86400}


def test_backlog_one_skips_pinned_old_video(env):
    env.store.update_blogger(env.blogger, backlog=1)
    scan(env, [old("pinned", 300), old("newest", 2), old("older", 5)])     # 置顶的很早的视频排在最前
    assert stored(env) == {"newest"}


def test_backlog_two_takes_two_newest(env):
    env.store.update_blogger(env.blogger, backlog=2)
    scan(env, [old("pinned", 300), old("older", 5), old("newest", 2), old("oldest", 9)])
    assert stored(env) == {"newest", "older"}


def test_new_videos_all_taken_regardless_of_order(env):
    env.store.update_blogger(env.blogger, backlog=1)
    new = {"object_id": "new", "nonce_id": "n-new", "description": "新视频", "published_at": NOON - 10}
    unknown = {"object_id": "unknown", "nonce_id": "n-u", "description": "不知道时间", "published_at": 0}
    scan(env, [old("pinned", 300), new, unknown, old("newest", 2)])
    assert stored(env) == {"new", "unknown", "newest"}

