"""每台电脑各自设「每小时最多 AI 次数」「每小时最多读视频」；小助手位置弹框的文字和升级按钮。

假时钟、假 AI，沿用 test_blogger_material 的 Env 和 test_web_bloggers 的 World。
"""
import shutil
import sqlite3

import pytest

from sph_reply import config, limiter
from sph_reply.blogger_service import LIMIT_MAX
from sph_reply.blogger_store import HELPER_FIELDS, LIMIT_KEYS, BloggerStore
from sph_reply.store import Storage
from sph_reply.users import UserService
from test_blogger_material import CAPS, HOUR, NOON, Env, cheap_scrypt  # noqa: F401  (cheap_scrypt 是 fixture)
from test_web_bloggers import H, World
from test_webui_bloggers import ROOT, WEBUI, _block, _from, _line, _run_node, _top_src, read

AI_BAD = "每小时最多 AI 次数至少 1 次"
MAT_BAD = "每小时最多读视频至少 1 个"


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.st.close()


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    yield world
    world.storage.close()


# ---- Quota：可选的单次上限 ----

def test_quota_take_and_full_accept_a_per_call_limit():
    q = limiter.Quota(30, 3600, lambda: 1000.0)
    assert q.take("a", 2) and q.take("a", 2)
    assert q.take("a", 2) is False                                     # 这次说上限是 2：第 3 次不行
    assert q.full("a", 2) is True
    assert q.full("a") is False and q.take("a") is True                # 不带就用构造时的 30
    assert q.take("b", 0) is False and q.full("b", 0) is True          # 0 不是「没给」：永远满
    assert q.limit == 30


# ---- 数据层：两列、新电脑用平台配置填、旧库补列 ----

def test_new_helper_columns_follow_the_platform_config():
    assert {"ai_per_hour", "material_per_hour"} <= HELPER_FIELDS
    assert {"ai_per_hour", "material_per_hour"} <= set(LIMIT_KEYS)
    st = Storage.sqlite()
    try:
        store = BloggerStore(st.db)
        owner = UserService(st, clock=lambda: NOW).add_user("alice", "alice-pass-1")["id"]
        a = store.create_helper(owner, "甲", NOW, config.DEFAULTS["blogger"])
        b = store.create_helper(owner, "乙", NOW, dict(config.DEFAULTS["blogger"], ai_per_hour=7, material_per_hour=9))
        assert (store.get_helper(a)["ai_per_hour"], store.get_helper(a)["material_per_hour"]) == (30, 60)
        assert (store.get_helper(b)["ai_per_hour"], store.get_helper(b)["material_per_hour"]) == (7, 9)
    finally:
        st.close()


NOW = 1_800_000_000


