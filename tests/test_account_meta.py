"""账号附加资料：备注、分组、运营人、需要处理、最近同步。

Storage 的测试跟 test_storage 一样跑三遍：SQLite 无前缀、SQLite 前缀 sph_、MySQL（SPH_TEST_MYSQL=1 才跑，前缀 sph_test_）。
"""
import time

import pytest

from sph_reply import schema
from sph_reply.client import AuthExpired
from sph_reply.db import DatabaseError
from sph_reply.demo import DemoClient
from test_engine import NOON, make
from test_storage import NOW, add, storage  # noqa: F401  (storage 是 fixture)

NEW_COLUMNS = ("attention", "invalid_reason", "last_checked_at", "last_synced_at", "remark", "group_id")


def acct(storage, uid="v2_a@finder", owner=None):
    return storage.upsert_account("channels", uid, "号", "", NOW, owner_id=owner)[0]


def user(storage, name):
    return storage.create_user(name, "x", name, "member", NOW)


# ---- 栏位 ----

def test_new_columns_default_and_roundtrip(storage):
    aid = acct(storage)
    row = storage.get_account(aid)
    assert (row["attention"], row["invalid_reason"], row["last_checked_at"], row["last_synced_at"],
            row["remark"], row["group_id"]) == ("", "", 0, 0, "", None)
    assert all(k in storage.list_accounts()[0] for k in NEW_COLUMNS)
    assert "session_blob" not in row

    gid = storage.create_group("门店矩阵", 1, NOW)
    assert storage.set_account_meta(aid, attention="抖音要求滑块验证，已暂停自动发送", invalid_reason="被别处登录挤下线",
                                    last_checked_at=NOW, last_synced_at=NOW + 5, remark="一号店", group_id=gid) is True
    row = storage.get_account(aid)
    assert (row["attention"], row["invalid_reason"], row["last_checked_at"], row["last_synced_at"],
            row["remark"], row["group_id"]) == ("抖音要求滑块验证，已暂停自动发送", "被别处登录挤下线", NOW, NOW + 5,
                                              "一号店", gid)
    assert storage.set_account_meta(aid, group_id=None, remark="") is True
    row = storage.get_account(aid)
    assert row["group_id"] is None and row["remark"] == ""
    assert storage.set_account_meta(aid + 99, remark="x") is False
    assert storage.set_account_meta(aid) is True                 # 没有要改的栏位：什么都不做


def test_set_account_meta_rejects_unknown_field(storage):
    aid = acct(storage)
    for bad in ("status", "owner_id", "nickname", "session_blob", "id", "remark; DROP TABLE x"):
        with pytest.raises(ValueError):
            storage.set_account_meta(aid, **{bad: "x"})
    with pytest.raises(ValueError):                             # 一个不对就整个不改
        storage.set_account_meta(aid, remark="新备注", status="unbound")
    row = storage.get_account(aid)
    assert row["remark"] == "" and row["status"] == "active"
    with pytest.raises(ValueError):
        storage.set_account_meta(aid, group_id=12345)           # 分组不存在
    with pytest.raises(ValueError):
        storage.set_account_meta(aid, remark="长" * 200)
    storage.set_account_meta(aid, attention="长" * 400)         # 系统写的原因太长就截断，不拋错
    assert len(storage.get_account(aid)["attention"]) == 255


def test_old_db_gets_columns_added(storage):
    aid = acct(storage, owner=None)
    db = storage.db
    table = db.t("accounts")
    # 退回旧结构：拿掉 6 个新栏位（连同 group_id 的索引），账号行留着
    if db.dialect == "mysql":
        db.execute(f"ALTER TABLE {table} DROP COLUMN group_id")
    else:
        db.execute(f"DROP INDEX {db.t('idx_accounts_group')}")
        db.execute(f"ALTER TABLE {table} DROP COLUMN group_id")
    for c in NEW_COLUMNS[:-1]:
        db.execute(f"ALTER TABLE {table} DROP COLUMN {c}")
    have = schema._columns(db, ["accounts"])["accounts"]
    assert not set(NEW_COLUMNS) & have
    db.execute(f"DROP TABLE {db.t('account_groups')}")
    db.execute(f"DROP TABLE {db.t('account_operators')}")

    schema.create_all(db)                                       # 旧库升级
    schema.create_all(db)                                       # 再跑一次什么都不变
    assert set(NEW_COLUMNS) <= schema._columns(db, ["accounts"])["accounts"]
    row = storage.get_account(aid)
    assert (row["attention"], row["remark"], row["last_synced_at"], row["group_id"]) == ("", "", 0, None)
    assert storage.list_groups() == []                          # 两张新表也补回来了
    assert storage.operator_map() == {}
    gid = storage.create_group("补回来", 1, NOW)
    assert storage.set_accounts_group([aid], gid) == 1


