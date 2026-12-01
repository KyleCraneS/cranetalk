"""账号接口：一次性总览、分组、批量、备注、运营人可见性；以及 /api/state 的 state、写操作清缓存、
平台开放清单跟着 AccountManager、扫码二维码版本号。

沿用 test_web_accounts 的 World：管理员 boss、成员 alice（A1号、A2号）、成员 bob（B1号），每个号同步后有 1001、1003
两条待确认。「运营人」多数用 storage.add_operators 直接设（批量接口另有测试）。
"""
import pytest
from fastapi.testclient import TestClient

from sph_reply.client import AuthExpired
from sph_reply.config import PLATFORMS, load_config
from sph_reply.db import DatabaseError
from sph_reply.demo import DemoClient
from sph_reply.engine import Engine
from sph_reply.service import ActionError
from sph_reply.store import Store
from sph_reply.web import INFRA_HIDDEN, SERVER_ERROR, create_app
from test_query_speed import Big, SqlLog, sql_for
from test_storage import NOW, storage  # noqa: F401  (storage 是 fixture：SQLite 无前缀、前缀 sph_、MySQL)
from test_web_accounts import H, NOON, PW, World, account_ids

NOT_FOUND = "找不到这个账号"
NO_PERMISSION = "没有权限"
ADMIN_ONLY = "只有管理员可以操作"
NO_ENGINE = "这个账号没有在运行（已解绑），请重新扫码绑定"
STATES = ("ok", "login_required", "attention", "paused", "elsewhere")


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def overview(c, **params):
    r = c.get("/api/accounts/overview", params={**params, "fresh": 1})
    assert r.status_code == 200, r.text
    return r.json()


def item(data, aid):
    return next(x for x in data["items"] if x["account"]["id"] == aid)


def batch(c, ids, action, value=None):
    return c.post("/api/accounts/batch", json={"ids": ids, "action": action, "value": value}, headers=H)


def more_accounts(w, n, owner, prefix="x"):
    """再给 owner 绑 n 个号，起好引擎、同步一次。"""
    aids = [w.bind(f"v2_{prefix}{i}@finder", f"{prefix.upper()}{i}号", owner) for i in range(n)]
    w.manager.start(run_threads=False)          # 已经开着的号不动，只给新号建引擎
    for aid in aids:
        w.manager.engine(aid).tick()
    return aids


# ---- 总览 ----

def test_overview_shape_and_counts(w):
    w.storage.add_operators([w.b1], [w.alice])
    gid = w.storage.create_group("华东", w.alice, NOON)
    w.storage.set_accounts_group([w.a1, w.b1], gid)
    w.storage.set_account_meta(w.a2, remark="二号")
    w.manager.engine(w.a2).set_paused(True)
    w.storage.set_account_meta(w.b1, attention="平台要求滑块验证，已暂停自动发送")

    boss = w.client("boss")
    ov = overview(boss)
    assert {"items", "counts", "groups", "people", "platforms", "now"} <= set(ov)
    assert [x["account"]["id"] for x in ov["items"]] == [w.a1, w.a2, w.b1]
    a1 = item(ov, w.a1)
    for key in ("account", "engine", "mode", "summary", "owner_id", "owner_name", "today", "overrides", "state",
                "operators", "role"):
        assert key in a1, key
    assert a1["today"] == w.storage.today_by_account(NOON, [w.a1])[w.a1] and a1["today"]["new"] > 0
    assert a1["summary"] == w.storage.summary(NOON, account_id=w.a1)
    assert a1["account"]["group_id"] == gid and item(ov, w.a2)["account"]["remark"] == "二号"
    assert {x["account"]["id"]: x["state"] for x in ov["items"]} == {w.a1: "ok", w.a2: "paused", w.b1: "attention"}
    assert {x["account"]["id"]: x["operators"] for x in ov["items"]} == {w.a1: [], w.a2: [], w.b1: [w.alice]}
    assert {x["account"]["id"]: x["role"] for x in ov["items"]} == {w.a1: "admin", w.a2: "admin", w.b1: "admin"}
    assert {x["account"]["id"]: x["owner_name"] for x in ov["items"]} == {w.a1: "alice", w.a2: "alice", w.b1: "bob"}

    zero = {"total": 0, **{s: 0 for s in STATES}}
    want = {"total": 3, "ok": 1, "login_required": 0, "attention": 1, "paused": 1, "elsewhere": 0}
    assert set(ov["counts"]) == {"all", *PLATFORMS}
    assert ov["counts"]["all"] == want and ov["counts"]["channels"] == want
    assert all(ov["counts"][p] == zero for p in PLATFORMS if p != "channels")
    assert [(g["id"], g["name"], g["accounts"], g["editable"]) for g in ov["groups"]] == [(gid, "华东", 2, True)]
    assert {p["code"]: p["enabled"] for p in ov["platforms"]} == {c: c == "channels" for c in PLATFORMS}

    # 成员：只算看得到的号（自己负责的 + 运营的），身份按号给，没有 owner_name
    alice = overview(w.client("alice"))
    assert [x["account"]["id"] for x in alice["items"]] == [w.a1, w.a2, w.b1]
    assert {x["account"]["id"]: x["role"] for x in alice["items"]} == {w.a1: "owner", w.a2: "owner", w.b1: "operator"}
    assert all("owner_name" not in x and "owner_name" not in x["account"] for x in alice["items"])
    assert [(g["accounts"], g["editable"]) for g in alice["groups"]] == [(2, True)]
    bob = overview(w.client("bob"))
    assert [x["account"]["id"] for x in bob["items"]] == [w.b1] and item(bob, w.b1)["role"] == "owner"
    assert bob["counts"]["all"] == {**zero, "total": 1, "attention": 1}
    assert [(g["accounts"], g["editable"]) for g in bob["groups"]] == [(1, False)]   # 组名大家都看得到，号只算自己的

    # 管理员按负责人看：计数跟着变
    only_bob = overview(boss, user=w.bob)
    assert [x["account"]["id"] for x in only_bob["items"]] == [w.b1]
    assert only_bob["counts"]["all"]["total"] == 1 and only_bob["groups"][0]["accounts"] == 1

    # 管理员自己负责的号：身份是 owner
    boss_acct = more_accounts(w, 1, w.boss, "boss")[0]
    assert item(overview(boss), boss_acct)["role"] == "owner"


def test_overview_sql_count_constant(tmp_path):
    def build(path, n_admin, n_member):
        big = Big(path, n_admin, n_member)
        st = big.storage
        boss_ids, alice_ids = big.aids[:n_admin], big.aids[n_admin:]
        st.add_operators(boss_ids[::3], [big.alice])                    # alice 帮管理员运营三分之一的号
        g1, g2 = st.create_group("一组", big.boss, NOON), st.create_group("二组", big.alice, NOON)
        st.set_accounts_group(big.aids[::2], g1)
        st.set_accounts_group(big.aids[1::2], g2)
        for aid in big.aids[::4]:
            st.set_account_meta(aid, remark="备注", attention="要处理")
        for aid in alice_ids[::2]:
            big.manager.engine(aid).set_paused(True)
        for aid in big.aids[::5]:
            st.set_setting(f"account:{aid}", "overrides", {"limits": {"per_hour": 5}})
        big.manager.invalidate_config(None)
        return big, len(boss_ids[::3]) + len(alice_ids)

    small, small_alice = build(tmp_path / "s", 7, 3)
    large, large_alice = build(tmp_path / "l", 21, 9)
    for user, path, n in (("boss", "/api/accounts/overview", (10, 30)),
                          ("alice", "/api/accounts/overview", (small_alice, large_alice)),
                          ("boss", f"/api/accounts/overview?user={small.alice}", (3, 9))):
        a, sa = sql_for(small, user, path)
        b, sb = sql_for(large, user, path)
        assert (len(sa["items"]), len(sb["items"])) == n, path
        assert a == b, (user, path, a, b)
        assert b <= 12, (user, path, b)
        if user == "boss" and "user=" not in path:
            assert sum(x["overrides"] for x in sb["items"]) == len(large.aids[::5])


def test_member_sees_owned_and_operated(w):
    w.storage.add_operators([w.b1], [w.alice])
    alice = w.client("alice")
    st = alice.get("/api/state", params={"fresh": 1}).json()
    assert account_ids(st) == [w.a1, w.a2, w.b1] and st["summary"]["status"]["drafted"] == 6
    assert [x["account"]["id"] for x in alice.get("/api/accounts", params={"fresh": 1}).json()["items"]] == \
        [w.a1, w.a2, w.b1]
    todo = alice.get("/api/comments", params={"tab": "todo"}).json()["items"]
    assert {i["account_id"] for i in todo} == {w.a1, w.a2, w.b1}
    assert alice.get(f"/api/accounts/{w.b1}/comments/1001").json()["account_nickname"] == "B1号"
    assert alice.get("/api/state", params={"account": w.b1}).json()["account"]["id"] == w.b1
    assert {e["account_id"] for e in alice.get("/api/events").json()["items"]} <= {w.a1, w.a2, w.b1}
    assert w.b1 in {p["account_id"] for p in alice.get("/api/posts").json()["items"]}

    # 负责人照样只看到自己的；不相干的人什么都看不到
    assert account_ids(w.client("bob").get("/api/state").json()) == [w.b1]
    w.users.add_user("carol", PW)
    carol = w.client("carol")
    assert account_ids(carol.get("/api/state").json()) == []
    assert carol.get(f"/api/accounts/{w.b1}/comments/1001").status_code == 404

    # 拿掉运营人：马上又看不到
    w.storage.remove_operators([w.b1], [w.alice])
    r = alice.get(f"/api/accounts/{w.b1}/comments/1001")
    assert r.status_code == 404 and r.json() == {"error": NOT_FOUND}
    assert account_ids(alice.get("/api/state", params={"fresh": 1}).json()) == [w.a1, w.a2]
    assert alice.get(f"/api/accounts/{w.b1}/settings").status_code == 404


