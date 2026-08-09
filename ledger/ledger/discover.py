"""自动发现 workdir / session：扫描本机 agent 会话 → 候选列表（只读）。

基于 E03（agent_detect + session_parser）的自然延伸：把"探测 agent 工具 → 解析会话 →
收集 cwd"串起来，让用户一键发现本机所有被 agent 用过的目录/会话。

session 模型重构（2026-08-09）T02：新增 `CandidateSession` + `discover_sessions()`
作为主视图（同一 workdir 下多个 session **各自成行**）；`discover_workdirs()` 保留
（--by-workdir 兼容视图，目录聚合）。

硬约束：
- 路径一律 `pathlib.Path` + `resolve()`；跨平台（macOS/Windows）
- 复用 E03 的 detect_agent_tools / parse_agent_tool，不重复实现探测逻辑
- discover 本身只读，不写数据库；写操作（sessions 入库 / add+scan）由 CLI/Web 确认触发
- `is_registerable_cwd()` 是只读判定（目录存在 + 非噪声），供 CLI 在 session 入库时
  自动登记受管目录（discover→scan 链路），不违反只读纪律
"""
from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .agent_detect import TOOL_DISPLAY, detect_agent_tools
from .session_parser import (
    SessionRecord,
    corpus_noise_words,
    extract_session_intent,
    parse_agent_tool,
)

# agent 工具自身的目录名（路径中任一部分匹配即视为噪声）
NOISE_AGENT_DIR_NAMES = frozenset({
    ".codex", ".claude", ".openclaw", ".codebuddy", ".cursor",
})


@dataclass
class CandidateWorkdir:
    """发现的候选 workdir：聚合自多个 agent 会话的 cwd。

    - agents：哪些 agent 工具在此目录工作过（如 {"codex", "claude_code"}）
    - session_count：该目录下的会话总数
    - last_used：最近一次会话时间（started_at 字符串，取最大值）
    - exists：目录在磁盘上是否存在
    - already_registered：是否已登记在 dirs 表
    - is_noise / noise_reason：是否被标注为噪声及原因（不删除，让用户看到）
    """

    path: Path
    agents: set[str] = field(default_factory=set)
    session_count: int = 0
    last_used: str = ""
    exists: bool = False
    already_registered: bool = False
    is_noise: bool = False
    noise_reason: str = ""

    def primary_agent(self) -> str:
        """取主来源 agent 名（展示用，按字母序取第一个）。"""
        if not self.agents:
            return ""
        return sorted(self.agents)[0]

    def label(self) -> str:
        """add 时写入 dirs.label 的值（来源 agent 展示名，多 agent 用 + 连接）。"""
        if not self.agents:
            return ""
        names = sorted(TOOL_DISPLAY.get(a, a) for a in self.agents)
        return "+".join(names)


def _temp_dirs() -> set[Path]:
    """收集系统临时目录集合（跨平台，resolve 后比较）。"""
    candidates: list[Path] = [
        Path("/tmp"),
        Path("/private/tmp"),
        Path("/var/tmp"),
    ]
    # Windows / 通用：tempfile.gettempdir() 与环境变量
    try:
        candidates.append(Path(tempfile.gettempdir()))
    except Exception:
        pass
    for env_key in ("TEMP", "TMP", "TMPDIR"):
        val = os.environ.get(env_key)
        if val:
            candidates.append(Path(val))

    resolved: set[Path] = set()
    for p in candidates:
        try:
            resolved.add(p.resolve())
        except (OSError, RuntimeError):
            continue
    return resolved


def _is_noise(path: Path, home: Path) -> tuple[bool, str]:
    """判断路径是否为噪声，返回 (is_noise, reason)。"""
    # 1. 不存在的目录（exists=False 在调用方标注，这里只查规则）

    # 2. 用户 home 根本身
    try:
        if path == home:
            return True, "用户主目录"
    except (OSError, RuntimeError):
        pass

    # 3. agent 工具自身目录（路径名匹配 .codex/.claude/.openclaw/.codebuddy/.cursor 或在其下）
    parts = path.parts
    for part in parts:
        if part in NOISE_AGENT_DIR_NAMES:
            return True, f"agent 工具目录（{part}）"

    # 更精确：检查是否在 home 下的 agent 工具目录内
    try:
        for name in NOISE_AGENT_DIR_NAMES:
            agent_dir = home / name
            if path == agent_dir or agent_dir in path.parents:
                return True, f"agent 工具目录（{name}）"
    except (OSError, RuntimeError):
        pass

    # 4. 系统临时目录
    for td in _temp_dirs():
        try:
            if path == td or td in path.parents:
                return True, "系统临时目录"
        except (OSError, RuntimeError):
            continue

    return False, ""


