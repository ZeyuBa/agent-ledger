"""检索最小回归：中文 LIKE / 英文 FTS / 查询归一化。"""
from __future__ import annotations

from pathlib import Path

from ledger import search


def _seed(conn) -> None:
    conn.execute("INSERT INTO dirs(path) VALUES('/tmp/s')")
    dir_id = conn.execute("SELECT id FROM dirs WHERE path='/tmp/s'").fetchone()["id"]
    conn.execute(
        """INSERT INTO files(dir_id, path, name, ext, size, mtime, content_hash,
           summary, tags, summary_engine)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (dir_id, "/tmp/s/抖音数据清洗_结果.csv", "抖音数据清洗_结果.csv", ".csv", 10, 1.0, "h1",
         "抖音数据清洗结果报告：目标人群 18-30 岁", "抖音,数据清洗,用户画像", "rule"),
    )
    conn.execute(
        """INSERT INTO files(dir_id, path, name, ext, size, mtime, content_hash,
           summary, tags, summary_engine)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (dir_id, "/tmp/s/report_analysis.md", "report_analysis.md", ".md", 20, 2.0, "h2",
         "月度产出报告，含 report 汇总", "报告,月度", "rule"),
    )
    conn.commit()


def test_chinese_like_hits_summary_and_name(conn) -> None:
    _seed(conn)
    results = search.search(conn, "抖音数据清洗")
    assert results
    assert results[0]["name"] == "抖音数据清洗_结果.csv"
    assert results[0]["score"] >= 9  # name(5) + summary(4) 双命中


def test_english_fts_hits_name(conn) -> None:
    _seed(conn)
    results = search.search(conn, "report")
    names = [r["name"] for r in results]
    assert "report_analysis.md" in names


def test_normalize_query_strips_fillers() -> None:
    assert search._normalize_query("上次那个抖音数据清洗的结果") == "抖音数据清洗"
    assert search._normalize_query("帮我找一下用户画像的报告") == "用户画像报告"
    assert search._normalize_query("  抖音  ") == "抖音"


def test_colloquial_query_hits(conn) -> None:
    _seed(conn)
    results = search.search(conn, "上次那个抖音数据清洗的结果")
    assert results
    assert results[0]["name"] == "抖音数据清洗_结果.csv"


def test_semantic_true_unavailable_no_error(conn) -> None:
    _seed(conn)
    results = search.search(conn, "抖音数据清洗", semantic=True)
    assert results
    assert all(r.get("semantic") == "unavailable" for r in results)
