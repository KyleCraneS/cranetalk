"""去 AI 味（sph_reply/humanize.py 和 generator 接上它的地方）。

「AI 自动评论感觉一眼就看出来是 AI 回复」。样本里几乎每条都是「哈哈／谢谢…呀／是啊／确实」开头、
结尾一个 emoji、长度差不多。做法：提示词不让模型加 emoji、禁开头套话、随机长度；程序按概率留 emoji、开头撞了重写一次。"""
import random

from sph_reply import generator as G
from sph_reply import humanize as H


class Rng(random.Random):
    """random() 依次吐给定的值，其余照常。"""
    def __init__(self, values, seed=1):
        super().__init__(seed)
        self.values = list(values)

    def random(self):
        return self.values.pop(0) if self.values else 0.99


# ---- 后处理 ----

def test_polish_drops_the_trailing_emoji_most_of_the_time():
    assert H.polish("二周目再吃真的折磨 😂", Rng([0.9])) == "二周目再吃真的折磨"


def test_polish_keeps_one_emoji_sometimes():
    assert H.polish("一起暴富 🤞🚀", Rng([0.1])) == "一起暴富🤞"


def test_polish_removes_emoji_in_the_middle_too():
    assert H.polish("打折入手🎮血赚！慢慢玩 🎮", Rng([0.9])) == "打折入手血赚！慢慢玩"


def test_polish_leaves_emoji_only_reply_alone():
    assert H.polish("🙏", Rng([0.9])) == "🙏"


def test_polish_keeps_cjk_punctuation_and_digits():
    assert H.polish("3号到，【现货】不是12点哦～", Rng([0.9])) == "3号到，【现货】不是12点哦～"


def test_polish_drops_the_full_stop_of_a_short_reply_sometimes():
    assert H.polish("下次带你去。", Rng([0.2])) == "下次带你去"
    assert H.polish("下次带你去。", Rng([0.8])) == "下次带你去。"
    assert H.polish("这条要说得长一点才行，超过二十个字的话，句号就留着不动。", Rng([0.2])).endswith("。")


def test_opener_skips_punctuation_and_space():
    assert H.opener("「哈哈，绝了") == "哈哈"
    assert H.opener(" 是啊是啊") == "是啊"
    assert H.opener("好") == "好"


def test_problem_flags_banned_openers():
    for text in ("哈哈这逻辑绝了", "谢谢喜欢", "是啊，库存在烧钱", "确实，生意难做", "可不是嘛，好东西", "懂你，二周目"):
        assert H.problem(text, []), text


def test_problem_flags_an_opener_used_recently():
    assert "开新" in H.problem("开新档吧", ["开新档更爽", "别吃了"])
    assert H.problem("开新档吧", ["别吃了"]) == ""


def test_problem_flags_stock_phrases():
    assert "暖暖的" in H.problem("看到反馈心里暖暖的", [])
    assert H.problem("这家我也吃过，排队排疯了", []) == ""


def test_length_hint_stays_inside_the_limit():
    for seed in range(50):
        lo, hi = H.length_band(random.Random(seed), 20)
        assert 1 <= lo < hi <= 20


def test_length_hint_skips_bands_above_the_limit():
    assert H.length_band(Rng([0.99]), 10) == (3, 8)


# ---- 提示词 ----

CFG = {"persona": "你是运营者本人", "max_chars": 60, "banned_words": [], "fallback_templates": ["好"]}


def test_reply_prompt_no_longer_invites_emoji_or_thanks():
    system, _ = G.build_prompts("标题", "拍得真好", CFG)
    assert "可以带一个 emoji" not in system
    assert "表达感谢" not in system and "虚心接受" not in system
    assert "不要加 emoji" in system
    assert H.STYLE_RULES.strip() in system


def test_comment_and_reply_prompts_carry_the_style_rules():
    cfg = {"comment_max_len": 50}
    system, _ = G.build_comment_prompts("文案", "博主", cfg)
    assert H.STYLE_RULES.strip() in system and H.BLOGGER_RULES.strip() in system
    system, _ = G.build_reply_prompts("文案", "博主", cfg, target={"content": "说得对"})
    assert H.STYLE_RULES.strip() in system and H.BLOGGER_RULES.strip() in system


def test_examples_prompt_allows_shorter():
    system, _ = G.build_prompts("标题", "好看", CFG, examples=[{"comment": "好看", "reply": "嘿嘿"}])
    assert "长度可以更短" in system


# ---- generate 接上 ----

class Fake:
    def __init__(self, *outs):
        self.outs, self.calls = list(outs), []

    def __call__(self, system, user):
        self.calls.append((system, user))
        return self.outs.pop(0)


def test_generate_rewrites_once_when_the_opener_is_banned():
    ai = Fake("哈哈谢谢你呀 🥰", "收到，你也是")
    assert G.generate("标题", "祝你发财", CFG, ai, Rng([0.9])) == ("ok", "收到，你也是")
    assert len(ai.calls) == 2 and "哈哈" in ai.calls[1][0]


def test_generate_accepts_the_second_try_even_if_it_still_has_a_problem():
    ai = Fake("哈哈好", "哈哈行")
    assert G.generate("标题", "好", CFG, ai, Rng([0.9])) == ("ok", "哈哈行")
    assert len(ai.calls) == 2


