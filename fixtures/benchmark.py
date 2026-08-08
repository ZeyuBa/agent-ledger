"""S06 评测主流程：调用 ledger 扫描/聚类/检索接口 + 对照 ground_truth + 计时。

用法（在项目根目录）：
    PYTHONPATH=ledger python -m fixtures.verify --db fixtures/demo.db

本模块只读 fixtures 数据 + 写入调用方指定的演示库（fixtures/demo.db），
绝不触碰用户 ~/.ledger；路径一律 pathlib + resolve()。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------------------
# ledger 包引导：优先用 PYTHONPATH，未设置时把工程根 ledger/ 插入 sys.path。
# 仅 import（只读接口），不写任何 ~/.ledger 数据。
# ---------------------------------------------------------------------------
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_LEDGER_ROOT = _PROJECT_ROOT / "ledger"
if str(_LEDGER_ROOT) not in sys.path:
    sys.path.insert(0, str(_LEDGER_ROOT))

from fixtures.metrics import (  # noqa: E402
    macro_recall,
    median_ms,
    pairwise_f1,
    purity,
    recall_at_k,
    unclassified_rate,
)

from ledger.config import Config  # noqa: E402
from ledger.db import init_db  # noqa: E402
from ledger.scanner import scan_all  # noqa: E402
from ledger.search import search  # noqa: E402

DEFAULT_WORKSPACES = _PROJECT_ROOT / "fixtures" / "workspaces"
DEFAULT_GROUND_TRUTH = DEFAULT_WORKSPACES / ".ground_truth.json"

# 5 个受管 workdir（与 fixtures/scenarios.WORKDIRS 保持一致）
WORKDIRS: tuple[str, ...] = (
    "workdir_a",
    "workdir_b",
    "workdir_c",
    "workdir_d",
    "workdir_e",
)

# 关键链路附加检查涉及的特殊文件（场景设计约定，见成效定义 §1.3）
KEY_FILE_NOTES = "workdir_e/notes_v1.md"        # 期望并入任务 A（混排目录）
KEY_FILE_ANOMALY = "workdir_e/anomaly_detect_v1.py"  # 期望并入任务 C（混排目录）
KEY_FILE_USER = "workdir_e/user_notes.txt"      # 期望不进入任何任务（非产出）

# grep baseline 超时（秒）
GREP_TIMEOUT_SECONDS = 30


@dataclass
class BenchmarkResult:
    """一次成效评测的完整结果（供 verify.py 生成报告与判定）。"""

    # 数据概况
    workspaces: str = ""
    ground_truth: str = ""
    gt_tasks: dict[str, list[str]] = field(default_factory=dict)   # 任务 id -> 相对路径列表
    gt_non_output: list[str] = field(default_factory=list)         # 非产出相对路径
    gt_queries: list[dict] = field(default_factory=list)           # {q, target, note}
    gt_baseline_targets: list[dict] = field(default_factory=list)  # {id, desc, path, hard}
    gt_round_errors: list[dict] = field(default_factory=list)      # 生成偏差记录

    # 扫描统计
    indexed_files: int = 0
    auto_tasks: int = 0
    unclassified_files: int = 0
    summary_ok: int = 0
    scan_seconds: float = 0.0
    dirs_registered: int = 0

    # 维度二：检索命中率
    recall_at_k: float = 0.0          # top-k 命中率（k 为命令行参数，默认 10）
    recall_at_5: float = 0.0          # top-5 命中率（成效定义 §1.2 官方口径）
    per_query_hits: list[dict] = field(default_factory=list)  # {q, target, rank, hit_k, hit_5, top}

    # 维度三：聚类准确率
    purity: float = 0.0
    macro_recall: float = 0.0
    unclassified_rate: float = 0.0
    cluster_pairwise_f1: float = 0.0
    # 聚类口径说明
    gt_output_total: int = 0          # |P| ground_truth 产出文件数
    gt_output_unclassified: int = 0   # |U ∩ P|
    cluster_file_total: int = 0       # Σ|Sᵢ|（被聚类的产出文件数）

    # 关键链路附加检查（不计入三指标，单独 PASS/FAIL）
    key_chain: dict = field(default_factory=dict)

    # 维度一：找文件用时对比（自动化代理）
    find_median_ms: float = 0.0       # ledger.search 中位耗时（ms）
    grep_baseline_ms: float = 0.0     # grep -rn 全量搜索 baseline 中位耗时（ms）
    grep_baseline_samples: list[float] = field(default_factory=list)
    tree_files: int = 0               # 目录树文件总数（人工翻目录复杂度代理）
    tree_max_depth: int = 0           # 目录树最大深度（人工翻目录复杂度代理）


# ---------------------------------------------------------------------------
# ground_truth 解析
# ---------------------------------------------------------------------------
def load_ground_truth(
    gt_path: Path,
    workspaces: Path,
) -> tuple[dict[str, list[str]], list[str], list[dict], list[dict], list[dict]]:
    """读取 .ground_truth.json，返回 (tasks, non_output, queries, baseline_targets, round_errors)。

    tasks: 任务 id -> 该任务文件的相对路径列表（相对 workspaces 根）。
    """
    data = json.loads(gt_path.read_text(encoding="utf-8"))
    tasks: dict[str, list[str]] = {}
    for task in data.get("tasks", []):
        tasks[task["id"]] = [f["path"] for f in task.get("files", [])]
    non_output = list(data.get("non_output", []))
    queries = list(data.get("queries", []))
    baseline_targets = list(data.get("baseline_targets", []))
    round_errors = list((data.get("meta") or {}).get("round_errors", []))
    return tasks, non_output, queries, baseline_targets, round_errors


def _resolve(workspaces: Path, rel: str) -> Path:
    """把相对 workspaces 根的路径解析为绝对路径（resolve 后与 files.path 一致）。"""
    return (workspaces / rel).resolve()


# ---------------------------------------------------------------------------
# 目录树复杂度代理
# ---------------------------------------------------------------------------
def tree_stats(root: Path) -> tuple[int, int]:
    """统计目录树（含隐藏文件）的文件总数与最大深度。"""
    files = [p for p in root.rglob("*") if p.is_file()]
    max_depth = 0
    for p in files:
        depth = len(p.relative_to(root).parts)
        if depth > max_depth:
            max_depth = depth
    return len(files), max_depth


def grep_baseline_times(workspaces: Path, baseline_targets: list[dict]) -> list[float]:
    """grep -rn 全量内容搜索 baseline：对每个目标用其文件名主题词全量搜索。

    模拟"没有台账时，用户只能靠系统级全量搜索翻找"的基线耗时。
    返回每个目标的耗时（毫秒）；grep 不可用/超时时该项计 0（报告注明）。
    """
    times: list[float] = []
    for bt in baseline_targets:
        stem = Path(bt["path"]).stem  # 如 output_v3
        if not stem:
            stem = Path(bt["path"]).name
        t0 = time.perf_counter()
        try:
            subprocess.run(
                ["grep", "-rn", "--", stem, str(workspaces)],
                capture_output=True,
                timeout=GREP_TIMEOUT_SECONDS,
            )
            times.append((time.perf_counter() - t0) * 1000.0)
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            times.append(0.0)
    return times


# ---------------------------------------------------------------------------
# 聚类对照
# ---------------------------------------------------------------------------
def _cluster_metrics(
    conn,
    workspaces: Path,
    gt_tasks: dict[str, list[str]],
    gt_non_output: list[str],
) -> tuple[float, float, float, float, int, int, int]:
    """对照 ground_truth 计算 纯度/召回/未归类率/pairwise F1 及统计。

    口径（成效定义 §1.3）：
    - P = ground_truth.tasks[].files（标记为产出的文件，不含非产出）
    - S = 系统任务分组，只保留 P 内文件（多余产出/数据源无真实标签，不参与纯度分母）
    - U = task_id 为 NULL 的文件
    """
    rows = conn.execute("SELECT id, path, task_id FROM files").fetchall()
    id_by_path = {r["path"]: r["id"] for r in rows}
    id_to_task = {r["id"]: r["task_id"] for r in rows}

    # ground_truth 分组 → id 集合
    groups: list[set[int]] = []
    p_ids: set[int] = set()
    for _tid, rels in gt_tasks.items():
        ids = {id_by_path[str(_resolve(workspaces, r))] for r in rels if str(_resolve(workspaces, r)) in id_by_path}
        groups.append(ids)
        p_ids |= ids

    # 系统分组（task_id 非空），仅保留 P 内文件
    sys_groups: dict[int, set[int]] = {}
    for r in rows:
        if r["task_id"] is not None and r["id"] in p_ids:
            sys_groups.setdefault(r["task_id"], set()).add(r["id"])
    clusters = list(sys_groups.values())

    p_unclassified = sum(1 for pid in p_ids if id_to_task.get(pid) is None)
    cluster_file_total = sum(len(c) for c in clusters)

    return (
        purity(clusters, groups),
        macro_recall(clusters, groups),
        unclassified_rate(len(p_ids), p_unclassified),
        pairwise_f1(clusters, groups),
        len(p_ids),
        p_unclassified,
        cluster_file_total,
    )


def _key_chain_checks(
    conn,
    workspaces: Path,
    gt_tasks: dict[str, list[str]],
) -> dict:
    """关键链路附加检查（成效定义 §1.3，不计入三指标）。

    1) 任务 B 是否被聚为同一系统任务（≥4 个 B 文件同任务）；
    2) workdir_e 混排文件 notes_v1.md → 任务 A、anomaly_detect_v1.py → 任务 C；
    3) 非产出 user_notes.txt 未进入任何任务。
    """
    rows = conn.execute("SELECT id, path, task_id FROM files").fetchall()
    id_by_path = {r["path"]: r["id"] for r in rows}
    id_to_task = {r["id"]: r["task_id"] for r in rows}

    def _major_task(task_id: str) -> int | None:
        """返回某 ground_truth 任务文件中出现最多的系统任务 id。"""
        rels = gt_tasks.get(task_id, [])
        counter: Counter = Counter()
        for rel in rels:
            abs_path = str(_resolve(workspaces, rel))
            fid = id_by_path.get(abs_path)
            if fid is not None and id_to_task.get(fid) is not None:
                counter[id_to_task[fid]] += 1
        if not counter:
            return None
        return counter.most_common(1)[0][0]

    def _file_task(rel: str) -> int | None:
        fid = id_by_path.get(str(_resolve(workspaces, rel)))
        if fid is None:
            return None
        return id_to_task.get(fid)

    # 1) 任务 B 跨文件夹聚合
    b_rels = gt_tasks.get("B", [])
    b_tasks: Counter = Counter()
    for rel in b_rels:
        t = _file_task(rel)
        if t is not None:
            b_tasks[t] += 1
    b_same = b_tasks.most_common(1)[0][1] if b_tasks else 0

    # 2) 混排文件归位
    a_major = _major_task("A")
    c_major = _major_task("C")
    notes_task = _file_task(KEY_FILE_NOTES)
    anomaly_task = _file_task(KEY_FILE_ANOMALY)
    user_task = _file_task(KEY_FILE_USER)

    return {
        "task_b_total": len(b_rels),
        "task_b_same_task": b_same,
        "task_b_aggregated": b_same >= 4,
        "notes_task": notes_task,
        "notes_in_task_a": notes_task is not None and notes_task == a_major,
        "anomaly_task": anomaly_task,
        "anomaly_in_task_c": anomaly_task is not None and anomaly_task == c_major,
        "user_task": user_task,
        "user_unassigned": user_task is None,
        "a_major_task": a_major,
        "c_major_task": c_major,
    }


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def run_benchmark(
    db_path: Path,
    k: int = 10,
    workspaces_root: Path | None = None,
    ground_truth_path: Path | None = None,
    progress: Callable[[str], None] | None = None,
) -> BenchmarkResult:
    """执行一次完整成效评测，返回 BenchmarkResult。

    - 演示隔离：删除并重建 db_path（默认 fixtures/demo.db），绝不触碰 ~/.ledger。
    - 登记 5 个 workdir → 全量扫描（规则摘要 + 保守聚类）→ 检索 10 条查询 →
      聚类对照 ground_truth → grep baseline 计时 → 目录树复杂度统计。
    """
    workspaces = (workspaces_root or DEFAULT_WORKSPACES).resolve()
    gt_path = (ground_truth_path or DEFAULT_GROUND_TRUTH).resolve()
    db_path = Path(db_path).resolve()

    if progress:
        progress("加载 ground_truth 与清理演示库")
    if not gt_path.exists():
        raise FileNotFoundError(f"ground_truth 不存在：{gt_path}（请先运行 python -m fixtures.generate）")
    gt_tasks, gt_non_output, gt_queries, gt_baseline_targets, gt_round_errors = load_ground_truth(
        gt_path, workspaces
    )

    # 全新演示库（隔离 R6）
    if db_path.exists():
        db_path.unlink()
    for suffix in ("-wal", "-shm"):
        side = Path(str(db_path) + suffix)
        if side.exists():
            side.unlink()
    conn = init_db(db_path)

    # 登记 5 个 workdir
    dirs_registered = 0
    for wd in WORKDIRS:
        d = (workspaces / wd).resolve()
        if d.is_dir():
            conn.execute("INSERT INTO dirs(path) VALUES(?)", (str(d),))
            dirs_registered += 1
    conn.commit()

    # 全量扫描 + 聚类（计时）
    if progress:
        progress("全量扫描 + 保守聚类（规则摘要）")
    t0 = time.perf_counter()
    scan_result = scan_all(conn, cfg=Config.load(), full=True)
    scan_seconds = time.perf_counter() - t0

    indexed_files = conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"]
    auto_tasks = conn.execute("SELECT COUNT(*) c FROM tasks WHERE kind='auto'").fetchone()["c"]
    unclassified_files = conn.execute(
        "SELECT COUNT(*) c FROM files WHERE task_id IS NULL AND archived=0"
    ).fetchone()["c"]
    summary_ok = conn.execute("SELECT COUNT(*) c FROM files WHERE summary<>''").fetchone()["c"]

    # 维度二：检索命中率（每条查询检索 3 次计时，取中位数）
    if progress:
        progress("逐条检索 10 条 ground_truth 查询")
    per_query_hits: list[dict] = []
    found_lists: list[list[str]] = []
    truth_sets: list[set[str]] = []
    all_search_ms: list[float] = []
    for qi, q in enumerate(gt_queries, start=1):
        target_abs = str(_resolve(workspaces, q["target"]))
        samples: list[float] = []
        top: list[dict] = []
        for _ in range(3):
            t0 = time.perf_counter()
            top = search(conn, q["q"], limit=k)
            samples.append((time.perf_counter() - t0) * 1000.0)
        all_search_ms.extend(samples)
        top_paths = [r["path"] for r in top]
        rank = top_paths.index(target_abs) + 1 if target_abs in top_paths else None
        per_query_hits.append({
            "no": qi,
            "q": q["q"],
            "target": q["target"],
            "note": q.get("note", ""),
            "rank": rank,
            "hit_k": rank is not None and rank <= k,
            "hit_5": rank is not None and rank <= 5,
            "top": [Path(p).name for p in top_paths[:10]],
        })
        found_lists.append(top_paths)
        truth_sets.append({target_abs})

    recall_k = recall_at_k(found_lists, truth_sets, k)
    recall_5 = recall_at_k(found_lists, truth_sets, 5)

    # 维度三：聚类对照
    if progress:
        progress("聚类结果对照 ground_truth")
    (
        purity_val,
        recall_val,
        unclass_val,
        pf1,
        gt_output_total,
        gt_output_unclassified,
        cluster_file_total,
    ) = _cluster_metrics(conn, workspaces, gt_tasks, gt_non_output)

    key_chain = _key_chain_checks(conn, workspaces, gt_tasks)

    # 维度一：自动化代理（grep baseline + 目录树复杂度）
    if progress:
        progress("grep -rn 全量搜索 baseline + 目录树统计")
    grep_times = grep_baseline_times(workspaces, gt_baseline_targets)
    tree_files, tree_max_depth = tree_stats(workspaces)

    conn.close()

    return BenchmarkResult(
        workspaces=str(workspaces),
        ground_truth=str(gt_path),
        gt_tasks=gt_tasks,
        gt_non_output=gt_non_output,
        gt_queries=gt_queries,
        gt_baseline_targets=gt_baseline_targets,
        gt_round_errors=gt_round_errors,
        indexed_files=indexed_files,
        auto_tasks=auto_tasks,
        unclassified_files=unclassified_files,
        summary_ok=summary_ok,
        scan_seconds=scan_seconds,
        dirs_registered=dirs_registered,
        recall_at_k=recall_k,
        recall_at_5=recall_5,
        per_query_hits=per_query_hits,
        purity=purity_val,
        macro_recall=recall_val,
        unclassified_rate=unclass_val,
        cluster_pairwise_f1=pf1,
        gt_output_total=gt_output_total,
        gt_output_unclassified=gt_output_unclassified,
        cluster_file_total=cluster_file_total,
        key_chain=key_chain,
        find_median_ms=median_ms(all_search_ms),
        grep_baseline_ms=median_ms(grep_times),
        grep_baseline_samples=grep_times,
        tree_files=tree_files,
        tree_max_depth=tree_max_depth,
    )
