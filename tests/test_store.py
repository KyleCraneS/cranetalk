import sqlite3
import threading
import time

import pytest

from sph_reply.config import load_config, merge_config, validate_patch
from sph_reply.store import Store

NOW = 1_800_000_000

OLD_SCHEMA = """
CREATE TABLE comments (
    comment_id  TEXT PRIMARY KEY,
    export_id   TEXT NOT NULL,
    video_title TEXT NOT NULL DEFAULT '',
    nickname    TEXT NOT NULL DEFAULT '',
    content     TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL,
    reason      TEXT NOT NULL DEFAULT '',
    draft       TEXT NOT NULL DEFAULT '',
    raw_json    TEXT NOT NULL DEFAULT '{}',
    seen_at     INTEGER NOT NULL DEFAULT 0,
    sent_at     INTEGER
);
"""


def add(store, cid="c1", status="pending", **kw):
    args = dict(comment_id=cid, export_id="e", video_title="t", nickname="n", content="内容",
                created_at=NOW, status=status, reason="", raw={"commentId": cid}, seen_at=NOW)
    args.update(kw)
    return store.add(**args)


# ---- 升级旧库 ----

@pytest.mark.skip(reason="多账号改版：旧库不再就地升级，Store(path) 打开旧文件改为拋 StorageError"
                         "（见 test_storage.py）；升级规则（含 drafted 的 ai_draft=draft）交给 sph-reply migrate")
def test_old_database_is_upgraded_in_place(tmp_path):
    p = tmp_path / "old.db"
    db = sqlite3.connect(p)
    db.executescript(OLD_SCHEMA)
    db.execute("INSERT INTO comments (comment_id, export_id, status, draft) VALUES ('c1','e','drafted','旧回复')")
    db.commit()
    db.close()

    s = Store(p)
    row = s.get("c1")
    assert row["draft"] == "旧回复" and row["status"] == "drafted"
    assert row["edited"] == 0 and row["send_after"] is None and row["lead"] == ""
    assert row["ai_draft"] == "旧回复"       # 旧版里「待确认」的草稿都是 AI 拟的，升级后不该被当成人工改写
    assert s.rules() == [] and s.get_setting("x", 7) == 7
    Store(p)    # 第二次打开不报错


# ---- 状态与排程 ----

def test_due_returns_only_approved_rows_whose_time_has_come():
    s = Store()
    for cid in "abc":
        add(s, cid, "approved")
    add(s, "d", "drafted")
    s.set_status("a", "approved", send_after=NOW + 60)
    s.set_status("b", "approved", send_after=NOW - 1)
    assert [r["comment_id"] for r in s.due(NOW)] == ["c", "b"]
    assert [r["comment_id"] for r in s.due(NOW + 60)] == ["c", "b", "a"]


def test_transition_only_applies_from_allowed_status():
    s = Store()
    add(s, "a", "pending")
    assert s.transition("a", ("pending",), "drafted", draft="x") is True
    assert s.transition("a", ("pending",), "approved") is False
    row = s.get("a")
    assert row["status"] == "drafted" and row["draft"] == "x"


def test_set_status_keeps_send_after_unless_told_to_clear():
    s = Store()
    add(s, "a", "approved")
    s.set_status("a", "approved", send_after=NOW)
    s.set_status("a", "approved", draft="y")
    assert s.get("a")["send_after"] == NOW
    s.set_status("a", "drafted", send_after=None)
    assert s.get("a")["send_after"] is None


def test_bump_overdue_moves_only_past_due_rows():
    s = Store()
    add(s, "a", "approved")
    add(s, "b", "approved")
    s.set_status("a", "approved", send_after=NOW - 500)
    s.set_status("b", "approved", send_after=NOW + 500)
    s.bump_overdue(NOW, NOW + 60)
    assert s.get("a")["send_after"] == NOW + 60 and s.get("b")["send_after"] == NOW + 500


