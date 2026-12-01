"""抖音、小红书、快手、小黑盒评论里的表情码（[赞]、[偷笑R]、[cube_doge]）→ 平台自己的表情图，生成 sph_reply/webui/emoji.js。

两个平台的表情表都是公开接口，不用登录（核对）：
- 抖音 www.douyin.com/aweme/v1/web/emoji/list：display_name → emoji_url.url_list[0]（签名到 2036 年）
- 小红书 edith.xiaohongshu.com/api/im/redmoji/detail：image_name → image（picasso-static 静态图）
- 快手 cp.kuaishou.com 评论管理页自己发的 /rest/wd/pc/emotion/package/list：要登录才能取，所以不联网，
  读事先存好的 design/kuaishou-emotions.json：code（zh_CN 码）→ url（第一个小图网址）
- 小黑盒帖子页自己发的 /bbs/app/api/emojis/list：接口带签名，不联网，读 design/heybox-emojis.json
  （4 组 164 个）：code（[组名_表情名]）→ url（imgheybox.max-c.com／cdn.max-c.com）
平台加了新表情才要重跑；表里没有的码网页照旧显示文字。

用法：uv run python design/build_emoji.py（四个平台都重新生成；抖音、小红书要联网，抖音的图片地址带签名，整表都会变）
      uv run python design/build_emoji.py --only heybox（只重写这一个平台的块，别的块逐字不动）
"""
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

import requests

OUT = Path(__file__).resolve().parent.parent / "sph_reply" / "webui" / "emoji.js"
KUAISHOU_JSON = Path(__file__).resolve().parent / "kuaishou-emotions.json"
HEYBOX_JSON = Path(__file__).resolve().parent / "heybox-emojis.json"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"}
CODE_MAX = 8            # 和 core.js 认表情码的正则 \[[^\[\]]{1,8}\] 一样长
HEYBOX_CODE_MAX = 20    # 小黑盒的码带组名（[grandemoji_做个好梦]），里面最多 16 个字；views.js 对小黑盒另用一个正则
HEYBOX_HOSTS = ("imgheybox.max-c.com", "cdn.max-c.com")
MIN_TABLE = 50          # 一个平台的表少于这么多个，不像是对的，不写文件
HEADER = ["// 抖音、小红书、快手、小黑盒评论里的表情码 → 平台自己的表情图。design/build_emoji.py 生成，不要手改。",
          "// 快手、小黑盒的表情表不能直接取，来自 design/kuaishou-emotions.json、design/heybox-emojis.json。",
          "// 视频号没有图（用 core.js 的 WX_EMOJI 换成 emoji）；表里没有的码照旧显示文字。",
          "'use strict';",
          "const PLATFORM_EMOJI = {"]


def _ok(code: str, url: str, max_len: int = CODE_MAX) -> bool:
    inner = code[1:-1]
    return (code.startswith("[") and code.endswith("]") and 1 <= len(inner) <= max_len
            and "[" not in inner and "]" not in inner and url.startswith("https://"))


def douyin() -> dict[str, str]:
    r = requests.get("https://www.douyin.com/aweme/v1/web/emoji/list",
                     params={"aid": "6383", "device_platform": "webapp"}, headers=UA, timeout=30)
    r.raise_for_status()
    out = {}
    for e in r.json().get("emoji_list") or []:
        urls = (e.get("emoji_url") or {}).get("url_list") or []
        code = str(e.get("display_name") or "")
        if urls and not e.get("hide") and _ok(code, str(urls[0])):
            out.setdefault(code, str(urls[0]))
    return out


def xiaohongshu() -> dict[str, str]:
    r = requests.get("https://edith.xiaohongshu.com/api/im/redmoji/detail",
                     headers={**UA, "Origin": "https://www.xiaohongshu.com", "Referer": "https://www.xiaohongshu.com/"},
                     timeout=30)
    r.raise_for_status()
    out = {}
    for tab in ((r.json().get("data") or {}).get("emoji") or {}).get("tabs") or []:
        for col in tab.get("collection") or []:
            for e in col.get("emoji") or []:
                code, url = str(e.get("image_name") or ""), str(e.get("image") or "")
                if _ok(code, url):
                    out.setdefault(code, url)
    return out


