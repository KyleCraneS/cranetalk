"""给博主写的评论，字数不算标点（generator.comment_chars）；自己视频号的回复照旧按字符数算。

前端 blChars 用同一套规则，两边对同一批字符串的结果在 test_webui_bloggers 里用 node 比对。
"""
from sph_reply import generator

CFG = {"comment_max_len": 10}
REPLY = dict(persona="p", max_chars=10, banned_words=[], fallback_templates=["谢谢"])


def fake(*texts):
    """依次返回 texts 的假 completer，记下每次的 system。"""
    seen = []
    it = iter(texts)

    def call(system, user):
        seen.append(system)
        return next(it)
    return call, seen


def test_comment_chars_rule():
    cc = generator.comment_chars
    assert cc("今天天气真好！") == 6
    assert cc("好看，真的好看。。。") == 6
    assert cc("Hello, world!") == 10 and cc("Hello world") == 10              # 空格、ASCII 标点不算
    assert cc("《书》【推荐】“好”（棒）…—·～~、；：？！") == 5                      # 中文标点、波浪号不算
    assert cc("👍👍") == 2 and cc("👨\u200d👩\u200d👧") == 3 and cc("❤\ufe0f") == 1   # 按码点；零宽连接符、变体选择符不算
    assert cc("全角\u3000空格\t换行\n") == 6
    assert cc("$5+3=8") == 6 and cc("100%") == 3                               # 货币、数学符号照算，% 是标点
    assert cc("") == 0 and cc(None) == 0


def test_comment_prompt_says_punctuation_not_counted():
    system, _ = generator.build_comment_prompts("文案", "小王", CFG)
    assert "- 不超过 10 个字（标点符号不算），用简体中文" in system


def test_punctuation_does_not_make_a_comment_too_long():
    text = "好看，真好看！太好看了！！"                                                # 9 个字 + 4 个标点
    call, seen = fake(text)
    assert generator.generate_comment("文案", "小王", CFG, call) == ("ok", text)
    assert len(seen) == 1                                                      # 没超：不用让 AI 缩短


def test_too_long_comment_is_shortened_once_then_flagged_with_new_wording():
    call, seen = fake("这一条评论写得实在是太长了呀", "还是太长了这一条评论写得")              # 14 个字、12 个字
    status, why = generator.generate_comment("文案", "小王", CFG, call)
    assert status == "flagged" and why == "评论超过 10 个字（标点不算）：还是太长了这一条评论写得"
    assert len(seen) == 2 and "请缩短到 10 个字以内（标点符号不算），意思不变。" in seen[1]


def test_raw_length_still_capped_for_the_database_column():
    """标点不算字数以后，一条评论连标点也不能超过 400 个字符（库里的栏位是 VARCHAR(400)）。"""
    long_raw = "好" + "！" * 400
    call, seen = fake(long_raw, long_raw)
    status, why = generator.generate_comment("文案", "小王", CFG, call)
    assert status == "flagged" and why.startswith("评论连标点超过 400 个字符：")
    assert len(seen) == 2                                                      # 先让 AI 缩短过一次


def test_own_account_replies_still_count_every_character():
    """自己视频号的回复（reply.max_chars）不动：标点照样算字数。"""
    call, seen = fake("好看，真好看！太好看了！！", "好看，真好看！太好看了！！")
    status, why = generator.generate("标题", "评论", REPLY, call)
    assert status == "flagged" and why == "回复超过 10 个字：好看，真好看！太好看了！！"
    assert len(seen) == 2
