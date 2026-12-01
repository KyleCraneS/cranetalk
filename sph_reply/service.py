"""流程：同步评论、拟回复、发送，以及界面上的人工操作。"""
from __future__ import annotations

import hashlib
import inspect
import json
import logging
import random
import threading
import time
from typing import Any, Callable, Hashable, Protocol

from . import filters, generator, limiter
from .client import (AlreadyReplied, AuthExpired, BrowserBusyError, ChannelsError, IncompleteReplies,
                     NeedsManualCheck, RepliesUnreadable, RiskControl)
from .config import PLATFORMS
from .platforms.caps import PLATFORM_CAPS
from .store import IGNORED_REASON, UNCONFIRMED_REASON, Store

log = logging.getLogger("sph_reply.service")
WARN_EVERY = 600            # 同一类（地方＋账号＋异常类型）的「吞掉的异常」警告最多这么多秒记一条
_warned: dict[Hashable, float] = {}
_warned_lock = threading.Lock()
_warn_clock: Callable[[], float] = time.monotonic


def warn_throttled(logger: logging.Logger, key: Hashable, message: str, *args: Any) -> bool:
    """记一条 warning，但同一个 key 每 WARN_EVERY 秒最多一条（数据库一直写不进时不刷屏）。返回这次有没有记。
    调用方只传异常类型和账号 id 这类东西，不传评论内容、参数或异常原文（可能带着连线地址）。"""
    now = _warn_clock()
    with _warned_lock:
        last = _warned.get(key)
        if last is not None and 0 <= now - last < WARN_EVERY:
            return False
        _warned[key] = now
    logger.warning(message, *args)
    return True


OPEN =("pending", "drafted", "approved", "flagged", "failed")     # 还没回复、也没忽略（不含正在发送的）
NOT_SENT = OPEN + ("skipped",)
SENDING_MSG = "这条回复正在发送，来不及改了"
CHANGED_MSG = "这条评论的状态刚刚变了，请刷新后再试"
UNCONFIRMED = UNCONFIRMED_REASON
CONFIRMED_BY = "confirmed"      # 人在平台上看到了回复、标成已回复时写进 sent_by
REPLIED_ELSEWHERE = "已在别处回复"     # 号主已经在平台上回过：同步关掉、发送前查到，写的都是这个开头
REPLIED_ELSEWHERE_MSG = "这条已经有回复，看不到是谁回的，请到抖音里查看"   # 读不到楼中楼的平台：回复数大于 0 的新评论转人工（抖音的说法）


REPLIED_PREFIX = "这条已经有回复"      # 上面那句和「读不到是谁回的（原因）」那句共同的开头
REPLY_READS_PER_SYNC = 20             # 每次同步最多给几条「还没读过」的评论读楼中楼（client.list_replies）；没读到的下次接着读
REPLY_RETRIES_PER_SYNC = 3            # 读过但没读全的，每次同步最多重试几条（另算额度，不跟没读过的抢）
REPLY_FAILS_TO_STOP = 3               # 同一次同步连着读失败这么多次就不再请求，后面的直接记同一个原因（接口坏了时不连打）
UNRETURNED_WHY = "平台这次没返回这条评论"
# 作品的四个数：库里的列 ↔ 平台客户端给的键。客户端这次没给的，同步沿用库里的值
POST_STATS = (("read_count", "readCount"), ("like_count", "likeCount"), ("fav_count", "favCount"),
              ("forward_count", "forwardCount"))
UNKNOWN_COUNT_PREFIX = "看不到这条有没有回复"   # 平台没给回复数：不知道有没有人回过，转人工


def replied_elsewhere_msg(platform: str, why: str = "") -> str:
    """同上，平台名按这个号的平台取（抖音就是 REPLIED_ELSEWHERE_MSG）。
    why：读过楼中楼但读不全的原因；给了就换成「读不到是谁回的（原因）」，同步不再为它强制重拉。"""
    name = PLATFORMS.get(platform) or "平台"
    if why:
        return f"这条已经有回复，读不到是谁回的（{why.strip()[:60]}），请到{name}里查看"
    return REPLIED_ELSEWHERE_MSG.replace("抖音", name)


def unknown_count_msg(platform: str) -> str:
    """平台这次没给这条评论的回复数（或看不懂）：不知道号主回过没有，不拟稿、不发。"""
    name = PLATFORMS.get(platform) or "平台"
    return f"{UNKNOWN_COUNT_PREFIX}（{name}没给回复数），请到{name}里查看"


def _count_known(comment: dict[str, Any], platform: str = "douyin") -> bool:
    """回复数是不是知道的。只看读不到对话串的平台（抖音等，回复数是唯一的依据；没给／看不懂时是 None）；
    视频号的楼中楼随评论一起来，不靠回复数，一律按知道算。"""
    if PLATFORM_CAPS.get(platform, {}).get("thread_readback", True):
        return True
    return comment.get("replyCount", 0) is not None


class _ReplyReader:
    """同步时给「已经有回复、要知道是谁回的」评论读楼中楼（只有客户端有 list_replies 的平台，例如抖音）。

    分两档额度：还没读过的（新评论、原因正好是旧那句的）每次同步 REPLY_READS_PER_SYNC 条，
    读过没读全的重试 REPLY_RETRIES_PER_SYNC 条，互不相抢。返回回复列表（读全了）、错误文字（读不全），
    或 None（这次不读：额度用完、浏览器正忙；保持原来的说法，没读过的下次同步接着读）。
    接口整个读不了连着 REPLY_FAILS_TO_STOP 次后不再请求，后面的直接给同一个错误（原因就变了，不会每分钟为它们重拉）；
    单条评论自己没读全（IncompleteReplies）只算这一条失败，不算接口坏了。
    浏览器忙一次，这次同步就不再读。登录失效、要验证照常往外抛（和读评论一样，整次同步停下）。"""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.left = {"new": REPLY_READS_PER_SYNC, "retry": REPLY_RETRIES_PER_SYNC}
        self.fails = 0
        self.last_error = ""
        self.busy = False

    def __call__(self, cid: str, count: int, tier: str) -> list[dict[str, Any]] | str | None:
        if self.busy or self.left[tier] <= 0:
            return None
        if self.fails >= REPLY_FAILS_TO_STOP:
            return self.last_error
        self.left[tier] -= 1
        try:
            replies = self.client.list_replies(cid, count)
        except (AuthExpired, RiskControl):
            raise
        except BrowserBusyError:
            self.busy = True
            return None
        except IncompleteReplies as e:  # 这一条自己没读全：接口是好的，不连停
            self.fails = 0
            return str(e) or "没读全"
        except ChannelsError as e:
            replies = str(e)
        except Exception as e:          # 映射时遇到意外类型等：也按读失败转人工，不让这条评论这次漏掉；记一条日志
            warn_throttled(log, ("list_replies", type(e).__name__), "读楼中楼时遇到意外错误（%s），这条评论转人工",
                           type(e).__name__)
            replies = f"读取失败：{type(e).__name__}"
        if not isinstance(replies, list):
            self.fails += 1
            self.last_error = replies if isinstance(replies, str) and replies else "读取失败"
            return self.last_error
        self.fails = 0
        return replies


def _needs_replies(comment: dict[str, Any], row: dict[str, Any] | None, base: str) -> str | None:
    """这条评论要不要读楼中楼，要的话算哪一档额度：平台说有回复、手上的回复不够，而且是
    新评论或原因正好是旧那句（base）的转人工 → "new"；转人工「这条已经有回复…」但读过没读全 → "retry"。
    其余（已回复、已忽略、待发……）不读，省请求。"""
    if filters.to_int(comment.get("replyCount")) <= len(comment.get("levelTwoComment") or []):
        return None
    if row is None:
        return "new"
    if row["status"] != "flagged":
        return None
    reason = str(row.get("reason") or "")
    if reason == base:
        return "new"
    return "retry" if reason.startswith((REPLIED_PREFIX, UNKNOWN_COUNT_PREFIX)) else None


