"""E03+ 自动发现 workdir 测试：聚合逻辑、噪声标注、already_registered、跨平台路径。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ledger.db import ensure_db
from ledger.discover import (
    CandidateWorkdir,
    NOISE_AGENT_DIR_NAMES,
    discover_workdirs,
)
from ledger.session_parser import SessionRecord


@pytest.fixture(autouse=True)
def _isolate_temp_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """避免 pytest 的 tmp_path（位于 macOS /private/var/folders/.../T/）被误判为系统临时目录。

    用一个不在 tmp_path 父链上的假临时目录替换 _temp_dirs()，保证测试隔离。
    """
    fake_temp = tmp_path / "_fake_system_tmp"
    fake_temp.mkdir()
    monkeypatch.setattr(
        "ledger.discover._temp_dirs",
        lambda: {fake_temp.resolve()},
    )


# ---------------------------------------------------------------------------
# 辅助：构造假会话文件 + 假 home
# ---------------------------------------------------------------------------


def _make_codebuddy_session(home: Path, cwd: str, started_at: str = "2026-08-08 10:00:00") -> None:
    """在假 home 下写一个 CodeBuddy sessions json 元数据文件。"""
    sdir = home / ".codebuddy" / "sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    # 文件名包含 started_at 的 hash 避免同 cwd 多次写入覆盖
    name = f"sess_{abs(hash((cwd, started_at))) % 100000:05d}.json"
    (sdir / name).write_text(
        json.dumps({"cwd": cwd, "sessionId": name[:-5], "startedAt": started_at}),
        encoding="utf-8",
    )


def _make_codex_session(home: Path, cwd: str, started_at: str = "2026-08-07 14:00:00") -> None:
    """在假 home 下写一个 Codex rollout jsonl 文件。"""
    sdir = home / ".codex" / "sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    name = f"rollout_{abs(hash((cwd, started_at))) % 100000:05d}.jsonl"
    (sdir / name).write_text(
        "\n".join([
            json.dumps({
                "type": "session_meta",
                "payload": {"id": name[:-5], "cwd": cwd, "timestamp": started_at},
            }),
            json.dumps({
                "type": "response_item",
                "payload": {
                    "type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": "测试任务"}],
                },
            }),
        ]) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 聚合逻辑
# ---------------------------------------------------------------------------


def test_discover_returns_empty_when_no_tools(tmp_path: Path) -> None:
    """无 agent 工具时返回空列表。"""
    assert discover_workdirs(home=tmp_path) == []


def test_discover_aggregates_by_cwd(tmp_path: Path) -> None:
    """同一 cwd 的多条会话聚合为一个候选，session_count 累加。"""
    home = tmp_path / "home"
    workdir = tmp_path / "projects" / "myapp"
    workdir.mkdir(parents=True)

    _make_codebuddy_session(home, str(workdir), "2026-08-08 10:00:00")
    _make_codebuddy_session(home, str(workdir), "2026-08-08 11:00:00")

    candidates = discover_workdirs(home=home)
    assert len(candidates) == 1
    c = candidates[0]
    assert c.path == workdir.resolve()
    assert c.session_count == 2
    assert "codebuddy" in c.agents
    assert c.last_used == "2026-08-08 11:00:00"  # 取最大值
    assert c.exists is True
    assert c.is_noise is False
    assert c.already_registered is False


def test_discover_multiple_agents_same_cwd(tmp_path: Path) -> None:
    """多个 agent 工具在同一 cwd 工作过，agents 集合包含全部。"""
    home = tmp_path / "home"
    workdir = tmp_path / "projects" / "shared"
    workdir.mkdir(parents=True)

    _make_codebuddy_session(home, str(workdir), "2026-08-08 10:00:00")
    _make_codex_session(home, str(workdir), "2026-08-08 09:00:00")

    candidates = discover_workdirs(home=home)
    assert len(candidates) == 1
    c = candidates[0]
    assert c.agents == {"codebuddy", "codex"}
    assert c.session_count == 2
    assert c.last_used == "2026-08-08 10:00:00"  # 最大值


def test_discover_sorted_by_session_count_desc(tmp_path: Path) -> None:
    """按 session_count 降序排列。"""
    home = tmp_path / "home"
    w1 = tmp_path / "projects" / "a"
    w2 = tmp_path / "projects" / "b"
    w1.mkdir(parents=True)
    w2.mkdir(parents=True)

    # w1 有 3 个会话，w2 有 1 个
    _make_codebuddy_session(home, str(w1), "2026-08-08 10:00:00")
    _make_codebuddy_session(home, str(w1), "2026-08-08 11:00:00")
    _make_codebuddy_session(home, str(w1), "2026-08-08 12:00:00")
    _make_codebuddy_session(home, str(w2), "2026-08-08 09:00:00")

    candidates = discover_workdirs(home=home)
    assert len(candidates) == 2
    assert candidates[0].session_count >= candidates[1].session_count
    assert candidates[0].path == w1.resolve()


# ---------------------------------------------------------------------------
# 噪声标注
# ---------------------------------------------------------------------------


def test_noise_home_root(tmp_path: Path) -> None:
    """用户 home 根本身被标注为噪声。"""
    home = tmp_path / "home"
    home.mkdir()
    _make_codebuddy_session(home, str(home), "2026-08-08 10:00:00")

    candidates = discover_workdirs(home=home)
    assert len(candidates) == 1
    c = candidates[0]
    assert c.is_noise is True
    assert "主目录" in c.noise_reason or "home" in c.noise_reason.lower()


def test_noise_agent_tool_dirs(tmp_path: Path) -> None:
    """agent 工具自身目录（.codex/.claude/.codebuddy/.cursor/.openclaw）及其子目录被标注为噪声。"""
    home = tmp_path / "home"
    home.mkdir()

    # 会话 cwd 指向 .codex 目录本身
    codex_dir = home / ".codex"
    codex_dir.mkdir()
    _make_codex_session(home, str(codex_dir), "2026-08-08 10:00:00")

    # 会话 cwd 指向 .claude 子目录
    claude_sub = home / ".claude" / "projects" / "someproj"
    claude_sub.mkdir(parents=True)
    _make_codebuddy_session(home, str(claude_sub), "2026-08-08 11:00:00")

    candidates = discover_workdirs(home=home)
    by_path = {str(c.path): c for c in candidates}
    codex_cand = by_path.get(str(codex_dir.resolve()))
    assert codex_cand is not None
    assert codex_cand.is_noise is True
    assert "agent" in codex_cand.noise_reason.lower() or "工具" in codex_cand.noise_reason

    claude_cand = by_path.get(str(claude_sub.resolve()))
    assert claude_cand is not None
    assert claude_cand.is_noise is True


def test_noise_temp_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """系统临时目录被标注为噪声。"""
    home = tmp_path / "home"
    home.mkdir()
    tmp_dir = tmp_path / "customtmp"
    tmp_dir.mkdir()

    # 覆盖 autouse fixture：让 _temp_dirs 返回 customtmp
    monkeypatch.setattr(
        "ledger.discover._temp_dirs",
        lambda: {tmp_dir.resolve()},
    )

    _make_codebuddy_session(home, str(tmp_dir), "2026-08-08 10:00:00")

    candidates = discover_workdirs(home=home)
    c = next(c for c in candidates if c.path == tmp_dir.resolve())
    assert c.is_noise is True
    assert "临时" in c.noise_reason


def test_noise_nonexistent_dir(tmp_path: Path) -> None:
    """不存在的目录被标注为噪声（exists=False）。"""
    home = tmp_path / "home"
    home.mkdir()
    ghost = tmp_path / "projects" / "deleted"

    _make_codebuddy_session(home, str(ghost), "2026-08-08 10:00:00")

    candidates = discover_workdirs(home=home)
    assert len(candidates) == 1
    c = candidates[0]
    assert c.exists is False
    assert c.is_noise is True
    assert "不存在" in c.noise_reason


def test_real_project_not_noise(tmp_path: Path) -> None:
    """真实项目目录（非 home 根/工具目录/临时目录/不存在）不被标注为噪声。"""
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "projects" / "hgt-local"
    project.mkdir(parents=True)

    _make_codebuddy_session(home, str(project), "2026-08-08 10:00:00")

    candidates = discover_workdirs(home=home)
    assert len(candidates) == 1
    c = candidates[0]
    assert c.is_noise is False
    assert c.exists is True


# ---------------------------------------------------------------------------
# already_registered
# ---------------------------------------------------------------------------


def test_already_registered(tmp_path: Path) -> None:
    """已登记在 dirs 表的路径标注 already_registered=True。"""
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "projects" / "registered"
    project.mkdir(parents=True)

    _make_codebuddy_session(home, str(project), "2026-08-08 10:00:00")

    # 模拟已注册
    registered = {str(project.resolve())}
    candidates = discover_workdirs(home=home, registered_paths=registered)
    assert len(candidates) == 1
    c = candidates[0]
    assert c.already_registered is True
    assert c.is_noise is False  # 已注册不等于噪声


def test_not_registered_when_empty_set(tmp_path: Path) -> None:
    """registered_paths 为空集时，所有候选 already_registered=False。"""
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "projects" / "x"
    project.mkdir(parents=True)
    _make_codebuddy_session(home, str(project), "2026-08-08 10:00:00")

    candidates = discover_workdirs(home=home, registered_paths=set())
    assert len(candidates) == 1
    assert candidates[0].already_registered is False


def test_already_registered_with_db(tmp_path: Path) -> None:
    """集成：从真实 DB 查 registered_paths，标注 already_registered。"""
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "projects" / "dbapp"
    project.mkdir(parents=True)

    _make_codebuddy_session(home, str(project), "2026-08-08 10:00:00")

    conn = ensure_db(tmp_path / "test.db")
    conn.execute("INSERT INTO dirs(path) VALUES(?)", (str(project.resolve()),))
    conn.commit()
    registered = {
        r["path"] for r in conn.execute("SELECT path FROM dirs").fetchall()
    }
    conn.close()

    candidates = discover_workdirs(home=home, registered_paths=registered)
    assert len(candidates) == 1
    assert candidates[0].already_registered is True


# ---------------------------------------------------------------------------
# 跨平台路径
# ---------------------------------------------------------------------------


def test_windows_style_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """模拟 Windows 环境下路径探测仍正常工作。"""
    win_home = tmp_path / "Users" / "alice"
    win_home.mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(win_home))
    monkeypatch.setenv("APPDATA", str(win_home / "AppData" / "Roaming"))

    project = tmp_path / "Documents" / "projects" / "winapp"
    project.mkdir(parents=True)

    # CodeBuddy sessions 在 %USERPROFILE%\.codebuddy\sessions
    _make_codebuddy_session(win_home, str(project), "2026-08-08 10:00:00")

    candidates = discover_workdirs(home=win_home)
    assert len(candidates) == 1
    c = candidates[0]
    assert c.path == project.resolve()
    assert c.is_noise is False


def test_label_multi_agent(tmp_path: Path) -> None:
    """label() 返回多 agent 的展示名（+ 连接）。"""
    home = tmp_path / "home"
    home.mkdir()
    workdir = tmp_path / "projects" / "multi"
    workdir.mkdir(parents=True)

    _make_codebuddy_session(home, str(workdir), "2026-08-08 10:00:00")
    _make_codex_session(home, str(workdir), "2026-08-08 09:00:00")

    candidates = discover_workdirs(home=home)
    c = candidates[0]
    label = c.label()
    assert "CodeBuddy" in label
    assert "Codex" in label
    assert "+" in label


def test_candidate_primary_agent(tmp_path: Path) -> None:
    """primary_agent() 返回排序后的第一个 agent 名。"""
    home = tmp_path / "home"
    home.mkdir()
    workdir = tmp_path / "projects" / "pa"
    workdir.mkdir(parents=True)

    _make_codebuddy_session(home, str(workdir))
    _make_codex_session(home, str(workdir))

    candidates = discover_workdirs(home=home)
    c = candidates[0]
    # sorted({"codebuddy", "codex"})[0] == "codebuddy"
    assert c.primary_agent() == "codebuddy"


# ---------------------------------------------------------------------------
# CandidateWorkdir dataclass
# ---------------------------------------------------------------------------


def test_candidate_defaults() -> None:
    """CandidateWorkdir 默认值。"""
    c = CandidateWorkdir(path=Path("/tmp/x"))
    assert c.agents == set()
    assert c.session_count == 0
    assert c.last_used == ""
    assert c.exists is False
    assert c.already_registered is False
    assert c.is_noise is False
    assert c.noise_reason == ""
    assert c.primary_agent() == ""
    assert c.label() == ""
