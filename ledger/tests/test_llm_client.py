"""E01：LLMConfig 序列化/打码 + LLMClient 调用（httpx.MockTransport + 可选真实 ping）。

覆盖：
- LLMConfig：默认值、is_complete/available、to_dict/from_dict 往返、masked 打码（sk-***）
- parse_json_content：围栏剥离 / 前后缀 / 嵌套花括号 / 非法输入抛 LLMError
- LLMClient：mock 传输下 chat / chat_json / 401 / 500 / 超时 / 网络错误 / ping 绝不抛异常
- 真实 ping：用用户 key 调一次 SiliconFlow；未配置或网络失败 → pytest.skip
"""
from __future__ import annotations

import json

import httpx
import pytest

from ledger.llm_client import LLMConfig, LLMClient, LLMError, mask_key, parse_json_content

# ---------------------------------------------------------------------------
# LLMConfig
# ---------------------------------------------------------------------------


class TestLLMConfig:
    def test_defaults(self):
        cfg = LLMConfig()
        assert cfg.timeout == 60.0
        assert cfg.temperature == 0.2
        assert not cfg.enabled
        assert not cfg.is_complete()
        assert not cfg.available()

    def test_complete_and_available(self):
        cfg = LLMConfig(base_url="https://x/v1", api_key="sk-abc", model="m", enabled=True)
        assert cfg.is_complete()
        assert cfg.available()

    def test_available_requires_enabled(self):
        cfg = LLMConfig(base_url="https://x/v1", api_key="sk-abc", model="m", enabled=False)
        assert cfg.is_complete()
        assert not cfg.available()

    def test_roundtrip(self):
        cfg = LLMConfig(
            provider="siliconflow",
            base_url="https://api.siliconflow.cn/v1",
            api_key="sk-secret-123456",
            model="deepseek-ai/DeepSeek-V4-Flash",
            enabled=True,
            timeout=90.0,
            temperature=0.1,
        )
        data = cfg.to_dict()
        cfg2 = LLMConfig.from_dict(data)
        assert cfg2 == cfg

    def test_from_dict_tolerates_bad(self):
        cfg = LLMConfig.from_dict(
            {"enabled": "false", "timeout": "abc", "base_url": 123, "api_key": None}
        )
        assert not cfg.enabled          # "false" 解析为 False
        assert cfg.timeout == 60.0      # 非法数字回默认
        assert cfg.base_url == "123"    # 非 str 转 str
        assert cfg.api_key == ""

    def test_masked(self):
        key = "sk-pwmudjquzpenwagqzvkmfnusakstpwiymzhezofoiqoztkcx"
        cfg = LLMConfig(api_key=key)
        m = cfg.masked()
        assert m["api_key"].startswith("sk-")
        assert "***" in m["api_key"]
        assert m["api_key"] != key
        assert cfg.api_key == key       # 打码不影响原值

    def test_masked_empty(self):
        assert LLMConfig().masked()["api_key"] == ""

    def test_mask_key_short(self):
        assert mask_key("sk-ab") == "sk-***"


# ---------------------------------------------------------------------------
# parse_json_content
# ---------------------------------------------------------------------------


class TestParseJson:
    def test_plain(self):
        assert parse_json_content('{"a": 1}') == {"a": 1}

    def test_fence(self):
        text = '好的，结果如下：\n```json\n{"a": 1, "b": [1, 2]}\n```\n希望能帮到你'
        assert parse_json_content(text) == {"a": 1, "b": [1, 2]}

    def test_prefix_suffix(self):
        assert parse_json_content('前言 {"x": "y"} 后记') == {"x": "y"}

    def test_nested_braces_in_string(self):
        assert parse_json_content('{"msg": "含 } 花括号", "ok": true}') == {
            "msg": "含 } 花括号",
            "ok": True,
        }

    def test_no_json(self):
        with pytest.raises(LLMError):
            parse_json_content("没有 JSON")

    def test_unclosed(self):
        with pytest.raises(LLMError):
            parse_json_content('{"a": 1')

    def test_empty(self):
        with pytest.raises(LLMError):
            parse_json_content("  ")