CHECKED_MSG = "已核对：微信那边没有这条回复，可以重新发送"
CONFIRM_MSG = ("上次发送的结果还没确认，微信那边可能已经有这条回复。"
               "先点「立即同步」核对；确定没有发出去，再确认重发")
REPLIES_UNREAD_CONFIRM = "{reason}。{earlier}号主没回过再发；号主回过就别发了，不然会变成两条回复"
EARLIER_UNCONFIRMED = "上次发送的结果还没确认，那条回复可能就是上次发出去的。"
MAYBE_SENT_CONFIRM = "这条以前点过发送，平台上可能已经有这条回复。先到平台里看；确定没有发出去，再确认重发"
REPLIED_ELSEWHERE_CONFIRM = "号主已经在平台上回过这条评论，再发就是这个号的第二条回复；确定还要再回，请再确认一次"
REWRITING_MSG = "这条回复正在改写，请等它写完"
SELF_SEEN = "self_username_seen"       # 设置项：已经确认微信会给号主自己的评论带账号 ID
REWRITE ={"short": "更简短，控制在 15 个字以内", "warm": "更热情亲切一些", "alt": "换一种说法，意思不变"}
WAIT_PLAYS = "等待作品播放量达到门槛"
EXAMPLE_POOL = 30        # 范例取最近这么多条，generate 每次随机抽 5 条（去 AI 味）
RECENT_OPENERS = 10      # 新回复的开头不和这个号最近这么多条撞
MAX_REPLY_CHARS = 500


class ActionError(Exception):
    """人工操作做不了。消息直接显示给使用者。"""


class NeedsConfirm(ActionError):
    """这一步有可能造成重复回复，要使用者明确再确认一次。

    kind 告诉页面确认的是哪一种（web 原样回成 409 的 confirm_kind）：
    - unconfirmed＝上次发送结果未确认、maybe_sent＝手动忽略但发过、replied_elsewhere＝号主已经回过（见 confirm_kind）：
      三种共用 confirm，再发时带 confirm 和页面确认过的种类（confirm_kind）；种类对不上就按新种类再抛一次；
    - replies_unread＝已经有回复、平台读不到是谁回的（使用者到平台里看过，再发带 confirm_replied），和上面三种互不顶替。"""

    def __init__(self, message: str, kind: str = "unconfirmed") -> None:
        super().__init__(message)
        self.kind = kind


class SentButNotRecorded(Exception):
    """回复已经发给微信，但没能写进数据库。这条留在「发送中」，绝不自动重发。"""


class Client(Protocol):
    nickname: str

    def list_posts(self, page_size: int = 20) -> list[dict[str, Any]]: ...
    def list_comments(self, export_id: str) -> list[dict[str, Any]]: ...
    def reply(self, export_id: str, comment: dict[str, Any], content: str) -> None: ...


# ---- 同步 ----

def post_title(post: dict[str, Any]) -> str:
    desc = post.get("desc")
    return (desc.get("description") or "").strip() if isinstance(desc, dict) else ""


def post_cover(post: dict[str, Any]) -> str:
    desc = post.get("desc")
    media = desc.get("media") if isinstance(desc, dict) else None
    if isinstance(media, list) and media and isinstance(media[0], dict):
        return media[0].get("coverUrl") or media[0].get("thumbUrl") or ""
    return ""


def thread_info(comment: dict[str, Any], self_nickname: str, self_username: str,
                strict: bool = False) -> tuple[list[dict[str, Any]], bool, bool]:
    """整理一条评论下面的回复。返回 (回复列表, 自己回过没有, 自己回复之后有没有人追问)。"""
    replies = []
    for sub in comment.get("levelTwoComment") or []:
        if not isinstance(sub, dict):
            continue
        replies.append({
            "id": str(sub.get("commentId") or ""),
            "nickname": sub.get("commentNickname") or "",
            "avatar": sub.get("commentHeadurl") or "",
            "content": sub.get("commentContent") or "",
            "created_at": filters.to_int(sub.get("commentCreatetime")),
            "is_self": filters.is_self(sub, self_nickname, self_username, strict),
        })
    replies.sort(key=lambda r: r["created_at"])
    return (replies, *_thread_flags(replies))


def _thread_flags(replies: list[dict[str, Any]]) -> tuple[bool, bool]:
    """按时间排好的对话串：(自己回过没有, 自己回复之后有没有人追问)。"""
    self_replied = followup = False
    for r in replies:
        if r.get("is_self"):
            self_replied, followup = True, False
        elif self_replied:
            followup = True
    return self_replied, followup


def _followup_flag(followup: bool, replies: list[dict[str, Any]], ack_replies: Any) -> int:
    """update_snapshot 会写进库里的追问标记（和它 SQL 里的 CASE 同一个规则）。"""
    return 1 if followup and len(replies) > int(ack_replies or 0) else 0


def _snapshot_changed(row: dict[str, Any], replies: list[dict[str, Any]], likes: int, followup: bool) -> bool:
    """库里存的和刚拉到的比，update_snapshot 写下去会不会有任何不同（raw_json 不算）。

    对话串整个比：每一条回复的 id、昵称、头像、内容、时间、是不是号主，任何一项不同都算变——自己的回复出现了、
    内容和稿子一不一样，都在里面。存着的对话串读不懂也算变。宁可多写一次，也不漏掉。"""
    return (row["replies"] is None or row["replies"] != replies
            or int(row["like_count"] or 0) != likes
            or int(row["followup"] or 0) != _followup_flag(followup, replies, row["ack_replies"]))


def _sync_existing(store: Store, comment: dict[str, Any], row: dict[str, Any], *, replies: list[dict[str, Any]],
                   self_replied: bool, followup: bool, likes: int, now: int, result: dict[str, Any],
                   can_write: Callable[[], bool] | None, can_check: bool = True) -> None:
    """已经在库里的评论（row 是 Store.comment_digest 的摘要）：对话串、点赞或追问变了才写回；
    核对发送结果每次都做，不看有没有变（例如「发送中」的回复一直没出现在对话串里，也要核对成「没发出去」）。

    核对的规则和以前逐条读整行时一样，状态和稿子来自这个作品同步开头读的摘要；真正改状态的仍然是条件更新，
    状态在这中间被别处改了，条件更新就不会成功。摘要里的状态本来就改不成的（已回复、已忽略）不再白发一句 UPDATE。"""
    cid = row["comment_id"]
    if _snapshot_changed(row, replies, likes, followup):
        store.update_snapshot(cid, raw=comment, replies=replies, like_count=likes, followup=followup)
    status = row["status"]
    unconfirmed = status == "sending" or (status == "failed" and row["reason"].startswith(UNCONFIRMED))
    if self_replied:
        mine = [r for r in replies if r["is_self"] and r["content"] == row["draft"]]
        if status in ("failed", "sending") and mine and store.transition(
                cid, ("failed", "sending"), "sent", sent_at=mine[-1]["created_at"] or now,
                sent_by=row["sent_by"] or "auto", reason="", send_after=None):
            # 上次发送的结果没确认（网络超时、写库失败），其实已经发出去了
            result["closed"] += 1
            if row["edited"] or not row["ai_draft"]:
                full = store.get(cid)           # 范例要评论原文（摘要里没有）
                if full is not None:
                    store.example_add(full["content"], row["draft"], cid, now=now)
        elif status in OPEN + ("sending",) and store.transition(cid, OPEN + ("sending",), "skipped",
                                                                 reason="已在别处回复", send_after=None):
            # 上面「改成已回复」的条件更新没成功也落到这里：摘要读完以后状态被别处改了（例如 AI 改写写完
            # failed→drafted、使用者重新批准），平台上却已经有我们发出的回复——照样关掉，绝不让它再被批准回第二次
            result["closed"] += 1
    elif unconfirmed and can_check and (can_write is None or can_write()):
        # 微信那边没有我们的回复：上次确实没发出去。交还给人，不自动重发。
        # can_check 为假的平台（读不到楼中楼）看不到我们的回复，「没看到」不等于「没发出」：不下这个结论
        # 多账号时只有持有租约才下这个结论：租约已经被接手的话，「发送中」可能是接手的程序正在发
        store.transition(cid, ("failed", "sending"), "failed", reason=CHECKED_MSG, send_after=None)


