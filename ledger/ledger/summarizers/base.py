"""摘要引擎基类：SummaryResult 契约 + 指纹缓存 + 采样读取（唯一实现）。

共享知识（系统设计 v0.2 §8-1 / 裁剪文档 §6）：
- 读文件统一走本模块 `_read_sample`（utf-8-sig → utf-8 → gb18030 → latin-1 三级兜底），
  禁止各模块自写读取逻辑。
- 摘要契约：所有引擎返回 `SummaryResult{summary, detail, tags(list), category,
  readable_name, engine}`，engine ∈ {rule, llm, none}；tags 入库时逗号分隔。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from ..fingerprint import Fingerprint

MAX_READ_BYTES = 2 * 1024 * 1024  # 文本类最多读取 2MB（采样上限）


@dataclass
class SummaryResult:
    """摘要结果契约（所有引擎统一返回）。"""

    summary: str = ""
    detail: str = ""
    tags: list[str] = field(default_factory=list)
    category: str = "other"
    readable_name: str = ""
    engine: str = "rule"

    def to_dict(self) -> dict:
        """转 dict（tags 转逗号分隔字符串），供 DB 写入 / v0.1 兼容。"""
        return {
            "summary": self.summary,
            "detail": self.detail,
            "tags": ",".join(self.tags[:8]),
            "category": self.category,
            "readable_name": self.readable_name,
            "engine": self.engine,
        }


class SummarizerBase(ABC):
    """摘要引擎抽象基类：子类实现 summarize()；缓存与采样在基类统一。"""

    name: str = "base"

    def __init__(self) -> None:
        # 指纹缓存：key=(resolve 路径, hash_hex)；指纹未变不重摘要
        self._cache: dict[tuple[str, str], SummaryResult] = {}

    @abstractmethod
    def summarize(self, path: Path) -> "SummaryResult | None":
        """生成摘要；返回 None 表示本引擎不可用（调用方应降级）。"""

    def summarize_cached(self, path: Path, fp: Fingerprint) -> "SummaryResult | None":
        """指纹缓存：指纹未变返回缓存结果，否则计算并缓存。"""
        key = (str(Path(path).resolve()), fp.hash_hex)
        if key in self._cache:
            return self._cache[key]
        result = self.summarize(path)
        if result is not None:
            self._cache[key] = result
        return result

    def _read_sample(self, path: Path, max_bytes: int = MAX_READ_BYTES) -> str | None:
        """读取文本采样：utf-8-sig → utf-8 → gb18030 → latin-1 三级兜底（唯一实现）。"""
        try:
            raw = Path(path).read_bytes()[:max_bytes]
        except OSError:
            return None
        for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
            try:
                text = raw.decode(enc)
            except (UnicodeDecodeError, ValueError):
                continue
            # 启发式：UTF-8 解码出现替换符或过多控制字符时，优先尝试 gb18030
            if enc == "utf-8" and (
                "\ufffd" in text
                or sum(c < " " and c not in "\t\n\r" for c in text) > len(text) * 0.05
            ):
                continue
            return text
        return None
