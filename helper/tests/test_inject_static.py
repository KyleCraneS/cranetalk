"""inject.js 静态检查：动作齐全、没有禁用写法、发评论有「明确没发出」的标记。"""
import re
from pathlib import Path

import pytest

import sph_helper

SRC = Path(sph_helper.__file__).with_name("inject.js").read_text(encoding="utf-8")
ACTIONS = ("self", "user_videos", "search", "post_comment", "verify_comment", "hot_comments", "post_media")
RISK_WORDS = ("频繁", "受限", "限制", "风险")


def _function_body(name: str) -> str:
    """取出 `function name(...) {...}` 的函数体（按花括号配对，够用于这个文件）。"""
    m = re.search(rf"function {name}\s*\([^)]*\)\s*\{{", SRC)
    assert m, f"inject.js 里没有 function {name}"
    depth, i = 1, m.end()
    while depth and i < len(SRC):
        depth += {"{": 1, "}": -1}.get(SRC[i], 0)
        i += 1
    return SRC[m.end():i - 1]


@pytest.mark.parametrize("action", ACTIONS)
def test_every_action_is_a_handler(action):
    handlers = re.search(r"var handlers = \{(.*?)\n  \};", SRC, re.S)
    assert handlers, "找不到 handlers 表"
    assert re.search(rf"^\s*{action}\s*:", handlers.group(1), re.M), f"缺少动作 {action}"


@pytest.mark.parametrize("pattern,what", [
    (r"\beval\s*\(", "eval"),
    (r"\bnew\s+Function\b", "new Function"),
    (r"\bFunction\s*\(", "Function 构造"),
    (r"\bset(?:Timeout|Interval)\s*\(\s*[\"'`]", "字符串定时器"),
    (r"\bexecScript\b", "execScript"),
    (r"\bimport\s*\(", "动态 import"),
    (r"dispatchEvent", "派发事件"),
    (r"\.click\s*\(", "模拟点击"),
    (r"\b(?:Keyboard|Mouse|Pointer|Touch|Input)Event\b", "构造键盘/鼠标事件"),
    (r"createEvent|initMouseEvent|initKeyboardEvent", "构造事件"),
    (r"(?i)uiautomation|\bUIA\b", "UIA"),
    (r"defineProperty\s*\(\s*navigator|webdriver|__defineGetter__", "伪装指纹"),
])
def test_no_forbidden_constructs(pattern, what):
    assert not re.search(pattern, SRC), f"inject.js 不能出现：{what}"


def test_page_written_texts_have_no_risk_words():
    # Runner 看到这些词会把小助手暂停 24 小时；只有服务器原文可以带这些词
    for word in RISK_WORDS:
        assert word not in SRC, f"inject.js 自己写的文字不能含「{word}」"


def test_post_comment_marks_not_sent_before_invoke_and_on_rejection():
    assert re.search(r"\bsent\s*[:=]\s*false\b", SRC)
    assert "notSent(" in _function_body("postComment")
    send = _function_body("sendComment")
    assert "notSent(" in send                       # 服务器明确拒绝
    assert re.search(r"reject\(new Error\(", send)  # 结果不明确：不带 sent:false
    assert re.search(r"post_comment\s*:\s*postComment\b", SRC)


def test_comment_call_uses_known_cgi():
    send = _function_body("sendComment")
    assert "is_security_check: true" in send and 'scope: "finderLive"' in send
    assert re.search(r"pc_findercomment\s*:\s*4062\b", SRC)


@pytest.mark.parametrize("fn", ["judge", "mapSelf", "mapVideos", "mapBlogger", "pickBlogger",
                                "mapObjectCtx", "mapUserPageCtx", "userPageMore", "listMore", "findOwnComment"])
def test_decisions_are_small_named_functions(fn):
    body = _function_body(fn)
    assert body.count("\n") < 30, f"{fn} 太长，应保持为小的纯函数"
    for side_effect in ("origInvoke", "probe(", "post(", "localStorage", "location."):
        assert side_effect not in body, f"{fn} 应是纯函数，不该用 {side_effect}"


def test_active_calls_bypass_page_hook():
    # 主动调用走保存下来的原始 invoke：不进被动记录，也不会把评论原文发进探查信标
    assert "getInvoke()" in _function_body("readCgi")
    assert "getInvoke()" in _function_body("sendComment")
    assert "WeixinJSBridge.invoke(" not in SRC


