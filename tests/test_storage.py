"""多账号数据层：Storage（整个库）和 Store（一个账号的视图）。

SQLite 一直跑，而且跑两次：无前缀、表名前缀 sph_（漏掉 db.t() 的 SQL 在带前缀时会报 no such table）。
同一组隔离测试在 SPH_TEST_MYSQL=1 时到 shared_db 库、前缀 sph_test_ 上再跑一次（每个测试前后只清空 shared_db 里
sph_test_ 开头、而且是本 schema 建的表）。
"""
import sqlite3

import pytest

from sph_reply import config as C
from sph_reply import db as db_mod
from sph_reply import schema
from sph_reply import store as store_mod
from sph_reply.db import DatabaseError
from sph_reply.store import OwnershipError, Storage, Store, StorageError
from test_db import TEST_DATABASE, TEST_PREFIX, _mysql_db, clear_mysql_test_tables

NOW = 1_800_000_000


@pytest.fixture(params=["sqlite", "sqlite-sph_", "mysql"])
def storage(request):
    if request.param.startswith("sqlite"):
        st = Storage.sqlite(table_prefix="sph_" if request.param == "sqlite-sph_" else "")
        yield st
        st.close()
        return
    d = _mysql_db()                                     # 没开 SPH_TEST_MYSQL=1 时在这里跳过
    try:
        # 下面要清空表：连上的必须正好是 shared_db、前缀正好是 sph_test_，而且只清本 schema 建的表
        assert d.scalar("SELECT DATABASE()") == TEST_DATABASE and d.table_prefix == TEST_PREFIX
        st = Storage(d)
        ours = {d.t(table) for table in schema.TABLES}
        clear_mysql_test_tables(d, only=ours)
        yield st
        clear_mysql_test_tables(d, only=ours)
    finally:
        d.close()


def add(store, cid, status="pending", **kw):
    args = dict(comment_id=cid, export_id="e", video_title="t", nickname="n", content="内容",
                created_at=NOW, status=status, reason="", raw={"commentId": cid}, seen_at=NOW)
    args.update(kw)
    return store.add(**args)


def two(storage):
    a_id, _ = storage.upsert_account("channels", "v2_a@finder", "号A", "", NOW)
    b_id, _ = storage.upsert_account("channels", "v2_b@finder", "号B", "", NOW)
    return storage.view(a_id), storage.view(b_id)


POST = dict(cover_url="", create_time=NOW, comment_count=1, read_count=10, like_count=0, fav_count=0,
            forward_count=0, now=NOW)


# ---- Review Focus 1：同一个评论 ID 出现在两个账号 ----

def test_same_comment_id_in_two_accounts_stays_separate(storage):
    a, b = two(storage)
    assert add(a, "1001", "approved", content="A 的评论") is True
    assert add(b, "1001", "approved", content="B 的评论") is True
    assert add(a, "1001") is False                                  # 同一个号里才算重复
    assert a.has("1001") and b.has("1001")

    assert a.transition("1001", ("approved",), "sending", sent_by="auto") is True
    assert b.get("1001")["status"] == "approved"                    # A 认领不影响 B
    assert a.transition("1001", ("approved",), "sending") is False
    assert b.transition("1001", ("approved",), "sending") is True

    a.set_status("1001", "sent", sent_at=NOW, sent_by="auto", draft="谢谢A")
    a.update_snapshot("1001", raw={"x": 1}, replies=[{"id": "r1"}], like_count=9, followup=True)
    a.set_lead("1001", "done", "A 的备注")
    ra, rb = a.get("1001"), b.get("1001")
    assert (ra["content"], ra["status"], ra["draft"], ra["like_count"], ra["note"]) == \
        ("A 的评论", "sent", "谢谢A", 9, "A 的备注")
    assert (rb["content"], rb["status"], rb["draft"], rb["like_count"], rb["note"]) == \
        ("B 的评论", "sending", "", 0, "")
    assert ra["account_id"] == a.account_id and rb["account_id"] == b.account_id
    assert a.ack_followup("1001") is True and b.get("1001")["followup"] == 0

    # 同一个作品 ID 也各是各的：详情里带的是自己号的作品
    a.upsert_post("e", title="A 的作品", **POST)
    b.upsert_post("e", title="B 的作品", **POST)
    assert a.get_full("1001")["post_title"] == "A 的作品"
    assert b.get_full("1001")["post_title"] == "B 的作品"
    assert [p["seen_comments"] for p in a.posts()] == [1]
    assert a.get_post("e")["title"] == "A 的作品"

    # 范例按账号记，同一个评论 ID 两边都留
    a.example_add("评论", "A 改过的回复", "1001", now=NOW)
    b.example_add("评论", "B 改过的回复", "1001", now=NOW)
    a.example_add("评论", "A 又改了", "1001", now=NOW + 1)
    assert [e["reply"] for e in a.examples(10)] == ["A 又改了"]
    assert [e["reply"] for e in b.examples(10)] == ["B 改过的回复"]
    assert b.example_delete(a.examples(10)[0]["id"]) is False

    assert sorted((r["account_id"], r["comment_id"]) for r in storage.list_comments("all")) == \
        sorted([(a.account_id, "1001"), (b.account_id, "1001")])


def test_due_queue_summary_and_stats_are_scoped_to_the_account(storage):
    a, b = two(storage)
    add(a, "a1", "approved")
    add(a, "a2", "drafted")
    add(a, "a3", "flagged", lead=["phone"], nickname="老李")
    add(b, "b1", "approved")
    add(b, "b2", "pending")
    a.set_status("a1", "approved", send_after=NOW - 5)
    b.set_status("b1", "approved", send_after=NOW - 1)

    assert [r["comment_id"] for r in a.due(NOW)] == ["a1"]
    assert [q["id"] for q in a.queue()] == ["a1"] and [q["id"] for q in b.queue()] == ["b1"]
    assert sorted(r["comment_id"] for r in a.by_status("approved", "drafted", "pending")) == ["a1", "a2"]
    assert sorted(r["comment_id"] for r in a.all()) == ["a1", "a2", "a3"]
    assert [r["comment_id"] for r in b.find("1")] == ["b1"]
    assert a.counts() == {"approved": 1, "drafted": 1, "flagged": 1}
    assert b.counts() == {"approved": 1, "pending": 1}

    sa, sb = a.summary(NOW), b.summary(NOW)
    assert (sa["todo"], sa["leads"], sa["leads_open"]) == (2, 1, 1)
    assert (sb["todo"], sb["leads"]) == (1, 0)

    b.set_status("b2", "sent", sent_at=NOW - 10, sent_by="auto")
    assert a.sent_times(NOW - 100) == [] and b.sent_times(NOW - 100) == [NOW - 10]
    assert a.summary(NOW)["sent_hour"] == 0 and b.summary(NOW)["sent_hour"] == 1

    assert sum(a.stats(NOW, days=3)["hours"]) == 3 and sum(b.stats(NOW, days=3)["hours"]) == 2
    assert a.stats(NOW, days=3)["top_fans"][0] == {"nickname": "n", "count": 2}
    assert b.stats(NOW)["outcome"]["auto"] == 1 and a.stats(NOW)["outcome"]["auto"] == 0

    assert sorted(r["comment_id"] for r in a.list_comments("todo")) == ["a2", "a3"]
    assert a.count_comments("all") == 3 and b.count_comments("todo") == 0
    assert a.fan_history("老李")["count"] == 1 and b.fan_history("老李")["count"] == 0

    a.bump_overdue(NOW, NOW + 60)
    assert a.get("a1")["send_after"] == NOW + 60 and b.get("b1")["send_after"] == NOW - 1


