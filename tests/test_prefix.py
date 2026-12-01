"""表名前缀：正式数据放在共用的业务库 shared_db，本平台的表名一律加 sph_；整合测试用 sph_test_。

程序只建立、读写自己前缀的表，绝不碰库里任何其他表；open_storage 只允许已知的几种组合，对 shared_db 绝不建库。
这里全部用 SQLite 或只记录 SQL 的假 MySQL，不连任何服务器。
"""
import ast
import re
import sqlite3
from pathlib import Path

import pytest

from sph_reply import auth, cli, schema
from sph_reply import db as db_mod
from sph_reply.config import load_config
from sph_reply.crypto import SessionCipher
from sph_reply.db import DatabaseError, connect_mysql, connect_sqlite
from sph_reply.store import OwnershipError, Storage
from sph_reply.users import UserService
from test_db import TEST_PREFIX, clear_mysql_test_tables, mysql_test_tables
from test_storage import INVITES_V1, TASK2_SCHEMA, TASK11_V1_INVITES

NOW = 1_800_000_000
PKG = Path(__file__).resolve().parent.parent / "sph_reply"
# SQLite 里我们建的索引（SQLite 的索引名整个库共用，所以一定要加前缀）
# 评论表加了 6 个索引，idx_comments_post 被 idx_comments_post_status 取代
COMMENT_INDEXES = {"idx_comments_status_sent", "idx_comments_status_created", "idx_comments_account_created",
                   "idx_comments_account_sent", "idx_comments_post_status", "idx_comments_summary"}
# 评论博主：4 张表的索引（SQLite 和 MySQL 同名，唯一键在 SQLite 是 UNIQUE INDEX）
# 回复比例：blog_comments 的四个新唯一键取代 uq_blog_comments_video
# 读懂视频（m8）：blog_videos 的 (material_status, material_at) 在 ADDED_INDEXES 里，新库、旧库都有
BLOGGER_KEYS = {"idx_helpers_owner", "uq_helpers_token", "idx_bloggers_helper", "uq_bloggers_owner_user",
                "uq_blog_videos_obj", "uq_blog_comments_slot", "uq_blog_comments_one", "uq_blog_comments_target",
                "uq_blog_comments_person", "idx_blog_comments_helper_status",
                "idx_blog_comments_owner_status", "idx_blog_videos_material",
                "idx_blog_videos_object"}                     # 跳过已评论按 object_id 找
# 一个账号只能有一台服务器执行者：helpers 上的生成栏位唯一索引，不在建表语句里（后补的，新库旧库都由补索引那一步建）
LATE_UNIQUE = {"uq_helpers_server_account"}
SQLITE_INDEXES = {"idx_comments_status", "idx_rules_owner", "idx_quick_owner",
                  "idx_examples_recent", "idx_events_account", "idx_user_sessions_user", "idx_accounts_owner",
                  "idx_accounts_group", "idx_account_operators_user"} | COMMENT_INDEXES | BLOGGER_KEYS | LATE_UNIQUE
MYSQL_KEYS = {"uq_accounts_platform_uid", "idx_accounts_owner", "idx_comments_status",
              "idx_rules_owner", "idx_quick_owner", "uq_examples_comment", "idx_examples_recent",
              "idx_events_account", "uq_users_username", "idx_user_sessions_user", "idx_accounts_group",
              "uq_account_groups_name", "idx_account_operators_user"} | COMMENT_INDEXES | BLOGGER_KEYS


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT", {"n": 2 ** 8, "r": 8, "p": 1})


def objects(path):
    """SQLite 文件里所有表和索引：[(type, name, tbl_name, sql)]。"""
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT type, name, tbl_name, sql FROM sqlite_master"
                           " WHERE type IN ('table', 'index') ORDER BY type, name").fetchall()
    finally:
        con.close()


def ours(rows):
    """去掉 SQLite 自己的（sqlite_sequence、sqlite_autoindex_*）。"""
    return [r for r in rows if not r[1].startswith("sqlite_")]


# ---- 建出来的表和索引全部带前缀 ----

def test_every_table_gets_the_prefix(tmp_path):
    st = Storage.sqlite(tmp_path / "sph.db", table_prefix="sph_")
    try:
        assert st.db.table_prefix == "sph_" and st.db.t("accounts") == "sph_accounts"
    finally:
        st.close()
    rows = objects(tmp_path / "sph.db")
    assert {r[1] for r in ours(rows) if r[0] == "table"} == {"sph_" + t for t in schema.TABLES}
    assert {r[1] for r in ours(rows) if r[0] == "index"} == {"sph_" + i for i in SQLITE_INDEXES}
    assert all(r[1].startswith("sph_") for r in ours(rows))                  # 没有任何不带前缀的表或索引
    assert all(r[2].startswith("sph_") for r in rows if r[1] != "sqlite_sequence")   # 索引都建在自己的表上

    # 前缀是空字符串：和以前一模一样（本机、示范、旧库）
    plain = Storage.sqlite(tmp_path / "plain.db")
    try:
        assert plain.db.table_prefix == "" and plain.db.t("accounts") == "accounts"
    finally:
        plain.close()
    rows = objects(tmp_path / "plain.db")
    assert {r[1] for r in ours(rows) if r[0] == "table"} == set(schema.TABLES)
    assert {r[1] for r in ours(rows) if r[0] == "index"} == SQLITE_INDEXES


