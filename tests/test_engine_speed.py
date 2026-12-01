"""引擎少打库：设置缓存 60 秒、发送队列 5 秒查一次（被叫醒就马上查）、同步只读摘要、只写变了的、
新评论批量写、拟稿一次读完作品、同步时间错开；外加启动时建索引的锁等待上限和失败容忍、已回复列表的稳定排序。

防重复发送和核对的规则不变（test_engine / test_service / test_flow / test_safety 照旧全过）；
这里另外确认「对话串变了」「发送中」的核对在新的同步写法下照样发生。
Storage 的测试跟 test_storage 一样跑三遍：SQLite 无前缀、SQLite 前缀 sph_、MySQL（SPH_TEST_MYSQL=1 才跑）。
"""
from __future__ import annotations

import json
import logging
import random
import re
import time
from collections import Counter

import pytest

from sph_reply import accounts as accounts_mod
from sph_reply import schema, service
from sph_reply.accounts import AccountManager
from sph_reply.client import ChannelsError
from sph_reply.config import load_config
from sph_reply.crypto import SessionCipher
from sph_reply.demo import DemoClient
from sph_reply.engine import Engine
from sph_reply.store import Storage, Store
from test_storage import NOW, _FakeMysql, storage  # noqa: F401  (storage 是 fixture)
from test_web_accounts import H, World

NOON = int(time.mktime((2026, 11, 11, 12, 0, 0, 0, 0, -1)))


class Clock:
    def __init__(self, now=NOON):
        self.now = now

    def __call__(self):
        return self.now


class SqlLog:
    """记下这个 Database 送出的每一句（all / execute / insert；one、scalar 走 all，只算一次）。"""

    def __init__(self, db):
        self.calls: list[tuple[str, tuple]] = []
        self.on = True
        for name in ("all", "execute", "insert"):
            real = getattr(db, name)

            def wrapper(sql, params=(), _real=real):
                if self.on:
                    self.calls.append((" ".join(sql.split()), tuple(params)))
                return _real(sql, params)
            setattr(db, name, wrapper)

    @property
    def sql(self) -> list[str]:
        return [s for s, _ in self.calls]

    def clear(self):
        self.calls = []

    def top(self, n=8):
        return Counter(re.sub(r"\(\?(,\?)*\)", "(?..)", s)[:140] for s in self.sql).most_common(n)


def writes_to_comments(log, table="comments"):
    return [(s, p) for s, p in log.calls if re.match(rf"(UPDATE {table}\b|INSERT\b.*\bINTO {table}\b)", s)]


class Farm:
    """假平台：posts 个作品 × per 条评论。第 k 条：k%7==0 号主回过「谢谢」；k%10==3 留了手机号；
    k%11==5 只有表情（太短）；点赞数 k%5。readCount 默认 1000。"""
    nickname = "测试号"
    finder_username = "v2_me@finder"

    def __init__(self, posts=20, per=100, now=NOON, reads=1000):
        self.now = now
        self.sent: list[tuple[str, str, str]] = []
        self.posts = [{"exportId": f"e{p}", "commentCount": per, "createTime": now - p * 3600, "readCount": reads,
                       "desc": {"description": f"作品 {p}"}} for p in range(posts)]
        self.comments = {f"e{p}": [self._comment(p, k) for k in range(per)] for p in range(posts)}

    def _c(self, cid, nick, content, ts, likes=0, replies=None, me=False):
        return {"commentId": cid, "commentNickname": nick,
                "username": self.finder_username if me else f"v2_{cid}@finder",
                "commentContent": content, "commentCreatetime": str(ts), "commentHeadurl": "https://x/" + cid,
                "commentLikeCount": likes, "levelTwoComment": replies or [], "pad": "p" * 300}

    def _comment(self, p, k):
        content = "[强][强]" if k % 11 == 5 else (f"想了解，电话 1380013{k:04d}" if k % 10 == 3 else f"第 {k} 条评论，讲得很好")
        replies = [self._c(f"r{p}_{k}", self.nickname, "谢谢", self.now - 60, me=True)] if k % 7 == 0 else []
        return self._c(f"c{p}_{k}", f"粉丝{k}", content, self.now - 3600 - k, likes=k % 5, replies=replies)

    def find(self, cid):
        return next(c for cs in self.comments.values() for c in cs if c["commentId"] == cid)

    def add_reply(self, cid, content, me=True, ts=None):
        c = self.find(cid)
        n = len(c["levelTwoComment"])
        c["levelTwoComment"] = c["levelTwoComment"] + [
            self._c(f"{cid}_r{n}", self.nickname if me else "路人", content, ts or self.now, me=me)]

    def list_posts(self, page_size=20):
        return self.posts[:page_size]

    def list_comments(self, export_id):
        return self.comments[export_id]

    def reply(self, export_id, comment, content):
        self.sent.append((export_id, comment["commentId"], content))
        self.add_reply(comment["commentId"], content)

    def check_login(self):
        pass

    def ping(self):
        pass


