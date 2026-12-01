"""立即发送、限额新上限、评论博主没有静默时段、主页旧视频评论多少条（backlog）。

服务层和数据层；假时钟、random.Random(0)、不连网。网页接口的部分在 test_web_m11.py。
backlog 的规则照 .superpowers/sdd/2026-11-13-video-aware-comments/scan-backlog-contract.md「规则（平台）」。
"""
import sqlite3

import pytest

from sph_reply import limiter
from sph_reply.blogger_service import (BACKLOG_ALL, H8_DAY_HINT, OLD_HELPER_DAY_HINT, SCAN_ALL, SCAN_PAGE,
                                       SEND_NOW_GAP, SEND_NOW_POLL, BloggerService)
from sph_reply.blogger_store import BloggerStore
from sph_reply.service import UNCONFIRMED
from sph_reply.store import Storage
from test_blogger_tasks import HOUR, NOON, Env, at, cheap_scrypt  # noqa: F401  (cheap_scrypt 是 fixture)
from test_engine_speed import SqlLog

ADDED = NOON - 100                      # Env 里博主添加的时间


@pytest.fixture
def env():
    e = Env()
    yield e
    e.st.close()


def sent(env, oid, ago):
    """一条 ago 秒前已发出的评论。"""
    cid = env.comment(status="sent", oid=oid)
    env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET sent_at = ? WHERE id = ?", (env.now - ago, cid))
    return cid


def blogger(env):
    return env.store.get_blogger(env.blogger)


def stored(env):
    return [r["object_id"] for r in env.st.db.all(f"SELECT object_id FROM {env.st.db.t('blog_videos')} ORDER BY id")]


def old_video(env, oid, hours):
    """添加博主之前 hours 小时发布的视频（旧视频）。"""
    return env.video(oid, published=ADDED - int(hours * HOUR))


# ---- 立即发送：派任务 ----

def test_send_now_goes_first_ignoring_gap_and_hourly_cap(env):
    a = env.comment(oid="a")
    b = env.comment(oid="b")
    env.store.update_helper(env.helper["id"], next_comment_at=NOON + 3000)      # 普通排队还要等 50 分钟
    for i in range(6):
        sent(env, f"s{i}", 600)                                                  # 这一小时已发满 6 条（每小时上限）
    assert env.svc.next_task(env.h())["kind"] == "idle"
    assert env.store.request_send_now(b, env.now) is True
    assert env.store.request_send_now(b, env.now) is False                       # 已经要求过：不重复改
    t = env.svc.next_task(env.h())
    assert t["kind"] == "comment" and t["comment_id"] == b                       # 不等间隔、不看每小时上限
    row = env.store.get_comment(b)
    assert row["status"] == "sending" and row["send_now_at"] == 0                # 领走时把要求清掉
    assert env.h()["next_comment_at"] == NOON + 3001                             # 普通排队的时间不提前
    assert env.svc.next_task(env.h())["kind"] == "idle" and env.status(a)[0] == "approved"


def test_send_now_chain_keeps_20_seconds_apart_and_skips_other_work(env):
    ids = [env.comment(oid=f"q{i}") for i in range(3)]
    assert env.store.request_send_now_all(env.alice["id"], env.now) == 3
    env.store.update_blogger(env.blogger, next_scan_at=0)                        # 主页也到期了
    t = env.svc.next_task(env.h())
    assert t["kind"] == "comment" and t["comment_id"] == ids[0]                  # 同时要求的：照原来的顺序
    assert env.svc.comment_result(env.helper, ids[0], "sent") == {"status": "sent"}
    env.now += 5
    t = env.svc.next_task(env.h())
    # 离上一条不到 20 秒：等到点再来，这期间不派看主页（会占小助手几十秒）
    assert t["kind"] == "idle" and t["wait"] <= SEND_NOW_GAP and t["why"] == "有 2 条评论排队，下一条约 14:00 发"
    env.now = NOON + SEND_NOW_GAP
    t = env.svc.next_task(env.h())
    assert t["kind"] == "comment" and t["comment_id"] == ids[1]


def test_send_now_still_obeys_daily_cap(env):
    env.store.update_helper(env.helper["id"], per_day=3)
    for i in range(3):
        sent(env, f"s{i}", 2 * HOUR)
    cid = env.comment(oid="x")
    env.store.request_send_now(cid, env.now)
    t = env.svc.next_task(env.h())
    assert t["kind"] == "idle" and t["why"] == "有 1 条评论排队，已达每日上限 3 条"
    assert env.status(cid)[0] == "approved" and env.store.get_comment(cid)["send_now_at"] == NOON


