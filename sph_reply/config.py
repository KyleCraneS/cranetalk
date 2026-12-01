"""读取 config.toml，合并界面上改过的设置，并校验。

优先级：内置默认值 < config.toml < 界面上保存的设置（存在数据库里）。
"""
from __future__ import annotations

import copy
import logging
import re
import tomllib
from pathlib import Path
from typing import Any, Callable

MODES = ("review", "delay", "auto")

DEFAULTS: dict[str, dict[str, Any]] = {
    "sync": {"max_posts": 20, "max_comment_age_days": 0,
             # 页面型号（小红书）：每轮同步间隔秒数、评论区最多读几页、是否也回楼中楼
             "page_interval_seconds": 300, "comment_pages": 3, "reply_sub_comments": False},
    "filter": {"min_length": 2, "flag_keywords": []},
    "reply": {
        "mode": "review",
        "delay_minutes": 10,
        "max_chars": 60,
        "persona": "你是这个视频号的运营者本人，语气亲切自然、口语化。",
        "banned_words": [],
        "fallback_templates": ["感谢支持～", "谢谢你的留言！"],
        "auto_ratio": 100,
        "min_plays": 0,
    },
    "leads": {"intent_keywords": []},
    "notify": {"webhook_url": ""},
    "ai": {
        "provider": "none",
        "model": "claude-haiku-5-5",
        "base_url": "",
        "api_key_env": "SPH_AI_API_KEY",
        "api_key_file": "",
        "asr_model": "",        # 语音识别模型；空字符串表示不做语音识别
        "asr_base_url": "",     # 语音识别地址；空时用 base_url
    },
    "limits": {
        "min_delay_sec": 20,
        "max_delay_sec": 60,
        "per_hour": 20,
        "per_day": 100,
    },
    # 没有静默时段（「只要账号有效就能接收和发送」）：旧配置文件、库里存的设置还写着
    # limits.quiet_start / quiet_end 也只是被忽略（validate_patch 收到就丢掉）
    # 评论博主（电脑小助手）。每天、每小时、间隔都没有上下限，页面只给建议值；库里存多少用多少。
    # 不限视频发布多久（去掉了 max_video_age_hours；旧配置文件里还写着也只是被忽略）
    # 读懂视频再评论：read_video 总开关；material_per_hour 每台小助手每小时最多收集几个；素材等 material_wait_hours
    # 小时还没就绪就照样写稿；material_dir 放平台收到的截图和音频（相对路径按项目文件夹算，写完摘要就删）
    # 评论博主没有静默时段（全天都可以评论；旧配置文件里还写着 quiet_start / quiet_end 也只是被忽略）
    "blogger": {"per_day": 20, "per_hour": 6, "gap_min_sec": 180, "gap_max_sec": 600,
                "scan_minutes": 45, "comment_max_len": 50, "ai_per_hour": 30,
                "read_video": True, "material_per_hour": 60, "material_wait_hours": 6,
                "material_dir": "data/material",
                # 服务器执行者（抖音等）读视频时要不要下载音频、转文字：默认关。打开前先核对一次语音识别能收这种 m4a（只调用一次），
                # 并经使用者同意花这笔调用费；关着时只下视频、抽画面，每个视频省 10 多秒
                "server_audio": False},
    # 每 15 秒同步一次，新评论接近实时出现（改成每分钟，再改成 15 秒；
    # 评论数没变的作品不重拉，一次同步约一个请求）。旧设置写的 interval_minutes 照样认，见 _run_seconds
    "run": {"interval_seconds": 15, "keepalive_seconds": 120},
    "web": {"host": "127.0.0.1", "port": 8787, "public": False, "public_hosts": [],
            "password_file": "data/web_password.json"},
    "db": {"backend": "sqlite", "host": "", "port": 3306, "user": "", "database": "sph_reply",
           "password_file": "data/secrets/db_password.dpapi", "table_prefix": ""},
    "secrets": {"key_file": "data/secrets/session.key"},
    "auth": {"bootstrap_file": "data/secrets/admin.dpapi", "session_days": 14},
    # 抖音／快手／小红书用的无头浏览器（sph_reply/browser）。chrome_path 空＝自动找 Chrome、Edge、
    # 项目里的 spikes/browser109/chrome-win；profile_root 是每个账号的浏览器资料夹（不进发布包）。
    "browser": {"chrome_path": "", "max_live": 20, "max_starting": 2, "idle_seconds": 900,
                "call_timeout": 30, "profile_root": "data/browser"},
    # 哪些平台可以绑定。只有已经有读评论客户端的平台会真的开放（其余忽略并记日志，见 enabled_platforms）
    "platforms": {"enabled": ["channels"]},
    # 平台下载（小助手、微信安装包）放哪里；相对路径按项目文件夹算（不进发布包，单独上传）。
    # wechat_url 留空＝微信只从服务器副本下载；填了就先核对腾讯官方地址，再决定跳转还是发副本（见 download_mirror.py）
    "downloads": {"dir": "data/downloads", "wechat_url": "", "wechat_last_modified": ""},
    # 评论里的图片、贴纸存在这里（comment_images；相对路径按项目文件夹算）。平台给的图片地址几个小时就过期
    "comment_images": {"dir": "data/comment-images"},
}

