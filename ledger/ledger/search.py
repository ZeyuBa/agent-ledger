"""检索：查询归一化 + LIKE/FTS5 组合检索 + SimHash"疑似跑过"提示，中文友好。

- `_normalize_query`：去"上次那个/的结果/帮我找/的"等口语填充词（简化版）
- LIKE 中文子串为主通道，FTS5 英文/文件名加分，字段加权排序（name/summary/tags）
- `find_related_tasks`：LIKE 匹配历史任务为主，另用 simhash 指纹相似度辅助——
  相似度 ≥ `SIMHASH_SIM_THRESHOLD` 的历史任务也纳入（"这活是不是跑过"）
- `_semantic_search` 仅留接口（返回空 dict）；`semantic=True` 未配置时
  返回关键词结果并标注 `semantic: 'unavailable'`，绝不报错
- trigram 仅留配置项（未启用，LIKE 主通道不受影响）
"""
from __future__ import annotations

import re
import sqlite3

from .similarity import simhash, simhash_similarity

# FTS5 的 unicode61 分词对中文不友好（整句当一个 token），
# 因此中文主要靠 LIKE 子串匹配；英文/数字/文件名用 FTS5 加分。
_ASCII_RE = re.compile(r"[A-Za-z0-9_\-\.]{2,}")

# 口语查询填充词（按序替换，先长后短避免残留）
_FILLER_PHRASES = (
    "上次那个", "上次的", "帮我找一下", "帮我查找", "帮我找", "帮我搜",
    "找一下", "查一下", "有没有", "的那个", "的结果", "的文件",
    "那个", "这个", "关于",
)


def _normalize_query(q: str) -> str:
    """查询归一化：去掉口语填充词，保留核心关键词。空结果回退原文。"""
    s = q.strip()
    if not s:
        return ""
    for phrase in _FILLER_PHRASES:
        s = s.replace(phrase, "")
    s = s.replace("的", "")  # 去掉助词"的"（查询侧，规则摘要中"的"极少，风险低）
    s = re.sub(r"\s+", " ", s).strip()
    s = s.rstrip("了吗呢吧啊")
    return s or q.strip()


def _fts_query(q: str) -> str:
    """从查询中提取可用的 FTS token，组装 MATCH 表达式。"""
    tokens = _ASCII_RE.findall(q)
    tokens = [t for t in tokens if len(t) >= 2]
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"' for t in tokens[:8])


def _like_terms(q: str) -> list[str]:
    """把查询拆成若干 LIKE 词（整体 + 空白分词）。"""
    q = q.strip()
    if not q:
        return []
    terms = {q}
    for part in re.split(r"[\s,，;；]+", q):
        if len(part) >= 2:
            terms.add(part)
    return list(terms)


SEARCH_FIELDS = "path, name, summary, detail, tags, source_hint"
# LIKE 命中权重：命中字段越多/越靠前，分数越高
# source_hint（E03 会话意图词注入）纳入检索：让只存在于会话里的意图词可命中
FIELD_WEIGHT = {"name": 5, "summary": 4, "tags": 3, "source_hint": 2, "path": 2, "detail": 1}

# "疑似跑过"重复任务检测的 SimHash 相似度阈值（0~1，越接近 1 越像）
SIMHASH_SIM_THRESHOLD = 0.8


def _semantic_search(conn: sqlite3.Connection, q: str, top_n: int) -> dict:
    """语义检索（预留）：embedding 未配置，返回空 dict（不参与融合）。"""
    return {}


