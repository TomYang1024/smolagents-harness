"""通过 smolagents 请求一轮模型决策，将工具提案留给 Harness 检查。"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import requests
from smolagents import ToolCallingAgent
from smolagents.memory import ActionStep
from smolagents.models import ChatMessage, MessageRole, Model, get_tool_json_schema
from smolagents.monitoring import LogLevel, Timing
from smolagents.tools import BaseTool
from smolagents.utils import AgentGenerationError


class ModelError(Exception):
    """可安全记录的模型错误，仅携带错误码，不包含网关响应正文和凭据。"""

    def __init__(self, code: str):
        """使用稳定的错误码初始化异常，供主循环记录停止原因。"""
        self.code = code
        super().__init__(code)


@dataclass
class _Declaration(BaseTool):
    """仅向模型声明工具的名称、用途和输入结构，不持有执行函数。"""

    name: str
    description: str
    inputs: dict

    def __call__(self, *args: Any, **kwargs: Any) -> None:
        """拒绝直接执行声明对象，所有工具调用都需要通过 Gate。"""
        raise ModelError("GATE_REQUIRED")


def _tools() -> list[_Declaration]:
    """构建模型可见的工具定义，包含完成申请所需的引用格式和测试冲突说明。"""
    string = {"type": "string"}
    references = {
        "type": "array",
        "nullable": True,
        "description": "Required for understanding. Cite each claim by path and line or symbol.",
        "items": {
            "type": "object",
            "properties": {
                "path": string,
                "line": {"type": "integer", "minimum": 1},
                "symbol": string,
            },
            "required": ["path"],
            "anyOf": [{"required": ["line"]}, {"required": ["symbol"]}],
        },
    }
    return [
        _Declaration("list_files", "List allowed workspace files.", {}),
        _Declaration("read_file", "Read a repository-relative path.", {"path": string}),
        _Declaration(
            "write_file",
            "Propose replacement source text for approval.",
            {"path": string, "content": string},
        ),
        _Declaration("run_test", "Run a configured test by name.", {"name": string}),
        _Declaration(
            "final_answer",
            "Submit an answer for verification.",
            {
                "answer": string,
                "references": references,
                "test_issue": {
                    "type": "string",
                    "nullable": True,
                    "description": "Describe contradictory test requirements for human review. Omit otherwise.",
                },
            },
        ),
    ]


def _assistant(value: dict) -> dict:
    """校验并整理模型返回的 assistant 消息，格式错误时抛出 ModelError。

    保留工具调用顺序、原调用 ID 和未解析的参数字符串，便于 Gate 分别校验。
    多轮协议需要的推理字段只进入会话历史，不应写入日志或追踪。
    """
    if not isinstance(value, dict) or value.get("role", "assistant") != "assistant":
        raise ModelError("GATEWAY_RESPONSE")
    content = value.get("content")
    message = {"role": "assistant", "content": content}
    if content is not None and not isinstance(content, str):
        raise ModelError("GATEWAY_RESPONSE")
    if value.get("reasoning_content") is not None:
        if not isinstance(value["reasoning_content"], str):
            raise ModelError("GATEWAY_RESPONSE")
        message["reasoning_content"] = value["reasoning_content"]
    calls = value.get("tool_calls")
    if calls is not None and not isinstance(calls, list):
        raise ModelError("GATEWAY_RESPONSE")
    if not calls and not content:
        raise ModelError("GATEWAY_RESPONSE")
    if calls:
        normalized = []
        for call in calls:
            if not isinstance(call, dict) or call.get("type", "function") != "function":
                raise ModelError("GATEWAY_RESPONSE")
            fn = call.get("function")
            if not isinstance(fn, dict) or not all(
                isinstance(v, str) for v in (call.get("id"), fn.get("name"), fn.get("arguments"))
            ):
                raise ModelError("GATEWAY_RESPONSE")
            normalized.append(
                {
                    "id": call["id"],
                    "type": "function",
                    "function": {"name": fn["name"], "arguments": fn["arguments"]},
                }
            )
        message["tool_calls"] = normalized
    return message


def _count(value: Any) -> int | None:
    """仅接受非负整数用量。布尔值、负数和缺失值都返回 None。"""
    return value if type(value) is int and value >= 0 else None


def _usage(raw: Any, metadata: dict[str, Any]) -> int | None:
    """将网关分项用量写入 metadata，返回本次请求的总 Token 数。

    优先使用 total_tokens。仅当输入和输出都已知时才可相加兜底。
    缓存命中和推理已包含在输入和输出内，不能再次计入。
    """
    if not isinstance(raw, dict):
        return None
    inputs = _count(raw.get("prompt_tokens"))
    outputs = _count(raw.get("completion_tokens"))
    total = _count(raw.get("total_tokens"))
    if total is None and inputs is not None and outputs is not None:
        total = inputs + outputs
    prompt_details = raw.get("prompt_tokens_details")
    completion_details = raw.get("completion_tokens_details")
    metadata.update(
        input_tokens=inputs,
        output_tokens=outputs,
        cached_input_tokens=_count(prompt_details.get("cached_tokens"))
        if isinstance(prompt_details, dict)
        else None,
        reasoning_tokens=_count(completion_details.get("reasoning_tokens"))
        if isinstance(completion_details, dict)
        else None,
    )
    return total


def _gateway(
    *,
    model: str,
    messages: list[dict],
    tools: list,
    request_id: str,
    run_id: str,
    timeout: float,
    trace_headers: dict[str, str],
    metadata: dict,
) -> tuple[dict, int | None]:
    """向配置的 Provider Gateway 发送一次非流式请求，返回消息和可选的用量。

    request_id 唯一标识本次请求，run_id 用于跨轮次关联。只转发 W3C 追踪头，
    禁止跟随重定向。timeout 是请求超时秒数。metadata 接收状态码和用量等诊断字段。
    配置、响应标识或结束原因异常时抛出 ModelError。网络异常由 decide 统一转换。
    """
    origin = os.getenv("HARNESS_GATEWAY_URL", "http://127.0.0.1:28080").rstrip("/")
    token = os.getenv("HARNESS_GATEWAY_TOKEN", "").strip()
    try:
        url = urlsplit(origin)
        valid = (
            url.scheme in {"https", "http"}
            and url.hostname
            and url.username is None
            and not (url.path or url.query or url.fragment)
        )
    except ValueError:
        valid = False
    if not valid or not token or not model.strip() or timeout <= 0:
        raise ModelError("GATEWAY_CONFIG")
    headers = {
        "X-Request-ID": request_id,
        "X-Session-Id": run_id,
        "Authorization": f"Bearer {token}",
        **{
            key: value
            for key, value in trace_headers.items()
            if key in ("traceparent", "tracestate")
        },
    }
    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "tools": [get_tool_json_schema(tool) for tool in tools],
        "stream": False,
    }
    with requests.Session() as session:
        session.trust_env = False
        response = session.post(
            origin + "/v1/chat/completions",
            json=body,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
    metadata["http_status"] = response.status_code
    if response.status_code != 200:
        raise ModelError(f"GATEWAY_HTTP_{response.status_code}")
    # 兼容路由和中间件都回写请求 ID 的网关版本，每个值都必须与本次请求一致。
    echoes = response.headers.get("X-Request-ID", "").split(",")
    if any(value.strip() != request_id for value in echoes):
        raise ModelError("GATEWAY_REQUEST_ID")
    data = response.json()
    tokens = _usage(data.get("usage"), metadata)
    metadata["reported_total"] = tokens
    choice = data["choices"][0]
    for key, value in (
        ("model", data.get("model")),
        ("finish_reason", choice.get("finish_reason")),
    ):
        if isinstance(value, str):
            metadata[key] = value
    if choice.get("finish_reason") not in (None, "tool_calls", "stop"):
        raise ModelError("GATEWAY_INCOMPLETE")
    return choice["message"], tokens


class _TurnModel(Model):
    """将单轮响应函数适配为 smolagents 的模型接口。"""

    def __init__(self, name: str, respond: Callable):
        """按模型名初始化父类，并保存本轮使用的响应函数。"""
        super().__init__(model_id=name)
        self.respond = respond

    def generate(self, messages, *, tools_to_call_from, **kwargs):
        """调用响应函数并生成 ChatMessage，另存原始参数供 Gate 检查。"""
        value = self.respond([m.raw for m in messages], tools_to_call_from)
        message = _assistant(value)
        # smolagents 会修改解析后的工具参数，Gate 仍需看到网关返回的原始字符串。
        return ChatMessage.from_dict(message.copy(), raw=message)

    def parse_tool_calls(self, message: ChatMessage) -> ChatMessage:
        """原样返回纯文本提案，避免把回答正文解析成可执行工具指令。"""
        return message


class _DecisionAgent(ToolCallingAgent):
    """沿用 ToolCallingAgent 的单步决策流程，在工具分派前截获原始消息。"""

    def __init__(self, model: Model, history: list[dict]):
        """装配只含声明的工具集，使用已恢复的对话历史初始化 Agent。"""
        self.history = history
        super().__init__(model=model, tools=_tools(), verbosity_level=LogLevel.OFF)
        self.proposal: dict | None = None

    def initialize_system_prompt(self) -> str:
        """读取历史中的首条系统提示。没有系统消息时返回空字符串。"""
        return next((m["content"] for m in self.history if m["role"] == "system"), "")

    def write_memory_to_messages(self, summary_mode: bool = False) -> list[ChatMessage]:
        """将检查点中的消息转换为 Agent 输入，保留原消息和工具调用标识。"""
        return [
            ChatMessage(
                role=MessageRole.TOOL_RESPONSE if m["role"] == "tool" else MessageRole(m["role"]),
                content=m.get("content"),
                raw=m,
            )
            for m in self.history
        ]

    def process_tool_calls(self, chat_message: ChatMessage, memory_step: ActionStep) -> Iterator:
        """捕获模型提案并返回空迭代器，使上游调度循环不会执行工具。"""
        self.proposal = chat_message.raw
        return iter(())

    def execute_tool_call(self, tool_name: str, arguments: dict | str) -> None:
        """拒绝绕开 Harness 的直接调用，即使工具名称已注册也不例外。"""
        raise ModelError("GATE_REQUIRED")


def decide(
    history: list[dict],
    *,
    model: str,
    request_id: str,
    run_id: str,
    timeout: float,
    trace_headers: dict[str, str],
    fake: dict | None = None,
    metadata: dict | None = None,
) -> tuple[dict, int | None]:
    """请求一次模型决策，返回原始 assistant 消息和已知的总 Token 数。

    history 包含已完成的工具结果。fake 非空时使用传入的离线回复，真实请求只走网关。
    可传入 metadata 收集状态码、模型名和用量。缺失总用量时返回 None。
    生成失败会转换成 ModelError，不自动重试，也不会在这里执行工具。
    """
    tokens = None

    def respond(messages: list[dict], tools: list) -> dict:
        """选择本轮离线回复或网关请求。真实请求的用量留给外层 decide 返回。"""
        nonlocal tokens
        if fake is not None:
            return fake
        message, tokens = _gateway(
            model=model,
            messages=messages,
            tools=tools,
            run_id=run_id,
            request_id=request_id,
            timeout=timeout,
            trace_headers=trace_headers,
            metadata=metadata if metadata is not None else {},
        )
        return message

    agent = _DecisionAgent(_TurnModel(model, respond), history)
    try:
        agent.step(ActionStep(step_number=1, timing=Timing(start_time=time.time())))
    except AgentGenerationError as exc:
        if isinstance(exc.__cause__, requests.Timeout):
            raise ModelError("GATEWAY_TIMEOUT") from None
        if isinstance(exc.__cause__, requests.ConnectionError):
            raise ModelError("GATEWAY_CONNECTION") from None
        if isinstance(exc.__cause__, ModelError):
            raise exc.__cause__ from None
        raise ModelError("GATEWAY_RESPONSE") from None
    if agent.proposal is None:
        raise ModelError("GATEWAY_RESPONSE")
    return agent.proposal, tokens
