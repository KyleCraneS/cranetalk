import random
import time

import pytest

from sph_reply import service
from sph_reply.client import AuthExpired, ChannelsError
from sph_reply.config import load_config
from sph_reply.demo import DemoClient
from sph_reply.service import ActionError
from sph_reply.store import Store

NOON = int(time.mktime((2026, 11, 11, 12, 0, 0, 0, 0, -1)))
DRAFT_ZERO = {"drafted": 0, "scheduled": 0, "flagged": 0, "skipped": 0, "waiting": 0, "errors": 0}


def cfg(mode="review", **reply):
    c = load_config()
    c["reply"].update(mode=mode, fallback_templates=["谢谢"], **reply)
    c["limits"].update(min_delay_sec=0, max_delay_sec=0)
    c["sync"]["max_comment_age_days"] = 7       # 演示数据里有更早的评论：这些测试要的是「只回最近 7 天」
    return c


def synced(mode="review", **reply):
    """演示数据同步后：1001、1003 待回复，其余四条被忽略。"""
    client, store, c = DemoClient(NOON), Store(), cfg(mode, **reply)
    service.sync(client, store, c, now=NOON)
    return client, store, c


def add_pending(store, cid, content="拍得不错呀", **kw):
    store.add(comment_id=cid, export_id="e", video_title="t", nickname="n", content=content, created_at=NOON,
              status="pending", reason="", raw={"commentId": cid}, seen_at=NOON, **kw)


# ---- 演示数据 ----

def test_demo_history_gives_the_dashboard_two_weeks_of_data():
    from sph_reply.demo import seed_history
    store = Store()
    n = seed_history(store, NOON)
    assert n >= 100 and len(store.all()) == n
    stats = store.stats(NOON, days=14)
    assert sum(1 for d in stats["days"] if d["new"]) >= 12
    assert sum(d["auto"] for d in stats["days"]) > sum(d["manual"] for d in stats["days"]) > 0
    summary = store.summary(NOON)
    assert summary["status"]["sent"] > 50 and summary["status"]["flagged"] >= 3 and summary["leads"] >= 5
    assert all(r["created_at"] <= NOON and (r["sent_at"] or 0) <= NOON for r in store.all())
    assert len(store.posts()) == 3
    assert seed_history(store, NOON) == 0       # 已经有评论就不再灌


# ---- 同步 ----

def test_sync_records_posts_threads_and_leads():
    client, store, c = DemoClient(NOON), Store(), cfg()
    c["leads"]["intent_keywords"] = ["多少钱"]
    r = service.sync(client, store, c, now=NOON)
    assert r == {"posts": 3, "fetched": 2, "new": 6, "pending": 2, "skipped": 4, "flagged": 0, "closed": 0, "revived": 0,
                 "leads": 1} | {"bad": 0, "failed": [], "error": "", "error_code": None}
    d = store.comment_dict(store.get_full("1005"))
    assert d["replies"][0]["is_self"] is True and d["replies"][0]["content"] == "谢谢支持"
    assert d["post"]["title"] == "三分钟看懂基金定投"
    assert store.comment_dict(store.get_full("1003"))["lead"] == ["intent"]
    assert store.get_post("export_A")["checked_count"] == 5


def test_unchanged_comment_count_skips_refetch_unless_forced():
    client, store, c = synced()
    calls = []
    original = client.list_comments
    client.list_comments = lambda export_id: calls.append(export_id) or original(export_id)
    assert service.sync(client, store, c, now=NOON)["fetched"] == 0 and calls == []
    assert service.sync(client, store, c, now=NOON, force=True)["fetched"] == 2
    client.posts[0]["commentCount"] = 6
    assert service.sync(client, store, c, now=NOON)["fetched"] == 1


def test_sync_hands_over_the_image_urls_of_the_comments_it_fetched():
    """评论和楼中楼带的图片地址（抖音、小红书的客户端填 images）交给调用方存：只给这次拉到的作品里的。"""
    client, store, c = DemoClient(NOON), Store(), cfg()
    a = client.comments["export_A"]
    a[0]["images"] = ["https://p9-sign.douyinpic.com/a.webp"]
    a[4]["levelTwoComment"][0]["images"] = ["https://p9-sign.douyinpic.com/b.webp", ""]
    jobs: list = []
    service.sync(client, store, c, now=NOON, images=jobs)
    assert jobs == [(a[0]["commentId"], ["https://p9-sign.douyinpic.com/a.webp"]),
                    (a[4]["levelTwoComment"][0]["commentId"], ["https://p9-sign.douyinpic.com/b.webp"])]
    again: list = []
    service.sync(client, store, c, now=NOON, images=again)
    assert again == []                  # 评论数没变、这次没拉：没有要存的
    assert service.sync(client, store, c, now=NOON, force=True)["new"] == 0     # 不给 images 也照常


def test_comment_answered_elsewhere_is_closed():
    client, store, c = synced()
    client.comments["export_A"][0]["levelTwoComment"] = [client._c("9001", "演示账号", "我在手机上回了", NOON)]
    r = service.sync(client, store, c, now=NOON, force=True)
    assert r["closed"] == 1
    assert store.get("1001")["status"] == "skipped" and store.get("1001")["reason"] == "已在别处回复"


def test_followup_after_my_reply_is_marked_on_the_thread():
    client, store, c = synced()
    client.comments["export_A"][4]["levelTwoComment"].append(client._c("9002", "小陈", "那下一期讲什么", NOON))
    service.sync(client, store, c, now=NOON, force=True)
    assert store.comment_dict(store.get_full("1005"))["followup"] is True


# ---- 拟稿 ----

def test_review_mode_drafts_wait_for_approval():
    _, store, c = synced("review")
    assert service.draft(store, c, None, now=NOON) == {**DRAFT_ZERO, "drafted": 2}
    row = store.get("1001")
    assert row["status"] == "drafted" and row["draft"] == "谢谢" and row["ai_draft"] == "谢谢"
    assert row["send_after"] is None


