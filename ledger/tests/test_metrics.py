"""S06 三指标纯函数的最小回归测试（与 ledger/tests 同套 pytest 运行）。

运行：cd ledger && python -m pytest tests/test_metrics.py -q
"""

from __future__ import annotations

import sys
from pathlib import Path

# ledger/tests/ 上两级 = 项目根（fixtures 包所在）
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from fixtures.metrics import (  # noqa: E402
    macro_recall,
    median_ms,
    pairwise_f1,
    purity,
    recall_at_k,
    unclassified_rate,
)


def test_recall_at_k_basic() -> None:
    # 第 1 条命中 top-2，第 2 条未命中
    found = [["a", "b"], ["c", "d"]]
    truth = [{"b"}, {"x"}]
    assert recall_at_k(found, truth, 2) == 0.5
    assert recall_at_k([["a", "b"], ["c", "x"]], [{"b"}, {"x"}], 2) == 1.0


def test_recall_at_k_edge() -> None:
    assert recall_at_k([], [], 2) == 0.0
    # top-k 截断：目标在第 3 位，k=2 不命中，k=3 命中
    assert recall_at_k([["a", "b", "c"]], [{"c"}], 2) == 0.0
    assert recall_at_k([["a", "b", "c"]], [{"c"}], 3) == 1.0


def test_purity() -> None:
    # 簇 {1,2,3} 与 G1 交 2、G2 交 1 → 取 2；簇 {4,5} 与 G2 交 2 → 取 2
    clusters = [{1, 2, 3}, {4, 5}]
    groups = [{1, 2}, {3, 4, 5}]
    assert abs(purity(clusters, groups) - 4 / 5) < 1e-9
    assert purity([], groups) == 0.0


def test_macro_recall() -> None:
    clusters = [{1, 2, 3}, {4, 5}]
    groups = [{1, 2}, {3, 4, 5}]
    # G1 全在簇1 → 1.0；G2 中 4,5 在簇2、3 在簇1 → 2/3
    assert abs(macro_recall(clusters, groups) - (1.0 + 2 / 3) / 2) < 1e-9
    assert macro_recall(clusters, []) == 0.0


def test_unclassified_rate() -> None:
    assert unclassified_rate(10, 2) == 0.2
    assert unclassified_rate(10, 0) == 0.0
    assert unclassified_rate(0, 0) == 0.0


def test_pairwise_f1() -> None:
    assert abs(pairwise_f1([{1, 2}, {3, 4}], [{1, 2}, {3, 4}]) - 1.0) < 1e-9
    # 完全不一致：系统同簇但真实不同组 → precision 0
    assert pairwise_f1([{1, 2}], [{1}, {2}]) == 0.0
    assert pairwise_f1([{1}], [{1}]) == 1.0  # 单元素无对，视为一致
    assert pairwise_f1([], []) == 0.0


def test_median_ms() -> None:
    assert median_ms([1.0, 2.0, 3.0]) == 2.0
    assert median_ms([1.0, 2.0]) == 1.5
    assert median_ms([]) == 0.0
    assert median_ms([5.0]) == 5.0
