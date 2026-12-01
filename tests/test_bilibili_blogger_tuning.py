"""B站评论博主的可调参数：库里的读写和网页接口。"""
import pytest

from sph_reply.blogger_store import DEFAULT_TUNING
from sph_reply import config
from sph_reply.service import ActionError
from test_web_bloggers import H, w  # noqa: F401  (w 是夹具)


def _helper(w):
    return w.store.create_helper(w.alice, "电脑", 1000, config.DEFAULTS["blogger"])


def test_get_tuning_defaults(w):
    hid = _helper(w)
    assert w.store.get_tuning(hid) == DEFAULT_TUNING
    assert DEFAULT_TUNING == {"check_public": True, "readback_times": [5, 15, 25], "page_gap_min": 3,
                              "page_gap_max": 8, "max_scan_pages": 10}
    got = w.store.get_tuning(hid)
    got["readback_times"].append(99)                     # 改返回值不能污染默认值
    assert w.store.get_tuning(hid)["readback_times"] == [5, 15, 25]


def test_set_tuning_roundtrip(w):
    hid, other = _helper(w), _helper(w)
    out = w.store.set_tuning(hid, {"check_public": False, "readback_times": [2, 7.5], "page_gap_min": 0,
                                   "page_gap_max": 1, "max_scan_pages": 3})
    assert out == {"check_public": False, "readback_times": [2, 7.5], "page_gap_min": 0, "page_gap_max": 1,
                   "max_scan_pages": 3}
    assert w.store.get_tuning(hid) == out
    assert w.store.get_tuning(other) == DEFAULT_TUNING   # 别的电脑不受影响
    part = w.store.set_tuning(hid, {"max_scan_pages": 20})   # 只改一项，其余保留
    assert part["max_scan_pages"] == 20 and part["check_public"] is False and part["page_gap_max"] == 1


@pytest.mark.parametrize("bad", [
    {"readback_times": []},
    {"readback_times": [1, 2, 3, 4, 5, 6]},
    {"readback_times": [-1]},
    {"readback_times": [True]},
    {"readback_times": "5"},
    {"page_gap_min": 9, "page_gap_max": 8},
    {"page_gap_min": -1},
    {"page_gap_max": 2},                                  # 比已有的 page_gap_min=3 小
    {"max_scan_pages": 0},
    {"max_scan_pages": True},
    {"page_gap_min": True},
    {"check_public": "yes"},
])
def test_set_tuning_rejects_bad_values(w, bad):
    hid = _helper(w)
    with pytest.raises(ActionError):
        w.store.set_tuning(hid, bad)
    assert w.store.get_tuning(hid) == DEFAULT_TUNING     # 失败不留半截


def test_set_tuning_ignores_unknown_keys(w):
    hid = _helper(w)
    out = w.store.set_tuning(hid, {"comments_per_video": 5, "foo": 1, "max_scan_pages": 4})
    assert "comments_per_video" not in out and "foo" not in out and out["max_scan_pages"] == 4
    assert set(w.store.get_tuning(hid)) == set(DEFAULT_TUNING)
    w.store.set_tuning(hid, {"comments_per_video": 5})
    assert "comments_per_video" not in w.store.get_tuning(hid)


def test_patch_requires_owner(w):
    alice, bob, boss = w.client("alice"), w.client("bob"), w.client("boss")
    hid, _ = w.pair(alice)
    url = f"/api/blogger/helpers/{hid}/bilibili-tuning"
    assert alice.get(url).json() == DEFAULT_TUNING
    r = alice.patch(url, json={"max_scan_pages": 6, "comments_per_video": 9}, headers=H)
    assert r.status_code == 200 and r.json()["max_scan_pages"] == 6 and "comments_per_video" not in r.json()
    assert boss.get(url).json()["max_scan_pages"] == 6
    assert boss.patch(url, json={"page_gap_min": 1}, headers=H).status_code == 200
    bad = alice.patch(url, json={"readback_times": []}, headers=H)
    assert bad.status_code == 400 and bad.json()
    assert alice.get(url).json()["max_scan_pages"] == 6
    assert w.client().get(url).status_code in (401, 403)


def test_other_users_helper_is_404(w):
    alice, bob = w.client("alice"), w.client("bob")
    hid, _ = w.pair(alice)
    url = f"/api/blogger/helpers/{hid}/bilibili-tuning"
    assert bob.get(url).status_code == 404
    assert bob.patch(url, json={"max_scan_pages": 2}, headers=H).status_code == 404
    assert alice.get("/api/blogger/helpers/9999/bilibili-tuning").status_code == 404
    assert w.store.get_tuning(hid) == DEFAULT_TUNING
