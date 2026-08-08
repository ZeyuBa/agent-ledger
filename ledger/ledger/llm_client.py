"""LLM 客户端抽象：OpenAI 兼容 /chat/completions，供摘要、前端测试连接、CLI 多处复用（E01）。

E01 目标（P1 演进第一步，把"仅留接口"的 LLM 能力做成真实可用、前端可配置的基础设施）：
- `LLMConfig`：可序列化/可打码的配置对象；前端可编辑、回显时 api_key 打码（`sk-***`）。
- `LLMClient`：真实调用 OpenAI 兼容 API（`POST {base_url}/chat/completions`，
  `Authorization: Bearer <api_key>`）；任何失败抛 `LLMError`，调用方（UI/扫描）捕获后降级，绝不崩溃。
- `httpx` 为软依赖：未安装时 `available()=False`、`chat()` 抛 `LLMError` 提示安装，系统仍可用。

降级纪律（裁剪文档 §6-8 / §3 #1 #11）：LLM 未配置/失败 → 调用方降级规则引擎 / 展示"未配置/连接失败"，
不向用户界面抛错。api_key 安全：绝不打印到日志、不写 git、API 回显走 `masked()` 打码。
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from typing import Any

try:  # httpx 为软依赖：未安装时系统仍可用（规则引擎路径不依赖 LLM）
    import httpx
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore[assignment]


class LLMError(Exception):
    """LLM 调用错误（未安装/未配置/网络/鉴权/超时/响应解析）。调用方应捕获并降级。"""


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def as_int(value: Any, default: int) -> int:
    """宽容 int 解析：失败回默认值。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def as_float(value: Any, default: float) -> float:
    """宽容 float 解析：失败回默认值。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def as_bool(value: Any, default: bool = False) -> bool:
    """宽容 bool 解析：支持 bool / "true"|"1"|"yes"|"on" 等字符串。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "是", "启用")
    return default


def mask_key(api_key: str) -> str:
    """api_key 打码：`sk-***` + 末 4 位；空 key 返回空串。绝不回显完整 key。"""
    key = (api_key or "").strip()
    if not key:
        return ""
    if len(key) <= 8:
        return "sk-***"
    return f"{key[:3]}***{key[-4:]}"


