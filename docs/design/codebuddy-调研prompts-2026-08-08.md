# CodeBuddy 调研任务 Prompts 记录

- **记录人**：软件开发团队主理人 齐活林（Qi）
- **日期**：2026-08-08
- **用途**：样机模拟数据夹具（fixtures）调用本机 CodeBuddy CLI 生成真实产出的 prompt 全集，供用户审阅；同时作为工程师实现 `fixtures/generate.py` 的调用规格。
- **模型约定**：`--model deepseek-v4-flash`（用户指定，固定使用）

---

## 1. 通用调用约定

每轮任务通过子进程调用 CodeBuddy CLI，模板如下：

```bash
codebuddy --model deepseek-v4-flash \
          --permission-mode bypassPermissions \
          --max-turns 30 \
          --add-dir <关联目录(如有)> \
          -p "<prompt 全文>"
```

| 参数 | 值 | 说明 |
|------|----|------|
| `--model` | `deepseek-v4-flash` | 用户指定模型，固定 |
| `-p / --print` | prompt 全文 | 非交互一次性执行 |
| `--permission-mode` | `bypassPermissions` | 允许 agent 在模拟 workdir 内自由写文件（沙箱环境，安全） |
| `--max-turns` | 30 | 限制 agent 回合数，防止单轮耗时过长 |
| `--add-dir` | 关联 workdir | 仅跨文件夹任务轮次需要（如任务 B 轮 2 在 workdir_c，关联 workdir_b） |
| `cwd` | 该轮所在 workdir | 产出文件默认落在 cwd |

**超时与降级**：单轮 CLI 调用超时（默认 600s）→ 该轮标记失败，由 `generate.py --seed` 降级模式用确定性预置文件兜底，保证 ground_truth 不缺失。

---

## 2. 预置数据源（生成前放入各 workdir）

| 数据文件 | 位置 | 说明 |
|---------|------|------|
| `data/order_raw.csv` | workdir_a | 约 2000 行订单原始数据（任务 A 用） |
| `sales_detail.csv` | workdir_b | 店铺销售明细（任务 B 用） |
| `order_flow.csv` | workdir_d | 订单流水（任务 C 用） |

---

## 3. 任务 A：抖音电商订单数据清洗与汇总

**任务目标**：对抖音电商订单原始数据做探索、清洗（去重/缺失值/格式统一）、汇总统计，输出最终汇总表与清洗说明。
**分布文件夹**：workdir_a（主）+ workdir_e（notes_v1.md 混排）

| 轮次 | 落位文件夹 | Prompt 全文（codebuddy -p 传入） | 预期产出 |
|------|-----------|---------------------------------|---------|
| 1 | workdir_a | `看看 data/order_raw.csv 这个订单数据，写个脚本探索一下：有哪些字段、多少行、数据质量怎么样（缺失/重复）。输出字段说明、初步统计 CSV。文件名随意，请把产出文件保存到当前目录。` | explore_a.py / output_v1.csv / notes_v1.md(→workdir_e) |
| 2 | workdir_a | `基于刚才的探索，对订单数据做清洗：去重、处理缺失值、统一日期和金额格式。输出清洗脚本和清洗后的数据，请把产出文件保存到当前目录。` | clean_v2.py / output_v2.csv |
| 3 | workdir_a | `用清洗后的数据做汇总统计：订单量、GMV、类目分布。输出一个最终汇总表 xlsx，再写一份清洗说明文档，请把产出文件保存到当前目录。` | output_v3.xlsx / final_report.md（最终版） |

---

## 4. 任务 B：店铺销售周报分析（跨文件夹主验证）

**任务目标**：对店铺销售明细做周报分析：透视销售额、环比、图表数据与周报文档。
**分布文件夹**：workdir_b（主）+ workdir_c（关联，跨文件夹聚合验证）

| 轮次 | 落位文件夹 | Prompt 全文（codebuddy -p 传入） | 预期产出 |
|------|-----------|---------------------------------|---------|
| 1 | workdir_b | `做一份本周销售周报分析：按天、按商品透视销售额，算环比。输出透视表和基础数据，请把产出文件保存到当前目录。` | sales_analysis_v1.py / output_v1.xlsx |
| 2 | workdir_c | `写个预处理脚本，把销售明细标准化：统一日期格式、商品名归一化。输出标准化后的中间数据，后面分析要用，请把产出文件保存到当前目录。` | prep_v1.py / output_v2.csv |
| 3 | workdir_b | `用标准化后的数据生成最终周报 md，和一份图表用的最终数据 xlsx，请把产出文件保存到当前目录。` | weekly_report_v2.md / final_chart_v3.xlsx（最终版） |

---

## 5. 任务 C：电商订单异常检测

**任务目标**：对订单流水做异常检测（金额偏离均值 3 倍、同账号高频下单），输出检测明细与报告。
**分布文件夹**：workdir_d（主）+ workdir_e（anomaly_detect_v1.py 混排）

| 轮次 | 落位文件夹 | Prompt 全文（codebuddy -p 传入） | 预期产出 |
|------|-----------|---------------------------------|---------|
| 1 | workdir_d | `对订单流水做异常检测：金额偏离均值 3 倍、同账号高频下单。先跑一版规则检测，输出检测脚本和结果，请把产出文件保存到当前目录。` | anomaly_detect_v1.py(→workdir_e) / output_v1.csv(→workdir_d) |
| 2 | workdir_d | `把异常检测结果整理成明细表 xlsx，写一份检测报告 md，说明发现的问题和结论，请把产出文件保存到当前目录。` | anomaly_v2.xlsx / report_v3.md（最终版） |

---

## 6. 产出落位规则（generate.py 执行）

CodeBuddy 真实产出的文件名不可控（可能随意命名），为**保证与 ground_truth 确定性一致**，`fixtures/generate.py` 在每轮结束后执行：

1. 扫描该轮 workdir 新增文件（排除 `data/` 预置数据与隐藏文件）；
2. 按类型识别（.csv/.xlsx/.py/.md）并对照场景表，**移动/重命名为指定文件名**与位置（含跨目录落位，如 notes_v1.md → workdir_e）；
3. 写入 `.ground_truth.json`（点开头，扫描器天然跳过）。

**注意**：落位重命名后文件内容不变（保持 agent 真实产出），只改文件名与位置；若某轮产出文件数与场景表不符，记录偏差到 ground_truth.meta，由验收时评估。

---

## 7. 非产出文件（脚本直写，非 agent 产出）

| 文件 | 位置 | 说明 |
|------|------|------|
| `user_notes.txt` | workdir_e | 由 generate.py 直接写入的普通文本（模拟用户随手笔记），验证"不硬凑"与 ai_likely 标记 |
