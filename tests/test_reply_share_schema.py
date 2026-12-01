"""评论博主回复比例（回复别人评论的比例 / 门槛 / 人数 / 间隔）：数据库迁移。

- bloggers 加 reply_share / reply_threshold / reply_people / reply_gap_minutes（默认 50 / 20 / 1 / 10）；
- blog_comments 加 reply_slot（0＝视频的主行，1…＝兄弟行）和三个虚拟生成栏位 one_comment / reply_target / reply_person；
- 四个新唯一键取代旧的 uq_blog_comments_video（新的全部建好才删旧的）。

旧库＝ 的建表语句（来源： schema.py，见 test_reply_share_upgrade.old_sqlite_statements）手工建好、插几行，
再跑 schema.create_all。
"""
import re

import pytest

from sph_reply import db as db_mod
from sph_reply import schema
from sph_reply.blogger_store import BloggerStore
from sph_reply.db import DatabaseError, connect_sqlite
from sph_reply.store import Storage
from test_reply_share_upgrade import BLOGGER_DEFAULTS, NEW_UNIQUE, OLD_UNIQUE, old_sqlite_statements, unique_indexes

NOW = 1_800_000_000
NEW_COLUMNS = {"bloggers": ["reply_share", "reply_threshold", "reply_people", "reply_gap_minutes"],
               "blog_comments": ["reply_slot", "one_comment", "reply_target", "reply_person"]}
GENERATED = ("one_comment", "reply_target", "reply_person")


def make_old(prefix=""):
    """的三张表 + 几行旧资料：两个博主；一条一级评论、一条已发出的回复、一条跳过后清了目标的回复。"""
    d = connect_sqlite(":memory:", prefix)
    d.script(old_sqlite_statements(d.t))
    for bid in (1, 2):
        d.execute(f"INSERT INTO {d.t('bloggers')} (id, owner_id, helper_id, finder_username, nickname, backlog,"
                  " skip_commented) VALUES (?, 1, 1, ?, ?, 20, ?)", (bid, f"v2_b{bid}@finder", f"博主{bid}", bid - 1))
    for vid in (1, 2, 3):
        d.execute(f"INSERT INTO {d.t('blog_videos')} (id, blogger_id, object_id) VALUES (?, 1, ?)", (vid, f"obj{vid}"))
    cols = "owner_id, blogger_id, video_id, helper_id, content, status, created_at, kind, reply_comment_id, reply_nickname"
    for row in [(1, 1, 1, 1, "一级评论", "sent", NOW, "comment", "", ""),
                (1, 1, 2, 1, "回复", "sent", NOW, "reply", "1234567890", "热评人"),
                (1, 1, 3, 1, "", "skipped", NOW, "reply", "", "")]:
        d.execute(f"INSERT INTO {d.t('blog_comments')} ({cols}) VALUES ({', '.join('?' * 10)})", row)
    return d


@pytest.fixture(params=["", "sph_"])
def old(request):
    d = make_old(request.param)
    yield d
    d.close()


@pytest.fixture(params=["fresh", "upgraded"])
def newdb(request):
    """新库（直接按新定义建）和旧库升级后，约束要一样。"""
    if request.param == "fresh":
        st = Storage.sqlite(table_prefix="sph_")
        yield st.db
        st.close()
        return
    d = make_old("sph_")
    schema.create_all(d)
    yield d
    d.close()


def put(d, video, helper=1, slot=0, kind="comment", target="", nick="", status="drafted"):
    return d.insert(f"INSERT INTO {d.t('blog_comments')} (owner_id, blogger_id, video_id, helper_id, content, status,"
                    " created_at, kind, reply_comment_id, reply_nickname, reply_slot) VALUES (?, ?, ?, ?, ?, ?, ?, ?,"
                    " ?, ?, ?)", (1, 1, video, helper, "测试", status, NOW, kind, target, nick, slot))


def warnings(d):
    return [r["message"] for r in d.all(f"SELECT message FROM {d.t('events')} WHERE level = 'warn'")]