# ---- 分组 ----

def test_group_crud_and_name_rules(storage):
    g1 = storage.create_group("  门店矩阵  ", 7, NOW)
    g2 = storage.create_group("品牌号", 7, NOW + 1)
    assert g2 > g1
    groups = storage.list_groups()
    assert [g["name"] for g in groups] == ["门店矩阵", "品牌号"]
    assert groups[0]["created_by"] == 7 and groups[0]["created_at"] == NOW and groups[0]["accounts"] == 0
    assert {"id", "name", "sort", "created_by", "created_at", "accounts"} <= set(groups[0])

    for bad in ("", "   ", "长" * 21):
        with pytest.raises(ValueError):
            storage.create_group(bad, 7, NOW)
    storage.create_group("长" * 20, 7, NOW)                     # 20 字可以
    with pytest.raises(ValueError, match="分组名已存在"):
        storage.create_group("门店矩阵", 7, NOW)
    with pytest.raises(ValueError, match="分组名已存在"):
        storage.create_group(" 门店矩阵 ", 7, NOW)

    assert storage.rename_group(g1, "旗舰店") is True
    assert storage.rename_group(g1, "旗舰店") is True           # 改成自己现在的名字不算重名
    with pytest.raises(ValueError, match="分组名已存在"):
        storage.rename_group(g1, "品牌号")
    with pytest.raises(ValueError):
        storage.rename_group(g1, "")
    assert storage.rename_group(g1 + 999, "没有") is False
    assert [g["name"] for g in storage.list_groups()][:2] == ["旗舰店", "品牌号"]


def test_group_sort_order(storage):
    a = storage.create_group("甲", 1, NOW)
    b = storage.create_group("乙", 1, NOW)
    storage.db.execute(f"UPDATE {storage.db.t('account_groups')} SET sort = ? WHERE id = ?", (-1, b))
    assert [g["id"] for g in storage.list_groups()] == [b, a]


def test_delete_group_clears_accounts(storage):
    gid = storage.create_group("要删的", 1, NOW)
    keep = storage.create_group("留着的", 1, NOW)
    a, b, c = acct(storage, "v2_a@finder"), acct(storage, "v2_b@finder"), acct(storage, "v2_c@finder")
    assert storage.set_accounts_group([a, b], gid) == 2
    assert storage.set_accounts_group([c], keep) == 1
    assert {g["name"]: g["accounts"] for g in storage.list_groups()} == {"要删的": 2, "留着的": 1}
    assert storage.delete_group(gid) is True
    assert storage.get_account(a)["group_id"] is None and storage.get_account(b)["group_id"] is None
    assert storage.get_account(c)["group_id"] == keep
    assert storage.delete_group(gid) is False
    assert [g["name"] for g in storage.list_groups()] == ["留着的"]


def test_set_accounts_group_rules(storage):
    gid = storage.create_group("组", 1, NOW)
    a, b = acct(storage, "v2_a@finder"), acct(storage, "v2_b@finder")
    assert storage.set_accounts_group([a, b, b, 9999], gid) == 2        # 不存在的号略过，重复的算一次
    assert storage.set_accounts_group([a], None) == 1                   # 移出分组
    assert storage.get_account(a)["group_id"] is None and storage.get_account(b)["group_id"] == gid
    assert storage.set_accounts_group([], gid) == 0
    with pytest.raises(ValueError):
        storage.set_accounts_group([a], gid + 999)
    assert storage.get_account(a)["group_id"] is None


