"""T04 link 注入测试：同目录多 session 意图互不污染、按 session 注入、回填关联。"""
from __future__ import annotations

from pathlib import Path

from ledger.link_sessions import (
    _merge_hint,
    link_session_context,
    link_sessions,
)
from ledger.session_parser import SessionRecord
from ledger.session_store import SessionStore


def _insert_session(conn, session_id: str, cwd: str, intents: str) -> int:
    cur = conn.execute(
        """INSERT INTO sessions(tool, session_id, cwd, started_at, intents, status)
           VALUES('codebuddy', ?, ?, '2026-08-09 10:00:00', ?, 'imported')""",
        (session_id, cwd, intents),
    )
    conn.commit()
    return cur.lastrowid


def test_per_session_intents_not_polluted(conn, add_dir, add_file) -> None:
    """session A/B 同目录：link 后 A 的文件只有 A 的意图词，B 的文件只有 B 的词。"""
    d = add_dir(Path("/tmp/w"))
    sA = _insert_session(conn, "sA", "/tmp/w", "抖音;清洗")
    sB = _insert_session(conn, "sB", "/tmp/w", "报表;看板")
    fA = add_file(d, "a.csv", 1.0)
    fB = add_file(d, "b.csv", 2.0)
    # 文件已关联到各自 session（精确优先）
    conn.execute("UPDATE files SET session_id=? WHERE id=?", (sA, fA))
    conn.execute("UPDATE files SET session_id=? WHERE id=?", (sB, fB))
    conn.commit()

    result = link_sessions(conn)
    assert result["files_updated"] == 2
    assert result["sessions_linked"] == 2

    hintA = conn.execute("SELECT source_hint FROM files WHERE id=?", (fA,)).fetchone()["source_hint"]
    hintB = conn.execute("SELECT source_hint FROM files WHERE id=?", (fB,)).fetchone()["source_hint"]
    assert "抖音" in hintA
    assert "报表" not in hintA  # A 的文件不被 B 污染
    assert "报表" in hintB
    assert "抖音" not in hintB  # B 的文件不被 A 污染


def test_session_intents_only_its_files(conn, add_dir, add_file) -> None:
    """session 意图只注入其产出文件；无关目录文件不动。"""
    d = add_dir(Path("/tmp/a"))
    other = add_dir(Path("/tmp/other"))
    sid = _insert_session(conn, "s1", "/tmp/a", "抖音;清洗")
    f_own = add_file(d, "own.csv", 1.0)
    f_other = add_file(other, "other.txt", 2.0)
    conn.execute("UPDATE files SET session_id=? WHERE id=?", (sid, f_own))
    conn.commit()

    link_sessions(conn)
    hint_own = conn.execute("SELECT source_hint FROM files WHERE id=?", (f_own,)).fetchone()["source_hint"]
    hint_other = conn.execute("SELECT source_hint FROM files WHERE id=?", (f_other,)).fetchone()["source_hint"]
    assert "抖音" in hint_own
    assert hint_other == ""  # 无关文件不动


def test_unlinked_file_gets_single_session_words(conn, add_dir, add_file) -> None:
    """未关联文件（session_id NULL）在唯一 session 的 cwd 内 → 归属并注入该 session 词。"""
    d = add_dir(Path("/tmp/only"))
    _insert_session(conn, "s1", "/tmp/only", "抖音;清洗")
    f = add_file(d, "x.csv", 1.0, path="/tmp/only/x.csv")

    result = link_sessions(conn)
    assert result["files_updated"] == 1
    row = conn.execute("SELECT source_hint, session_id FROM files WHERE id=?", (f,)).fetchone()
    assert "抖音" in (row["source_hint"] or "")
    assert row["session_id"] is not None  # 已归属


def test_link_uses_db_sessions_no_parse(tmp_path) -> None:
    """link_sessions 只读 sessions 表：无已入库 session 时返回 0（不重新探测）。"""
    from ledger.db import ensure_db

    conn = ensure_db(tmp_path / "l.db")
    assert link_sessions(conn) == {"files_updated": 0, "sessions_linked": 0}
    conn.close()


def test_link_session_context_per_session(conn, add_dir, add_file) -> None:
    """兼容入口 link_session_context：per-session 意图注入（同目录互不污染）。"""
    d = add_dir(Path("/tmp/w"))
    f1 = add_file(d, "a.csv", 1.0, path="/tmp/w/a.csv")
    f2 = add_file(d, "b.csv", 2.0, path="/tmp/w/b.csv")
    records = [
        SessionRecord(tool="codebuddy", cwd="/tmp/w", session_id="sA", prompts=["把抖音订单清洗一下"]),
        SessionRecord(tool="codebuddy", cwd="/tmp/w", session_id="sB", prompts=["生成月度报表看板"]),
    ]
    updated = link_session_context(conn, records)
    assert updated == 2
    hint1 = conn.execute("SELECT source_hint FROM files WHERE id=?", (f1,)).fetchone()["source_hint"]
    hint2 = conn.execute("SELECT source_hint FROM files WHERE id=?", (f2,)).fetchone()["source_hint"]
    assert "抖音" in hint1
    assert "报表" in hint2