def test_send_now_needs_blogger_on_and_computer_ready(env):
    cid = env.comment()
    env.store.request_send_now(cid, env.now)
    env.store.update_blogger(env.blogger, enabled=0)                              # 博主暂停
    assert env.svc.next_task(env.h())["kind"] != "comment"
    env.store.update_blogger(env.blogger, enabled=1)
    env.store.update_helper(env.helper["id"], paused_until=env.now + 600, pause_reason="风控")
    assert env.svc.next_task(env.h())["kind"] == "idle"                          # 电脑暂停
    env.store.update_helper(env.helper["id"], paused_until=0, auto_enabled=0)
    assert env.svc.next_task(env.h())["kind"] == "idle"                          # 总开关关着
    env.store.update_helper(env.helper["id"], auto_enabled=1, page_ready=0)
    assert env.svc.next_task(env.h())["kind"] == "idle"                          # 环境没就绪
    env.store.update_helper(env.helper["id"], page_ready=1)
    assert env.svc.next_task(env.h())["comment_id"] == cid


def test_idle_wait_is_short_while_comments_queue(env):
    """有评论排队时小助手空闲最多等 20 秒：点了「立即发送」约 20 秒内就会被领走。"""
    env.comment()
    env.store.update_helper(env.helper["id"], next_comment_at=NOON + 3000)
    t = env.svc.next_task(env.h())
    assert t["kind"] == "idle" and t["wait"] <= SEND_NOW_POLL == 20
    env.st.db.execute(f"DELETE FROM {env.st.db.t('blog_comments')}")
    assert env.svc.next_task(env.h())["wait"] > SEND_NOW_POLL                    # 没有排队的：照旧等久一点


def test_swap_gap_only_changes_the_value_it_read(env):
    hid = env.helper["id"]
    env.store.update_helper(hid, next_comment_at=NOON + 100)
    assert env.store.swap_gap(hid, NOON + 100, NOON + 300) is True
    assert env.store.swap_gap(hid, NOON + 100, NOON + 301) is False             # 读到旧值的另一个轮询改不到
    assert env.h()["next_comment_at"] == NOON + 300


def test_claim_slot_is_one_conditional_update(env):
    """领评论先占「上次领取时间」：离上次至少 20 秒才占得到（条件在同一句 UPDATE 里）；没领到时还原。"""
    hid = env.helper["id"]
    assert env.store.take_claim_slot(hid, NOON, SEND_NOW_GAP) is True
    assert env.store.take_claim_slot(hid, NOON + 19, SEND_NOW_GAP) is False
    assert env.h()["last_claim_at"] == NOON
    assert env.store.free_claim_slot(hid, NOON + 5, 0) == 0                     # 不是我占的那个值：不动
    assert env.store.free_claim_slot(hid, NOON, 0) == 1 and env.h()["last_claim_at"] == 0
    assert env.store.take_claim_slot(hid, NOON + 1, SEND_NOW_GAP) is True
    assert env.store.take_claim_slot(hid, NOON + 21, SEND_NOW_GAP) is True


@pytest.mark.parametrize("gap_min, floor", [(None, 20), (5, 5)])
@pytest.mark.parametrize("first_urgent", [True, False])
def test_interleaved_polls_cannot_beat_the_send_now_floor(env, first_urgent, gap_min, floor):
    """MB-1：同一台电脑两次轮询交错——A 已经占位、还没领评论时，B 完整跑一次 next_task（B 的 sent_times
    还看不到 A 要领的那条）。B 要的是立即发送，只看硬下限（min(20, 最短间隔)）：靠 take_claim_slot 的条件更新挡住，
    B 只能等。A 是立即发送或普通排队都一样。：最短间隔设成 5 秒时下限也是 5 秒。"""
    if gap_min is not None:
        env.store.update_helper(env.helper["id"], gap_min_sec=gap_min, gap_max_sec=gap_min)
    a, b = env.comment(oid="a"), env.comment(oid="b")
    if first_urgent:
        env.store.request_send_now(a, env.now)
    real = env.store.claim_comment
    got, started = {}, []

    def claim(cid, hid, now, *who):                                              # who：发的微信
        if not started:                                                          # 只在 A 领第一条之前插一次
            started.append(cid)
            env.store.request_send_now(b, env.now)
            got["B"] = env.svc.next_task(env.h())
        return real(cid, hid, now, *who)

    env.store.claim_comment = claim
    got["A"] = env.svc.next_task(env.h())
    assert got["A"]["kind"] == "comment" and got["A"]["comment_id"] == a
    assert got["B"]["kind"] == "idle" and 0 < got["B"]["wait"] <= max(floor, 15)  # 同一秒没领到第二条（空闲最短等 15 秒）
    assert (env.status(a)[0], env.status(b)[0]) == ("sending", "approved")
    env.store.claim_comment = real
    env.now += floor - 1
    assert env.svc.next_task(env.h())["kind"] == "idle"
    env.now += 1                                                                 # 满下限：立即发送的那条领走
    t = env.svc.next_task(env.h())
    assert t["kind"] == "comment" and t["comment_id"] == b


