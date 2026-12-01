"""小红书、小黑盒博主主页网址解析（SERVER_PLATFORMS 里的两个新解析函数）。"""
import pytest

from sph_reply.blogger_service import (BAD_HEYBOX_URL, BAD_XIAOHONGSHU_URL, SERVER_PLATFORMS, ActionError,
                                       parse_heybox_blogger, parse_xiaohongshu_blogger)

UID = "5f1a2b3c4d5e6f7a8b9c0d1e"


@pytest.mark.parametrize("url", [
    f"https://www.xiaohongshu.com/user/profile/{UID}",
    f"https://xiaohongshu.com/user/profile/{UID}/",
    f"http://www.xiaohongshu.com/user/profile/{UID.upper()}?xsec_token=AB12&xsec_source=pc_feed",
])
def test_xiaohongshu_profile_urls(url):
    assert parse_xiaohongshu_blogger(url) == UID


@pytest.mark.parametrize("url", [
    "", "https://www.xiaohongshu.com/explore/" + UID, "https://xhslink.com/a/abc",
    "https://www.xiaohongshu.com/user/profile/123", f"https://evil.com/user/profile/{UID}",
    f"ftp://www.xiaohongshu.com/user/profile/{UID}", f"https://www.xiaohongshu.com/user/profile/{UID}/x",
])
def test_xiaohongshu_bad_urls(url):
    with pytest.raises(ActionError) as e:
        parse_xiaohongshu_blogger(url)
    assert str(e.value) == BAD_XIAOHONGSHU_URL


def test_heybox_profile_urls():
    assert parse_heybox_blogger("https://www.xiaoheihe.cn/app/user/profile/0012345678?x=1") == "12345678"
    for bad in ("", "https://www.xiaoheihe.cn/app/bbs/link/123", "https://www.xiaoheihe.cn/app/user/profile/0",
                "https://www.xiaoheihe.cn/app/user/profile/abc", "https://evil.cn/app/user/profile/1"):
        with pytest.raises(ActionError) as e:
            parse_heybox_blogger(bad)
        assert str(e.value) == BAD_HEYBOX_URL


def test_registered_as_server_platforms():
    assert SERVER_PLATFORMS["server_xiaohongshu"][0] == "xiaohongshu"
    assert SERVER_PLATFORMS["server_heybox"][0] == "heybox"
