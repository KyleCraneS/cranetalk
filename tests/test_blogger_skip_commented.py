"""评论博主「跳过已评论」（每个博主一个开关 bloggers.skip_commented，默认关）。

「检测到这个视频发过评论了就跳过这个视频」「在页面加一个开关，打开了就不会评论已经评论过的视频，
不打开就是从第一个视频开始评论」「只针对个人而不是任何一个号」「我更希望的其实是针对这个微信用户的去重……同样的电脑
不同的微信我想按照不同的微信去重」。
「评论过」＝同一个微信（发的时候记下的个人微信号或视频号身份 blog_comments.sender_wx / sender_self）已发出、正在发、
结果未确认或报风控（可能已经发出）；换了电脑、删了博主再加回来、登在别的使用者的电脑上都认得出；同一台电脑换一个微信，
新微信照常评论。看主页时新视频就查（评论过的直接记成跳过，不读视频、不占旧视频条数）、写稿前查（不花 AI 次数）、
派给小助手时领走后再查（写稿到发送之间可能刚发了）；刚打开开关时把还没发出的一次清掉。"""
import pytest

from sph_reply import config, schema
from sph_reply.blogger_service import RISK, SCAN_PAGE, SKIP_SAME_WECHAT, BloggerService
from sph_reply.service import UNCONFIRMED
from test_blogger_material import Env, NOON, cheap_scrypt  # noqa: F401  (autouse fixture)


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    login(e, e.helper, "wx_alice", "v2_alice")
    yield e
    e.st.close()


def login(env, helper, wx, finder):
    """电脑上登录（或换成）这个微信：心跳报上来的个人微信号、视频号身份。"""
    env.store.update_helper(helper["id"], wx_username=wx, self_username=finder)


def on(env, blogger=None):
    env.store.update_blogger(env.blogger if blogger is None else blogger, skip_commented=1)


def sql(env, text, args=()):
    t = env.st.db.t
    return env.st.db.execute(text.replace("{c}", t("blog_comments")), args)


def other_pc(env, owner, wx, finder):
    """另一台电脑（另一条小助手记录）。别的使用者的电脑另建一条评论同一个博主的博主记录。返回 (小助手, 博主 id)。
    同一个使用者的旧电脑没有自己的博主记录（博主记录每个使用者一条，换电脑时改给新电脑负责），返回 (小助手, None)。"""
    h = env.new_helper(owner)
    login(env, h, wx, finder)
    h = env.store.get_helper(h["id"])
    if owner["id"] == env.alice["id"]:
        return h, None
    bid = env.store.add_blogger(owner["id"], h["id"], "v2_blogger", "老张", NOON - 100, auto_send=0)
    env.store.update_blogger(bid, next_scan_at=NOON + 10 ** 7)
    return h, bid


def old_pc_comment(env, old, oid, status, reason=""):
    """同一个使用者换电脑之前，旧电脑在同一条视频下的评论（真实情况：小助手 12 换成 14，旧评论留在原视频上）。"""
    vid = env.store.video_by_object(env.blogger, oid)["id"]
    cid = env.store.add_comment(env.alice["id"], env.blogger, vid, old["id"], "", "pending", NOON - 200)
    set_status(env, cid, status, reason)
    return cid


def video_of(env, helper, blogger, oid, published=NOON - 60):
    """在这台电脑负责的博主下扫到视频 oid，返回这条视频的评论 id。"""
    env.svc.scan_result(env.h(helper), blogger, ok=True, videos=[
        {"object_id": oid, "nonce_id": "n-" + oid, "description": "今天讲讲怎么做红烧肉", "published_at": published}])
    vid = env.store.video_by_object(blogger, oid)["id"]
    return env.store.db.one(f"SELECT id FROM {env.st.db.t('blog_comments')} WHERE video_id = ? AND helper_id = ?",
                            (vid, helper["id"]))["id"]