# ---- 运营人 ----

def test_operators_add_remove_idempotent(storage):
    u1, u2 = user(storage, "u1"), user(storage, "u2")
    a, b = acct(storage, "v2_a@finder"), acct(storage, "v2_b@finder")
    assert storage.operator_map() == {}
    assert storage.add_operators([a, b], [u1, u2]) == 4
    assert storage.add_operators([a, b], [u1, u2]) == 0                 # 再加一次不重复
    assert storage.add_operators([a], [u1, 9999]) == 0                  # 不存在的使用者略过
    assert storage.add_operators([9999], [u1]) == 0                     # 不存在的号略过
    assert storage.operator_map() == {a: [u1, u2], b: [u1, u2]}
    assert storage.operator_map([b]) == {b: [u1, u2]}
    assert storage.operator_map([]) == {}
    assert storage.remove_operators([a], [u1]) == 1
    assert storage.remove_operators([a], [u1]) == 0                     # 再删一次也不拋错
    assert storage.operator_map() == {a: [u2], b: [u1, u2]}
    assert storage.remove_operators([a, b], [u1, u2]) == 3
    assert storage.operator_map() == {}


def test_operators_survive_unbind_and_ignore_deleted_users(storage):
    u1, u2 = user(storage, "u1"), user(storage, "u2")
    a = acct(storage, "v2_a@finder", owner=u1)
    storage.add_operators([a], [u2])
    storage.set_account_status(a, "unbound")
    assert storage.operator_map([a]) == {a: [u2]}                       # 解绑后运营人记录保留
    storage.set_account_status(a, "active")
    assert storage.operator_map([a]) == {a: [u2]}
    # 使用者被删掉（目前没有删除功能，直接从表里删）：残留的运营人行不让任何查询出错，也不会被当成运营人列出
    storage.db.execute(f"DELETE FROM {storage.db.t('users')} WHERE id = ?", (u2,))
    assert storage.operator_map() == {}
    assert storage.accessible_ids(u1) == [a]
    storage.list_accounts()
    storage.remove_operators([a], [u2])                                 # 还能清掉


def test_accessible_ids_owner_or_operator(storage):
    u1, u2, u3 = user(storage, "u1"), user(storage, "u2"), user(storage, "u3")
    own = acct(storage, "v2_own@finder", owner=u1)
    both = acct(storage, "v2_both@finder", owner=u1)
    oper = acct(storage, "v2_oper@finder", owner=u2)
    other = acct(storage, "v2_other@finder", owner=u2)
    ownerless = acct(storage, "v2_none@finder")
    storage.add_operators([oper, both], [u1])
    storage.add_operators([ownerless], [u3])
    assert storage.accessible_ids(u1) == sorted([own, both, oper])      # 负责的 ∪ 运营的，不重复
    assert storage.accessible_ids(u2) == sorted([oper, other])
    assert storage.accessible_ids(u3) == [ownerless]
    assert storage.accessible_ids(999) == []
    storage.set_account_status(oper, "unbound")
    assert oper not in storage.accessible_ids(u1, include_unbound=False)
    assert oper in storage.accessible_ids(u1)
    assert oper in storage.accessible_ids(u1, include_unbound=True)