def test_old_db_gets_columns_and_unique_keys(old):
    d = old
    before_b = d.all(f"SELECT * FROM {d.t('bloggers')} ORDER BY id")
    before_c = d.all(f"SELECT * FROM {d.t('blog_comments')} ORDER BY id")
    schema.create_all(d)
    after_b = d.all(f"SELECT * FROM {d.t('bloggers')} ORDER BY id")
    after_c = d.all(f"SELECT * FROM {d.t('blog_comments')} ORDER BY id")
    for b0, b1 in zip(before_b, after_b, strict=True):
        assert {k: b1[k] for k in b0} == b0
        assert {k: b1[k] for k in BLOGGER_DEFAULTS} == BLOGGER_DEFAULTS
    for c0, c1 in zip(before_c, after_c, strict=True):
        assert {k: c1[k] for k in c0} == c0
    assert [(c["reply_slot"], c["one_comment"], c["reply_target"], c["reply_person"]) for c in after_c] == [
        (0, 1, None, None), (0, None, "1234567890", "热评人"), (0, None, None, None)]
    got = unique_indexes(d, "blog_comments")
    assert {name: got.get(d.t(name)) for name in NEW_UNIQUE} == NEW_UNIQUE
    assert d.t(OLD_UNIQUE) not in got
    assert warnings(d) == []
    schema.create_all(d)                                            # 再启动一次：不重复加栏位、不报错
    assert unique_indexes(d, "blog_comments") == got


def test_fresh_db_has_new_keys_not_old():
    for prefix in ("", "sph_"):
        st = Storage.sqlite(table_prefix=prefix)
        try:
            d = st.db
            got = unique_indexes(d, "blog_comments")
            assert {name: got.get(d.t(name)) for name in NEW_UNIQUE} == NEW_UNIQUE
            assert d.t(OLD_UNIQUE) not in got
            cols = {r["name"] for r in d.all(f"PRAGMA table_xinfo({d.t('blog_comments')})")}
            assert set(NEW_COLUMNS["blog_comments"]) <= cols
            bid = d.insert(f"INSERT INTO {d.t('bloggers')} (owner_id, helper_id, finder_username) VALUES (1, 1, 'u')")
            row = d.one(f"SELECT * FROM {d.t('bloggers')} WHERE id = ?", (bid,))
            assert {k: row[k] for k in BLOGGER_DEFAULTS} == BLOGGER_DEFAULTS
        finally:
            st.close()
    assert OLD_UNIQUE not in "\n".join(schema.sqlite_statements(lambda n: n))


def test_second_plain_comment_same_video_rejected(newdb):
    d = newdb
    put(d, 10, slot=0)
    with pytest.raises(DatabaseError):
        put(d, 10, slot=1)                                          # 同 video / helper 第二条一级评论
    put(d, 10, helper=2, slot=0)                                    # 别的电脑：各算各的
    put(d, 11, slot=0)                                              # 别的视频


def test_same_target_or_person_twice_rejected(newdb):
    d = newdb
    put(d, 10, slot=0, kind="reply", target="c1", nick="甲")
    with pytest.raises(DatabaseError):
        put(d, 10, slot=1, kind="reply", target="c1", nick="乙")     # 同一条评论
    with pytest.raises(DatabaseError):
        put(d, 10, slot=1, kind="reply", target="c2", nick="甲")     # 同一个人
    with pytest.raises(DatabaseError):                              # 改成和别人一样也挡
        rid = put(d, 10, slot=1, kind="reply", target="c3", nick="丙")
        d.execute(f"UPDATE {d.t('blog_comments')} SET reply_nickname = '甲' WHERE id = ?", (rid,))
    put(d, 10, helper=2, slot=0, kind="reply", target="c1", nick="甲")   # 别的电脑同一个视频可以


def test_different_people_allowed_and_cleared_target_frees(newdb):
    d = newdb
    put(d, 10, slot=0, kind="reply", target="c1", nick="甲")
    second = put(d, 10, slot=1, kind="reply", target="c2", nick="乙")
    d.execute(f"UPDATE {d.t('blog_comments')} SET status = 'skipped', reply_comment_id = '', reply_nickname = ''"
              " WHERE id = ?", (second,))
    put(d, 10, slot=2, kind="reply", target="c2", nick="乙")        # 清了目标的行让出那个人
    put(d, 10, slot=3, kind="reply", status="skipped")              # 多条清了目标的行可以共存
    rows = d.all(f"SELECT reply_slot, reply_target, reply_person FROM {d.t('blog_comments')}"
                 " WHERE video_id = 10 ORDER BY reply_slot")
    assert [(r["reply_target"], r["reply_person"]) for r in rows] == [("c1", "甲"), (None, None), ("c2", "乙"),
                                                                      (None, None)]


