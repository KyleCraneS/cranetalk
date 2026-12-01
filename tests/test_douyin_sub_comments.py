"""抖音楼中楼行（map_comment 新字段、owner_replies_to、sub_comment_rows）的纯函数测试。

不联网、不碰 data/probe。
"""
from __future__ import annotations

import json

from sph_reply.client import AlreadyReplied, ChannelsError, NeedsManualCheck, RepliesUnreadable, RiskControl
from sph_reply.platforms import douyin as D
from sph_reply.platforms.caps import PLATFORM_CAPS
from tests.test_douyin import CID1, NOON, World


def sub(rid, text, *, uid, ts, to="", author=False):
    """造一条楼中楼原始数据：作者 uid、写于 ts、回给 to。"""
    raw = World.sub_raw(rid, text, author=author)
    raw["create_time"] = str(ts)
    raw["user_info"]["user_id"] = uid
    raw["reply_to_user_info"]["user_id"] = to
    return raw


def m(raw):
    return D.map_comment(raw, "UID-SELF", "我的号")


def root_row():
    return m(World.raw(CID1, "好看", str(NOON - 900), "0", "3"))


def test_map_comment_keeps_the_raw_author_id_and_who_it_replies_to():
    c = m(sub("@r/h", "谢谢", uid="U65-self", ts=NOON, to="U65-a", author=True))
    assert c["username"] == "UID-SELF" and c["authorId"] == "U65-self" and c["replyToUserId"] == "U65-a"


def test_map_comment_without_reply_to_info_has_empty_reply_to_user_id():
    raw = sub("@r/a", "求链接", uid="U65-a", ts=NOON)
    raw["reply_to_user_info"] = None
    assert m(raw)["replyToUserId"] == ""
    del raw["reply_to_user_info"]
    assert m(raw)["replyToUserId"] == ""


def test_each_sub_comment_from_others_is_a_row_and_the_hosts_are_not():
    a, h, b = (m(sub("@r/a", "求链接", uid="U65-a", ts=NOON - 300)),
               m(sub("@r/h", "私信你了", uid="U65-self", ts=NOON - 200, to="U65-a", author=True)),
               m(sub("@r/b", "我也要", uid="U65-b", ts=NOON - 100)))
    rows = D.sub_comment_rows(root_row(), [a, h, b], True, "UID-SELF")
    assert [r["commentId"] for r in rows] == ["@r/a", "@r/b"]
    assert rows[0]["rootCommentId"] == CID1 and rows[0]["targetUserId"] == "U65-a"
    assert [x["commentId"] for x in rows[0]["levelTwoComment"]] == ["@r/h"] and rows[0]["replyCount"] == 1
    assert rows[1]["levelTwoComment"] == [] and rows[1]["replyCount"] == 0 and rows[1]["repliesRead"] is True


def test_a_host_reply_covers_that_persons_earlier_comments_only():
    # U65-a 写两条，号主回过一次，再写第三条：前两条算回过，第三条没回过
    subs = [m(sub("@r/a1", "求链接", uid="U65-a", ts=NOON - 500)),
            m(sub("@r/a2", "在吗", uid="U65-a", ts=NOON - 400)),
            m(sub("@r/h", "私信你了", uid="U65-self", ts=NOON - 300, to="U65-a", author=True)),
            m(sub("@r/a3", "收到", uid="U65-a", ts=NOON - 200))]
    rows = D.sub_comment_rows(root_row(), subs, True, "UID-SELF")
    assert [r["commentId"] for r in rows] == ["@r/a1", "@r/a2", "@r/a3"]
    assert [r["replyCount"] for r in rows] == [1, 1, 0]


def test_host_reply_to_someone_else_does_not_cover_this_person():
    subs = [m(sub("@r/a", "求链接", uid="U65-a", ts=NOON - 500)),
            m(sub("@r/h", "回 b", uid="U65-self", ts=NOON - 300, to="U65-b", author=True))]
    rows = D.sub_comment_rows(root_row(), subs, True, "UID-SELF")
    assert rows[0]["replyCount"] == 0 and rows[0]["levelTwoComment"] == []


