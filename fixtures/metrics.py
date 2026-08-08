"""S06 成效指标：三指标纯计算函数（可单测，不依赖 ledger 包）。

口径来源：《docs/acceptance/样机成效定义与验收方案-2026-08-08.md》§1 与
《docs/design/样机范围裁剪-2026-08-08.md》§2.7。全部为纯函数，输入输出确定。

指标速览
--------
1. 检索命中率 ``recall_at_k``：query 级命中率。
   - 对每条查询执行检索，目标文件出现在 top-k 即命中；命中率 = 命中数 / 查询数。
2. 聚类准确率 ``purity`` / ``macro_recall`` / ``unclassified_rate`` / ``pairwise_f1``：
   - 设 G = 真实任务分组（ground_truth.tasks 文件级）、S = 系统任务分组（task_id 非空）、
     U = 未归类文件集、P = 全部 AI 产出文件集（不含非产出文件）。
   - 纯度 Purity = Σᵢ maxⱼ |Sᵢ ∩ Gⱼ| ÷ Σᵢ |Sᵢ|（只统计被聚类的文件；未归类由未归类率单独衡量）。
   - 召回（宏平均）Recall = (1/|G|) × Σⱼ maxᵢ |Gⱼ ∩ Sᵢ| ÷ |Gⱼ|。
   - 未归类率 Unclassified = |U ∩ P| ÷ |P|（ground_truth 标记为产出的文件中 task_id=NULL 的比例）。
   - pairwise_f1：分组对级 F1（辅助指标）。
3. 找文件用时 ``median_ms``：一组耗时样本的中位数（毫秒）。
"""

from __future__ import annotations

from collections.abc import Iterable


def recall_at_k(
    found: list[list[str]],
    truth: list[set[str]],
    k: int,
) -> float:
    """检索命中率（query 级）：目标文件出现在 top-k 的查询占比。

    参数：
        found: 每条查询返回的 top-k 结果（路径列表），长度与 truth 一致。
        truth: 每条查询的期望目标集合（任一命中即算该查询命中）。
        k:     top-k 截断。
    返回：
        命中查询数 / 查询总数（0.0 ~ 1.0）；查询为空返回 0.0。
    """
    if not found:
        return 0.0
    hits = 0
    for top, targets in zip(found, truth):
        if any(item in targets for item in top[:k]):
            hits += 1
    return hits / len(found)


def purity(clusters: list[set[int]], groups: list[set[int]]) -> float:
    """聚类纯度：Σᵢ maxⱼ |Sᵢ ∩ Gⱼ| ÷ Σᵢ |Sᵢ|。

    只统计被聚类的文件（clusters 中出现的元素）；元素集合用整数 id 表示。
    调用方负责把 clusters 限制到与 groups 一致的 universe（例如只保留
    ground_truth 产出文件），避免"多余产出/数据源"因无真实标签而误伤纯度。

    参数：
        clusters: 系统任务分组（每个 set 为一个 task_id 的文件 id 集合）。
        groups:   真实任务分组（ground_truth 文件级归属）。
    返回：
        0.0 ~ 1.0；没有任何被聚类文件时返回 0.0。
    """
    total = sum(len(c) for c in clusters)
    if total <= 0:
        return 0.0
    score = 0.0
    for cluster in clusters:
        best = max((len(cluster & g) for g in groups), default=0)
        score += best
    return score / total


def macro_recall(clusters: list[set[int]], groups: list[set[int]]) -> float:
    """聚类召回（宏平均）：(1/|G|) × Σⱼ maxᵢ |Gⱼ ∩ Sᵢ| ÷ |Gⱼ|。

    每个真实任务组取"与任一系统任务的最大重合比例"，再对全部真实任务组取平均。
    未归类文件不计入召回（对应文件在系统任务中没有出现）。

    参数：
        clusters: 系统任务分组（文件 id 集合）。
        groups:   真实任务分组。
    返回：
        0.0 ~ 1.0；没有真实任务组时返回 0.0。
    """
    if not groups:
        return 0.0
    total = 0.0
    for g in groups:
        if not g:
            continue
        best = max((len(g & c) for c in clusters), default=0)
        total += best / len(g)
    return total / len(groups)