def cfg_for(mode="review", interval=5, min_delay=30, max_delay=30, **reply):
    cfg = load_config()
    cfg["reply"].update(mode=mode, delay_minutes=10, fallback_templates=["谢谢"], **reply)
    cfg["limits"].update(min_delay_sec=min_delay, max_delay_sec=max_delay)
    cfg["run"].update(interval_seconds=interval * 60, keepalive_seconds=120)
    return cfg


def fleet(tmp_path, client_factory, cfg):
    """一个有擁有者的号、AccountManager（不开线程、手动 tick）。返回 (manager, storage, clock, 账号 id)。"""
    storage = Storage.sqlite()
    owner = storage.create_user("boss", "{}", "老板", "admin", NOON)
    cipher = SessionCipher(tmp_path / "session.key")
    aid, _ = storage.upsert_account("channels", "v2_me@finder", "测试号", "", NOON, owner_id=owner)
    storage.save_session(aid, {"finder_username": "v2_me@finder"}, cipher, NOON)
    clock = Clock()
    m = AccountManager(storage, cfg, client_factory=client_factory, cipher=cipher, worker_id="w1", clock=clock,
                       spawn=lambda fn: fn(), completer=None)
    m.start(run_threads=False)
    return m, storage, clock, aid


# ======================= 空闲时每秒的 SQL =======================

def test_idle_engine_sql_per_second_below_0_5(tmp_path):
    """空闲的号（没有同步、没有要发的）：设置缓存 60 秒、队列 5 秒查一次、租约 30 秒续一次、保活 2 分钟一次。"""
    m, storage, clock, aid = fleet(tmp_path, lambda platform: DemoClient(NOON), cfg_for("review", interval=60))
    e = m.engine(aid)
    e.tick()                                            # 第一次同步（全量）：两条待确认，没有要发的
    assert e.synced_ok and e.last_sync_at == NOON
    log = SqlLog(storage.db)
    seconds = 1200
    for _ in range(seconds):
        clock.now += 1
        e.tick()
    assert e.last_sync_at == NOON                       # 这 20 分钟里没有同步（间隔 60 分钟）
    rate = len(log.sql) / seconds
    assert rate < 0.5, (rate, log.top())


# ======================= 设置：缓存 60 秒，网页上改了立刻生效 =======================

def test_config_change_takes_effect_immediately(tmp_path):
    assert accounts_mod.CONFIG_TTL == 60
    w = World(tmp_path)
    e1, e2, eb = (w.manager.engine(a) for a in (w.a1, w.a2, w.b1))
    assert e1.cfg()["reply"]["mode"] == "review" and eb.cfg()["reply"]["mode"] == "review"
    alice, boss = w.client("alice"), w.client("boss")

    # 这个号的设置
    r = alice.put(f"/api/accounts/{w.a1}/settings", json={"overrides": {"reply": {"mode": "auto"}}}, headers=H)
    assert r.status_code == 200, r.text
    assert e1.cfg()["reply"]["mode"] == "auto" and e2.cfg()["reply"]["mode"] == "review"
    # 我的默认设置（她所有的号）
    r = alice.put("/api/settings", json={"limits": {"per_hour": 7}}, headers=H)
    assert r.status_code == 200, r.text
    assert e1.cfg()["limits"]["per_hour"] == 7 and e2.cfg()["limits"]["per_hour"] == 7
    assert eb.cfg()["limits"]["per_hour"] != 7
    # 人设
    r = alice.put("/api/personas", json={"platform": "channels", "persona": "我是专门测试缓存的人设"}, headers=H)
    assert r.status_code == 200, r.text
    assert e2.cfg()["reply"]["persona"] == "我是专门测试缓存的人设"
    # 管理员转移负责人：按新负责人的设置算，这个号自己的设置清掉（改回「我确认后发」）
    r = boss.put(f"/api/admin/accounts/{w.a1}/owner", json={"user_id": w.bob}, headers=H)
    assert r.status_code == 200, r.text
    assert e1.cfg()["limits"]["per_hour"] != 7 and e1.cfg()["reply"]["mode"] == "review"
    assert e1.cfg()["reply"]["persona"] != "我是专门测试缓存的人设"

    # 不经过本程序、直接改库（另一个程序或手工改）：60 秒内还是缓存的旧值，过了 60 秒读到新的
    assert eb.cfg()["reply"]["mode"] == "review"        # 先读一次（上面改使用者设置时整批失效过）
    w.storage.set_setting(f"account:{w.b1}", "overrides", {"reply": {"mode": "auto"}})
    w.clock.now += 30
    assert eb.cfg()["reply"]["mode"] == "review"
    w.clock.now += 31
    assert eb.cfg()["reply"]["mode"] == "auto"


# ======================= 发送队列：5 秒查一次，被叫醒就马上查 =======================

def due_queries(log):
    return [s for s in log.sql if "status='approved' AND (send_after IS NULL" in s]