def test_operator_can_send_and_edit_settings(w):
    w.storage.add_operators([w.b1], [w.alice])
    alice, bob = w.client("alice"), w.client("bob")
    b1 = f"/api/accounts/{w.b1}"

    sent = alice.post(f"{b1}/comments/1001/send", json={"text": "运营人代回"}, headers=H)
    assert sent.status_code == 200 and sent.json()["status"] == "sent"
    assert w.sent(w.b1) == [("export_A", "1001", "运营人代回")]
    assert alice.post(f"{b1}/comments/approve-all", headers=H).json() == {"count": 1}
    put = alice.put(f"{b1}/settings", json={"overrides": {"limits": {"per_hour": 5}}, "persona": "B1 运营人设"},
                    headers=H)
    assert put.status_code == 200, put.text
    assert w.storage.get_setting(f"account:{w.b1}", "overrides")["limits"] == {"per_hour": 5}
    rule = alice.post(f"{b1}/rules", json={"keywords": "价格", "answers": "私信我"}, headers=H)
    assert rule.status_code == 200 and rule.json()["shared"] is False
    assert alice.put(f"{b1}/rules/{rule.json()['id']}", json={"enabled": False}, headers=H).status_code == 200
    quick = alice.post(f"{b1}/quick-replies", json={"text": "谢谢关注"}, headers=H)
    assert quick.status_code == 200
    assert alice.delete(f"{b1}/quick-replies/{quick.json()['id']}", headers=H).status_code == 200
    assert alice.post(f"{b1}/pause", json={"paused": True}, headers=H).json()["engine"]["paused"] is True
    assert alice.post(f"{b1}/pause", json={"paused": False}, headers=H).status_code == 200
    assert alice.post(f"{b1}/sync", headers=H).status_code == 200
    assert alice.put(f"{b1}/remark", json={"remark": "B1 主号"}, headers=H).status_code == 200

    # 重新扫码：号还是 bob 的
    w.scanner.uid, w.scanner.nickname = "v2_b1@finder", "B1号"
    started = alice.post("/api/accounts/login", json={"platform": "channels", "account_id": w.b1}, headers=H)
    assert started.status_code == 200, started.text
    done = alice.get(f"/api/accounts/login/{started.json()['login_id']}").json()
    assert done["state"] == "ok" and done["account_id"] == w.b1
    assert w.storage.get_account(w.b1)["owner_id"] == w.bob

    # 负责人在这个平台所有号共用的规则、话术会影响运营人看不到的号：只有负责人和管理员能改
    view = w.storage.view(w.b1)
    shared_rule = view.rule_add(["地址"], ["看主页"], shared=True)
    shared_quick = view.quick_add("关注一下", shared=True)
    for method, path, body in [("post", f"{b1}/rules", {"keywords": "地址", "answers": "看主页", "shared": True}),
                               ("put", f"{b1}/rules/{shared_rule}", {"enabled": False}),
                               ("delete", f"{b1}/rules/{shared_rule}", None),
                               ("post", f"{b1}/quick-replies", {"text": "共用的", "shared": True}),
                               ("delete", f"{b1}/quick-replies/{shared_quick}", None)]:
        r = alice.request(method, path, json=body, headers=H)
        assert r.status_code == 403 and r.json()["error"] == "共用的规则和话术只有负责人和管理员可以修改", (method, path)
    assert [r["id"] for r in view.rules() if r["shared"]] == [shared_rule] and view.rules()[-1]["enabled"] is True
    assert [q["id"] for q in view.quick_replies() if q["shared"]] == [shared_quick]
    assert bob.put(f"{b1}/rules/{shared_rule}", json={"enabled": False}, headers=H).status_code == 200
    assert bob.delete(f"{b1}/quick-replies/{shared_quick}", headers=H).status_code == 200
    assert w.client("boss").delete(f"{b1}/rules/{shared_rule}", headers=H).status_code == 200


def test_operator_cannot_unbind_or_transfer(w):
    carol = w.users.add_user("carol", PW)["id"]
    w.storage.add_operators([w.b1], [w.alice])
    alice = w.client("alice")

    def snapshot():
        return (w.storage.get_account(w.b1), w.storage.operator_map([w.b1]), w.manager.engine(w.b1).paused)

    before = snapshot()
    r = alice.delete(f"/api/accounts/{w.b1}", headers=H)
    assert r.status_code == 403 and r.json() == {"error": "只有负责人和管理员可以解绑"}
    r = alice.put(f"/api/admin/accounts/{w.b1}/owner", json={"user_id": w.alice}, headers=H)
    assert r.status_code == 403 and r.json() == {"error": ADMIN_ONLY}
    for action, value in (("transfer", w.alice), ("add_operators", [carol]), ("remove_operators", [w.alice])):
        r = batch(alice, [w.b1], action, value)
        assert r.status_code == 403 and r.json() == {"error": ADMIN_ONLY}, action
    r = batch(alice, [w.b1], "unbind")
    assert r.status_code == 200 and r.json() == {"ok": [], "failed": [{"id": w.b1, "error": NO_PERMISSION}]}
    assert snapshot() == before and w.storage.get_account(w.b1)["status"] == "active"

    # 负责人自己能解绑
    r = batch(w.client("bob"), [w.b1], "unbind")
    assert r.json() == {"ok": [w.b1], "failed": []} and w.storage.get_account(w.b1)["status"] == "unbound"


def test_member_batch_on_foreign_account_is_404_and_changes_nothing(w):
    """外人的号在批量结果里是失败项「找不到这个账号」，和不存在的号回答一模一样；数据一点不动。"""
    gid = w.storage.create_group("组", w.alice, NOON)
    alice = w.client("alice")

    def snapshot():
        return (w.storage.get_account(w.b1), w.storage.operator_map([w.b1]), w.manager.engine(w.b1).paused,
                w.storage.get_setting(f"account:{w.b1}", "paused"))

    before = snapshot()
    for action, value in (("pause", None), ("resume", None), ("group", gid), ("group", None), ("unbind", None)):
        for ids in ([w.b1], [9999], [w.b1, 9999]):
            r = batch(alice, ids, action, value)
            assert r.status_code == 200, (action, ids, r.text)
            assert r.json() == {"ok": [], "failed": [{"id": i, "error": NOT_FOUND} for i in ids]}, (action, ids)
    assert snapshot() == before

    for aid in (w.b1, 9999):
        r = alice.put(f"/api/accounts/{aid}/remark", json={"remark": "偷改"}, headers=H)
        assert r.status_code == 404 and r.json() == {"error": NOT_FOUND}
    assert w.storage.get_account(w.b1)["remark"] == ""
    ov = overview(alice)
    assert [x["account"]["id"] for x in ov["items"]] == [w.a1, w.a2] and ov["counts"]["all"]["total"] == 2

    # 混着自己的号：自己的照做，外人的照样失败
    r = batch(alice, [w.a1, w.b1], "pause")
    assert r.json() == {"ok": [w.a1], "failed": [{"id": w.b1, "error": NOT_FOUND}]}
    assert w.manager.engine(w.a1).paused is True and w.manager.engine(w.b1).paused is False