def test_delay_mode_schedules_after_the_delay():
    _, store, c = synced("delay", delay_minutes=10)
    assert service.draft(store, c, None, now=NOON) == {**DRAFT_ZERO, "scheduled": 2}
    assert store.get("1001")["status"] == "approved" and store.get("1001")["send_after"] == NOON + 600
    assert store.due(NOON + 599) == [] and len(store.due(NOON + 600)) == 2


def test_auto_mode_is_due_immediately():
    _, store, c = synced("auto")
    service.draft(store, c, None, now=NOON)
    assert len(store.due(NOON)) == 2


def test_exact_rule_answers_and_counts_a_hit():
    _, store, c = synced("auto")
    rid = store.rule_add(["多少钱"], ["一百块起"], "exact")
    service.draft(store, c, None, now=NOON)
    row = store.get("1003")
    assert row["draft"] == "一百块起" and row["rule_id"] == rid and store.rules()[0]["hits"] == 1


def test_min_plays_keeps_comments_waiting_until_the_post_qualifies():
    client, store, c = synced("auto", min_plays=100)
    assert service.draft(store, c, None, now=NOON) == {**DRAFT_ZERO, "waiting": 2}
    assert store.get("1001")["status"] == "pending"
    client.posts[0]["readCount"] = 150
    service.sync(client, store, c, now=NOON)
    assert service.draft(store, c, None, now=NOON)["scheduled"] == 2


def test_auto_ratio_skips_some_but_never_rule_matches_or_leads():
    store, c = Store(), cfg("auto", auto_ratio=10)
    for i in range(200):
        add_pending(store, f"k{i}")
    add_pending(store, "lead", "怎么买", lead=["intent"])
    add_pending(store, "rule", "地址在哪")
    store.rule_add(["地址"], ["西湖边"], "exact")
    r = service.draft(store, c, None, now=NOON)
    assert 2 < r["scheduled"] < 80 and r["skipped"] > 120
    assert store.get("lead")["status"] == "approved" and store.get("rule")["status"] == "approved"
    assert {row["reason"] for row in store.by_status("skipped")} == {"按回复比例跳过"}


def test_review_mode_ignores_the_ratio():
    store, c = Store(), cfg("review", auto_ratio=10)
    for i in range(30):
        add_pending(store, f"k{i}")
    assert service.draft(store, c, None, now=NOON)["drafted"] == 30


def test_ai_failure_leaves_comments_pending_and_stops_early():
    store, c = Store(), cfg("auto")
    for i in range(5):
        add_pending(store, f"k{i}")
    calls = []

    def boom(system, user):
        calls.append(1)
        raise RuntimeError("连接超时")

    assert service.draft(store, c, boom, now=NOON)["errors"] == 2
    assert len(calls) == 2 and len(store.by_status("pending")) == 5
    assert "拟稿失败" in store.get("k0")["reason"]


def test_draft_does_not_overwrite_a_comment_handled_meanwhile():
    client, store, c = synced("auto")
    done = []

    def slow(system, user):
        if not done:
            done.append(1)
            service.send_manual(client, store, "1001", "我先回了", NOON)
        return "AI 的回复"

    service.draft(store, c, slow, now=NOON)
    row = store.get("1001")
    assert row["status"] == "sent" and row["draft"] == "我先回了"


# ---- 发送 ----

def test_auto_send_is_recorded_and_unedited_ai_text_is_not_learned():
    client, store, c = synced("auto")
    service.draft(store, c, None, now=NOON)
    service.send_one(client, store, store.get("1001"), NOON)
    row = store.get("1001")
    assert row["status"] == "sent" and row["sent_by"] == "auto" and row["sent_at"] == NOON
    assert store.examples() == [] and client.sent == [("export_A", "1001", "谢谢")]
    assert "小王" in store.events(1)[0]["message"]


# ---- 人工操作 ----

def test_editing_a_scheduled_reply_takes_it_out_of_auto_send():
    _, store, c = synced("delay")
    service.draft(store, c, None, now=NOON)
    service.save_draft(store, "1001", "谢谢你，周末愉快")
    row = store.get("1001")
    assert row["status"] == "drafted" and row["send_after"] is None and row["edited"] == 1
    assert [r["comment_id"] for r in store.due(NOON + 9999)] == ["1003"]


def test_hold_and_skip():
    _, store, c = synced("delay")
    service.draft(store, c, None, now=NOON)
    service.hold(store, "1001")
    assert store.get("1001")["status"] == "drafted" and store.get("1001")["send_after"] is None
    service.skip(store, "1003")
    assert store.get("1003")["status"] == "skipped" and store.get("1003")["reason"] == "手动忽略"
    with pytest.raises(ActionError):
        service.skip(store, "nope")


def test_manual_send_learns_the_edited_reply_and_refuses_a_second_send():
    client, store, c = synced("review")
    service.draft(store, c, None, now=NOON)
    service.send_manual(client, store, "1001", "  谢谢你，定投贵在坚持  ", NOON)
    row = store.get("1001")
    assert row["status"] == "sent" and row["sent_by"] == "manual" and row["draft"] == "谢谢你，定投贵在坚持"
    assert [(e["comment"], e["reply"]) for e in store.examples()] == [
        ("讲得很清楚，定投多久比较合适？", "谢谢你，定投贵在坚持")]
    with pytest.raises(ActionError, match="已经回复过"):
        service.send_manual(client, store, "1001", "再来一条", NOON)
    assert len(client.sent) == 1


def test_manual_send_rejects_empty_text_and_reports_backend_failure():
    client, store, c = synced("review")
    with pytest.raises(ActionError, match="先写回复内容"):
        service.send_manual(client, store, "1001", "   ", NOON)

    class Bad(DemoClient):
        def reply(self, export_id, comment, content):
            raise ChannelsError("后台拒绝", code=1)

    with pytest.raises(ActionError, match="发送失败"):
        service.send_manual(Bad(NOON), store, "1001", "你好呀", NOON)
    assert store.get("1001")["status"] == "failed"