def exercise(st, tmp_path):
    """带着 st 的前缀把数据层走一遍：使用者、邀请码、会话、账号、评论、作品、规则、话术、范例、设置、事件。
    任何一句 SQL 写死了表名，在带前缀的库里都会 no such table。"""
    users = UserService(st, clock=lambda: NOW)
    boss = users.add_user("boss", "boss-pass-123", role="admin")
    code = users.create_invite(boss["id"], note="新人", days=7, max_uses=2)["code"]
    alice = users.register(code, "alice", "alice-pass-1", display_name="爱丽丝")
    assert st.get_invite(code)["used_by_names"] == ["alice"] and st.invite_usable(code, NOW)
    assert [i["code"] for i in users.list_invites()] == [code]
    assert users.revoke_invite(code) is True and not st.invite_usable(code, NOW)
    token, _ = users.login("alice", "alice-pass-1")
    assert users.user_for(token)["username"] == "alice"
    users.change_password(alice["id"], "alice-pass-1", "alice-pass-2", keep_token=token)
    users.logout(token)
    assert users.user_for(token) is None
    assert users.set_role(alice["id"], "admin", boss["id"])["role"] == "admin"
    assert users.set_status(alice["id"], "disabled", boss["id"])["status"] == "disabled"
    users.set_status(alice["id"], "active", boss["id"])
    assert len(users.reset_password(alice["id"])) == 12
    assert st.count_users() == 2 and st.purge_sessions(NOW + 10 ** 9) == 0

    aid, created = st.upsert_account("channels", "v2_a@finder", "A号", "", NOW, owner_id=alice["id"])
    bid, _ = st.upsert_account("channels", "v2_b@finder", "B号", "", NOW, owner_id=boss["id"])
    assert created is True
    with pytest.raises(OwnershipError):
        st.upsert_account("channels", "v2_a@finder", "A号", "", NOW, owner_id=boss["id"])
    cipher = SessionCipher(tmp_path / "session.key")
    st.save_session(aid, {"finder_username": "v2_a@finder"}, cipher, NOW)
    assert st.load_session(aid, cipher) == {"finder_username": "v2_a@finder"}
    assert st.acquire_lease(aid, "w1", NOW, 60) and not st.acquire_lease(aid, "w2", NOW, 60)
    st.release_lease(aid, "w1")
    assert st.mark_login_required(bid) and st.set_account_status(bid, "active")
    assert st.set_account_owner(bid, alice["id"]) is True
    st.reset_account_settings(bid)
    st.clear_session(bid)
    assert [a["id"] for a in st.list_accounts(owner_id=alice["id"])] == [aid, bid]
    assert {u["username"]: u["accounts"] for u in st.list_users()} == {"boss": 0, "alice": 2}

    a = st.view(aid)
    base = dict(export_id="e1", video_title="作品", created_at=NOW, reason="", seen_at=NOW, raw={})
    assert a.add(comment_id="1001", nickname="粉丝", content="内容一", status="pending", **base)
    assert a.add(comment_id="1002", nickname="粉丝", content="内容二 多少钱", status="flagged", lead=["价格"], **base)
    assert a.add(comment_id="1001", nickname="粉丝", content="重复", status="pending", **base) is False
    assert a.has("1001") and a.transition("1001", ("pending",), "approved", draft="谢谢")
    assert [r["comment_id"] for r in a.due(NOW)] == ["1001"] and a.queue()[0]["id"] == "1001"
    assert a.bump_overdue(NOW, NOW + 60) == 1
    assert a.transition("1001", ("approved",), "sending", sent_by="auto")
    assert a.set_status("1001", "sent", sent_at=NOW, sent_by="auto")
    a.update_snapshot("1001", raw={"x": 1}, replies=[{"id": "r1"}], like_count=3, followup=True)
    assert a.ack_followup("1001") and a.set_lead("1002", "done", "备注")
    a.upsert_post("e1", title="作品", cover_url="", create_time=NOW, comment_count=2, read_count=9,
                  like_count=0, fav_count=0, forward_count=0, now=NOW)
    a.set_post_checked("e1", 2)
    assert a.get_post("e1")["checked_count"] == 2 and a.get_full("1001")["post_title"] == "作品"
    assert [p["seen_comments"] for p in a.posts()] == [2]
    assert [r["comment_id"] for r in a.find("002")] == ["1002"]
    assert [r["comment_id"] for r in a.by_status("sent")] == ["1001"] and len(a.all()) == 2
    assert a.fan_history("粉丝", exclude="1001")["count"] == 2 and a.sent_times(0) == [NOW]
    assert st.count_comments("all", q="多少钱") == 1 and [r["comment_id"] for r in st.list_comments("leads")] == ["1002"]
    assert a.counts() == {"sent": 1, "flagged": 1}
    assert st.summary(NOW)["leads"] == 1 and st.stats(NOW)["outcome"]["total"] == 2

    rid = a.rule_add(["价格"], ["看置顶"], now=NOW, shared=True)
    assert a.rule_update(rid, enabled=False)
    a.rule_hit(rid)
    assert [(r["id"], r["hits"], r["enabled"]) for r in a.rules()] == [(rid, 1, False)]
    assert a.rule_delete(rid) and a.rules() == []
    qid = a.quick_add("感谢支持", now=NOW)
    assert [q["text"] for q in a.quick_replies()] == ["感谢支持"] and a.quick_delete(qid)
    a.example_add("评论", "回复", "1001", now=NOW)
    a.example_add("评论", "又改了", "1001", now=NOW + 1)
    assert [e["reply"] for e in a.examples()] == ["又改了"] and a.example_delete(a.examples()[0]["id"])

    st.set_setting(f"user:{alice['id']}", "overrides", {"reply": {"max_chars": 40}})
    st.set_setting(f"user:{alice['id']}:platform:channels", "persona", "我的人设")
    a.set_setting("overrides", {"reply": {"mode": "review"}})
    a.set_setting("overrides", {"reply": {"mode": "review", "delay_minutes": 3}})     # upsert 走第二次
    cfg = st.effective_config(load_config(), aid)
    assert (cfg["reply"]["max_chars"], cfg["reply"]["persona"], cfg["reply"]["mode"]) == (40, "我的人设", "review")
    assert st.user_config(load_config(), alice["id"])["reply"]["persona"] == "我的人设"
    st.set_setting(f"account:{aid}", "pending_bind", True)
    st.delete_setting(f"account:{aid}", "pending_bind")
    assert a.get_setting("pending_bind") is None

    a.log("info", "账号事件", ts=NOW)
    st.log("warn", "系统事件", ts=NOW)
    assert [e["message"] for e in st.events()][:2] == ["系统事件", "账号事件"]
    assert [e["message"] for e in a.events()] == ["账号事件"]
    return aid


