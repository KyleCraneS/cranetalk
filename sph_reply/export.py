"""状态的中文名称与 CSV 导出。命令行和网页共用。"""
from __future__ import annotations

import csv
import time
import unicodedata
from typing import Any

STATUS_LABEL = {
    "pending": "待拟稿", "drafted": "待确认", "approved": "待发送", "sending": "发送中", "sent": "已发送",
    "skipped": "已忽略", "flagged": "需人工", "failed": "发送失败",
}
LEAD_LABEL = {"phone": "手机号", "wechat": "微信号", "intent": "意向"}
LEAD_STATUS_LABEL = {"": "未跟进", "done": "已跟进", "invalid": "无效"}


def fmt_time(ts: int | None) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "-"


def safe_cell(value: Any) -> Any:
    """评论和昵称是粉丝写的。以 = + - @ 开头的内容会被表格软件当成公式执行，前面加一个单引号让它只是文字。"""
    if not isinstance(value, str):
        return value
    # 全角的 ＝＋－＠ 和开头的空白也算：有的表格软件会先把它们转成半角、去掉空白再判断
    head = unicodedata.normalize("NFKC", value.lstrip()[:1])
    if value[:1] in ("\t", "\r", "\n") or head[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def write_csv(f: Any, rows: list[Any], accounts: dict[int, str] | None = None) -> None:
    """accounts（账号 id → 昵称）不为 None 时（多账号平台），第一栏是「账号」：几个号的评论导在一起也分得出来。"""
    w = csv.writer(f)
    head = ["评论ID", "作品", "昵称", "评论", "评论时间", "状态", "回复", "原因", "发送时间", "线索", "跟进", "备注"]
    w.writerow((["账号"] if accounts is not None else []) + head)
    for r in rows:
        lead = "、".join(LEAD_LABEL.get(x, x) for x in (r["lead"] or "").split(",") if x)
        cells = [r["comment_id"], r["video_title"], r["nickname"], r["content"],
                 fmt_time(r["created_at"]), STATUS_LABEL[r["status"]], r["draft"],
                 r["reason"], fmt_time(r["sent_at"]), lead,
                 LEAD_STATUS_LABEL.get(r["lead_status"], "") if lead else "", r["note"]]
        if accounts is not None:
            cells.insert(0, accounts.get(r["account_id"], "") or f"账号 {r['account_id']}")
        w.writerow([safe_cell(v) for v in cells])
