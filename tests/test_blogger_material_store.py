"""读懂视频再评论：素材状态的数据层（BloggerStore）。全部用内存 SQLite。"""
import pytest

from sph_reply import auth, config
from sph_reply.blogger_store import BloggerStore
from sph_reply.store import Storage
from sph_reply.users import UserService

NOW = 1_800_000_000
WAIT = 6 * 3600


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT", {"n": 2 ** 8, "r": 8, "p": 1})


@pytest.fixture
def env():
    st = Storage.sqlite()
    users = UserService(st, clock=lambda: NOW)
    alice = users.add_user("alice", "alice-pass-1")
    store = BloggerStore(st.db)
    yield st, store, alice
    st.close()


def _helper(store, alice, cap=0):
    hid = store.create_helper(alice["id"], "电脑", NOW, config.DEFAULTS["blogger"])
    store.update_helper(hid, auto_enabled=1)
    if cap:
        store.set_material_cap(hid, True)
    return hid


def _video(store, alice, hid, bid=None, obj="o1", published=NOW, found=NOW, status="pending"):
    if bid is None:
        bid = store.add_blogger(alice["id"], hid, f"u_{obj}@finder", "博主", NOW)
    vid = store.add_video(bid, obj, found, description="文案", published_at=published)
    cid = store.add_comment(alice["id"], bid, vid, hid, "", status, NOW)
    return bid, vid, cid


def _mat(store, vid):
    return store.db.one(f"SELECT * FROM {store.db.t('blog_videos')} WHERE id = ?", (vid,))


def test_old_rows_default_to_wait(env):
    _st, store, alice = env
    hid = _helper(store, alice)
    _bid, vid, _ = _video(store, alice, hid)
    v = _mat(store, vid)
    assert (v["material_status"], v["material_used"], v["material_note"], v["summary"], v["hot_comments"]) \
        == ("wait", "", "", "", "")
    assert (v["material_at"], v["material_tries"]) == (0, 0)
    h = store.get_helper(hid)
    assert (h["material_cap"], h["material_hour"], h["material_count"]) == (0, 0, 0)


def test_videos_needing_material_only_pending_own_and_newest_first(env):
    _st, store, alice = env
    hid = _helper(store, alice)
    other = _helper(store, alice)
    b1, v_old, _ = _video(store, alice, hid, obj="old", published=100)
    b2, v_new, _ = _video(store, alice, hid, obj="new", published=200)
    _b3, v_other, _ = _video(store, alice, other, obj="other", published=300)      # 别的小助手的博主
    _b4, v_done, _ = _video(store, alice, hid, obj="done", published=400, status="drafted")  # 已写稿
    _b5, v_busy, _ = _video(store, alice, hid, obj="busy", published=500)
    store.set_material(v_busy, "wait", material_status="busy")                       # 已在收集
    b6, v_paused, _ = _video(store, alice, hid, obj="paused", published=600)
    store.update_blogger(b6, enabled=0)                                              # 博主暂停
    rows = store.videos_needing_material(hid, 10)
    assert [r["id"] for r in rows] == [v_new, v_old]
    assert set(rows[0]) == {"id", "object_id", "nonce_id", "published_at", "finder_username", "owner_id",
                            "comment_count", "reply_share", "reply_threshold", "reply_people", "material_refresh"}
    assert rows[0]["owner_id"] == alice["id"] and rows[0]["finder_username"] == "u_new@finder"
    assert [r["id"] for r in store.videos_needing_material(hid, 1)] == [v_new]
    assert [r["id"] for r in store.videos_needing_material(other, 10)] == [v_other]


def test_claim_material_is_exclusive(env):
    _st, store, alice = env
    hid = _helper(store, alice)
    _b, vid, _ = _video(store, alice, hid)
    assert store.claim_material(vid, NOW + 5) is True
    assert store.claim_material(vid, NOW + 6) is False
    v = _mat(store, vid)
    assert (v["material_status"], v["material_tries"], v["material_at"]) == ("busy", 1, NOW + 5)