def test_host_reply_without_a_reply_to_covers_every_earlier_comment():      # Review Focus 4
    subs = [m(sub("@r/a", "求链接", uid="U65-a", ts=NOON - 500)),
            m(sub("@r/b", "我也要", uid="U65-b", ts=NOON - 400)),
            m(sub("@r/h", "都发了", uid="U65-self", ts=NOON - 300, to="", author=True)),
            m(sub("@r/c", "谢谢", uid="U65-a", ts=NOON - 200))]
    rows = D.sub_comment_rows(root_row(), subs, True, "UID-SELF")
    assert [(r["commentId"], r["replyCount"]) for r in rows] == [("@r/a", 1), ("@r/b", 1), ("@r/c", 0)]


def test_comment_without_an_author_id_counts_any_later_host_reply():        # Review Focus 4
    subs = [m(sub("@r/s", "有人吗", uid="", ts=NOON - 500)),
            m(sub("@r/h", "回 z", uid="U65-self", ts=NOON - 300, to="U65-z", author=True))]
    rows = D.sub_comment_rows(root_row(), subs, True, "UID-SELF")
    assert rows[0]["targetUserId"] == "" and rows[0]["replyCount"] == 1


def test_rows_of_an_incomplete_thread_have_no_reply_count():
    subs = [m(sub("@r/a", "求链接", uid="U65-a", ts=NOON - 500)),
            m(sub("@r/h", "私信你了", uid="U65-self", ts=NOON - 300, to="U65-a", author=True))]
    rows = D.sub_comment_rows(root_row(), subs, False, "UID-SELF")
    assert len(rows) == 1
    assert all(r["replyCount"] is None and "repliesRead" not in r for r in rows)
    # 没读全时仍带上已读到的号主回复
    assert [x["commentId"] for x in rows[0]["levelTwoComment"]] == ["@r/h"]


def test_a_host_comment_recognised_by_uid_is_not_a_row():
    # isAuthor 为 False 但 username == self_uid（_read_replies 认同名号主时会这样改）
    h = m(sub("@r/h", "我回的", uid="U65-self", ts=NOON - 300, to="U65-a"))
    h["isAuthor"] = False
    h["username"] = "UID-SELF"
    a = m(sub("@r/a", "求链接", uid="U65-a", ts=NOON - 500))
    rows = D.sub_comment_rows(root_row(), [a, h], True, "UID-SELF")
    assert [r["commentId"] for r in rows] == ["@r/a"] and rows[0]["replyCount"] == 1


def test_owner_replies_to_filters_by_time_and_returns_copies():
    h = m(sub("@r/h", "回", uid="U65-self", ts=NOON - 300, to="U65-a", author=True))
    out = D.owner_replies_to([h], "U65-a", NOON - 301, "UID-SELF")
    assert out == [h] and out[0] is not h
    assert D.owner_replies_to([h], "U65-a", NOON - 299, "UID-SELF") == []


def test_sub_without_a_comment_id_is_skipped():
    a = m(sub("@r/a", "求链接", uid="U65-a", ts=NOON - 500))
    a["commentId"] = ""
    assert D.sub_comment_rows(root_row(), [a], True, "UID-SELF") == []


# ---------------------------------------------------------------- 客户端读楼中楼（开关、缓存、额度）
import pytest

from sph_reply.client import AuthExpired
from tests.test_douyin import CID2, ITEM, Resp, make_client

ON = {"sync": {"reply_sub_comments": True}}


def on_client(count="1"):
    """开关打开的客户端；CID1 的回复数设成 count。clock 是可调的 now[0]。"""
    now = [1000.0]
    client, world, pool = make_client(clock=lambda: now[0])
    client.configure(ON)
    world.comments[0]["reply_count"] = count
    return client, world, pool, now


def test_configure_reads_the_switch():
    client, _, _ = make_client()
    assert client.reply_sub_comments is False
    client.configure(ON)
    assert client.reply_sub_comments is True
    client.configure({"sync": {"reply_sub_comments": "yes"}})
    assert client.reply_sub_comments is False
    client.configure(ON)
    client.configure({})
    assert client.reply_sub_comments is False
    client.configure({"sync": None})
    assert client.reply_sub_comments is False


