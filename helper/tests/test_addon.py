import json

from mitmproxy.test import tflow, tutils

from sph_helper.addon import MARKER, Injector
from sph_helper.bridge import PageBridge

HOST = "channels.weixin.qq.com"
PAGE = b"<html><head><title>x</title></head><body></body></html>"
CSP = (b"content-security-policy", b"default-src self")


def _req(path, host=HOST, content=b"", method=b"GET"):
    r = tutils.treq(host=host, path=path, content=content, method=method)
    r.headers["host"] = host
    return r


def html_flow(host=HOST, ctype="text/html; charset=utf-8", body=PAGE):
    headers = ((b"content-type", ctype.encode()), CSP)
    return tflow.tflow(req=_req(b"/web/pages/feed", host),
                       resp=tutils.tresp(content=body, headers=headers))


def api_flow(path, content=b"", method=b"GET", host=HOST):
    return tflow.tflow(req=_req(path, host, content, method), resp=False)


def test_injects_once_into_channels_html():
    inj = Injector(PageBridge(), "console.log(1)", None)
    f = html_flow()
    inj.response(f)
    text = f.response.get_text()
    assert text.count(MARKER) == 1
    assert "<head><script>" in text and "console.log(1)" in text
    inj.response(f)
    assert f.response.get_text().count(MARKER) == 1


def test_untouched_for_other_host_or_type():
    inj = Injector(PageBridge(), "console.log(1)", None)
    flows = [html_flow(host="example.com"),
             html_flow(host="channels.weixin.qq.com.example.com"),
             html_flow(host="notchannels.weixin.qq.com"),
             html_flow(ctype="application/json", body=b"{}")]
    before = [f.response.content for f in flows]
    for f in flows:
        inj.response(f)
    assert [f.response.content for f in flows] == before


def test_header_tag_is_not_head():
    inj = Injector(PageBridge(), "S", None)
    f = html_flow(body=b"<html><header>h</header><head><meta></head></html>")
    inj.response(f)
    text = f.response.get_text()
    assert "<head><script>" in text and text.index("<script>") > text.index("</header>")


def test_no_head_inserts_after_html_or_doctype():
    inj = Injector(PageBridge(), "S", None)
    f = html_flow(body=b"<!DOCTYPE html><html lang='zh'><body></body></html>")
    inj.response(f)
    assert f.response.get_text().startswith("<!DOCTYPE html><html lang='zh'><script>")
    g = html_flow(body=b"<!DOCTYPE html><p>x</p>")
    inj.response(g)
    assert g.response.get_text().startswith("<!DOCTYPE html><script>")


def test_csp_removed_only_on_injected_channels_html():
    inj = Injector(PageBridge(), "S", None)
    a, b = html_flow(), html_flow(host="example.com")
    inj.response(a)
    inj.response(b)
    assert "content-security-policy" not in a.response.headers
    assert "content-security-policy" in b.response.headers


def test_cmd_endpoint_answers_locally():
    b = PageBridge()
    inj = Injector(b, "", None)
    f = api_flow(b"/__sph_cmd__")
    inj.request(f)
    assert json.loads(f.response.content) == {"action": "noop"}
    assert b.page_ready is True


def test_cmd_poll_passes_window_capabilities():
    b = PageBridge()
    seen = []
    b.poll = lambda can=(): seen.append(set(can)) or {"action": "noop"}  # type: ignore[method-assign]
    inj = Injector(b, "", None)
    for path in (b"/__sph_cmd__?can=comment,blogger", b"/__sph_cmd__?can=", b"/__sph_cmd__", b"/__sph_cmd__?can=x,,comment"):
        f = api_flow(path)
        inj.request(f)
        assert json.loads(f.response.content) == {"action": "noop"}
    assert seen == [{"comment", "blogger"}, set(), set(), {"x", "comment"}]


def test_endpoints_ignored_on_other_hosts():
    inj = Injector(PageBridge(), "", None)
    for path in (b"/__sph_cmd__", b"/__sph_res__", b"/__sph_probe__"):
        f = api_flow(path, host="example.com")
        inj.request(f)
        assert f.response is None


def test_res_endpoint_delivers():
    b = PageBridge()
    got = []
    b.deliver = got.append  # type: ignore[method-assign]
    inj = Injector(b, "", None)
    f = api_flow(b"/__sph_res__", b'{"id":"a","ok":true}', b"POST")
    inj.request(f)
    assert f.response.status_code == 204
    assert got == [{"id": "a", "ok": True}]


