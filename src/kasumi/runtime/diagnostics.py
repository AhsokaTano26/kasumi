"""Render only fixed categories and numeric transport metadata, never exception text."""

import httpx
import openai

from kasumi.runtime import ModelError

_STATUS = {
    400: "请求参数错误",
    401: "鉴权失败",
    403: "权限不足",
    404: "资源不存在",
    408: "服务端请求超时",
    409: "请求冲突",
    413: "请求过大",
    422: "请求参数错误",
    429: "限流或额度不足",
    504: "网关超时",
}
_CODES = {
    "server_error": "服务端错误",
    "invalid_api_key": "鉴权失败",
    "insufficient_quota": "额度不足",
    "credit_balance_exhausted": "额度不足",
    "rate_limit_exceeded": "服务限流",
    "context_length_exceeded": "上下文过长",
    "model_not_found": "模型不可用",
    "content_filter": "内容过滤",
}
_TRANSPORT = {
    httpx.ConnectTimeout: "连接超时",
    httpx.ReadTimeout: "读取超时",
    httpx.WriteTimeout: "写入超时",
    httpx.PoolTimeout: "连接池等待超时",
    httpx.TimeoutException: "网络超时",
    httpx.ProxyError: "代理连接失败",
    httpx.ConnectError: "连接失败",
    httpx.ReadError: "读取失败",
    httpx.WriteError: "写入失败",
    httpx.RemoteProtocolError: "远端协议错误",
    httpx.HTTPError: "网络请求失败",
}


def failure_detail(error: BaseException) -> str:
    if isinstance(error, (openai.APIStatusError, httpx.HTTPStatusError)):
        status = error.response.status_code
        code = getattr(error, "code", None)
        if isinstance(code, str) and code in _CODES:
            return f"原因={_CODES[code]} HTTP={status} 错误码={code}"
        reason = _STATUS.get(status, "服务端错误" if 500 <= status < 600 else "HTTP 请求失败")
        return f"原因={reason} HTTP={status}"

    # The SDK wraps the original httpx exception. Its message can contain a URL or key.
    cause = error.__cause__ if isinstance(error, openai.APIConnectionError) else error
    for error_type, label in _TRANSPORT.items():
        if isinstance(cause, error_type):
            return f"原因={label}"
    if isinstance(error, (TimeoutError, openai.APITimeoutError)):
        return "原因=请求超时"
    if isinstance(error, openai.APIConnectionError):
        return "原因=连接失败"
    if isinstance(error, openai.LengthFinishReasonError):
        return "原因=输出上限"
    if isinstance(error, openai.ContentFilterFinishReasonError):
        return "原因=内容过滤"
    if isinstance(
        error, (openai.APIResponseValidationError, ValueError, TypeError, AttributeError)
    ):
        return "原因=响应格式异常"
    if isinstance(error, ModelError):
        # stop_reason is a local category from termination.stopped, never the SDK message.
        return f"原因={error.stop_reason or '模型未返回有效结果'}"
    if isinstance(error, openai.OpenAIError):
        return "原因=模型接口异常"
    return "原因=内部异常"
