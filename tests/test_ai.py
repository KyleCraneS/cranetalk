import random

import pytest

from sph_reply import filters, generator, notify

NOW = 1_800_000_000
REPLY = dict(persona="p", max_chars=20, banned_words=["加微信"], fallback_templates=["谢谢"])
RULE_AI = {"id": 1, "keywords": ["多少钱", "价格"], "answers": ["价格在主页置顶视频里"], "mode": "ai",
           "enabled": True, "hits": 0}
RULE_EXACT = {"id": 2, "keywords": ["地址", "在哪"], "answers": ["杭州西湖边", "西湖边，主页有定位"],
              "mode": "exact", "enabled": True, "hits": 0}


# ---- 线索 ----

@pytest.mark.parametrize("text,expected", [
    ("我电话 13800138000 联系我", ["phone"]),
    ("138 0013 8000", ["phone"]),
    ("订单号 2023138001380001234", []),
    ("加我微信 abc_12345", ["wechat"]),
    ("vx：Kyle-2024", ["wechat"]),
    ("wxyz123abc 这是乱码", []),
    ("这个怎么买", ["intent"]),
    ("电话13800138000 怎么买", ["phone", "intent"]),
    ("拍得真好", []),
])
def test_detect_lead(text, expected):
    assert filters.detect_lead(text, ["怎么买", "多少钱"]) == expected


def test_contact_info_goes_to_a_human():
    c = {"commentId": "x", "commentContent": "加我 13800138000", "commentNickname": "粉丝",
         "commentCreatetime": str(NOW)}
    got = filters.classify(c, self_nickname="我", now=NOW, min_length=2, max_age_days=7, flag_keywords=[])
    assert got == ("flagged", "留了联系方式，建议人工跟进")


# ---- 关键词规则 ----

def test_match_rules_ignores_case_and_keeps_order():
    rules = [RULE_AI, RULE_EXACT, {**RULE_AI, "id": 3, "keywords": ["VIP"]},
             {**RULE_AI, "id": 4, "keywords": ["真好"], "enabled": False}]
    assert [r["id"] for r in generator.match_rules("这个多少钱，地址在哪", rules)] == [1, 2]
    assert [r["id"] for r in generator.match_rules("有vip吗", rules)] == [3]
    assert generator.match_rules("拍得真好", rules) == []


def test_exact_rule_replies_verbatim_without_calling_ai():
    def boom(system, user):
        raise AssertionError("不应该调用 AI")

    outcome, text = generator.generate("t", "地址在哪", REPLY, boom, random.Random(0), rules=[RULE_EXACT])
    assert outcome == "ok" and text in RULE_EXACT["answers"]


def test_ai_rule_puts_the_answer_into_the_prompt():
    seen = {}

    def fake(system, user):
        seen["system"] = system
        return "价格看主页置顶哦"

    assert generator.generate("t", "多少钱", REPLY, fake, rules=[RULE_AI]) == ("ok", "价格看主页置顶哦")
    assert "价格在主页置顶视频里" in seen["system"] and "多少钱、价格" in seen["system"]


def test_rule_answer_is_used_when_ai_is_not_configured():
    assert generator.generate("t", "多少钱", REPLY, None, rules=[RULE_AI]) == ("ok", "价格在主页置顶视频里")


# ---- 范例、改写、过长重试 ----

def test_examples_appear_in_the_prompt():
    system, _ = generator.build_prompts("t", "c", REPLY, examples=[{"comment": "拍得好", "reply": "谢谢夸奖呀"}])
    assert "拍得好" in system and "谢谢夸奖呀" in system


def test_rewrite_instruction_and_previous_draft_go_to_ai():
    seen = {}

    def fake(system, user):
        seen["system"] = system
        return "懂的都懂"

    out = generator.generate("t", "哈哈", REPLY, fake, instruction="更简短", previous="哈哈是嘛，大家都懂")
    assert out == ("ok", "懂的都懂")
    # 改写要求放在系统提示里（粉丝的评论仿造不了那里的内容）
    assert "更简短" in seen["system"] and "哈哈是嘛，大家都懂" in seen["system"]


def test_rewrite_without_ai_is_refused():
    assert generator.generate("t", "c", REPLY, None, instruction="更简短", previous="x")[0] == "flagged"


def test_too_long_reply_gets_one_shorter_retry():
    calls = []

    def fake(system, user):
        calls.append(system)
        return "字" * 30 if len(calls) == 1 else "短一点了"

    assert generator.generate("t", "c", REPLY, fake) == ("ok", "短一点了")
    assert len(calls) == 2 and "缩短到 20 个字以内" in calls[1] and "缩短到" not in calls[0]


def test_get_api_key_reads_the_process_environment(monkeypatch):
    monkeypatch.setenv("SPH_TEST_KEY_X", "from-env")
    assert generator.get_api_key("SPH_TEST_KEY_X") == "from-env"
    assert generator.get_api_key("SPH_TEST_NO_SUCH_KEY_123") == ""
    assert generator.get_api_key("") == ""


# ---- 通知 ----

@pytest.mark.parametrize("url,expected", [
    ("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k", {"msgtype": "text", "text": {"content": "你好"}}),
    ("https://oapi.dingtalk.com/robot/send?access_token=t", {"msgtype": "text", "text": {"content": "你好"}}),
    ("https://open.feishu.cn/open-apis/bot/v2/hook/x", {"msg_type": "text", "content": {"text": "你好"}}),
    ("https://example.com/hook", {"text": "你好"}),
])
def test_webhook_payload_matches_the_bot_type(url, expected):
    assert notify.build_payload(url, "你好") == expected


def test_send_webhook_posts_json():
    sent = {}

    class R:
        def raise_for_status(self):
            pass

    def post(url, json, timeout):
        sent.update(url=url, json=json)
        return R()

    notify.send_webhook("https://example.com/hook", "你好", post=post)
    assert sent == {"url": "https://example.com/hook", "json": {"text": "你好"}}
