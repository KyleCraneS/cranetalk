"""评论页的表情图和评论图片：views.js 的 richText、msgImages，core.js 的 showText 认小红书的 [xxR]。

在 node 里直接跑这几个函数（h 换成记下参数的假函数，不碰页面）。"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

WEBUI = Path(__file__).resolve().parent.parent / "sph_reply" / "webui"


def test_index_loads_the_emoji_table_after_core_and_it_is_served():
    page = (WEBUI / "index.html").read_text(encoding="utf-8")
    scripts = re.findall(r'<script defer src="/static/([\w.-]+)"', page)
    assert scripts[:2] == ["core.js", "emoji.js"] and "views.js" in scripts
    from sph_reply.web import ASSET_TYPES
    assert "emoji.js" in ASSET_TYPES
    table = (WEBUI / "emoji.js").read_text(encoding="utf-8")
    assert '["[偷笑R]", "https://picasso-static.xiaohongshu.com/' in table
    assert '["[赞]", "https://p3-pc-sign.douyinpic.com/' in table


def _block(src: str, start: str, end: str) -> str:
    i = src.index(start)
    return src[i:src.index(end, i)]


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")
def test_rich_text_and_images_in_node():
    views = (WEBUI / "views.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    code = (_block(views, "function richText", "/** 评论或楼中楼带不带图")
            + _block(views, "const hasImages", "/** 评论或楼中楼下面的图片")
            + _block(views, "function msgImages", "/** 作品的名字"))
    script = r"""
const fs = require('fs'), vm = require('vm');
const box = {console, window: {}, document: {addEventListener() {}}, navigator: {}, location: {}, setTimeout, clearTimeout};
vm.createContext(box);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8') + '\n' + fs.readFileSync(process.argv[2], 'utf8')
  + '\nh = (tag, attrs, ...kids) => ({tag, attrs, kids: kids.flat(Infinity).filter(k => k !== null && k !== undefined && k !== false), addEventListener() {}});\n'
  + process.argv[3] + '\n;this.out = {showText, richText, msgImages, hasImages};', box);
box.App = {acct: id => ({1: {account: {platform: 'xiaohongshu'}}, 2: {account: {platform: 'channels'}},
                         3: {account: {platform: 'douyin'}}})[id]};
const {showText, richText, msgImages, hasImages} = box.out;
const brief = xs => xs.map(x => typeof x === 'string' ? x : {tag: x.tag, cls: x.attrs.class, alt: x.attrs.alt,
  src: String(x.attrs.src || '').slice(0, 40), ref: x.attrs.referrerpolicy, lazy: x.attrs.loading});
