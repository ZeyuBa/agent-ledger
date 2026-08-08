"""T02 discover_sessions 测试：同一 workdir 多 session 各自成行、过滤、噪声、已入库、损坏跳过。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ledger.discover import CandidateSession, discover_sessions


@pytest.fixture(autouse=True)
def _isolate_temp_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """避免 pytest 的 tmp_path 被误判为系统临时目录（与 test_discover 保持一致）。"""
    fake_temp = tmp_path / "_fake_system_tmp"
    fake_temp.mkdir()
    monkeypatch.setattr(
        "ledger.discover._temp_dirs",
        lambda: {fake_temp.resolve()},
    )


# ---------------------------------------------------------------------------
# 辅助：构造假会话文件 + 假 home
# ---------------------------------------------------------------------------


def _make_codex_session(home: Path, cwd: str, session_id: str, started_at: str, prompts: list[str], files: list[str] | None = None) -> None:
    """写一个 Codex rollout jsonl（含 session_meta + 用户消息 + 可选 tool_use 文件）。"""
    sdir = home / ".codex" / "sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({
            "type": "session_meta",
            "payload": {"id": session_id, "cwd": cwd, "timestamp": started_at},
        }),
    ]
    for i, prompt in enumerate(prompts):
        lines.append(json.dumps({
            "type": "response_item",
            "payload": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": prompt}],
            },
        }))
        if files and i < len(files):
            lines.append(json.dumps({
                "type": "response_item",
                "payload": {
                    "type": "function_call", "name": "apply_patch",
                    "arguments": json.dumps({"file_path": files[i]}),
                },
            }))
    (sdir / f"{session_id}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _make_corrupt_codex_session(home: Path, session_id: str) -> None:
    """写一个损坏的 jsonl（整文件不可解析）→ 应被跳过不中断。"""
    sdir = home / ".codex" / "sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / f"{session_id}.jsonl").write_text("not-json{{{}\n{{{{broken\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 核心诉求：同一 workdir 多 session 各自成行
# ---------------------------------------------------------------------------


def test_same_workdir_multiple_sessions_each_row(tmp_path: Path) -> None:
    """同一 cwd 下 2 个 session → discover_sessions 返回 2 行（核心诉求）。"""
    home = tmp_path / "home"
    workdir = tmp_path / "projects" / "myapp"
    workdir.mkdir(parents=True)

    _make_codex_session(home, str(workdir), "s1", "2026-08-09 10:00:00", ["把抖音订单清洗一下"])
    _make_codex_session(home, str(workdir), "s2", "2026-08-09 11:30:00", ["生成月度报表看板"])

    cands = discover_sessions(home=home)
    assert len(cands) == 2
    by_sid = {c.session_id: c for c in cands}
    assert set(by_sid) == {"s1", "s2"}
    # 各自独立成行、意图互不污染
    assert "抖音" in by_sid["s1"].intents
    assert "报表" in by_sid["s2"].intents
    assert all(c.cwd == workdir.resolve() for c in cands)


def test_cross_workdir_single_session(tmp_path: Path) -> None:
    """跨 workdir：session 归属各自的 cwd。"""
    home = tmp_path / "home"
    w1 = tmp_path / "projects" / "a"
    w2 = tmp_path / "projects" / "b"
    w1.mkdir(parents=True)
    w2.mkdir(parents=True)

    _make_codex_session(home, str(w1), "s1", "2026-08-09 10:00:00", ["任务A"])
    _make_codex_session(home, str(w2), "s2", "2026-08-09 11:00:00", ["任务B"])

    cands = discover_sessions(home=home)
    assert len(cands) == 2
    by_sid = {c.session_id: c for c in cands}
    assert by_sid["s1"].cwd == w1.resolve()
    assert by_sid["s2"].cwd == w2.resolve()


# ---------------------------------------------------------------------------
# 状态标注
# ---------------------------------------------------------------------------


def test_already_imported(tmp_path: Path) -> None:
    """imported_keys 命中 → already_imported=True。"""
    home = tmp_path / "home"
    w = tmp_path / "projects" / "x"
    w.mkdir(parents=True)
    _make_codex_session(home, str(w), "s1", "2026-08-09 10:00:00", ["任务"])
    cands = discover_sessions(home=home, imported_keys={("codex", "s1")})
    assert len(cands) == 1
    assert cands[0].already_imported is True


def test_workdir_registered_flag(tmp_path: Path) -> None:
    """registered_cwds 命中 → workdir_registered=True；未命中 → False。"""
    home = tmp_path / "home"
    w = tmp_path / "projects" / "x"
    w.mkdir(parents=True)
    _make_codex_session(home, str(w), "s1", "2026-08-09 10:00:00", ["任务"])

    cands = discover_sessions(home=home, registered_cwds={str(w.resolve())})
    assert cands[0].workdir_registered is True

    cands2 = discover_sessions(home=home)
    assert cands2[0].workdir_registered is False


def test_noise_home_root(tmp_path: Path) -> None:
    """cwd 为 home 根 → 噪声。"""
    home = tmp_path / "home"
    home.mkdir()
    _make_codex_session(home, str(home), "s1", "2026-08-09 10:00:00", ["任务"])
    cands = discover_sessions(home=home)
    assert len(cands) == 1
    assert cands[0].is_noise is True


def test_noise_nonexistent_dir(tmp_path: Path) -> None:
    """cwd 不存在 → 噪声（目录不存在）。"""
    home = tmp_path / "home"
    home.mkdir()
    ghost = tmp_path / "projects" / "deleted"
    _make_codex_session(home, str(ghost), "s1", "2026-08-09 10:00:00", ["任务"])
    cands = discover_sessions(home=home)
    assert len(cands) == 1
    assert cands[0].is_noise is True
    assert "不存在" in cands[0].noise_reason


def test_no_cwd_marks_not_registered(tmp_path: Path) -> None:
    """无 cwd 的 session：is_noise=False 但 workdir_registered=False。"""
    home = tmp_path / "home"
    home.mkdir()
    _make_codex_session(home, "", "s1", "2026-08-09 10:00:00", ["任务"])
    cands = discover_sessions(home=home)
    assert len(cands) == 1
    c = cands[0]
    assert c.cwd is None
    assert c.is_noise is False
    assert c.workdir_registered is False


# ---------------------------------------------------------------------------
# 过滤 / 限量 / 容错
# ---------------------------------------------------------------------------


def test_filter_by_workdir(tmp_path: Path) -> None:
    home = tmp_path / "home"
    w1 = tmp_path / "projects" / "a"
    w2 = tmp_path / "projects" / "b"
    w1.mkdir(parents=True)
    w2.mkdir(parents=True)
    _make_codex_session(home, str(w1), "s1", "2026-08-09 10:00:00", ["任务A"])
    _make_codex_session(home, str(w2), "s2", "2026-08-09 11:00:00", ["任务B"])

    cands = discover_sessions(home=home, workdir=str(w1))
    assert len(cands) == 1
    assert cands[0].session_id == "s1"


def test_filter_by_tool(tmp_path: Path) -> None:
    home = tmp_path / "home"
    w = tmp_path / "projects" / "x"
    w.mkdir(parents=True)
    _make_codex_session(home, str(w), "s1", "2026-08-09 10:00:00", ["任务"])
    cands = discover_sessions(home=home, tool="codebuddy")
    assert cands == []


def test_limit(tmp_path: Path) -> None:
    home = tmp_path / "home"
    w = tmp_path / "projects" / "x"
    w.mkdir(parents=True)
    for i in range(5):
        _make_codex_session(home, str(w), f"s{i}", f"2026-08-09 10:0{i}:00", ["任务"])
    cands = discover_sessions(home=home, limit=3)
    assert len(cands) == 3


def test_corrupt_session_file_skipped(tmp_path: Path) -> None:
    """损坏的会话文件跳过不中断；正常 session 仍被发现。"""
    home = tmp_path / "home"
    w = tmp_path / "projects" / "x"
    w.mkdir(parents=True)
    _make_corrupt_codex_session(home, "broken1")
    _make_codex_session(home, str(w), "s1", "2026-08-09 10:00:00", ["任务"])

    cands = discover_sessions(home=home)
    assert len(cands) == 1
    assert cands[0].session_id == "s1"


def test_sorted_by_started_at_desc(tmp_path: Path) -> None:
    home = tmp_path / "home"
    w = tmp_path / "projects" / "x"
    w.mkdir(parents=True)
    _make_codex_session(home, str(w), "s1", "2026-08-09 09:00:00", ["任务A"])
    _make_codex_session(home, str(w), "s2", "2026-08-09 14:00:00", ["任务B"])
    cands = discover_sessions(home=home)
    assert cands[0].session_id == "s2"  # 最近在前


def test_candidate_defaults() -> None:
    """CandidateSession 默认值。"""
    c = CandidateSession()
    assert c.tool == ""
    assert c.intents == []
    assert c.prompt_count == 0
    assert c.is_noise is False
    assert c.already_imported is False
    assert c.workdir_registered is False