def test_due_checked_within_5_seconds_and_on_wake():
    cfg = cfg_for("review", min_delay=0, max_delay=0)
    clock, store = Clock(), Store()
    engine = Engine(store, cfg, client=DemoClient(NOON), completer=None, clock=clock, spawn=lambda fn: fn())
    engine.tick()                                       # 同步：1001、1003 待确认
    log = SqlLog(store.db)

    # 网页那边批准了 1001，但没有叫醒引擎：最多 5 秒内照样发出
    assert store.transition("1001", ("drafted",), "approved", send_after=NOON)
    for t in range(1, 5):
        clock.now = NOON + t
        engine.tick()
    assert engine.client.sent == [] and due_queries(log) == []      # 这 4 秒一次都没查队列
    clock.now = NOON + 5
    engine.tick()
    assert [s[1] for s in engine.client.sent] == ["1001"]

    clock.now = NOON + 6
    engine.tick()                                       # 刚发完一条会叫醒自己：再查一次，没有了
    log.clear()
    assert store.transition("1003", ("drafted",), "approved", send_after=NOON + 6)
    clock.now = NOON + 7
    engine.tick()
    assert [s[1] for s in engine.client.sent] == ["1001"] and due_queries(log) == []   # 没叫醒：先不查
    engine.wake()                                       # 网页批准之后叫醒
    clock.now = NOON + 8
    engine.tick()
    assert [s[1] for s in engine.client.sent] == ["1001", "1003"]

    # 恢复自动发送也会叫醒：恢复后的宽限期一过就查
    engine.set_paused(True)
    store.add(comment_id="x9", export_id="export_A", video_title="t", nickname="粉丝", content="拍得好",
              created_at=NOON, status="approved", reason="", raw={"commentId": "x9"}, seen_at=NOON)
    store.set_status("x9", "approved", draft="谢谢", ai_draft="谢谢", send_after=NOON)
    clock.now = NOON + 20
    engine.tick()
    engine.set_paused(False)                            # 过期的排程挪到 60 秒后
    log.clear()
    clock.now = NOON + 21
    engine.tick()
    assert len(due_queries(log)) == 1 and [s[1] for s in engine.client.sent] == ["1001", "1003"]
    clock.now = NOON + 81
    engine.tick()
    assert [s[1] for s in engine.client.sent][-1] == "x9"


# ======================= 同步：只读摘要、只写变了的、新评论批量写 =======================

def test_full_sync_unchanged_comments_issue_no_updates():
    client, store, cfg = Farm(posts=3, per=30), Store(), cfg_for("review")
    service.sync(client, store, cfg, now=NOON)
    service.draft(store, cfg, None, now=NOON)
    log = SqlLog(store.db)
    r = service.sync(client, store, cfg, now=NOON + 1800, force=True)
    assert r["fetched"] == 3 and r["new"] == 0 and r["closed"] == 0 and r["bad"] == 0
    assert writes_to_comments(log) == []                # 没有一条评论被重写
    assert not [s for s in log.sql if "raw_json" in s or "SELECT *" in s]     # 不读整行、不碰 raw_json
    assert not [s for s in log.sql if s.startswith("UPDATE posts SET checked_count")]   # 拉到第几条没变：不写


def test_full_sync_sql_count_small(tmp_path):
    """20 个作品 × 100 条（线上每号的量），评论都没变：一次全量同步（含拟稿、核对、记账）不超过 100 条 SQL。"""
    m, storage, clock, aid = fleet(tmp_path, lambda platform: Farm(20, 100), cfg_for("review"))
    e = m.engine(aid)
    e.tick()                                            # 第一次同步：2000 条新评论入库、拟稿
    assert len(e.store.all()) == 2000
    clock.now += 1
    log = SqlLog(storage.db)
    e.sync_now()                                        # 全量：20 个作品的评论都重拉
    assert len(log.sql) <= 100, (len(log.sql), log.top())
    assert writes_to_comments(log) == []


