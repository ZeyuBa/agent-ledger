"""会话解析：把 agent 工具会话/历史文件解析为 SessionRecord（只读、容错）。

接口预留 #5（裁剪文档 §3）的可用化：`parse_session_history(session_dir, format)`。

支持格式：
- "json"（CodeBuddy sessions 元数据）：只取 cwd/startedAt，prompts 为空（如实）
- "jsonl"（会话全文）：Claude Code projects / CodeBuddy projects / Codex rollout，
  多 schema 通用提取：
  * 用户消息文本 → prompts
  * assistant 的 tool_use（Write/Edit/Read 等）→ files（file_path / notebook_path）
  * 行内/会话级 cwd → SessionRecord.cwd
- "codebuddy_history"（~/.codebuddy/history.jsonl）：display 字段即用户输入 → prompts

容错（硬约束）：解析失败的 session 文件跳过不中断；单行 JSON 损坏忽略；
绝不修改 agent 工具自身文件（只读）。
"""
from __future__ import annotations

import json
import re
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .agent_detect import AgentTool


@dataclass
class SessionRecord:
    """单条会话上下文：工具 + 会话标识 + 工作目录 + 起始/结束时间 + 用户输入 + 涉及文件。

    字段说明（session 模型重构设计 §4）：
    - ended_at：会话最后活动时间（jsonl 末行时间，可空；与 started_at 同为 'YYYY-MM-DD HH:MM:SS'）
    - source_file：来源会话文件路径（溯源/损坏定位）
    - format：json / jsonl / codebuddy_history（决定入库与回填时的解析方式）
    """

    tool: str = ""
    session_id: str = ""
    cwd: str = ""
    started_at: str = ""
    ended_at: str = ""
    prompts: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    raw_text: str = ""
    source_file: str = ""
    format: str = "jsonl"


def _to_iso(ts) -> str:
    """时间戳 → 'YYYY-MM-DD HH:MM:SS'（支持 ms/s 纪元与 ISO 字符串；失败返回 ''）。"""
    if ts is None:
        return ""
    if isinstance(ts, (int, float)):
        try:
            secs = ts / 1000.0 if ts > 10_000_000_000 else float(ts)
            return datetime.fromtimestamp(secs).strftime("%Y-%m-%d %H:%M:%S")
        except (OverflowError, OSError, ValueError):
            return ""
    if isinstance(ts, str):
        s = ts.strip()
        if not s:
            return ""
        return s[:19].replace("T", " ")
    return ""


@dataclass
class _LineInfo:
    """单行 JSON 提取结果（跨 schema 的中间表示）。"""

    role: str = ""
    text: str = ""
    file_paths: list[str] = field(default_factory=list)
    cwd: str = ""
    session_id: str = ""
    timestamp: str = ""