def test_switch_off_reads_and_returns_exactly_what_it_did_before():
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "1"
    world.sub[CID1] = [sub("@r/a", "同问", uid="U65-a", ts=NOON - 100)]
    out = client.list_comments(ITEM)
    assert world.sub_calls == [] and out == client._list_top(ITEM)
    assert not any(k in out[0] for k in ("repliesRead", "repliesError", "repliesDeferred"))


def test_switch_on_adds_rows_and_marks_the_root():
    client, world, _, _ = on_client("2")
    world.sub[CID1] = [sub("@r/a", "求链接", uid="U65-a", ts=NOON - 300),
                       sub("@r/h", "私信你了", uid="U65-self", ts=NOON - 200, to="U65-a", author=True)]
    out = client.list_comments(ITEM)
    assert [c["commentId"] for c in out] == [CID1, CID2, "@r/a"]
    assert out[0]["repliesRead"] is True and [x["commentId"] for x in out[0]["levelTwoComment"]] == ["@r/a", "@r/h"]
    assert out[2]["replyCount"] == 1 and out[2]["rootCommentId"] == CID1
    assert "repliesRead" not in out[1]                      # 回复数是 0 的不读、不标


def test_same_reply_count_is_not_read_again_but_the_rows_still_come_out():
    client, world, _, now = on_client()
    world.sub[CID1] = [sub("@r/a", "同问", uid="U65-a", ts=NOON - 100)]
    first = client.list_comments(ITEM)
    now[0] += 15
    second = client.list_comments(ITEM)
    assert len(world.sub_calls) == 1 and [c["commentId"] for c in second] == [c["commentId"] for c in first]
    assert second[0]["repliesRead"] is True and second[-1]["replyCount"] == 0


def test_rows_and_roots_hold_copies_not_the_cache():
    client, world, _, _ = on_client()
    world.sub[CID1] = [sub("@r/a", "同问", uid="U65-a", ts=NOON - 100)]
    first = client.list_comments(ITEM)
    first[0]["levelTwoComment"][0]["commentContent"] = "被改了"
    first[2]["levelTwoComment"].append({"x": 1})
    second = client.list_comments(ITEM)
    assert second[0]["levelTwoComment"][0]["commentContent"] == "同问" and second[2]["levelTwoComment"] == []


def test_changed_reply_count_reads_the_thread_again():
    client, world, _, now = on_client()
    world.sub[CID1] = [sub("@r/a", "同问", uid="U65-a", ts=NOON - 100)]
    client.list_comments(ITEM)
    world.comments[0]["reply_count"] = "2"
    world.sub[CID1].append(sub("@r/b", "我也是", uid="U65-b", ts=NOON - 50))
    now[0] += 15
    out = client.list_comments(ITEM)
    assert len(world.sub_calls) == 2 and "@r/b" in [c["commentId"] for c in out]


def test_a_thread_that_fails_marks_the_root_gives_no_rows_and_retries_hourly():     # Review Focus 5
    client, world, pool, now = on_client()                  # world.sub 里没有 CID1 → 状态 4
    out = client.list_comments(ITEM)
    assert "打瞌睡" in out[0]["repliesError"] and len(out) == 2 and pool.keys == []      # 不开浏览器
    assert "repliesRead" not in out[0]
    now[0] += 600
    client.list_comments(ITEM)
    assert len(world.sub_calls) == 1
    now[0] += 3001
    client.list_comments(ITEM)
    assert len(world.sub_calls) == 2


def test_a_failed_thread_is_read_at_once_when_its_reply_count_changes():
    client, world, _, now = on_client()
    client.list_comments(ITEM)
    world.comments[0]["reply_count"] = "2"
    now[0] += 15
    client.list_comments(ITEM)
    assert len(world.sub_calls) == 2


def test_an_incomplete_thread_marks_the_root_and_its_rows_have_no_reply_count():
    client, world, _, _ = on_client("3")
    world.sub[CID1] = [sub("@r/a", "同问", uid="U65-a", ts=NOON - 100)]
    out = client.list_comments(ITEM)
    assert "没读全" in out[0]["repliesError"] and "repliesRead" not in out[0]
    assert [x["commentId"] for x in out[0]["levelTwoComment"]] == ["@r/a"]
    assert [c["commentId"] for c in out] == [CID1, CID2, "@r/a"]
    assert out[2]["replyCount"] is None and "repliesRead" not in out[2]