def test_changed_reply_still_updates_and_reconciles():
    """对话串变了照样写回；「发送中」「结果未确认」的核对照旧——包括对话串根本没变的那种。"""
    client, store, cfg = Farm(posts=1, per=9), Store(), cfg_for("auto")
    service.sync(client, store, cfg, now=NOON)
    service.draft(store, cfg, None, now=NOON)
    for cid in ("c0_1", "c0_2", "c0_4", "c0_6", "c0_8"):
        assert store.get(cid)["status"] == "approved" and store.get(cid)["draft"] == "谢谢"
    nick, user = client.nickname, client.finder_username

    # c0_1：发出去了但没记上（停在发送中），平台上看得到这条回复 → 核对成已回复
    assert store.transition("c0_1", ("approved",), "sending", sent_by="auto")
    client.add_reply("c0_1", "谢谢", ts=NOON + 100)
    # c0_2：上次发送超时（结果未确认），平台上没有 → 交还给人，不自动重发
    assert store.transition("c0_2", ("approved",), "failed", reason=service.UNCONFIRMED + "：超时")
    # c0_4：还在队列里，号主在手机上回了 → 关掉，不再自动发
    client.add_reply("c0_4", "我在手机上回了", ts=NOON + 100)
    # c0_6：只有点赞变了 → 写回点赞，状态不动
    client.find("c0_6")["commentLikeCount"] = 99
    # c0_8：发送中，平台上已经有我们的回复，上次同步也已经存下这个对话串（对话串没变）→ 也要核对
    assert store.transition("c0_8", ("approved",), "sending", sent_by="auto")
    client.add_reply("c0_8", "谢谢", ts=NOON + 120)
    eight = client.find("c0_8")
    replies, _, _ = service.thread_info(eight, nick, user, True)
    store.update_snapshot("c0_8", raw=eight, replies=replies, like_count=eight["commentLikeCount"], followup=False)

    log = SqlLog(store.db)
    r = service.sync(client, store, cfg, now=NOON + 300, force=True)
    assert r["closed"] == 3 and r["new"] == 0 and r["bad"] == 0
    one = store.get("c0_1")
    assert one["status"] == "sent" and one["sent_at"] == NOON + 100 and one["sent_by"] == "auto"
    assert any(x["is_self"] and x["content"] == "谢谢" for x in json.loads(one["replies_json"]))
    assert store.get("c0_2")["status"] == "failed" and store.get("c0_2")["reason"] == service.CHECKED_MSG
    four = store.get("c0_4")
    assert four["status"] == "skipped" and four["reason"] == "已在别处回复"
    assert store.get("c0_6")["like_count"] == 99 and store.get("c0_6")["status"] == "approved"
    assert store.get("c0_8")["status"] == "sent" and store.get("c0_8")["sent_at"] == NOON + 120
    # 只写变了的：对话串或点赞变了的 3 条刷新；c0_8 对话串没变，只有状态改了
    refreshed = sorted(p[-1] for s, p in writes_to_comments(log) if s.startswith("UPDATE comments SET raw_json"))
    assert refreshed == ["c0_1", "c0_4", "c0_6"]
    # 结果里的东西仍然能发：raw_json 跟着这一次写回换成刚拉到的
    assert json.loads(store.get("c0_6")["raw_json"])["commentLikeCount"] == 99


@pytest.mark.parametrize("before,changed_to", [("failed", "drafted"), ("failed", "approved"), ("sending", "approved")])
def test_status_changed_after_digest_still_closes_when_our_reply_is_seen(monkeypatch, before, changed_to):
    """A-I1：同步读完作品摘要（状态 failed／sending）后、处理到这条评论前，状态被别处改了（AI 改写写完 failed→drafted、
    使用者重新批准……），平台上却已经看得到我们发出的那条回复。「改成已回复」的条件更新会失败——
    这时必须落到「已在别处回复」把它关掉，不能停在 drafted／approved 让人再批准、回第二次。"""
    client, store, cfg = Farm(posts=1, per=2), Store(), cfg_for("review")
    service.sync(client, store, cfg, now=NOON)
    cid = "c0_1"
    assert store.get(cid)["status"] == "pending"
    reason = service.UNCONFIRMED + "：网络超时" if before == "failed" else ""
    store.set_status(cid, before, draft="已经发出去的那句", reason=reason)
    client.add_reply(cid, "已经发出去的那句", ts=NOON + 100)          # 平台上其实已经有了

    original = store.comment_digest

    def digest_then_changed(export_id):
        out = original(export_id)
        assert out[cid]["status"] == before
        assert store.transition(cid, (before,), changed_to, draft="AI 刚改写的新稿", ai_draft="AI 刚改写的新稿",
                                reason="")
        return out

    monkeypatch.setattr(store, "comment_digest", digest_then_changed)
    r = service.sync(client, store, cfg, now=NOON + 300, force=True)
    row = store.get(cid)
    assert row["status"] == "skipped" and row["reason"] == "已在别处回复", (row["status"], row["reason"])
    assert r["closed"] == 1 and r["bad"] == 0
    # 已关掉的评论不会再被批准、发送
    assert store.transition(cid, service.OPEN, "approved") is False


def test_sending_is_not_judged_unsent_without_the_lease():
    """多账号：租约已经被接手时，「发送中」可能是接手的程序正在发——不下「没发出去」的结论（规则不变）。"""
    client, store, cfg = Farm(posts=1, per=3), Store(), cfg_for("auto")
    service.sync(client, store, cfg, now=NOON)
    service.draft(store, cfg, None, now=NOON)
    assert store.transition("c0_1", ("approved",), "sending", sent_by="auto")
    service.sync(client, store, cfg, now=NOON + 60, force=True, can_write=lambda: False)
    assert store.get("c0_1")["status"] == "sending"
    service.sync(client, store, cfg, now=NOON + 120, force=True, can_write=lambda: True)
    assert store.get("c0_1")["status"] == "failed" and store.get("c0_1")["reason"] == service.CHECKED_MSG


