import asyncio
from collections import Counter

from redis.asyncio import Redis

from switchyard.config import Team
from switchyard.errors import GatewayError
from switchyard.limits import Limiter

ONE_ANSWER = 0.000018  # 10 input tokens at $1 and 4 output tokens at $2, per million


async def test_parallel_requests_cannot_pass_the_rate_limit(make_rig):
    rig = await make_rig({"smart": ["groq:ok"]}, team={"requests_per_minute": 1, "burst": 5})
    replies = await asyncio.gather(*(rig.chat() for _ in range(40)))
    assert Counter(r.status_code for r in replies) == {200: 5, 429: 35}
    assert rig.fake.calls["ok"] == 5
    refused = next(r for r in replies if r.status_code == 429)
    assert 1 <= int(refused.headers["retry-after"]) <= 60


async def test_the_bucket_refills(make_rig):
    rig = await make_rig({"smart": ["groq:ok"]}, team={"requests_per_minute": 300, "burst": 1})
    assert (await rig.chat()).status_code == 200
    assert (await rig.chat()).status_code == 429
    await asyncio.sleep(0.25)
    assert (await rig.chat()).status_code == 200


async def test_parallel_requests_cannot_pass_the_budget(make_rig):
    # Each request can cost up to about $0.0025, so four fit at the same time.
    rig = await make_rig({"smart": ["groq:ok-50ms"]}, team={"monthly_budget_usd": 0.01})
    replies = await asyncio.gather(*(rig.chat(max_tokens=1000) for _ in range(40)))
    codes = Counter(r.status_code for r in replies)
    assert codes == {200: 4, 402: 36}
    assert rig.fake.calls["ok-50ms"] == 4


async def test_a_team_pays_what_it_used_not_what_it_reserved(make_rig):
    rig = await make_rig({"smart": ["groq:ok"]})
    for _ in range(3):
        await rig.chat(max_tokens=1000)
    await asyncio.sleep(0.05)
    assert await rig.spent() == round(3 * ONE_ANSWER, 6)
    assert await rig.redis.keys("*:held:*") == []


async def test_failed_requests_are_free(make_rig):
    rig = await make_rig({"smart": ["groq:status-500"]})
    assert (await rig.chat()).status_code == 503
    await asyncio.sleep(0.05)
    assert await rig.spent() == 0
    assert await rig.redis.keys("*:held:*") == []


async def test_missing_token_counts_are_estimated(make_rig):
    rig = await make_rig({"smart": ["groq:no-usage"]})
    await rig.chat()
    await asyncio.sleep(0.05)
    assert 0 < await rig.spent() < 0.0001


async def test_teams_do_not_share_limits(make_rig):
    rig = await make_rig({"smart": ["groq:ok"]}, team={"requests_per_minute": 1, "burst": 1})
    await rig.chat()
    assert (await rig.chat()).status_code == 429
    other = await rig.chat(headers={"Authorization": "Bearer sy_other"})
    assert other.status_code == 200


async def test_a_lost_reservation_expires(make_rig):
    rig = await make_rig({"smart": ["groq:ok"]})
    redis: Redis = rig.redis
    team = Team(name="crash", requests_per_minute=600, burst=10, monthly_budget_usd=1e-6)
    limiter = Limiter(redis, lifetime=0.1)
    await limiter.admit(team, 1000)
    try:
        await limiter.admit(team, 1)
        raise AssertionError("the budget should be used up")
    except GatewayError as error:
        assert error.status == 402
    await asyncio.sleep(0.15)
    await limiter.admit(team, 1000)


async def test_without_redis_nothing_is_spent(make_rig):
    rig = await make_rig({"smart": ["groq:ok"]})
    broken = Redis.from_url("redis://127.0.0.1:1")
    rig.app.state.gateway.limiter = Limiter(broken, 1)
    reply = await rig.chat()
    assert reply.status_code == 503
    assert reply.json()["error"]["code"] == "limits_unavailable"
    assert rig.fake.calls["ok"] == 0