def test_storage_works_end_to_end_with_a_prefix(tmp_path):
    path = tmp_path / "sph.db"
    st = Storage.sqlite(path, table_prefix="sph_")
    try:
        aid = exercise(st, tmp_path)
        assert st.db.scalar("SELECT COUNT(*) FROM sph_comments WHERE account_id = ?", (aid,)) == 2
        assert st.db.scalar("SELECT COUNT(*) FROM sph_users") == 2
    finally:
        st.close()
    assert all(r[1].startswith("sph_") for r in ours(objects(path)))         # 走完一遍也没冒出别的表

    plain = Storage.sqlite(tmp_path / "plain.db")                            # 不加前缀照样走得通
    try:
        exercise(plain, tmp_path)
    finally:
        plain.close()


# 模拟共用的业务库：别人已经有的表，名字和我们的逻辑表名撞在一起，还有同名的索引
FOREIGN = """
CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE users (id INTEGER PRIMARY KEY, login TEXT NOT NULL);
CREATE TABLE comments (comment_id TEXT PRIMARY KEY, body TEXT NOT NULL, status TEXT NOT NULL DEFAULT '');
CREATE INDEX idx_comments_status ON comments(status);
CREATE TABLE invites (code TEXT PRIMARY KEY, expires_at INTEGER NOT NULL, used_by INTEGER, used_at INTEGER);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE sphinx_cache (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE orders (id INTEGER PRIMARY KEY, amount INTEGER NOT NULL);
INSERT INTO accounts VALUES (1, '财务'), (2, '仓库');
INSERT INTO users VALUES (1, 'erp_admin');
INSERT INTO comments VALUES ('1001', '业务备注', 'open');
INSERT INTO invites VALUES ('ERPCODE', 0, 1, 5);
INSERT INTO settings VALUES ('erp', 'on');
INSERT INTO sphinx_cache VALUES ('a', 'b');
INSERT INTO orders VALUES (1, 99);
"""


def dump_foreign(path):
    con = sqlite3.connect(path)
    try:
        names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'"
                                           " AND name NOT LIKE 'sph!_%' ESCAPE '!' AND name NOT LIKE 'sqlite!_%' ESCAPE '!'")]
        return {n: sorted(con.execute(f'SELECT * FROM "{n}"').fetchall()) for n in names}
    finally:
        con.close()


def test_tables_without_our_prefix_are_left_alone(tmp_path):
    path = tmp_path / "shared_db.db"
    con = sqlite3.connect(path)
    con.executescript(FOREIGN)
    con.commit()
    con.close()
    before_objects = [r for r in objects(path)]
    before_rows = dump_foreign(path)

    st = Storage.sqlite(path, table_prefix="sph_")       # 撞名的旧表不算旧版文件，也不会被升级
    try:
        exercise(st, tmp_path)
    finally:
        st.close()

    after = objects(path)
    # 新冒出来的只有 sph_ 开头的表和索引（外加 SQLite 自己记自增编号的 sqlite_sequence）
    assert [r for r in after if not r[1].startswith(("sph_", "sqlite_autoindex_sph_"))
            and r[1] != "sqlite_sequence"] == before_objects
    assert dump_foreign(path) == before_rows                                  # 别人的表：结构、资料一点没变
    assert {r[1] for r in ours(after) if r[0] == "index" and r[1].startswith("sph_")} == \
        {"sph_" + i for i in SQLITE_INDEXES}                                  # 同名索引没被跳过：我们的叫 sph_idx_...


