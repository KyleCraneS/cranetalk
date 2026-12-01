"""快手客户端（sph_reply/platforms/kuaishou.py）：读（作品、评论、楼中楼）和写（回复）。

全部用假的浏览器页面，绝不打开真网站。样本来自 tests/fixtures/platforms/kuaishou-*.json（真页面采样后去敏的，
值大多是占位，所以要用的字段在测试里显式设好）。号主 userId 在这里是 9999999999。
"""
from __future__ import annotations

import copy
import datetime
import http.server
import json
import logging
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from sph_reply import service
from sph_reply.browser.cdp import BrowserError, CdpError
from sph_reply.browser.pool import BrowserBusy
from sph_reply.client import (AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, IncompleteReplies,
                              NeedsManualCheck, RepliesUnreadable, RiskControl)
from sph_reply.config import load_config
from sph_reply.platforms import kuaishou as K
from sph_reply.platforms.kuaishou import KuaishouClient, map_comment, map_photo
from sph_reply.store import Storage

ROOT = Path(__file__).resolve().parent.parent
LOCAL_CHROMIUM = ROOT / "spikes" / "browser109" / "chrome-win" / "chrome.exe"
real_browser = pytest.mark.skipif(os.environ.get("SPH_TEST_BROWSER") != "1", reason="设 SPH_TEST_BROWSER=1 才跑真浏览器")
FIX = Path(__file__).resolve().parent / "fixtures" / "platforms"
OWNER = 9999999999
STATE = {"cookies": [{"name": "kuaishou.web.cp.api_st", "value": "s3cret", "domain": ".kuaishou.com", "path": "/"}],
         "profile": "acct-kuaishou-test", "uid": str(OWNER), "nickname": "我的号"}
LOGIN_URL = "https://passport.kuaishou.com/pc/account/login/?sid=kuaishou.web.cp.api"


def fx(name):
    return json.loads((FIX / f"kuaishou-{name}.json").read_text(encoding="utf-8"))


def sample_body(doc, path):
    return next(r["body"] for r in doc["requests"] if r["request"]["path"] == path)


def resp(path, body, status=200, host="https://cp.kuaishou.com", post=None):
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    out = {"url": host + path + "?kuaishou.web.cp.api_ph=x&__NS_sig3=y", "status": status, "text": text}
    if post is not None:
        out["post"] = post                   # 页面发出的请求的请求体原文（capture 带回来的）
    return out


def photo(i=0):
    """作品样本（photoList 里的一个），photoId 换成 i 号；样本里的计数、时间是占位，这里设成能辨认的数。"""
    one = copy.deepcopy(sample_body(fx("posts"), K.PHOTOS)["data"]["photoList"][0])
    one.update(photoId=f"3xp{i:03d}", title=f"作品{i}", cover=f"https://img.example/{i}.jpg", playCount=212 + i,
               likeCount=5, commentCount=3 + i, uploadTime=1794994928209 + i)
    return one


def comment(cid, author=1234567890, **extra):
    """评论样本（commentList 里的一条）：一级评论，别人写的。"""
    one = copy.deepcopy(sample_body(fx("comments"), K.COMMENTS)["data"]["list"][1])
    one.update(commentId=cid, authorId=author, authorName=f"用户{cid}", content=f"内容{cid}", replyToCommentId=0,
               replyTo=0, replyToUserName=None, timestamp=1794996223860, likedCount=2, subCommentCount=0,
               headurl="https://img.example/head.jpg", emotion=None)
    one.update(extra)
    return one


def sub(sid, author=1234567890, to=0, **extra):
    """楼中楼样本（subCommentList 里的一条）：形状同一级评论；to 是它回的那条评论（0＝回的是一级评论）。"""
    return comment(sid, author=author, replyToCommentId=to, **extra)


def sub_page(rows, more=False):
    """一页 subCommentList；没有更多时没有 pcursor 键（同真页面）。"""
    data = {"list": rows}
    if more:
        data["pcursor"] = "1794996300000"
    return {"result": 1, "message": "成功", "data": data}


WALL = 1795008000.0                         # 测试里客户端读到的墙上时间（秒）：按「确认」就在这一刻
PUB_OWNER = "3xowner000000001"              # 公开作品页上作品作者（号主）的 id
PUB_FAN = "3xfan000000000001"               # 公开作品页上一级评论作者的 id（回一级评论的楼中楼 replyTo 是它）


def pub_sub(sid, author=PUB_OWNER, content="你好", ts=None, reply_to=PUB_FAN):
    """公开作品页上画出来的一条楼中楼（public_subs_js 求值结果里的一项）；ts 是毫秒，默认按下后 3 秒；
    reply_to 是它回的那条评论的作者 id（默认回一级评论）。"""
    return {"commentId": str(sid), "authorId": author, "content": content,
            "timestamp": int((WALL + 3) * 1000) if ts is None else ts, "replyTo": reply_to}


def pub_page(rows):
    """点一次「查看更多回复」页面画出来的一批楼中楼。"""
    return list(rows)


def comment_page(first, n, pcursor="1794996200000"):
    """一页 commentList：commentId 从 first 起 n 条；pcursor 为 None 就是最后一页（没有 pcursor 键）。"""
    data = {"list": [comment(first + i) for i in range(n)]}
    if pcursor is not None:
        data["pcursor"] = pcursor
    return {"result": 1, "message": "成功", "data": data}


# ---------------------------------------------------------------- 假页面、假浏览器池、假世界

def rows_of(page):
    """一页 commentList／subCommentList 里的行（造错误码的页没有 data）。"""
    data = page.get("data") if isinstance(page, dict) else None
    return data.get("list") or [] if isinstance(data, dict) else []


class FakePage:
    """没有 fetch、没有任何自己发请求的办法：只有打开、点、滚、读。"""

    def __init__(self, world):
        self.world = world

    def capture(self, url, paths, wait_seconds=15):
        return self.world.capture(url, paths)

    def eval_capture(self, expr, paths, wait_seconds=10):
        return self.world.eval_capture(expr, paths)

    def click_capture(self, element_js, paths, wait_seconds=15):
        return self.world.click_capture(element_js, paths)

    def click(self, element_js):
        return self.world.click(element_js)

    def insert_text(self, text):
        self.world.insert_text(text)

    def evaluate(self, expr, await_promise=False):
        return self.world.evaluate(expr)

    def url(self):
        return self.world.location

    def cookies(self):
        return copy.deepcopy(self.world.jar)


class FakePool:
    def __init__(self, world, root=Path("C:/nonexistent-profiles")):
        self.world, self.profile_root = world, root
        self.keys, self.cookie_args, self.closed = [], [], []
        self.busy = False
        self.error = None
        self.close_error = False         # 离开 with 块时浏览器出错

    def close(self, key):
        self.closed.append(key)

    @contextmanager
    def page(self, key, profile, cookies=None):
        if self.busy:
            raise BrowserBusy("忙")
        if self.error:
            raise self.error
        self.keys.append((key, Path(profile).name))
        self.cookie_args.append(copy.deepcopy(cookies))
        try:
            yield FakePage(self.world)
        finally:
            if self.close_error:
                raise CdpError("close", "断线")


class World:
    """一个号主（userId 9999999999）、一个作品 3xab（评论默认两页）的假快手评论管理页。

    每个动作都记在 opened（打开的网址）和 actions（点击、滚动等）里。"""

    def __init__(self):
        self.photos = [photo(i) for i in range(25)]
        self.account = {"result": 1, "message": "成功", "data": {"userId": OWNER, "userName": "我的号"}}
        self.pages = {"3xab": [comment_page(1000, 10), comment_page(2000, 10), comment_page(3000, 4, pcursor=None)]}
        self.cursor = 0
        self.opened, self.actions = [], []
        self.location = "about:blank"
        self.jar = []
        self.login_url = ""              # 非空：打开任何页面都停在这个网址（登录页、验证页）
        self.no_home_photo = False       # comment/home 的 data 里没有 photo（没发过作品的号）
        self.no_comment_response = False
        self.no_account_response = False
        self.no_photos_response = False  # 点了「选择视频」页面不发 photoList（暂无作品）
        self.override = {}               # 路径 → 整个响应体（造错误码）
        self.no_video_button = False     # 页面上找不到「选择视频」
        self.subs = {}                   # 一级评论 id（字符串）→ 点「展开」依次得到的几页 subCommentList
        self.sub_idx = {}                # 一级评论 id → 这次打开页面之后已经点了几次（再点超过页数＝按钮没了）
        self.wrong_post = False          # 楼中楼响应对应的请求体里 commentId 是别的评论（c9）
        self.capture_error = None        # 不为 None：打开页面时抛这个浏览器错误
        # ---- 写的那一半（回复）：页面状态，每次打开页面都重置（像真的换页）
        self.reply_for = None            # 点过哪条评论的「回复」（它的回复框出来了）
        self.focused = False             # 点过回复框
        self.input_text = ""             # 回复框里的字
        self.typed, self.posted = [], []   # 每次 insert_text 的文字；点「确认」时回复框里的字＝真的发出去的
        # 可以改的情况
        self.no_el = set()               # comment_el_js 求值是 null 的评论 id
        self.reply_buttons = True        # 评论上有没有「回复」
        self.input_appears = True        # 点了「回复」后回复框会不会出来
        self.send_ready = True           # 有字之后「确认」会不会变成可点
        self.send_button = True          # 点「确认」时按钮还在不在
        self.target_shown = None         # 不为 None：回复框的回复对象 id
        self.placeholder_shown = None    # 不为 None：回复框的提示文字
        self.input_shown = None          # 不为 None：回复框里显示的字
        self.visible_wrappers = 1        # 页面上看得见的回复框个数
        self.add_status = 200
        self.add_body = {"result": 1, "message": "成功", "data": {"commentId": 7001}}
        self.add_hits = None             # 不为 None：点「确认」时原样返回
        self.add_post = None             # 不为 None：默认的 comment/add 记录带上这个请求体原文（字符串）
        self.lands = True                # 发表成功后，新回复会不会出现在那串楼中楼里
        self.after_add = None            # 点了「确认」之后要发生的事（登录失效、停在验证页……）
        self.send_error = None           # 不为 None：点「确认」时浏览器出错（连接断了）
        # ---- 点击前的就绪检查（全屏遮罩、中心点被挡）
        self.mask_polls = 0              # 前这么多次就绪检查看到全屏的 .el-loading-mask，之后消失
        self.blocked = set()             # 中心点被别的元素挡住的元素 JS（"*" ＝ 所有）
        self.ready_calls = []            # 每次就绪检查针对的元素 JS
        self.hidden_feedback = 0         # 藏问卷卡片的次数
        self.mask_for = None             # 不为 None：遮罩只在检查这个元素 JS 时出现
        self.after_mask = None           # 遮罩消失的那一刻（mask_polls 减到 0）要发生的事
        self.ready_seq = {}              # 元素 JS → 这个元素前几次就绪检查依次返回的值（"none"、"mask"……；异常实例＝抛出）
        # ---- 公开作品页（回读的第二个来源；评论管理页不算号主自己写的楼中楼）
        self.public_owner = PUB_OWNER    # 一级评论组件 $props.currentAuthor.id；None＝读不到
        self.public_lands = True         # 发表成功后，新回复会不会出现在公开页那串楼中楼里
        self.public_land_after = 0       # 新回复要等第几次打开公开页之后才出现（0＝马上）
        self.public_late = None          # 还没出现的新回复：(一级评论 id, 楼中楼)
        self.public_id = None            # 不为 None：公开页上新回复的 commentId（造「id 对不上」）
        self.public_author = None        # 不为 None：公开页上新回复的作者 id
        self.public_content = None       # 不为 None：公开页上新回复的内容
        self.public_ts = None            # 不为 None：公开页上新回复的时间（毫秒）
        self.public_subs = {}            # 一级评论 id → 每点一次「查看更多回复」页面依次画出来的几批楼中楼（没有就照抄评论管理页的，
                                         # 见 _public_batches）
        self.public_idx = {}             # 一级评论 id → 这次打开公开页之后已经点了几次
        self.public_shown = {}           # 一级评论 id → 这次打开公开页之后已经画出来的楼中楼
        self.public_missing = False      # 公开页上找不到一级评论
        self.public_dom = None           # 不为 None：public_subs_js 原样返回这个（造看不懂的结果）
        self.public_slow = 0             # 点了以后前几次读楼中楼还没画出来
        self.public_url = ""             # 非空：打开公开页时停在这个网址（登录页、验证页）
        self.public_error = None         # 不为 None：打开公开页时抛这个浏览器错误
        self.public_opens = 0
        self.public_has_subs = "auto"    # 一级评论的 hasSubComments："auto"＝公开页上有没有楼中楼，其余原样给（None＝读不到）
        self.press_mark = None           # 按「确认」那一刻的 (len(opened), len(actions))：分开发送前复查和回读
        self.public_never = set()        # 第几次点「查看更多回复」（从 0 数）那一批一直画不出来（按钮照样往后走）
        self.public_paged = False        # True：点「查看更多回复」换成下一批（先前画出来的从页面上消失），不是接在后面
        self.public_fail_at = None       # 不为 None：第几次点「查看更多回复」（从 0 数）时页面脚本出错（CdpError）
        self.tick = None                 # 不为 None：每次打开页面时调 tick(url)（测试里让时钟走）

    def _r(self, path, body):
        return resp(path, self.override.get(path, body))

    def capture(self, url, paths):
        self.opened.append(url)
        if self.tick:
            self.tick(url)
        if self.capture_error:
            raise self.capture_error
        self.cursor = 0
        self.sub_idx = {}
        self.reply_for, self.focused, self.input_text = None, False, ""
        if self.login_url:
            self.location = self.login_url
            return []
        self.location = url
        if url.startswith(K.PHOTO_URL):
            if self.public_error:
                raise self.public_error
            self.public_opens += 1
            self.public_idx, self.public_shown = {}, {}
            if self.public_late and self.public_opens > self.public_land_after:
                root, row = self.public_late
                self.public_late = None
                self._public_thread(root)[-1].append(row)
            if self.public_url:
                self.location = self.public_url
            return []                                       # 页面开起来时的 /graphql 响应客户端不用
        parts = urlsplit(url)
        out = []
        if parts.path == "/article/comment":
            if not self.no_account_response:
                out.append(self._r(K.ACCOUNT, self.account))
            asked = (parse_qs(parts.query).get("photoId") or [""])[0]
            home = {"result": 1, "message": "成功", "data": {"deleteBatchSize": 20}}
            if (asked in self.pages or not asked) and not self.no_home_photo:
                home["data"]["photo"] = self.photos[0] if not asked else dict(self.photos[0], photoId=asked)
            out.append(self._r(K.HOME, home))
            if asked in self.pages and not self.no_comment_response:
                out.append(self._r(K.COMMENTS, self.pages[asked][0]))
        return [r for r in out if urlsplit(r["url"]).path in paths]

    # ---- 写的那一半：只认客户端给的那几段 JS（按评论 id 对）

    def _ids(self):
        out = []
        for pages in self.pages.values():
            for page in pages:
                out += [str(r["commentId"]) for r in rows_of(page)]
        for pages in self.subs.values():
            for page in pages:
                out += [str(r["commentId"]) for r in rows_of(page)]
        return out

    def _raw(self, cid):
        for pages in [*self.pages.values(), *self.subs.values()]:
            for page in pages:
                for r in rows_of(page):
                    if str(r["commentId"]) == cid:
                        return r
        return None

    def _root_of(self, cid):
        for pages in self.pages.values():
            for page in pages:
                if any(str(r["commentId"]) == cid for r in rows_of(page)):
                    return cid
        for root, pages in self.subs.items():
            if any(str(r["commentId"]) == cid for page in pages for r in rows_of(page)):
                return root
        return None

    def _ready(self, expr):
        """就绪检查（K.ready_js）：返回 "ok"／"mask"／"blocked"。"""
        elements = [K.VIDEO_BTN_JS]
        for cid in self._ids():
            elements += [K.expand_btn_js(cid), K.reply_btn_js(cid), K.input_js(cid), K.send_btn_js(cid),
                         K.public_more_btn_js(cid)]
        for el in elements:
            if expr == K.ready_js(el):
                self.ready_calls.append(el)
                more = next((r for r in self._ids() if el == K.public_more_btn_js(r)), None)
                if more is not None and not self._public_more(more):
                    return "none"
                if self.ready_seq.get(el):
                    state = self.ready_seq[el].pop(0)
                    if isinstance(state, Exception):
                        raise state
                    return state
                if self.mask_polls > 0 and self.mask_for in (None, el):
                    self.mask_polls -= 1
                    if self.mask_polls == 0 and self.after_mask:
                        self.after_mask()
                    return "mask"
                return "blocked" if el in self.blocked or "*" in self.blocked else "ok"
        return None

    def evaluate(self, expr):
        if "el-loading-mask" in expr:                           # 就绪检查不算页面动作，不记进 actions
            return self._ready(expr)
        if expr == K.HIDE_FEEDBACK_JS:                          # 藏起快手的满意度问卷卡片
            self.actions.append(("evaluate", expr))
            self.hidden_feedback += 1
            self.blocked -= getattr(self, "feedback_covers", set())
            return len(getattr(self, "feedback_covers", set()))
        if any(expr == K.blocker_js(K.send_btn_js(c)) for c in self._ids()):   # 读挡住「确认」的元素
            blocker = getattr(self, "blocker", None)
            if isinstance(blocker, Exception):
                raise blocker
            return blocker
        self.actions.append(("evaluate", expr))
        if expr == K.visible_inputs_js():
            return self.visible_wrappers
        on_public = self.location.startswith(K.PHOTO_URL) and not self.public_missing
        for root in self._ids():
            if expr == K.present_js(K.public_item_js(root)):
                return on_public and self._root_of(root) == root
            if expr == K.public_author_js(root):
                return self.public_owner if on_public and self._root_of(root) == root else None
            if expr == K.present_js(K.public_more_btn_js(root)):
                return self._public_more(root)
            if expr == K.public_has_subs_js(root):
                if not on_public or self._root_of(root) != root:
                    return None
                return bool(self._public_batches(root)) if self.public_has_subs == "auto" else self.public_has_subs
            if expr == K.public_subs_js(root):
                if not on_public or self._root_of(root) != root:
                    return None
                if self.public_dom is not None:
                    return self.public_dom
                if self.public_slow:
                    self.public_slow -= 1
                    return "[]" if not self.public_shown.get(root) else json.dumps(self.public_shown[root][:-1])
                return json.dumps(self.public_shown.get(root, []), ensure_ascii=False)
        for cid in self._ids():
            open_here = self.reply_for == cid and self.input_appears
            if expr == K.present_js(K.comment_el_js(cid)):
                return cid not in self.no_el
            if expr == K.present_js(K.reply_btn_js(cid)):
                return self.reply_buttons
            if expr == K.present_js(K.input_js(cid)):
                return open_here
            if expr == K.input_target_js(cid):
                return (cid if self.target_shown is None else self.target_shown) if open_here else None
            if expr == K.input_placeholder_js(cid):
                if not open_here:
                    return None
                return self.placeholder_shown if self.placeholder_shown is not None else f"回复 {self._raw(cid)['authorName']}："
            if expr == K.input_text_js(cid):
                if not open_here:
                    return None
                return self.input_shown if self.input_shown is not None else self.input_text
            if expr == K.send_ready_js(cid):
                return open_here and bool(self.input_text) and self.send_ready
        return None

    def _public_more(self, root):
        return (self.location.startswith(K.PHOTO_URL) and not self.public_missing
                and self.public_idx.get(root, 0) < len(self._public_batches(root)))

    def _public_batches(self, root):
        """公开页上 root 下面每点一次「查看更多回复」画出来的几批楼中楼：public_subs 里有就用它；没有就照抄评论管理页的楼中楼
        （每页一批，换成公开页的形状）。照抄时号主自己写的不抄：评论管理页上的号主回复是用来测评论管理页那一步复查的，
        公开页上的号主回复要测的话直接放进 public_subs。"""
        if root in self.public_subs:
            return self.public_subs[root]
        out = []
        for page in self.subs.get(root, []):
            batch = [self._as_public(r, root) for r in rows_of(page) if r.get("authorId") != OWNER]
            if batch:
                out.append(batch)
        return out

    def _as_public(self, raw, root):
        """评论管理页的一条楼中楼换成公开页的形状（作者 id 前面加 3x；replyTo 是它回的那条的作者）。"""
        to = str(raw.get("replyToCommentId") or 0)
        target = self._raw(root if to == "0" else to)
        return {"commentId": str(raw["commentId"]), "authorId": f"3x{raw.get('authorId')}",
                "content": raw.get("content") or "", "timestamp": raw.get("timestamp"),
                "replyTo": f"3x{target.get('authorId')}" if target else ""}

    def _public_thread(self, root):
        """要往公开页 root 下面加楼中楼时用：没有 public_subs 就先把照抄的几批定下来（至少一批）。"""
        if root not in self.public_subs:
            self.public_subs[root] = self._public_batches(root) or [pub_page([])]
        return self.public_subs[root]

    def click(self, js):
        self.actions.append(("click", js))
        proot = next((r for r in self._ids() if js == K.public_more_btn_js(r)), None)
        if proot is not None:
            if not self._public_more(proot):
                return False
            idx = self.public_idx.get(proot, 0)
            if idx == self.public_fail_at:
                raise CdpError("Runtime.evaluate", "页面脚本出错")
            self.public_idx[proot] = idx + 1
            if idx in self.public_never:
                return True                             # 点到了，这一批却一直没画出来
            if self.public_paged:
                self.public_shown[proot] = []
            self.public_shown.setdefault(proot, []).extend(self._public_batches(proot)[idx])
            return True
        for cid in self._ids():
            if js == K.reply_btn_js(cid):
                if not self.reply_buttons:
                    return False
                self.reply_for = cid
                return True
            if js == K.input_js(cid):
                if self.reply_for == cid and self.input_appears:
                    self.focused = True
                    return True
                return False
        return False

    def insert_text(self, text):
        self.actions.append(("insert_text", text))
        self.typed.append(text)
        if self.focused:
            self.input_text += text

    def _post(self):
        self.press_mark = (len(self.opened), len(self.actions))
        self.posted.append(self.input_text)
        if self.send_error:
            raise self.send_error
        if self.add_hits is not None:
            hits = self.add_hits
        else:
            hits = [resp(K.ADD, self.add_body, status=self.add_status, post=self.add_post)]
            data = self.add_body.get("data") if isinstance(self.add_body, dict) else None
            new_id = (data or {}).get("commentId") if isinstance(data, dict) else None
            ok = new_id and self.add_body.get("result") == 1 and self.add_status == 200
            if ok and self.public_lands:
                self._land_public(self.reply_for, str(new_id), self.input_text)
            if ok and self.lands:
                self._land(self.reply_for, str(new_id), self.input_text)
        if self.after_add:
            self.after_add()
        return hits

    def _land(self, cid, new_id, text):
        """新回复（回的是 cid）出现在 cid 那一串楼中楼里：cid 是楼中楼时在它的根评论下面。"""
        root = self._root_of(cid)
        new = sub(new_id, author=OWNER, to=0 if root == cid else int(cid), content=text)
        pages = self.subs.setdefault(root, [sub_page([])])
        pages[-1]["data"]["list"].append(new)
        self._raw(root)["subCommentCount"] = (self._raw(root).get("subCommentCount") or 0) + 1

    def _land_public(self, cid, new_id, text):
        """新回复出现在公开作品页那串楼中楼里（公开页的形状，作者用公开 id）。"""
        root = self._root_of(cid)
        row = pub_sub(self.public_id or new_id, author=self.public_author or self.public_owner or PUB_OWNER,
                      content=text if self.public_content is None else self.public_content, ts=self.public_ts)
        if self.public_land_after:
            self.public_late = (root, row)
        else:
            self._public_thread(root)[-1].append(row)

    def click_capture(self, js, paths):
        self.actions.append(("click_capture", js))
        for cid in self._ids():
            if js == K.send_btn_js(cid):
                if not self.send_button or self.reply_for != cid:
                    return None
                return self._post()
        root = next((r for r in self.subs if js == K.expand_btn_js(r)), None)
        if root is not None:
            idx = self.sub_idx.get(root, 0)
            if idx >= len(self.subs[root]):
                return None                                  # 读完了：「展开」没有了
            self.sub_idx[root] = idx + 1
            asked = (parse_qs(urlsplit(self.location).query).get("photoId") or [""])[0]
            request = {"commentId": 9 if self.wrong_post else int(root), "photoId": asked}
            if idx:
                request["pcursor"] = "1794996300000"
            return [resp(K.SUBS, self.subs[root][idx], post=json.dumps(request))]
        if js != K.VIDEO_BTN_JS or self.no_video_button:
            return None
        if self.no_photos_response:
            return []
        body = {"result": 1, "message": "成功", "data": {"photoList": self.photos, "pcursor": 1794994928209,
                                                         "totalCount": len(self.photos)}}
        return [r for r in [self._r(K.PHOTOS, body)] if urlsplit(r["url"]).path in paths]

    def eval_capture(self, expr, paths):
        self.actions.append(("eval", expr))
        asked = (parse_qs(urlsplit(self.location).query).get("photoId") or [""])[0]
        pages = self.pages.get(asked, [])
        nxt = self.cursor + 1
        if expr != K.SCROLL_COMMENTS_JS or nxt >= len(pages):
            return []
        self.cursor = nxt
        return [self._r(K.COMMENTS, pages[nxt])]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def world():
    return World()


