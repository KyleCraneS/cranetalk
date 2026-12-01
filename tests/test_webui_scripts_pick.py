"""话术页「给哪个号写话术」下拉（pages.js 的 scriptsAcctLabel）：同名的号要分得清。

每一项写成「名字 · 平台」，名字是备注（没有就是昵称）；同一平台下名字还重复的，再加「 · 号 id」。
有 node 时把这个函数单独抠出来跑，换上假的 dispName／PLATFORM_NAME。"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PAGES = ROOT / "sph_reply" / "webui" / "pages.js"


def pages() -> str:
    return PAGES.read_text(encoding="utf-8")


def fn_source() -> str:
    m = re.search(r"^function scriptsAcctLabel\(.*?^}\r?$", pages(), re.S | re.M)
    assert m, "pages.js 里要有 function scriptsAcctLabel"
    return m.group(0)


def test_select_uses_the_label_and_sig_watches_platform_and_remark():
    text = pages()
    i = text.index("id: 'scripts-acct'")
    sel = text[i:text.index("pickRow = h(", i)]
    assert "scriptsAcctLabel(x, list)" in sel
    assert "text: x.account.nickname ||" not in sel
    sig = text[text.index("  sigOf() {"):text.index("  setup() {")]
    assert "x.account.platform" in sig and "x.account.remark" in sig


def test_pages_js_keeps_crlf():
    raw = PAGES.read_bytes()
    assert raw.count(b"\n") == raw.count(b"\r\n")


STUBS = r"""
const NAMES = {channels: '视频号', heybox: '小黑盒', douyin: '抖音'};
function PLATFORM_NAME(code) { return NAMES[code] || code; }
function acctName(n) { return n || '未命名账号'; }
function dispName(a) { return String(a.remark || '').trim() || acctName(a.nickname); }
"""


def run(items: list[dict]) -> list[str]:
    node = shutil.which("node")
    if not node:
        pytest.skip("没有 node")
    js = STUBS + fn_source() + (
        "\nconst list = " + json.dumps([{"account": a} for a in items], ensure_ascii=False) + ";"
        "\nprocess.stdout.write(JSON.stringify(list.map(x => scriptsAcctLabel(x, list))));")
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_same_name_on_different_platforms_shows_the_platform():
    got = run([{"id": 3, "platform": "channels", "nickname": "DemoUser"},
               {"id": 12, "platform": "heybox", "nickname": "DemoUser"}])
    assert got == ["DemoUser · 视频号", "DemoUser · 小黑盒"]


def test_same_name_on_the_same_platform_adds_the_number():
    got = run([{"id": 2, "platform": "channels", "nickname": "TestUserA"},
               {"id": 6, "platform": "channels", "nickname": "TestUserA"},
               {"id": 4, "platform": "douyin", "nickname": "TestUserA"}])
    assert got == ["TestUserA · 视频号 · 号 2", "TestUserA · 视频号 · 号 6", "TestUserA · 抖音"]


def test_remark_wins_over_nickname_and_breaks_the_tie():
    got = run([{"id": 2, "platform": "channels", "nickname": "TestUserA", "remark": "一号店"},
               {"id": 6, "platform": "channels", "nickname": "TestUserA"}])
    assert got == ["一号店 · 视频号", "TestUserA · 视频号"]


def test_no_nickname_reads_unnamed():
    got = run([{"id": 9, "platform": "douyin", "nickname": ""}])
    assert got == ["未命名账号 · 抖音"]
