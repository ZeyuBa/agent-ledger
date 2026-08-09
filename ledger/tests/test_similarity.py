"""SimHash 指纹与"疑似跑过"重复任务检测：确定性 / 相似度 / 检索链路。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from ledger import db, search
from ledger.similarity import simhash, simhash_similarity


# ---------------------------------------------------------------------------
# simhash 指纹
# ---------------------------------------------------------------------------


def test_simhash_deterministic_same_text() -> None:
    """同文本 → 同指纹；返回 16 位十六进制小写字符串。"""
    text = "把抖音订单数据清洗一下，输出清洗后的结果"
    assert simhash(text) == simhash(text)
    fp = simhash(text)
    assert len(fp) == 16
    int(fp, 16)  # 可解析为 64 位整数，不抛异常


def test_simhash_fnv_stable_across_hash_seed() -> None:
    """FNV-1a 实现确定性：不依赖内置 hash()（无随机盐），同文本指纹恒定。"""
    # 两次调用（同一进程）必须一致；且指纹来自确定性哈希而非 hash() 随机盐
    a = simhash("write a full tech handbook for review")
    b = simhash("write a full tech handbook for review")
    assert a == b
    assert a != simhash("completely different topic about quantum physics")


def test_simhash_similar_text_high_similarity() -> None:
    """相似文本 → 高相似度（> 0.8，接近"疑似跑过"阈值）。"""
    a = "把抖音订单数据清洗一下"
    b = "把抖音订单数据清洗一下并输出结果"
    assert simhash_similarity(a, b) > 0.8


def test_simhash_unrelated_text_low_similarity() -> None:
    """无关文本 → 低相似度（远低于阈值）。"""
    a = "把抖音订单数据清洗一下"
    b = "量子物理学的弦理论综述与推导"
    assert simhash_similarity(a, b) < 0.7


def test_simhash_empty_and_noise_text() -> None:
    """空文本/纯空白 → 全 0 指纹；纯标点等无词元文本退化为原文哈希（不同串不同指纹）。"""
    assert simhash("") == "0" * 16
    assert simhash("   ") == "0" * 16
    assert simhash_similarity("", "") == 1.0
    assert simhash_similarity("", "把抖音订单数据清洗一下") < 0.8
    # 不同无词元噪声串不应共用全 0 指纹（修复前 "!!!" 与 "???" 相似度误判 1.0）
    assert simhash("!!!") != "0" * 16
    assert simhash("!!!") != simhash("???")
    assert simhash_similarity("!!!", "???") < 0.8


# ---------------------------------------------------------------------------
# find_related_tasks / find_suspected_duplicates
# ---------------------------------------------------------------------------


def _seed_tasks(conn: sqlite3.Connection) -> None:
    """种子：3 个历史任务（1 个与查询 LIKE 命中、1 个与查询指纹相似、1 个无关）。"""
    conn.execute("INSERT INTO dirs(path) VALUES('/proj')")
    dir_id = conn.execute("SELECT id FROM dirs WHERE path='/proj'").fetchone()["id"]
    rows = [
        ("抖音订单数据清洗", "/proj", "2026-08-01 10:00:00"),
        ("把抖音订单数据清洗一下并输出结果", "/proj", "2026-08-02 11:00:00"),
        ("量子物理弦理论综述", "/other", "2026-08-03 12:00:00"),
    ]
    for title, dir_path, started_at in rows:
        conn.execute(
            """INSERT INTO tasks(title, goal, kind, dir_id, dir_path, started_at, file_count)
               VALUES(?, '', 'auto', ?, ?, ?, 0)""",
            (title, dir_id if dir_path == "/proj" else None, dir_path, started_at),
        )
    conn.commit()


def test_find_related_tasks_like_match_first(tmp_path: Path) -> None:
    """LIKE 命中（title 子串）优先于 simhash：match_type='like'。"""
    conn = db.ensure_db(tmp_path / "sim.db")
    _seed_tasks(conn)
    related = search.find_related_tasks(conn, "抖音订单数据清洗")
    assert related
    assert all(t["match_type"] == "like" for t in related)
    # 两个抖音标题均为 LIKE 命中（子串包含），按 started_at 倒序
    assert related[0]["title"] == "把抖音订单数据清洗一下并输出结果"
    assert "similarity" in related[0]
    conn.close()


def test_find_related_tasks_simhash_hint(tmp_path: Path) -> None:
    """无 LIKE 子串命中的相似标题 → simhash 命中：match_type='simhash' 且相似度 ≥ 阈值。"""
    conn = db.ensure_db(tmp_path / "sim.db")
    _seed_tasks(conn)
    # 查询是历史标题的改写（无子串包含关系），但指纹高度相似 → "疑似跑过"
    query = "把抖音订单数据清洗一下并输出最终结果"
    related = search.find_related_tasks(conn, query)
    simhash_hits = [t for t in related if t.get("match_type") == "simhash"]
    assert simhash_hits
    for t in simhash_hits:
        assert t["similarity"] >= search.SIMHASH_SIM_THRESHOLD
    conn.close()


def test_find_suspected_duplicates_only_simhash(tmp_path: Path) -> None:
    """find_suspected_duplicates 只返回指纹相似的历史任务（LIKE 命中不算"疑似"）。"""
    conn = db.ensure_db(tmp_path / "sim.db")
    _seed_tasks(conn)
    query = "把抖音订单数据清洗一下并输出最终结果"
    suspected = search.find_suspected_duplicates(conn, query)
    assert suspected
    assert all(t.get("match_type") == "simhash" for t in suspected)
    assert all(t["similarity"] >= search.SIMHASH_SIM_THRESHOLD for t in suspected)
    conn.close()


def test_find_related_tasks_no_match(tmp_path: Path) -> None:
    """无关查询 → 无 LIKE 且指纹不相似 → 返回空。"""
    conn = db.ensure_db(tmp_path / "sim.db")
    _seed_tasks(conn)
    related = search.find_related_tasks(conn, "完全无关的内容检索关键词")
    assert related == []
    conn.close()


def test_find_related_tasks_empty_db(tmp_path: Path) -> None:
    """空任务表 → 返回空（不报错）。"""
    conn = db.ensure_db(tmp_path / "sim.db")
    assert search.find_related_tasks(conn, "任何查询") == []
    assert search.find_suspected_duplicates(conn, "任何查询") == []
    conn.close()


# ---------------------------------------------------------------------------
# QA 独立验收补充边界（工程师未覆盖）
# ---------------------------------------------------------------------------


def test_simhash_ascii_long_vs_chinese_short_stable() -> None:
    """纯 ASCII 长文本 vs 中文短标题：确定性、不崩溃、相似度在合理范围。"""
    ascii_long = " ".join(f"token{i}" for i in range(200))
    zh_short = "抖音订单清洗"
    fp1, fp2 = simhash(ascii_long), simhash(zh_short)
    assert fp1 == simhash(ascii_long)  # 确定性
    assert len(fp1) == 16 and len(fp2) == 16
    int(fp1, 16)
    int(fp2, 16)
    # 内容无关 → 不触发"疑似跑过"（< 0.8）
    assert simhash_similarity(ascii_long, zh_short) < 0.8
    # ASCII 长文本删掉一个 token 仍保持高相似（指纹对单 token 差异稳定）
    ascii_long2 = " ".join(f"token{i}" for i in range(200) if i != 100)
    assert simhash_similarity(ascii_long, ascii_long2) > 0.8


def test_simhash_acceptance_pair_meets_threshold() -> None:
    """需求验收样例：高度相似的改写任务标题，指纹相似度应 ≥ 0.8。"""
    a = "把抖音订单数据清洗并输出最终结果"
    b = "把抖音订单数据清洗一下并输出结果"
    assert simhash_similarity(a, b) >= 0.8
