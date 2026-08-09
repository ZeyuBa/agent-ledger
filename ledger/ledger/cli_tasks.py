"""CLI tasks/task 命令组 + unclassified：任务时间线、详情、改标题/合并/拆分、未归类文件。

R2 拆分：从 cli.py 抽出。命令结构（行为等价）：
- `ledger tasks`：任务时间线（组回调，invoke_without_command 保持原 @app.command 行为）
- `ledger task <ID>`：任务详情（`_TaskGroup` 把未命中子命令的参数回退到 task_dispatch）
- `ledger task rename/merge/split`：真 typer 子命令（替代原 task_cmd 的字符串 if 分发）
- `ledger unclassified`：未归类文件列表（注册在主 app，见 cli.py）
SQL 经 taskops.py 公开函数（list_tasks / get_task_detail / list_unclassified_files）。
"""
from __future__ import annotations

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from typer.core import TyperGroup

from . import taskops

console = Console()

CATEGORY_ICON = {
    "data": "📊", "script": "🐍", "log": "📜", "doc": "📄",
    "image": "🖼️", "archive": "🗜️", "other": "📦",
}


def _db_conn():
    """取 cli._db_conn（动态查找，保证测试 monkeypatch ledger.cli._db_conn 生效）。"""
    from . import cli

    return cli._db_conn()


# ---------------------------------------------------------------------------
# tasks 命令组：任务时间线（组回调，无子命令）
# ---------------------------------------------------------------------------

tasks_app = typer.Typer(
    help="任务时间线（最近产出）",
    no_args_is_help=False,
    invoke_without_command=True,
)


@tasks_app.callback()
def tasks_cmd(
    limit: int = typer.Option(20, "--limit", "-n", help="显示最近 N 个任务"),
    include_archived: bool = typer.Option(False, "--archived", help="包含已归档任务"),
):
    """任务时间线（最近产出）。"""
    conn = _db_conn()
    rows = taskops.list_tasks(conn, limit=limit, include_archived=include_archived)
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


# ---------------------------------------------------------------------------
# task 命令组：详情 / rename / merge / split（真 typer 子命令）
# ---------------------------------------------------------------------------


class _TaskGroup(TyperGroup):
    """兼容旧分发：`ledger task <ID>` / 未知子命令 回退到 task_dispatch。

    未命中已注册子命令（rename/merge/split）时，把原参数原样交给 task_dispatch，
    保持旧 `task_cmd` 的字符串分发行为（<ID> 查看详情；其它给「未知子命令」提示）。
    """

    def resolve_command(self, ctx, args):
        if args and args[0] not in self.commands:
            return "task_dispatch", self.commands["task_dispatch"], args
        return super().resolve_command(ctx, args)


task_app = typer.Typer(
    cls=_TaskGroup,
    help="任务操作：查看详情 / 改标题 / 合并 / 拆分",
    invoke_without_command=True,
    no_args_is_help=False,
)


@task_app.callback()
def task_group_cb(ctx: typer.Context):
    """`ledger task`（无子命令）→ 旧 task_cmd 缺 command 参数的用法提示。"""
    if ctx.invoked_subcommand is None:
        console.print(
            "[yellow]用法：ledger task <ID> / task rename <ID> <标题> / "
            "task merge <A> <B> / task split <ID> <文件ID...>[/]"
        )
        raise typer.Exit(1)


@task_app.command("rename")
def task_rename_cmd(
    task_id: int = typer.Argument(..., help="任务 ID"),
    title: str = typer.Argument(..., help="新标题"),
    yes: bool = typer.Option(False, "--yes", help="跳过确认"),
):
    """修改任务标题。"""
    title = title.strip() or "未命名任务"
    if not yes and not typer.confirm(f"将任务 #{task_id} 标题改为「{title}」？"):
        console.print("[yellow]已取消[/]")
        raise typer.Exit(0)
    conn = _db_conn()
    try:
        taskops.rename_task(conn, task_id, title)
    except ValueError as e:
        console.print(f"[red]✗ {e}[/]")
        raise typer.Exit(1)
    console.print(f"[green]✓ 任务 #{task_id} 标题已改为：{title}[/]")


