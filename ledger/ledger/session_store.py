"""会话存储层：sessions 表 CRUD、幂等入库、按 session 统计、存量回填（schema v5）。

session 模型重构设计（2026-08-09）T01 基础设施：把 agent 会话从"内存解析"提升为
一等实体（sessions 表，UNIQUE(tool, session_id) 幂等键），并提供：
- upsert / import_candidates：幂等入库（INSERT OR IGNORE；history 类按 cwd+started_at 兜底去重）
- list_all / get_by_key：查询（join 目录/文件数/任务数）
- attach_dir_ids：cwd 与 dirs.path 匹配回填 dir_id
- associate_scanned_files：scan 时对无 session 的新文件做**保守**关联（仅无歧义匹配）
- backfill_file_sessions：显式回填（三重校验：目录子树 + 时间窗 + 文件名/source_hint 意图词）
- remove / refresh_file_counts：删除与冗余统计刷新

硬约束：
- 幂等：同键重复 upsert 不产生新行；写入一律可重复执行
- 容错：单条记录异常跳过，绝不中断整条链路
- 只读纪律：不修改 agent 工具自身文件
"""
from __future__ import annotations

import re
import sqlite3
from collections import Counter
from datetime import datetime
from pathlib import Path

from .session_parser import (
    SessionRecord,
    corpus_noise_words,
    extract_session_intent,
    parse_session_history,
)

# source_hint / intents 分隔符（与 link_sessions._merge_hint 保持一致）
_HINT_SPLIT_RE = re.compile(r"[,;，；]")

# 列表/回填的默认上限（防海量会话拖慢 CLI）
DEFAULT_LIST_LIMIT = 1000
BACKFILL_SESSION_LIMIT = 100000


def _iso_to_epoch(ts: str) -> float:
    """'YYYY-MM-DD HH:MM:SS'（或 ISO T 分隔）→ unix epoch 秒；失败返回 0.0。"""
    if not ts:
        return 0.0
    s = ts.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt).timestamp()
        except ValueError:
            continue
    return 0.0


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


def session_involved_names(session) -> set[str]:
    """从 session.source_file 尽力解析涉及文件名（tool_use file_path 文件名）。

    源文件缺失/损坏时返回空集（调用方回退到 cwd 子树等弱规则），绝不抛出。
    """
    names: set[str] = set()
    src = session.get("source_file") or ""
    fmt = session.get("format") or "jsonl"
    if src and Path(src).is_file():
        try:
            for rec in parse_session_history(Path(src), fmt):
                for f in rec.files:
                    if f:
                        names.add(Path(f).name)
        except (OSError, ValueError):
            pass
    return names