def make(world, **kw):
    pool = FakePool(world)
    sleeps, rands = [], []

    def rand(a, b):
        rands.append((a, b))
        return 5.5

    kw.setdefault("clock", Clock())                                     # 时钟不走：页面间隔的差额恒为整个间隔（用真时钟会差几微秒）
    kw.setdefault("now", lambda: WALL)
    client = KuaishouClient(pool, sleep=sleeps.append, rand=rand, **kw)
    client.import_session(copy.deepcopy(STATE))
    client.sleeps, client.rands, client.fake_pool = sleeps, rands, pool
    return client


# ---------------------------------------------------------------- 映射

def test_map_photo_from_sample():
    got = map_photo(photo(7))
    assert got == {"exportId": "3xp007", "createTime": 1794994928, "commentCount": 10,
                   "desc": {"description": "作品7", "media": [{"coverUrl": "https://img.example/7.jpg"}]},
                   "link": "https://www.kuaishou.com/short-video/3xp007", "likeCount": 5, "readCount": 219}
    assert isinstance(got["exportId"], str) and isinstance(got["createTime"], int)
    # 样本原样（占位值）也映射得出来
    raw = sample_body(fx("posts"), K.PHOTOS)["data"]["photoList"][0]
    assert map_photo(raw)["exportId"] == raw["photoId"]
    assert map_photo(raw)["readCount"] == 212


def test_map_comment_from_sample():
    raw = comment(1000000000001, author=1234567890, content="你好[微笑]", subCommentCount=3)
    got = map_comment(raw, str(OWNER))
    assert got["commentId"] == "1000000000001" and got["username"] == "1234567890"
    assert isinstance(got["commentId"], str) and isinstance(got["username"], str)
    assert got["commentNickname"] == "用户1000000000001" and got["commentContent"] == "你好[微笑]"
    assert got["commentHeadurl"] == "https://img.example/head.jpg"
    assert got["commentCreatetime"] == 1794996223                    # 毫秒 → 秒
    assert got["commentLikeCount"] == 2 and got["replyCount"] == 3
    assert got["isAuthor"] is False and got["images"] == []
    assert got["ipLocation"] == "" and got["rootCommentId"] == "" and got["levelTwoComment"] == []
    assert got["targetCommentId"] == ""                              # replyToCommentId 是 0
    # 样本原样也映射得出来；没给回复数是 None，不当 0
    sample = sample_body(fx("comments"), K.COMMENTS)["data"]["list"][0]
    assert map_comment(sample, "x")["commentId"] == str(sample["commentId"])
    assert map_comment(dict(raw, subCommentCount=None), "x")["replyCount"] is None
    # 回的是别的评论：带上它的 id；没有这个键也是 ""
    assert map_comment(dict(raw, replyToCommentId=1000000000009), "x")["targetCommentId"] == "1000000000009"
    assert map_comment({k: v for k, v in raw.items() if k != "replyToCommentId"}, "x")["targetCommentId"] == ""
    # 表情包贴图有图片网址就放一个
    sticker = {"width": 100, "height": 100, "url": "https://img.example/sticker.png"}
    assert map_comment(dict(raw, emotion=sticker), "x")["images"] == ["https://img.example/sticker.png"]


def test_map_comment_owner_is_self():
    raw = comment(1000000000002, author=OWNER)
    mine = map_comment(raw, str(OWNER))
    assert mine["isAuthor"] is True and mine["username"] == str(OWNER)
    assert map_comment(raw, "")["isAuthor"] is False                 # 不知道自己是谁时不乱认


# ---------------------------------------------------------------- 读作品

def test_list_posts_opens_comment_page_and_clicks_video_button(world):
    client = make(world)
    got = client.list_posts(page_size=10)
    assert world.opened == [K.COMMENT_PAGE_URL]                      # 不带 photoId
    assert world.actions == [("click_capture", K.VIDEO_BTN_JS)]      # 只点「选择视频」，不自己发请求
    assert len(got) == 10 and got[0]["exportId"] == "3xp000" and got[9]["exportId"] == "3xp009"
    assert got[0]["link"] == "https://www.kuaishou.com/short-video/3xp000"
    assert len(client.list_posts()) == 20                            # 默认 20
    assert client.fake_pool.keys[0] == ("kuaishou:acct-kuaishou-test", "acct-kuaishou-test")


def test_list_posts_account_without_works_is_empty(world):
    world.no_home_photo, world.no_photos_response = True, True
    assert make(world).list_posts() == []
    world.photos = []
    world.no_photos_response = False
    assert make(world).list_posts() == []                            # 响应在、列表空：同样不报错


# ---------------------------------------------------------------- 读评论

def test_list_comments_opens_work_page_by_photo_id(world):
    client = make(world)
    client.configure({"sync": {"comment_pages": 1}})
    got = client.list_comments("3xab")
    assert world.opened == [K.COMMENT_PAGE_URL + "?photoId=3xab"]
    assert [c["commentId"] for c in got] == [str(1000 + i) for i in range(10)]
    assert all(c["levelTwoComment"] == [] for c in got) and not world.actions
    # 号主自己写的一级评论照常映射（isAuthor 为真，service 会跳过）
    world.pages["3xab"] = [{"result": 1, "data": {"list": [comment(1, author=OWNER), comment(2)]}}]
    mine, other = client.list_comments("3xab")
    assert mine["isAuthor"] is True and other["isAuthor"] is False
    # 特殊字符的作品 id 要转义
    world.opened.clear()
    with pytest.raises(ChannelsError):
        client.list_comments("a b&c")
    assert world.opened == [K.COMMENT_PAGE_URL + "?photoId=a%20b%26c"]


def test_list_comments_reads_up_to_comment_pages(world):
    client = make(world)                                              # 默认 comment_pages=3
    got = client.list_comments("3xab")
    assert len(world.opened) == 1                                     # 打开 1 次
    assert [a[0] for a in world.actions] == ["eval", "eval"]          # 滚动 2 次
    assert all(a[1] == K.SCROLL_COMMENTS_JS for a in world.actions)
    assert len(got) == 24 and got[-1]["commentId"] == "3003"          # 三页：1000–1009、2000–2009、3000–3003
    world.pages["3xab"] = [comment_page(10 * i, 5) for i in range(1, 8)]
    world.actions.clear()
    client.configure({"sync": {"comment_pages": 5}})
    assert len(client.list_comments("3xab")) == 25
    assert len(world.actions) == 4


def test_list_comments_stops_when_scroll_brings_nothing(world):
    world.pages["3xab"] = [comment_page(1000, 10)]                    # 有 pcursor，但滚了没有新的一页
    client = make(world)
    got = client.list_comments("3xab")
    assert len(got) == 10 and len(world.actions) == 1
    # 最后一页没有 pcursor：不滚
    world.pages["3xab"] = [comment_page(1000, 3, pcursor=None)]
    world.actions.clear()
    assert len(client.list_comments("3xab")) == 3 and world.actions == []
    # 去重：同一条评论两页都出现只算一条
    world.pages["3xab"] = [comment_page(1000, 5), comment_page(1003, 5, pcursor=None)]
    assert [c["commentId"] for c in client.list_comments("3xab")] == [str(1000 + i) for i in range(8)]


def test_list_comments_missing_response_fails_only_this_work(world):
    client = make(world)
    with pytest.raises(ChannelsError) as e:                           # 作品 id 不对／已删除：没有 commentList 响应
        client.list_comments("nosuchwork")
    assert type(e.value) is ChannelsError and e.value.code is None
    world.no_comment_response = True
    with pytest.raises(ChannelsError) as e:
        client.list_comments("3xab")
    assert type(e.value) is ChannelsError and e.value.code is None
    world.no_comment_response = False                                 # 接着读别的作品照常
    world.pages["other"] = [comment_page(5, 2, pcursor=None)]
    assert len(client.list_comments("other")) == 2
    # 平台回了一般错误码：同样只是这个作品失败
    world.override[K.COMMENTS] = {"result": 100, "message": "出错了"}
    with pytest.raises(ChannelsError) as e:
        client.list_comments("3xab")
    assert type(e.value) is ChannelsError and e.value.code is None and "快手返回错误 100：出错了" in str(e.value)


# ---------------------------------------------------------------- 登录、风控、身份

def test_redirect_to_login_is_auth_expired(world):
    world.login_url = LOGIN_URL
    client = make(world)
    for call in (lambda: client.list_posts(), lambda: client.list_comments("3xab"), client.check_login, client.ping):
        with pytest.raises(AuthExpired) as e:
            call()
        assert str(e.value) == K.LOGIN_LOST
    world.login_url = ""
    world.account = {"result": 109, "message": "未登录"}              # ACCOUNT 109、110 同样
    for result in K.LOGIN_RESULTS:
        world.account = {"result": result, "message": "未登录"}
        with pytest.raises(AuthExpired) as e:
            make(world).list_posts()
        assert str(e.value) == K.LOGIN_LOST


@pytest.mark.parametrize("change, route", [
    ({"login_url": LOGIN_URL}, "页面停在登录页（passport.kuaishou.com）"),
    ({"account": {"result": 109, "message": "未登录"}}, f"接口 {K.ACCOUNT} 回 result=109"),
    ({"account": {"result": 1, "data": {"userId": 0}}}, f"接口 {K.ACCOUNT} 回 result=1，但没有 userId"),
    ({"subs": {"1001": [{"result": 110, "message": "未登录"}]}}, f"接口 {K.SUBS} 回 result=110"),
])
def test_login_lost_logs_route_and_code_only(world, caplog, change, route):
    """判登录失效时记一行 WARNING：哪条路、结果码、北京时间；不带 cookie、userId、昵称、会话、网址参数（主会话）。"""
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=1))]
    for k, v in change.items():
        setattr(world, k, v)
    caplog.set_level(logging.WARNING, logger=K.__name__)
    with pytest.raises(AuthExpired):
        make(world).list_comments("3xab")
    lines = [r.getMessage() for r in caplog.records if r.name == K.__name__ and r.levelno == logging.WARNING]
    assert len(lines) == 1
    head = "快手判登录失效（北京时间 "
    assert lines[0].startswith(head) and lines[0].endswith("）：" + route)
    stamp = datetime.datetime.strptime(lines[0][len(head):len(head) + 19], "%Y-%m-%d %H:%M:%S")
    beijing = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(hours=8)
    assert abs((beijing - stamp).total_seconds()) < 120
    for secret in ("s3cret", "api_st", str(OWNER), "我的号", "acct-kuaishou-test", "sid=", "未登录", "?"):
        assert secret not in caplog.text