def test_manual_send_passes_login_expiry_through():
    _, store, c = synced("review")

    class Expired(DemoClient):
        def reply(self, export_id, comment, content):
            raise AuthExpired("登录已失效")

    with pytest.raises(AuthExpired):
        service.send_manual(Expired(NOON), store, "1001", "你好呀", NOON)
    assert store.get("1001")["status"] == "drafted" and store.get("1001")["draft"] == "你好呀"


def test_browser_busy_goes_back_to_the_queue_for_cli_send_and_manual_send():
    """M7：命令行发送和手动发送遇到浏览器正忙，也是放回去、不记失败。"""
    from sph_reply.client import BrowserBusyError

    class Busy(DemoClient):
        def reply(self, export_id, comment, content):
            raise BrowserBusyError("浏览器正忙，稍后再试", code=-2)

    client, store, c = synced("auto")
    store.set_status("1001", "approved", draft="谢谢", send_after=0)
    out = service.send(Busy(NOON), store, c, sleep=lambda s: None, clock=lambda: NOON + 700)
    assert out["failed"] == 0 and out["sent"] == 0 and "浏览器正忙" in out["stopped"]
    assert store.get("1001")["status"] == "approved" and not store.get("1001")["reason"]
    with pytest.raises(ActionError, match="浏览器正忙"):
        service.send_manual(Busy(NOON), store, "1003", "你好呀", NOON)
    assert store.get("1003")["status"] == "drafted" and not store.by_status("failed")


def test_already_replied_refusal_does_not_count_toward_the_cli_three_errors_stop():
    from sph_reply.client import RepliesUnreadable

    class Refuse(DemoClient):
        def reply(self, export_id, comment, content):
            raise RepliesUnreadable("这条已经有回复，看不到是谁回的，请到抖音里查看", code=-2)

    client, store, c = synced("auto")
    for n in range(3, 8):
        add_pending(store, f"y{n}")
        store.set_status(f"y{n}", "approved", draft="谢谢", send_after=0)
    out = service.send(Refuse(NOON), store, c, sleep=lambda s: None, clock=lambda: NOON + 700)
    assert out["failed"] == 0 and out["stopped"] == "" and out["refused"] == 5
    assert len(store.by_status("failed")) >= 5


def test_approve_all_queues_every_draft():
    _, store, c = synced("review")
    service.draft(store, c, None, now=NOON)
    assert service.approve_all(store, NOON) == 2 and len(store.due(NOON)) == 2


def test_regenerate_holds_the_reply_and_passes_the_instruction():
    _, store, c = synced("delay")
    service.draft(store, c, None, now=NOON)
    seen = {}

    def fake(system, user):
        seen["system"] = system
        return "懂的"

    assert service.regenerate(store, c, fake, "1001", "short") == "懂的"
    row = store.get("1001")
    assert row["status"] == "drafted" and row["draft"] == "懂的" and row["send_after"] is None
    assert row["edited"] == 0 and "更简短" in seen["system"] and "谢谢" in seen["system"]


def test_regenerate_refusals_leave_the_reply_untouched():
    client, store, c = synced("delay")
    service.draft(store, c, None, now=NOON)
    with pytest.raises(ActionError, match="配置 AI"):
        service.regenerate(store, c, None, "1001", "short")
    with pytest.raises(ActionError, match="人工"):
        service.regenerate(store, c, lambda s, u: "NEEDS_HUMAN", "1001", "warm")
    # 没配置 AI 时什么都不动；AI 拒绝改写时，回复已经撤出排程（使用者动过就不自动发），原文还在
    assert store.get("1001")["status"] == "drafted" and store.get("1001")["draft"] == "谢谢"
    assert store.get("1003")["status"] == "approved"
    service.send_manual(client, store, "1001", "发了", NOON)
    with pytest.raises(ActionError, match="已经回复过"):
        service.regenerate(store, c, lambda s, u: "x", "1001", "short")


def test_try_reply_shows_what_would_happen_without_touching_anything():
    store, c = Store(), cfg()
    c["filter"]["flag_keywords"] = ["投诉"]
    store.rule_add(["多少钱"], ["一百块起"], "exact")
    assert service.try_reply(store, c, None, "我要投诉")["outcome"] == "human"
    assert service.try_reply(store, c, None, "[强]")["outcome"] == "skip"
    assert service.try_reply(store, c, None, "多少钱") == {"outcome": "reply", "text": "一百块起", "via": "rule"}
    assert service.try_reply(store, c, lambda s, u: "谢谢喜欢", "拍得好") == {
        "outcome": "reply", "text": "谢谢喜欢", "via": "ai"}
    assert service.try_reply(store, c, lambda s, u: "NEEDS_HUMAN", "这是哪里")["outcome"] == "human"
    assert store.rules()[0]["hits"] == 0 and store.all() == []


# ---- 评论天数：默认不限；以前因「超过 N 天」被忽略的评论按现在的设置重新判断 ----

YEAR_AGO = NOON - 365 * 86400


def synced_unlimited(mode="review"):
    """同 synced，但不限评论天数（演示数据里更早的评论也是待回复，不会被忽略）。"""
    client, store, c = DemoClient(NOON), Store(), cfg(mode)
    c["sync"]["max_comment_age_days"] = 0
    service.sync(client, store, c, now=NOON)
    return client, store, c


