"""评论博主的数据层：小助手（helpers）、博主（bloggers）、博主视频（blog_videos）、待发评论（blog_comments）。

所有 SQL 用 ? 占位，表名一律经过 db.t()。唯一键在数据库层面挡住重复（同一博主同一视频、同一视频同一小助手一条评论）：
重复插入会抛 DatabaseError，由调用方决定怎么处理。
评论的 reason 在 MySQL 上是 VARCHAR(255)：凡是写 reason 的地方都先截到 MAX_REASON 个字。
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable

from .db import Database, DatabaseError
from .service import ActionError

# 静默时段（quiet_start / quiet_end）不用了（评论博主全天都可以评论、读视频、看主页）：库里的两列留着，
# 不再读、不再写，所以不在这里，也不在 LIMIT_KEYS 里（新电脑用库里的默认值填上）
HELPER_FIELDS = frozenset({
    "name", "token_hash", "pair_code_hash", "pair_expires_at", "status", "wx_nickname", "wx_username", "version",
    "last_seen_at", "page_ready", "paused_until", "pause_reason", "per_day", "per_hour", "gap_min_sec",
    "gap_max_sec", "next_comment_at", "last_claim_at", "scan_day", "scans_today",
    "auto_enabled", "wechat_running", "wechat_version", "self_username", "cert_trusted", "comment_ready",
    "install_dir", "reread_done", "ai_per_hour", "material_per_hour", "exec_kind", "account_id",
})
BLOGGER_FIELDS = frozenset({"nickname", "last_scan_at", "next_scan_at", "last_error", "instruction", "auto_send", "enabled",
                            "helper_id", "backlog", "backlog_done", "skip_commented",
                            "reply_share", "reply_threshold", "reply_people", "reply_gap_minutes", "comments_per_video",
                            "scan_minutes", "follow_hours"})
# 读懂视频再评论：set_material 只认这些栏位（防止拼接 SQL 时混进任意栏位名）
MATERIAL_FIELDS = frozenset({"material_status", "material_used", "material_note", "summary", "hot_comments",
                             "material_at", "material_tries", "reply_candidates", "material_refresh"})
MAX_MATERIAL_NOTE = 200
COMMENT_FIELDS = frozenset({"content", "reason", "approved_by", "sent_at", "verified_at", "send_now_at",
                            "kind", "reply_comment_id", "reply_nickname", "reply_content", "force_comment",
                            "reply_slot"})
# 建小助手时从 [blogger] 配置带过来的限额
LIMIT_KEYS = ("per_day", "per_hour", "gap_min_sec", "gap_max_sec", "ai_per_hour", "material_per_hour")
# 平台配置里没有这两项时新电脑的值（和 config.DEFAULTS["blogger"]、库里的列默认值一致）
# 素材（读视频）每小时 10 个：每个要在页面里待一会儿，比视频号电脑的默认 60 少得多
SERVER_LIMITS = {"per_day": 10, "per_hour": 3, "gap_min_sec": 300, "gap_max_sec": 900, "material_per_hour": 10}
LIMIT_FALLBACK = {"ai_per_hour": 30, "material_per_hour": 60}
MAX_REASON = 250
REPLY_AVOID_RECENT = 20          # 回热评时避开同一博主最近回过的这么多个人
MOVE_TAKEN = "新电脑已经评论过这个视频，这条不发"
RESET_BATCH = 200               # 重读重置时，一句 IN 更新最多带这么多个 id
DROP_TRIES = 3                  # 删回复候选（条件更新）被并发改掉时，最多这么多次（重读再删）
# 改回重写（比例改成 100 时的主行、比例 100 博主的失败一级评论重发）：回 pending，清稿子、目标三栏、批准人、
# 立即发送、领取时间，kind='comment'，reason 由调用方给
REWRITE_SETS = ("status = 'pending', content = '', reason = ?, kind = 'comment', reply_comment_id = '',"
                " reply_nickname = '', reply_content = '', approved_by = NULL, send_now_at = 0, claimed_at = 0")


def _cut_reason(reason: Any) -> Any:
    return reason[:MAX_REASON] if isinstance(reason, str) else reason


def _cut_fields(fields: dict[str, Any]) -> dict[str, Any]:
    if "reason" in fields:
        fields = {**fields, "reason": _cut_reason(fields["reason"])}
    return fields


# B站评论博主的可调参数（页面上能改；「每个视频发几条」是硬规则，不在这里）。存在 settings 表：
# scope = blogger_bilibili:<电脑 id>，name = tuning，值是 JSON
DEFAULT_TUNING: dict[str, Any] = {"check_public": True, "readback_times": [5, 15, 25], "page_gap_min": 3,
                                  "page_gap_max": 8, "max_scan_pages": 10}
TUNING_NAME = "tuning"
TUNING_MAX = 600                    # 核对时间点、翻页间隔的上限（秒）
SCAN_PAGES_MAX = 50                 # 最多翻页数的上限
READBACK_MAX_COUNT = 5


def _tuning_scope(helper_id: int) -> str:
    return f"blogger_bilibili:{int(helper_id)}"


def _num(value: Any) -> bool:
    """bool 不算数字；有限数才行。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and abs(value) != float("inf")


