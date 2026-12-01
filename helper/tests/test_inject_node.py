"""inject.js 行为测试：在 node 的 vm 沙箱里跑真实脚本，用脱敏样例当页面返回（本机没有 node 时整文件跳过）。

页面一侧走真实的命令通道（轮询取命令、POST 回结果），所以这里断言的就是页面交给 PageBridge 的原样结果。"""
import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import sph_helper
from sph_helper.bridge import PageBridge
from sph_helper.guard import LocalGuard
from sph_helper.runner import Runner

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="本机没有 node，跳过页面脚本行为测试")

PKG = Path(sph_helper.__file__).parent
INJECT = PKG / "inject.js"
HARNESS = Path(__file__).with_name("inject_harness.js")
SELF, BLOGGER, OTHER = "v2_fake_self@finder", "v2_fake_blogger@finder", "v2_fake_user1@finder"
NOW_SEC = 1794445260                       # 样例里「自己的评论」createtime + 60 秒
NOW_MS = NOW_SEC * 1000
OID, NONCE = "14000000000000000002", "fake_nonce_0002"
FRESH_NONCE, FRESH_SB = "fake_fresh_nonce_0002", "fake_fresh_session_buffer_0002"
RISK_WORDS = ("频繁", "受限", "限制", "风险")
SEARCH_BY_NAME = "按名字搜索暂不支持：请在电脑微信里打开博主主页，再在平台上点「添加当前打开的博主」"


def fx(name):
    return json.loads((Path(__file__).with_name("fixtures") / f"{name}.json").read_text(encoding="utf-8"))


def res_from(resp=None, *, err_msg="h5ExtTransfer:ok", ret=0, error_msg="", resp_json=None):
    """拼出 WeixinJSBridge 回调拿到的 res：resp_json 是 JSON 字符串。"""
    body = resp_json if resp_json is not None else json.dumps(resp if resp is not None else {}, ensure_ascii=False)
    return {"err_msg": err_msg, "base_resp": {"ret": 0, "error_msg": ""},
            "jsapi_resp": {"ret": ret, "error_msg": error_msg, "resp_json": body}}


def ok_res(name):
    f = fx(name)
    return res_from(f["resp"], err_msg=f["err_msg"], ret=f["jsapi_ret"])


def page_call(name, req=None, res=None, page=None):
    """页面自己发出的请求（经过 inject.js 的钩子，被动记录）。"""
    f = fx(name)
    step = {"page_call": {"url": "/cgi-bin/micromsg-bin/" + f["cgi"], "cgi_cmdid": f["cgi_cmdid"],
                          "req": req if req is not None else f["req"], "res": res if res is not None else ok_res(name)}}
    if page:
        step["page"] = page
    return step


def cmd(action, page=None, **params):
    step = {"cmd": {"id": f"{action}-1", "action": action, **params}}
    if page:
        step["page"] = page
    return step


def run_page(tmp_path, steps, pages=None, now_ms=NOW_MS):
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"now_ms": now_ms, "pages": pages or {"a": {}}, "steps": steps},
                                   ensure_ascii=False), encoding="utf-8")
    r = subprocess.run([NODE, str(HARNESS), str(INJECT), str(scenario)], capture_output=True, timeout=60)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    return json.loads(r.stdout.decode("utf-8"))


def only(out):
    return out["pages"]["a"]


# ---- self ----

def test_self_from_page_finderinit(tmp_path):
    page = only(run_page(tmp_path, [page_call("pc_finderinit"), cmd("self")]))
    assert page["results"] == [{"id": "self-1", "ok": True, "data": {"username": SELF, "nickname": "测试自己"}}]
    assert page["invokes"] == []
    hellos = [b["data"] for b in page["beacons"] if b["kind"] == "hello"]
    assert "username" not in hellos[0]                                  # 页面刚加载时还不知道自己是谁
    assert hellos[-1]["username"] == SELF and hellos[-1]["nickname"] == "测试自己"


def test_self_active_init_falls_back_to_main_finder_username(tmp_path):
    resp = fx("pc_finderinit")["resp"]
    resp["myacct"] = []
    pages = {"a": {"path": "/web/pages/profile", "responses": {"pc_finderinit": [res_from(resp)]}}}
    page = only(run_page(tmp_path, [page_call("pc_finderuserpage"), cmd("self")], pages))
    assert page["results"][0]["data"] == {"username": SELF, "nickname": ""}
    assert [(i["name"], i["params"]["cgi_cmdid"]) for i in page["invokes"]] == [("pc_finderinit", 5831)]
    assert page["invokes"][0]["req"] == {"finder_basereq": {"scene": 143}}  # 照这个窗口自己的请求


# ---- user_videos ----

def test_user_videos_maps_first_page(tmp_path):
    pages = {"a": {"path": "/web/pages/home", "responses": {"pc_finderuserpage": [ok_res("pc_finderuserpage")]}}}
    page = only(run_page(tmp_path, [page_call("pc_finderinit"), cmd("user_videos", username=BLOGGER)], pages))
    assert page["results"][0]["data"]["reached_end"] is False           # 样例第一页说还有下一页，但没给 max_videos 不翻
    videos = page["results"][0]["data"]["videos"]
    assert [v["object_id"] for v in videos] == ["14000000000000000001", OID, "14000000000000000004"]  # 已删除的不要
    assert videos[1] == {"object_id": OID, "nonce_id": NONCE, "description": "测试视频描述一",
                         "published_at": 1794438000, "comment_count": 3, "like_count": 12}
    (inv,) = page["invokes"]
    assert inv["name"] == "pc_finderuserpage" and inv["params"] == {
        "url": "/cgi-bin/micromsg-bin/pc_finderuserpage", "cgi_cmdid": 6624}
    req, observed = inv["req"], fx("pc_finderuserpage")["req"]
    assert set(req) == set(observed)
    assert {k: v for k, v in req.items() if k != "finder_basereq"} == {
        "finder_username": SELF, "username": BLOGGER, "last_buffer": "", "need_fans_count": 0, "object_id": "0"}
    tpl = fx("pc_finderinit")["req"]["finder_basereq"]
    base = req["finder_basereq"]
    assert set(base) == {"scene", "ctx_info", "userver_for_h5", "request_id"}
    assert base["scene"] == tpl["scene"] and base["ctx_info"] == tpl["ctx_info"] and base["userver_for_h5"] == 12
    assert re.fullmatch(r"\d{19}", base["request_id"])


def test_user_videos_prefers_observed_userpage_request(tmp_path):
    pages = {"a": {"path": "/web/pages/profile", "responses": {"pc_finderuserpage": [ok_res("pc_finderuserpage")]}}}
    steps = [page_call("pc_finderinit"), page_call("pc_finderuserpage"), cmd("user_videos", username=BLOGGER)]
    base = only(run_page(tmp_path, steps, pages))["invokes"][0]["req"]["finder_basereq"]
    observed = fx("pc_finderuserpage")["req"]["finder_basereq"]
    assert base["scene"] == 143 and "ctx_info" not in base and base["userver_for_h5"] == 12
    assert base["request_id"] != observed["request_id"]                # 每次换新的 request_id


def test_user_videos_skips_other_authors_and_converts_ms(tmp_path):
    resp = fx("pc_finderuserpage")["resp"]
    resp["object"][1]["createtime"] = 1794438000123
    resp["object"][3]["username"] = "v2_fake_other@finder"
    pages = {"a": {"responses": {"pc_finderuserpage": [res_from(resp)]}}}
    videos = only(run_page(tmp_path, [page_call("pc_finderinit"), cmd("user_videos", username=BLOGGER)], pages)
                  )["results"][0]["data"]["videos"]
    assert [v["object_id"] for v in videos] == ["14000000000000000001", OID]
    assert videos[1]["published_at"] == 1794438000


@pytest.mark.parametrize("cgi", ["pc_finderwebstatsreport", "pc_finderadreport"])
def test_report_requests_never_become_templates(tmp_path, cgi):
    report = {"page_call": {"url": "/cgi-bin/micromsg-bin/" + cgi, "cgi_cmdid": 6808,
                            "req": {"finder_basereq": {"scene": 999, "ctx_info": {"context_id": "fake-report-ctx"}},
                                    "report_data": "x"},
                            "res": res_from({"BaseResponse": {"Ret": 0}})}}
    pages = {"a": {"responses": {"pc_finderuserpage": [ok_res("pc_finderuserpage")]}}}
    page = only(run_page(tmp_path, [page_call("pc_finderinit"), report, cmd("user_videos", username=BLOGGER)], pages))
    base = page["invokes"][0]["req"]["finder_basereq"]
    assert base["scene"] == 140 and base["ctx_info"] == fx("pc_finderinit")["req"]["finder_basereq"]["ctx_info"]
    only_report = only(run_page(tmp_path, [report, cmd("user_videos", username=BLOGGER)], pages))
    assert only_report["invokes"] == [] and "还没看到视频号页面自己的请求" in only_report["results"][0]["error"]


def test_user_videos_needs_a_page_request_first(tmp_path):
    page = only(run_page(tmp_path, [cmd("user_videos", username=BLOGGER)]))
    assert page["results"][0]["ok"] is False and "还没看到视频号页面自己的请求" in page["results"][0]["error"]
    assert page["invokes"] == []


def test_user_videos_passes_server_text_verbatim(tmp_path):
    bad = res_from({"BaseResponse": {"Ret": -1, "ErrMsg": {"String": "操作太频繁，请稍后再试"}}})
    pages = {"a": {"responses": {"pc_finderuserpage": [bad]}}}
    res = only(run_page(tmp_path, [page_call("pc_finderinit"), cmd("user_videos", username=BLOGGER)], pages)
               )["results"][0]
    assert res["ok"] is False and "操作太频繁，请稍后再试" in res["error"]   # Runner 据此判风控


# ---- user_videos 往后翻主页（h8，和平台约定的 max_videos / reached_end）----

UP = "pc_finderuserpage"


def scan_page(n, *, per=3, cont=1, last=None, ids=None, drop_flag=False, patch=None):
    """博主主页第 n 页：per 条作品，编号按页往后排（主页顺序新的在前）；cont/last 是翻页标志。
    patch：{第几条: 要改的字段}，用来放进已删除的、别人的作品。"""
    resp = fx(UP)["resp"]
    tpl = resp["object"][0]
    objs = []
    for i in range(per):
        o = json.loads(json.dumps(tpl))
        o["id"] = ids[i] if ids else f"1500000000{n:05d}{i:05d}"
        o.update((patch or {}).get(i, {}))
        objs.append(o)
    resp["object"] = objs
    resp["continue_flag"], resp["last_buffer"] = cont, (last if last is not None else f"fake_ulb_{n}")
    if drop_flag:
        del resp["continue_flag"]
    return res_from(resp)


def scan_ids(n, per=3):
    return [f"1500000000{n:05d}{i:05d}" for i in range(per)]


def run_scan(tmp_path, responses, max_videos=None, **opts):
    step = cmd("user_videos", username=BLOGGER, **({"max_videos": max_videos} if max_videos is not None else {}))
    step["run_timers"] = True                                           # 两页之间停约 1.5 秒：假时钟拨过去，不真等
    pages = {"a": {"path": "/web/pages/home", "responses": {UP: responses}, **opts}}
    return only(run_page(tmp_path, [page_call("pc_finderinit"), step], pages))


@pytest.mark.parametrize("max_videos", [None, 0])
def test_user_videos_without_max_videos_reads_first_page_only(tmp_path, max_videos):
    page = run_scan(tmp_path, [scan_page(1), scan_page(2)], max_videos=max_videos)
    data = page["results"][0]["data"]
    assert [v["object_id"] for v in data["videos"]] == scan_ids(1) and data["reached_end"] is False
    assert len(page["invokes"]) == 1 and page["fired"] == []
    end = run_scan(tmp_path, [scan_page(1, cont=0)], max_videos=max_videos)["results"][0]["data"]
    assert end["reached_end"] is True                                  # 第一页就说到底了：确实翻到底


def test_user_videos_pages_by_last_buffer_until_max_videos(tmp_path):
    page = run_scan(tmp_path, [scan_page(1), scan_page(2), scan_page(3)], max_videos=5)
    data = page["results"][0]["data"]
    assert [v["object_id"] for v in data["videos"]] == scan_ids(1) + scan_ids(2)[:2]   # 主页顺序，够 5 条就停
    assert data["reached_end"] is False                                 # 收集够了停下，不算翻到底
    p1, p2 = page["invokes"]
    assert p1["req"]["last_buffer"] == "" and p2["req"]["last_buffer"] == "fake_ulb_1"
    for p in (p1, p2):                                                  # 写法同 h7 读主页：userPageReq + last_buffer
        assert p["params"] == {"url": "/cgi-bin/micromsg-bin/pc_finderuserpage", "cgi_cmdid": 6624}
        assert {k: v for k, v in p["req"].items() if k not in ("finder_basereq", "last_buffer")} == {
            "finder_username": SELF, "username": BLOGGER, "need_fans_count": 0, "object_id": "0"}
        assert set(p["req"]["finder_basereq"]) == {"scene", "ctx_info", "userver_for_h5", "request_id"}
    assert p1["req"]["finder_basereq"]["request_id"] != p2["req"]["finder_basereq"]["request_id"]
    assert page["fired"] == [1500] and p2["at"] - p1["at"] == 1500        # 两页之间停约 1.5 秒


@pytest.mark.parametrize("why,second,max_videos,count,end", [
    ("没有继续标志", scan_page(2, cont=0), 100, 6, True),
    ("继续标志字段不存在", scan_page(2, drop_flag=True), 100, 6, True),
    ("没有 last_buffer", scan_page(2, last=""), 100, 6, True),
    ("last_buffer 和上一页相同", scan_page(2, last="fake_ulb_1"), 100, 6, True),
    ("到底时正好够数", scan_page(2, cont=0), 6, 6, True),
    ("到底时多出来、少报了", scan_page(2, cont=0), 5, 5, False),
])
def test_user_videos_stops_when_no_next_page(tmp_path, why, second, max_videos, count, end):
    page = run_scan(tmp_path, [scan_page(1), second, scan_page(3)], max_videos=max_videos)
    data = page["results"][0]["data"]
    assert len(data["videos"]) == count and data["reached_end"] is end
    assert len(page["invokes"]) == 2


def test_user_videos_stops_at_70_pages(tmp_path):
    page = run_scan(tmp_path, [scan_page(n, per=1) for n in range(1, 76)], max_videos=1000)
    data = page["results"][0]["data"]
    assert len(page["invokes"]) == 70 and len(data["videos"]) == 70 and data["reached_end"] is False
    assert page["fired"] == [1500] * 69


def test_user_videos_stops_starting_pages_after_120_seconds(tmp_path):
    # 每页要 10 秒：第 11 页在第 115 秒开始，读完 125 秒，再停 1.5 秒就过了 120 秒，不再读第 12 页
    page = run_scan(tmp_path, [scan_page(n, per=1) for n in range(1, 20)], max_videos=1000, invoke_ms=10_000)
    data = page["results"][0]["data"]
    assert len(page["invokes"]) == 11 and data["reached_end"] is False
    assert page["invokes"][-1]["at"] - NOW_MS < 120_000


def test_user_videos_keeps_first_copy_of_repeated_video(tmp_path):
    second = scan_page(2, cont=0, ids=[scan_ids(1)[2], "150000000000002xxxxx", "150000000000002yyyyy"])
    data = run_scan(tmp_path, [scan_page(1), second], max_videos=100)["results"][0]["data"]
    assert [v["object_id"] for v in data["videos"]] == scan_ids(1) + ["150000000000002xxxxx", "150000000000002yyyyy"]


@pytest.mark.parametrize("why,patch", [
    ("一条已删除", {4: {"deletetime": NOW_SEC}}),
    ("一条不是这个博主的", {4: {"username": OTHER}}),
])
def test_user_videos_counts_raw_page_items_toward_max_videos(tmp_path, why, patch):
    # 真机每页 15 条，平台常规扫描给 max_videos=15（只看第一页）：被过滤掉的那条也算数，不多读第 2 页
    page = run_scan(tmp_path, [scan_page(1, per=15, patch=patch), scan_page(2, per=15)], max_videos=15)
    data = page["results"][0]["data"]
    assert len(page["invokes"]) == 1 and page["fired"] == []
    assert [v["object_id"] for v in data["videos"]] == [x for i, x in enumerate(scan_ids(1, per=15)) if i != 4]
    assert data["reached_end"] is False                                  # 还有下一页：没翻到底


