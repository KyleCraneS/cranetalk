"""db.py 转接层测试：SQLite 一直跑；MySQL 只在 SPH_TEST_MYSQL=1 时跑（连线资料读 config.toml 的 [db]）。

MySQL 整合测试连的是共用的业务库 shared_db：库名锁死 shared_db、表名前缀锁死 sph_test_，不读 [db] database / table_prefix。
清理只准动 shared_db 里 sph_test_ 开头的表（见 mysql_test_tables），清单里混进别的名字就 pytest.fail、什么都不删。
"""
import os
import re
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

from sph_reply import db
from sph_reply.auth import dpapi_protect, dpapi_unprotect
from sph_reply.config import load_config

ROOT = Path(__file__).resolve().parent.parent
# 测试会清空表，所以库名和前缀都锁死：只动 shared_db 里 sph_test_ 开头的表
TEST_DATABASE = "shared_db"
TEST_PREFIX = "sph_test_"
TEST_TABLE_RE = re.compile(r"sph_test_[a-z0-9_]+")


def _mysql_settings(config_path: str | Path | None = None) -> dict | None:
    """没开 SPH_TEST_MYSQL=1 返回 None（跳过）；开了却缺设置或读不到密码就直接失败，并说明缺什么。

    host / port / user / password_file 来自 config.toml 的 [db]；password_file 是 DPAPI 加密的密码，
    相对路径以配置文件所在目录为准。
    """
    if os.environ.get("SPH_TEST_MYSQL") != "1":
        return None
    env_path = os.environ.get("SPH_TEST_MYSQL_CONFIG")  # 本机演练用另一份配置，不动 config.toml
    path = Path(config_path) if config_path is not None else Path(env_path) if env_path else ROOT / "config.toml"
    if not path.exists():
        pytest.fail(f"SPH_TEST_MYSQL=1 但找不到配置文件：{path}")
    try:
        cfg = load_config(path)["db"]
        problem = ""
    except Exception as e:  # noqa: BLE001
        cfg, problem = {}, type(e).__name__
    if problem:
        pytest.fail(f"SPH_TEST_MYSQL=1 但读不了 {path.name}：{problem}")
    if cfg.get("backend") != "mysql":
        pytest.fail(f'SPH_TEST_MYSQL=1 但 {path.name} 的 [db] backend 不是 "mysql"（现在是 {cfg.get("backend")!r}）')
    missing = [key for key in ("host", "user", "password_file") if not cfg.get(key)]
    if missing:
        pytest.fail(f"SPH_TEST_MYSQL=1 但 {path.name} 的 [db] 缺少：{'、'.join(missing)}")
    secret = Path(cfg["password_file"])
    if not secret.is_absolute():
        secret = path.parent / secret
    if not secret.exists():
        pytest.fail(f"SPH_TEST_MYSQL=1 但数据库密码文件不存在：{secret}")
    try:
        password = dpapi_unprotect(secret.read_bytes()).decode("utf-8-sig").strip()
        problem = ""
    except Exception as e:  # noqa: BLE001
        password, problem = "", type(e).__name__
    if problem:
        pytest.fail(f"SPH_TEST_MYSQL=1 但数据库密码文件解密失败：{problem}")
    if not password:
        pytest.fail(f"SPH_TEST_MYSQL=1 但数据库密码文件是空的：{secret}")
    return {"host": cfg["host"], "port": int(cfg.get("port") or 3306), "user": cfg["user"],
            "password": password, "database": TEST_DATABASE, "table_prefix": TEST_PREFIX}


def _mysql_db():
    settings = _mysql_settings()
    if settings is None:
        pytest.skip("未开启 MySQL 集成测试（SPH_TEST_MYSQL=1）")
    # 测试会清空表：库名、前缀必须锁死（shared_db 是共用的业务库，只准动 sph_test_ 开头的表）
    assert settings["database"] == TEST_DATABASE and settings["table_prefix"] == TEST_PREFIX
    return db.connect_mysql(**settings)


