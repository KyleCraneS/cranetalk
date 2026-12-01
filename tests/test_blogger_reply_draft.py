"""评论多的视频改为回复热评：写稿时决定发评论还是回复（平台）。假 rng、假 completer，不连网。"""
import json
import random

import pytest

from sph_reply import generator
from sph_reply.blogger_service import REPLY_DECLINED, REPLY_NO_TARGET, choose_reply_target, want_reply
from test_blogger_material import Env, NOON, REPLY, cheap_scrypt  # noqa: F401  (autouse fixture)

CFG = {"comment_max_len": 20}


def cand(i, nickname=None, content=None, likes=5, **extra):
    return {"comment_id": f"c{i}", "nickname": nickname or f"人{i}", "content": content or f"第{i}条热评写得真好啊",
            "like_count": likes, **extra}


class Rng:
    """random() 给定一串值，用完后取 0.9（不回复）；choice 挑指定下标。"""
    def __init__(self, coins=(0.1,), pick=0):
        self.coins, self.pick = list(coins), pick

    def random(self):
        return self.coins.pop(0) if self.coins else 0.9

    def choice(self, seq):
        return seq[self.pick]

    def uniform(self, a, b):
        return a


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.store.update_helper(e.helper["id"], version="20261116-h11")
    yield e
    e.st.close()


def setup_video(env, count, cands=None, oid="o1"):
    vid = env.new_video(oid)
    t = env.st.db.t
    env.st.db.execute(f"UPDATE {t('blog_videos')} SET comment_count = ?, reply_candidates = ? WHERE id = ?",
                      (count, json.dumps(cands if cands is not None else [cand(i) for i in range(1, 4)],
                                         ensure_ascii=False), vid))
    return vid


# ---- generator ----

def test_reply_prompt_contains_target_and_rules():
    target = cand(2, content="这个做法火候太关键了")
    system, user = generator.build_reply_prompts("教你做红烧肉", "老张", CFG, target=target, instruction="多用口语",
                                                 hot_comments=[{"content": "别的热评", "like_count": 3,
                                                                "nickname": "路人甲"}])
    assert "这个做法火候太关键了" in user and "<reply_target>" in user
    assert "接着" in system and "热评的话题回应" in system and "像真人观众" in system
    assert "不超过 20 个字（标点符号不算）" in system
    assert "多用口语" in system and generator.REPLY_DECLINE in system
    assert "路人甲" not in user and "别的热评" in user


def test_generate_reply_ok_declines_and_flags():
    assert generator.generate_reply("文案", "老张", CFG, lambda s, u: "不适合回复。", target=cand(1)) == \
        (generator.DECLINED, generator.REPLY_DECLINE)
    assert generator.generate_reply("文案", "老张", CFG, lambda s, u: "火候确实关键", target=cand(1)) == \
        ("ok", "火候确实关键")
    res, _ = generator.generate_reply("文案", "老张", CFG, lambda s, u: "加我微信 abc_12345", target=cand(1))
    assert res == "flagged"


# ---- 选择函数 ----

def test_want_reply_rules():
    assert want_reply(21, Rng((0.1,)))
    assert not want_reply(21, Rng((0.5,)))
    assert not want_reply(20, Rng((0.0,)))


def test_reply_share_about_half():
    rng = random.Random(7)
    hits = sum(want_reply(50, rng) for _ in range(200))
    assert 80 <= hits <= 120


def test_choose_reply_target_random_among_eligible():
    row = {"reply_candidates": json.dumps([cand(1, username="v2_me"), cand(2, content="👍👍！"), cand(3)])}
    for seed in range(20):
        assert choose_reply_target(row, {"v2_me", "wx_me"}, random.Random(seed))["comment_id"] == "c3"
    row2 = {"reply_candidates": json.dumps([cand(1, username="wx_me"), cand(2, username="v2_me")])}
    assert choose_reply_target(row2, {"v2_me", "wx_me"}, random.Random(0)) is None   # 两个身份都排除
    ten = {"reply_candidates": json.dumps([cand(i) for i in range(1, 11)])}
    rng = random.Random(1)
    seen = {choose_reply_target(ten, set(), rng)["comment_id"] for _ in range(300)}
    assert seen == {f"c{i}" for i in range(1, 11)}