def kuaishou() -> dict[str, str]:
    """读事先存好的 design/kuaishou-emotions.json（快手的表情表要登录才能取，这里不联网）。"""
    data = json.loads(KUAISHOU_JSON.read_text(encoding="utf-8"))
    out = {}
    for e in data.get("emotions") or []:
        code, url = str(e.get("code") or ""), str(e.get("url") or "")
        if _ok(code, url):
            out.setdefault(code, url)
    print(f"快手：{len(data.get('emotions') or [])} 个里留下 {len(out)} 个", file=sys.stderr)
    return out


def heybox() -> dict[str, str]:
    """读 design/heybox-emojis.json（小黑盒的表情表接口带签名，这里不联网）。只收 https、小黑盒自己图床的地址。"""
    data = json.loads(HEYBOX_JSON.read_text(encoding="utf-8"))
    out = {}
    for e in data.get("emojis") or []:
        code, url = str(e.get("code") or ""), str(e.get("url") or "")
        if _ok(code, url, HEYBOX_CODE_MAX) and urlsplit(url).netloc in HEYBOX_HOSTS:
            out.setdefault(code, url)
    print(f"小黑盒：{len(data.get('emojis') or [])} 个里留下 {len(out)} 个", file=sys.stderr)
    return out


BUILDERS = {"douyin": douyin, "xiaohongshu": xiaohongshu, "kuaishou": kuaishou, "heybox": heybox}


def _check(name: str, table: dict[str, str]) -> None:
    if len(table) < MIN_TABLE:
        raise SystemExit(f"{name} 的表情表只取到 {len(table)} 个，不像是对的，不写文件")


def _block(name: str, table: dict[str, str]) -> list[str]:
    return ([f"  {name}: new Map(["] + [f"    [{json.dumps(k, ensure_ascii=False)}, {json.dumps(v)}]," for k, v in table.items()]
            + ["  ]),"])


def render(tables: dict[str, dict[str, str]]) -> str:
    lines = list(HEADER)
    for name, table in tables.items():
        _check(name, table)
        lines += _block(name, table)
    return "\n".join(lines + ["};"]) + "\n"


def replace_block(js: str, name: str, table: dict[str, str]) -> str:
    """现有 emoji.js 里只换掉（没有就在最后加上）name 这一块，别的平台的块逐字不动；文件头换成现在的 HEADER。"""
    _check(name, table)
    lines = js.split("\n")
    start = lines.index("const PLATFORM_EMOJI = {") + 1
    end = lines.index("};", start)
    blocks: dict[str, list[str]] = {}
    i = start
    while i < end:
        m = re.fullmatch(r"  (\w+): new Map\(\[", lines[i])
        if not m:
            raise SystemExit(f"emoji.js 第 {i + 1} 行看不懂，不写文件")
        j = lines.index("  ]),", i)
        blocks[m.group(1)] = lines[i:j + 1]
        i = j + 1
    blocks[name] = _block(name, table)
    return "\n".join(HEADER + [x for b in blocks.values() for x in b] + ["};"]) + "\n"


def main() -> None:
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == "--only" and args[1] in BUILDERS:
        text = replace_block(OUT.read_text(encoding="utf-8"), args[1], BUILDERS[args[1]]())
    elif not args:
        text = render({name: build() for name, build in BUILDERS.items()})
    else:
        raise SystemExit("用法：build_emoji.py [--only " + "|".join(BUILDERS) + "]")
    OUT.write_text(text, encoding="utf-8", newline="\n")
    print("→", OUT)


if __name__ == "__main__":
    main()