# ---- 前缀格式 ----

BAD_PREFIXES = ("SPH_", "Sph_", "1sph_", "_sph", "sph-", "sph.", "sph;", "sph_ ", " sph_", "sph_\n", "sph`_",
                "abcdefghijklmnopq", "sph_中文", None, 123, b"sph_")


def test_bad_prefix_is_refused(monkeypatch, tmp_path):
    def never(**kw):
        raise AssertionError("前缀不对时不该连数据库")

    monkeypatch.setattr(db_mod.pymysql, "connect", never)
    for bad in BAD_PREFIXES:
        with pytest.raises(DatabaseError, match="表名前缀"):
            connect_sqlite(table_prefix=bad)
        with pytest.raises(DatabaseError, match="表名前缀"):
            connect_mysql("127.0.0.1", 1, "u", "p", "shared_db", table_prefix=bad)
        with pytest.raises(DatabaseError, match="表名前缀"):
            Storage.sqlite(tmp_path / "never" / "x.db", table_prefix=bad)
    assert not (tmp_path / "never").exists()                                  # 前缀不对：连文件夹都不建
    for good in ("", "a", "sph_", "sph_test_", "abcdefghijklmnop", "s1_"):    # 最长 16 位
        d = connect_sqlite(table_prefix=good)
        assert d.table_prefix == good and d.t("users") == good + "users"
        d.close()
        assert connect_mysql("127.0.0.1", 1, "u", "p", "shared_db", table_prefix=good).table_prefix == good
    d = connect_sqlite(table_prefix="sph_")
    for name in ("users; DROP TABLE x", "Users", "", "a b", "users`", "shared_db.users", None):
        with pytest.raises(DatabaseError, match="表名"):
            d.t(name)
    d.close()


# ---- open_storage：只允许已知的组合，对 shared_db 绝不建库 ----

REFUSED = "只允许连接 shared_db（sph_ 前缀）或 sph_reply"


def test_open_storage_only_allows_the_known_combinations(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "ensure_mysql_database", lambda host, port, user, password, name:
                        calls.append(("create", name)))

    def fake_connect(host, port, user, password, name, table_prefix=""):
        calls.append(("connect", name, table_prefix, password))
        return connect_sqlite(":memory:", table_prefix=table_prefix)

    monkeypatch.setattr(cli, "connect_mysql", fake_connect)
    (tmp_path / "pw.txt").write_text("db-secret\n", encoding="utf-8")

    def cfg(database, prefix):
        c = load_config()
        c["db"].update(backend="mysql", host="rds.invalid", user="example_user", database=database,
                       password_file="pw.txt", table_prefix=prefix)
        return c

    def opens(database, prefix):
        calls.clear()
        st = cli.open_storage(cfg(database, prefix), tmp_path)
        try:
            return st.db.table_prefix, list(calls)
        finally:
            st.close()

    def refused(database, prefix, match=REFUSED):
        calls.clear()
        with pytest.raises(cli.SetupError, match=match):
            cli.open_storage(cfg(database, prefix), tmp_path)
        assert calls == [], (database, prefix)                                # 拒绝时既不建库也不连线

    monkeypatch.delenv("SPH_PRODUCTION", raising=False)
    refused("shared_db", "sph_", match="SPH_PRODUCTION=1")                          # 正式数据：本机不能连
    assert opens("shared_db", "sph_test_") == ("sph_test_", [("connect", "shared_db", "sph_test_", "db-secret")])
    assert opens(" SHARED_DB ", "sph_test_")[1] == [("connect", "shared_db", "sph_test_", "db-secret")]
    for prefix in ("", "sph", "SPH_", "sph_x_", "sph_test", "other_", "sph_reply_", " sph_", "sph_test_ ", None):
        refused("shared_db", prefix)                                                # shared_db 只能配这两个前缀
    for name in ("other_db", "mysql", "information_schema", "sph_reply_prod", "dms2", ""):
        for prefix in ("", "sph_", "sph_test_"):
            refused(name, prefix)
    refused("sph_reply", "", match="本机不能连正式库")
    refused("sph_reply", "sph_")                                              # 旧的专用库只认不加前缀
    refused("sph_reply_test", "sph_test_")
    assert opens("sph_reply_test", "") == ("", [("create", "sph_reply_test"),
                                                ("connect", "sph_reply_test", "", "db-secret")])

    monkeypatch.setenv("SPH_PRODUCTION", "1")
    assert opens("shared_db", "sph_") == ("sph_", [("connect", "shared_db", "sph_", "db-secret")])
    assert opens("sph_reply", "") == ("", [("create", "sph_reply"), ("connect", "sph_reply", "", "db-secret")])
    # 总审修正 4：正式环境只连正式数据，测试数据（shared_db＋sph_test_、旧的 sph_reply_test）一律拒绝
    refused("shared_db", "sph_test_", match="正式环境")
    refused(" SHARED_DB ", "sph_test_", match="正式环境")
    refused("sph_reply_test", "", match="正式环境")
    refused("shared_db", "other_")                                                  # 正式环境也只认这几种
    refused("other_db", "sph_")

    # 一个都没有对 shared_db 建库
    calls.clear()
    cli.open_storage(cfg("shared_db", "sph_"), tmp_path).close()
    monkeypatch.delenv("SPH_PRODUCTION", raising=False)
    cli.open_storage(cfg("shared_db", "sph_test_"), tmp_path).close()
    assert not any(c[0] == "create" for c in calls)


