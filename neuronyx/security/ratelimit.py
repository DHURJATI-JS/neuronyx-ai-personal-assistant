"""Redis fixed-window rate limiter."""

from __future__ import annotations

import time
from dataclasses import dataclass

from ..redisx import get_redis, key


@dataclass(slots=True)
class RateResult:
    allowed: bool
    remaining: int
    reset_in: int


async def hit(bucket: str, limit: int, window_s: int) -> RateResult:
    now = int(time.time())
    window = now // window_s
    name = key("rl", bucket, window)
    redis = get_redis()
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incr(name)
        pipe.expire(name, window_s + 1)
        count, _ = await pipe.execute()
    reset_in = window_s - (now % window_s)
    return RateResult(allowed=int(count) <= limit, remaining=max(0, limit - int(count)), reset_in=reset_in)


async def peek(bucket: str, window_s: int) -> int:
    now = int(time.time())
    raw = await get_redis().get(key("rl", bucket, now // window_s))
    return int(raw or 0)