def test_at_most_twenty_threads_a_minute_and_the_rest_are_deferred():
    client, world, _, now = on_client()
    world.comments = [World.raw(f"@c/{i:02d}", f"评论{i}", str(NOON - 600 + i), "0", "1") for i in range(25)]
    for c in world.comments:
        world.sub[c["comment_id"]] = [sub("@r/" + c["comment_id"], "同问", uid="U65-a", ts=NOON - 100)]
    out = client.list_comments(ITEM)
    assert len(world.sub_calls) == 20 and sum(bool(c.get("repliesDeferred")) for c in out) == 5
    now[0] += 30
    client.list_comments(ITEM)
    assert len(world.sub_calls) == 20
    now[0] += 31
    out = client.list_comments(ITEM)
    assert len(world.sub_calls) == 25 and not any(c.get("repliesDeferred") for c in out)


def test_when_the_budget_is_used_up_a_stale_thread_goes_out_unread(monkeypatch):     # Review Focus 3
    monkeypatch.setattr(D, "THREAD_READS_PER_MINUTE", 1)
    client, world, _, now = on_client()
    world.sub[CID1] = [sub("@r/a", "同问", uid="U65-a", ts=NOON - 100)]
    client.list_comments(ITEM)
    world.comments[0]["reply_count"] = "2"
    world.sub[CID1].append(sub("@r/b", "我也是", uid="U65-b", ts=NOON - 50))
    now[0] += 10
    out = client.list_comments(ITEM)
    root, rows = out[0], out[2:]
    assert len(world.sub_calls) == 1
    assert root.get("repliesDeferred") is True and "repliesRead" not in root
    assert [r["commentId"] for r in rows] == ["@r/a"]
    assert all(r["replyCount"] is None and "repliesRead" not in r for r in rows)


def test_a_deferred_thread_without_any_cache_has_no_rows(monkeypatch):
    monkeypatch.setattr(D, "THREAD_READS_PER_MINUTE", 0)
    client, world, _, _ = on_client()
    out = client.list_comments(ITEM)
    assert world.sub_calls == [] and out[0]["repliesDeferred"] is True and len(out) == 2


def test_login_lost_while_reading_a_thread_stops_and_is_not_remembered():          # Review Focus 5
    client, world, _, _ = on_client()
    world.sub[CID1] = [sub("@r/a", "同问", uid="U65-a", ts=NOON - 100)]
    normal = world.http
    lost = [True]

    def http(path, params):
        if lost[0] and path == "/aweme/v1/creator/comment/reply/list/":
            world.sub_calls.append(dict(params))
            return Resp.js({"status_code": 8, "status_msg": "用户未登录"})
        return normal(path, params)

    client.http.handler = http
    with pytest.raises(AuthExpired):
        client.list_comments(ITEM)
    n = len(world.sub_calls)
    lost[0] = False
    out = client.list_comments(ITEM)
    assert len(world.sub_calls) > n and out[0]["repliesRead"] is True and "repliesError" not in out[0]


def test_the_reply_count_lookup_before_sending_never_reads_threads():
    client, world, _, _ = on_client()
    world.sub[CID1] = [sub("@r/a", "同问", uid="U65-a", ts=NOON - 100)]
    assert client._reply_count(ITEM, CID1) == 1
    assert world.sub_calls == []


def test_the_cache_keeps_only_roots_in_the_latest_listing():
    client, world, _, _ = on_client()
    world.sub[CID1] = [sub("@r/a", "同问", uid="U65-a", ts=NOON - 100)]
    client.list_comments(ITEM)
    assert list(client._threads[ITEM]) == [CID1]
    del world.comments[0]
    client.list_comments(ITEM)
    assert client._threads[ITEM] == {}


# ---------------------------------------------------------------- 同步：service 不重复读客户端已处理的楼中楼
from sph_reply import service
from sph_reply.store import Store
from tests.test_douyin import cfg


def test_the_service_does_not_read_a_thread_the_client_already_tried():
    client, world, _, _ = on_client()                 # 读不了：world.sub 里没有 CID1，平台回状态 4
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    assert len(world.sub_calls) == 1 and store.get(CID1)["status"] == "flagged"
    assert "打瞌睡" in store.get(CID1)["reason"]


