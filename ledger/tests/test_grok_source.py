"""Grok (xAI) 数据源回归测试：目录探测（只收 chat_history.jsonl）+ 会话解析。

覆盖真实 Grok 目录结构：~/.grok/sessions/<URL编码cwd>/<uuid>/chat_history.jsonl。
QA 独立验收补充：特殊字符编码 cwd / 空 chat_history / 无 chat_history 的 uuid 目录 /
扁平结构兜底 cwd 解码（工程师已修复 _decode_grok_cwd 双层/扁平分支）。
"""
from __future__ import annotations

import json
import urllib.parse
from pathlib import Path

import pytest

from ledger.agent_detect import TOOL_DISPLAY, detect_agent_tools
from ledger.session_parser import parse_agent_tool


def _write_grok_session(
    base: Path,
    encoded_cwd: str,
    uuid: str,
    lines: list[dict],
) -> Path:
    """构造一个 Grok session 目录（URL 编码 cwd + UUID + chat_history.jsonl），返回文件路径。"""
    session_dir = base / ".grok" / "sessions" / encoded_cwd / uuid
    session_dir.mkdir(parents=True)
    f = session_dir / "chat_history.jsonl"
    f.write_text("\n".join(json.dumps(o, ensure_ascii=False) for o in lines) + "\n", encoding="utf-8")
    return f


def _grok_lines() -> list[dict]:
    """仿真实 Grok chat_history.jsonl 的会话行序列（system/user/reasoning/assistant/tool_result）。"""
    return [
        {"type": "system", "content": "You are Grok released by xAI. You are an interactive CLI tool..."},
        {
            "type": "user",
            "content": [{"type": "text", "text": "<user_info>\nOS Version: macos\nWorkspace Path: /Users/alice/proj\n</user_info>"}],
        },
        {
            "type": "user",
            "content": [{"type": "text", "text": "<user_query>\n把抖音订单数据清洗一下，输出清洗后的结果\n</user_query>"}],
        },
        {"type": "reasoning", "id": "r1", "summary": "plan", "status": "completed"},
        {
            "type": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call-1", "name": "read_file", "arguments": json.dumps({"target_file": "README.md"})},
                {"id": "call-2", "name": "write", "arguments": json.dumps({"file_path": "/Users/alice/proj/clean.py", "content": "..."})},
            ],
            "model_id": "grok-3",
        },
        {"type": "tool_result", "tool_call_id": "call-1", "content": "- README.md ..."},
    ]


# ---------------------------------------------------------------------------
# 探测
# ---------------------------------------------------------------------------


def test_detect_grok_collects_chat_history_only(tmp_path: Path) -> None:
    """只收集各 UUID session 目录下的 chat_history.jsonl，忽略 events/updates/sqlite。"""
    encoded = "%2FUsers%2Falice%2FDocuments%2Fprojects%2Fexam"
    uuid = "019f9d98-03f7-7c01-8dcd-87a7ac5819f8"
    _write_grok_session(tmp_path, encoded, uuid, _grok_lines())

    # 干扰文件：events.jsonl / updates.jsonl / session_search.sqlite 不应被收集
    session_dir = tmp_path / ".grok" / "sessions" / encoded / uuid
    (session_dir / "events.jsonl").write_text("{}\n", encoding="utf-8")
    (session_dir / "updates.jsonl").write_text("{}\n", encoding="utf-8")
    (tmp_path / ".grok" / "sessions" / "session_search.sqlite").write_text("x", encoding="utf-8")

    tools = detect_agent_tools(home=tmp_path)
    grok = [t for t in tools if t.name == "grok"]
    assert len(grok) == 1
    tool = grok[0]
    assert tool.format == "jsonl"
    assert tool.sessions_dir == tmp_path / ".grok" / "sessions"
    assert [f.name for f in tool.session_files] == ["chat_history.jsonl"]
    assert tool.session_files[0].parent.name == uuid


def test_detect_grok_multiple_sessions_limited(tmp_path: Path) -> None:
    """多 session 各收集一个 chat_history.jsonl；超过 MAX_FILES_PER_DIR 限量。"""
    encoded = "%2FUsers%2Falice%2Fproj"
    uuids = [f"019f0000-0000-0000-0000-{i:012d}" for i in range(5)]
    for uuid in uuids:
        _write_grok_session(tmp_path, encoded, uuid, _grok_lines())
    tools = detect_agent_tools(home=tmp_path)
    grok = [t for t in tools if t.name == "grok"]
    assert len(grok) == 1
    assert len(grok[0].session_files) == 5


def test_detect_grok_empty_when_missing(tmp_path: Path) -> None:
    """没有 ~/.grok/sessions 时优雅返回（不报错、不产生 grok 工具）。"""
    tools = detect_agent_tools(home=tmp_path)
    assert all(t.name != "grok" for t in tools)


def test_detect_grok_display_name() -> None:
    """TOOL_DISPLAY 增加 grok 展示名（Grok）。"""
    assert TOOL_DISPLAY["grok"] == "Grok"


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


def test_parse_grok_chat_history_extracts_query_files_cwd(tmp_path: Path) -> None:
    """解析真实 Grok 格式：真实查询提取、tool_calls 文件收集、URL 编码 cwd 解码。"""
    encoded = "%2FUsers%2Falice%2FDocuments%2Fprojects%2Fexam"
    uuid = "019f9d98-03f7-7c01-8dcd-87a7ac5819f8"
    f = _write_grok_session(tmp_path, encoded, uuid, _grok_lines())

    tools = detect_agent_tools(home=tmp_path)
    grok = next(t for t in tools if t.name == "grok")
    records = parse_agent_tool(grok)
    assert len(records) == 1
    rec = records[0]
    assert rec.tool == "grok"
    assert rec.session_id == uuid
    # cwd 从 URL 编码目录名解码
    assert rec.cwd == "/Users/alice/Documents/projects/exam"
    # 真实用户查询（<user_query> 外壳被剥掉）进入 prompts；注入的 <user_info> 被跳过
    assert rec.prompts == ["把抖音订单数据清洗一下，输出清洗后的结果"]
    # assistant tool_calls 中 target_file / file_path 被收集
    assert "README.md" in rec.files
    assert "/Users/alice/proj/clean.py" in rec.files
    assert f.is_file()  # 只读解析，绝不修改源文件


