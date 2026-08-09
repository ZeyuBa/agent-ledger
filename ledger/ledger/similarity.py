"""内容相似度：标签/关键词 Jaccard + 命名前缀相似 + SimHash 指纹（重复任务检测）。

- `keyword_jaccard` / `name_prefix_sim`：聚类多信号打分（clustering.py 使用）；
- `simhash(text)`：SimHash 64 位指纹（重复任务检测，检索"疑似跑过"用）；
- `simhash_similarity(a, b)`：两文本指纹相似度（1 - 汉明距离/64）。

接口预留（裁剪文档 §3 #6）的可用化：`simhash` 从返回 None 的占位升级为
确定性 64 位指纹实现。hash 用自实现 FNV-1a（不用内置 hash()：对 str 有随机盐，
跨进程不稳定，无法在测试与真实检索间复现）。
"""
from __future__ import annotations

import re
from pathlib import Path

# FNV-1a 64 位偏移基址与质数
_FNV_OFFSET_BASIS = 0xCBF29CE484222325
_FNV_PRIME = 0x100000001B3
_MASK64 = 0xFFFFFFFFFFFFFFFF

# 分词正则（与 session_parser._tokenize 同风格：ASCII 词 + 中文相邻二字二元组）
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-]{1,}")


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


def _tokenize(text: str) -> list[str]:
    """规则分词：ASCII 词（小写）+ 中文相邻二字二元组 + 中文单字（无需第三方分词库）。

    与 session_parser._tokenize 同风格，但**不过滤停用词**：SimHash 加权投票
    对噪声天然鲁棒，保留全部词元可避免引入与指纹无关的分词细节。
    中文单字 + 二元组叠加：短文本（任务标题）指纹更稳定，同义改写也能命中；
    词元权重由 `_token_weight` 统一给出（见 simhash），这里只负责产出词元。
    """
    tokens: list[str] = []
    for tok in _ASCII_TOKEN_RE.findall(text):
        low = tok.lower()
        if len(low) >= 2:
            tokens.append(low)
    cjk = _CJK_RE.findall(text)
    for i in range(len(cjk) - 1):
        tokens.append(cjk[i] + cjk[i + 1])
    tokens.extend(cjk)  # 单字补充：提升中文短文本指纹的分辨率
    return tokens


def _token_weight(tok: str) -> int:
    """词元权重（SimHash 投票权重）：信息量越大权重越高。

    - 中文二元组 / ASCII 词（len≥2）：内容词主要载体（抖音/订单/清洗…、
      python/docker…），权重 2；
    - 中文单字：常含功能字（把/一下/最/并…）噪声，权重 1。
    权重差让真实内容词主导指纹、弱化口语填充字——修复"改写同义任务标题
    相似度反而卡在阈值下"的假阴性（验收样例 0.797 → 0.812）。
    """
    return 2 if len(tok) >= 2 else 1


def _fnv1a_64(data: bytes) -> int:
    """FNV-1a 64 位哈希：确定性、跨进程稳定（不依赖 hash() 随机盐）。"""
    h = _FNV_OFFSET_BASIS
    for b in data:
        h ^= b
        h = (h * _FNV_PRIME) & _MASK64
    return h


def simhash(text: str) -> str:
    """SimHash 64 位指纹，返回 16 位十六进制小写字符串（确定性）。

    流程：分词 → 每词按 `_token_weight` 加权 FNV-1a 哈希投票（位=1 加 w，位=0
    减 w）→ 每位取投票正负号降维为 64 位指纹。
    - 空文本/纯空白 → 全 0 指纹；
    - 无词元但有内容（如纯标点 "!!!"）→ 退化为对原文的确定性哈希，
      避免不同噪声串共用全 0 指纹导致相似度误判为 1.0。
    """
    if not text:
        return "0" * 16
    tokens = _tokenize(text)
    if not tokens:
        if not text.strip():
            return "0" * 16
        return format(_fnv1a_64(text.strip().encode("utf-8")), "016x")
    weights = [0] * 64
    for tok in tokens:
        w = _token_weight(tok)
        h = _fnv1a_64(tok.encode("utf-8"))
        for i in range(64):
            if (h >> i) & 1:
                weights[i] += w
            else:
                weights[i] -= w
    fp = 0
    for i in range(64):
        if weights[i] > 0:
            fp |= 1 << i
    return format(fp, "016x")


def simhash_similarity(a: str, b: str) -> float:
    """两文本 SimHash 指纹相似度：1 - 汉明距离/64（0~1）。

    用于"疑似跑过"重复任务检测：相似文本指纹大部分位一致，相似度趋近 1；
    无关文本位随机，相似度趋近 0.5。
    """
    ia = int(simhash(a), 16)
    ib = int(simhash(b), 16)
    hamming = bin(ia ^ ib).count("1")
    return 1.0 - hamming / 64.0
