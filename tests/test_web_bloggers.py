"""评论博主的网页接口（cookie）和小助手接口（Bearer）。假时钟、假 AI、不连网、不连微信。

三个使用者：管理员 boss、成员 alice、成员 bob。
"""
import time

import pytest
from fastapi.testclient import TestClient

from sph_reply import auth
from sph_reply.accounts import AccountManager
from sph_reply.config import load_config
from sph_reply.crypto import SessionCipher
from sph_reply.demo import DemoClient
from sph_reply.store import Storage
from sph_reply.users import UserService
from sph_reply.web import create_app

NOON = int(time.mktime((2027, 1, 15, 14, 0, 0, 0, 0, -1)))
H = {"X-Requested-With": "sph-reply"}
PW = "correct-horse-9"
ENV = {"page_ready": True, "wechat_running": True, "wechat_version": "4.1.13.65", "self_username": "v2_me",
       "wx_nickname": "我的微信", "cert_trusted": True, "comment_ready": True}
REPLY = "这个角度挺新鲜的，学到了"


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT", {"n": 2 ** 8, "r": 8, "p": 1})


class Clock:
    def __init__(self):
        self.now = NOON

    def __call__(self):
        return self.now


class World:
    def __init__(self, tmp_path):
        self.clock = Clock()
        self.storage = Storage.sqlite()
        self.users = UserService(self.storage, clock=self.clock)
        self.boss = self.users.add_user("boss", PW, role="admin")["id"]
        self.alice = self.users.add_user("alice", PW)["id"]
        self.bob = self.users.add_user("bob", PW)["id"]
        self.reply = REPLY
        cfg = load_config()
        cfg["downloads"]["dir"] = str(tmp_path / "downloads")          # 不读项目里真实的 data/downloads
        self.manager = AccountManager(self.storage, cfg, client_factory=lambda p: DemoClient(NOON),
                                      cipher=SessionCipher(tmp_path / "session.key"), worker_id="w1",
                                      clock=self.clock, spawn=lambda fn: fn(), completer=None)
        self.manager.start(run_threads=False)
        self.manager.completer = lambda system, user: self.reply
        self.app = create_app(self.manager, allowed_hosts={"testserver"}, users=self.users)
        self.service = self.app.state.blogger_service
        self.store = self.service.store

    def client(self, username=None, ip="testclient"):
        c = TestClient(self.app, client=(ip, 50000))
        if username:
            r = c.post("/api/auth/login", json={"username": username, "password": PW}, headers=H)
            assert r.status_code == 200, r.text
        return c

    def pair(self, web, name="电脑", ip="10.0.0.1"):
        """网页建一台电脑并配对，返回 (helper_id, Bearer 头)。"""
        made = web.post("/api/helpers", json={"name": name}, headers=H)
        assert made.status_code == 200, made.text
        r = self.client(ip=ip).post("/api/helper/pair", json={"code": made.json()["code"], "device_name": "PC",
                                                              "version": "0.1.0"})
        assert r.status_code == 200, r.text
        return made.json()["helper_id"], {"Authorization": "Bearer " + r.json()["token"]}


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    yield world
    world.storage.close()


def beat(c, bearer, **over):
    r = c.post("/api/helper/heartbeat", json={**ENV, **over}, headers=bearer)
    assert r.status_code == 200, r.text
    return r.json()


def ready_helper(w, web, bearer_client=None):
    """alice 的一台电脑：配对、加一个博主、心跳带齐环境、打开总开关。返回 (helper_id, bearer, blogger_id)。"""
    hid, bearer = w.pair(web)
    c = bearer_client or w.client()
    bid = web.post("/api/bloggers", json={"helper_id": hid, "finder_username": "v2_blogger", "nickname": "老张"},
                   headers=H).json()["id"]
    beat(c, bearer)
    r = web.post(f"/api/helpers/{hid}/auto", json={"enabled": True}, headers=H)
    assert r.status_code == 200 and r.json()["ready"] is True, r.text
    return hid, bearer, bid


# ---- 看自己的 ----

def test_member_sees_only_own(w):
    alice, bob, boss = w.client("alice"), w.client("bob"), w.client("boss")
    ah, _ = w.pair(alice)
    abid = alice.post("/api/bloggers", json={"helper_id": ah, "finder_username": "v2_a", "nickname": "甲"},
                      headers=H).json()["id"]
    bh, _ = w.pair(bob, ip="10.0.0.2")
    bob.post("/api/bloggers", json={"helper_id": bh, "finder_username": "v2_b", "nickname": "乙"}, headers=H)

    mine = alice.get("/api/bloggers/overview").json()
    assert [h["id"] for h in mine["helpers"]] == [ah]
    assert [b["nickname"] for b in mine["bloggers"]] == ["甲"]
    assert set(mine["counts"]) == {"pending", "drafted", "flagged", "approved", "sending", "sent", "failed"}
    assert {"id", "name", "status", "online", "wx_nickname", "page_ready", "sent_24h", "limits", "paused_until",
            "pause_reason", "last_seen_at", "auto_enabled", "readiness"} <= set(mine["helpers"][0])
    assert {"id", "helper_id", "finder_username", "nickname", "instruction", "auto_send", "enabled",
            "last_scan_at", "last_error", "waiting"} <= set(mine["bloggers"][0])
    assert len(boss.get("/api/bloggers/overview").json()["helpers"]) == 2

    # 别人的：一律 404
    assert bob.patch(f"/api/bloggers/{abid}", json={"enabled": False}, headers=H).status_code == 404
    assert bob.delete(f"/api/bloggers/{abid}", headers=H).status_code == 404
    assert bob.delete(f"/api/helpers/{ah}", headers=H).status_code == 404
    assert bob.post(f"/api/helpers/{ah}/resume", headers=H).status_code == 404
    assert bob.patch(f"/api/helpers/{ah}", json={"per_day": 5}, headers=H).status_code == 404
    assert bob.post("/api/bloggers", json={"helper_id": ah, "finder_username": "x", "nickname": ""},
                    headers=H).status_code == 404
    assert bob.post("/api/bloggers/search", json={"helper_id": ah, "query": ""}, headers=H).status_code == 404
    assert bob.get("/api/blog-comments?blogger=%d" % abid).status_code == 404
    assert alice.get("/api/bloggers/overview").json()["bloggers"][0]["enabled"] is True


def test_heartbeat_reports_install_dir(w):
    """小助手心跳报自己放在哪个文件夹：有值且变了才写库，空值不盖掉旧值（旧小助手不报这个字段）。"""
    alice = w.client("alice")
    hid, bearer = w.pair(alice)
    c = w.client()

    def shown():
        return alice.get("/api/bloggers/overview").json()["helpers"][0]["install_dir"]

    assert shown() == "" and w.store.get_helper(hid)["install_dir"] == ""      # 还没报过
    beat(c, bearer, install_dir="D:\\工具\\sph-helper")
    assert w.store.get_helper(hid)["install_dir"] == "D:\\工具\\sph-helper"
    assert shown() == "D:\\工具\\sph-helper"
    # 旧小助手不带这个字段、或者报空：不盖掉原来的
    beat(c, bearer)
    beat(c, bearer, install_dir="")
    beat(c, bearer, install_dir="   ")
    assert w.store.get_helper(hid)["install_dir"] == "D:\\工具\\sph-helper"
    # 换了位置：跟着改
    beat(c, bearer, install_dir="E:\\sph-helper")
    assert shown() == "E:\\sph-helper"
    # 超过 260 个字：照 Text 截到 260，心跳照常成功（不因为路径太长把整次心跳拒掉）
    long_dir = "C:\\" + "很深的文件夹\\" * 60
    beat(c, bearer, install_dir=long_dir)
    assert w.store.get_helper(hid)["install_dir"] == long_dir[:260]
    assert w.store.get_helper(hid)["last_seen_at"] == w.clock.now