def test_update_snapshot_stores_thread_and_followup():
    s = Store()
    add(s, "a", "sent")
    replies = [{"id": "r1", "nickname": "粉丝", "content": "那周末呢", "created_at": NOW, "is_self": False}]
    s.update_snapshot("a", raw={"commentId": "a", "x": 1}, replies=replies, like_count=3, followup=True)
    d = s.comment_dict(s.get_full("a"))
    assert d["replies"] == replies and d["like_count"] == 3 and d["followup"] is True


# ---- 列表与统计 ----

def seed_mixed(s):
    add(s, "p", "pending", created_at=NOW - 6)
    add(s, "d", "drafted", created_at=NOW - 5, content="定投多久合适")
    add(s, "q", "approved", created_at=NOW - 4)
    add(s, "s", "sent", created_at=NOW - 3)
    add(s, "k", "skipped", created_at=NOW - 2)
    add(s, "f", "flagged", created_at=NOW - 1, lead=["phone"], nickname="老李")
    s.set_status("s", "sent", sent_at=NOW - 100, sent_by="auto")
    s.set_status("q", "approved", send_after=NOW + 300)


def test_list_comments_by_tab_and_search():
    s = Store()
    seed_mixed(s)
    ids = lambda tab, q="": [r["comment_id"] for r in s.list_comments(tab, q)]
    assert ids("todo") == ["f", "d", "p"]
    assert ids("queue") == ["q"]
    assert ids("sent") == ["s"]
    assert ids("skipped") == ["k"]
    assert ids("leads") == ["f"]
    assert len(ids("all")) == 6
    assert ids("all", "定投") == ["d"]
    assert ids("all", "老李") == ["f"]
    assert ids("all", "100%") == []
    with pytest.raises(ValueError):
        s.list_comments("nope")


def test_followup_on_sent_comment_counts_as_todo():
    s = Store()
    add(s, "s", "sent")
    s.update_snapshot("s", raw={}, replies=[{"id": "r1"}, {"id": "r2"}], like_count=0, followup=True)   # 号主回了，粉丝又追问
    assert [r["comment_id"] for r in s.list_comments("todo")] == ["s"]
    assert s.summary(NOW)["todo"] == 1


def test_summary_counts_and_coverage():
    s = Store()
    seed_mixed(s)
    m = s.summary(NOW)
    assert m["status"] == {"pending": 1, "drafted": 1, "approved": 1, "sending": 0, "sent": 1, "skipped": 1,
                           "flagged": 1, "failed": 0}
    assert m["todo"] == 3 and m["leads"] == 1
    assert m["sent_24h"] == 1 and m["sent_hour"] == 1 and m["auto_24h"] == 1
    assert m["coverage"] == 0.5          # 自动发出 1 条 / (已发 1 + 需人工 1)
    assert Store().summary(NOW)["coverage"] is None


def test_stats_series_hours_response_time_and_top_fans():
    noon = int(time.mktime((2026, 11, 11, 12, 0, 0, 0, 0, -1)))
    s = Store()
    add(s, "a", created_at=noon - 3600, nickname="小王")                         # 今天 11:00
    add(s, "b", "sent", created_at=noon - 86400, nickname="小王")                # 昨天 12:00，10 分钟后自动回复
    s.set_status("b", "sent", sent_at=noon - 86400 + 600, sent_by="auto")
    add(s, "c", "sent", created_at=noon - 86400 - 7200, nickname="阿美")         # 昨天 10:00，今天才手动回复
    s.set_status("c", "sent", sent_at=noon - 1800, sent_by="manual")
    add(s, "d", "flagged", created_at=noon - 2 * 86400, lead=["phone"], nickname="老李")
    add(s, "me", "skipped", created_at=noon - 100, reason="自己发的评论", nickname="我")
    add(s, "old", created_at=noon - 40 * 86400)

    st = s.stats(noon, days=3)
    assert [d["date"] for d in st["days"]] == ["11-09", "11-10", "11-11"]
    assert [d["new"] for d in st["days"]] == [1, 2, 1]
    assert [d["auto"] for d in st["days"]] == [0, 1, 0]
    assert [d["manual"] for d in st["days"]] == [0, 0, 1]
    assert st["days"][0]["flagged"] == 1 and st["days"][0]["leads"] == 1
    assert st["hours"][10] == 1 and st["hours"][11] == 1 and st["hours"][12] == 2 and sum(st["hours"]) == 4
    assert st["median_response_sec"] == 46200
    assert st["top_fans"][0] == {"nickname": "小王", "count": 2}

    empty = Store().stats(noon)
    assert empty["median_response_sec"] is None and len(empty["days"]) == 14 and empty["top_fans"] == []