def test_abnormal_account_is_risk_control(world):
    world.account = {"result": K.ABNORMAL_RESULT, "message": "异常"}
    client = make(world)
    with pytest.raises(RiskControl) as e:
        client.list_posts()
    assert str(e.value) == K.ABNORMAL_TEXT and e.value.code == K.ABNORMAL_RESULT
    client.check_login()                                              # 要验证说明号还登着，不当作失效
    with pytest.raises(RiskControl):
        client.ping()                                                 # ping 照实往外抛
    # 停在验证页（只看域名和路径，不看参数）
    world.account = {"result": 1, "data": {"userId": OWNER}}
    world.login_url = "https://cp.kuaishou.com/captcha/verify?x=1"
    with pytest.raises(RiskControl) as e:
        make(world).list_posts()
    assert str(e.value) == K.RISK_TEXT and e.value.code is not None
    world.login_url = "https://cp.kuaishou.com/article/comment?photoId=login-captcha-verify"
    assert len(make(world).list_posts()) == 20                  # 参数里有这些字眼不算（没被当成验证页）


def test_check_login_reads_account_current(world):
    client = make(world)
    client.check_login()
    assert world.opened == [K.COMMENT_PAGE_URL]
    assert client.export_session()["uid"] == str(OWNER)
    world.account = {"result": 1, "data": {"userId": 8888888888}}     # 对不上
    with pytest.raises(AuthExpired) as e:
        client.check_login()
    assert str(e.value) == K.OTHER_ACCOUNT
    world.account = {"result": 1, "data": {"userId": OWNER}}
    world.no_account_response = True                                  # 页面没发 account/current：读不到身份
    with pytest.raises(ChannelsError) as e:
        client.check_login()
    assert type(e.value) is ChannelsError and e.value.code is None
    # 会话里没有 uid：第一次读到的记下来；读评论前先读身份
    world.no_account_response = False
    fresh = make(world)
    fresh.import_session({**STATE, "uid": ""})
    assert fresh.finder_username == str(OWNER) and fresh.export_session()["uid"] == str(OWNER)
    assert fresh.nickname == "我的号"


def test_ping_skips_page_within_10_minutes(world):
    clock = Clock()
    client = KuaishouClient(FakePool(world), sleep=lambda s: None, clock=clock, rand=lambda a, b: 5.5)
    client.import_session(copy.deepcopy(STATE))
    client.list_posts()
    n = len(world.opened)
    clock.t += 599
    client.ping()
    assert len(world.opened) == n                                     # 不到 10 分钟：不开页面
    clock.t += 2                                                      # 距上次成功共 601 秒
    client.ping()
    assert world.opened[n:] == [K.COMMENT_PAGE_URL]
    clock.t += 10
    client.ping()
    assert len(world.opened) == n + 1                                 # ping 成功也算最近一次成功读页面


def test_read_when_browser_busy(world):
    client = make(world)
    client.fake_pool.busy = True
    for call in (lambda: client.list_posts(), lambda: client.list_comments("3xab"), client.check_login, client.ping):
        with pytest.raises(BrowserBusyError) as e:
            call()
        assert e.value.code is None and str(e.value) == K.BUSY_TEXT
    assert not world.opened
    client.fake_pool.busy, client.fake_pool.error = False, CdpError("launch", "起不来")
    with pytest.raises(ChannelsError) as e:                           # 其他浏览器错误
        client.list_posts()
    assert type(e.value) is ChannelsError and e.value.code is None


# ---------------------------------------------------------------- 节奏、会话、不自己发请求

def test_pages_are_spaced_3_to_8_seconds(world):
    client = make(world)
    client.list_posts()
    assert client.sleeps == [] and client.rands == []                 # 第一次打开不停
    client.list_comments("3xab")                                      # 又打开页面：先停 rand(3, 8)
    assert client.rands[0] == K.PAGE_GAP == (3, 8)
    assert client.sleeps[0] == 5.5
    assert len(world.opened) == 2 and client.sleeps.count(5.5) == len(client.sleeps) == 1


def test_session_roundtrip_and_cookies(world):
    client = make(world)
    state = client.export_session()
    assert set(state) == {"cookies", "profile", "uid", "nickname"}
    assert state["cookies"] == STATE["cookies"] and state["profile"] == "acct-kuaishou-test"
    assert client.platform == "kuaishou" and client.finder_username == str(OWNER) and client.nickname == "我的号"
    world.jar = [{"name": "kuaishou.web.cp.api_st", "value": "fresh", "domain": ".kuaishou.com", "path": "/", "size": 9},
                 {"name": "other", "value": "1", "domain": ".example.com", "path": "/"}]
    client.list_posts()
    cookies = client.export_session()["cookies"]
    assert cookies == [{"name": "kuaishou.web.cp.api_st", "value": "fresh", "domain": ".kuaishou.com", "path": "/"}]
    assert client.fake_pool.cookie_args[0][0]["value"] == "s3cret"    # 开浏览器时带的是库里的 cookie
    client.release_browser()
    assert client.fake_pool.closed == ["kuaishou:acct-kuaishou-test"]


def test_configure_reads_sync_settings():
    client = KuaishouClient()
    assert client.comment_pages == 3 and client.reply_sub_comments is False
    client.configure({"sync": {"comment_pages": 5, "reply_sub_comments": True}})
    assert client.comment_pages == 5 and client.reply_sub_comments is True
    client.configure({})
    assert client.comment_pages == 3 and client.reply_sub_comments is False
    client.configure({"sync": {"comment_pages": "x"}})
    assert client.comment_pages == 3


def test_never_sends_requests_itself(world):
    client = make(world)
    assert not hasattr(FakePage(world), "fetch")
    client.check_login()
    client.list_posts()
    client.list_comments("3xab")
    scripts = [a[1] for a in world.actions if a[0] in ("evaluate", "eval", "click", "click_capture")]
    scripts += [K.VIDEO_BTN_JS, K.SCROLL_COMMENTS_JS]
    assert scripts
    for script in scripts:
        for banned in ("$http", "fetch(", "XMLHttpRequest"):
            assert banned not in script
    assert not any(a[0] == "insert_text" for a in world.actions)      # 读的一半不输入任何文字
    assert K.VIDEO_BTN_JS == "document.querySelector('.comment__header__video-btn')"
    assert ".el-main" in K.SCROLL_COMMENTS_JS and "scroll" in K.SCROLL_COMMENTS_JS


def test_list_posts_button_missing_with_works_is_error(world):
    # 号上有作品（home 里有 photo），但找不到「选择视频」按钮：不能当成「没有作品」返回 []
    world.no_video_button = True
    with pytest.raises(ChannelsError) as e:
        make(world).list_posts()
    assert type(e.value) is ChannelsError and e.value.code is None
    assert str(e.value) == "点「选择视频」后页面没有取作品列表"
    # 点了但页面没有取 photoList：同样是错
    world.no_video_button, world.no_photos_response = False, True
    with pytest.raises(ChannelsError) as e:
        make(world).list_posts()
    assert type(e.value) is ChannelsError and e.value.code is None
    # home 里没有 photo（没发过作品）：照旧是 []
    world.no_home_photo = True
    assert make(world).list_posts() == []


# ---------------------------------------------------------------- 楼中楼

def threads_page(*rows, pcursor=None):
    data = {"list": list(rows)}
    if pcursor is not None:
        data["pcursor"] = pcursor
    return {"result": 1, "message": "成功", "data": data}


def many_threads(world, n=25):
    """n 条一级评论（1000…），每条一个楼中楼；一页读完。"""
    world.pages["3xab"] = [threads_page(*[comment(1000 + i, subCommentCount=1) for i in range(n)])]
    for i in range(n):
        world.subs[str(1000 + i)] = [sub_page([sub(5000 + i)])]


def test_expands_threads_with_replies_on_same_page(world):
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=2), comment(1002))]
    world.subs["1001"] = [sub_page([sub(2001), sub(2002, author=OWNER, to=2001)])]
    client = make(world)
    got = client.list_comments("3xab")
    assert len(world.opened) == 1                                           # 同一页上点，不再打开
    assert world.actions == [("click_capture", K.expand_btn_js("1001"))]    # 只点有楼中楼的一串
    c1, c2 = got
    assert [s["commentId"] for s in c1["levelTwoComment"]] == ["2001", "2002"]
    assert c1["levelTwoComment"][1]["isAuthor"] is True and c1["levelTwoComment"][1]["username"] == str(OWNER)
    assert c1["repliesRead"] is True and c1["replyCount"] == 2
    assert c2["levelTwoComment"] == [] and "repliesRead" in c2              # 没有楼中楼：读全了（空）
    assert world.sub_idx == {"1001": 1}


def test_expand_with_wrong_request_body_is_incomplete(world):
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=2))]
    world.subs["1001"] = [sub_page([sub(2001)], more=True), sub_page([sub(2002)])]
    world.wrong_post = True                                                 # 响应对应的请求体里 commentId 是 c9
    client = make(world)
    (c1,) = client.list_comments("3xab")
    assert "repliesRead" not in c1 and c1["levelTwoComment"] == []          # 对不上的响应不用
    assert len([a for a in world.actions if a[0] == "click_capture"]) == 1  # 不再点
    # 响应没带请求体：同样对不上
    world.actions.clear()
    world.wrong_post = False
    real = world.click_capture

    def no_post(js, paths):
        hits = real(js, paths)
        for h in hits or []:
            h.pop("post", None)
        return hits

    world.click_capture = no_post
    (c1,) = client.list_comments("3xab")
    assert "repliesRead" not in c1 and c1["levelTwoComment"] == []
    assert len([a for a in world.actions if a[0] == "click_capture"]) == 1


def test_expands_at_most_20_threads_per_work(world):
    many_threads(world, 25)
    client = make(world)
    got = client.list_comments("3xab")
    assert K.MAX_EXPAND_PER_POST == 20
    assert [a[1] for a in world.actions] == [K.expand_btn_js(str(1000 + i)) for i in range(20)]
    assert all(c["repliesRead"] is True and len(c["levelTwoComment"]) == 1 for c in got[:20])
    assert all("repliesRead" not in c and c["levelTwoComment"] == [] for c in got[20:])


def test_expand_clicks_up_to_comment_pages_per_thread(world):
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=5))]
    world.subs["1001"] = [sub_page([sub(2001)], more=True), sub_page([sub(2002)], more=True),
                          sub_page([sub(2003)], more=True), sub_page([sub(2004)])]
    client = make(world)
    client.configure({"sync": {"comment_pages": 2}})
    (c1,) = client.list_comments("3xab")
    assert len([a for a in world.actions if a[0] == "click_capture"]) == 2   # 点两次，还有更多：算没读全
    assert [s["commentId"] for s in c1["levelTwoComment"]] == ["2001", "2002"]
    assert "repliesRead" not in c1
    # 读到的那部分也能由 list_replies 给出（没读全：带着部分）
    with pytest.raises(IncompleteReplies) as e:
        client.list_replies("1001", 5)
    assert [s["commentId"] for s in e.value.replies] == ["2001", "2002"]
    # 条数比回复数少（读完了但不够）也算没读全
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=3))]
    world.subs["1001"] = [sub_page([sub(2001)])]
    (c1,) = client.list_comments("3xab")
    assert "repliesRead" not in c1


def test_expand_clicks_are_spaced_1_to_3_seconds(world):
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=2), comment(1002, subCommentCount=1))]
    world.subs["1001"] = [sub_page([sub(2001)], more=True), sub_page([sub(2002)])]
    world.subs["1002"] = [sub_page([sub(2003)])]
    client = make(world)
    client.list_comments("3xab")
    assert K.EXPAND_GAP == (1, 3)
    assert len([a for a in world.actions if a[0] == "click_capture"]) == 3
    assert client.rands == [(1, 3), (1, 3)]             # 第一次点前不停；之后每次点（含换一串）前各停一次
    assert client.sleeps == [5.5, 5.5]


def test_expand_waits_for_button_that_is_not_drawn_yet(world):
    # 页面刚打开，「展开」还没画出来：前几次点不到，补等几次之后点到了，照常读到
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=1))]
    world.subs["1001"] = [sub_page([sub(2001)])]
    real = world.click_capture
    calls = []

    def late(js, paths):
        calls.append(js)
        return None if len(calls) <= 2 else real(js, paths)

    world.click_capture = late
    client = make(world)
    (c1,) = client.list_comments("3xab")
    assert len(calls) == 3 and client.sleeps == [K.EXPAND_FIND_STEP] * 2
    assert c1["repliesRead"] is True and [s["commentId"] for s in c1["levelTwoComment"]] == ["2001"]
    # 一直点不到：补等 EXPAND_FIND_TRIES 次就放弃，这串算没读全
    world.click_capture = real
    world.actions.clear()
    client.sleeps.clear()
    world.subs.clear()
    (c1,) = client.list_comments("3xab")
    assert len([a for a in world.actions if a[0] == "click_capture"]) == 1 + K.EXPAND_FIND_TRIES
    assert [s for s in client.sleeps if s != 5.5] == [K.EXPAND_FIND_STEP] * K.EXPAND_FIND_TRIES   # 5.5 是打开页面前的间隔
    assert "repliesRead" not in c1 and c1["levelTwoComment"] == []


def test_expand_waits_only_once_per_page(world):
    # 两串都点不到「展开」：第一串补等一轮，第二串不再补等（同一个页面，第一轮没等到就别再等）
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=1), comment(1002, subCommentCount=1))]
    client = make(world)
    got = client.list_comments("3xab")
    clicks = [a[1] for a in world.actions if a[0] == "click_capture"]
    assert clicks == [K.expand_btn_js("1001")] * (1 + K.EXPAND_FIND_TRIES) + [K.expand_btn_js("1002")]
    assert client.sleeps == [K.EXPAND_FIND_STEP] * K.EXPAND_FIND_TRIES
    assert all("repliesRead" not in c for c in got)


@pytest.mark.parametrize("result, kind", [(109, AuthExpired), (110, AuthExpired), (119120, RiskControl)])
def test_expand_login_lost_or_abnormal_is_raised_not_swallowed(world, result, kind):
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=1))]
    world.subs["1001"] = [{"result": result, "message": "x"}]
    with pytest.raises(kind) as e:
        make(world).list_comments("3xab")
    assert type(e.value) is kind
    # 一般错误码只是这一串没读全
    world.subs["1001"] = [{"result": 100, "message": "x"}]
    (c1,) = make(world).list_comments("3xab")
    assert "repliesRead" not in c1 and c1["levelTwoComment"] == []


def test_list_replies_uses_threads_read_in_list_comments(world):
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=2))]
    world.subs["1001"] = [sub_page([sub(2001), sub(2002, author=OWNER, to=2001)])]
    client = make(world)
    client.list_comments("3xab")
    n_opened, n_actions = len(world.opened), len(world.actions)
    got = client.list_replies("1001", 2)
    assert [s["commentId"] for s in got] == ["2001", "2002"]
    assert len(world.opened) == n_opened and len(world.actions) == n_actions     # 不打开新页面
    got[0]["commentContent"] = "改了"
    assert client.list_replies("1001", 2)[0]["commentContent"] != "改了"           # 给的是副本
    with pytest.raises(IncompleteReplies):                                         # 回复数比读到的多
        client.list_replies("1001", 3)
    assert len(world.opened) == n_opened


def test_list_replies_opens_page_for_thread_not_expanded(world):
    many_threads(world, 25)
    client = make(world)
    client.list_comments("3xab")
    assert len(world.opened) == 1 and len(world.actions) == 20
    world.actions.clear()
    got = client.list_replies("1024", 1)                                           # 第 25 串，上次没点
    assert [s["commentId"] for s in got] == ["5024"]
    assert world.opened[1:] == [K.COMMENT_PAGE_URL + "?photoId=3xab"]              # 打开那个作品的页面
    assert [a[1] for a in world.actions if a[0] == "click_capture"] == [K.expand_btn_js("1024")]   # 只点这一串
    world.actions.clear()
    assert [s["commentId"] for s in client.list_replies("1024", 1)] == ["5024"]    # 记下了：不再打开
    assert len(world.opened) == 2 and not world.actions


def test_list_replies_finds_thread_on_later_comment_page(world):
    world.pages["3xab"] = [threads_page(comment(1001), pcursor="c1"),
                           threads_page(comment(1002, subCommentCount=1))]
    world.subs["1002"] = [sub_page([sub(2001)])]
    client = make(world)
    client.configure({"sync": {"comment_pages": 1}})                     # 列表只读一页：1002 没读到
    client.list_comments("3xab")
    client._post_of["1002"] = "3xab"                                     # 假设它是上次别的同步里见过的
    client.configure({"sync": {"comment_pages": 2}})
    assert [s["commentId"] for s in client.list_replies("1002", 1)] == ["2001"]      # 滚一次找到它
    assert [a[0] for a in world.actions if a[0] == "eval"] == ["eval"]


def test_list_replies_unknown_comment_is_incomplete(world):
    client = make(world)
    with pytest.raises(IncompleteReplies) as e:
        client.list_replies("777", 1)
    assert str(e.value) == "这条评论的楼中楼还没读过" and e.value.replies == [] and e.value.code is None
    assert not world.opened
    # 知道在哪个作品，但页面上已经找不到这条评论：同样是没读过，不报别的错
    client._post_of["777"] = "3xab"
    with pytest.raises(IncompleteReplies) as e:
        client.list_replies("777", 1)
    assert e.value.replies == []


def test_switch_off_returns_only_root_comments(world):
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=3))]
    world.subs["1001"] = [sub_page([sub(2001), sub(2002, author=OWNER, to=2001), sub(2003)])]
    client = make(world)
    got = client.list_comments("3xab")
    assert [c["commentId"] for c in got] == ["1001"] and got[0]["rootCommentId"] == ""
    assert len(got[0]["levelTwoComment"]) == 3


def test_switch_on_adds_sub_comment_rows_from_others(world):
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=3))]
    world.subs["1001"] = [sub_page([sub(2001), sub(2002, author=OWNER, to=2001), sub(2003)])]
    client = make(world)
    client.configure({"sync": {"reply_sub_comments": True}})
    got = client.list_comments("3xab")
    assert [c["commentId"] for c in got] == ["1001", "2001", "2003"]                # 号主的 2002 不成行
    s1, s3 = got[1], got[2]
    assert s1["rootCommentId"] == "1001" and s1["targetCommentId"] == "1001"        # replyToCommentId 是 0：填根 id
    assert [t["commentId"] for t in s1["levelTwoComment"]] == ["2002"] and s1["replyCount"] == 1
    assert s1["repliesRead"] is True and s1["isAuthor"] is False
    assert s3["levelTwoComment"] == [] and s3["replyCount"] == 0 and s3["repliesRead"] is True
    # 号主在回别的楼中楼：不算回过这一条
    world.subs["1001"] = [sub_page([sub(2001), sub(2002, author=OWNER, to=2001), sub(2003, to=2001)])]
    got = client.list_comments("3xab")
    assert [c["commentId"] for c in got] == ["1001", "2001", "2003"]
    assert got[2]["targetCommentId"] == "2001"                                      # 别人回 2001：目标就是 2001