def test_set_material_respects_expected_state(env):
    _st, store, alice = env
    hid = _helper(store, alice)
    _b, vid, _ = _video(store, alice, hid)
    assert store.set_material(vid, "busy", material_status="uploaded") is False
    assert _mat(store, vid)["material_status"] == "wait"
    assert store.set_material(vid, "wait", material_status="fallback", material_used="cover,comments",
                              summary="摘要", hot_comments="[]", material_at=NOW) is True
    v = _mat(store, vid)
    assert (v["material_status"], v["material_used"], v["summary"]) == ("fallback", "cover,comments", "摘要")
    long_note = "原" * 500
    assert store.set_material(vid, "fallback", material_note=long_note) is True
    assert _mat(store, vid)["material_note"] == "原" * 200


def test_set_material_rejects_unknown_fields(env):
    _st, store, alice = env
    hid = _helper(store, alice)
    _b, vid, _ = _video(store, alice, hid)
    with pytest.raises(ValueError):
        store.set_material(vid, "wait", description="x")
    with pytest.raises(ValueError):
        store.set_material(vid, "wait", **{"material_status = 'ready', blogger_id": 1})
    assert _mat(store, vid)["description"] == "文案"


def test_busy_and_uploaded_lists(env):
    _st, store, alice = env
    h1, h2 = _helper(store, alice), _helper(store, alice)
    _b, v1, _ = _video(store, alice, h1, obj="a")
    _b, v2, _ = _video(store, alice, h2, obj="b")
    _b, v3, _ = _video(store, alice, h1, obj="c")
    _b, v4, _ = _video(store, alice, h1, obj="d")
    for vid, at in ((v1, 50), (v2, 40), (v3, 30), (v4, 20)):
        store.claim_material(vid, at)
    assert {r["id"] for r in store.busy_materials()} == {v1, v2, v3, v4}
    assert {r["id"] for r in store.busy_materials(h1)} == {v1, v3, v4}
    store.set_material(v1, "busy", material_status="uploaded")
    store.set_material(v3, "busy", material_status="uploaded")
    assert {r["id"] for r in store.busy_materials()} == {v2, v4}
    rows = store.uploaded_materials(10)
    assert [r["id"] for r in rows] == [v3, v1]                # material_at 旧的在前
    assert {"owner_id", "description", "nickname"} <= set(rows[0])
    assert rows[0]["description"] == "文案" and rows[0]["nickname"] == "博主"
    assert len(store.uploaded_materials(1)) == 1


def test_material_cap_writes_only_on_change(env):
    _st, store, alice = env
    hid = _helper(store, alice)
    store.set_material_cap(hid, True)
    assert store.get_helper(hid)["material_cap"] == 1
    calls = []
    real = store.db.execute
    store.db.execute = lambda *a, **k: calls.append(a) or real(*a, **k)
    store.set_material_cap(hid, True)
    assert calls == []
    store.set_material_cap(hid, False)
    assert len(calls) == 1 and store.get_helper(hid)["material_cap"] == 0


def test_material_hourly_count_resets_on_new_hour(env):
    _st, store, alice = env
    hid = _helper(store, alice)
    assert store.material_count(hid, 2026111310) == 0
    store.add_material_count(hid, 2026111310)
    store.add_material_count(hid, 2026111310)
    assert store.material_count(hid, 2026111310) == 2
    assert store.material_count(hid, 2026111311) == 0
    store.add_material_count(hid, 2026111311)
    assert store.material_count(hid, 2026111311) == 1
    assert store.material_count(hid, 2026111310) == 0