def _test_table(d, name: str) -> str:
    """测试自己用的表名（加 sph_test_ 前缀）。不是 sph_test_ 开头就 pytest.fail，一句都不送。"""
    table = d.t(name)
    if d.table_prefix != TEST_PREFIX or not TEST_TABLE_RE.fullmatch(table):
        pytest.fail(f"MySQL 测试只准动 {TEST_PREFIX} 开头的表，拒绝：{table!r}")
    return table


def mysql_test_tables(d) -> list[str]:
    """shared_db 里以 sph_test_ 开头的表——MySQL 测试的清理只准动这些。

    先确认连的正是 shared_db、连线的前缀正是 sph_test_；再列 information_schema.TABLES
    （TABLE_SCHEMA = 'shared_db' AND TABLE_NAME LIKE 'sph\\_test\\_%'，下划线按字面比对）。
    清单里出现任何不是 sph_test_ 开头的名字就 pytest.fail（调用方什么都还没删）。
    """
    current = d.scalar("SELECT DATABASE() AS db")
    if current != TEST_DATABASE or d.table_prefix != TEST_PREFIX:
        pytest.fail(f"MySQL 测试清理只准在 {TEST_DATABASE} 库、前缀 {TEST_PREFIX} 下进行"
                    f"（现在是库 {current!r}、前缀 {d.table_prefix!r}），什么都没删")
    rows = d.all("SELECT TABLE_NAME AS name FROM information_schema.TABLES"
                 " WHERE TABLE_SCHEMA = ? AND TABLE_NAME LIKE ? ESCAPE '!'",
                 (TEST_DATABASE, "sph!_test!_%"))
    names = sorted(str(r["name"]) for r in rows)
    bad = [n for n in names if not TEST_TABLE_RE.fullmatch(n)]
    if bad:
        pytest.fail(f"清理清单里有不是 {TEST_PREFIX} 开头的表，什么都没删：{bad}")
    return names


def clear_mysql_test_tables(d, only: set[str] | None = None) -> list[str]:
    """清空（DELETE，不删表）shared_db 里 sph_test_ 开头的表；only 给了就只清其中也在 only 里的。返回清了哪些。"""
    targets = [n for n in mysql_test_tables(d) if only is None or n in only]
    for name in targets:
        if not TEST_TABLE_RE.fullmatch(name):          # 送出前再核对一次（mysql_test_tables 已经核对过）
            pytest.fail(f"拒绝清理不是 {TEST_PREFIX} 开头的表：{name!r}")
        d.execute(f"DELETE FROM `{name}`")
    return targets


def test_mysql_tests_are_skipped_without_the_switch(monkeypatch):
    monkeypatch.delenv("SPH_TEST_MYSQL", raising=False)
    assert _mysql_settings() is None
    with pytest.raises(pytest.skip.Exception):
        _mysql_db()


