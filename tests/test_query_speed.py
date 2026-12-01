"""查询提速：/api/state 不再按号循环、补索引、统计和作品在库里聚合、/api/state 短时缓存（5 秒）。

对拍：summary、stats、posts、按号合并的发送队列，改写前的实现原样拷在下面「旧实现」一节（只当参照，产品代码里
不留），用随机造的数据（含号主自己的评论、跨午夜、各种状态、追问、线索、没有作品的评论）比对新旧结果完全一致。
统计按本地时间切日和小时：对拍用固定的时区偏移（旧实现里的 time.localtime 换成「UTC + 固定偏移」），
不依赖跑测试的机器在哪个时区。
Storage 的测试跟 test_storage 一样跑三遍：SQLite 无前缀、SQLite 前缀 sph_、MySQL（SPH_TEST_MYSQL=1 才跑）。
"""
from __future__ import annotations

import random
import time

import pytest
from fastapi.testclient import TestClient

from sph_reply import schema
from sph_reply import store as store_mod
from sph_reply.accounts import AccountManager
from sph_reply.config import load_config
from sph_reply.crypto import SessionCipher
from sph_reply.demo import DemoClient
from sph_reply.engine import Engine
from sph_reply.store import STATUSES, Storage, Store
from sph_reply import web as web_mod
from sph_reply.users import UserService
from sph_reply.web import create_app
from test_storage import NOW, storage  # noqa: F401  (storage 是 fixture)
from test_web_accounts import H, NOON, PW, Clock, World, file_cfg

_num = store_mod._num
_scope = store_mod._scope
NOT_SELF = store_mod.NOT_SELF
OPEN_STATUSES = store_mod.OPEN_STATUSES


# ======================= 旧实现（改写前的拷贝，只当参照） =======================

def old_counts(st, account_id=None):
    where, args = _scope(account_id, "account_id")
    rows = st.db.all(f"SELECT status, COUNT(*) AS n FROM {st.db.t('comments')} WHERE 1=1" + where +
                     " GROUP BY status", args)
    return {r["status"]: _num(r["n"]) for r in rows}


def old_summary(st, now, account_id=None):
    status = {s: 0 for s in STATUSES}
    status.update(old_counts(st, account_id))
    week = now - 7 * 86400
    where, args = _scope(account_id, "account_id")
    row = st.db.one(
        "SELECT"
        " SUM(CASE WHEN status='sent' AND followup=1 THEN 1 ELSE 0 END) AS followup,"
        " SUM(CASE WHEN status='sent' AND sent_by='auto' AND edited=0 AND seen_at>=? THEN 1 ELSE 0 END) AS auto_week,"
        " SUM(CASE WHEN status IN ('sent','flagged','failed') AND seen_at>=? THEN 1 ELSE 0 END) AS handled_week,"
        " SUM(CASE WHEN `lead`<>'' THEN 1 ELSE 0 END) AS leads,"
        " SUM(CASE WHEN `lead`<>'' AND lead_status='' THEN 1 ELSE 0 END) AS leads_open,"
        " SUM(CASE WHEN `lead`<>'' AND seen_at>=? THEN 1 ELSE 0 END) AS leads_today,"
        " SUM(CASE WHEN status='sent' AND sent_at>=? THEN 1 ELSE 0 END) AS sent_24h,"
        " SUM(CASE WHEN status='sent' AND sent_by='auto' AND sent_at>=? THEN 1 ELSE 0 END) AS auto_24h,"
        " SUM(CASE WHEN status='sent' AND sent_at>=? THEN 1 ELSE 0 END) AS sent_hour"
        f" FROM {st.db.t('comments')} WHERE 1=1" + where,
        (week, week, store_mod.day_start(now), now - 86400, now - 86400, now - 3600, *args)) or {}
    n = {k: _num(v) for k, v in row.items()}
    followup = n.get("followup", 0)
    handled_week = n.get("handled_week", 0)
    return {
        "status": status,
        "followup": followup,
        "todo": sum(status[s] for s in OPEN_STATUSES) + followup,
        "leads": n.get("leads", 0),
        "leads_open": n.get("leads_open", 0),
        "leads_today": n.get("leads_today", 0),
        "sent_24h": n.get("sent_24h", 0),
        "auto_24h": n.get("auto_24h", 0),
        "sent_hour": n.get("sent_hour", 0),
        "coverage": round(n.get("auto_week", 0) / handled_week, 2) if handled_week else None,
    }


def old_outcome(st, since, account_id):
    out = {"auto": 0, "manual": 0, "need": 0, "skipped": 0, "waiting": 0}
    where, args = _scope(account_id, "account_id")
    rows = st.db.all(
        f"SELECT status, sent_by, COUNT(*) AS n FROM {st.db.t('comments')} WHERE {NOT_SELF}"
        " AND created_at >= ?" + where + " GROUP BY status, sent_by", (since, *args))
    for r in rows:
        if r["status"] == "sent":
            key = "auto" if r["sent_by"] == "auto" else "manual"
        elif r["status"] == "skipped":
            key = "skipped"
        elif r["status"] in ("approved", "sending"):
            key = "waiting"
        else:
            key = "need"
        out[key] += _num(r["n"])
    out["total"] = sum(out.values())
    return out


