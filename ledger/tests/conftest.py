"""pytest 共享夹具：临时 db + 目录/文件插入辅助（S03 起）。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import ledger.db as db


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = db.ensure_db(tmp_path / "test.db")
    yield c
    c.close()


@pytest.fixture()
def add_dir(conn: sqlite3.Connection):
    def _add(path: Path) -> int:
        resolved = str(path.resolve())
        conn.execute(
            "INSERT INTO dirs(path, max_depth, skip_hidden) VALUES(?, -1, 1)",
            (resolved,),
        )
        conn.commit()
        return conn.execute("SELECT id FROM dirs WHERE path=?", (resolved,)).fetchone()["id"]

    return _add


@pytest.fixture()
def add_file(conn: sqlite3.Connection):
    def _add(
        dir_id: int,
        name: str,
        mtime: float,
        tags: str = "",
        summary: str = "",
        path: str | None = None,
    ) -> int:
        p = path or f"/tmp/{name}"
        cur = conn.execute(
            """INSERT INTO files(dir_id, path, name, ext, size, mtime, content_hash,
               summary, tags, summary_engine, ai_likely)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (dir_id, p, name, Path(p).suffix, 10, mtime, "h" * 40, summary, tags, "rule", 0),
        )
        conn.commit()
        return cur.lastrowid

    return _add