@pytest.mark.parametrize("errmsg", ["系统繁忙，请稍后再试", "操作太频繁，请稍后再试"])
def test_user_videos_later_page_error_keeps_earlier_videos(tmp_path, errmsg):
    # 第 2 页起出错不整次报错：带回前面读到的、reached_end=false，stopped 写明哪一页和服务器原文（判风控交给 Runner）
    bad = res_from({"BaseResponse": {"Ret": -1, "ErrMsg": {"String": errmsg}}})
    page = run_scan(tmp_path, [scan_page(1), scan_page(2), bad, scan_page(4)], max_videos=100)
    res = page["results"][0]
    assert res["ok"] is True and len(page["invokes"]) == 3
    data = res["data"]
    assert [v["object_id"] for v in data["videos"]] == scan_ids(1) + scan_ids(2) and data["reached_end"] is False
    assert data["stopped"].startswith("主页第 3 页读取出错：") and errmsg in data["stopped"]
    assert "fake_ulb" not in data["stopped"]


def test_user_videos_first_page_error_still_fails(tmp_path):
    bad = res_from({"BaseResponse": {"Ret": -1, "ErrMsg": {"String": "操作太频繁，请稍后再试"}}})
    res = run_scan(tmp_path, [bad, scan_page(2)], max_videos=100)["results"][0]
    assert res["ok"] is False and "操作太频繁，请稍后再试" in res["error"] and "fake_ulb" not in res["error"]


# ---- search ----

def test_search_returns_blogger_open_in_profile(tmp_path):
    out = run_page(tmp_path, [page_call("pc_finderuserpage"), cmd("search", query="")],
                   {"a": {"path": "/web/pages/profile"}})
    assert only(out)["results"] == [{"id": "search-1", "ok": True,
                                     "data": {"accounts": [{"username": BLOGGER, "nickname": "测试博主"}]}}]
    assert only(out)["invokes"] == []


def test_search_ignores_recommend_stream_userpage(tmp_path):
    req = fx("pc_finderuserpage")["req"]
    req["object_id"] = OID                                              # 推荐流里按视频带出的作者主页请求
    del req["last_buffer"], req["need_fans_count"]
    out = run_page(tmp_path, [page_call("pc_finderuserpage", req=req), cmd("search", query="")],
                   {"a": {"path": "/web/pages/home"}})
    assert only(out)["results"][0]["data"] == {"accounts": []}


def test_search_sees_profile_opened_in_another_window(tmp_path):
    pages = {"profile": {"path": "/web/pages/profile"}, "home": {"path": "/web/pages/home"}}
    out = run_page(tmp_path, [page_call("pc_finderuserpage", page="profile"), cmd("search", page="home", query="")],
                   pages)
    assert out["pages"]["home"]["results"][0]["data"]["accounts"] == [{"username": BLOGGER, "nickname": "测试博主"}]


@pytest.mark.parametrize("minutes,found", [(29, True), (31, False)])
def test_search_forgets_after_30_minutes(tmp_path, minutes, found):
    steps = [page_call("pc_finderuserpage"), {"clock": NOW_MS + minutes * 60_000}, cmd("search", query="")]
    accounts = only(run_page(tmp_path, steps, {"a": {"path": "/web/pages/profile"}}))["results"][0]["data"]["accounts"]
    assert bool(accounts) is found


def test_search_ignores_stream_response_arriving_after_navigation(tmp_path):
    # 在首页发出的推荐流请求，响应回来时页面已经跳到主页路由：按发请求时的路径判断，不算「当前博主」
    req = fx("pc_finderuserpage")["req"]
    req["object_id"] = OID
    del req["last_buffer"], req["need_fans_count"]
    step = page_call("pc_finderuserpage", req=req)
    step["page_call"]["navigate_to"] = "/web/pages/profile"
    out = run_page(tmp_path, [step, cmd("search", query="")], {"a": {"path": "/web/pages/home"}})
    assert only(out)["results"][0]["data"] == {"accounts": []}


def test_search_takes_blogger_from_username_not_finder_username(tmp_path):
    # 真机：主页请求里 finder_username 是看的人自己，username 才是博主
    req = fx("pc_finderuserpage")["req"]
    assert req["finder_username"] == SELF and req["username"] == BLOGGER
    out = run_page(tmp_path, [page_call("pc_finderuserpage", req=req), cmd("search", query="")],
                   {"a": {"path": "/web/pages/profile"}})
    assert only(out)["results"][0]["data"]["accounts"] == [{"username": BLOGGER, "nickname": "测试博主"}]


def test_search_needs_contact_matching_request(tmp_path):
    resp = fx("pc_finderuserpage")["resp"]
    resp["contact"]["username"] = "v2_fake_other@finder"
    out = run_page(tmp_path, [page_call("pc_finderuserpage", res=res_from(resp)), cmd("search", query="")],
                   {"a": {"path": "/web/pages/profile"}})
    assert only(out)["results"][0]["data"] == {"accounts": []}


def test_search_by_name_is_refused_with_guidance(tmp_path):
    res = only(run_page(tmp_path, [cmd("search", query="测试博主")]))["results"][0]
    assert res["ok"] is False and res["error"] == SEARCH_BY_NAME


# ---- post_comment ----

# 只看到评论列表的请求（h6 真机那台电脑就是这样）；DETAIL_PAGE 是还开过视频详情页、看到过页面自己的详情请求
COMMENT_PAGE = [page_call("pc_finderinit"), page_call("pc_findergetcommentlist")]
DETAIL_PAGE = COMMENT_PAGE + [page_call("pc_findergetcommentdetail")]
POST = {"object_id": OID, "nonce_id": NONCE, "content": "  测试评论 发出的这一条 \n", "username": BLOGGER}
PAGE_NONCE, PAGE_SB = "fake_page_nonce_0002", "fake_session_buffer_0002"      # 博主主页里这条作品给的
# h6 真机：没有详情模板时退用评论列表模板读详情，被微信判成参数错误
PARAM_ERR = res_from(err_msg="H5ExtTransfer:fail", ret=-2, error_msg="Request Arguement Error")


def userpage_res(*, has=True, nonce=PAGE_NONCE, sb=PAGE_SB, cont=1, last="fake_userpage_last_buffer"):
    """博主主页的一页：has=False 时这一页没有这条作品；cont/last 是翻页标志。"""
    resp = fx("pc_finderuserpage")["resp"]
    if has:
        resp["object"][1].update({"object_nonce_id": nonce, "session_buffer": sb})   # object[1] 就是 OID 这条
    else:
        del resp["object"][1]
    resp["continue_flag"], resp["last_buffer"] = cont, last
    return res_from(resp)


def comment_pages(**responses):
    base = {"pc_findergetcommentdetail": [ok_res("pc_findergetcommentdetail")],
            "pc_finderuserpage": [userpage_res()],
            "pc_findercomment": [ok_res("pc_findercomment_ok")]}
    base.update(responses)
    return {"a": {"responses": base}}


def test_post_comment_refreshes_context_then_sends(tmp_path):
    # 本窗口看到过页面自己的详情请求：先读详情，读到了就不读主页
    page = only(run_page(tmp_path, DETAIL_PAGE + [cmd("post_comment", **POST)], comment_pages()))
    assert page["results"][0]["ok"] is True and "error" not in page["results"][0]
    detail, comment = page["invokes"]
    observed = fx("pc_findergetcommentdetail")["req"]
    assert detail["params"] == {"url": "/cgi-bin/micromsg-bin/pc_findergetcommentdetail", "cgi_cmdid": 5259}
    assert {k: v for k, v in detail["req"].items() if k != "finder_basereq"} == \
        {k: v for k, v in observed.items() if k != "finder_basereq"}
    assert set(detail["req"]["finder_basereq"]) == set(observed["finder_basereq"])
    assert detail["req"]["finder_username"] == SELF                     # 真机：finder_username 是自己，不是博主

    assert comment["params"] == {"url": "/cgi-bin/micromsg-bin/pc_findercomment", "cgi_cmdid": 4062,
                                 "is_security_check": True, "scope": "finderLive"}
    req = comment["req"]
    tpl = fx("pc_findergetcommentlist")["req"]["finder_basereq"]        # 评论区上下文取自评论列表请求
    assert req["finder_basereq"] == {"scene": 140, "ctx_info": tpl["ctx_info"], "userver_for_h5": 12,
                                     "request_id": req["finder_basereq"]["request_id"], "expt_flag": 1}
    assert re.fullmatch(r"\d{19}", req["finder_basereq"]["request_id"])
    assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", req["clientid"])
    expected = {"optype": 0, "scene": 2, "comment_scene": 0, "username": SELF, "objectid": OID,
                "object_nonce_id": FRESH_NONCE, "session_buffer": FRESH_SB, "content": "测试评论 发出的这一条"}
    assert {k: req[k] for k in expected} == expected
    assert set(req) == set(expected) | {"finder_basereq", "clientid"}
    # 主动调用不经页面钩子：评论原文不进探查信标
    assert "发出的这一条" not in json.dumps(page["beacons"], ensure_ascii=False)


REJECTED = fx("pc_findercomment_rejected")
OUTCOMES = [
    # (说明, 参数改动, 页面设置, 先发生的页面请求, 让超时到点, 应带 sent:false, 发评论接口被调用, 错误里应有)
    ("缺少视频编号", {"object_id": ""}, comment_pages(), COMMENT_PAGE, False, True, False, "缺少视频编号"),
    ("内容只有空白", {"content": " \n "}, comment_pages(), COMMENT_PAGE, False, True, False, "评论内容是空的"),
    ("页面没有 bridge", {}, {"a": {"no_bridge": True}}, [], False, True, False, "WeixinJSBridge"),
    ("这个窗口没打开过评论区", {}, comment_pages(), [page_call("pc_finderinit"), page_call("pc_finderuserpage")],
     False, True, False, "评论区"),
    ("拿不到自己的身份", {}, comment_pages(pc_finderinit=[res_from(ret=-2)]),
     [page_call("pc_findergetcommentlist")], False, True, False, "自己的视频号身份"),
    # 没给博主用户名：照旧只读详情
    ("刷新视频被拒", {"username": ""}, comment_pages(pc_findergetcommentdetail=[res_from({"BaseResponse": {"Ret": -1}})]),
     COMMENT_PAGE, False, True, False, "读取视频信息失败"),
    ("刷新视频没有 session_buffer", {"username": ""},
     comment_pages(pc_findergetcommentdetail=[res_from({"object": {"id": OID}})]),
     COMMENT_PAGE, False, True, False, "session_buffer"),
    ("刷新视频超时", {"username": ""}, comment_pages(pc_findergetcommentdetail=["never"]), COMMENT_PAGE, True, True, False,
     "没有返回"),
    ("读主页超时", {}, comment_pages(pc_finderuserpage=["never"]), COMMENT_PAGE, True, True, False, "没有返回"),
    ("服务器拒绝：ret 非 0", {}, comment_pages(pc_findercomment=[res_from(ret=-1, error_msg="测试接口错误")]),
     COMMENT_PAGE, False, True, True, "ret=-1"),
    ("服务器拒绝：BaseResponse.Ret 非 0", {},
     comment_pages(pc_findercomment=[res_from(REJECTED["resp"], err_msg=REJECTED["err_msg"])]),
     COMMENT_PAGE, False, True, True, "测试拒绝原因"),
    ("服务器拒绝：err_msg 没有 :ok", {}, comment_pages(pc_findercomment=[res_from(err_msg="h5ExtTransfer:fail")]),
     COMMENT_PAGE, False, True, True, "h5ExtTransfer:fail"),
    ("服务器原文带风控词", {},
     comment_pages(pc_findercomment=[res_from({"BaseResponse": {"Ret": -1, "ErrMsg": {"String": "评论太频繁"}}})]),
     COMMENT_PAGE, False, True, True, "评论太频繁"),
    ("resp algo error", {}, comment_pages(pc_findercomment=[res_from(err_msg="h5ExtTransfer:fail resp algo error")]),
     COMMENT_PAGE, False, False, True, "resp algo error"),
    ("接口层超时", {}, comment_pages(pc_findercomment=[res_from(err_msg="h5ExtTransfer:fail timeout")]),
     COMMENT_PAGE, False, False, True, "timeout"),
    ("发出后调用抛错", {}, comment_pages(pc_findercomment=["throw"]), COMMENT_PAGE, False, False, True, "可能已经发出"),
    ("resp_json 解析不了", {}, comment_pages(pc_findercomment=[res_from(resp_json="{oops")]),
     COMMENT_PAGE, False, False, True, "无法解析"),
    ("回调给的不是对象", {}, comment_pages(pc_findercomment=["garbage"]), COMMENT_PAGE, False, False, True, "无法解析"),
    ("回调里没有 err_msg", {}, comment_pages(pc_findercomment=[{}]), COMMENT_PAGE, False, False, True, "不明确"),
]


@pytest.mark.parametrize("why,change,pages,before,fire,not_sent,invoked,text", OUTCOMES, ids=[o[0] for o in OUTCOMES])
def test_post_comment_outcomes(tmp_path, why, change, pages, before, fire, not_sent, invoked, text):
    step = cmd("post_comment", **{**POST, **change})
    step["fire_timeouts"] = fire
    page = only(run_page(tmp_path, before + [step], pages))
    (res,) = page["results"]
    assert res["ok"] is False and text in res["error"]
    if not_sent:
        assert res["sent"] is False
    else:
        assert "sent" not in res                                        # 不确定：交给人确认，不能自动重发
    assert any(i["name"] == "pc_findercomment" for i in page["invokes"]) is invoked
    if why in ("缺少视频编号", "内容只有空白", "这个窗口没打开过评论区"):
        assert page["invokes"] == []                                    # 连读接口都不调
    if "风控词" not in why:
        assert not any(w in res["error"] for w in RISK_WORDS)


def test_post_comment_without_callback_leaves_it_to_runner_timeout(tmp_path):
    step = cmd("post_comment", **POST)
    step["fire_timeouts"] = True
    page = only(run_page(tmp_path, COMMENT_PAGE + [step], comment_pages(pc_findercomment=["never"])))
    assert page["results"] == []                                        # 页面不替 Runner 下「没发出」的结论
    assert [i["name"] for i in page["invokes"]] == ["pc_finderuserpage", "pc_findercomment"]


# ---- 发评论前拿视频上下文：评论详情 → 博主主页（h7）----

def _names(page):
    return [i["name"] for i in page["invokes"]]


@pytest.mark.parametrize("nonce,want_nonce", [(PAGE_NONCE, PAGE_NONCE), ("", NONCE)])
def test_post_comment_without_detail_template_reads_profile(tmp_path, nonce, want_nonce):
    # 本窗口只看到评论列表的请求：不拿列表模板去凑详情请求，直接读博主主页
    pages = comment_pages(pc_finderuserpage=[userpage_res(nonce=nonce)])
    page = only(run_page(tmp_path, COMMENT_PAGE + [cmd("post_comment", **POST)], pages))
    assert page["results"][0]["ok"] is True
    assert _names(page) == ["pc_finderuserpage", "pc_findercomment"]
    up, comment = page["invokes"]
    assert up["params"] == {"url": "/cgi-bin/micromsg-bin/pc_finderuserpage", "cgi_cmdid": 6624}
    assert {k: v for k, v in up["req"].items() if k != "finder_basereq"} == {
        "finder_username": SELF, "username": BLOGGER, "last_buffer": "", "need_fans_count": 0, "object_id": "0"}
    assert set(up["req"]["finder_basereq"]) == {"scene", "ctx_info", "userver_for_h5", "request_id"}  # 同 postMedia 的兜底
    req = comment["req"]
    assert req["object_nonce_id"] == want_nonce and req["session_buffer"] == PAGE_SB   # 用主页给的；没有 nonce 就用原来的
    tpl = fx("pc_findergetcommentlist")["req"]["finder_basereq"]        # 发评论本身的组装照旧
    assert req["finder_basereq"] == {"scene": 140, "ctx_info": tpl["ctx_info"], "userver_for_h5": 12,
                                     "request_id": req["finder_basereq"]["request_id"], "expt_flag": 1}
    assert set(req) == {"finder_basereq", "clientid", "optype", "scene", "comment_scene", "username", "objectid",
                        "object_nonce_id", "session_buffer", "content"}


