"""E03 回归测试：agent 工具探测、会话解析（jsonl/json/history）、意图提取、跨平台路径、注入检索。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from ledger import db, search
from ledger.agent_detect import AgentTool, detect_agent_tools
from ledger.link_sessions import _merge_hint, link_session_context
from ledger.session_parser import (
    SessionRecord,
    extract_intent,
    parse_agent_tool,
    parse_session_history,
)


# ---------------------------------------------------------------------------
# 探测
# ---------------------------------------------------------------------------


def test_detect_returns_empty_when_no_tools(tmp_path: Path) -> None:
    tools = detect_agent_tools(home=tmp_path)
    assert tools == []


def test_detect_codebuddy_sessions_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sdir = tmp_path / ".codebuddy" / "sessions"
    sdir.mkdir(parents=True)
    (sdir / "123.json").write_text(json.dumps({"cwd": "/tmp/x", "sessionId": "s1"}), encoding="utf-8")
    tools = detect_agent_tools(home=tmp_path)
    codebuddy = [t for t in tools if t.name == "codebuddy"]
    assert codebuddy
    json_tool = [t for t in codebuddy if t.format == "json"]
    assert json_tool
    assert json_tool[0].sessions_dir == sdir
    assert [f.name for f in json_tool[0].session_files] == ["123.json"]


def test_detect_windows_profile_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """跨平台：模拟 Windows %USERPROFILE% / %APPDATA% 路径构造。"""
    win_home = tmp_path / "Users" / "alice"
    win_appdata = win_home / "AppData" / "Roaming"
    monkeypatch.setenv("USERPROFILE", str(win_home))
    monkeypatch.setenv("APPDATA", str(win_appdata))
    monkeypatch.delenv("HOME", raising=False)

    sessions = win_home / ".codebuddy" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "1.json").write_text("{}", encoding="utf-8")
    cursor = win_appdata / "Cursor"
    cursor.mkdir(parents=True)
    (cursor / "state.json").write_text("{}", encoding="utf-8")

    tools = detect_agent_tools(home=win_home)
    names = {(t.name, t.format) for t in tools}
    assert ("codebuddy", "json") in names
    assert ("cursor", "json") in names
    codebuddy = next(t for t in tools if t.name == "codebuddy" and t.format == "json")
    assert codebuddy.sessions_dir == sessions


# ---------------------------------------------------------------------------
# 解析：jsonl（Claude Code 风格）
# ---------------------------------------------------------------------------


def _write(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_parse_jsonl_claude_style(tmp_path: Path) -> None:
    p = _write(
        tmp_path,
        "sess.jsonl",
        "\n".join([
            json.dumps({
                "type": "user",
                "message": {"role": "user", "content": "把抖音订单数据清洗一下，输出清洗后的结果"},
                "timestamp": "2026-08-08T10:00:00.000Z",
                "sessionId": "abc",
            }),
            json.dumps({
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{
                        "type": "tool_use", "name": "Write",
                        "input": {"file_path": "/workdir_a/clean_v2.py", "content": "..."},
                    }],
                },
                "timestamp": "2026-08-08T10:00:05.000Z",
                "sessionId": "abc",
            }),
            json.dumps({"type": "user", "message": {"role": "user", "content": "生成订单汇总表"}, "sessionId": "abc"}),
        ]) + "\n",
    )
    records = parse_session_history(tmp_path, "jsonl")
    assert len(records) == 1
    rec = records[0]
    assert rec.session_id == "abc"
    assert rec.started_at == "2026-08-08 10:00:00"
    assert any("抖音订单" in t for t in rec.prompts)
    assert rec.files == ["/workdir_a/clean_v2.py"]


def test_parse_jsonl_codebuddy_projects_style(tmp_path: Path) -> None:
    p = _write(
        tmp_path,
        "proj.jsonl",
        "\n".join([
            json.dumps({
                "id": "m1", "timestamp": 1786127453291, "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "看看订单异常数据"}],
                "sessionId": "s-1", "cwd": "/workdir_d",
            }),
            json.dumps({
                "id": "m2", "timestamp": 1786127454000, "type": "message", "role": "assistant",
                "content": [{"type": "input_text", "text": "我分析了数据"}],
                "sessionId": "s-1", "cwd": "/workdir_d",
            }),
        ]) + "\n",
    )
    records = parse_session_history(tmp_path, "jsonl")
    assert len(records) == 1
    assert records[0].cwd == "/workdir_d"
    assert records[0].prompts == ["看看订单异常数据"]
    assert records[0].started_at  # ms 纪元被转换为 ISO


def test_parse_jsonl_codex_rollout_style(tmp_path: Path) -> None:
    p = _write(
        tmp_path,
        "rollout.jsonl",
        "\n".join([
            json.dumps({
                "timestamp": "2026-03-11T14:02:27.030Z", "type": "session_meta",
                "payload": {"id": "r1", "cwd": "/Users/alice/proj", "timestamp": "2026-03-11T14:00:04.758Z"},
            }),
            json.dumps({
                "timestamp": "2026-03-11T14:02:27.132Z", "type": "response_item",
                "payload": {
                    "type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": "把抖音清洗结果输出到 final_report.md"}],
                },
            }),
        ]) + "\n",
    )
    records = parse_session_history(tmp_path, "jsonl")
    assert len(records) == 1
    rec = records[0]
    assert rec.cwd == "/Users/alice/proj"
    assert rec.session_id == "r1"
    assert any("抖音" in t for t in rec.prompts)


def test_parse_jsonl_skips_corrupt_lines(tmp_path: Path) -> None:
    p = _write(
        tmp_path,
        "broken.jsonl",
        '{"type":"user","message":{"role":"user","content":"第一条"}}\n'
        "not-json{{{}\n"
        '{"type":"user","message":{"role":"user","content":"第二条"}}\n',
    )
    records = parse_session_history(tmp_path, "jsonl")
    assert len(records) == 1
    assert len(records[0].prompts) == 2


def test_parse_json_metadata_honest_no_prompts(tmp_path: Path) -> None:
    """CodeBuddy sessions 元数据格式：如实返回 cwd/startedAt，prompts 为空。"""
    p = _write(
        tmp_path,
        "66520.json",
        json.dumps({
            "pid": 66520, "sessionId": "47c072e3", "cwd": "/Users/a1-6/Documents/projects",
            "startedAt": 1786127667873, "kind": "interactive",
        }),
    )
    records = parse_session_history(tmp_path, "json")
    assert len(records) == 1
    rec = records[0]
    assert rec.cwd == "/Users/a1-6/Documents/projects"
    assert rec.session_id == "47c072e3"
    assert rec.prompts == []
    assert rec.started_at


def test_parse_history_format(tmp_path: Path) -> None:
    p = _write(
        tmp_path,
        "history.jsonl",
        "\n".join([
            json.dumps({"display": "把抖音订单数据清洗一下", "project": "/work/proj", "timestamp": 1786126573639}),
            json.dumps({"display": "输出清洗结果表", "project": "/work/proj", "timestamp": 1786126580000}),
        ]) + "\n",
    )
    records = parse_session_history(tmp_path, "codebuddy_history")
    assert len(records) == 1
    rec = records[0]
    assert rec.cwd == "/work/proj"
    assert any("抖音" in t for t in rec.prompts)
    assert len(rec.prompts) == 2


def test_parse_agent_tool_tags_tool_name(tmp_path: Path) -> None:
    p = _write(
        tmp_path,
        "s.jsonl",
        '{"type":"user","message":{"role":"user","content":"hello"}}\n',
    )
    tool = AgentTool("codex", tmp_path, [p], "jsonl")
    records = parse_agent_tool(tool)
    assert records and records[0].tool == "codex"


# ---------------------------------------------------------------------------
# 意图提取
# ---------------------------------------------------------------------------


def test_extract_intent_douyin_clean_orders() -> None:
    records = [
        SessionRecord(
            tool="codebuddy", cwd="/workdir_a", prompts=[
                "把抖音订单数据清洗一下，输出清洗后的结果",
                "继续清洗订单，去重并统一格式",
            ],
        )
    ]
    intent = extract_intent(records)
    assert "/workdir_a" in intent
    words = intent["/workdir_a"]
    assert "抖音" in words
    assert "清洗" in words
    assert "订单" in words
    # 停用词不应出现
    assert "把" not in words
    assert "数据" not in words


def test_extract_intent_falls_back_to_tool_key() -> None:
    records = [SessionRecord(tool="codex", cwd="", prompts=["hello world and please do stuff"])]
    intent = extract_intent(records)
    assert "codex" in intent
    assert "hello" in intent["codex"]
    assert "please" not in intent["codex"]


def test_extract_intent_returns_empty_for_no_prompts() -> None:
    assert extract_intent([SessionRecord(tool="codebuddy", cwd="/x", prompts=[])]) == {}


def test_parse_jsonl_skips_internal_system_reminders(tmp_path: Path) -> None:
    """CodeBuddy 内部注入（system-reminder/命令回显）不算真实用户意图。"""
    p = _write(
        tmp_path,
        "internal.jsonl",
        "\n".join([
            json.dumps({
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": '<system-reminder data-role="command-caveat">Caveat</system-reminder>'}],
                "sessionId": "s9", "cwd": "/work",
            }),
            json.dumps({
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "<local-command-stdout></local-command-stdout>"}],
                "sessionId": "s9", "cwd": "/work",
            }),
            json.dumps({
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "把抖音订单数据清洗一下"}],
                "sessionId": "s9", "cwd": "/work",
            }),
        ]) + "\n",
    )
    records = parse_session_history(tmp_path, "jsonl")
    assert len(records) == 1
    assert records[0].prompts == ["把抖音订单数据清洗一下"]


def test_parse_history_skips_slash_commands(tmp_path: Path) -> None:
    p = _write(
        tmp_path,
        "history.jsonl",
        "\n".join([
            json.dumps({"display": "/status", "project": "/p", "timestamp": 1}),
            json.dumps({"display": "生成订单汇总表", "project": "/p", "timestamp": 2}),
        ]) + "\n",
    )
    records = parse_session_history(tmp_path, "codebuddy_history")
    assert len(records) == 1
    assert records[0].prompts == ["生成订单汇总表"]


# ---------------------------------------------------------------------------
# 注入 + 检索
# ---------------------------------------------------------------------------


def _seed_db(tmp_path: Path) -> sqlite3.Connection:
    conn = db.ensure_db(tmp_path / "e03.db")
    conn.execute("INSERT INTO dirs(path) VALUES('/workdir_a')")
    dir_id = conn.execute("SELECT id FROM dirs WHERE path='/workdir_a'").fetchone()["id"]
    for name in ("output_v3.xlsx", "clean_v2.py"):
        conn.execute(
            """INSERT INTO files(dir_id, path, name, ext, size, mtime, content_hash,
               summary, tags, summary_engine)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (dir_id, f"/workdir_a/{name}", name, Path(name).suffix, 10, 1.0, "h",
             "", "", "rule"),
        )
    conn.execute("INSERT INTO dirs(path) VALUES('/other')")
    other_id = conn.execute("SELECT id FROM dirs WHERE path='/other'").fetchone()["id"]
    conn.execute(
        """INSERT INTO files(dir_id, path, name, ext, size, mtime, content_hash,
           summary, tags, summary_engine)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (other_id, "/other/unrelated.txt", "unrelated.txt", ".txt", 5, 2.0, "h2",
         "", "", "rule"),
    )
    conn.commit()
    return conn


def test_link_writes_source_hint_and_search_hits(tmp_path: Path) -> None:
    conn = _seed_db(tmp_path)
    records = [
        SessionRecord(
            tool="codebuddy", cwd="/workdir_a", session_id="s1",
            prompts=["把抖音订单数据清洗一下"],
            files=["/workdir_a/clean_v2.py"],
        )
    ]
    updated = link_session_context(conn, records)
    assert updated == 2  # output_v3.xlsx（目录匹配）+ clean_v2.py（目录+文件名精确匹配）

    rows = conn.execute("SELECT path, source_hint FROM files ORDER BY path").fetchall()
    by_path = {r["path"]: r["source_hint"] for r in rows}
    assert "抖音" in by_path["/workdir_a/output_v3.xlsx"]
    assert "抖音" in by_path["/workdir_a/clean_v2.py"]
    assert by_path["/other/unrelated.txt"] == ""  # 无关文件不动

    # 检索层 source_hint 参与 LIKE 匹配：文件内容不含"抖音"，仅 source_hint 命中
    results = search.search(conn, "抖音")
    names = [r["name"] for r in results]
    assert "output_v3.xlsx" in names
    assert "clean_v2.py" in names
    assert results[0]["source_hint"]  # 结果携带 source_hint 字段


def test_link_preserves_existing_hint(tmp_path: Path) -> None:
    conn = _seed_db(tmp_path)
    conn.execute(
        "UPDATE files SET source_hint='旧词' WHERE path='/workdir_a/output_v3.xlsx'"
    )
    conn.commit()
    records = [
        SessionRecord(tool="codebuddy", cwd="/workdir_a", prompts=["抖音清洗"]),
    ]
    link_session_context(conn, records)
    row = conn.execute(
        "SELECT source_hint FROM files WHERE path='/workdir_a/output_v3.xlsx'"
    ).fetchone()
    assert "旧词" in row["source_hint"]
    assert "抖音" in row["source_hint"]


def test_merge_hint_dedupes_and_limits() -> None:
    assert _merge_hint("", ["抖音", "清洗"]) == "抖音;清洗"
    assert _merge_hint("旧词", ["抖音", "旧词"]) == "旧词;抖音"
    many = _merge_hint("", [f"w{i}" for i in range(20)])
    assert len(many.split(";")) <= 12


def test_link_no_records_is_noop(tmp_path: Path) -> None:
    conn = _seed_db(tmp_path)
    assert link_session_context(conn, []) == 0
