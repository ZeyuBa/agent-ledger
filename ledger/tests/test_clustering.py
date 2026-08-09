"""聚类最小回归：同目录聚合 / 跨目录聚合 / 未归类（弱信号）/ 人工拆分。"""
from __future__ import annotations

from pathlib import Path

from ledger import clustering, taskops

T0 = 1750000000.0  # 固定基准 mtime（unix epoch 秒）


def test_same_dir_cluster(conn, add_dir, add_file) -> None:
    d = add_dir(Path("/tmp/a"))
    add_file(d, "抖音用户画像分析_结果.csv", T0, tags="抖音用户画像分析,用户,数据", summary="抖音用户画像分析结果报告")
    add_file(d, "抖音用户画像分析_清洗.csv", T0 + 60, tags="抖音用户画像分析,用户,清洗", summary="抖音用户画像数据清洗")
    add_file(d, "抖音用户画像分析_图表.csv", T0 + 120, tags="抖音用户画像分析,用户,图表", summary="抖音用户画像分析图表")

    created = clustering.cluster_all(conn)
    assert created == 1
    task = conn.execute("SELECT * FROM tasks").fetchone()
    assert task["kind"] == "auto"
    assert task["dir_id"] == d
    assert task["goal"] != ""
    cnt = conn.execute("SELECT COUNT(*) c FROM files WHERE task_id=?", (task["id"],)).fetchone()["c"]
    assert cnt == 3


def test_cross_dir_cluster(conn, add_dir, add_file) -> None:
    d1 = add_dir(Path("/tmp/a1"))
    d2 = add_dir(Path("/tmp/a2"))
    add_file(d1, "直播用户分析_结果.csv", T0, tags="直播用户,分析,数据", summary="直播用户分析结果")
    add_file(d1, "直播用户分析_清洗.csv", T0 + 60, tags="直播用户,分析,清洗", summary="直播用户数据清洗")
    add_file(d2, "直播用户分析_图表.csv", T0 + 120, tags="直播用户,分析,图表", summary="直播用户图表")
    add_file(d2, "直播用户分析_报告.csv", T0 + 180, tags="直播用户,分析,报告", summary="直播用户报告")

    created = clustering.cluster_all(conn)
    assert created == 1
    task = conn.execute("SELECT * FROM tasks").fetchone()
    assert task["dir_id"] is None  # 跨目录 → dir_id 可空
    cnt = conn.execute("SELECT COUNT(*) c FROM files WHERE task_id=?", (task["id"],)).fetchone()["c"]
    assert cnt == 4


def test_weak_signal_unclassified(conn, add_dir, add_file) -> None:
    d = add_dir(Path("/tmp/w"))
    add_file(d, "抖音用户画像分析_结果.csv", T0, tags="抖音,用户画像", summary="抖音用户画像分析")
    add_file(d, "抖音用户画像分析_清洗.csv", T0 + 60, tags="抖音,用户画像", summary="抖音用户画像清洗")
    # 无信号杂项（非 ai_likely 且无信号词）→ 不参与聚类（S06：避免成为簇锚点拆散同目录产出）
    add_file(d, "server.bin", T0 + 120, tags="", summary="binary")

    created = clustering.cluster_all(conn)
    assert created == 1  # 只有前两个有信号文件聚成任务
    rows = {r["name"]: r["task_id"] for r in conn.execute("SELECT name, task_id FROM files").fetchall()}
    assert rows["抖音用户画像分析_结果.csv"] is not None
    assert rows["抖音用户画像分析_清洗.csv"] is not None
    assert rows["server.bin"] is None  # 无信号杂项 → 未归类


def test_same_dir_strong_signal(conn, add_dir, add_file) -> None:
    """S06 校准：同目录 + 时间窗内跨类型文件靠强信号聚合（output_v1.csv ↔ output_v3.xlsx 场景）。"""
    d = add_dir(Path("/tmp/sd"))
    add_file(d, "output_v1.csv", T0, tags="订单号,金额,日期", summary="CSV 表格，5 行，5 列：订单号,金额,日期")
    add_file(d, "output_v3.xlsx", T0 + 60, tags="工作簿,汇总概览", summary="Excel 工作簿，3 个 sheet")
    add_file(d, "clean_v2.py", T0 + 120, tags="订单,清洗脚本", summary="Python 脚本：def clean_orders()")

    created = clustering.cluster_all(conn)
    assert created == 1
    task_id = conn.execute("SELECT id FROM tasks LIMIT 1").fetchone()["id"]
    cnt = conn.execute("SELECT COUNT(*) c FROM files WHERE task_id=?", (task_id,)).fetchone()["c"]
    assert cnt == 3  # 三个文件同目录且时间窗内 → 强信号同簇（即使标签不相交）


