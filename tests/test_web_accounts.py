"""多账号网页接口：平台使用者登录、各看各的号、管理员接口、按账号的评论操作，以及命令行把它们接起来。

全部用 SQLite Storage、DemoClient、假的扫码登录器；spawn 同步执行、不开线程、手动 tick。
三个使用者：管理员 boss、成员 alice（A1号、A2号）、成员 bob（B1号）。每个号同步后都有 1001、1003 两条待确认。
"""
import csv
import io
import json
import logging
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from sph_reply import auth, cli, notify
from sph_reply.accounts import AccountManager
from sph_reply.cli import main
from sph_reply.config import DEFAULT_PERSONAS, PLATFORMS, load_config, validate_user_patch
from sph_reply.crypto import SessionCipher
from sph_reply.db import connect_sqlite
from sph_reply.demo import DemoClient, DemoLoginDriver
from sph_reply.engine import Engine
from sph_reply.store import Storage
from sph_reply.users import UserService
from sph_reply.web import create_app

NOON = int(time.mktime((2026, 11, 11, 12, 0, 0, 0, 0, -1)))
H = {"X-Requested-With": "sph-reply"}
PW = "correct-horse-9"
NOT_FOUND = "找不到这个账号"
ADMIN_ONLY = "只有管理员可以操作"


class Clock:
    def __init__(self, now=NOON):
        self.now = now

    def __call__(self):
        return self.now


class Scanner:
    """登录器工厂：每次扫码都「扫到」现在设定的这个号。"""

    def __init__(self, uid="v2_new@finder", nickname="新号", verify=None, code=None):
        self.uid, self.nickname, self.verify, self.code = uid, nickname, verify, code
        self.drivers = []

    def __call__(self):
        driver = DemoLoginDriver(uid=self.uid, nickname=self.nickname, verify=self.verify, code=self.code)
        self.drivers.append(driver)
        return driver


def file_cfg(mode="review"):
    cfg = load_config()
    cfg["reply"].update(mode=mode, fallback_templates=["谢谢"])
    return cfg


class World:
    def __init__(self, tmp_path, scanner=None):
        self.clock = Clock()
        self.storage = Storage.sqlite()
        self.users = UserService(self.storage, clock=self.clock)
        self.boss = self.users.add_user("boss", PW, role="admin")["id"]
        self.alice = self.users.add_user("alice", PW)["id"]
        self.bob = self.users.add_user("bob", PW)["id"]
        self.cipher = SessionCipher(tmp_path / "session.key")
        self.a1 = self.bind("v2_a1@finder", "A1号", self.alice)
        self.a2 = self.bind("v2_a2@finder", "A2号", self.alice)
        self.b1 = self.bind("v2_b1@finder", "B1号", self.bob)
        self.scanner = scanner or Scanner()
        self.manager = AccountManager(self.storage, file_cfg(), client_factory=lambda platform: DemoClient(NOON),
                                      cipher=self.cipher, worker_id="w1", clock=self.clock, spawn=lambda fn: fn(),
                                      completer=None, login_drivers={"channels": self.scanner})
        self.manager.start(run_threads=False)
        for aid in (self.a1, self.a2, self.b1):
            self.manager.engine(aid).tick()
        self.app = create_app(self.manager, allowed_hosts={"testserver"}, users=self.users)

    def bind(self, uid, nickname, owner):
        aid, _ = self.storage.upsert_account("channels", uid, nickname, "", NOON, owner_id=owner)
        self.storage.save_session(aid, {"finder_username": uid, "nickname": nickname}, self.cipher, NOON)
        return aid

    def client(self, username=None, ip="testclient", password=PW):
        c = TestClient(self.app, client=(ip, 50000))
        if username:
            r = c.post("/api/auth/login", json={"username": username, "password": password}, headers=H)
            assert r.status_code == 200, r.text
        return c

    def status(self, aid, cid):
        return self.storage.view(aid).get(cid)["status"]

    def sent(self, aid):
        return self.manager.engine(aid).client.sent


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def login(c, username, password=PW, **headers):
    return c.post("/api/auth/login", json={"username": username, "password": password}, headers={**H, **headers})


def account_ids(state):
    return [x["account"]["id"] for x in state["accounts"]]


# ---- 登录与注册 ----

def test_pages_require_login(w):
    c = w.client()
    page = c.get("/", follow_redirects=False)
    assert page.status_code in (302, 303) and page.headers["location"] == "/login"
    for path in ("/api/state", "/api/comments", "/api/export.csv", "/api/admin/users", f"/api/accounts/{w.a1}/settings"):
        r = c.get(path)
        assert r.status_code == 401 and r.json() == {"error": "请先登录", "login": True}, path
    assert c.post("/api/pause", json={"paused": True}, headers=H).status_code == 401
    assert c.get("/static/app.js").status_code == 401
    assert w.manager.engine(w.a1).paused is False

    form = c.get("/login")
    assert form.status_code == 200 and "text/html" in form.headers["content-type"]
    for text in ("登录", "注册", "邀请码", "用户名", "显示名称", "再输入一次密码", '<script src="/static/login.js?v='):
        assert text in form.text, text
    assert "/static/app.js" not in form.text
    assert form.headers["x-frame-options"] == "DENY" and "script-src 'self'" in form.headers["content-security-policy"]
    js = c.get("/static/login.js")
    assert js.status_code == 200 and "/api/auth/login" in js.text and "/api/auth/register" in js.text
    assert c.get("/health").json()["ok"] is True

    c.cookies.set("sph_session", "made-up-token")
    assert c.get("/api/state").status_code == 401

    alice = w.client("alice")
    assert alice.get("/api/state").status_code == 200
    assert alice.get("/", follow_redirects=False).status_code == 200
    assert alice.get("/login", follow_redirects=False).headers["location"] == "/"
    assert alice.post("/api/auth/logout", headers=H).status_code == 200
    assert alice.get("/api/state").status_code == 401
    old_ui = w.client("alice")
    assert old_ui.post("/api/logout", headers=H).status_code == 200      # 旧界面的退出地址也能用
    assert old_ui.get("/api/state").status_code == 401


def test_register_with_invite_then_login(w):
    invite = w.users.create_invite(w.boss, note="新员工")
    c = w.client()
    bad = c.post("/api/auth/register", json={"invite": "WRONG-CODE", "username": "carol", "password": PW}, headers=H)
    assert bad.status_code == 400 and "邀请码" in bad.json()["error"]
    assert w.storage.find_user("carol") is None

    r = c.post("/api/auth/register", headers=H, json={"invite": invite["code"].lower(), "username": "Carol",
                                                      "password": PW, "display_name": "小卡"})
    assert r.status_code == 200, r.text
    assert r.json()["me"] == {"id": r.json()["me"]["id"], "username": "carol", "display_name": "小卡", "role": "member"}
    assert PW not in r.text and "hash" not in r.text
    cookie = r.headers["set-cookie"].lower()
    assert cookie.startswith("sph_session=") and "httponly" in cookie and "samesite=lax" in cookie
    assert "path=/" in cookie and "; secure" not in cookie
    assert c.get("/api/auth/me").json()["me"]["username"] == "carol"
    state = c.get("/api/state").json()
    assert state["accounts"] == [] and state["me"]["role"] == "member" and state["summary"]["todo"] == 0

    used = w.client().post("/api/auth/register", json={"invite": invite["code"], "username": "dave", "password": PW},
                           headers=H)
    assert used.status_code == 400 and w.storage.find_user("dave") is None
    again = w.client()
    assert login(again, "carol").status_code == 200 and again.get("/api/auth/me").json()["me"]["display_name"] == "小卡"


def test_wrong_password_five_times_locks_the_user(w):
    c = w.client(ip="198.51.100.7")
    for _ in range(5):
        r = login(c, "alice", "wrong-password")
        assert r.status_code == 401 and r.json()["error"] == "用户名或密码错误"
    locked = login(c, "alice")
    assert locked.status_code == 429 and "15 分钟" in locked.json()["error"]
    # 按「用户名＋来源地址」计：别的地址的本人照样能登录；X-Forwarded-For 不算数
    assert login(w.client(ip="203.0.113.9"), "alice").status_code == 200
    assert login(w.client(ip="198.51.100.7"), "alice", **{"X-Forwarded-For": "203.0.113.50"}).status_code == 429
    w.clock.now += 16 * 60
    assert login(c, "alice").status_code == 200


def test_change_password_keeps_this_session_and_ends_the_others(w):
    here, there = w.client("alice"), w.client("alice")
    wrong = here.post("/api/auth/password", json={"old": "not-it-123", "new": "new-password-1"}, headers=H)
    assert wrong.status_code == 400 and wrong.json()["error"] == "原密码不正确"
    r = here.post("/api/auth/password", json={"old": PW, "new": "new-password-1"}, headers=H)
    assert r.status_code == 200 and "new-password-1" not in r.text
    assert here.get("/api/state").status_code == 200 and there.get("/api/state").status_code == 401
    assert login(w.client(), "alice", "new-password-1").status_code == 200


def test_disabled_user_is_logged_out(w):
    alice, boss = w.client("alice"), w.client("boss")
    r = boss.put(f"/api/admin/users/{w.alice}", json={"status": "disabled"}, headers=H)
    assert r.status_code == 200 and r.json()["user"]["status"] == "disabled" and "password" not in r.text
    assert alice.get("/api/state").status_code == 401
    refused = login(w.client(), "alice")
    assert refused.status_code == 403 and refused.json()["error"] == "这个账号已停用，请联系管理员"
    assert boss.put(f"/api/admin/users/{w.alice}", json={"status": "active"}, headers=H).status_code == 200
    assert login(w.client(), "alice").status_code == 200


# ---- 账号范围 ----

def test_state_lists_accounts_and_can_focus_one(w):
    alice = w.client("alice")
    s = alice.get("/api/state").json()
    assert s["me"] == {"id": w.alice, "username": "alice", "display_name": "", "role": "member"}
    assert account_ids(s) == [w.a1, w.a2] and s["now"] == NOON and s["demo"] is False
    assert all(x["owner_id"] == w.alice and x["account"]["owner_id"] == w.alice for x in s["accounts"])
    assert all("owner_name" not in x and "owner_name" not in x["account"] for x in s["accounts"])
    assert s["account"] is None and s["summary"]["status"]["drafted"] == 4 and s["mode"] == "review"
    assert s["engine"]["paused"] is False and s["queue"] == [] and s["ai"]["configured"] is False
    assert {p["code"]: p["enabled"] for p in s["platforms"]} == {code: code == "channels" for code in PLATFORMS}
    assert s["platforms"][0] == {"code": "channels", "name": "视频号", "enabled": True}
    assert [x["account"]["id"] for x in alice.get("/api/accounts").json()["items"]] == [w.a1, w.a2]

    one = alice.get("/api/state", params={"account": w.a2}).json()
    assert one["account"]["id"] == w.a2 and one["account"]["nickname"] == "A2号"
    assert one["summary"]["status"]["drafted"] == 2 and one["engine"]["synced_ok"] is True
    assert alice.get("/api/state", params={"account": "nope"}).status_code == 404

    assert alice.post(f"/api/accounts/{w.a1}/pause", json={"paused": True}, headers=H).status_code == 200
    assert w.manager.engine(w.a1).paused is True and alice.get("/api/state").json()["engine"]["paused"] is False
    r = alice.post("/api/pause", json={"paused": True}, headers=H)
    assert r.status_code == 200 and r.json()["engine"]["paused"] is True
    assert w.manager.engine(w.a2).paused is True and w.manager.engine(w.b1).paused is False     # bob 的号不动


