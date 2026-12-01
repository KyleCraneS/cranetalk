"""评论博主页「哔哩哔哩」分页的静态检查：读 pages.js 文本断言（同 test_webui_bloggers.py 的做法）。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGES = (ROOT / "sph_reply" / "webui" / "pages.js").read_text(encoding="utf-8")
CSS_SRC = (ROOT / "design" / "ui-extra.css").read_text(encoding="utf-8")
CSS_OUT = (ROOT / "sph_reply" / "webui" / "app.css").read_text(encoding="utf-8")


def section(start: str, end: str) -> str:
    return PAGES[PAGES.index(start):PAGES.index(end, PAGES.index(start))]


def test_no_more_coming_soon_placeholder_and_no_pairing_words():
    view = PAGES[PAGES.index("VIEWS.bloggers = {"):]
    assert "正在接入" not in view
    bili = section("  tunePanel(x, fk) {", "  autoRow(x, name, fk, now) {") + section("  async addBilibiliHelper(button) {", "  // ---- 评论队列 ----")
    for word in ("配对码", "证书", "微信版本", "配对"):
        assert word not in bili, word


def test_bilibili_head_and_buttons():
    shell = section("  renderPfShell() {", "  setPf(key) {")
    assert "bilibili: () => cardHead(" in shell and "addBiHelperBtn" in shell and "addBiBloggerBtn" in shell
    assert "第一次发评论" in shell and "默认关" in shell


def test_add_helper_reads_accounts_through_x_account_and_posts_server_bilibili():
    add = section("  async addBilibiliHelper(button) {", "  addBilibiliBlogger(button) {")
    assert ".items.map(x => x.account).filter(a => a && a.platform === 'bilibili' && a.status !== 'unbound')" in add
    assert "api('POST', '/helpers/server', {account_id: Number(sel.value), kind: 'server_bilibili'})" in add
    dy = section("  async addDouyinHelper(button) {", "  addDouyinBlogger(button) {")
    assert ".items.map(x => x.account).filter(a => a && a.platform === 'douyin'" in dy


def test_add_blogger_posts_platform_bilibili():
    add = section("  addBilibiliBlogger(button) {", "  // ---- 评论队列 ----")
    assert "platform: 'bilibili'" in add and "helper_id: Number(pc.value)" in add and "url: url.value.trim()" in add
    assert "https://space.bilibili.com/" in add


def test_tuning_panel_has_five_fields_and_calls_the_endpoint():
    panel = section("  tunePanel(x, fk) {", "  autoRow(x, name, fk, now) {")
    assert "'B站设置'" in panel
    for key in ("check_public", "readback_times", "page_gap_min", "page_gap_max", "max_scan_pages"):
        assert key in PAGES[PAGES.index("const BL_TUNE_FIELDS"):PAGES.index("const blSize")], key
    assert "api('PATCH', '/blogger/helpers/' + x.id + '/bilibili-tuning', body)" in panel
    assert "x.bilibili_tuning" in panel and "formError(box, err.message)" in panel
    defaults = PAGES[PAGES.index("const BL_TUNE_DEF"):PAGES.index("const BL_TUNE_FIELDS")]
    assert "readback_times: [5, 15, 25]" in defaults and "page_gap_min: 3" in defaults and "page_gap_max: 8" in defaults and "max_scan_pages: 10" in defaults


def test_tuning_panel_only_on_bilibili_helpers_and_card_title():
    card = section("  pcCard(x) {", "  /** 「B站设置」折叠区")
    assert "x.kind === 'server_bilibili' ? this.tunePanel(x, fk) : null" in card
    assert "'B站服务器（号：'" in card


def test_bilibili_empty_states():
    pcs = section("  renderPcs() {", "  pcCard(x) {")
    assert "还没有添加 B站执行者" in pcs
    bl = section("  renderBloggers() {", "  popMenu(")
    assert "先在上面添加 B站执行者" in bl


def test_css_is_in_source_and_generated():
    assert ".bl-tune>summary" in CSS_SRC and ".bl-tune>summary" in CSS_OUT


def test_files_keep_crlf_only():
    for path in (ROOT / "sph_reply" / "webui" / "pages.js", ROOT / "design" / "ui-extra.css"):
        b = path.read_bytes()
        assert b.count(b"\n") == b.count(b"\r\n"), path
