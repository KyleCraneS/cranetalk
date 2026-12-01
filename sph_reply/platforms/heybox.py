"""小黑盒（www.xiaoheihe.cn）客户端。

设计：docs/superpowers/specs/2026-11-18-heybox-client-design.md；计划：docs/superpowers/plans/2026-11-18-heybox-client.md。
计划任务 1–3、3b 已写：映射、读的一半（list_posts、list_comments、list_replies、check_login、ping）、回复和回读（reply）、
读全所有页（3b）。
**还没登记进共用文件（任务 4：config、caps、login、probe、accounts、前端），所以平台上还看不到小黑盒**，只用假浏览器测过。

和 XiaohongshuClient 同一套接口，service.sync／service.send 不用改。字段、选择器来自 对公开帖子页的
只读采样（没登录，tests/fixtures/platforms/heybox-*，id 已去敏），这些是网页自己用的内部接口，没有官方文件，改版时可能失效。

做法（同小红书）：小黑盒每个接口都带签名（hkey、_time、nonce，写接口还有 _rnd）。
- 读：只读页面自己发出的请求的响应（Page.capture／click_capture），不在页面里 fetch，不自己算签名；
- 写：在帖子页上像人一样点评论正文、输入、点「发送」；**点了「发送」之后绝不自动重发**；
- 不改浏览器指纹、不轮换代理、不做任何反检测。

网页上的情况（11-18 真号核对）：登录后帖子页先给第一页评论（约 30 楼，按热度排，网页没有排序可点），在页面里滚到底，
页面自己一页页取后面的（一页约 20 楼）；每楼随楼带回 0–2 条楼中楼，更多的要点「全部 N 条回复」。
一楼读没读全只看 child_num（样本里有 child_num 比带回的多、has_more 却是 0 的楼），不信 has_more。
"""
from __future__ import annotations

import json
import random
import re
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator
from urllib.parse import parse_qs, urlsplit

from ..browser.cdp import BrowserError
from ..browser.pool import BrowserBusy
from ..client import (AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, IncompleteReplies, NeedsManualCheck,
                      RepliesUnreadable, RiskControl)
from .douyin import NOT_SENT, parse_time, reply_count_of, to_count
from .login import profile_name
from .xiaohongshu import BROWSER_COOKIE_FIELDS, _Tab, thread_rows

WWW = "https://www.xiaoheihe.cn"
HOME = WWW + "/app/bbs/home"
PROFILE_URL = WWW + "/app/user/profile/"
LINK_URL = WWW + "/app/bbs/link/"
RESTORE = "/account/restore_login"
EVENTS = "/bbs/app/profile/events"
TREE = "/bbs/app/link/tree"
SUB = "/bbs/app/comment/sub/comments"
CREATE = "/bbs/app/comment/create"
PERMISSION = "/bbs/app/api/user/permission"      # 帖子页自己查评论权限的接口（只读它的响应当证据，不自己发）
MAX_REPLY_CHARS = 300                # 一条回复最多几个字（小黑盒的上限没查到，先定 300，实测看到平台提示再改）
IP_LOCATION_MAX = 12                 # IP 属地超过这么多字当没给（同 web._ip_location）
PING_FRESH_SECONDS = 600
PAGE_GAP = (3, 8)                    # 秒：同一个号两次打开页面之间随机隔这么久
DEFAULT_COMMENT_PAGES = 3            # 楼中楼开关打开时，每楼最多点几次「全部 N 条回复」（每次 10 条）
SUB_WAIT = 10                        # 秒：点「全部 N 条回复」后最多等 sub/comments 这么久
READY_WAIT = 5.0                     # 秒：等按钮、回复框、「发送」可点，各最多等这么久
POLL_STEP = 0.5                      # 秒：等的时候隔多久看一次
GATE_WAIT = 10.0                     # 秒：点评论前，评论权限在「校验中」或还没找到回复框时最多等这么久（按次数算，同 _wait_for）
MAX_THREADS = 5000                   # 内存里最多记这么多楼的楼中楼（list_replies 用）
LOGIN_STATUSES = ("login", "relogin")    # 接口 status 是这两个＝没登录（没登录时 restore_login 回 login，已实测）
CAPTCHA_STATUSES = ("show_captcha",)   # 接口回这个，页面就弹腾讯滑块（帖子页源码的响应拦截；本机不登录打开帖子页 tree 实测）
CAPTCHA_WAIT = 3                     # 秒：该有的响应没等到时，再看这么久有没有滑块遮罩画出来
FAILED_STATUSES = ("failed",)        # comment/create 明说没收下的 status（小黑盒别的接口出错回 failed）；没见过的一律当不确定
REJECTED = -3                        # 平台明确拒收的错误码：小黑盒出错只给文字 status／msg，没有数字码
READBACK_PAGES = 10                  # 回读最多点几次「全部 N 条回复」（楼中楼按时间升序，新回复在最后）
READBACK_DELAY = 5.0                 # 秒：拿到新评论 id 之后，隔多久再打开一次核对
POST_WAIT = 15                       # 秒：点「发送」后最多等 comment/create 这么久
MAX_TREE_PAGES = 50                  # 一篇帖子最多读这么多页评论（一页约 20 楼）；再多就整篇报错、下次再读
SCROLL_GAP = (2, 4)                  # 秒：读评论时两次滚到底之间随机隔这么久
SCROLL_WAIT = 6                      # 秒：滚到底后最多等页面自己取下一页 tree 这么久
SCROLL_MISSES = 2                    # 连着这么多次滚到底都没取到下一页：算读不下去了
SCROLL_JS = "window.scrollTo(0, document.body.scrollHeight)"
EXPAND_GAP = (1.5, 4)                # 秒：每次点「全部 N 条回复」之前随机停这么久（不连着点）
MAX_EXPAND_FLOORS = 20               # 楼中楼开关打开时，一次同步（list_posts 开头算起，所有帖子加起来）最多展开这么多楼；
                                     # 后面的楼这次不点，算没读全（转人工）
BANNED_MARKERS = ("禁言", "封禁", "被限制", "限制评论", "暂时无法评论")   # 发表被拒的说法里有这些＝这个号被管住了，当风控
                                     # （不收光秃秃的「限制」：「字数超出限制」只是这一条被拒，不该停掉整个号）
VERIFY_MARKERS = ("验证", "captcha")

EMPTY_TEXT = "回复内容是空的，这次没发"
LOGIN_LOST = "小黑盒登录已失效，请重新扫码"
OTHER_ACCOUNT = "这份登录属于另一个小黑盒号，请用这个号重新扫码"
RISK_TEXT = "小黑盒要求安全验证，需要在小黑盒网页里手动处理"
BUSY_TEXT = "浏览器正忙，稍后再试"
NO_RESPONSE_TEXT = "点了发送，但没等到小黑盒的回应，请到小黑盒里查看这条评论有没有回复"
UNCONFIRMED_TEXT = "小黑盒回了发送成功，但重新打开没看到这条回复，请到小黑盒里查看"
RISK_AFTER_SEND_TEXT = "点了发送后小黑盒弹出了安全验证，回复可能已经发出，请到小黑盒里查看并处理验证"
UNKNOWN_STATUS_TEXT = "点了发送，小黑盒回的结果看不懂（{status}），回复可能已经发出，请到小黑盒里查看"
ID_CONFUSED_TEXT = "小黑盒回了发送成功，但给的新评论 id 和被回复的评论一样，没法核对，请到小黑盒里查看"
NO_ID_TEXT = "缺少评论 id，没法回复"
NOT_FOUND_TEXT = "帖子页上没找到这条评论，这次没发"
PARTIAL_TEXT = "这篇帖子评论没读全（读到第 {k}／{n} 页），下次同步再读"
UNREADABLE_TREE_TEXT = "小黑盒返回的评论数据看不懂（网页可能改版了）"
OWNER_REPLIED_TEXT = "已经回复过（号主在小黑盒里回过这条评论），这次没发"
NO_CONTENT_TEXT = "帖子页上点不到这条评论，这次没发"
NO_INPUT_TEXT = "点了评论，但回复框没有出来，这次没发"
WRONG_TARGET_TEXT = "回复框里显示的回复对象不是这条评论，这次没发"
INPUT_MISMATCH_TEXT = "回复框里的文字和要发的不一致，这次没发"
SEND_NOT_READY_TEXT = "文字输进去了，但「发送」一直点不了，这次没发"
SEND_GONE_TEXT = "「发送」按钮不见了，没有点下去，这次没发"
# 腾讯滑块遮罩盖住整页时，键盘输入照样进编辑器，鼠标点「发送」却落在遮罩上（11-19 号 12 三次「没等到回应」）。
# 程序绝不替人拖滑块、也不想办法绕过：看到就停下报告
CAPTCHA_TEXT = ("小黑盒要求做滑块验证，程序不会替你做，已经停下，没有发出任何回复，可以放心重发。"
                "过半小时左右再试；一直这样的话，到账号页重新扫码登录这个号再试")
COVERED_TEXT = "「发送」按钮被别的东西挡住了，没有点下去，这次没发，可以放心重发"
# 回复框展开时「发送」那排菜单有 0.5 秒进场动画（帖子页样式 link-reply-menu-show：高度 0→38px、max-width 0→300px、
# overflow hidden），开头约 250 毫秒按钮被裁掉，点下去落在外层 div.link-reply__input-wrapper 上（页面的 onReply，已展开时什么都不做）。
# 点之前等它稳下来；等满 READY_WAIT 秒还不稳就不点
NOT_STEADY_TEXT = "「发送」按钮一直没稳定下来，没有点下去，这次没发，可以放心重发"
GATE_DENIED_TEXT = "网页上小黑盒没让这个号评论（原因：暂无评论权限），这次没发，可以放心重发。过一会儿再发一次；一直这样的话，请到小黑盒 App 里看看这个号能不能评论"
GATE_GREY_TEXT = "网页上小黑盒没让这个号评论（原因：回复框是灰的），这次没发，可以放心重发。过一会儿再发一次；一直这样的话，请到小黑盒 App 里看看这个号能不能评论"
GATE_ERROR_TEXT = "网页上小黑盒没让这个号评论（原因：评论权限获取失败），这次没发，可以放心重发。过几分钟再发一次"
GATE_CHECKING_TEXT = "网页上小黑盒没让这个号评论（原因：评论权限一直在校验中），这次没发，可以放心重发。过几分钟再发一次"
# 关卡状态 → 写进失败原因里的说法；不在这六个里（包括不是字符串）的写「看不懂」
GATE_LABELS = {"allowed": "放行", "checking": "评论权限校验中", "error": "评论权限获取失败",
               "denied": "暂无评论权限", "grey": "回复框是灰的", "none": "没找到回复框"}
