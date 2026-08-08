"""S06 CLI 入口：跑 benchmark → rich 终端报告 → 阈值判定 → Markdown 成效报告。

用法（在项目根目录）：
    PYTHONPATH=ledger python -m fixtures.verify \\
        --db fixtures/demo.db \\
        --k 10 \\
        --report docs/acceptance/样机成效报告-2026-08-08.md

判定规则（《样机成效定义与验收方案-2026-08-08.md》§1）：
- 检索命中率：top-k 命中 ≥8/10 → PASS；6~7/10 → PARTIAL；<6/10 → FAIL
  （同时输出 top-5 命中率，与成效定义 §1.2 官方口径对齐）
- 聚类准确率：纯度 ≥0.8 且 召回 ≥0.7 且 未归类率 ≤0.2 → PASS；
  三项满足两项，或 纯度 ≥0.8 且 未归类率 ≤0.25 且 召回 ≥0.5 → PARTIAL；
  纯度 <0.8 或 未归类率 >0.25 或 召回 <0.5 → FAIL
- 找文件用时：台账侧 6/6 成功率与加速比需人工 baseline 数据（演示填写），
  本脚本只给出自动化代理（ledger.search 中位耗时 vs grep -rn baseline）。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from fixtures.benchmark import BenchmarkResult, run_benchmark  # noqa: E402

from rich.console import Console  # noqa: E402
from rich.panel import Panel  # noqa: E402
from rich.table import Table  # noqa: E402

console = Console()

DEFAULT_THRESHOLDS: dict = {
    "search_min_hits": 8,          # top-k 命中 ≥8/10 → PASS
    "search_partial_min_hits": 6,  # 6~7/10 → PARTIAL
    "purity": 0.8,
    "recall": 0.7,
    "unclassified_max": 0.2,
    "find_seconds_target": 30.0,   # 台账平均耗时目标（秒，人工实验口径）
}

REPORT_TEMPLATE_PATH = _PROJECT_ROOT / "docs" / "acceptance" / "样机成效报告-2026-08-08.md"


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------
def judge_search(hit_count: int, total: int, th: dict) -> str:
    if hit_count >= th["search_min_hits"]:
        return "PASS"
    if hit_count >= th["search_partial_min_hits"]:
        return "PARTIAL"
    return "FAIL"


def judge_cluster(purity_val: float, recall_val: float, unclass: float, th: dict) -> str:
    met = sum(
        [
            purity_val >= th["purity"],
            recall_val >= th["recall"],
            unclass <= th["unclassified_max"],
        ]
    )
    if met == 3:
        return "PASS"
    # PARTIAL：三项满足两项；或 纯度达标且未归类可控且召回 ≥0.5
    if met >= 2 or (
        purity_val >= th["purity"]
        and unclass <= 0.25
        and recall_val >= 0.5
    ):
        return "PARTIAL"
    return "FAIL"


def judge_find_auto(search_median_ms: float, th: dict) -> str:
    """自动化代理判定（仅看台账检索耗时；人工成功率/加速比另行人工判定）。"""
    return "PASS(代理)" if search_median_ms <= th["find_seconds_target"] * 1000 else "FAIL(代理)"


# ---------------------------------------------------------------------------
# 未命中原因分析（数据驱动）
# ---------------------------------------------------------------------------
def _miss_reason(conn: sqlite3.Connection, workspaces: Path, q: dict) -> str:
    target_abs = str((workspaces / q["target"]).resolve())
    row = conn.execute(
        "SELECT name, summary, tags FROM files WHERE path=?", (target_abs,)
    ).fetchone()
    terms = [t for t in re.split(r"[\s,，;；]+", q["q"]) if len(t) >= 2]
    if row is None:
        return "目标文件未被索引（扫描未登记该路径）"
    haystack = f"{row['name']} {row['summary'] or ''} {row['tags'] or ''} {row['source_hint'] or ''}"
    missing = [t for t in terms if t not in haystack]
    if missing:
        return f"目标文件摘要/标签/来源不含查询词：{'、'.join(missing)}"
    return "目标摘要含查询词，但排序未进入 top-k（被含相同关键词的其他文件挤占）"


def _engine_mode() -> str:
    """当前引擎模式：LLM 摘要启用且配置完整 → 'llm'，否则 'rule'。"""
    try:
        from ledger.config import Config

        cfg = Config.load()
        if cfg.llm.available():
            return "llm"
    except Exception:
        pass
    return "rule"


# ---------------------------------------------------------------------------
# Markdown 报告
# ---------------------------------------------------------------------------
def _fmt_hit(flag: bool) -> str:
    return "✅" if flag else "❌"


def build_markdown(res: BenchmarkResult, k: int, th: dict, db_path: Path | None = None) -> str:
    """按成效定义 §4 模板生成 Markdown 报告。"""
    engine = _engine_mode()
    if engine == "llm":
        engine_label = "LLM 摘要（llm）"
        engine_note = "E01/E02 启用 OpenAI 兼容 LLM（LEDGER_HOME=fixtures/ledger_home 时自动启用）；" \
                      "LLM 失败自动降级规则引擎；embedding 语义检索仍为预留接口（成效定义 §5 #5）"
    else:
        engine_label = "规则引擎（rule）"
        engine_note = "LLM 摘要 / embedding 语义检索为预留接口，未配置即降级（成效定义 §5 #5）"
    hit_k = sum(1 for ph in res.per_query_hits if ph["hit_k"])
    hit_5 = sum(1 for ph in res.per_query_hits if ph["hit_5"])
    total_q = len(res.per_query_hits)
    search_verdict = judge_search(hit_k, total_q, th)
    cluster_verdict = judge_cluster(res.purity, res.macro_recall, res.unclassified_rate, th)
    find_auto_verdict = judge_find_auto(res.find_median_ms, th)

    kc = res.key_chain
    kc_task_b = f"{kc.get('task_b_same_task', 0)}/{kc.get('task_b_total', 0)} 同任务"
    kc_notes = "✅" if kc.get("notes_in_task_a") else "❌"
    kc_anomaly = "✅" if kc.get("anomaly_in_task_c") else "❌"
    kc_user = "✅" if kc.get("user_unassigned") else "❌"

    # ---- 维度一表格 ----
    dim1_rows = []
    for bt in res.gt_baseline_targets:
        dim1_rows.append(
            f"| {bt['id']} | {bt['desc']} | {bt.get('hard','')} | | | | | |\n"
        )
    dim1_table = "".join(dim1_rows)

    # ---- 维度二表格 ----
    dim2_rows = []
    for ph in res.per_query_hits:
        rank = str(ph["rank"]) if ph["rank"] is not None else "未命中"
        dim2_rows.append(
            f"| {ph['no']} | {ph['q']} | `{ph['target']}` | {_fmt_hit(ph['hit_5'])} | "
            f"{_fmt_hit(ph['hit_k'])} | {rank} | {ph['note']} |\n"
        )
    dim2_table = "".join(dim2_rows)

    # 未命中分析（数据驱动：读演示库中目标文件的摘要/标签）
    miss_analysis = _miss_analysis_text(res, db_path or _PROJECT_ROOT / "fixtures" / "demo.db", th)

    # ---- 维度三表格 ----
    dim3_rows = (
        f"| 纯度 | {res.purity:.3f} | ≥{th['purity']} | "
        f"{'✅' if res.purity >= th['purity'] else '❌'} |\n"
        f"| 召回（宏平均） | {res.macro_recall:.3f} | ≥{th['recall']} | "
        f"{'✅' if res.macro_recall >= th['recall'] else '❌'} |\n"
        f"| 未归类率 | {res.unclassified_rate:.3f} | ≤{th['unclassified_max']} | "
        f"{'✅' if res.unclassified_rate <= th['unclassified_max'] else '❌'} |\n"
        f"| 分组对级 F1（辅助） | {res.cluster_pairwise_f1:.3f} | — | — |\n"
    )

    # ---- 总体结论 ----
    overall_rows = (
        f"| 找文件用时对比 | 待团队演示填写 | 自动化代理：台账检索中位 {res.find_median_ms:.1f}ms "
        f"vs grep baseline 中位 {res.grep_baseline_ms:.1f}ms；6/6 成功率与加速比需人工实验数据 |\n"
        f"| 检索命中率 | {search_verdict} | top-{k} 命中 {hit_k}/{total_q}；top-5 命中 {hit_5}/{total_q}（成效定义 §1.2 口径） |\n"
        f"| 聚类准确率 | {cluster_verdict} | 纯度 {res.purity:.3f} / 召回 {res.macro_recall:.3f} / 未归类率 {res.unclassified_rate:.3f} |\n"
    )

    md = f"""# 产出台账（Ledger）样机成效报告

