from pathlib import Path

import pytest

from switchyard.breaker import Breaker
from switchyard.config import BreakerConfig, load_config
from switchyard.keys import hash_key, parse_keys

CONFIG = Path(__file__).parent.parent / "config" / "gateway.yaml"


class Clock:
    now = 100.0

    def __call__(self) -> float:
        return self.now


def test_breaker_lets_one_test_request_through():
    clock = Clock()
    breaker = Breaker(BreakerConfig(failures=2, cooldown=10), clock)
    breaker.failure()
    assert breaker.allow()
    breaker.failure()
    assert not breaker.allow()
    clock.now += 10
    assert breaker.allow()
    assert not breaker.allow()  # only one until its result is known


def test_breaker_waits_longer_each_time_up_to_a_limit():
    clock = Clock()
    breaker = Breaker(BreakerConfig(failures=1, cooldown=10, max_cooldown=30), clock)
    breaker.failure()
    waits = []
    for _ in range(3):
        clock.now += breaker.retry_in
        assert breaker.allow()
        breaker.failure()
        waits.append(breaker.retry_in)
    assert waits == [20, 30, 30]


def test_breaker_forgets_failures_after_a_success():
    breaker = Breaker(BreakerConfig(failures=2), Clock())
    breaker.failure()
    breaker.success()
    breaker.failure()
    assert breaker.state == "closed"


def test_an_unclear_test_request_can_be_repeated():
    clock = Clock()
    breaker = Breaker(BreakerConfig(failures=1, cooldown=10), clock)
    breaker.failure()
    clock.now += 10
    assert breaker.allow()
    breaker.release()
    assert breaker.allow()


def test_the_real_config_turns_on_only_providers_with_keys():
    assert load_config(CONFIG, {}).models == {"smart": [], "fast": []}
    env = {"GROQ_API_KEY": "a", "CLOUDFLARE_API_TOKEN": "b", "GEMINI_API_KEY": " "}
    config = load_config(CONFIG, env)
    assert list(config.providers) == ["groq"]  # Cloudflare also needs an account ID
    config = load_config(CONFIG, env | {"CLOUDFLARE_ACCOUNT_ID": "acc"})
    assert "/accounts/acc/ai/v1" in config.providers["cloudflare"].base_url
    assert [r.provider for r in config.models["smart"]] == ["groq", "cloudflare"]


def test_costs():
    route = load_config(CONFIG, {"GROQ_API_KEY": "a"}).models["smart"][0]
    assert route.cost_nano(1_000_000, 0) == 330_000_000  # $0.33
    assert route.cost_nano(0, 1) == 710


def test_keys():
    digest = hash_key("sy_x")
    assert parse_keys(f"demo:{digest}, product:{'a' * 64},") == {
        digest: "demo",
        "a" * 64: "product",
    }
    with pytest.raises(ValueError):
        parse_keys("demo:sy_plaintext")
