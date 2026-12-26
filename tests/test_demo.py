async def test_the_demo_works_without_a_key_and_can_break_providers(make_rig):
    rig = await make_rig(
        {"smart": ["groq:ok", "gemini:ok"]}, team={"allow_break": True}, demo_team="test"
    )
    rig.client.headers.pop("authorization")
    page = await rig.client.get("/")
    assert page.status_code == 200 and "Switchyard" in page.text
    for name in ("app.js", "style.css", "favicon.svg", "barlow-latin-600-normal.woff2"):
        assert (await rig.client.get(f"/static/{name}")).status_code == 200

    reply = await rig.client.post(
        "/demo/chat", json={"question": "Hi"}, headers={"X-Switchyard-Break": "groq"}
    )
    assert reply.headers["x-switchyard-attempts"] == "groq=simulated_outage, gemini=ok"
    assert "Trains" in reply.text


async def test_the_demo_obeys_its_limits(make_rig):
    team = {"requests_per_minute": 1, "burst": 1}
    rig = await make_rig({"smart": ["groq:ok"]}, team=team, demo_team="test")
    send = lambda text: rig.client.post("/demo/chat", json={"question": text})  # noqa: E731
    assert (await send("x" * 301)).status_code == 400
    assert (await send("Hi")).status_code == 200
    assert (await send("Hi")).status_code == 429


async def test_there_is_no_demo_unless_configured(make_rig):
    rig = await make_rig({"smart": ["groq:ok"]})
    assert (await rig.client.get("/")).status_code == 404
    assert (await rig.client.post("/demo/chat", json={"question": "Hi"})).status_code == 404
