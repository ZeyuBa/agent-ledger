# 产出台账系统（Agent Ledger）算法说明书——技术正文

> 本文件为投标技术方案之算法技术正文，内容均与系统实际代码实现一致（Python 包 `ledger`，schema v5）。

## 1. 系统概述

### 1.1 建设目标

产出台账系统（Agent Ledger）面向"使用 AI 编码/对话工具进行日常开发与数据处理"的个人与团队，解决多 AI 工具产出物"找不到、看不懂、重复劳动、目录被污染"四类痛点。系统以**自动发现 → 多形态解析 → 任务聚类 → 智能检索 → 重复检测**为主线，将本机 AI 工具（CodeBuddy、Codex、Claude Code、Cursor、ChatGPT Desktop、Gemini、Grok）的会话与产出文件自动沉淀为可检索、可理解、可追溯的资产台账。

### 1.2 系统定位

- **本地优先、零侵入**：全部数据存储在本地 SQLite（`~/.ledger/ledger.db`），扫描只读，不移动、不删除任何 AI 工具文件；归档是唯一移动文件操作且需显式触发。
- **跨工具统一视图**：以"一次对话（session）"为统一一等实体，将 7 类工具的异构会话文件归一为统一数据模型。
- **中文友好**：检索以 LIKE 中文子串为主通道，规避 FTS5 对中文分词不友好的短板。

### 1.3 核心能力

| 能力 | 说明 |
|------|------|
| 自动发现 | 探测本机 7 类 AI 工具会话目录，自动识别并登记工作目录 |
| 多形态解析 | 解析 4 种会话形态（Claude Code / OpenAI-CodeBuddy / Codex rollout / Grok），提取用户意图与涉及文件 |
| 任务聚类 | 以 session 为权威信号，跨文件、跨目录保守聚合为"一次任务"，弱信号产出保持未归类 |
| 智能检索 | 口语化查询归一化 + LIKE/FTS5 组合检索 + 字段加权排序 |
| 重复检测 | SimHash 64 位指纹比对，检索时提示"疑似跑过"的历史任务 |

## 2. 总体技术架构

### 2.1 模块组成

系统按数据流水线组织为 7 个核心模块（均位于 `ledger/ledger/` 包内）：

| 模块 | 文件 | 职责 |
|------|------|------|
| 工具探测 | `agent_detect.py` | 多工具会话路径探测、限量与排序 |
| 会话解析 | `session_parser.py` | 多形态会话解析、意图提取与净化 |
| 会话存储 | `session_store.py` / `db.py` | sessions 表幂等入库、文件-会话关联回填、schema 迁移 |
| 意图注入 | `link_sessions.py` | 按 session 维度将意图词写回 `files.source_hint` |
| 文件索引 | `scanner.py` / `fingerprint.py` | 指纹增量扫描、规则摘要、AI 产出启发式标记 |
| 任务聚类 | `clustering.py` | session 主信号聚类、多信号打分、跨会话合并 |
| 相似与检索 | `similarity.py` / `search.py` | SimHash 指纹、Jaccard/前缀相似、组合检索、重复检测 |

### 2.2 数据流

```
[本机 AI 工具会话文件]
        │ ① 只读探测（7 工具路径枚举，限量 300/目录，mtime 倒序）
        ▼
[探测结果 AgentTool] ──② 多形态解析──▶ [SessionRecord（统一会话模型）]
        │                                        │ ③ 意图提取与净化
        │                                        ▼
        │                              [意图词 intents + 涉及文件 files]
        │                                        │ ④ 幂等入库（UNIQUE(tool, session_id)）
        ▼                                        ▼
[受管目录 dirs] ◀──cwd 自动登记──   [sessions 表]
        │                                        │ ⑤ 扫描索引（指纹增量 + 规则摘要）
        ▼                                        ▼
[files 表（含 ai_likely / source_hint）] ◀──⑥ 保守关联 files.session_id──┘
        │
        ▼ ⑦ 任务聚类（session 主信号 → 跨会话合并(默认关) → 无 session 兜底）
[tasks 表（自动任务时间线）]
        │
        ▼ ⑧ 组合检索 + SimHash 重复检测（"这活是不是跑过"）
[检索结果 / 疑似重复提示]
```

