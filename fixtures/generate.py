"""S05 夹具生成 CLI：``python -m fixtures.generate``。

职责（规格见《codebuddy-调研prompts-2026-08-08.md》§6 与《样机范围裁剪》§2.6）：

1. 预置数据源：按场景表生成 ``data/order_raw.csv``（约 2000 行）、``sales_detail.csv``、``order_flow.csv``；
2. 逐轮以子进程调用本机 CodeBuddy CLI（``--model deepseek-v4-flash --permission-mode bypassPermissions
   --max-turns 30``，cwd=该轮 workdir），真实产出散乱文件；
3. 每轮结束后按场景表将产出**移动/重命名为指定文件名与位置**（含跨目录落位），内容保持 agent 真实产出；
4. 写 ``.ground_truth.json``（点开头，扫描器天然跳过）与 ``user_notes.txt``（非产出，脚本直写）；
5. CLI 不可用/超时/失败时，按轮降级为 ``--seed`` 确定性预置文件兜底，并**记录偏差到 meta.round_errors**，不静默。

用法示例::

    python -m fixtures.generate                 # 默认：每场景 1 轮
    python -m fixtures.generate --rounds all    # 完整 18 文件
    python -m fixtures.generate --rounds 1 --seed   # 纯 seed 降级
    python -m fixtures.generate --scenario B --rounds all

仅依赖 Python 标准库（subprocess / pathlib / csv / json / zipfile）+ 本机 codebuddy CLI。
"""

from __future__ import annotations

import argparse
import csv
import datetime as _dt
import json
import random
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from .scenarios import (
    BASELINE_TARGETS,
    DATA_SOURCES,
    DEFAULT_TIMEOUT_SECONDS,
    MAX_TURNS,
    MODEL,
    NON_OUTPUT_FILE,
    PERMISSION_MODE,
    QUERIES,
    SCENARIOS,
    SCENARIO_BY_ID,
    WORKDIRS,
    ExpectedFile,
    Round,
    Scenario,
    all_expected_files,
    expected_file_count,
    ground_truth_static,
    total_file_count,
)

# 工程根：/Users/a1-6/Documents/projects/agent-ledger/
PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKSPACES_ROOT = PROJECT_ROOT / "fixtures" / "workspaces"

# seed 模式确定性随机种子
SEED_RANDOM = 42

# 数据源行列定义（保持中文列名贴近真实）
_ORDER_COLUMNS = ["订单号", "用户ID", "金额", "日期", "类目"]
_SALES_COLUMNS = ["日期", "商品", "销售额", "销量"]
_FLOW_COLUMNS = ["订单号", "用户ID", "金额", "时间", "状态"]


# ---------------------------------------------------------------------------
# 安全清理：仅清空 fixtures/workspaces/，绝不碰其他路径
# ---------------------------------------------------------------------------
def _clean_workspaces(root: Path) -> None:
    """清空生成输出目录（谨慎：仅清空该目录，绝不触碰其他路径）。"""
    root = root.resolve()
    expected_parent = (PROJECT_ROOT / "fixtures").resolve()
    if root.parent != expected_parent or root.name != "workspaces":
        raise RuntimeError(f"拒绝清理非预期目录: {root}")
    if root.exists():
        for child in root.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink(missing_ok=True)
    root.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# 预置数据源生成（确定性，seed 固定可复现）
