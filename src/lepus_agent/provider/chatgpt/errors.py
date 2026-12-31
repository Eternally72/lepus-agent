"""Translate API failures without exposing a response body or credentials."""

from lepus_agent.provider.base import (
    ProviderError,
    SubscriptionLimitExceeded,
    TransientProviderError,
)

USAGE_URL = "https://chatgpt.com/settings/usage"


def plan_error(code: str | None, status: int | None = None) -> ProviderError:
    if code in (
        "subscription_sharing_usage_limit_exceeded",
        "subscription_sharing_workplace_individual_usage_limit_exceeded",
    ):
        return SubscriptionLimitExceeded(
            f"ChatGPT 套餐或应用额度已达上限，请查看 {USAGE_URL}。未切换到 API。"
        )
    if code == "subscription_sharing_user_not_eligible":
        return ProviderError("当前账户或工作区不支持在 Lepus 中使用 ChatGPT 套餐")
    if code == "subscription_sharing_unsupported_capability":
        return ProviderError("ChatGPT 套餐不支持这次请求的能力，使用 /model 检查模型")
    if code == "subscription_sharing_usage_unavailable":
        return TransientProviderError("暂时无法查询 ChatGPT 额度，请稍后重试")
    if status == 401 or code == "subscription_sharing_invalid_user":
        return ProviderError("ChatGPT 授权无效，请通过 /login 重新登录")
    if status == 403 or code in (
        "chatpass_v2_scope_not_authorized",
        "chatpass_v2_invalid_authorization_context",
    ):
        return ProviderError("ChatGPT 套餐权限受限，请检查账户、工作区或服务地区")
    error = (
        TransientProviderError
        if status in (408, 429, 500, 502, 503, 504)
        else ProviderError
    )
    return error("ChatGPT 请求失败" + (f"（HTTP {status}）" if status else ""))