def parse_json_content(text: str) -> dict:
    """容错解析 LLM 返回的 JSON 对象：剥离 ```json 围栏、截取首个平衡的 { }。

    失败抛 LLMError（调用方降级，不崩溃）。
    """
    content = (text or "").strip()
    if not content:
        raise LLMError("LLM 返回内容为空")
    # 1) 剥离 ```json ... ``` 围栏
    fence = re.search(r"```(?:json)?\s*(.*?)```", content, re.DOTALL)
    if fence:
        content = fence.group(1).strip()
    # 2) 截取首个 { ... }（跳过字符串内的花括号）
    start = content.find("{")
    if start == -1:
        raise LLMError("LLM 返回内容不含 JSON 对象")
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(content)):
        ch = content[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                candidate = content[start : i + 1]
                try:
                    obj = json.loads(candidate)
                except json.JSONDecodeError as e:
                    raise LLMError(f"JSON 解析失败：{e}")
                if not isinstance(obj, dict):
                    raise LLMError("LLM 返回的 JSON 不是对象")
                return obj
    raise LLMError("JSON 输出不完整（未找到闭合的 {}）")


# ---------------------------------------------------------------------------
# LLMConfig
# ---------------------------------------------------------------------------

@dataclass
class LLMConfig:
    """LLM 配置（E01 启用真实字段）。

    说明：
    - `enabled` 为用户开关；`is_complete()` 只看关键字段（base_url/api_key/model）是否齐全；
      `available()` = 启用 且 配置完整。
    - `masked()` 供前端回显（api_key 打码）；`to_dict()/from_dict()` 供 config.json 序列化。
    """

    provider: str = "openai-compatible"   # openai-compatible | siliconflow | ollama | ...
    base_url: str = ""                    # 如 https://api.siliconflow.cn/v1（空 = 未配置）
    api_key: str = ""
    model: str = ""
    enabled: bool = False
    timeout: float = 60.0
    temperature: float = 0.2

    def is_complete(self) -> bool:
        """关键字段是否齐全（base_url/api_key/model 均非空）。"""
        return bool(
            self.base_url.strip()
            and self.api_key.strip()
            and self.model.strip()
        )

    def available(self) -> bool:
        """是否可用：启用 且 关键字段齐全。"""
        return self.enabled and self.is_complete()

    def masked(self) -> dict[str, Any]:
        """非敏感视图（api_key 打码），供前端回显。"""
        return {
            "provider": self.provider,
            "base_url": self.base_url,
            "model": self.model,
            "enabled": self.enabled,
            "timeout": self.timeout,
            "temperature": self.temperature,
            "api_key": mask_key(self.api_key),
        }

    def to_dict(self) -> dict[str, Any]:
        """序列化为 dict（写入 config.json）。"""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "LLMConfig":
        """从 dict 构造（宽容解析，缺失/非法字段回默认值）。"""
        data = data or {}
        return cls(
            provider=str(data.get("provider", "openai-compatible") or "openai-compatible"),
            base_url=str(data.get("base_url", "") or ""),
            api_key=str(data.get("api_key", "") or ""),
            model=str(data.get("model", "") or ""),
            enabled=as_bool(data.get("enabled", False)),
            timeout=as_float(data.get("timeout", 60.0), 60.0),
            temperature=as_float(data.get("temperature", 0.2), 0.2),
        )


# ---------------------------------------------------------------------------
# LLMClient
# ---------------------------------------------------------------------------

class LLMClient:
    """OpenAI 兼容 LLM 客户端：`chat()` / `chat_json()` / `ping()`。

    - `chat(messages)`：返回文本内容；失败抛 `LLMError`（调用方捕获后降级）。
    - `chat_json(messages, schema_hint=None)`：要求 JSON 输出，容错解析后返回 dict。
    - `ping()`：测试连接，返回 `{ok, reply, error}`，**绝不抛异常**（前端"测试连接"专用）。
    """

    def __init__(self, config: LLMConfig | None = None, transport: Any = None) -> None:
        self.config = config or LLMConfig()
        self._transport = transport  # httpx.MockTransport 等（测试注入）
        self._client: Any = None

    # -- 内部 ---------------------------------------------------------------

    def _get_client(self) -> Any:
        if httpx is None:
            raise LLMError("httpx 未安装：无法调用 LLM API（pip install httpx）")
        if self._client is None:
            self._client = httpx.Client(transport=self._transport, timeout=self.config.timeout)
        return self._client

    def _endpoint(self) -> str:
        return self.config.base_url.rstrip("/") + "/chat/completions"

    def _post(self, payload: dict) -> Any:
        """POST /chat/completions；网络/鉴权/超时/HTTP 错误统一抛 LLMError。"""
        if httpx is None:
            raise LLMError("httpx 未安装：无法调用 LLM API（pip install httpx）")
        if not self.config.base_url.strip():
            raise LLMError("LLM 未配置 base_url")
        if not self.config.api_key.strip():
            raise LLMError("LLM 未配置 api_key")
        if not self.config.model.strip():
            raise LLMError("LLM 未配置 model")
        url = self._endpoint()
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }
        try:
            resp = self._get_client().post(url, headers=headers, json=payload)
        except LLMError:
            raise
        except httpx.TimeoutException:
            raise LLMError(f"请求超时（>{self.config.timeout:.0f}s）：{self.config.base_url}")
        except httpx.RequestError as e:
            raise LLMError(f"网络错误：{e}")
        except httpx.HTTPError as e:
            raise LLMError(f"HTTP 错误：{e}")
        if resp.status_code in (401, 403):
            raise LLMError("鉴权失败（HTTP 401/403）：请检查 API Key 是否正确")
        if resp.status_code >= 400:
            snippet = resp.text[:300].replace("\n", " ")
            raise LLMError(f"HTTP {resp.status_code}：{snippet}")
        return resp

    # -- 公开 API -----------------------------------------------------------

    def available(self) -> bool:
        """是否可用：httpx 已安装 且 配置启用且完整。"""
        return httpx is not None and self.config.available()

    def chat(self, messages: list[dict]) -> str:
        """发送对话消息，返回模型回复文本。失败抛 LLMError。"""
        payload = {
            "model": self.config.model,
            "messages": messages,
            "temperature": self.config.temperature,
        }
        resp = self._post(payload)
        try:
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError, ValueError) as e:
            raise LLMError(f"响应格式异常：{e}")
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        return json.dumps(content, ensure_ascii=False)

    def chat_json(self, messages: list[dict], schema_hint: str | None = None) -> dict:
        """要求 JSON 输出并容错解析（剥离围栏/截取首个 {}）。失败抛 LLMError。

        `schema_hint` 预留：可附加到系统提示中描述期望的 JSON 结构。
        """
        if schema_hint:
            messages = [
                {
                    "role": "system",
                    "content": "请只输出 JSON 对象，不要输出任何其他文字。" + (
                        f"期望结构：{schema_hint}" if schema_hint else ""
                    ),
                },
                *messages,
            ]
        content = self.chat(messages)
        return parse_json_content(content)

    def ping(self, prompt: str = "ping，请回复 pong") -> dict[str, Any]:
        """测试连接：返回 {ok, reply, error}，绝不抛异常（前端"测试连接"接口用）。"""
        try:
            reply = self.chat([{"role": "user", "content": prompt}])
        except LLMError as e:
            return {"ok": False, "reply": None, "error": str(e)}
        return {"ok": True, "reply": reply, "error": None}