def unclassified_rate(total: int, unclassified: int) -> float:
    """未归类率：|U ∩ P| ÷ |P|（ground_truth 产出文件中 task_id=NULL 的比例）。

    参数：
        total:        全部 AI 产出文件数 |P|（不含非产出文件）。
        unclassified: 其中未归类的文件数 |U ∩ P|。
    返回：
        0.0 ~ 1.0；total <= 0 时返回 0.0。
    """
    if total <= 0:
        return 0.0
    return unclassified / total


def pairwise_f1(clusters: list[set[int]], groups: list[set[int]]) -> float:
    """分组对级 F1（聚类准确率辅助指标）。

    对 universe（clusters 与 groups 中出现的全部元素）两两成对：
    - precision = 系统同簇且真实同组的对数 / 系统同簇的对数
    - recall    = 系统同簇且真实同组的对数 / 真实同组的对数
    - F1 = 2·P·R / (P + R)
    元素少于 2 个时视为无争议（返回 1.0）；universe 为空返回 0.0。

    参数：
        clusters: 系统任务分组（文件 id 集合）。
        groups:   真实任务分组（文件 id 集合）。
    返回：
        0.0 ~ 1.0。
    """
    universe: set[int] = set()
    for s in clusters:
        universe |= s
    for s in groups:
        universe |= s
    elems = sorted(universe)
    if len(elems) < 2:
        return 1.0 if universe else 0.0

    def _pairs(sets: Iterable[set[int]]) -> set[tuple[int, int]]:
        pairs: set[tuple[int, int]] = set()
        for s in sets:
            members = sorted(s)
            for i in range(len(members)):
                for j in range(i + 1, len(members)):
                    pairs.add((members[i], members[j]))
        return pairs

    system_pairs = _pairs(clusters)
    truth_pairs = _pairs(groups)
    inter = system_pairs & truth_pairs
    precision = len(inter) / len(system_pairs) if system_pairs else 0.0
    recall = len(inter) / len(truth_pairs) if truth_pairs else 0.0
    if precision + recall <= 0.0:
        return 0.0
    return 2.0 * precision * recall / (precision + recall)


def median_ms(times: list[float]) -> float:
    """一组耗时样本的中位数（输入毫秒，输出毫秒；空列表返回 0.0）。"""
    if not times:
        return 0.0
    ordered = sorted(float(t) for t in times)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


if __name__ == "__main__":
    # 轻量自测（纯函数断言），供 S06 自测：python -m fixtures.metrics
    assert recall_at_k([["a", "b"], ["c"]], [{"b"}, {"x"}], 2) == 0.5
    assert recall_at_k([["a", "b"], ["c", "x"]], [{"b"}, {"x"}], 2) == 1.0
    assert recall_at_k([], [], 2) == 0.0
    assert abs(purity([{1, 2, 3}, {4, 5}], [{1, 2}, {3, 4, 5}]) - (2 + 2) / 5) < 1e-9
    assert abs(macro_recall([{1, 2, 3}, {4, 5}], [{1, 2}, {3, 4, 5}]) - (1.0 + 2 / 3) / 2) < 1e-9
    assert unclassified_rate(10, 2) == 0.2
    assert unclassified_rate(0, 0) == 0.0
    assert abs(pairwise_f1([{1, 2}, {3, 4}], [{1, 2}, {3, 4}]) - 1.0) < 1e-9
    assert median_ms([1.0, 2.0, 3.0]) == 2.0
    assert median_ms([1.0, 2.0]) == 1.5
    assert median_ms([]) == 0.0
    print("fixtures.metrics 自测通过：recall_at_k / purity / macro_recall / unclassified_rate / pairwise_f1 / median_ms")
