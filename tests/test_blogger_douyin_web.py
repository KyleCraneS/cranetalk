"""抖音博主的网页接口：服务器执行者、添加抖音博主。假时钟、不连网。"""
import pytest

from sph_reply.blogger_service import parse_douyin_blogger
from sph_reply.service import ActionError
from test_web_bloggers import H, World  # noqa: F401  （fixture 用的世界）

SEC = "MS4wLjABAAAAGuPbYv1tdOpLzfZfD1BIKsj_UvfpiLknCbbCzJsBKrs"


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    yield world
    world.manager.stop()
    world.storage.close()


def make_account(world, owner, platform="douyin", uid="u1"):
    aid, _new = world.storage.upsert_account(platform, uid, "我的号", "", 1, owner_id=owner)
    return aid


def test_parse_douyin_blogger_accepts_profile_url_with_query():
    assert parse_douyin_blogger(f"https://www.douyin.com/user/{SEC}?from_tab_name=main") == SEC
    assert parse_douyin_blogger(f"douyin.com/user/{SEC}".join(["https://", ""])) == SEC


@pytest.mark.parametrize("bad", ["", "https://www.douyin.com/video/7500001", "https://v.douyin.com/abc/",
                                 f"https://example.com/user/{SEC}", f"https://www.douyin.com/user/{SEC}/extra",
                                 "https://www.douyin.com/user/短", "javascript:alert(1)"])
def test_parse_douyin_blogger_rejects_other_hosts_and_video_urls(bad):
    with pytest.raises(ActionError):
        parse_douyin_blogger(bad)


def test_server_helper_for_own_douyin_account(w):
    web = w.client("alice")
    aid = make_account(w, w.alice)
    r = web.post("/api/helpers/server", json={"account_id": aid, "name": "我的抖音"}, headers=H)
    assert r.status_code == 200, r.text
    h = w.store.get_helper(r.json()["helper_id"])
    assert (h["exec_kind"], h["account_id"], h["owner_id"], h["auto_enabled"]) == ("server_douyin", aid, w.alice, 0)
    assert web.post("/api/helpers/server", json={"account_id": aid}, headers=H).status_code == 400   # 不能重复建


def test_non_douyin_account_cannot_become_server_helper(w):
    aid = make_account(w, w.alice, platform="kuaishou")
    assert w.client("alice").post("/api/helpers/server", json={"account_id": aid}, headers=H).status_code == 404


def test_other_users_account_is_404(w):
    aid = make_account(w, w.bob)
    assert w.client("alice").post("/api/helpers/server", json={"account_id": aid}, headers=H).status_code == 404


def test_add_douyin_blogger_requires_server_helper(w):
    web = w.client("alice")
    hid, _auth = w.pair(web)                                   # 电脑小助手
    r = web.post("/api/bloggers", json={"helper_id": hid, "platform": "douyin",
                                        "url": f"https://www.douyin.com/user/{SEC}"}, headers=H)
    assert r.status_code == 400


def test_add_douyin_blogger_on_server_helper(w):
    web = w.client("alice")
    aid = make_account(w, w.alice)
    hid = web.post("/api/helpers/server", json={"account_id": aid}, headers=H).json()["helper_id"]
    r = web.post("/api/bloggers", json={"helper_id": hid, "platform": "douyin",
                                        "url": f"https://www.douyin.com/user/{SEC}?from_tab_name=main"}, headers=H)
    assert r.status_code == 200, r.text
    b = w.store.get_blogger(r.json()["id"])
    assert (b["platform"], b["finder_username"], b["reply_share"]) == ("douyin", SEC, 0)      # 插入时就是 0，不是先插后改
    again = web.post("/api/bloggers", json={"helper_id": hid, "platform": "douyin", "url": f"https://www.douyin.com/user/{SEC}"},
                     headers=H)
    assert again.status_code == 400                           # 重复添加


def test_wechat_blogger_on_server_helper_is_refused(w):
    web = w.client("alice")
    aid = make_account(w, w.alice)
    hid = web.post("/api/helpers/server", json={"account_id": aid}, headers=H).json()["helper_id"]
    r = web.post("/api/bloggers", json={"helper_id": hid, "finder_username": "v2_x@finder"}, headers=H)
    assert r.status_code == 400