def test_zero_gap_queue_hands_out_two_comments_in_the_same_second(env):
    """Minor-3：最短 = 最长 = 0 时普通排队同一秒能连领两条（小助手串行轮询：领一条、报结果、再来领）。"""
    env.store.update_helper(env.helper["id"], gap_min_sec=0, gap_max_sec=0, per_hour=10, per_day=10,
                            version="20261116-h9")
    a, b = env.comment(oid="a"), env.comment(oid="b")
    first = env.svc.next_task(env.h())
    assert first["kind"] == "comment"
    assert env.svc.comment_result(env.helper, first["comment_id"], "sent") == {"status": "sent"}
    second = env.svc.next_task(env.h())                                          # 同一秒
    assert second["kind"] == "comment" and {first["comment_id"], second["comment_id"]} == {a, b}


@pytest.mark.parametrize("gap_min, floor", [(180, 20), (20, 20), (19, 19), (5, 5), (0, 0)])
def test_send_now_floor_is_min_of_20_and_min_gap(env, gap_min, floor):
    """立即发送两条之间至少隔 min(20, 这台电脑的最短间隔) 秒；设 0 就是 0。"""
    env.store.update_helper(env.helper["id"], gap_min_sec=gap_min, gap_max_sec=max(gap_min, 600))
    assert env.svc.send_now_gap(env.h()) == floor == min(SEND_NOW_GAP, gap_min)
    ids = [env.comment(oid=f"q{i}") for i in range(2)]
    assert env.store.request_send_now_all(env.alice["id"], env.now) == 2
    assert env.svc.next_task(env.h())["comment_id"] == ids[0]
    assert env.svc.comment_result(env.helper, ids[0], "sent") == {"status": "sent"}
    if floor:
        env.now += floor - 1
        assert env.svc.next_task(env.h())["kind"] == "idle"                      # 还差 1 秒
        env.now += 1
    t = env.svc.next_task(env.h())
    assert t["kind"] == "comment" and t["comment_id"] == ids[1]                  # 满下限（0 就是同一秒）就能领第二条


def test_lost_slot_frees_nothing_and_waits(env):
    """另一个轮询刚领走一条（上次领取时间就是现在）：这次占不到位，空闲等到满 20 秒，评论和间隔都不动。"""
    cid = env.comment()
    env.store.request_send_now(cid, env.now)
    env.store.update_helper(env.helper["id"], last_claim_at=env.now - 5, next_comment_at=NOON + 3000)
    t = env.svc.next_task(env.h())
    assert t["kind"] == "idle" and t["wait"] == SEND_NOW_GAP - 5
    h = env.h()
    assert (h["last_claim_at"], h["next_comment_at"]) == (env.now - 5, NOON + 3000)
    assert env.status(cid)[0] == "approved" and env.store.get_comment(cid)["send_now_at"] == NOON


def test_release_and_claim_clear_send_now(env):
    cid = env.comment()
    env.store.request_send_now(cid, env.now)
    assert env.store.release_approved(env.helper["id"], "电脑已移除") == 1
    row = env.store.get_comment(cid)
    assert row["status"] == "drafted" and row["send_now_at"] == 0
    assert env.store.request_send_now(cid, env.now) is False                     # 不是 approved：改不到


