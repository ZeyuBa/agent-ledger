"""任务聚类：跨目录/跨会话的保守聚合（成效指标"聚类准确率"来源）。

策略（裁剪文档 §2.3 / §6 共享知识，S06 校准后；session 模型重构设计 §3.4）：
- **session 主信号**（cluster_by_session）：同 session 产出文件直接同簇，
  不受时间窗/相似度限制（session 自身时间跨度就是边界）；单文件 session 也建 task；
  门槛：组内任一文件 _strong_eligible（ai_likely 或含非泛化信号词）或该 session 有意图词。
- **跨 session 合并**（merge_sessions_cross，默认关闭）：不同 session（即使同 workdir）
  不默认合并；仅当 session_merge_enabled=true 时按「时间相邻（≤window）+ 意图词
  Jaccard ≥ session_merge_similarity」打分合并。跨 session 合并主要交给人工 taskops.merge_tasks。
- **无 session 兜底**（cluster_fallback）：session_id IS NULL 的存量文件（老库/未 link/
  未回填）走现有 _cluster_window（时间窗 + 同目录强信号 + 跨目录打分），保持不回归。
- 弱信号保持 task_id=NULL（未归类），绝不硬凑
- 人工操作（taskops.merge/split/rename/unassign）是唯一"高权限"路径
"""
from __future__ import annotations

import re
import sqlite3
from collections import Counter
from datetime import datetime
from pathlib import Path

from .config import ClusterConfig
from .similarity import keyword_jaccard, name_prefix_sim

# 泛词：标签/摘要中信息量低的词，不作为任务标题/信号词
GENERIC_TOPIC = {
    "脚本", "工作簿", "数据表格", "运行日志", "说明", "数组", "文件", "日志",
    "表格", "文档", "图片", "内容", "数据", "结果", "信息", "记录",
    "无顶层定义", "元素字段", "文本预览", "二进制文件",
}
# 文件名噪音词（与 summarizer 保持一致）
NAME_NOISE = {
    "output", "result", "results", "final", "processed", "clean", "cleaned",
    "data", "dataset", "file", "files", "new", "copy", "export", "exported",
    "tmp", "temp", "test", "backup", "merged", "merge", "v1", "v2", "v3",
    "v4", "v5", "out", "input",
}
# 信号权重默认值（与 ClusterConfig 默认一致；embedding 未配置恒为 0）
_NAME_WEIGHT = 0.3
_KEYWORD_WEIGHT = 0.5
_EMBED_WEIGHT = 0.0

_KEYWORD_RE = re.compile(r"[\u4e00-\u9fff]{2,10}")


def _theme_from_name(path: str) -> str:
    """从文件名的主题词兜底提取（英文/数字组合或中文串）。"""
    stem = Path(path).stem
    parts = [p for p in re.split(r"[_\-\s.]+", stem) if p]
    kept = [p for p in parts if p.lower() not in NAME_NOISE and not p.isdigit()]
    if kept:
        return "".join(kept)[:24]
    return ""


def _fmt_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _signal_keywords(row) -> list[str]:
    """信号原料：tags + summary 中文关键词（均去泛词），复用 files.summary/tags。"""
    tags = [
        t.strip() for t in (row["tags"] or "").split(",")
        if t.strip() and t.strip() not in GENERIC_TOPIC
    ]
    summary_kw = [w for w in _KEYWORD_RE.findall(row["summary"] or "") if w not in GENERIC_TOPIC]
    return tags + summary_kw


def _has_signal_keywords(row) -> bool:
    """文件是否含非泛化信号词（用于同目录强信号的门槛）。"""
    return bool(_signal_keywords(row))


def _strong_eligible(row) -> bool:
    """同目录强信号参与资格：疑似 AI 产出（ai_likely）或含非泛化信号词。

    门槛作用：user_notes.txt 等无信号杂项不进入强信号路径（不硬凑进任务）。
    """
    return bool(row["ai_likely"]) or _has_signal_keywords(row)


def _signal_score(a, b, embed=None, cfg: ClusterConfig | None = None) -> float:
    """多信号打分：命名前缀相似 + 关键词 Jaccard；embedding 权重 0（留接口）。

    a / b 为 dict-like（sqlite3.Row / dict），需含 name / tags / summary 字段。
    权重可经 cfg（ClusterConfig.name_prefix_weight / keyword_weight / embed_weight）覆盖，
    用于 S06 成效校准；cfg 为空时用模块默认值。
    """
    name_w = _NAME_WEIGHT
    kw_w = _KEYWORD_WEIGHT
    embed_w = _EMBED_WEIGHT
    if cfg is not None:
        name_w = cfg.name_prefix_weight
        kw_w = cfg.keyword_weight
        embed_w = cfg.embed_weight
    name_sim = name_prefix_sim(a["name"], b["name"])
    kw_sim = keyword_jaccard(_signal_keywords(a), _signal_keywords(b))
    embed_sim = 0.0  # 未配置 embedding（留接口；embed 参数保留签名）
    return name_sim * name_w + kw_sim * kw_w + embed_sim * embed_w