关键设计约束：扫描后先对新增文件做**保守** session 关联（三重校验，见 3.2.4），再以 session 为单元聚类；人工操作（任务合并/拆分/改名）是唯一"高权限"路径，自动聚类绝不覆盖人工结果。

## 3. 核心算法设计

### 3.1 多工具会话探测算法

**原理**：针对各 AI 工具在 macOS/Unix 与 Windows 下的会话存储约定，枚举候选路径；目录不存在或不可读时优雅跳过（返回空列表，绝不报错），实现跨平台只读探测。

**路径策略**（7 类工具、每工具最多 3 条候选路径）：

| 工具 | 探测路径（macOS/Unix 与 Windows 双分支） |
|------|------|
| CodeBuddy | `~/.codebuddy/sessions`（json 元数据）、`~/.codebuddy/projects`（jsonl 全文）、`~/.codebuddy/history.jsonl` |
| Codex | `~/.codex/sessions`、`~/.codex/history`（jsonl rollouts） |
| Claude Code | `~/.claude/projects/**/*.jsonl`（每会话一文件） |
| Cursor | `~/.cursor`、`~/Library/Application Support/Cursor`（Windows `%APPDATA%\Cursor`） |
| ChatGPT | `~/Library/Application Support/OpenAI`（Windows `%APPDATA%\OpenAI`，优先 conversations 子目录） |
| Gemini | `~/.gemini`、`~/.config/gemini`（Windows `%APPDATA%\Gemini`） |
| Grok | `~/.grok/sessions/<URL编码cwd>/<uuid>/chat_history.jsonl`（两层结构，含扁平兜底） |

**算法流程**：
1. 构造候选目录（`USERPROFILE`/`APPDATA` 环境变量优先，`Path.home()` 兜底，解析绝对路径去重）；
2. 按扩展名模式收集文件（支持递归），去重；
3. **按修改时间（mtime）倒序排序**——最新会话优先，保证最活跃会话进入处理队列；
4. 截取前 `MAX_FILES_PER_DIR = 300` 个文件（防止海量历史拖慢 CLI）；
5. 按（工具名, 目录绝对路径）去重并稳定排序输出。

**特例处理**：Grok 目录结构为两层（`sessions/<编码cwd>/<uuid>/`），只收集 `chat_history.jsonl`，跳过 `events.jsonl`、`updates.jsonl`、`session_search.sqlite` 等避免重复会话；cwd 由目录名 URL 解码获得。

**复杂度**：单目录文件收集 O(F)，排序 O(F log F)，F ≤ 300；整体开销与工具安装数量成正比，毫秒级。

### 3.2 多形态会话解析算法

**原理**：7 类工具会话文件存在 3 种物理格式（json 元数据 / jsonl 会话全文 / codebuddy_history 输入历史），jsonl 内又存在 4 种 schema 形态。解析器对每一行 JSON 执行**形态识别 + 字段映射**，统一输出 `SessionRecord`（tool / session_id / cwd / started_at / ended_at / prompts / files / raw_text）。

**四种形态识别规则**：

| 形态 | 来源工具 | 识别特征 | 字段映射要点 |
|------|----------|----------|--------------|
| A | Claude Code | 行含 `type` 与 `message` 对象 | `message.content`（字符串或 text/tool_use 块列表）→ prompts/files；`cwd` 行级 |
| B | OpenAI / CodeBuddy | 行含 `role` 且 `content` 为块列表 | `content[]` 中 `input_text`/`text` → prompts；`tool_use` → files |
| C | Codex rollout | 行 `type=response_item`/`session_meta`，含 `payload` | `payload.type=message` → prompts；`function_call`/`custom_tool_call` → files（file_path/notebook_path/path）；`session_meta` → cwd/session_id |
| D | Grok | 行 `type=user/assistant` 且含 `content` 列表或 `tool_calls` | user 文本块 → prompts；`<user_query>…</user_query>` 剥壳保留真实查询；`tool_calls.arguments` 解析 → files；session_id 回退 UUID 目录名，cwd 由目录名 URL 解码 |

