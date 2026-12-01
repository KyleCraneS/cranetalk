"""评论详情带上评论人的 IP 属地（目前只有小红书给；抖音、视频号的评论里没有这一项）。"""
import pytest

from sph_reply import service
from test_web_accounts import World


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def put_raw(w, aid, cid, raw):
    store = w.storage.view(aid)
    replies, _, followup = service.thread_info(raw, "A1号", "v2_a1@finder")
    store.update_snapshot(cid, raw=raw, replies=replies, like_count=0, followup=followup)


def test_detail_gives_the_ip_location_of_the_comment_and_its_replies(w):
    sub = {"commentId": "s/1==", "commentNickname": "小王", "commentContent": "同感", "commentCreatetime": 1,
           "ipLocation": "上海"}
    other = {"commentId": "s2", "commentNickname": "小李", "commentContent": "[赞]", "commentCreatetime": 2}
    put_raw(w, w.a1, "1001", {"commentId": "1001", "commentContent": "看这个", "ipLocation": "广东",
                              "levelTwoComment": [sub, other]})
    d = w.client("alice").get(f"/api/accounts/{w.a1}/comments/1001").json()
    assert d["ip_location"] == "广东"
    by_id = {r["id"]: r for r in d["replies"]}
    assert by_id["s/1=="]["ip_location"] == "上海" and by_id["s2"]["ip_location"] == ""


def test_comments_without_an_ip_location_give_an_empty_one(w):
    d = w.client("alice").get(f"/api/accounts/{w.a1}/comments/1001").json()
    assert d["ip_location"] == ""


@pytest.mark.parametrize("odd", [123, ["广东"], {"x": 1}, "x" * 40, "  "])
def test_odd_ip_locations_are_not_passed_on(w, odd):
    put_raw(w, w.a1, "1001", {"commentId": "1001", "ipLocation": odd})
    d = w.client("alice").get(f"/api/accounts/{w.a1}/comments/1001").json()
    assert d["ip_location"] == ""
