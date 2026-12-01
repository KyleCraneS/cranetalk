"""内容兜底：评论、回复少于 MIN_COMMENT_CHARS 个字，或和这个号最近发过的太像，就让 AI 重写一次；
重写后还不行就转人工（flagged），不自动发。视频号评论被限成「仅自己可见」后要求加。"""
from sph_reply import generator

CFG = {"comment_max_len": 50}
TARGET = {"content": "这个菜我上次做糊了"}


class Fake:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, system, user):
        self.calls.append((system, user))
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


def test_min_chars_is_six():
    assert generator.MIN_COMMENT_CHARS == 6


def test_too_short_comment_is_rewritten_once():
    f = Fake("好看", "火候这一步讲得太清楚了，收藏")
    assert generator.generate_comment("教你做红烧肉", "小王", CFG, f) == ("ok", "火候这一步讲得太清楚了，收藏")
    assert len(f.calls) == 2 and "至少 6 个字" in f.calls[1][0]


def test_still_too_short_after_rewrite_goes_to_human():
    f = Fake("好看")
    res, reason = generator.generate_comment("教你做红烧肉", "小王", CFG, f)
    assert res == "flagged" and "太短" in reason and len(f.calls) == 2


def test_punctuation_does_not_count_toward_min():
    f = Fake("好！！！看。。。", "火候这一步讲得太清楚了")
    res, text = generator.generate_comment("教你做红烧肉", "小王", CFG, f)
    assert (res, text) == ("ok", "火候这一步讲得太清楚了")


def test_too_similar_to_recent_is_rewritten():
    recent = ["火候这一步讲得太清楚了，收藏了"]
    f = Fake("火候这一步讲得真清楚，收藏了", "原来糖色要小火慢慢炒，学到了")
    res, text = generator.generate_comment("教你做红烧肉", "小王", CFG, f, recent=recent)
    assert (res, text) == ("ok", "原来糖色要小火慢慢炒，学到了")
    assert "太像" in f.calls[1][0] and "火候这一步讲得太清楚了" in f.calls[1][0]


def test_still_too_similar_after_rewrite_goes_to_human():
    recent = ["火候这一步讲得太清楚了，收藏了"]
    f = Fake("火候这一步讲得真清楚，收藏了")
    res, reason = generator.generate_comment("教你做红烧肉", "小王", CFG, f, recent=recent)
    assert res == "flagged" and "太像" in reason


def test_different_enough_is_kept_without_extra_call():
    recent = ["火候这一步讲得太清楚了，收藏了", "这个颜色看着就有食欲"]
    f = Fake("原来糖色要小火慢慢炒，学到了")
    assert generator.generate_comment("教你做红烧肉", "小王", CFG, f, recent=recent)[0] == "ok"
    assert len(f.calls) == 1


def test_similarity_ignores_punctuation_and_spaces():
    assert generator.too_similar("火候 讲得太清楚了！！", ["火候讲得太清楚了。"]) == "火候讲得太清楚了。"
    assert generator.too_similar("原来糖色要小火慢慢炒", ["火候讲得太清楚了"]) == ""
    assert generator.too_similar("随便", []) == ""


def test_reply_too_short_is_rewritten_and_too_similar_goes_to_human():
    f = Fake("哈哈", "糊了别灰心，我第一次也是")
    assert generator.generate_reply("教你做红烧肉", "小王", CFG, f, target=TARGET) == ("ok", "糊了别灰心，我第一次也是")
    f = Fake("糊了别灰心，我第一次也这样")
    res, reason = generator.generate_reply("教你做红烧肉", "小王", CFG, f, target=TARGET,
                                           recent=["糊了别灰心，我第一次也是"])
    assert res == "flagged" and "太像" in reason


def test_reply_decline_on_rewrite_is_still_a_decline():
    f = Fake("哈哈", generator.REPLY_DECLINE)
    assert generator.generate_reply("教你做红烧肉", "小王", CFG, f, target=TARGET)[0] == generator.DECLINED


def test_handover_is_not_rewritten():
    f = Fake("NEEDS_HUMAN")
    res, _ = generator.generate_comment("教你做红烧肉", "小王", CFG, f, recent=["NEEDS_HUMAN"])
    assert res == "flagged" and len(f.calls) == 1