def test_create_database_is_never_attempted_for_dms(monkeypatch):
    def never(**kw):
        raise AssertionError("不该为 shared_db 连线建库")

    monkeypatch.setattr(db_mod.pymysql, "connect", never)
    for name in ("shared_db", "SHARED_DB", " shared_db "):
        with pytest.raises(DatabaseError, match="共用的业务库"):
            db_mod.ensure_mysql_database("rds.invalid", 3306, "example_user", "p", name)


def test_sqlite_backend_keeps_no_prefix_unless_configured(tmp_path, monkeypatch):
    monkeypatch.delenv("SPH_PRODUCTION", raising=False)
    st = cli.open_storage(load_config(), tmp_path)                            # 本机默认：不加前缀，和以前一样
    try:
        assert st.db.table_prefix == ""
    finally:
        st.close()
    assert {r[1] for r in ours(objects(tmp_path / "data" / "sph.db")) if r[0] == "table"} == set(schema.TABLES)
    c = load_config()
    c["db"]["table_prefix"] = "Bad-Prefix"
    with pytest.raises(DatabaseError, match="表名前缀"):
        cli.open_storage(c, tmp_path)


# ---- 带前缀的旧库升级（加栏位、邀请码换表）也只动自己前缀的表 ----

def prefixed(sql, prefix="sph_"):
    return re.sub(r"\b(accounts|rules|quick_replies|settings|invites|idx_rules_owner|idx_quick_owner)\b",
                  prefix + r"\1", sql)


def test_schema_upgrade_with_a_prefix_touches_only_prefixed_tables(tmp_path):
    p = tmp_path / "old.db"
    con = sqlite3.connect(p)
    con.executescript(prefixed(TASK2_SCHEMA) + prefixed(TASK11_V1_INVITES))
    con.executescript(FOREIGN)                                               # 同一个库里还有别人的表
    con.commit()
    con.close()
    before = dump_foreign(p)

    for _ in range(2):                                                       # 第二次打开：已经升级过，照样能开
        st = Storage.sqlite(p, table_prefix="sph_")
        try:
            cols = {t: {r["name"] for r in st.db.all(f"PRAGMA table_info({st.db.t(t)})")}
                    for t in ("accounts", "rules", "quick_replies", "invites")}
            assert all("owner_id" in cols[t] for t in ("accounts", "rules", "quick_replies"))
            assert {"max_uses", "use_count"} <= cols["invites"]
            assert st.db.all("PRAGMA table_info(sph_invites_v1)") == []      # 搬家用的表已经删掉
            assert st.find_account("channels", "v2_old@finder")["nickname"] == "老号"
            got = {i["code"]: (i["max_uses"], i["use_count"]) for i in st.list_invites()}
            assert got == {"USEDUSEDUSED": (1, 1), "FREEFREEFREE": (1, 0), "STUCKSTUCKST": (1, 1)}
        finally:
            st.close()
    assert dump_foreign(p) == before                                         # 别人的 invites 还有 used_by，没被升级
    assert all(r[1].startswith("sph_") for r in ours(objects(p)) if r[1] not in before
               and r[1] != "idx_comments_status")


# ---- MySQL：送出的语句只提到自己前缀的表；建表一律 utf8mb4（shared_db 默认是 utf8mb3）----

class RecordingMysql(db_mod.Database):
    """只记录 SQL 的假 MySQL（不连任何服务器）。columns 以库里的真实表名（带前缀）为键。"""

    dialect = "mysql"

    def __init__(self, prefix, columns, expires_nullable="YES"):
        self.table_prefix = prefix
        self.columns = columns
        self.expires_nullable = expires_nullable
        self.sent = []

    def execute(self, sql, params=()):
        db_mod._prepare(sql, params)
        self.sent.append((sql, tuple(params)))
        return 0

    def all(self, sql, params=()):
        db_mod._prepare(sql, params)
        self.sent.append((sql, tuple(params)))
        if "IS_NULLABLE" in sql:
            return [{"n": self.expires_nullable}] if params and params[0] in self.columns else []
        if "information_schema.COLUMNS" in sql:
            return [{"t": t, "c": c} for t in params if t in self.columns for c in self.columns[t]]
        return []

    def close(self):
        pass


# SQL 里「表的位置」上出现的名字：FROM/INTO/UPDATE/JOIN/TO/TABLE 后面、KEY/INDEX 的名字、建索引的 ON x(…)、
# PRAGMA table_info(x)、information_schema 比对的 TABLE_NAME = 'x'。大写的是 SQL 关键字，不算。
SQL_NAME = re.compile(
    r"\b(?:FROM|INTO|UPDATE|JOIN|TO)\s+([a-z_][\w.]*)"
    r"|\bTABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-z_][\w.]*)"
    r"|\b(?:KEY|INDEX)\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-z_]\w*)"
    r"|\bON\s+([a-z_]\w*)\s*\("
    r"|table_info\(\s*([a-z_]\w*)"
    r"|TABLE_NAME\s*(?:=|IN)\s*\(?\s*'([^']*)'"
)


