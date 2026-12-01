"""判断一条评论要回复、忽略，还是转人工；并找出线索。"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

WX_CODE = re.compile(r"/:[A-Za-z0-9:+\-()@,!?'&<>*$#%^~|.]+")      # 微信表情代码，例如 /:strong、/::)
_WX_EMOJI = re.compile(r"\[[^\[\]]{1,8}\]|" + WX_CODE.pattern)     # 再加上 [微笑] 这种写法
_NON_TEXT = re.compile(r"[\W_]+", re.UNICODE)                      # 标点、空白、emoji

# 看不见的字符：零宽空格、方向控制符、软连字符等。夹在号码中间用来躲识别
_INVISIBLE = re.compile("[­͏؜ᅟᅠ឴឵᠋-᠏​-‏‪-‮"
                        "⁠-⁯ㅤ︀-️﻿ﾠ]")
_CN_DIGITS = str.maketrans("零〇一二三四五六七八九壹贰叁肆伍陆柒捌玖幺", "001234567891234567891")

PHONE = re.compile(r"(?<!\d)(?:\+?86)?1[3-9]\d{9}(?!\d)")          # 大陆手机号，可以带 +86
_DIGIT_GAP = re.compile(r"(?<=\d)[ \-.·_,/]+(?=\d)")               # 「138 0013 8000」「138.0013.8000」里的分隔
_CN_RUN = re.compile(r"[零〇一二三四五六七八九壹贰叁肆伍陆柒捌玖幺]{11,}")       # 用汉字写的号码
_WX_ID = r"([A-Za-z][-_A-Za-z0-9]{5,19})"
WECHAT_ID = re.compile(
    r"(?:(?:微信|薇信|威信|微x|v信|卫星|加[v微薇威]|[+➕][v微薇威]) ?(?:号|id)? ?[:：是]? ?"
    r"|(?<![A-Za-z0-9])(?:vx|wx|weixin|wechat)(?: ?(?:号|id) ?[:：是]? ?| ?[:：是] ?| ))" + _WX_ID,
    re.IGNORECASE)
QQ_ID = re.compile(r"(?:(?<![A-Za-z0-9])qq|扣扣|企鹅) ?(?:号|群)? ?[:：是]? ?\d{5,12}(?!\d)", re.IGNORECASE)


def strip_invisible(text: str) -> str:
    return _INVISIBLE.sub("", text or "")


def normalize(text: str) -> str:
    """识别之前先把文字摆正：全角转半角、去掉看不见的字符、连续空白压成一个空格。

    粉丝会用全角字、零宽字符来躲关键词；连续空白压掉之后，下面的正则也不会在长串空格上卡住。
    """
    text = _INVISIBLE.sub("", unicodedata.normalize("NFKC", text or ""))
    return " ".join(text.split())


def text_length(content: str) -> int:
    """去掉微信表情、emoji、标点后剩下的字数。"""
    return len(_NON_TEXT.sub("", _WX_EMOJI.sub("", content or "")))


def to_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def is_self(c: dict[str, Any], self_nickname: str, self_username: str, strict: bool = False) -> bool:
    """这条评论（或回复）是不是号主自己发的。

    strict=True：已经确认过微信会给号主自己的评论带上账号 ID，这时两边都有账号 ID 就只比 ID，
    别人把昵称改成和号主一样也骗不过去。没确认之前保守处理：ID 对不上还会再看昵称。
    """
    theirs = c.get("username") or ""
    if self_username and theirs == self_username:
        return True
    if strict and self_username and theirs:
        return False
    return bool(self_nickname) and (c.get("commentNickname") or "") == self_nickname


def has_self_username(comment: dict[str, Any], self_username: str) -> bool:
    """这条评论或它下面的回复里，有没有带着号主账号 ID 的。"""
    if not self_username:
        return False
    if (comment.get("username") or "") == self_username:
        return True
    return any(isinstance(sub, dict) and (sub.get("username") or "") == self_username
               for sub in comment.get("levelTwoComment") or [])


def detect_lead(content: str, intent_keywords: list[str]) -> list[str]:
    """找线索：留了手机号（phone）、微信号或 QQ 号（wechat），或命中意向词（intent）。"""
    text = normalize(content)
    found: list[str] = []
    digits = _DIGIT_GAP.sub("", text)
    spelled = any(PHONE.search(run.translate(_CN_DIGITS)) for run in _CN_RUN.findall(text))
    if PHONE.search(digits) or spelled:
        found.append("phone")
    if WECHAT_ID.search(text) or QQ_ID.search(text):
        found.append("wechat")
    low = text.lower()
    if any(k and normalize(k).lower() in low for k in intent_keywords):
        found.append("intent")
    return found


def age_reason(days: int) -> str:
    """「评论太老」这个忽略原因的文案；is_age_reason 认的就是这个格式。"""
    return f"超过 {days} 天"


def is_age_reason(reason: str) -> bool:
    """这个忽略原因是不是 age_reason 写的（「超过 N 天」）。"""
    return bool(re.fullmatch(r"超过 \d+ 天", reason or ""))


def classify(comment: dict[str, Any], *, self_nickname: str, now: int,
             min_length: int, max_age_days: int, flag_keywords: list[str],
             self_username: str = "", strict: bool = False) -> tuple[str, str]:
    """返回 (状态, 原因)。状态为 pending / skipped / flagged。"""
    content = comment.get("commentContent") or ""

    if is_self(comment, self_nickname, self_username, strict):
        return "skipped", "自己发的评论"

    for sub in comment.get("levelTwoComment") or []:
        if isinstance(sub, dict) and is_self(sub, self_nickname, self_username, strict):
            return "skipped", "已经回复过"

    created = to_int(comment.get("commentCreatetime"))
    if max_age_days > 0 and created > 0 and now - created > max_age_days * 86400:
        return "skipped", age_reason(max_age_days)

    if detect_lead(content, [])[:1]:
        return "flagged", "留了联系方式，建议人工跟进"

    plain = normalize(content)
    for word in flag_keywords:
        if word and (word in content or normalize(word) in plain):
            return "flagged", f"命中关键词：{word}"

    if text_length(content) < min_length:
        return "skipped", "内容太短或只有表情"

    return "pending", ""
