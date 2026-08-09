"""CLI 入口：ledger 命令。

用法示例：
  ledger init                初始化（--db 或 LEDGER_DB 指定演示库）
  ledger add ~/projects/x    登记受管目录
  ledger scan                扫描全部受管目录
  ledger find 抖音数据       检索
  ledger tasks               任务时间线
  ledger unclassified        未归类文件列表
  ledger task 3              任务详情
  ledger task rename 3 标题  改任务标题（写操作，需 --yes 或确认）
  ledger task merge 1 2      合并任务（2 并入 1）
  ledger task split 3 5 6    拆分：把文件移出任务
  ledger archive 3 --yes     归档任务（移动 + 快捷方式）
  ledger open 12             打开文件
  ledger serve               启动本地面板
  ledger config show         查看配置（LLM api_key 打码）
  ledger config set llm.base_url https://api.siliconflow.cn/v1   设置配置
  ledger config set llm.enabled true                             启用 LLM
"""
from __future__ import annotations

import os
import subprocess
import sys
import webbrowser
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .archive import archive_task
from .config import Config
from .db import ensure_db, init_db
from .llm_client import as_bool, as_float, as_int
from .scanner import ScanStats, scan_all
from .search import find_related_tasks, search
from . import taskops

app = typer.Typer(
    name="ledger",
    help="产出台账 —— AI 产出物资产管理系统：让每次 AI 工作的产出可检索、可理解、可追溯。",
    add_completion=False,
    no_args_is_help=True,
)
console = Console()

CATEGORY_ICON = {
    "data": "📊", "script": "🐍", "log": "📜", "doc": "📄",
    "image": "🖼️", "archive": "🗜️", "other": "📦",
}


# ---- E01：config 命令组 ---------------------------------------------------

def _set_config_value(cfg: Config, key: str, value: str) -> None:
    """按点分键设置配置（llm.* / scan.* / cluster.*）；非法键抛 ValueError。"""
    v = value.strip()
    if key == "llm.provider":
        cfg.llm.provider = v
    elif key == "llm.base_url":
        cfg.llm.base_url = v
    elif key == "llm.model":
        cfg.llm.model = v
    elif key == "llm.api_key":
        if not v:
            raise ValueError("api_key 不能为空（清空请直接编辑配置文件）")
        cfg.llm.api_key = v
    elif key == "llm.enabled":
        cfg.llm.enabled = as_bool(v, cfg.llm.enabled)
    elif key == "llm.timeout":
        cfg.llm.timeout = as_float(v, cfg.llm.timeout)
    elif key == "llm.temperature":
        cfg.llm.temperature = as_float(v, cfg.llm.temperature)
    elif key == "scan.max_depth":
        cfg.scan.max_depth = as_int(v, cfg.scan.max_depth)
    elif key == "scan.skip_hidden":
        cfg.scan.skip_hidden = as_bool(v, cfg.scan.skip_hidden)
    elif key == "cluster.window_minutes":
        cfg.cluster.window_minutes = as_int(v, cfg.cluster.window_minutes)
    elif key == "cluster.min_similarity":
        cfg.cluster.min_similarity = as_float(v, cfg.cluster.min_similarity)
    elif key == "cluster.session_merge_enabled":
        cfg.cluster.session_merge_enabled = as_bool(v, cfg.cluster.session_merge_enabled)
    elif key == "cluster.session_merge_similarity":
        cfg.cluster.session_merge_similarity = as_float(v, cfg.cluster.session_merge_similarity)
    else:
        raise ValueError(f"未知配置键：{key}（支持 llm.* / scan.* / cluster.*）")


config_app = typer.Typer(help="查看/修改配置（LLM 等，E01）", no_args_is_help=True)


@config_app.command("show")
def config_show_cmd():
    """查看当前配置（LLM 的 api_key 打码显示）。"""
    cfg = Config.load()
    table = Table(title="当前配置", show_lines=True, header_style="bold")
    table.add_column("项")
    table.add_column("值")
    table.add_row("配置文件", str(cfg.config_path))
    table.add_row("数据库", str(cfg.db_path))
    table.add_row("扫描 max_depth", str(cfg.scan.max_depth))
    table.add_row("聚类时间窗（分钟）", str(cfg.cluster.window_minutes))
    table.add_row("聚类相似度阈值", f"{cfg.cluster.min_similarity:.2f}")
    table.add_row("LLM provider", cfg.llm.provider or "—")
    table.add_row("LLM base_url", cfg.llm.base_url or "（未配置）")
    table.add_row("LLM model", cfg.llm.model or "—")
    table.add_row("LLM 启用", "是" if cfg.llm.enabled else "否")
    table.add_row("LLM api_key", cfg.llm.masked()["api_key"] or "（未设置）")
    if cfg.llm.available():
        status = "[green]可用[/]"
    elif cfg.llm.is_complete():
        status = "[yellow]配置完整但未启用[/]（ledger config set llm.enabled true）"
    else:
        status = "[red]未配置/不完整[/]（缺 base_url/api_key/model）"
    table.add_row("LLM 状态", status)
    console.print(table)
    console.print(
        "设置示例：\n"
        "  ledger config set llm.base_url https://api.siliconflow.cn/v1\n"
        "  ledger config set llm.model deepseek-ai/DeepSeek-V4-Flash\n"
        "  ledger config set llm.api_key sk-xxx\n"
        "  ledger config set llm.enabled true"
    )


@config_app.command("set")
def config_set_cmd(
    key: str = typer.Argument(..., help="配置键，如 llm.base_url / llm.api_key / llm.enabled / scan.max_depth"),
    value: str = typer.Argument(..., help="配置值"),
):
    """设置配置项并写入 config.json（api_key 不回显完整值）。"""
    cfg = Config.load()
    try:
        _set_config_value(cfg, key, value)
    except ValueError as e:
        console.print(f"[red]✗ {e}[/]")
        raise typer.Exit(1)
    try:
        cfg.save()
    except OSError as e:
        console.print(f"[red]✗ 保存失败：{e}[/]")
        raise typer.Exit(1)
    display = cfg.llm.masked()["api_key"] if key == "llm.api_key" else value
    console.print(f"[green]✓ 已设置 {key} = {display}[/]")