def test_install_dir_follows_existing_visibility(w):
    """总览里的 install_dir 沿用现有权限：成员只看自己的电脑，管理员看全部。"""
    alice, bob, boss = w.client("alice"), w.client("bob"), w.client("boss")
    ah, abearer = w.pair(alice)
    bh, bbearer = w.pair(bob, ip="10.0.0.2")
    c = w.client()
    beat(c, abearer, install_dir="D:\\alice\\sph-helper")
    beat(c, bbearer, install_dir="D:\\bob\\sph-helper")

    def dirs(web):
        return {h["id"]: h["install_dir"] for h in web.get("/api/bloggers/overview").json()["helpers"]}

    assert dirs(alice) == {ah: "D:\\alice\\sph-helper"}
    assert dirs(bob) == {bh: "D:\\bob\\sph-helper"}
    assert dirs(boss) == {ah: "D:\\alice\\sph-helper", bh: "D:\\bob\\sph-helper"}


def test_requires_login_and_header(w):
    anon = w.client()
    assert anon.get("/api/bloggers/overview").status_code == 401
    alice = w.client("alice")
    assert alice.post("/api/helpers", json={"name": "x"}).status_code == 403          # 缺 X-Requested-With


def test_admin_acts_on_members(w):
    alice, boss = w.client("alice"), w.client("boss")
    hid, bearer = w.pair(alice)
    bid = alice.post("/api/bloggers", json={"helper_id": hid, "finder_username": "v2_a", "nickname": "甲"},
                     headers=H).json()["id"]
    beat(w.client(), bearer)
    # 管理员替成员开总开关（资源属于 alice，不是 boss）
    r = boss.post(f"/api/helpers/{hid}/auto", json={"enabled": True}, headers=H)
    assert r.status_code == 200 and r.json()["auto_enabled"] is True
    assert boss.patch(f"/api/bloggers/{bid}", json={"enabled": False}, headers=H).status_code == 200
    # 管理员发起的搜索，管理员自己能查到结果
    sid = boss.post("/api/bloggers/search", json={"helper_id": hid, "query": ""}, headers=H).json()["search_id"]
    assert boss.get(f"/api/bloggers/search/{sid}").json()["state"] == "waiting"
    assert boss.delete(f"/api/helpers/{hid}", headers=H).status_code == 200
    assert alice.get("/api/bloggers/overview").json()["helpers"] == []


# ---- 小助手配对与鉴权 ----

def test_pairing_over_http(w):
    alice = w.client("alice")
    made = alice.post("/api/helpers", json={"name": "办公室"}, headers=H).json()
    assert len(made["code"]) == 8
    anon = w.client(ip="10.0.0.9")                       # 不带 cookie、不带 X-Requested-With
    bad = anon.post("/api/helper/pair", json={"code": "ZZZZZZZZ", "device_name": "PC", "version": "1"})
    assert bad.status_code == 400 and bad.json()["error"]
    r = anon.post("/api/helper/pair", json={"code": made["code"], "device_name": "办公室PC", "version": "0.1.0"})
    assert r.status_code == 200 and r.json()["token"].startswith("sphh_")
    bearer = {"Authorization": "Bearer " + r.json()["token"]}
    hb = anon.post("/api/helper/heartbeat", json=ENV, headers=bearer)
    assert hb.status_code == 200
    assert {"limits", "paused_until", "pause_reason", "readiness"} <= set(hb.json())
    assert anon.post("/api/helper/next", json={}, headers=bearer).json()["kind"] == "idle"
    # 配对码只能用一次
    again = anon.post("/api/helper/pair", json={"code": made["code"], "device_name": "x", "version": "1"})
    assert again.status_code == 400
    # 配对完成后总览里是 active、在线
    helper = alice.get("/api/bloggers/overview").json()["helpers"][0]
    assert helper["status"] == "active" and helper["online"] is True and helper["wx_nickname"] == "我的微信"
    # 移除后令牌立即失效
    assert alice.delete(f"/api/helpers/{made['helper_id']}", headers=H).status_code == 200
    gone = anon.post("/api/helper/heartbeat", json=ENV, headers=bearer)
    assert gone.status_code == 401 and gone.json()["error"] == "小助手需要重新配对"


def test_helper_routes_reject_cookie_only(w):
    alice = w.client("alice")
    w.pair(alice)
    for path in ("heartbeat", "next", "scan", "comment", "search"):
        r = alice.post(f"/api/helper/{path}", json={}, headers=H)       # 带着有效的登录 cookie，没有 Bearer
        assert r.status_code == 401, path
        assert r.json()["error"] == "小助手需要重新配对"
    junk = alice.post("/api/helper/heartbeat", json=ENV, headers={"Authorization": "Bearer sphh_nope"})
    assert junk.status_code == 401
    # 令牌也不能当网页登录用
    _, bearer = w.pair(alice, ip="10.0.0.3")
    anon = w.client()
    assert anon.get("/api/bloggers/overview", headers=bearer).status_code == 401
    # 别站的 Origin、陌生的 Host 一样被挡
    assert anon.post("/api/helper/heartbeat", json=ENV, headers={**bearer, "Origin": "http://evil.example"}
                     ).status_code == 403
    assert anon.post("/api/helper/heartbeat", json=ENV, headers={**bearer, "Host": "evil.example"}
                     ).status_code == 403


def test_pair_rate_limited(w):
    anon = w.client(ip="10.0.0.5")
    for _ in range(20):
        assert anon.post("/api/helper/pair", json={"code": "ZZZZZZZZ", "device_name": "", "version": ""}
                         ).status_code == 400
    r = anon.post("/api/helper/pair", json={"code": "ZZZZZZZZ", "device_name": "", "version": ""})
    assert r.status_code == 429 and r.json()["error"]
    other = w.client(ip="10.0.0.6")                              # 别的地址不受影响
    assert other.post("/api/helper/pair", json={"code": "ZZZZZZZZ", "device_name": "", "version": ""}
                      ).status_code == 400


