"""评论博主回复比例：「跳过已评论」不让同一视频的主行和兄弟行互相挡（设计 5.6），
以及一行记成跳过时都要清掉目标两栏（设计 5.2 第 7a 条）。只用 SQLite、假对象。"""
from sph_reply.blogger_service import SKIP_SAME_WECHAT
from test_blogger_material import NOON, cheap_scrypt  # noqa: F401  (autouse fixture)
from test_blogger_skip_commented import (env, login, old_pc_comment, on, other_pc, row, set_status,  # noqa: F401
                                         sql, video_of)
from test_reply_share_reset import add, env_web, get, video  # noqa: F401  (env_web 是 fixture)
from test_web_bloggers import H


def sibling(env, cid, slot_target="c1", nick="人1"):
    """给 cid 这一行所在的视频再插一条兄弟行（回复 slot_target 这条评论），返回新行 id。"""
    r = row(env, cid)
    return env.store.add_sibling(r["owner_id"], r["blogger_id"], r["video_id"], r["helper_id"],
                                 {"comment_id": slot_target, "nickname": nick, "content": "热评"}, NOON)


def test_siblings_do_not_block_each_other(env):
    """开着跳过已评论：主行已发出（这个微信）→ 兄弟行照样写稿、照样派发，不被自己视频的主行当成「评论过」。"""
    on(env)
    env.store.update_blogger(env.blogger, reply_gap_minutes=0)
    env.store.update_helper(env.helper["id"], version="20261116-h12")
    main = video_of(env, env.helper, env.blogger, "o1")
    set_status(env, main, "sent")
    sib = sibling(env, main)
    env.svc.tick()
    assert row(env, sib)["reason"] != SKIP_SAME_WECHAT                 # 写稿前没被主行当成「评论过」挡掉
    set_status(env, sib, "approved")
    t = env.next()
    assert t["kind"] == "comment" and t["comment_id"] == sib           # 派发时也没被挡
    assert row(env, sib)["status"] == "sending"
    assert row(env, sib)["reason"] != SKIP_SAME_WECHAT


def test_other_record_still_blocks(env):
    """同一个 object_id 在另一个博主记录下被这个微信回复过 → 这个视频的主行在写稿前跳过。"""
    on(env)
    bob_pc, bob_blogger = other_pc(env, env.bob, "wx_alice", "v2_x")
    set_status(env, video_of(env, bob_pc, bob_blogger, "o1"), "sent")
    main = video_of(env, env.helper, env.blogger, "o1")
    env.svc.tick()
    assert (row(env, main)["status"], row(env, main)["reason"]) == ("skipped", SKIP_SAME_WECHAT)
    assert env.prompts == []


def test_turning_on_skip_keeps_siblings(env_web):
    """主行已发出、兄弟行待确认时打开「跳过已评论」→ 兄弟行不被标成跳过；别的博主记录下评论过的才算。"""
    w = env_web
    vid = video(w, "o1")
    w.store.update_helper(w.hid, wx_username="wx_alice", self_username="v2_alice")
    main = add(w, vid, "sent", slot=0)
    sql_t = w.store.db.t("blog_comments")
    w.store.db.execute(f"UPDATE {sql_t} SET sender_wx = 'wx_alice', sender_self = 'v2_alice' WHERE id = ?", (main,))
    sib = add(w, vid, "drafted", slot=1, kind="reply", target="c1", nick="人1")
    w.store.update_blogger(w.bid, skip_commented=1)
    assert w.service.skip_commented_now(w.store.get_blogger(w.bid)) == 0
    assert get(w, sib)["status"] == "drafted"


def test_skip_commented_now_clears_reply_target(env):
    """刚打开跳过已评论、把有目标的行标成跳过时，目标两栏清空（5.2 第 7a 条）。"""
    old, _ = other_pc(env, env.alice, "wx_alice", "v2_alice")
    cid = video_of(env, env.helper, env.blogger, "o1")
    sql(env, "UPDATE {c} SET status = 'drafted', content = '稿', kind = 'reply', reply_comment_id = 'c2',"
             " reply_nickname = '人2', reply_content = '热评' WHERE id = ?", (cid,))
    old_pc_comment(env, old, "o1", "sent")
    on(env)
    assert env.svc.skip_commented_now(env.store.get_blogger(env.blogger)) == 1
    r = row(env, cid)
    assert r["status"] == "skipped" and r["reply_comment_id"] == "" and r["reply_nickname"] == ""


def test_dispatch_skip_clears_reply_target(env):
    """派发时领走后才发现已评论过、记成跳过：目标两栏也清空。"""
    on(env)
    env.store.update_helper(env.helper["id"], version="20261116-h11")
    old, _ = other_pc(env, env.alice, "wx_alice", "v2_alice")
    mine = video_of(env, env.helper, env.blogger, "o1")
    sql(env, "UPDATE {c} SET status = 'approved', content = ?, kind = 'reply', reply_comment_id = 'c2',"
             " reply_nickname = '人2', reply_content = '热评' WHERE id = ?", ("回复内容", mine))
    old_pc_comment(env, old, "o1", "sent")
    assert env.next()["kind"] != "comment"
    r = row(env, mine)
    assert r["status"] == "skipped" and r["reply_comment_id"] == "" and r["reply_nickname"] == ""


def test_web_manual_skip_clears_reply_target(env_web):
    """网页上手动跳过一条回复：目标两栏清空，唯一键让出。"""
    w = env_web
    vid = video(w, "o1")
    cid = add(w, vid, "drafted", kind="reply", target="c1", nick="人1")
    r = w.web.post(f"/api/blog-comments/{cid}/skip", headers=H)
    assert r.status_code == 200, r.text
    got = get(w, cid)
    assert got["status"] == "skipped" and got["reply_comment_id"] == "" and got["reply_nickname"] == ""