def _ms_const(name: str) -> int:
    m = re.search(rf"var {name} = ([\d\s*]+);", SRC)
    assert m, f"inject.js 里没有 {name}"
    n = 1
    for part in m.group(1).split("*"):
        n *= int(part)
    return n


def test_verify_fits_in_runner_timeout():
    # 核对在页面这边最坏多久：45 秒后不再发新读请求，再加正在读的一页。h10：核对时要重新找视频（本窗口没记下刚发的这条）
    # 也算在这 45 秒里——从核对开始算，45 − 3 秒后不再开始读主页新的一页，再加正在读的一页就报错。
    # 加上最多 60 秒的领取窗口，要在 Runner 的 VERIFY_TIMEOUT 之内回结果
    from sph_helper.bridge import CLAIM_SECONDS
    from sph_helper.runner import VERIFY_TIMEOUT
    read, verify, first = _ms_const("READ_TIMEOUT_MS"), _ms_const("VERIFY_BUDGET_MS"), _ms_const("VERIFY_FIRST_WAIT_MS")
    worst_ms = max(verify + read, (verify - first) + read)
    assert CLAIM_SECONDS + worst_ms / 1000 < VERIFY_TIMEOUT
    assert re.search(r"VERIFY_BUDGET_MS - VERIFY_FIRST_WAIT_MS", _function_body("verifyComment"))
    waits = first + _ms_const("VERIFY_RETRY_WAIT_MS")
    assert waits < verify                                     # 正常情况（每页 1 秒内）两遍都读得完


def test_post_comment_fits_in_runner_timeout():
    # h10：发评论在页面这边最坏：读自己身份 20 秒 + 找视频 100 秒（之后不再开始读新的一页）+ 正在读的一页 20 秒；
    # 加上最多 60 秒的领取窗口，还要给发评论本身留出至少 30 秒
    from sph_helper.bridge import CLAIM_SECONDS
    from sph_helper.runner import POST_TIMEOUT
    read, ctx = _ms_const("READ_TIMEOUT_MS"), _ms_const("CTX_BUDGET_MS")
    assert ctx == 100_000 and re.search(r"var USERPAGE_MAX_PAGES = 70;", SRC) and _ms_const("USERPAGE_GAP_MS") == 1000
    assert CLAIM_SECONDS + (read + ctx + read) / 1000 + 30 <= POST_TIMEOUT


def test_material_page_calls_fit_page_timeout():
    # 读热评：读自己身份 + 找视频（含正在读的一页）+ 读评论区第一页；读画面少读评论区那一页。加领取窗口
    from sph_helper import material
    from sph_helper.bridge import CLAIM_SECONDS
    read, ctx = _ms_const("READ_TIMEOUT_MS"), _ms_const("CTX_BUDGET_MS")
    assert CLAIM_SECONDS + (read + ctx + read + read) / 1000 < material.PAGE_TIMEOUT


def test_cache_limits():
    # h10 主页缓存：作品 10 分钟内直接用，页 30 分钟内拿来挑起点；每个博主最多 2000 条，最多 5 个博主
    assert _ms_const("CTX_MAX_AGE_MS") == 10 * 60 * 1000 and _ms_const("UP_PAGE_MAX_AGE_MS") == 30 * 60 * 1000
    assert re.search(r"var UP_MAX_OBJECTS = 2000;", SRC) and re.search(r"var UP_MAX_BLOGGERS = 5;", SRC)


def test_one_lookup_function_for_post_hot_and_media():
    # 发评论前的上下文、读热评、读画面都走同一个找视频的函数，不各写一份
    assert "findVideo(" in _function_body("freshCtx") and "findVideo(" in _function_body("postMedia")
    assert "freshCtx(" in _function_body("hotComments") and "freshCtx(" in _function_body("postComment")
    assert "ctxFromUserPage" not in SRC and "主页第一页" not in SRC


def test_scan_paging_fits_in_runner_timeout():
    # 扫描往后翻主页（h8）：120 秒后不再开始读新的一页，正在读的一页最多再 20 秒；加上最多 60 秒等页面来领
    from sph_helper.bridge import CLAIM_SECONDS
    from sph_helper.runner import SCAN_TIMEOUT
    worst_ms = _ms_const("SCAN_BUDGET_MS") + _ms_const("READ_TIMEOUT_MS")
    assert CLAIM_SECONDS + worst_ms / 1000 < SCAN_TIMEOUT
    assert re.search(r"var SCAN_MAX_PAGES = 70;", SRC) and _ms_const("SCAN_PAGE_GAP_MS") == 1500