**关键参数**：
- `raw_text` 采样上限 2000 行 / 100,000 字符（防内存膨胀）；
- `started_at`/`ended_at` 取文件内全部时间戳的最小/最大值；
- session_id 确定优先级：行内 `sessionId` → 文件内首个 sessionId（如 Codex rollout）→ 工具特定兜底（Grok 用 UUID 目录名，其余用文件名）；
- 单行 JSON 损坏跳过不中断；单文件解析失败返回空列表，绝不中断整条链路。

**3.2.4 文件-会话保守关联（回填）**：对无 session 归属的存量/新索引文件，采用三重校验：
1. 文件路径位于 session.cwd 目录子树内；
2. 文件 mtime ∈ [started_at − window, ended_at + window]（window 默认 120 分钟）；
3. 文件名命中该会话 tool_use 涉及的 `file_path` 文件名，**或**该 cwd 下仅有此唯一 session（无歧义归属）；显式回填时另允许 `source_hint` 含意图词。

### 3.3 意图提取与净化算法

**原理**：从会话 prompts 中提取任务意图关键词，作为任务标题与检索的 `source_hint`。采用"规则分词 + 四级噪声过滤 + 语料级文档频率过滤"的零依赖方案，不引入第三方分词库。

**分词规则**：英文词元 `[A-Za-z0-9][A-Za-z0-9_\-]{1,}`（小写，长度 ≥ 2）；中文采用**相邻二字二元组**（相邻 CJK 字符两两组合）。过滤停用词后保留业务词。

**四级噪声过滤**：
1. **静态停用词**：中文停用词表（的/了/和/请/帮/把…）+ 英文停用词表（the/a/please/help…）；单字功能词表（把/用/对/让…）用于剔除中文二元组中的切分噪声（如"把抖"中的"把"）；
2. **评测/环境噪声词** `_EVAL_NOISE_EN`（answer/bad/good/confirmation/completion/evidence/treat 等与已知注入模板强关联的词）；
3. **用户模式匹配**：用户名模式 `^[a-z][a-z0-9]*-[a-z0-9]+$`（如 a1-6）、日期模式 `^\d{4}-\d{2}-\d{2}$`（如 2026-07-12）；
4. **语料级文档频率（DF）过滤**（核心）：统计每个词出现在多少条 session 记录中（同记录多次只计 1 次），满足"出现在 ≥ 60% 的 session **且** 出现 ≥ 3 条记录"的**英文**词判定为环境/评测噪声滤除；中文业务词（抖音/清洗/订单）绝不误滤；`_PROTECTED_EN` 保护词表（codex/browser/python/docker 等 60+ 有信息量英文词）即使高频也保留；小语料保护：同时要求占比与绝对条数双条件，避免 1~2 条记录时全部误滤。

**注入内容防御性清洗**（解析层主修复）：AI 工具会把系统注入（Codex 的 `<skill>` SKILL.md 全文、`<INSTRUCTIONS>` AGENTS.md 指令、`<environment_context>` 环境快照、CodeBuddy 的 `<system-reminder>`、Grok 的 `<user_info>`/`<git_status>` 等）收进 role=user 消息。清洗策略：
- `_strip_xml_blocks`：剥离开头**完整闭合**的 XML 注入块（19 种注入前缀），块后的真实用户内容保留（"## My request for Codex:…" 不被误删）；容器标签 `<user_query>` 剥壳保留内部内容；
- `_clean_injected_prompt`：依次执行 XML 块剥离 → 注入前缀/元数据头（`# AGENTS.md instructions`、`# Response annotations`）整条跳过 → `[$skill:name](path)` 引用链接剥除（链接后真实内容保留）。

**标题生成优先级**（聚类时）：意图词（经 `clean_intent_string` 防御过滤）→ summary 中 ≥ 3 字中文短语锚点（避免裸二元组如"售订/单清"）→ 相邻中文二元组合并（售订+订单 → 售订单）→ 回退聚合主题（标签众数 → summary 中文关键词 → 文件名主题 → 目录名兜底）。标题截断 40 字符。

### 3.4 任务聚类算法

**原理**：以 session 为权威信号（同一次对话的产出天然属于同一任务），辅以多信号相似度打分处理跨目录/跨 session 场景；弱信号产出保持未归类（绝不硬凑）。