def test_add_operator_pairs_is_one_insert_whatever_the_number_of_accounts(storage, monkeypatch):
    """A-M6：批量设运营人是一句多行 INSERT IGNORE（SQLite 是 INSERT OR IGNORE）：2 条查存在的 SQL＋1 句写入，
    和号数、人数无关；已经是的、不存在的号或使用者照旧略过。"""
    users = [user(storage, f"u{i}") for i in range(3)]
    few = [acct(storage, f"v2_few{i}@finder") for i in range(2)]
    many = [acct(storage, f"v2_many{i}@finder") for i in range(12)]
    n, sql_few = count_sql(storage, monkeypatch, lambda: storage.add_operator_pairs([(a, users[0]) for a in few]))
    assert n == 2 and sql_few == 3
    pairs = [(a, u) for a in many for u in users] + [(few[0], users[0]), (9999, users[1]), (many[0], 9999)]
    seen = []
    real = storage.db.execute
    monkeypatch.setattr(storage.db, "execute", lambda sql, params=(): seen.append(sql) or real(sql, params))
    n, sql_many = count_sql(storage, monkeypatch, lambda: storage.add_operator_pairs(pairs))
    assert n == 36 and sql_many == sql_few                              # 12 个号 × 3 人：SQL 条数一样
    inserts = [s for s in seen if "account_operators" in s]
    assert len(inserts) == 1 and inserts[0].startswith(storage.insert_ignore())
    assert storage.operator_map(many) == {a: sorted(users) for a in many}
    assert storage.operator_map(few) == {few[0]: [users[0]], few[1]: [users[0]]}
    assert storage.add_operator_pairs(pairs) == 0                       # 再来一次：一条都不重复
    assert storage.add_operator_pairs([]) == 0
    assert storage.add_operators(few, users[1:]) == 4                   # 原来的接口（号 × 人）照旧


def test_log_many_writes_one_event_per_account_and_keeps_the_cap(storage, monkeypatch):
    """A-M6：批量操作的事件每个号一条（号的负责人在自己号的事件里看得到），不管几个号都是 2 条 SQL；
    每个号最多留 MAX_EVENTS 条的规则照旧。"""
    from sph_reply import store as store_mod
    monkeypatch.setattr(store_mod, "MAX_EVENTS", 3)
    a, b, c = (acct(storage, f"v2_{x}@finder") for x in "abc")
    for i in range(3):
        storage.log("info", f"a 的旧事件 {i}", NOW + i, account_id=a)
    storage.log("info", "b 的旧事件", NOW, account_id=b)
    _, n = count_sql(storage, monkeypatch, lambda: storage.log_many(
        [(a, "info", "管理员 boss 给账号「a」加了运营人：u1"), (b, "info", "给 b"), (c, "warn", "给 c")], ts=NOW + 10))
    assert n == 2
    msgs = {aid: [e["message"] for e in storage.events(10, account_id=aid)] for aid in (a, b, c)}
    assert msgs[a] == ["管理员 boss 给账号「a」加了运营人：u1", "a 的旧事件 2", "a 的旧事件 1"]    # 满了：删掉最旧的那条
    assert msgs[b] == ["给 b", "b 的旧事件"] and msgs[c] == ["给 c"]
    assert storage.events(10, account_id=c)[0]["level"] == "warn" and storage.events(10, account_id=c)[0]["ts"] == NOW + 10
    storage.log_many([])                                                # 空的：一句都不送


# ---- 一条 SQL 的统计 ----

def count_sql(storage, monkeypatch, fn):
    """跑 fn()，返回 (结果, 跑了几条 SQL)。直接包住这个 Database 实例的四个入口。"""
    seen = []
    db = storage.db
    for name in ("execute", "insert", "all"):
        original = getattr(db, name)

        def wrapper(sql, params=(), _o=original, _n=name):
            seen.append(sql)
            return _o(sql, params)
        monkeypatch.setattr(db, name, wrapper)
    result = fn()
    return result, len(seen)


def test_today_by_account_counts_in_one_query(storage, monkeypatch):
    a, b, c = acct(storage, "v2_a@finder"), acct(storage, "v2_b@finder"), acct(storage, "v2_c@finder")
    sa, sb = storage.view(a), storage.view(b)
    today = int(time.mktime(time.localtime(NOW)[:3] + (12, 0, 0, 0, 0, -1)))
    midnight = int(time.mktime(time.localtime(NOW)[:3] + (0, 0, 0, 0, 0, -1)))
    add(sa, "a1", "pending", created_at=today)
    add(sa, "a2", "sent", created_at=today)
    add(sa, "a3", "sent", created_at=midnight - 10)                     # 昨天的评论
    add(sb, "b1", "pending", created_at=today)
    sa.set_status("a2", "sent", sent_at=today + 5, sent_by="auto")
    sa.set_status("a3", "sent", sent_at=today + 6, sent_by="auto")      # 昨天的评论今天才回：算今天回复
    sb.set_status("b1", "sent", sent_at=midnight - 5, sent_by="auto")   # 昨天回的不算
    got, n = count_sql(storage, monkeypatch, lambda: storage.today_by_account(today + 100, [a, b, c]))
    assert n == 1
    assert got == {a: {"new": 2, "replied": 2}, b: {"new": 1, "replied": 0}, c: {"new": 0, "replied": 0}}
    got, n = count_sql(storage, monkeypatch, lambda: storage.today_by_account(today + 100, []))
    assert got == {} and n == 0                                          # 空清单不查
    assert storage.today_by_account(today + 100, [b]) == {b: {"new": 1, "replied": 0}}


