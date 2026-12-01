"""的网页接口：评论字数不算标点、立即发送、排队说明、主页旧视频评论多少条（backlog）。

假时钟、假 AI、不连网；夹具沿用 test_web_bloggers（管理员 boss、成员 alice、成员 bob）。
"""
import pytest

from sph_reply.blogger_web import BAD_BACKLOG
from test_engine_speed import SqlLog
from test_web_bloggers import NOON, H, World, beat, cheap_scrypt, ready_helper  # noqa: F401  (cheap_scrypt 是 fixture)


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    yield world
    world.storage.close()


def add_comment(w, bid, hid, status="approved", oid="o1", content="写得真好", owner=None):
    vid = w.store.add_video(bid, oid, w.clock.now, "n-" + oid, "文案", w.clock.now - 60)
    return w.store.add_comment(owner or w.alice, bid, vid, hid, content, status, w.clock.now)


def mark_sent(w, cid, at):
    w.storage.db.execute(f"UPDATE {w.storage.db.t('blog_comments')} SET status = 'sent', sent_at = ? WHERE id = ?",
                         (at, cid))


def queue(web, status="approved"):
    r = web.get(f"/api/blog-comments?status={status}")
    assert r.status_code == 200, r.text
    return r.json()


# ---- 字数不算标点 ----

def test_approve_counts_chars_without_punctuation(w):
    alice = w.client("alice")
    hid, _bearer, bid = ready_helper(w, alice)
    assert queue(alice, "drafted")["max_len"] == 50                              # 配置的 comment_max_len
    cid = add_comment(w, bid, hid, status="drafted")
    url = f"/api/blog-comments/{cid}/approve"
    over = "好" * 51
    r = alice.post(url, json={"content": over}, headers=H)
    assert r.status_code == 400 and r.json()["error"] == "评论最多 50 个字（标点不算），现在是 51 个字"
    long_raw = "好" * 10 + "！" * 391                                              # 10 个字，连标点 401 个字符
    r = alice.post(url, json={"content": long_raw}, headers=H)
    assert r.status_code == 400 and r.json()["error"] == "评论连标点最多 400 个字符"
    fits = "，".join(["好看"] * 25) + "！！！"                                      # 50 个字 + 27 个标点
    assert len(fits) > 50
    r = alice.post(url, json={"content": fits}, headers=H)
    assert r.status_code == 200, r.text
    assert w.store.get_comment(cid)["content"] == fits


# ---- 立即发送 ----

def test_send_now_one_permissions_and_states(w):
    alice, bob, boss = w.client("alice"), w.client("bob"), w.client("boss")
    hid, _bearer, bid = ready_helper(w, alice)
    cid = add_comment(w, bid, hid)
    url = f"/api/blog-comments/{cid}/send-now"
    assert bob.post(url, headers=H).status_code == 404                           # 别人的：404
    assert alice.post("/api/blog-comments/99999/send-now", headers=H).status_code == 404
    r = alice.post(url, headers=H)
    assert r.status_code == 200 and r.json() == {"id": cid, "status": "approved", "send_now_at": NOON}
    w.clock.now += 5
    assert alice.post(url, headers=H).json()["send_now_at"] == NOON              # 再点一次：照旧成功，时间不变
    row = [c for c in queue(alice)["comments"] if c["id"] == cid][0]
    assert row["send_now_at"] == NOON and row["send_hint"] == ""
    # 撤回：要求一起清掉
    assert alice.post(f"/api/blog-comments/{cid}/unapprove", headers=H).status_code == 200
    assert w.store.get_comment(cid)["send_now_at"] == 0
    # 不在排队发送里：409，说明原因
    for status, why in (("drafted", "这条评论还没批准：先在「待确认」里批准"),
                        ("flagged", "这条评论还没批准：先在「待确认」里批准"),
                        ("sending", "小助手已经领走这条评论，正在发送"),
                        ("sent", "这条评论已经发出了"),
                        ("failed", "这条评论现在不在排队发送里，不能立即发送")):
        w.storage.db.execute(f"UPDATE {w.storage.db.t('blog_comments')} SET status = ? WHERE id = ?", (status, cid))
        r = alice.post(url, headers=H)
        assert r.status_code == 409 and r.json()["error"] == why, status
    # 管理员可以代成员点
    w.storage.db.execute(f"UPDATE {w.storage.db.t('blog_comments')} SET status = 'approved' WHERE id = ?", (cid,))
    assert boss.post(url, headers=H).status_code == 200


