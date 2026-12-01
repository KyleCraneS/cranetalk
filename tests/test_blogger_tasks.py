"""评论博主：派任务、收结果、写稿、搜索。假时钟、random.Random(0)、假 completer，不连网。"""
import random
import threading
import time

import pytest

from sph_reply import auth, config
from sph_reply.blogger_service import BloggerService, NotYours
from sph_reply.blogger_store import BloggerStore
from sph_reply.service import ActionError
from sph_reply.store import Storage
from sph_reply.users import UserService

pytestmark = pytest.mark.no_fresh_check   # 假 AI 每条写同一句：关掉 内容兜底（见 conftest）

# 本地时间 2027-01-15 14:00（评论博主没有静默时段）
NOON = int(time.mktime((2027, 1, 15, 14, 0, 0, 0, 0, -1)))
HOUR = 3600


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT", {"n": 2 ** 8, "r": 8, "p": 1})


def at(hour: int) -> int:
    return int(time.mktime((2027, 1, 15, hour, 0, 0, 0, 0, -1)))


class Env:
    def __init__(self):
        self.now = NOON
        self.reply = "这个角度挺新鲜的，学到了"
        self.calls = 0
        self.fail = None
        self.ai_on = True
        self.logs = []
        self.st = Storage.sqlite()
        self.users = UserService(self.st, clock=lambda: self.now)
        self.alice = self.users.add_user("alice", "alice-pass-1")
        self.bob = self.users.add_user("bob", "bob-pass-123")
        self.store = BloggerStore(self.st.db)
        self.cfg = dict(config.DEFAULTS["blogger"])
        self.svc = BloggerService(self.store, self.cfg, completer=self._completer, clock=lambda: self.now,
                                  rng=random.Random(0), log=lambda lv, msg: self.logs.append((lv, msg)))
        self.helper = self.new_helper(self.alice)
        self.blogger = self.store.add_blogger(self.alice["id"], self.helper["id"], "v2_blogger", "老张", NOON - 100,
                                              auto_send=0)     # 这里的老测试按「要人确认」写；新博主默认自动发送
        self.store.update_blogger(self.blogger, next_scan_at=NOON + 10 ** 7)    # 默认不到期，免得 scan 抢在 idle 前面

    def _completer(self):
        if not self.ai_on:
            return None

        def call(system, user):
            self.calls += 1
            if self.fail:
                raise self.fail
            return self.reply
        return call

    def new_helper(self, owner, ready=True):
        started = self.svc.start_pairing(owner["id"], "电脑")
        self.svc.pair(started["code"], "PC", "0.1.0")
        # 总开关已开、电脑环境就绪（b 起 next_task 要求这些才派 scan/comment）
        self.store.update_helper(started["helper_id"], page_ready=int(ready), last_seen_at=self.now, auto_enabled=1,
                                 wechat_running=1, wechat_version="4.1.13.65", self_username="v2_me",
                                 cert_trusted=1, comment_ready=1)
        return self.store.get_helper(started["helper_id"])

    def h(self, helper=None):
        return self.store.get_helper((helper or self.helper)["id"])

    def video(self, oid="o1", published=None, desc="今天讲讲怎么做红烧肉"):
        return {"object_id": oid, "nonce_id": "n-" + oid, "description": desc,
                "published_at": NOON - 60 if published is None else published}

    def scan(self, *videos, blogger=None, helper=None):
        return self.svc.scan_result(helper or self.helper, blogger or self.blogger, ok=True, videos=list(videos))

    def comment(self, status="approved", oid="o1", content="写得真好", blogger=None, helper=None, owner=None):
        helper = helper or self.helper
        blogger = blogger or self.blogger
        vid = self.store.add_video(blogger, oid, self.now, "n-" + oid, "文案", self.now - 60)
        return self.store.add_comment((owner or self.alice)["id"], blogger, vid, helper["id"], content, status, self.now)

    def status(self, cid):
        row = self.store.get_comment(cid)
        return row["status"], row["reason"]


@pytest.fixture
def env():
    e = Env()
    yield e
    e.st.close()


