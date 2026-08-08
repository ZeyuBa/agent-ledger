"""归档：把任务产出移动到统一资产库，原地留快捷方式。

- 目标目录：~/.ledger/vault/task-<id>_<slug>/（保持原相对结构，避免同名冲突）
- 原地快捷方式三态分派（ShortcutMaker）：
  1) Windows + pywin32 可用 → `.lnk`（仅留接口，缺失自动回退）
  2) macOS / Linux → 符号链接（演示环境默认路径）
  3) 兜底 → `.url` 快捷方式文件（跨平台可用，v0.1 逻辑迁入 `_make_url`）
- 跨卷移动：shutil.move 自动 copy + delete
- 已归档文件 / 任务在数据库标记 archived / archived_to
"""
from __future__ import annotations

import re
import shutil
import sqlite3
import sys
from pathlib import Path

from .db import DEFAULT_VAULT_DIR


def _slug(title: str, max_len: int = 24) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fff\-]+", "_", title).strip("_")
    return (s or "task")[:max_len]


def _unique_dest(dest: Path) -> Path:
    """若目标已存在，追加 `_1`、`_2`… 后缀，避免覆盖/冲突。"""
    if not dest.exists():
        return dest
    stem, suffix = dest.stem, dest.suffix
    for i in range(1, 100):
        cand = dest.with_name(f"{stem}_{i}{suffix}")
        if not cand.exists():
            return cand
    return dest


class ShortcutMaker:
    """跨平台快捷方式生成器：三态分派（.lnk / 符号链接 / .url 兜底）。"""

    @staticmethod
    def _make_lnk_windows(target: Path, link: Path) -> bool:
        """Windows .lnk（pywin32 可选）：仅留接口，缺失回退。"""
        try:
            import win32com.client  # type: ignore
        except ImportError:
            return False
        try:
            shell = win32com.client.Dispatch("WScript.Shell")
            shortcut = shell.CreateShortCut(str(link))
            shortcut.TargetPath = str(target.resolve())
            shortcut.Save()
            return True
        except Exception:
            return False

    @staticmethod
    def _make_symlink(target: Path, link: Path) -> bool:
        """符号链接（macOS/Linux）：在文件原位置建链接，指向归档目标。"""
        try:
            if link.is_symlink() or link.exists():
                link.unlink()
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(target.resolve())
            return True
        except OSError:
            return False

    @staticmethod
    def _make_url(target: Path, link: Path) -> bool:
        """.url 快捷方式文件（兜底）：跨平台可用，UTF-8 写入。"""
        try:
            uri = target.resolve().as_uri()
            link.write_text(
                "[InternetShortcut]\n"
                f"URL={uri}\n"
                "IconFile=%SystemRoot%\\System32\\shell32.dll\n"
                "IconIndex=1\n",
                encoding="utf-8",
            )
            return True
        except OSError:
            return False

    @classmethod
    def make(cls, target: Path, link: Path) -> bool:
        """三态分派：`.lnk`（Windows 可选）→ 符号链接（macOS/Linux）→ `.url` 兜底。

        `link` 为文件原位置路径：符号链接直接落在 `link`；.lnk/.url 落在
        `link` 同目录下同名不同后缀的新文件。
        """
        if sys.platform.startswith("win"):
            if cls._make_lnk_windows(target, link.with_suffix(".lnk")):
                return True
            return cls._make_url(target, link.with_suffix(".url"))
        if cls._make_symlink(target, link):
            return True
        return cls._make_url(target, link.with_suffix(".url"))


def archive_task(
    conn: sqlite3.Connection,
    task_id: int,
    vault_dir: str | Path | None = None,
) -> dict:
    """归档任务：移动文件到 vault（保持相对结构）+ 原地快捷方式 + DB 标记。

    返回结果统计：{task_id, moved, shortcuts, failed, dest}。
    任一文件移动失败不影响其余文件（最小健壮性）。
    """
    task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if task is None:
        raise ValueError(f"任务 {task_id} 不存在")
    if task["archived"]:
        raise ValueError(f"任务 {task_id} 已归档（{task['archived_to']}）")

    files = conn.execute(
        "SELECT * FROM files WHERE task_id=? AND archived=0", (task_id,)
    ).fetchall()
    if not files:
        raise ValueError(f"任务 {task_id} 没有可归档的文件")

    vault = Path(vault_dir or DEFAULT_VAULT_DIR)
    dest_root = vault / f"task-{task_id}_{_slug(task['title'])}"
    dest_root.mkdir(parents=True, exist_ok=True)

    maker = ShortcutMaker()
    moved, shortcuts, failed = 0, 0, 0
    for f in files:
        src = Path(f["path"])
        if not src.exists():
            failed += 1
            continue
        # 保持原目录相对结构，避免同名冲突
        base = Path(task["dir_path"]) if task["dir_path"] else src.parent
        try:
            rel = src.parent.relative_to(base) if src.parent != base else Path(".")
        except ValueError:
            rel = Path(".")
        dest_dir = dest_root / rel
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = _unique_dest(dest_dir / src.name)
        try:
            # 跨卷移动自动 copy + delete
            shutil.move(str(src), str(dest))
        except OSError:
            failed += 1
            continue
        moved += 1
        conn.execute(
            "UPDATE files SET archived=1, archived_to=? WHERE id=?",
            (str(dest), f["id"]),
        )
        # 原地快捷方式（.lnk / 符号链接 / .url 兜底）
        if maker.make(dest, src):
            shortcuts += 1

    conn.execute(
        "UPDATE tasks SET archived=1, archived_to=? WHERE id=?",
        (str(dest_root), task_id),
    )
    conn.commit()
    return {
        "task_id": task_id,
        "moved": moved,
        "shortcuts": shortcuts,
        "failed": failed,
        "dest": str(dest_root),
    }