def classify_comment(cfg: dict[str, Any], comment: dict[str, Any], *, nick: str, user: str, strict: bool,
                     now: int, platform: str = "channels") -> tuple[str, str]:
    """一条评论按这个号现在的设置分类：新评论入库和「以前因超过天数被忽略」重新判断都走这里。"""
    status, reason = filters.classify(
        comment, self_nickname=nick, self_username=user, now=now, strict=strict,
        min_length=cfg["filter"]["min_length"],
        max_age_days=cfg["sync"]["max_comment_age_days"],
        flag_keywords=cfg["filter"]["flag_keywords"],
    )
    if status == "pending" and not _count_known(comment, platform):
        # 平台没给回复数：不知道号主回过没有（当成 0 就会直接发），转人工
        return "flagged", unknown_count_msg(platform)
    if status == "pending" and filters.to_int(comment.get("replyCount")) > 0 and not comment.get("repliesRead"):
        # 读不到楼中楼的平台：看不到是谁回的（可能号主已经在平台里回过），不自动拟稿、不发，转人工。
        # 楼中楼读全了（repliesRead）就不走这里：号主回过的上面已经是「已经回复过」，都是别人回的照常处理
        status, reason = "flagged", replied_elsewhere_msg(platform, str(comment.get("repliesError") or ""))
    return status, reason


def _recheck_replied(store: Store, cfg: dict[str, Any], comment: dict[str, Any], cid: str, row: dict[str, Any], *,
                     nick: str, user: str, strict: bool, now: int, result: dict[str, Any],
                     can_write: Callable[[], bool] | None, platform: str) -> None:
    """转人工「这条已经有回复」的评论这次读了楼中楼（或回复数已经变回 0）：按这次拉到的重新分类（与新评论同一套）。
    都是别人回的 → 待回复（算重新处理；人已经写了稿的改成待确认，不让 AI 稿盖掉）；读不全 → 只换成带原因的说法
    （之后不再为它强制重拉）。号主回过的不在这里：_sync_existing 已经把它关成「已在别处回复」。
    条件更新，多账号时只有持有租约才改。"""
    if can_write is not None and not can_write():
        return
    status, reason = classify_comment(cfg, comment, nick=nick, user=user, strict=strict, now=now, platform=platform)
    if (status, reason) == ("flagged", row["reason"]):
        return
    if status == "pending":
        full = store.get(cid)           # 现读一次稿：读楼中楼期间人可能刚存了稿（摘要是作品开头读的）
        if str((full or row).get("draft") or "").strip():
            status = "drafted"
    if store.transition(cid, ("flagged",), status, reason=reason) and status in ("pending", "drafted"):
        result["revived"] += 1


def _mark_unreturned_replied(store: Store, export_id: str, comments: list[Any], base: str, platform: str, *,
                             can_write: Callable[[], bool] | None) -> None:
    """为「原因正好是旧那句」强制重拉成功之后，这个作品下这类评论这次平台没返回（评论被删，或太老落在翻页上限之外）：
    换成另一句仍转人工的说法，下次同步就不再为它们强制重拉（和 _mark_missing 同一个道理）。"""
    if can_write is not None and not can_write():
        return
    returned = {str(c.get("commentId") or "") for c in comments if isinstance(c, dict)}
    for cid in store.ids_with_reason(export_id, "flagged", base):
        if cid not in returned:
            store.transition(cid, ("flagged",), "flagged", reason=replied_elsewhere_msg(platform, UNRETURNED_WHY))


def _new_row(cfg: dict[str, Any], comment: dict[str, Any], cid: str, *, export_id: str, title: str, nick: str,
             user: str, strict: bool, now: int, replies: list[dict[str, Any]], likes: int,
             followup: bool, platform: str = "channels") -> dict[str, Any]:
    """新评论分类，返回 Store.add / add_many 要的一笔。"""
    status, reason = classify_comment(cfg, comment, nick=nick, user=user, strict=strict, now=now, platform=platform)
    content = comment.get("commentContent") or ""
    lead = [] if filters.is_self(comment, nick, user, strict) else \
        filters.detect_lead(content, cfg["leads"]["intent_keywords"])
    return dict(comment_id=cid, export_id=export_id, video_title=title,
                nickname=comment.get("commentNickname") or "", content=content,
                created_at=filters.to_int(comment.get("commentCreatetime")),
                status=status, reason=reason, raw=comment, seen_at=now,
                avatar=comment.get("commentHeadurl") or "", replies=replies, like_count=likes,
                followup=followup, lead=lead)


def _revive(store: Store, cfg: dict[str, Any], comment: dict[str, Any], cid: str, old_reason: str, *, nick: str,
            user: str, strict: bool, now: int, result: dict[str, Any], can_write: Callable[[], bool] | None,
            platform: str) -> None:
    """以前因为「超过 N 天」被忽略的评论，用平台这次拉到的最新数据按现在的设置重新分类（与新评论同一套）。
    不再是忽略的（待回复 / 转人工）才算重新处理；仍是忽略但原因变了（例如号主已经回过）只换原因，免得下次又重拉；
    仍然超过天数的不动。条件更新：状态在这中间被别处改了就不会覆盖。多账号时只有持有租约才改。"""
    if can_write is not None and not can_write():
        return
    status, reason = classify_comment(cfg, comment, nick=nick, user=user, strict=strict, now=now, platform=platform)
    if status != "skipped":
        if store.transition(cid, ("skipped",), status, reason=reason):
            result["revived"] += 1
    elif reason != old_reason and not filters.is_age_reason(reason):
        store.transition(cid, ("skipped",), "skipped", reason=reason)


def _mark_missing(store: Store, cfg: dict[str, Any], export_id: str, comments: list[Any], *, now: int,
                  can_write: Callable[[], bool] | None) -> None:
    """强制重拉成功之后，库里这个作品下「因天数被忽略、按现在的设置本该重新判断」、这次平台却没返回的评论
    （评论被删，或太老落在翻页上限之外）：把原因改成「平台上没找到……」，下次同步就不会再为它们强制重拉。
    拉评论出错的作品不会走到这里（原因不改，下次照常重试）。"""
    if can_write is not None and not can_write():
        return
    returned = {str(c.get("commentId") or "") for c in comments if isinstance(c, dict)}
    for row in store.revivable_in_post(export_id, cfg["sync"]["max_comment_age_days"], now):
        if row["comment_id"] not in returned:
            store.transition(row["comment_id"], ("skipped",), "skipped",
                             reason=f"平台上没找到这条评论（以前因{row['reason']}被忽略）")


def _insert_new(store: Store, rows: list[dict[str, Any]], result: dict[str, Any]) -> None:
    """新评论批量写进去（每批一句 INSERT）。整批写不进（例如某一条有问题）就逐条再写一次：
    坏的那条记 bad，不拖累别的；已经写进去的那几批会被跳过，不会重复。"""
    if not rows:
        return
    try:
        store.add_many(rows)
        done = rows
    except Exception as e:
        # 整批写不进不让同步失败，但不能悄悄吞掉：限频记一条（只记异常类型和账号 id，不记评论内容）
        aid = getattr(store, "account_id", None)
        warn_throttled(log, ("insert_new", aid, type(e).__name__),
                       "账号 %s 同步时新评论整批写入失败（%s），已改成逐条写入", aid, type(e).__name__)
        done = []
        for row in rows:
            try:
                store.add(**row)
            except Exception:
                result["bad"] += 1
            else:
                done.append(row)
    for row in done:
        result["new"] += 1
        result[row["status"]] += 1
        result["leads"] += 1 if row["lead"] else 0


def _thread_read_by_client(comment: dict[str, Any]) -> bool:
    """客户端自己读过（读全、读失败、或额度用完推迟）这条评论的楼中楼：带了这三个标记之一就不再让 _ReplyReader 重读。"""
    return bool(comment.get("repliesRead") or comment.get("repliesError") or comment.get("repliesDeferred"))