def test_sync_stores_others_sub_comments_and_knows_which_the_host_answered():
    client, world, _, _ = on_client("3")
    world.sub[CID1] = [sub("@r/a", "求链接", uid="U65-a", ts=NOON - 300),
                       sub("@r/h", "私信你了", uid="U65-self", ts=NOON - 200, to="U65-a", author=True),
                       sub("@r/b", "我也要", uid="U65-b", ts=NOON - 100)]
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    assert store.get("@r/a")["status"] == "skipped" and store.get("@r/a")["reason"] == "已经回复过"
    assert store.get("@r/b")["status"] == "pending" and store.get("@r/h") is None   # 号主自己的不进列表
    assert store.get(CID1)["status"] == "skipped"     # 一级评论规则不变：串里有号主就算回过


def test_a_deferred_root_goes_to_a_human_first_and_is_rechecked_once_read(monkeypatch):
    monkeypatch.setattr(D, "THREAD_READS_PER_MINUTE", 0)
    client, world, _, now = on_client()
    world.sub[CID1] = [sub("@r/a", "求链接", uid="U65-a", ts=NOON - 100)]    # 只有别人的楼中楼
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    assert world.sub_calls == []                      # 额度为 0：客户端没读，service 也不读
    row = store.get(CID1)
    assert row["status"] == "flagged" and row["reason"] == service.replied_elsewhere_msg("douyin")
    monkeypatch.setattr(D, "THREAD_READS_PER_MINUTE", 20)
    now[0] += 61
    r = service.sync(client, store, c, now=NOON + 60)
    assert store.get(CID1)["status"] == "pending" and r["revived"] == 1


def test_switch_off_sync_is_unchanged():
    now = [1000.0]
    client, world, _ = make_client(clock=lambda: now[0])
    world.comments[0]["reply_count"] = "1"
    world.sub[CID1] = [sub("@r/a", "求链接", uid="U65-a", ts=NOON - 100)]
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    assert len(world.sub_calls) == 1 and store.get(CID1)["status"] == "pending"    # service 自己读
    assert store.get("@r/a") is None                  # 开关关着：库里没有楼中楼行


# ---------------------------------------------------------------- 回楼中楼（reply 的楼中楼分支）

class SubWorld(World):
    """会回楼中楼的假抖音。POST 的 comment_Id 是某串里的楼中楼 id 时按 sub_mode 回答（都记下 body、回 status_code 0）：
    ok：那串末尾加一条号主回给那条楼中楼作者的楼中楼，一级评论回复数 +1；
    to_root：加的那条回给一级评论作者（U65-root），回复数 +1——平台把回复挂错了地方；
    count_only：回复数 +1，这一串从 sub 里拿掉（之后读这串是状态 4）；
    ignored：什么都不变。
    别的请求（读、回一级评论、回一条已经不在任何一串里的楼中楼）照 World.fetch。"""

    def __init__(self):
        super().__init__()
        self.sub_mode = "ok"

    def fetch(self, url, method, body):
        if method == "POST":
            data = json.loads(body)
            for rid, items in list(self.sub.items()):
                target = next((x for x in items if x["comment_id"] == data.get("comment_Id")), None)
                if target is not None:
                    return self._answer_sub(rid, target, data)
        return super().fetch(url, method, body)

    def _answer_sub(self, rid, target, data):
        self.replies.append(data)
        if self.sub_mode != "ignored":
            for c in self.comments:
                if c["comment_id"] == rid:
                    c["reply_count"] = str(int(c["reply_count"]) + 1)
        if self.sub_mode == "count_only":
            del self.sub[rid]
        elif self.sub_mode in ("ok", "to_root"):
            to = target["user_info"]["user_id"] if self.sub_mode == "ok" else "U65-root"
            self.sub[rid].append(sub(f"@r/host{len(self.replies)}", data["text"], uid="U65-self", ts=NOON, to=to,
                                     author=True))
        return {"status": 200, "text": json.dumps({"status_code": 0})}


