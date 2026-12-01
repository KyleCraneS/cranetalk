"""评论里的图片和贴纸：同步时存一份（comment_images）。"""
from pathlib import Path

import pytest

from sph_reply import comment_images as ci

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 40
WEBP = b"RIFF\x10\0\0\0WEBPVP8 " + b"\0" * 40
DY = "https://p9-sign.douyinpic.com/tos-cn-i/abc~tplv.webp?x-expires=1&x-signature=s"
XHS = "https://sns-webpic-qc.xhscdn.com/202611/abc!nc_n_webp_mw_1"


class Resp:
    def __init__(self, status: int = 200, body: bytes = PNG) -> None:
        self.status_code, self.body, self.closed = status, body, False

    def iter_content(self, size: int):
        for i in range(0, len(self.body), size):
            yield self.body[i:i + size]

    def close(self) -> None:
        self.closed = True


class Http:
    def __init__(self, *bodies: object) -> None:
        self.bodies = list(bodies)
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url: str, **kw: object) -> Resp:
        self.calls.append((url, kw))
        body = self.bodies.pop(0) if self.bodies else PNG
        if isinstance(body, Exception):
            raise body
        return body if isinstance(body, Resp) else Resp(body=body)  # type: ignore[arg-type]


def test_kind_of_reads_the_bytes_not_the_name():
    assert ci.kind_of(PNG) == ("png", "image/png")
    assert ci.kind_of(WEBP) == ("webp", "image/webp")
    assert ci.kind_of(b"\xff\xd8\xff\xe0" + b"\0" * 10) == ("jpg", "image/jpeg")
    assert ci.kind_of(b"GIF89a" + b"\0" * 10) == ("gif", "image/gif")
    assert ci.kind_of(b"<html>not an image</html>") is None
    assert ci.kind_of(b"") is None


def test_only_platform_image_hosts_over_https():
    assert ci.allowed(DY) and ci.allowed(XHS)
    assert not ci.allowed(DY.replace("https://", "http://"))
    assert not ci.allowed("https://evil.example.com/a.png")
    assert not ci.allowed("https://douyinpic.com.evil.example/a.png")
    assert not ci.allowed("https://127.0.0.1/a.png")
    assert not ci.allowed("")


def test_folder_is_per_account_and_safe_for_any_comment_id(tmp_path: Path):
    a = ci.folder(tmp_path, 4, "@j/abc+/../../x==")
    assert a.parent == tmp_path / "4" and a.name.isalnum()
    assert ci.folder(tmp_path, 4, "same") == ci.folder(tmp_path, 4, "same")
    assert ci.folder(tmp_path, 4, "same") != ci.folder(tmp_path, 8, "same")


def test_keeper_saves_each_image_once_and_find_serves_it(tmp_path: Path):
    http = Http(PNG, WEBP)
    k = ci.Keeper(tmp_path, 4, get=http)
    assert k.keep([("c1", [DY, XHS])]) == 2
    assert [p.name for p in ci.saved(tmp_path, 4, "c1")] == ["0.png", "1.webp"]
    path, media = ci.find(tmp_path, 4, "c1", 1)
    assert path.read_bytes() == WEBP and media == "image/webp"
    assert ci.find(tmp_path, 4, "c1", 2) is None
    assert ci.find(tmp_path, 8, "c1", 0) is None              # 别的号的文件夹里没有
    assert k.keep([("c1", [DY, XHS])]) == 0                  # 存过的不再下载
    assert len(http.calls) == 2
    url, kw = http.calls[1]
    assert kw["allow_redirects"] is False and kw["timeout"] <= ci.TIMEOUT
    assert "xiaohongshu.com" in kw["headers"].get("Referer", "")    # 小红书的图带上小红书的来源
    assert "Referer" not in http.calls[0][1]["headers"]


def test_keeper_skips_bad_answers_without_writing(tmp_path: Path):
    big = Resp(body=PNG + b"\0" * ci.MAX_BYTES)
    http = Http(Resp(status=403), b"<html>", big, OSError("timeout"))
    k = ci.Keeper(tmp_path, 4, get=http)
    assert k.keep([("a", [DY]), ("b", [DY]), ("c", [DY]), ("d", [DY]),
                   ("e", ["https://evil.example.com/x.png"])]) == 0
    assert len(http.calls) == 4                              # 不是平台图片地址的不去拉
    assert big.closed
    assert not any(tmp_path.rglob("*.*"))                    # 半截文件、临时文件都没留下


def test_keeper_stops_at_the_per_run_cap_and_per_comment_cap(tmp_path: Path):
    http = Http()
    k = ci.Keeper(tmp_path, 4, get=http)
    jobs = [(f"c{i}", [DY]) for i in range(ci.MAX_PER_RUN + 5)]
    assert k.keep(jobs) == ci.MAX_PER_RUN
    assert k.keep([]) == 5                                   # 没存完的排着，下一次同步先存它们
    assert k.keep([]) == 0 and k.pending == []
    many = [("one", [DY] * (ci.MAX_PER_COMMENT + 3))]
    assert k.keep(many) == min(ci.MAX_PER_RUN, ci.MAX_PER_COMMENT)
    k.keep([])
    assert len(ci.saved(tmp_path, 4, "one")) == ci.MAX_PER_COMMENT


def test_keeper_stops_when_the_time_budget_is_used_up(tmp_path: Path):
    ticks = iter([0, 0, ci.RUN_SECONDS + 1, ci.RUN_SECONDS + 2])
    k = ci.Keeper(tmp_path, 4, get=Http(), clock=lambda: next(ticks))
    assert k.keep([("a", [DY]), ("b", [DY])]) == 1


def test_keeper_ignores_junk_jobs(tmp_path: Path):
    k = ci.Keeper(tmp_path, 4, get=Http())
    assert k.keep([("", [DY]), ("x", []), ("y", None), ("z", [None, 3])]) == 0   # type: ignore[list-item]


@pytest.mark.parametrize("n", [-1, ci.MAX_PER_COMMENT, "0", True])
def test_find_rejects_odd_indexes(tmp_path: Path, n: object):
    ci.Keeper(tmp_path, 4, get=Http()).keep([("c", [DY])])
    assert ci.find(tmp_path, 4, "c", n) is None                # type: ignore[arg-type]