def is_registerable_cwd(cwd: Path | None, home: Path | None = None) -> tuple[bool, str]:
    """cwd 是否可作为受管目录自动登记：目录存在 + 非噪声（复用 _is_noise 规则）。

    返回 (ok, reason)；ok=False 时 reason 说明跳过原因（无 cwd/目录不存在/噪声/解析失败）。
    只读判定、不写数据库 —— 供 CLI `discover` 入库 session 时自动登记受管目录
    （修复 discover→scan 链路：scan_all 只扫 dirs 表已登记目录，dirs 为空则产出文件
    永远扫不到）。
    """
    if cwd is None:
        return False, "无 cwd"
    if home is None:
        home = Path.home()
    try:
        home = home.resolve()
    except (OSError, RuntimeError):
        pass
    try:
        resolved = cwd.resolve()
    except (OSError, RuntimeError, ValueError):
        return False, "路径解析失败"
    if not resolved.is_dir():
        return False, "目录不存在"
    is_noise, reason = _is_noise(resolved, home)
    if is_noise:
        return False, reason
    return True, ""


def discover_workdirs(
    home: Path | None = None,
    registered_paths: set[str] | None = None,
) -> list[CandidateWorkdir]:
    """扫描本机 agent 会话，发现并聚合候选 workdir（只读）。

    - home：探测 agent 工具时的主目录（测试/跨平台模拟用），默认走 detect_agent_tools 的逻辑
    - registered_paths：已登记在 dirs 表的路径字符串集合（调用方从 DB 查询传入），
      用于标注 already_registered
    - 返回按 session_count 降序排列的 CandidateWorkdir 列表
    """
    if home is None:
        home = Path.home()
    try:
        home = home.resolve()
    except (OSError, RuntimeError):
        pass

    if registered_paths is None:
        registered_paths = set()

    # 1. 探测 agent 工具 + 解析会话
    tools = detect_agent_tools(home)

    # 聚合：path → {agents, session_count, last_used}
    agg: dict[str, dict] = {}

    for tool in tools:
        records = parse_agent_tool(tool)
        for rec in records:
            cwd = (rec.cwd or "").strip()
            if not cwd:
                continue
            try:
                resolved = str(Path(cwd).resolve())
            except (OSError, RuntimeError, ValueError):
                resolved = cwd

            if resolved not in agg:
                agg[resolved] = {
                    "agents": set(),
                    "session_count": 0,
                    "last_used": "",
                }
            entry = agg[resolved]
            entry["agents"].add(tool.name)
            entry["session_count"] += 1
            ts = rec.started_at or ""
            if ts and (not entry["last_used"] or ts > entry["last_used"]):
                entry["last_used"] = ts

    # 2. 构建 CandidateWorkdir
    candidates: list[CandidateWorkdir] = []
    for resolved_str, info in agg.items():
        try:
            path = Path(resolved_str)
        except (OSError, RuntimeError, ValueError):
            continue

        exists = path.is_dir()
        already_registered = resolved_str in registered_paths

        is_noise_flag = False
        noise_reason = ""
        if not exists:
            is_noise_flag = True
            noise_reason = "目录不存在"
        else:
            is_noise_flag, noise_reason = _is_noise(path, home)

        candidates.append(CandidateWorkdir(
            path=path,
            agents=info["agents"],
            session_count=info["session_count"],
            last_used=info["last_used"],
            exists=exists,
            already_registered=already_registered,
            is_noise=is_noise_flag,
            noise_reason=noise_reason,
        ))

    # 3. 按 session_count 降序排列
    candidates.sort(key=lambda c: (-c.session_count, c.path))
    return candidates