# ---------------------------------------------------------------------------
# LLMClient（mock）
# ---------------------------------------------------------------------------


def _resp(content: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json={"choices": [{"message": {"content": content}}]})


class TestLLMClientMock:
    def _client(self, handler) -> LLMClient:
        cfg = LLMConfig(
            base_url="https://example.com/v1",
            api_key="sk-test",
            model="test-model",
            enabled=True,
            timeout=5.0,
        )
        return LLMClient(cfg, transport=httpx.MockTransport(handler))

    def test_chat(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["model"] == "test-model"
            assert request.headers["Authorization"] == "Bearer sk-test"
            return _resp("pong")

        client = self._client(handler)
        assert client.chat([{"role": "user", "content": "ping"}]) == "pong"

    def test_chat_json(self):
        def handler(request):
            return _resp('```json\n{"ok": true, "tags": ["a", "b"]}\n```')

        client = self._client(handler)
        assert client.chat_json([{"role": "user", "content": "x"}]) == {
            "ok": True,
            "tags": ["a", "b"],
        }

    def test_chat_json_with_schema_hint(self):
        def handler(request):
            body = json.loads(request.content)
            assert body["messages"][0]["role"] == "system"
            return _resp('{"ok": 1}')

        client = self._client(handler)
        assert client.chat_json([{"role": "user", "content": "x"}], schema_hint="{\"ok\": int}") == {
            "ok": 1,
        }

    def test_unauthorized(self):
        def handler(request):
            return httpx.Response(401, json={"error": {"message": "Invalid API key"}})

        client = self._client(handler)
        with pytest.raises(LLMError) as ei:
            client.chat([{"role": "user", "content": "hi"}])
        assert "401" in str(ei.value)

    def test_server_error(self):
        def handler(request):
            return httpx.Response(500, text="boom")

        client = self._client(handler)
        with pytest.raises(LLMError):
            client.chat([{"role": "user", "content": "hi"}])

    def test_timeout(self):
        def handler(request):
            raise httpx.ReadTimeout("timed out", request=request)

        client = self._client(handler)
        with pytest.raises(LLMError) as ei:
            client.chat([{"role": "user", "content": "hi"}])
        assert "超时" in str(ei.value)

    def test_network_error(self):
        def handler(request):
            raise httpx.ConnectError("connection refused", request=request)

        client = self._client(handler)
        with pytest.raises(LLMError):
            client.chat([{"role": "user", "content": "hi"}])

    def test_ping_never_raises(self):
        def handler(request):
            return _resp("pong")

        client = self._client(handler)
        result = client.ping()
        assert result["ok"] is True
        assert "pong" in result["reply"]

    def test_ping_failure_returns_error(self):
        def handler(request):
            return httpx.Response(401, json={})

        client = self._client(handler)
        result = client.ping()
        assert result["ok"] is False
        assert result["error"]

    def test_unconfigured_raises(self):
        client = LLMClient(LLMConfig())
        assert not client.available()
        with pytest.raises(LLMError):
            client.chat([{"role": "user", "content": "hi"}])

    def test_ping_unconfigured(self):
        result = LLMClient(LLMConfig()).ping()
        assert result["ok"] is False
        assert result["error"]


# ---------------------------------------------------------------------------
# 真实 ping（用户 key；未配置 / 网络失败 → skip）
# ---------------------------------------------------------------------------


def test_real_ping():
    """真实调用一次 OpenAI 兼容 API（SiliconFlow）。未配置或网络失败则 skip。"""
    from ledger.config import Config

    cfg = Config.load().llm
    if not cfg.is_complete():
        pytest.skip("LLM 未配置完整（可用 LEDGER_LLM_API_KEY 或配置文件提供）")
    client = LLMClient(cfg)
    result = client.ping("ping，请回复 pong")
    if not result["ok"]:
        pytest.skip(f"网络/服务不可用：{result['error']}")
    assert "pong" in (result["reply"] or "").lower()
