"""评论博主回复比例：上线前升级演练（设计 6.8）。SQLite 一直跑（前缀 sph_）；MySQL 只在 SPH_TEST_MYSQL=1 时跑
（照 test_db._mysql_settings：库名锁死 shared_db、前缀锁死 sph_test_；开了却连不上就失败）。

旧表＝ 的 bloggers / blog_videos / blog_comments 建表语句（来源： schema.py，线上包 ，原样拷在下面；
 没动这三张表）。建好旧表、放约 1,400 行随机生成的假数据（不拷线上内容；一级评论和已发出的回复都有，
每个 (video_id, helper_id) 一行），再跑新的 schema.create_all。

MySQL 上要先把 sph_test_ 的这三张表删掉、按旧语句重建：只删 shared_db 里 sph_test_bloggers / sph_test_blog_videos /
sph_test_blog_comments 这三个名字，送出前逐一核对（库名、前缀、表名），测试结束再删一次（下次 create_all 按新定义重建）。
sph_test_ 表各会话共用：跑 MySQL 这部分之前先跟主会话说好时间，别和别的 MySQL 测试同时跑。
"""
import random

import pytest

from sph_reply import schema
from sph_reply.db import DatabaseError, connect_sqlite
from test_db import TEST_DATABASE, TEST_PREFIX, TEST_TABLE_RE, _mysql_db, clear_mysql_test_tables

NEW_UNIQUE = {"uq_blog_comments_slot": ["video_id", "helper_id", "reply_slot"],
              "uq_blog_comments_one": ["video_id", "helper_id", "one_comment"],
              "uq_blog_comments_target": ["video_id", "helper_id", "reply_target"],
              "uq_blog_comments_person": ["video_id", "helper_id", "reply_person"]}
OLD_UNIQUE = "uq_blog_comments_video"
OLD_TABLES = ("bloggers", "blog_videos", "blog_comments")
BLOGGER_DEFAULTS = {"reply_share": 50, "reply_threshold": 20, "reply_people": 1, "reply_gap_minutes": 10}
NOW = 1_800_000_000


# ---- 旧建表语句（来源： schema.py；_ID、_MYSQL_TABLE、_mysql_added_keys 已按当时的值展开）----

