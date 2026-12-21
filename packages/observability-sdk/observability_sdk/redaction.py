"""用于日志、Span 属性和错误信息的密钥 / 个人信息清除与截断。"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

# 凭证类：任何日志模式下都会清除
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), "[REDACTED_KEY]"),
    # 智谱 API Key 格式为 "<32 位十六进制>.<字母数字>"
    (re.compile(r"\b[0-9a-f]{32}\.[A-Za-z0-9]{10,}\b"), "[REDACTED_KEY]"),
    (
        re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|secret|password)\b(\s*[:=]\s*)\S+"),
        r"\1\2[REDACTED]",
    ),
    (
        re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
        "[REDACTED_JWT]",
    ),
]

# 个人信息类：在 ``redacted`` 模式下清除
_PII_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), "[EMAIL]"),
    (re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), "[ID_NUMBER]"),  # 身份证号
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "[PHONE]"),  # 手机号
    (re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)"), "[CARD_NUMBER]"),
]

# 需要整体遮蔽的敏感字段名（不区分大小写）
SENSITIVE_KEYS = frozenset(
    {
        "authorization",
        "api_key",
        "apikey",
        "x-api-key",
        "password",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "cookie",
        "set-cookie",
    }
)


def scrub_secrets(text: str) -> str:
    """将可识别的凭据模式替换为占位符，保留其余文本。"""
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def scrub_pii(text: str) -> str:
    """遮蔽常见邮箱、证件号、手机号和卡号模式。"""
    for pattern, repl in _PII_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def truncate(text: str, max_chars: int) -> str:
    """保留前 max_chars 个字符，超出时另附被截去的字符数。"""
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}...[truncated {len(text) - max_chars} chars]"


def sanitize_text(text: str, *, max_chars: int, pii: bool = True) -> str:
    """清除密钥（始终）、个人信息（可选），最后截断。"""
    text = scrub_secrets(text)
    if pii:
        text = scrub_pii(text)
    return truncate(text, max_chars)


def redact_mapping(data: Mapping[str, Any], extra_keys: Iterable[str] = ()) -> dict[str, Any]:
    """返回 ``data`` 的浅拷贝，其中敏感字段的值被遮蔽。"""
    keys = SENSITIVE_KEYS | {k.lower() for k in extra_keys}
    return {k: ("[REDACTED]" if k.lower() in keys else v) for k, v in data.items()}


class RedactionPolicy:
    """将元数据复制为可输出的脱敏结构。

    规则只能识别已知的字段和模式。调用方仍须先筛选字段，避免传入完整业务正文。
    """

    _embedded = re.compile(
        r"""(?i)(?:bearer\s+[^\s"'{}]+|(?:api[_-]?key|password|secret|token)["']?"""
        r"""\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^,\s}]+))"""
    )

    _restricted = SENSITIVE_KEYS | {
        "prompt",
        "input",
        "output",
        "stdout",
        "stderr",
        "arguments",
        "messages",
        "content",
        "reasoning_content",
        "source_code",
        "diff",
        "body",
        "exception",
        "error_message",
        "headers",
        "raw",
        "payload",
        "args",
        "traceback",
        "raw_output",
        "raw_input",
        "raw_args",
        "request_body",
        "response_body",
        "tool_result",
        "tool_output",
        "private_key",
        "credentials",
        "env",
        "stack",
        "reasoning",
    }

    def __init__(self, *, extra_keys: Iterable[str] = (), max_chars: int = 512) -> None:
        """将 extra_keys 加入敏感字段集合，max_chars 限制每个字符串的预览长度。"""
        self._keys = {key.lower().replace("-", "_") for key in (*self._restricted, *extra_keys)}
        self._max_chars = max_chars

    def sanitize(self, fields: Mapping[str, object]) -> dict[str, object]:
        """递归脱敏后返回新字典，原事件和嵌套字段保持不变。"""
        return {k: self._value(k, v, 0) for k, v in fields.items()}

    def _value(self, key: str, value: object, depth: int) -> object:
        """先按字段名过滤，再处理文本、嵌套容器和标量。

        仅结构化标识字段中的 UUID4 保持原样。超过十层的嵌套会截断，
        不支持的对象直接遮蔽，避免调用其字符串方法泄漏内容。
        """
        if depth > 10:
            return "[TRUNCATED]"
        name = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", key).lower().replace("-", "_")
        if name in self._keys or name.endswith(("_key", "_token", "_password", "_secret")):
            return "[REDACTED]"
        if isinstance(value, str):
            # Generated UUID4 identifiers can contain card-length digit runs.
            # Scope the exception to structured correlation fields, never free text.
            if name in {"run_id", "action_id", "request_id"} and re.fullmatch(
                r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}", value
            ):
                return value
            return sanitize_text(self._embedded.sub("[REDACTED]", value), max_chars=self._max_chars)
        if isinstance(value, Mapping):
            return {k: self._value(k, v, depth + 1) for k, v in value.items() if isinstance(k, str)}
        if isinstance(value, (tuple, list)):
            return [self._value("", v, depth + 1) for v in value]
        if value is None or isinstance(value, (int, float, bool)):
            return value
        return "[REDACTED]"