def old_stats(st, now, days=14, account_id=None, localtime=time.localtime, day_start=store_mod.day_start):
    """旧的 Storage.stats。只有一处改动：time.localtime / store.day_start 换成参数（对拍时给固定时区的版本）。"""
    days = max(1, min(int(days), 90))
    start = day_start(now) - (days - 1) * 86400
    series = [{"date": time.strftime("%m-%d", localtime(start + i * 86400 + 43200)),
               "new": 0, "auto": 0, "manual": 0, "flagged": 0, "leads": 0} for i in range(days)]
    hours = [0] * 24
    waits = []
    fans = {}

    def slot(ts):
        if not ts or ts < start:
            return None
        i = (ts - start) // 86400
        return series[i] if i < days else None

    where, args = _scope(account_id, "account_id")
    rows = st.db.all(
        f"SELECT created_at, sent_at, status, sent_by, `lead`, nickname FROM {st.db.t('comments')}"
        f" WHERE {NOT_SELF} AND (created_at >= ? OR sent_at >= ?)" + where, (start, start, *args))
    for r in rows:
        day = slot(r["created_at"])
        if day is not None:
            day["new"] += 1
            hours[localtime(r["created_at"]).tm_hour] += 1
            if r["lead"]:
                day["leads"] += 1
            if r["status"] in ("flagged", "failed"):
                day["flagged"] += 1
            if r["nickname"]:
                fans[r["nickname"]] = fans.get(r["nickname"], 0) + 1
        if r["status"] == "sent" and r["sent_at"]:
            day = slot(r["sent_at"])
            if day is not None:
                day["auto" if r["sent_by"] == "auto" else "manual"] += 1
            if r["created_at"] and r["sent_at"] >= r["created_at"] and r["sent_at"] >= now - 7 * 86400:
                waits.append(r["sent_at"] - r["created_at"])
    waits.sort()
    middle = len(waits) // 2
    median = None if not waits else waits[middle] if len(waits) % 2 else (waits[middle - 1] + waits[middle]) // 2
    top = sorted(fans.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    return {"days": series, "hours": hours, "median_response_sec": median,
            "top_fans": [{"nickname": name, "count": count} for name, count in top],
            "outcome": old_outcome(st, now - 7 * 86400, account_id)}


def old_posts(st, account_id=None):
    where, args = _scope(account_id, "p.account_id")
    mine = "c.account_id=p.account_id AND c.export_id=p.export_id"
    comments = st.db.t("comments")
    return st.db.all(
        "SELECT p.*,"
        f" (SELECT COUNT(*) FROM {comments} c WHERE {mine}) AS seen_comments,"
        f" (SELECT COUNT(*) FROM {comments} c WHERE {mine} AND c.status='sent') AS replied,"
        f" (SELECT COUNT(*) FROM {comments} c WHERE {mine} AND c.status IN"
        "   ('flagged','failed','drafted','pending','approved','sending')) AS `open`"
        f" FROM {st.db.t('posts')} p WHERE 1=1" + where + " ORDER BY p.create_time DESC", args)


def old_queue(st, aid, limit=60):
    """旧的 Store.queue（一个号）。"""
    rows = st.db.all(
        f"SELECT comment_id, nickname, send_after, status, content, draft, video_title FROM {st.db.t('comments')}"
        " WHERE account_id=? AND status IN ('approved','sending')"
        " ORDER BY status='sending' DESC, COALESCE(send_after, 0), seen_at LIMIT ?", (aid, int(limit)))
    return [{"id": r["comment_id"], "nickname": r["nickname"], "send_after": r["send_after"],
             "sending": r["status"] == "sending", "content": r["content"], "draft": r["draft"],
             "post": r["video_title"]} for r in rows]


def old_merged_queue(st, aids, limit=60):
    """旧的 web.merged_queue：按账号 id 顺序逐号取，合并后按（正在发送优先、发送时间）稳定排序再截断。"""
    rows = []
    for aid in aids:
        rows += [{**r, "account_id": aid} for r in old_queue(st, aid, limit)]
    rows.sort(key=lambda r: (not r["sending"], r["send_after"] or 0))
    return rows[:limit]


# ======================= 随机数据 =======================

NICKS = ["", "小王", "阿美", "Lily", "lily", "老周", "晴天", "路人甲", "Zed"]
COLS = ("account_id", "comment_id", "export_id", "video_title", "nickname", "content", "created_at", "status",
        "reason", "draft", "raw_json", "seen_at", "sent_at", "send_after", "edited", "ai_draft", "avatar",
        "replies_json", "like_count", "followup", "`lead`", "sent_by", "rule_id", "updated_at", "lead_status",
        "note", "ack_replies")


def stamp(rng, now):
    """随机时间：一半均匀散在前 40 天到后 1 天；一半落在 15 分钟整点的前后 1 秒（任何时区的零点和整点都在上面）。"""
    if rng.random() < 0.5:
        return now - rng.randint(-86400, 40 * 86400)
    return (now - rng.randint(0, 40 * 86400)) // 900 * 900 + rng.choice((-1, 0, 1))


def insert_rows(st, table, cols, rows):
    for i in range(0, len(rows), 50):
        chunk = rows[i:i + 50]
        marks = ",".join("(" + ",".join("?" * len(cols)) + ")" for _ in chunk)
        st.db.execute(f"INSERT INTO {st.db.t(table)} ({', '.join(cols)}) VALUES {marks}",
                      [v for row in chunk for v in row])


def fill(st, seed=1, now=NOW, accounts=4, per=150):
    """accounts 个号，每号 per 条随机评论；作品 e0–e4 有评论，e9 没有评论，e6、e7 下的评论没有作品资料。
    等待发送的评论 seen_at 各不相同（旧的逐号队列遇到完全并列时顺序没有定义，对拍时避开）。返回账号 id。"""
    rng = random.Random(seed)
    aids = [st.upsert_account("channels", f"v2_q{seed}_{i}@finder", f"号{i}", "", now)[0] for i in range(accounts)]
    rows, posts = [], []
    for aid in aids:
        for p, export_id in enumerate(("e0", "e1", "e2", "e3", "e4", "e9")):
            posts.append((aid, export_id, f"作品{p}", "", now - (p * 7 + aid) * 3600, 10, 100, 0, 0, 0, None, now))
        for k in range(per):
            created = 0 if rng.random() < 0.02 else stamp(rng, now)
            r = rng.random()
            sent_at = (None if r < 0.35 else 0 if r < 0.4 else created + rng.randint(0, 3 * 86400) if r < 0.7
                       else created - rng.randint(1, 3600) if r < 0.8 else stamp(rng, now))
            seen = created + rng.randint(0, 2 * 86400) if rng.random() < 0.7 else stamp(rng, now)
            status = rng.choice(STATUSES)
            if status in ("approved", "sending"):
                seen = now - 20 * 86400 + k * 7 + rng.randint(0, 6)
            send_after = rng.choice((None, 0, now - 50, now + 100, now + 100, now + rng.randint(1, 900)))
            rows.append((aid, f"c{aid}_{k:04d}", f"e{rng.choice((0, 1, 2, 3, 4, 6, 7))}", f"标题{k % 3}", rng.choice(NICKS),
                         f"内容{k}", created, status,
                         "自己发的评论" if rng.random() < 0.1 else rng.choice(("", "命中关键词")),
                         "草稿", "{}", seen, sent_at, send_after, rng.randint(0, 1), "", "", "[]", 0,
                         int(rng.random() < 0.2), rng.choice(("", "", "", "phone", "phone,wechat")),
                         rng.choice(("auto", "manual", "")), None, now, rng.choice(("", "done", "invalid")), "", 0))
    insert_rows(st, "comments", COLS, rows)
    insert_rows(st, "posts", ("account_id", "export_id", "title", "cover_url", "create_time", "comment_count",
                              "read_count", "like_count", "fav_count", "forward_count", "checked_count",
                              "updated_at"), posts)
    return aids


class SqlLog:
    """记下这个 Database 实例送出的每一句 SQL（one/scalar 走 all，只算一次）。"""

    def __init__(self, db):
        self.calls = []
        self.on = True
        for name in ("all", "execute", "insert"):
            setattr(db, name, self._wrap(getattr(db, name)))

    def _wrap(self, real):
        def inner(sql, params=()):
            if self.on:
                self.calls.append((sql, tuple(params)))
            return real(sql, params)
        return inner

    def clear(self):
        self.calls = []


# ======================= 每号汇总、发送队列 =======================

def test_summaries_match_per_account_summary(storage):
    aids = fill(storage, seed=7)
    for now in (NOW, NOW - 3 * 86400 + 1234, NOW + 86400):
        got = storage.summaries(now, aids + [aids[0], 999999])      # 重复的、不存在的号也给（不存在的是全 0）
        assert set(got) == set(aids) | {999999}
        for aid in aids:
            assert got[aid] == old_summary(storage, now, aid) == storage.summary(now, account_id=aid)
        assert got[999999] == old_summary(storage, now, 999999)
        for scope in (None, aids, aids[:2], [], aids[1]):           # summary 本身（「全部」用）口径也没变
            assert storage.summary(now, account_id=scope) == old_summary(storage, now, scope)
    assert storage.summaries(NOW, []) == {}


def test_summaries_sql_count_constant(storage):
    def count(n):
        aids = [storage.upsert_account("channels", f"v2_n{n}_{i}@finder", "号", "", NOW)[0] for i in range(n)]
        for aid in aids:
            storage.view(aid).add(comment_id="1", export_id="e", video_title="t", nickname="粉丝", content="好",
                                  created_at=NOW, status="sent", reason="", raw={}, seen_at=NOW)
        log = SqlLog(storage.db)
        out = storage.summaries(NOW, aids)
        log.on = False
        assert len(out) == n and all(s["status"]["sent"] == 1 for s in out.values())
        return len(log.calls)

    small, large = count(10), count(30)
    assert small == large <= 3


def test_queue_many_matches_merged_queue(storage):
    aids = fill(storage, seed=11, accounts=5, per=80)
    for limit in (60, 7, 1):
        for subset in (aids, aids[1:3], [aids[-1]]):
            assert storage.queue_many(subset, limit) == old_merged_queue(storage, sorted(subset), limit)
    assert storage.queue_many([], 60) == []
    log = SqlLog(storage.db)
    storage.queue_many(aids, 60)
    assert len(log.calls) == 1


# ======================= /api/state、/api/accounts =======================

class Big:
    """管理员 boss 名下 n_admin 个号、成员 alice 名下 n_member 个号；每个号都用示范数据同步过一次。"""

    def __init__(self, tmp_path, n_admin, n_member=0):
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.clock = Clock()
        self.storage = Storage.sqlite()
        self.users = UserService(self.storage, clock=self.clock)
        self.boss = self.users.add_user("boss", PW, role="admin")["id"]
        self.alice = self.users.add_user("alice", PW)["id"]
        self.cipher = SessionCipher(tmp_path / "session.key")
        owners = [self.boss] * n_admin + [self.alice] * n_member
        self.aids = []
        for i, owner in enumerate(owners):
            aid, _ = self.storage.upsert_account("channels", f"v2_big{i}@finder", f"号{i}", "", NOON, owner_id=owner)
            self.storage.save_session(aid, {"finder_username": f"v2_big{i}@finder"}, self.cipher, NOON)
            self.aids.append(aid)
        self.manager = AccountManager(self.storage, file_cfg(), client_factory=lambda platform: DemoClient(NOON),
                                      cipher=self.cipher, worker_id="w1", clock=self.clock, spawn=lambda fn: fn(),
                                      completer=None)
        self.manager.start(run_threads=False)
        for aid in self.aids:
            self.manager.engine(aid).tick()
        self.app = create_app(self.manager, allowed_hosts={"testserver"}, users=self.users)

    def client(self, username):
        c = TestClient(self.app)
        assert c.post("/api/auth/login", json={"username": username, "password": PW}, headers=H).status_code == 200
        return c


def sql_for(big, user, path):
    c = big.client(user)
    assert c.get(path).status_code == 200                       # 先热一次（鉴权、各号设置的缓存）
    log = SqlLog(big.storage.db)
    r = c.get(path + ("&" if "?" in path else "?") + "fresh=1")
    log.on = False
    assert r.status_code == 200, r.text
    return len(log.calls), r.json()


def test_state_sql_count_does_not_grow_with_accounts(tmp_path):
    small, large = Big(tmp_path / "s", 3, 2), Big(tmp_path / "l", 12, 6)
    for user, path, n in (("boss", "/api/state", (5, 18)), ("alice", "/api/state", (2, 6)),
                          ("boss", "/api/accounts", (5, 18)), ("alice", "/api/accounts", (2, 6)),
                          ("boss", "/api/state?user=" + str(small.alice), (2, 6))):
        a, sa = sql_for(small, user, path)
        b, sb = sql_for(large, user, path)
        items = "accounts" if path.startswith("/api/state") else "items"
        assert (len(sa[items]), len(sb[items])) == n, path
        assert a == b, (user, path, a, b)
        assert b <= 12, (user, path, b)


def test_member_state_does_not_touch_other_accounts(w_extra):
    w = w_extra
    seen = []
    real = w.storage.summaries
    w.storage.summaries = lambda now, aids: seen.append(sorted(aids)) or real(now, aids)
    c = w.client("alice")
    log = SqlLog(w.storage.db)
    for path in ("/api/state?fresh=1", "/api/accounts?fresh=1"):
        r = c.get(path)
        assert r.status_code == 200
        items = r.json()["accounts" if "state" in path else "items"]
        assert sorted(x["account"]["id"] for x in items) == [w.a1, w.a2]
    assert seen == [[w.a1, w.a2], [w.a1, w.a2]]                 # 计数只算自己的号
    others = set(w.others)
    touched = [(s, p) for s, p in log.calls if w.storage.db.t("comments") in s and others & set(p)]
    assert touched == []                                        # 评论表的查询里一个别人的号都没有
    # 成员的号的数字和单独算的一样
    st = c.get("/api/state?fresh=1").json()
    for x in st["accounts"]:
        assert x["summary"] == w.storage.summary(w.clock.now, account_id=x["account"]["id"])


@pytest.fixture
def w_extra(tmp_path):
    """World 再给 bob 多绑几个号（号的 id 比较大，不会和查询里的其他数字撞在一起）。"""
    w = World(tmp_path)
    w.others = [w.b1]
    for i in range(6):
        w.others.append(w.bind(f"v2_bx{i}@finder", f"B{i}号", w.bob))
    return w


def test_state_cache_and_fresh_bypass(tmp_path):
    w = World(tmp_path)
    alice, bob = w.client("alice"), w.client("bob")
    first = alice.get("/api/state").json()
    log = SqlLog(w.storage.db)
    again = alice.get("/api/state").json()
    assert log.calls == []                                      # 缓存期内同一个人、同样的参数：不碰数据库
    assert again["summary"] == first["summary"] and again["accounts"] == first["accounts"]

    # 引擎或别的程序直接改了库：缓存期内还是旧数字，带 fresh=1 马上是新的，而且新结果也放进缓存
    skipped = first["summary"]["status"]["skipped"]
    assert w.storage.view(w.a1).transition("1001", ("drafted", "pending", "flagged"), "skipped")
    assert alice.get("/api/state").json()["summary"]["status"]["skipped"] == skipped
    fresh = alice.get("/api/state?fresh=1").json()
    assert fresh["summary"]["status"]["skipped"] == skipped + 1
    assert alice.get("/api/state").json()["summary"] == fresh["summary"]

    # 缓存 5 秒（A-M2：前端「上次返回后再等 4 秒」才轮询，3 秒的缓存单标签页几乎从不命中），之后自己过期；
    # 回应里的 now 每次都是现在（前端拿它对时，不能跟着缓存变旧）
    assert web_mod.STATE_CACHE_SECONDS == 5
    assert w.storage.view(w.a1).transition("1003", ("drafted", "pending", "flagged"), "skipped")
    w.clock.now += 4                                            # 下一次轮询（4 秒后）还命中
    cached = alice.get("/api/state").json()
    assert cached["summary"]["status"]["skipped"] == skipped + 1 and cached["now"] == w.clock.now
    w.clock.now += 1
    assert alice.get("/api/state").json()["summary"]["status"]["skipped"] == skipped + 2

    # 每个人、每组参数各有各的缓存
    assert [x["account"]["id"] for x in bob.get("/api/state").json()["accounts"]] == [w.b1]
    one = alice.get(f"/api/state?account={w.a2}").json()
    assert one["account"]["id"] == w.a2 and alice.get("/api/state").json()["account"] is None
    assert alice.get(f"/api/state?account={w.b1}").status_code == 404     # 看不到的号照样 404，不会从缓存漏出来
    boss = w.client("boss")
    assert len(boss.get(f"/api/state?user={w.alice}").json()["accounts"]) == 2
    assert len(boss.get("/api/state").json()["accounts"]) == 3

    # /api/accounts 也缓存
    items = alice.get("/api/accounts").json()["items"]
    log.clear()
    assert alice.get("/api/accounts").json()["items"] == items and log.calls == []
    assert alice.get("/api/accounts?fresh=1").status_code == 200 and log.calls != []


def test_single_engine_mode_is_not_cached():
    cfg = load_config()
    cfg["reply"].update(mode="review", fallback_templates=["谢谢"])
    store = Store()
    engine = Engine(store, cfg, client=DemoClient(NOON), completer=None, clock=lambda: NOON, spawn=lambda fn: fn())
    engine.tick()
    c = TestClient(create_app(engine, allowed_hosts={"testserver"}))
    first = c.get("/api/state").json()
    assert store.transition("1001", ("drafted", "pending", "flagged"), "skipped")
    assert c.get("/api/state").json()["summary"]["status"]["skipped"] == first["summary"]["status"]["skipped"] + 1


def test_write_clears_state_cache(tmp_path):
    w = World(tmp_path)
    alice, bob = w.client("alice"), w.client("bob")
    before = alice.get("/api/state").json()
    bob.get("/api/state")
    r = alice.post(f"/api/accounts/{w.a1}/comments/1001/skip", headers=H)
    assert r.status_code == 200, r.text
    after = alice.get("/api/state").json()                     # 没带 fresh：写完缓存已经清掉了
    assert after["summary"]["status"]["skipped"] == before["summary"]["status"]["skipped"] + 1
    log = SqlLog(w.storage.db)
    bob.get("/api/state")
    assert log.calls != []                                      # 整体清空：别人的缓存也清了

    # 被拒绝的写操作（4xx）也清（改的）：手动发送失败、单号同步遇到登录失效是先写了库再回 400／401，
    # 光看状态码分不出来有没有写过库
    alice.get("/api/state")
    log.clear()
    assert alice.post(f"/api/accounts/{w.b1}/comments/1001/skip", headers=H).status_code == 404
    log.clear()
    alice.get("/api/state")
    assert log.calls != []

    # 暂停、恢复（多账号的写接口）之后立刻看得到
    assert alice.post(f"/api/accounts/{w.a1}/pause", json={"paused": True}, headers=H).status_code == 200
    st = alice.get("/api/state").json()
    assert next(x for x in st["accounts"] if x["account"]["id"] == w.a1)["engine"]["paused"] is True
    assert alice.post("/api/pause", json={"paused": False}, headers=H).status_code == 200
    st = alice.get("/api/state").json()
    assert all(x["engine"]["paused"] is False for x in st["accounts"])


# ======================= 索引 =======================

def comment_indexes(st):
    """评论表上我们建的索引：{索引名: [栏位, ...]}（不含主键）。"""
    db, table = st.db, st.db.t("comments")
    out = {}
    if db.dialect == "mysql":
        rows = db.all("SELECT INDEX_NAME AS i, COLUMN_NAME AS c FROM information_schema.STATISTICS"
                      " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ? AND INDEX_NAME <> 'PRIMARY'"
                      " ORDER BY INDEX_NAME, SEQ_IN_INDEX", (table,))
        for r in rows:
            out.setdefault(r["i"], []).append(r["c"])
        return out
    for r in db.all("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ?"
                    " AND name NOT LIKE 'sqlite!_%' ESCAPE '!'", (table,)):
        out[r["name"]] = [c["name"] for c in db.all(f"PRAGMA index_info({r['name']})")]
    return out


def expected_indexes(db):
    want = {db.t("idx_comments_status"): ["account_id", "status"]}
    for table, name, cols in schema.ADDED_INDEXES:
        assert table in ("comments", "blog_videos")
        if table != "comments":             # m8 的 blog_videos 索引另在 test_blogger_material_store 里测
            continue
        want[db.t(name)] = [c.strip().strip("`") for c in cols.split(",")]
    return want


def test_added_indexes_created_on_old_db(storage):
    db = storage.db
    want = expected_indexes(db)
    must = {("status", "sent_at"), ("status", "created_at"), ("account_id", "created_at"), ("account_id", "sent_at"),
            ("account_id", "export_id", "status")}
    assert must <= {tuple(cols) for cols in want.values()}
    assert comment_indexes(storage) == want                     # 新库：建表时就有，旧的 idx_comments_post 没有了

    # 退回旧库：拿掉新索引、补回旧的 idx_comments_post；库里有资料
    aid = storage.upsert_account("channels", "v2_old@finder", "老号", "", NOW)[0]
    storage.view(aid).add(comment_id="1", export_id="e", video_title="t", nickname="粉丝", content="好",
                          created_at=NOW, status="sent", reason="", raw={}, seen_at=NOW)
    table, old = db.t("comments"), db.t("idx_comments_post")
    for name in want:
        if name != db.t("idx_comments_status"):
            db.execute(f"ALTER TABLE {table} DROP INDEX {name}" if db.dialect == "mysql" else f"DROP INDEX {name}")
    if db.dialect == "mysql":
        db.execute(f"ALTER TABLE {table} ADD INDEX {old} (account_id, export_id)")
    else:
        db.execute(f"CREATE INDEX {old} ON {table}(account_id, export_id)")
    assert comment_indexes(storage) == {db.t("idx_comments_status"): ["account_id", "status"],
                                        old: ["account_id", "export_id"]}

    schema.create_all(db)                                       # 旧库启动：补建新的，再删掉被取代的旧索引
    assert comment_indexes(storage) == want
    schema.create_all(db)                                       # 再启动一次：什么都不变，也不报错
    assert comment_indexes(storage) == want
    assert storage.view(aid).get("1")["status"] == "sent"       # 资料没动


def test_replaced_index_dropped_only_after_its_replacement_exists(storage, monkeypatch):
    """建新索引失败时，旧的 idx_comments_post 不能先被删掉（不然作品页的计数就没有索引可用了）。"""
    db = storage.db
    table, old = db.t("comments"), db.t("idx_comments_post")
    new = db.t("idx_comments_post_status")
    db.execute(f"ALTER TABLE {table} DROP INDEX {new}" if db.dialect == "mysql" else f"DROP INDEX {new}")
    if db.dialect == "mysql":
        db.execute(f"ALTER TABLE {table} ADD INDEX {old} (account_id, export_id)")
    else:
        db.execute(f"CREATE INDEX {old} ON {table}(account_id, export_id)")
    real = db.execute

    def broken(sql, params=()):
        # 只让建索引的那句失败（MySQL 的 CREATE TABLE IF NOT EXISTS 里也写着索引名，那一句照常； 前
        # 这里在 MySQL 上其实是 CREATE TABLE 先拋了错）
        if new in sql and ("ADD INDEX" in sql or "CREATE INDEX" in sql):
            raise schema.DatabaseError("模拟建索引失败")
        return real(sql, params)

    monkeypatch.setattr(db, "execute", broken)
    schema.create_all(db)           # 只影响速度的索引建不成不挡启动（记日志、下次再建），见 test_engine_speed
    monkeypatch.setattr(db, "execute", real)
    assert old in comment_indexes(storage) and new not in comment_indexes(storage)
    schema.create_all(db)
    assert old not in comment_indexes(storage) and new in comment_indexes(storage)


# ======================= 评论列表 =======================

def test_comment_list_has_no_raw_json(storage, tmp_path):
    aid = storage.upsert_account("channels", "v2_a@finder", "号", "", NOW)[0]
    storage.view(aid).add(comment_id="1", export_id="e", video_title="t", nickname="粉丝", content="好",
                          created_at=NOW, status="drafted", reason="", raw={"big": "x" * 5000}, seen_at=NOW)
    rows = storage.list_comments("all")
    assert len(rows) == 1 and "raw_json" not in rows[0]
    assert store_mod.comment_dict(rows[0])["content"] == "好"
    assert storage.view(aid).get("1")["raw_json"]               # 发送时要用的原始数据还在库里

    w = World(tmp_path)
    c = w.client("alice")
    log = SqlLog(w.storage.db)
    r = c.get("/api/comments?tab=all")
    assert r.status_code == 200 and r.json()["items"]
    listed = [s for s, _ in log.calls if w.storage.db.t("comments") in s and "LIMIT" in s]
    assert listed and all("raw_json" not in s and "c.*" not in s for s in listed)


TAB_RULES = {
    "todo": lambda r: r["status"] in ("flagged", "failed", "drafted", "pending") or (r["status"] == "sent" and r["followup"]),
    "queue": lambda r: r["status"] in ("approved", "sending"),
    "sent": lambda r: r["status"] == "sent",
    "skipped": lambda r: r["status"] == "skipped",
    "leads": lambda r: r["lead"] != "",
    "followup": lambda r: r["status"] == "sent" and r["followup"],
    "all": lambda r: True,
}


def test_tab_filters_unchanged(storage):
    """筛选的写法为了 SQLite 的执行计划改过（不限账号时 status 加一元 +），筛出来的评论和条数不能变。"""
    aids = fill(storage, seed=17, accounts=3, per=150)
    rows = storage.db.all(f"SELECT account_id, comment_id, status, followup, `lead` FROM {storage.db.t('comments')}")
    for tab, rule in TAB_RULES.items():
        for scope in (None, aids[:2], aids[1]):
            mine = {aids[1]} if scope == aids[1] else set(scope or aids)
            want = sorted((r["account_id"], r["comment_id"]) for r in rows if r["account_id"] in mine and rule(r))
            got = storage.list_comments(tab, limit=10_000, account_id=scope)
            assert sorted((r["account_id"], r["comment_id"]) for r in got) == want, (tab, scope)
            assert storage.count_comments(tab, account_id=scope) == len(want), (tab, scope)
    sent = [r["sent_at"] for r in storage.list_comments("sent", limit=10_000)]   # 已回复按发出时间新的在前，没有时间的在最后
    assert sent == sorted(sent, key=lambda v: (v is not None, v or 0), reverse=True)


def test_sqlite_plans_use_the_new_indexes():
    """SQLite 没有统计信息：确认几条主要查询走的是想要的索引，不会挑 status 开头的索引去一行行回表。"""
    st = Storage.sqlite()
    aids = fill(st, seed=19, accounts=3, per=60)
    db = st.db

    def plan(fn):
        seen = []
        real = db.all
        db.all = lambda sql, params=(): seen.append((sql, params)) or real(sql, params)
        try:
            fn()
        finally:
            db.all = real
        return [" | ".join(r["detail"] for r in real("EXPLAIN QUERY PLAN " + s, p)) for s, p in seen]

    sent = plan(lambda: st.list_comments("sent", limit=50))[0]
    assert "idx_comments_status_sent" in sent and "ORDER BY" not in sent       # 顺着索引倒着读，读够就停
    for tab in ("todo", "followup", "all", "leads"):        # 不限账号、条件用不上索引：顺着表读一遍，不按索引顺序回表
        listed, = plan(lambda: st.list_comments(tab, limit=50))
        counted, = plan(lambda: st.count_comments(tab))
        assert listed.startswith("SCAN c |") and "MULTI-INDEX OR" not in listed, (tab, listed)
        assert "COVERING INDEX" in counted, (tab, counted)                     # 计数只读覆盖索引
    summary = plan(lambda: st.summaries(NOW, aids))
    assert all("COVERING INDEX" in p for p in summary), summary
    member = plan(lambda: st.stats(NOW, 14, account_id=aids[:2], tz_offset=0))
    assert member and all("idx_comments_status_sent" not in p for p in member), member   # 限定账号走 (account_id, …)
    assert "COVERING INDEX idx_comments_post_status" in plan(lambda: st.posts())[0]
    st.close()


def test_comment_count_only_on_first_page(tmp_path):
    w = World(tmp_path)
    c = w.client("alice")
    log = SqlLog(w.storage.db)
    first = c.get("/api/comments?tab=all").json()
    counted = [s for s, _ in log.calls if "COUNT(*)" in s]
    assert first["total"] == len(first["items"]) >= 3 and len(counted) == 1
    log.clear()
    page = c.get("/api/comments?tab=all&offset=1&limit=2").json()
    assert [x["id"] for x in page["items"]] == [x["id"] for x in first["items"][1:3]]
    assert page["total"] is None                                # 之后的页不再数一遍：前端沿用第一页的总数
    assert [s for s, _ in log.calls if "COUNT(*)" in s] == []
    assert c.get("/api/comments?tab=all&offset=-3").json()["total"] == first["total"]     # 负数当 0
    assert c.get("/api/comments?tab=all&offset=abc").status_code == 400


# ======================= 统计 =======================

OFFSETS = (8 * 3600, 0, -5 * 3600, 5 * 3600 + 1800, 5 * 3600 + 2700)     # 北京、UTC、纽约冬令时、印度、尼泊尔


def fixed(off):
    return (lambda ts: time.gmtime(ts + off)), (lambda now: now - (now + off) % 86400)


def test_stats_aggregated_matches_old(storage):
    aids = fill(storage, seed=3, accounts=4, per=200)
    mysql = storage.db.dialect == "mysql"                      # 远程库每句要几十毫秒：少对几组
    offsets = OFFSETS[:2] if mysql else OFFSETS
    for off in offsets:
        lt, ds = fixed(off)
        midnight = ds(NOW)
        nows = (NOW, midnight, midnight - 1) if mysql else (NOW, midnight, midnight - 1, midnight + 1,
                                                             midnight + 3600 - 1, NOW - 9 * 86400)
        for now in nows:
            for days in ((1, 14) if mysql else (1, 2, 7, 8, 14, 30)):
                for scope in ((None, aids[:2]) if mysql else (None, aids, aids[:2], aids[3], [])):
                    got = storage.stats(now, days, account_id=scope, tz_offset=off)
                    want = old_stats(storage, now, days, scope, localtime=lt, day_start=ds)
                    assert got == want, (off, now, days, scope)
    # 天数超出范围照旧夹到 1–90
    lt, ds = fixed(OFFSETS[0])
    for days in (0, -3, 91, 500):
        assert storage.stats(NOW, days, tz_offset=OFFSETS[0]) == old_stats(storage, NOW, days, localtime=lt, day_start=ds)


def test_stats_default_uses_local_time_of_this_machine(storage):
    """不给偏移时按本机时区（线上是北京时间）。和显式给「本机此刻的偏移」完全一样。"""
    aids = fill(storage, seed=5, accounts=2, per=80)
    for now in (NOW, store_mod.day_start(NOW), store_mod.day_start(NOW) - 1):
        off = store_mod.local_offset(now)
        assert storage.stats(now, 14, account_id=aids) == storage.stats(now, 14, account_id=aids, tz_offset=off)
        assert storage.view(aids[0]).stats(now, 7) == storage.stats(now, 7, account_id=aids[0], tz_offset=off)
        if not time.daylight:                                  # 本机没有夏令时（例如中国）：和旧实现逐项一样
            assert storage.stats(now, 14, account_id=aids) == old_stats(storage, now, 14, aids)


def test_stats_reads_few_rows(storage):
    aids = fill(storage, seed=9, accounts=3, per=200)
    for scope in (None, aids[:2]):
        log = SqlLog(storage.db)
        storage.stats(NOW, 14, account_id=scope, tz_offset=OFFSETS[0])
        log.on = False
        assert 0 < len(log.calls) <= 4
        for sql, _ in log.calls:                                # 每一句都在库里聚合或带 LIMIT，不再把评论一行行拉回来
            assert "GROUP BY" in sql.upper() or " LIMIT " in sql.upper(), sql


# ======================= 作品 =======================

def test_posts_aggregate_matches_old(storage):
    aids = fill(storage, seed=13, accounts=3, per=120)
    for scope in (None, aids, aids[:1], aids[2], []):
        got = storage.posts(scope)
        want = old_posts(storage, scope)
        key = lambda p: (-p["create_time"], p["account_id"], p["export_id"])    # noqa: E731
        assert sorted(got, key=key) == sorted(want, key=key)
        assert [key(p) for p in got] == sorted(key(p) for p in got)            # 新的连并列也排得稳定
        assert all(type(p[k]) is int for p in got for k in ("seen_comments", "replied", "open"))
    assert any(p["seen_comments"] == 0 for p in storage.posts(None))          # 没有评论的作品也在，计数是 0
    log = SqlLog(storage.db)
    storage.posts(aids)
    assert len(log.calls) == 1 and "SELECT COUNT(*)" not in log.calls[0][0]  # 不再每个作品跑相关子查询
