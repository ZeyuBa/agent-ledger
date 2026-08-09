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

命令组模块（R2 拆分）：
- cli_config.py：config 命令组（show/set）
- cli_sessions.py：sessions 命令组（概览回调 + list/backfill/rm）
- cli_tasks.py：tasks/task 命令组（时间线/详情/rename/merge/split）+ unclassified
本文件保留：主 app、命令组组合（add_typer）、discover/scan/link/find/archive/open/serve
等命令与展示层（Table/Panel 渲染）；业务规则（登记目录/过滤）下沉 discover.py，
SQL 查询下沉 session_store.py / taskops.py。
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
from .cli_config import _set_config_value, config_app
from .cli_sessions import sessions_app
from .cli_tasks import CATEGORY_ICON, task_app, tasks_app, unclassified_cmd
from .config import Config
from .db import ensure_db, init_db
from . import discover  # 模块级引用：discover.* 动态查找（测试 monkeypatch ledger.discover.* 生效）
from .scanner import ScanStats, scan_all
from .search import find_related_tasks, search

app = typer.Typer(
    name="ledger",
    help="产出台账 —— AI 产出物资产管理系统：让每次 AI 工作的产出可检索、可理解、可追溯。",
    add_completion=False,
    no_args_is_help=True,
)
console = Console()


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
    candidates = discover.discover_sessions(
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
        dir_stats = discover.register_session_dirs(conn, candidates, register=register_dirs)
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
    dir_stats = discover.register_session_dirs(conn, selected, register=register_dirs)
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

    registered = {r["path"] for r in conn.execute("SELECT path FROM dirs").fetchall()}

    console.print("[cyan]正在扫描本机 agent 会话（按目录聚合）……[/]")
    candidates = discover.discover_workdirs(registered_paths=registered)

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
    """对选中的候选执行 add（label=来源 agent）+ scan。

    业务写入（INSERT INTO dirs）下沉 discover.add_workdirs；此处仅渲染与扫描编排。
    """
    results = discover.add_workdirs(conn, candidates)
    for r in results:
        if r["status"] == "added":
            console.print(f"  [green]✓ 已登记：[/]{r['path']}（{r['label']}）")
        else:
            console.print(f"  [blue]· 已存在：[/]{r['path']}")
    added = sum(1 for r in results if r["status"] == "added")
    skipped = len(results) - added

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
    from .session_store import SessionStore

    conn = _db_conn()
    rows = SessionStore.list_dirs(conn)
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
        table.add_row(
            str(r["id"]), r["path"],
            r["label"] or "—",
            "[green]启用[/]" if r["enabled"] else "[red]停用[/]",
            str(r["file_count"]),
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


# ---- 命令组组合（R2：config / sessions / tasks / task 分模块注册）----

app.command("unclassified")(unclassified_cmd)
app.add_typer(config_app, name="config")
app.add_typer(sessions_app, name="sessions")
app.add_typer(tasks_app, name="tasks")
app.add_typer(task_app, name="task")


def main():
    app()


if __name__ == "__main__":
    main()