def test_post_comment_detail_param_error_falls_back_to_profile(tmp_path):
    pages = comment_pages(pc_findergetcommentdetail=[PARAM_ERR])
    page = only(run_page(tmp_path, DETAIL_PAGE + [cmd("post_comment", **POST)], pages))
    assert page["results"][0]["ok"] is True
    assert _names(page) == ["pc_findergetcommentdetail", "pc_finderuserpage", "pc_findercomment"]
    assert page["invokes"][2]["req"]["session_buffer"] == PAGE_SB
    assert page["invokes"][2]["req"]["object_nonce_id"] == PAGE_NONCE


def post_cmd(**params):
    """发评论；在主页里翻页时两页之间停约 1 秒（h10），用假时钟拨过去，测试不真等。"""
    step = cmd("post_comment", **{**POST, **params})
    step["run_timers"] = True
    return step


def test_post_comment_finds_video_on_second_profile_page(tmp_path):
    pages = comment_pages(pc_finderuserpage=[userpage_res(has=False, last="fake_lb_1"),
                                             userpage_res(nonce="fake_p2_nonce", sb="fake_p2_sb", cont=0, last="fake_lb_2")])
    page = only(run_page(tmp_path, COMMENT_PAGE + [post_cmd()], pages))
    assert page["results"][0]["ok"] is True
    assert _names(page) == ["pc_finderuserpage", "pc_finderuserpage", "pc_findercomment"]
    p1, p2, comment = page["invokes"]
    assert p1["req"]["last_buffer"] == "" and p2["req"]["last_buffer"] == "fake_lb_1"   # 第二页带上第一页的 last_buffer
    assert p2["req"]["username"] == BLOGGER and p2["req"]["finder_username"] == SELF
    assert p1["req"]["finder_basereq"]["request_id"] != p2["req"]["finder_basereq"]["request_id"]
    assert comment["req"]["session_buffer"] == "fake_p2_sb" and comment["req"]["object_nonce_id"] == "fake_p2_nonce"
    assert page["fired"] == [1000] and p2["at"] - p1["at"] == 1000      # h10：两页之间停约 1 秒


@pytest.mark.parametrize("before,detail_res,detail_why", [
    (DETAIL_PAGE, PARAM_ERR, "Request Arguement Error"),
    (COMMENT_PAGE, None, "没看到页面自己的评论详情请求"),
])
def test_post_comment_reads_profile_past_3_pages_then_reports_both_reasons(tmp_path, before, detail_res, detail_why):
    # h10：不再 3 页就停，翻到没有下一页为止；两边的原因都写清楚
    up = [userpage_res(has=False, last=f"fake_lb_{n}") for n in (1, 2, 3, 4)] + [userpage_res(has=False, cont=0)]
    pages = comment_pages(pc_finderuserpage=up, **({"pc_findergetcommentdetail": [detail_res]} if detail_res else {}))
    page = only(run_page(tmp_path, before + [post_cmd()], pages))
    (res,) = page["results"]
    assert res["ok"] is False and res["sent"] is False
    assert "读取视频信息失败" in res["error"] and "评论详情" in res["error"] and "主页" in res["error"]
    assert detail_why in res["error"] and "主页读了 5 页已经到底，没有这条作品" in res["error"]
    names = _names(page)
    assert names.count("pc_finderuserpage") == 5 and "pc_findercomment" not in names
    assert ("pc_findergetcommentdetail" in names) is (detail_res is not None)
    assert [i["req"]["last_buffer"] for i in page["invokes"] if i["name"] == "pc_finderuserpage"] == [
        "", "fake_lb_1", "fake_lb_2", "fake_lb_3", "fake_lb_4"]
    assert not any(w in res["error"] for w in RISK_WORDS)


@pytest.mark.parametrize("why,up,text", [
    ("到底了", userpage_res(has=False, cont=0), "没有这条作品"),
    ("last_buffer 为空", userpage_res(has=False, cont=1, last=""), "没有这条作品"),
    ("有这条但没有 session_buffer", userpage_res(sb=""), "session_buffer"),
    ("主页读取被拒", res_from(ret=-1, error_msg="测试主页错误"), "测试主页错误"),
])
def test_post_comment_profile_failures_stop_and_say_why(tmp_path, why, up, text):
    page = only(run_page(tmp_path, COMMENT_PAGE + [cmd("post_comment", **POST)], comment_pages(pc_finderuserpage=[up])))
    (res,) = page["results"]
    assert res["ok"] is False and res["sent"] is False and text in res["error"]
    assert "没看到页面自己的评论详情请求" in res["error"]
    assert _names(page) == ["pc_finderuserpage"]                        # 没有继续标志就不再翻


def test_post_comment_profile_same_last_buffer_stops_paging(tmp_path):
    # h7 审查 Minor：主页第 2 页返回的 last_buffer 和请求里带的一样（没翻动）就停，不再重复读同一页
    up = [userpage_res(has=False, last="fake_lb_1"), userpage_res(has=False, last="fake_lb_1")]
    page = only(run_page(tmp_path, COMMENT_PAGE + [post_cmd()], comment_pages(pc_finderuserpage=up)))
    (res,) = page["results"]
    assert res["ok"] is False and res["sent"] is False and "读了 2 页已经到底" in res["error"]
    assert _names(page) == ["pc_finderuserpage", "pc_finderuserpage"]


@pytest.mark.parametrize("detail_res,ok", [(ok_res("pc_findergetcommentdetail"), True), (PARAM_ERR, False)])
def test_post_comment_without_username_reads_detail_only(tmp_path, detail_res, ok):
    # 没给博主用户名：照旧只读详情（没有详情模板时退用评论列表的模板）
    pages = comment_pages(pc_findergetcommentdetail=[detail_res])
    page = only(run_page(tmp_path, COMMENT_PAGE + [cmd("post_comment", **{**POST, "username": ""})], pages))
    (res,) = page["results"]
    assert res["ok"] is ok
    assert "pc_finderuserpage" not in _names(page)
    assert _names(page)[0] == "pc_findergetcommentdetail"
    if ok:
        assert page["invokes"][1]["req"]["session_buffer"] == FRESH_SB
    else:
        assert res["sent"] is False and "Request Arguement Error" in res["error"] and "主页" not in res["error"]


def test_fresh_context_stops_reading_after_100_seconds(tmp_path):
    # h10：发评论 Runner 等 240 秒（含 60 秒领取窗口）：找视频（含先读的评论详情）快到 100 秒就不再开始读新的一页。
    # 每次读要 12 秒：详情 12，主页第 k 页读完在 12+12k+(k-1) 秒；第 7 页读完 102 秒，不再读第 8 页
    up = [userpage_res(has=False, last=f"fake_lb_{n}") for n in range(1, 12)]   # 每页翻页标记不同（相同就当到底了）
    pages = comment_pages(pc_findergetcommentdetail=[PARAM_ERR], pc_finderuserpage=up)
    pages["a"]["invoke_ms"] = 12_000
    page = only(run_page(tmp_path, DETAIL_PAGE + [post_cmd()], pages))
    (res,) = page["results"]
    assert res["ok"] is False and res["sent"] is False
    assert "主页读了 7 页没有这条作品" in res["error"] and "100 秒" in res["error"]
    assert _names(page) == ["pc_findergetcommentdetail"] + ["pc_finderuserpage"] * 7
    assert page["invokes"][-1]["at"] - NOW_MS < 100_000


# ---- verify_comment ----

VERIFY = {"object_id": OID, "nonce_id": NONCE, "content": "测试评论 写得真好", "username": BLOGGER}


def verify_cmd(page=None, **params):
    """核对评论：里面有约 3 秒、约 8 秒的等待，用假时钟按顺序拨到点（run_timers），测试不真等。"""
    step = cmd("verify_comment", page=page, **params)
    step["run_timers"] = True
    return step


def verify_pages(list_resp=None, **responses):
    lst = res_from(list_resp) if list_resp is not None else ok_res("pc_findergetcommentlist")
    base = {"pc_findergetcommentdetail": [ok_res("pc_findergetcommentdetail")],
            "pc_finderuserpage": [userpage_res()],
            "pc_findergetcommentlist": [lst]}
    base.update(responses)
    return {"a": {"responses": base}}


def _own(change):
    resp = fx("pc_findergetcommentlist")["resp"]
    mine = resp["comment_info"][1]
    if change == "nested":
        resp["comment_info"][0]["level_two_comment"].append(resp["comment_info"].pop(1))
    else:
        mine.update(change)
    return resp


WX_SELF = "fake_wx_username"            # 样例 pc_finderinit 的 wx_username_for_h5


@pytest.mark.parametrize("change,found", [
    ({}, True),
    # 真机：发出的评论作者是自己的个人微信号（wxid_ 开头），不是视频号用户名
    ({"username": WX_SELF}, True),
    ({"content": "测试评论\n写得真好 "}, True),
    ({"createtime": str(NOW_SEC - 9 * 60)}, True),
    ({"createtime": str(NOW_SEC - 11 * 60)}, False),
    ({"username": OTHER}, False),
    ({"content": "测试评论 写得不好"}, False),
    ("nested", False),
])
def test_verify_comment_matches_own_recent_text(tmp_path, change, found):
    page = only(run_page(tmp_path, COMMENT_PAGE + [verify_cmd(**VERIFY)], verify_pages(_own(change))))
    # 样例评论区只有一页（down_continue_flag=0）：没找到时两遍各读 1 页
    data = {"found": True} if found else {"found": False, "pages": 1}
    assert page["results"][0] == {"id": "verify_comment-1", "ok": True, "data": data}


@pytest.mark.parametrize("sent_at,found", [(NOW_SEC, True), (None, False), (NOW_SEC + 3600, False)])
def test_verify_comment_compares_with_send_time(tmp_path, sent_at, found):
    later = NOW_MS + 3600 * 1000                                         # 核对晚了一小时才跑
    params = {**VERIFY, **({"sent_at": sent_at} if sent_at is not None else {})}
    page = only(run_page(tmp_path, COMMENT_PAGE + [verify_cmd(**params)], verify_pages(), now_ms=later))
    assert page["results"][0]["data"]["found"] is found


def test_wx_username_stays_inside_the_page(tmp_path):
    steps = [page_call("pc_finderinit"), cmd("self"), page_call("pc_findergetcommentlist"),
             verify_cmd(**VERIFY)]
    page = only(run_page(tmp_path, steps, verify_pages(_own({"username": WX_SELF}))))
    assert page["results"][0]["data"] == {"username": SELF, "nickname": "测试自己"}
    assert page["results"][1]["data"] == {"found": True}
    hellos = [b["data"] for b in page["beacons"] if b["kind"] == "hello"]
    assert WX_SELF not in json.dumps(hellos, ensure_ascii=False)        # 个人微信号不报给小助手和平台


def test_verify_comment_request_shape(tmp_path):
    page = only(run_page(tmp_path, DETAIL_PAGE + [verify_cmd(**VERIFY)], verify_pages()))
    assert [i["name"] for i in page["invokes"]] == ["pc_findergetcommentdetail", "pc_findergetcommentlist"]
    lst = page["invokes"][1]
    observed = fx("pc_findergetcommentlist")["req"]
    assert lst["params"] == {"url": "/cgi-bin/micromsg-bin/pc_findergetcommentlist", "cgi_cmdid": 10753}
    assert set(lst["req"]) == set(observed)
    assert {k: v for k, v in lst["req"].items() if k != "finder_basereq"} == {
        "object_id": OID, "object_nonce_id": FRESH_NONCE, "direction": 2, "identity_scene": 2,
        "pc_device_type": 37, "enter_session_id": observed["enter_session_id"]}
    assert lst["req"]["finder_basereq"] == {"scene": 140, "ctx_info": observed["finder_basereq"]["ctx_info"],
                                            "object_base_infos": [{"session_buffer": FRESH_SB}]}


@pytest.mark.parametrize("found,lists", [(True, 1), (False, 2)])
def test_verify_after_post_reuses_fresh_context(tmp_path, found, lists):
    # 主页拿到的上下文也记下来给核对复用；没找到时重读那一遍也用它，不再读主页、详情
    lst = ok_res("pc_findergetcommentlist") if found else res_from(_own({"username": OTHER}))
    pages = comment_pages(pc_findergetcommentlist=[lst])
    steps = COMMENT_PAGE + [cmd("post_comment", **POST), verify_cmd(**VERIFY)]
    page = only(run_page(tmp_path, steps, pages))
    assert page["results"][1]["data"]["found"] is found
    assert [i["name"] for i in page["invokes"]] == [
        "pc_finderuserpage", "pc_findercomment"] + ["pc_findergetcommentlist"] * lists
    assert all(i["req"]["finder_basereq"]["object_base_infos"] == [{"session_buffer": PAGE_SB}]
               for i in page["invokes"][2:])


@pytest.mark.parametrize("before,detail_res,names", [
    (COMMENT_PAGE, None, ["pc_finderuserpage", "pc_findergetcommentlist"]),
    (DETAIL_PAGE, PARAM_ERR, ["pc_findergetcommentdetail", "pc_finderuserpage", "pc_findergetcommentlist"]),
])
def test_verify_comment_uses_profile_context(tmp_path, before, detail_res, names):
    extra = {"pc_findergetcommentdetail": [detail_res]} if detail_res else {}
    page = only(run_page(tmp_path, before + [verify_cmd(**VERIFY)], verify_pages(**extra)))
    assert page["results"][0] == {"id": "verify_comment-1", "ok": True, "data": {"found": True}}
    assert _names(page) == names
    lst = page["invokes"][-1]["req"]
    assert lst["object_nonce_id"] == PAGE_NONCE
    assert lst["finder_basereq"]["object_base_infos"] == [{"session_buffer": PAGE_SB}]
    assert page["invokes"][-2]["req"]["username"] == BLOGGER


# ---- 回读核对：等一下再读、按 last_buffer 翻页、再等一下重读一遍（h8）----

LIST = "pc_findergetcommentlist"
LIST_ERR = res_from(ret=-1, error_msg="测试列表错误")


def list_page(*, own=False, cont=1, last="fake_clb_1", drop_flag=False):
    """评论列表的一页：own=True 时里面有自己刚发的那条；cont/last 是往下翻的标志（真机：down_continue_flag）。"""
    resp = _own({} if own else {"username": OTHER})
    resp["down_continue_flag"], resp["last_buffer"] = cont, last
    if drop_flag:
        del resp["down_continue_flag"]
    return res_from(resp)


def lists(page):
    return [i for i in page["invokes"] if i["name"] == LIST]


def run_verify(tmp_path, list_responses, before=COMMENT_PAGE, **opts):
    pages = verify_pages(**{LIST: list_responses})
    pages["a"].update(opts)
    return only(run_page(tmp_path, before + [verify_cmd(**VERIFY)], pages))


def test_verify_waits_about_3_seconds_before_first_read(tmp_path):
    page = run_verify(tmp_path, [list_page(own=True)])
    assert page["results"][0]["data"] == {"found": True}
    assert page["fired"] == [3000]                                      # 找到了就不再等 8 秒
    up, lst = page["invokes"]
    assert up["name"] == "pc_finderuserpage" and lst["name"] == LIST
    assert lst["at"] - NOW_MS == 3000                                   # 拿到上下文后等约 3 秒才读评论区
    observed = fx(LIST)["req"]
    assert set(lst["req"]) == set(observed)                             # 第一页请求和页面自己的一样，不带 last_buffer


