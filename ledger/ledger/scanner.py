"""扫描器：指纹增量 + 深度/隐藏限制 + 可插拔摘要引擎 + ai_likely 标记。

相对 v0.1 的改造（裁剪文档 §2.1 / 系统设计 v0.2 §1）：
- 增量比对升级为指纹（hash+size+mtime 三者全等才算未变，防止同 size/mtime 内容变更漏检）
- 支持 max_depth（-1 不限）与 skip_hidden（沿用 _should_skip_dir/_should_skip_file）
- 摘要走可插拔引擎：未配置 LLM 时用 RuleSummarizer；LLM 返回 None 自动降级
- `_mark_ai_likely` 简化启发式（扩展名/噪音词/目录名，仅打标记不过滤）
- 单文件错误绝不中断扫描（计入 ScanStats.errors）
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import clustering
from .config import DEFAULT_SKIP_DIRS, Config
from .fingerprint import Fingerprint
from .summarizers import LLMSummarizer, RuleSummarizer, SummarizerBase, SummaryResult
from .summarizers.rule import CATEGORY_BY_EXT

# 默认跳过的目录（S02 起与 config.DEFAULT_SKIP_DIRS 统一，单一来源）
SKIP_DIRS = DEFAULT_SKIP_DIRS
# 默认跳过的文件
SKIP_FILES = {"thumbs.db", ".ds_store", "desktop.ini", ".url"}
# 归档快捷方式后缀（归档时生成，不应索引）
SKIP_SUFFIXES = {".url"}
# 超过该大小的文件不读取内容（仅登记元数据）
MAX_CONTENT_SIZE = 100 * 1024 * 1024  # 100MB
# 超过该大小的文件直接跳过（不登记）
MAX_INDEX_SIZE = 2 * 1024 * 1024 * 1024  # 2GB

# ai_likely 启发式（仅打标记不过滤，Web 徽章演示用）
_AI_LIKELY_EXTS = CATEGORY_BY_EXT["data"] | CATEGORY_BY_EXT["script"]
_AI_NOISE_WORDS = (
    "output", "result", "results", "clean", "cleaned", "final", "processed",
    "merge", "merged", "export", "exported",
    "结果", "输出", "最终", "清洗", "分析", "导出", "合并",
)
_AI_DIR_WORDS = ("output", "results", "result", "结果", "输出")


@dataclass
class ScanStats:
    scanned: int = 0       # 遍历到的文件总数
    new: int = 0           # 新索引
    updated: int = 0       # 变更重新摘要
    skipped: int = 0       # 跳过（未变化/过大/清理）
    errors: int = 0
    dir_errors: list[str] = field(default_factory=list)


def _should_skip_dir(name: str, skip_hidden: bool = True) -> bool:
    return name.lower() in SKIP_DIRS or (skip_hidden and name.startswith("."))


def _should_skip_file(name: str, skip_hidden: bool = True) -> bool:
    return (
        name.lower() in SKIP_FILES
        or (skip_hidden and name.startswith("."))
        or name.lower().endswith(tuple(SKIP_SUFFIXES))
    )


def _make_summarizer(cfg: Config | None) -> SummarizerBase:
    """按配置选择摘要引擎：LLM 启用且可用时用 LLMSummarizer，否则规则引擎。

    E02：LLM enabled 且配置完整（cfg.llm.available()）才启用 LLMSummarizer；
    LLMSummarizer.summarize() 任何失败返回 None → upsert_file 自动降级 RuleSummarizer，
    summary_engine 字段随引擎写入 'llm' / 'rule'。
    """
    if cfg is not None and cfg.llm.available():
        llm = LLMSummarizer(cfg.llm)
        if llm.available():
            return llm
    return RuleSummarizer()


def _mark_ai_likely(path: Path, summary: SummaryResult | None = None) -> bool:
    """启发式标记疑似 AI 产出：扩展名/文件名噪音词/目录名（仅标记不过滤）。"""
    p = Path(path)
    if p.suffix.lower() in _AI_LIKELY_EXTS:
        return True
    stem = p.stem.lower()
    if any(w in stem for w in _AI_NOISE_WORDS):
        return True
    if any(part.lower() in _AI_DIR_WORDS for part in p.parts):
        return True
    if summary is not None and summary.category in ("data", "script"):
        return True
    return False


def upsert_file(
    conn: sqlite3.Connection,
    dir_id: int,
    path: Path,
    summarizer: SummarizerBase | None = None,
    full: bool = False,
) -> str:
    """索引单个文件。返回动作: new / updated / skipped / error / too_large。

    - 指纹（hash+size+mtime）与库中一致 → skipped（仅刷新 last_seen）
    - 指纹变化（或 v1 旧库无 content_hash）→ 重新摘要并更新全部 v2 列
    - 单文件任何异常都收敛为 "error"，绝不中断扫描
    """
    try:
        fp = Fingerprint.compute(path)
    except OSError:
        return "error"

    try:
        if fp.size > MAX_INDEX_SIZE:
            return "too_large"

        existing = conn.execute(
            "SELECT id, content_hash, size, mtime FROM files WHERE path=?", (str(path),)
        ).fetchone()

        # 指纹比对：hash/size/mtime 三者全等 → 未变化
        if existing and not full and existing["content_hash"]:
            old_fp = Fingerprint(
                hash_hex=existing["content_hash"],
                size=existing["size"],
                mtime=existing["mtime"],
            )
            if old_fp.matches(fp):
                conn.execute(
                    "UPDATE files SET last_seen=datetime('now','localtime') WHERE id=?",
                    (existing["id"],),
                )
                return "skipped"

        # 生成摘要（大文件只登记元数据，engine='none'）
        if fp.size > MAX_CONTENT_SIZE:
            summary_info = SummaryResult(
                summary=f"{Path(path).name}（大文件 {fp.size // (1024 * 1024)}MB，未读取内容）",
                category="other",
                engine="none",
            )
        else:
            engine = summarizer if summarizer is not None else RuleSummarizer()
            summary_info = engine.summarize(path)
            if summary_info is None:
                # LLM 未配置/不可用 → 降级规则引擎，不报错
                summary_info = RuleSummarizer().summarize(path) or SummaryResult(
                    summary=f"{Path(path).name}（摘要生成失败）",
                    engine="none",
                )

        ai_likely = 1 if _mark_ai_likely(path, summary_info) else 0
        tags_csv = ",".join(summary_info.tags[:8])

        if existing:
            conn.execute(
                """UPDATE files SET size=?, mtime=?, content_hash=?, summary=?, detail=?, tags=?,
                   readable_name=?, category=?, summary_engine=?, ai_likely=?,
                   last_seen=datetime('now','localtime') WHERE id=?""",
                (
                    fp.size, fp.mtime, fp.hash_hex,
                    summary_info.summary, summary_info.detail, tags_csv,
                    summary_info.readable_name, summary_info.category, summary_info.engine, ai_likely,
                    existing["id"],
                ),
            )
            return "updated"

        conn.execute(
            """INSERT INTO files(dir_id, path, name, ext, size, mtime, content_hash, summary, detail,
               tags, readable_name, category, summary_engine, ai_likely)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                dir_id, str(path), path.name, path.suffix.lower(), fp.size, fp.mtime, fp.hash_hex,
                summary_info.summary, summary_info.detail, tags_csv,
                summary_info.readable_name, summary_info.category, summary_info.engine, ai_likely,
            ),
        )
        return "new"
    except Exception:
        return "error"


