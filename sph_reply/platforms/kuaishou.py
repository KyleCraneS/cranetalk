"""快手（cp.kuaishou.com 创作者服务平台）客户端：读（作品、评论、楼中楼）和写（回复一级评论、楼中楼）。

和 XiaohongshuClient 同一套接口（nickname、finder_username、list_posts、list_comments、import_session、
export_session、check_login、ping、configure、release_browser），service.sync 不用改。字段、选择器来自 
对真页面的采样（tests/fixtures/platforms/kuaishou-*、docs/research/2026-11-12-platform-samples.md 的「快手」一节），
这些是网页自己用的内部接口，没有官方文件，改版时可能失效。

读和发都在评论管理页 cp.kuaishou.com/article/comment 上做；发送前复查、发完回读时还会打开作品的公开页（www.kuaishou.com/short-video/）。
都只读页面自己的东西：打开页面，读页面自己发出的请求的响应（Page.capture）或页面上的数据。
不自己拼签名请求、不调页面的 $http、不用 fetch；不改浏览器指纹、不做任何反检测。

读：
- 作品：打开评论管理页（页面自己发 comment/home），点「选择视频」，读页面自己取的 photoList。
  号上没有作品时页面只提示「暂无作品」、不发 photoList，返回空列表。
- 评论：打开 /article/comment?photoId=<作品 id>，读页面自己取的 comment/home 和 commentList 第一页；
  还有 pcursor 就把评论区（.el-main）滚到底，页面自己会取下一页，一共最多 comment_pages 页（默认 3）。
  按页面默认顺序读，不切换排序。
- 楼中楼：不随评论带回。读完评论页之后，在同一页上对 subCommentCount > 0 的一级评论逐串点「展开查看N条回复」，读页面自己取的
  subCommentList（每个作品最多 MAX_EXPAND_PER_POST 串，每串最多点 comment_pages 次，两次点之间停 EXPAND_GAP 秒）；
  一级评论的 levelTwoComment 是整串楼中楼，读全了才带 repliesRead。没点到的串由 list_replies 另开作品页单独读。
  楼中楼开关（sync.reply_sub_comments）打开时，别人写的每条楼中楼各成一行（thread_rows）。
- 每次打开页面，页面启动时自己会发 account/current：result 1 且 userId 就是这个号才算登录有效。
  109／110 或被带去 passport.kuaishou.com ＝登录失效；119120 ＝号状态异常，当风控；userId 对不上 ＝另一个号。
- 这一篇出了问题（作品删了、没读到评论响应）只抛 ChannelsError（code 为 None），不影响别的作品。
- 读路径的错误一律 code 为 None（引擎不拿它去判登录失效）：浏览器忙是 BrowserBusyError，其他浏览器错误是 ChannelsError。
- 同一个客户端连续打开两个网址之间至少隔随机的 3–8 秒；一个号同一时间只有一个页面（浏览器池本来就这样）。

写（reply）：先打开作品的公开页复查号主回过没有（评论管理页不算号主自己写的楼中楼：号主在快手里回过、上次其实已经发出都
看不到）——有号主写的楼中楼就不发（AlreadyReplied），读不到、没读全也不发（RepliesUnreadable，手动发送使用者确认看过才发）；
再在评论管理页上点这条评论自己的「回复」、在它的回复框里输入、点「确认」，读页面自己发出的 comment/add 的响应，
再回读核对新回复在不在：从按下算起第 5、15、25 秒各看一次（READBACK_TIMES，超过 READBACK_BUDGET 不再开新的一次，
正在做的那次到 READBACK_DEADLINE 也停下）。
第一次先重新打开评论管理页看，没看到再打开作品的公开页（www.kuaishou.com/short-video/<作品 id>）看——评论管理页不算号主自己
写的楼中楼（第一条真回复核对过），公开页算；之后两次只看公开页。公开页同样只读页面自己的东西：一级评论读页面上的
Vue 数据，楼中楼点这条评论的「查看更多回复」后读页面画出来的楼中楼元素上的 Vue 数据。快手的输入框按回车会直接发出去，所以绝不按回车、
文字里的换行换成空格；绝不碰评论区顶上号主新发评论的 .author-comment-input。点了「确认」之后不自动重发：不确定的一律是 NeedsManualCheck（结果未确认，code 为 None）；
还没点「确认」就出错、平台明确拒收，才是「没发出」（code 为 NOT_SENT／平台错误码）。
"""
from __future__ import annotations

import json
import logging
import random
import re
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator
from urllib.parse import quote, urlsplit

from ..browser.cdp import BrowserError, CdpError
from ..browser.pool import BrowserBusy
from ..client import (AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, IncompleteReplies, NeedsManualCheck,
                      RepliesUnreadable, RiskControl)
from .douyin import NOT_SENT, parse_time, reply_count_of, replied_unread_text as _douyin_unread_text, to_count
from .login import profile_name

log = logging.getLogger(__name__)

COMMENT_PAGE_URL = "https://cp.kuaishou.com/article/comment"
PHOTO_URL = "https://www.kuaishou.com/short-video/"
ACCOUNT = "/rest/v2/creator/pc/authority/account/current"
PHOTOS = "/rest/cp/creator/comment/photoList"
HOME = "/rest/cp/creator/comment/home"
COMMENTS = "/rest/cp/creator/comment/commentList"
SUBS = "/rest/cp/creator/comment/subCommentList"
ADD = "/rest/cp/creator/comment/add"
GRAPHQL = "/graphql"                 # 公开作品页的接口（www.kuaishou.com）：打开公开页时等它第一个响应收完，只为等页面开起来
PING_FRESH_SECONDS = 600
PAGE_GAP = (3, 8)
DEFAULT_COMMENT_PAGES = 3
MAX_EXPAND_PER_POST = 20             # 一个作品最多点开几串楼中楼
EXPAND_GAP = (1, 3)                  # 秒：两次点「展开」之间随机停多久
SUB_WAIT = 10                        # 秒：点「展开」后最多等 subCommentList 这么久
EXPAND_FIND_TRIES = 4                # 页面刚打开时第一次点不到「展开」：再等几次（每次 EXPAND_FIND_STEP 秒）才算没有
EXPAND_FIND_STEP = 0.5
MAX_THREADS = 5000                   # 内存里最多记几串楼中楼（list_replies 用）
PHOTOS_WAIT = 12                     # 秒：点「选择视频」后最多等 photoList 这么久
MAX_REPLY_CHARS = 254                # 一条回复最多几个字符（UTF-16 码元数，页面的算法：一个 emoji 算 2）
READBACK_TIMES = (5.0, 15.0, 25.0)   # 秒：从按下「确认」算起第几秒各回读一次（第一次先看评论管理页再看公开页，之后只看公开页）
READBACK_BUDGET = 30.0               # 秒：从按下算起已经超过这么久，就不再开始新的一次回读。网页上点「发送」是同步等结果的，
                                     # 整个请求要在 60 秒内回来（苹果手机的浏览器约 60 秒没回应就断）；等的时候这个号的同步也停着
READBACK_DEADLINE = 40.0             # 秒：从按下算起到这时，正在做的那次公开页回读也停下（不再开页面、不再点、不再等）
PUBLIC_OPEN_WAIT = 10                # 秒：打开公开作品页时最多等第一个 /graphql 收完（只为等页面开起来，响应本身不用）
PUBLIC_FIND_WAIT = 10.0              # 秒：公开作品页打开后，最多等这条一级评论画出来这么久
PUBLIC_TIME_SKEW = 60                # 秒：按作者＋内容认新回复时，回复时间最多可以比按下的时刻早这么多（两边时钟差）
PRECHECK_BUDGET = 25.0               # 秒：发送前在公开作品页复查最多花这么久（从开始算，含停够页面间隔）；到了还没读全就算没读全
READY_WAIT = 5.0                     # 秒：等评论画出来、「回复」按钮、回复框、「确认」可点，各最多等这么久
POLL_STEP = 0.5                      # 秒：等的时候隔多久看一次
ADD_WAIT = 15                        # 秒：点「确认」后最多等 comment/add 响应这么久
READY_CLICK_WAIT = 10                # 秒：点页面元素前，等全屏加载遮罩消失、元素中心点没被挡，最多等这么久
LOGIN_RESULTS = (109, 110)
ABNORMAL_RESULT = 119120
END_CURSORS = ("", "no_more")        # pcursor 是这些就是没有下一页
RISK_URL_MARKERS = ("captcha", "verify")
# 从浏览器拿回来的 cookie 只留这些字段（Storage.getCookies 还带 size、session 这类只读的）
BROWSER_COOKIE_FIELDS = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")

# 页面元素（JS 表达式，交给 Page.click_capture／eval_capture），选择器来自 的 DOM 采样
VIDEO_BTN_JS = "document.querySelector('.comment__header__video-btn')"
# 把评论区滚到底并触发 scroll 事件，页面自己会取下一页 commentList（采样核对过：滚动容器是 .el-main）
SCROLL_COMMENTS_JS = ("(() => { const s = document.querySelector('.el-main'); if (!s) return false; "
                      "s.scrollTop = s.scrollHeight; s.dispatchEvent(new Event('scroll')); return true; })()")

# 楼中楼在一级评论自己的 .comment-content 里面：凡是「这条评论自己的」元素都从 comment_el_js 往下用 :scope > .comment-content > … 找。
# 元素的 __vue__.commentInfo.commentId 是数字，和 cid 都转字符串比。看得见 ＝ offsetParent 不是 null。
def comment_el_js(cid: str) -> str:
    """一级评论（.comment-item）或楼中楼（.comment-sub-item）里，commentId 是 cid 的那个元素；没有是 null。cid 用 JSON 转义。"""
    return ("(() => { const want = " + json.dumps(str(cid)) + ";"
            " for (const e of document.querySelectorAll('.comment-item, .comment-sub-item')) {"
            " const info = e.__vue__ && e.__vue__.commentInfo;"
            " if (info && String(info.commentId) === want) return e; }"
            " return null; })()")


def expand_btn_js(root_cid: str) -> str:
    """这条一级评论那串楼中楼的「展开」：自己 .comment-content 下看得见的「展开查看N条回复」（.comment-item__content__expand-btn），
    或楼中楼区里文字以「展开」开头的 .comment-item__content__sub-comments__more-btn。读完时 more-btn 的文字是「收起回复」，不能点。"""
    return ("(() => { const c = " + comment_el_js(root_cid) + "; if (!c) return null;"
            " const vis = e => !!e && e.offsetParent !== null;"
            " const a = c.querySelector(':scope > .comment-content > .comment-item__content__expand-btn');"
            " if (vis(a)) return a;"
            " const b = c.querySelector(':scope > .comment-content > .comment-item__content__sub-comments"
            " > .comment-item__content__sub-comments__more-btn');"
            " if (vis(b) && b.textContent.trim().startsWith('展开')) return b;"
            " return null; })()")