def test_scan_queues_every_new_video_old_or_new(env):
    # 旧视频也评论：不看发布多久，也不看是不是添加博主之前发布的
    before_add = env.video("a", published=NOON - 200)                      # 添加博主（NOON-100）之前发布：也排队
    long_before = env.video("b", published=NOON - 200 * HOUR)              # 200 小时前发布：也排队
    fresh = env.video("c", published=NOON - 10)
    assert env.scan(before_add, long_before, fresh) == {"new_videos": 3, "queued": 3}
    rows = env.st.db.all(f"SELECT * FROM {env.st.db.t('blog_comments')}")
    assert len(rows) == 3 and {r["status"] for r in rows} == {"pending"}
    assert {r["helper_id"] for r in rows} == {env.helper["id"]}
    # 重复上报：不重复入库、不重复排队（唯一键照旧防重复）
    assert env.scan(before_add, long_before, fresh) == {"new_videos": 0, "queued": 0}
    assert env.svc.tick() == 3                                             # 老视频的评论照样写稿
    assert env.store.get_blogger(env.blogger)["last_error"] == ""


def test_newer_videos_are_drafted_and_claimed_first(env):
    # 主页上一批旧视频排在前面，博主新发的视频也要先写、先发
    env.scan(*[env.video(f"old{i}", published=NOON - (100 + i) * HOUR) for i in range(4)])
    env.scan(env.video("new", published=NOON - 60))
    newest = env.store.video_by_object(env.blogger, "new")["id"]
    assert env.svc.tick(limit=1) == 1
    drafted = env.st.db.all(f"SELECT video_id FROM {env.st.db.t('blog_comments')} WHERE status = 'drafted'")
    assert [r["video_id"] for r in drafted] == [newest]                    # 新视频先写稿
    env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET status = 'approved'"
                      f" WHERE status IN ('pending', 'drafted')")
    rows = {r["video_id"]: r["id"] for r in env.st.db.all(f"SELECT id, video_id FROM {env.st.db.t('blog_comments')}")}
    t = env.svc.next_task(env.h())
    assert t["kind"] == "comment" and t["comment_id"] == rows[newest]      # 新视频先领
    env.store.update_helper(env.helper["id"], next_comment_at=0)
    env.now += 20                                                          # 两次领取至少隔 20 秒（修正）
    t = env.svc.next_task(env.h())
    old0 = env.store.video_by_object(env.blogger, "old0")["id"]
    assert t["comment_id"] == rows[old0]                                   # 然后按发布时间从新到旧


def test_scan_not_ok_and_not_yours(env):
    out = env.svc.scan_result(env.helper, env.blogger, ok=False, videos=[], error="页面打不开")
    assert out == {"new_videos": 0, "queued": 0} and env.store.get_blogger(env.blogger)["last_error"] == "页面打不开"
    other = env.new_helper(env.bob)
    with pytest.raises(NotYours):
        env.svc.scan_result(other, env.blogger, ok=True, videos=[])
    with pytest.raises(NotYours):
        env.svc.scan_result(env.helper, 9999, ok=True, videos=[])
    env.svc.scan_result(env.helper, env.blogger, ok=False, videos=[], risk=True)
    assert env.h()["paused_until"] == NOON + 86400


def test_tick_drafts_auto_send_and_manual(env):
    auto = env.store.add_blogger(env.alice["id"], env.helper["id"], "v2_auto", "自动", NOON - 100, auto_send=1)
    env.scan(env.video("m1"))
    env.scan(env.video("a1"), blogger=auto)
    assert env.svc.tick() == 2
    rows = {r["blogger_id"]: r for r in env.st.db.all(f"SELECT * FROM {env.st.db.t('blog_comments')}")}
    assert rows[env.blogger]["status"] == "drafted" and rows[env.blogger]["content"] == env.reply
    assert rows[auto]["status"] == "approved" and rows[auto]["content"] == env.reply
    assert env.svc.tick() == 0


def test_tick_flags_unsafe(env):
    env.scan(env.video("m1"))
    env.reply = "加我微信 abc12345 聊"
    assert env.svc.tick() == 1
    status, reason = env.status(1)
    assert status == "flagged" and reason


def test_tick_limit_and_ai_quota_and_no_completer(env):
    env.store.update_helper(env.helper["id"], ai_per_hour=2)             # 次数按电脑算
    env.svc = BloggerService(env.store, env.cfg, completer=env._completer, clock=lambda: env.now,
                             rng=random.Random(0), log=lambda lv, msg: env.logs.append((lv, msg)))
    env.scan(*[env.video(f"v{i}") for i in range(5)])
    env.ai_on = False
    assert env.svc.tick() == 0 and env.calls == 0                        # 没配 AI：留着
    env.ai_on = True
    assert env.svc.tick(limit=1) == 1                                    # 一次最多 limit 条
    assert env.svc.tick() == 1                                           # 第二个名额
    assert env.svc.tick() == 0 and env.calls == 2                        # 本小时 AI 次数用完，留待下次
    env.now += HOUR + 1
    assert env.svc.tick() == 2


