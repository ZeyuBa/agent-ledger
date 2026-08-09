"""CLI config 命令组：查看/修改配置（ledger config show/set，E01）。

R2 拆分：从 cli.py 抽出。`_set_config_value` 仍从 `ledger.cli` 可导入
（cli.py `from .cli_config import _set_config_value` re-export，测试零改动）。
"""
from __future__ import annotations

import typer
from rich.console import Console
from rich.table import Table

from .config import Config
from .llm_client import as_bool, as_float, as_int

console = Console()

config_app = typer.Typer(help="查看/修改配置（LLM 等，E01）", no_args_is_help=True)


def _db_conn():
    """取 cli._db_conn（动态查找，保证测试 monkeypatch ledger.cli._db_conn 生效）。"""
    from . import cli

    return cli._db_conn()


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