**3.4.1 session 主信号（`cluster_by_session`）**：按 session 分组，同 session 产出文件直接同簇——不受时间窗/相似度限制（session 自身时间跨度即边界），单文件 session 也建任务。**建任务门槛**：组内任一文件满足强信号资格（`ai_likely=1` 或含非泛化信号词），**或**该 session 意图词非空；不满足的 session 保持未归类。

**3.4.2 多信号加权打分（`_signal_score`）**：

```
score(a,b) = w_name · name_prefix_sim(a,b) + w_kw · keyword_jaccard(a,b) + w_emb · embed_sim(a,b)
```

- `name_prefix_sim`：两文件名（忽略扩展名、小写）最长公共前缀长度 / 较长文件名长度；
- `keyword_jaccard`：标签 + summary 中文关键词（去泛词）的集合 Jaccard 相似度，任一侧为空返回 0；
- `embed_sim`：语义信号，默认权重 0（接口预留，未配置恒为 0）；
- 默认权重：`w_name = 0.5`、`w_kw = 0.5`、`w_emb = 0.0`（S06 成效校准：命名前缀权重由 0.3 调至 0.5，跨类型文件 output_v1.csv ↔ output_v3.xlsx 靠命名前缀聚合）。

**3.4.3 同目录强信号（`_cluster_window`）**：兜底路径中，若候选文件与簇内文件**同受管目录（dir_id 相同）且 mtime 时间差在窗口内**，则作为强信号**直接并入**（得分 = 1.0 + 信号分，压过任何跨目录信号，不受 `min_similarity` 限制）；跨目录聚合仍须 `score ≥ min_similarity = 0.55`（原 0.35 过松，会把共享字段词的异构任务桥接）。

**3.4.4 跨 session 合并（`merge_sessions_cross`，默认关闭）**：不同 session（即使同 workdir）默认不自动合并；仅当 `session_merge_enabled = true` 时，对自动任务按开始时间排序，相邻任务对满足「时间间隔 ≤ window（120 分钟）**且**意图词 Jaccard ≥ `session_merge_similarity = 0.35`」时后者并入前者。高权限合并路径交给人工 `taskops.merge_tasks`。

**3.4.5 无 session 兜底（`cluster_fallback`）**：对 `session_id IS NULL` 的存量文件，先过滤无信号杂项，再按全局时间窗分组（链式，与窗内最后文件时间差 ≤ window），窗内执行贪心聚合；**单文件簇视为弱信号不建任务**。

**复杂度**：session 主信号 O(N log N)（N 为文件数，按 session/mtime 排序）；兜底贪心 O(N·K)（K 为簇数，实际任务数小，可忽略）；跨 session 合并 O(M²) 最坏（M 为自动任务数，实测 M ≤ 几十）。

### 3.5 内容相似度与 SimHash 指纹算法

**原理**：为任务标题/查询文本生成确定性 64 位指纹，用于重复任务检测。哈希采用自实现 **FNV-1a 64 位**（不使用 Python 内置 `hash()`——其对 str 有随机盐，跨进程不稳定，无法在测试与真实检索间复现）。

**3.5.1 FNV-1a 64 位哈希**：

```
h = 0xCBF29CE484222325（偏移基址）
对每个字节 b：h = (h XOR b) · 0x100000001B3（质数） mod 2^64
```

**3.5.2 加权投票降维**（SimHash 核心）：对文本分词（ASCII 词 + 中文相邻二字二元组 + 中文单字，**不过滤停用词**——加权投票对噪声天然鲁棒），每个词元按权重投票到 64 个位：

```
词元权重 w(tok) = 2（长度 ≥ 2 的内容词：中文二元组/英文词）
                 1（中文单字：多为功能字，噪声）
对第 i 位：hash(tok) 该位为 1 → weights[i] += w，否则 weights[i] −= w
最终指纹：weights[i] > 0 → 该位取 1（共 64 位，输出 16 位十六进制）
```

权重差让真实内容词主导指纹、弱化口语填充字，修复"改写同义任务标题相似度卡在阈值下"的假阴性（验收样例 0.797 → 0.812）。

**3.5.3 指纹相似度**：`simhash_similarity(a,b) = 1 − 汉明距离 / 64`。相似文本指纹大部分位一致，相似度趋近 1；无关文本位随机，相似度趋近 0.5。