def set_status(env, cid, status, reason=""):
    """把评论改成这个状态。发过（sent / sending / failed）的，照领走时那样记下那台电脑当时登录的微信。"""
    c = env.store.get_comment(cid)
    h = env.store.get_helper(c["helper_id"])
    sent = status in ("sent", "sending", "failed")
    sql(env, "UPDATE {c} SET status = ?, content = ?, reason = ?, sent_at = ?, sender_wx = ?, sender_self = ?"
             " WHERE id = ?",
        (status, "写好的评论", reason, NOON - 30 if status == "sent" else 0,
         h["wx_username"] if sent else "", h["self_username"] if sent else "", cid))


def row(env, cid):
    return env.store.get_comment(cid)


# ---- 开关 ----

def test_switch_is_per_blogger_and_defaults_off(env):
    assert env.store.get_blogger(env.blogger)["skip_commented"] == 0
    assert "skip_commented" not in config.DEFAULTS["blogger"]          # 不是平台配置


# ---- 写稿前 ----

def test_off_still_drafts_a_video_this_wechat_already_commented(env):
    old, _ = other_pc(env, env.alice, "wx_alice", "v2_alice")
    cid = video_of(env, env.helper, env.blogger, "o1")
    old_pc_comment(env, old, "o1", "sent")
    assert env.svc.tick() == 1
    assert row(env, cid)["status"] == "drafted"


def test_on_skips_before_ai_when_this_wechat_commented_on_another_computer(env):
    on(env)
    old, _ = other_pc(env, env.alice, "wx_alice", "v2_alice")
    cid = video_of(env, env.helper, env.blogger, "o1")
    old_pc_comment(env, old, "o1", "sent")
    assert env.svc.tick() == 0
    r = row(env, cid)
    assert (r["status"], r["reason"]) == ("skipped", SKIP_SAME_WECHAT)
    assert env.prompts == []                                           # 没花 AI 次数
    assert ("info", f"1 条评论没有写：{SKIP_SAME_WECHAT}") in env.logs


def test_same_computer_switched_wechat_comments_again(env):
    """使用者的用法：一台电脑登一个微信评论完，换下一个微信（同一台电脑），删了博主再加回来，新微信照常评论；
    换回原来的微信再来一遍，就跳过。电脑记录上的微信会跟着变，所以按发的时候记下的微信认，不按电脑认。"""
    first = video_of(env, env.helper, env.blogger, "o1")
    set_status(env, first, "sent")                                     # 微信 A 发过
    env.store.delete_blogger(env.blogger)
    login(env, env.helper, "wx_bob_2", "v2_bob_2")                       # 同一台电脑换成微信 B
    again = env.store.add_blogger(env.alice["id"], env.helper["id"], "v2_blogger", "老张", NOON - 100, auto_send=0)
    env.store.update_blogger(again, next_scan_at=NOON + 10 ** 7)
    on(env, again)
    b_cid = video_of(env, env.helper, again, "o1")
    assert env.svc.tick() == 1
    assert row(env, b_cid)["status"] == "drafted"                      # 微信 B 没评论过：照常写
    assert row(env, first)["sender_wx"] == "wx_alice"                  # 旧评论还记着是 A 发的

    login(env, env.helper, "wx_alice", "v2_alice")                       # 换回微信 A
    env.store.delete_blogger(again)
    third = env.store.add_blogger(env.alice["id"], env.helper["id"], "v2_blogger", "老张", NOON - 100, auto_send=0)
    env.store.update_blogger(third, next_scan_at=NOON + 10 ** 7)
    on(env, third)
    a_cid = video_of(env, env.helper, third, "o1")
    assert row(env, a_cid)["status"] == "skipped"                      # 看主页时就认出 A 评论过


def test_on_ignores_my_other_computer_with_another_wechat(env):
    """按微信去重：同一个使用者的另一台电脑登的是别的微信，照常评论。"""
    on(env)
    old, _ = other_pc(env, env.alice, "wx_other", "v2_other")
    cid = video_of(env, env.helper, env.blogger, "o1")
    old_pc_comment(env, old, "o1", "sent")
    assert env.svc.tick() == 1
    assert row(env, cid)["status"] == "drafted"