def _cluster_window(
    rows: list[sqlite3.Row],
    min_similarity: float,
    window_seconds: float = 0.0,
    cfg: ClusterConfig | None = None,
) -> list[list[sqlite3.Row]]:
    """窗内贪心聚合：每个文件与既有簇打分，强信号才并入。

    强信号分支（S06 校准，成效定义"同一 workdir 多轮产出"真实场景）：
    - 同 dir_id（同受管目录）且 mtime 在 cluster_window_minutes 内的文件，
      作为强信号直接并入（不受 min_similarity 限制），且压过任何跨目录信号；
    - 门槛：候选文件必须 _strong_eligible（ai_likely 或含非泛化信号词），
      避免 user_notes.txt 等无信号杂项被"硬凑"进任务；
    - 跨目录聚合仍走信号打分（_signal_score >= min_similarity）。
    """
    same_dir_strong = cfg.same_dir_strong if cfg is not None else True
    clusters: list[list[sqlite3.Row]] = []
    for row in rows:
        best_idx = -1
        best_score = 0.0
        for i, cluster in enumerate(clusters):
            score = _signal_score(cluster[-1], row, cfg=cfg)
            # 同目录 + 时间窗内 + 有资格 → 强信号直接同簇（压过跨目录）
            if (
                same_dir_strong
                and _strong_eligible(row)
                and (window_seconds <= 0.0 or (row["mtime"] - cluster[-1]["mtime"]) <= window_seconds)
                and any(member["dir_id"] == row["dir_id"] for member in cluster)
            ):
                score = 1.0 + score
            if score > best_score:
                best_score = score
                best_idx = i
        if best_idx >= 0 and best_score >= min_similarity:
            clusters[best_idx].append(row)
        else:
            clusters.append([row])
    return clusters


def _cluster_theme(cluster: list[sqlite3.Row]) -> str:
    """聚合主题词：标签众数 → 文件名主题 → 目录名兜底。"""
    counter: Counter = Counter()
    for r in cluster:
        for tag in (r["tags"] or "").split(","):
            tag = tag.strip()
            if tag and tag not in GENERIC_TOPIC:
                counter[tag] += 1
    for word, _cnt in counter.most_common():
        if word not in GENERIC_TOPIC:
            return word
    for r in cluster:
        theme = _theme_from_name(r["path"])
        if theme:
            return theme
    return Path(cluster[0]["path"]).parent.name


def _create_task(conn: sqlite3.Connection, cluster: list[sqlite3.Row]) -> int:
    """为簇创建任务（kind='auto'，dir_id 可空支持跨目录）并关联文件。"""
    theme = _cluster_theme(cluster)
    title = theme.strip()[:40] or "未命名任务"
    goal = theme.strip()[:40]

    dir_ids = {r["dir_id"] for r in cluster}
    dir_id = dir_ids.pop() if len(dir_ids) == 1 else None  # 跨目录 → 可空
    parents = {str(Path(r["path"]).parent) for r in cluster}
    dir_path = parents.pop() if len(parents) == 1 else ""

    start = _fmt_ts(cluster[0]["mtime"])
    end = _fmt_ts(cluster[-1]["mtime"])
    cur = conn.execute(
        """INSERT INTO tasks(dir_id, dir_path, title, goal, kind, started_at, ended_at, file_count)
           VALUES(?, ?, ?, ?, 'auto', ?, ?, ?)""",
        (dir_id, dir_path, title, goal, start, end, len(cluster)),
    )
    task_id = cur.lastrowid
    placeholders = ",".join("?" * len(cluster))
    conn.execute(
        f"UPDATE files SET task_id=? WHERE id IN ({placeholders})",
        [task_id] + [r["id"] for r in cluster],
    )
    return task_id