@task_app.command("merge")
def task_merge_cmd(
    a: int = typer.Argument(..., help="目标任务 ID"),
    b: int = typer.Argument(..., help="被合并任务 ID"),
    yes: bool = typer.Option(False, "--yes", help="跳过确认"),
):
    """合并任务（b 的产出并入 a，随后删除 b）。"""
    if not yes and not typer.confirm(f"把任务 #{b} 的产出并入任务 #{a}，并删除任务 #{b}？"):
        console.print("[yellow]已取消[/]")
        raise typer.Exit(0)
    conn = _db_conn()
    try:
        info = taskops.merge_tasks(conn, a, b)
    except ValueError as e:
        console.print(f"[red]✗ {e}[/]")
        raise typer.Exit(1)
    console.print(f"[green]✓ 已合并：{info['files_moved']} 个文件并入任务 #{a}[/]")


@task_app.command("split")
def task_split_cmd(
    task_id: int = typer.Argument(..., help="任务 ID"),
    file_ids: list[int] = typer.Argument(..., help="要移出的文件 ID（空格分隔）"),
    yes: bool = typer.Option(False, "--yes", help="跳过确认"),
):
    """拆分：把指定文件移出任务（回未归类）。"""
    if not yes and not typer.confirm(f"把 {len(file_ids)} 个文件移出任务 #{task_id}（回未归类）？"):
        console.print("[yellow]已取消[/]")
        raise typer.Exit(0)
    conn = _db_conn()
    try:
        info = taskops.split_task(conn, task_id, file_ids)
    except ValueError as e:
        console.print(f"[red]✗ {e}[/]")
        raise typer.Exit(1)
    console.print(f"[green]✓ 已移出 {info['files_moved']} 个文件" + ("，任务已删除" if info["task_deleted"] else "") + "[/]")


@task_app.command("task_dispatch", hidden=True)
def task_dispatch_cmd(
    command: str = typer.Argument(..., help="<ID> | rename <ID> <标题> | merge <A> <B> | split <ID> <文件ID...>"),
    args: list[str] = typer.Argument(None, help="命令参数（子命令后的参数）"),
    yes: bool = typer.Option(False, "--yes", help="写操作（rename/merge/split）跳过确认"),
):
    """兼容旧分发：`ledger task <ID>` 查看详情；未知子命令给出旧提示。

    rename/merge/split 已升级为真 typer 子命令，正常不会走到这里；
    仅 `ledger task <ID>` 与未知子命令经 `_TaskGroup.resolve_command` 回退到本命令。
    """
    if command.isdigit():
        _show_task_detail(int(command))
        return
    console.print(f"[red]未知子命令：{command}[/]")
    console.print("[yellow]用法：ledger task <ID> / task rename <ID> <标题> / task merge <A> <B> / task split <ID> <文件ID...>[/]")
    raise typer.Exit(1)


def _show_task_detail(task_id: int) -> None:
    """任务详情（产出文件清单）。"""
    conn = _db_conn()
    t, files = taskops.get_task_detail(conn, task_id)
    if t is None:
        console.print(f"[red]任务 {task_id} 不存在[/]")
        raise typer.Exit(1)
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


# ---------------------------------------------------------------------------
# unclassified 命令（任务相关展示，注册在主 app，见 cli.py）
# ---------------------------------------------------------------------------


def unclassified_cmd(
    limit: int = typer.Option(50, "--limit", "-n", help="显示条数"),
):
    """列出未归类文件（弱信号产出，可用任务操作人工归属）。"""
    conn = _db_conn()
    rows = taskops.list_unclassified_files(conn, limit=limit)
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