def test_probe_written_redacted(tmp_path):
    p = tmp_path / "probe.jsonl"
    inj = Injector(PageBridge(), "", p)
    body = json.dumps({"kind": "bridge", "data": {
        "api": "finderH5ExtTransfer", "url": "/cgi-bin/micromsg-bin/pc_findercomment",
        "cgi_cmdid": 4062,
        "req": {"content": "我的隐私评论内容", "nickname": "昵称ABC"}}}).encode()
    f = api_flow(b"/__sph_probe__", body, b"POST")
    inj.request(f)
    assert f.response.status_code == 204
    raw = p.read_text(encoding="utf-8")
    assert "隐私" not in raw and "昵称ABC" not in raw
    assert "finderH5ExtTransfer" in raw
    assert "/cgi-bin/micromsg-bin/pc_findercomment" in raw and "4062" in raw
    rec = json.loads(raw.splitlines()[0])
    assert rec["data"]["data"]["req"]["content"].startswith("str:")


def test_hello_notes_page():
    b = PageBridge()
    inj = Injector(b, "", None)
    f = api_flow(b"/__sph_probe__", b'{"kind":"hello","data":{"href":"/x"}}', b"POST")
    inj.request(f)
    assert b.self_info == {"href": "/x"}


def test_probe_dropped_without_path():
    inj = Injector(PageBridge(), "", None)
    f = api_flow(b"/__sph_probe__", b'{"a":1}', b"POST")
    inj.request(f)
    assert f.response.status_code == 204


def test_probe_bad_or_deep_json_still_204_and_local(tmp_path):
    inj = Injector(PageBridge(), "", tmp_path / "p.jsonl")
    deep = b"[" * 100000 + b"]" * 100000
    for body in (b"not json", deep):
        f = api_flow(b"/__sph_probe__", body, b"POST")
        inj.request(f)
        assert f.response.status_code == 204
    assert not (tmp_path / "p.jsonl").exists()


def test_strips_cache_headers():
    inj = Injector(PageBridge(), "", None)
    f = tflow.tflow(resp=False)
    f.request.headers["If-None-Match"] = "abc"
    f.request.headers["If-Modified-Since"] = "yesterday"
    inj.request(f)
    assert "If-None-Match" not in f.request.headers
    assert "If-Modified-Since" not in f.request.headers
    assert f.response is None


def js_flow(host="res.wx.qq.com", path=b"/a/app.js", body=b"var x=finderGetCommentDetail;",
            ctype="application/javascript"):
    return tflow.tflow(req=_req(path, host),
                       resp=tutils.tresp(content=body, headers=((b"content-type", ctype.encode()),)))


def test_js_bundle_gets_guarded_prefix_once():
    inj = Injector(PageBridge(), "SCRIPT_BODY();", None)
    f = js_flow()
    inj.response(f)
    text = f.response.get_text()
    assert text.startswith(
        ';/*__SPH_JS__*/(function(){if(typeof window==="undefined"||window.__SPH_TAP__)return;'
        "window.__SPH_TAP__=1;")
    assert "SCRIPT_BODY();" in text and text.endswith("var x=finderGetCommentDetail;")
    inj.response(f)
    assert f.response.get_text().count("__SPH_JS__") == 1
    g = js_flow(path=b"/b/icons.js", body=b"var f=finderGetCommentDetail", ctype="text/plain")
    inj.response(g)
    assert g.response.get_text().startswith(";/*__SPH_JS__*/")


def test_js_without_marker_or_other_host_untouched():
    inj = Injector(PageBridge(), "S", None)
    a = js_flow(body=b"var y=1;")
    b = js_flow(host="example.com")
    for f in (a, b):
        inj.response(f)
    assert a.response.get_text() == "var y=1;"
    assert b.response.get_text() == "var x=finderGetCommentDetail;"


def test_js_on_channels_host_is_injected():
    inj = Injector(PageBridge(), "S", None)
    f = js_flow(host=HOST)
    inj.response(f)
    assert f.response.get_text().startswith(";/*__SPH_JS__*/")


def test_endpoints_answer_on_res_host_too():
    inj = Injector(PageBridge(), "", None)
    f = api_flow(b"/__sph_cmd__", host="res.wx.qq.com")
    inj.request(f)
    assert json.loads(f.response.content) == {"action": "noop"}


def test_cache_headers_stripped_for_res_js():
    inj = Injector(PageBridge(), "", None)
    f = js_flow()
    f.request.headers["If-None-Match"] = "x"
    inj.request(f)
    assert "If-None-Match" not in f.request.headers


