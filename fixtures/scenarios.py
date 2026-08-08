"""S05 夹具场景定义：3 任务 × 5 文件夹 × 18 文件（17 AI 产出 + 1 非产出）。

数据来源与落位规则以《codebuddy-调研prompts-2026-08-08.md》为唯一规格；
ground_truth 结构与查询/目标集以《样机成效定义与验收方案-2026-08-08.md》§2 为唯一规格。

可直接运行 ``python -m fixtures.scenarios`` 打印场景摘要（自测入口）。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

# ---------------------------------------------------------------------------
# 通用调用约定（与 prompts 文档 §1 保持一致）
# ---------------------------------------------------------------------------
MODEL = "deepseek-v4-flash"            # 用户指定模型，固定
PERMISSION_MODE = "bypassPermissions"  # 允许 agent 在模拟 workdir 内自由写文件
MAX_TURNS = 30                          # 限制回合数，防单轮耗时过长
DEFAULT_TIMEOUT_SECONDS = 600           # 单轮 CLI 默认超时

# 5 个模拟工作目录（workdir_a ~ workdir_e）
WORKDIRS: tuple[str, ...] = (
    "workdir_a",
    "workdir_b",
    "workdir_c",
    "workdir_d",
    "workdir_e",
)

# workdir_e 为混排目录：任务 A 中间件 + 任务 C 中间件 + 非产出 user_notes.txt
MIXED_DIR = "workdir_e"

# 非产出文件（脚本直写，非 agent 产出，用于验证"不硬凑"与 ai_likely 标记）
NON_OUTPUT_FILE = "workdir_e/user_notes.txt"


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ExpectedFile:
    """场景表中的一个预期产出文件（落位后的文件名与位置）。"""

    name: str          # 落位后的文件名（agent 产出会移动/重命名为该名）
    kind: str          # 类型：py / csv / md / xlsx
    stage: str         # 阶段：intermediate（中间版）/ final（最终版）
    target_dir: str    # 落位目录（相对 workspaces 根），支持跨目录
    note: str = ""     # 说明


@dataclass(frozen=True)
class Round:
    """一轮 codebuddy 调用：cwd = workdir，产出按 outputs 落位。"""

    scenario_id: str
    index: int                        # 1 起
    workdir: str                      # 该轮 cwd
    prompt: str                       # codebuddy -p 传入全文
    outputs: tuple[ExpectedFile, ...]
    add_dirs: tuple[str, ...] = ()    # --add-dir 关联目录（仅跨文件夹轮次需要）


@dataclass(frozen=True)
class Scenario:
    """一个任务目标（ground_truth 中的一个任务分组）。"""

    id: str
    goal: str
    dirs: tuple[str, ...]
    rounds: tuple[Round, ...]


@dataclass(frozen=True)
class DataSource:
    """预置数据源（生成前放入对应 workdir，非产出、不进入 ground_truth.tasks）。"""

    workdir: str
    relpath: str
    rows: int
    kind: str
    note: str = ""


# ---------------------------------------------------------------------------
# 便捷构造
# ---------------------------------------------------------------------------
def _ef(name: str, kind: str, stage: str, target_dir: str, note: str = "") -> ExpectedFile:
    return ExpectedFile(name=name, kind=kind, stage=stage, target_dir=target_dir, note=note)


def _rnd(
    scenario_id: str,
    index: int,
    workdir: str,
    prompt: str,
    outputs: tuple[ExpectedFile, ...],
    add_dirs: tuple[str, ...] = (),
) -> Round:
    return Round(
        scenario_id=scenario_id,
        index=index,
        workdir=workdir,
        prompt=prompt,
        outputs=outputs,
        add_dirs=add_dirs,
    )


# ---------------------------------------------------------------------------
# 3 个任务场景（prompt 全文与 prompts 文档 §3/§4/§5 完全一致）
# ---------------------------------------------------------------------------
SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        id="A",
        goal="抖音电商订单数据清洗与汇总",
        dirs=("workdir_a", "workdir_e"),
        rounds=(
            _rnd(
                "A", 1, "workdir_a",
                "看看 data/order_raw.csv 这个订单数据，写个脚本探索一下：有哪些字段、多少行、数据质量怎么样（缺失/重复）。"
                "输出字段说明、初步统计 CSV。文件名随意，请把产出文件保存到当前目录。",
                (
                    _ef("explore_a.py", "py", "intermediate", "workdir_a", "探索脚本"),
                    _ef("output_v1.csv", "csv", "intermediate", "workdir_a", "字段/质量初步统计"),
                    _ef("notes_v1.md", "md", "intermediate", "workdir_e", "探索笔记，跨目录落位"),
                ),
            ),
            _rnd(
                "A", 2, "workdir_a",
                "基于刚才的探索，对订单数据做清洗：去重、处理缺失值、统一日期和金额格式。"
                "输出清洗脚本和清洗后的数据，请把产出文件保存到当前目录。",
                (
                    _ef("clean_v2.py", "py", "intermediate", "workdir_a", "清洗脚本"),
                    _ef("output_v2.csv", "csv", "intermediate", "workdir_a", "清洗后数据"),
                ),
            ),
            _rnd(
                "A", 3, "workdir_a",
                "用清洗后的数据做汇总统计：订单量、GMV、类目分布。输出一个最终汇总表 xlsx，"
                "再写一份清洗说明文档，请把产出文件保存到当前目录。",
                (
                    _ef("output_v3.xlsx", "xlsx", "final", "workdir_a", "最终汇总表"),
                    _ef("final_report.md", "md", "final", "workdir_a", "清洗说明文档"),
                ),
            ),
        ),
    ),
    Scenario(
        id="B",
        goal="店铺销售周报分析",
        dirs=("workdir_b", "workdir_c"),
        rounds=(
            _rnd(
                "B", 1, "workdir_b",
                "做一份本周销售周报分析：按天、按商品透视销售额，算环比。输出透视表和基础数据，"
                "请把产出文件保存到当前目录。",
                (
                    _ef("sales_analysis_v1.py", "py", "intermediate", "workdir_b", "透视分析脚本"),
                    _ef("output_v1.xlsx", "xlsx", "intermediate", "workdir_b", "透视表/基础数据"),
                ),
            ),
            _rnd(
                "B", 2, "workdir_c",
                "写个预处理脚本，把销售明细标准化：统一日期格式、商品名归一化。"
                "输出标准化后的中间数据，后面分析要用，请把产出文件保存到当前目录。",
                (
                    _ef("prep_v1.py", "py", "intermediate", "workdir_c", "标准化脚本"),
                    _ef("output_v2.csv", "csv", "intermediate", "workdir_c", "标准化中间数据"),
                ),
                add_dirs=("workdir_b",),  # 数据源 sales_detail.csv 在 workdir_b
            ),
            _rnd(
                "B", 3, "workdir_b",
                "用标准化后的数据生成最终周报 md，和一份图表用的最终数据 xlsx，请把产出文件保存到当前目录。",
                (
                    _ef("weekly_report_v2.md", "md", "final", "workdir_b", "最终周报"),
                    _ef("final_chart_v3.xlsx", "xlsx", "final", "workdir_b", "图表最终数据"),
                ),
                add_dirs=("workdir_c",),  # 标准化中间数据在 workdir_c
            ),
        ),
    ),
    Scenario(
        id="C",
        goal="电商订单异常检测",
        dirs=("workdir_d", "workdir_e"),
        rounds=(
            _rnd(
                "C", 1, "workdir_d",
                "对订单流水做异常检测：金额偏离均值 3 倍、同账号高频下单。先跑一版规则检测，"
                "输出检测脚本和结果，请把产出文件保存到当前目录。",
                (
                    _ef("anomaly_detect_v1.py", "py", "intermediate", "workdir_e", "检测脚本，跨目录落位"),
                    _ef("output_v1.csv", "csv", "intermediate", "workdir_d", "规则检测结果"),
                ),
            ),
            _rnd(
                "C", 2, "workdir_d",
                "把异常检测结果整理成明细表 xlsx，写一份检测报告 md，说明发现的问题和结论，"
                "请把产出文件保存到当前目录。",
                (
                    _ef("anomaly_v2.xlsx", "xlsx", "final", "workdir_d", "异常明细表"),
                    _ef("report_v3.md", "md", "final", "workdir_d", "检测报告"),
                ),
            ),
        ),
    ),
)

SCENARIO_BY_ID: dict[str, Scenario] = {s.id: s for s in SCENARIOS}

# ---------------------------------------------------------------------------
# 预置数据源（prompts 文档 §2）
# ---------------------------------------------------------------------------
DATA_SOURCES: tuple[DataSource, ...] = (
    DataSource("workdir_a", "data/order_raw.csv", 2000, "orders", "任务 A 原始订单数据"),
    DataSource("workdir_b", "sales_detail.csv", 300, "sales", "任务 B 店铺销售明细"),
    DataSource("workdir_d", "order_flow.csv", 500, "flow", "任务 C 订单流水"),
)

# ---------------------------------------------------------------------------
# ground_truth.queries：10 条真实场景查询（成效定义 §1.2）
# ---------------------------------------------------------------------------
QUERIES: tuple[dict[str, str], ...] = (
    {"q": "上次抖音数据清洗结果", "target": "workdir_a/output_v3.xlsx",
     "note": "口语化自然语言 + 最终版"},
    {"q": "抖音 清洗 最终版", "target": "workdir_a/output_v3.xlsx",
     "note": "最终版优先（不得是中间产物 output_v2.csv）"},
    {"q": "清洗脚本", "target": "workdir_a/clean_v2.py",
     "note": "脚本类型命中"},
    {"q": "店铺销售 周报", "target": "workdir_b/weekly_report_v2.md",
     "note": "跨文件夹任务 B"},
    {"q": "销售 同比 环比 透视", "target": "workdir_b/output_v1.xlsx",
     "note": "半专业术语（output_v1.xlsx 或 final_chart_v3.xlsx 均可）"},
    {"q": "订单 异常 报告", "target": "workdir_d/report_v3.md",
     "note": "报告类型命中"},
    {"q": "异常检测 脚本", "target": "workdir_e/anomaly_detect_v1.py",
     "note": "混排目录 + 脚本"},
    {"q": "output_v3 是什么", "target": "workdir_a/output_v3.xlsx",
     "note": "摘要『看懂文件』能力"},
    {"q": "最终版", "target": "workdir_a/output_v3.xlsx",
     "note": "is_final 标记与排序：至少 2 个任务的最终版出现在 top-5"},
    {"q": "最近一周的产出", "target": "workdir_b/final_chart_v3.xlsx",
     "note": "时间维度排序：最新一份最终版应排第 1"},
)

# ---------------------------------------------------------------------------
# ground_truth.baseline_targets：6 个『找文件用时对比』目标（成效定义 §2.4）
# ---------------------------------------------------------------------------
BASELINE_TARGETS: tuple[dict[str, str], ...] = (
    {"id": "1", "desc": "任务 A 的最终汇总表 xlsx", "path": "workdir_a/output_v3.xlsx",
     "hard": "无语义命名"},
    {"id": "2", "desc": "任务 A 的字段说明 md", "path": "workdir_e/notes_v1.md",
     "hard": "混排目录"},
    {"id": "3", "desc": "任务 B 的最终周报 md", "path": "workdir_b/weekly_report_v2.md",
     "hard": "跨文件夹任务"},
    {"id": "4", "desc": "任务 B 的标准化中间数据 csv", "path": "workdir_c/output_v2.csv",
     "hard": "跨文件夹任务"},
    {"id": "5", "desc": "任务 C 的最终检测报告 md", "path": "workdir_d/report_v3.md",
     "hard": "无语义命名"},
    {"id": "6", "desc": "任务 C 的检测脚本 py", "path": "workdir_e/anomaly_detect_v1.py",
     "hard": "混排目录"},
)


# ---------------------------------------------------------------------------
# 派生统计
# ---------------------------------------------------------------------------
def all_rounds() -> list[Round]:
    """按场景顺序展平全部轮次。"""
    return [r for s in SCENARIOS for r in s.rounds]


def all_expected_files() -> list[ExpectedFile]:
    """展平全部预期产出（17 个 AI 产出）。"""
    return [f for r in all_rounds() for f in r.outputs]


def expected_file_count() -> int:
    """AI 产出文件数（不含 non_output）。"""
    return len(all_expected_files())


def total_file_count() -> int:
    """AI 产出 + 非产出 = 18。"""
    return expected_file_count() + 1


def files_per_dir() -> dict[str, int]:
    """每个 workdir 的预期产出文件数（AI 产出，不含预置数据源）。"""
    counts: dict[str, int] = {d: 0 for d in WORKDIRS}
    for f in all_expected_files():
        counts[f.target_dir] += 1
    return counts


def scenario_file_counts() -> dict[str, int]:
    """每个任务的文件数（含跨目录落位）。"""
    return {s.id: len([f for r in s.rounds for f in r.outputs]) for s in SCENARIOS}


# ---------------------------------------------------------------------------
# CLI 自测：python -m fixtures.scenarios
# ---------------------------------------------------------------------------
def main() -> None:
    """打印场景摘要（3 任务 / 5 目录 / 文件数统计），供 S05 自测与验收核对。"""
    print("=" * 72)
    print("产出台账（Ledger）样机模拟数据夹具 —— 场景定义摘要")
    print("=" * 72)
    print(f"模型约定        : {MODEL}（固定）/ permission={PERMISSION_MODE} / max-turns={MAX_TURNS}")
    print(f"工作目录        : {', '.join(WORKDIRS)}（共 {len(WORKDIRS)} 个）")
    print(f"AI 产出文件数   : {expected_file_count()}（+ 非产出 1 = 总计 {total_file_count()}）")
    print(f"预置数据源      : {len(DATA_SOURCES)} 个（order_raw 2000 行 / sales_detail 300 行 / order_flow 500 行）")
    print()
    print("--- 任务目标 ---")
    for s in SCENARIOS:
        finals = [f.name for r in s.rounds for f in r.outputs if f.stage == "final"]
        inter = [f.name for r in s.rounds for f in r.outputs if f.stage == "intermediate"]
        print(f"  [{s.id}] {s.goal}  (目录: {', '.join(s.dirs)})")
        print(f"       轮次: {len(s.rounds)} | 文件: {scenario_file_counts()[s.id]} 个"
              f"（中间 {len(inter)} / 最终 {len(finals)}）")
        for r in s.rounds:
            names = ", ".join(f"{f.target_dir}/{f.name}" for f in r.outputs)
            add = f"  --add-dir {', '.join(r.add_dirs)}" if r.add_dirs else ""
            print(f"       轮{r.index}: {r.workdir}{add}  →  {names}")
    print()
    print("--- 每目录产出分布（AI 产出） ---")
    per = files_per_dir()
    for d in WORKDIRS:
        marker = "  <-- 混排目录（任务A + 任务C + 非产出）" if d == MIXED_DIR else ""
        print(f"  {d}: {per[d]} 个{marker}")
    print()
    print(f"--- 查询集 ---  共 {len(QUERIES)} 条（写入 ground_truth.queries）")
    print(f"--- baseline 目标 ---  共 {len(BASELINE_TARGETS)} 个（写入 ground_truth.baseline_targets）")
    print(f"--- 非产出 ---  {NON_OUTPUT_FILE}")
    print()
    print(f"自检: 任务数={len(SCENARIOS)}（期望 3） 目录数={len(WORKDIRS)}（期望 5）"
          f" 文件数={total_file_count()}（期望 18）")


def ground_truth_static() -> dict:
    """返回 ground_truth 中与生成过程无关的静态部分（queries / baseline_targets）。"""
    return {
        "non_output": [NON_OUTPUT_FILE],
        "queries": [dict(q) for q in QUERIES],
        "baseline_targets": [dict(b) for b in BASELINE_TARGETS],
    }


if __name__ == "__main__":
    main()
