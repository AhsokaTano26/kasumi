"""Translate terminal provider states without forwarding partial output or raw errors."""

import logging

from kasumi.runtime import ModelError

log = logging.getLogger(__name__)
_REASONS = {
    "max_output_tokens": ("输出上限", "这次碰到模型的输出上限了，没能写完。可以让我先讲重点。"),
    "content_filter": ("内容过滤", "这次回答被模型服务的内容过滤器拦下了。"),
    "cancelled": ("服务取消", "模型服务取消了这次回答，请稍后再试。"),
    "failed": ("服务错误", "模型服务生成失败了，请稍后再试。"),
    "rate_limit_exceeded": ("服务限流", "模型服务暂时限流了，等一会儿再问我吧。"),
    "context_length_exceeded": (
        "上下文过长",
        "这次上下文太长了。可以用 /a new 开个新会话，或把资料分段发给我。",
    ),
    "incomplete": ("未完整返回", "这次没有收到完整回答，请稍后再试。"),
}


def response_field(obj, key: str):
    # The SDK leaves the nested response as a dict for some terminal events.
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _count(value: object) -> int | str:
    return value if type(value) is int and 0 <= value < 10**10 else "-"


def stopped(reason: str, limit: int, usage=None) -> ModelError:
    """Only fixed categories and numeric counts belong in logs and /a jobs."""
    if reason == "length":
        reason = "max_output_tokens"
    if not isinstance(reason, str) or reason not in _REASONS:
        reason = "incomplete"
    label, message = _REASONS[reason]
    field = (
        "output_tokens"
        if response_field(usage, "output_tokens") is not None
        else "completion_tokens"
    )
    details = response_field(usage, field + "_details")
    log.warning(
        "模型提前结束 reason=%s limit=%d output_tokens=%s reasoning_tokens=%s",
        reason,
        limit,
        _count(response_field(usage, field)),
        _count(response_field(details, "reasoning_tokens")),
    )
    return ModelError(message, stop_reason=label)


def response_stopped(response, limit: int, *, status: str) -> ModelError:
    # A stream's terminal event is authoritative even if the nested response
    # has no status. Only "incomplete" carries an incomplete_details reason.
    reason = "incomplete"
    if status == "incomplete":
        details = response_field(response, "incomplete_details")
        value = response_field(details, "reason")
        if value in ("max_output_tokens", "content_filter"):
            reason = value
    elif status == "failed":
        code = response_field(response_field(response, "error"), "code")
        reason = code if code in ("rate_limit_exceeded", "context_length_exceeded") else "failed"
    elif status == "cancelled":
        reason = "cancelled"
    return stopped(reason, limit, response_field(response, "usage"))