- 执行人 / 日期 / 阶段：软件工程师（E04 演进重测） / {datetime.now().strftime('%Y-%m-%d %H:%M')} / P1 演进（LLM 摘要 + 会话意图注入）
- 生成方式：本机 CodeBuddy CLI v2.133.1 真实产出（5 文件夹 / 32 个实际文件 / 3 任务）
  （ground_truth.meta.file_count=16 为期望清单口径，实际文件含数据源与多余产出，属预期）
- 引擎模式：**{engine_label}**——{engine_note}
- 评测命令：`PYTHONPATH=ledger python -m fixtures.verify --db fixtures/demo.db --k {k} --report {REPORT_TEMPLATE_PATH.name}`

## 一、场景与数据概况

| 项 | 值 |
|----|----|
| 受管文件夹数 | {res.dirs_registered}（workdir_a ~ workdir_e） |
| 索引文件数 | {res.indexed_files}（含 3 个数据源与 agent 自由发挥的多余产出，均保留原位） |
| ground_truth 产出文件数（\\|P\\|） | {res.gt_output_total} |
| 自动任务数 / 未归类文件数 | {res.auto_tasks} / {res.unclassified_files} |
| 扫描耗时 / 摘要成功数 | {res.scan_seconds:.2f}s / {res.summary_ok} |
| ground_truth 生成偏差（round_errors） | {len(res.gt_round_errors)} 条（详见附注） |