def test_old_insert_path_still_one_row_per_video(newdb):
    """旧版插评论只走 add_comment，reply_slot 用默认 0：同一台电脑对同一个视频照旧只有一行。"""
    st = BloggerStore(newdb)
    st.add_comment(1, 1, 10, 1, "第一条", "drafted", NOW)
    with pytest.raises(DatabaseError):
        st.add_comment(1, 1, 10, 1, "第二条", "drafted", NOW)
    st.add_comment(1, 1, 10, 2, "别的电脑", "drafted", NOW)


def test_old_unique_kept_when_a_new_unique_fails(old, monkeypatch):
    d = old
    real = d.execute
    person = d.t("uq_blog_comments_person")

    def broken(sql, params=()):
        if person in sql and "UNIQUE INDEX" in sql:
            raise DatabaseError("模拟建唯一索引失败")
        return real(sql, params)

    monkeypatch.setattr(d, "execute", broken)
    schema.create_all(d)                                            # 启动照常
    monkeypatch.setattr(d, "execute", real)
    got = unique_indexes(d, "blog_comments")
    assert d.t(OLD_UNIQUE) in got and person not in got
    assert {d.t("uq_blog_comments_slot"), d.t("uq_blog_comments_one"), d.t("uq_blog_comments_target")} <= set(got)
    msgs = warnings(d)
    assert len(msgs) == 1 and person in msgs[0] and "唯一索引" in msgs[0]
    schema.create_all(d)                                            # 下次启动：建好，再删旧的
    got = unique_indexes(d, "blog_comments")
    assert person in got and d.t(OLD_UNIQUE) not in got
    assert len(warnings(d)) == 1


def test_old_unique_drop_failure_only_logs(old, monkeypatch):
    d = old
    real = d.execute
    old_key = d.t(OLD_UNIQUE)

    def broken(sql, params=()):
        if "DROP INDEX" in sql and old_key in sql:
            raise DatabaseError("模拟删索引失败")
        return real(sql, params)

    monkeypatch.setattr(d, "execute", broken)
    schema.create_all(d)
    monkeypatch.setattr(d, "execute", real)
    got = unique_indexes(d, "blog_comments")
    assert old_key in got and {d.t(n) for n in NEW_UNIQUE} <= set(got)
    msgs = warnings(d)
    assert len(msgs) == 1 and old_key in msgs[0]
    schema.create_all(d)
    assert old_key not in unique_indexes(d, "blog_comments")


# ---- MySQL：不连库，核对送出的语句 ----

def _blog_comments_create(t):
    return next(s for s in schema.mysql_statements(t) if f"CREATE TABLE IF NOT EXISTS {t('blog_comments')} (" in s)


