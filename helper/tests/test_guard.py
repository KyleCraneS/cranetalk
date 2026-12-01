import pytest

from sph_helper import guard as guard_mod
from sph_helper.guard import LocalGuard


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_daily_window(tmp_path):
    clock = Clock()
    g = LocalGuard(tmp_path / "sent.json", clock)
    assert g.allow(2)
    g.record()
    clock.now += 3600
    assert g.allow(2)
    g.record()
    assert not g.allow(2)
    # 重新打开文件，记录仍在
    assert not LocalGuard(tmp_path / "sent.json", clock).allow(2)
    # 第一条满 24 小时后滑出窗口
    clock.now = 1_000_000.0 + 86400 + 1
    assert g.allow(2)


def test_no_hard_cap_only_the_platform_per_day(tmp_path):
    """h9：本机不再有 100 条的硬上限，只按平台下发的「每天最多」拦：设 300，第 101 条照发，第 301 条拦。"""
    g = LocalGuard(tmp_path / "sent.json", Clock())
    for _ in range(100):
        g.record()
    assert g.allow(300) and g.allow(101) and g.allow(500)       # 100 条之后还能发
    assert not g.allow(100)                                     # 平台说每天最多 100：拦
    for _ in range(200):
        g.record()
    assert g.allow(301) and not g.allow(300)                    # 300 条：第 301 条拦、设成 301 才放
    g.record()
    assert not g.allow(301)
    assert not hasattr(guard_mod, "HARD_PER_DAY")


@pytest.mark.parametrize("content", ["不是 json", '{"a": 1}', '["x", 2]', ""])
def test_corrupt_file_blocks_today(tmp_path, content, capsys):
    clock = Clock()
    path = tmp_path / "sent.json"
    path.write_text(content, encoding="utf-8")
    g = LocalGuard(path, clock)
    assert not g.allow(10)           # 坏文件不能当 0 条
    assert "发送记录" in capsys.readouterr().out
    assert (tmp_path / "sent.json.bad").read_text(encoding="utf-8") == content   # 坏文件留底
    assert not g.allow(10)           # 当天一直是已达上限
    clock.now += 86400 + 1
    assert g.allow(10)               # 第二天重新计数
    g.record()
    assert g.allow(10)


def test_corrupt_file_blocks_for_24_hours_even_with_a_huge_per_day(tmp_path):
    """记录文件损坏：不管平台下发多大的每天上限，24 小时内都不发（封锁到期时间，不靠填满硬上限）。"""
    clock = Clock()
    path = tmp_path / "sent.json"
    path.write_text("坏了", encoding="utf-8")
    g = LocalGuard(path, clock)
    assert not g.allow(100000)
    clock.now += 86400 - 1
    assert not g.allow(100000)
    assert not LocalGuard(path, clock).allow(100000)             # 重启后（新对象）仍然封着
    clock.now += 2
    assert g.allow(100000) and LocalGuard(path, clock).allow(100000)


def test_unreadable_file_blocks_while_unreadable(tmp_path, monkeypatch):
    """记录读不出（权限、被占用）：读得出之前一直不发；恢复后照常。"""
    clock = Clock()
    path = tmp_path / "sent.json"
    path.write_text("[]", encoding="utf-8")
    g = LocalGuard(path, clock)
    real = type(path).read_text

    def broken(self, *a, **k):
        if self.name == "sent.json":
            raise PermissionError(13, "拒绝访问")
        return real(self, *a, **k)

    monkeypatch.setattr(type(path), "read_text", broken)
    assert not g.allow(100000)
    clock.now += 86400 * 3
    assert not g.allow(100000)
    monkeypatch.setattr(type(path), "read_text", real)
    assert g.allow(100000)


@pytest.mark.parametrize("content", ["nan", "inf", "-inf", "-5", "乱码", "", "1e999"])
def test_bad_block_file_value_blocks_24_hours_from_now_and_is_rewritten(tmp_path, content):
    """封锁文件的值不是有限的正常数字（nan、inf、负数、乱码）：从现在起封 24 小时，并重写成正常值。"""
    clock = Clock()
    path = tmp_path / "sent.json"
    block = tmp_path / "sent.json.blocked"
    block.write_text(content, encoding="utf-8")
    g = LocalGuard(path, clock)
    assert not g.allow(100000)
    until = float(block.read_text(encoding="utf-8"))                              # 已重写成有限数字
    assert until == clock.now + 86400
    clock.now += 86400 - 1
    assert not LocalGuard(path, clock).allow(100000)
    clock.now += 2
    assert LocalGuard(path, clock).allow(100000)                                  # 24 小时后解封，不会永久封死


def test_far_future_block_is_clamped_to_24_hours(tmp_path):
    """封锁到期时间超过现在 + 24 小时（时钟回拨、被改写）：夹到现在 + 24 小时，不会封很久。"""
    clock = Clock()
    path = tmp_path / "sent.json"
    block = tmp_path / "sent.json.blocked"
    block.write_text(repr(clock.now + 86400 * 365), encoding="utf-8")
    g = LocalGuard(path, clock)
    assert not g.allow(10)
    assert float(block.read_text(encoding="utf-8")) == clock.now + 86400
    clock.now += 86400 + 1
    assert g.allow(10)


def test_block_file_removed_by_the_user_unblocks_a_new_guard(tmp_path):
    """使用者手动删掉 sent.json.blocked 就解封：接受，不防（自己电脑上有意的操作）；同一个对象本次运行内仍封。"""
    clock = Clock()
    path = tmp_path / "sent.json"
    path.write_text("坏了", encoding="utf-8")
    g = LocalGuard(path, clock)
    assert not g.allow(10)
    (tmp_path / "sent.json.blocked").unlink()
    assert not g.allow(10)
    assert LocalGuard(path, clock).allow(10)