def test_send_now_all_scope(w):
    alice, bob, boss = w.client("alice"), w.client("bob"), w.client("boss")
    hid, _bearer, bid = ready_helper(w, alice)
    bhid, _bb = w.pair(bob, ip="10.0.0.2")
    bbid = bob.post("/api/bloggers", json={"helper_id": bhid, "finder_username": "v2_b", "nickname": "乙"},
                    headers=H).json()["id"]
    mine = [add_comment(w, bid, hid, oid=f"a{i}") for i in range(3)]
    add_comment(w, bid, hid, status="drafted", oid="ad")
    theirs = add_comment(w, bbid, bhid, oid="b1", owner=w.bob)
    r = alice.post("/api/blog-comments/send-now", headers=H)
    assert r.status_code == 200 and r.json() == {"count": 3}
    assert all(w.store.get_comment(c)["send_now_at"] == NOON for c in mine)
    assert w.store.get_comment(theirs)["send_now_at"] == 0                         # 只动自己的
    assert alice.post("/api/blog-comments/send-now", headers=H).json() == {"count": 0}
    assert boss.post("/api/blog-comments/send-now", headers=H).json() == {"count": 1}   # 管理员：所有人的
    assert w.store.get_comment(theirs)["send_now_at"] == NOON


def test_queue_rows_say_when_daily_cap_blocks(w):
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    assert alice.patch(f"/api/helpers/{hid}", json={"per_day": 2}, headers=H).status_code == 200
    cid = add_comment(w, bid, hid, oid="q")
    assert queue(alice)["comments"][0]["send_hint"] == ""
    for i in range(2):
        mark_sent(w, add_comment(w, bid, hid, oid=f"s{i}"), NOON - 3600)
    row = [c for c in queue(alice)["comments"] if c["id"] == cid][0]
    assert row["send_hint"] == "近 24 小时已发满 2 条（每天上限），晚点再发或调高上限"
    assert row["send_now_at"] == 0
    # 发出去的那两条过了 24 小时：不再挡（电脑一直在线）
    w.clock.now += 86400
    beat(w.client(), bearer)
    assert [c for c in queue(alice)["comments"] if c["id"] == cid][0]["send_hint"] == ""


def test_queue_list_query_count_does_not_grow_with_rows(w):
    """排队发送逐条说明为什么还没发：每天上限用一条分组 SQL 一次算好，行数多了 SQL 句数不变（没有 N+1）。"""
    alice = w.client("alice")
    hid, _bearer, bid = ready_helper(w, alice)
    for i in range(2):
        add_comment(w, bid, hid, oid=f"a{i}")
    log = SqlLog(w.storage.db)
    queue(alice)
    few = len(log.sql)
    for i in range(2, 12):
        add_comment(w, bid, hid, oid=f"a{i}")
    log.clear()
    assert len(queue(alice)["comments"]) == 12
    assert len(log.sql) == few


# ---- 主页上已有的视频（backlog） ----

def test_add_blogger_with_backlog_and_validation(w):
    alice = w.client("alice")
    hid, bearer = w.pair(alice)
    beat(w.client(), bearer)

    def add(name, **extra):
        return alice.post("/api/bloggers", json={"helper_id": hid, "finder_username": name, "nickname": name, **extra},
                          headers=H)

    for bad in (0, 501, -2, "多"):
        r = add("v2_bad", backlog=bad)
        assert r.status_code == 400, bad
    assert add("v2_bad", backlog=0).json()["error"] == BAD_BACKLOG == "「主页上已有的视频」要填 1 到 500 条，或者选「全部」"
    assert add("v2_a").status_code == 200
    assert add("v2_b", backlog=-1).status_code == 200
    assert add("v2_c", backlog=500).status_code == 200
    got = {b["finder_username"]: (b["backlog"], b["backlog_done"])
           for b in alice.get("/api/bloggers/overview").json()["bloggers"]}
    assert got == {"v2_a": (20, False), "v2_b": (-1, False), "v2_c": (500, False)}


def test_change_backlog_rescans_now(w):
    alice, bob = w.client("alice"), w.client("bob")
    hid, bearer, bid = ready_helper(w, alice)
    w.store.update_blogger(bid, backlog_done=1, next_scan_at=NOON + 99999)
    url = f"/api/bloggers/{bid}"
    assert alice.patch(url, json={"backlog": 501}, headers=H).json()["error"] == BAD_BACKLOG
    assert bob.patch(url, json={"backlog": 50}, headers=H).status_code == 404
    assert alice.patch(url, json={"backlog": 20}, headers=H).status_code == 200     # 没改：不重新补
    assert w.store.get_blogger(bid)["backlog_done"] == 1
    w.clock.now += 30
    assert alice.patch(url, json={"backlog": 50}, headers=H).status_code == 200
    b = w.store.get_blogger(bid)
    assert (b["backlog"], b["backlog_done"], b["next_scan_at"]) == (50, 0, NOON + 30)
    task = w.client().post("/api/helper/next", json={}, headers=bearer).json()
    assert task == {"kind": "scan", "blogger_id": bid, "username": "v2_blogger", "max_videos": 65}   # 马上去补