def test_send_now_all_only_touches_own_approved(env):
    bob_helper = env.new_helper(env.bob)
    bob_blogger = env.store.add_blogger(env.bob["id"], bob_helper["id"], "v2_b", "乙", ADDED)
    mine = env.comment(oid="m")
    drafted = env.comment(status="drafted", oid="d")
    theirs = env.comment(oid="t", blogger=bob_blogger, helper=bob_helper, owner=env.bob)
    assert env.store.request_send_now_all(env.alice["id"], env.now) == 1
    assert env.store.request_send_now_all(env.alice["id"], env.now + 1) == 0      # 已经要求过的不重复
    assert env.store.get_comment(mine)["send_now_at"] == NOON
    assert env.store.get_comment(drafted)["send_now_at"] == 0 and env.store.get_comment(theirs)["send_now_at"] == 0
    assert env.store.request_send_now_all(None, env.now) == 1                    # 管理员：所有人的


def test_send_now_all_with_ids_only_marks_those(env):
    """页面只传现在发得了的那几条（MU-1）：只在这些里挑，仍按名下范围、只标 approved 且没要求过的。"""
    bob_helper = env.new_helper(env.bob)
    bob_blogger = env.store.add_blogger(env.bob["id"], bob_helper["id"], "v2_b", "乙", ADDED)
    a, b, c = (env.comment(oid=o) for o in ("a", "b", "c"))
    drafted = env.comment(status="drafted", oid="d")
    theirs = env.comment(oid="t", blogger=bob_blogger, helper=bob_helper, owner=env.bob)
    assert env.store.request_send_now_all(env.alice["id"], env.now, []) == 0
    assert env.store.request_send_now_all(env.alice["id"], env.now, [a, b, b, drafted, theirs]) == 2
    marked = {x: env.store.get_comment(x)["send_now_at"] for x in (a, b, c, drafted, theirs)}
    assert marked == {a: NOON, b: NOON, c: 0, drafted: 0, theirs: 0}
    assert env.store.request_send_now_all(None, env.now, [theirs]) == 1           # 管理员：别人的也能标


def test_recent_send_counts_one_query_same_rule_as_sent_times(env):
    for i in range(3):
        sent(env, f"s{i}", 600)
    sent(env, "old", 2 * 86400)                                                  # 超过 24 小时：不算
    sending = env.comment(status="sending", oid="snd")
    env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET claimed_at = ? WHERE id = ?", (env.now, sending))
    log = SqlLog(env.st.db)
    counts = env.store.recent_send_counts(env.alice["id"], env.now - 86400, UNCONFIRMED)
    assert len(log.sql) == 1
    hid = env.helper["id"]
    assert counts == {hid: 4} == {hid: len(env.store.sent_times(hid, env.now - 86400, UNCONFIRMED))}
    assert env.store.recent_send_counts(env.bob["id"], env.now - 86400, UNCONFIRMED) == {}


# ---- 限额和静默时段 ----

def test_blogger_line_and_reply_limiter_both_have_no_quiet_hours(env):
    """评论博主没有静默时段（库里的 quiet_start / quiet_end 还是默认 22 / 8，不读）；
     起自己视频号回复的 limiter.check 也没有静默时段了：旧设置里传了也照样放行。"""
    h = env.h()
    assert (h["quiet_start"], h["quiet_end"]) == (22, 8)
    assert "quiet_start" not in env.svc.limits(h)
    cid = env.comment()
    env.now = at(3)                                                              # 半夜 3 点
    t = env.svc.next_task(env.h())
    assert t["kind"] == "comment" and t["comment_id"] == cid
    ok, why = limiter.check(at(3), [], {"per_day": 100, "per_hour": 20, "quiet_start": 22, "quiet_end": 8})
    assert ok is True and why == ""


def test_stored_limits_are_used_as_they_are(env):
    """库里的值照原样用（不再夹到 100 / 60 / 20 / 600）；最长间隔比最短短的旧数据按最短算。"""
    env.store.update_helper(env.helper["id"], gap_min_sec=900, gap_max_sec=86400)
    lim = env.svc.limits(env.h())
    assert (lim["gap_min_sec"], lim["gap_max_sec"]) == (900, 86400)
    env.store.update_helper(env.helper["id"], gap_min_sec=5, gap_max_sec=7, per_day=999, per_hour=999)
    lim = env.svc.limits(env.h())
    assert (lim["per_day"], lim["per_hour"], lim["gap_min_sec"], lim["gap_max_sec"]) == (999, 999, 5, 7)
    env.store.update_helper(env.helper["id"], gap_min_sec=0, gap_max_sec=0)
    lim = env.svc.limits(env.h())
    assert (lim["gap_min_sec"], lim["gap_max_sec"]) == (0, 0)
    env.store.update_helper(env.helper["id"], gap_min_sec=300, gap_max_sec=100)
    assert env.svc.limits(env.h())["gap_max_sec"] == 300


