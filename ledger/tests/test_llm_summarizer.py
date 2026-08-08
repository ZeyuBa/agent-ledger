"""E02：LLM 摘要引擎测试——prompt 构造 / JSON 解析容错 / 失败降级 / 真实调用（CSV+XLSX）。

覆盖：
- LLMSummarizer.available()（enabled + 配置完整）
- 采样构造：CSV 前 100 行、JSON 顶层结构、XLSX sheet 文本、脚本 import、文档前 2000 字
- prompt 构造：包含文件路径/采样内容/JSON schema/中文要求
- JSON 解析容错：```json 围栏 / 多余文字 / 字段缺失 / 非法 category / 可读名日期前缀剥离 / tags 去重
- 失败降级：LLM 返回垃圾 / HTTP 500 / 未启用 → summarize 返回 None（绝不抛异常）
- 真实调用：用户 key 下 1 个 CSV + 1 个 xlsx，验证 engine='llm'、tags 非泛词、summary 中文
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from ledger.llm_client import LLMClient, LLMConfig
from ledger.summarizers.llm import GENERIC_TAGS, LLMSummarizer


def _make(cfg: LLMConfig | None = None, handler=None) -> LLMSummarizer:
    cfg = cfg or LLMConfig(
        base_url="https://example.com/v1",
        api_key="sk-test",
        model="test-model",
        enabled=True,
        timeout=5.0,
    )
    sm = LLMSummarizer(cfg)
    if handler is not None:
        sm._client = LLMClient(cfg, transport=httpx.MockTransport(handler))
    return sm


def _ok_json(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(data, ensure_ascii=False)}}]})


def _write_csv(tmp_path: Path, name: str = "order_clean.csv") -> Path:
    p = tmp_path / name
    p.write_text(
        "订单号,用户ID,金额,日期,类目\n"
        "DD202608010000,u1003,211.02,2026-08-01,家居\n"
        "DD202608010001,u1054,93.08,2026-08-05,数码\n",
        encoding="utf-8",
    )
    return p


# ---------------------------------------------------------------------------
# available / 采样 / prompt
# ---------------------------------------------------------------------------


class TestAvailable:
    def test_enabled_and_complete(self):
        sm = _make()
        assert sm.available()

    def test_disabled(self):
        sm = _make(cfg=LLMConfig(base_url="https://x", api_key="sk", model="m", enabled=False))
        assert not sm.available()

    def test_incomplete(self):
        sm = _make(cfg=LLMConfig(enabled=True))
        assert not sm.available()

    def test_legacy_positional_args(self):
        sm = LLMSummarizer("https://x/v1", "m", "sk-abc")
        assert sm.available()
        assert sm.config.model == "m"
        assert sm.config.api_key == "sk-abc"

    def test_accepts_config_object_with_llm(self):
        """误传整个 Config 对象时自动取其 .llm（防御性兼容）。"""
        from ledger.config import Config

        cfg = Config()
        cfg.llm = LLMConfig(base_url="https://x/v1", api_key="sk-test", model="m", enabled=True)
        sm = LLMSummarizer(cfg)
        assert sm.available()
        assert sm.config.base_url == "https://x/v1"


class TestSample:
    def test_csv_sample_has_header(self, tmp_path):
        p = _write_csv(tmp_path)
        sm = _make()
        sample = sm._build_sample(p)
        assert sample is not None
        assert "订单号" in sample
        assert "u1003" in sample

    def test_json_sample_structure(self, tmp_path):
        p = tmp_path / "data.json"
        p.write_text('{"orders": [{"id": 1, "amount": 10}], "total": 1}', encoding="utf-8")
        sm = _make()
        sample = sm._build_sample(p)
        assert sample is not None
        assert "orders" in sample
        assert "total" in sample

    def test_script_sample_imports(self, tmp_path):
        p = tmp_path / "stats.py"
        p.write_text(
            '#!/usr/bin/env python3\n"""汇总脚本"""\nimport csv\nfrom collections import Counter\n\ndef main():\n    pass\n',
            encoding="utf-8",
        )
        sm = _make()
        sample = sm._build_sample(p)
        assert sample is not None
        assert "import csv" in sample
        assert "from collections import Counter" in sample

    def test_doc_sample_truncated(self, tmp_path):
        p = tmp_path / "report.md"
        p.write_text("# 标题\n" + "正文内容" * 500, encoding="utf-8")
        sm = _make()
        sample = sm._build_sample(p)
        assert sample is not None
        assert len(sample) <= 2100

    def test_binary_returns_none(self, tmp_path):
        p = tmp_path / "img.png"
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
        sm = _make()
        assert sm._build_sample(p) is None


class TestPrompt:
    def test_prompt_contains_schema_and_requirements(self, tmp_path):
        p = _write_csv(tmp_path)
        sm = _make()
        messages = sm._build_messages(p, "订单号,用户ID\nDD1,u1\n")
        assert messages[0]["role"] == "system"
        assert "本地文件资产管理助手" in messages[0]["content"]
        user = messages[1]["content"]
        assert str(p) in user
        assert "订单号,用户ID" in user
        assert '"summary"' in user and '"tags"' in user and '"category"' in user
        assert '"readable_name"' in user and '"source_hint"' in user
        assert "只输出 JSON" in user
        assert "不要泛词" in user


# ---------------------------------------------------------------------------
# 解析容错
# ---------------------------------------------------------------------------


class TestParse:
    def _summary(self, data: dict, tmp_path: Path, category: str = "data"):
        sm = _make()
        return sm._parse_response(data, _write_csv(tmp_path), category)

    def test_ok(self, tmp_path):
        r = self._summary(
            {
                "summary": "订单清洗后明细，含金额与类目",
                "tags": ["订单量", "GMV", "数据质量"],
                "category": "csv",
                "readable_name": "订单清洗后明细",
                "source_hint": "data/order_raw.csv",
            },
            tmp_path,
        )
        assert r.engine == "llm"
        assert r.summary == "订单清洗后明细，含金额与类目"
        assert r.tags == ["订单量", "GMV", "数据质量"]
        assert r.category == "data"          # csv → data 映射
        assert r.readable_name == "订单清洗后明细"
        assert r.detail == "data/order_raw.csv"  # source_hint → detail

    def test_category_mapping(self, tmp_path):
        assert self._summary({"summary": "x", "tags": [], "category": "xlsx"}, tmp_path).category == "data"
        assert self._summary({"summary": "x", "tags": [], "category": "script"}, tmp_path).category == "script"
        assert self._summary({"summary": "x", "tags": [], "category": "junk"}, tmp_path).category == "data"

    def test_readable_name_date_stripped(self, tmp_path):
        r = self._summary({"summary": "x", "tags": [], "readable_name": "2026-08-01_订单清洗"}, tmp_path)
        assert r.readable_name == "订单清洗"

    def test_readable_name_invalid_chars(self, tmp_path):
        r = self._summary({"summary": "x", "tags": [], "readable_name": "订单/清洗:结果*"}, tmp_path)
        assert r.readable_name == "订单_清洗_结果"

    def test_tags_dedup_and_cap(self, tmp_path):
        r = self._summary({"summary": "x", "tags": ["a", "a", "b"] * 10}, tmp_path)
        assert r.tags == ["a", "b"]

    def test_empty_summary_raises(self, tmp_path):
        sm = _make()
        with pytest.raises(ValueError):
            sm._parse_response({"summary": "  ", "tags": []}, _write_csv(tmp_path), "data")


# ---------------------------------------------------------------------------
# summarize：mock 成功 / 失败降级
# ---------------------------------------------------------------------------


class TestSummarizeMock:
    def test_success(self, tmp_path):
        def handler(request):
            body = json.loads(request.content)
            assert body["model"] == "test-model"
            return _ok_json(
                {
                    "summary": "订单清洗后明细，含金额与类目",
                    "tags": ["订单量", "GMV", "数据质量"],
                    "category": "csv",
                    "readable_name": "订单清洗后明细",
                    "source_hint": "data/order_raw.csv",
                }
            )

        sm = _make(handler=handler)
        r = sm.summarize(_write_csv(tmp_path))
        assert r is not None
        assert r.engine == "llm"
        assert "订单" in r.summary
        assert "订单量" in r.tags
        assert r.category == "data"

    def test_fence_and_extra_text(self, tmp_path):
        def handler(request):
            content = (
                "好的，分析如下：\n```json\n"
                + json.dumps(
                    {"summary": "订单数据", "tags": ["订单量"], "category": "csv", "readable_name": "订单", "source_hint": ""},
                    ensure_ascii=False,
                )
                + "\n```\n希望能帮到你"
            )
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

        sm = _make(handler=handler)
        r = sm.summarize(_write_csv(tmp_path))
        assert r is not None and r.engine == "llm"
        assert r.summary == "订单数据"

    def test_garbage_degrades_to_none(self, tmp_path):
        def handler(request):
            return httpx.Response(200, json={"choices": [{"message": {"content": "对不起，我无法理解这个问题。"}}]})

        sm = _make(handler=handler)
        assert sm.summarize(_write_csv(tmp_path)) is None

    def test_http_500_degrades_to_none(self, tmp_path):
        def handler(request):
            return httpx.Response(500, text="boom")

        sm = _make(handler=handler)
        assert sm.summarize(_write_csv(tmp_path)) is None

    def test_unavailable_returns_none_without_call(self, tmp_path):
        calls = []

        def handler(request):
            calls.append(request)
            return _ok_json({"summary": "x", "tags": []})

        sm = _make(
            cfg=LLMConfig(base_url="https://x/v1", api_key="sk-test", model="m", enabled=False),
            handler=handler,
        )
        assert sm.summarize(_write_csv(tmp_path)) is None
        assert calls == []


# ---------------------------------------------------------------------------
# 真实调用（用户 key；未配置/网络失败 → skip）
# ---------------------------------------------------------------------------


def _real_cfg() -> LLMConfig:
    from ledger.config import Config

    return Config.load().llm


@pytest.fixture()
def real_llm(tmp_path):
    cfg = _real_cfg()
    if not cfg.available():
        pytest.skip("LLM 未启用或未配置完整（LEDGER_HOME=fixtures/ledger_home 时自动启用）")
    sm = LLMSummarizer(cfg)
    return sm


def test_real_csv_summarize(tmp_path, real_llm):
    """真实调用：CSV → engine='llm'、summary 中文、tags 非泛词。"""
    p = _write_csv(tmp_path)
    r = real_llm.summarize(p)
    if r is None:
        pytest.skip("LLM 调用失败（网络/服务不可用）")
    assert r.engine == "llm"
    assert r.summary, "summary 为空"
    assert any("\u4e00" <= ch <= "\u9fff" for ch in r.summary), "summary 应为中文"
    assert r.tags, "tags 为空"
    assert any(t not in GENERIC_TAGS for t in r.tags), f"tags 全为泛词：{r.tags}"
    print(f"[real csv] summary={r.summary!r} tags={r.tags} readable={r.readable_name!r} src={r.detail!r}")


def test_real_xlsx_summarize(tmp_path, real_llm):
    """真实调用：XLSX（fixtures 真实产出）→ engine='llm'、tags 非泛词。"""
    src = Path(__file__).resolve().parents[1] / ".." / "fixtures" / "workspaces" / "workdir_a" / "output_v3.xlsx"
    if not src.exists():
        pytest.skip("fixtures xlsx 不存在")
    r = real_llm.summarize(src)
    if r is None:
        pytest.skip("LLM 调用失败（网络/服务不可用）")
    assert r.engine == "llm"
    assert r.summary
    assert any("\u4e00" <= ch <= "\u9fff" for ch in r.summary)
    if r.tags:
        assert any(t not in GENERIC_TAGS for t in r.tags), f"tags 全为泛词：{r.tags}"
    print(f"[real xlsx] summary={r.summary!r} tags={r.tags} readable={r.readable_name!r}")
