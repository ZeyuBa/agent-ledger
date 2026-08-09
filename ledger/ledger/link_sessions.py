"""会话上下文注入：把 session 意图词写回 files.source_hint（只写台账，不动 agent 文件）。

session 模型重构（2026-08-09）§8：注入从"目录级"升级为"session 维度"——
- 意图提取 per-session（extract_session_intent），同一目录多个 session 的意图互不污染；
- 注入对象 = 该 session 的产出文件，匹配优先级：
  1. **精确**：files.session_id = session.id（已回填/已关联，最权威；已归属其他
     session 的文件不注入本 session 词——防止同目录污染）；
  2. **路径子树**：文件在 session.cwd 目录/子树内（仅无歧义时归属并注入）；
  3. **文件名精确**：file.name 命中会话 tool_use file_path 文件名（rec.files）。
- 只追加 source_hint（去重、限量 12 词），不动 summary/tags/task_id；
- 数据来源优先读 sessions 表（status='imported' 且 intents != ''），避免每次重新探测解析。
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from .session_parser import (
    SessionRecord,
    corpus_noise_words,
    extract_session_intent,
    parse_agent_tool,
)
from .session_store import SessionStore, session_involved_names

if TYPE_CHECKING:
    from .agent_detect import AgentTool

# source_hint 里保留的最大词数（防膨胀）
MAX_HINT_WORDS = 12


def _merge_hint(existing: str, words: list[str], limit: int = MAX_HINT_WORDS) -> str:
    """把新意图词追加到已有 source_hint（去重、限量；分隔符统一 ';'）。"""
    parts = [w.strip() for w in re.split(r"[,;，；]", existing or "") if w.strip()]
    merged: list[str] = []
    for w in list(parts) + list(words):
        w = w.strip()
        if w and w not in merged:
            merged.append(w)
    return ";".join(merged[:limit])


def _within_dir(file_path: str, cwd: str) -> bool:
    """file_path 是否位于 cwd 目录（含子树）。路径解析失败返回 False。"""
    if not cwd or not file_path:
        return False
    try:
        fp = Path(file_path).resolve()
        base = Path(cwd).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    try:
        return fp == base or base in fp.parents
    except OSError:
        return False


def _flatten_records(
    tool_results: list[SessionRecord] | list[tuple["AgentTool", list[SessionRecord]]],
) -> list[SessionRecord]:
    """接受扁平记录或 (AgentTool, 记录列表) 对，统一为扁平记录列表。"""
    records: list[SessionRecord] = []
    for item in tool_results:
        if isinstance(item, tuple):
            records.extend(item[1])
        else:
            records.append(item)
    return records


def link_session_files(
    conn: sqlite3.Connection,
    session: dict,
    words: list[str],
    involved_names: set[str] | None = None,
) -> int:
    """把意图词注入单个 session 的产出文件。返回被更新的文件数。

    匹配优先级：files.session_id 精确（最权威）→ 路径子树 → 文件名精确。
    已归属其他 session 的文件跳过（避免同目录多 session 意图互相污染）。
    """
    involved_names = (
        involved_names
        if involved_names is not None
        else session_involved_names(session)
    )
    sid = session["id"]
    cwd = session.get("cwd") or ""
    rows = conn.execute(
        "SELECT id, path, name, session_id, source_hint FROM files"
    ).fetchall()
    updates: dict[int, str] = {}
    for row in rows:
        # 已归属其他 session 的文件不注入本 session 词（防污染）
        if row["session_id"] is not None and row["session_id"] != sid:
            continue
        hit = row["session_id"] == sid  # 1) 精确（最权威）
        if not hit and cwd:
            hit = _within_dir(row["path"], cwd)  # 2) 路径子树
        if not hit:
            hit = row["name"] in involved_names  # 3) 文件名精确
        if hit:
            new_hint = _merge_hint(updates.get(row["id"], row["source_hint"] or ""), words)
            if new_hint != (row["source_hint"] or ""):
                updates[row["id"]] = new_hint
    for fid, hint in updates.items():
        conn.execute("UPDATE files SET source_hint=? WHERE id=?", (hint, fid))
    return len(updates)


def link_sessions(conn: sqlite3.Connection, limit: int = 1000) -> dict:
    """按 session 维度注入意图词（数据源 = sessions 表）。返回 {files_updated, sessions_linked}。

    关联语义（设计 §8.2）：
    - 已关联文件（session_id 非空）：只注入该 session 的词（精确优先，不误注入）；
    - 未关联文件：按文件名精确 → 路径子树（仅该 cwd 唯一 session 时）归属并注入，
      避免同目录多 session 互相污染。
    """
    sessions = SessionStore.list_all(conn, status="imported", limit=limit)
    entries: list[tuple[dict, list[str], set[str]]] = []
    for s in sessions:
        words = [w.strip() for w in (s["intents"] or "").split(";") if w.strip()]
        if not words:
            continue
        entries.append((s, words, session_involved_names(s)))
    if not entries:
        return {"files_updated": 0, "sessions_linked": 0}

    # cwd 出现次数：用于判断路径子树归属是否无歧义
    cwd_counts: dict[str, int] = {}
    for s, _words, _names in entries:
        cwd = s.get("cwd") or ""
        if cwd:
            cwd_counts[cwd] = cwd_counts.get(cwd, 0) + 1

    rows = conn.execute(
        "SELECT id, path, name, session_id, source_hint FROM files"
    ).fetchall()
    updates: dict[int, str] = {}
    session_assign: dict[int, int] = {}  # file_id -> session_id（未关联文件的归属）
    linked_ids: set[int] = set()
    for row in rows:
        if row["session_id"] is not None:
            # 已关联：只注入该 session 的词（精确优先）
            for s, words, _names in entries:
                if s["id"] == row["session_id"]:
                    new_hint = _merge_hint(
                        updates.get(row["id"], row["source_hint"] or ""), words
                    )
                    if new_hint != (row["source_hint"] or ""):
                        updates[row["id"]] = new_hint
                        linked_ids.add(s["id"])
                    break
            continue

        # 未关联：文件名精确优先；无命中时路径子树（仅无歧义 cwd）
        chosen: tuple[dict, list[str]] | None = None
        name = row["name"] or ""
        for s, words, names in entries:
            if name in names:
                chosen = (s, words)
                break
        if chosen is None:
            for s, words, _names in entries:
                cwd = s.get("cwd") or ""
                if cwd and cwd_counts.get(cwd, 0) == 1 and _within_dir(row["path"], cwd):
                    chosen = (s, words)
                    break
        if chosen is not None:
            s, words = chosen
            session_assign[row["id"]] = s["id"]
            new_hint = _merge_hint(updates.get(row["id"], row["source_hint"] or ""), words)
            if new_hint != (row["source_hint"] or ""):
                updates[row["id"]] = new_hint
            linked_ids.add(s["id"])

    for fid, hint in updates.items():
        conn.execute("UPDATE files SET source_hint=? WHERE id=?", (hint, fid))
    for fid, sid in session_assign.items():
        conn.execute("UPDATE files SET session_id=? WHERE id=?", (sid, fid))
        # 会话关联后解除自动任务归属（session 是权威信号；人工任务不动）
        SessionStore.unassign_from_auto_task(conn, fid)
    SessionStore.cleanup_empty_tasks(conn)
    conn.commit()
    SessionStore.refresh_file_counts(conn)
    return {"files_updated": len(updates), "sessions_linked": len(linked_ids)}


def link_session_context(
    conn: sqlite3.Connection,
    tool_results: list[SessionRecord] | list[tuple["AgentTool", list[SessionRecord]]],
    max_files: int = 200000,
) -> int:
    """（兼容入口）把解析出的 session 意图词写回 files.source_hint。返回被更新的文件数。

    按 **per-session** 意图词注入（extract_session_intent），同目录多 session 互不污染。
    tool_results 接受两种形态：
    - list[SessionRecord]：已解析的记录
    - list[(AgentTool, list[SessionRecord])]：(工具, 该工具记录) 对（与探测结果同构）
    """
    records = _flatten_records(tool_results)
    if not records:
        return 0

    noise_words = corpus_noise_words(records)
    rows = conn.execute(
        "SELECT id, path, name, session_id, source_hint FROM files LIMIT ?", (max_files,)
    ).fetchall()
    updates: dict[int, str] = {}
    for rec in records:
        words = extract_session_intent(rec, noise_words=noise_words)
        if not words:
            continue
        involved = {Path(f).name for f in rec.files if f}
        for row in rows:
            hit = _within_dir(row["path"], rec.cwd)
            if not hit:
                hit = row["name"] in involved
            if hit:
                new_hint = _merge_hint(updates.get(row["id"], row["source_hint"] or ""), words)
                if new_hint != (row["source_hint"] or ""):
                    updates[row["id"]] = new_hint

    for fid, hint in updates.items():
        conn.execute("UPDATE files SET source_hint=? WHERE id=?", (hint, fid))
    conn.commit()
    return len(updates)


def link_all(conn: sqlite3.Connection, home: Path | None = None, limit: int = 1000) -> dict:
    """一站式：探测 → 解析 → 入库 sessions → 按 session 注入。返回统计（供 CLI / 自测使用）。"""
    from .agent_detect import detect_agent_tools

    tools = detect_agent_tools(home)
    all_records: list[SessionRecord] = []
    total_prompts = 0
    for t in tools:
        records = parse_agent_tool(t)
        all_records.extend(records)
        total_prompts += sum(len(r.prompts) for r in records)

    imported = SessionStore.upsert(conn, all_records)
    SessionStore.attach_dir_ids(conn)
    result = link_sessions(conn, limit=limit)
    result.update({
        "tools": len(tools),
        "records": len(all_records),
        "prompts": total_prompts,
        "sessions_imported": imported,
    })
    return result