GATE_UNKNOWN_LABEL = "看不懂"
REOPENED_TEXT = "；重开过一次帖子页"          # 后面接「（第一次：…；停在「…」）」，见 HeyboxClient._evidence
SAME_TEXT_TEXT = "帖子页上有别的评论和这条一字不差，核对不了回复框指着的是哪一条，这次没发，请到小黑盒里回复"


def server_error_text(status: int) -> str:
    """点了发送、comment/create 回了 5xx：服务器那边出了错，不知道收下没有。"""
    return f"点了发送，但小黑盒回了服务器错误（HTTP {status}），不确定发出去没有，请到小黑盒里查看这条评论有没有回复"


def replied_unread_text(why: str) -> str:
    """评论已经有回复、楼中楼又读不全：不发、转人工的说法（同 xiaohongshu.replied_unread_text，平台换成小黑盒）。"""
    return f"这条已经有回复，读不到是谁回的（{why.strip()[:60] or '读取失败'}），请到小黑盒里查看"


def _squash(text: Any) -> str:
    """比对文字用：&nbsp; 当空格，连续空白并成一个，去掉首尾。"""
    return " ".join(str(text).replace(" ", " ").split())


def link_url(export_id: str) -> str:
    """帖子页网址（exportId 是 str(linkid)）。"""
    return LINK_URL + str(export_id)


def reply_text(content: Any) -> str:
    """发送流程第 1 步：换行换成空格（在编辑器里按回车可能直接发出去），去掉首尾空白，表情码原样。
    空的、超过 MAX_REPLY_CHARS 字的抛 ChannelsError(code=NOT_SENT)（这时还没打开页面）。"""
    text = str(content or "")
    for line_break in ("\r\n", "\r", "\n", " ", " "):
        text = text.replace(line_break, " ")
    text = text.strip()
    if not text:
        raise ChannelsError(EMPTY_TEXT, code=NOT_SENT)
    if len(text) > MAX_REPLY_CHARS:
        raise ChannelsError(f"回复有 {len(text)} 字，超过小黑盒的 {MAX_REPLY_CHARS} 字上限，这次没发", code=NOT_SENT)
    return text


def floor_complete(child_num: Any, read: int, more: bool) -> bool:
    """一楼的楼中楼读全没有：child_num 是整数、读到的条数不少于它、并且平台没说还有更多，才算读全。
    child_num 没给、看不懂当没读全（不知道有几条，就不能说「号主没回过」）。"""
    if isinstance(child_num, bool):
        return False
    try:
        total = int(child_num)
    except (TypeError, ValueError):
        return False
    return total >= 0 and read >= total and not more


# ---------------------------------------------------------------- 映射

def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _uid(value: Any) -> str:
    """userid 之类的数字 id 变成字符串；没给、0、不是数字的是 ""。"""
    if isinstance(value, bool) or value is None:
        return ""
    text = str(value).strip()
    return text if text.isdigit() and int(text) > 0 else ""


def map_moment(raw: dict[str, Any], self_uid: str) -> dict[str, Any] | None:
    """自己主页 events 里的一条 moment → service 认得的作品（键同 xiaohongshu.map_note）。
    不是 self_uid 发的（转发、别人的）、关了评论（hide_comment 是 1）、没有 linkid 的返回 None。"""
    if not isinstance(raw, dict):
        return None
    link_id = _uid(raw.get("linkid"))
    if not link_id or not self_uid or _uid(raw.get("userid")) != str(self_uid):
        return None
    if to_count(raw.get("hide_comment")) == 1:
        return None
    title = _text(raw.get("title")).strip() or _text(raw.get("description")).strip()[:30] or "帖子"
    thumbs = raw.get("thumbs") if isinstance(raw.get("thumbs"), list) else []
    cover = thumbs[0] if thumbs and isinstance(thumbs[0], str) else ""
    return {
        "exportId": link_id,
        "createTime": parse_time(raw.get("create_at")),
        "commentCount": to_count(raw.get("comment_num")),
        "desc": {"description": title, "media": [{"coverUrl": cover}] if cover else []},
        "link": link_url(link_id),
        "likeCount": to_count(raw.get("up")),
        "forwardCount": to_count(raw.get("forward_num")),
    }


def read_count_of(link: Any) -> int | None:
    """帖子页 tree 的 link 里的浏览数（click，真样本是整数）。没给或看不懂（布尔、负数、小数、「1.2万」这类字）返回 None：
    不知道就不交给 service，service 沿用库里的，不写成 0。"""
    value = link.get("click") if isinstance(link, dict) else None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        return int(value.strip())
    return None


def _ip_location(value: Any) -> str:
    text = _text(value).strip()
    return text if len(text) <= IP_LOCATION_MAX else ""


def _images(value: Any) -> list[str]:
    out = []
    for pic in value if isinstance(value, list) else []:
        url = pic.get("url") if isinstance(pic, dict) else None
        if isinstance(url, str) and url.strip():
            out.append(url.strip())
    return out


def map_comment(raw: dict[str, Any], self_uid: str = "") -> dict[str, Any]:
    """一条评论（一级或楼中楼：tree 里一楼 comment[] 的一项，或 sub/comments 的一行）→ service 认得的评论
    （键同 xiaohongshu.map_comment）。levelTwoComment 一律是 []（一级评论的由 map_floor 填）。

    号主认法（宁可少回）：userid 是 self_uid，或 is_link_owner 是 1。rootCommentId 一律是 ""（楼中楼行由 thread_rows 填）；
    targetCommentId 是 replyid（回的是哪一条），没有是 ""。replyCount 是 child_num，没给或看不懂是 None（不当 0）。"""
    user = raw.get("user")
    if not isinstance(user, dict):
        user = {}
    username = _uid(raw.get("userid")) or _uid(user.get("userid"))
    owner = to_count(raw.get("is_link_owner")) == 1
    return {
        "commentId": _uid(raw.get("commentid")),
        "commentNickname": _text(user.get("username")),
        "username": username,
        "commentContent": _text(raw.get("text")),
        "commentCreatetime": parse_time(raw.get("create_at")),
        "commentLikeCount": to_count(raw.get("up")),
        "commentHeadurl": _text(user.get("avatar")),
        "levelTwoComment": [],
        "replyCount": reply_count_of(raw.get("child_num")),
        "isAuthor": (bool(self_uid) and username == str(self_uid)) or owner,
        "images": _images(raw.get("imgs")),
        "ipLocation": _ip_location(raw.get("ip_location")),
        "rootCommentId": "",
        "targetCommentId": _uid(raw.get("replyid")),
    }


def map_floor(floor: dict[str, Any], self_uid: str = "") -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """tree 里的一楼（{"comment": [根, 楼中楼…]}）→ (映射好的一级评论, 原始的随楼楼中楼)。
    一级评论的 levelTwoComment 是映射好的随楼楼中楼。comment[] 空的、根不是 dict 或没有 commentid 的返回 None。"""
    rows = floor.get("comment") if isinstance(floor, dict) else None
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        return None
    root = map_comment(rows[0], self_uid)
    if not root["commentId"]:
        return None
    subs = [r for r in rows[1:] if isinstance(r, dict)]
    root["levelTwoComment"] = [map_comment(s, self_uid) for s in subs]
    return root, subs


def identity_of(body: Any) -> dict[str, str] | None:
    """restore_login 的响应 → {"uid", "nickname"}。status 不是 ok、读不到纯数字的 uid 返回 None。
     真号扫码核对：登录后是 result.account_detail.userid／username 和 result.profile.heybox_id／nickname
    （主页 events 里自己帖子的 userid 和它对得上）。uid 只认 account_detail.userid，没有退路（login.py：同一个号
    绝不能因为换了来源而按两个 uid 绑两次，宁可登录失败）；昵称不是身份，依次试 account_detail.username、
    profile.nickname。"""
    if not isinstance(body, dict) or body.get("status") != "ok":
        return None
    result = body.get("result")
    if not isinstance(result, dict):
        return None
    detail, profile = _dict(result.get("account_detail")), _dict(result.get("profile"))
    uid = _uid(detail.get("userid"))
    if not uid:
        return None
    nickname = _text(detail.get("username") or profile.get("nickname")).strip()
    return {"uid": uid, "nickname": nickname}


# ---------------------------------------------------------------- 页面元素（JS 片段）
# 都是求值结果为元素或 null 的 JS 表达式（交给 Page.click／click_capture），选择器来自 公开帖子页的 DOM 采样。
# 只认看得见的元素（宽高都大于 0）：浏览器层对零尺寸的元素也会照点。评论 id 用 json.dumps 转义后
# 在 JS 里和 data-comment-id 比，不拼进 CSS 选择器。

_VISIBLE = "const vis = e => { if (!e) return false; const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };"


def _iife(body: str) -> str:
    return "(() => { " + _VISIBLE + " " + body + " })()"


def present_js(element_js: str) -> str:
    """「这个元素在不在」：求值为 true／false（用来轮询等它出现）。"""
    return f"!!({element_js})"


def _item_js(selector: str, cid: str) -> str:
    return _iife(f"const id = {json.dumps(str(cid))};"
                 f" for (const e of document.querySelectorAll({json.dumps(selector)})) {{"
                 " if (e.getAttribute('data-comment-id') === id && vis(e)) return e; }"
                 " return null;")


def root_item_js(cid: str) -> str:
    """一楼（一级评论）的元素：.link-comment__comment-item，data-comment-id 是 cid。"""
    return _item_js(".link-comment__comment-item[data-comment-id]", cid)


def sub_item_js(cid: str) -> str:
    """一条楼中楼的元素：.comment-children-item，data-comment-id 是 cid。"""
    return _item_js(".comment-children-item[data-comment-id]", cid)


def load_all_js(root_cid: str) -> str:
    """这一楼的「全部 N 条回复」／「查看更多回复」（.comment-children__load-all）：只在这一楼的元素里找。"""
    return _iife(f"const c = {root_item_js(root_cid)}; if (!c) return null;"
                 " for (const b of c.querySelectorAll('.comment-children__load-all')) { if (vis(b)) return b; }"
                 " return null;")


# 腾讯滑块（本机不登录打开帖子页实测，tree 回 show_captcha 时）：全屏遮罩 div#t_mask、div#tcaptcha_transform_dy
# （fixed，z-index 2000000002）、iframe#tcaptcha_iframe_dy（turing.captcha.gtimg.com）。看得见（有大小、没隐藏、不透明）就是 true
CAPTCHA_JS = _iife(
    "for (const e of document.querySelectorAll('#t_mask, [id^=tcaptcha_], iframe[src*=captcha i]')) {"
    " if (!vis(e)) continue; const s = getComputedStyle(e);"
    " if (s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0') return true; }"
    " return false;")