def test_mark_seen_sent_conditions_hold_on_every_backend(storage):
    """标成已回复的那句条件更新（设计 C1）在每种库、带前缀时都对：原因前缀按字符算（「结果未确认」5 个字）、
    手动忽略要 sent_by 不为空、allow_ignored 为假时不碰手动忽略，而且只改这个号。"""
    a, b = two(storage)

    def put(view, cid, status, reason, sent_by=""):
        assert add(view, cid) is True
        view.set_status(cid, status, reason=reason, sent_by=sent_by, send_after=NOW + 60)

    def mark(view, cid, allow=True):
        return view.mark_seen_sent(cid, sent_at=NOW + 5, sent_by="confirmed", allow_ignored=allow)

    put(a, "u", "failed", "结果未确认：超时", "manual")
    put(b, "u", "failed", "结果未确认：超时", "manual")
    assert mark(a, "u") is True
    row = a.get("u")
    assert (row["status"], row["sent_by"], row["sent_at"], row["reason"], row["send_after"]) == \
        ("sent", "confirmed", NOW + 5, "", None)
    assert b.get("u")["status"] == "failed" and b.get("u")["reason"] == "结果未确认：超时"     # 只改这个号
    assert NOW + 5 in a.sent_times(NOW) and b.sent_times(NOW) == []

    put(a, "exact", "failed", "结果未确认", "manual")           # 正好是前缀那 5 个字
    assert mark(a, "exact") is True
    for cid, reason in (("short", "结果未确"), ("inner", "上次结果未确认：超时"),
                        ("checked", "已核对：微信那边没有这条回复，可以重新发送")):
        put(a, cid, "failed", reason, "manual")
        assert mark(a, cid) is False and a.get(cid)["status"] == "failed", cid

    put(a, "ign", "skipped", "手动忽略", "manual")
    assert mark(a, "ign", allow=False) is False and a.get("ign")["status"] == "skipped"
    assert mark(a, "ign") is True and a.get("ign")["status"] == "sent"
    put(a, "ign0", "skipped", "手动忽略", "")
    put(a, "else", "skipped", "已在别处回复", "manual")
    for cid in ("ign0", "else"):
        assert mark(a, cid) is False and a.get(cid)["status"] == "skipped", cid
    for cid, status in (("sg", "sending"), ("st", "sent"), ("dr", "drafted"), ("fl", "flagged")):
        put(a, cid, status, "结果未确认：x", "auto")
        assert mark(a, cid) is False and a.get(cid)["status"] == status, cid
    assert mark(a, "nope") is False


def test_all_accounts_view_adds_up_every_account(storage):
    a, b = two(storage)
    add(a, "a1", "pending")
    add(a, "a2", "flagged", lead=["wechat"])
    add(b, "b1", "failed")
    add(b, "b2", "sent")
    add(b, "b3", "skipped", reason="自己发的评论")
    b.set_status("b2", "sent", sent_at=NOW - 30, sent_by="auto")
    b.update_snapshot("b2", raw={}, replies=[{"id": "r1"}], like_count=0, followup=True)

    total, sa, sb = storage.summary(NOW), a.summary(NOW), b.summary(NOW)
    assert total["todo"] == sa["todo"] + sb["todo"] == 4
    assert total["status"] == {s: sa["status"][s] + sb["status"][s] for s in store_mod.STATUSES}
    assert total["leads"] == 1 and total["sent_24h"] == 1 and total["followup"] == 1
    assert storage.summary(NOW, account_id=a.account_id) == sa

    rows = storage.list_comments("all")
    assert sorted((r["account_id"], r["comment_id"]) for r in rows) == sorted(
        [(a.account_id, "a1"), (a.account_id, "a2"), (b.account_id, "b1"), (b.account_id, "b2"),
         (b.account_id, "b3")])
    assert all(Store.comment_dict(r)["account_id"] == r["account_id"] for r in rows)
    assert storage.count_comments("all") == 5 and storage.count_comments("todo") == 4
    assert storage.count_comments("todo", account_id=a.account_id) == a.count_comments("todo") == 2
    assert [r["comment_id"] for r in storage.list_comments("todo", account_id=b.account_id)] == \
        [r["comment_id"] for r in b.list_comments("todo")]

    assert sum(storage.stats(NOW, days=3)["hours"]) == 4              # 自己发的那条不算
    assert storage.stats(NOW, account_id=b.account_id) == b.stats(NOW)

    a.upsert_post("e", title="A 的作品", **POST)
    b.upsert_post("e", title="B 的作品", **POST)
    by_account = {p["account_id"]: p for p in storage.posts()}
    assert by_account[a.account_id]["seen_comments"] == 2 and by_account[b.account_id]["seen_comments"] == 3
    assert storage.posts(account_id=a.account_id) == a.posts()

    a.log("info", "A 的事件", NOW)
    b.log("warn", "B 的事件", NOW + 1)
    storage.log("info", "全局事件", NOW + 2)
    assert [e["message"] for e in storage.events()] == ["全局事件", "B 的事件", "A 的事件"]
    assert [e["message"] for e in a.events()] == ["A 的事件"]
    assert [(e["message"], e["account_id"]) for e in storage.events(account_id=b.account_id)] == \
        [("B 的事件", b.account_id)]


def test_rules_shared_by_platform_and_rules_for_one_account(storage):
    a, b = two(storage)
    shared = a.rule_add(["价格"], ["看置顶"], "ai", now=NOW, shared=True)
    mine = a.rule_add(["地址"], ["杭州"], "exact", now=NOW)
    assert [r["id"] for r in a.rules()] == [shared, mine]
    assert [r["id"] for r in b.rules()] == [shared]
    assert [r["id"] for r in b.rules(enabled_only=True)] == [shared]

    # B 看不到也动不了 A 专属的规则
    assert b.rule_update(mine, enabled=False) is False and b.rule_update(mine) is False
    assert b.rule_delete(mine) is False
    b.rule_hit(mine)
    assert a.rules()[1]["hits"] == 0 and a.rules()[1]["enabled"] is True
    # 共用规则两边都能用
    b.rule_hit(shared)
    assert a.rules()[0]["hits"] == 1

    q_shared = a.quick_add("感谢支持", shared=True)
    q_mine = a.quick_add("只给A", now=NOW)
    assert [q["text"] for q in a.quick_replies()] == ["感谢支持", "只给A"]
    assert [q["text"] for q in b.quick_replies()] == ["感谢支持"]
    assert b.quick_delete(q_mine) is False and a.quick_delete(q_mine) is True
    assert [q["id"] for q in b.quick_replies()] == [q_shared]

    # 别的平台的号看不到视频号的共用规则和话术
    dy_id, _ = storage.upsert_account("douyin", "dy_1", "抖音号", "", NOW)
    dy = storage.view(dy_id)
    assert dy.platform == "douyin" and dy.rules() == [] and dy.quick_replies() == []
    assert dy.rule_delete(shared) is False


def test_upsert_account_updates_instead_of_duplicating(storage):
    aid, created = storage.upsert_account("channels", "v2_x@finder", "旧名", "https://a/1.png", NOW)
    assert created is True
    assert storage.upsert_account("channels", "v2_x@finder", "新名", "https://a/2.png", NOW + 5) == (aid, False)
    acct = storage.get_account(aid)
    assert (acct["platform"], acct["uid"], acct["nickname"], acct["avatar"], acct["status"]) == \
        ("channels", "v2_x@finder", "新名", "https://a/2.png", "active")
    assert (acct["created_at"], acct["updated_at"], acct["lease_until"]) == (NOW, NOW + 5, 0)
    assert "session_blob" not in acct                               # 会话密文不随账号资料带出去
    assert [x["id"] for x in storage.list_accounts()] == [aid]

    storage.set_account_status(aid, "unbound")
    assert storage.list_accounts() == []
    assert [x["id"] for x in storage.list_accounts(include_unbound=True)] == [aid]
    assert storage.upsert_account("channels", "v2_x@finder", "新名", "", NOW + 9) == (aid, False)
    assert storage.get_account(aid)["status"] == "active"           # 解绑后重新绑定：回到在线

    storage.set_account_status(aid, "login_required")
    storage.upsert_account("channels", "v2_x@finder", "新名", "", NOW + 10)
    assert storage.get_account(aid)["status"] == "login_required"   # 只有 unbound 会被改回 active

    other, created = storage.upsert_account("douyin", "v2_x@finder", "抖音同名", "", NOW)
    assert created is True and other != aid
    assert storage.get_account(987654) is None
    with pytest.raises(ValueError):
        storage.set_account_status(aid, "deleted")
    with pytest.raises(ValueError):
        storage.upsert_account("weibo", "u", "", "", NOW)
    with pytest.raises(StorageError):
        storage.view(987654)