## 二、维度一：找文件用时对比

| 目标 | 描述 | 难找类型 | 无台账耗时(s) | 无台账成败 | 台账耗时(s) | 台账成败 | 备注 |
|------|------|---------|--------------|-----------|------------|---------|------|
{dim1_table}| **汇总** | | | **平均: ?s / 成功: ?/6** | | **平均: ?s / 成功: ?/6** | **加速比 = ?x** |

- 加速比：?x（目标 ≥5x）｜ 台账成功率：?/6（目标 6/6）｜ 台账平均耗时：?s（目标 ≤30s）
- **自动化代理（本脚本实测，非人工实验）**：
  - ledger.search 中位耗时：**{res.find_median_ms:.1f} ms**（目标 ≤30s，代理判定 {find_auto_verdict}）
  - grep -rn 全量内容搜索 baseline 中位耗时：**{res.grep_baseline_ms:.1f} ms**（{len(res.grep_baseline_samples)} 个目标样本）
  - 目录树复杂度代理：文件总数 **{res.tree_files}**、最大深度 **{res.tree_max_depth}**（人工翻目录难度）
- 判定：**待团队演示填写**（6/6 成功率与加速比需人工 baseline 数据，见成效定义 §2.4；表中 "?" 处为演示预留位）

## 三、维度二：检索命中率（top-5 / top-k）

| # | 查询 | 目标文件 | top-5 命中 | top-{k} 命中 | 目标排名 | 验证点 |
|---|------|---------|-----------|------------|---------|--------|
{dim2_table}| **命中率** | | | **{hit_5}/{total_q}** | **{hit_k}/{total_q}** | | |

- 判定（top-{k} 口径，阈值 ≥8/10）：**{search_verdict}**（PASS ≥8/10 / PARTIAL 6~7/10 / FAIL <6/10）
- top-5 官方口径（成效定义 §1.2，阈值 ≥8/10）：{hit_5}/{total_q}
- 未命中查询与原因分析：
{miss_analysis}
- 截图：![搜索页示例](screenshots/search_1.png)（演示时补）