def add_old_skipped(store, cid, *, client=None, created=YEAR_AGO, content="拍得不错呀", reason="超过 7 天",
                    export_id="export_A", platform_replies=None, **raw_extra):
    """库里放一条因天数被忽略的评论（raw 是当时存的，没有楼中楼）；给了 client 就把这条评论的「平台最新数据」
    也放进作品 export_A（作品评论数不变，所以不是靠评论数变了才拉到的）。"""
    raw = {"commentId": cid, "commentContent": content, "commentNickname": "粉丝", "commentCreatetime": created,
           **raw_extra}
    store.add(comment_id=cid, export_id=export_id, video_title="t", nickname="粉丝", content=content,
              created_at=created, status="skipped", reason=reason, raw=raw, seen_at=NOON)
    if client is not None:
        fresh = client._c(cid, "粉丝", content, created, platform_replies)
        fresh.update(raw_extra)
        client.comments["export_A"].append(fresh)


def own_reply(client):
    return [client._c("r-own", client.nickname, "谢谢支持", NOON)]


def send_all(client, store, c):
    return service.send(client, store, c, sleep=lambda s: None, clock=lambda: NOON, rng=random.Random(0))


@pytest.mark.real_defaults
def test_default_max_comment_age_is_unlimited_and_year_old_comment_is_pending():
    assert load_config()["sync"]["max_comment_age_days"] == 0
    c = cfg()
    c["sync"] = load_config()["sync"]                       # 用真正的默认值
    client, store = DemoClient(NOON), Store()
    service.sync(client, store, c, now=NOON)
    client.comments["export_A"].append(client._c("old1", "粉丝", "一年前的评论拍得好", YEAR_AGO))
    client.posts[0]["commentCount"] += 1
    r = service.sync(client, store, c, now=NOON)
    assert r["new"] == 1 and r["pending"] == 1
    assert store.get("old1")["status"] == "pending"


@pytest.mark.real_defaults
@pytest.mark.parametrize("mode", ["auto", "review"])
def test_default_end_to_end_year_old_comment_is_drafted_and_sent_only_in_auto(mode):
    c = cfg(mode)
    c["sync"] = load_config()["sync"]
    client, store = DemoClient(NOON), Store()
    service.sync(client, store, c, now=NOON)
    client.comments["export_A"].append(client._c("old1", "粉丝", "一年前的评论拍得好", YEAR_AGO))
    client.posts[0]["commentCount"] += 1
    service.sync(client, store, c, now=NOON)
    service.draft(store, c, None, now=NOON)
    send_all(client, store, c)
    sent_ids = [cid for _, cid, _ in client.sent]
    if mode == "auto":
        assert "old1" in sent_ids and store.get("old1")["status"] == "sent"
    else:
        assert "old1" not in sent_ids and store.get("old1")["status"] == "drafted"


def test_age_setting_still_works_when_set():
    client, store, c = synced_unlimited()
    c["sync"]["max_comment_age_days"] = 7
    client.comments["export_A"].append(client._c("old1", "粉丝", "一年前的评论拍得好", YEAR_AGO))
    client.posts[0]["commentCount"] += 1
    service.sync(client, store, c, now=NOON)
    assert store.get("old1")["status"] == "skipped" and store.get("old1")["reason"] == "超过 7 天"


def test_old_age_skipped_comment_is_revived_from_fresh_platform_data_without_count_change():
    client, store, c = synced_unlimited("review")
    add_old_skipped(store, "old1", client=client)
    calls = []
    original = client.list_comments
    client.list_comments = lambda export_id: calls.append(export_id) or original(export_id)
    r = service.sync(client, store, c, now=NOON)            # 作品评论数没变，也要重拉这个作品
    assert calls == ["export_A"] and r["revived"] == 1 and r["fetched"] == 1
    assert store.get("old1")["status"] == "pending" and store.get("old1")["reason"] == ""
    assert service.sync(client, store, c, now=NOON)["fetched"] == 0         # 处理完不再每次重拉
    assert service.draft(store, c, None, now=NOON)["drafted"] == 4
    assert store.get("old1")["status"] == "drafted" and store.due(NOON) == []
    send_all(client, store, c)
    assert "old1" not in [cid for _, cid, _ in client.sent] and store.get("old1")["status"] == "drafted"


def test_revived_comment_goes_to_the_auto_send_queue_when_platform_shows_no_reply_from_me():
    client, store, c = synced_unlimited("auto")
    add_old_skipped(store, "old1", client=client)
    assert service.sync(client, store, c, now=NOON)["revived"] == 1
    service.draft(store, c, None, now=NOON)
    assert "old1" in [r["comment_id"] for r in store.due(NOON)]
    send_all(client, store, c)
    assert "old1" in [cid for _, cid, _ in client.sent] and store.get("old1")["status"] == "sent"


def test_stale_stored_raw_is_not_trusted_when_the_account_owner_already_replied_on_the_platform():
    client, store, c = synced_unlimited("auto")
    add_old_skipped(store, "old1", client=client, platform_replies=own_reply(client))
    r = service.sync(client, store, c, now=NOON)
    assert r["revived"] == 0
    assert store.get("old1")["status"] == "skipped" and store.get("old1")["reason"] == "已经回复过"
    assert service.sync(client, store, c, now=NOON)["fetched"] == 0         # 原因换掉以后不再重拉
    service.draft(store, c, None, now=NOON)
    assert "old1" not in [row["comment_id"] for row in store.due(NOON)]
    send_all(client, store, c)
    assert "old1" not in [cid for _, cid, _ in client.sent]


def test_revived_comment_with_replies_is_flagged_and_short_one_stays_skipped():
    client, store, c = synced_unlimited()
    add_old_skipped(store, "old1", client=client, replyCount=2)
    add_old_skipped(store, "old2", client=client, content="好")
    r = service.sync(client, store, c, now=NOON)
    assert store.get("old1")["status"] == "flagged" and "回复" in store.get("old1")["reason"]
    assert store.get("old2")["status"] == "skipped" and store.get("old2")["reason"] == "内容太短或只有表情"
    assert r["revived"] == 1                                 # 转成别的忽略原因的不算