def test_settings_scopes_do_not_leak(storage):
    a, b = two(storage)
    a.set_setting("paused", True)
    assert a.get_setting("paused", False) is True
    assert b.get_setting("paused", False) is False
    assert storage.get_setting(f"account:{a.account_id}", "paused") is True
    assert storage.get_setting(f"account:{b.account_id}", "paused", "没设") == "没设"

    storage.set_setting("global", "overrides", {"reply": {"mode": "auto"}})
    storage.set_setting("global", "overrides", {"reply": {"mode": "delay"}})     # 第二次是更新
    storage.set_setting("platform:channels", "persona", "运营者本人口吻")
    assert storage.get_setting("global", "overrides") == {"reply": {"mode": "delay"}}
    assert storage.get_setting("platform:channels", "persona") == "运营者本人口吻"
    assert a.get_setting("overrides", {}) == {}                    # 视图只读自己的作用域
    b.set_setting("overrides", {"reply": {"persona": "中文"}})
    assert b.get_setting("overrides") == {"reply": {"persona": "中文"}}
    assert storage.get_setting("global", "paused", None) is None


def test_search_treats_wildcards_as_plain_text(storage):
    a, _ = two(storage)
    for cid, content in (("1", "100%满意"), ("2", "100分"), ("3", "a_b"), ("4", "axb"), ("5", "感叹!号"),
                         ("6", "Hello Kyle")):
        add(a, cid, content=content)
    ids = lambda q: sorted(r["comment_id"] for r in a.list_comments("all", q))
    assert ids("100%") == ["1"]
    assert ids("a_b") == ["3"]
    assert ids("!") == ["5"]
    assert ids("kyle") == ["6"]                                     # 和 SQLite 一样：英文字母不分大小写
    assert a.count_comments("all", "100%") == 1


def test_old_records_are_pruned_per_account(storage, monkeypatch):
    monkeypatch.setattr(store_mod, "MAX_EVENTS", 5)
    monkeypatch.setattr(store_mod, "MAX_EXAMPLES", 3)
    a, b = two(storage)
    b.log("info", "B1", NOW)
    storage.log("info", "全局", NOW)
    for i in range(8):
        a.log("info", f"A{i}", NOW + i)
    assert [e["message"] for e in a.events(100)] == ["A7", "A6", "A5", "A4", "A3"]
    assert [e["message"] for e in b.events(100)] == ["B1"]          # A 记得多，不会挤掉 B 的
    assert "全局" in [e["message"] for e in storage.events(100)]

    b.example_add("评论", "B 的范例", None, now=NOW)
    for i in range(5):
        a.example_add(f"评论{i}", f"回复{i}", f"c{i}", now=NOW + i)
    assert [e["reply"] for e in a.examples(10)] == ["回复4", "回复3", "回复2"]
    assert [e["reply"] for e in b.examples(10)] == ["B 的范例"]


# ---- 平台使用者、账号擁有者、按使用者分层的设置 ----

OWNED = "这个账号已被其他用户绑定，如需转移请联系管理员"


def users(storage, *names):
    return [storage.create_user(n, "{}", "", "member", NOW) for n in names]


def test_member_sees_only_own_accounts(storage):
    ua, ub = users(storage, "alice", "bob")
    a1, _ = storage.upsert_account("channels", "a1", "A1", "", NOW, owner_id=ua)
    a2, _ = storage.upsert_account("channels", "a2", "A2", "", NOW, owner_id=ua)
    b1, _ = storage.upsert_account("channels", "b1", "B1", "", NOW, owner_id=ub)
    storage.set_account_status(a2, "unbound")
    assert [x["id"] for x in storage.list_accounts(owner_id=ua)] == [a1]
    assert [x["id"] for x in storage.list_accounts(include_unbound=True, owner_id=ua)] == [a1, a2]
    assert [x["id"] for x in storage.list_accounts(owner_id=ub)] == [b1]
    assert [x["id"] for x in storage.list_accounts()] == [a1, b1]
    assert storage.get_account(a1)["owner_id"] == ua and storage.find_account("channels", "b1")["owner_id"] == ub
    assert {u["username"]: u["accounts"] for u in storage.list_users()} == {"alice": 1, "bob": 1}  # 解绑的不算

    va, va2, vb = storage.view(a1), storage.view(a2), storage.view(b1)
    add(va, "c1", "flagged")
    add(va2, "c2", "pending")
    add(vb, "c3", "pending", lead=["phone"])
    va.upsert_post("e", title="A 的作品", **POST)
    vb.upsert_post("e", title="B 的作品", **POST)
    va.log("info", "A 的事件", NOW)
    vb.log("info", "B 的事件", NOW + 1)
    storage.log("info", "系统事件", NOW + 2)

    mine = [a1, a2]
    assert sorted(r["comment_id"] for r in storage.list_comments("all", account_id=mine)) == ["c1", "c2"]
    assert [r["comment_id"] for r in storage.list_comments("all", account_id=[b1])] == ["c3"]
    assert storage.count_comments("all", account_id=mine) == 2
    summary = storage.summary(NOW, account_id=mine)
    assert (summary["todo"], summary["leads"]) == (2, 0)
    assert sum(storage.stats(NOW, days=3, account_id=mine)["hours"]) == 2
    assert [p["title"] for p in storage.posts(account_id=mine)] == ["A 的作品"]
    assert [e["message"] for e in storage.events(account_id=mine)] == ["A 的事件"]   # 清单不含系统事件
    assert [e["message"] for e in storage.events(account_id=[a1, b1])] == ["B 的事件", "A 的事件"]

    # 空清单＝什么都没有，不是全部
    assert storage.list_comments("all", account_id=[]) == []
    assert storage.count_comments("all", account_id=[]) == 0
    assert storage.counts(account_id=[]) == {}
    empty = storage.summary(NOW, account_id=[])
    assert empty["todo"] == 0 and sum(empty["status"].values()) == 0 and empty["leads"] == 0
    stats = storage.stats(NOW, account_id=[])
    assert sum(stats["hours"]) == 0 and stats["outcome"]["total"] == 0 and stats["top_fans"] == []
    assert storage.posts(account_id=[]) == [] and storage.events(account_id=[]) == []

    # None 仍然是全部（含系统事件）
    assert storage.count_comments("all") == 3 and len(storage.posts()) == 2
    assert [e["message"] for e in storage.events()] == ["系统事件", "B 的事件", "A 的事件"]


def test_binding_an_account_owned_by_someone_else_is_refused(storage):
    ua, ub = users(storage, "alice", "bob")
    aid, created = storage.upsert_account("channels", "v2_x", "原名", "https://a/1.png", NOW, owner_id=ua)
    assert created is True
    before = storage.get_account(aid)
    with pytest.raises(OwnershipError) as info:
        storage.upsert_account("channels", "v2_x", "改名", "https://a/2.png", NOW + 5, owner_id=ub)
    assert str(info.value) == OWNED and isinstance(info.value, StorageError)
    assert storage.get_account(aid) == before                       # 什么都没改

    storage.set_account_status(aid, "login_required")               # 需要重新扫码也还算绑定中
    with pytest.raises(OwnershipError):
        storage.upsert_account("channels", "v2_x", "改名", "", NOW + 6, owner_id=ub)
    assert storage.get_account(aid)["owner_id"] == ua

    # 擁有者自己重新登录：照常更新
    assert storage.upsert_account("channels", "v2_x", "新名", "", NOW + 9, owner_id=ua) == (aid, False)
    acct = storage.get_account(aid)
    assert (acct["nickname"], acct["owner_id"], acct["updated_at"]) == ("新名", ua, NOW + 9)
    # 不带使用者（旧的单账号模式）：不检查，也不改擁有者
    assert storage.upsert_account("channels", "v2_x", "又改", "", NOW + 10) == (aid, False)
    assert (storage.get_account(aid)["nickname"], storage.get_account(aid)["owner_id"]) == ("又改", ua)

    # 管理员转移之后，原擁有者反过来被拒绝
    assert storage.set_account_owner(aid, ub) is True
    with pytest.raises(OwnershipError):
        storage.upsert_account("channels", "v2_x", "A 又扫了", "", NOW + 11, owner_id=ua)
    assert storage.get_account(aid)["owner_id"] == ub
    assert storage.set_account_owner(987654, ua) is False
    with pytest.raises(StorageError, match="找不到这个用户"):        # 转给不存在的使用者：拒绝，不改
        storage.set_account_owner(aid, 987654)
    assert storage.get_account(aid)["owner_id"] == ub