def test_parse_grok_skips_injected_and_reminder(tmp_path: Path) -> None:
    """Grok 注入消息（user_info/git_status/system-reminder）不算真实用户意图。"""
    encoded = "%2FUsers%2Falice%2Fproj"
    uuid = "019f0000-0000-0000-0000-000000000001"
    lines = [
        {"type": "user", "content": [{"type": "text", "text": "<user_info>\nOS: macos\n</user_info>"}]},
        {"type": "user", "content": [{"type": "text", "text": "<git_status>\nOn branch main\n</git_status>"}]},
        {"type": "user", "content": [{"type": "text", "text": "<system-reminder>\nUse tools carefully\n</system-reminder>"}]},
        {"type": "user", "content": [{"type": "text", "text": "<user_query>\n生成订单汇总表\n</user_query>"}]},
    ]
    _write_grok_session(tmp_path, encoded, uuid, lines)
    records = parse_agent_tool(next(t for t in detect_agent_tools(home=tmp_path) if t.name == "grok"))
    assert len(records) == 1
    assert records[0].prompts == ["生成订单汇总表"]


def test_parse_grok_via_parse_agent_tool_tags_tool_name(tmp_path: Path) -> None:
    """parse_agent_tool 直接给 Grok 会话打上工具名（发现链路复用）。"""
    encoded = "%2FUsers%2Falice%2Fproj"
    uuid = "019f0000-0000-0000-0000-000000000002"
    _write_grok_session(tmp_path, encoded, uuid, _grok_lines())
    tools = detect_agent_tools(home=tmp_path)
    records = parse_agent_tool(next(t for t in tools if t.name == "grok"))
    assert records and all(r.tool == "grok" for r in records)


# ---------------------------------------------------------------------------
# QA 独立验收补充边界（工程师未覆盖）
# ---------------------------------------------------------------------------


def test_detect_grok_special_chars_cwd_decoded(tmp_path: Path) -> None:
    """URL 编码含中文/空格/括号的目录名 → 探测收集 + cwd 正确解码。"""
    cwd = "/Users/alice/我的 项目(测试)"
    encoded = urllib.parse.quote(cwd, safe="")
    uuid = "019f0000-0000-0000-0000-0000000000aa"
    _write_grok_session(tmp_path, encoded, uuid, _grok_lines())
    tools = detect_agent_tools(home=tmp_path)
    grok = next(t for t in tools if t.name == "grok")
    assert len(grok.session_files) == 1
    records = parse_agent_tool(grok)
    assert len(records) == 1
    assert records[0].cwd == cwd
    assert records[0].session_id == uuid


def test_parse_grok_empty_chat_history_graceful(tmp_path: Path) -> None:
    """chat_history.jsonl 为空文件 → 探测收集（文件确实存在），解析优雅返回空记录（不崩溃）。"""
    encoded = "%2FUsers%2Falice%2Fproj"
    uuid = "019f0000-0000-0000-0000-0000000000bb"
    session_dir = tmp_path / ".grok" / "sessions" / encoded / uuid
    session_dir.mkdir(parents=True)
    (session_dir / "chat_history.jsonl").write_text("", encoding="utf-8")
    tools = detect_agent_tools(home=tmp_path)
    grok = next(t for t in tools if t.name == "grok")
    assert len(grok.session_files) == 1  # 文件存在 → 探测如实收集
    records = parse_agent_tool(grok)
    assert records == []  # 空文件无可解析内容 → 优雅跳过，不产出虚假 session


def test_detect_grok_uuid_dir_without_chat_history(tmp_path: Path) -> None:
    """UUID 目录下只有 events.jsonl（无 chat_history.jsonl）→ 不产出任何 session。"""
    encoded = "%2FUsers%2Falice%2Fproj"
    uuid = "019f0000-0000-0000-0000-0000000000cc"
    session_dir = tmp_path / ".grok" / "sessions" / encoded / uuid
    session_dir.mkdir(parents=True)
    (session_dir / "events.jsonl").write_text("{}\n", encoding="utf-8")
    tools = detect_agent_tools(home=tmp_path)
    grok = [t for t in tools if t.name == "grok"]
    assert grok == []  # 无任何 chat_history.jsonl → 目录为空，不产生 grok 工具


def test_parse_grok_flat_structure_cwd_decoded(tmp_path: Path) -> None:
    """扁平结构兜底（sessions/<编码cwd>/chat_history.jsonl，无 uuid 层）：cwd 应解码目录名。"""
    encoded = "%2FUsers%2Falice%2Fproj"
    session_dir = tmp_path / ".grok" / "sessions" / encoded
    session_dir.mkdir(parents=True)
    (session_dir / "chat_history.jsonl").write_text(
        "\n".join(json.dumps(o, ensure_ascii=False) for o in _grok_lines()) + "\n",
        encoding="utf-8",
    )
    tools = detect_agent_tools(home=tmp_path)
    grok = next(t for t in tools if t.name == "grok")
    assert len(grok.session_files) == 1
    records = parse_agent_tool(grok)
    assert len(records) == 1
    assert records[0].cwd == "/Users/alice/proj"