def test_drafting_waits_for_material_unless_old_helper_or_timeout(env):
    _st, store, alice = env
    hid = _helper(store, alice, cap=1)
    _b, vid, _ = _video(store, alice, hid, found=NOW)

    def ids(**kw):
        return [r["id"] for r in store.pending_for_drafting(10, **kw)]

    cid = store.db.scalar(f"SELECT id FROM {store.db.t('blog_comments')} WHERE video_id = ?", (vid,))
    assert ids(now=NOW + 60, wait_seconds=WAIT) == []                       # 等素材
    store.set_material(vid, "wait", material_status="ready", summary="摘要", hot_comments="[]")
    rows = store.pending_for_drafting(10, now=NOW + 60, wait_seconds=WAIT)
    assert [r["id"] for r in rows] == [cid] and rows[0]["summary"] == "摘要" and rows[0]["hot_comments"] == "[]"
    store.set_material(vid, "ready", material_status="wait")
    assert ids(now=NOW + WAIT + 1, wait_seconds=WAIT) == [cid]              # 等够 6 小时
    assert ids(now=NOW + WAIT - 1, wait_seconds=WAIT) == []
    assert ids(now=NOW + 60, wait_seconds=0) == [cid]                       # 0 表示不等
    store.set_material(vid, "wait", material_status="fallback")
    assert ids(now=NOW + 60, wait_seconds=WAIT) == [cid]
    store.set_material(vid, "fallback", material_status="wait")
    store.set_material_cap(hid, False)                                      # 旧小助手
    assert ids(now=NOW + 60, wait_seconds=WAIT) == [cid]
    assert ids() == [cid]                                                   # 默认参数照旧


def test_drafting_does_not_wait_when_helper_missing(env):
    _st, store, alice = env
    hid = _helper(store, alice, cap=1)
    bid, vid, cid = _video(store, alice, hid)
    store.update_blogger(bid, helper_id=9999)                               # 博主指向不存在的小助手
    store.db.execute(f"UPDATE {store.db.t('blog_comments')} SET helper_id = ? WHERE id = ?", (hid, cid))
    # 博主对应的小助手找不到：按旧小助手处理，不等素材
    assert [r["id"] for r in store.pending_for_drafting(10, now=NOW + 60, wait_seconds=WAIT)] == [cid]
    store.update_blogger(bid, helper_id=hid)
    assert store.pending_for_drafting(10, now=NOW + 60, wait_seconds=WAIT) == []


def _video_indexes(db):
    out = {}
    for r in db.all("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ?", (db.t("blog_videos"),)):
        out[r["name"]] = [c["name"] for c in db.all(f"PRAGMA index_info({r['name']})")]
    return out


def test_material_status_index_on_new_and_old_db(env):
    """m8：后台每 5 秒按素材状态查 busy、uploaded：blog_videos 有 (material_status, material_at) 索引。
    新库建表时就有；旧库（没有这个索引）启动时补上。"""
    from sph_reply import schema
    st, store, alice = env
    db = st.db
    name = db.t("idx_blog_videos_material")
    assert _video_indexes(db).get(name) == ["material_status", "material_at"]
    db.execute(f"DROP INDEX {name}")                                     # 退回旧库
    assert name not in _video_indexes(db)
    schema.create_all(db)
    assert _video_indexes(db).get(name) == ["material_status", "material_at"]
    plan = " ".join(str(r["detail"]) for r in db.all(
        f"EXPLAIN QUERY PLAN SELECT id FROM {db.t('blog_videos')} WHERE material_status = 'busy'"))
    assert name in plan                                                  # 按状态查走这个索引，不扫全表


def test_material_status_index_in_mysql_ddl_with_prefix():
    """MySQL 新库：写进 sph_blog_videos 的 CREATE TABLE；旧库由 ADDED_INDEXES 在启动时补建（表名、索引名都带前缀）。"""
    from sph_reply import schema
    assert ("blog_videos", "idx_blog_videos_material", "material_status, material_at") in schema.ADDED_INDEXES
    stmts = schema.mysql_statements(lambda n: "sph_" + n)
    videos = next(s for s in stmts if "CREATE TABLE IF NOT EXISTS sph_blog_videos (" in s)
    assert "KEY sph_idx_blog_videos_material (material_status, material_at)" in videos