def test_switch_on_owner_reply_to_other_sub_does_not_mark_this_one(world):
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=3))]
    world.subs["1001"] = [sub_page([sub(2001), sub(2003), sub(2002, author=OWNER, to=2001)])]
    client = make(world)
    client.configure({"sync": {"reply_sub_comments": True}})
    got = {c["commentId"]: c for c in client.list_comments("3xab")}
    assert [t["commentId"] for t in got["2001"]["levelTwoComment"]] == ["2002"]     # 号主回的是 2001
    assert got["2003"]["levelTwoComment"] == [] and got["2003"]["replyCount"] == 0   # 2003 没被回过
    # 没读全时：楼中楼行的回复数是 None、不带 repliesRead（service 转人工，不自动发）
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=5))]
    world.subs["1001"] = [sub_page([sub(2001)], more=True)]
    client.configure({"sync": {"comment_pages": 1, "reply_sub_comments": True}})
    rows = {c["commentId"]: c for c in client.list_comments("3xab")}
    assert rows["2001"]["replyCount"] is None and "repliesRead" not in rows["2001"]
    assert "repliesRead" not in rows["1001"]
    # 每条评论记下它在哪个作品（根评论和楼中楼都记）
    assert client._post_of["1001"] == "3xab" and client._post_of["2001"] == "3xab"


def test_thread_rows_direct():
    root = map_comment(comment(1001, subCommentCount=2), str(OWNER))
    subs = [map_comment(sub(2001), str(OWNER)), map_comment(sub(2002, author=OWNER, to=2001), str(OWNER))]
    rows = K.thread_rows(root, subs, True, str(OWNER))
    assert [r["commentId"] for r in rows] == ["2001"]
    assert rows[0]["rootCommentId"] == "1001" and rows[0]["targetCommentId"] == "1001"
    assert rows[0]["replyCount"] == 1 and rows[0]["repliesRead"] is True
    rows = K.thread_rows(root, subs, False, str(OWNER))
    assert rows[0]["replyCount"] is None and "repliesRead" not in rows[0]


# ---------------------------------------------------------------- 回复（一级评论和楼中楼）

WORK = K.COMMENT_PAGE_URL + "?photoId=3xab"
PUB = K.PHOTO_URL + "3xab"


def mapped(raw):
    return map_comment(raw, str(OWNER))


def sub_row(raw, root="1001"):
    """service 交给 reply 的楼中楼那一行：rootCommentId 是根评论 id。"""
    return dict(mapped(raw), rootCommentId=root, targetCommentId=str(raw.get("replyToCommentId") or root))


def one_thread(world, count=0, rows=None, more=False):
    """一级评论 1001（回复数 count）和 1002；rows 不为 None 时 1001 点「展开」得到这一页楼中楼。每次都从头来（清掉上次落下的回复）。"""
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=count), comment(1002))]
    world.subs.pop("1001", None)
    world.public_subs.pop("1001", None)
    if rows is not None:
        world.subs["1001"] = [sub_page(rows, more=more)]


def cp_actions(world):
    """评论管理页上的动作（去掉发送前复查、回读时在公开作品页上的读和点）。"""
    public = [K.public_item_js(r) for r in world._ids()]
    return [a for a in world.actions if not any(js in str(a[1]) for js in public)]


def scripts(world):
    return [a[1] for a in cp_actions(world) if a[0] in ("click", "click_capture", "evaluate")]


def no_touch(world):
    """还没点「回复」、没输入、没点「确认」。"""
    return not any(a[0] in ("click", "insert_text") for a in cp_actions(world)) and not world.typed and not world.posted


def not_sent(call, text=None, kind=ChannelsError):
    with pytest.raises(kind) as e:
        call()
    assert type(e.value) is kind and e.value.code == K.NOT_SENT
    if text is not None:
        assert str(e.value) == text
    return e.value


def unconfirmed(call, text):
    with pytest.raises(NeedsManualCheck) as e:
        call()
    assert type(e.value) is NeedsManualCheck and e.value.code is None and str(e.value) == text
    return e.value


def test_reply_success_after_readback_sees_new_id(world):
    one_thread(world)
    client = make(world)
    assert client.reply("3xab", mapped(comment(1001)), "谢谢喜欢") is None
    assert world.typed == ["谢谢喜欢"] and world.posted == ["谢谢喜欢"]
    assert world.opened.count(WORK) == 2                                     # 打开一次发，重新打开一次核对
    steps = [a for a in cp_actions(world) if a[0] in ("click", "click_capture", "insert_text")]
    assert steps == [("click", K.reply_btn_js("1001")), ("click", K.input_js("1001")), ("insert_text", "谢谢喜欢"),
                     ("click_capture", K.send_btn_js("1001")), ("click_capture", K.expand_btn_js("1001"))]
    assert client.sleeps.count(K.READBACK_TIMES[0]) == 1 and PUB not in readback_opened(world)   # 评论管理页看到了：不开公开页
    assert world.opened[0] == PUB                                            # 发送前先在公开页复查过
    # 所有选择器都限在这条评论里面；绝不碰评论区顶上号主新发评论的输入框和「发送」
    assert K.visible_inputs_js() in scripts(world)
    assert all(K.comment_el_js("1001") in js for js in scripts(world)
               if js not in (K.visible_inputs_js(), K.HIDE_FEEDBACK_JS))      # 藏问卷卡片只改它的样式，不点任何东西
    assert not any("author-comment-input" in js for js in scripts(world))
    assert all(a[0] in ("click", "click_capture", "evaluate", "insert_text", "eval") for a in world.actions)   # 没有按键、没有 fetch


def test_reply_constants_and_texts():
    assert (K.MAX_REPLY_CHARS, K.READY_WAIT, K.POLL_STEP, K.ADD_WAIT) == (254, 5.0, 0.5, 15)
    assert (K.READBACK_TIMES, K.READBACK_BUDGET, K.READBACK_DEADLINE, K.PUBLIC_FIND_WAIT, K.PUBLIC_TIME_SKEW) == (
        (5.0, 15.0, 25.0), 30.0, 40.0, 10.0, 60)
    assert (K.GRAPHQL, K.PHOTO_URL, K.PUBLIC_OPEN_WAIT) == ("/graphql", "https://www.kuaishou.com/short-video/", 10)
    assert K.PRECHECK_BUDGET == 25.0
    assert K.public_unread_text("读不到作品作者") == "在快手作品页上没法确认号主有没有回过这条评论（读不到作品作者），请到快手里查看"
    assert (K.PUBLIC_NO_ROOT, K.PUBLIC_NO_OWNER, K.PUBLIC_NO_TARGET, K.PUBLIC_NONE_READ, K.PUBLIC_NO_REPLY_TO) == (
        "作品页上没找到这条评论（不在第一屏，或页面没加载出来）", "读不到作品作者", "作品页上没找到要回的这条楼中楼",
        "页面说有回复，但一条也没读出来", "号主在这条之后回过楼中楼，分不清是不是回这条的")
    assert K.PUBLIC_PARTIAL.format(n=3) == "只读到 3 条回复，还有没展开的"
    assert K.PUBLIC_STUCK.format(n=1) == "只读到 1 条回复，点了「查看更多回复」没有画出新的"
    assert K.PUBLIC_ERROR.format(name="CdpError") == "作品页出错（CdpError）"
    assert K.NOT_SENT == -2 and K.ADD == "/rest/cp/creator/comment/add"
    assert K.EMPTY_TEXT == "回复内容是空的，这次没发"
    assert K.TOO_LONG_TEXT == "回复超过 254 个字符（快手的上限），这次没发"
    assert K.OWNER_REPLIED_TEXT == "已经回复过（号主在快手里回过这条评论），这次没发"
    assert K.NOT_FOUND_TEXT == "评论管理页上没找到这条评论，这次没发"
    assert K.NO_REPLY_BUTTON_TEXT == "评论管理页上点不到这条评论的「回复」，这次没发"
    assert K.NO_INPUT_TEXT == "点了「回复」，但回复框没有出来，这次没发"
    assert K.WRONG_TARGET_TEXT == "回复框里的回复对象不是这条评论，这次没发"
    assert K.INPUT_MISMATCH_TEXT == "回复框里的文字和要发的不一致，这次没发"
    assert K.SEND_NOT_READY_TEXT == "文字输进去了，但「确认」一直不能点，这次没发"
    assert K.SEND_GONE_TEXT == "「确认」按钮不见了，没有点下去，这次没发"
    assert K.NO_RESPONSE_TEXT == "点了确认，但没等到快手的回应，请到快手里查看这条评论有没有回复"
    assert K.UNCONFIRMED_TEXT == "快手回了发表成功，但重新打开没看到这条回复，请到快手里查看"
    assert K.ADD_NO_ID_TEXT == "快手回了发表成功，但响应里没有新回复的 id，没法自动核对，请到快手里查看"
    assert K.ADD_WRONG_TARGET_TEXT == "快手回了发表成功，但发出去的回复对象和这条评论对不上，请到快手里查看"
    assert K.ADD_WRONG_CONTENT_TEXT == "快手回了发表成功，但发出去的内容和稿子对不上，请到快手里查看"


@pytest.mark.parametrize("content, typed", [("第一行\n第二行", "第一行 第二行"), ("a\r\nb", "a b"),
                                            ("a\rb\u2028c\u2029d", "a b c d"), ("  你好  \n", "你好"),
                                            ("好😀", "好😀")])
def test_reply_flattens_newlines(world, content, typed):
    one_thread(world)
    make(world).reply("3xab", mapped(comment(1001)), content)
    assert world.typed == [typed] and world.posted == [typed]               # 绝不让输入框里出现换行（按回车会直接发出去）


def test_reply_over_254_utf16_units_not_sent(world):
    one_thread(world)
    client = make(world)
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "😀" * 127 + "a"), K.TOO_LONG_TEXT)
    assert not world.opened and not world.actions                           # 不打开页面
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "a" * 255), K.TOO_LONG_TEXT)
    client.reply("3xab", mapped(comment(1001)), "😀" * 127)                  # 127 个 emoji ＝ 254 个码元：照发
    assert world.typed == ["😀" * 127]
    world.typed.clear()
    one_thread(world)
    client.reply("3xab", mapped(comment(1001)), "a" * 254)
    assert world.typed == ["a" * 254]


@pytest.mark.parametrize("content", ["", "   ", "\n\r\n", None])
def test_reply_empty_not_sent(world, content):
    client = make(world)
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), content), K.EMPTY_TEXT)
    assert not world.opened
    not_sent(lambda: client.reply("3xab", dict(mapped(comment(1001)), commentId=""), "你好"), K.NO_ID_TEXT)
    assert not world.opened


def test_reply_comment_not_found_not_sent(world):
    one_thread(world)
    world.no_el = {"1001"}                                                  # 数据里有，页面上 comment_el_js 一直是 null
    client = make(world)
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.NOT_FOUND_TEXT)
    assert no_touch(world)
    # 页面读到的评论里没有这一条（公开页上也没有：先是「读不到」，使用者确认看过以后才轮到评论管理页说没找到）
    world.no_el = set()
    unread(lambda: client.reply("3xab", mapped(comment(9999)), "你好"), K.PUBLIC_NO_ROOT)
    not_sent(lambda: client.reply("3xab", mapped(comment(9999)), "你好", person_checked=True), K.NOT_FOUND_TEXT)
    assert no_touch(world)


def test_reply_wrong_target_not_sent(world):
    one_thread(world)
    world.target_shown = "c9"                                               # 回复框的回复对象不是这条
    client = make(world)
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.WRONG_TARGET_TEXT)
    assert world.typed == [] and world.posted == []
    assert ("click", K.input_js("1001")) not in world.actions               # 连回复框都没点


@pytest.mark.parametrize("shown", ["回复 别人：", "回复 用户1001的朋友：", "", "回复 用户1001"])
def test_reply_placeholder_name_mismatch_not_sent(world, shown):
    one_thread(world)
    world.placeholder_shown = shown
    not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.WRONG_TARGET_TEXT)
    assert world.typed == [] and world.posted == []


def test_reply_placeholder_unreadable_not_sent(world):
    one_thread(world)
    real = world.evaluate
    world.evaluate = lambda expr: None if expr == K.input_placeholder_js("1001") else real(expr)
    not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.WRONG_TARGET_TEXT)
    assert world.typed == [] and world.posted == []


def test_reply_wrapper_count_not_one_not_sent(world):
    one_thread(world)
    world.visible_wrappers = 2                                              # 页面上同时看得见两个回复框
    not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.WRONG_TARGET_TEXT)
    assert world.posted == [] and ("click_capture", K.send_btn_js("1001")) not in world.actions


def test_reply_owner_already_replied_not_sent(world):
    one_thread(world, count=2, rows=[sub(2001, author=OWNER), sub(2002)])   # 串里有号主写的任何一条
    client = make(world)
    e = not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.OWNER_REPLIED_TEXT, AlreadyReplied)
    assert not isinstance(e, RepliesUnreadable)
    assert no_touch(world)                                                  # 没点「回复」
    assert world.opened[:2] == [PUB, WORK]                                  # 公开页看不到号主那条，是评论管理页拦下的
    assert ("click_capture", K.expand_btn_js("1001")) in world.actions
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好", person_checked=True), K.OWNER_REPLIED_TEXT,
             AlreadyReplied)                                                # 使用者确认过也照样不发
    assert no_touch(world)


@pytest.mark.parametrize("count, more", [(3, False), (1, True), (None, False)])
def test_reply_incomplete_thread_needs_person(world, count, more):
    one_thread(world, count=count, rows=[sub(2001)], more=more)
    client = make(world)
    e = not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), kind=RepliesUnreadable)
    assert str(e).startswith("这条已经有回复，读不到是谁回的（只读到 1 条回复") and str(e).endswith("请到快手里查看")
    assert "抖音" not in str(e)
    assert no_touch(world)
    client.reply("3xab", mapped(comment(1001)), "你好", person_checked=True)  # 使用者看过了：照发
    assert world.posted == ["你好"]
    # 没读全、但已经看到号主写的：person_checked 也不发
    world.posted.clear()
    one_thread(world, count=3, rows=[sub(2001, author=OWNER)])
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好", person_checked=True), K.OWNER_REPLIED_TEXT,
             AlreadyReplied)
    assert world.posted == []


def test_reply_to_sub_comment_opens_root_thread(world):
    one_thread(world, count=2, rows=[sub(2001), sub(2002)])
    client = make(world)
    client.reply("3xab", sub_row(sub(2001)), "谢谢")
    steps = [a for a in cp_actions(world) if a[0] in ("click", "click_capture", "insert_text")]
    assert steps == [("click_capture", K.expand_btn_js("1001")),            # 先点根评论的「展开」把这串读全
                     ("click", K.reply_btn_js("2001")), ("click", K.input_js("2001")), ("insert_text", "谢谢"),
                     ("click_capture", K.send_btn_js("2001")),
                     ("click_capture", K.expand_btn_js("1001"))]            # 回读：在根评论 1001 的串里找
    assert ("click", K.reply_btn_js("1001")) not in world.actions           # 点的是楼中楼自己的「回复」
    assert world.opened.count(WORK) == 2 and world.posted == ["谢谢"]
    assert (1, 3) not in client.rands                                       # 重新打开的页面：不必再为「展开」停 1–3 秒


def test_reply_to_sub_comment_owner_replied_not_sent(world):
    one_thread(world, count=3, rows=[sub(2001), sub(2002, author=OWNER, to=2001), sub(2003)])
    client = make(world)
    not_sent(lambda: client.reply("3xab", sub_row(sub(2001)), "你好"), K.OWNER_REPLIED_TEXT, AlreadyReplied)
    assert no_touch(world)
    assert world.opened[:2] == [PUB, WORK]                                  # 公开页看不到号主那条，是评论管理页拦下的
    assert ("click_capture", K.expand_btn_js("1001")) in world.actions
    # 号主回的是别的楼中楼：不算回过 2003
    client.reply("3xab", sub_row(sub(2003)), "你好")
    assert world.posted == ["你好"]


def test_reply_to_sub_comment_not_found_or_incomplete(world):
    one_thread(world, count=2, rows=[sub(2001), sub(2002)])
    client = make(world)
    # 公开页上也找不到：先是「读不到」；使用者确认看过以后，评论管理页说没找到
    unread(lambda: client.reply("3xab", sub_row(sub(2009)), "你好"), K.PUBLIC_NO_TARGET)
    not_sent(lambda: client.reply("3xab", sub_row(sub(2009)), "你好", person_checked=True), K.NOT_FOUND_TEXT)   # 这串里没有这一条
    not_sent(lambda: client.reply("3xab", sub_row(sub(2001), root="1777"), "你好", person_checked=True),
             K.NOT_FOUND_TEXT)                                              # 根评论没有
    assert no_touch(world)
    one_thread(world, count=5, rows=[sub(2001), sub(2002)])                  # 回复数 5 读到 2：没读全
    e = not_sent(lambda: client.reply("3xab", sub_row(sub(2001)), "你好"), kind=RepliesUnreadable)
    assert "只读到 2 条回复，回复数是 5" in str(e) and no_touch(world)
    client.reply("3xab", sub_row(sub(2001)), "你好", person_checked=True)
    assert world.posted == ["你好"]


def test_reply_to_sub_comment_not_drawn_on_page_not_sent(world):
    one_thread(world, count=1, rows=[sub(2001)])
    world.no_el = {"2001"}                                                  # 数据里有，页面上没画出来
    not_sent(lambda: make(world).reply("3xab", sub_row(sub(2001)), "你好"), K.NOT_FOUND_TEXT)
    assert no_touch(world)


