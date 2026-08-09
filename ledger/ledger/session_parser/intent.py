"""意图提取（域 B）：规则版中文/英文分词 + 停用词过滤 + 文档频率噪声过滤。

与解析（parsing）解耦：只消费 SessionRecord 的 prompts 字段，无其他数据依赖。
供 session_store / discover / link_sessions 等下游复用。
"""
from __future__ import annotations

import re
from collections import Counter

from .parsing import SessionRecord

# ---------------------------------------------------------------------------
# 意图提取（规则版：中文/英文分词 + 停用词过滤 + 高频词）
# ---------------------------------------------------------------------------

# 停用词：功能词/通用任务词（领域词如"抖音/清洗/订单"保留，作为意图关键词）
_STOPWORDS_ZH = frozenset(
    """
    的 了 和 与 在 是 有 我 你 他 她 它 我们 你们 他们 这 那 个 一个 一下 请 帮 把
    用 对 做 写 让 给 要 会 能 可以 需要 应该 可能 看看 帮我 给我 现在 然后 最后
    先 再 并 及 或 等 如果 因为 所以 但是 而 之 其 且 若 虽 然 故 则 从 向 往 到 于
    进行 以及 相关 基于 通过 根据 对于 关于 一些 什么 怎么 如何 为什么 是否 没有
    不是 还有 应该 非常 比较 更 最 很 都 也 就 才 输出 结果 数据 文件 脚本 目录 路径
    内容 部分 这个 那个 看到 打开 创建 生成 使用 查看 分析 处理 检查 完成 任务 问题
    需要 说明 报告 列表 记录 信息 情况 方式 方法 步骤 代码 程序 应用 项目 目录 文件夹
    """.split()
)

_STOPWORDS_EN = frozenset(
    """
    the a an and or for of to in on at is are was were be been do does did can could should
    would will please help me my your you i we they he she it this that with from by as if
    then now need want write create make use using file files script data result results
    output code python new not goal work state blocked objective skill skills them their
    user users md which what when where how who why all any some more most other such only
    also just very really about into over under again further once here there each both few
    own same so than too very s t can will just don now
    """.split()
)

_STOPWORDS = _STOPWORDS_ZH | _STOPWORDS_EN

# 单字功能词（用于过滤中文二元组中的噪声，如"把抖"中的"把"）
_STOPWORDS_ZH_SINGLE = frozenset(
    "的了和在是有我你他她它这那个一下请帮把用对做写让给要会能从向往到于被先再并及或等之其且若虽"
    "然故则也都就才很更最而只又还没不很也"
)

# Codex / agent 评测与系统注入噪声（AGENTS.md、permissions、评估文本等，非真实用户任务意图）。
# 与文档频率过滤配合：这里只放**明确**的环境/评测词；其余高频环境词由语料级 DF 过滤覆盖。
# 迭代 3 新增（同类问题第二次：Codex skill/线程目标注入）——仅放与已知注入模板强关联的词，
# 保守起见**不放** app/action/string/await/number/status/complete/current 等常见技术词
# （"app 开发"/"git status" 等真实查询可能用到）；注入文本在解析层已拦，这里是意图层兜底。
_EVAL_NOISE_EN = frozenset(
    """
    answer answers bad good no yes root instructions agent agents shell zsh cwd
    environment environment_context context permissions approval approve approved
    confirmation completion evidence treat
    current_date permission_profile timezone filesystem workspace_roots turn_aborted
    codex_internal_context in_app_browser_context recommended_plugins sandbox_mode
    collaboration_mode plugins_instructions skills_instructions ambient_ui_state app_context
    """.split()
)

# 有信息量的英文词：即使文档频率很高（系统提示常客）也**保留**，作为真实任务意图词。
# 例：用户确实可能在浏览器/文档/编码/数据库类任务中提到这些词。
_PROTECTED_EN = frozenset(
    """
    codex coding browser chrome document documents python javascript typescript
    java golang rust sql docker git github ssh api cli json yaml html css react
    vue database sqlite postgres mysql redis excel csv xlsx pdf pptx png jpg
    debug deploy login auth web app frontend backend machine learning model
    training inference predict prediction pipeline notebook jupyter pandas numpy
    pytorch tensorflow server graph network topology config configuration schema
    migration refactor optimize performance benchmark metrics monitor
    """.split()
)