def _sync_post(store: Store, cfg: dict[str, Any], export_id: str, title: str, comments: list[Any], *, nick: str,
               user: str, strict: bool, now: int, result: dict[str, Any],
               can_write: Callable[[], bool] | None, can_check: bool = True, platform: str = "channels",
               read_replies: _ReplyReader | None = None) -> None:
    """处理一个作品拉回来的评论：先一句读出这个作品已有评论的摘要（不读 raw_json），
    已有的刷新对话串（变了才写）、核对发送结果；新的分类后批量入库。
    read_replies（读楼中楼的平台才有）：要知道是谁回的评论先读楼中楼，读全了填进 levelTwoComment。"""
    known = store.comment_digest(export_id)
    items: list[tuple[str, dict[str, Any]]] = []
    for comment in comments:
        if not isinstance(comment, dict):
            result["bad"] += 1
            continue
        cid = str(comment.get("commentId") or "")
        if cid:
            items.append((cid, comment))
    unknown = sorted({cid for cid, _ in items if cid not in known})
    if unknown:
        # 这个作品的摘要里没有的，再按 ID 找一次：在别的作品下已经有了（极少见），或别的程序刚写进去的，
        # 都照「已有的」处理（刷新、核对），和以前逐条按 ID 读的时候一样
        known.update(store.comment_digest_by_ids(unknown))
    fresh: list[dict[str, Any]] = []
    queued: set[str] = set()
    base = replied_elsewhere_msg(platform)
    for cid, comment in items:
        try:
            row = known.get(cid)
            reply_count = filters.to_int(comment.get("replyCount"))
            tier = (_needs_replies(comment, row, base)
                    if read_replies is not None and (row is not None or cid not in queued)
                    and not _thread_read_by_client(comment) else None)
            if tier is not None:
                got = read_replies(cid, reply_count, tier)
                if isinstance(got, list):
                    comment["levelTwoComment"], comment["repliesRead"] = got, True
                elif got is not None:
                    comment["repliesError"] = got
            known_count = _count_known(comment, platform)
            replies, self_replied, followup = thread_info(comment, nick, user, strict)
            if (read_replies is not None and row is not None and not replies and row.get("replies")
                    and (reply_count > 0 or not known_count) and not comment.get("repliesRead")):
                # 这次没读楼中楼（评论列表本来就不带）：沿用库里存的对话串，不拿空的盖掉
                replies = row["replies"]
                self_replied, followup = _thread_flags(replies)
            likes = filters.to_int(comment.get("commentLikeCount"))
            if row is not None:
                _sync_existing(store, comment, row, replies=replies, self_replied=self_replied, followup=followup,
                               likes=likes, now=now, result=result, can_write=can_write, can_check=can_check)
                if row["status"] == "skipped" and filters.is_age_reason(row["reason"]):
                    _revive(store, cfg, comment, cid, row["reason"], nick=nick, user=user, strict=strict, now=now,
                            result=result, can_write=can_write, platform=platform)
                elif (read_replies is not None and row["status"] == "flagged" and not self_replied
                      and str(row["reason"]).startswith((REPLIED_PREFIX, UNKNOWN_COUNT_PREFIX))
                      and (comment.get("repliesRead") or comment.get("repliesError")
                           or not known_count or reply_count <= 0)):
                    # 读了楼中楼（成功或失败）、回复数明确是 0（回复被删）、或回复数没给：重新判断。
                    # 回复数没给的不算 0，重判成「看不到这条有没有回复」仍转人工，原因变了也就不再为它强制重拉
                    _recheck_replied(store, cfg, comment, cid, row, nick=nick, user=user, strict=strict,
                                     now=now, result=result, can_write=can_write, platform=platform)
            elif cid not in queued:             # 同一次拉回来重复出现的新评论只写一次
                queued.add(cid)
                fresh.append(_new_row(cfg, comment, cid, export_id=export_id, title=title, nick=nick, user=user,
                                      strict=strict, now=now, replies=replies, likes=likes, followup=followup,
                                      platform=platform))
        except (AuthExpired, RiskControl):
            raise                   # 读楼中楼时登录失效、要验证：和读评论一样整次停下
        except Exception:
            result["bad"] += 1      # 一条坏数据不拖累整次同步
    _insert_new(store, fresh, result)


def image_jobs(comments: list[Any]) -> list[tuple[str, list[str]]]:
    """拉到的评论（连同楼中楼）里带图的：[(评论 id, [图片地址…])]。抖音、小红书的客户端把评论里的图片、贴纸填在 images。"""
    out: list[tuple[str, list[str]]] = []
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        for item in [comment, *(s for s in comment.get("levelTwoComment") or [] if isinstance(s, dict))]:
            cid = str(item.get("commentId") or "")
            urls = [u for u in item.get("images") or [] if isinstance(u, str) and u]
            if cid and urls:
                out.append((cid, urls))
    return out


def sync(client: Client, store: Store, cfg: dict[str, Any], now: int | None = None,
         force: bool = False, can_write: Callable[[], bool] | None = None,
         images: list[tuple[str, list[str]]] | None = None) -> dict[str, Any]:
    """拉最近作品的评论：新评论入库并分类，旧评论刷新对话串。

    作品的评论数和上次拉取时一样就不重复拉，force=True 时全部重拉。
    某个作品的评论拉不到不影响别的作品：它的 exportId 记在结果的 failed 里，下次同步一定重拉，
    调用方在那之前不该自动发这个作品下的回复（不知道有没有人已经回过）。登录失效照旧抛 AuthExpired。
    can_write（多账号引擎传它的租约检查）：为假时不把「发送中」核对成「没发出去」。不给就一直可以。
    images（给了才填）：这次拉到的评论里带图的，[(评论 id, [图片地址…])]。平台的图片地址几个小时就过期，
    调用方趁现在存一份（comment_images.Keeper）；这里不下载，同步拿着引擎的锁，不能等网络。

    少打库：作品「上次拉到第几条」开头一句读完；每个拉了评论的作品一句读出已有评论的摘要（不读 raw_json），
    已有的评论只有对话串、点赞或追问变了才写回；新评论批量写入；「拉到第几条」没变就不再写；作品资料没变也不写。
    """
    now = int(now if now is not None else time.time())
    nick = client.nickname
    user = getattr(client, "finder_username", "")
    can_check = bool(PLATFORM_CAPS.get(getattr(client, "platform", "channels"), {}).get("thread_readback", True))
    result: dict[str, Any] = {"posts": 0, "fetched": 0, "new": 0, "pending": 0, "skipped": 0, "flagged": 0,
                              "closed": 0, "revived": 0, "leads": 0, "bad": 0, "failed": [], "error": "", "error_code": None}
    fetched: list[tuple[str, str, int | None, list[Any], bool]] = []
    # 以前因为「超过 N 天」被忽略、按现在的设置已经不算超过的评论所在的作品：不管评论数变没变都重拉，
    # 用平台这次给的最新数据重新判断（库里存的旧评论可能已经过期，例如号主后来在平台里回过）。
    # 不在最近作品里的不拉、评论保持原样
    # 多账号时没持有租约就不做（不会更新，白拉）
    revive_posts = (store.revivable_exports(cfg["sync"]["max_comment_age_days"], now)
                    if can_write is None or can_write() else set())
    # 读得了楼中楼的平台：原因正好是「看不到是谁回的」那句的转人工评论（还没读过楼中楼）所在的作品也重拉，
    # 读一次楼中楼重新判断。读过一次（成功或失败）原因就变了，不再为它强制重拉
    platform = getattr(client, "platform", "channels")
    reader = _ReplyReader(client) if callable(getattr(client, "list_replies", None)) else None
    recheck_posts = (store.exports_with_reason("flagged", replied_elsewhere_msg(platform))
                     if reader is not None and (can_write is None or can_write()) else set())
    known = store.post_map()            # 改动之前的「上次拉到第几条」：一句读完，不再每个作品各读一次
    listed: set[str] = set()            # 这轮最新作品
    for post in client.list_posts(cfg["sync"]["max_posts"]):
        if not isinstance(post, dict) or not post.get("exportId"):
            continue
        export_id = str(post["exportId"])
        listed.add(export_id)
        result["posts"] += 1
        count = filters.to_int(post["commentCount"]) if "commentCount" in post else None
        before = known.get(export_id)
        checked = before["checked_count"] if before is not None else None
        title = post_title(post)
        info = {"title": title, "cover_url": post_cover(post), "create_time": filters.to_int(post.get("createTime")),
                "comment_count": count or 0}
        # 播放、赞、收藏、转发：平台这次没给（例如抖音那几个数另一个接口没读到）就沿用库里的，不写成 0
        for col, key in POST_STATS:
            info[col] = filters.to_int(post[key]) if key in post else int((before or {}).get(col) or 0)
        # 15 秒一轮：作品资料（标题、评论数、播放量……）一样就不再写库
        if before is None or any(before.get(k) != v for k, v in info.items()):
            store.upsert_post(export_id, **info, now=now)
        if count == 0:
            if before is None or checked != 0:
                store.set_post_checked(export_id, 0)
            continue
        if (not force and count is not None and before is not None and checked == count
                and export_id not in revive_posts and export_id not in recheck_posts):
            continue
        try:
            comments = client.list_comments(export_id)
        except (AuthExpired, RiskControl):
            raise
        except ChannelsError as e:
            result["failed"].append(export_id)
            if not result["error"]:
                result["error"], result["error_code"] = str(e), e.code
            store.set_post_checked(export_id, None)         # 下次同步不管评论数变没变都重拉
            continue
        result["fetched"] += 1
        # 已经记着同一个数（全量同步时多半如此）就不再写：同步拿着引擎的发送锁，这中间没有别处会改它
        stale = before is None or checked != count
        fetched.append((export_id, title, count, comments if isinstance(comments, list) else [], stale))

    # 微信给号主自己的评论带不带账号 ID？见到一次就记下来，此后只认 ID，不再被同名昵称骗
    strict = bool(store.get_setting(SELF_SEEN, False))
    if not strict and any(isinstance(c, dict) and filters.has_self_username(c, user)
                          for _, _, _, comments, _ in fetched for c in comments):
        strict = True
        store.set_setting(SELF_SEEN, True)

    for export_id, title, count, comments, stale in fetched:
        _sync_post(store, cfg, export_id, title, comments, nick=nick, user=user, strict=strict, now=now,
                   result=result, can_write=can_write, can_check=can_check, platform=platform,
                   read_replies=reader)
        if export_id in revive_posts:
            _mark_missing(store, cfg, export_id, comments, now=now, can_write=can_write)
        if export_id in recheck_posts:
            _mark_unreturned_replied(store, export_id, comments, replied_elsewhere_msg(platform), platform,
                                     can_write=can_write)
        if stale:
            store.set_post_checked(export_id, count)
        if images is not None:
            images.extend(image_jobs(comments))     # 读过楼中楼的已经填进 levelTwoComment
    _backfill_post_times(client, store, known, listed, can_write)
    return result