def test_counts_keeps_old_shape():
    s = Store()
    add(s)
    s.set_status("c1", "sent", sent_at=NOW)
    assert s.counts() == {"sent": 1} and s.sent_times(NOW - 10) == [NOW]


# ---- 规则、话术、范例、设置、事件、作品 ----

def test_rules_crud_and_hits():
    s = Store()
    rid = s.rule_add(["多少钱", "价格"], ["价格在主页置顶视频里"], "ai")
    s.rule_add(["地址"], ["杭州西湖边", "西湖边，主页有定位"], "exact")
    rules = s.rules()
    assert rules[0] == {"id": rid, "keywords": ["多少钱", "价格"], "answers": ["价格在主页置顶视频里"],
                        "mode": "ai", "enabled": True, "hits": 0, "shared": False}
    s.rule_hit(rid)
    assert s.rule_update(rid, answers=["看置顶"], enabled=False) is True
    assert s.rules()[0]["answers"] == ["看置顶"] and s.rules()[0]["hits"] == 1
    assert [r["keywords"] for r in s.rules(enabled_only=True)] == [["地址"]]
    assert s.rule_delete(rid) is True and s.rule_delete(rid) is False
    assert s.rule_update(999, mode="ai") is False


def test_quick_replies_crud():
    s = Store()
    a = s.quick_add("感谢支持")
    s.quick_add("谢谢喜欢")
    assert [q["text"] for q in s.quick_replies()] == ["感谢支持", "谢谢喜欢"]
    assert s.quick_delete(a) is True
    assert [q["text"] for q in s.quick_replies()] == ["谢谢喜欢"]


def test_examples_newest_first_and_one_per_comment():
    s = Store()
    s.example_add("评论1", "回复1", "c1", now=NOW)
    s.example_add("评论2", "回复2", "c2", now=NOW + 1)
    s.example_add("评论1", "回复1改", "c1", now=NOW + 2)
    ex = s.examples(10)
    assert [(e["comment"], e["reply"]) for e in ex] == [("评论1", "回复1改"), ("评论2", "回复2")]
    assert s.example_delete(ex[0]["id"]) is True
    assert len(s.examples(10)) == 1
    assert len(s.examples(0)) == 0


def test_settings_roundtrip():
    s = Store()
    assert s.get_setting("overrides", {}) == {}
    s.set_setting("overrides", {"reply": {"mode": "auto"}})
    assert s.get_setting("overrides", {}) == {"reply": {"mode": "auto"}}


def test_events_newest_first_and_pruned():
    s = Store()
    for i in range(1105):
        s.log("info", f"事件{i}", NOW + i)
    ev = s.events(5)
    assert [e["message"] for e in ev] == ["事件1104", "事件1103", "事件1102", "事件1101", "事件1100"]
    assert len(s.events(5000)) <= 1000


def test_posts_upsert_keeps_checked_count_and_reports_reply_stats():
    s = Store()
    post = dict(title="露营", cover_url="u", create_time=NOW, comment_count=2, read_count=50,
                like_count=3, fav_count=1, forward_count=0)
    s.upsert_post("e", now=NOW, **post)
    assert s.get_post("e")["checked_count"] is None
    s.set_post_checked("e", 2)
    s.upsert_post("e", now=NOW + 1, **{**post, "comment_count": 5, "read_count": 80})
    p = s.get_post("e")
    assert p["checked_count"] == 2 and p["comment_count"] == 5 and p["read_count"] == 80
    add(s, "a", "sent")
    add(s, "b", "flagged")
    row = s.posts()[0]
    assert row["replied"] == 1 and row["open"] == 1 and row["seen_comments"] == 2