# 用户名（如 a1-6）与日期（如 2026-07-12）模式：路径/系统文本分词混入，无任务信息量
_USERNAME_RE = re.compile(r"^[a-z][a-z0-9]*-[a-z0-9]+$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-]{1,}")


def _is_static_noise(tok: str) -> bool:
    """静态噪声判定：评测/环境词 + 用户名/日期模式（不依赖语料，单条记录即可判定）。"""
    if tok in _EVAL_NOISE_EN:
        return True
    return bool(_USERNAME_RE.match(tok) or _DATE_RE.match(tok))


def _is_noise_token(tok: str, noise_words: frozenset[str] | None = None) -> bool:
    """词元是否噪声：静态噪声（评测/用户名/日期）或语料级文档频率噪声。"""
    if _is_static_noise(tok):
        return True
    if noise_words and tok in noise_words:
        return True
    return False


def clean_intent_string(
    intents: str, noise_words: frozenset[str] | None = None
) -> list[str]:
    """清洗已拼接的意图词串（';' 分隔）：过滤静态噪声（评测/用户名/日期）与可选语料级噪声。

    升级路径防御：老库 sessions.intents 可能存迭代 2 前的旧噪声值
    （如 "a1-6;answer;bad;good;root;五种"），在标题/主题生成处清洗后再使用，
    避免产出含噪声的任务标题。**只读清洗**，不修改 sessions 表存量值。
    返回过滤后的词列表（保持原顺序）。
    """
    words = [w.strip() for w in (intents or "").split(";") if w.strip()]
    return [w for w in words if not _is_noise_token(w, noise_words)]


def _document_frequency(records: list[SessionRecord]) -> Counter:
    """文档频率：每个词出现在**多少条** session 记录中（同记录内多次只计 1 次）。"""
    df: Counter = Counter()
    for rec in records:
        seen: set[str] = set()
        for prompt in rec.prompts:
            for tok in _tokenize(prompt):
                seen.add(tok)
        for tok in seen:
            df[tok] += 1
    return df


def corpus_noise_words(
    records: list[SessionRecord],
    df_threshold: float = 0.6,
    min_df_count: int = 3,
) -> frozenset[str]:
    """基于文档频率的语料级噪声词表（核心过滤器，比停用词表更通用）。

    出现在超过 ``df_threshold`` 比例的 session 中的**英文**词，多为环境/评测噪声
    （如 a1-6、answer、say、one、points……），非任务意图，予以过滤：
    - 只滤 ASCII 英文词：中文业务词（抖音/清洗/订单/销售）绝不误滤；
    - 保护有信息量词（_PROTECTED_EN）：codex/coding/browser/chrome/document 等保留；
    - 静态噪声（_is_static_noise）已在单条判定中处理，不重复进入词表；
    - 小语料保护：要求同时满足「占比 ≥ df_threshold **且** 出现 ≥ min_df_count 条」，
      避免 1-2 条记录时所有词都因占比 100% 被误滤。
    """
    n = max(1, len(records))
    df = _document_frequency(records)
    return frozenset(
        tok
        for tok, cnt in df.items()
        if cnt / n >= df_threshold
        and cnt >= min_df_count
        and re.fullmatch(r"[a-z][a-z0-9_\-]*", tok) is not None
        and tok not in _PROTECTED_EN
        and not _is_static_noise(tok)
    )


