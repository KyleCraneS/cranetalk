"""评论博主页：抖音／B站分页的博主表下面不该多出一行「null」（把 null 直接交给了原生 replaceChildren，浏览器会把它写成文字）。"""
from pathlib import Path

SRC = (Path(__file__).resolve().parent.parent / "sph_reply" / "webui" / "pages.js").read_text(encoding="utf-8")


def test_blogger_table_goes_through_fill_so_null_footnote_is_dropped():
    assert "fill(this.blEl, h('div', {class: 'tbl-wrap'}, table), this.pf !== 'wechat' ? null : " in SRC
    assert "this.blEl.replaceChildren(h('div', {class: 'tbl-wrap'}, table)" not in SRC


def test_only_douyin_bloggers_show_name_pending():
    """B站执行者还不会读博主名字：没名字的 B站博主显示 mid，不能一直显示「正在读取博主名字…」。"""
    assert "const blNick = b => b.nickname || (['douyin', 'kuaishou', 'xiaohongshu', 'heybox'].includes(b.platform) ? '正在读取博主名字…' : b.finder_username);" in SRC   # 快手、小红书和小黑盒会读名字
    web = (Path(__file__).resolve().parent.parent / "sph_reply" / "blogger_web.py").read_text(encoding="utf-8")
    assert '(NAME_PENDING if r.get("blogger_platform") in ("douyin", "kuaishou", "xiaohongshu", "heybox") else r.get("blogger_username") or "")' in web
    store = (Path(__file__).resolve().parent.parent / "sph_reply" / "blogger_store.py").read_text(encoding="utf-8")
    assert "b.finder_username AS blogger_username, b.platform AS blogger_platform" in store


def test_limit_warning_names_the_executor_platform():
    """抖音、B站执行者的限额弹窗不能说「被微信限制」：按执行者种类换平台名，视频号小助手照旧。"""
    assert "const pf = {server_douyin: '抖音', server_bilibili: 'B站', server_kuaishou: '快手', server_xiaohongshu: '小红书', server_heybox: '小黑盒'}[kind];" in SRC
    assert ".replace('被微信限制', '被' + pf + '限制').replace('整个微信号', '整个' + pf + '号')" in SRC
    assert "h('p', {text: blLimitWarn(x.kind)})" in SRC