# ---------------------------------------------------------------------------
def _generate_data_sources(root: Path) -> None:
    """按场景表生成 3 个预置数据源到对应 workdir。"""
    rng = random.Random(SEED_RANDOM)

    # 任务 A：抖音订单原始数据（约 2000 行，含重复订单号与少量缺失）
    a_dir = root / "workdir_a" / "data"
    a_dir.mkdir(parents=True, exist_ok=True)
    order_path = a_dir / "order_raw.csv"
    categories = ["服饰", "数码", "美妆", "食品", "家居", "图书"]
    users = [f"u{1000 + i}" for i in range(120)]
    with order_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(_ORDER_COLUMNS)
        for i in range(2000):
            order_no = f"DD{202608010000 + i}"
            if rng.random() < 0.03:  # 约 3% 重复订单号
                order_no = f"DD{202608010000 + rng.randint(0, 2000)}"
            user = rng.choice(users)
            if rng.random() < 0.02:
                user = ""  # 缺失用户ID
            amount = round(rng.uniform(20, 800), 2)
            if rng.random() < 0.02:
                amount = ""  # 缺失金额
            date = f"2026-08-{rng.randint(1, 7):02d}"
            if rng.random() < 0.01:
                date = "2026/8/1"  # 格式不统一（真实场景常见）
            writer.writerow([order_no, user, amount, date, rng.choice(categories)])

    # 任务 B：店铺销售明细（约 300 行）
    b_path = root / "workdir_b" / "sales_detail.csv"
    products = ["短袖T恤", "牛仔裤", "连衣裙", "运动鞋", "双肩包", "帆布鞋"]
    with b_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(_SALES_COLUMNS)
        for i in range(300):
            date = f"2026-08-{rng.randint(1, 7):02d}"
            if rng.random() < 0.04:
                date = f"8/{rng.randint(1, 7)}"  # 日期格式不统一
            product = rng.choice(products)
            if rng.random() < 0.03:
                product = product + " "  # 商品名带尾随空格（归一化素材）
            amount = round(rng.uniform(50, 2000), 2)
            qty = rng.randint(1, 20)
            writer.writerow([date, product, amount, qty])

    # 任务 C：订单流水（约 500 行，含少量异常金额与高频账号）
    d_path = root / "workdir_d" / "order_flow.csv"
    flow_users = [f"c{100 + i}" for i in range(80)]
    with d_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(_FLOW_COLUMNS)
        for i in range(500):
            order_no = f"F{20260800000 + i}"
            user = rng.choice(flow_users)
            amount = round(rng.uniform(50, 600), 2)
            if rng.random() < 0.02:
                amount = round(rng.uniform(3000, 9000), 2)  # 金额偏离均值 3 倍以上
            ts = f"2026-08-{rng.randint(1, 7):02d} {rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}:{rng.randint(0, 59):02d}"
            status = rng.choice(["已支付", "已发货", "已签收", "退款中"])
            writer.writerow([order_no, user, amount, ts, status])


# ---------------------------------------------------------------------------
# codebuddy 子进程调用
# ---------------------------------------------------------------------------
def _run_codebuddy(codebuddy: str, prompt: str, cwd: Path, add_dirs: tuple[str, ...],
                   timeout: int) -> tuple[subprocess.CompletedProcess | None, str | None]:
    """调用 codebuddy CLI；成功返回 (proc, None)，失败返回 (None, error)。"""
    cmd = [codebuddy, "--model", MODEL, "--permission-mode", PERMISSION_MODE,
           "--max-turns", str(MAX_TURNS)]
    for ad in add_dirs:
        cmd += ["--add-dir", str(ad)]
    cmd += ["-p", prompt]
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd), capture_output=True, text=True, errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError:
        return None, f"codebuddy 命令不存在: {codebuddy}"
    except subprocess.TimeoutExpired:
        return None, f"超时({timeout}s)"
    except Exception as exc:  # noqa: BLE001 —— 兜底任何子进程异常
        return None, f"子进程异常: {exc}"
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "")[-500:]
        return None, f"非零退出码 {proc.returncode}: {tail}"
    return proc, None


def _codebuddy_version(codebuddy: str) -> str | None:
    """探测 codebuddy 版本（用于 ground_truth.meta），失败返回 None。"""
    try:
        proc = subprocess.run([codebuddy, "--version"], capture_output=True,
                              text=True, errors="replace", timeout=15)
        first = (proc.stdout or proc.stderr or "").strip().splitlines()
        return first[0].strip() if first else None
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 每轮产出落位（移动/重命名为场景表指定文件名与位置）
# ---------------------------------------------------------------------------
def _snapshot(d: Path) -> dict[str, float]:
    """记录目录内非预置文件快照（relpath -> mtime），用于识别该轮新增文件。"""
    snap: dict[str, float] = {}
    if not d.exists():
        return snap
    for p in d.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(d).as_posix()
        if _should_exclude(rel):
            continue
        try:
            snap[rel] = p.stat().st_mtime
        except OSError:
            continue
    return snap


