"""Embedding 客户端（仅留接口）：未配置时 available()=False，系统平滑降级。

接口预留（裁剪文档 §3 #2 / 系统设计 v0.2 §4.3）：
- 类 `EmbeddingClient(backend, model)` + `embed(texts) -> list[list[float]]` + `available() -> bool`
- 样机不实现真实向量计算：available() 恒 False，embed() 返回 []（中性值），不抛 NotImplementedError。
Clusterer / SearchService 检测到不可用即跳过语义信号，纯关键词/规则路径始终可用。
"""
from __future__ import annotations


class EmbeddingClient:
    """语义向量客户端（OpenAI 兼容 API / 本地 sentence-transformers，预留）。"""

    def __init__(self, backend: str = "", model: str = "") -> None:
        self.backend = backend
        self.model = model

    def available(self) -> bool:
        """恒返回 False：样机未配置 embedding，调用方应跳过语义信号。"""
        return False

    def embed(self, texts: list[str]) -> list[list[float]]:
        """占位：返回空列表（中性值），不抛 NotImplementedError。"""
        return []