def test_old_helpers_table_gets_30_and_60(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE helpers (id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,"
                " name TEXT NOT NULL DEFAULT '', token_hash TEXT, status TEXT NOT NULL DEFAULT 'pending')")
    old.execute("INSERT INTO helpers (owner_id, name, status) VALUES (1, '旧电脑', 'active')")
    old.commit()
    old.close()
    st = Storage.sqlite(path)
    try:
        row = BloggerStore(st.db).get_helper(1)
        assert (row["ai_per_hour"], row["material_per_hour"]) == (30, 60)
    finally:
        st.close()


def test_start_pairing_fills_the_new_columns_from_config(env):
    env.cfg["ai_per_hour"], env.cfg["material_per_hour"] = 11, 22
    h = env.new_helper(env.alice)
    assert (h["ai_per_hour"], h["material_per_hour"]) == (11, 22)


# ---- AI 次数按电脑计 ----

def _second_pc(env):
    pc = env.new_helper(env.alice)
    blogger = env.store.add_blogger(env.alice["id"], pc["id"], "v2_second", "老李", NOON - 100, auto_send=0)
    env.store.update_blogger(blogger, next_scan_at=NOON + 10 ** 7)
    return pc, blogger


def _video(env, pc, blogger, oid):
    env.svc.scan_result(env.h(pc), blogger, ok=True, videos=[
        {"object_id": oid, "nonce_id": "n-" + oid, "description": "文案", "published_at": NOON - 60}])


def test_ai_quota_is_per_computer_and_uses_its_own_limit(env):
    env.cfg["read_video"] = False                                       # 不等素材，直接写稿
    pc2, blogger2 = _second_pc(env)
    env.store.update_helper(env.helper["id"], ai_per_hour=2)
    for i in range(3):
        env.svc.scan_result(env.h(), env.blogger, ok=True, videos=[
            {"object_id": f"a{i}", "nonce_id": f"na{i}", "description": "文案", "published_at": NOON - 60 - i}])
        _video(env, pc2, blogger2, f"b{i}")
    assert env.svc.tick(limit=10) == 5                                   # A 只写 2 条，B 的 3 条不受影响
    rows = env.store.db.all(f"SELECT helper_id, status FROM {env.st.db.t('blog_comments')}")
    done = {hid: sum(1 for r in rows if r["helper_id"] == hid and r["status"] != "pending")
            for hid in (env.helper["id"], pc2["id"])}
    assert done == {env.helper["id"]: 2, pc2["id"]: 3}
    ctx = env.svc.progress_context()
    assert env.svc._ai_block(env.h(), ctx) == ("ai_quota", "这个小时的 AI 次数（2 次）用完了，下个小时接着")
    assert env.svc._ai_block(env.h(pc2), ctx) is None
    env.store.update_helper(env.helper["id"], ai_per_hour=3)             # 调高：马上还有 1 次
    assert env.svc._ai_block(env.h(), ctx) is None
    env.store.update_helper(pc2["id"], ai_per_hour=3)
    assert env.svc._ai_block(env.h(pc2), ctx) == ("ai_quota", "这个小时的 AI 次数（3 次）用完了，下个小时接着")


def test_ai_block_without_a_computer_row_uses_the_platform_value(env):
    ctx = env.svc.progress_context()
    assert env.svc._ai_block(None, ctx) is None                          # 拿不到电脑行：不报错，按平台配置算
    assert env.svc._ai_limit(None) == 30
    env.cfg["ai_per_hour"] = 4
    assert env.svc._ai_limit(None) == 4
    assert env.svc._ai_limit({"ai_per_hour": "坏"}) == 4 and env.svc._ai_limit({"ai_per_hour": -1}) == 4
    assert env.svc._ai_limit({"ai_per_hour": 9}) == 9


def test_looking_at_a_video_uses_the_computer_of_the_blogger(env):
    """看视频写摘要：素材对应的视频 → 博主 → 电脑，用那台电脑的次数。"""
    pc2, blogger2 = _second_pc(env)
    env.store.update_helper(pc2["id"], ai_per_hour=1)
    _video(env, pc2, blogger2, "b1")
    vid = env.store.video_by_object(blogger2, "b1")["id"]
    env.store.set_material_cap(pc2["id"], True)
    assert env.next(helper=pc2)["video_id"] == vid
    env.upload(vid, helper=pc2)
    env.svc._ai_quota.take(pc2["id"], 1)                                 # 这台电脑本小时的 1 次已经用掉
    assert env.svc.process_materials() == 0 and env.video(vid)["material_status"] == "uploaded"
    env.now += HOUR
    assert env.svc.process_materials() == 1 and env.video(vid)["material_status"] == "ready"


# ---- 读视频按电脑 ----

def test_material_per_hour_is_per_computer(env):
    env.store.update_helper(env.helper["id"], material_per_hour=1)
    pc2, blogger2 = _second_pc(env)
    env.store.set_material_cap(pc2["id"], True)
    first = env.new_video("o1")
    assert env.next()["video_id"] == first
    env.upload(first)
    env.new_video("o2")
    t = env.next()
    assert t["kind"] == "idle" and "这个小时已经读了 1 个视频" in t["why"]      # 设成 1：派了 1 个就不再派
    _video(env, pc2, blogger2, "p1")
    _video(env, pc2, blogger2, "p2")
    assert env.next(helper=pc2)["kind"] == "material"                     # 另一台电脑是 60，不受影响
    assert env.svc._material_per_hour(env.h()) == 1 and env.svc._material_per_hour(env.h(pc2)) == 60
    assert env.svc._material_per_hour(None) == 60
    env.cfg["material_per_hour"] = 5
    assert env.svc._material_per_hour({"material_per_hour": None}) == 5
    assert env.svc._material_per_hour({"material_per_hour": "坏"}) == 5


def test_progress_context_reads_the_computer_value_per_row(env):
    env.store.set_material_cap(env.helper["id"], True)
    env.store.update_helper(env.helper["id"], material_per_hour=0)
    vid = env.new_video("o1")
    cid = env.comment_of(vid)["id"]
    row = next(r for r in env.store.list_comments(env.alice["id"], "pending") if r["id"] == cid)
    helpers = {h["id"]: h for h in env.store.list_helpers(env.alice["id"])}
    assert env.svc.pending_stage(row, helpers, env.svc.progress_context())[0] == "read_off"
    env.store.update_helper(env.helper["id"], material_per_hour=60)
    helpers = {h["id"]: h for h in env.store.list_helpers(env.alice["id"])}
    assert env.svc.pending_stage(row, helpers, env.svc.progress_context())[0] != "read_off"


# ---- 网页接口 ----

def test_limits_patch_ai_and_material_per_hour(w):
    alice = w.client("alice")
    hid, _ = w.pair(alice)
    url = f"/api/helpers/{hid}"
    msg = lambda body: alice.patch(url, json=body, headers=H).json()["error"]   # noqa: E731
    for bad in ({"ai_per_hour": 0}, {"ai_per_hour": -2}, {"material_per_hour": 0}, {"ai_per_hour": "多"},
                {"ai_per_hour": LIMIT_MAX + 1}, {"material_per_hour": LIMIT_MAX + 1}):
        assert alice.patch(url, json=bad, headers=H).status_code == 400, bad
    assert msg({"ai_per_hour": 0}) == AI_BAD
    assert msg({"material_per_hour": 0}) == MAT_BAD
    assert msg({"ai_per_hour": LIMIT_MAX + 1}) == "数字太大"
    assert msg({"material_per_hour": LIMIT_MAX + 1}) == "数字太大"
    # 检查顺序：现有四项之后、最长间隔那句之前；两个新项里先 AI 后读视频
    assert msg({"per_day": 0, "ai_per_hour": 0}) == "每天最多评论至少 1 条"
    assert msg({"ai_per_hour": 0, "material_per_hour": 0}) == AI_BAD
    assert msg({"ai_per_hour": 0, "gap_min_sec": 300, "gap_max_sec": 200}) == AI_BAD
    assert msg({"material_per_hour": 0, "gap_min_sec": 300, "gap_max_sec": 200}) == MAT_BAD
    row = w.store.get_helper(hid)
    assert (row["ai_per_hour"], row["material_per_hour"]) == (30, 60)     # 被拒的没改
    r = alice.patch(url, json={"ai_per_hour": 100, "material_per_hour": 500}, headers=H)
    assert r.status_code == 200
    assert r.json()["limits"]["ai_per_hour"] == 100 and r.json()["limits"]["material_per_hour"] == 500
    row = w.store.get_helper(hid)
    assert (row["ai_per_hour"], row["material_per_hour"]) == (100, 500)
    assert alice.patch(url, json={"per_day": 30}, headers=H).status_code == 200      # 不带：不变
    row = w.store.get_helper(hid)
    assert (row["ai_per_hour"], row["material_per_hour"]) == (100, 500)
    assert alice.get("/api/bloggers/overview").json()["helpers"][0]["limits"]["ai_per_hour"] == 100
    assert alice.patch(url, json={"ai_per_hour": 1, "material_per_hour": LIMIT_MAX}, headers=H).status_code == 200


# ---- 页面：限额弹框 ----

def test_limit_fields_have_the_two_new_columns():
    js = read(WEBUI / "pages.js")
    fields = _from(js, "const BL_LIMIT_FIELDS = [", "\n];")
    assert ("  ['ai_per_hour', '每小时最多 AI 次数', '次', '建议 30 次以内；看一个视频、写一条评论各算 1 次', 1],\n"
            "  ['material_per_hour', '每小时最多读视频', '个', '建议 60 个以内', 1],") in fields
    assert fields.index("'gap_max_sec'") < fields.index("'ai_per_hour'") < fields.index("'material_per_hour'")
    assert ("const BL_LIMIT_WARN = '超过建议值越多，越容易被微信限制评论，严重时影响整个微信号。"
            "AI 次数和读视频调得越高，AI 服务越忙，大家写稿都可能变慢。';") in js
    assert "'ai_per_hour', 'material_per_hour'" in _top_src(js, "function blLimitError(")


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node：只做上面的静态检查")
def test_limit_error_checks_the_two_new_columns():
    js = read(WEBUI / "pages.js")
    src = _line(js, "const BL_INT_MAX = ") + _top_src(js, "function blLimitError(")
    ok = {"per_day": 20, "per_hour": 6, "gap_min_sec": 180, "gap_max_sec": 600, "ai_per_hour": 30, "material_per_hour": 60}
    big = LIMIT_MAX + 1
    cases = [ok, {**ok, "ai_per_hour": 0}, {**ok, "material_per_hour": 0}, {**ok, "ai_per_hour": -1},
             {**ok, "ai_per_hour": big}, {**ok, "material_per_hour": big},
             {**ok, "ai_per_hour": 0, "material_per_hour": 0},
             {**ok, "ai_per_hour": 0, "gap_min_sec": 300, "gap_max_sec": 200},
             {**ok, "per_day": 0, "ai_per_hour": 0},
             {**ok, "ai_per_hour": 500, "material_per_hour": LIMIT_MAX}]
    assert _run_node(src, "blLimitError", [[c] for c in cases]) == [
        None, ["ai_per_hour", AI_BAD], ["material_per_hour", MAT_BAD], ["ai_per_hour", AI_BAD],
        ["ai_per_hour", "数字太大"], ["material_per_hour", "数字太大"], ["ai_per_hour", AI_BAD],
        ["ai_per_hour", AI_BAD], ["per_day", "每天最多评论至少 1 条"], None]
    web = read(ROOT / "sph_reply" / "blogger_web.py")
    assert f'"{AI_BAD}"' in web and f'"{MAT_BAD}"' in web


# ---- 页面：「你已经下载过小助手」 ----

def test_upgrade_buttons_download_directly_without_the_where_dialog():
    js = read(WEBUI / "pages.js")
    link = _block(js, "  dlLink(key, text, fk, kind, direct) {", "  obStepBody(ob, s) {")
    assert "key === 'helper' && !direct ? e => this.helperWhere(e) : null" in link
    render = js[js.index("  renderOnboarding() {"):js.index("  // ---- 电脑 ----")]
    upd = render[render.index("const upd ="):render.index("const steps =")]
    assert "'ob-upd', null, true)" in upd                                # 「有新版小助手」里的按钮：直接下载
    pc = _from(js, "x.online && !x.material_cap ?", "]);\n  },")
    assert "fk + 'upd', null, true)" in pc                                # 电脑卡片里的升级按钮：直接下载
    assert js.count(", null, true)") == 2                               # 只有这两处；其余下载小助手照旧弹框
    assert "'ob-dl')" in js and "this.dlLink('helper', d => '下载小助手（' + d.version + ' · ' + blSize(d.size) + '）', 'ob-dl')" in js


def test_where_dialog_says_it_is_the_last_reported_place():
    js = read(WEBUI / "pages.js")
    where = js[js.index("  helperWhere("):]
    where = where[:where.index("\n  },")]
    assert "[h('b', {text: blName(x)}), '：上次运行时在 ', h('span', {text: x.install_dir})]" in where
    assert "旧版小助手没有报告位置，可以在电脑里搜索「启动小助手.cmd」" in where       # 旧版那句不变
    assert ("这是小助手上次运行时报告的位置，网站看不到你电脑里的文件，文件夹删掉了也会照旧显示。"
            "还在的话，打开里面的「启动小助手.cmd」就能启动；没有了就点「仍然下载」。") in where
    assert "打开这个文件夹里的「启动小助手.cmd」就能启动" not in where