def sql_names(sql):
    return [next(g for g in m.groups() if g is not None) for m in SQL_NAME.finditer(sql)]


def literal_names(sql):
    """写死在 SQL 里的表名（information_schema 是 MySQL 自己的，不算）。"""
    return [n for n in sql_names(sql) if not n.startswith("information_schema.")]


def test_mysql_schema_names_only_prefixed_tables_and_keys():
    old = {"sph_accounts": {"id", "platform", "uid", "status"}, "sph_rules": {"id", "platform", "account_id"},
           "sph_quick_replies": {"id", "platform", "account_id"}, "sph_invites": INVITES_V1}
    fake = RecordingMysql("sph_", old, expires_nullable="NO")
    schema.create_all(fake)
    statements = [s for s, _ in fake.sent]
    for sql in statements:
        for name in literal_names(sql):
            assert name.startswith("sph_"), (name, sql)
        assert "DATABASE " not in sql.upper().replace("DATABASE()", "")      # 绝不建库、删库
        assert not sql.lstrip().upper().startswith(("DROP", "TRUNCATE", "RENAME"))
    assert [s for s in statements if s.startswith("ALTER")] == [
        "ALTER TABLE sph_accounts ADD COLUMN owner_id INT NULL, ADD KEY sph_idx_accounts_owner (owner_id)",
        "ALTER TABLE sph_accounts ADD COLUMN attention VARCHAR(255) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE sph_accounts ADD COLUMN invalid_reason VARCHAR(255) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE sph_accounts ADD COLUMN last_checked_at BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_accounts ADD COLUMN last_synced_at BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_accounts ADD COLUMN remark VARCHAR(191) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE sph_accounts ADD COLUMN group_id INT NULL, ADD KEY sph_idx_accounts_group (group_id)",
        "ALTER TABLE sph_rules ADD COLUMN owner_id INT NULL",
        "ALTER TABLE sph_quick_replies ADD COLUMN owner_id INT NULL",
        "ALTER TABLE sph_invites ADD COLUMN max_uses INT NULL DEFAULT 1",
        "ALTER TABLE sph_invites ADD COLUMN use_count INT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_helpers ADD COLUMN auto_enabled TINYINT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_helpers ADD COLUMN wechat_running TINYINT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_helpers ADD COLUMN wechat_version VARCHAR(40) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE sph_helpers ADD COLUMN self_username VARCHAR(191) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE sph_helpers ADD COLUMN cert_trusted TINYINT NOT NULL DEFAULT -1",
        "ALTER TABLE sph_helpers ADD COLUMN comment_ready TINYINT NOT NULL DEFAULT -1",
        "ALTER TABLE sph_helpers ADD COLUMN material_cap TINYINT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_helpers ADD COLUMN material_hour BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_helpers ADD COLUMN material_count INT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_blog_videos ADD COLUMN material_status VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'wait'",
        "ALTER TABLE sph_blog_videos ADD COLUMN material_used VARCHAR(64) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE sph_blog_videos ADD COLUMN material_note VARCHAR(255) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE sph_blog_videos ADD COLUMN summary TEXT CHARACTER SET utf8mb4 NULL",
        "ALTER TABLE sph_blog_videos ADD COLUMN hot_comments TEXT CHARACTER SET utf8mb4 NULL",
        "ALTER TABLE sph_blog_videos ADD COLUMN material_at BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_blog_videos ADD COLUMN material_tries INT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_helpers ADD COLUMN install_dir VARCHAR(260) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE sph_blog_comments ADD COLUMN send_now_at BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_bloggers ADD COLUMN backlog INT NOT NULL DEFAULT 20",
        "ALTER TABLE sph_bloggers ADD COLUMN backlog_done TINYINT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_helpers ADD COLUMN last_claim_at BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_helpers ADD COLUMN reread_done TINYINT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_blog_videos ADD COLUMN reply_candidates TEXT CHARACTER SET utf8mb4 NULL",
        "ALTER TABLE sph_blog_comments ADD COLUMN kind VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'comment'",
        "ALTER TABLE sph_blog_comments ADD COLUMN reply_comment_id VARCHAR(128) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE sph_blog_comments ADD COLUMN reply_nickname VARCHAR(64) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE sph_blog_comments ADD COLUMN reply_content TEXT CHARACTER SET utf8mb4 NULL",
        "ALTER TABLE sph_blog_comments ADD COLUMN force_comment TINYINT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_helpers ADD COLUMN ai_per_hour INT NOT NULL DEFAULT 30",
        "ALTER TABLE sph_helpers ADD COLUMN material_per_hour INT NOT NULL DEFAULT 60",
        "ALTER TABLE sph_bloggers ADD COLUMN skip_commented TINYINT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_blog_comments ADD COLUMN sender_wx VARCHAR(128) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE sph_blog_comments ADD COLUMN sender_self VARCHAR(191) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        # 评论博主回复比例：博主的四个参数、回复编号、三个虚拟生成栏位（写法见 schema.GENERATED_COLUMNS）
        "ALTER TABLE sph_bloggers ADD COLUMN reply_share INT NOT NULL DEFAULT 50",
        "ALTER TABLE sph_bloggers ADD COLUMN reply_threshold INT NOT NULL DEFAULT 20",
        "ALTER TABLE sph_bloggers ADD COLUMN reply_people INT NOT NULL DEFAULT 1",
        "ALTER TABLE sph_bloggers ADD COLUMN reply_gap_minutes INT NOT NULL DEFAULT 10",
        "ALTER TABLE sph_helpers ADD COLUMN exec_kind VARCHAR(20) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'wechat_pc'",
        "ALTER TABLE sph_helpers ADD COLUMN account_id INT NOT NULL DEFAULT 0",
        "ALTER TABLE sph_helpers ADD COLUMN server_account INT GENERATED ALWAYS AS (CASE WHEN exec_kind COLLATE utf8mb4_0900_bin <> 'wechat_pc'"
        " AND status COLLATE utf8mb4_0900_bin = 'active' THEN account_id END) VIRTUAL",
        "ALTER TABLE sph_bloggers ADD COLUMN platform VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'wechat'",
        "ALTER TABLE sph_bloggers ADD COLUMN comments_per_video INT NOT NULL DEFAULT 1",
        "ALTER TABLE sph_blog_comments ADD COLUMN reply_slot INT NOT NULL DEFAULT 0",
        # 新视频跟进：四个新栏位
        "ALTER TABLE sph_bloggers ADD COLUMN scan_minutes INT NULL",
        "ALTER TABLE sph_bloggers ADD COLUMN follow_hours INT NOT NULL DEFAULT 2",
        "ALTER TABLE sph_blog_videos ADD COLUMN material_refresh VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE sph_blog_videos ADD COLUMN follow_at BIGINT NOT NULL DEFAULT 0",
        *(f"ALTER TABLE sph_blog_comments ADD COLUMN {c} {m}" for c, _s, m in schema.GENERATED_COLUMNS),
        "ALTER TABLE sph_invites MODIFY COLUMN expires_at BIGINT NULL",
        # 假库查不到任何索引：后来加的索引每张表一句 ALTER 补上（按表名排：blog_videos 在 comments 前；真库上已经有的会跳过）
        "ALTER TABLE sph_blog_videos ADD INDEX sph_idx_blog_videos_material (material_status, material_at),"
        " ADD INDEX sph_idx_blog_videos_object (object_id)",
        "ALTER TABLE sph_comments ADD INDEX sph_idx_comments_status_sent (status, sent_at),"
        " ADD INDEX sph_idx_comments_status_created (status, created_at),"
        " ADD INDEX sph_idx_comments_account_created (account_id, created_at),"
        " ADD INDEX sph_idx_comments_account_sent (account_id, sent_at),"
        " ADD INDEX sph_idx_comments_post_status (account_id, export_id, status),"
        " ADD INDEX sph_idx_comments_summary"
        " (account_id, status, followup, sent_by, edited, seen_at, sent_at, lead_status, `lead`)",
        # 评论博主回复比例：四个新唯一索引一句补齐（假库不记状态，所以没有删旧唯一键那一句）
        "ALTER TABLE sph_blog_comments ADD UNIQUE INDEX sph_uq_blog_comments_slot (video_id, helper_id, reply_slot),"
        " ADD UNIQUE INDEX sph_uq_blog_comments_one (video_id, helper_id, one_comment),"
        " ADD UNIQUE INDEX sph_uq_blog_comments_target (video_id, helper_id, reply_target),"
        " ADD UNIQUE INDEX sph_uq_blog_comments_person (video_id, helper_id, reply_person)",
        "ALTER TABLE sph_helpers ADD UNIQUE INDEX sph_uq_helpers_server_account (server_account)",
    ]
    created = {m.group(1) for s in statements for m in re.finditer(r"CREATE TABLE IF NOT EXISTS (\w+) \(", s)}
    assert created == {"sph_" + t for t in schema.TABLES}
    keys = {m.group(1) for s in statements for m in re.finditer(r"\bKEY (\w+) \(", s)}
    assert keys == {"sph_" + k for k in MYSQL_KEYS}
    lookups = [(s, p) for s, p in fake.sent if "information_schema" in s]
    assert lookups and all("TABLE_SCHEMA = DATABASE()" in s for s, _ in lookups)
    assert all(p and all(str(x).startswith("sph_") for x in p) for _, p in lookups)   # 只问自己前缀的表
    backfill = [s for s in statements if "used_by" in s]
    assert backfill[0].startswith("UPDATE sph_invites SET use_count = 1") and "sph_invite_uses" in backfill[1]