def test_mysql_tests_fail_loudly_when_the_db_section_is_incomplete(monkeypatch, tmp_path):
    monkeypatch.setenv("SPH_TEST_MYSQL", "1")
    cfg = tmp_path / "config.toml"
    (tmp_path / "bad.dpapi").write_bytes(b"not a dpapi blob")
    mysql = '[db]\nbackend = "mysql"\nhost = "db.example"\nuser = "app_user"\n'
    cases = [
        ('[db]\nbackend = "sqlite"\n', "backend"),
        ('[db]\nbackend = "mysql"\nuser = "app_user"\n', "host"),
        (mysql + 'password_file = ""\n', "password_file"),
        (mysql + 'password_file = "missing.dpapi"\n', "密码文件不存在"),
        (mysql + 'password_file = "bad.dpapi"\n', "解密失败"),
        ("[db\n", "读不了"),
    ]
    for text, word in cases:
        cfg.write_text(text, encoding="utf-8")
        with pytest.raises(pytest.fail.Exception) as info:
            _mysql_settings(cfg)
        assert word in str(info.value), text
    with pytest.raises(pytest.fail.Exception, match="找不到配置文件"):
        _mysql_settings(tmp_path / "nope.toml")


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI 只在 Windows 上可用")
def test_mysql_settings_come_from_the_db_section_and_force_the_test_database(monkeypatch, tmp_path):
    monkeypatch.setenv("SPH_TEST_MYSQL", "1")
    (tmp_path / "pw.dpapi").write_bytes(dpapi_protect("test-only-密码\n".encode("utf-8")))
    cfg = tmp_path / "config.toml"
    cfg.write_text('[db]\nbackend = "mysql"\nhost = "db.example"\nport = 3307\nuser = "app_user"\n'
                   'database = "sph_reply"\npassword_file = "pw.dpapi"\n', encoding="utf-8")
    assert _mysql_settings(cfg) == {"host": "db.example", "port": 3307, "user": "app_user",
                                    "password": "test-only-密码", "database": "shared_db", "table_prefix": "sph_test_"}
    cfg.write_text('[db]\nbackend = "mysql"\nhost = "db.example"\nuser = "example_user"\ndatabase = "shared_db"\n'
                   'table_prefix = "sph_"\npassword_file = "pw.dpapi"\n', encoding="utf-8")
    got = _mysql_settings(cfg)                          # 配置写的是正式前缀 sph_：测试照样锁死 sph_test_
    assert (got["database"], got["table_prefix"]) == ("shared_db", "sph_test_")
    (tmp_path / "empty.dpapi").write_bytes(dpapi_protect(b"  \n"))
    cfg.write_text('[db]\nbackend = "mysql"\nhost = "db.example"\nuser = "app_user"\n'
                   'password_file = "empty.dpapi"\n', encoding="utf-8")
    with pytest.raises(pytest.fail.Exception, match="是空的"):
        _mysql_settings(cfg)


def test_sqlite_round_trip():
    d = db.connect_sqlite()
    assert d.dialect == "sqlite"
    d.execute("CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT)")
    first = d.insert("INSERT INTO t (name) VALUES (?)", ("甲",))
    second = d.insert("INSERT INTO t (name) VALUES (?)", ["乙"])
    assert (first, second) == (1, 2)
    assert d.all("SELECT * FROM t ORDER BY id") == [
        {"id": 1, "name": "甲"},
        {"id": 2, "name": "乙"},
    ]
    row = d.one("SELECT * FROM t WHERE id = ?", (2,))
    assert row == {"id": 2, "name": "乙"} and type(row) is dict
    assert d.one("SELECT * FROM t WHERE id = ?", (9,)) is None
    assert d.scalar("SELECT COUNT(*) FROM t") == 2
    assert d.scalar("SELECT name FROM t WHERE id = ?", (9,)) is None
    d.script(["CREATE TABLE u (x INTEGER)", "INSERT INTO u VALUES (5)"])
    assert d.scalar("SELECT x FROM u") == 5
    d.close()


def test_question_marks_inside_string_literals_are_kept():
    assert db._to_format_style("SELECT '?' , ?") == "SELECT '?' , %s"
    assert db._to_format_style("SELECT 'it''s ?', ?") == "SELECT 'it''s ?', %s"
    assert db._to_format_style("SELECT x LIKE '50%' , ? , 'a%b'") == (
        "SELECT x LIKE '50%%' , %s , 'a%%b'"
    )
    assert db._to_format_style("SELECT a % 2, ?") == "SELECT a %% 2, %s"


def test_execute_returns_matched_rows_not_changed_rows():
    d = db.connect_sqlite()
    d.execute("CREATE TABLE t (id INTEGER, v TEXT)")
    d.execute("INSERT INTO t VALUES (1, 'a')")
    assert d.execute("UPDATE t SET v = 'a' WHERE id = 1") == 1
    assert d.execute("UPDATE t SET v = 'b' WHERE id = 7") == 0


