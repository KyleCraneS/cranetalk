"""数据表定义：SQLite 和 MySQL 各一份，栏位一一对应。

- 每条评论、作品、范例都属于一个账号（account_id）；同一个评论 ID 在两个账号下是两条独立的数据。
- 平台账号有擁有者（accounts.owner_id → users.id，NULL 表示还没有归属）。
- 关键词规则、快捷回复带平台和可选的账号：account_id 为 NULL 表示共用，共用的范围是「同一个擁有者
  （owner_id）在这个平台的所有账号」。
- 设置按作用域存：user:<使用者 id>、user:<使用者 id>:platform:<平台代码>、account:<账号 id>
  （的 global、platform:<平台代码> 还读写得了，但不再参与合并）。
- 平台使用者（users）、邀请码（invites：可自订、可多次使用、可永不过期；每次使用记在 invite_uses）、
  登录会话（user_sessions，只存 token 的 SHA-256）。
- MySQL：ID 类栏位 VARCHAR(191) + utf8mb4_bin（区分大小写、可以建索引）；TEXT 栏不设默认值，由程序在 INSERT 时给值。
  整张表也用 utf8mb4_bin，等号比较和 SQLite 一样严格。`lead` 是 MySQL 8 的保留字，一律加反引号。
  每张表都写明 DEFAULT CHARSET=utf8mb4：共用的 shared_db 库默认是 utf8mb3，绝不能靠库的默认值；
  后来补的文字栏位也要写明 CHARACTER SET utf8mb4。
- 表名前缀：TABLES 是逻辑表名；库里真正的表名、索引名、搬家用的临时表名一律经过 db.t（加上前缀，例如
  sph_accounts、sph_idx_comments_status、sph_invites_v1）。information_schema 也只问加了前缀的名字，
  而且限定 TABLE_SCHEMA = DATABASE。前缀是空字符串时和以前一模一样。
- 升级： 建的库缺 owner_id 时，create_all 会用 ALTER TABLE ADD COLUMN 补上（资料不动）。
  后来加的索引（ADDED_INDEXES）同样在启动时补建；被取代的旧索引（REPLACED_INDEXES）等新的建好才删。
  这两种索引只影响速度：MySQL 上建／删之前先把这条连线的锁等待上限调成 INDEX_LOCK_WAIT 秒（别的程序拿着表锁时
  不会一直卡住启动），建不成、删不掉都只记一条日志（也写进系统事件）照常启动，下次启动再试。
  建表、补栏位失败照旧报错：少了表或栏位，程序跑不了。补栏位的 ALTER 在 MySQL 上同样先把锁等待上限调成
  INDEX_LOCK_WAIT 秒（等不到表锁就报错，不会一直卡住启动）。
- 后来加的唯一索引（ADDED_UNIQUE_INDEXES，评论博主回复比例）不只影响速度：blog_comments 靠它们挡住「同一台电脑对
  同一个视频多条一级评论 / 同一条评论回两次 / 同一个人回两次」，建在虚拟生成栏位上（GENERATED_COLUMNS，由数据库按
  kind、目标两栏自动算，哪一版代码改了这几栏约束都跟着对）。新库：MySQL 写进 CREATE TABLE；SQLite 和所有旧库由
  _add_missing_indexes 补建，同一张表缺的放在同一句 ALTER（全成或全不成），建不成同样只记日志和系统事件、照常启动、
  下次再建。被取代的旧唯一键（REPLACED_UNIQUE）要等取代它的新唯一索引全部建好才删：没全部建好时旧唯一键留着
  （每台电脑对每个视频还是只有一行，功能变弱但不出错、不重复）；删旧唯一键失败也只记日志，下次再删。
- SQLite 的 PRAGMA table_info 看不到生成栏位，查栏位一律用 table_xinfo。
"""
from __future__ import annotations

import logging
import time
from typing import Callable

from .db import Database, DatabaseError

Namer = Callable[[str], str]        # 逻辑名 → 库里真正的名字（就是 db.t）
log = logging.getLogger("sph_reply.schema")
# MySQL：启动时补栏位、建／删索引最多等别人的表锁这么多秒（MySQL 默认是一年）。要小于连线的读超时
# （db.py 的 read_timeout=30）：等锁超时由 MySQL 回一个清楚的错误，而不是客户端先断线、不知道 DDL 做了没有
INDEX_LOCK_WAIT = 25

# 本 schema 建的表（逻辑名；测试清库时只许动这几张，而且只动加了自己前缀的）
TABLES = ("accounts", "comments", "posts", "rules", "quick_replies", "examples", "settings", "events",
          "users", "invites", "invite_uses", "user_sessions", "account_groups", "account_operators",
          "helpers", "bloggers", "blog_videos", "blog_comments")

# 旧版单账号文件：这些表存在但缺了对应的栏位
_LEGACY_MARKERS = {
    "comments": "account_id",
    "posts": "account_id",
    "rules": "platform",
    "quick_replies": "platform",
    "examples": "account_id",
    "settings": "scope",
    "events": "account_id",
}


# 邀请码：max_uses 为 NULL 表示不限次数，expires_at 为 NULL 表示永不过期；每用一次 use_count 加 1，
# 谁用的记在 invite_uses。max_uses 默认 1：系统产生的码和升级前的旧码都是「用一次」。
def sqlite_invites(t: Namer) -> str:
    return f"""CREATE TABLE IF NOT EXISTS {t('invites')} (
    code       TEXT PRIMARY KEY,
    note       TEXT NOT NULL DEFAULT '',
    created_by INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL DEFAULT 0,
    expires_at INTEGER,
    revoked    INTEGER NOT NULL DEFAULT 0,
    max_uses   INTEGER DEFAULT 1,
    use_count  INTEGER NOT NULL DEFAULT 0
)"""


INVITE_COPY_COLUMNS = "code, note, created_by, created_at, expires_at, revoked, max_uses, use_count"

# 评论博主回复比例：blog_comments 的三个虚拟生成栏位，唯一键建在它们上面。(栏位, SQLite 写法, MySQL 写法)：
# 新库原样写进 CREATE TABLE，旧库经 ADDED_COLUMNS 原样拼进 ALTER TABLE … ADD COLUMN（都是 VIRTUAL，不占空间、不重建表）。
# - one_comment：不是回复的行为 1、回复为 NULL → (video_id, helper_id, one_comment) 唯一＝最多一条一级评论；
# - reply_target / reply_person：回复且目标评论 ID / 昵称不空时等于它，否则 NULL（NULL 不参与唯一比较，跳过后清了
#   目标两栏的行就让出那个人）。
# MySQL 上这两栏和表达式里的比较一律按字节比（utf8mb4_0900_bin，NO PAD）：kind、reply_comment_id、reply_nickname
# 只写了字符集，实际是 utf8mb4_0900_ai_ci（不分大小写、全角半角），照它比就和 Python、SQLite 判断不一致；也不用
# utf8mb4_bin（PAD SPACE，会忽略结尾空格）。长度和原栏位一样（线上是 STRICT 模式，写短了连原栏位都写不进）。
GENERATED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("one_comment",
     "INTEGER GENERATED ALWAYS AS (CASE WHEN kind = 'reply' THEN NULL ELSE 1 END) VIRTUAL",
     "TINYINT GENERATED ALWAYS AS (CASE WHEN kind COLLATE utf8mb4_0900_bin = 'reply' THEN NULL ELSE 1 END) VIRTUAL"),
    ("reply_target",
     "TEXT GENERATED ALWAYS AS (CASE WHEN kind = 'reply' AND reply_comment_id <> '' THEN reply_comment_id END) VIRTUAL",
     "VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin GENERATED ALWAYS AS"
     " (CASE WHEN kind COLLATE utf8mb4_0900_bin = 'reply' AND reply_comment_id COLLATE utf8mb4_0900_bin <> ''"
     " THEN reply_comment_id END) VIRTUAL"),
    ("reply_person",
     "TEXT GENERATED ALWAYS AS (CASE WHEN kind = 'reply' AND reply_nickname <> '' THEN reply_nickname END) VIRTUAL",
     "VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin GENERATED ALWAYS AS"
     " (CASE WHEN kind COLLATE utf8mb4_0900_bin = 'reply' AND reply_nickname COLLATE utf8mb4_0900_bin <> ''"
     " THEN reply_nickname END) VIRTUAL"),
)


