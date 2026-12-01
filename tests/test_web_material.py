"""读懂视频再评论：网页接口（领任务带能力、上传素材、请求体上限、评论列表带素材栏位）。

照 tests/test_web_bloggers.py 的 World 写法：假时钟、假 AI、假 vision、素材目录用 tmp_path，不连网、不连微信。
"""
import base64
import json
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
REPLY = "看着就香，火候讲得真清楚"
SUMMARY = "博主在厨房做红烧肉，边做边讲火候。"
JPEG = b"\xff\xd8\xff\xe0" + b"fake-jpeg" * 4
M4A = b"\x00\x00\x00\x18ftypM4A " + b"fake-audio" * 4
MB = 1024 * 1024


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
        self.root = tmp_path / "material"
        self.storage = Storage.sqlite()
        self.users = UserService(self.storage, clock=self.clock)
        self.boss = self.users.add_user("boss", PW, role="admin")["id"]
        self.alice = self.users.add_user("alice", PW)["id"]
        self.bob = self.users.add_user("bob", PW)["id"]
        cfg = load_config()
        cfg["downloads"]["dir"] = str(tmp_path / "downloads")          # 不读项目里真实的 data/downloads
        cfg["blogger"]["material_dir"] = str(self.root)                 # 不碰项目里真实的 data/material
        self.manager = AccountManager(self.storage, cfg, client_factory=lambda p: DemoClient(NOON),
                                      cipher=SessionCipher(tmp_path / "session.key"), worker_id="w1",
                                      clock=self.clock, spawn=lambda fn: fn(), completer=None)
        self.manager.start(run_threads=False)
        self.manager.completer = lambda system, user: REPLY
        self.app = create_app(self.manager, allowed_hosts={"testserver"}, users=self.users)
        self.service = self.app.state.blogger_service
        self.store = self.service.store
        self.seen = []
        self.service.vision = lambda: self._see                        # 假的看图 AI（不连网）
        self.service.transcriber = lambda: None

    def _see(self, system, user, images):
        self.seen.append((system, user, images))
        return SUMMARY

    def client(self, username=None, ip="testclient"):
        c = TestClient(self.app, client=(ip, 50000))
        if username:
            r = c.post("/api/auth/login", json={"username": username, "password": PW}, headers=H)
            assert r.status_code == 200, r.text
        return c

    def pair(self, web, name="电脑", ip="10.0.0.1"):
        made = web.post("/api/helpers", json={"name": name}, headers=H)
        assert made.status_code == 200, made.text
        r = self.client(ip=ip).post("/api/helper/pair", json={"code": made.json()["code"], "device_name": "PC",
                                                              "version": "0.1.0"})
        assert r.status_code == 200, r.text
        return made.json()["helper_id"], {"Authorization": "Bearer " + r.json()["token"]}

    def video(self, vid):
        return self.store.db.one(f"SELECT * FROM {self.storage.db.t('blog_videos')} WHERE id = ?", (vid,))

    def entries(self):
        return sorted(p.name for p in self.root.iterdir()) if self.root.exists() else []


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    yield world
    world.storage.close()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def ready_with_video(w, web, ip="10.0.0.1"):
    """alice 的一台电脑：配对、加博主、心跳、开总开关；领一次扫描任务并交回一条新视频。返回 (bearer, 视频 id)。"""
    hid, bearer = w.pair(web, ip=ip)
    c = w.client()
    bid = web.post("/api/bloggers", json={"helper_id": hid, "finder_username": "v2_blogger", "nickname": "老张"},
                   headers=H).json()["id"]
    assert c.post("/api/helper/heartbeat", json=ENV, headers=bearer).status_code == 200
    assert web.post(f"/api/helpers/{hid}/auto", json={"enabled": True}, headers=H).json()["ready"] is True
    t = c.post("/api/helper/next", json={}, headers=bearer).json()
    assert t["kind"] == "scan"
    r = c.post("/api/helper/scan", json={"blogger_id": bid, "ok": True, "videos": [
        {"object_id": "o1", "nonce_id": "n1", "description": "今天讲讲怎么做红烧肉", "published_at": NOON - 60}]},
        headers=bearer)
    assert r.status_code == 200 and r.json()["queued"] == 1, r.text
    vid = w.store.video_by_object(bid, "o1")["id"]
    return bearer, vid