def test_comments_per_video_only_1(w):
    web = w.client("alice")
    aid = make_account(w, w.alice)
    hid = web.post("/api/helpers/server", json={"account_id": aid}, headers=H).json()["helper_id"]
    bid = web.post("/api/bloggers", json={"helper_id": hid, "platform": "douyin",
                                          "url": f"https://www.douyin.com/user/{SEC}"}, headers=H).json()["id"]
    assert web.patch(f"/api/bloggers/{bid}", json={"comments_per_video": 1}, headers=H).status_code == 200
    r = web.patch(f"/api/bloggers/{bid}", json={"comments_per_video": 2}, headers=H)
    assert r.status_code == 400 and "第一期" in r.json()["error"]
    assert w.store.get_blogger(bid)["comments_per_video"] == 1


def test_helper_view_shows_kind(w):
    web = w.client("alice")
    aid = make_account(w, w.alice)
    hid = web.post("/api/helpers/server", json={"account_id": aid}, headers=H).json()["helper_id"]
    data = web.get("/api/bloggers/overview").json()
    mine = next(h for h in data["helpers"] if h["id"] == hid)
    assert mine["kind"] == "server_douyin" and mine["account_id"] == aid
    assert [s["key"] for s in mine["readiness"]["steps"]][:2] == ["online", "login"]


def test_wechat_add_blogger_unchanged(w):
    web = w.client("alice")
    hid, _auth = w.pair(web)
    r = web.post("/api/bloggers", json={"helper_id": hid, "finder_username": "v2_x@finder"}, headers=H)
    assert r.status_code == 200 and w.store.get_blogger(r.json()["id"])["platform"] == "wechat"


def test_page_has_douyin_buttons_and_wechat_modal_skips_server_helpers():
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "sph_reply" / "webui" / "pages.js").read_text(encoding="utf-8")
    assert "添加抖音号" in src and "添加抖音博主" in src
    assert "x.status === 'active' && x.kind === 'wechat_pc'" in src       # 视频号的「添加博主」不列服务器执行者
    assert "platform: 'douyin'" in src and "'/helpers/server'" in src


def test_resume_server_helper_resets_login_and_captcha_flags(w):
    web = w.client("alice")
    aid = make_account(w, w.alice)
    hid = web.post("/api/helpers/server", json={"account_id": aid}, headers=H).json()["helper_id"]
    w.store.update_helper(hid, cert_trusted=0, comment_ready=0, paused_until=w.clock.now + 86400, pause_reason="验证码")
    assert web.post(f"/api/helpers/{hid}/resume", headers=H).status_code == 200
    h = w.store.get_helper(hid)
    assert (h["cert_trusted"], h["comment_ready"], int(h["paused_until"])) == (-1, -1, 0)


def test_new_server_helper_has_douyin_limits(w):
    web = w.client("alice")
    aid = make_account(w, w.alice)
    hid = web.post("/api/helpers/server", json={"account_id": aid}, headers=H).json()["helper_id"]
    h = w.store.get_helper(hid)
    assert (h["per_day"], h["per_hour"], h["gap_min_sec"], h["gap_max_sec"]) == (10, 3, 300, 900)


def test_server_helpers_do_not_use_up_the_three_computers(w):
    web = w.client("alice")
    for i in range(4):
        aid = make_account(w, w.alice, uid=f"u{i}")
        assert web.post("/api/helpers/server", json={"account_id": aid}, headers=H).status_code == 200
    for i in range(3):
        w.pair(web, name=f"电脑{i}", ip=f"10.0.0.{i + 1}")        # 三台电脑照样加得进去
    assert web.post("/api/helpers", json={"name": "第四台"}, headers=H).status_code == 400


def douyin_blogger(w, web):
    aid = make_account(w, w.alice)
    hid = web.post("/api/helpers/server", json={"account_id": aid}, headers=H).json()["helper_id"]
    bid = web.post("/api/bloggers", json={"helper_id": hid, "platform": "douyin",
                                          "url": f"https://www.douyin.com/user/{SEC}"}, headers=H).json()["id"]
    return hid, bid