**边界处理**：空文本/纯空白 → 全 0 指纹；无词元但有内容（如纯标点"!!!"）→ 退化为对原文的确定性 FNV-1a 哈希，避免不同噪声串共用全 0 指纹导致相似度误判为 1.0。

**阈值选择依据**：重复检测阈值 `SIMHASH_SIM_THRESHOLD = 0.8`——要求指纹至少 80% 的位一致才判定"疑似同一任务"。依据：(1) 同义改写文本实测相似度 > 0.8，无关文本 < 0.7，0.8 处于显著间隔带；(2) 0.797 → 0.812 的验收样例证明加权投票后同义改写稳定越阈；(3) 任务标题为短文本，64 位指纹对少量词差异敏感，0.8 兼顾召回与精度。

**复杂度**：单文本 O(T·64)（T 为词元数），任务量级几十~几百，全量计算可接受。

### 3.6 组合检索算法

**原理**：FTS5 的 `unicode61` 分词对中文不友好（整句被当作一个 token），因此检索采用 **LIKE 中文子串主通道 + FTS5 英文加分 + 字段加权排序** 的组合策略。

**3.6.1 查询归一化（`_normalize_query`）**：按序剔除 15 种口语填充词（"上次那个/帮我找一下/有没有/的结果…"，先长后短避免残留）→ 去掉助词"的" → 压缩空白 → 去除句尾语气词（了吗呢吧啊）；空结果回退原文。

**3.6.2 双通道召回**：
- **LIKE 主通道**：将查询拆为"整体 + 空白/标点分词"若干词（长度 ≥ 2），对 `path/name/summary/detail/tags/source_hint` 六字段做子串匹配——中文业务词与仅存在于会话的意图词（source_hint）均可命中；
- **FTS5 加分通道**：提取查询中 ASCII 词元（长度 ≥ 2，最多 8 个），构造 `"tok1" OR "tok2"…` MATCH 表达式，命中文件基础加分 8.0（用 bm25 排序取候选）。

**3.6.3 字段加权排序**：

| 字段 | name | summary | tags | source_hint | path | detail |
|------|------|---------|------|-------------|------|--------|
| 权重 | 5 | 4 | 3 | 2 | 2 | 1 |

每个 LIKE 词在命中字段上累加字段权重作为文件得分；两通道得分合并，取 top N（默认 30，每通道候选上限 limit×4 防漏）。得分即"命中字段越多/越靠前分数越高"，名称为最权威命中信号。

**语义检索预留**：`semantic=True` 且 embedding 未配置时，返回关键词结果并标注 `semantic='unavailable'`，绝不报错。

**复杂度**：LIKE 全表扫描 O(N)（N 为文件数，本地单机 SQLite 毫秒级）；FTS5 索引检索 O(log N)。对本地台账规模（数百至数万文件）可接受。

### 3.7 重复任务检测算法

**原理**：检索时对查询与历史任务标题计算 SimHash 指纹相似度，相似度 ≥ `SIMHASH_SIM_THRESHOLD = 0.8` 的历史任务纳入"疑似跑过"提示，帮助用户避免重复劳动。

**判定流程**（`find_related_tasks` / `find_suspected_duplicates`）：
1. 查询归一化后，对全部历史任务（按 started_at 倒序）逐一计算：
   - **LIKE 命中**：标题或目录路径含查询子串 → `match_type='like'`（主通道，优先展示）；
   - **SimHash 命中**：无 LIKE 命中但 `simhash_similarity(查询, 标题) ≥ 0.8` → `match_type='simhash'`（辅助通道，按相似度降序）；
2. LIKE 命中按时间倒序、SimHash 命中按相似度降序合并，取前 5 条提示；
3. `find_suspected_duplicates` 仅返回 SimHash 命中的疑似重复项（提示更聚焦）。

**复杂度**：O(M·T·64)，M 为任务数（几十~几百），每次检索全量计算可接受。

## 4. 关键参数配置表

以下参数均取自代码默认值（`ledger/config.py`、`agent_detect.py`、`search.py`、`similarity.py`、`session_parser.py` 等）：

