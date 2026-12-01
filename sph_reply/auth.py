"""放到公网时的登录：一个访问密码，登录后发一个会话 cookie。连续输错会锁一段时间。

本机使用（127.0.0.1）不需要这一套；`[web] public = true` 时才启用，而且没设密码就不让启动。
密码只存 scrypt 哈希，从不写进日志。
"""
from __future__ import annotations

import ctypes
import hashlib
import hmac
import json
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

COOKIE = "sph_session"
SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}
MAX_FAILS = 5               # 同一个地址连续输错这么多次
LOCK_SECONDS = 15 * 60      # 就锁这么久
FAIL_WINDOW = 15 * 60


class AuthNotConfigured(Exception):
    """要求登录，但还没有设访问密码。"""


def hash_password(password: str) -> dict[str, Any]:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, dklen=32, **SCRYPT)
    return {"algo": "scrypt", **SCRYPT, "salt": salt.hex(), "hash": digest.hex()}


def verify_password(password: str, stored: dict[str, Any]) -> bool:
    try:
        digest = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(stored["salt"]), dklen=32,
                                n=int(stored["n"]), r=int(stored["r"]), p=int(stored["p"]))
    except (KeyError, ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), str(stored.get("hash", "")))


class Gate:
    """登录状态。会话只放在内存里：重启之后要重新登录。"""

    def __init__(self, password_file: str | Path, clock: Callable[[], float] = time.time,
                 max_age: int = 30 * 86400) -> None:
        path = Path(password_file)
        try:
            self.stored = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise AuthNotConfigured(f"还没有设访问密码（{path.name}）。先运行：sph-reply passwd") from None
        if not isinstance(self.stored, dict) or "hash" not in self.stored:
            raise AuthNotConfigured("访问密码文件格式不对，请重新运行：sph-reply passwd")
        self.clock = clock
        self.max_age = max_age
        self.sessions: dict[str, float] = {}
        self.fails: dict[str, list[float]] = {}
        self.locked_until: dict[str, float] = {}
        self.lock = threading.Lock()

    def locked(self, who: str) -> int:
        """这个地址还要等几秒才能再试；0 表示可以试。"""
        with self.lock:
            left = self.locked_until.get(who, 0) - self.clock()
            return int(left) + 1 if left > 0 else 0

    def login(self, who: str, password: str) -> str | None:
        """密码对就返回会话令牌，不对返回 None 并记一次失败。"""
        if self.locked(who):
            return None
        if verify_password(password, self.stored):
            token = secrets.token_urlsafe(32)
            with self.lock:
                self.fails.pop(who, None)
                now = self.clock()
                self.sessions = {t: exp for t, exp in self.sessions.items() if exp > now}
                self.sessions[token] = now + self.max_age
            return token
        with self.lock:
            now = self.clock()
            recent = [t for t in self.fails.get(who, []) if now - t < FAIL_WINDOW] + [now]
            self.fails[who] = recent
            if len(recent) >= MAX_FAILS:
                self.locked_until[who] = now + LOCK_SECONDS
                self.fails.pop(who, None)
        return None

    def valid(self, token: str | None) -> bool:
        if not token:
            return False
        with self.lock:
            exp = self.sessions.get(token)
            if exp is None:
                return False
            if exp <= self.clock():
                self.sessions.pop(token, None)
                return False
            return True

    def logout(self, token: str | None) -> None:
        with self.lock:
            self.sessions.pop(token or "", None)


# ---- Windows DPAPI：服务器上的 AI 密钥用它加密保存 ----

class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_ulong), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(data: bytes, decrypt: bool, machine: bool = False) -> bytes:
    if sys.platform != "win32":
        raise OSError("DPAPI 只在 Windows 上可用")
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    blob_out = _Blob()
    crypt = ctypes.windll.crypt32  # type: ignore[attr-defined]
    flags = 0x1 | (0x4 if machine else 0)      # 不弹界面；machine=True 时整台机器可解
    if decrypt:
        ok = crypt.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None, flags, ctypes.byref(blob_out))
    else:
        ok = crypt.CryptProtectData(ctypes.byref(blob_in), None, None, None, None, flags, ctypes.byref(blob_out))
    if not ok:
        raise OSError("DPAPI 处理失败")
    try:
        return ctypes.string_at(blob_out.data, blob_out.size)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.data)  # type: ignore[attr-defined]


def dpapi_protect(data: bytes, machine: bool = False) -> bytes:
    return _dpapi(data, decrypt=False, machine=machine)


