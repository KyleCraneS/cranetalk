"""数据库转接层：同一套 SQL（用 ? 占位）同时跑在 SQLite 和 MySQL 上。

返回的列一律是 dict；execute 返回的是“符合条件的行数”（MySQL 连线带 FOUND_ROWS）。

例外：Database 的方法只会拋 DatabaseError（驱动原本的 sqlite3 / pymysql 例外放在 __cause__ 里）。
store.StorageError 也是 DatabaseError 的子类，所以调用方捕获 DatabaseError 就能接住数据层的所有错误。
SQLite 的语句失败时会先回滚再拋错，不会留着写锁让别的程序一直等。

表名前缀：正式数据放在共用的业务库 shared_db，本平台的表名一律加前缀（正式 sph_、整合测试 sph_test_）。
Database.t("accounts") 返回库里真正的表名（例如 sph_accounts）；所有 SQL 的表名、索引名都要经过它。
前缀只能是空字符串，或小写字母开头、最长 16 位的小写字母、数字、下划线；不合法就拋 DatabaseError，连都不连。
"""
from __future__ import annotations

import re
import sqlite3
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Callable, Sequence

import pymysql
from pymysql.constants import CLIENT


class DatabaseError(Exception):
    pass


_PREFIX_RE = re.compile(r"[a-z][a-z0-9_]{0,15}")
_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")      # 逻辑表名、索引名（加上前缀不超过 MySQL 的 64 个字）
SHARED_DATABASES = ("shared_db",)                         # 共用的业务库：绝不对它建库


def check_table_prefix(prefix: Any) -> str:
    """合法就原样返回；空字符串表示不加前缀（本机、示范、旧库）。用 fullmatch：结尾带换行也不算。"""
    if prefix == "" and isinstance(prefix, str):
        return ""
    if not isinstance(prefix, str) or not _PREFIX_RE.fullmatch(prefix):
        raise DatabaseError(f"表名前缀不合法：{prefix!r}（只能留空，或用小写字母开头、最长 16 位的小写字母、数字、下划线）")
    return prefix


def _to_format_style(sql: str) -> str:
    """把 ? 换成 %s（单引号字符串里的 ? 不换），并把字面 % 转义成 %%。"""
    out: list[str] = []
    in_str = False
    for ch in sql:
        if ch == "'":
            in_str = not in_str  # '' 转义会连续切换两次，状态不变
            out.append(ch)
        elif ch == "%":
            out.append("%%")
        elif ch == "?" and not in_str:
            out.append("%s")
        else:
            out.append(ch)
    return "".join(out)


_FORMAT_TOKEN = re.compile(r"%%|%s")


def _prepare(sql: str, params: Sequence) -> tuple[str, tuple]:
    """转成 PyMySQL 的写法，并核对占位符个数。

    转换器不认 \\' 跳脫和注释里的引号；一旦数错，参数会被塞到别的位置。个数对不上就直接报错，不送去执行。
    """
    converted = _to_format_style(sql)
    params = tuple(params)
    marks = sum(1 for tok in _FORMAT_TOKEN.findall(converted) if tok == "%s")
    if marks != len(params):
        raise DatabaseError(f"SQL 里有 {marks} 个占位符，却给了 {len(params)} 个参数")
    return converted, params


class Database:
    dialect: str = ""
    table_prefix: str = ""      # 建立时核对过；子类没设就是不加前缀

    def t(self, name: str) -> str:
        """库里真正的表名（或索引名）：前缀 + 逻辑名。逻辑名只能是小写字母开头的小写字母、数字、下划线。"""
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
            raise DatabaseError(f"表名不合法：{name!r}")
        return self.table_prefix + name

    def execute(self, sql: str, params: Sequence = ()) -> int:
        raise NotImplementedError

    def insert(self, sql: str, params: Sequence = ()) -> int:
        raise NotImplementedError

    def all(self, sql: str, params: Sequence = ()) -> list[dict]:
        raise NotImplementedError

    def one(self, sql: str, params: Sequence = ()) -> dict | None:
        rows = self.all(sql, params)
        return rows[0] if rows else None

    def scalar(self, sql: str, params: Sequence = ()) -> Any:
        row = self.one(sql, params)
        return next(iter(row.values())) if row else None

    def script(self, statements: list[str]) -> None:
        for s in statements:
            self.execute(s)

    def close(self) -> None:
        raise NotImplementedError


