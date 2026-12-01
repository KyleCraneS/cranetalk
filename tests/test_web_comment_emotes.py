"""评论详情带上表情表（B站评论的 [doge] 这类表情码对应的图片地址；只留 i0–i2.hdslb.com 的 https 地址）。"""
import pytest

from sph_reply import service
from test_web_accounts import World

DOGE = "https://i0.hdslb.com/bfs/emote/doge.png"
LAUGH = "https://i1.hdslb.com/bfs/emote/laugh.png"


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def put_raw(w, aid, cid, raw):
    store = w.storage.view(aid)
    replies, _, followup = service.thread_info(raw, "A1号", "v2_a1@finder")
    store.update_snapshot(cid, raw=raw, replies=replies, like_count=0, followup=followup)


def detail(w, cid="1001"):
    return w.client("alice").get(f"/api/accounts/{w.a1}/comments/{cid}").json()


def test_detail_gives_emotes_of_comment_and_replies(w):
    sub = {"commentId": "s1", "commentNickname": "小王", "commentContent": "[笑哭]", "commentCreatetime": 1,
           "emotes": {"[笑哭]": LAUGH}}
    other = {"commentId": "s2", "commentNickname": "小李", "commentContent": "好", "commentCreatetime": 2}
    put_raw(w, w.a1, "1001", {"commentId": "1001", "commentContent": "[doge]", "emotes": {"[doge]": DOGE},
                              "levelTwoComment": [sub, other]})
    d = detail(w)
    assert d["emotes"] == {"[doge]": DOGE}
    by_id = {r["id"]: r for r in d["replies"]}
    assert by_id["s1"]["emotes"] == {"[笑哭]": LAUGH} and by_id["s2"]["emotes"] == {}


def test_comment_without_emotes_gives_an_empty_one(w):
    put_raw(w, w.a1, "1001", {"commentId": "1001", "commentContent": "看这个"})
    assert detail(w)["emotes"] == {}


@pytest.mark.parametrize("odd", ["abc", ["[doge]"], 5, None])
def test_emotes_that_are_not_a_dict_are_dropped(w, odd):
    put_raw(w, w.a1, "1001", {"commentId": "1001", "emotes": odd})
    assert detail(w)["emotes"] == {}


def test_odd_emotes_are_dropped(w):
    odd = {
        "[http]": "http://i0.hdslb.com/a.png",
        "[别家]": "https://example.com/a.png",
        "[i3]": "https://i3.hdslb.com/a.png",
        "[像]": "https://i0.hdslb.com.evil.com/a.png",
        "[数字]": 5,
        "[空]": None,
        "没有括号": "https://i0.hdslb.com/a.png",
        "[doge]": DOGE,
    }
    put_raw(w, w.a1, "1001", {"commentId": "1001", "emotes": odd,
                              "levelTwoComment": [{"commentId": "s1", "commentContent": "x", "emotes": odd}]})
    d = detail(w)
    assert d["emotes"] == {"[doge]": DOGE}
    assert d["replies"][0]["emotes"] == {"[doge]": DOGE}


def test_at_most_fifty_emotes_are_kept(w):
    many = {f"[e{i:02d}]": f"https://i2.hdslb.com/e{i}.png" for i in range(61)}
    put_raw(w, w.a1, "1001", {"commentId": "1001", "emotes": many})
    got = detail(w)["emotes"]
    assert len(got) == 50
    assert list(got) == list(many)[:50]