def test_batch_reports_each_account(w):
    carol = w.users.add_user("carol", PW)["id"]
    ids = [w.a1, w.a2, w.b1] + more_accounts(w, 7, w.bob)
    gone = ids[5]
    w.manager.unbind(gone)                                              # 已被解绑
    boss = w.client("boss")

    r = batch(boss, ids, "pause")
    assert r.status_code == 200
    assert r.json() == {"ok": [i for i in ids if i != gone], "failed": [{"id": gone, "error": NO_ENGINE}]}
    assert all(w.manager.engine(i).paused for i in ids if i != gone)
    assert batch(boss, ids, "resume").json()["ok"] == [i for i in ids if i != gone]
    assert not any(w.manager.engine(i).paused for i in ids if i != gone)

    # 运营人：负责人本人不会同时挂成运营人
    r = batch(boss, [w.a1, w.b1], "add_operators", [w.bob, carol])
    assert r.json() == {"ok": [w.a1, w.b1], "failed": []}
    assert w.storage.operator_map([w.a1, w.b1]) == {w.a1: sorted([w.bob, carol]), w.b1: [carol]}
    r = batch(boss, [w.a1, w.b1, 9999], "remove_operators", [carol])
    assert r.json() == {"ok": [w.a1, w.b1], "failed": [{"id": 9999, "error": NOT_FOUND}]}
    assert w.storage.operator_map([w.a1, w.b1]) == {w.a1: [w.bob]}

    # 转移：一个个转，转给本来就是运营人的人时顺手拿掉他的运营人身份
    r = batch(boss, [w.a1, 9999], "transfer", w.bob)
    assert r.json() == {"ok": [w.a1], "failed": [{"id": 9999, "error": NOT_FOUND}]}
    assert w.storage.get_account(w.a1)["owner_id"] == w.bob and w.storage.operator_map([w.a1]) == {}

    # 成员一批里有自己负责的、只是运营的、看不到的：只解绑自己负责的
    w.storage.add_operators([w.b1], [w.alice])
    r = batch(w.client("alice"), [w.a2, w.b1, 9999], "unbind")
    assert r.json() == {"ok": [w.a2], "failed": [{"id": w.b1, "error": NO_PERMISSION},
                                                  {"id": 9999, "error": NOT_FOUND}]}
    assert w.storage.get_account(w.a2)["status"] == "unbound" and w.storage.get_account(w.b1)["status"] == "active"

    # value 不对：整批 400，什么都不做
    dave = w.users.add_user("dave", PW)["id"]
    w.users.set_status(dave, "disabled", w.boss)
    for action, value in (("transfer", dave), ("transfer", 999), ("transfer", "bob"), ("transfer", None),
                          ("add_operators", [dave]), ("add_operators", [999]), ("add_operators", []),
                          ("add_operators", "carol"), ("remove_operators", [True]), ("group", 999), ("group", "x")):
        r = batch(boss, [w.b1], action, value)
        assert r.status_code == 400, (action, value, r.text)
    assert w.storage.get_account(w.b1)["owner_id"] == w.bob and w.storage.operator_map([w.b1]) == {w.b1: [w.alice]}


def test_batch_limits_ids(w):
    boss = w.client("boss")
    r = batch(boss, list(range(1, 202)), "pause")
    assert r.status_code == 400 and r.json()["error"] == "一次最多选 200 个账号"
    assert not any(w.manager.engine(i).paused for i in (w.a1, w.a2, w.b1))
    r = batch(boss, [w.a1] * 300, "pause")                              # 先去重再数
    assert r.status_code == 200 and r.json() == {"ok": [w.a1], "failed": []}
    r = batch(boss, list(range(1000, 1199)) + [w.a2] * 50, "pause")     # 去重后正好 200 个
    assert r.status_code == 200 and r.json()["ok"] == [w.a2] and len(r.json()["failed"]) == 199
    for body in ({"ids": [], "action": "pause"}, {"ids": "1,2", "action": "pause"}, {"ids": [True], "action": "pause"},
                 {"ids": [str(w.b1)], "action": "pause"}, {"ids": [1.5], "action": "pause"}, {"action": "pause"},
                 {"ids": [w.b1], "action": "delete"}, {"ids": [w.b1]}):
        r = boss.post("/api/accounts/batch", json=body, headers=H)
        assert r.status_code == 400, (body, r.text)
    assert boss.post("/api/accounts/batch", json=[w.b1], headers=H).status_code == 400
    assert w.manager.engine(w.b1).paused is False


def test_group_permissions(w):
    alice, bob, boss = w.client("alice"), w.client("bob"), w.client("boss")
    r = alice.post("/api/groups", json={"name": " 华东 "}, headers=H)
    assert r.status_code == 200, r.text
    g = r.json()
    gid = g["id"]
    assert (g["name"], g["created_by"], g["accounts"], g["editable"]) == ("华东", w.alice, 0, True)
    for name in ("华东", "", "   ", "名" * 21, 5, None):
        assert alice.post("/api/groups", json={"name": name}, headers=H).status_code == 400, name

    # 分组全团队共用：大家都看得到；改名、删除只有建组的人和管理员
    seen = bob.get("/api/groups").json()["items"]
    assert [(x["id"], x["name"], x["editable"]) for x in seen] == [(gid, "华东", False)]
    for method, body in (("put", {"name": "抢过来"}), ("delete", None)):
        r = bob.request(method, f"/api/groups/{gid}", json=body, headers=H)
        assert r.status_code == 403 and r.json()["error"] == "只有管理员和建组的人可以修改这个分组", method
    assert boss.put(f"/api/groups/{gid}", json={"name": "华东区"}, headers=H).json()["name"] == "华东区"
    assert alice.put(f"/api/groups/{gid}", json={"name": "华东一区"}, headers=H).status_code == 200
    assert alice.put(f"/api/groups/{gid}", json={"name": "名" * 21}, headers=H).status_code == 400
    assert boss.put("/api/groups/9999", json={"name": "x"}, headers=H).status_code == 404
    assert boss.delete("/api/groups/9999", headers=H).status_code == 404
    assert w.storage.list_groups()[0]["name"] == "华东一区"

    # 放进分组：只能放自己看得到的号；组里的号数只算各人看得到的
    r = batch(alice, [w.a1, w.b1], "group", gid)
    assert r.json() == {"ok": [w.a1], "failed": [{"id": w.b1, "error": NOT_FOUND}]}
    assert batch(bob, [w.b1], "group", gid).json() == {"ok": [w.b1], "failed": []}
    count = {name: c.get("/api/groups").json()["items"][0]["accounts"] for name, c in
             (("alice", alice), ("bob", bob), ("boss", boss))}
    assert count == {"alice": 1, "bob": 1, "boss": 2}
    assert batch(alice, [w.a1], "group", None).json()["ok"] == [w.a1]
    assert w.storage.get_account(w.a1)["group_id"] is None and w.storage.get_account(w.b1)["group_id"] == gid

    # 删掉分组：组里的号变成未分组
    assert alice.delete(f"/api/groups/{gid}", headers=H).json() == {"ok": True}
    assert w.storage.get_account(w.b1)["group_id"] is None and bob.get("/api/groups").json()["items"] == []
    assert batch(bob, [w.b1], "group", gid).status_code == 400              # 分组已经不在了


def test_remark_length_and_permission(w):
    w.storage.add_operators([w.b1], [w.alice])
    alice = w.client("alice")
    r = alice.put(f"/api/accounts/{w.a1}/remark", json={"remark": "  直播号  "}, headers=H)
    assert r.status_code == 200 and r.json() == {"id": w.a1, "remark": "直播号"}
    assert w.storage.get_account(w.a1)["remark"] == "直播号"
    assert alice.put(f"/api/accounts/{w.b1}/remark", json={"remark": "运营人改的"}, headers=H).status_code == 200
    assert w.client("boss").put(f"/api/accounts/{w.a2}/remark", json={"remark": "管理员改的"}, headers=H).status_code == 200
    assert alice.put(f"/api/accounts/{w.a1}/remark", json={"remark": "字" * 20}, headers=H).status_code == 200
    long = alice.put(f"/api/accounts/{w.a1}/remark", json={"remark": "字" * 21}, headers=H)
    assert long.status_code == 400 and long.json()["error"] == "备注最多 20 个字"
    for bad in (123, ["x"], {"a": 1}):
        assert alice.put(f"/api/accounts/{w.a1}/remark", json={"remark": bad}, headers=H).status_code == 400
    assert w.storage.get_account(w.a1)["remark"] == "字" * 20
    assert alice.put(f"/api/accounts/{w.a1}/remark", json={"remark": ""}, headers=H).json()["remark"] == ""
    ov = overview(alice)
    assert (item(ov, w.a1)["account"]["remark"], item(ov, w.b1)["account"]["remark"]) == ("", "运营人改的")

    w.users.add_user("carol", PW)
    r = w.client("carol").put(f"/api/accounts/{w.a1}/remark", json={"remark": "外人"}, headers=H)
    assert r.status_code == 404 and r.json() == {"error": NOT_FOUND}
    assert w.storage.get_account(w.a1)["remark"] == ""


def test_people_only_for_admin(w):
    carol = w.users.add_user("carol", PW, display_name="卡罗")["id"]
    dave = w.users.add_user("dave", PW)["id"]
    w.users.set_status(dave, "disabled", w.boss)
    people = overview(w.client("boss"))["people"]
    assert people == [{"id": w.boss, "name": "boss"}, {"id": w.alice, "name": "alice"}, {"id": w.bob, "name": "bob"},
                      {"id": carol, "name": "卡罗"}]
    assert overview(w.client("alice"))["people"] == []
    assert overview(w.client("carol"))["people"] == []


# ---- 服务端算的状态、成员看到的说明 ----

