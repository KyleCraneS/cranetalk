"""传输提速：压缩、静态文件长缓存、鉴权缓存、评论列表的 limit。"""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from sph_reply.config import load_config
from sph_reply.demo import DemoClient
from sph_reply.engine import Engine
from sph_reply.store import Store
from sph_reply.users import token_hash
from sph_reply.web import create_app
from tests.test_web_accounts import H, NOON, PW, World

GZ = {"Accept-Encoding": "gzip"}
RAW = {"Accept-Encoding": "identity"}
FOREVER = "private, max-age=31536000, immutable"


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


@pytest.fixture
def single():
    """旧的单账号模式（一个引擎）。"""
    cfg = load_config()
    cfg["reply"].update(mode="review", fallback_templates=["谢谢"])
    store = Store()
    engine = Engine(store, cfg, client=DemoClient(NOON), completer=None, clock=lambda: NOON, spawn=lambda fn: fn())
    engine.tick()
    return TestClient(create_app(engine, allowed_hosts={"testserver"}))


def cookie_token(client):
    return next(iter(client.cookies.values()))


# ---- 压缩 ----

def test_json_and_static_are_gzipped(w):
    c = w.client("alice")
    for path in ("/api/state", "/static/app.js", "/static/app.css", "/"):
        r = c.get(path, headers=GZ)
        assert r.status_code == 200
        assert r.headers.get("content-encoding") == "gzip", path
        raw = c.get(path, headers=RAW)
        assert "content-encoding" not in raw.headers
        assert r.content == raw.content                       # 客户端自动解压后和没压的一样
        assert r.num_bytes_downloaded < raw.num_bytes_downloaded
    js = c.get("/static/app.js", headers=GZ)
    assert js.num_bytes_downloaded < len(js.content) / 2


def test_csv_export_and_single_mode_are_gzipped(w, single):
    r = w.client("alice").get("/api/export.csv", headers=GZ)
    assert r.status_code == 200 and r.headers.get("content-encoding") == "gzip"
    assert single.get("/static/core.js", headers=GZ).headers.get("content-encoding") == "gzip"
    assert single.get("/api/state", headers=GZ).headers.get("content-encoding") == "gzip"


@pytest.mark.parametrize("header,gzipped", [
    ("gzip;q=0", False), ("gzip; q=0.0", False), ("*;q=0", False), ("identity", False), ("deflate", False),
    ("deflate, gzip;q=0.5", True), ("gzip", True), ("*", True), ("gzip;q=0, *;q=1", False), ("br, gzip;q=0.8", True),
])
def test_accept_encoding_q_values(w, header, gzipped):
    r = w.client("alice").get("/static/app.js", headers={"Accept-Encoding": header})
    assert r.status_code == 200
    assert (r.headers.get("content-encoding") == "gzip") is gzipped, header


def test_small_response_not_gzipped(w):
    r = w.client().get("/health", headers=GZ)
    assert r.status_code == 200 and "content-encoding" not in r.headers


def test_png_not_gzipped(w):
    c = w.client("alice")
    started = c.post("/api/accounts/login", json={"platform": "channels"}, headers=H)
    assert started.status_code == 200, started.text
    lid = started.json()["login_id"]
    r = c.get(f"/api/accounts/login/{lid}/qr.png", headers=GZ)
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert "content-encoding" not in r.headers
    assert "vary" not in r.headers                         # 没经过缓冲重组：不是文字类，header 也不动
    assert r.content[1:4] == b"PNG" and r.num_bytes_downloaded == len(r.content)


def test_errors_and_304_pass_through_untouched(w):
    c = w.client("alice")
    miss = c.get("/static/nope.js", headers=GZ)
    assert miss.status_code == 404 and "vary" not in miss.headers
    etag = c.get("/static/app.js", headers=RAW).headers["etag"]
    assert "vary" not in c.get("/static/app.js", headers={**GZ, "If-None-Match": etag}).headers


def test_text_responses_vary_on_accept_encoding(w):
    c = w.client("alice")
    assert "accept-encoding" in c.get("/static/app.js", headers=GZ).headers["vary"].lower()
    assert "accept-encoding" in c.get("/health", headers=GZ).headers["vary"].lower()   # 小的也要标
    assert "content-encoding" not in c.get("/health", headers=GZ).headers