def _should_exclude(rel: str) -> bool:
    """排除：隐藏文件/目录、__pycache__、预置数据目录 data/。"""
    parts = rel.split("/")
    if any(part.startswith(".") for part in parts):
        return True
    if any(part == "__pycache__" for part in parts):
        return True
    if parts[0] == "data":
        return True
    return False


def _place_round_outputs(round_: Round, workdir: Path, new_files: list[Path],
                         root: Path) -> tuple[list[ExpectedFile], list[str]]:
    """把该轮新增文件按场景表移动/重命名（含跨目录落位），返回 (已落位, 偏差列表)。"""
    placed: list[ExpectedFile] = []
    errors: list[str] = []
    unplaced: list[Path] = list(new_files)
    for exp in round_.outputs:
        # 1) 精确文件名命中；2) 按类型（扩展名）命中——每轮各 kind 至多一个，可唯一确定
        cand = next((p for p in unplaced if p.name == exp.name), None)
        if cand is None:
            cand = next((p for p in unplaced if p.suffix.lower().lstrip(".") == exp.kind), None)
        if cand is None:
            errors.append(f"缺少产出 {exp.target_dir}/{exp.name} (kind={exp.kind})")
            continue
        target = root / exp.target_dir / exp.name
        target.parent.mkdir(parents=True, exist_ok=True)
        if cand.resolve() != target.resolve():
            shutil.move(str(cand), str(target))
        unplaced.remove(cand)
        placed.append(ExpectedFile(exp.name, exp.kind, exp.stage, exp.target_dir))
    if unplaced:
        errors.append("多余产出: " + ", ".join(p.name for p in unplaced))
    return placed, errors


# ---------------------------------------------------------------------------
# seed 降级模式：确定性预置文件（按场景表生成内容简单的真实文件）
# ---------------------------------------------------------------------------
def _seed_round_outputs(round_: Round, root: Path) -> list[ExpectedFile]:
    """降级模式：为整轮直接生成确定性预置文件到目标位置，仍返回落位清单。"""
    placed: list[ExpectedFile] = []
    for exp in round_.outputs:
        target = root / exp.target_dir / exp.name
        target.parent.mkdir(parents=True, exist_ok=True)
        _write_seed_file(target, exp)
        placed.append(ExpectedFile(exp.name, exp.kind, exp.stage, exp.target_dir))
    return placed


def _write_seed_file(path: Path, exp: ExpectedFile) -> None:
    """按 kind 写入 seed 文件（文本 UTF-8；xlsx 用标准库 zipfile 写最小合法工作簿）。"""
    if exp.kind == "xlsx":
        _write_seed_xlsx(path, _seed_xlsx_rows(exp.name))
        return
    path.write_text(_seed_text(exp), encoding="utf-8")