def sub_client(mode="ok"):
    """开关打开、会回楼中楼的客户端：CID1 下一串只有 U65-a 写的 @r/a（回复数 1）。返回 client、world 和 @r/a 那一行。"""
    world = SubWorld()
    world.sub_mode = mode
    world.comments[0]["reply_count"] = "1"
    world.sub[CID1] = [sub("@r/a", "求链接", uid="U65-a", ts=NOON - 300)]
    client, _, _ = make_client(world)
    client.configure(ON)
    row_a = next(c for c in client.list_comments(ITEM) if c["commentId"] == "@r/a")
    assert row_a["rootCommentId"] == CID1 and row_a["targetUserId"] == "U65-a"
    return client, world, row_a


def test_reply_to_a_sub_comment_posts_its_id_and_is_confirmed_by_the_new_host_reply():
    client, world, row_a = sub_client()
    client.reply(ITEM, row_a, "谢谢支持")
    assert world.replies == [{"comment_Id": "@r/a", "item_id": ITEM, "text": "谢谢支持"}]


def test_sub_reply_without_a_baseline_is_not_sent():
    client, world, row_a = sub_client()
    del world.comments[0]                                   # 一级评论从评论列表里消失了
    with pytest.raises(ChannelsError) as e:
        client.reply(ITEM, row_a, "谢谢")
    assert str(e.value) == D.NO_BASELINE_TEXT and e.value.code == D.NOT_SENT and world.replies == []


def test_sub_reply_without_its_own_id_is_not_sent():
    client, world, row_a = sub_client()
    with pytest.raises(ChannelsError) as e:
        client.reply(ITEM, dict(row_a, commentId=""), "谢谢")
    assert e.value.code == D.NOT_SENT and world.replies == []


def test_sub_reply_is_not_sent_when_the_sub_comment_is_gone():
    client, world, row_a = sub_client()
    world.sub[CID1] = [sub("@r/b", "我也要", uid="U65-b", ts=NOON - 200)]      # 回复数还是 1，但 @r/a 不在了
    with pytest.raises(ChannelsError) as e:
        client.reply(ITEM, row_a, "谢谢")
    assert str(e.value) == D.SUB_GONE_TEXT and e.value.code == D.NOT_SENT and world.replies == []


def test_sub_reply_is_not_sent_when_the_host_answered_that_person_after_the_sync():   # Review Focus 1
    client, world, row_a = sub_client()
    world.sub[CID1].append(sub("@r/h", "私信你了", uid="U65-self", ts=NOON - 100, to="U65-a", author=True))
    world.comments[0]["reply_count"] = "2"
    for checked in (False, True):
        with pytest.raises(AlreadyReplied) as e:
            client.reply(ITEM, row_a, "谢谢", person_checked=checked)
        assert not isinstance(e.value, RepliesUnreadable) and str(e.value) == D.OWNER_REPLIED_TEXT
        assert e.value.code == D.NOT_SENT
    assert world.replies == []


def test_a_host_reply_to_someone_else_does_not_stop_the_sub_reply():
    client, world, row_a = sub_client()
    world.sub[CID1].append(sub("@r/h", "回 b", uid="U65-self", ts=NOON - 100, to="U65-b", author=True))
    world.comments[0]["reply_count"] = "2"
    client.reply(ITEM, row_a, "谢谢")
    assert [r["comment_Id"] for r in world.replies] == ["@r/a"]


def test_the_freshly_read_sub_comment_wins_over_the_stored_row():
    # 行里存的作者 id、时间旧了：按这次读到的 @r/a（作者 U65-a、写于 NOON-300）认，号主之后回过 U65-a 就不发
    client, world, row_a = sub_client()
    world.sub[CID1].append(sub("@r/h", "私信你了", uid="U65-self", ts=NOON - 100, to="U65-a", author=True))
    world.comments[0]["reply_count"] = "2"
    with pytest.raises(AlreadyReplied):
        client.reply(ITEM, dict(row_a, targetUserId="U65-old", commentCreatetime=NOON), "谢谢")
    assert world.replies == []


def test_sub_reply_with_an_unreadable_thread_waits_for_a_person():
    client, world, row_a = sub_client()
    del world.sub[CID1]                                     # 发前读这串是状态 4
    with pytest.raises(RepliesUnreadable) as e:
        client.reply(ITEM, row_a, "谢谢")
    assert e.value.code == D.NOT_SENT and "打瞌睡" in str(e.value) and world.replies == []
    with pytest.raises(NeedsManualCheck) as e:              # 人看过：照发；发后这串还是读不了、回复数也没变
        client.reply(ITEM, row_a, "谢谢", person_checked=True)
    assert e.value.code is None and [r["comment_Id"] for r in world.replies] == ["@r/a"]