@dataclass
class CandidateSession:
    """发现的候选 session：一次对话 = 一个候选（同 cwd 多 session 各自成行）。

    - intents：per-session 意图词（extract_session_intent，互不污染）
    - already_imported：是否已入库（(tool, session_id) 命中 sessions 表）
    - workdir_registered：cwd 是否已登记在 dirs 表（未登记不影响入库，仅标注）
    - is_noise / noise_reason：噪声标注（home 根/工具目录/临时目录/目录不存在）
    """

    tool: str = ""
    session_id: str = ""
    cwd: Path | None = None
    started_at: str = ""
    ended_at: str = ""
    intents: list[str] = field(default_factory=list)
    prompt_count: int = 0
    file_count: int = 0
    source_file: str = ""
    format: str = "jsonl"
    exists: bool = False
    is_noise: bool = False
    noise_reason: str = ""
    already_imported: bool = False
    workdir_registered: bool = False


def _within(path: Path, base: Path) -> bool:
    """path 是否位于 base 目录（含子树）。路径解析失败返回 False。"""
    try:
        p = path.resolve()
        b = base.resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    try:
        return p == b or b in p.parents
    except OSError:
        return False


def discover_sessions(
    home: Path | None = None,
    registered_cwds: set[str] | None = None,
    imported_keys: set[tuple[str, str]] | None = None,
    workdir: str | None = None,
    tool: str | None = None,
    limit: int = 100,
) -> list[CandidateSession]:
    """扫描本机 agent 会话，发现候选 session（主视图，只读）。

    - home：探测 agent 工具时的主目录（测试/跨平台模拟用）
    - registered_cwds：已登记在 dirs 表的路径字符串集合（标注 workdir_registered）
    - imported_keys：已入库 (tool, session_id) 集合（标注 already_imported）
    - workdir：只返回 cwd 在该目录（或子树）的 session
    - tool：只返回指定工具的 session
    - limit：最多返回 N 条（默认 100，海量 session 保护）
    - 返回按 started_at 降序排列的 CandidateSession 列表
    """
    if home is None:
        home = Path.home()
    try:
        home = home.resolve()
    except (OSError, RuntimeError):
        pass

    if registered_cwds is None:
        registered_cwds = set()
    if imported_keys is None:
        imported_keys = set()

    tools = detect_agent_tools(home)
    candidates: list[CandidateSession] = []
    # 先解析全部记录，统一计算语料级文档频率噪声（a1-6/answer 等环境词），
    # 再逐 session 提取过滤后的意图词——保证各 session 的过滤口径一致。
    tool_records: list[tuple[AgentTool, list[SessionRecord]]] = []
    all_records: list[SessionRecord] = []
    for t in tools:
        if tool and t.name != tool:
            continue
        try:
            records = parse_agent_tool(t)
        except (OSError, ValueError):
            continue  # 容错：单工具解析失败跳过，不中断
        tool_records.append((t, records))
        all_records.extend(records)
    noise_words = corpus_noise_words(all_records)
    for t, records in tool_records:
        for rec in records:
            cwd_str = (rec.cwd or "").strip()
            cwd: Path | None = None
            exists = False
            if cwd_str:
                try:
                    cwd = Path(cwd_str).resolve()
                except (OSError, RuntimeError, ValueError):
                    cwd = Path(cwd_str)
                exists = cwd.is_dir()

            is_noise_flag = False
            noise_reason = ""
            if cwd is None:
                # 无 cwd（cursor/chatgpt/gemini 常见）：不关联 dirs、标"目录未登记"
                is_noise_flag = False
            elif not exists:
                is_noise_flag = True
                noise_reason = "目录不存在"
            else:
                is_noise_flag, noise_reason = _is_noise(cwd, home)

            key = (rec.tool, rec.session_id)
            candidates.append(CandidateSession(
                tool=rec.tool,
                session_id=rec.session_id,
                cwd=cwd,
                started_at=rec.started_at or "",
                ended_at=rec.ended_at or "",
                intents=extract_session_intent(rec, noise_words=noise_words),
                prompt_count=len(rec.prompts),
                file_count=len(rec.files),
                source_file=rec.source_file or "",
                format=rec.format or "jsonl",
                exists=exists,
                is_noise=is_noise_flag,
                noise_reason=noise_reason,
                already_imported=key in imported_keys,
                workdir_registered=(str(cwd) in registered_cwds) if cwd is not None else False,
            ))

    # 过滤
    if workdir:
        try:
            wd = Path(workdir).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            wd = Path(workdir)
        candidates = [c for c in candidates if c.cwd is not None and _within(c.cwd, wd)]

    candidates.sort(key=lambda c: c.started_at, reverse=True)
    return candidates[:max(1, limit)]