def test_mysql_statements_text():
    t = lambda n: "sph_" + n                                        # noqa: E731
    stmts = schema.mysql_statements(t)
    whole = "\n".join(stmts)
    blog = _blog_comments_create(t)
    assert len(re.findall(r"GENERATED ALWAYS AS \(.+?\) VIRTUAL", blog)) == 3
    for name, cols in NEW_UNIQUE.items():
        assert f"UNIQUE KEY sph_{name} ({', '.join(cols)})" in blog
    assert OLD_UNIQUE not in whole
    assert re.search(r"\breply_slot\s+INT NOT NULL DEFAULT 0,", blog)
    lines = {c: next(line for line in blog.splitlines() if line.strip().startswith(c + " ")) for c in GENERATED}
    assert "TINYINT GENERATED ALWAYS AS (CASE WHEN kind COLLATE utf8mb4_0900_bin = 'reply'" in lines["one_comment"]
    assert re.search(r"reply_target\s+VARCHAR\(128\) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin GENERATED ALWAYS AS"
                     r" \(CASE WHEN kind COLLATE utf8mb4_0900_bin = 'reply' AND reply_comment_id COLLATE"
                     r" utf8mb4_0900_bin <> '' THEN reply_comment_id END\) VIRTUAL", lines["reply_target"])
    assert re.search(r"reply_person\s+VARCHAR\(64\) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin GENERATED ALWAYS AS"
                     r" \(CASE WHEN kind COLLATE utf8mb4_0900_bin = 'reply' AND reply_nickname COLLATE"
                     r" utf8mb4_0900_bin <> '' THEN reply_nickname END\) VIRTUAL", lines["reply_person"])
    bloggers = next(s for s in stmts if "CREATE TABLE IF NOT EXISTS sph_bloggers (" in s)
    for col, value in BLOGGER_DEFAULTS.items():
        assert re.search(rf"\b{col}\s+INT NOT NULL DEFAULT {value},", bloggers)
    # 旧库补的栏位：MySQL 写法和新库建表的同一栏一字不差；生成栏位都不用 utf8mb4_bin（PAD SPACE，会忽略结尾空格）
    added = {(tbl, col): my for tbl, col, _s, my, _i in schema.ADDED_COLUMNS}
    for tbl, cols in NEW_COLUMNS.items():
        create = blog if tbl == "blog_comments" else bloggers
        for col in cols:
            assert re.search(rf"\b{col}\s+{re.escape(added[(tbl, col)])},", create), (tbl, col)
    for col in GENERATED:
        assert "utf8mb4_bin" not in added[("blog_comments", col)] and "utf8mb4_bin" not in lines[col]
    assert schema.REPLACED_UNIQUE == (("blog_comments", OLD_UNIQUE, tuple(NEW_UNIQUE)),)
    assert {(tbl, name): cols for tbl, name, cols in schema.ADDED_UNIQUE_INDEXES if tbl == "blog_comments"} == \
        {("blog_comments", name): ", ".join(cols) for name, cols in NEW_UNIQUE.items()}
    # 抖音：一个账号一台服务器执行者（helpers 上的生成栏位唯一索引），不属于回复比例这一批
    assert ("helpers", "uq_helpers_server_account", "server_account") in schema.ADDED_UNIQUE_INDEXES


class StatefulMysql(db_mod.Database):
    """记录 SQL 的假 MySQL（不连任何服务器）：按送出的 ALTER 维护栏位和索引，information_schema 照实回答。
    fail 里的字符串出现在某句 SQL 里，那一句就拋 DatabaseError（什么都不改）。"""

    dialect = "mysql"

    def __init__(self, prefix, columns, indexes, fail=()):
        self.table_prefix = prefix
        self.columns = {k: set(v) for k, v in columns.items()}
        self.indexes = {k: set(v) for k, v in indexes.items()}
        self.fail = fail
        self.sent = []

    def execute(self, sql, params=()):
        db_mod._prepare(sql, params)
        self.sent.append(sql)
        if any(f in sql for f in self.fail):
            raise DatabaseError(f"模拟失败：{sql[:40]}")
        m = re.match(r"ALTER TABLE (\w+) (.*)$", sql, re.S)
        if m:
            table, rest = m.groups()
            self.columns.setdefault(table, set()).update(re.findall(r"ADD COLUMN (\w+)", rest))
            self.indexes.setdefault(table, set()).update(re.findall(r"ADD (?:UNIQUE )?(?:INDEX|KEY) (\w+)", rest))
            self.indexes[table] -= set(re.findall(r"DROP INDEX (\w+)", rest))
        return 0

    def all(self, sql, params=()):
        db_mod._prepare(sql, params)
        self.sent.append(sql)
        if "IS_NULLABLE" in sql:
            return [{"n": "YES"}]
        if "information_schema.COLUMNS" in sql:
            return [{"t": t, "c": c} for t in params if t in self.columns for c in self.columns[t]]
        if "information_schema.STATISTICS" in sql:
            return [{"i": i} for i in self.indexes.get(params[0], ())]
        return []

    def close(self):
        pass


def m43_mysql(prefix="sph_", fail=()):
    """库的样子：ADDED_COLUMNS 里除了这次新加的都已经在，后来加的普通索引都已经建好，评论表还是旧唯一键。"""
    new = {(tbl, c) for tbl, cols in NEW_COLUMNS.items() for c in cols}
    columns = {}
    for tbl, col, *_ in schema.ADDED_COLUMNS:
        columns.setdefault(prefix + tbl, set())
        if (tbl, col) not in new:
            columns[prefix + tbl].add(col)
    columns[prefix + "invites"] |= {"code", "expires_at"}
    indexes = {prefix + "comments": {"PRIMARY", prefix + "idx_comments_status"},
               prefix + "blog_videos": {"PRIMARY", prefix + "uq_blog_videos_obj"},
               prefix + "blog_comments": {"PRIMARY", prefix + OLD_UNIQUE, prefix + "idx_blog_comments_helper_status",
                                          prefix + "idx_blog_comments_owner_status"}}
    for tbl, name, _cols in schema.ADDED_INDEXES:
        indexes[prefix + tbl].add(prefix + name)
    return StatefulMysql(prefix, columns, indexes, fail)