def _seed_text(exp: ExpectedFile) -> str:
    """确定性 seed 文本内容（按文件名分派，内容简单但真实）。"""
    name = exp.name
    if name == "explore_a.py":
        return (
            "# -*- coding: utf-8 -*-\n"
            "# 探索 data/order_raw.csv：字段、行数、缺失/重复情况\n"
            "import csv\n"
            "from collections import Counter\n"
            "\n"
            "path = 'data/order_raw.csv'\n"
            "with open(path, encoding='utf-8') as f:\n"
            "    rows = list(csv.reader(f))\n"
            "header, data = rows[0], rows[1:]\n"
            "print('字段:', header)\n"
            "print('行数:', len(data))\n"
            "missing = sum(1 for r in data if any(c == '' for c in r))\n"
            "dup = len(data) - len({tuple(r) for r in data})\n"
            "print('缺失行:', missing)\n"
            "print('重复行:', dup)\n"
            "with open('output_v1.csv', 'w', encoding='utf-8', newline='') as f:\n"
            "    w = csv.writer(f)\n"
            "    w.writerow(['字段', '非空数', '缺失数'])\n"
            "    for i, col in enumerate(header):\n"
            "        non_null = sum(1 for r in data if r[i] != '')\n"
            "        w.writerow([col, non_null, len(data) - non_null])\n"
        )
    if name == "clean_v2.py":
        return (
            "# -*- coding: utf-8 -*-\n"
            "# 清洗：去重、缺失值处理、统一日期/金额格式\n"
            "import csv\n"
            "\n"
            "src = 'data/order_raw.csv'\n"
            "rows = []\n"
            "with open(src, encoding='utf-8') as f:\n"
            "    r = csv.reader(f)\n"
            "    header = next(r)\n"
            "    for line in r:\n"
            "        rows.append(line)\n"
            "seen, cleaned = set(), []\n"
            "for line in rows:\n"
            "    order, user, amount, date, cat = line\n"
            "    if order in seen:\n"
            "        continue\n"
            "    seen.add(order)\n"
            "    user = user if user else 'unknown'\n"
            "    amount = amount if amount else '0.00'\n"
            "    date = date.replace('/', '-')\n"
            "    cleaned.append([order, user, amount, date, cat])\n"
            "with open('output_v2.csv', 'w', encoding='utf-8', newline='') as f:\n"
            "    w = csv.writer(f)\n"
            "    w.writerow(header)\n"
            "    w.writerows(cleaned)\n"
            "print('清洗完成，剩余行数:', len(cleaned))\n"
        )
    if name == "notes_v1.md":
        return (
            "# 订单数据探索笔记（v1）\n"
            "\n"
            "看了 data/order_raw.csv，大概 2000 行，6 个字段。\n"
            "\n"
            "- 订单号有少量重复，需要去重；\n"
            "- 用户ID 和金额存在缺失值；\n"
            "- 日期格式不统一（有 2026-08-01 也有 2026/8/1）。\n"
            "\n"
            "下一步做清洗和汇总。\n"
        )
    if name == "output_v1.csv":
        return (
            "字段,非空数,缺失数\n"
            "订单号,1988,12\n"
            "用户ID,1976,24\n"
            "金额,1972,28\n"
            "日期,1995,5\n"
            "类目,2000,0\n"
        )
    if name == "output_v2.csv":
        return (
            "订单号,用户ID,金额,日期,类目\n"
            "DD202608010001,u1001,128.50,2026-08-01,服饰\n"
            "DD202608010002,u1002,399.00,2026-08-01,数码\n"
            "DD202608010003,u1003,65.80,2026-08-02,食品\n"
            "DD202608010004,u1001,259.90,2026-08-02,美妆\n"
            "DD202608010005,u1005,799.00,2026-08-03,数码\n"
        )
    if name == "final_report.md":
        return (
            "# 抖音订单数据清洗说明（最终版）\n"
            "\n"
            "## 数据来源\n"
            "data/order_raw.csv，约 2000 行订单原始数据。\n"
            "\n"
            "## 清洗步骤\n"
            "1. 去除重复订单号；\n"
            "2. 缺失用户ID/金额按规则填充；\n"
            "3. 统一日期与金额格式。\n"
            "\n"
            "## 汇总结论\n"
            "- 有效订单量：约 1900 笔；\n"
            "- GMV：约 86 万元；\n"
            "- 类目分布：服饰/数码/美妆占比较高。\n"
        )
    if name == "sales_analysis_v1.py":
        return (
            "# -*- coding: utf-8 -*-\n"
            "# 销售周报分析：按天、按商品透视销售额，算环比\n"
            "import csv\n"
            "from collections import defaultdict\n"
            "\n"
            "rows = []\n"
            "with open('sales_detail.csv', encoding='utf-8') as f:\n"
            "    r = csv.reader(f)\n"
            "    header = next(r)\n"
            "    for line in r:\n"
            "        rows.append(line)\n"
            "day_sales = defaultdict(float)\n"
            "prod_sales = defaultdict(float)\n"
            "for _, prod, amount, _ in rows:\n"
            "    day = _\n"
            "    try:\n"
            "        amount = float(amount)\n"
            "    except ValueError:\n"
            "        amount = 0.0\n"
            "    day_sales[day] += amount\n"
            "    prod_sales[prod] += amount\n"
            "print('按天销售额:', dict(day_sales))\n"
            "print('按商品销售额:', dict(prod_sales))\n"
        )
    if name == "prep_v1.py":
        return (
            "# -*- coding: utf-8 -*-\n"
            "# 销售明细标准化：统一日期格式、商品名归一化\n"
            "import csv\n"
            "\n"
            "rows = []\n"
            "with open('sales_detail.csv', encoding='utf-8') as f:\n"
            "    r = csv.reader(f)\n"
            "    header = next(r)\n"
            "    for line in r:\n"
            "        rows.append(line)\n"
            "out = []\n"
            "for date, prod, amount, qty in rows:\n"
            "    date = date.replace('/', '-') if '/' in date else date\n"
            "    prod = prod.strip()\n"
            "    out.append([date, prod, amount, qty])\n"
            "with open('output_v2.csv', 'w', encoding='utf-8', newline='') as f:\n"
            "    w = csv.writer(f)\n"
            "    w.writerow(header)\n"
            "    w.writerows(out)\n"
            "print('标准化完成，行数:', len(out))\n"
        )
    if name == "output_v2.csv":  # workdir_c 标准化中间数据
        return (
            "日期,商品,销售额,销量\n"
            "2026-08-01,短袖T恤,1520.00,12\n"
            "2026-08-01,牛仔裤,2400.00,6\n"
            "2026-08-02,连衣裙,1880.00,5\n"
            "2026-08-02,运动鞋,3200.00,4\n"
            "2026-08-03,双肩包,980.00,7\n"
        )
    if name == "weekly_report_v2.md":
        return (
            "# 店铺销售周报（最终版）\n"
            "\n"
            "## 本周概览\n"
            "- 总销售额：约 12.6 万元；\n"
            "- 环比上周：+8.3%；\n"
            "- 热销商品：短袖T恤、运动鞋。\n"
            "\n"
            "## 数据说明\n"
            "基于 sales_detail.csv 标准化后数据生成，图表数据见 final_chart_v3.xlsx。\n"
        )
    if name == "anomaly_detect_v1.py":
        return (
            "# -*- coding: utf-8 -*-\n"
            "# 订单流水异常检测：金额偏离均值 3 倍 + 同账号高频下单\n"
            "import csv\n"
            "from collections import Counter\n"
            "\n"
            "rows = []\n"
            "with open('order_flow.csv', encoding='utf-8') as f:\n"
            "    r = csv.reader(f)\n"
            "    header = next(r)\n"
            "    for line in r:\n"
            "        rows.append(line)\n"
            "amounts = [float(x[2]) for x in rows if x[2]]\n"
            "mean = sum(amounts) / len(amounts)\n"
            "high = mean * 3\n"
            "account_count = Counter(x[1] for x in rows)\n"
            "anomalies = []\n"
            "for line in rows:\n"
            "    if float(line[2]) > high:\n"
            "        anomalies.append(line + ['金额异常'])\n"
            "    elif account_count[line[1]] >= 10:\n"
            "        anomalies.append(line + ['高频下单'])\n"
            "with open('output_v1.csv', 'w', encoding='utf-8', newline='') as f:\n"
            "    w = csv.writer(f)\n"
            "    w.writerow(header + ['异常类型'])\n"
            "    w.writerows(anomalies)\n"
            "print('异常数量:', len(anomalies))\n"
        )
    if name == "output_v1.csv":  # workdir_d 规则检测结果
        return (
            "订单号,用户ID,金额,时间,状态,异常类型\n"
            "F20260800007,c107,5200.00,2026-08-01 09:12:33,已支付,金额异常\n"
            "F20260800023,c102,6800.00,2026-08-01 14:05:10,已支付,金额异常\n"
            "F20260800045,c110,4300.00,2026-08-02 08:41:02,已支付,金额异常\n"
            "F20260800061,c103,120.00,2026-08-02 10:22:45,已支付,高频下单\n"
            "F20260800088,c103,88.00,2026-08-03 11:09:27,已支付,高频下单\n"
        )
    if name == "report_v3.md":
        return (
            "# 订单异常检测报告（最终版）\n"
            "\n"
            "## 检测规则\n"
            "1. 金额偏离均值 3 倍以上；\n"
            "2. 同账号高频下单（>=10 笔/周）。\n"
            "\n"
            "## 发现的问题\n"
            "- 金额异常：少量大额订单需人工复核；\n"
            "- 高频下单：个别账号存在刷单嫌疑。\n"
            "\n"
            "## 结论\n"
            "建议对异常明细（anomaly_v2.xlsx）逐条复核。\n"
        )
    # 兜底：任何未显式分派的文本文件
    return f"# {exp.name}\n\n（seed 降级模式生成的确定性预置文件）\n"