def test_choose_reply_target_avoids_recent_nicknames():
    row = {"reply_candidates": json.dumps([cand(1, "A"), cand(2, "B"), cand(3, "C")])}
    for seed in range(20):
        assert choose_reply_target(row, set(), random.Random(seed), {"A", "B"})["nickname"] == "C"
    seen = {choose_reply_target(row, set(), random.Random(s), {"A", "B", "C"})["nickname"] for s in range(60)}
    assert seen == {"A", "B", "C"}
    assert choose_reply_target({"reply_candidates": None}, set(), random.Random(0)) is None


def test_recent_reply_nicknames(env):
    other = env.store.add_blogger(env.alice["id"], env.helper["id"], "v2_other", "别人", NOON - 100, auto_send=0)
    t = env.st.db.t

    def add(blogger, kind, nick, n):
        vid = env.store.add_video(blogger, f"x{n}", NOON)
        cid = env.store.add_comment(env.alice["id"], blogger, vid, env.helper["id"], "x", "sent", NOON)
        env.st.db.execute(f"UPDATE {t('blog_comments')} SET kind = ?, reply_nickname = ? WHERE id = ?",
                          (kind, nick, cid))
    add(env.blogger, "reply", "最早的", 0)         # 第 21 条
    for i in range(1, 21):
        add(env.blogger, "reply", f"n{i}", i)
    add(env.blogger, "comment", "不算", 30)
    add(other, "reply", "别的博主", 31)
    assert env.store.recent_reply_nicknames(env.blogger) == {f"n{i}" for i in range(1, 21)}


# ---- 写稿 ----

def draft(env, rng, count=21, cands=None, version=None, force=0, auto=None, expect=1):
    env.svc.rng = rng
    vid = setup_video(env, count, cands)
    if version:
        env.store.update_helper(env.helper["id"], version=version)
    t = env.st.db.t
    env.st.db.execute(f"UPDATE {t('blog_comments')} SET force_comment = ? WHERE video_id = ?", (force, vid))
    if auto is not None:
        env.store.update_blogger(env.blogger, auto_send=auto)
    assert env.svc.tick() == expect
    return env.comment_of(vid)


def test_draft_reply_when_over_threshold(env):
    c = draft(env, Rng((0.1,), pick=1))
    assert (c["kind"], c["reply_comment_id"], c["reply_nickname"]) == ("reply", "c2", "人2")
    assert c["reply_content"] == "第2条热评写得真好啊" and c["content"] == REPLY and c["reason"] == ""
    assert "第2条热评写得真好啊" in env.prompts[-1][1]


def test_draft_comment_when_coin_says_comment(env):
    c = draft(env, Rng((0.9,)))
    assert c["kind"] == "comment" and c["reason"] == "" and not c["reply_comment_id"]


def test_ai_declines_reply_falls_back_to_comment(env):
    answers = ["不适合回复。", REPLY]
    env.svc.completer = lambda: (lambda s, u: answers.pop(0))
    c = draft(env, Rng((0.1,)), cands=[cand(1)])      # 只有一个人可回：拒绝后没人可换（设计 5.2 第 6 条）
    assert c["kind"] == "comment" and c["reason"] == REPLY_DECLINED and c["content"] == REPLY
    assert not c["reply_comment_id"]


def test_draft_comment_at_threshold(env):
    assert draft(env, Rng((0.0,)), count=20)["kind"] == "comment"


def test_draft_comment_when_no_candidate(env):
    c = draft(env, Rng((0.1,)), cands=[cand(1, content="👍👍！"), cand(2, content="太短")])
    assert c["kind"] == "comment" and c["reason"] == REPLY_NO_TARGET


def test_draft_comment_when_helper_old(env):
    assert draft(env, Rng((0.1,)), version="20261116-h10")["kind"] == "comment"


def test_force_comment_never_replies(env):
    assert draft(env, Rng((0.1,)), force=1)["kind"] == "comment"


def test_auto_send_applies_to_reply(env):
    assert draft(env, Rng((0.1,)), auto=1)["status"] == "approved"


def test_manual_reply_is_drafted(env):
    c = draft(env, Rng((0.1,)), auto=0)
    assert c["kind"] == "reply" and c["status"] == "drafted"


# ---- 修正轮 1 ----

def set_comment(env, vid, **fields):
    t = env.st.db.t
    sets = ", ".join(f"{k} = ?" for k in fields)
    env.st.db.execute(f"UPDATE {t('blog_comments')} SET {sets} WHERE video_id = ?", (*fields.values(), vid))


