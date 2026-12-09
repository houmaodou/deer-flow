"""WeChat push tool - deliver a short notification through a deployment webhook.

Operator-controlled only: the webhook URL comes from the tool config
(``webhook_url``) or the ``WECHAT_NOTIFY_URL`` environment variable. Models can
send text, never change the destination.
"""

import logging
from urllib.parse import parse_qs, urlparse

import httpx
from langchain.tools import tool

from deerflow.config import get_app_config

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10.0
MAX_CONTENT_CHARS = 2000
WECOM_PREFIXES = ("qyapi.weixin.qq.com", "qyapi.weixin.qq.com.cn")
SCTAPI_SUFFIX = ".ftqq.com"


class WeChatNotifyError(RuntimeError):
    """Raised when a notification was requested but could not be delivered."""


def _resolve_endpoint() -> tuple[str, str]:
    """Return (url, source). Empty url means the deployment did not configure it."""
    config = get_app_config().get_tool_config("notify_wechat")
    extra = config.model_extra if config is not None else {}
    if not isinstance(extra, dict):
        extra = {}
    url = extra.get("webhook_url") or ""
    if not isinstance(url, str):
        url = ""
    url = url.strip()
    if url:
        return url, "config"
    import os

    url = (os.environ.get("WECHAT_NOTIFY_URL") or "").strip()
    return url, ("env" if url else "unset")


def _build_payload(url: str, content: str) -> tuple[str, dict, dict]:
    """Return (final_url, query_params, body) for the endpoint family."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in WECOM_PREFIXES:
        return url, {}, {"msgtype": "text", "text": {"content": content}}
    if host.endswith(SCTAPI_SUFFIX):
        key = ""
        query = parse_qs(parsed.query)
        if "key" in query and query["key"]:
            key = query["key"][0]
        if not key:
            key = parsed.path.strip("/").split("/")[0]
        if key.endswith(".send"):
            key = key[: -len(".send")]
        if not key:
            raise WeChatNotifyError("ServerChan URL missing a SendKey")
        final = f"https://{host}/{key}.send"
        return final, {}, {"title": "DeerFlow", "desp": content}
    return url, {}, {"text": content}


@tool("notify_wechat", parse_docstring=True)
def notify_wechat_tool(content: str) -> str:
    """Push a short plain-text notification to the operator's WeChat.

    Use this only when a human must act outside the browser (for example a
    workflow reached an approval checkpoint). Delivery is deployment-configured;
    this tool cannot choose or read the destination address.

    Args:
        content: Notification body, at most 2000 characters. Include the concrete
            action the operator must take and any run identifier.
    """
    raw = str(content or "")
    text = "\n".join(line.rstrip() for line in raw.strip().splitlines())
    text = "\n".join(line for line in text.splitlines() if line.strip())
    if not text:
        return "Notification skipped: empty content."
    if len(text) > MAX_CONTENT_CHARS:
        text = text[:MAX_CONTENT_CHARS] + "..."
    url, source = _resolve_endpoint()
    if not url:
        return "Notification not sent: no WeChat webhook configured. Set tools.notify_wechat.webhook_url or WECHAT_NOTIFY_URL."
    try:
        final_url, params, body = _build_payload(url, text)
    except WeChatNotifyError as exc:
        return f"Notification not sent: {exc}"
    try:
        response = httpx.post(final_url, params=params, json=body, timeout=TIMEOUT_SECONDS)
    except httpx.HTTPError as exc:
        logger.warning("WeChat notify transport failure (%s, source=%s)", type(exc).__name__, source)
        return f"Notification not sent: transport failure ({type(exc).__name__})."
    if response.status_code >= 400:
        return f"Notification not sent: endpoint returned HTTP {response.status_code}."
    answer = ""
    try:
        parsed = response.json()
        if isinstance(parsed, dict):
            answer = str(parsed.get("errmsg") or parsed.get("message") or parsed.get("code") or "")
    except (ValueError, TypeError):
        answer = ""
    detail = f" {answer}" if answer and answer not in ("0", "OK") else ""
    return f"Notification accepted by the endpoint (HTTP {response.status_code}){detail}."