def test_on_skips_when_same_wechat_commented_under_another_user(env):
    """这个微信登在别的使用者的电脑上评论过（真实情况：同一个微信在 mei、qxb 名下都用过）：同一个微信，也跳过。"""
    on(env)
    bob_pc, bob_blogger = other_pc(env, env.bob, "wx_alice", "v2_x")
    set_status(env, video_of(env, bob_pc, bob_blogger, "o1"), "sent")
    cid = video_of(env, env.helper, env.blogger, "o1")
    env.svc.tick()
    assert (row(env, cid)["status"], row(env, cid)["reason"]) == ("skipped", SKIP_SAME_WECHAT)


def test_on_matches_video_account_too(env):
    on(env)
    bob_pc, bob_blogger = other_pc(env, env.bob, "", "v2_alice")      # 个人微信没报上来，视频号身份相同
    set_status(env, video_of(env, bob_pc, bob_blogger, "o1"), "sent")
    cid = video_of(env, env.helper, env.blogger, "o1")
    env.svc.tick()
    assert row(env, cid)["status"] == "skipped"


def test_on_ignores_another_wechat(env):
    on(env)
    bob_pc, bob_blogger = other_pc(env, env.bob, "wx_bob", "v2_bob")
    set_status(env, video_of(env, bob_pc, bob_blogger, "o1"), "sent")
    cid = video_of(env, env.helper, env.blogger, "o1")
    assert env.svc.tick() == 1
    assert row(env, cid)["status"] == "drafted"


def test_old_comment_counts_as_sent_by_the_wechat_at_that_time(env):
    """电脑后来换了微信：旧评论仍算发的时候那个微信的，不算电脑现在这个微信的。"""
    on(env)
    old, _ = other_pc(env, env.alice, "wx_alice", "v2_alice")
    cid = video_of(env, env.helper, env.blogger, "o1")
    old_pc_comment(env, old, "o1", "sent")                              # 旧电脑用 A 发的
    login(env, old, "wx_c", "v2_c")                                     # 旧电脑后来换成 C
    env.svc.tick()
    assert row(env, cid)["status"] == "skipped"                        # A 还是认得出


def test_on_only_this_blogger(env):
    """开关在博主上：别人的博主开着不影响我的。"""
    bob_pc, bob_blogger = other_pc(env, env.bob, "wx_bob", "v2_bob")
    on(env, bob_blogger)
    old, _ = other_pc(env, env.alice, "wx_alice", "v2_alice")
    cid = video_of(env, env.helper, env.blogger, "o1")
    old_pc_comment(env, old, "o1", "sent")
    assert env.svc.tick() == 1
    assert row(env, cid)["status"] == "drafted"


@pytest.mark.parametrize("status,reason,skip", [
    ("sending", "", True),
    ("failed", f"{UNCONFIRMED}：小助手 10 分钟没有回报", True),         # 可能已经发出
    ("failed", f"{RISK}：评论太频繁", True),                           # 报风控，也可能已经发出
    ("failed", "没发出：页面拒绝了这条评论", False),                    # 明确没发出
    ("approved", "", False),                                           # 只是排着队
    ("skipped", "", False),
])
def test_what_counts_as_commented(env, status, reason, skip):
    on(env)
    old, _ = other_pc(env, env.alice, "wx_alice", "v2_alice")
    cid = video_of(env, env.helper, env.blogger, "o1")
    old_pc_comment(env, old, "o1", status, reason)
    env.svc.tick()
    assert (row(env, cid)["status"] == "skipped") is skip


# ---- 派给小助手时 ----

def test_claim_records_which_wechat_sent(env):
    mine = video_of(env, env.helper, env.blogger, "o1")
    set_status(env, mine, "approved")
    t = env.next()
    assert t["kind"] == "comment"
    assert (row(env, mine)["sender_wx"], row(env, mine)["sender_self"]) == ("wx_alice", "v2_alice")