def test_post_outside_recent_posts_is_left_alone_without_error():
    client, store, c = synced_unlimited()
    add_old_skipped(store, "old1", export_id="export_gone")
    r = service.sync(client, store, c, now=NOON)
    assert r["revived"] == 0 and r["bad"] == 0 and r["error"] == ""
    assert store.get("old1")["status"] == "skipped" and store.get("old1")["reason"] == "超过 7 天"


def test_comment_still_older_than_the_setting_is_left_alone_and_not_read_or_refetched():
    client, store, c = synced_unlimited()
    c["sync"]["max_comment_age_days"] = 7
    add_old_skipped(store, "old1", client=client)
    add_old_skipped(store, "old3", client=client, created=NOON - 86400)           # 1 天前：不算超过，要处理
    assert store.revivable_exports(7, NOON) == {"export_A"}                      # 只有 old3 让这个作品入选
    store.set_status("old3", "skipped", reason="内容太短或只有表情")             # 只剩仍然超过的一条
    assert store.revivable_exports(7, NOON) == set()
    real_all, queries, calls = store.db.all, [], []

    def spy(sql, params=()):
        queries.append(" ".join(sql.split()))
        return real_all(sql, params)
    store.db.all = spy
    original = client.list_comments
    client.list_comments = lambda export_id: calls.append(export_id) or original(export_id)
    r = service.sync(client, store, c, now=NOON)
    assert r["revived"] == 0 and calls == []                                       # 对应作品不因此重拉
    assert not [q for q in queries if "SELECT *" in q or "raw_json" in q]
    assert store.get("old1")["status"] == "skipped" and store.get("old1")["reason"] == "超过 7 天"


def test_other_skipped_reasons_are_not_touched_by_sync():
    client, store, c = synced_unlimited()
    add_old_skipped(store, "m1", client=client, reason="自己发的评论")
    add_old_skipped(store, "m2", client=client, reason="已经回复过")
    add_old_skipped(store, "m3", client=client, reason="内容太短或只有表情")
    r = service.sync(client, store, c, now=NOON)
    assert r["revived"] == 0 and r["fetched"] == 0
    assert [store.get(i)["reason"] for i in ("m1", "m2", "m3")] == ["自己发的评论", "已经回复过", "内容太短或只有表情"]
    assert all(store.get(i)["status"] == "skipped" for i in ("m1", "m2", "m3"))


def test_revive_only_touches_this_account():
    from sph_reply.store import Storage
    storage = Storage.sqlite()
    a_id, _ = storage.upsert_account("channels", "v2_a@finder", "号A", "", NOON)
    b_id, _ = storage.upsert_account("channels", "v2_b@finder", "号B", "", NOON)
    a, b = storage.view(a_id), storage.view(b_id)
    c = cfg()
    c["sync"]["max_comment_age_days"] = 0
    client = DemoClient(NOON)
    add_old_skipped(a, "old1", client=client)
    add_old_skipped(b, "old1")
    assert b.revivable_exports(0, NOON) == {"export_A"} and a.revivable_exports(0, NOON) == {"export_A"}
    r = service.sync(client, a, c, now=NOON)
    assert r["revived"] == 1
    assert a.get("old1")["status"] == "pending"
    assert b.get("old1")["status"] == "skipped" and b.get("old1")["reason"] == "超过 7 天"


def test_not_holding_the_lease_does_not_revive():
    client, store, c = synced_unlimited()
    add_old_skipped(store, "old1", client=client)
    r = service.sync(client, store, c, now=NOON, can_write=lambda: False)
    assert r["revived"] == 0 and store.get("old1")["status"] == "skipped"


def counting(client):
    calls = []
    original = client.list_comments
    client.list_comments = lambda export_id: calls.append(export_id) or original(export_id)
    return calls


def test_comment_gone_from_the_platform_is_refetched_once_then_marked_so_it_stops_forcing_refetches():
    client, store, c = synced_unlimited()
    add_old_skipped(store, "gone1")                          # 平台数据里没有这条（被删或太老翻不到）
    calls = counting(client)
    assert service.sync(client, store, c, now=NOON)["fetched"] == 1 and calls == ["export_A"]
    row = store.get("gone1")
    assert row["status"] == "skipped" and row["reason"] == "平台上没找到这条评论（以前因超过 7 天被忽略）"
    assert service.sync(client, store, c, now=NOON)["fetched"] == 0
    assert service.sync(client, store, c, now=NOON)["fetched"] == 0
    assert calls == ["export_A"]


def test_failed_fetch_leaves_the_reason_and_retries_next_time():
    client, store, c = synced_unlimited()
    add_old_skipped(store, "gone1")
    original = client.list_comments

    def boom(export_id):
        raise ChannelsError("拉不到", code=5)
    client.list_comments = boom
    r = service.sync(client, store, c, now=NOON)
    assert r["failed"] == ["export_A"] and store.get("gone1")["reason"] == "超过 7 天"
    client.list_comments = original
    calls = counting(client)
    assert service.sync(client, store, c, now=NOON)["fetched"] == 1 and calls == ["export_A"]
    assert store.get("gone1")["reason"].startswith("平台上没找到")


def test_without_the_lease_nothing_is_force_refetched_or_marked():
    client, store, c = synced_unlimited()
    add_old_skipped(store, "gone1")
    calls = counting(client)
    r = service.sync(client, store, c, now=NOON, can_write=lambda: False)
    assert r["fetched"] == 0 and calls == [] and store.get("gone1")["reason"] == "超过 7 天"


# ---- 标成已回复（人在平台上看到了；绝不发送：mark_sent 不接收 client）----

def add_state(store, cid, status, reason="", sent_by="", draft="谢谢"):
    add_pending(store, cid)
    store.set_status(cid, status, reason=reason, sent_by=sent_by, draft=draft, send_after=None)


def test_mark_sent_unconfirmed_never_touches_client():
    store = Store()
    add_state(store, "c1", "failed", reason="结果未确认：超时", sent_by="manual")
    service.mark_sent(store, "c1", NOON)
    row = store.get("c1")
    assert row["status"] == "sent" and row["sent_by"] == "confirmed"
    assert row["sent_at"] == NOON and row["reason"] == ""
    assert any(e["message"].startswith("人工确认已回复 ") for e in store.events())


