"""摘要引擎包：抽象基类 + 规则引擎 + LLM 引擎（E02 真实实现）。"""
from __future__ import annotations

from .base import MAX_READ_BYTES, SummarizerBase, SummaryResult
from .llm import LLMSummarizer
from .rule import RuleSummarizer

__all__ = [
    "MAX_READ_BYTES",
    "SummarizerBase",
    "SummaryResult",
    "RuleSummarizer",
    "LLMSummarizer",
]
