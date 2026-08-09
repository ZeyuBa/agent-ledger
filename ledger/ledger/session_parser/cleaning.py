"""注入清洗（域 C）：剥离 agent 工具收进 role=user 消息的内部系统注入。

解析层主修复：Codex / CodeBuddy / Grok 会把系统注入收进 role=user 消息，
若整体进入 prompts 会污染意图词与任务标题（真实 bug：任务 #13 app;action;string;confirmation）。

被 `parsing._parse_jsonl_file` 调用（入库前清洗 prompts），与意图提取无关。
"""
from __future__ import annotations

import re

# 内部注入块前缀：agent 工具以 XML 标签包裹的系统注入，非真实用户意图。
# **全部小写**：`_clean_injected_prompt` 用 `low.lower()` 比较（大小写不敏感），
# 大写前缀（如 <INSTRUCTIONS>）会永远匹配不上，导致注入块漏网（QA Round 1 发现）。
# - 既有（迭代 1）：CodeBuddy system-reminder / 命令回显、Grok user_info / git_status 环境快照；
# - 本次新增（Codex）：<skill> SKILL.md 全文、<INSTRUCTIONS> AGENTS.md 指令、<environment_context>
#   环境快照、<codex_internal_context> 线程目标、<in-app-browser-context> 浏览器状态、
#   <turn_aborted> 中断通知、<recommended_plugins> 插件推荐、<app-context>/<permissions>/<collaboration_mode>
#   /<plugins_instructions>/<skills_instructions> 开发者提示。
# 注：<user_query>（Grok 真实查询外壳）不在此列——它在 _extract_line 形态 D 已剥壳，
#     这里兜底时若再遇 <user_query> 由 _strip_xml_blocks 剥壳保留内部真实内容。
_INJECT_PREFIXES = (
    "<system-reminder", "<command-name", "<local-command", "<command-output",
    "<command-result", "<user_info", "<git_status", "<skill", "<instructions",
    "<environment_context", "<codex_internal_context", "<in-app-browser-context",
    "<turn_aborted", "<recommended_plugins", "<app-context", "<permissions",
    "<collaboration_mode", "<plugins_instructions", "<skills_instructions",
)

# Codex 元数据头（无 XML 包裹但为系统注入，非真实用户意图）：AGENTS.md 指令全文、
# Response annotations（Codex 把选中片段回注给用户当批注，非真实提问）。
_INJECT_HEADERS = ("# agents.md instructions", "# response annotations")

# XML 开标签：<tag ...>（标签名小写字母开头，可含 - / _，后接属性或直接 >）
_XML_OPEN_TAG_RE = re.compile(r"^<\s*([a-zA-Z][\w\-]*)(?:\s[^>]*)?>")
# Codex skill 引用链接：[$skill:name](path)（会话自动注入，非真实用户输入）
_SKILL_LINK_RE = re.compile(r"^\[\$[^\]]+\]\([^)]*\)")
# 真实查询容器标签：剥壳**保留内部内容**（Grok <user_query>…真实查询…</user_query>），
# 而非像注入块那样整块剥离。
_INJECT_UNWRAP_TAGS = frozenset({"user_query"})


def _strip_xml_blocks(text: str) -> str:
    """剥离开头连续的 XML 注入块（<tag>...</tag>），返回剩余文本（strip 后，可空）。

    - 仅剥离**完整闭合**的块（以 <tag...> 开头、含对应 </tag>），块后的真实内容保留：
      "<in-app-browser-context>…</in-app-browser-context>\\n\\n## My request for Codex:…"
      → 剥离后保留 "## My request for Codex:…"（真实用户请求不被误删）；
      "<image name=[Image #1]>\\n</image>\\n[Image #1] 视频长这样…" → 保留 "[Image #1] 视频长这样…"；
    - 容器标签（<user_query>）剥壳保留内部真实内容，不整块剥离；
    - 连续块循环剥离，块间允许空白/换行（每次匹配前 lstrip，避免 `^` 锚定被前导空白卡住）：
      "<skill>…</skill>\\n<environment_context>…</environment_context>\\n真实内容"
      → 两个注入块依次剥除，保留 "真实内容"；
    - 用户手打 XML 文档（<xml>…</xml> 整段）被剥属可接受误判（真实输入一般不以 '<' 开头）。
    """
    remaining = text
    while True:
        remaining = remaining.lstrip()
        if not remaining:
            return ""
        m = _XML_OPEN_TAG_RE.match(remaining)
        if not m:
            break
        tag = m.group(1)
        close = f"</{tag}>"
        end = remaining.find(close)
        if end == -1:
            break  # 无闭合标签：不是完整注入块（可能是真实代码片段），保留
        if tag.lower() in _INJECT_UNWRAP_TAGS:
            # 容器标签：剥壳保留内部内容
            return remaining[m.end():end].strip()
        remaining = remaining[end + len(close):]
        if not remaining.strip():
            return ""
    return remaining.strip()


def _clean_injected_prompt(text: str) -> str:
    """清洗 user 消息中的内部系统注入，返回应入库的提示文本（'' 表示整条为注入，跳过）。

    解析层主修复（同类问题第二次：Codex skill 注入）。策略：
    1. 剥离开头连续的 XML 注入块（<skill>/<INSTRUCTIONS>/<environment_context>/…），
       块后的真实用户内容保留；
    2. 剥离后若剩余仍以已知注入前缀开头（无闭合标签的命令回显等）→ 整条跳过；
    3. Codex 元数据头（# AGENTS.md instructions / # Response annotations）→ 整条跳过；
    4. 剥除开头的 [$skill](path) 引用链接（Codex 会话自动注入），链接后真实内容保留；
    5. 其余为真实用户输入，原样返回。
    """
    s = text.strip()
    if not s:
        return ""
    remaining = _strip_xml_blocks(s)
    if not remaining:
        return ""
    low = remaining.lower()
    if low.startswith(_INJECT_PREFIXES):
        return ""
    if low.startswith(_INJECT_HEADERS):
        return ""
    while remaining.startswith("[$"):
        m = _SKILL_LINK_RE.match(remaining)
        if not m:
            break
        remaining = remaining[m.end():].strip()
        if not remaining:
            return ""
    return remaining
