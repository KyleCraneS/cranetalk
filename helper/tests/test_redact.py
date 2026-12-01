from sph_helper.redact import probe_record, safe_url, shape_line, structure


def test_structure_has_no_values():
    data = {
        "name": "张三的秘密昵称",
        "n": 12345,
        "f": 1.5,
        "items": [{"token": "abcdef"}, {"token": "zzz"}],
        "empty": [],
        "flag": True,
        "none": None,
    }
    out = structure(data)
    text = repr(out)
    assert "张三" not in text and "abcdef" not in text
    assert out["name"] == "str:7"
    assert out["n"] == 12345 and out["f"] == "float" and out["flag"] is True
    assert out["items"] == {"list": 2, "item": {"token": "str:6"}}
    assert out["empty"] == {"list": 0, "item": None}


def test_depth_limit():
    deep = cur = {}
    for _ in range(20):
        cur["a"] = {}
        cur = cur["a"]
    out = structure(deep)
    depth = 0
    while isinstance(out, dict):
        out = out["a"]
        depth += 1
    assert out == "..." and depth == 13


def test_large_int_and_odd_keys():
    out = structure({"big": 10**12, "scene": 140, "张三": 1, "a-b": 2, "ok_1": 3})
    assert out["big"] == "int:13" and out["scene"] == 140
    assert "张三" not in out and "a-b" not in out
    assert out["<key>"] == 2 and out["ok_1"] == 3


def test_probe_record_keeps_identifiers_only():
    rec = {"kind": "bridge", "page": "/web/pages/feed", "data": {
        "api": "finderH5ExtTransfer",
        "url": "/cgi-bin/micromsg-bin/pc_findercomment?token=SECRET99&a=1",
        "cgi_cmdid": 4062,
        "req": {"nick": "张三昵称", "scene": 140, "id": 123456789012}}}
    out = probe_record(rec)
    text = repr(out)
    assert out["kind"] == "bridge"
    assert out["data"]["api"] == "finderH5ExtTransfer"
    assert out["data"]["cgi_cmdid"] == 4062
    assert out["data"]["url"] == "/cgi-bin/micromsg-bin/pc_findercomment?token=str:8&a=str:1"
    assert out["data"]["req"] == {"nick": "str:4", "scene": 140, "id": "int:12"}
    assert "SECRET99" not in text and "张三" not in text


def test_safe_url_drops_query_values():
    assert (safe_url("https://channels.weixin.qq.com/a/b?x=hello")
            == "https://channels.weixin.qq.com/a/b?x=str:5")


def test_nested_resp_structure_visible_and_int_digits():
    resp = {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": {"list": [
        {"ts": 1700000000, "ms": 1700000000123, "text": "RESPSECRET", "n": 5}, {"x": "other"}]}}}}}}}}}
    rec = {"kind": "bridge", "data": {"api": "finderH5ExtTransfer", "res": {"jsapi_resp": {"resp_json": "str"}},
                                     "resp": resp}}
    out = probe_record(rec)
    leaf = out["data"]["resp"]["a"]["b"]["c"]["d"]["e"]["f"]["g"]["h"]["list"]
    assert leaf["list"] == 2
    assert leaf["item"] == {"ts": "int:10", "ms": "int:13", "text": "str:10", "n": 5}
    assert "RESPSECRET" not in repr(out) and "other" not in repr(out)


# ---- 探查结构行（打到小助手控制台）：页面发来的东西不可信，只认结构写法，其余一律换掉 ----

def test_probe_shape_line_keeps_only_type_tokens():
    data = {"cgi": "pc_findercomment", "dir": "res", "status": "ok", "shape": {
        "envelope": {"err_msg": "str:16", "jsapi_resp": {"ret": "num"}},
        "resp": {"BaseResponse": {"Ret": "num", "ErrMsg": {"String": "str:0"}},
                 "list": ["arr:2", {"x": "str:3", "y": None, "deep": "obj:3"}], "empty": ["arr:0"]}}}
    line = shape_line(data)
    assert line.startswith("探查：页面自己的 pc_findercomment 返回结构（成功） {")
    assert line.split(" ", 3)[3] == (
        '{"envelope":{"err_msg":"str:16","jsapi_resp":{"ret":"num"}},'
        '"resp":{"BaseResponse":{"Ret":"num","ErrMsg":{"String":"str:0"}},'
        '"list":["arr:2",{"x":"str:3","y":"?","deep":"obj:3"}],"empty":["arr:0"]}}')
    req = shape_line({"cgi": "pc_findergetcommentlist", "dir": "req", "shape": {"req": {"last_buffer": "str:88"}}})
    assert req == '探查：页面自己的 pc_findergetcommentlist 请求结构 {"req":{"last_buffer":"str:88"}}'


def test_probe_shape_line_replaces_values_and_odd_keys():
    data = {"cgi": "pc_findercomment", "dir": "req", "shape": {"req": {
        "content": "测试回复 原文不能打出来", "id": 15000000000000000001, "n": 7, "ok": True,
        "v2_fake_user1@finder": "num", "15000000000000000001": "str:3", "wxid_abcdefg": "num", "a123b": "num",
        "list": ["arr:3", "测试值", "多的一项"], "nested": {"x": ["str:5"]}}}}
    line = shape_line(data)
    req = __import__("json").loads(line.split(" ", 3)[3])["req"]
    assert req["content"] == "?" and req["id"] == "?" and req["n"] == "?" and req["ok"] == "?"
    assert req["list"] == ["arr:3", "?"] and req["nested"] == {"x": ["?"]}
    assert "<key>" in req and not any(k in req for k in ("a123b", "wxid_abcdefg"))
    for v in ("测试回复", "15000000000000000001", "v2_fake_user1", "wxid_abcdefg", "测试值", "多的一项"):
        assert v not in line


def test_probe_shape_line_rejects_bad_envelope():
    good = {"cgi": "pc_findercomment", "dir": "req", "shape": {"req": {}}}
    assert shape_line(good) is not None
    for change in ({"cgi": "pc_findercomment 测试"}, {"cgi": "v2_fake_user1@finder"}, {"cgi": ""}, {"cgi": 1},
                   {"dir": "up"}, {"shape": "str:3"}, {"shape": None}):
        assert shape_line({**good, **change}) is None
    assert shape_line("not a dict") is None
    # 返回的判定只认三种，别的不写
    assert "（" not in shape_line({**good, "dir": "res", "status": "测试状态"}).split(" ")[2]