def test_first_sync_batches_inserts():
    client, store, cfg = Farm(20, 100), Store(), cfg_for("review")
    cfg["leads"]["intent_keywords"] = ["了解"]
    log = SqlLog(store.db)
    r = service.sync(client, store, cfg, now=NOON)
    assert r["new"] == 2000 and r["bad"] == 0 and r["fetched"] == 20
    inserts = [s for s in log.sql if re.match(r"INSERT\b.*\bINTO comments\b", s)]
    assert 0 < len(inserts) <= 20, len(inserts)          # 每个作品一句（以前每条评论一句）
    assert not [s for s in log.sql if "WHERE account_id=? AND comment_id=?" in s]     # 不再逐条按 ID 读
    assert len(log.sql) <= 150, (len(log.sql), log.top())
    # 内容和逐条写入时一样
    rows = {row["comment_id"]: row for row in store.all()}
    assert len(rows) == 2000
    assert r["skipped"] == sum(1 for x in rows.values() if x["status"] == "skipped")
    assert r["flagged"] == sum(1 for x in rows.values() if x["status"] == "flagged")
    assert r["pending"] == sum(1 for x in rows.values() if x["status"] == "pending")
    assert r["leads"] == sum(1 for x in rows.values() if x["lead"])
    replied, phone, short, plain = rows["c4_14"], rows["c4_13"], rows["c4_16"], rows["c4_1"]
    assert (replied["status"], replied["reason"]) == ("skipped", "已经回复过")
    assert json.loads(replied["replies_json"])[0]["is_self"] is True
    assert phone["status"] == "flagged" and phone["lead"] == "phone,intent"
    assert (short["status"], short["reason"]) == ("skipped", "内容太短或只有表情")
    assert plain["status"] == "pending" and plain["like_count"] == 1 and plain["video_title"] == "作品 4"
    assert json.loads(plain["raw_json"]) == client.find("c4_1")                 # 发回复要用的原始数据完整
    assert plain["avatar"] == "https://x/c4_1" and plain["seen_at"] == NOON and plain["created_at"] == NOON - 3601
    assert service.sync(client, store, cfg, now=NOON)["new"] == 0              # 再同步一次：一条都不多


def test_batch_insert_falls_back_to_one_by_one(monkeypatch):
    """整批写不进：逐条再写，坏的那条记 bad，别的照样入库。"""
    client, store, cfg = Farm(posts=1, per=5), Store(), cfg_for("review")
    monkeypatch.setattr(store, "add_many", lambda rows: (_ for _ in ()).throw(RuntimeError("整批写失败")))
    real_add = store.add

    def add(**row):
        if row["comment_id"] == "c0_2":
            raise RuntimeError("这一条坏了")
        return real_add(**row)

    monkeypatch.setattr(store, "add", add)
    r = service.sync(client, store, cfg, now=NOON)
    assert r["new"] == 4 and r["bad"] == 1
    assert sorted(x["comment_id"] for x in store.all()) == ["c0_0", "c0_1", "c0_3", "c0_4"]


# ======================= 拟稿：作品一次读完 =======================

def test_draft_reads_posts_once():
    client, store, cfg = Farm(posts=5, per=40), Store(), cfg_for("auto", min_plays=100)
    client.posts[0]["readCount"] = 5                    # 这个作品还没到播放量门槛
    service.sync(client, store, cfg, now=NOON)
    pending = store.by_status("pending")
    log = SqlLog(store.db)
    r = service.draft(store, cfg, None, now=NOON)
    post_reads = [s for s in log.sql if s.startswith("SELECT") and re.search(r"\bFROM posts\b", s)]
    assert len(post_reads) == 1, post_reads
    waiting = sum(1 for row in pending if row["export_id"] == "e0")
    assert r["waiting"] == waiting > 0 and r["scheduled"] == len(pending) - waiting


# ======================= 同步时间错开 =======================

