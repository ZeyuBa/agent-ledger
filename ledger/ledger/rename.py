"""重命名：建议可读名（YYYY-MM-DD-语义）+ 一键重命名（写操作需确认）。

裁剪文档 §2.5 / 系统设计 v0.2 §4.3：
- `suggest`：复用 files.readable_name / summary + mtime，生成 `YYYY-MM-DD-语义化名`，
  保留扩展名。Web 展示建议名有视觉加分。
- `apply`：写操作。`yes=False` 仅返回目标路径不执行；`yes=True` 执行 rename
  并更新 DB 中 path/name。归档文件不允许重命名（快捷方式会失联）。
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from pathlib import Path

# 非法字符清洗：保留中文 / 字母 / 数字 / 下划线 / 连字符
_INVALID_NAME_RE = re.compile(r"[^\w\u4e00-\u9fff\-]+")


def _sanitize_name(s: str, max_len: int = 40) -> str:
    """清洗语义词：去非法字符与空白，压缩为安全文件名片段。"""
    s = _INVALID_NAME_RE.sub("_", s).strip("_")
    return (s or "")[:max_len]


def suggest(conn: sqlite3.Connection, file_id: int) -> str:
    """生成建议可读名：`YYYY-MM-DD-语义化名`，保留扩展名。

    语义来源优先级：files.readable_name → files.summary → 原文件名（去噪音后兜底）。
    """
    row = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    if row is None:
        raise ValueError(f"文件不存在: {file_id}")

    path = Path(row["path"])
    ext = path.suffix  # 保留扩展名

    mtime = float(row["mtime"] or 0)
    if mtime > 0:
        date_str = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
    else:
        date_str = datetime.now().strftime("%Y-%m-%d")

    semantic = (row["readable_name"] or "").strip()
    if not semantic:
        semantic = (row["summary"] or "").strip()
    semantic = _sanitize_name(semantic)

    stem = _sanitize_name(path.stem)
    base = semantic or stem or "file"
    return f"{date_str}-{base}{ext}"


def apply(
    conn: sqlite3.Connection,
    file_id: int,
    new_name: str,
    yes: bool = False,
) -> Path:
    """重命名文件。

    - `yes=False`：只校验并返回目标路径，不执行任何写操作。
    - `yes=True`：执行 os.rename 并更新 DB 中 path/name（FTS 由 files_au 触发器同步）。
    - 已归档文件禁止重命名（原地快捷方式指向 vault，改名会失联）。
    """
    row = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    if row is None:
        raise ValueError(f"文件不存在: {file_id}")
    if row["archived"]:
        raise ValueError(f"文件已归档，不支持重命名: #{file_id}")

    src = Path(row["path"]).resolve()
    new_name = (new_name or "").strip()
    if not new_name:
        raise ValueError("新文件名不能为空")
    if "/" in new_name or "\\" in new_name or new_name in (".", ".."):
        raise ValueError("新文件名不能包含路径分隔符")

    target = src.with_name(new_name)
    if target == src:
        raise ValueError("新文件名与原文件名相同")

    if not yes:
        return target

    if target.exists():
        raise ValueError(f"目标文件已存在: {target}")
    try:
        src.rename(target)
    except OSError as e:
        raise ValueError(f"重命名失败: {e}")

    conn.execute(
        "UPDATE files SET path=?, name=? WHERE id=?",
        (str(target), target.name, file_id),
    )
    conn.commit()
    return target