def test_state_is_computed_by_server(w):
    c1, c2 = more_accounts(w, 2, w.bob, "c")
    attention = "平台要求滑块验证，已暂停自动发送"
    # a1：要重新扫码 + 需要处理 + 暂停 → 要重新扫码优先
    w.manager.engine(w.a1).set_paused(True)
    w.storage.set_account_meta(w.a1, attention=attention)
    w.manager.engine(w.a1).login_required = True
    # a2：别的程序管着 + 需要处理 → 别处管着
    w.storage.set_account_meta(w.a2, attention=attention)
    w.manager.engine(w.a2).can_run = lambda: False
    # b1：需要处理 + 暂停 → 需要处理；c1：暂停；c2：正常
    w.storage.set_account_meta(w.b1, attention=attention)
    w.manager.engine(w.b1).set_paused(True)
    w.manager.engine(c1).set_paused(True)
    want = {w.a1: "login_required", w.a2: "elsewhere", w.b1: "attention", c1: "paused", c2: "ok"}

    boss = w.client("boss")
    st = boss.get("/api/state", params={"fresh": 1}).json()
    assert {x["account"]["id"]: x["state"] for x in st["accounts"]} == want
    assert {x["account"]["id"]: x["state"] for x in boss.get("/api/accounts?fresh=1").json()["items"]} == want
    ov = overview(boss)
    assert {x["account"]["id"]: x["state"] for x in ov["items"]} == want
    assert ov["counts"]["all"] == {"total": 5, "ok": 1, "login_required": 1, "attention": 1, "paused": 1,
                                   "elsewhere": 1}

    # 号回到 active（扫码成功）就不再是要重新扫码；恢复自动发送时清掉 attention
    w.manager.engine(w.a1).login_required = False
    w.manager.engine(w.a1).set_paused(False)
    assert item(overview(boss), w.a1)["state"] == "ok"


def test_member_sees_meta_without_infra(w):
    w.storage.set_account_meta(w.a1, attention="同步出错：连接 db.internal.example.com 失败",
                               invalid_reason="登录失效：http://10.0.0.8/login 拒绝")
    w.manager.engine(w.a1).last_error = "同步出错：连接 10.1.2.3 超时"
    alice, boss = w.client("alice"), w.client("boss")
    for data in (overview(alice), {"items": alice.get("/api/state?fresh=1").json()["accounts"]},
                 alice.get("/api/accounts?fresh=1").json()):
        a1 = item(data, w.a1)
        assert a1["account"]["attention"] == f"同步出错：{INFRA_HIDDEN}"
        assert a1["account"]["invalid_reason"] == f"登录失效：{INFRA_HIDDEN}"
        assert a1["engine"]["last_error"] == f"同步出错：{INFRA_HIDDEN}"
        assert "10.0.0.8" not in str(data) and "example.com" not in str(data) and "10.1.2.3" not in str(data)
    a1 = item(overview(boss), w.a1)
    assert a1["account"]["attention"] == "同步出错：连接 db.internal.example.com 失败"
    assert a1["account"]["invalid_reason"] == "登录失效：http://10.0.0.8/login 拒绝"
    assert a1["engine"]["last_error"] == "同步出错：连接 10.1.2.3 超时"


def test_account_shows_when_it_was_scanned(w):
    """账号资料带上次扫码登录的时间（账号页显示「扫码于…」，看一次扫码能用多久）；只是时间，不带会话内容。"""
    w.storage.save_session(w.a1, {"finder_username": "x", "nickname": "x"}, w.manager.cipher, 1_700_000_000)
    for data in (overview(w.client("alice")), w.client("boss").get("/api/accounts?fresh=1").json()):
        a1 = item(data, w.a1)
        assert a1["account"]["session_saved_at"] == 1_700_000_000
        assert "session_blob" not in a1["account"]


def test_overview_overrides_ignore_pause_mode_and_markers(w):
    """「设置单独改过」只看这个号的覆盖（含人设），而且不算回复方式（卡片另有回复方式；新绑定的号会被
    设成人工确认）：暂停过再恢复留下的 paused=false、同步时记下的「号主评论带账号 ID」标记都不算；
    只改了回复方式不算；改过又全部恢复（存着空的覆盖）也不算。"""
    boss = w.client("boss")
    w.manager.engine(w.a2).set_paused(True)
    w.manager.engine(w.a2).set_paused(False)
    url = f"/api/accounts/{w.b1}/settings"
    assert boss.put(url, json={"overrides": {"limits": {"per_hour": 5}}}, headers=H).status_code == 200
    assert boss.put(f"/api/accounts/{w.a1}/settings", json={"overrides": {"reply": {"mode": "auto"}}},
                    headers=H).status_code == 200

    def flags():
        return {x["account"]["id"]: x["overrides"] for x in overview(boss)["items"]}

    assert w.storage.override_flags([w.a1, w.a2]) == {w.a1: True, w.a2: True}     # 旧方法会误报的两个号
    assert flags() == {w.a1: False, w.a2: False, w.b1: True}
    assert boss.put(url, json={"reset": ["limits.per_hour"]}, headers=H).status_code == 200
    assert flags()[w.b1] is False
    assert boss.put(url, json={"persona": "B1 专属人设"}, headers=H).status_code == 200
    assert flags()[w.b1] is True

    # 扫码新绑定的号被设成「我确认后发」（账号层 reply.mode）：不算单独改过
    w.scanner.uid, w.scanner.nickname = "v2_fresh@finder", "新号"
    lid = boss.post("/api/accounts/login", json={"platform": "channels"}, headers=H).json()["login_id"]
    fresh = boss.get(f"/api/accounts/login/{lid}").json()["account_id"]
    assert w.storage.get_setting(f"account:{fresh}", "overrides") == {"reply": {"mode": "review"}}
    assert flags()[fresh] is False


def test_account_overrides_reads_only_the_overrides(storage):
    aids = [storage.upsert_account("channels", f"v2_o{i}@finder", "号", "", NOW)[0] for i in range(4)]
    a, b, c, d = aids
    storage.set_setting(f"account:{a}", "overrides", {"reply": {"mode": "auto", "persona": "人设"}})
    storage.set_setting(f"account:{b}", "paused", True)
    storage.set_setting(f"account:{b}", "self_username_seen", True)
    storage.set_setting(f"account:{c}", "overrides", {})
    storage.set_setting(f"account:{d + 50}", "overrides", {"limits": {"per_hour": 1}})     # 别的号的不算
    storage.set_setting(f"user:{a}", "overrides", {"limits": {"per_hour": 2}})            # 使用者层不算
    log = SqlLog(storage.db)
    got = storage.account_overrides(aids + [a])
    assert len(log.calls) == 1
    assert got == {a: {"reply": {"mode": "auto", "persona": "人设"}}, b: {}, c: {}, d: {}}
    log.clear()
    assert storage.account_overrides([]) == {} and log.calls == []


def test_group_name_checked_in_storage(storage):
    for bad in ("直播\n号", "直‮播", "零宽​字", "空\x00字"):
        with pytest.raises(ValueError, match="控制字符"):
            storage.create_group(bad, 1, NOW)
    gid = storage.create_group("  正常  ", 1, NOW)
    with pytest.raises(ValueError, match="控制字符"):
        storage.rename_group(gid, "连‍字")
    assert [g["name"] for g in storage.list_groups()] == ["正常"]


def test_reorder_groups_in_storage(storage):
    """按给定顺序把 sort 设成 0..n-1（一条 UPDATE）；不是现有全部分组的一个排列就拋 ValueError、什么都不改。"""
    a, b, c = (storage.create_group(name, 1, NOW) for name in ("甲", "乙", "丙"))
    storage.reorder_groups([c, a, b])
    assert [(g["name"], g["sort"]) for g in storage.list_groups()] == [("丙", 0), ("甲", 1), ("乙", 2)]
    for bad in ([c, a], [c, a, b, 9999], [c, a, a], [c, a, b, b], [], [c, a, True], [str(c), a, b], None, "1,2,3"):
        with pytest.raises(ValueError, match="全部分组"):
            storage.reorder_groups(bad)
    assert [g["name"] for g in storage.list_groups()] == ["丙", "甲", "乙"]
    storage.reorder_groups([a, b, c])                                    # 再排回去
    assert [(g["id"], g["sort"]) for g in storage.list_groups()] == [(a, 0), (b, 1), (c, 2)]
    d = storage.create_group("丁", 1, NOW)                                # 新建的排在最后
    assert [g["id"] for g in storage.list_groups()] == [a, b, c, d]


def test_group_order_is_admin_only_and_checked(w):
    """POST /api/groups/order：只有管理员（成员 403、顺序不变）；ids 不是现有全部分组的排列都 400；
    排好后 /api/groups、总览、成员看到的顺序都跟着变。"""
    alice, bob, boss = w.client("alice"), w.client("bob"), w.client("boss")
    ids = [alice.post("/api/groups", json={"name": n}, headers=H).json()["id"] for n in ("华东", "华南")]
    ids.append(boss.post("/api/groups", json={"name": "品牌号"}, headers=H).json()["id"])
    order = lambda c: [g["name"] for g in c.get("/api/groups").json()["items"]]   # noqa: E731
    assert order(boss) == ["华东", "华南", "品牌号"]

    for c in (alice, bob):                                               # 建组的人也不行：顺序影响所有人
        r = c.post("/api/groups/order", json={"ids": ids[::-1]}, headers=H)
        assert r.status_code == 403 and r.json()["error"] == ADMIN_ONLY
    assert order(boss) == ["华东", "华南", "品牌号"]

    for body in ({"ids": ids[:2]}, {"ids": ids + [9999]}, {"ids": [ids[0], ids[0], ids[1]]}, {"ids": []},
                 {"ids": ids + [ids[0]]}, {"ids": [str(i) for i in ids]}, {"ids": None}, {}, [ids]):
        r = boss.post("/api/groups/order", json=body, headers=H)
        assert r.status_code == 400, body
    assert order(boss) == ["华东", "华南", "品牌号"]

    r = boss.post("/api/groups/order", json={"ids": [ids[2], ids[0], ids[1]]}, headers=H)
    assert r.status_code == 200, r.text
    assert [(g["name"], g["sort"]) for g in r.json()["items"]] == [("品牌号", 0), ("华东", 1), ("华南", 2)]
    assert order(boss) == order(alice) == ["品牌号", "华东", "华南"]
    assert [g["name"] for g in overview(alice)["groups"]] == ["品牌号", "华东", "华南"]
    assert [g["name"] for g in w.storage.list_groups()] == ["品牌号", "华东", "华南"]


