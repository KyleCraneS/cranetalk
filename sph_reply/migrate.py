"""旧单账号数据迁移：把 data/comments.db（旧 SQLite）搬进多账号数据库，归给指定的平台使用者。

- 旧文件只以只读方式打开；session.json 只读 finder_username 和 nickname，cookie 不保留、不搬、不打印
  （文件会整个读进内存，只取这两项，其余立刻丢弃）。
- 账号：channels / finder_username（没有就 local），owner 是指定使用者；新账号状态设 login_required，
  已经有登录会话的账号不动状态（重复执行或已重新扫码后不会被打回）。
- 重复执行不重复插入：评论、作品按主键；规则按（关键词＋回答）、快捷回复按文字、范例按评论编号
  （没有编号的按评论＋回复）在同一使用者／同一账号范围内比对；事件按（账号、时间、内容）；
  设置只在目标还没有这一项时才写（不覆盖搬过去之后使用者改过的值）。
- 规则和快捷回复存成这个使用者在视频号的平台共用（owner_id＝他、account_id 为 NULL）。
- 旧 overrides → user:<owner id>，但 reply.persona 拿出来存到 user:<owner id>:platform:channels 的 persona；
  paused / self_username_seen → account:<id>。
- 旧库里已拟稿（drafted）而 ai_draft 为空的，补成 draft（旧版待确认的草稿都是 AI 拟的）。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .store import Storage

PLATFORM = "channels"
DEFAULT_UID = "local"
ACCOUNT_SETTINGS = ("paused", "self_username_seen")
COMMENT_COLUMNS = ("export_id", "video_title", "nickname", "content", "created_at", "status", "reason", "draft",
                   "raw_json", "seen_at", "sent_at", "send_after", "edited", "ai_draft", "avatar", "replies_json",
                   "like_count", "followup", "lead", "sent_by", "rule_id", "updated_at", "lead_status", "note",
                   "ack_replies")
POST_COLUMNS = ("title", "cover_url", "create_time", "comment_count", "read_count", "like_count", "fav_count",
                "forward_count", "checked_count", "updated_at")
TABLE_LABELS = (("accounts", "账号"), ("comments", "评论"), ("posts", "作品"), ("rules", "关键词规则"),
                ("quick_replies", "快捷回复"), ("examples", "范例"), ("events", "事件记录"), ("settings", "设置"))


class MigrateError(Exception):
    """迁移前的问题（讯息是简体中文，可以直接显示）。"""


def read_identity(session_path: Path | None) -> tuple[str, str]:
    """只取 finder_username 和 nickname；其余内容（含 cookie）读进来就丢，不保留。"""
    if session_path is None or not Path(session_path).is_file():
        return DEFAULT_UID, ""
    try:
        data = json.loads(Path(session_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DEFAULT_UID, ""
    if not isinstance(data, dict):
        return DEFAULT_UID, ""
    uid, nickname = data.get("finder_username"), data.get("nickname")
    return (uid.strip() if isinstance(uid, str) and uid.strip() else DEFAULT_UID,
            nickname if isinstance(nickname, str) else "")


def open_old(path: Path) -> sqlite3.Connection:
    path = Path(path).resolve()
    if not path.is_file():
        raise MigrateError(f"找不到旧数据文件：{path}")
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _rows(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    """旧库某张表的全部行（表不存在返回空）。栏位以旧库实际有的为准，缺的由调用方给默认值。"""
    try:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]    # 表名是本文件写死的，不来自外部
    except sqlite3.OperationalError:
        return []


def _json(text: Any, default: Any) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def migrate(storage: Storage, old_path: Path | str, owner: str, session_path: Path | str | None = None,
            now: int = 0) -> dict[str, int]:
    """搬一遍。返回各表这次新增的笔数（再跑一次全是 0）。使用者不存在时拋 MigrateError，什么都不写。"""
    user = storage.find_user(owner)
    if user is None:
        raise MigrateError(f"找不到用户「{owner}」：请先运行 sph-reply adduser {owner} 建立这个用户")
    owner_id = int(user["id"])
    conn = open_old(Path(old_path))
    try:
        data = {name: _rows(conn, name) for name in
                ("comments", "posts", "rules", "quick_replies", "examples", "settings", "events")}
    finally:
        conn.close()
    uid, nickname = read_identity(Path(session_path) if session_path else None)
    db = storage.db
    t = db.t
    added = {name: 0 for name, _ in TABLE_LABELS}

    existing = storage.find_account(PLATFORM, uid)
    aid, created = storage.upsert_account(PLATFORM, uid, nickname or (existing or {}).get("nickname") or "", "",
                                          int(now), owner_id=owner_id)      # 号属于别人时拋 OwnershipError
    added["accounts"] = int(created)
    # 没有登录会话：要重新扫码。只改 active／unbound 的号，别的状态（例如已是 login_required）不动
    if db.scalar(f"SELECT session_blob FROM {t('accounts')} WHERE id = ?", (aid,)) is None and \
            storage.get_account(aid)["status"] in ("active", "unbound"):
        storage.set_account_status(aid, "login_required")
    view = storage.view(aid)

    # 规则：平台共用（account_id 为 NULL、owner_id 是这个使用者）。先于评论处理，记下「旧 id → 新 id」，
    # 评论的 rule_id 要照它改写；已经存在的规则按（关键词，回答）反查它的 id，重跑时对应照样成立。
    rule_ids = {(json.dumps(x["keywords"], ensure_ascii=False), json.dumps(x["answers"], ensure_ascii=False)): x["id"]
                for x in view.rules()}
    rule_map: dict[int, int] = {}
    for r in data["rules"]:
        keywords, answers = _json(r["keywords"], []), _json(r["answers"], [])
        key = (json.dumps(keywords, ensure_ascii=False), json.dumps(answers, ensure_ascii=False))
        if key not in rule_ids:
            rule_ids[key] = int(db.insert(
                f"INSERT INTO {t('rules')} (platform, account_id, owner_id, keywords, answers, mode, enabled, hits,"
                " created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (PLATFORM, None, owner_id, key[0], key[1], r.get("mode") or "ai", int(r.get("enabled", 1)),
                 int(r.get("hits") or 0), int(r.get("created_at") or 0))))
            added["rules"] += 1
        rule_map[r["id"]] = rule_ids[key]

    # 评论、作品：按主键；评论保留旧状态、排程、发送时间等全部栏位
    for r in data["comments"]:
        row = {c: r.get(c) for c in COMMENT_COLUMNS if r.get(c) is not None}
        if "rule_id" in row:
            mapped = rule_map.get(row["rule_id"])       # 旧规则 id 对不上（规则已删）就置空
            if mapped is None:
                del row["rule_id"]
            else:
                row["rule_id"] = mapped
        if r["status"] == "drafted" and not row.get("ai_draft") and row.get("draft"):
            row["ai_draft"] = row["draft"]
        row.setdefault("raw_json", "{}")
        row.update(account_id=aid, comment_id=r["comment_id"], export_id=r["export_id"], status=r["status"])
        cols = list(row)
        quoted = ", ".join("`lead`" if c == "lead" else c for c in cols)
        added["comments"] += db.execute(
            f"{storage.insert_ignore()} INTO {t('comments')} ({quoted}) VALUES ({','.join('?' * len(cols))})",
            [row[c] for c in cols])
    for r in data["posts"]:
        row = {c: r.get(c) for c in POST_COLUMNS if r.get(c) is not None}
        row.update(account_id=aid, export_id=r["export_id"])
        cols = list(row)
        added["posts"] += db.execute(
            f"{storage.insert_ignore()} INTO {t('posts')} ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            [row[c] for c in cols])

    # 快捷回复：平台共用（account_id 为 NULL、owner_id 是这个使用者）
    known_quick = {x["text"] for x in view.quick_replies()}
    for r in data["quick_replies"]:
        if r["text"] in known_quick:
            continue
        known_quick.add(r["text"])
        db.insert(f"INSERT INTO {t('quick_replies')} (platform, account_id, owner_id, text, uses, created_at)"
                  " VALUES (?,?,?,?,?,?)",
                  (PLATFORM, None, owner_id, r["text"], int(r.get("uses") or 0), int(r.get("created_at") or 0)))
        added["quick_replies"] += 1

    # 范例：有评论编号的靠唯一键（账号＋评论编号）；没有的按（评论，回复）比对
    known_examples = {(x["comment"], x["reply"]) for x in db.all(
        f"SELECT comment, reply FROM {t('examples')} WHERE account_id = ? AND comment_id IS NULL", (aid,))}
    for r in data["examples"]:
        cid = r.get("comment_id")
        if cid is None:
            if (r["comment"], r["reply"]) in known_examples:
                continue
            known_examples.add((r["comment"], r["reply"]))
        added["examples"] += db.execute(
            f"{storage.insert_ignore()} INTO {t('examples')} (account_id, comment, reply, comment_id, created_at)"
            " VALUES (?,?,?,?,?)", (aid, r["comment"], r["reply"], cid, int(r.get("created_at") or 0)))

    # 事件：按（账号、时间、内容）；不经 Storage.log，免得每条都去修剪
    known_events = {(x["ts"], x["message"]) for x in db.all(
        f"SELECT ts, message FROM {t('events')} WHERE account_id = ?", (aid,))}
    for r in data["events"]:
        if (r["ts"], r["message"]) in known_events:
            continue
        known_events.add((r["ts"], r["message"]))
        db.insert(f"INSERT INTO {t('events')} (account_id, ts, level, message) VALUES (?,?,?,?)",
                  (aid, int(r["ts"]), r["level"], r["message"]))
        added["events"] += 1

    # 设置：目标还没有这一项才写
    def put(scope: str, name: str, value: Any) -> None:
        if db.scalar(f"SELECT 1 FROM {t('settings')} WHERE scope = ? AND name = ?", (scope, name)) is None:
            storage.set_setting(scope, name, value)
            added["settings"] += 1

    old_settings = {r["key"]: _json(r["value"], None) for r in data["settings"]}
    overrides = old_settings.get("overrides")
    if isinstance(overrides, dict) and overrides:
        reply = overrides.get("reply")
        persona = reply.pop("persona", None) if isinstance(reply, dict) else None
        if isinstance(reply, dict) and not reply:
            del overrides["reply"]
        if overrides:
            put(f"user:{owner_id}", "overrides", overrides)
        if isinstance(persona, str) and persona.strip():
            put(f"user:{owner_id}:platform:{PLATFORM}", "persona", persona)
    for name in ACCOUNT_SETTINGS:
        if name in old_settings and old_settings[name] is not None:
            put(f"account:{aid}", name, old_settings[name])
    return added


def summary_lines(added: dict[str, int]) -> list[str]:
    return [f"  {label}：新增 {added[name]} 条" for name, label in TABLE_LABELS]