def test_big_limits_really_drive_dispatch(env):
    """每天 500、每小时 120、最短 0、最长 3600 保存后真的按这个值派评论（新版小助手 h9）。"""
    env.store.update_helper(env.helper["id"], per_day=500, per_hour=120, gap_min_sec=0, gap_max_sec=3600,
                            version="20261116-h9")
    for i in range(118):
        sent(env, f"s{i}", 600)                                                  # 这一小时已发 118 条：还能发 2 条
    env.comment(oid="x")
    env.comment(oid="y")
    env.comment(oid="z")
    assert env.svc.next_task(env.h())["kind"] == "comment"                       # 第 119 条
    gap = env.h()["next_comment_at"] - NOON
    assert 0 <= gap <= 3600
    env.store.update_helper(env.helper["id"], next_comment_at=0)
    env.now += 1
    assert env.svc.next_task(env.h())["kind"] == "comment"                       # 第 120 条
    env.store.update_helper(env.helper["id"], next_comment_at=0)
    env.now += 1
    t = env.svc.next_task(env.h())
    assert t["kind"] == "idle" and "每小时" in t["why"]                            # 满 120 条才挡


# ---- 主页上已有的视频（backlog） ----

def test_new_blogger_defaults_and_scan_size():
    assert BloggerService.scan_size({"backlog": 20, "backlog_done": 0}) == 35            # 20 + 15
    assert BloggerService.scan_size({"backlog": 500, "backlog_done": 0}) == 515
    assert BloggerService.scan_size({"backlog": BACKLOG_ALL, "backlog_done": 0}) == SCAN_ALL == 1000
    assert BloggerService.scan_size({"backlog": 20, "backlog_done": 1}) == SCAN_PAGE == 15
    assert BloggerService.scan_size({"backlog": BACKLOG_ALL, "backlog_done": 1}) == 15


def test_blogger_defaults(env):
    b = blogger(env)
    assert (b["backlog"], b["backlog_done"]) == (20, 0)
    other = env.store.add_blogger(env.alice["id"], env.helper["id"], "v2_x", "全", ADDED, backlog=BACKLOG_ALL)
    assert (env.store.get_blogger(other)["backlog"], env.store.get_blogger(other)["backlog_done"]) == (-1, 0)


def test_scan_task_max_videos_follows_backlog(env):
    env.store.update_blogger(env.blogger, next_scan_at=0)
    assert env.svc.next_task(env.h())["max_videos"] == 35
    env.store.update_blogger(env.blogger, next_scan_at=0, backlog=BACKLOG_ALL)
    assert env.svc.next_task(env.h())["max_videos"] == 1000
    env.store.update_blogger(env.blogger, next_scan_at=0, backlog_done=1)
    assert env.svc.next_task(env.h())["max_videos"] == 15


def test_old_videos_limited_to_backlog_new_ones_always_queued(env):
    env.store.update_blogger(env.blogger, backlog=3)
    new = [env.video(f"n{i}", published=NOON - 10 - i) for i in range(2)]           # 添加之后发的
    old = [old_video(env, f"o{i}", i + 1) for i in range(5)]                        # 之前发的，新的在前
    assert env.scan(*new, *old) == {"new_videos": 5, "queued": 5}                    # 2 条新的 + 最近 3 条旧的
    assert stored(env) == ["n0", "n1", "o0", "o1", "o2"]                             # o3、o4 跳过、不入库
    assert blogger(env)["backlog_done"] == 1
    # 补够之后：旧视频还是不入库，新视频照样入库、排队
    assert env.scan(old_video(env, "o3", 4), env.video("n9", published=NOON - 1)) == {"new_videos": 1, "queued": 1}
    assert stored(env)[-1] == "n9"


def deep(env, *videos):
    """新小助手（h8）的上报：带 reached_end（这里是 false，没翻到底）。env.scan 是旧小助手的上报，不带这一项。"""
    return env.svc.scan_result(env.helper, env.blogger, ok=True, videos=list(videos), reached_end=False)


def test_backlog_counts_across_scans_for_old_helpers(env):
    """旧小助手不认识 max_videos、只报第一页，也不报 reached_end：分几次补，补够了照样记补完，不报错。"""
    env.store.update_blogger(env.blogger, backlog=4)
    old = [old_video(env, f"o{i}", i + 1) for i in range(6)]
    assert env.scan(*old[:2]) == {"new_videos": 2, "queued": 2}
    assert blogger(env)["backlog_done"] == 0                                         # 还差 2 条：下次接着补
    assert env.scan(*old) == {"new_videos": 2, "queued": 2}                          # 已有的跳过，再补 2 条
    assert stored(env) == ["o0", "o1", "o2", "o3"] and blogger(env)["backlog_done"] == 1


