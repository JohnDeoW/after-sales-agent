"""工作流的预算配置、错误类型和轨迹摘要；不记录提示词、密钥或思维链。"""

import json
from dataclasses import dataclass

import httpx
import openai
from langchain_core.exceptions import ModelTimeoutError

try:
    import httpx2
except ImportError:  # pragma: no cover
    httpx2 = None


def _http_errors(name: str) -> tuple[type[BaseException], ...]:
    # openai 3.x / langchain-openai 底层使用 httpx2，与 httpx 的异常基类互不继承，需同时纳入。
    return tuple(getattr(mod, name) for mod in (httpx, httpx2) if mod is not None and hasattr(mod, name))


WRAPPER_ERRORS = (openai.APIError, *_http_errors("HTTPError"))
TIMEOUT_ERRORS = (openai.APITimeoutError, TimeoutError, ModelTimeoutError, *_http_errors("TimeoutException"))
DECODING_ERRORS = (json.JSONDecodeError, UnicodeDecodeError, *_http_errors("DecodingError"))
TRANSPORT_ERRORS = (openai.APIConnectionError, *_http_errors("TransportError"))
# 只把 Responses / 流式解析最内层抛出帧的裸 ValueError 归为上游故障，避免吞掉本地 bind_tools 或流内其他异常。
UPSTREAM_VALUE_ERROR_FRAMES = (
    ("langchain_openai.", frozenset({
        "_construct_lc_result_from_responses_api",
        "_convert_responses_chunk_to_generation_chunk",
    })),
    ("langchain_core.language_models.chat_models", frozenset({
        "generate_from_stream",
        "agenerate_from_stream",
    })),
)


class ModelCallFailed(RuntimeError):
    """模型调用失败；detail 只含分类、状态码、请求编号和耗时，不含密钥、提示词或用户原文。"""

    def __init__(self, detail: dict):
        super().__init__(detail["category"])
        self.detail = detail


class RetryableModelError(ModelCallFailed):
    """连接失败或上游 5xx；交给 Runnable.with_retry 重试一次。"""


def _cause_chain(exc: BaseException):
    seen = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        if current.__cause__ is not None:
            current = current.__cause__
        elif current.__suppress_context__:
            current = None
        else:
            current = current.__context__


def _is_upstream_value_error(exc: BaseException) -> bool:
    if type(exc) is not ValueError or exc.__traceback__ is None:
        return False
    tb = exc.__traceback__
    while tb.tb_next is not None:
        tb = tb.tb_next
    module = tb.tb_frame.f_globals.get("__name__", "")
    name = tb.tb_frame.f_code.co_name
    return any(module.startswith(prefix) and name in frames for prefix, frames in UPSTREAM_VALUE_ERROR_FRAMES)


def classify_model_error(exc) -> dict | None:
    """区分超时、连接失败、限流和上游错误；其余异常不属于模型服务故障，原样抛出。"""
    # 仅在异常本身是 SDK/HTTP 包装异常时沿因果链解包，避免把 except TimeoutError/JSONDecodeError 块内的本地 bug 误判为模型故障。
    chain = list(_cause_chain(exc)) if isinstance(exc, WRAPPER_ERRORS) else [exc]
    if any(isinstance(item, TIMEOUT_ERRORS) for item in chain):
        category = "timeout"
    elif isinstance(exc, openai.RateLimitError):
        category = "rate_limit"
    elif isinstance(exc, openai.APIStatusError):
        category = "upstream_error"
    elif any(isinstance(item, DECODING_ERRORS) for item in chain):
        # OpenAI SDK 会把响应解压失败（如 httpx2 gzip DecodingError）包装成 APIConnectionError；先于断连判定，不按断连重试。
        category = "upstream_error"
    elif isinstance(exc, TRANSPORT_ERRORS):
        category = "connection"
    elif isinstance(exc, openai.APIError) or _is_upstream_value_error(exc):
        category = "upstream_error"
    else:
        return None
    return {"category": category, "error_class": type(exc).__name__,
            "http_status": getattr(exc, "status_code", None), "request_id": getattr(exc, "request_id", None)}


class WorkflowStopped(RuntimeError):
    def __init__(self, message: str, status_code: int = 429):
        super().__init__(message)
        self.status_code = status_code


class ReadQueryUnavailable(RuntimeError):
    """只读工具的两次临时失败，不包含底层异常文本。"""


class WriteOutcomeUnknown(RuntimeError):
    def __init__(self, name, args):
        super().__init__("写入结果待核对，不自动重复执行。")
        self.name, self.args_summary = name, args


@dataclass(frozen=True)
class Limits:
    # max_steps 作为 LangGraph recursion_limit；含等待节点在内的最长路径约 12 步。
    max_steps: int = 16
    max_model_calls: int = 3  # 识别 + 政策解释；政策首次无依据时另有一次改写重查
    max_tool_calls: int = 4
    turn_seconds: float = 255
    max_clarification_rounds: int = 3


TRACE_ARGS = ("order_id", "item_id", "request_id", "case_id", "ticket_id", "proposal_id",
              "confirmation_id", "version", "sku", "ordered_on", "reason_kind")


def summary(value) -> dict:
    if hasattr(value, "goto") and hasattr(value, "resume"):  # 节点返回的 langgraph Command
        value = {**(value.update or {}), "next": value.goto}
    if isinstance(value, list):
        return {"count": len(value)}
    if not isinstance(value, dict):
        return {"intent": value.intent} if hasattr(value, "intent") else {}
    if "result" in value and isinstance(value["result"], dict):
        return summary(value["result"])
    if "update" in value and value["update"] is not None:
        return summary(value["update"])
    # 不保存完整订单、用户原话、业务原因或模型原始响应。
    result = {key: value[key] for key in ("status", "intent", "missing_fields", "reused", "next", "tool_name") if key in value}
    for key in ("proposal", "return_request"):
        if value.get(key):
            result[key] = {k: value[key][k] for k in ("id", "version", "status") if k in value[key]}
    if value.get("assessment"):
        result["rule_code"] = value["assessment"]["code"]
    if value.get("order"):
        result["order_id"] = value["order"]["id"]
    if value.get("policies"):
        result["policy_refs"] = [p["chunk_id"] for p in value["policies"]]
    evidence = value.get("citations") or (value.get("assessment") or {}).get("policy_evidence")
    if evidence:
        result["citations"] = [{k: p[k] for k in ("chunk_id", "clause_id", "version", "title", "body") if k in p} for p in evidence]
    if value.get("ticket"):
        result["ticket"] = {k: value["ticket"][k] for k in ("id", "status", "category") if k in value["ticket"]}
    for key in ("interrupt", "resumed", "pending", "selected_tools", "retrieval"):
        if value.get(key):
            result[key] = value[key]
    return result
