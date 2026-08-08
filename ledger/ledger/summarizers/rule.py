"""规则摘要引擎：按扩展名分析文件内容，生成语义化中文摘要 + 标签。

由 v0.1 `ledger/summarizer.py` 整体迁入（零依赖可用）。
CSV/JSON/XLSX/脚本/日志/文档/图片/压缩包全覆盖；
中文摘要 + 标签是后续聚类与检索两个成效指标的原料，必须完整。
"""
from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from pathlib import Path

from .base import SummarizerBase, SummaryResult

MAX_CSV_ROWS = 300  # CSV 最多统计 300 行
CATEGORY_BY_EXT = {
    "data": {".csv", ".xlsx", ".xls", ".json", ".jsonl", ".parquet", ".feather", ".db", ".sqlite", ".sqlite3", ".ndjson"},
    "script": {".py", ".js", ".ts", ".tsx", ".sh", ".bash", ".zsh", ".sql", ".r", ".ipynb", ".ps1", ".bat", ".cmd", ".go", ".rs", ".java", ".c", ".cpp", ".pl", ".rb", ".php"},
    "log": {".log", ".out", ".err"},
    "doc": {".md", ".txt", ".html", ".htm", ".rst", ".csv-doc"},
    "image": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico"},
    "archive": {".zip", ".tar", ".gz", ".7z", ".rar"},
    "video": {".mp4", ".avi", ".mov", ".mkv", ".webm"},
    "audio": {".mp3", ".wav", ".flac", ".ogg", ".m4a"},
}

# 文件名中的"噪音词"：去掉后剩下主题词
NOISE_TOKENS = {
    "output", "result", "results", "final", "final_v2", "final_v3", "final2", "final3",
    "processed", "clean", "cleaned", "data", "dataset", "file", "files", "new", "copy",
    "export", "exported", "tmp", "temp", "test", "backup", "merged", "merge", "v2", "v3",
    "v4", "v5", "v1", "2", "3", "4", "5", "6", "7", "8", "9", "0", "out", "input",
    "输出", "结果", "数据", "文件", "最终", "最终版", "处理", "分析", "清洗", "清理",
    "导出", "合并", "汇总", "统计", "新版", "副本", "临时", "表", "表格",
}
# 摘要里的停用词（标签提取时过滤）
STOP_TAGS = {
    "数据", "文件", "结果", "输出", "表格", "包含", "内容", "信息", "记录", "生成",
    "使用", "用于", "来自", "格式", "字段", "列表", "一个", "包含列", "共", "行",
    "表格数据", "数据文件", "文件数据", "结果表",
}

_KEYWORD_RE = re.compile(r"[\u4e00-\u9fff]{2,10}")


def _extract_tags(*texts: str, limit: int = 8) -> list[str]:
    """从文本中提取中文关键词作为标签（去停用词、去重）。"""
    seen: list[str] = []
    for text in texts:
        if not text:
            continue
        for match in _KEYWORD_RE.findall(text):
            word = match.strip()
            if word in STOP_TAGS or len(word) < 2:
                continue
            if word not in seen:
                seen.append(word)
            if len(seen) >= limit:
                return seen
    return seen


def _theme_words(name: str, tags: list[str]) -> str:
    """从文件名+标签里提炼主题词，用于可读名/任务标题。"""
    stem = Path(name).stem
    parts = re.split(r"[_\-\s.]+", stem)
    kept = [p for p in parts if p and p.lower() not in NOISE_TOKENS and not p.isdigit()]
    theme = "".join(kept)
    if not theme and tags:
        theme = tags[0]
    return theme[:24]