def redraft(env, rng, *, kind="reply", rid="c2", force=0, cands=None, count=21, answer=None):
    """评论已经写过一次（kind/reply_* 已有值），回到 pending 重写。"""
    env.svc.rng = rng
    if answer is not None:
        env.svc.completer = lambda: (lambda s, u: answer)
    vid = setup_video(env, count, cands)
    set_comment(env, vid, kind=kind, reply_comment_id=rid if kind == "reply" else "",
                reply_nickname="旧昵称" if kind == "reply" else "", reply_content="旧内容" if kind == "reply" else "",
                force_comment=force)
    assert env.svc.tick() == 1
    return env.comment_of(vid)


def test_redraft_keeps_reply_target_without_new_draw(env):
    # 随机源会让「新抽签」得到评论；沿用同一条热评就不该再抽
    c = redraft(env, Rng((0.9,), pick=2), rid="c2")
    assert c["kind"] == "reply" and c["reply_comment_id"] == "c2"
    assert c["reply_nickname"] == "人2" and c["reply_content"] == "第2条热评写得真好啊"
    assert "第2条热评写得真好啊" in env.prompts[-1][1] and "<reply_target>" in env.prompts[-1][1]


def test_redraft_target_gone_becomes_comment_and_clears(env):
    c = redraft(env, Rng((0.1,)), rid="c99", cands=[cand(1, content="太短")])     # 没有别人可换（设计 5.2 第 5 条）
    assert c["kind"] == "comment" and not c["reply_comment_id"] and not c["reply_nickname"]         and not c["reply_content"]
    assert "<reply_target>" not in env.prompts[-1][1]


def test_force_comment_clears_old_reply_fields(env):
    c = redraft(env, Rng((0.1,)), rid="c2", force=1)
    assert c["kind"] == "comment" and not c["reply_comment_id"] and not c["reply_nickname"]         and not c["reply_content"]


def test_coin_comment_clears_old_reply_fields(env):
    # 没有「已是回复」的前提时，抽成评论也明确写 comment、清空 reply_*（残留的脏值不能留下）
    c = redraft(env, Rng((0.9,)), kind="comment", cands=[cand(1)])
    set_comment(env, c["video_id"], reply_comment_id="残留", reply_nickname="残留", reply_content="残留")
    env.store.transition_comment(c["id"], "drafted", "pending")
    env.svc.rng = Rng((0.9,))
    assert env.svc.tick() == 1
    c = env.comment_of(c["video_id"])
    assert c["kind"] == "comment" and not c["reply_comment_id"] and not c["reply_nickname"]         and not c["reply_content"]


def test_flagged_reply_keeps_reply_fields_consistent(env):
    c = redraft(env, Rng((0.1,), pick=0), kind="comment", answer="加我微信 abc_12345")
    assert c["status"] == "flagged" and c["kind"] == "reply" and c["reply_comment_id"] == "c1"


def test_flagged_comment_has_no_reply_fields(env):
    c = redraft(env, Rng((0.1,)), rid="c99", cands=[cand(1, content="太短")], answer="加我微信 abc_12345")
    assert c["status"] == "flagged" and c["kind"] == "comment" and not c["reply_comment_id"]         and not c["reply_nickname"] and not c["reply_content"]


def test_own_nickname_never_picked_via_real_path(env):
    from sph_reply.blogger_service import clean_reply_candidates
    env.store.update_helper(env.helper["id"], wx_nickname="我的微信", wx_username="wx_me")
    raw = [cand(1, nickname="我的微信"), cand(2, nickname="路人乙"), cand(3, nickname="路人丙")]
    for seed in range(15):
        env2 = setup_video(env, 30, clean_reply_candidates(raw), oid=f"o{seed}")
        row = next(r for r in env.store.pending_for_drafting(200) if r["video_id"] == env2)
        picked = choose_reply_target(row, {row["self_username"], row["wx_username"], row["wx_nickname"]},
                                     random.Random(seed))
        assert picked["nickname"] != "我的微信"


