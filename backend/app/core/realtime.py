"""SSE 短时票据（无状态，多实例安全）。

为什么：`/api/events?token=<JWT>` 会把长期令牌写进代理/nginx 日志（ADR-016）。
方案：浏览器先用 JWT 换 30s 一次性票据，SSE 连接只带票据；
票据为 HMAC 签名（secret_key），无状态、跨实例可验证，到期作废。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
import uuid

from app.core.config import get_settings

TICKET_TTL_S = 30

# 已用票据的 nonce → 过期时间（进程内；多实例的安全边界远由 30s TTL 兜底）
_used_nonces: dict[str, int] = {}


class TicketError(RuntimeError):
    pass


def issue_realtime_ticket(user_id: uuid.UUID, ttl_s: int = TICKET_TTL_S) -> str:
    settings = get_settings()
    exp = int(time.time()) + ttl_s
    nonce = secrets.token_hex(8)
    payload = f"{user_id}:{exp}:{nonce}".encode()
    sig = hmac.new(settings.secret_key.encode(), payload, hashlib.sha256).hexdigest()
    raw = f"{user_id}:{exp}:{nonce}:{sig}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def verify_realtime_ticket(ticket: str) -> uuid.UUID:
    settings = get_settings()
    try:
        raw = base64.urlsafe_b64decode(ticket + "=" * (-len(ticket) % 4))
        user_id, exp_s, nonce, sig = raw.decode().split(":")
    except Exception as e:  # noqa: BLE001
        raise TicketError("票据格式错误") from e
    if int(exp_s) < int(time.time()):
        raise TicketError("票据已过期")
    expected = hmac.new(
        settings.secret_key.encode(), f"{user_id}:{exp_s}:{nonce}".encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise TicketError("票据签名错误")
    now = int(time.time())
    # 一次性：用过即作废；顺带清理已过期 nonce
    if len(_used_nonces) > 10000:
        for key in [k for k, t in _used_nonces.items() if t < now]:
            _used_nonces.pop(key, None)
    if nonce in _used_nonces:
        raise TicketError("票据已使用")
    _used_nonces[nonce] = int(exp_s)
    return uuid.UUID(user_id)