def test_sqlite_is_usable_from_many_threads(tmp_path):
    d = db.connect_sqlite(tmp_path / "x.db")
    d.execute("CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, n INTEGER)")
    errors = []

    def work(n):
        try:
            for i in range(25):
                d.insert("INSERT INTO t (n) VALUES (?)", (n,))
                d.all("SELECT * FROM t")
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errors == []
    assert d.scalar("SELECT COUNT(*) FROM t") == 200


# ---- 占位符数量、失败后回滚、只拋一种例外 ----

def test_placeholder_count_must_match_the_parameters():
    assert db._prepare("SELECT ? , '?'", (1,)) == ("SELECT %s , '?'", (1,))
    # 转换器不认 \' 和注释：数出来的 %s 和参数个数对不上时，宁可报错也不能把参数塞错位置
    with pytest.raises(db.DatabaseError, match="占位符"):
        db._prepare("SELECT 'a\\'b', ?", (1,))
    with pytest.raises(db.DatabaseError, match="占位符"):
        db._prepare("SELECT 1 -- what's up\n, ?", (1,))
    with pytest.raises(db.DatabaseError, match="占位符"):
        db._prepare("SELECT ?, ?", (1,))
    assert db._prepare("SELECT '100%s', ?", ("x",)) == ("SELECT '100%%s', %s", ("x",))


def test_a_failed_sqlite_write_does_not_keep_the_write_lock(tmp_path):
    path = tmp_path / "x.db"
    d = db.connect_sqlite(path)
    d.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    d.execute("INSERT INTO t VALUES (1)")
    with pytest.raises(Exception):
        d.execute("INSERT INTO t VALUES (1)")           # 主键冲突
    other = sqlite3.connect(path, timeout=0.2)
    try:
        other.execute("INSERT INTO t VALUES (2)")       # 锁还被占着的话这里会 database is locked
        other.commit()
    finally:
        other.close()
    assert d.scalar("SELECT COUNT(*) FROM t") == 2
    d.close()


def test_sqlite_driver_errors_come_out_as_database_error():
    d = db.connect_sqlite()
    d.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    for call in (lambda: d.execute("SELEC nonsense"),
                 lambda: d.all("SELECT * FROM missing"),
                 lambda: d.insert("INSERT INTO t VALUES (?)", (1, 2)),
                 lambda: d.scalar("SELECT * FROM t WHERE id = ?", ())):
        with pytest.raises(db.DatabaseError) as info:
            call()
        assert isinstance(info.value.__cause__, sqlite3.Error)
    d.close()


def test_mysql_driver_errors_come_out_as_database_error(monkeypatch):
    import pymysql

    def refuse(**kw):
        raise pymysql.err.OperationalError(2003, "Can't connect to MySQL server")

    monkeypatch.setattr(db.pymysql, "connect", refuse)
    d = db.connect_mysql("127.0.0.1", 1, "u", "p", "sph_reply_test")
    with pytest.raises(db.DatabaseError) as info:
        d.scalar("SELECT 1")
    assert isinstance(info.value.__cause__, pymysql.err.OperationalError)

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params):
            raise pymysql.err.ProgrammingError(1064, "You have an error in your SQL syntax")

    class Conn:
        def cursor(self):
            return Cursor()

        def ping(self, reconnect=True):
            pass

        def close(self):
            pass

    monkeypatch.setattr(db.pymysql, "connect", lambda **kw: Conn())
    d = db.connect_mysql("127.0.0.1", 1, "u", "p", "sph_reply_test")
    for call in (lambda: d.execute("UPDATE x SET a = ?", (1,)), lambda: d.insert("INSERT INTO x VALUES (?)", (1,)),
                 lambda: d.all("SELECT ?", (1,))):
        with pytest.raises(db.DatabaseError) as info:
            call()
        assert isinstance(info.value.__cause__, pymysql.err.ProgrammingError)
    with pytest.raises(db.DatabaseError, match="占位符"):
        d.execute("SELECT ?, ?", (1,))                  # 没发到服务器就先拦下
    d.close()