def test_verify_pages_by_last_buffer_until_found(tmp_path):
    page = run_verify(tmp_path, [list_page(last="fake_clb_1"), list_page(last="fake_clb_2"), list_page(own=True)])
    assert page["results"][0]["data"] == {"found": True}
    p1, p2, p3 = lists(page)
    assert "last_buffer" not in p1["req"]
    assert p2["req"]["last_buffer"] == "fake_clb_1" and p3["req"]["last_buffer"] == "fake_clb_2"
    for p in (p2, p3):                                                  # 翻页只多带 last_buffer，别的照第一页
        assert {k: v for k, v in p["req"].items() if k not in ("last_buffer", "finder_basereq")} == \
            {k: v for k, v in p1["req"].items() if k != "finder_basereq"}
        assert p["req"]["finder_basereq"] == p1["req"]["finder_basereq"]
    assert p1["req"]["object_nonce_id"] == PAGE_NONCE                   # 上下文只拿一次，每页都用它
    assert _names(page).count("pc_finderuserpage") == 1
    assert page["fired"] == [3000]


def test_verify_rereads_from_first_page_after_about_8_seconds(tmp_path):
    first_round = [list_page(last=f"fake_clb_{n}") for n in (1, 2, 3)]  # 每页都说还有下一页
    page = run_verify(tmp_path, first_round + [list_page(own=True)])
    assert page["results"][0]["data"] == {"found": True}
    got = lists(page)
    assert len(got) == 4                                                # 第一遍最多 3 页，第四次是重读的第一页
    assert [i["req"].get("last_buffer") for i in got] == [None, "fake_clb_1", "fake_clb_2", None]
    assert page["fired"] == [3000, 8000]
    assert got[3]["at"] - got[2]["at"] == 8000
    assert _names(page).count("pc_finderuserpage") == 1                 # 重读不重新拿上下文


def test_verify_not_found_after_two_rounds_says_how_many_pages(tmp_path):
    up = [list_page(last=f"fake_clb_{n}") for n in (1, 2, 3)] * 2
    page = run_verify(tmp_path, up)
    assert page["results"][0] == {"id": "verify_comment-1", "ok": True, "data": {"found": False, "pages": 3}}
    assert [i["req"].get("last_buffer") for i in lists(page)] == [None, "fake_clb_1", "fake_clb_2"] * 2
    assert page["fired"] == [3000, 8000]
    assert "fake_clb" not in json.dumps(page["results"], ensure_ascii=False)


@pytest.mark.parametrize("why,responses,per_round", [
    ("没有继续标志", [list_page(cont=0)], 1),
    ("继续标志字段不存在", [list_page(drop_flag=True)], 1),
    ("没有 last_buffer", [list_page(last="")], 1),
    ("last_buffer 和上一页相同", [list_page(last="fake_clb_1"), list_page(last="fake_clb_1")], 2),
])
def test_verify_stops_paging_when_list_has_no_next_page(tmp_path, why, responses, per_round):
    page = run_verify(tmp_path, responses)
    assert page["results"][0]["data"] == {"found": False, "pages": per_round}
    assert len(lists(page)) == per_round * 2                            # 两遍，每遍到这里就停
    assert page["fired"] == [3000, 8000]


def test_verify_first_page_error_is_reported_without_reread(tmp_path):
    page = run_verify(tmp_path, [LIST_ERR])
    (res,) = page["results"]
    assert res["ok"] is False and "评论区第 1 页" in res["error"] and "测试列表错误" in res["error"]
    assert "sent" not in res
    assert len(lists(page)) == 1 and page["fired"] == [3000]            # 第一页都读不出来：不再等、不再重读


def test_verify_later_page_error_ends_round_then_rereads(tmp_path):
    page = run_verify(tmp_path, [list_page(), LIST_ERR, list_page(own=True)])
    assert page["results"][0]["data"] == {"found": True}
    assert len(lists(page)) == 3 and page["fired"] == [3000, 8000]


def test_verify_not_found_carries_why_rounds_stopped_early(tmp_path):
    page = run_verify(tmp_path, [list_page(), LIST_ERR, list_page(), LIST_ERR])
    data = page["results"][0]["data"]
    assert data["found"] is False and data["pages"] == 1
    assert "评论区第 2 页" in data["note"] and "重读时评论区第 2 页" in data["note"] and "测试列表错误" in data["note"]
    assert "fake_clb" not in data["note"]


def test_verify_reread_first_page_error_keeps_first_round_pages(tmp_path):
    page = run_verify(tmp_path, [list_page(), list_page(last="fake_clb_2"), list_page(cont=0), LIST_ERR])
    data = page["results"][0]["data"]
    assert data["found"] is False and data["pages"] == 3 and "重读时评论区第 1 页" in data["note"]


def test_verify_skips_reread_when_out_of_time(tmp_path):
    # 每次读要 10 秒：读主页 10 + 等 3 + 三页 30 = 43 秒，再等 8 秒就超过 45 秒，不再重读
    page = run_verify(tmp_path, [list_page(last=f"fake_clb_{n}") for n in (1, 2, 3)], invoke_ms=10_000)
    data = page["results"][0]["data"]
    assert data["found"] is False and data["pages"] == 3 and "45 秒" in data["note"] and "重读" in data["note"]
    assert len(lists(page)) == 3 and page["fired"] == [3000]


def test_verify_stops_paging_when_out_of_time(tmp_path):
    # 每次读要 16 秒：读主页 16 + 等 3 + 两页 32 = 51 秒，第 3 页不再读，也不再重读
    page = run_verify(tmp_path, [list_page(last=f"fake_clb_{n}") for n in (1, 2, 3)], invoke_ms=16_000)
    data = page["results"][0]["data"]
    assert data["found"] is False and data["pages"] == 2 and "45 秒" in data["note"] and "第 3 页" in data["note"]
    assert len(lists(page)) == 2 and page["fired"] == [3000]


def test_verify_context_too_slow_reports_error_without_reading(tmp_path):
    page = run_verify(tmp_path, [list_page(own=True)], invoke_ms=43_000)    # 读主页就用了 43 秒
    (res,) = page["results"]
    assert res["ok"] is False and "45 秒" in res["error"]
    assert lists(page) == [] and page["fired"] == []


def test_poll_reports_window_capabilities(tmp_path):
    # 轮询时带上本窗口能做什么：comment=有评论区上下文；blogger=知道当前打开的博主（含别的窗口共享来的）
    pages = {"home": {"path": "/web/pages/home"}, "profile": {"path": "/web/pages/profile"}}
    steps = [cmd("ping", page="home"), cmd("ping", page="profile"),
             page_call("pc_findergetcommentlist", page="home"), cmd("ping", page="home"),
             page_call("pc_finderuserpage", page="profile"), cmd("ping", page="profile"), cmd("ping", page="home"),
             {"clock": NOW_MS + 31 * 60_000}, cmd("ping", page="home"), cmd("ping", page="profile")]
    out = run_page(tmp_path, steps, pages)
    home, profile = out["pages"]["home"]["polls"], out["pages"]["profile"]["polls"]
    assert home[0] == [] and profile[0] == []
    assert home[1] == ["comment"]
    assert profile[1] == ["blogger"] and sorted(home[2]) == ["blogger", "comment"]
    assert home[3] == ["comment"] and profile[2] == []                  # 博主记录过了 30 分钟就不再报


def test_unknown_command_says_not_sent(tmp_path):
    res = only(run_page(tmp_path, [cmd("frobnicate")]))["results"][0]
    assert res == {"id": "frobnicate-1", "ok": False, "error": "不支持的命令：frobnicate", "sent": False}


# ---- 和 Python 一侧的约定：页面原样结果经真 PageBridge 交给 Runner ----

class Client:
    def __init__(self, task):
        self.tasks, self.reports = [task], []

    def next(self):
        return self.tasks.pop(0) if self.tasks else {"kind": "idle", "wait": 60}

    def report_comment(self, comment_id, outcome, detail=""):
        self.reports.append(("comment", outcome, detail))

    def report_scan(self, **kw):
        self.reports.append(("scan", kw))

    def report_search(self, search_id, accounts, error=""):
        self.reports.append(("search", accounts, error))


async def drive(tmp_path, task, page_results):
    """Runner + 真 PageBridge；页面一侧按 action 回放 inject.js 在 node 里给出的结果。"""
    bridge, client = PageBridge(), Client(task)
    runner = Runner(client, bridge, LocalGuard(tmp_path / "sent.json", lambda: 1e6), clock=lambda: 1e6,
                    detect=lambda: {"running": True, "version": "4.1.13.65"})

    async def page():
        while True:
            c = bridge.poll({"comment", "blogger"})
            if c["action"] != "noop":
                bridge.deliver({**page_results[c["action"]], "id": c["id"]})
            await asyncio.sleep(0.001)

    t = asyncio.create_task(page())
    try:
        await runner.step()
    finally:
        t.cancel()
    return client.reports


COMMENT_TASK = {"kind": "comment", "comment_id": 7, "content": "测试评论 写得真好",
                "video": {"object_id": OID, "nonce_id": NONCE}, "blogger": {"username": BLOGGER}}


@pytest.mark.parametrize("comment_res,outcome", [
    (ok_res("pc_findercomment_ok"), "sent"),
    (res_from(REJECTED["resp"]), "failed"),
    (res_from(err_msg="h5ExtTransfer:fail resp algo error"), "unknown"),
    (res_from({"BaseResponse": {"Ret": -1, "ErrMsg": {"String": "评论太频繁"}}}), "risk"),
])
async def test_page_results_drive_runner_outcomes(tmp_path, comment_res, outcome):
    pages = comment_pages(pc_findercomment=[comment_res],
                          pc_findergetcommentlist=[ok_res("pc_findergetcommentlist")])
    post = {**POST, "content": COMMENT_TASK["content"]}
    page = only(run_page(tmp_path, COMMENT_PAGE + [cmd("post_comment", **post), verify_cmd(**VERIFY)],
                         pages))
    results = {r["id"].split("-")[0]: r for r in page["results"]}
    if "verify_comment" not in results:
        results["verify_comment"] = {"ok": True, "data": {"found": False}}
    reports = await drive(tmp_path, COMMENT_TASK, results)
    assert reports[0][:2] == ("comment", outcome)


@pytest.mark.parametrize("list_responses,detail", [
    ([list_page(last=f"fake_clb_{n}") for n in (1, 2, 3)], "评论区前 3 页没读到"),
    ([LIST_ERR], "核对出错：评论区第 1 页读取出错"),
])
async def test_verify_results_become_runner_detail(tmp_path, list_responses, detail):
    # 页面原样结果经真 PageBridge 交给 Runner：没找到、出错报给平台的说明不一样
    pages = comment_pages(pc_findergetcommentlist=list_responses)
    post = {**POST, "content": COMMENT_TASK["content"]}
    page = only(run_page(tmp_path, COMMENT_PAGE + [cmd("post_comment", **post), verify_cmd(**VERIFY)], pages))
    results = {r["id"].split("-")[0]: r for r in page["results"]}
    reports = await drive(tmp_path, COMMENT_TASK, results)
    assert reports[0][:2] == ("comment", "sent_unverified")
    assert reports[0][2].startswith(detail)
    assert "fake_clb" not in reports[0][2] and PAGE_SB not in reports[0][2]


async def test_scan_with_max_videos_reports_reached_end(tmp_path):
    page = run_scan(tmp_path, [scan_page(1), scan_page(2, cont=0)], max_videos=35)
    results = {r["id"].split("-")[0]: r for r in page["results"]}
    scan = await drive(tmp_path, {"kind": "scan", "blogger_id": 3, "username": BLOGGER, "max_videos": 35}, results)
    kw = scan[0][1]
    assert kw["ok"] is True and kw["reached_end"] is True
    assert [v["object_id"] for v in kw["videos"]] == scan_ids(1) + scan_ids(2)


@pytest.mark.parametrize("errmsg,risk", [("系统繁忙，请稍后再试", False), ("操作太频繁，请稍后再试", True)])
async def test_scan_later_page_error_end_to_end(tmp_path, errmsg, risk):
    bad = res_from({"BaseResponse": {"Ret": -1, "ErrMsg": {"String": errmsg}}})
    page = run_scan(tmp_path, [scan_page(1), bad], max_videos=1000)
    results = {r["id"].split("-")[0]: r for r in page["results"]}
    kw = (await drive(tmp_path, {"kind": "scan", "blogger_id": 3, "username": BLOGGER, "max_videos": 1000}, results))[0][1]
    if risk:                                                            # 像风控：照旧整次报风控，前面读到的不报
        assert kw["ok"] is False and kw["risk"] is True and errmsg in kw["error"] and kw["videos"] == []
    else:                                                               # 偶发出错：先报第 1 页的，不算翻到底
        assert kw["ok"] is True and kw["reached_end"] is False
        assert [v["object_id"] for v in kw["videos"]] == scan_ids(1)


async def test_scan_and_search_results_fit_runner(tmp_path):
    pages = {"a": {"path": "/web/pages/profile", "responses": {"pc_finderuserpage": [ok_res("pc_finderuserpage")]}}}
    page = only(run_page(tmp_path, [page_call("pc_finderinit"), page_call("pc_finderuserpage"),
                                    cmd("user_videos", username=BLOGGER), cmd("search", query="")], pages))
    results = {r["id"].split("-")[0]: r for r in page["results"]}
    scan = await drive(tmp_path, {"kind": "scan", "blogger_id": 3, "username": BLOGGER}, results)
    assert scan[0][1]["ok"] is True and scan[0][1]["videos"] == results["user_videos"]["data"]["videos"]
    assert len(scan[0][1]["videos"]) == 3
    search = await drive(tmp_path, {"kind": "search", "search_id": "s1", "query": ""}, results)
    assert search[0] == ("search", [{"username": BLOGGER, "nickname": "测试博主"}], "")


# ---- hot_comments / post_media（读懂视频再评论）----

HOT = {"object_id": OID, "nonce_id": NONCE}
URL, TOKEN, KEY = "https://finder.video.qq.com/fake/video.mp4?encfilekey=fakeenc", "&token=faketoken&idx=1", "1234567890"


def _comment(i, likes, content=None, **extra):
    c = {"username": f"fake_user_{i}@finder", "nickname": f"假昵称{i}", "content": content if content is not None else f"评论{i}",
         "comment_id": str(15000000000000000100 + i), "reply_comment_id": "0", "level_two_comment": [],
         "createtime": "1794440000", "like_count": likes,
         "author_contact": {"username": f"fake_user_{i}@finder", "nickname": f"假昵称{i}"}}
    c.update(extra)
    return c


def _hot_run(tmp_path, comments):
    resp = fx("pc_findergetcommentlist")["resp"]
    resp["comment_info"] = comments
    steps = COMMENT_PAGE + [cmd("hot_comments", **HOT)]
    return only(run_page(tmp_path, steps, verify_pages(resp)))


def test_hot_comments_top20_by_likes_text_only(tmp_path):
    comments = [_comment(i, i if i % 2 else 100 + i, content="很长 " * 60 if i == 24 else None) for i in range(25)]
    comments[3]["like_count"] = "7"                                      # 点赞数是字符串时也要转成数字
    page = _hot_run(tmp_path, comments)
    got = page["results"][0]["data"]["comments"]
    assert page["results"][0]["ok"] is True and len(got) == 20
    assert all(set(c) == {"content", "like_count"} for c in got)
    likes = [c["like_count"] for c in got]
    assert likes == sorted(likes, reverse=True) and all(isinstance(n, int) for n in likes)
    assert all(len(c["content"]) <= 100 for c in got)
    dump = json.dumps(page["results"][0]["data"]["comments"], ensure_ascii=False)
    assert "fake_user" not in dump and "假昵称" not in dump
    assert [i["name"] for i in page["invokes"]] == ["pc_findergetcommentdetail", "pc_findergetcommentlist"]
    assert page["invokes"][1]["req"]["object_id"] == OID


def test_hot_comments_squashes_whitespace_and_cuts_at_100(tmp_path):
    """m5：连续空白压成一个空格、去掉首尾空白，不全删（英文、数字之间不连在一起）。"""
    page = _hot_run(tmp_path, [_comment(1, 5, content="甲 乙\n丙\t丁"), _comment(2, 9, content="字" * 150),
                               _comment(3, 7, content="  so   good \n 10\t\t分 ")])
    got = page["results"][0]["data"]["comments"]
    assert got == [{"content": "字" * 100, "like_count": 9}, {"content": "so good 10 分", "like_count": 7},
                   {"content": "甲 乙 丙 丁", "like_count": 5}]