def test_scan_upload_accepts_reached_end(w):
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    c = w.client()
    assert c.post("/api/helper/next", json={}, headers=bearer).json()["max_videos"] == 35
    old = {"object_id": "o1", "nonce_id": "n1", "description": "旧视频", "published_at": NOON - 86400,
           "comment_count": 0, "like_count": 0}
    r = c.post("/api/helper/scan", json={"blogger_id": bid, "ok": True, "videos": [old], "error": "", "risk": False},
               headers=bearer)
    assert r.json() == {"new_videos": 1, "queued": 1}
    assert alice.get("/api/bloggers/overview").json()["bloggers"][0]["backlog_done"] is False   # 旧小助手：不报
    r = c.post("/api/helper/scan", json={"blogger_id": bid, "ok": True, "videos": [old], "error": "", "risk": False,
                                         "reached_end": True}, headers=bearer)
    assert r.status_code == 200 and r.json() == {"new_videos": 0, "queued": 0}
    assert alice.get("/api/bloggers/overview").json()["bloggers"][0]["backlog_done"] is True


# ---- 修正轮 1 ----

def test_send_now_all_with_ids_only_marks_those(w):
    """MU-1：页面只传现在发得了的那几条；仍按权限过滤，只标 approved 且没要求过的。"""
    alice, bob = w.client("alice"), w.client("bob")
    hid, _bearer, bid = ready_helper(w, alice)
    bhid, _bb = w.pair(bob, ip="10.0.0.2")
    bbid = bob.post("/api/bloggers", json={"helper_id": bhid, "finder_username": "v2_b", "nickname": "乙"},
                    headers=H).json()["id"]
    a, b, c = (add_comment(w, bid, hid, oid=o) for o in ("a", "b", "c"))
    theirs = add_comment(w, bbid, bhid, oid="t", owner=w.bob)
    url = "/api/blog-comments/send-now"
    r = alice.post(url, json={"ids": [a, b, theirs]}, headers=H)
    assert r.status_code == 200 and r.json() == {"count": 2}                       # 别人的那条不算
    assert [w.store.get_comment(x)["send_now_at"] for x in (a, b, c, theirs)] == [NOON, NOON, 0, 0]
    assert alice.post(url, json={"ids": []}, headers=H).json() == {"count": 0}
    assert alice.post(url, json={"ids": [0]}, headers=H).status_code in (400, 422)
    assert alice.post(url, json={}, headers=H).json() == {"count": 1}              # 不给 ids：范围内全部（剩下的 c）


def test_queue_rows_say_when_helper_is_reading_a_video(w):
    """有要求立即发送的行时，列表带上 helper_busy：这台电脑正在读视频，页面说「小助手忙完手上的事就发」。"""
    alice = w.client("alice")
    hid, _bearer, bid = ready_helper(w, alice)
    cid = add_comment(w, bid, hid, oid="q")
    assert queue(alice)["comments"][0]["helper_busy"] is False
    vid = w.store.add_video(bid, "busy1", NOON, "n", "文案", NOON - 60)
    w.storage.db.execute(f"UPDATE {w.storage.db.t('blog_videos')} SET material_status = 'busy' WHERE id = ?", (vid,))
    assert queue(alice)["comments"][0]["helper_busy"] is False                     # 没人要求立即发送：不查
    assert alice.post(f"/api/blog-comments/{cid}/send-now", headers=H).status_code == 200
    assert queue(alice)["comments"][0]["helper_busy"] is True


def test_old_helper_daily_cap_hint(w):
    """小助手版本低于 20261116-h8（心跳没报版本也算）：设置 100 条，发满 50 条就说是旧版小助手挡住的。"""
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    assert alice.patch(f"/api/helpers/{hid}", json={"per_day": 100}, headers=H).status_code == 200
    cid = add_comment(w, bid, hid, oid="q")
    for i in range(50):
        mark_sent(w, add_comment(w, bid, hid, oid=f"s{i}"), NOON - 3600)
    row = [c for c in queue(alice)["comments"] if c["id"] == cid][0]
    assert row["send_hint"] == "这台电脑的小助手是旧版，每天最多 50 条，换新版小助手后不受这个限制"
    beat(w.client(), bearer, version="20261116-h8")                                 # 换了新版小助手
    assert [c for c in queue(alice)["comments"] if c["id"] == cid][0]["send_hint"] == ""