def test_tick_survives_completer_errors_and_bad_cfg(env):
    env.scan(env.video("v1"), env.video("v2"))
    env.fail = RuntimeError("AI 接口挂了")
    assert env.svc.tick() == 0
    assert [r["status"] for r in env.st.db.all(f"SELECT status FROM {env.st.db.t('blog_comments')}")] == ["pending"] * 2
    assert any(lv == "error" and "AI 接口挂了" in msg for lv, msg in env.logs)
    env.fail = None
    env.now += 121                                                       # 过了 AI 失败后的 2 分钟退避
    del env.cfg["comment_max_len"]                                       # 缺配置项：KeyError 也只是留待下次
    assert env.svc.tick() == 0
    env.cfg["comment_max_len"] = 50
    env.now += 121
    assert env.svc.tick() == 2


def test_run_forever_never_exits_on_error(env):
    stop = threading.Event()
    calls = []

    def boom(limit=3):
        calls.append(1)
        if len(calls) >= 3:
            stop.set()
        raise RuntimeError("坏了")
    env.svc.tick = boom
    env.svc.run_forever(stop, interval=0)
    assert len(calls) == 3 and any("坏了" in m for _lv, m in env.logs)


def test_claim_is_atomic(env):
    cid = env.comment()
    first = env.svc.next_task(env.h())
    assert first["kind"] == "comment" and first["comment_id"] == cid and first["content"] == "写得真好"
    assert first["video"] == {"object_id": "o1", "nonce_id": "n-o1", "published_at": NOON - 60}
    assert first["blogger"] == {"username": "v2_blogger", "nickname": "老张"}
    second = env.svc.next_task(env.h())
    assert second["kind"] != "comment"
    assert env.status(cid)[0] == "sending"
    # 用旧的 helper 字典（next_comment_at 还是 0）再来一次，也领不到：条件更新只认 approved
    stale = dict(env.helper)
    env.now += 10_000
    assert env.svc.next_task(stale)["kind"] != "comment"
    # 底层：已经 sending 的，claim 影响 0 行
    assert env.store.claim_comment(cid, env.helper["id"], env.now) is False
    # 两台电脑抢同一条（helper_id 不同则本来就领不到）
    other = env.new_helper(env.alice)
    cid2 = env.comment(oid="o2")
    assert env.store.claim_comment(cid2, other["id"], env.now) is False
    assert env.store.claim_comment(cid2, env.helper["id"], env.now) is True
    assert env.store.claim_comment(cid2, env.helper["id"], env.now) is False


def test_no_comment_task_when_blocked(env):
    cid = env.comment()

    def kind():
        return env.svc.next_task(env.h())

    # 每小时满：最近一小时发过 6 条
    for i in range(6):
        v = env.store.add_video(env.blogger, f"s{i}", env.now, "", "", env.now)
        c = env.store.add_comment(env.alice["id"], env.blogger, v, env.helper["id"], "x", "sent", env.now)
        env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET sent_at = ? WHERE id = ?", (env.now - 600, c))
    t = kind()
    assert t["kind"] == "idle" and "每小时" in t["why"]
    # 每日满：6 条改到 2 小时前，再补到 20 条
    env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET sent_at = ? WHERE status = 'sent'", (env.now - 7200,))
    assert kind()["kind"] == "comment"                                   # 每小时已空出来，能领到（还原）
    env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET status = 'approved' WHERE id = ?", (cid,))
    env.store.update_helper(env.helper["id"], next_comment_at=0)
    for i in range(14):
        v = env.store.add_video(env.blogger, f"d{i}", env.now, "", "", env.now)
        c = env.store.add_comment(env.alice["id"], env.blogger, v, env.helper["id"], "x", "sent", env.now)
        env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET sent_at = ? WHERE id = ?", (env.now - 7200, c))
    t = kind()
    assert t["kind"] == "idle" and "每日" in t["why"]


def test_no_comment_task_when_paused_unready_or_gap(env):
    cid = env.comment()
    env.store.update_helper(env.helper["id"], paused_until=env.now + 600, pause_reason="微信提示操作频繁")
    t = env.svc.next_task(env.h())
    assert t["kind"] == "idle" and t["why"].startswith("已暂停：") and 15 <= t["wait"] <= 300
    env.store.update_helper(env.helper["id"], paused_until=0, page_ready=0)
    t = env.svc.next_task(env.h())
    assert t["kind"] == "idle" and t["why"].startswith("还差一步：") and "关掉重开" in t["why"]   # 说要做什么
    env.svc.request_search(env.alice["id"], env.helper["id"], "")        # 有待办搜索但页面没开：提示打开视频号
    assert "请在电脑微信里打开视频号" in env.svc.next_task(env.h())["why"]
    env.store.update_helper(env.helper["id"], page_ready=1)
    assert env.svc.next_task(env.h())["kind"] == "search"                # 页面开了才派，搜索一直留着
    env.store.update_helper(env.helper["id"], next_comment_at=env.now + 100)
    t = env.svc.next_task(env.h())
    assert t["kind"] == "idle" and "下一条约 14:01 发" in t["why"] and env.status(cid)[0] == "approved"
    env.now += 101
    assert env.svc.next_task(env.h())["kind"] == "comment"
    # 领走后 next_comment_at 在 [gap_min, gap_max] 之内
    gap = env.h()["next_comment_at"] - env.now
    assert 180 <= gap <= 600