def test_hot_comments_skips_level_two_and_empty(tmp_path):
    reply = _comment(2, 99, reply_comment_id="15000000000000000101")     # 顶层列表里混进回复：不算一级
    nested = _comment(3, 50)
    top = _comment(1, 5, level_two_comment=[nested])                     # 嵌套回复不展开
    page = _hot_run(tmp_path, [top, reply, _comment(4, 80, content=" \n "), _comment(5, 1, content=""), _comment(6, 2)])
    got = page["results"][0]["data"]["comments"]
    assert got == [{"content": "评论1", "like_count": 5}, {"content": "评论6", "like_count": 2}]


def test_hot_comments_empty_list_is_ok(tmp_path):
    page = _hot_run(tmp_path, [])
    assert page["results"][0] == {"id": "hot_comments-1", "ok": True, "data": {"comments": [], "candidates": []}}


SELF_USER = "v2_fake_self@finder"       # 样例 pc_finderinit 的视频号身份


def _cands(page):
    return page["results"][0]["data"]["candidates"]


def test_reply_candidates_fields_sorted_and_hot_comments_stay_anonymous(tmp_path):
    page = _hot_run(tmp_path, [_comment(1, 5), _comment(2, 9), _comment(3, 5, content="  同赞  \n后到 ")])
    assert _cands(page) == [
        {"comment_id": str(15000000000000000102), "nickname": "假昵称2", "content": "评论2", "like_count": 9},
        {"comment_id": str(15000000000000000101), "nickname": "假昵称1", "content": "评论1", "like_count": 5},
        {"comment_id": str(15000000000000000103), "nickname": "假昵称3", "content": "同赞 后到", "like_count": 5}]
    assert all(set(c) == {"content", "like_count"} for c in page["results"][0]["data"]["comments"])
    assert "fake_user" not in json.dumps(page["results"][0]["data"]["comments"], ensure_ascii=False)
    assert "假昵称" not in json.dumps(page["results"][0]["data"]["comments"], ensure_ascii=False)


def test_reply_candidates_exclude_own_both_identities_and_level_two(tmp_path):
    comments = [_comment(1, 50, username=SELF_USER), _comment(2, 40, username=WX_SELF), _comment(3, 30),
                _comment(4, 20, reply_comment_id="15000000000000000101"), _comment(5, 10, content=" "),
                _comment(6, 5, level_two_comment=[_comment(7, 99)]), _comment(8, 3, comment_id="")]
    got = _cands(_hot_run(tmp_path, comments))
    assert [c["content"] for c in got] == ["评论3", "评论6"]            # 自己两种身份、二级评论、空内容、没编号的都不要


def test_reply_candidates_at_most_10(tmp_path):
    got = _cands(_hot_run(tmp_path, [_comment(i, 100 - i) for i in range(15)]))
    assert [c["content"] for c in got] == [f"评论{i}" for i in range(10)]


# ---- h12：带 reply_want 就多读几页评论凑回复候选 ----

def _list_page(n, *, per=25, cont=1, base_likes=None, last=None):
    """评论区第 n 页：每页 per 条一级评论，编号、昵称按页往后排；点赞默认「页号越大越高」，方便看出跨页排序。"""
    resp = fx("pc_findergetcommentlist")["resp"]
    likes = n * 1000 if base_likes is None else base_likes
    resp["comment_info"] = [_comment(n * 100 + k, likes + per - k) for k in range(per)]
    resp["down_continue_flag"], resp["last_buffer"] = cont, last if last is not None else f"fake_clb_{n}"
    return res_from(resp)


def _reads(page):
    return [i for i in page["invokes"] if i["name"] == "pc_findergetcommentlist"]


def _multi_run(tmp_path, responses, *, invoke_ms=0, before=(), **params):
    pages = verify_pages(responses[0])
    pages["a"]["responses"]["pc_findergetcommentlist"] = responses
    if invoke_ms:
        pages["a"]["invoke_ms"] = invoke_ms
    step = cmd("hot_comments", **HOT, **params)
    step["run_timers"] = True                                           # 两页之间停 2–4 秒：假时钟拨过去，不真等
    return only(run_page(tmp_path, COMMENT_PAGE + list(before) + [step], pages))


def test_reply_want_reads_more_pages_until_enough(tmp_path):
    page = _multi_run(tmp_path, [_list_page(n) for n in (1, 2, 3)], reply_want=15)
    data = page["results"][0]["data"]
    reads = _reads(page)
    assert len(reads) == 2                                              # 要 2 × 15 = 30 个：第 1 页 25 个不够，第 2 页够了
    assert "last_buffer" not in reads[0]["req"] and reads[1]["req"]["last_buffer"] == "fake_clb_1"
    cands = data["candidates"]
    assert len(cands) == 30
    likes = [c["like_count"] for c in cands]
    assert likes == sorted(likes, reverse=True) and likes[0] > 2000     # 第 2 页的赞更高，排在前面
    assert len({c["comment_id"] for c in cands}) == 30
    assert all(set(c) == {"comment_id", "nickname", "content", "like_count"} for c in cands)
    # 热评只来自第一页：20 条，赞都是第 1 页的
    assert len(data["comments"]) == 20 and all(1000 <= c["like_count"] < 2000 for c in data["comments"])


def test_reply_want_second_request_is_first_plus_last_buffer(tmp_path):
    page = _multi_run(tmp_path, [_list_page(n) for n in (1, 2)], reply_want=15)
    r1, r2 = (r["req"] for r in _reads(page))
    assert r2.pop("last_buffer") == "fake_clb_1"
    assert r2["finder_basereq"] == r1["finder_basereq"] and r2 == r1
    assert _reads(page)[1]["params"] == _reads(page)[0]["params"]


def test_reply_want_stops_at_last_page(tmp_path):
    p2 = _list_page(2, cont=0)
    p2_resp = json.loads(p2["jsapi_resp"]["resp_json"])
    p2_resp["comment_info"][0]["comment_id"] = str(15000000000000000100 + 100)          # 和第 1 页第 1 条同编号：去重
    p2_resp["comment_info"][0]["like_count"] = 5
    p2 = res_from(p2_resp)
    page = _multi_run(tmp_path, [_list_page(1), p2, _list_page(3)], reply_want=100)
    assert len(_reads(page)) == 2
    ids = [c["comment_id"] for c in page["results"][0]["data"]["candidates"]]
    assert len(ids) == 49 and len(set(ids)) == 49                       # 两页合起来 50 条，重复的那条只算一次


def test_reply_want_stops_at_20_pages(tmp_path):
    page = _multi_run(tmp_path, [_list_page(n) for n in range(1, 26)], reply_want=1000)
    assert len(_reads(page)) == 20
    assert len(page["results"][0]["data"]["candidates"]) == 500


def test_reply_want_waits_between_pages(tmp_path):
    page = _multi_run(tmp_path, [_list_page(n, cont=int(n < 5)) for n in range(1, 6)], reply_want=1000)
    reads = _reads(page)
    assert len(reads) == 5 and len(page["fired"]) == 4
    assert all(2000 <= ms <= 4000 for ms in page["fired"])
    assert [b["at"] - a["at"] for a, b in zip(reads, reads[1:])] == page["fired"]


def test_reply_want_stops_before_deadline(tmp_path):
    # deadline_ms 是绝对截止时间（和页面的 Date.now() 比）。每次页面调用 1 秒（含先读的评论详情），截止在 NOW + 26 秒：
    # 第 1 页读完在 2 秒，2 + 4（最长停顿）+ 20（一次读接口最长）= 26 不超过截止，可以再读；停 2–4 秒、第 2 页读完在
    # 5–7 秒，再加 24 秒必定超过 26 秒：只读 2 页，返回已经读到的候选，不报错
    pages = [_list_page(n) for n in range(1, 8)]
    page = _multi_run(tmp_path, pages, reply_want=1000, deadline_ms=NOW_MS + 26_000, invoke_ms=1000)
    assert page["results"][0]["ok"] is True and len(_reads(page)) == 2
    assert len(page["results"][0]["data"]["candidates"]) == 50


def test_reply_want_near_deadline_reads_only_first_page(tmp_path):
    # 截止很近（第 1 页读完时再翻一页最坏要 24 秒，会超）：只读第一页就返回，热评和第一页的候选都在
    pages = [_list_page(n) for n in range(1, 8)]
    page = _multi_run(tmp_path, pages, reply_want=1000, deadline_ms=NOW_MS + 25_000, invoke_ms=1000)
    data = page["results"][0]["data"]
    assert page["results"][0]["ok"] is True and len(_reads(page)) == 1 and page["fired"] == []
    assert len(data["candidates"]) == 25 and len(data["comments"]) == 20
    page = _multi_run(tmp_path, pages, reply_want=1000, deadline_ms=0)                 # 早就过了
    assert len(_reads(page)) == 1 and len(page["results"][0]["data"]["candidates"]) == 25


def test_reply_want_deadline_counts_time_before_page_got_command(tmp_path):
    # 截止时间是绝对的：页面收到命令前已经过去的时间（等评论区窗口来领）也算在内，不从页面收到命令才开始算。
    # 时钟先拨到 NOW + 60 秒再收到命令、截止在 NOW + 85 秒：第 1 页读完在 62 秒，62 + 24 > 85，不再翻页
    pages = [_list_page(n) for n in range(1, 8)]
    page = _multi_run(tmp_path, pages, reply_want=1000, deadline_ms=NOW_MS + 85_000, invoke_ms=1000,
                      before=[{"clock": NOW_MS + 60_000}])
    assert page["results"][0]["ok"] is True and len(_reads(page)) == 1


def test_reply_want_roomy_deadline_keeps_paging(tmp_path):
    # 截止宽裕：照常翻到最后一页（第 7 页 down_continue_flag=0）
    pages = [_list_page(n, cont=int(n < 7)) for n in range(1, 8)]
    page = _multi_run(tmp_path, pages, reply_want=1000, deadline_ms=NOW_MS + 10 * 60_000, invoke_ms=1000)
    assert len(_reads(page)) == 7 and len(page["results"][0]["data"]["candidates"]) == 175


def test_reply_want_ignores_old_budget_ms(tmp_path):
    # 旧的相对预算 budget_ms 不再认：只看 deadline_ms
    page = _multi_run(tmp_path, [_list_page(n, cont=int(n < 3)) for n in (1, 2, 3)], reply_want=1000, budget_ms=0)
    assert len(_reads(page)) == 3                                       # 读到第 3 页（最后一页）才停


def test_reply_want_page_error_keeps_what_was_read(tmp_path):
    bad = res_from(err_msg="H5ExtTransfer:fail", ret=-2, error_msg="Request Arguement Error")
    page = _multi_run(tmp_path, [_list_page(1), _list_page(2), bad], reply_want=1000)
    assert page["results"][0]["ok"] is True and len(_reads(page)) == 3
    assert len(page["results"][0]["data"]["candidates"]) == 50 and len(page["results"][0]["data"]["comments"]) == 20


def test_reply_want_stops_when_last_buffer_does_not_move(tmp_path):
    page = _multi_run(tmp_path, [_list_page(1, last="same"), _list_page(2, last="same"), _list_page(3)], reply_want=1000)
    assert len(_reads(page)) == 2                                       # 第 2 页返回的 last_buffer 和请求带的相同：停


def test_reply_want_excludes_own_and_nested_on_later_pages(tmp_path):
    p2 = json.loads(_list_page(2, per=3)["jsapi_resp"]["resp_json"])
    p2["comment_info"][0]["username"] = SELF_USER
    p2["comment_info"][1]["reply_comment_id"] = "15000000000000000101"
    p2["comment_info"][2]["level_two_comment"] = [_comment(999, 999)]
    page = _multi_run(tmp_path, [_list_page(1, per=2), res_from(p2)], reply_want=100)
    names = [c["content"] for c in page["results"][0]["data"]["candidates"]]
    assert names == ["评论202", "评论100", "评论101"]                  # 嵌套回复不展开；自己的、二级的不要
    assert "评论200" not in names and "评论201" not in names and "评论999" not in names


@pytest.mark.parametrize("want", [None, 0, -1, "3", 2.5, True])
@pytest.mark.parametrize("deadline", [None, 0, NOW_MS + 10 * 60_000])
def test_no_reply_want_is_h11_identical(tmp_path, want, deadline):
    extra = {} if want is None else {"reply_want": want}
    if deadline is not None:                                            # 没带 reply_want 时 deadline_ms 给了也不看
        extra["deadline_ms"] = deadline
    page = _multi_run(tmp_path, [_list_page(n) for n in (1, 2, 3)], **extra)
    assert len(_reads(page)) == 1 and page["fired"] == []
    assert len(page["results"][0]["data"]["candidates"]) == 10 and len(page["results"][0]["data"]["comments"]) == 20


def test_hot_comments_requires_ids(tmp_path):
    page = only(run_page(tmp_path, COMMENT_PAGE + [cmd("hot_comments", object_id="", nonce_id="")]))
    assert page["results"][0]["ok"] is False and "缺少视频编号" in page["results"][0]["error"]
    assert page["invokes"] == []


@pytest.mark.parametrize("before,detail_res,names", [
    (COMMENT_PAGE, None, ["pc_finderuserpage", "pc_findergetcommentlist"]),
    (DETAIL_PAGE, PARAM_ERR, ["pc_findergetcommentdetail", "pc_finderuserpage", "pc_findergetcommentlist"]),
])
def test_hot_comments_with_username_uses_profile_context(tmp_path, before, detail_res, names):
    # h6 真机：只有评论列表模板时热评全读不出；给了博主用户名就从主页拿上下文
    resp = fx("pc_findergetcommentlist")["resp"]
    resp["comment_info"] = [_comment(1, 5), _comment(2, 9)]
    extra = {"pc_findergetcommentdetail": [detail_res]} if detail_res else {}
    page = only(run_page(tmp_path, before + [cmd("hot_comments", **HOT, username=BLOGGER)], verify_pages(resp, **extra)))
    data = page["results"][0]["data"]
    assert page["results"][0]["ok"] is True and data["comments"] == [
        {"content": "评论2", "like_count": 9}, {"content": "评论1", "like_count": 5}]
    assert [c["content"] for c in data["candidates"]] == ["评论2", "评论1"]
    assert _names(page) == names
    lst = page["invokes"][-1]["req"]
    assert lst["object_nonce_id"] == PAGE_NONCE
    assert lst["finder_basereq"]["object_base_infos"] == [{"session_buffer": PAGE_SB}]


def test_hot_comments_reports_both_reasons(tmp_path):
    pages = verify_pages(pc_finderuserpage=[userpage_res(has=False, cont=0)])
    page = only(run_page(tmp_path, COMMENT_PAGE + [cmd("hot_comments", **HOT, username=BLOGGER)], pages))
    res = page["results"][0]
    assert res["ok"] is False and "评论详情" in res["error"] and "没有这条作品" in res["error"]
    assert "pc_findergetcommentlist" not in _names(page)


def video_obj(**changes):
    spec = [{"file_format": "xWT111", "bit_rate": 1500, "width": 1080, "height": 1920, "duration_ms": 30000, "file_size": 0},
            {"file_format": "xWT98", "bit_rate": 400, "width": 540, "height": 960, "duration_ms": 30000, "file_size": 0}]
    m = {"media_type": 4, "url": URL, "url_token": TOKEN, "decode_key": KEY, "video_play_len": 30, "file_size": 5000000,
         "cover_url": "https://finder.video.qq.com/fake/cover.jpg", "spec": spec}
    m.update(changes)
    return {"description": "测试视频描述一", "media_type": 4, "media": [m],
            "img_feed_bgm_info": {"name": "视频也带的歌", "artist": "歌手"}}


def image_obj(n=3, **desc):
    media = [{"url": f"https://finder.video.qq.com/fake/img{i}.jpg?token=t{i}",
              "thumb_url": f"https://finder.video.qq.com/fake/th{i}.jpg", "width": 1080 + i, "height": 1440} for i in range(n)]
    d = {"description": "测试图片作品", "media_type": 2, "media": media,
         "img_feed_bgm_info": {"name": "夜曲", "artist": "周杰伦"}}
    d.update(desc)
    return d