def test_rebinding_by_someone_else_clears_operators(w):
    """号解绑后由另一个人重新绑定，清空运营人（新负责人没同意让他们看）；同一个负责人绑回来、
    管理员转移负责人都保留。"""
    carol = w.users.add_user("carol", PW)["id"]
    dave = w.users.add_user("dave", PW)["id"]
    w.storage.add_operators([w.a1], [carol])
    alice, bob, c = w.client("alice"), w.client("bob"), w.client("carol")
    w.scanner.uid, w.scanner.nickname = "v2_a1@finder", "A1号"

    def rebind(client):
        lid = client.post("/api/accounts/login", json={"platform": "channels"}, headers=H).json()["login_id"]
        st = client.get(f"/api/accounts/login/{lid}").json()
        assert st["state"] == "ok" and st["account_id"] == w.a1, st

    assert alice.delete(f"/api/accounts/{w.a1}", headers=H).status_code == 200
    rebind(alice)                                                       # 同一个负责人绑回来：保留
    assert w.storage.operator_map([w.a1]) == {w.a1: [carol]}
    assert c.get(f"/api/accounts/{w.a1}/comments/1001").status_code == 200

    assert alice.delete(f"/api/accounts/{w.a1}", headers=H).status_code == 200
    rebind(bob)                                                         # 换人绑定：清空
    assert w.storage.get_account(w.a1)["owner_id"] == w.bob and w.storage.operator_map([w.a1]) == {}
    r = c.get(f"/api/accounts/{w.a1}/comments/1001")
    assert r.status_code == 404 and r.json() == {"error": NOT_FOUND}
    assert w.a1 not in account_ids(c.get("/api/state", params={"fresh": 1}).json())

    # 管理员转移：运营人保留（只拿掉新负责人本人）
    w.storage.add_operators([w.a1], [carol, dave])
    boss = w.client("boss")
    assert boss.put(f"/api/admin/accounts/{w.a1}/owner", json={"user_id": dave}, headers=H).status_code == 200
    assert w.storage.operator_map([w.a1]) == {w.a1: [carol]}


def test_claiming_an_ownerless_account_clears_operators(w):
    """和 同一原则：没有负责人的旧号被人扫码认领，新负责人不继承他没同意的运营人。
    管理员替它更新登录（不改负责人、不算认领）时运营人保留。"""
    carol = w.users.add_user("carol", PW)["id"]
    orphan, _ = w.storage.upsert_account("channels", "v2_orphan@finder", "无主号", "", NOON)     # 没有负责人
    w.storage.add_operators([orphan], [carol])
    w.scanner.uid, w.scanner.nickname = "v2_orphan@finder", "无主号"
    boss, alice, c = w.client("boss"), w.client("alice"), w.client("carol")

    lid = boss.post("/api/accounts/login", json={"platform": "channels", "account_id": orphan}, headers=H).json()
    assert boss.get(f"/api/accounts/login/{lid['login_id']}").json()["state"] == "ok"
    assert w.storage.get_account(orphan)["owner_id"] is None
    assert w.storage.operator_map([orphan]) == {orphan: [carol]}
    assert c.get(f"/api/accounts/{orphan}/settings").status_code == 200

    lid = alice.post("/api/accounts/login", json={"platform": "channels"}, headers=H).json()["login_id"]
    st = alice.get(f"/api/accounts/login/{lid}").json()
    assert st["state"] == "ok" and st["account_id"] == orphan
    assert w.storage.get_account(orphan)["owner_id"] == w.alice and w.storage.operator_map([orphan]) == {}
    r = c.get(f"/api/accounts/{orphan}/settings")
    assert r.status_code == 404 and r.json() == {"error": NOT_FOUND}


def test_approving_wakes_the_engine(w):
    woken = []
    for aid in (w.a1, w.a2, w.b1):
        w.manager.engine(aid).wake = lambda aid=aid: woken.append(aid)
    alice = w.client("alice")
    pairs = [{"account_id": w.a1, "comment_id": "1001"}, {"account_id": w.a2, "comment_id": "1003"}]
    assert alice.post("/api/comments/batch", json={"action": "approve", "ids": pairs}, headers=H).json()["done"] == 2
    assert sorted(woken) == [w.a1, w.a2]
    woken.clear()
    assert alice.post("/api/comments/batch", json={"action": "hold", "ids": pairs}, headers=H).json()["done"] == 2
    assert alice.post("/api/comments/batch", json={"action": "approve", "ids": [{"account_id": w.a1,
                                                   "comment_id": "nope"}]}, headers=H).json()["done"] == 0
    assert woken == []                                                  # 没批准成什么：不叫
    assert alice.post(f"/api/accounts/{w.a1}/comments/approve-all", headers=H).json() == {"count": 2}
    assert woken == [w.a1]
    # 解绑的号没有引擎：照常批准，跳过叫醒、不出错
    woken.clear()
    assert alice.delete(f"/api/accounts/{w.a2}", headers=H).status_code == 200
    one = [{"account_id": w.a2, "comment_id": "1001"}]
    assert alice.post("/api/comments/batch", json={"action": "approve", "ids": one}, headers=H).json()["done"] == 1
    assert alice.post(f"/api/accounts/{w.a2}/comments/approve-all", headers=H).status_code == 200
    assert woken == []


def test_single_engine_approving_wakes_the_engine():
    cfg = load_config()
    cfg["reply"].update(mode="review", fallback_templates=["谢谢"])
    store = Store()
    engine = Engine(store, cfg, client=DemoClient(NOON), completer=None, clock=lambda: NOON, spawn=lambda fn: fn())
    engine.tick()
    woken = []
    engine.wake = lambda: woken.append(1)
    c = TestClient(create_app(engine, allowed_hosts={"testserver"}))
    r = c.post("/api/comments/batch", json={"action": "approve", "ids": ["1001"]}, headers=H)
    assert r.json() == {"done": 1, "failed": 0} and woken == [1]
    assert c.post("/api/comments/approve-all", headers=H).json() == {"count": 1} and woken == [1, 1]
    assert c.post("/api/comments/approve-all", headers=H).json() == {"count": 0} and woken == [1, 1]


# ---- /api/state 缓存：登录过的写一律清、键归一化 ----

def test_any_logged_in_write_clears_state_cache(w):
    alice = w.client("alice")
    first = alice.get("/api/state").json()
    assert {x["account"]["id"]: x["state"] for x in first["accounts"]} == {w.a1: "ok", w.a2: "ok"}

    # 手动发送遇到登录失效：引擎先把号记成要重新扫码（写库），再回 401
    def expired(*args, **kwargs):
        raise AuthExpired("登录已失效")

    w.manager.engine(w.a1).client.reply = expired
    r = alice.post(f"/api/accounts/{w.a1}/comments/1001/send", json={"text": "在吗"}, headers=H)
    assert r.status_code == 401
    st = alice.get("/api/state").json()                                 # 没带 fresh：已经是新的
    assert {x["account"]["id"]: x["state"] for x in st["accounts"]} == {w.a1: "login_required", w.a2: "ok"}

    # 被拒绝的写（404）也清
    alice.get("/api/state")
    assert alice.post(f"/api/accounts/{w.b1}/pause", json={"paused": True}, headers=H).status_code == 404
    log = SqlLog(w.storage.db)
    alice.get("/api/state")
    assert log.calls != []

    # 没登录的写不清：不能被拿来打穿缓存
    alice.get("/api/state")
    assert w.client().post("/api/pause", json={"paused": True}, headers=H).status_code == 401
    log.clear()
    alice.get("/api/state")
    assert log.calls == []


def test_state_cache_key_is_normalized(w):
    alice, boss = w.client("alice"), w.client("boss")
    alice.get("/api/state")
    alice.get("/api/accounts")
    log = SqlLog(w.storage.db)
    for path in ("/api/state?account=", f"/api/state?user={w.bob}", "/api/state?account=all&user=1",
                 f"/api/accounts?user={w.bob}"):
        assert alice.get(path).status_code == 200
        assert log.calls == [], path                                    # 成员的 user 不算数、account 空就是 all
    one = alice.get(f"/api/state?account={w.a2}").json()
    log.clear()
    assert alice.get(f"/api/state?account=0{w.a2}").json()["account"]["id"] == one["account"]["id"]
    assert log.calls == []
    boss.get("/api/state")
    log.clear()
    assert len(boss.get(f"/api/state?user={w.bob}").json()["accounts"]) == 1
    assert log.calls != []                                              # 管理员的 user 是不同的范围


# ---- 平台开放清单、扫码二维码版本号 ----