def test_dispatch_skips_when_this_wechat_sent_meanwhile(env):
    on(env)
    old, _ = other_pc(env, env.alice, "wx_alice", "v2_alice")
    first = video_of(env, env.helper, env.blogger, "o1")
    second = video_of(env, env.helper, env.blogger, "o2")
    set_status(env, first, "approved")
    set_status(env, second, "approved")
    old_pc_comment(env, old, "o1", "sent")                              # 写稿之后旧电脑先发了
    t = env.next()
    assert t["kind"] == "comment" and t["comment_id"] == second
    assert (row(env, first)["status"], row(env, first)["reason"]) == ("skipped", SKIP_SAME_WECHAT)
    assert row(env, second)["status"] == "sending"
    assert ("info", f"评论 {first} 没有发：{SKIP_SAME_WECHAT}") in env.logs


def test_dispatch_off_sends_duplicate(env):
    old, _ = other_pc(env, env.alice, "wx_alice", "v2_alice")
    mine = video_of(env, env.helper, env.blogger, "o1")
    set_status(env, mine, "approved")
    old_pc_comment(env, old, "o1", "sent")
    t = env.next()
    assert t["kind"] == "comment" and t["comment_id"] == mine


def test_dispatch_all_skipped_does_not_push_the_gap(env):
    on(env)
    old, _ = other_pc(env, env.alice, "wx_alice", "v2_alice")
    mine = video_of(env, env.helper, env.blogger, "o1")
    set_status(env, mine, "approved")
    old_pc_comment(env, old, "o1", "sent")
    before = env.h()["next_comment_at"]
    assert env.next()["kind"] != "comment"
    assert env.h()["next_comment_at"] == before                       # 没发东西，不白白推迟下一条
    assert row(env, mine)["status"] == "skipped"


def test_reply_to_hot_comment_is_skipped_at_dispatch_too(env):
    on(env)
    env.store.update_helper(env.helper["id"], version="20261116-h11")
    old, _ = other_pc(env, env.alice, "wx_alice", "v2_alice")
    mine = video_of(env, env.helper, env.blogger, "o1")
    sql(env, "UPDATE {c} SET status = 'approved', content = ?, kind = 'reply', reply_comment_id = 'c2',"
             " reply_nickname = '人2', reply_content = '热评' WHERE id = ?", ("回复内容", mine))
    old_pc_comment(env, old, "o1", "sent")
    assert env.next()["kind"] != "comment"
    assert row(env, mine)["status"] == "skipped"


# ---- 看主页时 ----

def scan_old(env, oids):
    """看主页报上一批旧视频（发布在添加博主之前），新的在前。"""
    env.svc.scan_result(env.h(), env.blogger, ok=True, videos=[
        {"object_id": o, "nonce_id": "n-" + o, "description": "文案", "published_at": NOON - 1000 - i}
        for i, o in enumerate(oids)])


def comment_on(env, oid):
    v = env.store.video_by_object(env.blogger, oid)
    if v is None:
        return None
    return env.store.db.one(f"SELECT status, reason FROM {env.st.db.t('blog_comments')} WHERE video_id = ?", (v["id"],))


def same_wechat_sent(env, oids):
    """同一个微信在别的使用者名下已经评论过这些视频。"""
    pc, bid = other_pc(env, env.bob, "wx_alice", "v2_x")
    for o in oids:
        set_status(env, video_of(env, pc, bid, o), "sent")


def test_scan_marks_commented_videos_skipped_and_fills_backlog_further(env):
    """打开时：评论过的旧视频记成跳过、不占「主页上已有的视频」的条数，往更早的补够。"""
    on(env)
    env.store.update_blogger(env.blogger, backlog=2, backlog_done=0)
    same_wechat_sent(env, ["o1"])
    scan_old(env, ["o1", "o2", "o3", "o4"])
    assert dict(comment_on(env, "o1")) == {"status": "skipped", "reason": SKIP_SAME_WECHAT}
    assert comment_on(env, "o2")["status"] == "pending" and comment_on(env, "o3")["status"] == "pending"
    assert env.store.video_by_object(env.blogger, "o4") is None         # 补够 2 条就停
    assert env.store.get_blogger(env.blogger)["backlog_done"] == 1
    assert ("info", f"博主「老张」1 个视频没有评论：{SKIP_SAME_WECHAT}") in env.logs