def test_helper_payload_validation(w):
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    c = w.client()
    w.clock.now += 60
    video = {"object_id": "o1", "nonce_id": "n1", "description": "字" * 3000, "published_at": (NOON + 30) * 1000,
             "comment_count": 3, "like_count": 4}

    def scan(**over):
        return c.post("/api/helper/scan", json={"blogger_id": bid, "ok": True, "videos": [video], "error": "",
                                                "risk": False, **over}, headers=bearer)

    # 一次最多 1000 个视频（scan-backlog-contract）；描述留空，免得先撞上 8 MB 的请求大小上限
    assert scan(videos=[{**video, "description": "", "object_id": f"o{i}"} for i in range(1001)]).status_code == 400
    assert scan(reached_end="不是真假").status_code == 400
    assert scan(videos=[{**video, "object_id": "x" * 192}]).status_code == 400
    assert scan(videos=[{**video, "nonce_id": "n" * 192}]).status_code == 400
    assert scan(videos="不是列表").status_code == 400
    assert scan(videos=[{**video, "comment_count": "很多"}]).status_code == 400
    assert scan(blogger_id="abc").status_code == 400
    assert c.post("/api/helper/search", json={"search_id": "s", "accounts": [{"username": "u", "nickname": "n"}] * 31,
                                              "error": ""}, headers=bearer).status_code == 400
    assert c.post("/api/helper/search", json={"search_id": "s", "accounts": [{"username": "u" * 192,
                                              "nickname": "n"}], "error": ""}, headers=bearer).status_code == 400
    assert c.post("/api/helper/comment", json={"comment_id": 1, "outcome": "sent", "detail": 5},
                  headers=bearer).status_code == 400
    # 超长、毫秒时间：截断规整，不是 500
    r = scan(videos=[video, {**video, "object_id": "o2", "description": "短", "published_at": NOON + 30}],
             error="错" * 500)
    assert r.status_code == 200 and r.json()["new_videos"] == 2, r.text
    row = w.store.video_by_object(bid, "o1")
    assert len(row["description"]) == 2000
    assert row["published_at"] == NOON + 30                     # 毫秒已除以 1000
    assert c.post("/api/helper/comment", json={"comment_id": 999, "outcome": "failed", "detail": "错" * 500},
                  headers=bearer).json() == {"ignored": True}
    # 心跳里的文字超长：截断，不报错
    assert beat(c, bearer, wx_nickname="名" * 500, wechat_version="4" * 500, self_username="u" * 500)
    h = w.store.get_helper(hid)
    assert len(h["wechat_version"]) <= 40 and len(h["self_username"]) <= 191
    # 别的小助手的博主：404（另一台电脑上真实存在的博主）
    bob = w.client("bob")
    _, bob_bearer = w.pair(bob, ip="10.0.0.4")
    other = bob.post("/api/bloggers", json={"helper_id": w.store.list_helpers(w.bob)[0]["id"],
                                            "finder_username": "v2_other", "nickname": "他"}, headers=H).json()["id"]
    r = c.post("/api/helper/scan", json={"blogger_id": other, "ok": True, "videos": [video]}, headers=bearer)
    assert r.status_code == 404
    assert w.store.video_by_object(other, "o1") is None
    assert c.post("/api/helper/scan", json={"blogger_id": 99999, "ok": True, "videos": []},
                  headers=bearer).status_code == 404


# ---- 总开关 ----

def test_auto_switch_rules(w):
    alice, bob = w.client("alice"), w.client("bob")
    made = alice.post("/api/helpers", json={"name": "还没配对"}, headers=H).json()
    hid = made["helper_id"]
    r = alice.post(f"/api/helpers/{hid}/auto", json={"enabled": True}, headers=H)
    assert r.status_code == 400 and r.json()["error"] == "这台电脑还没配对完成"
    assert bob.post(f"/api/helpers/{hid}/auto", json={"enabled": True}, headers=H).status_code == 404
    assert alice.post("/api/helpers/9999/auto", json={"enabled": True}, headers=H).status_code == 404
    assert alice.post(f"/api/helpers/{hid}/auto", json={}, headers=H).status_code == 400


def test_auto_off_next_is_idle(w):
    alice = w.client("alice")
    hid, bearer = w.pair(alice)
    alice.post("/api/bloggers", json={"helper_id": hid, "finder_username": "v2_b", "nickname": "乙"}, headers=H)
    c = w.client()
    beat(c, bearer)
    t = c.post("/api/helper/next", json={}, headers=bearer).json()
    assert t["kind"] == "idle" and t["why"] == "自动评论未开启"
    r = alice.post(f"/api/helpers/{hid}/auto", json={"enabled": True}, headers=H)
    assert r.status_code == 200 and r.json()["ready"] is True
    assert c.post("/api/helper/next", json={}, headers=bearer).json()["kind"] == "scan"
    r = alice.post(f"/api/helpers/{hid}/auto", json={"enabled": False}, headers=H)
    assert r.json()["auto_enabled"] is False
    assert c.post("/api/helper/next", json={}, headers=bearer).json()["why"] == "自动评论未开启"
    # 总览带出 auto_enabled 和 readiness
    helper = alice.get("/api/bloggers/overview").json()["helpers"][0]
    assert helper["auto_enabled"] is False and helper["readiness"]["ready"] is True
    assert [s["key"] for s in helper["readiness"]["steps"]][0] == "online"


# ---- 完整流程 ----

def test_full_cycle(w):
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    assert alice.patch(f"/api/bloggers/{bid}", json={"auto_send": False}, headers=H).status_code == 200   # 走人工确认
    c = w.client()
    task = c.post("/api/helper/next", json={}, headers=bearer).json()
    assert task == {"kind": "scan", "blogger_id": bid, "username": "v2_blogger", "max_videos": 35}   # 20 + 15
    w.clock.now += 60
    r = c.post("/api/helper/scan", json={"blogger_id": bid, "ok": True, "error": "", "risk": False, "videos": [
        {"object_id": "o1", "nonce_id": "n1", "description": "今天聊聊理财", "published_at": NOON + 30,
         "comment_count": 1, "like_count": 2}]}, headers=bearer)
    assert r.json() == {"new_videos": 1, "queued": 1}
    assert alice.get("/api/bloggers/overview").json()["bloggers"][0]["waiting"] == 1
    assert w.service.tick() == 1                                  # AI 写稿
    drafts = alice.get("/api/blog-comments?status=drafted").json()["comments"]
    assert len(drafts) == 1
    d = drafts[0]
    assert d["content"] == REPLY and d["blogger_nickname"] == "老张" and d["description"] == "今天聊聊理财"
    assert alice.get("/api/bloggers/overview").json()["counts"]["drafted"] == 1
    assert c.post("/api/helper/next", json={}, headers=bearer).json()["kind"] == "idle"     # 没批准前不发
    ok = alice.post(f"/api/blog-comments/{d['id']}/approve", json={}, headers=H)
    assert ok.status_code == 200 and ok.json()["status"] == "approved"
    task = c.post("/api/helper/next", json={}, headers=bearer).json()
    assert task["kind"] == "comment" and task["comment_id"] == d["id"] and task["content"] == REPLY
    assert task["video"] == {"object_id": "o1", "nonce_id": "n1", "published_at": NOON + 30}
    res = c.post("/api/helper/comment", json={"comment_id": d["id"], "outcome": "sent", "detail": ""}, headers=bearer)
    assert res.json() == {"status": "sent"}
    sent = alice.get("/api/blog-comments?status=sent").json()["comments"]
    assert [x["id"] for x in sent] == [d["id"]]
    assert alice.get("/api/bloggers/overview").json()["helpers"][0]["sent_24h"] == 1