def test_old_helper_first_page_twice_does_not_finish_backlog(env):
    """h7 式上报（没有 reached_end、只有第一页）连续两次，读到的旧视频都一样，backlog_done 仍是 0
    （等换了新小助手往后翻再补）；只有补够 backlog 才记补完。"""
    env.store.update_blogger(env.blogger, backlog=50)
    page = [old_video(env, f"o{i}", i + 1) for i in range(15)]
    env.store.update_blogger(env.blogger, next_scan_at=env.now + 3600)              # 和派出去的扫描一样推后了
    assert env.scan(*page) == {"new_videos": 15, "queued": 15}
    assert blogger(env)["backlog_done"] == 0
    assert env.scan(*page) == {"new_videos": 0, "queued": 0}                        # 第二次：一条旧视频都没新入库
    b = blogger(env)
    assert b["backlog_done"] == 0 and BloggerService.scan_size(b) == 65            # 照旧按 backlog + 15 派
    assert deep(env, *page) == {"new_videos": 0, "queued": 0}                       # 换成新小助手、真深翻过了才算补完
    assert blogger(env)["backlog_done"] == 1


def test_reached_end_finishes_backlog_even_when_short(env):
    old = [old_video(env, f"o{i}", i + 1) for i in range(3)]
    r = env.svc.scan_result(env.helper, env.blogger, ok=True, videos=old, reached_end=True)
    assert r == {"new_videos": 3, "queued": 3}
    b = blogger(env)
    assert b["backlog_done"] == 1 and BloggerService.scan_size(b) == SCAN_PAGE


def test_backlog_all_takes_every_old_video_until_reached_end(env):
    env.store.update_blogger(env.blogger, backlog=BACKLOG_ALL)
    old = [old_video(env, f"o{i}", (i + 1) / 60) for i in range(30)]
    assert env.scan(*old) == {"new_videos": 30, "queued": 30}
    assert blogger(env)["backlog_done"] == 0                                         # 「全部」只有翻到底才算补完
    env.svc.scan_result(env.helper, env.blogger, ok=True, videos=old, reached_end=True)
    assert blogger(env)["backlog_done"] == 1


def test_backlog_done_when_a_deep_scan_finds_no_new_old_video(env):
    """控制器裁决：小助手一次最多翻 70 页 / 120 秒（约 900 条），视频极多的博主选「全部」时 reached_end 一直是
    false。还在补的扫描（max_videos > 15）上报 ok、没翻到底，而读到的旧视频全是以前已经入库的，也记补完。"""
    env.store.update_blogger(env.blogger, backlog=BACKLOG_ALL)
    first = [old_video(env, f"o{i}", (i + 1) / 60) for i in range(30)]               # 第一次读到 30 条旧视频
    r = env.svc.scan_result(env.helper, env.blogger, ok=True, videos=first, reached_end=False)
    assert r == {"new_videos": 30, "queued": 30} and blogger(env)["backlog_done"] == 0
    # 下一次还是只读到这 30 条（翻不了更深），外加一条博主新发的：旧视频一条没新入库 → 补完
    fresh = env.video("n1", published=NOON - 5)
    r = env.svc.scan_result(env.helper, env.blogger, ok=True, videos=[fresh, *first], reached_end=False)
    assert r == {"new_videos": 1, "queued": 1}
    b = blogger(env)
    assert b["backlog_done"] == 1 and BloggerService.scan_size(b) == SCAN_PAGE       # 以后只看第一页找新视频


def test_failed_scan_does_not_finish_backlog(env):
    old = [old_video(env, f"o{i}", i + 1) for i in range(3)]
    env.scan(*old)
    env.svc.scan_result(env.helper, env.blogger, ok=False, videos=[], error="页面没打开")
    env.svc.scan_result(env.helper, env.blogger, ok=False, videos=[], risk=True)
    assert blogger(env)["backlog_done"] == 0                                         # 没看成：不算补不出


