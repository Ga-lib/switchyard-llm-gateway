import asyncio

import pytest
from openai import AsyncOpenAI

TOOL = {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}


async def test_the_openai_library_works_unchanged(make_rig):
    rig = await make_rig({"smart": ["groq:status-503", "gemini:ok"]})
    async with AsyncOpenAI(base_url=f"{rig.client.base_url}/v1", api_key="sy_test") as client:
        messages = [{"role": "user", "content": "Hi"}]
        reply = await client.chat.completions.create(model="smart", messages=messages)
        assert reply.choices[0].message.content == "Trains switch tracks."
        stream = await client.chat.completions.create(model="smart", messages=messages, stream=True)
        text = "".join([c.choices[0].delta.content or "" async for c in stream])
        assert text == "Trains switch tracks."
        assert [m.id async for m in client.models.list()] == ["smart"]


@pytest.mark.parametrize("header", [None, "Bearer wrong", "Basic sy_test", "Bearer"])
async def test_a_valid_key_is_needed(make_rig, header):
    rig = await make_rig({"smart": ["groq:ok"]})
    rig.client.headers.pop("authorization")
    headers = {"Authorization": header} if header else {}
    for path in ("/v1/models", "/v1/usage"):
        assert (await rig.client.get(path, headers=headers)).status_code == 401
    assert (await rig.chat(headers=headers)).status_code == 401
    assert rig.fake.calls.total() == 0


@pytest.mark.parametrize(
    "change",
    [
        {"messages": []},
        {"max_tokens": 0},
        {"temperature": 9},
        {"n": 2},
        {"made_up": 1},
        {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {}}]}]},
    ],
)
async def test_wrong_requests_are_explained_and_cost_nothing(make_rig, change):
    rig = await make_rig({"smart": ["groq:ok"]})
    reply = await rig.chat(**change)
    assert reply.status_code == 400
    assert next(iter(change)) in reply.json()["error"]["message"]
    assert rig.fake.calls.total() == 0


async def test_large_requests_are_refused(make_rig):
    rig = await make_rig({"smart": ["groq:ok"]})
    reply = await rig.chat(messages=[{"role": "user", "content": "x" * 300_000}])
    assert reply.status_code == 413


async def test_a_team_only_reaches_its_models(make_rig):
    rig = await make_rig({"smart": ["groq:ok"], "fast": ["groq:ok"]}, team={"models": ["fast"]})
    assert (await rig.chat("smart")).status_code == 404
    assert (await rig.chat("fast")).status_code == 200
    assert (await rig.chat("missing")).status_code == 404


async def test_output_is_capped_by_the_team(make_rig):
    rig = await make_rig({"smart": ["groq:ok"]}, team={"max_output_tokens": 50})
    await rig.chat(max_completion_tokens=9999)
    await rig.chat()
    assert [r["max_tokens"] for r in rig.fake.requests] == [50, 50]


async def test_provider_keys_are_used_and_team_keys_are_not_passed_on(make_rig):
    rig = await make_rig({"smart": ["groq:ok"], "claude": ["claude:ok"]})
    await rig.chat(user="someone@example.com")
    await rig.chat("claude")
    assert rig.fake.headers[0]["authorization"] == "Bearer fake-key"
    assert rig.fake.headers[1]["x-api-key"] == "fake-key"
    assert "sy_test" not in str(rig.fake.headers)
    assert "someone" not in str(rig.fake.requests)


async def test_anthropic_translation(make_rig):
    rig = await make_rig({"smart": ["claude:ok"]})
    reply = await rig.chat(
        messages=[
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": [{"type": "text", "text": "Hi"}]},
        ],
        temperature=0.5,
        stop="END",
        max_tokens=64,
    )
    assert rig.fake.requests[0] == {
        "model": "ok",
        "max_tokens": 64,
        "system": "Be brief.",
        "messages": [{"role": "user", "content": "Hi"}],
        "stop_sequences": ["END"],
    }
    assert reply.json()["choices"][0] == {
        "index": 0,
        "message": {"role": "assistant", "content": "Trains switch tracks."},
        "finish_reason": "stop",
    }
    assert reply.json()["usage"]["total_tokens"] == 14


async def test_routes_that_cannot_use_tools_are_skipped(make_rig):
    rig = await make_rig({"smart": ["claude:ok", "groq:ok"], "claude": ["claude:ok"]})
    reply = await rig.chat(tools=[TOOL])
    assert reply.headers["x-switchyard-attempts"] == "claude=unsupported, groq=ok"
    assert rig.fake.requests[0]["tools"] == [TOOL]
    assert (await rig.chat("claude", tools=[TOOL])).status_code == 400


async def test_status_is_public_and_shows_circuits(make_rig):
    rig = await make_rig({"smart": ["groq:status-401", "gemini:ok"]})
    await rig.chat()
    rig.client.headers.pop("authorization")
    routes = (await rig.client.get("/status")).json()["models"]["smart"]
    assert [r["circuit"] for r in routes] == ["open", "closed"]
    assert (await rig.client.get("/healthz")).status_code == 200
    assert (await rig.client.get("/readyz")).status_code == 200


async def test_metrics_and_traces_tell_the_story_without_the_words(make_rig):
    rig = await make_rig({"smart": ["groq:status-503", "gemini:ok"]})
    reply = await rig.chat(messages=[{"role": "user", "content": "my secret"}])
    await asyncio.sleep(0.05)
    assert rig.counter("switchyard.requests") == {("smart", "ok", "test"): 1}
    assert rig.counter("switchyard.fallbacks") == {("smart", "gemini"): 1}
    assert rig.counter("switchyard.attempts") == {("http_503", "groq"): 1, ("ok", "gemini"): 1}
    assert rig.counter("switchyard.tokens") == {
        ("input", "gemini", "test"): 10,
        ("output", "gemini", "test"): 4,
    }
    spans = rig.spans.get_finished_spans()
    assert [s.name for s in spans] == ["groq http_503", "gemini ok", "chat smart"]
    root = spans[-1]
    assert all(s.parent.span_id == root.context.span_id for s in spans[:-1])
    assert reply.headers["x-trace-id"] == f"{root.context.trace_id:032x}"
    everything = "".join(s.to_json() for s in spans)
    assert "secret" not in everything and "Trains" not in everything


async def test_unknown_models_cannot_flood_the_metrics(make_rig):
    rig = await make_rig({"smart": ["groq:ok"]})
    for i in range(5):
        await rig.chat(f"random-{i}")
    assert rig.counter("switchyard.requests") == {("unknown", "model_not_found", "test"): 5}