def test_reply_platform_rejects_with_result(world):
    one_thread(world)
    world.add_body = {"result": 50001, "message": "评论太频繁"}
    client = make(world)
    with pytest.raises(ChannelsError) as e:
        client.reply("3xab", mapped(comment(1001)), "你好")
    assert type(e.value) is ChannelsError and e.value.code == 50001
    assert str(e.value) == "快手没有接受这条回复（50001）：评论太频繁"
    assert readback_opened(world) == []                                     # 明确拒收：不用回读


def test_reply_abnormal_on_add_is_risk_control(world):
    one_thread(world)
    world.add_body = {"result": 119120, "message": "异常"}
    with pytest.raises(RiskControl) as e:
        make(world).reply("3xab", mapped(comment(1001)), "你好")
    assert e.value.code == 119120 and str(e.value) == K.ABNORMAL_TEXT


@pytest.mark.parametrize("hits", [
    [],
    [resp(K.ADD, "")],
    [resp(K.ADD, "   ")],
    [resp(K.ADD, "<html>出错了</html>")],
    [resp("/rest/cp/creator/comment/home", {"result": 1})],                 # 别的路径的响应
    [resp(K.ADD, {"message": "没有 result"})],
    [resp(K.ADD, {"result": "1"})],
    [resp(K.ADD, {"result": True})],                                        # True == 1，不能当成功
    [resp(K.ADD, {"result": 1, "data": {"commentId": 7001}}, status=502)],  # 5xx：不知道收下没有
    [resp(K.ADD, {"result": 50001, "message": "x"}, status=500)],
])
def test_reply_no_add_response_is_unconfirmed(world, hits):
    one_thread(world)
    world.add_hits = hits
    unconfirmed(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.NO_RESPONSE_TEXT)
    assert readback_opened(world) == [] and world.posted == ["你好"]        # 点下去了；不回读、不重发


def test_reply_no_response_on_verify_page(world):
    one_thread(world)
    world.add_hits = [resp(K.ADD, "<html>验证</html>")]
    world.after_add = lambda: setattr(world, "location", "https://cp.kuaishou.com/captcha/verify?x=1")
    # 点了确认之后回的不是 JSON、页面是验证页：结果不明，不是 RiskControl（下次打开页面时点击前检查会抛 RiskControl）
    unconfirmed(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.NO_RESPONSE_TEXT)
    assert world.posted == ["你好"] and readback_opened(world) == []
    world.add_hits = []                                                     # 没有任何回应：不知道发出去没有
    unconfirmed(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.NO_RESPONSE_TEXT)


@pytest.mark.parametrize("result", [109, 110])
def test_reply_login_lost_after_pressing_is_unconfirmed(world, result):
    one_thread(world)
    world.add_body = {"result": result, "message": "未登录"}
    client = make(world)
    with pytest.raises(NeedsManualCheck) as e:                              # 绝不能是 AuthExpired（那就成了「没发出、可以重发」）
        client.reply("3xab", mapped(comment(1001)), "你好")
    assert type(e.value) is NeedsManualCheck and e.value.code is None and str(e.value) == K.NO_RESPONSE_TEXT
    # 点了之后页面被带到登录页（回应是成功）
    one_thread(world)
    world.add_body = {"result": 1, "message": "成功", "data": {"commentId": 7001}}
    world.after_add = lambda: setattr(world, "location", LOGIN_URL)
    unconfirmed(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.NO_RESPONSE_TEXT)
    # 回读时停在登录页
    one_thread(world)
    world.after_add = lambda: setattr(world, "login_url", LOGIN_URL)
    unconfirmed(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)


def test_reply_result_1_without_id_is_unconfirmed(world, caplog):
    one_thread(world)
    cases = [({}, "（data 里没有字段）"), ({"commentId": 0}, "（data 里有：commentId）"),
             ({"commentId": ""}, "（data 里有：commentId）"),
             ({"newId": "SECRET-ID-9", "nick": "神秘昵称"}, "（data 里有：newId、nick）"),
             (None, "（data 是 NoneType）"), ([1, 2], "（data 是 list）"), ("x", "（data 是 str）")]
    for data, tail in cases:
        world.add_body = {"result": 1, "message": "成功", "data": data}
        with caplog.at_level(logging.INFO, logger=K.__name__):
            e = unconfirmed(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.ADD_NO_ID_TEXT + tail)
        assert "重新打开" not in str(e) and "SECRET-ID-9" not in str(e) and "神秘昵称" not in str(e) and len(str(e)) < 200
    assert world.opened == [PUB, WORK] * len(cases)                         # 没有 id：没法核对，不回读、不多点
    assert world.posted == ["你好"] * len(cases)                            # 每次只发一次（ADD 恰好一次）
    assert len([a for a in world.actions if a[0] == "click_capture"]) == len(cases)


def test_reply_without_id_logs_field_names_not_values(world, caplog):
    one_thread(world)
    world.add_body = {"result": 1, "message": "成功", "data": {"newId": "SECRET-ID-9", "nick": "神秘昵称"}}
    world.add_post = json.dumps({"content": "私密内容ABC", "photoId": "3xab", "replyToCommentId": "1001", "replyTo": 5})
    with caplog.at_level(logging.INFO, logger=K.__name__):
        with pytest.raises(NeedsManualCheck):
            make(world).reply("3xab", mapped(comment(1001)), "私密内容ABC")
    text = "|".join(r.getMessage() for r in caplog.records if r.name == K.__name__ and r.levelno == logging.INFO)
    for name in ("newId", "nick", "str", "content", "photoId", "replyToCommentId", "replyTo"):
        assert name in text
    for value in ("SECRET-ID-9", "神秘昵称", "私密内容ABC", "1001"):
        assert value not in text


def test_reply_add_text_without_id_is_short():
    data = {f"field_{i:03d}_{'x' * 20}": i for i in range(60)}
    assert len(K._no_id_text(data)) <= 200


def test_reply_add_request_mismatch_is_unconfirmed(world):
    one_thread(world)
    base = {"content": "你好", "photoId": "3xab", "replyToCommentId": "1001", "replyTo": 5}
    for change, text in (({"replyToCommentId": "1002"}, K.ADD_WRONG_TARGET_TEXT), ({"replyToCommentId": 1002}, K.ADD_WRONG_TARGET_TEXT),
                         ({"content": "别的内容"}, K.ADD_WRONG_CONTENT_TEXT)):
        one_thread(world)
        world.add_post = json.dumps({**base, **change})
        unconfirmed(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), text)
    assert world.posted == ["你好"] * 3 and world.opened.count(WORK) == 3        # 没有回读、不重发


@pytest.mark.parametrize("post", [
    json.dumps({"content": "你好", "photoId": "3xab", "replyToCommentId": "1001", "replyTo": 5}),
    json.dumps({"content": "你好", "replyToCommentId": 1001}),              # 数字 id：str() 之后一样
    json.dumps({"content": "  你好" + chr(160), "replyToCommentId": "1001"}),      #   换成空格、去首尾空白后一样
    json.dumps({"photoId": "3xab"}),                                        # 两个字段都不存在：只放过
    json.dumps({"content": "你好"}),
    json.dumps({"replyToCommentId": "1001"}),
    "not json", "[1, 2]", "", None,
])
def test_reply_add_request_ok_or_unknown_still_succeeds(world, post, caplog):
    one_thread(world)
    world.add_post = post
    with caplog.at_level(logging.INFO, logger=K.__name__):
        assert make(world).reply("3xab", mapped(comment(1001)), "你好") is None
    assert world.posted == ["你好"] and world.opened.count(WORK) == 2


def test_reply_add_request_missing_fields_logs_keys(world, caplog):
    one_thread(world)
    world.add_post = json.dumps({"photoId": "3xab", "secretKey": "v"})
    with caplog.at_level(logging.INFO, logger=K.__name__):
        make(world).reply("3xab", mapped(comment(1001)), "你好")
    text = "|".join(r.getMessage() for r in caplog.records if r.name == K.__name__)
    assert "photoId" in text and "secretKey" in text and "3xab" not in text and "你好" not in text


def test_service_send_without_id_needs_person():
    world = svc_world()
    client, cfg, store = svc_setup(world)
    service.sync(client, store, cfg, now=SVC_NOW, force=True)
    world.add_body = {"result": 1, "message": "成功", "data": {"x": 1}}
    row = claim_1001(store)
    with pytest.raises(ChannelsError) as e:
        service.send_claimed(client, store, row, SVC_NOW)
    service.mark_failed(store, row, e.value, SVC_NOW)
    after = store.get("1001")
    assert after["status"] == "failed" and after["reason"].startswith("结果未确认"), dict(after)
    assert service.needs_confirm(after) and world.posted == ["谢谢喜欢"]


def test_reply_readback_missing_is_unconfirmed(world):
    one_thread(world)
    world.lands = world.public_lands = False                                # 平台说成功了，两边重新打开都没有这条回复
    unconfirmed(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert world.opened.count(WORK) == 2 and world.posted == ["你好"]          # 评论管理页只在第一次回读时看
    assert readback_opened(world).count(PUB) == 3                           # 公开页第 5、15、25 秒各看一次


def _after(world, **changes):
    world.after_add = lambda: [setattr(world, k, v) for k, v in changes.items()]


@pytest.mark.parametrize("trouble", ["login", "verify", "browser", "no_comments", "abnormal_account", "garbage",
                                     "expand_login"])
def test_reply_readback_errors_are_unconfirmed(world, trouble):
    one_thread(world)
    world.public_lands = False                      # 公开页也没看到（评论管理页出错、公开页看到了的情况另测）
    client = make(world)
    if trouble == "login":
        _after(world, login_url=LOGIN_URL)
    elif trouble == "verify":
        _after(world, login_url="https://cp.kuaishou.com/captcha/verify")
    elif trouble == "browser":
        _after(world, capture_error=CdpError("x", "断线"))
    elif trouble == "no_comments":
        _after(world, no_comment_response=True)
    elif trouble == "abnormal_account":
        _after(world, account={"result": 119120, "message": "异常"})
    elif trouble == "garbage":
        _after(world, override={K.COMMENTS: "<html>"})
    else:
        _after(world, subs={"1001": [{"result": 109, "message": "x"}]})
    unconfirmed(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert world.posted == ["你好"]                                         # 只发过一次
    if trouble in ("login", "verify", "abnormal_account", "expand_login"):
        # 登录失效、要验证：马上停，不再开公开页、不再等下一次
        assert PUB not in readback_opened(world) and world.opened.count(WORK) == 2
        assert K.READBACK_TIMES[1] not in client.sleeps
    else:
        assert readback_opened(world).count(PUB) == 3                       # 别的错只算这一次没看到


def test_reply_when_browser_busy_not_sent(world):
    one_thread(world)
    client = make(world)
    client.fake_pool.busy = True
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.BUSY_TEXT, BrowserBusyError)
    assert not world.opened
    client.fake_pool.busy, client.fake_pool.error = False, CdpError("launch", "起不来")
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"))
    client.pool = None
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"))


def test_reply_button_missing_not_sent(world):
    one_thread(world)
    world.reply_buttons = False
    not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.NO_REPLY_BUTTON_TEXT)
    assert world.typed == []


def test_reply_input_never_appears_not_sent(world):
    one_thread(world)
    world.input_appears = False
    client = make(world)
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.NO_INPUT_TEXT)
    assert world.typed == [] and client.sleeps.count(K.POLL_STEP) == int(K.READY_WAIT / K.POLL_STEP)


def test_reply_send_never_ready_not_sent(world):
    one_thread(world)
    world.send_ready = False
    not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.SEND_NOT_READY_TEXT)
    assert world.posted == []


@pytest.mark.parametrize("shown", ["草稿你好", "你", ""])
def test_reply_input_text_mismatch_not_sent(world, shown):
    one_thread(world)
    world.input_shown = shown
    not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.INPUT_MISMATCH_TEXT)
    assert world.posted == []


def test_reply_input_text_unreadable_not_sent(world):
    one_thread(world)
    real = world.evaluate
    world.evaluate = lambda expr: None if expr == K.input_text_js("1001") else real(expr)
    not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.INPUT_MISMATCH_TEXT)
    assert world.posted == []


def test_reply_input_text_nbsp_and_trailing_newline_still_match(world):
    one_thread(world)
    world.input_shown = "\xa0你好 \n"
    make(world).reply("3xab", mapped(comment(1001)), "你好")
    assert world.posted == ["你好"]


def test_reply_send_button_gone_not_sent(world):
    one_thread(world)
    world.send_button = False
    client = make(world)
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.SEND_GONE_TEXT)
    assert world.posted == [] and world.opened == [PUB, WORK]
    client.fake_pool.close_error = True                                     # 没点下去：之后浏览器出错也还是「没发出」
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"))


@pytest.mark.parametrize("where", ["open", "insert"])
def test_reply_browser_error_before_send_not_sent(world, where):
    one_thread(world)
    client = make(world)
    if where == "open":
        world.capture_error = CdpError("x", "断线")
        # 公开页也开不了：先是「读不到」；使用者确认看过以后，开评论管理页出错＝没发出
        not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), kind=RepliesUnreadable)
    else:
        world.insert_text = lambda text: (_ for _ in ()).throw(CdpError("x", "断线"))
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好", person_checked=True))
    assert world.posted == []


def test_reply_browser_error_after_send_is_unconfirmed(world):
    one_thread(world)
    world.send_error = CdpError("x", "断线")                                 # 点「确认」的过程中连接断了
    client = make(world)
    unconfirmed(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.NO_RESPONSE_TEXT)
    assert world.posted == ["你好"] and readback_opened(world) == []


def test_reply_browser_error_leaking_after_send_never_becomes_not_sent(world):
    one_thread(world)
    world.add_hits = []
    client = make(world)
    client.fake_pool.close_error = True                                     # 点了之后离开页面块时浏览器出错
    unconfirmed(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.NO_RESPONSE_TEXT)
    world.add_hits = None
    one_thread(world)
    unconfirmed(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.NO_RESPONSE_TEXT)   # 回读成功也一样（保守）


def test_reply_page_trouble_before_send(world):
    one_thread(world)
    client = make(world)
    world.login_url = LOGIN_URL                                             # 还没点：登录失效照原样抛，没发出
    with pytest.raises(AuthExpired):
        client.reply("3xab", mapped(comment(1001)), "你好")
    world.login_url = ""
    world.account = {"result": 119120, "message": "异常"}
    with pytest.raises(RiskControl):
        client.reply("3xab", mapped(comment(1001)), "你好")
    world.account = {"result": 1, "data": {"userId": OWNER}}
    world.no_comment_response = True                                        # 没读到评论：明确没发出
    e = not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"))
    assert str(e).endswith("；回复没有发出")
    world.no_comment_response = False
    world.override[K.COMMENTS] = {"result": 100, "message": "出错了"}        # 平台一般错误码
    e = not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"))
    assert "快手返回错误 100" in str(e)
    assert world.posted == []


def test_reply_scrolls_to_find_comment_on_later_page(world):
    world.pages["3xab"] = [threads_page(comment(1001), pcursor="c1"), threads_page(comment(1002))]
    client = make(world)
    client.reply("3xab", mapped(comment(1002)), "你好")
    assert world.posted == ["你好"] and [a[0] for a in world.actions if a[0] == "eval"] == ["eval", "eval"]   # 发和回读各滚一次
    client.configure({"sync": {"comment_pages": 1}})                        # 只读一页：1002 没读到
    world.public_subs.pop("1002", None)                                     # 去掉公开页上刚发的那条（不然复查就拦下了）
    not_sent(lambda: client.reply("3xab", mapped(comment(1002)), "你好"), K.NOT_FOUND_TEXT)


def test_reply_readback_waits_for_expand_button_on_reopened_page(world):
    one_thread(world, count=1, rows=[sub(2001)])
    real = world.click_capture
    seen = {}

    def late(js, paths):
        if js == K.expand_btn_js("1001"):
            n = seen[len(world.opened)] = seen.get(len(world.opened), 0) + 1
            if len(world.opened) == 3 and n <= 2:                          # 重新打开的页面（公开页、评论管理页之后）：「展开」前两次点不到
                world.actions.append(("click_capture", js))
                return None
        return real(js, paths)

    world.click_capture = late
    client = make(world)
    client.reply("3xab", mapped(comment(1001)), "你好")                      # 发之前复查点过「展开」，回读时重新补等
    assert seen == {2: 1, 3: 3}
    assert (1, 3) not in client.rands


# ---------------------------------------------------------------- 点击前的就绪检查（全屏遮罩、中心点被挡）

def test_click_waits_for_loading_mask_to_go_away(world):
    world.mask_polls = 3                                       # 前 3 次检查遮罩还在，之后消失
    client = make(world)
    assert len(client.list_posts()) == 20
    assert client.sleeps.count(K.POLL_STEP) == 3
    assert [a for a in world.actions if a[0] == "click_capture"] == [("click_capture", K.VIDEO_BTN_JS)]
    assert K.READY_CLICK_WAIT == 10


def test_click_blocked_forever_list_posts_fails_without_clicking(world):
    world.blocked = {"*"}
    client = make(world)
    with pytest.raises(ChannelsError) as e:
        client.list_posts()
    assert type(e.value) is ChannelsError and e.value.code is None and str(e.value) == K.NO_PHOTO_LIST_TEXT
    assert not any(a[0] == "click_capture" for a in world.actions)          # 什么都没点
    assert client.sleeps.count(K.POLL_STEP) == int(K.READY_CLICK_WAIT / K.POLL_STEP)
    world.no_home_photo = True                                             # 没有作品的号：照旧是 []
    assert make(world).list_posts() == []


def test_expand_blocked_is_incomplete_not_clicked(world):
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=1))]
    world.subs["1001"] = [sub_page([sub(2001)])]
    world.blocked = {K.expand_btn_js("1001")}
    (c1,) = make(world).list_comments("3xab")
    assert "repliesRead" not in c1 and c1["levelTwoComment"] == []
    assert not any(a[0] == "click_capture" for a in world.actions)


def test_reply_waits_for_mask_then_sends(world):
    one_thread(world)
    world.mask_polls = 4
    make(world).reply("3xab", mapped(comment(1001)), "你好")
    assert world.posted == ["你好"]