def test_limits_are_not_clamped_to_old_caps(env):
    """每天、每小时、间隔都没有上下限，设多少下发多少；只有写稿的字数（200）和看主页的间隔（最短 15 分钟）照旧。"""
    env.store.update_helper(env.helper["id"], per_day=500, per_hour=120, gap_min_sec=1, gap_max_sec=2)
    env.cfg.update(scan_minutes=1, comment_max_len=999)
    hb = env.svc.heartbeat(env.helper, {"wx_nickname": "我", "wx_username": "wxid_1", "version": "0.1.0",
                                        "page_ready": True, "wechat_running": True,
                                        "wechat_version": "4.1.13.65", "self_username": "v2_me",
                                        "cert_trusted": True, "comment_ready": True})
    assert hb["limits"] == {"per_day": 500, "per_hour": 120, "gap_min_sec": 1, "gap_max_sec": 2,
                            "scan_minutes": 15, "comment_max_len": 200}
    assert hb["paused_until"] == 0 and hb["pause_reason"] == ""
    row = env.h()
    assert (row["wx_nickname"], row["wx_username"], row["version"], row["page_ready"], row["last_seen_at"]) == (
        "我", "wxid_1", "0.1.0", 1, NOON)
    # 间隔就是设置的 1–2 秒（没有 20 秒下限）：领走后 next_comment_at 在 [1, 2] 秒之内，过 2 秒就能领下一条
    env.comment()
    env.comment(oid="o2")
    assert env.svc.next_task(env.h())["kind"] == "comment"
    assert 1 <= env.h()["next_comment_at"] - NOON <= 2
    env.now += 2
    assert env.svc.next_task(env.h())["kind"] == "comment"
    # 每小时 120 条：设置多少就放多少条（新版小助手 h9 本机不限每天条数）
    env.store.update_helper(env.helper["id"], version="20261116-h9", per_day=500)
    for i in range(120):
        v = env.store.add_video(env.blogger, f"h{i}", env.now, "", "", env.now)
        c = env.store.add_comment(env.alice["id"], env.blogger, v, env.helper["id"], "x", "sent", env.now)
        env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET sent_at = ? WHERE id = ?", (env.now - 100, c))
    env.now += 100
    env.comment(oid="o3")
    t = env.svc.next_task(env.h())
    assert t["kind"] == "idle" and "每小时" in t["why"]
    # 写稿时传给 generate_comment 的上限也是 200
    seen = {}
    from sph_reply import generator
    real = generator.generate_comment

    def spy(description, nickname, cfg, completer, **kw):
        seen["len"] = cfg["comment_max_len"]
        seen["banned"] = kw.get("banned_words")
        return real(description, nickname, cfg, completer, **kw)
    generator.generate_comment = spy
    try:
        env.scan(env.video("z1", published=env.now - 10))
        env.svc.tick()
    finally:
        generator.generate_comment = real
    assert seen == {"len": 200, "banned": None}


def test_scan_dispatch_and_cap_per_day(env):
    env.store.update_blogger(env.blogger, next_scan_at=0)
    t = env.svc.next_task(env.h())
    # 新博主 backlog 默认 20、还没补完：max_videos = 20 + 15（scan-backlog-contract）
    assert t == {"kind": "scan", "blogger_id": env.blogger, "username": "v2_blogger", "max_videos": 35}
    b = env.store.get_blogger(env.blogger)
    assert 45 * 60 - 600 <= b["next_scan_at"] - NOON <= 45 * 60 + 600
    assert env.svc.next_task(env.h())["kind"] == "idle"                  # 还没到期
    assert env.h()["scans_today"] == 1
    # 每天 200 次：到了就不再派
    env.store.update_blogger(env.blogger, next_scan_at=0)
    env.store.update_helper(env.helper["id"], scans_today=200, scan_day=int(time.strftime("%Y%m%d", time.localtime(NOON))))
    t = env.svc.next_task(env.h())
    assert t["kind"] == "idle" and "200" in t["why"]
    # 换了一天计数清零
    env.now += 86400
    assert env.svc.next_task(env.h())["kind"] == "scan" and env.h()["scans_today"] == 1
    # 没有静默时段，深夜 23 点也看主页
    env.store.update_blogger(env.blogger, next_scan_at=0)
    env.now = at(23) + 86400
    assert env.svc.next_task(env.h())["kind"] == "scan"