def test_a_partial_read_showing_the_host_answered_is_never_sent_even_after_a_person_checked():
    client, world, row_a = sub_client()
    world.sub[CID1].append(sub("@r/h", "私信你了", uid="U65-self", ts=NOON - 100, to="U65-a", author=True))
    world.comments[0]["reply_count"] = "3"                  # 回复数 3 只读到 2 条（没读全），里面就有号主回 U65-a
    for checked in (False, True):
        with pytest.raises(AlreadyReplied) as e:
            client.reply(ITEM, row_a, "谢谢", person_checked=checked)
        assert not isinstance(e.value, RepliesUnreadable) and e.value.code == D.NOT_SENT
    assert world.replies == []


def test_a_partial_read_without_the_sub_comment_judges_by_the_row():
    # 没读全、读到的部分里没有 @r/a：按行里存的作者（U65-a）和时间（NOON-300）认
    client, world, row_a = sub_client()
    world.comments[0]["reply_count"] = "3"
    world.sub[CID1] = [sub("@r/h0", "早先回的", uid="U65-self", ts=NOON - 400, to="U65-a", author=True)]
    with pytest.raises(RepliesUnreadable):                  # 号主那条早于 @r/a：不算回过，读不全要人看
        client.reply(ITEM, row_a, "谢谢")
    world.sub[CID1].append(sub("@r/h", "私信你了", uid="U65-self", ts=NOON - 100, to="U65-a", author=True))
    with pytest.raises(AlreadyReplied) as e:                # 号主在 @r/a 之后回过 U65-a：确认过也不发
        client.reply(ITEM, row_a, "谢谢", person_checked=True)
    assert not isinstance(e.value, RepliesUnreadable) and world.replies == []


def test_a_partial_read_without_the_host_needs_a_person_and_a_partial_readback_confirms():
    client, world, row_a = sub_client()
    world.comments[0]["reply_count"] = "3"                  # 只读得到 @r/a 一条
    with pytest.raises(RepliesUnreadable):
        client.reply(ITEM, row_a, "谢谢")
    assert world.replies == []
    client.reply(ITEM, row_a, "谢谢", person_checked=True)  # 发后这串仍没读全，但读到的部分里有号主回 U65-a 的新楼中楼
    assert [r["comment_Id"] for r in world.replies] == ["@r/a"]


def test_a_reply_that_lands_under_the_root_is_unconfirmed():                    # Review Focus 2
    client, world, row_a = sub_client("to_root")
    with pytest.raises(NeedsManualCheck):
        client.reply(ITEM, row_a, "谢谢")
    assert [r["comment_Id"] for r in world.replies] == ["@r/a"] and world.comments[0]["reply_count"] == "2"


def test_the_reply_count_counts_only_when_the_thread_cannot_be_reread():
    client, world, row_a = sub_client("count_only")
    client.reply(ITEM, row_a, "谢谢")                        # 不抛＝发出：这串读不了，退回「回复数 ≥ 基准 + 1」
    assert [r["comment_Id"] for r in world.replies] == ["@r/a"]


def test_nothing_seen_after_sending_is_unconfirmed():
    client, world, row_a = sub_client("ignored")
    with pytest.raises(NeedsManualCheck):
        client.reply(ITEM, row_a, "谢谢")
    assert len(world.replies) == 1


def test_an_old_host_reply_seen_again_after_sending_is_not_the_new_one():
    # 号主早先在 @r/a 之前写的、没有「回给谁」的楼中楼：发前不算回过 @r/a，发后也不能当成刚发的那条
    client, world, row_a = sub_client("ignored")
    world.sub[CID1].insert(0, sub("@r/h0", "大家好", uid="U65-self", ts=NOON - 400, to="", author=True))
    world.comments[0]["reply_count"] = "2"
    with pytest.raises(NeedsManualCheck):
        client.reply(ITEM, row_a, "谢谢")
    assert len(world.replies) == 1