def test_merge_hint_dedupes_and_limits() -> None:
    assert _merge_hint("", ["抖音", "清洗"]) == "抖音;清洗"
    assert _merge_hint("旧词", ["抖音", "旧词"]) == "旧词;抖音"
    many = _merge_hint("", [f"w{i}" for i in range(20)])
    assert len(many.split(";")) <= 12


def test_backfill_then_link_roundtrip(conn, add_dir, add_file) -> None:
    """端到端：backfill 关联后 link 按 session 精确注入，不跨 session 污染。"""
    from datetime import datetime

    d = add_dir(Path("/tmp/w"))
    sA = _insert_session(conn, "sA", "/tmp/w", "抖音;清洗")
    sB = _insert_session(conn, "sB", "/tmp/w", "报表;看板")
    epoch = datetime.strptime("2026-08-09 10:30:00", "%Y-%m-%d %H:%M:%S").timestamp()
    fA = add_file(d, "clean_v2.py", epoch, path="/tmp/w/clean_v2.py")
    fB = add_file(d, "report.xlsx", epoch, path="/tmp/w/report.xlsx")

    # 两个 session 同 cwd → 无歧义归属失效，只有文件名精确才能区分
    # source_file 模拟：sA 涉及 clean_v2.py，sB 涉及 report.xlsx
    srcA = Path("/tmp/ledger_test_srcA.jsonl")
    srcA.write_text(
        '{"type":"assistant","message":{"role":"assistant","content":['
        '{"type":"tool_use","name":"Write","input":{"file_path":"/tmp/w/clean_v2.py"}}]}}\n',
        encoding="utf-8",
    )
    conn.execute("UPDATE sessions SET source_file=? WHERE id=?", (str(srcA), sA))
    srcB = Path("/tmp/ledger_test_srcB.jsonl")
    srcB.write_text(
        '{"type":"assistant","message":{"role":"assistant","content":['
        '{"type":"tool_use","name":"Write","input":{"file_path":"/tmp/w/report.xlsx"}}]}}\n',
        encoding="utf-8",
    )
    conn.execute("UPDATE sessions SET source_file=? WHERE id=?", (str(srcB), sB))
    conn.commit()

    result = SessionStore.backfill_file_sessions(conn, dry_run=False, window_minutes=120)
    assert result["matched"] == 2  # 按文件名精确匹配各自 session

    link_sessions(conn)
    hintA = conn.execute("SELECT source_hint FROM files WHERE id=?", (fA,)).fetchone()["source_hint"]
    hintB = conn.execute("SELECT source_hint FROM files WHERE id=?", (fB,)).fetchone()["source_hint"]
    assert "抖音" in hintA
    assert "报表" not in hintA
    assert "报表" in hintB
    assert "抖音" not in hintB


def test_link_association_detaches_from_auto_task(conn, add_dir, add_file) -> None:
    """老库文件在自动任务中 → link 关联到 session 后解除归属（下次 scan 按 session 重聚合）。"""
    d = add_dir(Path("/tmp/only"))
    _insert_session(conn, "s1", "/tmp/only", "抖音;清洗")
    f = add_file(d, "x.csv", 1.0, path="/tmp/only/x.csv")
    # 文件在自动任务里（模拟老库兜底聚类结果）
    cur = conn.execute(
        "INSERT INTO tasks(title, kind, file_count) VALUES('旧兜底任务','auto',1)"
    )
    tid = cur.lastrowid
    conn.execute("UPDATE files SET task_id=? WHERE id=?", (tid, f))
    conn.commit()

    link_sessions(conn)
    row = conn.execute("SELECT session_id, task_id FROM files WHERE id=?", (f,)).fetchone()
    assert row["session_id"] is not None
    assert row["task_id"] is None  # 自动任务归属被解除
    # 空任务被清理
    assert conn.execute("SELECT COUNT(*) c FROM tasks WHERE id=?", (tid,)).fetchone()["c"] == 0


def test_link_association_keeps_manual_task(conn, add_dir, add_file) -> None:
    """人工任务（kind='manual'）绝不自动动：关联 session 不解除归属。"""
    d = add_dir(Path("/tmp/only"))
    _insert_session(conn, "s1", "/tmp/only", "抖音;清洗")
    f = add_file(d, "x.csv", 1.0, path="/tmp/only/x.csv")
    cur = conn.execute(
        "INSERT INTO tasks(title, kind, file_count) VALUES('人工任务','manual',1)"
    )
    tid = cur.lastrowid
    conn.execute("UPDATE files SET task_id=? WHERE id=?", (tid, f))
    conn.commit()

    link_sessions(conn)
    row = conn.execute("SELECT session_id, task_id FROM files WHERE id=?", (f,)).fetchone()
    assert row["session_id"] is not None
    assert row["task_id"] == tid  # 人工任务不动
