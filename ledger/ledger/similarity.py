"""内容相似度：标签/关键词 Jaccard + 命名前缀相似（聚类多信号打分）。

接口预留（裁剪文档 §3 #6）：`simhash(text)` 用于重复任务检测，样机仅留接口返回 None。
"""
from __future__ import annotations

from pathlib import Path


def keyword_jaccard(a_tags: list[str], b_tags: list[str]) -> float:
    """标签/摘要关键词 Jaccard 相似度（0~1）；任一为空返回 0。"""
    a = {t.strip() for t in a_tags if t and t.strip()}
    b = {t.strip() for t in b_tags if t and t.strip()}
    if not a or not b:
        return 0.0
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def name_prefix_sim(a_name: str, b_name: str) -> float:
    """命名前缀相似：两文件名最长公共前缀长度 / 较长文件名长度（0~1，忽略扩展名）。"""
    a = Path(a_name).stem.lower()
    b = Path(b_name).stem.lower()
    max_len = max(len(a), len(b))
    if max_len == 0:
        return 0.0
    common = 0
    for ca, cb in zip(a, b):
        if ca != cb:
            break
        common += 1
    return common / max_len


def simhash(text: str) -> "str | None":
    """SimHash 指纹（重复任务检测预留）：样机仅留接口，返回 None。"""
    return None
