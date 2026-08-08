"""T03 session 聚类测试：同 session 同簇、不同 session 不合并、门槛、单文件 session、兜底。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from ledger import clustering
from ledger.config import ClusterConfig

T0 = 1750000000.0  # 固定基准 mtime（unix epoch 秒）


def _insert_session(
    conn: sqlite3.Connection,
    session_id: str,
    cwd: str = "/tmp/a",
    intents: str = "抖音;清洗",
) -> int:
    cur = conn.execute(
        """INSERT INTO sessions(tool, session_id, cwd, started_at, intents, status)
           VALUES('codex', ?, ?, '2026-08-09 10:00:00', ?, 'imported')""",
        (session_id, cwd, intents),
    )
    conn.commit()
    return cur.lastrowid


def _set_session(conn: sqlite3.Connection, file_ids: list[int], session_id: int) -> None:
    placeholders = ",".join("?" * len(file_ids))
    conn.execute(
        f"UPDATE files SET session_id=? WHERE id IN ({placeholders})",
        [session_id] + list(file_ids),
    )
    conn.commit()


def test_same_session_files_same_cluster(conn, add_dir, add_file) -> None:
    """同一 session 的产出（即使远超时间窗）归同一 task。"""
    d = add_dir(Path("/tmp/a"))
    sid = _insert_session(conn, "s1", "/tmp/a", intents="抖音;清洗")
    f1 = add_file(d, "a.csv", T0)
    f2 = add_file(d, "b.csv", T0 + 100000)  # 远超默认 120 分钟时间窗
    _set_session(conn, [f1, f2], sid)

    created = clustering.cluster_all(conn)
    assert created == 1
    task = conn.execute("SELECT * FROM tasks").fetchone()
    assert task["title"] != ""  # 标题含意图词（_session_theme 优先意图）
    cnt = conn.execute("SELECT COUNT(*) c FROM files WHERE task_id=?", (task["id"],)).fetchone()["c"]
    assert cnt == 2


def test_diff_sessions_same_workdir_not_merged(conn, add_dir, add_file) -> None:
    """同一 workdir 不同 session 的产出默认不合并（核心诉求）。"""
    d = add_dir(Path("/tmp/w"))
    s1 = _insert_session(conn, "s1", "/tmp/w", intents="抖音;清洗")
    s2 = _insert_session(conn, "s2", "/tmp/w", intents="报表;看板")
    f1 = add_file(d, "a.csv", T0, tags="抖音,数据", summary="抖音数据")
    f2 = add_file(d, "b.csv", T0 + 60, tags="报表,数据", summary="报表数据")
    _set_session(conn, [f1], s1)
    _set_session(conn, [f2], s2)

    created = clustering.cluster_all(conn)
    assert created == 2
    tasks = conn.execute("SELECT id, title FROM tasks ORDER BY id").fetchall()
    assert len(tasks) == 2
    rows = {r["name"]: r["task_id"] for r in conn.execute("SELECT name, task_id FROM files").fetchall()}
    assert rows["a.csv"] != rows["b.csv"]  # 各自成任务


def test_session_no_intents_weak_stays_unclassified(conn, add_dir, add_file) -> None:
    """session 无意图词且文件全为弱信号 → 保持未归类（不建簇、不进兜底）。"""
    d = add_dir(Path("/tmp/n"))
    sid = _insert_session(conn, "s1", "/tmp/n", intents="")
    f1 = add_file(d, "notes.txt", T0, tags="", summary="")  # 弱信号（非 ai_likely 无信号词）
    _set_session(conn, [f1], sid)

    created = clustering.cluster_all(conn)
    assert created == 0
    row = conn.execute("SELECT task_id FROM files WHERE id=?", (f1,)).fetchone()
    assert row["task_id"] is None


def test_single_file_session_creates_task(conn, add_dir, add_file) -> None:
    """单文件 session 也建 task（session 边界即强语义单元，与旧逻辑有意不同）。"""
    d = add_dir(Path("/tmp/s"))
    sid = _insert_session(conn, "s1", "/tmp/s", intents="脚本;接口")
    f1 = add_file(d, "script.py", T0)
    _set_session(conn, [f1], sid)

    created = clustering.cluster_all(conn)
    assert created == 1
    task = conn.execute("SELECT * FROM tasks").fetchone()
    assert task is not None
    cnt = conn.execute("SELECT COUNT(*) c FROM files WHERE task_id=?", (task["id"],)).fetchone()["c"]
    assert cnt == 1


def test_session_with_intents_weak_files_still_cluster(conn, add_dir, add_file) -> None:
    """session 有意图词 → 即使文件全为弱信号也建簇（门槛：intents != ''）。"""
    d = add_dir(Path("/tmp/i"))
    sid = _insert_session(conn, "s1", "/tmp/i", intents="清洗;订单")
    f1 = add_file(d, "notes.txt", T0, tags="", summary="")
    _set_session(conn, [f1], sid)

    created = clustering.cluster_all(conn)
    assert created == 1


def test_fallback_no_session_files(conn, add_dir, add_file) -> None:
    """老库无 session 文件（session_id IS NULL）→ 走兜底 _cluster_window，行为不回归。"""
    d = add_dir(Path("/tmp/f"))
    add_file(d, "抖音用户画像分析_结果.csv", T0, tags="抖音用户画像分析,用户,数据", summary="抖音用户画像分析结果报告")
    add_file(d, "抖音用户画像分析_清洗.csv", T0 + 60, tags="抖音用户画像分析,用户,清洗", summary="抖音用户画像数据清洗")
    add_file(d, "抖音用户画像分析_图表.csv", T0 + 120, tags="抖音用户画像分析,用户,图表", summary="抖音用户画像分析图表")

    created = clustering.cluster_all(conn)
    assert created == 1
    task = conn.execute("SELECT * FROM tasks").fetchone()
    assert task["dir_id"] == d
    cnt = conn.execute("SELECT COUNT(*) c FROM files WHERE task_id=?", (task["id"],)).fetchone()["c"]
    assert cnt == 3


def test_mixed_session_and_fallback(conn, add_dir, add_file) -> None:
    """session 文件 + 老库文件混合：session 走主信号，老库走兜底，互不干扰。"""
    d = add_dir(Path("/tmp/m"))
    sid = _insert_session(conn, "s1", "/tmp/m", intents="抖音;清洗")
    f1 = add_file(d, "a.csv", T0, tags="抖音,数据", summary="抖音数据")
    _set_session(conn, [f1], sid)
    # 老库无 session 文件（有信号词）
    add_file(d, "主题_结果.csv", T0 + 1000, tags="主题,数据", summary="主题结果")
    add_file(d, "主题_清洗.csv", T0 + 1060, tags="主题,数据", summary="主题清洗")

    created = clustering.cluster_all(conn)
    assert created == 2  # session 任务 + 兜底任务
    assert conn.execute("SELECT COUNT(*) c FROM tasks").fetchone()["c"] == 2


# ---------------------------------------------------------------------------
# 跨 session 合并（默认关闭）
# ---------------------------------------------------------------------------


def test_cross_session_merge_disabled_by_default(conn, add_dir, add_file) -> None:
    """默认 session_merge_enabled=False：同 workdir 相邻 session 不合并。"""
    d = add_dir(Path("/tmp/md"))
    s1 = _insert_session(conn, "s1", "/tmp/md", intents="抖音;清洗")
    s2 = _insert_session(conn, "s2", "/tmp/md", intents="抖音;清洗")
    f1 = add_file(d, "a.csv", T0, tags="抖音,数据", summary="抖音数据")
    f2 = add_file(d, "b.csv", T0 + 60, tags="抖音,数据", summary="抖音数据")
    _set_session(conn, [f1], s1)
    _set_session(conn, [f2], s2)

    clustering.cluster_all(conn)
    assert conn.execute("SELECT COUNT(*) c FROM tasks").fetchone()["c"] == 2


def test_cross_session_merge_enabled(conn, add_dir, add_file) -> None:
    """开启 session_merge_enabled 后：时间相邻 + 意图词 Jaccard 达标 → 合并。"""
    d = add_dir(Path("/tmp/me"))
    s1 = _insert_session(conn, "s1", "/tmp/me", intents="抖音;清洗")
    s2 = _insert_session(conn, "s2", "/tmp/me", intents="抖音;清洗")
    f1 = add_file(d, "a.csv", T0, tags="抖音,数据", summary="抖音数据")
    f2 = add_file(d, "b.csv", T0 + 60, tags="抖音,数据", summary="抖音数据")
    _set_session(conn, [f1], s1)
    _set_session(conn, [f2], s2)

    cfg = ClusterConfig(
        session_merge_enabled=True,
        session_merge_similarity=0.35,
        window_minutes=120,
    )
    clustering.cluster_all(conn, cfg)
    tasks = conn.execute("SELECT id, title FROM tasks ORDER BY id").fetchall()
    assert len(tasks) == 1  # 合并成 1 个
    cnt = conn.execute("SELECT COUNT(*) c FROM files WHERE task_id=?", (tasks[0]["id"],)).fetchone()["c"]
    assert cnt == 2


def test_cross_session_merge_below_threshold(conn, add_dir, add_file) -> None:
    """开启合并但意图词 Jaccard 低于阈值 → 不合并。"""
    d = add_dir(Path("/tmp/mb"))
    s1 = _insert_session(conn, "s1", "/tmp/mb", intents="抖音;清洗")
    s2 = _insert_session(conn, "s2", "/tmp/mb", intents="报表;看板")
    f1 = add_file(d, "a.csv", T0, tags="抖音,数据", summary="抖音数据")
    f2 = add_file(d, "b.csv", T0 + 60, tags="报表,数据", summary="报表数据")
    _set_session(conn, [f1], s1)
    _set_session(conn, [f2], s2)

    cfg = ClusterConfig(
        session_merge_enabled=True,
        session_merge_similarity=0.35,
        window_minutes=120,
    )
    clustering.cluster_all(conn, cfg)
    assert conn.execute("SELECT COUNT(*) c FROM tasks").fetchone()["c"] == 2