def test_approve_edit_validation(w):
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    vid = w.store.add_video(bid, "o1", NOON, "n1", "文案", NOON)
    cid = w.store.add_comment(w.alice, bid, vid, hid, "原文", "drafted", NOON)
    path = f"/api/blog-comments/{cid}/approve"
    assert alice.post(path, json={"content": "字" * 51}, headers=H).status_code == 400          # 超 comment_max_len
    assert alice.post(path, json={"content": "加我微信 abc12345678 聊"}, headers=H).status_code == 400   # 联系方式
    assert alice.post(path, json={"content": "看 http://x.cn/a"}, headers=H).status_code == 400
    assert alice.post(path, json={"content": "   "}, headers=H).status_code == 400
    assert w.store.get_comment(cid)["status"] == "drafted"
    r = alice.post(path, json={"content": " 改过的文字 "}, headers=H)
    assert r.status_code == 200
    row = w.store.get_comment(cid)
    assert row["status"] == "approved" and row["content"] == "改过的文字" and row["approved_by"] == w.alice
    assert alice.post(path, json={}, headers=H).status_code == 400                                # 已不是草稿
    assert w.client("bob").post(path, json={}, headers=H).status_code == 404
    # 跳过
    vid2 = w.store.add_video(bid, "o2", NOON, "n2", "文案", NOON)
    c2 = w.store.add_comment(w.alice, bid, vid2, hid, "", "flagged", NOON, reason="需要人工写")
    assert alice.post(f"/api/blog-comments/{c2}/approve", json={}, headers=H).status_code == 400   # 没有内容
    assert alice.post(f"/api/blog-comments/{c2}/skip", json={}, headers=H).json()["status"] == "skipped"
    assert alice.post(f"/api/blog-comments/{c2}/skip", json={}, headers=H).status_code == 400
    assert alice.get("/api/blog-comments?status=nonsense").status_code == 400


def test_retry_needs_confirm(w):
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    v1 = w.store.add_video(bid, "o1", NOON, "n1", "文案", NOON)
    v2 = w.store.add_video(bid, "o2", NOON, "n2", "文案", NOON)
    unsure = w.store.add_comment(w.alice, bid, v1, hid, "好", "failed", NOON, reason="结果未确认：小助手 10 分钟没有回报")
    plain = w.store.add_comment(w.alice, bid, v2, hid, "好", "failed", NOON, reason="发送失败")
    r = alice.post(f"/api/blog-comments/{unsure}/retry", json={}, headers=H)
    assert r.status_code == 409 and r.json()["needs_confirm"] is True
    assert alice.post(f"/api/blog-comments/{unsure}/retry", json={"confirm": False}, headers=H).status_code == 409
    assert w.store.get_comment(unsure)["status"] == "failed"
    assert alice.post(f"/api/blog-comments/{unsure}/retry", json={"confirm": True}, headers=H).json()["status"] \
        == "approved"
    assert alice.post(f"/api/blog-comments/{plain}/retry", json={}, headers=H).json()["status"] == "approved"
    assert alice.post(f"/api/blog-comments/{plain}/retry", json={}, headers=H).status_code == 400   # 已经不是失败
    assert w.client("bob").post(f"/api/blog-comments/{plain}/retry", json={}, headers=H).status_code == 404


# ---- 限额 ----

def test_limits_patch_has_no_upper_or_lower_caps(w):
    """每天、每小时整数 >= 1 且没有上限；最短间隔 >= 0 没有 20 秒下限；最长间隔没有 600 上限、不比最短短；
    只有数据库装得下的 2,000,000,000 是技术上限（说「数字太大」）；没有静默时段。"""
    alice = w.client("alice")
    hid, _ = w.pair(alice)
    url = f"/api/helpers/{hid}"
    for bad in ({"per_day": 0}, {"per_hour": 0}, {"per_day": -3}, {"gap_min_sec": -1}, {"gap_min_sec": 300, "gap_max_sec": 200},
                {"gap_max_sec": 100}, {"per_day": "多"}, {"per_day": 2000000001}, {"per_hour": 2000000001},
                {"gap_min_sec": 2000000001, "gap_max_sec": 2000000001}, {"gap_max_sec": 2000000001}):
        r = alice.patch(url, json=bad, headers=H)
        assert r.status_code == 400, bad
        assert r.json()["error"]
    row = w.store.get_helper(hid)
    assert (row["per_day"], row["per_hour"], row["gap_min_sec"], row["gap_max_sec"]) == (20, 6, 180, 600)   # 被拒的没改
    msg = lambda body: alice.patch(url, json=body, headers=H).json()["error"]   # noqa: E731
    assert msg({"per_day": 0}) == "每天最多评论至少 1 条"
    assert msg({"per_hour": 0}) == "每小时最多评论至少 1 条"
    assert msg({"gap_min_sec": -1}) == "两条评论的最短间隔不能小于 0 秒"
    assert msg({"per_day": 2000000001}) == "数字太大"
    assert msg({"per_hour": 2000000001}) == "数字太大"
    assert msg({"gap_min_sec": 2000000001, "gap_max_sec": 2000000001}) == "数字太大"
    assert msg({"gap_max_sec": 2000000001}) == "数字太大"
    assert msg({"gap_min_sec": 300, "gap_max_sec": 200}) == "最长间隔不能比最短间隔短"
    # 没有上限：每天 500、每小时 120、最短 0、最长 3600 都能存，也真的存下来
    r = alice.patch(url, json={"per_day": 500, "per_hour": 120, "gap_min_sec": 0, "gap_max_sec": 3600,
                               "quiet_start": 0, "quiet_end": 6}, headers=H)      # 旧页面还带着静默时段：丢掉
    assert r.status_code == 200
    assert r.json()["limits"] == {"per_day": 500, "per_hour": 120, "gap_min_sec": 0, "gap_max_sec": 3600,
                                  "scan_minutes": 45, "comment_max_len": 50, "ai_per_hour": 30, "material_per_hour": 60}
    row = w.store.get_helper(hid)
    assert (row["per_day"], row["per_hour"], row["gap_min_sec"], row["gap_max_sec"], row["quiet_start"],
            row["quiet_end"]) == (500, 120, 0, 3600, 22, 8)
    assert alice.patch(url, json={"quiet_start": 24}, headers=H).status_code == 200
    assert alice.get("/api/bloggers/overview").json()["helpers"][0]["limits"] == r.json()["limits"]   # 也不回静默时段
    # 刚好 2,000,000,000 可以存；每天 1、每小时 1、间隔 0–0 也可以
    big = {"per_day": 2000000000, "per_hour": 2000000000, "gap_min_sec": 2000000000, "gap_max_sec": 2000000000}
    assert alice.patch(url, json=big, headers=H).status_code == 200
    assert alice.patch(url, json={"per_day": 1, "per_hour": 1, "gap_min_sec": 0, "gap_max_sec": 0}, headers=H).status_code == 200
    assert alice.patch(url, json={"gap_min_sec": 60, "gap_max_sec": 90}, headers=H).status_code == 200
    # 和已有的最小间隔一起判断
    assert alice.patch(url, json={"gap_max_sec": 59}, headers=H).status_code == 400
    # 恢复：清掉暂停
    w.store.update_helper(hid, paused_until=NOON + 1000, pause_reason="风控")
    assert alice.post(f"{url}/resume", headers=H).status_code == 200
    h = w.store.get_helper(hid)
    assert h["paused_until"] == 0 and h["pause_reason"] == ""
    assert alice.patch(url, json={}, headers=H).status_code == 200


def test_helper_count_cap(w):
    alice = w.client("alice")
    for i in range(3):
        assert alice.post("/api/helpers", json={"name": f"电脑{i}"}, headers=H).status_code == 200
    r = alice.post("/api/helpers", json={"name": "第四台"}, headers=H)
    assert r.status_code == 400 and "3" in r.json()["error"]


# ---- 博主管理 ----