def test_skip_no_signal_prevents_anchor_split(conn, add_dir, add_file) -> None:
    """S06 校准：无信号文件不成为新簇锚点，避免同目录真实产出被拆散。"""
    d = add_dir(Path("/tmp/an"))
    add_file(d, "anomaly_report.txt", T0, tags="", summary="text")
    add_file(d, "anomaly_v2.xlsx", T0 + 60, tags="工作簿,金额异常订单", summary="Excel 工作簿，2 个 sheet")
    add_file(d, "report_v3.md", T0 + 120, tags="异常检测报告", summary="文档：异常检测报告")

    created = clustering.cluster_all(conn)
    assert created == 1
    task_id = conn.execute("SELECT id FROM tasks LIMIT 1").fetchone()["id"]
    cnt = conn.execute("SELECT COUNT(*) c FROM files WHERE task_id=?", (task_id,)).fetchone()["c"]
    assert cnt == 2  # xlsx + md 同簇；无信号 txt 保持未归类，不拆散它们
    rows = {r["name"]: r["task_id"] for r in conn.execute("SELECT name, task_id FROM files").fetchall()}
    assert rows["anomaly_report.txt"] is None


def test_split_task_unassigns_files(conn, add_dir, add_file) -> None:
    d = add_dir(Path("/tmp/s"))
    f1 = add_file(d, "主题A_结果.csv", T0, tags="主题A,数据", summary="主题A 数据")
    f2 = add_file(d, "主题A_清洗.csv", T0 + 60, tags="主题A,数据", summary="主题A 清洗")
    f3 = add_file(d, "主题A_图表.csv", T0 + 120, tags="主题A,数据", summary="主题A 图表")
    clustering.cluster_all(conn)
    task_id = conn.execute("SELECT id FROM tasks LIMIT 1").fetchone()["id"]

    res = taskops.split_task(conn, task_id, [f1])
    assert res["files_moved"] == 1
    assert conn.execute("SELECT task_id FROM files WHERE id=?", (f1,)).fetchone()["task_id"] is None
    assert conn.execute("SELECT task_id FROM files WHERE id=?", (f2,)).fetchone()["task_id"] == task_id
    # 剩余 2 个文件，任务保留
    assert conn.execute("SELECT COUNT(*) c FROM tasks WHERE id=?", (task_id,)).fetchone()["c"] == 1

    # 拆空 → 任务删除
    taskops.split_task(conn, task_id, [f2, f3])
    assert conn.execute("SELECT COUNT(*) c FROM tasks WHERE id=?", (task_id,)).fetchone()["c"] == 0


# ---------------------------------------------------------------------------
# 标题可读性（迭代 2）：泛化英文文件名不再作为标题兜底
# ---------------------------------------------------------------------------


def test_cluster_theme_skips_generic_english_filename(conn, add_dir, add_file) -> None:
    """main.py / config.py 等泛化英文文件名不再作为标题（落到目录名兜底）。"""
    d = add_dir(Path("/tmp/proj"))
    for name in ("main.py", "config.py", "utils.py"):
        add_file(d, name, T0, tags="", summary="Python 脚本：import argparse",
                 path=f"/tmp/proj/{name}")
    # 直接测 _cluster_theme：泛化英文文件名应被跳过 → 目录名兜底（proj）
    rows = conn.execute("SELECT * FROM files WHERE dir_id=? ORDER BY mtime", (d,)).fetchall()
    theme = clustering._cluster_theme(list(rows))
    assert theme not in ("main", "config", "utils", "mainconfig", "configutils")
    assert theme == "proj"


def test_cluster_theme_prefers_summary_chinese_over_english_filename(
    conn, add_dir, add_file
) -> None:
    """无标签但 summary 含中文关键词时，用中文替换英文文件名兜底。"""
    d = add_dir(Path("/tmp/docproj"))
    add_file(d, "report.md", T0, tags="", summary="文档：销售订单月度汇总报告")
    add_file(d, "report_v2.md", T0 + 60, tags="", summary="文档：销售订单月度汇总报告（修订）")

    created = clustering.cluster_all(conn)
    assert created == 1
    task = conn.execute("SELECT * FROM tasks").fetchone()
    assert "订单" in task["title"] or "汇总" in task["title"] or "销售" in task["title"]


def test_merge_bigrams_merges_overlapping() -> None:
    """相邻中文二元组共享一字 → 合并为更长词（售订+订单 → 售订单）。"""
    assert clustering._merge_bigrams(["售订", "订单", "清洗"]) == ["售订单", "清洗"]
    # 不重叠的二元组原样保留
    assert clustering._merge_bigrams(["售订", "单清"]) == ["售订", "单清"]
    # 非二元组原样保留
    assert clustering._merge_bigrams(["抖音", "清洗", "codex"]) == ["抖音", "清洗", "codex"]
