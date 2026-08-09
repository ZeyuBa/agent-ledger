"""探测本机常见的 AI agent 工具，定位其会话/历史文件（只读、跨平台）。

E03（跨 agent session 解析，接口预留 #5 的可用化）：把"跨 agent 工具解析会话
上下文"从 P2 预留变成可用功能——探测工具 → 定位会话文件 → 交给 session_parser 解析。

覆盖工具与默认路径（macOS/Unix 与 Windows 双分支）：

| 工具        | macOS/Unix                                     | Windows                                   |
|-------------|------------------------------------------------|-------------------------------------------|
| CodeBuddy   | ~/.codebuddy/sessions（json 元数据）             | %USERPROFILE%\\.codebuddy\\sessions        |
|             | ~/.codebuddy/projects（jsonl 会话全文）          | %USERPROFILE%\\.codebuddy\\projects        |
|             | ~/.codebuddy/history.jsonl（用户输入历史）       | %USERPROFILE%\\.codebuddy\\history.jsonl   |
| Codex       | ~/.codex/sessions（jsonl rollouts）              | %USERPROFILE%\\.codex\\sessions            |
|             | ~/.codex/history                                 | %USERPROFILE%\\.codex\\history             |
| Claude Code | ~/.claude/projects/*/*.jsonl                     | %USERPROFILE%\\.claude\\projects           |
| Cursor      | ~/.cursor / ~/Library/Application Support/Cursor | %APPDATA%\\Cursor                          |
| ChatGPT     | ~/Library/Application Support/OpenAI             | %APPDATA%\\OpenAI                          |
| Gemini      | ~/.gemini / ~/.config/gemini                     | %APPDATA%\\Gemini                          |
| Grok        | ~/.grok/sessions/<url编码cwd>/<uuid>/chat_history.jsonl | %USERPROFILE%\\.grok\\sessions       |

硬约束（E03）：
- 路径一律用 `Path.home()` / `os.environ`（USERPROFILE / APPDATA）构造，双平台分支都写；
- 目录不存在/不可读 → 优雅跳过（返回空列表），绝不报错；
- 只读探测，绝不修改 agent 工具自身文件。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# 每个工具目录最多收集的会话文件数（防止海量历史拖慢 CLI）
MAX_FILES_PER_DIR = 300

# 工具展示名（与文档/表格保持一致）
TOOL_DISPLAY = {
    "codebuddy": "CodeBuddy",
    "codex": "Codex",
    "claude_code": "Claude Code",
    "cursor": "Cursor",
    "chatgpt": "ChatGPT Desktop",
    "gemini": "Gemini",
    "grok": "Grok",
}


@dataclass
class AgentTool:
    """探测到的 agent 工具：名称 + 会话目录 + 会话文件清单 + 文件格式。

    format ∈ {"json", "jsonl", "codebuddy_history"}（供 session_parser 使用）：
    - "json"               会话元数据（如 CodeBuddy sessions/*.json，仅 cwd/startedAt）
    - "jsonl"              会话全文（Claude Code projects / CodeBuddy projects / Codex rollout）
    - "codebuddy_history"  用户输入历史（~/.codebuddy/history.jsonl，含 prompt 文本）
    """

    name: str
    sessions_dir: Path | None
    session_files: list[Path] = field(default_factory=list)
    format: str = "jsonl"


def _dedupe_paths(paths: list[Path]) -> list[Path]:
    """按解析后的绝对路径去重（保持顺序）。"""
    seen: set[str] = set()
    out: list[Path] = []
    for p in paths:
        try:
            key = str(p.resolve())
        except OSError:
            key = str(p.absolute())
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _user_profile_dirs(home: Path | None) -> list[Path]:
    """按优先级返回用户主目录候选：显式 USERPROFILE 优先（Windows）。

    传入 `home` 时视为权威（测试/跨平台模拟隔离），不再追加系统 Path.home()；
    未传入时回退系统主目录。
    """
    dirs: list[Path] = []
    up = os.environ.get("USERPROFILE")
    if up:
        dirs.append(Path(up))
    if home is not None:
        dirs.append(home)
    else:
        dirs.append(Path.home())
    return _dedupe_paths(dirs)


def _appdata_dirs(home: Path | None) -> list[Path]:
    """Windows %APPDATA% 与 macOS ~/Library/Application Support 候选（去重）。"""
    dirs: list[Path] = []
    ap = os.environ.get("APPDATA")
    if ap:
        dirs.append(Path(ap))
    for base in _user_profile_dirs(home):
        dirs.append(base / "Library" / "Application Support")
    return _dedupe_paths(dirs)


def _collect_files(
    directory: Path,
    patterns: tuple[str, ...],
    recursive: bool = False,
    max_files: int = MAX_FILES_PER_DIR,
) -> list[Path]:
    """收集目录下匹配 pattern 的文件：按 mtime 倒序（最新优先），限量；异常返回空。"""
    try:
        if not directory.is_dir():
            return []
        it = directory.rglob if recursive else directory.glob
        files: list[Path] = []
        for pat in patterns:
            for p in it(pat):
                try:
                    if p.is_file():
                        files.append(p)
                except OSError:
                    continue
        files = _dedupe_paths(files)
        files.sort(
            key=lambda p: (p.stat().st_mtime if p.exists() else 0.0),
            reverse=True,
        )
        return files[:max_files]
    except OSError:
        return []


def _detect_codebuddy(home: Path | None) -> list[AgentTool]:
    """CodeBuddy：sessions（json 元数据）+ projects（jsonl 会话全文）+ history.jsonl。"""
    out: list[AgentTool] = []
    for base in _user_profile_dirs(home):
        dot = base / ".codebuddy"
        sessions = dot / "sessions"
        if sessions.is_dir():
            files = _collect_files(sessions, ("*.json",))
            out.append(AgentTool("codebuddy", sessions, files, "json"))
        projects = dot / "projects"
        if projects.is_dir():
            files = _collect_files(projects, ("*.jsonl",), recursive=True)
            out.append(AgentTool("codebuddy", projects, files, "jsonl"))
        history = dot / "history.jsonl"
        if history.is_file():
            out.append(AgentTool("codebuddy", dot, [history], "codebuddy_history"))
    return out


def _detect_codex(home: Path | None) -> list[AgentTool]:
    """Codex：~/.codex/sessions（rollout jsonl）与 ~/.codex/history。"""
    out: list[AgentTool] = []
    for base in _user_profile_dirs(home):
        dot = base / ".codex"
        for sub in ("sessions", "history"):
            d = dot / sub
            if not d.is_dir():
                continue
            jsonl = _collect_files(d, ("*.jsonl",), recursive=True)
            if jsonl:
                out.append(AgentTool("codex", d, jsonl, "jsonl"))
            jsons = _collect_files(d, ("*.json",), recursive=True)
            if jsons:
                out.append(AgentTool("codex", d, jsons, "json"))
    return out


def _detect_claude_code(home: Path | None) -> list[AgentTool]:
    """Claude Code：~/.claude/projects/*/*.jsonl（每会话一个文件）。"""
    out: list[AgentTool] = []
    for base in _user_profile_dirs(home):
        d = base / ".claude" / "projects"
        if d.is_dir():
            files = _collect_files(d, ("*.jsonl",), recursive=True)
            out.append(AgentTool("claude_code", d, files, "jsonl"))
    return out


def _detect_cursor(home: Path | None) -> list[AgentTool]:
    """Cursor：~/.cursor 与 ~/Library/Application Support/Cursor（Windows %APPDATA%\\Cursor）。"""
    out: list[AgentTool] = []
    for base in _user_profile_dirs(home):
        d = base / ".cursor"
        if d.is_dir():
            files = _collect_files(d, ("*.json", "*.jsonl"), recursive=True)
            fmt = "jsonl" if any(p.suffix == ".jsonl" for p in files) else "json"
            out.append(AgentTool("cursor", d, files, fmt))
    for base in _appdata_dirs(home):
        d = base / "Cursor"
        if d.is_dir():
            files = _collect_files(d, ("*.json", "*.jsonl"), recursive=True)
            fmt = "jsonl" if any(p.suffix == ".jsonl" for p in files) else "json"
            out.append(AgentTool("cursor", d, files, fmt))
    return out


def _detect_chatgpt(home: Path | None) -> list[AgentTool]:
    """ChatGPT Desktop：OpenAI 应用目录（优先 conversations 子目录）。"""
    out: list[AgentTool] = []
    for base in _appdata_dirs(home):
        d = base / "OpenAI"
        if d.is_dir():
            target = d / "conversations" if (d / "conversations").is_dir() else d
            files = _collect_files(target, ("*.json", "*.jsonl"), recursive=True)
            fmt = "jsonl" if any(p.suffix == ".jsonl" for p in files) else "json"
            out.append(AgentTool("chatgpt", target, files, fmt))
    return out


def _detect_gemini(home: Path | None) -> list[AgentTool]:
    """Gemini/其他：~/.gemini、~/.config/gemini（Windows %APPDATA%\\Gemini）尽力探测。"""
    out: list[AgentTool] = []
    for base in _user_profile_dirs(home):
        for d in (base / ".gemini", base / ".config" / "gemini"):
            if d.is_dir():
                files = _collect_files(d, ("*.json", "*.jsonl"), recursive=True)
                fmt = "jsonl" if any(p.suffix == ".jsonl" for p in files) else "json"
                out.append(AgentTool("gemini", d, files, fmt))
    for base in _appdata_dirs(home):
        d = base / "Gemini"
        if d.is_dir():
            files = _collect_files(d, ("*.json", "*.jsonl"), recursive=True)
            fmt = "jsonl" if any(p.suffix == ".jsonl" for p in files) else "json"
            out.append(AgentTool("gemini", d, files, fmt))
    return out


def _detect_grok(home: Path | None) -> list[AgentTool]:
    """Grok (xAI)：~/.grok/sessions/<url编码cwd>/<uuid>/chat_history.jsonl（每会话一个文件）。

    - 目录结构两层：sessions/<URL编码cwd>/<UUID>/chat_history.jsonl；
    - 只收集各 UUID session 目录下的 chat_history.jsonl（会话全文）；
    - 不收集 events.jsonl / updates.jsonl / session_search.sqlite（避免重复会话）；
    - 目录不存在/不可读 → 优雅返回空（绝不报错）。
    """
    out: list[AgentTool] = []
    for base in _user_profile_dirs(home):
        d = base / ".grok" / "sessions"
        if not d.is_dir():
            continue
        files: list[Path] = []
        try:
            for cwd_dir in d.iterdir():
                if not cwd_dir.is_dir():
                    continue  # 跳过 session_search.sqlite 等非目录条目
                # 扁平结构兜底：sessions/<cwd>/chat_history.jsonl
                direct = cwd_dir / "chat_history.jsonl"
                if direct.is_file():
                    files.append(direct)
                    continue
                # 标准两层结构：sessions/<cwd>/<uuid>/chat_history.jsonl
                try:
                    for session_dir in cwd_dir.iterdir():
                        if not session_dir.is_dir():
                            continue
                        f = session_dir / "chat_history.jsonl"
                        if f.is_file():
                            files.append(f)
                except OSError:
                    continue
        except OSError:
            continue
        files = _dedupe_paths(files)
        files.sort(
            key=lambda p: (p.stat().st_mtime if p.exists() else 0.0),
            reverse=True,
        )
        files = files[:MAX_FILES_PER_DIR]
        if files:
            out.append(AgentTool("grok", d, files, "jsonl"))
    return out


def detect_agent_tools(home: Path | None = None) -> list[AgentTool]:
    """探测本机常见 agent 工具，返回按名称排序的 AgentTool 列表（只读）。

    - 覆盖 CodeBuddy / Codex / Claude Code / Cursor / ChatGPT Desktop / Gemini / Grok；
    - 路径不存在时优雅跳过；绝不修改任何 agent 工具文件；
    - `home` 参数用于测试/跨平台模拟：显式 USERPROFILE / APPDATA 环境变量优先。
    """
    tools: list[AgentTool] = []
    tools += _detect_codebuddy(home)
    tools += _detect_codex(home)
    tools += _detect_claude_code(home)
    tools += _detect_cursor(home)
    tools += _detect_chatgpt(home)
    tools += _detect_gemini(home)
    tools += _detect_grok(home)

    # 按 (名称, 解析后的 sessions_dir) 去重，保持稳定顺序
    seen: set[tuple[str, str]] = set()
    out: list[AgentTool] = []
    for t in tools:
        key = (t.name, str(t.sessions_dir.resolve()) if t.sessions_dir else "")
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    out.sort(key=lambda t: (TOOL_DISPLAY.get(t.name, t.name), str(t.sessions_dir or "")))
    return out