def test_blogger_manage(w):
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    h2, _ = w.pair(alice, ip="10.0.0.7")
    assert alice.post("/api/bloggers", json={"helper_id": hid, "finder_username": "v2_blogger", "nickname": "重"},
                      headers=H).status_code == 400                                     # 同一个博主不能加两次
    assert alice.post("/api/bloggers", json={"helper_id": hid, "finder_username": " ", "nickname": ""},
                      headers=H).status_code == 400
    r = alice.patch(f"/api/bloggers/{bid}", json={"instruction": "友好一点", "auto_send": True, "enabled": False},
                    headers=H)
    assert r.status_code == 200
    b = w.store.get_blogger(bid)
    assert (b["instruction"], b["auto_send"], b["enabled"]) == ("友好一点", 1, 0)
    assert alice.patch(f"/api/bloggers/{bid}", json={"instruction": "字" * 1000}, headers=H).status_code == 400
    # 没有启用的博主 → 就绪检查不过
    helper = alice.get("/api/bloggers/overview").json()["helpers"][0]
    assert helper["readiness"]["ready"] is False
    # 换电脑：未发出的评论一起走；换到别人的电脑 404
    vid = w.store.add_video(bid, "o1", NOON, "n", "文案", NOON)
    cid = w.store.add_comment(w.alice, bid, vid, hid, "好", "approved", NOON)
    bob = w.client("bob")
    bh, _ = w.pair(bob, ip="10.0.0.8")
    assert alice.patch(f"/api/bloggers/{bid}", json={"helper_id": bh}, headers=H).status_code == 404
    assert alice.patch(f"/api/bloggers/{bid}", json={"helper_id": h2}, headers=H).status_code == 200
    assert w.store.get_blogger(bid)["helper_id"] == h2 and w.store.get_comment(cid)["helper_id"] == h2
    # 删除：未发出的评论一起删，已发出的、失败的（可能其实发出了）留着
    v2 = w.store.add_video(bid, "o2", NOON, "n2", "文案", NOON)
    sent = w.store.add_comment(w.alice, bid, v2, h2, "旧的", "sent", NOON)
    v3 = w.store.add_video(bid, "o3", NOON, "n3", "文案", NOON)
    unsure = w.store.add_comment(w.alice, bid, v3, h2, "好", "failed", NOON, reason="结果未确认：小助手 10 分钟没有回报")
    assert alice.delete(f"/api/bloggers/{bid}", headers=H).status_code == 200
    assert w.store.get_blogger(bid) is None and w.store.get_comment(cid) is None
    assert w.store.get_comment(sent)["status"] == "sent" and w.store.get_comment(unsure)["status"] == "failed"
    assert alice.get("/api/blog-comments?status=sent").json()["comments"][0]["id"] == sent
    left = alice.get("/api/blog-comments?status=failed").json()["comments"]
    assert [x["id"] for x in left] == [unsure] and left[0]["blogger_nickname"] == "已删除的博主"
    counts = alice.get("/api/bloggers/overview").json()["counts"]
    assert counts["failed"] == 1 and counts["sent"] == 1                 # 「已发出」分页的数字：删了博主也照算
    assert alice.delete(f"/api/bloggers/{bid}", headers=H).status_code == 404


def test_admin_cannot_move_member_blogger_to_own_helper(w):
    alice, boss = w.client("alice"), w.client("boss")
    hid, _ = w.pair(alice)
    bid = alice.post("/api/bloggers", json={"helper_id": hid, "finder_username": "v2_a", "nickname": "甲"},
                     headers=H).json()["id"]
    boss_helper, _ = w.pair(boss, ip="10.0.0.11")
    r = boss.patch(f"/api/bloggers/{bid}", json={"helper_id": boss_helper}, headers=H)
    assert r.status_code == 404
    assert w.store.get_blogger(bid)["helper_id"] == hid


def test_duplicate_blogger_message_only_for_duplicates(w, monkeypatch):
    alice = w.client("alice")
    hid, _ = w.pair(alice)
    from sph_reply.db import DatabaseError

    def boom(*a, **k):
        raise DatabaseError("连接断了")
    monkeypatch.setattr(w.store, "add_blogger", boom)
    r = alice.post("/api/bloggers", json={"helper_id": hid, "finder_username": "v2_new", "nickname": ""}, headers=H)
    assert r.status_code == 500                         # 不是「已经添加过」


def test_blogger_cap_per_helper(w):
    alice = w.client("alice")
    hid, _ = w.pair(alice)
    for i in range(20):
        assert alice.post("/api/bloggers", json={"helper_id": hid, "finder_username": f"u{i}", "nickname": ""},
                          headers=H).status_code == 200
    r = alice.post("/api/bloggers", json={"helper_id": hid, "finder_username": "u20", "nickname": ""}, headers=H)
    assert r.status_code == 400 and "20" in r.json()["error"]


# ---- 搜博主 ----

def test_search_flow(w):
    alice, bob = w.client("alice"), w.client("bob")
    hid, bearer = w.pair(alice)
    c = w.client()
    w.clock.now += 200                                              # 配对时记的在线时间已过期，还没有新心跳
    r = alice.post("/api/bloggers/search", json={"helper_id": hid, "query": "老张"}, headers=H)
    assert r.status_code == 400 and r.json()["error"] == "这台电脑的小助手不在线"
    beat(c, bearer)
    sid = alice.post("/api/bloggers/search", json={"helper_id": hid, "query": "老张"}, headers=H).json()["search_id"]
    assert alice.get(f"/api/bloggers/search/{sid}").json()["state"] == "waiting"
    assert bob.get(f"/api/bloggers/search/{sid}").status_code == 404
    task = c.post("/api/helper/next", json={}, headers=bearer).json()      # 总开关没开，搜索照样派
    assert task == {"kind": "search", "search_id": sid, "query": "老张"}
    c.post("/api/helper/search", json={"search_id": sid, "accounts": [{"username": "v2_x", "nickname": "老张"}],
                                       "error": ""}, headers=bearer)
    done = alice.get(f"/api/bloggers/search/{sid}").json()
    assert done == {"state": "done", "accounts": [{"username": "v2_x", "nickname": "老张"}], "error": ""}
    # 空查询＝当前打开的博主
    sid2 = alice.post("/api/bloggers/search", json={"helper_id": hid, "query": ""}, headers=H).json()["search_id"]
    assert c.post("/api/helper/next", json={}, headers=bearer).json() == {"kind": "search", "search_id": sid2,
                                                                          "query": ""}
    assert alice.get("/api/bloggers/search/nope").json()["state"] == "expired"


# ---- 命令行：后台线程 ----

def test_cli_runs_blogger_loop_and_stops_it(tmp_path, monkeypatch):
    import socket
    import threading

    from sph_reply.cli import main
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    seen = {}

    def fake_run(app, **kw):
        seen["alive"] = [t for t in threading.enumerate() if t.name == "blogger-loop" and t.is_alive()]
        seen["daemon"] = bool(seen["alive"]) and seen["alive"][0].daemon
        seen["service"] = app.state.blogger_service

    monkeypatch.setattr("uvicorn.run", fake_run)
    assert main(["--dir", str(tmp_path), "--demo", "web", "--no-open", "--port", str(port)]) == 0   # 示范模式照样能启动
    assert len(seen["alive"]) == 1 and seen["daemon"]
    seen["alive"][0].join(timeout=5)
    assert not seen["alive"][0].is_alive()                                                       # 停止时事件已 set


