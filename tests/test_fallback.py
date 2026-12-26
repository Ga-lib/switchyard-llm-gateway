import asyncio

import pytest

ANSWER = "Trains switch tracks."


async def test_the_first_provider_answers(make_rig):
    rig = await make_rig({"smart": ["groq:ok", "gemini:ok"]})
    reply = await rig.chat()
    assert reply.status_code == 200
    assert reply.json()["choices"][0]["message"]["content"] == ANSWER
    assert reply.headers["x-switchyard-provider"] == "groq"
    assert reply.headers["x-switchyard-attempts"] == "groq=ok"


@pytest.mark.parametrize(
    ("failure", "outcome"),
    [
        ("status-500", "http_500"),
        ("status-503", "http_503"),
        ("status-429", "http_429"),
        ("status-401", "http_401"),
        ("status-404", "http_404"),
        ("status-413", "http_413"),
        ("quota", "http_429"),
        ("hang", "timeout"),
        ("garbage", "bad_response"),
        ("empty", "bad_response"),
    ],
)
async def test_a_failure_moves_on_to_the_next_provider(make_rig, failure, outcome):
    rig = await make_rig({"smart": [f"groq:{failure}", "gemini:ok"]})
    reply = await rig.chat()
    assert reply.status_code == 200
    assert reply.headers["x-switchyard-attempts"] == f"groq={outcome}, gemini=ok"


async def test_an_unreachable_provider_moves_on(make_rig):
    rig = await make_rig({"smart": ["groq:ok", "gemini:ok"]})
    adapter = rig.app.state.gateway.router._adapters["groq"]
    adapter.config.base_url = "http://127.0.0.1:1"
    reply = await rig.chat()
    assert reply.headers["x-switchyard-attempts"] == "groq=connection, gemini=ok"


async def test_a_bad_request_is_not_repeated_elsewhere(make_rig):
    rig = await make_rig({"smart": ["groq:status-400", "gemini:ok"]})
    reply = await rig.chat()
    assert reply.status_code == 400
    assert reply.json()["error"]["message"] == "fake 400"
    assert rig.fake.calls["ok"] == 0
    assert rig.breaker("groq/status-400").state == "closed"


async def test_when_everything_fails_the_caller_learns_why(make_rig):
    rig = await make_rig({"smart": ["groq:status-500", "gemini:garbage"]})
    reply = await rig.chat()
    assert reply.status_code == 503
    assert int(reply.headers["retry-after"]) >= 1
    assert reply.json()["error"]["attempts"] == [
        {"provider": "groq", "outcome": "http_500"},
        {"provider": "gemini", "outcome": "bad_response"},
    ]


async def test_all_attempts_together_have_a_deadline(make_rig):
    timeouts = {"attempt": 0.4, "idle": 1, "total": 0.6}
    rig = await make_rig(
        {"smart": ["groq:hang", "gemini:hang", "groq:hang", "gemini:hang"]}, timeouts=timeouts
    )
    started = asyncio.get_running_loop().time()
    reply = await rig.chat()
    assert reply.status_code == 503
    assert asyncio.get_running_loop().time() - started < 1.0


async def test_a_failing_provider_is_skipped_and_then_tested_again(make_rig):
    rig = await make_rig(
        {"smart": ["groq:primary", "gemini:ok"]}, breaker={"failures": 2, "cooldown": 0.3}
    )
    rig.fake.override["primary"] = "status-503"
    for _ in range(4):
        assert (await rig.chat()).status_code == 200
    assert rig.fake.calls["primary"] == 2  # the last two went straight to gemini
    assert (await rig.chat()).headers["x-switchyard-attempts"] == "groq=circuit_open, gemini=ok"

    rig.fake.override["primary"] = "ok"
    await asyncio.sleep(0.35)
    assert (await rig.chat()).headers["x-switchyard-provider"] == "groq"
    assert rig.breaker("groq/primary").state == "closed"


async def test_a_used_up_quota_opens_the_circuit_for_as_long_as_asked(make_rig):
    rig = await make_rig({"smart": ["groq:quota", "gemini:ok"]})
    await rig.chat()
    assert rig.breaker("groq/quota").state == "open"
    assert 590 < rig.breaker("groq/quota").retry_in <= 600


async def test_break_header_simulates_an_outage_for_one_request(make_rig):
    rig = await make_rig({"smart": ["groq:ok", "gemini:ok"]}, team={"allow_break": True})
    reply = await rig.chat(headers={"X-Switchyard-Break": "groq"})
    assert reply.headers["x-switchyard-attempts"] == "groq=simulated_outage, gemini=ok"
    assert (await rig.chat()).headers["x-switchyard-provider"] == "groq"


async def test_break_header_needs_permission(make_rig):
    rig = await make_rig({"smart": ["groq:ok"]})
    assert (await rig.chat(headers={"X-Switchyard-Break": "groq"})).status_code == 403