def test_reply_blocked_before_send_not_sent_no_add(world):
    one_thread(world)
    world.blocked = {"*"}                                                   # 一直被挡：连「回复」都点不到
    not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.NO_REPLY_BUTTON_TEXT)
    assert world.posted == [] and not any(a[0] in ("click", "click_capture", "insert_text") for a in cp_actions(world))


def test_reply_send_button_blocked_is_not_sent_not_unconfirmed(world):
    one_thread(world)
    world.blocked = {K.send_btn_js("1001")}                                 # 只有「确认」被挡
    client = make(world)
    client.fake_pool.close_error = True                                     # pressed_send 没置位：之后浏览器出错也还是没发出
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"))
    client.fake_pool.close_error = False
    e = not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.SEND_BLOCKED_TEXT)
    assert type(e) is ChannelsError and not isinstance(e, NeedsManualCheck)
    assert world.posted == [] and ("click_capture", K.send_btn_js("1001")) not in world.actions   # 没有发起 ADD
    assert world.opened == [PUB, WORK] * 2                                  # 没回读
    assert client.sleeps.count(K.POLL_STEP) >= int(K.READY_CLICK_WAIT / K.POLL_STEP)


def test_send_button_mask_wait_happens_before_final_target_check(world):
    one_thread(world)
    send = K.send_btn_js("1001")
    world.mask_for, world.mask_polls = send, 3                              # 「确认」被遮罩挡几次后消失
    world.after_mask = lambda: setattr(world, "target_shown", "1002")       # 遮罩期间回复框的回复对象换成了别的评论
    client = make(world)
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.WRONG_TARGET_TEXT)
    assert client.sleeps.count(K.POLL_STEP) == 3
    assert world.posted == [] and ("click_capture", send) not in world.actions    # 没点「确认」、没有 ADD


def test_send_button_mask_clears_then_sends_once(world):
    one_thread(world)
    send = K.send_btn_js("1001")
    world.mask_for, world.mask_polls = send, 3
    client = make(world)
    client.reply("3xab", mapped(comment(1001)), "你好")
    assert world.posted == ["你好"]                                          # ADD 恰好一次
    assert [a for a in world.actions if a == ("click_capture", send)] == [("click_capture", send)]
    assert client.sleeps.count(K.POLL_STEP) == 3


def test_press_send_does_not_wait_when_mask_reappears(world):
    one_thread(world)
    send = K.send_btn_js("1001")
    world.ready_seq[send] = ["ok", "mask"]                                  # 最后核对都正常，按下前那一次检查遮罩又出现
    client = make(world)
    not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.SEND_BLOCKED_TEXT + K.BLOCKED_BY_MASK)
    assert world.ready_calls.count(send) == 2                               # _type_reply 一次、_press_send 一次，没有轮询
    assert client.sleeps.count(K.POLL_STEP) == 0
    assert world.posted == [] and ("click_capture", send) not in world.actions


def test_press_send_ready_check_browser_error_is_not_sent(world):
    one_thread(world)
    send = K.send_btn_js("1001")
    world.ready_seq[send] = ["ok", CdpError("x", "断线")]                    # _press_send 那一次就绪求值抛浏览器错
    client = make(world)
    e = not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"))
    assert not isinstance(e, NeedsManualCheck)                              # pressed_send 没置位
    assert world.posted == [] and ("click_capture", send) not in world.actions


def test_ready_none_fails_immediately_without_sleeping(world):
    world.ready_seq[K.VIDEO_BTN_JS] = ["none"]
    client = make(world)
    with pytest.raises(ChannelsError) as e:
        client.list_posts()
    assert str(e.value) == K.NO_PHOTO_LIST_TEXT
    assert client.sleeps.count(K.POLL_STEP) == 0 and world.ready_calls == [K.VIDEO_BTN_JS]
    assert not any(a[0] == "click_capture" for a in world.actions)


# ---------------------------------------------------------------- 选择器（真浏览器，本机样本页）

class _CommentDom(http.server.BaseHTTPRequestHandler):
    """只给 /comments 这一个网址：DOM 样本页。"""

    def do_GET(self):  # noqa: N802
        if self.path != "/comments":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = (FIX / "kuaishou-comment-dom.html").read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@real_browser
def test_thread_selectors_match_saved_comment_dom(tmp_path):
    from sph_reply.browser import BrowserPool
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CommentDom)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    pool = BrowserPool({"browser": {"chrome_path": str(LOCAL_CHROMIUM), "call_timeout": 30}}, tmp_path)
    pool.start()
    try:
        with pool.page("acct-ks-dom", pool.profile_root / "acct-ks-dom") as page:
            page.goto(f"http://127.0.0.1:{srv.server_port}/comments", wait_seconds=10)

            def found(js):
                return page.evaluate(f"!!({js})")

            assert found(K.comment_el_js("1001")) and found(K.comment_el_js("1002")) and found(K.comment_el_js("2001"))
            assert not found(K.comment_el_js("9999"))
            # 1002 有「展开查看2条回复」；1001 的 more-btn 是「收起回复」（不能点）
            assert "展开查看2条回复" in page.evaluate(f"({K.expand_btn_js('1002')}).innerText")
            assert not found(K.expand_btn_js("1001"))
            assert not found(K.expand_btn_js("2001")) and not found(K.expand_btn_js("9999"))
            # 1001 还有更多时，楼中楼区底部的按钮文字是「展开N条回复」：认它
            page.evaluate("document.querySelector('.comment-item__content__sub-comments__more-btn')"
                          ".firstChild.textContent = ' 展开3条回复 '; true")
            assert "展开3条回复" in page.evaluate(f"({K.expand_btn_js('1001')}).innerText")
            # 藏起来的（offsetParent 是 null）不认
            page.evaluate("document.querySelector('.comment-item__content__sub-comments__more-btn')"
                          ".style.display = 'none'; true")
            assert not found(K.expand_btn_js("1001"))
    finally:
        pool.stop()
        srv.shutdown()
        srv.server_close()


@real_browser
def test_reply_selectors_match_saved_comment_dom(tmp_path):
    from sph_reply.browser import BrowserPool
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CommentDom)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    pool = BrowserPool({"browser": {"chrome_path": str(LOCAL_CHROMIUM), "call_timeout": 30}}, tmp_path)
    pool.start()
    try:
        with pool.page("acct-ks-dom", pool.profile_root / "acct-ks-dom") as page:
            page.goto(f"http://127.0.0.1:{srv.server_port}/comments", wait_seconds=10)

            def found(js):
                return page.evaluate(f"!!({js})")

            def owner_of(js):
                """这个元素属于哪条评论（离它最近的 .comment-item／.comment-sub-item 的 commentId）。"""
                return page.evaluate(f"({js}).closest('.comment-item, .comment-sub-item').__vue__.commentInfo.commentId")

            # 「回复」：c1 自己的，不是它楼中楼 s1 的；s1 有自己的
            assert page.evaluate(f"({K.reply_btn_js('1001')}).textContent.trim()") == "回复"
            assert owner_of(K.reply_btn_js("1001")) == 1001
            assert owner_of(K.reply_btn_js("2001")) == 2001 and owner_of(K.reply_btn_js("1002")) == 1002
            assert not found(K.reply_btn_js("9999"))
            # c1 的回复框开着；s1、c2 的藏着（display: none）
            assert found(K.input_js("1001")) and owner_of(K.input_js("1001")) == 1001
            assert not found(K.input_js("2001")) and not found(K.input_js("1002")) and not found(K.input_js("9999"))
            assert page.evaluate(K.input_target_js("1001")) == "1001"
            assert page.evaluate(K.input_target_js("2001")) is None and page.evaluate(K.input_target_js("9999")) is None
            assert page.evaluate(K.input_placeholder_js("1001")) == "回复 某某："
            assert page.evaluate(K.input_placeholder_js("2001")) is None
            assert page.evaluate(K.input_text_js("1001")) == "" and page.evaluate(K.input_text_js("2001")) is None
            # 「确认」：同一个回复框里的；没字时不能点，有字（页面给它加上 sure-btn--is-active）才能点
            assert page.evaluate(f"({K.send_btn_js('1001')}).textContent.trim()") == "确认"
            assert page.evaluate(f"({K.send_btn_js('1001')}).classList.contains('sure-btn')") is True
            assert page.evaluate(f"({K.send_btn_js('1001')}).closest('.author-comment-input')") is None   # 不是号主新发评论的「发送」
            assert not found(K.send_btn_js("2001")) and not found(K.send_btn_js("9999"))
            assert page.evaluate(K.send_ready_js("1001")) is False and page.evaluate(K.send_ready_js("2001")) is False
            page.evaluate("document.querySelector('.comment-btn.sure-btn').classList.add('sure-btn--is-active'); true")
            assert page.evaluate(K.send_ready_js("1001")) is True
            assert page.evaluate(K.visible_inputs_js()) == 1
            # 让 s1 的回复框也显示出来：页面上同时看得见两个，visible_inputs_js 变成 2；s1 自己的选择器也对得上
            page.evaluate("document.querySelector('.comment-sub-item .comment-input__wrapper').style.display = ''; true")
            assert page.evaluate(K.visible_inputs_js()) == 2
            assert owner_of(K.input_js("2001")) == 2001 and page.evaluate(K.input_target_js("2001")) == "2001"
            assert page.evaluate(f"({K.send_btn_js('2001')}).textContent.trim()") == "确认"
            # 藏起 c1 自己的按钮行：它的「回复」就找不到（不会去找它楼中楼里的）
            page.evaluate("document.querySelector(':scope .comment-item > .comment-content > .comment-content__btns')"
                          ".style.display = 'none'; true")
            assert not found(K.reply_btn_js("1001")) and found(K.reply_btn_js("2001"))
            # 点击前的就绪检查：样本里没有遮罩，元素中心点没被挡 → ok；找不到 → none
            for js in (K.reply_btn_js("2001"), K.input_js("1001"), K.send_btn_js("1001"), K.expand_btn_js("1002")):
                assert page.evaluate(K.ready_js(js)) == "ok", js
            assert page.evaluate(K.ready_js(K.reply_btn_js("9999"))) == "none"
            # 元素上盖一层东西：中心点被挡（先把按钮行显示出来、滚到中间，再在它上面盖）
            page.evaluate("document.querySelector('.comment-content__btns').style.display = ''; true")
            page.evaluate("document.querySelector('.comment-content__btns__btn.reply-active').scrollIntoView({block: 'center'}); true")
            page.evaluate("(() => { const b = document.querySelector('.comment-content__btns__btn.reply-active');"
                          " const r = b.getBoundingClientRect(); const d = document.createElement('div'); d.id = 'cover';"
                          " d.style.cssText = 'position:fixed;z-index:9999;left:' + (r.left - 5) + 'px;top:' + (r.top - 5)"
                          " + 'px;width:' + (r.width + 10) + 'px;height:' + (r.height + 10) + 'px'; document.body.appendChild(d); })(); true")
            assert page.evaluate(K.ready_js(K.reply_btn_js("1001"))) == "blocked"
            page.evaluate("document.getElementById('cover').remove(); true")
            assert page.evaluate(K.ready_js(K.reply_btn_js("1001"))) == "ok"
            # 全屏的 .el-loading-mask（offsetParent 可能是 null，按宽高和样式判断）：mask
            page.evaluate("(() => { const m = document.createElement('div'); m.className = 'el-loading-mask is-fullscreen';"
                          " m.style.cssText = 'position:fixed;left:0;top:0;width:100%;height:100%'; document.body.appendChild(m); })(); true")
            assert page.evaluate(K.ready_js(K.input_js("1001"))) == "mask"
            page.evaluate("document.querySelector('.el-loading-mask').style.display = 'none'; true")
            assert page.evaluate(K.ready_js(K.input_js("1001"))) == "ok"
    finally:
        pool.stop()
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------- 跟 service 走一遍（真 Storage.sqlite() + 假浏览器）

SVC_NOW = 1794996223 + 3600                         # 样本评论发出后一小时


def svc_cfg(**sync):
    """回复方式 review、没有发送间隔；sync 里再按需改（如 reply_sub_comments）。"""
    c = load_config()
    c["reply"].update(mode="review", fallback_templates=["谢谢"])
    c["limits"].update(min_delay_sec=0, max_delay_sec=0)
    c["sync"].update(sync)
    return c


def svc_store():
    storage = Storage.sqlite()
    aid = storage.upsert_account("kuaishou", str(OWNER), "我的号", "", SVC_NOW)[0]
    return storage.view(aid)


def svc_world(*thread_rows):
    """只有一个作品 3xab，评论是 1001（回复数按 thread_rows）、1002；thread_rows 是 1001 点「展开」得到的楼中楼。"""
    world = World()
    world.photos = [dict(photo(0), photoId="3xab")]
    world.pages["3xab"] = [threads_page(comment(1001, subCommentCount=len(thread_rows)), comment(1002))]
    if thread_rows:
        world.subs["1001"] = [sub_page(list(thread_rows))]
    return world


def svc_setup(world, **sync):
    cfg = svc_cfg(**sync)
    client = make(world)
    client.configure(cfg)
    return client, cfg, svc_store()


def claim_1001(store, text="谢谢喜欢"):
    """像引擎那样认领 1001：写好稿、置为「发送中」。"""
    store.set_status("1001", "sending", draft=text, send_after=None)
    return store.get("1001")


def test_service_sync_reads_only_changed_works():
    world = World()
    world.photos = [dict(photo(0), photoId="p1"), dict(photo(1), photoId="p2")]
    world.pages["p1"] = [threads_page(comment(1001), comment(1003, author=OWNER, content="置顶"))]
    world.pages["p2"] = [threads_page(comment(2001, subCommentCount=1))]
    world.subs["2001"] = [sub_page([sub(5001)])]
    client, cfg, store = svc_setup(world)
    first = service.sync(client, store, cfg, now=SVC_NOW, force=True)
    assert first["posts"] == 2 and first["fetched"] == 2 and first["failed"] == [] and first["bad"] == 0
    opened = lambda: [parse_qs(urlsplit(u).query)["photoId"][0] for u in world.opened if "photoId" in u]
    assert opened() == ["p1", "p2"]
    world.opened.clear()
    world.photos[1]["commentCount"] += 1                            # p1 评论数不变，p2 变了
    second = service.sync(client, store, cfg, now=SVC_NOW)
    assert second["fetched"] == 1 and opened() == ["p2"]
    row = store.get("1001")
    assert row["export_id"] == "p1" and row["status"] == "pending" and row["reason"] == ""
    assert json.loads(row["raw_json"])["replyCount"] == 0
    assert json.loads(store.get("2001")["raw_json"])["replyCount"] == 1
    own = store.get("1003")                                         # 号主自己的置顶评论：不进待回复
    assert own is None or own["status"] != "pending"


def test_service_sync_flags_comment_with_unread_thread():
    world = World()
    world.photos = [dict(photo(0), photoId="3xab")]
    many_threads(world, 21)
    world.pages["3xab"][0]["data"]["list"][20]["subCommentCount"] = 3      # 第 21 串：回复数 3，只读得到 1 条
    client, cfg, store = svc_setup(world)
    service.sync(client, store, cfg, now=SVC_NOW, force=True)
    row = store.get("1020")
    assert row["status"] == "flagged" and row["reason"].startswith("这条已经有回复"), dict(row)
    assert store.get("1000")["status"] == "pending"                        # 前 20 串读全了


def test_service_send_success_marks_sent():
    world = svc_world()
    client, cfg, store = svc_setup(world)
    service.sync(client, store, cfg, now=SVC_NOW, force=True)
    service.send_claimed(client, store, claim_1001(store), SVC_NOW)
    row = store.get("1001")
    assert row["status"] == "sent" and row["draft"] == "谢谢喜欢"
    assert world.posted == ["谢谢喜欢"]


def test_service_send_unconfirmed_needs_person():
    world = svc_world()
    client, cfg, store = svc_setup(world)
    service.sync(client, store, cfg, now=SVC_NOW, force=True)
    world.lands = world.public_lands = False                        # 发了，回读时没看到
    row = claim_1001(store)
    with pytest.raises(ChannelsError) as e:
        service.send_claimed(client, store, row, SVC_NOW)
    service.mark_failed(store, row, e.value, SVC_NOW)
    after = store.get("1001")
    assert after["status"] == "failed" and after["reason"].startswith("结果未确认"), dict(after)
    assert service.needs_confirm(after) and world.posted == ["谢谢喜欢"]


def test_service_sync_with_switch_on_stores_sub_rows():
    world = svc_world(sub(2001))
    client, cfg, store = svc_setup(world, reply_sub_comments=True)
    service.sync(client, store, cfg, now=SVC_NOW, force=True)
    row = store.get("2001")
    assert row is not None and row["export_id"] == "3xab"
    assert json.loads(row["raw_json"])["rootCommentId"] == "1001"


# ---------------------------------------------------------------- 回读：公开作品页
# 评论管理页（cp）不算号主自己写的楼中楼（号10 第一条真回复核对过）；回读第一次先看 cp，没看到再看公开作品页，
# 之后第 15、25 秒只看公开页。公开页上一级评论读页面的 Vue 数据，楼中楼读点「查看更多回复」后页面画出来的
# .comment-sub-item 上的 Vue 数据。

def public_clicks(world, root="1001", part=None):
    """点了几次「查看更多回复」；part 是 "before"／"after"：只算按「确认」之前（发送前复查）／之后（回读）。"""
    acts = world.actions
    if part is not None:
        cut = world.press_mark[1] if world.press_mark else len(acts)
        acts = acts[:cut] if part == "before" else acts[cut:]
    return [a for a in acts if a == ("click", K.public_more_btn_js(root))]


def readback_opened(world):
    """按「确认」之后打开的页面（回读）；没按下去是 []。"""
    return world.opened[world.press_mark[0]:] if world.press_mark else []


def timed(world, **kw):
    """时钟跟着 sleep 走的客户端（页面打开本身不花时间，除非 world.tick 另外让它走）。"""
    clock = Clock()
    client = make(world, clock=clock, **kw)

    def sleep(seconds):
        client.sleeps.append(seconds)
        clock.t += seconds

    client._sleep = sleep
    return client, clock


