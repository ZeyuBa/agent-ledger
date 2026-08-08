"""人工任务操作：merge / split / rename / unassign（唯一"高权限"路径）。

裁剪文档 §2.3 / §6 共享知识：自动聚类是保守的，弱信号一律未归类；
人工操作是唯一能改变任务归属的路径。写操作需显式调用（CLI/Web 负责二次确认）。
"""
from __future__ import annotations

import sqlite3


def _task_or_raise(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        raise ValueError(f"任务不存在: {task_id}")
    return row


def _refresh_count_and_cleanup(conn: sqlite3.Connection, task_id: int) -> bool:
    """刷新任务 file_count；若任务已无文件则删除，返回是否删除。"""
    cur = conn.execute(
        "UPDATE tasks SET file_count=(SELECT COUNT(*) FROM files WHERE task_id=?) WHERE id=?",
        (task_id, task_id),
    )
    if cur.rowcount == 0:
        return False
    cnt = conn.execute("SELECT file_count FROM tasks WHERE id=?", (task_id,)).fetchone()
    if cnt is not None and cnt["file_count"] == 0:
        conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        return True
    return False


def merge_tasks(conn: sqlite3.Connection, a_id: int, b_id: int) -> dict:
    """把任务 b 合并进任务 a：b 的文件全部归入 a，随后删除 b。返回 {merged, files_moved, task_id}。"""
    a = _task_or_raise(conn, a_id)
    _task_or_raise(conn, b_id)
    if a_id == b_id:
        raise ValueError("不能合并同一个任务")

    moved = conn.execute(
        "UPDATE files SET task_id=? WHERE task_id=?", (a_id, b_id)
    ).rowcount

    # 合并时间范围与统计
    bounds = conn.execute(
        "SELECT MIN(started_at) AS started_at, MAX(ended_at) AS ended_at "
        "FROM tasks WHERE id IN (?, ?)",
        (a_id, b_id),
    ).fetchone()
    conn.execute(
        """UPDATE tasks SET started_at=?, ended_at=?,
             file_count=(SELECT COUNT(*) FROM files WHERE task_id=?)
           WHERE id=?""",
        (bounds["started_at"], bounds["ended_at"], a_id, a_id),
    )
    conn.execute("DELETE FROM tasks WHERE id=?", (b_id,))
    conn.commit()
    return {"merged": True, "files_moved": moved, "task_id": a_id}


def split_task(conn: sqlite3.Connection, task_id: int, file_ids: list[int]) -> dict:
    """拆分：把指定文件移出任务（回未归类 task_id=NULL）。

    若任务因此变空则删除任务。返回 {split, files_moved, task_id, task_deleted}。
    """
    _task_or_raise(conn, task_id)
    if not file_ids:
        return {"split": True, "files_moved": 0, "task_id": task_id, "task_deleted": False}

    placeholders = ",".join("?" * len(file_ids))
    moved = conn.execute(
        f"UPDATE files SET task_id=NULL WHERE task_id=? AND id IN ({placeholders})",
        [task_id] + list(file_ids),
    ).rowcount
    deleted = _refresh_count_and_cleanup(conn, task_id)
    conn.commit()
    return {"split": True, "files_moved": moved, "task_id": task_id, "task_deleted": deleted}


def rename_task(conn: sqlite3.Connection, task_id: int, title: str) -> None:
    """修改任务标题。"""
    _task_or_raise(conn, task_id)
    conn.execute("UPDATE tasks SET title=? WHERE id=?", (title.strip() or "未命名任务", task_id))
    conn.commit()


def unassign_file(conn: sqlite3.Connection, file_id: int) -> None:
    """把单个文件移出任务（回未归类）；若任务因此变空则删除任务。"""
    row = conn.execute("SELECT task_id FROM files WHERE id=?", (file_id,)).fetchone()
    if row is None:
        raise ValueError(f"文件不存在: {file_id}")
    old_task = row["task_id"]
    conn.execute("UPDATE files SET task_id=NULL WHERE id=?", (file_id,))
    if old_task is not None:
        _refresh_count_and_cleanup(conn, old_task)
    conn.commit()