| 参数 | 值 | 作用域 | 说明 |
|------|-----|--------|------|
| MAX_FILES_PER_DIR | 300 | 探测 | 每工具目录最多收集的会话文件数 |
| 会话文件排序 | mtime 倒序 | 探测 | 最新会话优先 |
| raw_text 采样上限 | 2000 行 / 100,000 字符 | 解析 | 防内存膨胀 |
| DF 过滤占比阈值 | 0.6（60%） | 意图 | 超过该比例 session 的英文词判为噪声 |
| DF 过滤最小条数 | 3 | 意图 | 小语料保护 |
| 意图词 top_n | 6 | 意图 | 每 session 保留意图词数 |
| source_hint 词数上限 | 12 | 注入 | 防 source_hint 膨胀 |
| cluster.window_minutes | 120 | 聚类 | 时间窗 |
| cluster.min_similarity | 0.55 | 聚类 | 跨目录合并阈值 |
| name_prefix_weight / keyword_weight / embed_weight | 0.5 / 0.5 / 0.0 | 聚类 | 多信号权重 |
| same_dir_strong | True | 聚类 | 同目录强信号直接同簇 |
| session_merge_enabled | False | 聚类 | 跨 session 自动合并默认关闭 |
| session_merge_similarity | 0.35 | 聚类 | 跨 session 意图词 Jaccard 阈值 |
| 任务标题长度上限 | 40 字符 | 聚类 | 标题/目标截断 |
| SIMHASH_SIM_THRESHOLD | 0.8 | 重复检测 | 指纹相似度阈值 |
| 指纹位数 / 词元权重 | 64 / 2·1 | 相似度 | FNV-1a 加权投票 |
| FIELD_WEIGHT | name5/summary4/tags3/source_hint2/path2/detail1 | 检索 | 字段加权 |
| FTS5 命中基础分 | 8.0 | 检索 | 英文加分通道 |
| 检索结果上限 / 候选倍数 | 30 / limit×4 | 检索 | 每通道候选上限 |
| MAX_CONTENT_SIZE / MAX_INDEX_SIZE | 100MB / 2GB | 扫描 | 超限不读内容/不登记 |
| 文件指纹采样 | sha1(前 8KB+size+mtime) | 扫描 | 三者全等才判未变 |
| 扫描跳过目录 | 23 类（.git/node_modules/venv…） | 扫描 | 与配置中心统一 |
| sessions 幂等键 | UNIQUE(tool, session_id) | 存储 | 同会话只入库一次 |
| 关联时间窗 | ±120 分钟 | 回填 | [started−w, ended+w] |

## 5. 算法效果与性能指标

### 5.1 真实数据效果（演示库 demo.db，schema v5）

| 指标 | 数值 |
|------|------|
| 已入库会话总数 | 118（Codex 85 / Grok 24 / CodeBuddy 8 / ChatGPT 1） |
| 索引文件总数 | 488 |
| 自动任务数 | 14（全部 kind='auto'） |
| 已关联 session 的文件 | 224（文件-会话关联率 45.9%） |
| AI 产出标记文件 | 148（ai_likely=1，启发式仅标记不过滤） |

效果验证：24 个 Grok 会话、85 个 Codex rollout 全部正确解析入库；Grok 的 `<user_query>` 剥壳与 URL 编码 cwd 解码、Codex 的 `response_item/session_meta` 多 schema 提取均通过专项测试；Codex 系统注入清洗后任务标题恢复为真实意图词（历史污染样例 `app;action;string;confirmation` 不再出现）。

### 5.2 检索准确率

- 中文查询 `抖音数据清洗`：命中文件在 name(5) + summary(4) 双字段命中，得分 ≥ 9 排首位；
- 口语查询 `上次那个抖音数据清洗的结果`：归一化后等价于 `抖音数据清洗`，正确命中；
- 英文查询 `report`：FTS5 通道命中 `report_analysis.md`；
- SimHash 重复检测：同义改写标题相似度 > 0.8 命中，无关标题 < 0.7 不命中，判别间隔清晰（`test_similarity.py` 覆盖）。

### 5.3 测试覆盖

- 自动化测试 **231 项通过、3 项跳过**（234 项收集），覆盖：探测/解析/意图净化/聚类/相似度/检索/存储/归档/Web 全链路；
- QA 场景驱动测试（`test_qa_session_scenarios.py`）：单 session 跨多 workdir、无产出 session、老库迁移、坏 JSON 行容错、中文路径/GBK 编码、海量 session 限量保护、归档后 session 关系保持等 18 类场景；
- 防回归专项：Codex 注入污染（`test_codex_injection.py`）、SimHash 跨进程确定性、FTS 触发器空转验证。

