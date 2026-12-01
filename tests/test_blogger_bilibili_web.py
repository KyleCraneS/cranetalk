"""B站博主的网页接口：服务器执行者、添加B站博主、可调参数在执行者视图里。假时钟、不连网。
（前端页面文字的断言先不加：评论博主页的平台分页在主工作区重做，上线后再接。）"""
import pytest

from sph_reply.blogger_service import parse_bilibili_blogger
from sph_reply.service import ActionError
from test_web_bloggers import H, World  # noqa: F401  （fixture 用的世界）

SPACE = "https://space.bilibili.com/123456"


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    yield world
    world.manager.stop()
    world.storage.close()


def make_account(world, owner, platform="bilibili", uid="u1"):
    aid, _new = world.storage.upsert_account(platform, uid, "我的号", "", 1, owner_id=owner)
    return aid


def new_helper(w, web, platform="bilibili", uid="u1"):
    aid = make_account(w, w.alice, platform, uid)
    kind = "server_bilibili" if platform == "bilibili" else "server_douyin"
    r = web.post("/api/helpers/server", json={"kind": kind, "account_id": aid}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()["helper_id"], aid


def test_parse_bilibili_blogger_accepts_space_url_with_query_and_video_tab():
    assert parse_bilibili_blogger(SPACE) == "123456"
    assert parse_bilibili_blogger(SPACE + "/") == "123456"
    assert parse_bilibili_blogger(SPACE + "/video?tid=0&spm_id_from=333.1007") == "123456"
    assert parse_bilibili_blogger("http://space.bilibili.com/123456?spm_id_from=333.999.0.0") == "123456"
    assert parse_bilibili_blogger("  " + SPACE + "/upload/video  ") == "123456"


@pytest.mark.parametrize("bad", ["", "https://www.bilibili.com/video/BV1xx411c7mD", "https://b23.tv/abc123",
                                 "https://space.bilibili.com/123456/dynamic", "https://example.com/123456",
                                 "https://space.bilibili.com/", "https://space.bilibili.com/abc",
                                 "https://space.bilibili.com/0", "https://evil.com/space.bilibili.com/123456",
                                 "https://www.douyin.com/user/MS4wLjABAAAAGuPbYv1tdOpLzfZfD1BIKsj",
                                 "javascript:alert(1)"])
def test_parse_bilibili_blogger_rejects_video_url_short_link_and_other_hosts(bad):
    with pytest.raises(ActionError):
        parse_bilibili_blogger(bad)


def test_server_helper_for_own_bilibili_account(w):
    web = w.client("alice")
    aid = make_account(w, w.alice)
    r = web.post("/api/helpers/server", json={"kind": "server_bilibili", "account_id": aid}, headers=H)
    assert r.status_code == 200, r.text
    h = w.store.get_helper(r.json()["helper_id"])
    assert (h["exec_kind"], h["account_id"], h["owner_id"], h["auto_enabled"]) == ("server_bilibili", aid, w.alice, 0)
    assert (h["gap_min_sec"], h["gap_max_sec"]) == (300, 900)
    assert web.post("/api/helpers/server", json={"kind": "server_bilibili", "account_id": aid},
                    headers=H).status_code == 400                    # 不能重复建


def test_non_bilibili_account_cannot_become_bilibili_server_helper(w):
    web = w.client("alice")
    for platform in ("douyin", "kuaishou"):
        aid = make_account(w, w.alice, platform=platform, uid=platform)
        r = web.post("/api/helpers/server", json={"kind": "server_bilibili", "account_id": aid}, headers=H)
        assert r.status_code == 404
    bili = make_account(w, w.alice, uid="b1")                         # 反过来：B站号不能当抖音执行者
    assert web.post("/api/helpers/server", json={"kind": "server_douyin", "account_id": bili},
                    headers=H).status_code == 404


def test_other_users_account_is_404(w):
    aid = make_account(w, w.bob)
    r = w.client("alice").post("/api/helpers/server", json={"kind": "server_bilibili", "account_id": aid}, headers=H)
    assert r.status_code == 404


def test_add_bilibili_blogger_requires_bilibili_server_helper(w):
    web = w.client("alice")
    pc, _auth = w.pair(web)                                           # 电脑小助手
    body = {"platform": "bilibili", "url": SPACE}
    assert web.post("/api/bloggers", json={"helper_id": pc, **body}, headers=H).status_code == 400
    dy, _ = new_helper(w, web, "douyin", "d1")                        # 抖音服务器执行者
    assert web.post("/api/bloggers", json={"helper_id": dy, **body}, headers=H).status_code == 400
    bili, _ = new_helper(w, web)
    r = web.post("/api/bloggers", json={"helper_id": bili, **body}, headers=H)
    assert r.status_code == 200, r.text
    b = w.store.get_blogger(r.json()["id"])
    assert (b["platform"], b["finder_username"], b["reply_share"]) == ("bilibili", "123456", 0)
    # 视频号／抖音博主不能挂 B站执行者
    assert web.post("/api/bloggers", json={"helper_id": bili, "finder_username": "v2_x@finder"},
                    headers=H).status_code == 400
    assert web.post("/api/bloggers", json={"helper_id": bili, "platform": "douyin",
                                           "url": "https://www.douyin.com/user/MS4wLjABAAAAGuPbYv1tdOpLzfZfD1BIKsj"},
                    headers=H).status_code == 400
    assert web.post("/api/bloggers", json={"helper_id": bili, **body}, headers=H).status_code == 400   # 重复
    bad = web.post("/api/bloggers", json={"helper_id": bili, "platform": "bilibili",
                                          "url": "https://www.bilibili.com/video/BV1xx411c7mD"}, headers=H)
    assert bad.status_code == 400


def test_comments_per_video_still_only_1(w):
    web = w.client("alice")
    hid, _ = new_helper(w, web)
    bid = web.post("/api/bloggers", json={"helper_id": hid, "platform": "bilibili", "url": SPACE}, headers=H).json()["id"]
    assert web.patch(f"/api/bloggers/{bid}", json={"comments_per_video": 1}, headers=H).status_code == 200
    r = web.patch(f"/api/bloggers/{bid}", json={"comments_per_video": 2}, headers=H)
    assert r.status_code == 400 and "第一期" in r.json()["error"]
    assert w.store.get_blogger(bid)["comments_per_video"] == 1
    r = web.patch(f"/api/bloggers/{bid}", json={"reply_share": 50}, headers=H)       # 回复比例也只能 0
    assert r.status_code == 400


def test_bilibili_tuning_fields_in_helper_view(w):
    web = w.client("alice")
    hid, aid = new_helper(w, web)
    pc, _auth = w.pair(web)
    data = web.get("/api/bloggers/overview").json()
    mine = next(h for h in data["helpers"] if h["id"] == hid)
    assert mine["kind"] == "server_bilibili" and mine["account_id"] == aid
    assert mine["bilibili_tuning"] == {"check_public": True, "readback_times": [5, 15, 25], "page_gap_min": 3,
                                       "page_gap_max": 8, "max_scan_pages": 10}
    assert "bilibili_tuning" not in next(h for h in data["helpers"] if h["id"] == pc)
    assert web.patch(f"/api/blogger/helpers/{hid}/bilibili-tuning", json={"max_scan_pages": 4, "check_public": False},
                     headers=H).status_code == 200
    mine = next(h for h in web.get("/api/bloggers/overview").json()["helpers"] if h["id"] == hid)
    assert mine["bilibili_tuning"]["max_scan_pages"] == 4 and mine["bilibili_tuning"]["check_public"] is False


def test_readiness_steps_for_bilibili_server_helper(w):
    web = w.client("alice")
    hid, _ = new_helper(w, web)
    steps = w.service.readiness(w.store.get_helper(hid))["steps"]
    assert [s["key"] for s in steps] == ["online", "login", "browser", "captcha", "bloggers"]
    assert not any(s["key"] in ("cert", "wechat", "version", "page", "identity", "comment") for s in steps)
    assert all("抖音" not in s["label"] + s["hint"] for s in steps)
    w.store.update_helper(hid, cert_trusted=0)
    login = next(s for s in w.service.readiness(w.store.get_helper(hid))["steps"] if s["key"] == "login")
    assert not login["ok"] and "扫码" in login["hint"]


def test_wechat_and_douyin_flows_unchanged(w):
    web = w.client("alice")
    pc, _auth = w.pair(web)
    r = web.post("/api/bloggers", json={"helper_id": pc, "finder_username": "v2_x@finder"}, headers=H)
    assert r.status_code == 200 and w.store.get_blogger(r.json()["id"])["platform"] == "wechat"
    dy, aid = new_helper(w, web, "douyin", "d1")
    assert w.store.get_helper(dy)["exec_kind"] == "server_douyin"
    sec = "MS4wLjABAAAAGuPbYv1tdOpLzfZfD1BIKsj_UvfpiLknCbbCzJsBKrs"
    r = web.post("/api/bloggers", json={"helper_id": dy, "platform": "douyin",
                                        "url": f"https://www.douyin.com/user/{sec}"}, headers=H)
    assert r.status_code == 200 and w.store.get_blogger(r.json()["id"])["platform"] == "douyin"
    mine = next(h for h in web.get("/api/bloggers/overview").json()["helpers"] if h["id"] == dy)
    assert mine["kind"] == "server_douyin" and "bilibili_tuning" not in mine
    # 抖音博主不能换到 B站执行者
    bili, _ = new_helper(w, web)
    bid = r.json()["id"]
    r = web.patch(f"/api/bloggers/{bid}", json={"helper_id": bili}, headers=H)
    assert r.status_code == 400 and "对不上" in r.json()["error"]


def test_sent_unverified_detail_is_kept_for_bilibili_only(w):
    web = w.client("alice")
    bili, _ = new_helper(w, web)
    dy, _ = new_helper(w, web, "douyin", "d1")
    hidden = "B站回了成功，但没登录的人看不到这条"
    for hid, expect in ((bili, hidden), (dy, None)):
        h = w.store.get_helper(hid)
        bid = w.store.add_blogger(w.alice, hid, f"b{hid}", "", w.clock.now,
                                  platform="bilibili" if hid == bili else "douyin")
        vid = w.store.add_video(bid, f"o{hid}", w.clock.now, description="视频")
        cid = w.store.add_comment(w.alice, bid, vid, hid, "写得好", "sending", w.clock.now)
        w.service.comment_result(h, cid, "sent_unverified", hidden)
        reason = w.store.get_comment(cid)["reason"]
        assert (reason == hidden) if expect else (reason != hidden and reason)


def test_executor_is_wired_for_both_server_kinds(w):
    exe = w.app.state.blogger_executor
    assert set(exe.clients) == {"server_douyin", "server_bilibili", "server_kuaishou", "server_xiaohongshu", "server_heybox"}     # 加了快手， 加了小红书、小黑盒
    assert exe.clients["server_bilibili"].platform == "bilibili" and exe.clients["server_douyin"].platform == "douyin"
    client = exe.clients["server_bilibili"].factory({"id": 5})
    assert type(client).__name__ == "BilibiliBloggerClient" and type(client.inner).__name__ == "BilibiliClient"
    assert client._tuning()["max_scan_pages"] == 10                 # 参数每次现读，取自库