def ready_js(element_js: str) -> str:
    """点 element_js 这个元素前的就绪检查，求值为字符串：
    "mask"＝页面上有看得见的 .el-loading-mask（全屏加载遮罩，真鼠标事件会点到它）；"none"＝找不到这个元素；
    "blocked"＝元素滚到中间后，中心点上取到的不是它自己（或它的子元素）；"ok"＝可以点。
    看得见按 getBoundingClientRect 的宽高和 display／visibility 判断（全屏遮罩的 offsetParent 可能是 null）。"""
    return ("(() => { const seen = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);"
            " return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden'; };"
            " for (const m of document.querySelectorAll('.el-loading-mask')) { if (seen(m)) return 'mask'; }"
            " const el = " + element_js + "; if (!el) return 'none';"
            " el.scrollIntoView({block: 'center'});"
            " const r = el.getBoundingClientRect(); if (!(r.width > 0 && r.height > 0)) return 'blocked';"
            " const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);"
            " return top && (top === el || el.contains(top)) ? 'ok' : 'blocked'; })()")


def blocker_js(element_js: str) -> str:
    """ready_js 说 "blocked" 之后，读出元素中心点上挡着的是什么，求值为一句短描述（找不到元素是 null）。
    不再滚动（ready_js 已经滚过），只读：标签＋前两个 class、它的前 8 个字、它在不在 fixed／sticky 的固定层里、
    按钮中心坐标和窗口大小。只用来写进「没发」的原因，好查是什么挡住了。"""
    return ("(() => { const el = " + element_js + "; if (!el) return null;"
            " const r = el.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;"
            " const t = document.elementFromPoint(x, y);"
            " const d = e => { if (!e) return '（空白处）';"
            " const c = (typeof e.className === 'string' ? e.className : '').trim().split(/\\s+/).filter(Boolean).slice(0, 2);"
            " return e.tagName.toLowerCase() + (c.length ? '.' + c.join('.') : ''); };"
            " let fx = null; for (let e = t; e; e = e.parentElement) {"
            " const p = getComputedStyle(e).position; if (p === 'fixed' || p === 'sticky') { fx = e; break; } }"
            " const txt = ((t && t.innerText) || '').replace(/\\s+/g, ' ').trim().slice(0, 8);"
            " return d(t) + (txt ? '「' + txt + '」' : '')"
            " + (fx ? (fx === t ? '（固定位置）' : '（在固定层 ' + d(fx) + ' 里）') : '')"
            " + '，按钮中心 ' + Math.round(x) + ',' + Math.round(y) + '，窗口 ' + innerWidth + '×' + innerHeight; })()")


# 快手创作者平台会弹一个「你对PC版创作者服务平台…」满意度问卷卡片，固定在右下角（记下：
# 挡住「确认」的是 div.feedback_card_title，在固定层 div.feedback_card 里）。点「确认」前把 position 是 fixed 的
# .feedback_card 用 display:none 藏起来（只改这个页面上的样式，不点卡片里任何东西、不提交问卷）。求值为藏了几个。
HIDE_FEEDBACK_JS = ("(() => { let n = 0; for (const e of document.querySelectorAll('.feedback_card')) {"
                    " if (getComputedStyle(e).position === 'fixed') { e.style.setProperty('display', 'none', 'important'); n++; } }"
                    " return n; })()")


def present_js(element_js: str) -> str:
    """「这个元素在不在」：求值为 true／false（用来轮询等它出现）。"""
    return f"!!({element_js})"


# 回复：点评论自己的「回复」后，这条评论自己的 .comment-content 下的 .comment-input__wrapper 显示出来（页面上同时只看得见一个）。
# 全部限在 comment_el_js(cid) 里面，用 :scope > .comment-content > … 只找这条评论自己的（楼中楼在一级评论的 .comment-content 里面）。
# 评论区顶上的 .author-comment-input（号主新发评论的「发送」）绝不碰：它不在任何评论里面，这里的选择器也找不到它。
def reply_btn_js(cid: str) -> str:
    """这条评论自己的「回复」：:scope > .comment-content > .comment-content__btns 里文字是「回复」的 .comment-content__btns__btn。
    不会找到它楼中楼里的。"""
    return ("(() => { const c = " + comment_el_js(cid) + "; if (!c) return null;"
            " const vis = e => !!e && e.offsetParent !== null;"
            " for (const b of c.querySelectorAll(':scope > .comment-content > .comment-content__btns"
            " > .comment-content__btns__btn')) {"
            " if (vis(b) && b.textContent.trim() === '回复') return b; }"
            " return null; })()")


def _wrapper_js(cid: str) -> str:
    """这条评论自己的回复框外壳（.comment-input__wrapper），看得见才算；没有是 null。"""
    return ("(() => { const c = " + comment_el_js(cid) + "; if (!c) return null;"
            " const w = c.querySelector(':scope > .comment-content > .comment-input__wrapper');"
            " return w && w.offsetParent !== null ? w : null; })()")


def input_js(cid: str) -> str:
    """这条评论自己的回复框（.comment-input，contenteditable），看得见才算。"""
    return ("(() => { const w = " + _wrapper_js(cid) + "; if (!w) return null;"
            " const e = w.querySelector('.comment-input');"
            " return e && e.offsetParent !== null ? e : null; })()")


def input_target_js(cid: str) -> str:
    """这条评论的回复框外壳的 __vue__.replyToInfo.replyToCommentId（转成字符串）：页面认为这个框是回哪条的。看不到是 null。"""
    return ("(() => { const w = " + _wrapper_js(cid) + "; if (!w) return null;"
            " const v = w.__vue__, i = v && v.replyToInfo, t = i ? i.replyToCommentId : null;"
            " return t === undefined || t === null ? null : String(t); })()")


def input_placeholder_js(cid: str) -> str:
    """回复框的 placeholder 属性（「回复 名字：」）；回复框没出来是 null。"""
    return "(() => { const e = " + input_js(cid) + "; return e ? e.getAttribute('placeholder') : null; })()"


def input_text_js(cid: str) -> str:
    """回复框里现在的文字；回复框没出来是 null。"""
    return "(() => { const e = " + input_js(cid) + "; return e ? e.innerText : null; })()"


def send_btn_js(cid: str) -> str:
    """同一个回复框外壳里的「确认」（.comment-btn.sure-btn），看得见才算。"""
    return ("(() => { const w = " + _wrapper_js(cid) + "; if (!w) return null;"
            " const b = w.querySelector('.comment-btn.sure-btn');"
            " return b && b.offsetParent !== null ? b : null; })()")


def send_ready_js(cid: str) -> str:
    """「确认」存在并且带 sure-btn--is-active（有字之后页面给它加上）时为 true，其余一律 false。"""
    return "(() => { const b = " + send_btn_js(cid) + "; return !!b && b.classList.contains('sure-btn--is-active'); })()"


def visible_inputs_js() -> str:
    """页面上现在看得见的 .comment-input__wrapper 有几个（点「确认」前核对：只能有这一个）。"""
    return ("[...document.querySelectorAll('.comment-input__wrapper')]"
            ".filter(w => w.offsetParent !== null).length")


# 公开作品页（www.kuaishou.com/short-video/<作品 id>， 只读采样）：一级评论是 .comment-item，上面挂的 Vue 2 组件
# __vue__.$props.comment 就是这条评论（commentId 和评论管理页同一套；authorId 是 3x 开头的公开 id），
# $props.currentAuthor.id 是作品作者（自己的作品＝号主）的公开 id；有楼中楼时它里面有 span.more-sub-expand「查看更多回复」。
# 点了以后页面在它里面画出楼中楼 .comment-sub-item，上面的 __vue__.$props.subComment 是这条楼中楼（commentId、authorId、
# content、timestamp 毫秒、replyTo＝它回的那条评论的作者 id：回一级评论时是一级评论的作者），$props.comment 是它的一级评论；
# 还有更多时「查看更多回复」还在，读完就没有了。一级评论的 hasSubComments（布尔）说它有没有楼中楼（没有回复数）。
def public_item_js(root_cid: str) -> str:
    """公开作品页上 commentId 是 root_cid 的一级评论元素；没有是 null。cid 用 JSON 转义。"""
    return ("(Array.from(document.querySelectorAll('.comment-item')).find(e => e.__vue__ && e.__vue__.$props"
            " && e.__vue__.$props.comment && String(e.__vue__.$props.comment.commentId) === "
            + json.dumps(str(root_cid)) + ") || null)")


def public_more_btn_js(root_cid: str) -> str:
    """这条一级评论里的「查看更多回复」（span.more-sub-expand）；没有楼中楼、读完了就没有（null）。"""
    return "((it) => (it && it.querySelector('span.more-sub-expand')) || null)(" + public_item_js(root_cid) + ")"


def public_author_js(root_cid: str) -> str:
    """这条一级评论组件上的作品作者 id（$props.currentAuthor.id，转字符串）；找不到是 null。"""
    return ("((it) => { const a = it && it.__vue__ && it.__vue__.$props && it.__vue__.$props.currentAuthor;"
            " return a && a.id !== undefined && a.id !== null ? String(a.id) : null; })(" + public_item_js(root_cid) + ")")


def public_has_subs_js(root_cid: str) -> str:
    """这条一级评论有没有楼中楼（$props.comment.hasSubComments）：true／false；找不到这条评论、字段不是布尔值是 null。"""
    return ("((it) => { const c = it && it.__vue__ && it.__vue__.$props && it.__vue__.$props.comment;"
            " return c && typeof c.hasSubComments === 'boolean' ? c.hasSubComments : null; })(" + public_item_js(root_cid) + ")")


def public_subs_js(root_cid: str) -> str:
    """这条一级评论里已经画出来的楼中楼，求值为 JSON 文字：[{commentId, authorId, content, timestamp, replyTo}]（id 转字符串、
    timestamp 不是数字就是 null、replyTo 不是字符串或数字就是空字符串）；只认 $props.comment 正是这条一级评论的
    .comment-sub-item。找不到这条一级评论是 null。"""
    return ("((it) => { if (!it) return null; const want = " + json.dumps(str(root_cid)) + "; const out = [];"
            " for (const e of it.querySelectorAll('.comment-sub-item')) {"
            " const p = e.__vue__ && e.__vue__.$props, c = p && p.subComment;"
            " if (!c || !p.comment || String(p.comment.commentId) !== want) continue;"
            " out.push({commentId: c.commentId === undefined || c.commentId === null ? '' : String(c.commentId),"
            " authorId: c.authorId === undefined || c.authorId === null ? '' : String(c.authorId),"
            " content: typeof c.content === 'string' ? c.content : '',"
            " timestamp: typeof c.timestamp === 'number' ? c.timestamp : null,"
            " replyTo: typeof c.replyTo === 'string' || typeof c.replyTo === 'number' ? String(c.replyTo) : ''}); }"
            " return JSON.stringify(out); })(" + public_item_js(root_cid) + ")")


def _request_of(hit: dict[str, Any]) -> dict[str, Any] | None:
    """页面发的请求的请求体（capture 记录的 post）能解析成 JSON 对象就返回它，否则 None。"""
    try:
        body = json.loads(str(hit.get("post") or ""))
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _same_text(sent: Any, want: str) -> bool:
    """请求体里的 content 和要发的文字是否一样（NBSP 当空格、去首尾空白）。"""
    return isinstance(sent, str) and sent.replace("\xa0", " ").strip() == want.replace("\xa0", " ").strip()