def prune_orphans(conn: sqlite3.Connection, dir_id: int) -> int:
    """清理孤儿记录：数据库有记录、磁盘文件已不存在、且未归档的文件。返回删除数。"""
    rows = conn.execute(
        "SELECT id, path FROM files WHERE dir_id=? AND archived=0", (dir_id,)
    ).fetchall()
    removed = 0
    for r in rows:
        if not Path(r["path"]).exists():
            conn.execute("DELETE FROM files WHERE id=?", (r["id"],))
            removed += 1
    return removed


def scan_dir(
    conn: sqlite3.Connection,
    dir_id: int,
    dir_path: Path,
    progress=None,
    max_depth: int = -1,
    skip_hidden: bool = True,
    summarizer: SummarizerBase | None = None,
    full: bool = False,
) -> ScanStats:
    """递归扫描单个目录。max_depth: -1=不限；受管目录本身为第 1 层。

    progress: 可选回调 (current_name, stats)。
    """
    stats = ScanStats()
    root = Path(dir_path).resolve()

    def walk(current: Path, level: int):
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name.lower())
        except OSError as e:
            stats.dir_errors.append(f"{current}: {e}")
            return
        for entry in entries:
            try:
                is_dir = entry.is_dir()
                is_file = entry.is_file()
            except OSError:
                stats.errors += 1
                continue
            if is_dir:
                if _should_skip_dir(entry.name, skip_hidden=skip_hidden):
                    continue
                if max_depth >= 0 and level >= max_depth:
                    continue
                walk(entry, level + 1)
            elif is_file and not _should_skip_file(entry.name, skip_hidden=skip_hidden):
                stats.scanned += 1
                if progress:
                    progress(entry.name, stats)
                action = upsert_file(conn, dir_id, entry, summarizer=summarizer, full=full)
                if action == "new":
                    stats.new += 1
                elif action == "updated":
                    stats.updated += 1
                elif action in ("skipped", "too_large"):
                    stats.skipped += 1
                elif action == "error":
                    stats.errors += 1
                if stats.scanned % 200 == 0:
                    conn.commit()

    walk(root, 1)
    removed = prune_orphans(conn, dir_id)
    if removed:
        stats.skipped += removed  # 计数为"清理"
    conn.commit()
    return stats