def test_comment_result_mapping(env):
    def sending(oid):
        cid = env.comment(status="sending", oid=oid)
        env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET claimed_at = ? WHERE id = ?", (env.now, cid))
        return cid

    c = sending("a")
    assert env.svc.comment_result(env.helper, c, "sent") == {"status": "sent"}
    row = env.store.get_comment(c)
    assert row["status"] == "sent" and row["sent_at"] == NOON and row["verified_at"] == NOON and row["reason"] == ""
    c = sending("b")
    env.svc.comment_result(env.helper, c, "sent_unverified")
    row = env.store.get_comment(c)
    assert row["status"] == "sent" and row["verified_at"] == 0
    assert row["reason"] == "已发出，小助手暂时没在评论区读到（评论很多或还在审核时常见，可以到视频下看一眼）"
    c = sending("c")
    env.svc.comment_result(env.helper, c, "failed", "评论框没找到")
    assert env.status(c) == ("failed", "评论框没找到")
    c = sending("d")
    env.svc.comment_result(env.helper, c, "unknown", "超时")
    status, reason = env.status(c)
    assert status == "failed" and reason.startswith("结果未确认：")
    c = sending("e")
    env.svc.comment_result(env.helper, c, "risk", "操作频繁")
    assert env.status(c)[0] == "failed" and "操作频繁" in env.status(c)[1]
    row = env.h()
    assert row["paused_until"] == NOON + 86400 and row["pause_reason"]
    assert any("暂停" in m for _lv, m in env.logs)
    with pytest.raises(ActionError):
        env.svc.comment_result(env.helper, c, "bogus")


def test_sending_times_out_unconfirmed(env):
    cid = env.comment()
    assert env.svc.next_task(env.h())["kind"] == "comment"
    env.now += 600
    env.svc.tick()
    assert env.status(cid)[0] == "sending"                               # 正好 600 秒还不算超过
    env.now += 1
    env.svc.tick()
    status, reason = env.status(cid)
    assert status == "failed" and reason.startswith("结果未确认：")
    # next_task 也会清本小助手的超时
    cid2 = env.comment(oid="o2")
    env.store.update_helper(env.helper["id"], next_comment_at=0)
    assert env.svc.next_task(env.h())["comment_id"] == cid2
    env.now += 601
    env.svc.next_task(env.h())
    assert env.status(cid2)[1].startswith("结果未确认：")


def test_late_and_foreign_results(env):
    other = env.new_helper(env.bob)
    cid = env.comment(status="sending")
    env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET claimed_at = ? WHERE id = ?", (env.now, cid))
    # 别的小助手：忽略，状态不变
    assert env.svc.comment_result(other, cid, "sent") == {"ignored": True}
    assert env.status(cid)[0] == "sending"
    assert env.svc.comment_result(env.helper, 9999, "sent") == {"ignored": True}
    # 不是 sending：忽略
    done = env.comment(status="drafted", oid="o2")
    assert env.svc.comment_result(env.helper, done, "sent") == {"ignored": True}
    assert env.status(done)[0] == "drafted"
    # 超时清理成未确认后，别的小助手的迟到结果仍忽略；同一小助手可以覆盖
    env.now += 700
    env.svc.tick()
    assert env.status(cid)[1].startswith("结果未确认：")
    assert env.svc.comment_result(other, cid, "sent") == {"ignored": True}
    assert env.status(cid)[0] == "failed"
    assert env.svc.comment_result(env.helper, cid, "unknown") == {"ignored": True}   # 再报未确认没有新信息
    assert env.svc.comment_result(env.helper, cid, "sent") == {"status": "sent"}
    assert env.status(cid) == ("sent", "")
    # 已经是明确失败的（不是未确认），迟到的 sent 不能改
    plain = env.comment(status="failed", oid="o3")
    assert env.svc.comment_result(env.helper, plain, "sent") == {"ignored": True}
    # 未确认 → failed / sent_unverified
    for oid, outcome, expect in (("o4", "failed", "failed"), ("o5", "sent_unverified", "sent")):
        c = env.comment(status="sending", oid=oid)
        env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET claimed_at = ? WHERE id = ?", (env.now - 700, c))
        env.svc.tick()
        assert env.svc.comment_result(env.helper, c, outcome, "原因") == {"status": expect}