def test_unbound_account_can_be_claimed_by_a_new_user(storage):
    ua, ub = users(storage, "alice", "bob")
    aid, _ = storage.upsert_account("channels", "v2_x", "号", "", NOW, owner_id=ua)
    add(storage.view(aid), "1001", "sent")
    storage.set_account_status(aid, "unbound")
    assert storage.upsert_account("channels", "v2_x", "号", "", NOW + 5, owner_id=ub) == (aid, False)
    acct = storage.get_account(aid)
    assert (acct["owner_id"], acct["status"]) == (ub, "active")
    assert storage.view(aid).has("1001")                            # 历史跟着号走
    assert storage.list_accounts(owner_id=ua) == []
    assert [x["id"] for x in storage.list_accounts(owner_id=ub)] == [aid]

    # 没有擁有者的旧号：第一个绑定的人拿走
    old, _ = storage.upsert_account("channels", "legacy", "旧号", "", NOW)
    assert storage.get_account(old)["owner_id"] is None
    storage.upsert_account("channels", "legacy", "旧号", "", NOW + 1, owner_id=ua)
    assert storage.get_account(old)["owner_id"] == ua
    # 新号直接归绑定的人
    new, created = storage.upsert_account("douyin", "dy_1", "抖音号", "", NOW, owner_id=ub)
    assert created is True and storage.get_account(new)["owner_id"] == ub


def test_shared_rules_are_per_owner(storage):
    ua, ub = users(storage, "alice", "bob")

    def acct(platform, uid, owner):
        return storage.view(storage.upsert_account(platform, uid, "", "", NOW, owner_id=owner)[0])

    a1, a2, b1 = acct("channels", "a1", ua), acct("channels", "a2", ua), acct("channels", "b1", ub)
    free, a_dy = acct("channels", "free", None), acct("douyin", "a_dy", ua)

    shared = a1.rule_add(["价格"], ["看置顶"], now=NOW, shared=True)
    own = a1.rule_add(["地址"], ["杭州"], now=NOW)
    legacy = free.rule_add(["旧"], ["没有擁有者的共用"], now=NOW, shared=True)
    assert [r["id"] for r in a1.rules()] == [shared, own]
    assert [r["id"] for r in a2.rules()] == [shared]                # 同一个人的另一个号看得到
    assert b1.rules() == [] and a_dy.rules() == []                  # 别人的号、别的平台看不到
    assert [r["id"] for r in free.rules()] == [legacy]              # 没有擁有者的号只看没有擁有者的共用规则
    assert storage.db.scalar(f"SELECT owner_id FROM {storage.db.t('rules')} WHERE id = ?", (shared,)) == ua

    assert b1.rule_update(shared, enabled=False) is False and b1.rule_update(shared) is False
    assert b1.rule_delete(shared) is False
    b1.rule_hit(shared)
    assert (a1.rules()[0]["hits"], a1.rules()[0]["enabled"]) == (0, True)

    q = a1.quick_add("A 的话术", now=NOW, shared=True)
    assert [x["id"] for x in a2.quick_replies()] == [q]
    assert b1.quick_replies() == [] and free.quick_replies() == []
    assert b1.quick_delete(q) is False

    # 号转给 B 以后，已开着的视图看到的共用规则也跟着换成 B 的
    storage.set_account_owner(a2.account_id, ub)
    b_shared = b1.rule_add(["B"], ["B 的共用"], now=NOW, shared=True)
    assert [r["id"] for r in a2.rules()] == [b_shared] and a2.quick_replies() == []


def test_effective_config_layers_user_platform_account(storage):
    (ua,) = users(storage, "alice")
    ch, _ = storage.upsert_account("channels", "ch", "", "", NOW, owner_id=ua)
    dy, _ = storage.upsert_account("douyin", "dy", "", "", NOW, owner_id=ua)
    free, _ = storage.upsert_account("channels", "free", "", "", NOW)
    file_cfg = {"reply": {"mode": "review", "max_chars": 60, "persona": "配置文件里的人设"},
                "limits": {"per_hour": 20}}

    cfg = storage.effective_config(file_cfg, ch)
    assert cfg["reply"]["persona"] == "配置文件里的人设"                # 视频号没设人设：用配置文件的
    assert storage.effective_config(file_cfg, dy)["reply"]["persona"] == C.DEFAULT_PERSONAS["douyin"]
    assert cfg["reply"]["max_chars"] == 60 and cfg["sync"] == C.DEFAULTS["sync"]

    storage.set_setting(f"user:{ua}", "overrides", {"reply": {"max_chars": 80, "mode": "delay"},
                                                    "limits": {"per_hour": 30}})
    storage.set_setting(f"user:{ua}:platform:channels", "overrides", {"reply": {"max_chars": 90}})
    storage.set_setting(f"user:{ua}:platform:channels", "persona", "我的视频号人设")
    storage.set_setting("global", "overrides", {"reply": {"max_chars": 10}})   # 旧作用域不再参与
    ch_cfg, dy_cfg = storage.effective_config(file_cfg, ch), storage.effective_config(file_cfg, dy)
    assert (ch_cfg["reply"]["max_chars"], ch_cfg["reply"]["persona"]) == (90, "我的视频号人设")
    assert (dy_cfg["reply"]["max_chars"], dy_cfg["reply"]["persona"]) == (80, C.DEFAULT_PERSONAS["douyin"])
    assert ch_cfg["reply"]["mode"] == "delay" and dy_cfg["reply"]["mode"] == "review"   # 抖音的平台级默认是审核后发
    assert ch_cfg["limits"]["per_hour"] == 30

    storage.set_setting(f"account:{ch}", "overrides", {"reply": {"max_chars": 100, "persona": "这个号专属"}})
    ch_cfg = storage.effective_config(file_cfg, ch)
    assert (ch_cfg["reply"]["max_chars"], ch_cfg["reply"]["persona"], ch_cfg["reply"]["mode"]) == \
        (100, "这个号专属", "delay")
    assert storage.effective_config(file_cfg, dy)["reply"]["max_chars"] == 80

    # 没有擁有者的号：跳过使用者层
    storage.set_setting(f"account:{free}", "overrides", {"limits": {"per_hour": 5}})
    free_cfg = storage.effective_config(file_cfg, free)
    assert (free_cfg["reply"]["max_chars"], free_cfg["reply"]["mode"], free_cfg["reply"]["persona"]) == \
        (60, "review", "配置文件里的人设")
    assert free_cfg["limits"]["per_hour"] == 5

    # 「我的默认设置」：同样的规则，没有账号层
    mine = storage.user_config(file_cfg, ua)
    assert (mine["reply"]["max_chars"], mine["reply"]["persona"]) == (90, "我的视频号人设")
    mine_dy = storage.user_config(file_cfg, ua, "douyin")
    assert (mine_dy["reply"]["max_chars"], mine_dy["reply"]["persona"]) == (80, C.DEFAULT_PERSONAS["douyin"])
    assert file_cfg["reply"]["max_chars"] == 60                      # 不改动传入的配置
    with pytest.raises(StorageError):
        storage.effective_config(file_cfg, 987654)
    with pytest.raises(ValueError):
        storage.user_config(file_cfg, ua, "weibo")