def test_diag_log_has_structure_not_body(tmp_path):
    d = tmp_path / "diag.log"
    inj = Injector(PageBridge(), "S", None, d)
    f = html_flow(body=b"<html><head></head><body>SECRETBODY</body></html>")
    f.request.path = "/web/pages/feed?token=SECRETQ"
    inj.response(f)
    g = js_flow(body=b"var z=SECRETJS;")
    inj.response(g)
    log = d.read_text(encoding="utf-8")
    assert "channels.weixin.qq.com /web/pages/feed?token=str:7 200" in log
    assert "inj=html" in log and "inj=no" in log
    assert "res.wx.qq.com" in log and "/a/app.js" in log
    assert "SECRETBODY" not in log and "SECRETQ" not in log and "SECRETJS" not in log


def test_tls_failed_hooks_write_line(tmp_path):
    class Conn:
        sni = "channels.weixin.qq.com"
        address = ("1.2.3.4", 443)
        error = "certificate unknown"

    class Data:
        conn = Conn()

    d = tmp_path / "diag.log"
    inj = Injector(PageBridge(), "S", None, d)
    inj.tls_failed_client(Data())
    inj.tls_failed_server(Data())
    lines = d.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert "tls_failed client host=channels.weixin.qq.com error=certificate unknown" in lines[0]
    assert "tls_failed server" in lines[1]


def test_diag_failure_never_breaks_flow(tmp_path):
    inj = Injector(PageBridge(), "S", None, tmp_path)  # 目录当文件写，必然失败
    f = html_flow()
    inj.response(f)
    assert f.response.get_text().count(MARKER) == 1
    inj.tls_failed_client(object())


def test_js_guard_skips_non_window_environments():
    inj = Injector(PageBridge(), "S();", None)
    f = js_flow()
    inj.response(f)
    assert 'typeof window==="undefined"' in f.response.get_text()


def test_js_non_ascii_text_plain_bytes_preserved():
    original = "var 名称='中文';finderGetCommentDetail();".encode("utf-8")
    inj = Injector(PageBridge(), "// 中文注释\nS();", None)
    f = js_flow(body=original, ctype="text/plain")
    inj.response(f)
    out = f.response.content
    assert out.endswith(original) and len(out) > len(original)
    assert out.startswith(b";/*__SPH_JS__*/")
    assert f.response.headers["content-type"] == "text/plain"


def test_js_non_utf8_body_left_untouched(tmp_path):
    gbk = "var a='中文';finderGetCommentDetail();".encode("gbk")
    d = tmp_path / "diag.log"
    inj = Injector(PageBridge(), "S();", None, d)
    f = js_flow(body=gbk, ctype="application/javascript")
    inj.response(f)
    assert f.response.content == gbk
    assert "inj=no" in d.read_text(encoding="utf-8")


def test_diag_len_is_pre_injection_and_poll_not_logged(tmp_path):
    d = tmp_path / "diag.log"
    inj = Injector(PageBridge(), "S();", None, d)
    body = b"var x=finderGetCommentDetail;"
    f = js_flow(body=body)
    inj.response(f)
    assert f"len={len(body)} inj=js" in d.read_text(encoding="utf-8")
    poll = api_flow(b"/__sph_cmd__")
    inj.request(poll)
    inj.response(poll)
    res = api_flow(b"/__sph_res__", b"{}", b"POST")
    inj.request(res)
    inj.response(res)
    log = d.read_text(encoding="utf-8")
    assert "__sph_cmd__" not in log
    assert "local POST channels.weixin.qq.com /__sph_res__" in log


def test_js_with_only_module_name_not_injected():
    inj = Injector(PageBridge(), "S();", None)
    f = js_flow(body=b'import "virtual_svg-icons-register";var a=1;')
    inj.response(f)
    assert f.response.get_text() == 'import "virtual_svg-icons-register";var a=1;'


def test_large_probe_post_over_64kb_is_recorded(tmp_path):
    p = tmp_path / "probe.jsonl"
    inj = Injector(PageBridge(), "", p)
    items = [{"id": 1000 + i, "text": "中文内容" * 10} for i in range(600)]
    body = json.dumps({"kind": "bridge", "data": {
        "api": "finderH5ExtTransfer", "cgi_cmdid": 4062,
        "res": {"jsapi_resp": {"resp_json_len": 50000}},
        "resp": {"data": {"items": items}}}}, ensure_ascii=False).encode("utf-8")
    assert len(body) > 65536
    f = api_flow(b"/__sph_probe__", body, b"POST")
    inj.request(f)
    assert f.response.status_code == 204
    rec = json.loads(p.read_text(encoding="utf-8").splitlines()[0])
    d = rec["data"]["data"]
    assert d["res"]["jsapi_resp"]["resp_json_len"] == 50000
    assert d["resp"]["data"]["items"]["list"] == 600
    assert d["resp"]["data"]["items"]["item"] == {"id": 1000, "text": "str:40"}
    assert "中文内容" not in p.read_text(encoding="utf-8")