def test_search_roundtrip_and_expiry(env):
    sid = env.svc.request_search(env.alice["id"], env.helper["id"], "老张")
    assert env.svc.search_state(env.alice["id"], sid) == {"state": "waiting", "accounts": [], "error": ""}
    with pytest.raises(NotYours):
        env.svc.search_state(env.bob["id"], sid)
    with pytest.raises(NotYours):
        env.svc.request_search(env.bob["id"], env.helper["id"], "x")     # 不是自己的电脑
    task = env.svc.next_task(env.h())
    assert task == {"kind": "search", "search_id": sid, "query": "老张"}
    assert env.svc.next_task(env.h())["kind"] != "search"               # 只派一次
    other = env.new_helper(env.bob)
    env.svc.search_result(other, sid, [{"username": "x", "nickname": "y"}])     # 别人的结果无效
    assert env.svc.search_state(env.alice["id"], sid)["state"] == "waiting"
    env.svc.search_result(env.helper, sid, [{"username": "v2_a", "nickname": "老张"}, {"nickname": "无账号"}])
    assert env.svc.search_state(env.alice["id"], sid) == {
        "state": "done", "accounts": [{"username": "v2_a", "nickname": "老张"}], "error": ""}
    sid2 = env.svc.request_search(env.alice["id"], env.helper["id"], "错")
    env.svc.search_result(env.helper, sid2, [], error="页面没响应")
    assert env.svc.search_state(env.alice["id"], sid2) == {"state": "error", "accounts": [], "error": "页面没响应"}
    sid3 = env.svc.request_search(env.alice["id"], env.helper["id"], "过期")
    env.now += 301
    assert env.svc.search_state(env.alice["id"], sid3)["state"] == "expired"
    assert env.svc.search_state(env.alice["id"], sid)["state"] == "expired"
    assert env.svc.next_task(env.h())["kind"] != "search"


# ---- 修正轮 1 ----

def _count_sent_times(env):
    return len(env.store.sent_times(env.helper["id"], env.now - 86400, "结果未确认"))


def test_unconfirmed_counts_toward_limits(env):
    cid = env.comment()
    assert env.svc.next_task(env.h())["kind"] == "comment"
    assert _count_sent_times(env) == 1                                   # sending 占名额
    env.now += 601
    env.svc.tick()
    assert env.status(cid)[1].startswith("结果未确认：")
    assert _count_sent_times(env) == 1                                   # 超时变未确认仍占名额
    # unknown 结果也占名额
    c2 = env.comment(oid="o2", status="sending")
    env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET claimed_at = ? WHERE id = ?", (env.now, c2))
    env.svc.comment_result(env.helper, c2, "unknown", "断线")
    assert _count_sent_times(env) == 2
    # 迟到覆盖成 sent：只算一次
    env.svc.comment_result(env.helper, c2, "sent")
    assert _count_sent_times(env) == 2
    env.svc.comment_result(env.helper, cid, "sent")
    assert _count_sent_times(env) == 2
    # 明确失败（不是未确认）不占名额
    c3 = env.comment(oid="o3", status="sending")
    env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET claimed_at = ? WHERE id = ?", (env.now, c3))
    env.svc.comment_result(env.helper, c3, "failed", "没找到评论框")
    assert _count_sent_times(env) == 2


def test_unconfirmed_blocks_hourly_limit(env):
    env.store.update_helper(env.helper["id"], per_hour=2, gap_min_sec=60, gap_max_sec=60)
    for i in range(2):
        c = env.comment(oid=f"u{i}", status="failed")
        env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET reason = ?, claimed_at = ? WHERE id = ?",
                          ("结果未确认：超时", env.now - 300, c))
    env.comment(oid="next")
    t = env.svc.next_task(env.h())
    assert t["kind"] == "idle" and "每小时" in t["why"]


def test_tick_backs_off_after_ai_failure(env):
    env.scan(*[env.video(f"f{i}") for i in range(10)])
    env.fail = RuntimeError("AI 接口挂了")
    assert env.svc.tick() == 0
    assert env.calls == 1                                                # 第一次失败就停
    env.now += 60
    assert env.svc.tick() == 0 and env.calls == 1                        # 2 分钟内不再调 AI
    env.now += 61
    assert env.svc.tick() == 0 and env.calls == 2                        # 过了 2 分钟再试一次，还是失败
    errors = [m for lv, m in env.logs if lv == "error"]
    assert len(errors) == 1 and "AI 接口挂了" in errors[0]               # 同一段故障只记一条事件
    env.fail = None
    env.now += 121
    assert env.svc.tick() == 3                                           # 恢复后照常写稿
    assert env.svc.tick() == 3
    env.fail = RuntimeError("又挂了")                                    # 新的一段故障：再记一条
    env.now += 1
    assert env.svc.tick() == 0
    errors = [m for lv, m in env.logs if lv == "error"]
    assert len(errors) == 2 and "又挂了" in errors[1]