def test_move_douyin_blogger_to_a_pc_is_refused(w):
    web = w.client("alice")
    _hid, bid = douyin_blogger(w, web)
    pc, _auth = w.pair(web)
    r = web.patch(f"/api/bloggers/{bid}", json={"helper_id": pc}, headers=H)
    assert r.status_code == 400 and "对不上" in r.json()["error"]
    assert w.store.get_blogger(bid)["helper_id"] != pc


def test_move_wechat_blogger_to_a_server_helper_is_refused(w):
    web = w.client("alice")
    hid, _bid = douyin_blogger(w, web)
    pc, _auth = w.pair(web)
    wb = web.post("/api/bloggers", json={"helper_id": pc, "finder_username": "v2_x@finder"}, headers=H).json()["id"]
    r = web.patch(f"/api/bloggers/{wb}", json={"helper_id": hid}, headers=H)
    assert r.status_code == 400 and "对不上" in r.json()["error"]
    assert w.store.get_blogger(wb)["helper_id"] == pc


def test_move_between_two_pcs_and_between_two_server_helpers_still_works(w):
    web = w.client("alice")
    pc1, _a = w.pair(web, name="甲", ip="10.0.0.1")
    pc2, _b = w.pair(web, name="乙", ip="10.0.0.2")
    wb = web.post("/api/bloggers", json={"helper_id": pc1, "finder_username": "v2_x@finder"}, headers=H).json()["id"]
    assert web.patch(f"/api/bloggers/{wb}", json={"helper_id": pc2}, headers=H).status_code == 200
    h1, bid = douyin_blogger(w, web)
    aid2 = make_account(w, w.alice, uid="u2")
    h2 = web.post("/api/helpers/server", json={"account_id": aid2}, headers=H).json()["helper_id"]
    assert web.patch(f"/api/bloggers/{bid}", json={"helper_id": h2}, headers=H).status_code == 200
    assert w.store.get_blogger(bid)["helper_id"] == h2


def test_douyin_blogger_reply_share_only_accepts_zero(w):
    web = w.client("alice")
    _hid, bid = douyin_blogger(w, web)
    for bad in (50, 100, 1):
        r = web.patch(f"/api/bloggers/{bid}", json={"reply_share": bad}, headers=H)
        assert r.status_code == 400 and "第一期" in r.json()["error"], bad
    assert web.patch(f"/api/bloggers/{bid}", json={"reply_share": 0}, headers=H).status_code == 200
    assert w.store.get_blogger(bid)["reply_share"] == 0


def test_wechat_blogger_reply_share_unchanged(w):
    web = w.client("alice")
    pc, _a = w.pair(web)
    wb = web.post("/api/bloggers", json={"helper_id": pc, "finder_username": "v2_x@finder"}, headers=H).json()["id"]
    assert web.patch(f"/api/bloggers/{wb}", json={"reply_share": 100}, headers=H).status_code == 200


def test_overview_and_comments_filter_by_platform(w):
    """评论博主页的平台分页：platform 参数只给这个平台的博主的评论和计数；博主列表带 platform；不认识的平台 400。"""
    web = w.client("alice")
    pc, _auth = w.pair(web)
    wb = web.post("/api/bloggers", json={"helper_id": pc, "finder_username": "v2_wx@finder"}, headers=H).json()["id"]
    aid = make_account(w, w.alice)
    srv = web.post("/api/helpers/server", json={"account_id": aid}, headers=H).json()["helper_id"]
    db = web.post("/api/bloggers", json={"helper_id": srv, "platform": "douyin",
                                       "url": f"https://www.douyin.com/user/{SEC}"}, headers=H).json()["id"]
    w.store.add_comment(w.alice, wb, w.store.add_video(wb, "o1", 1, "n1", "", 1), pc, "视频号的", "drafted", 1)
    w.store.add_comment(w.alice, db, w.store.add_video(db, "o2", 1, "n2", "", 1), srv, "抖音的", "drafted", 1)
    w.store.add_comment(w.alice, db, w.store.add_video(db, "o3", 1, "n3", "", 1), srv, "抖音的2", "drafted", 1)

    def texts(q):
        return sorted(c["content"] for c in web.get("/api/blog-comments?status=drafted" + q).json()["comments"])
    assert texts("") == ["抖音的", "抖音的2", "视频号的"]                       # 不给 platform：照旧全部
    assert texts("&platform=wechat") == ["视频号的"]
    assert texts("&platform=douyin") == ["抖音的", "抖音的2"]
    assert texts("&platform=bilibili") == []
    counts = lambda q: web.get("/api/bloggers/overview" + q).json()["counts"]["drafted"]
    assert (counts(""), counts("?platform=wechat"), counts("?platform=douyin")) == (3, 1, 2)
    pfs = {b["id"]: b["platform"] for b in web.get("/api/bloggers/overview?platform=douyin").json()["bloggers"]}
    assert pfs == {wb: "wechat", db: "douyin"}                                  # 博主照旧全给，页面自己分
    assert web.get("/api/bloggers/overview?platform=taobao").status_code == 400
    assert web.get("/api/blog-comments?platform=x").status_code == 400