def search(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 30,
    semantic: bool = False,
) -> list[dict]:
    """组合检索，返回按相关度排序的结果列表。

    semantic=True 且未配置 embedding 时：返回关键词结果，每条标注 semantic='unavailable'。
    """
    q = _normalize_query(query)
    if not q:
        return []

    like_terms = _like_terms(q)
    fts_expr = _fts_query(q)

    scored: dict[int, dict] = {}

    # 1) FTS5（英文/数字/文件名）——加分通道
    if fts_expr:
        try:
            rows = conn.execute(
                f"""SELECT f.id, bm25(files_fts) AS bscore
                    FROM files_fts JOIN files f ON f.id = files_fts.rowid
                    WHERE files_fts MATCH ?
                    ORDER BY bscore
                    LIMIT ?""",
                (fts_expr, limit * 4),
            ).fetchall()
            for r in rows:
                entry = scored.setdefault(r["id"], {"score": 0.0, "fts": True})
                entry["score"] += 8.0
        except sqlite3.OperationalError:
            pass

    # 2) LIKE 子串匹配（中文主力；含 E03 注入的 source_hint 意图词）
    for term in like_terms:
        pattern = f"%{term}%"
        rows = conn.execute(
            f"""SELECT id, path, name, summary, detail, tags, source_hint FROM files
                WHERE path LIKE ? OR name LIKE ? OR summary LIKE ?
                   OR detail LIKE ? OR tags LIKE ? OR source_hint LIKE ?
                LIMIT ?""",
            (pattern, pattern, pattern, pattern, pattern, pattern, limit * 4),
        ).fetchall()
        for r in rows:
            entry = scored.setdefault(r["id"], {"score": 0.0, "fts": False})
            # 统计该文件在哪些字段命中
            hits = 0
            for field, weight in FIELD_WEIGHT.items():
                val = r[field] or ""
                if term in val:
                    hits += weight
            entry["score"] += hits

    if not scored:
        return []

    # 取 top N，补全详情
    ranked = sorted(scored.items(), key=lambda kv: kv[1]["score"], reverse=True)[:limit]
    ids = [rid for rid, _ in ranked]
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(
        f"""SELECT f.*, t.title AS task_title, t.archived AS task_archived, d.path AS dir_path
            FROM files f
            LEFT JOIN tasks t ON t.id = f.task_id
            LEFT JOIN dirs d ON d.id = f.dir_id
            WHERE f.id IN ({placeholders})""",
        ids,
    ).fetchall()
    by_id = {r["id"]: r for r in rows}

    results = []
    for rid, meta in ranked:
        r = by_id.get(rid)
        if not r:
            continue
        item = {
            "id": r["id"],
            "path": r["path"],
            "name": r["name"],
            "summary": r["summary"],
            "detail": r["detail"],
            "tags": (r["tags"] or "").split(",") if r["tags"] else [],
            "category": r["category"],
            "readable_name": r["readable_name"],
            "source_hint": r["source_hint"] or "",
            "task_id": r["task_id"],
            "task_title": r["task_title"],
            "task_archived": bool(r["task_archived"]),
            "archived": bool(r["archived"]),
            "dir_path": r["dir_path"],
            "mtime": r["mtime"],
            "score": round(meta["score"], 1),
        }
        results.append(item)

    if semantic:
        # 预留：embedding 可用时融合 _semantic_search 结果；未配置则标注不可用
        _semantic_search(conn, q, limit)
        for item in results:
            item["semantic"] = "unavailable"
    return results


def _related_task_candidates(
    conn: sqlite3.Connection, query: str
) -> tuple[list[dict], list[dict]]:
    """计算历史任务候选：返回 (LIKE 命中, SimHash 命中)，均未截断。

    - LIKE 命中：title/dir_path 含查询子串（match_type="like"，按 started_at 倒序）；
    - SimHash 命中：查询与任务标题指纹相似度 ≥ SIMHASH_SIM_THRESHOLD
      （match_type="simhash"，按相似度降序）；
    - 任务量级小（几十~几百），每次检索全量计算可接受。
    """
    q = _normalize_query(query)
    if not q:
        return [], []
    terms = _like_terms(q)
    if not terms:
        return [], []
    rows = conn.execute(
        """SELECT t.*, d.path AS dir_path FROM tasks t
           LEFT JOIN dirs d ON d.id = t.dir_id
           ORDER BY t.started_at DESC"""
    ).fetchall()

    like_matches: list[dict] = []
    simhash_matches: list[dict] = []
    for t in [dict(r) for r in rows]:
        title = (t.get("title") or "").strip()
        dir_path = t.get("dir_path") or ""
        like_hit = any(term in title or term in dir_path for term in terms)
        similarity = 0.0
        if title:
            similarity = simhash_similarity(q, title)
        t["similarity"] = round(similarity, 3)
        if like_hit:
            t["match_type"] = "like"
            like_matches.append(t)
        elif similarity >= SIMHASH_SIM_THRESHOLD:
            t["match_type"] = "simhash"
            simhash_matches.append(t)
    # like 保持 started_at 倒序（原 ORDER BY 语义）；simhash 按相似度降序
    simhash_matches.sort(key=lambda t: t["similarity"], reverse=True)
    return like_matches, simhash_matches


def find_related_tasks(conn: sqlite3.Connection, query: str, limit: int = 5) -> list[dict]:
    """检索时关联提示：相似主题的历史任务（"这活是不是跑过"）。

    LIKE 匹配为主，SimHash 指纹相似度（≥ SIMHASH_SIM_THRESHOLD）辅助；
    返回任务 dict，额外带 match_type（"like"/"simhash"）与 similarity 字段。
    """
    like_matches, simhash_matches = _related_task_candidates(conn, query)
    return (like_matches + simhash_matches)[:limit]


def find_suspected_duplicates(conn: sqlite3.Connection, query: str, limit: int = 5) -> list[dict]:
    """SimHash"疑似跑过"提示：只返回指纹相似度 ≥ 阈值的历史任务（有检索结果时用）。"""
    _, simhash_matches = _related_task_candidates(conn, query)
    return simhash_matches[:limit]