# ---- 最终审查修正 ----

def test_retry_after_risk_needs_confirm(w):
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    c = w.client()
    vid = w.store.add_video(bid, "o1", NOON, "n1", "文案", NOON)
    cid = w.store.add_comment(w.alice, bid, vid, hid, "好", "approved", NOON)
    task = c.post("/api/helper/next", json={}, headers=bearer).json()
    assert task["kind"] == "comment" and task["comment_id"] == cid
    r = c.post("/api/helper/comment", json={"comment_id": cid, "outcome": "risk", "detail": "操作过于频繁"},
               headers=bearer)
    assert r.json() == {"status": "failed"}
    assert w.store.get_comment(cid)["reason"].startswith("风控：")
    r = alice.post(f"/api/blog-comments/{cid}/retry", json={}, headers=H)       # 可能已经发出：要确认
    assert r.status_code == 409 and r.json()["needs_confirm"] is True and "风控" in r.json()["error"]
    assert alice.post(f"/api/blog-comments/{cid}/retry", json={"confirm": False}, headers=H).status_code == 409
    assert w.store.get_comment(cid)["status"] == "failed"
    r = alice.post(f"/api/blog-comments/{cid}/retry", json={"confirm": True}, headers=H)
    assert r.status_code == 200 and r.json()["status"] == "approved"


def test_new_blogger_auto_send_defaults_off(w):
    """真机反馈：要先确认再发。新博主默认不自动发送，AI 写好的评论进「待确认」。"""
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    assert alice.get("/api/bloggers/overview").json()["bloggers"][0]["auto_send"] is False
    assert w.store.get_blogger(bid)["auto_send"] == 0
    on = alice.post("/api/bloggers", json={"helper_id": hid, "finder_username": "v2_on", "nickname": "乙",
                                           "auto_send": True}, headers=H)
    assert on.status_code == 200 and w.store.get_blogger(on.json()["id"])["auto_send"] == 1   # 想自动发可以传 true
    c = w.client()
    assert c.post("/api/helper/next", json={}, headers=bearer).json()["kind"] == "scan"
    w.clock.now += 60
    c.post("/api/helper/scan", json={"blogger_id": bid, "ok": True, "videos": [
        {"object_id": "o1", "nonce_id": "n1", "description": "今天聊聊理财", "published_at": NOON + 30}]}, headers=bearer)
    assert w.service.tick() == 1
    assert [x["status"] for x in alice.get("/api/blog-comments?status=drafted").json()["comments"]] == ["drafted"]
    assert alice.get("/api/blog-comments?status=approved").json()["comments"] == []


def test_existing_blogger_keeps_auto_send(w):
    """已有的博主不动：改默认值不碰库里已经存着的开关。"""
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    w.store.update_blogger(bid, auto_send=1)                             # 以前加的博主（当时默认自动发送）
    assert alice.get("/api/bloggers/overview").json()["bloggers"][0]["auto_send"] is True


# ---- 撤回：排队发送里的评论退回待确认 ----

def queued(w, bid, hid, oid="o1", status="approved"):
    vid = w.store.add_video(bid, oid, NOON, "n-" + oid, "文案", NOON)
    return w.store.add_comment(w.alice, bid, vid, hid, "写得真好", status, NOON)


def event_messages(w):
    return [e["message"] for e in w.storage.events(50)]


def test_unapprove_sends_a_queued_comment_back_to_drafted(w):
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    cid = queued(w, bid, hid)
    w.store.transition_comment(cid, "approved", "approved", approved_by=w.alice)
    r = alice.post(f"/api/blog-comments/{cid}/unapprove", headers=H)
    assert r.status_code == 200 and r.json() == {"id": cid, "status": "drafted"}
    row = w.store.get_comment(cid)
    assert row["status"] == "drafted" and row["approved_by"] is None and row["content"] == "写得真好"
    assert any(f"评论 {cid}" in m and "撤回" in m for m in event_messages(w)), event_messages(w)
    # 撤回后小助手领不到；照样能改、能批准
    assert w.client().post("/api/helper/next", json={}, headers=bearer).json()["kind"] != "comment"
    ok = alice.post(f"/api/blog-comments/{cid}/approve", json={"content": "改过的"}, headers=H)
    assert ok.status_code == 200 and w.store.get_comment(cid)["content"] == "改过的"


def test_unapprove_refuses_with_409_once_claimed_or_sent(w):
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    cid = queued(w, bid, hid)
    task = w.client().post("/api/helper/next", json={}, headers=bearer).json()
    assert task["kind"] == "comment" and task["comment_id"] == cid       # 小助手已经领走
    r = alice.post(f"/api/blog-comments/{cid}/unapprove", headers=H)
    assert r.status_code == 409 and "正在发送" in r.json()["error"]
    assert w.store.get_comment(cid)["status"] == "sending"
    w.client().post("/api/helper/comment", json={"comment_id": cid, "outcome": "sent", "detail": ""}, headers=bearer)
    r = alice.post(f"/api/blog-comments/{cid}/unapprove", headers=H)
    assert r.status_code == 409 and "已经发出" in r.json()["error"]
    drafted = queued(w, bid, hid, "o2", status="drafted")
    r = alice.post(f"/api/blog-comments/{drafted}/unapprove", headers=H)
    assert r.status_code == 409 and "待确认" in r.json()["error"]
    assert w.store.get_comment(drafted)["status"] == "drafted"


def test_unapprove_only_for_own_comments(w):
    alice, bob, boss = w.client("alice"), w.client("bob"), w.client("boss")
    hid, bearer, bid = ready_helper(w, alice)
    cid = queued(w, bid, hid)
    assert bob.post(f"/api/blog-comments/{cid}/unapprove", headers=H).status_code == 404     # 别人的：当不存在
    assert w.store.get_comment(cid)["status"] == "approved"
    assert alice.post("/api/blog-comments/999999/unapprove", headers=H).status_code == 404
    assert alice.post(f"/api/blog-comments/{cid}/unapprove").status_code == 403            # 缺 X-Requested-With
    assert w.store.get_comment(cid)["status"] == "approved"
    assert boss.post(f"/api/blog-comments/{cid}/unapprove", headers=H).status_code == 200   # 管理员可以代成员撤回


# ---- 处理中：阶段字段、总览进度、没有 N+1 ----

def test_pending_list_carries_stage_and_material_fields(w):
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    vid = w.store.add_video(bid, "o1", NOON, "n1", "今天聊聊理财", NOON)
    w.store.add_comment(w.alice, bid, vid, hid, "", "pending", NOON)
    rows = alice.get("/api/blog-comments?status=pending").json()["comments"]
    assert len(rows) == 1
    row = rows[0]
    assert {"material_status", "material_at", "stage", "stage_hint", "blogger_nickname", "description"} <= set(row)
    assert row["stage"] == "writing" and row["material_status"] == "wait"   # 测试平台没配看图的 AI：按文案写
    assert row["stage_hint"]


