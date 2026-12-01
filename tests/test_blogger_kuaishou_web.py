"""快手博主：主页网址解析、快手服务器执行者、添加快手博主、执行者接线、评论博主页「快手」分页。假时钟、不连网。"""
from pathlib import Path

import pytest

from sph_reply.blogger_service import BAD_KUAISHOU_URL, SERVER_PLATFORMS, parse_kuaishou_blogger
from sph_reply.service import ActionError
from test_web_bloggers import H, World  # noqa: F401  （fixture 用的世界）

ROOT = Path(__file__).resolve().parent.parent
PAGES = (ROOT / "sph_reply" / "webui" / "pages.js").read_text(encoding="utf-8")
PROFILE = "https://www.kuaishou.com/profile/3xabcdef123"


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    yield world
    world.manager.stop()
    world.storage.close()


def make_account(world, owner, platform="kuaishou", uid="k1"):
    aid, _new = world.storage.upsert_account(platform, uid, "我的号", "", 1, owner_id=owner)
    return aid


def new_helper(w, web, platform="kuaishou", uid="k1"):
    aid = make_account(w, w.alice, platform, uid)
    kind = {"kuaishou": "server_kuaishou", "bilibili": "server_bilibili"}.get(platform, "server_douyin")
    r = web.post("/api/helpers/server", json={"kind": kind, "account_id": aid}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()["helper_id"], aid


def test_parse_kuaishou_blogger_accepts_profile_urls():
    assert parse_kuaishou_blogger(PROFILE) == "3xabcdef123"
    assert parse_kuaishou_blogger(PROFILE + "/") == "3xabcdef123"
    assert parse_kuaishou_blogger(PROFILE + "?fid=1&cc=share_copylink") == "3xabcdef123"
    assert parse_kuaishou_blogger("  http://live.kuaishou.com/profile/3xabcdef123  ") == "3xabcdef123"
    assert SERVER_PLATFORMS["server_kuaishou"] == ("kuaishou", parse_kuaishou_blogger)


@pytest.mark.parametrize("bad", ["", "https://www.kuaishou.com/short-video/3xabc", "https://v.kuaishou.com/abc123",
                                 "https://www.kuaishou.com/profile/", "https://www.kuaishou.com/profile/a/b",
                                 "https://evil.com/profile/3xabc", "https://www.kuaishou.com.evil.com/profile/3xabc",
                                 "https://www.kuaishou.com/profile/有中文", "javascript:alert(1)",
                                 "https://space.bilibili.com/123456"])
def test_parse_kuaishou_blogger_rejects_others(bad):
    with pytest.raises(ActionError) as e:
        parse_kuaishou_blogger(bad)
    assert str(e.value) == BAD_KUAISHOU_URL


def test_server_helper_for_own_kuaishou_account(w):
    web = w.client("alice")
    aid = make_account(w, w.alice)
    r = web.post("/api/helpers/server", json={"kind": "server_kuaishou", "account_id": aid}, headers=H)
    assert r.status_code == 200, r.text
    h = w.store.get_helper(r.json()["helper_id"])
    assert (h["exec_kind"], h["account_id"], h["owner_id"], h["auto_enabled"]) == ("server_kuaishou", aid, w.alice, 0)
    assert (h["gap_min_sec"], h["gap_max_sec"]) == (300, 900)
    again = web.post("/api/helpers/server", json={"kind": "server_kuaishou", "account_id": aid}, headers=H)
    assert again.status_code == 400 and "快手号" in again.text


def test_non_kuaishou_account_cannot_become_kuaishou_helper(w):
    web = w.client("alice")
    for platform in ("douyin", "bilibili"):
        aid = make_account(w, w.alice, platform=platform, uid=platform)
        r = web.post("/api/helpers/server", json={"kind": "server_kuaishou", "account_id": aid}, headers=H)
        assert r.status_code == 404 and "快手号" in r.text
    ks = make_account(w, w.alice, uid="k9")
    assert web.post("/api/helpers/server", json={"kind": "server_bilibili", "account_id": ks}, headers=H).status_code == 404


def test_add_kuaishou_blogger_requires_kuaishou_helper(w):
    web = w.client("alice")
    body = {"platform": "kuaishou", "url": PROFILE}
    bili, _ = new_helper(w, web, "bilibili", "b1")
    assert web.post("/api/bloggers", json={"helper_id": bili, **body}, headers=H).status_code == 400
    ks, _ = new_helper(w, web)
    r = web.post("/api/bloggers", json={"helper_id": ks, **body}, headers=H)
    assert r.status_code == 200, r.text
    b = w.store.get_blogger(r.json()["id"])
    assert (b["platform"], b["finder_username"], b["reply_share"]) == ("kuaishou", "3xabcdef123", 0)
    assert web.post("/api/bloggers", json={"helper_id": ks, **body}, headers=H).status_code == 400          # 重复
    bad = web.post("/api/bloggers", json={"helper_id": ks, "platform": "kuaishou",
                                          "url": "https://www.kuaishou.com/short-video/3xabc"}, headers=H)
    assert bad.status_code == 400
    assert web.patch(f"/api/bloggers/{b['id']}", json={"reply_share": 100}, headers=H).status_code == 400  # 只发一级评论


def test_executor_is_wired_for_kuaishou(w):
    exe = w.app.state.blogger_executor
    assert set(exe.clients) == {"server_douyin", "server_bilibili", "server_kuaishou", "server_xiaohongshu", "server_heybox"}
    assert exe.clients["server_kuaishou"].platform == "kuaishou"
    client = exe.clients["server_kuaishou"].factory({"id": 5})
    assert type(client).__name__ == "KuaishouBloggerClient" and type(client.inner).__name__ == "KuaishouClient"


def test_platform_tab_filter_accepts_kuaishou(w):
    web = w.client("alice")
    new_helper(w, web)
    assert web.get("/api/bloggers/overview?platform=kuaishou", headers=H).status_code == 200


# ---------------------------------------------------------------- 页面

def section(start: str, end: str) -> str:
    return PAGES[PAGES.index(start):PAGES.index(end, PAGES.index(start))]


def test_kuaishou_tab_head_and_buttons():
    assert "['kuaishou', '快手']" in PAGES[PAGES.index("const BL_PFS"):PAGES.index("const BL_PFS") + 200]
    shell = section("  renderPfShell() {", "  setPf(key) {")
    assert "kuaishou: () => cardHead(" in shell and "this.addKsHelperBtn" in shell and "this.addKsBloggerBtn" in shell
    assert "server_kuaishou: '快手'" in PAGES


def test_kuaishou_add_dialogs_post_right_kind_and_platform():
    helper = section("  async addKuaishouHelper(button) {", "  addKuaishouBlogger(button) {")
    assert "a.platform === 'kuaishou' && a.status !== 'unbound'" in helper
    assert "api('POST', '/helpers/server', {account_id: Number(sel.value), kind: 'server_kuaishou'})" in helper
    blogger = section("  addKuaishouBlogger(button) {", "  // ---- 评论队列 ----")
    assert "platform: 'kuaishou'" in blogger and "https://www.kuaishou.com/profile/" in blogger
    for text in (helper, blogger):
        assert "B站" not in text and "bilibili" not in text


def test_kuaishou_empty_states_and_pending_name():
    assert "还没有添加快手执行者" in section("  renderPcs() {", "  pcCard(x) {")
    assert "先在上面添加快手执行者" in section("  renderBloggers() {", "  popMenu(")
    assert "['douyin', 'kuaishou', 'xiaohongshu', 'heybox'].includes(b.platform) ? '正在读取博主名字…'" in PAGES


def test_pages_js_keeps_crlf_only():
    b = (ROOT / "sph_reply" / "webui" / "pages.js").read_bytes()
    assert b.count(b"\n") == b.count(b"\r\n")