def material_body(vid, **over):
    body = {"video_id": vid, "ok": True, "kind": "video", "frames": [b64(JPEG)] * 3, "audio": b64(M4A),
            "audio_format": "m4a", "duration": 30, "music": "",
            "comments": [{"content": "火候讲得太细了", "like_count": 12}],
            "used": ["frames", "audio", "comments"], "note": ""}
    body.update(over)
    return body


def claim(w, c, bearer):
    t = c.post("/api/helper/next", json={"caps": ["material"]}, headers=bearer)
    assert t.status_code == 200, t.text
    assert t.json()["kind"] == "material", t.json()
    return t.json()


# ---- 领任务 ----

def test_next_without_body_still_works(w):
    web, c = w.client("alice"), w.client()
    bearer, vid = ready_with_video(w, web)
    # 旧小助手：不带体、带空体、带 {}，都照常工作，不派素材任务
    r = c.post("/api/helper/next", headers=bearer)
    assert r.status_code == 200 and r.json()["kind"] == "idle", r.text
    assert c.post("/api/helper/next", content=b"", headers=bearer).json()["kind"] == "idle"
    assert c.post("/api/helper/next", json={}, headers=bearer).json()["kind"] == "idle"
    assert c.post("/api/helper/next", json={"caps": []}, headers=bearer).json()["kind"] == "idle"
    assert w.video(vid)["material_status"] == "wait"
    helper = web.get("/api/bloggers/overview").json()["helpers"][0]
    assert helper["material_cap"] is False


def test_next_with_caps_gets_material_task(w):
    web, c = w.client("alice"), w.client()
    bearer, vid = ready_with_video(w, web)
    t = claim(w, c, bearer)
    assert t == {"kind": "material", "video_id": vid, "object_id": "o1", "nonce_id": "n1",
                 "username": "v2_blogger", "published_at": NOON - 60, "want_audio": False}
    assert w.video(vid)["material_status"] == "busy"
    assert web.get("/api/bloggers/overview").json()["helpers"][0]["material_cap"] is True
    # caps 最多 8 项、每项最多 20 字
    assert c.post("/api/helper/next", json={"caps": ["x"] * 9}, headers=bearer).status_code == 400
    assert c.post("/api/helper/next", json={"caps": ["m" * 21]}, headers=bearer).status_code == 400
    # 旧小助手（不声明）领任务后能力记回 0
    assert c.post("/api/helper/next", headers=bearer).status_code == 200
    assert web.get("/api/bloggers/overview").json()["helpers"][0]["material_cap"] is False


# ---- 上传素材 ----

def test_material_upload_validates_payload(w):
    web, c = w.client("alice"), w.client()
    bearer, vid = ready_with_video(w, web)
    claim(w, c, bearer)

    def post(**over):
        return c.post("/api/helper/material", json=material_body(vid, **over), headers=bearer)

    bad_cases = [
        {"frames": [b64(b"\x89PNG\r\n\x1a\n" + b"x" * 20)]},              # 截图不是 JPEG
        {"frames": ["@@@这不是base64@@@"]},                                # base64 乱码
        {"frames": [b64(JPEG)], "audio": "!!!"},                           # 音频 base64 乱码
        {"frames": [b64(JPEG)] * 17},                                      # 超过 16 张
        {"audio": b64(b"ID3\x03\x00\x00\x00" + b"x" * 30)},               # 音频不是 m4a（第 4–8 字节不是 ftyp）
        {"audio_format": "mp3"},                                           # 格式不认得
        {"audio_format": ""},                                              # 有音频却没说格式
        {"frames": [""]},                                                  # 空截图
        {"kind": "gif"},
        {"used": ["frames", "username"]},
        {"comments": [{"content": "好", "like_count": 1}] * 21},          # 热评超过 20 条
        {"duration": -1},
        {"video_id": "1/../../etc"},
    ]
    for over in bad_cases:
        r = post(**over)
        assert r.status_code == 422, (over.keys(), r.status_code, r.text)
        assert r.json()["error"]
    # 解码后合计超过 8 MB → 413（请求体本身没超过 12 MB）
    big = [b64(JPEG + b"\0" * (1_000_000 - len(JPEG)))] * 9                 # 9 张 × 100 万字节
    r = post(frames=big, audio="", audio_format="")
    assert r.status_code == 413, r.text
    # 什么都没存，状态不变
    v = w.video(vid)
    assert v["material_status"] == "busy" and v["hot_comments"] == "" and w.entries() == []
    # 文案类超长截断，不拒绝
    ok = post(note="原" * 500, music="歌" * 300, comments=[{"content": "长" * 300, "like_count": 1}],
              reply_candidates=[{"comment_id": "c1", "nickname": "小李", "content": "好" * 300, "like_count": 2,
                                 "username": "v2_x"}, "坏的", {"nickname": "没编号"}])
    assert ok.status_code == 200 and ok.json()["status"] == "uploaded", ok.text
    meta = json.loads((w.root / str(vid) / "meta.json").read_text(encoding="utf-8"))
    assert meta["note"] == "原" * 200 and meta["music"] == "歌" * 100
    assert meta["comments"] == [{"content": "长" * 100, "like_count": 1}]
    assert json.loads(w.video(vid)["reply_candidates"]) == [
        {"comment_id": "c1", "nickname": "小李", "content": "好" * 100, "like_count": 2}]


