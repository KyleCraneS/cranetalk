"""数据层：Storage 管整个数据库，Store 是某一个账号的视图。

- Storage：账号表（含擁有者）、跨账号的列表与统计（account_id=None 表示全部账号，给清单表示这些账号，
  空清单表示一个都没有）、按作用域存的设置与合并后的设置、事件记录，以及平台使用者、邀请码、登录会话。
- Store：一个账号的视图。保留单账号时代的全部方法名和参数，所有读写自动限定在这个账号；
  规则和快捷回复另外带上「同一个擁有者在同平台共用的」（account_id 为 NULL）。service.py、engine.py 照旧用它。
- Store(path) 仍可直接用：打开（或新建）SQLite 文件，建立默认账号（channels / local，没有擁有者）并成为它的视图。
  旧版单账号文件（表里没有 account_id）不在这里升级，打开时拋 StorageError，请用 sph-reply migrate。

同一套 SQL（? 占位）跑在 SQLite 和 MySQL 上；方言不同的地方（忽略重复的 INSERT、upsert）按 db.dialect 写两种。
表名一律经过 db.t()（加上表名前缀，例如共用的 shared_db 库里是 sph_comments）；SQL 里不准写死表名。
例外只有一族：DatabaseError（StorageError、OwnershipError 都是它的子类）。
密码只以哈希存在 users.password_hash，只有 get_user / find_user 会带出这一栏（给 UserService 核对密码用）；
登录会话只存 token 的 SHA-256。
"""
from __future__ import annotations

import calendar
import copy
import functools
import json
import re
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable

from . import config as _config
from . import schema
from .db import Database, DatabaseError, check_table_prefix, connect_sqlite

# sending：已经认领、正在发给微信。先改成这个状态再发，别处就不会把同一条再发一次。
STATUSES = ("pending", "drafted", "approved", "sending", "sent", "skipped", "flagged", "failed")
KEEP: Any = object()        # 「这一列不动」的占位值，用于可以被清空的列
LEAD_STATUSES = ("", "done", "invalid")     # 线索跟进：'' 未跟进 / done 已跟进 / invalid 无效
OPEN_STATUSES = ("flagged", "failed", "drafted", "pending")

PLATFORMS: tuple[str, ...] = tuple(_config.PLATFORMS)     # 平台代码只有 config.PLATFORMS 一份，这里照它的顺序
ACCOUNT_STATUSES = ("active", "login_required", "unbound")
DEFAULT_PLATFORM = "channels"
DEFAULT_UID = "local"       # Store(path) 兼容用的默认账号
LEGACY_MESSAGE = "这是旧版数据文件，请先运行 sph-reply migrate"

# `lead` 是 MySQL 8 的保留字，一律加反引号（SQLite 也认）
TABS = {
    "todo": "(c.status IN ('flagged','failed','drafted','pending') OR (c.status='sent' AND c.followup=1))",
    "queue": "c.status IN ('approved','sending')",
    "sent": "c.status='sent'",
    "skipped": "c.status='skipped'",
    "leads": "c.`lead`<>''",
    "followup": "c.status='sent' AND c.followup=1",
    "all": "1=1",
}
# 本来就要整个排序的，最后带上 (account_id, comment_id)：并列的评论顺序固定，分页（offset）不会重复或漏掉。
# 已回复只按 sent_at：这样能顺着索引 (status, sent_at) 倒着读、读够一页就停（并列时按索引里的顺序，也是固定的）
TAB_ORDER = {
    "queue": "COALESCE(c.send_after, 0), c.created_at, c.account_id, c.comment_id",
    "sent": "c.sent_at DESC",
}
# MySQL 的已回复：发出时间相同时再按 (account_id, comment_id) 倒排，次序确定、分页不重不漏。InnoDB 的
# (status, sent_at) 索引本来就带着主键 (account_id, comment_id)，照样顺着索引倒着读、不用另外排序。
# SQLite 维持只按 sent_at（它的索引带的是 rowid，加上这两栏反而要临时排序；并列时按索引里的顺序，也是固定的）
MYSQL_TAB_ORDER = {**TAB_ORDER, "sent": "c.sent_at DESC, c.account_id DESC, c.comment_id DESC"}
DEFAULT_ORDER = "c.created_at DESC, c.seen_at DESC, c.account_id DESC, c.comment_id DESC"
# 条件里带 status='sent'（占大多数的状态）的筛选：不限账号时 SQLite 别走 status 开头的索引（见 Storage._unindexed）
SENT_HEAVY_TABS = ("todo", "followup")
# 不限账号时条件用得上索引的筛选（其余的不限账号时整表读一遍，见 Storage.list_comments）
INDEXED_TABS = ("queue", "sent", "skipped")
# 列表和导出只取界面（comment_dict）、CSV、通知用得到的列：不读 raw_json（每条约 1 KB，只有发送时要用）
LIST_COLUMNS = ("c.account_id, c.comment_id, c.export_id, c.video_title, c.nickname, c.avatar, c.content,"
                " c.created_at, c.status, c.reason, c.draft, c.ai_draft, c.edited, c.send_after, c.sent_at,"
                " c.sent_by, c.like_count, c.followup, c.`lead`, c.lead_status, c.note, c.rule_id, c.replies_json")
# 同步比对用的摘要（Store.comment_digest）：核对发送结果要的状态和稿子，判断「回复、点赞、追问变没变」要的
# 对话串、点赞数、追问标记和 ack_replies。不读 raw_json
DIGEST_COLUMNS = ("comment_id, status, reason, draft, ai_draft, edited, sent_by, like_count, followup, ack_replies,"
                  " replies_json")
# Store.add / add_many 写的列（顺序就是参数的顺序）
ADD_COLUMNS = ("account_id", "comment_id", "export_id", "video_title", "nickname", "content", "created_at", "status",
               "reason", "draft", "raw_json", "seen_at", "ai_draft", "avatar", "replies_json", "like_count", "followup",
               "`lead`", "note", "updated_at")
ADD_BATCH = 100             # 批量新增时一句 INSERT 最多带这么多条（MySQL 一句约 100～200 KB）


def joined(db: Database, columns: str = "c.*", hint: str = "") -> str:
    """评论连同它所在作品的资料。详情用 c.*（整行），列表用 LIST_COLUMNS。hint 接在评论表的别名后面（SQLite 的 NOT INDEXED）。"""
    return (f"SELECT {columns}, p.title AS post_title, p.create_time AS post_time, p.cover_url AS post_cover,"
            f" p.read_count AS post_reads FROM {db.t('comments')} c{hint}"
            f" LEFT JOIN {db.t('posts')} p ON p.account_id = c.account_id AND p.export_id = c.export_id")
NOT_SELF = "reason <> '自己发的评论'"
UNCONFIRMED_REASON = "结果未确认"      # failed 的原因以它开头＝上次发送的结果没确认（service.UNCONFIRMED 就是它）
IGNORED_REASON = "手动忽略"            # skipped 的原因＝人点了「忽略」（service.IGNORED_REASON 就是它）
# 汇总里除了按状态计数以外的数字。? 的值见 Storage._summary_args；用到的栏位都在覆盖索引 idx_comments_summary 里
SUMMARY_SUMS = (
    "SUM(CASE WHEN status='sent' AND followup=1 THEN 1 ELSE 0 END) AS followup,"
    " SUM(CASE WHEN status='sent' AND sent_by='auto' AND edited=0 AND seen_at>=? THEN 1 ELSE 0 END) AS auto_week,"
    " SUM(CASE WHEN status IN ('sent','flagged','failed') AND seen_at>=? THEN 1 ELSE 0 END) AS handled_week,"
    " SUM(CASE WHEN `lead`<>'' THEN 1 ELSE 0 END) AS leads,"
    " SUM(CASE WHEN `lead`<>'' AND lead_status='' THEN 1 ELSE 0 END) AS leads_open,"
    " SUM(CASE WHEN `lead`<>'' AND seen_at>=? THEN 1 ELSE 0 END) AS leads_today,"
    " SUM(CASE WHEN status='sent' AND sent_at>=? THEN 1 ELSE 0 END) AS sent_24h,"
    " SUM(CASE WHEN status='sent' AND sent_by='auto' AND sent_at>=? THEN 1 ELSE 0 END) AS auto_24h,"
    " SUM(CASE WHEN status='sent' AND sent_at>=? THEN 1 ELSE 0 END) AS sent_hour")
SUMMARY_KEYS = ("followup", "auto_week", "handled_week", "leads", "leads_open", "leads_today", "sent_24h", "auto_24h",
                "sent_hour")
MAX_EVENTS = 1000           # 每个账号（以及全局）各留最新的这么多条
# 一句多行 INSERT 最多这么多对运营人：批量接口的上限（200 个号 × 50 个人）正好一句；2 万个占位符低于 SQLite 的
# 32766，MySQL（pymysql 在客户端代入参数）一句约 200 KB，远低于 max_allowed_packet
OPERATOR_CHUNK = 10000
MAX_EXAMPLES = 100          # 每个账号各留最新的这么多条
# 账号资料对外只给这些列；session_blob（加密的登录会话）不随账号资料带出去
ACCOUNT_COLUMNS = ("id, platform, uid, nickname, avatar, status, session_saved_at, worker_id, lease_until,"
                   " created_at, updated_at, owner_id, attention, invalid_reason, last_checked_at, last_synced_at,"
                   " remark")
# set_account_meta 只收这几个栏位 → (类型, 最长字数)；文字栏位超长时：remark 是人填的，拋 ValueError；
# attention / invalid_reason 是系统写的（可能带着平台的原话），截断，绝不因为太长而写不进去
META_FIELDS: dict[str, tuple[str, int]] = {
    "attention": ("text", 255), "invalid_reason": ("text", 255), "remark": ("text", 191),
    "last_checked_at": ("int", 0), "last_synced_at": ("int", 0), "group_id": ("group", 0),
}
GROUP_NAME_MAX = 20
GROUP_EXISTS = "分组名已存在"
GROUP_ORDER_BAD = "分组顺序要包含现有的全部分组，每个正好一次（可能有人刚增删了分组，请刷新后再试）"
GROUP_BAD_CHARS = "分组名不能含换行或看不见的控制字符"
OWNED_MESSAGE = "这个账号已被其他用户绑定，如需转移请联系管理员"

USER_ROLES = ("admin", "member")
USER_STATUSES = ("active", "disabled")
# 使用者资料对外只给这些列；password_hash 只有 get_user / find_user 带
USER_COLUMNS = "id, username, display_name, role, status, created_at, last_login_at, password_changed_at"
USER_FIELDS = ("display_name", "password_hash", "role", "status", "last_login_at", "password_changed_at")
INVITE_COLUMNS = "code, note, created_by, created_at, expires_at, max_uses, use_count, revoked"
DELETED_USER = "已删除的用户"            # 邀请码「谁用过」里，使用者已被删掉时显示的名字
# 邀请码还能用：没作废、没过期（NULL＝永不过期）、没用满（NULL＝不限次数）。认领和「只查不用」共用这一句
INVITE_USABLE = "revoked = 0 AND (expires_at IS NULL OR expires_at > ?) AND (max_uses IS NULL OR use_count < max_uses)"
SESSION_COLUMNS = "token_hash, user_id, created_at, expires_at, last_seen"

_PLATFORM_RE = "(?:" + "|".join(PLATFORMS) + ")"
_SCOPE_RE = re.compile(rf"global|platform:{_PLATFORM_RE}|account:[0-9]+|user:[0-9]+(?::platform:{_PLATFORM_RE})?")


class StorageError(DatabaseError):
    """数据层自己的错误（旧版数据文件、账号不存在等）。是 DatabaseError 的子类，调用方捕获一种就够。"""


class OwnershipError(StorageError):
    """这个平台账号已经属于别的使用者。"""


def day_start(now: int) -> int:
    t = time.localtime(now)
    return int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)))


def local_offset(now: int) -> int:
    """本机时区在 now 那一刻比 UTC 快多少秒（北京时间是 28800）。统计按它切本地的日和小时。"""
    return calendar.timegm(time.localtime(int(now))) - int(now)


AccountScope = int | list[int] | None       # 跨账号查询的 account_id 参数


def _scope(account_id: AccountScope, column: str = "c.account_id") -> tuple[str, list[Any]]:
    """限定账号的 WHERE 片段（接在已有条件后面）。

    None：全部账号，不加条件；int：这一个；清单：这些（空清单＝一个都没有，不是全部）。
    """
    if account_id is None:
        return "", []
    if isinstance(account_id, (list, tuple, set, frozenset)):
        ids = sorted({int(a) for a in account_id})
        if not ids:
            return " AND 1=0", []
        return f" AND {column} IN ({','.join('?' * len(ids))})", ids
    return f" AND {column} = ?", [int(account_id)]


def _like(q: str) -> str:
    """搜索词里的 % 和 _ 当普通字符。配合 ESCAPE '!'（MySQL 字符串里的反斜线另有含义，不用它）。"""
    return "%" + q.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


def _num(value: Any) -> int:
    return int(value or 0)      # MySQL 的 SUM 返回 Decimal，空表返回 NULL


