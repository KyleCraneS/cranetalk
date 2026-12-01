"""旧单账号数据迁移（sph-reply migrate）。只用临时文件，绝不碰真实的 data/comments.db、session.json。"""
import json
import sqlite3

import pytest

from sph_reply import cli
from sph_reply.migrate import MigrateError, migrate
from sph_reply.store import Storage

NOW = 1_800_000_000
COOKIE = "SECRET-COOKIE-VALUE-123456"

OLD_SCHEMA = """
CREATE TABLE comments (comment_id TEXT PRIMARY KEY, export_id TEXT NOT NULL, video_title TEXT NOT NULL DEFAULT '',
  nickname TEXT NOT NULL DEFAULT '', content TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', draft TEXT NOT NULL DEFAULT '',
  raw_json TEXT NOT NULL DEFAULT '{}', seen_at INTEGER NOT NULL DEFAULT 0, sent_at INTEGER);
CREATE TABLE posts (export_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', cover_url TEXT NOT NULL DEFAULT '',
  create_time INTEGER NOT NULL DEFAULT 0, comment_count INTEGER NOT NULL DEFAULT 0,
  read_count INTEGER NOT NULL DEFAULT 0, like_count INTEGER NOT NULL DEFAULT 0, fav_count INTEGER NOT NULL DEFAULT 0,
  forward_count INTEGER NOT NULL DEFAULT 0, checked_count INTEGER, updated_at INTEGER NOT NULL DEFAULT 0);
CREATE TABLE rules (id INTEGER PRIMARY KEY AUTOINCREMENT, keywords TEXT NOT NULL, answers TEXT NOT NULL,
  mode TEXT NOT NULL DEFAULT 'ai', enabled INTEGER NOT NULL DEFAULT 1, hits INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL DEFAULT 0);
CREATE TABLE quick_replies (id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL,
  uses INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL DEFAULT 0);
CREATE TABLE examples (id INTEGER PRIMARY KEY AUTOINCREMENT, comment TEXT NOT NULL, reply TEXT NOT NULL,
  comment_id TEXT UNIQUE, created_at INTEGER NOT NULL DEFAULT 0);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, level TEXT NOT NULL,
  message TEXT NOT NULL);
"""


@pytest.fixture
def old(tmp_path):
    """合成的旧文件和旧 session.json。ai_draft 等较新的栏位故意不建，也要能读。"""
    path = tmp_path / "comments.db"
    db = sqlite3.connect(path)
    db.executescript(OLD_SCHEMA)
    db.execute("INSERT INTO comments (comment_id, export_id, video_title, nickname, content, created_at, status,"
               " draft, seen_at) VALUES ('c1','e1','作品一','粉丝甲','多少钱',?,'drafted','旧回复',?)", (NOW, NOW))
    db.execute("INSERT INTO comments (comment_id, export_id, nickname, content, created_at, status, draft, sent_at,"
               " seen_at) VALUES ('c2','e1','粉丝乙','好看',?,'sent','谢谢',?,?)", (NOW, NOW + 5, NOW))
    db.execute("INSERT INTO posts (export_id, title, checked_count, updated_at) VALUES ('e1','作品一',7,?)", (NOW,))
    db.execute("INSERT INTO rules (keywords, answers, mode, enabled, hits, created_at)"
               " VALUES ('[\"价格\"]','[\"私信\"]','fixed',0,3,?)", (NOW,))
    db.execute("INSERT INTO quick_replies (text, uses, created_at) VALUES ('谢谢支持',2,?)", (NOW,))
    db.execute("INSERT INTO examples (comment, reply, comment_id, created_at) VALUES ('问','答','c2',?)", (NOW,))
    db.execute("INSERT INTO examples (comment, reply, comment_id, created_at) VALUES ('无编号问','无编号答',NULL,?)", (NOW,))
    overrides = {"reply": {"mode": "review", "persona": "我是旧人设"}, "limits": {"max_per_hour": 5}}
    db.execute("INSERT INTO settings VALUES ('overrides', ?)", (json.dumps(overrides, ensure_ascii=False),))
    db.execute("INSERT INTO settings VALUES ('paused', 'true')")
    db.execute("INSERT INTO settings VALUES ('self_username_seen', '\"v2_old@finder\"')")
    db.execute("INSERT INTO events (ts, level, message) VALUES (?, 'info', '启动')", (NOW,))
    db.commit()
    db.close()
    session = tmp_path / "session.json"
    session.write_text(json.dumps({"finder_username": "v2_old@finder", "nickname": "老号",
                                   "cookies": [{"name": "sid", "value": COOKIE}]}), encoding="utf-8")
    return path, session


@pytest.fixture
def storage():
    s = Storage.sqlite(":memory:")
    yield s
    s.close()


@pytest.fixture
def owner(storage):
    return storage.create_user("boss", "{}", "老板", "member", NOW)


def count(storage, table):
    return storage.db.scalar(f"SELECT COUNT(*) FROM {storage.db.t(table)}")