app.add_typer(config_app, name="config")


def _default_db_path() -> Path:
    """默认数据库路径：环境变量 LEDGER_DB 优先（演示隔离 R6），否则 ~/.ledger/ledger.db。"""
    from .config import Config

    return Config.load().db_path


def _db_conn():
    return ensure_db(_default_db_path())


@app.command("init")
def init_cmd(db: Path = typer.Option(None, "--db", help="数据库文件路径（默认 LEDGER_DB 或 ~/.ledger/ledger.db）")):
    """初始化台账数据库。"""
    path = Path(db).resolve() if db is not None else _default_db_path()
    init_db(path)
    console.print(Panel.fit(
        f"[bold green]✓ 台账已初始化[/]\n数据库：{path}\n\n"
        f"下一步：\n  [cyan]ledger add <workdir>[/]  登记你的工作目录\n  [cyan]ledger scan[/]          开始扫描索引",
        title="产出台账 Ledger",
    ))


@app.command("add")
def add_cmd(
    path: Path = typer.Argument(..., help="要登记为受管目录的路径"),
    label: str = typer.Option("", "--label", "-l", help="目录标签（如来源 agent 名）"),
):
    """登记一个受管目录（workdir）。"""
    p = path.expanduser().resolve()
    if not p.is_dir():
        console.print(f"[red]✗ 目录不存在：{p}[/]")
        raise typer.Exit(1)
    conn = _db_conn()
    try:
        conn.execute("INSERT INTO dirs(path, label) VALUES(?, ?)", (str(p), label))
        conn.commit()
        console.print(f"[bold green]✓ 已登记：[/]{p}" + (f"（{label}）" if label else ""))
        console.print(f"  运行 [cyan]ledger scan[/] 开始索引该目录")
    except Exception:
        console.print(f"[yellow]目录可能已登记（{p}）[/]")


@app.command("discover")
def discover_cmd(
    yes: bool = typer.Option(False, "--yes", help="跳过确认，批量入库所有新且非噪声的 session"),
    workdir: str = typer.Option(None, "--workdir", help="只显示 cwd 在该目录（或子树）的 session"),
    tool: str = typer.Option(None, "--tool", help="只显示指定工具的 session（如 codex/codebuddy/claude_code）"),
    limit: int = typer.Option(100, "--limit", help="最多显示 N 个 session（默认 100）"),
    by_workdir: bool = typer.Option(False, "--by-workdir", help="切换到旧目录聚合视图（add 受管目录）"),
    no_scan: bool = typer.Option(False, "--no-scan", help="入库后不自动扫描（兼容旧行为）"),
    register_dirs: bool | None = typer.Option(
        None,
        "--register-dirs/--no-register-dirs",
        help="入库时自动登记受管目录（默认：仅登记有产出的有效 cwd；--register-dirs 登记全部有效 cwd；--no-register-dirs 不登记）",
    ),
):
    """自动发现 agent 会话：主视图为 session 卡片（同一 workdir 下多 session 各自成行）。

    扫描本机 CodeBuddy/Codex/Claude Code 等 agent 会话，以"一次对话（session）"为单位
    列出候选（工具/会话/时间/意图/目录/状态），供勾选入库；入库写 sessions 表（幂等）。
    入库时自动把"有效 session cwd"登记为受管目录（dirs 表，幂等），让紧随的
    `ledger scan` 能扫到这些目录里的产出文件（修复 discover→scan 链路）；
    默认只登记"探测到产出（file_count>0）且目录存在且非噪声"的 cwd，避免几十个
    历史空目录污染 dirs；--register-dirs 登记全部有效 cwd，--no-register-dirs 不登记。
    --by-workdir 切换到旧目录聚合视图（聚合 cwd 供 add 登记受管目录）。
    """
    from .agent_detect import TOOL_DISPLAY
    from .discover import discover_sessions
    from .session_store import SessionStore

    conn = _db_conn()

    # 旧目录聚合视图（兼容）：add 受管目录 + scan
    if by_workdir:
        _discover_workdirs_view(conn, yes, no_scan)
        return

    # ---- session 卡片主视图（核心诉求：同一 workdir 下多 session 各自成行）----
    registered = {r["path"] for r in conn.execute("SELECT path FROM dirs").fetchall()}
    imported = {
        (r["tool"], r["session_id"])
        for r in conn.execute("SELECT tool, session_id FROM sessions").fetchall()
    }

    console.print("[cyan]正在扫描本机 agent 会话……[/]")
    candidates = discover_sessions(
        registered_cwds=registered,
        imported_keys=imported,
        workdir=workdir,
        tool=tool,
        limit=limit,
    )

    if not candidates:
        console.print("[yellow]未发现任何 agent 会话。[/]")
        console.print("  先用 agent 工具工作过（CodeBuddy / Codex / Claude Code 等），再运行此命令。")
        return

    # 统计
    noise_count = sum(1 for c in candidates if c.is_noise)
    imported_count = sum(1 for c in candidates if c.already_imported)
    new_count = len(candidates) - noise_count - imported_count

    # 展示候选表格
    table = Table(title=f"发现 {len(candidates)} 个 session", show_lines=True, header_style="bold")
    table.add_column("#", justify="right", style="dim")
    table.add_column("工具")
    table.add_column("会话")
    table.add_column("时间")
    table.add_column("意图")
    table.add_column("产出", justify="right")
    table.add_column("所属目录", no_wrap=False)
    table.add_column("状态")

    for i, c in enumerate(candidates, 1):
        display = TOOL_DISPLAY.get(c.tool, c.tool)
        if c.is_noise:
            status = f"[dim]噪声（{c.noise_reason}）[/]"
        elif c.already_imported:
            status = "[blue]已入库[/]"
        else:
            status = "[green]🆕 新[/]"
        if not c.workdir_registered:
            status += "[yellow] · 目录未登记[/]"
        path_style = "dim" if c.is_noise else ""
        path_str = str(c.cwd) if c.cwd is not None else "（无 cwd）"
        table.add_row(
            str(i),
            display,
            c.session_id[:10] or "—",
            (c.started_at or "")[:13] or "—",
            ";".join(c.intents[:3]) or "—",
            _session_output_cell(c),
            path_str if not c.is_noise else f"[dim]{path_str}[/]",
            status,
        )
    console.print(table)
    console.print(
        f"共 {len(candidates)} 个：[green]{new_count} 新[/] · "
        f"[blue]{imported_count} 已入库[/] · [dim]{noise_count} 噪声[/]"
    )
    console.print(
        "[dim]注：产出列=探测阶段会话涉及文件数（tool_use 提及）；0 标「无产出」。"
        "已入库真实文件数见 [cyan]ledger sessions list[/]。[/]"
    )

    # --yes：批量入库所有新且非噪声的 session
    if yes:
        to_import = [c for c in candidates if not c.is_noise and not c.already_imported]
        # 先登记受管目录再入库：import_candidates 内的 attach_dir_ids 会回填 sessions.dir_id
        dir_stats = _register_session_dirs(conn, candidates, register=register_dirs)
        if not to_import:
            console.print("[yellow]没有需要入库的候选（新且非噪声）。[/]")
            _print_register_dirs_result(dir_stats)
            return
        stats = SessionStore.import_candidates(conn, to_import)
        _print_session_import_result(stats)
        _print_register_dirs_result(dir_stats)
        return

    # 交互式勾选
    selectable = [(i, c) for i, c in enumerate(candidates, 1)
                  if not c.is_noise and not c.already_imported]
    if not selectable:
        console.print("[yellow]没有可入库的候选（全部为噪声或已入库）。[/]")
        return

    console.print(
        "\n[bold]输入要入库的编号（逗号分隔），或 all / none：[/]", style="cyan"
    )
    choice = typer.prompt("编号", default="none", show_default=False)

    choice = choice.strip().lower()
    if choice in ("none", "n", ""):
        console.print("[yellow]已取消[/]")
        return
    if choice in ("all", "a"):
        selected = [c for _, c in selectable]
    else:
        indices: set[int] = set()
        for part in choice.replace("，", ",").split(","):
            part = part.strip()
            if part.isdigit():
                indices.add(int(part))
        selected = [c for i, c in selectable if i in indices]

    if not selected:
        console.print("[yellow]未选中任何 session[/]")
        return

    stats = SessionStore.import_candidates(conn, selected)
    _print_session_import_result(stats)
    dir_stats = _register_session_dirs(conn, selected, register=register_dirs)
    _print_register_dirs_result(dir_stats)