class _SqliteDatabase(Database):
    dialect = "sqlite"

    def __init__(self, path: str | Path, table_prefix: str = ""):
        self.table_prefix = check_table_prefix(table_prefix)    # 先核对前缀，不合法就不打开文件
        self._lock = threading.RLock()
        try:
            self._conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        except sqlite3.Error as e:
            raise DatabaseError(f"打不开数据文件：{e}") from e
        self._conn.row_factory = sqlite3.Row

    def _run(self, sql: str, params: Sequence, finish: Callable[[sqlite3.Cursor], Any], write: bool) -> Any:
        with self._lock:
            try:
                cur = self._conn.execute(sql, tuple(params))
                result = finish(cur)
                if write:
                    self._conn.commit()
                return result
            except sqlite3.Error as e:
                try:
                    self._conn.rollback()   # 失败的写入会留下一个没结束的事务，不回滚就一直占着写锁
                except sqlite3.Error:
                    pass
                raise DatabaseError(f"数据库操作失败：{e}") from e

    def execute(self, sql, params=()):
        return self._run(sql, params, lambda cur: cur.rowcount, True)

    def insert(self, sql, params=()):
        return self._run(sql, params, lambda cur: cur.lastrowid, True)

    def all(self, sql, params=()):
        return self._run(sql, params, lambda cur: [dict(r) for r in cur.fetchall()], False)

    def close(self):
        with self._lock:
            self._conn.close()


IDLE_PING = 30.0                        # 连线闲置这么多秒以上，下一句之前先 ping
LOST_CODES = (2006, 2013, 2055, 4031)   # 连线断了（gone away、查询中断线、读写失败、闲置被服务器断开）


def _connection_lost(error: Exception) -> bool:
    if isinstance(error, pymysql.err.InterfaceError):
        return True
    return isinstance(error, pymysql.err.OperationalError) and bool(error.args) and error.args[0] in LOST_CODES


def _close_quietly(conn: Any) -> None:
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass


class _Slot:
    """一个线程的 MySQL 连线。只放在那个线程的 threading.local 里（强引用只有这一份）：
    线程结束时 Python 清掉它的 threading.local，_Slot 跟着被回收，finalizer 关掉连线。
    Database 只用 WeakSet 记着所有 _Slot（close() 时一起关），不会把死掉的线程的连线留住。"""

    __slots__ = ("conn", "owner", "close", "__weakref__")

    def __init__(self, conn: Any) -> None:
        self.conn = conn
        self.owner = weakref.ref(threading.current_thread())
        self.close = weakref.finalize(self, _close_quietly, conn)   # 只调一次：关过就不再关

    def orphaned(self) -> bool:
        """开这条连线的线程已经结束了（这条连线再也不会有人用）。"""
        thread = self.owner()
        return thread is None or not thread.is_alive()


