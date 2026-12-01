"""新视频跟进：四个新栏位（博主的 scan_minutes / follow_hours，视频的 material_refresh / follow_at）。"""
from sph_reply import config, schema
from sph_reply.blogger_store import BloggerStore
from sph_reply.db import connect_sqlite
from sph_reply.store import Storage
from sph_reply.users import UserService
from test_reply_share_upgrade import build_old, fill_old

NOW = 1_800_000_000


def test_new_db_has_follow_columns():
    st = Storage.sqlite()
    try:
        users = UserService(st, clock=lambda: NOW)
        alice = users.add_user("alice", "alice-pass-1")
        store = BloggerStore(st.db)
        hid = store.create_helper(alice["id"], "办公室", NOW, config.DEFAULTS["blogger"])
        bid = store.add_blogger(alice["id"], hid, "v2_x@finder", "博主甲", NOW)
        b = store.get_blogger(bid)
        assert b["scan_minutes"] is None and b["follow_hours"] == 2          # 新博主：用平台间隔、跟进 2 小时
        vid = store.add_video(bid, "obj1", NOW)
        v = st.db.one(f"SELECT * FROM {st.db.t('blog_videos')} WHERE id = ?", (vid,))
        assert v["material_refresh"] == "" and v["follow_at"] == 0
        store.update_blogger(bid, scan_minutes=20, follow_hours=3)
        b = store.get_blogger(bid)
        assert b["scan_minutes"] == 20 and b["follow_hours"] == 3
    finally:
        st.close()


def test_old_db_gets_follow_columns():
    d = connect_sqlite(":memory:", "sph_")
    try:
        build_old(d)                                                        # 的旧表：没有这四列
        fill_old(d)
        cols = lambda table: {r["name"] for r in d.all(f"PRAGMA table_xinfo({d.t(table)})")}
        assert not {"scan_minutes", "follow_hours"} & cols("bloggers")
        assert not {"material_refresh", "follow_at"} & cols("blog_videos")
        schema.create_all(d)
        assert {"scan_minutes", "follow_hours"} <= cols("bloggers")
        assert {"material_refresh", "follow_at"} <= cols("blog_videos")
        rows = d.all(f"SELECT scan_minutes, follow_hours FROM {d.t('bloggers')}")
        assert rows and all(r["follow_hours"] == 2 and r["scan_minutes"] is None for r in rows)
        v = d.all(f"SELECT material_refresh, follow_at FROM {d.t('blog_videos')}")
        assert v and all(r["material_refresh"] == "" and r["follow_at"] == 0 for r in v)
    finally:
        d.close()