class SessionStore:
    """sessions 表存取：幂等入库、查询、统计、回填。全部为静态方法。"""

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

    @staticmethod
    def upsert(conn: sqlite3.Connection, records: list[SessionRecord]) -> int:
        """幂等插入/更新 sessions。返回**新增**行数。

        - 主键 (tool, session_id)：INSERT OR IGNORE，重复键不产生新行；
        - codebuddy_history 的 session_id 是 hash 生成、跨机器不稳定（设计 §12.2），
          以 (tool, cwd, started_at) 兜底去重：命中同源旧行则 UPDATE 而非新增。
        """
        if not records:
            return 0
        inserted = 0
        # 语料级文档频率噪声（a1-6/answer/say 等环境词）在入库时一次性滤除
        noise_words = corpus_noise_words(records)
        for rec in records:
            tool = (rec.tool or "").strip() or "unknown"
            session_id = (rec.session_id or "").strip() or "unknown"
            cwd = (rec.cwd or "").strip()
            intents = ";".join(extract_session_intent(rec, noise_words=noise_words))
            started_at = rec.started_at or ""
            ended_at = rec.ended_at or ""
            source_file = rec.source_file or ""
            fmt = rec.format or "jsonl"
            prompt_count = len(rec.prompts)
            file_count = len(rec.files)

            # history 类：以 (tool, cwd, started_at) 兜底去重（session_id 为 hash 不稳定）
            if fmt == "codebuddy_history":
                existing = conn.execute(
                    """SELECT id FROM sessions
                       WHERE tool=? AND cwd=? AND started_at=? AND format='codebuddy_history'""",
                    (tool, cwd, started_at),
                ).fetchone()
                if existing is not None:
                    conn.execute(
                        """UPDATE sessions SET intents=?, prompt_count=?, file_count=?,
                               ended_at=?, last_seen=datetime('now','localtime')
                           WHERE id=?""",
                        (intents, prompt_count, file_count, ended_at, existing["id"]),
                    )
                    continue

            cur = conn.execute(
                """INSERT OR IGNORE INTO sessions
                   (tool, session_id, cwd, started_at, ended_at, intents,
                    prompt_count, file_count, source_file, format, status, raw_text)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'imported', ?)""",
                (tool, session_id, cwd, started_at, ended_at, intents,
                 prompt_count, file_count, source_file, fmt, (rec.raw_text or "")[:100000]),
            )
            if cur.rowcount:
                inserted += 1
            else:
                # 已存在：刷新 last_seen（幂等 upsert 语义）
                conn.execute(
                    "UPDATE sessions SET last_seen=datetime('now','localtime') "
                    "WHERE tool=? AND session_id=?",
                    (tool, session_id),
                )
        conn.commit()
        return inserted

    @staticmethod
    def import_candidates(conn: sqlite3.Connection, candidates) -> dict:
        """把发现候选项（CandidateSession）批量入库。返回 {imported, skipped}。

        跳过规则：已入库（already_imported）与噪声（is_noise）；其余按
        (tool, session_id) 幂等 INSERT OR IGNORE。
        """
        imported = 0
        skipped = 0
        for c in candidates:
            if c.already_imported or c.is_noise:
                skipped += 1
                continue
            cur = conn.execute(
                """INSERT OR IGNORE INTO sessions
                   (tool, session_id, cwd, started_at, ended_at, intents,
                    prompt_count, file_count, source_file, format, status, raw_text)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'imported', '')""",
                (
                    c.tool, c.session_id, str(c.cwd or ""),
                    c.started_at or "", c.ended_at or "",
                    ";".join(c.intents), c.prompt_count, c.file_count,
                    c.source_file or "", c.format or "jsonl",
                ),
            )
            if cur.rowcount:
                imported += 1
            else:
                skipped += 1
        conn.commit()
        SessionStore.attach_dir_ids(conn)
        return {"imported": imported, "skipped": skipped}

    @staticmethod
    def remove(conn: sqlite3.Connection, session_ids: list[int]) -> int:
        """删除 session 记录：关联文件保留，files.session_id 置 NULL。返回删除行数。"""
        if not session_ids:
            return 0
        placeholders = ",".join("?" * len(session_ids))
        for sid in session_ids:
            conn.execute("UPDATE files SET session_id=NULL WHERE session_id=?", (sid,))
        cur = conn.execute(
            f"DELETE FROM sessions WHERE id IN ({placeholders})", list(session_ids)
        )
        conn.commit()
        return cur.rowcount

    @staticmethod
    def refresh_file_counts(conn: sqlite3.Connection) -> int:
        """刷新所有 sessions.file_count（冗余统计：关联 files 行数）。返回更新行数。

        file_count 语义（方案 A，2026-08-09 修复决策，与 README 一致）：
        sessions 表 file_count = **实际关联产出文件数**（files.session_id 命中数），
        scan / backfill / link 之后刷新；discover 表格的「产出列」= 探测阶段会话涉及
        文件数（tool_use 提及，不读本列），两者口径不同属预期——0 表示"台账中尚未
        关联到产出"，用户可在 discover 视图仍看到探测提及数。
        """
        rows = conn.execute("SELECT id FROM sessions").fetchall()
        for r in rows:
            cnt = conn.execute(
                "SELECT COUNT(*) c FROM files WHERE session_id=?", (r["id"],)
            ).fetchone()["c"]
            conn.execute("UPDATE sessions SET file_count=? WHERE id=?", (cnt, r["id"]))
        conn.commit()
        return len(rows)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    @staticmethod
    def list_all(
        conn: sqlite3.Connection,
        status: str | None = None,
        workdir: str | None = None,
        tool: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> list[dict]:
        """列出已入库 sessions（join 目录路径 + 实际文件数 + 任务数）。

        - status：'imported' / 'error' 过滤；None 不过滤
        - workdir：只返回 cwd 在该目录（或子树）的 session
        - tool：只返回指定工具的 session
        - 按 started_at 降序（最近在前）
        """
        sql = """SELECT s.*, d.path AS dir_path,
                        (SELECT COUNT(*) FROM files f WHERE f.session_id=s.id) AS file_count_calc,
                        (SELECT COUNT(DISTINCT task_id) FROM files f
                          WHERE f.session_id=s.id AND f.task_id IS NOT NULL) AS task_count_calc
                 FROM sessions s
                 LEFT JOIN dirs d ON d.id=s.dir_id
                 WHERE 1=1"""
        params: list = []
        if status:
            sql += " AND s.status=?"
            params.append(status)
        if tool:
            sql += " AND s.tool=?"
            params.append(tool)
        if workdir:
            # session.cwd 来自 agent 会话文件，可能未 resolve（如 /tmp/a 而非 /private/tmp/a）；
            # 同时匹配 resolve 后与原始写法，保证过滤在两种形态下都生效。
            try:
                base = str(Path(workdir).resolve())
            except (OSError, RuntimeError, ValueError):
                base = workdir
            raw = str(workdir).rstrip("/") or "/"
            sql += " AND (s.cwd=? OR s.cwd LIKE ? OR s.cwd=? OR s.cwd LIKE ?)"
            params.extend([base, base + "/%", raw, raw + "/%"])
        sql += " ORDER BY s.started_at DESC LIMIT ?"
        params.append(max(1, limit))
        rows = conn.execute(sql, params).fetchall()
        # sessions.file_count 是冗余列（可能过期），展示用实际文件数覆盖
        out: list[dict] = []
        for r in rows:
            item = dict(r)
            item["file_count"] = item.pop("file_count_calc")
            item["task_count"] = item.pop("task_count_calc")
            out.append(item)
        return out

    @staticmethod
    def get_by_key(
        conn: sqlite3.Connection, tool: str, session_id: str
    ) -> dict | None:
        """按幂等键 (tool, session_id) 查单条 session。"""
        row = conn.execute(
            "SELECT * FROM sessions WHERE tool=? AND session_id=?",
            (tool, session_id),
        ).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def list_dirs(conn: sqlite3.Connection) -> list[dict]:
        """列出受管目录（dirs 表全量，含每个目录的已索引文件数，按 id 升序）。

        R2 下沉：CLI `ledger dirs` 原内嵌 SQL 迁到这里（数据访问层统一）。
        """
        rows = conn.execute("SELECT * FROM dirs ORDER BY id").fetchall()
        out: list[dict] = []
        for r in rows:
            item = dict(r)
            item["file_count"] = conn.execute(
                "SELECT COUNT(*) c FROM files WHERE dir_id=?", (r["id"],)
            ).fetchone()["c"]
            out.append(item)
        return out

    @staticmethod
    def attach_dir_ids(conn: sqlite3.Connection) -> int:
        """回填 sessions.dir_id：cwd 与 dirs.path（resolve 后）精确匹配。返回更新行数。"""
        dirs = {}
        for r in conn.execute("SELECT id, path FROM dirs").fetchall():
            try:
                dirs[str(Path(r["path"]).resolve())] = r["id"]
            except (OSError, RuntimeError, ValueError):
                dirs[r["path"]] = r["id"]
        rows = conn.execute(
            "SELECT id, cwd FROM sessions WHERE dir_id IS NULL AND cwd != ''"
        ).fetchall()
        updated = 0
        for r in rows:
            key = r["cwd"]
            try:
                key = str(Path(key).resolve())
            except (OSError, RuntimeError, ValueError):
                pass
            if key in dirs:
                conn.execute(
                    "UPDATE sessions SET dir_id=? WHERE id=?", (dirs[key], r["id"])
                )
                updated += 1
        conn.commit()
        return updated

    # ------------------------------------------------------------------
    # 关联 / 回填
    # ------------------------------------------------------------------

    @staticmethod
    def associate_scanned_files(
        conn: sqlite3.Connection, window_minutes: int = 120
    ) -> int:
        """scan 时对新索引文件做**保守** session 关联。返回关联文件数。

        只处理无歧义匹配（不会误挂到不相关 session）：
        1. file.path 位于 session.cwd 子树；
        2. file.mtime ∈ [started_at-window, ended_at+window]；
        3. 文件名命中该 session 涉及文件（tool_use file_path 文件名）
           **或** 该 cwd 只有这一个 session（无歧义归属）。
        显式 `sessions backfill` 另有更宽的 source_hint 意图词校验（见 backfill_file_sessions）。
        """
        return SessionStore._associate(
            conn, window_minutes=window_minutes, dry_run=False, allow_hint_match=False
        )["matched"]

    @staticmethod
    def backfill_file_sessions(
        conn: sqlite3.Connection,
        dry_run: bool = False,
        window_minutes: int = 120,
    ) -> dict:
        """老库存量回填：把 session_id IS NULL 的文件按三重校验挂到已入库 session。

        匹配规则（保守，三重校验同时满足才回填）：
        1. file.path 位于 session.cwd 子树；
        2. file.mtime ∈ [started_at-window, ended_at+window]（ended_at 空时用 started_at+window）；
        3. file.name 命中该 session 涉及文件（tool_use file_path 文件名）
           或 file.source_hint 已含该 session 意图词。
        - dry_run=True 只统计不写库；
        - 回填后刷新 sessions.file_count 冗余统计。
        """
        return SessionStore._associate(
            conn, window_minutes=window_minutes, dry_run=dry_run, allow_hint_match=True
        )

    @staticmethod
    def _associate(
        conn: sqlite3.Connection,
        window_minutes: int = 120,
        dry_run: bool = False,
        allow_hint_match: bool = False,
    ) -> dict:
        """关联/回填的公共实现。返回 {matched, unmatched, dry_run}。"""
        sessions = SessionStore.list_all(
            conn, status="imported", limit=BACKFILL_SESSION_LIMIT
        )
        sessions = [s for s in sessions if (s.get("cwd") or "").strip()]
        files = conn.execute(
            "SELECT id, path, name, mtime, source_hint "
            "FROM files WHERE session_id IS NULL AND archived=0"
        ).fetchall()
        if not sessions or not files:
            return {"matched": 0, "unmatched": len(files), "dry_run": bool(dry_run)}

        window = max(0.0, float(window_minutes) * 60.0)
        cwd_counts = Counter(s["cwd"] for s in sessions)
        updated: dict[int, int] = {}
        for s in sessions:
            cwd = s["cwd"]
            start = _iso_to_epoch(s.get("started_at") or "")
            if not start:
                continue
            end = _iso_to_epoch(s.get("ended_at") or "") or start
            lo, hi = start - window, end + window
            involved = session_involved_names(s)
            intents = [
                w.strip() for w in (s.get("intents") or "").split(";") if w.strip()
            ]
            unambig_cwd = cwd_counts.get(cwd, 0) == 1
            for f in files:
                if f["id"] in updated:
                    continue
                if not _within_dir(f["path"], cwd):
                    continue
                if not (lo <= f["mtime"] <= hi):
                    continue
                if f["name"] in involved:
                    pass  # 规则 3a：文件名命中（精确）
                elif allow_hint_match and intents and any(
                    w in _split_hint(f["source_hint"]) for w in intents
                ):
                    pass  # 规则 3b：source_hint 已含意图词（仅显式 backfill）
                elif unambig_cwd:
                    pass  # 无歧义：该 cwd 只有这一个 session
                else:
                    continue
                updated[f["id"]] = s["id"]

        if not dry_run:
            for fid, sid in updated.items():
                conn.execute("UPDATE files SET session_id=? WHERE id=?", (sid, fid))
                # 会话关联后：解除文件与自动任务的归属（session 是更权威信号，
                # 下次聚类按 session 重新聚合；人工任务不动）
                SessionStore.unassign_from_auto_task(conn, fid)
            SessionStore.cleanup_empty_tasks(conn)
            SessionStore.refresh_file_counts(conn)
            conn.commit()
        return {
            "matched": len(updated),
            "unmatched": len(files) - len(updated),
            "dry_run": bool(dry_run),
        }

    # ------------------------------------------------------------------
    # 任务联动（会话关联后收敛到 session 语义）
    # ------------------------------------------------------------------

    @staticmethod
    def unassign_from_auto_task(conn: sqlite3.Connection, file_id: int) -> None:
        """若文件挂在自动任务上，解除归属（task_id=NULL）。

        动机：session 边界是"权威信号"，一旦文件被关联到 session，就应让聚类
        按 session 重新聚合；但**人工任务**（kind='manual'）绝不自动动。
        """
        row = conn.execute(
            """SELECT f.task_id, t.kind
               FROM files f LEFT JOIN tasks t ON t.id=f.task_id WHERE f.id=?""",
            (file_id,),
        ).fetchone()
        if row and row["task_id"] is not None and row["kind"] == "auto":
            conn.execute("UPDATE files SET task_id=NULL WHERE id=?", (file_id,))

    @staticmethod
    def cleanup_empty_tasks(conn: sqlite3.Connection) -> int:
        """删除已无文件的自动任务（幽灵任务卡清理）。返回删除数。"""
        cur = conn.execute(
            """DELETE FROM tasks WHERE id NOT IN
               (SELECT DISTINCT task_id FROM files WHERE task_id IS NOT NULL)"""
        )
        return cur.rowcount


def _split_hint(source_hint: str) -> list[str]:
    """拆分 source_hint（';'/','/'；' 分隔，去空白）。"""
    return [
        w.strip() for w in _HINT_SPLIT_RE.split(source_hint or "") if w.strip()
    ]