def test_recent_reply_nicknames_wired_into_drafting(env):
    t = env.st.db.t

    def old_reply(nick, n):
        vid = env.store.add_video(env.blogger, f"old{n}", NOON)
        cid = env.store.add_comment(env.alice["id"], env.blogger, vid, env.helper["id"], "x", "sent", NOON)
        env.st.db.execute(f"UPDATE {t('blog_comments')} SET kind = 'reply', reply_nickname = ? WHERE id = ?",
                          (nick, cid))
    old_reply("人1", 1)
    old_reply("人2", 2)
    c = draft(env, Rng((0.1,), pick=0))                    # 人1、人2 被跳过，只剩人3
    assert c["kind"] == "reply" and c["reply_nickname"] == "人3"
    old_reply("人3", 3)                                     # 三个都回过：规则作废，三条里挑
    env.svc.rng = Rng((0.1,), pick=1)
    vid = setup_video(env, 21, oid="o9")
    assert env.svc.tick() == 1
    assert env.comment_of(vid)["reply_nickname"] == "人2"


# ---- 最终审查修正轮：拒绝带原因、纯表情热评、昵称为空、前缀与小助手一致 ----

@pytest.mark.parametrize("answer", ["不适合回复：这条热评在打广告", "这条不适合回复，内容和视频无关", "不适合回复。"])
def test_generate_reply_decline_with_reason_is_declined(answer):
    """AI 拒绝时多写了原因，也是拒绝：不能被当成回复发出去。"""
    assert generator.generate_reply("文案", "老张", CFG, lambda s, u: answer, target=cand(1)) ==         (generator.DECLINED, generator.REPLY_DECLINE)


def test_generate_reply_decline_plus_needs_human_is_flagged():
    res, _ = generator.generate_reply("文案", "老张", CFG, lambda s, u: "不适合回复。NEEDS_HUMAN", target=cand(1))
    assert res == "flagged"


def test_generate_reply_text_containing_unsuitable_is_never_ok():
    """兜底：回复里还含「不适合」三个字，宁可转人工也不发。"""
    res, _ = generator.generate_reply("文案", "老张", CFG, lambda s, u: "这个视频真不适合晚上看哈哈", target=cand(1))
    assert res == "flagged"


def test_generate_reply_long_decline_with_reason_after_shorten_is_declined():
    long = "太长了" * 20
    answers = [long, "不适合回复：广告"]
    res = generator.generate_reply("文案", "老张", CFG, lambda s, u: answers.pop(0), target=cand(1))
    assert res == (generator.DECLINED, generator.REPLY_DECLINE)


def test_reply_prompt_decline_word_only_in_decline_rule():
    system, _ = generator.build_reply_prompts("文案", "老张", CFG, target=cand(1))
    assert system.count(generator.REPLY_DECLINE) == 1
    assert "不适合" not in system.replace("不适合接话", "").replace(generator.REPLY_DECLINE, "")


def test_ai_declines_with_reason_falls_back_to_comment(env):
    answers = ["不适合回复：广告", REPLY]
    env.svc.completer = lambda: (lambda s, u: answers.pop(0))
    c = draft(env, Rng((0.1,)), cands=[cand(1)])      # 只有一个人可回：拒绝后没人可换（设计 5.2 第 6 条）
    assert c["kind"] == "comment" and c["reason"] == REPLY_DECLINED and c["content"] == REPLY
    assert not c["reply_comment_id"] and not c["reply_content"] and not c["reply_nickname"]


def test_reply_chars_ignores_wechat_emoji_codes():
    from sph_reply.blogger_service import _reply_chars
    assert _reply_chars("[捂脸][捂脸]") < 4
    assert _reply_chars("[强][强][强][强]") < 4
    assert _reply_chars("[捂脸]真好看呀") >= 4
    assert _reply_chars("👍👍！") < 4


def test_choose_reply_target_skips_emoji_only_candidates():
    row = {"reply_candidates": json.dumps([cand(1, content="[捂脸][捂脸]")])}
    assert choose_reply_target(row, set(), Rng()) is None


def test_choose_reply_target_skips_blank_nickname():
    blank = cand(1)
    blank["nickname"] = "   "
    assert choose_reply_target({"reply_candidates": json.dumps([blank])}, set(), Rng()) is None
    row = {"reply_candidates": json.dumps([blank, cand(2)])}
    assert choose_reply_target(row, set(), Rng())["comment_id"] == "c2"


def test_reply_gone_prefix_matches_helper_inject_js():
    """平台判断「热评不在了」靠这个前缀，小助手 inject.js 里的 REPLY_GONE 必须逐字相同。"""
    from pathlib import Path
    from sph_reply.blogger_service import REPLY_GONE_PREFIX
    src = (Path(__file__).resolve().parent.parent / "helper" / "sph_helper" / "inject.js").read_text(encoding="utf-8")
    assert f'var REPLY_GONE = "{REPLY_GONE_PREFIX}";' in src