def _no_id_text(data: Any) -> str:
    """成功但没给新 id 的提示：末尾带 data 里的字段名（只要字段名）；data 不是对象就写它的类型。总长不超过 200 字。"""
    if not isinstance(data, dict):
        return f"{ADD_NO_ID_TEXT}（data 是 {type(data).__name__}）"
    if not data:
        return f"{ADD_NO_ID_TEXT}（data 里没有字段）"
    names = "、".join(str(k) for k in data)
    room = 200 - len(ADD_NO_ID_TEXT) - len("（data 里有：…）")
    if len(names) > room:
        names = names[:room] + "…"
    return f"{ADD_NO_ID_TEXT}（data 里有：{names}）"


LOGIN_LOST = "快手登录已失效，请重新扫码"
OTHER_ACCOUNT = "这份登录属于另一个快手号，请用这个号重新扫码"
ABNORMAL_TEXT = "快手说这个号状态异常，需要在快手网页里查看"
RISK_TEXT = "快手要求安全验证，需要在快手网页里手动处理"
BUSY_TEXT = "浏览器正忙，稍后再试"
NO_ACCOUNT_TEXT = "没读到快手的账号信息"
NO_COMMENTS_TEXT = "没读到这个作品的评论（作品可能已删除，或作品 id 不对）"
NO_PHOTO_LIST_TEXT = "点「选择视频」后页面没有取作品列表"
UNREAD_TEXT = "这条评论的楼中楼还没读过"
EMPTY_TEXT = "回复内容是空的，这次没发"
TOO_LONG_TEXT = "回复超过 254 个字符（快手的上限），这次没发"
NO_ID_TEXT = "缺少评论 id，没法回复"
OWNER_REPLIED_TEXT = "已经回复过（号主在快手里回过这条评论），这次没发"
PUBLIC_UNREAD_TEXT = "在快手作品页上没法确认号主有没有回过这条评论（{why}），请到快手里查看"
PUBLIC_NO_ROOT = "作品页上没找到这条评论（不在第一屏，或页面没加载出来）"
PUBLIC_NO_OWNER = "读不到作品作者"
PUBLIC_NO_TARGET = "作品页上没找到要回的这条楼中楼"
PUBLIC_NONE_READ = "页面说有回复，但一条也没读出来"
PUBLIC_NO_REPLY_TO = "号主在这条之后回过楼中楼，分不清是不是回这条的"
PUBLIC_PARTIAL = "只读到 {n} 条回复，还有没展开的"
PUBLIC_STUCK = "只读到 {n} 条回复，点了「查看更多回复」没有画出新的"
PUBLIC_ERROR = "作品页出错（{name}）"
NOT_FOUND_TEXT = "评论管理页上没找到这条评论，这次没发"
NO_REPLY_BUTTON_TEXT = "评论管理页上点不到这条评论的「回复」，这次没发"
NO_INPUT_TEXT = "点了「回复」，但回复框没有出来，这次没发"
WRONG_TARGET_TEXT = "回复框里的回复对象不是这条评论，这次没发"
INPUT_MISMATCH_TEXT = "回复框里的文字和要发的不一致，这次没发"
SEND_NOT_READY_TEXT = "文字输进去了，但「确认」一直不能点，这次没发"
SEND_GONE_TEXT = "「确认」按钮不见了，没有点下去，这次没发"
NO_RESPONSE_TEXT = "点了确认，但没等到快手的回应，请到快手里查看这条评论有没有回复"
UNCONFIRMED_TEXT = "快手回了发表成功，但重新打开没看到这条回复，请到快手里查看"
ADD_NO_ID_TEXT = "快手回了发表成功，但响应里没有新回复的 id，没法自动核对，请到快手里查看"
ADD_WRONG_TARGET_TEXT = "快手回了发表成功，但发出去的回复对象和这条评论对不上，请到快手里查看"
ADD_WRONG_CONTENT_TEXT = "快手回了发表成功，但发出去的内容和稿子对不上，请到快手里查看"
SEND_BLOCKED_TEXT = "「确认」被页面遮住点不到，这次没发"
BLOCKED_BY_MASK = "（加载遮罩一直没消失）"           # 接在 SEND_BLOCKED_TEXT 后面
BLOCKED_BY = "（挡住的是 {what}）"                  # 接在 SEND_BLOCKED_TEXT 后面；what 来自 blocker_js


# ---------------------------------------------------------------- 映射

def map_photo(raw: dict[str, Any]) -> dict[str, Any]:
    """快手作品 → service 认得的作品（键同 xiaohongshu.map_note）。exportId 是字符串 photoId；
    createTime 是秒（uploadTime 是毫秒）；link 是公开的短视频页。"""
    photo_id = str(raw.get("photoId") or "")
    cover = str(raw.get("cover") or "")
    return {
        "exportId": photo_id,
        "createTime": parse_time(raw.get("uploadTime")),
        "commentCount": to_count(raw.get("commentCount")),
        "desc": {"description": str(raw.get("title") or ""),
                 "media": [{"coverUrl": cover}] if cover else []},
        "link": PHOTO_URL + photo_id if photo_id else "",
        "likeCount": to_count(raw.get("likeCount")),
        "readCount": to_count(raw.get("playCount")),
    }


def _emotion_images(emotion: Any) -> list[str]:
    """表情包贴图的图片网址（emotion 里第一个像网址的字符串）；没有是 []。"""
    if isinstance(emotion, dict):
        for value in emotion.values():
            if isinstance(value, str) and value.startswith(("http://", "https://")):
                return [value]
    return []


def map_comment(raw: dict[str, Any], self_uid: str = "") -> dict[str, Any]:
    """快手评论 → service 认得的评论（键同 xiaohongshu.map_comment）。

    authorId 是数字，转字符串后和号主 uid 比：相同 isAuthor 为真（service 会跳过自己的评论）。
    commentCreatetime 是秒（timestamp 是毫秒）。replyCount 是 subCommentCount，没给或看不懂是 None（不当 0）。
    快手没有 IP 属地，ipLocation 一律是 ""。replyToCommentId 是 0／没有（一级评论）时 targetCommentId 是 ""。
    rootCommentId 一律 ""、levelTwoComment 一律 []（楼中楼由 list_comments 另外读了填进去、thread_rows 填根 id）。"""
    author = str(raw.get("authorId") if raw.get("authorId") is not None else "")
    target = raw.get("replyToCommentId")
    target_id = "" if target in (None, "", 0, "0") else str(target)
    return {
        "commentId": str(raw.get("commentId") if raw.get("commentId") is not None else ""),
        "commentNickname": str(raw.get("authorName") or ""),
        "username": author,
        "commentContent": str(raw.get("content") or ""),
        "commentCreatetime": parse_time(raw.get("timestamp")),
        "commentLikeCount": to_count(raw.get("likedCount")),
        "commentHeadurl": str(raw.get("headurl") or ""),
        "levelTwoComment": [],
        "replyCount": reply_count_of(raw.get("subCommentCount")),
        "isAuthor": bool(self_uid) and author == str(self_uid),
        "images": _emotion_images(raw.get("emotion")),
        "ipLocation": "",
        "rootCommentId": "",
        "targetCommentId": target_id,
    }


def thread_rows(root: dict[str, Any], subs: list[dict[str, Any]], complete: bool, self_uid: str) -> list[dict[str, Any]]:
    """楼中楼开关打开时：一串楼中楼里**别人写的**每一条各成一行（号主自己写的不成行）。
    root、subs 是映射好的一级评论和它的楼中楼（map_comment 的结果），complete 是这串读全没有。每行：
    rootCommentId 是根评论 id；targetCommentId 用 map_comment 填好的（replyToCommentId），空的（回的是一级评论）填根 id；
    levelTwoComment 是同一串里回的正是这一行（targetCommentId 是它）的楼中楼——号主回过它，service 就认成「已经回复过」，
    号主回根评论、回别的楼中楼都不算；replyCount 读全了是 levelTwoComment 的条数、行里带 repliesRead，没读全是 None（service 转人工，自动不发）。"""
    root_id = str(root.get("commentId") or "")
    rows = []
    for s in subs:
        sid = str(s.get("commentId") or "")
        if not sid or (self_uid and s.get("username") == self_uid):
            continue
        replies = [dict(t) for t in subs if t.get("targetCommentId") == sid]
        row = dict(s, rootCommentId=root_id, targetCommentId=str(s.get("targetCommentId") or root_id),
                   levelTwoComment=replies, replyCount=len(replies) if complete else None)
        if complete:
            row["repliesRead"] = True
        rows.append(row)
    return rows


def reply_text(content: Any) -> str:
    """发送流程第 1 步：换行换成空格（快手的输入框按回车会直接发出去），去掉首尾空白，emoji 原样。
    空的、UTF-16 码元数超过 MAX_REPLY_CHARS 的抛 ChannelsError(code=NOT_SENT)（这时还没打开页面）。"""
    text = str(content or "")
    for line_break in ("\r\n", "\r", "\n", "\x0b", "\x0c", "\x85", "\u2028", "\u2029"):
        text = text.replace(line_break, " ")
    text = text.strip()
    if not text:
        raise ChannelsError(EMPTY_TEXT, code=NOT_SENT)
    if len(text.encode("utf-16-le", "surrogatepass")) // 2 > MAX_REPLY_CHARS:
        raise ChannelsError(TOO_LONG_TEXT, code=NOT_SENT)
    return text


def replied_unread_text(why: str) -> str:
    """评论已经有回复、楼中楼又读不全：不发、转人工的说法（同 douyin.replied_unread_text，平台换成快手）。"""
    return _douyin_unread_text(why).replace("抖音", "快手")


def public_unread_text(why: str) -> str:
    """发送前在公开作品页读不到、没读全：不发、转人工的说法（手动发送时接在确认框「号主没回过再发……」前面）。"""
    return PUBLIC_UNREAD_TEXT.format(why=why)


def _gather(seen: dict[str, dict[str, Any]], rows: list[dict[str, Any]]) -> bool:
    """把公开页上读到的楼中楼按 commentId 并进 seen；有新的一条（带 commentId 的）返回 True。
    没有 commentId 的按整条内容存下（号主写的照样拦），但不算「画出了新的」：内容中途变了会被当成另一条，宁可算没读全。"""
    added = False
    for r in rows:
        cid = str(r.get("commentId") or "")
        key = cid or "#" + json.dumps(r, sort_keys=True, ensure_ascii=False, default=str)
        if key not in seen:
            seen[key] = r
            added = added or bool(cid)
    return added


def _not_before(ts: Any, ref: Any) -> bool:
    """公开页楼中楼的时间（毫秒）ts 不早于 ref；任何一个不是数字（读不到）都当成不早于（宁可多拦）。"""
    if isinstance(ts, bool) or isinstance(ref, bool) or not isinstance(ts, (int, float)) or not isinstance(ref, (int, float)):
        return True
    return ts >= ref


def _unread_why(read: int, count: int | None) -> str:
    """楼中楼没读全的原因（交给 replied_unread_text）。"""
    return f"只读到 {read} 条回复" + (f"，回复数是 {count}" if count is not None else "") + "，楼中楼没读全"