def test_channels_falls_back_to_config_toml_persona(storage):
    (ua,) = users(storage, "alice")
    ch, _ = storage.upsert_account("channels", "ch", "", "", NOW, owner_id=ua)
    dy, _ = storage.upsert_account("douyin", "dy", "", "", NOW, owner_id=ua)
    free, _ = storage.upsert_account("channels", "free", "", "", NOW)
    file_cfg = {"reply": {"persona": "配置文件里的人设"}}
    persona = lambda aid, cfg=file_cfg: storage.effective_config(cfg, aid)["reply"]["persona"]  # noqa: E731

    assert persona(ch) == persona(free) == "配置文件里的人设"
    assert storage.user_config(file_cfg, ua)["reply"]["persona"] == "配置文件里的人设"
    assert persona(dy) == C.DEFAULT_PERSONAS["douyin"]              # 别的平台不用视频号的配置
    assert persona(ch, {}) == C.DEFAULT_PERSONAS["channels"]        # 配置文件也没写：内置默认

    storage.set_setting(f"user:{ua}:platform:channels", "persona", "我的视频号人设")
    assert persona(ch) == "我的视频号人设" and persona(free) == "配置文件里的人设"
    storage.set_setting(f"account:{ch}", "overrides", {"reply": {"persona": "这个号专属"}})
    assert persona(ch) == "这个号专属"


def test_user_layer_persona_is_ignored(storage):
    (ua,) = users(storage, "alice")
    ch, _ = storage.upsert_account("channels", "ch", "", "", NOW, owner_id=ua)
    dy, _ = storage.upsert_account("douyin", "dy", "", "", NOW, owner_id=ua)
    storage.set_setting(f"user:{ua}", "overrides", {"reply": {"persona": "用户层的人设", "max_chars": 77}})
    file_cfg = {"reply": {"persona": "配置文件里的人设"}}

    ch_cfg, dy_cfg = storage.effective_config(file_cfg, ch), storage.effective_config(file_cfg, dy)
    assert (ch_cfg["reply"]["persona"], ch_cfg["reply"]["max_chars"]) == ("配置文件里的人设", 77)
    assert (dy_cfg["reply"]["persona"], dy_cfg["reply"]["max_chars"]) == (C.DEFAULT_PERSONAS["douyin"], 77)
    mine = storage.user_config(file_cfg, ua, "douyin")
    assert (mine["reply"]["persona"], mine["reply"]["max_chars"]) == (C.DEFAULT_PERSONAS["douyin"], 77)
    assert storage.get_setting(f"user:{ua}", "overrides")["reply"]["persona"] == "用户层的人设"   # 存的值不动


def test_effective_config_fixes_max_delay_below_min(storage):
    (ua,) = users(storage, "alice")
    aid, _ = storage.upsert_account("channels", "ch", "", "", NOW, owner_id=ua)
    file_cfg = {"limits": {"min_delay_sec": 20, "max_delay_sec": 60}}
    assert storage.effective_config(file_cfg, aid)["limits"]["max_delay_sec"] == 60   # 本来就对：不动

    storage.set_setting(f"user:{ua}", "overrides", {"limits": {"min_delay_sec": 120}})   # 单看这一层是合法的
    limits = storage.effective_config(file_cfg, aid)["limits"]
    assert (limits["min_delay_sec"], limits["max_delay_sec"]) == (120, 120)
    assert storage.user_config(file_cfg, ua)["limits"]["max_delay_sec"] == 120

    storage.set_setting(f"user:{ua}", "overrides", {})
    storage.set_setting(f"account:{aid}", "overrides", {"limits": {"max_delay_sec": 5}})
    limits = storage.effective_config(file_cfg, aid)["limits"]
    assert (limits["min_delay_sec"], limits["max_delay_sec"]) == (20, 20)
    C.check_consistency(storage.effective_config(file_cfg, aid))


def test_user_scopes_are_accepted_and_checked(storage):
    storage.set_setting("user:7", "overrides", {"reply": {"mode": "auto"}})
    storage.set_setting("user:7:platform:douyin", "persona", "抖音口吻")
    assert storage.get_setting("user:7", "overrides") == {"reply": {"mode": "auto"}}
    assert storage.get_setting("user:7:platform:douyin", "persona") == "抖音口吻"
    for bad in ("user:", "user:x", "user:7:platform:weibo", "user:7:platform:", "users:7", "user:7:account:1"):
        with pytest.raises(ValueError):
            storage.set_setting(bad, "overrides", {})


def test_storage_accepts_every_configured_platform(storage):
    """平台清单只有一份（config.PLATFORMS）：那里有的平台，数据层都收。"""
    (ua,) = users(storage, "alice")
    assert tuple(store_mod.PLATFORMS) == tuple(C.PLATFORMS)
    for platform in C.PLATFORMS:
        aid, created = storage.upsert_account(platform, f"{platform}_1", "号", "", NOW, owner_id=ua)
        assert created is True and storage.get_account(aid)["platform"] == platform
        storage.set_setting(f"user:{ua}:platform:{platform}", "persona", f"{platform} 的人设")
        assert storage.effective_config({}, aid)["reply"]["persona"] == f"{platform} 的人设"
        assert storage.user_config({}, ua, platform)["reply"]["persona"] == f"{platform} 的人设"
    assert len(storage.list_accounts(owner_id=ua)) == len(C.PLATFORMS)
    with pytest.raises(ValueError, match="未知的平台"):
        storage.upsert_account("weibo", "w1", "", "", NOW)
    with pytest.raises(ValueError):
        storage.set_setting("user:7:platform:weibo", "persona", "x")
    with pytest.raises(ValueError):
        storage.user_config({}, ua, "weibo")


# ---- 只跑 SQLite 的部分：兼容建构子与旧版文件 ----

OLD_SCHEMA = """
CREATE TABLE comments (
    comment_id TEXT PRIMARY KEY, export_id TEXT NOT NULL, video_title TEXT NOT NULL DEFAULT '',
    nickname TEXT NOT NULL DEFAULT '', content TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', draft TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '{}', seen_at INTEGER NOT NULL DEFAULT 0, sent_at INTEGER,
    send_after INTEGER, edited INTEGER NOT NULL DEFAULT 0, ai_draft TEXT NOT NULL DEFAULT '',
    lead TEXT NOT NULL DEFAULT '');
CREATE TABLE posts (export_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '');
CREATE TABLE rules (id INTEGER PRIMARY KEY AUTOINCREMENT, keywords TEXT NOT NULL, answers TEXT NOT NULL);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, level TEXT NOT NULL,
    message TEXT NOT NULL);
"""


def test_old_single_account_file_asks_for_migration(tmp_path):
    p = tmp_path / "comments.db"
    con = sqlite3.connect(p)
    con.executescript(OLD_SCHEMA)
    con.execute("INSERT INTO comments (comment_id, export_id, status) VALUES ('c1', 'e', 'sent')")
    con.commit()
    con.close()

    with pytest.raises(StorageError, match="sph-reply migrate") as info:
        Store(p)
    assert isinstance(info.value, DatabaseError)                    # 数据层对外只有一族例外
    with pytest.raises(StorageError, match="旧版数据文件"):
        Storage.sqlite(p)

    con = sqlite3.connect(p)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    rows = con.execute("SELECT comment_id, status FROM comments").fetchall()
    con.close()
    assert tables == {"comments", "posts", "rules", "settings", "events", "sqlite_sequence"}  # 旧文件原样不动
    assert rows == [("c1", "sent")]
    p.unlink()                                                      # 连接已关闭，文件可以删


def test_store_constructor_still_works_with_a_default_account(tmp_path):
    s = Store()
    acct = s.storage.get_account(s.account_id)
    assert (s.platform, acct["platform"], acct["uid"], acct["nickname"]) == ("channels", "channels", "local", "")
    add(s, "1001")
    assert s.comment_dict(s.get_full("1001"))["account_id"] == s.account_id

    p = tmp_path / "data" / "x.db"
    first = Store(p)
    add(first, "1001")
    second = Store(p)                                               # 再打开同一个文件：还是同一个默认账号
    assert second.account_id == first.account_id and second.has("1001")
    assert len(second.storage.list_accounts()) == 1


