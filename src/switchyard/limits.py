"""Rate limits and budgets, decided inside Redis so that parallel requests cannot race.

A request reserves the most it could cost before it runs and pays the real cost after.
Reservations expire, so a crashed gateway cannot hold a team's money for ever.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from redis.asyncio import Redis

from .config import Team
from .errors import GatewayError

# KEYS: bucket, spent, reservations
# ARGV: requests per minute, burst, cost to reserve, budget, reservation id, lifetime in ms
_ADMIT = """
local clock = redis.call('TIME')
local now = clock[1] * 1000 + math.floor(clock[2] / 1000)
local per_ms = tonumber(ARGV[1]) / 60000
local burst = tonumber(ARGV[2])

local bucket = redis.call('HMGET', KEYS[1], 'tokens', 'at')
local tokens = burst
if bucket[1] then
  tokens = math.min(burst, tonumber(bucket[1]) + math.max(0, now - tonumber(bucket[2])) * per_ms)
end
if tokens < 1 then
  return {'rate', math.ceil((1 - tokens) / per_ms)}
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens - 1), 'at', string.format('%.0f', now))
redis.call('PEXPIRE', KEYS[1], math.ceil(burst / per_ms))

redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', now)
local held = 0
for _, entry in ipairs(redis.call('ZRANGE', KEYS[3], 0, -1)) do
  held = held + tonumber(string.match(entry, ':(%d+)$'))
end
local spent = tonumber(redis.call('GET', KEYS[2]) or '0')
if spent + held + tonumber(ARGV[3]) > tonumber(ARGV[4]) then
  return {'budget', math.floor(tokens - 1)}
end
redis.call('ZADD', KEYS[3], now + tonumber(ARGV[6]), ARGV[5] .. ':' .. ARGV[3])
redis.call('PEXPIRE', KEYS[3], tonumber(ARGV[6]))
return {'ok', math.floor(tokens - 1)}
"""

# KEYS: spent, reservations. ARGV: reservation, real cost, seconds to keep the total
_SETTLE = """
redis.call('ZREM', KEYS[2], ARGV[1])
local spent = redis.call('INCRBY', KEYS[1], ARGV[2])
redis.call('EXPIRE', KEYS[1], ARGV[3])
return spent
"""

_KEEP_TOTALS = 62 * 24 * 3600


@dataclass(frozen=True)
class Reservation:
    team: str
    month: str
    entry: str
    remaining_requests: int


class Limiter:
    def __init__(self, redis: Redis, lifetime: float) -> None:
        self._redis = redis
        self._lifetime_ms = int(lifetime * 1000)
        self._admit: Any = redis.register_script(_ADMIT)
        self._settle: Any = redis.register_script(_SETTLE)

    async def admit(self, team: Team, worst_cost: int) -> Reservation:
        """Take one request from the team's bucket and set aside its possible cost."""
        month = _month()
        request_id = uuid4().hex
        verdict, value = await self._admit(
            keys=[_key(team.name, "bucket"), *_money_keys(team.name, month)],
            args=[
                team.requests_per_minute,
                team.burst,
                worst_cost,
                team.budget_nano,
                request_id,
                self._lifetime_ms,
            ],
        )
        if verdict == "rate":
            raise GatewayError(
                429,
                "rate_limited",
                f"Team {team.name} may send {team.requests_per_minute:g} requests a minute.",
                headers={"Retry-After": str(-(-int(value) // 1000))},
            )
        if verdict == "budget":
            # Not 429: clients retry that by themselves, and waiting does not help here.
            raise GatewayError(
                402,
                "budget_exceeded",
                f"This request could go over team {team.name}'s monthly budget "
                f"of ${team.monthly_budget_usd:g}. A smaller max_tokens may still fit.",
            )
        return Reservation(team.name, month, f"{request_id}:{worst_cost}", int(value))

    async def settle(self, reservation: Reservation, cost: int) -> None:
        """Swap the reservation for the real cost, in the month the request began."""
        await self._settle(
            keys=_money_keys(reservation.team, reservation.month),
            args=[reservation.entry, cost, _KEEP_TOTALS],
        )

    async def spent(self, team: Team) -> int:
        return int(await self._redis.get(_money_keys(team.name, _month())[0]) or 0)


def _month() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


def _key(team: str, name: str) -> str:
    # The braces keep one team's keys together on a Redis cluster.
    return f"switchyard:{{{team}}}:{name}"


def _money_keys(team: str, month: str) -> list[str]:
    return [_key(team, f"spent:{month}"), _key(team, f"held:{month}")]
