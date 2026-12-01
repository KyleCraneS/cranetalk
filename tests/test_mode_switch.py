"""回复方式的总开关（选的「改法 A」）和「切到自动时待处理里的拟稿跟着发」。

- 顶栏在「全部账号」时显示自己名下各号的实际回复方式（state 的 mode_counts）；各号不同时三个都不亮。
- POST /api/mode {mode}：自己的默认回复方式改成它，自己名下每个号单独设的回复方式清掉（号的其他单独设置不动）；
  dry_run=true 只返回会变的号和条数，不改任何东西（顶栏弹框用）。别人的号不动。
- 从「我确认后发」切到「延迟自动发」「全自动」（顶栏、设置页、号的设置都算）：待处理里 AI 拟好、等确认的回复
  排进发送队列（全自动马上排、延迟模式等设定的分钟数），按发送节奏发。转人工的、正在改写的、按回复比例
  本来不自动回的留在待处理。延迟和全自动之间切换不动待处理（那时候的待确认多半是人撤回的）。
"""
from __future__ import annotations

import pytest

from sph_reply import service
from sph_reply.config import load_config
from sph_reply.store import Store
from test_engine_speed import NOON as FARM_NOON
from test_engine_speed import Farm
from test_web_accounts import H, NOON, World


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def statuses(w, aid):
    return {r["comment_id"]: r["status"] for r in w.storage.view(aid).all()}


def mode_of(w, aid):
    return w.storage.effective_config(w.manager.file_cfg, aid)["reply"]["mode"]


def drafted(w, aid):
    return sorted(cid for cid, s in statuses(w, aid).items() if s == "drafted")


# ======================= 顶栏显示各号的实际情况 =======================

def test_state_counts_modes_of_my_own_accounts(w):
    alice, boss = w.client("alice"), w.client("boss")
    s = alice.get("/api/state").json()
    assert s["mode_counts"] == {"review": 2, "delay": 0, "auto": 0} and s["mode"] == "review"
    r = alice.put(f"/api/accounts/{w.a1}/settings", json={"overrides": {"reply": {"mode": "delay"}}}, headers=H)
    assert r.status_code == 200
    s = alice.get("/api/state").json()
    assert s["mode_counts"] == {"review": 1, "delay": 1, "auto": 0}
    # 管理员的「全部账号」列得到别人的号，但顶栏改的是自己的默认：只数自己名下的号
    assert boss.get("/api/state").json()["mode_counts"] == {"review": 0, "delay": 0, "auto": 0}
    # 单个号的状态不带 mode_counts（顶栏只管这个号）
    assert "mode_counts" not in alice.get(f"/api/state?account={w.a1}").json()


# ======================= 总开关 =======================