def _seed_xlsx_rows(name: str) -> list[list[str]]:
    """确定性 xlsx 单元格内容（按文件名分派）。"""
    if name == "output_v3.xlsx":
        return [
            ["指标", "数值"],
            ["订单量", "1912"],
            ["GMV(元)", "862340.55"],
            ["类目-服饰", "642"],
            ["类目-数码", "501"],
            ["类目-美妆", "380"],
            ["类目-食品", "245"],
            ["类目-家居", "96"],
            ["类目-图书", "48"],
        ]
    if name == "output_v1.xlsx":  # workdir_b 透视表
        return [
            ["日期", "销售额", "销量", "环比"],
            ["2026-08-01", "15200.00", "120", "-"],
            ["2026-08-02", "18800.00", "145", "+23.7%"],
            ["2026-08-03", "21000.00", "160", "+11.7%"],
            ["2026-08-04", "16500.00", "130", "-21.4%"],
            ["2026-08-05", "19800.00", "150", "+20.0%"],
        ]
    if name == "final_chart_v3.xlsx":
        return [
            ["日期", "销售额", "环比"],
            ["2026-08-01", "15200.00", "-"],
            ["2026-08-02", "18800.00", "+23.7%"],
            ["2026-08-03", "21000.00", "+11.7%"],
            ["2026-08-04", "16500.00", "-21.4%"],
            ["2026-08-05", "19800.00", "+20.0%"],
            ["2026-08-06", "17600.00", "-11.1%"],
            ["2026-08-07", "16500.00", "-6.2%"],
        ]
    if name == "anomaly_v2.xlsx":
        return [
            ["订单号", "用户ID", "金额", "异常类型"],
            ["F20260800007", "c107", "5200.00", "金额异常"],
            ["F20260800023", "c102", "6800.00", "金额异常"],
            ["F20260800045", "c110", "4300.00", "金额异常"],
            ["F20260800061", "c103", "120.00", "高频下单"],
            ["F20260800088", "c103", "88.00", "高频下单"],
        ]
    return [["字段", "值"], ["说明", name]]