#  建出来的表（还没有 owner_id，也没有使用者相关的表）
TASK2_SCHEMA = """
CREATE TABLE accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, platform TEXT NOT NULL, uid TEXT NOT NULL,
    nickname TEXT NOT NULL DEFAULT '', avatar TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
    session_blob TEXT, session_saved_at INTEGER, worker_id TEXT, lease_until INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL DEFAULT 0, UNIQUE (platform, uid));
CREATE TABLE rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT, platform TEXT NOT NULL DEFAULT 'channels', account_id INTEGER,
    keywords TEXT NOT NULL, answers TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'ai',
    enabled INTEGER NOT NULL DEFAULT 1, hits INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL DEFAULT 0);
CREATE INDEX idx_rules_owner ON rules(platform, account_id);
CREATE TABLE quick_replies (
    id INTEGER PRIMARY KEY AUTOINCREMENT, platform TEXT NOT NULL DEFAULT 'channels', account_id INTEGER,
    text TEXT NOT NULL, uses INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL DEFAULT 0);
CREATE INDEX idx_quick_owner ON quick_replies(platform, account_id);
CREATE TABLE settings (scope TEXT NOT NULL, name TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (scope, name));
INSERT INTO accounts (platform, uid, nickname, status, created_at, updated_at)
    VALUES ('channels', 'v2_old@finder', '老号', 'active', 1, 1);
INSERT INTO rules (platform, account_id, keywords, answers) VALUES ('channels', NULL, '["价格"]', '["看置顶"]');
INSERT INTO quick_replies (platform, account_id, text) VALUES ('channels', NULL, '感谢支持');
INSERT INTO settings (scope, name, value) VALUES ('account:1', 'paused', 'true');
"""


def test_schema_upgrade_adds_owner_columns_to_a_task2_database(tmp_path):
    p = tmp_path / "task2.db"
    con = sqlite3.connect(p)
    con.executescript(TASK2_SCHEMA)
    con.commit()
    con.close()

    for _ in range(2):                                              # 第二次打开：已经补过，照样能开
        st = Storage.sqlite(p)
        cols = {t: {r["name"] for r in st.db.all(f"PRAGMA table_info({t})")}
                for t in ("accounts", "rules", "quick_replies", "users", "invites", "invite_uses", "user_sessions")}
        indexes = {r["name"] for r in st.db.all("SELECT name FROM sqlite_master WHERE type = 'index'")}
        acct = st.find_account("channels", "v2_old@finder")
        view = st.view(acct["id"])
        assert all("owner_id" in cols[t] for t in ("accounts", "rules", "quick_replies"))
        assert {"username", "password_hash", "role", "status", "last_login_at"} <= cols["users"]
        assert {"code", "revoked", "expires_at", "max_uses", "use_count"} <= cols["invites"]
        assert {"code", "user_id", "used_at"} <= cols["invite_uses"]
        assert {"token_hash", "user_id", "expires_at", "last_seen"} <= cols["user_sessions"]
        assert {"idx_accounts_owner", "idx_user_sessions_user"} <= indexes
        assert (acct["nickname"], acct["owner_id"]) == ("老号", None)   # 资料还在
        assert [r["keywords"] for r in view.rules()] == [["价格"]]
        assert [q["text"] for q in view.quick_replies()] == ["感谢支持"]
        assert view.get_setting("paused") is True
        st.close()

    st = Storage.sqlite(p)
    (uid,) = users(st, "alice")
    st.upsert_account("channels", "v2_old@finder", "老号", "", NOW, owner_id=uid)
    assert st.find_account("channels", "v2_old@finder")["owner_id"] == uid
    st.close()


#  第一版的邀请码表：一个码只能用一次（记在 used_by），expires_at 不能是 NULL
TASK11_V1_INVITES = """
CREATE TABLE invites (
    code TEXT PRIMARY KEY, note TEXT NOT NULL DEFAULT '', created_by INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL DEFAULT 0, expires_at INTEGER NOT NULL DEFAULT 0, used_by INTEGER,
    used_at INTEGER, revoked INTEGER NOT NULL DEFAULT 0);
INSERT INTO invites (code, created_by, created_at, expires_at, used_by, used_at)
    VALUES ('USEDUSEDUSED', 1, 1, 9999999999, 1, 5);
INSERT INTO invites (code, created_by, created_at, expires_at) VALUES ('FREEFREEFREE', 1, 1, 9999999999);
INSERT INTO invites (code, created_by, created_at, expires_at, used_by, used_at)
    VALUES ('STUCKSTUCKST', 1, 1, 9999999999, 0, 5);
"""


def test_schema_upgrade_keeps_old_invites_single_use(tmp_path):
    p = tmp_path / "t11v1.db"
    con = sqlite3.connect(p)
    con.executescript(TASK11_V1_INVITES)
    con.commit()
    con.close()

    for _ in range(2):                                              # 第二次打开：已经升级过，照样能开
        st = Storage.sqlite(p)
        info = {r["name"]: r for r in st.db.all("PRAGMA table_info(invites)")}
        assert {"max_uses", "use_count"} <= set(info) and info["expires_at"]["notnull"] == 0
        assert st.db.all("PRAGMA table_info(invites_v1)") == []    # 搬家用的旧表已经删掉
        got = {i["code"]: (i["max_uses"], i["use_count"], i["expires_at"]) for i in st.list_invites()}
        assert got == {"USEDUSEDUSED": (1, 1, 9999999999), "FREEFREEFREE": (1, 0, 9999999999),
                       "STUCKSTUCKST": (1, 1, 9999999999)}
        st.close()

    st = Storage.sqlite(p)
    (uid,) = users(st, "alice")                                     # id 1：就是旧资料里的 used_by
    assert st.get_invite("USEDUSEDUSED")["used_by_names"] == ["alice"]
    assert st.claim_invite("USEDUSEDUSED", NOW) is False and st.claim_invite("STUCKSTUCKST", NOW) is False
    assert st.claim_invite("FREEFREEFREE", NOW) is True and st.claim_invite("FREEFREEFREE", NOW) is False
    st.create_invite("FOREVER-0", "", uid, NOW, None, max_uses=None)       # 升级后可以存「永不过期」
    assert (st.get_invite("FOREVER-0")["expires_at"], st.get_invite("FOREVER-0")["max_uses"]) == (None, None)
    st.close()


class _FakeMysql(db_mod.Database):
    """只记录 SQL 的假 MySQL：用来看升级时送出的语句（不连任何服务器）。"""

    dialect = "mysql"

    def __init__(self, columns, expires_nullable="YES", indexes=None):
        self.columns = columns
        self.expires_nullable = expires_nullable
        self.indexes = indexes or {}                                # 表名 → 已有的索引名
        self.sent = []

    def execute(self, sql, params=()):
        db_mod._prepare(sql, params)                                # 占位符个数要对得上
        self.sent.append(sql)
        return 0

    def all(self, sql, params=()):
        db_mod._prepare(sql, params)
        if "IS_NULLABLE" in sql:
            return [{"n": self.expires_nullable}]
        if "information_schema.COLUMNS" in sql:
            return [{"t": t, "c": c} for t in params if t in self.columns for c in self.columns[t]]
        if "information_schema.STATISTICS" in sql:                  # 表上已有的索引
            return [{"i": i} for i in self.indexes.get(params[0], ())]
        return []

    def close(self):
        pass


INVITES_V1 = {"code", "note", "created_by", "created_at", "expires_at", "used_by", "used_at", "revoked"}
INVITES_NOW = {"code", "note", "created_by", "created_at", "expires_at", "revoked", "max_uses", "use_count"}