# 平台代码 -> 显示名（界面依这个顺序）。
# 平台级默认回复方式（盖过 config.toml 和使用者的通用默认，被使用者的平台默认、账号设置盖过）：
# 抖音号「恢复默认」后是「审核后发」，只有有人明确选了 delay／auto（走确认框）才会自动发。视频号不在表里，行为不变。
# 小红书另有发送节奏：每小时 10 条、间隔 60–180 秒（比通用默认慢，页面点击发送本来就慢，也更稳）。快手同小红书。
PLATFORM_DEFAULTS: dict[str, dict[str, dict[str, Any]]] = {
    "douyin": {"reply": {"mode": "review"}},
    "xiaohongshu": {"reply": {"mode": "review"},
                    "limits": {"per_hour": 10, "min_delay_sec": 60, "max_delay_sec": 180}},
    "kuaishou": {"reply": {"mode": "review"},
                 "limits": {"per_hour": 10, "min_delay_sec": 60, "max_delay_sec": 180}},
    "bilibili": {"reply": {"mode": "review"},
                 "limits": {"per_hour": 10, "min_delay_sec": 60, "max_delay_sec": 180}},
    "heybox": {"reply": {"mode": "review"},
               "limits": {"per_hour": 10, "min_delay_sec": 60, "max_delay_sec": 180}},
}
# 旧名字保留：只看回复方式的调用方
PLATFORM_DEFAULT_MODE: dict[str, str] = {p: d["reply"]["mode"] for p, d in PLATFORM_DEFAULTS.items() if "mode" in d.get("reply", {})}

PLATFORMS: dict[str, str] = {"channels": "视频号", "douyin": "抖音", "kuaishou": "快手",
                                "xiaohongshu": "小红书", "bilibili": "哔哩哔哩", "heybox": "小黑盒",
                                "taobao": "淘宝"}
# 默认开放的平台（没写 [platforms] enabled 时）。运行中以 enabled_platforms(配置) 为准（AccountManager.enabled_platforms）
ENABLED_PLATFORMS: tuple[str, ...] = tuple(DEFAULTS["platforms"]["enabled"])

_platform_log = logging.getLogger("sph_reply.platforms")