# ---- 静态文件缓存 ----

def test_static_versioned_url_is_immutable(w):
    c = w.client("alice")
    html = c.get("/", headers=RAW).text
    urls = re.findall(r'"(/static/[\w.-]+\?v=[0-9a-f]{10})"', html)
    assert len(urls) == 6               # app.css 和 5 个脚本（加了表情表 emoji.js）
    for url in urls:
        r = c.get(url, headers=RAW)
        assert r.status_code == 200
        assert r.headers["cache-control"] == FOREVER, url


def test_static_without_version_uses_etag_and_304(w):
    c = w.client("alice")
    r = c.get("/static/app.js", headers=RAW)
    assert r.headers["cache-control"] == "no-cache"
    etag = r.headers["etag"]
    assert re.fullmatch(r'W/"[0-9a-f]{10}"', etag)
    again = c.get("/static/app.js", headers={**RAW, "If-None-Match": etag})
    assert again.status_code == 304 and again.content == b"" and again.headers["etag"] == etag
    strong = c.get("/static/app.js", headers={**RAW, "If-None-Match": etag.removeprefix("W/")})    # 弱比较：有没有 W/ 都算同一份
    assert strong.status_code == 304
    other = c.get("/static/app.js", headers={**RAW, "If-None-Match": '"0000000000"'})
    assert other.status_code == 200 and other.content
    # 版本号不对（旧页面还拿着旧网址）：不能当成永久缓存
    stale = c.get("/static/app.js?v=0000000000", headers=RAW)
    assert stale.headers["cache-control"] == "no-cache" and stale.status_code == 200


def test_index_references_versioned_static(w, single):
    for c in (w.client("alice"), single):
        page = c.get("/", headers=RAW)
        assert page.headers["cache-control"] == "no-store"
        for name in ("app.css", "core.js", "emoji.js", "views.js", "pages.js", "app.js"):
            assert re.search(rf'/static/{re.escape(name)}\?v=[0-9a-f]{{10}}"', page.text), name
        assert not re.search(r'/static/[\w.-]+"', page.text)
        assert len(re.findall(r"<script [^>]*\bdefer\b", page.text)) == 5


def test_login_page_and_script_are_versioned(w):
    c = w.client()
    page = c.get("/login", headers=RAW)
    m = re.search(r'src="(/static/login\.js\?v=[0-9a-f]{10})"', page.text)
    assert m and page.headers["cache-control"] == "no-store"
    script = c.get(m.group(1), headers=RAW)       # 没登录也能拿
    assert script.status_code == 200 and script.headers["cache-control"] == FOREVER
    plain = c.get("/static/login.js", headers=RAW)
    assert plain.headers["cache-control"] == "no-cache" and plain.headers["etag"] == script.headers["etag"]
    assert c.get("/static/login.js", headers={**RAW, "If-None-Match": plain.headers["etag"]}).status_code == 304


def test_other_static_still_requires_login(w):
    assert w.client().get("/static/app.js").status_code == 401


# ---- 鉴权缓存 ----

class Counter:
    """数一数查了几次会话表、使用者表。"""

    def __init__(self, storage):
        self.n = 0
        for name in ("get_session", "get_user"):
            setattr(storage, name, self.wrap(getattr(storage, name)))

    def wrap(self, real):
        def inner(*a, **k):
            self.n += 1
            return real(*a, **k)
        return inner


def test_auth_cache_skips_db_within_ttl(w):
    c = w.client("alice")
    assert c.get("/api/state").status_code == 200
    hits = Counter(w.storage)
    for _ in range(5):
        assert c.get("/api/state").status_code == 200
    assert hits.n == 0
    w.clock.now += 6                                 # 超过 5 秒：重新查一次
    assert c.get("/api/state").status_code == 200
    assert hits.n == 2
    assert c.get("/api/state").status_code == 200 and hits.n == 2


def test_auth_cache_never_outlives_the_session(w):
    c = w.client("alice")
    assert c.get("/api/state").status_code == 200
    w.clock.now += w.users.ttl + 1                   # 会话到期：就算缓存没满 5 秒也要拒绝
    assert c.get("/api/state").status_code == 401
    # 缓存到期时间取「5 秒」和「会话到期时间」较早的那个
    w.users.ttl = 3                                   # 会话只剩 3 秒（比缓存的 5 秒短）
    c2 = w.client("bob")
    assert c2.get("/api/state").status_code == 200
    w.clock.now += 4
    assert c2.get("/api/state").status_code == 401