def comment_dict(row: dict[str, Any]) -> dict[str, Any]:
    """给界面用的评论数据。row 可以来自 get_full / list_comments，也可以来自 get。"""
    keys = row.keys()
    joined = "post_title" in keys
    return {
        "id": row["comment_id"],
        "account_id": row["account_id"] if "account_id" in keys else None,
        "export_id": row["export_id"],
        "nickname": row["nickname"],
        "avatar": row["avatar"],
        "content": row["content"],
        "created_at": row["created_at"],
        "status": row["status"],
        "reason": row["reason"],
        "draft": row["draft"],
        "ai_draft": row["ai_draft"],
        "edited": bool(row["edited"]),
        "send_after": row["send_after"],
        "sent_at": row["sent_at"],
        "sent_by": row["sent_by"],
        "like_count": row["like_count"],
        "followup": bool(row["followup"]),
        "lead": row["lead"].split(",") if row["lead"] else [],
        "lead_status": row["lead_status"],
        "note": row["note"],
        "rule_id": row["rule_id"],
        "replies": json.loads(row["replies_json"] or "[]"),
        "post": {
            "title": (row["post_title"] if joined else "") or row["video_title"],
            "time": (row["post_time"] if joined else 0) or 0,
            "cover": (row["post_cover"] if joined else "") or "",
            "reads": (row["post_reads"] if joined else 0) or 0,
        },
    }


def _check_scope(scope: str) -> None:
    """作用域：user:<使用者>、user:<使用者>:platform:<平台>、account:<账号>（另收旧的 global、platform:<平台>）。"""
    if not isinstance(scope, str) or not _SCOPE_RE.fullmatch(scope):
        raise ValueError(f"设置作用域不对：{scope}")


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