def _backfill_post_times(client: Client, store: Store, known: dict[str, dict[str, Any]], listed: set[str],
                         can_write: Callable[[], bool] | None) -> None:
    """库里这个号发布时间还是 0、又不在这轮最新作品里的作品，交给客户端低频往后翻作品列表补时间（目前只有抖音会）。
    只改这些已有作品的发布时间；没持有租约不做。出什么错（含登录失效、要验证）都不让这轮同步失败：
    这一轮的评论已经写进库，同步一抛异常，引擎就不做这轮的收尾（存评论图片、记没拉到的作品、拟稿）；
    真掉线时下一轮读作品列表照样会报出来。要验证可能只在往后翻页时出现（第一页、评论都正常），所以另记一条
    使用者看得到的事件（客户端隔几个小时才再翻，事件不会刷屏）；别的错误只记程序日志。"""
    backfill = getattr(client, "backfill_post_times", None)
    if not callable(backfill) or (can_write is not None and not can_write()):
        return
    missing = {eid for eid, row in known.items() if eid not in listed and not filters.to_int(row.get("create_time"))}
    if not missing:
        return
    try:
        found = backfill(missing)
    except RiskControl:
        store.log("warn", "补作品发布时间时平台要求验证，补时间先暂停几个小时；如果评论同步也提示要验证，请到平台的创作者中心处理")
        return
    except Exception as e:  # noqa: BLE001 - 补时间只是显示用，出什么错都不该让这轮同步失败
        warn_throttled(log, ("backfill_post_times", store.account_id, type(e).__name__),
                       "账号 %s 补作品发布时间时出错（%s），下次再试", store.account_id, type(e).__name__)
        return
    for eid, ts in (found or {}).items():
        if eid in missing and filters.to_int(ts) > 0:
            store.set_post_create_time(eid, filters.to_int(ts))


def park_interrupted(store: Store, manual: bool = False) -> int:
    """把停在「发送中」的回复交给人处理：发到一半程序就停了，不知道微信收到没有。

    只能在确定没有任何发送正在进行时调用（程序刚启动，或者拿着发送锁）。
    manual：这个平台读不到楼中楼，同步核对不了，要请人到平台里看。
    """
    reason = (f"{UNCONFIRMED}：上次发送被中断。同步没法自动核对，请到平台里查看这条评论有没有回复，确认没发出再重发"
              if manual else
              f"{UNCONFIRMED}：上次发送被中断。下次同步会核对微信那边有没有这条回复，确认没发出再重发")
    count = 0
    for row in store.by_status("sending"):
        if store.transition(row["comment_id"], ("sending",), "failed", send_after=None, reason=reason):
            store.set_post_checked(row["export_id"], None)
            count += 1
    return count


# ---- 拟稿 ----

def _bucket(comment_id: str) -> int:
    """把评论 ID 稳定地映射到 0–99，用来按比例抽取。"""
    return int(hashlib.sha1(comment_id.encode("utf-8")).hexdigest(), 16) % 100


def draft(store: Store, cfg: dict[str, Any], completer: generator.Completer | None,
          rng: random.Random | None = None, now: int | None = None,
          current_mode: Callable[[], str] | None = None) -> dict[str, int]:
    """给待拟稿的评论写回复。

    review 模式停在「待确认」；delay 模式排到 N 分钟后发；auto 模式立刻进发送队列。
    拟稿期间使用者如果已经亲手处理了这条评论，拟稿结果作废。
    current_mode 用来在每条回复拟好时再问一次当前模式：拟稿可能要几秒，期间使用者可能已经切到「我确认后发」。
    """
    now = int(now if now is not None else time.time())
    reply = cfg["reply"]
    mode = reply["mode"]
    result = {"drafted": 0, "scheduled": 0, "flagged": 0, "skipped": 0, "waiting": 0, "errors": 0}
    rules = store.rules(enabled_only=True)
    examples = store.examples(EXAMPLE_POOL)     # generate 每次从里面随机抽几条（去 AI 味）
    recent = store.recent_drafts(RECENT_OPENERS)
    quick = [q["text"] for q in store.quick_replies()]
    reply_cfg = {**reply, "fallback_templates": quick or reply["fallback_templates"]}
    failures = 0
    # 作品的播放量开头一句读成字典（以前每条待拟稿的评论各读一次作品）。没设播放量门槛就用不到，不读
    posts = store.post_map() if reply["min_plays"] > 0 else {}

    for row in store.by_status("pending"):
        cid = row["comment_id"]
        post = posts.get(row["export_id"])
        if reply["min_plays"] > 0 and post is not None and post["read_count"] < reply["min_plays"]:
            result["waiting"] += 1
            if row["reason"] != WAIT_PLAYS:
                store.transition(cid, ("pending",), "pending", reason=WAIT_PLAYS)
            continue
        matched = generator.match_rules(row["content"], rules)
        if (mode != "review" and reply["auto_ratio"] < 100 and not matched and not row["lead"]
                and _bucket(cid) >= reply["auto_ratio"]):
            if store.transition(cid, ("pending",), "skipped", reason="按回复比例跳过"):
                result["skipped"] += 1
            continue
        try:
            outcome, text = generator.generate(row["video_title"], row["content"], reply_cfg, completer, rng,
                                               rules=matched, examples=examples, recent=recent)
        except Exception as e:      # AI 接口出错：留在待拟稿，下次再试
            result["errors"] += 1
            failures += 1
            store.transition(cid, ("pending",), "pending", reason=f"拟稿失败：{e}")
            if failures >= 2:
                break               # AI 多半不通，别一条条等超时
            continue
        if outcome != "ok":
            if store.transition(cid, ("pending",), "flagged", reason=text):
                result["flagged"] += 1
            continue
        rule_id = matched[0]["id"] if matched else None
        if current_mode is not None:
            mode = current_mode()
        if mode == "review":
            target, after, key = "drafted", None, "drafted"
        else:
            target, key = "approved", "scheduled"
            after = now + (reply["delay_minutes"] * 60 if mode == "delay" else 0)
        if store.transition(cid, ("pending",), target, draft=text, ai_draft=text, edited=0, reason="",
                            send_after=after, rule_id=rule_id):
            recent = [text, *recent][:RECENT_OPENERS]
            # 写进去之后再问一次模式：就在这一瞬间切到「我确认后发」的话，这条也要退回去等确认
            if (target == "approved" and current_mode is not None and current_mode() == "review"
                    and store.transition(cid, ("approved",), "drafted", send_after=None)):
                mode, key = "review", "drafted"
            result[key] += 1
            if rule_id is not None:
                store.rule_hit(rule_id)
    return result