def test_generate_avoids_openers_from_recent_replies():
    ai = Fake("一起暴富", "借你吉言")
    assert G.generate("标题", "发财", CFG, ai, Rng([0.9]), recent=["一起飞"]) == ("ok", "借你吉言")


def test_generate_puts_a_length_hint_in_the_prompt():
    ai = Fake("行")
    G.generate("标题", "好", CFG, ai, random.Random(3))
    assert "这一条的长度：大约" in ai.calls[0][0]


def test_generate_samples_at_most_five_examples():
    ex = [{"comment": f"评论{i}", "reply": f"回复{i}"} for i in range(30)]
    ai = Fake("行")
    G.generate("标题", "好", CFG, ai, random.Random(3), examples=ex)
    assert sum(f"回复「回复{i}」" in ai.calls[0][0] for i in range(30)) == 5


def test_generate_user_rewrite_is_left_as_written():
    ai = Fake("哈哈加了个表情 😂")
    out = G.generate("标题", "好", CFG, ai, Rng([0.9]), instruction="加个表情", previous="好")
    assert out == ("ok", "哈哈加了个表情 😂") and len(ai.calls) == 1


def test_exact_rule_answer_is_untouched():
    rules = [{"id": 1, "keywords": ["多少钱"], "answers": ["哈哈看主页 😂"], "mode": "exact", "enabled": True}]
    assert G.generate("标题", "多少钱", CFG, Fake(), Rng([0.9]), rules=rules) == ("ok", "哈哈看主页 😂")


def test_handover_is_not_retried():
    ai = Fake(G.NEEDS_HUMAN)
    assert G.generate("标题", "在哪", CFG, ai, Rng([0.9]))[0] == "flagged" and len(ai.calls) == 1


def test_blogger_comment_and_reply_are_polished_and_retried():
    cfg = {"comment_max_len": 50}
    ai = Fake("确实，生意难做 🙏", "库存压着谁扛得住")
    assert G.generate_comment("文案", "博主", cfg, ai, rng=Rng([0.9])) == ("ok", "库存压着谁扛得住")
    ai = Fake("是啊，太真实了 😂", "这条街关了好几家")
    assert G.generate_reply("文案", "博主", cfg, ai, target={"content": "店都关了"},
                            rng=Rng([0.9])) == ("ok", "这条街关了好几家")


def test_blogger_decline_still_wins():
    ai = Fake(G.REPLY_DECLINE)
    assert G.generate_reply("文案", "博主", {"comment_max_len": 50}, ai, target={"content": "广告"},
                            rng=Rng([0.9]))[0] == G.DECLINED


def test_blogger_standing_instruction_still_gets_humanized():
    ai = Fake("确实，说得好 😂", "这家我也吃过")
    out = G.generate_comment("文案", "博主", {"comment_max_len": 50}, ai, instruction="语气专业一点", rng=Rng([0.9]))
    assert out == ("ok", "这家我也吃过") and "语气专业一点" in ai.calls[0][0]


def test_recent_drafts_newest_first_and_only_real_replies():
    from sph_reply.store import Storage
    st = Storage.sqlite()
    try:
        aid, _ = st.upsert_account("channels", "v2_a@finder", "号A", "", 1)
        bid, _ = st.upsert_account("channels", "v2_b@finder", "号B", "", 1)
        a, b = st.view(aid), st.view(bid)
        rows = [(a, "1", "sent", "老的"), (a, "2", "drafted", "新的"), (a, "3", "skipped", "跳过的"),
                (a, "4", "pending", ""), (b, "5", "sent", "别的号")]
        for n, (s, cid, status, draft) in enumerate(rows):
            s.add(comment_id=cid, export_id="e", video_title="t", nickname="n", content="c", created_at=1,
                  status=status, reason="", raw={}, seen_at=1)
            st.db.execute(f"UPDATE {st.db.t('comments')} SET draft=?, updated_at=? WHERE comment_id=?",
                      (draft, 100 + n, cid))
        assert a.recent_drafts(10) == ["新的", "老的"]
        assert a.recent_drafts(1) == ["新的"]
    finally:
        st.close()


def test_polish_never_returns_empty():
    assert H.polish("😀。", Rng([0.9, 0.1])) == "。"


def test_user_rewrite_also_samples_at_most_five_examples():
    ex = [{"comment": f"评论{i}", "reply": f"回复{i}"} for i in range(30)]
    ai = Fake("行")
    G.generate("标题", "好", CFG, ai, random.Random(3), examples=ex, instruction="更短", previous="好的")
    assert sum(f"回复「回复{i}」" in ai.calls[0][0] for i in range(30)) == 5


# ---- 参考 GitHub 中文去 AI 味技能补的三条 ----

def test_style_rules_forbid_fake_casual_and_made_up_experience():
    assert "别刻意装随意" in H.STYLE_RULES and "不故意写错字" in H.STYLE_RULES
    assert "不编自己没有的经历" in H.STYLE_RULES


def test_problem_flags_flattery_and_fake_engagement():
    for text in ("说得太对了，库存就是钱", "好问题，看主页", "这家店还行，你觉得呢", "下次再来，记得关注我"):
        assert H.problem(text, []), text
    assert H.problem("库存压着就是钱", []) == ""