def _check_platforms(cfg: dict[str, Any]) -> list[str]:
    """[platforms] enabled 要是平台代码的列表；写错的代码直接报错（启动时就看得到）。"""
    enabled = (cfg.get("platforms") or {}).get("enabled", DEFAULTS["platforms"]["enabled"])
    if not isinstance(enabled, list) or not all(isinstance(p, str) for p in enabled):
        raise ValueError('[platforms] enabled 要写成平台代码的列表，例如 enabled = ["channels", "douyin"]')
    unknown = [p for p in enabled if p not in PLATFORMS]
    if unknown:
        raise ValueError(f"[platforms] enabled 里有不认得的平台：{'、'.join(unknown)}"
                         f"（可以写：{'、'.join(PLATFORMS)}）")
    return enabled


def enabled_platforms(cfg: dict[str, Any], ready: Any = None) -> tuple[str, ...]:
    """配置开放的平台，按 PLATFORMS 的顺序、去重。ready 给了的话（已有客户端的平台），不在里面的忽略并记日志警告：
    服务照常启动，这些平台在界面上还是「即将支持」。写错的平台代码抛 ValueError。"""
    enabled = set(_check_platforms(cfg))
    if "channels" not in enabled:
        _platform_log.warning("配置 [platforms] enabled 里没有视频号（channels）：已经绑定的视频号都不会启动、也不能再扫码绑定")
    out = []
    for code in PLATFORMS:
        if code not in enabled:
            continue
        if ready is not None and code not in ready:
            _platform_log.warning("配置 [platforms] enabled 里的 %s（%s）还没有读评论的客户端，先不开放", code, PLATFORMS[code])
            continue
        out.append(code)
    return tuple(out)

# 每个平台的默认人设（用户没设时用）。
DEFAULT_PERSONAS: dict[str, str] = {
    "channels": DEFAULTS["reply"]["persona"],
    "douyin": "你是这个抖音号的运营者本人，说话轻快、简短，像朋友聊天一样顺着评论的梗接话，"
              "可以适当用网络流行语，但不阴阳怪气。",
    "kuaishou": "你是这个快手号的运营者本人，说话接地气、热情直爽，像老铁之间唠嗑一样回复评论，"
                "多用口语，不油腻、不夸张。",
    "xiaohongshu": "你是这个小红书号的博主本人，语气真诚亲切，像朋友分享经验一样回复评论，"
                   "不硬广、不引导私下交易。",
    "bilibili": "你是这个B站号的UP主本人，语气真诚、有梗但不油腻，像和弹幕里的朋友聊天一样回复评论，"
                "不引战、不阴阳怪气。",
    "heybox": "你是这个小黑盒号的作者本人，像和盒友聊游戏一样回复评论，真诚、有梗、不引战，"
              "不打广告、不引流。",
    "taobao": "你是这家淘宝店的客服，称呼买家为“亲”，语气礼貌耐心，回答围绕商品、发货和售后；"
              "不确定的信息不要编，涉及退款、投诉、物流纠纷时请转人工。",
}


def browser_settings(cfg: dict[str, Any]) -> dict[str, Any]:
    """[browser] 合并默认值后核对类型，返回整理好的设置（BrowserPool 构造时用）。cfg 可以是整份配置，也可以就是
    [browser] 那一段。写错就抛 ValueError，讯息直接说哪一项、要填什么、现在是什么（启动时就看得到）。
    只在真的要建浏览器池时才核对：只开视频号时 [browser] 写错也不影响启动。不认得的键忽略。"""
    section = cfg.get("browser") if isinstance(cfg.get("browser"), dict) else cfg
    if not isinstance(section, dict):
        raise ValueError("配置 [browser] 要写成一段设置（[browser] 下面一行一项）")
    out = dict(DEFAULTS["browser"])
    out.update({k: v for k, v in section.items() if k in out})

    def bad(key: str, want: str) -> ValueError:
        return ValueError(f"配置 [browser] {key} 要填{want}，现在是 {out[key]!r}")

    for key in ("chrome_path", "profile_root"):
        if not isinstance(out[key], str):
            raise bad(key, "文字（用引号括起来的路径）")
    if not out["profile_root"].strip():
        raise bad("profile_root", "浏览器资料夹的路径，不能是空的")
    for key in ("max_live", "max_starting"):
        if isinstance(out[key], bool) or not isinstance(out[key], int) or out[key] < 1:
            raise bad(key, "正整数")
    for key in ("idle_seconds", "call_timeout"):
        if isinstance(out[key], bool) or not isinstance(out[key], (int, float)) or not out[key] > 0:
            raise bad(key, "大于 0 的秒数")
    return out