def old_sqlite_statements(t):
    return [
        f"""CREATE TABLE IF NOT EXISTS {t('bloggers')} (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id        INTEGER NOT NULL,
    helper_id       INTEGER NOT NULL,
    finder_username TEXT NOT NULL,
    nickname        TEXT NOT NULL DEFAULT '',
    instruction     TEXT NOT NULL DEFAULT '',
    auto_send       INTEGER NOT NULL DEFAULT 0,
    enabled         INTEGER NOT NULL DEFAULT 1,
    added_at        INTEGER NOT NULL DEFAULT 0,
    last_scan_at    INTEGER NOT NULL DEFAULT 0,
    next_scan_at    INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT NOT NULL DEFAULT '',
    backlog         INTEGER NOT NULL DEFAULT 20,
    backlog_done    INTEGER NOT NULL DEFAULT 0,
    skip_commented  INTEGER NOT NULL DEFAULT 0
)""",
        f"CREATE INDEX IF NOT EXISTS {t('idx_bloggers_helper')} ON {t('bloggers')}(helper_id, next_scan_at)",
        f"CREATE UNIQUE INDEX IF NOT EXISTS {t('uq_bloggers_owner_user')}"
        f" ON {t('bloggers')}(owner_id, finder_username)",
        f"""CREATE TABLE IF NOT EXISTS {t('blog_videos')} (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    blogger_id    INTEGER NOT NULL,
    object_id     TEXT NOT NULL,
    nonce_id      TEXT NOT NULL DEFAULT '',
    description   TEXT NOT NULL DEFAULT '',
    published_at  INTEGER NOT NULL DEFAULT 0,
    found_at      INTEGER NOT NULL DEFAULT 0,
    comment_count INTEGER NOT NULL DEFAULT 0,
    like_count    INTEGER NOT NULL DEFAULT 0,
    material_status TEXT NOT NULL DEFAULT 'wait',
    material_used   TEXT NOT NULL DEFAULT '',
    material_note   TEXT NOT NULL DEFAULT '',
    summary         TEXT NOT NULL DEFAULT '',
    hot_comments    TEXT NOT NULL DEFAULT '',
    material_at     INTEGER NOT NULL DEFAULT 0,
    material_tries  INTEGER NOT NULL DEFAULT 0,
    reply_candidates TEXT NOT NULL DEFAULT '[]'
)""",
        f"CREATE UNIQUE INDEX IF NOT EXISTS {t('uq_blog_videos_obj')} ON {t('blog_videos')}(blogger_id, object_id)",
        # 的 SQLite 库：这两个索引由当时的 _add_missing_indexes 建（ADDED_INDEXES）
        f"CREATE INDEX IF NOT EXISTS {t('idx_blog_videos_material')} ON {t('blog_videos')}(material_status, material_at)",
        f"CREATE INDEX IF NOT EXISTS {t('idx_blog_videos_object')} ON {t('blog_videos')}(object_id)",
        f"""CREATE TABLE IF NOT EXISTS {t('blog_comments')} (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id    INTEGER NOT NULL,
    blogger_id  INTEGER NOT NULL,
    video_id    INTEGER NOT NULL,
    helper_id   INTEGER NOT NULL,
    content     TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'drafted',
    reason      TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL DEFAULT 0,
    approved_by INTEGER,
    claimed_at  INTEGER NOT NULL DEFAULT 0,
    sent_at     INTEGER NOT NULL DEFAULT 0,
    verified_at INTEGER NOT NULL DEFAULT 0,
    send_now_at INTEGER NOT NULL DEFAULT 0,
    kind        TEXT NOT NULL DEFAULT 'comment',
    reply_comment_id TEXT NOT NULL DEFAULT '',
    reply_nickname   TEXT NOT NULL DEFAULT '',
    reply_content    TEXT NOT NULL DEFAULT '',
    force_comment    INTEGER NOT NULL DEFAULT 0,
    sender_wx        TEXT NOT NULL DEFAULT '',
    sender_self      TEXT NOT NULL DEFAULT ''
)""",
        f"CREATE UNIQUE INDEX IF NOT EXISTS {t('uq_blog_comments_video')}"
        f" ON {t('blog_comments')}(video_id, helper_id)",
        f"CREATE INDEX IF NOT EXISTS {t('idx_blog_comments_helper_status')}"
        f" ON {t('blog_comments')}(helper_id, status, created_at)",
        f"CREATE INDEX IF NOT EXISTS {t('idx_blog_comments_owner_status')}"
        f" ON {t('blog_comments')}(owner_id, status, created_at)",
    ]


