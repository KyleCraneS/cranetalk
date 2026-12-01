"""抖音、快手、小红书的扫码登录：服务器上的无头浏览器打开平台登录页，截二维码给使用者扫。

BrowserLoginDriver 实现 accounts.LoginDriver：
- start：临时资料夹 login-<随机> 起一个浏览器，打开登录页、切到扫码、截二维码（qr_png）。
- poll：每次自己 `with pool.page(...)` 重新拿页面（Page 不能跨调用保存），读页面上的状态：
  等待扫码 → 已扫码 →（抖音可能）二次验证 → 离开登录页。二维码过期自动刷新一次，再过期就结束。
  平台自己换了二维码（抖音约每分钟换一张）就重截。
- 离开登录页不等于登录成功：最多等 20 秒拿「正向证据」——在页面里调平台的只读接口拿到自己的 uid
  （LOGIN_SPECS[平台]["whoami"]）。拿不到、或者离开后又被弹回登录页，就失败「登录没有生效，请重新扫码」，
  cookie 一个都不导出、不存。
- 成功：导出 cookie（Storage.getCookies），关掉登录用的浏览器。AccountManager 确认号归这次扫码的人、会话存好后
  调 commit，临时资料夹这时才改名成 acct-<平台>-<uid 的 sha256 前 16 位>（同一个号以后用同一个资料夹，
  像同一台设备）；号属于别人就不 commit，那个号原来的资料夹不动。
- submit_verification：把短信验证码填进页面（平台不收密码：只能输密码的验证以出错结束）的验证框（值只经过这一次调用，不保存、不写日志）。
  等验证码期间浏览器被池收掉了 → 这次登录结束「验证超时，请重新扫码」。
- close：关浏览器；没认领的临时资料夹整个删掉（里面可能有登录了一半的 cookie）。

页面脚本（找二维码、切到扫码、状态判断）来自 spikes/browser109/cdp_login.py 和 spikes/*/probe.py，
 在本机 Chromium 109 上对三个平台的登录页（未登录）核对过：二维码位置、快手过期的样子、
三个正向证据接口在未登录时的回答（抖音 status_code 8「用户未登录」、快手页面 axios 报「未登录」、
小红书 selfinfo code -101「无登录信息」）。扫码之后的样子（已扫码、二次验证）还没有真号核对过。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from ..browser.cdp import BrowserError, CdpError
from ..config import PLATFORMS

log = logging.getLogger("sph_reply.platforms")

POLL_GAP = 2.0              # 两次读页面状态至少隔这么久
QR_TIMEOUT = 25.0           # 打开登录页后最多等这么久找二维码（服务器实测约 9 秒）
QR_STEP = 1.5
GOTO_WAIT = 15.0            # 打开登录页最多等 load 事件这么久
MAX_REFRESH = 1             # 二维码过期自动刷新几次
EVIDENCE_SECONDS = 20.0     # 离开登录页后最多等这么久拿正向证据
GOTO_HOME_AFTER = 10.0      # 离开登录页这么久还没到业务首页，就自己打开一次首页（太早会打断快手的 sts 交接）
VERIFY_WAIT = 8.0           # 填了验证码后最多等这么久看验证框消失
AFTER_VERIFY_WAIT = 60.0    # 验证码通过后，登录页最多再停这么久（抖音实测会停一会才跳走）；还不跳走就算没登录成功
PASSWORD_SMS_WAIT = 10.0    # 密码页上点到「短信验证」后，最多再等这么久页面才切成短信验证
REQUEST_CODE_TRIES = 3      # 「获取验证码」最多试着点几次（选项切换后按钮才出来）

NO_EVIDENCE = "登录没有生效，请重新扫码"
QR_EXPIRED = "二维码过期，请重新开始"
BROWSER_GONE = "浏览器中断了，请重新扫码"
VERIFY_TIMEOUT = "验证超时，请重新扫码"
CAPTCHA = "平台要求滑块等人机验证，服务器没法代为完成，请稍后重新扫码"
# 小黑盒要先勾「同意用户协议」才让登录时（真号扫码本来不用勾）：不替人勾，停下说清楚（主会话 11-18 定）
AGREEMENT = "需要在小黑盒同意协议：服务器不替你勾，请先在小黑盒 App 里同意协议，再重新扫码"
VERIFY_FAILED = "验证没有通过，请重新输入"
VERIFIED_NO_LOGIN = "验证通过了，但平台没有完成登录，请重新扫码"
# 网站是明文 http，登录密码不能经过平台：只能输密码的验证直接以出错结束（讯息原样显示给使用者）
PASSWORD_VERIFY = ("{name}这次要求输入密码验证。网站还没有 HTTPS，为了安全平台不收密码，"
                   "请过几分钟重新扫码。")      # {name} 换成平台名
CLOSED = "这次扫码已经关闭，请重新扫码"


class LoginError(Exception):
    """扫码登录出错（讯息是简体中文，可以直接显示；不含 cookie、验证码、密码）。"""


# ---------------------------------------------------------------- 页面脚本

# 页面上可见的元素
_VIS = r"""const vis = e => { if (!e) return false; const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
  return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && parseFloat(s.opacity || '1') > 0.05; };"""

# 找二维码：90–420 像素见方、看得见、有二维码特征（data: 图片、canvas、类名／alt 带 qr/code/scan/二维码）。
# 装饰图片（外链图、没有任何特征）不算。key 用来判断平台有没有换一张二维码。
_FIND_QR_FN = _VIS + r"""
const findQr = () => {
  let best = null;
  for (const e of document.querySelectorAll('canvas, img, svg')) {
    const r = e.getBoundingClientRect();
    if (r.width < 90 || r.height < 90 || r.width > 420 || r.height > 420 || Math.abs(r.width - r.height) > 30 || !vis(e)) continue;
    const cls = e.className && e.className.toString ? e.className.toString() : '';
    const s = cls + ' ' + (e.alt || '') + ' ' + (e.getAttribute('aria-label') || '') + ' ' + (e.src || '').slice(0, 40);
    let score = /qr|code|scan|二维码/i.test(s) ? 10 : 0;
    if (e.tagName === 'CANVAS') score += 5;
    if (e.tagName === 'IMG' && /^data:image/.test(e.src || '')) score += 8;
    if (score === 0) continue;
    if (!best || score > best.score) best = {score, el: e, x: r.left + scrollX, y: r.top + scrollY, w: r.width, h: r.height,
      key: e.tagName === 'IMG' ? (e.src || '').length + ':' + (e.src || '').slice(-48) : e.tagName + r.width};
  }
  return best;
};"""

FIND_QR_JS = "(() => {" + _FIND_QR_FN + r"""
  const q = findQr();
  return q ? {x: q.x, y: q.y, w: q.w, h: q.h, key: q.key} : null;
})()"""

# 切到扫码登录：点文字正好是「扫码登录」之类的标签（不点「扫码即同意」这种协议文字）；
# 小红书默认是短信登录，扫码入口是登录卡片右上角的图标。
SWITCH_JS = "(() => {" + _VIS + r"""
  const want = ['扫码登录', '二维码登录', 'APP扫码登录', '扫码'];
  const els = [...document.querySelectorAll('div,span,a,li,button,p')]
    .filter(e => e.children.length <= 2 && vis(e) && want.includes((e.innerText || '').trim()));
  if (els.length) { els[0].click(); return 'clicked:' + els[0].innerText.trim(); }
  const t = [...document.querySelectorAll('div,span,p,h1,h2')].find(e => e.children.length === 0 && (e.innerText || '').trim() === '短信登录');
  if (t) {
    let card = t; while (card && card.getBoundingClientRect().width < 250) card = card.parentElement;
    if (card) { const r = card.getBoundingClientRect(); const el = document.elementFromPoint(r.right - 22, r.top + 22);
      if (el) { el.click(); return 'clicked-corner-icon'; } }
  }
  return 'no-tab';
})()"""

# 二维码过期后点「刷新」。点到了返回 true。
REFRESH_JS = "(() => {" + _VIS + r"""
  const els = [...document.querySelectorAll('button,div,span,a,p')]
    .filter(e => e.children.length <= 3 && vis(e) && /^(点击刷新|刷新|刷新二维码|重新获取|重新获取二维码)$/.test((e.innerText || '').trim()));
  if (!els.length) return false;
  els[els.length - 1].click();
  return true;
})()"""

_DIALOGS = r"""const dialogs = () => [...document.querySelectorAll('[role=dialog],[class*=modal i],[class*=dialog i],[class*=verify i],[id*=verify i],[class*=popup i]')].filter(vis);"""


# 协议提示（只对小黑盒开）：弹框、提示条里写着「请先阅读并勾选／同意…协议」。页面上只写着「我已阅读并同意」不算
_AGREEMENT_CHECK = r"""
  const tips = [...document.querySelectorAll('[class*=toast i],[class*=message i],[role=alert]')].filter(vis);
  const atext = dtext + '\n' + tips.map(e => e.innerText || '').join('\n');
  if (/请(先)?(阅读并)?(勾选|同意).{0,12}(协议|条款)/.test(atext)) return 'agreement';"""


def _status_js(left: str, left_js: str = "", agreement: bool = False, page_text: bool = True) -> str:
    """状态脚本：返回 waiting／scanned／expired／verify:sms／verify:password／left_login_page，
    另外两个内部值：captcha（滑块之类的人机验证）、gone（页面成了 about:blank，浏览器被重开过）。
    left：网址符合它就算已经离开登录页（之后要拿正向证据才算登录成功）。
    left_js：不为空时代替网址判断（JS 布尔表达式，可以用 findQr；小黑盒登录是弹框、网址不变）。
    agreement：真时在 captcha 后、验证前多认一个 agreement（平台要先勾协议）。
    page_text：假时不拿整页文字判断验证、过期、已扫码，只看弹框和二维码附近的字（小黑盒的登录页就是首页信息流，
    帖子标题里常有「人机验证」「二次验证」「已过期」）。老平台这三个都不给，脚本逐字不变。"""
    cfg = json.dumps({"left": left})
    left_test = f"({left_js})" if left_js else "new RegExp(C.left).test(location.href)"
    return "(() => {" + _FIND_QR_FN + _DIALOGS + "const C = " + cfg + ";" + r"""
  if (!/^https?:/.test(location.href)) return 'gone';""" + (r"""
  const body = document.body ? document.body.innerText : '';""" if page_text else "") + r"""
  const qr = findQr();
  const ds = dialogs();
  const dtext = ds.map(d => d.innerText || '').join('\n');""" + ("" if page_text else r"""
  const body = dtext;""") + r"""
  if (/拖动|滑块|向右滑动|拼图|请完成下列验证|按住左边|点击图中|人机验证/.test(dtext) ||
      (!qr && /拖动滑块|向右滑动|请完成下列验证|人机验证/.test(body))) return 'captcha';""" + (
        _AGREEMENT_CHECK if agreement else "") + r"""
  const verifyRe = /身份验证|安全验证|验证身份|二次验证|账号安全验证|为了你的账号安全|为保障.{0,6}账号安全/;
  if (verifyRe.test(dtext) || (!qr && verifyRe.test(body))) {
    const scope = ds.length ? ds : [document.body];
    const inputs = scope.flatMap(d => [...d.querySelectorAll('input')]).filter(vis);
    const pwd = inputs.some(i => i.type === 'password');
    const code = inputs.some(i => i.type !== 'password' && /验证码|code/i.test((i.placeholder || '') + (i.name || '')));
    return pwd && !code ? 'verify:password' : 'verify:sms';
  }
  if (""" + left_test + r""") return 'left_login_page';
  let area = qr ? qr.el : null;
  for (let i = 0; area && i < 4 && area.parentElement; i++) area = area.parentElement;
  const text = area ? area.innerText || '' : body;
  if (/二维码已失效|二维码失效|二维码已过期|二维码过期|已过期|点击刷新|刷新二维码|(^|\n)\s*刷新\s*(\n|$)/.test(text)) return 'expired';
  if (/扫码成功|已扫码|扫描成功|请在手机上确认|在手机上确认|手机上确认登录|确认登录/.test(text)) return 'scanned';
  return 'waiting';
})()"""


# 二次验证（抖音）：选「短信验证」（有选项时），再点「获取验证码」。返回 sent／option／none。
REQUEST_CODE_JS = "(() => {" + _VIS + _DIALOGS + r"""
  const ds = dialogs();
  const scope = ds.length ? ds : [document.body];
  const els = scope.flatMap(d => [...d.querySelectorAll('div,span,a,button,p,li')])
    .filter(e => vis(e) && e.children.length <= 2 && (e.innerText || '').trim().length <= 12);
  const pick = re => els.find(e => re.test((e.innerText || '').trim()));
  const send = pick(/^(获取|发送)(短信)?验证码$/);
  if (send) { send.click(); return 'sent'; }
  const opt = pick(/短信验证|接收短信/);
  if (opt) { opt.click(); return 'option'; }
  return 'none';
})()"""


def _verify_js(kind: str, value: str) -> str:
    """把短信验证码（kind=sms）填进验证框并提交（只找非密码输入框）。值按 JSON 转义后放进脚本。
    用原生的 value setter 再发 input 事件，React／Vue 的受控输入框才认。找不到输入框返回 false。"""
    return "((kind, value) => {" + _VIS + _DIALOGS + r"""
  const ds = dialogs();
  const scope = ds.length ? ds : [document.body];
  const inputs = scope.flatMap(d => [...d.querySelectorAll('input')]).filter(vis);
  const input = inputs.find(i => i.type !== 'password' && /验证码|code/i.test((i.placeholder || '') + (i.name || '') + (i.getAttribute('aria-label') || '')))
    || inputs.find(i => i.type === 'tel' || i.type === 'number');
  if (!input) return false;
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  input.focus();
  setter.call(input, value);
  input.dispatchEvent(new Event('input', {bubbles: true}));
  input.dispatchEvent(new Event('change', {bubbles: true}));
  const btns = scope.flatMap(d => [...d.querySelectorAll('button,div,span,a')]).filter(e => vis(e) && e.children.length <= 2);
  const ok = btns.find(e => /^(验证|确定|确认|提交|登录|完成|下一步)$/.test((e.innerText || '').trim()));
  if (ok) ok.click(); else input.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}));
  return true;
})(""" + json.dumps(kind) + ", " + json.dumps(value) + ")"


# ---------------------------------------------------------------- 正向证据：在页面里调只读接口拿自己的 uid

# 每个平台的 uid 只取一个接口的一个字段，没有退路：同一个号绝不能因为换了来源而按两个 uid 绑两次，宁可登录失败。
#
# 抖音：creator 用户信息 /web/api/media/user/info/ 的 user.uid（要 status_code==0）。未登录时 status_code 8「用户未登录」
# （本机核对过）。不带 a_bogus 签名（creator 评论列表去签名可用，见 spikes/douyin/out/report.md）。
DOUYIN_WHOAMI_JS = r"""(async () => {
  let j = null;
  try { const r = await fetch('https://creator.douyin.com/web/api/media/user/info/', {credentials: 'include'}); j = await r.json(); }
  catch (e) { return null; }
  const u = j && j.status_code === 0 ? j.user : null;
  if (!u || !u.uid) return null;
  return {uid: String(u.uid), nickname: u.nickname || '', avatar: ((u.avatar_thumb || {}).url_list || [])[0] || ''};
})()"""

# 快手：cp 页面的接口要 __NS_sig3 签名（直接 fetch 回 result 500002「请稍后重试」，本机核对过）。用页面自己的 axios
# （window.$http，拦截器会签名）调 /rest/v2/creator/pc/authority/account/current：未登录时拦截器抛「未登录」（result 109，
# 本机核对过）。成功判据严格是返回里 result === 1，uid 取它 data 里的 userId。返回里没有 result（例如拦截器拆过包）
# 一律不算——真号采样时如果真实返回长那样，再按真实结构改。不用页面 Vuex 里的 userId 补。
KUAISHOU_WHOAMI_JS = r"""(async () => {
  const http = window.$http;
  if (typeof http !== 'function' || typeof http.post !== 'function') return null;
  const ph = (document.cookie.match(/(?:^|;\s*)kuaishou\.web\.cp\.api_ph=([^;]+)/) || [])[1] || '';
  let r;
  try { r = await http.post('/rest/v2/creator/pc/authority/account/current', {'kuaishou.web.cp.api_ph': ph}); }
  catch (e) { return null; }
  const body = r && typeof r === 'object' && r.config && 'data' in r ? r.data : r;   // axios 响应：取 data
  if (!body || typeof body !== 'object' || body.result !== 1) return null;
  const d = body.data;
  if (!d || typeof d !== 'object' || !d.userId) return null;
  return {uid: String(d.userId), nickname: d.userName || '', avatar: d.userAvatar || d.headUrl || ''};
})()"""

# 小红书：创作者页面上有签名函数 window._webmsxyw。签名后调 edith 的 /api/sns/web/v1/user/selfinfo，要 success
# （未登录时 code -101「无登录信息」，本机核对过；不签名是 406）；uid 取签名后 /api/sns/web/v2/user/me 的 user_id
# （guest 不算）。页面上没有签名函数就失败（不退到创作者 galaxy 接口的 userId：没核对过是不是同一套编号）。
XHS_WHOAMI_JS = r"""(async () => {
  if (typeof window._webmsxyw !== 'function') return null;
  const call = async path => {
    try {
      const s = window._webmsxyw(path, undefined) || {};
      const r = await fetch('https://edith.xiaohongshu.com' + path, {credentials: 'include',
        headers: {'X-s': String(s['X-s'] || ''), 'X-t': String(s['X-t'] || '')}});
      return await r.json();
    } catch (e) { return null; }
  };
  const info = await call('/api/sns/web/v1/user/selfinfo');
  if (!info || info.success !== true) return null;
  const me = await call('/api/sns/web/v2/user/me');
  const d = me && me.success === true ? me.data : null;
  if (!d || d.guest === true || !d.user_id) return null;
  const b = (info.data && info.data.basic_info) || {};
  return {uid: String(d.user_id), nickname: b.nickname || d.nickname || '', avatar: b.images || d.images || ''};
})()"""

# B站：页面里 fetch nav（不需要签名）。成功判据严格是 code === 0 且 isLogin === true 且有 mid；mid 当 uid。
BILI_WHOAMI_JS = r"""(async () => {
  let j = null;
  try { const r = await fetch('https://api.bilibili.com/x/web-interface/nav', {credentials: 'include'}); j = await r.json(); }
  catch (e) { return null; }
  const d = j && j.code === 0 ? j.data : null;
  if (!d || d.isLogin !== true || !d.mid) return null;
  return {uid: String(d.mid), nickname: d.uname || '', avatar: d.face || ''};
})()"""


def identity(value: Any) -> dict[str, str] | None:
    """页面脚本的回答整理成 {"uid", "nickname", "avatar"}；没有像样的 uid（空、0、null）返回 None。"""
    if not isinstance(value, dict):
        return None
    uid = value.get("uid")
    if uid is None or isinstance(uid, bool) or isinstance(uid, (dict, list)):
        return None
    uid = str(uid).strip()
    if not uid or uid in ("0", "null", "undefined", "None", "NaN"):
        return None
    return {"uid": uid[:128], "nickname": str(value.get("nickname") or "")[:100],
            "avatar": str(value.get("avatar") or "")[:1000]}


def _whoami(js: str) -> Callable[[Any], dict[str, str] | None]:
    def whoami(page: Any) -> dict[str, str] | None:
        return identity(page.evaluate(js, await_promise=True))
    return whoami


def _spec(url: str, left: str, home_url: str, home_re: str, whoami_js: str) -> dict[str, Any]:
    return {"url": url, "switch_js": SWITCH_JS, "find_qr_js": FIND_QR_JS, "status_js": _status_js(left),
            "refresh_js": REFRESH_JS, "request_code_js": REQUEST_CODE_JS, "verify_js": _verify_js,
            "whoami": _whoami(whoami_js), "home_url": home_url, "home_re": home_re}


# 小黑盒：登录是首页右上角的弹框，网址不变（真页面核对）。
# - 没登录：右上角 div.nav-actions > button.login-btn。SWITCH_JS 那样按「文字正好是登录」找到的是外层 div，
#   在它上面 .click() 不弹扫码框；点 button.login-btn 才弹（弹框里二维码默认就在，不用再点别的）。
# - 已登录：button.login-btn 没了，换成 div.nav-user（头像）。离开登录页＝没有二维码、有 .nav-user、没有登录按钮。
HEYBOX_HOME = "https://www.xiaoheihe.cn/app/bbs/home"
HEYBOX_SWITCH_JS = "(() => {" + _FIND_QR_FN + r"""
  if (findQr()) return 'has-qr';
  const b = document.querySelector('button.login-btn');
  if (!b) return 'no-tab';
  b.click();
  return 'clicked';
})()"""
HEYBOX_LEFT_JS = "!findQr() && !!document.querySelector('.nav-user') && !document.querySelector('button.login-btn')"


def heybox_whoami(page: Any) -> dict[str, str] | None:
    """小黑盒的正向证据：小黑盒的接口都带签名，不能在页面里 fetch，只能重新打开首页、读页面自己发的
    /account/restore_login 响应（heybox.identity_of：status 是 ok 才拿 uid）。页面没发、不是 JSON、没登录都是 None。"""
    from .heybox import HOME, RESTORE, identity_of     # 在这里 import：heybox.py 顶层 import 了本模块
    try:
        hits = page.capture(HOME, [RESTORE], wait_seconds=15) or []
    except BrowserError:
        return None                      # 这次页面没打开：这一轮没有证据，驱动过一会儿再试（最多等 EVIDENCE_SECONDS）
    for h in hits:
        if not isinstance(h, dict) or urlsplit(str(h.get("url") or "")).path != RESTORE:
            continue
        try:
            body = json.loads(str(h.get("text") or ""))
        except ValueError:
            return None
        return identity(identity_of(body))
    return None


KUAISHOU_LOGIN_URL = ("https://passport.kuaishou.com/pc/account/login/?sid=kuaishou.web.cp.api&callback="
                      "https%3A%2F%2Fcp.kuaishou.com%2Frest%2Finfra%2Fsts%3FfollowUrl%3Dhttps%253A%252F%252F"
                      "cp.kuaishou.com%252Fprofile%26setRootDomain%3Dtrue")

LOGIN_SPECS: dict[str, dict[str, Any]] = {
    # 登录页就是首页；登录后跳到 /creator-micro/...
    "douyin": _spec("https://creator.douyin.com/", r"^https://creator\.douyin\.com/creator-micro/",
                    "https://creator.douyin.com/creator-micro/home", r"^https://creator\.douyin\.com/creator-micro/",
                    DOUYIN_WHOAMI_JS),
    # passport 登录后经 cp 的 /rest/infra/sts 交接，再到 /profile；sts 没走完 cp 的会话不算数（正向证据把关）
    "kuaishou": _spec(KUAISHOU_LOGIN_URL, r"^https://cp\.kuaishou\.com/",
                      "https://cp.kuaishou.com/profile", r"^https://cp\.kuaishou\.com/(?!rest/)", KUAISHOU_WHOAMI_JS),
    "xiaohongshu": _spec("https://creator.xiaohongshu.com/login", r"^https://creator\.xiaohongshu\.com/(?!login)",
                         "https://creator.xiaohongshu.com/new/home", r"^https://creator\.xiaohongshu\.com/(?!login)",
                         XHS_WHOAMI_JS),
    # 登录后跳到 member／www／space 任一个 bilibili.com 子域才算离开登录页；首页用创作中心
    "bilibili": _spec("https://passport.bilibili.com/login?gourl=https%3A%2F%2Fmember.bilibili.com%2Fplatform%2Fhome",
                      r"^https://(member|www|space)\.bilibili\.com/", "https://member.bilibili.com/platform/home",
                      r"^https://(member|www|space)\.bilibili\.com/", BILI_WHOAMI_JS),
    # 登录是首页弹框、网址不变：离开登录页看页面元素（HEYBOX_LEFT_JS）；平台要先勾协议时停下（不替人勾）
    "heybox": {**_spec(HEYBOX_HOME, "", HEYBOX_HOME, r"^https://www\.xiaoheihe\.cn/", "null"),
               "switch_js": HEYBOX_SWITCH_JS,
               "status_js": _status_js("", left_js=HEYBOX_LEFT_JS, agreement=True, page_text=False),
               "whoami": heybox_whoami},
}


def profile_name(platform: str, uid: str) -> str:
    """这个号的浏览器资料夹名：acct-<平台>-<uid 的 sha256 前 16 位>（不把 uid 本身写进路径）。"""
    return f"acct-{platform}-{hashlib.sha256(str(uid).encode('utf-8')).hexdigest()[:16]}"


# ---------------------------------------------------------------- 登录器

class BrowserLoginDriver:
    """一次扫码登录。构造很快、不碰浏览器；耗时的在 start()／poll()。线程：同一时间只有一个线程调它
    （AccountManager 的 _drive_login 或 submit_login_verification），close() 可以从别的线程来。"""

    def __init__(self, platform: str, pool: Any, profile_root: Path | str, *, spec: dict[str, Any] | None = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
        if spec is None and platform not in LOGIN_SPECS:
            raise ValueError(f"这个平台没有浏览器扫码登录：{platform}")
        self.platform = platform
        self.pool = pool
        self.spec = spec if spec is not None else LOGIN_SPECS[platform]
        self.profile_root = Path(profile_root)
        self.key = "login-" + secrets.token_hex(8)
        self.profile = self.profile_root / self.key
        self._clock = clock
        self._sleep = sleep
        self._qr: bytes | None = None
        self._qr_key: Any = None
        self._state = "waiting"
        self._verify_kind: str | None = None
        self._final: dict[str, Any] | None = None     # 结束了（ok／expired／error）就一直回答它
        self._result: dict[str, Any] | None = None
        self._refreshes = 0
        self._left_at: float | None = None
        self._ever_left = False                       # 离开过登录页：之后再回到登录页就是登录没生效
        self._went_home = False
        self._code_tries = 0
        self._code_sent = False
        self._password_tried = False
        self._password_wait_until: float | None = None
        self._verified_at: float | None = None        # 验证码通过（验证框消失）的时间；验证框又出现就清掉
        self._next_poll = 0.0
        self._adopted = False
        self._closed = False

    # ---- LoginDriver

    def start(self) -> None:
        with self._page() as page:
            page.goto(self.spec["url"], wait_seconds=GOTO_WAIT)
            if not self._capture_qr(page, switch=True):
                raise LoginError("登录页上没有找到二维码，请稍后再试")

    def qr_png(self) -> bytes | None:
        return self._qr

    def poll(self) -> dict[str, Any]:
        if self._final is not None:
            return dict(self._final)
        if self._closed:
            return self._finish("error", CLOSED)
        wait = self._next_poll - self._clock()
        if wait > 0:
            self._sleep(wait)
        self._next_poll = self._clock() + POLL_GAP
        succeeded = False
        with self._page() as page:
            status = self._read_status(page)
            if status is None:                       # 页面正在跳转，读不到：这次不改状态
                return self._out(self._state, self._verify_kind if self._state == "verify_required" else None)
            if status == "gone":                     # 浏览器被池收掉后重开成了空白页
                return self._finish("error", VERIFY_TIMEOUT if self._verify_kind else BROWSER_GONE)
            if status == "captcha":
                return self._finish("error", CAPTCHA)
            if status == "agreement":                # 平台要先勾协议（只有小黑盒的状态脚本会回）：不替人勾，停下
                return self._finish("error", AGREEMENT)
            if status.startswith("verify:"):
                if status == "verify:password":      # 不收密码：先试着点一次「短信验证」，没用就明确出错
                    return self._on_password_page(page)
                return self._on_verify(page, "sms")
            self._verify_kind = None
            if status == "left_login_page":
                out = self._on_left(page)
                if out is not None:
                    return out
                succeeded = True                    # 拿到正向证据了：出了 with 再导出结果、关浏览器
            else:
                if self._ever_left:                  # 离开过登录页又被弹回来：平台没认这次登录，不再重等 20 秒
                    log.warning("登录 %s：离开登录页后又回到了登录页，不算登录成功", self.platform)
                    return self._finish("error", NO_EVIDENCE)
                self._left_at = None
                if self._verified_at is not None:
                    # 验证码已经通过：平台跳走之前登录页还会停一会（二维码可能换了、显示过期），这时不是「等扫码」，
                    # 不截新码、不点刷新，照旧是「正在验证」；停太久就算没登录成功
                    if self._clock() - self._verified_at >= AFTER_VERIFY_WAIT:
                        log.warning("登录 %s：验证码通过 %.0f 秒还停在登录页，不算登录成功",
                                    self.platform, self._clock() - self._verified_at)
                        return self._finish("error", VERIFIED_NO_LOGIN)
                    return self._out("verifying")
                if status == "expired":
                    return self._on_expired(page)
                if status == "scanned":
                    return self._out("scanned")
                self._recapture_if_changed(page)
                return self._out("waiting")
        if succeeded:
            return self._on_success()
        return self._out(self._state)

    def submit_verification(self, code: str | None = None) -> None:
        """把短信验证码填进页面并提交，等验证框消失（最多 VERIFY_WAIT 秒）。没消失 → LoginError（请人重填）。
        值不保存、不写日志，出错讯息里也不带。

        等人填验证码的时候没有人碰这个浏览器，浏览器池可能把它当空闲的收掉（池没有「钉住」的接口）。
        这时页面已经是重开的空白页：这次登录直接结束（「验证超时，请重新扫码」），正常返回，
        AccountManager 接着 poll() 就会拿到这个结果，不会一直停在「验证没有通过」。"""
        if self._final is not None:
            return
        value = code.strip() if isinstance(code, str) else ""
        if not value:
            raise LoginError("请输入验证码")
        with self._page() as page:
            if self._read_status(page) == "gone":
                log.warning("登录 %s：等验证码期间浏览器被收掉了", self.platform)
                self._finish("error", VERIFY_TIMEOUT)
                return
            if not page.evaluate(self.spec["verify_js"]("sms", value)):
                raise LoginError("页面上没有找到验证框，请重新扫码")
            del value
            deadline = self._clock() + VERIFY_WAIT
            while True:
                self._sleep(1.0)
                status = self._read_status(page)
                if status is not None and not status.startswith("verify:"):
                    self._verified_at = self._clock()
                    return
                if self._clock() >= deadline:
                    raise LoginError(VERIFY_FAILED)

    def result(self) -> dict[str, Any]:
        if self._result is None:
            raise LoginError("还没有登录成功")
        return {**self._result, "session_state": dict(self._result["session_state"])}

    def commit(self) -> None:
        """号确认归这次扫码的人、会话也存好之后由 AccountManager 调用：临时资料夹这时才改名成这个号的
        acct-<平台>-<hash>（换掉旧的）。号属于别人时不会调用，close() 会把临时资料夹删掉，那个号的资料夹不动。"""
        if self._result is None or self._adopted or self._closed:
            return
        self._adopt_profile(self._result["session_state"]["profile"])

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.pool.close(self.key)
        except Exception as exc:  # noqa: BLE001 — 关不掉也要接着删资料夹
            log.warning("关登录浏览器 %s 时出错（%s）", self.key, type(exc).__name__)
        if not self._adopted:
            shutil.rmtree(self.profile, ignore_errors=True)

    # ---- 内部

    def _page(self) -> Any:
        if self._closed:
            raise LoginError(CLOSED)
        return self.pool.page(self.key, self.profile)

    def _out(self, state: str, verify_kind: str | None = None, error: str = "") -> dict[str, Any]:
        self._state = state
        return {"state": state, "verify_kind": verify_kind, "error": error}

    def _finish(self, state: str, error: str = "") -> dict[str, Any]:
        self._final = self._out(state, None, error)
        return dict(self._final)

    def _read_status(self, page: Any) -> str | None:
        try:
            status = page.evaluate(self.spec["status_js"])
        except CdpError:
            return None                              # 跳转中执行环境没了之类：下次再读
        return status if isinstance(status, str) else "waiting"

    def _capture_qr(self, page: Any, switch: bool, old_key: Any = None) -> bool:
        """找二维码并截下来。old_key 给了就等换成新的一张（等不到也截现在的）。找不到返回 False。"""
        deadline = self._clock() + QR_TIMEOUT
        while True:
            try:
                box = page.evaluate(self.spec["find_qr_js"])
            except CdpError:
                box = None
            fresh = isinstance(box, dict) and (old_key is None or box.get("key") != old_key)
            if isinstance(box, dict) and (fresh or self._clock() >= deadline):
                clip = {"x": float(box["x"]), "y": float(box["y"]), "width": float(box["w"]), "height": float(box["h"])}
                self._qr = page.screenshot(clip=clip)
                self._qr_key = box.get("key")
                return True
            if self._clock() >= deadline:
                return False
            if switch and box is None:
                try:
                    page.evaluate(self.spec["switch_js"])
                except CdpError:
                    pass
            self._sleep(QR_STEP)

    def _recapture_if_changed(self, page: Any) -> None:
        try:
            box = page.evaluate(self.spec["find_qr_js"])
        except CdpError:
            return
        if isinstance(box, dict) and box.get("key") != self._qr_key:
            self._capture_qr(page, switch=False)

    def _on_expired(self, page: Any) -> dict[str, Any]:
        if self._refreshes >= MAX_REFRESH:
            return self._finish("expired", QR_EXPIRED)
        self._refreshes += 1
        old = self._qr_key
        try:
            clicked = page.evaluate(self.spec["refresh_js"])
        except CdpError:
            clicked = False
        if not clicked:                              # 没有刷新按钮：重新打开登录页
            page.goto(self.spec["url"], wait_seconds=GOTO_WAIT)
            old = None
        if not self._capture_qr(page, switch=True, old_key=old):
            return self._finish("expired", QR_EXPIRED)
        log.info("登录 %s 的二维码过期，已刷新", self.platform)
        return self._out("waiting")

    def _on_password_page(self, page: Any) -> dict[str, Any]:
        """只能输密码的验证：平台不收密码。先点一次「短信验证」选项（点不到就直接出错结束）；点到了，
        页面切换可能比一次 poll 慢，最多再等 PASSWORD_SMS_WAIT 秒，这段时间里仍是密码页不算出错，
        变成 verify:sms 就照短信流程走；超过了还是密码页才以出错结束。"""
        if not self._password_tried:
            self._password_tried = True
            try:
                r = page.evaluate(self.spec["request_code_js"])
            except CdpError:
                r = None
            if r in ("option", "sent"):
                self._password_wait_until = self._clock() + PASSWORD_SMS_WAIT
        if self._password_wait_until is not None and self._clock() < self._password_wait_until:
            return self._out("scanned")
        name = PLATFORMS.get(self.platform) or "平台"
        return self._finish("error", PASSWORD_VERIFY.format(name=name))

    def _on_verify(self, page: Any, kind: str) -> dict[str, Any]:
        self._verify_kind = kind
        self._left_at = None
        self._verified_at = None                     # 验证框又出现了：要重新填
        if kind == "sms" and not self._code_sent and self._code_tries < REQUEST_CODE_TRIES:
            self._code_tries += 1
            try:
                r = page.evaluate(self.spec["request_code_js"])
            except CdpError:
                r = None
            self._code_sent = r is True or r == "sent"
        return self._out("verify_required", kind)

    def _on_left(self, page: Any) -> dict[str, Any] | None:
        """已离开登录页：拿正向证据。拿到返回 None（由 poll 收尾），拿不到返回这次的状态。"""
        now = self._clock()
        self._ever_left = True
        if self._left_at is None:
            self._left_at = now
        try:
            who = self.spec["whoami"](page)
        except CdpError:
            who = None
        who = identity(who)
        if who is not None:
            # 正向证据到手：这时才导出 cookie
            self._result = {**who, "session_state": {"cookies": list(page.cookies()), "profile": ""}}
            return None
        if now - self._left_at >= EVIDENCE_SECONDS:
            log.warning("登录 %s：离开登录页 %.0f 秒还拿不到自己的 uid，不算登录成功", self.platform, now - self._left_at)
            return self._finish("error", NO_EVIDENCE)
        if not self._went_home and now - self._left_at >= GOTO_HOME_AFTER:
            try:
                at_home = re.match(self.spec["home_re"], page.url() or "") is not None
            except CdpError:
                at_home = False
            if not at_home:
                self._went_home = True
                page.goto(self.spec["home_url"], wait_seconds=GOTO_WAIT)
        return self._out("verifying" if self._verified_at is not None else "scanned")

    def _on_success(self) -> dict[str, Any]:
        """拿到正向证据：关掉登录用的浏览器（之后 commit() 才能给资料夹改名），定下这个号的资料夹名。
        这时还不改名：号可能属于别人，要等 AccountManager 确认归属后调 commit()。"""
        assert self._result is not None
        try:
            self.pool.close(self.key)
        except Exception as exc:  # noqa: BLE001
            log.warning("关登录浏览器 %s 时出错（%s）", self.key, type(exc).__name__)
        self._result["session_state"]["profile"] = profile_name(self.platform, self._result["uid"])
        log.info("登录 %s 成功（拿到了正向证据）", self.platform)
        return self._finish("ok")

    def _adopt_profile(self, name: str) -> None:
        """临时资料夹改名成这个号的资料夹；已有旧的就换掉。旧的正被别的浏览器用（改不了名）时保留旧的，
        这次的 cookie 照样存（资料夹只是缓存，客户端会用 cookie 重建登录态），临时资料夹在 close() 删掉。"""
        target = self.profile_root / name
        for attempt in range(5):                     # 浏览器进程刚被杀，文件锁可能晚一点才放
            old: Path | None = None
            try:
                if target.exists():
                    old = self.profile_root / f"old-{name}-{secrets.token_hex(4)}"
                    target.rename(old)
                try:
                    self.profile.rename(target)
                except OSError:
                    if old is not None:
                        old.rename(target)           # 放回去
                    raise
                if old is not None:
                    shutil.rmtree(old, ignore_errors=True)
                self._adopted = True
                return
            except OSError as exc:
                if attempt == 4:
                    log.warning("登录 %s：浏览器资料夹改名失败（%s），这次用 cookie，资料夹以后重建",
                                self.platform, type(exc).__name__)
                    return
                self._sleep(0.5)