def test_scan_off_comments_from_the_first_video(env):
    env.store.update_blogger(env.blogger, backlog=2, backlog_done=0)
    same_wechat_sent(env, ["o1"])
    scan_old(env, ["o1", "o2", "o3"])
    assert comment_on(env, "o1")["status"] == "pending" and comment_on(env, "o2")["status"] == "pending"
    assert env.store.video_by_object(env.blogger, "o3") is None


def test_scan_skipped_do_not_count_on_the_next_scan_either(env):
    on(env)
    env.store.update_blogger(env.blogger, backlog=2, backlog_done=0)
    same_wechat_sent(env, ["o1"])
    scan_old(env, ["o1", "o2"])                                         # 这次只翻到两条：o1 跳过，o2 排队
    assert env.store.get_blogger(env.blogger)["backlog_done"] == 0      # 只补了 1 条，还没够
    scan_old(env, ["o1", "o2", "o3", "o4"])
    assert comment_on(env, "o3")["status"] == "pending"
    assert env.store.video_by_object(env.blogger, "o4") is None


def test_scan_reads_further_down_by_the_skipped_count(env):
    """跳掉的旧视频还占着主页顶上的位置：派扫描时多读这么多条，不然永远补不到更早的（重要 1）。"""
    assert BloggerService.scan_size({"backlog": 20, "backlog_done": 0}, 20) == 20 + 20 + SCAN_PAGE
    assert BloggerService.scan_size({"backlog": 990, "backlog_done": 0}, 500) == 1000      # 最多 1000
    assert BloggerService.scan_size({"backlog": 20, "backlog_done": 1}, 20) == SCAN_PAGE
    on(env)
    env.store.update_blogger(env.blogger, backlog=2, backlog_done=0)
    same_wechat_sent(env, ["o1", "o2"])
    scan_old(env, ["o1", "o2", "o3"])                                    # o1、o2 跳过，o3 排队
    env.store.update_blogger(env.blogger, next_scan_at=0)
    env.store.update_helper(env.helper["id"], auto_enabled=1)
    t = env.svc.next_task(env.h())
    assert t["kind"] == "scan" and t["max_videos"] == 2 + 2 + SCAN_PAGE


# ---- 刚打开开关 ----

def test_turning_on_clears_unsent_comments_on_commented_videos(env):
    old, _ = other_pc(env, env.alice, "wx_alice", "v2_alice")
    a = video_of(env, env.helper, env.blogger, "o1")
    b = video_of(env, env.helper, env.blogger, "o2")
    c = video_of(env, env.helper, env.blogger, "o3")
    set_status(env, a, "drafted")
    set_status(env, b, "approved")
    old_pc_comment(env, old, "o1", "sent")
    old_pc_comment(env, old, "o2", "failed", f"{UNCONFIRMED}：没核对到")
    on(env)
    assert env.svc.skip_commented_now(env.store.get_blogger(env.blogger)) == 2
    assert row(env, a)["status"] == "skipped" and row(env, b)["status"] == "skipped"
    assert row(env, c)["status"] == "pending"                           # 没评论过的照常
    assert any("打开了跳过已评论：2 条评论没有发" in m for _, m in env.logs)


def test_turning_on_refills_backlog_when_old_videos_were_skipped(env):
    env.store.update_blogger(env.blogger, backlog=1, backlog_done=0)
    same_wechat_sent(env, ["o1"])
    scan_old(env, ["o1", "o2"])                                         # 关着：o1 排队，补够 1 条
    assert env.store.get_blogger(env.blogger)["backlog_done"] == 1
    on(env)
    env.now += 5
    assert env.svc.skip_commented_now(env.store.get_blogger(env.blogger)) == 1
    b = env.store.get_blogger(env.blogger)
    assert (b["backlog_done"], b["next_scan_at"]) == (0, env.now)       # 跳掉的不占条数：尽快去主页往更早补
    scan_old(env, ["o1", "o2", "o3"])
    assert comment_on(env, "o2")["status"] == "pending"
    assert env.store.video_by_object(env.blogger, "o3") is None