def old_mysql_statements(t):
    table = " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin"
    ident = "VARCHAR(191) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"
    return [
        f"""CREATE TABLE IF NOT EXISTS {t('bloggers')} (
    id              INT NOT NULL AUTO_INCREMENT,
    owner_id        INT NOT NULL,
    helper_id       INT NOT NULL,
    finder_username {ident} NOT NULL,
    nickname        VARCHAR(128) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    instruction     VARCHAR(600) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    auto_send       TINYINT NOT NULL DEFAULT 0,
    enabled         TINYINT NOT NULL DEFAULT 1,
    added_at        BIGINT NOT NULL DEFAULT 0,
    last_scan_at    BIGINT NOT NULL DEFAULT 0,
    next_scan_at    BIGINT NOT NULL DEFAULT 0,
    last_error      VARCHAR(255) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    backlog         INT NOT NULL DEFAULT 20,
    backlog_done    TINYINT NOT NULL DEFAULT 0,
    skip_commented  TINYINT NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    KEY {t('idx_bloggers_helper')} (helper_id, next_scan_at),
    UNIQUE KEY {t('uq_bloggers_owner_user')} (owner_id, finder_username)
){table}""",
        f"""CREATE TABLE IF NOT EXISTS {t('blog_videos')} (
    id            INT NOT NULL AUTO_INCREMENT,
    blogger_id    INT NOT NULL,
    object_id     {ident} NOT NULL,
    nonce_id      VARCHAR(191) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    description   TEXT CHARACTER SET utf8mb4 NOT NULL,
    published_at  BIGINT NOT NULL DEFAULT 0,
    found_at      BIGINT NOT NULL DEFAULT 0,
    comment_count INT NOT NULL DEFAULT 0,
    like_count    INT NOT NULL DEFAULT 0,
    material_status VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'wait',
    material_used   VARCHAR(64) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    material_note   VARCHAR(255) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    summary         TEXT CHARACTER SET utf8mb4 NULL,
    hot_comments    TEXT CHARACTER SET utf8mb4 NULL,
    material_at     BIGINT NOT NULL DEFAULT 0,
    material_tries  INT NOT NULL DEFAULT 0,
    reply_candidates TEXT CHARACTER SET utf8mb4 NULL,
    PRIMARY KEY (id),
    UNIQUE KEY {t('uq_blog_videos_obj')} (blogger_id, object_id),
    KEY {t('idx_blog_videos_material')} (material_status, material_at),
    KEY {t('idx_blog_videos_object')} (object_id)
){table}""",
        f"""CREATE TABLE IF NOT EXISTS {t('blog_comments')} (
    id          INT NOT NULL AUTO_INCREMENT,
    owner_id    INT NOT NULL,
    blogger_id  INT NOT NULL,
    video_id    INT NOT NULL,
    helper_id   INT NOT NULL,
    content     VARCHAR(400) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    status      VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'drafted',
    reason      VARCHAR(255) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    created_at  BIGINT NOT NULL DEFAULT 0,
    approved_by INT NULL,
    claimed_at  BIGINT NOT NULL DEFAULT 0,
    sent_at     BIGINT NOT NULL DEFAULT 0,
    verified_at BIGINT NOT NULL DEFAULT 0,
    send_now_at BIGINT NOT NULL DEFAULT 0,
    kind        VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'comment',
    reply_comment_id VARCHAR(128) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    reply_nickname   VARCHAR(64) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    reply_content    TEXT CHARACTER SET utf8mb4 NULL,
    force_comment    TINYINT NOT NULL DEFAULT 0,
    sender_wx        VARCHAR(128) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    sender_self      VARCHAR(191) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    PRIMARY KEY (id),
    UNIQUE KEY {t('uq_blog_comments_video')} (video_id, helper_id),
    KEY {t('idx_blog_comments_helper_status')} (helper_id, status, created_at),
    KEY {t('idx_blog_comments_owner_status')} (owner_id, status, created_at)
){table}""",
    ]


def build_old(d):
    """按 的语句建旧表（只建这三张；别的表交给 create_all）。"""
    d.script(old_mysql_statements(d.t) if d.dialect == "mysql" else old_sqlite_statements(d.t))


# ---- 假数据（随机生成，种子固定）----

NICK_CHARS = "小大老阿明华丽芳伟强静敏燕军洋勇艳杰涛超秀霞平刚桂英猫狗鱼星月风云"


def fake_data(seed=20261118, videos=700):
    """3 个博主、videos 个视频、2 台电脑：每个 (video_id, helper_id) 一条，共 2 × videos 条（约 1,400 行）。
    回复约一成，都是已发出的；另放几种边角：回复的目标或昵称是空的（跳过后清了目标）、一级评论残留目标两栏。"""
    rnd = random.Random(seed)
    bloggers = [(bid, 1, 1 + bid % 2, f"v2_fake{bid}@finder", f"博主{bid}", NOW - 86400 * bid) for bid in (1, 2, 3)]
    vids = [(vid, 1 + vid % 3, f"obj{seed}{vid:06d}", f"视频描述 {vid}", NOW - vid * 600) for vid in range(1, videos + 1)]
    comments = []
    for vid, bid, *_ in vids:
        for hid in (1, 2):
            n = len(comments)
            reply = rnd.random() < 0.1 or n % 97 == 0
            target = "".join(rnd.choice("0123456789") for _ in range(rnd.randint(15, 20)))
            nick = "".join(rnd.choice(NICK_CHARS) for _ in range(rnd.randint(2, 15)))
            if reply:
                status = "sent"
                if n % 13 == 0:                         # 跳过后清了目标两栏的回复行
                    status, target, nick = "skipped", "", ""
                elif n % 11 == 0:                       # 只有昵称是空的
                    nick = ""
                elif n % 17 == 0:                       # 只有目标是空的
                    target = ""
                kind, content = "reply", f"回复{n}"
            else:
                status = rnd.choice(("sent", "sent", "sent", "drafted", "approved", "skipped", "failed", "pending"))
                kind, content = "comment", f"评论{n}"
                if n % 29 != 0:                         # 一级评论一般没有目标；少数是热评被删后改发的，残留两栏
                    target, nick = "", ""
            comments.append({"owner_id": 1, "blogger_id": bid, "video_id": vid, "helper_id": hid, "content": content,
                             "status": status, "reason": "", "created_at": NOW - n, "kind": kind,
                             "reply_comment_id": target, "reply_nickname": nick,
                             "reply_content": "热评内容" if kind == "reply" else "",
                             "sent_at": NOW - n + 60 if status == "sent" else 0,
                             "sender_wx": f"wxid_fake{hid}" if status == "sent" else ""})
    return bloggers, vids, comments