def _generated(column: str, mysql: bool) -> str:
    return next(m if mysql else s for c, s, m in GENERATED_COLUMNS if c == column)


def sqlite_statements(t: Namer) -> list[str]:
    return [
        f"""CREATE TABLE IF NOT EXISTS {t('accounts')} (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    platform         TEXT NOT NULL,
    uid              TEXT NOT NULL,
    nickname         TEXT NOT NULL DEFAULT '',
    avatar           TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'active',
    session_blob     TEXT,
    session_saved_at INTEGER,
    worker_id        TEXT,
    lease_until      INTEGER NOT NULL DEFAULT 0,
    created_at       INTEGER NOT NULL DEFAULT 0,
    updated_at       INTEGER NOT NULL DEFAULT 0,
    owner_id         INTEGER,
    attention        TEXT NOT NULL DEFAULT '',
    invalid_reason   TEXT NOT NULL DEFAULT '',
    last_checked_at  INTEGER NOT NULL DEFAULT 0,
    last_synced_at   INTEGER NOT NULL DEFAULT 0,
    remark           TEXT NOT NULL DEFAULT '',
    group_id         INTEGER,
    UNIQUE (platform, uid)
)""",
        f"""CREATE TABLE IF NOT EXISTS {t('comments')} (
    account_id   INTEGER NOT NULL,
    comment_id   TEXT NOT NULL,
    export_id    TEXT NOT NULL,
    video_title  TEXT NOT NULL DEFAULT '',
    nickname     TEXT NOT NULL DEFAULT '',
    content      TEXT NOT NULL DEFAULT '',
    created_at   INTEGER NOT NULL DEFAULT 0,
    status       TEXT NOT NULL,
    reason       TEXT NOT NULL DEFAULT '',
    draft        TEXT NOT NULL DEFAULT '',
    raw_json     TEXT NOT NULL DEFAULT '{{}}',
    seen_at      INTEGER NOT NULL DEFAULT 0,
    sent_at      INTEGER,
    send_after   INTEGER,
    edited       INTEGER NOT NULL DEFAULT 0,
    ai_draft     TEXT NOT NULL DEFAULT '',
    avatar       TEXT NOT NULL DEFAULT '',
    replies_json TEXT NOT NULL DEFAULT '[]',
    like_count   INTEGER NOT NULL DEFAULT 0,
    followup     INTEGER NOT NULL DEFAULT 0,
    `lead`       TEXT NOT NULL DEFAULT '',
    sent_by      TEXT NOT NULL DEFAULT '',
    rule_id      INTEGER,
    updated_at   INTEGER NOT NULL DEFAULT 0,
    lead_status  TEXT NOT NULL DEFAULT '',
    note         TEXT NOT NULL DEFAULT '',
    ack_replies  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (account_id, comment_id)
)""",
        f"CREATE INDEX IF NOT EXISTS {t('idx_comments_status')} ON {t('comments')}(account_id, status)",
        # 评论表的其余索引在 ADDED_INDEXES（新库、旧库都由 _add_missing_indexes 建）
        f"""CREATE TABLE IF NOT EXISTS {t('posts')} (
    account_id    INTEGER NOT NULL,
    export_id     TEXT NOT NULL,
    title         TEXT NOT NULL DEFAULT '',
    cover_url     TEXT NOT NULL DEFAULT '',
    create_time   INTEGER NOT NULL DEFAULT 0,
    comment_count INTEGER NOT NULL DEFAULT 0,
    read_count    INTEGER NOT NULL DEFAULT 0,
    like_count    INTEGER NOT NULL DEFAULT 0,
    fav_count     INTEGER NOT NULL DEFAULT 0,
    forward_count INTEGER NOT NULL DEFAULT 0,
    checked_count INTEGER,
    updated_at    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (account_id, export_id)
)""",
        f"""CREATE TABLE IF NOT EXISTS {t('rules')} (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    platform   TEXT NOT NULL DEFAULT 'channels',
    account_id INTEGER,
    keywords   TEXT NOT NULL,
    answers    TEXT NOT NULL,
    mode       TEXT NOT NULL DEFAULT 'ai',
    enabled    INTEGER NOT NULL DEFAULT 1,
    hits       INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL DEFAULT 0,
    owner_id   INTEGER
)""",
        f"CREATE INDEX IF NOT EXISTS {t('idx_rules_owner')} ON {t('rules')}(platform, account_id)",
        f"""CREATE TABLE IF NOT EXISTS {t('quick_replies')} (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    platform   TEXT NOT NULL DEFAULT 'channels',
    account_id INTEGER,
    text       TEXT NOT NULL,
    uses       INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL DEFAULT 0,
    owner_id   INTEGER
)""",
        f"CREATE INDEX IF NOT EXISTS {t('idx_quick_owner')} ON {t('quick_replies')}(platform, account_id)",
        f"""CREATE TABLE IF NOT EXISTS {t('examples')} (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    comment    TEXT NOT NULL,
    reply      TEXT NOT NULL,
    comment_id TEXT,
    created_at INTEGER NOT NULL DEFAULT 0,
    UNIQUE (account_id, comment_id)
)""",
        f"CREATE INDEX IF NOT EXISTS {t('idx_examples_recent')} ON {t('examples')}(account_id, created_at, id)",
        f"""CREATE TABLE IF NOT EXISTS {t('settings')} (
    scope TEXT NOT NULL,
    name  TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (scope, name)
)""",
        f"""CREATE TABLE IF NOT EXISTS {t('events')} (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER,
    ts         INTEGER NOT NULL,
    level      TEXT NOT NULL,
    message    TEXT NOT NULL
)""",
        f"CREATE INDEX IF NOT EXISTS {t('idx_events_account')} ON {t('events')}(account_id, id)",
        # 用户名存小写，所以普通的 UNIQUE 就等于不分大小写的唯一
        f"""CREATE TABLE IF NOT EXISTS {t('users')} (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    username            TEXT NOT NULL UNIQUE,
    display_name        TEXT NOT NULL DEFAULT '',
    password_hash       TEXT NOT NULL,
    role                TEXT NOT NULL DEFAULT 'member',
    status              TEXT NOT NULL DEFAULT 'active',
    created_at          INTEGER NOT NULL DEFAULT 0,
    last_login_at       INTEGER,
    password_changed_at INTEGER NOT NULL DEFAULT 0
)""",
        sqlite_invites(t),
        f"""CREATE TABLE IF NOT EXISTS {t('invite_uses')} (
    code    TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    used_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (code, user_id)
)""",
        f"""CREATE TABLE IF NOT EXISTS {t('user_sessions')} (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    created_at INTEGER NOT NULL DEFAULT 0,
    expires_at INTEGER NOT NULL DEFAULT 0,
    last_seen  INTEGER NOT NULL DEFAULT 0
)""",
        f"CREATE INDEX IF NOT EXISTS {t('idx_user_sessions_user')} ON {t('user_sessions')}(user_id)",
        f"""CREATE TABLE IF NOT EXISTS {t('account_groups')} (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    sort       INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL DEFAULT 0
)""",
        f"""CREATE TABLE IF NOT EXISTS {t('account_operators')} (
    account_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    PRIMARY KEY (account_id, user_id)
)""",
        f"CREATE INDEX IF NOT EXISTS {t('idx_account_operators_user')} ON {t('account_operators')}(user_id)",
        # ---- 评论博主：电脑小助手、博主、博主视频、待发评论 ----
        f"""CREATE TABLE IF NOT EXISTS {t('helpers')} (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id        INTEGER NOT NULL,
    name            TEXT NOT NULL DEFAULT '',
    token_hash      TEXT,
    pair_code_hash  TEXT,
    pair_expires_at INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'pending',
    wx_nickname     TEXT NOT NULL DEFAULT '',
    wx_username     TEXT NOT NULL DEFAULT '',
    version         TEXT NOT NULL DEFAULT '',
    last_seen_at    INTEGER NOT NULL DEFAULT 0,
    page_ready      INTEGER NOT NULL DEFAULT 0,
    paused_until    INTEGER NOT NULL DEFAULT 0,
    pause_reason    TEXT NOT NULL DEFAULT '',
    created_at      INTEGER NOT NULL DEFAULT 0,
    per_day         INTEGER NOT NULL DEFAULT 20,
    per_hour        INTEGER NOT NULL DEFAULT 6,
    gap_min_sec     INTEGER NOT NULL DEFAULT 180,
    gap_max_sec     INTEGER NOT NULL DEFAULT 600,
    ai_per_hour     INTEGER NOT NULL DEFAULT 30,
    material_per_hour INTEGER NOT NULL DEFAULT 60,
    quiet_start     INTEGER NOT NULL DEFAULT 22,
    quiet_end       INTEGER NOT NULL DEFAULT 8,
    next_comment_at INTEGER NOT NULL DEFAULT 0,
    last_claim_at   INTEGER NOT NULL DEFAULT 0,
    scan_day        INTEGER NOT NULL DEFAULT 0,
    scans_today     INTEGER NOT NULL DEFAULT 0,
    auto_enabled    INTEGER NOT NULL DEFAULT 0,
    wechat_running  INTEGER NOT NULL DEFAULT 0,
    wechat_version  TEXT NOT NULL DEFAULT '',
    self_username   TEXT NOT NULL DEFAULT '',
    cert_trusted    INTEGER NOT NULL DEFAULT -1,
    comment_ready   INTEGER NOT NULL DEFAULT -1,
    material_cap    INTEGER NOT NULL DEFAULT 0,
    material_hour   INTEGER NOT NULL DEFAULT 0,
    material_count  INTEGER NOT NULL DEFAULT 0,
    install_dir     TEXT NOT NULL DEFAULT '',
    reread_done     INTEGER NOT NULL DEFAULT 0,
    exec_kind       TEXT NOT NULL DEFAULT 'wechat_pc',
    account_id      INTEGER NOT NULL DEFAULT 0
)""",
        f"CREATE INDEX IF NOT EXISTS {t('idx_helpers_owner')} ON {t('helpers')}(owner_id)",
        f"CREATE UNIQUE INDEX IF NOT EXISTS {t('uq_helpers_token')} ON {t('helpers')}(token_hash)",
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
    skip_commented  INTEGER NOT NULL DEFAULT 0,
    reply_share     INTEGER NOT NULL DEFAULT 50,
    reply_threshold INTEGER NOT NULL DEFAULT 20,
    reply_people    INTEGER NOT NULL DEFAULT 1,
    reply_gap_minutes INTEGER NOT NULL DEFAULT 10,
    platform        TEXT NOT NULL DEFAULT 'wechat',
    comments_per_video INTEGER NOT NULL DEFAULT 1,
    scan_minutes    INTEGER NULL,
    follow_hours    INTEGER NOT NULL DEFAULT 2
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
    reply_candidates TEXT NOT NULL DEFAULT '[]',
    material_refresh TEXT NOT NULL DEFAULT '',
    follow_at       INTEGER NOT NULL DEFAULT 0
)""",
        f"CREATE UNIQUE INDEX IF NOT EXISTS {t('uq_blog_videos_obj')} ON {t('blog_videos')}(blogger_id, object_id)",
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
    sender_self      TEXT NOT NULL DEFAULT '',
    reply_slot       INTEGER NOT NULL DEFAULT 0,
    one_comment      {_generated('one_comment', mysql=False)},
    reply_target     {_generated('reply_target', mysql=False)},
    reply_person     {_generated('reply_person', mysql=False)}
)""",
        # 评论表的唯一键在 ADDED_UNIQUE_INDEXES（新库、旧库都由 _add_missing_indexes 建：旧库要先补上栏位才建得了）
        f"CREATE INDEX IF NOT EXISTS {t('idx_blog_comments_helper_status')}"
        f" ON {t('blog_comments')}(helper_id, status, created_at)",
        f"CREATE INDEX IF NOT EXISTS {t('idx_blog_comments_owner_status')}"
        f" ON {t('blog_comments')}(owner_id, status, created_at)",
    ]