def test_mark_sent_ignored_row_that_was_claimed():
    store = Store()
    add_state(store, "c1", "skipped", reason="手动忽略", sent_by="manual")
    add_state(store, "c2", "skipped", reason="手动忽略", sent_by="")
    service.mark_sent(store, "c1", NOON)
    assert store.get("c1")["status"] == "sent"
    with pytest.raises(ActionError, match="这条没有发送过的记录，不能标成已回复"):
        service.mark_sent(store, "c2", NOON)
    assert store.get("c2")["status"] == "skipped"
    with pytest.raises(ActionError, match="这条评论不存在"):
        service.mark_sent(store, "nope", NOON)


def test_mark_sent_refuses_other_states():
    store = Store()
    add_state(store, "dr", "drafted")
    add_state(store, "ap", "approved", sent_by="auto")
    add_state(store, "fl", "flagged")
    add_state(store, "fl2", "flagged", reason="结果未确认：x", sent_by="manual")
    add_state(store, "fe", "failed", reason="回复内容是空的")
    add_state(store, "sk", "skipped", reason="已在别处回复", sent_by="manual")
    for cid in ("dr", "ap", "fl", "fl2", "fe", "sk"):
        before = store.get(cid)["status"]
        with pytest.raises(ActionError, match="不能标成已回复"):
            service.mark_sent(store, cid, NOON)
        assert store.get(cid)["status"] == before
    add_state(store, "sd", "sending", sent_by="manual")
    with pytest.raises(ActionError) as e:
        service.mark_sent(store, "sd", NOON)
    assert str(e.value) == service.SENDING_MSG and store.get("sd")["status"] == "sending"


def test_mark_sent_twice_is_quiet():
    store = Store()
    add_state(store, "c1", "failed", reason="结果未确认：超时", sent_by="manual")
    service.mark_sent(store, "c1", NOON)
    service.mark_sent(store, "c1", NOON + 99)
    row = store.get("c1")
    assert row["status"] == "sent" and row["sent_at"] == NOON


def test_mark_sent_lost_race_to_sync_check(monkeypatch):
    store = Store()
    add_state(store, "c1", "failed", reason="结果未确认：超时", sent_by="manual")
    stale = store.get("c1")
    store.transition("c1", ("failed",), "failed", reason=service.CHECKED_MSG)
    real_get, calls = store.get, []

    def fake_get(cid):
        calls.append(cid)
        return stale if len(calls) == 1 else real_get(cid)

    monkeypatch.setattr(store, "get", fake_get)
    with pytest.raises(ActionError) as e:
        service.mark_sent(store, "c1", NOON)
    assert str(e.value) == service.CHANGED_MSG
    assert real_get("c1")["status"] == "failed" and real_get("c1")["reason"] == service.CHECKED_MSG


def test_after_mark_sent_nothing_sends_it_again():
    client, store, c = synced("review")
    add_state(store, "x1", "failed", reason="结果未确认：超时", sent_by="manual", draft="我的回复")
    service.mark_sent(store, "x1", NOON)
    sent_before = len(client.sent)
    with pytest.raises(ActionError, match="这条评论已经回复过了"):
        service.send_manual(client, store, "x1", "再来一条", NOON, confirm=True)
    assert len(client.sent) == sent_before
    assert "x1" not in [r["comment_id"] for r in store.due(NOON + 10**6)]
    for fn in (lambda: service.skip(store, "x1"), lambda: service.hold(store, "x1"),
               lambda: service.save_draft(store, "x1", "改一下")):
        with pytest.raises(ActionError):
            fn()
    for replies, self_replied in (([{"is_self": True, "content": "我的回复", "created_at": NOON}], True),
                                  ([], False)):
        row = store.comment_digest("e")["x1"]
        service._sync_existing(store, {"commentId": "x1"}, row, replies=replies, self_replied=self_replied,
                               followup=False, likes=0, now=NOON, result={"closed": 0}, can_write=None,
                               can_check=True)
        got = store.get("x1")
        assert got["status"] == "sent" and got["sent_by"] == "confirmed" and got["sent_at"] == NOON


def test_mark_sent_counts_toward_daily_limit():
    store = Store()
    add_state(store, "c1", "failed", reason="结果未确认：超时", sent_by="manual")
    service.mark_sent(store, "c1", NOON)
    assert NOON in store.sent_times(NOON - 86400)


# ---- 发送前查到号主回过：关成「已在别处回复」（RepliesUnreadable 不在此列）----

ELSEWHERE_REASON = "已在别处回复：发送前查到号主已经回过，这次没发"
OWNER_REPLIED = "已经回复过（号主在快手里回过这条评论），这次没发"


def _owner_replied_client(exc_cls=None):
    from sph_reply.client import AlreadyReplied
    from sph_reply.platforms.douyin import NOT_SENT
    exc_cls = exc_cls or AlreadyReplied

    class Refuse(DemoClient):
        def reply(self, export_id, comment, content, **kw):
            raise exc_cls(OWNER_REPLIED, code=NOT_SENT)
    return Refuse(NOON)


def test_auto_send_already_replied_becomes_replied_elsewhere():
    store, c = Store(), cfg("auto")
    add_pending(store, "c1")
    store.set_status("c1", "approved", draft="谢谢", send_after=NOON - 1)
    result = service.send(_owner_replied_client(), store, c, sleep=lambda s: None, clock=lambda: NOON)
    row = store.get("c1")
    assert row["status"] == "skipped" and row["reason"] == ELSEWHERE_REASON
    assert result["refused"] == 1 and result["failed"] == 0
    ev = [e for e in store.events() if e["message"].startswith("发送前查到号主已经回过 ")]
    assert len(ev) == 1 and ev[0]["level"] == "info"
    assert not any(e["level"] == "error" for e in store.events())