def test_mysql_schema_upgrade_adds_missing_columns_with_alter_table():
    old = {"accounts": {"id", "platform", "uid", "status"}, "rules": {"id", "platform", "account_id"},
           "quick_replies": {"id", "platform", "account_id"}, "invites": INVITES_V1}
    fake = _FakeMysql(old, expires_nullable="NO")
    schema.create_all(fake)
    alters = [s for s in fake.sent if s.startswith("ALTER")]
    assert alters == [
        "ALTER TABLE accounts ADD COLUMN owner_id INT NULL, ADD KEY idx_accounts_owner (owner_id)",
        "ALTER TABLE accounts ADD COLUMN attention VARCHAR(255) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE accounts ADD COLUMN invalid_reason VARCHAR(255) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE accounts ADD COLUMN last_checked_at BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE accounts ADD COLUMN last_synced_at BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE accounts ADD COLUMN remark VARCHAR(191) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE accounts ADD COLUMN group_id INT NULL, ADD KEY idx_accounts_group (group_id)",
        "ALTER TABLE rules ADD COLUMN owner_id INT NULL",
        "ALTER TABLE quick_replies ADD COLUMN owner_id INT NULL",
        "ALTER TABLE invites ADD COLUMN max_uses INT NULL DEFAULT 1",
        "ALTER TABLE invites ADD COLUMN use_count INT NOT NULL DEFAULT 0",
        "ALTER TABLE helpers ADD COLUMN auto_enabled TINYINT NOT NULL DEFAULT 0",
        "ALTER TABLE helpers ADD COLUMN wechat_running TINYINT NOT NULL DEFAULT 0",
        "ALTER TABLE helpers ADD COLUMN wechat_version VARCHAR(40) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE helpers ADD COLUMN self_username VARCHAR(191) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE helpers ADD COLUMN cert_trusted TINYINT NOT NULL DEFAULT -1",
        "ALTER TABLE helpers ADD COLUMN comment_ready TINYINT NOT NULL DEFAULT -1",
        "ALTER TABLE helpers ADD COLUMN material_cap TINYINT NOT NULL DEFAULT 0",
        "ALTER TABLE helpers ADD COLUMN material_hour BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE helpers ADD COLUMN material_count INT NOT NULL DEFAULT 0",
        "ALTER TABLE blog_videos ADD COLUMN material_status VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'wait'",
        "ALTER TABLE blog_videos ADD COLUMN material_used VARCHAR(64) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE blog_videos ADD COLUMN material_note VARCHAR(255) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE blog_videos ADD COLUMN summary TEXT CHARACTER SET utf8mb4 NULL",
        "ALTER TABLE blog_videos ADD COLUMN hot_comments TEXT CHARACTER SET utf8mb4 NULL",
        "ALTER TABLE blog_videos ADD COLUMN material_at BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE blog_videos ADD COLUMN material_tries INT NOT NULL DEFAULT 0",
        "ALTER TABLE helpers ADD COLUMN install_dir VARCHAR(260) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        # 立即发送的时间、博主主页旧视频评论多少条（scan-backlog-contract）
        "ALTER TABLE blog_comments ADD COLUMN send_now_at BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE bloggers ADD COLUMN backlog INT NOT NULL DEFAULT 20",
        "ALTER TABLE bloggers ADD COLUMN backlog_done TINYINT NOT NULL DEFAULT 0",
        "ALTER TABLE helpers ADD COLUMN last_claim_at BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE helpers ADD COLUMN reread_done TINYINT NOT NULL DEFAULT 0",
        "ALTER TABLE blog_videos ADD COLUMN reply_candidates TEXT CHARACTER SET utf8mb4 NULL",
        "ALTER TABLE blog_comments ADD COLUMN kind VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'comment'",
        "ALTER TABLE blog_comments ADD COLUMN reply_comment_id VARCHAR(128) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE blog_comments ADD COLUMN reply_nickname VARCHAR(64) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE blog_comments ADD COLUMN reply_content TEXT CHARACTER SET utf8mb4 NULL",
        "ALTER TABLE blog_comments ADD COLUMN force_comment TINYINT NOT NULL DEFAULT 0",
        "ALTER TABLE helpers ADD COLUMN ai_per_hour INT NOT NULL DEFAULT 30",
        "ALTER TABLE helpers ADD COLUMN material_per_hour INT NOT NULL DEFAULT 60",
        "ALTER TABLE bloggers ADD COLUMN skip_commented TINYINT NOT NULL DEFAULT 0",
        "ALTER TABLE blog_comments ADD COLUMN sender_wx VARCHAR(128) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE blog_comments ADD COLUMN sender_self VARCHAR(191) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        # 评论博主回复比例：博主的四个参数、回复编号、三个虚拟生成栏位（写法见 schema.GENERATED_COLUMNS）
        "ALTER TABLE bloggers ADD COLUMN reply_share INT NOT NULL DEFAULT 50",
        "ALTER TABLE bloggers ADD COLUMN reply_threshold INT NOT NULL DEFAULT 20",
        "ALTER TABLE bloggers ADD COLUMN reply_people INT NOT NULL DEFAULT 1",
        "ALTER TABLE bloggers ADD COLUMN reply_gap_minutes INT NOT NULL DEFAULT 10",
        "ALTER TABLE helpers ADD COLUMN exec_kind VARCHAR(20) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'wechat_pc'",
        "ALTER TABLE helpers ADD COLUMN account_id INT NOT NULL DEFAULT 0",
        "ALTER TABLE helpers ADD COLUMN server_account INT GENERATED ALWAYS AS (CASE WHEN exec_kind COLLATE utf8mb4_0900_bin <> 'wechat_pc'"
        " AND status COLLATE utf8mb4_0900_bin = 'active' THEN account_id END) VIRTUAL",
        "ALTER TABLE bloggers ADD COLUMN platform VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT 'wechat'",
        "ALTER TABLE bloggers ADD COLUMN comments_per_video INT NOT NULL DEFAULT 1",
        "ALTER TABLE blog_comments ADD COLUMN reply_slot INT NOT NULL DEFAULT 0",
            # 新视频跟进：四个新栏位
        "ALTER TABLE bloggers ADD COLUMN scan_minutes INT NULL",
        "ALTER TABLE bloggers ADD COLUMN follow_hours INT NOT NULL DEFAULT 2",
        "ALTER TABLE blog_videos ADD COLUMN material_refresh VARCHAR(16) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE blog_videos ADD COLUMN follow_at BIGINT NOT NULL DEFAULT 0",
        *(f"ALTER TABLE blog_comments ADD COLUMN {c} {m}" for c, _s, m in schema.GENERATED_COLUMNS),
        "ALTER TABLE invites MODIFY COLUMN expires_at BIGINT NULL",
        # m8：blog_videos 的素材状态索引（按表名排，在 comments 前）
        "ALTER TABLE blog_videos ADD INDEX idx_blog_videos_material (material_status, material_at),"
        " ADD INDEX idx_blog_videos_object (object_id)",
        # 评论表缺的索引一句补齐（这个假库一个索引都没有，所以也没有旧的 idx_comments_post 要删）
        "ALTER TABLE comments ADD INDEX idx_comments_status_sent (status, sent_at),"
        " ADD INDEX idx_comments_status_created (status, created_at),"
        " ADD INDEX idx_comments_account_created (account_id, created_at),"
        " ADD INDEX idx_comments_account_sent (account_id, sent_at),"
        " ADD INDEX idx_comments_post_status (account_id, export_id, status),"
        " ADD INDEX idx_comments_summary"
        " (account_id, status, followup, sent_by, edited, seen_at, sent_at, lead_status, `lead`)",
        # 评论博主回复比例：四个新唯一索引一句补齐（假库不记状态，所以没有删旧唯一键那一句）
        "ALTER TABLE blog_comments ADD UNIQUE INDEX uq_blog_comments_slot (video_id, helper_id, reply_slot),"
        " ADD UNIQUE INDEX uq_blog_comments_one (video_id, helper_id, one_comment),"
        " ADD UNIQUE INDEX uq_blog_comments_target (video_id, helper_id, reply_target),"
        " ADD UNIQUE INDEX uq_blog_comments_person (video_id, helper_id, reply_person)",
        "ALTER TABLE helpers ADD UNIQUE INDEX uq_helpers_server_account (server_account)",
    ]
    backfill = [s for s in fake.sent if "used_by" in s]             # 旧的单次码：用过的记成用了 1 次
    assert len(backfill) == 2 and backfill[0].startswith("UPDATE invites SET use_count = 1")
    created = " ".join(fake.sent)
    for table in ("users", "invites", "invite_uses", "user_sessions"):
        assert f"CREATE TABLE IF NOT EXISTS {table} (" in created
    assert "PRAGMA" not in created and "CREATE INDEX" not in created and "AUTOINCREMENT" not in created
    assert set(schema.TABLES) >= {"users", "invites", "invite_uses", "user_sessions"}

    new_cols = {"attention", "invalid_reason", "last_checked_at", "last_synced_at", "remark", "group_id"}
    done = _FakeMysql({**{t: cols | {"owner_id"} | (new_cols if t == "accounts" else set()) for t, cols in old.items()},
                       "invites": INVITES_NOW,
                       "helpers": {"auto_enabled", "wechat_running", "wechat_version", "self_username", "cert_trusted",
                         "comment_ready", "material_cap", "material_hour", "material_count", "install_dir",
                         "last_claim_at", "reread_done", "ai_per_hour", "material_per_hour", "exec_kind", "account_id", "server_account"},
                       "blog_videos": {"material_status", "material_used", "material_note", "summary",
                                       "hot_comments", "material_at", "material_tries", "reply_candidates",
                                       "material_refresh", "follow_at"},
                       "blog_comments": {"send_now_at", "kind", "reply_comment_id", "reply_nickname",
                                         "reply_content", "force_comment", "sender_wx", "sender_self", "reply_slot",
                                         "one_comment", "reply_target", "reply_person"},
                       "bloggers": {"backlog", "backlog_done", "skip_commented", "reply_share", "reply_threshold",
                                    "reply_people", "reply_gap_minutes", "platform", "comments_per_video",
                                    "scan_minutes", "follow_hours"}},
                      indexes={"comments": {"PRIMARY", "idx_comments_status"} | {n for _, n, _ in schema.ADDED_INDEXES},
                               "blog_videos": {"PRIMARY", "uq_blog_videos_obj", "idx_blog_videos_material",
                                               "idx_blog_videos_object"},
                               "blog_comments": {"PRIMARY"} | {n for t, n, _ in schema.ADDED_UNIQUE_INDEXES if t == "blog_comments"},
                                   "helpers": {"PRIMARY", "uq_helpers_server_account"}})
    schema.create_all(done)
    assert not any(s.startswith("ALTER") or "used_by" in s for s in done.sent)   # 已经有了就不再改

    # 旧库还有 idx_comments_post、新索引都在：只删旧的（先建后删：新的不在就不删，见 test_query_speed）
    legacy = _FakeMysql(done.columns, indexes={**done.indexes,
                                               "comments": done.indexes["comments"] | {"idx_comments_post"}})
    schema.create_all(legacy)
    assert [s for s in legacy.sent if s.startswith("ALTER")] == ["ALTER TABLE comments DROP INDEX idx_comments_post"]