def test_overview_reports_progress_and_next_scan(w):
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    w.store.update_blogger(bid, next_scan_at=NOON + 45 * 60)
    p = alice.get("/api/bloggers/overview").json()["progress"]
    assert p["total"] == 0 and p["next_scan_at"] == NOON + 45 * 60 and {"read_wait", "writing"} <= set(p["stages"])
    for i in range(3):
        vid = w.store.add_video(bid, f"o{i}", NOON, "", "文案", NOON)
        w.store.add_comment(w.alice, bid, vid, hid, "", "pending", NOON)
    data = alice.get("/api/bloggers/overview").json()
    assert data["progress"]["total"] == 3 and data["progress"]["stages"]["writing"] == 3
    assert data["counts"]["pending"] == 3
    other = w.client("bob").get("/api/bloggers/overview").json()["progress"]
    assert other["total"] == 0 and other["next_scan_at"] is None and not any(other["stages"].values())
    w.store.update_blogger(bid, enabled=0)                               # 暂停的博主不算「下次看主页」
    assert alice.get("/api/bloggers/overview").json()["progress"]["next_scan_at"] is None


def test_overview_next_scan_only_counts_bloggers_a_helper_will_visit(w):
    """审查 M-9：从没看过（0）算「已到时间」，不当成没有可看的博主；只算电脑在线、总开关开着的博主；
    都不满足时是 null（页面不显示时间）。"""
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)

    def nxt():
        return alice.get("/api/bloggers/overview").json()["progress"]["next_scan_at"]

    w.store.update_blogger(bid, next_scan_at=0)
    assert nxt() == 0
    w.store.update_blogger(bid, next_scan_at=NOON + 600)
    assert nxt() == NOON + 600
    w.store.update_helper(hid, auto_enabled=0)                           # 总开关关着：不会去看
    assert nxt() is None
    w.store.update_helper(hid, auto_enabled=1, last_seen_at=NOON - 91)   # 电脑离线：也不会去看
    assert nxt() is None
    w.store.update_helper(hid, last_seen_at=NOON)
    assert nxt() == NOON + 600


def test_queued_comments_say_why_they_are_not_sent(w):
    """审查 M-15：「排队发送」里每条已批准的评论说清为什么还没发；能发的（只是在排队）不写。
    判断照 approved_for_helper（博主没暂停）和 next_task（电脑在线、没暂停、总开关开着、就绪）。"""
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    cid = queued(w, bid, hid)

    def hint():
        rows = alice.get("/api/blog-comments?status=approved").json()["comments"]
        return next(r for r in rows if r["id"] == cid)["send_hint"]

    def claim():
        return w.client().post("/api/helper/next", json={}, headers=bearer).json()["kind"]

    assert hint() == ""
    w.store.update_blogger(bid, enabled=0)
    assert hint() == "博主已暂停，恢复后才发"
    w.store.update_blogger(bid, enabled=1)
    w.store.update_helper(hid, last_seen_at=NOON - 91)
    assert hint() == "电脑离线，运行小助手后接着发"
    w.store.update_helper(hid, last_seen_at=NOON, paused_until=NOON + 600, pause_reason="评论受限")
    assert hint() == "电脑暂停中（评论受限），暂停结束后接着发"
    w.store.update_helper(hid, paused_until=0, pause_reason="", auto_enabled=0)
    assert hint() == "这台电脑的「自动评论」关着，打开后才发"
    w.store.update_helper(hid, auto_enabled=1, page_ready=0)
    assert hint().startswith("电脑还差一步：") and "视频号" in hint()
    assert claim() != "comment"                                          # 真的领不到
    w.store.update_helper(hid, page_ready=1)
    assert hint() == ""
    assert claim() == "comment"                                          # 能发：小助手来就领走
    rows = alice.get("/api/blog-comments?status=pending").json()["comments"]
    assert all(r["send_hint"] == "" for r in rows)                       # 只有已批准的才有


def count_queries(w, run):
    db = w.storage.db
    seen = []
    originals = {name: getattr(db, name) for name in ("all", "one", "scalar", "execute")}

    def wrap(name):
        def call(sql, params=()):
            seen.append(sql)
            return originals[name](sql, params)
        return call

    for name in originals:
        setattr(db, name, wrap(name))
    try:
        run()
    finally:
        for name in originals:
            delattr(db, name)                                           # 去掉实例上的替身，露出原来的方法
    return len(seen)


def test_pending_list_and_overview_do_not_query_per_comment(w):
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    w.store.set_material_cap(hid, True)

    def add(n, start):
        for i in range(start, start + n):
            vid = w.store.add_video(bid, f"o{i}", NOON, "", "文案", NOON)
            w.store.add_comment(w.alice, bid, vid, hid, "", "pending", NOON)
            vid = w.store.add_video(bid, f"a{i}", NOON, "", "文案", NOON)
            w.store.add_comment(w.alice, bid, vid, hid, "写得好", "approved", NOON)     # 排队发送：逐条说明为什么没发

    def both():
        assert alice.get("/api/blog-comments?status=pending").status_code == 200
        assert alice.get("/api/blog-comments?status=approved").status_code == 200
        assert alice.get("/api/bloggers/overview").status_code == 200

    add(2, 0)
    few = count_queries(w, both)
    add(8, 2)
    assert count_queries(w, both) == few


def test_blogger_needs_paired_computer(w):
    alice = w.client("alice")
    hid, _ = w.pair(alice)
    pending = alice.post("/api/helpers", json={"name": "没配对"}, headers=H).json()["helper_id"]
    r = alice.post("/api/bloggers", json={"helper_id": pending, "finder_username": "v2_x", "nickname": ""}, headers=H)
    assert r.status_code == 400 and r.json()["error"] == "这台电脑还没配对完成"
    assert w.store.blogger_by_username(w.alice, "v2_x") is None
    bid = alice.post("/api/bloggers", json={"helper_id": hid, "finder_username": "v2_x", "nickname": ""},
                     headers=H).json()["id"]
    r = alice.patch(f"/api/bloggers/{bid}", json={"helper_id": pending}, headers=H)
    assert r.status_code == 400 and r.json()["error"] == "这台电脑还没配对完成"
    assert w.store.get_blogger(bid)["helper_id"] == hid


def test_search_refused_while_paused(w):
    alice = w.client("alice")
    hid, bearer = w.pair(alice)
    beat(w.client(), bearer)
    w.store.update_helper(hid, paused_until=NOON + 3 * 3600 + 125, pause_reason="评论受限或操作频繁，已暂停 24 小时")
    r = alice.post("/api/bloggers/search", json={"helper_id": hid, "query": ""}, headers=H)
    assert r.status_code == 400
    msg = r.json()["error"]
    assert "已暂停" in msg and "评论受限或操作频繁" in msg and "3 小时 2 分钟" in msg
    assert alice.post(f"/api/helpers/{hid}/resume", headers=H).status_code == 200
    r = alice.post("/api/bloggers/search", json={"helper_id": hid, "query": ""}, headers=H)
    assert r.status_code == 200 and r.json()["search_id"]