def test_readback_reads_public_page_when_comment_page_misses_owner_reply(world):
    one_thread(world)
    world.lands = False                                                     # 评论管理页不显示号主自己的回复
    client = make(world)
    assert client.reply("3xab", mapped(comment(1001)), "谢谢喜欢") is None
    assert world.opened == [PUB, WORK, WORK, PUB]                           # 发送前复查、发、回读看 cp、回读看公开页
    assert world.posted == ["谢谢喜欢"] and len(public_clicks(world, part="after")) == 1
    assert client.sleeps.count(K.READBACK_TIMES[0]) == 1
    assert K.READBACK_TIMES[1] not in client.sleeps                         # 第一次就看到了：不再等


def test_readback_public_page_sees_reply_to_sub_comment_in_its_root_thread(world):
    one_thread(world, count=1, rows=[sub(2001)])
    world.lands = False
    client = make(world)
    assert client.reply("3xab", sub_row(sub(2001)), "谢谢") is None
    assert len(public_clicks(world, "1001", part="after")) == 1 and world.posted == ["谢谢"]


def test_readback_public_page_matches_owner_content_and_time_when_id_differs(world):
    one_thread(world)
    world.lands = False
    world.public_id = "8888"                                                # 公开页上的 id 和 comment/add 给的不一样
    world.public_content = "谢谢\xa0喜欢 "                                   # NBSP、首尾空白不算不一样
    assert make(world).reply("3xab", mapped(comment(1001)), "谢谢 喜欢") is None


def test_readback_public_time_may_be_up_to_skew_before_press(world):
    one_thread(world)
    world.lands = False
    world.public_id = "8888"
    world.public_ts = int((WALL - K.PUBLIC_TIME_SKEW) * 1000)
    assert make(world).reply("3xab", mapped(comment(1001)), "你好") is None


@pytest.mark.parametrize("change", [
    {"public_author": "3xsomeoneelse001"},                                  # 不是号主写的
    {"public_content": "你好呀"},                                            # 内容不一样
    {"public_ts": int((WALL - K.PUBLIC_TIME_SKEW - 1) * 1000)},             # 比按下早了一分多钟：以前的回复
    {"public_ts": None, "public_owner": None},                              # 读不到作品作者：没法按作者认
])
def test_readback_public_fallback_needs_owner_content_and_time(world, change):
    one_thread(world)
    world.lands = False
    world.public_id = "8888"
    for k, v in change.items():
        if k != "public_owner":
            setattr(world, k, v)
    if change.get("public_owner", "x") is None:
        world.public_author = PUB_OWNER                                      # 回复确实是号主写的，只是页面上读不到作者
        _after(world, public_owner=None)                                     # 发送前复查时读得到，回读时读不到
    unconfirmed(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert world.posted == ["你好"] and readback_opened(world).count(PUB) == 3


def test_readback_public_page_later_attempt_sees_it(world):
    one_thread(world)
    world.lands = False
    world.public_land_after = 2                                             # 回读第二次打开公开页才出现（第一次是发送前复查）
    client = make(world)
    assert client.reply("3xab", mapped(comment(1001)), "你好") is None
    assert readback_opened(world).count(PUB) == 2 and world.opened.count(WORK) == 2
    assert K.READBACK_TIMES[1] in client.sleeps and K.READBACK_TIMES[2] not in client.sleeps


def test_readback_attempts_are_timed_from_the_press(world):
    one_thread(world)
    world.lands = world.public_lands = False
    client, clock = timed(world)
    press, opens = {}, []
    real_post = world._post

    def post():
        press["t"] = clock.t
        out = real_post()
        clock.t += 4                                                        # comment/add 回来得慢
        return out

    world._post = post
    world.tick = lambda url: opens.append((url, clock.t))
    unconfirmed(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    after = [round(t - press["t"], 1) for url, t in opens if url == PUB and t > press["t"]]
    cp_after = [round(t - press["t"], 1) for url, t in opens if url == WORK and t > press["t"]]
    assert len(after) == 3 and len(cp_after) == 1
    assert 5 <= cp_after[0] < 7 and after[0] >= cp_after[0]                # 从按下算，不是从 comment/add 回来算（那样是 9 秒多）
    assert 15 <= after[1] < 15 + 8 and 25 <= after[2] < 25 + 8               # 停够页面间隔（最多 8 秒）就开
    assert after[2] <= K.READBACK_BUDGET


def test_readback_stops_starting_attempts_after_budget(world):
    one_thread(world)
    world.lands = world.public_lands = False
    client, clock = timed(world)

    def slow(url):
        if url == PUB:
            clock.t += 12                                                   # 公开页每次开要 12 秒
    world.tick = slow
    unconfirmed(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert readback_opened(world).count(PUB) == 2                           # 第三次开始前已超过 READBACK_BUDGET：不再开


def _pressed(world, clock):
    """记下按「确认」（页面发 comment/add）那一刻的假时钟。"""
    press = {}
    real_post = world._post

    def post():
        press["t"] = clock.t
        return real_post()

    world._post = post
    return press


def test_readback_public_attempt_stops_clicking_at_deadline(world):
    one_thread(world)
    world.lands = world.public_lands = False
    _after(world, public_subs={"1001": [pub_page([pub_sub(5000 + i, author="3xother000000001", content="别人")])
                                        for i in range(10)]},
           public_dom="[]")                                                 # 按下以后：点了以后一直没画出来，每次都等满
    client, clock = timed(world)
    client.configure({"sync": {"comment_pages": 10}})
    press = _pressed(world, clock)
    unconfirmed(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert readback_opened(world).count(PUB) == 1                           # 第一次就拖过了时长上限：不再开新的一次
    assert 1 <= len(public_clicks(world, part="after")) < client.comment_pages   # 没有点满 10 次
    assert clock.t - press["t"] <= K.READBACK_DEADLINE + K.POLL_STEP       # 正在做的那次到截止时间就停


def test_readback_public_page_skipped_when_comment_page_overran_deadline(world):
    one_thread(world)
    world.lands = world.public_lands = False
    client, clock = timed(world)
    opens = []

    def slow(url):
        opens.append(url)
        if url == WORK and opens.count(WORK) == 2:
            clock.t += K.READBACK_DEADLINE                                  # 回读时评论管理页开了很久
    world.tick = slow
    unconfirmed(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert PUB not in readback_opened(world) and world.opened.count(WORK) == 2
    assert client.rands.count(K.PAGE_GAP) == 2                              # 只有到评论管理页发、回读看评论管理页各停一次：没有为公开页再停


def test_readback_page_gap_does_not_sleep_past_deadline(world):
    one_thread(world)
    world.lands = world.public_lands = False
    client, clock = timed(world)
    press = _pressed(world, clock)
    opens = []

    def slow(url):
        opens.append(url)
        if url == WORK and opens.count(WORK) == 2:
            clock.t += K.READBACK_DEADLINE - 9                              # 评论管理页拖到离截止只剩一点，不够停页面间隔
    world.tick = slow
    unconfirmed(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert PUB not in readback_opened(world)
    assert K.READBACK_DEADLINE - 9 < clock.t - press["t"] < K.READBACK_DEADLINE   # 没有为开不成的公开页睡过截止时间


def test_readback_public_page_opened_close_to_deadline_does_not_click(world):
    one_thread(world)
    world.lands = world.public_lands = False
    world.public_subs["1001"] = [pub_page([pub_sub(5001, author="3xother000000001", content="别人")])]
    client, clock = timed(world)

    def slow(url):
        if url == PUB and world.press_mark:
            clock.t += K.READBACK_DEADLINE                                  # 回读时公开页开好已经过了截止时间
    world.tick = slow
    unconfirmed(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert readback_opened(world).count(PUB) == 1 and public_clicks(world, part="after") == []   # 只认已经画出来的，不再点


def test_readback_stops_at_once_when_browser_was_closed(world):
    one_thread(world)
    world.lands = False
    _after(world, public_error=BrowserError("这个浏览器已经关掉了，请重新打开"))   # 浏览器池已经把浏览器关掉
    client = make(world)
    unconfirmed(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert readback_opened(world).count(PUB) == 1 and K.READBACK_TIMES[1] not in client.sleeps
    one_thread(world)
    world.public_error = None
    world.opened.clear()
    _after(world, capture_error=BrowserError("浏览器capture失败（TimeoutError），已关闭，下次会重开"))
    client = make(world)
    unconfirmed(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert PUB not in readback_opened(world) and world.opened.count(WORK) == 2   # 评论管理页那一步就停了


def test_readback_errors_are_logged_without_content(world, caplog):
    one_thread(world)
    world.lands = False
    _after(world, public_error=CdpError("x", "断线"))
    caplog.set_level(logging.INFO, logger=K.__name__)
    unconfirmed(lambda: make(world).reply("3xab", mapped(comment(1001)), "谢谢喜欢"), K.UNCONFIRMED_TEXT)
    lines = [r.getMessage() for r in caplog.records if "回读第" in r.getMessage()]
    assert len(lines) == 3 and all("CdpError" in m for m in lines)
    assert "谢谢喜欢" not in caplog.text


def test_readback_public_match_by_author_logs_both_ids(world, caplog):
    one_thread(world)
    world.lands = False
    world.public_id = "8888"
    caplog.set_level(logging.INFO, logger=K.__name__)
    assert make(world).reply("3xab", mapped(comment(1001)), "谢谢喜欢") is None
    line = next(r.getMessage() for r in caplog.records if "按作者" in r.getMessage())
    assert "8888" in line and "谢谢喜欢" not in caplog.text


@pytest.mark.parametrize("where", [LOGIN_URL, "https://www.kuaishou.com/captcha/verify"])
def test_readback_public_page_login_or_verify_stops_at_once(world, where):
    one_thread(world)
    world.lands = False
    _after(world, public_url=where)
    unconfirmed(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert readback_opened(world).count(PUB) == 1 and world.posted == ["你好"]


@pytest.mark.parametrize("dom", ["not json", json.dumps({"a": 1}), json.dumps([1, "x"]), 5])
def test_readback_public_unreadable_replies_are_not_seen(world, dom):
    one_thread(world)
    world.lands = False
    world.public_dom = dom
    unconfirmed(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert world.posted == ["你好"]


def test_readback_public_waits_for_replies_to_render(world):
    one_thread(world)
    world.lands = False
    _after(world, public_slow=4)                                            # 回读时：点之前读一次，点了以后前三次读还没画出来
    client = make(world)
    assert client.reply("3xab", mapped(comment(1001)), "你好") is None
    assert len(public_clicks(world)) == 1
    clicked = world.actions.index(("click", K.public_more_btn_js("1001")))
    reads = world.actions[clicked:].count(("evaluate", K.public_subs_js("1001")))
    assert reads == 4                                                       # 三次没画出来、第四次画出来了才认


def test_readback_public_pages_through_more_replies(world):
    one_thread(world)
    world.lands = False
    world.public_subs["1001"] = [pub_page([pub_sub(5001, author="3xother000000001", content="别人")]),
                                 pub_page([pub_sub(5002, author="3xother000000001", content="别人2")])]   # 新回复落在第二批
    client = make(world)
    assert client.reply("3xab", mapped(comment(1001)), "你好") is None
    assert len(public_clicks(world, part="after")) == 2


def test_readback_public_more_clicks_are_capped(world):
    one_thread(world)
    world.lands = world.public_lands = False
    _after(world, public_subs={"1001": [pub_page([pub_sub(5000 + i, author="3xother000000001", content="别人")])
                                        for i in range(10)]})              # 按下以后才有这么多（发送前复查读得全）
    client = make(world)
    unconfirmed(lambda: client.reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert len(public_clicks(world, part="after")) == 3 * client.comment_pages


def test_readback_public_root_missing_or_no_replies_is_not_seen(world):
    one_thread(world)
    world.lands = world.public_lands = False
    _after(world, public_missing=True)
    unconfirmed(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert public_clicks(world) == []
    one_thread(world)
    world.public_missing, world.after_add = False, None
    world.actions.clear()
    world.ready_calls.clear()
    unconfirmed(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert public_clicks(world) == []                                       # 没有「查看更多回复」：什么都不点
    assert world.ready_calls.count(K.public_more_btn_js("1001")) == 4      # 发送前复查和回读每次都看过


def test_readback_public_browser_error_tries_next_time(world):
    one_thread(world)
    world.lands = False
    _after(world, public_error=CdpError("x", "断线"))
    unconfirmed(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.UNCONFIRMED_TEXT)
    assert readback_opened(world).count(PUB) == 3 and world.posted == ["你好"]


def test_readback_comment_page_error_still_checks_public_page(world):
    one_thread(world)
    world.lands = False
    _after(world, no_comment_response=True)                                 # 回读时评论管理页没有评论响应
    assert make(world).reply("3xab", mapped(comment(1001)), "你好") is None
    assert readback_opened(world).count(PUB) == 1


# ---------------------------------------------------------------- 发送前：公开作品页复查
# 评论管理页不算号主自己写的楼中楼：号主在快手 App 里回过、上次其实已经发出（结果未确认、忽略后又点发送）都看不到。
# 所以发送前（手动、自动一样）先开公开作品页，读这条评论下面的楼中楼：有号主写的 → AlreadyReplied（不看内容、时间）；
# 读不到、找不到、没读全 → RepliesUnreadable（手动发送要使用者确认看过才发：person_checked）。

def pub_thread(world, *batches, root="1001"):
    """公开页上 root 下面的楼中楼：每点一次「查看更多回复」画出一批。"""
    world.public_subs[root] = [pub_page(b) for b in batches]


def not_typed(world):
    """没点「回复」、没输入、没点「确认」（公开页上点「查看更多回复」不算），也没按下去过。"""
    return no_touch(world) and world.press_mark is None and not any(a[0] == "click_capture" for a in cp_actions(world))


def unread(call, why):
    return not_sent(call, K.public_unread_text(why), kind=RepliesUnreadable)


OTHER = "3xother000000001"


def test_presend_opens_public_page_before_comment_page(world):
    one_thread(world)
    client = make(world)
    assert client.reply("3xab", mapped(comment(1001)), "谢谢喜欢") is None
    assert world.opened[:2] == [PUB, WORK] and world.press_mark[0] == 2   # 先在公开页复查，再到评论管理页回复
    assert world.posted == ["谢谢喜欢"] and public_clicks(world, part="before") == []   # 没有楼中楼：没点


@pytest.mark.parametrize("checked", [False, True])
def test_presend_owner_reply_on_public_page_blocks_root_reply(world, checked):
    one_thread(world)                                       # 评论管理页上一条回复都没有（看不到号主自己的）
    pub_thread(world, [pub_sub(9001, author=OTHER, content="别人"), pub_sub(9002, content="早就回过了")])
    # 使用者说看过了也不发：读到号主回过就是回过
    not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "谢谢", person_checked=checked),
             K.OWNER_REPLIED_TEXT, kind=AlreadyReplied)
    assert world.opened == [PUB] and not_typed(world)       # 评论管理页都没开


def test_presend_owner_reply_in_a_later_batch_blocks(world):
    one_thread(world)
    pub_thread(world, [pub_sub(9001, author=OTHER, content="别人")], [pub_sub(9002, content="回过")])
    not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "谢谢"), K.OWNER_REPLIED_TEXT, kind=AlreadyReplied)
    assert len(public_clicks(world)) == 2 and world.opened == [PUB] and not_typed(world)


@pytest.mark.parametrize("ts", [1, None])
def test_presend_owner_reply_content_and_time_do_not_matter(world, ts):
    one_thread(world)
    pub_thread(world, [pub_sub(9002, content="完全不一样的话", ts=ts, reply_to="")])   # 很久以前、读不到时间也算
    not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "谢谢"), K.OWNER_REPLIED_TEXT, kind=AlreadyReplied)


def test_presend_only_others_replied_and_all_read_sends(world):
    one_thread(world)
    pub_thread(world, [pub_sub(9001, author=OTHER, content="别人")], [pub_sub(9003, author=OTHER, content="别人2")])
    client = make(world)
    assert client.reply("3xab", mapped(comment(1001)), "谢谢") is None
    assert world.posted == ["谢谢"] and len(public_clicks(world, part="before")) == 2


def test_presend_thread_not_fully_read_is_unreadable_unless_person_checked(world):
    one_thread(world)
    pub_thread(world, *[[pub_sub(9100 + i, author=OTHER, content="别人")] for i in range(4)])
    client = make(world)                                    # comment_pages 默认 3：点 3 次还有「查看更多回复」
    unread(lambda: client.reply("3xab", mapped(comment(1001)), "谢谢"), "只读到 3 条回复，还有没展开的")
    assert world.opened == [PUB] and not_typed(world) and len(public_clicks(world)) == client.comment_pages
    world.opened.clear()
    assert make(world).reply("3xab", mapped(comment(1001)), "谢谢", person_checked=True) is None
    assert world.posted == ["谢谢"] and world.opened[:2] == [PUB, WORK]   # 看过了也照样先读（号主回过的还是要拦）


def test_presend_owner_reply_found_even_when_thread_not_fully_read(world):
    one_thread(world)
    pub_thread(world, [pub_sub(9002, content="回过")], *[[pub_sub(9100 + i, author=OTHER, content="别人")] for i in range(4)])
    not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "谢谢"), K.OWNER_REPLIED_TEXT, kind=AlreadyReplied)


@pytest.mark.parametrize("change, why", [
    ({"public_missing": True}, K.PUBLIC_NO_ROOT),           # 这条评论不在作品页第一屏（不滚动）
    ({"public_owner": None}, K.PUBLIC_NO_OWNER),
    ({"public_has_subs": True}, K.PUBLIC_NONE_READ),        # 页面说有楼中楼，却没有「查看更多回复」、一条也没画出来
    ({"public_has_subs": None}, K.PUBLIC_NONE_READ),        # 读不到有没有楼中楼，也一条没读到：不当成没有
])
def test_presend_public_page_unreadable(world, change, why):
    one_thread(world)
    for k, v in change.items():
        setattr(world, k, v)
    unread(lambda: make(world).reply("3xab", mapped(comment(1001)), "谢谢"), why)
    assert world.opened == [PUB] and not_typed(world)
    world.opened.clear()
    assert make(world).reply("3xab", mapped(comment(1001)), "谢谢", person_checked=True) is None
    assert world.posted == ["谢谢"]


def test_presend_replies_never_render_is_unreadable(world):
    one_thread(world)
    pub_thread(world, [pub_sub(9001, author=OTHER, content="别人")], [pub_sub(9003, author=OTHER, content="别人2")])
    world.public_dom = "[]"                                 # 点了以后一直没画出来
    client, clock = timed(world)
    unread(lambda: client.reply("3xab", mapped(comment(1001)), "谢谢"), K.PUBLIC_STUCK.format(n=0))
    assert len(public_clicks(world)) == 1                   # 这一批没画出来就不再点下一批
    assert clock.t - 1000.0 <= K.PRECHECK_BUDGET


def test_presend_last_batch_never_renders_is_unreadable(world):
    one_thread(world)
    pub_thread(world, [pub_sub(9001, author=OTHER, content="别人")])
    world.public_dom = "[]"                                 # 点完按钮没了，但一条也没画出来
    unread(lambda: make(world).reply("3xab", mapped(comment(1001)), "谢谢"), K.PUBLIC_STUCK.format(n=0))


def test_presend_stops_at_budget(world):
    one_thread(world)
    pub_thread(world, [pub_sub(9001, author=OTHER, content="别人")])
    world.ready_seq[K.public_more_btn_js("1001")] = ["mask"] * 100   # 「查看更多回复」一直被遮住
    client, clock = timed(world)

    def slow(url):
        if url == PUB:
            clock.t += K.PRECHECK_BUDGET - 5                # 公开页开了很久：只剩 5 秒
    world.tick = slow
    unread(lambda: client.reply("3xab", mapped(comment(1001)), "谢谢"), "只读到 0 条回复，还有没展开的")
    assert clock.t - 1000.0 <= K.PRECHECK_BUDGET + K.POLL_STEP     # 等遮住的按钮也不超过上限
    assert world.opened == [PUB] and not_typed(world)


def test_presend_opened_past_budget_does_not_click(world):
    one_thread(world)
    pub_thread(world, [pub_sub(9001, author=OTHER, content="别人")])
    client, clock = timed(world)

    def slow(url):
        if url == PUB:
            clock.t += K.PRECHECK_BUDGET                    # 公开页开好时已经到上限
    world.tick = slow
    unread(lambda: client.reply("3xab", mapped(comment(1001)), "谢谢"), "只读到 0 条回复，还有没展开的")
    assert public_clicks(world) == []


def _ts(seconds_before):
    return int((WALL - seconds_before) * 1000)


@pytest.mark.parametrize("checked", [False, True])
def test_presend_sub_target_owner_reply_to_that_person_after_it_blocks(world, checked):
    one_thread(world, count=1, rows=[sub(2001)])
    fan2 = "3xfan000000000002"
    for owner_ts in (_ts(30), None):                        # 号主那条时间读不到：当成在后面
        pub_thread(world, [pub_sub(2001, author=fan2, content="楼中楼", ts=_ts(60)),
                           pub_sub(9002, content="回你了", ts=owner_ts, reply_to=fan2)])
        world.opened.clear()
        not_sent(lambda: make(world).reply("3xab", sub_row(sub(2001)), "谢谢", person_checked=checked),
                 K.OWNER_REPLIED_TEXT, kind=AlreadyReplied)  # 使用者说看过了也不发
        assert world.opened == [PUB] and not_typed(world)


def test_presend_sub_target_owner_reply_before_it_does_not_block(world):
    one_thread(world, count=1, rows=[sub(2001)])
    fan2 = "3xfan000000000002"
    pub_thread(world, [pub_sub(9003, content="更早回过他", ts=_ts(90), reply_to=fan2),     # 在这条楼中楼之前
                       pub_sub(2001, author=fan2, content="楼中楼", ts=_ts(60)),
                       pub_sub(9004, author=OTHER, content="别人", ts=_ts(30))])
    assert make(world).reply("3xab", sub_row(sub(2001)), "谢谢") is None
    assert world.posted == ["谢谢"]


def test_presend_sub_target_owner_replies_someone_else_after_it_is_unreadable(world):
    """回楼中楼时公开页上的 replyTo 填的是谁还没有真页面样本：号主在它之后回过别人，也可能就是回它，宁可转人工。"""
    one_thread(world, count=1, rows=[sub(2001)])
    fan2 = "3xfan000000000002"
    pub_thread(world, [pub_sub(2001, author=fan2, content="楼中楼", ts=_ts(60)),
                       pub_sub(9001, content="回一级评论", ts=_ts(30))])                     # replyTo 是一级评论的作者
    unread(lambda: make(world).reply("3xab", sub_row(sub(2001)), "谢谢"), K.PUBLIC_NO_REPLY_TO)
    assert world.opened == [PUB] and not_typed(world)
    world.opened.clear()
    assert make(world).reply("3xab", sub_row(sub(2001)), "谢谢", person_checked=True) is None
    assert world.posted == ["谢谢"]


def test_presend_sub_target_missing_on_public_page_is_unreadable(world):
    one_thread(world, count=1, rows=[sub(2001)])
    pub_thread(world, [pub_sub(2002, author=OTHER, content="别的")])
    unread(lambda: make(world).reply("3xab", sub_row(sub(2001)), "谢谢"), K.PUBLIC_NO_TARGET)
    world.opened.clear()
    assert make(world).reply("3xab", sub_row(sub(2001)), "谢谢", person_checked=True) is None


def test_presend_sub_target_owner_reply_without_reply_to_is_unreadable(world):
    one_thread(world, count=1, rows=[sub(2001)])
    fan2 = "3xfan000000000002"
    pub_thread(world, [pub_sub(2001, author=fan2, content="楼中楼", ts=_ts(60)),
                       pub_sub(9002, content="回了谁？", ts=_ts(30), reply_to="")])
    unread(lambda: make(world).reply("3xab", sub_row(sub(2001)), "谢谢"), K.PUBLIC_NO_REPLY_TO)
    world.opened.clear()
    assert make(world).reply("3xab", sub_row(sub(2001)), "谢谢", person_checked=True) is None


def test_presend_batch_never_renders_and_button_gone_is_not_complete(world):
    """号主那条在第二批，点了第二批却一直没画出来、按钮已经没了：不能当成读全（审查第一轮严重 1 的 A）。"""
    one_thread(world)
    pub_thread(world, [pub_sub(9001, author=OTHER, content="别人")], [pub_sub(9002, content="早就回过")])
    world.public_never = {1}
    client = make(world)
    unread(lambda: client.reply("3xab", mapped(comment(1001)), "谢谢"), K.PUBLIC_STUCK.format(n=1))
    assert world.opened == [PUB] and not_typed(world) and len(public_clicks(world)) == 2


def test_presend_owner_reply_kept_when_page_replaces_batches(world):
    """第一批里有号主那条，点「查看更多回复」后页面换成第二批：先前读到的不丢（审查第一轮严重 1 的 B）。"""
    one_thread(world)
    pub_thread(world, [pub_sub(9002, content="早就回过"), pub_sub(9001, author=OTHER, content="别人")],
               [pub_sub(9003 + i, author=OTHER, content="别人") for i in range(3)])
    world.public_paged = True
    for checked in (False, True):
        not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "谢谢", person_checked=checked),
                 K.OWNER_REPLIED_TEXT, kind=AlreadyReplied)
    assert not_typed(world)


def test_presend_paged_batches_count_as_new(world):
    """换页显示、每批都是新的：照样能读全、放行。"""
    one_thread(world)
    pub_thread(world, [pub_sub(9001, author=OTHER, content="别人")], [pub_sub(9002, author=OTHER, content="别人2")])
    world.public_paged = True
    assert make(world).reply("3xab", mapped(comment(1001)), "谢谢") is None
    assert world.posted == ["谢谢"]


def test_presend_rows_without_comment_id_do_not_count_as_new(world):
    """点了以后只多出没有 commentId 的行：不算画出了新的（宁可算没读全，复审第二轮次要 1）；号主写的照样拦。"""
    one_thread(world)
    pub_thread(world, [pub_sub(9001, author=OTHER, content="别人")], [pub_sub("", author=OTHER, content="没 id")])
    unread(lambda: make(world).reply("3xab", mapped(comment(1001)), "谢谢"), K.PUBLIC_STUCK.format(n=2))
    pub_thread(world, [pub_sub(9001, author=OTHER, content="别人")], [pub_sub("", content="号主，没 id")])
    not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "谢谢", person_checked=True),
             K.OWNER_REPLIED_TEXT, kind=AlreadyReplied)
    assert not_typed(world)


def test_presend_sub_target_owner_reply_in_unrendered_batch_is_not_sent(world):
    """回楼中楼 2001，号主回它的那条在没画出来的第二批里（审查第一轮严重 1 的 C）。"""
    one_thread(world, count=1, rows=[sub(2001)])
    fan2 = "3xfan000000000002"
    pub_thread(world, [pub_sub(2001, author=fan2, content="楼中楼", ts=_ts(60))],
               [pub_sub(9002, content="回你了", ts=_ts(30), reply_to=fan2)])
    world.public_never = {1}
    unread(lambda: make(world).reply("3xab", sub_row(sub(2001)), "谢谢"), K.PUBLIC_STUCK.format(n=1))
    assert not_typed(world)


def test_presend_page_error_midway_keeps_what_was_read(world):
    """第一批里有号主那条，点第二批时页面脚本出错：读到的号主回复照样拦，使用者确认看过也不发（审查第一轮次要 4）。"""
    one_thread(world)
    pub_thread(world, [pub_sub(9002, content="早就回过")], [pub_sub(9001, author=OTHER, content="别人")])
    world.public_fail_at = 1
    for checked in (False, True):
        not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "谢谢", person_checked=checked),
                 K.OWNER_REPLIED_TEXT, kind=AlreadyReplied)
    assert not_typed(world)
    # 读到的只有别人的：算读不到；使用者确认看过才发
    pub_thread(world, [pub_sub(9001, author=OTHER, content="别人")], [pub_sub(9003, author=OTHER, content="别人2")])
    unread(lambda: make(world).reply("3xab", mapped(comment(1001)), "谢谢"), K.PUBLIC_ERROR.format(name="CdpError"))
    _after(world, public_fail_at=None)                      # 按下以后的回读不再出错
    assert make(world).reply("3xab", mapped(comment(1001)), "谢谢", person_checked=True) is None
    assert world.posted == ["谢谢"]