def test_interval_reserved_atomically(env):
    env.comment()
    env.comment(oid="o2")
    stale = dict(env.helper)
    env.svc._fresh = lambda h: stale                                      # 两次调用都看到「间隔已过」
    kinds = [env.svc.next_task(stale)["kind"] for _ in range(2)]
    assert kinds.count("comment") == 1
    rows = env.st.db.all(f"SELECT status FROM {env.st.db.t('blog_comments')} WHERE status = 'sending'")
    assert len(rows) == 1
    # 底层：条件更新只让一个人占到间隔
    assert env.store.reserve_gap(env.helper["id"], env.now + 500, env.now + 1000) is False
    # 领不到任何候选时间隔还原，不白白推迟
    env2 = env.new_helper(env.alice)
    b = env.store.add_blogger(env.alice["id"], env2["id"], "v2_x", "乙", NOON - 100)
    env.store.update_blogger(b, next_scan_at=NOON + 10 ** 7)
    c = env.comment(blogger=b, helper=env2, oid="x1")
    env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET status = 'sending' WHERE id = ?", (c,))
    assert env.svc.next_task(env.h(env2))["kind"] == "idle"
    assert env.h(env2)["next_comment_at"] == 0


def test_scan_jitter_never_below_floor(env):
    env.cfg["scan_minutes"] = 1
    env.store.update_blogger(env.blogger, next_scan_at=0)
    for _ in range(20):
        env.store.update_blogger(env.blogger, next_scan_at=0)
        assert env.svc.next_task(env.h())["kind"] == "scan"
        assert env.store.get_blogger(env.blogger)["next_scan_at"] - NOON >= 15 * 60


def test_late_risk_still_pauses(env):
    cid = env.comment(status="failed")
    env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET reason = ? WHERE id = ?", ("结果未确认：超时", cid))
    assert env.svc.comment_result(env.helper, cid, "risk", "操作频繁") == {"ignored": True}
    assert env.h()["paused_until"] == NOON + 86400
    assert env.status(cid)[1] == "结果未确认：超时"                        # 评论状态不变
    # 别人的评论报 risk：不暂停我
    other = env.new_helper(env.bob)
    assert env.svc.comment_result(other, cid, "risk") == {"ignored": True}
    assert env.h(other)["paused_until"] == 0


# ---- 最终审查修正 ----

def test_run_forever_survives_when_log_also_fails(env, caplog):
    import logging

    from sph_reply.db import DatabaseError
    stop = threading.Event()
    calls = []

    def boom(limit=3):
        calls.append(1)
        if len(calls) >= 3:
            stop.set()
        raise DatabaseError("数据库连不上")

    def bad_log(level, msg):
        raise DatabaseError("事件也写不进库")
    env.svc.tick = boom
    env.svc.log = bad_log
    with caplog.at_level(logging.ERROR, logger="sph_reply.blogger"):
        env.svc.run_forever(stop, interval=0)                            # 不能冲出循环
    assert len(calls) == 3
    assert "数据库连不上" in caplog.text                                 # 写不进库就退回标准 logging


def test_paused_blogger_is_not_drafted_or_dispatched(env):
    other = env.store.add_blogger(env.alice["id"], env.helper["id"], "v2_other", "老李", NOON - 100)
    env.store.update_blogger(other, next_scan_at=NOON + 10 ** 7)          # 还有一个启用的博主，就绪检查能过
    env.scan(env.video("m1"))                                            # 待写稿
    approved = env.comment(oid="a1")                                     # 已批准待发
    pending = [r["id"] for r in env.st.db.all(f"SELECT id FROM {env.st.db.t('blog_comments')} WHERE status = 'pending'")]
    env.store.update_blogger(env.blogger, enabled=0)                     # 暂停博主
    assert env.svc.tick() == 0 and env.calls == 0                        # 不写稿
    assert env.svc.next_task(env.h())["kind"] != "comment"               # 不派发
    assert env.status(approved)[0] == "approved" and env.status(pending[0])[0] == "pending"
    env.store.update_blogger(env.blogger, enabled=1)                     # 恢复后照常
    t = env.svc.next_task(env.h())
    assert t["kind"] == "comment" and t["comment_id"] == approved
    assert env.svc.tick() == 1 and env.status(pending[0])[0] == "drafted"


