"""会话解析（域 A）：把 agent 工具会话/历史文件解析为 SessionRecord（只读、容错）。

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

跨域依赖：入库前调用 `cleaning._clean_injected_prompt` 清洗 role=user 消息中的
内部系统注入（Codex/CodeBuddy/Grok 环境快照等），清洗后为空则跳过。
"""
from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from .cleaning import _clean_injected_prompt

if TYPE_CHECKING:
    from ..agent_detect import AgentTool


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
