"""Short-lived, single-use SSE tickets bound to the issuing login session."""

from __future__ import annotations

import secrets
import time
import uuid
from typing import NamedTuple

import jwt
from redis.exceptions import RedisError

from app.core.config import get_settings
from app.core.rate_limit import redis_client

TICKET_TTL_S = 30
_used_nonces: dict[str, int] = {}


class TicketError(RuntimeError):
    pass


class Ticket(NamedTuple):
    user_id: uuid.UUID
    session_id: uuid.UUID
    nonce: str


def issue_realtime_ticket(
    user_id: uuid.UUID, session_id: uuid.UUID, ttl_s: int = TICKET_TTL_S
) -> str:
    return jwt.encode(
        {
            "aud": "realtime",
            "sub": str(user_id),
            "sid": str(session_id),
            "exp": int(time.time()) + ttl_s,
            "jti": secrets.token_hex(16),
        },
        get_settings().secret_key,
        algorithm="HS256",
    )


def verify_realtime_ticket(ticket: str) -> Ticket:
    try:
        data = jwt.decode(
            ticket,
            get_settings().secret_key,
            algorithms=["HS256"],
            audience="realtime",
            options={"require": ["sub", "sid", "exp", "jti"]},
        )
        claims = Ticket(uuid.UUID(data["sub"]), uuid.UUID(data["sid"]), data["jti"])
    except jwt.ExpiredSignatureError as e:
        raise TicketError("票据已过期") from e
    except (jwt.PyJWTError, ValueError, TypeError, AttributeError) as e:
        raise TicketError("无效票据") from e
    now = int(time.time())
    if len(_used_nonces) >= 10_000:
        for key in [k for k, t in _used_nonces.items() if t <= now]:
            del _used_nonces[key]
    if claims.nonce in _used_nonces:
        raise TicketError("票据已使用")
    _used_nonces[claims.nonce] = int(data["exp"])
    return claims


async def consume_shared_ticket(claims: Ticket) -> None:
    if get_settings().login_rate_limit_redis:
        try:
            used = await redis_client().set(
                f"rcs:sse:{claims.nonce}", "used", ex=TICKET_TTL_S, nx=True
            )
        except (RedisError, ValueError, OSError) as e:
            raise TicketError("无法核验一次性票据") from e
        if not used:
            raise TicketError("票据已使用")