def test_store_can_be_used_from_another_thread(tmp_path):
    s = Store(tmp_path / "t.db")
    errors = []

    def work():
        try:
            add(s, "from-thread")
        except Exception as e:      # pragma: no cover - 失败时才走到
            errors.append(e)

    t = threading.Thread(target=work)
    t.start()
    t.join()
    assert errors == [] and s.has("from-thread")


# ---- 设置合并与校验 ----

def test_merge_config_overrides_without_touching_the_base():
    base = load_config()
    merged = merge_config(base, {"reply": {"mode": "auto"}, "limits": {"per_day": 5}})
    assert merged["reply"]["mode"] == "auto" and merged["limits"]["per_day"] == 5
    assert merged["limits"]["per_hour"] == base["limits"]["per_hour"]
    assert base["reply"]["mode"] == "review"


def test_validate_patch_cleans_values():
    out = validate_patch({"reply": {"mode": "delay", "delay_minutes": "15", "banned_words": "加微信，私聊\n私聊, "},
                          "limits": {"per_day": 50}})
    assert out == {"reply": {"mode": "delay", "delay_minutes": 15, "banned_words": ["加微信", "私聊"]},
                   "limits": {"per_day": 50}}


@pytest.mark.parametrize("patch", [
    {"ai": {"model": "x"}},
    {"reply": {"nope": 1}},
    {"reply": {"mode": "yolo"}},
    {"reply": {"delay_minutes": 0}},
    {"reply": {"delay_minutes": "abc"}},
    {"reply": {"persona": ""}},
    {"limits": {"per_day": True}},
    {"notify": {"webhook_url": "ftp://x"}},
    {"reply": "delay"},
    "delay",
])
def test_validate_patch_rejects_bad_input(patch):
    with pytest.raises(ValueError):
        validate_patch(patch)


def test_delay_mode_is_valid_in_config_file(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[reply]\nmode = "delay"\ndelay_minutes = 3\n', encoding="utf-8")
    cfg = load_config(p)
    assert cfg["reply"]["mode"] == "delay" and cfg["reply"]["delay_minutes"] == 3


# ---- 标成已回复（人在平台上看到了这条回复）----

def test_mark_seen_sent_only_moves_unconfirmed_or_ignored_with_sent_by():
    s = Store()

    def put(cid, status, reason, sent_by=""):
        add(s, cid, "pending")
        s.set_status(cid, status, reason=reason, sent_by=sent_by)

    def mark(cid, allow=True):
        return s.mark_seen_sent(cid, sent_at=NOW + 5, sent_by="confirmed", allow_ignored=allow)

    put("u", "failed", "结果未确认：x", "manual")
    assert mark("u") is True
    row = s.get("u")
    assert row["status"] == "sent" and row["sent_by"] == "confirmed" and row["sent_at"] == NOW + 5
    assert row["reason"] == ""

    put("checked", "failed", "已核对：微信那边没有这条回复，可以重新发送")
    assert mark("checked") is False
    assert s.get("checked")["status"] == "failed"

    put("ign", "skipped", "手动忽略", "manual")
    assert mark("ign", False) is False and s.get("ign")["status"] == "skipped"
    assert mark("ign", True) is True and s.get("ign")["status"] == "sent"

    put("ign0", "skipped", "手动忽略", "")
    assert mark("ign0") is False and s.get("ign0")["status"] == "skipped"

    for cid, status in (("sg", "sending"), ("st", "sent"), ("dr", "drafted")):
        put(cid, status, "结果未确认：x", "auto")
        assert mark(cid) is False and s.get(cid)["status"] == status
