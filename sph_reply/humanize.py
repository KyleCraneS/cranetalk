"""去 AI 味：让 AI 写的回复、评论读起来像真人随手打的字。

「AI 自动评论感觉一眼就看出来是 AI 回复」。发出去的样本几乎每条都是「哈哈／谢谢…呀／是啊／确实」开头、
结尾一个 emoji、句子工整、长度差不多。调研（中文 humanizer 规则、运营经验）的共识：提示词里给具体禁用清单和随机长度，
emoji 由程序按概率决定，不让模型自己加；开头撞了就重写一次。这里只管写法，不碰事实和安全检查（那些在 generator）。
参考 GitHub 中文去 AI 味技能（jiji262/humanizer-chinese、op7418/Humanizer-zh、
ranjiao/shuorenhua 等）补三条：别装随意（「装人味是新的 AI 味」）、不编自己没有的经历、不谄媚不拉互动。
"""
from __future__ import annotations

import random
import re
import unicodedata

# 写进三个提示词（自己号的回复、评论博主的一级评论和回复）的写法规则。规则别太多：太多会互相打架、写得更僵
STYLE_RULES = """
写法（要像真人随手打的字，不像客服，也不像在做总结）：
- 不要用这些词开头：哈哈、谢谢、感谢、是啊、是的、确实、可不是嘛、懂你。
- 不复述对方的话，不总结，不升华，不讲道理。
- 可以是半句话、可以省略主语，句末可以不加句号；但别刻意装随意：不故意写错字，不堆口头禅，不条条都是半句话。
- 一句里最多一个「呀、呢、啦、哦」这类语气词。
- 不编自己没有的经历、地点、数字（比如「我上次也去了」「我家楼下也有」），不知道的就不说。
- 不写「心里暖暖的」「看到你这么说」「一起加油」这类套话，不夸对方「说得太对了」「好问题」，结尾不加「你觉得呢」「关注我」这类拉互动的话。"""

# 评论博主另加（样本里多是「确实，X 但 Y」「可不是嘛」的附和加总结）
BLOGGER_RULES = """
- 不替博主总结观点；可以接视频里一个具体细节说，或者顺口问一句。"""

BANNED_OPENERS = ("哈哈", "谢谢", "感谢", "是啊", "是的", "确实", "可不是", "懂你")
STOCK_PHRASES = ("暖暖的", "看到你这么说", "看到你的反馈", "放心啦", "一起加油", "时间过得真快", "太让人羡慕",
                 # 谄媚和拉互动（GitHub 中文去 AI 味技能的共识：谄媚、假互动结尾都是一眼 AI）
                 "说得太对", "说得真好", "好问题", "你觉得呢", "欢迎常来", "关注我", "点个关注", "点赞关注")

EMOJI_KEEP_RATE = 0.25          # 模型写了 emoji 时留下一个的概率
FULL_STOP_DROP_RATE = 0.5       # 短回复末尾的句号去掉的概率
SHORT_REPLY = 20                # 多短算短回复（字符）

# 长度档位：(下限, 上限, 权重)。自己号的回复短一些，评论博主的一级评论、回复长一些
REPLY_BANDS = ((3, 8, 0.35), (8, 18, 0.45), (18, 35, 0.20))
BLOGGER_BANDS = ((6, 15, 0.40), (15, 30, 0.45), (30, 50, 0.15))

_BASE = "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002B00-\U00002BFF]"
# 一个 emoji：基本字符 + 肤色／变体选择符，或者零宽连接符拼起来的一串；国旗是两个区域指示符
_EMOJI = re.compile(
    "(?:[\U0001F1E6-\U0001F1FF]{2}"
    f"|{_BASE}(?:[\U0001F3FB-\U0001F3FF️]|‍{_BASE})*)")


def _core(text: str) -> str:
    """去掉开头的空白、标点和 emoji，用来看开头。"""
    t = _EMOJI.sub("", text or "")
    i = 0
    while i < len(t) and (t[i].isspace() or unicodedata.category(t[i])[0] in "PS"):
        i += 1
    return t[i:]


def opener(text: str) -> str:
    """开头两个字（跳过标点、空白）。"""
    return _core(text)[:2]


def problem(text: str, recent: list[str]) -> str:
    """这条写法上要重写的原因，没有返回 ""：禁用的开头、最近几条用过的开头、固定套话。"""
    core = _core(text)
    for w in BANNED_OPENERS:
        if core.startswith(w):
            return f"不要用「{w}」开头"
    head = core[:2]
    if len(head) == 2 and head in {opener(r) for r in recent or []}:
        return f"不要用「{head}」开头（最近的回复用过了）"
    for p in STOCK_PHRASES:
        if p in text:
            return f"不要写「{p}」"
    return ""


def polish(text: str, rng: random.Random) -> str:
    """程序这一关：emoji 全部去掉，按 EMOJI_KEEP_RATE 在末尾留下第一个；短回复末尾的句号按概率去掉。
    整条只有 emoji 的不动。"""
    marks = _EMOJI.findall(text or "")
    out = text
    if marks:
        bare = " ".join(_EMOJI.sub("", text).split())
        if not bare:
            return text
        out = bare + (marks[0] if rng.random() < EMOJI_KEEP_RATE else "")
    if out.endswith("。") and 1 < len(out) <= SHORT_REPLY and rng.random() < FULL_STOP_DROP_RATE:
        out = out[:-1]
    return out


def length_band(rng: random.Random, limit: int, bands: tuple = REPLY_BANDS) -> tuple[int, int]:
    """按权重随机抽一档长度；上限超过 limit 的档不要，一档都不剩就是 (1, limit)。"""
    fit = [b for b in bands if b[1] <= limit]
    if not fit:
        return (1, max(2, limit))
    total = sum(w for _, _, w in fit)
    x, acc = rng.random() * total, 0.0
    for lo, hi, w in fit:
        acc += w
        if x < acc:
            return (lo, hi)
    return fit[-1][0], fit[-1][1]


def length_line(rng: random.Random, limit: int, bands: tuple = REPLY_BANDS) -> str:
    lo, hi = length_band(rng, limit, bands)
    return f"\n\n这一条的长度：大约 {lo} 到 {hi} 个字。"


def pick_examples(examples: list, rng: random.Random, n: int = 5) -> list:
    """范例每次随机抽 n 条（不固定最新几条，免得一直学同一种腔调），按原来的先后排。"""
    if len(examples) <= n:
        return list(examples)
    idx = sorted(rng.sample(range(len(examples)), n))
    return [examples[i] for i in idx]