# ---------------------------------------------------------------- 回应判断

def _path_of(url: str) -> str:
    return urlsplit(str(url)).path


def _is_kuaishou(url: str) -> bool:
    host = urlsplit(str(url)).hostname or ""
    return host == "kuaishou.com" or host.endswith(".kuaishou.com")


def _is_login_url(url: str) -> bool:
    parts = urlsplit(str(url))
    host = parts.hostname or ""
    return host == "passport.kuaishou.com" or (_is_kuaishou(url) and "login" in parts.path.lower())


def _is_verify_url(url: str) -> bool:
    parts = urlsplit(str(url))
    where = ((parts.hostname or "") + parts.path).lower()          # 不看参数
    return _is_kuaishou(url) and any(m in where for m in RISK_URL_MARKERS)


def _parse(responses: list[dict[str, Any]], path: str) -> list[dict[str, Any]]:
    """这一批响应里路径是 path 的，按收到的顺序解析成 dict；不是 JSON → ChannelsError。"""
    bodies = []
    for r in responses or []:
        if not isinstance(r, dict) or _path_of(r.get("url") or "") != path:
            continue
        try:
            body = json.loads(str(r.get("text") or ""))
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise ChannelsError(f"快手返回的不是 JSON（HTTP {r.get('status')}）")
        bodies.append(body)
    return bodies


def _log_lost(route: str) -> None:
    """快手判登录失效时记一行 WARNING（服务器 app.log 的行不带时间，这里自己带北京时间），以后查「为什么掉线」有证据。
    只写哪条路、结果码、接口路径或网址的域名；不写 cookie、userId、昵称、会话、网址参数。"""
    now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + 8 * 3600))
    log.warning("快手判登录失效（北京时间 %s）：%s", now, route)


def _check_result(body: dict[str, Any], where: str = "") -> None:
    """快手响应的 result：1 才算成功；109／110 登录失效；119120 号状态异常（当风控）；其他是一般错误（code 为 None）。
    where：这份响应的接口路径（只用来记登录失效的日志）。"""
    result = body.get("result")
    if result == 1:
        return
    if result in LOGIN_RESULTS:
        _log_lost(f"接口 {where or '（不明）'} 回 result={result}")
        raise AuthExpired(LOGIN_LOST)
    if result == ABNORMAL_RESULT:
        raise RiskControl(ABNORMAL_TEXT, code=ABNORMAL_RESULT)
    raise ChannelsError(f"快手返回错误 {result}：{str(body.get('message') or '').strip()[:100]}")


def _list_of(body: dict[str, Any], key: str) -> list[dict[str, Any]]:
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    return [r for r in data.get(key) or [] if isinstance(r, dict)]


def _has_more(body: dict[str, Any]) -> bool:
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    cursor = data.get("pcursor")
    return cursor is not None and str(cursor).strip() not in END_CURSORS


def _raw_by_id(rows: Any, cid: str) -> dict[str, Any] | None:
    """原始数据里 commentId（转字符串比）是 cid 的那条，没有就是 None。"""
    return next((r for r in rows or [] if isinstance(r, dict) and str(r.get("commentId")) == cid), None)


def _post_comment_id(response: dict[str, Any]) -> str:
    """响应对应的请求体（capture 的 "post"，JSON 文字）里的 commentId，转字符串；没有、看不懂是 ""。"""
    try:
        body = json.loads(str(response.get("post") or ""))
    except ValueError:
        return ""
    if isinstance(body, dict) and body.get("commentId") is not None:
        return str(body["commentId"])
    return ""


class _Tab:
    """一个 with 块里的页面，记着这个块里有没有读到账号信息、点过「展开」没有、是不是已经（可能）点了「确认」。
    （页面之间的间隔按客户端算，见 _space_out。）"""

    def __init__(self, page: Any) -> None:
        self.page = page
        self.account_seen = False
        self.clicked = False            # 这个页面上点过「展开」没有（点过再点就要先停 EXPAND_GAP）
        self.find_waited = False        # 这个页面上第一次点不到「展开」时，补等过一轮没有（每个页面只补等一轮）
        self.pressed_send = False       # 从去点「确认」那一刻起为真：之后的浏览器错误都不知道发出去没有
        self.last_ready = ""            # 最近一次就绪检查的结果（"ok"／"mask"／"blocked"／…）：没点成时说清是什么挡住的
        self.pressed_at: float | None = None     # 去点「确认」的时刻（clock）：回读按它排时间
        self.pressed_wall: float | None = None   # 同一时刻的墙上时间（秒）：公开页上按作者＋内容认回复时比回复时间

    def new_page(self) -> None:
        """重新打开了页面：「展开」的点击记录、补等记录都从头算。"""
        self.clicked = False
        self.find_waited = False