def test_platforms_follow_the_manager(w):
    alice = w.client("alice")
    enabled = {p["code"]: p["enabled"] for p in alice.get("/api/state?fresh=1").json()["platforms"]}
    assert enabled == {c: c == "channels" for c in PLATFORMS}
    w.manager.enabled_platforms = ("channels", "douyin")
    for platforms in (alice.get("/api/state?fresh=1").json()["platforms"], overview(alice)["platforms"]):
        assert {p["code"]: p["enabled"] for p in platforms} == {c: c in ("channels", "douyin") for c in PLATFORMS}
        assert [p["code"] for p in platforms] == list(PLATFORMS)


class RefreshingQR:
    """二维码会换的登录器：停在「要验证」；每提交一次（这里当作平台换码）换一张新的二维码。"""

    def __init__(self):
        self.n = 0

    def start(self):
        pass

    def qr_png(self):
        return None if self.n == 0 else b"\x89PNG-fake-" + str(self.n).encode()

    def poll(self):
        return {"state": "verify_required", "verify_kind": "sms", "error": ""}

    def submit_verification(self, code=None, password=None):
        self.n += 1

    def result(self):
        raise AssertionError("不会成功")

    def close(self):
        pass


def test_login_status_has_qr_version(tmp_path):
    w = World(tmp_path, scanner=RefreshingQR)
    carol = w.users.add_user("carol", PW)["id"]
    w.storage.add_operators([w.b1], [w.alice, carol])
    alice = w.client("alice")
    start = {"platform": "channels", "account_id": w.b1}
    lid = alice.post("/api/accounts/login", json=start, headers=H).json()["login_id"]
    url = f"/api/accounts/login/{lid}"
    st = alice.get(url).json()
    assert st["has_qr"] is False and st["qr_version"] == 0
    miss = alice.get(f"{url}/qr.png")
    assert miss.status_code == 404 and miss.headers["cache-control"] == "no-store"

    assert alice.post(f"{url}/verify", json={"code": "1"}, headers=H).json()["qr_version"] == 1
    assert alice.get(url).json()["qr_version"] == 1 and alice.get(url).json()["qr_version"] == 1     # 没换码：不变
    png = alice.get(f"{url}/qr.png")
    assert png.content == b"\x89PNG-fake-1" and png.headers["cache-control"] == "no-store"
    assert alice.post(f"{url}/verify", json={"code": "2"}, headers=H).json()["qr_version"] == 2
    assert alice.get(f"{url}/qr.png").content == b"\x89PNG-fake-2"

    # 另一个运营人帮同一个号重新扫码：拿到的是同一次扫码，版本号接着算、不从头来
    c = w.client("carol")
    assert c.post("/api/accounts/login", json=start, headers=H).json()["login_id"] == lid
    assert c.get(url).json()["qr_version"] == 2 and alice.get(url).json()["qr_version"] == 2
    # 负责人自己扫是另一次扫码（不是「只更新这个号」的模式），运营人看不到它
    own = w.client("bob").post("/api/accounts/login", json=start, headers=H).json()["login_id"]
    assert own != lid and alice.get(f"/api/accounts/login/{own}").status_code == 404
    w.users.add_user("dave", PW)
    assert w.client("dave").get(url).status_code == 404


def test_refresh_qr_endpoint_is_only_for_the_people_in_the_scan(tmp_path):
    """「换一张」：POST /api/accounts/login/{id}/refresh 交给 AccountManager.refresh_login；
    不是这次扫码的人当作不存在（404）；扫码已经结束 → 400 带原因（界面改成重新开始一次）。"""
    w = World(tmp_path, scanner=RefreshingQR)
    alice = w.client("alice")
    lid = alice.post("/api/accounts/login", json={"platform": "channels", "account_id": w.a1}, headers=H).json()["login_id"]
    calls = []
    real = w.manager.refresh_login
    w.manager.refresh_login = lambda login_id: calls.append(login_id)
    r = alice.post(f"/api/accounts/login/{lid}/refresh", headers=H)
    assert r.status_code == 200 and calls == [lid] and r.json()["state"] == "verify_required"
    assert "qr_version" in r.json()
    w.users.add_user("dave", PW)
    assert w.client("dave").post(f"/api/accounts/login/{lid}/refresh", headers=H).status_code == 404
    assert calls == [lid]
    w.manager.refresh_login = real
    over = alice.post(f"/api/accounts/login/{lid}/refresh", headers=H)      # 停在要验证：不能换
    assert over.status_code == 400 and over.json()["error"]
    assert alice.post("/api/accounts/login/nope/refresh", headers=H).status_code == 404


def test_verify_endpoint_rejects_any_password_field_and_never_echoes_it(tmp_path, caplog):
    """闸门 ④：网站是明文 http，提交验证的接口带了 password 就 400，值不转交、不写日志、不进回应。"""
    w = World(tmp_path, scanner=RefreshingQR)
    alice = w.client("alice")
    lid = alice.post("/api/accounts/login", json={"platform": "channels", "account_id": w.a1}, headers=H).json()["login_id"]
    url = f"/api/accounts/login/{lid}/verify"
    seen = []
    w.manager.submit_login_verification = lambda login_id, code=None: seen.append((login_id, code))
    with caplog.at_level("DEBUG"):
        for body in ({"password": "pw-secret-98765"}, {"code": "123456", "password": "pw-secret-98765"}, {"password": ""}):
            r = alice.post(url, json=body, headers=H)
            assert r.status_code == 400 and r.json()["error"] == "平台不收密码，请用短信验证码"
            assert "pw-secret-98765" not in r.text
    assert seen == [] and "pw-secret-98765" not in caplog.text
    assert alice.post(url, json={}, headers=H).status_code == 400
    ok = alice.post(url, json={"code": "123456"}, headers=H)
    assert ok.status_code == 200 and seen == [(lid, "123456")]


# ---- 第 1 轮修改（A 批） ----

def test_account_settings_never_show_the_owners_webhook(w):
    """账号设置页合并了负责人的个人设置，里面的通知地址带密钥：账号设置的回应对谁都不带 notify，只给一个布尔。"""
    w.storage.add_operators([w.b1], [w.alice])
    hook = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=secret-key-123"
    w.storage.set_setting(f"user:{w.bob}", "overrides", {"notify": {"webhook_url": hook}})
    w.manager.invalidate_config(None)
    alice = w.client("alice")
    url = f"/api/accounts/{w.b1}/settings"
    got = alice.get(url)
    assert got.status_code == 200 and "secret-key-123" not in got.text and "webhook" not in got.text
    assert "notify" not in got.json()["effective"] and got.json()["notify_configured"] is True
    put = alice.put(url, json={"overrides": {"limits": {"per_hour": 5}}}, headers=H)
    assert put.status_code == 200 and "secret-key-123" not in put.text and "notify" not in put.json()["effective"]
    assert put.json()["notify_configured"] is True
    for c in (w.client("bob"), w.client("boss")):
        assert "secret-key-123" not in c.get(url).text
    assert w.client("bob").get("/api/settings").json()["settings"]["notify"]["webhook_url"] == hook   # 自己的设置页照样有
    assert alice.get(f"/api/accounts/{w.a1}/settings").json()["notify_configured"] is False


def test_account_settings_view_says_page_based(w):
    """小红书号（用页面读评论）的设置回应带 page_based=True，视频号号是 False；页面靠它决定给不给「小红书同步」卡片。"""
    xhs, _ = w.storage.upsert_account("xiaohongshu", "xhs_p1", "小红书号", "", NOON, owner_id=w.alice)
    alice = w.client("alice")
    assert alice.get(f"/api/accounts/{xhs}/settings").json()["page_based"] is True
    assert alice.get(f"/api/accounts/{w.a1}/settings").json()["page_based"] is False


def test_account_settings_saves_and_resets_xhs_sync_keys(w):
    """小红书同步的三个键：能单独设置、effective 是新值；恢复默认后回到 300 / 3 / 关，overrides 里也没有了。"""
    xhs, _ = w.storage.upsert_account("xiaohongshu", "xhs_p2", "小红书号", "", NOON, owner_id=w.alice)
    alice = w.client("alice")
    url = f"/api/accounts/{xhs}/settings"
    keys = ("page_interval_seconds", "comment_pages", "reply_sub_comments")
    pick = lambda view: {k: view["effective"]["sync"][k] for k in keys}      # noqa: E731  sync 区还有别的键，只看这三个
    first = alice.get(url).json()
    assert pick(first) == {"page_interval_seconds": 300, "comment_pages": 3, "reply_sub_comments": False}
    put = alice.put(url, json={"overrides": {"sync": {"page_interval_seconds": 600, "comment_pages": 5,
                                                      "reply_sub_comments": True}}}, headers=H)
    assert put.status_code == 200, put.text
    assert pick(put.json()) == {"page_interval_seconds": 600, "comment_pages": 5, "reply_sub_comments": True}
    assert alice.get(url).json()["overrides"]["sync"]["page_interval_seconds"] == 600
    reset = alice.put(url, json={"reset": ["sync.page_interval_seconds", "sync.comment_pages",
                                           "sync.reply_sub_comments"]}, headers=H)
    assert reset.status_code == 200, reset.text
    assert pick(reset.json()) == pick(first)
    assert not reset.json()["overrides"].get("sync")


