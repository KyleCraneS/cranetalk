"""评论博主的数据表和 BloggerStore：唯一键、令牌查询。全部用内存 SQLite。"""
import pytest

from sph_reply import auth, config, schema
from sph_reply.blogger_store import BloggerStore
from sph_reply.db import DatabaseError
from sph_reply.store import Storage
from sph_reply.users import UserService, token_hash

NOW = 1_800_000_000


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT", {"n": 2 ** 8, "r": 8, "p": 1})


@pytest.fixture
def env():
    st = Storage.sqlite()
    users = UserService(st, clock=lambda: NOW)
    boss = users.add_user("boss", "boss-pass-123", role="admin")
    alice = users.add_user("alice", "alice-pass-1")
    yield st, BloggerStore(st.db), users, boss, alice
    st.close()


def test_tables_and_unique_keys(env):
    st, store, _users, _boss, alice = env
    assert {"helpers", "bloggers", "blog_videos", "blog_comments"} <= set(schema.TABLES)
    hid = store.create_helper(alice["id"], "办公室", NOW, config.DEFAULTS["blogger"])
    bid = store.add_blogger(alice["id"], hid, "v2_x@finder", "博主甲", NOW)
    vid = store.add_video(bid, "obj1", NOW)
    assert vid
    with pytest.raises(DatabaseError):
        store.add_blogger(alice["id"], hid, "v2_x@finder", "重复", NOW)       # (owner_id, finder_username)
    with pytest.raises(DatabaseError):
        store.add_video(bid, "obj1", NOW)                                     # (blogger_id, object_id)
    store.add_comment(alice["id"], bid, vid, hid, "写得好", "drafted", NOW)
    with pytest.raises(DatabaseError):
        store.add_comment(alice["id"], bid, vid, hid, "又一条", "drafted", NOW)   # (video_id, helper_id)
    # 另一个小助手可以评同一个视频
    hid2 = store.create_helper(alice["id"], "家里", NOW, config.DEFAULTS["blogger"])
    store.add_comment(alice["id"], bid, vid, hid2, "也评一条", "drafted", NOW)
    # token_hash 唯一，但多个 NULL 不冲突
    assert store.get_helper(hid)["token_hash"] is None and store.get_helper(hid2)["token_hash"] is None
    store.update_helper(hid, token_hash=token_hash("a"))
    with pytest.raises(DatabaseError):
        store.update_helper(hid2, token_hash=token_hash("a"))


def test_helper_defaults_and_listing(env):
    st, store, _users, boss, alice = env
    cfg = dict(config.DEFAULTS["blogger"], per_day=15, gap_min_sec=200)
    h1 = store.create_helper(alice["id"], "甲", NOW, cfg)
    h2 = store.create_helper(boss["id"], "乙", NOW, config.DEFAULTS["blogger"])
    row = store.get_helper(h1)
    assert (row["per_day"], row["per_hour"], row["gap_min_sec"], row["gap_max_sec"]) == (15, 6, 200, 600)
    assert (row["quiet_start"], row["quiet_end"], row["status"]) == (22, 8, "pending")
    assert [h["id"] for h in store.list_helpers(alice["id"])] == [h1]
    assert {h["id"] for h in store.list_helpers(None)} == {h1, h2}
    store.update_helper(h1, status="revoked")
    assert [h["id"] for h in store.list_helpers(None)] == [h2]
    assert store.count_live_helpers(alice["id"]) == 0 and store.count_live_helpers(boss["id"]) == 1
    assert store.update_helper(h2) == 0 and store.get_helper(999) is None


def test_new_blogger_auto_send_defaults_off(env):
    """新博主默认要人确认再发（真机反馈），想自动发要明说。"""
    st, store, _users, _boss, alice = env
    hid = store.create_helper(alice["id"], "办公室", NOW, config.DEFAULTS["blogger"])
    off = store.add_blogger(alice["id"], hid, "v2_off", "甲", NOW)
    on = store.add_blogger(alice["id"], hid, "v2_on", "乙", NOW, auto_send=1)
    assert store.get_blogger(off)["auto_send"] == 0 and store.get_blogger(on)["auto_send"] == 1


def test_reason_is_cut_to_250_everywhere(env):
    # MySQL 上 reason 是 VARCHAR(255)：存库前统一截到 250 字
    st, store, _users, _boss, alice = env
    hid = store.create_helper(alice["id"], "办公室", NOW, config.DEFAULTS["blogger"])
    bid = store.add_blogger(alice["id"], hid, "v2_x", "甲", NOW)
    long = "因" * 400
    vids = [store.add_video(bid, f"o{i}", NOW) for i in range(4)]
    c1 = store.add_comment(alice["id"], bid, vids[0], hid, "", "pending", NOW, reason=long)
    assert len(store.get_comment(c1)["reason"]) == 250
    assert store.transition_comment(c1, "pending", "flagged", reason=long)
    assert len(store.get_comment(c1)["reason"]) == 250
    c2 = store.add_comment(alice["id"], bid, vids[1], hid, "好", "sending", NOW)
    assert store.expire_sending(NOW + 10 ** 6, 600, "结果未确认：" + long) == 1
    assert len(store.get_comment(c2)["reason"]) == 250
    assert store.overwrite_unconfirmed(c2, hid, "failed", "结果未确认", reason=long)
    assert len(store.get_comment(c2)["reason"]) == 250
    c3 = store.add_comment(alice["id"], bid, vids[2], hid, "好", "approved", NOW)
    assert store.release_approved(hid, long) == 1
    assert len(store.get_comment(c3)["reason"]) == 250
    short = store.add_comment(alice["id"], bid, vids[3], hid, "好", "failed", NOW, reason="发送失败")
    assert store.get_comment(short)["reason"] == "发送失败"