def insert_many(d, table, cols, rows, batch=200):
    for i in range(0, len(rows), batch):
        part = rows[i:i + batch]
        marks = ", ".join("(" + ", ".join("?" * len(cols)) + ")" for _ in part)
        d.execute(f"INSERT INTO {d.t(table)} ({', '.join(cols)}) VALUES {marks}", [v for r in part for v in r])


def fill_old(d):
    bloggers, vids, comments = fake_data()
    insert_many(d, "bloggers", ("id", "owner_id", "helper_id", "finder_username", "nickname", "added_at"), bloggers)
    insert_many(d, "blog_videos", ("id", "blogger_id", "object_id", "description", "found_at"), vids)
    cols = tuple(comments[0])
    insert_many(d, "blog_comments", cols, [tuple(c[k] for k in cols) for c in comments])
    return comments


# ---- 后端 ----

def _guarded_drop(d, name):
    """只删 shared_db 里 sph_test_ 前缀的这三张表；任何一项对不上就 pytest.fail，一句都不送。"""
    table = d.t(name)
    if (d.scalar("SELECT DATABASE() AS db") != TEST_DATABASE or d.table_prefix != TEST_PREFIX
            or name not in OLD_TABLES or not TEST_TABLE_RE.fullmatch(table)):
        pytest.fail(f"升级演练只准删 {TEST_DATABASE} 里 {TEST_PREFIX} 开头的 {OLD_TABLES}，拒绝：{table!r}")
    d.execute(f"DROP TABLE IF EXISTS `{table}`")


@pytest.fixture(params=["sqlite", "mysql"])
def backend(request):
    if request.param == "sqlite":
        d = connect_sqlite(":memory:", "sph_")
        build_old(d)
        d.rows = fill_old(d)
        yield d
        d.close()
        return
    d = _mysql_db()                                     # 没开 SPH_TEST_MYSQL=1 时在这里跳过
    try:
        assert d.scalar("SELECT DATABASE()") == TEST_DATABASE and d.table_prefix == TEST_PREFIX
        for name in OLD_TABLES:
            _guarded_drop(d, name)
        build_old(d)
        d.rows = fill_old(d)
        if TEST_TABLE_RE.fullmatch(d.t("events")):
            clear_mysql_test_tables(d, only={d.t("events")})    # 事件表若已在：清掉，只看本测试记的
        yield d
    finally:
        try:
            for name in OLD_TABLES:
                _guarded_drop(d, name)
        finally:
            d.close()


def rows_of(d, table):
    return d.all(f"SELECT * FROM {d.t(table)} ORDER BY id")


def unique_indexes(d, table):
    """这张表上的唯一索引（不含主键）：{真名: [栏位, ...]}。"""
    out = {}
    if d.dialect == "mysql":
        for r in d.all("SELECT INDEX_NAME AS i, COLUMN_NAME AS c FROM information_schema.STATISTICS"
                       " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ? AND NON_UNIQUE = 0"
                       " AND INDEX_NAME <> 'PRIMARY' ORDER BY INDEX_NAME, SEQ_IN_INDEX", (d.t(table),)):
            out.setdefault(r["i"], []).append(r["c"])
        return out
    for r in d.all(f"PRAGMA index_list({d.t(table)})"):
        if r["unique"] and r["origin"] == "c":
            out[r["name"]] = [c["name"] for c in d.all(f"PRAGMA index_info({r['name']})")]
    return out