def test_migrate_moves_everything_into_one_account(storage, owner, old):
    path, session = old
    result = migrate(storage, path, "boss", session, now=NOW)
    acct = storage.find_account("channels", "v2_old@finder")
    assert acct["nickname"] == "老号" and acct["owner_id"] == owner and acct["status"] == "login_required"
    view = storage.view(acct["id"])
    assert {r["comment_id"] for r in view.all()} == {"c1", "c2"}
    assert view.get("c2")["sent_at"] == NOW + 5 and view.get("c2")["status"] == "sent"
    assert view.get_post("e1")["checked_count"] == 7
    rule = view.rules()[0]
    assert rule["keywords"] == ["价格"] and rule["mode"] == "fixed" and rule["enabled"] is False and rule["hits"] == 3
    row = storage.db.one(f"SELECT account_id, owner_id FROM {storage.db.t('rules')}")
    assert row["account_id"] is None and row["owner_id"] == owner          # 平台共用
    assert [q["text"] for q in view.quick_replies()] == ["谢谢支持"]
    assert {e["comment"] for e in view.examples()} == {"问", "无编号问"}
    assert [e["message"] for e in view.events()] == ["启动"]
    # 设置：overrides → user:<owner>（人设除外），人设 → 平台作用域
    user = storage.get_setting(f"user:{owner}", "overrides")
    assert user == {"reply": {"mode": "review"}, "limits": {"max_per_hour": 5}}
    assert view.get_setting("paused") is True and view.get_setting("self_username_seen") == "v2_old@finder"
    assert result["comments"] == 2 and result["rules"] == 1 and result["events"] == 1


def test_persona_goes_to_the_platform_scope(storage, owner, old):
    path, session = old
    migrate(storage, path, "boss", session, now=NOW)
    assert storage.get_setting(f"user:{owner}:platform:channels", "persona") == "我是旧人设"
    assert "persona" not in (storage.get_setting(f"user:{owner}", "overrides") or {}).get("reply", {})
    aid = storage.find_account("channels", "v2_old@finder")["id"]
    assert storage.effective_config({}, aid)["reply"]["persona"] == "我是旧人设"


def test_migrate_twice_does_not_duplicate(storage, owner, old):
    path, session = old
    migrate(storage, path, "boss", session, now=NOW)
    before = {t: count(storage, t) for t in ("accounts", "comments", "posts", "rules", "quick_replies",
                                             "examples", "events", "settings")}
    again = migrate(storage, path, "boss", session, now=NOW)
    assert {t: count(storage, t) for t in before} == before
    assert again["comments"] == again["rules"] == again["quick_replies"] == again["examples"] == again["events"] == 0


def test_migrate_never_copies_cookies(storage, owner, old):
    path, session = old
    migrate(storage, path, "boss", session, now=NOW)
    db = storage.db
    for table in ("accounts", "comments", "posts", "rules", "quick_replies", "examples", "settings", "events",
                  "users"):
        for row in db.all(f"SELECT * FROM {db.t(table)}"):
            assert COOKIE not in json.dumps(row, default=str), table
    acct = db.one(f"SELECT session_blob, session_saved_at FROM {db.t('accounts')}")
    assert acct["session_blob"] is None and acct["session_saved_at"] is None


def test_migrate_requires_an_existing_owner(storage, old):
    path, session = old
    with pytest.raises(MigrateError, match="adduser"):
        migrate(storage, path, "nobody", session, now=NOW)
    assert count(storage, "accounts") == 0 and count(storage, "comments") == 0


def test_cli_reports_missing_owner(tmp_path, old, capsys):
    path, session = old
    code = cli.main(["--dir", str(tmp_path), "migrate", "--from", str(path), "--owner", "ghost",
                     "--session", str(session)])
    assert code == 1
    assert "adduser" in capsys.readouterr().out


def test_migrate_fills_ai_draft_from_draft(storage, owner, old):
    path, session = old
    migrate(storage, path, "boss", session, now=NOW)
    view = storage.view(storage.find_account("channels", "v2_old@finder")["id"])
    assert view.get("c1")["ai_draft"] == "旧回复"        # 已拟稿的旧稿都是 AI 拟的
    assert view.get("c2")["ai_draft"] == ""              # 已发送的不补


def test_migrate_keeps_an_existing_ai_draft(storage, owner, old):
    path, session = old
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE comments ADD COLUMN ai_draft TEXT NOT NULL DEFAULT ''")
    db.execute("UPDATE comments SET ai_draft='AI原稿' WHERE comment_id='c1'")
    db.commit()
    db.close()
    migrate(storage, path, "boss", session, now=NOW)
    view = storage.view(storage.find_account("channels", "v2_old@finder")["id"])
    assert view.get("c1")["ai_draft"] == "AI原稿"


def test_without_session_file_uses_local(storage, owner, old, tmp_path):
    path, _ = old
    migrate(storage, path, "boss", tmp_path / "missing.json", now=NOW)
    assert storage.find_account("channels", "local") is not None


def test_old_files_are_not_modified(storage, owner, old):
    path, session = old
    before = (path.read_bytes(), session.read_bytes())
    migrate(storage, path, "boss", session, now=NOW)
    assert (path.read_bytes(), session.read_bytes()) == before


def test_migrate_remaps_rule_ids(storage, owner, old):
    path, session = old
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE comments ADD COLUMN rule_id INTEGER")
    db.execute("UPDATE comments SET rule_id=1 WHERE comment_id='c1'")
    db.execute("UPDATE comments SET rule_id=99 WHERE comment_id='c2'")      # 旧规则已删：对不上
    db.commit()
    db.close()
    # 目标里先有别的规则，让新的自增 id 和旧的 1 不一样
    aid, _ = storage.upsert_account("channels", "v2_old@finder", "老号", "", NOW, owner_id=owner)
    storage.view(aid).rule_add(["别的"], ["别的"], shared=True)

    def check():
        view = storage.view(aid)
        new_id = next(r["id"] for r in view.rules() if r["keywords"] == ["价格"])
        assert new_id != 1
        assert view.get("c1")["rule_id"] == new_id
        assert view.get("c2")["rule_id"] is None

    migrate(storage, path, "boss", session, now=NOW)
    check()
    migrate(storage, path, "boss", session, now=NOW)
    check()
    # 评论不在、规则已在（重跑时规则被跳过）：照样按内容反查
    storage.db.execute(f"DELETE FROM {storage.db.t('comments')}")
    migrate(storage, path, "boss", session, now=NOW)
    check()