def test_operator_cannot_rebind_an_unbound_account(w):
    w.storage.add_operators([w.b1], [w.alice])
    bob, alice = w.client("bob"), w.client("alice")
    assert bob.delete(f"/api/accounts/{w.b1}", headers=H).json() == {"ok": True}
    w.scanner.uid, w.scanner.nickname = "v2_b1@finder", "B1号"
    start = {"platform": "channels", "account_id": w.b1}
    r = alice.post("/api/accounts/login", json=start, headers=H)
    assert r.status_code == 404 and r.json() == {"error": NOT_FOUND}
    assert w.storage.get_account(w.b1)["status"] == "unbound" and w.scanner.drivers == []
    # AccountManager 自己也挡：「只更新指定号」模式不接受解绑的号
    with pytest.raises(ActionError):
        w.manager.start_login("channels", account_id=w.b1, owner_id=w.bob, strict_target=True)
    assert w.scanner.drivers == []
    # 负责人自己可以重新绑回来
    lid = bob.post("/api/accounts/login", json=start, headers=H).json()["login_id"]
    assert bob.get(f"/api/accounts/login/{lid}").json()["state"] == "ok"
    assert w.storage.get_account(w.b1)["status"] == "active"


def test_operator_rescan_only_updates_that_account(w):
    w.storage.add_operators([w.b1], [w.alice])
    alice, bob = w.client("alice"), w.client("bob")
    start = {"platform": "channels", "account_id": w.b1}
    before = w.storage.list_accounts(include_unbound=True)

    for uid, nickname in (("v2_other@finder", "别的号"), ("v2_a1@finder", "偷改的名字")):
        w.scanner.uid, w.scanner.nickname = uid, nickname
        lid = alice.post("/api/accounts/login", json=start, headers=H).json()["login_id"]
        st = alice.get(f"/api/accounts/login/{lid}").json()
        assert st["state"] == "error" and st["error"] == "扫到的不是这个账号，请用这个号的手机扫码", uid
        assert st["account_id"] is None and st["nickname"] == ""
        assert w.scanner.drivers[-1].closed is True
    assert w.storage.list_accounts(include_unbound=True) == before      # 没新建、没更新任何号
    assert w.storage.find_account("channels", "v2_other@finder") is None
    assert w.storage.load_session(w.a1, w.cipher)["nickname"] == "A1号"  # 别的号的 cookie 没被换掉

    # 扫对了：照常更新这个号
    w.scanner.uid, w.scanner.nickname = "v2_b1@finder", "B1号"
    lid = alice.post("/api/accounts/login", json=start, headers=H).json()["login_id"]
    st = alice.get(f"/api/accounts/login/{lid}").json()
    assert st["state"] == "ok" and st["account_id"] == w.b1 and w.storage.get_account(w.b1)["owner_id"] == w.bob

    # 负责人照旧：扫到别的号就新增那个号（归负责人）
    w.scanner.uid, w.scanner.nickname = "v2_other@finder", "别的号"
    lid = bob.post("/api/accounts/login", json=start, headers=H).json()["login_id"]
    st = bob.get(f"/api/accounts/login/{lid}").json()
    assert st["state"] == "ok" and st["account_id"] != w.b1 and st["note"]
    assert w.storage.get_account(st["account_id"])["owner_id"] == w.bob


def test_operator_cannot_rescan_an_ownerless_account(w):
    orphan, _ = w.storage.upsert_account("channels", "v2_orphan@finder", "无主号", "", NOON)
    w.storage.add_operators([orphan], [w.alice])
    r = w.client("alice").post("/api/accounts/login", json={"platform": "channels", "account_id": orphan}, headers=H)
    assert r.status_code == 403 and r.json() == {"error": "这个号还没有负责人，请联系管理员"}
    assert w.scanner.drivers == []
    w.scanner.uid, w.scanner.nickname = "v2_orphan@finder", "无主号"
    r = w.client("boss").post("/api/accounts/login", json={"platform": "channels", "account_id": orphan}, headers=H)
    assert r.status_code == 200 and w.storage.get_account(orphan)["owner_id"] is None


@pytest.mark.parametrize("bad", ["直播\n号", "直‮播", "零宽​字", "制表\t符", "空\x00字", "连‍字"])
def test_remark_and_group_name_reject_control_chars(w, bad):
    alice = w.client("alice")
    r = alice.put(f"/api/accounts/{w.a1}/remark", json={"remark": bad}, headers=H)
    assert r.status_code == 400 and r.json()["error"] == "备注不能含换行或看不见的控制字符"
    r = alice.post("/api/groups", json={"name": bad}, headers=H)
    assert r.status_code == 400 and r.json()["error"] == "分组名不能含换行或看不见的控制字符"
    gid = alice.post("/api/groups", json={"name": "正常"}, headers=H).json()["id"]
    assert alice.put(f"/api/groups/{gid}", json={"name": bad}, headers=H).status_code == 400
    assert w.storage.get_account(w.a1)["remark"] == "" and [g["name"] for g in w.storage.list_groups()] == ["正常"]
    # 前后的空白（含换行）照常去掉
    assert alice.put(f"/api/accounts/{w.a1}/remark", json={"remark": "\n 直播号 \n"}, headers=H).json()["remark"] == \
        "直播号"


def test_group_limit_is_per_creator(w, monkeypatch):
    monkeypatch.setattr("sph_reply.web.MAX_GROUPS", 2)
    alice, bob = w.client("alice"), w.client("bob")
    for name in ("一", "二"):
        assert alice.post("/api/groups", json={"name": name}, headers=H).status_code == 200
    r = alice.post("/api/groups", json={"name": "三"}, headers=H)
    assert r.status_code == 400 and r.json()["error"] == "每人最多建 2 个分组"
    for name in ("四", "五"):
        assert bob.post("/api/groups", json={"name": name}, headers=H).status_code == 200    # 别人照样能建
    gid = w.storage.list_groups()[0]["id"]
    assert alice.delete(f"/api/groups/{gid}", headers=H).status_code == 200
    assert alice.post("/api/groups", json={"name": "三"}, headers=H).status_code == 200      # 删掉一个就又能建


def test_single_pause_and_sync_return_the_same_entry_as_overview(w):
    w.storage.add_operators([w.b1], [w.alice])
    w.storage.set_account_meta(w.a1, remark="直播号", attention="平台要求滑块验证，已暂停自动发送")
    for name in ("alice", "boss"):
        c = w.client(name)
        r = c.post(f"/api/accounts/{w.a1}/pause", json={"paused": True}, headers=H)
        assert r.status_code == 200 and r.json() == item(overview(c), w.a1), name
        assert r.json()["state"] == "attention" and r.json()["account"]["remark"] == "直播号"
        r = c.post(f"/api/accounts/{w.a1}/pause", json={"paused": False}, headers=H)     # 恢复：attention 清掉
        assert r.json() == item(overview(c), w.a1) and r.json()["state"] == "ok" and r.json()["account"]["attention"] == ""
        r = c.post(f"/api/accounts/{w.b1}/sync", headers=H)
        assert r.status_code == 200 and r.json() == item(overview(c), w.b1), name
        w.storage.set_account_meta(w.a1, attention="平台要求滑块验证，已暂停自动发送")
    assert item(overview(w.client("alice")), w.b1)["role"] == "operator"


# ---- 上线前统一修正波（A-M1、 遗留、A-M6、B-M2）----

def _scan(w, client, uid, nickname, **start):
    w.scanner.uid, w.scanner.nickname = uid, nickname
    lid = client.post("/api/accounts/login", json={"platform": "channels", **start}, headers=H).json()["login_id"]
    return client.get(f"/api/accounts/login/{lid}").json()


def test_owner_change_clears_attention_but_keeps_remark(w):
    """A-M1：换负责人（解绑后别人重新绑定、认领没有负责人的号、管理员转移）时清掉「需要处理」（写给前一个负责人的），
    备注留着（描述的是这个号）。同一个负责人绑回来不算换人，照旧留着。"""
    attention = "连续发送失败 3 次，已暂停自动发送"
    alice, bob, boss = w.client("alice"), w.client("bob"), w.client("boss")
    w.storage.set_account_meta(w.a1, attention=attention, remark="直播号")
    assert alice.delete(f"/api/accounts/{w.a1}", headers=H).status_code == 200
    assert _scan(w, alice, "v2_a1@finder", "A1号")["state"] == "ok"            # 同一个负责人绑回来：留着
    assert w.storage.get_account(w.a1)["attention"] == attention
    assert alice.delete(f"/api/accounts/{w.a1}", headers=H).status_code == 200
    assert _scan(w, bob, "v2_a1@finder", "A1号")["state"] == "ok"              # 换人绑定：清掉
    row = w.storage.get_account(w.a1)
    assert row["owner_id"] == w.bob and row["attention"] == "" and row["remark"] == "直播号"
    assert item(overview(bob), w.a1)["state"] == "ok"

    # 认领没有负责人的旧号
    orphan, _ = w.storage.upsert_account("channels", "v2_orphan@finder", "无主号", "", NOON)
    w.storage.set_account_meta(orphan, attention=attention, remark="老号")
    assert _scan(w, alice, "v2_orphan@finder", "无主号")["state"] == "ok"
    row = w.storage.get_account(orphan)
    assert row["owner_id"] == w.alice and row["attention"] == "" and row["remark"] == "老号"

    # 管理员转移：引擎没暂停时也清（以前只有「暂停中的引擎被恢复」那条路顺手清掉）
    w.storage.set_account_meta(w.b1, attention=attention, remark="门店号")
    assert not w.manager.engine(w.b1).paused
    assert boss.put(f"/api/admin/accounts/{w.b1}/owner", json={"user_id": w.alice}, headers=H).status_code == 200
    row = w.storage.get_account(w.b1)
    assert row["owner_id"] == w.alice and row["attention"] == "" and row["remark"] == "门店号"
    # 负责人没变的转移什么都不做
    w.storage.set_account_meta(w.b1, attention=attention)
    assert boss.put(f"/api/admin/accounts/{w.b1}/owner", json={"user_id": w.alice}, headers=H).status_code == 200
    assert w.storage.get_account(w.b1)["attention"] == attention