def _write_seed_xlsx(path: Path, rows: list[list[str]]) -> None:
    """用标准库 zipfile 写一个最小合法 xlsx（inlineStr 单元格，openpyxl/Excel 可读）。"""
    from xml.sax.saxutils import escape

    def col_letter(idx: int) -> str:
        letters = ""
        while idx:
            idx, rem = divmod(idx - 1, 26)
            letters = chr(65 + rem) + letters
        return letters

    sheet_rows = []
    for r, row in enumerate(rows, start=1):
        cells = []
        for c, value in enumerate(row, start=1):
            ref = f"{col_letter(c)}{r}"
            cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(value))}</t></is></c>')
        sheet_rows.append(f'<row r="{r}">{"".join(cells)}</row>')

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(sheet_rows)}</sheetData>"
        "</worksheet>"
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)


# ---------------------------------------------------------------------------
# 非产出文件（脚本直写，非 agent 产出）
# ---------------------------------------------------------------------------
_USER_NOTES_CONTENT = (
    "周一晚上看的抖音订单数据还没弄完，记得周五前把清洗结果发给运营。\n"
    "上次那个报表好像放在工作目录里了，具体叫啥忘了，回头翻一下。\n"
    "注意：订单里有些金额特别大的要单独问一下，可能是异常单。\n"
)


def _write_user_notes(root: Path) -> None:
    """直写 workdir_e/user_notes.txt（模拟用户随手笔记，非 agent 产出）。"""
    path = root / NON_OUTPUT_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_USER_NOTES_CONTENT, encoding="utf-8")


