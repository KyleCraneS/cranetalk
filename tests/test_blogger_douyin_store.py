"""抖音评论博主的库结构：执行者种类、博主平台。全部用内存 SQLite。"""
import pytest

from sph_reply import auth, config
from sph_reply.blogger_store import BloggerStore
from sph_reply.store import Storage
from sph_reply.users import UserService

NOW = 1_800_000_000


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT", {"n": 2 ** 8, "r": 8, "p": 1})


@pytest.fixture
def env():
    st = Storage.sqlite()
    users = UserService(st, clock=lambda: NOW)
    alice = users.add_user("alice", "alice-pass-1")
    yield st, BloggerStore(st.db), alice
    st.close()


def test_new_columns_have_defaults(env):
    _st, store, alice = env
    hid = store.create_helper(alice["id"], "办公室", NOW, config.DEFAULTS["blogger"])
    bid = store.add_blogger(alice["id"], hid, "v2_x@finder", "博主甲", NOW)
    helper, blogger = store.get_helper(hid), store.get_blogger(bid)
    assert (helper["exec_kind"], helper["account_id"]) == ("wechat_pc", 0)
    assert (blogger["platform"], blogger["comments_per_video"]) == ("wechat", 1)


def test_create_server_helper_row(env):
    _st, store, alice = env
    cfg = {**config.DEFAULTS["blogger"], "per_day": 10, "per_hour": 3, "gap_min_sec": 300, "gap_max_sec": 900}
    hid = store.create_server_helper(alice["id"], 7, "我的抖音号", NOW, cfg)
    h = store.get_helper(hid)
    assert (h["exec_kind"], h["account_id"], h["status"], h["auto_enabled"]) == ("server_douyin", 7, "active", 0)
    assert h["token_hash"] is None and h["pair_code_hash"] is None
    assert (h["per_day"], h["per_hour"], h["gap_min_sec"], h["gap_max_sec"]) == (10, 3, 300, 900)
    assert h["name"] == "我的抖音号"


def test_list_server_helpers_skips_wechat_and_revoked(env):
    _st, store, alice = env
    store.create_helper(alice["id"], "电脑", NOW, config.DEFAULTS["blogger"])
    a = store.create_server_helper(alice["id"], 1, "甲", NOW, config.DEFAULTS["blogger"])
    b = store.create_server_helper(alice["id"], 2, "乙", NOW, config.DEFAULTS["blogger"])
    store.update_helper(b, status="revoked")
    assert [h["id"] for h in store.list_server_helpers()] == [a]


def test_add_blogger_platform_default_and_douyin(env):
    _st, store, alice = env
    hid = store.create_server_helper(alice["id"], 1, "甲", NOW, config.DEFAULTS["blogger"])
    bid = store.add_blogger(alice["id"], hid, "MS4wLjABAAAA", "", NOW, platform="douyin")
    assert store.get_blogger(bid)["platform"] == "douyin"


def test_old_db_gets_columns(env):
    st, store, _alice = env
    from sph_reply import schema
    t = st.db.t
    # 模拟旧库：用不带新栏位的建表语句重建两张表后再跑补列
    for table in ("bloggers", "helpers"):
        st.db.execute(f"DROP TABLE {t(table)}")
    st.db.execute(f"CREATE TABLE {t('helpers')} (id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,"
                  f" name TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending')")
    st.db.execute(f"CREATE TABLE {t('bloggers')} (id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,"
                  f" helper_id INTEGER NOT NULL, finder_username TEXT NOT NULL)")
    st.db.execute(f"INSERT INTO {t('helpers')} (owner_id) VALUES (1)")
    st.db.execute(f"INSERT INTO {t('bloggers')} (owner_id, helper_id, finder_username) VALUES (1, 1, 'x')")
    schema._add_missing_columns(st.db)
    assert store.get_helper(1)["exec_kind"] == "wechat_pc"
    b = store.get_blogger(1)
    assert (b["platform"], b["comments_per_video"]) == ("wechat", 1)