TEXT_TYPE = re.compile(r"\b(?:VARCHAR|CHAR|TINYTEXT|TEXT|MEDIUMTEXT|LONGTEXT|ENUM|SET)\b", re.I)


def test_mysql_ddl_always_states_utf8mb4():
    """shared_db 的默认字符集是 utf8mb3：建表、加文字栏位一律写明 utf8mb4，绝不靠库的默认值。"""
    for prefix in ("", "sph_", "sph_test_"):
        fake = RecordingMysql(prefix, {})
        schema.create_all(fake)
        creates = [s for s, _ in fake.sent if s.lstrip().upper().startswith("CREATE TABLE")]
        assert len(creates) == len(schema.TABLES)
        for sql in creates:
            assert re.search(r"\)\s*ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin\s*$", sql), sql
            assert "utf8mb3" not in sql and "latin1" not in sql
    for table, column, _sqlite_spec, mysql_spec, _index in schema.ADDED_COLUMNS:
        if TEXT_TYPE.search(mysql_spec):
            assert "CHARACTER SET utf8mb4" in mysql_spec, (table, column, mysql_spec)
    # 判断式本身要抓得到：文字栏位没写字符集就算错
    assert TEXT_TYPE.search("VARCHAR(16) NOT NULL DEFAULT ''") and not TEXT_TYPE.search("INT NULL DEFAULT 1")


