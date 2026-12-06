"""SSE 短时票据（无状态，多实例安全）。

为什么：`/api/events?token=<JWT>` 会把长期令牌写进代理/nginx 日志（ADR-016）。
方案：浏览器先用 JWT 换 30s 一次性票据，SSE 连接只带票据；
票据为 HMAC 签名（secret_key），无状态、跨实例可验证，到期作废。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
import uuid

from app.core.config import get_settings

TICKET_TTL_S = 30


class TicketError(RuntimeError):
    pass


def issue_realtime_ticket(user_id: uuid.UUID, ttl_s: int = TICKET_TTL_S) -> str:
    settings = get_settings()
    exp = int(time.time()) + ttl_s
    payload = f"{user_id}:{exp}".encode()
    sig = hmac.new(settings.secret_key.encode(), payload, hashlib.sha256).hexdigest()
    raw = f"{user_id}:{exp}:{sig}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def verify_realtime_ticket(ticket: str) -> uuid.UUID:
    settings = get_settings()
    try:
        raw = base64.urlsafe_b64decode(ticket + "=" * (-len(ticket) % 4))
        user_id, exp_s, sig = raw.decode().split(":")
    except Exception as e:  # noqa: BLE001
        raise TicketError("票据格式错误") from e
    if int(exp_s) < int(time.time()):
        raise TicketError("票据已过期")
    expected = hmac.new(
        settings.secret_key.encode(), f"{user_id}:{exp_s}".encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise TicketError("票据签名错误")
    return uuid.UUID(user_id)