def media_run(tmp_path, desc, where="detail", params=None, before=DETAIL_PAGE):
    """默认本窗口看到过页面自己的详情请求（DETAIL_PAGE）；before=COMMENT_PAGE 是只看到评论列表请求的窗口。"""
    detail = fx("pc_findergetcommentdetail")["resp"]
    userpage = fx("pc_finderuserpage")["resp"]
    if where == "detail":
        detail["object"]["object_desc"] = desc
    else:
        userpage["object"][1]["object_desc"] = desc
    responses = {"pc_findergetcommentdetail": [res_from(detail)], "pc_finderuserpage": [res_from(userpage)]}
    steps = before + [cmd("post_media", **(params or {"object_id": OID, "nonce_id": NONCE, "username": BLOGGER}))]
    return only(run_page(tmp_path, steps, {"a": {"responses": responses}}))


def test_post_media_maps_video_fields(tmp_path):
    page = media_run(tmp_path, video_obj())
    assert page["results"][0] == {"id": "post_media-1", "ok": True, "data": {"kind": "video", "media": {
        "url": URL + TOKEN, "decode_key": KEY, "duration": 30, "size": 5000000,
        "specs": [{"file_format": "xWT111", "bit_rate": 1500, "width": 1080, "height": 1920},
                  {"file_format": "xWT98", "bit_rate": 400, "width": 540, "height": 960}],
        "cover_url": "https://finder.video.qq.com/fake/cover.jpg"}}}
    assert isinstance(page["results"][0]["data"]["media"]["decode_key"], str)
    assert [i["name"] for i in page["invokes"]] == ["pc_findergetcommentdetail"]      # 详情里有就不读主页


def test_post_media_maps_image_post(tmp_path):
    page = media_run(tmp_path, image_obj())
    data = page["results"][0]["data"]
    assert data["kind"] == "images" and data["music"] == {"name": "夜曲", "artist": "周杰伦"}
    assert [im["url"] for im in data["images"]] == [f"https://finder.video.qq.com/fake/img{i}.jpg?token=t{i}" for i in range(3)]
    assert data["images"][1] == {"url": "https://finder.video.qq.com/fake/img1.jpg?token=t1", "width": 1081, "height": 1440}
    assert data["cover_url"] == "https://finder.video.qq.com/fake/th0.jpg"
    assert set(data) == {"kind", "images", "music", "cover_url"}


def test_post_media_image_post_music_fallbacks_and_cover(tmp_path):
    d = image_obj(img_feed_bgm_info={}, follow_post_info={"music_info": {"name": "跟拍歌", "artist": "某人"}})
    del d["media"][0]["thumb_url"]
    data = media_run(tmp_path, d)["results"][0]["data"]
    assert data["music"] == {"name": "跟拍歌", "artist": "某人"} and data["cover_url"] == d["media"][0]["url"]
    data = media_run(tmp_path, image_obj(img_feed_bgm_info={"name": "", "artist": ""}))["results"][0]["data"]
    assert data["music"] is None


def test_post_media_returns_all_images_over_16(tmp_path):
    d = image_obj(20)
    d["media"][4]["url"] = ""                                            # 没有 url 的那张跳过
    data = media_run(tmp_path, d)["results"][0]["data"]
    assert len(data["images"]) == 19


def test_post_media_image_post_without_any_url_rejects(tmp_path):
    d = image_obj(2)
    for m in d["media"]:
        m["url"] = ""
    res = media_run(tmp_path, d)["results"][0]
    assert res["ok"] is False and "图片" in res["error"]


def test_post_media_type_comes_from_media_type_not_bgm(tmp_path):
    data = media_run(tmp_path, video_obj())["results"][0]["data"]        # 视频作品也带 img_feed_bgm_info
    assert data["kind"] == "video"


def test_post_media_falls_back_to_first_page_of_profile(tmp_path):
    page = media_run(tmp_path, video_obj(), where="userpage")
    assert page["results"][0]["ok"] is True and page["results"][0]["data"]["media"]["url"] == URL + TOKEN
    assert [i["name"] for i in page["invokes"]] == ["pc_findergetcommentdetail", "pc_finderuserpage"]
    req = page["invokes"][1]["req"]
    assert req["username"] == BLOGGER and req["finder_username"] == SELF and req["object_id"] == "0"


@pytest.mark.parametrize("params,where,names", [
    # 给了博主：没有详情模板就不发注定失败的详情请求，直接读主页
    ({"object_id": OID, "nonce_id": NONCE, "username": BLOGGER}, "userpage", ["pc_finderuserpage"]),
    # 没给博主：照旧读详情（退用评论列表模板）
    ({"object_id": OID, "nonce_id": NONCE}, "detail", ["pc_findergetcommentdetail"]),
])
def test_post_media_without_detail_template_skips_detail(tmp_path, params, where, names):
    page = media_run(tmp_path, video_obj(), where=where, params=params, before=COMMENT_PAGE)
    assert page["results"][0]["ok"] is True and page["results"][0]["data"]["media"]["url"] == URL + TOKEN
    assert _names(page) == names


def test_post_media_rejects_when_nowhere_to_find(tmp_path):
    page = media_run(tmp_path, {"description": "x", "media_type": 4, "media": []}, where="detail")
    res = page["results"][0]
    assert res["ok"] is False and "拿不到作品媒体信息" in res["error"]
    page = media_run(tmp_path, video_obj(), where="userpage", params={"object_id": OID, "nonce_id": NONCE})  # 没给博主
    assert page["results"][0]["ok"] is False and "拿不到作品媒体信息" in page["results"][0]["error"]


@pytest.mark.parametrize("missing", ["decode_key", "url", "url_token"])
def test_post_media_rejects_when_key_missing(tmp_path, missing):
    page = media_run(tmp_path, video_obj(**{missing: ""}))
    res = page["results"][0]
    assert res["ok"] is False and missing in res["error"]
    assert URL not in res["error"] and KEY not in res["error"] and TOKEN not in res["error"]


def test_post_media_secrets_only_in_result(tmp_path):
    page = media_run(tmp_path, video_obj())
    assert KEY not in json.dumps(page["beacons"], ensure_ascii=False)
    assert "faketoken" not in json.dumps(page["beacons"], ensure_ascii=False)
    for inv in page["invokes"]:
        assert KEY not in json.dumps(inv, ensure_ascii=False)


# ---- h10：博主主页缓存；找视频不再限 3 页（最多 70 页、100 秒），给了发布时间从缓存里最近的一页开始 ----

PER = 15                                    # 真机主页每页约 15 条
TOP_SEC = NOW_SEC - 3600                    # 虚拟主页最新一条的发布时间；往后每条早 10 分钟
GONE = "16999999999999999999"               # 主页上没有的作品


def vid(n, i):
    return f"16000{n:05d}{i:05d}00000"     # 虚拟主页第 n 页第 i 条的作品编号


def vpub(n, i, per=PER):
    return TOP_SEC - ((n - 1) * per + i) * 600


def vbuf(n):
    """请求第 n 页要带的 last_buffer：第 1 页是空，第 n 页是第 n-1 页返回的。"""
    return "" if n == 1 else f"fake_ulb_{n - 1}"


def vpage(n, *, last=False, per=PER, media=None, drop=(), sticky=False, patch=None, no_author=False):
    """虚拟博主主页第 n 页：per 条按发布时间新→旧；media={(n, i): object_desc} 给某条带上媒体信息；
    drop 里的 (n, i) 这条不在主页上（例如已删除）；sticky=True 时这一页最前面多一条很早发布的置顶作品（同真机样例）；
    patch={(n, i): {字段: 值}} 改某条的字段；no_author=True 时作品不带 username（哪个博主的缓存都能记）。"""
    resp = fx(UP)["resp"]
    tpl, pin = resp["object"][1], resp["object"][0]
    objs = [json.loads(json.dumps(pin))] if sticky else []
    for i in range(per):
        if (n, i) in drop:
            continue
        o = json.loads(json.dumps(tpl))
        o.update({"id": vid(n, i), "object_nonce_id": f"fake_nonce_{n}_{i}", "session_buffer": f"fake_sb_{n}_{i}",
                  "createtime": vpub(n, i, per)})
        if media and (n, i) in media:
            o["object_desc"] = media[(n, i)]
        o.update((patch or {}).get((n, i), {}))
        if no_author:
            del o["username"]
        objs.append(o)
    resp["object"] = objs
    resp["continue_flag"], resp["last_buffer"] = (0 if last else 1), f"fake_ulb_{n}"
    return res_from(resp)


def vprofile(pages, *, sticky=False, **kw):
    """虚拟博主主页，共 pages 页：按请求带的 last_buffer 回对应的那一页（harness 的 keyed）。"""
    return {vbuf(n): vpage(n, last=n == pages, sticky=sticky and n == 1, **kw) for n in range(1, pages + 1)}


def step_of(action, sid, *, pub=None, **params):
    step = {"cmd": {"id": f"{action}-{sid}", "action": action, **params}, "run_timers": True}
    if pub is not None:
        step["cmd"]["published_at"] = pub
    return step


def post_v(n, i, sid=1, *, with_pub=False, username=BLOGGER):
    return step_of("post_comment", sid, pub=vpub(n, i) if with_pub else None, object_id=vid(n, i),
                   nonce_id="fake_task_nonce", content="测试评论", username=username)


def post_gone(sid=1, pub=None):
    return step_of("post_comment", sid, pub=pub, object_id=GONE, nonce_id="fake_task_nonce", content="测试评论",
                   username=BLOGGER)


def run_find(tmp_path, steps, keyed, before=COMMENT_PAGE, **opts):
    pages = comment_pages(pc_findergetcommentlist=[ok_res("pc_findergetcommentlist")])
    pages["a"]["keyed"] = {UP: keyed}
    pages["a"].update(opts)
    return only(run_page(tmp_path, before + steps, pages))


def ups(invokes):
    return [i["req"]["last_buffer"] for i in invokes if i["name"] == UP]


def per_command(page):
    """按发出的评论把主页请求分组：每组是这一条评论之前读的主页（带的 last_buffer）。"""
    groups, cur = [], []
    for i in page["invokes"]:
        if i["name"] == UP:
            cur.append(i["req"]["last_buffer"])
        elif i["name"] == "pc_findercomment":
            groups.append(cur)
            cur = []
    return groups + ([cur] if cur else [])


def sent_ctx(page, k=-1):
    req = [i for i in page["invokes"] if i["name"] == "pc_findercomment"][k]["req"]
    return req["object_nonce_id"], req["session_buffer"]


@pytest.mark.parametrize("with_pub", [False, True])
def test_h10_finds_video_on_page_18_from_empty_cache(tmp_path, with_pub):
    page = run_find(tmp_path, [post_v(18, 4, with_pub=with_pub)], vprofile(30))
    assert page["results"][0]["ok"] is True
    assert ups(page["invokes"]) == [vbuf(n) for n in range(1, 19)]      # 缓存是空的：从第 1 页翻到第 18 页
    assert sent_ctx(page) == ("fake_nonce_18_4", "fake_sb_18_4")
    reads = [i for i in page["invokes"] if i["name"] == UP]
    assert page["fired"] == [1000] * 17                                  # 两页之间停约 1 秒（假时钟）
    assert all(b["at"] - a["at"] == 1000 for a, b in zip(reads, reads[1:]))


@pytest.mark.parametrize("target,minutes,bufs", [
    ((19, 3), 0, ["fake_ulb_18"]),    # 比缓存里最深的第 18 页都旧：从第 18 页返回的 last_buffer 接着读
    ((18, 9), 11, ["fake_ulb_17"]),   # 这条记下超过 10 分钟：按发布时间挑第 18 页，用它当时请求带的 last_buffer 重读
    ((17, 0), 11, ["fake_ulb_16"]),
    ((21, 0), 0, ["fake_ulb_18", "fake_ulb_19", "fake_ulb_20"]),
])
def test_h10_cached_pages_give_the_starting_point(tmp_path, target, minutes, bufs):
    steps = [post_v(18, 4, 1), {"clock": NOW_MS + 60_000 + minutes * 60_000}, post_v(*target, 2, with_pub=True)]
    page = run_find(tmp_path, steps, vprofile(30))
    assert [r["ok"] for r in page["results"]] == [True, True]
    first, second = per_command(page)
    assert first == [vbuf(n) for n in range(1, 19)]
    assert second == bufs
    n, i = target
    assert sent_ctx(page) == (f"fake_nonce_{n}_{i}", f"fake_sb_{n}_{i}")


def test_h10_without_published_at_still_starts_from_page_1(tmp_path):
    # 旧平台不给发布时间：缓存里没有这条就从第 1 页读（缓存里 10 分钟内记下的作品照样直接用）
    steps = [post_v(5, 0, 1), post_v(7, 2, 2), post_v(3, 3, 3)]
    page = run_find(tmp_path, steps, vprofile(30))
    assert [r["ok"] for r in page["results"]] == [True, True, True]
    assert per_command(page) == [[vbuf(n) for n in range(1, 6)], [vbuf(n) for n in range(1, 8)], []]


@pytest.mark.parametrize("fill", ["post", "scan"])
def test_h10_recently_cached_video_needs_no_request(tmp_path, fill):
    # 10 分钟内记下的作品（找视频、扫描主页都会记）：直接用，不发任何读请求
    first = post_v(4, 0, 1) if fill == "post" else step_of("user_videos", 1, username=BLOGGER, max_videos=60)
    steps = [first, {"clock": NOW_MS + 9 * 60_000}, post_v(2, 7, 2, with_pub=True)]
    page = run_find(tmp_path, steps, vprofile(30))
    assert all(r["ok"] for r in page["results"])
    assert ups(page["invokes"]) == [vbuf(n) for n in range(1, 5)]       # 第二条一个主页请求都没有
    assert page["invokes"][-1]["name"] == "pc_findercomment"
    assert sent_ctx(page) == ("fake_nonce_2_7", "fake_sb_2_7")


def test_h10_cached_video_is_used_before_reading_detail(tmp_path):
    # 本窗口看到过详情请求也一样：缓存里 10 分钟内有这条，就不读详情
    steps = [step_of("user_videos", 1, username=BLOGGER, max_videos=15), post_v(1, 6, 2)]
    page = run_find(tmp_path, steps, vprofile(30), before=DETAIL_PAGE)
    assert all(r["ok"] for r in page["results"])
    assert _names(page) == [UP, "pc_findercomment"]
    assert sent_ctx(page) == ("fake_nonce_1_6", "fake_sb_1_6")


def test_h10_scan_pages_are_cached_for_the_next_lookup(tmp_path):
    # 扫描读过前 4 页：找第 6 页的作品、给了发布时间，从第 4 页返回的 last_buffer 接着读
    steps = [step_of("user_videos", 1, username=BLOGGER, max_videos=60), post_v(6, 1, 2, with_pub=True)]
    page = run_find(tmp_path, steps, vprofile(30))
    assert all(r["ok"] for r in page["results"])
    assert ups(page["invokes"]) == [vbuf(n) for n in range(1, 5)] + ["fake_ulb_4", "fake_ulb_5"]


def test_h10_pages_older_than_30_minutes_are_not_used(tmp_path):
    steps = [post_v(3, 0, 1), {"clock": NOW_MS + 31 * 60_000}, post_v(3, 1, 2, with_pub=True)]
    page = run_find(tmp_path, steps, vprofile(30))
    assert all(r["ok"] for r in page["results"])
    assert per_command(page) == [[vbuf(n) for n in range(1, 4)]] * 2  # 作品和页都过期了：从第 1 页重新找


def test_h10_overshoot_stops_and_says_maybe_deleted(tmp_path):
    page = run_find(tmp_path, [post_v(6, 4, with_pub=True)], vprofile(30, drop={(6, 4)}))
    (res,) = page["results"]
    assert res["ok"] is False and res["sent"] is False
    assert "主页已经翻过这条作品的发布时间（第 6 页），没找到，可能已删除" in res["error"]
    assert ups(page["invokes"]) == [vbuf(n) for n in range(1, 7)]
    assert not any(w in res["error"] for w in RISK_WORDS)


def test_h10_pinned_old_video_on_page_1_is_not_overshoot(tmp_path):
    # 真机样例：主页第 1 页最前面是置顶的旧作品（发布时间很早），不能当成「已经翻过」
    page = run_find(tmp_path, [post_v(3, 4, with_pub=True)], vprofile(30, sticky=True))
    assert page["results"][0]["ok"] is True
    assert ups(page["invokes"]) == [vbuf(n) for n in range(1, 4)]