def test_old_helper_scan_without_reached_end_twice_keeps_backlog_open(w):
    """h7 式上报（没有 reached_end、只有第一页）连续两次，backlog_done 仍是 0；
    新小助手报了 reached_end=false 而且一条旧视频都没新入库，才记补完。"""
    alice = w.client("alice")
    hid, bearer, bid = ready_helper(w, alice)
    c = w.client()
    assert c.post("/api/helper/next", json={}, headers=bearer).json()["kind"] == "scan"   # 派出去：next_scan_at 推后
    page = [{"object_id": f"o{i}", "nonce_id": f"n{i}", "description": "旧视频", "published_at": NOON - 86400 - i,
             "comment_count": 0, "like_count": 0} for i in range(15)]
    body = {"blogger_id": bid, "ok": True, "videos": page, "error": "", "risk": False}

    def done():
        return alice.get("/api/bloggers/overview").json()["bloggers"][0]["backlog_done"]

    assert c.post("/api/helper/scan", json=body, headers=bearer).json() == {"new_videos": 15, "queued": 15}
    assert done() is False
    assert c.post("/api/helper/scan", json=body, headers=bearer).json() == {"new_videos": 0, "queued": 0}
    assert done() is False                                                         # 旧小助手：不当成补完
    r = c.post("/api/helper/scan", json={**body, "reached_end": False}, headers=bearer)
    assert r.json() == {"new_videos": 0, "queued": 0} and done() is True


def test_limits_patch_compares_stored_gaps_without_clamping(w):
    """不再夹到 600：库里旧的最短间隔 900、最长 86400 照原样比；只送最长 600 比最短 900 短，被拒；送最短 600 就能存。"""
    alice = w.client("alice")
    hid, _bearer, _bid = ready_helper(w, alice)
    w.store.update_helper(hid, gap_min_sec=900, gap_max_sec=86400)
    r = alice.patch(f"/api/helpers/{hid}", json={"gap_max_sec": 600}, headers=H)
    assert r.status_code == 400 and r.json()["error"] == "最长间隔不能比最短间隔短"
    r = alice.patch(f"/api/helpers/{hid}", json={"gap_min_sec": 600}, headers=H)
    assert r.status_code == 200, r.text
    assert (r.json()["limits"]["gap_min_sec"], r.json()["limits"]["gap_max_sec"]) == (600, 86400)


def test_queue_rows_carry_the_send_now_gap(w):
    """立即发送两条之间的下限（min(20, 这台电脑的最短间隔)）由后端给每条评论，页面照着说，不自己猜。"""
    alice = w.client("alice")
    hid, _bearer, bid = ready_helper(w, alice)
    cid = add_comment(w, bid, hid, oid="g")
    gap = lambda: [c for c in queue(alice)["comments"] if c["id"] == cid][0]["now_gap"]   # noqa: E731
    assert gap() == 20
    assert alice.patch(f"/api/helpers/{hid}", json={"gap_min_sec": 5, "gap_max_sec": 60}, headers=H).status_code == 200
    assert gap() == 5
    assert alice.patch(f"/api/helpers/{hid}", json={"gap_min_sec": 0}, headers=H).status_code == 200
    assert gap() == 0


def test_saving_a_shorter_gap_pulls_in_the_reserved_next_comment_time(w):
    """I-1：间隔设很大、领过一条后 next_comment_at 已按大值写入；改回小值要把它夹到 now + 新最长间隔，
    不能卡到那个时间。改大不会把已有的时间往后推；时间本来就更早的不动。"""
    alice = w.client("alice")
    hid, _bearer, _bid = ready_helper(w, alice)
    url = f"/api/helpers/{hid}"
    assert alice.patch(url, json={"gap_min_sec": 86400, "gap_max_sec": 86400}, headers=H).status_code == 200
    w.store.update_helper(hid, next_comment_at=NOON + 86400)                      # 领了一条：下一条要一天后
    assert alice.patch(url, json={"gap_min_sec": 60, "gap_max_sec": 600}, headers=H).status_code == 200
    assert w.store.get_helper(hid)["next_comment_at"] == NOON + 600                # 600 秒内就能领下一条
    # 改大：不往后推
    assert alice.patch(url, json={"gap_min_sec": 60, "gap_max_sec": 7200}, headers=H).status_code == 200
    assert w.store.get_helper(hid)["next_comment_at"] == NOON + 600
    # 已经比 now + 最长间隔早的不动；只改每天、每小时（间隔没变）也不动
    w.store.update_helper(hid, next_comment_at=NOON + 100)
    assert alice.patch(url, json={"gap_min_sec": 60, "gap_max_sec": 600}, headers=H).status_code == 200
    assert w.store.get_helper(hid)["next_comment_at"] == NOON + 100
    w.store.update_helper(hid, next_comment_at=NOON + 5000)
    assert alice.patch(url, json={"per_day": 30, "gap_max_sec": 600}, headers=H).status_code == 200   # 间隔没变
    assert w.store.get_helper(hid)["next_comment_at"] == NOON + 5000
    assert alice.patch(url, json={"gap_min_sec": 0, "gap_max_sec": 0}, headers=H).status_code == 200
    assert w.store.get_helper(hid)["next_comment_at"] == NOON                      # 最长 0：马上能领