class BloggerStore:
    def __init__(self, db: Database):
        self.db = db

    # ---- 小助手 ----

    def create_helper(self, owner_id: int, name: str, now: int, defaults: dict[str, Any],
                      pair_code_hash: str | None = None, pair_expires_at: int = 0) -> int:
        t = self.db.t
        limits = [int(defaults[k] if k in defaults else LIMIT_FALLBACK[k]) for k in LIMIT_KEYS]
        return self.db.insert(
            f"INSERT INTO {t('helpers')} (owner_id, name, pair_code_hash, pair_expires_at, status, created_at,"
            f" {', '.join(LIMIT_KEYS)}) VALUES (?, ?, ?, ?, 'pending', ?, {', '.join('?' * len(LIMIT_KEYS))})",
            (int(owner_id), name, pair_code_hash, int(pair_expires_at), int(now), *limits))

    def create_server_helper(self, owner_id: int, account_id: int, name: str, now: int,
                             defaults: dict[str, Any], kind: str = "server_douyin") -> int:
        """平台服务器上的账号执行者（kind 是 server_<平台>）：已配对（active）、没有令牌、自动评论关着，限额取 defaults。"""
        t = self.db.t
        # 抖音的起步限额（页面上写的）：每天 10、每小时 3、两条隔 5–15 分钟；AI、读视频次数照平台配置。不用视频号的默认值
        merged = {**defaults, **SERVER_LIMITS}
        limits = [int(merged[k] if k in merged else LIMIT_FALLBACK[k]) for k in LIMIT_KEYS]
        return self.db.insert(
            f"INSERT INTO {t('helpers')} (owner_id, name, status, created_at, exec_kind, account_id, page_ready,"
            f" wechat_running, {', '.join(LIMIT_KEYS)}) VALUES (?, ?, 'active', ?, ?, ?, 1, 1,"
            f" {', '.join('?' * len(LIMIT_KEYS))})",
            (int(owner_id), name, int(now), kind, int(account_id), *limits))

    def list_server_helpers(self) -> list[dict[str, Any]]:
        return self.db.all(f"SELECT * FROM {self.db.t('helpers')} WHERE exec_kind <> 'wechat_pc' AND status = 'active'"
                           f" ORDER BY id")

    def get_helper(self, hid: int) -> dict[str, Any] | None:
        return self.db.one(f"SELECT * FROM {self.db.t('helpers')} WHERE id = ?", (int(hid),))

    def helper_by_token(self, token_hash: str) -> dict[str, Any] | None:
        """令牌对应的小助手；小助手不是 active、或所属用户不存在／不是 active 都返回 None。"""
        t = self.db.t
        if not token_hash:
            return None
        return self.db.one(
            f"SELECT h.* FROM {t('helpers')} h JOIN {t('users')} u ON u.id = h.owner_id"
            f" WHERE h.token_hash = ? AND h.status = 'active' AND u.status = 'active'", (token_hash,))

    def helper_by_pair_code(self, code_hash: str, now: int) -> dict[str, Any] | None:
        """还没配对、没过期、配对码哈希相符的小助手。"""
        if not code_hash:
            return None
        return self.db.one(
            f"SELECT * FROM {self.db.t('helpers')} WHERE pair_code_hash = ? AND status = 'pending'"
            f" AND pair_expires_at >= ?", (code_hash, int(now)))

    def update_helper(self, hid: int, **fields: Any) -> int:
        """改小助手的栏位（只认 HELPER_FIELDS）。返回改了几行；没给栏位返回 0。"""
        if not fields:
            return 0
        bad = set(fields) - HELPER_FIELDS
        if bad:
            raise ValueError(f"不能修改的栏位：{', '.join(sorted(bad))}")
        sets = ", ".join(f"{k} = ?" for k in fields)
        return self.db.execute(f"UPDATE {self.db.t('helpers')} SET {sets} WHERE id = ?",
                               (*fields.values(), int(hid)))

    def activate_helper(self, hid: int, code_hash: str, token_hash: str, now: int, version: str,
                        device_name: str) -> int:
        """配对（不算心跳，不写 last_seen_at）：只有「还没配对、没过期、码相符」的那一行才会变成 active，所以一个码只能换一次令牌。"""
        return self.db.execute(
            f"UPDATE {self.db.t('helpers')} SET status = 'active', token_hash = ?, pair_code_hash = NULL,"
            f" pair_expires_at = 0, version = ?, name = CASE WHEN COALESCE(name, '') = '' THEN ? ELSE name END"
            f" WHERE id = ? AND status = 'pending' AND pair_code_hash = ? AND pair_expires_at >= ?",
            (token_hash, version, device_name, int(hid), code_hash, int(now)))

    def list_helpers(self, owner_id: int | None) -> list[dict[str, Any]]:
        """没移除的小助手（全部栏位，含 install_dir）；owner_id 为 None 表示所有人的。"""
        sql, args = f"SELECT * FROM {self.db.t('helpers')} WHERE status <> 'revoked'", []
        if owner_id is not None:
            sql += " AND owner_id = ?"
            args.append(int(owner_id))
        return self.db.all(sql + " ORDER BY id", args)

    def count_live_helpers(self, owner_id: int) -> int:
        return int(self.db.scalar(
            f"SELECT COUNT(*) FROM {self.db.t('helpers')} WHERE owner_id = ? AND status <> 'revoked'"
            f" AND exec_kind = 'wechat_pc'",
            (int(owner_id),)) or 0)

    def delete_expired_pending(self, owner_id: int, now: int) -> int:
        """配对码过期、从没配对成功的小助手直接删掉（它们没有令牌，也不该占名额）。"""
        return self.db.execute(
            f"DELETE FROM {self.db.t('helpers')} WHERE owner_id = ? AND status = 'pending' AND pair_expires_at < ?",
            (int(owner_id), int(now)))

    # ---- 博主、视频、评论 ----

    def add_blogger(self, owner_id: int, helper_id: int, finder_username: str, nickname: str, now: int,
                    instruction: str = "", auto_send: int = 0, backlog: int = 20, platform: str = "wechat",
                    reply_share: int | None = None) -> int:
        """新博主默认不自动发送：AI 写好的评论先进「待确认」，使用者批准后才发（真机反馈：
        要先确认再发）。每个博主都可以在列表里打开「自动发送」。已有博主的开关存在库里，不受这个默认值影响。
        backlog 是主页上已有的旧视频评论多少条（默认 20，-1 是全部），新博主从没补过（backlog_done = 0）。"""
        share_col, share_mark, share_arg = ("", "", ()) if reply_share is None else (", reply_share", ", ?", (int(reply_share),))
        return self.db.insert(
            f"INSERT INTO {self.db.t('bloggers')} (owner_id, helper_id, finder_username, nickname, instruction,"
            f" auto_send, enabled, added_at, backlog, backlog_done, platform{share_col})"
            f" VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, 0, ?{share_mark})",
            (int(owner_id), int(helper_id), finder_username, nickname, instruction, int(auto_send), int(now),
             int(backlog), platform, *share_arg))

    def add_video(self, blogger_id: int, object_id: str, now: int, nonce_id: str = "", description: str = "",
                  published_at: int = 0, comment_count: int = 0, like_count: int = 0) -> int:
        return self.db.insert(
            f"INSERT INTO {self.db.t('blog_videos')} (blogger_id, object_id, nonce_id, description, published_at,"
            f" found_at, comment_count, like_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (int(blogger_id), object_id, nonce_id, description, int(published_at), int(now),
             int(comment_count), int(like_count)))

    def add_comment(self, owner_id: int, blogger_id: int, video_id: int, helper_id: int, content: str,
                    status: str, now: int, reason: str = "") -> int:
        return self.db.insert(
            f"INSERT INTO {self.db.t('blog_comments')} (owner_id, blogger_id, video_id, helper_id, content,"
            f" status, reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (int(owner_id), int(blogger_id), int(video_id), int(helper_id), content, status, _cut_reason(reason),
             int(now)))

    def release_approved(self, helper_id: int, reason: str) -> int:
        """这个小助手还没领走的（approved）评论退回 drafted，写上原因，「立即发送」的要求一并清掉。返回改了几条。"""
        return self.db.execute(
            f"UPDATE {self.db.t('blog_comments')} SET status = 'drafted', reason = ?, send_now_at = 0"
            f" WHERE helper_id = ? AND status = 'approved'", (_cut_reason(reason), int(helper_id)))

    # ---- 派任务与结果 ----

    def get_blogger(self, bid: int) -> dict[str, Any] | None:
        return self.db.one(f"SELECT * FROM {self.db.t('bloggers')} WHERE id = ?", (int(bid),))

    def update_blogger(self, bid: int, **fields: Any) -> int:
        """改博主的栏位（派扫描、记扫描结果用）。"""
        bad = set(fields) - BLOGGER_FIELDS
        if bad:
            raise ValueError(f"不能修改的栏位：{', '.join(sorted(bad))}")
        if not fields:
            return 0
        sets = ", ".join(f"{k} = ?" for k in fields)
        return self.db.execute(f"UPDATE {self.db.t('bloggers')} SET {sets} WHERE id = ?",
                               (*fields.values(), int(bid)))

    def count_enabled_bloggers(self, helper_id: int) -> int:
        return int(self.db.scalar(
            f"SELECT COUNT(*) FROM {self.db.t('bloggers')} WHERE helper_id = ? AND enabled = 1",
            (int(helper_id),)) or 0)

    def due_bloggers(self, helper_id: int, now: int, limit: int = 1) -> list[dict[str, Any]]:
        return self.db.all(
            f"SELECT * FROM {self.db.t('bloggers')} WHERE helper_id = ? AND enabled = 1 AND next_scan_at <= ?"
            f" ORDER BY next_scan_at, id LIMIT {int(limit)}", (int(helper_id), int(now)))

    def next_scan_time(self, helper_id: int) -> int | None:
        v = self.db.scalar(f"SELECT MIN(next_scan_at) FROM {self.db.t('bloggers')}"
                           f" WHERE helper_id = ? AND enabled = 1", (int(helper_id),))
        return None if v is None else int(v)

    def video_by_object(self, blogger_id: int, object_id: str) -> dict[str, Any] | None:
        return self.db.one(f"SELECT * FROM {self.db.t('blog_videos')} WHERE blogger_id = ? AND object_id = ?",
                           (int(blogger_id), object_id))

    def known_video_rows(self, blogger_id: int, object_ids: list[str]) -> dict[str, dict[str, Any]]:
        """这些视频里已经入库的：object_id → {id, comment_count, published_at, found_at, material_status, material_refresh,
        follow_at}
        （新视频跟进用，设计 4.2；material_refresh 给自愈用）。一次扫描最多上报 1000 条：每 200 个一句 IN 查询，不按条查库。"""
        found: dict[str, dict[str, Any]] = {}
        ids = list(dict.fromkeys(o for o in object_ids if o))
        for i in range(0, len(ids), 200):
            part = ids[i:i + 200]
            rows = self.db.all(
                f"SELECT id, object_id, comment_count, published_at, found_at, material_status, material_refresh,"
                f" follow_at"
                f" FROM {self.db.t('blog_videos')} WHERE blogger_id = ?"
                f" AND object_id IN ({', '.join('?' * len(part))})", (int(blogger_id), *part))
            for r in rows:
                found[str(r.pop("object_id"))] = r
        return found

    def raise_comment_count(self, video_id: int, count: int) -> None:
        """记下看主页上报的评论数，只增不减（平台删评或数字抖动时库里不降）。"""
        self.db.execute(f"UPDATE {self.db.t('blog_videos')} SET comment_count = ? WHERE id = ? AND comment_count < ?",
                        (int(count), int(video_id), int(count)))

    def start_follow(self, video_id: int, helper_id: int, now: int, revive: tuple[str, ...], open_slots: int,
                     owner_id: int, blogger_id: int) -> int:
        """标记新视频跟进（设计 4.3），返回复活或新插了几行；0 表示没做成，这时视频也不改。
        视频只在 ready / fallback 时改成 wait（material_refresh 记下原状态、material_tries 清零、follow_at = now；
        摘要、热评、候选、found_at 都不动）；主行是 skipped、原因正好在 revive 里就改回 pending、清原因；
        否则插 open_slots 条空目标兄弟行（kind='reply'、pending，reply_slot 取最大值加 1）。
        数据层没有多句事务（每句自动提交），所以照现有写法用条件更新保证结果：先用「状态还是原状态」的条件更新抢下视频
        （同时来的另一次扫描、重置素材等只有一方改得到）；评论行一行都没改成时，再用「还是这次跟进写下的样子」的条件更新
        把视频改回去。"""
        t = self.db.t
        v = self.db.one(f"SELECT material_status, material_tries, follow_at FROM {t('blog_videos')} WHERE id = ?",
                        (int(video_id),))
        if v is None or v["material_status"] not in ("ready", "fallback"):
            return 0
        prev = str(v["material_status"])
        if self.db.execute(
                f"UPDATE {t('blog_videos')} SET material_status = 'wait', material_refresh = ?, material_tries = 0,"
                f" follow_at = ? WHERE id = ? AND material_status = ?",
                (prev, int(now), int(video_id), prev)) != 1:
            return 0
        n = 0
        try:
            if revive:
                n = self.db.execute(
                    f"UPDATE {t('blog_comments')} SET status = 'pending', reason = ''"
                    f" WHERE video_id = ? AND helper_id = ? AND reply_slot = 0 AND status = 'skipped'"
                    f" AND reason IN ({', '.join('?' * len(revive))})",
                    (int(video_id), int(helper_id), *revive))
            if not n:
                for _ in range(max(0, int(open_slots))):
                    self.add_sibling(owner_id, blogger_id, video_id, helper_id,
                                     {"comment_id": "", "nickname": "", "content": ""}, now)
                    n += 1
        except DatabaseError:
            if not n:
                self._undo_follow(video_id, now, prev, v)
                raise
            return n                                    # 插了一部分：已插的照常写稿，视频照常重读
        if not n:
            self._undo_follow(video_id, now, prev, v)
        return n

    def heal_follow(self, video_id: int, follow_at: int) -> bool:
        """跟进标了 wait 却没有行可写时（start_follow 中途崩溃）把视频改回 material_refresh 记下的状态、清空它。
        条件更新：只在视频还是 wait、material_refresh 非空、follow_at 还是调用方看到的值时改。返回有没有改到。"""
        return self.db.execute(
            f"UPDATE {self.db.t('blog_videos')} SET material_status = material_refresh, material_refresh = ''"
            f" WHERE id = ? AND material_status = 'wait' AND material_refresh <> '' AND follow_at = ?",
            (int(video_id), int(follow_at))) == 1

    def _undo_follow(self, video_id: int, now: int, prev: str, old: dict[str, Any]) -> None:
        """start_follow 一行都没改成时把视频改回原样（只在视频还是这次跟进写下的样子时改）。"""
        self.db.execute(
            f"UPDATE {self.db.t('blog_videos')} SET material_status = ?, material_refresh = '', material_tries = ?,"
            f" follow_at = ? WHERE id = ? AND material_status = 'wait' AND material_refresh = ? AND follow_at = ?",
            (prev, int(old["material_tries"] or 0), int(old["follow_at"] or 0), int(video_id), prev, int(now)))

    def count_old_videos(self, blogger_id: int, added_at: int, not_reason: str = "") -> int:
        """这个博主已入库的旧视频数：发布时间早于添加博主的时间（发布时间不知道的 0 不算旧视频）。
        给了 not_reason：评论因为这个原因跳过的视频不算（「跳过已评论」跳掉的不占「主页上已有的视频」的条数）。"""
        t = self.db.t
        sql = (f"SELECT COUNT(*) FROM {t('blog_videos')} v WHERE v.blogger_id = ? AND v.published_at > 0"
               f" AND v.published_at < ?")
        args: list[Any] = [int(blogger_id), int(added_at)]
        if not_reason:
            sql += (f" AND NOT EXISTS (SELECT 1 FROM {t('blog_comments')} c WHERE c.video_id = v.id"
                    f" AND c.status = 'skipped' AND c.reason = ?)")
            args.append(not_reason)
        return int(self.db.scalar(sql, args) or 0)

    def finish_backlog(self, blogger_id: int, backlog: int) -> int:
        """旧视频补够了：backlog_done = 1。只在 backlog 还是这次扫描用的那个值时才改（扫描中途使用者改了设置，
        就留给下一次扫描按新的设置补）。"""
        return self.db.execute(
            f"UPDATE {self.db.t('bloggers')} SET backlog_done = 1 WHERE id = ? AND backlog = ? AND backlog_done = 0",
            (int(blogger_id), int(backlog)))

    def get_comment(self, cid: int) -> dict[str, Any] | None:
        return self.db.one(f"SELECT * FROM {self.db.t('blog_comments')} WHERE id = ?", (int(cid),))

    def pending_for_drafting(self, limit: int, now: int | None = None, wait_seconds: int = 0,
                             old_helpers: set[int] | frozenset[int] = frozenset(), reading: bool = False,
                             material_fallback: int = 60) -> list[dict[str, Any]]:
        """还没写稿的评论，连同视频文案、摘要、热评、博主昵称、评论要求、自动发送开关；视频发布得越新越先写。
        博主暂停了、或者那台电脑的自动评论总开关关着，都先不写（spec §4.8）。
        wait_seconds > 0 时，还要满足三者之一才写：负责这个博主的小助手不收集素材（material_cap = 0，
        找不到小助手也算）、素材已就绪或已放弃（ready / fallback）、视频发现已超过 wait_seconds 秒。
        回复比例 100（只回复）的博主不受「发现已超过 wait_seconds 秒」放行：一定等素材读完（ready / fallback）才写，
        超时放行只会因为还没读到评论区把视频白白跳过（设计 5.2 第 0 条）。reading=True（平台读视频开着）而
        wait_seconds = 0（material_wait_hours 设成 0）时，比例 100 的博主也照样等素材读完，其余博主不等。
        比例 100 的博主那台电脑每小时读 0 个视频（material_per_hour = 0；负数这种坏值照平台配置 material_fallback，
        和 _helper_hourly 一致）、素材还是 wait 时，永远等不到素材，直接放行，写稿时按「没读到评论区」跳过。
        已派出去的（busy / uploaded）照样等它交回。
        每行另带博主的回复比例、门槛、人数（reply_share / reply_threshold / reply_people）、这一行的 reply_slot 和
        reason（认出「要回复的评论不在了」退回重写的行）、视频的 material_status。
        old_helpers 是小助手版本低于 h11（不能回复）的电脑 id：比例 100 的博主在这些电脑上的评论写不了稿，在 SQL 里就
        排除，免得一直留在待写稿、占满 limit，挡住更旧的别的博主的视频。集合为空不加这个条件。"""
        t = self.db.t
        sql = (f"SELECT c.id, c.owner_id, c.blogger_id, c.video_id, c.helper_id, v.object_id, v.description,"
               f" COALESCE(v.summary, '') AS summary, COALESCE(v.hot_comments, '') AS hot_comments, b.nickname,"
               f" COALESCE(v.reply_candidates, '') AS reply_candidates, v.comment_count, c.force_comment, c.kind, c.reply_comment_id,"
               f" c.reply_slot, c.reason, v.material_status, mh.material_per_hour, b.reply_share, b.reply_threshold,"
               f" b.reply_people,"
               f" h.version AS helper_version, h.self_username, h.wx_username, h.wx_nickname, h.ai_per_hour,"
               f" b.instruction, b.auto_send, b.skip_commented, b.platform FROM {t('blog_comments')} c"
               f" JOIN {t('blog_videos')} v ON v.id = c.video_id"
               f" JOIN {t('bloggers')} b ON b.id = c.blogger_id AND b.enabled = 1"
               f" JOIN {t('helpers')} h ON h.id = c.helper_id AND h.auto_enabled = 1"
               f" LEFT JOIN {t('helpers')} mh ON mh.id = b.helper_id"
               f" WHERE c.status = 'pending'")
        args: list[Any] = []
        # 不用等素材的情况：电脑不收集素材（或找不到）、素材读完了、比例 100 而电脑每小时读 0 个（素材永远停在 wait）
        free = ("mh.material_cap IS NULL OR mh.material_cap = 0 OR v.material_status IN ('ready', 'fallback')"
                " OR (b.reply_share >= 100 AND v.material_status = 'wait'"
                " AND (mh.material_per_hour = 0 OR (mh.material_per_hour < 0 AND ? = 0)))")
        fallback = max(0, int(material_fallback))
        if int(wait_seconds) > 0:
            cutoff = (int(time.time()) if now is None else int(now)) - int(wait_seconds)
            sql += f" AND ({free} OR (v.found_at <= ? AND b.reply_share < 100))"
            args.extend((fallback, cutoff))
        elif reading:                                   # 不等素材（等 0 小时）：只有比例 100 的还要等
            sql += f" AND (b.reply_share < 100 OR {free})"
            args.append(fallback)
        old = sorted({int(i) for i in old_helpers})
        if old:
            sql += f" AND NOT (b.reply_share >= 100 AND c.helper_id IN ({', '.join('?' * len(old))}))"
            args.extend(old)
        return self.db.all(sql + f" ORDER BY v.published_at DESC, c.id LIMIT {int(limit)}", args)

    def helper_versions(self) -> dict[int, str]:
        """所有电脑（含已移除的）的 id → 小助手版本。写稿时用来认出不能回复的旧小助手。"""
        return {int(r["id"]): str(r["version"] or "")
                for r in self.db.all(f"SELECT id, version FROM {self.db.t('helpers')}")}

    def recent_reply_nicknames(self, blogger_id: int, limit: int = REPLY_AVOID_RECENT) -> set[str]:
        """这个博主最近 limit 条 kind='reply' 评论（不论状态，按 id 倒序）回复过的人的昵称（非空）。"""
        rows = self.db.all(
            f"SELECT reply_nickname FROM {self.db.t('blog_comments')} WHERE blogger_id = ? AND kind = 'reply'"
            f" ORDER BY id DESC LIMIT {int(limit)}", (int(blogger_id),))
        return {r["reply_nickname"] for r in rows if (r["reply_nickname"] or "").strip()}

    # ---- 读懂视频：素材状态 ----

    def videos_needing_material(self, helper_id: int, limit: int, skip_share_all: bool = False) -> list[dict[str, Any]]:
        """属于这台小助手的博主（没暂停：enabled = 1）、评论还是 pending（还没写稿）、素材状态是 wait 的视频，
        发布得越新越先收集。每行多带博主的 reply_share、reply_threshold、reply_people 和视频的 comment_count
        （派任务时决定要不要带 reply_want）。skip_share_all=True：不取 reply_share >= 100（只回复）的博主的视频
        （小助手版本不够回复时用）。"""
        t = self.db.t
        skip = " AND b.reply_share < 100" if skip_share_all else ""
        return self.db.all(
            f"SELECT v.id, v.object_id, v.nonce_id, v.published_at, v.comment_count, v.material_refresh, b.finder_username, b.owner_id,"
            f" b.reply_share, b.reply_threshold, b.reply_people FROM {t('blog_videos')} v"
            f" JOIN {t('bloggers')} b ON b.id = v.blogger_id AND b.enabled = 1 AND b.helper_id = ?{skip}"
            f" WHERE v.material_status = 'wait' AND EXISTS (SELECT 1 FROM {t('blog_comments')} c"
            f" WHERE c.video_id = v.id AND c.status = 'pending')"
            f" ORDER BY v.published_at DESC, v.id LIMIT {int(limit)}", (int(helper_id),))

    def reset_blind_comments(self, helper_id: int, notes: tuple[str, ...], unsent_failure: str, now: int,
                             per_hour: int, skip_reason: str = "",
                             on_skip: Callable[[int, Exception], None] | None = None) -> int:
        """换新版小助手后重读：这台电脑的评论里，视频素材是 fallback 且 material_note 含 notes 之一（读不到视频）、
        评论还没发出（pending / drafted / flagged / approved，或 failed 且 reason 以 unsent_failure 开头）、
        不是人批准的（approved_by 为 NULL；自动批准不写 approved_by）的主行（reply_slot = 0），改回 pending 重新写稿，
        视频素材重置成 wait。回复热评类的主行同时改回 kind='comment'、清掉 reply_*（重新写稿时由写稿逻辑重新决定评论还是回复），
        force_comment 不动（退回过的仍然只发一级评论）。主行实际改回 pending 的那些视频，还没发出的兄弟行直接删掉
        （主行重写时按新候选重建；已发出、正在发送、失败的兄弟行不动，设计 5.5）。先改主行、再删兄弟行：主行在选出之后
        被领走（变成 sending）的视频，它的兄弟行不删。
        每一步都是条件更新，只改仍在这些状态的行（和正在发送、使用者操作的并发不冲突）；按 id 分批 IN 更新，
        往返次数跟批数走，不跟条数走。整批撞唯一键（DatabaseError）就逐行改：撞的那一行记跳过、原因 skip_reason、
        清目标两栏，并调 on_skip(评论 id, 异常)（记事件由调用方做，设计 5.2 第 10 条）。返回改回 pending 的评论数。
        视频的 found_at 重新计时（写稿等素材超时看它）：按小助手实际派素材任务的顺序（发布越新越先，同时刻 id 小的先，
        见 videos_needing_material）错开，见 restagger_materials。"""
        t = self.db.t

        def unsent(prefix: str) -> str:
            return (f"({prefix}status IN ('pending', 'drafted', 'flagged', 'approved')"
                    f" OR ({prefix}status = 'failed' AND {prefix}reason LIKE ?))")

        like = " OR ".join("v.material_note LIKE ?" for _ in notes)
        rows = self.db.all(
            f"SELECT c.id, c.video_id, c.status FROM {t('blog_comments')} c JOIN {t('blog_videos')} v ON v.id = c.video_id"
            f" WHERE c.helper_id = ? AND c.reply_slot = 0 AND c.approved_by IS NULL AND v.material_status = 'fallback'"
            f" AND ({like}) AND {unsent('c.')} ORDER BY v.published_at DESC, v.id, c.id",
            (int(helper_id), *[f"%{n}%" for n in notes], f"{unsent_failure}%"))
        if not rows:
            return 0
        order = list(dict.fromkeys(int(r["video_id"]) for r in rows))   # 视频按派素材任务的先后排，一条视频只算一次
        # 先重置视频再改评论：反过来的话，后台写稿可能在两步之间又按文案写一遍
        self.restagger_materials(order, now, per_hour, only_fallback=True)
        # 改回的行 reason 清成空串：整批改到的行数少于这一批时，按「现在 pending 且 reason 为空」认出改到的是哪些
        done = self._reset_rows(
            rows, "status = 'pending', content = '', reason = '', send_now_at = 0, claimed_at = 0, kind = 'comment',"
            " reply_comment_id = '', reply_nickname = '', reply_content = ''", (),
            f"approved_by IS NULL AND {unsent('')}", (f"{unsent_failure}%",), "approved_by IS NULL", skip_reason, on_skip,
            check_reason="")
        self.delete_unsent_siblings([int(r["video_id"]) for r in done])
        return len(done)

    def restagger_materials(self, video_ids: list[int], now: int, per_hour: int, *, only_fallback: bool = False) -> int:
        """视频素材重置成 wait 重新读（清掉摘要、热评、回复候选），found_at 按每小时能读几个错开：按 video_ids 的顺序
        （调用方按派素材任务的顺序排：发布越新越先，同时刻 id 小的先；重复的只算第一次）给第 k 个（从 0 数）
        found_at = now + (k // per_hour) × 3600，免得要读很多条时，后面的视频等不到读就被按文案写。
        挑哪些视频由调用方决定；only_fallback 时只改现在还是 fallback 的（重读重置）。返回改了几个视频。"""
        t = self.db.t("blog_videos")
        order = list(dict.fromkeys(int(v) for v in video_ids))
        per = max(1, int(per_hour))
        only = " AND material_status = 'fallback'" if only_fallback else ""
        n = 0
        for start in range(0, len(order), per):
            vids = order[start:start + per]
            for i in range(0, len(vids), RESET_BATCH):
                chunk = vids[i:i + RESET_BATCH]
                n += self.db.execute(
                    f"UPDATE {t} SET material_status = 'wait', material_tries = 0, material_note = '',"
                    f" material_used = '', summary = '', hot_comments = '', reply_candidates = '[]', material_at = 0, material_refresh = '',"
                    f" found_at = ?"
                    f" WHERE id IN ({', '.join('?' * len(chunk))}){only}",
                    (int(now) + start // per * 3600, *chunk))
        return n

    def delete_unsent_siblings(self, video_ids: list[int]) -> int:
        """这些视频还没发出的兄弟行（reply_slot > 0、pending / drafted / flagged / approved）直接删掉：改回重写时主行会按
        新候选重新建（设计 5.5）。已发出、正在发送、失败、跳过的不动。返回删了几行。"""
        t = self.db.t("blog_comments")
        ids = sorted({int(v) for v in video_ids})
        n = 0
        for i in range(0, len(ids), RESET_BATCH):
            chunk = ids[i:i + RESET_BATCH]
            n += self.db.execute(
                f"DELETE FROM {t} WHERE video_id IN ({', '.join('?' * len(chunk))}) AND reply_slot > 0"
                f" AND status IN ('pending', 'drafted', 'flagged', 'approved')", chunk)
        return n

    def unsent_main_videos(self, blogger_id: int) -> list[dict[str, Any]]:
        """这个博主有还没发出的主行（reply_slot = 0、pending / drafted / flagged / approved）的视频：id、素材状态、回复候选，
        按派素材任务的顺序排（发布越新越先，同时刻 id 小的先）。比例改成 100 时挑要重读的视频用。"""
        t = self.db.t
        return self.db.all(
            f"SELECT v.id, v.material_status, COALESCE(v.reply_candidates, '') AS reply_candidates FROM {t('blog_videos')} v"
            f" WHERE v.blogger_id = ? AND EXISTS (SELECT 1 FROM {t('blog_comments')} c WHERE c.video_id = v.id"
            f" AND c.blogger_id = ? AND c.reply_slot = 0 AND c.status IN ('pending', 'drafted', 'flagged', 'approved'))"
            f" ORDER BY v.published_at DESC, v.id", (int(blogger_id), int(blogger_id)))

    def reset_unsent_of_blogger(self, blogger_id: int, reason: str,
                                on_skip: Callable[[int, Exception], None] | None = None) -> list[int]:
        """比例从低于 100 改成 100（设计 5.5）：先定下要重写的主行（还没发出的：pending / drafted / flagged / approved，
        不论一级评论还是回复、是不是人批准的），先把这些主行改回 pending：清稿子、
        目标三栏、批准人、立即发送、领取时间，kind='comment'，reason 覆写成 reason（不能留着 REPLY_REPICK，否则写稿时
        会当成已经定下回复目标），再只删实际改回 pending 的那些视频还没发出的兄弟行（主行在选出之后被领走的视频，
        兄弟行不删）。主行已发出、正在发送、失败的视频不重写，它的没发兄弟行留着照常写稿（按设计 5.2
        第 5 条，永远不当一级评论）；跳过的主行也不动。整批撞唯一键就逐行改，撞的那一行记跳过（原因 reason）、
        清目标两栏、调 on_skip(评论 id, 异常)。返回改回 pending 的主行的 video_id（一行一个）。"""
        t = self.db.t("blog_comments")
        unsent = "status IN ('pending', 'drafted', 'flagged', 'approved')"
        rows = self.db.all(f"SELECT id, video_id, status FROM {t} WHERE blogger_id = ? AND reply_slot = 0 AND {unsent}"
                           f" ORDER BY id", (int(blogger_id),))
        why = _cut_reason(reason)
        done = self._reset_rows(rows, REWRITE_SETS, (why,), unsent, (), "", why, on_skip, check_reason=why)
        self.delete_unsent_siblings([int(r["video_id"]) for r in done])
        return [int(r["video_id"]) for r in done]

    def _reset_rows(self, rows: list[dict[str, Any]], sets: str, set_args: tuple[Any, ...], where: str,
                    where_args: tuple[Any, ...], row_where: str, skip_reason: str,
                    on_skip: Callable[[int, Exception], None] | None,
                    check_reason: str | None = None) -> list[dict[str, Any]]:
        """改回重写的共用写法：rows（带 id、video_id、status）按 RESET_BATCH 分批，一句 UPDATE … WHERE id IN (…) AND where。
        一批撞唯一键（DatabaseError）就这一批逐行改（条件 status = 读到的状态，再加 row_where）；逐行撞的那一行记跳过、
        原因 skip_reason、清目标两栏（让出那个人，设计 5.2 第 7a、10 条），调 on_skip(评论 id, 异常)。
        返回实际改回的行。整批改到的行数比这一批少（有的行刚被别处改了）时：给了 check_reason 就按「现在是 pending
        且原因是它」认出改到的是哪些，没给就只按条数取前面几行（调用方只要条数时用）。"""
        t = self.db.t("blog_comments")
        done: list[dict[str, Any]] = []
        for i in range(0, len(rows), RESET_BATCH):
            chunk = rows[i:i + RESET_BATCH]
            ids = [int(r["id"]) for r in chunk]
            marks = ", ".join("?" * len(ids))
            try:
                n = self.db.execute(f"UPDATE {t} SET {sets} WHERE id IN ({marks}) AND {where}",
                                    (*set_args, *ids, *where_args))
            except DatabaseError:
                done += self._reset_each(chunk, sets, set_args, row_where, skip_reason, on_skip)
                continue
            if n >= len(chunk) or check_reason is None:
                done += chunk[:n]
            else:
                hit = {int(r["id"]) for r in self.db.all(
                    f"SELECT id FROM {t} WHERE id IN ({marks}) AND status = 'pending' AND reason = ?", (*ids, check_reason))}
                done += [r for r in chunk if int(r["id"]) in hit]
        return done

    def _reset_each(self, rows: list[dict[str, Any]], sets: str, set_args: tuple[Any, ...], row_where: str,
                    skip_reason: str, on_skip: Callable[[int, Exception], None] | None) -> list[dict[str, Any]]:
        """_reset_rows 整批撞键后的逐行改（见那里）。"""
        t = self.db.t("blog_comments")
        extra = f" AND {row_where}" if row_where else ""
        done: list[dict[str, Any]] = []
        for r in rows:
            try:
                if self.db.execute(f"UPDATE {t} SET {sets} WHERE id = ? AND status = ?{extra}",
                                   (*set_args, int(r["id"]), r["status"])):
                    done.append(r)
            except DatabaseError as e:
                skipped = self.db.execute(
                    f"UPDATE {t} SET status = 'skipped', reason = ?, reply_comment_id = '', reply_nickname = ''"
                    f" WHERE id = ? AND status = ?", (_cut_reason(skip_reason), int(r["id"]), r["status"]))
                if skipped and on_skip is not None:
                    on_skip(int(r["id"]), e)
        return done

    def material_video(self, video_id: int) -> dict[str, Any] | None:
        """收素材时核对用：视频的素材状态，连同它的博主归哪台小助手、哪个使用者。视频或博主不在就是 None。"""
        t = self.db.t
        return self.db.one(
            f"SELECT v.id, v.blogger_id, v.material_status, v.material_refresh, b.helper_id, b.owner_id FROM {t('blog_videos')} v"
            f" JOIN {t('bloggers')} b ON b.id = v.blogger_id WHERE v.id = ?", (int(video_id),))

    def claim_material(self, video_id: int, now: int) -> bool:
        """wait → busy，记一次尝试和领取时间。条件更新，并发时只有一个人能领到。"""
        return self.db.execute(
            f"UPDATE {self.db.t('blog_videos')} SET material_status = 'busy', material_tries = material_tries + 1,"
            f" material_at = ? WHERE id = ? AND material_status = 'wait'", (int(now), int(video_id))) == 1

    def set_material(self, video_id: int, expect: str, **fields: Any) -> bool:
        """只在素材状态现在是 expect 时更新（只认 MATERIAL_FIELDS）。返回有没有改到。material_note 截到 200 字。"""
        bad = set(fields) - MATERIAL_FIELDS
        if bad:
            raise ValueError(f"不能修改的栏位：{', '.join(sorted(bad))}")
        if not fields:
            return False
        if isinstance(fields.get("material_note"), str):
            fields = {**fields, "material_note": fields["material_note"][:MAX_MATERIAL_NOTE]}
        sets = ", ".join(f"{k} = ?" for k in fields)
        return self.db.execute(
            f"UPDATE {self.db.t('blog_videos')} SET {sets} WHERE id = ? AND material_status = ?",
            (*fields.values(), int(video_id), expect)) == 1

    def busy_materials(self, helper_id: int | None = None) -> list[dict[str, Any]]:
        """正在收集（busy）的视频；给了 helper_id 就只看这台小助手的博主。"""
        t = self.db.t
        sql = (f"SELECT v.id, v.object_id, v.blogger_id, v.material_at, v.material_tries, v.material_refresh, b.owner_id, b.helper_id"
               f" FROM {t('blog_videos')} v JOIN {t('bloggers')} b ON b.id = v.blogger_id"
               f" WHERE v.material_status = 'busy'")
        args: list[Any] = []
        if helper_id is not None:
            sql += " AND b.helper_id = ?"
            args.append(int(helper_id))
        return self.db.all(sql + " ORDER BY v.material_at, v.id", args)

    def uploaded_materials(self, limit: int) -> list[dict[str, Any]]:
        """已上传、还没写摘要的视频，旧的在前。博主已删除的也列出来（owner_id、helper_id、nickname 是 NULL），
        让后台把它们改成 fallback、删掉截图目录，不用等平台重启。"""
        t = self.db.t
        return self.db.all(
            f"SELECT v.id, v.object_id, v.blogger_id, v.material_at, v.material_used, v.material_tries,"
            f" v.description, COALESCE(v.hot_comments, '') AS hot_comments, b.owner_id, b.helper_id, b.nickname, b.platform,"
            f" mh.ai_per_hour AS helper_ai_per_hour"
            f" FROM {t('blog_videos')} v LEFT JOIN {t('bloggers')} b ON b.id = v.blogger_id"
            f" LEFT JOIN {t('helpers')} mh ON mh.id = b.helper_id"
            f" WHERE v.material_status = 'uploaded' ORDER BY v.material_at, v.id LIMIT {int(limit)}")

    def set_material_cap(self, helper_id: int, cap: bool) -> None:
        """记这台小助手会不会收集素材。只在值变化时写库（心跳每次都调）。"""
        h = self.get_helper(helper_id)
        if h is None or int(h.get("material_cap") or 0) == int(bool(cap)):
            return
        self.db.execute(f"UPDATE {self.db.t('helpers')} SET material_cap = ? WHERE id = ?",
                        (int(bool(cap)), int(helper_id)))

    def material_count(self, helper_id: int, hour_key: int) -> int:
        """这台小助手在 hour_key（YYYYMMDDHH）这个小时已派出的素材任务数；不是这个小时就是 0。"""
        h = self.get_helper(helper_id)
        if h is None or int(h.get("material_hour") or 0) != int(hour_key):
            return 0
        return int(h.get("material_count") or 0)

    def add_material_count(self, helper_id: int, hour_key: int) -> None:
        """同一小时加 1；换了小时就从 1 重新算。material_count 要写在 material_hour 前面（MySQL 按顺序赋值）。"""
        self.db.execute(
            f"UPDATE {self.db.t('helpers')} SET material_count = CASE WHEN material_hour = ?"
            f" THEN material_count + 1 ELSE 1 END, material_hour = ? WHERE id = ?",
            (int(hour_key), int(hour_key), int(helper_id)))

    def skip_comment(self, cid: int, from_status: str, reason: str) -> bool:
        """把一条还没发出的评论记成跳过（只有现在还是 from_status 才改），同时清掉 reply_comment_id、reply_nickname
        （kind 不变，reply_content 留着给队列显示）：把这个人和这条评论让出来，唯一约束不会挡住以后别的行选他
        （设计 5.2 第 7a 条）。已发出、正在发送、失败（可能已发出）的行要照样占着这个人，不能从这里跳过。"""
        if from_status in ("sent", "sending", "failed"):
            raise ValueError(f"已发出或可能已发出的评论不能这样跳过：{from_status}")
        return self.transition_comment(cid, from_status, "skipped", reason=reason, reply_comment_id="",
                                       reply_nickname="")

    def reserve_target(self, cid: int, target: dict[str, Any] | None) -> bool:
        """写稿前先定这一行的去向（设计 5.2 第 10 条「先占人、再调 AI」），只改还是 pending 的行，不动状态和稿子：
        给了 target 就写 kind='reply' 和目标三栏（评论 ID、昵称、内容）；None 就写 kind='comment'、清目标三栏。
        撞唯一约束（这个人或这条评论已被这个视频别的行占了、这个视频已有一级评论）抛 DatabaseError；
        改到 0 行（这一行已经不是 pending）返回 False，调用方这时不调 AI。"""
        if target is None:
            vals: tuple[str, ...] = ("comment", "", "", "")
        else:
            vals = ("reply", str(target["comment_id"]), str(target["nickname"]), str(target.get("content") or ""))
        return self.db.execute(
            f"UPDATE {self.db.t('blog_comments')} SET kind = ?, reply_comment_id = ?, reply_nickname = ?,"
            f" reply_content = ? WHERE id = ? AND status = 'pending'", (*vals, int(cid))) == 1

    def add_sibling(self, owner_id: int, blogger_id: int, video_id: int, helper_id: int, target: dict[str, Any],
                    now: int) -> int:
        """给视频插一条兄弟行（kind='reply'、pending、稿子空、目标三栏照 target 填；新视频跟进插的目标三栏是空的，
        写稿时再挑人，空目标在唯一键里是 NULL，不互相撞），返回新 id。reply_slot 取这个视频这台电脑
        现有最大值 + 1，在同一句 INSERT … SELECT 里算（已发出的兄弟行可能还占着中间的编号，固定用 1…k−1 会撞键；
        设计 5.2 第 4 条）。撞唯一约束抛 DatabaseError，由调用方处理。"""
        t = self.db.t("blog_comments")
        return self.db.insert(
            f"INSERT INTO {t} (owner_id, blogger_id, video_id, helper_id, content, status, reason, created_at, kind,"
            f" reply_comment_id, reply_nickname, reply_content, reply_slot)"
            f" SELECT ?, ?, ?, ?, '', 'pending', '', ?, 'reply', ?, ?, ?, COALESCE(MAX(reply_slot), 0) + 1"
            f" FROM {t} WHERE video_id = ? AND helper_id = ?",
            (int(owner_id), int(blogger_id), int(video_id), int(helper_id), int(now), str(target["comment_id"]),
             str(target["nickname"]), str(target.get("content") or ""), int(video_id), int(helper_id)))

    def video_rows(self, video_id: int, helper_id: int) -> list[dict[str, Any]]:
        """这个视频这台电脑的全部行（主行和兄弟行，不论状态），按 reply_slot 排。"""
        return self.db.all(
            f"SELECT id, status, reason, kind, reply_slot, reply_comment_id, reply_nickname, reply_content"
            f" FROM {self.db.t('blog_comments')} WHERE video_id = ? AND helper_id = ? ORDER BY reply_slot, id",
            (int(video_id), int(helper_id)))

    def transition_comment(self, cid: int, from_status: str, to_status: str, **fields: Any) -> bool:
        """条件更新：只有评论现在还是 from_status 才改。返回有没有改到。"""
        bad = set(fields) - COMMENT_FIELDS
        if bad:
            raise ValueError(f"不能修改的栏位：{', '.join(sorted(bad))}")
        fields = _cut_fields(fields)
        sets = ", ".join(["status = ?", *(f"{k} = ?" for k in fields)])
        return self.db.execute(
            f"UPDATE {self.db.t('blog_comments')} SET {sets} WHERE id = ? AND status = ?",
            (to_status, *fields.values(), int(cid), from_status)) == 1

    def finish_draft(self, cid: int, to_status: str, kind: str, target_id: str, old_reason: str, **fields: Any) -> bool:
        """AI 写好后存稿（只认 COMMENT_FIELDS）：这一行还是 pending，而且去向（kind、目标评论 ID）和原因都还是调 AI 前
        的样子才改。AI 写稿那几秒里这一行被改回重写（比例改成 100、 重读：状态仍是 pending，但去向或原因变了）时
        改到 0 行，稿子丢掉，不会把回复稿落到已经改回一级评论的行上。返回有没有改到。"""
        bad = set(fields) - COMMENT_FIELDS
        if bad:
            raise ValueError(f"不能修改的栏位：{', '.join(sorted(bad))}")
        fields = _cut_fields(fields)
        sets = ", ".join(["status = ?", *(f"{k} = ?" for k in fields)])
        return self.db.execute(
            f"UPDATE {self.db.t('blog_comments')} SET {sets} WHERE id = ? AND status = 'pending' AND kind = ?"
            f" AND reply_comment_id = ? AND reason = ?",
            (to_status, *fields.values(), int(cid), kind, str(target_id), str(old_reason or ""))) == 1

    def approved_for_helper(self, helper_id: int, limit: int = 5, allow_reply: bool = True,
                            now: int | None = None) -> list[dict[str, Any]]:
        """这台电脑可以领的评论：已批准、博主没暂停（不看视频发布了多久）。allow_reply=False（电脑的小助手版本
        不能回热评）时在 SQL 里就不取 kind='reply' 的，免得一排回复挡住后面的一级评论。
        给了 now 时按同一视频回复间隔过滤（设计 5.3）：没要求「立即发送」的回复，如果同一视频同一台电脑别的行里
        可能已经发出的（sent 看 sent_at，sending / failed 看 claimed_at）最晚一条离 now 不到博主的 reply_gap_minutes
        分钟，这条先不取；在 SQL 里过滤，一排同视频的回复挡不住后面别的视频。「立即发送」的不等这个间隔。
        要求「立即发送」的排最前（先要求的先发）；其余视频发布得越新越先领，博主新发的视频不会被一批旧视频挡在后面。
        回复比例 100（只回复）的博主的一级评论一律不取（兜底：改成 100 后改回重写出错、或刚改完还没改回重写的那一瞬间，
        已批准的一级评论也不会发出去；它们留在队列里，等下次改回重写）。"""
        t = self.db.t
        no_reply = "" if allow_reply else " AND c.kind <> 'reply'"
        args: list[Any] = [int(helper_id)]
        gap = ""
        if now is not None:
            gap = (f" AND (c.kind <> 'reply' OR c.send_now_at > 0 OR NOT EXISTS (SELECT 1 FROM {t('blog_comments')} o"
                   f" WHERE o.video_id = c.video_id AND o.helper_id = c.helper_id AND o.id <> c.id"
                   f" AND ((o.status = 'sent' AND o.sent_at > ? - b.reply_gap_minutes * 60)"
                   f" OR (o.status IN ('sending', 'failed') AND o.claimed_at > ? - b.reply_gap_minutes * 60))))")
            args += [int(now), int(now)]
        return self.db.all(
            f"SELECT c.id, c.owner_id, c.content, c.blogger_id, c.video_id, c.helper_id, c.send_now_at, c.kind, c.reply_comment_id, c.reply_nickname,"
            f" v.object_id, v.nonce_id, v.published_at,"
            f" b.finder_username, b.nickname, b.skip_commented FROM {t('blog_comments')} c JOIN {t('blog_videos')} v ON v.id = c.video_id"
            f" JOIN {t('bloggers')} b ON b.id = c.blogger_id AND b.enabled = 1"
            f" WHERE c.helper_id = ? AND c.status = 'approved'{no_reply}{gap}"
            f" AND (c.kind = 'reply' OR b.reply_share < 100)"
            f" ORDER BY CASE WHEN c.send_now_at > 0 THEN 0 ELSE 1 END, c.send_now_at, v.published_at DESC, c.id"
            f" LIMIT {int(limit)}", args)

    def drop_candidate(self, video_id: int, comment_id: str) -> bool:
        """从视频的回复候选（reply_candidates）里删掉 comment_id 这一条（小助手报它不在了，设计 5.4）。
        乐观并发：读出原文、去掉这一条、条件更新回去（WHERE reply_candidates = 读到的原文），别处同时改了候选
        （重新读到素材等）就改到 0 行，重读再删，最多 DROP_TRIES 次；仍改不到返回 False，不抛。
        返回有没有删掉（候选里本来就没有这一条、视频不在、JSON 坏了都是 False）。"""
        want = str(comment_id or "").strip()
        if not want:
            return False
        t = self.db.t("blog_videos")
        for _ in range(DROP_TRIES):
            got = self.db.one(f"SELECT reply_candidates FROM {t} WHERE id = ?", (int(video_id),))
            text = (got or {}).get("reply_candidates")
            if not text:
                return False
            try:
                items = json.loads(text)
            except (TypeError, ValueError):
                return False
            if not isinstance(items, list):
                return False
            # 候选存进库前过了 clean_reply_candidates（comment_id 去空白、截 128 字）：按同样的样子比
            keep = [c for c in items
                    if not (isinstance(c, dict) and str(c.get("comment_id") or "").strip()[:128] == want)]
            if len(keep) == len(items):
                return False
            if self.db.execute(f"UPDATE {t} SET reply_candidates = ? WHERE id = ? AND reply_candidates = ?",
                               (json.dumps(keep, ensure_ascii=False), int(video_id), text)) == 1:
                return True
        return False

    def reply_gone_repick(self, cid: int, reason: str) -> bool:
        """要回复的评论不在了（设计 5.4）：正在发送（sending）的回复行回到 pending，清掉稿子、目标三栏、批准人、
        立即发送、领取时间，写上 reason；kind 不变（还是回复），重写时按设计 5.2 第 5 条换人。
        只清目标、不占新的人，不会撞唯一约束。返回有没有改到（已不是 sending、不是回复都是 False）。"""
        return self.db.execute(
            f"UPDATE {self.db.t('blog_comments')} SET status = 'pending', content = '', reply_comment_id = '',"
            f" reply_nickname = '', reply_content = '', approved_by = NULL, send_now_at = 0, claimed_at = 0, reason = ?"
            f" WHERE id = ? AND status = 'sending' AND kind = 'reply'", (_cut_reason(reason), int(cid))) == 1

    def reply_gone_to_comment(self, cid: int, reason: str) -> bool:
        """回复的热评不在了：一句条件更新退回改写一级评论。只改「正在发送、是回复、还没退回过（force_comment = 0）」的，
        所以同一条只会退一次（退回后 kind 是 comment、force_comment = 1，再报同样的失败也进不来）。
        回到 pending 重新写稿：清掉 reply_*、稿子、批准人、领取时间、立即发送要求。返回有没有改到。"""
        return self.db.execute(
            f"UPDATE {self.db.t('blog_comments')} SET status = 'pending', kind = 'comment', force_comment = 1,"
            f" reply_comment_id = '', reply_nickname = '', reply_content = '', content = '', reason = ?,"
            f" approved_by = NULL, send_now_at = 0, claimed_at = 0"
            f" WHERE id = ? AND status = 'sending' AND kind = 'reply' AND force_comment = 0",
            (_cut_reason(reason), int(cid))) == 1

    def claim_comment(self, cid: int, helper_id: int, now: int, sender_wx: str = "", sender_self: str = "") -> bool:
        """领取：UPDATE … WHERE status='approved'，影响 1 行才算领到（并发时只有一个人能领到）。
        「立即发送」的要求同时清掉：之后发送失败再重发，不会还带着旧的要求插队。
        同时记下这条是哪个微信发的（领走那一刻电脑上的个人微信号、视频号身份；重发时按新领走的微信改写）。"""
        return self.db.execute(
            f"UPDATE {self.db.t('blog_comments')} SET status = 'sending', claimed_at = ?, send_now_at = 0,"
            f" sender_wx = ?, sender_self = ?"
            f" WHERE id = ? AND helper_id = ? AND status = 'approved'",
            (int(now), str(sender_wx or "")[:128], str(sender_self or "")[:191], int(cid), int(helper_id))) == 1

    def request_send_now(self, cid: int, now: int) -> bool:
        """一条已批准、还没要求过的评论记下「立即发送」的时间。返回有没有改到（已经要求过、不是 approved 都是 False，
        由调用方再查状态分辨）。条件更新：和小助手领取（WHERE status='approved'）抢，只有一边能改到。"""
        return self.db.execute(
            f"UPDATE {self.db.t('blog_comments')} SET send_now_at = ?"
            f" WHERE id = ? AND status = 'approved' AND send_now_at = 0", (int(now), int(cid))) == 1

    def request_send_now_all(self, owner_id: int | None, now: int, ids: list[int] | None = None) -> int:
        """owner_id 名下（None＝所有人）已批准、还没要求过的评论记下「立即发送」的时间（一条 SQL）。返回改了几条。
        给了 ids 就只在这些评论里挑（页面只传现在发得了的那几条）；ids 是空列表就一条都不改。"""
        if ids is not None and not ids:
            return 0
        sql = (f"UPDATE {self.db.t('blog_comments')} SET send_now_at = ?"
               f" WHERE status = 'approved' AND send_now_at = 0")
        args: list[Any] = [int(now)]
        if owner_id is not None:
            sql += " AND owner_id = ?"
            args.append(int(owner_id))
        if ids is not None:
            picked = sorted({int(i) for i in ids})
            sql += f" AND id IN ({', '.join('?' * len(picked))})"
            args.extend(picked)
        return self.db.execute(sql, args)

    def retry_all_failed(self, owner_id: int | None, unconfirmed: tuple[str, ...], blind_prefix: str,
                         reread_ok: Callable[[Any], bool], dry_run: bool = False, rewrite_reason: str = "",
                         on_skip: Callable[[int, Exception], None] | None = None,
                         platform: str | None = None) -> dict[str, int]:
        """「失败与未确认」的全部重发（platform 给了就只动这个平台的博主的评论，博主删了的算视频号）：owner_id 名下（None＝所有人）status='failed' 的评论里，
        reason 以 unconfirmed 里任一前缀开头的（可能已经发出）不动、计 unconfirmed；
        reason 以 blind_prefix 开头、且这条评论的电脑版本过不了 reread_ok（旧版照样读不到视频）的不动、计 blind；
        其余里比例 100（只回复）博主的一级评论（kind='comment'）不改成 approved（派发端不派，会一直停在排队中），
        改回重写（同 reset_unsent_of_blogger 对主行的处理，原因 rewrite_reason），计 rewritten；
        剩下的改成 approved，reason / send_now_at / claimed_at 清零，approved_by 不改（批量重发不算逐条人工批准）。
        条件更新（AND status='failed'），按 id 分批 IN 更新（RESET_BATCH）；count、rewritten 是实际改到的条数。
        改回重写整批撞 DatabaseError 就逐行改，撞的那一行记跳过、调 on_skip（同 _reset_rows）。
        dry_run 只数不改（count、rewritten 是现在能重发、会改回重写的条数）。"""
        t = self.db.t
        sql = (f"SELECT c.id, c.video_id, c.status, c.reason, c.kind, b.reply_share, h.version, h.exec_kind FROM {t('blog_comments')} c"
               f" LEFT JOIN {t('helpers')} h ON h.id = c.helper_id"
               f" LEFT JOIN {t('bloggers')} b ON b.id = c.blogger_id WHERE c.status = 'failed'")
        args: list[Any] = []
        if owner_id is not None:
            sql += " AND c.owner_id = ?"
            args.append(int(owner_id))
        if platform:
            sql += " AND COALESCE(b.platform, 'wechat') = ?"
            args.append(platform)
        ids: list[int] = []
        rewrite: list[dict[str, Any]] = []
        skipped = {"unconfirmed": 0, "blind": 0}
        for r in self.db.all(sql, args):
            reason = str(r["reason"] or "")
            if any(reason.startswith(p) for p in unconfirmed):
                skipped["unconfirmed"] += 1
            elif (reason.startswith(blind_prefix) and (r["exec_kind"] or "wechat_pc") == "wechat_pc"   # 只有电脑小助手有版本
                  and not reread_ok(r["version"])):
                skipped["blind"] += 1
            elif r["kind"] == "comment" and int(r["reply_share"] or 0) >= 100:
                rewrite.append(r)
            else:
                ids.append(int(r["id"]))
        if dry_run:
            return {"count": len(ids), **skipped, "rewritten": len(rewrite)}
        n = 0
        for i in range(0, len(ids), RESET_BATCH):
            chunk = ids[i:i + RESET_BATCH]
            n += self.db.execute(
                f"UPDATE {t('blog_comments')} SET status = 'approved', reason = '', send_now_at = 0, claimed_at = 0"
                f" WHERE id IN ({', '.join('?' * len(chunk))}) AND status = 'failed'", chunk)
        return {"count": n, **skipped, "rewritten": len(self._rewrite_failed(rewrite, rewrite_reason, on_skip))}

    def rewrite_failed_comment(self, cid: int, reason: str,
                               on_skip: Callable[[int, Exception], None] | None = None) -> str | None:
        """单条重发：这条是比例 100（只回复）博主的失败一级评论时改回重写（见 retry_all_failed），返回 'rewritten'；
        撞 DatabaseError 记成跳过时返回 'skipped'；不是这种评论（或已经不是失败）返回 None，由调用方照旧改成 approved。"""
        t = self.db.t
        row = self.db.one(f"SELECT id, video_id, status FROM {t('blog_comments')} WHERE id = ? AND status = 'failed'"
                          f" AND kind = 'comment' AND blogger_id IN (SELECT id FROM {t('bloggers')}"
                          f" WHERE reply_share >= 100)", (int(cid),))
        if row is None:
            return None
        hit: list[int] = []

        def skip(i: int, e: Exception) -> None:
            hit.append(i)
            if on_skip is not None:
                on_skip(i, e)
        if self._rewrite_failed([row], reason, skip):
            return "rewritten"
        return "skipped" if hit else None

    def _rewrite_failed(self, rows: list[dict[str, Any]], reason: str,
                        on_skip: Callable[[int, Exception], None] | None) -> list[dict[str, Any]]:
        """比例 100 博主的失败一级评论改回重写（rows 带 id、video_id、status）：条件更新只改还是 failed、还是一级评论、
        博主还是比例 100 的，写法同 reset_unsent_of_blogger（整批 → 逐行）。只清目标，兄弟行不动。返回实际改回的行。"""
        if not rows:
            return []
        why = _cut_reason(reason)
        share_all = (f"kind = 'comment' AND blogger_id IN (SELECT id FROM {self.db.t('bloggers')}"
                     f" WHERE reply_share >= 100)")
        return self._reset_rows(rows, REWRITE_SETS, (why,), f"status = 'failed' AND {share_all}", (), share_all,
                                why, on_skip, check_reason=why)

    def recent_send_counts(self, owner_id: int | None, since: int, unconfirmed_prefix: str) -> dict[int, int]:
        """每台小助手 since 以来发了几条（一条分组 SQL）：条件和 sent_times 一样，已发的、正在发的、结果未确认的
        都算（可能已经发出）。给「排队发送」逐条说明「每天上限发满了」用。"""
        sql = (f"SELECT helper_id, COUNT(*) AS n FROM {self.db.t('blog_comments')}"
               f" WHERE ((sent_at >= ?) OR (status = 'sending' AND claimed_at >= ?)"
               f" OR (status = 'failed' AND reason LIKE ? AND claimed_at >= ?))")
        args: list[Any] = [int(since), int(since), unconfirmed_prefix + "%", int(since)]
        if owner_id is not None:
            sql += " AND owner_id = ?"
            args.append(int(owner_id))
        return {int(r["helper_id"]): int(r["n"]) for r in self.db.all(sql + " GROUP BY helper_id", args)}

    def sent_times(self, helper_id: int, since: int, unconfirmed_prefix: str) -> list[int]:
        """这个小助手 since 以来的发送时间：已发的取 sent_at；正在发的、结果未确认的（可能已经发出）取 claimed_at。"""
        t = self.db.t
        rows = self.db.all(
            f"SELECT sent_at, claimed_at, status FROM {t('blog_comments')} WHERE helper_id = ?"
            f" AND ((sent_at >= ?) OR (status = 'sending' AND claimed_at >= ?)"
            f" OR (status = 'failed' AND reason LIKE ? AND claimed_at >= ?))",
            (int(helper_id), int(since), int(since), unconfirmed_prefix + "%", int(since)))
        return [int(r["sent_at"] if r["status"] == "sent" else r["claimed_at"]) for r in rows]

    @staticmethod
    def _sent_by(maybe_sent: tuple[str, ...], identities: tuple[str, ...]) -> tuple[str, list[Any]]:
        """「这个微信发过」的条件：已发出、正在发，或者失败但原因以 maybe_sent 里任一前缀开头（可能已经发出）；
        而且发的微信（领走时记下的 sender_wx / sender_self）在 identities 里。identities 要非空。"""
        sql = "(c.status IN ('sent', 'sending')"
        args: list[Any] = []
        for prefix in maybe_sent:
            sql += " OR (c.status = 'failed' AND c.reason LIKE ?)"
            args.append(prefix + "%")
        marks = ", ".join("?" * len(identities))
        sql += f") AND (c.sender_wx IN ({marks}) OR c.sender_self IN ({marks}))"
        return sql, args + list(identities) * 2

    def video_commented(self, object_id: str, exclude_id: int, maybe_sent: tuple[str, ...],
                        identities: tuple[str, ...], exclude_video_id: int | None = None,
                        exclude_helper_id: int | None = None) -> bool:
        """这个微信（identities：个人微信号、视频号身份）有没有已经评论过这个视频（object_id，跨博主记录、跨电脑、
        跨使用者：删了博主再加回来、换了电脑也认得出）。exclude_id 是这条评论自己；exclude_video_id、exclude_helper_id 是这条评论
        所在的视频记录和负责电脑：两个都给时，同一视频记录、同一台电脑下的别的行（主行和兄弟行）互相不算；
        别的博主记录下、或同一视频但是别的电脑（换电脑前的旧电脑）发的照样算。按发的时候记下的微信认，
        同一台电脑换了一个微信，新微信照常评论。identities 全空返回 False。"""
        ids = tuple(sorted({i for i in identities if i}))
        if not ids:
            return False
        t = self.db.t
        cond, args = self._sent_by(maybe_sent, ids)
        same = ""
        extra: list[Any] = []
        if exclude_video_id is not None and exclude_helper_id is not None:
            same = " AND NOT (c.video_id = ? AND c.helper_id = ?)"
            extra = [int(exclude_video_id), int(exclude_helper_id)]
        return self.db.one(
            f"SELECT 1 FROM {t('blog_comments')} c JOIN {t('blog_videos')} v ON v.id = c.video_id"
            f" WHERE v.object_id = ? AND c.id <> ?{same} AND {cond} LIMIT 1",
            [str(object_id), int(exclude_id), *extra, *args]) is not None

    def commented_objects(self, object_ids: list[str], maybe_sent: tuple[str, ...],
                          identities: tuple[str, ...]) -> set[str]:
        """一批视频里这个微信已经评论过哪些（同 video_commented，不排除哪一条：只给还没发的评论、或还没建评论的视频用）。
        每 200 个一句 IN 查询，不按条查库。"""
        ids = tuple(sorted({i for i in identities if i}))
        objs = list(dict.fromkeys(str(o) for o in object_ids if o))
        found: set[str] = set()
        if not ids:
            return found
        t = self.db.t
        cond, args = self._sent_by(maybe_sent, ids)
        for i in range(0, len(objs), 200):
            part = objs[i:i + 200]
            rows = self.db.all(
                f"SELECT DISTINCT v.object_id FROM {t('blog_comments')} c JOIN {t('blog_videos')} v ON v.id = c.video_id"
                f" WHERE v.object_id IN ({', '.join('?' * len(part))}) AND {cond}", [*part, *args])
            found.update(str(r["object_id"]) for r in rows)
        return found

    def commented_videos(self, object_ids: list[str], maybe_sent: tuple[str, ...],
                         identities: tuple[str, ...]) -> dict[str, set[tuple[int, int]]]:
        """一批视频（object_id）里这个微信评论过哪些、各是在哪些（视频记录 video_id、电脑 helper_id）下评论的：
        object_id → {(video_id, helper_id)}。给还没发的评论用：一行扣掉自己的（video_id, helper_id）再看，自己这个视频
        这台电脑下的主行和兄弟行不互相挡；别的博主记录下、或同一视频别的电脑（旧电脑）发的照样挡。每 200 个一句 IN 查询。"""
        ids = tuple(sorted({i for i in identities if i}))
        objs = list(dict.fromkeys(str(o) for o in object_ids if o))
        found: dict[str, set[tuple[int, int]]] = {}
        if not ids:
            return found
        t = self.db.t
        cond, args = self._sent_by(maybe_sent, ids)
        for i in range(0, len(objs), 200):
            part = objs[i:i + 200]
            rows = self.db.all(
                f"SELECT DISTINCT v.object_id, c.video_id, c.helper_id FROM {t('blog_comments')} c"
                f" JOIN {t('blog_videos')} v ON v.id = c.video_id"
                f" WHERE v.object_id IN ({', '.join('?' * len(part))}) AND {cond}", [*part, *args])
            for r in rows:
                found.setdefault(str(r["object_id"]), set()).add((int(r["video_id"]), int(r["helper_id"])))
        return found

    def count_skipped_old(self, blogger_id: int, added_at: int, reason: str) -> int:
        """这个博主因为 reason（跳过已评论）跳掉的旧视频数：看主页时它们仍占着从主页顶上读下来的条数。"""
        t = self.db.t
        return int(self.db.scalar(
            f"SELECT COUNT(*) FROM {t('blog_videos')} v WHERE v.blogger_id = ? AND v.published_at > 0"
            f" AND v.published_at < ? AND EXISTS (SELECT 1 FROM {t('blog_comments')} c WHERE c.video_id = v.id"
            f" AND c.status = 'skipped' AND c.reason = ?)", (int(blogger_id), int(added_at), reason)) or 0)

    def unsent_of_blogger(self, blogger_id: int) -> list[dict[str, Any]]:
        """这个博主还没发出的评论（还没写稿、待确认、转人工、排队发送），连同视频编号、发布时间和负责电脑的微信身份：
        打开「跳过已评论」时用来把已经评论过的视频一次清掉。正在发的不动。"""
        t = self.db.t
        return self.db.all(
            f"SELECT c.id, c.status, c.video_id, c.helper_id, v.object_id, v.published_at, h.wx_username, h.self_username"
            f" FROM {t('blog_comments')} c JOIN {t('blog_videos')} v ON v.id = c.video_id"
            f" LEFT JOIN {t('helpers')} h ON h.id = c.helper_id"
            f" WHERE c.blogger_id = ? AND c.status IN ('pending', 'drafted', 'flagged', 'approved')", (int(blogger_id),))

    def reserve_gap(self, helper_id: int, now: int, next_at: int) -> bool:
        """占住评论间隔：只有 next_comment_at 已经过了才改，影响 1 行才算占到（同一台电脑并发轮询只有一个通过）。"""
        return self.db.execute(
            f"UPDATE {self.db.t('helpers')} SET next_comment_at = ? WHERE id = ? AND next_comment_at <= ?",
            (int(next_at), int(helper_id), int(now))) == 1

    def release_gap(self, helper_id: int, reserved_at: int, previous: int) -> int:
        """没领到任何评论：把间隔还原（只有还是我占的那个值才还原）。"""
        return self.db.execute(
            f"UPDATE {self.db.t('helpers')} SET next_comment_at = ? WHERE id = ? AND next_comment_at = ?",
            (int(previous), int(helper_id), int(reserved_at)))

    def swap_gap(self, helper_id: int, expect: int, next_at: int) -> bool:
        """「立即发送」改普通排队的间隔：next_comment_at 还是读到的 expect 才改成 next_at（next_at 一定和 expect 不同），
        影响 1 行才算改到。两次领取至少隔 20 秒不靠这一句，靠先占 take_claim_slot。"""
        return self.db.execute(
            f"UPDATE {self.db.t('helpers')} SET next_comment_at = ? WHERE id = ? AND next_comment_at = ?",
            (int(next_at), int(helper_id), int(expect))) == 1

    def cap_next_comment(self, helper_id: int, latest: int) -> int:
        """下一条评论最早的时间只往前提：比 latest 晚的改成 latest，不晚的不动（一句条件更新，SQLite、MySQL 都能跑）。
        保存限额时用：间隔设很大、领过一条之后改回小值，不能让队列卡到旧的大间隔写下的时间。"""
        return self.db.execute(
            f"UPDATE {self.db.t('helpers')} SET next_comment_at = ? WHERE id = ? AND next_comment_at > ?",
            (int(latest), int(helper_id), int(latest)))

    def take_claim_slot(self, helper_id: int, now: int, floor: int) -> bool:
        """领评论之前先占住这台电脑的「上次领取时间」：离上次领取至少 floor 秒才改成 now，影响 1 行才算占到。
        条件写在同一句 UPDATE 里，同一台电脑并发的轮询（哪怕在不同进程）同一时间只有一个占得到。"""
        return self.db.execute(
            f"UPDATE {self.db.t('helpers')} SET last_claim_at = ? WHERE id = ? AND last_claim_at <= ?",
            (int(now), int(helper_id), int(now) - int(floor))) == 1

    def free_claim_slot(self, helper_id: int, taken_at: int, previous: int) -> int:
        """占了位却没领到评论：还原上次领取时间（只有还是我占的那个值才还原），不白白挡住 20 秒。"""
        return self.db.execute(
            f"UPDATE {self.db.t('helpers')} SET last_claim_at = ? WHERE id = ? AND last_claim_at = ?",
            (int(previous), int(helper_id), int(taken_at)))

    def expire_sending(self, now: int, timeout: int, reason: str, helper_id: int | None = None) -> int:
        """sending 超过 timeout 秒没回报 → failed（reason 以「结果未确认：」开头）。"""
        sql = (f"UPDATE {self.db.t('blog_comments')} SET status = 'failed', reason = ?"
               f" WHERE status = 'sending' AND claimed_at < ?")
        args: list[Any] = [_cut_reason(reason), int(now) - int(timeout)]
        if helper_id is not None:
            sql += " AND helper_id = ?"
            args.append(int(helper_id))
        return self.db.execute(sql, args)

    def overwrite_unconfirmed(self, cid: int, helper_id: int, to_status: str, unconfirmed_prefix: str,
                              **fields: Any) -> bool:
        """已被记成「结果未确认」的失败评论，同一个小助手迟到的结果可以覆盖它。"""
        bad = set(fields) - COMMENT_FIELDS
        if bad:
            raise ValueError(f"不能修改的栏位：{', '.join(sorted(bad))}")
        fields = _cut_fields(fields)
        sets = ", ".join(["status = ?", *(f"{k} = ?" for k in fields)])
        return self.db.execute(
            f"UPDATE {self.db.t('blog_comments')} SET {sets} WHERE id = ? AND helper_id = ? AND status = 'failed'"
            f" AND reason LIKE ?", (to_status, *fields.values(), int(cid), int(helper_id), unconfirmed_prefix + "%")) == 1

    # ---- 网页：列表、统计、删除 ----

    def count_bloggers(self, helper_id: int) -> int:
        return int(self.db.scalar(f"SELECT COUNT(*) FROM {self.db.t('bloggers')} WHERE helper_id = ?",
                                  (int(helper_id),)) or 0)

    def list_bloggers(self, owner_id: int | None) -> list[dict[str, Any]]:
        """博主，连同「等着处理的评论数」（waiting：待写稿、待审核、需人工、已批准还没发）。owner_id 为 None＝所有人。"""
        t = self.db.t
        sql = (f"SELECT b.*, (SELECT COUNT(*) FROM {t('blog_comments')} c WHERE c.blogger_id = b.id"
               f" AND c.status IN ('pending', 'drafted', 'flagged', 'approved')) AS waiting FROM {t('bloggers')} b")
        args: list[Any] = []
        if owner_id is not None:
            sql += " WHERE b.owner_id = ?"
            args.append(int(owner_id))
        return self.db.all(sql + " ORDER BY b.id", args)

    def comment_counts(self, owner_id: int | None, platform: str | None = None) -> dict[str, int]:
        """各状态的评论数；platform 给了就只算这个平台的博主的（博主删了的评论算视频号：旧数据都是视频号）。"""
        t = self.db.t
        sql = f"SELECT c.status AS status, COUNT(*) AS n FROM {t('blog_comments')} c"
        args: list[Any] = []
        if platform:
            sql += f" LEFT JOIN {t('bloggers')} b ON b.id = c.blogger_id WHERE COALESCE(b.platform, 'wechat') = ?"
            args.append(platform)
        else:
            sql += " WHERE 1 = 1"
        if owner_id is not None:
            sql += " AND c.owner_id = ?"
            args.append(int(owner_id))
        rows = self.db.all(sql + " GROUP BY c.status", args)
        return {r["status"]: int(r["n"]) for r in rows}

    def sent_counts(self, owner_id: int | None, since: int) -> dict[int, int]:
        """每台小助手 since 以来发出（status=sent）的评论数。"""
        sql = (f"SELECT helper_id, COUNT(*) AS n FROM {self.db.t('blog_comments')}"
               f" WHERE status = 'sent' AND sent_at >= ?")
        args: list[Any] = [int(since)]
        if owner_id is not None:
            sql += " AND owner_id = ?"
            args.append(int(owner_id))
        return {int(r["helper_id"]): int(r["n"]) for r in self.db.all(sql + " GROUP BY helper_id", args)}

    def list_comments(self, owner_id: int | None, status: str = "", blogger_id: int | None = None,
                      limit: int = 100, platform: str | None = None) -> list[dict[str, Any]]:
        """评论列表（一条 SQL）。除了页面要显示的，还带上算「处理中」阶段要的几项，取法和 pending_for_drafting
        一致：博主有没有暂停（blogger_on）、评论那台电脑的总开关（auto_on）、博主那台电脑会不会收集素材
        （material_cap）、博主归哪台电脑（blogger_helper_id）、视频发现和开始收集素材的时间。"""
        t = self.db.t
        # 素材栏位（AI 看到的内容）：视频行不在时（LEFT JOIN 落空）一律当空
        sql = (f"SELECT c.id, c.owner_id, c.blogger_id, c.helper_id, c.content, c.status, c.reason, c.created_at,"
               f" c.sent_at, c.verified_at, c.send_now_at, c.kind, c.reply_nickname, c.reply_content, v.description, v.published_at,"
               f" b.nickname AS blogger_nickname, b.finder_username AS blogger_username, b.platform AS blogger_platform,"
               f" COALESCE(v.summary, '') AS summary, COALESCE(v.material_used, '') AS material_used,"
               f" COALESCE(v.material_note, '') AS material_note, COALESCE(v.material_status, '') AS material_status,"
               f" COALESCE(v.material_at, 0) AS material_at, COALESCE(v.found_at, 0) AS found_at,"
               f" COALESCE(b.enabled, 0) AS blogger_on, b.helper_id AS blogger_helper_id,"
               f" COALESCE(h.auto_enabled, 0) AS auto_on, COALESCE(mh.material_cap, 0) AS material_cap,"
               f" COALESCE(b.reply_share, 50) AS reply_share"
               f" FROM {t('blog_comments')} c LEFT JOIN {t('blog_videos')} v ON v.id = c.video_id"
               f" LEFT JOIN {t('bloggers')} b ON b.id = c.blogger_id"
               f" LEFT JOIN {t('helpers')} h ON h.id = c.helper_id"
               f" LEFT JOIN {t('helpers')} mh ON mh.id = b.helper_id WHERE 1 = 1")
        args: list[Any] = []
        if owner_id is not None:
            sql += " AND c.owner_id = ?"
            args.append(int(owner_id))
        if status:
            sql += " AND c.status = ?"
            args.append(status)
        if blogger_id is not None:
            sql += " AND c.blogger_id = ?"
            args.append(int(blogger_id))
        if platform:                                    # 评论博主页的平台分页：只要这个平台的博主的评论
            sql += " AND COALESCE(b.platform, 'wechat') = ?"
            args.append(platform)
        return self.db.all(sql + f" ORDER BY c.id DESC LIMIT {int(limit)}", args)

    def pending_groups(self, owner_id: int | None, cutoff: int, platform: str | None = None) -> list[dict[str, Any]]:
        """还没写稿（pending）的评论，按决定「处理中」阶段的几项分组计数（一条 SQL，不随评论条数多查）。
        栏位名和 list_comments 一样，另有 waited_out（视频发现时间 <= cutoff，即等素材已超时）和 n（条数）。
        reply_share 只分「100（只回复）」和「低于 100」两组（低于 100 一律给 0）：阶段只看是不是 100，组数不随比例变多。
        分组键里评论那台电脑、博主那台电脑都只取 id：一个使用者最多 3 台，组数不会随评论变多。别名都不和栏位同名（MySQL、SQLite
        的 GROUP BY 别名写法一致）。"""
        t = self.db.t
        sql = (f"SELECT c.owner_id AS g_owner, c.helper_id AS g_chelper, COALESCE(v.material_status, '') AS g_mat,"
               f" COALESCE(b.enabled, 0) AS g_on, COALESCE(h.auto_enabled, 0) AS g_auto,"
               f" b.helper_id AS g_helper, COALESCE(mh.material_cap, 0) AS g_cap,"
               f" CASE WHEN v.found_at <= ? THEN 1 ELSE 0 END AS g_late,"
               f" CASE WHEN b.reply_share >= 100 THEN 1 ELSE 0 END AS g_all, COUNT(*) AS n"
               f" FROM {t('blog_comments')} c LEFT JOIN {t('blog_videos')} v ON v.id = c.video_id"
               f" LEFT JOIN {t('bloggers')} b ON b.id = c.blogger_id"
               f" LEFT JOIN {t('helpers')} h ON h.id = c.helper_id"
               f" LEFT JOIN {t('helpers')} mh ON mh.id = b.helper_id WHERE c.status = 'pending'")
        args: list[Any] = [int(cutoff)]
        if owner_id is not None:
            sql += " AND c.owner_id = ?"
            args.append(int(owner_id))
        if platform:
            sql += " AND COALESCE(b.platform, 'wechat') = ?"
            args.append(platform)
        sql += " GROUP BY g_owner, g_chelper, g_mat, g_on, g_auto, g_helper, g_cap, g_late, g_all"
        return [{"owner_id": r["g_owner"], "helper_id": r["g_chelper"], "material_status": r["g_mat"], "blogger_on": r["g_on"],
                 "auto_on": r["g_auto"], "blogger_helper_id": r["g_helper"], "material_cap": r["g_cap"],
                 "waited_out": r["g_late"], "reply_share": 100 if r["g_all"] else 0,
                 "material_at": 0, "n": int(r["n"])} for r in self.db.all(sql, args)]

    def count_approved(self, helper_id: int) -> int:
        """这台电脑排队等发的评论数（已批准、博主没暂停；和 approved_for_helper 的条件一样）。"""
        t = self.db.t
        return int(self.db.scalar(
            f"SELECT COUNT(*) FROM {t('blog_comments')} c JOIN {t('bloggers')} b ON b.id = c.blogger_id"
            f" AND b.enabled = 1 WHERE c.helper_id = ? AND c.status = 'approved'", (int(helper_id),)) or 0)

    def delete_blogger(self, bid: int) -> int:
        """删博主和它还没发出的评论（已发出、正在发的、发送失败的留着：失败的可能其实已经发出，当历史）。"""
        t = self.db.t
        self.db.execute(
            f"DELETE FROM {t('blog_comments')} WHERE blogger_id = ?"
            f" AND status IN ('pending', 'drafted', 'approved', 'flagged', 'skipped')", (int(bid),))
        return self.db.execute(f"DELETE FROM {t('bloggers')} WHERE id = ?", (int(bid),))

    def move_unsent_comments(self, bid: int, helper_id: int) -> tuple[int, int]:
        """博主换了电脑：还没发出的评论跟着换（小助手只领自己的评论）。返回 (搬过去几条, 跳过几条)。
        先整批 UPDATE；新电脑在同一视频上已有行，撞唯一键（DatabaseError）就逐行改：撞的那一行不搬，记 skipped、
        原因 MOVE_TAKEN、清掉目标两栏（让出那个人），其余照搬。记事件由调用方做。"""
        t = self.db.t("blog_comments")
        unsent = "status IN ('pending', 'drafted', 'approved', 'flagged')"
        try:
            return self.db.execute(f"UPDATE {t} SET helper_id = ? WHERE blogger_id = ? AND {unsent}",
                                   (int(helper_id), int(bid))), 0
        except DatabaseError:
            pass
        moved = skipped = 0
        for row in self.db.all(f"SELECT id, status FROM {t} WHERE blogger_id = ? AND {unsent} ORDER BY id", (int(bid),)):
            try:
                moved += self.db.execute(f"UPDATE {t} SET helper_id = ? WHERE id = ? AND status = ?",
                                         (int(helper_id), int(row["id"]), row["status"]))
            except DatabaseError:
                skipped += self.db.execute(
                    f"UPDATE {t} SET status = 'skipped', reason = ?, reply_comment_id = '', reply_nickname = ''"
                    f" WHERE id = ? AND status = ?", (MOVE_TAKEN, int(row["id"]), row["status"]))
        return moved, skipped

    def recent_contents(self, helper_id: int, exclude_id: int, limit: int = 50) -> list[str]:
        """这台电脑（这个号）最近写好、发出或正在发的评论文字，新的在前（内容兜底：新稿和它们太像就重写）。
        不算转人工、失败、跳过的；不含 exclude_id 这一行。"""
        t = self.db.t
        rows = self.db.all(
            f"SELECT content FROM {t('blog_comments')} WHERE helper_id = ? AND id <> ?"
            f" AND status IN ('drafted', 'approved', 'sending', 'sent') AND content <> ''"
            f" ORDER BY id DESC LIMIT {int(limit)}", (int(helper_id), int(exclude_id)))
        return [str(r["content"]) for r in rows]

    def nameless_bloggers(self, helper_id: int) -> list[dict[str, Any]]:
        """这台执行者上还没有名字的博主（昵称是空的；添加抖音博主的表单没有昵称，要读主页才知道），旧的在前。"""
        return self.db.all(
            f"SELECT * FROM {self.db.t('bloggers')} WHERE helper_id = ? AND nickname = '' ORDER BY id", (int(helper_id),))

    def blogger_by_username(self, owner_id: int, finder_username: str) -> dict[str, Any] | None:
        return self.db.one(f"SELECT * FROM {self.db.t('bloggers')} WHERE owner_id = ? AND finder_username = ?",
                           (int(owner_id), finder_username))

    # ---- B站评论博主的可调参数 ----

    def get_tuning(self, helper_id: int) -> dict[str, Any]:
        """默认值和已存值合并；每次现读，改了不用重启。"""
        raw = self.db.scalar(f"SELECT value FROM {self.db.t('settings')} WHERE scope = ? AND name = ?",
                             (_tuning_scope(helper_id), TUNING_NAME))
        saved: Any = None
        if raw is not None:
            try:
                saved = json.loads(raw)
            except ValueError:
                saved = None
        out = json.loads(json.dumps(DEFAULT_TUNING))
        if isinstance(saved, dict):
            out.update({k: v for k, v in saved.items() if k in DEFAULT_TUNING})
        return out

    def set_tuning(self, helper_id: int, values: dict[str, Any]) -> dict[str, Any]:
        """只收 DEFAULT_TUNING 的五个键，别的键丢掉；逻辑检查不过抛 ActionError，什么都不存。"""
        new = {k: v for k, v in (values or {}).items() if k in DEFAULT_TUNING}
        merged = {**self.get_tuning(helper_id), **new}
        if not isinstance(merged["check_public"], bool):
            raise ActionError("「发完后核对别人看不看得见」只能是开或关")
        times = merged["readback_times"]
        if not isinstance(times, list) or not 1 <= len(times) <= READBACK_MAX_COUNT \
                or not all(_num(t) and 0 <= t <= TUNING_MAX for t in times):
            raise ActionError(f"核对时间点要填 1 到 {READBACK_MAX_COUNT} 个，每个是 0 到 {TUNING_MAX} 秒")
        if not _num(merged["page_gap_min"]) or not 0 <= merged["page_gap_min"] <= TUNING_MAX:
            raise ActionError(f"翻页最短间隔填 0 到 {TUNING_MAX} 秒")
        if not _num(merged["page_gap_max"]) or not 0 <= merged["page_gap_max"] <= TUNING_MAX:
            raise ActionError(f"翻页最长间隔填 0 到 {TUNING_MAX} 秒")
        if merged["page_gap_max"] < merged["page_gap_min"]:
            raise ActionError("翻页最长间隔不能比最短间隔短")
        pages = merged["max_scan_pages"]
        if isinstance(pages, bool) or not isinstance(pages, int) or not 1 <= pages <= SCAN_PAGES_MAX:
            raise ActionError(f"最多翻页数填 1 到 {SCAN_PAGES_MAX} 页")
        merged = {k: merged[k] for k in DEFAULT_TUNING}
        cols, updates = ("scope", "name", "value"), ("value",)
        head = f"INSERT INTO {self.db.t('settings')} ({', '.join(cols)}) VALUES (?, ?, ?)"
        if self.db.dialect == "mysql":
            sql = head + " AS incoming ON DUPLICATE KEY UPDATE " + ", ".join(f"{c} = incoming.{c}" for c in updates)
        else:
            sql = head + " ON CONFLICT (scope, name) DO UPDATE SET " + ", ".join(f"{c} = excluded.{c}" for c in updates)
        self.db.execute(sql, (_tuning_scope(helper_id), TUNING_NAME, json.dumps(merged, ensure_ascii=False)))
        return merged