def test_manual_send_already_replied_is_closed_and_explained():
    store = Store()
    add_pending(store, "c1")
    with pytest.raises(ActionError) as ei:
        service.send_manual(_owner_replied_client(), store, "c1", "谢谢", NOON)
    assert str(ei.value) == "号主已经在平台上回过这条评论，这次没发"
    row = store.get("c1")
    assert row["status"] == "skipped" and row["reason"] == ELSEWHERE_REASON


def test_replies_unreadable_paths_unchanged():
    from sph_reply.client import RepliesUnreadable
    store, c = Store(), cfg("auto")
    add_pending(store, "c1")
    store.set_status("c1", "approved", draft="谢谢", send_after=NOON - 1)
    result = service.send(_owner_replied_client(RepliesUnreadable), store, c, sleep=lambda s: None,
                          clock=lambda: NOON)
    row = store.get("c1")
    assert row["status"] == "failed" and row["reason"] == service.fail_reason(
        RepliesUnreadable(OWNER_REPLIED, code=-2))
    assert result["refused"] == 1
    add_pending(store, "c2")
    with pytest.raises(service.NeedsConfirm) as ei:
        service.send_manual(_owner_replied_client(RepliesUnreadable), store, "c2", "谢谢", NOON)
    assert ei.value.kind == "replies_unread"
    assert store.get("c2")["status"] == "flagged"


def test_mark_sent_survives_a_failing_log(monkeypatch):
    store = Store()
    add_state(store, "c1", "failed", reason="结果未确认：超时", sent_by="manual")

    def boom(*a, **k):
        raise RuntimeError("log down")
    monkeypatch.setattr(store, "log", boom)
    service.mark_sent(store, "c1", NOON)
    assert store.get("c1")["status"] == "sent"


# ---- 发送确认按种类 ----

def _row(store, cid, kind):
    if kind == "unconfirmed":
        add_state(store, cid, "failed", reason="结果未确认：超时", sent_by="manual")
    elif kind == "maybe_sent":
        add_state(store, cid, "skipped", reason="手动忽略", sent_by="manual")
    else:
        add_state(store, cid, "skipped", reason="已在别处回复：发送前查到号主已经回过，这次没发", sent_by="manual")


class _CountingClient(DemoClient):
    """记录 reply 被调了几次；raises 不为空就抛它。"""

    def __init__(self, raises=None):
        super().__init__(NOON)
        self.raises = raises
        self.calls = 0

    def reply(self, export_id, comment, content, **kw):
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        return super().reply(export_id, comment, content, **kw)


def test_confirm_kind_for_each_row():
    store = Store()
    for kind in ("unconfirmed", "maybe_sent", "replied_elsewhere"):
        _row(store, kind, kind)
        assert service.confirm_kind(store.get(kind)) == kind
    add_state(store, "sync", "skipped", reason="已经回复过（号主在快手里回过这条评论）", sent_by="")
    assert service.confirm_kind(store.get("sync")) == "replied_elsewhere"
    add_state(store, "d", "drafted")
    add_state(store, "f", "flagged", reason="含敏感词")
    add_state(store, "i", "skipped", reason="手动忽略", sent_by="")
    for cid in ("d", "f", "i"):
        assert service.confirm_kind(store.get(cid)) == ""


@pytest.mark.parametrize("kind", ["maybe_sent", "replied_elsewhere"])
def test_send_manual_asks_for_maybe_sent_and_replied_elsewhere(kind):
    store = Store()
    _row(store, "c1", kind)
    client = _CountingClient()
    with pytest.raises(service.NeedsConfirm) as ei:
        service.send_manual(client, store, "c1", "谢谢", NOON)
    assert ei.value.kind == kind and client.calls == 0
    assert str(ei.value) == service.CONFIRM_TEXT[kind]
    service.send_manual(client, store, "c1", "谢谢", NOON, confirm=True)
    assert client.calls == 1 and store.get("c1")["status"] == "sent"


def test_unconfirmed_keeps_marker_after_auth_expired_and_busy():
    from sph_reply.client import BrowserBusyError
    for exc in (AuthExpired("登录已失效"), BrowserBusyError("忙", code=-1)):
        store = Store()
        _row(store, "c1", "unconfirmed")
        with pytest.raises((AuthExpired, ActionError)):
            service.send_manual(_CountingClient(exc), store, "c1", "谢谢", NOON, confirm=True)
        row = store.get("c1")
        assert row["status"] == "failed" and row["reason"] == "结果未确认：超时"


def test_maybe_sent_keeps_marker_after_replies_unreadable():
    from sph_reply.client import RepliesUnreadable
    store = Store()
    _row(store, "c1", "maybe_sent")
    with pytest.raises(service.NeedsConfirm) as ei:
        service.send_manual(_CountingClient(RepliesUnreadable("读不到", code=-2)), store, "c1", "谢谢", NOON,
                            confirm=True)
    assert ei.value.kind == "replies_unread"
    row = store.get("c1")
    assert row["status"] == "skipped" and row["reason"] == "手动忽略" and row["sent_by"]
    assert service.confirm_kind(row) == "maybe_sent"


@pytest.mark.parametrize("kind", ["unconfirmed", "maybe_sent"])
@pytest.mark.parametrize("exc_name", ["AuthExpired", "BrowserBusyError", "RepliesUnreadable"])
def test_marker_restored_for_all_three_fallbacks_and_send_asks_again(kind, exc_name):
    from sph_reply import client as client_mod
    exc = getattr(client_mod, exc_name)("没发出去", code=-2)
    store = Store()
    _row(store, "c1", kind)
    before = store.get("c1")
    client = _CountingClient(exc)
    with pytest.raises((AuthExpired, ActionError, service.NeedsConfirm)):
        service.send_manual(client, store, "c1", "谢谢", NOON, confirm=True)
    row = store.get("c1")
    assert (row["status"], row["reason"]) == (before["status"], before["reason"])
    assert row["sent_by"] and service.confirm_kind(row) == kind
    calls = client.calls
    with pytest.raises(service.NeedsConfirm) as ei:
        service.send_manual(client, store, "c1", "谢谢", NOON)
    assert ei.value.kind == kind and client.calls == calls