def test_mysql_round_trip_on_test_database():
    d = _mysql_db()
    assert d.dialect == "mysql"
    table = _test_table(d, "db_rt")                     # sph_test_db_rt：shared_db 里只动自己前缀的表
    d.execute(f"DROP TABLE IF EXISTS {table}")
    d.execute(f"CREATE TABLE {table} (id INT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(50)) "
              "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin")
    try:
        assert d.insert(f"INSERT INTO {table} (name) VALUES (?)", ("甲",)) == 1
        assert d.one(f"SELECT * FROM {table} WHERE name LIKE '%'") == {"id": 1, "name": "甲"}
        assert d.scalar(f"SELECT COUNT(*) FROM {table} WHERE name = ?", ("甲",)) == 1
    finally:
        d.execute(f"DROP TABLE IF EXISTS {table}")
        d.close()


def test_mysql_update_to_same_value_counts_as_matched():
    d = _mysql_db()
    table = _test_table(d, "db_fr")                     # sph_test_db_fr
    d.execute(f"DROP TABLE IF EXISTS {table}")
    d.execute(f"CREATE TABLE {table} (id INT PRIMARY KEY, v VARCHAR(10)) "
              "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin")
    try:
        d.execute(f"INSERT INTO {table} VALUES (1, 'a')")
        assert d.execute(f"UPDATE {table} SET v = 'a' WHERE id = 1") == 1
    finally:
        d.execute(f"DROP TABLE IF EXISTS {table}")
        d.close()


def test_mysql_reconnects_after_the_connection_is_killed():
    d = _mysql_db()
    try:
        old_id = int(d.scalar("SELECT CONNECTION_ID()"))
        try:
            d.execute(f"KILL {old_id}")  # 服务器会断开本连线，这一句本身可能报错
        except Exception:  # noqa: BLE001
            pass
        new_id = int(d.scalar("SELECT CONNECTION_ID()"))
        assert new_id != old_id
    finally:
        d.close()


# ---- MySQL 连线：闲置才 ping、断线只重试查询（假连线，不连真的 MySQL）----

class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.lastrowid = 7

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params):
        if self.conn.fail:
            raise self.conn.fail.pop(0)
        self.conn.sql.append(sql)
        return 1

    def fetchall(self):
        return [{"n": 1}]


class _FakeMysql:
    """假的 PyMySQL 连线：记下 ping 次数与执行过的语句；fail 里放好的例外依序在执行时拋出。"""

    def __init__(self, fail=()):
        self.pings = 0
        self.sql = []
        self.fail = list(fail)
        self.closed = False

    def cursor(self):
        return _FakeCursor(self)

    def ping(self, reconnect=True):
        self.pings += 1

    def close(self):
        self.closed = True


def _fake_mysql(monkeypatch, *fails):
    """第 i 条新连线执行时依序拋出 fails[i] 里的例外。返回 (数据库, 建过的连线, 可调的时钟)。"""
    made = []

    def connect(**kw):
        conn = _FakeMysql(fails[len(made)] if len(made) < len(fails) else ())
        made.append(conn)
        return conn

    monkeypatch.setattr(db.pymysql, "connect", connect)
    d = db.connect_mysql("127.0.0.1", 1, "u", "p", "sph_reply_test")
    clock = [1000.0]
    d._clock = lambda: clock[0]
    return d, made, clock