def _session_output_cell(c) -> str:
    """discover 产出列：探测阶段=会话涉及文件数（tool_use 提及）；0 → 无产出标注。"""
    if c.file_count <= 0:
        return "[yellow]无产出[/]"
    return f"{c.file_count}"


def _print_session_import_result(stats: dict) -> None:
    """入库结果提示（discover 主视图共用）。"""
    console.print(Panel.fit(
        f"入库 session：[bold green]{stats['imported']}[/] 条 · 跳过 [bold]{stats['skipped']}[/] 条",
        title="Session 入库完成",
    ))
    console.print(
        "下一步：[cyan]ledger link --yes[/] 注入意图词 · [cyan]ledger scan[/] 索引产出并按 session 聚类\n"
        "查看已入库：[cyan]ledger sessions list[/]"
    )


def _register_session_dirs(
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

    有效性判定：复用 discover.is_registerable_cwd（目录存在 + 复用 _is_noise 规则，
    自动跳过用户主目录 / agent 工具目录 / 系统临时目录 / 不存在目录 / 无 cwd）。
    幂等：dirs.path UNIQUE + INSERT OR IGNORE，已登记路径自动跳过。
    容错：单条写入失败不中断；label 聚合同一目录的多 agent 工具展示名（如
    "Codex+Claude Code"），便于识别来源。
    返回 {"registered", "already", "skipped", "reasons"}。
    """
    from .agent_detect import TOOL_DISPLAY
    from .discover import is_registerable_cwd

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


def _print_register_dirs_result(stats: dict) -> None:
    """自动登记受管目录的结果提示（discover 主视图共用）。"""
    registered = stats["registered"]
    if registered:
        console.print(
            f"[bold green]✓ 已登记 {registered} 个受管目录[/]（来源：agent 会话）"
        )
        if stats.get("already"):
            console.print(f"[dim]  另 {stats['already']} 个目录已登记过（幂等跳过）[/]")
        console.print("  下一步：[cyan]ledger scan[/] 索引这些目录中的产出文件")
        return
    other = stats.get("skipped", 0) + stats.get("already", 0)
    if other:
        console.print(
            f"[dim]本次未新增受管目录（跳过 {other} 个：无 cwd/无产出/目录不存在或噪声/已登记）。"
            f"手动登记：[cyan]ledger add <目录>[/] · 查看：[cyan]ledger dirs[/][/]"
        )


def _discover_workdirs_view(conn, yes: bool, no_scan: bool) -> None:
    """旧目录聚合视图：聚合 cwd 候选，供 add 登记受管目录（兼容 --by-workdir）。"""
    from .agent_detect import TOOL_DISPLAY
    from .discover import discover_workdirs

    registered = {r["path"] for r in conn.execute("SELECT path FROM dirs").fetchall()}

    console.print("[cyan]正在扫描本机 agent 会话（按目录聚合）……[/]")
    candidates = discover_workdirs(registered_paths=registered)

    if not candidates:
        console.print("[yellow]未发现任何 agent 会话的 cwd。[/]")
        console.print("  先用 agent 工具在目标目录工作过，再运行此命令。")
        return

    noise_count = sum(1 for c in candidates if c.is_noise)
    registered_count = sum(1 for c in candidates if c.already_registered)
    new_count = len(candidates) - noise_count - registered_count

    table = Table(title=f"发现 {len(candidates)} 个候选目录", show_lines=True, header_style="bold")
    table.add_column("#", justify="right", style="dim")
    table.add_column("路径", no_wrap=False)
    table.add_column("来源 agent")
    table.add_column("会话数", justify="right")
    table.add_column("最近使用")
    table.add_column("状态")

    for i, c in enumerate(candidates, 1):
        agents = "+".join(sorted(TOOL_DISPLAY.get(a, a) for a in c.agents)) or "—"
        if c.is_noise:
            status = f"[dim]噪声（{c.noise_reason}）[/]"
        elif c.already_registered:
            status = "[blue]已注册[/]"
        else:
            status = "[green]新[/]"
        path_style = "dim" if c.is_noise else ""
        table.add_row(
            str(i),
            str(c.path) if not c.is_noise else f"[dim]{c.path}[/]",
            agents,
            str(c.session_count),
            c.last_used[:16] or "—",
            status,
        )
    console.print(table)
    console.print(
        f"共 {len(candidates)} 个候选：[green]{new_count} 新[/] · "
        f"[blue]{registered_count} 已注册[/] · [dim]{noise_count} 噪声[/]"
    )

    if yes:
        to_add = [c for c in candidates if not c.is_noise and not c.already_registered]
        if not to_add:
            console.print("[yellow]没有需要新增的候选（非噪声且未注册）。[/]")
            return
        _do_add_and_scan(conn, to_add, no_scan)
        return

    selectable = [(i, c) for i, c in enumerate(candidates, 1)
                  if not c.is_noise and not c.already_registered]
    if not selectable:
        console.print("[yellow]没有可新增的候选（全部为噪声或已注册）。[/]")
        return

    console.print(
        "\n[bold]输入要登记的编号（逗号分隔），或 all / none：[/]", style="cyan"
    )
    choice = typer.prompt("编号", default="none", show_default=False)

    choice = choice.strip().lower()
    if choice in ("none", "n", ""):
        console.print("[yellow]已取消[/]")
        return
    if choice in ("all", "a"):
        selected = [c for _, c in selectable]
    else:
        indices: set[int] = set()
        for part in choice.replace("，", ",").split(","):
            part = part.strip()
            if part.isdigit():
                indices.add(int(part))
        selected = [c for i, c in selectable if i in indices]

    if not selected:
        console.print("[yellow]未选中任何目录[/]")
        return

    _do_add_and_scan(conn, selected, no_scan)


def _do_add_and_scan(conn, candidates, no_scan: bool) -> None:
    """对选中的候选执行 add（label=来源 agent）+ scan。"""
    added = 0
    skipped = 0
    for c in candidates:
        label = c.label()
        try:
            conn.execute("INSERT INTO dirs(path, label) VALUES(?, ?)", (str(c.path), label))
            conn.commit()
            console.print(f"  [green]✓ 已登记：[/]{c.path}（{label}）")
            added += 1
        except Exception:
            console.print(f"  [blue]· 已存在：[/]{c.path}")
            skipped += 1

    if no_scan:
        console.print(f"\n[bold]完成：新增 {added} · 跳过 {skipped}（未扫描）[/]")
        return

    console.print(f"\n[cyan]新增 {added} 个目录，开始扫描……[/]")
    result = scan_all(conn)
    total_new = sum(
        s.new for s in result["dirs"].values()
        if not isinstance(s, dict)
    )
    console.print(
        Panel.fit(
            f"新增 [bold green]{added}[/] 目录 · 扫描新增 [bold]{total_new}[/] 文件 · "
            f"新建任务 [bold]{result['tasks_created']}[/]",
            title="发现并登记完成",
        )
    )


@app.command("dirs")
def dirs_cmd():
    """列出所有受管目录。"""
    conn = _db_conn()
    rows = conn.execute("SELECT * FROM dirs ORDER BY id").fetchall()
    if not rows:
        console.print("[yellow]还没有受管目录，用 [bold]ledger add <目录>[/bold] 添加[/]")
        return
    table = Table(title="受管目录", show_lines=True)
    table.add_column("ID", justify="right")
    table.add_column("路径")
    table.add_column("标签")
    table.add_column("状态")
    table.add_column("文件数", justify="right")
    table.add_column("登记时间")
    for r in rows:
        cnt = conn.execute("SELECT COUNT(*) c FROM files WHERE dir_id=?", (r["id"],)).fetchone()["c"]
        table.add_row(
            str(r["id"]), r["path"],
            r["label"] or "—",
            "[green]启用[/]" if r["enabled"] else "[red]停用[/]",
            str(cnt),
            r["added_at"],
        )
    console.print(table)
    console.print(f"共 {len(rows)} 个目录；索引文件数见 [cyan]ledger scan[/] 输出")


@app.command("rm")
def rm_cmd(
    dir_id: int = typer.Argument(..., help="目录 ID（[cyan]ledger dirs[/] 查看）"),
    keep_files: bool = typer.Option(
        False, "--keep-files", help="仅注销目录，保留已索引的文件记录"
    ),
    yes: bool = typer.Option(False, "--yes", help="跳过确认"),
):
    """移除受管目录。默认删除该目录及其索引文件记录（彻底撤销）；--keep-files 仅注销目录。"""
    conn = _db_conn()
    row = conn.execute("SELECT id, path FROM dirs WHERE id=?", (dir_id,)).fetchone()
    if row is None:
        console.print(f"[red]✗ 目录 ID {dir_id} 不存在[/]")
        raise typer.Exit(1)
    n_files = conn.execute(
        "SELECT COUNT(*) c FROM files WHERE dir_id=?", (dir_id,)
    ).fetchone()["c"]
    action = (
        f"删除目录并清除其 {n_files} 条文件记录"
        if not keep_files
        else f"仅注销目录（保留 {n_files} 条文件记录）"
    )
    if not yes and not typer.confirm(f"确定{action}？\n  {row['path']}"):
        console.print("已取消")
        return
    with conn:
        conn.execute("DELETE FROM dirs WHERE id=?", (dir_id,))
        if not keep_files:
            conn.execute("DELETE FROM files WHERE dir_id=?", (dir_id,))
            # 清除因此变空的自动任务（避免幽灵任务卡）
            conn.execute(
                """DELETE FROM tasks WHERE id NOT IN
                   (SELECT DISTINCT task_id FROM files WHERE task_id IS NOT NULL)"""
            )
    console.print(f"[green]✓ 已移除目录 #{dir_id} {row['path']}[/]")


@app.command("scan")
def scan_cmd(
    dir: str = typer.Option(None, "--dir", help="只扫描指定目录：目录 ID 或路径（须已登记）"),
):
    """扫描全部（或指定）受管目录，索引新产出。"""
    conn = _db_conn()
    console.print("[cyan]开始扫描……[/]")

    if dir is not None and dir.isdigit():
        # 支持按目录 ID 指定（与路径兼容）
        row = conn.execute("SELECT path FROM dirs WHERE id=?", (int(dir),)).fetchone()
        if row is None:
            console.print(f"[red]✗ 目录 ID {dir} 不存在（[cyan]ledger dirs[/] 查看）[/]")
            raise typer.Exit(1)
        dir = row["path"]

    def progress(name: str, stats: ScanStats):
        # 每 50 个文件刷新一次状态行
        if stats.scanned % 50 == 0:
            console.print(f"\r  已扫描 {stats.scanned} 个文件（新增 {stats.new}）…", end="")

    result = scan_all(conn, only_dir=dir, progress=progress)
    console.print("\r" + " " * 60 + "\r", end="")

    total_new = total_upd = total_skip = total_err = 0
    for path, stats in result["dirs"].items():
        if isinstance(stats, dict) and "error" in stats:
            console.print(f"[red]✗ {path}：{stats['error']}[/]")
            continue
        total_new += stats.new
        total_upd += stats.updated
        total_skip += stats.skipped
        total_err += stats.errors
        console.print(
            f"  [bold]{path}[/]：扫描 {stats.scanned}，"
            f"[green]+{stats.new} 新增[/] [blue]~{stats.updated} 更新[/] {stats.skipped} 未变"
            + (f"，[red]{stats.errors} 错误[/]" if stats.errors else "")
        )
    console.print(
        Panel.fit(
            f"新增 [bold green]{total_new}[/] · 更新 [bold blue]{total_upd}[/] · 未变 {total_skip}"
            f" · 新建任务 [bold]{result['tasks_created']}[/]",
            title="扫描完成",
        )
    )
    console.print(f"检索试试：[cyan]ledger find 你的关键词[/]")


sessions_app = typer.Typer(
    help="探测 agent 会话概览 + 已入库会话管理（list/backfill/rm）",
    no_args_is_help=False,
    invoke_without_command=True,
)


@sessions_app.callback()
def sessions_cmd(
    ctx: typer.Context,
    parse: bool = typer.Option(False, "--parse", help="同时解析并统计会话/用户输入条数"),
):
    """探测本机常见 AI agent 工具，列出会话目录与解析统计（只读）。

    默认概览展示工具源 + 已入库/可解析统计；子命令 list/backfill/rm 管理已入库 sessions。
    """
    if ctx.invoked_subcommand is not None:
        return
    from .agent_detect import TOOL_DISPLAY, detect_agent_tools
    from .session_parser import parse_agent_tool

    tools = detect_agent_tools()
    if not tools:
        console.print("[yellow]未探测到常见 AI agent 工具的会话目录。[/]")
        console.print("  探测范围：CodeBuddy / Codex / Claude Code / Cursor / ChatGPT Desktop / Gemini")
        return

    table = Table(title=f"探测到 {len(tools)} 个 agent 会话源", show_lines=True, header_style="bold")
    table.add_column("工具")
    table.add_column("会话目录")
    table.add_column("文件数", justify="right")
    table.add_column("格式")
    total_files = total_records = total_prompts = 0
    for t in tools:
        total_files += len(t.session_files)
        display = TOOL_DISPLAY.get(t.name, t.name)
        if parse:
            records = parse_agent_tool(t)
            rec_count = len(records)
            prompt_count = sum(len(r.prompts) for r in records)
            total_records += rec_count
            total_prompts += prompt_count
            table.add_row(
                display, str(t.sessions_dir),
                f"{len(t.session_files)}（解析 {rec_count} 会话 / {prompt_count} 条输入）",
                t.format,
            )
        else:
            table.add_row(display, str(t.sessions_dir), str(len(t.session_files)), t.format)
    console.print(table)
    if parse:
        console.print(
            f"共 {total_files} 个会话文件，可解析 [bold]{total_records}[/] 条会话 / "
            f"[bold]{total_prompts}[/] 条用户输入"
        )
    # 已入库统计（sessions 表）
    conn = _db_conn()
    imported = conn.execute("SELECT COUNT(*) c FROM sessions").fetchone()["c"]
    console.print(f"已入库 [bold]{imported}[/] 条 session / 可解析 [bold]{total_records}[/] 条")
    console.print("把意图词注入台账：[cyan]ledger link --yes[/] · 管理：[cyan]ledger sessions list[/]")


@sessions_app.command("list")
def sessions_list_cmd(
    workdir: str = typer.Option(None, "--workdir", help="只显示 cwd 在该目录（或子树）的 session"),
    tool: str = typer.Option(None, "--tool", help="只显示指定工具的 session"),
    limit: int = typer.Option(100, "--limit", help="最多显示 N 条（默认 100）"),
):
    """列出已入库 sessions（join 目录/文件数/任务数/意图词）。"""
    from .agent_detect import TOOL_DISPLAY
    from .session_store import SessionStore

    conn = _db_conn()
    rows = SessionStore.list_all(conn, workdir=workdir, tool=tool, limit=limit)
    if not rows:
        console.print("[yellow]还没有已入库的 session。先 [cyan]ledger discover[/] 发现并入库。[/]")
        return
    table = Table(title=f"已入库 sessions（{len(rows)} 条）", show_lines=True, header_style="bold")
    table.add_column("ID", justify="right")
    table.add_column("工具")
    table.add_column("会话")
    table.add_column("时间")
    table.add_column("意图")
    table.add_column("所属目录", max_width=30)
    table.add_column("文件/任务", justify="center")
    for r in rows:
        display = TOOL_DISPLAY.get(r["tool"], r["tool"])
        table.add_row(
            str(r["id"]),
            display,
            r["session_id"][:12],
            (r["started_at"] or "")[:16] or "—",
            (r["intents"] or "").replace(";", " ") or "—",
            str(r["dir_path"] or r["cwd"] or "")[:30] or "（无 cwd）",
            f"{r['file_count']}/{r['task_count']}",
        )
    console.print(table)
    console.print(
        "回填老库文件：[cyan]ledger sessions backfill --dry-run[/] · "
        "删除记录：[cyan]ledger sessions rm <ID> --yes[/]"
    )


@sessions_app.command("backfill")
def sessions_backfill_cmd(
    dry_run: bool = typer.Option(False, "--dry-run", help="只统计不写库"),
    window_minutes: int = typer.Option(120, "--window-minutes", help="时间窗（分钟），默认 120"),
):
    """老库存量回填：把 session_id IS NULL 的文件按三重校验挂到已入库 session。

    三重校验（保守，全部满足才回填）：路径在 session.cwd 子树 + mtime 落在
    [started_at-window, ended_at+window] + 文件名命中会话涉及文件（或 source_hint 含意图词）。
    默认不自动执行；--dry-run 只统计不写库。
    """
    from .session_store import SessionStore

    conn = _db_conn()
    result = SessionStore.backfill_file_sessions(
        conn, dry_run=dry_run, window_minutes=window_minutes
    )
    verb = "（dry-run，未写库）" if result["dry_run"] else ""
    console.print(Panel.fit(
        f"匹配文件：[bold green]{result['matched']}[/] 个 · 未匹配：[bold]{result['unmatched']}[/] 个 {verb}",
        title="Session 回填",
    ))
    if not result["dry_run"]:
        console.print("已刷新 sessions.file_count 冗余统计。")


@sessions_app.command("rm")
def sessions_rm_cmd(
    session_ids: list[int] = typer.Argument(..., help="要删除的 session ID（空格分隔，见 sessions list）"),
    yes: bool = typer.Option(False, "--yes", help="跳过确认"),
):
    """删除 session 记录（P2：关联文件保留，files.session_id 置 NULL，不级联删文件）。"""
    from .session_store import SessionStore

    if not yes and not typer.confirm(
        f"删除 {len(session_ids)} 条 session 记录？关联文件保留（session_id 置 NULL）。"
    ):
        console.print("[yellow]已取消[/]")
        raise typer.Exit(0)
    conn = _db_conn()
    removed = SessionStore.remove(conn, session_ids)
    console.print(f"[green]✓ 已删除 {removed} 条 session 记录（文件保留）[/]")


app.add_typer(sessions_app, name="sessions")


@app.command("link")
def link_cmd(
    yes: bool = typer.Option(False, "--yes", help="跳过确认，把意图词写入 source_hint"),
):
    """探测 agent 会话并解析意图词，写回 files.source_hint（写操作，需 --yes）。

    只追加 source_hint（不动摘要/标签/聚类），不修改 agent 工具自身文件。
    """
    from .link_sessions import link_all

    if not yes and not typer.confirm(
        "将探测本机 agent 会话，把解析出的意图词追加到 files.source_hint。\n"
        "不修改 agent 文件、不动摘要/标签/聚类。继续？"
    ):
        console.print("[yellow]已取消[/]")
        raise typer.Exit(0)
    conn = _db_conn()
    stats = link_all(conn)
    console.print(Panel.fit(
        f"探测工具源：[bold]{stats['tools']}[/] 个\n"
        f"解析会话：[bold]{stats['records']}[/] 条 · 用户输入 [bold]{stats['prompts']}[/] 条\n"
        f"入库会话：[bold]{stats['sessions_imported']}[/] 条（幂等）\n"
        f"注入会话：[bold]{stats['sessions_linked']}[/] 条\n"
        f"更新文件：[bold green]{stats['files_updated']}[/] 个（source_hint 追加意图词）",
        title="会话上下文注入完成",
    ))
    console.print("现在可以检索意图词：[cyan]ledger find 抖音[/]")


@app.command("find")
def find_cmd(
    query: str = typer.Argument(..., help="搜索关键词，支持中文自然语言"),
    limit: int = typer.Option(30, "--limit", "-n", help="返回条数"),
):
    """检索产出文件（内容级），并提示"疑似跑过"的历史任务。"""
    conn = _db_conn()
    results = search(conn, query, limit=limit)
    related = find_related_tasks(conn, query)
    if not results:
        console.print(f"[yellow]没有找到与「{query}」相关的结果[/]")
        if related:
            console.print("\n[bold]相关历史任务：[/]")
            for t in related[:5]:
                flag = " [dim](已归档)[/]" if t["archived"] else ""
                console.print(f"  #{t['id']} {t['title']}{flag}")
        return

    table = Table(title=f"「{query}」的检索结果（{len(results)} 条）", show_lines=True, header_style="bold")
    table.add_column("#", justify="right", style="dim")
    table.add_column("文件", no_wrap=False)
    table.add_column("摘要", max_width=44)
    table.add_column("标签", max_width=20)
    table.add_column("任务", max_width=18)
    for r in results:
        icon = CATEGORY_ICON.get(r["category"], "📦")
        arch = " [dim]🗄已归档[/]" if r["archived"] else ""
        name = Text(f"{icon} {r['name']}", overflow="ellipsis")
        if r["task_archived"]:
            name.append(" 🔒", style="dim")
        tags = "、".join(r["tags"][:4]) if r["tags"] else "—"
        task_title = (r["task_title"] or "未归类")[:16]
        table.add_row(
            str(r["id"]), name, r["summary"], tags, task_title,
        )
    console.print(table)
    # 有结果时也提示"疑似跑过"：SimHash 指纹相似的历史任务（LIKE 命中不算疑似）
    suspected = [t for t in related if t.get("match_type") == "simhash"]
    if suspected:
        console.print("\n[bold yellow]疑似跑过（历史任务指纹相似）：[/]")
        for t in suspected[:3]:
            flag = " [dim](已归档)[/]" if t["archived"] else ""
            sim = t.get("similarity", 0.0)
            console.print(f"  #{t['id']} {t['title']} [dim](相似度 {sim:.0%})[/]{flag}")
        console.print("  查看历史任务：[cyan]ledger task <ID>[/]")
    console.print(f"打开文件：[cyan]ledger open <ID>[/] · 查看任务：[cyan]ledger task <ID>[/]")


@app.command("tasks")
def tasks_cmd(
    limit: int = typer.Option(20, "--limit", "-n", help="显示最近 N 个任务"),
    include_archived: bool = typer.Option(False, "--archived", help="包含已归档任务"),
):
    """任务时间线（最近产出）。"""
    conn = _db_conn()
    sql = """SELECT t.*, d.path AS dir_path FROM tasks t
             LEFT JOIN dirs d ON d.id=t.dir_id
             WHERE 1=1"""
    if not include_archived:
        sql += " AND t.archived=0"
    sql += " ORDER BY t.started_at DESC LIMIT ?"
    rows = conn.execute(sql, (limit,)).fetchall()
    if not rows:
        console.print("[yellow]暂无任务。先 [cyan]ledger scan[/] 索引你的工作目录[/]")
        return
    table = Table(title=f"最近 {len(rows)} 个任务", show_lines=True, header_style="bold")
    table.add_column("ID", justify="right")
    table.add_column("时间")
    table.add_column("标题", max_width=40)
    table.add_column("文件数", justify="right")
    table.add_column("目录", max_width=28)
    for t in rows:
        arch = " [dim]🗄[/]" if t["archived"] else ""
        table.add_row(
            str(t["id"]),
            (t["started_at"] or "")[:16],
            f"{t['title']}{arch}",
            str(t["file_count"]),
            str(t["dir_path"] or "")[:28],
        )
    console.print(table)
    console.print(f"查看任务详情：[cyan]ledger task <ID>[/] · 归档：[cyan]ledger archive <ID>[/]")


@app.command("unclassified")
def unclassified_cmd(
    limit: int = typer.Option(50, "--limit", "-n", help="显示条数"),
):
    """列出未归类文件（弱信号产出，可用任务操作人工归属）。"""
    conn = _db_conn()
    rows = conn.execute(
        """SELECT id, name, path, summary, tags, category, readable_name, size, ai_likely, mtime
           FROM files WHERE task_id IS NULL AND archived=0
           ORDER BY mtime DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    if not rows:
        console.print("[yellow]没有未归类文件。[/]")
        return
    table = Table(title=f"未归类文件（{len(rows)} 个）", show_lines=True, header_style="bold")
    table.add_column("#", justify="right", style="dim")
    table.add_column("文件")
    table.add_column("摘要", max_width=44)
    table.add_column("标签", max_width=20)
    table.add_column("AI", justify="center")
    for r in rows:
        ai = "[yellow]🤖[/]" if r["ai_likely"] else "—"
        tags = "、".join((r["tags"] or "").split(",")[:4]) or "—"
        table.add_row(
            str(r["id"]),
            f"{CATEGORY_ICON.get(r['category'], '📦')} {r['name']}",
            r["summary"], tags, ai,
        )
    console.print(table)
    console.print(f"人工归属：在 Web 面板任务内用「合并/拆分」纠错；检索定位：[cyan]ledger find <关键词>[/]")


def _show_task_detail(task_id: int) -> None:
    """任务详情（产出文件清单）。"""
    conn = _db_conn()
    t = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if t is None:
        console.print(f"[red]任务 {task_id} 不存在[/]")
        raise typer.Exit(1)
    files = conn.execute(
        "SELECT * FROM files WHERE task_id=? ORDER BY mtime", (task_id,)
    ).fetchall()
    arch = " [dim](已归档)[/]" if t["archived"] else ""
    console.print(Panel.fit(
        f"[bold]#{t['id']} {t['title']}[/]{arch}\n"
        f"时间：{t['started_at']} → {t['ended_at']}\n"
        f"目录：{t['dir_path'] or '—（跨目录）'}\n"
        f"文件数：{len(files)}"
        + (f"\n归档位置：{t['archived_to']}" if t["archived_to"] else ""),
        title="任务详情",
    ))
    if not files:
        console.print("[yellow]该任务暂无文件记录[/]")
        return
    table = Table(show_lines=True, header_style="bold")
    table.add_column("#", justify="right", style="dim")
    table.add_column("文件")
    table.add_column("摘要", max_width=50)
    table.add_column("状态")
    for f in files:
        icon = CATEGORY_ICON.get(f["category"], "📦")
        status = "[green]✓ 已归档[/]" if f["archived"] else "[cyan]原位[/]"
        table.add_row(str(f["id"]), f"{icon} {f['name']}", f["summary"], status)
    console.print(table)
    console.print(
        f"归档此任务：[cyan]ledger archive {task_id} --yes[/] · 打开文件：[cyan]ledger open <文件ID>[/]"
    )


@app.command("task")
def task_cmd(
    command: str = typer.Argument(..., help="<ID> | rename <ID> <标题> | merge <A> <B> | split <ID> <文件ID...>"),
    args: list[str] = typer.Argument(None, help="命令参数（子命令后的参数）"),
    yes: bool = typer.Option(False, "--yes", help="写操作（rename/merge/split）跳过确认"),
):
    """任务操作：查看详情 / 改标题 / 合并 / 拆分。

    - ledger task <ID>                查看任务详情
    - ledger task rename <ID> <标题>  修改任务标题
    - ledger task merge <A> <B>       合并（B 并入 A）
    - ledger task split <ID> <文件ID...>  拆分：把文件移出任务（回未归类）
    写操作需 --yes 或交互确认。
    """
    conn = _db_conn()
    if command.isdigit():
        _show_task_detail(int(command))
        return

    if command == "rename":
        if len(args) < 2:
            console.print("[yellow]用法：ledger task rename <任务ID> <新标题> [--yes][/]")
            raise typer.Exit(1)
        task_id, title = int(args[0]), (args[1] or "").strip() or "未命名任务"
        if not yes and not typer.confirm(f"将任务 #{task_id} 标题改为「{title}」？"):
            console.print("[yellow]已取消[/]")
            raise typer.Exit(0)
        try:
            taskops.rename_task(conn, task_id, title)
        except ValueError as e:
            console.print(f"[red]✗ {e}[/]")
            raise typer.Exit(1)
        console.print(f"[green]✓ 任务 #{task_id} 标题已改为：{title}[/]")
        return

    if command == "merge":
        if len(args) < 2:
            console.print("[yellow]用法：ledger task merge <目标任务ID> <被合并任务ID> [--yes][/]")
            raise typer.Exit(1)
        a, b = int(args[0]), int(args[1])
        if not yes and not typer.confirm(f"把任务 #{b} 的产出并入任务 #{a}，并删除任务 #{b}？"):
            console.print("[yellow]已取消[/]")
            raise typer.Exit(0)
        try:
            info = taskops.merge_tasks(conn, a, b)
        except ValueError as e:
            console.print(f"[red]✗ {e}[/]")
            raise typer.Exit(1)
        console.print(f"[green]✓ 已合并：{info['files_moved']} 个文件并入任务 #{a}[/]")
        return

    if command == "split":
        if len(args) < 2:
            console.print("[yellow]用法：ledger task split <任务ID> <文件ID...> [--yes][/]")
            raise typer.Exit(1)
        task_id = int(args[0])
        file_ids = [int(x) for x in args[1:]]
        if not yes and not typer.confirm(f"把 {len(file_ids)} 个文件移出任务 #{task_id}（回未归类）？"):
            console.print("[yellow]已取消[/]")
            raise typer.Exit(0)
        try:
            info = taskops.split_task(conn, task_id, file_ids)
        except ValueError as e:
            console.print(f"[red]✗ {e}[/]")
            raise typer.Exit(1)
        console.print(f"[green]✓ 已移出 {info['files_moved']} 个文件" + ("，任务已删除" if info["task_deleted"] else "") + "[/]")
        return

    console.print(f"[red]未知子命令：{command}[/]")
    console.print("[yellow]用法：ledger task <ID> / task rename <ID> <标题> / task merge <A> <B> / task split <ID> <文件ID...>[/]")
    raise typer.Exit(1)


@app.command("archive")
def archive_cmd(
    task_id: int = typer.Argument(..., help="要归档的任务 ID"),
    yes: bool = typer.Option(False, "--yes", help="跳过确认直接归档"),
):
    """把任务产出归档到统一资产库（原地留快捷方式）。写操作，需 --yes 或交互确认。"""
    if not yes and not typer.confirm(
        f"归档任务 #{task_id}？产出文件将移动到 ~/.ledger/vault/，原地保留快捷方式。"
    ):
        console.print("[yellow]已取消[/]")
        raise typer.Exit(0)
    conn = _db_conn()
    try:
        info = archive_task(conn, task_id)
    except ValueError as e:
        console.print(f"[red]✗ {e}[/]")
        raise typer.Exit(1)
    failed = info["failed"]
    console.print(Panel.fit(
        f"[bold green]✓ 任务 #{task_id} 已归档[/]\n"
        f"移动文件：{info['moved']} 个 · 原地快捷方式：{info['shortcuts']} 个"
        + (f" · 失败：{failed}" if failed else "") + "\n"
        f"归档位置：{info['dest']}",
        title="归档完成",
    ))


@app.command("open")
def open_cmd(file_id: int = typer.Argument(..., help="文件 ID（见 find/task 输出）")):
    """用系统默认程序打开文件。"""
    conn = _db_conn()
    f = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    if f is None:
        console.print(f"[red]文件 {file_id} 不存在[/]")
        raise typer.Exit(1)
    target = Path(f["archived_to"]) if f["archived_to"] else Path(f["path"])
    if not target.exists():
        console.print(f"[red]文件不存在：{target}[/]")
        raise typer.Exit(1)
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
        console.print(f"[green]已打开：[/]{target}")
    except Exception as e:
        console.print(f"[red]打开失败：{e}[/]")


@app.command("serve")
def serve_cmd(
    port: int = typer.Option(8765, "--port", "-p", help="面板端口"),
    host: str = typer.Option("127.0.0.1", "--host", help="监听地址（默认仅本机）"),
    db: Path = typer.Option(None, "--db", help="数据库文件路径（默认 LEDGER_DB 或 ~/.ledger/ledger.db）"),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="启动后自动打开浏览器"),
):
    """启动本地 Web 面板（任务时间线 + 检索 + 归档 + 人工操作）。"""
    from .webapp import create_app

    app_obj = create_app(db_path=db)
    url = f"http://{host}:{port}"
    console.print(
        Panel.fit(
            f"[bold green]产出台账面板已启动[/]\n{url}\n按 [bold]Ctrl+C[/] 停止",
            title="Ledger Serve",
        )
    )
    if open_browser:
        webbrowser.open(url)
    import uvicorn

    uvicorn.run(app_obj, host=host, port=port, log_level="warning")


def main():
    app()


if __name__ == "__main__":
    main()
