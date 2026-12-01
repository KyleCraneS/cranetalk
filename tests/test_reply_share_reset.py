"""评论博主回复比例：比例改成 100 时没发的评论改回重写、各重置路径处理兄弟行（设计 5.5、5.2 第 10 条）。
只用 SQLite、假对象。"""
import json

import pytest

from sph_reply.blogger_service import BLIND_NOTES, READ_FAIL_REASON, REPLY_ALL_RESET, REPLY_REPICK
from sph_reply.db import DatabaseError
from test_blogger_material import NOON, cheap_scrypt  # noqa: F401  (autouse fixture)
from test_blogger_reply_draft import Rng, cand, env, setup_video  # noqa: F401  (env 是 fixture)
from test_web_bloggers import H, World, ready_helper


def five():
    return [cand(i) for i in range(1, 6)]


@pytest.fixture
def env_web(tmp_path):
    """alice 的一台电脑和一个博主（比例默认 50）；读视频开着（有素材目录、有看图 AI），电脑会收集素材。"""
    w = World(tmp_path)
    w.web = w.client("alice")
    w.hid, _bearer, w.bid = ready_helper(w, w.web)
    w.service.material_dir = tmp_path / "material"
    w.service.vision = lambda: (lambda system, user, images: "摘要")
    w.store.set_material_cap(w.hid, True)
    yield w
    w.storage.close()


def _t(w, name):
    return w.store.db.t(name)


def video(w, oid, cands=None, status="ready"):
    vid = w.store.add_video(w.bid, oid, NOON, "n-" + oid, "文案", NOON)
    w.store.db.execute(
        f"UPDATE {_t(w, 'blog_videos')} SET material_status = ?, reply_candidates = ?, summary = '摘要', found_at = ?"
        f" WHERE id = ?", (status, json.dumps(five() if cands is None else cands, ensure_ascii=False), NOON - 999, vid))
    return vid


def add(w, vid, status, *, slot=0, kind="comment", target="", nick="", reason="", approved_by=None, send_now_at=0,
        blogger=None, helper=None, owner=None):
    return w.store.db.insert(
        f"INSERT INTO {_t(w, 'blog_comments')} (owner_id, blogger_id, video_id, helper_id, content, status, reason,"
        f" created_at, kind, reply_comment_id, reply_nickname, reply_content, reply_slot, approved_by, send_now_at,"
        f" claimed_at) VALUES (?, ?, ?, ?, '写好的稿', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (owner or w.alice, blogger or w.bid, vid, helper or w.hid, status, reason, NOON, kind, target, nick,
         "热评" if target else "", slot, approved_by, send_now_at, NOON - 5))


def get(w, cid):
    return w.store.get_comment(cid)


