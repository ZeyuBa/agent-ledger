"""CLI sessions 命令组：探测 agent 会话概览 + 已入库会话管理（list/backfill/rm）。

R2 拆分：从 cli.py 抽出，经 `cli.py` 的 `app.add_typer(sessions_app, name="sessions")` 组合。
"""
from __future__ import annotations

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from .session_store import SessionStore

console = Console()

sessions_app = typer.Typer(
    help="探测 agent 会话概览 + 已入库会话管理（list/backfill/rm）",
    no_args_is_help=False,
    invoke_without_command=True,
)


def _db_conn():
    """取 cli._db_conn（动态查找，保证测试 monkeypatch ledger.cli._db_conn 生效）。"""
    from . import cli

    return cli._db_conn()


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
    if not yes and not typer.confirm(
        f"删除 {len(session_ids)} 条 session 记录？关联文件保留（session_id 置 NULL）。"
    ):
        console.print("[yellow]已取消[/]")
        raise typer.Exit(0)
    conn = _db_conn()
    removed = SessionStore.remove(conn, session_ids)
    console.print(f"[green]✓ 已删除 {removed} 条 session 记录（文件保留）[/]")