### 5.4 复杂度总览

| 算法 | 时间复杂度 | 说明 |
|------|-----------|------|
| 工具探测 | O(F log F)，F ≤ 300 | 单目录毫秒级 |
| 会话解析 | O(L)，L=行数 | 单文件线性扫描 |
| 意图提取 | O(P·T) | 逐 prompt 分词计数 |
| 任务聚类 | O(N log N) + O(N·K) | N 文件数，K 簇数 |
| SimHash 指纹 | O(T·64) | 常数级位运算 |
| 组合检索 | O(N) LIKE + O(log N) FTS | 本地 SQLite 毫秒级 |
| 重复检测 | O(M·T·64) | M 任务数（几十~几百） |

总体结论：系统任务/文件量级为本地个人规模（数百~数万），全部算法在单机毫秒~秒级完成；对全量任务检索重复项采用 O(n) 全量计算策略，n 为任务数（小），可接受且实现简单、结果确定。

## 6. 技术创新点

1. **跨工具统一会话模型**：7 类 AI 工具、3 种文件格式、4 种 schema 形态归一为统一 `SessionRecord`/sessions 表模型，`UNIQUE(tool, session_id)` 天然幂等，重复扫描不产生脏数据。
2. **中文友好检索**：规避 FTS5 中文分词短板，以 LIKE 中文子串为主通道 + 字段加权排序；口语化查询归一化（去填充词/助词/语气词）使"大白话"检索可用。
3. **确定性 SimHash**：自实现 FNV-1a 64 位哈希替代内置 `hash()`（随机盐跨进程不稳定），指纹可复现、可测试；词元加权（内容词 2 / 功能字 1）显著提升同义改写识别率。
4. **注入内容防御性清洗**：解析层 XML 注入块剥离（仅剥完整闭合块、保留块后真实内容）+ 意图层四级噪声过滤（停用词/评测词/用户模式/语料级 DF），双保险杜绝系统注入污染任务标题。
5. **幂等聚类与保守策略**：session 为权威信号、弱信号保持未归类、跨 session 合并默认关闭、人工操作为唯一高权限路径——自动与人工纠错互不干扰，重复执行结果一致。
6. **语料级 DF 噪声过滤**：按"词出现在多少条 session"判定环境/评测噪声（阈值 0.6 + 最小条数 3 双条件），比静态停用词更通用，且只滤英文词、保护中文业务词，零第三方分词依赖。

## 7. 质量保障

- **测试体系**：231 项自动化测试 + 3 项跳过，覆盖 18 类 QA 场景（见 5.3），全部在 CI 可复现；
- **数据隔离**：演示/测试使用独立数据库（fixtures/demo.db），绝不触碰用户 `~/.ledger`；
- **容错设计**：目录不可读、JSON 损坏、LLM 不可用等异常全部优雅降级（跳过/空结果/规则引擎兜底），单文件错误绝不中断扫描；
- **防回归**：注入清洗、SimHash 确定性、FTS 触发器空转等均有专项回归测试；迁移使用幂等 DDL（PRAGMA 查列 + IF NOT EXISTS），禁止手改库。

## 8. 部署与运行环境

- **运行环境**：Python 3.10+（实测 3.13），跨平台（macOS / Unix / Windows，含网络映射盘支持）；
- **存储**：SQLite（WAL 模式 + 外键约束），数据本地化 `~/.ledger/`（LEDGER_HOME 可覆盖）；归档库 `~/.ledger/vault/`；
- **部署形态**：CLI 命令（ledger init/add/discover/scan/find/tasks/sessions/link/archive/serve）+ 本地 Web 面板（FastAPI，默认端口 8765），单机部署零外部依赖；
- **扫描模式**：默认只读扫描，隐藏目录/依赖目录自动跳过，文件指纹增量（sha1 前 8KB+size+mtime），重复扫描秒级完成；
- **可选增强**：LLM 摘要（OpenAI 兼容 API，未配置自动降级规则引擎）、Embedding 语义检索（接口预留，未配置自动降级关键词模式并标注不可用）。