def put(d, video, helper=1, slot=0, kind="comment", target="", nick="", status="drafted"):
    return d.insert(f"INSERT INTO {d.t('blog_comments')} (owner_id, blogger_id, video_id, helper_id, content, status,"
                    " created_at, kind, reply_comment_id, reply_nickname, reply_slot) VALUES (?, ?, ?, ?, ?, ?, ?, ?,"
                    " ?, ?, ?)", (1, 1, video, helper, "演练", status, NOW, kind, target, nick, slot))


# ---- 断言 ----

def test_upgrade_columns_defaults_and_generated_values(backend):
    d = backend
    before_b, before_c = rows_of(d, "bloggers"), rows_of(d, "blog_comments")
    assert len(before_c) == 1400 and {r["kind"] for r in before_c} == {"comment", "reply"}
    assert any(r["kind"] == "reply" and r["status"] == "sent" for r in before_c)
    schema.create_all(d)
    after_b, after_c = rows_of(d, "bloggers"), rows_of(d, "blog_comments")
    assert len(after_b) == 3
    for old, new in zip(before_b, after_b):
        assert {k: new[k] for k in old} == old                      # 旧栏位一个字都没变
        assert {k: new[k] for k in BLOGGER_DEFAULTS} == BLOGGER_DEFAULTS
    assert len(after_c) == 1400
    seen = set()
    for old, new in zip(before_c, after_c):
        assert {k: new[k] for k in old} == old
        reply = old["kind"] == "reply"
        assert new["reply_slot"] == 0
        assert new["one_comment"] == (None if reply else 1)
        assert new["reply_target"] == (old["reply_comment_id"] if reply and old["reply_comment_id"] else None)
        assert new["reply_person"] == (old["reply_nickname"] if reply and old["reply_nickname"] else None)
        seen.add((reply, bool(old["reply_comment_id"]), bool(old["reply_nickname"])))
    # 假数据真的覆盖到了：回复（两栏都有 / 只缺昵称 / 只缺目标 / 两栏都空）、一级评论（没有目标 / 残留目标）
    assert seen == {(True, True, True), (True, True, False), (True, False, True), (True, False, False),
                    (False, False, False), (False, True, True)}


def test_upgrade_keys_swapped(backend):
    d = backend
    assert d.t(OLD_UNIQUE) in unique_indexes(d, "blog_comments")
    schema.create_all(d)
    got = unique_indexes(d, "blog_comments")
    assert {name: got.get(d.t(name)) for name in NEW_UNIQUE} == NEW_UNIQUE
    assert d.t(OLD_UNIQUE) not in got
    if d.dialect == "mysql":
        rows = d.all("SELECT COLUMN_NAME AS c, COLLATION_NAME AS k, EXTRA AS e FROM information_schema.COLUMNS"
                     " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ?"
                     " AND COLUMN_NAME IN ('one_comment', 'reply_target', 'reply_person')", (d.t("blog_comments"),))
        info = {r["c"]: r for r in rows}
        assert info["reply_target"]["k"] == "utf8mb4_0900_bin" and info["reply_person"]["k"] == "utf8mb4_0900_bin"
        assert all("VIRTUAL GENERATED" in info[c]["e"] for c in ("one_comment", "reply_target", "reply_person"))
    else:
        hidden = {r["name"]: r["hidden"] for r in d.all(f"PRAGMA table_xinfo({d.t('blog_comments')})")}
        assert [hidden[c] for c in ("one_comment", "reply_target", "reply_person")] == [2, 2, 2]   # 2＝虚拟生成
    schema.create_all(d)                                            # 再启动一次：什么都不变，也不报错
    assert unique_indexes(d, "blog_comments") == got


def test_upgrade_does_not_rebuild_table(backend):
    d = backend
    if d.dialect != "mysql":
        pytest.skip("只对 MySQL 有意义：SQLite 没有 INNODB_TABLES；要确认的是 MySQL 加栏位走 INSTANT、不复制表")
    name = f"{TEST_DATABASE}/{d.t('blog_comments')}"
    sql = "SELECT TABLE_ID AS i FROM information_schema.INNODB_TABLES WHERE NAME = ?"
    before = d.scalar(sql, (name,))
    if before is None:
        pytest.fail(f"读不到 information_schema.INNODB_TABLES 里 {name} 的 TABLE_ID（账号可能缺 PROCESS 权限），"
                    "没法确认升级没有重建表")
    schema.create_all(d)
    assert d.scalar(sql, (name,)) == before


