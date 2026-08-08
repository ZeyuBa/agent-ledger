"""兼容转发包装：旧调用方继续使用 summarize_file()。

规则摘要逻辑已整体迁至 `summarizers/` 包（RuleSummarizer）；
本模块保持 v0.1 的 `summarize_file(path) -> dict` 接口不变，供旧调用方使用。
"""
from __future__ import annotations

from pathlib import Path

from .summarizers import MAX_READ_BYTES, RuleSummarizer, SummarizerBase, SummaryResult  # noqa: F401

__all__ = [
    "MAX_READ_BYTES",
    "RuleSummarizer",
    "SummarizerBase",
    "SummaryResult",
    "summarize_file",
]

_rule = RuleSummarizer()


def summarize_file(path: str | Path) -> dict:
    """对单个文件生成规则摘要。返回 v0.1 兼容 dict（tags 为逗号分隔字符串）。"""
    result = _rule.summarize(Path(path))
    if result is None:  # 规则引擎不可用理论上不发生；防御返回中性 dict
        return {"summary": "", "detail": "", "tags": "", "category": "other", "readable_name": ""}
    return result.to_dict()