# 页面上有没有人机验证框（数美滑块之类）：看得见的对话框里有这些字。求值为 true／false。
# 评论区、回复框里面的、包着评论区的大容器都不看：评论正文里有人写「拖动」「安全验证」不能当成验证框。
# 真验证框的样子没见过（夜里没触发），计划任务 7 用真号核对后再收紧。
RISK_DIALOG_JS = _iife(
    "const boxes = [...document.querySelectorAll('[role=dialog],[class*=modal i],[class*=dialog i],"
    "[class*=verify i],[id*=verify i],[class*=captcha i],[class*=shumei i]')].filter(b => vis(b)"
    " && !b.closest('.link-comment, .link-reply') && !b.querySelector('.link-comment, .link-comment__comment-item'));"
    " const text = boxes.map(b => b.innerText || '').join(' ');"
    " return /拖动|滑块|向右滑动|拼图|请完成下列验证|按住左边|点击图中|人机验证|安全验证/.test(text)"
    " || " + CAPTCHA_JS + ";")

def text_of_js(element_js: str) -> str:
    """这个元素的文字（innerText），没有这个元素是 null。"""
    return f"(() => {{ const e = {element_js}; return e ? (e.innerText || '') : null; }})()"


def same_text_count_js(element_js: str) -> str:
    """页面上除了这个元素，还有几条看得见的评论正文（一级、楼中楼）和它一字不差（并掉空白再比）。没有这个元素是 null。
    回复框只显示被回复评论的正文，不显示昵称：有一字不差的别的评论，就分不出点到的是不是这一条。"""
    return _iife(f"const me = {element_js}; if (!me) return null;"
                 " const norm = t => (t || '').replace(/\\u00a0/g, ' ').split(/\\s+/).filter(Boolean).join(' ');"
                 " const key = norm(me.innerText); let n = 0;"
                 " for (const e of document.querySelectorAll('.comment-item__content, .children-item__comment-content')) {"
                 " if (e !== me && vis(e) && norm(e.innerText) === key) n++; }"
                 " return n;")


def root_content_js(cid: str) -> str:
    """一级评论自己的正文（.comment-item__content）：离它最近的 .link-comment__comment-item 就是这一楼，不会找到楼中楼的正文。
    回复就是点它（小黑盒没有「回复」按钮）。"""
    return _iife(f"const c = {root_item_js(cid)}; if (!c) return null;"
                 " for (const e of c.querySelectorAll('.comment-item__content')) {"
                 " if (e.closest('.link-comment__comment-item') === c && vis(e)) return e; }"
                 " return null;")


def sub_content_js(cid: str) -> str:
    """一条楼中楼的正文（.children-item__comment-content）。"""
    return _iife(f"const c = {sub_item_js(cid)}; if (!c) return null;"
                 " const e = c.querySelector('.children-item__comment-content'); return vis(e) ? e : null;")


# 点了评论正文之后，底部的 .link-reply 从 collapse 变成 expand，里面多出回复对象那块（.link-comment__target--comment，
# 显示被回复的那条评论的正文）、编辑器（.ProseMirror.hb-editor）、「发送」「取消」。只有这时的编辑器、「发送」才认。
_REPLY_BOX = "const box = [...document.querySelectorAll('.link-reply.expand')].find(vis);"
_TARGET = "const t = box ? box.querySelector('.link-comment__target--comment') : null;"
EDITOR_JS = _iife(_REPLY_BOX + " if (!box) return null;"
                  " const e = box.querySelector('.ProseMirror.hb-editor'); return vis(e) ? e : null;")
SEND_BTN_JS = _iife(_REPLY_BOX + " if (!box) return null;"
                    " for (const b of box.querySelectorAll('button.hb-color__btn--confirm')) {"
                    " if (vis(b) && (b.innerText || '').trim() === '发送') return b; }"
                    " return null;")
# 评论权限关卡（依据帖子页公开源码 index-Dl9lYtpi.js）：页面按用户信息算出「校验中／获取失败／暂无评论权限」时，
# 底部回复框根元素 div.link-reply.link-comment__reply 多一个类 link-reply--disabled，占位 div.link-reply__placeholder
# 写着对应的字（编辑器里有草稿时占位不显示，同样的字在 span.link-reply__comment-tooltip 的 data-tooltip 上），
# 点评论正文也不展开回复框；「发送」按钮自己从不带 disabled。这里只读，不点「点击重试」。
# 求值为 "none"（页面上没有回复框）／"allowed"（没有 disabled 类）／"checking"／"error"／"denied"／"grey"（disabled 但看不懂字）。
# 回复框优先认 .link-reply.link-comment__reply，没有再取第一个 .link-reply；状态在类名上，不要求可见。
REPLY_GATE_JS = _iife(
    "const g = document.querySelector('.link-reply.link-comment__reply') || document.querySelector('.link-reply');"
    " if (!g) return 'none'; if (!g.classList.contains('link-reply--disabled')) return 'allowed';"
    " const ph = g.querySelector('.link-reply__placeholder'); let s = ph ? String(ph.innerText || '').trim() : '';"
    " if (!s) { const tip = g.querySelector('.link-reply__comment-tooltip[data-tooltip]')"
    " || document.querySelector('.link-reply__comment-tooltip[data-tooltip]');"
    " s = tip ? String(tip.getAttribute('data-tooltip') || '') : ''; }"
    " if (s.includes('评论权限校验中')) return 'checking'; if (s.includes('评论权限获取失败')) return 'error';"
    " if (s.includes('暂无评论权限')) return 'denied'; return 'grey';")
# 回复框出来了：回复对象那块和编辑器都在、关卡没关、编辑器的 contenteditable 属性是 "true"（求值为 true／false）
REPLY_READY_JS = _iife(_REPLY_BOX + " " + _TARGET + f" const e = {EDITOR_JS};"
                       " return !!t && vis(t) && !box.classList.contains('link-reply--disabled') && !!e"
                       " && e.getAttribute('contenteditable') === 'true';")
# 按「发送」前核对用（求值为字符串，不在回复状态时为 null）
TARGET_TEXT_JS = _iife(_REPLY_BOX + " " + _TARGET + " return t && vis(t) ? (t.innerText || '') : null;")
EDITOR_TEXT_JS = _iife(f"const e = {EDITOR_JS}; return e ? (e.innerText || '') : null;")
# 「发送」能点：展开的回复框在、关卡没关，「发送」在，编辑器在而且 contenteditable 属性是 "true"。
# 真页面的「发送」按钮自己从不带 disabled，关卡关着时看的是回复框的 link-reply--disabled 类和编辑器的 contenteditable。
SEND_READY_JS = _iife(_REPLY_BOX + f" if (!box || box.classList.contains('link-reply--disabled')) return false;"
                      f" const b = {SEND_BTN_JS}; const e = {EDITOR_JS};"
                      " return !!b && !!e && e.getAttribute('contenteditable') === 'true';")

# 点「发送」前看一眼：和 pool._click 一样先 scrollIntoView({block:'center'})、取中心点，看最上面的元素是不是「发送」。
# 求值为 "none"（没有按钮）／"captcha"（滑块遮罩，先看）／"moving"（按钮所在的 .link-reply__menu-box 还在进场／退场动画里：
# 带 link-reply-menu-enter／leave 类，或有没跑完的动画）／"offscreen"（中心点不在屏幕里）／
# "covered:<标签.类名>"（被别的元素挡住；只记标签和前两个类名，不记文字）／"send:<x>,<y>"（是它，带中心点坐标，
# 用来看位置稳没稳）。只读，不点
SEND_POINT_JS = _iife(
    f"const b = {SEND_BTN_JS}; if (!b) return 'none';"
    f" if ({CAPTCHA_JS}) return 'captcha';"
    " const mb = b.closest('.link-reply__menu-box');"
    " if (mb && (/link-reply-menu-(enter|leave)/.test(String(mb.className))"
    " || (mb.getAnimations ? mb.getAnimations() : []).some(a => a.playState === 'running' || a.playState === 'pending')))"
    " return 'moving';"
    " b.scrollIntoView({block: 'center'}); const r = b.getBoundingClientRect();"
    " const x = r.left + r.width / 2, y = r.top + r.height / 2;"
    " if (!(x >= 0 && y >= 0 && x < innerWidth && y < innerHeight)) return 'offscreen';"
    " const t = document.elementFromPoint(x, y);"
    " if (t && (t === b || b.contains(t))) return 'send:' + Math.round(x) + ',' + Math.round(y);"
    " if (!t) return 'covered:无';"
    " const cls = (t.className && t.className.toString ? t.className.toString() : '').trim().split(/\\s+/)"
    ".filter(Boolean).slice(0, 2);"
    " return ('covered:' + t.tagName + (t.id ? '#' + t.id : '') + (cls.length ? '.' + cls.join('.') : '')).slice(0, 80);")
# 点「发送」后没等到 create 响应时，看页面停在什么样子（只当证据）：滑块在不在、回复框还开着没有、编辑器里还剩几个字、
# 占位字露出来没有（露出来＝页面自己的评论状态是空的）、页面提示（toast／message 类、看得见的第一条，最多 30 字）
AFTER_SEND_JS = _iife(
    _REPLY_BOX + f" const e = box ? box.querySelector('.ProseMirror.hb-editor') : null;"
    " const ph = box ? box.querySelector('.link-reply__placeholder') : null;"
    " let toast = ''; for (const t of document.querySelectorAll('[class*=toast i],[class*=message i]')) {"
    " if (vis(t) && !t.closest('.link-comment, .link-reply')) { toast = String(t.innerText || '').trim().slice(0, 30);"
    " if (toast) break; } }"
    f" return {{captcha: {CAPTCHA_JS}, expanded: !!box, editor: e ? (e.innerText || '').trim().length : 0,"
    " placeholder: vis(ph), toast};")

# 评论区画出来了没有（至少一楼）：读完 tree 以后，展开楼中楼之前等它一下。
COMMENTS_SHOWN_JS = _iife("for (const e of document.querySelectorAll('.link-comment__comment-item[data-comment-id]'))"
                          " { if (vis(e)) return true; } return false;")


# ---------------------------------------------------------------- 原始数据的小工具

def _path_of(url: str) -> str:
    return urlsplit(str(url)).path


def _floor_root(floor: Any) -> dict[str, Any] | None:
    rows = floor.get("comment") if isinstance(floor, dict) else None
    return rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else None


