"""网页接口。两种用法：

- create_app(engine, allowed_hosts, gate=None)：旧的单账号（一个引擎），本机用；gate 不为空时用一个访问密码登录。
- create_app(manager, allowed_hosts, users=..., demo_user_id=None)：多账号平台。平台使用者凭邀请码注册、
  用自己的用户名密码登录；member 只看得到、只能操作自己负责（owner）或被设为运营人的号，admin 看全部，
  还能管理使用者、邀请码、账号负责人和运营人。

两种都一样的安全措施：只接受 Host 在白名单里的请求（防 DNS 重绑定）；写入请求要带自定义请求头
X-Requested-With，并且 Origin 如果有就必须是自己（防别的网页偷偷发请求）；请求体最多 1 MB（超过回 413）。

多账号模式另外：
- 除了 /health、登录页（含它的 /static/login.js）、/api/auth/login、/api/auth/register，都要先登录；
  没登录时页面导向 /login，/api/* 和静态文件回 401 {"error": "请先登录", "login": true}。
- 会话 cookie sph_session（HttpOnly、SameSite=Lax、Path=/，https 时再加 Secure），值是 UserService 的 token。
- 带 {aid} 的接口先查可见性（管理员、负责人、运营人）：看不到的号和不存在的号都回 404「找不到这个账号」，
  不说是哪一种。评论的批量操作里有一条看不到就整批 404、什么都不做；账号的批量操作（/api/accounts/batch）
  逐个号判断，看不到的号在结果里是失败项「找不到这个账号」，其余照做。member 调管理接口回 403。
- 运营人能看、审核发送、改这个号的设置和话术、重新扫码；解绑只有负责人和管理员（运营人 403），
  转移负责人、设运营人只有管理员。负责人在这个平台所有号共用的规则和话术会影响运营人看不到的号，运营人不能改（403）。
- 登录、注册、改密码把 request.client.host 当来源地址交给 UserService 计失败次数，不采信 X-Forwarded-For。
- 密码、验证码、token、cookie 不写日志、不出现在回应里（只有管理员重设密码的那一个回应带临时密码）。
- 成员看不到基础设施：AI 服务地址只给管理员；同步、拟稿、发送、登录的报错里带主机名、网址、IP 的，
  成员看到的换成一句笼统的话（hide_infra），管理员看原文。
- AI 试写、改写每人每小时最多 30 次（合计，回 429）；注册的次数限制在 UserService。
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import threading
import time
import unicodedata
import zlib
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlparse

from fastapi import Body, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders

from . import auth, blogger_web, comment_images, generator, notify, service
from . import config as _config
from .accounts import MAX_LOGINS_PER_OWNER, NO_LOGIN, TOO_MANY_LOGINS, UNKNOWN_PLATFORM, AccountManager
from .blogger_executor import AccountClients, ServerExecutor
from .blogger_service import BloggerService
from .blogger_store import BloggerStore
from .client import AuthExpired, ChannelsError
from .config import (ACCOUNT_EDITABLE, MODES, PLATFORMS, check_consistency, editable_view, merge_config, split_words,
                     validate_account_patch, validate_patch, validate_persona, validate_user_patch)
from .download_mirror import WechatMirror
from .engine import Engine
from .export import write_csv
from .limiter import Quota
from .service import ActionError
from .store import GROUP_BAD_CHARS, LEAD_STATUSES, USER_ROLES, USER_STATUSES, Store, StorageError, comment_dict
from .store import PLATFORMS as STORED_PLATFORMS
from .users import (DISABLED, LAST_ADMIN, LOCKED, NO_USER, SIGNUP_TOO_FAST, TOO_MANY, AuthError, UserService,
                    public)

log = logging.getLogger("sph_reply.web")
UI_DIR = Path(__file__).parent / "webui"
_JS = "text/javascript; charset=utf-8"
ASSET_TYPES = {"app.css": "text/css; charset=utf-8", "core.js": _JS, "emoji.js": _JS, "views.js": _JS, "pages.js": _JS,
               "app.js": _JS}
# 不许别的网站把这个页面嵌进框架里骗点击；脚本、样式只从本站加载；头像和封面图来自微信的图片服务器
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data: https: http:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"),
}
MAX_RULES = 200
MAX_QUICK = 100
MAX_BATCH = 500
MAX_VERIFY = 128                # 验证码最长这么多个字
LOGIN_TRACK_SECONDS = 2 * 3600  # 记住「这次扫码是谁发起的」这么久
LIMIT_KEYS = ("per_hour", "per_day", "min_delay_sec", "max_delay_sec")
NO_STORE = {"Cache-Control": "no-store"}
IMMUTABLE = {"Cache-Control": "private, max-age=31536000, immutable"}     # 要登录才能看，不让共用缓存存
REVALIDATE = {"Cache-Control": "no-cache"}
GZIP_MIN_SIZE = 500             # 小于这么多字节的回应不压缩
MAX_LIST = 300                  # /api/comments 一次最多回这么多条
# 多账号：/api/state、/api/accounts 的回应缓存这么久（带 fresh=1 跳过）。前端是「上次返回后再等 4 秒」才轮询下一次，
# 缓存要比 4 秒加一次请求的往返长，同一个标签页的下一次轮询才命中得了（3 秒时几乎从不命中）
STATE_CACHE_SECONDS = 5
STATE_CACHE_MAX = 1000          # 缓存最多这么多份（过期的随时清；满了整个清掉）
MAX_BODY = 1024 * 1024          # 请求体最多 1 MB
# 唯一的例外：小助手上传素材（截图加音频原始最多 8 MB，base64 后约 10.7 MB）。只放宽「路径正好是这一条、
# 而且带 Authorization: Bearer」的 POST；同一路径不带 Bearer、或别的路径，仍是 1 MB
MATERIAL_PATH = "/api/helper/material"
MATERIAL_MAX_BODY = 12 * 1024 * 1024
# 小助手上报看主页的结果：「全部」时一次最多 1000 条视频（文案最长 2000 字），1 MB 装不下。同样只放宽带 Bearer 的这一条
SCAN_PATH = "/api/helper/scan"
SCAN_MAX_BODY = 8 * 1024 * 1024
AI_PER_HOUR = 30                # 每人每小时最多让 AI 试写、改写这么多次（两个接口合计）
MAX_ACCOUNT_BATCH = 200         # 账号批量操作一次最多这么多个号（先去重再数）
MAX_REMARK = 20                 # 账号备注最多这么多个字
MAX_GROUPS = 100                # 每人最多建这么多个分组（分组全团队共用，任何登录的人都能建）
MAX_OPERATORS = 50              # 一次批量设运营人最多给这么多个人
ACCOUNT_BATCH_ACTIONS = ("pause", "resume", "group", "add_operators", "remove_operators", "transfer", "unbind")
ADMIN_BATCH_ACTIONS = ("add_operators", "remove_operators", "transfer")
# 账号状态（服务端算，前端徽章和筛选都用它），前面的优先：要重新扫码 > 别的程序管着 > 需要处理 > 已暂停 > 正常
ACCOUNT_STATES = ("login_required", "elsewhere", "attention", "paused", "ok")

SERVER_ERROR = "服务器出错了，请稍后再试；如果一直这样，请联系管理员"
BODY_TOO_LARGE = "请求内容太大（最多 1 MB）"
MATERIAL_BODY_TOO_LARGE = "素材太大（最多 12 MB）"
SCAN_BODY_TOO_LARGE = "看主页的结果太大（最多 8 MB）"
AI_TOO_FAST = "AI 试写太频繁，请稍后再试"
DISABLED_RECEIVER = "这个用户已停用，不能接收账号"
# 成员看到的错误里如果带着主机名、网址、IP（数据库、AI 服务、内网），换成这一句；细节只给管理员看
INFRA_HIDDEN = "服务器或网络连接出了问题，请稍后再试；如果一直这样，请联系管理员"

NOT_FOUND = "找不到这个账号"
NO_COMMENT = "这条评论不存在"
ADMIN_ONLY = "只有管理员可以操作"
LOGIN_FIRST = "请先登录"
NO_ENGINE = "这个账号没有在运行（已解绑），请重新扫码绑定"
NOTIFY_FAILED = "发送失败：对方地址不可用或拒绝了请求"
REGISTERED_LOGIN_LATER = "注册成功，请登录"
NO_PERMISSION = "没有权限"
UNBIND_OWNER_ONLY = "只有负责人和管理员可以解绑"
SHARED_OWNER_ONLY = "共用的规则和话术只有负责人和管理员可以修改"
GROUP_OWNER_ONLY = "只有管理员和建组的人可以修改这个分组"
NO_GROUP = "找不到这个分组"
NO_USER_FOUND = "找不到这个用户"
NO_OWNER_YET = "这个号还没有负责人，请联系管理员"
REMARK_BAD_CHARS = "备注不能含换行或看不见的控制字符"
# 多账号模式下不登录也能访问的地址
HELPER_PREFIX = "/api/helper/"          # 电脑小助手的接口：用 Bearer 令牌，不用 cookie
HELPER_PAIR_PATH = "/api/helper/pair"   # 其中唯一不鉴权的（凭配对码；按来源地址限次数）
HELPER_REPAIR = "小助手需要重新配对"
HELPER_PAIRS_PER_HOUR = 20
MULTI_OPEN_PATHS = frozenset({"/health", "/login", "/static/login.js", "/api/auth/login", "/api/auth/register"})
ADMIN_USER_FIELDS = ("id", "username", "display_name", "role", "status", "accounts", "last_login_at", "created_at")
# 能存人设的平台：界面认得、数据层也收这个作用域的（两边的平台清单不一致时，只给两边都有的）
PERSONA_PLATFORMS = tuple(code for code in PLATFORMS if code in STORED_PLATFORMS)
# qr_version：二维码内容每变一次加一（平台换码、登录器刷新），前端看到变了就重新取图；还没有二维码是 0
LOGIN_FIELDS = ("state", "nickname", "error", "has_qr", "account_id", "note", "verify_kind", "platform", "qr_version")
LOGIN_DONE = ("ok", "expired", "error")     # 扫码已经结束的状态（其余都还占着名额）
_UNSET: Any = object()          # 「调用方没给」的占位值（参数本身可以是 None 时用）


class TextBody(BaseModel):
    text: str = ""
    # 结果未确认、手动忽略但发过、已在别处回复这三种共用 confirm：使用者看过确认框，明确要发
    confirm: bool = False
    # 使用者确认的是哪一种（NeedsConfirm 回给页面的 confirm_kind）。web 先核对一次（_check_confirm_kind，不用等锁），
    # 再当成 confirm 的值交给 engine → service，在锁里现读这条再核对一次；对不上都回 409 让页面按新种类重新问
    confirm_kind: str = ""
    confirm_replied: bool = False   # 已经有回复、平台读不到是谁回的：使用者到平台里看过，确认号主没回过（另一种，不互相顶替）


def _confirm_arg(body: TextBody) -> bool | str:
    """交给 engine.send_manual 的 confirm：确认过就传确认过的种类（旧页面没带种类时仍是 True），没确认传 False。"""
    return (body.confirm_kind or True) if body.confirm else False


class RegenBody(BaseModel):
    instruction: str = ""


class RuleBody(BaseModel):
    keywords: Any = None
    answers: Any = None
    mode: str | None = None
    enabled: bool | None = None
    shared: bool = False        # 多账号：存成「这个擁有者在这个平台的所有号」共用


class QuickBody(BaseModel):
    text: str = ""
    shared: bool = False


class TryBody(BaseModel):
    comment: str = ""
    title: str = ""


class PauseBody(BaseModel):
    paused: bool


class LeadBody(BaseModel):
    status: str | None = None
    note: str | None = None


class BatchBody(BaseModel):
    ids: list[str] = []
    action: str = ""


class NotFound(Exception):
    """看不到或不存在：一律 404，不说是哪一种。"""


class Forbidden(Exception):
    """登录了，但没有这个权限（403）。"""


class TooMany(Exception):
    """做得太频繁（429）。"""


def clean_rule(body: RuleBody, partial: bool) -> dict[str, Any]:
    """校验关键词规则。partial=True 时只校验传了的字段。"""
    out: dict[str, Any] = {}
    if body.keywords is not None or not partial:
        try:
            keywords = split_words(body.keywords if body.keywords is not None else "")
        except ValueError:
            raise ActionError("关键词格式不对") from None
        if not keywords:
            raise ActionError("至少填一个关键词")
        if len(keywords) > 20 or any(len(k) > 30 for k in keywords):
            raise ActionError("关键词最多 20 个，每个最多 30 个字")
        out["keywords"] = keywords
    if body.answers is not None or not partial:
        answers = body.answers if body.answers is not None else []
        if isinstance(answers, str):
            answers = answers.split("\n")
        if not isinstance(answers, list) or not all(isinstance(a, str) for a in answers):
            raise ActionError("答案格式不对")
        answers = [a.strip() for a in answers if a.strip()]
        if not answers:
            raise ActionError("至少填一个答案")
        if len(answers) > 10 or any(len(a) > 500 for a in answers):
            raise ActionError("答案最多 10 个，每个最多 500 个字")
        out["answers"] = answers
    if body.mode is not None or not partial:
        mode = body.mode or "ai"
        if mode not in ("ai", "exact"):
            raise ActionError("回复方式不对")
        out["mode"] = mode
    if body.enabled is not None:
        out["enabled"] = body.enabled
    return out


OPEN_PATHS = {"/health", "/login"}      # 单账号模式：不登录也能访问的地址


def client_ip(request: Request) -> str:
    """单账号模式（访问密码）的访问者地址。只有从本机反向代理过来的请求才看 X-Forwarded-For。"""
    host = request.client.host if request.client else ""
    forwarded = request.headers.get("x-forwarded-for", "")
    if host in ("127.0.0.1", "::1") and forwarded:
        return forwarded.split(",")[-1].strip()
    return host


# ---- 两种模式共用 ----

def _secure(response: Any) -> Any:
    for name, value in SECURITY_HEADERS.items():
        response.headers[name] = value
    return response


def _refuse(message: str) -> JSONResponse:
    return _secure(JSONResponse({"error": message}, status_code=403))


def _origin_problem(request: Request, allowed_hosts: set[str], allow_form: bool = False) -> JSONResponse | None:
    """Host 不在白名单、写入请求来自别的网站或没带自定义请求头时，返回拒绝的回应。"""
    if request.headers.get("host", "") not in allowed_hosts:
        return _refuse("不允许的访问地址")
    if request.method not in ("GET", "HEAD"):
        origin = request.headers.get("origin")
        if origin and urlparse(origin).netloc not in allowed_hosts:
            return _refuse("不允许的来源")
        if request.headers.get("x-requested-with") != "sph-reply" and not allow_form:
            return _refuse("缺少请求头")
    return None


# 认得出来的主机名、网址、IP 写法（宁可多认：认错了只是成员看到一句笼统的话）。文件名（config.toml 之类）不算主机名
_INFRA_RE = re.compile(
    r"[a-z][a-z0-9+.-]*://"                                                         # 网址
    r"|(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w.])"                                  # IPv4
    r"|(?<![\w:])(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}(?![\w:])"                     # IPv6
    r"|(?<![\w.-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"                      # 主机名
    r"(?!(?:toml|json|dpapi|key|py|log|txt|csv|png|js|css|html)(?![\w.-]))[a-z]{2,24}(?![\w.-])",
    re.IGNORECASE)


def hide_infra(text: Any) -> Any:
    """给成员看的错误：带着主机名、网址或 IP（数据库、AI 服务、内网的地址）就不原样给。
    开头有简短说明（「同步出错：…」）的留下说明，后面换成 INFRA_HIDDEN；否则整句换掉。细节管理员照样看得到。"""
    if not isinstance(text, str) or not _INFRA_RE.search(text):
        return text
    head, sep, _ = text.partition("：")
    if sep and 0 < len(head) <= 30 and not _INFRA_RE.search(head):
        return f"{head}：{INFRA_HIDDEN}"
    return INFRA_HIDDEN


def _viewer_is_member(request: Request) -> bool:
    """多账号模式下登录的是成员（单账号模式没有使用者，是本机的运营者自己：照原样给）。"""
    user = getattr(request.state, "user", None)
    return isinstance(user, dict) and user.get("role") != "admin"


def _server_error(request: Request) -> JSONResponse:
    # 没料到的错误也要带上安全响应头，并且不把内部细节吐给页面（细节在服务器的日志里）
    log.exception("处理 %s %s 时出错", request.method, request.url.path)
    return JSONResponse({"error": SERVER_ERROR}, status_code=500)


class BodyLimit:
    """请求体超过 MAX_BODY 字节就回 413（纯 ASGI 中间件，放在最外层：没登录的请求也先挡）。

    先看 Content-Length；没带（分块传送）或谎报的，边收边数，超过就不再交给后面、改回 413。
    只有「POST、路径正好是 MATERIAL_PATH、带 Authorization: Bearer <令牌>」的请求上限放宽到 MATERIAL_MAX_BODY，
    同样条件下 SCAN_PATH 放宽到 SCAN_MAX_BODY
    （令牌对不对由后面的 guard 在读请求体之前核对，令牌不对的不会读进这么大的请求体）。"""

    def __init__(self, app: Any, limit: int = 0) -> None:
        self.app = app
        self.limit = limit or MAX_BODY

    @staticmethod
    def _bearer_upload(scope: Any) -> str:
        """带 Bearer 的 POST 发到 MATERIAL_PATH 或 SCAN_PATH 时返回那条路径，其余返回空串。"""
        path = scope.get("path")
        if scope.get("method") != "POST" or path not in (MATERIAL_PATH, SCAN_PATH):
            return ""
        for name, value in scope.get("headers") or []:
            if name == b"authorization":
                return path if value[:7].lower() == b"bearer " and bool(value[7:].strip()) else ""
        return ""

    async def _too_large(self, send: Any, message: str = BODY_TOO_LARGE) -> None:
        response = _secure(JSONResponse({"error": message}, status_code=413))
        await send({"type": "http.response.start", "status": 413, "headers": response.raw_headers})
        await send({"type": "http.response.body", "body": response.body})

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        upload = self._bearer_upload(scope)
        limit, too_large = {MATERIAL_PATH: (MATERIAL_MAX_BODY, MATERIAL_BODY_TOO_LARGE),
                            SCAN_PATH: (SCAN_MAX_BODY, SCAN_BODY_TOO_LARGE)}.get(upload, (self.limit, BODY_TOO_LARGE))
        for name, value in scope.get("headers") or []:
            if name == b"content-length" and value.strip().isdigit() and int(value) > limit:
                await self._too_large(send, too_large)
                return
        seen = 0
        over = False
        started = False

        async def counted() -> Any:
            nonlocal seen, over
            if over:
                return {"type": "http.disconnect"}
            message = await receive()
            if message.get("type") == "http.request":
                seen += len(message.get("body") or b"")
                if seen > limit:
                    over = True             # 后面的程序读到的是「连线断了」，它的回应不会送出去
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Any) -> None:
            nonlocal started
            if over:
                return                      # 超过上限之后，后面的程序回什么都不送
            if message.get("type") == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counted, guarded_send)
        except Exception:
            if not over:
                raise
        if over and not started:
            await self._too_large(send, too_large)


def _check_confirm_kind(store: Any, comment_id: str, body: "TextBody") -> None:
    """带 confirm 发送时，核对使用者确认的种类跟这条现在要确认的种类一致；不一致就再问一次，不调 engine。
    找不到这条、或这条不用确认，交给 engine 原来的处理。
    这只是不用等锁的快速路径：等 engine 锁的时候种类还可能变，service.send_manual 在锁里拿 _confirm_arg 再核对一次。"""
    if not body.confirm:
        return
    row = store.get(comment_id)
    kind = service.confirm_kind(row) if row is not None else ""
    if kind and kind != body.confirm_kind:
        raise service.NeedsConfirm(service.CONFIRM_TEXT[kind], kind=kind)


def _can_check(platform: str) -> bool:
    """这个平台同步时读得到楼中楼：「同步核对」才有意义。读不到的平台（快手、抖音等）只能让人到平台里看；不认识的平台按能读算。"""
    from .platforms.caps import PLATFORM_CAPS
    return bool(PLATFORM_CAPS.get(platform, {}).get("thread_readback", True))


def _install_handlers(app: FastAPI) -> None:
    @app.exception_handler(service.NeedsConfirm)
    async def on_needs_confirm(request: Request, exc: service.NeedsConfirm) -> JSONResponse:
        return JSONResponse({"error": str(exc), "needs_confirm": True, "confirm_kind": exc.kind}, status_code=409)

    @app.exception_handler(ActionError)
    async def on_action_error(request: Request, exc: ActionError) -> JSONResponse:
        message = str(exc)      # 例如同步失败时的 last_error、「AI 调用失败：…」：成员看不到里面的地址
        return JSONResponse({"error": hide_infra(message) if _viewer_is_member(request) else message},
                            status_code=400)

    @app.exception_handler(TooMany)
    async def on_too_many(request: Request, exc: TooMany) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=429)

    @app.exception_handler(AuthError)
    async def on_auth_error(request: Request, exc: AuthError) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=400)

    @app.exception_handler(NotFound)
    async def on_not_found(request: Request, exc: NotFound) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=404)

    @app.exception_handler(Forbidden)
    async def on_forbidden(request: Request, exc: Forbidden) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=403)

    @app.exception_handler(AuthExpired)
    async def on_auth_expired(request: Request, exc: AuthExpired) -> JSONResponse:
        return JSONResponse({"error": str(exc), "login_required": True}, status_code=401)

    @app.exception_handler(ChannelsError)
    async def on_channels_error(request: Request, exc: ChannelsError) -> JSONResponse:
        message = f"视频号后台出错：{exc}"
        return JSONResponse({"error": hide_infra(message) if _viewer_is_member(request) else message},
                            status_code=502)

    @app.exception_handler(RequestValidationError)
    async def on_bad_body(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({"error": "请求内容格式不对"}, status_code=400)


def _comment_detail(store: Store, row: Any, completer: Any, cfg: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """一条评论的全部信息：除了评论本身，还有这位粉丝的历史、这条回复是怎么来的。"""
    data = store.comment_dict(row)
    rule = next((r for r in store.rules() if r["id"] == row["rule_id"]), None) if row["rule_id"] else None
    has_draft = bool(row["ai_draft"])
    data["fan"] = store.fan_history(row["nickname"], exclude=row["comment_id"])
    data["via"] = {
        "rule": {"id": rule["id"], "keywords": rule["keywords"], "mode": rule["mode"]} if rule else None,
        "ai": has_draft and completer is not None and not (rule and rule["mode"] == "exact"),
        "template": has_draft and completer is None and rule is None,
        "edited": bool(row["edited"]),
        "examples": min(len(store.examples(8)), 8),
        "model": cfg()["ai"]["model"] if completer is not None else "",
    }
    data["needs_confirm"] = service.needs_confirm(row)
    data["can_mark_sent"] = service.can_mark_sent(row)
    data["confirm_kind"] = service.confirm_kind(row)
    data["maybe_sent"] = service.maybe_sent(row)
    data["replied_elsewhere"] = service.replied_elsewhere(row)
    data["rewriting"] = service.is_rewriting(store, row["comment_id"])
    return data


class Compress:
    """文字类回应（HTML、JSON、JS、CSS、CSV）超过 GZIP_MIN_SIZE 字节、浏览器也接受 gzip 时压缩；图片等本来就压缩过的不压。

    不用 Starlette 自带的 GZipMiddleware：它下面隔着 @app.middleware("http") 时，回应是分块流出来的，
    「小于最小字节数不压」的判断会失效。这里把整个回应收齐再决定（这些回应都不大，本来就在内存里）。"""

    def __init__(self, app: Any, minimum_size: int = GZIP_MIN_SIZE, compresslevel: int = 6) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.level = compresslevel

    @staticmethod
    def _compressible(media_type: str) -> bool:
        kind = media_type.partition(";")[0].strip().lower()
        return kind.startswith("text/") and kind != "text/event-stream" or kind in (
            "application/json", "application/javascript", "image/svg+xml")

    def _gzip(self, data: bytes) -> bytes:
        packer = zlib.compressobj(self.level, zlib.DEFLATED, 31)
        return packer.compress(data) + packer.flush()

    @staticmethod
    def accepts_gzip(header: str) -> bool:
        """按 Accept-Encoding 的 q 值判断：有 gzip 就看它的 q，没有就看 *；q=0 表示明确不要。"""
        weights: dict[str, float] = {}
        for item in header.split(","):
            name, _, params = item.partition(";")
            name, q = name.strip().lower(), 1.0
            for param in params.split(";"):
                key, _, value = param.partition("=")
                if key.strip().lower() == "q":
                    try:
                        q = float(value.strip())
                    except ValueError:
                        q = 0.0
            if name:
                weights[name] = q
        return weights.get("gzip", weights.get("*", 0.0)) > 0

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not self.accepts_gzip(Headers(scope=scope).get("accept-encoding", "")):
            await self.app(scope, receive, send)
            return
        start: dict[str, Any] = {}
        chunks: list[bytes] = []
        mode = ""                       # "pass"：原样透传；"buffer"：收齐再压

        async def gather(message: Any) -> None:
            nonlocal mode
            if message["type"] == "http.response.start":
                headers = MutableHeaders(raw=list(message.get("headers") or []))
                text = (message["status"] == 200 and "content-encoding" not in headers
                        and self._compressible(headers.get("content-type", "")))
                if not text:
                    mode = "pass"       # 错误、304、图片等：不缓冲、不动
                    await send(message)
                    return
                headers.add_vary_header("Accept-Encoding")
                start.update({**message, "headers": headers.raw})
                length = headers.get("content-length", "")
                if length.isdigit() and int(length) < self.minimum_size:
                    mode = "pass"       # 已知很小：只补 Vary，不缓冲
                    await send(start)
                else:
                    mode = "buffer"
                return
            if mode == "pass" or message["type"] != "http.response.body":
                await send(message)
                return
            chunks.append(message.get("body", b""))
            if message.get("more_body", False):
                return
            body = b"".join(chunks)
            headers = MutableHeaders(raw=start["headers"])
            if len(body) >= self.minimum_size:
                body = await run_in_threadpool(self._gzip, body) if len(body) > 65536 else self._gzip(body)
                headers["Content-Encoding"] = "gzip"
                headers["Content-Length"] = str(len(body))
            await send(start)
            await send({"type": "http.response.body", "body": body})

        await self.app(scope, receive, gather)


def _raw_of(row: Any) -> dict[str, Any]:
    """评论行存的 raw_json（同步时客户端给的那条评论）；读不出来就当空的。"""
    try:
        raw = json.loads(row["raw_json"] or "{}")
    except (KeyError, IndexError, TypeError, ValueError):
        raw = {}
    return raw if isinstance(raw, dict) else {}


IP_LOCATION_MAX = 12


def _ip_location(item: Any) -> str:
    """评论人的 IP 属地（目前只有小红书给，到省份）。不是短字符串的一律当没有。"""
    value = item.get("ipLocation") if isinstance(item, dict) else None
    value = value.strip() if isinstance(value, str) else ""
    return value if len(value) <= IP_LOCATION_MAX else ""


def _with_ip(data: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    """评论和它的楼中楼带上评论人的 IP 属地（ip_location）；平台没给的是空字符串。"""
    data["ip_location"] = _ip_location(raw)
    subs = {str(s.get("commentId") or ""): _ip_location(s) for s in raw.get("levelTwoComment") or [] if isinstance(s, dict)}
    for reply in data.get("replies") or []:
        reply["ip_location"] = subs.get(str(reply.get("id") or ""), "")
    return data


EMOTES_MAX = 50
EMOTE_URL = re.compile(r"^https://i[0-2]\.hdslb\.com/")


def _emotes_of(item: Any) -> dict[str, str]:
    """评论里的表情表（B站：[doge] -> 图片地址）。只收 dict；键形如 [..]；值是 i0-i2.hdslb.com 的 https 地址；最多 50 个。"""
    table = item.get("emotes") if isinstance(item, dict) else None
    if not isinstance(table, dict):
        return {}
    out: dict[str, str] = {}
    for key, url in table.items():
        if len(out) >= EMOTES_MAX:
            break
        if isinstance(key, str) and len(key) >= 3 and key[0] == "[" and key[-1] == "]" and isinstance(url, str) and EMOTE_URL.match(url):
            out[key] = url
    return out


def _with_emotes(data: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    """评论和它的楼中楼带上表情表（emotes）；平台没给的是空对象。"""
    data["emotes"] = _emotes_of(raw)
    subs = {str(s.get("commentId") or ""): _emotes_of(s) for s in raw.get("levelTwoComment") or [] if isinstance(s, dict)}
    for reply in data.get("replies") or []:
        reply["emotes"] = subs.get(str(reply.get("id") or ""), {})
    return data


def _with_images(data: dict[str, Any], raw: dict[str, Any], root: Path | None, aid: int) -> dict[str, Any]:
    """评论和它的楼中楼带上存好的图片（我们自己的地址）和还没存到的张数（平台给过图、还没下载下来，或存不了）。
    平台的图片地址几个小时就过期，网页只读我们存的那份（comment_images）。楼中楼没带图的不加这两项。"""

    def wanted(item: Any) -> int:
        urls = item.get("images") if isinstance(item, dict) else None
        if not isinstance(urls, list):
            return 0
        return min(len([u for u in urls if isinstance(u, str) and u]), comment_images.MAX_PER_COMMENT)

    def links(cid: str, want: int) -> list[str]:
        if root is None or not want:
            return []
        return [f"/api/accounts/{aid}/comment-image?id={quote(cid, safe='')}&n={n}"
                for n in comment_images.indexes(root, aid, cid)]

    want = wanted(raw)
    data["images"] = links(str(data["id"]), want)
    data["images_missing"] = max(0, want - len(data["images"]))
    subs = {str(s.get("commentId") or ""): wanted(s) for s in raw.get("levelTwoComment") or [] if isinstance(s, dict)}
    for reply in data.get("replies") or []:
        n = subs.get(str(reply.get("id") or ""), 0)
        if n:
            reply["images"] = links(str(reply["id"]), n)
            reply["images_missing"] = max(0, n - len(reply["images"]))
    return data


def _list_limit(limit: int) -> int:
    """limit 超出 1–300 就夹到边界。"""
    return max(1, min(int(limit), MAX_LIST))


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:10]


def _versioned(page: bytes | str, hashes: dict[str, str]) -> bytes | str:
    """把页面里 /static/<名> 的引用加上 ?v=<内容哈希>：文件一变，网址就变，浏览器才敢缓存一年。"""
    def add(m: re.Match[Any]) -> Any:
        name = m.group(1)
        text = name.decode() if isinstance(name, bytes) else name
        if text not in hashes:
            return m.group(0)
        tail = f"/static/{text}?v={hashes[text]}"
        return tail.encode() if isinstance(name, bytes) else tail
    pattern = rb"/static/([\w.-]+)(?=\")" if isinstance(page, bytes) else r"/static/([\w.-]+)(?=\")"
    return re.sub(pattern, add, page)


def _static_response(request: Request, data: bytes, media_type: str, digest: str) -> Response:
    """带版本号（?v= 等于当前哈希）的请求：缓存一年。其余：每次问一下，没变就回 304。"""
    etag = f'W/"{digest}"'                  # 弱 ETag：gzip 前后内容的字节不同，但是同一份文件
    if request.query_params.get("v") == digest:
        return Response(data, media_type=media_type, headers={**IMMUTABLE, "ETag": etag})
    sent = {t.strip().removeprefix("W/") for t in request.headers.get("if-none-match", "").split(",")}
    headers = {**REVALIDATE, "ETag": etag}
    if etag.removeprefix("W/") in sent or "*" in sent:
        return Response(status_code=304, headers=headers)
    return Response(data, media_type=media_type, headers=headers)


def _ui_routes(app: FastAPI) -> None:
    """平台页面与它的脚本、样式。界面文件在启动时读进内存：运行期间改动磁盘上的文件，不影响正在用的页面。"""
    def read(name: str) -> bytes | None:
        path = UI_DIR / name
        return path.read_bytes() if path.exists() else None

    assets = {name: read(name) for name in ASSET_TYPES}
    hashes = {name: _digest(data) for name, data in assets.items() if data is not None}
    page = read("index.html")
    if page is not None:
        page = _versioned(page, hashes)

    @app.get("/")
    def index() -> Response:
        if page is None:
            return JSONResponse({"error": "界面文件缺失"}, status_code=404)
        return Response(page, media_type="text/html; charset=utf-8", headers=NO_STORE)

    @app.get("/static/{name}")
    def asset(name: str, request: Request) -> Response:
        data = assets.get(name)
        if data is None:
            return JSONResponse({"error": "没有这个文件"}, status_code=404)
        return _static_response(request, data, ASSET_TYPES[name], hashes[name])


def _csv(rows: list[Any], leads: bool, accounts: dict[int, str] | None = None) -> Response:
    buf = io.StringIO()
    write_csv(buf, rows, accounts=accounts)
    name = time.strftime("leads_%Y%m%d_%H%M.csv" if leads else "comments_%Y%m%d_%H%M.csv")
    return Response(("﻿" + buf.getvalue()).encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


def create_app(engine_or_manager: Engine | AccountManager, allowed_hosts: set[str], gate: auth.Gate | None = None,
               users: UserService | None = None, demo_user_id: int | None = None) -> FastAPI:
    """传一个 Engine：旧的单账号接口（gate 不为空时要先用访问密码登录）。
    传 AccountManager：多账号平台，必须给 users；demo_user_id 有值时（只在 --demo）没登录的请求都当成这个使用者。"""
    if isinstance(engine_or_manager, AccountManager):
        if users is None:
            raise ValueError("多账号模式要传 users（平台使用者）")
        return _multi_app(engine_or_manager, allowed_hosts, users, demo_user_id)
    return _single_app(engine_or_manager, allowed_hosts, gate)


# ---- 单账号（一个引擎）----

def _single_app(engine: Engine, allowed_hosts: set[str], gate: auth.Gate | None = None) -> FastAPI:
    """gate 不为空时（放到公网），除了登录页和健康检查，所有地址都要先登录。"""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    store = engine.store

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Any:
        path = request.url.path
        # 登录表单是浏览器直接提交的，带不了自定义请求头；靠来源检查防跨站
        problem = _origin_problem(request, allowed_hosts, allow_form=bool(gate and path == "/login"))
        if problem is not None:
            return problem
        if gate is not None and path not in OPEN_PATHS and not gate.valid(request.cookies.get(auth.COOKIE)):
            if path == "/" and request.method in ("GET", "HEAD"):
                return _secure(HTMLResponse(auth.login_page(), headers=NO_STORE))
            return _secure(JSONResponse({"error": LOGIN_FIRST, "login": True}, status_code=401))
        try:
            response = await call_next(request)
        except Exception:
            response = _server_error(request)
        return _secure(response)

    app.add_middleware(BodyLimit)       # 太大的请求体最先挡掉（没登录的也一样）
    app.add_middleware(Compress, minimum_size=GZIP_MIN_SIZE)    # 最后加的在最外层：回应出去前压缩
    _install_handlers(app)

    def detail(row: Any) -> dict[str, Any]:
        return _comment_detail(store, row, engine.completer, engine.cfg)

    def comment(comment_id: str) -> dict[str, Any]:
        row = store.get_full(comment_id)
        if row is None:
            raise ActionError(NO_COMMENT)
        return detail(row)

    # ---- 状态 ----

    @app.get("/health")
    def health() -> dict[str, Any]:
        """给部署脚本和监控用。不含账号和评论信息。"""
        return {"ok": True, "version": os.environ.get("SPH_RELEASE", "dev")}

    @app.get("/login")
    def login_form() -> Response:
        return HTMLResponse(auth.login_page(), headers=NO_STORE)

    @app.post("/login")
    async def login(request: Request) -> Response:
        if gate is None:
            return RedirectResponse("/", status_code=303)
        who = client_ip(request)
        wait = gate.locked(who)
        if wait:
            return HTMLResponse(auth.login_page(f"输错次数太多，请 {wait // 60 + 1} 分钟后再试。"), status_code=429)
        body = (await request.body())[:4096].decode("utf-8", "replace")
        password = (parse_qs(body).get("password") or [""])[0]
        token = gate.login(who, password)
        if token is None:
            log.warning("登录失败：%s", who)
            return HTMLResponse(auth.login_page("密码不对，请再试一次。"), status_code=401)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(auth.COOKIE, token, max_age=gate.max_age, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https", path="/")
        return response

    @app.post("/api/logout")
    def logout(request: Request) -> Response:
        if gate is not None:
            gate.logout(request.cookies.get(auth.COOKIE))
        response = JSONResponse({"ok": True})
        response.delete_cookie(auth.COOKIE, path="/")
        return response

    @app.get("/api/state")
    def state() -> dict[str, Any]:
        return {**engine.snapshot(), "auth": gate is not None}

    @app.post("/api/pause")
    def pause(body: PauseBody) -> dict[str, Any]:
        engine.set_paused(body.paused)
        return engine.snapshot()

    @app.post("/api/sync")
    def sync() -> dict[str, Any]:
        engine.sync_now()
        return engine.snapshot()

    @app.get("/api/events")
    def events(limit: int = 100) -> dict[str, Any]:
        return {"items": store.events(max(1, min(limit, 500)))}

    @app.get("/api/posts")
    def posts() -> dict[str, Any]:
        return {"items": store.posts()}

    @app.get("/api/stats")
    def stats(days: int = 14) -> dict[str, Any]:
        return store.stats(int(engine.clock()), days)

    # ---- 评论 ----

    @app.get("/api/comments")
    def comments(tab: str = "todo", q: str = "", post: str = "", limit: int = MAX_LIST,
                 offset: int = 0) -> dict[str, Any]:
        """offset>0（后面的页）不再数总数，total 是 null：前端沿用第一页的总数。"""
        offset = max(0, offset)
        try:
            rows = store.list_comments(tab, q, limit=_list_limit(limit), post=post, offset=offset)
            total = store.count_comments(tab, q, post=post) if offset == 0 else None
        except ValueError as e:
            raise ActionError(str(e)) from None
        return {"items": [store.comment_dict(r) for r in rows], "total": total}

    @app.post("/api/comments/batch")
    def batch(body: BatchBody) -> dict[str, int]:
        """对选中的多条评论做同一件事：approve 排进发送队列，skip 忽略，hold 撤回等确认。"""
        if body.action not in ("approve", "skip", "hold"):
            raise ActionError("不支持这个批量操作")
        if len(body.ids) > MAX_BATCH:
            raise ActionError(f"一次最多选 {MAX_BATCH} 条")
        now = int(engine.clock())
        done = sum(1 for cid in dict.fromkeys(body.ids) if _batch_one(store, cid, body.action, now))
        if body.action == "approve" and done:
            engine.wake()           # 刚批准的回复：下一次 tick 就查发送队列
        return {"done": done, "failed": len(body.ids) - done}

    @app.post("/api/comments/approve-all")
    def approve_all() -> dict[str, Any]:
        count = service.approve_all(store, int(engine.clock()))
        if count:
            engine.wake()
        return {"count": count}

    @app.get("/api/comments/{comment_id:path}")
    def comment_detail(comment_id: str) -> Any:
        row = store.get_full(comment_id)
        if row is None:
            return JSONResponse({"error": NO_COMMENT}, status_code=404)
        return detail(row)

    @app.post("/api/comments/{comment_id:path}/lead")
    def lead(comment_id: str, body: LeadBody) -> dict[str, Any]:
        """记下线索跟进到哪一步了，以及备注。"""
        _set_lead(store, comment_id, body)
        return comment(comment_id)

    @app.post("/api/comments/{comment_id:path}/ack")
    def ack(comment_id: str) -> dict[str, Any]:
        """追问已经在微信里回过了：不再提醒，除非粉丝又说了新的。"""
        if not store.ack_followup(comment_id):
            raise ActionError(NO_COMMENT)
        return comment(comment_id)

    @app.post("/api/comments/{comment_id:path}/draft")
    def save_draft(comment_id: str, body: TextBody) -> dict[str, Any]:
        service.save_draft(store, comment_id, body.text)
        return comment(comment_id)

    @app.post("/api/comments/{comment_id:path}/hold")
    def hold(comment_id: str) -> dict[str, Any]:
        service.hold(store, comment_id)
        return comment(comment_id)

    @app.post("/api/comments/{comment_id:path}/skip")
    def skip(comment_id: str) -> dict[str, Any]:
        service.skip(store, comment_id)
        return comment(comment_id)

    @app.post("/api/comments/{comment_id:path}/send")
    def send(comment_id: str, body: TextBody) -> dict[str, Any]:
        _check_confirm_kind(engine.store, comment_id, body)
        engine.send_manual(comment_id, body.text, confirm=_confirm_arg(body), confirm_replied=body.confirm_replied)
        return comment(comment_id)

    @app.post("/api/comments/{comment_id:path}/regenerate")
    def regenerate(comment_id: str, body: RegenBody) -> dict[str, Any]:
        engine.regenerate(comment_id, body.instruction)
        return comment(comment_id)

    # ---- 设置 ----

    def settings_view() -> dict[str, Any]:
        cfg = engine.cfg()
        ai = cfg["ai"]
        return {
            "settings": editable_view(cfg),
            "ai": {"provider": ai["provider"], "model": ai["model"], "base_url": ai.get("base_url", ""),
                   "configured": engine.completer is not None},
        }

    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        return settings_view()

    @app.put("/api/settings")
    def put_settings(patch: Any = Body(...)) -> dict[str, Any]:
        try:
            overrides = merge_config(store.get_setting("overrides", {}), validate_patch(patch))
            check_consistency(merge_config(engine.file_cfg, overrides))
        except ValueError as e:
            raise ActionError(str(e)) from None
        before = engine.cfg()["reply"]["mode"]
        store.set_setting("overrides", overrides)
        # 切到「我确认后发」：已经排好时间的回复也要停下来等确认，否则它们还会自己发出去
        held = service.hold_all(store) if before != "review" and engine.cfg()["reply"]["mode"] == "review" else 0
        return {**settings_view(), "held": held}

    @app.post("/api/notify/test")
    def notify_test() -> dict[str, Any]:
        engine.test_notify()
        return {"ok": True}

    # ---- 关键词规则、快捷回复、范例、试一试 ----

    def rule(rule_id: int) -> Any:
        found = [r for r in store.rules() if r["id"] == rule_id]
        return found[0] if found else JSONResponse({"error": "这条规则不存在"}, status_code=404)

    @app.get("/api/rules")
    def rules() -> dict[str, Any]:
        return {"items": store.rules()}

    @app.post("/api/rules")
    def add_rule(body: RuleBody) -> Any:
        fields = clean_rule(body, partial=False)
        if len(store.rules()) >= MAX_RULES:
            raise ActionError(f"规则最多 {MAX_RULES} 条")
        return rule(store.rule_add(fields["keywords"], fields["answers"], fields["mode"]))

    @app.put("/api/rules/{rule_id}")
    def update_rule(rule_id: int, body: RuleBody) -> Any:
        store.rule_update(rule_id, **clean_rule(body, partial=True))
        return rule(rule_id)

    @app.delete("/api/rules/{rule_id}")
    def delete_rule(rule_id: int) -> Any:
        if not store.rule_delete(rule_id):
            return JSONResponse({"error": "这条规则不存在"}, status_code=404)
        return {"ok": True}

    @app.get("/api/quick-replies")
    def quick_replies() -> dict[str, Any]:
        return {"items": store.quick_replies()}

    @app.post("/api/quick-replies")
    def add_quick(body: QuickBody) -> dict[str, Any]:
        text = _quick_text(store, body)
        return {"id": store.quick_add(text), "text": text, "uses": 0}

    @app.delete("/api/quick-replies/{quick_id}")
    def delete_quick(quick_id: int) -> Any:
        if not store.quick_delete(quick_id):
            return JSONResponse({"error": "这条话术不存在"}, status_code=404)
        return {"ok": True}

    @app.get("/api/examples")
    def examples() -> dict[str, Any]:
        return {"items": store.examples(100)}

    @app.delete("/api/examples/{example_id}")
    def delete_example(example_id: int) -> Any:
        if not store.example_delete(example_id):
            return JSONResponse({"error": "这条范例不存在"}, status_code=404)
        return {"ok": True}

    @app.post("/api/try")
    def try_reply(body: TryBody) -> dict[str, str]:
        text, title = _try_input(body)
        return engine.try_reply(text, title)

    # ---- 登录 ----

    @app.post("/api/login/start")
    def login_start() -> dict[str, Any]:
        engine.start_login()
        return engine.login_status()

    @app.get("/api/login/status")
    def login_status() -> dict[str, Any]:
        return engine.login_status()

    @app.get("/api/login/qr.png")
    def login_qr() -> Response:
        png = engine.login_qr()
        if not png:
            return JSONResponse({"error": "二维码还没准备好"}, status_code=404)
        return Response(png, media_type="image/png", headers=NO_STORE)

    # ---- 导出与页面 ----

    @app.get("/api/export.csv")
    def export(scope: str = "all") -> Response:
        leads = scope == "leads"
        return _csv(store.list_comments("leads" if leads else "all", limit=100_000), leads)

    _ui_routes(app)
    return app


def _batch_one(store: Store, cid: str, action: str, now: int) -> bool:
    """批量操作里的一条。做成了返回 True。"""
    try:
        if action == "approve":
            row = store.get(cid)
            return bool(row is not None and row["draft"].strip() and not service.is_rewriting(store, cid)
                        and store.transition(cid, ("drafted",), "approved", send_after=now))
        if action == "skip":
            service.skip(store, cid)
            return True
        row = store.get(cid)
        if row is not None and row["status"] in ("approved", "pending"):
            service.hold(store, cid)
            return True
    except ActionError:
        pass
    return False


def _set_lead(store: Store, comment_id: str, body: LeadBody) -> None:
    if body.status is not None and body.status not in LEAD_STATUSES:
        raise ActionError("跟进状态不对")
    note = body.note.strip() if body.note is not None else None
    if note is not None and len(note) > 500:
        raise ActionError("备注最多 500 个字")
    if not store.set_lead(comment_id, body.status, note):
        raise ActionError(NO_COMMENT)


def _quick_text(store: Store, body: QuickBody) -> str:
    text = body.text.strip()
    if not text:
        raise ActionError("先写话术内容")
    if len(text) > 200:
        raise ActionError("话术最多 200 个字")
    if len(store.quick_replies()) >= MAX_QUICK:
        raise ActionError(f"快捷回复最多 {MAX_QUICK} 条")
    return text


def _try_input(body: TryBody) -> tuple[str, str]:
    text = body.comment.strip()
    if not text:
        raise ActionError("先输入一条评论")
    if len(text) > 500:
        raise ActionError("评论太长，最多 500 个字")
    return text, body.title.strip()[:100]


def _obj(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ActionError("请求内容格式不对")
    return body


def _own_settings(overrides: dict[str, Any]) -> bool:
    """账号层的覆盖（Storage.account_overrides 的一项）算不算「设置单独改过」：暂停另有状态显示、回复方式卡片上另有
    显示，而且新绑定的号会被设成「我确认后发」，这两项不算；其余有任何一项就算（含人设）。"""
    for section, values in overrides.items():
        if section == "paused":
            continue
        keys = set(values) if isinstance(values, dict) else ({section} if values else set())
        if section == "reply":
            keys.discard("mode")
        if keys:
            return True
    return False


def _has_control(text: str) -> bool:
    """有 Unicode Cc（换行、制表、NUL 等）或 Cf（零宽字符、方向控制 U+202E 之类）类的字符：
    备注、分组名显示在别人的界面上，不能藏着看不见的字或把文字倒过来显示。"""
    return any(unicodedata.category(ch) in ("Cc", "Cf") for ch in text)


# ---- 多账号平台 ----

def _multi_app(manager: AccountManager, allowed_hosts: set[str], users: UserService,
               demo_user_id: int | None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    storage = manager.storage
    file_cfg = manager.file_cfg
    logins: dict[str, dict[str, Any]] = {}      # login_id -> {who: 发起的使用者, at: 时间, key: (平台, 目标, 擁有者)}
    logins_lock = threading.Lock()
    ai_quota = Quota(AI_PER_HOUR, 3600, manager.clock)     # 键：使用者 id
    # /api/state、/api/accounts、/api/accounts/overview 的回应缓存 STATE_CACHE_SECONDS 秒：
    # 键（接口, 使用者 id, 角色, account, user）见 view_key（成员的 user 不算数、account 空就是 all），
    # 值 (算好的时间, 回应)。登录过的人发的任何写请求（不管成功还是被拒）做完都整个清空：手动发送失败、
    # 单号同步遇到登录失效都是先写了库再回 4xx。引擎自己的变化（同步完成等）不清，靠过期。
    # gen 每清一次加一：算的期间被清过的结果不放进缓存（可能是写之前的旧数据）。
    views: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
    views_lock = threading.Lock()
    views_gen = [0]

    def forget_views() -> None:
        with views_lock:
            views_gen[0] += 1
            views.clear()

    def cached_view(key: tuple[Any, ...], fresh: str, build: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """fresh 是 1（或任何非空、非 0 的值）：不用缓存，现算（算好的照样放进缓存）。
        回应里的 now 每次都换成现在的时间：前端拿它对时，不能跟着缓存变旧。"""
        at = manager.clock()
        with views_lock:
            hit = views.get(key)
            gen = views_gen[0]
        if hit is not None and fresh in ("", "0") and 0 <= at - hit[0] < STATE_CACHE_SECONDS:
            return {**hit[1], "now": int(at)} if "now" in hit[1] else hit[1]
        value = build()
        with views_lock:
            if views_gen[0] == gen:
                for old in [k for k, (t, _) in views.items() if not 0 <= at - t < STATE_CACHE_SECONDS]:
                    del views[old]
                if len(views) >= STATE_CACHE_MAX:
                    views.clear()
                views[key] = (at, value)
        return value

    def now() -> int:
        return int(manager.clock())

    def peer(request: Request) -> str:
        """来源地址：只用 TCP 连线的对端，不看 X-Forwarded-For（谁都能伪造）。"""
        return request.client.host if request.client else ""

    def session_user(request: Request) -> dict[str, Any] | None:
        return users.user_for(request.cookies.get(auth.COOKIE))

    def resolve(request: Request) -> dict[str, Any] | None:
        user = session_user(request)
        if user is None and demo_user_id is not None:
            demo = public(storage.get_user(demo_user_id))
            user = demo if demo is not None and demo["status"] == "active" else None
        return user

    blogger_cfg = file_cfg.get("blogger") or _config.DEFAULTS["blogger"]
    # 读懂视频：看图、语音识别按当前 AI 配置生成（和 completer 一样只在启动时生成一次；没配置时是 None）
    ai_cfg = file_cfg.get("ai") or _config.DEFAULTS["ai"]
    blogger_vision = generator.make_vision(ai_cfg)
    blogger_transcriber = generator.make_transcriber(ai_cfg)
    blogger_service = BloggerService(
        BloggerStore(storage.db), blogger_cfg,
        completer=lambda: manager.completer, clock=manager.clock, log=lambda level, msg: storage.log(level, msg),
        material_dir=blogger_cfg.get("material_dir") or None,
        vision=lambda: blogger_vision, transcriber=lambda: blogger_transcriber)
    app.state.blogger_service = blogger_service
    # 抖音服务器执行者：平台服务器上的浏览器用使用者已登录的抖音号替他读别的博主的视频、发一级评论（后台线程在 cli.py 里起）
    blogger_exec_store = BloggerStore(storage.db)

    def bilibili_blogger_client(helper: dict[str, Any]) -> Any:
        """B站执行者的客户端：包住老功能同一个 BilibiliClient（浏览器 key 同为 bilibili:<资料夹>，两边互相排队）；
        可调参数每次用时现读。"""
        from .platforms.bilibili import BilibiliClient
        from .platforms.bilibili_blogger import BilibiliBloggerClient
        hid = int(helper["id"])
        return BilibiliBloggerClient(BilibiliClient(manager.pool), tuning=lambda: blogger_exec_store.get_tuning(hid))

    def kuaishou_blogger_client(helper: dict[str, Any]) -> Any:
        """快手执行者的客户端：包住老功能同一个 KuaishouClient（浏览器 key 同为 kuaishou:<资料夹>，两边互相排队）。"""
        from .platforms.kuaishou import KuaishouClient
        from .platforms.kuaishou_blogger import KuaishouBloggerClient
        return KuaishouBloggerClient(KuaishouClient(manager.pool))

    def xiaohongshu_blogger_client(helper: dict[str, Any]) -> Any:
        """小红书执行者的客户端：包住老功能同一个 XiaohongshuClient（浏览器 key 同为 xiaohongshu:<资料夹>，两边互相排队）。"""
        from .platforms.xiaohongshu import XiaohongshuClient
        from .platforms.xiaohongshu_blogger import XiaohongshuBloggerClient
        return XiaohongshuBloggerClient(XiaohongshuClient(manager.pool))

    def heybox_blogger_client(helper: dict[str, Any]) -> Any:
        """小黑盒执行者的客户端：包住老功能同一个 HeyboxClient（浏览器 key 同为 heybox:<资料夹>，两边互相排队）。"""
        from .platforms.heybox import HeyboxClient
        from .platforms.heybox_blogger import HeyboxBloggerClient
        return HeyboxBloggerClient(HeyboxClient(manager.pool))

    app.state.blogger_executor = ServerExecutor(
        blogger_service, blogger_exec_store,
        {"server_douyin": AccountClients(storage, manager.cipher, manager.pool),
         "server_bilibili": AccountClients(storage, manager.cipher, manager.pool, platform="bilibili",
                                           factory=bilibili_blogger_client),
         "server_kuaishou": AccountClients(storage, manager.cipher, manager.pool, platform="kuaishou",
                                           factory=kuaishou_blogger_client),
         "server_xiaohongshu": AccountClients(storage, manager.cipher, manager.pool, platform="xiaohongshu",
                                              factory=xiaohongshu_blogger_client),
         "server_heybox": AccountClients(storage, manager.cipher, manager.pool, platform="heybox",
                                         factory=heybox_blogger_client)},
        clock=manager.clock)

    def bearer_token(request: Request) -> str | None:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        return token.strip() or None if scheme.lower() == "bearer" else None

    async def helper_guard(request: Request, call_next: Any) -> Any:
        """小助手接口：Host 和 Origin 照样检查，但不要求 X-Requested-With（它不是浏览器）。
        除了配对，都要 Bearer 令牌；不读 cookie、不设 request.state.user、不动网页状态缓存。"""
        problem = _origin_problem(request, allowed_hosts, allow_form=True)
        if problem is not None:
            return problem
        if request.url.path != HELPER_PAIR_PATH:
            try:
                helper = await run_in_threadpool(blogger_service.helper_for_token, bearer_token(request))
            except Exception:
                return _secure(_server_error(request))
            if helper is None:
                return _secure(JSONResponse({"error": HELPER_REPAIR}, status_code=401))
            request.state.helper = helper
        try:
            response = await call_next(request)
        except Exception:
            response = _server_error(request)
        return _secure(response)

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Any:
        if request.url.path.startswith(HELPER_PREFIX):
            return await helper_guard(request, call_next)
        problem = _origin_problem(request, allowed_hosts)
        if problem is not None:
            return problem
        path = request.url.path
        user = None
        if path not in MULTI_OPEN_PATHS:
            try:
                user = await run_in_threadpool(resolve, request)
            except Exception:
                return _secure(_server_error(request))
            if user is None:
                if request.method in ("GET", "HEAD") and not path.startswith(("/api/", "/static/")):
                    return _secure(RedirectResponse("/login", status_code=303))
                return _secure(JSONResponse({"error": LOGIN_FIRST, "login": True}, status_code=401))
            request.state.user = user
        try:
            response = await call_next(request)
        except Exception:
            response = _server_error(request)
        # 登录过的人的写请求做完：状态缓存整个清掉，下一次读到的就是新的。被拒绝的（4xx）也清——手动发送失败、
        # 单号同步遇到登录失效是先写了库再回 400／401。没登录的写请求在上面就挡掉了，不清（不能拿来打穿缓存）
        if user is not None and request.method not in ("GET", "HEAD"):
            forget_views()
        return _secure(response)

    app.add_middleware(BodyLimit)       # 太大的请求体最先挡掉（没登录的也一样）
    app.add_middleware(Compress, minimum_size=GZIP_MIN_SIZE)    # 最后加的在最外层：回应出去前压缩
    _install_handlers(app)

    # ---- 谁在用、看得到什么 ----

    def me(request: Request) -> dict[str, Any]:
        return request.state.user

    def is_admin(user: dict[str, Any]) -> bool:
        return user.get("role") == "admin"

    def require_admin(request: Request) -> dict[str, Any]:
        user = me(request)
        if not is_admin(user):
            raise Forbidden(ADMIN_ONLY)
        return user

    def me_view(user: dict[str, Any]) -> dict[str, Any]:
        return {"id": user["id"], "username": user["username"], "display_name": user.get("display_name") or "",
                "role": user["role"]}

    def can_manage(user: dict[str, Any], acct: dict[str, Any]) -> bool:
        """负责人专属的事（解绑、改共用的规则和话术）：管理员或这个号的负责人。"""
        return is_admin(user) or (acct.get("owner_id") is not None and int(acct["owner_id"]) == int(user["id"]))

    def visible(user: dict[str, Any], aid: Any) -> dict[str, Any]:
        """这个人看得到的账号（含解绑的）：管理员、负责人、运营人。看不到和不存在一样：404。"""
        if isinstance(aid, bool) or not isinstance(aid, int):
            raise NotFound(NOT_FOUND)
        acct = storage.get_account(aid)
        if acct is None:
            raise NotFound(NOT_FOUND)
        if can_manage(user, acct) or int(user["id"]) in storage.operator_map([aid]).get(aid, []):
            return acct
        raise NotFound(NOT_FOUND)

    def visible_many(user: dict[str, Any], aids: list[int]) -> dict[int, dict[str, Any]]:
        """这些号里这个人看得到的（含解绑的）：{账号 id: 账号资料}。看不到的、不存在的都不在里面。2 条 SQL。"""
        rows = {int(a["id"]): a for a in storage.list_accounts(include_unbound=True)}
        found = {aid: rows[aid] for aid in aids if aid in rows}
        if is_admin(user):
            return found
        uid = int(user["id"])
        ops = storage.operator_map(list(found))
        return {aid: acct for aid, acct in found.items() if can_manage(user, acct) or uid in ops.get(aid, [])}

    def parse_account(account: str) -> int | None:
        """account 参数：all（或空）是全部，否则是账号 id。"""
        if account in ("", "all"):
            return None
        try:
            return int(account)
        except ValueError:
            raise NotFound(NOT_FOUND) from None

    def scope_of(user: dict[str, Any], owner: int | None) -> list[int]:
        """「全部」的范围：只算还绑着的号。解绑的号在评论、线索、总览、作品、记录、导出里都不出现（
        「账号解绑了还是可以看到」）；数据留着，重新绑回同一个号就回来。member＝自己负责或运营的号
        （Storage.accessible_ids，user 参数不算数）；admin 给了 user=<uid> 是那个人负责的号，没给是所有还绑着的号
        （记录页另外补上没有账号的系统事件，见 /api/events）。1 条 SQL。"""
        if not is_admin(user):
            return storage.accessible_ids(int(user["id"]), include_unbound=False)
        return [int(a["id"]) for a in storage.list_accounts(owner_id=owner)]

    def config_owner(user: dict[str, Any], owner: int | None) -> int:
        """「全部」显示谁的默认设置：admin 按 user=<uid> 看那个人的，其余是自己的。"""
        return int(owner) if is_admin(user) and owner is not None else int(user["id"])

    def account_scope(user: dict[str, Any], account: str, owner: int | None) -> int | list[int] | None:
        """跨账号查询的范围：一个号、「全部」（scope_of）。"""
        aid = parse_account(account)
        if aid is not None:
            return int(visible(user, aid)["id"])
        return scope_of(user, owner)

    def engine_of(acct: dict[str, Any]) -> Engine:
        try:
            return manager.engine(acct["id"])
        except ActionError:
            raise ActionError(NO_ENGINE) from None

    def view_of(aid: int) -> Store:
        """操作评论用的视图：号在运行就用它引擎的（「正在改写」的标记记在这个视图上），解绑的号另开一个。"""
        try:
            return manager.engine(aid).store
        except ActionError:
            return storage.view(aid)

    def refresh(aid: int | None = None) -> None:
        """改了设置或擁有者：AccountManager 缓存着每个号合并后的设置，叫它丢掉，引擎下一次就读到新值。"""
        manager.invalidate_config(aid)

    def owner_names() -> dict[int, str]:
        return {int(u["id"]): u.get("display_name") or u["username"] for u in storage.list_users()}

    def with_owner(user: dict[str, Any], account: dict[str, Any], owner_id: Any,
                   names: dict[int, str] | None) -> dict[str, Any]:
        """账号资料加上擁有者：owner_id 都有，owner_name 只给管理员。"""
        out = {**account, "owner_id": owner_id}
        if is_admin(user):
            names = names if names is not None else owner_names()
            out["owner_name"] = names.get(owner_id, "") if owner_id is not None else ""
        return out

    def shown(user: dict[str, Any], text: Any) -> Any:
        """错误说明给这个人看的样子：成员看不到里面的主机名、网址、IP（hide_infra），管理员看原文。"""
        return text if is_admin(user) else hide_infra(text)

    def engine_view(user: dict[str, Any], engine_info: dict[str, Any]) -> dict[str, Any]:
        return {**engine_info, "last_error": shown(user, engine_info.get("last_error", ""))}

    def comment_view(user: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        """一条评论给这个人看的样子：拟稿失败（还在待拟稿）、发送失败的原因来自报错，可能带着 AI 服务或网络的地址。
        其他状态的原因是按内容判的（命中关键词、AI 写长了），照原样给。"""
        if is_admin(user) or data.get("status") not in ("pending", "failed"):
            return data
        return {**data, "reason": hide_infra(data.get("reason"))}

    def account_meta(user: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
        """账号表里的附加资料（引擎的账号资料里没有）。attention、invalid_reason 可能带着平台或网络的地址：成员看不到。"""
        return {"remark": row.get("remark") or "", "group_id": row.get("group_id"),
                "attention": shown(user, row.get("attention") or ""),
                "invalid_reason": shown(user, row.get("invalid_reason") or ""),
                "last_checked_at": row.get("last_checked_at") or 0, "last_synced_at": row.get("last_synced_at") or 0,
                "session_saved_at": row.get("session_saved_at") or 0}       # 上次扫码登录的时间（只是时间，不带会话）

    def account_state(account: dict[str, Any], engine_info: dict[str, Any], row: dict[str, Any]) -> str:
        """见 ACCOUNT_STATES。要重新扫码看引擎（运行中发现失效）和账号表（启动时就失效）两边。"""
        if account.get("login_required") or row.get("status") == "login_required":
            return "login_required"
        if account.get("managed_elsewhere"):
            return "elsewhere"
        if row.get("attention"):
            return "attention"
        return "paused" if engine_info.get("paused") else "ok"

    def account_items(user: dict[str, Any], owner: int | None = None, with_summary: bool = True,
                      names: dict[int, str] | None = None, scope: Any = _UNSET) -> list[dict[str, Any]]:
        """看得到的、在运行的号（解绑的不列）。每笔：account（含账号表的附加资料，见 account_meta）、engine、mode、
        summary、state、owner_id（admin 另有 owner_name）。先按可见范围（scope_of）挑出号，再用 Storage.summaries
        一次算完这些号的 summary（看不到的号不算）；不管几个号，SQL 条数都一样。
        with_summary=False：只要号的清单（暂停、同步全部用），不算 summary、不读账号表。
        names：管理员的「使用者 id → 名字」；scope：已经算好的 scope_of(user, owner)（调用方有就传进来，各省一条 SQL）。"""
        if scope is _UNSET:
            scope = scope_of(user, owner)
        keep = None if scope is None else set(scope)
        items = [item for item in manager.snapshot(with_summary=False)["accounts"]
                 if keep is None or int(item["account"]["id"]) in keep]
        if not with_summary:
            return items
        if is_admin(user) and names is None:
            names = owner_names()
        rows = {int(a["id"]): a for a in storage.list_accounts()}
        out = [item_of(user, item, rows.get(int(item["account"]["id"])) or {}, names) for item in items]
        sums = storage.summaries(now(), [int(x["account"]["id"]) for x in out])
        for entry in out:
            entry["summary"] = sums[int(entry["account"]["id"])]
        return out

    def item_of(user: dict[str, Any], item: dict[str, Any], row: dict[str, Any],
                names: dict[int, str] | None) -> dict[str, Any]:
        """引擎的精简状态（engine.overview，account 里已有 owner_id）＋账号表那一行 → 给这个人看的一笔（还没有 summary）。"""
        owner_id = item["account"].get("owner_id")
        account = {**with_owner(user, item["account"], owner_id, names), **account_meta(user, row)}
        engine_info = engine_view(user, item["engine"])
        entry = {**item, "account": account, "owner_id": owner_id, "engine": engine_info,
                 "state": account_state(account, engine_info, row), "role": scope_role(user, owner_id)}
        if "owner_name" in account:
            entry["owner_name"] = account["owner_name"]
        return entry

    def decorate(user: dict[str, Any], items: list[dict[str, Any]]) -> None:
        """总览每一笔另外要的：today、overrides、operators、role。不管几个号都是 3 条 SQL。"""
        aids = [int(x["account"]["id"]) for x in items]
        today = storage.today_by_account(now(), aids)
        changed = storage.account_overrides(aids)
        operators = storage.operator_map(aids)
        for entry in items:
            aid = int(entry["account"]["id"])
            entry["today"] = today.get(aid, {"new": 0, "replied": 0})
            entry["overrides"] = _own_settings(changed.get(aid, {}))
            entry["operators"] = operators.get(aid, [])
            entry["role"] = role_of(user, entry["owner_id"], entry["operators"])

    def entry_of(user: dict[str, Any], acct: dict[str, Any], engine: Engine) -> dict[str, Any]:
        """单号操作（暂停、同步）之后这个号的样子：和总览（/api/accounts/overview）里的那一笔一模一样，
        前端直接拿来刷新卡片。账号表现读（恢复自动发送会清掉 attention）。"""
        aid = int(acct["id"])
        row = storage.get_account(aid) or acct
        view = engine.overview(with_summary=False)
        view["account"]["owner_id"] = row.get("owner_id")
        entry = item_of(user, view, row, None)
        entry["summary"] = storage.summaries(now(), [aid])[aid]
        decorate(user, [entry])
        return entry

    def role_of(user: dict[str, Any], owner_id: Any, operators: list[int]) -> str:
        """这个人对这个号的身份：负责人优先，其次管理员，再次运营人。"""
        uid = int(user["id"])
        if owner_id is not None and int(owner_id) == uid:
            return "owner"
        return "admin" if is_admin(user) else "operator" if uid in operators else ""

    def scope_role(user: dict[str, Any], owner_id: Any) -> str:
        """看得到的号（scope_of／visible 挑过的）的身份，不用查运营人：成员看得到的号不是自己负责的就是运营的。
        和 role_of 的结果一样（/api/state、/api/accounts 用它；总览另由 decorate 按运营人清单再算一次）。"""
        return role_of(user, owner_id, [] if is_admin(user) else [int(user["id"])])

    def tag(rows: list[dict[str, Any]], aid: int, nickname: str) -> list[dict[str, Any]]:
        return [{**r, "account_id": aid, "account_nickname": nickname} for r in rows]

    def merged_queue(items: list[dict[str, Any]], limit: int = 60) -> list[dict[str, Any]]:
        """这些号的发送队列合在一起：一条 SQL（Storage.queue_many），每笔标上是哪个号。"""
        nick = {int(x["account"]["id"]): x["account"].get("nickname") or "" for x in items}
        return [{**r, "account_nickname": nick.get(r["account_id"], "")}
                for r in storage.queue_many(list(nick), limit)]

    def aggregate(items: list[dict[str, Any]]) -> dict[str, Any]:
        """「全部」的引擎状态：paused＝全部都暂停，syncing＝任一在同步，last_error＝最近同步的那个号的错误（带暱称）。"""
        engines = [(x["account"], x["engine"]) for x in items]
        errors = [(e.get("last_sync_at") or 0, a.get("nickname") or "", e["last_error"])
                  for a, e in engines if e.get("last_error")]
        latest = max(errors, key=lambda t: t[0]) if errors else None
        upcoming = [e["next_sync_at"] for _, e in engines if e.get("next_sync_at")]
        return {
            "paused": bool(engines) and all(e.get("paused") for _, e in engines),
            "syncing": any(e.get("syncing") for _, e in engines),
            "synced_ok": bool(engines) and all(e.get("synced_ok") for _, e in engines),
            "last_sync_at": max((e.get("last_sync_at") or 0 for _, e in engines), default=0),
            "next_sync_at": min(upcoming, default=0),
            "last_error": f"{latest[1]}：{latest[2]}" if latest else "",
            "blocked": "",
            "accounts": len(engines),
            "login_required": sum(1 for a, _ in engines if a.get("login_required")),
            "managed_elsewhere": sum(1 for a, _ in engines if a.get("managed_elsewhere")),
        }

    def ai_view() -> dict[str, Any]:
        ai = file_cfg.get("ai", {})
        return {"configured": manager.completer is not None, "provider": ai.get("provider", ""),
                "model": ai.get("model", "")}

    def platforms() -> list[dict[str, Any]]:
        """界面的平台清单（固定顺序）。enabled：AccountManager 实际开放的（配置 [platforms] enabled 里、而且有客户端）。"""
        enabled = set(manager.enabled_platforms)
        return [{"code": code, "name": name, "enabled": code in enabled} for code, name in PLATFORMS.items()]

    def state_view(user: dict[str, Any], account: str = "all", owner: int | None = None) -> dict[str, Any]:
        scope = scope_of(user, owner)
        items = account_items(user, owner, scope=scope)
        base = {"now": now(), "demo": manager.demo, "auth": True, "me": me_view(user), "platforms": platforms(),
                "accounts": items}
        aid = parse_account(account)
        if aid is not None:
            acct = visible(user, aid)
            try:
                engine = manager.engine(aid)
            except ActionError:
                raise NotFound(NOT_FOUND) from None         # 解绑的号不能单独打开（「全部」里也不算它）
            snap = engine.snapshot()
            return {**base, "account": with_owner(user, snap["account"], acct["owner_id"], None),
                    "summary": snap["summary"], "queue": tag(snap["queue"], aid, acct["nickname"]),
                    "mode": snap["mode"], "delay_minutes": snap["delay_minutes"], "limits": snap["limits"],
                    "ai": snap["ai"], "engine": engine_view(user, snap["engine"])}
        cfg_owner = config_owner(user, owner)
        cfg = storage.user_config(file_cfg, cfg_owner)
        # 顶栏总开关显示的是这个人名下各号的实际回复方式（各号不同时三个都不亮）；只数默认设置归他的那些号
        mode_counts = {m: 0 for m in MODES}
        for it in items:
            if it.get("owner_id") == cfg_owner and it.get("mode") in mode_counts:
                mode_counts[it["mode"]] += 1
        return {**base, "account": None, "summary": storage.summary(now(), account_id=scope),
                "queue": merged_queue(items), "mode": cfg["reply"]["mode"], "mode_counts": mode_counts,
                "delay_minutes": cfg["reply"]["delay_minutes"], "limits": {k: cfg["limits"][k] for k in LIMIT_KEYS},
                "ai": ai_view(), "engine": aggregate(items)}

    def nicknames() -> dict[int, str]:
        return {int(a["id"]): a["nickname"] for a in storage.list_accounts(include_unbound=True)}

    # ---- 登录页与使用者自己的登录 ----

    login_js = auth.USER_LOGIN_JS.encode("utf-8")
    login_hash = _digest(login_js)
    login_html = _versioned(auth.user_login_page(), {"login.js": login_hash})

    @app.get("/health")
    def health() -> dict[str, Any]:
        """给部署脚本和监控用。不含账号和评论信息。"""
        return {"ok": True, "version": os.environ.get("SPH_RELEASE", "dev")}

    @app.get("/login")
    def login_form(request: Request) -> Response:
        # 示范模式没登录也会被当成示范管理员，但登录页照样给：好换成别的使用者
        if session_user(request) is not None:
            return RedirectResponse("/", status_code=303)
        return HTMLResponse(login_html, headers=NO_STORE)

    @app.get("/static/login.js")
    def login_script(request: Request) -> Response:
        return _static_response(request, login_js, _JS, login_hash)

    def start_session(request: Request, token: str, user: dict[str, Any]) -> Response:
        response = JSONResponse({"me": me_view(user)}, headers=NO_STORE)
        response.set_cookie(auth.COOKIE, token, max_age=users.ttl, httponly=True, samesite="lax",
                            secure=request.url.scheme == "https", path="/")
        return response

    def auth_failure(error: AuthError, default: int = 400) -> JSONResponse:
        message = str(error)
        status = 429 if message in (LOCKED, TOO_MANY, SIGNUP_TOO_FAST) else 403 if message == DISABLED else default
        return JSONResponse({"error": message}, status_code=status)

    @app.post("/api/auth/login")
    def auth_login(request: Request, body: Any = Body(...)) -> Response:
        data = _obj(body)
        ip = peer(request)
        try:
            token, user = users.login(data.get("username"), data.get("password"), ip=ip)
        except AuthError as e:
            log.warning("登录失败：%s", ip)
            return auth_failure(e, 401)
        return start_session(request, token, user)

    @app.post("/api/auth/register")
    def auth_register(request: Request, body: Any = Body(...)) -> Response:
        data = _obj(body)
        ip = peer(request)
        try:
            users.register(data.get("invite"), data.get("username"), data.get("password"),
                           display_name=data.get("display_name") or "", ip=ip)
        except AuthError as e:
            return auth_failure(e)
        try:
            token, user = users.login(data.get("username"), data.get("password"), ip=ip)
        except AuthError:
            # 账号已经建好（邀请码也用掉了）：不能回错误让人以为没注册成功，请他自己去登录
            return JSONResponse({"registered": True, "login": False, "message": REGISTERED_LOGIN_LATER},
                                headers=NO_STORE)
        return start_session(request, token, user)

    @app.post("/api/logout")            # 旧界面的退出按钮还在用这个地址
    @app.post("/api/auth/logout")
    def auth_logout(request: Request) -> Response:
        users.logout(request.cookies.get(auth.COOKIE))
        response = JSONResponse({"ok": True})
        response.delete_cookie(auth.COOKIE, path="/", httponly=True, samesite="lax")
        return response

    @app.get("/api/auth/me")
    def auth_me(request: Request) -> dict[str, Any]:
        return {"me": me_view(me(request))}

    @app.post("/api/auth/password")
    def auth_password(request: Request, body: Any = Body(...)) -> Any:
        """本人改密码：成功后这个人别处的登录全部失效，这一个留着。"""
        data = _obj(body)
        try:
            users.change_password(me(request)["id"], data.get("old"), data.get("new"),
                                  keep_token=request.cookies.get(auth.COOKIE), ip=peer(request))
        except AuthError as e:
            return auth_failure(e)
        return {"ok": True}

    # ---- 管理员 ----

    def admin_user(user: dict[str, Any]) -> dict[str, Any]:
        return {k: user.get(k) for k in ADMIN_USER_FIELDS if k != "accounts"}

    @app.get("/api/admin/users")
    def admin_users(request: Request) -> dict[str, Any]:
        require_admin(request)
        return {"items": [{k: u.get(k) for k in ADMIN_USER_FIELDS} for u in storage.list_users()]}

    @app.put("/api/admin/users/{uid}")
    def admin_update_user(uid: int, request: Request, body: Any = Body(...)) -> dict[str, Any]:
        """改角色和／或状态。两项一起先检查完（值、不能改自己、不能让系统没有在用的管理员）才动手，
        不会只改了一半就回错误。停用时这个人的号全部暂停自动发送（重新启用不会自动恢复，由本人恢复）。"""
        actor = require_admin(request)
        data = _obj(body)
        role, status = data.get("role"), data.get("status")
        if role is None and status is None:
            raise ActionError("没有要修改的内容")
        if role is not None and role not in USER_ROLES:
            raise ActionError("角色不对")
        if status is not None and status not in USER_STATUSES:
            raise ActionError("状态不对")
        target = storage.get_user(uid)
        if target is None:
            raise NotFound(NO_USER)
        if int(target["id"]) == int(actor["id"]):
            raise ActionError("不能修改自己的角色" if role is not None else "不能修改自己的状态")
        final_role, final_status = role or target["role"], status or target["status"]
        was_admin = target["role"] == "admin" and target["status"] == "active"
        stays_admin = final_role == "admin" and final_status == "active"
        if was_admin and not stays_admin and storage.count_users(role="admin", status="active") <= 1:
            raise ActionError(LAST_ADMIN)
        user: dict[str, Any] = public(target) or {}
        try:
            if role is not None and role != target["role"]:
                user = users.set_role(uid, role, actor["id"])
            if status is not None and status != target["status"]:
                user = users.set_status(uid, status, actor["id"])
        except AuthError as e:
            if str(e) == NO_USER:
                raise NotFound(NO_USER) from None
            raise
        if status == "disabled":
            paused = pause_accounts_of(uid)
            if paused:
                storage.log("info", f"管理员 {actor['username']} 停用了用户 {target['username']}，"
                                    f"已暂停其 {paused} 个账号的自动发送")
        return {"user": admin_user(user)}

    def pause_accounts_of(uid: int) -> int:
        """把这个人名下在运行的号都暂停自动发送。返回暂停了几个。"""
        count = 0
        for acct in storage.list_accounts(owner_id=uid):
            try:
                manager.set_paused(acct["id"], True)
                count += 1
            except ActionError:
                continue                    # 没有在运行（例如刚解绑）
        return count

    @app.post("/api/admin/users/{uid}/reset-password")
    def admin_reset_password(uid: int, request: Request) -> Response:
        """临时密码只出现在这一个回应里（不缓存、不写日志），由管理员转交本人。"""
        require_admin(request)
        try:
            temp = users.reset_password(uid)
        except AuthError as e:
            raise NotFound(str(e)) from None
        return JSONResponse({"temp_password": temp}, headers=NO_STORE)

    @app.delete("/api/admin/users/{uid}")
    def admin_delete_user(uid: int, request: Request) -> dict[str, Any]:
        """删除用户：先把他名下绑定中的号一个个解绑（停下来、删登录、历史评论留着），再删人。
        自己、最后一个在用的管理员不能删；这两种在动任何号之前就拒绝。"""
        actor = require_admin(request)
        target = storage.get_user(uid)
        if target is None:
            raise NotFound(NO_USER)
        if int(target["id"]) == int(actor["id"]):
            raise ActionError("不能删除自己")
        if (target["role"] == "admin" and target["status"] == "active"
                and storage.count_users(role="admin", status="active") <= 1):
            raise ActionError(LAST_ADMIN)
        unbound = 0
        for acct in storage.list_accounts(owner_id=uid):
            try:
                manager.unbind(acct["id"])
                unbound += 1
            except ActionError:
                continue                    # 同时被别人解绑掉了
        try:
            users.delete_user(uid, actor["id"])
        except AuthError as e:
            if str(e) == NO_USER:
                raise NotFound(NO_USER) from None
            raise
        storage.log("info", f"管理员 {actor['username']} 删除了用户 {target['username']}，解绑了其 {unbound} 个账号")
        return {"ok": True, "unbound": unbound}

    def invite_view(row: dict[str, Any], at: int) -> dict[str, Any]:
        """邀请码一笔。status：active／expired／used_up／revoked／pending（用满了，但有几次没记到是谁用的：
        多半是注册到一半挂掉，可以作废）。unrecorded＝算了次数却没记到人的次数。"""
        names = [str(n) for n in (row.get("used_by_names") or [])]
        use_count = int(row.get("use_count") or 0)
        max_uses = row.get("max_uses")
        expires = row.get("expires_at")
        unrecorded = max(0, use_count - len(names))
        if row.get("revoked"):
            status = "revoked"
        elif expires is not None and int(expires) <= at:
            status = "expired"
        elif max_uses is not None and use_count >= int(max_uses):
            status = "pending" if unrecorded else "used_up"
        else:
            status = "active"
        return {"code": row.get("code"), "note": row.get("note") or "", "created_by": row.get("created_by"),
                "created_at": row.get("created_at"), "expires_at": expires, "max_uses": max_uses,
                "use_count": use_count, "revoked": bool(row.get("revoked")), "used_by_names": names,
                "unrecorded": unrecorded, "status": status}

    @app.get("/api/admin/invites")
    def admin_invites(request: Request) -> dict[str, Any]:
        require_admin(request)
        at = now()
        return {"items": [invite_view(r, at) for r in users.list_invites()]}

    @app.post("/api/admin/invites")
    def admin_create_invite(request: Request, body: Any = Body(...)) -> dict[str, Any]:
        """{note?, days?, code?, max_uses?}：没给 days 是 7 天、没给 max_uses 是 1 次；给 null 表示永久／不限次数。"""
        actor = require_admin(request)
        data = _obj(body)
        options: dict[str, Any] = {"note": data.get("note") or ""}
        for key in ("days", "max_uses"):
            if key in data:
                options[key] = data[key]
        if data.get("code") not in (None, ""):
            options["code"] = data["code"]
        row = users.create_invite(actor["id"], **options)
        return {"code": row["code"], "expires_at": row["expires_at"], "max_uses": row["max_uses"]}

    @app.delete("/api/admin/invites/{code}")
    def admin_revoke_invite(code: str, request: Request) -> dict[str, Any]:
        require_admin(request)
        if not users.revoke_invite(code):
            raise NotFound("找不到这个邀请码，或者它已经不能作废")
        return {"ok": True}

    @app.put("/api/admin/accounts/{aid}/owner")
    def admin_set_owner(aid: int, request: Request, body: Any = Body(...)) -> dict[str, Any]:
        """把账号转给另一个使用者（历史评论、作品、范例跟着号走）。停用的使用者不能接收；擁有者没变什么都不做。
        和「解绑后换人重新绑定」一样：清掉前一个人给这个号的单独设置、人设、暂停、专属规则和快捷回复，
        改成「我确认后发」，排好的回复撤回等新的擁有者确认（held＝撤回了几条）。"""
        actor = require_admin(request)
        target = _obj(body).get("user_id")
        if isinstance(target, bool) or not isinstance(target, int):
            raise ActionError("请选择要转给哪个用户")
        acct = storage.get_account(aid)
        if acct is None:
            raise NotFound(NOT_FOUND)
        new_owner = storage.get_user(target)
        if new_owner is None:
            raise NotFound(NO_USER_FOUND)
        if new_owner["status"] != "active":
            raise ActionError(DISABLED_RECEIVER)
        held = transfer_account(actor, acct, new_owner)
        return {"ok": True, "account_id": aid, "owner_id": target, "held": held}

    def transfer_account(actor: dict[str, Any], acct: dict[str, Any], new_owner: dict[str, Any]) -> int:
        """（管理员）把号转给 new_owner（调用方已经确认他存在、在用）。负责人没变什么都不做。返回撤回等确认的回复数。
        新的负责人如果本来是这个号的运营人，顺手拿掉（不同时挂两种身份）。账号或使用者刚好不在了拋 NotFound。"""
        aid, target = int(acct["id"]), int(new_owner["id"])
        if acct["owner_id"] is not None and int(acct["owner_id"]) == target:
            return 0
        try:
            held = manager.transfer(aid, target)
        except StorageError as e:
            raise NotFound(str(e)) from None        # 「找不到这个用户」（刚好被删掉）
        except ActionError:
            raise NotFound(NOT_FOUND) from None
        storage.remove_operators([aid], [target])
        storage.log("info", f"管理员 {actor['username']} 把账号「{acct['nickname'] or aid}」转给了 "
                            f"{new_owner['username']}；已改成「我确认后发」"
                    + (f"，{held} 条排好的回复改成等确认" if held else ""), account_id=aid)
        return held

    # ---- 状态与账号 ----

    def view_key(kind: str, viewer: dict[str, Any], account: str = "all", owner: int | None = None) -> tuple[Any, ...]:
        """缓存键。归一化：成员的 user 参数不算数（看到的一样）；account 空和 all 一样，数字按值（007 就是 7）。"""
        try:
            where: Any = parse_account(account)
        except NotFound:
            where = account                 # 算的时候会 404（不放进缓存）
        return (kind, int(viewer["id"]), viewer.get("role"), "all" if where is None else where,
                owner if is_admin(viewer) else None)

    @app.get("/api/state")
    def state(request: Request, account: str = "all", user: int | None = None, fresh: str = "") -> dict[str, Any]:
        """缓存 STATE_CACHE_SECONDS 秒（见 cached_view）；前端在自己做完操作后的刷新带 fresh=1，定时轮询不带。"""
        viewer = me(request)
        return cached_view(view_key("state", viewer, account, user), fresh,
                           lambda: state_view(viewer, account, user))

    @app.post("/api/pause")
    def pause_all(request: Request, body: PauseBody) -> dict[str, Any]:
        """暂停或恢复这个人看得到的所有号（admin＝全部）。"""
        viewer = me(request)
        for item in account_items(viewer, with_summary=False):
            try:
                manager.engine(item["account"]["id"]).set_paused(body.paused)
            except ActionError:
                continue
        return state_view(viewer)

    @app.post("/api/sync")
    def sync_all(request: Request) -> dict[str, Any]:
        """「全部账号」的同步：不在这个请求里一个个同步（每个号同步加 AI 拟稿可能要好几分钟），只叫看得到的每个引擎
        尽快（一秒内）各自全量同步一次，马上回答安排了几个。安排不了的（要重新扫码、别的程序管着）列在 failed。
        单个号的同步（/api/accounts/{aid}/sync）照旧当场同步完再回。"""
        viewer = me(request)
        queued, failed = 0, []
        for item in account_items(viewer, with_summary=False):
            account = item["account"]
            try:
                manager.engine(account["id"]).request_sync()
                queued += 1
            except (ActionError, AuthExpired) as e:
                failed.append({"account_id": account["id"], "nickname": account.get("nickname") or "",
                               "error": shown(viewer, str(e))})
        return {"queued": queued, "failed": failed}

    @app.get("/api/accounts")
    def accounts(request: Request, user: int | None = None, fresh: str = "") -> dict[str, Any]:
        viewer = me(request)
        return cached_view(view_key("accounts", viewer, owner=user), fresh,
                           lambda: {"items": account_items(viewer, user)})

    # ---- 账号管理页：一次性总览、分组、备注、批量 ----

    def find_group(gid: Any) -> dict[str, Any] | None:
        if isinstance(gid, bool) or not isinstance(gid, int):
            return None
        return next((g for g in storage.list_groups() if int(g["id"]) == gid), None)

    def can_edit_group(user: dict[str, Any], group: dict[str, Any]) -> bool:
        return is_admin(user) or (group.get("created_by") is not None and int(group["created_by"]) == int(user["id"]))

    def groups_view(user: dict[str, Any], accounts_seen: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """分组清单（全团队共用，名字大家都看得到）。accounts＝accounts_seen（这个人看得到的号）里在这一组的个数；
        editable＝这个人能改名、删除（管理员或建组的人）。1 条 SQL。"""
        counts: dict[int, int] = {}
        for acct in accounts_seen:
            if acct.get("group_id") is not None:
                counts[int(acct["group_id"])] = counts.get(int(acct["group_id"]), 0) + 1
        return [{**g, "accounts": counts.get(int(g["id"]), 0), "editable": can_edit_group(user, g)}
                for g in storage.list_groups()]

    def state_counts(items: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
        """按状态的号数：全部平台合计（all）和每个平台（没有号的平台是全 0）。"""
        out = {key: {"total": 0, **{s: 0 for s in ACCOUNT_STATES}} for key in ("all", *PLATFORMS)}
        for entry in items:
            for key in ("all", entry["account"].get("platform")):
                if key in out:
                    out[key]["total"] += 1
                    out[key][entry["state"]] += 1
        return out

    def overview_view(user: dict[str, Any], owner: int | None) -> dict[str, Any]:
        """账号管理页要的全部数据，一次给齐：账号（account_items 再加今日数字、设置是否单独改过、运营人、身份）、
        按状态的计数、分组、可选的人（只给管理员）。SQL 条数不随号数增长。"""
        admin = is_admin(user)
        everyone = storage.list_users() if admin else []
        names = {int(u["id"]): u.get("display_name") or u["username"] for u in everyone}
        items = account_items(user, owner, names=names if admin else None)
        decorate(user, items)
        people = [{"id": int(u["id"]), "name": names[int(u["id"])]} for u in everyone if u.get("status") == "active"]
        return {"now": now(), "platforms": platforms(), "items": items, "counts": state_counts(items),
                "groups": groups_view(user, [x["account"] for x in items]), "people": people}

    @app.get("/api/accounts/overview")
    def accounts_overview(request: Request, user: int | None = None, fresh: str = "") -> dict[str, Any]:
        """账号管理页整页只调这一个。user（只对管理员有用）：只看这个人负责的号。缓存同 /api/state。"""
        viewer = me(request)
        return cached_view(view_key("overview", viewer, owner=user), fresh, lambda: overview_view(viewer, user))

    @app.get("/api/groups")
    def groups_list(request: Request) -> dict[str, Any]:
        viewer = me(request)
        scope = scope_of(viewer, None)
        keep = None if scope is None else set(scope)
        seen = [a for a in storage.list_accounts() if keep is None or int(a["id"]) in keep]
        return {"items": groups_view(viewer, seen)}

    def group_name(body: Any) -> str:
        """分组名：去掉前后空白；不能含控制字符（长度、重名由 Storage 查）。"""
        name = _obj(body).get("name")
        if not isinstance(name, str):
            raise ActionError("请填分组名")
        name = name.strip()
        if _has_control(name):
            raise ActionError(GROUP_BAD_CHARS)
        return name

    def one_group(user: dict[str, Any], gid: int) -> dict[str, Any]:
        """刚建好或改好名的分组（不含号数：要号数请重新读 /api/groups 或总览）。"""
        group = next((g for g in groups_view(user, []) if int(g["id"]) == gid), None)
        if group is None:
            raise NotFound(NO_GROUP)
        group.pop("accounts")
        return group

    @app.post("/api/groups")
    def group_create(request: Request, body: Any = Body(...)) -> dict[str, Any]:
        """任何登录的人都能建（全团队共用）；每人最多建 MAX_GROUPS 个。"""
        viewer = me(request)
        name = group_name(body)
        uid = int(viewer["id"])
        if sum(1 for g in storage.list_groups() if g.get("created_by") is not None
               and int(g["created_by"]) == uid) >= MAX_GROUPS:
            raise ActionError(f"每人最多建 {MAX_GROUPS} 个分组")
        try:
            gid = storage.create_group(name, int(viewer["id"]), now())
        except ValueError as e:
            raise ActionError(str(e)) from None
        return {**one_group(viewer, gid), "accounts": 0}

    @app.post("/api/groups/order")
    def group_order(request: Request, body: Any = Body(...)) -> dict[str, Any]:
        """{ids: [分组 id, ...]}：按这个顺序排（左栏和分组管理都照它）。分组全团队共用、顺序影响所有人，
        所以只有管理员（成员 403）。ids 必须恰好是现有全部分组的一个排列：缺、多、重复、不存在都 400、什么都不改。
        回 {items}，和 GET /api/groups 一样。"""
        viewer = require_admin(request)
        try:
            storage.reorder_groups(_obj(body).get("ids"))
        except ValueError as e:
            raise ActionError(str(e)) from None
        return {"items": groups_view(viewer, storage.list_accounts())}

    def editable_group(request: Request, gid: int) -> dict[str, Any]:
        """要改名、删除的分组：不存在 404；不是管理员也不是建组的人 403。"""
        viewer = me(request)
        group = find_group(gid)
        if group is None:
            raise NotFound(NO_GROUP)
        if not can_edit_group(viewer, group):
            raise Forbidden(GROUP_OWNER_ONLY)
        return viewer

    @app.put("/api/groups/{gid}")
    def group_rename(gid: int, request: Request, body: Any = Body(...)) -> dict[str, Any]:
        viewer = editable_group(request, gid)
        try:
            if not storage.rename_group(gid, group_name(body)):
                raise NotFound(NO_GROUP)
        except ValueError as e:
            raise ActionError(str(e)) from None
        return one_group(viewer, gid)

    @app.delete("/api/groups/{gid}")
    def group_delete(gid: int, request: Request) -> dict[str, Any]:
        """删掉分组：组里的号全部变成「未分组」（号本身不动）。"""
        editable_group(request, gid)
        if not storage.delete_group(gid):
            raise NotFound(NO_GROUP)
        return {"ok": True}

    @app.put("/api/accounts/{aid}/remark")
    def account_remark(aid: int, request: Request, body: Any = Body(...)) -> dict[str, Any]:
        """备注名（负责人、运营人、管理员都能改）：前后空白去掉，最多 MAX_REMARK 个字；空的就是清掉。"""
        acct = visible(me(request), aid)
        remark = _obj(body).get("remark")
        if remark is None:
            remark = ""
        if not isinstance(remark, str):
            raise ActionError("备注格式不对")
        remark = remark.strip()
        if _has_control(remark):
            raise ActionError(REMARK_BAD_CHARS)
        if len(remark) > MAX_REMARK:
            raise ActionError(f"备注最多 {MAX_REMARK} 个字")
        try:
            if not storage.set_account_meta(int(acct["id"]), remark=remark):
                raise NotFound(NOT_FOUND)
        except ValueError as e:
            raise ActionError(str(e)) from None
        return {"id": int(acct["id"]), "remark": remark}

    def batch_users(value: Any, check_active: bool) -> list[int]:
        """批量设／拿掉运营人的 value：使用者 id 的清单（去重，1 到 MAX_OPERATORS 个）。设的时候每个人都要存在、在用。"""
        if (not isinstance(value, list) or not value
                or any(isinstance(u, bool) or not isinstance(u, int) for u in value)):
            raise ActionError("请选择运营人")
        uids = list(dict.fromkeys(value))
        if len(uids) > MAX_OPERATORS:
            raise ActionError(f"一次最多选 {MAX_OPERATORS} 个人")
        if check_active:
            known = {int(u["id"]): u for u in storage.list_users()}
            for uid in uids:
                if uid not in known:
                    raise ActionError(NO_USER_FOUND)
                if known[uid].get("status") != "active":
                    raise ActionError("这个用户已停用，不能设为运营人")
        return uids

    def batch_value(action: str, value: Any) -> Any:
        """批量操作的 value 先整个检查完（不对就整批 400、什么都不做）。"""
        if action == "group":
            if value is None:
                return None
            if find_group(value) is None:
                raise ActionError("分组不存在")
            return value
        if action in ("add_operators", "remove_operators"):
            return batch_users(value, check_active=action == "add_operators")
        if action == "transfer":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ActionError("请选择要转给哪个用户")
            new_owner = storage.get_user(value)
            if new_owner is None:
                raise ActionError(NO_USER_FOUND)
            if new_owner["status"] != "active":
                raise ActionError(DISABLED_RECEIVER)
            return new_owner
        return None

    def batch_one(viewer: dict[str, Any], action: str, acct: dict[str, Any], value: Any) -> None:
        """对一个号做批量操作里的那件事（权限已经查过）。做不成拋 ActionError 等，由调用方记成失败项。
        分组、设／拿掉运营人不在这里：它们是整批一句 SQL（见 accounts_batch、operators_batch）。"""
        aid = int(acct["id"])
        if action in ("pause", "resume"):
            engine_of(acct).set_paused(action == "pause")
        elif action == "unbind":
            manager.unbind(aid)
        elif action == "transfer":
            transfer_account(viewer, acct, value)

    def operators_batch(viewer: dict[str, Any], action: str, accts: list[dict[str, Any]], value: list[int],
                        names: dict[int, str], ops: dict[int, list[int]]) -> None:
        """批量设／拿掉运营人：不管几个号，改运营人是一句 SQL（多行 INSERT IGNORE／一句 DELETE），事件记录也是一句
        多行 INSERT（每个号一条，只记真的加上、拿掉的人；号的负责人在这个号的事件里看得到是谁动的）。
        ops：这些号现在的运营人。负责人本人不会挂成运营人。改运营人那一句失败就拋出去（整批都没改成）；
        改成了而事件没写进去只记日志，不算失败。"""
        changes: list[tuple[dict[str, Any], list[int]]] = []
        for acct in accts:
            current = ops.get(int(acct["id"]), [])
            if action == "add_operators":
                owner = acct["owner_id"]
                users = [u for u in value if u not in current and (owner is None or u != int(owner))]
            else:
                users = [u for u in value if u in current]
            if users:
                changes.append((acct, users))
        if not changes:
            return
        if action == "add_operators":
            storage.add_operator_pairs([(int(acct["id"]), u) for acct, users in changes for u in users])
            verb = "给账号「{}」加了运营人："
        else:
            # 每个号要拿掉的人都在 value 里、也都是这个号现在的运营人：号 × 人一句删掉，不存在的组合本来就删不到
            storage.remove_operators([int(acct["id"]) for acct, _ in changes],
                                     sorted({u for _, users in changes for u in users}))
            verb = "拿掉了账号「{}」的运营人："
        try:
            storage.log_many([(int(acct["id"]), "info", f"管理员 {viewer['username']} "
                               + verb.format(acct["nickname"] or acct["id"])
                               + "、".join(names.get(u, str(u)) for u in users)) for acct, users in changes])
        except Exception:
            log.exception("批量操作 %s 已经做完，但事件记录没写进去", action)

    @app.post("/api/accounts/batch")
    def accounts_batch(request: Request, body: Any = Body(...)) -> dict[str, Any]:
        """{ids: [账号 id], action, value} → {ok: [做成的 id], failed: [{id, error}]}（都按传进来的顺序）。

        ids 先去重，最多 MAX_ACCOUNT_BATCH 个。action：pause／resume（看得到就能做）、group（value＝分组 id 或 null，
        看得到就能做）、unbind（负责人或管理员）、add_operators／remove_operators（value＝[使用者 id]）、
        transfer（value＝使用者 id）——后三个只有管理员（成员整批 403）。value 不对整批 400、什么都不做。
        每个号单独判断、单独做：看不到的号（和不存在的号一样）是失败项「找不到这个账号」，没权限的是「没有权限」，
        做不成的（例如已经解绑、不能暂停）是失败项带原因；其余照做，不整批回滚。"""
        viewer = me(request)
        data = _obj(body)
        action, ids = data.get("action"), data.get("ids")
        if action not in ACCOUNT_BATCH_ACTIONS:
            raise ActionError("不支持这个批量操作")
        if not isinstance(ids, list) or any(isinstance(i, bool) or not isinstance(i, int) for i in ids):
            raise ActionError("请求内容格式不对")
        ids = list(dict.fromkeys(ids))
        if not ids:
            raise ActionError("请先选择账号")
        if len(ids) > MAX_ACCOUNT_BATCH:
            raise ActionError(f"一次最多选 {MAX_ACCOUNT_BATCH} 个账号")
        if action in ADMIN_BATCH_ACTIONS and not is_admin(viewer):
            raise Forbidden(ADMIN_ONLY)
        value = batch_value(action, data.get("value"))
        seen = visible_many(viewer, ids)
        names: dict[int, str] = {}
        ops: dict[int, list[int]] = {}
        if action in ("add_operators", "remove_operators"):
            names, ops = owner_names(), storage.operator_map(list(seen))
        ok: list[int] = []
        failed: list[dict[str, Any]] = []
        grouped: list[int] = []
        operated: list[dict[str, Any]] = []
        for aid in ids:
            acct = seen.get(aid)
            if acct is None:
                failed.append({"id": aid, "error": NOT_FOUND})
            elif action == "unbind" and not can_manage(viewer, acct):
                failed.append({"id": aid, "error": NO_PERMISSION})
            elif action == "group":
                grouped.append(aid)                 # 一句 SQL 一起放
            elif action in ("add_operators", "remove_operators"):
                operated.append(acct)               # 一句 SQL 一起改（operators_batch）
            else:
                try:
                    batch_one(viewer, action, acct, value)
                except (ActionError, AuthExpired, NotFound, StorageError, ValueError) as e:
                    failed.append({"id": aid, "error": shown(viewer, str(e))})
                    continue
                except Exception:
                    log.exception("批量操作 %s 在账号 %s 上出错", action, aid)
                    failed.append({"id": aid, "error": SERVER_ERROR})
                    continue
                ok.append(aid)
        if grouped:
            try:
                storage.set_accounts_group(grouped, value)
            except ValueError as e:                 # 分组刚好被删掉：一个都没改
                raise ActionError(str(e)) from None
            ok = grouped
        if operated:
            error = ""
            try:
                operators_batch(viewer, action, operated, value, names, ops)
            except (StorageError, ValueError) as e:
                error = shown(viewer, str(e))
            except Exception:
                log.exception("批量操作 %s 出错", action)
                error = SERVER_ERROR
            if error:                               # 一句 SQL：要么都改成，要么都没改
                failed.extend({"id": int(acct["id"]), "error": error} for acct in operated)
                failed.sort(key=lambda f: ids.index(f["id"]))
            else:
                ok = [int(acct["id"]) for acct in operated]
        return {"ok": ok, "failed": failed}

    def remember_login(login_id: str, uid: int, key: tuple[str, int | None, int | None]) -> None:
        """记下这次扫码是谁发起的（同一次扫码可能被几个人叫到：AccountManager 对同一目标只开一次）。"""
        stamp = time.monotonic()
        with logins_lock:
            for old in [k for k, v in logins.items() if stamp - v["at"] > LOGIN_TRACK_SECONDS]:
                del logins[old]
            entry = logins.get(login_id) or {}
            who = entry.get("who", frozenset())
            # 第二个人加入同一次扫码：保留二维码版本号（qr_hash、qr_version），不从头算
            logins[login_id] = {**entry, "who": who | {int(uid)}, "at": stamp, "key": key}

    def my_login(request: Request, login_id: str) -> None:
        """这次扫码是不是这个人发起的；不是就当作不存在。"""
        with logins_lock:
            entry = logins.get(login_id)
        if entry is None or int(me(request)["id"]) not in entry["who"]:
            raise NotFound(NO_LOGIN)

    def in_flight(uid: int) -> list[tuple[str, tuple[str, int | None, int | None]]]:
        """这个人发起、还没有结束的扫码：(login_id, (平台, 目标账号, 交给 AccountManager 的擁有者))。"""
        with logins_lock:
            mine = [(lid, v["key"]) for lid, v in logins.items() if int(uid) in v["who"]]
        out = []
        for lid, key in mine:
            try:
                state = manager.login_status(lid)["state"]
            except ActionError:
                continue                    # AccountManager 已经清掉了
            if state not in LOGIN_DONE:
                out.append((lid, key))
        return out

    def qr_version(login_id: str) -> int:
        """二维码版本号：每次查状态时对现在的二维码算哈希，和上次不一样就加一（平台换码、登录器刷新）。
        还没有二维码是 0；二维码没了（例如结束后）不改版本号。"""
        png = manager.login_qr(login_id)
        digest = hashlib.sha256(png).hexdigest() if png else ""
        with logins_lock:
            entry = logins.get(login_id)
            if entry is None:
                return 0
            if digest and digest != entry.get("qr_hash"):
                entry["qr_hash"] = digest
                entry["qr_version"] = int(entry.get("qr_version", 0)) + 1
            return int(entry.get("qr_version", 0))

    def login_view(request: Request, login_id: str) -> dict[str, Any]:
        try:
            status = manager.login_status(login_id)
        except ActionError as e:
            raise NotFound(str(e)) from None
        out = {k: status.get(k) for k in LOGIN_FIELDS}
        out["error"] = shown(me(request), out["error"])        # 「登录失败：…」可能带着网址
        if out["qr_version"] is None:                          # 登录器（AccountManager）自己没给：按图片内容算
            out["qr_version"] = qr_version(login_id)
        return out

    @app.post("/api/accounts/login")
    def account_login(request: Request, body: Any = Body(...)) -> dict[str, Any]:
        """开始扫码。新绑定的号归自己（管理员新绑的归管理员）。

        管理员更新别人的号（或没有擁有者的号）时，交给 AccountManager 的 owner_id 是 None（管理员分支：不查、
        不改擁有者，号还归原来的人），也就不占那个人的同时扫码名额；改由这里按管理员自己的名额算
        （他发起、还没结束的扫码最多 MAX_LOGINS_PER_OWNER 次）。
        运营人重新扫码时代负责人扫，而且只能更新这个号（AccountManager 的 strict_target：扫到别的号就失败，
        不新建、不更新任何号）：交给 AccountManager 的 owner_id 是负责人，占负责人的同时扫码名额。
        解绑的号运营人当作看不到（404，重新绑回来只有负责人和管理员能做）；没有负责人的号运营人不能扫（403）。"""
        viewer = me(request)
        uid = int(viewer["id"])
        data = _obj(body)
        platform = data.get("platform")
        if not isinstance(platform, str):
            raise ActionError(UNKNOWN_PLATFORM)
        target = data.get("account_id")
        owner: int | None = uid
        strict = False
        if target is not None:
            acct = visible(viewer, target)
            if not can_manage(viewer, acct):
                if acct["status"] == "unbound":
                    raise NotFound(NOT_FOUND)
                if acct["owner_id"] is None:
                    raise Forbidden(NO_OWNER_YET)
                owner, strict = int(acct["owner_id"]), True
            elif acct["owner_id"] != uid:
                owner = None                # 管理员替别人（或没有负责人的号）更新登录
        key = (platform, target, owner)
        if is_admin(viewer):
            running = in_flight(uid)
            same = next((lid for lid, k in running if k == key), None)
            if same is not None:
                return {"login_id": same}
            if len(running) >= MAX_LOGINS_PER_OWNER:
                raise ActionError(TOO_MANY_LOGINS)
        login_id = manager.start_login(platform, account_id=target, owner_id=owner, strict_target=strict)
        remember_login(login_id, uid, key)
        return {"login_id": login_id}

    @app.get("/api/accounts/login/{login_id}")
    def account_login_status(login_id: str, request: Request) -> dict[str, Any]:
        my_login(request, login_id)
        return login_view(request, login_id)

    @app.get("/api/accounts/login/{login_id}/qr.png")
    def account_login_qr(login_id: str, request: Request) -> Response:
        my_login(request, login_id)
        png = manager.login_qr(login_id)
        if not png:
            return JSONResponse({"error": "二维码还没准备好"}, status_code=404, headers=NO_STORE)
        return Response(png, media_type="image/png", headers=NO_STORE)      # 平台会换码：浏览器不能缓存

    @app.post("/api/accounts/login/{login_id}/verify")
    def account_login_verify(login_id: str, request: Request, body: Any = Body(...)) -> dict[str, Any]:
        """平台要的短信验证码直接转交给登录器。回应和日志里都不带它。网站是明文 http：平台不收密码，带了 password 就拒绝。"""
        my_login(request, login_id)
        data = _obj(body)
        if "password" in data:
            raise ActionError("平台不收密码，请用短信验证码")      # 值不读、不记录
        code = data.get("code")
        if code is not None and (not isinstance(code, str) or not 1 <= len(code) <= MAX_VERIFY):
            raise ActionError("验证码格式不对")
        if code is None:
            raise ActionError("请输入验证码")
        try:
            manager.submit_login_verification(login_id, code=code)
        except ActionError as e:
            if str(e) == NO_LOGIN:
                raise NotFound(NO_LOGIN) from None
            raise
        return login_view(request, login_id)

    @app.post("/api/accounts/login/{login_id}/refresh")
    def account_login_refresh(login_id: str, request: Request) -> dict[str, Any]:
        """「换一张」二维码：同一次扫码换一个新二维码（一起扫这一次的人都看到新码）。扫码已经结束 → 400，界面改成重新开始。"""
        my_login(request, login_id)
        try:
            manager.refresh_login(login_id)
        except ActionError as e:
            if str(e) == NO_LOGIN:
                raise NotFound(NO_LOGIN) from None
            raise
        return login_view(request, login_id)

    @app.post("/api/accounts/{aid}/pause")
    def account_pause(aid: int, request: Request, body: PauseBody) -> dict[str, Any]:
        viewer = me(request)
        acct = visible(viewer, aid)
        engine = engine_of(acct)
        engine.set_paused(body.paused)
        return entry_of(viewer, acct, engine)

    @app.post("/api/accounts/{aid}/sync")
    def account_sync(aid: int, request: Request) -> dict[str, Any]:
        viewer = me(request)
        acct = visible(viewer, aid)
        engine = engine_of(acct)
        engine.sync_now()
        return entry_of(viewer, acct, engine)

    @app.delete("/api/accounts/{aid}")
    def account_unbind(aid: int, request: Request) -> dict[str, Any]:
        """解绑：停下来、删掉登录会话。历史评论留着，在「全部」里照样看得到。只有负责人和管理员（运营人 403）。"""
        viewer = me(request)
        acct = visible(viewer, aid)
        if not can_manage(viewer, acct):
            raise Forbidden(UNBIND_OWNER_ONLY)
        manager.unbind(acct["id"])
        return {"ok": True}

    # ---- 这个号的设置 ----

    def account_overrides(aid: int) -> dict[str, dict[str, Any]]:
        """这个号单独设的值（去掉了的设置，例如以前的静默时段，不带出来，下次保存时就清掉）。"""
        raw = storage.get_setting(f"account:{aid}", "overrides", {})
        if not isinstance(raw, dict):
            return {}
        return {s: {k: x for k, x in v.items() if f"{s}.{k}" not in _config.RETIRED_KEYS}
                for s, v in raw.items() if isinstance(v, dict)}

    def inherited(acct: dict[str, Any]) -> dict[str, Any]:
        """这个号沿用的设置（没有账号层）：有擁有者就是那个人在这个平台的设置。"""
        if acct["owner_id"] is not None:
            return storage.user_config(file_cfg, int(acct["owner_id"]), acct["platform"])
        return _config.effective_config(file_cfg, [])

    def account_settings_view(acct: dict[str, Any]) -> dict[str, Any]:
        """这个号的设置。effective 合并了负责人的个人设置；通知地址（带密钥）属于负责人个人、账号层也改不了，
        对谁都不给（负责人在自己的设置页看），只给 notify_configured 说明「通知走负责人的设置，已经填了」。"""
        aid = int(acct["id"])
        overrides = account_overrides(aid)
        effective = storage.effective_config(file_cfg, aid)
        persona = overrides.get("reply", {}).get("persona")
        view = {s: v for s, v in editable_view(effective).items() if s != "notify"}
        from .platforms.caps import PLATFORM_CAPS, sub_comment_rows_allowed
        page_based = bool(PLATFORM_CAPS.get(acct["platform"], {}).get("page_based", False))   # 页面据此决定给不给「页面同步」卡片
        sub_rows = sub_comment_rows_allowed(file_cfg, acct["platform"], aid)   # 抖音只有白名单里的号有；页面据此决定给不给「也回楼中楼里别人的回复」开关
        return {"effective": view, "overrides": overrides, "persona": effective["reply"]["persona"], "platform": acct["platform"], "page_based": page_based, "sub_rows": sub_rows,
                "persona_is_default": not (isinstance(persona, str) and persona.strip()),
                "notify_configured": bool(effective.get("notify", {}).get("webhook_url"))}

    @app.get("/api/accounts/{aid}/settings")
    def get_account_settings(aid: int, request: Request) -> dict[str, Any]:
        return account_settings_view(visible(me(request), aid))

    @app.put("/api/accounts/{aid}/settings")
    def put_account_settings(aid: int, request: Request, body: Any = Body(...)) -> dict[str, Any]:
        """{overrides?, persona?, reset?: ["区.键", ...]}。先恢复、再覆盖；合起来不一致（例如这个号的最短间隔
        大于沿用的最长间隔）就拒绝。切到「我确认后发」时，这个号排好的回复撤回等确认。"""
        acct = visible(me(request), aid)
        data = _obj(body)
        reset = data.get("reset") or []
        if not isinstance(reset, list):
            raise ActionError("恢复的设置格式不对")
        new = account_overrides(aid)
        wants_sub_rows = False                                  # 这次要不要把「也回楼中楼」设成开
        try:
            for key in reset:
                if isinstance(key, str) and key in _config.RETIRED_KEYS:
                    continue                                    # 旧页面恢复已去掉的设置：本来就清掉了
                if not isinstance(key, str) or key not in ACCOUNT_EDITABLE:
                    raise ValueError(f"不能单独设置：{key}")
                section, name = key.split(".", 1)
                new.get(section, {}).pop(name, None)
            if data.get("overrides") is not None:
                for section, values in validate_account_patch(data["overrides"]).items():
                    new.setdefault(section, {}).update(values)
                    if section == "sync" and values.get("reply_sub_comments") is True:
                        wants_sub_rows = True
            if data.get("persona") is not None:
                new.setdefault("reply", {})["persona"] = validate_persona(data["persona"])
            new = {s: v for s, v in new.items() if v}
            check_consistency(merge_config(inherited(acct), new))
        except ValueError as e:
            raise ActionError(str(e)) from None
        from .platforms.caps import sub_comment_rows_allowed
        if wants_sub_rows and not sub_comment_rows_allowed(
                file_cfg, acct["platform"], aid):
            raise ActionError("这个号还不能打开「也回楼中楼里别人的回复」")
        before = storage.effective_config(file_cfg, aid)["reply"]["mode"]
        storage.set_setting(f"account:{aid}", "overrides", new)
        refresh(aid)
        cfg = storage.effective_config(file_cfg, aid)
        after = cfg["reply"]["mode"]
        held = service.hold_all(view_of(aid)) if before != "review" and after == "review" else 0
        released = service.release_drafted(view_of(aid), cfg, now()) if before == "review" and after != "review" else 0
        return {**account_settings_view(acct), "held": held, "released": released}

    # ---- 这个号的规则、快捷回复、范例、试一试 ----

    def find_rule(store: Store, rule_id: int) -> dict[str, Any]:
        found = [r for r in store.rules() if r["id"] == rule_id]
        if not found:
            raise NotFound("这条规则不存在")
        return found[0]

    @app.get("/api/accounts/{aid}/rules")
    def account_rules(aid: int, request: Request) -> dict[str, Any]:
        return {"items": view_of(visible(me(request), aid)["id"]).rules()}

    def shared_guard(user: dict[str, Any], acct: dict[str, Any], shared: bool) -> None:
        """共用的规则和话术（负责人在这个平台的所有号共用）会影响运营人看不到的号：只有负责人和管理员能改。"""
        if shared and not can_manage(user, acct):
            raise Forbidden(SHARED_OWNER_ONLY)

    @app.post("/api/accounts/{aid}/rules")
    def account_add_rule(aid: int, request: Request, body: RuleBody) -> dict[str, Any]:
        viewer = me(request)
        acct = visible(viewer, aid)
        shared_guard(viewer, acct, body.shared)
        store = view_of(acct["id"])
        fields = clean_rule(body, partial=False)
        if len(store.rules()) >= MAX_RULES:
            raise ActionError(f"规则最多 {MAX_RULES} 条")
        return find_rule(store, store.rule_add(fields["keywords"], fields["answers"], fields["mode"],
                                               shared=body.shared))

    @app.put("/api/accounts/{aid}/rules/{rule_id}")
    def account_update_rule(aid: int, rule_id: int, request: Request, body: RuleBody) -> dict[str, Any]:
        viewer = me(request)
        acct = visible(viewer, aid)
        store = view_of(acct["id"])
        shared_guard(viewer, acct, find_rule(store, rule_id)["shared"])
        store.rule_update(rule_id, **clean_rule(body, partial=True))
        return find_rule(store, rule_id)

    @app.delete("/api/accounts/{aid}/rules/{rule_id}")
    def account_delete_rule(aid: int, rule_id: int, request: Request) -> dict[str, Any]:
        viewer = me(request)
        acct = visible(viewer, aid)
        store = view_of(acct["id"])
        shared_guard(viewer, acct, find_rule(store, rule_id)["shared"])
        if not store.rule_delete(rule_id):
            raise NotFound("这条规则不存在")
        return {"ok": True}

    @app.get("/api/accounts/{aid}/quick-replies")
    def account_quick_replies(aid: int, request: Request) -> dict[str, Any]:
        return {"items": view_of(visible(me(request), aid)["id"]).quick_replies()}

    @app.post("/api/accounts/{aid}/quick-replies")
    def account_add_quick(aid: int, request: Request, body: QuickBody) -> dict[str, Any]:
        viewer = me(request)
        acct = visible(viewer, aid)
        shared_guard(viewer, acct, body.shared)
        store = view_of(acct["id"])
        text = _quick_text(store, body)
        return {"id": store.quick_add(text, shared=body.shared), "text": text, "uses": 0, "shared": body.shared}

    @app.delete("/api/accounts/{aid}/quick-replies/{quick_id}")
    def account_delete_quick(aid: int, quick_id: int, request: Request) -> dict[str, Any]:
        viewer = me(request)
        acct = visible(viewer, aid)
        store = view_of(acct["id"])
        found = next((q for q in store.quick_replies() if q["id"] == quick_id), None)
        if found is None:
            raise NotFound("这条话术不存在")
        shared_guard(viewer, acct, found["shared"])
        if not store.quick_delete(quick_id):
            raise NotFound("这条话术不存在")
        return {"ok": True}

    @app.get("/api/accounts/{aid}/examples")
    def account_examples(aid: int, request: Request) -> dict[str, Any]:
        return {"items": view_of(visible(me(request), aid)["id"]).examples(100)}

    @app.delete("/api/accounts/{aid}/examples/{example_id}")
    def account_delete_example(aid: int, example_id: int, request: Request) -> dict[str, Any]:
        if not view_of(visible(me(request), aid)["id"]).example_delete(example_id):
            raise NotFound("这条范例不存在")
        return {"ok": True}

    def spend_ai(user: dict[str, Any]) -> None:
        """AI 试写、改写每人每小时最多 AI_PER_HOUR 次（两个接口合计）：注册的人多了，AI 费用不能没有上限。"""
        if not ai_quota.take(int(user["id"])):
            raise TooMany(AI_TOO_FAST)

    @app.post("/api/accounts/{aid}/try")
    def account_try(aid: int, request: Request, body: TryBody) -> dict[str, str]:
        viewer = me(request)
        acct = visible(viewer, aid)
        text, title = _try_input(body)
        spend_ai(viewer)
        return service.try_reply(view_of(acct["id"]), storage.effective_config(file_cfg, acct["id"]),
                                 manager.completer, text, title)

    # ---- 评论 ----

    def image_root() -> Path | None:
        """存评论图片的文件夹（cli 按项目文件夹算好的绝对路径）；没配好就当没有，不读当前文件夹。"""
        folder = str((file_cfg.get("comment_images") or {}).get("dir") or "")
        return Path(folder) if folder and Path(folder).is_absolute() else None

    def comment_out(request: Request, acct: dict[str, Any], store: Store, comment_id: str) -> dict[str, Any]:
        row = store.get_full(comment_id)
        if row is None:
            raise NotFound(NO_COMMENT)
        aid = int(acct["id"])
        data = _comment_detail(store, row, manager.completer, lambda: storage.effective_config(file_cfg, aid))
        data["account_nickname"] = acct["nickname"]
        data["can_check"] = _can_check(acct["platform"])
        raw = _raw_of(row)
        _with_images(data, raw, image_root(), aid)
        _with_ip(data, raw)
        _with_emotes(data, raw)
        return comment_view(me(request), data)

    @app.get("/api/accounts/{aid}/comment-image")
    def account_comment_image(aid: int, request: Request, cid: str = Query("", alias="id"), n: int = 0) -> Response:
        """评论（或楼中楼）里存下的第 n 张图。看得到这个号的人才给，和评论详情一样；文件不会变，浏览器缓存一周。"""
        acct = visible(me(request), aid)
        root = image_root()
        found = comment_images.find(root, int(acct["id"]), cid, n) if root is not None and cid else None
        if found is None:
            raise NotFound("没有这张图")
        path, media = found
        return Response(path.read_bytes(), media_type=media, headers={"Cache-Control": "private, max-age=604800"})

    def target(request: Request, aid: int) -> tuple[dict[str, Any], Store]:
        acct = visible(me(request), aid)
        return acct, view_of(acct["id"])

    @app.get("/api/comments")
    def comments(request: Request, tab: str = "todo", q: str = "", post: str = "", account: str = "all",
                 user: int | None = None, limit: int = MAX_LIST, offset: int = 0) -> dict[str, Any]:
        """offset>0（后面的页）不再数总数，total 是 null：前端沿用第一页的总数。"""
        ids = account_scope(me(request), account, user)
        offset = max(0, offset)
        try:
            rows = storage.list_comments(tab, q, limit=_list_limit(limit), post=post, account_id=ids, offset=offset)
            total = storage.count_comments(tab, q, post=post, account_id=ids) if offset == 0 else None
        except ValueError as e:
            raise ActionError(str(e)) from None
        names = nicknames()
        viewer = me(request)
        return {"items": [comment_view(viewer, {**comment_dict(r), "account_nickname": names.get(r["account_id"], "")})
                          for r in rows], "total": total}

    @app.post("/api/comments/batch")
    def batch(request: Request, body: Any = Body(...)) -> dict[str, int]:
        """ids＝[{account_id, comment_id}]。有任何一条的号看不到，整批 404、什么都不做。"""
        viewer = me(request)
        data = _obj(body)
        action, ids = data.get("action"), data.get("ids")
        if action not in ("approve", "skip", "hold"):
            raise ActionError("不支持这个批量操作")
        if not isinstance(ids, list):
            raise ActionError("请求内容格式不对")
        if len(ids) > MAX_BATCH:
            raise ActionError(f"一次最多选 {MAX_BATCH} 条")
        pairs: list[tuple[int, str]] = []
        for item in ids:
            aid = item.get("account_id") if isinstance(item, dict) else None
            cid = item.get("comment_id") if isinstance(item, dict) else None
            if isinstance(aid, bool) or not isinstance(aid, int) or not isinstance(cid, str) or not cid:
                raise ActionError("批量操作要给 [{account_id, comment_id}]")
            pairs.append((aid, cid))
        stores = {aid: view_of(visible(viewer, aid)["id"]) for aid in dict.fromkeys(a for a, _ in pairs)}
        at = now()
        done_in: dict[int, int] = {}
        for aid, cid in dict.fromkeys(pairs):
            if _batch_one(stores[aid], cid, action, at):
                done_in[aid] = done_in.get(aid, 0) + 1
        if action == "approve":
            for aid in done_in:
                wake(aid)
        done = sum(done_in.values())
        return {"done": done, "failed": len(pairs) - done}

    def wake(aid: int) -> None:
        """刚批准了回复：叫这个号的引擎下一次 tick 就查发送队列，不用等几秒（Engine.wake 只设标志，哪个线程都能调）。
        解绑的号没有引擎，跳过。"""
        try:
            manager.engine(aid).wake()
        except ActionError:
            pass

    @app.post("/api/accounts/{aid}/comments/approve-all")
    def account_approve_all(aid: int, request: Request) -> dict[str, Any]:
        acct, store = target(request, aid)
        count = service.approve_all(store, now())
        if count:
            wake(int(acct["id"]))
        return {"count": count}

    @app.get("/api/accounts/{aid}/comments/{comment_id:path}")
    def account_comment(aid: int, comment_id: str, request: Request) -> dict[str, Any]:
        acct, store = target(request, aid)
        return comment_out(request, acct, store, comment_id)

    @app.post("/api/accounts/{aid}/comments/{comment_id:path}/lead")
    def account_lead(aid: int, comment_id: str, request: Request, body: LeadBody) -> dict[str, Any]:
        acct, store = target(request, aid)
        _set_lead(store, comment_id, body)
        return comment_out(request, acct, store, comment_id)

    @app.post("/api/accounts/{aid}/comments/{comment_id:path}/ack")
    def account_ack(aid: int, comment_id: str, request: Request) -> dict[str, Any]:
        acct, store = target(request, aid)
        if not store.ack_followup(comment_id):
            raise ActionError(NO_COMMENT)
        return comment_out(request, acct, store, comment_id)

    @app.post("/api/accounts/{aid}/comments/{comment_id:path}/draft")
    def account_draft(aid: int, comment_id: str, request: Request, body: TextBody) -> dict[str, Any]:
        acct, store = target(request, aid)
        service.save_draft(store, comment_id, body.text)
        return comment_out(request, acct, store, comment_id)

    @app.post("/api/accounts/{aid}/comments/{comment_id:path}/hold")
    def account_hold(aid: int, comment_id: str, request: Request) -> dict[str, Any]:
        acct, store = target(request, aid)
        service.hold(store, comment_id)
        return comment_out(request, acct, store, comment_id)

    @app.post("/api/accounts/{aid}/comments/{comment_id:path}/skip")
    def account_skip(aid: int, comment_id: str, request: Request) -> dict[str, Any]:
        acct, store = target(request, aid)
        service.skip(store, comment_id)
        return comment_out(request, acct, store, comment_id)

    @app.post("/api/accounts/{aid}/comments/{comment_id:path}/mark-sent")
    def account_mark_sent(aid: int, comment_id: str, request: Request) -> dict[str, Any]:
        """人在平台上亲眼看到了这条回复：标成已回复。只改库，不碰平台、不进 engine。"""
        acct, store = target(request, aid)
        service.mark_sent(store, comment_id, now())
        return comment_out(request, acct, store, comment_id)

    @app.post("/api/accounts/{aid}/comments/{comment_id:path}/send")
    def account_send(aid: int, comment_id: str, request: Request, body: TextBody) -> dict[str, Any]:
        acct = visible(me(request), aid)
        engine = engine_of(acct)
        _check_confirm_kind(engine.store, comment_id, body)
        engine.send_manual(comment_id, body.text, confirm=_confirm_arg(body), confirm_replied=body.confirm_replied)
        return comment_out(request, acct, engine.store, comment_id)

    @app.post("/api/accounts/{aid}/comments/{comment_id:path}/regenerate")
    def account_regenerate(aid: int, comment_id: str, request: Request, body: RegenBody) -> dict[str, Any]:
        viewer = me(request)
        acct = visible(viewer, aid)
        engine = engine_of(acct)
        spend_ai(viewer)
        engine.regenerate(comment_id, body.instruction)
        return comment_out(request, acct, engine.store, comment_id)

    # ---- 跨账号的统计、作品、事件、导出 ----

    @app.get("/api/stats")
    def stats(request: Request, days: int = 14, account: str = "all", user: int | None = None) -> dict[str, Any]:
        return storage.stats(now(), days, account_id=account_scope(me(request), account, user))

    @app.get("/api/posts")
    def posts(request: Request, account: str = "all", user: int | None = None) -> dict[str, Any]:
        """只列还绑着的号的作品：解绑的号不再同步，它的作品留着只会和新绑的号混在一起（换绑视频号后
        旧号的作品还列着）。「全部」的范围已经不含解绑的号（scope_of）；这里再挡一次直接给 account=<解绑的号>。
        重新绑回同一个号，作品就回来。"""
        accounts = storage.list_accounts(include_unbound=True)
        names = {int(a["id"]): a["nickname"] for a in accounts}
        gone = {int(a["id"]) for a in accounts if a["status"] == "unbound"}
        rows = storage.posts(account_scope(me(request), account, user))
        return {"items": [{**p, "account_nickname": names.get(p["account_id"], "")}
                          for p in rows if p["account_id"] not in gone]}

    def events_with_system(limit: int, keep: set[int]) -> list[dict[str, Any]]:
        """管理员看「全部」的记录：还绑着的号的事件＋没有账号的系统事件，最新的 limit 条。账号清单查不出
        account_id 为 NULL 的行，所以全部取出来再去掉解绑的号；去掉后不够 limit 条就多取一些再来（最多 2 万条）。"""
        n = limit * 2
        while True:
            rows = storage.events(n)
            out = [e for e in rows if e["account_id"] is None or int(e["account_id"]) in keep]
            if len(out) >= limit or len(rows) < n or n >= 20000:
                return out[:limit]
            n = min(n * 4, 20000)

    @app.get("/api/events")
    def events(request: Request, limit: int = 100, account: str = "all", user: int | None = None) -> dict[str, Any]:
        """没有账号的系统事件只有管理员看「全部」时才有（member 的范围是自己号的清单）。解绑的号的事件不列。"""
        viewer = me(request)
        names = nicknames()
        lim = max(1, min(limit, 500))
        scope = account_scope(viewer, account, user)
        if is_admin(viewer) and user is None and parse_account(account) is None:
            rows = events_with_system(lim, set(scope))
        else:
            rows = storage.events(lim, account_id=scope)
        return {"items": [{**e, "message": shown(viewer, e["message"]),
                           "account_nickname": names.get(e["account_id"], "") if e["account_id"] else ""}
                          for e in rows]}

    @app.get("/api/export.csv")
    def export(request: Request, scope: str = "all", account: str = "all", user: int | None = None) -> Response:
        leads = scope == "leads"
        rows = storage.list_comments("leads" if leads else "all", limit=100_000,
                                     account_id=account_scope(me(request), account, user))
        return _csv(rows, leads, accounts=nicknames())

    # ---- 我的设置与人设 ----

    def user_settings_view(user: dict[str, Any]) -> dict[str, Any]:
        """AI 服务的地址只给管理员看（常常是内网或自建服务器的 IP）。"""
        cfg = storage.user_config(file_cfg, int(user["id"]))
        ai = cfg["ai"]
        info = {"provider": ai["provider"], "model": ai["model"], "configured": manager.completer is not None}
        if is_admin(user):
            info["base_url"] = ai.get("base_url", "")
        return {"settings": editable_view(cfg), "ai": info}

    @app.get("/api/settings")
    def get_settings(request: Request) -> dict[str, Any]:
        return user_settings_view(me(request))

    @app.put("/api/settings")
    def put_settings(request: Request, patch: Any = Body(...)) -> dict[str, Any]:
        """改的是这个人的默认设置（user:<uid>）。reply.persona 丢掉：人设只走 /api/personas。
        held＝这个人的号因为切到「我确认后发」被撤回等确认的回复数。"""
        viewer = me(request)
        uid = int(viewer["id"])
        if isinstance(patch, dict) and isinstance(patch.get("reply"), dict) and "persona" in patch["reply"]:
            patch = {**patch, "reply": {k: v for k, v in patch["reply"].items() if k != "persona"}}
        scope = f"user:{uid}"
        try:
            clean = validate_user_patch(patch, admin=is_admin(viewer))
            current = storage.get_setting(scope, "overrides", {})
            current = {s: {k: v for k, v in vals.items()
                           if not (s == "reply" and k == "persona") and f"{s}.{k}" not in _config.RETIRED_KEYS}
                       for s, vals in current.items() if isinstance(vals, dict)} if isinstance(current, dict) else {}
            overrides = {s: v for s, v in merge_config(current, clean).items() if v}
            platform_layer = storage.get_setting(f"{scope}:platform:channels", "overrides", {})
            check_consistency(_config.effective_config(
                file_cfg, [overrides, platform_layer if isinstance(platform_layer, dict) else {}]))
        except ValueError as e:
            raise ActionError(str(e)) from None
        mine = [int(a["id"]) for a in storage.list_accounts(owner_id=uid)]
        before = {aid: storage.effective_config(file_cfg, aid)["reply"]["mode"] for aid in mine}
        storage.set_setting(scope, "overrides", overrides)
        if "mode" in clean.get("reply", {}):
            follow_default_mode(uid, clean["reply"]["mode"])
        refresh(None)
        held, released = mode_followups(before)
        return {**user_settings_view(viewer), "held": held, "released": released}

    def follow_default_mode(uid: int, mode: str) -> None:
        """平台级默认回复方式（抖音默认「我确认后发」）排在使用者的通用默认之上，光改 user:<uid> 盖不过它：
        改通用默认的回复方式时，这个人在这些平台的作用域（user:<uid>:platform:<p>）里也写上同一个回复方式，
        名下这些平台跟着默认走的号才会一起变。平台作用域里已经写着回复方式的平台也一起改。"""
        for platform in PLATFORMS:
            scope = f"user:{uid}:platform:{platform}"
            over = storage.get_setting(scope, "overrides", {})
            over = dict(over) if isinstance(over, dict) else {}
            reply = over.get("reply") if isinstance(over.get("reply"), dict) else {}
            if platform not in _config.PLATFORM_DEFAULT_MODE and "mode" not in reply:
                continue
            over["reply"] = {**reply, "mode": mode}
            storage.set_setting(scope, "overrides", over)

    def mode_followups(before: dict[int, str]) -> tuple[int, int]:
        """回复方式改完之后：切到「我确认后发」的号把排好的撤回等确认；离开「我确认后发」的号把待确认的 AI 拟稿
        排进发送队列。before 是 {号: 改之前的回复方式}。返回 (撤回几条, 排进队列几条)。"""
        held = released = 0
        for aid, old in before.items():
            cfg = storage.effective_config(file_cfg, aid)
            new = cfg["reply"]["mode"]
            if old != "review" and new == "review":
                held += service.hold_all(view_of(aid))
            elif old == "review" and new != "review":
                released += service.release_drafted(view_of(aid), cfg, now())
        return held, released

    @app.post("/api/mode")
    def switch_mode(request: Request, body: Any = Body(...)) -> dict[str, Any]:
        """顶栏「全部账号」时的回复方式总开关（「改法 A」）：{mode, dry_run?}。
        这个人的默认回复方式改成 mode，他名下每个号单独设的回复方式清掉（号的其他单独设置不动），于是全部跟着走；
        抖音这类有平台默认回复方式的平台，这个人的平台作用域也写上 mode（follow_default_mode），不然盖不过平台默认。
        之后照 mode_followups 撤回或放出。dry_run 只返回会变的号（id、昵称、平台、从什么改成什么）和会放出、撤回的条数，
        什么都不改（顶栏弹框用）。别人的号不动，管理员也一样。"""
        viewer = me(request)
        uid = int(viewer["id"])
        data = _obj(body)
        try:
            clean = validate_user_patch({"reply": {"mode": data.get("mode")}}, admin=is_admin(viewer))
        except ValueError as e:
            raise ActionError(str(e)) from None
        mode = clean["reply"]["mode"]
        mine = storage.list_accounts(owner_id=uid)
        before: dict[int, str] = {}
        changes: list[dict[str, Any]] = []
        release = hold = 0
        for acct in mine:
            aid = int(acct["id"])
            cfg = storage.effective_config(file_cfg, aid)
            before[aid] = old = cfg["reply"]["mode"]
            if old == mode:
                continue
            changes.append({"id": aid, "nickname": acct["nickname"], "platform": acct["platform"], "from": old, "to": mode})
            if old == "review":
                release += service.release_drafted(view_of(aid), merge_config(cfg, clean), now(), dry_run=True)
            elif mode == "review":
                hold += len(view_of(aid).by_status("approved"))
        if data.get("dry_run"):
            return {"mode": mode, "changes": changes, "release": release, "hold": hold}
        scope = f"user:{uid}"
        current = storage.get_setting(scope, "overrides", {})
        storage.set_setting(scope, "overrides", merge_config(current if isinstance(current, dict) else {}, clean))
        follow_default_mode(uid, mode)
        for aid in before:
            over = account_overrides(aid)
            if "mode" in over.get("reply", {}):
                over["reply"].pop("mode")
                storage.set_setting(f"account:{aid}", "overrides", {s: v for s, v in over.items() if v})
        refresh(None)
        held, released = mode_followups(before)
        # 只数真的变过去的号（提示里的「N 个号切到…」要和卡片上看到的一样）
        changed = sum(1 for c in changes if storage.effective_config(file_cfg, c["id"])["reply"]["mode"] == mode)
        return {"mode": mode, "changed": changed, "held": held, "released": released}

    def personas_view(uid: int) -> dict[str, Any]:
        out = {}
        for code in PERSONA_PLATFORMS:
            stored = storage.get_setting(f"user:{uid}:platform:{code}", "persona")
            out[code] = {"persona": storage.user_config(file_cfg, uid, code)["reply"]["persona"],
                         "is_default": not (isinstance(stored, str) and stored.strip())}
        return out

    @app.get("/api/personas")
    def get_personas(request: Request) -> dict[str, Any]:
        return personas_view(int(me(request)["id"]))

    @app.put("/api/personas")
    def put_personas(request: Request, body: Any = Body(...)) -> dict[str, Any]:
        """{platform, persona} 或 {platform, reset: true}：这个人在这个平台的人设。"""
        uid = int(me(request)["id"])
        data = _obj(body)
        platform = data.get("platform")
        if not isinstance(platform, str) or platform not in PERSONA_PLATFORMS:
            raise ActionError(UNKNOWN_PLATFORM)
        scope = f"user:{uid}:platform:{platform}"
        if data.get("reset") is True:
            storage.set_setting(scope, "persona", None)
        else:
            try:
                storage.set_setting(scope, "persona", validate_persona(data.get("persona")))
            except ValueError as e:
                raise ActionError(str(e)) from None
        refresh(None)
        return personas_view(uid)

    @app.post("/api/notify/test")
    def notify_test(request: Request) -> dict[str, Any]:
        """发一条测试通知。结果只说成功或失败（有回应时带 HTTP 状态码）：不回传错误内容和网址，
        免得被拿来探测服务器连得到哪些地址。"""
        uid = int(me(request)["id"])
        url = storage.user_config(file_cfg, uid)["notify"]["webhook_url"]
        if not url:
            raise ActionError("还没有填通知地址")
        try:
            notify.send_webhook(url, "CraneTalk：这是一条测试通知。")
        except Exception as e:
            status = getattr(e, "status", None)
            log.warning("测试通知发送失败（使用者 %s，%s）", uid, type(e).__name__)
            raise ActionError(NOTIFY_FAILED + (f"（HTTP {status}）" if isinstance(status, int) else "")) from None
        return {"ok": True, "message": "发送成功"}

    blogger_web.install_routes(app, service=blogger_service, me=me, is_admin=is_admin,
                               pair_quota=Quota(HELPER_PAIRS_PER_HOUR, 3600, manager.clock), peer=peer,
                               downloads_dir=Path(file_cfg["downloads"]["dir"]),
                               wechat_mirror=WechatMirror.from_config(file_cfg["downloads"]),
                               account_of=storage.get_account)
    _ui_routes(app)
    return app