def test_plain_rows_still_fall_back_to_drafted_or_flagged():
    from sph_reply.client import RepliesUnreadable
    store = Store()
    add_state(store, "a", "drafted")
    with pytest.raises(AuthExpired):
        service.send_manual(_CountingClient(AuthExpired("登录已失效")), store, "a", "谢谢", NOON)
    assert store.get("a")["status"] == "drafted"
    add_state(store, "b", "drafted")
    with pytest.raises(service.NeedsConfirm):
        service.send_manual(_CountingClient(RepliesUnreadable("读不到", code=-2)), store, "b", "谢谢", NOON)
    assert store.get("b")["status"] == "flagged"


# ---- 整体审查后的修复 ----

def test_send_manual_rechecks_the_confirmed_kind():
    """C1：confirm 带的是页面确认过的种类（字符串）。在锁里重新读到的种类对不上就不发，按新种类再问；
    confirm=True（旧页面没带种类）照旧放行；不用确认的行，confirm 是什么都不拦。"""
    store = Store()
    client = _CountingClient()
    _row(store, "c1", "replied_elsewhere")
    with pytest.raises(service.NeedsConfirm) as ei:
        service.send_manual(client, store, "c1", "谢谢", NOON, confirm="unconfirmed")
    assert ei.value.kind == "replied_elsewhere" and str(ei.value) == service.CONFIRM_TEXT["replied_elsewhere"]
    row = store.get("c1")
    assert client.calls == 0 and row["status"] == "skipped" and service.confirm_kind(row) == "replied_elsewhere"
    service.send_manual(client, store, "c1", "谢谢", NOON, confirm="replied_elsewhere")
    assert client.calls == 1 and store.get("c1")["status"] == "sent"
    _row(store, "c2", "replied_elsewhere")
    service.send_manual(client, store, "c2", "谢谢", NOON, confirm=True)
    assert client.calls == 2 and store.get("c2")["status"] == "sent"
    add_state(store, "c3", "drafted")
    service.send_manual(client, store, "c3", "谢谢", NOON, confirm="unconfirmed")
    assert client.calls == 3 and store.get("c3")["status"] == "sent"


@pytest.mark.parametrize("kind", ["unconfirmed", "maybe_sent", "replied_elsewhere"])
def test_regenerate_keeps_the_confirm_marker(kind):
    """I1：AI 改写只换文字，不清「结果未确认」「手动忽略但发过」「已在别处回复」的标记：发送照样要确认。"""
    store = Store()
    _row(store, "c1", kind)
    before = store.get("c1")
    text = service.regenerate(store, cfg(), lambda system, user: "换个说法的回复", "c1", "alt")
    row = store.get("c1")
    assert (row["status"], row["reason"], row["sent_by"]) == (before["status"], before["reason"], before["sent_by"])
    assert row["draft"] == text == row["ai_draft"] and row["edited"] == 0
    assert service.confirm_kind(row) == kind
    client = _CountingClient()
    with pytest.raises(service.NeedsConfirm) as ei:
        service.send_manual(client, store, "c1", row["draft"], NOON)
    assert ei.value.kind == kind and client.calls == 0


def test_regenerate_still_reopens_rows_without_a_marker():
    store = Store()
    add_state(store, "f", "failed", reason="回复内容是空的")
    add_state(store, "i", "skipped", reason="手动忽略", sent_by="")
    for cid in ("f", "i"):
        service.regenerate(store, cfg(), lambda system, user: "换个说法的回复", cid, "alt")
        row = store.get(cid)
        assert row["status"] == "drafted" and row["reason"] == "" and row["draft"] == "换个说法的回复"


def test_skip_leaves_a_replied_elsewhere_row_alone():
    """已在别处回复的行再忽略（批量忽略也走这里）：不报错，原因和确认种类都不变，发送前的确认不丢。"""
    store = Store()
    add_state(store, "re", "skipped", reason="已在别处回复", sent_by="")
    add_state(store, "re2", "skipped", reason=ELSEWHERE_REASON, sent_by="manual")
    add_state(store, "sync", "skipped", reason="已经回复过（号主在快手里回过这条评论）", sent_by="")
    for cid in ("re", "re2", "sync"):
        before = store.get(cid)
        service.skip(store, cid)
        row = store.get(cid)
        assert (row["status"], row["reason"], row["sent_by"]) == ("skipped", before["reason"], before["sent_by"]), cid
        assert service.confirm_kind(row) == service.confirm_kind(before) == "replied_elsewhere", cid


def test_skip_turns_an_age_ignored_row_into_a_manual_ignore():
    """「超过 N 天」关掉的行再忽略：改成手动忽略，以后同步的 _revive 不再把它捞回来。"""
    store = Store()
    add_state(store, "age", "skipped", reason="超过 7 天", sent_by="")
    export_id = store.get("age")["export_id"]
    assert [r["comment_id"] for r in store.revivable_in_post(export_id, 0, NOON)] == ["age"]
    service.skip(store, "age")
    row = store.get("age")
    assert row["status"] == "skipped" and row["reason"] == service.IGNORED_REASON
    assert store.revivable_in_post(export_id, 0, NOON) == []


def test_skip_on_a_manual_ignore_is_quiet():
    store = Store()
    add_state(store, "ms", "skipped", reason="手动忽略", sent_by="manual")
    service.skip(store, "ms")
    row = store.get("ms")
    assert (row["status"], row["reason"]) == ("skipped", service.IGNORED_REASON)
    assert row["sent_by"] == "manual" and service.confirm_kind(row) == "maybe_sent"     # 认领过的确认不丢