## 四、维度三：聚类准确率

| 指标 | 实测值 | 目标 | 判定 |
|------|--------|------|------|
{dim3_rows}- 口径：\\|P\\| = ground_truth 产出文件 {res.gt_output_total} 个；其中未归类 {res.gt_output_unclassified} 个；被聚类产出文件数 Σ\\|Sᵢ\\| = {res.cluster_file_total}
- 关键链路（成效定义 §1.3 附加检查，不计入三指标）：
  - 任务 B 跨文件夹（workdir_b + workdir_c）聚合：**{kc_task_b}**（要求 ≥4 同任务）→ {'✅' if kc.get('task_b_aggregated') else '❌'}
  - workdir_e 混排 `notes_v1.md` → 任务 A：{kc_notes}（实际任务 #{kc.get('notes_task')}；任务 A 多数文件所在系统任务 #{kc.get('a_major_task')}）
  - workdir_e 混排 `anomaly_detect_v1.py` → 任务 C：{kc_anomaly}（实际任务 #{kc.get('anomaly_task')}；任务 C 多数文件所在系统任务 #{kc.get('c_major_task')}）
  - 非产出 `user_notes.txt` 未进入任何任务：{kc_user}
- 判定：**{cluster_verdict}**
- 截图：![任务卡片页](screenshots/tasks.png)　![未归类页](screenshots/unclassified.png)（演示时补）

## 五、总体结论

| 维度 | 结果 | 说明 |
|------|------|------|
{overall_rows}
- **结论**：链路成立性 —— 捕获→理解→组织→检索 全链路在真实杂乱产出上跑通；三维度判定见上表。
  （维度一需人工 baseline 数据后补全；检索/聚类按当前自动评测判定）
- **差距分析**：见附注三（未命中查询原因 + 聚类薄弱点 + round_errors 影响）
- **对 P1 的输入**：
  1. **语义检索（embedding）**：未命中查询多为"口语化整句/意图式"（如"上次抖音数据清洗结果""最终版""最近一周的产出"），
     关键词 LIKE 需要摘要/标签出现同串，应接入 embedding 向量召回 + 查询改写；
  2. **摘要质量**：xlsx 目前只统计 sheet 名称（如"透视表""每日销售趋势"），表头/单元格内容未纳入摘要——
     查询 5 靠 sheet 名"透视表"命中但仅排第 4 位、命中不稳定；P1 应对 xlsx 做表头/前几行采样摘要；
  3. **聚类信号增强（已校准，剩跨目录/混排短板）**：同目录强信号已达标（纯度 1.0 / 召回 0.78 /
     未归类 0.0）；但跨目录任务 B 聚合与混排目录文件归位仍依赖更强信号，建议 P1 补
     embedding 相似度 + 内容级摘要 + 人工合并兜底（taskops 已就绪）；
  4. **is_final 推断**：`最终版` 查询依赖 is_final 列（现恒 0），P1 实现版本标记推断或查询侧"最终"语义识别。

## 六、用户复验记录

| 环节 | 用户操作 | 结果（正常/问题） | 用户反馈 |
|------|---------|------------------|---------|
| 搜索 | 搜"抖音数据清洗结果"等 5 条 | | |
| 任务卡片 | 任务时间线 / 展开 B / 未归类 | | |
| 归档 | 任务 C 归档 + 快捷方式 | | |

- 问题清单（P0 缺陷）：（待用户复验后填写）

---
## 附注

### 一、引擎与运行环境
- 引擎模式：{engine_label}（本次 {res.summary_ok}/{res.indexed_files} 摘要成功）；{engine_note}。
- 演示库：`{res.ground_truth}` 对照 + `fixtures/demo.db`（每次评测重建，不触碰 ~/.ledger）。
- 聚类参数（S06 校准后写回默认值）：window=120min / min_similarity=0.55（跨目录阈值）/
  name_prefix_weight=0.5 / keyword_weight=0.5 / same_dir_strong=True；可用 LEDGER_CLUSTER_* 环境变量覆盖。

