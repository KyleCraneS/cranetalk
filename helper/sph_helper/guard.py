"""本机发送记录：24 小时内本机发出的评论不超过平台下发的「每天最多」。

h9 起本机没有自己的硬上限（h8 以前是 50 / 100 条）：每天上限完全由平台的设置决定，
平台没下发时 runner 用它的默认值。记录文件坏了或读不出来时，为安全起见 24 小时内不再发。
使用者手动删掉记录旁边的 sent.json.blocked 就解封：这是在自己电脑上有意的操作，不防。
"""
from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from typing import Callable

WINDOW = 86400
BLOCK_SUFFIX = ".blocked"           # 记录损坏后写在记录文件旁边：里面是封锁到期的时间


class LocalGuard:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.clock = clock
        self._blocked_until = 0.0     # 内存里也记一份：封锁文件写不进去时，本次运行内照样封着

    @property
    def _block_path(self) -> Path:
        return self.path.with_name(self.path.name + BLOCK_SUFFIX)

    def _block_active(self) -> bool:
        """损坏封锁还没到期。到期了就清掉封锁文件，之后照常计数。
        封锁文件的值要健壮：不是有限的非负数字（nan、inf、负数、乱码）按「从现在起封 24 小时」处理并重写成正常值；
        到期时间超过现在 + 24 小时的夹到现在 + 24 小时（防 inf 永久封死、防时钟回拨后封很久）。"""
        now = self.clock()
        limit = now + WINDOW
        until = min(self._blocked_until, limit)
        try:
            text = self._block_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            pass
        except OSError:
            return True                                   # 封锁文件读不出：当作还封着
        else:
            try:
                value = float(text.strip())
            except ValueError:
                value = math.nan
            if not math.isfinite(value) or value < 0:
                until = limit                             # 被改坏：从现在起再封 24 小时，并重写成正常值
                self._set_block(until)
            else:
                if value > limit:
                    value = limit
                    self._set_block(value)
                until = max(until, value)
        if now < until:
            return True
        self._blocked_until = 0.0
        try:
            self._block_path.unlink()
        except OSError:
            pass
        return False

    def _set_block(self, until: float) -> None:
        self._blocked_until = until
        try:
            self._block_path.write_text(repr(float(until)), encoding="utf-8")
        except OSError:
            pass

    def _load(self) -> list[float] | None:
        """发送时间列表；读不出来（权限、被占用）返回 None，调用方当作不能发。"""
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except OSError:
            print("本机发送记录读不出，为安全起见今天不再发评论。", flush=True)
            return None
        try:
            raw = json.loads(text)
            if not isinstance(raw, list):
                raise ValueError("不是列表")
            return [float(t) for t in raw]
        except (ValueError, TypeError):
            self._corrupt()
            return None

    def _corrupt(self) -> None:
        """记录损坏：不能当 0 条（会绕过上限）。坏文件留底，从现在起 24 小时不再发，之后重新计数。"""
        print("本机发送记录损坏或读不出，为安全起见今天不再发评论，24 小时后重新计数。"
              f"（坏文件已改名为 {self.path.name}.bad）", flush=True)
        self._set_block(self.clock() + WINDOW)
        try:
            os.replace(self.path, self.path.with_name(self.path.name + ".bad"))
        except OSError:
            pass

    def _write(self, times: list[float]) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(times), encoding="utf-8")
        os.replace(tmp, self.path)

    def _recent(self) -> list[float] | None:
        if self._block_active():
            return None
        times = self._load()
        if times is None:
            return None
        cutoff = self.clock() - WINDOW
        return [t for t in times if t > cutoff]

    def allow(self, per_day: int) -> bool:
        recent = self._recent()
        return recent is not None and len(recent) < int(per_day)

    def record(self) -> None:
        recent = self._recent()
        if recent is None:                                # 封锁中：不改记录（已经不会再发了）
            return
        self._write(recent + [self.clock()])