def ddl(fake):
    return [s for s in fake.sent if s.startswith(("ALTER", "SET SESSION", "DROP", "CREATE INDEX", "CREATE UNIQUE"))]


def test_mysql_upgrade_statement_order():
    fake = m43_mysql()
    schema.create_all(fake)
    sent = ddl(fake)
    alters = [s for s in sent if s.startswith("ALTER")]
    adds = [s for s in alters if " ADD COLUMN " in s]
    assert [re.match(r"ALTER TABLE (\w+) ADD COLUMN (\w+)", s).groups() for s in adds] == \
        [("sph_" + tbl, c) for tbl, cols in NEW_COLUMNS.items() for c in cols]
    assert not [s for s in adds if "INDEX" in s or "KEY" in s]               # 加栏位（INSTANT）不和加索引混在一句
    assert all("GENERATED ALWAYS AS" in s and s.endswith(" VIRTUAL") for s in adds if any(g in s for g in GENERATED))
    uniques = [i for i, s in enumerate(sent) if "ADD UNIQUE INDEX" in s and "sph_blog_comments" in s]
    assert len(uniques) == 1                                                 # 4 个新唯一索引在同一句：全成或全不成
    unique = sent[uniques[0]]
    assert unique == "ALTER TABLE sph_blog_comments " + ", ".join(
        f"ADD UNIQUE INDEX sph_{name} ({', '.join(cols)})" for name, cols in NEW_UNIQUE.items())
    last_generated = max(i for i, s in enumerate(sent) if " ADD COLUMN " in s and "GENERATED" in s)
    assert last_generated < uniques[0]                                       # 生成栏位先建好再建索引
    drops = [i for i, s in enumerate(sent) if "DROP INDEX" in s]
    assert [sent[i] for i in drops] == ["ALTER TABLE sph_blog_comments DROP INDEX sph_uq_blog_comments_video"]
    assert drops[0] > uniques[0]                                             # 删旧键在建好新键之后、单独一句
    assert sent[0] == f"SET SESSION lock_wait_timeout = {schema.INDEX_LOCK_WAIT}"
    assert sent[-1] == "SET SESSION lock_wait_timeout = DEFAULT"
    # 回复比例的 8 个新栏位、1 句唯一索引、1 句删旧键；再加上抖音评论博主 helpers 的 1 句唯一索引（栏位在这个旧库样本里已经有）
    assert len(alters) == len(NEW_COLUMNS["bloggers"]) + len(NEW_COLUMNS["blog_comments"]) + 2 + 1
    fake.sent.clear()
    schema.create_all(fake)                                                  # 再启动一次：一句 DDL 都不送
    assert ddl(fake) == []


def test_mysql_failed_unique_alter_keeps_old_key():
    """建唯一索引那一句失败（再查还是没有）：不拋错、旧唯一键不删、记一条系统事件；锁等待照样改回默认。"""
    fake = m43_mysql(fail=("ADD UNIQUE INDEX sph_uq_blog_comments",))        # 只让评论表那句失败（helpers 的唯一索引照常建）
    schema.create_all(fake)
    sent = ddl(fake)
    assert not [s for s in sent if "DROP INDEX" in s] and sent[-1] == "SET SESSION lock_wait_timeout = DEFAULT"
    assert "sph_" + OLD_UNIQUE in fake.indexes["sph_blog_comments"]
    events = [s for s in fake.sent if s.startswith("INSERT INTO sph_events")]
    assert len(events) == 1
    fake.fail = ()
    fake.sent.clear()
    schema.create_all(fake)                                                  # 下次启动：建好，再删旧的
    assert [s for s in ddl(fake) if s.startswith("ALTER")] == [
        "ALTER TABLE sph_blog_comments " + ", ".join(
            f"ADD UNIQUE INDEX sph_{name} ({', '.join(cols)})" for name, cols in NEW_UNIQUE.items()),
        "ALTER TABLE sph_blog_comments DROP INDEX sph_uq_blog_comments_video"]