def test_page_has_platform_tabs():
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "sph_reply" / "webui" / "pages.js").read_text(encoding="utf-8")
    assert "[['wechat', '视频号'], ['douyin', '抖音'], ['bilibili', '哔哩哔哩'], ['kuaishou', '快手'], ['xiaohongshu', '小红书'], ['heybox', '小黑盒']]" in src
    assert "'/bloggers/overview?platform=' + this.pf" in src and "'&limit=100&platform=' + pf" in src


def test_retry_all_only_touches_the_chosen_platform(w):
    web = w.client("alice")
    pc, _auth = w.pair(web)
    wb = web.post("/api/bloggers", json={"helper_id": pc, "finder_username": "v2_wx@finder"}, headers=H).json()["id"]
    aid = make_account(w, w.alice)
    srv = web.post("/api/helpers/server", json={"account_id": aid}, headers=H).json()["helper_id"]
    db = web.post("/api/bloggers", json={"helper_id": srv, "platform": "douyin",
                                       "url": f"https://www.douyin.com/user/{SEC}"}, headers=H).json()["id"]
    c1 = w.store.add_comment(w.alice, wb, w.store.add_video(wb, "o1", 1, "n1", "", 1), pc, "视频号的", "failed", 1, "发送失败")
    c2 = w.store.add_comment(w.alice, db, w.store.add_video(db, "o2", 1, "n2", "", 1), srv, "抖音的", "failed", 1, "发送失败")
    assert web.post("/api/blog-comments/retry-all", json={"dry_run": True, "platform": "douyin"}, headers=H).json()["count"] == 1
    assert web.post("/api/blog-comments/retry-all", json={"platform": "douyin"}, headers=H).json()["count"] == 1
    assert (w.store.get_comment(c1)["status"], w.store.get_comment(c2)["status"]) == ("failed", "approved")
    assert web.post("/api/blog-comments/retry-all", json={"platform": "x"}, headers=H).status_code == 400


def test_add_douyin_helper_reads_account_inside_each_accounts_item():
    """/api/accounts 每笔是 {account: {...}, engine, ...}：「添加抖音号」要从 item.account 里取平台（取错了，列不出抖音号）。"""
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "sph_reply" / "webui" / "pages.js").read_text(encoding="utf-8")
    assert ".items.map(x => x.account).filter(a => a && a.platform === 'douyin'" in src


def test_comment_queue_shows_a_pending_name_instead_of_blank(w):
    web = w.client("alice")
    _hid, bid = douyin_blogger(w, web)
    vid = w.store.add_video(bid, "7500001", 1_800_000_000, description="视频")
    w.store.add_comment(w.alice, bid, vid, int(w.store.get_blogger(bid)["helper_id"]), "写得好", "drafted", 1_800_000_000)
    names = {c["blogger_nickname"] for c in web.get("/api/blog-comments").json()["comments"]}
    assert names == {"正在读取博主名字…"}
    w.store.update_blogger(bid, nickname="某博主")
    names = {c["blogger_nickname"] for c in web.get("/api/blog-comments").json()["comments"]}
    assert names == {"某博主"}


def test_page_shows_a_pending_name_for_douyin_bloggers():
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "sph_reply" / "webui" / "pages.js").read_text(encoding="utf-8")
    assert "b.nickname || (['douyin', 'kuaishou', 'xiaohongshu', 'heybox'].includes(b.platform) ? '正在读取博主名字…' : b.finder_username)" in src
    assert src.count("nick = blNick(b)") == 4 and "b.nickname || b.finder_username" not in src