def test_override_flags(storage, monkeypatch):
    a, b, c = acct(storage, "v2_a@finder"), acct(storage, "v2_b@finder"), acct(storage, "v2_c@finder")
    storage.set_setting(f"account:{a}", "overrides", {"reply": {"mode": "auto"}})
    storage.set_setting(f"account:{b}", "paused", True)
    storage.set_setting(f"account:{c + 50}", "overrides", {})           # 别的号的不算
    storage.set_setting("user:1", "overrides", {})
    got, n = count_sql(storage, monkeypatch, lambda: storage.override_flags([a, b, c]))
    assert n == 1
    assert got == {a: True, b: True, c: False}
    assert storage.override_flags([]) == {}


# ---- 引擎 ----

def meta(store):
    return store.storage.get_account(store.account_id)


def test_sync_writes_last_synced_at():
    engine, store, clock, _ = make("delay")
    assert meta(store)["last_synced_at"] == 0 and meta(store)["last_checked_at"] == 0
    engine.tick()
    assert meta(store)["last_synced_at"] == NOON and meta(store)["last_checked_at"] == NOON


def test_failed_sync_does_not_write_last_synced_at():
    class Broken(DemoClient):
        def list_posts(self, page_size=20):
            raise RuntimeError("坏了")

    engine, store, clock, _ = make("delay", client=Broken(NOON))
    engine.tick()
    assert meta(store)["last_synced_at"] == 0 and meta(store)["last_checked_at"] == 0


def test_keepalive_writes_last_checked_at_only():
    engine, store, clock, _ = make("delay")
    engine.tick()
    clock.now = NOON + 130                    # 没到下次同步（300 秒），超过保活间隔（120 秒）
    engine.tick()
    m = meta(store)
    assert m["last_checked_at"] == NOON + 130 and m["last_synced_at"] == NOON


def test_auth_expired_sets_invalid_reason():
    class Expired(DemoClient):
        def list_posts(self, page_size=20):
            raise AuthExpired("登录已失效，请重新扫码", code=300334)

    engine, store, clock, _ = make("delay", client=Expired(NOON))
    engine.tick()
    assert engine.login_required is True
    assert meta(store)["invalid_reason"] == "登录已过期，请重新扫码"
    assert meta(store)["last_synced_at"] == 0


def test_auth_expired_uses_platform_reason_when_given():
    class Kicked(DemoClient):
        def list_posts(self, page_size=20):
            raise AuthExpired("账号在别处登录，已被挤下线")

    engine, store, clock, _ = make("delay", client=Kicked(NOON))
    engine.tick()
    assert meta(store)["invalid_reason"] == "账号在别处登录，已被挤下线"


def test_rescan_clears_invalid_reason():
    class Expired(DemoClient):
        def list_posts(self, page_size=20):
            raise AuthExpired("登录已失效，请重新扫码", code=300334)

    engine, store, clock, _ = make("delay", client=Expired(NOON))
    engine.tick()
    assert meta(store)["invalid_reason"] != ""
    store.storage.set_account_status(store.account_id, "active")        # 重新扫码成功（AccountManager 的做法）
    assert meta(store)["invalid_reason"] == ""
    store.storage.set_account_meta(store.account_id, invalid_reason="x")
    engine.use_client(DemoClient(NOON))
    assert meta(store)["invalid_reason"] == ""
    assert meta(store)["last_checked_at"] == NOON