def _sub_rows(body: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    """sub/comments 的一页 → (楼中楼原始数据, 还有没有更多)。"""
    result = _dict(body.get("result"))
    rows = [r for r in result.get("comments") or [] if isinstance(r, dict)]
    more = result.get("has_more")
    return rows, (more is True or (not isinstance(more, bool) and to_count(more) > 0))


def _merge_rows(rows: list[dict[str, Any]], more: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """楼中楼原始数据并在一起：按 commentid 去重，先后不变；没有 commentid 的丢掉。"""
    out, seen = [], set()
    for r in [*rows, *more]:
        cid = _uid(r.get("commentid")) if isinstance(r, dict) else ""
        if cid and cid not in seen:
            seen.add(cid)
            out.append(r)
    return out


def _flag(value: Any) -> int | None:
    """0／1 开关、页数：整数或纯数字串才认，别的（None、乱写）是 None（不知道）。"""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _page_param(url: str) -> int | None:
    """tree 请求网址里的 page 参数（页面自己带的），读不懂是 None。"""
    values = parse_qs(urlsplit(url).query).get("page") or []
    return _flag(values[-1]) if values else None


def tree_done(result: dict[str, Any], pages_read: int, total: int | None = None) -> bool:
    """读到第 pages_read 页时，评论读完没有。知道总页数（这一页的 total_page，这一页没给就用前面的页给过的 total）
    就只认「读到了总页数」；都不知道，才认这一页说的「没有更多楼了」（has_more_floors 是 0）。
    两个都读不懂不算读完（宁可读不下去整篇报错，也不把半截当全部）。
    11-18 真号核对（226 楼、12 页的帖子）：第 12 页还说 has_more_floors 1，第 13 页才是 0 楼、has_more_floors 0，
    所以 has_more_floors 不能当准；评论只有一页的帖子是 has_more_floors 0、total_page 1。"""
    here = _flag(result.get("total_page"))
    known = here if here is not None and here > 0 else total
    if known is not None and known > 0:
        return pages_read >= known
    return _flag(result.get("has_more_floors")) == 0


def _has_more(raw: dict[str, Any]) -> bool:
    """一楼的根评论上 has_more（tree 里是 0／1）：为真时就算 child_num 对得上也当没读全（宁可转人工）。"""
    more = raw.get("has_more")
    return more is True or (not isinstance(more, bool) and to_count(more) > 0)


# ---------------------------------------------------------------- 客户端

NO_PERMISSION_SEEN = "权限接口没等到响应"
_PLAIN_VALUE = re.compile(r"[A-Za-z0-9_.\-]{1,20}")


def _evidence_value(value: Any) -> str:
    """写进证据里的值：只写短的英文数字串、数字、布尔、null；别的（中文、太长、list、dict、小数……）一律「（看不懂）」，
    免得把接口里的昵称、提示语之类带进失败原因。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if value is None:
        return "null"
    if isinstance(value, str) and _PLAIN_VALUE.fullmatch(value):
        return value
    return "（看不懂）"


def permission_evidence(hits: list[dict[str, Any]]) -> str:
    """帖子页自己查评论权限（PERMISSION）的最后一个响应 → 一句证据：HTTP 状态、status、错误码、post_comment_permission。
    绝不写 msg、uid、昵称或别的字段。没有这个响应写「没等到响应」。"""
    mine = [h for h in hits if isinstance(h, dict) and _path_of(h.get("url") or "") == PERMISSION]
    if not mine:
        return NO_PERMISSION_SEEN
    last = mine[-1]
    code = last.get("status")
    out = f"权限接口 HTTP {code if isinstance(code, int) and not isinstance(code, bool) else '?'}"
    raw = str(last.get("text") or "")
    if not raw.strip():
        return out + "，没有内容"                 # 浏览器池等到点时没收完的响应 text 是空串
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return out + "，返回的不是 JSON"
    if "status" in body:
        out += f"，status={_evidence_value(body['status'])}"
    inner = body.get("result")
    err = next((v for v in (body.get("code"), body.get("error_code"),
                            inner.get("error_code") if isinstance(inner, dict) else None) if v is not None), None)
    if err is not None:
        out += f"，错误码={_evidence_value(err)}"
    x = inner if isinstance(inner, dict) else body
    if "post_comment_permission" in x:
        return out + f"，post_comment_permission={_evidence_value(x['post_comment_permission'])}"
    return out + "，没有 post_comment_permission"


class _GateStuck(ChannelsError):
    """评论权限关卡停在「校验中」或「出错」：reply 里重开一次帖子页再看。只在本文件里用，不会漏出 reply。"""


class HeyboxClient:
    platform = "heybox"             # service／引擎按它查平台能力表

    def __init__(self, pool: Any = None, *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 rand: Callable[[float, float], float] = random.uniform) -> None:
        """pool：BrowserPool。sleep、clock、rand 可注入（测试里不真的等）。"""
        self.pool = pool
        self._sleep = sleep
        self._clock = clock
        self._rand = rand
        self.comment_pages = DEFAULT_COMMENT_PAGES
        self.reply_sub_comments = False
        self._cookies: list[dict[str, Any]] = []
        self._profile = ""
        self._uid = ""
        self._nickname = ""
        # 帖子 id → {根评论 id → (映射好的楼中楼, 是否读全)}；先后＝记下的先后（超过 MAX_THREADS 楼时从最早的丢起）
        self._threads: dict[str, dict[str, tuple[list[dict[str, Any]], bool]]] = {}
        self._last_ok: float | None = None                                # 最近一次成功读页面的时刻（clock）
        self._opened_at: float | None = None                              # 最近一次打开页面的时刻（clock）
        self._expanded_this_sync = 0                                      # 这次同步已经点开的楼（list_posts 开头清零）
        # 帖子 id → 浏览数：列表接口不带，读评论时从 tree 的 link.click 记下，下一次 list_posts 交给 service（只记看得懂的）
        self._reads: dict[str, int] = {}
        self._permission_seen = NO_PERMISSION_SEEN                        # 最近一次带 watch 打开时算好的权限接口证据（只存这一句，不存原始响应）
        self._gate_last: object = None                                    # 这一次发送里最后一次求值 REPLY_GATE_JS 的结果
        self._reopened = False                                            # 这一次发送里是否重开过帖子页
        self._first_try = ""                                              # 重开过：第一次打开的证据（权限接口＋关卡停在哪）

    # ---- 设置 ----

    def configure(self, cfg: dict[str, Any]) -> None:
        """读 sync.comment_pages（每楼楼中楼最多点几次展开，默认 3）和 sync.reply_sub_comments（默认关）。缺键取默认值。"""
        sync = _dict(cfg.get("sync")) if isinstance(cfg, dict) else {}
        try:
            self.comment_pages = max(1, int(sync.get("comment_pages", DEFAULT_COMMENT_PAGES)))
        except (TypeError, ValueError):
            self.comment_pages = DEFAULT_COMMENT_PAGES
        self.reply_sub_comments = sync.get("reply_sub_comments", False) is True

    # ---- 身份与会话 ----

    @property
    def nickname(self) -> str:
        return self._nickname               # 不联网：引擎每秒都会读

    @property
    def finder_username(self) -> str:
        """小黑盒 userid（供 is_self 用）。会话里没有时先打开首页读一次身份；读不到就抛错
        （宁可这次同步失败，也不在不知道自己是谁的情况下把自己的评论当成别人的去回复）。"""
        if not self._uid:
            with self._browser() as tab:
                self._read_identity(tab)
            if not self._uid:
                raise ChannelsError("读不到小黑盒账号 id，分不出哪些评论是号主自己写的")
        return self._uid

    def import_session(self, state: dict[str, Any]) -> None:
        """只设定状态，不联网；要确认有效请接着 check_login()。"""
        cookies = state.get("cookies")
        self._cookies = [dict(c) for c in cookies if isinstance(c, dict)] if isinstance(cookies, list) else []
        self._profile = str(state.get("profile") or "")
        self._uid = str(state.get("uid") or state.get("finder_username") or "")
        self._nickname = str(state.get("nickname") or "")

    def export_session(self) -> dict[str, Any]:
        """目前的登录状态（可存进数据库）。内含 cookie，呼叫端要加密后才能保存。"""
        return {"cookies": [dict(c) for c in self._cookies], "profile": self._profile,
                "uid": self._uid, "nickname": self._nickname}

    def _take_browser_cookies(self, page: Any) -> None:
        """用完页面，把浏览器手上 xiaoheihe.cn 的 cookie 拿回来（同 XiaohongshuClient）。拿不到就算了，绝不抛错。"""
        try:
            got = page.cookies()
        except Exception:  # noqa: BLE001 —— 只是顺手同步
            return
        fresh: dict[tuple[str, str, str], dict[str, Any]] = {}
        for c in got if isinstance(got, list) else []:
            if not isinstance(c, dict) or not c.get("name"):
                continue
            domain = str(c.get("domain") or "")
            if domain.lstrip(".") != "xiaoheihe.cn" and not domain.endswith(".xiaoheihe.cn"):
                continue
            fresh[(str(c["name"]), domain, str(c.get("path") or "/"))] = {k: c[k] for k in BROWSER_COOKIE_FIELDS if k in c}
        if not fresh:
            return
        merged = []
        for old in self._cookies:
            key = (str(old.get("name")), str(old.get("domain") or ""), str(old.get("path") or "/"))
            merged.append(fresh.pop(key, old))
        self._cookies = merged + list(fresh.values())

    # ---- 页面 ----

    def _browser_key(self) -> str:
        """浏览器池 key：只按资料夹定，读到 uid 前后不变（同 XiaohongshuClient._browser_key）。"""
        return f"heybox:{self._profile or profile_name('heybox', self._uid)}"

    def release_browser(self) -> None:
        """关掉浏览器池里这个号的浏览器（重新扫码后由 AccountManager 调用）。没开着就没事。"""
        if self.pool is not None:
            self.pool.close(self._browser_key())

    @contextmanager
    def _browser(self, *, sending: bool = False) -> Iterator[_Tab]:
        """这个号的浏览器页面，错误的分法同 XiaohongshuClient._browser：
        读路径的浏览器忙 → BrowserBusyError，其他浏览器错误 → ChannelsError，code 都是 None；
        发送路径还没去点「发送」时同样，但 code 是 NOT_SENT；已经去点「发送」之后的浏览器错误一律 NeedsManualCheck。"""
        not_sent = NOT_SENT if sending else None
        if self.pool is None:
            raise ChannelsError("没有可用的浏览器", code=not_sent)
        profile = self._profile or profile_name("heybox", self._uid)
        tab: _Tab | None = None
        try:
            with self.pool.page(self._browser_key(), self.pool.profile_root / profile,
                                cookies=[dict(c) for c in self._cookies] or None) as page:
                tab = _Tab(page)
                try:
                    yield tab
                finally:
                    self._take_browser_cookies(page)
        except BrowserError as e:
            if tab is not None and tab.pressed_send:
                raise NeedsManualCheck(NO_RESPONSE_TEXT) from e
            if isinstance(e, BrowserBusy):
                raise BrowserBusyError(BUSY_TEXT, code=not_sent) from e
            if sending:
                raise ChannelsError(f"浏览器出错（{type(e).__name__}），回复没有发出", code=NOT_SENT) from e
            raise ChannelsError(f"浏览器读取失败：{type(e).__name__}") from e

    def _check_risk(self, tab: _Tab) -> None:
        """页面上有人机验证框 → RiskControl（code -1：不是 None，引擎按风控处理）。"""
        if tab.page.evaluate(RISK_DIALOG_JS) is True:
            raise RiskControl(CAPTCHA_TEXT if tab.page.evaluate(CAPTCHA_JS) is True else RISK_TEXT, code=-1)

    @staticmethod
    def _check_restore(responses: list[dict[str, Any]]) -> None:
        """页面自己发的 restore_login 回 status login／relogin → AuthExpired（同步途中登录失效，不能当成「没有评论」）。
        没有这个响应、看不懂的不下结论。"""
        for r in responses:
            if not isinstance(r, dict) or _path_of(r.get("url") or "") != RESTORE:
                continue
            try:
                body = json.loads(str(r.get("text") or ""))
            except ValueError:
                continue
            if isinstance(body, dict) and body.get("status") in LOGIN_STATUSES:
                raise AuthExpired(LOGIN_LOST)

    @staticmethod
    def _judge(responses: list[dict[str, Any]], path: str) -> list[dict[str, Any]]:
        """路径是 path 的响应，按收到的顺序解析成 dict：不是 JSON → ChannelsError；status login／relogin → AuthExpired；
        别的不是 ok → ChannelsError（code 为 None，带平台原文前 100 字）。"""
        bodies = []
        for r in responses:
            if not isinstance(r, dict) or _path_of(r.get("url") or "") != path:
                continue
            try:
                body = json.loads(str(r.get("text") or ""))
            except ValueError:
                body = None
            if not isinstance(body, dict):
                raise ChannelsError(f"小黑盒返回的不是 JSON（HTTP {r.get('status')}）")
            status = body.get("status")
            if status in LOGIN_STATUSES:
                raise AuthExpired(LOGIN_LOST)
            if status in CAPTCHA_STATUSES:
                raise RiskControl(CAPTCHA_TEXT, code=-1)        # 要滑块：停下报告，不报成「没读到」「帖子已删」
            if status != "ok":
                raise ChannelsError(f"小黑盒返回错误 {status}：{_text(body.get('msg')).strip()[:100]}")
            bodies.append(body)
        return bodies

    def _space_out(self) -> None:
        """打开新页面前：距这个客户端上次打开页面不足随机的 3–8 秒，就停够差额（跨 with 块也算）。第一次打开不停。"""
        if self._opened_at is None:
            return
        gap = self._rand(*PAGE_GAP)
        waited = max(0.0, self._clock() - self._opened_at)
        if waited < gap:
            self._sleep(gap - waited)

    def _open(self, tab: _Tab, url: str, path: str, *, watch: str = "") -> list[dict[str, Any]]:
        """打开网址，读页面自己发出的 path 的响应（所有打开页面都经过这里）。顺带看 restore_login 说没说登录失效、
        页面上有没有验证框。打开前按 _space_out 停够间隔，打开后（出错也算）记下时刻。返回解析好的响应（可能是空的）。
        watch 不为空时（只有回复前找楼那一次）多记路径是 watch 的响应：打开后立刻算好证据句存进 self._permission_seen
        （每次带 watch 的打开先重置；不留原始响应），只当失败证据，不参与判断。"""
        self._space_out()
        paths = [path] if path == RESTORE else [RESTORE, path]
        if watch:
            paths.append(watch)
            self._permission_seen = NO_PERMISSION_SEEN
        try:
            responses = tab.page.capture(url, paths)
        finally:
            self._opened_at = self._clock()
        if watch:
            self._permission_seen = permission_evidence([r for r in responses if isinstance(r, dict)])
        self._check_restore(responses)
        self._check_risk(tab)
        bodies = self._judge(responses, path)
        if not bodies and path != RESTORE:
            self._raise_if_captcha(tab)
        return bodies

    def _raise_if_captcha(self, tab: _Tab) -> None:
        """该有的响应没等到：每 POLL_STEP 秒看一次有没有滑块遮罩，最多 CAPTCHA_WAIT 秒（按次数算）。有 → RiskControl
        （滑块常比响应晚画出来）；没有就回去，由调用方照旧报「没读到」。"""
        tries = int(CAPTCHA_WAIT / POLL_STEP)
        for i in range(tries + 1):
            if tab.page.evaluate(CAPTCHA_JS) is True:
                raise RiskControl(CAPTCHA_TEXT, code=-1)
            if i < tries:
                self._sleep(POLL_STEP)

    def _wait_for(self, tab: _Tab, expr: str) -> bool:
        """每 POLL_STEP 秒求值一次 expr，等它是 true，最多 READY_WAIT 秒（按次数算，不看时钟）。"""
        tries = int(READY_WAIT / POLL_STEP)
        for i in range(tries + 1):
            if tab.page.evaluate(expr) is True:
                return True
            if i < tries:
                self._sleep(POLL_STEP)
        return False

    # ---- 身份核对 ----

    def _read_identity(self, tab: _Tab) -> None:
        """打开首页，读页面自己发的 restore_login。没登录在 _open 里就是 AuthExpired；
        说登着却读不到 uid（字段名可能改了）是 ChannelsError（code 为 None，不当登录失效）；uid 和存的不一样 → AuthExpired。"""
        bodies = self._open(tab, HOME, RESTORE)
        if not bodies:
            raise ChannelsError("没读到小黑盒的登录信息")
        ident = identity_of(bodies[0])
        if ident is None:
            raise ChannelsError("小黑盒说已登录，但读不到账号 id（网页可能改版了）")
        if self._uid and ident["uid"] != self._uid:
            raise AuthExpired(OTHER_ACCOUNT)
        self._uid = ident["uid"]
        self._nickname = ident["nickname"] or self._nickname
        self._last_ok = self._clock()

    def check_login(self) -> None:
        """确认登录仍有效。失效抛 AuthExpired，其他错误抛 ChannelsError。平台要验证说明号还登着，不当作失效。"""
        try:
            with self._browser() as tab:
                self._read_identity(tab)
        except RiskControl:
            pass

    def ping(self) -> None:
        """保活。十分钟内刚成功读过页面就不再打开（同步本身就是保活）。要验证（RiskControl）照常往外抛。"""
        if self._last_ok is not None and self._clock() - self._last_ok < PING_FRESH_SECONDS:
            return
        with self._browser() as tab:
            self._read_identity(tab)

    # ---- 读帖子 ----

    def list_posts(self, page_size: int = 20) -> list[dict[str, Any]]:
        """自己主页 events 的第一页里，自己发的、没关评论的帖子。
        service 每次同步都先调它一次：楼中楼展开的计数在这里清零（MAX_EXPAND_FLOORS 是一次同步所有帖子加起来）。"""
        self._expanded_this_sync = 0
        uid = self.finder_username
        with self._browser() as tab:
            bodies = self._open(tab, PROFILE_URL + uid, EVENTS)
            if not bodies:
                raise ChannelsError("没读到小黑盒的帖子列表")
            result = _dict(bodies[0].get("result"))
            moments = result.get("moments")
            if not isinstance(moments, list):
                # 一篇都没发过的号可能不给这个键：只有平台说帖子数是 0 才当没有，其余当看不懂（网页可能改版），不当「没有帖子」
                user = _dict(result.get("user"))
                if "post_article_count" not in user or to_count(user.get("post_article_count")) != 0:
                    raise ChannelsError("小黑盒返回的帖子列表看不懂（网页可能改版了）")
                moments = []
            posts = [p for p in (map_moment(m, uid) for m in moments) if p is not None]
            for p in posts:
                # 浏览数只在读评论那一轮从 tree 拿到（评论数没变的帖子不重读）：没记过就不给这个键，service 沿用库里的
                if p["exportId"] in self._reads:
                    p["readCount"] = self._reads[p["exportId"]]
            self._last_ok = self._clock()
        return posts[:page_size]

    # ---- 读评论 ----

    def _read_tree(self, tab: _Tab, export_id: str, *, watch: str = "") -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """打开帖子页，读页面自己取的第一页 tree。返回 (这一页所有楼的原始数据（{"comment": [根, 楼中楼…]}), tree 的 result)。
        帖子自己说评论数是 0 而没给 comments 时，result 换成「没有更多了」。"""
        bodies = self._open(tab, link_url(export_id), TREE, watch=watch)
        if not bodies:
            raise ChannelsError("没读到这篇帖子的评论（帖子可能已删除）")
        result = _dict(bodies[0].get("result"))
        reads = read_count_of(result.get("link"))
        if reads is not None:
            self._reads[export_id] = reads          # 看不懂、没给的不记，也不盖掉以前记下的
        rows = result.get("comments")
        if not isinstance(rows, list):
            # 没有评论的帖子可能不给这个键：只有帖子自己说评论数是 0 才当没有，其余当看不懂，不当「这篇没评论」
            link = _dict(result.get("link"))
            if "comment_num" not in link or to_count(link.get("comment_num")) != 0:
                raise ChannelsError(UNREADABLE_TREE_TEXT)
            return [], {"has_more_floors": 0}
        return [f for f in rows if _floor_root(f) is not None], result

    def _read_all_floors(self, tab: _Tab, export_id: str, want_root: str = "",
                         *, watch: str = "") -> tuple[list[dict[str, Any]], bool, int, int | None]:
        """打开帖子页读第一页，然后在页面里一页页滚到底，读页面自己取的后面几页 tree，直到读完（tree_done）。
        want_root 不为空时，读到一级评论是它的那一楼就停（不用读完）。
        滚到底连着 SCROLL_MISSES 次没取到下一页、读满 MAX_TREE_PAGES 页：停下，算没读完。
        页码跳过了一页（网址里的 page 比读到的大 2 以上）也算没读完。
        滚的时候登录失效（tree 说 login）、出验证框照抛；后面的页看不懂是 ChannelsError（code 为 None）。
        返回 (所有楼，按一级评论 id 去重、保持先后, 读完没有, 读到第几页, 总页数（不知道是 None）)。"""
        floors, result = self._read_tree(tab, export_id, watch=watch)
        out: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add(rows: list[dict[str, Any]]) -> None:
            for f in rows:
                rid = _uid((_floor_root(f) or {}).get("commentid"))
                if rid and rid not in seen:
                    seen.add(rid)
                    out.append(f)

        add(floors)
        pages = 1
        total = _flag(result.get("total_page"))
        if total is not None and total <= 0:
            total = None
        done = tree_done(result, pages)
        misses = 0
        skipped = False                         # 页码跳过了一页（那一页的响应没等到）：那一页的楼没读到，不能算读完
        while not done and not (want_root and want_root in seen) and pages < MAX_TREE_PAGES:
            self._sleep(self._rand(*SCROLL_GAP))
            # 只记 tree：滚动时页面不发 restore_login，记它的话每次都要白等满 SCROLL_WAIT（tree 到了就提前返回）。
            # 滚动中途登录失效时 tree 自己回 status login，_judge 照样认成 AuthExpired
            hits = tab.page.eval_capture(SCROLL_JS, [TREE], SCROLL_WAIT)
            self._check_risk(tab)
            got_page = False
            for h in hits:
                if not isinstance(h, dict) or _path_of(h.get("url") or "") != TREE:
                    continue
                for body in self._judge([h], TREE):
                    page = _dict(body.get("result"))
                    rows = page.get("comments")
                    if not isinstance(rows, list):
                        raise ChannelsError(UNREADABLE_TREE_TEXT)
                    number = _page_param(str(h.get("url") or ""))
                    if number is not None and number <= pages:
                        continue                # 页面重新取了读过的页：不算新的一页（免得提前当成读完）
                    if number is not None and number > pages + 1:
                        skipped = True
                    add([f for f in rows if _floor_root(f) is not None])
                    pages = number if number is not None else pages + 1
                    here = _flag(page.get("total_page"))
                    if here is not None and here > 0:
                        total = here
                    done = tree_done(page, pages, total)    # 后面的页不给 total_page 时照第一页的算（has_more_floors 不准）
                    got_page = True
            misses = 0 if got_page else misses + 1
            if misses >= SCROLL_MISSES:
                break
        return out, done and not skipped, pages, total

    def _expand(self, tab: _Tab, root_id: str, want: str = "", limit: int | None = None) -> tuple[list[dict[str, Any]], bool]:
        """点这一楼的「全部 N 条回复」，读页面自己取的 sub/comments，直到没有更多、或点满 limit（默认 comment_pages）次；
        want 不为空时，取到 commentid 是 want 的就停。返回 (取到的楼中楼原始数据, 是否还有没读到的)。
        没有按钮、点了没取到、sub/comments 回一般错误或不是 JSON：到此为止，算没读全（先看一眼有没有验证框）。
        登录失效（AuthExpired）、要验证（RiskControl）照抛。"""
        button = load_all_js(root_id)
        got: list[dict[str, Any]] = []
        for _ in range(limit or self.comment_pages):
            if not self._wait_for(tab, present_js(button)):
                self._check_risk(tab)
                return got, True                # 没有「全部 N 条回复」（或这一楼没画出来）：不去点，算没读全
            self._sleep(self._rand(*EXPAND_GAP))   # 像人一样隔一会儿再点，不连着点
            hits = tab.page.click_capture(button, [SUB], SUB_WAIT)
            try:
                bodies = self._judge(hits, SUB) if hits is not None else []
            except (AuthExpired, RiskControl):
                raise                           # 是 ChannelsError 的子类：绝不能被下面当成「这一楼没读全」吞掉
            except ChannelsError:
                bodies = []                     # 一般错误：只是这一楼没读全
            if not bodies:
                self._check_risk(tab)
                return got, True
            more = False
            for body in bodies:
                rows, more = _sub_rows(body)
                got.extend(rows)
            if not more or (want and any(_uid(r.get("commentid")) == want for r in got)):
                return got, more
        return got, True

    def list_comments(self, export_id: str) -> list[dict[str, Any]]:
        """一篇帖子所有页的一级评论（在页面里一页页滚到底读完），levelTwoComment 是这一楼读到的楼中楼。
        没读完（滚不出下一页、读满 MAX_TREE_PAGES 页）整篇抛 ChannelsError（code 为 None），不交半截：
        service 拿到列表就记下这篇的评论数，交半截会让后面几页的新评论一直漏；报错时 service 会让下次同步重读。
        楼中楼开关打开时：没读全的楼先点「全部 N 条回复」读（每楼最多 comment_pages 次），一级评论后面再加上
        楼中楼里别人写的每一条（thread_rows）。读全只看 child_num（floor_complete），读全的一级评论带 repliesRead。
        这一篇出了问题（帖子删了、没读到 tree）只抛 ChannelsError（code 为 None）；登录失效、要验证照常抛。"""
        uid = self.finder_username
        self._threads.pop(export_id, None)              # 这一篇上次记下的楼中楼先作废：换成这次读到的
        expanded: dict[str, tuple[list[dict[str, Any]], bool]] = {}
        with self._browser() as tab:
            floors, done, pages, total = self._read_all_floors(tab, export_id)
            if not done:
                raise ChannelsError(PARTIAL_TEXT.format(k=pages, n=total if total else "?"))
            if self.reply_sub_comments and floors:
                self._wait_for(tab, COMMENTS_SHOWN_JS)          # tree 到了，页面画出来还要一会儿
                for f in floors:
                    root_raw = _floor_root(f) or {}
                    rid = _uid(root_raw.get("commentid"))
                    previews = _merge_rows([r for r in f["comment"][1:] if isinstance(r, dict)], [])
                    if not rid or rid in expanded or floor_complete(
                            root_raw.get("child_num"), len(previews), _has_more(root_raw)):
                        continue
                    if self._expanded_this_sync >= MAX_EXPAND_FLOORS:
                        expanded[rid] = ([], True)  # 这次展开的楼够多了：后面的不点，算没读全（转人工）
                        continue
                    if tab.page.evaluate(present_js(root_item_js(rid))) is not True:
                        # 这一楼页面上没画出来（没登录时只画前 3 楼）：点不了，不等，算没读全
                        expanded[rid] = ([], True)
                        continue
                    self._expanded_this_sync += 1
                    expanded[rid] = self._expand(tab, rid)
            self._last_ok = self._clock()
        comments: list[dict[str, Any]] = []
        sub_rows: list[dict[str, Any]] = []
        threads: dict[str, tuple[list[dict[str, Any]], bool]] = {}
        seen: set[str] = set()
        for f in floors:
            got = map_floor(f, uid)
            if got is None:
                continue
            root, subs_raw = got
            cid = root["commentId"]
            if cid in seen:
                continue
            seen.add(cid)
            root_raw = _floor_root(f) or {}
            subs_raw = _merge_rows(subs_raw, [])
            more = _has_more(root_raw)
            if cid in expanded:
                extra, more = expanded[cid]
                subs_raw = _merge_rows(subs_raw, extra)
            subs = [map_comment(s, uid) for s in subs_raw]
            root["levelTwoComment"] = subs
            complete = floor_complete(root_raw.get("child_num"), len(subs), more)
            threads[cid] = (subs, complete)
            if complete:
                root["repliesRead"] = True      # 读全了：号主回过的认成已回复，都是别人回的照常拟稿
            comments.append(root)
            if self.reply_sub_comments:
                sub_rows.extend(thread_rows(root, subs, complete, uid))
        for row in sub_rows:
            if row["commentId"] not in seen:
                seen.add(row["commentId"])
                comments.append(row)
        self._keep_threads(export_id, threads)
        return comments

    def _keep_threads(self, export_id: str, threads: dict[str, tuple[list[dict[str, Any]], bool]]) -> None:
        """记下这一篇这次读到的楼中楼（list_replies 用），超过 MAX_THREADS 楼时从最早记下的别的帖子丢起。"""
        self._threads.pop(export_id, None)
        self._threads[export_id] = threads
        total = sum(len(t) for t in self._threads.values())
        for old in [k for k in self._threads if k != export_id]:
            if total <= MAX_THREADS:
                break
            total -= len(self._threads.pop(old))

    def list_replies(self, cid: str, reply_count: int) -> list[dict[str, Any]]:
        """一条评论下面的楼中楼，用 list_comments 读到的，不打开新页面。没读全抛 IncompleteReplies（带着读到的那部分）。"""
        thread = next((t[cid] for t in self._threads.values() if cid in t), None)
        if thread is None:
            raise IncompleteReplies("这条评论的楼中楼还没读过", replies=[])
        subs, complete = thread
        if not complete:
            raise IncompleteReplies(f"只读到 {len(subs)} 条回复，楼中楼没读全", replies=subs)
        if len(subs) < reply_count:
            raise IncompleteReplies(f"只读到 {len(subs)} 条回复，回复数是 {reply_count}，没读全", replies=subs)
        return [dict(s) for s in subs]

    # ---- 写：回复一级评论和楼中楼 ----

    def reply(self, export_id: str, comment: dict[str, Any], content: str, *, person_checked: bool = False) -> None:
        """在帖子页上回复一条评论。不抛错＝确认发出了（重新打开帖子页，在这一楼的楼中楼里看到了新回复）。
        comment 的 rootCommentId 不为空就是楼中楼那一行：在它的根评论那一楼里找它、点它的正文、回读（不看楼中楼开关）。

        还没点「发送」就出错：明确没发出——一般错误、浏览器忙带 code=NOT_SENT；登录失效（AuthExpired）、
        要验证（RiskControl）照原样抛；号主回过（AlreadyReplied）、楼中楼读不全（RepliesUnreadable）也是 NOT_SENT。
        点了「发送」之后：平台明确拒收（comment/create 回 login → AuthExpired；status 是 failed 时：要验证、被禁言
        → RiskControl，别的 → code=REJECTED）算没发出；其余一切不确定（没等到回应、看不懂、没见过的 status、5xx、
        不是 JSON 又弹了验证框、新 id 就是被回复那条、回读没看到、回读看到的不是号主写的、回读出错）都是
        NeedsManualCheck，不自动重发。
        评论权限关卡停在「校验中」或「出错」时，同一次发送里重开一次帖子页再看，还不放行才没发出。
        person_checked：只在人工发送、使用者到小黑盒里看过并确认号主没回过时为真——楼中楼读不全也照发；读到号主回过的照样不发。"""
        text = reply_text(content)                              # 第 1 步：不打开页面
        cid = _uid(comment.get("commentId"))
        if not cid:
            raise ChannelsError(NO_ID_TEXT, code=NOT_SENT)
        root = _uid(comment.get("rootCommentId"))
        export_id = str(export_id)
        self._permission_seen, self._gate_last, self._reopened, self._first_try = NO_PERMISSION_SEEN, None, False, ""
        with self._browser(sending=True) as tab:
            try:
                self._prepare_reply(tab, export_id, cid, root, person_checked)     # 第 2–3 步
                try:
                    self._type_reply(tab, cid, root, text)                          # 第 4–6 步
                except _GateStuck:
                    # 关卡停在校验中／出错：同一次发送里重开一次帖子页再看（页面间隔由 _open 管），只多这一次；
                    # 先记下第一次的证据（重开会换掉它），最终原因里写出来
                    self._first_try = f"{self._permission_seen}；停在「{self._gate_label()}」"
                    self._reopened = True
                    self._prepare_reply(tab, export_id, cid, root, person_checked)
                    self._type_reply(tab, cid, root, text)
            except (AuthExpired, RiskControl, NeedsManualCheck):
                raise                           # 还没点发送：没发出，引擎照登录失效／要验证处理，之后再发
            except ChannelsError as e:
                if e.code is None:              # 读页面的一般错误（没读到 tree、status 不是 ok……）：明确没发出
                    raise ChannelsError(f"{e}；回复没有发出", code=NOT_SENT) from e
                raise
            new_id = self._press_send(tab)                      # 第 7–8 步
            if new_id in (cid, root):
                # 「新 id」就是被回复的那条：回读一定「看得到」，不能拿它当证据
                raise NeedsManualCheck(ID_CONFUSED_TEXT)
            self._confirm_reply(tab, export_id, root or cid, new_id, cid)   # 第 9 步：在这一楼里找

    def _find_floor(self, tab: _Tab, export_id: str, root_id: str, *, watch: str = "") -> dict[str, Any] | None:
        """打开帖子页，一页页滚着找一级评论是 root_id 的那一楼（原始数据），找到就不再滚。
        读完所有页没有、或者没读完就读不下去了，都是 None。watch 原样传给 _open。"""
        floors, _, _, _ = self._read_all_floors(tab, export_id, want_root=root_id, watch=watch)
        for f in floors:
            if _uid((_floor_root(f) or {}).get("commentid")) == root_id:
                return f
        return None

    def _floor_subs(self, tab: _Tab, f: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        """这一楼的楼中楼（原始数据）读到底：随楼带回的不全，就点「全部 N 条回复」（最多 comment_pages 次；
        看到哪一条都不停：号主回它的那条可能在后面）。返回 (楼中楼, 读全没有)，读全的条件同 floor_complete。"""
        root_raw = _floor_root(f) or {}
        subs = _merge_rows([r for r in f["comment"][1:] if isinstance(r, dict)], [])
        more = _has_more(root_raw)
        if not floor_complete(root_raw.get("child_num"), len(subs), more):
            got, more = self._expand(tab, _uid(root_raw.get("commentid")))
            subs = _merge_rows(subs, got)
        return subs, floor_complete(root_raw.get("child_num"), len(subs), more)

    def _prepare_reply(self, tab: _Tab, export_id: str, cid: str, root: str, person_checked: bool) -> None:
        """第 2–3 步：打开帖子页（顺带记下页面自己查评论权限的响应当证据），一页页滚着找到这一楼，读它的楼中楼，发送前复查。
        回一级评论：楼中楼里有号主写的 → AlreadyReplied；没读全又没看到号主 → 没有 person_checked 时 RepliesUnreadable。
        回楼中楼（root 不为空）：号主写的、回的正是这一条（replyid 是它）才算回过；这一楼里没有这一条 → 没找到。"""
        if not self._uid:
            self._read_identity(tab)            # 不知道自己是谁就分不出号主回过没有
        f = self._find_floor(tab, export_id, root or cid, watch=PERMISSION)
        if f is None:
            raise ChannelsError(NOT_FOUND_TEXT, code=NOT_SENT)
        self._last_ok = self._clock()
        subs_raw, complete = self._floor_subs(tab, f)
        subs = [map_comment(s, self._uid) for s in subs_raw]
        root_raw = _floor_root(f) or {}
        if root:
            if any(s["isAuthor"] and s["targetCommentId"] == cid for s in subs):
                raise AlreadyReplied(OWNER_REPLIED_TEXT, code=NOT_SENT)
            if not any(s["commentId"] == cid for s in subs):
                raise ChannelsError(NOT_FOUND_TEXT, code=NOT_SENT)
        elif any(s["isAuthor"] for s in subs):
            raise AlreadyReplied(OWNER_REPLIED_TEXT, code=NOT_SENT)
        if not complete and not person_checked:
            count = reply_count_of(root_raw.get("child_num"))
            why = f"只读到 {len(subs)} 条回复" + (f"，回复数是 {count}" if count is not None else "") + "，楼中楼没读全"
            raise RepliesUnreadable(replied_unread_text(why), code=NOT_SENT)

    def _type_reply(self, tab: _Tab, cid: str, root: str, text: str) -> None:
        """第 4–6 步：核对评论正文 → 看评论权限关卡（校验中就等，出错／没权限／灰的直接没发出）→ 点这条评论的正文 →
        等回复框出来（等不到先看关卡，关了就报关卡的原因）→ 核对回复对象那块的文字就是刚点的这条评论的正文 →
        点编辑器、插入文字 → 等「发送」可点（等不到同样先看关卡）→ 按「发送」前再核对一次回复对象、核对编辑器里就是要发的这份 →
        最后再看一次关卡，不是放行就不按。哪一步不成都是没发出（code=NOT_SENT）。
        关卡相关、输入框和「发送」点不了的没发出原因后面带证据（权限接口的响应＋关卡最后停在哪），见 _not_sent。
        关卡等满还是校验中、或出错：抛 _GateStuck，由 reply 重开一次帖子页。"""
        content = sub_content_js(cid) if root else root_content_js(cid)
        self._wait_for(tab, present_js(content))        # tree 到了，页面画出来还要一会儿
        shown = tab.page.evaluate(text_of_js(content))
        if not isinstance(shown, str) or not _squash(shown):
            raise ChannelsError(NO_CONTENT_TEXT, code=NOT_SENT)
        same = tab.page.evaluate(same_text_count_js(content))
        if same is None:
            raise ChannelsError(NO_CONTENT_TEXT, code=NOT_SENT)
        if same != 0:
            # 回复对象那块只显示正文：点偏到一字不差的别的评论时核对不出来，宁可不发（执行时裁决 9）
            raise ChannelsError(SAME_TEXT_TEXT, code=NOT_SENT)
        self._await_gate(tab)
        if not tab.page.click(content):
            raise ChannelsError(NO_CONTENT_TEXT, code=NOT_SENT)
        if not self._wait_for(tab, REPLY_READY_JS):
            self._raise_if_gated(tab)
            raise self._not_sent(NO_INPUT_TEXT)
        self._check_target(tab, shown)
        if not tab.page.click(EDITOR_JS):
            self._raise_if_gated(tab)                   # 点编辑器时关卡关了：同样报关卡的原因（标签也随之更新）
            raise self._not_sent(NO_INPUT_TEXT)
        tab.page.insert_text(text)
        if not self._wait_for(tab, SEND_READY_JS):
            self._raise_if_gated(tab)                   # 输完字时关卡关了：报关卡的原因，不报「发送一直点不了」
            raise self._not_sent(SEND_NOT_READY_TEXT)
        self._check_target(tab, shown)                  # 输入过程中回复框被换成别的评论：不按
        typed = tab.page.evaluate(EDITOR_TEXT_JS)       # 编辑器里原来有草稿、字没插全、被页面改写了：发出去的就不是这份
        if not isinstance(typed, str) or _squash(typed) != _squash(text):
            raise ChannelsError(INPUT_MISMATCH_TEXT, code=NOT_SENT)
        state = self._gate_state(tab)                   # 按「发送」前最后看一次关卡
        if state != "allowed":
            raise self._not_sent(self._gate_text(state) or SEND_GONE_TEXT)

    @staticmethod
    def _gate_text(state: object) -> str | None:
        """关卡状态对应的没发出原因；放行（allowed）、没找到回复框（none）、不是字符串都没有（None）。"""
        return {"checking": GATE_CHECKING_TEXT, "error": GATE_ERROR_TEXT,
                "denied": GATE_DENIED_TEXT, "grey": GATE_GREY_TEXT}.get(state) if isinstance(state, str) else None

    def _gate_state(self, tab: _Tab) -> object:
        """求值一次关卡并记下结果（失败证据里写「关卡最后停在哪」）。"""
        self._gate_last = tab.page.evaluate(REPLY_GATE_JS)
        return self._gate_last

    def _evidence(self) -> str:
        """失败原因后面的证据：权限接口的响应（只记 HTTP 状态、status、错误码、post_comment_permission）、
        关卡最后停在哪、是否重开过。不含 cookie、uid、昵称、评论内容和接口的 msg。"""
        return ("。证据：" + self._permission_seen + f"；网页关卡停在「{self._gate_label()}」"
                + (f"{REOPENED_TEXT}（第一次：{self._first_try}）" if self._reopened else ""))

    def _gate_label(self) -> str:
        """关卡最后停在哪的中文标签。"""
        state = self._gate_last
        return GATE_LABELS.get(state, GATE_UNKNOWN_LABEL) if isinstance(state, str) else GATE_UNKNOWN_LABEL

    def _not_sent(self, text: str) -> ChannelsError:
        """带证据的没发出（类型就是 ChannelsError，code=NOT_SENT）。"""
        return ChannelsError(text + self._evidence(), code=NOT_SENT)

    def _await_gate(self, tab: _Tab) -> None:
        """点评论前先看评论权限关卡：放行就往下；error／denied／grey 立刻不再等；checking、找不到回复框、脚本给的不是字符串
        都是「还不知道」，每 POLL_STEP 再看，最多 GATE_WAIT 秒（按次数算）。等满还在 checking、或 error：第一次抛 _GateStuck
        （reply 重开一次帖子页再看），重开过了就是普通的没发出；denied／grey 不重开；找不到回复框等满后照旧往下走，由后面的
        「回复框没出来」兜住。没发出的原因都带证据。"""
        tries = int(GATE_WAIT / POLL_STEP)
        state: object = None
        for i in range(tries + 1):
            state = self._gate_state(tab)
            if state == "allowed":
                return
            if state in ("error", "denied", "grey"):
                break
            if i < tries:
                self._sleep(POLL_STEP)
        text = self._gate_text(state)
        if text is None:
            return
        if state in ("checking", "error") and not self._reopened:
            raise _GateStuck(text + self._evidence(), code=NOT_SENT)
        raise self._not_sent(text)

    def _raise_if_gated(self, tab: _Tab) -> None:
        """求值一次关卡：不是放行、而且看得出原因，就按关卡的原因没发出（带证据，不重开）。"""
        text = self._gate_text(self._gate_state(tab))
        if text is not None:
            raise self._not_sent(text)

    def _check_target(self, tab: _Tab, shown: str) -> None:
        """回复对象那块的文字要等于刚点的评论正文（都并掉空白再比）。点偏到别的评论、回复框还指着上一条评论 → 不发。"""
        target = tab.page.evaluate(TARGET_TEXT_JS)
        if not isinstance(target, str) or _squash(target) != _squash(shown):
            raise ChannelsError(WRONG_TARGET_TEXT, code=NOT_SENT)

    def _press_send(self, tab: _Tab) -> str:
        """第 7–8 步：点「发送」并记页面自己的 comment/create 响应，返回新评论 id。
        click_capture 返回 None＝按钮没了、没点 → 没发出（NOT_SENT）。点的过程中浏览器出错、响应等不到或看不懂 →
        NeedsManualCheck；平台明确拒收 → AuthExpired／RiskControl／code=REJECTED 的 ChannelsError。"""
        self._await_steady_send(tab)            # 点之前等「发送」稳下来（查遮挡， 等进场动画）
        tab.pressed_send = True                 # 从这里起，浏览器出错就不知道点下去没有
        try:
            hits = tab.page.click_capture(SEND_BTN_JS, [CREATE], POST_WAIT)
        except BrowserError as e:
            raise NeedsManualCheck(NO_RESPONSE_TEXT) from e
        if hits is None:
            raise ChannelsError(SEND_GONE_TEXT, code=NOT_SENT)
        try:
            return self._judge_create(tab, hits)
        except (AuthExpired, RiskControl, NeedsManualCheck):
            raise
        except ChannelsError as e:
            if e.code is not None:              # 平台明确拒收：没发出
                raise
            raise NeedsManualCheck(NO_RESPONSE_TEXT) from e
        except Exception as e:  # noqa: BLE001 —— 点了发送之后，意料之外的错也只能算「没等到回应」，绝不能变成可重发
            raise NeedsManualCheck(NO_RESPONSE_TEXT) from e

    def _await_steady_send(self, tab: _Tab) -> None:
        """点「发送」前：每 POLL_STEP 秒看一次 SEND_POINT_JS，最多 READY_WAIT 秒（按次数算）。连着两次都是同一个
        "send:<x>,<y>"（是它、位置没变）就回去点；没有按钮 → 没发出；有滑块 → RiskControl；动画中、被挡住、位置在变都接着等。
        等满还不行就不点（NOT_SENT，可以放心重发），原因里写卡在哪。只读，不点。"""
        tries = int(READY_WAIT / POLL_STEP)
        prev: object = None
        point: object = None
        for i in range(tries + 1):
            point = tab.page.evaluate(SEND_POINT_JS)
            if point == "none":
                raise ChannelsError(SEND_GONE_TEXT, code=NOT_SENT)
            if point == "captcha":
                raise RiskControl(CAPTCHA_TEXT, code=-1)    # 没点：引擎照要验证处理（停下、不自动重试）
            is_send = isinstance(point, str) and (point == "send" or point.startswith("send:"))
            if is_send and point == prev:
                return
            prev = point if is_send else None
            if i < tries:
                self._sleep(POLL_STEP)
        if point == "moving":
            raise self._not_sent(f"{NOT_STEADY_TEXT}（等了 {READY_WAIT:g} 秒，发送那排按钮的动画一直没结束）")
        if isinstance(point, str) and (point == "send" or point.startswith("send:")):
            raise self._not_sent(f"{NOT_STEADY_TEXT}（等了 {READY_WAIT:g} 秒，按钮位置一直在变）")
        raise self._not_sent(f"{COVERED_TEXT}（等了 {READY_WAIT:g} 秒，{self._point_label(point)}）")

    @staticmethod
    def _point_label(point: object) -> str:
        """SEND_POINT_JS 的结果写成证据：挡住它的元素、不在屏幕里、看不懂。"""
        if point == "offscreen":
            return "按钮中心不在屏幕里"
        if isinstance(point, str) and point.startswith("covered:"):
            return "挡住它的是 " + point[len("covered:"):][:60]
        return "按钮位置看不懂"

    def _send_evidence(self, tab: _Tab) -> str:
        """点了「发送」、没等到 create 响应时的证据（只当证据，读不到也不影响结论）：create 请求发出去没有（page.unanswered）、
        点后页面停在什么样子。不含 cookie、uid、昵称和评论内容。"""
        parts = ["点之前按钮没被遮住"]
        gone = [u for u in (getattr(tab.page, "unanswered", None) or [])
                if isinstance(u, dict) and u.get("path") == CREATE]
        if gone:
            why = str(gone[0].get("failed") or "").strip()[:60]
            parts.append(f"create 请求发出了，没收到响应（{why or '一直没回'}）")
        else:
            parts.append("没看到页面发出 create 请求")
        try:
            state = tab.page.evaluate(AFTER_SEND_JS)
        except Exception:  # noqa: BLE001 —— 证据读不到不能改掉「没等到回应」这个结论
            state = None
        if not isinstance(state, dict):
            parts.append("点后页面状态读不到")
        else:
            n = state.get("editor")
            n = n if isinstance(n, int) and not isinstance(n, bool) else 0
            parts.append("点后：" + "、".join([
                "页面上有滑块" if state.get("captcha") is True else "没有滑块",
                "回复框还开着" if state.get("expanded") is True else "回复框收起了",
                f"编辑器里还有 {n} 个字" if n > 0 else "编辑器空了",
            ] + ([f"提示「{str(state.get('toast')).strip()[:30]}」"] if str(state.get("toast") or "").strip() else [])))
        return "。证据：" + "；".join(parts)

    def _judge_create(self, tab: _Tab, hits: list[dict[str, Any]]) -> str:
        """判断 comment/create 的响应（第 8 步），返回新评论 id。取法照帖子页源码（result.comment 是数组，或是带 comment 数组的对象，
        都取第一项的 commentid）：① result.comment 是数组 → 第一项的 commentid；② result.comment 是对象且其 comment 是数组 → 同样取第一项；
        ③ 备用：result.commentid、result.comment.commentid、result.comment_id。每个都过 _uid，取第一个非空的。
        只有 status 是 failed 才算平台拒收（没发出）；没见过的 status、不是 JSON 都是 NeedsManualCheck。"""
        creates = [h for h in hits if isinstance(h, dict) and _path_of(h.get("url") or "") == CREATE]
        for h in creates:
            status = h.get("status")
            if isinstance(status, int) and not isinstance(status, bool) and status >= 500:
                # 5xx：不管 body 写什么都不能当「平台拒收、没发出」（人工重发可能变成两条）
                raise NeedsManualCheck(server_error_text(status))
        if not creates:
            raise NeedsManualCheck(NO_RESPONSE_TEXT + self._send_evidence(tab))     # 没等到：带上证据
        creates = [h for h in creates if str(h.get("text") or "").strip()]
        if not creates:
            raise NeedsManualCheck(NO_RESPONSE_TEXT)            # 等到了但没有内容
        try:
            body = json.loads(str(creates[0]["text"]))
        except ValueError:
            body = None
        if not isinstance(body, dict):
            # 回的是验证页之类：不知道发没发出。不能抛 RiskControl——引擎会把这条放回待发送、恢复后自动再发
            if tab.page.evaluate(RISK_DIALOG_JS) is True:
                raise NeedsManualCheck(RISK_AFTER_SEND_TEXT)
            raise NeedsManualCheck(NO_RESPONSE_TEXT)
        status = body.get("status")
        if not isinstance(status, str) or not status:
            raise NeedsManualCheck(NO_RESPONSE_TEXT)            # 没有 status：看不懂
        if status == "ok":
            result = _dict(body.get("result"))
            comment = result.get("comment")
            if isinstance(comment, dict) and isinstance(comment.get("comment"), list):
                comment = comment["comment"]
            first = _dict(comment[0]) if isinstance(comment, list) and comment else {}
            new_id = next((u for u in (_uid(first.get("commentid")), _uid(result.get("commentid")),
                                       _uid(_dict(comment).get("commentid")), _uid(result.get("comment_id"))) if u), "")
            if not new_id:
                raise NeedsManualCheck(UNCONFIRMED_TEXT)        # 说成功了但没给 id：没法核对
            return new_id
        if status in LOGIN_STATUSES:
            raise AuthExpired(LOGIN_LOST)                       # 平台说没登录：没收下
        if status not in FAILED_STATUSES:
            # 没见过的 status（可能就是另一种「成功」）：不当拒收，否则人工重发会回两次
            raise NeedsManualCheck(UNKNOWN_STATUS_TEXT.format(status=status[:20]))
        msg = _text(body.get("msg")).strip()
        if any(m in msg.lower() for m in VERIFY_MARKERS):
            raise RiskControl(RISK_TEXT, code=REJECTED)
        self._check_risk(tab)
        if any(m in msg for m in BANNED_MARKERS):
            raise RiskControl(f"小黑盒不让这个号评论（{msg[:60]}），自动发送已停下，请到小黑盒里查看", code=REJECTED)
        raise ChannelsError(f"小黑盒没有接受这条回复：{msg[:100] or status}", code=REJECTED)

    def _confirm_reply(self, tab: _Tab, export_id: str, root_id: str, new_id: str, target: str) -> None:
        """第 9 步：回读核对（root_id：回的那条评论；回的是楼中楼时是它的根评论。target：回的那条评论）。看到新 id 就返回；看不到，
        或这一步出任何错（登录失效、要验证、浏览器出错……）都是 NeedsManualCheck：回复可能已经发出，不能让它变成可以重发。"""
        try:
            seen = self._seen_on_readback(tab, export_id, root_id, new_id, target)
        except Exception as e:  # noqa: BLE001 —— 见上
            raise NeedsManualCheck(UNCONFIRMED_TEXT) from e
        if not seen:
            raise NeedsManualCheck(UNCONFIRMED_TEXT)

    def _seen_on_readback(self, tab: _Tab, export_id: str, root_id: str, new_id: str, target: str) -> bool:
        """停几秒，重新打开帖子页，在 root_id 那一楼里找新 id：随楼带回的没有，就点「全部 N 条回复」接着找（最多 READBACK_PAGES 次）。"""
        self._sleep(READBACK_DELAY)
        f = self._find_floor(tab, export_id, root_id)
        if f is None:
            return False
        if any(self._is_new_reply(r, new_id, target, root_id) for r in f["comment"][1:] if isinstance(r, dict)):
            return True
        got, _ = self._expand(tab, root_id, want=new_id, limit=READBACK_PAGES)
        return any(self._is_new_reply(r, new_id, target, root_id) for r in got)

    def _is_new_reply(self, raw: dict[str, Any], new_id: str, target: str, root_id: str) -> bool:
        """回读时这一行是不是我们刚发的：id 对得上，是号主写的（作者 userid 在顶层或 user 里），而且回的正是 target
        （replyid＝回的是哪一条；回一级评论时没给 replyid 也算，回楼中楼时必须正是它）。
        取到的新 id 万一是别人那条、或号主回别处那条的 id，只认 id 会把没核对到的当成发出了。"""
        author = _uid(raw.get("userid")) or _uid(_dict(raw.get("user")).get("userid"))
        replied = _uid(raw.get("replyid"))
        to_target = replied == target or (not replied and target == root_id)
        return _uid(raw.get("commentid")) == new_id and bool(self._uid) and author == self._uid and to_target