def test_h10_middle_start_read_error_falls_back_to_page_1(tmp_path):
    keyed = vprofile(30)
    bad = res_from(ret=-1, error_msg="测试主页错误")
    keyed[vbuf(3)] = [keyed[vbuf(3)], bad, keyed[vbuf(3)]]                # 第二次用这个 last_buffer 读第 3 页出错
    steps = [post_v(4, 0, 1), {"clock": NOW_MS + 11 * 60_000}, post_v(3, 5, 2, with_pub=True)]
    page = run_find(tmp_path, steps, keyed)
    assert [r["ok"] for r in page["results"]] == [True, True]
    assert per_command(page)[1] == ["fake_ulb_2", "", "fake_ulb_1", "fake_ulb_2"]   # 从第 3 页开始出错，退回第 1 页
    assert sent_ctx(page) == ("fake_nonce_3_5", "fake_sb_3_5")


def test_h10_middle_start_overshoot_falls_back_then_reports_page_1_result(tmp_path):
    # 发布时间落在第 3 页里、但主页上没有这条：从第 3 页开始翻过头 → 退回第 1 页再找一次 → 照实报第 1 页起的结果
    steps = [post_v(4, 0, 1), {"clock": NOW_MS + 11 * 60_000}, post_gone(2, pub=vpub(3, 5))]
    page = run_find(tmp_path, steps, vprofile(30))
    res = page["results"][1]
    assert res["ok"] is False and res["sent"] is False
    assert "主页已经翻过这条作品的发布时间（第 3 页）" in res["error"] and "从缓存" not in res["error"]
    assert per_command(page)[1] == ["fake_ulb_2", "", "fake_ulb_1", "fake_ulb_2"]


def test_h10_stops_after_70_pages(tmp_path):
    page = run_find(tmp_path, [post_gone()], vprofile(80))
    (res,) = page["results"]
    assert res["ok"] is False and res["sent"] is False and "主页翻了 70 页也没有这条作品" in res["error"]
    assert ups(page["invokes"]) == [vbuf(n) for n in range(1, 71)]
    assert page["fired"] == [1000] * 69


def test_h10_stops_starting_pages_after_100_seconds(tmp_path):
    # 每次读要 10 秒：第 k 页读完在 11k-1 秒；第 10 页读完 109 秒，不再读第 11 页
    page = run_find(tmp_path, [post_gone()], vprofile(30), invoke_ms=10_000)
    (res,) = page["results"]
    assert res["ok"] is False and res["sent"] is False
    assert "主页读了 10 页没有这条作品" in res["error"] and "100 秒" in res["error"]
    assert len(ups(page["invokes"])) == 10 and page["invokes"][-1]["at"] - NOW_MS < 100_000


def test_h10_reports_end_of_profile(tmp_path):
    page = run_find(tmp_path, [post_gone()], vprofile(5))
    (res,) = page["results"]
    assert res["ok"] is False and res["sent"] is False and "主页读了 5 页已经到底，没有这条作品" in res["error"]
    assert len(ups(page["invokes"])) == 5


def test_h10_post_media_finds_media_beyond_first_page(tmp_path):
    keyed = vprofile(10, media={(7, 2): video_obj()})
    page = run_find(tmp_path, [step_of("post_media", 1, object_id=vid(7, 2), nonce_id="n", username=BLOGGER)], keyed)
    res = page["results"][0]
    assert res["ok"] is True and res["data"]["media"]["url"] == URL + TOKEN
    assert ups(page["invokes"]) == [vbuf(n) for n in range(1, 8)]


def test_h10_post_media_not_found_no_longer_says_first_page(tmp_path):
    page = run_find(tmp_path, [step_of("post_media", 1, object_id=GONE, nonce_id="n", username=BLOGGER)], vprofile(3))
    res = page["results"][0]
    assert res["ok"] is False and "拿不到作品媒体信息" in res["error"] and "主页读了 3 页已经到底" in res["error"]
    assert "主页第一页" not in res["error"]


def test_h10_hot_comments_then_post_media_reads_profile_once(tmp_path):
    # 读素材：热评先在主页里找到这条（第 7 页），读画面直接用缓存里的媒体信息，不再读主页
    keyed = vprofile(10, media={(7, 2): video_obj()})
    steps = [step_of("hot_comments", 1, pub=vpub(7, 2), object_id=vid(7, 2), nonce_id="n", username=BLOGGER),
             step_of("post_media", 2, pub=vpub(7, 2), object_id=vid(7, 2), nonce_id="n", username=BLOGGER)]
    page = run_find(tmp_path, steps, keyed)
    assert [r["ok"] for r in page["results"]] == [True, True]
    assert page["results"][1]["data"]["media"]["url"] == URL + TOKEN
    assert _names(page) == [UP] * 7 + ["pc_findergetcommentlist"]
    lst = page["invokes"][-1]["req"]
    assert lst["object_id"] == vid(7, 2) and lst["finder_basereq"]["object_base_infos"] == [{"session_buffer": "fake_sb_7_2"}]


def test_h10_hot_comments_and_verify_use_published_at(tmp_path):
    steps = [post_v(4, 0, 1),
             step_of("hot_comments", 2, pub=vpub(6, 3), object_id=vid(6, 3), nonce_id="n", username=BLOGGER),
             step_of("verify_comment", 3, pub=vpub(8, 1), object_id=vid(8, 1), nonce_id="n", content="测试评论",
                     username=BLOGGER)]
    page = run_find(tmp_path, steps, vprofile(30))
    assert [r["ok"] for r in page["results"]] == [True, True, True]
    assert ups(page["invokes"]) == [vbuf(n) for n in range(1, 5)] + ["fake_ulb_4", "fake_ulb_5"] + [
        "fake_ulb_6", "fake_ulb_7"]                                    # 都从缓存里最深一页接着读


def test_h10_verify_lookup_shares_verify_budget(tmp_path):
    # 核对时本窗口没记下这条（例如发评论的是别的窗口）：找视频和核对共用 45 秒，42 秒（45 − 等的 3 秒）后不再开始读新的一页。
    # 每次读要 10 秒：第 4 页读完 43 秒就停，不读评论区
    steps = [step_of("verify_comment", 1, object_id=vid(20, 0), nonce_id="n", content="测试评论", username=BLOGGER)]
    page = run_find(tmp_path, steps, vprofile(30), invoke_ms=10_000)
    (res,) = page["results"]
    assert res["ok"] is False and "42 秒" in res["error"] and "主页读了 4 页没有这条作品" in res["error"]
    assert len(ups(page["invokes"])) == 4 and lists(page) == []


def test_h10_cache_keeps_at_most_5_bloggers(tmp_path):
    others = [f"v2_fake_blogger{k}@finder" for k in range(2, 7)]
    steps = [step_of("user_videos", f"u{k}", username=u) for k, u in enumerate([BLOGGER] + others)]
    steps += [post_v(1, 3, "last", username=others[-1]), post_v(1, 4, "first", username=BLOGGER)]
    page = run_find(tmp_path, steps, vprofile(3, no_author=True))       # 作品不带作者：6 个博主都能记下同一页
    assert all(r["ok"] for r in page["results"])
    assert per_command(page) == [[""] * 6, [""]]   # 6 个博主各扫了第 1 页；最后加的还在缓存里，最早的被挤掉了要重读


def test_h10_cache_keeps_at_most_2000_videos_per_blogger(tmp_path):
    # 70 页 × 30 条 = 2100 条：最早记下的 100 条（第 1–3 页和第 4 页前 10 条）丢掉
    steps = [step_of("user_videos", 1, username=BLOGGER, max_videos=5000),
             post_v(70, 29, 2), post_v(4, 10, 3), post_v(4, 9, 4)]
    page = run_find(tmp_path, steps, vprofile(70, per=30))
    assert all(r["ok"] for r in page["results"])
    scan_and_first, second, third = per_command(page)                # 扫描没有发评论，它读的页和第一条算在一组
    assert scan_and_first == [vbuf(n) for n in range(1, 71)]         # 第 70 页最后一条：在缓存里，不读
    assert second == []                                              # 第 4 页第 11 条还在
    assert third == [vbuf(n) for n in range(1, 5)]                   # 第 4 页第 10 条被丢了：从第 1 页重新找


# ---- h10 小修（审查 Minor）----

def test_h10_middle_start_end_falls_back_to_page_1(tmp_path):
    # 30 分钟里主页可能有新视频顶下来、或删了视频：从缓存的中间页起步读到底也没有，不代表没有这条 → 退回第 1 页再找一次。
    # 这里任务给的发布时间比主页上所有作品都早，于是从缓存最深的第 4 页接着读到第 6 页（到底），再从第 1 页找到第 3 页的这条
    late = step_of("post_comment", 2, pub=vpub(6, 14) - 3600, object_id=vid(3, 5), nonce_id="fake_task_nonce",
                   content="测试评论", username=BLOGGER)
    steps = [post_v(4, 0, 1), {"clock": NOW_MS + 11 * 60_000}, late]
    page = run_find(tmp_path, steps, vprofile(6))
    assert [r["ok"] for r in page["results"]] == [True, True]
    assert per_command(page)[1] == ["fake_ulb_4", "fake_ulb_5", "", "fake_ulb_1", "fake_ulb_2"]
    assert sent_ctx(page) == ("fake_nonce_3_5", "fake_sb_3_5")


def test_h10_cache_keeps_only_the_bloggers_own_videos(tmp_path):
    # 主页里混进来的别人的作品不记（和 pageTimes 一样的口径），不占这个博主 2000 条的额度
    keyed = vprofile(3, patch={(1, 3): {"username": OTHER}})
    steps = [step_of("user_videos", 1, username=BLOGGER), post_v(1, 4, 2), post_v(1, 3, 3)]
    page = run_find(tmp_path, steps, keyed)
    assert all(r["ok"] for r in page["results"])
    assert per_command(page) == [[""], [""]]       # 博主自己的那条在缓存里不读；别人的那条没记下，要重读第 1 页


def test_h10_cache_errors_do_not_break_scan_or_find(tmp_path, capsys):
    # 缓存只是辅助：记某一页出了异常（这里第 2 页有一条 sticky_time 是畸形对象），扫描和找视频照常完成；
    # 页面只报一次「缓存记录出错」和异常类型，不带任何取值
    keyed = vprofile(5, patch={(2, 6): {"sticky_time": {"toString": 1}}})
    steps = [step_of("user_videos", 1, username=BLOGGER, max_videos=30), post_v(3, 2, 2)]
    page = run_find(tmp_path, steps, keyed)
    scan, post = page["results"]
    assert scan["ok"] is True and len(scan["data"]["videos"]) == 30
    assert post["ok"] is True and sent_ctx(page) == ("fake_nonce_3_2", "fake_sb_3_2")
    assert ups(page["invokes"]) == ["", "fake_ulb_1", "", "fake_ulb_1", "fake_ulb_2"]
    notes = [b["data"] for b in page["beacons"] if b["kind"] == "note"]
    assert notes == [{"what": "cache_error", "error": "TypeError"}]   # 两次出错只报一次
    lines = console_lines(page["beacons"], capsys)
    assert lines == ["页面脚本：主页缓存记录出错，已跳过（TypeError），不影响扫描和找视频"]


# ---- 探查（h10 附带，给下一版「回复热评」）：页面自己发的评论相关请求，只把结构打到小助手控制台 ----

def probe_flow(beacon):
    """页面发来的探查信标（/__sph_probe__），交给真的 Injector。"""
    from mitmproxy.test import tflow, tutils
    req = tutils.treq(host="channels.weixin.qq.com", path=b"/__sph_probe__", method=b"POST",
                      content=json.dumps(beacon, ensure_ascii=False).encode("utf-8"))
    req.headers["host"] = "channels.weixin.qq.com"
    return tflow.tflow(req=req, resp=False)


def console_lines(beacons, capsys):
    """把页面发出的全部信标交给一个 Injector（run 模式：不写探查文件），返回小助手控制台打印的行。"""
    from sph_helper.addon import Injector
    capsys.readouterr()
    inj = Injector(PageBridge(), "", None)
    for b in beacons:
        inj.request(probe_flow(b))
    return capsys.readouterr().out.splitlines()


def shapes(page):
    return [b["data"] for b in page["beacons"] if b["kind"] == "shape"]


def values_of(obj):
    """一份请求/返回里所有不该出现在日志里的取值：3 个字以上的字符串、三位数以上的数字。"""
    out = []
    if isinstance(obj, dict):
        for v in obj.values():
            out += values_of(v)
    elif isinstance(obj, list):
        for v in obj:
            out += values_of(v)
    elif isinstance(obj, str) and len(obj) >= 3:
        out.append(obj)
    elif isinstance(obj, int) and not isinstance(obj, bool) and abs(obj) >= 100:
        out.append(str(obj))
    return out


def reply_req(**extra):
    """页面自己发的「回复评论」请求（字段名是猜的，探查就是为了看清真的长什么样）。"""
    req = fx("pc_findercomment_ok")["req"]
    req.update({"reply_comment_id": "15000000000000000001", "root_comment_id": "15000000000000000001",
                "reply_username": OTHER, "content": "测试回复 这一句不能出现在日志里"})
    req.update(extra)
    return req


def own_call(req, res=None, cgi="pc_findercomment", cmdid=4062, extra=None, page=None):
    step = {"page_call": {"url": "/cgi-bin/micromsg-bin/" + cgi, "cgi_cmdid": cmdid, "req": req,
                          "res": res if res is not None else ok_res("pc_findercomment_ok"), "extra": extra or {}}}
    if page:
        step["page"] = page
    return step


def test_probe_reply_request_and_response_shapes_printed_without_values(tmp_path, capsys):
    req = reply_req()
    extra = {"is_security_check": True, "scope": "finderLive"}
    page = only(run_page(tmp_path, COMMENT_PAGE + [own_call(req, extra=extra)]))
    got = shapes(page)
    assert [(s["cgi"], s["dir"]) for s in got] == [("pc_findercomment", "req"), ("pc_findercomment", "res")]
    rq, rs = got
    assert set(rq["shape"]["req"]) == set(req)                          # 键名都在
    assert rq["shape"]["req"]["reply_comment_id"] == "str:20" and rq["shape"]["req"]["optype"] == "num"
    assert rq["shape"]["req"]["content"] == f"str:{len(req['content'])}"
    assert set(rq["shape"]["req"]["finder_basereq"]["ctx_info"]) == {"client_report_buff", "context_id"}
    assert rq["shape"]["params"] == {"cgi_cmdid": "num", "is_security_check": "bool", "scope": "str:10"}
    assert rs["status"] == "ok" and rs["shape"]["resp"] == {"BaseResponse": {"Ret": "num", "ErrMsg": {"String": "str:0"}}}
    assert rs["shape"]["envelope"]["jsapi_resp"] == {"ret": "num", "error_msg": "str:0"}   # resp_json 另外按结构展开
    secrets = values_of(req) + values_of(extra) + values_of(ok_res("pc_findercomment_ok"))
    dump = json.dumps(got, ensure_ascii=False)
    assert secrets and not [v for v in secrets if v in dump]

    lines = console_lines(page["beacons"], capsys)
    assert len(lines) == 2 and all(line.startswith("探查：") for line in lines)
    assert lines[0].startswith("探查：页面自己的 pc_findercomment 请求结构 {")
    assert lines[1].startswith("探查：页面自己的 pc_findercomment 返回结构（成功） {")
    assert json.loads(lines[0].split(" ", 3)[3]) == rq["shape"]
    assert not [v for v in secrets if v in "\n".join(lines)]


def test_probe_rejected_reply_says_so_without_server_text(tmp_path, capsys):
    page = only(run_page(tmp_path, COMMENT_PAGE + [own_call(reply_req(), res=res_from(REJECTED["resp"]))]))
    rs = shapes(page)[1]
    assert rs["status"] == "rejected"
    lines = console_lines(page["beacons"], capsys)
    assert lines[1].startswith("探查：页面自己的 pc_findercomment 返回结构（被拒） {")
    assert "测试拒绝原因" not in "\n".join(lines) and "4011" not in "\n".join(lines)


