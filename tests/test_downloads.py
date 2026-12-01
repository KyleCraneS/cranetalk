"""平台下载：manifest 读取（容错）和两条下载路由。不连网、不碰 data/。"""
import hashlib
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sph_reply import auth, download_mirror
from sph_reply.accounts import AccountManager
from sph_reply.config import load_config
from sph_reply.crypto import SessionCipher
from sph_reply.demo import DemoClient
from sph_reply.downloads import latest_helper_version, load_manifest, public_items, version_key
from sph_reply.store import Storage
from sph_reply.users import UserService
from sph_reply.web import create_app

NOON = int(time.mktime((2027, 1, 15, 14, 0, 0, 0, 0, -1)))
H = {"X-Requested-With": "sph-reply"}
PW = "correct-horse-9"
HELPER_BYTES = bytes(range(256)) * 8
WECHAT_BYTES = b"wechat-installer" * 50


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT", {"n": 2 ** 8, "r": 8, "p": 1})


def item(key, file, data, **over):
    base = {"key": key, "file": file, "title": "标题" + key, "version": "20261113-h5" if key == "helper" else "4.1.13",
            "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "uploaded_at": 1790000000}
    return {**base, **over}


def write_folder(folder, items, files):
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (folder / name).write_bytes(data)
    (folder / "manifest.json").write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")


def test_version_key():
    assert version_key("20261113-h4") == (20261113, 4)
    assert version_key("20261113-h10") > version_key("20261113-h4")
    assert version_key("20261114-h1") > version_key("20261113-h10")
    assert version_key("0.1.0") is None and version_key("") is None
    assert version_key(None) is None


def test_manifest_tolerates_missing_corrupt_and_mismatched_files(tmp_path):
    assert load_manifest(None) == {} and load_manifest(tmp_path / "nope") == {}
    folder = tmp_path / "d"
    folder.mkdir()
    assert load_manifest(folder) == {}                                  # 没有 manifest
    (folder / "manifest.json").write_text("{损坏", encoding="utf-8")
    assert load_manifest(folder) == {}                                  # 损坏 JSON
    (folder / "manifest.json").write_text('["不是对象"]', encoding="utf-8")
    assert load_manifest(folder) == {}
    (folder / "manifest.json").write_text('{"items": "x"}', encoding="utf-8")
    assert load_manifest(folder) == {}

    good = item("helper", "helper.exe", HELPER_BYTES)
    write_folder(folder, [
        good,
        item("wechat", "../evil.exe", WECHAT_BYTES),                    # file 含 ..
        item("wechat", "a/b.exe", WECHAT_BYTES),                        # 含 /
        item("wechat", "a\\b.exe", WECHAT_BYTES),                       # 含 \
        item("wechat", "gone.exe", WECHAT_BYTES),                       # 文件不存在
        item("other", "other.exe", WECHAT_BYTES),                       # key 不认
        item("wechat", "wx.exe", WECHAT_BYTES, size=len(WECHAT_BYTES) + 1),   # 大小不符
        item("wechat", "wx2.exe", WECHAT_BYTES, size="12"),            # 类型不对
        item("wechat", "wx3.exe", WECHAT_BYTES, size=True),            # bool 不算整数
        item("wechat", "wx4.exe", WECHAT_BYTES, sha256="ABC"),         # sha256 不是 64 位小写十六进制
        item("wechat", "wx5.exe", WECHAT_BYTES, uploaded_at="x"),
        "垃圾项", 7, None,
    ], {"helper.exe": HELPER_BYTES, "wx.exe": WECHAT_BYTES, "wx2.exe": WECHAT_BYTES, "wx3.exe": WECHAT_BYTES,
        "wx4.exe": WECHAT_BYTES, "wx5.exe": WECHAT_BYTES})
    assert list(load_manifest(folder)) == ["helper"]
    assert load_manifest(folder)["helper"]["file"] == "helper.exe"

    # 修复后立刻生效（每次都重新读）
    write_folder(folder, [good, item("wechat", "wx.exe", WECHAT_BYTES)], {"wx.exe": WECHAT_BYTES})
    assert sorted(load_manifest(folder)) == ["helper", "wechat"]
    # 文件被删 → 该项消失
    (folder / "helper.exe").unlink()
    assert list(load_manifest(folder)) == ["wechat"]


def test_public_items_and_latest_version(tmp_path):
    folder = tmp_path / "d"
    write_folder(folder, [item("helper", "h.exe", HELPER_BYTES), item("wechat", "w.exe", WECHAT_BYTES)],
                 {"h.exe": HELPER_BYTES, "w.exe": WECHAT_BYTES})
    manifest = load_manifest(folder)
    rows = public_items(manifest)
    assert {r["key"] for r in rows} == {"helper", "wechat"}
    for r in rows:
        assert set(r) == {"key", "title", "version", "size"}
    assert latest_helper_version(manifest) == "20261113-h5"
    assert latest_helper_version({}) is None
    bad = {"helper": {**manifest["helper"], "version": "dev"}}
    assert latest_helper_version(bad) is None                           # 版本格式不对＝未知


class World:
    def __init__(self, tmp_path, mirror=None):
        self.folder = tmp_path / "downloads"
        write_folder(self.folder, [item("helper", "sph-helper-h5.exe", HELPER_BYTES),
                                   item("wechat", "WeChat4.1.13.exe", WECHAT_BYTES)],
                     {"sph-helper-h5.exe": HELPER_BYTES, "WeChat4.1.13.exe": WECHAT_BYTES,
                      "secrets.txt": b"top secret"})
        self.storage = Storage.sqlite()
        self.users = UserService(self.storage, clock=lambda: NOON)
        self.alice = self.users.add_user("alice", PW)["id"]
        cfg = load_config()
        cfg["downloads"]["dir"] = str(self.folder)
        if mirror:
            cfg["downloads"].update(mirror)
        self.manager = AccountManager(self.storage, cfg, client_factory=lambda p: DemoClient(NOON),
                                      cipher=SessionCipher(tmp_path / "session.key"), worker_id="w1",
                                      clock=lambda: NOON, spawn=lambda fn: fn(), completer=None)
        self.manager.start(run_threads=False)
        self.app = create_app(self.manager, allowed_hosts={"testserver"}, users=self.users)

    def client(self, username=None):
        c = TestClient(self.app, client=("testclient", 50000))
        if username:
            r = c.post("/api/auth/login", json={"username": username, "password": PW}, headers=H)
            assert r.status_code == 200, r.text
        return c


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    yield world
    world.storage.close()


def test_downloads_list_hides_paths(w):
    r = w.client("alice").get("/api/downloads")
    assert r.status_code == 200
    items = r.json()["items"]
    assert {i["key"] for i in items} == {"helper", "wechat"}
    for i in items:
        assert set(i) == {"key", "title", "version", "size"}
    assert "sha256" not in r.text and ".exe" not in r.text and str(w.folder) not in r.text


def test_downloads_list_empty_when_no_manifest(tmp_path):
    world = World(tmp_path)
    try:
        (world.folder / "manifest.json").unlink()
        r = world.client("alice").get("/api/downloads")
        assert r.status_code == 200 and r.json() == {"items": []}
        assert world.client("alice").get("/downloads/helper").status_code == 404
    finally:
        world.storage.close()


def test_download_needs_login(w):
    anon = w.client()
    r = anon.get("/downloads/helper", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert anon.get("/api/downloads").status_code == 401


def test_download_works_as_plain_link(w):
    c = w.client("alice")
    r = c.get("/downloads/helper")                  # 不带 X-Requested-With，就是普通链接
    assert r.status_code == 200
    assert r.content == HELPER_BYTES
    assert r.headers["content-length"] == str(len(HELPER_BYTES))      # 浏览器靠它显示总大小和进度
    disp = r.headers["content-disposition"]
    assert disp.startswith("attachment") and "filename*=UTF-8''" in disp
    assert disp.endswith("filename*=UTF-8''sph-helper-h5.exe")
    assert c.get("/downloads/wechat").content == WECHAT_BYTES


def test_download_supports_range(w):
    c = w.client("alice")
    r = c.get("/downloads/helper", headers={"Range": "bytes=0-9"})
    assert r.status_code == 206
    assert r.content == HELPER_BYTES[:10] and len(r.content) == 10
    assert r.headers["content-range"] == f"bytes 0-9/{len(HELPER_BYTES)}"
    assert r.headers["content-length"] == "10"


def test_download_refuses_unknown_keys_and_traversal(w):
    c = w.client("alice")
    for path in ("/downloads/other", "/downloads/..%2Fsecrets", "/downloads/..%5Csecrets", "/downloads/manifest.json",
                 "/downloads/secrets.txt", "/downloads/%2e%2e/secrets.txt", "/downloads/"):
        r = c.get(path)
        assert r.status_code == 404, (path, r.status_code)
        assert b"top secret" not in r.content


def test_download_is_logged(w):
    c = w.client("alice")
    c.get("/downloads/helper")
    msgs = [e["message"] for e in w.storage.events(50)]
    assert f"下载 helper（用户 {w.alice}）" in msgs
    c.get("/downloads/other")
    assert not any("下载 other" in m for m in [e["message"] for e in w.storage.events(50)])


# ---- 微信改从腾讯官方地址下载（选 A）。HEAD 全部打桩，不连外网 ----

TENCENT = "https://dldir1v6.qq.com/weixin/Universal/Windows/WeChatWin_4.1.13.exe"
LM = "Wed, 09 Sep 2026 02:21:00 GMT"
MIRROR = {"wechat_url": TENCENT, "wechat_last_modified": LM}


@pytest.fixture
def head(monkeypatch):
    """替换模块里的 head_request：默认返回和服务器副本一致的结果，记下每次调用。"""
    def fake(url, timeout):
        fake.calls.append(url)
        return fake.result
    fake.calls = []
    fake.result = (200, {"content-length": str(len(WECHAT_BYTES)), "last-modified": LM})
    monkeypatch.setattr(download_mirror, "head_request", fake)
    return fake


@pytest.fixture
def wm(tmp_path, head):
    world = World(tmp_path, mirror=MIRROR)
    yield world
    world.storage.close()


def test_wechat_redirects_to_tencent_when_it_matches(wm, head):
    r = wm.client("alice").get("/downloads/wechat", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == TENCENT
    assert r.headers["cache-control"] == "no-store"            # 浏览器不能记住这次跳转：腾讯下架后要能退回副本
    assert head.calls == [TENCENT]
    msgs = [e["message"] for e in wm.storage.events(50)]
    assert f"下载 wechat（用户 {wm.alice}，跳转腾讯官方地址）" in msgs


def test_wechat_falls_back_to_server_copy_when_tencent_differs(wm, head):
    head.result = (404, {})
    r = wm.client("alice").get("/downloads/wechat", follow_redirects=False)
    assert r.status_code == 200
    assert r.content == WECHAT_BYTES
    assert r.headers["content-length"] == str(len(WECHAT_BYTES))
    msgs = [e["message"] for e in wm.storage.events(50)]
    assert f"下载 wechat（用户 {wm.alice}，未跳转腾讯：状态码 404，发服务器副本）" in msgs


def test_wechat_redirect_needs_login_and_sends_no_head(wm, head):
    r = wm.client().get("/downloads/wechat", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert head.calls == []
    assert "qq.com" not in r.text and "qq.com" not in str(r.headers)


def test_helper_never_redirects(wm, head):
    r = wm.client("alice").get("/downloads/helper", follow_redirects=False)
    assert r.status_code == 200 and r.content == HELPER_BYTES
    assert head.calls == []


def test_bad_mirror_setting_still_serves_server_copy(tmp_path, head):
    world = World(tmp_path, mirror={**MIRROR, "wechat_url": "https://evil.example/weixin/Universal/Windows/WeChatWin_4.1.13.exe"})
    try:
        r = world.client("alice").get("/downloads/wechat", follow_redirects=False)
        assert r.status_code == 200 and r.content == WECHAT_BYTES
        assert head.calls == []
    finally:
        world.storage.close()


def test_wechat_version_mismatch_is_explained_in_events(tmp_path, head):
    """I2：副本是 4.1.15、配置还写 4.1.13 时，事件里要写明是配置过时，不能写成腾讯的问题。"""
    world = World(tmp_path, mirror={**MIRROR,
                                    "wechat_url": "https://dldir1v6.qq.com/weixin/Universal/Windows/WeChatWin_4.1.12.exe"})
    try:
        r = world.client("alice").get("/downloads/wechat", follow_redirects=False)
        assert r.status_code == 200 and r.content == WECHAT_BYTES
        assert head.calls == []
        msgs = [e["message"] for e in world.storage.events(50)]
        assert any(m.startswith(f"下载 wechat（用户 {world.alice}，未跳转腾讯：服务器副本版本 4.1.13") for m in msgs), msgs
    finally:
        world.storage.close()