def _run_seconds(layer: Any) -> Any:
    """旧版本的同步间隔写的是 run.interval_minutes（分钟）：换成 run.interval_seconds 再用。
    同一层两个都写了以秒为准。配置文件、数据库里存的设置层都过一遍；返回新字典，不改入参。"""
    run = layer.get("run") if isinstance(layer, dict) else None
    if not isinstance(run, dict) or "interval_minutes" not in run:
        return layer
    run = dict(run)
    minutes = run.pop("interval_minutes")
    if "interval_seconds" not in run and isinstance(minutes, (int, float)) and not isinstance(minutes, bool):
        run["interval_seconds"] = int(minutes * 60)
    return {**layer, "run": run}


def load_config(path: str | Path | None = None) -> dict[str, dict[str, Any]]:
    cfg = copy.deepcopy(DEFAULTS)
    if path is not None and Path(path).exists():
        with Path(path).open("rb") as f:
            user = _run_seconds(tomllib.load(f))
        for section, values in user.items():
            if isinstance(values, dict):
                cfg.setdefault(section, {}).update(values)
    if cfg["reply"]["mode"] not in MODES:
        raise ValueError('reply.mode 只能是 "review"、"delay" 或 "auto"')
    _check_platforms(cfg)
    return cfg


def _deep_merge(base: dict[str, Any], over: dict[str, Any]) -> None:
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = copy.deepcopy(v)


def effective_config(file_cfg: dict[str, Any], layers: list[dict[str, Any]]) -> dict[str, Any]:
    """默认值 < file_cfg < layers[0] < layers[1] ...，嵌套字典逐项合并；不改动入参。"""
    cfg = copy.deepcopy(DEFAULTS)
    _deep_merge(cfg, _run_seconds(file_cfg or {}))
    for layer in layers:
        _deep_merge(cfg, _run_seconds(layer or {}))
    return cfg