def test_mysql_pings_only_after_the_connection_sat_idle(monkeypatch):
    d, made, clock = _fake_mysql(monkeypatch)
    d.scalar("SELECT 1")
    d.execute("UPDATE x SET a = ?", (1,))
    clock[0] += 29
    d.scalar("SELECT 1")
    assert len(made) == 1 and made[0].pings == 0          # 一直在用：不 ping
    clock[0] += 30
    d.scalar("SELECT 1")
    assert made[0].pings == 1                             # 闲置 30 秒：先 ping（断了它会重连）
    d.scalar("SELECT 1")
    assert made[0].pings == 1
    d.close()


def test_mysql_retries_a_lost_select_once_on_a_new_connection(monkeypatch):
    import pymysql

    d, made, _ = _fake_mysql(monkeypatch, [pymysql.err.OperationalError(2013, "Lost connection")])
    assert d.all("SELECT ?", (1,)) == [{"n": 1}]
    assert len(made) == 2 and made[0].closed and made[1].sql == ["SELECT %s"]
    made[1].fail.append(pymysql.err.InterfaceError(0, ""))
    assert d.all("SELECT ?", (1,)) == [{"n": 1}]          # InterfaceError 也算断线
    assert len(made) == 3 and made[1].closed

    d, made, _ = _fake_mysql(monkeypatch, [pymysql.err.OperationalError(2006, "gone away")],
                             [pymysql.err.OperationalError(2006, "gone away")])
    with pytest.raises(db.DatabaseError) as info:
        d.scalar("SELECT 1")                              # 只重试一次
    assert isinstance(info.value.__cause__, pymysql.err.OperationalError) and len(made) == 2
    d.close()


def test_mysql_does_not_resend_a_write_after_losing_the_connection(monkeypatch):
    import pymysql

    d, made, _ = _fake_mysql(monkeypatch, [pymysql.err.OperationalError(2013, "Lost connection")])
    with pytest.raises(db.DatabaseError):
        d.execute("UPDATE comments SET status = ? WHERE id = ?", ("sending", 1))
    assert len(made) == 1 and made[0].sql == [] and made[0].closed     # 没有重送
    assert d.insert("INSERT INTO x VALUES (?)", (1,)) == 7               # 下一句换新连线
    assert len(made) == 2

    d, made, _ = _fake_mysql(monkeypatch, [pymysql.err.ProgrammingError(1064, "syntax")])
    with pytest.raises(db.DatabaseError):
        d.scalar("SELECT 1")                              # 不是断线：不重试，也不丢连线
    assert len(made) == 1 and not made[0].closed
    d.close()


def test_mysql_connection_of_a_finished_thread_is_closed_and_not_kept(monkeypatch):
    """总审修正 2：短命的线程（发通知、扫码登录、网页的工作线程）用过数据库就结束了：
    它的连线要关掉、也不能被留着（RDS 和别的正式产品共用，连线数有上限）。还活着的线程的连线不能被别人关。"""
    import gc
    import weakref

    d, made, _ = _fake_mysql(monkeypatch)
    for _ in range(3):
        t = threading.Thread(target=lambda: d.scalar("SELECT 1"))
        t.start()
        t.join()
    assert len(made) == 3 and all(c.closed for c in made)          # 线程一结束，它的连线就关了
    refs = [weakref.ref(c) for c in made]
    made.clear()
    gc.collect()
    assert all(r() is None for r in refs)                           # 也没有被留着

    started, release = threading.Event(), threading.Event()

    def busy():
        d.scalar("SELECT 1")
        started.set()
        release.wait(5)
        d.scalar("SELECT 2")                                        # 还在用自己的连线

    t = threading.Thread(target=busy)
    t.start()
    assert started.wait(5)
    d.scalar("SELECT 1")                                            # 主线程开自己的连线：不碰活着的那条
    worker, mine = made
    assert not worker.closed and not mine.closed
    release.set()
    t.join()
    assert worker.closed and worker.sql == ["SELECT 1", "SELECT 2"]
    assert not mine.closed
    d.close()
    assert mine.closed
