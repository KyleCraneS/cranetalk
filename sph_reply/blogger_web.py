"""评论博主的接口。

- 网页接口（cookie 登录，由 web.py 的 guard 把关）：成员只看自己的（owner_id），管理员看全部、也能代成员操作
  （和账号接口一样：管理员或负责人）；管理员代操作时传给业务层的是资源所属人的 id。看不到的一律 404。
- 小助手接口 /api/helper/*（Bearer 令牌）：guard 已经验好令牌，放在 request.state.helper；这里的路由
  不读 cookie、不看 request.state.user。/api/helper/pair 不鉴权，每个来源地址每小时 20 次。
- 小助手上报的内容用 pydantic 限长：标识类字段超长直接拒绝（400），文案类超长截断，时间戳是毫秒就除以 1000。
- 例外：/api/helper/material（素材上传）自己校验请求体，不过回 422；解码后超过 8 MB 回 413；迟到回 409。
  它的请求体上限是 12 MB（web.py 的 BodyLimit 只对这一条带 Bearer 的路径放宽）。
"""
from __future__ import annotations

import base64
import binascii
from pathlib import Path as FsPath
from typing import Annotated, Any, Callable, Literal
from urllib.parse import quote

from fastapi import FastAPI, Path, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, BeforeValidator, Field, ValidationError, field_validator
from starlette.concurrency import run_in_threadpool

from . import generator
from .blogger_service import (BACKLOG_ALL, FOLLOW_HOURS_MAX, MAX_SCAN_MINUTES, MIN_SCAN_MINUTES, BACKLOG_DEFAULT, BACKLOG_MAX, MATERIAL_LATE, MATERIAL_MAX_BYTES,
                              LIMIT_MAX, MATERIAL_MAX_FRAMES, MAX_BLOGGERS_PER_HELPER, ONLINE_SECONDS, REPLY_ALL, RISK, SCAN_ALL,
                              SEND_NOW_GAP, BloggerService, MaterialLate, NotYours, SERVER_PLATFORMS, is_server_kind)
from .blogger_store import MOVE_TAKEN
from .captcha_desk import NOT_PAUSED, CaptchaDesk, DeskError
from .db import DatabaseError
from .download_mirror import WechatMirror
from .downloads import latest_helper_version, load_manifest, public_items
from .limiter import Quota
from .service import UNCONFIRMED, ActionError, NeedsConfirm

NO_HELPER = "找不到这台电脑"
NO_CAPTCHA_SHOT = "这台执行者最近没有留下验证截图（恢复后或平台重启后会清掉）"
NO_BLOGGER = "找不到这个博主"
NO_COMMENT = "这条评论不存在"
DELETED_BLOGGER = "已删除的博主"
NAME_PENDING = "正在读取博主名字…"        # 抖音博主添加后，执行者读到主页之前还没有名字
NOT_FOUND = "找不到这个对象"
NO_DOWNLOAD = "暂未提供，请联系管理员"
PAIR_FIRST = "这台电脑还没配对完成"
OFFLINE = "这台电脑的小助手不在线"
PAIR_TOO_FAST = "配对太频繁，请稍后再试"
RETRY_CONFIRM = "上次发送的结果还没确认，微信那边可能已经有这条评论。确认没发出再重发"
RETRY_RISK_CONFIRM = "这条评论报了风控，微信那边可能已经有这条评论，确认没发出再重发"
STATUSES = ("pending", "drafted", "approved", "sending", "sent", "failed", "skipped", "flagged")
SKIPPABLE = ("pending", "drafted", "flagged", "approved")
MAX_ID = 2 ** 62                    # 数据库整数装不下的 id 在入口就挡掉（否则会变成 500）
MAX_INSTRUCTION = 300
DESC_PREVIEW = 120
JPEG_MAGIC = b"\xff\xd8\xff"
BAD_MATERIAL = "素材格式不对"
MATERIAL_TOO_LARGE = f"素材太大：截图和音频合计最多 {MATERIAL_MAX_BYTES // 1024 // 1024} MB"
ONLY_COMMENT_FIRST_PHASE = "抖音、B站、快手、小红书和小黑盒第一期只发一级评论，回复比例只能是 0"
# 评论博主页顶部的平台分页（视频号｜抖音｜哔哩哔哩）：总览和评论列表的 platform 参数只认这几个，空＝全部
PAGE_PLATFORMS = ("wechat", "douyin", "bilibili", "kuaishou", "xiaohongshu", "heybox")
BAD_PLATFORM = "平台不对"
PLATFORM_MISMATCH = "这个博主的平台和所选的电脑／服务器执行者对不上：视频号博主选电脑小助手，抖音博主选抖音服务器执行者，B站博主选B站服务器执行者，快手博主选快手服务器执行者，小红书博主选小红书服务器执行者，小黑盒博主选小黑盒服务器执行者"
ACCOUNT_LABEL = {"douyin": "抖音号", "bilibili": "B站号", "kuaishou": "快手号", "xiaohongshu": "小红书号", "heybox": "小黑盒号"}       # 服务器执行者的账号平台 → 提示里的叫法
NO_ACCOUNT = "没有这个抖音号"
BAD_PER_VIDEO = "「每个视频最多几条」要填 1 以上的整数"
ONLY_ONE_PER_VIDEO = "第一期每个视频只能发 1 条一级评论；要放开请联系管理员另行升级"
BAD_SHARE = "「回复别人评论的比例」要填 0 到 100 的整数"
BAD_THRESHOLD = "「评论超过几条」要填 0 或更大的整数"
BAD_PEOPLE = "「每个视频回复几个人」至少填 1"
BAD_GAP = "「同一个视频两条回复的间隔」要填 0 或更大的整数"
SHARE_ALL_FAILED = ("已改成只回复别人的评论，但没发的评论没能改回重写（数据库出错）：已写好的一级评论不会发出。"
                    "请稍后把比例改低再改回 100 重试")
BAD_SCAN = "「看主页间隔」要填 15 到 1440 的整数"
BAD_FOLLOW = f"「新视频跟进时长」要填 0 到 {FOLLOW_HOURS_MAX} 的整数"
BAD_BACKLOG =f"「主页上已有的视频」要填 1 到 {BACKLOG_MAX} 条，或者选「全部」"


class TooFast(Exception):
    """配对太频繁（429）。"""


class BadMaterial(ValueError):
    """素材解码或格式检查不过（422）。"""


class MaterialTooLarge(Exception):
    """素材解码后合计超过 8 MB（413）。"""


class DragBody(BaseModel):
    """人工过验证的一次拖动：[{x, y, t}]，画面 CSS 坐标、毫秒；细的检查在 captcha_desk.check_points。"""
    points: list[Any] = Field(default_factory=list, max_length=400)
    page: str | None = Field(default=None, max_length=300)    # 拖的那张画面的页面标识（captcha-live 给的 page）


class Conflict(Exception):
    """评论的状态已经变了，这一步做不了（409），消息直接给使用者看。"""