def _tokenize(text: str) -> list[str]:
    """规则分词：英文词元（小写）+ 中文相邻二字二元组（无需第三方分词库）。

    过滤：停用词、评测/环境噪声词、用户名（a1-6）与日期（2026-07-12）模式。
    中文业务词（抖音/清洗/订单）与有信息量英文词（codex/browser/document）保留。
    """
    tokens: list[str] = []
    for tok in _ASCII_TOKEN_RE.findall(text):
        low = tok.lower()
        if len(low) < 2:
            continue
        if low in _STOPWORDS or low in _EVAL_NOISE_EN:
            continue
        if _USERNAME_RE.match(low) or _DATE_RE.match(low):
            continue
        tokens.append(low)
    cjk = _CJK_RE.findall(text)
    for i in range(len(cjk) - 1):
        bigram = cjk[i] + cjk[i + 1]
        # 过滤停用词二元组；含单字功能词的二元组多为切分噪声（如"把抖"）
        if bigram in _STOPWORDS:
            continue
        if any(ch in _STOPWORDS_ZH_SINGLE for ch in bigram):
            continue
        tokens.append(bigram)
    return tokens


def extract_intent(records: list[SessionRecord], top_n: int = 6) -> dict[str, list[str]]:
    """从会话 prompts 提取意图关键词（规则版：分词 + 停用词 + 文档频率过滤 + 高频词）。

    返回 {workdir 路径 或 工具名: [关键词]}——key 优先取 SessionRecord.cwd，
    为空时回退工具名；供 link_session_context 注入 files.source_hint。

    文档频率过滤（核心）：出现在超过 60% session 中的英文词视为环境/评测噪声
    （a1-6、answer、say、one 等）直接滤除；中文业务词与有信息量英文词保留。
    """
    noise_words = corpus_noise_words(records)
    global_counter: Counter[str] = Counter()
    per_key: dict[str, Counter] = {}
    for rec in records:
        key = rec.cwd.strip() or rec.tool or rec.session_id or "(unknown)"
        if key not in per_key:
            per_key[key] = Counter()
        for prompt in rec.prompts:
            for tok in _tokenize(prompt):
                if _is_noise_token(tok, noise_words):
                    continue
                global_counter[tok] += 1
                per_key[key][tok] += 1

    result: dict[str, list[str]] = {}
    for key, cnt in per_key.items():
        scored = [
            (freq, global_counter[tok], tok)
            for tok, freq in cnt.items()
            if not tok.isdigit()
        ]
        # 排序：记录内频次优先，其次全局频次（高频词更可靠）
        scored.sort(key=lambda x: (-x[0], -x[1]))
        words = [tok for _, _, tok in scored[:top_n]]
        if words:
            result[key] = words
    return result


def extract_session_intent(
    rec: SessionRecord,
    top_n: int = 6,
    noise_words: frozenset[str] | None = None,
) -> list[str]:
    """从单个会话记录提取意图关键词（session 维度）。

    与 extract_intent 的区别：不再按 cwd/工具聚合，而是**逐 session** 统计高频词——
    同一目录多个 session 的意图词互不污染（session 模型重构设计 §8.2）。
    复用 _tokenize / 停用词，无第三方依赖；无 prompts 时返回 []。

    文档频率过滤：调用方应传入 ``corpus_noise_words(records)``（语料级噪声词表），
    未传时仅做静态过滤（评测词/用户名/日期）；过滤后为空时回退到去掉静态噪声
    后的 top1，保证每个有真实输入的 session 仍能产出意图词。
    """
    counter: Counter[str] = Counter()
    for prompt in rec.prompts:
        for tok in _tokenize(prompt):
            if _is_noise_token(tok, noise_words):
                continue
            counter[tok] += 1

    # 过滤后为空 → 回退到「仅去掉静态噪声」的候选（语料级 DF 噪声才可能被滤光，
    # 此时该 session 大概率全是环境文本；若仍无候选则如实返回 []）
    if not counter:
        for prompt in rec.prompts:
            for tok in _tokenize(prompt):
                if _is_static_noise(tok):
                    continue
                counter[tok] += 1

    scored = [(freq, tok) for tok, freq in counter.items() if not tok.isdigit()]
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [tok for _, tok in scored[:top_n]]