def test_dry_run_lists_changes_and_changes_nothing(w):
    alice = w.client("alice")
    alice.put(f"/api/accounts/{w.a1}/settings", json={"overrides": {"reply": {"mode": "delay"}}}, headers=H)
    before = {aid: statuses(w, aid) for aid in (w.a1, w.a2, w.b1)}
    a2_drafts = drafted(w, w.a2)
    assert a2_drafts
    r = alice.post("/api/mode", json={"mode": "auto", "dry_run": True}, headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [(c["id"], c["from"], c["to"]) for c in body["changes"]] == [(w.a1, "delay", "auto"), (w.a2, "review", "auto")]
    assert body["changes"][0]["nickname"] == "A1号"
    assert body["release"] == len(a2_drafts) and body["hold"] == 0
    assert {aid: statuses(w, aid) for aid in (w.a1, w.a2, w.b1)} == before        # 什么都没改
    assert mode_of(w, w.a1) == "delay" and mode_of(w, w.a2) == "review"


def test_switch_applies_to_all_my_accounts_and_releases_drafts(w):
    alice = w.client("alice")
    r = alice.put(f"/api/accounts/{w.a1}/settings",
                  json={"overrides": {"reply": {"mode": "review", "delay_minutes": 30}}}, headers=H)
    assert r.status_code == 200
    a1_drafts, a2_drafts, b1_before = drafted(w, w.a1), drafted(w, w.a2), statuses(w, w.b1)
    assert a1_drafts and a2_drafts
    r = alice.post("/api/mode", json={"mode": "auto"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["released"] == len(a1_drafts) + len(a2_drafts) and r.json()["held"] == 0
    assert mode_of(w, w.a1) == mode_of(w, w.a2) == "auto"
    over = w.storage.get_setting(f"account:{w.a1}", "overrides")
    assert "mode" not in over["reply"] and over["reply"]["delay_minutes"] == 30     # 号的其他单独设置不动
    assert w.storage.get_setting(f"user:{w.alice}", "overrides")["reply"]["mode"] == "auto"
    for aid, cids in ((w.a1, a1_drafts), (w.a2, a2_drafts)):
        view = w.storage.view(aid)
        for cid in cids:
            row = view.get(cid)
            assert row["status"] == "approved" and row["send_after"] == NOON        # 全自动：马上排进队列
    assert statuses(w, w.b1) == b1_before and mode_of(w, w.b1) == "review"          # 别人的号不动
    s = alice.get("/api/state").json()
    assert s["mode"] == "auto" and s["mode_counts"] == {"review": 0, "delay": 0, "auto": 2}
    # 再切回「我确认后发」：排好的都撤回等确认
    r = alice.post("/api/mode", json={"mode": "review"}, headers=H)
    assert r.json()["held"] == len(a1_drafts) + len(a2_drafts) and r.json()["released"] == 0
    assert drafted(w, w.a1) == a1_drafts and drafted(w, w.a2) == a2_drafts


def test_switch_also_moves_douyin_accounts_off_their_platform_default(w):
    """抖音的平台默认是「我确认后发」，盖过使用者的通用默认：顶栏切到别的方式时，名下的抖音号也要跟着变，
    不能弹框说会变、提示说切了，号却还是原样（「即使我换了但是抖音的没有变化」）。"""
    alice = w.client("alice")
    d1, _ = w.storage.upsert_account("douyin", "dy_a1", "抖音A1", "", NOON, owner_id=w.alice)
    d2, _ = w.storage.upsert_account("douyin", "dy_b1", "抖音B1", "", NOON, owner_id=w.bob)
    assert mode_of(w, d1) == mode_of(w, d2) == "review"
    plan = alice.post("/api/mode", json={"mode": "delay", "dry_run": True}, headers=H).json()
    assert sorted(c["id"] for c in plan["changes"]) == sorted([w.a1, w.a2, d1])
    r = alice.post("/api/mode", json={"mode": "delay"}, headers=H)
    assert r.status_code == 200, r.text
    assert mode_of(w, d1) == mode_of(w, w.a1) == mode_of(w, w.a2) == "delay"
    assert r.json()["changed"] == 3
    assert mode_of(w, d2) == "review"                                               # 别人的抖音号不动
    alice.post("/api/mode", json={"mode": "auto"}, headers=H)
    assert mode_of(w, d1) == "auto"
    # 号自己单独设的照样被总开关清掉；之后单独改这个号也照样盖过总开关
    alice.put(f"/api/accounts/{d1}/settings", json={"overrides": {"reply": {"mode": "review"}}}, headers=H)
    assert mode_of(w, d1) == "review" and mode_of(w, w.a1) == "auto"
    r = alice.post("/api/mode", json={"mode": "auto"}, headers=H)
    assert mode_of(w, d1) == "auto" and r.json()["changed"] == 1


def test_changed_counts_only_accounts_that_really_changed(w):
    alice = w.client("alice")
    alice.post("/api/mode", json={"mode": "delay"}, headers=H)
    r = alice.post("/api/mode", json={"mode": "delay"}, headers=H)
    assert r.json()["changed"] == 0


def test_default_settings_mode_also_moves_douyin_accounts(w):
    """设置页改「默认回复方式」也一样：跟着默认走的抖音号一起变，卡片上写「沿用默认」才名副其实。"""
    alice = w.client("alice")
    d1, _ = w.storage.upsert_account("douyin", "dy_a1", "抖音A1", "", NOON, owner_id=w.alice)
    r = alice.put("/api/settings", json={"reply": {"mode": "auto"}}, headers=H)
    assert r.status_code == 200, r.text
    assert mode_of(w, d1) == mode_of(w, w.a1) == "auto"
    # 只改别的设置（不带回复方式）不碰平台层
    alice.put("/api/settings", json={"reply": {"delay_minutes": 30}}, headers=H)
    assert mode_of(w, d1) == "auto"


def test_switch_to_delay_waits_the_delay(w):
    alice = w.client("alice")
    cids = drafted(w, w.a2)
    r = alice.post("/api/mode", json={"mode": "delay"}, headers=H)
    assert r.status_code == 200
    delay = w.storage.effective_config(w.manager.file_cfg, w.a2)["reply"]["delay_minutes"]
    assert {w.storage.view(w.a2).get(c)["send_after"] for c in cids} == {NOON + delay * 60}


def test_mode_switch_checks_input(w):
    alice = w.client("alice")
    assert alice.post("/api/mode", json={"mode": "fast"}, headers=H).status_code == 400
    assert alice.post("/api/mode", json={}, headers=H).status_code == 400
    assert w.client().post("/api/mode", json={"mode": "auto"}, headers=H).status_code == 401
    assert mode_of(w, w.a1) == "review"


# ======================= 号的设置、我的默认设置也放出拟稿 =======================

def test_account_switch_releases_only_when_leaving_review(w):
    alice = w.client("alice")
    cids = drafted(w, w.a2)
    r = alice.put(f"/api/accounts/{w.a2}/settings", json={"overrides": {"reply": {"mode": "auto"}}}, headers=H)
    assert r.status_code == 200 and r.json()["released"] == len(cids)
    assert drafted(w, w.a2) == []
    # 全自动下人手撤回一条，再切到延迟：撤回的那条不会被放出去
    held = alice.post(f"/api/accounts/{w.a2}/comments/{cids[0]}/hold", headers=H)
    assert held.json()["status"] == "drafted"
    r = alice.put(f"/api/accounts/{w.a2}/settings", json={"overrides": {"reply": {"mode": "delay"}}}, headers=H)
    assert r.json()["released"] == 0 and drafted(w, w.a2) == [cids[0]]


def test_default_settings_switch_releases_drafts(w):
    alice = w.client("alice")
    total = len(drafted(w, w.a1)) + len(drafted(w, w.a2))
    r = alice.put("/api/settings", json={"reply": {"mode": "auto"}}, headers=H)
    assert r.status_code == 200 and r.json()["released"] == total
    assert drafted(w, w.a1) == drafted(w, w.a2) == []


# ======================= 哪些留在待处理 =======================

def _review_store(per=40):
    client, store, cfg = Farm(posts=1, per=per), Store(), load_config()
    cfg["reply"].update(mode="review", fallback_templates=["谢谢"])
    cfg["filter"]["flag_keywords"] = ["电话"]
    service.sync(client, store, cfg, now=FARM_NOON)
    service.draft(store, cfg, None, now=FARM_NOON)
    return store, cfg


def test_release_keeps_flagged_rewriting_and_ratio_excluded():
    store, cfg = _review_store()
    rows = {r["comment_id"]: r for r in store.all()}
    flagged = {c for c, r in rows.items() if r["status"] == "flagged"}
    drafts = sorted(c for c, r in rows.items() if r["status"] == "drafted")
    assert flagged and len(drafts) > 10
    rewriting = drafts[0]
    service._rewriting.add((id(store), rewriting))
    try:
        auto = {**cfg, "reply": {**cfg["reply"], "mode": "auto", "auto_ratio": 50}}
        keep = {c for c in drafts[1:] if service._bucket(c) >= 50 and rows[c]["rule_id"] is None and not rows[c]["lead"]}
        go = set(drafts[1:]) - keep
        assert keep and go
        assert service.release_drafted(store, auto, FARM_NOON + 5, dry_run=True) == len(go)
        assert {r["comment_id"] for r in store.all() if r["status"] == "drafted"} == set(drafts)    # 只是数一数
        assert service.release_drafted(store, auto, FARM_NOON + 5) == len(go)
    finally:
        service._rewriting.discard((id(store), rewriting))
    after = {r["comment_id"]: r for r in store.all()}
    assert {c for c, r in after.items() if r["status"] == "approved"} == go
    assert all(after[c]["send_after"] == FARM_NOON + 5 for c in go)
    assert {c for c, r in after.items() if r["status"] == "drafted"} == keep | {rewriting}
    assert {c for c, r in after.items() if r["status"] == "flagged"} == flagged       # 转人工的留给人
    # 我确认后发：不放
    assert service.release_drafted(store, cfg, FARM_NOON + 9) == 0
