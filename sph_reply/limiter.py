"""发送限速：每小时与每日上限（起没有静默时段：号有效就全天收、全天发）；另有网页用的次数限制（Quota）。"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Hashable

MAX_QUOTA_KEYS = 10_000     # Quota 最多记这么多个键，超过就先清掉窗口外的


class Quota:
    """一个键（来源地址、使用者）在 window 秒内最多 limit 次。只放在内存里（平台只有一个程序）。

    take() 检查并占一个名额是同一步（两个请求同时来也不会多放一个）；做的事失败了用 give_back() 还回去。"""

    def __init__(self, limit: int, window: float, clock: Callable[[], float] = time.time) -> None:
        self.limit = int(limit)
        self.window = float(window)
        self.clock = clock
        self._lock = threading.Lock()
        self._hits: dict[Hashable, list[float]] = {}

    def take(self, key: Hashable, limit: int | None = None) -> bool:
        """limit 不给就用构造时的上限；给了（哪怕是 0）这一次就按它算（每台电脑各有自己的上限）。"""
        cap = self.limit if limit is None else int(limit)
        with self._lock:
            now = self.clock()
            recent = [t for t in self._hits.get(key, []) if 0 <= now - t < self.window]
            if len(recent) >= cap:
                self._hits[key] = recent
                return False
            recent.append(now)
            self._hits[key] = recent
            if len(self._hits) > MAX_QUOTA_KEYS:
                self._hits = {k: v for k, v in self._hits.items() if v and 0 <= now - v[-1] < self.window}
            return True

    def full(self, key: Hashable, limit: int | None = None) -> bool:
        """这个键在窗口内是不是已经用满（只看不占，给页面说明「次数用完」用）。"""
        with self._lock:
            now = self.clock()
            return sum(1 for t in self._hits.get(key, []) if 0 <= now - t < self.window) >= (
                self.limit if limit is None else int(limit))

    def give_back(self, key: Hashable) -> None:
        with self._lock:
            hits = self._hits.get(key)
            if hits:
                hits.pop()


def check(now: int, sent_times: list[int], limits: dict[str, Any]) -> tuple[bool, str]:
    """现在能不能再自动发一条。sent_times 是过去 24 小时内的发送时间（秒）。不看钟点（没有静默时段；
    旧设置里还留着 quiet_start / quiet_end 也不读）。"""
    last_day = [t for t in sent_times if now - t < 86400]
    if len(last_day) >= limits["per_day"]:
        return False, f"已达每日上限 {limits['per_day']} 条"
    last_hour = [t for t in last_day if now - t < 3600]
    if len(last_hour) >= limits["per_hour"]:
        return False, f"已达每小时上限 {limits['per_hour']} 条"
    return True, ""