def dpapi_unprotect(data: bytes) -> bytes:
    return _dpapi(data, decrypt=True)


# ---- 登录页 ----

# 两种登录页共用的翡翠样式（卡片、标志、输入框、按钮、错误提示，含深色模式）
_HEAD = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>登录 · CraneTalk</title>
<style>
:root{color-scheme:light dark}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px;font:14px/1.6 "HarmonyOS Sans SC","MiSans","PingFang SC","Microsoft YaHei UI","Microsoft YaHei",sans-serif;
  color:#17231E;background:radial-gradient(800px 420px at 12% -10%,rgba(18,162,121,.14),transparent 70%),radial-gradient(700px 380px at 96% -10%,rgba(229,154,18,.12),transparent 70%),#F5F3EE}
.card{width:min(380px,100%);padding:32px 28px 28px;border-radius:20px;background:#fff;border:1px solid rgba(23,35,30,.06);box-shadow:0 2px 4px rgba(23,35,30,.04),0 24px 48px -18px rgba(23,35,30,.2)}
.mark{width:48px;height:48px;border-radius:14px;display:grid;place-items:center;background:linear-gradient(145deg,#12A279,#086449);box-shadow:0 6px 14px -6px rgba(11,127,94,.6)}
h1{margin:18px 0 2px;font-size:20px}
p{margin:0;color:#5F6C65;font-size:13px}
label{display:block;margin:22px 0 6px;font-weight:600}
input{width:100%;height:44px;padding:0 14px;border-radius:12px;border:1px solid #D8D4CA;font:inherit;font-size:15px;background:#fff;color:#17231E;outline:0}
input:focus{border-color:#0B7F5E;box-shadow:0 0 0 3px #CFEBDF}
button{width:100%;height:44px;margin-top:16px;border:0;border-radius:12px;background:#0B7F5E;color:#fff;font:inherit;font-size:15px;font-weight:600;cursor:pointer;box-shadow:0 6px 14px -6px rgba(11,127,94,.6)}
button:hover{background:#086449}
button:focus-visible,input:focus-visible{outline:2px solid #0B7F5E;outline-offset:2px}
.err{margin-top:14px;padding:10px 12px;border-radius:10px;background:#FDEBF1;color:#B02A5B;font-size:13px}
.foot{margin-top:18px;font-size:12px;color:#5F6C65}
@media (prefers-color-scheme:dark){body{color:#ECF2EE;background:#0E1412}.card{background:#171F1C;border-color:rgba(255,255,255,.06)}
  p,.foot{color:#8F9C95}input{background:#171F1C;color:#ECF2EE;border-color:#394740}.err{background:#331826;color:#F59BBD}}
"""
_MARK = """<div class="mark" aria-hidden="true"><svg width="26" height="26" viewBox="0 0 24 24"><path fill="#fff" d="M4 6.5A3.5 3.5 0 0 1 7.5 3h9A3.5 3.5 0 0 1 20 6.5v7a3.5 3.5 0 0 1-3.5 3.5H11l-4.5 3.8V17A3.5 3.5 0 0 1 4 13.5Z"/><path fill="none" stroke="#0B7F5E" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" d="M8.2 10.2l2.6 2.6 5-5.2"/></svg></div>"""

LOGIN_PAGE = _HEAD + """</style></head>
<body><form class="card" method="post" action="/login">
""" + _MARK + """
<h1>CraneTalk</h1>
<p>输入访问密码进入平台</p>
<label for="pw">访问密码</label>
<input id="pw" name="password" type="password" autocomplete="current-password" required autofocus>
<button type="submit">登录</button>
{message}
<p class="foot">忘了密码：在运行平台的电脑上执行 sph-reply passwd 重新设置。</p>
</form></body></html>"""


def login_page(message: str = "") -> str:
    return LOGIN_PAGE.replace("{message}", f'<div class="err" role="alert">{message}</div>' if message else "")


# 多账号平台的登录页：「登录」「注册」两个分页。页面的内容安全策略不许内联脚本，
# 所以表单逻辑放在 /static/login.js（USER_LOGIN_JS），用 fetch 打 /api/auth/login、/api/auth/register。
# 样式用平台的翡翠设计变量（浅色、深色两套）；宽屏时左边用一小段「评论 → 拟好的回复」说明这是什么。
USER_LOGIN_PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>登录 · CraneTalk</title>
<style>
:root{color-scheme:light;--canvas:#F5F3EE;--surface:#FFFFFF;--surface-2:#FAF9F6;--sunk:#F1EFE9;--line:#EAE7E0;
  --ink:#17231E;--ink-2:#44524B;--ink-3:#5F6C65;--ctl:#878F89;--jade-50:#E7F5EF;--jade-100:#CFEBDF;--jade-500:#12A279;
  --jade-600:#0B7F5E;--jade-700:#086449;--on-primary:#FFFFFF;--amber-50:#FDF4DF;--amber-700:#8A5A00;--rose-50:#FDEBF1;
  --rose-700:#B02A5B;--coral-100:#FAD3C8;--coral-700:#A8351E;--violet-100:#DDD5FB;--violet-700:#5740C0;
  --shadow-card:0 1px 2px rgba(23,35,30,.04),0 10px 28px -10px rgba(23,35,30,.12);--shadow-primary:0 6px 14px -6px rgba(11,127,94,.6)}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){color-scheme:dark;--canvas:#0E1412;--surface:#171F1C;--surface-2:#1B2521;
  --sunk:#212C27;--line:#27332E;--ink:#ECF2EE;--ink-2:#B7C3BC;--ink-3:#8F9C95;--ctl:#727E78;--jade-50:#12271F;--jade-100:#18372B;
  --jade-500:#2FC597;--jade-600:#23B187;--jade-700:#62DAB2;--on-primary:#04140E;--amber-50:#2B2311;--amber-700:#F4C76B;
  --rose-50:#331826;--rose-700:#F59BBD;--coral-100:#47251C;--coral-700:#F9A794;--violet-100:#30295A;--violet-700:#BBABFA;
  --shadow-card:0 1px 2px rgba(0,0,0,.3),0 12px 28px -12px rgba(0,0,0,.55);--shadow-primary:0 6px 14px -6px rgba(35,177,135,.45)}}
:root[data-theme="dark"]{color-scheme:dark;--canvas:#0E1412;--surface:#171F1C;--surface-2:#1B2521;--sunk:#212C27;--line:#27332E;
  --ink:#ECF2EE;--ink-2:#B7C3BC;--ink-3:#8F9C95;--ctl:#727E78;--jade-50:#12271F;--jade-100:#18372B;--jade-500:#2FC597;--jade-600:#23B187;
  --jade-700:#62DAB2;--on-primary:#04140E;--amber-50:#2B2311;--amber-700:#F4C76B;--rose-50:#331826;--rose-700:#F59BBD;
  --coral-100:#47251C;--coral-700:#F9A794;--violet-100:#30295A;--violet-700:#BBABFA;
  --shadow-card:0 1px 2px rgba(0,0,0,.3),0 12px 28px -12px rgba(0,0,0,.55);--shadow-primary:0 6px 14px -6px rgba(35,177,135,.45)}
*{box-sizing:border-box}
html,body{margin:0}
body{min-height:100vh;display:grid;place-items:center;padding:24px;font:14px/1.6 "HarmonyOS Sans SC","MiSans","PingFang SC","Microsoft YaHei UI","Microsoft YaHei",sans-serif;color:var(--ink);background:var(--canvas)}
.shell{width:min(920px,100%);display:grid;grid-template-columns:minmax(0,1fr) 400px;border-radius:24px;background:var(--surface);border:1px solid var(--line);box-shadow:var(--shadow-card);overflow:hidden}
.intro{display:flex;flex-direction:column;gap:22px;padding:36px 36px 32px;background:var(--surface-2);border-right:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:12px}
.mark{width:44px;height:44px;flex:none;border-radius:13px;display:grid;place-items:center;background:linear-gradient(145deg,var(--jade-500),var(--jade-700));box-shadow:var(--shadow-primary)}
.mark svg{width:26px;height:26px}
.mark .b{fill:var(--on-primary)}.mark .c{fill:none;stroke:var(--jade-600);stroke-width:2.2;stroke-linecap:round;stroke-linejoin:round}
.brand b{display:block;font-size:17px;line-height:1.3}
.brand span{font-size:12px;color:var(--ink-3)}
.intro h2{margin:0;font-size:22px;line-height:1.35;letter-spacing:.01em}
.intro h2 em{font-style:normal;color:var(--jade-700)}
.sample{display:flex;flex-direction:column;gap:10px;padding:16px;border-radius:16px;background:var(--surface);border:1px solid var(--line)}
.fan{display:flex;gap:10px;align-items:flex-start}
.av{width:30px;height:30px;flex:none;border-radius:50%;display:grid;place-items:center;font-size:13px;font-weight:600;background:var(--coral-100);color:var(--coral-700)}
.fan small{display:block;font-size:12px;color:var(--ink-3)}
.fan p{margin:2px 0 0;display:inline-block;padding:7px 12px;border-radius:4px 14px 14px 14px;background:var(--sunk);font-weight:600}
.reply{margin-left:40px;padding:9px 12px 10px;border-radius:4px 14px 14px 14px;background:var(--jade-50);border:1px solid var(--jade-100)}
.reply small{display:block;font-size:11px;font-weight:600;color:var(--jade-700);letter-spacing:.04em}
.reply p{margin:2px 0 0;font-weight:600}
.meta{display:flex;flex-wrap:wrap;gap:6px;margin-left:40px}
.chip{display:inline-flex;align-items:center;gap:5px;height:22px;padding:0 9px;border-radius:999px;background:var(--sunk);color:var(--ink-2);font-size:12px}
.chip i{width:7px;height:7px;border-radius:50%;background:var(--jade-500)}
.facts{margin:auto 0 0;padding:0;list-style:none;display:flex;flex-direction:column;gap:6px;font-size:13px;color:var(--ink-2)}
.facts li{display:flex;gap:8px;align-items:baseline}
.facts li::before{content:"";width:6px;height:6px;flex:none;border-radius:2px;background:var(--jade-600);transform:translateY(-2px)}
.card{padding:36px 32px 28px}
h1{margin:0 0 2px;font-size:20px}
.lead{margin:0;color:var(--ink-3);font-size:13px}
.tabs{display:flex;gap:4px;margin:20px 0 6px;padding:4px;border-radius:12px;background:var(--sunk);border:1px solid var(--line)}
.tabs button{flex:1;height:40px;margin:0;border:0;border-radius:9px;background:transparent;color:var(--ink-2);font:inherit;font-size:14px;cursor:pointer;box-shadow:none}
.tabs button:hover{color:var(--ink)}
.tabs button[aria-selected="true"]{background:var(--surface);color:var(--jade-700);font-weight:600;box-shadow:0 1px 3px rgba(23,35,30,.12),0 0 0 1px var(--jade-600)}
label{display:block;margin:16px 0 6px;font-weight:600}
.opt{font-weight:400;color:var(--ink-3);font-size:12px}
input{width:100%;height:44px;padding:0 14px;border-radius:12px;border:1px solid var(--ctl);font:inherit;font-size:15px;background:var(--surface);color:var(--ink);outline:0;transition:border-color .15s,box-shadow .15s}
input::placeholder{color:var(--ink-3)}
input:hover{border-color:var(--ink-3)}
input:focus{border-color:var(--jade-600);box-shadow:0 0 0 3px var(--jade-100)}
input[aria-invalid="true"]{border-color:var(--rose-700)}
.go{width:100%;height:46px;margin-top:20px;border:0;border-radius:12px;background:var(--jade-600);color:var(--on-primary);font:inherit;font-size:15px;font-weight:600;cursor:pointer;box-shadow:var(--shadow-primary)}
.go:hover{background:var(--jade-700)}
.go[disabled]{opacity:.6;cursor:progress}
button:focus-visible,input:focus-visible{outline:2px solid var(--jade-600);outline-offset:2px}
.err{display:flex;gap:8px;margin-top:14px;padding:10px 12px;border-radius:10px;background:var(--rose-50);color:var(--rose-700);font-size:13px;line-height:1.5}
.err::before{content:"!";width:18px;height:18px;flex:none;display:grid;place-items:center;border-radius:50%;background:var(--rose-700);color:var(--surface);font-weight:700;font-size:12px}
.err.note{background:var(--jade-50);color:var(--jade-700)}
.err.note::before{content:"✓";background:var(--jade-600)}
.foot{margin:18px 0 0;padding-top:14px;border-top:1px solid var(--line);font-size:12px;color:var(--ink-3)}
[hidden]{display:none!important}
@media (max-width:860px){
  body{place-items:start center;padding:16px}
  .shell{grid-template-columns:minmax(0,1fr);border-radius:20px}
  .intro{padding:22px 22px 0;background:var(--surface);border:0;gap:0}
  .intro h2,.sample,.facts{display:none}
  .card{padding:18px 22px 24px}
  .tabs button{height:44px}
}
</style></head>
<body><div class="shell">
<aside class="intro" aria-label="关于 CraneTalk">
<div class="brand"><span class="mark" aria-hidden="true"><svg viewBox="0 0 24 24"><path class="b" d="M4 6.5A3.5 3.5 0 0 1 7.5 3h9A3.5 3.5 0 0 1 20 6.5v7a3.5 3.5 0 0 1-3.5 3.5H11l-4.5 3.8V17A3.5 3.5 0 0 1 4 13.5Z"/><path class="c" d="M8.2 10.2l2.6 2.6 5-5.2"/></svg></span>
<div><b>CraneTalk</b><span>多平台评论助手</span></div></div>
<h2>粉丝刚评论，<em>回复已经拟好</em>，等你点一下。</h2>
<div class="sample" aria-hidden="true">
<div class="fan"><span class="av">阿</span><div><small>阿美 · 评论了《三分钟看懂基金定投》</small><p>零基础能看懂吗？</p></div></div>
<div class="reply"><small>AI 拟好的回复</small><p>能的～第一节就从记账讲起，跟着做就行</p></div>
<div class="meta"><span class="chip"><i></i>理财小课堂</span><span class="chip">10 分钟后自动发，发出前能改</span></div>
</div>
<ul class="facts">
<li>你名下的几个视频号，评论在一个工作台里回</li>
<li>拿不准的、留了联系方式的，单独挑出来给你</li>
<li>每个号可以单独设人设和发送节奏</li>
</ul>
</aside>
<main class="card">
<h1 id="form-title">登录</h1>
<p class="lead" id="form-lead">登录后管理你绑定的视频号。第一次来请切到「注册」，用管理员给的邀请码。</p>
<div class="tabs" role="tablist" aria-label="登录或注册">
<button type="button" role="tab" id="tab-login" aria-controls="form-login" aria-selected="true">登录</button>
<button type="button" role="tab" id="tab-register" aria-controls="form-register" aria-selected="false" tabindex="-1">注册</button>
</div>
<div class="err" id="err" role="alert" hidden></div>
<form id="form-login" role="tabpanel" aria-labelledby="tab-login" novalidate>
<label for="login-name">用户名</label>
<input id="login-name" name="username" autocomplete="username" autocapitalize="off" spellcheck="false" required autofocus>
<label for="login-pw">密码</label>
<input id="login-pw" name="password" type="password" autocomplete="current-password" required>
<button class="go" type="submit">登录</button>
</form>
<form id="form-register" role="tabpanel" aria-labelledby="tab-register" novalidate hidden>
<label for="reg-invite">邀请码</label>
<input id="reg-invite" name="invite" autocomplete="off" autocapitalize="characters" spellcheck="false" required>
<label for="reg-name">用户名</label>
<input id="reg-name" name="username" autocomplete="username" autocapitalize="off" spellcheck="false" required
  placeholder="3–32 位字母、数字、下划线、点或横线">
<label for="reg-display">显示名称 <span class="opt">（可空）</span></label>
<input id="reg-display" name="display_name" autocomplete="nickname" maxlength="64">
<label for="reg-pw">密码</label>
<input id="reg-pw" name="password" type="password" autocomplete="new-password" required placeholder="至少 8 位">
<label for="reg-pw2">再输入一次密码</label>
<input id="reg-pw2" name="password2" type="password" autocomplete="new-password" required>
<button class="go" type="submit">注册并登录</button>
</form>
<p class="foot">没有邀请码请联系管理员。忘了密码也请联系管理员重设。</p>
</main>
</div>
<script src="/static/login.js"></script>
</body></html>"""

USER_LOGIN_JS = r"""(function () {
  'use strict';
  var err = document.getElementById('err');
  var tabs = {login: document.getElementById('tab-login'), register: document.getElementById('tab-register')};
  var forms = {login: document.getElementById('form-login'), register: document.getElementById('form-register')};

  // 和平台里选的浅色 / 深色一致（平台把选择记在 localStorage 的 sph-theme）
  try {
    var theme = localStorage.getItem('sph-theme');
    if (theme === 'dark' || theme === 'light') { document.documentElement.setAttribute('data-theme', theme); }
  } catch (e) { /* 读不到就跟系统 */ }

  // 出错时把是哪个输入框标出来（读屏软件会把上面的提示和这个框连起来读）
  function markField(text) {
    var all = document.querySelectorAll('input[aria-invalid]');
    for (var i = 0; i < all.length; i++) { all[i].removeAttribute('aria-invalid'); all[i].removeAttribute('aria-describedby'); }
    if (!text) { return; }
    var reg = !forms.register.hidden, id = null;
    if (reg) {
      if (/两次/.test(text)) { id = 'reg-pw2'; }
      else if (/邀请码/.test(text)) { id = 'reg-invite'; }
      else if (/显示名称/.test(text)) { id = 'reg-display'; }
      else if (/用户名/.test(text)) { id = 'reg-name'; }
      else if (/密码/.test(text) && !/次数/.test(text)) { id = 'reg-pw'; }
    } else if (/停用/.test(text)) { id = 'login-name'; }
    else if (/用户名或密码|密码错误/.test(text) && !/次数/.test(text)) { id = 'login-pw'; }
    var form = reg ? forms.register : forms.login;
    if (!id) {
      var inputs = form.querySelectorAll('input[required]');
      for (var k = 0; k < inputs.length; k++) { if (!inputs[k].value) { id = inputs[k].id; break; } }
    }
    var field = id && document.getElementById(id);
    if (field) {
      field.setAttribute('aria-invalid', 'true');
      field.setAttribute('aria-describedby', 'err');
      field.focus();
    }
  }

  function showError(text, notice) {
    err.textContent = text || '';
    err.hidden = !text;
    err.className = notice ? 'err note' : 'err';
    err.setAttribute('role', notice ? 'status' : 'alert');
    markField(notice ? '' : text);
  }

  var title = document.getElementById('form-title'), lead = document.getElementById('form-lead');
  var words = {
    login: ['登录', '登录后管理你绑定的视频号。第一次来请切到「注册」，用管理员给的邀请码。'],
    register: ['注册', '用管理员给的邀请码注册，注册好会直接登录。邀请码不分大小写。']
  };

  function pick(name, focus) {
    Object.keys(tabs).forEach(function (key) {
      var on = key === name;
      tabs[key].setAttribute('aria-selected', on ? 'true' : 'false');
      tabs[key].tabIndex = on ? 0 : -1;
      forms[key].hidden = !on;
    });
    if (title && lead) { title.textContent = words[name][0]; lead.textContent = words[name][1]; }
    showError('');
    if (focus) { forms[name].querySelector('input').focus(); }
  }

  Object.keys(tabs).forEach(function (key) {
    tabs[key].addEventListener('click', function () { pick(key, true); });
    tabs[key].addEventListener('keydown', function (e) {
      if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
        var next = key === 'login' ? 'register' : 'login';
        pick(next, false);
        tabs[next].focus();
        e.preventDefault();
      }
    });
  });

  function value(form, name) { return form.elements[name].value; }

  function submit(form, url, body) {
    var button = form.querySelector('button[type="submit"]');
    button.disabled = true;
    showError('');
    fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-Requested-With': 'sph-reply'},
      body: JSON.stringify(body)
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (res.ok && data.login === false) {
          // 注册成功了，但没能自动登录（例如这个地址暂时被锁）：请他自己登录
          button.disabled = false;
          forms.login.elements.username.value = body.username || '';
          pick('login', true);
          showError(data.message || '注册成功，请登录', true);
          return;
        }
        if (res.ok) { location.replace('/'); return; }
        showError(data.error || '出错了，请稍后再试');
        button.disabled = false;
      });
    }).catch(function () {
      showError('连不上平台，请检查网络后再试');
      button.disabled = false;
    });
  }

  forms.login.addEventListener('submit', function (e) {
    e.preventDefault();
    var f = forms.login;
    if (!value(f, 'username').trim() || !value(f, 'password')) { showError('请填写用户名和密码'); return; }
    submit(f, '/api/auth/login', {username: value(f, 'username').trim(), password: value(f, 'password')});
  });

  forms.register.addEventListener('submit', function (e) {
    e.preventDefault();
    var f = forms.register;
    if (!value(f, 'invite').trim() || !value(f, 'username').trim() || !value(f, 'password')) {
      showError('请填写邀请码、用户名和密码'); return;
    }
    if (value(f, 'password') !== value(f, 'password2')) { showError('两次输入的密码不一致，请在「再输入一次密码」里重新输入'); return; }
    submit(f, '/api/auth/register', {
      invite: value(f, 'invite').trim(), username: value(f, 'username').trim(),
      display_name: value(f, 'display_name').trim(), password: value(f, 'password')
    });
  });

  if (location.hash === '#register') { pick('register', true); }
})();
"""


def user_login_page() -> str:
    return USER_LOGIN_PAGE
