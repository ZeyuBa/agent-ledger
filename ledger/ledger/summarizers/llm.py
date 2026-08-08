"""LLM 摘要引擎（E02 真实实现）：用 OpenAI 兼容 LLM 生成增强摘要/标签/建议名/来源推断。

E02 演进（用户点名："用上 LLM 增强的摘要 tag"）：
- 构造接收 `LLMConfig`（来自 `cfg.llm`，E01 已启用）；`available()` = enabled 且配置完整。
- `summarize(path) -> SummaryResult | None`：
  1. 复用 base 的 `_read_sample`（utf-8-sig → utf-8 → gb18030 → latin-1 三级兜底 + 大文件采样）；
  2. 按扩展名构造采样内容（CSV 前 100 行含表头 / JSON 顶层结构 / XLSX sheet+前几行 / 脚本 import+函数签名 / 文档前 2000 字）；
  3. 构造 prompt（系统角色 + JSON schema + 明确要求"只输出 JSON、tags 要具体"），调 `LLMClient.chat_json`；
  4. 容错解析为 `SummaryResult(engine='llm')`；LLM 失败/超时/解析失败/垃圾输出 → 返回 `None`，
     Scanner 检测到后自动降级 RuleSummarizer，**绝不抛异常**（延续 E01 降级纪律）。

SummaryResult 契约不变（engine ∈ {llm, rule}；tags list 入库逗号分隔；readable_name 供 rename.suggest 使用）。
LLM 输出的 `source_hint` 存入 `detail` 字段（files.detail 落库；files.source_hint 列留给 E03 会话解析）。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from ..llm_client import LLMConfig, LLMClient, LLMError
from .base import SummarizerBase, SummaryResult
from .rule import CATEGORY_BY_EXT

# LLM 输出 schema 允许的粒度 category（见 E02 prompt）；写入 DB 前映射到系统规范 category
_LLM_CATEGORIES = {"csv", "json", "xlsx", "script", "doc", "log", "image", "other"}
# 粒度 category → 系统规范 category（与 RuleSummarizer 一致：csv/json/xlsx 归 data）
_CATEGORY_MAP = {
    "csv": "data",
    "json": "data",
    "xlsx": "data",
    "script": "script",
    "doc": "doc",
    "log": "log",
    "image": "image",
    "other": "other",
}
_CANONICAL_CATEGORIES = set(CATEGORY_BY_EXT) | {"data", "script", "log", "doc", "image", "other"}

_SYSTEM_PROMPT = (
    "你是本地文件资产管理助手。请根据用户提供的文件路径、类型与采样内容，"
    "为该文件生成结构化元数据，全部用中文。"
    "只输出一个 JSON 对象，不要输出任何多余文字，不要使用 Markdown 代码块。"
)

_READABLE_NAME_INVALID_RE = re.compile(r"[^\w\u4e00-\u9fff\-]+")
_READABLE_NAME_DATE_PREFIX_RE = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}[\s_-]*")

_SCRIPT_IMPORT_RE = re.compile(
    r"^(import |from |def |class |async def |function |const |let |var "
    r"|CREATE |SELECT |INSERT |UPDATE |DELETE |#!/|\"\"\"|'''|# )"
)

# 泛词集合：真实质量断言用（tags 不能全是泛词）
GENERIC_TAGS = frozenset({"数据", "文件", "表格", "内容", "信息", "记录", "输出", "结果", "文件内容"})


class LLMSummarizer(SummarizerBase):
    """LLM 摘要引擎（OpenAI 兼容 API）。未启用/未配置/调用失败一律返回 None（降级规则引擎）。"""

    name = "llm"

    def __init__(
        self,
        config: LLMConfig | None = None,
        base_url: str = "",
        model: str = "",
        api_key: str = "",
    ) -> None:
        """构造：优先接收 `LLMConfig`；兼容旧签名（base_url/model/api_key 位置参数）。

        防御性兼容：误传整个 `Config` 对象（含 `.llm` 属性）时自动取其 LLM 配置，
        避免静默构造出空配置导致 LLM 永不生效。
        """
        super().__init__()
        if isinstance(config, LLMConfig):
            self.config = config
        elif isinstance(config, str):
            # 旧签名 LLMSummarizer(base_url, model, api_key)
            self.config = LLMConfig(
                base_url=config,
                model=base_url,
                api_key=model,
                enabled=True,  # 显式构造视为已启用
            )
        elif config is not None and getattr(config, "llm", None) is not None:
            # 误传 Config（或含 .llm 的对象）→ 取其 LLM 配置
            self.config = config.llm
        else:
            self.config = LLMConfig(
                base_url=base_url,
                model=model,
                api_key=api_key,
                enabled=True,
            )
        self._client = LLMClient(self.config)

    def available(self) -> bool:
        """是否可用：enabled 且 base_url/api_key/model 齐全。"""
        return self.config.available()

    # ------------------------------------------------------------------
    # 主入口
    # ------------------------------------------------------------------

    def summarize(self, path: Path) -> "SummaryResult | None":
        """对单个文件生成 LLM 摘要；任何失败返回 None（Scanner 降级 RuleSummarizer）。"""
        if not self.available():
            return None
        try:
            sample = self._build_sample(path)
            if sample is None:
                return None  # 二进制/图片/压缩包等无文本可读 → 降级规则引擎
            category = self._detect_category(path)
            messages = self._build_messages(path, sample)
            data = self._call_llm(messages)
            return self._parse_response(data, path, category)
        except Exception:
            # 降级纪律：LLM 失败/超时/解析失败/垃圾输出，一律返回 None，绝不抛异常
            return None

    # ------------------------------------------------------------------
    # 采样构造（按扩展名）
    # ------------------------------------------------------------------

    def _detect_category(self, path: Path) -> str:
        """按扩展名推断系统规范 category（与 RuleSummarizer 一致）。"""
        ext = Path(path).suffix.lower()
        for cat, exts in CATEGORY_BY_EXT.items():
            if ext in exts:
                return cat
        return "other"

    def _build_sample(self, path: Path) -> str | None:
        """按扩展名构造采样内容（供 LLM 分析）。无文本可读返回 None（降级）。"""
        ext = Path(path).suffix.lower()

        if ext in (".csv", ".tsv"):
            text = self._read_sample(path)
            if text is None:
                return None
            lines = text.splitlines()
            return "\n".join(lines[:100])  # CSV 前 100 行含表头

        if ext in (".json", ".jsonl", ".ndjson", ".ipynb"):
            return self._json_sample(path)

        if ext in (".xlsx", ".xls"):
            return self._xlsx_sample(path)

        if ext in CATEGORY_BY_EXT["script"]:
            text = self._read_sample(path)
            if text is None:
                return None
            lines = text.splitlines()[:120]
            keep = [ln.strip() for ln in lines if _SCRIPT_IMPORT_RE.match(ln.strip())]
            return "\n".join(keep[:60]) or "\n".join(lines[:60])

        if ext in CATEGORY_BY_EXT["doc"] | CATEGORY_BY_EXT["log"]:
            text = self._read_sample(path)
            if text is None:
                return None
            return "\n".join(text.splitlines()[:200])[:2000]  # 文档前 2000 字

        return None  # image/archive/audio/video 等无文本 → 降级规则引擎

    def _json_sample(self, path: Path) -> str | None:
        """JSON 顶层结构 + 样例值（解析失败回退文本预览）。"""
        text = self._read_sample(path)
        if text is None:
            return None
        try:
            data = json.loads(text)
        except (ValueError, json.JSONDecodeError):
            return text[:2000]

        def describe(obj, depth: int = 0) -> str:
            if isinstance(obj, dict):
                parts = []
                for k, v in list(obj.items())[:10]:
                    if isinstance(v, (dict, list)):
                        parts.append(f"{k}={describe(v, depth + 1)[:60]}")
                    else:
                        parts.append(f"{k}={str(v)[:20]}")
                return "{" + ", ".join(parts) + "}"
            if isinstance(obj, list):
                if obj and isinstance(obj[0], dict):
                    keys = ", ".join(list(obj[0].keys())[:8])
                    return f"[{len(obj)}条，元素字段: {keys}]"
                return f"[{len(obj)}条]"
            return str(obj)[:40]

        return f"JSON 顶层结构：\n{describe(data)[:2000]}"

    def _xlsx_sample(self, path: Path) -> str | None:
        """XLSX：sheet 名 + 每个 sheet 前几行单元格文本。"""
        try:
            from openpyxl import load_workbook
        except ImportError:
            return None
        try:
            wb = load_workbook(path, read_only=True, data_only=True)
        except Exception:
            return None
        parts: list[str] = []
        try:
            for ws in wb.worksheets[:3]:
                parts.append(f"[sheet] {ws.title}")
                for i, row in enumerate(ws.iter_rows(values_only=True)):
                    if i >= 6:
                        break
                    cells = [str(c) for c in row if c is not None][:10]
                    if cells:
                        parts.append(" | ".join(cells))
        finally:
            wb.close()
        sample = "\n".join(parts)[:2000]
        return sample or None

    # ------------------------------------------------------------------
    # Prompt 构造（E02 设计要求，代码内注释保留）
    # ------------------------------------------------------------------

    def _build_messages(self, path: Path, sample: str) -> list[dict]:
        """构造对话消息：[系统角色, 用户内容]。"""
        return [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": self._build_prompt(path, sample)},
        ]

    def _build_prompt(self, path: Path, sample: str) -> str:
        """构造用户提示词：输入（路径/类型/采样）+ 输出 JSON schema + 明确要求。

        E02 prompt 设计要求：
        - 系统角色：本地文件资产管理助手，全部用中文；
        - 输入：文件路径、类型、采样内容（CSV 前 100 行含表头 / JSON 顶层 keys+样例 /
          XLSX sheet 名+前几行单元格文本 / 脚本 import+函数签名 / 文档前 2000 字）；
        - 输出 JSON schema：summary/tags/category/readable_name/source_hint；
        - 明确要求：只输出 JSON 不多余文字；tags 要具体（如"订单量""GMV"），不要泛词（不要只有"数据""文件"）。
        """
        return (
            f"文件路径：{path}\n"
            f"文件类型：{self._detect_category(path)}（扩展名 {path.suffix.lower() or '无'}）\n"
            "采样内容：\n"
            "-----\n"
            f"{sample[:3000]}\n"
            "-----\n\n"
            "请输出 JSON 对象，字段定义如下：\n"
            '{"summary": "一句话中文摘要（≤50字，说明这是什么数据/结果）", '
            '"tags": ["3-5个中文标签，含领域/类型/关键维度"], '
            '"category": "csv|json|xlsx|script|doc|log|image|other", '
            '"readable_name": "语义化可读文件名（不含扩展名、不含日期前缀）", '
            '"source_hint": "数据来源推断（如原始数据文件路径/表头线索；不确定填空串）"}\n\n'
            "要求：\n"
            "0. 只输出 JSON，不要输出任何多余文字或 Markdown 代码块。\n"
            "1. summary 用一句话说明这份文件是什么数据/结果，例如「订单清洗后明细，含金额与类目」。\n"
            "2. tags 要具体，反映业务/关键维度（如「订单量」「GMV」「数据质量」「类目分布」），"
            "不要泛词（不要只写「数据」「文件」「表格」）。\n"
            "3. category 从 csv|json|xlsx|script|doc|log|image|other 选择最接近的。\n"
            "4. readable_name 是语义化文件名，不含扩展名、不含日期前缀，如「订单清洗后明细」。\n"
            "5. source_hint 推断数据来源（如原始数据路径、上游表名、表头线索）；不确定填空字符串。\n"
        )

    # ------------------------------------------------------------------
    # 调用与解析（保留 _call_llm/_parse_response 预留方法名，改为真实实现）
    # ------------------------------------------------------------------

    def _call_llm(self, messages: list[dict]) -> dict:
        """调用 LLM API 并解析 JSON；失败抛 LLMError（由 summarize 捕获降级）。"""
        return self._client.chat_json(messages)

    def _parse_response(self, data: dict, path: Path, category: str) -> SummaryResult:
        """容错解析 LLM 返回的 dict 为 SummaryResult；字段缺失/非法时回默认或抛错。"""
        if not isinstance(data, dict):
            raise ValueError("LLM 返回不是 JSON 对象")

        summary = str(data.get("summary") or "").strip()
        if not summary:
            raise ValueError("LLM 摘要为空（降级规则引擎）")

        tags: list[str] = []
        for t in data.get("tags") or []:
            tag = str(t).strip()
            if tag and tag not in tags:
                tags.append(tag)

        llm_cat = str(data.get("category") or "").strip().lower()
        if llm_cat in _CATEGORY_MAP:
            cat = _CATEGORY_MAP[llm_cat]
        elif llm_cat in _CANONICAL_CATEGORIES:
            cat = llm_cat
        else:
            cat = category  # 非法/未知 category → 用检测到的规范 category

        readable_name = self._sanitize_readable_name(str(data.get("readable_name") or ""))
        source_hint = str(data.get("source_hint") or "").strip()

        return SummaryResult(
            summary=summary,
            detail=source_hint,       # source_hint → files.detail（E03 会话解析再写 files.source_hint）
            tags=tags[:8],
            category=cat,
            readable_name=readable_name,
            engine="llm",
        )

    @staticmethod
    def _sanitize_readable_name(s: str) -> str:
        """清洗 LLM 返回的可读名：去日期前缀（rename.suggest 会按 mtime 补日期）、去非法字符。"""
        s = (s or "").strip()
        s = _READABLE_NAME_DATE_PREFIX_RE.sub("", s)
        s = _READABLE_NAME_INVALID_RE.sub("_", s).strip("_")
        return s[:40]