def test_account_send_passes_the_replies_checked_confirmation_through(w):
    """页面走的是按账号的发送接口；「到平台里看过、号主没回过」的确认要原样传到客户端。"""
    from sph_reply.client import RepliesUnreadable
    client = w.manager.engine(w.a1).client
    calls = []

    def reply(export_id, comment, content, person_checked=False):
        calls.append(person_checked)
        if not person_checked:
            raise RepliesUnreadable("这条已经有回复，读不到是谁回的（抖音返回错误 4），请到抖音里查看", code=-2)
        client.sent.append((export_id, comment["commentId"], content))

    client.reply = reply
    alice = w.client("alice")
    r = alice.post(f"/api/accounts/{w.a1}/comments/1001/send", json={"text": "谢谢你呀"}, headers=H)
    assert r.status_code == 409 and r.json()["confirm_kind"] == "replies_unread" and w.sent(w.a1) == []
    assert w.status(w.a1, "1001") == "flagged"
    r = alice.post(f"/api/accounts/{w.a1}/comments/1001/send", json={"text": "谢谢你呀", "confirm_replied": True},
                   headers=H)
    assert r.status_code == 200 and r.json()["status"] == "sent" and calls == [False, True]


def test_comment_actions_are_scoped_by_account(w):
    alice = w.client("alice")
    items = alice.get("/api/comments", params={"tab": "todo"}).json()["items"]
    assert sorted((i["account_id"], i["id"]) for i in items) == \
        sorted([(w.a1, "1001"), (w.a1, "1003"), (w.a2, "1001"), (w.a2, "1003")])
    assert {i["account_id"]: i["account_nickname"] for i in items} == {w.a1: "A1号", w.a2: "A2号"}
    only = alice.get("/api/comments", params={"tab": "todo", "account": w.a2}).json()
    assert {i["account_id"] for i in only["items"]} == {w.a2} and only["total"] == 2

    r = alice.post(f"/api/accounts/{w.a1}/comments/1001/send", json={"text": "谢谢你呀"}, headers=H)
    assert r.status_code == 200 and r.json()["status"] == "sent" and r.json()["account_id"] == w.a1
    assert w.sent(w.a1) == [("export_A", "1001", "谢谢你呀")] and w.sent(w.a2) == []
    assert w.status(w.a2, "1001") == "drafted"
    detail = alice.get(f"/api/accounts/{w.a2}/comments/1001").json()
    assert detail["status"] == "drafted" and detail["account_nickname"] == "A2号" and "fan" in detail

    assert alice.post(f"/api/accounts/{w.a2}/comments/1001/draft", json={"text": "改一下"}, headers=H).json()["draft"] == "改一下"
    assert w.storage.view(w.a1).get("1001")["draft"] == "谢谢你呀"
    assert alice.post(f"/api/accounts/{w.a2}/comments/1003/skip", headers=H).json()["status"] == "skipped"
    assert w.status(w.a1, "1003") == "drafted"
    assert alice.post(f"/api/accounts/{w.a1}/comments/approve-all", headers=H).json() == {"count": 1}
    assert w.status(w.a1, "1003") == "approved" and w.status(w.a2, "1001") == "drafted"
    assert alice.post(f"/api/accounts/{w.a1}/comments/1003/hold", headers=H).json()["status"] == "drafted"
    lead = alice.post(f"/api/accounts/{w.a2}/comments/1001/lead", json={"status": "done", "note": "已联系"}, headers=H)
    assert lead.json()["lead_status"] == "done" and w.storage.view(w.a1).get("1001")["lead_status"] == ""
    assert alice.post(f"/api/accounts/{w.a1}/comments/1005/ack", headers=H).status_code == 200
    assert alice.get(f"/api/accounts/{w.a1}/comments/nope").status_code == 404
    regen = alice.post(f"/api/accounts/{w.a2}/comments/1001/regenerate", json={"instruction": ""}, headers=H)
    assert regen.status_code == 400 and "AI" in regen.json()["error"]


def test_batch_actions_take_account_and_comment_pairs(w):
    alice = w.client("alice")
    pairs = [{"account_id": w.a1, "comment_id": "1001"}, {"account_id": w.a2, "comment_id": "1003"},
             {"account_id": w.a2, "comment_id": "nope"}]
    r = alice.post("/api/comments/batch", json={"action": "approve", "ids": pairs}, headers=H)
    assert r.status_code == 200 and r.json() == {"done": 2, "failed": 1}
    assert [w.status(w.a1, "1001"), w.status(w.a1, "1003")] == ["approved", "drafted"]
    assert [w.status(w.a2, "1001"), w.status(w.a2, "1003")] == ["drafted", "approved"]
    hold = alice.post("/api/comments/batch", json={"action": "hold", "ids": pairs[:1]}, headers=H)
    assert hold.json() == {"done": 1, "failed": 0} and w.status(w.a1, "1001") == "drafted"
    skip = alice.post("/api/comments/batch", json={"action": "skip", "ids": [pairs[0]]}, headers=H)
    assert skip.json()["done"] == 1 and w.status(w.a1, "1001") == "skipped" and w.status(w.a2, "1001") == "drafted"

    assert alice.post("/api/comments/batch", json={"action": "approve", "ids": ["1003"]}, headers=H).status_code == 400
    assert alice.post("/api/comments/batch", json={"action": "send", "ids": pairs[:1]}, headers=H).status_code == 400
    mixed = [{"account_id": w.a1, "comment_id": "1003"}, {"account_id": w.b1, "comment_id": "1001"}]
    r = alice.post("/api/comments/batch", json={"action": "approve", "ids": mixed}, headers=H)
    assert r.status_code == 404 and r.json()["error"] == NOT_FOUND
    assert w.status(w.a1, "1003") == "drafted" and w.status(w.b1, "1001") == "drafted"      # 整批都没做