@pytest.mark.parametrize("error", [AuthExpired(D.LOGIN_LOST), RiskControl(D.RISK_TEXT, code=-1), RuntimeError("意外")])
def test_any_error_while_checking_after_sending_is_unconfirmed(error):
    client, world, row_a = sub_client("ignored")
    real_send = client._send_reply

    def broken(*args, **kwargs):
        raise error

    def send_then_break(body):
        out = real_send(body)
        client.list_replies = client._reply_count = broken      # 发出之后读什么都出错
        return out

    client._send_reply = send_then_break
    with pytest.raises(NeedsManualCheck):
        client.reply(ITEM, row_a, "谢谢")
    assert len(world.replies) == 1


def test_login_lost_while_rereading_the_thread_before_sending_is_not_sent():
    client, world, row_a = sub_client()
    normal = client.http.handler

    def http(path, params):
        if path == "/aweme/v1/creator/comment/reply/list/":
            return Resp.js({"status_code": 8, "status_msg": "用户未登录"})
        return normal(path, params)

    client.http.handler = http
    with pytest.raises(AuthExpired):
        client.reply(ITEM, row_a, "谢谢", person_checked=True)
    assert world.replies == []


def test_a_root_comment_still_takes_the_top_level_path_with_the_switch_on():
    client, world, _ = sub_client()
    root = next(c for c in client.list_comments(ITEM) if c["commentId"] == CID1)
    client.reply(ITEM, root, "谢谢")                          # 串里没有号主：照旧回一级评论，回读回复数 1 → 2 确认
    assert world.replies == [{"comment_Id": CID1, "item_id": ITEM, "text": "谢谢"}]


def test_caps_say_which_platforms_make_sub_comment_rows():
    assert PLATFORM_CAPS["douyin"]["sub_comment_rows"] is True and PLATFORM_CAPS["xiaohongshu"]["sub_comment_rows"] is True
    assert not PLATFORM_CAPS["channels"].get("sub_comment_rows") and PLATFORM_CAPS["kuaishou"]["sub_comment_rows"] is True


# ---------------------------------------------------------------- 终审修复：号主那条时间认不出时宁可少回

def _host_sub_without_time(missing):
    raw = sub("@r/h", "私信你了", uid="U65-self", ts=0, to="U65-a", author=True)
    if missing:
        del raw["create_time"]
    return m(raw)


@pytest.mark.parametrize("missing", [True, False])
def test_a_host_reply_with_an_unreadable_time_counts_as_after_s(missing):
    h = _host_sub_without_time(missing)
    assert h["commentCreatetime"] == 0
    out = D.owner_replies_to([h], "U65-a", 1000, "UID-SELF")
    assert [x["commentId"] for x in out] == ["@r/h"]
    a = m(sub("@r/a", "求链接", uid="U65-a", ts=1000))
    rows = D.sub_comment_rows(root_row(), [a, h], True, "UID-SELF")
    assert [r["commentId"] for r in rows] == ["@r/a"] and rows[0]["replyCount"] == 1
    assert [x["commentId"] for x in rows[0]["levelTwoComment"]] == ["@r/h"]


def test_sub_reply_is_not_sent_when_the_host_reply_has_an_unreadable_time():
    client, world, row_a = sub_client()
    world.sub[CID1].append(sub("@r/h", "私信你了", uid="U65-self", ts=0, to="U65-a", author=True))
    world.comments[0]["reply_count"] = "2"
    with pytest.raises(AlreadyReplied) as e:
        client.reply(ITEM, row_a, "谢谢")
    assert e.value.code == D.NOT_SENT and world.replies == []


def test_an_unexpected_thread_error_is_logged_rate_limited_and_still_marks_the_thread(monkeypatch, caplog):
    import logging

    monkeypatch.setattr(service, "_warned", {})
    client, world, _, _ = on_client()

    def boom(*a, **k):
        raise TypeError("内部细节 secret-评论内容")
    monkeypatch.setattr(client, "_read_replies", boom)
    with caplog.at_level(logging.WARNING, logger="sph_reply"):
        out = client.list_comments(ITEM)
        client._threads.clear()
        client.list_comments(ITEM)                           # 同一种异常再来一次：限频，不再记
    assert out[0]["repliesError"] == "读取失败：TypeError"
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1 and "TypeError" in warns[0].getMessage()
    assert "secret" not in warns[0].getMessage()
