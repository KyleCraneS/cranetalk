"""评论详情带上存好的图片、贴纸；从我们自己的服务器读图（comment_images）。"""
from urllib.parse import quote

import pytest

from sph_reply import comment_images as ci
from sph_reply import service
from test_web_accounts import World

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 40
GIF = b"GIF89a" + b"\0" * 40
DY = "https://p9-sign.douyinpic.com/a~tplv.webp?x-expires=1"


class Resp:
    def __init__(self, body):
        self.status_code, self.body = 200, body

    def iter_content(self, size):
        yield self.body

    def close(self):
        pass


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    world.root = tmp_path / "img"
    world.manager.file_cfg["comment_images"] = {"dir": str(world.root)}
    return world


def put_raw(w, aid, cid, raw):
    """把评论 raw_json 换成带图的（同步时客户端填的 images、楼中楼的 levelTwoComment）。"""
    store = w.storage.view(aid)
    replies, _, followup = service.thread_info(raw, "A1号", "v2_a1@finder")
    store.update_snapshot(cid, raw=raw, replies=replies, like_count=0, followup=followup)


def keep(w, aid, cid, *bodies):
    left = list(bodies)
    ci.Keeper(w.root, aid, get=lambda url, **kw: Resp(left.pop(0))).keep([(cid, [DY] * len(bodies))])


def img_url(aid, cid, n):
    return f"/api/accounts/{aid}/comment-image?id={quote(cid, safe='')}&n={n}"


def test_detail_lists_the_saved_images_and_how_many_are_still_missing(w):
    put_raw(w, w.a1, "1001", {"commentId": "1001", "commentContent": "看这个", "images": [DY, DY]})
    keep(w, w.a1, "1001", PNG)
    alice = w.client("alice")
    d = alice.get(f"/api/accounts/{w.a1}/comments/1001").json()
    assert d["images"] == [img_url(w.a1, "1001", 0)] and d["images_missing"] == 1
    r = alice.get(d["images"][0])
    assert r.status_code == 200 and r.content == PNG and r.headers["content-type"] == "image/png"
    assert "private" in r.headers["cache-control"]
    assert alice.get(img_url(w.a1, "1001", 1)).status_code == 404       # 还没存到的那张
    assert alice.get(img_url(w.a1, "1003", 0)).status_code == 404


def test_comments_without_images_say_so(w):
    d = w.client("alice").get(f"/api/accounts/{w.a1}/comments/1001").json()
    assert d["images"] == [] and d["images_missing"] == 0
    assert all("images" not in r for r in d["replies"])


def test_replies_carry_their_own_images(w):
    sub = {"commentId": "s/1==", "commentNickname": "小王", "commentContent": "", "commentCreatetime": 1,
           "images": [DY]}
    other = {"commentId": "s2", "commentNickname": "小李", "commentContent": "[赞]", "commentCreatetime": 2,
             "images": [DY]}
    put_raw(w, w.a1, "1001", {"commentId": "1001", "commentContent": "看这个", "levelTwoComment": [sub, other]})
    keep(w, w.a1, "s/1==", GIF)
    d = w.client("alice").get(f"/api/accounts/{w.a1}/comments/1001").json()
    by_id = {r["id"]: r for r in d["replies"]}
    assert by_id["s/1=="]["images"] == [img_url(w.a1, "s/1==", 0)] and by_id["s/1=="]["images_missing"] == 0
    assert by_id["s2"]["images"] == [] and by_id["s2"]["images_missing"] == 1
    r = w.client("alice").get(by_id["s/1=="]["images"][0])
    assert r.status_code == 200 and r.headers["content-type"] == "image/gif"


def test_only_people_who_can_see_the_account_get_its_images(w):
    put_raw(w, w.a1, "1001", {"commentId": "1001", "images": [DY]})
    keep(w, w.a1, "1001", PNG)
    url = img_url(w.a1, "1001", 0)
    assert w.client("bob").get(url).status_code == 404
    assert w.client("boss").get(url).status_code == 200
    assert w.client().get(url).status_code == 401
    assert w.client("alice").get(f"/api/accounts/{w.a1}/comment-image?id=1001&n=x").status_code == 400     # 请求格式不对


def test_a_relative_folder_is_never_read(w):
    put_raw(w, w.a1, "1001", {"commentId": "1001", "images": [DY]})
    keep(w, w.a1, "1001", PNG)
    w.manager.file_cfg["comment_images"] = {"dir": "data/comment-images"}     # 没按项目文件夹算好：当没有
    alice = w.client("alice")
    d = alice.get(f"/api/accounts/{w.a1}/comments/1001").json()
    assert d["images"] == [] and d["images_missing"] == 1
    assert alice.get(img_url(w.a1, "1001", 0)).status_code == 404
