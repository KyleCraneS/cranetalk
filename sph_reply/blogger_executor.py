"""评论博主的「服务器执行者」：平台服务器上的浏览器用使用者的抖音号／B站号，替他读别的博主的视频、发一级评论。

每台执行者是 helpers 里的一行（exec_kind = 'server_douyin' 或 'server_bilibili'，account_id 指向 accounts 里对应平台的号）。这里的后台线程对每台执行者
循环：进程内调 BloggerService.next_task，拿到任务就做，结果交给 scan_result / comment_result——和电脑小助手走的是同一批方法，
所以限额、间隔、每天上限、防重复、暂停都不用再写一遍。

安全规矩（写死在这里）：
- 同一条评论在一次 step 里最多调一次 send_comment；点了「发送」之后任何不确定都记「结果未确认」（unknown），绝不重发。
- 弹验证码：只停下（captcha 标记、暂停 24 小时、页面提示人工处理），不碰它、不重试。
- 登录失效：停下提示重新扫码，不用错号发评论。
- 第一期不回复热评：派到带 reply 的评论任务一律报失败（正常不会派到，兜底）。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from .blogger_service import BloggerService, MaterialLate, NotYours
from .blogger_store import BloggerStore
from .client import AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, NeedsManualCheck, RiskControl
from .platforms.douyin_web import DouyinWebClient
from .platforms.human_check import CaptchaError

_log = logging.getLogger("sph_reply.blogger_executor")

CAPTCHA_PAUSE = "平台弹了验证码，需要人工处理"
RISK_PAUSE = "平台要求安全验证或操作受限，已暂停 24 小时，请人工处理"
NO_REPLY_PHASE1 = "第一期不回复热评"
UNEXPECTED = "执行者出了意外，不知道评论发出去没有"
AFTER_TASK = 5.0                 # 做完一个任务，多久后再来问下一个（真正的间隔由 next_task 的限额控制）
AFTER_ERROR = 60.0
NAME_DEFER = 180.0               # 马上要看主页的博主最多等这么久让看主页顺手读名字，过了照样单独读
NAME_RETRY = 600.0              # 读博主名字失败后隔多久再试
AFTER_BLOCK = 300.0              # 登录失效、验证码：隔久一点再看（还会被暂停挡住）


NONCE_PLATFORMS = ("xiaohongshu",)       # 这些平台的客户端打开作品要带 nonce_id（小红书笔记的 xsec_token，看主页时存进库）


def _nonce(client: Any, nonce_id: Any) -> dict[str, str]:
    """小红书客户端多传 nonce_id=（服务重启后内存里的 token 没了，用库里存的）；别的平台不传，行为不变。"""
    if getattr(client, "platform", "") in NONCE_PLATFORMS and nonce_id:
        return {"nonce_id": str(nonce_id)}
    return {}


class AccountClients:
    """helper 行 → 这个号的网页客户端（每个号缓存一个，会话从库里解出来）。默认是抖音（DouyinWebClient）；
    别的平台传 platform（账号库里的平台名）和 factory(helper) → 客户端（客户端要有 import_session、release_browser）。
    账号重新扫码（session_saved_at 变了）就换一个新客户端、关掉旧的浏览器；账号解绑、转给别人、不是这个平台的号时 account_state 说 gone。"""

    def __init__(self, storage: Any, cipher: Any, pool: Any, *, platform: str = "douyin",
                 factory: Callable[[dict[str, Any]], Any] | None = None) -> None:
        self.storage, self.cipher, self.pool = storage, cipher, pool
        self.platform = platform
        self.factory = factory or (lambda helper: DouyinWebClient(self.pool))
        self._clients: dict[int, tuple[Any, Any]] = {}      # 账号 id → (会话保存时间, 客户端)

    def account_state(self, helper: dict[str, Any]) -> str:
        """ok｜gone（账号没了、解绑了、转给别人了、不是这个平台的号：这台执行者要停用）｜login_required（要重新扫码）。"""
        acct = self.storage.get_account(int(helper.get("account_id") or 0)) if helper.get("account_id") else None
        if (acct is None or acct.get("platform") != self.platform or acct.get("status") == "unbound"
                or int(acct.get("owner_id") or 0) != int(helper["owner_id"])):
            return "gone"
        return "ok" if acct.get("status") == "active" else "login_required"

    def __call__(self, helper: dict[str, Any]) -> Any:
        if self.pool is None:
            return None
        aid = int(helper.get("account_id") or 0)
        acct = self.storage.get_account(aid) if aid else None
        if acct is None or acct.get("platform") != self.platform or acct.get("status") != "active":
            return None
        stamp = acct.get("session_saved_at")
        have = self._clients.get(aid)
        if have is not None and have[0] == stamp:
            return have[1]
        if have is not None:                                  # 重新扫码过：旧客户端手上是旧登录，关掉它的浏览器
            self.forget(aid)
        state = self.storage.load_session(aid, self.cipher)
        if state is None:
            return None
        client = self.factory(helper)
        client.import_session(state)
        self._clients[aid] = (stamp, client)
        return client

    def forget(self, account_id: int) -> None:
        """丢掉缓存的客户端、关掉它的浏览器（下次重新读会话）。"""
        have = self._clients.pop(int(account_id), None)
        if have is not None:
            try:
                have[1].release_browser()
            except Exception:  # noqa: BLE001 —— 关不掉也不能影响停用
                pass


class ServerExecutor:
    def __init__(self, service: BloggerService, store: BloggerStore,
                 clients: dict[str, Callable[[dict[str, Any]], Any]], *,
                 clock: Callable[[], float] = time.time) -> None:
        """clients：执行者种类（exec_kind，如 server_douyin）→ 取这台执行者的网页客户端的函数。客户端要有
        list_videos(sec_uid, max_videos) -> (视频, 翻到底了吗) 和 send_comment(视频 id, 文字) -> {outcome, detail}，
        并抛 human_check.CaptchaError、client.* 里的那几种异常。加平台：写一个这样的客户端，在这里和
        blogger_service.SERVER_PLATFORMS 各加一行。"""
        self.service = service
        self.store = store
        self.clients = clients
        self.clock = clock
        self._name_deferred: dict[int, float] = {}       # 博主 id → 第一次因为「马上要看主页」而没单独读名字的时间
        self._name_retry: dict[int, float] = {}          # 博主 id → 这个时间之前不再读名字（读失败后隔 NAME_RETRY 秒）

    def client_for(self, helper: dict[str, Any]) -> Any:
        make = self.clients.get(str(helper.get("exec_kind") or ""))
        return make(helper) if make is not None else None

    def _say(self, level: str, msg: str) -> None:
        self.service._safe_log(level, msg)

    def step(self, helper: dict[str, Any]) -> float:
        """做一个任务，返回建议多少秒后再来。每次先复查账号：解绑、转给别人了就停用这台执行者（清掉缓存的客户端），
        不会再用这个号发评论；要重新扫码就停在「登录失效」；登录失效后每隔一会儿重新检查，重新扫码后自己恢复。"""
        hid = int(helper["id"])
        self.store.update_helper(hid, last_seen_at=int(self.clock()))
        make = self.clients.get(str(helper.get("exec_kind") or ""))
        check = getattr(make, "account_state", None)
        if callable(check):
            state = check(helper)
            if state == "gone":
                return self._stop(helper, make)
            if state == "login_required":
                self.service.set_server_state(hid, login=False)
                return AFTER_BLOCK
        client = self.client_for(helper)
        if client is None:
            self.service.set_server_state(hid, login=False)
            return AFTER_ERROR
        fresh = self.store.get_helper(hid) or helper
        if int(fresh["cert_trusted"]) == 0:                    # 登录失效过：重新检查，过了才继续
            if not self._recheck_login(fresh, client):
                return AFTER_BLOCK
            fresh = self.store.get_helper(hid) or fresh
        self._fill_name(fresh, client)
        fresh = self.store.get_helper(hid) or fresh
        # 客户端会收集素材就声明 material 能力：service 才会派素材任务（第一批只读热评和一行播放诊断）
        caps = frozenset({"material"}) if callable(getattr(client, "collect_material", None)) else frozenset()
        task = self.service.next_task(fresh, caps)
        kind = task.get("kind")
        if kind == "scan":
            return self._scan(fresh, client, task)
        if kind == "comment":
            return self._comment(fresh, client, task)
        if kind == "material":
            return self._material(fresh, client, task)
        return float(task.get("wait") or AFTER_ERROR) if kind == "idle" else AFTER_ERROR

    def _fill_name(self, helper: dict[str, Any], client: Any) -> None:
        """每轮在派任务之前顺手补一个还没有名字的博主（添加后不用等打开自动评论）：读博主主页上页面自己取回的用户资料。
        暂停、登录失效、弹过验证码时不做；读失败了这个博主隔 NAME_RETRY 秒再试；一轮最多读一个。
        开着自动评论、马上就要看主页的博主（刚添加的，next_scan_at 已到）先不单独读（最多等 NAME_DEFER 秒）：看主页时同一次打开就顺手读到名字，省一次开页面，
        名字也更快出来（单独读先失败、再等看主页，新博主要好几分钟才有名字）。"""
        read = getattr(client, "read_nickname", None)
        now = float(self.clock())
        if (not callable(read) or int(helper["paused_until"]) > now or int(helper["cert_trusted"]) == 0
                or int(helper["comment_ready"]) == 0):
            return
        hid = int(helper["id"])
        for b in self.store.nameless_bloggers(hid):
            bid = int(b["id"])
            if self._name_retry.get(bid, 0.0) > now:
                continue
            if int(helper["auto_enabled"]) and int(b.get("next_scan_at") or 0) <= now:
                first = self._name_deferred.setdefault(bid, now)
                if now - first < NAME_DEFER:              # 等看主页顺手读；万一迟迟没派到看主页，过了 NAME_DEFER 照样单独读
                    continue
            try:
                name = read(str(b["finder_username"]))
            except CaptchaError as e:
                self.service.keep_captcha_proof(hid, e.evidence)
                self.service.set_server_state(hid, captcha=False)
                self.service._pause(hid, CAPTCHA_PAUSE)
                return
            except AuthExpired:
                self.service.set_server_state(hid, login=False)
                return
            except Exception as e:  # noqa: BLE001 —— 读不到名字不影响别的：隔一会儿再试
                self._name_retry[bid] = now + NAME_RETRY
                self._say("warn", f"博主 {bid} 的名字没读到（{type(e).__name__}：{str(e)[:80]}），"
                                 f"{int(NAME_RETRY // 60)} 分钟后再试")
                return
            self.store.update_blogger(bid, nickname=str(name)[:100])
            self._name_retry.pop(bid, None)
            return

    def _stop(self, helper: dict[str, Any], make: Any) -> float:
        """账号没了、解绑了或转给别人了：停用这台执行者（没领走的评论退回草稿），清掉缓存的客户端。"""
        hid = int(helper["id"])
        self.service.revoke(hid)
        forget = getattr(make, "forget", None)
        if callable(forget):
            forget(int(helper.get("account_id") or 0))
        self._say("warn", f"服务器执行者 {hid} 的账号已解绑或转给别人，已停用")
        return AFTER_BLOCK

    def _recheck_login(self, helper: dict[str, Any], client: Any) -> bool:
        """登录失效之后：让客户端看一眼现在登录是不是有效了。有效就清掉失效标记返回 True。"""
        hid = int(helper["id"])
        check = getattr(client, "check_login", None)
        if not callable(check):
            return False
        try:
            check()
        except CaptchaError as e:
            self.service.keep_captcha_proof(hid, e.evidence)
            self.service.set_server_state(hid, captcha=False)
            self.service._pause(hid, CAPTCHA_PAUSE)
            return False
        except Exception:  # noqa: BLE001 —— 登录失效、浏览器出错：保持失效，下次再看
            return False
        self.service.set_server_state(hid, login=True)
        return True

    # ---- 看博主主页 ----

    def _scan(self, helper: dict[str, Any], client: Any, task: dict[str, Any]) -> float:
        hid, bid = int(helper["id"]), int(task["blogger_id"])

        def got_name(sec_uid: str, name: str) -> None:   # 打开主页一读到名字就写回，不等翻页、读完作品（那要一两分钟）
            try:
                if str(sec_uid) == str(task["username"]) and not (self.store.get_blogger(bid) or {}).get("nickname"):
                    self.store.update_blogger(bid, nickname=str(name)[:100])
            except Exception:  # noqa: BLE001 —— 写名字失败不影响看主页，看完后还会再写一次
                pass

        if hasattr(client, "on_nickname"):
            client.on_nickname = got_name
        try:
            videos, end = client.list_videos(str(task["username"]), int(task.get("max_videos") or 15))
        except CaptchaError as e:
            self.service.keep_captcha_proof(hid, e.evidence)
            return self._blocked_by_captcha(hid, str(e), lambda why: self.service.scan_result(
                helper, bid, ok=False, videos=[], error=why))
        except AuthExpired as e:
            self.service.set_server_state(hid, login=False)
            self.service.scan_result(helper, bid, ok=False, videos=[], error=str(e))
            return AFTER_BLOCK
        except RiskControl as e:                            # 平台风控（如 B站 -352／412）：暂停 24 小时，不重试
            self.service._pause(hid, RISK_PAUSE)
            self.service.scan_result(helper, bid, ok=False, videos=[], error=str(e) or RISK_PAUSE)
            return AFTER_BLOCK
        except BrowserBusyError:
            self.service.scan_result(helper, bid, ok=False, videos=[], error="浏览器正忙，下次再看")
            return AFTER_ERROR
        except ChannelsError as e:
            self.service.scan_result(helper, bid, ok=False, videos=[], error=str(e))
            return AFTER_ERROR
        except Exception as e:  # noqa: BLE001 —— 不让线程死
            self._say("error", f"服务器执行者 {hid} 看博主主页出了意外：{type(e).__name__}")
            self.service.scan_result(helper, bid, ok=False, videos=[], error="看主页出了意外")
            return AFTER_ERROR
        self.service.set_server_state(hid, login=True, captcha=True, browser=True)
        name = (getattr(client, "nicknames", None) or {}).get(str(task["username"]))     # 读主页时顺手记下的昵称
        if name and not (self.store.get_blogger(bid) or {}).get("nickname"):
            self.store.update_blogger(bid, nickname=str(name)[:100])
        self.service.scan_result(helper, bid, ok=True, videos=videos, reached_end=end)
        return AFTER_TASK

    # ---- 素材（读懂视频再评论）----

    def _material(self, helper: dict[str, Any], client: Any, task: dict[str, Any]) -> float:
        """读一个视频的素材交回 material_result。读不到、出意外就交一个什么都没有的结果（走 fallback：按文案写），
        不让这个视频卡在 busy 里等超时；弹验证码照旧停下、暂停。"""
        hid, vid = int(helper["id"]), int(task["video_id"])

        def hand_over(note: str, got: dict[str, Any] | None = None) -> None:
            got = got or {}
            try:
                self.service.material_result(
                    helper, vid, ok=bool(got), kind=str(got.get("kind") or "video"), frames=list(got.get("frames") or []),
                    audio=bytes(got.get("audio") or b""), audio_format=str(got.get("audio_format") or ""),
                    duration=int(got.get("duration") or 0), music=str(got.get("music") or ""),
                    comments=list(got.get("comments") or []), used=list(got.get("used") or []), note=note,
                    caption=str(got.get("caption") or ""))
            except (MaterialLate, NotYours):
                pass                                              # 已经超时退回或被别处处理了：不用再交

        try:
            # 音频默认不要：平台说要（配了语音识别）而且 cfg["server_audio"] 打开了才下；素材目录交给客户端放临时文件
            want_audio = bool(task.get("want_audio")) and bool(self.service.cfg.get("server_audio", False))
            extra = _nonce(client, task.get("nonce_id"))
            got = client.collect_material(str(task["object_id"]), want_audio, self.service.material_dir, **extra)
        except CaptchaError as e:
            self.service.keep_captcha_proof(hid, e.evidence)
            self.service.set_server_state(hid, captcha=False)
            self.service._pause(hid, CAPTCHA_PAUSE)
            hand_over(str(e))
            return AFTER_BLOCK
        except AuthExpired as e:
            self.service.set_server_state(hid, login=False)
            hand_over(str(e))
            return AFTER_BLOCK
        except Exception as e:  # noqa: BLE001 —— 读不到素材不影响别的：这个视频按文案写
            self._say("warn", f"视频 {vid} 的素材没读到（{type(e).__name__}）：{str(e)[:120]}")
            hand_over(f"读素材失败：{str(e)[:120]}")
            return AFTER_TASK
        note = str(got.get("note") or "")
        if note:
            self._say("info", f"视频 {vid} 素材：{note[:160]}")        # 播放诊断也记一条事件，方便从日志看
        self.service.set_server_state(hid, login=True, captcha=True, browser=True)
        hand_over(note, got)
        return AFTER_TASK

    # ---- 发评论 ----

    def _comment(self, helper: dict[str, Any], client: Any, task: dict[str, Any]) -> float:
        hid, cid = int(helper["id"]), int(task["comment_id"])
        done = lambda outcome, detail="": self.service.comment_result(helper, cid, outcome, detail)  # noqa: E731
        if task.get("reply"):
            done("failed", NO_REPLY_PHASE1)
            return AFTER_TASK
        try:
            got = client.send_comment(str(task["video"]["object_id"]), str(task["content"]),
                                      **_nonce(client, task["video"].get("nonce_id")))
        except CaptchaError as e:
            self.service.keep_captcha_proof(hid, e.evidence)
            self.service.set_server_state(hid, captcha=False)
            done("risk", str(e))
            return AFTER_BLOCK
        except RiskControl as e:                            # 平台风控：记风控、暂停 24 小时（comment_result 的 risk 会暂停）
            done("risk", str(e))
            return AFTER_BLOCK
        except NeedsManualCheck as e:                       # 点了「发送」但不知道发出去没有：绝不重发
            done("unknown", str(e))
            return AFTER_TASK
        except AuthExpired as e:
            self.service.set_server_state(hid, login=False)
            done("failed", str(e))
            return AFTER_BLOCK
        except (AlreadyReplied, BrowserBusyError, ChannelsError) as e:     # 都是「没发出」
            done("failed", str(e))
            return AFTER_TASK
        except Exception as e:  # noqa: BLE001 —— 不知道发出去没有：记结果未确认，不重发
            self._say("error", f"服务器执行者 {hid} 发评论 {cid} 出了意外：{type(e).__name__}")
            done("unknown", UNEXPECTED)
            return AFTER_TASK
        self.service.set_server_state(hid, login=True, captcha=True, browser=True)
        done(got["outcome"], got.get("detail", ""))
        note = str(got.get("note") or "")
        if note:                                             # 发送诊断（只有接口路径，不带评论内容）记一条事件
            self._say("info", f"服务器执行者 {hid} 发评论 {cid}：{note[:200]}")
        return AFTER_TASK

    def _blocked_by_captcha(self, hid: int, text: str, report: Callable[[str], Any]) -> float:
        """弹了验证码：标记、暂停 24 小时、告诉使用者人工处理。不重试。"""
        self.service.set_server_state(hid, captcha=False)
        self.service._pause(hid, CAPTCHA_PAUSE)
        report(text or CAPTCHA_PAUSE)
        return AFTER_BLOCK

    # ---- 线程 ----

    def run_forever(self, stop: threading.Event, interval: float = 5.0) -> None:
        due: dict[int, float] = {}
        while not stop.is_set():
            now = self.clock()
            try:
                helpers = self.store.list_server_helpers()
            except Exception as e:  # noqa: BLE001
                self._say("error", f"服务器执行者读不到执行者列表：{type(e).__name__}")
                helpers = []
            for helper in helpers:
                hid = int(helper["id"])
                try:
                    self.store.update_helper(hid, last_seen_at=int(now))      # 心跳：每轮都写，不等 step（step 间隔可能超过 90 秒）
                except Exception:  # noqa: BLE001
                    pass
                if due.get(hid, 0.0) > now:
                    continue
                try:
                    wait = self.step(helper)
                except Exception as e:  # noqa: BLE001 —— 一台出事不影响别的，线程不死
                    self._say("error", f"服务器执行者 {hid} 出了意外：{type(e).__name__}")
                    wait = AFTER_ERROR
                due[hid] = now + max(1.0, wait)
            stop.wait(interval)