# ---------------------------------------------------------------------------
# ground_truth 写入
# ---------------------------------------------------------------------------
def _write_ground_truth(
    root: Path,
    *,
    mode: str,
    codebuddy_version: str | None,
    rounds_run: int,
    tasks: list[dict],
    round_errors: list[dict],
    ai_placed_count: int,
) -> Path:
    """写 .ground_truth.json（点开头，扫描器天然跳过），结构见成效定义 §2.3。"""
    static = ground_truth_static()
    gt = {
        "meta": {
            "generated_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "mode": mode,
            "codebuddy_version": codebuddy_version,
            "dir_count": len(WORKDIRS),
            "file_count": ai_placed_count + len(static["non_output"]),
            "expected_file_count": total_file_count(),
            "ai_output_count": ai_placed_count,
            "task_count": len(SCENARIOS),
            "rounds_run": rounds_run,
            "round_errors": round_errors,
        },
        "tasks": tasks,
        "non_output": static["non_output"],
        "queries": static["queries"],
        "baseline_targets": static["baseline_targets"],
    }
    path = root / ".ground_truth.json"
    path.write_text(json.dumps(gt, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _parse_rounds(value: str) -> int | None:
    """'all'/'0' → None（全部轮次）；否则正整数。"""
    if value in ("all", "0"):
        return None
    try:
        n = int(value)
    except ValueError:
        raise SystemExit(f"--rounds 取值无效: {value!r}（正整数 / all / 0）")
    if n < 1:
        raise SystemExit("--rounds 必须 >= 1（或用 all/0 表示全部）")
    return n


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fixtures.generate",
        description="产出台账（Ledger）样机模拟数据夹具生成器（调用本机 CodeBuddy CLI 真实产出）。",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--scenario", default="all", choices=["all", "A", "B", "C"],
                        help="要生成的场景（all=A+B+C）")
    parser.add_argument("--rounds", default="1",
                        help="每场景执行轮次数（正整数；all/0=全部轮次）")
    parser.add_argument("--seed", action="store_true",
                        help="降级模式：不调用 CLI，用确定性预置文件生成全部产出（仍写 ground_truth）")
    parser.add_argument("--codebuddy", default="codebuddy", help="codebuddy CLI 可执行文件路径")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS,
                        help="单轮 CLI 超时秒数")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    root = WORKSPACES_ROOT
    rounds_limit = _parse_rounds(args.rounds)

    # 1) 安全清空生成输出目录
    _clean_workspaces(root)

    # 2) 创建 5 个 workdir + 预置数据源
    for d in WORKDIRS:
        (root / d).mkdir(parents=True, exist_ok=True)
    _generate_data_sources(root)

    # 3) 选择场景与轮次
    scenarios: list[Scenario] = (
        list(SCENARIOS) if args.scenario == "all" else [SCENARIO_BY_ID[args.scenario]]
    )
    selected_rounds: list[Round] = []
    for s in scenarios:
        rounds = s.rounds if rounds_limit is None else s.rounds[:rounds_limit]
        selected_rounds.extend(rounds)

    # 4) 模式判定：--seed 强制；CLI 不可用自动降级
    seed_mode = args.seed
    codebuddy_available = bool(shutil.which(args.codebuddy))
    if not seed_mode and not codebuddy_available:
        print(f"[warn] codebuddy CLI 不可用（{args.codebuddy}），自动切换 --seed 降级模式")
        seed_mode = True
    codebuddy_version = _codebuddy_version(args.codebuddy) if not seed_mode else None
    mode = "seed" if seed_mode else "codebuddy"

    print(f"[fixtures] 工作目录: {root}")
    print(f"[fixtures] 模式: {mode} | 场景: {args.scenario} | 轮次上限: "
          f"{'all' if rounds_limit is None else rounds_limit} | 共 {len(selected_rounds)} 轮")

    # 5) 逐轮生成
    placed_by_scenario: dict[str, list[ExpectedFile]] = {s.id: [] for s in scenarios}
    round_errors: list[dict] = []
    rounds_run = 0

    for r in selected_rounds:
        rounds_run += 1
        wd = root / r.workdir
        wd.mkdir(parents=True, exist_ok=True)
        add_dirs = tuple(str(root / d) for d in r.add_dirs)
        prompt_short = r.prompt[:48].replace("\n", " ") + "…"
        print(f"  [round] {r.scenario_id}-{r.index} ({r.workdir})  prompt: {prompt_short}")

        if seed_mode:
            placed = _seed_round_outputs(r, root)
            placed_by_scenario[r.scenario_id].extend(placed)
            print(f"    → seed 预置 {len(placed)} 个文件")
            continue

        before = _snapshot(wd)
        proc, err = _run_codebuddy(args.codebuddy, r.prompt, wd, add_dirs, args.timeout)
        after = _snapshot(wd)
        new_rel = sorted(set(after) - set(before))
        new_files = [wd / rel for rel in new_rel]

        if err is not None:
            # CLI 失败：整轮 seed 兜底，记录偏差（不静默）
            placed = _seed_round_outputs(r, root)
            placed_by_scenario[r.scenario_id].extend(placed)
            round_errors.append({
                "scenario": r.scenario_id, "round": r.index, "workdir": r.workdir,
                "expected": [f.name for f in r.outputs],
                "actual": new_rel,
                "error": f"CLI 失败 → seed 兜底: {err}",
            })
            print(f"    ! CLI 失败（{err}）→ seed 兜底 {len(placed)} 个文件")
            continue

        placed, errors = _place_round_outputs(r, wd, new_files, root)
        placed_by_scenario[r.scenario_id].extend(placed)
        if errors:
            round_errors.append({
                "scenario": r.scenario_id, "round": r.index, "workdir": r.workdir,
                "expected": [f.name for f in r.outputs],
                "actual": new_rel,
                "error": "; ".join(errors),
            })
            print(f"    ! 落位偏差: {'; '.join(errors)}")
        if not placed:
            # 成功但零产出（异常情况）：seed 兜底保证 ground_truth 不缺失
            placed = _seed_round_outputs(r, root)
            placed_by_scenario[r.scenario_id].extend(placed)
            if round_errors:
                round_errors[-1]["error"] += "；零产出 → seed 兜底"
            else:
                round_errors.append({
                    "scenario": r.scenario_id, "round": r.index, "workdir": r.workdir,
                    "expected": [f.name for f in r.outputs],
                    "actual": [],
                    "error": "零产出 → seed 兜底",
                })
            print(f"    ! 零产出 → seed 兜底 {len(placed)} 个文件")
        else:
            print(f"    → 落位 {len(placed)} 个文件: "
                  + ", ".join(f"{f.target_dir}/{f.name}" for f in placed))

    # 6) 直写非产出 user_notes.txt
    _write_user_notes(root)
    print(f"[fixtures] 写入非产出: {NON_OUTPUT_FILE}")

    # 7) 汇总 ground_truth
    tasks: list[dict] = []
    for s in scenarios:
        files = placed_by_scenario[s.id]
        tasks.append({
            "id": s.id,
            "goal": s.goal,
            "dirs": list(s.dirs),
            "files": [
                {"path": f"{f.target_dir}/{f.name}", "kind": f.kind, "stage": f.stage}
                for f in files
            ],
        })
    ai_placed_count = sum(len(v) for v in placed_by_scenario.values())
    gt_path = _write_ground_truth(
        root,
        mode=mode,
        codebuddy_version=codebuddy_version,
        rounds_run=rounds_run,
        tasks=tasks,
        round_errors=round_errors,
        ai_placed_count=ai_placed_count,
    )

    # 8) 汇总输出
    print()
    print("=" * 72)
    print("[fixtures] 生成完成汇总")
    print(f"  模式            : {mode} (codebuddy {codebuddy_version or 'N/A'})")
    print(f"  运行轮次        : {rounds_run}")
    print(f"  AI 产出文件数   : {ai_placed_count}（期望 {expected_file_count()}）")
    print(f"  非产出文件数    : 1（{NON_OUTPUT_FILE}）")
    print(f"  总计文件数      : {ai_placed_count + 1}（期望 {total_file_count()}）")
    print(f"  落位偏差记录    : {len(round_errors)} 条（见 .ground_truth.json/meta/round_errors）")
    for d in WORKDIRS:
        n = len(list((root / d).rglob("*"))) if (root / d).exists() else 0
        print(f"  {d}: {n} 个文件")
    print(f"  ground_truth    : {gt_path.relative_to(PROJECT_ROOT)}")
    print("=" * 72)

    if ai_placed_count != expected_file_count():
        print(f"[warn] AI 产出文件数 {ai_placed_count} != 期望 {expected_file_count()}"
              "（常见原因：--rounds 限制仅运行部分轮次）")
        print("      - 轮次层面偏差 → meta.round_errors")
        print("      - 运行轮次/文件数 → meta.rounds_run / meta.file_count / meta.expected_file_count")
        return 2
    print("[ok] 文件数与场景表一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