def test_no_drafting_while_auto_switch_off(env):
    env.scan(env.video("m1"))
    env.store.update_helper(env.helper["id"], auto_enabled=0)
    assert env.svc.tick() == 0 and env.calls == 0
    assert env.status(1)[0] == "pending"
    env.store.update_helper(env.helper["id"], auto_enabled=1)
    assert env.svc.tick() == 1 and env.status(1)[0] == "drafted"


def test_approved_comment_still_claimed_after_days_offline(env):
    # 不限发布多久：电脑离线几天，排着的评论回来照样发，后台也不会把它们标成跳过
    approved = env.comment(oid="a1")
    drafted = env.comment(oid="d1", status="drafted")
    env.now += 5 * 86400                                                  # 电脑离线了 5 天
    env.svc.tick()
    assert env.status(approved)[0] == "approved" and env.status(drafted)[0] == "drafted"
    t = env.svc.next_task(env.h())
    assert t["kind"] == "comment" and t["comment_id"] == approved


def test_old_config_key_max_video_age_is_ignored(env, tmp_path):
    # 线上旧配置文件里可能还写着 max_video_age_hours：照样能读，写着也不再限制
    assert "max_video_age_hours" not in config.DEFAULTS["blogger"]
    path = tmp_path / "config.toml"
    path.write_text("[blogger]\nmax_video_age_hours = 72\n", encoding="utf-8")
    assert config.load_config(path)["blogger"]["per_day"] == 20
    env.cfg["max_video_age_hours"] = 72
    assert env.scan(env.video("old", published=NOON - 200 * HOUR)) == {"new_videos": 1, "queued": 1}


def test_long_flagged_reason_is_cut_to_250(env):
    env.scan(env.video("m1"))
    env.reply = "很长" * 200                                              # 超长：原因里会带上完整的 AI 文本
    assert env.svc.tick() == 1
    status, reason = env.status(1)
    assert status == "flagged" and reason.startswith("评论超过") and len(reason) == 250


# ---- 小助手控制台上的「暂无任务」原因要让人看懂（真机反馈）----

def test_idle_reason_says_what_step_is_missing(env):
    env.comment()
    env.store.update_helper(env.helper["id"], page_ready=0)              # 刚重启小助手：视频号页面还没连上
    t = env.svc.next_task(env.h())
    assert t["kind"] == "idle" and t["why"] == (
        "还差一步：请在电脑微信里点开视频号，保持窗口开着（可以最小化）；小助手启动前就开着的视频号窗口要关掉重开")
    assert "未就绪" not in t["why"]


def test_idle_reason_without_hint_names_the_step(env, monkeypatch):
    steps = [{"key": "x", "ok": False, "label": "某一步", "hint": ""}]
    monkeypatch.setattr(env.svc, "readiness", lambda helper, online=None, bloggers=None:
                        {"auto_enabled": True, "ready": False, "steps": steps})
    assert env.svc.next_task(env.h())["why"] == "某一步：还没好"


def test_idle_reason_counts_the_queue_and_says_when_the_next_one_goes(env):
    env.comment(oid="a1")
    env.comment(oid="a2")
    env.store.update_helper(env.helper["id"], next_comment_at=NOON + 300)     # 14:05
    t = env.svc.next_task(env.h())
    assert t["kind"] == "idle" and t["why"] == "有 2 条评论排队，下一条约 14:05 发"
    env.store.update_helper(env.helper["id"], next_comment_at=NOON + 12 * HOUR)   # 第二天 02:00
    assert env.svc.next_task(env.h())["why"] == "有 2 条评论排队，下一条约明天 02:00 发"
    env.store.update_helper(env.helper["id"], next_comment_at=0)
    env.now = at(23)                                                     # 没有静默时段，深夜也照发
    assert env.svc.next_task(env.h())["kind"] == "comment"


def test_idle_reason_when_nothing_to_do_says_next_scan(env):
    # 这里的平台不读视频（没有素材目录和看图的 AI）、小助手也没声明能力：不说「视频都读完了」（审查 M-13），
    # 只说下次什么时候看主页。会读视频时的说法见 test_blogger_progress
    env.store.update_blogger(env.blogger, next_scan_at=NOON + 45 * 60)   # 14:45
    t = env.svc.next_task(env.h())
    assert t["kind"] == "idle" and t["why"] == "下次看博主主页约 14:45"