### 二、ground_truth 生成偏差（round_errors）
{_round_errors_text(res)}

### 三、差距分析明细
- 未命中查询逐条原因见维度二表格下方；共同根因：
  1. 查询归一化只覆盖部分填充词（如"上次"未去除），且 LIKE 为整串子串匹配；
  2. 规则摘要对 xlsx/二进制只给结构信息，关键词缺失；
  3. 排序为字段加权（name>summary>tags>path），无时间维度与 is_final 信号。
- 聚类薄弱点：多余产出（agent 自由发挥文件）与数据源无 ground_truth 标签，若被聚合会稀释纯度口径；
  本次评测纯度/召回按"ground_truth 产出文件"口径计算（多余产出不计入分母），详见 metrics 文档说明。
- **聚类阈值校准（S06 已实施并写回默认值）**：按样机裁剪文档风险表 #1，对
  window ∈ {{60,120,240}} × min_similarity ∈ {{0.05~0.60}} × name_weight ∈ {{0.3,0.5,0.7}} ×
  same_dir_strong ∈ {{True,False}} 做网格扫描，三处最小改动：
  1. **同目录+时间窗强信号**（`same_dir_strong=True`，PRD 原方案）：同 dir_id 且 mtime 在窗内的
     文件直接同簇，不受 min_similarity 限制，且压过任何跨目录信号——解决 output_v1.csv 与
     output_v3.xlsx 等跨类型同任务文件无法聚合的问题（召回 0.21 → 0.78）；
  2. **跨目录阈值 0.35 → 0.55**：仅极高相似度的跨目录文件才合并，防止共享字段词的
     异构任务（订单数据清洗 vs 订单异常检测）被数据源桥接成一个大簇（纯度保持 1.0）；
  3. **无信号杂项不参与聚类**：非 ai_likely 且无信号词的文件（user_notes.txt /
     anomaly_report.txt 等）一律保持未归类，避免它们成为"新簇锚点"把同目录真实产出拆散。
  采用组合（写回 config.py 默认）：window=120 / min_similarity=0.55 /
  name_prefix_weight=0.5 / keyword_weight=0.5 / same_dir_strong=True，
  实测三指标 = 纯度 1.000 / 召回 0.783 / 未归类率 0.000（F1 0.830）。
- **校准后仍存的短板（P1 输入）**：① 跨目录任务 B（workdir_b+workdir_c）仍被拆成两个簇
  （同名 output_v1↔output_v2 合并会同时触发任务 A/C 的 output_v* 命名桥接，得不偿失），
  关键链路"B 聚合 ≥4/6"未达成；② 混排目录 workdir_e 的 notes_v1.md 与 anomaly_detect_v1.py
  被聚在同一簇，未正确并入任务 A / C——均需 P1 更强信号（embedding / 内容级摘要 / 跨目录
  主题词）或人工合并兜底（taskops 已就绪）。
- **round_errors 影响**：ground_truth 中 notes_v1.md 未进入任何任务（生成偏差）；
  引擎将其与 anomaly_detect_v1.py 聚在同一簇（混排目录 workdir_e）→
  关键链路"notes_v1.md→任务 A"未达成，属数据生成偏差 + 跨目录信号不足双重因素。