class KuaishouClient:
    platform = "kuaishou"           # service／引擎按它查平台能力表

    def __init__(self, pool: Any = None, *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 rand: Callable[[float, float], float] = random.uniform,
                 now: Callable[[], float] = time.time) -> None:
        """pool：BrowserPool。sleep、clock、rand、now（墙上时间）可注入（测试里不真的等）。"""
        self.pool = pool
        self._sleep = sleep
        self._clock = clock
        self._now = now
        self._rand = rand
        self.comment_pages = DEFAULT_COMMENT_PAGES
        self.reply_sub_comments = False
        self._cookies: list[dict[str, Any]] = []
        self._profile = ""
        self._uid = ""
        self._nickname = ""
        self._last_ok: float | None = None                                # 最近一次成功读页面的时刻（clock）
        self._opened_at: float | None = None                              # 最近一次打开页面的时刻（clock），算页面间隔用
        self._threads: dict[str, dict[str, tuple[list[dict[str, Any]], bool]]] = {}   # 作品 id → {根评论 id → (楼中楼, 读全没有)}
        self._post_of: dict[str, str] = {}                                # 评论 id（根评论和楼中楼）→ 作品 id

    # ---- 设置 ----

    def configure(self, cfg: dict[str, Any]) -> None:
        """读 sync.comment_pages（每个作品最多读几页评论，默认 3）和 sync.reply_sub_comments（默认关）。缺键取默认值。"""
        sync = cfg.get("sync") if isinstance(cfg, dict) and isinstance(cfg.get("sync"), dict) else {}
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
        """快手号主 userId（供 is_self 用）。会话里没有时先打开页面读一次；读不到就抛错
        （宁可这次同步失败，也不在不知道自己是谁的情况下把自己的评论当成别人的去回复）。"""
        if not self._uid:
            with self._browser() as tab:
                self._read_identity(tab)
            if not self._uid:
                raise ChannelsError("读不到快手账号 id，分不出哪些评论是号主自己写的")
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
        """用完页面，把浏览器手上快手的 cookie 拿回来（页面里的请求会让平台刷新 cookie），之后存回库、下次开浏览器用。
        同名同域同路径的用浏览器的，我们有它没有的留着。拿不到、拿到空的就算了，绝不抛错。"""
        try:
            got = page.cookies()
        except Exception:  # noqa: BLE001 —— 只是顺手同步
            return
        fresh: dict[tuple[str, str, str], dict[str, Any]] = {}
        for c in got if isinstance(got, list) else []:
            if not isinstance(c, dict) or not c.get("name"):
                continue
            domain = str(c.get("domain") or "")
            if domain.lstrip(".") != "kuaishou.com" and not domain.endswith(".kuaishou.com"):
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
        """这个号在浏览器池里的 key：只按资料夹定，读到 uid 前后不变（同一个资料夹不能被两个 key 各开一个浏览器）。"""
        return f"kuaishou:{self._profile or profile_name('kuaishou', self._uid)}"

    def release_browser(self) -> None:
        """关掉浏览器池里这个号的浏览器（重新扫码后由 AccountManager 调用：开着的那个拿的是旧登录）。没开着就没事。"""
        if self.pool is not None:
            self.pool.close(self._browser_key())

    @contextmanager
    def _browser(self, *, sending: bool = False) -> Iterator[_Tab]:
        """这个号的浏览器页面。用完把浏览器手上更新的 cookie 拿回来。
        读路径（sending 为假）：浏览器忙 → BrowserBusyError，其他浏览器错误 → ChannelsError，code 都是 None。
        发送路径（sending 为真）：还没去点「确认」时同样这两种，但 code 是 NOT_SENT（明确没发出，下次再发）；
        已经去点「确认」之后（tab.pressed_send）还漏到这里的浏览器错误，一律是 NeedsManualCheck（不知道发出去没有）。"""
        not_sent = NOT_SENT if sending else None
        if self.pool is None:
            raise ChannelsError("没有可用的浏览器", code=not_sent)
        profile = self._profile or profile_name("kuaishou", self._uid)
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

    def _ready_to_click(self, tab: _Tab, element_js: str, *, wait: bool = True, limit: float = READY_CLICK_WAIT) -> bool:
        """点页面元素前的就绪检查。wait=True：遮罩还在、中心点被挡就每 POLL_STEP 秒再看，最多 limit 秒（默认 READY_CLICK_WAIT，按次数算）；
        wait=False：只求值一次，是 "ok" 才 True，不睡、不轮询（用在紧挨着按下之前，那里不能再有等待）。
        元素找不到（"none"）、检查本身没有给出结果，不等，直接算没点到。过了才返回 True。"""
        tries = int(max(0.0, limit) / POLL_STEP) if wait else 0
        for i in range(tries + 1):
            state = tab.page.evaluate(ready_js(element_js))
            tab.last_ready = state if isinstance(state, str) else ""
            if state == "ok":
                return True
            if state not in ("mask", "blocked"):
                return False
            if i < tries:
                self._sleep(POLL_STEP)
        return False

    def _hide_feedback(self, tab: _Tab) -> None:
        """藏起快手的满意度问卷卡片（HIDE_FEEDBACK_JS）。藏不了、出错都不管：后面的就绪检查照样会拦住被挡的「确认」。"""
        try:
            hidden = tab.page.evaluate(HIDE_FEEDBACK_JS)
        except Exception:  # noqa: BLE001 —— 只是顺手藏卡片，出错不影响后面的核对
            return
        if isinstance(hidden, int) and hidden > 0:
            log.info("快手满意度问卷卡片挡在页面上，点「确认」前藏起了 %d 个", hidden)

    def _blocked_error(self, tab: _Tab, element_js: str) -> ChannelsError:
        """「确认」没点成（就绪检查没过）时的没发出错误：遮罩一直在、或者读得出中心点上挡着的元素，就接在
        SEND_BLOCKED_TEXT 后面；读不出（找不到、读的时候出错）照旧只报 SEND_BLOCKED_TEXT。日志只写元素和坐标，不写页面上的字。"""
        extra = ""
        if tab.last_ready == "mask":
            extra = BLOCKED_BY_MASK
        elif tab.last_ready == "blocked":
            try:
                what = tab.page.evaluate(blocker_js(element_js))
            except Exception:  # noqa: BLE001 —— 只是为了说清原因，读不出不影响「没发出」
                what = None
            if isinstance(what, str) and what.strip():
                what = what.strip()[:120]
                extra = BLOCKED_BY.format(what=what)
                log.warning("快手「确认」被挡住没发：%s", re.sub(r"「[^」]*」", "", what))
        return ChannelsError(SEND_BLOCKED_TEXT + extra, code=NOT_SENT)

    def _click(self, tab: _Tab, element_js: str, limit: float = READY_CLICK_WAIT) -> bool:
        """就绪检查过了才点（就绪检查最多等 limit 秒）；没过什么都不点，返回 False（同 Page.click 找不到元素）。"""
        return self._ready_to_click(tab, element_js, limit=limit) and bool(tab.page.click(element_js))

    def _click_capture(self, tab: _Tab, element_js: str, paths: list[str], wait: float) -> list[dict[str, Any]] | None:
        """就绪检查过了才点并记响应；没过什么都不点，返回 None（同 Page.click_capture 找不到元素）。"""
        if not self._ready_to_click(tab, element_js):
            return None
        return tab.page.click_capture(element_js, paths, wait)

    def _check_page(self, tab: _Tab) -> None:
        """页面停在登录页 → AuthExpired，停在验证页 → RiskControl。"""
        here = str(tab.page.url() or "")
        if _is_login_url(here):
            _log_lost(f"页面停在登录页（{urlsplit(here).hostname or '（不明）'}）")
            raise AuthExpired(LOGIN_LOST)
        if _is_verify_url(here):
            raise RiskControl(RISK_TEXT, code=-1)

    def _judge(self, responses: list[dict[str, Any]], path: str) -> list[dict[str, Any]]:
        """这一批响应里路径是 path 的，解析并检查 result，按收到的顺序返回（可能是空的）。"""
        bodies = _parse(responses, path)
        for body in bodies:
            _check_result(body, path)
        return bodies

    def _judge_account(self, tab: _Tab, responses: list[dict[str, Any]]) -> None:
        """页面启动时自己发的 account/current：result 1 且 userId 是这个号，就记下「最近一次成功读页面」。"""
        for body in _parse(responses, ACCOUNT):
            _check_result(body, ACCOUNT)
            data = body.get("data") if isinstance(body.get("data"), dict) else {}
            uid = str(data.get("userId") if data.get("userId") is not None else "").strip()
            if not uid or uid in ("0", "null", "None"):
                _log_lost(f"接口 {ACCOUNT} 回 result={body.get('result')}，但没有 userId")
                raise AuthExpired(LOGIN_LOST)
            if self._uid and uid != self._uid:
                raise AuthExpired(OTHER_ACCOUNT)
            self._uid = uid
            tab.account_seen = True
            self._last_ok = self._clock()

    def _space_out(self, deadline: float | None = None) -> bool:
        """打开新页面前：距这个客户端上次打开页面不足随机的 3–8 秒，就停够差额（跨 with 块也算）。第一次打开不停。
        deadline（clock 时刻）：停够差额会到或越过它就不停、返回 False（调用方就不开页面了）；返回 True＝可以开。"""
        if self._opened_at is not None:
            gap = self._rand(*PAGE_GAP)
            waited = max(0.0, self._clock() - self._opened_at)
            if waited < gap:
                if deadline is not None and self._clock() + (gap - waited) >= deadline:
                    return False
                self._sleep(gap - waited)
        return deadline is None or self._clock() < deadline

    def _open(self, tab: _Tab, url: str, paths: list[str]) -> dict[str, list[dict[str, Any]]]:
        """打开网址，读页面自己发出的 account/current 和 paths 的响应（所有打开页面都经过这里）。
        打开前按 _space_out 停够间隔，打开后（出错也算）记下时刻。返回 {路径: 解析好的响应}（可能是空的）。"""
        self._space_out()
        tab.new_page()
        try:
            responses = tab.page.capture(url, [ACCOUNT, *paths])
        finally:
            self._opened_at = self._clock()
        self._check_page(tab)
        self._judge_account(tab, responses)
        return {path: self._judge(responses, path) for path in paths}

    # ---- 身份核对 ----

    def _read_identity(self, tab: _Tab) -> None:
        self._open(tab, COMMENT_PAGE_URL, [HOME])
        if not tab.account_seen:
            raise ChannelsError(NO_ACCOUNT_TEXT)

    def check_login(self) -> None:
        """确认登录仍有效（一律打开一次页面）。失效抛 AuthExpired，其他错误抛 ChannelsError。
        平台要验证说明号还登着，不当作失效。"""
        try:
            with self._browser() as tab:
                self._read_identity(tab)
        except RiskControl:
            pass

    def ping(self) -> None:
        """保活。十分钟内刚成功读过页面就不再打开（同步本身就是保活）。要验证（RiskControl）照常往外抛：引擎要知道。"""
        if self._last_ok is not None and self._clock() - self._last_ok < PING_FRESH_SECONDS:
            return
        with self._browser() as tab:
            self._read_identity(tab)

    # ---- 读作品 ----

    def list_posts(self, page_size: int = 20) -> list[dict[str, Any]]:
        """自己的作品（最多 page_size 个，页面默认顺序）。号上没有作品时是 []。
        打开评论管理页，点「选择视频」，读页面自己取的 photoList；不自己发请求。
        comment/home 说号上有作品（有 photo），但找不到「选择视频」、或点了没有 photoList 响应：是错（ChannelsError，
        code 为 None），不当作没有作品；home 里没有 photo 才是 []（页面只提示「暂无作品」、不发 photoList）。"""
        with self._browser() as tab:
            got = self._open(tab, COMMENT_PAGE_URL, [HOME])
            has_works = any(isinstance(b.get("data"), dict) and b["data"].get("photo") for b in got[HOME])
            hits = self._click_capture(tab, VIDEO_BTN_JS, [PHOTOS], PHOTOS_WAIT)
            bodies = self._judge(hits, PHOTOS) if hits else []
            self._check_page(tab)
            if has_works and not bodies:
                raise ChannelsError(NO_PHOTO_LIST_TEXT)
        photos = [map_photo(r) for body in bodies for r in _list_of(body, "photoList") if r.get("photoId")]
        return photos[:page_size]

    # ---- 读评论 ----

    def _read_pages(self, tab: _Tab, first: dict[str, Any], want: str = "") -> list[dict[str, Any]]:
        """first 是已经读到的第一页 commentList，接着把评论区滚到底取下一页，一共最多 comment_pages 页；
        want 不为空时，读到 commentId 是 want 的评论就停。返回读到的一级评论原始数据。"""
        rows = _list_of(first, "list")
        more, pages = _has_more(first), 1
        while more and pages < self.comment_pages and not (want and _raw_by_id(rows, want)):
            bodies = self._judge(tab.page.eval_capture(SCROLL_COMMENTS_JS, [COMMENTS]), COMMENTS)
            if not bodies:
                break                                   # 滚了之后没有新的一页：读到哪算哪
            for body in bodies:
                rows.extend(_list_of(body, "list"))
                more = _has_more(body)
            pages += 1
        return rows

    def list_comments(self, export_id: str) -> list[dict[str, Any]]:
        """一个作品的一级评论（页面默认顺序，最多 comment_pages 页）。
        读完评论页之后在同一页上，对 subCommentCount > 0 的一级评论按列表顺序逐串点「展开」读楼中楼（每个作品最多
        MAX_EXPAND_PER_POST 串、每串最多点 comment_pages 次）：一级评论的 levelTwoComment 是整串楼中楼，读全了（没有更多、
        条数不比 subCommentCount 少）才带 repliesRead；没读全或没点到的，levelTwoComment 是读到的那部分、不带 repliesRead。
        楼中楼开关打开时，一级评论后面再加上楼中楼里别人写的每一条（thread_rows，去重）。
        这个作品出了问题（删了、作品 id 不对、没读到评论响应）只抛 ChannelsError（code 为 None），不影响别的作品；
        被带去登录页、要验证照常抛。"""
        uid = self.finder_username
        self._threads.pop(export_id, None)              # 这个作品上次记下的楼中楼先作废：换成这次读到的
        expanded: dict[str, tuple[list[dict[str, Any]], bool]] = {}     # 根评论 id → (展开取到的楼中楼, 还有没有更多)
        with self._browser() as tab:
            url = COMMENT_PAGE_URL + "?photoId=" + quote(str(export_id), safe="")
            got = self._open(tab, url, [HOME, COMMENTS])
            if not got[COMMENTS]:
                raise ChannelsError(NO_COMMENTS_TEXT)
            roots: list[dict[str, Any]] = []
            seen: set[str] = set()
            for raw in self._read_pages(tab, got[COMMENTS][0]):
                cid = str(raw.get("commentId") if raw.get("commentId") is not None else "")
                if cid and cid not in seen:
                    seen.add(cid)
                    roots.append(raw)
            for raw in roots:
                if reply_count_of(raw.get("subCommentCount")) and len(expanded) < MAX_EXPAND_PER_POST:
                    cid = str(raw["commentId"])
                    expanded[cid] = self._expand(tab, cid)
            self._check_page(tab)
            self._last_ok = self._clock()
        comments: list[dict[str, Any]] = []
        sub_rows: list[dict[str, Any]] = []
        threads: dict[str, tuple[list[dict[str, Any]], bool]] = {}
        for raw in roots:
            comment = map_comment(raw, uid)
            cid, count = comment["commentId"], comment["replyCount"]
            subs: list[dict[str, Any]] = []
            complete = count == 0                       # 没有楼中楼：读全了（空）
            if cid in expanded:
                raw_subs, more = expanded[cid]
                subs = [map_comment(r, uid) for r in raw_subs]
                complete = not more and (count is None or len(subs) >= count)
            comment["levelTwoComment"] = subs
            if cid in expanded or complete:
                threads[cid] = (subs, complete)
            if complete:
                comment["repliesRead"] = True           # 读全了：service 不必再读楼中楼，别人回的照常拟稿、号主回过的认成已回复
            comments.append(comment)
            self._post_of[cid] = export_id
            for s in subs:
                self._post_of[s["commentId"]] = export_id
            if self.reply_sub_comments:
                sub_rows.extend(thread_rows(comment, subs, complete, uid))
        known = {c["commentId"] for c in comments}
        for row in sub_rows:
            if row["commentId"] not in known:
                known.add(row["commentId"])
                comments.append(row)
        self._keep_threads(export_id, threads)
        return comments

    def _expand(self, tab: _Tab, root_id: str, want: str = "") -> tuple[list[dict[str, Any]], bool]:
        """点一级评论 root_id 那串楼中楼的「展开」，读页面自己取的 subCommentList，直到没有更多、或点满 comment_pages 次；
        want 不为空时，取到 commentId 是 want 的楼中楼就停。返回 (取到的楼中楼原始数据, 是否还有没读到的)。
        两次点之间（包括换一串）停 EXPAND_GAP 秒。响应对应的请求体（"post"）里 commentId 不是 root_id、或没有请求体：不信它，
        这串到此为止、算没读全。点不到「展开」、点了没取到下一页、响应回一般错误码：同样到此为止（先看一眼是不是被带去了
        登录页、验证页，是就照实抛）。
        页面刚打开时第一次点不到「展开」：每个页面只补等一轮（EXPAND_FIND_TRIES 次、每次 EXPAND_FIND_STEP 秒），
        这一轮之后还点不到，同一个页面上的后面各串就直接算点不到，不再补等。"""
        button = expand_btn_js(root_id)
        got: list[dict[str, Any]] = []
        for _ in range(self.comment_pages):
            if tab.clicked:
                self._sleep(self._rand(*EXPAND_GAP))
            hits = self._click_capture(tab, button, [SUBS], SUB_WAIT)
            if hits is None and not tab.clicked and not tab.find_waited:
                tab.find_waited = True
                for _ in range(EXPAND_FIND_TRIES):
                    self._sleep(EXPAND_FIND_STEP)       # 页面刚打开，「展开」可能还没画出来
                    hits = self._click_capture(tab, button, [SUBS], SUB_WAIT)
                    if hits is not None:
                        break
            if hits is None:
                self._check_page(tab)
                return got, True                        # 点不到「展开」
            tab.clicked = True
            mine = [r for r in hits if isinstance(r, dict) and _path_of(r.get("url") or "") == SUBS]
            right = [r for r in mine if _post_comment_id(r) == str(root_id)]
            try:
                bodies = self._judge(right, SUBS) if len(right) == len(mine) else []
            except (AuthExpired, RiskControl):
                raise                                   # 是 ChannelsError 的子类：绝不能被下面当成「这串没读全」吞掉
            except ChannelsError:
                bodies = []                             # 一般错误：只是这一串没读全
            if not bodies:                              # 点了没取到下一页，或取到的不是这一串的
                self._check_page(tab)
                return got, True
            more = False
            for body in bodies:
                for row in _list_of(body, "list"):
                    if _raw_by_id(got, str(row.get("commentId"))) is None:
                        got.append(row)
                more = _has_more(body)
            if not more or (want and _raw_by_id(got, want) is not None):
                return got, more
        return got, True

    def _keep_threads(self, export_id: str, threads: dict[str, tuple[list[dict[str, Any]], bool]]) -> None:
        """记下这个作品这次读到的楼中楼（list_replies 用）。所有作品加起来超过 MAX_THREADS 串时，从最早记下的别的作品丢起
        （连同这些作品的评论 → 作品 id 记录）；这个作品这次读到的一串都不丢。"""
        self._threads.pop(export_id, None)
        self._threads[export_id] = threads                  # 放到最后：最新
        total = sum(len(t) for t in self._threads.values())
        for old in [k for k in self._threads if k != export_id]:
            if total <= MAX_THREADS:
                break
            total -= len(self._threads.pop(old))
            for cid in [c for c, post in self._post_of.items() if post == old]:
                del self._post_of[cid]

    def list_replies(self, cid: str, reply_count: int) -> list[dict[str, Any]]:
        """一条一级评论下面的楼中楼。先用 list_comments 读到的（不打开新页面）；那次没点到的，打开它所在作品的评论管理页，
        找到这条评论（最多 comment_pages 页）单独点开读，结果记下来。没读全抛 IncompleteReplies（带着读到的那部分）；
        完全没读过、页面上也找不到抛 IncompleteReplies（replies 是 []）。"""
        cid = str(cid)
        thread = next((t[cid] for t in self._threads.values() if cid in t), None)
        if thread is None:
            post = self._post_of.get(cid)
            if not post:
                raise IncompleteReplies(UNREAD_TEXT, replies=[])
            thread = self._read_thread(post, cid)
        subs, complete = thread
        if not complete:
            raise IncompleteReplies(f"只读到 {len(subs)} 条回复，楼中楼没读全", replies=subs)
        if len(subs) < reply_count:
            raise IncompleteReplies(f"只读到 {len(subs)} 条回复，回复数是 {reply_count}，没读全", replies=subs)
        return [dict(s) for s in subs]

    def _read_thread(self, post: str, cid: str) -> tuple[list[dict[str, Any]], bool]:
        """打开作品 post 的评论管理页，找到一级评论 cid，单独点开读它的楼中楼，记进 _threads。"""
        uid = self.finder_username
        with self._browser() as tab:
            url = COMMENT_PAGE_URL + "?photoId=" + quote(str(post), safe="")
            got = self._open(tab, url, [HOME, COMMENTS])
            if not got[COMMENTS]:
                raise ChannelsError(NO_COMMENTS_TEXT)
            raw = _raw_by_id(self._read_pages(tab, got[COMMENTS][0], want=cid), cid)
            if raw is None:
                self._check_page(tab)
                raise IncompleteReplies(UNREAD_TEXT, replies=[])
            count = reply_count_of(raw.get("subCommentCount"))
            raw_subs, more = ([], False) if count == 0 else self._expand(tab, cid)
            self._check_page(tab)
            self._last_ok = self._clock()
        subs = [map_comment(r, uid) for r in raw_subs]
        thread = (subs, not more and (count is None or len(subs) >= count))
        threads = self._threads.pop(post, {})
        threads[cid] = thread
        self._keep_threads(post, threads)
        self._post_of[cid] = post
        for s in subs:
            self._post_of[s["commentId"]] = post
        return thread

    # ---- 写：回复一级评论和楼中楼 ----

    def reply(self, export_id: str, comment: dict[str, Any], content: str, *, person_checked: bool = False) -> None:
        """在评论管理页上回复一条评论。不抛错＝确认发出了（回读时在这条评论那串楼中楼里看到了新回复：评论管理页或公开作品页）。
        comment 的 rootCommentId 不为空就是楼中楼那一行：在它的根评论那串楼中楼里找它、回它、回读（不看楼中楼开关）。

        还没点「确认」就出错：明确没发出——一般错误、浏览器忙带 code=NOT_SENT；登录失效（AuthExpired）、
        要验证（RiskControl）照原样抛；号主回过（AlreadyReplied）、楼中楼读不全（RepliesUnreadable）也是 NOT_SENT。
        点了「确认」之后（tab.pressed_send 为真）：平台明确拒收（119120 的 RiskControl、带平台错误码的 ChannelsError）算没发出；
        其余一切不确定（没等到回应、回应看不懂、登录失效、回读没看到、回读出任何错、浏览器出错）都是 NeedsManualCheck，
        不自动重发。
        发送前先在公开作品页复查（_check_public），再在评论管理页复查（_check_thread／_check_sub_thread）。
        person_checked：只在人工发送、使用者到快手里看过并确认号主没回过时为真——楼中楼读不全也照发；
        读到号主回过的照样不发。"""
        text = reply_text(content)                              # 第 1 步：不打开页面
        cid = str(comment.get("commentId") or "")
        if not cid:
            raise ChannelsError(NO_ID_TEXT, code=NOT_SENT)
        root = str(comment.get("rootCommentId") or "")
        export_id = str(export_id)
        with self._browser(sending=True) as tab:
            try:
                self._prepare_reply(tab, export_id, cid, root, text, person_checked,        # 第 2–4 步
                                    str(comment.get("commentNickname") or ""))
            except (AuthExpired, RiskControl, NeedsManualCheck):
                raise                           # 还没点「确认」：没发出，引擎照登录失效／要验证处理，之后再发
            except ChannelsError as e:
                if e.code is None:              # 读页面的一般错误（没读到评论、错误码……）：明确没发出
                    raise ChannelsError(f"{e}；回复没有发出", code=NOT_SENT) from e
                raise
            new_id = self._press_send(tab, cid, text)           # 第 5–6 步
            self._confirm_reply(tab, export_id, root or cid, new_id, text)   # 第 7 步：在根评论那串楼中楼里找

    def _find_root(self, tab: _Tab, export_id: str, root_id: str) -> dict[str, Any] | None:
        """打开这个作品的评论管理页，在页面自己取的 commentList 里找一级评论 root_id（原始数据）；没找到就把评论区滚到底
        让页面取下一页，一共最多 comment_pages 页。打开后没有评论响应 → ChannelsError（code 为 None，由调用方定性）。"""
        got = self._open(tab, COMMENT_PAGE_URL + "?photoId=" + quote(str(export_id), safe=""), [HOME, COMMENTS])
        if not got[COMMENTS]:
            raise ChannelsError(NO_COMMENTS_TEXT)
        raw = _raw_by_id(self._read_pages(tab, got[COMMENTS][0], want=root_id), root_id)
        if raw is None:
            self._check_page(tab)               # 滚动中途被带去登录页／验证页：照实报
        return raw

    def _prepare_reply(self, tab: _Tab, export_id: str, cid: str, root: str, text: str, person_checked: bool,
                       nickname: str) -> None:
        """第 2–4 步：先在公开作品页复查号主回过没有，再打开这条评论、发送前复查、点「回复」并输入、点「确认」前核对。
        root 不为空：回的是楼中楼 cid，root 是它的根评论——找到 root，把这串读全了再复查。"""
        self._check_public(tab, export_id, cid, root, person_checked)   # 第 2 步之前：公开作品页（最后停在评论管理页上输入）
        root_raw = self._find_root(tab, export_id, root or cid)         # 第 2 步
        if root_raw is None:
            raise ChannelsError(NOT_FOUND_TEXT, code=NOT_SENT)
        if not self._uid:
            raise ChannelsError(NO_ACCOUNT_TEXT, code=NOT_SENT)         # 不知道自己是谁就分不出号主回过没有
        self._last_ok = self._clock()
        if root:
            self._check_sub_thread(tab, root_raw, cid, person_checked)  # 第 3 步（楼中楼）
        if not self._wait_for(tab, present_js(comment_el_js(cid))):
            raise ChannelsError(NOT_FOUND_TEXT, code=NOT_SENT)          # 数据里有，页面上没画出来
        if not root:
            self._check_thread(tab, root_raw, person_checked)           # 第 3 步（一级评论）
        self._type_reply(tab, cid, text, nickname)                      # 第 4 步

    def _whole_thread(self, tab: _Tab, root_raw: dict[str, Any]) -> tuple[list[dict[str, Any]], bool, int | None]:
        """点根评论的「展开」把这串楼中楼读到底（或点满 comment_pages 次）。返回 (楼中楼原始数据, 读全没有, 回复数)。
        读全的条件比同步时严：没有更多、回复数读得懂、读到的不比回复数少。回复数是 0 不用点。"""
        count = reply_count_of(root_raw.get("subCommentCount"))
        if count == 0:
            return [], True, 0
        got, more = self._expand(tab, str(root_raw.get("commentId")))
        return got, (not more and count is not None and len(got) >= count), count

    def _check_thread(self, tab: _Tab, root_raw: dict[str, Any], person_checked: bool) -> None:
        """第 3 步（一级评论）：这串楼中楼里有号主写的任何一条 → AlreadyReplied；没读全又没看到号主 → 没有 person_checked
        时 RepliesUnreadable。"""
        got, complete, count = self._whole_thread(tab, root_raw)
        if any(map_comment(r, self._uid)["isAuthor"] for r in got):
            raise AlreadyReplied(OWNER_REPLIED_TEXT, code=NOT_SENT)
        if not complete and not person_checked:
            raise RepliesUnreadable(replied_unread_text(_unread_why(len(got), count)), code=NOT_SENT)

    def _check_sub_thread(self, tab: _Tab, root_raw: dict[str, Any], cid: str, person_checked: bool) -> None:
        """第 3 步（楼中楼）：先把根评论那串楼中楼读全（看到这一条也不停：号主回它的那条可能在后面几页），再复查。
        - 这串里没有这一条 → 没找到（NOT_SENT）；
        - 号主写的、回的正是这一条（targetCommentId 是它）的 → AlreadyReplied；号主回根评论、回别的楼中楼的不算；
        - 没读全又没看到号主回它 → 没有 person_checked 时 RepliesUnreadable。"""
        got, complete, count = self._whole_thread(tab, root_raw)
        if _raw_by_id(got, cid) is None:
            raise ChannelsError(NOT_FOUND_TEXT, code=NOT_SENT)
        for row in (map_comment(r, self._uid) for r in got):
            if row["isAuthor"] and row["targetCommentId"] == cid:
                raise AlreadyReplied(OWNER_REPLIED_TEXT, code=NOT_SENT)
        if not complete and not person_checked:
            raise RepliesUnreadable(replied_unread_text(_unread_why(len(got), count)), code=NOT_SENT)

    def _check_public(self, tab: _Tab, export_id: str, cid: str, root: str, person_checked: bool) -> None:
        """发送前在公开作品页复查（评论管理页不算号主自己写的楼中楼：号主在快手里回过、上次其实已经发出都看不到）。
        把这条评论（回楼中楼时是它的根评论）下面的楼中楼读到底（_read_public_thread，最多 PRECHECK_BUDGET 秒），然后：
        - 回一级评论：有号主（作品作者的公开 id）写的任何一条 → AlreadyReplied，不看内容、时间；
        - 回楼中楼 cid：号主写的、回给 cid 的作者（replyTo）、不早于 cid 的（时间读不到当成不早于）→ AlreadyReplied；
          cid 之后号主还有别的楼中楼（replyTo 不是 cid 的作者、读不到）→ 算读不到（PUBLIC_NO_REPLY_TO）：回楼中楼时
          replyTo 填的是谁还没有真页面样本，宁可转人工。
        - 读不到（找不到这条评论、读不到作品作者、页面出错）、没读全、回楼中楼时找不到 cid → 没有 person_checked 时
          RepliesUnreadable。person_checked 只顶替「读不全」，读到号主回过照样不发（页面中途出错前读到的也算）。
        停在登录页（AuthExpired）、验证页（RiskControl）照实抛；浏览器已经没了（不是 CdpError 的 BrowserError）也往外抛，
        由 _browser 当成没发出。"""
        owner, rows, why = self._read_public_thread(tab, export_id, root or cid, self._clock() + PRECHECK_BUDGET)
        mine = [r for r in rows if owner and str(r.get("authorId") or "") == owner]
        if not root:
            if mine:
                raise AlreadyReplied(OWNER_REPLIED_TEXT, code=NOT_SENT)
        else:
            target = next((r for r in rows if str(r.get("commentId") or "") == cid), None)
            if target is None:
                why = why or PUBLIC_NO_TARGET
            else:
                to = str(target.get("authorId") or "")
                later = [r for r in mine if _not_before(r.get("timestamp"), target.get("timestamp"))]
                if to and any(str(r.get("replyTo") or "") == to for r in later):
                    raise AlreadyReplied(OWNER_REPLIED_TEXT, code=NOT_SENT)
                if later:
                    why = why or PUBLIC_NO_REPLY_TO
        if why and not person_checked:
            raise RepliesUnreadable(public_unread_text(why), code=NOT_SENT)

    def _read_public_thread(self, tab: _Tab, export_id: str, root_id: str,
                            deadline: float) -> tuple[str, list[dict[str, Any]], str]:
        """打开作品的公开页，把一级评论 root_id 下面的楼中楼读到底。返回 (作品作者的公开 id, 读到的楼中楼, 没读全的原因)。
        楼中楼按 commentId 累积：页面换页显示、重新画过，先前读到的（包括号主那条）也不丢；结束前再读一次补上慢画出来的。
        原因是空字符串＝读全了：每次点「查看更多回复」都画出了新的，最后按钮没有了，而且读到了楼中楼、或者页面说它没有
        楼中楼（hasSubComments 是 false）。点了却没画出新的（请求慢、失败、最后一批是空的）一律算没读全，不看按钮还在不在。
        一共最多点 comment_pages 次；到了 deadline 就不再点。停在登录页、验证页照实抛；中途出 CdpError 返回已经读到的，
        原因记成「作品页出错」。"""
        owner, seen = "", {}
        try:
            if not self._open_public(tab, export_id, root_id, deadline):
                return "", [], PUBLIC_NO_ROOT
            owner = self._public_owner(tab, root_id)
            if not owner:
                return "", [], PUBLIC_NO_OWNER
            rows = self._public_rows(tab, root_id)
            _gather(seen, rows)
            stuck = False
            for _ in range(self.comment_pages):
                if self._left(deadline) <= 0:
                    break                               # 到上限了：不再点
                more = self._more_public(tab, root_id, rows, deadline)
                if more is None:
                    break                               # 点不到：没有「查看更多回复」了，或者一直被挡住（下面看按钮还在不在）
                rows = more
                if not _gather(seen, more):
                    stuck = True                        # 点了，等满了也没画出新的：不再点，也不算读全
                    break
            _gather(seen, self._public_rows(tab, root_id))
            got = list(seen.values())
            if stuck:
                return owner, got, PUBLIC_STUCK.format(n=len(got))
            if tab.page.evaluate(present_js(public_more_btn_js(root_id))) is True:
                return owner, got, PUBLIC_PARTIAL.format(n=len(got))
            if not got and tab.page.evaluate(public_has_subs_js(root_id)) is not False:
                return owner, got, PUBLIC_NONE_READ
            return owner, got, ""
        except CdpError as e:
            return owner, list(seen.values()), PUBLIC_ERROR.format(name=type(e).__name__)

    def _wait_for(self, tab: _Tab, expr: str, limit: float = READY_WAIT) -> bool:
        """每 POLL_STEP 秒求值一次 expr，等它是 true，最多 limit 秒（默认 READY_WAIT；按次数算，不看时钟）。"""
        tries = int(limit / POLL_STEP)
        for i in range(tries + 1):
            if tab.page.evaluate(expr) is True:
                return True
            if i < tries:
                self._sleep(POLL_STEP)
        return False

    def _type_reply(self, tab: _Tab, cid: str, text: str, nickname: str) -> None:
        """第 4 步：点这条评论自己的「回复」→ 等它的回复框出来 → 核对回复对象 → 点回复框 → 插入文字 → 核对回复框里的字 →
        等「确认」可点 → 等「确认」没被遮罩盖住、没被挡（这里会等，最长 READY_CLICK_WAIT 秒）→ 最后核对一次
        （页面上看得见的回复框只有这一个、回复对象还是这条）。最后核对在最后一次等待之后、紧挨着 _press_send，
        它和按下之间不再有任何等待。哪一步不成都是没发出（code=NOT_SENT）。绝不按回车（快手的输入框按回车会直接发出去）。"""
        button = reply_btn_js(cid)
        self._wait_for(tab, present_js(button))         # 评论响应到了，页面画出来还要一会儿
        if not self._click(tab, button):
            raise ChannelsError(NO_REPLY_BUTTON_TEXT, code=NOT_SENT)
        if not self._wait_for(tab, present_js(input_js(cid))):
            raise ChannelsError(NO_INPUT_TEXT, code=NOT_SENT)
        # 点偏了（点到别的评论的「回复」）、回复状态被换掉了：回复框的回复对象就不是这条评论
        target = tab.page.evaluate(input_target_js(cid))
        placeholder = tab.page.evaluate(input_placeholder_js(cid))
        if target != cid or not isinstance(placeholder, str) or placeholder.strip() != f"回复 {nickname}：".strip():
            raise ChannelsError(WRONG_TARGET_TEXT, code=NOT_SENT)
        if not self._click(tab, input_js(cid)):
            raise ChannelsError(NO_INPUT_TEXT, code=NOT_SENT)
        tab.page.insert_text(text)
        # 回复框里原来有字（草稿）、字没插全、被页面改写了：发出去的就不是这份
        shown = tab.page.evaluate(input_text_js(cid))
        if not isinstance(shown, str) or shown.replace("\xa0", " ").strip() != text:
            raise ChannelsError(INPUT_MISMATCH_TEXT, code=NOT_SENT)
        if not self._wait_for(tab, send_ready_js(cid)):
            raise ChannelsError(SEND_NOT_READY_TEXT, code=NOT_SENT)
        self._hide_feedback(tab)                                # 满意度问卷卡片固定在右下角，会挡住「确认」
        if not self._ready_to_click(tab, send_btn_js(cid)):     # 遮罩期间页面在重取数据、重渲染，回复框可能变：等完再做最后核对
            raise self._blocked_error(tab, send_btn_js(cid))
        if tab.page.evaluate(visible_inputs_js()) != 1 or tab.page.evaluate(input_target_js(cid)) != cid:
            raise ChannelsError(WRONG_TARGET_TEXT, code=NOT_SENT)

    def _press_send(self, tab: _Tab, cid: str, text: str) -> str:
        """第 5–6 步：点「确认」并记页面自己的 comment/add 响应，返回新评论 id。
        紧挨着 _type_reply 的最后核对，所以这里的就绪检查只求值一次、不等（wait=False）：不是 ok 就没发出。
        click_capture 返回 None＝按钮没了、没点 → 没发出（NOT_SENT）。点的过程中浏览器出错、响应等不到或看不懂 →
        NeedsManualCheck；平台明确拒收 → RiskControl／带平台错误码的 ChannelsError。"""
        button = send_btn_js(cid)
        if not self._ready_to_click(tab, button, wait=False):   # 被遮罩盖着、中心点被挡、找不到：什么都没点，pressed_send 还没置位
            raise self._blocked_error(tab, button)
        tab.pressed_send = True                 # 从这里起，浏览器出错就不知道点下去没有
        tab.pressed_at, tab.pressed_wall = self._clock(), self._now()
        try:
            hits = tab.page.click_capture(button, [ADD], ADD_WAIT)
        except BrowserError as e:
            raise NeedsManualCheck(NO_RESPONSE_TEXT) from e
        if hits is None:
            tab.pressed_send = False            # 按钮没了：确实没点下去，之后浏览器出错也还是「没发出」
            raise ChannelsError(SEND_GONE_TEXT, code=NOT_SENT)
        try:
            return self._judge_add(tab, hits, cid, text)
        except (RiskControl, NeedsManualCheck):
            raise
        except ChannelsError as e:
            if e.code is not None:              # 平台带错误码拒收：没发出
                raise
            raise NeedsManualCheck(NO_RESPONSE_TEXT) from e
        except Exception as e:  # noqa: BLE001 —— 点了「确认」之后，意料之外的错也只能算「没等到回应」，绝不能变成可重发
            raise NeedsManualCheck(NO_RESPONSE_TEXT) from e

    def _judge_add(self, tab: _Tab, hits: list[dict[str, Any]], cid: str, text: str) -> str:
        """判断 comment/add 响应（第 6 步），返回新评论 id（data.commentId）。cid：回的那条评论；text：要发的文字。
        点了「确认」之后到这里，所有「不对劲」都只能是 NeedsManualCheck（结果不明），不能是 NOT_SENT。"""
        here = str(tab.page.url() or "")
        if _is_login_url(here):
            raise NeedsManualCheck(NO_RESPONSE_TEXT)            # 点了之后页面被带到登录页：结果不明
        posts = [h for h in hits if isinstance(h, dict) and _path_of(h.get("url") or "") == ADD
                 and str(h.get("text") or "").strip()]
        if not posts:
            raise NeedsManualCheck(NO_RESPONSE_TEXT)            # 没等到，或等到了但没有内容
        status = posts[0].get("status")
        if isinstance(status, int) and status >= 500:
            raise NeedsManualCheck(NO_RESPONSE_TEXT)            # 5xx：不管 body 里写的是什么，都不能当「平台拒收、没发出」
        try:
            body = json.loads(str(posts[0]["text"]))
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise NeedsManualCheck(NO_RESPONSE_TEXT)            # 回的不是 JSON（含验证页）：结果不明；下次打开页面时点击前检查会抛 RiskControl
        result = body.get("result")
        if isinstance(result, bool) or not isinstance(result, int):
            raise NeedsManualCheck(NO_RESPONSE_TEXT)            # 没有 result、result 不是数字：看不懂
        if result in LOGIN_RESULTS:
            raise NeedsManualCheck(NO_RESPONSE_TEXT)            # 点了之后才失效：当结果不明，不能抛 AuthExpired
        if result == ABNORMAL_RESULT:
            raise RiskControl(ABNORMAL_TEXT, code=ABNORMAL_RESULT)
        if result != 1:
            message = str(body.get("message") or "").strip()[:100]
            raise ChannelsError(f"快手没有接受这条回复（{result}）：{message}", code=result)
        data = body.get("data")
        request = _request_of(posts[0])
        new_id = data.get("commentId") if isinstance(data, dict) else None
        if isinstance(new_id, bool) or new_id in (None, "", 0, "0") or not isinstance(new_id, (int, str)):
            # 说成功了但没给 id：没法核对。日志只记字段名和类型，不记任何值
            log.info("快手 comment/add 成功但没给新回复 id：data 类型=%s，data 字段和值类型=%s，请求体字段=%s",
                     type(data).__name__,
                     {k: type(v).__name__ for k, v in data.items()} if isinstance(data, dict) else None,
                     sorted(request) if request is not None else None)
            raise NeedsManualCheck(_no_id_text(data))
        if request is not None:
            if "replyToCommentId" in request and str(request["replyToCommentId"]) != cid:
                raise NeedsManualCheck(ADD_WRONG_TARGET_TEXT)   # 发出去的回复对象不是这条评论
            if "content" in request and not _same_text(request["content"], text):
                raise NeedsManualCheck(ADD_WRONG_CONTENT_TEXT)  # 发出去的内容不是这份稿子
            if "replyToCommentId" not in request or "content" not in request:
                log.info("快手 comment/add 请求体缺 replyToCommentId 或 content，没法核对：请求体字段=%s", sorted(request))
        return str(new_id).strip()

    def _confirm_reply(self, tab: _Tab, export_id: str, root_id: str, new_id: str, text: str) -> None:
        """第 7 步：回读核对（root_id：回的那条评论；回的是楼中楼时是它的根评论；text：发出去的文字）。
        从按下算起第 READBACK_TIMES 秒各看一次：第一次先看评论管理页、没看到再看公开作品页，之后只看公开页；开始一次之前
        已经超过 READBACK_BUDGET 就不再开新的一次；正在做的公开页那一步到 READBACK_DEADLINE 也停下（评论管理页那一步拖过了
        截止时间，这次就不再开公开页）。看到就返回。
        都没看到 → NeedsManualCheck：回复可能已经发出，不能让它变成可以重发。登录失效、要验证、浏览器已经被关掉 → 马上
        NeedsManualCheck，不再试；其他错（页面返回错误、页面没给评论……）只算这一次没看到，记一行日志，接着下一次。"""
        start = tab.pressed_at if tab.pressed_at is not None else self._clock()
        deadline = start + READBACK_DEADLINE
        errors: list[Exception] = []

        def look(attempt: int, check: Callable[[], bool]) -> bool:
            try:
                return check()
            except (AuthExpired, RiskControl) as e:
                raise NeedsManualCheck(UNCONFIRMED_TEXT) from e
            except Exception as e:  # noqa: BLE001 —— 见上：只算这一次没看到
                if isinstance(e, BrowserError) and not isinstance(e, CdpError):
                    # 超时、断线、标签页没了：浏览器池已经把浏览器关掉，后面几次只会马上失败，不再占着这个号等
                    raise NeedsManualCheck(UNCONFIRMED_TEXT) from e
                log.info("快手回读第 %d 次没看成：%s：%s", attempt, type(e).__name__, str(e)[:80])
                errors.append(e)
                return False

        for i, at in enumerate(READBACK_TIMES):
            elapsed = self._clock() - start
            if elapsed > READBACK_BUDGET:
                break
            if at > elapsed:
                self._sleep(at - elapsed)
            if i == 0 and look(1, lambda: self._seen_on_readback(tab, export_id, root_id, new_id)):
                return
            if self._clock() >= deadline:
                break                                   # 评论管理页那一步拖到了截止时间：不再开公开页
            if look(i + 1, lambda: self._seen_on_public(tab, export_id, root_id, new_id, text, deadline)):
                return
        if errors:
            raise NeedsManualCheck(UNCONFIRMED_TEXT) from errors[-1]
        raise NeedsManualCheck(UNCONFIRMED_TEXT)

    def _seen_on_readback(self, tab: _Tab, export_id: str, root_id: str, new_id: str) -> bool:
        """重新打开这个作品的评论管理页，找到根评论，点它的「展开」在那串楼中楼里找新 id。"""
        if self._find_root(tab, export_id, root_id) is None:
            return False
        got, _ = self._expand(tab, root_id, want=new_id)
        return _raw_by_id(got, new_id) is not None

    def _seen_on_public(self, tab: _Tab, export_id: str, root_id: str, new_id: str, text: str,
                        deadline: float | None = None) -> bool:
        """打开作品的公开页（照 _space_out 停够间隔），等一级评论 root_id 画出来，读作品作者的公开 id 和已经画出来的楼中楼；
        没认到就点它的「查看更多回复」，等页面把下一批楼中楼画出来（最多 SUB_WAIT 秒）再认；一共最多点 comment_pages 次，
        「查看更多回复」没有了（没有楼中楼、读完了）就停。停在登录页、验证页照实抛。
        deadline（clock 时刻）：到了就不再开页面、不再点，每段等待也不超过它（只认已经画出来的）；None 是不限。"""
        if not self._open_public(tab, export_id, root_id, deadline):
            return False                                # 不开了（到截止时间），或公开页上没有这条一级评论
        owner = self._public_owner(tab, root_id)

        def found(rows: list[dict[str, Any]]) -> bool:
            for r in rows:
                if r.get("commentId") == new_id:
                    return True
                if self._owner_wrote_it(r, owner, text, tab.pressed_wall):
                    log.info("快手公开页按作者＋内容＋时间认到新回复：comment/add 给的 id %s，公开页上的 id %s",
                             new_id, r.get("commentId"))
                    return True
            return False

        rows = self._public_rows(tab, root_id)
        for _ in range(self.comment_pages):
            if found(rows):
                return True
            if self._left(deadline) <= 0:
                return False                            # 到截止时间了：不再点
            more = self._more_public(tab, root_id, rows, deadline)
            if more is None:
                return False                            # 没有「查看更多回复」：没有楼中楼，或已经读完
            rows = more
        return found(rows)

    def _left(self, deadline: float | None) -> float:
        """离截止时刻（clock 时刻）还有几秒；None 是不限。"""
        return float("inf") if deadline is None else deadline - self._clock()

    def _open_public(self, tab: _Tab, export_id: str, root_id: str, deadline: float | None) -> bool:
        """照 _space_out 停够间隔，打开作品的公开页，等一级评论 root_id 画出来（每段等待都不超过 deadline）。
        画出来了是 True；停够间隔就到截止时间（不开了）、没画出来（不在第一屏也算，不滚动）是 False。停在登录页、验证页照实抛。"""
        if not self._space_out(deadline):
            return False                                # 停够页面间隔就到截止时间了：不停、不开了
        tab.new_page()
        try:
            tab.page.capture(PHOTO_URL + quote(str(export_id), safe=""), [GRAPHQL],
                             min(PUBLIC_OPEN_WAIT, self._left(deadline)))
        finally:
            self._opened_at = self._clock()
        self._check_page(tab)
        if not self._wait_for(tab, present_js(public_item_js(root_id)),
                              min(PUBLIC_FIND_WAIT, max(0.0, self._left(deadline)))):
            self._check_page(tab)
            return False
        return True

    def _public_owner(self, tab: _Tab, root_id: str) -> str:
        """公开页上这条一级评论组件里的作品作者（号主）公开 id；读不到是空字符串。"""
        owner = tab.page.evaluate(public_author_js(root_id))
        return owner.strip() if isinstance(owner, str) else ""

    def _more_public(self, tab: _Tab, root_id: str, rows: list[dict[str, Any]],
                     deadline: float | None) -> list[dict[str, Any]] | None:
        """点这条一级评论的「查看更多回复」，等页面把下一批楼中楼画出来（最多 SUB_WAIT 秒，不超过 deadline）。
        点不到（没有了、一直被挡住）是 None，停在登录页、验证页照实抛；点到了返回点完后读到的楼中楼（等满了还没画出来就没变多）。"""
        if not self._click(tab, public_more_btn_js(root_id), min(READY_CLICK_WAIT, self._left(deadline))):
            self._check_page(tab)
            return None
        before = len(rows)
        tries = int(min(SUB_WAIT, max(0.0, self._left(deadline))) / POLL_STEP)
        for i in range(tries + 1):
            rows = self._public_rows(tab, root_id)
            if len(rows) > before:
                break                                   # 这一批画出来了
            if i < tries:
                self._sleep(POLL_STEP)
        return rows

    def _public_rows(self, tab: _Tab, root_id: str) -> list[dict[str, Any]]:
        """公开页上这条一级评论里已经画出来的楼中楼（public_subs_js 的结果）；读不到、看不懂是 []。"""
        value = tab.page.evaluate(public_subs_js(root_id))
        try:
            rows = json.loads(value) if isinstance(value, str) else []
        except ValueError:
            return []
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    @staticmethod
    def _owner_wrote_it(row: dict[str, Any], owner: str, text: str, pressed_wall: float | None) -> bool:
        """公开页上的一条楼中楼是不是刚才发的：作者是作品作者（号主）、内容和稿子一样、时间不早于按下时刻减 PUBLIC_TIME_SKEW。"""
        ts = row.get("timestamp")
        if not owner or pressed_wall is None or isinstance(ts, bool) or not isinstance(ts, (int, float)):
            return False
        return (str(row.get("authorId") or "") == owner and _same_text(row.get("content"), text)
                and ts / 1000 >= pressed_wall - PUBLIC_TIME_SKEW)
