# fixtures —— 产出台账（Ledger）样机模拟数据夹具

本目录是样机**穿刺验证的数据源生成器**：调用本机 CodeBuddy CLI 以真实 agent 方式
产出散乱文件（无语义命名、中间产物+最终版混排、跨文件夹），供
「登记 → 扫描 → 聚类 → 检索 → 展示 → 归档」主链路验收。

- **场景定义**：`scenarios.py`（3 任务 × 5 文件夹 × 17 个 AI 产出 + 1 个非产出 = 18 文件）
- **生成器**：`generate.py`（`python -m fixtures.generate`）
- **生成输出**：`workspaces/`（已被 .gitignore 忽略，不入库）

## 一、环境前置

| 项 | 要求 |
|----|------|
| codebuddy CLI | 已安装且 `codebuddy --version` = 2.133.1（模型固定 `deepseek-v4-flash`） |
| Python | 3.11+（推荐托管环境 `~/.workbuddy/binaries/python/versions/3.13.12/bin/python3`） |
| 依赖 | **无新增**——仅标准库 `subprocess/pathlib/csv/json/zipfile` + codebuddy CLI |

```bash
codebuddy --version        # 确认 CLI 可用
python3 --version          # 确认 Python
```

## 二、生成

```bash
cd /Users/a1-6/Documents/projects/agent-ledger

# 快速冒烟：每场景 1 轮（3 轮真实 codebuddy 调用）
python -m fixtures.generate --rounds 1

# 完整验收：全部轮次（17 个 AI 产出 + 1 个非产出 = 18 文件）
python -m fixtures.generate --rounds all

# 只看任务 B（跨文件夹主验证）
python -m fixtures.generate --scenario B --rounds all

# 纯降级模式（CLI 不可用/演示前预演）：确定性预置文件，仍写 ground_truth
python -m fixtures.generate --seed --rounds all
```

参数：`--scenario all|A|B|C`、`--rounds N|all|0`、`--seed`、`--codebuddy PATH`、`--timeout 秒`（默认 600）。

**生成流程**（对每个 workdir 逐轮）：
1. 安全清空 `fixtures/workspaces/`（仅清空该目录，绝不碰其他路径）；
2. 创建 `workdir_a ~ workdir_e`，预置数据源：
   `workdir_a/data/order_raw.csv`（约 2000 行订单）、`workdir_b/sales_detail.csv`（销售明细）、
   `workdir_d/order_flow.csv`（订单流水）；
3. 逐轮以 `codebuddy --model deepseek-v4-flash --permission-mode bypassPermissions --max-turns 30 --add-dir <关联目录> -p "<prompt>"` 真实生成，cwd=该轮 workdir；
4. 每轮结束后把 agent 产出**移动/重命名为场景表指定文件名与位置**（内容保持真实产出，跨目录落位如 `notes_v1.md → workdir_e`）；
5. 直写非产出 `workdir_e/user_notes.txt`；写 `.ground_truth.json`（点开头，扫描器天然跳过）。

**偏差不静默**：某轮产出数与场景表不符时（CLI 失败/超时/零产出/多余文件），整轮或部分
落位偏差记录到 `.ground_truth.json → meta.round_errors`；CLI 失败/零产出的轮次自动
以 `--seed` 确定性预置文件兜底，保证 ground_truth 不缺失。

## 三、验收（S06 依赖）

1. 生成后先核对：`python -m fixtures.scenarios` 打印场景摘要（3 任务/5 目录/文件数统计）。
2. 完整生成后检查 `.ground_truth.json`：
   - `meta.file_count == 18`（17 AI 产出 + 1 非产出）、`meta.task_count == 3`、`dir_count == 5`；
   - `tasks` 3 个（A/B/C），每文件含 `path/kind/stage`（intermediate/final）；
   - `non_output == ["workdir_e/user_notes.txt"]`；
   - `queries` 10 条、`baseline_targets` 6 个；
   - `meta.round_errors` 为空（或记录偏差供评估）。
3. S06 的 `verify.py` 读此文件计算三指标（检索命中率 / 聚类纯度-召回-未归类率 / 找文件用时对比）。

> **注意（写给 S06）**：`--rounds 1` 等部分生成时，`queries/baseline_targets` 仍是完整
> 静态集，但部分 target 对应的文件不存在。`verify.py` 应只对
> 「target 存在于 `tasks[].files`」的 query/baseline 计分，并在报告中注明跳过项。

## 四、真机复跑（从零到验收）

```bash
cd /Users/a1-6/Documents/projects/agent-ledger

# 1) 生成完整夹具（真实 codebuddy 产出）
python -m fixtures.generate --rounds all

# 2) 初始化演示库并登记目录
python -m ledger init --db fixtures/demo.db        # 依 S01/S04 CLI 为准
python -m ledger add fixtures/workspaces --db fixtures/demo.db
python -m ledger scan --db fixtures/demo.db

# 3) S06 成效评测（实现后）
python -m fixtures.verify --db fixtures/demo.db --report docs/demo-report.md
```

> 若 codebuddy 未安装或超时：用 `--seed` 生成确定性样例后，同样可走 2/3 步验收
> （报告需注明生成方式为 seed 降级）。

## 五、目录约定

| 路径 | 说明 |
|------|------|
| `scenarios.py` | 场景定义：prompts、轮次落位、预期产出、ground_truth 静态部分 |
| `generate.py` | 生成器 CLI（真实 codebuddy 路径 + `--seed` 降级） |
| `workspaces/` | 生成输出（gitignore，不入库；含 `.gitkeep` 占位） |
| `workspaces/.ground_truth.json` | 点开头文件，扫描器天然跳过 |

## 六、硬约束（实现纪律）

- 模型固定 `deepseek-v4-flash`；`--permission-mode bypassPermissions`（沙箱安全）；
  `--max-turns 30`（防超时）。
- fixtures 仅依赖标准库 + codebuddy CLI + pathlib；不引入新依赖包。
- 文件一律 UTF-8；`ground_truth` 文件名以 `.` 开头。
- 生成前清空 `fixtures/workspaces/`（有路径安全断言，绝不碰其他目录）。