# 建在「后来补上的栏位」上的索引：要等补完栏位才能建（只有 SQLite；MySQL 的写在 CREATE / ALTER 里）
def sqlite_after_upgrade(t: Namer) -> list[str]:
    return [f"CREATE INDEX IF NOT EXISTS {t('idx_accounts_owner')} ON {t('accounts')}(owner_id)",
            f"CREATE INDEX IF NOT EXISTS {t('idx_accounts_group')} ON {t('accounts')}(group_id)"]


# 后来加的索引（查询提速）：(表, 索引名, 栏位)，表名、索引名都是逻辑名（库里的名字经过 db.t）。
# 新库：MySQL 写进 CREATE TABLE；SQLite 和所有旧库由 _add_missing_indexes 在启动时补建，已经有了就跳过。
# 只建在数字和短 VARCHAR 栏位上（MySQL 的 TEXT 不能直接建索引）：status/sent_by/lead_status 是 VARCHAR(16)，
# export_id 是 VARCHAR(191) utf8mb4_bin，`lead` 是 VARCHAR(191)。utf8mb4 每个字算 4 字节，最长的
# idx_comments_summary 约 1000 字节、idx_comments_post_status 约 840 字节，都在 InnoDB 的 3072 字节以内；
# 加索引不改栏位，栏位的字符集、排序规则不受影响。
ADDED_INDEXES: tuple[tuple[str, str, str], ...] = (
    ("comments", "idx_comments_status_sent", "status, sent_at"),               # 已回复列表（按发出时间）
    ("comments", "idx_comments_status_created", "status, created_at"),         # 待处理 / 等待发送列表
    ("comments", "idx_comments_account_created", "account_id, created_at"),    # 统计：某些号近 N 天的新评论
    ("comments", "idx_comments_account_sent", "account_id, sent_at"),          # 统计：某些号近 N 天的回复
    ("comments", "idx_comments_post_status", "account_id, export_id, status"),     # 作品页计数（取代 idx_comments_post）
    # 每号汇总（/api/state 每 4 秒一次）的覆盖索引：汇总用到的栏位全在索引里，不用回表读整行（行里有大段 raw_json）
    ("comments", "idx_comments_summary",
     "account_id, status, followup, sent_by, edited, seen_at, sent_at, lead_status, `lead`"),
    # 读懂视频：后台每 5 秒按素材状态查全站的 busy、uploaded（material_status 是 VARCHAR(16)，约 72 字节）
    ("blog_videos", "idx_blog_videos_material", "material_status, material_at"),
    # 跳过已评论：按视频号的视频编号找同一个视频在别的博主记录下的评论（object_id 是 VARCHAR(191)，约 764 字节）
    ("blog_videos", "idx_blog_videos_object", "object_id"),
)
# 被取代的旧索引：(表, 旧索引, 取代它的新索引)。新索引确认建好之后才删旧的。
REPLACED_INDEXES: tuple[tuple[str, str, str], ...] = (
    ("comments", "idx_comments_post", "idx_comments_post_status"),
)
# 后来加的唯一索引（评论博主回复比例）：(表, 索引名, 栏位)，都是逻辑名。一条回复占 blog_comments 一行（视频的主行
# reply_slot = 0，兄弟行 1…），都在同一台电脑、同一个视频的范围里：slot 取代旧的 (video_id, helper_id)；one 最多一条
# 一级评论；target 同一条评论只回一次；person 同一个人（按昵称认）只回一次。新库：MySQL 写进 CREATE TABLE；
# SQLite 和所有旧库由 _add_missing_indexes 补建。reply_target 是 VARCHAR(128)、reply_person 是 VARCHAR(64)，
# 加上两个 INT 最长约 520 字节，在 InnoDB 的 3072 字节以内。
ADDED_UNIQUE_INDEXES: tuple[tuple[str, str, str], ...] = (
    ("blog_comments", "uq_blog_comments_slot", "video_id, helper_id, reply_slot"),
    ("blog_comments", "uq_blog_comments_one", "video_id, helper_id, one_comment"),
    ("blog_comments", "uq_blog_comments_target", "video_id, helper_id, reply_target"),
    ("blog_comments", "uq_blog_comments_person", "video_id, helper_id, reply_person"),
    ("helpers", "uq_helpers_server_account", "server_account"),
)
# 被取代的旧唯一键：(表, 旧唯一键, 取代它的新唯一索引)。新的全部建好之后才删旧的；没全部建好时旧的留着，
# 每台电脑对每个视频还是只有一行（插兄弟行会撞它，由调用方接住）。
REPLACED_UNIQUE: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("blog_comments", "uq_blog_comments_video",
     ("uq_blog_comments_slot", "uq_blog_comments_one", "uq_blog_comments_target", "uq_blog_comments_person")),
)


