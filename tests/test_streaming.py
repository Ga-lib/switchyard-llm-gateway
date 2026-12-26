import asyncio
import json

import pytest

ANSWER = "Trains switch tracks."


def events(text):
    return [line[6:] for line in text.splitlines() if line.startswith("data: ")]


def words(text):
    chunks = [json.loads(e) for e in events(text) if e != "[DONE]"]
    return "".join(
        choice["delta"].get("content") or "" for c in chunks for choice in c.get("choices", [])
    )


@pytest.mark.parametrize("route", ["groq:ok", "claude:ok"])
async def test_a_stream_arrives_whole(make_rig, route):
    rig = await make_rig({"smart": [route]})
    reply = await rig.chat(stream=True)
    assert reply.headers["content-type"].startswith("text/event-stream")
    assert words(reply.text) == ANSWER
    assert events(reply.text)[-1] == "[DONE]"


@pytest.mark.parametrize(
    ("failure", "outcome"),
    [
        ("status-503", "http_503"),
        ("hang", "timeout"),
        ("late-error", "stream_error"),
        ("empty", "empty_stream"),
        ("garbage", "empty_stream"),
    ],
)
async def test_failing_before_the_first_word_switches_provider(make_rig, failure, outcome):
    rig = await make_rig({"smart": [f"groq:{failure}", "gemini:ok"]})
    reply = await rig.chat(stream=True)
    assert reply.headers["x-switchyard-attempts"] == f"groq={outcome}, gemini=ok"
    assert words(reply.text) == ANSWER


@pytest.mark.parametrize("failure", ["cut", "stall"])
async def test_failing_after_the_first_word_never_mixes_answers(make_rig, failure):
    rig = await make_rig({"smart": [f"groq:{failure}", "gemini:ok"]})
    reply = await rig.chat(stream=True)
    assert words(reply.text) == "Trains switch"
    assert json.loads(events(reply.text)[-1])["error"]["code"] == "stream_broken"
    assert rig.fake.calls["ok"] == 0
    # The words that did arrive are paid for: 28 input and 4 output tokens, estimated.
    await asyncio.sleep(0.05)
    assert 0 < await rig.spent() < 0.0001


async def test_token_counts_are_sent_only_on_request(make_rig):
    rig = await make_rig({"smart": ["groq:ok"]})
    assert '"usage"' not in (await rig.chat(stream=True)).text
    reply = await rig.chat(stream=True, stream_options={"include_usage": True})
    assert json.loads(events(reply.text)[-2])["usage"]["total_tokens"] == 14


async def test_a_caller_who_leaves_still_pays_and_frees_the_reservation(make_rig):
    timeouts = {"attempt": 1, "idle": 30, "total": 5}
    rig = await make_rig({"smart": ["groq:stall"]}, timeouts=timeouts)
    body = {"model": "smart", "stream": True, "messages": [{"role": "user", "content": "Hi"}]}
    async with rig.client.stream("POST", "/v1/chat/completions", json=body) as reply:
        async for line in reply.aiter_lines():
            if "switch" in line:
                break
    for _ in range(100):
        if await rig.spent() > 0:
            break
        await asyncio.sleep(0.02)
    assert await rig.spent() > 0
    assert await rig.redis.keys("*:held:*") == []
    assert rig.counter("switchyard.requests") == {("smart", "client_left", "test"): 1}
