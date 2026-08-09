# 产出台账（Ledger）

**AI 产出物资产管理系统** —— 让每次 AI 工作的产出，自动沉淀为可检索、可理解、可追溯的资产条目。

> 像查档案一样找文件，而不是像考古一样翻文件夹。

## 解决的问题

用 ChatGPT 桌面端 / Codex 等本地 agent 干活时，产出文件（CSV / XLSX / JSON / 脚本 / 日志）散落在各个 workdir：

- **找不到**：跨文件夹定位不到"上次那份分析结果"
- **看不懂**：`output_v3.xlsx` 看不出内容、用途、是不是最终版
- **重复劳动**：记不清跑没跑过，找不到就重跑
- **目录被污染**：workdir 被多轮产出堆满，无从下手

## 核心能力

```
捕获（增量扫描+指纹）→ 理解（规则内容摘要）→ 组织（任务聚类+时间线）→ 检索（关键词+全文）
```

| 能力 | 说明 |
|------|------|
| 内容级摘要 | 自动读懂 CSV 列名/行数、JSON 结构、Excel sheet、脚本函数、日志概况，生成一句话摘要 + 标签 + 建议可读名 |
| 任务聚合 | 跨目录、跨会话按任务目标保守聚合并归并为"一次任务"，弱信号产出留在"未归类"视图 |
| **以 session 为单位** | 把 agent 工具的**每次对话（session）**作为一等实体入库（sessions 表，tool+session_id 幂等）；同一 workdir 下多个 session 是不同任务，各自成行、各自聚类，互不污染 |
| 人工纠错 | 自动聚类错了可人工合并 / 拆分 / 改标题（CLI 与 Web 均可，写操作需确认） |
| 中文检索 | `ledger find 抖音数据` 用大白话找文件，命中文件内容而非仅文件名 |
| 归档治理 | 重要任务一键归档到 `~/.ledger/vault/`，原地留快捷方式（符号链接 / .url / .lnk），原目录清爽 |
| AI 产出标记 | 疑似 AI 产出的文件打上"AI 产出"徽章（扩展名/噪音词启发式，仅标记不过滤） |
| 跨会话意图注入 | 探测本机 CodeBuddy/Codex/Claude Code 等 agent 会话，把只存在于对话里的意图词（如"抖音/清洗"）**按 session 维度**写回 `source_hint`，同目录多 session 互不污染。意图词质量过滤：文档频率（>60% session 都出现的英文环境/评测词如 `answer/bad/a1-6` 自动滤除）+ 停用词扩展 + 用户名/日期模式，保留中文业务词与有信息量英文词（codex/browser/document 等） |
| 自动发现 session/workdir | `ledger discover` 主视图列出 session 卡片供勾选入库（列含产出，`0` 标「无产出」；`--by-workdir` 切换旧目录聚合视图）。入库时**自动把有效 session cwd 登记为受管目录**（默认仅登记有产出的目录，`--register-dirs` 全量 / `--no-register-dirs` 关闭），让紧随的 `ledger scan` 能直接索引到产出文件 |
| 零侵入 | 默认只读扫描，不移动、不删除任何文件；写操作全部显式触发 |

## 安装

要求 Python 3.9+。

```bash
cd ledger
pip install -e .
```

Windows 下若 `ledger` 命令不可用，改用 `python -m ledger.cli`（或配置 PATH）。

## 快速上手

```bash
# 1. 初始化
ledger init

# 2. 登记你的 workdir（可多个，支持网络映射盘）
ledger add D:\agent-work\douyin-analysis
ledger add D:\agent-work\orders

# 2a. 或自动发现：扫描本机 agent 会话（CodeBuddy/Codex/Claude Code 等），
#     主视图以"一次对话（session）"为单位列出候选（同一 workdir 多 session 各自成行），
#     勾选或 --yes 批量入库；入库时自动把有产出的 session 目录登记为受管目录，
#     因此紧随的 ledger scan 就能索引到这些目录里的产出文件；
#     --by-workdir 切换旧目录聚合视图（add 受管目录）
ledger discover
ledger discover --yes

# 2b. 查看/管理已入库 session
ledger sessions list
ledger sessions backfill --dry-run   # 老库文件回填到 session（先 dry-run 看统计）
ledger sessions rm <ID> --yes        # 删除 session 记录（文件保留）

# 3. 扫描索引（增量：之后每次会话结束跑一次即可）
ledger scan

# 4. 用大白话找文件
ledger find 抖音数据清洗结果
ledger find 上个月订单金额

# 5. 浏览任务时间线
ledger tasks
ledger unclassified   # 查看未归类文件（弱信号产出）
ledger task 3          # 查看任务详情

# 6. 人工纠错（自动聚类错了，写操作需 --yes 或交互确认）
ledger task rename 3 "抖音用户画像分析（修正版）"
ledger task merge 3 4    # 把任务 4 并入任务 3
ledger task split 3 12 13   # 把文件 12、13 移出任务 3（回未归类）

# 7. 归档重要任务（移动文件到 vault，原地留快捷方式）
ledger archive 3 --yes

# 8. 打开产出文件（归档前后均可）
ledger open 12
```