def _create_task_for_session(
    conn: sqlite3.Connection,
    cluster: list[sqlite3.Row],
    intents: str = "",
) -> int:
    """为单个 session 的产出建 task（kind='auto'，dir_id 可空支持跨目录）。

    session 主信号路径：组内 1 个产出文件也建 task（session 本身即强语义单元，
    与旧逻辑"单文件簇=弱信号不建"是有意的行为变化，见设计 §3.4）。
    标题优先用意图词（"标题含意图词"），无意图词回退 _cluster_theme。
    """
    theme = _session_theme(intents, cluster)
    title = theme.strip()[:40] or "未命名任务"
    goal = theme.strip()[:40]

    dir_ids = {r["dir_id"] for r in cluster}
    dir_id = dir_ids.pop() if len(dir_ids) == 1 else None  # 跨目录 → 可空
    parents = {str(Path(r["path"]).parent) for r in cluster}
    dir_path = parents.pop() if len(parents) == 1 else ""

    start = _fmt_ts(cluster[0]["mtime"])
    end = _fmt_ts(cluster[-1]["mtime"])
    cur = conn.execute(
        """INSERT INTO tasks(dir_id, dir_path, title, goal, kind, started_at, ended_at, file_count)
           VALUES(?, ?, ?, ?, 'auto', ?, ?, ?)""",
        (dir_id, dir_path, title, goal, start, end, len(cluster)),
    )
    task_id = cur.lastrowid
    placeholders = ",".join("?" * len(cluster))
    conn.execute(
        f"UPDATE files SET task_id=? WHERE id IN ({placeholders})",
        [task_id] + [r["id"] for r in cluster],
    )
    return task_id


def _session_theme(intents: str, cluster: list[sqlite3.Row]) -> str:
    """session 任务主题：意图词优先（';' 分隔取前 3 词），否则回退 _cluster_theme。"""
    words = [w.strip() for w in (intents or "").split(";") if w.strip()]
    if words:
        return ";".join(words[:3])
    return _cluster_theme(cluster)


def cluster_by_session(conn: sqlite3.Connection, cfg: ClusterConfig | None = None) -> int:
    """session 主信号聚类：同 session 文件直接同簇（不受时间窗/相似度限制）。

    门槛（防噪声 session 产生垃圾任务，设计 §3.4）：
    - 组内任一文件 _strong_eligible（ai_likely=1 或含非泛化信号词），**或**
    - 该 session 有意图词（intents != ''）。
    无意图词且文件全为弱信号杂项的 session 保持未归类（不进入兜底，防止误聚合）。
    返回新建任务数。
    """
    cfg = cfg or ClusterConfig()
    rows = conn.execute(
        """SELECT f.id, f.dir_id, f.path, f.name, f.mtime, f.tags, f.summary, f.ai_likely,
                  f.session_id, s.intents AS session_intents
           FROM files f
           LEFT JOIN sessions s ON s.id = f.session_id
           WHERE f.task_id IS NULL AND f.archived=0 AND f.session_id IS NOT NULL
           ORDER BY f.session_id, f.mtime ASC"""
    ).fetchall()
    if not rows:
        return 0

    created = 0
    current_sid: int | None = None
    cluster: list[sqlite3.Row] = []
    intents = ""

    def flush() -> None:
        nonlocal created
        if not cluster:
            return
        eligible = any(_strong_eligible(r) for r in cluster) or bool(
            intents and intents.strip()
        )
        if eligible:
            _create_task_for_session(conn, cluster, intents)
            created += 1
        # 不满足门槛 → 保持未归类（不进入兜底，避免弱信号 session 被时间窗误聚合）

    for row in rows:
        if row["session_id"] != current_sid:
            flush()
            cluster = []
            current_sid = row["session_id"]
            intents = row["session_intents"] or ""
        cluster.append(row)
    flush()
    conn.commit()
    return created


def _time_gap_seconds(end_a: str, start_b: str) -> float | None:
    """两个 ISO 时间（YYYY-MM-DD HH:MM:SS）的间隔秒数；无法解析返回 None。"""

    def _to_epoch(ts: str) -> float | None:
        if not ts:
            return None
        try:
            return datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            try:
                return datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").timestamp()
            except ValueError:
                return None

    e = _to_epoch(end_a)
    s = _to_epoch(start_b)
    if e is None or s is None:
        return None
    return max(0.0, s - e)


