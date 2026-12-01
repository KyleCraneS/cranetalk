"""本机采样命令：sph-reply platform-probe <平台> [--out tests/fixtures/platforms] [--headed] [--reuse] [--timeout 600]

用真号扫码登录（BrowserLoginDriver，和服务器上一样严格：拿到自己的 uid 才算成功），然后只读地请求：
作品列表一页、最多 3 个作品的评论第一页（有楼中楼的再拿一次楼中楼第一页；小红书、快手只读页面自己发出的请求的
响应，小红书不采楼中楼），响应去敏（sanitize）后存成测试样本
<out>/<平台>-posts.json、<平台>-comments.json，给 –10 写读评论客户端用。

- 浏览器：自己的资料夹根 data/probe-browser（不和运行中的服务抢 data/browser 的锁）。默认无头；--headed 开窗口，
  平台要求滑块之类时可以在窗口里自己操作。采样完关掉浏览器。
- 二维码存成 data/probe/<平台>-qr.png 并用系统看图打开（换了二维码就覆盖并再打开一次）；终端打印状态。
  要短信验证码时在终端输入（可见输入，可以粘贴）。
- 会话（cookie、资料夹名、uid）用 [secrets] key_file 的密钥加密存 data/probe/<平台>.session；--reuse 直接用它重新采样，
  不用再扫码。data/ 不进发布包。
- 只读：每个请求都要在 READ_ONLY 白名单里（方法＋路径），不在名单里的直接拒绝。不调用任何写接口。
- 去敏：sanitize，白名单思路——采样只要字段名、类型、结构，值一律替换，只有 id 类键（留形状）、结构键下的小写枚举值、
  合理范围内的计数／时间戳／状态码原样；规则写在 sanitize 上面的注释和样本文件的 note（SAMPLE_NOTE）里。
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import os
import re
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlencode, urlsplit

PROBE_PLATFORMS = ("douyin", "kuaishou", "xiaohongshu", "bilibili", "heybox")
DEFAULT_OUT = "tests/fixtures/platforms"
PROBE_DIR = "data/probe"
PROBE_PROFILE_ROOT = "data/probe-browser"
MAX_POSTS = 3

# ---------------------------------------------------------------- 去敏

# 白名单思路（控制者裁决，第 2、3 轮）：采样只需要字段名、类型、结构，真实值对我们没用，所以宁可全替换，
# 不按键名猜哪些是个人信息。只有下面这几种值原样（或只留形状）：
# - 不透明 id 类键（id、*_id、*Id、*ID、uid、sec_uid、cid、token、xsec_token、*cursor、pcursorV2）下的字符串：
#   保留长度和字符类别；但键名里有使用者自己取的账号名的词（_SELF_NAMED，例如 unique_id、red_id、kwaiId）一律当文字；
# - 写死的结构键（_STRUCT_KEYS，都是平台的枚举／类型字段）下 ≤16 字、只含小写字母数字下划线的值（纯数字只放行 6 位以内）；
# - 计数（正面清单，< 10^9）、时间戳（10^9–2×10^12）、状态码（|值| < 10^7）、结构键下的枚举数字（|值| < 10^6）；
# - 布尔、null。
# 键名含 birth／born 的（生日）一律当文字，数字也换。
# 其余字符串一律 <text len=N>（网址 <url>），其余数字换成同位数的 1…1。含 8 位以上连续数字的键名换成 <key len=N>。

# 不透明 id 类键：字符串只留长度和字符类别（翻页、找楼层、认号主自己要看 id 的样子）
_ID_KEYS = {"id", "uid", "sec_uid", "cid", "token", "xsec_token", "pcursor_v2",
            # 小黑盒：评论、帖子、用户、回复对象的 id 和翻页游标（键名不带下划线）
            "commentid", "linkid", "userid", "replyid", "replyuserid", "lastval"}
# 使用者自己取的账号名、联系方式（抖音号 unique_id、小红书号 red_id、快手号 kwaiId、short_id……）：键名（转小写）
# 含这些词就当文字，形状也不留。前一组按子串查；后一组太短，容易误伤（shared、hotel），只按拆开的词或开头查。
_SELF_NAMED = ("nick", "name", "wechat", "weixin", "wx", "qq", "email", "mail", "phone", "mobile", "unique", "kwai",
               "account", "alias", "handle")
_SELF_NAMED_WORDS = ("red", "tel", "short")
# 结构键：都是平台返回的枚举／类型字段（不是人写的内容），每个都要说得出它是枚举：
#   type／status：通用的类型、状态；media_type、aweme_type：抖音作品类型；note_type：小红书笔记类型（normal／video）；
#   content_type、comment_type、label_type：内容／评论／标签的类型；level：抖音评论的层级（1 一级、2 楼中楼）
#   link_type：小黑盒帖子类型；hide_comment：小黑盒帖子关没关评论（0／1）
_STRUCT_KEYS = {"type", "status", "media_type", "aweme_type", "note_type", "content_type", "comment_type", "level",
                "label_type", "link_type", "hide_comment"}
_STRUCT_VALUE = re.compile(r"[a-z0-9_]{1,16}")
_STRUCT_MAX_DIGITS = 6
# 状态码键（「code」只认这几个确切的键名，不认 postal_code、zip_code、verify_code、invite_code 这种）
_STATUS_KEYS = {"code", "status_code", "error_code", "err_code", "errcode", "err_no", "errno", "result", "ret",
                "result_code", "ret_code", "success"}
# 计数键：正面清单。键名（转小写、去掉分隔符）以 count／cnt／num／total 结尾，而且含下面的计数词之一；
# 其余以 num 结尾的（qqnum、wxnum、telnum、kwai_num、order_num、serial_num……）不算计数
_COUNT_ENDINGS = ("count", "cnt", "num", "total")
_COUNT_WORDS = ("digg", "like", "comment", "reply", "subcomment", "share", "collect", "favorite", "fav", "play", "view",
                "read", "fans", "follower", "following", "follow", "total", "page", "size", "item", "photo", "note",
                "work", "video", "post", "aweme", "interact")
_NOT_COUNT = ("qq", "wechat", "weixin", "wx", "phone", "mobile", "tel", "card", "bank", "account", "zip", "postal",
              "verify", "invite", "passport", "license")      # 双保险：含这些就算有计数词也不算
# 上面的规则认不出来、但确实是计数的键（小黑盒：楼中楼数、转发数、点赞数、评论总页数）
_COUNT_KEYS = {"child_num", "forward_num", "up", "total_page"}

_PHONE = re.compile(r"(?:0086|86)?1[3-9]\d{9}")
_PHONE_SEPARATORS = re.compile(r"[\s\-._+()（）]")
_URL = re.compile(r"(?i)^\s*(https?:)?//")
_SHAPE_KEEP = set("-_.=/+@:~")       # id 里常见的标点照留；其余（非 ASCII、少见标点、空格、表情）换成 x


def _snake(key: Any) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(key)).lower()


def _key_class(key: Any) -> str:
    """text／struct／id／status／count／time／other。键名本身不是字符串（例如数字）时是 other。
    顺序：生日 → 结构键 → 使用者自取的账号名 → 不透明 id → 状态 → 计数 → 时间。"""
    if not isinstance(key, str) or not key:
        return "other"
    k = _snake(key)
    low = key.lower()
    flat = re.sub(r"[^a-z0-9]", "", low)
    tokens = {t for t in re.split(r"[^a-z0-9]+", k) if t}
    if "birth" in low or "born" in low:
        return "text"
    if k in _STRUCT_KEYS:
        return "struct"
    if any(w in low for w in _SELF_NAMED) or any(w in tokens or flat.startswith(w) for w in _SELF_NAMED_WORDS):
        return "text"
    if key.endswith(("_id", "Id", "ID")) or k in _ID_KEYS or k.endswith("cursor"):
        return "id"
    if k in _STATUS_KEYS or "status" in tokens or k.startswith(("has_", "is_", "can_")):
        return "status"
    if k in _COUNT_KEYS or (flat.endswith(_COUNT_ENDINGS) and any(w in flat for w in _COUNT_WORDS)
                            and not any(w in flat for w in _NOT_COUNT)):
        return "count"
    if tokens & {"time", "timestamp", "date", "ts"} or k.endswith(("_at", "time", "date")):
        return "time"
    return "other"


def _looks_like_phone(s: str) -> bool:
    """归一（NFKC：全角数字变半角）、去掉空格 - . _ + 括号之后，是 11 位 1[3-9] 开头的手机号（可带 86／0086）。"""
    return bool(_PHONE.fullmatch(_PHONE_SEPARATORS.sub("", unicodedata.normalize("NFKC", s))))


def _shape(s: str) -> str:
    """不透明 id：只留长度和字符类别。ASCII 数字→1、ASCII 字母→a，常见标点 - _ . = / + @ : ~ 照留，
    其余（非 ASCII 字符、少见标点、空格、表情）一律→x。调用前先做 NFKC（全角数字、字母变半角）。"""
    return "".join("1" if c.isascii() and c.isdigit() else "a" if c.isascii() and c.isalpha()
                   else c if c in _SHAPE_KEEP else "x" for c in s)


def _str(value: str, cls: str) -> str:
    if cls == "id":
        return "<phone>" if _looks_like_phone(value) else _shape(unicodedata.normalize("NFKC", value))
    if cls == "struct" and _STRUCT_VALUE.fullmatch(value):
        if not (value.isdigit() and len(value) > _STRUCT_MAX_DIGITS):
            return value
        return "<phone>" if _looks_like_phone(value) else f"<text len={len(value)}>"   # 结构键下的长数字串
    if _URL.match(value):
        return "<url>"
    return f"<text len={len(value)}>"


_LIMITS = {"count": (0, 10 ** 9), "time": (10 ** 9, 2 * 10 ** 12 + 1), "status": (-(10 ** 7) + 1, 10 ** 7),
           "struct": (-(10 ** _STRUCT_MAX_DIGITS) + 1, 10 ** _STRUCT_MAX_DIGITS)}


def _num(value: int | float, cls: str) -> int | float:
    """计数、时间戳、状态码、结构键下的枚举数字在合理范围内（而且不像手机号）原样；其余换成同位数的 1…1（小数同样按整数部分）。"""
    if isinstance(value, float) and not math.isfinite(value):
        return 1.0                               # JSON 里的 NaN／Infinity
    lo_hi = _LIMITS.get(cls)
    if lo_hi is not None and lo_hi[0] <= value < lo_hi[1] and not _PHONE.fullmatch(str(abs(int(value)))):
        return value
    ones = int("1" * len(str(abs(int(value)))))
    ones = -ones if value < 0 else ones
    return float(ones) if isinstance(value, float) else ones


def _safe_key(key: Any) -> Any:
    """键名一般照留（是结构）；含 8 位以上连续数字的键名（NFKC 归一、去掉空格 - . _ + 括号之后看；手机号 11 位也在内，
    例如 "13812345678"、"tel:13812345678"、"u13812345678"、"6222 0212"）换成 <key len=N>。"""
    s = str(key) if isinstance(key, (str, int)) and not isinstance(key, bool) else None
    if s is None:
        return key
    if re.search(r"\d{8,}", _PHONE_SEPARATORS.sub("", unicodedata.normalize("NFKC", s)), re.ASCII):
        return f"<key len={len(s)}>"
    return key


def sanitize(obj: Any, key: Any = None) -> Any:
    """去敏（纯函数，不改动入参），白名单思路，规则见上面的注释。"""
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            new = _safe_key(k)
            if new != k:
                n, base = 1, new
                while new in out or new in obj:      # 两个键名都被换掉时不要撞在一起
                    n += 1
                    new = f"{base[:-1]} #{n}>"
            out[new] = sanitize(v, k)
        return out
    if isinstance(obj, (list, tuple)):
        return [sanitize(v, key) for v in obj]
    if isinstance(obj, bool) or obj is None:
        return obj
    cls = _key_class(key)
    if isinstance(obj, (int, float)):
        return _num(obj, cls)
    if isinstance(obj, str):
        return _str(obj, cls)
    return f"<{type(obj).__name__}>"


# ---------------------------------------------------------------- 只读白名单

READ_ONLY: dict[str, frozenset[tuple[str, str]]] = {
    # 抖音创作者中心：作品列表、评论列表（去签名带 cookie 可用，已实测）；楼中楼列表——路径照页面自己发的
    # （在评论管理页点「查看N条回复」抓到；结尾没有斜杠、不带 item_id），但当天连页面自己发都回 status_code 4
    "douyin": frozenset({("GET", "/aweme/v1/creator/item/list/"), ("GET", "/aweme/v1/creator/comment/list/"),
                         ("GET", "/aweme/v1/creator/comment/reply/list")}),
    # 快手 cp：评论管理页的作品列表、评论列表、楼中楼列表等（页面自己发的 POST，签名由页面加；采样只读页面自己的请求）
    "kuaishou": frozenset({("POST", "/rest/cp/creator/comment/photoList"), ("POST", "/rest/cp/creator/comment/commentList"),
                           ("POST", "/rest/cp/creator/comment/subCommentList"), ("POST", "/rest/cp/creator/comment/home"),
                           ("POST", "/rest/cp/creator/pc/home/commentList")}),
    # 小红书 edith：自己的笔记列表、评论列表、楼中楼列表（GET，页面 _webmsxyw 签名）
    "xiaohongshu": frozenset({("GET", "/api/sns/web/v1/user_posted"), ("GET", "/api/sns/web/v2/comment/page"),
                              ("GET", "/api/sns/web/v2/comment/sub/page")}),
    # B站：稿件列表、动态列表（页面自己发的，带签名）；评论列表、楼中楼列表、评论管理页的评论列表（GET）
    "bilibili": frozenset({("GET", "/x/web/archives"), ("GET", "/x/polymer/web-dynamic/v1/feed/space"),
                           ("GET", "/x/v2/reply"), ("GET", "/x/v2/reply/reply"), ("GET", "/x/v2/reply/up/fulllist")}),
    # 小黑盒：登录状态、自己主页的帖子、帖子评论（tree）、楼中楼、表情表（都是页面自己发的 GET，带签名，不自己拼）
    "heybox": frozenset({("GET", "/account/restore_login"), ("GET", "/bbs/app/profile/events"),
                         ("GET", "/bbs/app/link/tree"), ("GET", "/bbs/app/comment/sub/comments"),
                         ("GET", "/bbs/app/api/emojis/list")}),
}


class NotReadOnly(Exception):
    """采样只准调白名单里的只读接口。"""


def check_read_only(platform: str, method: str, path: str) -> None:
    if (method.upper(), path) not in READ_ONLY.get(platform, frozenset()):
        raise NotReadOnly(f"采样只准调只读接口，{method} {path} 不在白名单里")


def _record(platform: str, method: str, path: str, params: dict[str, Any], status: int, text: str,
            error: str = "") -> dict[str, Any]:
    try:
        body: Any = json.loads(text) if text else None
    except ValueError:
        body = None
    out: dict[str, Any] = {"request": {"method": method, "path": path, "params": sanitize(params)},
                           "status": int(status or 0),
                           "body": sanitize(body) if body is not None else f"<non-json len={len(text or '')}>"}
    if error:
        out["error"] = sanitize(str(error)[:200], "error")      # 文件里只留长度
        out["_error"] = str(error)[:200]       # 原文只在内存里，给终端打印排查用；写文件前拿掉
    out["_json"] = body                  # 只在内存里给采样流程找下一步要的 id；写文件前拿掉
    return out


def _public(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """写进样本文件的部分：去掉只在内存里用的 _json、_error。"""
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in records]


def _lists(obj: Any, depth: int = 0) -> list[list[dict[str, Any]]]:
    """响应里所有「元素是对象」的列表（由长到短）。"""
    found: list[list[dict[str, Any]]] = []
    if depth > 6:
        return found
    if isinstance(obj, dict):
        for v in obj.values():
            if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
                found.append(v)
            found.extend(_lists(v, depth + 1))
    elif isinstance(obj, list):
        for v in obj[:5]:
            found.extend(_lists(v, depth + 1))
    return sorted(found, key=len, reverse=True)


def _pick(d: dict[str, Any], *names: str) -> Any:
    for n in names:
        v = d.get(n)
        if v not in (None, ""):
            return v
    return None


def _count(v: Any) -> int:
    try:
        return int(str(v))
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------- 三个平台的采样（只读）

DOUYIN_HOST = "https://creator.douyin.com"


def sample_douyin(page: Any, uid: str) -> tuple[list[dict], list[dict]]:
    def get(path: str, params: dict[str, Any]) -> dict[str, Any]:
        check_read_only("douyin", "GET", path)
        r = page.fetch(f"{DOUYIN_HOST}{path}?{urlencode(params)}")
        return _record("douyin", "GET", path, params, r["status"], r["text"])

    page.goto(f"{DOUYIN_HOST}/creator-micro/home", wait_seconds=15)
    posts = [get("/aweme/v1/creator/item/list/", {"cursor": "", "aid": "2906"})]
    items = ((posts[0]["_json"] or {}).get("item_info_list") or []) if isinstance(posts[0]["_json"], dict) else []
    comments: list[dict] = []
    sub_done = False
    for item in items[:MAX_POSTS]:
        item_id = _pick(item, "item_id", "item_id_plain", "aweme_id")
        if not item_id:
            continue
        r = get("/aweme/v1/creator/comment/list/",
                {"cursor": "0", "count": "10", "item_id": item_id, "sort": "TIME", "aid": "2906"})
        comments.append(r)
        rows = (r["_json"] or {}).get("comment_info_list") or [] if isinstance(r["_json"], dict) else []
        root = next((c for c in rows if _count(c.get("reply_count")) > 0), None)
        if root is not None and not sub_done:
            sub_done = True
            comments.append(get("/aweme/v1/creator/comment/reply/list",
                                {"cursor": "0", "count": "10", "comment_id": root.get("comment_id"), "aid": "2906"}))
    return posts, comments


KS_CP = "https://cp.kuaishou.com"
KS_COMMENT_PAGE = KS_CP + "/article/comment"
KS_PHOTOS = "/rest/cp/creator/comment/photoList"
KS_HOME = "/rest/cp/creator/comment/home"
KS_COMMENTS = "/rest/cp/creator/comment/commentList"
KS_SUBS = "/rest/cp/creator/comment/subCommentList"
# 评论管理页打开时页面自己发的（看页面脚本 articleComment + 真号实测）：comment/home（网址带 ?photoId=
# 就是那个作品，不带就是最新的一个作品；这个号没有作品时 data 里没有 photo），有作品时接着发 commentList（评论第一页）
KS_LISTS = (KS_HOME, KS_COMMENTS)
KS_PAGE_WAIT = 20             # 打开评论管理页最多等页面自己把请求发完（秒）
KS_CLICK_WAIT = 12            # 点「选择视频」／「展开回复」后最多等页面自己的请求（秒）
KS_PAGE_GAP = 3               # 两次操作之间停几秒

# 页面这次一共请求过哪些快手接口（只要域名＋路径，不要参数）：读浏览器自己记的资源列表，不发请求
KS_RESOURCES_JS = r"""(() => [...new Set(performance.getEntriesByType('resource').map(e => {
  try { const u = new URL(e.name); return /kuaishou\.com$/.test(u.hostname) && /^\/rest\//.test(u.pathname) ? u.hostname + u.pathname : null; }
  catch (x) { return null; } }).filter(Boolean))])()"""

# 页面结构提纲（本机排查用，写进 data/probe，不进样本）：只有标签、类名、子元素数、文字长度、位置，没有文字本身
KS_DOM_JS = r"""(() => {
  const out = [];
  const walk = (e, depth) => {
    if (out.length > 3000 || depth > 22) return;
    const r = e.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return;
    const cls = (e.className && e.className.toString ? e.className.toString() : '').trim().replace(/\s+/g, '.');
    const own = [...e.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent.trim()).join('').length;
    out.push('  '.repeat(depth) + e.tagName.toLowerCase() + (cls ? '.' + cls : '') + (e.id ? '#' + e.id : '')
      + ' [' + e.children.length + ']' + (own ? ' text=' + own : '') + ' @' + Math.round(r.left) + ',' + Math.round(r.top)
      + ' ' + Math.round(r.width) + 'x' + Math.round(r.height));
    for (const c of e.children) walk(c, depth + 1);
  };
  if (document.body) walk(document.body, 0);
  return out.join('\n');
})()"""

# 右上角「选择视频」：页面打开作品列表抽屉、发 photoList（这个号没有作品时页面只提示「暂无作品」，不发请求）
KS_VIDEO_BTN_JS = "document.querySelector('.comment__header__video-btn')"

# 评论区里第一个「展开查看N条回复」（看楼中楼，只读）；类名找不到时按文字找
KS_EXPAND_JS = r"""(() => { const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const byClass = [...document.querySelectorAll('.comment-item__content__expand-btn')].find(vis);
  if (byClass) return byClass;
  for (const e of document.querySelectorAll('div,span,a,p,button')) {
    if (e.children.length > 2 || !vis(e)) continue;
    if (/^展开(查看)?\s*\d+\s*条回复/.test((e.innerText || '').trim())) return e; }
  return null; })()"""


def ks_photo_page(photo_id: str) -> str:
    """看某个作品评论的评论管理页（页面自己认网址里的 photoId）。"""
    return f"{KS_COMMENT_PAGE}?{urlencode({'photoId': str(photo_id)})}"


def _ks_record(hit: dict[str, Any]) -> dict[str, Any]:
    """页面自己发的一个快手请求（Page.capture 的一条）整理成记录；请求体（页面发的 JSON 或表单）当参数去敏。"""
    path = urlsplit(hit["url"]).path
    check_read_only("kuaishou", "POST", path)
    params: dict[str, Any] = {}
    post = hit.get("post")
    if isinstance(post, str) and post:
        try:
            body = json.loads(post)
            params = body if isinstance(body, dict) else {"_body": body}
        except ValueError:
            params = {k: v[-1] for k, v in parse_qs(post, keep_blank_values=True).items()}
    params.update({f"query.{k}": v[-1] for k, v in parse_qs(urlsplit(hit["url"]).query, keep_blank_values=True).items()})
    return _record("kuaishou", "POST", path, params, hit["status"], hit["text"])


def _ks_debug(page: Any, debug_dir: Path | None, name: str) -> None:
    """本机排查用：这一刻的页面截图和结构提纲写进 data/probe（截图可能带昵称，看完可以删；不进样本、不进发布包）。"""
    if debug_dir is None:
        return
    try:
        debug_dir.mkdir(parents=True, exist_ok=True)
        (debug_dir / f"kuaishou-{name}.png").write_bytes(page.screenshot())
        (debug_dir / f"kuaishou-{name}-dom.txt").write_text(str(page.evaluate(KS_DOM_JS) or ""), encoding="utf-8")
    except Exception:  # noqa: BLE001 —— 排查材料，拿不到不影响采样
        pass


def _ks_rows(record: dict[str, Any]) -> list[dict[str, Any]]:
    return next(iter(_lists(record["_json"])), [])


def _ks_photo_id(record: dict[str, Any]) -> str:
    """comment/home 的响应里，页面这次显示的作品 id（没有作品时是空串）。"""
    j = record.get("_json")
    data = j.get("data") if isinstance(j, dict) else None
    photo = data.get("photo") if isinstance(data, dict) else None
    return str(photo.get("photoId") or "") if isinstance(photo, dict) else ""


def sample_kuaishou(page: Any, uid: str, debug_dir: Path | None = None) -> tuple[list[dict], list[dict]]:
    """只读页面自己发出的请求的响应（Page.capture），不自己发请求（按评论页脚本和真号实测改）：
    ① 打开评论管理页：页面取最新一个作品（comment/home）和它的评论第一页（commentList）；
    ② 第一次遇到有楼中楼的评论，点一次「展开查看N条回复」读 subCommentList；
    ③ 点右上角「选择视频」：页面取作品列表（photoList）；
    ④ 作品列表里还没看过的作品（总共最多 3 个），打开 评论管理页?photoId=… 读页面取的评论。
    只点「展开」和「选择视频」，别的一概不点。debug_dir 不为空时，把页面截图、结构提纲、页面请求过的接口路径
    写进去（本机排查用）。"""
    comments: list[dict] = []
    seen: set[str] = set()
    sub_done = False

    def open_page(url: str, debug_name: str = "") -> list[dict]:
        got = [_ks_record(h) for h in page.capture(url, list(KS_LISTS), wait_seconds=KS_PAGE_WAIT)]
        time.sleep(KS_PAGE_GAP)                              # 等列表画出来
        if debug_name:
            _ks_debug(page, debug_dir, debug_name)
        comments.extend(got)
        seen.update(pid for pid in (_ks_photo_id(r) for r in got if r["request"]["path"] == KS_HOME) if pid)
        return got

    def expand_once(got: list[dict]) -> None:
        nonlocal sub_done
        rows = next((_ks_rows(r) for r in got if r["request"]["path"] == KS_COMMENTS), [])
        if sub_done or not any(_count(_pick(c, "subCommentCount", "subCommentsCount")) > 0 for c in rows):
            return
        sub_done = True
        time.sleep(KS_PAGE_GAP)
        comments.extend(_ks_record(h) for h in page.click_capture(KS_EXPAND_JS, [KS_SUBS], KS_CLICK_WAIT) or [])
        _ks_debug(page, debug_dir, "expanded")

    first = open_page(KS_COMMENT_PAGE, "comment-page")
    if debug_dir is not None:
        try:
            paths = page.evaluate(KS_RESOURCES_JS) or []
            debug_dir.mkdir(parents=True, exist_ok=True)
            (debug_dir / "kuaishou-requests.txt").write_text("\n".join(str(x) for x in paths), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    expand_once(first)
    time.sleep(KS_PAGE_GAP)
    posts = [_ks_record(h) for h in page.click_capture(KS_VIDEO_BTN_JS, [KS_PHOTOS], KS_CLICK_WAIT) or []]
    _ks_debug(page, debug_dir, "video-list")
    if not posts:
        why = ("点「选择视频」后页面没有发这个请求" if seen
               else "这个号没有作品（评论管理页没有取到作品，点「选择视频」页面提示「暂无作品」）")
        posts = [_record("kuaishou", "POST", KS_PHOTOS, {}, 0, "", why)]
    for photo in _ks_rows(posts[0])[:MAX_POSTS]:
        pid = str(_pick(photo, "photoId") or "")
        if not pid or pid in seen:
            continue
        time.sleep(KS_PAGE_GAP)
        expand_once(open_page(ks_photo_page(pid)))
    return posts, comments


XHS_WWW = "https://www.xiaohongshu.com"
XHS_POSTED = "/api/sns/web/v1/user_posted"
XHS_COMMENTS = "/api/sns/web/v2/comment/page"
XHS_STATE_PATH = "window.__INITIAL_STATE__.user.notes"
XHS_PAGE_WAIT = 20            # 每个页面最多等页面自己把请求发完（秒）
XHS_PAGE_GAP = 3              # 两个页面之间停几秒，不密集打开页面

# 主页第一页笔记可能直接渲染在页面里（页面数据 __INITIAL_STATE__，是 Vue 的 ref，取 _rawValue/_value/value），
# 不一定发 user_posted。只读页面上已经有的数据，不发请求。
XHS_STATE_NOTES_JS = r"""(() => {
  const s = window.__INITIAL_STATE__, u = s && s.user;
  let n = u && u.notes;
  if (!n) return null;
  for (const k of ['_rawValue', '_value', 'value']) { if (n && n[k] !== undefined) { n = n[k]; break; } }
  if (!Array.isArray(n)) return null;
  const flat = n.length && Array.isArray(n[0]) ? n.flat() : n;
  try { return {notes: JSON.parse(JSON.stringify(flat))}; } catch (e) { return null; }
})()"""


def _page_request(page: Any, url: str, path: str) -> dict[str, Any]:
    """打开 url，取页面自己发出的 path 请求的第一个响应，整理成和别的平台一样的记录；页面没发就记一条 status 0、写明停在哪。"""
    check_read_only("xiaohongshu", "GET", path)
    hits = page.capture(url, [path], wait_seconds=XHS_PAGE_WAIT)
    if not hits:
        where = urlsplit(page.url())
        return _record("xiaohongshu", "GET", path, {}, 0, "", f"页面没有发这个请求（页面停在 {where.netloc}{where.path}）")
    hit = hits[0]
    params = {k: v[-1] for k, v in parse_qs(urlsplit(hit["url"]).query, keep_blank_values=True).items()}
    return _record("xiaohongshu", "GET", path, params, hit["status"], hit["text"])


def _xhs_notes(obj: Any) -> list[dict[str, Any]]:
    """响应或页面数据里的笔记列表：元素带笔记 id 的最长列表。不能只挑最长的——每篇笔记封面的 cover.infoList
    可能比笔记还多（真号实测：2 篇笔记、每篇 3 张图，挑成了图片列表，一篇笔记都没打开）。"""
    return next((lst for lst in _lists(obj) if any(_pick(x, "note_id", "noteId", "id") for x in lst)), [])


def sample_xiaohongshu(page: Any, uid: str) -> tuple[list[dict], list[dict]]:
    """自己签名 fetch edith（只带 X-s/X-t）回 300011「Account abnormal」，公开资料说自己拼请求常被这样拒。
    改成和使用者自己看页面一样：打开自己的主页、笔记页，只读页面自己发出的 user_posted、comment/page 的响应
    （不自己拼请求、不点按钮、不改浏览器指纹）。楼中楼要在页面上点「展开」才会请求，采样不操作页面，所以不采。"""
    posts = [_page_request(page, f"{XHS_WWW}/user/profile/{quote(uid, safe='')}", XHS_POSTED)]
    notes = _xhs_notes(posts[0]["_json"])
    if not notes:
        state = page.evaluate(XHS_STATE_NOTES_JS)
        posts.append(_record("xiaohongshu", "PAGE", XHS_STATE_PATH, {}, 200 if state else 0,
                             json.dumps(state, ensure_ascii=False) if state else ""))
        notes = _xhs_notes(state)
    comments: list[dict] = []
    for note in notes[:MAX_POSTS]:
        note_id = _pick(note, "note_id", "noteId", "id")
        if not note_id:
            continue
        token = _pick(note, "xsec_token", "xsecToken") or ""
        time.sleep(XHS_PAGE_GAP)
        url = f"{XHS_WWW}/explore/{quote(str(note_id), safe='')}?" + urlencode({"xsec_token": token,
                                                                              "xsec_source": "pc_user"})
        comments.append(_page_request(page, url, XHS_COMMENTS))
    return posts, comments


BILI_API = "https://api.bilibili.com"
BILI_MEMBER = "https://member.bilibili.com"
BILI_GAP = 2.5               # 两次请求之间停几秒
BILI_MAX_VIDEOS = 2
BILI_MAX_DYNAMICS = 2


def _bili_captured(page: Any, url: str, path: str) -> dict[str, Any]:
    """打开 url，取页面自己发的 path 请求的响应（签名由页面加，不自己拼）。"""
    check_read_only("bilibili", "GET", path)
    hits = page.capture(url, [path], wait_seconds=20)
    if not hits:
        where = urlsplit(page.url())
        masked = re.sub(r"\d+", "*", where.path)               # 路径里的数字（mid 之类）不打印
        return _record("bilibili", "GET", path, {}, 0, "", f"页面没有发这个请求（停在 {where.netloc}{masked}）")
    hit = hits[0]
    params = {k: v[-1] for k, v in parse_qs(urlsplit(hit["url"]).query, keep_blank_values=True).items()}
    return _record("bilibili", "GET", path, params, hit["status"], hit["text"])


def _bili_get(page: Any, path: str, params: dict[str, Any]) -> dict[str, Any]:
    """在已登录的 B站页面里 fetch 不要签名的只读接口。"""
    check_read_only("bilibili", "GET", path)
    time.sleep(BILI_GAP)
    r = page.fetch(f"{BILI_API}{path}?{urlencode(params)}")
    return _record("bilibili", "GET", path, params, r["status"], r["text"])


def _bili_data(rec: dict[str, Any]) -> dict[str, Any]:
    j = rec.get("_json")
    d = j.get("data") if isinstance(j, dict) else None
    return d if isinstance(d, dict) else {}


def _bili_comments_of(page: Any, ctype: Any, oid: Any, out: list[dict[str, Any]]) -> None:
    r = _bili_get(page, "/x/v2/reply", {"type": ctype, "oid": oid, "sort": 0, "nohot": 1, "ps": 20, "pn": 1})
    out.append(r)
    rows = _bili_data(r).get("replies") or []
    root = next((c for c in rows if isinstance(c, dict) and _count(c.get("rcount")) > 0), None)
    if root is not None:
        out.append(_bili_get(page, "/x/v2/reply/reply", {"type": ctype, "oid": oid, "root": root.get("rpid"),
                                                          "ps": 20, "pn": 1}))


def sample_bilibili(page: Any, uid: str) -> tuple[list[dict], list[dict]]:
    """只读采样：评论管理页、稿件列表、自己的动态列表读页面自己发的请求；评论和楼中楼在页面里 fetch 第一页。
    不发评论、不点按钮。"""
    posts: list[dict] = []
    comments: list[dict] = []
    upload = BILI_MEMBER + "/platform/upload-manager/article"
    posts.append(_bili_captured(page, BILI_MEMBER + "/platform/comment/article", "/x/v2/reply/up/fulllist"))
    arch = _bili_captured(page, upload, "/x/web/archives")
    posts.append(arch)
    videos = []
    for a in _bili_data(arch).get("arc_audits") or []:
        av = (a or {}).get("Archive") or {}
        st = (a or {}).get("stat") or {}
        if av.get("aid"):
            videos.append({"aid": av["aid"], "reply": _count(st.get("reply"))})
    time.sleep(BILI_GAP)
    dyn = _bili_captured(page, f"https://space.bilibili.com/{quote(uid, safe='')}/dynamic",
                         "/x/polymer/web-dynamic/v1/feed/space")
    posts.append(dyn)
    dynamics = []
    for it in _bili_data(dyn).get("items") or []:
        if not isinstance(it, dict):
            continue
        basic = (it or {}).get("basic") or {}
        stat = (((it or {}).get("modules") or {}).get("module_stat") or {}).get("comment") or {}
        dynamics.append({"type": it.get("type"), "ctype": basic.get("comment_type"), "oid": basic.get("comment_id_str"),
                         "count": _count(stat.get("count"))})
    for v in [v for v in videos if v["reply"] > 0][:BILI_MAX_VIDEOS]:
        _bili_comments_of(page, 1, v["aid"], comments)
    for d in [d for d in dynamics if d["count"] > 0 and d["type"] != "DYNAMIC_TYPE_AV" and d["ctype"] and d["oid"]][:BILI_MAX_DYNAMICS]:
        _bili_comments_of(page, d["ctype"], d["oid"], comments)
    return posts, comments


HEYBOX_PAGE_GAP = (3, 8)      # 两次打开页面、点展开之间随机停几秒
HEYBOX_WAIT = 20              # 打开页面最多等页面自己把请求发完（秒）


def _hb_record(hit: dict[str, Any]) -> dict[str, Any]:
    """页面自己发的一个小黑盒请求（capture 的一条）整理成记录；网址参数（含页面加的签名）去敏。"""
    path = urlsplit(hit["url"]).path
    check_read_only("heybox", "GET", path)
    params = {k: v[-1] for k, v in parse_qs(urlsplit(hit["url"]).query, keep_blank_values=True).items()}
    return _record("heybox", "GET", path, params, hit["status"], hit["text"])


def sample_heybox(page: Any, uid: str) -> tuple[list[dict], list[dict]]:
    """只读采样：小黑盒的接口都带签名，只读页面自己发的请求（不自己拼请求）。
    ① 打开自己主页，读 events（帖子列表）；② 前 MAX_POSTS 篇有评论的帖子各打开一次，读第一页 tree（不滚）；
    ③ 第一个楼中楼没带全的楼，点一次「全部 N 条回复」读 sub/comments。只点这一下；不点评论正文、不输入、不发送。
    表情表不采（要点评论正文开回复框），已经有了（design/heybox-emojis.json）。"""
    import random

    from . import heybox as hb

    def open_page(url: str, path: str) -> dict[str, Any]:
        check_read_only("heybox", "GET", path)
        hits = page.capture(url, [path], wait_seconds=HEYBOX_WAIT) or []
        if not hits:
            return _record("heybox", "GET", path, {}, 0, "", "页面没有发这个请求")
        return _hb_record(hits[0])

    posts = [open_page(hb.PROFILE_URL + quote(uid, safe=""), hb.EVENTS)]
    body = posts[0]["_json"] if isinstance(posts[0]["_json"], dict) else {}
    result = body.get("result") if isinstance(body.get("result"), dict) else {}
    moments = result.get("moments") if isinstance(result.get("moments"), list) else []
    picked = [p for p in (hb.map_moment(m, uid) for m in moments) if p is not None and p["commentCount"] > 0]
    comments: list[dict] = []
    expanded = False
    for post in picked[:MAX_POSTS]:
        time.sleep(random.uniform(*HEYBOX_PAGE_GAP))
        rec = open_page(hb.link_url(post["exportId"]), hb.TREE)
        comments.append(rec)
        tree = rec["_json"].get("result") if isinstance(rec["_json"], dict) else None
        floors = tree.get("comments") if isinstance(tree, dict) else None
        for f in floors if isinstance(floors, list) and not expanded else []:
            root = hb._floor_root(f) if isinstance(f, dict) else None
            rid = hb._uid((root or {}).get("commentid"))
            previews = [r for r in f.get("comment", [])[1:] if isinstance(r, dict)] if root else []
            if not rid or hb.floor_complete(root.get("child_num"), len(previews), hb._has_more(root)):
                continue
            expanded = True
            time.sleep(random.uniform(*HEYBOX_PAGE_GAP))
            comments.extend(_hb_record(h) for h in page.click_capture(hb.load_all_js(rid), [hb.SUB], hb.SUB_WAIT) or [])
            break
    return posts, comments


SAMPLERS: dict[str, Callable[[Any, str], tuple[list[dict], list[dict]]]] = {
    "douyin": sample_douyin, "kuaishou": sample_kuaishou, "xiaohongshu": sample_xiaohongshu,
    "bilibili": sample_bilibili, "heybox": sample_heybox}


# ---------------------------------------------------------------- 命令

STATE_TEXT = {
    "waiting": "等待扫码……",
    "scanned": "已扫码，请在手机上确认（确认后还要等平台确认登录生效，最多 20 秒）",
    "verify_required": "平台要求二次验证",
    "ok": "登录成功（已拿到自己的 uid）",
    "expired": "二维码过期了",
    "error": "登录没有成功",
}


def _open_file(path: Path) -> None:
    starter = getattr(os, "startfile", None)
    if starter is not None:
        try:
            starter(str(path))
        except OSError:
            pass


def _save_session(path: Path, cipher: Any, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(cipher.encrypt(json.dumps(data, ensure_ascii=False).encode("utf-8")), encoding="ascii")


def load_session(path: Path, cipher: Any) -> dict[str, Any]:
    """读回 data/probe/<平台>.session（–10 在本机调试用）。"""
    return json.loads(cipher.decrypt(path.read_text(encoding="ascii").strip()).decode("utf-8"))


SAMPLE_NOTE = (
    "真实响应去敏后的样本（sph-reply platform-probe 采集）。只有键名、类型、结构、列表长度是真的，值大多是占位。"
    "【字符串】一律换成 <text len=N>（N 是原长度），网址换成 <url>；例外只有两种："
    "① 不透明 id 类键（id、*_id、*Id、*ID、uid、sec_uid、cid、token、xsec_token、cursor、pcursor、*cursor、pcursorV2，"
    "小黑盒的 commentid、linkid、userid、replyid、replyuserid、lastval）"
    "只保留长度和字符类别（NFKC 归一后 ASCII 数字→1、ASCII 字母→a，- _ . = / + @ : ~ 照留，其余字符→x；"
    "像手机号的换成 <phone>）；但键名（转小写）含 nick、name、wechat、weixin、wx、qq、email、mail、phone、mobile、"
    "unique、kwai、account、alias、handle，或有 red、tel、short 这个词的（例如 unique_id、red_id、kwaiId、short_id），"
    "是使用者自己取的账号名，照样 <text len=N>，形状也不留；"
    "② 结构键（type、status、media_type、aweme_type、note_type、content_type、comment_type、level、label_type、"
    "link_type、hide_comment）"
    "下 16 字以内、只含小写字母数字下划线的值原样，其中纯数字串只放行 6 位以内（更长的像手机号→<phone>，否则 <text>）。"
    "【数字】只有这几种原样，其余都换成同位数的 1…1（负号保留，小数按整数部分）："
    "计数键——键名（转小写、去掉分隔符）以 count、cnt、num、total 结尾，并且含计数词 digg、like、comment、reply、"
    "subcomment、share、collect、favorite、fav、play、view、read、fans、follower、following、follow、total、page、"
    "size、item、photo、note、work、video、post、aweme、interact 之一（不含 qq、wechat、wx、phone、tel、card 等），"
    "另外确切的 child_num、forward_num、up、total_page（小黑盒）也算计数键；"
    "值 0 ≤ v < 10^9；时间键——time、timestamp、date、ts、*_at，值在 10^9–2×10^12 之间；"
    "状态键——status 或含 status 的键、has_*、is_*、can_*，以及确切的 code、status_code、error_code、err_code、errcode、"
    "err_no、errno、result、ret、result_code、ret_code、success（不认 postal_code、verify_code 这类），|值| < 10^7；"
    "结构键下的数字 |值| < 10^6。像手机号的数字一律换掉。"
    "【其他】键名含 birth、born 的（生日）字符串和数字都换；布尔、null 原样；"
    "含 8 位以上连续数字的键名（去掉分隔符后看，含手机号）换成 <key len=N>。请求参数 params 按同样规则处理；error 只留长度。")


def _write_samples(out: Path, platform: str, posts: list[dict], comments: list[dict]) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    stamp = _dt.date.today().isoformat()
    note = SAMPLE_NOTE
    paths = []
    for name, records in (("posts", posts), ("comments", comments)):
        p = out / f"{platform}-{name}.json"
        p.write_text(json.dumps({"platform": platform, "captured": stamp, "note": note, "requests": _public(records)},
                                ensure_ascii=False, indent=1), encoding="utf-8")
        paths.append(p)
    return paths


def _login(platform: str, pool: Any, probe_dir: Path, timeout: float,
           ask: Callable[[str], str] = input, say: Callable[[str], None] = print) -> dict[str, Any] | None:
    from .login import BrowserLoginDriver, LoginError
    driver = BrowserLoginDriver(platform, pool, pool.profile_root)
    qr_path = probe_dir / f"{platform}-qr.png"
    try:
        say("正在打开登录页、找二维码（约 10 秒）……")
        driver.start()
        last_qr = driver.qr_png()
        qr_path.write_bytes(last_qr or b"")
        say(f"二维码：{qr_path}（已用看图程序打开，请用手机{_APP[platform]}扫码）")
        _open_file(qr_path)
        deadline = time.monotonic() + timeout
        last_state = None
        while time.monotonic() < deadline:
            st = driver.poll()
            qr = driver.qr_png()
            if qr and qr != last_qr:
                last_qr = qr
                qr_path.write_bytes(qr)
                say(f"二维码换了一张，已更新：{qr_path}")
                _open_file(qr_path)
            state = st["state"]
            if state != last_state or st.get("error"):
                say(STATE_TEXT.get(state, state) + (f"：{st['error']}" if st.get("error") else ""))
                last_state = state
            if state == "ok":
                res = driver.result()
                driver.commit()                  # 本机采样没有归属问题：直接认领资料夹
                return res
            if state in ("expired", "error"):
                _screenshot(pool, driver, probe_dir / f"{platform}-page.png", say)
                return None
            if state == "verify_required":
                _screenshot(pool, driver, probe_dir / f"{platform}-page.png", say)
                value = ask("请输入手机收到的短信验证码（6 位数字）：").strip()
                try:
                    driver.submit_verification(code=value)
                    say("已提交，继续等结果……")
                except LoginError as e:
                    say(f"验证没有通过：{e}")
                del value
                last_state = None
        say("等太久了，没有登录成功。")
        return None
    finally:
        driver.close()


_APP = {"douyin": "抖音", "kuaishou": "快手", "xiaohongshu": "小红书", "bilibili": "哔哩哔哩", "heybox": "小黑盒"}


def _screenshot(pool: Any, driver: Any, path: Path, say: Callable[[str], None]) -> None:
    """登录卡住时截一张整页图帮忙排查（本机 data/probe，不进发布包；可能带昵称，看完可以删）。"""
    try:
        with pool.page(driver.key, driver.profile) as page:
            path.write_bytes(page.screenshot())
        say(f"当时的页面截图：{path}")
    except Exception:  # noqa: BLE001
        pass


def run_probe(root: Path, file_cfg: dict[str, Any], platform: str, *, out: str = DEFAULT_OUT, headed: bool = False,
              reuse: bool = False, timeout: float = 600, ask: Callable[[str], str] = input,
              say: Callable[[str], None] = print) -> int:
    from ..browser.cdp import CdpError
    from ..browser.pool import BrowserPool, ChromeLauncher, find_chrome
    from ..config import DEFAULTS
    from ..crypto import SessionCipher
    from .login import LOGIN_SPECS

    if platform not in PROBE_PLATFORMS:
        say(f"只能采样：{'、'.join(PROBE_PLATFORMS)}")
        return 1
    root = Path(root)
    probe_dir = root / PROBE_DIR
    probe_dir.mkdir(parents=True, exist_ok=True)
    out_dir = Path(out) if Path(out).is_absolute() else root / out
    key_file = Path(file_cfg["secrets"]["key_file"])
    cipher = SessionCipher(key_file if key_file.is_absolute() else root / key_file)
    session_path = probe_dir / f"{platform}.session"
    if reuse and not session_path.exists():
        say(f"没有保存的会话：{session_path}，先不带 --reuse 扫码一次")
        return 1

    browser_cfg = {**DEFAULTS["browser"], **(file_cfg.get("browser") or {}), "profile_root": PROBE_PROFILE_ROOT}
    launcher = None
    if headed:
        class HeadedLauncher(ChromeLauncher):
            """开窗口的浏览器：去掉 --headless、--disable-gpu，其余启动参数照旧。"""
            def args(self, profile: Path) -> list[str]:
                return [a for a in super().args(profile) if a not in ("--headless", "--disable-gpu")]
        launcher = HeadedLauncher(find_chrome(str(browser_cfg["chrome_path"] or ""), root),
                                  float(browser_cfg["call_timeout"]))
    pool = BrowserPool({"browser": browser_cfg}, root, launcher=launcher)
    pool.start()
    try:
        if reuse:
            saved = load_session(session_path, cipher)
            say(f"用保存的会话重新采样（{saved.get('saved_at', '')} 保存）")
        else:
            res = _login(platform, pool, probe_dir, timeout, ask, say)
            if res is None:
                return 2
            saved = {"platform": platform, "uid": res["uid"], "nickname": res["nickname"], "avatar": res["avatar"],
                     "session_state": res["session_state"], "saved_at": _dt.datetime.now().isoformat(timespec="seconds")}
            _save_session(session_path, cipher, saved)
            say(f"会话已加密保存：{session_path}")
        state = saved["session_state"]
        spec = LOGIN_SPECS[platform]
        with pool.page(f"probe-{platform}", pool.profile_root / state["profile"], cookies=state["cookies"]) as page:
            page.goto(spec["home_url"], wait_seconds=15)
            time.sleep(3)
            try:
                who = spec["whoami"](page)
            except CdpError:
                who = None
            if who is None or who["uid"] != str(saved["uid"]):
                say("复核：用保存的 cookie 重新打开后没拿到同一个 uid，会话可能没有生效（照样试着采样）")
            else:
                say("复核：用保存的 cookie 重新打开浏览器，仍是这个号（会话有效）")
            extra = {"debug_dir": probe_dir} if platform == "kuaishou" else {}
            posts, comments = SAMPLERS[platform](page, str(saved["uid"]), **extra)
            state["cookies"] = page.cookies()        # 用过之后把最新的 cookie 存回去
        _save_session(session_path, cipher, saved)
        paths = _write_samples(out_dir, platform, posts, comments)
        for r in posts + comments:
            n = sum(len(x) for x in _lists(r["_json"])[:1])
            say(f"  {r['request']['method']} {r['request']['path']} → HTTP {r['status']}，列表 {n} 条"
                + (f"，{r['_error']}" if r.get("_error") else ""))
        for p in paths:
            say(f"样本（已去敏）：{p}")
        return 0
    finally:
        pool.stop()
        say("浏览器已关闭。")