## 命令参考

| 命令 | 说明 |
|------|------|
| `ledger init [--db]` | 初始化数据库（默认 `LEDGER_DB` 环境变量或 `~/.ledger/ledger.db`） |
| `ledger add <dir> [--label]` | 登记受管目录（可带标签，如来源 agent 名） |
| `ledger dirs` | 列出受管目录 |
| `ledger discover [--yes] [--workdir P] [--tool T] [--limit N] [--by-workdir] [--no-scan] [--register-dirs/--no-register-dirs]` | 自动发现 agent 会话：主视图为 session 卡片（同一 workdir 多 session 各自成行），入库写 sessions 表（幂等）；入库时自动登记受管目录（默认仅登记有产出的有效 cwd，`--register-dirs` 全量 / `--no-register-dirs` 关闭）；`--by-workdir` 切旧目录聚合视图 |
| `ledger scan [--dir <path>]` | 全量/增量扫描并聚类任务（session 主信号 + 老库兜底） |
| `ledger find <关键词>` | 内容级检索 |
| `ledger tasks [--archived]` | 任务时间线 |
| `ledger unclassified` | 列出未归类文件（弱信号产出） |
| `ledger task <id>` | 任务详情（产出清单） |
| `ledger task rename <id> <标题> [--yes]` | 修改任务标题 |
| `ledger task merge <a> <b> [--yes]` | 合并任务（b 并入 a） |
| `ledger task split <id> <file-ids...> [--yes]` | 拆分：把文件移出任务回未归类 |
| `ledger archive <id> [--yes]` | 归档任务到资产库（移动 + 快捷方式） |
| `ledger open <file-id>` | 系统默认程序打开文件 |
| `ledger sessions [--parse]` | 探测本机 agent 工具会话目录（只读概览 + 已入库统计） |
| `ledger sessions list [--workdir P] [--tool T] [--limit N]` | 列出已入库 sessions（join 文件数/任务数） |
| `ledger sessions backfill [--dry-run] [--window-minutes N]` | 老库存量回填：把 session_id IS NULL 的文件按三重校验挂到已入库 session |
| `ledger sessions rm <id...> --yes` | 删除 session 记录（关联文件保留） |
| `ledger link [--yes]` | 解析 agent 会话意图词并**按 session 维度**注入 files.source_hint（写操作） |
| `ledger serve [--port 8765] [--db]` | 启动本地 Web 面板 |

> **写操作安全**：归档、任务合并/拆分/改标题、文件重命名均为写操作，CLI 需
> `--yes` 或交互确认，Web 端二次 confirm；扫描/检索默认只读。

## 演示数据隔离（fixtures）

演示一律使用专用全新数据库，不触碰用户 `~/.ledger`：

```bash
cd ledger
export LEDGER_DB="$PWD/fixtures/demo.db"     # 或每次命令加 --db fixtures/demo.db
ledger init
ledger add fixtures/workspaces
ledger scan
ledger serve                                 # 面板同样读取 LEDGER_DB
```

`fixtures/` 目录（S05/S06）提供模拟夹具生成与三指标评测：

```bash
python -m fixtures.generate --rounds 1   # 调用本机 CodeBuddy CLI 真实产出（--seed 降级）
ledger scan
python -m fixtures.verify --db fixtures/demo.db --report docs/demo-report.md
```

## Web 面板

```bash
ledger serve
# 打开 http://127.0.0.1:8765
```

面板支持：任务时间线卡片流、未归类视图（tab）、自然语言检索、归档操作、
任务内「合并 / 拆分 / 改标题」按钮、AI 产出徽章、文件建议名重命名、目录管理、一键扫描。

## 推荐工作流（配合 agent）

为了最大化收益，建议在每次 agent 会话结束后执行：

```bash
ledger discover --yes   # 以 session 为单位入库本次会话，并自动登记有产出的工作目录
ledger scan             # 索引产出文件并按 session 聚类（新增文件自动关联会话）
ledger link --yes       # 按 session 注入意图词，关联产出文件（"抖音/清洗"可检索）
ledger scan             # 按 session 主信号重新聚类（标题含过滤后的意图词；无意图词回退标签/文件名/目录）
```

> **discover → scan 链路**：`ledger discover --yes` 入库 session 时，会把"探测到产出且
> 目录存在、非噪声"的 session cwd 自动登记为受管目录（`dirs` 表，幂等，label 标注来源
> agent），因此紧随的 `ledger scan` 能直接索引到这些目录里的产出文件，无需手动
> `ledger add`。默认只登记有产出的目录，避免几十个历史空目录污染 `dirs`；
> 如需全量登记用 `--register-dirs`，保持纯 session 入库用 `--no-register-dirs`。
>
> **file_count 口径（方案 A）**：discover 表格的「产出列」= 探测阶段会话涉及文件数
> （tool_use 提及，只读展示）；sessions 表 `file_count` = 实际关联产出文件数
> （scan/backfill 后由 `files.session_id` 统计刷新）。两者口径不同属预期：
> 0 表示"台账中尚未关联到产出"，可在 discover 视图看到探测提及数。