const imgs = msgImages({images: ['/api/accounts/1/comment-image?id=c&n=0', 'https://evil.example/x.png'], images_missing: 2});
process.stdout.write(JSON.stringify({
  show: showText('[偷笑R][赞][不存在R]'),
  xhs: brief(richText('好看[偷笑R]啊[不存在R]', 1)),
  dy: brief(richText('[赞][赞]', 3)),
  wx: richText('[偷笑]不错', 2),
  none: richText('[赞]', 99),
  empty: richText('', 1),
  has: [hasImages({}), hasImages({images: []}), hasImages({images_missing: 1}), hasImages({images: ['/api/x']})],
  no: msgImages({images: [], images_missing: 0}),
  imgs: {cls: imgs.attrs.class, links: imgs.kids.filter(k => k.tag === 'a').map(a => [a.attrs.class, a.attrs.href, a.attrs.target, a.kids[0].attrs.alt]),
         miss: imgs.kids.filter(k => k.tag === 'span').map(s => [s.attrs.class, s.attrs.text])},
  one: msgImages({images_missing: 1}).kids.map(s => s.attrs.text),
}));
"""
    r = subprocess.run(["node", "-e", script, str(WEBUI / "core.js"), str(WEBUI / "emoji.js"), code],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["show"] == "🤭👍[不存在R]"
    assert out["xhs"][0] == "好看" and out["xhs"][2] == "啊[不存在R]"
    assert out["xhs"][1] == {"tag": "img", "cls": "emo", "alt": "[偷笑R]", "ref": "no-referrer", "lazy": "lazy",
                             "src": "https://picasso-static.xiaohongshu.com/f"}
    assert [x["alt"] for x in out["dy"]] == ["[赞]", "[赞]"] and out["dy"][0]["src"].startswith("https://p3-pc-sign.douyinpic")
    assert out["wx"] == ["🤭不错"] and out["none"] == ["👍"] and out["empty"] == []
    assert out["has"] == [False, False, True, True] and out["no"] is None
    assert out["imgs"] == {"cls": "msg-imgs",
                           "links": [["msg-img", "/api/accounts/1/comment-image?id=c&n=0", "_blank", "评论里的图片"]],
                           "miss": [["msg-img-miss", "2 张图片 · 到平台查看"]]}
    assert out["one"] == ["图片 · 到平台查看"]


def test_kuaishou_emoji_table_is_served():
    table = (WEBUI / "emoji.js").read_text(encoding="utf-8")
    assert "kuaishou: new Map([" in table
    body = table[table.index("kuaishou: new Map(["):]
    assert re.search(r'\["\[[^\[\]]{1,8}\]", "https://[^"]*(wskwai\.com|kwimgs\.com)/', body)
    assert "快手" in table.split("'use strict'")[0]


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")
def test_kuaishou_comment_renders_emoji_image():
    views = (WEBUI / "views.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    code = _block(views, "function richText", "/** 评论或楼中楼带不带图")
    script = r"""
const fs = require('fs'), vm = require('vm');
const box = {console, window: {}, document: {addEventListener() {}}, navigator: {}, location: {}, setTimeout, clearTimeout};
vm.createContext(box);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8') + '\n' + fs.readFileSync(process.argv[2], 'utf8')
  + '\nh = (tag, attrs, ...kids) => ({tag, attrs, kids: kids.flat(Infinity).filter(k => k !== null && k !== undefined && k !== false), addEventListener() {}});\n'
  + process.argv[3] + '\n;this.out = {richText, PLATFORM_EMOJI};', box);
box.App = {acct: id => ({4: {account: {platform: 'kuaishou'}}})[id]};
const {richText, PLATFORM_EMOJI} = box.out;
const first = [...PLATFORM_EMOJI.kuaishou.keys()][0];
const brief = xs => xs.map(x => typeof x === 'string' ? x : {tag: x.tag, cls: x.attrs.class, alt: x.attrs.alt,
  src: x.attrs.src, ref: x.attrs.referrerpolicy, lazy: x.attrs.loading});