def test_late_scan_from_before_a_backlog_change_does_not_finish_it(env):
    """使用者改了 backlog（backlog_done 回 0、next_scan_at 改成现在）之前派出的扫描晚到了：读到的旧视频全已入库，
    也不能拿它把新设置记成补完；改完之后派出的扫描才算。"""
    old = [old_video(env, f"o{i}", i + 1) for i in range(3)]
    env.scan(*old)
    env.store.update_blogger(env.blogger, backlog_done=1)
    env.store.update_blogger(env.blogger, backlog=100, backlog_done=0, next_scan_at=env.now)   # 网页上改了设置
    env.now += 30
    assert deep(env, *old[:1]) == {"new_videos": 0, "queued": 0}                     # 改设置前派的、只读了第一页
    assert blogger(env)["backlog_done"] == 0
    t = env.svc.next_task(env.h())                                                   # 按新设置派出去
    assert t["kind"] == "scan" and t["max_videos"] == 115
    assert deep(env, *old) == {"new_videos": 0, "queued": 0}                         # 主页上确实只有这 3 条旧的
    assert blogger(env)["backlog_done"] == 1


def test_unknown_publish_time_counts_as_new(env):
    env.store.update_blogger(env.blogger, backlog=1)
    old = [old_video(env, f"o{i}", i + 1) for i in range(3)]
    unknown = [env.video(f"u{i}", published=0) for i in range(3)]
    assert env.scan(*old, *unknown) == {"new_videos": 4, "queued": 4}                # 1 条旧的 + 3 条不知道时间的
    assert sorted(stored(env)) == ["o0", "u0", "u1", "u2"]                 #按发布时间处理：不知道时间的先入库


def test_existing_blogger_with_many_old_videos_gets_no_more(env):
    """之前已经入库很多旧视频的博主：升级后 backlog 20、已有 25 条旧视频，不再补旧的，这次扫描就记补完。"""
    for i in range(25):
        env.store.add_video(env.blogger, f"pre{i}", NOON - 200, "", "", ADDED - (i + 1) * 60)
    assert env.scan(old_video(env, "o-x", 100)) == {"new_videos": 0, "queued": 0}
    assert blogger(env)["backlog_done"] == 1


def test_finish_backlog_only_for_the_setting_it_scanned_with(env):
    env.store.update_blogger(env.blogger, backlog=5)                                 # 扫描期间使用者改成了 5
    assert env.store.finish_backlog(env.blogger, 20) == 0
    assert env.store.finish_backlog(env.blogger, 5) == 1
    assert env.store.finish_backlog(env.blogger, 5) == 0


def test_big_scan_looks_up_known_videos_in_batches(env):
    """一次最多上报 1000 条：已入库的视频每 200 个一句 IN 查询，不按条查库。"""
    env.store.update_blogger(env.blogger, backlog=BACKLOG_ALL)
    videos = [env.video(f"v{i}", published=NOON - 10) for i in range(450)]
    log = SqlLog(env.st.db)
    assert env.scan(*videos) == {"new_videos": 450, "queued": 450}
    # 新入库的视频不再逐条先查有没有评论（MB-3）：每条只有插视频、插评论两句
    assert not any("FROM blog_comments WHERE video_id" in s for s in log.sql)
    assert len(log.sql) <= 2 * 450 + 8
    log.clear()
    assert env.scan(*videos) == {"new_videos": 0, "queued": 0}
    lookups = [s for s in log.sql if "object_id IN (" in s]
    assert len(lookups) == 3 and len(log.sql) <= 6                                   # 3 句 IN + 少量固定的几句


def test_sqlite_upgrade_adds_columns_with_defaults(tmp_path):
    """线上已有的表：补 send_now_at、backlog、backlog_done、last_claim_at，已有的博主得到 backlog 20、backlog_done 0。"""
    p = tmp_path / "old.db"
    st = Storage.sqlite(p)
    store = BloggerStore(st.db)
    bid = store.add_blogger(1, 1, "v2_old", "旧博主", NOON)
    st.close()
    con = sqlite3.connect(p)
    con.execute("ALTER TABLE bloggers DROP COLUMN backlog")
    con.execute("ALTER TABLE bloggers DROP COLUMN backlog_done")
    con.execute("ALTER TABLE blog_comments DROP COLUMN send_now_at")
    con.execute("ALTER TABLE helpers DROP COLUMN last_claim_at")
    con.commit()
    con.close()
    st = Storage.sqlite(p)
    try:
        b = BloggerStore(st.db).get_blogger(bid)
        assert (b["backlog"], b["backlog_done"]) == (20, 0)
        cols = {r["name"] for r in st.db.all("PRAGMA table_info(blog_comments)")}
        assert "send_now_at" in cols
        assert "last_claim_at" in {r["name"] for r in st.db.all("PRAGMA table_info(helpers)")}
    finally:
        st.close()