def test_emergency_pause_sets_attention_and_resume_clears_it():
    engine, store, clock, _ = make("auto")
    engine._emergency_pause("给小王的回复已经发出，但没能记到数据库")
    assert engine.paused is True
    assert meta(store)["attention"] == "给小王的回复已经发出，但没能记到数据库"
    engine.set_paused(False)
    assert meta(store)["attention"] == ""
    engine.set_paused(True)                                             # 人点暂停不算要处理的事
    assert meta(store)["attention"] == ""


def test_engine_meta_write_failure_never_breaks_the_engine(monkeypatch):
    engine, store, clock, _ = make("delay")

    def boom(*a, **k):
        raise DatabaseError("写不进")
    monkeypatch.setattr(store.storage, "set_account_meta", boom)
    engine.tick()                                                       # 同步照常完成
    assert store.get("1001")["status"] == "approved"
    engine._emergency_pause("x")
    assert engine.paused is True


def test_swallowed_write_failures_are_logged_rate_limited(monkeypatch, caplog):
    """A-M7：_meta 写账号表失败、同步时新评论整批写入失败——照旧不让引擎或同步倒下，但各限频记一条 warning
    （同一个号、同一种异常每 10 分钟最多一条），只记异常类型和账号 id，不记异常原文和评论内容。"""
    import logging

    from sph_reply import service
    clock = [1000.0]
    monkeypatch.setattr(service, "_warned", {})
    monkeypatch.setattr(service, "_warn_clock", lambda: clock[0])
    secret = "连不上 rm-example.mysql.rds.aliyuncs.com:3306 password=hunter2"
    engine, store, _, _ = make("delay")
    aid = store.account_id

    def boom(*a, **k):
        raise DatabaseError(secret)
    monkeypatch.setattr(store.storage, "set_account_meta", boom)
    with caplog.at_level(logging.WARNING, logger="sph_reply"):
        engine._meta(last_checked_at=1)
        engine._meta(attention="连续发送失败")
        engine.tick()                                                   # 同步完成时也写 _meta：同一类，不再记
    meta = [r.getMessage() for r in caplog.records if r.name == "sph_reply.engine"]
    assert meta == [f"账号 {aid} 的附加资料（最近同步、需要处理等）没写进数据库（DatabaseError）"]
    clock[0] += service.WARN_EVERY                                      # 10 分钟后同样的失败再记一条
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="sph_reply"):
        engine._meta(last_checked_at=2)
    assert len([r for r in caplog.records if r.name == "sph_reply.engine"]) == 1

    # 新评论整批写入失败：逐条照样写进去，限频记一条
    real_add_many = store.add_many
    monkeypatch.setattr(store, "add_many", lambda rows: boom())
    rows = [dict(comment_id=f"n{i}", export_id="e", video_title="t", nickname="粉丝", content="讲得真好呀",
                 created_at=NOW, status="pending", reason="", raw={"commentId": f"n{i}"}, seen_at=NOW, avatar="",
                 replies=[], like_count=0, followup=False, lead=[]) for i in range(3)]
    result = {"new": 0, "pending": 0, "leads": 0, "bad": 0}
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="sph_reply"):
        service._insert_new(store, rows[:2], result)
        service._insert_new(store, rows[2:], result)
    assert result["new"] == 3 and result["bad"] == 0 and store.get("n2") is not None
    batch = [r.getMessage() for r in caplog.records if r.name == "sph_reply.service"]
    assert batch == [f"账号 {aid} 同步时新评论整批写入失败（DatabaseError），已改成逐条写入"]
    assert "hunter2" not in caplog.text and "aliyuncs" not in caplog.text and "讲得真好呀" not in caplog.text
    monkeypatch.setattr(store, "add_many", real_add_many)


# ---- 示范数据 ----