process.stdout.write(JSON.stringify({
  first, size: PLATFORM_EMOJI.kuaishou.size,
  hit: brief(richText('好看' + first + '啊[不存在的码]', 4)),
  miss: richText('[不存在的码]', 4),
}));
"""
    r = subprocess.run(["node", "-e", script, str(WEBUI / "core.js"), str(WEBUI / "emoji.js"), code],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["size"] >= 50
    assert out["hit"][0] == "好看" and out["hit"][2] == "啊[不存在的码]"
    img = out["hit"][1]
    assert (img["tag"], img["cls"], img["alt"], img["ref"], img["lazy"]) == ("img", "emo", out["first"], "no-referrer", "lazy")
    assert img["src"].startswith("https://") and ("wskwai.com" in img["src"] or "kwimgs.com" in img["src"])
    assert out["miss"] == ["[不存在的码]"]


# ---------------------------------------------------------------- 小黑盒：[cube_doge]、[grandemoji_做个好梦] 这种码

HEYBOX_HOSTS = ("https://imgheybox.max-c.com/", "https://cdn.max-c.com/")


def test_heybox_emoji_table_is_served():
    table = (WEBUI / "emoji.js").read_text(encoding="utf-8")
    assert "heybox: new Map([" in table
    body = _block(table, "heybox: new Map([", "]),")
    rows = re.findall(r'\["(\[[^"]+\])", "([^"]+)"\]', body)
    assert len(rows) == 164
    assert any(code == "[cube_doge]" for code, _ in rows)
    assert all(re.fullmatch(r"\[(cube|heygirl|grandemoji|bigemoji)_[^\[\]]{1,10}\]", code) for code, _ in rows)
    assert all(url.startswith(HEYBOX_HOSTS) for _, url in rows)
    assert "小黑盒" in table.split("'use strict'")[0]


def test_build_emoji_only_rewrites_the_named_block():
    """--only heybox：别的平台的块逐字不变（重新联网取抖音的表，图片地址带过期签名，整表都会变）。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("build_emoji", WEBUI.parent.parent / "design" / "build_emoji.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    old = (WEBUI / "emoji.js").read_text(encoding="utf-8")
    table = mod.heybox()
    assert len(table) == 164 and "[cube_doge]" in table
    new = mod.replace_block(old, "heybox", table)
    for name in ("douyin", "xiaohongshu", "kuaishou"):
        assert _block(new, f"  {name}: new Map([", "  ]),") == _block(old, f"  {name}: new Map([", "  ]),")
    assert mod.replace_block(new, "heybox", table) == new                # 再跑一次不变
    assert new.count("heybox: new Map([") == 1
    with pytest.raises(SystemExit):
        mod.replace_block(old, "heybox", {})                              # 空表不写


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")
def test_heybox_comment_renders_emoji_image():
    views = (WEBUI / "views.js").read_text(encoding="utf-8").replace("\r\n", "\n")
    code = _block(views, "function richText", "/** 评论或楼中楼带不带图")
    script = r"""
const fs = require('fs'), vm = require('vm');
const box = {console, window: {}, document: {addEventListener() {}}, navigator: {}, location: {}, setTimeout, clearTimeout};
vm.createContext(box);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8') + '\n' + fs.readFileSync(process.argv[2], 'utf8')
  + '\nh = (tag, attrs, ...kids) => ({tag, attrs, kids: kids.flat(Infinity).filter(k => k !== null && k !== undefined && k !== false), addEventListener() {}});\n'
  + process.argv[3] + '\n;this.out = {richText, PLATFORM_EMOJI};', box);
box.App = {acct: id => ({5: {account: {platform: 'heybox'}}, 3: {account: {platform: 'douyin'}}})[id]};
const {richText, PLATFORM_EMOJI} = box.out;
const long = [...PLATFORM_EMOJI.heybox.keys()].find(k => k.startsWith('[grandemoji_'));
const brief = xs => xs.map(x => typeof x === 'string' ? x : {tag: x.tag, cls: x.attrs.class, alt: x.attrs.alt,
  src: x.attrs.src, ref: x.attrs.referrerpolicy, lazy: x.attrs.loading});
process.stdout.write(JSON.stringify({
  long, size: PLATFORM_EMOJI.heybox.size,
  hit: brief(richText('好[cube_doge]啊' + long + '[cube_不存在][赞]', 5)),
  dy: richText('[cube_doge]', 3),
}));
"""
    r = subprocess.run(["node", "-e", script, str(WEBUI / "core.js"), str(WEBUI / "emoji.js"), code],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["size"] == 164 and len(out["long"]) > 10        # 比别的平台的码长（别的平台只认里面 1–8 个字）
    hit = out["hit"]
    # 表里没有的码照旧是文字；[赞] 不是小黑盒的码，不画成图（纯文字里的 [赞] 本来就由 showText 换成 emoji，各平台一样）
    assert len(hit) == 5 and hit[0] == "好" and hit[2] == "啊" and hit[4] == "[cube_不存在]👍"
    for img, alt in ((hit[1], "[cube_doge]"), (hit[3], out["long"])):
        assert (img["tag"], img["cls"], img["alt"], img["ref"], img["lazy"]) == ("img", "emo", alt, "no-referrer", "lazy")
        assert img["src"].startswith(HEYBOX_HOSTS)
    assert out["dy"] == ["[cube_doge]"]                         # 别的平台的号不认小黑盒的码