def test_new_columns_upgrade_old_tables(tmp_path):
    """旧表（没有 的新列）：create_all 后新列都在，已有的行得到默认值。"""
    import sqlite3
    from test_reply_share_upgrade import old_sqlite_statements
    p = tmp_path / "old16.db"
    # 旧库：用真正的旧建表语句（的 blog_videos / blog_comments）去掉 加的几栏来建，不再拿新库删栏位
    # （新库的 kind、目标两栏被生成栏位和唯一索引引用，SQLite 不让删）
    m16 = ("reply_candidates", "kind", "reply_comment_id", "reply_nickname", "reply_content", "force_comment")
    con = sqlite3.connect(p)
    for sql in old_sqlite_statements(lambda n: n):
        con.execute("\n".join(line for line in sql.splitlines() if line.split()[:1] not in [[c] for c in m16])
                    .replace("DEFAULT '',\n)", "DEFAULT ''\n)").replace("DEFAULT 0,\n)", "DEFAULT 0\n)"))
    con.execute("INSERT INTO blog_videos (blogger_id, object_id) VALUES (1, 'o1')")
    con.execute("INSERT INTO blog_comments (owner_id, blogger_id, video_id, helper_id) VALUES (1, 1, 1, 1)")
    con.commit()
    assert not {"kind", "reply_comment_id"} & {r[1] for r in con.execute("PRAGMA table_info(blog_comments)")}
    con.close()
    st = Storage.sqlite(p)
    try:
        v = st.db.one("SELECT * FROM blog_videos WHERE id = 1")
        c = st.db.one("SELECT * FROM blog_comments WHERE id = 1")
        assert v["reply_candidates"] == "[]"
        assert (c["kind"], c["reply_comment_id"], c["reply_nickname"], c["reply_content"], c["force_comment"]) \
            == ("comment", "", "", "", 0)
    finally:
        st.close()
    added = {(t, col): (s, m) for t, col, s, m, _i in schema.ADDED_COLUMNS}
    for col in ("kind", "reply_comment_id", "reply_nickname", "reply_content", "force_comment"):
        assert ("blog_comments", col) in added
    assert ("blog_videos", "reply_candidates") in added
    # MySQL 的文本列不能有默认值（读的时候 NULL 当空）；短列用 VARCHAR
    my = {col: m for (_t, col), (_s, m) in added.items()}
    assert "DEFAULT" not in my["reply_candidates"] and "DEFAULT" not in my["reply_content"]
    assert my["kind"].startswith("VARCHAR(16)") and "DEFAULT 'comment'" in my["kind"]
    assert my["reply_comment_id"].startswith("VARCHAR(128)") and my["reply_nickname"].startswith("VARCHAR(64)")
    stmts = " ".join(schema.mysql_statements(lambda n: n))
    for col in ("reply_candidates", "reply_comment_id", "reply_nickname", "reply_content", "force_comment"):
        assert col in stmts


def test_move_unsent_comments_returns_moved_and_skipped(env):
    """搬电脑：撞唯一键的那一行记 skipped、清目标，别的照搬；返回 (搬了几条, 跳过几条)。"""
    from sph_reply.blogger_store import MOVE_TAKEN
    st, store, _users, _boss, alice = env
    cfg = config.DEFAULTS["blogger"]
    h1, h2 = store.create_helper(alice["id"], "甲", NOW, cfg), store.create_helper(alice["id"], "乙", NOW, cfg)
    bid = store.add_blogger(alice["id"], h1, "v2_m", "博主", NOW)
    v1, v2 = store.add_video(bid, "o1", NOW), store.add_video(bid, "o2", NOW)
    taken = store.add_comment(alice["id"], bid, v1, h1, "待搬", "approved", NOW)
    ok = store.add_comment(alice["id"], bid, v2, h1, "好搬", "drafted", NOW)
    store.add_comment(alice["id"], bid, v1, h2, "新电脑已发", "sent", NOW)        # 新电脑在 v1 已有一条
    assert store.move_unsent_comments(bid, h2) == (1, 1)
    assert store.get_comment(ok)["helper_id"] == h2
    row = store.get_comment(taken)
    assert (row["status"], row["reason"]) == ("skipped", MOVE_TAKEN)


def test_reply_settings_fields_are_writable(env):
    st, store, _users, _boss, alice = env
    hid = store.create_helper(alice["id"], "甲", NOW, config.DEFAULTS["blogger"])
    bid = store.add_blogger(alice["id"], hid, "v2_r", "博主", NOW)
    b = store.get_blogger(bid)
    assert (b["reply_share"], b["reply_threshold"], b["reply_people"], b["reply_gap_minutes"]) == (50, 20, 1, 10)
    store.update_blogger(bid, reply_share=100, reply_threshold=0, reply_people=3, reply_gap_minutes=0)
    b = store.get_blogger(bid)
    assert (b["reply_share"], b["reply_threshold"], b["reply_people"], b["reply_gap_minutes"]) == (100, 0, 3, 0)
    vid = store.add_video(bid, "o1", NOW)
    cid = store.add_comment(alice["id"], bid, vid, hid, "x", "pending", NOW)
    assert store.transition_comment(cid, "pending", "pending", reply_slot=2)
    assert store.get_comment(cid)["reply_slot"] == 2