# ---- 发送 ----

def _takes_person_checked(client: Client) -> bool:
    """客户端的 reply 认不认 person_checked。读得到楼中楼的平台（视频号、演示）用不着这个确认，不传给它。"""
    try:
        params = inspect.signature(client.reply).parameters.values()
    except (TypeError, ValueError):
        return False
    # 带 **kwargs 的包装也算认：多传一个参数最多在调用时报 TypeError，那时还没发
    return any(p.name == "person_checked" or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def send_claimed(client: Client, store: Store, row: Any, now: int, sent_by: str = "auto",
                 person_checked: bool = False) -> None:
    """发出一条已经认领（状态为 sending）的回复并记账。

    微信那边失败时抛 ChannelsError / AuthExpired / 其他异常，由调用方决定状态。
    微信收下了但写库失败时抛 SentButNotRecorded：这条留在 sending，不会被任何地方再发一次。
    person_checked：使用者看过平台、确认号主没回过（只有人工发送会传；只有读不到楼中楼的平台客户端认这个参数）。
    """
    extra = {"person_checked": True} if person_checked and _takes_person_checked(client) else {}
    client.reply(row["export_id"], json.loads(row["raw_json"]), row["draft"], **extra)
    try:
        store.set_status(row["comment_id"], "sent", sent_at=now, sent_by=sent_by, reason="", send_after=None,
                         draft=row["draft"])
    except Exception as e:
        raise SentButNotRecorded(str(e)) from e
    try:
        if row["edited"] or not row["ai_draft"]:
            # 使用者改过或亲手写的回复，留作 AI 的范例
            store.example_add(row["content"], row["draft"], row["comment_id"], now=now)
        who = "自动回复" if sent_by == "auto" else "手动回复"
        store.log("info", f"{who} {row['nickname']}：{row['draft']}", now)
    except Exception:
        pass        # 已经发出并记为已发送；范例和日志没写成不影响正确性


def fail_reason(error: Exception) -> str:
    """把发送失败的原因写成给人看的话。网络层面的失败不知道微信收到没有，要明说。"""
    if isinstance(error, NeedsManualCheck):
        return f"{UNCONFIRMED}：{error}"
    if isinstance(error, ChannelsError):
        if error.code is None:
            return f"{UNCONFIRMED}：{error}。下次同步会核对微信那边有没有这条回复，确认没发出再重发"
        return str(error)
    return f"发送出错：{error}"


def mark_failed(store: Store, row: Any, error: Exception, now: int) -> str:
    """把一条认领过的回复记为发送失败。结果未确认时，让下次同步重新拉这个作品的评论来核对。
    发送前查到号主已经回过（AlreadyReplied，不含读不到楼中楼的 RepliesUnreadable）不算失败：关成「已在别处回复」。"""
    if isinstance(error, AlreadyReplied) and not isinstance(error, RepliesUnreadable):
        reason = f"{REPLIED_ELSEWHERE}：发送前查到号主已经回过，这次没发"
        store.transition(row["comment_id"], ("sending",), "skipped", reason=reason, send_after=None)
        try:
            store.log("info", f"发送前查到号主已经回过 {row['nickname']}，没发：{error}", now)
        except Exception:
            pass
        return reason
    reason = fail_reason(error)
    store.transition(row["comment_id"], ("sending",), "failed", reason=reason, send_after=None)
    if not isinstance(error, ChannelsError) or error.code is None:
        store.set_post_checked(row["export_id"], None)
    try:
        store.log("error", f"回复 {row['nickname']} 失败：{reason}", now)
    except Exception:
        pass
    return reason


def send_one(client: Client, store: Store, row: Any, now: int, sent_by: str = "auto") -> None:
    """认领并发出一条回复（简化入口）。认领不到说明别处已经在处理这条。"""
    if not store.transition(row["comment_id"], (row["status"],), "sending"):
        raise ActionError(CHANGED_MSG)
    send_claimed(client, store, store.get(row["comment_id"]), now, sent_by)


def send(client: Client, store: Store, cfg: dict[str, Any], *,
         sleep: Callable[[float], None] = time.sleep,
         clock: Callable[[], float] = time.time,
         rng: random.Random | None = None,
         max_count: int | None = None,
         hold_posts: tuple[str, ...] | list[str] = ()) -> dict[str, Any]:
    """把到了时间的回复按限速一条条发出（命令行用）。登录失效时抛 AuthExpired。

    hold_posts：这些作品的评论刚才没拉到，它们下面的回复先不发。
    """
    rng = rng or random.Random()
    limits = cfg["limits"]
    result: dict[str, Any] = {"sent": 0, "failed": 0, "refused": 0, "stopped": ""}
    rows = [r for r in store.due(int(clock())) if r["export_id"] not in hold_posts]
    for i, row in enumerate(rows):
        if max_count is not None and result["sent"] >= max_count:
            break
        now = int(clock())
        ok, why = limiter.check(now, store.sent_times(now - 86400), limits)
        if not ok:
            result["stopped"] = why
            break
        cid = row["comment_id"]
        if not row["draft"].strip():
            store.transition(cid, ("approved",), "failed", reason="回复内容是空的", send_after=None)
            result["failed"] += 1
            continue
        if not store.transition(cid, ("approved",), "sending", sent_by="auto"):
            continue                    # 别处刚处理了这条
        row = store.get(cid)
        try:
            send_claimed(client, store, row, now)
        except AuthExpired:
            store.transition(cid, ("sending",), "approved")
            raise
        except BrowserBusyError:
            store.transition(cid, ("sending",), "approved")      # 没发出去、不算失败：下一轮再发
            result["stopped"] = "浏览器正忙，下一轮再发"
            break
        except SentButNotRecorded:
            result["stopped"] = "回复已发出但没能记录，先停下，请到微信里核对"
            break
        except Exception as e:
            mark_failed(store, row, e, now)
            if isinstance(e, AlreadyReplied):
                result["refused"] += 1      # 评论已有回复而拒发：转人工，不算发送出错，不计入「出错 3 次」
                continue
            result["failed"] += 1
            if result["failed"] >= 3:
                result["stopped"] = "出错 3 次，先停下"
                break
            continue
        except BaseException:
            # 按了 Ctrl+C 或进程被要求退出：这条不知道发出去没有，不能留在「发送中」没人管
            store.transition(cid, ("sending",), "failed", send_after=None,
                             reason=f"{UNCONFIRMED}：发送被中断。下次同步会核对微信那边有没有这条回复，确认没发出再重发")
            store.set_post_checked(row["export_id"], None)
            raise
        result["sent"] += 1
        if i < len(rows) - 1:
            sleep(rng.uniform(limits["min_delay_sec"], limits["max_delay_sec"]))
    return result


# ---- 人工操作 ----

_rewriting: set[tuple[int, str]] = set()        # 正在让 AI 改写的评论
_rewriting_lock = threading.Lock()


def is_rewriting(store: Store, comment_id: str) -> bool:
    with _rewriting_lock:
        return (id(store), comment_id) in _rewriting


def _require(store: Store, comment_id: str) -> Any:
    row = store.get(comment_id)
    if row is None:
        raise ActionError("这条评论不存在")
    if row["status"] == "sent":
        raise ActionError("这条评论已经回复过了")
    if row["status"] == "sending":
        raise ActionError(SENDING_MSG)
    return row


def _changed(store: Store, comment_id: str) -> ActionError:
    """条件更新没成功时，说清楚是因为什么。"""
    row = store.get(comment_id)
    if row is not None and row["status"] == "sending":
        return ActionError(SENDING_MSG)
    if row is not None and row["status"] == "sent":
        return ActionError("这条评论已经回复过了")
    return ActionError(CHANGED_MSG)


def _check_text(text: str) -> str:
    text = (text or "").strip()
    if len(text) > MAX_REPLY_CHARS:
        raise ActionError(f"回复太长，最多 {MAX_REPLY_CHARS} 个字")
    return text


def save_draft(store: Store, comment_id: str, text: str) -> None:
    """保存使用者改的回复。排程中或还没拟稿的评论会退出自动流程，等使用者点发送。"""
    row = _require(store, comment_id)
    text = _check_text(text)
    target = "drafted" if row["status"] in ("approved", "pending") else row["status"]
    # 只在状态和刚才读到的一样时才写：这中间如果同步发现「已在别处回复」把它关掉了，不能又改回待确认
    if not store.transition(comment_id, (row["status"],), target, draft=text,
                            edited=int(text != row["ai_draft"]), send_after=None):
        raise _changed(store, comment_id)


def hold(store: Store, comment_id: str) -> None:
    """把一条回复撤出自动流程：排程中的不再自动发，还在拟稿的不让 AI 的稿子盖上来。"""
    _require(store, comment_id)
    store.transition(comment_id, ("approved", "pending"), "drafted", send_after=None)
    row = store.get(comment_id)
    if row is not None and row["status"] in ("sending", "sent"):
        raise _changed(store, comment_id)


def hold_all(store: Store) -> int:
    """把所有排程中的回复改成等使用者确认（切到「我确认后发」时用）。"""
    return sum(1 for row in store.by_status("approved")
               if store.transition(row["comment_id"], ("approved",), "drafted", send_after=None))


def skip(store: Store, comment_id: str) -> None:
    """忽略这条。「已在别处回复」的已忽略行不动（不报错，也不把原因改写成「手动忽略」，免得丢掉发送前的确认）；
    其他已忽略行（例如被「超过 N 天」关掉的）照旧改成「手动忽略」，以后同步不会再把它捞回来。"""
    row = _require(store, comment_id)
    if replied_elsewhere(row):
        return
    if not store.transition(comment_id, (*OPEN, "skipped"), "skipped", reason=IGNORED_REASON, send_after=None):
        # 状态在读完之后被别处改了：这时如果成了「已在别处回复」（例如同步刚关的），就保留它，安静返回
        if (cur := store.get(comment_id)) is not None and replied_elsewhere(cur):
            return
        raise _changed(store, comment_id)


def approve_all(store: Store, now: int) -> int:
    """把所有待确认的回复排进发送队列。正在让 AI 改写的不算：等新内容写好再说，免得把旧内容发出去。"""
    count = 0
    for row in store.by_status("drafted"):
        if is_rewriting(store, row["comment_id"]):
            continue
        if row["draft"].strip() and store.transition(row["comment_id"], ("drafted",), "approved",
                                                     send_after=now):
            count += 1
    return count


def release_drafted(store: Store, cfg: dict[str, Any], now: int, dry_run: bool = False) -> int:
    """从「我确认后发」切到「延迟自动发」「全自动」时：待处理里 AI 拟好、等确认的回复排进发送队列
    （全自动马上排、延迟模式等设定的分钟数），之后照发送节奏（限速、间隔）发出。返回排了几条。

    留在待处理的：转人工的（不是 drafted，本来就不碰）、正在让 AI 改写的、没有文字的、按回复比例本来不自动回的
    （和 draft() 的规则一样：命中规则和线索的不受比例限制）。cfg 是这个号切换之后的设置；还是「我确认后发」就一条不排。
    dry_run 只数一数，不改。
    """
    reply = cfg["reply"]
    if reply["mode"] == "review":
        return 0
    after = now + (reply["delay_minutes"] * 60 if reply["mode"] == "delay" else 0)
    count = 0
    for row in store.by_status("drafted"):
        cid = row["comment_id"]
        if is_rewriting(store, cid) or not (row["draft"] or "").strip():
            continue
        if (reply["auto_ratio"] < 100 and row["rule_id"] is None and not row["lead"]
                and _bucket(cid) >= reply["auto_ratio"]):
            continue
        if dry_run or store.transition(cid, ("drafted",), "approved", send_after=after):
            count += 1
    return count


def needs_confirm(row: Any) -> bool:
    """这条上次发送的结果还没核对：再发一次有可能变成两条回复。"""
    return row["status"] == "failed" and row["reason"].startswith(UNCONFIRMED)


def maybe_sent(row: Any) -> bool:
    """手动忽略、但以前认领过发送（sent_by 不为空）：平台上可能已经有这条回复。"""
    return row["status"] == "skipped" and row["reason"] == IGNORED_REASON and bool(row["sent_by"])


def replied_elsewhere(row: Any) -> bool:
    """号主已经在平台上回过、这条被关掉了：同步关的（已经回复过…）和发送前查到的（已在别处回复…）。"""
    return row["status"] == "skipped" and row["reason"].startswith((REPLIED_ELSEWHERE, "已经回复过"))


def confirm_kind(row: Any) -> str:
    """发送这条要先确认哪一种："unconfirmed"（上次结果未确认）、"maybe_sent"（手动忽略但发过）、
    "replied_elsewhere"（号主回过）；不用确认返回空串。"""
    if needs_confirm(row):
        return "unconfirmed"
    if maybe_sent(row):
        return "maybe_sent"
    if replied_elsewhere(row):
        return "replied_elsewhere"
    return ""


CONFIRM_TEXT = {"unconfirmed": CONFIRM_MSG, "maybe_sent": MAYBE_SENT_CONFIRM,
                "replied_elsewhere": REPLIED_ELSEWHERE_CONFIRM}


def can_mark_sent(row: Any) -> bool:
    """能不能标成已回复：结果未确认，或手动忽略但发过。其余的要么从没发出，要么已经关了。"""
    return needs_confirm(row) or maybe_sent(row)


def mark_sent(store: Store, comment_id: str, now: int) -> None:
    """人在平台上亲眼看到了这条回复，标成已回复。只改库，不碰平台、不发任何东西，也不进 engine 的锁：
    正在发的行是 sending，条件更新本来就改不了它。"""
    row = store.get(comment_id)
    if row is None:
        raise ActionError("这条评论不存在")
    if row["status"] == "sent":
        return          # 两个窗口一起点、或同步刚把它改成已回复：不报错，不改
    if row["status"] == "sending":
        raise ActionError(SENDING_MSG)
    if not can_mark_sent(row):
        raise ActionError("这条没有发送过的记录，不能标成已回复")
    if not store.mark_seen_sent(comment_id, sent_at=now, sent_by=CONFIRMED_BY, allow_ignored=True):
        if (cur := store.get(comment_id)) is not None and cur["status"] == "sent":
            return
        raise _changed(store, comment_id)
    # 不加 AI 范例：人只确认看到了回复，不一定逐字核对过
    try:
        store.log("info", f"人工确认已回复 {row['nickname']}：{row['draft']}", now)
    except Exception:
        pass        # 已经标成已回复；日志没写成不影响正确性


def send_manual(client: Client, store: Store, comment_id: str, text: str, now: int,
                confirm: bool | str = False, confirm_replied: bool = False) -> None:
    """立刻发出使用者确认过的回复。不受限速限制。

    要先确认的三种行（confirm_kind：结果未确认、手动忽略但发过、已在别处回复）共用 confirm：
    - 没带 confirm → NeedsConfirm（kind＝这条现在的种类），不发；
    - confirm 是字符串＝页面确认过的种类（web 把 TextBody.confirm_kind 原样传过来，engine 只转不看）：
      跟这里现读到的种类不一样 → 按新种类抛 NeedsConfirm，不发。等 engine 锁的时候同步可能已经把
      「结果未确认」关成了「已在别处回复」，确认过前一种不能拿来发后一种；
    - confirm=True（旧页面没带种类；命令行不调这个，走 service.send）→ 只要确认过一次就放行；
    - 这条不用确认时，confirm 是什么都不拦。
    已经有回复、平台读不到是谁回的（RepliesUnreadable），要 confirm_replied=True 才发：先抛 NeedsConfirm
    （kind=replies_unread），这条改回转人工、文字留着，不记失败；它和上面三种互不顶替。
    """
    row = _require(store, comment_id)
    text = _check_text(text)
    if not text:
        raise ActionError("先写回复内容")
    kind = confirm_kind(row)
    if kind and (not confirm or (isinstance(confirm, str) and confirm != kind)):
        raise NeedsConfirm(CONFIRM_TEXT[kind], kind=kind)
    unconfirmed = kind == "unconfirmed"
    # 结果未确认、手动忽略但发过的行：没发出去时要原样退回（状态、原因、sent_by），下次发送照样要确认
    keep_marker = kind in ("unconfirmed", "maybe_sent")
    prior = (row["status"], row["reason"])
    # 先认领：改成 sending 并写入要发的文字。认领不到说明自动发送或另一个窗口刚处理了这条。
    if not store.transition(comment_id, (row["status"],), "sending", draft=text,
                            edited=int(text != row["ai_draft"]), send_after=None, sent_by="manual"):
        raise _changed(store, comment_id)
    row = store.get(comment_id)
    try:
        send_claimed(client, store, row, now, sent_by="manual", person_checked=confirm_replied)
    except AuthExpired:
        # 没发出去。留成待确认：文字还在，也不会被自动流程接手
        if keep_marker:
            store.transition(comment_id, ("sending",), prior[0], reason=prior[1])
        else:
            store.transition(comment_id, ("sending",), "drafted")
        raise
    except BrowserBusyError as e:
        if keep_marker:
            store.transition(comment_id, ("sending",), prior[0], reason=prior[1])
        else:
            store.transition(comment_id, ("sending",), "drafted")      # 没发出去：文字还在，请稍后再点发送
        raise ActionError("浏览器正忙，这次没发出，请稍后再点发送") from e
    except RepliesUnreadable as e:
        if confirm_replied:         # 客户端已经照「看过了」发，还抛这个就是不认这个参数：照常记失败
            raise ActionError(f"发送失败：{mark_failed(store, row, e, now)}") from e
        # 没发出去：问使用者到平台里看过没有。文字还在、自动流程不接手。
        # 上次结果未确认的，留在「结果未确认」（号主那条回复可能就是上次发的）；其余改回转人工
        if keep_marker:
            moved = store.transition(comment_id, ("sending",), prior[0], reason=prior[1])
        else:
            moved = store.transition(comment_id, ("sending",), "flagged", reason=str(e))
        if not moved:
            raise _changed(store, comment_id) from e
        raise NeedsConfirm(REPLIES_UNREAD_CONFIRM.format(reason=str(e).rstrip("。"),
                                                         earlier=EARLIER_UNCONFIRMED if unconfirmed else ""),
                           kind="replies_unread") from e
    except SentButNotRecorded as e:
        raise ActionError(f"回复已经发出，但没能记录下来（{e}）。请不要重发，到微信里核对") from e
    except AlreadyReplied as e:
        # 发送前查到号主已经回过（RepliesUnreadable 的分支在前面）：没发，关成「已在别处回复」
        mark_failed(store, row, e, now)
        raise ActionError("号主已经在平台上回过这条评论，这次没发") from e
    except Exception as e:
        raise ActionError(f"发送失败：{mark_failed(store, row, e, now)}") from e


def regenerate(store: Store, cfg: dict[str, Any], completer: generator.Completer | None,
               comment_id: str, instruction: str = "", rng: random.Random | None = None) -> str:
    """让 AI 按要求重写这条回复。重写后的回复退出自动发送，等使用者点发送。"""
    row = _require(store, comment_id)
    if completer is None:
        raise ActionError("还没有配置 AI，无法改写")
    wanted = REWRITE.get(instruction) or (instruction or "").strip()
    if len(wanted) > 200:
        raise ActionError("修改要求太长，最多 200 个字")
    if not wanted and row["draft"]:
        wanted = REWRITE["alt"]
    key = (id(store), comment_id)
    with _rewriting_lock:
        if key in _rewriting:
            raise ActionError(REWRITING_MSG)
        _rewriting.add(key)
    try:
        # 先撤出自动流程再叫 AI：AI 可能要几秒，这期间不能让旧内容按时发出去
        store.transition(comment_id, ("approved", "pending"), "drafted", send_after=None)
        held = _require(store, comment_id)["status"]
        matched = generator.match_rules(row["content"], store.rules(enabled_only=True))
        try:
            outcome, text = generator.generate(row["video_title"], row["content"], cfg["reply"], completer, rng,
                                               rules=matched, examples=store.examples(EXAMPLE_POOL),
                                               instruction=wanted, previous=row["draft"])
        except Exception as e:
            raise ActionError(f"AI 调用失败：{e}") from e
        if outcome != "ok":
            raise ActionError(text)
        # AI 写的这几秒里，状态要是变了（已发出、同步发现已在别处回复、使用者点了忽略），新内容就作废
        cur = store.get(comment_id)
        if cur is not None and confirm_kind(cur):
            # 结果未确认、手动忽略但发过、已在别处回复：只换文字，状态和原因原样留着，发送时照样要确认
            # （和 save_draft 在 failed、skipped 行上保持原状态一样）
            moved = store.transition(comment_id, (held,), held, draft=text, ai_draft=text, edited=0)
        else:
            moved = store.transition(comment_id, (held,), "drafted", draft=text, ai_draft=text, edited=0, reason="",
                                     send_after=None)
        if not moved:
            raise _changed(store, comment_id)
        return text
    finally:
        with _rewriting_lock:
            _rewriting.discard(key)


def try_reply(store: Store, cfg: dict[str, Any], completer: generator.Completer | None,
              content: str, title: str = "", rng: random.Random | None = None) -> dict[str, str]:
    """试一试：这条评论进来会怎么处理。不写库、不发送。"""
    now = int(time.time())
    status, reason = filters.classify(
        {"commentContent": content, "commentNickname": "", "commentCreatetime": now},
        self_nickname="", now=now, min_length=cfg["filter"]["min_length"], max_age_days=0,
        flag_keywords=cfg["filter"]["flag_keywords"])
    if status == "flagged":
        return {"outcome": "human", "text": reason, "via": ""}
    if status == "skipped":
        return {"outcome": "skip", "text": reason, "via": ""}
    matched = generator.match_rules(content, store.rules(enabled_only=True))
    quick = [q["text"] for q in store.quick_replies()]
    reply_cfg = {**cfg["reply"], "fallback_templates": quick or cfg["reply"]["fallback_templates"]}
    if matched and (matched[0]["mode"] == "exact" or completer is None):
        via = "rule"
    elif completer is None:
        via = "template"
    else:
        via = "rule+ai" if matched else "ai"
    try:
        outcome, text = generator.generate(title, content, reply_cfg, completer, rng, rules=matched,
                                           examples=store.examples(EXAMPLE_POOL),
                                           recent=store.recent_drafts(RECENT_OPENERS))
    except Exception as e:
        raise ActionError(f"AI 调用失败：{e}") from e
    return {"outcome": "reply" if outcome == "ok" else "human", "text": text, "via": via}
