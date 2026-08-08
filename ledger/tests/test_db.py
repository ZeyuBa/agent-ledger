"""schema v5 迁移测试：v4→v5 幂等、sessions 表、files.session_id 列、老库 NULL 兼容。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import ledger.db as db


def test_new_db_has_sessions_table(conn) -> None:
    """ensure_db 新库迁移到 v5：sessions 表存在、files.session_id 列存在、版本号=5。"""
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "sessions" in tables
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(files)")}
    assert "session_id" in cols
    version = conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'"
    ).fetchone()["value"]
    assert version == "5"
    # 索引
    idxs = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_files_session" in idxs
    assert "idx_sessions_cwd" in idxs
    assert "idx_sessions_started" in idxs


def test_migrate_v4_to_v5(tmp_path: Path) -> None:
    """手工构造 v4 老库 → ensure_db 自动迁移到 v5，files.session_id 全为 NULL。"""
    path = tmp_path / "v4.db"
    conn = sqlite3.connect(str(path))
    conn.executescript(db._BASE_TABLES)  # v4 基础表（无 session_id 列）
    conn.execute("INSERT INTO meta(key, value) VALUES('schema_version', '4')")
    conn.execute(
        "INSERT INTO dirs(path) VALUES('/tmp/a')"
    )
    conn.execute(
        """INSERT INTO files(dir_id, path, name, ext, size, mtime, content_hash,
           summary, tags, summary_engine)
           VALUES(1, '/tmp/a/old.csv', 'old.csv', '.csv', 10, 1.0, 'h', '', '', 'rule')"""
    )
    conn.commit()
    conn.close()

    conn = db.ensure_db(path)
    version = conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'"
    ).fetchone()["value"]
    assert version == "5"
    # 老文件 session_id 为 NULL（不回归：聚类走兜底）
    row = conn.execute("SELECT session_id FROM files WHERE path='/tmp/a/old.csv'").fetchone()
    assert row["session_id"] is None
    conn.close()


def test_migrate_idempotent(tmp_path: Path) -> None:
    """migrate 重复执行不报错、不重复加列（幂等）。"""
    conn = db.init_db(tmp_path / "x.db")
    for _ in range(3):
        db.migrate(conn)
    version = conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'"
    ).fetchone()["value"]
    assert version == "5"
    # 列不重复
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(files)")]
    assert cols.count("session_id") == 1
    conn.close()


def test_sessions_unique_tool_session_id(conn) -> None:
    """UNIQUE(tool, session_id) 生效：同键插入第二次抛 IntegrityError。"""
    conn.execute(
        "INSERT INTO sessions(tool, session_id, cwd) VALUES('codex', 's1', '/tmp/a')"
    )
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO sessions(tool, session_id, cwd) VALUES('codex', 's1', '/tmp/b')"
        )