def scan_all(
    conn: sqlite3.Connection,
    only_dir: str | Path | None = None,
    progress=None,
    cfg: Config | None = None,
    full: bool = False,
) -> dict:
    """扫描全部（或指定）受管目录，随后执行聚类。返回统计。

    cfg 提供全局默认 max_depth/skip_hidden 与摘要引擎配置（LLM enabled 时用 LLMSummarizer）；
    目录级配置（dirs.max_depth / dirs.skip_hidden）优先。
    cfg 为空时自动 Config.load()——保证 CLI/Web 的扫描入口无需显式传 cfg 也能启用 LLM 摘要。
    """
    if cfg is None:
        cfg = Config.load()

    if only_dir is not None:
        resolved = str(Path(only_dir).resolve())
        dirs = conn.execute(
            "SELECT * FROM dirs WHERE enabled=1 AND path=?", (resolved,)
        ).fetchall()
        if not dirs:
            # 修复：指定目录未登记/已停用时不再静默返回空结果
            return {"dirs": {resolved: {"error": "目录未登记或已停用（ledger add 登记后再扫描）"}}, "tasks_created": 0}
    else:
        dirs = conn.execute("SELECT * FROM dirs WHERE enabled=1").fetchall()

    summarizer = _make_summarizer(cfg)
    results = {}
    for d in dirs:
        p = Path(d["path"])
        if not p.is_dir():
            results[d["path"]] = {"error": "目录不存在或不可访问"}
            continue
        depth = d["max_depth"]
        if depth == -1 and cfg is not None:
            depth = cfg.scan.max_depth
        skip_hidden = bool(d["skip_hidden"])
        if cfg is not None and not cfg.scan.skip_hidden:
            skip_hidden = False
        stats = scan_dir(
            conn, d["id"], p,
            progress=progress,
            max_depth=depth,
            skip_hidden=skip_hidden,
            summarizer=summarizer,
            full=full,
        )
        results[d["path"]] = stats
    # session 模型重构：扫描后对新索引文件做保守 session 关联（仅无歧义匹配），
    # 让 `discover --yes → scan` 链路也能以 session 为单位聚类；老库文件不受影响。
    from .session_store import SessionStore

    window = cfg.cluster.window_minutes if cfg is not None else 120
    SessionStore.associate_scanned_files(conn, window_minutes=window)
    created = clustering.cluster_all(conn, cfg.cluster if cfg is not None else None)
    return {"dirs": results, "tasks_created": created}
