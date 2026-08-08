"""检索：查询归一化 + LIKE/FTS5 组合检索，中文友好。

- `_normalize_query`：去"上次那个/的结果/帮我找/的"等口语填充词（简化版）
- LIKE 中文子串为主通道，FTS5 英文/文件名加分，字段加权排序（name/summary/tags）
- `_semantic_search` 仅留接口（返回空 dict）；`semantic=True` 未配置时
  返回关键词结果并标注 `semantic: 'unavailable'`，绝不报错
- trigram 仅留配置项（未启用，LIKE 主通道不受影响）
"""
from __future__ import annotations

import re
import sqlite3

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


def find_related_tasks(conn: sqlite3.Connection, query: str, limit: int = 5) -> list[dict]:
    """检索时关联提示：相似主题的历史任务（用于"这活是不是跑过"）。"""
    terms = _like_terms(query)
    if not terms:
        return []
    rows = conn.execute(
        """SELECT t.*, d.path AS dir_path FROM tasks t
           LEFT JOIN dirs d ON d.id = t.dir_id
           WHERE t.title LIKE ? OR t.dir_path LIKE ?
           ORDER BY t.started_at DESC LIMIT ?""",
        (f"%{terms[0]}%", f"%{terms[0]}%", limit),
    ).fetchall()
    return [dict(r) for r in rows]