@pytest.mark.parametrize("where, kind", [(LOGIN_URL, AuthExpired), ("https://www.kuaishou.com/captcha/verify", RiskControl)])
def test_presend_public_page_login_or_verify_is_raised_as_is(world, where, kind):
    one_thread(world)
    world.public_url = where
    with pytest.raises(kind):
        make(world).reply("3xab", mapped(comment(1001)), "谢谢", person_checked=True)
    assert world.opened == [PUB] and not_typed(world)


def test_presend_public_page_errors(world):
    one_thread(world)
    world.public_error = CdpError("x", "断线")                # 页面出错：读不到
    e = not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "谢谢"), kind=RepliesUnreadable)
    assert "CdpError" in str(e) and world.opened == [PUB] and not_typed(world)
    world.opened.clear()
    world.public_error = BrowserError("这个浏览器已经关掉了，请重新打开")   # 浏览器没了：照别的浏览器错，没发出
    e = not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "谢谢", person_checked=True))
    assert "浏览器出错" in str(e) and world.opened == [PUB] and not_typed(world)


def test_presend_unreadable_counts_as_refusal_not_error(world):
    """复查读不到抛的是 RepliesUnreadable（AlreadyReplied 的子类、code 是 NOT_SENT）：service 靠这个类型分辨
    「拒发、转人工」和别的错（service 那边怎么处理在 service 的测试里测）。"""
    one_thread(world)
    world.public_owner = None
    client = make(world)
    e = not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "谢谢"), kind=RepliesUnreadable)
    assert isinstance(e, AlreadyReplied) and e.code == K.NOT_SENT


def test_public_selectors_only_look_inside_that_comment():
    for root in ("1001", "x'); alert(1); ('"):
        item = K.public_item_js(root)
        assert json.dumps(root) in item and ".comment-item" in item and "$props" in item
        assert K.public_more_btn_js(root).count(item) == 1 and "span.more-sub-expand" in K.public_more_btn_js(root)
        assert K.public_author_js(root).count(item) == 1 and "currentAuthor" in K.public_author_js(root)
        assert K.public_subs_js(root).count(item) == 1 and ".comment-sub-item" in K.public_subs_js(root)
        assert "replyTo" in K.public_subs_js(root)
        assert K.public_has_subs_js(root).count(item) == 1 and "hasSubComments" in K.public_has_subs_js(root)


class _PublicDom(http.server.BaseHTTPRequestHandler):
    """只给 /public 这一个网址：公开作品页评论区的 DOM 样本（照采样的结构简化，__vue__ 由页面脚本挂上）。"""

    def do_GET(self):  # noqa: N802
        if self.path != "/public":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = (FIX / "kuaishou-public-dom.html").read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@real_browser
def test_public_selectors_match_saved_public_dom(tmp_path):
    from sph_reply.browser import BrowserPool
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PublicDom)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    pool = BrowserPool({"browser": {"chrome_path": str(LOCAL_CHROMIUM), "call_timeout": 30}}, tmp_path)
    pool.start()
    try:
        with pool.page("acct-ks-public", pool.profile_root / "acct-ks-public") as page:
            page.goto(f"http://127.0.0.1:{srv.server_port}/public", wait_seconds=10)
            assert page.evaluate(K.present_js(K.public_item_js("1001"))) is True
            assert page.evaluate(K.present_js(K.public_item_js("1002"))) is True
            assert page.evaluate(K.present_js(K.public_item_js("9999"))) is False
            assert page.evaluate(f"({K.public_more_btn_js('1001')}).textContent.trim()") == "查看更多回复"
            assert page.evaluate(f"({K.public_more_btn_js('1001')}).closest('.comment-item').id") == "c1001"
            assert page.evaluate(K.present_js(K.public_more_btn_js("1002"))) is False      # 没有楼中楼：没有按钮
            assert page.evaluate(K.present_js(K.public_more_btn_js("9999"))) is False
            assert page.evaluate(K.public_author_js("1001")) == PUB_OWNER
            assert page.evaluate(K.public_author_js("9999")) is None
            assert page.evaluate(K.ready_js(K.public_more_btn_js("1001"))) == "ok"
            # 画出来的楼中楼：只认 $props.comment 正是这条一级评论的 .comment-sub-item（混进来的别的、没有 subComment 的不认）
            assert json.loads(page.evaluate(K.public_subs_js("1001"))) == [
                {"commentId": "5001", "authorId": PUB_OWNER, "content": "谢谢\U0001f60a", "timestamp": 1795008003000,
                 "replyTo": "3xcommenter00001"}]
            assert json.loads(page.evaluate(K.public_subs_js("1002"))) == []
            assert page.evaluate(K.public_subs_js("9999")) is None
            # 一级评论的 hasSubComments（没有楼中楼时页面上也没有「查看更多回复」，靠它分清「没有」和「没读到」）
            assert page.evaluate(K.public_has_subs_js("1001")) is True
            assert page.evaluate(K.public_has_subs_js("1002")) is False
            assert page.evaluate(K.public_has_subs_js("9999")) is None
    finally:
        pool.stop()
        srv.shutdown()
        srv.server_close()


# ---- 「确认」被挡住时记下是什么挡住的（两次「被页面遮住」查不出原因） ----

def test_send_blocked_names_what_covers_it(world, caplog):
    one_thread(world)
    send = K.send_btn_js("1001")
    world.blocked = {send}
    world.blocker = "div.help-float「遇到问题」（固定位置），按钮中心 1256,840，窗口 1366×900"
    client = make(world)
    with caplog.at_level("WARNING"):
        not_sent(lambda: client.reply("3xab", mapped(comment(1001)), "你好"),
                 K.SEND_BLOCKED_TEXT + "（挡住的是 " + world.blocker + "）")
    assert world.posted == [] and ("click_capture", send) not in world.actions
    assert any("挡住" in r.getMessage() and "遇到问题" not in r.getMessage() for r in caplog.records)  # 日志不带页面文字


def test_send_blocked_unreadable_blocker_keeps_plain_text(world):
    one_thread(world)
    world.blocked = {K.send_btn_js("1001")}
    world.blocker = CdpError("x", "断线")                                   # 读挡住的元素本身出错：照旧报没发出
    e = not_sent(lambda: make(world).reply("3xab", mapped(comment(1001)), "你好"), K.SEND_BLOCKED_TEXT)
    assert not isinstance(e, NeedsManualCheck)


def test_blocker_js_does_not_scroll_and_reads_fixed_layer():
    js = K.blocker_js(K.send_btn_js("1001"))
    assert "scrollIntoView" not in js and "el-loading-mask" not in js
    assert "elementFromPoint" in js and "fixed" in js and "innerWidth" in js


# ---- 快手「你对PC版创作者服务平台…」满意度问卷卡片（固定层 .feedback_card）挡住「确认」 ----

def test_feedback_card_hidden_then_sends(world):
    one_thread(world)
    send = K.send_btn_js("1001")
    world.blocked = {send}
    world.feedback_covers = {send}                                          # 问卷卡片藏起来以后「确认」就不被挡了
    client = make(world)
    client.reply("3xab", mapped(comment(1001)), "你好")
    assert world.posted == ["你好"] and world.hidden_feedback >= 1
    assert client.sleeps.count(K.POLL_STEP) == 0                            # 先藏卡片，没白等


def test_feedback_card_hidden_before_send_ready_check(world):
    one_thread(world)
    send = K.send_btn_js("1001")
    make(world).reply("3xab", mapped(comment(1001)), "你好")
    hide = next(i for i, a in enumerate(world.actions) if a == ("evaluate", K.HIDE_FEEDBACK_JS))
    press = world.actions.index(("click_capture", send))
    assert hide < press


def test_hide_feedback_js_only_fixed_cards_never_clicks():
    js = K.HIDE_FEEDBACK_JS
    assert ".feedback_card" in js and "fixed" in js and "display" in js
    assert "click" not in js and "el-loading-mask" not in js
