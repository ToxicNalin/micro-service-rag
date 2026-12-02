"""Fixed-window rate limits in Redis: per IP for login/register (Step 5.2), per user for chat (Step 5.5)."""

import logging
import time

from fastapi import Depends, HTTPException, Request, status
from redis.asyncio import Redis
from redis.exceptions import RedisError

from common.security import Principal, get_principal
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


async def _check(request: Request, key_prefix: str, limit: int) -> tuple[bool, int]:
    """hit() on the app's Redis. If Redis is down the limiter fails closed: 503, never unlimited access."""
    try:
        return await hit(request.app.state.redis, key_prefix, limit)
    except (RedisError, OSError) as exc:
        log.warning("rate limiter unavailable", extra={"error": type(exc).__name__})
        raise UpstreamError("redis") from exc


def _too_many(detail: str, retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=detail,
        headers={"Retry-After": str(retry_after)},
    )


async def user_rate_limit(request: Request, principal: Principal = Depends(get_principal)) -> Principal:
    """Dependency for chat and ask: at most `rate_limit_per_minute` requests per user; else 429."""
    allowed, retry_after = await _check(
        request, f"rl:user:{principal.user_id}", get_settings().rate_limit_per_minute
    )
    if not allowed:
        log.warning("user rate limit hit", extra={"user_id": principal.user_id})
        raise _too_many("too many requests, try again in a moment", retry_after)
    return principal


async def login_rate_limit(request: Request) -> None:
    """Dependency for login and register: at most `login_rate_limit_per_minute` attempts per IP; else 429."""
    ip = client_ip(request)
    allowed, retry_after = await _check(request, f"rl:login:{ip}", get_settings().login_rate_limit_per_minute)
    if not allowed:
        log.warning("login rate limit hit", extra={"client_ip": ip})
        raise _too_many("too many attempts, try again later", retry_after)