def test_material_late_upload_is_409(w):
    web, c = w.client("alice"), w.client()
    bearer, vid = ready_with_video(w, web)
    claim(w, c, bearer)
    _bob_hid, bob_bearer = w.pair(w.client("bob"), ip="10.0.0.2")
    r = c.post("/api/helper/material", json=material_body(vid), headers=bob_bearer)
    assert r.status_code == 404                                         # 别人的视频
    assert c.post("/api/helper/material", json=material_body(99999), headers=bearer).status_code == 404
    w.clock.now += 1201                                                 # MATERIAL_TIMEOUT 1200 秒（long-video-contract）
    w.service.process_materials()                                       # 超时退回 wait
    assert w.video(vid)["material_status"] == "wait"
    r = c.post("/api/helper/material", json=material_body(vid), headers=bearer)
    assert r.status_code == 409 and r.json()["error"], r.text
    assert w.video(vid)["material_status"] == "wait" and w.entries() == []
    anon = w.client()                                                   # 不带令牌
    assert anon.post("/api/helper/material", json=material_body(vid)).status_code == 401


def test_material_upload_image_post(w):
    web, c = w.client("alice"), w.client()
    bearer, vid = ready_with_video(w, web)
    claim(w, c, bearer)
    r = c.post("/api/helper/material", json=material_body(
        vid, kind="images", music="晴天 — 周杰伦", audio="", audio_format="",
        used=["images", "music", "comments"]), headers=bearer)
    assert r.status_code == 200 and r.json() == {"ok": True, "status": "uploaded"}, r.text
    meta = json.loads((w.root / str(vid) / "meta.json").read_text(encoding="utf-8"))
    assert meta["kind"] == "images" and meta["music"] == "晴天 — 周杰伦"
    assert meta["used"] == ["images", "music", "comments"]
    assert not (w.root / str(vid) / "audio.m4a").exists()
    assert w.service.process_materials() == 1
    assert "作品里的图片" in w.seen[0][0] and "晴天 — 周杰伦" in w.seen[0][1]
    assert w.video(vid)["material_used"] == "images,music,comments"


