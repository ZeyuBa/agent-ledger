"""会话解析包：解析（parsing）/ 意图提取（intent）/ 注入清洗（cleaning）三域拆分。

对外 API 与旧 `ledger.session_parser` 单模块**完全一致**（re-export shim）：
下游（session_store / discover / link_sessions / clustering）与测试的
`from ledger.session_parser import X` 零改动。

- parsing.py：多形态解析（SessionRecord / _extract_line / parse_*）
- intent.py：意图提取（extract_intent / extract_session_intent / corpus_noise_words）
- cleaning.py：注入清洗（_clean_injected_prompt / _strip_xml_blocks）
"""
from .parsing import (
    SessionRecord,
    _LineInfo,
    _collect_tool_file,
    _decode_grok_cwd,
    _extract_line,
    _parse_history_file,
    _parse_json_metadata_file,
    _parse_jsonl_file,
    _to_iso,
    parse_agent_tool,
    parse_all_tools,
    parse_session_history,
)
from .intent import (
    _ASCII_TOKEN_RE,
    _CJK_RE,
    _DATE_RE,
    _EVAL_NOISE_EN,
    _PROTECTED_EN,
    _STOPWORDS,
    _STOPWORDS_EN,
    _STOPWORDS_ZH,
    _STOPWORDS_ZH_SINGLE,
    _USERNAME_RE,
    _document_frequency,
    _is_noise_token,
    _is_static_noise,
    _tokenize,
    clean_intent_string,
    corpus_noise_words,
    extract_intent,
    extract_session_intent,
)
from .cleaning import (
    _INJECT_HEADERS,
    _INJECT_PREFIXES,
    _INJECT_UNWRAP_TAGS,
    _SKILL_LINK_RE,
    _XML_OPEN_TAG_RE,
    _clean_injected_prompt,
    _strip_xml_blocks,
)

__all__ = [
    # 解析域（parsing）
    "SessionRecord",
    "_LineInfo",
    "_collect_tool_file",
    "_extract_line",
    "_decode_grok_cwd",
    "_parse_jsonl_file",
    "_parse_json_metadata_file",
    "_parse_history_file",
    "parse_session_history",
    "parse_agent_tool",
    "parse_all_tools",
    "_to_iso",
    # 意图域（intent）
    "_STOPWORDS",
    "_STOPWORDS_ZH",
    "_STOPWORDS_EN",
    "_STOPWORDS_ZH_SINGLE",
    "_EVAL_NOISE_EN",
    "_PROTECTED_EN",
    "_USERNAME_RE",
    "_DATE_RE",
    "_CJK_RE",
    "_ASCII_TOKEN_RE",
    "_is_static_noise",
    "_is_noise_token",
    "clean_intent_string",
    "_document_frequency",
    "corpus_noise_words",
    "_tokenize",
    "extract_intent",
    "extract_session_intent",
    # 清洗域（cleaning）
    "_INJECT_PREFIXES",
    "_INJECT_HEADERS",
    "_XML_OPEN_TAG_RE",
    "_SKILL_LINK_RE",
    "_INJECT_UNWRAP_TAGS",
    "_strip_xml_blocks",
    "_clean_injected_prompt",
]