class RuleSummarizer(SummarizerBase):
    """规则摘要引擎（零依赖可用）。"""

    name = "rule"

    def summarize(self, path: Path) -> SummaryResult:
        """对单个文件生成规则摘要，返回 SummaryResult(engine='rule')。"""
        p = Path(path)
        name = p.name
        ext = p.suffix.lower()
        stem = p.stem

        category = "other"
        for cat, exts in CATEGORY_BY_EXT.items():
            if ext in exts:
                category = cat
                break

        if ext == ".csv":
            result = self._summarize_csv(p)
        elif ext in (".json", ".jsonl", ".ndjson"):
            result = self._summarize_json(p)
        elif ext in (".xlsx", ".xls"):
            result = self._summarize_xlsx(p)
        elif category == "script":
            result = self._summarize_script(p, ext)
        elif category == "log":
            result = self._summarize_log(p)
        elif category == "doc":
            result = self._summarize_doc(p, ext)
        elif ext == ".svg":
            result = self._summarize_svg(p)
        elif category == "image":
            result = self._summarize_image(p)
        elif category == "archive":
            result = self._summarize_archive(p)
        else:
            # 其他类型：尝试作为文本预览
            text = self._read_sample(p)
            if text:
                result = {
                    "summary": f"{name}（文本预览）{text.strip()[:60]}",
                    "detail": "",
                    "tags": _extract_tags(stem),
                    "category": "doc" if ext in (".txt", ".md") else category,
                }
            else:
                result = {
                    "summary": f"{name}（二进制文件，未读取内容）",
                    "detail": "",
                    "tags": [],
                    "category": category,
                }

        tags = result.get("tags") or []
        if not tags:
            tags = _extract_tags(stem)
        theme = _theme_words(name, tags)
        readable_name = ""
        if theme:
            cat_label = {"data": "数据", "script": "脚本", "log": "日志", "doc": "文档", "image": "图片"}.get(category, "文件")
            readable_name = f"{theme}_{cat_label}"

        return SummaryResult(
            summary=result["summary"] or name,
            detail=result.get("detail", ""),
            tags=tags[:8],
            category=category,
            readable_name=readable_name,
            engine="rule",
        )

    def _summarize_csv(self, path: Path) -> dict:
        text = self._read_sample(path)
        if text is None:
            return {"summary": "CSV 文件（无法读取内容）", "detail": "", "tags": [], "category": "data"}
        sample = io.StringIO(text)
        try:
            reader = csv.reader(sample)
            rows: list[list[str]] = []
            for i, row in enumerate(reader):
                if i > MAX_CSV_ROWS:
                    break
                rows.append(row)
        except csv.Error:
            return {"summary": "CSV 文件（格式异常）", "detail": "", "tags": [], "category": "data"}

        if not rows:
            return {"summary": "CSV 文件（空）", "detail": "", "tags": [], "category": "data"}

        header = rows[0]
        total = len(rows)  # 含表头
        col_examples: list[str] = []
        for c, col in enumerate(header):
            example = ""
            for r in rows[1:6]:
                if c < len(r) and r[c].strip():
                    example = r[c].strip()[:12]
                    break
            col_examples.append(f"{col}={example}" if example else col)

        summary = f"CSV 表格，{total} 行，{len(header)} 列：{', '.join(header[:8])}"
        if len(header) > 8:
            summary += " 等"
        detail = "示例值：\n" + "\n".join(f"  {c}" for c in col_examples[:15])
        tags = _extract_tags(path.stem, " ".join(header))
        if not tags:
            tags = _extract_tags("数据表格")
        return {"summary": summary, "detail": detail, "tags": tags, "category": "data"}

    def _summarize_json(self, path: Path) -> dict:
        text = self._read_sample(path)
        if text is None:
            return {"summary": "JSON 文件（无法读取内容）", "detail": "", "tags": [], "category": "data"}
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return {
                "summary": f"JSON 文件（文本预览）{text[:60].strip()}",
                "detail": "",
                "tags": _extract_tags(path.stem),
                "category": "data",
            }

        def describe(obj, depth: int = 0) -> str:
            if isinstance(obj, dict):
                items = list(obj.items())[:10]
                parts = []
                for k, v in items:
                    if isinstance(v, (dict, list)):
                        parts.append(f"{k}({describe(v, depth+1)[:40]})")
                    else:
                        parts.append(f"{k}={str(v)[:16]}")
                return ", ".join(parts)
            if isinstance(obj, list):
                if obj and isinstance(obj[0], dict):
                    keys = ", ".join(list(obj[0].keys())[:8])
                    return f"数组[{len(obj)}] 条，元素字段：{keys}"
                return f"数组[{len(obj)}]"
            return str(obj)[:40]

        desc = describe(data)
        summary = f"JSON 数据：{desc[:90]}"
        detail = desc[:800]
        tags = _extract_tags(path.stem, summary)
        return {"summary": summary, "detail": detail, "tags": tags, "category": "data"}

    def _summarize_xlsx(self, path: Path) -> dict:
        try:
            from openpyxl import load_workbook
        except ImportError:
            return {"summary": "Excel 文件（未安装 openpyxl，无法读取）", "detail": "", "tags": [], "category": "data"}
        try:
            wb = load_workbook(path, read_only=True, data_only=True)
        except Exception:
            return {"summary": "Excel 文件（读取失败，可能已损坏或加密）", "detail": "", "tags": [], "category": "data"}

        sheets = []
        for ws in wb.worksheets[:5]:
            dim = f"{ws.max_row} 行 × {ws.max_column} 列" if ws.max_row else "空"
            sheets.append(f"{ws.title}({dim})")
        wb.close()
        summary = f"Excel 工作簿，{len(sheets)} 个 sheet：{'；'.join(sheets[:4])}"
        detail = "\n".join(sheets)
        tags = _extract_tags(path.stem, summary)
        return {"summary": summary, "detail": detail, "tags": tags, "category": "data"}

    def _summarize_script(self, path: Path, ext: str) -> dict:
        text = self._read_sample(path)
        if text is None:
            return {"summary": f"{ext} 脚本", "detail": "", "tags": [], "category": "script"}
        lines = text.splitlines()[:80]

        defs = [l.strip() for l in lines if re.match(r"^(def |class |function |const \w+ = |async function |CREATE |SELECT |import |from )", l.strip())]
        docstrings = [l.strip() for l in lines if re.match(r'^("""|\'\'\'|#|//|--|\* )', l.strip())][:3]

        lang = {".py": "Python", ".js": "JavaScript", ".ts": "TypeScript", ".sh": "Shell", ".sql": "SQL", ".r": "R", ".ipynb": "Notebook"}.get(ext, "脚本")
        defs_text = "；".join(defs[:6]) or "无顶层定义"
        summary = f"{lang} 脚本：{defs_text}"
        if docstrings:
            hint = docstrings[0].lstrip("#/ *-—–\"'").strip()
            if hint:
                summary += f"；说明：{hint[:40]}"
        detail = "\n".join(lines[:40])
        tags = _extract_tags(path.stem, summary)
        if not tags:
            tags = _extract_tags(f"{lang} 脚本")
        return {"summary": summary, "detail": detail, "tags": tags, "category": "script"}

    def _summarize_log(self, path: Path) -> dict:
        text = self._read_sample(path)
        if text is None:
            return {"summary": "日志文件", "detail": "", "tags": [], "category": "log"}
        lines = text.splitlines()
        total = len(lines)
        errs = sum(1 for l in lines[:3000] if re.search(r"\b(ERROR|Traceback|失败|异常)\b", l, re.I))
        warns = sum(1 for l in lines[:3000] if re.search(r"\b(WARN|WARNING|警告)\b", l, re.I))
        head = [l.strip()[:90] for l in lines[:3] if l.strip()]
        tail = [l.strip()[:90] for l in lines[-3:] if l.strip()]
        summary = f"运行日志，共 {total} 行" + (f"，ERROR {errs} 条" if errs else "") + (f"，WARN {warns} 条" if warns else "")
        detail = "开头：\n" + "\n".join(head) + "\n结尾：\n" + "\n".join(tail)
        tags = _extract_tags(path.stem, summary)
        return {"summary": summary, "detail": detail, "tags": tags, "category": "log"}

    def _summarize_doc(self, path: Path, ext: str) -> dict:
        text = self._read_sample(path)
        if text is None:
            return {"summary": "文档文件", "detail": "", "tags": [], "category": "doc"}
        lines = text.splitlines()[:60]
        if ext in (".html", ".htm"):
            m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
            title = m.group(1).strip() if m else "HTML 页面"
            summary = f"HTML 页面：{title[:60]}"
            tags = _extract_tags(path.stem, title)
        else:
            titles = [l.strip("#> ") for l in lines if l.strip().startswith(("#", ">"))]
            title = titles[0][:60] if titles else (path.stem[:40] or "文档")
            summary = f"文档：{title}"
            tags = _extract_tags(path.stem, " ".join(titles) or summary)
        detail = "\n".join(lines[:40])
        return {"summary": summary, "detail": detail, "tags": tags, "category": "doc"}

    def _summarize_image(self, path: Path) -> dict:
        try:
            from PIL import Image
            with Image.open(path) as img:
                w, h = img.size
            fmt = img.format or ""
            return {
                "summary": f"图片 {fmt} {w}×{h}",
                "detail": f"尺寸 {w}×{h}",
                "tags": _extract_tags(path.stem),
                "category": "image",
            }
        except Exception:
            return {"summary": "图片文件", "detail": "", "tags": _extract_tags(path.stem), "category": "image"}

    def _summarize_svg(self, path: Path) -> dict:
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")[:20000]
            m = re.search(r'<svg[^>]*viewBox="([^"]+)"', text)
            dim = m.group(1) if m else "未知尺寸"
            title_m = re.search(r"<title>(.*?)</title>", text, re.I | re.S)
            title = title_m.group(1).strip()[:40] if title_m else ""
            summary = f"SVG 矢量图（viewBox: {dim}）" + (f"，标题：{title}" if title else "")
            return {"summary": summary, "detail": "", "tags": _extract_tags(path.stem, title), "category": "image"}
        except Exception:
            return {"summary": "SVG 矢量图", "detail": "", "tags": _extract_tags(path.stem), "category": "image"}

    def _summarize_archive(self, path: Path) -> dict:
        try:
            if zipfile.is_zipfile(path):
                with zipfile.ZipFile(path) as zf:
                    names = zf.namelist()[:10]
                return {
                    "summary": f"ZIP 压缩包，内含 {len(names)}+ 个文件：{'、'.join(names[:5])}",
                    "detail": "\n".join(names),
                    "tags": _extract_tags(path.stem),
                    "category": "archive",
                }
        except Exception:
            pass
        return {"summary": "压缩包文件", "detail": "", "tags": _extract_tags(path.stem), "category": "archive"}