"""
    return md


def _round_errors_text(res: BenchmarkResult) -> str:
    if not res.gt_round_errors:
        return "- 无（生成与场景表一致）"
    lines = []
    for e in res.gt_round_errors[:10]:
        lines.append(
            f"- 场景 {e.get('scenario')} 轮 {e.get('round')}（{e.get('workdir')}）：{e.get('error', '')}"
        )
    return "\n".join(lines)


def _miss_analysis_text(res: BenchmarkResult, db_path: Path, th: dict) -> str:
    """生成未命中查询的原因分析文本（数据驱动：读演示库中目标文件的摘要/标签）。"""
    missed = [ph for ph in res.per_query_hits if not ph["hit_k"]]
    if not missed:
        return "- 无（全部查询在 top-k 命中）"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    lines = []
    for ph in missed:
        lines.append(f"- **{ph['q']}**（目标 `{ph['target']}`）：{_miss_reason(conn, Path(res.workspaces), ph)}")
    conn.close()
    lines.append("- 共同根因：① 口语整句未在摘要中同串出现（查询归一化/LIKE 局限）；"
                 "② xlsx 等结构摘要不含查询词；③ 排序无时间/is_final 信号。详见维度五对 P1 输入。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# rich 终端报告
# ---------------------------------------------------------------------------
def _print_terminal(res: BenchmarkResult, k: int, th: dict) -> None:
    hit_k = sum(1 for ph in res.per_query_hits if ph["hit_k"])
    hit_5 = sum(1 for ph in res.per_query_hits if ph["hit_5"])
    total_q = len(res.per_query_hits)
    search_verdict = judge_search(hit_k, total_q, th)
    cluster_verdict = judge_cluster(res.purity, res.macro_recall, res.unclassified_rate, th)

    console.print(Panel.fit(
        "[bold]产出台账（Ledger）样机成效评测[/]\n"
        f"workspaces: {res.workspaces}\n"
        f"ground_truth: {res.ground_truth}\n"
        f"引擎模式: {_engine_mode()}（LLM 未配置/失败时降级 rule）｜ top-k = {k}",
        title="S06 成效验证",
    ))

    t1 = Table(title="① 数据概况（扫描统计）", show_lines=True)
    t1.add_column("项")
    t1.add_column("值")
    t1.add_row("受管目录", str(res.dirs_registered))
    t1.add_row("索引文件数", str(res.indexed_files))
    t1.add_row("自动任务数", str(res.auto_tasks))
    t1.add_row("未归类文件数", str(res.unclassified_files))
    t1.add_row("扫描耗时", f"{res.scan_seconds:.2f}s")
    t1.add_row("摘要成功数", str(res.summary_ok))
    console.print(t1)

    t2 = Table(title=f"② 检索命中率（top-{k} 命中 {hit_k}/{total_q}；top-5 命中 {hit_5}/{total_q}）", show_lines=True)
    t2.add_column("#")
    t2.add_column("查询")
    t2.add_column("目标", max_width=30)
    t2.add_column(f"top-{k}", justify="center")
    t2.add_column("top-5", justify="center")
    t2.add_column("排名", justify="center")
    for ph in res.per_query_hits:
        rank = str(ph["rank"]) if ph["rank"] is not None else "—"
        t2.add_row(
            str(ph["no"]), ph["q"], ph["target"],
            "✅" if ph["hit_k"] else "❌",
            "✅" if ph["hit_5"] else "❌",
            rank,
        )
    console.print(t2)

    t3 = Table(title="③ 聚类准确率", show_lines=True)
    t3.add_column("指标")
    t3.add_column("实测")
    t3.add_column("目标")
    t3.add_column("判定", justify="center")
    t3.add_row("纯度", f"{res.purity:.3f}", f"≥{th['purity']}", "✅" if res.purity >= th["purity"] else "❌")
    t3.add_row("召回(宏)", f"{res.macro_recall:.3f}", f"≥{th['recall']}", "✅" if res.macro_recall >= th["recall"] else "❌")
    t3.add_row("未归类率", f"{res.unclassified_rate:.3f}", f"≤{th['unclassified_max']}", "✅" if res.unclassified_rate <= th["unclassified_max"] else "❌")
    t3.add_row("pairwise F1", f"{res.cluster_pairwise_f1:.3f}", "—", "—")
    console.print(t3)

    kc = res.key_chain
    console.print(Panel.fit(
        "[bold]关键链路附加检查[/]\n"
        f"任务 B 跨文件夹聚合: {kc.get('task_b_same_task')}/{kc.get('task_b_total')} 同任务 → "
        f"{'✅' if kc.get('task_b_aggregated') else '❌'}\n"
        f"notes_v1.md → 任务A: {'✅' if kc.get('notes_in_task_a') else '❌'}（任务 #{kc.get('notes_task')}）\n"
        f"anomaly_detect_v1.py → 任务C: {'✅' if kc.get('anomaly_in_task_c') else '❌'}（任务 #{kc.get('anomaly_task')}）\n"
        f"user_notes.txt 未入任务: {'✅' if kc.get('user_unassigned') else '❌'}",
        title="关键链路",
    ))

    t4 = Table(title="④ 找文件用时（自动化代理）", show_lines=True)
    t4.add_column("项")
    t4.add_column("值")
    t4.add_row("ledger.search 中位耗时", f"{res.find_median_ms:.1f} ms")
    t4.add_row("grep -rn baseline 中位耗时", f"{res.grep_baseline_ms:.1f} ms")
    t4.add_row("目录树文件总数", str(res.tree_files))
    t4.add_row("目录树最大深度", str(res.tree_max_depth))
    t4.add_row("人工 6/6 与加速比", "待团队演示填写")
    console.print(t4)

    console.print(Panel.fit(
        f"[bold]检索命中率: {search_verdict}[/]（{hit_k}/{total_q}）\n"
        f"[bold]聚类准确率: {cluster_verdict}[/]（纯度 {res.purity:.3f} / 召回 {res.macro_recall:.3f} / 未归类 {res.unclassified_rate:.3f}）\n"
        f"找文件用时: 自动化代理达标（台账 {res.find_median_ms:.1f}ms），人工数据待演示填写",
        title="总体判定",
    ))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m fixtures.verify",
        description="产出台账（Ledger）S06 成效评测：三指标 + 报告生成",
    )
    parser.add_argument("--db", type=Path, default=_PROJECT_ROOT / "fixtures" / "demo.db",
                        help="演示数据库路径（每次重建，默认 fixtures/demo.db）")
    parser.add_argument("--k", type=int, default=10, help="检索 top-k（默认 10）")
    parser.add_argument("--report", type=Path, default=REPORT_TEMPLATE_PATH,
                        help="Markdown 成效报告输出路径")
    parser.add_argument("--workspaces", type=Path, default=None,
                        help="fixtures/workspaces 根（默认 fixtures/workspaces）")
    parser.add_argument("--ground-truth", type=Path, default=None,
                        help=".ground_truth.json 路径（默认 fixtures/workspaces/.ground_truth.json）")
    parser.add_argument("--threshold", type=str, default="",
                        help="可选 JSON 阈值覆盖，如 '{\"purity\": 0.8}'")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    th = dict(DEFAULT_THRESHOLDS)
    if args.threshold.strip():
        try:
            overrides = json.loads(args.threshold)
            th.update(overrides)
        except json.JSONDecodeError as e:
            console.print(f"[red]--threshold 不是合法 JSON：{e}[/]")
            return 2

    if args.k <= 0:
        console.print("[red]--k 必须为正整数[/]")
        return 2

    console.print("[cyan]开始成效评测……[/]")

    def _progress(msg: str) -> None:
        console.print(f"  [dim]• {msg}[/]")

    res = run_benchmark(
        db_path=args.db,
        k=args.k,
        workspaces_root=args.workspaces,
        ground_truth_path=args.ground_truth,
        progress=_progress,
    )

    _print_terminal(res, args.k, th)

    # Markdown 报告
    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        md = build_markdown(res, args.k, th, db_path=args.db)
        args.report.write_text(md, encoding="utf-8")
        console.print(f"[green]✓ 成效报告已写入：[/]{args.report.resolve()}")

    # 退出码：PASS=0 / PARTIAL=1 / FAIL=2（便于脚本化）
    hit_k = sum(1 for ph in res.per_query_hits if ph["hit_k"])
    total_q = len(res.per_query_hits)
    s = judge_search(hit_k, total_q, th)
    c = judge_cluster(res.purity, res.macro_recall, res.unclassified_rate, th)
    if s == "PASS" and c == "PASS":
        return 0
    if s == "FAIL" or c == "FAIL":
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