def test_douyin_restore_default_is_review_never_a_silent_delay():
    """抖音号「恢复默认」（去掉账号层的 reply.mode）后是 review，不继承 config.toml、使用者通用默认里的 delay／auto；
    只有使用者的抖音平台默认或账号设置里明确选了才会自动发。视频号行为不变。"""
    storage = Storage.sqlite()
    ua = storage.create_user("amy", "x", "Amy", "member", NOW)
    ch, _ = storage.upsert_account("channels", "ch", "", "", NOW, owner_id=ua)
    dy, _ = storage.upsert_account("douyin", "dy", "", "", NOW, owner_id=ua)
    free, _ = storage.upsert_account("douyin", "dy2", "", "", NOW)           # 没有主人的号
    file_cfg = {"reply": {"mode": "delay"}}
    storage.set_setting(f"user:{ua}", "overrides", {"reply": {"mode": "auto"}})
    mode = lambda aid: storage.effective_config(file_cfg, aid)["reply"]["mode"]
    assert mode(dy) == "review" and mode(free) == "review" and mode(ch) == "auto"
    storage.set_setting(f"account:{dy}", "overrides", {"reply": {"mode": "delay"}})      # 明确选了才会自动发
    assert mode(dy) == "delay"
    storage.set_setting(f"account:{dy}", "overrides", {})                               # 恢复默认
    assert mode(dy) == "review"
    storage.set_setting(f"user:{ua}:platform:douyin", "overrides", {"reply": {"mode": "delay"}})   # 使用者明确的抖音默认
    assert mode(dy) == "delay"
    assert storage.user_config(file_cfg, ua, "douyin")["reply"]["mode"] == "delay"


def test_xiaohongshu_platform_defaults():
    """小红书号的平台默认：我确认后发、每小时 10 条、间隔 60–180 秒；账号层、使用者平台层都能盖过；视频号不受影响。"""
    storage = Storage.sqlite()
    ua = storage.create_user("amy", "x", "Amy", "member", NOW)
    ch, _ = storage.upsert_account("channels", "ch", "", "", NOW, owner_id=ua)
    xhs, _ = storage.upsert_account("xiaohongshu", "xhs", "", "", NOW, owner_id=ua)
    file_cfg = {}
    # 使用者通用默认 limits.per_hour=50、reply.mode=auto；小红书号没单独设置
    storage.set_setting(f"user:{ua}", "overrides", {"reply": {"mode": "auto"}, "limits": {"per_hour": 50}})
    eff = storage.effective_config(file_cfg, xhs)
    assert eff["reply"]["mode"] == "review"
    assert (eff["limits"]["per_hour"], eff["limits"]["min_delay_sec"], eff["limits"]["max_delay_sec"]) == (10, 60, 180)
    assert eff["sync"] == {**eff["sync"], "page_interval_seconds": 300, "comment_pages": 3, "reply_sub_comments": False}
    # 账号层单独设置盖过平台默认；去掉后回到平台默认
    storage.set_setting(f"account:{xhs}", "overrides", {"limits": {"per_hour": 30}})
    assert storage.effective_config(file_cfg, xhs)["limits"]["per_hour"] == 30
    # 使用者的小红书平台层也盖过平台默认
    storage.set_setting(f"account:{xhs}", "overrides", {})
    storage.set_setting(f"user:{ua}:platform:xiaohongshu", "overrides", {"limits": {"per_hour": 20}})
    assert storage.effective_config(file_cfg, xhs)["limits"]["per_hour"] == 20
    # 视频号号不受影响
    assert storage.effective_config(file_cfg, ch)["limits"]["per_hour"] == 50


def test_kuaishou_platform_defaults():
    """快手号的平台默认同小红书：我确认后发、每小时 10 条、间隔 60–180 秒；页面同步间隔 300 秒；视频号不受影响。"""
    storage = Storage.sqlite()
    ua = storage.create_user("amy", "x", "Amy", "member", NOW)
    ch, _ = storage.upsert_account("channels", "ch", "", "", NOW, owner_id=ua)
    ks, _ = storage.upsert_account("kuaishou", "ks", "", "", NOW, owner_id=ua)
    storage.set_setting(f"user:{ua}", "overrides", {"reply": {"mode": "auto"}, "limits": {"per_hour": 50}})
    eff = storage.effective_config({}, ks)
    assert eff["reply"]["mode"] == "review"
    assert (eff["limits"]["per_hour"], eff["limits"]["min_delay_sec"], eff["limits"]["max_delay_sec"]) == (10, 60, 180)
    assert eff["sync"]["page_interval_seconds"] == 300
    storage.set_setting(f"account:{ks}", "overrides", {"limits": {"per_hour": 30}})
    assert storage.effective_config({}, ks)["limits"]["per_hour"] == 30
    assert storage.effective_config({}, ch)["limits"]["per_hour"] == 50