def _left(seconds: int) -> str:
    """剩余时间的说法：「3 小时 2 分钟」「5 分钟」，不足 1 分钟也说「1 分钟」。"""
    hours, minutes = divmod(max(1, int(seconds) // 60), 60)
    if not hours:
        return f"{minutes} 分钟"
    return f"{hours} 小时 {minutes} 分钟" if minutes else f"{hours} 小时"


def _cut(n: int) -> Callable[[Any], Any]:
    def cut(value: Any) -> Any:
        return value[:n] if isinstance(value, str) else value
    return cut


def Text(n: int) -> Any:
    """字符串，超过 n 个字就截断。"""
    return Annotated[str, BeforeValidator(_cut(n))]


Id = Annotated[int, Path(ge=1, le=MAX_ID)]
BigId = Annotated[int, Field(ge=0, le=MAX_ID)]
Count = Annotated[int, Field(ge=-MAX_ID, le=MAX_ID)]


# ---- 小助手上报 ----

class PairBody(BaseModel):
    code: str = Field(default="", max_length=64)
    device_name: Text(60) = ""
    version: Text(32) = ""


class BeatBody(BaseModel):
    wx_nickname: Text(60) = ""
    wx_username: Text(100) = ""
    version: Text(32) = ""
    page_ready: bool = False
    wechat_running: bool = False
    wechat_version: Text(40) = ""
    self_username: Text(191) = ""
    cert_trusted: bool | None = None
    comment_ready: bool | None = None
    install_dir: Text(260) = ""          # 小助手放在哪个文件夹；旧小助手不报，空值不盖掉旧值


class VideoBody(BaseModel):
    object_id: str = Field(min_length=1, max_length=191)
    nonce_id: str = Field(default="", max_length=191)
    description: Text(2000) = ""
    published_at: float = Field(default=0, allow_inf_nan=False)
    comment_count: Count = 0
    like_count: Count = 0

    @field_validator("published_at")
    @classmethod
    def seconds(cls, v: float) -> int:
        if v > 10 ** 12:                    # 毫秒
            v = v / 1000
        return int(min(max(v, 0), 4_000_000_000))

    @field_validator("comment_count", "like_count")
    @classmethod
    def non_negative(cls, v: int) -> int:
        return max(0, min(v, 10 ** 9))


class ScanBody(BaseModel):
    """看主页的结果。视频按主页顺序（新的在前），最多 1000 条（按 max_videos 往后翻页）；reached_end 是主页翻到底了，
    旧小助手不报（None：backlog 只按「补够」记）。"""
    blogger_id: BigId
    ok: bool = True
    videos: list[VideoBody] = Field(default_factory=list, max_length=SCAN_ALL)
    error: Text(300) = ""
    risk: bool = False
    reached_end: bool | None = None


class CommentBody(BaseModel):
    comment_id: BigId
    outcome: str = Field(max_length=30)
    detail: Text(300) = ""


class AccountBody(BaseModel):
    username: str = Field(default="", max_length=191)
    nickname: Text(100) = ""


class SearchResultBody(BaseModel):
    search_id: str = Field(max_length=64)
    accounts: list[AccountBody] = Field(default_factory=list, max_length=30)
    error: Text(300) = ""


class NextBody(BaseModel):
    """领任务时可选的能力声明，例如 {"caps": ["material"]}。旧小助手不带体（或带 {}）。"""
    caps: list[Annotated[str, Field(max_length=20)]] = Field(default_factory=list, max_length=8)


class HotCommentBody(BaseModel):
    """一条热评：只收文字和点赞数。多带的字段（用户名、昵称、头像）直接丢掉，不进业务层。"""
    content: Text(100) = ""
    like_count: int = Field(default=0, ge=0, le=MAX_ID)


class MaterialBody(BaseModel):
    """小助手交回的素材（base64）。图片作品时 frames 是作品里的图片，同样是 JPEG。"""
    video_id: int = Field(ge=1, le=MAX_ID)
    ok: bool = True
    kind: Literal["video", "images"] = "video"
    frames: list[str] = Field(default_factory=list, max_length=MATERIAL_MAX_FRAMES)
    audio: str = ""
    audio_format: Literal["", "m4a"] = ""
    duration: int = Field(default=0, ge=0, le=10 ** 9)
    comments: list[HotCommentBody] = Field(default_factory=list, max_length=20)
    music: Text(100) = ""                   # 「歌名 — 歌手」
    used: list[Literal["frames", "images", "music", "cover", "audio", "comments"]] = Field(
        default_factory=list, max_length=12)
    note: Text(200) = ""
    # 回复候选（h11 起）：这里只收下，不逐条校验（坏的一条不该让整份素材 422）；业务层 clean_reply_candidates 截断
    reply_candidates: list[Any] = Field(default_factory=list)


def _b64(text: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise BadMaterial("素材不是有效的 base64") from None


def decode_material(body: MaterialBody) -> tuple[list[bytes], bytes]:
    """解码截图和音频并核对格式：截图要以 FF D8 FF 开头（JPEG），音频第 4–8 字节要是 ftyp（m4a）。
    格式不对抛 BadMaterial（422）；解码后合计超过 8 MB 抛 MaterialTooLarge（413）。"""
    frames = [_b64(s) for s in body.frames]
    if any(not f.startswith(JPEG_MAGIC) for f in frames):
        raise BadMaterial("截图不是 JPEG")
    audio = _b64(body.audio) if body.audio else b""
    if audio and (body.audio_format != "m4a" or audio[4:8] != b"ftyp"):
        raise BadMaterial("音频不是 m4a")
    if sum(map(len, frames)) + len(audio) > MATERIAL_MAX_BYTES:
        raise MaterialTooLarge(MATERIAL_TOO_LARGE)
    return frames, audio


# ---- 网页 ----

class HelperNew(BaseModel):
    name: Text(60) = ""


class HelperPatch(BaseModel):
    """没有静默时段：旧页面还带着 quiet_start / quiet_end 也不收（多余的字段直接丢掉，库里的列不改）。"""
    per_day: Count | None = None
    per_hour: Count | None = None
    gap_min_sec: Count | None = None
    gap_max_sec: Count | None = None
    ai_per_hour: Count | None = None            # 这台电脑每小时最多 AI 次数
    material_per_hour: Count | None = None      # 这台电脑每小时最多读视频个数


class AutoBody(BaseModel):
    enabled: bool


class SearchBody(BaseModel):
    helper_id: BigId
    query: Text(60) = ""


class BilibiliTuningPatch(BaseModel):
    """B站博主的可调参数：值的检查在 store.set_tuning（bool 不算数字等），多余的键直接丢掉。"""
    check_public: Any = None
    readback_times: Any = None
    page_gap_min: Any = None
    page_gap_max: Any = None
    max_scan_pages: Any = None


class BloggerNew(BaseModel):
    helper_id: BigId
    finder_username: str = Field(default="", max_length=191)      # 抖音、B站博主改填 url
    nickname: Text(100) = ""
    auto_send: bool = False             # 新博主默认要人确认再发（真机反馈），想自动发可以传 true
    backlog: Count = BACKLOG_DEFAULT    # 主页上已有的视频评论最近几条：1–500，-1 是全部
    platform: str = Field(default="wechat", max_length=16)      # wechat｜douyin｜bilibili（抖音、B站要填 url，电脑要选对应平台的服务器执行者）
    url: str = Field(default="", max_length=500)                # 抖音博主主页网址／B站博主空间网址


class ServerHelperNew(BaseModel):
    """给一个已登录的账号建服务器执行者（kind 默认 server_douyin，B站是 server_bilibili；别的平台以后在 SERVER_PLATFORMS 加一行）。"""
    kind: str = Field(default="server_douyin", max_length=20)
    account_id: BigId
    name: Text(60) = ""


class BloggerPatch(BaseModel):
    instruction: str | None = Field(default=None, max_length=5000)
    auto_send: bool | None = None
    enabled: bool | None = None
    helper_id: BigId | None = None
    backlog: Count | None = None
    skip_commented: bool | None = None          # 跳过已评论
    reply_share: int | float | str | bool | None = None              # 回复别人评论的比例 0–100（100＝只回复）
    reply_threshold: int | float | str | bool | None = None          # 评论超过几条才回复
    reply_people: int | float | str | bool | None = None             # 每个视频回复几个人
    reply_gap_minutes: int | float | str | bool | None = None        # 同一视频两条回复至少隔几分钟
    comments_per_video: int | float | str | bool | None = None        # 每个视频最多几条一级评论（第一期只能是 1）
    scan_minutes: int | float | str | bool | None = None             # 这个博主多少分钟看一次主页（不填用平台设置）
    follow_hours: int | float | str | bool | None = None             # 新视频发布后跟进几小时（0＝不跟进）


def _check_reply(value: Any, low: int, high: int, message: str) -> int | None:
    """回复参数的范围检查：bool 不算整数；超出范围报对应文案。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ActionError(message)
    return int(value)


def _check_backlog(n: int) -> int:
    if n != BACKLOG_ALL and not 1 <= n <= BACKLOG_MAX:
        raise ActionError(BAD_BACKLOG)
    return int(n)


class ApproveBody(BaseModel):
    content: str | None = Field(default=None, max_length=5000)


class RetryBody(BaseModel):
    confirm: bool = False


class RetryAllBody(BaseModel):
    """「全部重发」：dry_run 只数不改（页面先问一遍，弹确认框用）。"""
    dry_run: bool = False
    platform: str = Field(default="", max_length=16)       # 评论博主页的平台分页：只重发这个平台的；空＝全部


class SendNowBody(BaseModel):
    """「全部立即发送」：给了 ids 就只标这些（页面只传现在发得了的）；不给是范围内全部。"""
    ids: list[Annotated[int, Field(ge=1, le=MAX_ID)]] | None = Field(default=None, max_length=500)


def _helper_platform(h: dict[str, Any]) -> str:
    """这台电脑／执行者对应的博主平台：电脑小助手是 wechat，服务器执行者按 SERVER_PLATFORMS 表。"""
    kind = h.get("exec_kind") or "wechat_pc"
    return SERVER_PLATFORMS[kind][0] if is_server_kind(kind) else "wechat"


def install_routes(app: FastAPI, *, service: BloggerService, me: Callable[[Request], dict[str, Any]],
                   is_admin: Callable[[dict[str, Any]], bool], pair_quota: Quota,
                   peer: Callable[[Request], str], downloads_dir: FsPath | None = None,
                   wechat_mirror: WechatMirror | None = None,
                   account_of: Callable[[int], dict[str, Any] | None] = lambda aid: None) -> None:
    store = service.store
    desk = CaptchaDesk(service)

    @app.exception_handler(NotYours)
    async def on_not_yours(request: Request, exc: NotYours) -> JSONResponse:
        return JSONResponse({"error": str(exc) or NOT_FOUND}, status_code=404)

    @app.exception_handler(TooFast)
    async def on_too_fast(request: Request, exc: TooFast) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=429)

    @app.exception_handler(MaterialLate)
    async def on_material_late(request: Request, exc: MaterialLate) -> JSONResponse:
        return JSONResponse({"error": str(exc) or MATERIAL_LATE}, status_code=409)

    @app.exception_handler(Conflict)
    async def on_conflict(request: Request, exc: Conflict) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=409)

    # ---- 谁看得到什么 ----

    def scope(user: dict[str, Any]) -> int | None:
        """列表的范围：管理员看全部（None），成员只看自己的。"""
        return None if is_admin(user) else int(user["id"])

    def allowed(user: dict[str, Any], owner_id: Any) -> bool:
        return is_admin(user) or int(owner_id) == int(user["id"])

    def need(found: Any, user: dict[str, Any], message: str) -> dict[str, Any]:
        if found is None or not allowed(user, found["owner_id"]):
            raise NotYours(message)
        return found

    def helper_of(user: dict[str, Any], hid: int) -> dict[str, Any]:
        h = store.get_helper(hid)
        if h is not None and h["status"] == "revoked":
            h = None
        return need(h, user, NO_HELPER)

    def blogger_of(user: dict[str, Any], bid: int) -> dict[str, Any]:
        return need(store.get_blogger(bid), user, NO_BLOGGER)

    def comment_of(user: dict[str, Any], cid: int) -> dict[str, Any]:
        return need(store.get_comment(cid), user, NO_COMMENT)

    # ---- 总览 ----

    def helper_view(h: dict[str, Any], now: int, sent: dict[int, int]) -> dict[str, Any]:
        kind = h.get("exec_kind") or "wechat_pc"
        extra = {"bilibili_tuning": store.get_tuning(int(h["id"]))} if kind == "server_bilibili" else {}
        return {**extra, "id": h["id"], "owner_id": h["owner_id"], "name": h["name"], "status": h["status"],
                "online": h["status"] == "active" and now - int(h["last_seen_at"]) <= ONLINE_SECONDS,
                "wx_nickname": h["wx_nickname"], "version": h["version"], "page_ready": bool(h["page_ready"]),
                "sent_24h": sent.get(int(h["id"]), 0), "limits": service.limits(h),
                "paused_until": int(h["paused_until"]), "pause_reason": h["pause_reason"],
                "last_seen_at": int(h["last_seen_at"]), "auto_enabled": bool(h["auto_enabled"]),
                "readiness": service.readiness(h),
                "material_cap": bool(h.get("material_cap") or 0),     # 会不会收集素材（界面据此提示更新）
                "install_dir": h.get("install_dir") or "",                     # 小助手在哪个文件夹；没报过为空
                "kind": h.get("exec_kind") or "wechat_pc", "account_id": int(h.get("account_id") or 0),
                "captcha_proof": service.captcha_proof_view(int(h["id"]))}      # 最近一次弹验证的证据（没有是 null）

    def page_platform(platform: str) -> str | None:
        if platform and platform not in PAGE_PLATFORMS:
            raise ActionError(BAD_PLATFORM)
        return platform or None

    @app.get("/api/bloggers/overview")
    def overview(request: Request, platform: str = "") -> dict[str, Any]:
        """platform（wechat｜douyin｜bilibili）给了：counts、progress、下次看主页只算这个平台；电脑和博主照旧全给（页面自己按平台分）。"""
        pf = page_platform(platform)
        user = me(request)
        owner = scope(user)
        now = service._now()
        sent = store.sent_counts(owner, now - 86400)
        every = store.list_helpers(owner)
        helpers = [h for h in every if h["status"] == "active" or int(h["pair_expires_at"]) >= now]
        counts = store.comment_counts(owner, pf)
        bloggers = store.list_bloggers(owner)
        manifest = load_manifest(downloads_dir)
        versions = {int(h["id"]): h["version"] for h in every}          # 博主负责的电脑的小助手版本（reply_hint 用）
        # 处理中的进度（一条分组 SQL），连同最早的下次看主页时间：只算没暂停、电脑在线且总开关开着的博主（这些电脑
        # 才会来看）。0 是从没看过，算已到时间；一个都没有是 None，页面不显示时间（M-9）
        visiting = {int(h["id"]) for h in every if h["status"] == "active" and h["auto_enabled"]
                    and now - int(h["last_seen_at"]) <= ONLINE_SECONDS}
        scans = [int(b["next_scan_at"]) for b in bloggers if b["enabled"] and int(b["helper_id"]) in visiting
                 and (pf is None or (b.get("platform") or "wechat") == pf)]
        progress = {**service.progress(owner, every, pf), "next_scan_at": min(scans) if scans else None}
        return {
            "onboarding": service.onboarding(int(user["id"]), latest_helper_version(manifest)),
            "downloads": public_items(manifest),
            "helpers": [helper_view(h, now, sent) for h in helpers],
            "bloggers": [{"id": b["id"], "owner_id": b["owner_id"], "helper_id": b["helper_id"],
                          "platform": b.get("platform") or "wechat",
                          "finder_username": b["finder_username"], "nickname": b["nickname"],
                          "instruction": b["instruction"], "auto_send": bool(b["auto_send"]),
                          "enabled": bool(b["enabled"]), "last_scan_at": int(b["last_scan_at"]),
                          "last_error": b["last_error"], "waiting": int(b["waiting"]),
                          "backlog": int(b["backlog"]), "backlog_done": bool(b["backlog_done"]),
                          "skip_commented": bool(b.get("skip_commented") or 0),
                          "reply_share": int(b["reply_share"]), "reply_threshold": int(b["reply_threshold"]),
                          "reply_people": int(b["reply_people"]), "reply_gap_minutes": int(b["reply_gap_minutes"]),
                          "scan_minutes": None if b.get("scan_minutes") is None else int(b["scan_minutes"]),
                          "follow_hours": int(b.get("follow_hours", 2)),
                          "scan_minutes_default": max(MIN_SCAN_MINUTES, int(service.cfg["scan_minutes"])),
                          "reply_hint": service.reply_hint(b, versions.get(int(b["helper_id"]), ""))}
                         for b in bloggers],
            "counts": {k: counts.get(k, 0)
                       for k in ("pending", "drafted", "flagged", "approved", "sending", "sent", "failed")},
            "progress": progress,
        }

    # ---- 下载（登录后才能下；清单每次现读，上传后不用重启）----

    @app.get("/api/downloads")
    def downloads_list(request: Request) -> dict[str, Any]:
        me(request)
        return {"items": public_items(load_manifest(downloads_dir))}

    @app.get("/downloads/{key}")
    def download(key: str, request: Request) -> Response:
        user = me(request)
        item = load_manifest(downloads_dir).get(key)        # key 只会命中清单里的项；文件路径只由清单拼出
        if item is None or downloads_dir is None:
            return JSONResponse({"error": NO_DOWNLOAD}, status_code=404)
        if key == "wechat" and wechat_mirror is not None:
            # 服务器出口只有约 3 Mbps：腾讯官方那份和服务器副本一致时跳过去；对不上就照旧发副本（见 download_mirror.py）
            target, problem = wechat_mirror.check(item)
            if target is not None:
                service.log("info", f"下载 wechat（用户 {user['id']}，跳转腾讯官方地址）")
                return RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-store"})
            service.log("info", f"下载 wechat（用户 {user['id']}，未跳转腾讯：{problem}，发服务器副本）")
        else:
            service.log("info", f"下载 {key}（用户 {user['id']}）")
        return FileResponse(downloads_dir / item["file"], media_type="application/octet-stream",
                            headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(item["file"])})

    # ---- 电脑 ----

    @app.post("/api/helpers")
    def helper_new(request: Request, body: HelperNew) -> dict[str, Any]:
        return service.start_pairing(int(me(request)["id"]), body.name)

    @app.post("/api/helpers/server")
    def server_helper_new(request: Request, body: ServerHelperNew) -> dict[str, Any]:
        """给一个已登录的抖音号／B站号建服务器执行者（平台服务器上的浏览器替这个号读视频、发评论）。号要是调用者自己的、平台对得上的号。"""
        user = me(request)
        acct = account_of(int(body.account_id))
        platform = SERVER_PLATFORMS[body.kind][0] if is_server_kind(body.kind) else None
        label = ACCOUNT_LABEL.get(platform or "douyin", "账号")
        if (platform is None or acct is None or acct.get("platform") != platform or acct.get("status") == "unbound"
                or not allowed(user, acct.get("owner_id") or 0)):
            raise NotYours(NO_ACCOUNT if label == "抖音号" else f"没有这个{label}")
        owner = int(acct.get("owner_id") or user["id"])
        if any(int(h["account_id"] or 0) == int(acct["id"]) for h in store.list_server_helpers()):
            raise ActionError(f"这个{label}已经有服务器执行者了")
        name = body.name.strip() or str(acct.get("nickname") or label)
        try:
            hid = store.create_server_helper(owner, int(acct["id"]), name, service._now(), service.cfg, body.kind)
        except DatabaseError:                   # 连点两下：先查后插挡不住，数据库的唯一索引挡住了第二台
            raise ActionError(f"这个{label}已经有服务器执行者了") from None
        service.log("info", f"{label} {acct['id']} 建了服务器执行者 {hid}")
        return {"helper_id": hid}

    @app.get("/api/blogger/helpers/{hid}/bilibili-tuning")
    def bilibili_tuning_get(hid: Id, request: Request) -> dict[str, Any]:
        return store.get_tuning(int(helper_of(me(request), hid)["id"]))

    @app.patch("/api/blogger/helpers/{hid}/bilibili-tuning")
    def bilibili_tuning_patch(hid: Id, request: Request, body: BilibiliTuningPatch) -> dict[str, Any]:
        h = helper_of(me(request), hid)
        return store.set_tuning(int(h["id"]), {k: v for k, v in body.model_dump().items() if v is not None})

    @app.delete("/api/helpers/{hid}")
    def helper_delete(hid: Id, request: Request) -> dict[str, Any]:
        service.revoke(int(helper_of(me(request), hid)["id"]))
        return {"ok": True}

    @app.get("/api/helpers/{hid}/captcha-shot")
    def helper_captcha_shot(hid: Id, request: Request) -> Response:
        """最近一次弹验证时服务器浏览器的截图：只给这台执行者的主人和管理员看；没有截图 404。"""
        h = helper_of(me(request), hid)
        proof = service.captcha_proof.get(int(h["id"])) or {}
        shot = proof.get("shot") or b""
        if not shot:
            return JSONResponse({"error": NO_CAPTCHA_SHOT}, status_code=404)
        return Response(shot, media_type="image/png", headers={"Cache-Control": "no-store"})

    # ---- 人工过验证：画面给主人和管理员看，使用者自己拖，程序只转发 ----

    def desk_call(request: Request, hid: int, act: Callable[[dict[str, Any], Any], dict[str, Any]]) -> JSONResponse:
        h = helper_of(me(request), hid)
        if not is_server_kind(h.get("exec_kind")):
            return JSONResponse({"error": NOT_PAUSED}, status_code=409)
        executor = getattr(request.app.state, "blogger_executor", None)
        try:
            client = executor.client_for(h) if executor is not None else None
            got = act(h, client)
        except DeskError as e:
            return JSONResponse({"error": str(e)}, status_code=e.status)
        return JSONResponse(got, headers={"Cache-Control": "no-store"})

    @app.get("/api/helpers/{hid}/captcha-live")
    def helper_captcha_live(hid: Id, request: Request) -> JSONResponse:
        """服务器浏览器现在的画面、验证还在不在。"""
        return desk_call(request, hid, desk.live)

    @app.post("/api/helpers/{hid}/captcha-drag")
    def helper_captcha_drag(hid: Id, request: Request, body: DragBody) -> JSONResponse:
        """把使用者在画面上的一次拖动／单击原样转给服务器浏览器。"""
        return desk_call(request, hid, lambda h, c: desk.drag(h, c, body.points, body.page))

    @app.post("/api/helpers/{hid}/captcha-done")
    def helper_captcha_done(hid: Id, request: Request) -> JSONResponse:
        """验证没了就恢复执行者；还在 409。"""
        return desk_call(request, hid, desk.done)

    @app.post("/api/helpers/{hid}/resume")
    def helper_resume(hid: Id, request: Request) -> dict[str, Any]:
        h = helper_of(me(request), hid)
        if is_server_kind(h.get("exec_kind")):       # 服务器执行者：登录、验证码状态也回到「没检查过」，执行者线程重新检查
            service.reset_server_state(int(h["id"]))
        else:
            store.update_helper(int(h["id"]), paused_until=0, pause_reason="")
        return {"ok": True}

    @app.patch("/api/helpers/{hid}")
    def helper_patch(hid: Id, request: Request, body: HelperPatch) -> dict[str, Any]:
        h = helper_of(me(request), hid)
        new = body.model_dump(exclude_none=True)

        def got(key: str) -> int:
            return int(new.get(key, h[key]))

        # 只留逻辑上必需的检查；前端 blLimitError 同一顺序、同一说法。LIMIT_MAX 只为存得下数据库，页面不提
        if "per_day" in new and new["per_day"] < 1:
            raise ActionError("每天最多评论至少 1 条")
        if "per_hour" in new and new["per_hour"] < 1:
            raise ActionError("每小时最多评论至少 1 条")
        if "gap_min_sec" in new and new["gap_min_sec"] < 0:
            raise ActionError("两条评论的最短间隔不能小于 0 秒")
        if any(v > LIMIT_MAX for v in new.values()):
            raise ActionError("数字太大")
        if "ai_per_hour" in new and new["ai_per_hour"] < 1:
            raise ActionError("每小时最多 AI 次数至少 1 次")
        if "material_per_hour" in new and new["material_per_hour"] < 1:
            raise ActionError("每小时最多读视频至少 1 个")
        if ("gap_min_sec" in new or "gap_max_sec" in new) and got("gap_max_sec") < got("gap_min_sec"):
            raise ActionError("最长间隔不能比最短间隔短")
        store.update_helper(int(h["id"]), **new)
        if ("gap_min_sec" in new and new["gap_min_sec"] != int(h["gap_min_sec"])) or                 ("gap_max_sec" in new and new["gap_max_sec"] != int(h["gap_max_sec"])):
            # 间隔改了：已经按旧间隔写下的「下一条最早时间」只往前提到 now + 新的最长间隔（改大不往后推），
            # 否则间隔设很大领过一条、再改回小值，整条队列会卡到那个时间（I-1）
            fresh = store.get_helper(int(h["id"])) or h
            store.cap_next_comment(int(h["id"]), service._now() + service.limits(fresh)["gap_max_sec"])
        return {"ok": True, "limits": service.limits(store.get_helper(int(h["id"])) or h)}

    @app.post("/api/helpers/{hid}/auto")
    def helper_auto(hid: Id, request: Request, body: AutoBody) -> dict[str, Any]:
        h = helper_of(me(request), hid)
        if h["status"] != "active":
            raise ActionError(PAIR_FIRST)
        return service.set_auto(int(h["owner_id"]), int(h["id"]), body.enabled)

    # ---- 搜博主 ----

    @app.post("/api/bloggers/search")
    def search_start(request: Request, body: SearchBody) -> dict[str, Any]:
        h = helper_of(me(request), body.helper_id)
        now = service._now()
        if int(h["paused_until"]) > now:                # 暂停期间小助手不领任何任务：直接说，别让页面空等 5 分钟
            raise ActionError(f"这台电脑已暂停：{h['pause_reason'] or '暂停中'}（还剩 {_left(int(h['paused_until']) - now)}）。"
                              f"确认没问题可以先在电脑卡片上点「恢复」")
        if h["status"] != "active" or now - int(h["last_seen_at"]) > ONLINE_SECONDS:
            raise ActionError(OFFLINE)
        return {"search_id": service.request_search(int(h["owner_id"]), int(h["id"]), body.query)}

    @app.get("/api/bloggers/search/{search_id}")
    def search_state(search_id: str, request: Request) -> dict[str, Any]:
        user = me(request)
        return service.search_state(int(user["id"]), search_id[:64], any_owner=is_admin(user))

    # ---- 博主 ----

    @app.post("/api/bloggers")
    def blogger_new(request: Request, body: BloggerNew) -> dict[str, Any]:
        h = helper_of(me(request), body.helper_id)
        if h["status"] != "active":
            raise ActionError(PAIR_FIRST)
        kind = h.get("exec_kind") or "wechat_pc"
        server = is_server_kind(kind)
        want = SERVER_PLATFORMS[kind][0] if server else "wechat"
        if body.platform != want:
            raise ActionError(PLATFORM_MISMATCH)
        username = SERVER_PLATFORMS[kind][1](body.url or body.finder_username) if server else body.finder_username.strip()
        if not username:
            raise ActionError("博主的视频号 ID 不能为空")
        if store.count_bloggers(int(h["id"])) >= MAX_BLOGGERS_PER_HELPER:
            raise ActionError(f"每台电脑最多 {MAX_BLOGGERS_PER_HELPER} 个博主")
        if store.blogger_by_username(int(h["owner_id"]), username) is not None:
            raise ActionError("已经添加过这个博主")
        backlog = _check_backlog(body.backlog)
        bid = store.add_blogger(int(h["owner_id"]), int(h["id"]), username, body.nickname.strip(), service._now(),
                                auto_send=1 if body.auto_send else 0, backlog=backlog,
                                platform=want, reply_share=0 if server else None)    # 抖音第一期只发一级评论：插入时就是回复比例 0
        return {"id": bid}

    @app.patch("/api/bloggers/{bid}")
    def blogger_patch(bid: Id, request: Request, body: BloggerPatch) -> dict[str, Any]:
        user = me(request)
        b = blogger_of(user, bid)
        fields: dict[str, Any] = {}
        if body.instruction is not None:
            text = body.instruction.strip()
            if len(text) > MAX_INSTRUCTION:
                raise ActionError(f"评论要求最多 {MAX_INSTRUCTION} 个字")
            fields["instruction"] = text
        if body.auto_send is not None:
            fields["auto_send"] = 1 if body.auto_send else 0
        if body.enabled is not None:
            fields["enabled"] = 1 if body.enabled else 0
        if body.skip_commented is not None:
            fields["skip_commented"] = 1 if body.skip_commented else 0
        for name, low, high, message in (("reply_share", 0, 100, BAD_SHARE), ("reply_threshold", 0, LIMIT_MAX, BAD_THRESHOLD),
                                         ("reply_people", 1, LIMIT_MAX, BAD_PEOPLE),
                                         ("reply_gap_minutes", 0, LIMIT_MAX, BAD_GAP),
                                         ("scan_minutes", MIN_SCAN_MINUTES, MAX_SCAN_MINUTES, BAD_SCAN),
                                         ("follow_hours", 0, FOLLOW_HOURS_MAX, BAD_FOLLOW)):
            value = _check_reply(getattr(body, name), low, high, message)
            if value is not None and name == "reply_share" and value != 0 and (b.get("platform") or "wechat") != "wechat":
                raise ActionError(ONLY_COMMENT_FIRST_PHASE)     # 填 100 会让这个博主的视频全部被跳过，也不能回热评
            if value is not None:
                fields[name] = value
        if body.comments_per_video is not None:
            if _check_reply(body.comments_per_video, 1, LIMIT_MAX, BAD_PER_VIDEO) != 1:
                raise ActionError(ONLY_ONE_PER_VIDEO)
        if body.backlog is not None and _check_backlog(body.backlog) != int(b["backlog"]):
            # 改了「主页上已有的视频」：重新补（调大了接着补最近的；调小了下次看主页就算补够），尽快去看一次主页
            fields.update(backlog=int(body.backlog), backlog_done=0, next_scan_at=service._now())
        if "scan_minutes" in fields and fields["scan_minutes"] != b.get("scan_minutes"):
            # 间隔改短了：下次看主页提前到「上次 + 新间隔」（已经过了就是现在）；改长了不往后推。和改 backlog 同时改时取较小值
            earliest = max(service._now(), int(b["last_scan_at"]) + fields["scan_minutes"] * 60)
            if earliest < int(fields.get("next_scan_at", b["next_scan_at"])):
                fields["next_scan_at"] = earliest
        if body.helper_id is not None and body.helper_id != int(b["helper_id"]):
            target = helper_of(user, body.helper_id)
            if int(target["owner_id"]) != int(b["owner_id"]):
                raise NotYours(NO_HELPER)               # 博主只能换到同一个人的电脑
            if target["status"] != "active":
                raise ActionError(PAIR_FIRST)
            if _helper_platform(target) != (b.get("platform") or "wechat"):
                raise ActionError(PLATFORM_MISMATCH)        # 抖音博主只能换到抖音服务器执行者，视频号博主只能换到电脑
            if store.count_bloggers(int(target["id"])) >= MAX_BLOGGERS_PER_HELPER:
                raise ActionError(f"每台电脑最多 {MAX_BLOGGERS_PER_HELPER} 个博主")
            fields["helper_id"] = int(target["id"])
        if fields:
            store.update_blogger(int(b["id"]), **fields)       # 先改博主：之后旧电脑的扫描不会再往旧电脑上塞评论
        if "helper_id" in fields:
            try:
                moved, taken = store.move_unsent_comments(int(b["id"]), fields["helper_id"])
                if taken:       # 用回退包装：事件写不进库也不让已经搬完的 PATCH 变成 500
                    service._safe_log("info", f"博主「{b['nickname'] or b['finder_username']}」换电脑：{taken} 条评论没有搬过去"
                                              f"（{MOVE_TAKEN}），{moved} 条已搬")
            except DatabaseError:
                store.update_blogger(int(b["id"]), helper_id=int(b["helper_id"]))      # 没搬成：博主退回原来的电脑
                raise ActionError("换电脑失败：目标电脑上已经有这个博主同一个视频的评论") from None
        skipped = 0
        if fields.get("skip_commented") == 1 and not int(b.get("skip_commented") or 0):
            # 刚打开「跳过已评论」：还没发出的评论里已经评论过的视频马上标成跳过（在换电脑之后：按新电脑的微信认）
            skipped = service.skip_commented_now(store.get_blogger(int(b["id"])) or b)
        rewritten = 0
        if fields.get("reply_share", 0) >= REPLY_ALL > int(b["reply_share"]):
            # 比例从低于 100 改成 100：还没发出的评论改回重写（设计 5.5）。在「跳过已评论」之后：已经跳掉的不白白重读
            try:
                rewritten = service.apply_share_all(store.get_blogger(int(b["id"])) or {**b, **fields})
            except Exception as e:      # 博主已经是 100：派发端不派它的一级评论（approved_for_helper 兜底），这里不裸 500
                service._safe_log("error", f"博主「{b['nickname'] or b['finder_username']}」改成只回复别人的评论后，"
                                           f"没发的评论改回重写出错：{e}")
                raise ActionError(SHARE_ALL_FAILED) from None
        return {"ok": True, "skipped": skipped, "rewritten": rewritten}

    @app.delete("/api/bloggers/{bid}")
    def blogger_delete(bid: Id, request: Request) -> dict[str, Any]:
        b = blogger_of(me(request), bid)
        store.delete_blogger(int(b["id"]))
        return {"ok": True}

    # ---- 评论 ----

    @app.get("/api/blog-comments")
    def comments(request: Request, status: str = "", blogger: int | None = None, limit: int = 100,
                 platform: str = "") -> dict[str, Any]:
        pf = page_platform(platform)
        user = me(request)
        if status and status not in STATUSES:
            raise ActionError("评论状态不对")
        if blogger is not None:
            if not 1 <= blogger <= MAX_ID:
                raise NotYours(NO_BLOGGER)
            blogger_of(user, blogger)
        rows = store.list_comments(scope(user), status, blogger, max(1, min(300, limit)), pf)
        # 还没写稿的评论：算出现在在等什么（阶段）；已批准的：算为什么还没发（M-15）。
        # 电脑一次查齐、全局状态取一次、每台电脑的就绪检查最多算一次，不按评论逐条查库
        by_id: dict[int, dict[str, Any]] = {}
        ctx: dict[str, Any] | None = None
        ready: dict[int, dict[str, Any]] = {}
        sends: dict[int, int] = {}
        if any(r["status"] in ("pending", "approved") for r in rows):
            by_id = {int(h["id"]): h for h in store.list_helpers(scope(user))}
        if any(r["status"] == "pending" for r in rows):
            ctx = service.progress_context()
        if any(r["status"] == "approved" for r in rows):    # 每天上限发满了没有：每台电脑近 24 小时发了几条，一条 SQL
            sends = store.recent_send_counts(scope(user), service._now() - 86400, UNCONFIRMED)
        busy: set[int] = set()
        if any(r["status"] == "approved" and int(r["send_now_at"] or 0) for r in rows):
            # 有要求立即发送的：哪些电脑正在读视频（读完才会来领评论），一条 SQL（走 material_status 索引）
            busy = {int(m["helper_id"]) for m in store.busy_materials() if m["helper_id"] is not None}
        out = []
        for r in rows:
            key, hint = service.pending_stage(r, by_id, ctx) if ctx and r["status"] == "pending" else ("", "")
            send = service.send_block(r, by_id, ready, sends) if r["status"] == "approved" else ""
            out.append(
                {"id": r["id"], "blogger_id": r["blogger_id"], "blogger_nickname": (DELETED_BLOGGER if r["blogger_nickname"] is None else r["blogger_nickname"]
                     or (NAME_PENDING if r.get("blogger_platform") in ("douyin", "kuaishou", "xiaohongshu", "heybox") else r.get("blogger_username") or "")),
                 "helper_id": r["helper_id"], "description": (r["description"] or "")[:DESC_PREVIEW],
                 "published_at": int(r["published_at"] or 0), "content": r["content"], "status": r["status"],
                 # 回热评：kind 是 comment／reply；reply 时带被回复的人和原评论（页面在评论文字上方显示）
                 "kind": r["kind"], "reply_nickname": r["reply_nickname"] or "",
                 "reply_content": r["reply_content"] or "",
                 "reason": r["reason"], "created_at": int(r["created_at"]), "sent_at": int(r["sent_at"]),
                 "verified_at": int(r["verified_at"]),
                 # AI 看到的内容：摘要、用了哪些素材、退回原因、素材状态
                 "summary": r["summary"] or "", "material_used": r["material_used"] or "",
                 "material_note": r["material_note"] or "", "material_status": r["material_status"] or "",
                 # 处理中：开始读视频的时间（页面算「已读几分钟」）、阶段和说明（只有 pending 有，其余为空）
                 "material_at": int(r["material_at"] or 0), "stage": key, "stage_hint": hint,
                 # 排队发送：为什么还没发（只有 approved 有；能发的、其余状态为空）；要求立即发送的时间（0 是没要求）
                 "send_hint": send, "send_now_at": int(r["send_now_at"] or 0) if r["status"] == "approved" else 0,
                 # 发这条的电脑正在读视频：页面在立即发送的说明后面加「小助手忙完手上的事就发」
                 "helper_busy": r["status"] == "approved" and int(r["helper_id"] or 0) in busy,
                 # 立即发送：这台电脑两条之间至少隔几秒（min(20, 它的最短间隔)），页面照这个说，不自己猜
                 "now_gap": service.send_now_gap(by_id[int(r["helper_id"])]) if int(r["helper_id"] or 0) in by_id
                 else SEND_NOW_GAP})
        # max_len：评论最多几个字（标点不算），页面上「N / 50 字」的分母
        return {"comments": out, "max_len": service.comment_max_len()}

    @app.post("/api/blog-comments/{cid}/approve")
    def comment_approve(cid: Id, request: Request, body: ApproveBody | None = None) -> dict[str, Any]:
        user = me(request)
        row = comment_of(user, cid)
        if row["status"] not in ("drafted", "flagged"):
            raise ActionError("这条评论现在不能批准")
        edited = body is not None and body.content is not None
        content = (body.content if edited and body is not None else row["content"] or "").strip()
        if not content:
            raise ActionError("评论内容不能为空")
        limit = service.comment_max_len()
        n = generator.comment_chars(content)              # 标点、空格不算（真机反馈）
        if n > limit:
            raise ActionError(f"评论最多 {limit} 个字（标点不算），现在是 {n} 个字")
        if len(content) > generator.COMMENT_RAW_MAX:
            raise ActionError(f"评论连标点最多 {generator.COMMENT_RAW_MAX} 个字符")
        if edited:
            why = generator.unsafe_output(content)
            if why:
                raise ActionError(why)
        fields = {"content": content, "approved_by": int(user["id"]), "reason": ""}
        if not (store.transition_comment(cid, "drafted", "approved", **fields)
                or store.transition_comment(cid, "flagged", "approved", **fields)):
            raise ActionError("这条评论现在不能批准")
        return {"id": cid, "status": "approved"}

    @app.post("/api/blog-comments/{cid}/unapprove")
    def comment_unapprove(cid: Id, request: Request) -> dict[str, Any]:
        """排队发送里的评论撤回「待确认」，之后可以改或跳过。只对还没被小助手领走的（approved）生效：
        条件更新 WHERE status='approved'，和小助手领取（同样的条件）抢，只有一边能改到。"""
        user = me(request)
        comment_of(user, cid)                           # 别人的、不存在的：404
        if not store.transition_comment(cid, "approved", "drafted", reason="", approved_by=None, send_now_at=0):
            now = (store.get_comment(cid) or {}).get("status")
            if now == "sending":
                raise Conflict("小助手已经领走这条评论，正在发送，撤回不了")
            if now == "sent":
                raise Conflict("这条评论已经发出，撤回不了")
            if now in ("drafted", "flagged"):
                raise Conflict("这条评论已经在待确认里了，不用撤回")
            raise Conflict("这条评论现在不在排队发送里，撤回不了")
        service.log("info", f"评论 {cid} 已撤回到待确认（用户 {user['id']}）")
        return {"id": cid, "status": "drafted"}

    @app.post("/api/blog-comments/send-now")
    def comments_send_now(request: Request, body: SendNowBody | None = None) -> dict[str, Any]:
        """「排队发送」里已批准的评论要求立即发送：成员是自己名下的，管理员按列表的范围（全部）。
        body.ids 给了就只标这些（页面只传现在发得了的，和行内按钮一致， MU-1），仍按上面的范围过滤、
        只标 approved 且没要求过的；不给是范围内全部。已经要求过的不动（保留原来的先后）。返回这次新要求了几条。"""
        user = me(request)
        n = store.request_send_now_all(scope(user), service._now(), body.ids if body is not None else None)
        if n:
            service.log("info", f"{n} 条排队的评论要求立即发送（用户 {user['id']}）")
        return {"count": n}

    @app.post("/api/blog-comments/retry-all")
    def comments_retry_all(request: Request, body: RetryAllBody | None = None) -> dict[str, Any]:
        """「失败与未确认」分页的全部重发：范围同「全部立即发送」（成员自己名下的，管理员全部），只动 failed。
        结果未确认、风控的可能已经发出，读不到视频且电脑还是旧版的会在换新版后自动重读：这两种不动，数在
        unconfirmed / blind 里。比例 100（只回复）博主的一级评论改回重写，数在 rewritten 里。其余改回 approved
        （approved_by 不改）。dry_run 只数不改。"""
        user = me(request)
        dry = body.dry_run if body is not None else False
        r = service.retry_all_failed(scope(user), dry, page_platform(body.platform if body is not None else ""))
        if r["count"] and not dry:
            service.log("info", f"{r['count']} 条失败的评论全部重发（用户 {user['id']}）")
        if r["rewritten"] and not dry:
            service.log("info", f"{r['rewritten']} 条失败的一级评论的博主只回复别人的评论，改成重新写回复（用户 {user['id']}）")
        return r

    @app.post("/api/blog-comments/{cid}/send-now")
    def comment_send_now(cid: Id, request: Request) -> dict[str, Any]:
        """一条排队发送的评论要求立即发送：不等间隔、不看每小时上限，约 20 秒内被小助手领走；每天上限、电脑在线就绪、
        离上一条至少 min(20, 最短间隔) 秒照旧（next_task 里判断）。权限照撤回：别人的、不存在的 404；不是 approved 回 409 并说明。
        已经要求过的再点一次照样算成功，时间不变。"""
        user = me(request)
        comment_of(user, cid)                           # 别人的、不存在的：404
        if not store.request_send_now(cid, service._now()):
            row = store.get_comment(cid) or {}
            now = row.get("status")
            if now == "approved" and int(row.get("send_now_at") or 0) > 0:
                return {"id": cid, "status": "approved", "send_now_at": int(row["send_now_at"])}
            if now == "sending":
                raise Conflict("小助手已经领走这条评论，正在发送")
            if now == "sent":
                raise Conflict("这条评论已经发出了")
            if now in ("drafted", "flagged"):
                raise Conflict("这条评论还没批准：先在「待确认」里批准")
            raise Conflict("这条评论现在不在排队发送里，不能立即发送")
        row = store.get_comment(cid) or {}
        service.log("info", f"评论 {cid} 要求立即发送（用户 {user['id']}）")
        return {"id": cid, "status": "approved", "send_now_at": int(row.get("send_now_at") or 0)}

    @app.post("/api/blog-comments/{cid}/skip")
    def comment_skip(cid: Id, request: Request) -> dict[str, Any]:
        comment_of(me(request), cid)
        if not any(store.transition_comment(cid, s, "skipped", reply_comment_id="", reply_nickname="")
                   for s in SKIPPABLE):                 # 同时让出目标（设计 5.2 第 7a 条）
            raise ActionError("这条评论现在不能跳过")
        return {"id": cid, "status": "skipped"}

    @app.post("/api/blog-comments/{cid}/retry")
    def comment_retry(cid: Id, request: Request, body: RetryBody | None = None) -> dict[str, Any]:
        user = me(request)
        row = comment_of(user, cid)
        if row["status"] != "failed":
            raise ActionError("只有发送失败的评论可以重发")
        reason = str(row["reason"])
        if not (body and body.confirm):                 # 结果未确认、报了风控：都可能已经发出，要人确认
            if reason.startswith(UNCONFIRMED):
                raise NeedsConfirm(RETRY_CONFIRM)
            if reason.startswith(f"{RISK}："):
                raise NeedsConfirm(RETRY_RISK_CONFIRM)
        got = service.retry_rewrite(cid)                # 比例 100 博主的一级评论：不派发，改回重写
        if got == "rewritten":
            return {"id": cid, "status": "pending", "rewritten": True}
        if got == "skipped":
            return {"id": cid, "status": "skipped"}
        if not store.transition_comment(cid, "failed", "approved", reason="", approved_by=int(user["id"]),
                                        send_now_at=0):
            raise ActionError("只有发送失败的评论可以重发")
        return {"id": cid, "status": "approved"}

    # ---- 小助手接口（Bearer，令牌由 guard 验好） ----

    @app.post("/api/helper/pair")
    def helper_pair(request: Request, body: PairBody) -> dict[str, Any]:
        if not pair_quota.take(peer(request)):
            raise TooFast(PAIR_TOO_FAST)
        return service.pair(body.code, body.device_name, body.version)

    @app.post("/api/helper/heartbeat")
    def helper_heartbeat(request: Request, body: BeatBody) -> dict[str, Any]:
        return service.heartbeat(request.state.helper, body.model_dump())

    @app.post("/api/helper/next")
    def helper_next(request: Request, body: NextBody | None = None) -> dict[str, Any]:
        caps = frozenset(c.strip() for c in body.caps) if body is not None else frozenset()
        return service.next_task(request.state.helper, caps)

    @app.post("/api/helper/material")
    async def helper_material(request: Request) -> Any:
        """小助手交回素材。请求体在这里自己校验：不过回 422（不走全站的 400），解码后超过 8 MB 回 413，
        两种都什么都不存。迟到（不是 busy）回 409，别人的视频回 404（业务层抛错，由异常处理器转）。"""
        try:
            body = MaterialBody.model_validate_json(await request.body())
            frames, audio = decode_material(body)
        except ValidationError:
            return JSONResponse({"error": BAD_MATERIAL}, status_code=422)
        except BadMaterial as e:
            return JSONResponse({"error": f"{BAD_MATERIAL}：{e}"}, status_code=422)
        except MaterialTooLarge as e:
            return JSONResponse({"error": str(e)}, status_code=413)
        return await run_in_threadpool(
            service.material_result, request.state.helper, body.video_id, ok=body.ok, kind=body.kind,
            frames=frames, audio=audio, audio_format=body.audio_format, duration=body.duration, music=body.music,
            comments=[c.model_dump() for c in body.comments], used=list(body.used), note=body.note,
            reply_candidates=body.reply_candidates)

    @app.post("/api/helper/scan")
    def helper_scan(request: Request, body: ScanBody) -> dict[str, Any]:
        return dict(service.scan_result(request.state.helper, body.blogger_id, ok=body.ok,
                                        videos=[v.model_dump() for v in body.videos], error=body.error,
                                        risk=body.risk, reached_end=body.reached_end))

    @app.post("/api/helper/comment")
    def helper_comment(request: Request, body: CommentBody) -> dict[str, Any]:
        return service.comment_result(request.state.helper, body.comment_id, body.outcome, body.detail)

    @app.post("/api/helper/search")
    def helper_search(request: Request, body: SearchResultBody) -> dict[str, Any]:
        service.search_result(request.state.helper, body.search_id, [a.model_dump() for a in body.accounts],
                              body.error)
        return {"ok": True}