# ---------------------------------------------------------------------------
# R2 下沉：CLI discover 的业务规则（纯逻辑，零展示；展示留在 cli.py）
# ---------------------------------------------------------------------------


def register_session_dirs(
    conn, candidates, register: bool | None = None
) -> dict:
    """把候选 session 的有效 cwd 登记为受管目录（dirs 表，幂等）。

    动机：scan_all 只扫 dirs 表已登记目录；discover 只入库 sessions 不登记 dirs，
    会导致 `discover --yes → scan` 链路扫 0 个文件（用户拿不到产出）。本函数在
    session 入库时把其 cwd 同步登记为受管目录，让紧随的 scan 能扫到产出。

    register 三态（对应 discover 的 --register-dirs/--no-register-dirs 选项）：
      - None（默认 auto）：仅登记"探测到产出（file_count>0）且目录存在且非噪声"的
        cwd —— 避免历史几十个空目录污染 dirs，聚焦有产出的 session；
      - True（--register-dirs）：登记全部"目录存在且非噪声"的 cwd（显式全量）；
      - False（--no-register-dirs）：不登记，保持纯 session 入库（兼容旧行为）。

    有效性判定：复用 is_registerable_cwd（目录存在 + 复用 _is_noise 规则，
    自动跳过用户主目录 / agent 工具目录 / 系统临时目录 / 不存在目录 / 无 cwd）。
    幂等：dirs.path UNIQUE + INSERT OR IGNORE，已登记路径自动跳过。
    容错：单条写入失败不中断；label 聚合同一目录的多 agent 工具展示名（如
    "Codex+Claude Code"），便于识别来源。
    返回 {"registered", "already", "skipped", "reasons"}。
    """
    if register is False:
        return {"registered": 0, "already": 0, "skipped": 0, "reasons": {}}

    by_path: dict[str, set[str]] = {}
    skipped_paths: set[str] = set()
    reasons: dict[str, int] = {}

    def _skip(reason: str, key: str | None = None) -> None:
        reasons[reason] = reasons.get(reason, 0) + 1
        if key is not None:
            skipped_paths.add(key)

    for c in candidates:
        if c.cwd is None:
            _skip("无 cwd")
            continue
        try:
            key = str(c.cwd.resolve())
        except (OSError, RuntimeError, ValueError):
            _skip("路径解析失败")
            continue
        # auto 模式：只登记"探测到产出"的 session cwd（file_count=0 的纯对话跳过）
        if register is not True and c.file_count <= 0:
            _skip("无产出（file_count=0）", key)
            continue
        ok, reason = is_registerable_cwd(c.cwd)
        if not ok:
            _skip(reason, key)
            continue
        by_path.setdefault(key, set()).add(c.tool)

    registered = 0
    already = 0
    for path, tools in sorted(by_path.items()):
        label = "+".join(sorted(TOOL_DISPLAY.get(t, t) for t in tools)) or "session-auto"
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO dirs(path, label) VALUES(?, ?)", (path, label)
            )
            if cur.rowcount:
                registered += 1
            else:
                already += 1
        except Exception:
            # 单条失败（极少见，如 path 格式异常）不中断整批
            already += 1
    conn.commit()
    return {
        "registered": registered,
        "already": already,
        "skipped": len(skipped_paths),
        "reasons": reasons,
    }


def add_workdirs(conn, candidates) -> list[dict]:
    """把候选目录写入 dirs 表（幂等 add）。返回有序结果（保持 candidates 顺序）。

    每项 {"status": "added"|"skipped", "path": str, "label": str}：
    - added：INSERT 成功（dirs.path UNIQUE）；
    - skipped：已登记（唯一键冲突）等写入失败——幂等跳过，不中断整批。
    label 取候选的 label()（来源 agent 展示名，多 agent 用 + 连接）。
    """
    results: list[dict] = []
    for c in candidates:
        label = c.label()
        try:
            conn.execute("INSERT INTO dirs(path, label) VALUES(?, ?)", (str(c.path), label))
            conn.commit()
            results.append({"status": "added", "path": str(c.path), "label": label})
        except Exception:
            results.append({"status": "skipped", "path": str(c.path), "label": label})
    return results