def test_mysql_connection_uses_utf8mb4(monkeypatch):
    seen = {}

    class Conn:
        def cursor(self):
            raise AssertionError("不该执行语句")

        def close(self):
            pass

    monkeypatch.setattr(db_mod.pymysql, "connect", lambda **kw: seen.update(kw) or Conn())
    d = connect_mysql("127.0.0.1", 1, "u", "p", "shared_db", table_prefix="sph_test_")
    d._conn()
    assert seen["charset"] == "utf8mb4" and seen["database"] == "shared_db"
    d.close()


# ---- 源码里的 SQL 不准写死表名 ----

def _strings(tree):
    """源码里所有字符串（f-string 的 {…} 换成 {}，看得到 SQL 的骨架）。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value
        elif isinstance(node, ast.JoinedStr):
            text = "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
            yield node.lineno, text


def test_no_sql_names_a_table_literally():
    hits = []
    for path in sorted(PKG.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for lineno, text in _strings(tree):
            hits.extend(f"{path.name}:{lineno}: {name}" for name in literal_names(text))
    assert hits == []
    # 判断式本身要抓得到：这些写法都算写死
    for sql in ("SELECT * FROM comments c", "INSERT OR IGNORE INTO invite_uses (code)", "UPDATE accounts SET x=1",
                "DELETE FROM settings", "x JOIN users u", "ALTER TABLE invites RENAME TO invites_v1",
                "CREATE INDEX IF NOT EXISTS idx_a ON accounts(owner_id)", "PRAGMA table_info(invites)",
                "WHERE TABLE_NAME = 'invites'", "UNIQUE KEY uq_users_username (username)"):
        assert literal_names(sql), sql
    for sql in ("SELECT * FROM {} c", "ON DUPLICATE KEY UPDATE ", "DO UPDATE SET", "PRIMARY KEY (id)",
                "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ?"):
        assert literal_names(sql) == [], sql


# ---- MySQL 测试的清理只准动 shared_db 里 sph_test_ 开头的表（假连线，不连服务器）----

class Listing(db_mod.Database):
    dialect = "mysql"

    def __init__(self, names, database="shared_db", prefix="sph_test_"):
        self.names, self.database, self.table_prefix = names, database, prefix
        self.queries, self.sent = [], []

    def all(self, sql, params=()):
        db_mod._prepare(sql, params)
        self.queries.append((sql, tuple(params)))
        if "information_schema.TABLES" in sql:
            return [{"name": n} for n in self.names]
        if "DATABASE()" in sql:
            return [{"db": self.database}]
        return []

    def execute(self, sql, params=()):
        self.sent.append(sql)
        return 0

    def close(self):
        pass


def test_mysql_test_cleanup_only_touches_sph_test_tables():
    fake = Listing(["sph_test_accounts", "sph_test_comments", "sph_test_probe_ab12"])
    assert mysql_test_tables(fake) == ["sph_test_accounts", "sph_test_comments", "sph_test_probe_ab12"]
    listing = [(s, p) for s, p in fake.queries if "information_schema.TABLES" in s]
    assert listing == [("SELECT TABLE_NAME AS name FROM information_schema.TABLES"
                        " WHERE TABLE_SCHEMA = ? AND TABLE_NAME LIKE ? ESCAPE '!'", ("shared_db", "sph!_test!_%"))]
    assert clear_mysql_test_tables(fake, only={"sph_test_accounts", "sph_test_users"}) == ["sph_test_accounts"]
    assert fake.sent == ["DELETE FROM `sph_test_accounts`"]                   # 不在清单里的 sph_test_users 不碰

    for intruder in ("accounts", "sph_accounts", "sph_testx", "SPH_TEST_ACCOUNTS", "sph_test_", "sph_test_a`b",
                     "dms_orders"):
        fake = Listing(["sph_test_accounts", intruder])
        with pytest.raises(pytest.fail.Exception, match="不是 sph_test_ 开头"):
            clear_mysql_test_tables(fake)
        assert fake.sent == []                                                # 一句都没删
    for wrong in (Listing(["sph_test_accounts"], database="sph_reply"), Listing(["sph_test_accounts"], prefix="sph_"),
                  Listing(["sph_test_accounts"], database=None)):
        with pytest.raises(pytest.fail.Exception, match="什么都没删"):
            clear_mysql_test_tables(wrong)
        assert wrong.sent == []
    assert TEST_PREFIX == "sph_test_"