def test_account_settings_override_and_reset(w):
    alice = w.client("alice")
    url = f"/api/accounts/{w.a1}/settings"
    g = alice.get(url).json()
    assert g["overrides"] == {} and g["persona_is_default"] is True
    assert g["effective"]["reply"]["mode"] == "review" and g["persona"] == load_config()["reply"]["persona"]

    r = alice.put(url, json={"overrides": {"reply": {"mode": "auto"}, "limits": {"per_hour": 5}},
                             "persona": "A1 专属人设"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["overrides"] == {"reply": {"mode": "auto", "persona": "A1 专属人设"}, "limits": {"per_hour": 5}}
    assert r.json()["effective"]["reply"]["mode"] == "auto" and r.json()["persona_is_default"] is False
    assert w.manager.engine(w.a1).cfg()["reply"]["persona"] == "A1 专属人设"
    assert w.manager.engine(w.a2).cfg()["reply"]["mode"] == "review"

    bad_key = alice.put(url, json={"overrides": {"filter": {"min_length": 3}}}, headers=H)
    assert bad_key.status_code == 400 and "不能单独设置" in bad_key.json()["error"]
    # 合起来不一致：这个号的最短间隔大于沿用的最长间隔（60 秒）
    clash = alice.put(url, json={"overrides": {"limits": {"min_delay_sec": 90}}}, headers=H)
    assert clash.status_code == 400 and clash.json()["error"] == "最长间隔不能小于最短间隔"
    assert alice.put("/api/settings", json={"limits": {"max_delay_sec": 30}}, headers=H).status_code == 200
    clash = alice.put(url, json={"overrides": {"limits": {"min_delay_sec": 40}}}, headers=H)
    assert clash.status_code == 400 and clash.json()["error"] == "最长间隔不能小于最短间隔"
    assert alice.get(url).json()["overrides"]["limits"] == {"per_hour": 5}

    # 自动模式下排进队列的回复：这个号切回「我确认后发」时要撤回
    alice.post(f"/api/accounts/{w.a1}/comments/approve-all", headers=H)
    assert w.status(w.a1, "1001") == "approved"
    back = alice.put(url, json={"overrides": {"reply": {"mode": "review"}}}, headers=H).json()
    assert back["held"] == 2 and w.status(w.a1, "1001") == "drafted"

    reset = alice.put(url, json={"reset": ["reply.mode", "reply.persona"]}, headers=H).json()
    assert reset["overrides"] == {"limits": {"per_hour": 5}} and reset["persona_is_default"] is True
    assert alice.put(url, json={"reset": ["web.port"]}, headers=H).status_code == 400


def test_settings_and_personas_are_per_user(w):
    alice, bob = w.client("alice"), w.client("bob")
    r = alice.put("/api/settings", json={"reply": {"mode": "auto", "persona": "偷偷改人设"}, "limits": {"per_hour": 7}},
                  headers=H)
    assert r.status_code == 200 and r.json()["settings"]["reply"]["mode"] == "auto" and r.json()["held"] == 0
    assert r.json()["released"] == 4            # 两个号待处理里的 4 条 AI 拟稿跟着排进发送队列
    # 人设只走 /api/personas：PUT /api/settings 里的 reply.persona 丢掉
    assert w.storage.get_setting(f"user:{w.alice}", "overrides") == {"reply": {"mode": "auto"}, "limits": {"per_hour": 7}}
    assert bob.get("/api/settings").json()["settings"]["reply"]["mode"] == "review"
    assert w.manager.engine(w.a1).cfg()["reply"]["mode"] == "auto"
    assert w.manager.engine(w.b1).cfg()["reply"]["mode"] == "review"

    p = alice.get("/api/personas").json()
    assert {"channels", "douyin", "taobao"} <= set(p) <= set(PLATFORMS) and all(v["is_default"] for v in p.values())
    assert p["douyin"]["persona"] == DEFAULT_PERSONAS["douyin"]
    r = alice.put("/api/personas", json={"platform": "channels", "persona": "我是爱丽丝的号"}, headers=H)
    assert r.status_code == 200 and r.json()["channels"] == {"persona": "我是爱丽丝的号", "is_default": False}
    assert bob.get("/api/personas").json()["channels"]["is_default"] is True
    assert w.manager.engine(w.a2).cfg()["reply"]["persona"] == "我是爱丽丝的号"
    assert w.manager.engine(w.b1).cfg()["reply"]["persona"] != "我是爱丽丝的号"
    assert alice.put("/api/personas", json={"platform": "douyin", "persona": "x"}, headers=H).status_code == 400
    assert alice.put("/api/personas", json={"platform": "weibo", "persona": "正常的人设"}, headers=H).status_code == 400
    reset = alice.put("/api/personas", json={"platform": "channels", "reset": True}, headers=H).json()
    assert reset["channels"]["is_default"] is True

    # 切回「我确认后发」：只撤回这个人的号里排好的回复
    alice.post(f"/api/accounts/{w.a1}/comments/approve-all", headers=H)
    bob.post(f"/api/accounts/{w.b1}/comments/approve-all", headers=H)
    back = alice.put("/api/settings", json={"reply": {"mode": "review"}}, headers=H).json()
    assert back["held"] == 4 and w.status(w.a1, "1001") == "drafted" and w.status(w.b1, "1001") == "approved"


def test_member_cannot_touch_other_users_accounts(w):
    alice = w.client("alice")
    b1 = w.b1
    bob_view = w.storage.view(b1)
    rule_id = bob_view.rule_add(["价格"], ["私信我"])
    shared_rule = bob_view.rule_add(["地址"], ["看主页"], shared=True)       # bob 所有号共用的规则
    quick_id = bob_view.quick_add("谢谢关注")
    bob_view.example_add("讲得好", "谢谢你")
    example_id = bob_view.examples(1)[0]["id"]

    def snapshot():
        view = w.storage.view(b1)
        return (w.storage.get_account(b1), w.storage.get_setting(f"account:{b1}", "overrides"),
                [dict(r) for r in view.all()], view.rules(), view.quick_replies(), view.examples(100))

    before = snapshot()
    calls = [
        ("get", f"/api/state?account={b1}", None), ("get", f"/api/comments?account={b1}", None),
        ("get", f"/api/accounts/{b1}/comments/1001", None),
        ("post", f"/api/accounts/{b1}/comments/1001/send", {"text": "偷发"}),
        ("post", f"/api/accounts/{b1}/comments/1001/draft", {"text": "偷改"}),
        ("post", f"/api/accounts/{b1}/comments/1001/hold", None),
        ("post", f"/api/accounts/{b1}/comments/1001/skip", None),
        ("post", f"/api/accounts/{b1}/comments/1001/regenerate", {"instruction": ""}),
        ("post", f"/api/accounts/{b1}/comments/1001/lead", {"status": "done"}),
        ("post", f"/api/accounts/{b1}/comments/1001/ack", None),
        ("post", f"/api/accounts/{b1}/comments/approve-all", None),
        ("post", f"/api/accounts/{b1}/pause", {"paused": True}),
        ("post", f"/api/accounts/{b1}/sync", None),
        ("get", f"/api/accounts/{b1}/settings", None),
        ("put", f"/api/accounts/{b1}/settings", {"overrides": {"reply": {"mode": "auto"}}}),
        ("delete", f"/api/accounts/{b1}", None),
        ("post", "/api/accounts/login", {"platform": "channels", "account_id": b1}),
        ("get", f"/api/accounts/{b1}/rules", None),
        ("post", f"/api/accounts/{b1}/rules", {"keywords": "价格", "answers": "私信我"}),
        ("put", f"/api/accounts/{b1}/rules/{rule_id}", {"enabled": False}),
        ("delete", f"/api/accounts/{b1}/rules/{rule_id}", None),
        ("delete", f"/api/accounts/{b1}/rules/{shared_rule}", None),
        ("get", f"/api/accounts/{b1}/quick-replies", None),
        ("post", f"/api/accounts/{b1}/quick-replies", {"text": "谢谢"}),
        ("delete", f"/api/accounts/{b1}/quick-replies/{quick_id}", None),
        ("get", f"/api/accounts/{b1}/examples", None),
        ("delete", f"/api/accounts/{b1}/examples/{example_id}", None),
        ("post", f"/api/accounts/{b1}/try", {"comment": "多少钱"}),
        ("get", f"/api/export.csv?account={b1}", None), ("get", f"/api/stats?account={b1}", None),
        ("get", f"/api/posts?account={b1}", None), ("get", f"/api/events?account={b1}", None),
        ("post", "/api/comments/batch", {"action": "skip", "ids": [{"account_id": b1, "comment_id": "1001"}]}),
        ("get", "/api/accounts/9999/comments/1001", None),      # 不存在的号：同一个回答，不泄露存不存在
    ]
    for method, path, body in calls:
        r = alice.request(method, path, json=body, headers=H)
        assert r.status_code == 404 and r.json() == {"error": NOT_FOUND}, (method, path, r.text)
    # 拿 bob 的规则、话术、范例 id 从自己的号下手也不行：自己的号看不到它们
    own = f"/api/accounts/{w.a1}"
    for method, path, body in [("put", f"{own}/rules/{rule_id}", {"enabled": False}),
                               ("delete", f"{own}/rules/{rule_id}", None), ("delete", f"{own}/rules/{shared_rule}", None),
                               ("delete", f"{own}/quick-replies/{quick_id}", None),
                               ("delete", f"{own}/examples/{example_id}", None)]:
        assert alice.request(method, path, json=body, headers=H).status_code == 404, (method, path)
    assert shared_rule not in [r["id"] for r in alice.get(f"{own}/rules").json()["items"]]
    assert snapshot() == before and w.sent(b1) == [] and w.manager.engine(b1).paused is False
    assert w.scanner.drivers == []

    # 「全部」只有自己的号
    assert {i["account_id"] for i in alice.get("/api/comments", params={"tab": "all"}).json()["items"]} == {w.a1, w.a2}
    assert {p["account_id"] for p in alice.get("/api/posts").json()["items"]} == {w.a1, w.a2}
    w.storage.log("warn", "系统事件：只给管理员看")
    events = alice.get("/api/events").json()["items"]
    assert events and all(e["account_id"] in (w.a1, w.a2) for e in events)
    csv_text = alice.get("/api/export.csv").content.decode("utf-8-sig")
    assert sorted(r[0] for r in csv.reader(io.StringIO(csv_text)) if r[1:2] == ["1001"]) == ["A1号", "A2号"]
    # 自己的号照常能操作
    assert alice.post(f"/api/accounts/{w.a1}/comments/1001/skip", headers=H).status_code == 200


def test_member_without_accounts_sees_nothing_of_others(w):
    w.users.add_user("carol", PW)
    w.storage.log("warn", "系统事件：只给管理员看")
    carol = w.client("carol")
    comments = carol.get("/api/comments", params={"tab": "all"}).json()
    assert comments == {"items": [], "total": 0}
    assert carol.get("/api/events").json() == {"items": []}
    assert carol.get("/api/posts").json() == {"items": []}
    assert carol.get("/api/export.csv").content.decode("utf-8-sig").strip().count("\n") == 0     # 只有表头
    stats = carol.get("/api/stats").json()
    assert stats["outcome"]["total"] == 0 and stats["top_fans"] == [] and all(d["new"] == 0 for d in stats["days"])
    state = carol.get("/api/state").json()
    assert state["accounts"] == [] and state["summary"]["status"]["drafted"] == 0 and state["queue"] == []
    assert carol.get("/api/comments", params={"user": w.bob}).json()["total"] == 0     # member 给 user= 也没用


def test_admin_sees_every_users_accounts_and_can_filter_by_user(w):
    boss = w.client("boss")
    s = boss.get("/api/state").json()
    assert account_ids(s) == [w.a1, w.a2, w.b1] and s["me"]["role"] == "admin"
    assert {x["account"]["id"]: x["owner_name"] for x in s["accounts"]} == {w.a1: "alice", w.a2: "alice", w.b1: "bob"}
    assert s["summary"]["status"]["drafted"] == 6
    only_bob = boss.get("/api/state", params={"user": w.bob}).json()
    assert account_ids(only_bob) == [w.b1] and only_bob["summary"]["status"]["drafted"] == 2
    items = boss.get("/api/comments", params={"tab": "todo", "user": w.alice}).json()["items"]
    assert {i["account_id"] for i in items} == {w.a1, w.a2}
    assert boss.get(f"/api/accounts/{w.b1}/comments/1001").status_code == 200
    assert boss.post(f"/api/accounts/{w.b1}/comments/1001/skip", headers=H).json()["status"] == "skipped"
    w.storage.log("warn", "系统事件：只给管理员看")
    assert any(e["account_id"] is None for e in boss.get("/api/events").json()["items"])
    assert all(e["account_id"] is not None for e in boss.get("/api/events", params={"user": w.bob}).json()["items"])

    # 管理员帮 bob 更新登录：号还是 bob 的；管理员自己新绑的号归管理员
    w.scanner.uid, w.scanner.nickname = "v2_b1@finder", "B1号"
    lid = boss.post("/api/accounts/login", json={"platform": "channels", "account_id": w.b1}, headers=H).json()["login_id"]
    assert boss.get(f"/api/accounts/login/{lid}").json()["state"] == "ok"
    assert w.storage.get_account(w.b1)["owner_id"] == w.bob
    w.scanner.uid, w.scanner.nickname = "v2_boss@finder", "老板的号"
    lid = boss.post("/api/accounts/login", json={"platform": "channels"}, headers=H).json()["login_id"]
    mine = boss.get(f"/api/accounts/login/{lid}").json()
    assert mine["state"] == "ok" and w.storage.get_account(mine["account_id"])["owner_id"] == w.boss


def test_admin_endpoints_refuse_members(w):
    alice = w.client("alice")
    calls = [("get", "/api/admin/users", None), ("put", f"/api/admin/users/{w.bob}", {"status": "disabled"}),
             ("post", f"/api/admin/users/{w.bob}/reset-password", None), ("get", "/api/admin/invites", None),
             ("post", "/api/admin/invites", {"note": "偷发邀请码"}), ("delete", "/api/admin/invites/ABCD1234", None),
             ("put", f"/api/admin/accounts/{w.b1}/owner", {"user_id": w.alice}),
             ("delete", f"/api/admin/users/{w.bob}", None)]
    for method, path, body in calls:
        r = alice.request(method, path, json=body, headers=H)
        assert r.status_code == 403 and r.json() == {"error": ADMIN_ONLY}, (method, path)
    assert w.storage.get_account(w.b1)["owner_id"] == w.bob and w.storage.get_user(w.bob)["status"] == "active"
    assert w.users.list_invites() == []
    assert login(w.client(), "bob").status_code == 200       # 密码没被重设


def test_admin_manages_users_invites_and_owners(w):
    boss = w.client("boss")
    users = boss.get("/api/admin/users").json()["items"]
    assert [u["username"] for u in users] == ["boss", "alice", "bob"]
    assert set(users[1]) == {"id", "username", "display_name", "role", "status", "accounts", "last_login_at",
                             "created_at"}
    assert users[1]["accounts"] == 2 and "password" not in json.dumps(users) and "hash" not in json.dumps(users)
    assert boss.put("/api/admin/users/999", json={"status": "disabled"}, headers=H).status_code == 404
    assert boss.put(f"/api/admin/users/{w.bob}", json={"role": "boss"}, headers=H).status_code == 400

    reset = boss.post(f"/api/admin/users/{w.bob}/reset-password", headers=H)
    temp = reset.json()["temp_password"]
    assert reset.status_code == 200 and reset.headers["cache-control"] == "no-store"
    assert login(w.client(), "bob").status_code == 401 and login(w.client(), "bob", temp).status_code == 200

    shared = boss.post("/api/admin/invites", json={"note": "员工共用", "code": "Team-2026", "days": None,
                                                   "max_uses": None}, headers=H)
    assert shared.status_code == 200 and shared.json() == {"code": "TEAM-2026", "expires_at": None, "max_uses": None}
    once = boss.post("/api/admin/invites", json={}, headers=H).json()
    assert once["expires_at"] == NOON + 7 * 86400 and once["max_uses"] == 1
    assert boss.post("/api/admin/invites", json={"code": "team-2026"}, headers=H).status_code == 400
    listed = {i["code"]: i for i in boss.get("/api/admin/invites").json()["items"]}
    assert set(listed) == {"TEAM-2026", once["code"]}
    assert {"code", "note", "expires_at", "max_uses", "use_count", "revoked", "used_by_names"} <= set(listed["TEAM-2026"])
    assert w.client().post("/api/auth/register", json={"invite": "team-2026", "username": "erin", "password": PW},
                           headers=H).status_code == 200
    listed = {i["code"]: i for i in boss.get("/api/admin/invites").json()["items"]}
    assert listed["TEAM-2026"]["use_count"] == 1 and listed["TEAM-2026"]["used_by_names"] == ["erin"]
    assert boss.delete("/api/admin/invites/team-2026", headers=H).status_code == 200
    assert {i["code"]: i for i in boss.get("/api/admin/invites").json()["items"]}["TEAM-2026"]["revoked"]
    assert boss.delete("/api/admin/invites/NOPE-0000", headers=H).status_code == 404

    nobody = boss.put(f"/api/admin/accounts/{w.b1}/owner", json={"user_id": 999}, headers=H)
    assert nobody.status_code == 404 and nobody.json()["error"] == "找不到这个用户"
    assert w.storage.get_account(w.b1)["owner_id"] == w.bob
    assert boss.put("/api/admin/accounts/9999/owner", json={"user_id": w.alice}, headers=H).status_code == 404
    moved = boss.put(f"/api/admin/accounts/{w.b1}/owner", json={"user_id": w.alice}, headers=H)
    assert moved.status_code == 200 and w.storage.get_account(w.b1)["owner_id"] == w.alice
    assert w.b1 in account_ids(w.client("alice").get("/api/state").json())
    assert account_ids(w.client("bob", password=temp).get("/api/state").json()) == []


def test_admin_invite_list_shows_unfinished_registrations(w):
    """注册中途挂掉：次数算了、却没记到是谁用的。列表照样能看、还能作废，不会出错。"""
    boss = w.client("boss")
    code = boss.post("/api/admin/invites", json={"note": "卡住的"}, headers=H).json()["code"]
    assert w.storage.claim_invite(code, NOON)
    item = {i["code"]: i for i in boss.get("/api/admin/invites").json()["items"]}[code]
    assert item["use_count"] == 1 and item["used_by_names"] == [] and item["status"] == "pending"
    assert item["unrecorded"] == 1
    assert boss.delete(f"/api/admin/invites/{code}", headers=H).status_code == 200
    assert {i["code"]: i for i in boss.get("/api/admin/invites").json()["items"]}[code]["status"] == "revoked"


def test_last_admin_cannot_be_disabled(w):
    boss = w.client("boss")
    me = boss.put(f"/api/admin/users/{w.boss}", json={"status": "disabled"}, headers=H)
    assert me.status_code == 400 and me.json()["error"] == "不能修改自己的状态"
    demote = boss.put(f"/api/admin/users/{w.boss}", json={"role": "member"}, headers=H)
    assert demote.status_code == 400 and demote.json()["error"] == "不能修改自己的角色"
    assert w.storage.get_user(w.boss)["role"] == "admin" and w.storage.get_user(w.boss)["status"] == "active"

    assert boss.put(f"/api/admin/users/{w.alice}", json={"role": "admin"}, headers=H).status_code == 200
    alice = w.client("alice")
    assert alice.put(f"/api/admin/users/{w.boss}", json={"role": "member"}, headers=H).status_code == 200
    assert boss.get("/api/admin/users").status_code == 403         # 角色每次现查：降级立刻生效
    assert alice.put(f"/api/admin/users/{w.alice}", json={"status": "disabled"}, headers=H).status_code == 400
    assert w.storage.count_users(role="admin", status="active") == 1


def test_user_update_checks_both_fields_before_changing_anything(w):
    boss = w.client("boss")
    bad = boss.put(f"/api/admin/users/{w.bob}", json={"role": "admin", "status": "frozen"}, headers=H)
    assert bad.status_code == 400 and w.storage.get_user(w.bob)["role"] == "member"
    me = boss.put(f"/api/admin/users/{w.boss}", json={"role": "member", "status": "disabled"}, headers=H)
    assert me.status_code == 400
    assert (w.storage.get_user(w.boss)["role"], w.storage.get_user(w.boss)["status"]) == ("admin", "active")
    both = boss.put(f"/api/admin/users/{w.bob}", json={"role": "admin", "status": "disabled"}, headers=H)
    assert both.status_code == 200 and (both.json()["user"]["role"], both.json()["user"]["status"]) == ("admin", "disabled")


def test_disabling_a_user_pauses_their_accounts(w):
    boss = w.client("boss")
    assert boss.put(f"/api/admin/users/{w.alice}", json={"status": "disabled"}, headers=H).status_code == 200
    assert w.manager.engine(w.a1).paused is True and w.manager.engine(w.a2).paused is True
    assert w.manager.engine(w.b1).paused is False
    assert boss.put(f"/api/admin/users/{w.alice}", json={"status": "active"}, headers=H).status_code == 200
    assert w.manager.engine(w.a1).paused is True and w.manager.engine(w.a2).paused is True    # 不自动恢复
    alice = w.client("alice")
    assert alice.post("/api/pause", json={"paused": False}, headers=H).json()["engine"]["paused"] is False


def test_admin_deletes_a_user_and_unbinds_their_accounts(w):
    """删除用户：名下的号一起解绑（历史评论留着、号变成没有负责人），会话、运营人身份、个人设置都清掉。"""
    boss, alice = w.client("boss"), w.client("alice")
    w.storage.add_operators([w.b1], [w.alice])                   # alice 也是 bob 那个号的运营人
    w.storage.set_setting(f"user:{w.alice}", "overrides", {"reply": {"mode": "auto"}})
    w.storage.set_setting(f"user:{w.alice}:platform:channels", "overrides", {"reply": {"persona": "小助手"}})

    me = boss.delete(f"/api/admin/users/{w.boss}", headers=H)
    assert me.status_code == 400 and me.json()["error"] == "不能删除自己"
    assert boss.delete("/api/admin/users/999", headers=H).status_code == 404

    r = boss.delete(f"/api/admin/users/{w.alice}", headers=H)
    assert r.status_code == 200 and r.json() == {"ok": True, "unbound": 2}
    assert w.storage.get_user(w.alice) is None
    assert alice.get("/api/state").status_code == 401             # 已经登录的地方马上退出
    assert login(w.client(), "alice").status_code == 401
    for aid in (w.a1, w.a2):
        acct = w.storage.get_account(aid)
        assert acct["status"] == "unbound" and acct["owner_id"] is None
        assert w.storage.load_session(aid, w.cipher) is None
        assert w.storage.view(aid).get("1001") is not None        # 历史评论留着
    assert not w.storage.operator_map([w.b1]).get(w.b1)
    assert w.storage.get_setting(f"user:{w.alice}", "overrides") is None
    assert w.storage.get_setting(f"user:{w.alice}:platform:channels", "overrides") is None
    b1 = w.storage.get_account(w.b1)
    assert b1["status"] != "unbound" and b1["owner_id"] == w.bob and w.manager.engine(w.b1).paused is False
    assert [u["username"] for u in boss.get("/api/admin/users").json()["items"]] == ["boss", "bob"]
    assert boss.delete(f"/api/admin/users/{w.alice}", headers=H).status_code == 404


def test_a_deleted_user_still_counts_on_the_invite_they_used(w):
    invite = w.users.create_invite(w.boss)
    reg = w.client().post("/api/auth/register", json={"invite": invite["code"], "username": "carol", "password": PW},
                          headers=H)
    assert reg.status_code == 200
    carol = w.storage.find_user("carol")["id"]
    boss = w.client("boss")
    assert boss.delete(f"/api/admin/users/{carol}", headers=H).json() == {"ok": True, "unbound": 0}
    item = {i["code"]: i for i in boss.get("/api/admin/invites").json()["items"]}[invite["code"]]
    assert item["used_by_names"] == ["已删除的用户"] and item["status"] == "used_up" and item["unrecorded"] == 0


def test_registration_still_counts_when_the_auto_login_is_locked(w):
    invite = w.users.create_invite(w.boss)
    c = w.client(ip="198.51.100.20")
    for _ in range(5):
        assert login(c, "carol", "wrong-password").status_code == 401
    r = c.post("/api/auth/register", json={"invite": invite["code"], "username": "carol", "password": PW}, headers=H)
    assert r.status_code == 200 and r.json() == {"registered": True, "login": False, "message": "注册成功，请登录"}
    assert "set-cookie" not in r.headers and w.storage.find_user("carol") is not None
    assert c.get("/api/state").status_code == 401
    assert login(w.client(ip="203.0.113.77"), "carol").status_code == 200
    assert "login === false" in c.get("/static/login.js").text           # 登录页会切到「登录」并显示这句


def test_admin_can_refresh_an_ownerless_account_and_uses_their_own_login_quota(tmp_path):
    w = World(tmp_path, scanner=Scanner(uid="v2_orphan@finder", nickname="无主号", verify="sms", code="111111"))
    orphan, _ = w.storage.upsert_account("channels", "v2_orphan@finder", "无主号", "", NOON)    # 没有擁有者
    boss, alice = w.client("boss"), w.client("alice")
    start = {"platform": "channels"}
    assert alice.post("/api/accounts/login", json={**start, "account_id": orphan}, headers=H).status_code == 404

    first = boss.post("/api/accounts/login", json={**start, "account_id": orphan}, headers=H)
    assert first.status_code == 200, first.text
    ids = [first.json()["login_id"]] + [
        boss.post("/api/accounts/login", json={**start, "account_id": aid}, headers=H).json()["login_id"]
        for aid in (w.a1, w.b1)]
    assert all(boss.get(f"/api/accounts/login/{i}").json()["state"] == "verify_required" for i in ids)
    again = boss.post("/api/accounts/login", json={**start, "account_id": w.a1}, headers=H).json()
    assert again["login_id"] == ids[1]                                          # 同一个号：还是那一次扫码
    full = boss.post("/api/accounts/login", json=start, headers=H)
    assert full.status_code == 400                                              # 管理员自己的名额（3 次）用完了
    # 管理员替别人扫码不占那个人的名额：alice 照样能同时开 3 次
    for target in (w.a1, w.a2, None):
        r = alice.post("/api/accounts/login", json={**start, "account_id": target}, headers=H)
        assert r.status_code == 200, (target, r.text)

    done = boss.post(f"/api/accounts/login/{ids[0]}/verify", json={"code": "111111"}, headers=H).json()
    assert done["state"] == "ok" and done["account_id"] == orphan
    assert w.storage.get_account(orphan)["owner_id"] is None                    # 更新登录不改擁有者
    assert w.storage.get_account(w.b1)["owner_id"] == w.bob
    assert boss.post("/api/accounts/login", json=start, headers=H).status_code == 200     # 腾出名额了


def test_login_endpoints_refuse_platforms_not_yet_supported(w):
    alice, bob = w.client("alice"), w.client("bob")
    soon = alice.post("/api/accounts/login", json={"platform": "douyin"}, headers=H)
    assert soon.status_code == 400 and "即将支持" in soon.json()["error"]
    unknown = alice.post("/api/accounts/login", json={"platform": "weibo"}, headers=H)
    assert unknown.status_code == 400 and unknown.json()["error"] == "未知的平台"
    assert alice.post("/api/accounts/login", json={"platform": 3}, headers=H).status_code == 400
    assert w.scanner.drivers == []

    r = alice.post("/api/accounts/login", json={"platform": "channels"}, headers=H)
    lid = r.json()["login_id"]
    st = alice.get(f"/api/accounts/login/{lid}").json()
    assert st["state"] == "ok" and st["nickname"] == "新号" and st["verify_kind"] is None and "owner_id" not in st
    assert w.storage.get_account(st["account_id"])["owner_id"] == w.alice
    assert st["account_id"] in account_ids(alice.get("/api/state").json())
    assert alice.get(f"/api/accounts/login/{lid}/qr.png").headers["content-type"] == "image/png"
    # 只有发起的人看得到这次登录
    assert bob.get(f"/api/accounts/login/{lid}").status_code == 404
    assert bob.get(f"/api/accounts/login/{lid}/qr.png").status_code == 404
    assert alice.get("/api/accounts/login/no-such-login").status_code == 404


def test_login_verification_is_relayed_and_never_logged(tmp_path, caplog):
    w = World(tmp_path, scanner=Scanner(uid="v2_verify@finder", nickname="验证号", verify="sms", code="246810"))
    alice, bob = w.client("alice"), w.client("bob")
    caplog.set_level(logging.DEBUG)
    lid = alice.post("/api/accounts/login", json={"platform": "channels"}, headers=H).json()["login_id"]
    st = alice.get(f"/api/accounts/login/{lid}").json()
    assert st["state"] == "verify_required" and st["verify_kind"] == "sms"

    assert bob.post(f"/api/accounts/login/{lid}/verify", json={"code": "246810"}, headers=H).status_code == 404
    assert alice.get(f"/api/accounts/login/{lid}").json()["state"] == "verify_required"
    wrong = alice.post(f"/api/accounts/login/{lid}/verify", json={"code": "999999"}, headers=H)
    assert wrong.status_code == 200 and wrong.json()["state"] == "verify_required" and wrong.json()["error"]
    assert "999999" not in wrong.text
    ok = alice.post(f"/api/accounts/login/{lid}/verify", json={"code": "246810"}, headers=H)
    assert ok.status_code == 200 and ok.json()["state"] == "ok" and "246810" not in ok.text
    assert alice.post(f"/api/accounts/login/{lid}/verify", json={"code": "1"}, headers=H).status_code == 400
    assert alice.post(f"/api/accounts/login/{lid}/verify", json={"code": 123456}, headers=H).status_code == 400
    assert [a["uid"] for a in w.storage.list_accounts(owner_id=w.alice)][-1] == "v2_verify@finder"
    events = " ".join(e["message"] for e in w.storage.events(500))
    for secret in ("246810", "999999"):
        assert secret not in caplog.text and secret not in events


def test_unbind_hides_the_account_and_its_history_everywhere(w):
    """解绑的号不在任何板块出现（「账号解绑了还是可以看到」）：评论、线索、总览数字、趋势、
    记录、导出的「全部账号」都只算还绑着的号；管理员看「全部」照旧有系统事件。数据留着，重新绑回同一个号就回来。"""
    alice, bob, boss = w.client("alice"), w.client("bob"), w.client("boss")
    assert alice.delete(f"/api/accounts/{w.a2}", headers=H).json() == {"ok": True}
    assert w.storage.get_account(w.a2)["status"] == "unbound"
    state = alice.get("/api/state").json()
    assert account_ids(state) == [w.a1] and state["summary"]["status"]["drafted"] == 2
    assert [x["account"]["id"] for x in alice.get("/api/accounts").json()["items"]] == [w.a1]
    assert alice.get("/api/state", params={"account": w.a2}).status_code == 404
    for tab in ("all", "todo"):
        listed = alice.get("/api/comments", params={"tab": tab}).json()
        only_a1 = alice.get("/api/comments", params={"tab": tab, "account": w.a1}).json()
        assert {i["account_id"] for i in listed["items"]} == {w.a1} and listed["total"] == only_a1["total"] > 0
    assert alice.get("/api/stats").json() == alice.get("/api/stats", params={"account": w.a1}).json()
    events = alice.get("/api/events").json()["items"]
    assert events and {e["account_id"] for e in events} == {w.a1}
    csv_text = alice.get("/api/export.csv").content.decode("utf-8-sig")
    assert sorted(r[0] for r in csv.reader(io.StringIO(csv_text)) if r[1:2] == ["1001"]) == ["A1号"]
    # 管理员一样看不到；「全部」照旧有没有账号的系统事件
    w.storage.log("warn", "系统事件：只给管理员看")
    assert boss.get("/api/state").json()["summary"]["status"]["drafted"] == 4
    assert {i["account_id"] for i in boss.get("/api/comments", params={"tab": "all"}).json()["items"]} == {w.a1, w.b1}
    assert {i["account_id"] for i in boss.get("/api/comments", params={"user": w.alice}).json()["items"]} == {w.a1}
    admin_events = boss.get("/api/events").json()["items"]
    assert any(e["account_id"] is None for e in admin_events) and w.a2 not in {e["account_id"] for e in admin_events}
    assert w.a2 not in {e["account_id"] for e in boss.get("/api/events", params={"user": w.alice}).json()["items"]}
    # 直接打开评论的链接还认得（负责人），但不能再发
    assert alice.get(f"/api/accounts/{w.a2}/comments/1001").json()["account_nickname"] == "A2号"
    assert alice.post(f"/api/accounts/{w.a2}/comments/1001/send", json={"text": "还能发吗"}, headers=H).status_code == 400
    assert bob.get(f"/api/accounts/{w.a2}/comments/1001").status_code == 404
    # 重新绑回同一个号：历史回来
    w.storage.upsert_account("channels", "v2_a2@finder", "A2号", "", NOON, owner_id=w.alice)
    assert {i["account_id"] for i in alice.get("/api/comments", params={"tab": "all"}).json()["items"]} == {w.a1, w.a2}


def test_works_of_an_unbound_account_leave_the_works_page(w):
    """解绑的号不再同步，它的作品不再列在作品页（换绑了另一个视频号，旧号的作品还混在里面：
    「我明扫的是这个号为什么会出现其他的作品」）。评论也不再留在「全部」里。"""
    alice, boss = w.client("alice"), w.client("boss")
    assert {p["account_id"] for p in alice.get("/api/posts").json()["items"]} == {w.a1, w.a2}
    assert alice.delete(f"/api/accounts/{w.a2}", headers=H).json() == {"ok": True}
    assert {p["account_id"] for p in alice.get("/api/posts").json()["items"]} == {w.a1}
    assert w.a2 not in {p["account_id"] for p in boss.get("/api/posts").json()["items"]}
    assert w.a2 not in {p["account_id"] for p in boss.get("/api/posts", params={"user": w.alice}).json()["items"]}
    assert w.a2 not in {i["account_id"] for i in alice.get("/api/comments", params={"tab": "all"}).json()["items"]}

# ---- 通知地址（服务器会去连它：不能被拿来探内网）----

PRIVATE_HOOKS = ["http://127.0.0.1:8888/x", "http://10.1.2.3/hook", "http://172.16.1.10:9011/hook",
                 "http://169.254.169.254/latest/meta-data", "http://100.100.100.200/latest/meta-data",
                 "http://[::1]:9011/", "http://localhost:9011/", "https://[fd00::1]/", "http://[::ffff:127.0.0.1]/"]
PRIVATE = "通知地址不能指向内网或本机"


def test_webhook_to_private_addresses_is_refused(w, monkeypatch):
    connected = []
    monkeypatch.setattr(notify, "post_to", lambda ip, url, body: connected.append((ip, url)) or 200)
    for url in PRIVATE_HOOKS:
        with pytest.raises(notify.WebhookError, match=PRIVATE):
            notify.send_webhook(url, "测试")
        with pytest.raises(ValueError, match=PRIVATE):                       # 设置页先挡
            validate_user_patch({"notify": {"webhook_url": url}})
    # 域名解析出来只要有一个是内网地址就拒绝（含 DNS 指向本机、IPv4 映射的 IPv6）
    for addresses in (["10.0.0.5"], ["93.184.216.34", "127.0.0.1"], ["::ffff:172.16.0.1"], ["100.100.100.200"]):
        with pytest.raises(notify.WebhookError, match=PRIVATE):
            notify.send_webhook("https://hooks.example.com/x", "测试", lookup=lambda host, port: addresses)
    assert connected == []
    # 连的就是检查过的那个地址，不再解析第二次
    notify.send_webhook("https://hooks.example.com/x?k=1", "测试", lookup=lambda host, port: ["93.184.216.34"])
    assert connected == [("93.184.216.34", "https://hooks.example.com/x?k=1")]

    alice = w.client("alice")
    r = alice.put("/api/settings", json={"notify": {"webhook_url": "http://127.0.0.1:8888/"}}, headers=H)
    assert r.status_code == 400 and r.json()["error"] == PRIVATE
    assert alice.put("/api/settings", json={"notify": {"webhook_url": "ftp://x.example/"}}, headers=H).status_code == 400
    assert w.storage.get_setting(f"user:{w.alice}", "overrides") is None


def test_webhook_does_not_follow_redirects(monkeypatch):
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append((self.path, self.headers.get("Host"), self.rfile.read(int(self.headers["Content-Length"]))))
            target = "/landing" if self.path == "/hook" else None
            self.send_response(302 if target else 200)
            if target:
                self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setattr(notify, "address_blocked", lambda ip: False)     # 只为了能连这台测试用的本机服务器
        url = f"http://127.0.0.1:{server.server_address[1]}/hook"
        with pytest.raises(notify.WebhookError) as caught:
            notify.send_webhook(url, "你好")
        assert caught.value.status == 302
        assert [h[0] for h in hits] == ["/hook"]                             # 没有跟着转到 /landing
        assert json.loads(hits[0][2]) == {"text": "你好"}
    finally:
        server.shutdown()
        server.server_close()


def test_notify_test_does_not_echo_error_details(w, monkeypatch, caplog):
    alice = w.client("alice")
    secret_url = "https://hooks.example.com/secret-token-123"
    assert alice.put("/api/settings", json={"notify": {"webhook_url": secret_url}}, headers=H).status_code == 200
    caplog.set_level(logging.DEBUG)

    def unreachable(url, text):
        raise RuntimeError(f"connect to 10.9.8.7:8888 refused while posting to {url}")

    def server_error(url, text):
        raise notify.WebhookError(f"HTTP 503 from {url} via 10.9.8.7", 503)

    for fake, expected in ((unreachable, "发送失败：对方地址不可用或拒绝了请求"),
                           (server_error, "发送失败：对方地址不可用或拒绝了请求（HTTP 503）")):
        monkeypatch.setattr(notify, "send_webhook", fake)
        r = alice.post("/api/notify/test", headers=H)
        assert r.status_code == 400 and r.json() == {"error": expected}
        assert "secret-token" not in r.text and "10.9.8.7" not in r.text
    assert "secret-token" not in caplog.text and "10.9.8.7" not in caplog.text
    monkeypatch.setattr(notify, "send_webhook", lambda url, text: None)
    assert alice.post("/api/notify/test", headers=H).json() == {"ok": True, "message": "发送成功"}


def test_writes_need_the_custom_header_and_a_matching_origin(w):
    alice = w.client("alice")
    assert alice.post("/api/pause", json={"paused": True}).status_code == 403
    assert alice.post("/api/pause", json={"paused": True}, headers={**H, "Origin": "https://evil.example"}).status_code == 403
    assert w.client().post("/api/auth/login", json={"username": "alice", "password": PW}).status_code == 403
    assert w.manager.engine(w.a1).paused is False


def test_create_app_with_a_manager_needs_the_user_service(w):
    with pytest.raises(ValueError):
        create_app(w.manager, allowed_hosts={"testserver"})


def test_demo_user_is_used_when_nobody_is_logged_in(w):
    app = create_app(w.manager, allowed_hosts={"testserver"}, users=w.users, demo_user_id=w.boss)
    c = TestClient(app)
    assert account_ids(c.get("/api/state").json()) == [w.a1, w.a2, w.b1]
    assert c.get("/login").status_code == 200                       # 示范模式也能换成别的使用者登录
    assert login(c, "alice").status_code == 200
    assert account_ids(c.get("/api/state").json()) == [w.a1, w.a2]


# ---- 命令行 ----

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_open_storage_guards_the_production_database(tmp_path, monkeypatch):
    monkeypatch.delenv("SPH_PRODUCTION", raising=False)
    cfg = load_config()
    cfg["db"].update(backend="mysql", host="db.invalid", user="app_user", database="sph_reply")
    with pytest.raises(cli.SetupError, match="本机不能连正式库"):
        cli.open_storage(cfg, tmp_path)
    cfg["db"]["database"] = "SPH_REPLY"                              # 大小写不同也是正式库
    with pytest.raises(cli.SetupError, match="本机不能连正式库"):
        cli.open_storage(cfg, tmp_path)
    monkeypatch.setenv("SPH_PRODUCTION", "1")
    with pytest.raises(cli.SetupError, match="数据库密码"):          # 过了保护，停在读密码（文件不存在）
        cli.open_storage(cfg, tmp_path)
    for other in ("other_db", "mysql", "sph_reply_prod", ""):        # 白名单以外的库：正式环境也不连
        cfg["db"]["database"] = other
        with pytest.raises(cli.SetupError, match="只允许连接 shared_db（sph_ 前缀）或 sph_reply"):
            cli.open_storage(cfg, tmp_path)

    # 旧的测试库（不加前缀）：建库、连线都用转成小写的名字（shared_db 的组合见 test_prefix.py）
    calls = []
    (tmp_path / "pw.txt").write_text("db-secret\n", encoding="utf-8")
    monkeypatch.setattr(cli, "ensure_mysql_database", lambda host, port, user, password, name:
                        calls.append(("create", name, password)))
    monkeypatch.setattr(cli, "connect_mysql", lambda host, port, user, password, name, table_prefix="":
                        calls.append(("connect", name, password, table_prefix)) or connect_sqlite(":memory:"))
    cfg["db"].update(database="Sph_Reply_Test", password_file="pw.txt")
    with pytest.raises(cli.SetupError, match="正式环境"):          # 正式环境不连测试库（总审修正 4）
        cli.open_storage(cfg, tmp_path)
    assert calls == []
    monkeypatch.delenv("SPH_PRODUCTION")
    cli.open_storage(cfg, tmp_path).close()
    assert calls == [("create", "sph_reply_test", "db-secret"), ("connect", "sph_reply_test", "db-secret", "")]

    storage = cli.open_storage(load_config(), tmp_path)
    try:
        assert isinstance(storage, Storage) and (tmp_path / "data" / "sph.db").exists()
        assert storage.list_accounts(include_unbound=True) == []
    finally:
        storage.close()


def test_web_command_opens_the_multi_account_platform_without_a_gate_password(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SPH_PRODUCTION", raising=False)
    port = free_port()
    (tmp_path / "config.toml").write_text('[web]\nhost = "127.0.0.1"\npublic = true\n[ai]\nprovider = "none"\n',
                                          encoding="utf-8")
    seen = {}

    def fake_run(app, **kw):
        seen.update(kw)
        c = TestClient(app, base_url=f"http://127.0.0.1:{port}")
        seen["state"] = c.get("/api/state").status_code
        seen["health"] = c.get("/health").status_code
        seen["login_page"] = c.get("/login").status_code

    monkeypatch.setattr("uvicorn.run", fake_run)
    assert main(["--dir", str(tmp_path), "web", "--no-open", "--port", str(port)]) == 0
    assert seen["state"] == 401 and seen["health"] == 200 and seen["login_page"] == 200
    assert seen["proxy_headers"] is False and seen["host"] == "127.0.0.1" and seen["port"] == port
    assert not (tmp_path / "data" / "web_password.json").exists()
    assert not (tmp_path / "data" / "comments.db").exists()                 # 没走旧的 Store(path)
    assert "adduser" in capsys.readouterr().out                             # 还没有用户：提示先建管理员
    storage = cli.open_storage(load_config(tmp_path / "config.toml"), tmp_path)
    try:
        assert storage.list_accounts(include_unbound=True) == []            # 没有幽灵账号 channels/local
    finally:
        storage.close()


def test_demo_web_uses_a_fresh_database_and_logs_in_as_demo(tmp_path, monkeypatch, capsys):
    port = free_port()
    old = tmp_path / "data" / "demo.db"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old single-account demo file")
    seen = {}

    def fake_run(app, **kw):
        out = capsys.readouterr().out
        password = re.search(r"staff 的密码：(\S+)", out).group(1)
        c = TestClient(app, base_url=f"http://127.0.0.1:{port}")
        state = c.get("/api/state").json()
        seen["demo"] = (state["me"]["username"], state["me"]["role"], len(state["accounts"]), state["demo"])
        seen["owners"] = sorted(x["owner_name"] for x in state["accounts"])
        seen["paused"] = state["engine"]["paused"]
        staff = TestClient(app, base_url=f"http://127.0.0.1:{port}")
        r = staff.post("/api/auth/login", json={"username": "staff", "password": password}, headers=H)
        seen["staff"] = (r.status_code, len(staff.get("/api/state").json()["accounts"]))

    monkeypatch.setattr("uvicorn.run", fake_run)
    for extra in ([], ["--paused"]):            # 每次启动都重建示范库；--paused 让每个号都先暂停
        assert main(["--dir", str(tmp_path), "--demo", "web", "--no-open", "--port", str(port), *extra]) == 0
        # staff 自己负责 1 个号，另外是「理财小课堂」的运营人（demo.seed_meta）：看得到 2 个（起运营人也看得到）
        assert seen["demo"] == ("demo", "admin", 3, True) and seen["staff"] == (200, 2)
        assert seen["paused"] is bool(extra)
    assert seen["owners"] == ["演示成员", "演示管理员", "演示管理员"]
    assert old.read_bytes() == b"old single-account demo file"
    assert (tmp_path / "data" / "demo-multi.db").exists() and not (tmp_path / "data" / "comments.db").exists()


def test_adduser_and_passwd_commands(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("SPH_PRODUCTION", raising=False)

    def answers(*values):
        it = iter(values)
        monkeypatch.setattr("getpass.getpass", lambda prompt="": next(it))

    answers(PW, PW)
    assert main(["--dir", str(tmp_path), "adduser", "Neo", "--admin"]) == 0
    answers(PW, PW + "x")
    assert main(["--dir", str(tmp_path), "adduser", "trinity"]) == 1
    answers("short", "short")
    assert main(["--dir", str(tmp_path), "adduser", "trinity"]) == 1
    answers("brand-new-pass", "brand-new-pass")
    assert main(["--dir", str(tmp_path), "passwd", "neo"]) == 0
    answers("whatever-123", "whatever-123")
    assert main(["--dir", str(tmp_path), "passwd", "nobody"]) == 1
    out = capsys.readouterr().out
    assert PW not in out and "brand-new-pass" not in out

    storage = cli.open_storage(load_config(), tmp_path)
    try:
        users = UserService(storage)
        assert storage.find_user("neo")["role"] == "admin" and storage.find_user("trinity") is None
        with pytest.raises(Exception):
            users.login("neo", PW)
        token, user = users.login("neo", "brand-new-pass")
        assert user["username"] == "neo" and token
    finally:
        storage.close()

    # 密码规则就是 UserService 的那一份
    assert cli.password_problem("short", "neo") == "密码至少 8 位"
    assert cli.password_problem("Neo-the-one", "neo-the-one") == "密码不能和用户名相同"
    assert cli.password_problem(PW, "neo") == ""

    answers(PW, PW)                                     # 旧的单账号访问密码改名 gate-passwd
    assert main(["--dir", str(tmp_path), "gate-passwd"]) == 0
    saved = json.loads((tmp_path / "data" / "web_password.json").read_text(encoding="utf-8"))
    assert auth.verify_password(PW, saved)


# ---- 总审修正（上线前） ----

def test_admin_transfer_holds_the_queue_and_switches_to_review(w):
    """修正 1：转移前排好的回复，新的擁有者确认之前一条都不自动发。"""
    w.storage.set_setting(f"account:{w.b1}", "overrides", {"reply": {"mode": "auto"}})
    w.manager.invalidate_config(w.b1)
    bob, boss = w.client("bob"), w.client("boss")
    assert bob.post(f"/api/accounts/{w.b1}/comments/approve-all", headers=H).json() == {"count": 2}
    assert w.status(w.b1, "1001") == "approved"

    r = boss.put(f"/api/admin/accounts/{w.b1}/owner", json={"user_id": w.alice}, headers=H)
    assert r.status_code == 200 and r.json()["held"] == 2 and r.json()["owner_id"] == w.alice
    assert w.status(w.b1, "1001") == "drafted" and w.status(w.b1, "1003") == "drafted"
    engine = w.manager.engine(w.b1)
    assert engine.cfg()["reply"]["mode"] == "review"
    for _ in range(5):
        w.clock.now += 120
        engine.tick()
    assert w.sent(w.b1) == []
    # 转给现在的擁有者：什么都不变（新主人刚设的人设也不清）
    alice = w.client("alice")
    assert alice.put(f"/api/accounts/{w.b1}/settings", json={"persona": "A 给这个号的人设"}, headers=H).status_code == 200
    same = boss.put(f"/api/admin/accounts/{w.b1}/owner", json={"user_id": w.alice}, headers=H)
    assert same.status_code == 200 and same.json()["held"] == 0
    assert w.storage.get_setting(f"account:{w.b1}", "overrides")["reply"]["persona"] == "A 给这个号的人设"


def test_admin_transfer_clears_the_previous_owners_account_settings(w):
    """管理员转移＝换擁有者，和「解绑后换人重新绑定」一样：清掉这个号的单独设置（覆盖、人设、暂停）
    和这个号专属的规则、快捷回复，改成「我确认后发」、撤回队列；历史评论、作品、范例留着。"""
    bob, boss = w.client("bob"), w.client("boss")
    url = f"/api/accounts/{w.b1}"
    assert bob.put(f"{url}/settings", headers=H, json={"overrides": {"reply": {"mode": "auto"}, "limits": {"per_hour": 5}},
                                                      "persona": "B1 专属人设"}).status_code == 200
    bob.post(f"{url}/rules", json={"keywords": "价格", "answers": "B 的专属答案"}, headers=H)
    shared = bob.post(f"{url}/rules", json={"keywords": "地址", "answers": "看主页", "shared": True}, headers=H).json()
    bob.post(f"{url}/quick-replies", json={"text": "B 的专属话术"}, headers=H)
    assert bob.post(f"{url}/pause", json={"paused": True}, headers=H).status_code == 200
    # 切到全自动时待处理里的 2 条 AI 拟稿已经排进发送队列，不用再点「全部确认」
    assert bob.post(f"{url}/comments/approve-all", headers=H).json() == {"count": 0}
    assert len(w.storage.view(w.b1).by_status("approved")) == 2
    view = w.storage.view(w.b1)
    view.example_add("讲得好", "谢谢你")
    history, posts = len(view.all()), len(w.storage.posts(w.b1))

    r = boss.put(f"/api/admin/accounts/{w.b1}/owner", json={"user_id": w.alice}, headers=H)
    assert r.status_code == 200 and r.json()["held"] == 2
    alice = w.client("alice")
    s = alice.get(f"{url}/settings").json()
    assert s["overrides"] == {"reply": {"mode": "review"}} and s["persona_is_default"] is True
    engine = w.manager.engine(w.b1)
    assert engine.cfg()["reply"]["mode"] == "review" and "B1 专属人设" not in engine.cfg()["reply"]["persona"]
    assert engine.cfg()["limits"]["per_hour"] != 5
    assert alice.get(f"{url}/rules").json()["items"] == [] and alice.get(f"{url}/quick-replies").json()["items"] == []
    assert engine.paused is False and not w.storage.get_setting(f"account:{w.b1}", "paused")
    assert w.status(w.b1, "1001") == "drafted" and w.status(w.b1, "1003") == "drafted"
    assert len(view.all()) == history and len(view.examples()) == 1 and len(w.storage.posts(w.b1)) == posts
    # bob 共用给自己所有号的规则不是这个号专属的：留给 bob
    rules = w.storage.db.t("rules")
    assert w.storage.db.scalar(f"SELECT owner_id FROM {rules} WHERE id = ?", (shared["id"],)) == w.bob
    for _ in range(5):
        w.clock.now += 120
        engine.tick()
    assert w.sent(w.b1) == []


def test_admin_cannot_transfer_to_a_disabled_user(w):
    """修正 7：停用的人不能接收账号（和停用时暂停他的号一致）。"""
    boss = w.client("boss")
    assert boss.put(f"/api/admin/users/{w.alice}", json={"status": "disabled"}, headers=H).status_code == 200
    r = boss.put(f"/api/admin/accounts/{w.b1}/owner", json={"user_id": w.alice}, headers=H)
    assert r.status_code == 400 and r.json() == {"error": "这个用户已停用，不能接收账号"}
    assert w.storage.get_account(w.b1)["owner_id"] == w.bob
    assert w.storage.get_setting(f"account:{w.b1}", "overrides") is None      # 什么都没改


def test_rules_and_quick_replies_say_whether_they_are_shared(w):
    """修正 3：界面的「所有视频号共用」标记靠 shared。"""
    alice = w.client("alice")
    base = f"/api/accounts/{w.a1}"
    own = alice.post(f"{base}/rules", json={"keywords": "价格", "answers": "私信我"}, headers=H).json()
    shared = alice.post(f"{base}/rules", json={"keywords": "地址", "answers": "看主页", "shared": True}, headers=H).json()
    assert own["shared"] is False and shared["shared"] is True
    assert {r["id"]: r["shared"] for r in alice.get(f"{base}/rules").json()["items"]} == \
        {own["id"]: False, shared["id"]: True}
    assert {r["id"]: r["shared"] for r in alice.get(f"/api/accounts/{w.a2}/rules").json()["items"]} == {shared["id"]: True}
    q1 = alice.post(f"{base}/quick-replies", json={"text": "谢谢"}, headers=H).json()
    q2 = alice.post(f"{base}/quick-replies", json={"text": "感谢支持", "shared": True}, headers=H).json()
    assert q1["shared"] is False and q2["shared"] is True
    assert {q["id"]: q["shared"] for q in alice.get(f"{base}/quick-replies").json()["items"]} == \
        {q1["id"]: False, q2["id"]: True}


def test_sync_all_only_schedules_the_engines_and_returns_at_once(w, monkeypatch):
    """修正 5：「全部账号」的同步不在请求里一个个同步（含 AI 拟稿，可能好几分钟），只叫每个引擎尽快同步。"""
    calls = []
    original = Engine._sync
    monkeypatch.setattr(Engine, "_sync", lambda self, now, force: calls.append((self.account["id"], force))
                        or original(self, now, force))
    alice = w.client("alice")
    w.clock.now += 5
    r = alice.post("/api/sync", headers=H)
    assert r.status_code == 200 and r.json() == {"queued": 2, "failed": []}
    assert calls == []                                              # 请求里一个都没同步
    for aid in (w.a1, w.a2, w.b1):
        w.manager.engine(aid).tick()
    assert sorted(calls) == sorted([(w.a1, True), (w.a2, True)])    # 下一次 tick 就全量同步；bob 的号不动
    w.manager.engine(w.a1).tick()
    assert len(calls) == 2                                          # 只安排一次

    w.manager.engine(w.a2).login_required = True                    # 要重新扫码的号不安排，说是哪一个
    r = alice.post("/api/sync", headers=H).json()
    assert r["queued"] == 1 and [(f["account_id"], f["nickname"]) for f in r["failed"]] == [(w.a2, "A2号")]
    assert r["failed"][0]["error"]

    calls.clear()                                                   # 单个号的同步照旧：当场同步完再回
    assert alice.post(f"/api/accounts/{w.a1}/sync", headers=H).status_code == 200
    assert calls == [(w.a1, True)]


def test_registrations_from_one_network_are_limited(w):
    """修正 6：共用邀请码可能被猜到：同一来源地址一小时最多注册成功 20 个（团队同一出口 IP 的成员
    要能一起注册）。失败的注册不算。"""
    w.users.create_invite(w.boss, code="TEAM-0001", days=None, max_uses=None)

    def register(ip, name):
        return w.client(ip=ip).post("/api/auth/register", headers=H,
                                    json={"invite": "TEAM-0001", "username": name, "password": PW})

    assert register("198.51.100.30", "alice").status_code == 400    # 用户名已存在：不算一次
    for i in range(20):
        assert register("198.51.100.30", f"staff{i}").status_code == 200, i
    over = register("198.51.100.30", "staff20")
    assert over.status_code == 429 and over.json() == {"error": "这个网络注册太频繁，请稍后再试"}
    assert w.storage.find_user("staff20") is None
    assert register("203.0.113.30", "staff21").status_code == 200   # 别的网络不受影响
    w.clock.now += 3601
    assert register("198.51.100.30", "staff22").status_code == 200  # 过了一小时又能注册


def test_ai_try_and_regenerate_are_limited_per_user(w):
    """修正 6：AI 试写和改写每人每小时最多 30 次（两个接口合计）。"""
    alice, bob = w.client("alice"), w.client("bob")
    for i in range(30):
        r = alice.post(f"/api/accounts/{w.a1}/try", json={"comment": f"多少钱呀{i}"}, headers=H)
        assert r.status_code == 200, r.text
    over = alice.post(f"/api/accounts/{w.a2}/try", json={"comment": "多少钱呀"}, headers=H)
    assert over.status_code == 429 and over.json() == {"error": "AI 试写太频繁，请稍后再试"}
    regen = alice.post(f"/api/accounts/{w.a1}/comments/1001/regenerate", json={"instruction": ""}, headers=H)
    assert regen.status_code == 429 and regen.json() == {"error": "AI 试写太频繁，请稍后再试"}
    assert bob.post(f"/api/accounts/{w.b1}/try", json={"comment": "多少钱呀"}, headers=H).status_code == 200
    w.clock.now += 3601
    assert alice.post(f"/api/accounts/{w.a1}/try", json={"comment": "多少钱呀"}, headers=H).status_code == 200


def test_export_of_all_accounts_has_an_account_column(w):
    """修正 8：「全部账号」导出的每一行要分得出是哪个号的。"""
    text = w.client("boss").get("/api/export.csv").content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0][:2] == ["账号", "评论ID"]
    assert sorted((r[0], r[1]) for r in rows[1:] if r[1] == "1001") == [("A1号", "1001"), ("A2号", "1001"),
                                                                     ("B1号", "1001")]
    one = w.client("alice").get("/api/export.csv", params={"account": w.a2, "scope": "leads"}).content
    assert list(csv.reader(io.StringIO(one.decode("utf-8-sig"))))[0][0] == "账号"


LEAKY_SYNC = "同步出错：(2003, \"Can't connect to MySQL server on 'rm-example.mysql.rds.aliyuncs.com' (timed out)\")"
LEAKY_REASON = "拟稿失败：HTTPConnectionPool(host='10.20.30.40', port=6628): Max retries exceeded with url: /v1/chat"
SECRETS = ("aliyuncs.com", "10.20.30.40", "/v1/chat", "203.0.113.9", "http://")


class BrokenDriver(DemoLoginDriver):
    def start(self):
        raise RuntimeError("HTTPSConnectionPool(host='channels.weixin.qq.com', port=443): timed out")


def test_members_never_see_infrastructure_details(tmp_path):
    """修正 9：成员看不到 AI 地址、主机名、网址、IP；管理员和服务器记录里照样有细节。"""
    w = World(tmp_path, scanner=lambda: BrokenDriver())
    w.manager.file_cfg["ai"]["base_url"] = "http://203.0.113.9:6628/v1"
    w.manager.engine(w.a1).last_error = LEAKY_SYNC
    w.storage.view(w.a1).set_status("1003", "pending", reason=LEAKY_REASON)
    w.storage.log("error", LEAKY_SYNC, account_id=w.a1)
    alice, boss = w.client("alice"), w.client("boss")

    seen = [alice.get(path).text for path in (
        "/api/state", f"/api/state?account={w.a1}", "/api/accounts", "/api/comments?tab=all",
        f"/api/accounts/{w.a1}/comments/1003", "/api/events", "/api/settings")]
    for text in seen:
        for secret in SECRETS:
            assert secret not in text, (secret, text[:300])
    assert "base_url" not in alice.get("/api/settings").json()["ai"]
    state = alice.get("/api/state", params={"account": w.a1}).json()
    assert state["engine"]["last_error"].startswith("同步出错：") and "管理员" in state["engine"]["last_error"]
    reason = alice.get(f"/api/accounts/{w.a1}/comments/1003").json()["reason"]
    assert reason.startswith("拟稿失败：") and "管理员" in reason

    # 操作当场回的错误也一样（同步失败时把 last_error 原样回给页面）
    def unreachable(*args, **kwargs):
        raise RuntimeError("connect to rm-example.mysql.rds.aliyuncs.com:3306 refused")

    w.manager.engine(w.a2).client.list_posts = unreachable
    r = alice.post(f"/api/accounts/{w.a2}/sync", headers=H)
    assert r.status_code == 400 and "aliyuncs" not in r.text and r.json()["error"].startswith("同步出错：")
    lid = alice.post("/api/accounts/login", json={"platform": "channels"}, headers=H).json()["login_id"]
    login_state = alice.get(f"/api/accounts/login/{lid}").json()
    assert login_state["state"] == "error" and "weixin.qq.com" not in login_state["error"]

    # 管理员看得到细节
    assert "aliyuncs.com" in boss.get("/api/state", params={"account": w.a1}).text
    assert "10.20.30.40" in boss.get(f"/api/accounts/{w.a1}/comments/1003").text
    assert boss.get("/api/settings").json()["ai"]["base_url"] == "http://203.0.113.9:6628/v1"
    assert "aliyuncs" in boss.post(f"/api/accounts/{w.a2}/sync", headers=H).text


def test_unexpected_errors_get_a_plain_message(w, monkeypatch):
    """修正 10：500 不叫人去看运行窗口（公网上的用户看不到）。"""
    def boom():
        raise RuntimeError("内部细节 rm-example.mysql.rds.aliyuncs.com")

    monkeypatch.setattr(w.manager, "snapshot", boom)
    r = w.client("alice").get("/api/state")
    assert r.status_code == 500 and r.json() == {"error": "服务器出错了，请稍后再试；如果一直这样，请联系管理员"}
    assert r.headers["x-frame-options"] == "DENY"


def test_request_bodies_over_one_megabyte_are_refused(w):
    """修正 11：超过 1 MB 的请求体回 413，看 Content-Length，也数实际收到的字节。"""
    alice = w.client("alice")
    url = f"/api/accounts/{w.a1}/comments/1001/draft"
    huge = "好" * (400 * 1024)                                      # UTF-8 每个字 3 字节：1.2 MB
    r = alice.post(url, json={"text": huge}, headers=H)
    assert r.status_code == 413 and r.json() == {"error": "请求内容太大（最多 1 MB）"}
    assert r.headers["x-frame-options"] == "DENY"

    def chunks():                                                   # 不带 Content-Length、分块送来
        yield b'{"text": "'
        for _ in range(1100):
            yield b"x" * 1024
        yield b'"}'

    r = alice.post(url, content=chunks(), headers={**H, "Content-Type": "application/json"})
    assert r.status_code == 413
    assert w.storage.view(w.a1).get("1001")["draft"] != "x" * 1024
    anon = w.client().post("/api/auth/register", content=b"{" + b" " * (1024 * 1024) + b"}",
                           headers={**H, "Content-Type": "application/json"})
    assert anon.status_code == 413                                  # 没登录也先挡
    ok = alice.post(url, json={"text": "好" * 100}, headers=H)
    assert ok.status_code == 200 and ok.json()["draft"] == "好" * 100


def test_only_admins_change_the_sync_frequency(w):
    """修正 12：同步间隔和每次检查的作品数只有管理员能改（下限照旧）。"""
    alice, boss = w.client("alice"), w.client("boss")
    for patch in ({"run": {"interval_seconds": 30}}, {"sync": {"max_posts": 30}},
                  {"limits": {"per_hour": 5}, "run": {"interval_seconds": 30}}):
        r = alice.put("/api/settings", json=patch, headers=H)
        assert r.status_code == 400 and r.json() == {"error": "只有管理员能改同步频率"}
    assert w.storage.get_setting(f"user:{w.alice}", "overrides") is None
    assert alice.put("/api/settings", json={"limits": {"per_hour": 5}}, headers=H).status_code == 200
    ok = boss.put("/api/settings", json={"run": {"interval_seconds": 30}, "sync": {"max_posts": 30}}, headers=H)
    assert ok.status_code == 200
    assert ok.json()["settings"]["run"]["interval_seconds"] == 30 and ok.json()["settings"]["sync"]["max_posts"] == 30
    low = boss.put("/api/settings", json={"run": {"interval_seconds": 5}}, headers=H)
    assert low.status_code == 400 and "10 到 7200" in low.json()["error"]
    with pytest.raises(ValueError, match="只有管理员能改同步频率"):
        validate_user_patch({"sync": {"max_posts": 5}})
    assert validate_user_patch({"run": {"interval_seconds": 15}}, admin=True) == {"run": {"interval_seconds": 15}}


def test_each_account_can_set_its_own_sync_interval(w):
    """「我希望用户可以编辑他们的账号什么时候同步一次」：号的设置里能单独设同步间隔
    （成员也能改自己的号，范围照旧 10 到 7200 秒）；通用默认仍只有管理员能改。改短了下一拍就照新的算。"""
    alice = w.client("alice")
    url = f"/api/accounts/{w.a1}/settings"
    r = alice.put(url, json={"overrides": {"run": {"interval_seconds": 120}}}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["effective"]["run"]["interval_seconds"] == 120
    assert r.json()["overrides"]["run"] == {"interval_seconds": 120}
    assert w.manager.engine(w.a1)._interval() == 120 and w.manager.engine(w.a2)._interval() == 15
    low = alice.put(url, json={"overrides": {"run": {"interval_seconds": 5}}}, headers=H)
    assert low.status_code == 400 and "10 到 7200" in low.json()["error"]
    assert alice.put(url, json={"reset": ["run.interval_seconds"]}, headers=H).status_code == 200
    assert w.manager.engine(w.a1)._interval() == 15
    other = alice.put(f"/api/accounts/{w.b1}/settings", json={"overrides": {"run": {"interval_seconds": 60}}}, headers=H)
    assert other.status_code == 404
    assert alice.put(url, json={"overrides": {"sync": {"max_posts": 5}}}, headers=H).status_code == 400   # 只放开同步间隔


def test_quiet_hours_are_gone_and_old_pages_still_save(w):
    """去掉静默时段：设置里没有这两项了；没刷新的旧页面交上来、恢复默认，都不报错，直接丢掉；
    库里以前存的值不再带出来，下次保存就清掉。"""
    alice = w.client("alice")
    assert "quiet_start" not in alice.get("/api/settings").json()["settings"]["limits"]
    url = f"/api/accounts/{w.a1}/settings"
    w.storage.set_setting(f"account:{w.a1}", "overrides", {"limits": {"quiet_start": 22, "per_hour": 5}})
    w.storage.set_setting(f"user:{w.alice}", "overrides", {"limits": {"quiet_end": 7}})
    view = alice.get(url).json()
    assert view["overrides"] == {"limits": {"per_hour": 5}} and "quiet_start" not in view["effective"]["limits"]
    r = alice.put(url, json={"overrides": {"limits": {"quiet_start": 1, "quiet_end": 6, "per_day": 50}}}, headers=H)
    assert r.status_code == 200, r.text
    assert w.storage.get_setting(f"account:{w.a1}", "overrides") == {"limits": {"per_hour": 5, "per_day": 50}}
    assert alice.put(url, json={"reset": ["limits.quiet_start", "limits.quiet_end"]}, headers=H).status_code == 200
    r = alice.put("/api/settings", json={"limits": {"quiet_start": 0, "per_hour": 9}}, headers=H)
    assert r.status_code == 200, r.text
    assert w.storage.get_setting(f"user:{w.alice}", "overrides") == {"limits": {"per_hour": 9}}
    assert validate_user_patch({"limits": {"quiet_end": 3}}) == {}


def test_account_settings_say_whether_the_platform_makes_sub_comment_rows(w):
    alice = w.client("alice")
    assert alice.get(f"/api/accounts/{w.a1}/settings").json()["sub_rows"] is False
    aid, _ = w.storage.upsert_account("douyin", "dy-uid", "抖音号", "", NOON, owner_id=w.alice)
    assert alice.get(f"/api/accounts/{aid}/settings").json()["sub_rows"] is False       # 抖音号不在白名单里：没有这个开关
    w.manager.file_cfg.setdefault("platforms", {})["douyin_sub_comment_accounts"] = [aid]
    assert alice.get(f"/api/accounts/{aid}/settings").json()["sub_rows"] is True        # 在白名单里才有
    xid, _ = w.storage.upsert_account("xiaohongshu", "xhs-uid", "小红书号", "", NOON, owner_id=w.alice)
    assert alice.get(f"/api/accounts/{xid}/settings").json()["sub_rows"] is True


def test_account_send_refuses_confirm_for_a_different_kind(w):
    """页面带的 confirm_kind 跟这条现在要确认的种类对不上：不调 engine，回 409 让页面重新问。"""
    store = w.manager.engine(w.a1).store
    store.set_status("1001", "skipped", reason="已在别处回复：发送前查到号主已经回过，这次没发", sent_by="manual")
    alice = w.client("alice")
    url = f"/api/accounts/{w.a1}/comments/1001/send"
    r = alice.post(url, json={"text": "谢谢你呀", "confirm": True, "confirm_kind": "unconfirmed"}, headers=H)
    assert r.status_code == 409 and r.json()["confirm_kind"] == "replied_elsewhere" and w.sent(w.a1) == []
    r = alice.post(url, json={"text": "谢谢你呀", "confirm": True, "confirm_kind": "replied_elsewhere"}, headers=H)
    assert r.status_code == 200 and r.json()["status"] == "sent"


def test_account_send_rechecks_the_confirmed_kind_after_waiting_for_the_lock(w):
    """C1（多账号接口）：web 快速核对时还是「结果未确认」，等 engine 锁时同步把它关成「已在别处回复」：
    service 在锁里按页面确认过的种类再核对，回 409（新种类），不发、不改状态。"""
    engine = w.manager.engine(w.a1)
    store = engine.store
    store.set_status("1001", "failed", reason="结果未确认：网络超时", sent_by="manual", draft="谢谢你呀")
    real = engine.lock

    class FirstLockHook:
        def __init__(self):
            self.done = False

        def __enter__(self):
            if not self.done:
                self.done = True
                assert store.transition("1001", ("failed", "sending"), "skipped", reason="已在别处回复",
                                        send_after=None)
            return real.__enter__()

        def __exit__(self, *exc):
            return real.__exit__(*exc)

        def acquire(self, *a, **k):
            return real.acquire(*a, **k)

        def release(self):
            return real.release()

    engine.lock = FirstLockHook()
    alice = w.client("alice")
    r = alice.post(f"/api/accounts/{w.a1}/comments/1001/send",
                   json={"text": "谢谢你呀", "confirm": True, "confirm_kind": "unconfirmed"}, headers=H)
    assert r.status_code == 409 and r.json()["confirm_kind"] == "replied_elsewhere", r.text
    assert w.sent(w.a1) == []
    row = store.get("1001")
    assert row["status"] == "skipped" and row["reason"] == "已在别处回复"


def test_account_send_maybe_sent_needs_confirm(w):
    store = w.manager.engine(w.a1).store
    store.set_status("1001", "skipped", reason="手动忽略", sent_by="manual")
    alice = w.client("alice")
    r = alice.post(f"/api/accounts/{w.a1}/comments/1001/send", json={"text": "谢谢你呀"}, headers=H)
    assert r.status_code == 409 and r.json()["confirm_kind"] == "maybe_sent" and w.sent(w.a1) == []


def test_mark_sent_endpoint_closes_unconfirmed_row(w):
    store = w.manager.engine(w.a1).store
    store.set_status("1001", "failed", reason="结果未确认：x", sent_by="manual")
    alice = w.client("alice")
    d = alice.get(f"/api/accounts/{w.a1}/comments/1001").json()
    assert d["can_mark_sent"] is True and d["confirm_kind"] == "unconfirmed" and d["can_check"] is True
    r = alice.post(f"/api/accounts/{w.a1}/comments/1001/mark-sent", headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "sent" and r.json()["sent_by"] == "confirmed" and r.json()["can_mark_sent"] is False
    assert w.sent(w.a1) == []


def test_mark_sent_refused_for_other_users_account(w):
    store = w.manager.engine(w.a1).store
    store.set_status("1001", "failed", reason="结果未确认：x", sent_by="manual")
    bob = w.client("bob")
    skip = bob.post(f"/api/accounts/{w.a1}/comments/1001/skip", headers=H)
    mark = bob.post(f"/api/accounts/{w.a1}/comments/1001/mark-sent", headers=H)
    assert skip.status_code in (403, 404) and mark.status_code == skip.status_code, (skip.text, mark.text)
    assert w.status(w.a1, "1001") == "failed"


def test_detail_flags_for_ignored_and_replied_elsewhere(w):
    store = w.manager.engine(w.a1).store
    alice = w.client("alice")
    store.set_status("1001", "skipped", reason="手动忽略", sent_by="manual")
    d = alice.get(f"/api/accounts/{w.a1}/comments/1001").json()
    assert d["maybe_sent"] is True and d["can_mark_sent"] is True and d["replied_elsewhere"] is False
    store.set_status("1003", "skipped", reason="已在别处回复：发送前查到号主已经回过，这次没发", sent_by="manual")
    d = alice.get(f"/api/accounts/{w.a1}/comments/1003").json()
    assert d["replied_elsewhere"] is True and d["can_mark_sent"] is False and d["maybe_sent"] is False


def test_can_check_by_platform():
    from sph_reply.web import _can_check
    assert _can_check("channels") is True
    for platform in ("kuaishou", "douyin", "xiaohongshu", "bilibili", "heybox"):
        assert _can_check(platform) is False, platform
    assert _can_check("nope") is True