def _collect_tool_file(block: dict, info: _LineInfo) -> None:
    """从 tool_use / tool_call block 收集涉及文件（file_path / notebook_path / path）。"""
    inp = block.get("input")
    if not isinstance(inp, dict):
        return
    for key in ("file_path", "notebook_path", "path"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            info.file_paths.append(val.strip())
            return


def _extract_line(obj: dict) -> _LineInfo:
    """从单行 JSON 对象提取结构化信息（兼容 Claude Code / CodeBuddy / Codex 等 schema）。"""
    info = _LineInfo()
    typ = obj.get("type")
    role = obj.get("role")
    if isinstance(role, str):
        info.role = role
    if isinstance(obj.get("cwd"), str):
        info.cwd = obj["cwd"]
    if isinstance(obj.get("sessionId"), str):
        info.session_id = obj["sessionId"]
    info.timestamp = _to_iso(obj.get("timestamp"))

    # 形态 A：Claude Code 风格 {"type":"user"|"assistant","message":{...}}
    if typ in ("user", "assistant", "system") and isinstance(obj.get("message"), dict):
        msg = obj["message"]
        if isinstance(msg.get("role"), str) and not info.role:
            info.role = msg["role"]
        content = msg.get("content")
        if isinstance(content, str):
            if info.role in ("user", "system"):
                info.text = content
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    info.text += str(block.get("text", "")) + "\n"
                elif btype == "tool_use":
                    _collect_tool_file(block, info)
        if not info.cwd and isinstance(obj.get("cwd"), str):
            info.cwd = obj["cwd"]

    # 形态 B：OpenAI/CodeBuddy 风格 {"role":"user","content":[{type:input_text,text}]}
    elif isinstance(obj.get("content"), list) and info.role:
        for block in obj["content"]:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype in ("input_text", "text"):
                info.text += str(block.get("text", "")) + "\n"
            elif btype == "tool_use":
                _collect_tool_file(block, info)
    elif isinstance(obj.get("content"), str) and info.role in ("user", "assistant"):
        info.text = obj["content"]

    # 形态 D：Grok (xAI) 风格 {"type":"user"|"assistant",...}
    # （无 role 字段，type 即角色；user 的 content 是 text block 列表，
    #   assistant 的 content 多为空串且带 tool_calls；system 行是系统提示，跳过文本）
    elif (
        typ in ("user", "assistant")
        and not info.role
        and (isinstance(obj.get("content"), list) or obj.get("tool_calls"))
    ):
        info.role = typ
        content = obj.get("content")
        if isinstance(content, list):
            texts: list[str] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    texts.append(str(block.get("text", "")))
            info.text = "\n".join(texts)
        elif isinstance(content, str):
            info.text = content
        # Grok 真实用户查询包在 <user_query>...</user_query> 内：去掉外壳保留真实意图
        if info.role == "user":
            m = re.search(r"<user_query>(.*?)</user_query>", info.text, re.S)
            if m:
                info.text = m.group(1).strip()
        # Grok assistant tool_calls：{name, arguments:"{...}"} 提取涉及文件
        for tc in obj.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            args = tc.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except (json.JSONDecodeError, ValueError):
                    args = None
            if isinstance(args, dict):
                for key in ("file_path", "notebook_path", "path", "target_file"):
                    val = args.get(key)
                    if isinstance(val, str) and val.strip():
                        info.file_paths.append(val.strip())
                        break

    # 形态 C：Codex rollout（response_item / session_meta）
    if typ == "response_item" and isinstance(obj.get("payload"), dict):
        payload = obj["payload"]
        ptype = payload.get("type")
        if ptype == "message":
            if isinstance(payload.get("role"), str):
                info.role = payload["role"]
            content = payload.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") in ("input_text", "text"):
                        info.text += str(block.get("text", "")) + "\n"
        elif ptype in ("function_call", "custom_tool_call"):
            args = payload.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except (json.JSONDecodeError, ValueError):
                    args = None
            if isinstance(args, dict):
                for key in ("file_path", "notebook_path", "path"):
                    if isinstance(args.get(key), str):
                        info.file_paths.append(args[key])
                        break
    elif typ == "session_meta" and isinstance(obj.get("payload"), dict):
        payload = obj["payload"]
        if isinstance(payload.get("cwd"), str):
            info.cwd = payload["cwd"]
        if isinstance(payload.get("id"), str):
            info.session_id = payload["id"]
        if not info.timestamp:
            info.timestamp = _to_iso(payload.get("timestamp"))
    return info


def _decode_grok_cwd(path: Path) -> str:
    """从 Grok 会话文件路径解码 cwd：sessions 目录以下第一层都是 URL 编码的 cwd。

    支持两种结构（以父目录是否为 sessions 根目录区分）：
    - 两层：sessions/<编码cwd>/<uuid>/chat_history.jsonl → 祖父目录是编码 cwd；
    - 扁平：sessions/<编码cwd>/chat_history.jsonl         → 父目录即编码 cwd。
    """
    try:
        p = Path(path)
        if p.parent.parent.name == "sessions":
            # 扁平兜底：父目录直接是编码 cwd 目录
            return urllib.parse.unquote(p.parent.name)
        # 两层结构：父目录是 uuid，祖父目录是编码 cwd 目录
        return urllib.parse.unquote(p.parent.parent.name)
    except (IndexError, ValueError, OSError):
        return ""


# ---------------------------------------------------------------------------
# 内部注入清洗（解析层主修复）：Codex / CodeBuddy / Grok 会把系统注入收进 role=user 消息，
# 若整体进入 prompts 会污染意图词与任务标题（真实 bug：任务 #13 app;action;string;confirmation）。
# ---------------------------------------------------------------------------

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


def _parse_jsonl_file(path: Path, tool: str = "") -> list[SessionRecord]:
    """解析 jsonl 会话全文（Claude Code / CodeBuddy projects / Codex rollout / Grok chat_history）。"""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    builders: dict[str, dict] = {}
    order: list[str] = []
    default_sid = ""  # 文件内首个出现的 session_id：后续无 session_id 的行归入它（如 Codex rollout）
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue  # 单行损坏跳过，不中断
        if not isinstance(obj, dict):
            continue
        info = _extract_line(obj)
        if info.session_id and not default_sid:
            default_sid = info.session_id
        # Grok JSONL 无 sessionId 字段：回退到 UUID 目录名（path.parent.name），
        # 而非文件名 chat_history（否则所有会话都叫 chat_history）
        fallback_sid = path.parent.name if tool == "grok" else path.stem
        sid = info.session_id or default_sid or fallback_sid
        if sid not in builders:
            builders[sid] = {
                "cwd": "",
                "started_at": "",
                "ended_at": "",
                "prompts": [],
                "files": [],
                "raw": [],
            }
            order.append(sid)
        rec = builders[sid]
        if info.cwd and not rec["cwd"]:
            rec["cwd"] = info.cwd
        if tool == "grok" and not rec["cwd"]:
            # Grok JSONL 无 cwd 字段：从 URL 编码的会话目录名解码
            rec["cwd"] = _decode_grok_cwd(path)
        if info.timestamp and (not rec["started_at"] or info.timestamp < rec["started_at"]):
            rec["started_at"] = info.timestamp
        if info.timestamp and info.timestamp > rec["ended_at"]:
            rec["ended_at"] = info.timestamp
        if info.role == "user" and info.text.strip():
            # 清洗内部系统注入（CodeBuddy system-reminder / 命令回显、Grok user_info /
            # git_status 环境快照、Codex skill / AGENTS.md / environment_context 等），
            # 非真实用户意图；清洗后为空则跳过，否则保留（含注入块后的真实内容）
            text = _clean_injected_prompt(info.text)
            if not text:
                continue
            rec["prompts"].append(text)
        for f in info.file_paths:
            if f and f not in rec["files"]:
                rec["files"].append(f)
        if len(rec["raw"]) < 2000:  # raw_text 采样上限，防内存膨胀
            rec["raw"].append(line)

    result: list[SessionRecord] = []
    for sid in order:
        rec = builders[sid]
        result.append(
            SessionRecord(
                tool=tool,
                session_id=sid,
                cwd=rec["cwd"],
                started_at=rec["started_at"],
                ended_at=rec["ended_at"],
                prompts=rec["prompts"],
                files=rec["files"],
                raw_text="\n".join(rec["raw"])[:100000],
                source_file=str(path),
                format="jsonl",
            )
        )
    return result


def _parse_json_metadata_file(path: Path, tool: str = "") -> SessionRecord | None:
    """解析会话元数据 json（如 CodeBuddy sessions/*.json：仅 cwd/startedAt，无对话全文）。"""
    try:
        obj = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    sid = str(obj.get("sessionId") or obj.get("id") or path.stem)
    return SessionRecord(
        tool=tool,
        session_id=sid,
        cwd=str(obj.get("cwd") or ""),
        started_at=_to_iso(obj.get("startedAt") or obj.get("started_at") or obj.get("timestamp")),
        ended_at="",  # 元数据格式无对话全文，如实留空
        prompts=[],
        files=[],
        raw_text=json.dumps(obj, ensure_ascii=False)[:100000],
        source_file=str(path),
        format="json",
    )


def _parse_history_file(path: Path, tool: str = "") -> list[SessionRecord]:
    """解析 ~/.codebuddy/history.jsonl：{display, project, timestamp} → 按 project 聚合。"""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    groups: dict[str, dict] = {}
    order: list[str] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        display = obj.get("display")
        if not isinstance(display, str) or not display.strip():
            continue
        display = display.strip()
        if display.startswith("/"):  # 斜杠命令（/status /clear 等）非真实任务意图
            continue
        project = obj.get("project") or ""
        key = project if project else "(unknown)"
        if key not in groups:
            groups[key] = {"prompts": [], "ts": []}
            order.append(key)
        groups[key]["prompts"].append(display)
        ts = _to_iso(obj.get("timestamp"))
        if ts:
            groups[key]["ts"].append(ts)

    result: list[SessionRecord] = []
    for key in order:
        g = groups[key]
        result.append(
            SessionRecord(
                tool=tool,
                session_id=f"history:{abs(hash(key)) % (10**8):08d}",
                cwd=key if key != "(unknown)" else "",
                started_at=min(g["ts"]) if g["ts"] else "",
                ended_at=max(g["ts"]) if g["ts"] else "",
                prompts=g["prompts"],
                files=[],
                raw_text="\n".join(g["prompts"])[:100000],
                source_file=str(path),
                format="codebuddy_history",
            )
        )
    return result


def parse_session_history(session_dir: Path, format: str) -> list[SessionRecord]:
    """按格式解析会话目录，返回 SessionRecord 列表（失败跳过，绝不抛出）。

    - format="json"               会话元数据（CodeBuddy sessions）
    - format="jsonl"              会话全文（Claude Code / CodeBuddy projects / Codex rollout）
    - format="codebuddy_history"  用户输入历史（~/.codebuddy/history.jsonl）
    """
    d = Path(session_dir)
    if not d.exists():
        return []
    records: list[SessionRecord] = []
    try:
        if format == "json":
            files = sorted(d.glob("*.json")) if d.is_dir() else ([d] if d.is_file() else [])
            for f in files:
                rec = _parse_json_metadata_file(f, tool="")
                if rec is not None:
                    records.append(rec)
        elif format == "codebuddy_history":
            files = [d / "history.jsonl"] if d.is_dir() else ([d] if d.is_file() else [])
            for f in files:
                if f.is_file():
                    records.extend(_parse_history_file(f, tool=""))
        else:  # jsonl
            files = sorted(d.rglob("*.jsonl")) if d.is_dir() else ([d] if d.is_file() else [])
            for f in files:
                records.extend(_parse_jsonl_file(f, tool=""))
    except OSError:
        return records
    return records


def parse_agent_tool(tool: "AgentTool") -> list[SessionRecord]:
    """便捷：解析 AgentTool 的会话文件清单，并给每条记录打上工具名。"""
    if not tool.session_files:
        return []
    records: list[SessionRecord] = []
    for f in tool.session_files:
        if tool.format == "json":
            rec = _parse_json_metadata_file(f, tool=tool.name)
            if rec is not None:
                records.append(rec)
        elif tool.format == "codebuddy_history":
            records.extend(_parse_history_file(f, tool=tool.name))
        else:
            records.extend(_parse_jsonl_file(f, tool=tool.name))
    return records


def parse_all_tools(tools: list["AgentTool"]) -> list[SessionRecord]:
    """便捷：解析多个 AgentTool，返回扁平记录列表。"""
    records: list[SessionRecord] = []
    for t in tools:
        records.extend(parse_agent_tool(t))
    return records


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