def test_sync_jitter_bounded():
    cfg = cfg_for("review")
    # 直接 tick、没给随机源（现有测试和命令行的用法）：不错开，第一次 tick 就同步，之后正好隔一个间隔
    plain = Engine(Store(), cfg, client=DemoClient(NOON), completer=None, clock=Clock(), spawn=lambda fn: fn())
    plain.start(run_thread=False)
    plain.tick()
    assert plain.last_sync_at == NOON and plain.next_sync_at == NOON + 300

    firsts = []
    for interval in (20, 300, 3600):
        cap = min(interval * 2 // 3, 60)
        for seed in range(30):
            clock = Clock()
            e = Engine(Store(), cfg, client=DemoClient(NOON), completer=None, clock=clock, spawn=lambda fn: fn(),
                       sync_interval=interval, jitter_rng=random.Random(seed))
            e.start(run_thread=False)
            first = e.next_sync_at
            assert NOON <= first <= NOON + cap
            firsts.append((interval, first))
            clock.now = first - 1
            e.tick()
            assert e.last_sync_at == 0                  # 还没到：不同步
            clock.now = first
            e.tick()
            assert e.last_sync_at == first and e.synced_ok
            assert first + interval <= e.next_sync_at <= first + interval + cap
            later = e.next_sync_at
            clock.now = first + 1
            e.tick()                                    # 「时钟往回调」的保护不能把错开的部分吃掉
            assert e.next_sync_at == later
    for interval in (20, 300, 3600):
        assert len({f for i, f in firsts if i == interval}) > 5          # 真的错开了

    # 同步失败后的重试也错开（在 [重试间隔, 重试间隔 + 上限] 里）
    class Down(DemoClient):
        def list_posts(self, page_size=20):
            raise ChannelsError("网络错误")

    clock = Clock()
    e = Engine(Store(), cfg, client=Down(NOON), completer=None, clock=clock, spawn=lambda fn: fn(),
               sync_interval=300, jitter_rng=random.Random(7))
    e.start(run_thread=False)
    clock.now = e.next_sync_at
    e.tick()
    assert "网络错误" in e.last_error
    assert clock.now + 60 <= e.next_sync_at <= clock.now + 120

    # 线上（每个号一条线程）不用给：start(run_thread=True) 自己错开
    live = Engine(Store(), cfg, client=DemoClient(NOON), completer=None, clock=Clock(), spawn=lambda fn: fn())
    live.start(run_thread=True)
    live.stop()
    assert live.join(5)
    assert NOON <= live.next_sync_at <= NOON + 60 and live._jitter is not None


# ======================= 数据层：摘要、批量写、作品字典（三种库） =======================

def test_comment_digest_and_batch_insert(storage):
    aid = storage.upsert_account("channels", "v2_digest@finder", "号", "", NOW)[0]
    other = storage.upsert_account("channels", "v2_other@finder", "别的号", "", NOW)[0]
    st = storage.view(aid)
    rows = [dict(comment_id=f"c{i}", export_id="e1" if i < 3 else "e2", video_title="作品", nickname=f"粉丝{i}",
                 content=f"评论{i}", created_at=NOW - i, status="pending", reason="", raw={"commentId": f"c{i}",
                                                                                           "big": "x" * 3000},
                 seen_at=NOW, avatar="", replies=[{"id": "r", "is_self": True, "content": "谢谢"}] if i == 1 else [],
                 like_count=i, followup=False, lead=["phone"] if i == 2 else [])
            for i in range(5)]
    log = SqlLog(storage.db)
    assert st.add_many(rows) == 5
    assert len(log.sql) == 1                                            # 5 条一句
    assert st.add_many(rows[:2] + [dict(rows[0], comment_id="c9")]) == 1     # 已存在的跳过
    storage.view(other).add(**dict(rows[0], comment_id="c0", export_id="e1"))   # 别的号同名的评论不相干

    log.clear()
    digest = st.comment_digest("e1")
    assert len(log.sql) == 1 and "raw_json" not in log.sql[0]
    assert sorted(digest) == ["c0", "c1", "c2", "c9"]
    one = digest["c1"]
    assert one["status"] == "pending" and one["like_count"] == 1 and one["reply_count"] == 1
    assert one["replies"] == [{"id": "r", "is_self": True, "content": "谢谢"}] and "raw_json" not in one
    assert {"reason", "draft", "ai_draft", "edited", "sent_by", "followup", "ack_replies"} <= set(one)
    by_ids = st.comment_digest_by_ids(["c3", "c4", "nope"])
    assert sorted(by_ids) == ["c3", "c4"] and by_ids["c4"]["like_count"] == 4
    full = st.get("c2")
    assert full["lead"] == "phone" and json.loads(full["raw_json"])["big"] == "x" * 3000

    st.upsert_post("e1", title="t", cover_url="", create_time=NOW, comment_count=3, read_count=42, like_count=0,
                   fav_count=0, forward_count=0, now=NOW)
    st.set_post_checked("e1", 3)
    storage.view(other).upsert_post("e9", title="t", cover_url="", create_time=NOW, comment_count=1, read_count=1,
                                    like_count=0, fav_count=0, forward_count=0, now=NOW)
    posts = st.post_map()
    assert list(posts) == ["e1"] and posts["e1"]["checked_count"] == 3 and posts["e1"]["read_count"] == 42


def test_sent_list_order_is_stable(storage):
    """已回复列表：发出时间相同的几条，MySQL 再按 (account_id, comment_id) 倒排；两种库分页都不重不漏。"""
    aids = [storage.upsert_account("channels", f"v2_s{i}@finder", f"号{i}", "", NOW)[0] for i in range(2)]
    for aid in aids:
        st = storage.view(aid)
        for i in range(6):
            cid = f"s{i}"
            st.add(comment_id=cid, export_id="e", video_title="t", nickname="n", content="好", created_at=NOW,
                   status="pending", reason="", raw={}, seen_at=NOW + i)
            st.set_status(cid, "sent", sent_at=NOW - (i // 3), sent_by="auto")
    full = [(r["account_id"], r["comment_id"]) for r in storage.list_comments("sent", limit=100)]
    assert len(full) == 12
    pages = [(r["account_id"], r["comment_id"]) for off in range(0, 12, 5)
             for r in storage.list_comments("sent", limit=5, offset=off)]
    assert pages == full
    if storage.db.dialect == "mysql":
        sent_at = {(aid, f"s{i}"): NOW - (i // 3) for aid in aids for i in range(6)}
        assert full == sorted(full, key=lambda k: (sent_at[k], k[0], k[1]), reverse=True)


# ======================= 启动时建索引：锁等待上限、失败不挡启动 =======================

def test_index_failure_does_not_stop_startup(storage, monkeypatch, caplog):
    """只影响速度的索引建不起来（锁等太久、权限、空间）：记一条日志、照常启动，下次启动再建。"""
    db = storage.db
    table, name = db.t("comments"), db.t("idx_comments_summary")
    db.execute(f"ALTER TABLE {table} DROP INDEX {name}" if db.dialect == "mysql" else f"DROP INDEX {name}")
    real = db.execute

    def broken(sql, params=()):
        # 只让建索引的那句失败（MySQL 的 CREATE TABLE IF NOT EXISTS 里也写着索引名：那一句照常）
        if name in sql and ("ADD INDEX" in sql or "CREATE INDEX" in sql):
            raise schema.DatabaseError("模拟建索引失败：Lock wait timeout exceeded")
        return real(sql, params)

    monkeypatch.setattr(db, "execute", broken)
    with caplog.at_level(logging.WARNING, logger="sph_reply.schema"):
        schema.create_all(db)                           # 不拋错
    assert any("idx_comments_summary" in rec.getMessage() for rec in caplog.records)
    assert any("索引" in e["message"] for e in storage.events(10))     # 管理员在事件里也看得到
    monkeypatch.setattr(db, "execute", real)
    have = schema._indexes(db, "comments")
    assert name not in have and db.t("idx_comments_status") in have     # 别的索引都在，查询照样能跑
    schema.create_all(db)                               # 下次启动补建
    assert name in schema._indexes(db, "comments")


class _FailingMysql(_FakeMysql):
    def __init__(self, *a, fail=(), **kw):
        super().__init__(*a, **kw)
        self.fail = fail

    def execute(self, sql, params=()):
        result = super().execute(sql, params)
        if any(word in sql for word in self.fail):
            raise schema.DatabaseError("模拟失败")
        return result


# A-M3：锁等待上限 25 秒，小于 pymysql 连线的读超时 30 秒（等锁超时由 MySQL 回错误，而不是客户端先断线）
LOCK_WAIT, LOCK_DEFAULT = "SET SESSION lock_wait_timeout = 25", "SET SESSION lock_wait_timeout = DEFAULT"


def index_ddl(fake):
    return [s for s in fake.sent if s.startswith(("ALTER", "SET SESSION"))]


def test_mysql_index_ddl_waits_at_most_25_seconds_for_locks():
    assert schema.INDEX_LOCK_WAIT == 25 < 30            # 30＝db.py 里 pymysql 的 read_timeout
    full = {"accounts": {"id", "owner_id", "attention", "invalid_reason", "last_checked_at", "last_synced_at",
                         "remark", "group_id"}, "rules": {"owner_id"}, "quick_replies": {"owner_id"},
            "invites": {"code", "max_uses", "use_count"},
            "helpers": {"auto_enabled", "wechat_running", "wechat_version", "self_username", "cert_trusted",
                         "comment_ready", "material_cap", "material_hour", "material_count", "install_dir",
                         "last_claim_at", "reread_done", "ai_per_hour", "material_per_hour", "exec_kind", "account_id", "server_account"},
            "blog_videos": {"material_status", "material_used", "material_note", "summary", "hot_comments",
                            "material_at", "material_tries", "reply_candidates", "material_refresh", "follow_at"},
            "blog_comments": {"send_now_at", "kind", "reply_comment_id", "reply_nickname", "reply_content",
                              "force_comment", "sender_wx", "sender_self", "reply_slot", "one_comment", "reply_target", "reply_person"},
            "bloggers": {"backlog", "backlog_done", "skip_commented", "reply_share", "reply_threshold",
                         "reply_people", "reply_gap_minutes", "platform", "comments_per_video",
                         "scan_minutes", "follow_hours"}}           # 新视频跟进的四列
    added = {n for _, n, _ in schema.ADDED_INDEXES}
    videos = {"PRIMARY", "uq_blog_videos_obj", "idx_blog_videos_material",
                                     "idx_blog_videos_object"}     # m8：blog_videos 的索引已经在
    uniques = {n for t, n, _ in schema.ADDED_UNIQUE_INDEXES if t == "blog_comments"}       # 回复比例：评论表的唯一键已经在
    # 缺索引：建之前先把这条连线的锁等待上限调成 25 秒（别的程序拿着表锁时最多等 25 秒），做完改回默认
    # （两张表各一句 ALTER，锁等待只调一次）
    fake = _FakeMysql(full, indexes={"comments": {"PRIMARY", "idx_comments_status"},
                                     "blog_comments": {"PRIMARY"} | uniques,
                                     "helpers": {"PRIMARY", "uq_helpers_server_account"}})
    schema.create_all(fake)
    ddl = index_ddl(fake)
    assert len(ddl) == 4 and ddl[0] == LOCK_WAIT and ddl[3] == LOCK_DEFAULT
    assert ddl[1] == ("ALTER TABLE blog_videos ADD INDEX idx_blog_videos_material (material_status, material_at),"
                      " ADD INDEX idx_blog_videos_object (object_id)")                 #
    assert ddl[2].startswith("ALTER TABLE comments ADD INDEX idx_comments_status_sent")
    # 删被取代的旧索引也一样
    legacy = _FakeMysql(full, indexes={"comments": {"PRIMARY", "idx_comments_status", "idx_comments_post"} | added,
                                       "blog_videos": videos, "blog_comments": {"PRIMARY"} | uniques,
                                       "helpers": {"PRIMARY", "uq_helpers_server_account"}})
    schema.create_all(legacy)
    assert index_ddl(legacy) == [LOCK_WAIT, "ALTER TABLE comments DROP INDEX idx_comments_post", LOCK_DEFAULT]
    # 什么都不缺：一句都不多送
    done = _FakeMysql(full, indexes={"comments": {"PRIMARY", "idx_comments_status"} | added, "blog_videos": videos,
                                 "blog_comments": {"PRIMARY"} | uniques,
                                 "helpers": {"PRIMARY", "uq_helpers_server_account"}})
    schema.create_all(done)
    assert index_ddl(done) == []
    # 建索引失败（再查还是没有）：不拋错，旧索引不删，锁等待照样改回默认
    failing = _FailingMysql(full, indexes={"comments": {"PRIMARY", "idx_comments_status", "idx_comments_post"}},
                            fail=("ADD INDEX",))
    schema.create_all(failing)
    ddl = index_ddl(failing)
    assert ddl[0] == LOCK_WAIT and ddl[-1] == LOCK_DEFAULT and not [s for s in ddl if "DROP INDEX" in s]
    # 删旧索引失败（再查还在）：也不拋错
    stuck = _FailingMysql(full, indexes={"comments": {"PRIMARY", "idx_comments_status", "idx_comments_post"} | added,
                                         "blog_videos": videos},
                          fail=("DROP INDEX",))
    schema.create_all(stuck)
    assert index_ddl(stuck)[-1] == LOCK_DEFAULT
    # 补栏位失败照旧报错：没有那一栏，程序跑不了
    broken = _FailingMysql({**full, "accounts": full["accounts"] - {"remark"}}, fail=("ADD COLUMN remark",))
    with pytest.raises(schema.DatabaseError):
        schema.create_all(broken)


def test_mysql_add_column_also_waits_at_most_25_seconds_for_locks():
    """A-M4：补栏位的 ALTER 也先把锁等待上限调成 25 秒、做完改回默认；补栏位失败照旧报错（锁等待照样改回）。"""
    full = {"accounts": {"id", "owner_id", "attention", "invalid_reason", "last_checked_at", "last_synced_at",
                         "remark", "group_id"}, "rules": {"owner_id"}, "quick_replies": {"owner_id"},
            "invites": {"code", "max_uses", "use_count"},
            "helpers": {"auto_enabled", "wechat_running", "wechat_version", "self_username", "cert_trusted",
                         "comment_ready", "material_cap", "material_hour", "material_count", "install_dir",
                         "last_claim_at", "reread_done", "ai_per_hour", "material_per_hour", "exec_kind", "account_id", "server_account"},
            "blog_videos": {"material_status", "material_used", "material_note", "summary", "hot_comments",
                            "material_at", "material_tries", "reply_candidates", "material_refresh", "follow_at"},
            "blog_comments": {"send_now_at", "kind", "reply_comment_id", "reply_nickname", "reply_content",
                              "force_comment", "sender_wx", "sender_self", "reply_slot", "one_comment", "reply_target", "reply_person"},
            "bloggers": {"backlog", "backlog_done", "skip_commented", "reply_share", "reply_threshold",
                         "reply_people", "reply_gap_minutes", "platform", "comments_per_video",
                         "scan_minutes", "follow_hours"}}           # 新视频跟进的四列
    added = {n for _, n, _ in schema.ADDED_INDEXES}
    indexes = {"comments": {"PRIMARY", "idx_comments_status"} | added,         # 索引都在：只看补栏位
               "blog_videos": {"PRIMARY", "uq_blog_videos_obj", "idx_blog_videos_material",
                                     "idx_blog_videos_object"},
               "blog_comments": {"PRIMARY"} | {n for t, n, _ in schema.ADDED_UNIQUE_INDEXES if t == "blog_comments"},
               "helpers": {"PRIMARY", "uq_helpers_server_account"}}
    missing = _FakeMysql({**full, "accounts": full["accounts"] - {"remark", "group_id"}}, indexes=indexes)
    schema.create_all(missing)
    assert index_ddl(missing) == [
        LOCK_WAIT,
        "ALTER TABLE accounts ADD COLUMN remark VARCHAR(191) CHARACTER SET utf8mb4 NOT NULL DEFAULT ''",
        "ALTER TABLE accounts ADD COLUMN group_id INT NULL, ADD KEY idx_accounts_group (group_id)",
        LOCK_DEFAULT]
    # 栏位都在：一句锁等待都不送
    done = _FakeMysql(full, indexes=indexes)
    schema.create_all(done)
    assert index_ddl(done) == []
    # 补栏位失败（例如等表锁超时）：照旧报错，锁等待在报错前改回默认
    stuck = _FailingMysql({**full, "accounts": full["accounts"] - {"remark"}}, indexes=indexes,
                          fail=("ADD COLUMN remark",))
    with pytest.raises(schema.DatabaseError):
        schema.create_all(stuck)
    assert index_ddl(stuck)[0] == LOCK_WAIT and index_ddl(stuck)[-1] == LOCK_DEFAULT
    # SQLite 没有这一句
    db = Storage.sqlite().db
    log = SqlLog(db)
    schema.create_all(db)
    assert not [s for s in log.sql if "lock_wait_timeout" in s]