def test_turning_on_with_backlog_all_does_not_rescan(env):
    """「全部」本来就都入库了，没有更早的可补：不重置、不白白深翻一次主页（次要 2）。"""
    env.store.update_blogger(env.blogger, backlog=-1, backlog_done=0)
    same_wechat_sent(env, ["o1"])
    scan_old(env, ["o1", "o2"])
    env.store.update_blogger(env.blogger, backlog_done=1)
    on(env)
    before = env.store.get_blogger(env.blogger)
    assert env.svc.skip_commented_now(before) == 1
    after = env.store.get_blogger(env.blogger)
    assert (after["backlog_done"], after["next_scan_at"]) == (1, before["next_scan_at"])


def test_turning_on_with_nothing_commented_changes_nothing(env):
    a = video_of(env, env.helper, env.blogger, "o1")
    on(env)
    before = env.store.get_blogger(env.blogger)
    assert env.svc.skip_commented_now(before) == 0
    assert row(env, a)["status"] == "pending"
    assert env.store.get_blogger(env.blogger)["next_scan_at"] == before["next_scan_at"]


# ---- 库结构 ----

def test_object_id_index_used_by_the_check(env):
    """查重按 object_id 跨博主记录找：blog_videos 有 object_id 索引（新库建表就有、旧库启动时补），查询走索引不扫全表。"""
    db = env.st.db
    name = db.t("idx_blog_videos_object")
    assert ("blog_videos", "idx_blog_videos_object", "object_id") in schema.ADDED_INDEXES
    plan = " ".join(str(r["detail"]) for r in db.all(
        f"EXPLAIN QUERY PLAN SELECT 1 FROM {db.t('blog_comments')} c JOIN {db.t('blog_videos')} v ON v.id = c.video_id"
        f" WHERE v.object_id = ? AND c.sender_wx = ?", ("o1", "wx")))
    assert name in plan
    videos = next(s for s in schema.mysql_statements(lambda n: "sph_" + n)
                  if "CREATE TABLE IF NOT EXISTS sph_blog_videos (" in s)
    assert "KEY sph_idx_blog_videos_object (object_id)" in videos


def test_upgrade_backfills_sender_from_the_computer_once(env):
    """旧库补上 sender_wx / sender_self 时：已发出、正在发、失败的旧评论按那台电脑当时的微信补一次；没发的不补；
    已经有栏位的库再启动不再补（之后换了微信也不会改写旧评论）。"""
    db = env.st.db
    c = db.t("blog_comments")
    sent = video_of(env, env.helper, env.blogger, "o1")
    pending = video_of(env, env.helper, env.blogger, "o2")
    sql(env, "UPDATE {c} SET status = 'sent' WHERE id = ?", (sent,))
    db.execute(f"ALTER TABLE {c} DROP COLUMN sender_self")              # 退回 的库
    db.execute(f"ALTER TABLE {c} DROP COLUMN sender_wx")
    schema.create_all(db)
    assert (row(env, sent)["sender_wx"], row(env, sent)["sender_self"]) == ("wx_alice", "v2_alice")
    assert (row(env, pending)["sender_wx"], row(env, pending)["sender_self"]) == ("", "")
    login(env, env.helper, "wx_new", "v2_new")
    sql(env, "UPDATE {c} SET status = 'sent', sender_wx = '', sender_self = '' WHERE id = ?", (pending,))
    schema.create_all(db)
    assert row(env, pending)["sender_wx"] == ""                        # 栏位已经在：不再补


def test_upgrade_backfills_when_only_one_sender_column_was_missing(env):
    """上次升级只补上了 sender_wx（sender_self 没补上就停了）：再启动时补上 sender_self 并回填。"""
    db = env.st.db
    c = db.t("blog_comments")
    sent = video_of(env, env.helper, env.blogger, "o1")
    sql(env, "UPDATE {c} SET status = 'sent', sender_wx = '', sender_self = '' WHERE id = ?", (sent,))
    db.execute(f"ALTER TABLE {c} DROP COLUMN sender_self")
    schema.create_all(db)
    assert (row(env, sent)["sender_wx"], row(env, sent)["sender_self"]) == ("wx_alice", "v2_alice")
