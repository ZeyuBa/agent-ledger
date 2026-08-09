<p align="center"><a href="README.md">English</a> | <strong>简体中文</strong></p>

# Agent Ledger · 产出台账

> 让每次 AI 工作的产出，自动沉淀为可检索、可理解、可追溯的资产条目。
> 像查档案一样找文件，而不是像考古一样翻文件夹。

**Agent Ledger（产出台账）** 是一个本地优先的 **AI 产出物资产管理系统**。它自动发现本机
AI 工具（CodeBuddy / Codex / Claude Code / Cursor / ChatGPT Desktop / Gemini / Grok）的
会话与产出文件，索引为一份统一台账，让你能用大白话找回"上次那份分析结果"。

---

## 1. 用途：解决什么问题

用本地 agent 干活时，产出文件（CSV / XLSX / JSON / 脚本 / 日志）散落在各个 workdir：

| 痛点 | 表现 |
|------|------|
| **找不到** | 跨文件夹定位不到"上次那份分析结果" |
| **看不懂** | `output_v3.xlsx` 看不出内容、用途、是不是最终版 |
| **重复劳动** | 记不清跑没跑过，找不到就重跑 |
| **目录被污染** | workdir 被多轮产出堆满，无从下手 |

Agent Ledger 把散落的产出沉淀为**可检索、可理解、可追溯**的资产条目，核心能力：

- **内容级摘要**：自动读懂 CSV 列名/行数、JSON 结构、Excel sheet、脚本函数、日志概况，生成一句话摘要 + 标签 + 建议可读名
- **以 session 为单位**：把 agent 工具的**每次对话**作为一等实体入库，同一目录多轮对话互不污染
- **任务聚合**：跨目录、跨会话按任务目标保守聚合成"一次任务"
- **中文检索**：`ledger find 抖音数据` 用大白话找文件，命中文件内容而非仅文件名
- **归档治理**：重要任务一键归档到 `~/.ledger/vault/`，原地留快捷方式
- **零侵入**：默认只读扫描，不移动、不删除任何文件

## 2. 原理：数据流水线

```
捕获 ──→ 理解 ──→ 组织 ──→ 检索 ──→ 归档
```

| 阶段 | 做什么 | 关键模块 |
|------|--------|----------|
| **捕获** | 探测本机 7 类 agent 工具的会话目录，自动识别并登记工作目录；增量扫描文件并计算指纹 | `agent_detect.py` `discover.py` `scanner.py` `fingerprint.py` |
| **理解** | 解析 4 种会话形态（Claude Code / CodeBuddy / Codex / Grok），提取用户意图；对产出文件做规则/LLM 内容摘要 | `session_parser.py` `summarizer.py` |
| **组织** | 以 session 为权威信号，跨文件、跨目录保守聚合成任务；意图词按 session 维度写回 `source_hint` | `clustering.py` `link_sessions.py` |
| **检索** | 口语化查询归一化 + LIKE/FTS5 组合检索 + 字段加权排序；SimHash 指纹做重复任务检测 | `search.py` `similarity.py` |
| **归档** | 重要任务移动至 vault 资产库，原地留符号链接 / .lnk / .url 快捷方式 | `archive.py` |

全部数据本地存储于 SQLite（`~/.ledger/ledger.db`），**不联网、不上传文件内容**；
启用 LLM 摘要后仅发送文件采样（单文件 ≤3KB）到你自己配置的 OpenAI 兼容 API。

## 3. 快速开始（Quickstart）

要求 Python 3.10+。

```bash
# 1) 安装
cd ledger
pip install -e .          # Windows 若命令不可用，用 python -m ledger.cli

# 2) 初始化数据库（默认 ~/.ledger/ledger.db）
ledger init

# 3) 登记你的工作目录（可多个，支持网络映射盘）
ledger add ~/agent-work/douyin-analysis
ledger add ~/agent-work/orders

# 4) 扫描索引（增量，会话结束后跑一次即可）
ledger scan

# 5) 用大白话找文件
ledger find 抖音数据清洗结果

# 6) 浏览任务时间线
ledger tasks
ledger task 3             # 任务详情

# 7) 本地 Web 面板
ledger serve              # 打开 http://127.0.0.1:8765
```

### 推荐工作流（配合 agent 使用）

每次 agent 会话结束后执行：

```bash
ledger discover --yes   # 以 session 为单位入库本次会话，并自动登记有产出的工作目录
ledger scan             # 索引产出文件并按 session 聚类
ledger link --yes       # 按 session 注入意图词（"抖音/清洗"变得可检索）
ledger scan             # 按 session 主信号重新聚类
```

也可跳过 discover，直接用 `ledger add <dir>` 登记目录后 `ledger scan`。

### 更多命令

```bash
ledger dirs                          # 列出受管目录
ledger unclassified                  # 查看未归类文件（弱信号产出）
ledger task rename 3 "新标题" --yes  # 人工纠错：改任务标题
ledger task merge 3 4 --yes          # 合并任务
ledger task split 3 12 13 --yes      # 拆分任务
ledger archive 3 --yes               # 归档任务到资产库
ledger open 12                       # 打开产出文件
ledger sessions list                 # 列出已入库 session
ledger config set llm.api_key sk-xxx # 可选：配置 LLM 增强摘要
```

> 写操作（归档、合并/拆分/改标题、重命名）均需 `--yes` 或交互确认，扫描/检索默认只读。

## 4. 项目结构

```
agent-ledger/
├── README.md              # 本文件
├── ai-output-ledger-prd.md  # 产品需求文档（PRD）
├── ledger/                # 核心 Python 包（pip install -e .）
│   ├── ledger/            #   源码：扫描/聚类/检索/归档/Web 等模块
│   ├── tests/             #   测试套件（QA 场景测试）
│   └── pyproject.toml     #   打包配置（CLI 命令：ledger）
├── docs/                  # 设计文档、验收脚本说明
├── fixtures/              # 演示数据生成器与三指标评测（不入库生成物）
└── output/                # 算法说明书、架构评审报告等交付文档
```

## 5. 文档索引

| 文档 | 位置 |
|------|------|
| 用户手册（完整命令参考 / Web 面板 / LLM 配置 / Windows 注意事项） | `ledger/README.md` |
| 产品需求文档 | `ai-output-ledger-prd.md` |
| 算法说明书（技术正文，含 7 大模块与数据流水线） | `output/algo-doc/` |
| 架构评审报告 | `output/arch-review/` |
| 设计文档与验收说明 | `docs/` |
| 演示数据生成与评测 | `fixtures/README.md` |

## 6. 测试

```bash
cd ledger
pip install -e ".[dev]"
pytest                 # 当前 231 passed, 3 skipped
```

## 7. 数据与隐私

- 数据全部本地存储：`~/.ledger/ledger.db`（SQLite）+ `~/.ledger/vault/`（归档库）
- 默认完全本地，不联网、不上传任何文件内容
- 启用 LLM 摘要后，仅将文件采样内容（≤3KB）发送到你配置的 API；api_key 仅存本地 `config.json`（chmod 600）
- 默认只读扫描，归档是唯一"移动文件"操作且需显式触发

## 8. 许可证

[MIT](LICENSE)