`ledger link` 只读探测 CodeBuddy / Codex / Claude Code / Cursor / ChatGPT Desktop / Gemini 的会话文件
（跨平台：macOS `~`/`~/Library/Application Support`、Windows `%USERPROFILE%`/`%APPDATA%`），
绝不修改 agent 工具自身文件；意图词**按 session 维度**只追加到对应产出文件的 `source_hint`
（同目录多 session 互不污染），不动摘要/标签/聚类主通道。

老库（v4 之前，文件没有 session 关联）如需按 session 重新组织，可显式回填（保守三重校验，默认不自动执行）：

```bash
ledger sessions backfill --dry-run      # 先看统计，不写库
ledger sessions backfill                # 确认后正式回填
ledger scan                             # 按 session 重新聚类
```

可选进阶：在常用 workdir 放置 `AGENTS.md`，要求 agent 产出时写一份 `manifest.json`（任务说明、数据来源、文件清单），台账即可按约定精确归档（后续版本将原生支持读取 manifest 聚合任务）。

## 数据与隐私

- 全部数据本地存储：`~/.ledger/ledger.db`（SQLite）+ `~/.ledger/vault/`（归档库）
- **默认规则摘要：完全本地，不联网、不上传任何文件内容**
- 启用 LLM 摘要后：仅将**文件采样内容**（CSV 前 100 行 / JSON 结构 / XLSX 前几行 / 脚本 import 等，
  单文件 ≤3KB）发送到你配置的 LLM API 做摘要；api_key 仅存本地 config.json（chmod 600）并打码回显
- 默认只读扫描，归档是唯一的"移动文件"操作且需显式触发

## Windows 注意事项

- **编码**：文件按 UTF-8 / GBK 自动兜底读取，中文文件名/内容正常
- **快捷方式（跨平台三态）**：归档后在原位置生成快捷方式——
  - **macOS / Linux**：默认生成**符号链接**（原文件名直接指向 vault 归档文件，体验最顺滑）
  - **Windows**：优先生成 `.lnk`（需安装可选依赖 `pip install agent-ledger[windows]`，即 pywin32）；
    未安装时自动回退生成 `.url` 快捷方式文件（资源管理器双击直达归档文件）
  - 所有平台 `.url` 均为兜底方案，缺失依赖时不会报错
- **路径**：支持盘符路径与网络映射盘（`Z:\data`）；跨卷归档自动 copy + delete
- **建议**：归档属于"移动"操作，`vault` 目录请勿随意删除（可定期备份 `~/.ledger` 整个目录）

## LLM 摘要配置（E01/E02 已启用）

默认**规则摘要**（零依赖、完全本地）；配置 OpenAI 兼容 API（如 SiliconFlow）后自动启用
**LLM 增强摘要**（更具体的业务标签 / 来源推断 / 建议可读名）。未配置或调用失败时
**自动降级规则摘要，绝不报错**（`summary_engine` 字段标记 `llm` / `rule`）。

配置方式（三选一，优先级：环境变量 > 配置文件 > 默认值）：

```bash
# 1) 配置文件 ~/.ledger/config.json（写入时自动 chmod 600；可用 LEDGER_HOME 覆盖目录）
ledger config set llm.base_url https://api.siliconflow.cn/v1
ledger config set llm.model deepseek-ai/DeepSeek-V4-Flash
ledger config set llm.api_key sk-xxx
ledger config set llm.enabled true
ledger config show          # 查看（api_key 打码显示）

# 2) 环境变量（演示时 key 走这里，不落盘）
export LEDGER_HOME=fixtures/ledger_home   # 演示配置目录（含 config.json，已 gitignore）
export LEDGER_LLM_API_KEY=sk-xxx          # 覆盖配置文件里的 api_key

# 3) Web 面板「⚙ 设置」弹窗：开关 / provider / base_url / model / api_key / 保存 / 测试连接
ledger serve
```

已预置演示配置：`LEDGER_HOME=fixtures/ledger_home` 指向时 LLM 自动启用
（`fixtures/ledger_home/` 已加入 .gitignore，api_key 不入库）。

未配置时系统全程走规则/关键词模式，接口（`/api/search?semantic=1` 等）正常返回并标注
`semantic: 'unavailable'`，不会报错。

## 路线图（v0.2+）

- [x] 可插拔 LLM 摘要引擎（OpenAI 兼容 API / Ollama），摘要质量升级（E02）
- [x] LLM 配置前端化（E01：Web「设置」+ CLI `ledger config` + config.json）
- [ ] manifest.json 约定式归档（agent 侧规范 + 台账原生读取）
- [ ] 重复任务检测（文件名 + 内容相似度，检索时提示"疑似跑过"）
- [ ] 清理建议清单（中间产物识别，用户确认后处理）
- [ ] 产出报告导出（按目录/时间/任务）

## 许可证

MIT