def _mysql_added_keys(t: Namer, table: str) -> str:
    return ",\n    ".join(f"KEY {t(name)} ({cols})" for tbl, name, cols in ADDED_INDEXES if tbl == table)


def _mysql_added_unique_keys(t: Namer, table: str) -> str:
    return ",\n    ".join(f"UNIQUE KEY {t(name)} ({cols})" for tbl, name, cols in ADDED_UNIQUE_INDEXES if tbl == table)


# shared_db 的默认字符集是 utf8mb3：每张表都写明 utf8mb4 + utf8mb4_bin，不靠库的默认值
MYSQL_TABLE_OPTIONS = " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin"
_MYSQL_TABLE = MYSQL_TABLE_OPTIONS
_ID = "VARCHAR(191) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"


def mysql_statements(t: Namer) -> list[str]:
    return [
        f"""CREATE TABLE IF NOT EXISTS {t('accounts')} (
    id               INT NOT NULL AUTO_INCREMENT,
    platform         VARCHAR(16) NOT NULL,
    uid              {_ID} NOT NULL,
    nickname         VARCHAR(191) NOT NULL DEFAULT '',
    avatar           VARCHAR(1024) NOT NULL DEFAULT '',
    status           VARCHAR(16) NOT NULL DEFAULT 'active',
    session_blob     TEXT NULL,
    session_saved_at BIGINT NULL,
    worker_id        VARCHAR(64) NULL,
    lease_until      BIGINT NOT NULL DEFAULT 0,
    created_at       BIGINT NOT NULL DEFAULT 0,
    updated_at       BIGINT NOT NULL DEFAULT 0,
    owner_id         INT NULL,
    attention        VARCHAR(255) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    invalid_reason   VARCHAR(255) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    last_checked_at  BIGINT NOT NULL DEFAULT 0,
    last_synced_at   BIGINT NOT NULL DEFAULT 0,
    remark           VARCHAR(191) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    group_id         INT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY {t('uq_accounts_platform_uid')} (platform, uid),
    KEY {t('idx_accounts_owner')} (owner_id),
    KEY {t('idx_accounts_group')} (group_id)
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('comments')} (
    account_id   INT NOT NULL,
    comment_id   {_ID} NOT NULL,
    export_id    {_ID} NOT NULL,
    video_title  TEXT NOT NULL,
    nickname     TEXT NOT NULL,
    content      TEXT NOT NULL,
    created_at   BIGINT NOT NULL DEFAULT 0,
    status       VARCHAR(16) NOT NULL,
    reason       TEXT NOT NULL,
    draft        TEXT NOT NULL,
    raw_json     MEDIUMTEXT NOT NULL,
    seen_at      BIGINT NOT NULL DEFAULT 0,
    sent_at      BIGINT NULL,
    send_after   BIGINT NULL,
    edited       INT NOT NULL DEFAULT 0,
    ai_draft     TEXT NOT NULL,
    avatar       TEXT NOT NULL,
    replies_json MEDIUMTEXT NOT NULL,
    like_count   INT NOT NULL DEFAULT 0,
    followup     INT NOT NULL DEFAULT 0,
    `lead`       VARCHAR(191) NOT NULL DEFAULT '',
    sent_by      VARCHAR(16) NOT NULL DEFAULT '',
    rule_id      INT NULL,
    updated_at   BIGINT NOT NULL DEFAULT 0,
    lead_status  VARCHAR(16) NOT NULL DEFAULT '',
    note         TEXT NOT NULL,
    ack_replies  INT NOT NULL DEFAULT 0,
    PRIMARY KEY (account_id, comment_id),
    KEY {t('idx_comments_status')} (account_id, status),
    {_mysql_added_keys(t, 'comments')}
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('posts')} (
    account_id    INT NOT NULL,
    export_id     {_ID} NOT NULL,
    title         TEXT NOT NULL,
    cover_url     TEXT NOT NULL,
    create_time   BIGINT NOT NULL DEFAULT 0,
    comment_count INT NOT NULL DEFAULT 0,
    read_count    INT NOT NULL DEFAULT 0,
    like_count    INT NOT NULL DEFAULT 0,
    fav_count     INT NOT NULL DEFAULT 0,
    forward_count INT NOT NULL DEFAULT 0,
    checked_count INT NULL,
    updated_at    BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (account_id, export_id)
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('rules')} (
    id         INT NOT NULL AUTO_INCREMENT,
    platform   VARCHAR(16) NOT NULL DEFAULT 'channels',
    account_id INT NULL,
    keywords   TEXT NOT NULL,
    answers    TEXT NOT NULL,
    mode       VARCHAR(16) NOT NULL DEFAULT 'ai',
    enabled    INT NOT NULL DEFAULT 1,
    hits       INT NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL DEFAULT 0,
    owner_id   INT NULL,
    PRIMARY KEY (id),
    KEY {t('idx_rules_owner')} (platform, account_id)
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('quick_replies')} (
    id         INT NOT NULL AUTO_INCREMENT,
    platform   VARCHAR(16) NOT NULL DEFAULT 'channels',
    account_id INT NULL,
    text       TEXT NOT NULL,
    uses       INT NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL DEFAULT 0,
    owner_id   INT NULL,
    PRIMARY KEY (id),
    KEY {t('idx_quick_owner')} (platform, account_id)
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('examples')} (
    id         INT NOT NULL AUTO_INCREMENT,
    account_id INT NOT NULL,
    comment    TEXT NOT NULL,
    reply      TEXT NOT NULL,
    comment_id {_ID} NULL,
    created_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    UNIQUE KEY {t('uq_examples_comment')} (account_id, comment_id),
    KEY {t('idx_examples_recent')} (account_id, created_at, id)
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('settings')} (
    scope VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    name  VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (scope, name)
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('events')} (
    id         BIGINT NOT NULL AUTO_INCREMENT,
    account_id INT NULL,
    ts         BIGINT NOT NULL,
    level      VARCHAR(16) NOT NULL,
    message    TEXT NOT NULL,
    PRIMARY KEY (id),
    KEY {t('idx_events_account')} (account_id, id)
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('users')} (
    id                  INT NOT NULL AUTO_INCREMENT,
    username            VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    display_name        VARCHAR(64) NOT NULL DEFAULT '',
    password_hash       VARCHAR(255) NOT NULL,
    role                VARCHAR(16) NOT NULL DEFAULT 'member',
    status              VARCHAR(16) NOT NULL DEFAULT 'active',
    created_at          BIGINT NOT NULL DEFAULT 0,
    last_login_at       BIGINT NULL,
    password_changed_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    UNIQUE KEY {t('uq_users_username')} (username)
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('invites')} (
    code       VARCHAR(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    note       VARCHAR(191) NOT NULL DEFAULT '',
    created_by INT NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL DEFAULT 0,
    expires_at BIGINT NULL,
    revoked    INT NOT NULL DEFAULT 0,
    max_uses   INT NULL DEFAULT 1,
    use_count  INT NOT NULL DEFAULT 0,
    PRIMARY KEY (code)
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('invite_uses')} (
    code    VARCHAR(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    user_id INT NOT NULL,
    used_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (code, user_id)
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('user_sessions')} (
    token_hash CHAR(64) NOT NULL,
    user_id    INT NOT NULL,
    created_at BIGINT NOT NULL DEFAULT 0,
    expires_at BIGINT NOT NULL DEFAULT 0,
    last_seen  BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (token_hash),
    KEY {t('idx_user_sessions_user')} (user_id)
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('account_groups')} (
    id         INT NOT NULL AUTO_INCREMENT,
    name       VARCHAR(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    sort       INT NOT NULL DEFAULT 0,
    created_by INT NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    UNIQUE KEY {t('uq_account_groups_name')} (name)
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('account_operators')} (
    account_id INT NOT NULL,
    user_id    INT NOT NULL,
    PRIMARY KEY (account_id, user_id),
    KEY {t('idx_account_operators_user')} (user_id)
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('helpers')} (
    id              INT NOT NULL AUTO_INCREMENT,
    owner_id        INT NOT NULL,
    name            VARCHAR(64) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    token_hash      {_ID} NULL,
    pair_code_hash  {_ID} NULL,
    pair_expires_at BIGINT NOT NULL DEFAULT 0,
    status          VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'pending',
    wx_nickname     VARCHAR(128) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    wx_username     VARCHAR(128) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    version         VARCHAR(32) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    last_seen_at    BIGINT NOT NULL DEFAULT 0,
    page_ready      TINYINT NOT NULL DEFAULT 0,
    paused_until    BIGINT NOT NULL DEFAULT 0,
    pause_reason    VARCHAR(255) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    created_at      BIGINT NOT NULL DEFAULT 0,
    per_day         INT NOT NULL DEFAULT 20,
    per_hour        INT NOT NULL DEFAULT 6,
    gap_min_sec     INT NOT NULL DEFAULT 180,
    gap_max_sec     INT NOT NULL DEFAULT 600,
    ai_per_hour     INT NOT NULL DEFAULT 30,
    material_per_hour INT NOT NULL DEFAULT 60,
    quiet_start     INT NOT NULL DEFAULT 22,
    quiet_end       INT NOT NULL DEFAULT 8,
    next_comment_at BIGINT NOT NULL DEFAULT 0,
    last_claim_at   BIGINT NOT NULL DEFAULT 0,
    scan_day        INT NOT NULL DEFAULT 0,
    scans_today     INT NOT NULL DEFAULT 0,
    auto_enabled    TINYINT NOT NULL DEFAULT 0,
    wechat_running  TINYINT NOT NULL DEFAULT 0,
    wechat_version  VARCHAR(40) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    self_username   VARCHAR(191) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    cert_trusted    TINYINT NOT NULL DEFAULT -1,
    comment_ready   TINYINT NOT NULL DEFAULT -1,
    material_cap    TINYINT NOT NULL DEFAULT 0,
    material_hour   BIGINT NOT NULL DEFAULT 0,
    material_count  INT NOT NULL DEFAULT 0,
    install_dir     VARCHAR(260) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    reread_done     TINYINT NOT NULL DEFAULT 0,
    exec_kind       VARCHAR(20) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'wechat_pc',
    account_id      INT NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    KEY {t('idx_helpers_owner')} (owner_id),
    UNIQUE KEY {t('uq_helpers_token')} (token_hash)
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('bloggers')} (
    id              INT NOT NULL AUTO_INCREMENT,
    owner_id        INT NOT NULL,
    helper_id       INT NOT NULL,
    finder_username {_ID} NOT NULL,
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
    reply_share     INT NOT NULL DEFAULT 50,
    reply_threshold INT NOT NULL DEFAULT 20,
    reply_people    INT NOT NULL DEFAULT 1,
    reply_gap_minutes INT NOT NULL DEFAULT 10,
    platform        VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'wechat',
    comments_per_video INT NOT NULL DEFAULT 1,
    scan_minutes    INT NULL,
    follow_hours    INT NOT NULL DEFAULT 2,
    PRIMARY KEY (id),
    KEY {t('idx_bloggers_helper')} (helper_id, next_scan_at),
    UNIQUE KEY {t('uq_bloggers_owner_user')} (owner_id, finder_username)
){_MYSQL_TABLE}""",
        f"""CREATE TABLE IF NOT EXISTS {t('blog_videos')} (
    id            INT NOT NULL AUTO_INCREMENT,
    blogger_id    INT NOT NULL,
    object_id     {_ID} NOT NULL,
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
    material_refresh VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT '',
    follow_at       BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    UNIQUE KEY {t('uq_blog_videos_obj')} (blogger_id, object_id),
    {_mysql_added_keys(t, 'blog_videos')}
){_MYSQL_TABLE}""",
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
    reply_slot       INT NOT NULL DEFAULT 0,
    one_comment      {_generated('one_comment', mysql=True)},
    reply_target     {_generated('reply_target', mysql=True)},
    reply_person     {_generated('reply_person', mysql=True)},
    PRIMARY KEY (id),
    {_mysql_added_unique_keys(t, 'blog_comments')},
    KEY {t('idx_blog_comments_helper_status')} (helper_id, status, created_at),
    KEY {t('idx_blog_comments_owner_status')} (owner_id, status, created_at)
){_MYSQL_TABLE}""",
    ]


# 后来加的栏位：用 结构建好的库缺这些就补上。
# (表, 栏, SQLite 写法, MySQL 写法, MySQL 同一句 ALTER 带上的索引名或 None)——表名、索引名都是逻辑名。
# MySQL 写法如果是文字栏位（VARCHAR / TEXT 等），一定要写明 CHARACTER SET utf8mb4（shared_db 默认 utf8mb3）。
ADDED_COLUMNS: tuple[tuple[str, str, str, str, str | None], ...] = (
    ("accounts", "owner_id", "INTEGER", "INT NULL", "idx_accounts_owner"),
    # 账号管理页（下一版）：备注、分组、需要处理的事、登录失效的原因、最近确认／同步的时间
    ("accounts", "attention", "TEXT NOT NULL DEFAULT ''",
     "VARCHAR(255) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''", None),
    ("accounts", "invalid_reason", "TEXT NOT NULL DEFAULT ''",
     "VARCHAR(255) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''", None),
    ("accounts", "last_checked_at", "INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0", None),
    ("accounts", "last_synced_at", "INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0", None),
    ("accounts", "remark", "TEXT NOT NULL DEFAULT ''", "VARCHAR(191) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''", None),
    ("accounts", "group_id", "INTEGER", "INT NULL", "idx_accounts_group"),
    ("rules", "owner_id", "INTEGER", "INT NULL", None),
    ("quick_replies", "owner_id", "INTEGER", "INT NULL", None),
    # 邀请码改成可多次使用：旧码补上 max_uses = 1，保持「用一次」
    ("invites", "max_uses", "INTEGER DEFAULT 1", "INT NULL DEFAULT 1", None),
    ("invites", "use_count", "INTEGER NOT NULL DEFAULT 0", "INT NOT NULL DEFAULT 0", None),
    # 自动评论总开关与环境检测（评论博主 spec §4.8）：旧的 helpers 表补上
    ("helpers", "auto_enabled", "INTEGER NOT NULL DEFAULT 0", "TINYINT NOT NULL DEFAULT 0", None),
    ("helpers", "wechat_running", "INTEGER NOT NULL DEFAULT 0", "TINYINT NOT NULL DEFAULT 0", None),
    ("helpers", "wechat_version", "TEXT NOT NULL DEFAULT ''",
     "VARCHAR(40) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''", None),
    ("helpers", "self_username", "TEXT NOT NULL DEFAULT ''",
     "VARCHAR(191) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''", None),
    # 开通自动评论：小助手心跳新报的两项，-1 没报过（旧小助手）、0 否、1 是
    ("helpers", "cert_trusted", "INTEGER NOT NULL DEFAULT -1", "TINYINT NOT NULL DEFAULT -1", None),
    ("helpers", "comment_ready", "INTEGER NOT NULL DEFAULT -1", "TINYINT NOT NULL DEFAULT -1", None),
    # 读懂视频再评论：小助手的素材能力与每小时计数；视频的素材状态、摘要、热评
    ("helpers", "material_cap", "INTEGER NOT NULL DEFAULT 0", "TINYINT NOT NULL DEFAULT 0", None),
    ("helpers", "material_hour", "INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0", None),
    ("helpers", "material_count", "INTEGER NOT NULL DEFAULT 0", "INT NOT NULL DEFAULT 0", None),
    ("blog_videos", "material_status", "TEXT NOT NULL DEFAULT 'wait'",
     "VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'wait'", None),
    ("blog_videos", "material_used", "TEXT NOT NULL DEFAULT ''",
     "VARCHAR(64) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''", None),
    ("blog_videos", "material_note", "TEXT NOT NULL DEFAULT ''",
     "VARCHAR(255) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''", None),
    ("blog_videos", "summary", "TEXT NOT NULL DEFAULT ''", "TEXT CHARACTER SET utf8mb4 NULL", None),
    ("blog_videos", "hot_comments", "TEXT NOT NULL DEFAULT ''", "TEXT CHARACTER SET utf8mb4 NULL", None),
    ("blog_videos", "material_at", "INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0", None),
    ("blog_videos", "material_tries", "INTEGER NOT NULL DEFAULT 0", "INT NOT NULL DEFAULT 0", None),
    # 小助手位置：心跳报上来的安装文件夹（旧小助手不报，留空）
    ("helpers", "install_dir", "TEXT NOT NULL DEFAULT ''",
     "VARCHAR(260) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''", None),
    # 立即发送：使用者要求马上发的时间，0 是没要求；小助手领走、撤回、退回草稿时清回 0
    ("blog_comments", "send_now_at", "INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0", None),
    # 主页上已有的旧视频评论多少条：默认 20，-1 是全部；backlog_done 是旧视频补够了没有。
    # 已有的博主补上默认值（20、没补够），下次看主页补到 20 条
    ("bloggers", "backlog", "INTEGER NOT NULL DEFAULT 20", "INT NOT NULL DEFAULT 20", None),
    ("bloggers", "backlog_done", "INTEGER NOT NULL DEFAULT 0", "TINYINT NOT NULL DEFAULT 0", None),
    # 这台电脑上次领走评论的时间（修正）：领评论先用条件更新占住它，两次领取至少隔 20 秒，多进程也成立
    ("helpers", "last_claim_at", "INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0", None),
    # 换 h10 小助手后「读不到视频、只按文案写的评论重新读视频再写」是不是已对这台电脑做过：0 没做、1 做过
    ("helpers", "reread_done", "INTEGER NOT NULL DEFAULT 0", "TINYINT NOT NULL DEFAULT 0", None),
    # 评论多的视频回复热评：小助手读素材时上报的回复候选（JSON，最多 10 条；MySQL 的 TEXT 不能有默认值，
    # 读出来 NULL 当 []）；评论是「评论」还是「回复」、回复的目标、热评被删后强制改发评论的标记
    ("blog_videos", "reply_candidates", "TEXT NOT NULL DEFAULT '[]'", "TEXT CHARACTER SET utf8mb4 NULL", None),
    ("blog_comments", "kind", "TEXT NOT NULL DEFAULT 'comment'",
     "VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'comment'", None),
    ("blog_comments", "reply_comment_id", "TEXT NOT NULL DEFAULT ''",
     "VARCHAR(128) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''", None),
    ("blog_comments", "reply_nickname", "TEXT NOT NULL DEFAULT ''",
     "VARCHAR(64) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''", None),
    ("blog_comments", "reply_content", "TEXT NOT NULL DEFAULT ''", "TEXT CHARACTER SET utf8mb4 NULL", None),
    ("blog_comments", "force_comment", "INTEGER NOT NULL DEFAULT 0", "TINYINT NOT NULL DEFAULT 0", None),
    # 每台电脑各自的每小时上限：AI 次数（看视频写摘要、写稿共用）、读视频个数；新电脑用平台配置填，旧的补 30 / 60
    ("helpers", "ai_per_hour", "INTEGER NOT NULL DEFAULT 30", "INT NOT NULL DEFAULT 30", None),
    ("helpers", "material_per_hour", "INTEGER NOT NULL DEFAULT 60", "INT NOT NULL DEFAULT 60", None),
    # 评论博主「跳过已评论」开关：1＝这个微信评论过的视频不再评论；旧博主补 0（关）
    ("bloggers", "skip_commented", "INTEGER NOT NULL DEFAULT 0", "TINYINT NOT NULL DEFAULT 0", None),
    # 这条评论是哪个微信发的：小助手领走去发时记下那台电脑当时的个人微信号、视频号身份。电脑换了微信，
    # helpers 上的身份会跟着变，按电脑认就分不清旧评论是谁发的；按微信去重只认这两栏。旧评论补栏位时按当时电脑的身份补一次
    ("blog_comments", "sender_wx", "TEXT NOT NULL DEFAULT ''",
     "VARCHAR(128) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''", None),
    ("blog_comments", "sender_self", "TEXT NOT NULL DEFAULT ''",
     "VARCHAR(191) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''", None),
    # 评论博主回复比例：每个博主回复别人评论的比例（%，100＝只回复、绝不发一级评论）、门槛（评论数到这么多才回复）、
    # 每个视频回复几个人、同一视频两条回复至少隔几分钟。已有的博主补上默认值，和以前的固定做法一样（一半、20、1 人）
    ("bloggers", "reply_share", "INTEGER NOT NULL DEFAULT 50", "INT NOT NULL DEFAULT 50", None),
    ("bloggers", "reply_threshold", "INTEGER NOT NULL DEFAULT 20", "INT NOT NULL DEFAULT 20", None),
    ("bloggers", "reply_people", "INTEGER NOT NULL DEFAULT 1", "INT NOT NULL DEFAULT 1", None),
    ("bloggers", "reply_gap_minutes", "INTEGER NOT NULL DEFAULT 10", "INT NOT NULL DEFAULT 10", None),
    # 抖音评论博主：电脑的种类（wechat_pc＝视频号小助手；server_douyin＝平台服务器上的抖音号执行者，account_id 是
    # accounts 里的抖音号）、博主所在平台、每个视频最多几条一级评论（第一期只能是 1）。旧行取默认值
    ("helpers", "exec_kind", "TEXT NOT NULL DEFAULT 'wechat_pc'",
     "VARCHAR(20) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'wechat_pc'", None),
    ("helpers", "account_id", "INTEGER NOT NULL DEFAULT 0", "INT NOT NULL DEFAULT 0", None),
    # 一个账号只能有一台服务器执行者（只算没移除的）：生成栏位 + 唯一索引，连点两下建出两台会被数据库挡住；
    # 电脑小助手（wechat_pc）和已移除的是 NULL，不占位。MySQL 上按字节比（同 blog_comments 的生成栏位）
    ("helpers", "server_account",
     "INTEGER GENERATED ALWAYS AS (CASE WHEN exec_kind <> 'wechat_pc' AND status = 'active' THEN account_id END) VIRTUAL",
     "INT GENERATED ALWAYS AS (CASE WHEN exec_kind COLLATE utf8mb4_0900_bin <> 'wechat_pc'"
     " AND status COLLATE utf8mb4_0900_bin = 'active' THEN account_id END) VIRTUAL", None),
    ("bloggers", "platform", "TEXT NOT NULL DEFAULT 'wechat'",
     "VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'wechat'", None),
    ("bloggers", "comments_per_video", "INTEGER NOT NULL DEFAULT 1", "INT NOT NULL DEFAULT 1", None),
    # 一个视频回复多人时每条回复一行：0＝视频的主行（已有的评论都是），1…＝兄弟行。旧版插评论用默认 0，
    # 「同一台电脑对同一个视频只有一行」由 uq_blog_comments_slot 照旧挡住
    ("blog_comments", "reply_slot", "INTEGER NOT NULL DEFAULT 0", "INT NOT NULL DEFAULT 0", None),
    # 新视频跟进：博主自己的扫描间隔（分钟，NULL＝用平台值）、新视频跟进几小时（0＝不跟进，默认 2）；
    # 视频的素材刷新标记（空＝没有，跟进时标记，读完素材清掉）、本视频最近一次被标跟进的时间
    ("bloggers", "scan_minutes", "INTEGER NULL", "INT NULL", None),
    ("bloggers", "follow_hours", "INTEGER NOT NULL DEFAULT 2", "INT NOT NULL DEFAULT 2", None),
    ("blog_videos", "material_refresh", "TEXT NOT NULL DEFAULT ''",
     "VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''", None),
    ("blog_videos", "follow_at", "INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0", None),
    # 三个虚拟生成栏位（见 GENERATED_COLUMNS）：要排在 kind、reply_comment_id、reply_nickname 之后（表达式用到它们）；
    # 补栏位时不带索引（MySQL 加栏位走 INSTANT，不能和 ADD INDEX 混在一句），唯一索引由 _add_missing_indexes 另外建
    *(("blog_comments", column, sqlite_spec, mysql_spec, None) for column, sqlite_spec, mysql_spec in GENERATED_COLUMNS),
)


def create_all(db: Database) -> None:
    """建表（已存在就不动），再给旧库补上后来加的栏位和索引。只碰 db.t() 给出的名字。"""
    mysql = db.dialect == "mysql"
    db.script(mysql_statements(db.t) if mysql else sqlite_statements(db.t))
    had = _columns(db, ["blog_comments"]).get("blog_comments", set())
    _add_missing_columns(db)
    if {"sender_wx", "sender_self"} - had:
        _backfill_senders(db)
    _upgrade_invites(db)
    if not mysql:
        db.script(sqlite_after_upgrade(db.t))
    _add_missing_indexes(db)


def _indexes(db: Database, table: str) -> set[str]:
    """这张表（逻辑名）上已有的索引，库里的真名。SQLite 只认建在这张表上的（索引名整个库共用）。"""
    physical = db.t(table)
    if db.dialect == "mysql":
        rows = db.all("SELECT DISTINCT INDEX_NAME AS i FROM information_schema.STATISTICS"
                      " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ?", (physical,))
        return {r["i"] for r in rows}
    return {r["name"] for r in db.all(f"PRAGMA index_list({physical})")}     # 只在 SQLite 分支


class _LockWait:
    """MySQL：真的要做 DDL 时，先把这条连线的锁等待上限调成 INDEX_LOCK_WAIT 秒；做完改回默认（全局值）。"""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.on = False

    def limit(self) -> None:
        if not self.on:
            self.db.execute(f"SET SESSION lock_wait_timeout = {INDEX_LOCK_WAIT}")
            self.on = True

    def restore(self) -> None:
        if self.on:
            self.on = False
            try:
                self.db.execute("SET SESSION lock_wait_timeout = DEFAULT")
            except DatabaseError:
                pass                    # 改不回去也无害：只是这条连线之后等表锁最多等 INDEX_LOCK_WAIT 秒


def _index_problem(db: Database, message: str) -> None:
    """只影响速度的索引没建好／没删掉：记日志，也尽量写一条系统事件（管理员在事件里看得到），然后照常启动。"""
    log.warning(message)
    try:
        db.execute(f"INSERT INTO {db.t('events')} (account_id, ts, level, message) VALUES (NULL, ?, ?, ?)",
                   (int(time.time()), "warn", message))
    except Exception:
        pass


def _add_missing_indexes(db: Database) -> None:
    """补建 ADDED_INDEXES 里还没有的索引，再删掉已经有替代的旧索引。可以重复跑。

    MySQL 没有 CREATE INDEX IF NOT EXISTS：先查 information_schema，缺的用一句 ALTER TABLE 一起加
    （InnoDB 在线加索引，不挡读写；一句只扫一次表）。ALTER 之前把锁等待上限调成 INDEX_LOCK_WAIT 秒。
    加失败了（例如另一个程序刚好同时加了）再查一次：真的还缺就记日志、照常启动（旧索引都还在，查询照样能跑，
    只是慢一些；下次启动再建）——这时被取代的旧索引一个都不删。删旧索引失败同样只记日志。
    唯一索引（ADDED_UNIQUE_INDEXES）接着由 _add_missing_unique 补，锁等待共用这一次的设置。"""
    mysql = db.dialect == "mysql"
    wait = _LockWait(db)
    try:
        for table in sorted({tbl for tbl, *_ in ADDED_INDEXES}):
            wanted = [(db.t(name), cols) for tbl, name, cols in ADDED_INDEXES if tbl == table]
            have = _indexes(db, table)
            missing = [(name, cols) for name, cols in wanted if name not in have]
            if missing:
                try:
                    if mysql:
                        wait.limit()
                        db.execute(f"ALTER TABLE {db.t(table)} " +
                                   ", ".join(f"ADD INDEX {name} ({cols})" for name, cols in missing))
                    else:
                        db.script([f"CREATE INDEX IF NOT EXISTS {name} ON {db.t(table)}({cols})"
                                   for name, cols in missing])
                except DatabaseError as e:
                    have = _indexes(db, table)
                    still = [name for name, _ in missing if name not in have]
                    if still:
                        _index_problem(db, f"数据库索引没建好（{'、'.join(still)}）：{e}。"
                                           "查询照样能用，只是慢一些；下次启动会再建")
                have = _indexes(db, table)
            for tbl, old, new in REPLACED_INDEXES:
                if tbl != table or db.t(old) not in have or db.t(new) not in have:
                    continue
                try:
                    if mysql:
                        wait.limit()
                        db.execute(f"ALTER TABLE {db.t(table)} DROP INDEX {db.t(old)}")
                    else:
                        db.execute(f"DROP INDEX IF EXISTS {db.t(old)}")
                except DatabaseError as e:
                    # 另一个程序刚好同时删掉了：已经没有就算成功；还在的话只是多一个用不上的索引
                    if db.t(old) in _indexes(db, table):
                        _index_problem(db, f"旧的数据库索引 {db.t(old)} 没删掉：{e}。不影响使用；下次启动会再删")
        _add_missing_unique(db, wait)
    finally:
        wait.restore()


def _add_missing_unique(db: Database, wait: _LockWait) -> None:
    """补建 ADDED_UNIQUE_INDEXES 里还没有的唯一索引，再删掉 REPLACED_UNIQUE 里已经全部有替代的旧唯一键。可以重复跑。

    MySQL：同一张表缺的放在同一句 ALTER TABLE … ADD UNIQUE INDEX …, ADD UNIQUE INDEX …（全成或全不成），和补栏位分开
    （补栏位走 INSTANT，不能混进 ADD INDEX），这时生成栏位已经补好了；SQLite 逐句 CREATE UNIQUE INDEX IF NOT EXISTS。
    建失败（等锁超时、另一个程序同时建了、旧资料违反约束）再查一次：真的还缺就记日志和系统事件、照常启动、下次再建。
    旧唯一键只在取代它的新唯一索引全部都在时才删，删的那句单独送；删失败同样只记日志，下次再删。"""
    mysql = db.dialect == "mysql"
    for table in sorted({tbl for tbl, *_ in ADDED_UNIQUE_INDEXES}):
        wanted = [(db.t(name), cols) for tbl, name, cols in ADDED_UNIQUE_INDEXES if tbl == table]
        have = _indexes(db, table)
        missing = [(name, cols) for name, cols in wanted if name not in have]
        if missing:
            try:
                if mysql:
                    wait.limit()
                    db.execute(f"ALTER TABLE {db.t(table)} " +
                               ", ".join(f"ADD UNIQUE INDEX {name} ({cols})" for name, cols in missing))
                else:
                    db.script([f"CREATE UNIQUE INDEX IF NOT EXISTS {name} ON {db.t(table)}({cols})"
                               for name, cols in missing])
            except DatabaseError as e:
                have = _indexes(db, table)
                still = [name for name, _ in missing if name not in have]
                if still:
                    _index_problem(db, f"数据库唯一索引没建好（{'、'.join(still)}）：{e}。旧的唯一键先留着不删，照常能用，"
                                       "只是评论博主一个视频暂时只回复 1 人；下次启动会再建")
            have = _indexes(db, table)
        for tbl, old, news in REPLACED_UNIQUE:
            if tbl != table or db.t(old) not in have or any(db.t(new) not in have for new in news):
                continue
            try:
                if mysql:
                    wait.limit()
                    db.execute(f"ALTER TABLE {db.t(table)} DROP INDEX {db.t(old)}")
                else:
                    db.execute(f"DROP INDEX IF EXISTS {db.t(old)}")
            except DatabaseError as e:
                if db.t(old) in _indexes(db, table):        # 另一个程序刚好同时删掉了：已经没有就算成功
                    _index_problem(db, f"旧的数据库唯一键 {db.t(old)} 没删掉：{e}。不出错，只是评论博主一个视频暂时"
                                       "只回复 1 人；下次启动会再删")


def _backfill_senders(db: Database) -> None:
    """刚补上 blog_comments.sender_wx / sender_self：已经发出（或正在发、发送失败）的旧评论没有记是哪个微信发的，
    按那台电脑现在的个人微信号、视频号身份补一次（只在这两栏刚补上时跑；可以重复跑：只补两栏都空的）。
    补的是上线那一刻电脑上的微信：上线前电脑换过微信的，旧评论会记成现在这个微信（没有更早的记录可查）。"""
    c, h = db.t("blog_comments"), db.t("helpers")
    db.execute(
        f"UPDATE {c} SET sender_wx = COALESCE((SELECT x.wx_username FROM {h} x WHERE x.id = {c}.helper_id), ''),"
        f" sender_self = COALESCE((SELECT x.self_username FROM {h} x WHERE x.id = {c}.helper_id), '')"
        f" WHERE status IN ('sent', 'sending', 'failed') AND sender_wx = '' AND sender_self = ''")


def _upgrade_invites(db: Database) -> None:
    """第一版的邀请码表（单次码记在 used_by、expires_at 不能是 NULL）升级成计次的样子。

    每一步都可以重复跑：用过的旧码记成用了 1 次（含注册中途挂掉、停在占位 0 的码），用的人搬进
    invite_uses；expires_at 改成可以是 NULL（MySQL 直接 MODIFY；SQLite 改不了栏位，只能换一张新表搬过去，
    搬家用的旧表叫 <前缀>invites_v1）。
    """
    t = db.t
    invites, uses = t("invites"), t("invite_uses")
    if "used_by" in _columns(db, ["invites"]).get("invites", set()):
        db.execute(f"UPDATE {invites} SET use_count = 1 WHERE used_by IS NOT NULL AND use_count = 0")
        db.execute(
            f"INSERT INTO {uses} (code, user_id, used_at)"
            f" SELECT i.code, i.used_by, COALESCE(i.used_at, 0) FROM {invites} i"
            " WHERE i.used_by IS NOT NULL AND i.used_by <> 0 AND NOT EXISTS"
            f" (SELECT 1 FROM {uses} u WHERE u.code = i.code AND u.user_id = i.used_by)")
    if db.dialect == "mysql":
        nullable = db.scalar(
            "SELECT IS_NULLABLE AS n FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()"
            " AND TABLE_NAME = ? AND COLUMN_NAME = 'expires_at'", (invites,))
        if nullable == "NO":
            db.execute(f"ALTER TABLE {invites} MODIFY COLUMN expires_at BIGINT NULL")
        return
    old = t("invites_v1")
    leftover = "invites_v1" in _columns(db, ["invites_v1"])         # 上次搬到一半就停了
    if any(r["name"] == "expires_at" and r["notnull"] for r in db.all(f"PRAGMA table_info({invites})")):
        db.execute(f"ALTER TABLE {invites} RENAME TO {old}")
        db.execute(sqlite_invites(t))
        leftover = True
    if leftover:
        db.execute(f"INSERT INTO {invites} ({INVITE_COPY_COLUMNS}) SELECT {INVITE_COPY_COLUMNS} FROM {old}"
                   f" WHERE code NOT IN (SELECT code FROM {invites})")
        db.execute(f"DROP TABLE {old}")


def _add_missing_columns(db: Database) -> None:
    """补上 ADDED_COLUMNS 里还缺的栏位。MySQL 真的要 ALTER 时，先把这条连线的锁等待上限调成 INDEX_LOCK_WAIT 秒
    （别的程序拿着表锁时不会把启动卡上一年），做完改回默认。补栏位失败照旧报错：少了栏位，程序跑不了。"""
    mysql = db.dialect == "mysql"
    tables = sorted({table for table, *_ in ADDED_COLUMNS})
    have = _columns(db, tables)
    wait = _LockWait(db)
    try:
        for table, column, sqlite_spec, mysql_spec, index in ADDED_COLUMNS:
            if column in have.get(table, set()):
                continue
            sql = f"ALTER TABLE {db.t(table)} ADD COLUMN {column} {mysql_spec if mysql else sqlite_spec}"
            if mysql and index is not None:
                sql += f", ADD KEY {db.t(index)} ({column})"
            try:
                if mysql:
                    wait.limit()
                db.execute(sql)
            except DatabaseError:
                # 另一个程序刚好同时补了这一栏（重复栏位）：再查一次，真的还缺才报错（等锁超时也在这里报出去）
                if column not in _columns(db, [table]).get(table, set()):
                    raise
    finally:
        wait.restore()


def _columns(db: Database, names: list[str] | None = None) -> dict[str, set[str]]:
    """库里已有的这些表（逻辑名；默认：判断旧版用的那几张）各有哪些栏位，按逻辑名返回；不存在的表不列出。
    实际查的是加了前缀的表：别人在同一个库里的同名表（没有我们的前缀）不算。"""
    names = list(_LEGACY_MARKERS) if names is None else list(names)
    physical = {db.t(name): name for name in names}
    out: dict[str, set[str]] = {}
    if db.dialect == "mysql":
        marks = ",".join("?" * len(physical))
        rows = db.all("SELECT TABLE_NAME AS t, COLUMN_NAME AS c FROM information_schema.COLUMNS"
                      f" WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN ({marks})", list(physical))
        for r in rows:
            name = physical.get(r["t"])
            if name is not None:
                out.setdefault(name, set()).add(r["c"])
        return out
    for table, name in physical.items():
        # table_xinfo：生成栏位（blog_comments 的 one_comment 等）table_info 看不到，看不到就会每次启动都想再补一次
        cols = {r["name"] for r in db.all(f"PRAGMA table_xinfo({table})")}     # 只在 SQLite 分支
        if cols:
            out[name] = cols
    return out


def is_legacy(db: Database) -> bool:
    """库里是不是旧版单账号的表（有表却缺了账号/平台/作用域栏位）。只看加了自己前缀的表。"""
    have = _columns(db)
    return any(table in have and column not in have[table] for table, column in _LEGACY_MARKERS.items())
