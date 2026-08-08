"""SessionStore 测试：建表/幂等 upsert/UNIQUE 约束/查询/统计/回填/删除。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from ledger.db import ensure_db
from ledger.discover import CandidateSession
from ledger.session_parser import SessionRecord
from ledger.session_store import SessionStore


def _insert_session(
    conn: sqlite3.Connection,
    tool: str = "codex",
    session_id: str = "s1",
    cwd: str = "/tmp/a",
    started_at: str = "2026-08-09 10:00:00",
    ended_at: str = "2026-08-09 11:00:00",
    intents: str = "抖音;清洗",
    status: str = "imported",
) -> int:
    cur = conn.execute(
        """INSERT INTO sessions(tool, session_id, cwd, started_at, ended_at, intents, status)
           VALUES(?, ?, ?, ?, ?, ?, ?)""",
        (tool, session_id, cwd, started_at, ended_at, intents, status),
    )
    conn.commit()
    return cur.lastrowid


# ---------------------------------------------------------------------------
# upsert
# ---------------------------------------------------------------------------


def test_upsert_inserts_and_is_idempotent(conn) -> None:
    rec = SessionRecord(tool="codex", session_id="s1", cwd="/tmp/a", prompts=["把抖音订单清洗一下"])
    assert SessionStore.upsert(conn, [rec]) == 1
    # 同键重复 upsert：不新增
    assert SessionStore.upsert(conn, [rec]) == 0
    rows = conn.execute("SELECT COUNT(*) c FROM sessions").fetchone()["c"]
    assert rows == 1
    # intents 已按 session 提取
    row = conn.execute("SELECT intents FROM sessions WHERE session_id='s1'").fetchone()
    assert "抖音" in (row["intents"] or "")


def test_upsert_empty_records_noop(conn) -> None:
    assert SessionStore.upsert(conn, []) == 0


def test_upsert_history_dedupe_by_cwd_started_at(conn) -> None:
    """codebuddy_history：session_id 为 hash 不稳定 → 按 (tool, cwd, started_at) 兜底去重。"""
    rec1 = SessionRecord(
        tool="codebuddy", session_id="history:123", cwd="/work/proj",
        started_at="2026-08-09 09:00:00", format="codebuddy_history",
        prompts=["把数据清洗一下"],
    )
    rec2 = SessionRecord(
        tool="codebuddy", session_id="history:456", cwd="/work/proj",
        started_at="2026-08-09 09:00:00", format="codebuddy_history",
        prompts=["把数据清洗一下", "再生成报表"],
    )
    assert SessionStore.upsert(conn, [rec1]) == 1
    # 同源（同 cwd+started_at）但 hash 不同 → 不新增，UPDATE 原行
    assert SessionStore.upsert(conn, [rec2]) == 0
    rows = conn.execute("SELECT COUNT(*) c FROM sessions").fetchone()["c"]
    assert rows == 1
    row = conn.execute("SELECT prompt_count FROM sessions").fetchone()
    assert row["prompt_count"] == 2


# ---------------------------------------------------------------------------
# get_by_key / list_all
# ---------------------------------------------------------------------------


def test_get_by_key(conn) -> None:
    _insert_session(conn, tool="codex", session_id="s1")
    row = SessionStore.get_by_key(conn, "codex", "s1")
    assert row is not None and row["cwd"] == "/tmp/a"
    assert SessionStore.get_by_key(conn, "codex", "nope") is None


def test_list_all_filters(conn, add_dir, add_file) -> None:
    d = add_dir(Path("/tmp/a"))
    sid = _insert_session(conn, tool="codex", session_id="s1", cwd="/tmp/a")
    _insert_session(conn, tool="codebuddy", session_id="s2", cwd="/tmp/other")
    # 关联文件
    fid = add_file(d, "a.csv", 1.0)
    conn.execute("UPDATE files SET session_id=? WHERE id=?", (sid, fid))
    conn.commit()
    SessionStore.attach_dir_ids(conn)  # cwd 已登记 → 回填 dir_id

    rows = SessionStore.list_all(conn)
    assert len(rows) == 2
    by_id = {r["id"]: r for r in rows}
    assert by_id[sid]["file_count"] == 1  # 实际文件数（子查询）
    assert by_id[sid]["task_count"] == 0
    assert by_id[sid]["dir_path"] == str(Path("/tmp/a").resolve())

    # tool 过滤
    assert len(SessionStore.list_all(conn, tool="codex")) == 1
    # workdir 过滤（子树）
    assert len(SessionStore.list_all(conn, workdir="/tmp")) == 2
    assert len(SessionStore.list_all(conn, workdir="/tmp/a")) == 1
    # status 过滤
    assert len(SessionStore.list_all(conn, status="imported")) == 2
    assert len(SessionStore.list_all(conn, status="error")) == 0


def test_import_candidates_idempotent(conn, add_dir) -> None:
    add_dir(Path("/tmp/a"))
    cand = CandidateSession(
        tool="codex", session_id="s1", cwd=Path("/tmp/a"),
        intents=["抖音"], prompt_count=1, file_count=2, format="jsonl",
    )
    stats = SessionStore.import_candidates(conn, [cand])
    assert stats == {"imported": 1, "skipped": 0}
    # 再次导入（未标 already_imported 也会被 INSERT OR IGNORE 挡住）
    stats2 = SessionStore.import_candidates(conn, [cand])
    assert stats2 == {"imported": 0, "skipped": 1}
    # dir_id 回填（cwd 已登记）
    row = SessionStore.get_by_key(conn, "codex", "s1")
    assert row["dir_id"] is not None


def test_attach_dir_ids(conn, add_dir) -> None:
    add_dir(Path("/tmp/a"))
    _insert_session(conn, tool="codex", session_id="s1", cwd="/tmp/a")
    updated = SessionStore.attach_dir_ids(conn)
    assert updated == 1
    row = SessionStore.get_by_key(conn, "codex", "s1")
    assert row["dir_id"] is not None


# ---------------------------------------------------------------------------
# remove / refresh
# ---------------------------------------------------------------------------


def test_remove_sets_files_session_null(conn, add_dir, add_file) -> None:
    d = add_dir(Path("/tmp/a"))
    sid = _insert_session(conn, tool="codex", session_id="s1", cwd="/tmp/a")
    fid = add_file(d, "a.csv", 1.0)
    conn.execute("UPDATE files SET session_id=? WHERE id=?", (sid, fid))
    conn.commit()

    assert SessionStore.remove(conn, [sid]) == 1
    # 文件保留，session_id 置 NULL
    row = conn.execute("SELECT session_id FROM files WHERE id=?", (fid,)).fetchone()
    assert row["session_id"] is None
    assert SessionStore.get_by_key(conn, "codex", "s1") is None


def test_refresh_file_counts(conn, add_dir, add_file) -> None:
    d = add_dir(Path("/tmp/a"))
    sid = _insert_session(conn, tool="codex", session_id="s1", cwd="/tmp/a")
    f1 = add_file(d, "a.csv", 1.0)
    f2 = add_file(d, "b.csv", 2.0)
    conn.execute("UPDATE files SET session_id=? WHERE id IN (?, ?)", (sid, f1, f2))
    conn.commit()
    SessionStore.refresh_file_counts(conn)
    row = conn.execute("SELECT file_count FROM sessions WHERE id=?", (sid,)).fetchone()
    assert row["file_count"] == 2


# ---------------------------------------------------------------------------
# 回填
# ---------------------------------------------------------------------------


def _epoch(ts: str) -> float:
    """把 'YYYY-MM-DD HH:MM:SS' 转 unix 秒（与 session_store._iso_to_epoch 一致）。"""
    from datetime import datetime

    return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").timestamp()


def test_backfill_dry_run_no_write(conn, add_dir, add_file) -> None:
    d = add_dir(Path("/tmp/a"))
    sid = _insert_session(
        conn, tool="codex", session_id="s1", cwd="/tmp/a",
        started_at="2026-08-09 10:00:00", ended_at="2026-08-09 11:00:00",
        intents="抖音;清洗",
    )
    # 会话涉及文件（source_file 里 tool_use 的文件名）
    tmp_session_file(conn, sid)
    # 文件在 cwd 子树 + mtime 在时间窗内 + 文件名命中涉及文件
    fid = add_file(d, "clean_v2.py", _epoch("2026-08-09 10:30:00"))
    conn.execute(
        "UPDATE files SET path=? WHERE id=?", (f"{Path('/tmp/a')}/clean_v2.py", fid)
    )
    conn.commit()

    result = SessionStore.backfill_file_sessions(conn, dry_run=True, window_minutes=120)
    assert result["dry_run"] is True
    assert result["matched"] == 1
    # dry-run 不写库
    row = conn.execute("SELECT session_id FROM files WHERE id=?", (fid,)).fetchone()
    assert row["session_id"] is None


def test_backfill_hit_rules(conn, add_dir, add_file) -> None:
    """三重校验：cwd 子树 + 时间窗 + 文件名命中（或 source_hint 含意图词）。"""
    d = add_dir(Path("/tmp/a"))
    sid = _insert_session(
        conn, tool="codex", session_id="s1", cwd="/tmp/a",
        started_at="2026-08-09 10:00:00", ended_at="2026-08-09 11:00:00",
        intents="抖音;清洗",
    )
    tmp_session_file(conn, sid)  # 涉及文件 clean_v2.py
    # 命中：在 cwd 内 + 时间窗内 + 文件名命中涉及文件
    f_hit = add_file(d, "clean_v2.py", _epoch("2026-08-09 10:30:00"), path="/tmp/a/clean_v2.py")
    # 时间窗外：不命中（即使文件名命中）
    f_out = add_file(d, "clean_v2.py", _epoch("2026-08-01 10:00:00"), path="/tmp/a/clean_v2_old.py")
    # 目录外：不命中（即使时间窗内）
    f_outdir = add_file(d, "clean_v2.py", _epoch("2026-08-09 10:30:00"), path="/tmp/other/clean_v2.py")
    conn.commit()

    result = SessionStore.backfill_file_sessions(conn, dry_run=False, window_minutes=120)
    assert result["matched"] == 1
    assert result["unmatched"] == 2
    row = conn.execute("SELECT session_id FROM files WHERE id=?", (f_hit,)).fetchone()
    assert row["session_id"] == sid
    # file_count 冗余刷新
    srow = conn.execute("SELECT file_count FROM sessions WHERE id=?", (sid,)).fetchone()
    assert srow["file_count"] == 1


def tmp_session_file(conn: sqlite3.Connection, sid: int) -> Path:
    """写一个临时 source_file 供 session_involved_names 解析（tool_use 文件名）。"""
    p = Path("/tmp/ledger_test_src.jsonl")
    p.write_text(
        '{"type":"assistant","message":{"role":"assistant","content":['
        '{"type":"tool_use","name":"Write","input":{"file_path":"/tmp/a/clean_v2.py"}}]}}\n',
        encoding="utf-8",
    )
    conn.execute("UPDATE sessions SET source_file=? WHERE id=?", (str(p), sid))
    conn.commit()
    return p