def merge_config(base: dict[str, dict[str, Any]], overrides: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """把界面保存的设置盖到文件配置上，返回新的字典。"""
    cfg = copy.deepcopy(base)
    for section, values in _run_seconds(overrides or {}).items():
        if isinstance(values, dict):
            cfg.setdefault(section, {}).update(copy.deepcopy(values))
    return cfg


# ---- 界面可改的设置及其校验 ----

Check = Callable[[Any], Any]


def _int(label: str, lo: int, hi: int) -> Check:
    def check(v: Any) -> int:
        if isinstance(v, bool):
            raise ValueError(f"{label}要填整数")
        try:
            n = int(str(v).strip())
        except (TypeError, ValueError):
            raise ValueError(f"{label}要填整数") from None
        if not lo <= n <= hi:
            raise ValueError(f"{label}要在 {lo} 到 {hi} 之间")
        return n
    return check


def _bool(label: str) -> Check:
    def check(v: Any) -> bool:
        if v is True or v is False:
            return v
        raise ValueError(f"{label}要选开或关")
    return check


def _text(label: str, max_len: int, allow_empty: bool = True, min_len: int = 0) -> Check:
    def check(v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError(f"{label}要填文字")
        v = v.strip()
        if not v and not allow_empty:
            raise ValueError(f"{label}不能为空")
        if len(v) > max_len:
            raise ValueError(f"{label}最多 {max_len} 个字")
        if v and len(v) < min_len:
            raise ValueError(f"{label}至少 {min_len} 个字")
        return v
    return check


def split_words(v: Any) -> list[str]:
    """把「a，b、c」或列表整理成去重的词表。"""
    if isinstance(v, str):
        v = re.split(r"[,，、;；\n]+", v)
    if not isinstance(v, list):
        raise ValueError("格式不对")
    out: list[str] = []
    for w in v:
        if not isinstance(w, str):
            raise ValueError("格式不对")
        w = w.strip()
        if w and w not in out:
            out.append(w)
    return out


def _words(label: str, max_items: int = 200, max_len: int = 30) -> Check:
    def check(v: Any) -> list[str]:
        try:
            out = split_words(v)
        except ValueError:
            raise ValueError(f"{label}格式不对") from None
        for w in out:
            if len(w) > max_len:
                raise ValueError(f"{label}里的「{w[:10]}…」太长，最多 {max_len} 个字")
        if len(out) > max_items:
            raise ValueError(f"{label}最多 {max_items} 个")
        return out
    return check


def _choice(label: str, options: tuple[str, ...]) -> Check:
    def check(v: Any) -> str:
        if v not in options:
            raise ValueError(f"{label}不对")
        return v
    return check


def _url(label: str) -> Check:
    def check(v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError(f"{label}要填网址")
        v = v.strip()
        if v and not re.match(r"^https?://[^\s]+$", v):
            raise ValueError(f"{label}要以 http:// 或 https:// 开头")
        if len(v) > 500:
            raise ValueError(f"{label}太长")
        return v
    return check


def _webhook_url(label: str) -> Check:
    """通知地址：除了网址格式，还先挡掉本机名字和字面上的内网 IP（服务器会去连它）。
    域名解析到哪里要发送时才知道，那一步由 notify.send_webhook 把关。"""
    base = _url(label)

    def check(v: Any) -> str:
        v = base(v)
        if v:
            from .notify import url_problem     # 用到时才导入：config 是最底层的模块，不在导入时依赖别的模块
            problem = url_problem(v)
            if problem:
                raise ValueError(problem)
        return v
    return check


EDITABLE: dict[str, dict[str, Check]] = {
    "reply": {
        "mode": _choice("回复模式", MODES),
        "delay_minutes": _int("延迟分钟数", 1, 1440),
        "max_chars": _int("回复字数上限", 10, 300),
        "persona": _text("人设与语气", 2000, allow_empty=False, min_len=2),
        "banned_words": _words("禁用词"),
        "auto_ratio": _int("自动回复比例", 10, 100),
        "min_plays": _int("播放量门槛", 0, 100_000_000),
    },
    "filter": {
        "flag_keywords": _words("转人工关键词"),
        "min_length": _int("最短评论字数", 1, 20),
    },
    "leads": {"intent_keywords": _words("线索关键词")},
    "notify": {"webhook_url": _webhook_url("通知地址")},
    "limits": {
        "per_hour": _int("每小时上限", 1, 200),
        "per_day": _int("每日上限", 1, 2000),
        "min_delay_sec": _int("最短间隔秒数", 0, 3600),
        "max_delay_sec": _int("最长间隔秒数", 0, 3600),
    },
    "sync": {
        "max_comment_age_days": _int("评论最长天数", 0, 365),
        "max_posts": _int("检查作品数", 1, 50),
        "page_interval_seconds": _int("页面同步间隔秒数", 60, 7200),
        "comment_pages": _int("评论区最多读几页", 1, 10),
        "reply_sub_comments": _bool("也回楼中楼"),
    },
    "run": {"interval_seconds": _int("同步间隔秒数", 10, 7200)},
}

# 改成按秒之前的键：没刷新的旧页面还会交上来。不悄悄换算（旧页面显示的是空白），请人刷新页面再改
LEGACY_PATCH_KEYS = {"run.interval_minutes": "页面是旧版本，请刷新页面后再保存"}
# 去掉了的设置：没刷新的旧页面还会交上来，不报错、直接丢掉（存了也没有地方用）
RETIRED_KEYS = frozenset({"limits.quiet_start", "limits.quiet_end"})


def validate_patch(patch: Any) -> dict[str, dict[str, Any]]:
    """校验界面提交的设置，返回整理后的值。不合法时抛 ValueError（中文提示）。"""
    if not isinstance(patch, dict):
        raise ValueError("设置格式不对")
    out: dict[str, dict[str, Any]] = {}
    for section, values in patch.items():
        if section not in EDITABLE or not isinstance(values, dict):
            raise ValueError(f"不能修改的设置：{section}")
        for key, v in values.items():
            if f"{section}.{key}" in RETIRED_KEYS:
                continue
            if f"{section}.{key}" in LEGACY_PATCH_KEYS:
                raise ValueError(LEGACY_PATCH_KEYS[f"{section}.{key}"])
            if key not in EDITABLE[section]:
                raise ValueError(f"不能修改的设置：{section}.{key}")
            out.setdefault(section, {})[key] = EDITABLE[section][key](v)
    return out


# 只有管理员能改的设置（"区.键"）：同步多频繁、每次看几个作品决定平台去视频号后台的请求量，太频繁会被风控。
ADMIN_ONLY_KEYS: tuple[str, ...] = ("run.interval_seconds", "sync.max_posts")
ADMIN_ONLY_SYNC = "只有管理员能改同步频率"


def validate_user_patch(patch: Any, *, admin: bool = False) -> dict[str, dict[str, Any]]:
    """用户层（user:<uid>）可覆盖的设置：检查规则与 validate_patch 相同；ADMIN_ONLY_KEYS 只有 admin=True 能改
    （下限照旧，例如同步间隔至少 10 秒）。"""
    if not admin and isinstance(patch, dict):
        for section, values in patch.items():
            if isinstance(values, dict) and any(f"{section}.{key}" in ADMIN_ONLY_KEYS for key in values):
                raise ValueError(ADMIN_ONLY_SYNC)
    return validate_patch(patch)


# 单个账号可以覆盖的设置（"区.键"）。run.interval_seconds：号的设置里谁都能给自己的号单独定同步间隔
# （范围照 EDITABLE 的 10–7200 秒），通用默认（user 层）仍只有管理员能改（ADMIN_ONLY_KEYS）。
ACCOUNT_EDITABLE: tuple[str, ...] = (
    "reply.mode", "reply.delay_minutes", "reply.persona", "reply.max_chars",
    "reply.banned_words", "reply.auto_ratio", "reply.min_plays",
    "limits.per_hour", "limits.per_day", "limits.min_delay_sec", "limits.max_delay_sec",
    "run.interval_seconds",
    "sync.page_interval_seconds", "sync.comment_pages", "sync.reply_sub_comments",
)


def validate_account_patch(patch: Any) -> dict[str, dict[str, Any]]:
    """账号层覆盖：只允许 ACCOUNT_EDITABLE 里的键，检查规则同 validate_patch。"""
    if not isinstance(patch, dict):
        raise ValueError("设置格式不对")
    for section, values in patch.items():
        if not isinstance(values, dict):
            raise ValueError(f"不能修改的设置：{section}")
        for key in values:
            if f"{section}.{key}" not in ACCOUNT_EDITABLE and f"{section}.{key}" not in RETIRED_KEYS:
                raise ValueError(f"不能单独设置：{section}.{key}")
    return validate_patch(patch)


def validate_persona(text: Any) -> str:
    """人设文字：去掉首尾空白后 2 到 2000 个字。"""
    return EDITABLE["reply"]["persona"](text)


def check_consistency(cfg: dict[str, dict[str, Any]]) -> None:
    if cfg["limits"]["max_delay_sec"] < cfg["limits"]["min_delay_sec"]:
        raise ValueError("最长间隔不能小于最短间隔")


def editable_view(cfg: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """界面设置页要显示的那部分配置。"""
    return {section: {key: cfg[section][key] for key in keys} for section, keys in EDITABLE.items()}