def test_probe_same_shape_printed_once(tmp_path, capsys):
    # 同一个接口、同一形状只记一次（取值不同不算新形状）；多一个字段算新形状。两个窗口都看到同一形状，控制台也只打一次
    other = reply_req(content="测试回复 另一句话也不能出现", reply_comment_id="15000000000000000009")
    more = reply_req(at_username_list=["v2_fake_user2@finder"])
    pages = {"a": {}, "b": {}}
    steps = [page_call("pc_finderinit", page="a"), page_call("pc_finderinit", page="b"),
             own_call(reply_req(), page="a"), own_call(other, page="a"), own_call(more, page="a"),
             own_call(reply_req(), page="b")]
    out = run_page(tmp_path, steps, pages)
    a = [(s["dir"], "at_username_list" in s["shape"].get("req", {})) for s in shapes(out["pages"]["a"])]
    assert a == [("req", False), ("res", False), ("req", True)]
    assert len(shapes(out["pages"]["b"])) == 2                          # 另一个窗口自己也记一次
    lines = console_lines(out["pages"]["a"]["beacons"] + out["pages"]["b"]["beacons"], capsys)
    assert len(lines) == 3                                              # 小助手这边按整行去重
    assert "v2_fake_user2" not in "\n".join(lines) and '"at_username_list":["arr:1","str:20"]' in lines[2]


@pytest.mark.parametrize("change,logged", [
    ({}, False),                                                        # 平常打开评论区：不记
    ({"last_buffer": "fake_clb_1"}, True),                              # 往下翻
    ({"root_comment_id": "15000000000000000001"}, True),                # 展开楼中楼一类的字段
    ({"reply_comment_id": "15000000000000000001"}, True),
    ({"expand_comment_id": "15000000000000000001"}, True),              # 名字像展开回复的字段也算
    ({"root_comment_id": "0", "reply_comment_id": "", "last_buffer": ""}, False),   # 空的、"0" 不算
])
def test_probe_comment_list_only_with_reply_or_paging_fields(tmp_path, capsys, change, logged):
    req = {**fx("pc_findergetcommentlist")["req"], **change}
    step = own_call(req, res=ok_res("pc_findergetcommentlist"), cgi="pc_findergetcommentlist", cmdid=10753)
    page = only(run_page(tmp_path, [page_call("pc_finderinit"), step]))
    got = shapes(page)
    if not logged:
        assert got == []
        return
    assert [(s["cgi"], s["dir"]) for s in got] == [("pc_findergetcommentlist", "req"), ("pc_findergetcommentlist", "res")]
    resp = got[1]["shape"]["resp"]
    item = resp["comment_info"][1]
    assert resp["comment_info"][0] == "arr:2" and "level_two_comment" in item       # 数组只描述第一项
    assert set(item["level_two_comment"][1]) >= {"username", "content", "comment_id"}  # 楼中楼一层的字段名看得到
    secrets = values_of(req) + values_of(fx("pc_findergetcommentlist")["resp"])
    lines = console_lines(page["beacons"], capsys)
    assert [line.split(" ", 3)[:3] for line in lines] == [
        ["探查：页面自己的", "pc_findergetcommentlist", "请求结构"], ["探查：页面自己的", "pc_findergetcommentlist", "返回结构（成功）"]]
    assert not [v for v in secrets if v in "\n".join(lines) or v in json.dumps(got, ensure_ascii=False)]


@pytest.mark.parametrize("cgi,logged", [
    ("pc_findergetlevel2commentlist", True),     # 不认识的评论类接口（楼中楼可能另有接口）：都记
    ("pc_findercommentreport", False),           # 上报类不记
    ("pc_finderuserpage", False),                # 和评论无关的不记
])
def test_probe_other_comment_cgis(tmp_path, cgi, logged):
    req = {"finder_basereq": {"scene": 140}, "root_comment_id": "15000000000000000001", "objectid": OID}
    page = only(run_page(tmp_path, [page_call("pc_finderinit"), own_call(req, cgi=cgi, cmdid=9999)]))
    assert [(s["cgi"], s["dir"]) for s in shapes(page)] == ([(cgi, "req"), (cgi, "res")] if logged else [])


def test_probe_describe_shape_depth_arrays_and_odd_keys(tmp_path, capsys):
    req = {"a": {"b": {"c": {"d": {"e": {"f": 1}}}}}, "items": [{"x": "测试值一"}, {"y": 2}], "empty": [],
           "v2_fake_user1@finder": 1, "15000000000000000001": "测试值二", "wxid_abcdefg": 1, "n": None, "flag": True}
    page = only(run_page(tmp_path, [page_call("pc_finderinit"), own_call(req)]))
    shape = shapes(page)[0]["shape"]["req"]
    assert shape["a"]["b"]["c"]["d"] == {"e": "obj:1"}                  # 深度到 4 为止，再深只写字段数
    assert shape["items"] == ["arr:2", {"x": "str:4"}] and shape["empty"] == ["arr:0"]
    assert shape["n"] == "null" and shape["flag"] == "bool"
    assert set(shape) == {"a", "items", "empty", "<key>", "n", "flag"}   # 像取值的键名（用户名、编号、wxid）换成 <key>
    text = "\n".join(console_lines(page["beacons"], capsys)) + json.dumps(shapes(page), ensure_ascii=False)
    for v in ("v2_fake_user1", "15000000000000000001", "wxid_abcdefg", "测试值"):
        assert v not in text


def test_probe_ignores_helpers_own_requests_and_page_is_untouched(tmp_path):
    # 小助手自己发的评论走原始 invoke，不进探查；页面自己的请求原样发出、原样拿到返回
    page = only(run_page(tmp_path, COMMENT_PAGE + [cmd("post_comment", **POST)], comment_pages()))
    assert page["results"][0]["ok"] is True and shapes(page) == []
    req = reply_req()
    page = only(run_page(tmp_path, COMMENT_PAGE + [own_call(req)]))
    assert page["invokes"] == []                                        # 页面自己的请求不经主动调用、也不多发请求


# ---- h11：回复热评（楼中楼）。真机探查 docs/research/2026-11-16-reply-comment-probe.md ----

TARGET = "15000000000000000001"          # 被回复的热评
SENT_ID = "15000000000000000099"         # 我们这条回复自己的 comment_id（发评论的返回里给）
REPLY_POST = {**POST, "reply_comment_id": TARGET}
GONE = "要回复的热评不在了"


def thread_resp(*, mine=True, cont=0, last="fake_thr_1", comment_id=None, **change):
    """某条一级评论的楼中楼一页：里面可能有我们那条回复（mine=False 时那条换成别人的）。"""
    resp = _own({"reply_comment_id": TARGET, "expand_comment_count": 0, **change} if mine else {"username": OTHER})
    resp["comment_info"] = resp["comment_info"][1:]                     # 只留 comment_info[1]
    if comment_id:
        resp["comment_info"][0]["comment_id"] = comment_id
    resp["down_continue_flag"], resp["last_buffer"] = cont, last
    return res_from(resp)


def test_comment_request_is_unchanged_without_reply(tmp_path):
    page = only(run_page(tmp_path, DETAIL_PAGE + [cmd("post_comment", **POST)], comment_pages()))
    req = page["invokes"][-1]["req"]
    assert "reply_comment_id" not in req
    assert set(req) == {"finder_basereq", "clientid", "optype", "scene", "comment_scene", "username", "objectid",
                        "object_nonce_id", "session_buffer", "content"}
    assert (req["optype"], req["scene"], req["comment_scene"]) == (0, 2, 0)
    # 纯空白的 reply_comment_id 也当没有
    page = only(run_page(tmp_path, DETAIL_PAGE + [cmd("post_comment", **{**POST, "reply_comment_id": "  "})],
                         comment_pages()))
    assert "reply_comment_id" not in page["invokes"][-1]["req"]


def test_reply_request_adds_only_reply_comment_id(tmp_path):
    base = only(run_page(tmp_path, DETAIL_PAGE + [cmd("post_comment", **POST)], comment_pages()))["invokes"][-1]["req"]
    page = only(run_page(tmp_path, DETAIL_PAGE + [cmd("post_comment", **REPLY_POST)], comment_pages()))
    assert page["results"][0]["ok"] is True
    assert page["invokes"][-1]["name"] == "pc_findercomment"
    req = page["invokes"][-1]["req"]
    assert req["reply_comment_id"] == TARGET
    assert set(req) == set(base) | {"reply_comment_id"}
    same = [k for k in base if k not in ("finder_basereq", "clientid")]
    assert {k: req[k] for k in same} == {k: base[k] for k in same}      # optype 0、scene 2、comment_scene 0、身份、内容都不变
    assert set(req["finder_basereq"]) == set(base["finder_basereq"])


def test_reply_post_returns_the_new_comment_id(tmp_path):
    ok = res_from({"BaseResponse": {"Ret": 0, "ErrMsg": {"String": ""}}, "comment_id": SENT_ID})
    page = only(run_page(tmp_path, DETAIL_PAGE + [cmd("post_comment", **REPLY_POST)],
                         comment_pages(pc_findercomment=[ok])))
    assert page["results"][0]["data"] == {"sent": True, "comment_id": SENT_ID}
    page = only(run_page(tmp_path, DETAIL_PAGE + [cmd("post_comment", **POST)], comment_pages(pc_findercomment=[ok])))
    assert page["results"][0]["data"] == {"sent": True}                 # 不是回复：返回和 h10 一样


def thread_pages(*thread, **extra):
    return comment_pages(**{"pc_findergetcommentlist": list(thread)}, **extra)


def test_reply_rejected_and_target_thread_unreadable_reports_gone(tmp_path):
    # 推断（错误码没观察到）：回复被拒、再读目标的楼中楼也出错 → 热评不在了
    pages = thread_pages(res_from({"BaseResponse": {"Ret": -1}}),
                         pc_findercomment=[res_from(ret=-1, error_msg="测试接口错误")])
    page = only(run_page(tmp_path, DETAIL_PAGE + [cmd("post_comment", **REPLY_POST)], pages))
    (res,) = page["results"]
    assert res["ok"] is False and res["sent"] is False and res["error"].startswith(GONE)
    assert "ret=-1" in res["error"] and not any(w in res["error"] for w in RISK_WORDS)
    probe = page["invokes"][-1]
    assert probe["name"] == "pc_findergetcommentlist" and probe["req"]["root_comment_id"] == TARGET


def test_reply_rejected_but_target_still_readable_keeps_normal_text(tmp_path):
    pages = thread_pages(thread_resp(mine=False), pc_findercomment=[res_from(ret=-1, error_msg="测试接口错误")])
    page = only(run_page(tmp_path, DETAIL_PAGE + [cmd("post_comment", **REPLY_POST)], pages))
    (res,) = page["results"]
    assert res["ok"] is False and res["sent"] is False and "服务器没有接受这条评论" in res["error"]
    assert GONE not in res["error"]


@pytest.mark.parametrize("why,post_res,thread,probed", [
    ("风控词", res_from({"BaseResponse": {"Ret": -1, "ErrMsg": {"String": "评论太频繁"}}}), res_from(ret=-1), False),
    ("发送说不清（超时）", res_from(err_msg="h5ExtTransfer:fail timeout"), res_from(ret=-1), False),
    ("读楼中楼超时", res_from(ret=-1, error_msg="测试接口错误"), "never", True),
])
def test_reply_failure_without_proof_is_not_reported_gone(tmp_path, why, post_res, thread, probed):
    step = cmd("post_comment", **REPLY_POST)
    step["fire_timeouts"] = True
    page = only(run_page(tmp_path, DETAIL_PAGE + [step], thread_pages(thread, pc_findercomment=[post_res])))
    (res,) = page["results"]
    assert res["ok"] is False and GONE not in res["error"]
    assert (page["invokes"][-1]["name"] == "pc_findergetcommentlist") is probed


def test_comment_rejected_without_reply_never_probes(tmp_path):
    page = only(run_page(tmp_path, DETAIL_PAGE + [cmd("post_comment", **POST)],
                         comment_pages(pc_findercomment=[res_from(ret=-1, error_msg="测试接口错误")])))
    assert GONE not in page["results"][0]["error"]
    assert page["invokes"][-1]["name"] == "pc_findercomment"


def reply_verify(**extra):
    return verify_cmd(**{**VERIFY, "reply_comment_id": TARGET, **extra})


def test_verify_reply_reads_thread_of_target(tmp_path):
    page = only(run_page(tmp_path, COMMENT_PAGE + [reply_verify()], thread_pages(thread_resp())))
    assert page["results"][0]["data"] == {"found": True}
    assert _names(page) == ["pc_findergetcommentlist"]                  # 楼中楼不要视频上下文：不读详情、主页
    lst = page["invokes"][0]
    assert lst["params"] == {"url": "/cgi-bin/micromsg-bin/pc_findergetcommentlist", "cgi_cmdid": 10753}
    assert {k: v for k, v in lst["req"].items() if k != "finder_basereq"} == {
        "pc_device_type": 37, "object_id": OID, "root_comment_id": TARGET, "last_buffer": "", "direction": 2,
        "identity_scene": 2}
    base = lst["req"]["finder_basereq"]
    assert set(base) == {"scene", "ctx_info", "userver_for_h5", "request_id"}   # 没有 object_base_infos
    assert page["fired"] == [3000]


@pytest.mark.parametrize("change,found", [
    ({}, True),
    ({"createtime": str(NOW_SEC - 11 * 60)}, False),
    ({"content": "别的话"}, False),
    ({"username": OTHER}, False),
])
def test_verify_reply_uses_same_identity_content_window_rules(tmp_path, change, found):
    resp = thread_resp(**change) if "username" not in change else thread_resp(mine=False)
    page = only(run_page(tmp_path, COMMENT_PAGE + [reply_verify()], thread_pages(resp)))
    assert page["results"][0]["data"]["found"] is found


def test_verify_reply_finds_by_comment_id_from_post(tmp_path):
    # 内容对不上也行：发评论返回的 comment_id 出现在楼中楼里就算找到
    resp = thread_resp(content="服务器改过的文字", comment_id=SENT_ID)
    page = only(run_page(tmp_path, COMMENT_PAGE + [reply_verify(sent_comment_id=SENT_ID)], thread_pages(resp)))
    assert page["results"][0]["data"] == {"found": True}
    page = only(run_page(tmp_path, COMMENT_PAGE + [reply_verify()], thread_pages(resp)))     # 没给编号时按身份+内容
    assert page["results"][0]["data"]["found"] is False


def test_verify_reply_pages_thread_by_last_buffer_up_to_3_pages(tmp_path):
    pages = thread_pages(thread_resp(mine=False, cont=1, last="fake_thr_1"),
                         thread_resp(mine=False, cont=1, last="fake_thr_2"),
                         thread_resp(mine=False, cont=1, last="fake_thr_3"), thread_resp())
    page = only(run_page(tmp_path, COMMENT_PAGE + [reply_verify()], pages))
    got = lists(page)
    assert [i["req"]["last_buffer"] for i in got] == ["", "fake_thr_1", "fake_thr_2", ""]      # 第一遍 3 页，重读从第一页
    assert page["results"][0]["data"] == {"found": True} and page["fired"] == [3000, 8000]
    assert all(i["req"]["root_comment_id"] == TARGET for i in got)


def test_verify_reply_stops_at_end_of_thread(tmp_path):
    page = only(run_page(tmp_path, COMMENT_PAGE + [reply_verify()], thread_pages(thread_resp(mine=False))))
    assert page["results"][0]["data"] == {"found": False, "pages": 1}
    assert len(lists(page)) == 2                                        # 两遍各 1 页


def test_verify_reply_shares_verify_budget(tmp_path):
    pages = thread_pages(thread_resp(mine=False, cont=1, last="fake_thr_1"))
    pages["a"]["invoke_ms"] = 20000
    page = only(run_page(tmp_path, COMMENT_PAGE + [reply_verify()], pages))
    assert len(lists(page)) < 4                                         # 同 VERIFY_BUDGET_MS：45 秒到了就不再开始新的一页


def test_verify_without_reply_is_unchanged(tmp_path):
    page = only(run_page(tmp_path, COMMENT_PAGE + [verify_cmd(**VERIFY)], verify_pages()))
    req = page["invokes"][-1]["req"]
    assert "root_comment_id" not in req and "last_buffer" not in req
