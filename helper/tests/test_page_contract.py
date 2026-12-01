"""页面端约定（不需要 node）：脱敏样例干净、和 inject.js 用的接口一致；自己的身份经 hello 传到 bridge 且探查记录里脱敏。"""
import json
import re
from pathlib import Path

import pytest
from mitmproxy.test import tflow, tutils

import sph_helper
from sph_helper.addon import Injector
from sph_helper.bridge import PageBridge

PKG = Path(sph_helper.__file__).parent
FIXTURES = sorted(Path(__file__).with_name("fixtures").glob("*.json"))
INJECT = (PKG / "inject.js").read_text(encoding="utf-8")
USER_KEYS = {"username", "finder_username", "main_finder_username"}
TEXT_KEYS = {"nickname", "content", "description", "signature", "reply_nickname"}
FAKE_USER = re.compile(r"^v2_fake_[a-z0-9]+@finder$")
EXPECTED_CGIS = {"pc_finderinit": 5831, "pc_finderuserpage": 6624, "pc_findergetcommentdetail": 5259,
                 "pc_findergetcommentlist": 10753, "pc_findercomment": 4062}


def _walk(node, path=""):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _walk(v, k)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v, path)
    else:
        yield path, node


def test_fixture_for_every_cgi_used():
    got = {json.loads(p.read_text(encoding="utf-8"))["cgi"] for p in FIXTURES}
    assert got == set(EXPECTED_CGIS)


def test_fixtures_stay_out_of_the_package():
    # 样例只给测试用，不随小助手安装包发出去
    assert not (PKG / "fixtures").exists()


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.name)
def test_fixture_is_sanitized(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    for key, value in _walk(data):
        if key == "_note" or not isinstance(value, str):
            continue
        assert len(value) <= 120, f"{path.name}: {key} 太长，像是真实数据"
        assert not re.search(r"v2_[0-9a-f]{16,}", value), f"{path.name}: {key} 像真实用户名"
        if key in USER_KEYS or key == "finder_username_list":
            assert FAKE_USER.match(value), f"{path.name}: {key}={value!r} 不是假用户名"
        if key in TEXT_KEYS and value:
            assert value.startswith("测试"), f"{path.name}: {key}={value!r} 不是假文字"


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.name)
def test_fixture_shape_matches_inject_table(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    assert EXPECTED_CGIS[data["cgi"]] == data["cgi_cmdid"]
    assert re.search(rf"\b{data['cgi']}\s*:\s*{data['cgi_cmdid']}\b", INJECT), "inject.js 的接口表和样例不一致"
    assert ":ok" in data["err_msg"] and isinstance(data["resp"], dict) and "BaseResponse" in data["resp"]


def _probe_flow(body: dict):
    req = tutils.treq(host="channels.weixin.qq.com", path=b"/__sph_probe__", method=b"POST",
                      content=json.dumps(body, ensure_ascii=False).encode("utf-8"))
    req.headers["host"] = "channels.weixin.qq.com"
    return tflow.tflow(req=req, resp=False)


def test_self_hello_reaches_bridge_but_probe_file_is_redacted(tmp_path):
    # 页面看到 pc_finderinit 后再发一次 hello，带上自己的 username/nickname（心跳靠它）
    probe = tmp_path / "probe.jsonl"
    bridge = PageBridge()
    hello = {"kind": "hello", "page": "/web/pages/home",
             "data": {"href": "/web/pages/home", "ua": "x", "username": "v2_fake_self@finder", "nickname": "测试自己"}}
    Injector(bridge, "", probe).request(_probe_flow(hello))
    assert bridge.self_info["username"] == "v2_fake_self@finder" and bridge.self_info["nickname"] == "测试自己"
    raw = probe.read_text(encoding="utf-8")
    assert "v2_fake_self" not in raw and "测试自己" not in raw
    assert json.loads(raw)["data"]["data"]["username"] == "str:19"