def test_bind_clears_operators_before_resetting_settings(w):
    """遗留：换人绑定时先清运营人、再清设置——缩短前运营人看得到新负责人设置的那段时间。"""
    carol = w.users.add_user("carol", PW)["id"]
    w.storage.add_operators([w.a1], [carol])
    calls = []
    for name in ("clear_operators", "reset_account_settings"):
        real = getattr(w.storage, name)
        setattr(w.storage, name, lambda aid, _real=real, _name=name: calls.append(_name) or _real(aid))
    alice, bob = w.client("alice"), w.client("bob")
    assert alice.delete(f"/api/accounts/{w.a1}", headers=H).status_code == 200
    assert _scan(w, bob, "v2_a1@finder", "A1号")["state"] == "ok"
    assert calls == ["clear_operators", "reset_account_settings"]
    assert w.storage.operator_map([w.a1]) == {}


def test_half_done_bind_is_completed_even_if_the_new_owner_unbinds_and_rebinds(w):
    """遗留：换人绑定写到一半断了（号已归新负责人，运营人还没清），新负责人先解绑、再自己重新绑——
    那次重新绑定负责人没变（不算换人）。补做标记时号是 unbound 也要照标记清运营人、清设置，再擦掉标记，
    不能让前一个负责人设的运营人永远留着。"""
    carol = w.users.add_user("carol", PW)["id"]
    w.storage.add_operators([w.a1], [carol])
    w.storage.set_setting(f"account:{w.a1}", "overrides", {"reply": {"mode": "auto"}})
    alice, bob, c = w.client("alice"), w.client("bob"), w.client("carol")
    assert alice.delete(f"/api/accounts/{w.a1}", headers=H).status_code == 200

    def lost(aid):
        raise DatabaseError("数据库操作失败：(2013, 'Lost connection')")

    w.storage.clear_operators = lost               # upsert 之后的第一句（清运营人）断线：写入不重试
    st = _scan(w, bob, "v2_a1@finder", "A1号")
    assert st["state"] == "error"
    del w.storage.clear_operators
    row = w.storage.get_account(w.a1)
    assert row["owner_id"] == w.bob and row["status"] == "active"             # upsert 已经生效
    assert w.storage.operator_map([w.a1]) == {w.a1: [carol]}                  # 运营人还没清
    marker = w.manager._pending_key("channels", "v2_a1@finder")
    assert w.storage.get_setting(*marker) is not None

    assert bob.delete(f"/api/accounts/{w.a1}", headers=H).status_code == 200  # 新负责人先解绑
    assert w.storage.get_account(w.a1)["status"] == "unbound"
    assert _scan(w, bob, "v2_a1@finder", "A1号")["state"] == "ok"             # 再自己绑回来
    assert w.storage.operator_map([w.a1]) == {}                               # 标记照做：运营人清掉了
    assert w.storage.get_setting(f"account:{w.a1}", "overrides") == {"reply": {"mode": "review"}}
    assert w.storage.get_setting(*marker) is None                             # 标记擦掉
    r = c.get(f"/api/accounts/{w.a1}/comments/1001")
    assert r.status_code == 404 and r.json() == {"error": NOT_FOUND}


def test_stale_marker_of_someone_else_is_dropped_without_touching_the_account(w):
    """标记里的负责人和现在对不上（那次 upsert 没生效）：照旧直接擦掉，什么都不做（unbound 的号也一样）。"""
    carol = w.users.add_user("carol", PW)["id"]
    w.storage.add_operators([w.a1], [carol])
    assert w.client("alice").delete(f"/api/accounts/{w.a1}", headers=H).status_code == 200
    marker = w.manager._pending_key("channels", "v2_a1@finder")
    w.storage.set_setting(*marker, {"uid": "v2_a1@finder", "owner": w.bob, "reset": True, "review": True,
                                    "claimed": False})
    w.manager._complete_pending_bind("channels", "v2_a1@finder")
    assert w.storage.get_setting(*marker) is None
    assert w.storage.operator_map([w.a1]) == {w.a1: [carol]} and w.storage.get_account(w.a1)["owner_id"] == w.alice


def test_batch_operators_sql_count_does_not_grow_with_accounts(w):
    """A-M6：批量设／拿掉运营人：改运营人一句 SQL、事件一句多行 INSERT（每个号一条），整个请求的 SQL 条数和号数无关。"""
    carol = w.users.add_user("carol", PW, display_name="卡罗")["id"]
    dave = w.users.add_user("dave", PW)["id"]
    many = [w.a2] + more_accounts(w, 8, w.bob)
    boss = w.client("boss")
    boss.get("/api/state")                                              # 鉴权缓存先热好
    log = SqlLog(w.storage.db)
    assert batch(boss, [w.a1, w.b1], "add_operators", [carol, dave]).json() == {"ok": [w.a1, w.b1], "failed": []}
    few = len(log.calls)
    log.clear()
    assert batch(boss, many, "add_operators", [carol, dave]).json() == {"ok": many, "failed": []}
    assert len(log.calls) == few, (few, len(log.calls))
    events_table = w.storage.db.t("events")
    writes = [s for s, _ in log.calls if s.lstrip().upper().startswith(("INSERT", "DELETE", "UPDATE"))]
    assert len([s for s in writes if "account_operators" in s]) == 1
    assert len([s for s in writes if s.startswith(f"INSERT INTO {events_table} ")]) == 1
    assert w.storage.operator_map(many) == {a: sorted([carol, dave]) for a in many}
    # 每个号一条事件：号的负责人在自己号的事件里看得到
    events = [e["message"] for e in w.storage.events(5, account_id=many[1])]
    assert events[0] == f"管理员 boss 给账号「{w.storage.get_account(many[1])['nickname']}」加了运营人：卡罗、dave"

    log.clear()
    assert batch(boss, [w.a1, w.b1], "remove_operators", [carol]).json() == {"ok": [w.a1, w.b1], "failed": []}
    few = len(log.calls)
    log.clear()
    assert batch(boss, many, "remove_operators", [carol]).json() == {"ok": many, "failed": []}
    assert len(log.calls) == few
    assert w.storage.operator_map(many) == {a: [dave] for a in many}
    assert w.storage.events(1, account_id=w.a2)[0]["message"] == "管理员 boss 拿掉了账号「A2号」的运营人：卡罗"


def test_batch_operators_failure_marks_every_account_and_changes_nothing(w, monkeypatch):
    """一句 SQL 改运营人：失败就整批没改，每个号都列成失败项（按传进来的顺序，和看不到的号排在一起）。"""
    carol = w.users.add_user("carol", PW)["id"]

    def down(pairs):
        raise DatabaseError("数据库操作失败：(2013, 'Lost connection')")

    monkeypatch.setattr(w.storage, "add_operator_pairs", down)
    r = batch(w.client("boss"), [w.a1, 9999, w.b1], "add_operators", [carol])
    assert r.status_code == 200
    assert r.json() == {"ok": [], "failed": [{"id": w.a1, "error": SERVER_ERROR}, {"id": 9999, "error": NOT_FOUND},
                                             {"id": w.b1, "error": SERVER_ERROR}]}
    assert w.storage.operator_map([w.a1, w.b1]) == {}


def test_state_entries_carry_role_like_overview(w):
    """B-M2：/api/state、/api/accounts 的每个号也带 role（和总览一致），外壳的「重新扫码」按它决定是不是运营人模式。
    不多查数据库：成员看得到的号不是自己负责的就是运营的。"""
    w.storage.add_operators([w.b1], [w.alice])
    alice, boss = w.client("alice"), w.client("boss")
    want = {w.a1: "owner", w.a2: "owner", w.b1: "operator"}
    assert {x["account"]["id"]: x["role"] for x in alice.get("/api/state?fresh=1").json()["accounts"]} == want
    assert {x["account"]["id"]: x["role"] for x in alice.get("/api/accounts?fresh=1").json()["items"]} == want
    assert {x["account"]["id"]: x["role"] for x in overview(alice)["items"]} == want
    everyone = {w.a1: "admin", w.a2: "admin", w.b1: "admin"}
    assert {x["account"]["id"]: x["role"] for x in boss.get("/api/state?fresh=1").json()["accounts"]} == everyone
    assert {x["account"]["id"]: x["role"] for x in overview(boss)["items"]} == everyone
    one = alice.get(f"/api/state?account={w.b1}&fresh=1").json()
    assert {x["account"]["id"]: x["role"] for x in one["accounts"]} == want