def test_skip_commented_switch(w):
    """「跳过已评论」：每个博主一个开关，默认关；打开时把还没发出、视频已经评论过的评论一次跳过，回报跳过几条。
    按微信认（发的时候记下的 sender_wx / sender_self），别人的博主改不了。"""
    alice, bob = w.client("alice"), w.client("bob")
    hid, bearer, bid = ready_helper(w, alice)
    assert alice.get("/api/bloggers/overview").json()["bloggers"][0]["skip_commented"] is False
    # 同一个视频：这个微信（视频号身份 v2_me）在 alice 的另一个博主记录下已经发过一条；这个博主下还排着一条
    other = w.store.add_blogger(w.alice, hid, "v2_other", "旧", NOON)
    done = w.store.add_comment(w.alice, other, w.store.add_video(other, "o1", NOON), hid, "评论过了", "sent", NOON)
    w.storage.db.execute(f"UPDATE {w.storage.db.t('blog_comments')} SET sender_self = 'v2_me' WHERE id = ?", (done,))
    queued = w.store.add_comment(w.alice, bid, w.store.add_video(bid, "o1", NOON), hid, "又写一条", "approved", NOON)
    fresh = w.store.add_comment(w.alice, bid, w.store.add_video(bid, "o2", NOON), hid, "新视频", "approved", NOON)
    assert bob.patch(f"/api/bloggers/{bid}", json={"skip_commented": True}, headers=H).status_code == 404
    r = alice.patch(f"/api/bloggers/{bid}", json={"skip_commented": True}, headers=H)
    assert r.status_code == 200 and r.json() == {"ok": True, "skipped": 1, "rewritten": 0}
    assert w.store.get_blogger(bid)["skip_commented"] == 1
    assert w.store.get_comment(queued)["status"] == "skipped" and w.store.get_comment(fresh)["status"] == "approved"
    assert alice.get("/api/bloggers/overview").json()["bloggers"][0]["skip_commented"] is True
    # 已经开着再开：不重复清；关掉：跳过的不补发
    assert alice.patch(f"/api/bloggers/{bid}", json={"skip_commented": True}, headers=H).json()["skipped"] == 0
    assert alice.patch(f"/api/bloggers/{bid}", json={"skip_commented": False}, headers=H).json()["skipped"] == 0
    assert w.store.get_blogger(bid)["skip_commented"] == 0
    assert w.store.get_comment(queued)["status"] == "skipped"


# ---- 回复比例、门槛、人数、间隔（reply_*） ----

def test_patch_reply_settings_saved_and_listed(w):
    from sph_reply.blogger_web import BAD_SHARE  # noqa: F401
    alice = w.client("alice")
    hid, _bearer, bid = ready_helper(w, alice)
    other = alice.post("/api/bloggers", json={"helper_id": hid, "finder_username": "v2_other", "nickname": "乙"},
                       headers=H).json()["id"]
    r = alice.patch(f"/api/bloggers/{bid}", json={"reply_share": 100, "reply_threshold": 0, "reply_people": 3,
                                                  "reply_gap_minutes": 0}, headers=H)
    assert r.status_code == 200, r.text
    rows = {b["id"]: b for b in alice.get("/api/bloggers/overview").json()["bloggers"]}
    keys = ("reply_share", "reply_threshold", "reply_people", "reply_gap_minutes")
    assert [rows[bid][k] for k in keys] == [100, 0, 3, 0]
    assert [rows[other][k] for k in keys] == [50, 20, 1, 10]


def test_patch_reply_settings_rejects_bad_values(w):
    from sph_reply.blogger_service import LIMIT_MAX
    from sph_reply.blogger_web import BAD_GAP, BAD_PEOPLE, BAD_SHARE, BAD_THRESHOLD
    alice = w.client("alice")
    _hid, _bearer, bid = ready_helper(w, alice)

    def bad(body, message):
        r = alice.patch(f"/api/bloggers/{bid}", json=body, headers=H)
        assert r.status_code == 400, (body, r.text)
        assert r.json()["error"] == message, (body, r.text)

    bad({"reply_share": -1}, BAD_SHARE)
    bad({"reply_share": 101}, BAD_SHARE)
    bad({"reply_share": True}, BAD_SHARE)
    bad({"reply_threshold": -1}, BAD_THRESHOLD)
    bad({"reply_threshold": LIMIT_MAX + 1}, BAD_THRESHOLD)
    bad({"reply_people": 0}, BAD_PEOPLE)
    bad({"reply_people": LIMIT_MAX + 1}, BAD_PEOPLE)
    bad({"reply_gap_minutes": -1}, BAD_GAP)
    bad({"reply_gap_minutes": LIMIT_MAX + 1}, BAD_GAP)
    for key, message in (("reply_share", BAD_SHARE), ("reply_threshold", BAD_THRESHOLD),
                         ("reply_people", BAD_PEOPLE), ("reply_gap_minutes", BAD_GAP)):
        bad({key: "5.5"}, message)
        bad({key: 5.5}, message)
        bad({key: True}, message)
    b = w.store.get_blogger(bid)
    assert (b["reply_share"], b["reply_threshold"], b["reply_people"], b["reply_gap_minutes"]) == (50, 20, 1, 10)
    ok = alice.patch(f"/api/bloggers/{bid}", json={"reply_threshold": LIMIT_MAX, "reply_people": LIMIT_MAX,
                                                   "reply_gap_minutes": LIMIT_MAX}, headers=H)
    assert ok.status_code == 200, ok.text


def _reply_row(w, bid, hid, vid, slot, target, nick, status="drafted"):
    return w.store.db.insert(
        f"INSERT INTO {w.store.db.t('blog_comments')} (owner_id, blogger_id, video_id, helper_id, content, status, reason,"
        f" created_at, kind, reply_comment_id, reply_nickname, reply_slot) VALUES (?, ?, ?, ?, '稿', ?, '', ?, 'reply', ?, ?, ?)",
        (w.alice, bid, vid, hid, status, NOON, target, nick, slot))


def test_move_blogger_with_sibling_rows(w):
    alice = w.client("alice")
    hid, _bearer, bid = ready_helper(w, alice)
    h2, _ = w.pair(alice, ip="10.0.0.7")
    vid = w.store.add_video(bid, "o1", NOON, "n", "文案", NOON)
    main = _reply_row(w, bid, hid, vid, 0, "c1", "甲")
    sib = _reply_row(w, bid, hid, vid, 1, "c2", "乙", status="pending")
    r = alice.patch(f"/api/bloggers/{bid}", json={"helper_id": h2}, headers=H)
    assert r.status_code == 200, r.text
    assert w.store.get_blogger(bid)["helper_id"] == h2
    assert [w.store.get_comment(c)["helper_id"] for c in (main, sib)] == [h2, h2]


def test_move_blogger_conflict_skips_row(w):
    from sph_reply.blogger_store import MOVE_TAKEN
    alice = w.client("alice")
    hid, _bearer, bid = ready_helper(w, alice)
    h2, _ = w.pair(alice, ip="10.0.0.7")
    v1 = w.store.add_video(bid, "o1", NOON, "n1", "文案", NOON)
    v2 = w.store.add_video(bid, "o2", NOON, "n2", "文案", NOON)
    taken = _reply_row(w, bid, hid, v1, 0, "c1", "甲", status="approved")
    other = _reply_row(w, bid, hid, v2, 0, "c9", "丙")
    w.store.add_comment(w.alice, bid, v1, h2, "新电脑已发", "sent", NOON)
    r = alice.patch(f"/api/bloggers/{bid}", json={"helper_id": h2}, headers=H)
    assert r.status_code == 200, r.text
    assert w.store.get_blogger(bid)["helper_id"] == h2
    row = w.store.get_comment(taken)
    assert (row["status"], row["reason"], row["reply_comment_id"], row["reply_nickname"]) == ("skipped", MOVE_TAKEN, "", "")
    assert w.store.get_comment(other)["helper_id"] == h2
    assert any(MOVE_TAKEN in m for m in event_messages(w))
