"""弹验证时留证据——命中了哪一项、停在哪个页面、服务器浏览器截图；网页上只给执行者的主人和管理员看。"""
import pytest

from sph_reply.platforms import human_check as HC
from sph_reply.platforms.human_check import CaptchaError, evidence_of, hits_text
from test_blogger_kuaishou_web import make_account
from test_kuaishou_blogger import PID, Rig, rest, profile_feed
from test_web_bloggers import H, World  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\nfake"


class ShotPage:
    def __init__(self, url="https://www.douyin.com/user/MS4x?from=secret&x=1", shot=PNG, fail=False):
        self._url, self._shot, self._fail = url, shot, fail

    def url(self):
        if self._fail:
            raise RuntimeError("断了")
        return self._url

    def screenshot(self):
        if self._fail:
            raise RuntimeError("断了")
        return self._shot


def test_evidence_keeps_host_path_and_shot_without_query():
    ev = evidence_of(ShotPage(), "页面上有看得见的验证框")
    assert ev == {"hit": "页面上有看得见的验证框", "where": "www.douyin.com/user/MS4x", "shot": PNG,
                  "url": "https://www.douyin.com/user/MS4x?from=secret&x=1"}     # 完整网址只在内存（重开页面用）


def test_evidence_never_raises_and_drops_oversize_shot():
    assert evidence_of(ShotPage(fail=True), "x") == {"hit": "x", "where": "", "shot": b"", "url": ""}
    assert evidence_of(ShotPage(shot=b"x" * (HC.SHOT_MAX + 1)), "x")["shot"] == b""
    assert evidence_of(object(), "x")["shot"] == b""


def test_hits_text():
    assert hits_text({"url_hit": True, "el_hit": False, "text_hit": True}) == "网址带 captcha／verify、页面上有验证提示字"
    assert hits_text({}) == "" and hits_text(None) == ""


def test_captcha_error_carries_evidence_default_none():
    assert CaptchaError().evidence is None
    assert CaptchaError(evidence={"hit": "a"}).evidence == {"hit": "a"}


def test_kuaishou_captcha_has_evidence():
    rig = Rig()
    rig.world.first = [rest(profile_feed(["3xa1"]))]
    rig.world.captcha = True
    with pytest.raises(CaptchaError) as e:
        rig.client.list_videos(PID, 15)
    ev = e.value.evidence
    assert ev["hit"] == "页面上有看得见的验证框" and ev["where"] == "www.kuaishou.com/profile/" + PID
    rig.world.captcha = False
    rig.world.lands_on = "https://www.kuaishou.com/captcha/verify?token=secret"
    with pytest.raises(CaptchaError) as e:
        rig.client.read_nickname(PID)
    assert e.value.evidence["hit"] == "停在快手的验证页" and "secret" not in e.value.evidence["where"]


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    yield world
    world.manager.stop()
    world.storage.close()


def server_helper(w, web):
    aid = make_account(w, w.alice, "douyin", "d1")
    r = web.post("/api/helpers/server", json={"kind": "server_douyin", "account_id": aid}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()["helper_id"]


def test_keep_proof_logs_hit_and_page_without_content(w):
    web = w.client("alice")
    hid = server_helper(w, web)
    w.service.keep_captcha_proof(hid, {"hit": "页面上有看得见的验证框", "where": "www.douyin.com/user/MS4x", "shot": PNG})
    view = w.service.captcha_proof_view(hid)
    assert view["hit"] == "页面上有看得见的验证框" and view["where"] == "www.douyin.com/user/MS4x" and view["shot"] is True
    mine = next(h for h in web.get("/api/bloggers/overview").json()["helpers"] if h["id"] == hid)
    assert mine["captcha_proof"]["shot"] is True and "fake" not in str(mine["captcha_proof"])
    w.service.keep_captcha_proof(hid + 999, None)                                # 旧客户端没给证据：照样记、不出错
    assert w.service.captcha_proof_view(hid + 999)["hit"] == "没记下"


def test_shot_only_for_owner_and_admin_and_cleared_on_resume(w):
    alice, bob, boss = w.client("alice"), w.client("bob"), w.client("boss")
    hid = server_helper(w, alice)
    assert alice.get(f"/api/helpers/{hid}/captcha-shot").status_code == 404     # 还没有截图
    w.service.keep_captcha_proof(hid, {"hit": "a", "where": "b", "shot": PNG})
    r = alice.get(f"/api/helpers/{hid}/captcha-shot")
    assert r.status_code == 200 and r.content == PNG and r.headers["content-type"] == "image/png"
    assert r.headers["cache-control"] == "no-store"
    assert boss.get(f"/api/helpers/{hid}/captcha-shot").status_code == 200
    assert bob.get(f"/api/helpers/{hid}/captcha-shot").status_code == 404
    assert alice.post(f"/api/helpers/{hid}/resume", headers=H).status_code == 200
    assert alice.get(f"/api/helpers/{hid}/captcha-shot").status_code == 404
    assert w.service.captcha_proof_view(hid) is None
    w.service.keep_captcha_proof(hid, {"hit": "a", "where": "b", "shot": PNG})
    assert alice.delete(f"/api/helpers/{hid}", headers=H).status_code == 200
    assert hid not in w.service.captcha_proof                                  # 移除执行者也清掉


def test_page_shows_proof_row_and_shot_button():
    from pathlib import Path
    pages = (Path(__file__).resolve().parent.parent / "sph_reply" / "webui" / "pages.js").read_text(encoding="utf-8")
    assert "this.proofRow(x, name, fk, now)" in pages and "'/api/helpers/' + x.id + '/captcha-shot?at='" in pages
    assert "btn('看截图'" in pages and "没截到图" in pages