class Storage:
    """整个数据库：账号、跨账号查询、设置、事件。view(aid) 取得某个账号的 Store。"""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.lock = threading.RLock()                   # 账号表的「先查再写」
        self._account_locks: dict[int, threading.RLock] = {}
        if schema.is_legacy(db):
            raise StorageError(LEGACY_MESSAGE)
        schema.create_all(db)

    @classmethod
    def sqlite(cls, path: str | Path = ":memory:", table_prefix: str = "") -> "Storage":
        """table_prefix 默认空字符串（本机、示范、旧文件都不加前缀）。前缀不合法时什么都不建就拋 DatabaseError。"""
        check_table_prefix(table_prefix)
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        db = connect_sqlite(path, table_prefix)
        try:
            return cls(db)
        except BaseException:
            db.close()                                  # 旧版文件：不留着连接，文件照样能挪走
            raise

    def close(self) -> None:
        self.db.close()

    def account_lock(self, aid: int) -> threading.RLock:
        """同一个账号在本程序里的所有视图共用一把锁（保证「先查再改」的几步不被同账号的别的线程插进来）。"""
        with self.lock:
            return self._account_locks.setdefault(int(aid), threading.RLock())

    def view(self, aid: int) -> "Store":
        return Store(storage=self, account_id=aid)

    # ---- 方言 ----

    def insert_ignore(self) -> str:
        """已存在就不插入（主键或唯一键重复）。"""
        return "INSERT IGNORE" if self.db.dialect == "mysql" else "INSERT OR IGNORE"

    def _unindexed(self, column: str) -> str:
        """让这一项条件不走索引（只对 SQLite）。SQLite 没有统计信息，会把占七成的 status='sent' 当成很少的行，
        挑 status 开头的索引再一行行回表，比整表读一遍还慢；一元 + 在 SQLite 里不改值，只让规划器不用这一栏的索引。
        MySQL 有统计信息，自己会挑对，照原样写（MySQL 的 + 会把文字转成数字，不能用）。"""
        return f"+{column}" if self.db.dialect == "sqlite" else column

    def upsert(self, table: str, keys: tuple[str, ...], row: dict[str, Any]) -> None:
        """按 keys 插入或更新；row 里 keys 以外的列在已存在时被覆盖，row 里没有的列不动。table 是逻辑表名。"""
        cols = list(row)
        updates = [c for c in cols if c not in keys]
        head = f"INSERT INTO {self.db.t(table)} ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})"
        if self.db.dialect == "mysql":
            sql = head + " AS incoming ON DUPLICATE KEY UPDATE " + ", ".join(f"{c} = incoming.{c}" for c in updates)
        else:
            sql = head + f" ON CONFLICT ({', '.join(keys)}) DO UPDATE SET " + \
                ", ".join(f"{c} = excluded.{c}" for c in updates)
        self.db.execute(sql, [row[c] for c in cols])

    # ---- 账号 ----

    def _account_columns(self) -> str:
        """账号资料的列。group_id 只在分组还存在时才给：删分组中途失败、或和分组写入并发时留下的悬空 id 读出来是 None。"""
        t = self.db.t
        return (f"{ACCOUNT_COLUMNS}, (SELECT g.id FROM {t('account_groups')} g"
                f" WHERE g.id = {t('accounts')}.group_id) AS group_id")

    def list_accounts(self, include_unbound: bool = False, owner_id: int | None = None) -> list[dict[str, Any]]:
        """owner_id=None：所有人的号；给了就只列这个使用者的。"""
        conds: list[str] = [] if include_unbound else ["status <> 'unbound'"]
        args: list[Any] = []
        if owner_id is not None:
            conds.append("owner_id = ?")
            args.append(int(owner_id))
        where = " WHERE " + " AND ".join(conds) if conds else ""
        return self.db.all(f"SELECT {self._account_columns()} FROM {self.db.t('accounts')}{where} ORDER BY id", args)

    def get_account(self, aid: int) -> dict[str, Any] | None:
        return self.db.one(f"SELECT {self._account_columns()} FROM {self.db.t('accounts')} WHERE id = ?", (aid,))

    def find_account(self, platform: str, uid: str) -> dict[str, Any] | None:
        return self.db.one(f"SELECT {self._account_columns()} FROM {self.db.t('accounts')} WHERE platform = ? AND uid = ?",
                           (platform, uid))

    def upsert_account(self, platform: str, uid: str, nickname: str, avatar: str, now: int,
                       owner_id: int | None = None) -> tuple[int, bool]:
        """登录读到的账号：已存在就更新昵称头像（解绑过的改回 active），不存在就新增。返回 (id, 是否新增)。

        owner_id 是扫码的使用者：
        - 号还绑在别人名下（状态不是 unbound、擁有者不是 NULL 也不是这个人）→ 拋 OwnershipError，什么都不改；
        - 解绑过的号、还没有擁有者的旧号 → 改归这个人（历史资料跟着号走）；新号直接归这个人。
        owner_id=None（旧的单账号模式、命令行）：不检查，也不改擁有者。
        「检查 + 改归属」是同一句条件 UPDATE，两个程序同时抢同一个号也只有一个改得成。
        """
        if platform not in PLATFORMS:
            raise ValueError(f"未知的平台：{platform}")
        uid = str(uid or "")
        if not uid or len(uid) > 191:
            raise ValueError("账号 ID 不对")
        nickname = (nickname or "")[:191]
        avatar = avatar or ""
        if len(avatar) > 1024:
            avatar = ""                                 # 地址太长就不存，界面显示默认头像
        now = int(now)
        owner = None if owner_id is None else int(owner_id)
        with self.lock:
            for attempt in (1, 2):
                found = self.find_account(platform, uid)
                if found is not None:
                    sets, args = "nickname = ?, avatar = ?, updated_at = ?", [nickname, avatar, now]
                    where, wargs = "id = ?", [found["id"]]
                    if owner is not None:
                        sets += ", owner_id = ?"
                        args.append(owner)
                        where += " AND (owner_id IS NULL OR owner_id = ? OR status = 'unbound')"
                        wargs.append(owner)
                    # status 放最后、只看自己：MySQL 的 SET 由左到右生效，WHERE 用的是改之前的值
                    sets += ", status = CASE WHEN status = 'unbound' THEN 'active' ELSE status END"
                    n = self.db.execute(f"UPDATE {self.db.t('accounts')} SET {sets} WHERE {where}", [*args, *wargs])
                    if owner is not None and n != 1:
                        raise OwnershipError(OWNED_MESSAGE)
                    return int(found["id"]), False
                try:
                    aid = self.db.insert(
                        f"INSERT INTO {self.db.t('accounts')} (platform, uid, nickname, avatar, status, lease_until,"
                        " created_at, updated_at, owner_id) VALUES (?,?,?,?,?,?,?,?,?)",
                        (platform, uid, nickname, avatar, "active", 0, now, now, owner))
                    return int(aid), True
                except DatabaseError:
                    if attempt == 2:
                        raise
                    # 另一个程序刚好同时新增了同一个号（唯一键冲突）：再查一次，走更新（含擁有者检查）
        raise AssertionError("unreachable")

    def set_account_owner(self, aid: int, owner_id: int | None) -> bool:
        """管理员把账号转给另一个使用者（None：变成没有擁有者）。返回账号是否存在。
        目标使用者不存在时拋 StorageError("找不到这个用户")，什么都不改。"""
        owner = None if owner_id is None else int(owner_id)
        if owner is not None and self.db.scalar(f"SELECT id FROM {self.db.t('users')} WHERE id = ?",
                                                (owner,)) is None:
            raise StorageError("找不到这个用户")
        return self.db.execute(f"UPDATE {self.db.t('accounts')} SET owner_id = ? WHERE id = ?", (owner, aid)) == 1

    def set_account_status(self, aid: int, status: str) -> bool:
        if status not in ACCOUNT_STATUSES:
            raise ValueError(f"未知的账号状态：{status}")
        # 回到 active（重新扫码成功）时，上次登录失效的原因不再有意义，一起清掉
        sets = "status = ?, invalid_reason = ''" if status == "active" else "status = ?"
        return self.db.execute(f"UPDATE {self.db.t('accounts')} SET {sets} WHERE id = ?", (status, aid)) == 1

    # ---- 账号附加资料：备注、分组、运营人、需要处理、最近同步 ----

    def set_account_meta(self, aid: int, **fields: Any) -> bool:
        """改账号的附加栏位（只收 META_FIELDS 里的）。其他键、类型不对、备注太长、分组不存在都拋 ValueError，
        而且一个都不改。返回账号是否存在。attention / invalid_reason 太长时截断。"""
        unknown = [k for k in fields if k not in META_FIELDS]
        if unknown:
            raise ValueError("不能修改的栏位：" + "、".join(unknown))
        values: dict[str, Any] = {}
        for name, value in fields.items():
            kind, limit = META_FIELDS[name]
            if kind == "text":
                if not isinstance(value, str):
                    raise ValueError(f"{name} 必须是文字")
                if len(value) > limit:
                    if name == "remark":
                        raise ValueError(f"备注最多 {limit} 个字")
                    value = value[:limit]
            elif kind == "int":
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError(f"{name} 必须是整数")
            elif value is not None and (isinstance(value, bool) or not isinstance(value, int)):
                raise ValueError("分组 ID 不对")
            values[name] = value
        if not values:
            return self.get_account(aid) is not None
        sets = ", ".join(f"{k} = ?" for k in values)
        args: list[Any] = [*values.values(), int(aid)]
        guard = ""
        gid = values.get("group_id")
        if gid is not None:
            # 分组存在才写：和删分组并发也不会留下指向已删分组的 group_id
            guard = f" AND EXISTS (SELECT 1 FROM {self.db.t('account_groups')} WHERE id = ?)"
            args.append(gid)
        if self.db.execute(f"UPDATE {self.db.t('accounts')} SET {sets} WHERE id = ?{guard}", args) == 1:
            return True
        if gid is not None and self.db.scalar(
                f"SELECT id FROM {self.db.t('account_groups')} WHERE id = ?", (gid,)) is None:
            raise ValueError("分组不存在")
        return False

    @staticmethod
    def _group_name(name: str) -> str:
        """分组名：去掉前后空白，1 到 GROUP_NAME_MAX 个字，不能含 Unicode Cc（换行、制表、NUL…）、
        Cf（零宽字符、方向控制 U+202E…）类字符——名字显示在所有人的界面上。"""
        name = name.strip() if isinstance(name, str) else ""
        if not name or len(name) > GROUP_NAME_MAX:
            raise ValueError(f"分组名要 1 到 {GROUP_NAME_MAX} 个字")
        if any(unicodedata.category(ch) in ("Cc", "Cf") for ch in name):
            raise ValueError(GROUP_BAD_CHARS)
        return name

    def list_groups(self) -> list[dict[str, Any]]:
        """分组清单（按 sort、id），accounts 是组里没解绑的号的数量。一条 SQL。"""
        t = self.db.t
        rows = self.db.all(
            "SELECT g.id, g.name, g.sort, g.created_by, g.created_at, COUNT(a.id) AS accounts"
            f" FROM {t('account_groups')} g LEFT JOIN {t('accounts')} a ON a.group_id = g.id AND a.status <> 'unbound'"
            " GROUP BY g.id, g.name, g.sort, g.created_by, g.created_at ORDER BY g.sort, g.id")
        return [{**r, "accounts": _num(r["accounts"])} for r in rows]

    def create_group(self, name: str, created_by: int, now: int) -> int:
        name = self._group_name(name)
        t = self.db.t
        with self.lock:
            if self.db.scalar(f"SELECT id FROM {t('account_groups')} WHERE name = ?", (name,)) is not None:
                raise ValueError(GROUP_EXISTS)
            sort = _num(self.db.scalar(f"SELECT MAX(sort) FROM {t('account_groups')}")) + 1
            try:
                return int(self.db.insert(
                    f"INSERT INTO {t('account_groups')} (name, sort, created_by, created_at) VALUES (?,?,?,?)",
                    (name, sort, int(created_by), int(now))))
            except DatabaseError:
                # 另一个程序刚好同时建了同名的组（唯一键冲突）
                if self.db.scalar(f"SELECT id FROM {t('account_groups')} WHERE name = ?", (name,)) is not None:
                    raise ValueError(GROUP_EXISTS) from None
                raise

    def rename_group(self, gid: int, name: str) -> bool:
        name = self._group_name(name)
        t = self.db.t
        with self.lock:
            clash = self.db.scalar(f"SELECT id FROM {t('account_groups')} WHERE name = ? AND id <> ?", (name, gid))
            if clash is not None:
                raise ValueError(GROUP_EXISTS)
            if self.db.scalar(f"SELECT id FROM {t('account_groups')} WHERE id = ?", (gid,)) is None:
                return False
            try:
                self.db.execute(f"UPDATE {t('account_groups')} SET name = ? WHERE id = ?", (name, gid))
            except DatabaseError:
                if self.db.scalar(f"SELECT id FROM {t('account_groups')} WHERE name = ? AND id <> ?",
                                  (name, gid)) is not None:
                    raise ValueError(GROUP_EXISTS) from None
                raise
            return True

    def reorder_groups(self, ids: list[int]) -> None:
        """按 ids 的顺序把分组的 sort 设成 0..n-1。ids 必须恰好是现有全部分组的一个排列（缺、多、重复、
        不存在都拋 ValueError，什么都不改）。一条 UPDATE … CASE 写完（SQLite、MySQL 都是单句原子）。
        核对和写入之间别的程序刚好新建了分组：新组不在 ids 里，sort 不动（排在它原来的位置），不报错。"""
        if (not isinstance(ids, list) or not ids
                or any(isinstance(g, bool) or not isinstance(g, int) for g in ids)):
            raise ValueError(GROUP_ORDER_BAD)
        if len(set(ids)) != len(ids):
            raise ValueError(GROUP_ORDER_BAD)
        t = self.db.t
        with self.lock:
            existing = {int(r["id"]) for r in self.db.all(f"SELECT id FROM {t('account_groups')}")}
            if set(ids) != existing:
                raise ValueError(GROUP_ORDER_BAD)
            cases = " ".join("WHEN ? THEN ?" for _ in ids)
            args: list[int] = [v for i, gid in enumerate(ids) for v in (gid, i)]
            marks = ",".join("?" * len(ids))
            self.db.execute(f"UPDATE {t('account_groups')} SET sort = CASE id {cases} ELSE sort END"
                            f" WHERE id IN ({marks})", args + list(ids))

    def delete_group(self, gid: int) -> bool:
        """删掉分组；组里的号全部变成「未分组」（号本身不动）。"""
        t = self.db.t
        with self.lock:
            # 先删分组再清号：中途失败最多留下指向已删分组的 id，读的时候当作未分组（_account_columns）
            deleted = self.db.execute(f"DELETE FROM {t('account_groups')} WHERE id = ?", (gid,)) == 1
            self.db.execute(f"UPDATE {t('accounts')} SET group_id = NULL WHERE group_id = ?", (gid,))
            return deleted

    def set_accounts_group(self, aids: list[int], gid: int | None) -> int:
        """把这些号放进分组（None：移出分组）。不存在的号略过。返回实际改到的号数。分组不存在拋 ValueError。"""
        t = self.db.t
        ids = sorted({int(a) for a in aids})
        exists = f"SELECT id FROM {t('account_groups')} WHERE id = ?"
        if not ids:
            if gid is not None and self.db.scalar(exists, (gid,)) is None:
                raise ValueError("分组不存在")
            return 0
        marks = ",".join("?" * len(ids))
        if gid is None:
            return self.db.execute(f"UPDATE {t('accounts')} SET group_id = NULL WHERE id IN ({marks})", ids)
        # 单条条件语句：分组存在才写（和删分组并发也不会留下悬空的 group_id）
        n = self.db.execute(f"UPDATE {t('accounts')} SET group_id = ? WHERE id IN ({marks})"
                            f" AND EXISTS (SELECT 1 FROM {t('account_groups')} WHERE id = ?)", [gid, *ids, gid])
        if n == 0 and self.db.scalar(exists, (gid,)) is None:
            raise ValueError("分组不存在")
        return n

    # 运营人：被负责人／管理员授权帮忙运营的同事。解绑的号记录保留；使用者被删掉后残留的行不会被列出
    def operator_map(self, aids: list[int] | None = None) -> dict[int, list[int]]:
        t = self.db.t
        where, args = "", []
        if aids is not None:
            ids = sorted({int(a) for a in aids})
            if not ids:
                return {}
            where, args = f" WHERE o.account_id IN ({','.join('?' * len(ids))})", ids
        rows = self.db.all(f"SELECT o.account_id AS aid, o.user_id AS uid FROM {t('account_operators')} o"
                           f" JOIN {t('users')} u ON u.id = o.user_id{where} ORDER BY o.account_id, o.user_id", args)
        out: dict[int, list[int]] = {}
        for r in rows:
            out.setdefault(int(r["aid"]), []).append(int(r["uid"]))
        return out

    def _existing(self, table: str, ids: list[int]) -> list[int]:
        found = self.db.all(f"SELECT id FROM {self.db.t(table)} WHERE id IN ({','.join('?' * len(ids))})", ids)
        return sorted(int(r["id"]) for r in found)

    def add_operators(self, aids: list[int], uids: list[int]) -> int:
        """给这些号加这些运营人（每个号都加每个人）。已经是的、不存在的号或使用者略过。返回新增的条数。"""
        return self.add_operator_pairs([(a, u) for a in aids for u in uids])

    def add_operator_pairs(self, pairs: list[tuple[int, int]]) -> int:
        """按 (号, 使用者) 一对对加运营人：已经是的、不存在的号或使用者略过。返回新增的条数。
        不管几个号、几个人：2 条查存在的 SQL＋一句多行 INSERT IGNORE（SQLite 是 INSERT OR IGNORE）；
        超过 OPERATOR_CHUNK 对才分成几句（批量接口最多 200 个号 × 50 个人，正好一句）。"""
        wanted = sorted({(int(a), int(u)) for a, u in pairs})
        if not wanted:
            return 0
        t = self.db.t
        with self.lock:
            a_ok = set(self._existing("accounts", sorted({a for a, _ in wanted})))
            u_ok = set(self._existing("users", sorted({u for _, u in wanted})))
            rows = [(a, u) for a, u in wanted if a in a_ok and u in u_ok]
            added = 0
            for i in range(0, len(rows), OPERATOR_CHUNK):
                chunk = rows[i:i + OPERATOR_CHUNK]
                added += self.db.execute(
                    f"{self.insert_ignore()} INTO {t('account_operators')} (account_id, user_id) VALUES "
                    + ",".join("(?,?)" for _ in chunk), [v for pair in chunk for v in pair])
            return added

    def remove_operators(self, aids: list[int], uids: list[int]) -> int:
        a_ids, u_ids = sorted({int(a) for a in aids}), sorted({int(u) for u in uids})
        if not a_ids or not u_ids:
            return 0
        return self.db.execute(
            f"DELETE FROM {self.db.t('account_operators')} WHERE account_id IN ({','.join('?' * len(a_ids))})"
            f" AND user_id IN ({','.join('?' * len(u_ids))})", [*a_ids, *u_ids])

    def clear_operators(self, aid: int) -> int:
        """拿掉这个号的全部运营人（含已被删掉的使用者残留的行）。号换了负责人重新绑定时用。返回删掉的条数。"""
        return self.db.execute(f"DELETE FROM {self.db.t('account_operators')} WHERE account_id = ?", (int(aid),))

    def accessible_ids(self, user_id: int, include_unbound: bool = True) -> list[int]:
        """这个使用者负责的号 ∪ 被设为运营人的号（管理员看全部由调用方处理）。一条 SQL。"""
        t = self.db.t
        extra = "" if include_unbound else " AND status <> 'unbound'"
        rows = self.db.all(f"SELECT id FROM {t('accounts')} WHERE (owner_id = ? OR id IN"
                           f" (SELECT account_id FROM {t('account_operators')} WHERE user_id = ?)){extra} ORDER BY id",
                           (int(user_id), int(user_id)))
        return [int(r["id"]) for r in rows]

    def today_by_account(self, now: int, aids: list[int]) -> dict[int, dict[str, int]]:
        """今天（本地时间零点起）每个号的 {"new": 新评论数（按评论时间）, "replied": 已回复数（按发出时间）}。
        一条 SQL；清单里的号都有，没有数据的是 0。"""
        ids = sorted({int(a) for a in aids})
        if not ids:
            return {}
        start = day_start(now)
        rows = self.db.all(
            f"SELECT account_id, SUM(CASE WHEN created_at >= ? AND {NOT_SELF} THEN 1 ELSE 0 END) AS n,"
            " SUM(CASE WHEN status = 'sent' AND sent_at >= ? THEN 1 ELSE 0 END) AS r"
            f" FROM {self.db.t('comments')} WHERE account_id IN ({','.join('?' * len(ids))}) GROUP BY account_id",
            [start, start, *ids])
        out = {a: {"new": 0, "replied": 0} for a in ids}
        for r in rows:
            out[int(r["account_id"])] = {"new": _num(r["n"]), "replied": _num(r["r"])}
        return out

    def override_flags(self, aids: list[int]) -> dict[int, bool]:
        """这个号有没有自己的设置（account:<id> 作用域下有任何一项，含覆盖、人设、暂停）。一条 SQL。"""
        ids = sorted({int(a) for a in aids})
        if not ids:
            return {}
        scopes = [f"account:{a}" for a in ids]
        rows = self.db.all(f"SELECT DISTINCT scope FROM {self.db.t('settings')}"
                           f" WHERE scope IN ({','.join('?' * len(scopes))})", scopes)
        have = {r["scope"] for r in rows}
        return {a: f"account:{a}" in have for a in ids}

    def account_overrides(self, aids: list[int]) -> dict[int, dict[str, Any]]:
        """这些号自己的设置覆盖：account:<id> 作用域里 name='overrides' 的值（解析后的 dict；没有、解析不了、
        不是 dict 的给 {}）。暂停（paused）和其他标记不在里面。清单里的号都有；一条 SQL；空清单不查。"""
        ids = sorted({int(a) for a in aids})
        if not ids:
            return {}
        scopes = {f"account:{a}": a for a in ids}
        rows = self.db.all(f"SELECT scope, value FROM {self.db.t('settings')} WHERE name = 'overrides'"
                           f" AND scope IN ({','.join('?' * len(scopes))})", list(scopes))
        out: dict[int, dict[str, Any]] = {a: {} for a in ids}
        for r in rows:
            try:
                value = json.loads(r["value"])
            except (TypeError, ValueError):
                continue
            if isinstance(value, dict) and r["scope"] in scopes:
                out[scopes[r["scope"]]] = value
        return out

    # --- 登入會話---
    def save_session(self, aid: int, state: dict[str, Any], cipher: Any, now: int) -> None:
        blob = cipher.encrypt(json.dumps(state, ensure_ascii=False).encode("utf-8"))
        if self.db.execute(f"UPDATE {self.db.t('accounts')} SET session_blob = ?, session_saved_at = ? WHERE id = ?",
                           (blob, int(now), aid)) != 1:
            raise ValueError(f"账号不存在：{aid}")

    def update_session(self, aid: int, state: dict[str, Any], cipher: Any) -> bool:
        """平台刷新过的登录凭证存回去（引擎在访问成功之后存）：只换凭证，不动 session_saved_at（那是「上次扫码」）。
        只改还在用的号（active）：要重新扫码、解绑了的号不会因为引擎晚一步存又有了凭证。返回有没有存进去。"""
        blob = cipher.encrypt(json.dumps(state, ensure_ascii=False).encode("utf-8"))
        return self.db.execute(f"UPDATE {self.db.t('accounts')} SET session_blob = ? WHERE id = ? AND status = 'active'",
                               (blob, aid)) == 1

    def load_session(self, aid: int, cipher: Any) -> dict[str, Any] | None:
        """沒有或解不開（金鑰遺失、換機器、資料損壞）都回 None，並把帳號設成需要重新登入。"""
        from .crypto import CipherError
        blob = self.db.scalar(f"SELECT session_blob FROM {self.db.t('accounts')} WHERE id = ?", (aid,))
        state = None
        if blob:
            try:
                state = json.loads(cipher.decrypt(blob).decode("utf-8"))
            except (CipherError, ValueError):       # UnicodeDecodeError 與 JSONDecodeError 都是 ValueError
                state = None
        if not isinstance(state, dict):
            self.set_account_status(aid, "login_required")
            self.db.execute(f"UPDATE {self.db.t('accounts')} SET invalid_reason = ? WHERE id = ?",
                            ("保存的登录信息无法读取，请重新扫码", aid))
            return None
        return state

    # --- 帳號租約---
    # 同一个账号同一时间只有一个程序的引擎能同步和发送。租约是账号列上的 worker_id + lease_until。
    def acquire_lease(self, aid: int, worker_id: str, now: int, ttl: int) -> bool:
        """拿到或续上租约（到 now + ttl）。单一一句条件 UPDATE：租约本来就是自己的，或已经过期，才改得成；
        两个程序同时抢，数据库只让一个改成（MySQL 连线带 FOUND_ROWS，续租时值没变也算一行）。
        解绑的号谁都拿不到：别的程序还开着它的引擎时，下一次续租就失败、停下来。"""
        return self.db.execute(
            f"UPDATE {self.db.t('accounts')} SET worker_id = ?, lease_until = ?"
            " WHERE id = ? AND status <> 'unbound' AND (worker_id = ? OR lease_until < ?)",
            (worker_id, int(now) + int(ttl), aid, worker_id, int(now))) == 1

    def release_lease(self, aid: int, worker_id: str) -> None:
        """放掉自己的租约（不是自己的不动），别的程序不用等过期就能接手。"""
        self.db.execute(f"UPDATE {self.db.t('accounts')} SET worker_id = NULL, lease_until = 0"
                        " WHERE id = ? AND worker_id = ?", (aid, worker_id))

    def clear_session(self, aid: int) -> None:
        """删掉保存的登录会话（解绑时用）。账号和历史资料都留着。"""
        self.db.execute(f"UPDATE {self.db.t('accounts')} SET session_blob = NULL, session_saved_at = NULL"
                        " WHERE id = ?", (aid,))

    def mark_login_required(self, aid: int) -> bool:
        """引擎发现登录失效：只把 active 的号改成 login_required（解绑的号不会因此又出现）。"""
        return self.db.execute(f"UPDATE {self.db.t('accounts')} SET status = 'login_required'"
                               " WHERE id = ? AND status = 'active'", (aid,)) == 1

    def reset_account_settings(self, aid: int) -> None:
        """号换了擁有者：清掉前一个擁有者留下的这个号专属的东西——account:<id> 作用域的所有设置
        （覆盖、人设、暂停）、这个号专属的关键词规则与快捷回复。评论、作品、范例都留着。"""
        t = self.db.t
        self.db.execute(f"DELETE FROM {t('settings')} WHERE scope = ?", (f"account:{int(aid)}",))
        self.db.execute(f"DELETE FROM {t('rules')} WHERE account_id = ?", (aid,))
        self.db.execute(f"DELETE FROM {t('quick_replies')} WHERE account_id = ?", (aid,))

    def delete_setting(self, scope: str, name: str) -> None:
        """删掉一项设置（绑定没做完的标记用完后擦掉）。"""
        self.db.execute(f"DELETE FROM {self.db.t('settings')} WHERE scope = ? AND name = ?", (scope, name))

    # ---- 设置（值存 JSON）----

    def get_setting(self, scope: str, name: str, default: Any = None) -> Any:
        raw = self.db.scalar(f"SELECT value FROM {self.db.t('settings')} WHERE scope = ? AND name = ?",
                             (scope, name))
        return json.loads(raw) if raw is not None else default

    def set_setting(self, scope: str, name: str, value: Any) -> None:
        _check_scope(scope)
        self.upsert("settings", ("scope", "name"),
                    {"scope": scope, "name": name, "value": json.dumps(value, ensure_ascii=False)})

    # ---- 合并后的设置 ----

    @staticmethod
    def _base_persona(file_cfg: dict[str, Any], platform: str) -> str:
        """没有人另外设人设时用的：视频号用 config.toml 的 [reply] persona（没写就是内置默认），
        其他平台用 DEFAULT_PERSONAS（config.toml 的人设是给视频号写的）。"""
        if platform == "channels":
            persona = _dict(_dict(file_cfg).get("reply")).get("persona")
            if isinstance(persona, str) and persona.strip():
                return persona
        return _config.DEFAULT_PERSONAS[platform]

    def _user_layers(self, file_cfg: dict[str, Any], user_id: int | None, platform: str) -> list[dict[str, Any]]:
        """使用者层：user:<uid> 的覆盖（其中的 reply.persona 不算：人设只在平台作用域）
        → user:<uid>:platform:<p> 的覆盖 → 人设（这个平台的 persona；没设用 _base_persona）。"""
        persona = None
        layers: list[dict[str, Any]] = []
        if user_id is not None:
            user = _dict(self.get_setting(f"user:{int(user_id)}", "overrides"))     # 每次都是新解析的，可以改
            if isinstance(user.get("reply"), dict):
                user["reply"].pop("persona", None)
            layers.append(user)
            if platform in _config.PLATFORM_DEFAULTS:     # 平台级默认（回复方式、小红书的发送节奏）：盖过 config.toml 和使用者的通用默认
                layers.append(copy.deepcopy(_config.PLATFORM_DEFAULTS[platform]))
            scope = f"user:{int(user_id)}:platform:{platform}"
            layers.append(_dict(self.get_setting(scope, "overrides")))
            persona = self.get_setting(scope, "persona")
        if not isinstance(persona, str) or not persona.strip():
            persona = self._base_persona(file_cfg, platform)
        if user_id is None and platform in _config.PLATFORM_DEFAULTS:
            layers.append(copy.deepcopy(_config.PLATFORM_DEFAULTS[platform]))
        layers.append({"reply": {"persona": persona}})
        return layers

    @staticmethod
    def _merged(file_cfg: dict[str, Any], layers: list[dict[str, Any]]) -> dict[str, Any]:
        cfg = _config.effective_config(file_cfg, layers)
        limits = cfg.get("limits", {})
        # 每一层单独看都合法，合起来却可能最长间隔小于最短间隔：按最短间隔算
        if limits.get("max_delay_sec", 0) < limits.get("min_delay_sec", 0):
            limits["max_delay_sec"] = limits["min_delay_sec"]
        return cfg

    def effective_config(self, file_cfg: dict[str, Any], account_id: int) -> dict[str, Any]:
        """这个账号实际用的设置：DEFAULTS < config.toml < user:<擁有者> < user:<擁有者>:platform:<p>
        < account:<id>。不改动 file_cfg。没有擁有者的号跳过两个使用者层。
        人设（低→高）：视频号是 config.toml 的人设（没写用内置默认）、其他平台是平台默认
        → user:<擁有者>:platform:<p> 的 persona → account:<id> 覆盖里的 reply.persona。"""
        acct = self.get_account(account_id)
        if acct is None:
            raise StorageError(f"账号不存在：{account_id}")
        layers = self._user_layers(file_cfg, acct["owner_id"], acct["platform"])
        own = _dict(self.get_setting(f"account:{int(acct['id'])}", "overrides"))
        layers.append(own)
        cfg = self._merged(file_cfg, layers)
        if acct["platform"] == "douyin":
            # 抖音「也回楼中楼」今晚只给白名单里的号：只认账号自己这一层恰好是 True，使用者层、平台层、config.toml 都不算
            from .platforms.caps import sub_comment_rows_allowed
            on = _dict(own.get("sync")).get("reply_sub_comments") is True
            cfg.setdefault("sync", {})["reply_sub_comments"] = on and sub_comment_rows_allowed(
                file_cfg, "douyin", int(acct["id"]))
        return cfg

    def user_config(self, file_cfg: dict[str, Any], user_id: int, platform: str = DEFAULT_PLATFORM) -> dict[str, Any]:
        """这个使用者在这个平台的默认设置（同 effective_config，没有账号层）。网页「我的默认设置」用。"""
        if platform not in PLATFORMS:
            raise ValueError(f"未知的平台：{platform}")
        return self._merged(file_cfg, self._user_layers(file_cfg, user_id, platform))

    # ---- 平台使用者 ----
    # 用户名一律存小写（唯一键因此不分大小写）；password_hash 是 auth.hash_password 结果的 JSON。

    @staticmethod
    def _username(username: str) -> str:
        name = (username or "").strip().lower() if isinstance(username, str) else ""
        if not name or len(name) > 64:
            raise ValueError("用户名不对")
        return name

    def create_user(self, username: str, password_hash: str, display_name: str, role: str, now: int) -> int:
        """新增使用者，返回 id。用户名（不分大小写）已存在时拋 StorageError("用户名已存在")。"""
        name = self._username(username)
        if role not in USER_ROLES:
            raise ValueError(f"未知的角色：{role}")
        stored = password_hash if isinstance(password_hash, str) else json.dumps(password_hash)
        if len(stored) > 255:
            raise ValueError("密码哈希太长")
        now = int(now)
        try:
            return int(self.db.insert(
                f"INSERT INTO {self.db.t('users')} (username, display_name, password_hash, role, status, created_at,"
                " password_changed_at) VALUES (?,?,?,?,?,?,?)",
                (name, (display_name or "")[:64], stored, role, "active", now, now)))
        except DatabaseError:
            if self.db.scalar(f"SELECT id FROM {self.db.t('users')} WHERE username = ?", (name,)) is not None:
                raise StorageError("用户名已存在") from None
            raise

    def get_user(self, uid: int) -> dict[str, Any] | None:
        """含 password_hash：只给 UserService 核对密码用，不要直接回给界面。"""
        return self.db.one(f"SELECT {USER_COLUMNS}, password_hash FROM {self.db.t('users')} WHERE id = ?", (uid,))

    def find_user(self, username: str) -> dict[str, Any] | None:
        """按用户名找（不分大小写）。含 password_hash，同 get_user。"""
        name = (username or "").strip().lower() if isinstance(username, str) else ""
        if not name:
            return None
        return self.db.one(f"SELECT {USER_COLUMNS}, password_hash FROM {self.db.t('users')} WHERE username = ?",
                           (name,))

    def list_users(self) -> list[dict[str, Any]]:
        """所有使用者（不含 password_hash），accounts＝名下绑定中（不是 unbound）的账号数。"""
        t = self.db.t
        cols = ", ".join(f"u.{c.strip()}" for c in USER_COLUMNS.split(","))
        rows = self.db.all(
            f"SELECT {cols}, (SELECT COUNT(*) FROM {t('accounts')} a WHERE a.owner_id = u.id"
            f" AND a.status <> 'unbound') AS accounts FROM {t('users')} u ORDER BY u.id")
        for r in rows:
            r["accounts"] = _num(r["accounts"])
        return rows

    def update_user(self, uid: int, **fields: Any) -> bool:
        """只改 USER_FIELDS 里的栏位。返回使用者是否存在。"""
        unknown = set(fields) - set(USER_FIELDS)
        if unknown:
            raise ValueError(f"不能修改的栏位：{', '.join(sorted(unknown))}")
        if "role" in fields and fields["role"] not in USER_ROLES:
            raise ValueError(f"未知的角色：{fields['role']}")
        if "status" in fields and fields["status"] not in USER_STATUSES:
            raise ValueError(f"未知的状态：{fields['status']}")
        if not fields:
            return self.db.scalar(f"SELECT id FROM {self.db.t('users')} WHERE id = ?", (uid,)) is not None
        cols = [c for c in USER_FIELDS if c in fields]          # 栏位名来自白名单，不来自调用方
        sql = f"UPDATE {self.db.t('users')} SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?"
        return self.db.execute(sql, [*(fields[c] for c in cols), uid]) == 1

    def count_users(self, role: str | None = None, status: str | None = None) -> int:
        where, args = "", []
        if role is not None:
            where += " AND role = ?"
            args.append(role)
        if status is not None:
            where += " AND status = ?"
            args.append(status)
        return _num(self.db.scalar(f"SELECT COUNT(*) FROM {self.db.t('users')} WHERE 1=1" + where, args))

    def delete_user(self, uid: int) -> bool:
        """删掉一个使用者。调用方先把他名下的号解绑；这里把号的擁有者清成 NULL（号和历史评论留着），
        删掉他的登录会话、运营人身份、个人设置（user:<id> 和 user:<id>:platform:*）、他共用给自己各个号的规则与话术，
        最后删使用者本身（中途失败可以重来）。用过的邀请码记录留着，列表里显示「已删除的用户」。返回使用者是否存在。"""
        t, uid = self.db.t, int(uid)
        self.db.execute(f"UPDATE {t('accounts')} SET owner_id = NULL WHERE owner_id = ?", (uid,))
        self.db.execute(f"DELETE FROM {t('account_operators')} WHERE user_id = ?", (uid,))
        self.db.execute(f"DELETE FROM {t('user_sessions')} WHERE user_id = ?", (uid,))
        self.db.execute(f"DELETE FROM {t('settings')} WHERE scope = ? OR scope LIKE ?", (f"user:{uid}", f"user:{uid}:%"))
        self.db.execute(f"DELETE FROM {t('rules')} WHERE owner_id = ? AND account_id IS NULL", (uid,))
        self.db.execute(f"DELETE FROM {t('quick_replies')} WHERE owner_id = ? AND account_id IS NULL", (uid,))
        return self.db.execute(f"DELETE FROM {t('users')} WHERE id = ?", (uid,)) == 1

    # ---- 邀请码 ----

    def create_invite(self, code: str, note: str, created_by: int, now: int, expires_at: int | None,
                      max_uses: int | None = 1) -> None:
        """expires_at=None：永不过期；max_uses=None：不限次数。码已存在时拋 StorageError("邀请码已存在")。"""
        try:
            self.db.execute(
                f"INSERT INTO {self.db.t('invites')} (code, note, created_by, created_at, expires_at, revoked,"
                " max_uses, use_count) VALUES (?,?,?,?,?,?,?,?)",
                (code, (note or "")[:191], int(created_by), int(now),
                 None if expires_at is None else int(expires_at), 0, None if max_uses is None else int(max_uses), 0))
        except DatabaseError:
            if self.get_invite(code) is not None:
                raise StorageError("邀请码已存在") from None
            raise

    def _invite_users(self, code: str | None = None) -> dict[str, list[str]]:
        """码 → 用过它的用户名（按使用先后）。code=None：所有码一次查完。使用者已被删掉的记成「已删除的用户」，
        照样算一次（不然这个码会被当成「用了却没记到是谁」）。"""
        where, args = (" WHERE iu.code = ?", [code]) if code is not None else ("", [])
        out: dict[str, list[str]] = {}
        t = self.db.t
        for r in self.db.all(f"SELECT iu.code, u.username FROM {t('invite_uses')} iu"
                             f" LEFT JOIN {t('users')} u ON u.id = iu.user_id"
                             + where + " ORDER BY iu.used_at, iu.user_id", args):
            out.setdefault(r["code"], []).append(r["username"] or DELETED_USER)
        return out

    def get_invite(self, code: str) -> dict[str, Any] | None:
        row = self.db.one(f"SELECT {INVITE_COLUMNS} FROM {self.db.t('invites')} WHERE code = ?", (code,))
        if row is not None:
            row["used_by_names"] = self._invite_users(code).get(code, [])
        return row

    def list_invites(self) -> list[dict[str, Any]]:
        """最新的在前；used_by_names 是用过这个码的使用者的用户名（按使用先后）。"""
        rows = self.db.all(f"SELECT {INVITE_COLUMNS} FROM {self.db.t('invites')} ORDER BY created_at DESC, code")
        names = self._invite_users()
        for r in rows:
            r["used_by_names"] = names.get(r["code"], [])
        return rows

    def invite_usable(self, code: str, now: int) -> bool:
        """只查不用：和 claim_invite 是同一组条件。"""
        return self.db.one(f"SELECT 1 AS ok FROM {self.db.t('invites')} WHERE code = ? AND {INVITE_USABLE}",
                           (code, int(now))) is not None

    def revoke_invite(self, code: str) -> bool:
        """作废还能用的码，包括注册中途挂掉、已计次却没记到是谁用的码。返回是否作废了（用满的、不存在的返回 False）。"""
        t = self.db.t
        return self.db.execute(
            f"UPDATE {t('invites')} SET revoked = 1 WHERE code = ? AND (max_uses IS NULL OR use_count < max_uses"
            f" OR use_count > (SELECT COUNT(*) FROM {t('invite_uses')} WHERE code = ?))", (code, code)) == 1

    def claim_invite(self, code: str, now: int) -> bool:
        """用掉一次：单一条件 UPDATE（use_count + 1，条件见 INVITE_USABLE），符合的正好一行才算成功。
        很多人同时用同一个码，数据库保证成功的次数不会超过 max_uses。"""
        return self.db.execute(f"UPDATE {self.db.t('invites')} SET use_count = use_count + 1"
                               f" WHERE code = ? AND {INVITE_USABLE}", (code, int(now))) == 1

    def release_invite(self, code: str) -> bool:
        """把一次使用还回去（注册失败时用）：use_count - 1。"""
        return self.db.execute(f"UPDATE {self.db.t('invites')} SET use_count = use_count - 1"
                               " WHERE code = ? AND use_count > 0", (code,)) == 1

    def record_invite_use(self, code: str, user_id: int, now: int) -> None:
        """记下谁用了这个码（注册成功、使用者建好之后）。"""
        self.db.execute(f"INSERT INTO {self.db.t('invite_uses')} (code, user_id, used_at) VALUES (?,?,?)",
                        (code, int(user_id), int(now)))

    # ---- 登录会话（只存 token 的 SHA-256）----

    def add_session(self, token_hash: str, user_id: int, now: int, expires_at: int) -> None:
        self.db.execute(
            f"INSERT INTO {self.db.t('user_sessions')} (token_hash, user_id, created_at, expires_at, last_seen)"
            " VALUES (?,?,?,?,?)",
            (token_hash, int(user_id), int(now), int(expires_at), int(now)))

    def get_session(self, token_hash: str) -> dict[str, Any] | None:
        return self.db.one(f"SELECT {SESSION_COLUMNS} FROM {self.db.t('user_sessions')} WHERE token_hash = ?",
                           (token_hash,))

    def touch_session(self, token_hash: str, now: int, expires_at: int) -> None:
        self.db.execute(f"UPDATE {self.db.t('user_sessions')} SET last_seen = ?, expires_at = ? WHERE token_hash = ?",
                        (int(now), int(expires_at), token_hash))

    def delete_session(self, token_hash: str) -> None:
        self.db.execute(f"DELETE FROM {self.db.t('user_sessions')} WHERE token_hash = ?", (token_hash,))

    def delete_user_sessions(self, user_id: int, except_hash: str | None = None) -> int:
        """删掉这个人的会话（except_hash 那一个留着）。返回删了几个。"""
        sql, args = f"DELETE FROM {self.db.t('user_sessions')} WHERE user_id = ?", [int(user_id)]
        if except_hash is not None:
            sql += " AND token_hash <> ?"
            args.append(except_hash)
        return self.db.execute(sql, args)

    def purge_sessions(self, now: int) -> int:
        """删掉已经过期的会话。返回删了几个。"""
        return self.db.execute(f"DELETE FROM {self.db.t('user_sessions')} WHERE expires_at <= ?", (int(now),))

    # ---- 评论：跨账号查询 ----

    def _filter(self, tab: str, q: str, post: str, account_id: AccountScope) -> tuple[str, list[Any]]:
        if tab not in TABS:
            raise ValueError(f"未知的筛选：{tab}")
        where, args = _scope(account_id)
        cond = TABS[tab]
        if account_id is None and tab in SENT_HEAVY_TABS:
            cond = cond.replace("c.status", self._unindexed("c.status"))
        where = " WHERE " + cond + where
        q = (q or "").strip()
        if q:
            like = _like(q)
            # LOWER：SQLite 的 LIKE 本来就不分英文大小写；MySQL 的列是 utf8mb4_bin，要自己转小写才一样
            where += " AND (LOWER(c.content) LIKE LOWER(?) ESCAPE '!' OR LOWER(c.nickname) LIKE LOWER(?) ESCAPE '!')"
            args += [like, like]
        if post:
            where += " AND c.export_id = ?"
            args.append(post)
        return where, args

    def list_comments(self, tab: str = "all", q: str = "", limit: int = 300, post: str = "",
                      account_id: AccountScope = None, offset: int = 0) -> list[dict[str, Any]]:
        """列表（不含 raw_json，见 LIST_COLUMNS）。offset：跳过前面这么多条（分页）。

        不限账号、条件又用不上索引时（全部、线索、待处理、追问），SQLite 没有统计信息，会挑一个 account_id 开头的
        索引按索引顺序读、再一行行回表，比顺着表读一遍还慢：这时加 NOT INDEXED 让它直接读表。MySQL 自己会挑对。"""
        where, args = self._filter(tab, q, post, account_id)
        hint = " NOT INDEXED" if (self.db.dialect == "sqlite" and account_id is None
                                  and tab not in INDEXED_TABS) else ""
        orders = MYSQL_TAB_ORDER if self.db.dialect == "mysql" else TAB_ORDER
        sql = joined(self.db, LIST_COLUMNS, hint) + where + " ORDER BY " + orders.get(tab, DEFAULT_ORDER) + \
            " LIMIT ? OFFSET ?"
        return self.db.all(sql, [*args, int(limit), max(0, int(offset))])

    def count_comments(self, tab: str = "all", q: str = "", post: str = "", account_id: AccountScope = None) -> int:
        where, args = self._filter(tab, q, post, account_id)
        return _num(self.db.scalar(f"SELECT COUNT(*) FROM {self.db.t('comments')} c" + where, args))

    def counts(self, account_id: AccountScope = None) -> dict[str, int]:
        where, args = _scope(account_id, "account_id")
        rows = self.db.all(f"SELECT status, COUNT(*) AS n FROM {self.db.t('comments')} WHERE 1=1" + where +
                           " GROUP BY status", args)
        return {r["status"]: _num(r["n"]) for r in rows}

    @staticmethod
    def _summary_args(now: int) -> list[int]:
        """SUMMARY_SUMS 里 ? 的值（顺序照 SQL）。"""
        week = now - 7 * 86400
        return [week, week, day_start(now), now - 86400, now - 86400, now - 3600]

    @staticmethod
    def _summary_of(counts: dict[str, int], sums: dict[str, Any] | None) -> dict[str, Any]:
        """按状态的计数 + SUMMARY_SUMS 那一行 → 界面用的汇总。sums 是 None：一条评论都没有。"""
        status = {s: 0 for s in STATUSES}
        status.update(counts)
        n = {k: _num(v) for k, v in (sums or {}).items() if k in SUMMARY_KEYS}
        followup = n.get("followup", 0)
        handled_week = n.get("handled_week", 0)
        return {
            "status": status,
            "followup": followup,
            "todo": sum(status[s] for s in OPEN_STATUSES) + followup,
            "leads": n.get("leads", 0),
            "leads_open": n.get("leads_open", 0),
            "leads_today": n.get("leads_today", 0),
            "sent_24h": n.get("sent_24h", 0),
            "auto_24h": n.get("auto_24h", 0),
            "sent_hour": n.get("sent_hour", 0),
            "coverage": round(n.get("auto_week", 0) / handled_week, 2) if handled_week else None,
        }

    def summary(self, now: int, account_id: AccountScope = None) -> dict[str, Any]:
        """一个号、几个号合起来或全部（None）的汇总。2 条 SQL。每个号分开的用 summaries。"""
        where, args = _scope(account_id, "account_id")
        row = self.db.one(f"SELECT {SUMMARY_SUMS} FROM {self.db.t('comments')} WHERE 1=1" + where,
                          [*self._summary_args(now), *args])
        return self._summary_of(self.counts(account_id), row)

    def summaries(self, now: int, aids: list[int]) -> dict[int, dict[str, Any]]:
        """每个号各自的汇总：{账号 id: 和 summary(now, account_id=那个号) 完全一样的内容}。
        清单里的号都有（没有评论的是全 0）；空清单返回 {}。不管几个号都是 2 条 SQL（按号分组），
        汇总用到的栏位都在覆盖索引 idx_comments_summary 里，不用回表读整行。"""
        ids = sorted({int(a) for a in aids})
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        comments = self.db.t("comments")
        counts: dict[int, dict[str, int]] = {a: {} for a in ids}
        for r in self.db.all(f"SELECT account_id, status, COUNT(*) AS n FROM {comments}"
                             f" WHERE account_id IN ({marks}) GROUP BY account_id, status", ids):
            counts[int(r["account_id"])][r["status"]] = _num(r["n"])
        rows = self.db.all(f"SELECT account_id, {SUMMARY_SUMS} FROM {comments}"
                           f" WHERE account_id IN ({marks}) GROUP BY account_id", [*self._summary_args(now), *ids])
        sums = {int(r["account_id"]): r for r in rows}
        return {a: self._summary_of(counts[a], sums.get(a)) for a in ids}

    def queue_many(self, aids: list[int], limit: int = 60) -> list[dict[str, Any]]:
        """这些号等待发送和正在发送的回复合在一起（时间轴用），一条 SQL。正在发送的排最前，再按发送时间、账号；
        和逐个号取 Store.queue 再合并的结果一样。每笔另有 account_id。"""
        ids = sorted({int(a) for a in aids})
        if not ids:
            return []
        rows = self.db.all(
            f"SELECT account_id, comment_id, nickname, send_after, status, content, draft, video_title"
            f" FROM {self.db.t('comments')} WHERE account_id IN ({','.join('?' * len(ids))})"
            " AND status IN ('approved','sending')"
            " ORDER BY status='sending' DESC, COALESCE(send_after, 0), account_id, seen_at, comment_id LIMIT ?",
            [*ids, int(limit)])
        return [{"id": r["comment_id"], "nickname": r["nickname"], "send_after": r["send_after"],
                 "sending": r["status"] == "sending", "content": r["content"], "draft": r["draft"],
                 "post": r["video_title"], "account_id": int(r["account_id"])} for r in rows]

    def stats(self, now: int, days: int = 14, account_id: AccountScope = None,
              tz_offset: int | None = None) -> dict[str, Any]:
        """总览页用的趋势数据：最近 days 天每天的新评论与回复、评论的时段分布、回复用时、最活跃的粉丝。

        「新评论」按粉丝评论的时间算，不含自己发的；「回复」按发出的时间算。
        按本地时间切日和小时：tz_offset 是本地比 UTC 快的秒数，不给就用本机在 now 那一刻的（线上是北京时间
        +8 小时，没有夏令时）。都在库里分组计数（日、小时用整数算术，两种数据库写法一样），读回来的是
        分组后的计数（按评论的日和小时、回复的日和自动与否分组，14 天通常几百行），不是每一条评论：
        ①② 一句读完按评论时间（每天/每小时的新评论、线索、需人工，近 7 天来的评论的处理结果）和按发出时间
        （每天自动/人工回复数，回复用时的条数）的计数；③ 回复用时的中位数（排序后取中间）；④ 最活跃的粉丝。
        口径和以前把每一行读回来逐条算的完全一样。
        """
        days = max(1, min(int(days), 90))
        off = local_offset(now) if tz_offset is None else int(tz_offset)
        start = now - (now + off) % 86400 - (days - 1) * 86400      # 本地时间 days-1 天前的零点
        end = start + days * 86400
        week = now - 7 * 86400
        series = [{"date": time.strftime("%m-%d", time.gmtime(start + i * 86400 + 43200 + off)),
                   "new": 0, "auto": 0, "manual": 0, "flagged": 0, "leads": 0} for i in range(days)]
        hours = [0] * 24
        outcome = {"auto": 0, "manual": 0, "need": 0, "skipped": 0, "waiting": 0}
        comments = self.db.t("comments")
        div = "DIV" if self.db.dialect == "mysql" else "/"          # 两边都是整数除法（被除数不会是负的）
        where, args = _scope(account_id, "account_id")
        lo = min(start, week)
        # 限定了账号时让 SQLite 走 (account_id, sent_at)，别挑 (status, sent_at) 去回表（见 _unindexed）
        status = "status" if account_id is None else self._unindexed("status")
        inside = "created_at >= ? AND created_at < ?"
        sent_in = "status = 'sent' AND sent_at >= ? AND sent_at < ?"
        # 回复用时只算近 7 天发出、发出时间不早于评论时间、而且评论或回复在窗口里的（以前的口径）。
        # 发出时间不早于评论时间，所以「评论或回复在窗口里」就是「回复在窗口起点之后」：下限取 7 天前和窗口起点较晚的
        wait = f"{status} = 'sent' AND created_at <> 0 AND sent_at >= created_at AND sent_at >= ?"
        since = max(week, start)

        # ①② 一次读完：评论在窗口里（每天/每小时的新评论、线索、需人工）、近 7 天来的评论（处理结果）、
        # 回复在窗口里（每天自动/人工回复）、近 7 天的回复（用时的条数）。不在窗口里的日、小时记成 -1
        rows = self.db.all(
            f"SELECT CASE WHEN {inside} THEN (created_at - ?) {div} 86400 ELSE -1 END AS d,"
            f" CASE WHEN {inside} THEN ((created_at + ?) % 86400) {div} 3600 ELSE -1 END AS h,"
            f" CASE WHEN {sent_in} THEN (sent_at - ?) {div} 86400 ELSE -1 END AS sd,"
            f" CASE WHEN {sent_in} AND sent_by = 'auto' THEN 1 ELSE 0 END AS sa,"
            " COUNT(*) AS n,"
            " SUM(CASE WHEN `lead` <> '' THEN 1 ELSE 0 END) AS leads,"
            " SUM(CASE WHEN status IN ('flagged','failed') THEN 1 ELSE 0 END) AS flagged,"
            " SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS recent,"
            " SUM(CASE WHEN created_at >= ? AND status = 'sent' AND sent_by = 'auto' THEN 1 ELSE 0 END) AS o_auto,"
            " SUM(CASE WHEN created_at >= ? AND status = 'sent' AND sent_by <> 'auto' THEN 1 ELSE 0 END) AS o_manual,"
            " SUM(CASE WHEN created_at >= ? AND status = 'skipped' THEN 1 ELSE 0 END) AS o_skipped,"
            " SUM(CASE WHEN created_at >= ? AND status IN ('approved','sending') THEN 1 ELSE 0 END) AS o_waiting,"
            f" SUM(CASE WHEN {wait} THEN 1 ELSE 0 END) AS waits"
            f" FROM {comments} WHERE {NOT_SELF} AND (created_at >= ? OR ({status} = 'sent' AND sent_at >= ?)){where}"
            " GROUP BY d, h, sd, sa",
            [start, end, start, start, end, off, start, end, start, start, end,
             week, week, week, week, week, since, lo, start, *args])
        waits = 0
        for r in rows:
            d, h, sd, n = int(r["d"]), int(r["h"]), int(r["sd"]), _num(r["n"])
            if d >= 0:
                series[d]["new"] += n
                series[d]["leads"] += _num(r["leads"])
                series[d]["flagged"] += _num(r["flagged"])
                hours[h] += n
            if sd >= 0:
                series[sd]["auto" if int(r["sa"]) else "manual"] += n
            parts = {k: _num(r["o_" + k]) for k in ("auto", "manual", "skipped", "waiting")}
            for k, v in parts.items():
                outcome[k] += v
            outcome["need"] += _num(r["recent"]) - sum(parts.values())  # 需人工、发送失败、待确认、待拟稿
            waits += _num(r["waits"])
        outcome["total"] = sum(outcome.values())

        # ③ 中位数：排好序取中间一条（偶数条取中间两条的平均，向下取整）
        median = None
        if waits:
            mid = self.db.all(
                f"SELECT sent_at - created_at AS w FROM {comments} WHERE {NOT_SELF} AND {wait}{where}"
                " ORDER BY w LIMIT ? OFFSET ?",
                [since, *args, 1 if waits % 2 else 2, (waits - 1) // 2])
            values = [int(r["w"]) for r in mid]
            median = values[0] if waits % 2 else (values[0] + values[1]) // 2

        # ④ 最活跃的粉丝：窗口里评论最多的 5 个昵称，同样多的按昵称排
        fans = self.db.all(
            f"SELECT nickname, COUNT(*) AS n FROM {comments} WHERE {NOT_SELF} AND {inside} AND nickname <> ''"
            f"{where} GROUP BY nickname ORDER BY n DESC, nickname LIMIT 5", [start, end, *args])
        return {"days": series, "hours": hours, "median_response_sec": median,
                "top_fans": [{"nickname": r["nickname"], "count": _num(r["n"])} for r in fans],
                "outcome": outcome}

    def posts(self, account_id: AccountScope = None) -> list[dict[str, Any]]:
        """作品连同评论计数：先按 (账号, 作品) 一次分组数完（覆盖索引 idx_comments_post_status），再接到作品上。
        没有评论的作品计数是 0。按发布时间新的在前，同时发布的按账号、作品 ID。"""
        where, args = _scope(account_id, "p.account_id")
        inner, inner_args = _scope(account_id, "account_id")
        rows = self.db.all(
            "SELECT p.*, COALESCE(s.seen_comments, 0) AS seen_comments, COALESCE(s.replied, 0) AS replied,"
            " COALESCE(s.open_n, 0) AS `open` FROM " + self.db.t("posts") + " p LEFT JOIN ("
            "SELECT account_id, export_id, COUNT(*) AS seen_comments,"
            " SUM(CASE WHEN status = 'sent' THEN 1 ELSE 0 END) AS replied,"
            " SUM(CASE WHEN status IN ('flagged','failed','drafted','pending','approved','sending') THEN 1 ELSE 0 END)"
            f" AS open_n FROM {self.db.t('comments')} WHERE 1=1{inner} GROUP BY account_id, export_id"
            ") s ON s.account_id = p.account_id AND s.export_id = p.export_id"
            " WHERE 1=1" + where + " ORDER BY p.create_time DESC, p.account_id, p.export_id", [*inner_args, *args])
        for r in rows:
            for key in ("seen_comments", "replied", "open"):
                r[key] = _num(r[key])           # MySQL 的 SUM 是 Decimal
        return rows

    # ---- 事件记录 ----

    def log(self, level: str, message: str, ts: int | None = None, account_id: int | None = None) -> None:
        events = self.db.t("events")
        self.db.insert(f"INSERT INTO {events} (account_id, ts, level, message) VALUES (?,?,?,?)",
                       (account_id, int(ts if ts is not None else time.time()), level, message))
        # 每个账号（和全局）各留最新 MAX_EVENTS 条：先查门槛 id 再删，两种数据库都能跑
        owner, args = ("account_id IS NULL", []) if account_id is None else ("account_id = ?", [account_id])
        edge = self.db.scalar(f"SELECT id FROM {events} WHERE {owner} ORDER BY id DESC LIMIT 1 OFFSET ?",
                              (*args, MAX_EVENTS - 1))
        if edge is not None:
            self.db.execute(f"DELETE FROM {events} WHERE {owner} AND id < ?", (*args, edge))

    def log_many(self, entries: list[tuple[int, str, str]], ts: int | None = None) -> None:
        """一次给好几个号各记一条事件（entries 是 (账号 id, level, message)，每个号一条；批量操作用）。
        不管几个号都是 2 条 SQL：一句多行 INSERT，再一句 DELETE 把这一批之后超过 MAX_EVENTS 条的号各删掉最旧的那条
        （和 log() 一样每个号最多留 MAX_EVENTS 条；这一批每个号只多一条，删一条就回到上限）。"""
        rows = [(int(aid), str(level), str(message)) for aid, level, message in entries]
        if not rows:
            return
        events = self.db.t("events")
        when = int(ts if ts is not None else time.time())
        self.db.execute(f"INSERT INTO {events} (account_id, ts, level, message) VALUES "
                        + ",".join("(?,?,?,?)" for _ in rows),
                        [v for aid, level, message in rows for v in (aid, when, level, message)])
        ids = sorted({aid for aid, _, _ in rows})
        # 外面再包一层：MySQL 不许 DELETE 的子查询直接读同一张表（带 GROUP BY 的衍生表会先算好，不受限制）
        self.db.execute(
            f"DELETE FROM {events} WHERE id IN (SELECT id FROM (SELECT MIN(id) AS id FROM {events}"
            f" WHERE account_id IN ({','.join('?' * len(ids))}) GROUP BY account_id HAVING COUNT(*) > ?) AS over_limit)",
            [*ids, MAX_EVENTS])

    def events(self, limit: int = 100, account_id: AccountScope = None) -> list[dict[str, Any]]:
        """None：全部（含 account_id 为 NULL 的系统事件）；给账号或清单时只有这些账号的，不含系统事件。"""
        where, args = _scope(account_id, "account_id")
        return self.db.all(f"SELECT id, account_id, ts, level, message FROM {self.db.t('events')} WHERE 1=1" +
                           where + " ORDER BY id DESC LIMIT ?", [*args, int(limit)])


def locked(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def wrapper(self: "Store", *args: Any, **kwargs: Any) -> Any:
        with self.lock:
            return fn(self, *args, **kwargs)
    return wrapper



# 同步时从平台读到、写进作品表的资料列（upsert_post 的参数）。这几列都没变就不再写库
POST_INFO: tuple[str, ...] = ("title", "cover_url", "create_time", "comment_count", "read_count",
                              "like_count", "fav_count", "forward_count")

class Store:
    """某一个账号的视图。方法名和单账号时代一样，读写都只碰这个账号的数据。"""

    def __init__(self, path: str | Path = ":memory:", *, storage: Storage | None = None,
                 account_id: int | None = None) -> None:
        if storage is None:
            storage = Storage.sqlite(path)
            try:
                found = storage.find_account(DEFAULT_PLATFORM, DEFAULT_UID)
                account_id = found["id"] if found else \
                    storage.upsert_account(DEFAULT_PLATFORM, DEFAULT_UID, "", "", int(time.time()))[0]
            except BaseException:
                storage.close()
                raise
        elif account_id is None:
            raise ValueError("要指定账号")
        acct = storage.get_account(account_id)
        if acct is None:
            raise StorageError(f"账号不存在：{account_id}")
        self.storage = storage
        self.db = storage.db
        self.account_id = int(acct["id"])
        self.platform: str = acct["platform"]
        self.lock = storage.account_lock(self.account_id)
        self.scope = f"account:{self.account_id}"

    # ---- 评论：写入 ----

    @locked
    def has(self, comment_id: str) -> bool:
        return self.db.one(f"SELECT 1 AS hit FROM {self.db.t('comments')} WHERE account_id=? AND comment_id=?",
                           (self.account_id, comment_id)) is not None

    @locked
    def add(self, *, comment_id: str, export_id: str, video_title: str, nickname: str, content: str,
            created_at: int, status: str, reason: str, raw: dict[str, Any], seen_at: int,
            avatar: str = "", replies: list[dict[str, Any]] | None = None, like_count: int = 0,
            followup: bool = False, lead: list[str] | None = None) -> bool:
        """新增一条评论。这个账号里已存在则不动，返回 False。"""
        values = self._add_values(comment_id=comment_id, export_id=export_id, video_title=video_title,
                                  nickname=nickname, content=content, created_at=created_at, status=status,
                                  reason=reason, raw=raw, seen_at=seen_at, avatar=avatar, replies=replies,
                                  like_count=like_count, followup=followup, lead=lead)
        return self._insert_rows([values]) == 1

    def _add_values(self, *, comment_id: str, export_id: str, video_title: str, nickname: str, content: str,
                    created_at: int, status: str, reason: str, raw: dict[str, Any], seen_at: int,
                    avatar: str = "", replies: list[dict[str, Any]] | None = None, like_count: int = 0,
                    followup: bool = False, lead: list[str] | None = None) -> tuple[Any, ...]:
        """add() 的参数 → 一行的值（顺序照 ADD_COLUMNS）。"""
        assert status in STATUSES, status
        return (self.account_id, comment_id, export_id, video_title, nickname, content, created_at, status, reason,
                "", json.dumps(raw, ensure_ascii=False), seen_at, "", avatar,
                json.dumps(replies or [], ensure_ascii=False), like_count, int(followup), ",".join(lead or []), "",
                seen_at)

    def _insert_rows(self, rows: list[tuple[Any, ...]]) -> int:
        """一句多行 INSERT（已存在的跳过）。返回实际新增的条数。"""
        marks = "(" + ",".join("?" * len(ADD_COLUMNS)) + ")"
        return self.db.execute(
            f"{self.storage.insert_ignore()} INTO {self.db.t('comments')} ({', '.join(ADD_COLUMNS)}) VALUES "
            + ",".join([marks] * len(rows)), [v for row in rows for v in row])

    @locked
    def add_many(self, rows: list[dict[str, Any]]) -> int:
        """批量新增评论（同步时用）：每一笔的键和 add() 的参数一样。每 ADD_BATCH 条一句多行 INSERT，
        这个账号里已存在的跳过。返回实际新增的条数。

        某一句失败就拋 DatabaseError：那一句的评论一条都没写进去（一句 INSERT 是一整个），之前的几句已经写了。
        调用方可以改成逐条 add() 重来（已经写进去的会被跳过）。"""
        values = [self._add_values(**row) for row in rows]
        size = ADD_BATCH
        if self.db.dialect == "sqlite" and sqlite3.sqlite_version_info < (3, 32, 0):
            size = 999 // len(ADD_COLUMNS)          # 旧版 SQLite 一句最多 999 个参数
        return sum(self._insert_rows(values[i:i + size]) for i in range(0, len(values), size))

    def _update(self, comment_id: str, status: str, allowed: tuple[str, ...] | None, *,
                reason: str | None = None, draft: str | None = None, sent_at: int | None = None,
                edited: int | None = None, ai_draft: str | None = None, sent_by: str | None = None,
                send_after: Any = KEEP, rule_id: Any = KEEP) -> bool:
        assert status in STATUSES, status
        sets: list[str] = ["status=?", "updated_at=?"]
        args: list[Any] = [status, int(time.time())]
        for col, val in (("reason", reason), ("draft", draft), ("sent_at", sent_at), ("edited", edited),
                         ("ai_draft", ai_draft), ("sent_by", sent_by)):
            if val is not None:
                sets.append(f"{col}=?")
                args.append(val)
        for col, val in (("send_after", send_after), ("rule_id", rule_id)):
            if val is not KEEP:
                sets.append(f"{col}=?")
                args.append(val)
        sql = f"UPDATE {self.db.t('comments')} SET {', '.join(sets)} WHERE account_id=? AND comment_id=?"
        args += [self.account_id, comment_id]
        if allowed is not None:
            # 条件更新：跨程序防重复发送的唯一保证（MySQL 连线带 FOUND_ROWS，返回的是符合条件的行数）
            sql += f" AND status IN ({','.join('?' * len(allowed))})"
            args.extend(allowed)
        return self.db.execute(sql, args) == 1

    @locked
    def set_status(self, comment_id: str, status: str, **fields: Any) -> bool:
        """无条件改状态。send_after、rule_id 不传就不动，传 None 则清空。"""
        return self._update(comment_id, status, None, **fields)

    @locked
    def transition(self, comment_id: str, allowed: tuple[str, ...], status: str, **fields: Any) -> bool:
        """只有当前状态在 allowed 里才改。返回是否改成功。"""
        return self._update(comment_id, status, allowed, **fields)

    @locked
    def mark_seen_sent(self, comment_id: str, *, sent_at: int, sent_by: str, allow_ignored: bool) -> bool:
        """人在平台上看到了这条回复，标成已回复。绝不发送。一句条件更新，返回是否改成功。

        只改两种行：结果未确认的 failed；allow_ignored 为真时，再加「手动忽略但认领过」（sent_by 不为空）的 skipped。
        原因前缀必须写进这句 UPDATE，不能先读再写：同步可能刚好把它核对成「没发出去」（状态还是 failed，
        原因变了），只看状态会把它错标成已回复。前缀用 SUBSTR 不用 LIKE，省得转义；SQLite 和 MySQL 都按字符算。"""
        cond = "(status='failed' AND SUBSTR(reason, 1, ?)=?)"
        args: list[Any] = [len(UNCONFIRMED_REASON), UNCONFIRMED_REASON]
        if allow_ignored:
            cond += " OR (status='skipped' AND reason=? AND sent_by<>'')"
            args.append(IGNORED_REASON)
        sql = (f"UPDATE {self.db.t('comments')} SET status='sent', sent_at=?, sent_by=?, reason='',"
               f" send_after=NULL, updated_at=? WHERE account_id=? AND comment_id=? AND ({cond})")
        return self.db.execute(
            sql, [sent_at, sent_by, int(time.time()), self.account_id, comment_id, *args]) == 1

    @locked
    def update_snapshot(self, comment_id: str, *, raw: dict[str, Any], replies: list[dict[str, Any]],
                        like_count: int, followup: bool) -> None:
        """刷新一条评论的对话串和点赞数（同步时发现对话串、点赞或追问标记变了才调用；没变的不写）。
        raw_json 跟着这一次一起换成刚拉到的（发回复时要把它带给平台），不另外多一句。

        使用者把追问标成「已处理」之后，对话串没有新回复就不再提醒；粉丝又说了一句才重新提醒。
        """
        self.db.execute(
            f"UPDATE {self.db.t('comments')} SET raw_json=?, replies_json=?, like_count=?,"
            " followup=CASE WHEN ? = 1 AND ? > ack_replies THEN 1 ELSE 0 END WHERE account_id=? AND comment_id=?",
            (json.dumps(raw, ensure_ascii=False), json.dumps(replies, ensure_ascii=False), like_count,
             int(followup), len(replies), self.account_id, comment_id),
        )

    @locked
    def ack_followup(self, comment_id: str) -> bool:
        """把追问标成已处理。"""
        row = self.get(comment_id)
        if row is None:
            return False
        self.db.execute(f"UPDATE {self.db.t('comments')} SET followup=0, ack_replies=?"
                        " WHERE account_id=? AND comment_id=?",
                        (len(json.loads(row["replies_json"] or "[]")), self.account_id, comment_id))
        return True

    @locked
    def set_lead(self, comment_id: str, status: str | None = None, note: str | None = None) -> bool:
        """记下线索的跟进状态和备注。不传的那一项不动。"""
        sets, args = [], []
        if status is not None:
            assert status in LEAD_STATUSES, status
            sets.append("lead_status=?")
            args.append(status)
        if note is not None:
            sets.append("note=?")
            args.append(note)
        if not sets:
            return self.has(comment_id)
        return self.db.execute(f"UPDATE {self.db.t('comments')} SET {', '.join(sets)}"
                               " WHERE account_id=? AND comment_id=?",
                               (*args, self.account_id, comment_id)) == 1

    @locked
    def bump_overdue(self, now: int, new_after: int) -> int:
        """把已经到了发送时间的排程挪到 new_after（恢复自动发送时用）。正好这一秒到期的也算。"""
        return self.db.execute(
            f"UPDATE {self.db.t('comments')} SET send_after=? WHERE account_id=? AND status='approved'"
            " AND (send_after IS NULL OR send_after <= ?)",
            (new_after, self.account_id, now),
        )

    # ---- 评论：读取 ----

    @locked
    def get(self, comment_id: str) -> dict[str, Any] | None:
        return self.db.one(f"SELECT * FROM {self.db.t('comments')} WHERE account_id=? AND comment_id=?",
                           (self.account_id, comment_id))

    @staticmethod
    def _digest(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            try:
                replies = json.loads(r.pop("replies_json") or "[]")
            except (TypeError, ValueError):
                replies = None
            r["replies"] = replies if isinstance(replies, list) else None    # 读不懂：同步时当作变了，重写一次
            r["reply_count"] = len(replies) if isinstance(replies, list) else 0
            out[r["comment_id"]] = r
        return out

    @locked
    def comment_digest(self, export_id: str) -> dict[str, dict[str, Any]]:
        """这个作品下已有评论的摘要（同步时比对用），一条 SQL，不读 raw_json：
        {comment_id: {status, reason, draft, ai_draft, edited, sent_by, like_count, followup, ack_replies,
        replies（存着的对话串，读不懂是 None）, reply_count}}。"""
        return self._digest(self.db.all(
            f"SELECT {DIGEST_COLUMNS} FROM {self.db.t('comments')} WHERE account_id=? AND export_id=?",
            (self.account_id, export_id)))

    @locked
    def comment_digest_by_ids(self, comment_ids: list[str]) -> dict[str, dict[str, Any]]:
        """同 comment_digest，按评论 ID 找（不管在哪个作品下）。同步时用来确认「作品摘要里没有的」是不是真的新评论。"""
        ids = sorted({str(c) for c in comment_ids})
        out: dict[str, dict[str, Any]] = {}
        for i in range(0, len(ids), ADD_BATCH):
            chunk = ids[i:i + ADD_BATCH]
            out.update(self._digest(self.db.all(
                f"SELECT {DIGEST_COLUMNS} FROM {self.db.t('comments')} WHERE account_id=?"
                f" AND comment_id IN ({','.join('?' * len(chunk))})", (self.account_id, *chunk))))
        return out

    @locked
    def get_full(self, comment_id: str) -> dict[str, Any] | None:
        return self.db.one(joined(self.db) + " WHERE c.account_id=? AND c.comment_id=?",
                           (self.account_id, comment_id))

    @locked
    def find(self, id_suffix: str) -> list[dict[str, Any]]:
        """用 comment_id 的结尾几位找评论（命令行用，完整 id 很长）。"""
        return self.db.all(f"SELECT * FROM {self.db.t('comments')} WHERE account_id=? AND comment_id LIKE ?"
                           " ORDER BY seen_at", (self.account_id, "%" + id_suffix))

    @locked
    def by_status(self, *statuses: str) -> list[dict[str, Any]]:
        marks = ",".join("?" * len(statuses))
        return self.db.all(
            f"SELECT * FROM {self.db.t('comments')} WHERE account_id=? AND status IN ({marks})"
            " ORDER BY seen_at, created_at", (self.account_id, *statuses))

    @locked
    def exports_with_reason(self, status: str, reason: str) -> set[str]:
        """这个号里状态是 status、原因正好是 reason 的评论所在的作品（只取 export_id，去重）。
        同步用它找「转人工、还没读过楼中楼」的评论所在的作品，强制重拉一次（service.sync）。"""
        rows = self.db.all(f"SELECT DISTINCT export_id FROM {self.db.t('comments')}"
                           " WHERE account_id=? AND status=? AND reason=?", (self.account_id, status, reason))
        return {r["export_id"] for r in rows}

    @locked
    def ids_with_reason(self, export_id: str, status: str, reason: str) -> list[str]:
        """这个号这个作品下状态是 status、原因正好是 reason 的评论 ID。
        同步强制重拉之后用它找平台这次没返回的那几条，换个说法免得每次都重拉（service.sync）。"""
        rows = self.db.all(f"SELECT comment_id FROM {self.db.t('comments')}"
                           " WHERE account_id=? AND export_id=? AND status=? AND reason=?",
                           (self.account_id, export_id, status, reason))
        return [r["comment_id"] for r in rows]

    @locked
    def revivable_exports(self, max_age_days: int, now: int) -> set[str]:
        """这个号里因为「超过 N 天」被忽略、而且按现在的设置已经不算超过的评论，所在的作品（只取 export_id，去重）。
        max_age_days 为 0（不限）时是所有这类评论；非 0 时在 SQL 里按发表时间筛，仍然超过的行根本不读出来。
        同步用它决定哪些作品要重拉评论：用平台这次给的最新数据重新判断，不用库里存的旧评论。"""
        sql = (f"SELECT DISTINCT export_id FROM {self.db.t('comments')}"
               " WHERE account_id=? AND status='skipped' AND reason LIKE ?")
        args: list[Any] = [self.account_id, "超过 % 天"]
        if max_age_days > 0:
            sql += " AND (created_at <= 0 OR created_at >= ?)"
            args.append(int(now) - int(max_age_days) * 86400)
        return {r["export_id"] for r in self.db.all(sql, tuple(args))}

    @locked
    def revivable_in_post(self, export_id: str, max_age_days: int, now: int) -> list[dict[str, Any]]:
        """同 revivable_exports 的条件，只看这一个作品：[{comment_id, reason}]（不读 raw_json）。"""
        sql = (f"SELECT comment_id, reason FROM {self.db.t('comments')}"
               " WHERE account_id=? AND export_id=? AND status='skipped' AND reason LIKE ?")
        args: list[Any] = [self.account_id, export_id, "超过 % 天"]
        if max_age_days > 0:
            sql += " AND (created_at <= 0 OR created_at >= ?)"
            args.append(int(now) - int(max_age_days) * 86400)
        return self.db.all(sql, tuple(args))

    @locked
    def due(self, now: int) -> list[dict[str, Any]]:
        """已批准、且到了发送时间的回复。没设时间的排最前。"""
        return self.db.all(
            f"SELECT * FROM {self.db.t('comments')} WHERE account_id=? AND status='approved'"
            " AND (send_after IS NULL OR send_after <= ?)"
            " ORDER BY COALESCE(send_after, 0), seen_at, created_at", (self.account_id, now))

    @locked
    def queue(self, limit: int = 60) -> list[dict[str, Any]]:
        """等待发送和正在发送的回复，按发送时间排（时间轴用）。正在发送的排最前。"""
        rows = self.db.all(
            f"SELECT comment_id, nickname, send_after, status, content, draft, video_title FROM {self.db.t('comments')}"
            " WHERE account_id=? AND status IN ('approved','sending')"
            " ORDER BY status='sending' DESC, COALESCE(send_after, 0), seen_at LIMIT ?", (self.account_id, int(limit)))
        return [{"id": r["comment_id"], "nickname": r["nickname"], "send_after": r["send_after"],
                 "sending": r["status"] == "sending", "content": r["content"], "draft": r["draft"],
                 "post": r["video_title"]} for r in rows]

    @locked
    def list_comments(self, tab: str = "all", q: str = "", limit: int = 300, post: str = "",
                      offset: int = 0) -> list[dict[str, Any]]:
        return self.storage.list_comments(tab, q, limit, post, account_id=self.account_id, offset=offset)

    @locked
    def count_comments(self, tab: str = "all", q: str = "", post: str = "") -> int:
        return self.storage.count_comments(tab, q, post, account_id=self.account_id)

    @locked
    def fan_history(self, nickname: str, exclude: str = "", limit: int = 5) -> dict[str, Any]:
        """同一个昵称在这个账号下以前来评论过几次、回过几次、最近说过什么（评论详情旁边显示）。"""
        if not nickname:
            return {"count": 0, "replied": 0, "last_at": None, "recent": []}
        mine = f"account_id=? AND nickname=? AND {NOT_SELF}"
        comments = self.db.t("comments")
        count = _num(self.db.scalar(f"SELECT COUNT(*) FROM {comments} WHERE {mine}", (self.account_id, nickname)))
        replied = _num(self.db.scalar(f"SELECT COUNT(*) FROM {comments} WHERE {mine} AND status='sent'",
                                      (self.account_id, nickname)))
        rows = self.db.all(
            f"SELECT comment_id, content, created_at, status, video_title FROM {comments}"
            f" WHERE {mine} AND comment_id<>? ORDER BY created_at DESC LIMIT ?",
            (self.account_id, nickname, exclude, int(limit)))
        return {"count": count, "replied": replied, "last_at": rows[0]["created_at"] if rows else None,
                "recent": [{"id": r["comment_id"], "content": r["content"], "created_at": r["created_at"],
                            "status": r["status"], "post": r["video_title"]} for r in rows]}

    comment_dict = staticmethod(comment_dict)

    @locked
    def all(self) -> list[dict[str, Any]]:
        return self.db.all(f"SELECT * FROM {self.db.t('comments')} WHERE account_id=? ORDER BY seen_at, created_at",
                           (self.account_id,))

    # ---- 统计 ----

    @locked
    def sent_times(self, since: int) -> list[int]:
        rows = self.db.all(
            f"SELECT sent_at FROM {self.db.t('comments')} WHERE account_id=? AND status='sent' AND sent_at>=?"
            " ORDER BY sent_at", (self.account_id, since))
        return [r["sent_at"] for r in rows]

    @locked
    def counts(self) -> dict[str, int]:
        return self.storage.counts(self.account_id)

    @locked
    def summary(self, now: int) -> dict[str, Any]:
        return self.storage.summary(now, account_id=self.account_id)

    @locked
    def stats(self, now: int, days: int = 14) -> dict[str, Any]:
        return self.storage.stats(now, days, account_id=self.account_id)

    # ---- 作品 ----

    @locked
    def upsert_post(self, export_id: str, *, title: str, cover_url: str, create_time: int, comment_count: int,
                    read_count: int, like_count: int, fav_count: int, forward_count: int, now: int) -> None:
        # checked_count 不在里面：更新作品资料时保留「已经拉到第几条」
        self.storage.upsert("posts", ("account_id", "export_id"), {
            "account_id": self.account_id, "export_id": export_id, "title": title, "cover_url": cover_url,
            "create_time": create_time, "comment_count": comment_count, "read_count": read_count,
            "like_count": like_count, "fav_count": fav_count, "forward_count": forward_count, "updated_at": now,
        })

    @locked
    def get_post(self, export_id: str) -> dict[str, Any] | None:
        return self.db.one(f"SELECT * FROM {self.db.t('posts')} WHERE account_id=? AND export_id=?",
                           (self.account_id, export_id))

    @locked
    def post_map(self) -> dict[str, dict[str, Any]]:
        """这个账号所有作品的 {export_id: {checked_count 和 POST_INFO 那几列}}，一条 SQL（同步、拟稿开头各读一次）。
        同步拿它判断作品资料变没变：没变就不再写库。"""
        rows = self.db.all(f"SELECT export_id, checked_count, {', '.join(POST_INFO)} FROM {self.db.t('posts')}"
                           " WHERE account_id=?", (self.account_id,))
        return {r["export_id"]: r for r in rows}

    @locked
    def set_post_create_time(self, export_id: str, create_time: int) -> None:
        """补作品的发布时间（抖音掉出最新几条的作品）：只改这个号库里已有、发布时间还是 0 的那一行，
        不新增作品，不动别的列。"""
        self.db.execute(f"UPDATE {self.db.t('posts')} SET create_time=? WHERE account_id=? AND export_id=?"
                        " AND create_time=0", (int(create_time), self.account_id, export_id))

    @locked
    def set_post_checked(self, export_id: str, count: int | None) -> None:
        """记下「评论数是 count 的时候已经拉过这个作品的评论」。"""
        self.db.execute(f"UPDATE {self.db.t('posts')} SET checked_count=? WHERE account_id=? AND export_id=?",
                        (count, self.account_id, export_id))

    @locked
    def posts(self) -> list[dict[str, Any]]:
        return self.storage.posts(self.account_id)

    # ---- 关键词规则：本账号的 + 同一个擁有者在同平台共用的 ----

    def current_owner(self) -> int | None:
        """这个号现在的擁有者。每次现查：管理员转移账号后，开着的视图也立刻按新擁有者算。"""
        owner = self.db.scalar(f"SELECT owner_id FROM {self.db.t('accounts')} WHERE id = ?", (self.account_id,))
        return None if owner is None else int(owner)

    def _visible(self) -> tuple[str, list[Any]]:
        """看得到的规则 / 话术：本账号的，或同平台、account_id 为 NULL、擁有者和本账号相同的共用项。
        擁有者为 NULL 时只匹配 NULL（两种数据库都不用 <=>：按值分成 IS NULL / = ? 两种写法）。"""
        owner = self.current_owner()
        same_owner, args = ("owner_id IS NULL", []) if owner is None else ("owner_id = ?", [owner])
        return (f"platform=? AND (account_id=? OR (account_id IS NULL AND {same_owner}))",
                [self.platform, self.account_id, *args])

    @staticmethod
    def _rule(row: dict[str, Any]) -> dict[str, Any]:
        """shared：擁有者在这个平台所有号共用的规则（account_id 是 NULL），界面显示「所有视频号共用」。"""
        return {"id": row["id"], "keywords": json.loads(row["keywords"]), "answers": json.loads(row["answers"]),
                "mode": row["mode"], "enabled": bool(row["enabled"]), "hits": row["hits"],
                "shared": row["account_id"] is None}

    @locked
    def rules(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        where, args = self._visible()
        sql = f"SELECT * FROM {self.db.t('rules')} WHERE {where}" + (" AND enabled=1" if enabled_only else "") + \
            " ORDER BY id"
        return [self._rule(r) for r in self.db.all(sql, args)]

    @locked
    def rule_add(self, keywords: list[str], answers: list[str], mode: str = "ai", now: int | None = None,
                 shared: bool = False) -> int:
        """shared=True：存成「本账号擁有者在这个平台的所有账号」共用的规则。"""
        return int(self.db.insert(
            f"INSERT INTO {self.db.t('rules')} (platform, account_id, owner_id, keywords, answers, mode, enabled,"
            " hits, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (self.platform, None if shared else self.account_id, self.current_owner() if shared else None,
             json.dumps(keywords, ensure_ascii=False), json.dumps(answers, ensure_ascii=False), mode, 1, 0,
             int(now if now is not None else time.time())),
        ) or 0)

    @locked
    def rule_update(self, rule_id: int, *, keywords: list[str] | None = None, answers: list[str] | None = None,
                    mode: str | None = None, enabled: bool | None = None) -> bool:
        sets: list[str] = []
        args: list[Any] = []
        if keywords is not None:
            sets.append("keywords=?")
            args.append(json.dumps(keywords, ensure_ascii=False))
        if answers is not None:
            sets.append("answers=?")
            args.append(json.dumps(answers, ensure_ascii=False))
        if mode is not None:
            sets.append("mode=?")
            args.append(mode)
        if enabled is not None:
            sets.append("enabled=?")
            args.append(int(enabled))
        where, owner = self._visible()
        rules = self.db.t("rules")
        if not sets:
            return self.db.one(f"SELECT 1 AS hit FROM {rules} WHERE id=? AND {where}", (rule_id, *owner)) is not None
        return self.db.execute(f"UPDATE {rules} SET {', '.join(sets)} WHERE id=? AND {where}",
                               (*args, rule_id, *owner)) == 1

    @locked
    def rule_delete(self, rule_id: int) -> bool:
        where, owner = self._visible()
        return self.db.execute(f"DELETE FROM {self.db.t('rules')} WHERE id=? AND {where}", (rule_id, *owner)) == 1

    @locked
    def rule_hit(self, rule_id: int) -> None:
        where, owner = self._visible()
        self.db.execute(f"UPDATE {self.db.t('rules')} SET hits=hits+1 WHERE id=? AND {where}", (rule_id, *owner))

    # ---- 快捷回复：本账号的 + 同一个擁有者在同平台共用的 ----

    @locked
    def quick_replies(self) -> list[dict[str, Any]]:
        """shared：擁有者在这个平台所有号共用的话术（account_id 是 NULL）。"""
        where, args = self._visible()
        rows = self.db.all(f"SELECT id, text, uses, account_id FROM {self.db.t('quick_replies')} WHERE {where}"
                           " ORDER BY id", args)
        return [{"id": r["id"], "text": r["text"], "uses": r["uses"], "shared": r["account_id"] is None} for r in rows]

    @locked
    def quick_add(self, text: str, now: int | None = None, shared: bool = False) -> int:
        """shared=True：存成「本账号擁有者在这个平台的所有账号」共用的话术。"""
        return int(self.db.insert(
            f"INSERT INTO {self.db.t('quick_replies')} (platform, account_id, owner_id, text, uses, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (self.platform, None if shared else self.account_id, self.current_owner() if shared else None, text, 0,
             int(now if now is not None else time.time()))) or 0)

    @locked
    def quick_delete(self, quick_id: int) -> bool:
        where, owner = self._visible()
        return self.db.execute(f"DELETE FROM {self.db.t('quick_replies')} WHERE id=? AND {where}",
                               (quick_id, *owner)) == 1

    # ---- 最近的回复（去 AI 味：新回复的开头不和它们撞）----

    @locked
    def recent_drafts(self, limit: int = 10) -> list[str]:
        """这个号最近写好的回复正文（已发、正在发、排队、待确认），新的在前。"""
        rows = self.db.all(
            f"SELECT draft FROM {self.db.t('comments')} WHERE account_id=? AND draft <> ''"
            " AND status IN ('sent', 'sending', 'approved', 'drafted') ORDER BY updated_at DESC LIMIT ?",
            (self.account_id, max(0, int(limit))))
        return [str(r["draft"]) for r in rows]

    # ---- 学到的范例（只从这个账号学）----

    @locked
    def examples(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.db.all(
            f"SELECT id, comment, reply, created_at FROM {self.db.t('examples')} WHERE account_id=?"
            " ORDER BY created_at DESC, id DESC LIMIT ?", (self.account_id, max(0, int(limit))))

    @locked
    def example_add(self, comment: str, reply: str, comment_id: str | None = None,
                    now: int | None = None) -> None:
        """记下一条「运营者自己写或改过的回复」。同一条评论只留最新的一份。"""
        ts = int(now if now is not None else time.time())
        examples = self.db.t("examples")
        if comment_id is not None:
            self.db.execute(f"DELETE FROM {examples} WHERE account_id=? AND comment_id=?",
                            (self.account_id, comment_id))
        self.db.insert(f"INSERT INTO {examples} (account_id, comment, reply, comment_id, created_at)"
                       " VALUES (?,?,?,?,?)", (self.account_id, comment, reply, comment_id, ts))
        # 只留最新 MAX_EXAMPLES 条：先查第 MAX_EXAMPLES 新的那条，再删比它旧的
        edge = self.db.one(
            f"SELECT created_at, id FROM {examples} WHERE account_id=?"
            " ORDER BY created_at DESC, id DESC LIMIT 1 OFFSET ?",
            (self.account_id, MAX_EXAMPLES - 1))
        if edge is not None:
            self.db.execute(
                f"DELETE FROM {examples} WHERE account_id=? AND (created_at < ? OR (created_at = ? AND id < ?))",
                (self.account_id, edge["created_at"], edge["created_at"], edge["id"]))

    @locked
    def example_delete(self, example_id: int) -> bool:
        return self.db.execute(f"DELETE FROM {self.db.t('examples')} WHERE account_id=? AND id=?",
                               (self.account_id, example_id)) == 1

    # ---- 设置（作用于 account:<id>）----

    @locked
    def get_setting(self, key: str, default: Any = None) -> Any:
        return self.storage.get_setting(self.scope, key, default)

    @locked
    def set_setting(self, key: str, value: Any) -> None:
        self.storage.set_setting(self.scope, key, value)

    # ---- 事件记录 ----

    @locked
    def log(self, level: str, message: str, ts: int | None = None) -> None:
        self.storage.log(level, message, ts, account_id=self.account_id)

    @locked
    def events(self, limit: int = 100) -> list[dict[str, Any]]:
        return self.storage.events(limit, account_id=self.account_id)