def merge_sessions_cross(conn: sqlite3.Connection, cfg: ClusterConfig | None = None) -> int:
    """跨 session 合并（默认关闭，保守）：时间相邻 + 意图词 Jaccard 打分。

    只作用于 session 聚类生成的自动任务（kind='auto'）：按任务开始时间排序，
    相邻任务对满足「时间间隔 ≤ window 且 意图词 Jaccard ≥ session_merge_similarity」
    则后者并入前者。低于阈值不合并；默认 session_merge_enabled=False 直接返回 0。
    跨 session 合并的高权限路径仍是人工 taskops.merge_tasks。
    返回合并次数（减少的任务数）。
    """
    cfg = cfg or ClusterConfig()
    if not cfg.session_merge_enabled:
        return 0

    rows = conn.execute(
        """SELECT t.id AS task_id, t.started_at, t.ended_at,
                  s.id AS session_id, s.intents
           FROM tasks t
           JOIN files f ON f.task_id = t.id
           JOIN sessions s ON s.id = f.session_id
           WHERE t.kind='auto' AND t.archived=0
           GROUP BY t.id"""
    ).fetchall()
    if len(rows) < 2:
        return 0

    window = cfg.window_minutes * 60.0
    ordered = sorted(rows, key=lambda r: (r["started_at"] or ""))
    merged = 0
    i = 0
    while i < len(ordered) - 1:
        a = ordered[i]
        b = ordered[i + 1]
        gap = _time_gap_seconds(a["ended_at"], b["started_at"])
        sim = keyword_jaccard(
            [w for w in (a["intents"] or "").split(";") if w.strip()],
            [w for w in (b["intents"] or "").split(";") if w.strip()],
        )
        if gap is not None and gap <= window and sim >= cfg.session_merge_similarity:
            # b 并入 a：文件改挂 + 时间范围/统计刷新 + 删除 b
            conn.execute(
                "UPDATE files SET task_id=? WHERE task_id=?", (a["task_id"], b["task_id"])
            )
            bounds = conn.execute(
                "SELECT MIN(started_at) AS started_at, MAX(ended_at) AS ended_at "
                "FROM tasks WHERE id IN (?, ?)",
                (a["task_id"], b["task_id"]),
            ).fetchone()
            conn.execute(
                """UPDATE tasks SET started_at=?, ended_at=?,
                     file_count=(SELECT COUNT(*) FROM files WHERE task_id=?)
                   WHERE id=?""",
                (
                    bounds["started_at"], bounds["ended_at"],
                    a["task_id"], a["task_id"],
                ),
            )
            conn.execute("DELETE FROM tasks WHERE id=?", (b["task_id"],))
            merged += 1
            ordered.pop(i + 1)  # b 已删除
        else:
            i += 1
    conn.commit()
    return merged


def cluster_fallback(conn: sqlite3.Connection, cfg: ClusterConfig | None = None) -> int:
    """无 session 兜底：session_id IS NULL 的存量文件走旧 _cluster_window（不回归）。"""
    cfg = cfg or ClusterConfig()
    window = cfg.window_minutes * 60.0
    min_sim = cfg.min_similarity

    rows = conn.execute(
        """SELECT id, dir_id, path, name, mtime, tags, summary, ai_likely
           FROM files WHERE task_id IS NULL AND archived=0 AND session_id IS NULL
           ORDER BY mtime ASC"""
    ).fetchall()
    if not rows:
        return 0

    # 无信号杂项（非 ai_likely 且无非泛化信号词）一律不参与聚类 → 保持未归类。
    rows = [r for r in rows if _strong_eligible(r)]
    if not rows:
        return 0

    # 全局时间窗分组（链式：与窗内最后一个文件的时间差 <= window）
    windows: list[list[sqlite3.Row]] = []
    for row in rows:
        if windows and (row["mtime"] - windows[-1][-1]["mtime"]) <= window:
            windows[-1].append(row)
        else:
            windows.append([row])

    created = 0
    for win in windows:
        for cluster in _cluster_window(win, min_sim, window_seconds=window, cfg=cfg):
            if len(cluster) >= 2:  # 单文件簇 = 弱信号 → 保持未归类
                _create_task(conn, cluster)
                created += 1
    conn.commit()
    return created


def cluster_all(conn: sqlite3.Connection, cfg: ClusterConfig | None = None) -> int:
    """对所有未归类文件执行保守聚合，返回新建任务数。

    主链路 = session 主信号（cluster_by_session）→ 跨 session 合并（默认关）
    → 无 session 兜底（cluster_fallback）。兼容包装：scan_all / 测试仍调用本函数。
    cfg 提供 window/min_similarity/权重/同目录强信号/session 合并等校准参数（S06）。
    """
    cfg = cfg or ClusterConfig()
    created = 0
    created += cluster_by_session(conn, cfg)
    merge_sessions_cross(conn, cfg)
    created += cluster_fallback(conn, cfg)
    return created