def patch(w, **body):
    r = w.web.patch(f"/api/bloggers/{w.bid}", json=body, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def events(w):
    return [e["message"] for e in w.storage.events(50)]


# ---- 改成 100 ----

def test_switch_to_all_rewrites_unsent(env_web):
    w = env_web
    approved = add(w, video(w, "o1"), "approved", approved_by=w.alice, send_now_at=NOON)     # 人批准过的一级评论
    drafted = add(w, video(w, "o2"), "drafted", kind="reply", target="c1", nick="人1")
    sending = add(w, video(w, "o3"), "sending", kind="reply", target="c2", nick="人2")
    sent = add(w, video(w, "o4"), "sent")
    before = {c: dict(get(w, c)) for c in (sending, sent)}
    assert patch(w, reply_share=100)["rewritten"] == 2
    for cid in (approved, drafted):
        c = get(w, cid)
        assert (c["status"], c["reason"], c["kind"], c["content"]) == ("pending", REPLY_ALL_RESET, "comment", "")
        assert (c["reply_comment_id"], c["reply_nickname"], c["reply_content"]) == ("", "", "")
        assert (c["approved_by"], c["send_now_at"], c["claimed_at"]) == (None, 0, 0)
    assert {c: dict(get(w, c)) for c in (sending, sent)} == before                         # 正在发送、已发出的不动
    assert any("改成只回复" in m and "2 条" in m for m in events(w))


def test_switch_to_all_overwrites_repick_reason(env_web):
    """主行是「要回复的评论不在了，换一个人重写」（kind='reply'、目标已清）：改 100 后原因要覆写，kind 回 comment，
    不然写稿时会当成已经定下回复目标（控制者补充 1）。"""
    w = env_web
    cid = add(w, video(w, "o1"), "pending", kind="reply", reason=REPLY_REPICK)
    assert patch(w, reply_share=100)["rewritten"] == 1
    c = get(w, cid)
    assert (c["status"], c["reason"], c["kind"]) == ("pending", REPLY_ALL_RESET, "comment")


def test_switch_to_all_deletes_unsent_siblings(env_web):
    w = env_web
    vid = video(w, "o1")
    main = add(w, vid, "drafted", kind="reply", target="c1", nick="人1")
    s1 = add(w, vid, "pending", slot=1, kind="reply", target="c2", nick="人2")
    s2 = add(w, vid, "approved", slot=2, kind="reply", target="c3", nick="人3")
    s3 = add(w, vid, "sent", slot=3, kind="reply", target="c4", nick="人4")
    assert patch(w, reply_share=100)["rewritten"] == 1
    assert get(w, s1) is None and get(w, s2) is None                                       # 没发的兄弟行删掉
    kept = get(w, s3)
    assert (kept["status"], kept["reply_comment_id"], kept["reply_nickname"]) == ("sent", "c4", "人4")
    m = get(w, main)
    assert (m["status"], m["kind"], m["reply_comment_id"]) == ("pending", "comment", "")


def test_switch_to_all_keeps_siblings_of_sent_main(env_web):
    """主行已发出（回复、一级评论各一个）的视频不重写，它的没发兄弟行留着；主行要重写的视频，没发的兄弟行照删
    （修复第 1 轮，主会话裁定）。"""
    w = env_web
    v_reply, v_comment, v_redo = video(w, "o1"), video(w, "o2"), video(w, "o3")
    add(w, v_reply, "sent", kind="reply", target="c1", nick="人1")
    add(w, v_comment, "sent")
    keep = [add(w, v_reply, "pending", slot=1, kind="reply", target="c2", nick="人2"),
            add(w, v_reply, "approved", slot=2, kind="reply", target="c3", nick="人3"),
            add(w, v_comment, "drafted", slot=1, kind="reply", target="c4", nick="人4")]
    add(w, v_redo, "drafted", kind="reply", target="c1", nick="人1")
    gone = add(w, v_redo, "pending", slot=1, kind="reply", target="c2", nick="人2")

    def count(vid):
        return w.store.db.scalar(f"SELECT COUNT(*) FROM {_t(w, 'blog_comments')} WHERE video_id = ?", (vid,))
    before = (count(v_reply), count(v_comment))
    assert patch(w, reply_share=100)["rewritten"] == 1
    assert (count(v_reply), count(v_comment)) == before == (3, 2)
    assert [get(w, c)["status"] for c in keep] == ["pending", "approved", "drafted"]
    assert get(w, gone) is None and count(v_redo) == 1


def test_switch_to_all_rereads_short_candidates(env_web):
    w = env_web
    empty = video(w, "o1", cands=[])
    enough = video(w, "o2", cands=five())
    busy = video(w, "o3", cands=[], status="busy")                       # 正在读：不打断
    for vid in (empty, enough, busy):
        add(w, vid, "drafted")
    assert patch(w, reply_share=100, reply_people=3)["rewritten"] == 3
    v = w.store.db.one(f"SELECT * FROM {_t(w, 'blog_videos')} WHERE id = ?", (empty,))
    assert (v["material_status"], v["material_tries"], v["found_at"]) == ("wait", 0, NOON)
    v = w.store.db.one(f"SELECT * FROM {_t(w, 'blog_videos')} WHERE id = ?", (enough,))
    assert v["material_status"] == "ready" and len(json.loads(v["reply_candidates"])) == 5 and v["summary"] == "摘要"
    v = w.store.db.one(f"SELECT * FROM {_t(w, 'blog_videos')} WHERE id = ?", (busy,))
    assert v["material_status"] == "busy"
    assert any("1 个视频重新读" in m for m in events(w))


def test_switch_to_all_without_reading_keeps_candidates(env_web):
    """读视频关着：没法重读，已有的候选不清（清了只会全部跳过）。"""
    w = env_web
    w.service.vision = lambda: None
    vid = video(w, "o1", cands=[cand(1)])
    add(w, vid, "drafted")
    assert patch(w, reply_share=100, reply_people=3)["rewritten"] == 1
    v = w.store.db.one(f"SELECT * FROM {_t(w, 'blog_videos')} WHERE id = ?", (vid,))
    assert v["material_status"] == "ready" and len(json.loads(v["reply_candidates"])) == 1


def test_switch_within_below_all_changes_nothing(env_web):
    w = env_web
    vid = video(w, "o1")
    main = add(w, vid, "drafted", kind="reply", target="c1", nick="人1")
    sib = add(w, vid, "pending", slot=1, kind="reply", target="c2", nick="人2")

    def snapshot():
        return [dict(get(w, c)) for c in (main, sib)]
    before = snapshot()
    assert patch(w, reply_share=80)["rewritten"] == 0
    assert snapshot() == before
    w.store.update_blogger(w.bid, reply_share=100)
    assert patch(w, reply_share=100)["rewritten"] == 0                  # 本来就是 100：不再重写
    assert patch(w, reply_share=50)["rewritten"] == 0
    assert snapshot() == before
    assert patch(w, reply_people=3)["rewritten"] == 0                   # 只改人数也不动
    assert snapshot() == before


def test_switch_to_all_conflict_logs_event(env_web, monkeypatch):
    w = env_web
    a = add(w, video(w, "o1"), "drafted")
    b = add(w, video(w, "o2"), "drafted")
    real = w.store.db.execute

    def flaky(sql, params=()):
        if "SET status = 'pending'" in sql and ("IN (" in sql or b in tuple(params)):
            raise DatabaseError("模拟撞唯一键")
        return real(sql, params)
    monkeypatch.setattr(w.store.db, "execute", flaky)
    assert patch(w, reply_share=100)["rewritten"] == 1
    assert get(w, a)["status"] == "pending"
    assert (get(w, b)["status"], get(w, b)["reason"]) == ("skipped", REPLY_ALL_RESET)
    assert any("撞了唯一键" in m for m in events(w))


def test_switch_to_all_failure_returns_clear_error(env_web, monkeypatch):
    """改成 100 后改回重写出错：不裸 500，回明确的文案，记一条事件（修复第 1 轮）。"""
    from sph_reply.blogger_web import SHARE_ALL_FAILED
    w = env_web

    def boom(blogger):
        raise DatabaseError("模拟数据库断了")
    monkeypatch.setattr(w.service, "apply_share_all", boom)
    r = w.web.patch(f"/api/bloggers/{w.bid}", json={"reply_share": 100}, headers=H)
    assert r.status_code == 400 and r.json()["error"] == SHARE_ALL_FAILED, r.text
    assert w.store.get_blogger(w.bid)["reply_share"] == 100
    assert any("改回重写" in m and "模拟数据库断了" in m for m in events(w))


# ---- 派发兜底：比例 100 的博主不派一级评论 ----

def test_share_all_never_dispatches_comment(env):
    from test_blogger_reply_dispatch import plain_comment, reply_comment
    _v1, comment = plain_comment(env, "o1")                 # id 小：本来排在前面
    _v2, reply = reply_comment(env, "o2")
    env.store.update_blogger(env.blogger, reply_share=100)   # 改回重写还没做（出错或刚改完的窗口）
    t = env.next()
    assert t["kind"] == "comment" and t["comment_id"] == reply and t["reply"]["comment_id"] == "c2"
    env.now += 3600
    assert env.next()["kind"] != "comment"
    assert env.store.get_comment(comment)["status"] == "approved"           # 留着等下次改回重写
    env.store.update_blogger(env.blogger, reply_share=50)
    env.now += 3600
    assert env.next()["comment_id"] == comment                              # 比例低于 100 照常派


# ---- 写稿：留下的兄弟行占名额 ----

def test_rewrite_keeps_sent_sibling_count(env):
    env.store.update_blogger(env.blogger, reply_share=50, reply_people=3)
    env.svc.rng = Rng((0.1,))
    vid = setup_video(env, 21, five())
    t = env.st.db.t
    main = env.st.db.all(f"SELECT id FROM {t('blog_comments')} WHERE video_id = ?", (vid,))[0]["id"]
    env.st.db.execute(f"UPDATE {t('blog_comments')} SET status = 'drafted', content = '旧稿', kind = 'reply',"
                      f" reply_comment_id = 'c1', reply_nickname = '人1' WHERE id = ?", (main,))
    env.st.db.insert(
        f"INSERT INTO {t('blog_comments')} (owner_id, blogger_id, video_id, helper_id, content, status, created_at,"
        f" kind, reply_comment_id, reply_nickname, reply_content, reply_slot)"
        f" VALUES (?, ?, ?, ?, '回过了', 'sent', ?, 'reply', 'c2', '人2', '旧内容', 1)",
        (env.alice["id"], env.blogger, vid, env.helper["id"], NOON))
    env.store.update_blogger(env.blogger, reply_share=100)
    assert env.svc.apply_share_all(env.store.get_blogger(env.blogger)) == 1
    assert env.svc.tick() == 1
    rs = env.st.db.all(f"SELECT * FROM {t('blog_comments')} WHERE video_id = ? ORDER BY reply_slot", (vid,))
    assert [r["reply_slot"] for r in rs] == [0, 1, 2]                    # 主行 + 留下的已发出 + 1 条新兄弟行，共 3 人
    assert rs[0]["kind"] == "reply" and rs[0]["status"] == "drafted"
    assert all(r["reply_nickname"] != "人2" for r in rs if r["status"] != "sent")
    assert len({r["reply_nickname"] for r in rs}) == 3


def test_reset_during_ai_discards_draft(env):
    """AI 正在写这一行时博主改成 100、这一行被改回重写：写回来的稿子丢掉，不落到已经改回一级评论的行上。"""
    env.store.update_blogger(env.blogger, reply_share=50, reply_people=1)
    env.svc.rng = Rng((0.1,))
    vid = setup_video(env, 21, five())

    def call(system, user):
        env.prompts.append((system, user))
        env.store.reset_unsent_of_blogger(env.blogger, REPLY_ALL_RESET)
        return "写回来的回复"
    env.svc.completer = lambda: call
    assert env.svc.tick() == 0
    c = env.st.db.all(f"SELECT * FROM {env.st.db.t('blog_comments')} WHERE video_id = ?", (vid,))[0]
    assert (c["status"], c["kind"], c["content"], c["reason"]) == ("pending", "comment", "", REPLY_ALL_RESET)


# ---- 重读重置 ----

def _blind(env, vid):
    env.st.db.execute(f"UPDATE {env.st.db.t('blog_videos')} SET material_status = 'fallback', material_note = ?"
                      f" WHERE id = ?", (BLIND_NOTES[0], vid))


def _row(env, vid, status, slot, target, nick, kind="reply"):
    t = env.st.db.t
    return env.st.db.insert(
        f"INSERT INTO {t('blog_comments')} (owner_id, blogger_id, video_id, helper_id, content, status, created_at,"
        f" kind, reply_comment_id, reply_nickname, reply_content, reply_slot)"
        f" VALUES (?, ?, ?, ?, '稿', ?, ?, ?, ?, ?, '热评', ?)",
        (env.alice["id"], env.blogger, vid, env.helper["id"], status, NOON, kind, target, nick, slot))


def test_blind_reset_handles_siblings(env):
    vid = env.store.add_video(env.blogger, "o1", NOON)
    _blind(env, vid)
    main = _row(env, vid, "approved", 0, "c1", "人1")
    unsent = _row(env, vid, "drafted", 1, "c2", "人2")
    sent = _row(env, vid, "sent", 2, "c3", "人3")
    n = env.store.reset_blind_comments(env.helper["id"], BLIND_NOTES, READ_FAIL_REASON, env.now, 60)
    assert n == 1
    assert env.store.get_comment(unsent) is None
    assert env.store.get_comment(sent)["status"] == "sent"
    m = env.store.get_comment(main)
    assert (m["status"], m["kind"], m["reply_comment_id"]) == ("pending", "comment", "")
    v = env.st.db.one(f"SELECT material_status FROM {env.st.db.t('blog_videos')} WHERE id = ?", (vid,))
    assert v["material_status"] == "wait"


def test_blind_reset_keeps_siblings_of_main_not_reset(env):
    """重读同一原则：主行已发出、或是人批准的（这次不重写）的视频，没发的兄弟行留着。"""
    v_sent = env.store.add_video(env.blogger, "o1", NOON)
    v_human = env.store.add_video(env.blogger, "o2", NOON)
    for vid in (v_sent, v_human):
        _blind(env, vid)
    _row(env, v_sent, "sent", 0, "c1", "人1")
    human = _row(env, v_human, "approved", 0, "c1", "人1")
    env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET approved_by = ? WHERE id = ?", (env.alice["id"], human))
    keep = [_row(env, v_sent, "drafted", 1, "c2", "人2"), _row(env, v_human, "pending", 1, "c2", "人2")]
    assert env.store.reset_blind_comments(env.helper["id"], BLIND_NOTES, READ_FAIL_REASON, env.now, 60) == 0
    assert [env.store.get_comment(c)["status"] for c in keep] == ["drafted", "pending"]


def test_restagger_materials_staggers_by_hour(env):
    vids = [env.store.add_video(env.blogger, f"o{i}", NOON) for i in range(3)]
    for vid in vids:
        env.st.db.execute(f"UPDATE {env.st.db.t('blog_videos')} SET material_status = 'ready', reply_candidates = ?"
                          f" WHERE id = ?", (json.dumps(five()), vid))
    assert env.store.restagger_materials([vids[2], vids[0], vids[2]], env.now, 1) == 2
    got = {r["id"]: r for r in env.st.db.all(f"SELECT * FROM {env.st.db.t('blog_videos')}")}
    assert (got[vids[2]]["material_status"], got[vids[2]]["found_at"]) == ("wait", env.now)
    assert (got[vids[0]]["material_status"], got[vids[0]]["found_at"]) == ("wait", env.now + 3600)
    assert got[vids[0]]["reply_candidates"] == "[]"
    assert got[vids[1]]["material_status"] == "ready"


def test_delete_unsent_siblings_only_unsent(env):
    vid = env.store.add_video(env.blogger, "o1", NOON)
    main = _row(env, vid, "pending", 0, "c1", "人1")
    keep = [_row(env, vid, s, i + 1, f"c{i + 2}", f"人{i + 2}") for i, s in enumerate(("sent", "sending", "failed",
                                                                                       "skipped"))]
    gone = [_row(env, vid, s, i + 5, f"c{i + 6}", f"人{i + 6}") for i, s in enumerate(("pending", "drafted", "flagged",
                                                                                       "approved"))]
    assert env.store.delete_unsent_siblings([vid]) == 4
    assert env.store.delete_unsent_siblings([]) == 0
    assert all(env.store.get_comment(c) is None for c in gone)
    assert all(env.store.get_comment(c) is not None for c in [main, *keep])


# ---- 整批撞唯一键 → 逐行 ----

def test_reset_conflict_falls_back_per_row(env, monkeypatch):
    ids, vids = [], []
    for i in range(3):
        vid = env.store.add_video(env.blogger, f"o{i}", NOON)
        vids.append(vid)
        ids.append(_row(env, vid, "drafted", 0, f"c{i}", f"人{i}"))
    real = env.store.db.execute
    second = ids[1]

    def flaky(sql, params=()):
        if "SET status = 'pending'" in sql and ("IN (" in sql or second in tuple(params)):
            raise DatabaseError("模拟撞唯一键")
        return real(sql, params)
    monkeypatch.setattr(env.store.db, "execute", flaky)
    hit = []
    got = env.store.reset_unsent_of_blogger(env.blogger, REPLY_ALL_RESET, on_skip=lambda cid, e: hit.append(cid))
    assert sorted(got) == [vids[0], vids[2]]
    for cid in (ids[0], ids[2]):
        c = env.store.get_comment(cid)
        assert (c["status"], c["kind"], c["reason"]) == ("pending", "comment", REPLY_ALL_RESET)
    c = env.store.get_comment(second)
    assert (c["status"], c["reason"], c["reply_comment_id"], c["reply_nickname"]) == ("skipped", REPLY_ALL_RESET, "", "")
    assert hit == [second]


def test_blind_reset_conflict_falls_back_per_row(env, monkeypatch):
    ids = []
    for i in range(3):
        vid = env.store.add_video(env.blogger, f"o{i}", NOON)
        _blind(env, vid)
        ids.append(_row(env, vid, "drafted", 0, f"c{i}", f"人{i}"))
    real = env.store.db.execute
    second = ids[1]

    def flaky(sql, params=()):
        if "SET status = 'pending'" in sql and ("IN (" in sql or second in tuple(params)):
            raise DatabaseError("模拟撞唯一键")
        return real(sql, params)
    monkeypatch.setattr(env.store.db, "execute", flaky)
    hit = []
    n = env.store.reset_blind_comments(env.helper["id"], BLIND_NOTES, READ_FAIL_REASON, env.now, 60,
                                       skip_reason="重读", on_skip=lambda cid, e: hit.append(cid))
    assert n == 2 and hit == [second]
    assert [env.store.get_comment(c)["status"] for c in ids] == ["pending", "skipped", "pending"]
    assert env.store.get_comment(second)["reason"] == "重读"


# ---- 终审修复 2：先改主行、再只删实际改回 pending 的视频的兄弟行 ----

def _claim_first_before_reset(env, monkeypatch, main):
    """模拟「选出主行之后、改主行之前，这一行被小助手领走（变成 sending）」。"""
    real = env.store._reset_rows

    def racing(rows, *a, **kw):
        env.st.db.execute(f"UPDATE {env.st.db.t('blog_comments')} SET status = 'sending' WHERE id = ?", (main,))
        return real(rows, *a, **kw)
    monkeypatch.setattr(env.store, "_reset_rows", racing)


def test_reset_unsent_keeps_siblings_when_main_claimed_midway(env, monkeypatch):
    v1, v2 = env.store.add_video(env.blogger, "o1", NOON), env.store.add_video(env.blogger, "o2", NOON)
    m1, m2 = _row(env, v1, "drafted", 0, "c1", "人1"), _row(env, v2, "drafted", 0, "c1", "人1")
    s1, s2 = _row(env, v1, "pending", 1, "c2", "人2"), _row(env, v2, "pending", 1, "c2", "人2")
    _claim_first_before_reset(env, monkeypatch, m1)
    assert env.store.reset_unsent_of_blogger(env.blogger, REPLY_ALL_RESET) == [v2]
    assert env.store.get_comment(m1)["status"] == "sending"
    assert env.store.get_comment(s1)["status"] == "pending"            # 主行被领走的视频：兄弟行不删
    assert env.store.get_comment(s2) is None and env.store.get_comment(m2)["status"] == "pending"


def test_blind_reset_keeps_siblings_when_main_claimed_midway(env, monkeypatch):
    v1, v2 = env.store.add_video(env.blogger, "o1", NOON), env.store.add_video(env.blogger, "o2", NOON)
    for vid in (v1, v2):
        _blind(env, vid)
    m1, m2 = _row(env, v1, "drafted", 0, "c1", "人1"), _row(env, v2, "drafted", 0, "c1", "人1")
    s1, s2 = _row(env, v1, "pending", 1, "c2", "人2"), _row(env, v2, "pending", 1, "c2", "人2")
    _claim_first_before_reset(env, monkeypatch, m1)
    assert env.store.reset_blind_comments(env.helper["id"], BLIND_NOTES, READ_FAIL_REASON, env.now, 60) == 1
    assert env.store.get_comment(m1)["status"] == "sending"
    assert env.store.get_comment(s1)["status"] == "pending"            # 主行被领走的视频：兄弟行不删
    assert env.store.get_comment(s2) is None and env.store.get_comment(m2)["status"] == "pending"