def test_upgrade_constraints_enforced(backend):
    d = backend
    schema.create_all(d)
    old = next(r for r in d.rows if r["helper_id"] == 1 and r["kind"] == "comment")
    with pytest.raises(DatabaseError):                              # 旧视频（已有一级评论）：再来一条一级评论
        put(d, old["video_id"], 1, slot=1)
    old_reply = next(r for r in d.rows if r["kind"] == "reply" and r["reply_nickname"])
    with pytest.raises(DatabaseError):                              # 旧视频（已回复过）：再回同一个人
        put(d, old_reply["video_id"], old_reply["helper_id"], slot=1, kind="reply", target="x1",
            nick=old_reply["reply_nickname"])
    v = 900_001                                                     # 新视频：主行（一级评论）+ 多条回复 + 跳过的回复
    put(d, v, 1, slot=0)
    with pytest.raises(DatabaseError):                              # 第二条一级评论
        put(d, v, 1, slot=1)
    put(d, v, 1, slot=1, kind="reply", target="111", nick="甲")
    with pytest.raises(DatabaseError):                              # 同一条评论回两次
        put(d, v, 1, slot=2, kind="reply", target="111", nick="乙")
    with pytest.raises(DatabaseError):                              # 同一个人回两次
        put(d, v, 1, slot=2, kind="reply", target="222", nick="甲")
    with pytest.raises(DatabaseError):                              # 同一个编号两行
        put(d, v, 1, slot=1, kind="reply", target="333", nick="丙")
    for slot in (2, 3, 4):                                          # 跳过后清了目标的回复行：多个 NULL 可共存
        put(d, v, 1, slot=slot, kind="reply", status="skipped")
    # 只差大小写、全角半角、结尾空格的昵称算不同的人（按字节比，和 Python、SQLite 一致）
    for slot, (target, nick) in enumerate([("401", "Amy"), ("402", "amy"), ("403", "ＡＢＣ"), ("404", "ABC"),
                                           ("405", "abc"), ("406", "abc ")], start=5):
        put(d, v, 1, slot=slot, kind="reply", target=target, nick=nick, status="sent")
    put(d, v, 2, slot=0, kind="reply", target="111", nick="甲")     # 别的电脑同一个视频：各算各的
    rows = d.all(f"SELECT reply_slot, one_comment, reply_target, reply_person FROM {d.t('blog_comments')}"
                 " WHERE video_id = ? AND helper_id = 1 ORDER BY reply_slot", (v,))
    assert len(rows) == 11 and [r["one_comment"] for r in rows].count(1) == 1
    assert [r["reply_person"] for r in rows if r["reply_person"] is not None] == \
        ["甲", "Amy", "amy", "ＡＢＣ", "ABC", "abc", "abc "]


def test_upgrade_failed_unique_keeps_old_key(backend, monkeypatch):
    d = backend
    real = d.execute
    new_names = [d.t(n) for n in NEW_UNIQUE]

    def broken(sql, params=()):
        if "UNIQUE INDEX" in sql and any(n in sql for n in new_names):
            raise DatabaseError("模拟建唯一索引失败")
        return real(sql, params)

    monkeypatch.setattr(d, "execute", broken)
    schema.create_all(d)                                            # 启动照常
    monkeypatch.setattr(d, "execute", real)
    got = unique_indexes(d, "blog_comments")
    assert d.t(OLD_UNIQUE) in got and not [n for n in new_names if n in got]
    events = [r["message"] for r in d.all(f"SELECT message FROM {d.t('events')} WHERE level = 'warn'")]
    assert any("唯一索引" in m and d.t("uq_blog_comments_slot") in m for m in events)
    with pytest.raises(DatabaseError):                              # 旧唯一键还挡着：每台电脑每个视频还是一行
        put(d, d.rows[0]["video_id"], d.rows[0]["helper_id"], slot=1, kind="reply", target="9", nick="新人")
    schema.create_all(d)                                            # 下次启动：补齐，再删旧键
    got = unique_indexes(d, "blog_comments")
    assert {name: got.get(d.t(name)) for name in NEW_UNIQUE} == NEW_UNIQUE and d.t(OLD_UNIQUE) not in got
    assert len(rows_of(d, "blog_comments")) == 1400