class _MysqlDatabase(Database):
    dialect = "mysql"

    def __init__(self, host: str, port: int, user: str, password: str, database: str, table_prefix: str = ""):
        self.table_prefix = check_table_prefix(table_prefix)
        # charset 一定是 utf8mb4：shared_db 库的默认字符集是 utf8mb3，连线和建表都不能靠默认值
        self._kw = dict(
            host=host, port=port, user=user, password=password, database=database,
            charset="utf8mb4", autocommit=True, client_flag=CLIENT.FOUND_ROWS,
            connect_timeout=10, read_timeout=30,
            cursorclass=pymysql.cursors.DictCursor,
        )
        self._local = threading.local()
        self._slots: weakref.WeakSet[_Slot] = weakref.WeakSet()
        self._all_lock = threading.Lock()
        self._clock: Callable[[], float] = time.monotonic

    def _conn(self):
        """这个线程的连线。闲置超过 IDLE_PING 秒才 ping 一次（断了就重连）：每句都 ping 等于每句多一次往返。
        要开新连线时，顺手关掉已经结束的线程留下、还没被回收的连线（正常情况下线程一结束就关了）。"""
        slot = getattr(self._local, "slot", None)
        if slot is None:
            self._sweep()
            slot = _Slot(pymysql.connect(**self._kw))
            self._local.slot = slot
            with self._all_lock:
                self._slots.add(slot)
        elif self._clock() - getattr(self._local, "used", 0.0) >= IDLE_PING:
            slot.conn.ping(reconnect=True)  # 闲置被 RDS 断开时自动重连
        self._local.used = self._clock()
        return slot.conn

    def _sweep(self) -> None:
        with self._all_lock:
            dead = [s for s in self._slots if s.orphaned()]
        for s in dead:
            s.close()

    def _drop(self) -> None:
        """丢掉这个线程的连线（已经断了），下一句重新连。"""
        slot = getattr(self._local, "slot", None)
        self._local.slot = None
        if slot is None:
            return
        with self._all_lock:
            self._slots.discard(slot)
        slot.close()

    def _run(self, sql: str, params: Sequence, finish: Callable[[Any], Any]) -> Any:
        converted, args = _prepare(sql, params)
        # 只有查询可以断线重试：写入的那一句可能已经在服务器上生效了，重送会做两次
        retry = converted.lstrip().upper().startswith("SELECT")
        while True:
            try:
                with self._conn().cursor() as cur:
                    count = cur.execute(converted, args)
                    result = finish(cur) if finish is not None else count
                self._local.used = self._clock()
                return result
            except pymysql.err.Error as e:
                if _connection_lost(e):
                    self._drop()
                    if retry:
                        retry = False
                        continue
                raise DatabaseError(f"数据库操作失败：{e}") from e

    def execute(self, sql, params=()):
        return self._run(sql, params, None)

    def insert(self, sql, params=()):
        return self._run(sql, params, lambda cur: cur.lastrowid)

    def all(self, sql, params=()):
        return self._run(sql, params, lambda cur: list(cur.fetchall()))

    def close(self):
        with self._all_lock:
            slots = list(self._slots)
            self._slots = weakref.WeakSet()
        for s in slots:
            s.close()
        self._local = threading.local()


def connect_sqlite(path: str | Path = ":memory:", table_prefix: str = "") -> Database:
    return _SqliteDatabase(path, table_prefix)


def connect_mysql(host: str, port: int, user: str, password: str, database: str,
                  table_prefix: str = "") -> Database:
    return _MysqlDatabase(host, port, user, password, database, table_prefix)


def ensure_mysql_database(host: str, port: int, user: str, password: str, name: str) -> None:
    """尽量建库（旧的专用库 sph_reply / sph_reply_test 用）。共用的业务库 shared_db 绝不建：直接拒绝，连都不连。"""
    if "`" in name:
        raise DatabaseError(f"数据库名不合法：{name}")
    if name.strip().lower() in SHARED_DATABASES:
        raise DatabaseError(f"{name} 是共用的业务库，不能对它建库")
    try:
        conn = pymysql.connect(
            host=host, port=port, user=user, password=password,
            charset="utf8mb4", autocommit=True, connect_timeout=10, read_timeout=30,
        )
    except pymysql.err.OperationalError as e:
        raise DatabaseError(f"连不上数据库：{e}") from e
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{name}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"
            )
    except pymysql.err.Error as e:
        if e.args and e.args[0] in (1044, 1045, 1142, 1227):
            raise DatabaseError(f"账号没有建库权限，请在 RDS 控制台建立数据库 {name}") from e
        raise DatabaseError(f"建库失败：{e}") from e
    finally:
        conn.close()