def test_auth_cache_key_is_not_the_raw_token(w):
    c = w.client("alice")
    c.get("/api/state")
    assert cookie_token(c) not in w.users._auth_cache
    assert token_hash(cookie_token(c)) in w.users._auth_cache


def test_auth_cache_is_bounded(w):
    w.users.auth_cache_max = 3
    for i in range(6):
        w.users._remember(f"{i:064d}", {"id": 1}, w.clock.now + 100)
    assert list(w.users._auth_cache) == [f"{i:064d}" for i in (3, 4, 5)]


def test_logout_invalidates_auth_cache(w):
    c = w.client("alice")
    assert c.get("/api/state").status_code == 200
    token = cookie_token(c)
    assert c.post("/api/auth/logout", headers=H).status_code == 200
    assert token_hash(token) not in w.users._auth_cache
    c.cookies.set("sph_session", token)               # 拿着旧 token 再来
    assert w.users.user_for(token) is None


def test_disabled_user_rejected_after_cache_cleared(w):
    alice, boss = w.client("alice"), w.client("boss")
    assert alice.get("/api/state").status_code == 200
    r = boss.put(f"/api/admin/users/{w.alice}", json={"status": "disabled"}, headers=H)
    assert r.status_code == 200, r.text
    assert alice.get("/api/state").status_code == 401


def test_role_change_takes_effect_at_once(w):
    alice, boss = w.client("alice"), w.client("boss")
    assert alice.get("/api/admin/users").status_code == 403
    assert boss.put(f"/api/admin/users/{w.alice}", json={"role": "admin"}, headers=H).status_code == 200
    assert alice.get("/api/admin/users").status_code == 200
    assert boss.put(f"/api/admin/users/{w.alice}", json={"role": "member"}, headers=H).status_code == 200
    assert alice.get("/api/admin/users").status_code == 403


def test_reset_password_kicks_cached_session(w):
    alice, boss = w.client("alice"), w.client("boss")
    assert alice.get("/api/state").status_code == 200
    r = boss.post(f"/api/admin/users/{w.alice}/reset-password", headers=H)
    assert r.status_code == 200, r.text
    assert alice.get("/api/state").status_code == 401


def test_change_password_keeps_own_session_drops_others(w):
    a1, a2 = w.client("alice"), w.client("alice")
    assert a1.get("/api/state").status_code == 200 and a2.get("/api/state").status_code == 200
    r = a1.post("/api/auth/password", json={"old": PW, "new": "another-pass-77"}, headers=H)
    assert r.status_code == 200, r.text
    assert a1.get("/api/state").status_code == 200
    assert a2.get("/api/state").status_code == 401


def test_service_level_invalidation(w):
    """直接调 UserService 的各个入口（不经过网页），缓存也要清。"""
    token, _ = w.users.login("bob", PW)
    assert w.users.user_for(token)["role"] == "member"
    w.users.set_role(w.bob, "admin", w.boss)
    assert w.users.user_for(token)["role"] == "admin"
    w.users.set_status(w.bob, "disabled", w.boss)
    assert w.users.user_for(token) is None
    token2, _ = w.users.login("alice", PW)
    assert w.users.user_for(token2) is not None
    w.users.logout(token2)
    assert w.users.user_for(token2) is None


# ---- 评论列表的 limit ----

def test_comments_limit_param(w, single):
    for c in (w.client("alice"), single):
        path = "/api/comments?tab=all"
        full = c.get(path).json()
        assert len(full["items"]) >= 3
        two = c.get(path + "&limit=2").json()
        assert len(two["items"]) == 2 and two["total"] == full["total"]
        assert [x["id"] for x in two["items"]] == [x["id"] for x in full["items"][:2]]
        assert len(c.get(path + "&limit=0").json()["items"]) == 1                  # 夹到 1
        assert len(c.get(path + "&limit=-5").json()["items"]) == 1
        assert len(c.get(path + "&limit=99999").json()["items"]) == len(full["items"])   # 夹到 300
        assert c.get(path + "&limit=abc").status_code == 400
