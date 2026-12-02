"""Fixed-window rate limits in Redis: per IP for login/register (Step 5.2), per user for chat (Step 5.5)."""

import logging
import time

from fastapi import HTTPException, Request, status
from redis.asyncio import Redis
from redis.exceptions import RedisError

from gateway_service.clients import UpstreamError
from gateway_service.config import get_settings

log = logging.getLogger(__name__)


def _now() -> float:
    """The current time (a function, so tests can pin the window)."""
    return time.time()


async def hit(redis: Redis, key_prefix: str, limit: int, window_s: int = 60) -> tuple[bool, int]:
    """Count one request in the current window: INCR `{prefix}:{window}`, with a TTL set on the first hit.

    Returns (allowed, seconds until the window resets). INCR and EXPIRE NX run in one transaction,
    so a key can never be left without a TTL.
    """
    now = _now()
    key = f"{key_prefix}:{int(now // window_s)}"
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incr(key)
        pipe.expire(key, window_s, nx=True)
        count, _ = await pipe.execute()
    retry_after = max(1, window_s - int(now % window_s))
    return int(count) <= limit, retry_after


def client_ip(request: Request) -> str:
    """The caller's IP: the socket peer. The gateway is the edge, so it never trusts X-Forwarded-For."""
    return request.client.host if request.client else "unknown"


async def login_rate_limit(request: Request) -> None:
    """Dependency for login and register: at most `login_rate_limit_per_minute` attempts per IP; else 429."""
    ip = client_ip(request)
    try:
        allowed, retry_after = await hit(
            request.app.state.redis, f"rl:login:{ip}", get_settings().login_rate_limit_per_minute
        )
    except (RedisError, OSError) as exc:  # fail closed: no brute-force protection, no login
        log.warning("rate limiter unavailable", extra={"error": type(exc).__name__})
        raise UpstreamError("redis") from exc
    if not allowed:
        log.warning("login rate limit hit", extra={"client_ip": ip})
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="too many attempts, try again later",
            headers={"Retry-After": str(retry_after)},
        )