def test_demo_seed_has_groups_remark_and_operator(tmp_path, monkeypatch):
    from sph_reply import auth
    from sph_reply.cli import seed_demo
    from sph_reply.crypto import SessionCipher
    from sph_reply.store import Storage
    from sph_reply.users import UserService

    monkeypatch.setattr(auth, "SCRYPT", {"n": 2 ** 8, "r": 8, "p": 1})
    st = Storage.sqlite()
    try:
        demo_id, _ = seed_demo(st, UserService(st), SessionCipher(tmp_path / "k.key"), NOW)
        groups = {g["name"]: g["accounts"] for g in st.list_groups()}
        assert groups == {"品牌号": 2, "门店矩阵": 1}
        accounts = st.list_accounts()
        assert [a["remark"] for a in accounts] == ["", "", "一号店"]
        ops = st.operator_map()
        staff = st.find_user("staff")["id"]
        assert ops == {accounts[0]["id"]: [staff]}
        assert staff != demo_id and sorted(st.accessible_ids(staff)) == sorted([accounts[0]["id"], accounts[2]["id"]])
    finally:
        st.close()


# ---- 第 1 轮修改 ----

def test_deleted_group_reads_as_none_even_if_accounts_were_not_cleared(storage):
    gid = storage.create_group("组", 1, NOW)
    a = acct(storage)
    storage.set_accounts_group([a], gid)
    storage.db.execute(f"DELETE FROM {storage.db.t('account_groups')} WHERE id = ?", (gid,))   # 模拟清号那步没执行
    assert storage.get_account(a)["group_id"] is None
    assert storage.list_accounts()[0]["group_id"] is None
    assert storage.find_account("channels", "v2_a@finder")["group_id"] is None
    assert storage.list_groups() == []


def test_group_writes_to_missing_group_change_nothing(storage):
    gid = storage.create_group("组", 1, NOW)
    a, b = acct(storage, "v2_a@finder"), acct(storage, "v2_b@finder")
    storage.set_accounts_group([a], gid)
    with pytest.raises(ValueError):
        storage.set_accounts_group([a, b], gid + 999)
    with pytest.raises(ValueError):
        storage.set_account_meta(b, group_id=gid + 999)
    assert storage.get_account(a)["group_id"] == gid and storage.get_account(b)["group_id"] is None
    assert storage.delete_group(gid) is True
    with pytest.raises(ValueError):                                     # 分组被删后再写也一样
        storage.set_accounts_group([b], gid)
    assert storage.get_account(b)["group_id"] is None
    assert storage.set_account_meta(b + 99, group_id=None) is False


def test_delete_group_deletes_group_first(storage, monkeypatch):
    gid = storage.create_group("组", 1, NOW)
    a = acct(storage)
    storage.set_accounts_group([a], gid)
    statements = []
    original = storage.db.execute

    def spy(sql, params=()):
        statements.append(sql.split()[0])
        return original(sql, params)
    monkeypatch.setattr(storage.db, "execute", spy)
    assert storage.delete_group(gid) is True
    assert statements == ["DELETE", "UPDATE"]


def test_today_new_excludes_own_comments(storage):
    a = acct(storage)
    s = storage.view(a)
    today = int(time.mktime(time.localtime(NOW)[:3] + (12, 0, 0, 0, 0, -1)))
    add(s, "c1", "pending", created_at=today)
    add(s, "own", "skipped", created_at=today, reason="自己发的评论")
    assert storage.today_by_account(today + 10, [a])[a]["new"] == 1


def test_three_send_failures_set_attention_and_resume_clears_it():
    from sph_reply.client import ChannelsError
    from test_engine import HOOK

    class Bad(DemoClient):
        def reply(self, export_id, comment, content):
            raise ChannelsError("后台拒绝", code=1)

    engine, store, clock, notes = make("auto", client=Bad(NOON))
    store.set_setting("overrides", HOOK)
    engine.tick()
    store.add(comment_id="x3", export_id="export_A", video_title="t", nickname="n", content="再来一条",
              created_at=NOON, status="approved", reason="", raw={"commentId": "x3"}, seen_at=NOON)
    store.set_status("x3", "approved", draft="谢谢")
    for offset in (31, 62):
        clock.now = NOON + offset
        engine.tick()
    assert engine.paused is True
    assert meta(store)["attention"] == "连续发送失败 3 次，已暂停自动发送"
    engine.set_paused(False)
    assert meta(store)["attention"] == ""