def test_material_body_limit_only_for_bearer_material_path(w):
    web, c = w.client("alice"), w.client()
    bearer, vid = ready_with_video(w, web)
    claim(w, c, bearer)
    frame = JPEG + b"\0" * (800_000 - len(JPEG))                        # 3 张 base64 后约 3.2 MB
    body = json.dumps(material_body(vid, frames=[b64(frame)] * 3, audio="", audio_format="")).encode()
    assert 3 * MB < len(body) < 12 * MB
    json_type = {"content-type": "application/json"}
    # 带 Bearer 发到 material：能进
    r = c.post("/api/helper/material", content=body, headers={**bearer, **json_type})
    assert r.status_code == 200 and r.json()["status"] == "uploaded", r.text
    # 带 Bearer 发到别的路径（scan 另有 8 MB，见下一个测试）：仍是 1 MB
    assert c.post("/api/helper/next", content=body, headers={**bearer, **json_type}).status_code == 413
    assert c.post("/api/helper/material/", content=body, headers={**bearer, **json_type}).status_code == 413
    # 同一路径不带 Bearer（不带令牌、别的认证方式、登录过的网页）：1 MB
    assert w.client().post("/api/helper/material", content=body, headers=json_type).status_code == 413
    assert w.client().post("/api/helper/material", content=body,
                           headers={"Authorization": "Basic YWJjOmRlZg==", **json_type}).status_code == 413
    assert web.post("/api/helper/material", content=body, headers={**H, **json_type}).status_code == 413
    # 带 Bearer 也不能超过 12 MB
    huge = b"{" + b" " * (12 * MB) + b"}"
    assert c.post("/api/helper/material", content=huge, headers={**bearer, **json_type}).status_code == 413

    # 不带 Content-Length、分块送来：边收边数，用同样的上限
    def chunks(data):
        for i in range(0, len(data), 64 * 1024):
            yield data[i:i + 64 * 1024]
    assert c.post("/api/helper/next", content=chunks(body), headers={**bearer, **json_type}).status_code == 413
    late = c.post("/api/helper/material", content=chunks(body), headers={**bearer, **json_type})
    assert late.status_code == 409                                      # 进得去（已经交过，所以是迟到）
    assert c.post("/api/helper/material", content=chunks(huge), headers={**bearer, **json_type}).status_code == 413


def test_scan_body_limit_8mb_only_with_bearer(w):
    """scan-backlog-contract：看主页一次最多交 1000 个视频，带 Bearer 发到 /api/helper/scan 放宽到 8 MB；
    不带 Bearer、或者超过 8 MB 照旧 413。"""
    web, c = w.client("alice"), w.client()
    bearer, _vid = ready_with_video(w, web)
    json_type = {"content-type": "application/json"}
    bid = web.get("/api/bloggers/overview").json()["bloggers"][0]["id"]
    video = {"nonce_id": "n", "description": "字" * 300, "published_at": 0, "comment_count": 0, "like_count": 0}
    videos = [{**video, "object_id": f"big{i}"} for i in range(1000)]
    body = json.dumps({"blogger_id": bid, "ok": True, "videos": videos, "error": "", "risk": False}).encode()
    assert 1 * MB < len(body) < 8 * MB                                  # 1000 个视频、每个 300 字（转义后约 1.8 KB）
    r = c.post("/api/helper/scan", content=body, headers={**bearer, **json_type})
    assert r.status_code == 200, r.text
    assert w.client().post("/api/helper/scan", content=body, headers=json_type).status_code == 413   # 不带令牌
    assert web.post("/api/helper/scan", content=body, headers={**H, **json_type}).status_code == 413
    huge = b"{" + b" " * (8 * MB) + b"}"
    r = c.post("/api/helper/scan", content=huge, headers={**bearer, **json_type})
    assert r.status_code == 413 and r.json()["error"] == "看主页的结果太大（最多 8 MB）"


# ---- 评论列表 ----

def test_comment_list_includes_summary_fields(w):
    web, c = w.client("alice"), w.client()
    bearer, vid = ready_with_video(w, web)
    rows = web.get("/api/blog-comments").json()["comments"]
    assert len(rows) == 1
    assert {k: rows[0][k] for k in ("summary", "material_used", "material_note", "material_status")} == \
        {"summary": "", "material_used": "", "material_note": "", "material_status": "wait"}
    claim(w, c, bearer)
    assert c.post("/api/helper/material", json=material_body(vid, note="音轨太长，只取前 10 分钟"),
                  headers=bearer).status_code == 200
    assert w.service.tick() == 1                                        # 写摘要，再写稿
    row = web.get("/api/blog-comments").json()["comments"][0]
    assert row["summary"] == SUMMARY and row["material_status"] == "ready"
    assert row["material_used"] == "frames,comments"                    # 没配置语音识别：音轨没用上
    assert row["material_note"] == "音轨太长，只取前 10 分钟"
    assert row["content"] == REPLY
    # 别人看不到
    assert w.client("bob").get("/api/blog-comments").json()["comments"] == []