# ---- 旧版小助手的每天上限（h7 本机最多 50 条） ----

def wipe(env):
    env.st.db.execute(f"DELETE FROM {env.st.db.t('blog_comments')}")
    env.st.db.execute(f"DELETE FROM {env.st.db.t('blog_videos')}")


def _sent_n(env, n, ago=2 * HOUR):
    for i in range(n):
        sent(env, f"day{i}", ago)


@pytest.mark.parametrize("version", ["20261115-h7", "0.1.0", ""])
def test_old_helper_sends_at_most_50_a_day(env, version):
    """小助手版本低于 20261116-h8（或没报版本）：实际每天上限 min(设置值, 50)，立即发送也一样。"""
    env.store.update_helper(env.helper["id"], per_day=100, version=version)
    _sent_n(env, 50)
    cid = env.comment(oid="x")
    env.store.request_send_now(cid, env.now)
    t = env.svc.next_task(env.h())
    assert t["kind"] == "idle" and t["why"] == f"有 1 条评论排队，{OLD_HELPER_DAY_HINT}"
    assert OLD_HELPER_DAY_HINT == "这台电脑的小助手是旧版，每天最多 50 条，换新版小助手后不受这个限制"
    assert env.svc.limits(env.h())["per_day"] == 100                             # 页面上的设置值不变
    env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET send_now_at = 0 WHERE id = ?", (cid,))
    assert env.svc.next_task(env.h())["why"] == f"有 1 条评论排队，{OLD_HELPER_DAY_HINT}"   # 普通排队也一样


def test_h8_helper_is_capped_at_100_a_day(env):
    """h8 本机每天最多 100 条：设置 300、发满 100 条就挡住，说明是 h8 版；不到 100 条照发。"""
    env.store.update_helper(env.helper["id"], per_day=300, version="20261116-h8")
    _sent_n(env, 99)
    cid = env.comment(oid="x")
    env.store.request_send_now(cid, env.now)
    assert env.svc.next_task(env.h())["comment_id"] == cid                       # 第 100 条还能领
    env.now += 30
    cid2 = env.comment(oid="y")
    env.store.request_send_now(cid2, env.now)
    t = env.svc.next_task(env.h())
    assert t["kind"] == "idle" and t["why"] == f"有 1 条评论排队，{H8_DAY_HINT}"
    assert H8_DAY_HINT == "这台电脑的小助手是 h8 版，每天最多 100 条，换新版小助手后不受这个限制"
    assert env.svc.limits(env.h())["per_day"] == 300


def test_h9_helper_has_no_daily_cap_beyond_the_setting(env):
    """h9 及以上：每天上限就是设置值；设 300 能领到第 101 条，满 300 条才挡，说法是普通的「已达每日上限」。"""
    for version in ("20261116-h9", "20261117-h1"):
        env.now += 30                                                            # 离上一次领取远一点
        env.store.update_helper(env.helper["id"], per_day=300, version=version)
        wipe(env)
        _sent_n(env, 100)
        cid = env.comment(oid="x")
        env.store.request_send_now(cid, env.now)
        t = env.svc.next_task(env.h())
        assert t["kind"] == "comment" and t["comment_id"] == cid, version        # 第 101 条
    wipe(env)
    _sent_n(env, 300)
    cid = env.comment(oid="z")
    env.store.request_send_now(cid, env.now)
    assert env.svc.next_task(env.h())["why"] == "有 1 条评论排队，已达每日上限 300 条"


def test_new_helper_gets_the_full_daily_cap(env):
    env.store.update_helper(env.helper["id"], per_day=100, version="20261116-h8")
    _sent_n(env, 50)
    cid = env.comment(oid="x")
    env.store.request_send_now(cid, env.now)
    t = env.svc.next_task(env.h())
    assert t["kind"] == "comment" and t["comment_id"] == cid


def test_old_helper_under_50_uses_its_own_setting(env):
    """设置值本来就不到 50：旧版小助手照设置值挡，说法还是「每天上限」那句。"""
    env.store.update_helper(env.helper["id"], per_day=30, version="20261115-h7")
    _sent_n(env, 30)
    cid = env.comment(oid="x")
    env.store.request_send_now(cid, env.now)
    assert env.svc.next_task(env.h())["why"] == "有 1 条评论排队，已达每日上限 30 条"
